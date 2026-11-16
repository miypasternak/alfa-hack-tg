"""Модульные тесты напоминаний: разбор фраз, расписание, тихие часы, налоговый календарь, .ics."""
from datetime import date, datetime

import pytest

from shturman.reminders.flow import parse_llm_json
from shturman.reminders.ics import Calendar
from shturman.reminders.schedule import (
    after_quiet, fmt_dt, freq_label, in_quiet, next_occurrence, occurrences, rarer, valid_rule,
)
from shturman.reminders.taxcal import get_calendar
from shturman.reminders.timeparse import is_reminder_request, parse

NOW = datetime(2026, 11, 14, 15, 30)  # суббота


@pytest.mark.parametrize("text, start, rule, title", [
    ("напомни завтра в 10 оплатить аренду", datetime(2026, 11, 15, 10, 0), None, "Оплатить аренду"),
    ("через 2 часа позвонить бухгалтеру", datetime(2026, 11, 14, 17, 30), None, "Позвонить бухгалтеру"),
    ("по вт и чт в 19:00 заниматься курсом", datetime(2026, 11, 17, 19, 0), "FREQ=WEEKLY;BYDAY=TU,TH",
     "Заниматься курсом"),
    ("каждое 25-е число сдавать отчёт", datetime(2026, 11, 25, 10, 0), "FREQ=MONTHLY;BYMONTHDAY=25", "Сдавать отчёт"),
    ("в пятницу вечером проверить выписку", datetime(2026, 11, 20, 19, 0), None, "Проверить выписку"),
    ("напомни оплатить патент 30 июня", datetime(2027, 6, 30, 10, 0), None, "Оплатить патент"),
    ("ежедневно в 9 утра читать новости", datetime(2026, 11, 15, 9, 0), "FREQ=DAILY", "Читать новости"),
    ("каждый понедельник в 8:30 планёрка", datetime(2026, 11, 16, 8, 30), "FREQ=WEEKLY;BYDAY=MO", "Планёрка"),
    ("напомни 20.11 в 14:00 встреча", datetime(2026, 11, 20, 14, 0), None, "Встреча"),
    ("по будням в 10 проверять почту", datetime(2026, 11, 15, 10, 0), "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
     "Проверять почту"),
    ("напомни в 3 дня позвонить", datetime(2026, 11, 15, 15, 0), None, "Позвонить"),
    ("через 30 минут выключить духовку", datetime(2026, 11, 14, 16, 0), None, "Выключить духовку"),
])
def test_parse_phrases(text, start, rule, title):
    w = parse(text, NOW)
    assert w is not None
    assert (w.start, w.rrule, w.title) == (start, rule, title)


def test_parse_without_time_and_intent():
    assert parse("напомни про отчёт", NOW) is None
    assert is_reminder_request("Напомни мне завтра позвонить")
    assert is_reminder_request("поставь напоминание на пятницу")
    assert not is_reminder_request("Как напомнить клиенту об оплате?")


def test_llm_json_fallback():
    w = parse_llm_json('Вот: {"date": "2026-11-18", "time": "11:15", "repeat": "weekly", "title": "сверка"}', NOW)
    assert w.start == datetime(2026, 11, 18, 11, 15) and w.rrule == "FREQ=WEEKLY;BYDAY=WE" and w.title == "Сверка"
    assert parse_llm_json("не понял", NOW) is None
    assert parse_llm_json('{"date": "2020-01-01", "time": "10:00", "repeat": "none"}', NOW) is None


def test_occurrences_and_labels():
    start = datetime(2026, 11, 17, 19, 0)
    rule = "FREQ=WEEKLY;BYDAY=TU,TH"
    assert occurrences(start, rule, NOW, 2) == [datetime(2026, 11, 17, 19), datetime(2026, 11, 19, 19)]
    assert next_occurrence(start, rule, datetime(2026, 11, 17, 19)) == datetime(2026, 11, 19, 19)
    assert next_occurrence(datetime(2026, 11, 1, 10), None, NOW) is None
    assert freq_label(rule) == "2 раза в неделю (вт, чт)"
    assert freq_label("FREQ=MONTHLY;BYMONTHDAY=25") == "ежемесячно, 25-го числа"
    assert freq_label(None) == "один раз"
    assert fmt_dt(datetime(2026, 11, 15, 10), NOW.date()) == "завтра в 10:00"
    assert fmt_dt(datetime(2026, 11, 20, 19), NOW.date()) == "пт, 20 ноября в 19:00"


def test_rarer_ladder():
    start = datetime(2026, 11, 17, 19, 0)  # вторник
    assert rarer("FREQ=DAILY", start) == "FREQ=WEEKLY;BYDAY=TU"
    assert rarer("FREQ=WEEKLY;BYDAY=TU,TH", start) == "FREQ=WEEKLY;BYDAY=TU"
    assert rarer("FREQ=WEEKLY;BYDAY=TU", start) == "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU"
    assert rarer(None, start) is None
    assert valid_rule("FREQ=WEEKLY;BYDAY=TU") and not valid_rule("FREQ=WEEKLY;BYDAY=TU;DROP TABLE")


def test_quiet_hours():
    assert in_quiet(datetime(2026, 11, 14, 23, 0), 22, 9)
    assert in_quiet(datetime(2026, 11, 14, 7, 0), 22, 9)
    assert not in_quiet(datetime(2026, 11, 14, 12, 0), 22, 9)
    assert after_quiet(datetime(2026, 11, 14, 23, 30), 22, 9) == datetime(2026, 11, 15, 9, 0)
    assert after_quiet(datetime(2026, 11, 14, 6, 0), 22, 9) == datetime(2026, 11, 14, 9, 0)
    assert after_quiet(datetime(2026, 11, 14, 23, 30), 0, 0) == datetime(2026, 11, 14, 23, 30)


def test_tax_working_day_shift():
    cal = get_calendar()
    assert cal.shift(date(2026, 11, 28)) == date(2026, 11, 30)    # суббота → понедельник
    assert cal.shift(date(2027, 3, 28)) == date(2027, 3, 29)      # воскресенье
    assert cal.shift(date(2027, 5, 1)) == date(2027, 5, 4)        # 1–3 мая выходные
    assert cal.shift(date(2027, 2, 20)) == date(2027, 2, 20)      # рабочая суббота
    assert cal.shift(date(2026, 1, 9)) == date(2026, 1, 12)       # новогодние каникулы


def test_tax_events_by_profile():
    cal = get_calendar()
    codes = lambda p: {e.code for e in cal.events_for(p)}  # noqa: E731
    ip_usn = codes({"tax_regime": "usn_income", "legal_form": "ip", "has_employees": "no"})
    assert {"usn_adv", "usn_ntf", "usn_ip_y", "usn_ip_p", "ip_fix", "ip_1pct"} == ip_usn
    assert codes({"tax_regime": "npd", "legal_form": "npd"}) == {"npd"}
    assert "emp_pay" in codes({"tax_regime": "osno", "legal_form": "ooo", "has_employees": "yes"})
    assert "emp_pay" not in codes({"tax_regime": "ausn", "legal_form": "ip", "has_employees": "yes"})
    assert codes({"legal_form": "ip"}) == set()                   # без режима сроки не угадываем
    assert cal.missing_slots({"tax_regime": "usn_income"}) == ["legal_form", "has_employees"]
    assert cal.note_for({"tax_regime": "psn"})


def test_tax_next_fire():
    cal = get_calendar()
    npd = cal.by_code["npd"]
    moment, due, stage = cal.next_fire(npd, datetime(2026, 11, 14, 12, 0))
    assert due.date == date(2026, 11, 30) and due.nominal == date(2026, 11, 28)
    assert (moment, stage) == (datetime(2026, 11, 27, 10, 0), "before")
    moment, _, stage = cal.next_fire(npd, moment)
    assert (moment, stage) == (datetime(2026, 11, 30, 9, 0), "due")
    moment, due, _ = cal.next_fire(npd, datetime(2026, 11, 14), skip_due=date(2026, 11, 30))
    assert due.date == date(2026, 12, 28)


def test_ics_export():
    cal = Calendar("Asia/Vladivostok")
    cal.add_timed("r1@test", "Планёрка; важная, с длинным названием " * 3, datetime(2026, 11, 17, 8, 0),
                  "FREQ=WEEKLY;BYDAY=TU")
    cal.add_allday("t1@test", "Налог УСН", date(2026, 4, 28))
    text = cal.render().decode("utf-8")
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")
    assert "DTSTART;TZID=Asia/Vladivostok:20261117T080000" in text
    assert "TZOFFSETTO:+1000" in text and "RRULE:FREQ=WEEKLY;BYDAY=TU" in text
    assert "DTSTART;VALUE=DATE:20260428" in text and "\\;" in text
    assert all(len(line.encode("utf-8")) <= 75 for line in text.split("\r\n"))


def test_parse_quiet_and_timezone():
    from shturman.reminders.schedule import parse_quiet, parse_timezone
    assert parse_quiet("20:00-7:00") == (20, 7)
    assert parse_quiet("с 23:30 до 8:30") == (23, 9)      # не короче, чем просили
    assert parse_quiet("без тихих часов") == (0, 0)
    assert parse_quiet("привет") is None and parse_quiet("8-8") is None
    assert parse_timezone("UTC+5") == "Asia/Yekaterinburg"
    assert parse_timezone("мск+4") == "Asia/Novosibirsk"
    assert parse_timezone("я в Хабаровске") == "Asia/Vladivostok"
    assert parse_timezone("GMT-5") == "Etc/GMT+5"
    assert parse_timezone("непонятно") is None



@pytest.mark.parametrize("text,expected", [
    ("Напомни, какие сроки сдачи 3-НДФЛ?", False), ("напомни, чем ИП отличается от ООО", False),
    ("Напомните, пожалуйста, когда платить УСН", False), ("напомни нужно ли ИП сдавать отчёт?", False),
    ("напомни завтра в 10 оплатить аренду", True), ("напомни про налог", True),
    ("напомни завтра, что купить?", True), ("напомни позвонить бухгалтеру", True),
])
def test_remind_me_question_vs_reminder(text, expected):
    from shturman.reminders.timeparse import is_reminder_request
    assert is_reminder_request(text) is expected


def test_month_end_and_midnight():
    from shturman.reminders.schedule import freq_label, occurrences
    from shturman.reminders.timeparse import parse
    now = datetime(2026, 11, 15, 23, 50)
    assert parse("напомни 31 числа оплатить", now).start == datetime(2026, 11, 30, 10, 0)
    w = parse("напомни каждый месяц 31 числа платить аренду", now)
    assert [d.day for d in occurrences(w.start, w.rrule, now, 4, True)] == [30, 31, 31, 28]
    assert freq_label(w.rrule) == "ежемесячно, в последний день месяца"
    w = parse("напомни каждое 30 число сдать отчёт", now)
    assert [d.day for d in occurrences(w.start, w.rrule, datetime(2027, 1, 1), 3, True)] == [30, 28, 30]
    assert parse("напомни в полночь проверить кассу", now).start == datetime(2026, 11, 16, 0, 0)
