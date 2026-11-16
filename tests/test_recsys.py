"""Рекомендации: рычаг баланса, лестница ценности, маршрут, проверка на утечку, «не по теме», офлайн-оценка."""
import itertools
import uuid
from datetime import datetime, timezone

import pytest

from shturman.core.settings import get_settings
from shturman.dialog.answering import title_match, title_overlap
from shturman.dialog.core import AssistantCore, UserRef
from shturman.guards.leak import LeakGuard, shingles
from shturman.llm.fake import FakeProvider
from shturman.llm.gate import LLMGate, ModelSet
from shturman.recsys.commerce import decide, readiness
from shturman.recsys.recommender import canonical_topic
from shturman.store import repo

_run = uuid.uuid4().hex[:8]
_ids = itertools.count()


def new_user() -> UserRef:
    return UserRef("test", f"recs-{_run}-{next(_ids)}")


def make_core(pool, balance=0.5, **fake):
    core = AssistantCore(pool, get_settings(), LLMGate(FakeProvider(**fake), ModelSet("main", "fast")))
    core.recommender.balance = balance
    return core


async def ask(core, ref, text=None, action=None, arg=""):
    gen = core.handle_message(ref, text) if text else core.handle_action(ref, action, arg)
    answer = None
    async for ev in gen:
        if ev.type == "answer":
            answer = ev.answer
    return answer


def set_profile(pool, ref, **slots):
    with pool.connection() as conn:
        uid, _ = repo.get_or_create_user(conn, ref.channel, ref.external_id)
        for k, v in slots.items():
            repo.save_slot(conn, uid, k, v, "explicit")


def actions(answer):
    return [(b.action, b.arg) for row in answer.buttons for b in row]


# ── модульные ──────────────────────────────────────────────────────────────
def test_commerce_lever():
    profile = {"business_stage": {"value": "operating"}, "tax_regime": {"value": "usn_income"}}
    hot = {"topics": {"Налоги": 3}, "answers": 5}
    q = "Как платить НДС на УСН, хочу разобраться подробно"
    assert decide(q, profile, hot, "Налоги", 0.0).allowed is False          # 0 — только по запросу
    assert decide(q, profile, hot, "Налоги", 0.5).allowed is True           # интерес подтверждён
    assert decide("Как платить НДС?", {}, {"answers": 1}, "Налоги", 0.5).allowed is False
    assert decide("Как платить НДС?", {}, {"answers": 1}, "Налоги", 1.0).allowed is True
    assert decide("Есть ли курс по налогам?", {}, {}, "Налоги", 0.0).allowed is True   # прямой запрос


def test_commerce_frequency_and_decline():
    profile = {"business_stage": {"value": "operating"}, "tax_regime": {"value": "usn_income"}}
    q = "хочу разобраться подробно в налогах"
    recent = {"topics": {"Налоги": 3}, "answers": 6, "paid_last_answer": 5}
    assert decide(q, profile, recent, "Налоги", 0.5).allowed is False      # не чаще раза в три ответа
    assert decide(q, profile, recent, "Налоги", 1.0).allowed is True
    declined = {"topics": {"Налоги": 3}, "answers": 9,
                "paid_declined": {"Налоги": datetime.now(timezone.utc).isoformat()}}
    assert decide(q, profile, declined, "Налоги", 1.0).allowed is False
    score, signals = readiness(q, profile, declined, "Налоги")
    assert score < 0.5 and any("отказался" in s for s in signals)


def test_topics_and_titles():
    assert canonical_topic("Маркeтплейсы") == "Маркетплейсы"     # латинская «e» внутри слова
    assert canonical_topic("Налоги и законы") == canonical_topic("Налоги") == "Налоги"
    assert canonical_topic("cxc") is None
    assert title_overlap("Есть ли курс по управлению командой?", "Как управлять командой") == 2
    assert title_overlap("Есть ли курс по управлению командой?", "Приказ о продлении срока командировки") == 1
    assert title_match("визу в Китай для выставки", "Бизнес с Китаем") and not title_match("рецепт борща", "Нейросети")


def test_leak_guard_unit():
    secret = "Чтобы правильно учесть возврат товара от маркетплейса, продавец уменьшает доходы в периоде возврата"
    guard = LeakGuard(shingles(secret))
    assert guard.is_leak(f"Коротко: {secret}. [1]")
    assert not guard.is_leak("Возвраты учитываются по правилам вашего режима налогообложения [1].")


# ── на реальном индексе ────────────────────────────────────────────────────
async def test_value_ladder_and_paid_slot(pool):
    core = make_core(pool, balance=0.5)
    ref = new_user()
    set_profile(pool, ref, legal_form="ip", tax_regime="usn_income", industry="ECom", business_stage="operating")
    first = await ask(core, ref, "Как рассчитать авансовый платёж по УСН?")
    assert first.kind == "answer"
    assert all(m.access != "closed" and m.url.startswith("https://kurs.alfabank.ru/") for m in first.materials)
    assert all(m.slot in ("now", "next", "system") and m.why for m in first.materials)
    assert not any(m.slot == "system" for m in first.materials)       # на первый вопрос платное не предлагаем
    rec = first.trace["recommendations"]
    assert rec["commerce"]["allowed"] is False and rec["candidates"]
    second = await ask(core, ref, "Как вести налоговый учёт продаж на маркетплейсе?")
    # второй вопрос по теме у работающего бизнеса с известным профилем — интерес подтверждён
    assert second.trace["recommendations"]["commerce"]["allowed"] is True
    paid = [m for m in second.materials if m.slot == "system"]
    assert paid and paid[0].access in ("paid", "subscription") and paid[0].price
    assert ("nopaid", "") in actions(second)
    third = await ask(core, ref, "Как платить НДС на УСН при продаже на маркетплейсах, хочу разобраться подробно")
    assert not any(m.slot == "system" for m in third.materials)            # не чаще раза в три ответа
    assert "назад" in third.trace["recommendations"]["commerce"]["reason"]
    toast = await ask(core, ref, action="nopaid")
    assert toast.kind == "toast"
    for q in ("Хочу подробно разобраться с налогами на маркетплейсах", "Какие налоги на маркетплейсах, подробно?",
              "Как учитывать возвраты на маркетплейсе на УСН?"):
        later = await ask(core, ref, q)
        assert not any(m.slot == "system" for m in later.materials)       # отказ действует неделю


async def test_balance_zero_only_on_request(pool):
    core = make_core(pool, balance=0.0)
    ref = new_user()
    set_profile(pool, ref, legal_form="ip", tax_regime="usn_income", business_stage="operating")
    for q in ("Как рассчитать авансовый платёж по УСН?", "Как вести учёт на УСН?",
              "Хочу подробно разобраться в УСН"):
        answer = await ask(core, ref, q)
        assert not any(m.slot == "system" for m in answer.materials)
    asked = await ask(core, ref, "Есть ли курс про управление командой?")
    assert asked.trace["recommendations"]["commerce"]["explicit"] is True


async def test_next_action_and_plan(pool):
    core = make_core(pool)
    ref = new_user()
    set_profile(pool, ref, legal_form="ip", tax_regime="usn_income")
    await ask(core, ref, "Как рассчитать авансовый платёж по УСН?")
    second = await ask(core, ref, "Как вести налоговый учёт на УСН?")
    assert ("plan", "t") in actions(second)
    plan = await ask(core, ref, action="plan", arg="t")
    assert plan.kind == "plan" and len(plan.plan) >= 2 and ("pdone", "0") in actions(plan)
    assert all(s["url"].startswith("https://kurs.alfabank.ru/") for s in plan.plan)
    done = await ask(core, ref, action="pdone", arg="0")
    assert done.plan[0]["done"] and "1 из" in done.text
    again = await ask(core, ref, "Что ещё про авансовые платежи по УСН?")
    assert ("plan", "show") in actions(again)


async def test_plan_by_request_and_command(pool):
    core = make_core(pool)
    ref = new_user()
    plan = await ask(core, ref, "Составь план обучения по маркетплейсам")
    assert plan.kind == "plan" and "маркетплейс" in plan.text.lower()
    ask_topic = await ask(core, ref, action="plan", arg="new")
    assert "теме" in ask_topic.text
    plan2 = await ask(core, ref, "госзакупки")
    assert plan2.kind == "plan" and "госзакупки" in plan2.text
    view = None
    async for ev in core.plan_view(ref):
        view = ev.answer
    assert view.kind == "plan"


async def test_leak_guard_replaces_answer(pool):
    with pool.connection() as conn:
        row = conn.execute('''SELECT e."HtmlContent"::text AS h FROM "LessonEmbedItems" e
            JOIN "CourseLessonBindings" b ON b."LessonId" = e."LessonId"
            JOIN kb.items i ON i.source_id = b."CourseId" AND i.item_type = 'course'
            WHERE i.access IN ('paid', 'subscription') AND e."Type" = 0 AND length(e."HtmlContent") > 600
            LIMIT 1''').fetchone()
    from shturman.etl.textnorm import plain

    secret = plain(row["h"])[:700]
    core = make_core(pool, answer=lambda m: f"{secret} [1]")
    answer = await ask(core, new_user(), "Как рассчитать авансовый платёж по УСН?")
    assert answer.kind == "guarded" and secret[:80] not in answer.text
    assert answer.trace["guards"]["paid_leak_shingles"] >= 2


@pytest.mark.parametrize("marker", ["НЕТ_ОТВЕТА", "ВНЕ_ТЕМЫ"])
async def test_offtopic_on_every_branch(pool, marker):
    core = make_core(pool, answer=lambda m: marker)
    answer = await ask(core, new_user(), "Рецепт борща")
    assert answer.kind == "offtopic" and not answer.materials and ("exp", "") not in actions(answer)


async def test_business_question_without_answer_keeps_expert(pool):
    core = make_core(pool, answer=lambda m: "НЕТ_ОТВЕТА")
    answer = await ask(core, new_user(), "Как получить визу в Китай для поездки на выставку?")
    assert answer.kind == "not_found" and ("exp", "") in actions(answer)
    assert all(title_match("Как получить визу в Китай для поездки на выставку", m.title) for m in answer.materials)


async def test_ungrounded_offtopic_answer(pool):
    core = make_core(pool, answer=lambda m: "Борщ варят из свёклы, капусты и картофеля три часа подряд на огне.")
    answer = await ask(core, new_user(), "Рецепт борща")
    assert answer.kind == "offtopic"


def test_offline_evaluation_runs(db):
    from shturman.recs_eval import evaluate, evaluate_cold_start, load_card_vectors, load_history, load_platform_links

    history, meta, cands = load_history(db)
    report = evaluate(history, meta, cands, load_card_vectors(db, list(meta)), load_platform_links(db))
    res = report["leave_last_out"]
    assert set(res) == {"Популярные", "По теме", "Рекомендации платформы", "Наш гибрид"}
    for method in res.values():
        m = method["all"]
        assert m["cases"] > 100 and all(0 <= m[k] <= 1 for k in m if k != "cases")
    assert sum(report["hybrid_weights"].values()) > 0
    cold = evaluate_cold_start(history, cands)
    assert all(0 <= v["HitRate@5"] <= 1 for v in cold.values())
