"""Расписание напоминаний: следующая дата по RRULE, тихие часы, подписи частоты и дат по-русски.

Все вычисления — в местном времени пользователя без пояса (naive), пояс прикладывается в конце.
Так «каждый вторник в 19:00» остаётся 19:00 и после смены часового пояса в настройках.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr

from .timeparse import WEEKDAYS, monthly_rule

_WD_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
_WD_ACC = ["по понедельникам", "по вторникам", "по средам", "по четвергам", "по пятницам", "по субботам",
           "по воскресеньям"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]

# Часовые пояса России — кнопками в /settings.
TIMEZONES = [
    ("Europe/Kaliningrad", "Калининград"), ("Europe/Moscow", "Москва"), ("Europe/Samara", "Самара"),
    ("Asia/Yekaterinburg", "Екатеринбург"), ("Asia/Omsk", "Омск"), ("Asia/Novosibirsk", "Новосибирск"),
    ("Asia/Krasnoyarsk", "Красноярск"), ("Asia/Irkutsk", "Иркутск"), ("Asia/Yakutsk", "Якутск"),
    ("Asia/Vladivostok", "Владивосток"), ("Asia/Magadan", "Магадан"), ("Asia/Kamchatka", "Камчатка"),
]


def tz(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Europe/Moscow")
    except Exception:
        return ZoneInfo("Europe/Moscow")


def tz_label(name: str) -> str:
    offset = datetime.now(tz(name)).utcoffset() or timedelta(0)
    hours = int(offset.total_seconds() // 3600)
    title = dict(TIMEZONES).get(name)
    return f"{title} (UTC{hours:+d})" if title else f"UTC{hours:+d}"


def local_now(zone: str | None) -> datetime:
    return datetime.now(tz(zone)).replace(tzinfo=None, second=0, microsecond=0)


def to_utc(local: datetime, zone: str | None) -> datetime:
    return local.replace(tzinfo=tz(zone)).astimezone(timezone.utc)


def to_local(moment: datetime, zone: str | None) -> datetime:
    return moment.astimezone(tz(zone)).replace(tzinfo=None)


def occurrences(start: datetime, rule: str | None, after: datetime, count: int = 1,
                inclusive: bool = False) -> list[datetime]:
    """Ближайшие срабатывания после after (местное время). Для разового — само время, если оно впереди."""
    if not rule:
        ok = start >= after if inclusive else start > after
        return [start] if ok else []
    rr = rrulestr(f"RRULE:{rule}", dtstart=start)
    out: list[datetime] = []
    current = rr.after(after, inc=inclusive)
    while current is not None and len(out) < count:
        out.append(current)
        current = rr.after(current)
    return out


def next_occurrence(start: datetime, rule: str | None, after: datetime, inclusive: bool = False) -> datetime | None:
    found = occurrences(start, rule, after, 1, inclusive)
    return found[0] if found else None


def in_quiet(moment: datetime, quiet_start: int, quiet_end: int) -> bool:
    if quiet_start == quiet_end:
        return False
    h = moment.hour
    if quiet_start > quiet_end:  # через полночь: 22–09
        return h >= quiet_start or h < quiet_end
    return quiet_start <= h < quiet_end


def after_quiet(moment: datetime, quiet_start: int, quiet_end: int) -> datetime:
    """Если время попадает в тихие часы — переносим на их окончание."""
    if not in_quiet(moment, quiet_start, quiet_end):
        return moment
    end = moment.replace(hour=quiet_end, minute=0, second=0, microsecond=0)
    if end <= moment:
        end += timedelta(days=1)
    return end


def fmt_dt(moment: datetime, today: date | None = None, with_weekday: bool = True) -> str:
    """«сегодня в 19:00», «завтра в 10:00», «пт, 20 ноября в 19:00»."""
    today = today or date.today()
    clock = f"{moment.hour:02d}:{moment.minute:02d}"
    d = moment.date()
    if d == today:
        return f"сегодня в {clock}"
    if d == today + timedelta(days=1):
        return f"завтра в {clock}"
    return f"{fmt_date(d, today, with_weekday)} в {clock}"


def fmt_date(d: date, today: date | None = None, with_weekday: bool = True) -> str:
    today = today or date.today()
    year = f" {d.year}" if d.year != today.year else ""
    wd = f"{_WD_SHORT[d.weekday()]}, " if with_weekday else ""
    return f"{wd}{d.day} {MONTHS_GEN[d.month - 1]}{year}"


def _parts(rule: str) -> dict[str, str]:
    return dict(p.split("=", 1) for p in rule.split(";") if "=" in p)


def freq_label(rule: str | None) -> str:
    if not rule:
        return "один раз"
    p = _parts(rule)
    freq, interval = p.get("FREQ"), int(p.get("INTERVAL", "1"))
    days = [WEEKDAYS.index(d) for d in p.get("BYDAY", "").split(",") if d in WEEKDAYS]
    if freq == "MINUTELY":
        return f"каждые {interval} мин"
    if freq == "HOURLY":
        return "каждый час" if interval == 1 else f"каждые {interval} ч"
    if freq == "DAILY":
        return "ежедневно" if interval == 1 else f"раз в {interval} дня"
    if freq == "WEEKLY":
        if days == [0, 1, 2, 3, 4]:
            return "по будням"
        if interval == 2:
            return "раз в две недели" + (f" ({_WD_SHORT[days[0]]})" if len(days) == 1 else "")
        if len(days) == 1:
            return f"еженедельно, {_WD_ACC[days[0]]}"
        if len(days) > 1:
            return f"{len(days)} раза в неделю ({', '.join(_WD_SHORT[d] for d in days)})"
        return "еженедельно"
    if freq == "MONTHLY":
        md = (p.get("BYMONTHDAY") or "").split(",")[-1]
        base = "ежемесячно" if interval == 1 else f"раз в {interval} месяца"
        if md == "31" or md == "-1":
            return f"{base}, в последний день месяца"
        if md and p.get("BYSETPOS"):
            return f"{base}, {md}-го числа (в феврале — в последний день)"
        return f"{base}, {md}-го числа" if md else base
    return "регулярно"


def rarer(rule: str | None, start: datetime) -> str | None:
    """«Реже»: ежедневно → раз в неделю, несколько дней в неделю → один, раз в неделю → раз в две недели,
    ежемесячно → раз в два месяца. None — реже некуда (разовое или уже редкое)."""
    if not rule:
        return None
    p = _parts(rule)
    freq, interval = p.get("FREQ"), int(p.get("INTERVAL", "1"))
    days = [d for d in p.get("BYDAY", "").split(",") if d]
    if freq in ("MINUTELY", "HOURLY"):
        return f"FREQ={freq};INTERVAL={interval * 2}"
    if freq == "DAILY":
        return f"FREQ=WEEKLY;BYDAY={WEEKDAYS[start.weekday()]}"
    if freq == "WEEKLY":
        if len(days) > 1:
            return f"FREQ=WEEKLY;BYDAY={days[0]}"
        if interval == 1:
            return f"FREQ=WEEKLY;INTERVAL=2;BYDAY={days[0] if days else WEEKDAYS[start.weekday()]}"
        return f"FREQ=MONTHLY;BYMONTHDAY={min(start.day, 28)}"
    if freq == "MONTHLY" and interval < 3:
        md = (p.get("BYMONTHDAY") or "").split(",")[-1]
        return monthly_rule(int(md), interval + 1) if md.isdigit() else f"FREQ=MONTHLY;INTERVAL={interval + 1}"
    return None


def valid_rule(rule: str | None) -> bool:
    if not rule:
        return True
    if not re.fullmatch(r"[A-Z]+=[A-Z0-9,+-]+(;[A-Z]+=[A-Z0-9,+-]+)*", rule):
        return False
    try:
        rrulestr(f"RRULE:{rule}", dtstart=datetime(2026, 1, 1))
        return True
    except (ValueError, TypeError):
        return False


# ── ввод настроек текстом ───────────────────────────────────────────────────
_QUIET_OFF = re.compile(r"\b(без\s+тих\w*|не\s+нужн\w*|выключ\w*|отключ\w*|убери\w*|нет)\b", re.I)
_RANGE = re.compile(r"(?:^|\bс\s*|\bот\s*)?(\d{1,2})(?:[:.](\d{2}))?\s*(?:ч(?:ас\w*)?\.?\s*)?"
                    r"(?:-|–|—|до|по)\s*(\d{1,2})(?:[:.](\d{2}))?", re.I)


def parse_quiet(text: str) -> tuple[int, int] | None:
    """«20:00-7:00», «20-7», «с 23:30 до 8», «без тихих часов» → (начало, конец) в целых часах.
    Начало округляется вниз, конец — вверх: тихие часы не становятся короче, чем просили."""
    text = (text or "").strip().lower()
    if _QUIET_OFF.search(text) and not re.search(r"\d", text):
        return 0, 0
    m = _RANGE.search(text)
    if not m:
        return None
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2) or 0), int(m.group(3)), int(m.group(4) or 0)
    if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
        return None
    start = h1 % 24
    end = (h2 + (1 if m2 else 0)) % 24
    if start == end:
        return None
    return start, end


# Города и сокращения → пояс. Смещения в России постоянные (без перехода на летнее время).
_CITY_TZ = {
    "калининград": "Europe/Kaliningrad",
    "москв": "Europe/Moscow", "мск": "Europe/Moscow", "петербург": "Europe/Moscow", "спб": "Europe/Moscow",
    "питер": "Europe/Moscow", "казан": "Europe/Moscow", "нижн": "Europe/Moscow", "ростов": "Europe/Moscow",
    "краснодар": "Europe/Moscow", "сочи": "Europe/Moscow", "воронеж": "Europe/Moscow", "волгоград": "Europe/Volgograd",
    "крым": "Europe/Simferopol", "симферопол": "Europe/Simferopol", "севастопол": "Europe/Simferopol",
    "самар": "Europe/Samara", "ижевск": "Europe/Samara", "ульяновск": "Europe/Ulyanovsk", "саратов": "Europe/Saratov",
    "астрахан": "Europe/Astrakhan",
    "екатеринбург": "Asia/Yekaterinburg", "пермь": "Asia/Yekaterinburg", "перми": "Asia/Yekaterinburg",
    "челябинск": "Asia/Yekaterinburg", "уф": "Asia/Yekaterinburg", "тюмен": "Asia/Yekaterinburg",
    "оренбург": "Asia/Yekaterinburg", "сургут": "Asia/Yekaterinburg", "курган": "Asia/Yekaterinburg",
    "омск": "Asia/Omsk",
    "новосибирск": "Asia/Novosibirsk", "томск": "Asia/Tomsk", "барнаул": "Asia/Barnaul",
    "кемеров": "Asia/Novokuznetsk", "новокузнецк": "Asia/Novokuznetsk",
    "красноярск": "Asia/Krasnoyarsk", "абакан": "Asia/Krasnoyarsk", "норильск": "Asia/Krasnoyarsk",
    "иркутск": "Asia/Irkutsk", "улан-удэ": "Asia/Irkutsk", "братск": "Asia/Irkutsk",
    "чит": "Asia/Chita", "якутск": "Asia/Yakutsk", "благовещенск": "Asia/Yakutsk",
    "владивосток": "Asia/Vladivostok", "хабаровск": "Asia/Vladivostok", "уссурийск": "Asia/Vladivostok",
    "южно-сахалинск": "Asia/Sakhalin", "сахалин": "Asia/Sakhalin",
    "магадан": "Asia/Magadan", "камчат": "Asia/Kamchatka", "петропавловск": "Asia/Kamchatka",
    "анадыр": "Asia/Anadyr", "чукот": "Asia/Anadyr",
}
_OFFSET_ZONE = {2: "Europe/Kaliningrad", 3: "Europe/Moscow", 4: "Europe/Samara", 5: "Asia/Yekaterinburg",
                6: "Asia/Omsk", 7: "Asia/Novosibirsk", 8: "Asia/Irkutsk", 9: "Asia/Yakutsk",
                10: "Asia/Vladivostok", 11: "Asia/Magadan", 12: "Asia/Kamchatka"}
_OFFSET = re.compile(r"(?:utc|gmt|мск|msk)?\s*([+-−])\s*(\d{1,2})\b", re.I)


def parse_timezone(text: str) -> str | None:
    """«UTC+5», «+7», «мск+4», «Пермь», «я в Хабаровске» → IANA-пояс. None — если не понятно."""
    low = (text or "").strip().lower().replace("ё", "е")
    m = _OFFSET.search(low)
    if m:
        n = int(m.group(2)) * (-1 if m.group(1) in "-−" else 1)
        if "мск" in low or "msk" in low:
            n += 3
        if n in _OFFSET_ZONE:
            return _OFFSET_ZONE[n]
        if -12 <= n <= 14:
            return f"Etc/GMT{-n:+d}"  # в базе tz знаки у Etc/GMT обратные
        return None
    for stem, zone in _CITY_TZ.items():
        if re.search(r"(?<![а-я])" + re.escape(stem), low):
            return zone
    return None
