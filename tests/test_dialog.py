"""Сквозные сценарии диалога на реальном индексе с подменённой моделью (без ключей и сети)."""
import itertools
import uuid

from shturman.core.settings import get_settings
from shturman.dialog.core import AssistantCore, UserRef
from shturman.llm.fake import FakeProvider, default_answer
from shturman.llm.gate import LLMGate, ModelSet
from shturman.store import repo

_run = uuid.uuid4().hex[:8]
_ids = itertools.count()


def new_user() -> UserRef:
    """Новый пользователь на каждый тест: профиль и история от прошлых прогонов не мешают."""
    return UserRef("test", f"dialog-{_run}-{next(_ids)}")


def make_core(pool, **fake_kwargs):
    provider = FakeProvider(**fake_kwargs)
    return AssistantCore(pool, get_settings(), LLMGate(provider, ModelSet("main", "fast", "backup"))), provider


async def collect(gen):
    events = [ev async for ev in gen]
    answers = [ev.answer for ev in events if ev.type == "answer"]
    return events, answers[-1] if answers else None


def buttons(answer):
    return [(b.action, b.arg) for row in answer.buttons for b in row]


def profile_of(pool, ref):
    with pool.connection() as conn:
        uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
        return repo.load_profile(conn, uid)


async def test_answer_with_sources_streams_and_saves(pool):
    core, provider = make_core(pool)
    ref = new_user()
    events, answer = await collect(core.handle_message(ref, "Как рассчитать авансовый платёж по УСН «Доходы»?"))
    kinds = [e.type for e in events]
    assert kinds[0] == "status" and "delta" in kinds and kinds[-1] == "answer"
    assert answer.kind == "answer" and answer.sources and answer.sources[0].url.startswith("https://kurs.alfabank.ru/")
    assert answer.trace["grounding"]["by"] == "citations"
    assert ("fb", f"up:{answer.message_id}") in buttons(answer)
    # в модель ушли только открытые фрагменты
    assert all(r["access"] == "open" for r in answer.trace["retrieval"])
    assert [c for c, _ in provider.calls] == ["stream:main"]  # простой вопрос — одно обращение к модели


async def test_clarify_then_button_answers_with_personalized_search(pool):
    core, _ = make_core(pool)
    ref = new_user()
    _, clarify = await collect(core.handle_message(ref, "Как платить налоги?"))
    assert clarify.kind == "clarify" and ("slot", "tax_regime=usn_income") in buttons(clarify)
    assert ("dk", "tax_regime") in buttons(clarify)
    _, answer = await collect(core.handle_action(ref, "slot", "tax_regime=usn_income"))
    assert answer.kind == "answer"
    assert "Запомнил: УСН «Доходы»" in answer.notes[0]
    assert answer.trace["search_queries"] == ["Как платить налоги? УСН доходы"]
    assert profile_of(pool, ref)["tax_regime"]["source"] == "button"
    # повторно не спрашиваем: режим уже известен
    _, again = await collect(core.handle_message(ref, "Как платить налоги?"))
    assert again.kind == "answer"


async def test_clarify_answered_by_text(pool):
    core, _ = make_core(pool)
    ref = new_user()
    await collect(core.handle_message(ref, "Как платить налоги?"))
    _, answer = await collect(core.handle_message(ref, "у меня патент"))
    assert answer.kind == "answer" and answer.trace["question"] == "Как платить налоги?"
    assert profile_of(pool, ref)["tax_regime"]["value"] == "psn"


async def test_dont_know_gives_calculator_and_general_answer(pool):
    core, _ = make_core(pool)
    ref = new_user()
    await collect(core.handle_message(ref, "Как платить налоги?"))
    _, answer = await collect(core.handle_action(ref, "dk", "tax_regime"))
    assert answer.kind == "answer"
    assert answer.materials[0].item_type == "calculator" and "налогообложения" in answer.materials[0].title
    assert "калькулятором" in answer.notes[0]


async def test_clarify_is_not_repeated_more_than_twice(pool):
    core, _ = make_core(pool)
    ref = new_user()
    _, a1 = await collect(core.handle_message(ref, "Как увеличить продажи?"))
    assert a1.kind == "clarify" and ("opt", "g") in buttons(a1)
    _, a2 = await collect(core.handle_action(ref, "opt", "0"))
    assert a2.kind in ("answer", "partial") and a2.trace["question"] == "как увеличить продажи на маркетплейсах"


async def test_not_found_offers_expert_and_creates_lead(pool):
    core, _ = make_core(pool)
    ref = new_user()
    _, answer = await collect(core.handle_message(ref, "Как получить визу в Китай для поездки на выставку?"))
    assert answer.kind == "not_found" and ("exp", "") in buttons(answer)
    assert answer.materials_title == "Близкие материалы"
    _, confirm = await collect(core.handle_action(ref, "exp"))
    assert "визу в Китай" in confirm.text and ("expok", "") in buttons(confirm)
    _, done = await collect(core.handle_action(ref, "expok"))
    assert "заявка №" in done.text
    with pool.connection() as conn:
        lead = conn.execute("SELECT question FROM app.leads ORDER BY id DESC LIMIT 1").fetchone()
        gap = conn.execute("SELECT query FROM app.kb_gaps ORDER BY id DESC LIMIT 1").fetchone()
    assert "визу" in lead["question"] and "визу" in gap["query"]


async def test_offtopic_question(pool):
    core, provider = make_core(pool)
    _, answer = await collect(core.handle_message(new_user(), "Рецепт борща со свёклой"))
    assert answer.kind == "offtopic" and ("exp", "") not in buttons(answer)
    assert provider.calls == []  # шлюз уверенности не стал тратить запрос к модели


async def test_model_says_no_answer(pool):
    core, _ = make_core(pool, answer=lambda m: "НЕТ_ОТВЕТА")
    events, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert answer.kind == "not_found"
    assert not any(e.type == "delta" for e in events)  # маркер не показывается пользователю


async def test_ungrounded_answer_is_rejected(pool):
    core, _ = make_core(pool, answer=lambda m: "Купите биткоин, он точно вырастет вдвое уже к весне следующего года.")
    _, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert answer.kind == "not_found" and answer.trace["decision"]["reason"].startswith("ответ модели не опирается")


async def test_partial_answer(pool):
    core, _ = make_core(pool, answer=lambda m: default_answer(m) + "\nНет в материалах: регистрация товарного знака.")
    _, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert answer.kind == "partial" and ("exp", "") in buttons(answer)


async def test_urls_from_model_are_removed(pool):
    core, _ = make_core(pool, answer=lambda m: default_answer(m) + " Подробнее: https://competitor.ru/course")
    _, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert "competitor" not in answer.text


async def test_llm_failure_falls_back_to_excerpts(pool):
    core, _ = make_core(pool, fail=True)
    _, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert answer.kind == "degraded" and answer.excerpts and "llm_error" in answer.trace


async def test_without_llm(pool):
    core = AssistantCore(pool, get_settings(), None)
    _, answer = await collect(core.handle_message(new_user(), "Когда сдавать 6-НДФЛ?"))
    assert answer.kind == "degraded" and answer.sources


async def test_compound_question_uses_planner(pool):
    plan = lambda m: '{"queries": ["как открыть ИП", "как выбрать налоговый режим"]}'  # noqa: E731
    core, provider = make_core(pool, plan=plan)
    _, answer = await collect(core.handle_message(new_user(), "Как открыть ИП и какой налоговый режим выбрать?"))
    assert answer.trace["queries"] == ["как открыть ИП", "как выбрать налоговый режим"]
    assert [c for c, _ in provider.calls] == ["complete:fast", "stream:main"]


async def test_followup_is_resolved_with_previous_question(pool):
    core, provider = make_core(pool)  # планировщик вернёт пустой план → запасное объединение
    ref = new_user()
    await collect(core.handle_message(ref, "Когда сдавать 6-НДФЛ?"))
    _, answer = await collect(core.handle_message(ref, "а для ИП?"))
    assert answer.trace["queries"] == ["Когда сдавать 6-НДФЛ? а для ИП?"]


async def test_profile_statement_and_privacy(pool):
    core, _ = make_core(pool)
    ref = new_user()
    _, answer = await collect(core.handle_message(ref, "ИП на АУСН без сотрудников, телефон +7 916 123-45-67"))
    assert answer.kind == "info" and "АУСН" in answer.text
    assert profile_of(pool, ref)["tax_regime"]["value"] == "ausn"
    with pool.connection() as conn:
        stored = conn.execute("SELECT text FROM app.messages ORDER BY id DESC LIMIT 2").fetchall()
    assert all("916" not in r["text"] for r in stored)
    _, view = await collect(core.profile_view(ref))
    assert "АУСН" in view.text and "(вы сказали)" in view.text
    _, confirm = await collect(core.forget(ref))
    assert ("forgetok", "") in buttons(confirm)
    await collect(core.handle_action(ref, "forgetok"))
    assert profile_of(pool, ref) == {}


async def test_start_feedback_and_onboarding(pool):
    core, _ = make_core(pool)
    ref = new_user()
    _, start = await collect(core.start(ref, "site"))
    assert ("stage", "idea") in buttons(start) and ("stage", "skip") in buttons(start)
    _, saved = await collect(core.handle_action(ref, "stage", "idea"))
    assert "только планирую" in saved.text
    _, answer = await collect(core.handle_message(ref, "Что такое юнит-экономика?"))
    _, reasons = await collect(core.handle_action(ref, "fb", f"down:{answer.message_id}"))
    assert ("fbr", f"topic:{answer.message_id}") in buttons(reasons)
    _, thanks = await collect(core.handle_action(ref, "fbr", f"topic:{answer.message_id}"))
    assert thanks.kind == "toast"
    with pool.connection() as conn:
        rows = conn.execute("SELECT value, reason FROM app.feedback WHERE message_id = %s",
                            (answer.message_id,)).fetchall()
    assert {(r["value"], r["reason"]) for r in rows} == {(-1, None), (-1, "Не по теме")}


async def test_greeting_and_unknown_action(pool):
    core, provider = make_core(pool)
    ref = new_user()
    _, hello = await collect(core.handle_message(ref, "Привет!"))
    assert hello.kind == "info" and provider.calls == []
    _, nothing = await collect(core.handle_action(ref, "no-such-action", "x"))
    assert nothing is None
