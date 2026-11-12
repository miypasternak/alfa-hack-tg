from shturman.dialog.answering import (
    build_answer_messages, cited, clean_answer, drop_invalid_citations, is_no_answer, is_partial,
    might_be_no_answer, overlap_grounded, parse_plan,
)
from shturman.retrieval.search import Hit


def hit(text, title="Статья"):
    return Hit(1, "article:1", "text", "", text, "article", title, "https://kurs.alfabank.ru/a/", "open", True, [],
               None)


def test_citations():
    assert cited("Срок — 28 апреля [1]. Подробнее [3][1], [9].", 3) == [1, 3]
    assert drop_invalid_citations("Факт [1] и выдумка [7].", 3) == "Факт [1] и выдумка ."


def test_no_answer_marker():
    assert is_no_answer("НЕТ_ОТВЕТА") and is_no_answer("  «НЕТ_ОТВЕТА». ") and not is_no_answer("Ответ есть [1]")
    assert might_be_no_answer("НЕТ_") and might_be_no_answer("НЕТ_ОТВЕТА") and not might_be_no_answer("Налог")


def test_partial_and_clean():
    assert is_partial("Ответ [1].\nНет в материалах: регистрация знака в Китае.")
    assert clean_answer("Ответ  \n\n\n\nсм. https://evil.ru/x [1]") == "Ответ\n\nсм.  [1]"


def test_overlap_grounding():
    hits = [hit("Авансовые платежи по УСН платят до 28 числа месяца после квартала через единый налоговый счёт.")]
    assert overlap_grounded("Авансовые платежи по УСН платят до 28 числа через единый налоговый счёт.", hits)
    assert not overlap_grounded("Купите биткоин, курс вырастет вдвое к весне следующего года обязательно.", hits)


def test_plan_parsing():
    assert parse_plan('Вот: {"queries": ["как открыть ИП", "выбор режима", "как открыть ИП"]}') == \
        ["как открыть ИП", "выбор режима"]
    assert parse_plan("не JSON") == [] and parse_plan('{"queries": "строка"}') == []


def test_prompt_contains_sources_and_profile():
    msgs = build_answer_messages("Как платить аванс?", [hit("Текст про аванс", 'Статья "Авансы"')],
                                 "ИП, УСН «Доходы»", True, [{"role": "user", "text": "привет"}], "BizHackAL")
    assert msgs[0].role == "system" and "BizHackAL" in msgs[0].content and "начинающий" in msgs[0].content
    user = msgs[1].content
    assert '<source id="1" title="Статья \'Авансы\'">' in user and "ИП, УСН «Доходы»" in user and "Вопрос:" in user
