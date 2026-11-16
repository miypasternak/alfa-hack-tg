"""Сквозные сценарии диалога на реальном индексе с подменённой моделью (без ключей и сети)."""
import asyncio
import itertools
import uuid

import pytest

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
    kinds = [e.type for e in events if e.type != "step"]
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
    """Модель дважды отказала, а поиск уверен: показываем найденные фрагменты с источниками, не «ничего нет»."""
    core, provider = make_core(pool, answer=lambda m: "НЕТ_ОТВЕТА")
    provider.plan = lambda m: "НЕТ_ОТВЕТА" if m[-1].content.startswith("В источниках есть общие") else '{"queries": []}'
    events, answer = await collect(core.handle_message(new_user(), "Как рассчитать авансовый платёж по УСН?"))
    assert answer.trace["decision"]["type"] == "degraded", answer.trace["decision"]
    assert answer.kind == "degraded" and answer.excerpts and answer.sources
    assert answer.text.startswith("Готового ответа в материалах нет")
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
    assert "АУСН" in view.text and "вы сказали" not in view.text and "Сфера: не указано" in view.text
    assert ("taxes", "show") in buttons(view) and len(view.buttons[0]) == 2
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


async def test_business_question_marked_offtopic_by_model_becomes_not_found(pool):
    """Модель ответила ВНЕ_ТЕМЫ на вопрос о выставке — это вопрос о бизнесе: честное «нет», эксперт, близкие материалы."""
    core, _ = make_core(pool, answer=lambda m: "ВНЕ_ТЕМЫ")
    ref = new_user()
    _, answer = await collect(core.handle_message(ref, "Как оформить участие в отраслевой выставке за рубежом?"))
    assert answer.kind in ("not_found", "clarify")
    if answer.kind == "not_found":
        assert ("exp", "") in buttons(answer)


async def test_degraded_mode_does_not_show_unrelated_fragments(pool):
    """Модель недоступна: на «курс биткоина» не показываем случайные фрагменты про 6-НДФЛ."""
    core, _ = make_core(pool, fail=True)
    _, answer = await collect(core.handle_message(new_user(), "Какой курс биткоина будет через год?"))
    assert answer.kind in ("not_found", "offtopic")
    _, answer = await collect(core.handle_message(new_user(), "Как отследить эффективность рекламы?"))
    assert answer.kind == "degraded" and answer.excerpts


async def test_expert_lead_is_delivered_to_listeners(pool):
    core, _ = make_core(pool)
    got = []

    async def listener(lead):
        got.append(lead)
    core.lead_listeners.append(listener)
    ref = new_user()
    with pool.connection() as conn:
        uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
        repo.save_slot(conn, uid, "legal_form", "ip", "button")
        repo.save_slot(conn, uid, "tax_regime", "usn_income", "button")
    await collect(core.handle_action(ref, "exp", ""))
    await collect(core.handle_message(ref, "Как оформить визу для выставки в Китае? Мой телефон +7 999 123-45-67"))
    _, done = await collect(core.handle_action(ref, "expok"))
    assert "№" in done.text
    await asyncio.gather(*core._background)          # уведомление уходит в фоне
    assert len(got) == 1
    assert "999 123" not in got[0]["question"] and "УСН" in got[0]["profile"]


async def test_slow_expert_chat_does_not_block_user(pool):
    core, _ = make_core(pool)

    async def slow(lead):
        await asyncio.sleep(5)
    core.lead_listeners.append(slow)
    ref = new_user()
    await collect(core.handle_action(ref, "exp", ""))
    await collect(core.handle_message(ref, "Как оформить визу для выставки в Китае?"))
    t0 = asyncio.get_running_loop().time()
    _, done = await collect(core.handle_action(ref, "expok"))
    assert "№" in done.text and asyncio.get_running_loop().time() - t0 < 2
    for t in core._background:
        t.cancel()


@pytest.mark.parametrize("q", ["Напомни, какие сроки сдачи 3-НДФЛ?", "Напомните, пожалуйста, когда платить УСН",
                               "напомни, чем ИП отличается от ООО"])
async def test_remind_me_question_is_answered_not_scheduled(pool, q):
    core, _ = make_core(pool)
    _, answer = await collect(core.handle_message(new_user(), q))
    assert not answer.text.startswith("Когда напомнить")


async def test_answer_cache_saves_llm_calls(pool):
    core, provider = make_core(pool)
    q = "Как ИП на УСН платить авансовые платежи?"
    _, first = await collect(core.handle_message(new_user(), q))
    calls = len([c for c in provider.calls if c[0].startswith("stream")])
    _, second = await collect(core.handle_message(new_user(), q))
    assert len([c for c in provider.calls if c[0].startswith("stream")]) == calls
    assert second.trace.get("llm_cache") and second.text == first.text and second.sources


async def test_failover_provider_switches_on_rate_limit():
    from shturman.llm.base import LLMError
    from shturman.llm.failover import FailoverProvider

    class Busy:
        name = "a"

        async def stream(self, messages, **kw):
            raise LLMError("429 Too Many Requests")
            yield ""

        async def complete(self, messages, **kw):
            raise LLMError("429 Too Many Requests")

    p = FailoverProvider(Busy(), FakeProvider())
    from shturman.llm.base import ChatMessage
    text = "".join([x async for x in p.stream([ChatMessage("user", "вопрос")], model="m")])
    assert text and await p.complete([ChatMessage("user", "x")], model="m") == '{"queries": []}'


async def test_thumbs_down_removes_answer_from_cache(pool):
    core, provider = make_core(pool)
    q = "Как ИП на УСН платить авансовые платежи?"
    ref = new_user()
    _, first = await collect(core.handle_message(ref, q))
    assert "_cache_key" not in first.trace and core.answer_cache.items
    await collect(core.handle_action(ref, "fb", f"down:{first.message_id}"))
    calls = len([c for c in provider.calls if c[0].startswith("stream")])
    _, second = await collect(core.handle_message(new_user(), q))
    assert not second.trace.get("llm_cache")
    assert len([c for c in provider.calls if c[0].startswith("stream")]) == calls + 1


def test_follow_up_question_comes_from_cited_sources(pool):
    """Подсказка «❓ …» берётся только из материалов, на которые ссылается ответ."""
    from shturman.retrieval.search import Hit
    core, _ = make_core(pool)

    def hit(uid, section):
        return Hit(1, uid, "chunk", section, "текст", "article", "Материал", None, "open", True, [], None)
    hits = [hit("other", "Что такое патент на изобретение и зачем он бизнесу"), hit("used", "Кто может применять ПСН")]
    q = "Что выгоднее для кофейни: патент или УСН?"
    assert core._next_action(q, hits, None, {}, cited={"used"}).text == "❓ Кто может применять ПСН?"
    assert core._next_action(q, hits[:1], None, {}, cited={"used"}) is None


async def test_refusal_with_confident_search_is_retried_once(pool):
    """«Патент или УСН для кофейни»: поиск нашёл материалы, а модель ответила НЕТ_ОТВЕТА — переспрашиваем."""
    from shturman.dialog import texts as T
    from shturman.llm.fake import default_answer

    def plan(messages):
        if messages[-1].content == T.RETRY_GENERAL:
            return default_answer(messages[:-2])
        return '{"queries": []}'
    core, provider = make_core(pool, answer=lambda m: "НЕТ_ОТВЕТА")
    provider.plan = plan
    _, answer = await collect(core.handle_message(new_user(), "Как ИП на УСН платить авансовые платежи?"))
    assert answer.kind in ("answer", "partial") and answer.trace.get("llm_retry_general") and answer.sources


async def test_refusal_without_matching_fragments_is_not_found(pool):
    """Отказ модели и ни одного фрагмента со словами вопроса в названии — честное «нет в материалах»."""
    core, _ = make_core(pool, answer=lambda m: "НЕТ_ОТВЕТА")
    _, answer = await collect(core.handle_message(new_user(), "Как оформить визу для выставки в Китае?"))
    assert answer.kind in ("not_found", "offtopic")
