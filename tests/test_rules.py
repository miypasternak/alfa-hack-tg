import pytest

from shturman.dialog.links import allowed, official_for, strip_urls
from shturman.dialog.profile import describe, extract_slots, fact_label
from shturman.dialog.rules import (
    broad_rule, clarify_rule, is_business, is_complex, is_followup, is_greeting, is_thanks, looks_like_question,
    split_question,
)
from shturman.core.settings import get_settings
from shturman.llm.pii import mask_pii


def slots(text):
    return {(h.slot, h.value, h.explicit) for h in extract_slots(text)}


@pytest.mark.parametrize("text, expected", [
    ("я ИП на упрощёнке 6%, у меня 2 сотрудника",
     {("tax_regime", "usn_income", True), ("legal_form", "ip", True), ("has_employees", "yes", True)}),
    ("у нас ООО на ОСНО, работаем на Ozon",
     {("tax_regime", "osno", True), ("legal_form", "ooo", True), ("industry", "ECom", True)}),
    ("я самозанятый фотограф", {("tax_regime", "npd", True), ("legal_form", "npd", True), ("industry", "Услуги", True)}),
    ("Хочу открыть кофейню, с чего начать?", {("business_stage", "idea", True), ("industry", "HoReСa", True)}),
    ("Как ИП на УСН доходы минус расходы платить налоги?",
     {("tax_regime", "usn_income_expense", False), ("legal_form", "ip", False)}),
    ("у меня патент", {("tax_regime", "psn", True)}),
    ("перешёл на автоупрощёнку", {("tax_regime", "ausn", False)}),
])
def test_extract_slots(text, expected):
    assert slots(text) == expected


def test_no_false_positives():
    assert slots("как работает ипотека для бизнеса") == set()  # «ип» внутри слова — не ИП
    assert slots("принцип работы кассы") == set()


def test_labels():
    assert fact_label("has_employees", "yes") == "есть сотрудники"
    profile = {"legal_form": {"value": "ip"}, "tax_regime": {"value": "usn_income"}, "has_employees": {"value": "no"}}
    assert describe(profile) == "ИП, УСН «Доходы», без сотрудников"


@pytest.mark.parametrize("question, profile, slot", [
    ("Как платить налоги?", {}, "tax_regime"),
    ("какие налоги платит ИП", {}, "tax_regime"),
    ("Как платить налоги?", {"tax_regime": {"value": "npd"}}, None),     # режим уже известен
    ("Как платить налоги на УСН?", {}, None),                            # режим назван в вопросе
    ("Что такое налог?", {}, None),                                      # определение — уточнять нечего
    ("Когда сдавать 6-НДФЛ?", {}, None),                                 # конкретная форма
    ("Как зарегистрировать бизнес?", {}, "legal_form"),
    ("Как зарегистрировать ИП?", {}, None),
])
def test_clarify_rule(question, profile, slot):
    rule = clarify_rule(question, profile, extract_slots(question))
    assert (rule.slot if rule else None) == slot


def test_broad_questions():
    assert broad_rule("Как увеличить продажи?") and broad_rule("как найти клиентов")
    assert broad_rule("с чего начать бизнес?")
    assert broad_rule("Как увеличить продажи на Wildberries карточками?") is None


def test_question_shapes():
    assert is_complex("Что выгоднее: патент или УСН?") and is_complex("Как открыть ИП и какой режим выбрать?")
    assert not is_complex("Как открыть ООО?")
    assert is_followup("а для ООО?") and is_followup("а сроки?") and not is_followup("Как открыть ООО и сколько стоит?")
    assert is_greeting("Привет!") and is_greeting("добрый день") and not is_greeting("привет, как открыть ИП?")
    assert is_thanks("спасибо!") and not is_thanks("спасибо, а как платить налоги на патенте в Москве?")
    assert looks_like_question("подскажи про кассу") and not looks_like_question("я ИП на УСН")
    assert split_question("Как открыть ИП и какой режим выбрать?") == ["Как открыть ИП", "какой режим выбрать"]
    assert is_business("визу для выставки в Китае") and not is_business("рецепт борща со свёклой")


def test_pii_masking():
    text = ("Мой телефон +7 (916) 123-45-67, почта ivan@mail.ru, ИНН 771234567890, карта 2200 1234 5678 9012, "
            "счёт 40802810123456789012, СНИЛС 123-456-789 01")
    masked = mask_pii(text)
    for secret in ("916", "ivan@", "771234567890", "2200 1234", "40802810", "123-456-789"):
        assert secret not in masked
    for tag in ("[ТЕЛЕФОН]", "[EMAIL]", "[ИНН]", "[КАРТА]", "[СЧЁТ]", "[СНИЛС]"):
        assert tag in masked
    assert mask_pii("УСН 6%, оборот 2 400 000 рублей, 2026 год") == "УСН 6%, оборот 2 400 000 рублей, 2026 год"


def test_links_whitelist():
    s = get_settings()
    assert allowed("https://kurs.alfabank.ru/articles/x/", s)
    assert allowed("https://www.nalog.gov.ru/", s)
    assert not allowed("https://competitor-school.ru/course", s)
    assert not allowed("javascript:alert(1)", s) and not allowed(None, s)
    assert strip_urls("Смотрите на https://competitor.ru/x и www.other.ru.") == "Смотрите на  и "
    assert official_for("как платить налог УСН")[0]["url"] == "https://www.nalog.gov.ru/"
    assert official_for("рецепт борща") == []
