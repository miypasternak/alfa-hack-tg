"""Сценарии напоминаний на реальной базе: создание через фразу и мастер, налоговый календарь,
настройки, планировщик (тихие часы, лимит, объединение, автопауза, идемпотентность), Telegram."""
import itertools
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendDocument, SendMessage

from shturman.core.settings import get_settings
from shturman.dialog.core import AssistantCore, UserRef
from shturman.llm.fake import FakeProvider
from shturman.llm.gate import LLMGate, ModelSet
from shturman.reminders import store
from shturman.reminders.scheduler import Blocked, Scheduler
from shturman.reminders.schedule import local_now, to_utc
from shturman.store import repo

_run = uuid.uuid4().hex[:8]
_ids = itertools.count()
_current: list[int] = []


def new_user() -> UserRef:
    _current.clear()  # новый тест — планировщик смотрит только на его пользователя
    return UserRef("test", f"rem-{_run}-{next(_ids)}")


@pytest.fixture
def core(pool):
    return AssistantCore(pool, get_settings(), LLMGate(FakeProvider(), ModelSet("main", "fast")))


async def run(gen):
    answers = [ev.answer for ev in [e async for e in gen] if ev.type == "answer"]
    return answers[-1] if answers else None


def acts(answer):
    return [(b.action, b.arg) for row in answer.buttons for b in row]


def uid_of(pool, ref):
    with pool.connection() as conn:
        uid = repo.get_or_create_user(conn, ref.channel, ref.external_id)[0]
    if uid not in _current:
        _current.append(uid)
    return uid


def reminders_of(pool, ref, kinds=("once", "rrule", "tax", "digest")):
    with pool.connection() as conn:
        return store.list_for_user(conn, uid_of(pool, ref), kinds, ("active", "paused", "done", "off"))


def set_profile(pool, ref, **slots):
    with pool.connection() as conn:
        uid = repo.get_or_create_user(conn, ref.channel, ref.external_id)[0]
        for k, v in slots.items():
            repo.save_slot(conn, uid, k, v, "button")


class Outbox:
    def __init__(self, fail_with=None):
        self.sent: list[tuple[dict, object]] = []
        self.fail_with = fail_with

    async def __call__(self, user, answer):
        if self.fail_with:
            raise self.fail_with
        self.sent.append((user, answer))
        return 1000 + len(self.sent)


def scheduler(core, outbox, per_day=2):
    # общая база: планировщик теста видит только пользователей этого теста
    return Scheduler(core.pool, core.reminders, outbox, per_day=per_day, channels=("test",), user_ids=list(_current))


def make_due(pool, rid, minutes_ago=1):
    with pool.connection() as conn:
        conn.execute("UPDATE app.reminders SET next_run_at = now() - make_interval(mins => %s) WHERE id = %s",
                     (minutes_ago, rid))


# ── создание ───────────────────────────────────────────────────────────────
async def test_phrase_confirm_and_save(core, pool):
    ref = new_user()
    confirm = await run(core.handle_message(ref, "Напомни по вт и чт в 19:00 заниматься курсом"))
    assert "Заниматься курсом" in confirm.text and "2 раза в неделю (вт, чт)" in confirm.text
    assert confirm.text.count(" в 19:00") >= 3                     # дата + две ближайшие
    assert ("rmok", "") in acts(confirm) and ("rmno", "") in acts(confirm)
    assert not reminders_of(pool, ref)                            # без подтверждения ничего не создаётся

    saved = await run(core.handle_action(ref, "rmok"))
    assert saved.text.startswith("Готово, буду напоминать") and saved.replace
    rows = reminders_of(pool, ref)
    assert len(rows) == 1 and rows[0]["rrule"] == "FREQ=WEEKLY;BYDAY=TU,TH" and rows[0]["kind"] == "rrule"
    assert rows[0]["payload"]["local"].endswith("T19:00")

    listing = await run(core.reminders_view(ref))
    assert "Заниматься курсом" in listing.text and ("rma", f"pause:{rows[0]['id']}") in acts(listing)
    ics = await run(core.handle_action(ref, "rma", f"ics:{rows[0]['id']}"))
    assert ics.attachments and b"RRULE:FREQ=WEEKLY;BYDAY=TU,TH" in ics.attachments[0].content


async def test_wizard_without_time(core, pool):
    ref = new_user()
    menu = await run(core.handle_message(ref, "напомни про отчёт"))
    assert "Про отчёт" in menu.text or "отчёт" in menu.text
    assert ("rmt", "m10") in acts(menu) and ("rmt", "c") in acts(menu)
    freq = await run(core.handle_action(ref, "rmt", "m10"))
    assert ("rmf", "w") in acts(freq)
    confirm = await run(core.handle_action(ref, "rmf", "w"))
    assert "еженедельно" in confirm.text
    await run(core.handle_action(ref, "rmok"))
    row = reminders_of(pool, ref)[0]
    assert row["rrule"].startswith("FREQ=WEEKLY;BYDAY=") and row["status"] == "active"


async def test_wizard_custom_time_and_cancel(core, pool):
    ref = new_user()
    await run(core.handle_message(ref, "напомни позвонить поставщику"))
    ask = await run(core.handle_action(ref, "rmt", "c"))
    assert "Напишите, когда" in ask.text
    bad = await run(core.handle_message(ref, "когда-нибудь"))
    assert "Не понял время" in bad.text
    freq = await run(core.handle_message(ref, "в пятницу в 15:00"))
    assert ("rmf", "once") in acts(freq)
    confirm = await run(core.handle_action(ref, "rmf", "once"))
    assert "Позвонить поставщику" in confirm.text and "в 15:00" in confirm.text
    cancelled = await run(core.handle_action(ref, "rmno"))
    assert cancelled.text == "Хорошо, не напоминаю." and not reminders_of(pool, ref)


async def test_remind_to_study_material(core, pool):
    ref = new_user()
    set_profile(pool, ref, legal_form="ip", tax_regime="usn_income")
    answer = await run(core.handle_message(ref, "Как рассчитать авансовый платёж по УСН?"))
    assert ("taxes", "show") in acts(answer) and ("rmm", "") in acts(answer)
    menu = await run(core.handle_action(ref, "rmm"))
    assert "изучить" in menu.text and ("rmt", "ev") in acts(menu)
    confirm = await run(core.handle_action(ref, "rmt", "ev"))
    assert "Изучить:" in confirm.text and ("rmok", "") in acts(confirm)
    await run(core.handle_action(ref, "rmok"))
    row = reminders_of(pool, ref)[0]
    assert row["payload"]["learn"] and row["payload"]["material"]["url"]


# ── налоговый календарь ────────────────────────────────────────────────────
async def test_tax_calendar_flow(core, pool):
    ref = new_user()
    need = await run(core.taxes_view(ref))
    assert "налоговый режим" in need.text and ("taxes", "r=npd") in acts(need)
    view = await run(core.handle_action(ref, "taxes", "r=npd"))
    assert "Налоговый календарь" in view.text and "Налог на профессиональный доход" in view.text
    assert "по данным на" in view.text and view.links[0]["url"].startswith("https://www.nalog.gov.ru/")
    assert ("taxes", "sub") in acts(view)

    sub = await run(core.handle_action(ref, "taxes", "sub"))
    assert "за 3 дня до срока" in sub.text
    rows = reminders_of(pool, ref, ("tax",))
    assert [r["tax_event_code"] for r in rows] == ["npd"] and rows[0]["status"] == "active"

    pick = await run(core.handle_action(ref, "taxes", "t:npd"))
    assert pick.replace and ("taxes", "t:npd") in acts(pick) and pick.buttons[0][0].text.startswith("▫️")
    assert reminders_of(pool, ref, ("tax",))[0]["status"] == "off"
    ics = await run(core.handle_action(ref, "taxes", "ics"))
    assert b"DTSTART;VALUE=DATE:" in ics.attachments[0].content


async def test_profile_offers_tax_calendar(core, pool):
    ref = new_user()
    set_profile(pool, ref, tax_regime="usn_income")
    view = await run(core.profile_view(ref))
    assert ("taxes", "show") in acts(view)
    cal = await run(core.taxes_view(ref))
    assert "форму бизнеса" in cal.text and ("prof", "legal_form") in acts(cal)


# ── настройки ──────────────────────────────────────────────────────────────
async def test_settings_timezone_keeps_local_time(core, pool):
    ref = new_user()
    await run(core.handle_message(ref, "напомни каждый день в 19:00 проверить кассу"))
    await run(core.handle_action(ref, "rmok"))
    view = await run(core.settings_view(ref))
    assert "Москва (UTC+3)" in view.text and "22:00–09:00" in view.text
    menu = await run(core.handle_action(ref, "set", "tz"))
    vlad = next(arg for action, arg in acts(menu) if "Владивосток" in
                next(b.text for row in menu.buttons for b in row if b.arg == arg))
    saved = await run(core.handle_action(ref, "set", vlad))
    assert "Владивосток (UTC+10)" in saved.text
    row = reminders_of(pool, ref)[0]
    assert row["next_run_at"].astimezone(timezone.utc).hour == 9   # 19:00 во Владивостоке = 09:00 UTC

    await run(core.handle_action(ref, "set", "m=weekly"))
    digest = reminders_of(pool, ref, ("digest",))
    assert digest and digest[0]["rrule"] == "FREQ=WEEKLY;BYDAY=MO" and digest[0]["status"] == "active"
    await run(core.handle_action(ref, "set", "m=mine"))
    assert reminders_of(pool, ref, ("digest",))[0]["status"] == "off"


# ── планировщик ────────────────────────────────────────────────────────────
async def _create(core, ref, phrase):
    await run(core.handle_message(ref, phrase))
    await run(core.handle_action(ref, "rmok"))


async def test_scheduler_sends_once_and_is_idempotent(core, pool):
    ref = new_user()
    await _create(core, ref, "напомни завтра в 10 оплатить аренду")
    rid = reminders_of(pool, ref)[0]["id"]
    make_due(pool, rid)
    outbox = Outbox()
    sch = scheduler(core, outbox)
    assert await sch.tick() == 1
    user, answer = outbox.sent[0]
    assert answer.kind == "reminder" and "Оплатить аренду" in answer.text
    assert ("rma", f"done:{rid}") in acts(answer) and ("rma", f"snz:{rid}") in acts(answer)
    row = reminders_of(pool, ref)[0]
    assert row["status"] == "done" and row["next_run_at"] is None and row["sent_count"] == 1
    assert await sch.tick() == 0                                          # второй раз не отправляется

    # повтор того же срабатывания (например, после сбоя) не создаёт второй доставки
    with pool.connection() as conn:
        scheduled = conn.execute("SELECT scheduled_at FROM app.reminder_deliveries WHERE reminder_id = %s",
                                 (rid,)).fetchone()["scheduled_at"]
        store.update(conn, rid, status="active", next_run_at=scheduled)
    assert await sch.tick() == 0
    with pool.connection() as conn:
        n = conn.execute("SELECT count(*) AS n FROM app.reminder_deliveries WHERE reminder_id = %s",
                         (rid,)).fetchone()["n"]
    assert n == 1


async def test_scheduler_merges_and_limits_per_day(core, pool):
    ref = new_user()
    set_profile(pool, ref, tax_regime="usn_income", legal_form="ip")
    for phrase in ("напомни завтра в 10 первое", "напомни завтра в 11 второе", "напомни завтра в 12 третье"):
        await _create(core, ref, phrase)
    ids = [r["id"] for r in reminders_of(pool, ref)]
    for rid in ids[:2]:
        make_due(pool, rid)
    outbox = Outbox()
    sch = scheduler(core, outbox, per_day=1)
    assert await sch.tick() == 1
    merged = outbox.sent[0][1]
    assert merged.text.startswith("⏰ Напоминания:") and "Первое" in merged.text and "Второе" in merged.text
    make_due(pool, ids[2])
    assert await sch.tick() == 1                       # своё напоминание пользователя лимит не переносит

    # дайджест — инициатива бота: первый уходит, второй в тот же день переносится на утро
    await run(core.handle_message(ref, "Как рассчитать авансовый платёж по УСН?"))
    await run(core.handle_action(ref, "set", "m=weekly"))
    digest = reminders_of(pool, ref, ("digest",))[0]
    make_due(pool, digest["id"])
    assert await sch.tick() == 1
    make_due(pool, digest["id"])
    assert await sch.tick() == 0
    later = reminders_of(pool, ref, ("digest",))[0]
    assert later["status"] == "active" and later["next_run_at"] > datetime.now(timezone.utc)


async def test_scheduler_retries_after_network_error(core, pool):
    from shturman.reminders.scheduler import Retry
    ref = new_user()
    await _create(core, ref, "напомни завтра в 10 оплатить аренду")
    rid = reminders_of(pool, ref)[0]["id"]
    make_due(pool, rid)
    assert await scheduler(core, Outbox(fail_with=Retry("Server disconnected"))).tick() == 0
    row = reminders_of(pool, ref)[0]
    assert row["status"] == "active" and row["payload"]["send_retry"] == 1 \
        and row["next_run_at"] > datetime.now(timezone.utc)   # разовое напоминание не потеряно
    make_due(pool, rid)
    outbox = Outbox()
    assert await scheduler(core, outbox).tick() == 1 and "Оплатить аренду" in outbox.sent[0][1].text
    row = reminders_of(pool, ref)[0]
    assert row["status"] == "done" and "send_retry" not in row["payload"]


async def test_scheduler_rrule_quiet_and_autopause(core, pool):
    ref = new_user()
    await _create(core, ref, "напомни каждый день в 10:00 читать новости")
    rid = reminders_of(pool, ref)[0]["id"]
    outbox = Outbox()
    sch = scheduler(core, outbox, per_day=10)
    for i in range(3):
        make_due(pool, rid, minutes_ago=60 * 24 * (3 - i))
        assert await sch.tick() == 1
        assert "Следующее" in outbox.sent[-1][1].text
        row = reminders_of(pool, ref)[0]
        assert row["status"] == "active" and row["next_run_at"] > datetime.now(timezone.utc)
    make_due(pool, rid, minutes_ago=5)
    assert await sch.tick() == 1
    last = outbox.sent[-1][1]
    assert "три раза подряд" in last.text and ("rma", f"rr:{rid}") in acts(last)
    assert reminders_of(pool, ref)[0]["status"] == "paused"
    rarer = await run(core.handle_action(ref, "rma", f"rr:{rid}"))
    assert "еженедельно" in rarer.text
    row = reminders_of(pool, ref)[0]
    assert row["status"] == "active" and row["rrule"].startswith("FREQ=WEEKLY")


async def test_reaction_resets_ignore_streak(core, pool):
    ref = new_user()
    await _create(core, ref, "напомни каждый день в 10:00 зарядка")
    rid = reminders_of(pool, ref)[0]["id"]
    outbox = Outbox()
    sch = scheduler(core, outbox, per_day=10)
    for i in range(4):
        make_due(pool, rid, minutes_ago=60 * 24 * (4 - i))
        await sch.tick()
        done = await run(core.handle_action(ref, "rma", f"done:{rid}"))
        assert done.kind == "toast"
    assert all("три раза подряд" not in a.text for _, a in outbox.sent)
    assert reminders_of(pool, ref)[0]["status"] == "active"


async def test_scheduler_silent_mode_blocked_and_snooze(core, pool):
    ref = new_user()
    uid = uid_of(pool, ref)
    await _create(core, ref, "напомни каждый день в 10:00 полить цветы")
    rid = reminders_of(pool, ref)[0]["id"]
    with pool.connection() as conn:
        store.update_user(conn, uid, proactive_mode="off")
    make_due(pool, rid)
    outbox = Outbox()
    assert await scheduler(core, outbox).tick() == 0 and not outbox.sent
    assert reminders_of(pool, ref)[0]["next_run_at"] > datetime.now(timezone.utc)   # расписание идёт дальше

    with pool.connection() as conn:
        store.update_user(conn, uid, proactive_mode="mine")
    make_due(pool, rid)
    assert await scheduler(core, Outbox(fail_with=Blocked("blocked"))).tick() == 0
    with pool.connection() as conn:
        assert store.user_settings(conn, uid)["blocked_at"] is not None
    make_due(pool, rid)
    outbox = Outbox()
    assert await scheduler(core, outbox).tick() == 0                    # заблокировавшему не пишем

    snooze = await run(core.handle_action(ref, "rma", f"s1:{rid}"))  # любое действие снимает блокировку
    assert snooze.text.startswith("Напомню")
    row = reminders_of(pool, ref)[0]
    assert timedelta(minutes=50) < row["next_run_at"] - datetime.now(timezone.utc) < timedelta(minutes=70)


async def test_scheduler_tax_reminder_and_paid(core, pool):
    ref = new_user()
    set_profile(pool, ref, tax_regime="npd", legal_form="npd")
    await run(core.taxes_view(ref))
    await run(core.handle_action(ref, "taxes", "sub"))
    row = reminders_of(pool, ref, ("tax",))[0]
    first_fire = row["next_run_at"]
    make_due(pool, row["id"])
    outbox = Outbox()
    assert await scheduler(core, outbox).tick() == 1
    answer = outbox.sent[0][1]
    assert answer.text.startswith("📅") and "Налог на профессиональный доход" in answer.text
    assert ("rma", f"paid:{row['id']}") in acts(answer)
    after = reminders_of(pool, ref, ("tax",))[0]
    assert after["payload"]["last_due"] and after["next_run_at"] >= first_fire
    paid = await run(core.handle_action(ref, "rma", f"paid:{row['id']}"))
    assert "больше не напоминаю" in paid.text
    final = reminders_of(pool, ref, ("tax",))[0]
    assert final["payload"]["paid_due"] == after["payload"]["last_due"]


async def test_scheduler_digest(core, pool):
    ref = new_user()
    set_profile(pool, ref, tax_regime="usn_income", legal_form="ip")
    await run(core.handle_message(ref, "Как рассчитать авансовый платёж по УСН?"))
    await run(core.handle_action(ref, "set", "m=weekly"))
    row = reminders_of(pool, ref, ("digest",))[0]
    make_due(pool, row["id"])
    outbox = Outbox()
    assert await scheduler(core, outbox).tick() == 1
    answer = outbox.sent[0][1]
    assert answer.text.startswith("📬 Подборка недели") and 1 <= len(answer.materials) <= 3
    assert all(m.access == "open" for m in answer.materials)
    assert "Ближайший налоговый срок" in answer.text
    sent = reminders_of(pool, ref, ("digest",))[0]["payload"]["sent"]
    assert {m.item_uid for m in answer.materials} <= set(sent)


async def test_demo_mode(core, pool, monkeypatch):
    ref = new_user()
    off = await run(core.demo_view(ref))
    assert "DEMO_MODE" in off.text
    monkeypatch.setattr(core.s.env, "demo_mode", True)
    menu = await run(core.demo_view(ref))
    assert ("demo", "rm") in acts(menu) and ("demo", "p") in acts(menu)
    personas = await run(core.handle_action(ref, "demo", "p"))
    assert ("demo", "p=igor") in acts(personas)
    applied = await run(core.handle_action(ref, "demo", "p=igor"))
    assert "Игорь" in applied.text
    await run(core.handle_action(ref, "demo", "rm"))
    row = reminders_of(pool, ref)[0]
    assert row["payload"]["demo"] and row["rrule"] == "FREQ=MINUTELY;INTERVAL=2;COUNT=3"
    make_due(pool, row["id"])
    outbox = Outbox()
    assert await scheduler(core, outbox, per_day=0).tick() == 1           # в демо лимит не действует
    assert "[демо]" in outbox.sent[0][1].text
    reset = await run(core.handle_action(ref, "demo", "reset"))
    assert "очищены" in reset.text and not reminders_of(pool, ref)


# ── Telegram ───────────────────────────────────────────────────────────────
async def test_bot_commands_and_attachments(pool):
    from tests.test_bot import FakeSession, callback_update, message_update
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from shturman.bot.handlers import build_router, make_sender

    settings = get_settings()
    session = FakeSession()
    bot = Bot("123456:TEST", session=session, default=DefaultBotProperties(parse_mode="HTML"))
    core = AssistantCore(pool, settings, LLMGate(FakeProvider(), ModelSet("main", "fast")))
    dp = Dispatcher()
    dp.include_router(build_router(core, settings))
    user_id = int(uuid.uuid4().int % 10**9)

    await dp.feed_update(bot, message_update(user_id, "/settings"))
    assert "Настройки напоминаний" in session.calls[-1].text
    session.calls.clear()
    await dp.feed_update(bot, callback_update(user_id, "set:q", message_id=555))
    edit = next(m for m in session.calls if isinstance(m, EditMessageText))     # меню правится на месте
    assert edit.message_id == 555 and "не писать первым" in edit.text

    await dp.feed_update(bot, message_update(user_id, "напомни завтра в 10 оплатить аренду"))
    await dp.feed_update(bot, callback_update(user_id, "rmok"))
    session.calls.clear()
    await dp.feed_update(bot, callback_update(user_id, "rml:ics"))
    assert any(isinstance(m, SendDocument) for m in session.calls)
    assert any(isinstance(m, AnswerCallbackQuery) for m in session.calls)

    session.calls.clear()
    send = make_sender(bot, settings)
    with pool.connection() as conn:
        uid = repo.get_or_create_user(conn, "telegram", str(user_id))[0]
        rid = store.list_for_user(conn, uid)[0]["id"]
    from shturman.dialog.blocks import Answer, Button
    mid = await send({"external_id": str(user_id)},
                     Answer(kind="reminder", text="⏰ Напоминание: тест", buttons=[[Button("✓", "rma", f"done:{rid}")]]))
    assert mid and isinstance(session.calls[-1], SendMessage)
    assert session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data == f"rma:done:{rid}"


def test_local_now_and_utc_roundtrip():
    now = local_now("Asia/Vladivostok")
    assert to_utc(now, "Asia/Vladivostok").utcoffset() == timedelta(0)


# ── исправления после проверки ─────────────────────────────────────────────
async def test_tax_calendar_change_regime(core, pool):
    ref = new_user()
    set_profile(pool, ref, tax_regime="npd", legal_form="npd")
    view = await run(core.taxes_view(ref))
    assert "/profile" in view.text and ("taxes", "reg") in acts(view)
    await run(core.handle_action(ref, "taxes", "sub"))
    menu = await run(core.handle_action(ref, "taxes", "reg"))
    assert menu.replace and any(b.text.startswith("✅ ") and b.arg == "r=npd" for row in menu.buttons for b in row)
    changed = await run(core.handle_action(ref, "taxes", "r=ausn"))
    assert "АУСН" in changed.text and "Налог по АУСН" in changed.text
    npd = next(r for r in reminders_of(pool, ref, ("tax",)) if r["tax_event_code"] == "npd")
    assert npd["status"] == "off"                                  # подписка на старый режим снята


async def test_tax_calendar_not_registered(core, pool):
    ref = new_user()
    set_profile(pool, ref, legal_form="none", tax_regime="usn_income", has_employees="yes")
    view = await run(core.taxes_view(ref))
    head = view.text.split("\n")[0]
    assert "не оформлен" not in head.lower() and "сотрудник" not in head
    assert "ещё не зарегистрирован" in view.text and "за сотрудников" not in view.text
    assert ("prof", "legal_form") in acts(view)


async def test_custom_quiet_hours_typed_after_menu(core, pool):
    ref = new_user()
    await run(core.settings_view(ref))
    menu = await run(core.handle_action(ref, "set", "q"))
    assert ("set", "q=c") in acts(menu)
    saved = await run(core.handle_message(ref, "20:00-7:00"))       # без нажатия «Своё время»
    assert "20:00–07:00" in saved.text
    with pool.connection() as conn:
        user = store.user_settings(conn, uid_of(pool, ref))
    assert (user["quiet_start"], user["quiet_end"]) == (20, 7)

    await run(core.handle_action(ref, "set", "q=c"))
    bad = await run(core.handle_message(ref, "когда удобно"))
    assert "Не понял" in bad.text
    answer = await run(core.handle_message(ref, "Как платить налоги на УСН?"))  # передумал — обычный вопрос
    assert answer.kind in ("answer", "clarify", "partial") and "Тихие часы" not in answer.text


async def test_timezone_typed(core, pool):
    ref = new_user()
    await run(core.handle_action(ref, "set", "tz"))
    saved = await run(core.handle_message(ref, "Пермь"))
    assert "UTC+5" in saved.text
    with pool.connection() as conn:
        assert store.user_settings(conn, uid_of(pool, ref))["timezone"] == "Asia/Yekaterinburg"


async def test_wizard_title_escapes_to_question(core, pool):
    ref = new_user()
    await run(core.handle_action(ref, "rml", "new"))
    answer = await run(core.handle_message(ref, "Как открыть ИП?"))
    assert answer.kind != "info" or "Когда напомнить" not in answer.text
    assert not reminders_of(pool, ref)
