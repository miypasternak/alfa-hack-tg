"""Диалоги напоминаний, налогового календаря, настроек и демо-режима.

Вынесено из AssistantCore, чтобы ядро ответов не разрасталось: ядро передаёт сюда реплики
«напомни…», ответы на вопросы мастера и нажатия кнопок rm*/taxes/set/demo, а планировщик —
наступившие напоминания, из которых здесь собирается сообщение.

Принципы (не навязываться):
  • бот пишет первым только о том, что пользователь сам включил: свои напоминания, налоговые сроки,
    подборку раз в неделю/месяц;
  • перед созданием — обязательное подтверждение с ближайшими датами;
  • под каждым напоминанием — «Готово», «Отложить», «Реже», «Отключить»;
  • три напоминания подряд без реакции — пауза и вопрос «реже или отключить?».
"""
from __future__ import annotations

import asyncio
import json
import time
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator

import psycopg
import yaml

from ..core.settings import ROOT
from ..dialog import texts
from ..dialog.blocks import Answer, Attachment, Button, Event, Material
from ..dialog.profile import CLARIFY_OPTIONS, SLOT_LABELS, VALUE_LABELS, label
from ..dialog.rules import is_business, looks_like_question
from ..llm.base import ChatMessage, LLMError
from ..recsys.recommender import canonical_topic
from ..store import repo
from . import store
from .ics import Calendar
from .schedule import (
    TIMEZONES, after_quiet, fmt_date, fmt_dt, freq_label, local_now, next_occurrence, occurrences, parse_quiet,
    parse_timezone, rarer, to_local, to_utc, tz_label, valid_rule,
)
from .taxcal import Due, TaxCalendar, get_calendar
from .timeparse import WEEKDAYS, When, is_reminder_request, monthly_rule, parse

if TYPE_CHECKING:
    from ..dialog.core import AssistantCore

log = logging.getLogger(__name__)

FLOW_ACTIONS = {"rmt", "rmf", "rmok", "rmno", "rmm", "rma", "rml", "taxes", "set", "demo"}
AWAITS = {"rm_time", "rm_title", "set_quiet", "set_tz"}
MAX_ACTIVE = 30
SOFT_AWAIT_SECONDS = 15 * 60  # сколько после открытия меню текст считается ответом на него
_QUIET_OPTIONS = [(22, 9), (23, 8), (21, 10), (0, 0)]
_DIGEST_RULES = {"weekly": "FREQ=WEEKLY;BYDAY=MO", "monthly": "FREQ=MONTHLY;BYMONTHDAY=1"}
_DIGEST_TYPES = ("article", "document", "calculator", "webinar", "podcast")
_TYPE_LABEL = {"article": "Статья", "document": "Шаблон", "calculator": "Калькулятор", "webinar": "Вебинар",
               "podcast": "Подкаст", "course": "Курс", "lesson": "Урок"}

_LLM_PROMPT = (
    "Извлеки из фразы пользователя параметры напоминания. Сейчас {now} ({weekday}). "
    "Ответь только JSON без пояснений: "
    '{{"date": "ГГГГ-ММ-ДД или null", "time": "ЧЧ:ММ или null", '
    '"repeat": "none|daily|weekdays|weekly|monthly", "title": "о чём напомнить, коротко"}}'
)
_WD_NAMES = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def _short(text: str, limit: int = 28) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def load_personas(path: Path = ROOT / "eval" / "profiles.yaml") -> list[dict[str, Any]]:
    try:
        return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("personas") or []
    except OSError:
        return []


class ReminderFlow:
    def __init__(self, core: "AssistantCore"):
        self.core = core
        self.s = core.s
        self.cal: TaxCalendar = get_calendar()

    # ── инфраструктура ────────────────────────────────────────────────────
    async def _db(self, fn, *args, **kwargs):
        return await self.core._db(fn, *args, **kwargs)

    async def _info(self, uid: int, text: str, buttons: list[list[Button]] | None = None, kind: str = "info",
                    replace: bool = False, attachments: list[Attachment] | None = None,
                    materials: list[Material] | None = None, links: list[dict] | None = None,
                    materials_title: str | None = None) -> Event:
        ev = await self.core._info(uid, text, buttons, kind=kind)
        ev.answer.replace = replace
        ev.answer.attachments = attachments or []
        ev.answer.materials = materials or []
        ev.answer.links = links or []
        if materials_title:
            ev.answer.materials_title = materials_title
        if kind != "toast":
            await self.core._track(uid, ev.answer)
        return ev

    async def _toast(self, uid: int, text: str) -> Event:
        return await self.core._info(uid, text, kind="toast")

    async def _settings(self, uid: int) -> dict[str, Any]:
        return await self._db(store.user_settings, uid)

    async def _event(self, uid: int, name: str, props: dict | None = None) -> None:
        await self._db(repo.add_event, uid, name, props or {})

    # ── создание напоминания из фразы ─────────────────────────────────────
    @staticmethod
    def is_request(text: str) -> bool:
        return is_reminder_request(text)

    async def from_message(self, uid: int, text: str, state: dict) -> AsyncIterator[Event]:
        user = await self._settings(uid)
        now = local_now(user["timezone"])
        await self._db(repo.add_message, uid, "user", text, "reminder_request")
        when = parse(text, now) or await self._llm_parse(text, now)
        if when is None:
            title = re.sub(r"^\s*(напомни(те)?|напоминай(те)?)\s*(мне|нам)?\s*", "", text, flags=re.I).strip(" ,.")
            title = title[:1].upper() + title[1:]
            state["rm"] = {"title": title[:120], "local": None, "rule": None, "payload": {}, "wizard": True}
            if not title:
                state["await"] = "rm_title"
                await self._db(repo.save_session, uid, state)
                yield await self._info(uid, texts.RM_ASK_TITLE)
                return
            await self._db(repo.save_session, uid, state)
            yield await self._time_menu(uid, state["rm"], now)
            return
        state["rm"] = {"title": when.title[:120], "local": when.start.isoformat(timespec="minutes"),
                       "rule": when.rrule, "payload": {}, "wizard": False}
        if not when.title:
            state["await"] = "rm_title"
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.RM_ASK_TITLE)
            return
        await self._db(repo.save_session, uid, state)
        yield await self._confirm(uid, state["rm"], user)

    async def _llm_parse(self, text: str, now: datetime) -> When | None:
        """Запасной разбор служебной моделью — для фраз, которые правила не поняли."""
        llm = self.core.llm
        if llm is None or llm.busy():
            return None
        messages = [ChatMessage("system", _LLM_PROMPT.format(now=now.strftime("%Y-%m-%d %H:%M"),
                                                             weekday=_WD_NAMES[now.weekday()])),
                    ChatMessage("user", text[:300])]
        try:
            raw = await asyncio.wait_for(llm.complete(messages, fast=True, max_tokens=120), timeout=20)
        except (LLMError, asyncio.TimeoutError):
            return None
        return parse_llm_json(raw, now)

    async def on_await(self, uid: int, awaiting: str, text: str, state: dict) -> AsyncIterator[Event]:
        """Ответ на открытое меню или вопрос мастера. Ничего не выдаёт, если сообщение — не ответ на него
        (например, человек передумал и задал вопрос о бизнесе): тогда ядро обработает его как обычно."""
        strict = state.pop("await_strict", False)
        opened = state.pop("await_at", None)
        if awaiting in ("set_quiet", "set_tz"):
            if not strict and (not opened or time.time() - opened > SOFT_AWAIT_SECONDS):
                return  # меню открывали давно — текст уже не ответ на него
            async for ev in self._settings_input(uid, awaiting, text, state, strict):
                yield ev
            return
        if is_reminder_request(text) or _is_other_question(text):
            return  # «Как платить налоги?» вместо названия или времени — это вопрос, а не ответ мастеру
        user = await self._settings(uid)
        now = local_now(user["timezone"])
        draft = state.get("rm") or {"title": "", "local": None, "rule": None, "payload": {}, "wizard": True}
        if awaiting == "rm_title":
            draft["title"] = text.strip(" .")[:120]
            state["rm"] = draft
            await self._db(repo.save_session, uid, state)
            if draft.get("local"):
                yield await self._confirm(uid, draft, user)
            else:
                yield await self._time_menu(uid, draft, now)
            return
        when = parse(text, now) or await self._llm_parse(text, now)
        if when is None:
            state["await"] = "rm_time"
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.RM_BAD_TIME)
            return
        draft["local"] = when.start.isoformat(timespec="minutes")
        if when.rrule:
            draft["rule"] = when.rrule
            draft["wizard"] = False
        state["rm"] = draft
        await self._db(repo.save_session, uid, state)
        if draft.get("wizard") and not draft.get("payload", {}).get("material"):
            yield await self._freq_menu(uid)
        else:
            yield await self._confirm(uid, draft, user)

    # ── мастер на кнопках ─────────────────────────────────────────────────
    async def _time_menu(self, uid: int, draft: dict, now: datetime, replace: bool = False) -> Event:
        material = (draft.get("payload") or {}).get("material")
        text = (texts.RM_ASK_WHEN_MATERIAL.format(title=material["title"]) if material
                else texts.RM_ASK_WHEN.format(title=draft.get("title") or "…"))
        first = []
        if now.hour < 18 or (now.hour == 18 and now.minute < 30):
            first.append(Button("Сегодня в 19:00", "rmt", "t19"))
        first.append(Button("Завтра в 10:00", "rmt", "m10"))
        rows = [first, [Button("Через неделю", "rmt", "w"), Button("✏️ Своё время", "rmt", "c")],
                [Button("Отмена", "rmno")]]
        return await self._info(uid, text, rows, replace=replace)

    async def _freq_menu(self, uid: int, replace: bool = False) -> Event:
        rows = [[Button("Один раз", "rmf", "once"), Button("Каждый день", "rmf", "d")],
                [Button("По будням", "rmf", "wd"), Button("Каждую неделю", "rmf", "w")],
                [Button("Каждый месяц", "rmf", "m")]]
        return await self._info(uid, texts.RM_ASK_FREQ, rows, replace=replace)

    async def _confirm(self, uid: int, draft: dict, user: dict, replace: bool = False) -> Event:
        now = local_now(user["timezone"])
        start = datetime.fromisoformat(draft["local"])
        dates = occurrences(start, draft.get("rule"), now, count=2, inclusive=True)
        if not dates:
            return await self._time_menu(uid, draft, now, replace=replace)
        title = draft["title"] or (draft.get("payload") or {}).get("material", {}).get("title", "")
        text = texts.RM_CONFIRM.format(title=title, when=fmt_dt(dates[0], now.date()))
        if draft.get("rule"):
            text += "\n" + texts.RM_CONFIRM_REPEAT.format(
                freq=freq_label(draft["rule"]), dates="; ".join(fmt_dt(d, now.date()) for d in dates))
        rows = [[Button("✅ Сохранить", "rmok"), Button("🕒 Другое время", "rmt", "menu")],
                [Button("🔁 Повтор", "rmf", "menu"), Button("✖️ Отмена", "rmno")]]
        return await self._info(uid, text, rows, replace=replace)

    # ── кнопки ────────────────────────────────────────────────────────────
    async def action(self, uid: int, action: str, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        handler = {
            "rmt": self._a_time, "rmf": self._a_freq, "rmok": self._a_save, "rmno": self._a_cancel,
            "rmm": self._a_material, "rma": self._a_reminder, "rml": self._a_list, "taxes": self._a_taxes,
            "set": self._a_settings, "demo": self._a_demo,
        }[action]
        async for ev in handler(uid, arg, state, profile):
            yield ev

    async def _a_time(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        draft = state.get("rm")
        if not draft:
            return
        user = await self._settings(uid)
        now = local_now(user["timezone"])
        if arg == "menu":
            yield await self._time_menu(uid, draft, now, replace=True)
            return
        if arg == "c":
            state["await"] = "rm_time"
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.RM_ASK_CUSTOM)
            return
        base = now.replace(second=0, microsecond=0)
        start = {
            "t19": base.replace(hour=19, minute=0),
            "m10": (base + timedelta(days=1)).replace(hour=10, minute=0),
            "w": (base + timedelta(days=7)).replace(hour=10, minute=0),
            "ev": base.replace(hour=19, minute=0) if base.hour < 19 else (base + timedelta(days=1)).replace(hour=19, minute=0),
        }.get(arg)
        if start is None:
            return
        if start <= now:
            yield await self._info(uid, texts.RM_PAST)
            return
        draft["local"] = start.isoformat(timespec="minutes")
        if draft.get("rule"):
            draft["rule"] = _retarget(draft["rule"], start)
        await self._db(repo.save_session, uid, state)
        if draft.get("wizard") and not draft.get("rule") and not (draft.get("payload") or {}).get("material"):
            yield await self._freq_menu(uid, replace=True)
        else:
            yield await self._confirm(uid, draft, user, replace=True)

    async def _a_freq(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        draft = state.get("rm")
        if not draft or not draft.get("local"):
            return
        if arg == "menu":
            yield await self._freq_menu(uid, replace=True)
            return
        start = datetime.fromisoformat(draft["local"])
        draft["rule"] = {
            "once": None, "d": "FREQ=DAILY", "wd": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
            "w": f"FREQ=WEEKLY;BYDAY={WEEKDAYS[start.weekday()]}", "m": monthly_rule(start.day),
        }.get(arg, draft.get("rule"))
        draft["wizard"] = False
        await self._db(repo.save_session, uid, state)
        yield await self._confirm(uid, draft, await self._settings(uid), replace=True)

    async def _a_save(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        draft = state.pop("rm", None)
        if not draft or not draft.get("local") or not valid_rule(draft.get("rule")):
            return
        user = await self._settings(uid)
        now = local_now(user["timezone"])
        active = await self._db(store.list_for_user, uid, ("once", "rrule"), ("active",))
        if len(active) >= MAX_ACTIVE:
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.RM_LIMIT.format(n=len(active)))
            return
        start = datetime.fromisoformat(draft["local"])
        first = next_occurrence(start, draft.get("rule"), now, inclusive=True)
        if first is None:
            state["rm"] = draft
            await self._db(repo.save_session, uid, state)
            yield await self._time_menu(uid, draft, now, replace=True)
            return
        payload = dict(draft.get("payload") or {}, local=draft["local"])
        if payload.get("material"):
            first = after_quiet(first, user["quiet_start"], user["quiet_end"])
        title = draft["title"] or payload.get("material", {}).get("title", "Напоминание")
        kind = "rrule" if draft.get("rule") else "once"
        rid = await self._db(store.create, uid, kind, title, start_at=to_utc(start, user["timezone"]),
                             next_run_at=to_utc(first, user["timezone"]), rrule=draft.get("rule"), payload=payload)
        await self._db(repo.save_session, uid, state)
        await self._event(uid, "reminder_created", {"reminder_id": rid, "kind": kind, "rule": draft.get("rule"),
                                                    "material": bool(payload.get("material"))})
        when = fmt_dt(first, now.date())
        text = (texts.RM_SAVED_REPEAT.format(freq=freq_label(draft["rule"]), when=when) if draft.get("rule")
                else texts.RM_SAVED.format(when=when))
        rows = [[Button("📥 В календарь", "rma", f"ics:{rid}"), Button("⏰ Мои напоминания", "rml")]]
        yield await self._info(uid, text, rows, replace=True)

    async def _a_cancel(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        state.pop("rm", None)
        if state.get("await") in AWAITS:
            state.pop("await", None)
        await self._db(repo.save_session, uid, state)
        yield await self._info(uid, texts.RM_CANCELLED, replace=True)

    async def _a_material(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        material = state.get("rm_material")
        if not material:
            return
        state["rm"] = {"title": f"Изучить: {material['title']}"[:120], "local": None, "rule": None,
                       "payload": {"material": material, "learn": True}, "wizard": False}
        await self._db(repo.save_session, uid, state)
        rows = [[Button("Сегодня вечером", "rmt", "ev"), Button("Завтра в 10:00", "rmt", "m10")],
                [Button("Через неделю", "rmt", "w"), Button("✏️ Своё время", "rmt", "c")]]
        yield await self._info(uid, texts.RM_ASK_WHEN_MATERIAL.format(title=material["title"]), rows)

    # ── действия с существующим напоминанием ──────────────────────────────
    async def _a_reminder(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        op, _, rid_s = arg.partition(":")
        if not rid_s.isdigit():
            return
        rid = int(rid_s)
        row = await self._db(store.get, rid, uid)
        if not row:
            yield await self._toast(uid, "Это напоминание уже удалено.")
            return
        user = await self._settings(uid)
        zone = user["timezone"]
        now = local_now(zone)
        payload = dict(row["payload"] or {})

        if op in ("done", "paid", "snz", "s1", "se", "st", "rr", "off", "keep"):
            await self._db(store.record_action, rid, op)
            await self._event(uid, "reminder_action", {"reminder_id": rid, "action": op, "kind": row["kind"]})

        if op == "done":
            if row["kind"] == "once":
                await self._db(store.update, rid, status="done", next_run_at=None)
            yield await self._toast(uid, texts.RM_DONE)
            return
        if op == "paid":
            due = payload.get("last_due")
            payload["paid_due"] = due
            event = self.cal.by_code.get(row["tax_event_code"] or "")
            nxt = None
            if event and due:
                fire = self.cal.next_fire(event, now, skip_due=date.fromisoformat(due))
                nxt = fire and to_utc(after_quiet(fire[0], user["quiet_start"], user["quiet_end"]), zone)
            await self._db(store.update, rid, payload=payload, **({"next_run_at": nxt} if nxt else {}))
            yield await self._toast(uid, texts.TAX_PAID.format(date=fmt_date(date.fromisoformat(due), now.date(), False))
                                    if due else texts.RM_DONE)
            return
        if op == "snz":
            rows = [[Button("Через час", "rma", f"s1:{rid}"), Button("Вечером", "rma", f"se:{rid}")],
                    [Button("Завтра в 10:00", "rma", f"st:{rid}")]]
            yield await self._info(uid, texts.RM_SNOOZE_ASK, rows, replace=True)
            return
        if op in ("s1", "se", "st"):
            moment = {"s1": now + timedelta(hours=1),
                      "se": now.replace(hour=19, minute=0) if now.hour < 19 else now + timedelta(hours=1),
                      "st": (now + timedelta(days=1)).replace(hour=10, minute=0)}[op]
            await self._db(store.update, rid, next_run_at=to_utc(moment, zone), status="active")
            yield await self._info(uid, texts.RM_SNOOZED.format(when=fmt_dt(moment, now.date())), replace=True)
            return
        if op == "rr":
            start = _local_start(row, zone)
            rule = rarer(row["rrule"], start) if row["kind"] in ("rrule", "digest") else None
            if not rule:
                yield await self._info(uid, texts.RM_RARER_NO, [[Button("🔕 Отключить", "rma", f"off:{rid}")]],
                                       replace=True)
                return
            nxt = next_occurrence(start, rule, now)
            if nxt and (row["kind"] == "digest" or payload.get("learn")):
                nxt = after_quiet(nxt, user["quiet_start"], user["quiet_end"])
            payload.pop("autopaused", None)
            await self._db(store.update, rid, rrule=rule, status="active", ignored_streak=0, payload=payload,
                           next_run_at=to_utc(nxt, zone) if nxt else None)
            yield await self._info(uid, texts.RM_RARER.format(freq=freq_label(rule),
                                                              when=fmt_dt(nxt, now.date()) if nxt else "—"),
                                   replace=True)
            return
        if op == "keep":
            start = _local_start(row, zone)
            nxt = next_occurrence(start, row["rrule"], now)
            payload.pop("autopaused", None)
            await self._db(store.update, rid, status="active", ignored_streak=0, payload=payload,
                           next_run_at=to_utc(nxt, zone) if nxt else None)
            yield await self._info(uid, texts.RM_RESUMED.format(title=row["title"],
                                                                when=fmt_dt(nxt, now.date()) if nxt else "—"),
                                   replace=True)
            return
        if op == "off":
            await self._db(store.update, rid, status="off", next_run_at=None)
            if row["kind"] == "digest":
                await self._db(store.update_user, uid, proactive_mode="mine")
            await self._event(uid, "reminder_disabled", {"reminder_id": rid, "kind": row["kind"]})
            yield await self._info(uid, texts.RM_OFF.format(title=row["title"]), replace=True)
            return
        if op == "pause":
            await self._db(store.update, rid, status="paused")
            yield await self._list(uid, replace=True, note=texts.RM_PAUSED.format(title=row["title"]))
            return
        if op == "on":
            start = _local_start(row, zone)
            nxt = next_occurrence(start, row["rrule"], now) if row["rrule"] else (
                to_local(row["next_run_at"], zone) if row["next_run_at"] and to_local(row["next_run_at"], zone) > now
                else None)
            if nxt is None:
                yield await self._toast(uid, texts.RM_PAST)
                return
            await self._db(store.update, rid, status="active", ignored_streak=0, next_run_at=to_utc(nxt, zone))
            yield await self._list(uid, replace=True, note=texts.RM_RESUMED.format(title=row["title"],
                                                                                   when=fmt_dt(nxt, now.date())))
            return
        if op == "del":
            await self._db(store.delete, rid, uid)
            yield await self._list(uid, replace=True, note=texts.RM_DELETED.format(title=row["title"]))
            return
        if op == "ics":
            cal = Calendar(zone)
            cal.add_timed(f"reminder-{rid}@bizhackai", row["title"], _local_start(row, zone), row["rrule"],
                          description=(payload.get("material") or {}).get("url") or "")
            yield await self._info(uid, texts.RM_ICS_CAPTION, attachments=[
                Attachment(f"reminder-{rid}.ics", cal.render(), texts.RM_ICS_CAPTION)])
            return

    # ── список ────────────────────────────────────────────────────────────
    async def list_view(self, uid: int) -> AsyncIterator[Event]:
        yield await self._list(uid)

    async def _list(self, uid: int, replace: bool = False, note: str = "") -> Event:
        user = await self._settings(uid)
        zone = user["timezone"]
        now = local_now(zone)
        rows_db = await self._db(store.list_for_user, uid, ("once", "rrule", "digest"), ("active", "paused"))
        taxes = await self._db(store.tax_codes, uid)
        if not rows_db and not taxes:
            text = (note + "\n\n" if note else "") + texts.RM_NONE
            return await self._info(uid, text, [[Button("➕ Новое напоминание", "rml", "new"),
                                                 Button("📅 Налоговый календарь", "taxes", "show")]], replace=replace)
        lines = [note, ""] if note else []
        lines.append(texts.RM_LIST_HEAD)
        rows: list[list[Button]] = []
        for i, r in enumerate(rows_db[:10], start=1):
            when = fmt_dt(to_local(r["next_run_at"], zone), now.date()) if r["next_run_at"] else "—"
            state = " · ⏸ на паузе" if r["status"] == "paused" else ""
            freq = "подборка, " + freq_label(r["rrule"]) if r["kind"] == "digest" else freq_label(r["rrule"])
            lines.append(f"{i}. {r['title']} — {when} · {freq}{state}")
            toggle = (Button(f"▶️ {i}", "rma", f"on:{r['id']}") if r["status"] == "paused"
                      else Button(f"⏸ {i}", "rma", f"pause:{r['id']}"))
            rows.append([toggle, Button(f"🗑 {i}", "rma", f"del:{r['id']}")])
        if taxes:
            lines.append(f"📅 Налоговые сроки: напоминаю о {len(taxes)} — настроить в /taxes")
        rows = [rows[i] + rows[i + 1] if i + 1 < len(rows) else rows[i] for i in range(0, len(rows), 2)]
        rows.append([Button("➕ Новое", "rml", "new"), Button("📥 В календарь", "rml", "ics")])
        rows.append([Button("🔕 Отключить всё", "rml", "offall"), Button("⚙️ Настройки", "set", "show")])
        return await self._info(uid, "\n".join(lines), rows, replace=replace)

    async def _a_list(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        if arg == "new":
            state["rm"] = {"title": "", "local": None, "rule": None, "payload": {}, "wizard": True}
            state["await"] = "rm_title"
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.RM_ASK_TITLE)
            return
        if arg == "ics":
            user = await self._settings(uid)
            zone = user["timezone"]
            cal = Calendar(zone)
            for r in await self._db(store.list_for_user, uid, ("once", "rrule"), ("active",)):
                cal.add_timed(f"reminder-{r['id']}@bizhackai", r["title"], _local_start(r, zone), r["rrule"])
            codes = await self._db(store.tax_codes, uid)
            if codes:
                self._tax_ics(cal, profile, codes, local_now(zone).date())
            yield await self._info(uid, texts.RM_ICS_CAPTION,
                                   attachments=[Attachment("bizhackai-reminders.ics", cal.render(), texts.RM_ICS_CAPTION)])
            return
        if arg == "offall":
            yield await self._info(uid, texts.RM_OFF_ALL_CONFIRM,
                                   [[Button("Да, отключить", "rml", "offok"), Button("Отмена", "rml", "back")]],
                                   replace=True)
            return
        if arg == "offok":
            await self._db(store.set_status_all, uid, "off", ("once", "rrule", "tax", "digest"))
            await self._db(store.update_user, uid, proactive_mode="mine")
            await self._event(uid, "reminder_disabled", {"all": True})
            yield await self._info(uid, texts.RM_OFF_ALL_DONE, replace=True)
            return
        yield await self._list(uid, replace=arg == "back")

    # ── налоговый календарь ───────────────────────────────────────────────
    async def taxes_view(self, uid: int, profile: dict) -> AsyncIterator[Event]:
        async for ev in self._a_taxes(uid, "show", {}, profile):
            yield ev

    async def _a_taxes(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        values = {slot: v["value"] for slot, v in profile.items()}
        op, _, param = arg.partition(":")
        if op == "reg":  # сменить режим прямо из календаря
            rows = [[Button(("✅ " if values.get("tax_regime") == v else "") + VALUE_LABELS["tax_regime"][v],
                            "taxes", f"r={v}")] for v in CLARIFY_OPTIONS["tax_regime"]]
            yield await self._info(uid, texts.TAX_PICK_REGIME, rows, replace=True)
            return
        if op.startswith("r="):  # выбор режима прямо из календаря
            regime = op[2:]
            if regime in VALUE_LABELS["tax_regime"]:
                changed = values.get("tax_regime") not in (None, regime)
                await self._db(repo.save_slot, uid, "tax_regime", regime, "button")
                values["tax_regime"] = regime
                if changed:  # сроки старого режима больше не нужны — оставляем подписку только на подходящие
                    await self._db(_retire_taxes, uid, {e.code for e in self.cal.events_for(_tax_profile(values))})
            op = "show"
        if "tax_regime" not in values:
            rows = [[Button(VALUE_LABELS["tax_regime"][v], "taxes", f"r={v}")] for v in CLARIFY_OPTIONS["tax_regime"]]
            yield await self._info(uid, texts.TAX_NEED_REGIME, rows)
            return
        user = await self._settings(uid)
        zone = user["timezone"]
        today = local_now(zone).date()
        not_registered = values.get("legal_form") == "none"
        values = _tax_profile(values)
        events = self.cal.events_for(values)
        subscribed = await self._db(store.tax_codes, uid)

        if op == "sub":
            first = await self._subscribe(uid, values, user, {e.code for e in events})
            await self._event(uid, "tax_calendar_subscribed", {"events": len(events)})
            when = fmt_dt(first, today) if first else "—"
            yield await self._info(uid, texts.TAX_SUBSCRIBED.format(
                days=self.cal.days_before, before=self.cal.before_hour, due=f"{self.cal.due_hour:02d}", when=when),
                [[Button("⚙️ Выбрать сроки", "taxes", "pick"), Button("📥 В календарь", "taxes", "ics")]])
            return
        if op == "unsub":
            await self._db(store.set_status_all, uid, "off", ("tax",))
            await self._event(uid, "reminder_disabled", {"kind": "tax", "all": True})
            yield await self._info(uid, texts.TAX_UNSUBSCRIBED, replace=True)
            return
        if op == "t" and param in self.cal.by_code:
            if param in subscribed:
                await self._db(_tax_off, uid, param)
                subscribed.discard(param)
            else:
                await self._subscribe(uid, values, user, {param})
                subscribed.add(param)
            op = "pick"
            replace = True
        else:
            replace = False
        if op == "pick":
            rows = [[Button(("✅ " if e.code in subscribed else "▫️ ") + _short(e.title, 40), "taxes", f"t:{e.code}")]
                    for e in events]
            rows.append([Button("Готово", "taxes", "show")])
            yield await self._info(uid, texts.TAX_PICK, rows, replace=replace or arg == "pick")
            return
        if op == "ics":
            cal = Calendar(zone)
            self._tax_ics(cal, values, {e.code for e in events}, today)
            yield await self._info(uid, texts.RM_ICS_CAPTION,
                                   attachments=[Attachment("bizhackai-taxes.ics", cal.render(), texts.RM_ICS_CAPTION)])
            return

        # show
        who = ", ".join(label(s, values[s]) for s in ("legal_form", "tax_regime") if s in values
                        and not (s == "legal_form" and values[s] in ("npd", "none")))
        if values.get("has_employees") == "yes":
            who += ", с сотрудниками"
        lines = [texts.TAX_HEAD.format(who=who), texts.TAX_CHANGE_HINT]
        if not_registered:
            lines.append(texts.TAX_NOT_REGISTERED)
        dues = self.cal.upcoming(values, today)
        if dues:
            lines.append(texts.TAX_NEAREST)
            for d in dues:
                shift = texts.TAX_SHIFT.format(nominal=fmt_date(d.nominal, today, False)) if d.shifted else ""
                mark = "🔔 " if d.event.code in subscribed else "• "
                lines.append(f"{mark}{fmt_date(d.date, today)} — {d.event.title} {d.period}{shift}")
        elif not events:
            lines.append(texts.TAX_NO_DATES)
        else:
            lines.append(texts.TAX_EMPTY)
        note = self.cal.note_for(values)
        if note:
            lines.append("\n" + note)
        missing = [m for m in self.cal.missing_slots(values) if m != "tax_regime"]
        if not_registered:
            missing = ["legal_form"]
        if missing:
            what = " и ".join({"legal_form": "форму бизнеса (ИП или ООО)",
                               "has_employees": "есть ли сотрудники"}[m] for m in missing)
            lines.append("\n" + texts.TAX_MISSING.format(what=what))
        lines.append("\n" + texts.TAX_AS_OF.format(date=self.cal.as_of))
        rows: list[list[Button]] = []
        if events:
            if subscribed:
                rows.append([Button("⚙️ Выбрать сроки", "taxes", "pick"), Button("🔕 Не напоминать", "taxes", "unsub")])
            else:
                rows.append([Button("🔔 Напоминать о сроках", "taxes", "sub")])
            rows.append([Button("📥 В календарь", "taxes", "ics")])
        rows.append([Button("✏️ Сменить режим", "taxes", "reg")])
        for m in missing:
            rows.append([Button(f"✏️ {SLOT_LABELS[m]}", "prof", m)])
        materials = self._tax_materials([d.event for d in dues] or events)
        yield await self._info(uid, "\n".join(lines), rows, materials=materials, materials_title="Разобраться подробнее",
                               links=[{"title": "Налоговый календарь ФНС", "url": self.cal.official_url}])

    async def _subscribe(self, uid: int, values: dict, user: dict, codes: set[str]) -> datetime | None:
        zone = user["timezone"]
        now = local_now(zone)
        first: datetime | None = None
        for code in codes:
            event = self.cal.by_code.get(code)
            if not event or not self.cal.applies(event, values):
                continue
            fire = self.cal.next_fire(event, now)
            if not fire:
                continue
            moment = after_quiet(fire[0], user["quiet_start"], user["quiet_end"])
            await self._db(store.create, uid, "tax", event.title, start_at=to_utc(moment, zone),
                           next_run_at=to_utc(moment, zone), payload={}, tax_event_code=code)
            first = moment if first is None or moment < first else first
        return first

    def _tax_materials(self, events: list) -> list[Material]:
        out: list[Material] = []
        seen: set[str] = set()
        for e in events:
            for uid in e.materials:
                item = self.core.catalog.get(uid)
                if item and uid not in seen and item.access == "open" and len(out) < 3:
                    seen.add(uid)
                    out.append(Material(item.uid, item.item_type, item.title, item.url, item.access,
                                        reason=_TYPE_LABEL.get(item.item_type, "")))
        return out

    def _tax_ics(self, cal: Calendar, values: dict, codes: set[str], today: date) -> None:
        for e in self.cal.events_for(values):
            if e.code not in codes:
                continue
            for d in self.cal.dues(e, today, today + timedelta(days=365)):
                cal.add_allday(f"tax-{e.code}-{d.date:%Y%m%d}@bizhackai", f"{e.title} {d.period}", d.date,
                               description=f"Срок по данным на {self.cal.as_of}. Сверяйтесь с {self.cal.official_url}",
                               alarm_days=self.cal.days_before)

    # ── настройки ─────────────────────────────────────────────────────────
    async def settings_view(self, uid: int) -> AsyncIterator[Event]:
        yield await self._settings_answer(uid)

    async def _settings_answer(self, uid: int, replace: bool = False, note: str = "") -> Event:
        user = await self._settings(uid)
        quiet = (texts.QUIET_NONE if user["quiet_start"] == user["quiet_end"]
                 else f"{user['quiet_start']:02d}:00–{user['quiet_end']:02d}:00")
        text = texts.SETTINGS_HEAD + "\n" + texts.SETTINGS_BODY.format(
            tz=tz_label(user["timezone"]), quiet=quiet, mode=texts.PROACTIVE_MODES.get(user["proactive_mode"], "—"),
            cap=self.s.env.reminders_per_day)
        if user["proactive_mode"] == "off":
            text += "\n\n" + texts.PROACTIVE_OFF_WARN
        if note:
            text = note + "\n\n" + text
        rows = [[Button("🕒 Часовой пояс", "set", "tz"), Button("🌙 Тихие часы", "set", "q")],
                [Button("📬 Что присылать", "set", "m")],
                [Button("⏰ Мои напоминания", "rml"), Button("📅 Налоги", "taxes", "show")]]
        return await self._info(uid, text, rows, replace=replace)

    async def _a_settings(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        key, _, value = arg.partition("=")
        if key in ("tz", "q") and value == "c":
            state["await"] = "set_tz" if key == "tz" else "set_quiet"
            state["await_strict"] = True
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.SETTINGS_TZ_ASK if key == "tz" else texts.SETTINGS_QUIET_ASK)
            return
        if key == "tz" and not value:
            rows = [[Button(tz_label(z), "set", f"tz={i}") for i, (z, _) in enumerate(TIMEZONES[j:j + 2], start=j)]
                    for j in range(0, len(TIMEZONES), 2)]
            rows.append([Button("✏️ Другой город или UTC", "set", "tz=c")])
            state["await"], state["await_at"] = "set_tz", time.time()  # «Пермь» или «UTC+5» поймём и без кнопки
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.SETTINGS_TZ, rows, replace=True)
            return
        if key == "tz" and value.isdigit() and int(value) < len(TIMEZONES):
            zone = TIMEZONES[int(value)][0]
            await self._db(store.update_user, uid, timezone=zone)
            await self._db(_reschedule_all, uid, self.cal)
            yield await self._settings_answer(uid, replace=True, note=texts.SETTINGS_SAVED)
            return
        if key == "q" and not value:
            rows = [[Button(f"{a:02d}:00–{b:02d}:00" if a != b else texts.QUIET_NONE.capitalize(), "set", f"q={i}")]
                    for i, (a, b) in enumerate(_QUIET_OPTIONS)]
            rows.append([Button("✏️ Своё время", "set", "q=c")])
            state["await"], state["await_at"] = "set_quiet", time.time()  # «20:00-7:00» текстом тоже сработает
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.SETTINGS_QUIET, rows, replace=True)
            return
        if key == "q" and value.isdigit() and int(value) < len(_QUIET_OPTIONS):
            a, b = _QUIET_OPTIONS[int(value)]
            await self._db(store.update_user, uid, quiet_start=a, quiet_end=b)
            await self._db(_reschedule_all, uid, self.cal)
            yield await self._settings_answer(uid, replace=True, note=texts.SETTINGS_SAVED)
            return
        if key == "m" and not value:
            rows = [[Button(t[:1].upper() + t[1:], "set", f"m={k}")] for k, t in texts.PROACTIVE_MODES.items()]
            yield await self._info(uid, texts.SETTINGS_MODE, rows, replace=True)
            return
        if key == "m" and value in texts.PROACTIVE_MODES:
            await self.set_mode(uid, value)
            yield await self._settings_answer(uid, replace=True, note=texts.SETTINGS_SAVED)
            return
        yield await self._settings_answer(uid, replace=True)

    async def _settings_input(self, uid: int, awaiting: str, text: str, state: dict,
                              strict: bool) -> AsyncIterator[Event]:
        if awaiting == "set_quiet":
            parsed = parse_quiet(text)
            if parsed:
                a, b = parsed
                await self._db(store.update_user, uid, quiet_start=a, quiet_end=b)
                await self._db(_reschedule_all, uid, self.cal)
                await self._db(repo.save_session, uid, state)
                await self._event(uid, "settings_changed", {"quiet": [a, b], "typed": True})
                note = texts.QUIET_SAVED_NONE if a == b else texts.QUIET_SAVED.format(start=a, end=b)
                yield await self._settings_answer(uid, note=note)
                return
        else:
            zone = parse_timezone(text)
            if zone:
                await self._db(store.update_user, uid, timezone=zone)
                await self._db(_reschedule_all, uid, self.cal)
                await self._db(repo.save_session, uid, state)
                await self._event(uid, "settings_changed", {"timezone": zone, "typed": True})
                yield await self._settings_answer(uid, note=texts.TZ_SAVED.format(tz=tz_label(zone)))
                return
        if strict and not _is_other_question(text):
            state["await"], state["await_strict"] = awaiting, True
            await self._db(repo.save_session, uid, state)
            yield await self._info(uid, texts.QUIET_BAD if awaiting == "set_quiet" else texts.TZ_BAD)
        # иначе это не ответ на меню — ядро обработает сообщение как обычное

    async def set_mode(self, uid: int, mode: str) -> None:
        await self._db(store.update_user, uid, proactive_mode=mode)
        user = await self._settings(uid)
        if mode in _DIGEST_RULES:
            zone = user["timezone"]
            now = local_now(zone)
            start = now.replace(hour=10, minute=0)
            rule = _DIGEST_RULES[mode]
            first = next_occurrence(start, rule, now)
            first = after_quiet(first, user["quiet_start"], user["quiet_end"])
            title = "Подборка " + ("недели" if mode == "weekly" else "месяца")
            await self._db(store.create, uid, "digest", title, start_at=to_utc(start, zone),
                           next_run_at=to_utc(first, zone), rrule=rule,
                           payload={"local": start.isoformat(timespec="minutes")})
        else:
            await self._db(store.set_status_all, uid, "off", ("digest",))
        await self._event(uid, "proactive_mode_set", {"mode": mode})

    # ── демо ──────────────────────────────────────────────────────────────
    async def demo_view(self, uid: int) -> AsyncIterator[Event]:
        async for ev in self._a_demo(uid, "", {}, {}):
            yield ev

    async def _a_demo(self, uid: int, arg: str, state: dict, profile: dict) -> AsyncIterator[Event]:
        if not self.s.env.demo_mode:
            yield await self._info(uid, texts.DEMO_OFF)
            return
        user = await self._settings(uid)
        zone = user["timezone"]
        now = local_now(zone)
        if arg == "rm":
            start = now + timedelta(minutes=1)
            rid = await self._db(store.create, uid, "rrule", texts.RM_DEMO_TAG + texts.DEMO_REMINDER,
                                 start_at=to_utc(start, zone), next_run_at=to_utc(start, zone),
                                 rrule="FREQ=MINUTELY;INTERVAL=2;COUNT=3",
                                 payload={"demo": True, "local": start.isoformat(timespec="minutes")})
            await self._event(uid, "reminder_created", {"reminder_id": rid, "kind": "rrule", "demo": True})
            yield await self._info(uid, texts.DEMO_SET)
            return
        if arg == "tax":
            values = _tax_profile({slot: v["value"] for slot, v in profile.items()})
            events = self.cal.events_for(values)
            if not events:
                yield await self._info(uid, texts.TAX_NEED_REGIME, [[Button("📅 Налоговый календарь", "taxes", "show")]])
                return
            await self._subscribe(uid, values, user, {e.code for e in events})
            moment = to_utc(now + timedelta(minutes=1), zone)
            await self._db(_tax_soon, uid, events[0].code, moment)
            yield await self._info(uid, "Через минуту придёт налоговое напоминание: " + events[0].title + ".")
            return
        if arg == "dg":
            await self.set_mode(uid, "weekly")
            await self._db(_digest_soon, uid, to_utc(now + timedelta(minutes=1), zone))
            yield await self._info(uid, "Через минуту придёт подборка — как её получают раз в неделю.")
            return
        if arg == "p":
            rows = [[Button(_short(p["name"], 40), "demo", f"p={p['id']}")] for p in load_personas()]
            yield await self._info(uid, "Выберите персону:", rows, replace=True)
            return
        if arg.startswith("p="):
            persona = next((p for p in load_personas() if p["id"] == arg[2:]), None)
            if not persona:
                return
            await self._db(_reset_profile, uid)
            for slot, value in (persona.get("profile") or {}).items():
                await self._db(repo.save_slot, uid, slot, str(value), "demo")
            await self._event(uid, "demo_persona", {"persona": persona["id"]})
            yield await self._info(uid, texts.DEMO_PERSONA.format(name=persona["name"]), replace=True)
            return
        if arg == "reset":
            await self._db(_reset_profile, uid, True)
            yield await self._info(uid, texts.DEMO_RESET, replace=True)
            return
        rows = [[Button("⏰ Напоминание через минуту", "demo", "rm")],
                [Button("📅 Налоговое напоминание", "demo", "tax"), Button("📬 Подборка", "demo", "dg")],
                [Button("👤 Персона", "demo", "p"), Button("🧹 Сбросить профиль", "demo", "reset")]]
        yield await self._info(uid, texts.DEMO_HEAD, rows)

    # ── сообщение от планировщика ─────────────────────────────────────────
    def compose(self, conn: psycopg.Connection, user: dict, items: list[dict]) -> Answer | None:
        """Сообщение по наступившим напоминаниям пользователя. Несколько — объединяются в одно."""
        zone = user["timezone"]
        today = local_now(zone).date()
        parts: list[tuple[str, list[list[Button]], list[Material]]] = []
        for it in items:
            built = self._compose_one(conn, user, it, today)
            if built:
                parts.append(built)
        if not parts:
            return None
        if len(parts) == 1:
            text, rows, materials = parts[0]
            return Answer(kind="reminder", text=text, buttons=rows, materials=materials, materials_title="Материалы")
        lines = [texts.RM_FIRE_MERGED]
        rows: list[list[Button]] = []
        materials: list[Material] = []
        for (text, item_rows, mats), it in zip(parts, items):
            lines.append("• " + text.split("\n")[0].replace("⏰ Напоминание: ", "").replace("📅 ", ""))
            done = next((b for r in item_rows for b in r if b.arg.startswith(("done:", "paid:"))), None)
            if done and len(rows) < 4:
                rows.append([Button(f"✓ {_short(it['title'])}", done.action, done.arg)])
            materials.extend(mats)
        rows.append([Button("⚙️ Мои напоминания", "rml")])
        return Answer(kind="reminder", text="\n".join(lines), buttons=rows, materials=materials[:4],
                      materials_title="Материалы")

    def _compose_one(self, conn: psycopg.Connection, user: dict, it: dict, today: date
                     ) -> tuple[str, list[list[Button]], list[Material]] | None:
        rid, payload = it["id"], it.get("payload") or {}
        if it.get("_autopause"):
            rows = [[Button("🐢 Реже", "rma", f"rr:{rid}"), Button("▶️ Оставить", "rma", f"keep:{rid}")],
                    [Button("🔕 Отключить", "rma", f"off:{rid}")]]
            return texts.RM_AUTOPAUSE.format(title=it["title"]), rows, []
        if it["kind"] == "tax":
            due: Due = it["_due"]
            period = due.period
            if it["_stage"] == "before":
                days = (due.date - today).days
                text = texts.TAX_FIRE_BEFORE.format(days=days, days_word=_days_word(days),
                                                    date=fmt_date(due.date, today), title=due.event.title,
                                                    period=period)
            else:
                text = texts.TAX_FIRE_DUE.format(title=due.event.title, period=period)
            rows = [[Button("✓ Уже сделал(а)", "rma", f"paid:{rid}"), Button("🔕 Не напоминать", "rma", f"off:{rid}")],
                    [Button("📅 Все сроки", "taxes", "show")]]
            return text, rows, self._tax_materials([due.event])[:1]
        if it["kind"] == "digest":
            return self._digest(conn, user, it, today)
        text = texts.RM_FIRE.format(title=it["title"])
        if it.get("_next"):
            text += "\n" + texts.RM_FIRE_NEXT.format(when=fmt_dt(it["_next"], today))
        material = payload.get("material")
        mats = [Material(material["uid"], material.get("type", ""), material["title"], material.get("url"),
                         "open", reason=_TYPE_LABEL.get(material.get("type", ""), ""))] if material else []
        rows = [[Button("✓ Изучил(а)" if material else "✓ Готово", "rma", f"done:{rid}"),
                 Button("⏰ Отложить", "rma", f"snz:{rid}")]]
        last = [Button("🔕 Отключить", "rma", f"off:{rid}")]
        if it["rrule"]:
            last.insert(0, Button("🐢 Реже", "rma", f"rr:{rid}"))
        rows.append(last)
        return text, rows, mats

    def _digest(self, conn: psycopg.Connection, user: dict, it: dict, today: date
                ) -> tuple[str, list[list[Button]], list[Material]] | None:
        uid = user["id"]
        state = repo.load_session(conn, uid)
        profile = {slot: v["value"] for slot, v in repo.load_profile(conn, uid).items()}
        payload = dict(it.get("payload") or {})
        sent = set(payload.get("sent") or [])
        shown = set((state.get("shown") or {}).keys())
        topics = [t for t, _ in sorted((state.get("topics") or {}).items(), key=lambda kv: -kv[1])]
        picks = self._digest_items(topics, sent | shown, profile)
        dues = self.cal.upcoming(profile, today, days=60, limit=1) if "tax_regime" in profile else []
        if not picks and not dues:
            return None
        period = "недели" if "WEEKLY" in (it["rrule"] or "") else "месяца"
        lines = [texts.DIGEST_HEAD.format(period=period)]
        if not picks:
            lines.append(texts.DIGEST_EMPTY)
        if dues:
            lines.append(texts.DIGEST_TAX.format(date=fmt_date(dues[0].date, today), title=dues[0].event.title))
        payload["sent"] = (list(payload.get("sent") or []) + [m.item_uid for m in picks])[-80:]
        store.update(conn, it["id"], payload=payload)
        rows = [[Button("🐢 Реже", "rma", f"rr:{it['id']}"), Button("🔕 Отключить подборку", "rma", f"off:{it['id']}")]]
        return "\n".join(lines), rows, picks

    def _digest_items(self, topics: list[str], exclude: set[str], profile: dict, limit: int = 3) -> list[Material]:
        catalog = self.core.catalog
        wanted = set(topics[:4])
        regime_words = {"npd": "самозанят", "psn": "патент", "ausn": "аусн", "usn_income": "усн",
                        "usn_income_expense": "усн", "usn": "усн", "osno": "ндс"}
        word = regime_words.get(profile.get("tax_regime", ""))
        scored: list[tuple[float, Any]] = []
        for item in catalog.items.values():
            if (item.item_type not in _DIGEST_TYPES or item.access != "open" or not item.recommendable
                    or item.uid in exclude):
                continue
            item_topics = {canonical_topic(t) for t in item.topics} - {None}
            score = 0.0
            if wanted & item_topics:
                score += 1.0
            if word and word in item.title.lower():
                score += 0.6
            if score == 0 and wanted:
                continue
            score += 0.3 * catalog.popularity_score(item)
            scored.append((score, item))
        scored.sort(key=lambda x: -x[0])
        out: list[Material] = []
        used_types: dict[str, int] = {}
        for _, item in scored:
            if used_types.get(item.item_type, 0) >= 2:
                continue
            used_types[item.item_type] = used_types.get(item.item_type, 0) + 1
            out.append(Material(item.uid, item.item_type, item.title, item.url, item.access,
                                reason=_TYPE_LABEL.get(item.item_type, "")))
            if len(out) >= limit:
                break
        return out


# ── вспомогательные функции (синхронные, для потоков) ─────────────────────
def parse_llm_json(raw: str, now: datetime) -> When | None:
    match = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    try:
        day = datetime.strptime(data["date"], "%Y-%m-%d") if data.get("date") else now.replace(
            hour=0, minute=0, second=0, microsecond=0)
        has_time = bool(data.get("time"))
        hh, mm = (int(x) for x in data["time"].split(":")) if has_time else (10, 0)
        start = day.replace(hour=hh, minute=mm)
    except (ValueError, TypeError, KeyError):
        return None
    if not data.get("date") and not has_time:
        return None
    if start <= now and data.get("repeat", "none") == "none":
        if data.get("date"):
            return None
        start += timedelta(days=1)
    rule = {"daily": "FREQ=DAILY", "weekdays": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
            "weekly": f"FREQ=WEEKLY;BYDAY={WEEKDAYS[start.weekday()]}",
            "monthly": monthly_rule(start.day)}.get(str(data.get("repeat") or "none"))
    title = str(data.get("title") or "").strip()[:120]
    return When(start=start, rrule=rule, has_time=has_time, title=title[:1].upper() + title[1:])


def _is_other_question(text: str) -> bool:
    """Человек не отвечает мастеру, а спрашивает о другом: «Как платить налоги?»."""
    if parse(text, local_now("Europe/Moscow")) or parse_quiet(text) or parse_timezone(text):
        return False
    return "?" in text or (looks_like_question(text) and is_business(text))


def _tax_profile(values: dict[str, str]) -> dict[str, str]:
    """Профиль для календаря. «Ещё не оформлен» — сроки режима после регистрации, без сроков за сотрудников
    и без сроков, зависящих от формы (ИП/ООО): их покажем, когда форма появится в профиле."""
    if values.get("legal_form") != "none":
        return values
    return {k: v for k, v in values.items() if k not in ("legal_form", "has_employees")}


def _retire_taxes(conn: psycopg.Connection, uid: int, keep: set[str]) -> None:
    conn.execute("""UPDATE app.reminders SET status = 'off', updated_at = now()
                    WHERE user_id = %s AND kind = 'tax' AND status = 'active' AND NOT (tax_event_code = ANY(%s))""",
                 (uid, list(keep)))


def _retarget(rule: str, start: datetime) -> str:
    """После смены времени у «еженедельно» и «ежемесячно» день берётся из нового времени."""
    if rule.startswith("FREQ=WEEKLY") and rule.count(",") == 0:
        return re.sub(r"BYDAY=[A-Z]{2}", f"BYDAY={WEEKDAYS[start.weekday()]}", rule)
    if rule.startswith("FREQ=MONTHLY"):
        m = re.search(r"INTERVAL=(\d+)", rule)
        return monthly_rule(start.day, int(m.group(1)) if m else 1)
    return rule


def _local_start(row: dict, zone: str) -> datetime:
    local = (row.get("payload") or {}).get("local")
    if local:
        return datetime.fromisoformat(local)
    return to_local(row["start_at"], zone)


def _tax_off(conn: psycopg.Connection, uid: int, code: str) -> None:
    conn.execute("""UPDATE app.reminders SET status = 'off', updated_at = now()
                    WHERE user_id = %s AND kind = 'tax' AND tax_event_code = %s""", (uid, code))


def _tax_soon(conn: psycopg.Connection, uid: int, code: str, moment: datetime) -> None:
    conn.execute("""UPDATE app.reminders SET next_run_at = %s, payload = payload || '{"demo": true}'
                    WHERE user_id = %s AND kind = 'tax' AND tax_event_code = %s""", (moment, uid, code))


def _digest_soon(conn: psycopg.Connection, uid: int, moment: datetime) -> None:
    conn.execute("""UPDATE app.reminders SET next_run_at = %s, payload = payload || '{"demo": true}'
                    WHERE user_id = %s AND kind = 'digest'""", (moment, uid))


def _reset_profile(conn: psycopg.Connection, uid: int, everything: bool = False) -> None:
    conn.execute("DELETE FROM app.profile_slots WHERE user_id = %s", (uid,))
    if everything:
        conn.execute("DELETE FROM app.reminders WHERE user_id = %s", (uid,))
        conn.execute("DELETE FROM app.learning_plans WHERE user_id = %s", (uid,))
        conn.execute("UPDATE app.sessions SET state = '{}' WHERE user_id = %s", (uid,))


def _reschedule_all(conn: psycopg.Connection, uid: int, cal: TaxCalendar) -> None:
    """После смены пояса или тихих часов: «19:00» остаётся 19:00 по новому местному времени."""
    user = store.user_settings(conn, uid)
    zone = user["timezone"]
    now = local_now(zone)
    for r in store.list_for_user(conn, uid, ("once", "rrule", "digest", "tax"), ("active",)):
        payload = r["payload"] or {}
        if r["kind"] == "tax":
            event = cal.by_code.get(r["tax_event_code"] or "")
            paid = payload.get("paid_due")
            fire = event and cal.next_fire(event, now, skip_due=date.fromisoformat(paid) if paid else None)
            nxt = after_quiet(fire[0], user["quiet_start"], user["quiet_end"]) if fire else None
        else:
            start = _local_start(r, zone)
            if r["kind"] == "once":
                nxt = start if start > now else None
            else:
                nxt = next_occurrence(start, r["rrule"], now)
            if nxt and (r["kind"] == "digest" or payload.get("learn")):
                nxt = after_quiet(nxt, user["quiet_start"], user["quiet_end"])
        store.update(conn, r["id"], next_run_at=to_utc(nxt, zone) if nxt else None,
                     **({} if nxt else {"status": "done"}))
