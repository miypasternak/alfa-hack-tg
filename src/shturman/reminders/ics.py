"""Экспорт напоминаний и налоговых сроков в .ics — файл открывается в Google Календаре, Outlook,
Apple Calendar и «Яндекс Календаре».

Время — местное, с часовым поясом пользователя (TZID + VTIMEZONE): у повторяющихся событий день
недели должен считаться по местному времени, иначе «вторник 08:00» во Владивостоке стал бы понедельником
по UTC. В России нет перехода на летнее время, поэтому VTIMEZONE — с постоянным смещением."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PRODID = "-//BizHackAI//Reminders//RU"


def _esc(text: str) -> str:
    return re.sub(r"([,;\\])", r"\\\1", text).replace("\n", "\\n")


def _fold(line: str) -> list[str]:
    """RFC 5545: строки не длиннее 75 октетов, продолжение начинается с пробела."""
    out, buf = [], ""
    for ch in line:
        if len((buf + ch).encode("utf-8")) > 74:
            out.append(buf)
            buf = " " + ch
        else:
            buf += ch
    out.append(buf)
    return out


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


class Calendar:
    def __init__(self, zone: str = "Europe/Moscow") -> None:
        self.zone = zone
        self.events: list[list[str]] = []
        self.stamp = _utc(datetime.now(timezone.utc))
        self._timed = False

    def add_timed(self, uid: str, title: str, start: datetime, rule: str | None = None,
                  description: str = "", minutes: int = 15) -> None:
        """start — местное время пользователя без пояса."""
        self._timed = True
        end = start + timedelta(minutes=minutes)
        ev = [f"UID:{uid}", f"DTSTAMP:{self.stamp}", f"DTSTART;TZID={self.zone}:{start:%Y%m%dT%H%M%S}",
              f"DTEND;TZID={self.zone}:{end:%Y%m%dT%H%M%S}", f"SUMMARY:{_esc(title)}"]
        if rule:
            ev.append(f"RRULE:{rule}")
        if description:
            ev.append(f"DESCRIPTION:{_esc(description)}")
        ev += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(title)}", "TRIGGER:PT0M", "END:VALARM"]
        self.events.append(ev)

    def add_allday(self, uid: str, title: str, day: date, description: str = "", alarm_days: int = 3) -> None:
        ev = [f"UID:{uid}", f"DTSTAMP:{self.stamp}", f"DTSTART;VALUE=DATE:{day:%Y%m%d}",
              f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}", f"SUMMARY:{_esc(title)}"]
        if description:
            ev.append(f"DESCRIPTION:{_esc(description)}")
        ev += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(title)}",
               f"TRIGGER:-P{alarm_days}DT0H", "END:VALARM"]
        self.events.append(ev)

    def _vtimezone(self) -> list[str]:
        offset = datetime.now(ZoneInfo(self.zone)).utcoffset() or timedelta(0)
        minutes = int(offset.total_seconds() // 60)
        sign = "+" if minutes >= 0 else "-"
        hhmm = f"{sign}{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}"
        return ["BEGIN:VTIMEZONE", f"TZID:{self.zone}", "BEGIN:STANDARD", "DTSTART:19700101T000000",
                f"TZOFFSETFROM:{hhmm}", f"TZOFFSETTO:{hhmm}", f"TZNAME:UTC{sign}{abs(minutes) // 60}",
                "END:STANDARD", "END:VTIMEZONE"]

    def render(self) -> bytes:
        lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "METHOD:PUBLISH"]
        if self._timed:
            lines += self._vtimezone()
        for ev in self.events:
            lines += ["BEGIN:VEVENT", *ev, "END:VEVENT"]
        lines.append("END:VCALENDAR")
        folded: list[str] = []
        for line in lines:
            folded.extend(_fold(line))
        return ("\r\n".join(folded) + "\r\n").encode("utf-8")
