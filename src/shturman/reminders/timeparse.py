"""Разбор времени напоминания из русской фразы правилами — мгновенно и без обращения к модели.

«напомни завтра в 10 оплатить аренду», «через 2 часа позвонить бухгалтеру», «по вт и чт в 19:00
заниматься курсом», «каждое 25-е число сдавать отчёт», «в пятницу вечером», «15 декабря».
Если правила не нашли время, ядро может спросить служебную модель (JSON) или показать кнопки.
Время — местное для пользователя (naive datetime), часовой пояс подставляет вызывающий код.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

WEEKDAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]
_WD_STEMS = [("понедельн", 0), ("вторн", 1), ("сред", 2), ("четверг", 3), ("пятниц", 4), ("суббот", 5),
             ("воскресен", 6)]
_WD_SHORT = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
MONTHS = ["январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр", "октябр", "ноябр",
          "декабр"]
_MONTH_RX = (r"(январ[яь]|феврал[яь]|марта?|апрел[яь]|ма[яй]|июн[яь]|июл[яь]|августа?|сентябр[яь]|"
             r"октябр[яь]|ноябр[яь]|декабр[яь])")
_WORD_NUM = {"одну": 1, "один": 1, "одна": 1, "две": 2, "два": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6,
             "семь": 7, "десять": 10, "пятнадцать": 15, "двадцать": 20, "тридцать": 30, "полчаса": 30}
DEFAULT_HOUR = 10
_PARTS_OF_DAY = {"утром": 9, "утра": 9, "днём": 13, "днем": 13, "в обед": 13, "вечером": 19, "в полдень": 12,
                 "в полночь": 0}

_INTENT = re.compile(
    r"^\s*(пожалуйста[, ]+)?(напомни(те)?|напоминай(те)?|поставь(те)?\s+напоминани\w*|"
    r"создай(те)?\s+напоминани\w*|сделай(те)?\s+напоминани\w*|добавь(те)?\s+напоминани\w*)\b", re.I)


@dataclass
class When:
    start: datetime            # первое срабатывание, местное время без пояса
    rrule: str | None          # RRULE без DTSTART: FREQ=WEEKLY;BYDAY=TU,TH
    has_time: bool             # время названо явно (иначе DEFAULT_HOUR)
    title: str                 # о чём напомнить — фраза без слов про время


# «Напомни, какие сроки сдачи 3-НДФЛ?» — это вопрос («скажи ещё раз»), а не просьба о напоминании.
_ASKS = re.compile(r"^\s*[,—-]?\s*(пожалуйста[, ]+)?(как\w*|когда|чем|что|сколько|где|почему|зачем|кто|куда|откуда|"
                   r"нужн\w*\s+ли|можно\s+ли|надо\s+ли|обязан\w*\s+ли|в\s+ч[её]м|до\s+какого|с\s+какого|"
                   r"по\s+как\w+|в\s+как\w+|за\s+сколько)\b", re.I)


def is_reminder_request(text: str) -> bool:
    if not _INTENT.search(text or ""):
        return False
    rest = _LEAD.sub("", text or "").strip()
    if _ASKS.match(rest) or rest.endswith("?"):
        # вопрос — если только в нём нет даты, времени или периодичности («напомни завтра, что купить?»)
        return parse(text, datetime.now()) is not None
    return True


def monthly_rule(md: int, interval: int = 1) -> str:
    """Ежемесячно в день md. 29–31 числа: в коротких месяцах — в последний день месяца, а не пропуск."""
    base = "FREQ=MONTHLY" + (f";INTERVAL={interval}" if interval > 1 else "")
    if md <= 28:
        return f"{base};BYMONTHDAY={md}"
    return f"{base};BYMONTHDAY={','.join(str(d) for d in range(28, md + 1))};BYSETPOS=-1"


def _rx(p: str) -> re.Pattern[str]:
    return re.compile(p, re.I | re.U)


_TIME = _rx(r"(?<![\dа-яё])(?:в|к)\s*(\d{1,2})(?:[:.](\d{2}))?\s*(?:час(?:а|ов)?\s*)?(утра|дня|вечера|ночи)?"
            r"(?![\d%])(?!\s*(?:-?го\b|-?е\b|числ|январ|феврал|март|апрел|ма[яй]|июн|июл|август|сентябр|"
            r"октябр|ноябр|декабр|\d))")
_TIME_BARE = _rx(r"(?<![\d.])(\d{1,2}):(\d{2})(?!\d)")
_IN = _rx(r"через\s+(?:(\d+|" + "|".join(_WORD_NUM) + r")\s+)?(минут[уы]?|час(?:а|ов)?|полчаса|д(?:ень|ня|ней)|"
          r"недел[юиь]|месяц(?:а|ев)?|год)")
_TODAY = _rx(r"\bсегодня\b")
_TOMORROW = _rx(r"\bзавтра\b")
_AFTER_TOMORROW = _rx(r"\bпослезавтра\b")
_DATE_WORD = _rx(r"(?<!\d)(\d{1,2})(?:-?го|-?е)?\s+" + _MONTH_RX)
_DATE_NUM = _rx(r"(?<![\d:])(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?(?![\d:])")
_DAILY = _rx(r"\b(каждый\s+день|ежедневно|каждое\s+утро|каждый\s+вечер|раз\s+в\s+день)\b")
_WORKDAYS = _rx(r"\bпо\s+будн\w*|\bв\s+будни\b|\bкаждый\s+будний\s+день")
_WEEKLY = _rx(r"\b(каждую\s+неделю|еженедельно|раз\s+в\s+неделю)\b")
_BIWEEKLY = _rx(r"\b(раз\s+в\s+две\s+недели|каждые\s+две\s+недели)\b")
_MONTHLY = _rx(r"\b(каждый\s+месяц|ежемесячно|раз\s+в\s+месяц)\b")
_MONTHDAY = _rx(r"(?:кажд\w+\s+)?(\d{1,2})(?:-?го|-?е)?\s*числ\w*(?:\s+каждого\s+месяца)?")
_EVERY_MONTHDAY = _rx(r"кажд\w+\s+(\d{1,2})(?:-?го|-?е)?\s*(?:числ\w*)?|(\d{1,2})(?:-?го|-?е)?\s*числ\w*\s+кажд\w+\s+месяц\w*")
_WD_LIST = _rx(r"(?:по|каждый|каждую|каждое|во?)\s+((?:(?:понедельник|вторник|сред|четверг|пятниц|суббот|"
               r"воскресень|пн|вт|ср|чт|пт|сб|вс)\w*(?:\s*(?:,|и)\s*)?)+)")
_LEAD = _rx(r"^\s*(пожалуйста[, ]+)?(напомни(те)?|напоминай(те)?|поставь(те)?\s+напоминани\w*|"
            r"создай(те)?\s+напоминани\w*|сделай(те)?\s+напоминани\w*|добавь(те)?\s+напоминани\w*)\s*(мне|нам)?\s*")


def _weekdays_in(fragment: str) -> list[int]:
    out: list[int] = []
    for word in re.findall(r"[а-яё]+", fragment.lower()):
        idx = next((i for stem, i in _WD_STEMS if word.startswith(stem)), _WD_SHORT.get(word))
        if idx is not None and idx not in out:
            out.append(idx)
    return sorted(out)


def _num(token: str | None) -> int:
    if not token:
        return 1
    return int(token) if token.isdigit() else _WORD_NUM.get(token.lower(), 1)


def _hour(h: int, part: str | None) -> int:
    part = (part or "").lower()
    if part in ("дня", "вечера") and h < 12:
        return h + 12
    if part == "ночи" and h == 12:
        return 0
    return h


def parse(text: str, now: datetime) -> When | None:
    """Время напоминания из фразы. None — если во фразе нет ни даты, ни времени, ни периодичности."""
    src = _LEAD.sub("", text or "").strip()
    spans: list[tuple[int, int]] = []
    low = src.lower()

    def take(m: re.Match[str] | None) -> re.Match[str] | None:
        if m:
            spans.append(m.span())
        return m

    hour = minute = None
    rrule: str | None = None
    day: datetime | None = None
    relative = False

    # периодичность
    if take(_WORKDAYS.search(low)):
        rrule = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
    elif take(_DAILY.search(low)):
        rrule = "FREQ=DAILY"
        if "утро" in low:
            hour, minute = 9, 0
        elif "вечер" in low and "каждый вечер" in low:
            hour, minute = 19, 0
    m_md = _EVERY_MONTHDAY.search(low) if rrule is None else None
    if m_md and (_MONTHLY.search(low) or "кажд" in m_md.group(0)):
        take(m_md)
        take(_MONTHLY.search(low))
        md = int(m_md.group(1) or m_md.group(2))
        if 1 <= md <= 31:
            rrule = monthly_rule(md)
            day = _next_monthday(now, md)
    if rrule is None:
        m = _WD_LIST.search(low)
        days = _weekdays_in(m.group(1)) if m else []
        recurring = bool(m) and (m.group(0).startswith(("по ", "кажд")) or _WEEKLY.search(low))
        if days and recurring:
            take(m)
            take(_WEEKLY.search(low))
            rrule = "FREQ=WEEKLY;BYDAY=" + ",".join(WEEKDAYS[d] for d in days)
            day = _next_weekday(now, days)
        elif days:
            take(m)
            day = _next_weekday(now, days, today_ok=False)
    if rrule is None and take(_BIWEEKLY.search(low)):
        rrule = "FREQ=WEEKLY;INTERVAL=2"
    if rrule is None and take(_WEEKLY.search(low)):
        rrule = "FREQ=WEEKLY"
    if rrule is None and take(_MONTHLY.search(low)):
        rrule = "FREQ=MONTHLY"
        m = _MONTHDAY.search(low)
        if m and take(m):
            md = int(m.group(1))
            if 1 <= md <= 31:
                rrule = monthly_rule(md)
                day = _next_monthday(now, md)

    # дата
    m = take(_IN.search(low))
    if m:
        n, unit = _num(m.group(1)), m.group(2).lower()
        if unit == "полчаса":
            delta = timedelta(minutes=30)
        elif unit.startswith("минут"):
            delta = timedelta(minutes=n)
        elif unit.startswith("час"):
            delta = timedelta(hours=n)
        elif unit.startswith("д"):
            delta = timedelta(days=n)
        elif unit.startswith("недел"):
            delta = timedelta(weeks=n)
        elif unit.startswith("месяц"):
            delta = timedelta(days=30 * n)
        else:
            delta = timedelta(days=365 * n)
        target = now + delta
        if delta < timedelta(days=1):
            relative = True
            hour, minute = target.hour, target.minute
        day = target.replace(hour=0, minute=0, second=0, microsecond=0)
    elif take(_AFTER_TOMORROW.search(low)):
        day = _midnight(now) + timedelta(days=2)
    elif take(_TOMORROW.search(low)):
        day = _midnight(now) + timedelta(days=1)
    elif take(_TODAY.search(low)):
        day = _midnight(now)
    else:
        m = _DATE_WORD.search(low)
        if m and take(m):
            month = next(i for i, stem in enumerate(MONTHS, start=1) if m.group(2).startswith(stem))
            day = _future_date(now, int(m.group(1)), month)
        else:
            m = _DATE_NUM.search(low)
            if m and int(m.group(2)) <= 12 and take(m):
                year = int(m.group(3)) if m.group(3) else None
                if year and year < 100:
                    year += 2000
                day = _future_date(now, int(m.group(1)), int(m.group(2)), year)
            elif rrule is None:
                m = _MONTHDAY.search(low)
                if m and take(m):
                    day = _next_monthday(now, int(m.group(1)))

    # время
    if not relative:
        m = _TIME.search(low)
        if m and int(m.group(1)) <= 23 and take(m):
            hour, minute = _hour(int(m.group(1)), m.group(3)), int(m.group(2) or 0)
        else:
            m = _TIME_BARE.search(low)
            if m and int(m.group(1)) <= 23 and take(m):
                hour, minute = int(m.group(1)), int(m.group(2))
            elif hour is None:
                for word, h in _PARTS_OF_DAY.items():
                    idx = low.find(word)
                    if idx >= 0:
                        spans.append((idx, idx + len(word)))
                        hour, minute = h, 0
                        break

    if day is None and hour is None and rrule is None:
        return None
    has_time = hour is not None
    hour = DEFAULT_HOUR if hour is None else hour
    minute = minute or 0
    if minute > 59:
        return None
    if day is None:
        day = _midnight(now)
        if rrule and rrule.startswith("FREQ=WEEKLY") and "BYDAY" not in rrule:
            pass
        start = day.replace(hour=hour, minute=minute)
        if start <= now:
            start += timedelta(days=1)
    else:
        start = day.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start <= now and rrule is None and not relative:
            # «сегодня в 9», когда уже 10, — значит завтра в 9
            start += timedelta(days=1)
    if rrule == "FREQ=WEEKLY" or rrule == "FREQ=WEEKLY;INTERVAL=2":
        rrule += f";BYDAY={WEEKDAYS[start.weekday()]}"
    if rrule == "FREQ=MONTHLY":
        rrule = monthly_rule(start.day)
    title = _title(src, spans)
    return When(start=start, rrule=rrule, has_time=has_time, title=title)


def _title(src: str, spans: list[tuple[int, int]]) -> str:
    chars = list(src)
    for a, b in spans:
        for i in range(a, min(b, len(chars))):
            chars[i] = " "
    out = re.sub(r"\s+", " ", "".join(chars)).strip(" ,.;:-—")
    out = re.sub(r"^(о|об|про|что(бы)?|в|на|и)\s+", "", out, flags=re.I)
    out = re.sub(r"\s+(в|на|и|к)$", "", out, flags=re.I)
    out = out.strip(" ,.;:-—")
    return out[:1].upper() + out[1:] if out else ""


def _midnight(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _next_weekday(now: datetime, days: list[int], today_ok: bool = True) -> datetime:
    base = _midnight(now)
    for shift in range(0 if today_ok else 1, 8):
        d = base + timedelta(days=shift)
        if d.weekday() in days:
            return d
    return base


def _next_monthday(now: datetime, md: int) -> datetime:
    """Ближайшее md-е число; если в месяце столько дней нет — его последний день («31 числа» в ноябре → 30-е)."""
    base = _midnight(now)
    for shift in range(0, 62):
        d = base + timedelta(days=shift)
        last = (d + timedelta(days=1)).month != d.month
        if d.day == md or (last and d.day < md):
            return d
    return base


def _future_date(now: datetime, d: int, month: int, year: int | None = None) -> datetime | None:
    year = year or now.year
    try:
        out = datetime(year, month, d)
    except ValueError:
        return None
    if out.date() < now.date() and year == now.year:
        out = out.replace(year=year + 1)
    return out
