"""Налоговый календарь: какие сроки касаются пользователя и когда о них напомнить.

Сроки и производственный календарь — в config/tax_calendar.yaml. Перенос на рабочий день —
по п. 7 ст. 6.1 НК РФ: если последний день срока нерабочий, срок — следующий рабочий день.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from ..core.settings import ROOT

PATH = ROOT / "config" / "tax_calendar.yaml"


@dataclass
class TaxEvent:
    code: str
    title: str
    when: dict[str, list[str]] = field(default_factory=dict)
    unless: dict[str, list[str]] = field(default_factory=dict)
    dates: list[dict[str, str]] = field(default_factory=list)   # [{md: "04-28", period: "за I квартал"}]
    monthly: dict[str, Any] | None = None                       # {day: 28, period: "за прошлый месяц"}
    materials: list[str] = field(default_factory=list)


@dataclass
class Due:
    event: TaxEvent
    date: date              # срок с учётом переноса
    nominal: date           # срок по кодексу
    period: str

    @property
    def shifted(self) -> bool:
        return self.date != self.nominal


class TaxCalendar:
    def __init__(self, data: dict[str, Any]):
        self.as_of: str = str(data.get("as_of", ""))
        self.official_url: str = data.get("official_url", "https://www.nalog.gov.ru/")
        remind = data.get("remind") or {}
        self.days_before = int(remind.get("days_before", 3))
        self.before_hour = int(remind.get("before_hour", 10))
        self.due_hour = int(remind.get("due_hour", 9))
        self.holidays: set[date] = set()
        self.workdays: set[date] = set()
        self.years: set[int] = set()
        for year, spec in (data.get("calendar") or {}).items():
            self.years.add(int(year))
            for md in spec.get("holidays") or []:
                self.holidays.add(_md(int(year), md))
            for md in spec.get("workdays") or []:
                self.workdays.add(_md(int(year), md))
        self.events = [TaxEvent(**e) for e in data.get("events") or []]
        self.by_code = {e.code: e for e in self.events}
        self.notes: dict[str, str] = data.get("notes") or {}

    # ── рабочие дни ─────────────────────────────────────────────────────────
    def is_workday(self, d: date) -> bool:
        if d in self.workdays:
            return True
        return d.weekday() < 5 and d not in self.holidays

    def shift(self, d: date) -> date:
        while not self.is_workday(d):
            d += timedelta(days=1)
        return d

    # ── кому что ────────────────────────────────────────────────────────────
    def applies(self, event: TaxEvent, profile: dict[str, str]) -> bool:
        for slot, values in event.when.items():
            value = profile.get(slot)
            if value is None or value not in values:  # неизвестное — не гадаем, просим уточнить профиль
                return False
        for slot, values in event.unless.items():
            if profile.get(slot) in values:
                return False
        return True

    def events_for(self, profile: dict[str, str]) -> list[TaxEvent]:
        if "tax_regime" not in profile:  # без режима сроки не угадываем: спрашиваем режим
            return []
        return [e for e in self.events if self.applies(e, profile)]

    def missing_slots(self, profile: dict[str, str]) -> list[str]:
        """Каких данных профиля не хватает, чтобы показать все сроки (форма бизнеса, сотрудники)."""
        if "tax_regime" not in profile:
            return ["tax_regime"]
        missing = []
        for slot in ("legal_form", "has_employees"):
            if slot in profile:
                continue
            probe = dict(profile, **{slot: "ip" if slot == "legal_form" else "yes"})
            probe2 = dict(profile, **{slot: "ooo" if slot == "legal_form" else "yes"})
            if len({e.code for p in (probe, probe2) for e in self.events if self.applies(e, p)}) > \
                    len(self.events_for(profile)):
                missing.append(slot)
        return missing

    def note_for(self, profile: dict[str, str]) -> str | None:
        return self.notes.get(profile.get("tax_regime", ""))

    # ── сроки ───────────────────────────────────────────────────────────────
    def dues(self, event: TaxEvent, start: date, end: date) -> list[Due]:
        out: list[Due] = []
        for year in range(start.year - 1, end.year + 1):
            nominal: list[tuple[date, str]] = []
            for spec in event.dates:
                nominal.append((_md(year, spec["md"]), spec.get("period", "")))
            if event.monthly:
                for month in range(1, 13):
                    nominal.append((date(year, month, int(event.monthly["day"])), event.monthly.get("period", "")))
            for d, period in nominal:
                real = self.shift(d)
                if start <= real <= end:
                    out.append(Due(event, real, d, period))
        out.sort(key=lambda x: x.date)
        return out

    def next_due(self, event: TaxEvent, after: date) -> Due | None:
        found = self.dues(event, after, after + timedelta(days=400))
        return found[0] if found else None

    def upcoming(self, profile: dict[str, str], today: date, days: int = 92, limit: int = 8,
                 codes: set[str] | None = None) -> list[Due]:
        out: list[Due] = []
        for e in self.events_for(profile):
            if codes is not None and e.code not in codes:
                continue
            out.extend(self.dues(e, today, today + timedelta(days=days)))
        out.sort(key=lambda x: (x.date, x.event.code))
        return out[:limit]

    def next_fire(self, event: TaxEvent, after: datetime, skip_due: date | None = None) -> tuple[datetime, Due, str] | None:
        """Ближайшее напоминание после after: за N дней до срока (before_hour) и в день срока (due_hour).
        skip_due — срок, о котором уже отметили «оплачено»: по нему больше не напоминаем."""
        for due in self.dues(event, after.date(), after.date() + timedelta(days=400)):
            if skip_due and due.date == skip_due:
                continue
            before = datetime.combine(due.date - timedelta(days=self.days_before), datetime.min.time()).replace(
                hour=self.before_hour)
            on_day = datetime.combine(due.date, datetime.min.time()).replace(hour=self.due_hour)
            for moment, stage in ((before, "before"), (on_day, "due")):
                if moment > after:
                    return moment, due, stage
        return None

    def covers(self, d: date) -> bool:
        """Есть ли производственный календарь на этот год (иначе учитываются только выходные)."""
        return d.year in self.years


def _md(year: int, md: str) -> date:
    month, day = (int(x) for x in str(md).split("-"))
    return date(year, month, day)


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> TaxCalendar:
    return TaxCalendar(yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})


def get_calendar(path: Path = PATH) -> TaxCalendar:
    return _load(str(path), path.stat().st_mtime)
