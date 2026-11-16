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
                                 "ИП, УСН «Доходы»", True, [{"role": "user", "text": "привет"}], "BizHackAI")
    assert msgs[0].role == "system" and "BizHackAI" in msgs[0].content and "начинающий" in msgs[0].content
    user = msgs[1].content
    assert '<source id="1" title="Статья \'Авансы\'">' in user and "ИП, УСН «Доходы»" in user and "Вопрос:" in user


def test_renumber_citations():
    from shturman.dialog.answering import renumber_citations

    text, refs, tail = renumber_citations("Суть.\n\nЧто сделать:\n1. Шаг.\n\n[1], [2], [3], [6].",
                                          {1: "a", 2: "b", 3: "c", 6: "d"})
    assert "[" not in text and refs == [] and tail == [1, 2, 3, 6]
    text, refs, tail = renumber_citations("До 28-го [3]. Уведомление до 25-го [1][1] [6]. Ещё [4].",
                                          {1: "a", 3: "c", 4: "c", 6: "d"})
    assert text == "До 28-го[1]. Уведомление до 25-го[2][3]. Ещё[1]." and refs == [3, 1, 6] and tail == []
    text, _, _ = renumber_citations("Факт [1].\nИсточники: [1], [2]", {1: "a", 2: "b"})
    assert text == "Факт[1]."


def test_drop_unsupported_claims():
    from shturman.dialog.answering import drop_unsupported
    text = ("На УСН «Доходы» налог 6% [1]. Касса не нужна, площадка сама выдаёт чеки [НЕТ В ИСТОЧНИКАХ].\n\n"
            "Что сделать:\n1. Платить налог раз в квартал [1].\n2. Проверить кассу [НЕТ В ИСТОЧНИКАХ].")
    out, removed = drop_unsupported(text)
    assert removed == 2 and "НЕТ В ИСТОЧНИКАХ" not in out and "Касса не нужна" not in out
    assert "налог 6% [1]." in out and "1. Платить налог раз в квартал [1]." in out
    assert drop_unsupported("Обычный ответ [1].") == ("Обычный ответ [1].", 0)


def test_opposite_intent_filter():
    from shturman.recsys.recommender import _opposite
    assert _opposite("Как открыть ИП онлайн?", "Заявление о закрытии ИП по форме Р26001")
    assert _opposite("Как закрыть ИП с долгами?", "Как открыть ИП")
    assert not _opposite("Как открыть ИП онлайн?", "Какие документы нужны для открытия ИП")


def test_profile_gap_note_is_dropped_only_when_not_asked():
    from shturman.dialog.answering import drop_profile_gaps, is_partial
    profile = "ИП, УСН «Доходы», есть сотрудники, сфера — розничная торговля"
    text = ("Срок подачи 3-НДФЛ — до 30 апреля следующего года [1].\n\n"
            "Нет в материалах: информация конкретно по УСН «Доходы»")
    out, dropped = drop_profile_gaps(text, "Напомни, какие сроки сдачи 3-НДФЛ?", profile)
    assert dropped and not is_partial(out) and out.endswith("[1].")
    # про УСН спросили сами — пометка остаётся
    out, dropped = drop_profile_gaps(text, "Какие сроки сдачи 3-НДФЛ на УСН «Доходы»?", profile)
    assert not dropped and is_partial(out)
    # пробел по теме вопроса, а не профиля — остаётся
    other = "Ответ [1].\n\nНет в материалах: штрафы за опоздание с декларацией"
    assert drop_profile_gaps(other, "Какие сроки сдачи 3-НДФЛ и штрафы?", profile)[1] == []
    assert drop_profile_gaps(other, "Какие сроки сдачи 3-НДФЛ?", profile)[1] == []


def test_citation_groups_are_deduplicated():
    from shturman.dialog.answering import renumber_citations
    text, order, _ = renumber_citations("Ставка 4% или 6% [1][3][1][2]. Срок — 28 число [2][1][2].",
                                        {1: "a", 2: "b", 3: "c"})
    assert text == "Ставка 4% или 6%[1][2][3]. Срок — 28 число[3][1]." or \
        ("[1][2][3]." in text and "[3][1]." in text), text


def test_expert_offer_moves_into_gap_line():
    from shturman.dialog.answering import is_partial, offer_expert
    out = offer_expert("Ответ [1].\n\nНет в материалах: конкретные коды ОКВЭД.")
    assert out.endswith("Нет в материалах: конкретные коды ОКВЭД — могу передать этот вопрос эксперту.")
    assert is_partial(out)
    again = offer_expert("Ответ.\n\nНет в материалах: подтверждение части ответа — уточните её у эксперта.")
    assert again.count("эксперт") == 1


def test_source_date_reaches_the_model():
    from datetime import datetime
    from shturman.dialog.answering import build_answer_messages
    from shturman.retrieval.search import Hit
    hit = Hit(1, "a", "chunk", "Взносы", "Взносы — 53 658 руб.", "article", "Гайд", None, "open", True, [],
              datetime(2025, 2, 3))
    msgs = build_answer_messages("Сколько взносов?", [hit], "", False, [], "BizHackAI")
    assert 'updated="2025-02"' in msgs[-1].content and "самого свежего источника" in msgs[0].content


def test_niche_materials_only_for_their_niche():
    from shturman.recsys.recommender import _other_niche
    assert _other_niche("Маникюрная студия: открываем с экспертами", "Как привлечь клиентов в студию дизайна интерьеров?")
    assert not _other_niche("Маникюрная студия: открываем с экспертами", "Как открыть маникюрный салон?")
    assert not _other_niche("Маркетплейсы: с чего начать и как преуспeть", "С чего начать продажи на Wildberries?")
    assert not _other_niche("Маркетплейсы: с чего начать и как преуспeть", "Как найти поставщика? ECom")  # сфера из профиля
    assert _other_niche("Бизнес на Авито: лёгкая продажа товаров", "Как вести управленческий учёт?")
    assert not _other_niche("Где взять деньги на бизнес", "Как получить субсидию?")


def test_personal_and_cited_gaps_are_dropped():
    from shturman.dialog.answering import drop_personal_gaps
    for gap in ("конкретные реквизиты вашей налоговой инспекции", "точная ставка по вашему региону",
                "шаги для частного случая пользователя", "подача единой декларации вместо нулевой[3]"):
        text, dropped = drop_personal_gaps(f"Ответ [1].\n\nНет в материалах: {gap}.")
        assert dropped and text == "Ответ [1]."
    keep = "Ответ [1].\n\nНет в материалах: конкретные коды ОКВЭД для маркетплейсов."
    assert drop_personal_gaps(keep) == (keep, [])


def test_past_year_figures_are_flagged():
    from shturman.dialog.answering import flag_past_figures
    text, n = flag_past_figures("Взносы: в 2025 году они составляют 53 658 рублей[3].", 2026)
    assert n == 1 and "53 658 рублей (данные за 2025 год — актуальную сумму уточните)[3]." in text
    assert flag_past_figures("Если доход за 2025 год превысил 20 млн рублей[1].", 2026)[1] == 0
    assert flag_past_figures("В 2025 году — 53 658 руб., в 2026 году — 57 390 руб.[1]", 2026)[1] == 0


def test_comma_separated_citations_are_normalised():
    from shturman.dialog.answering import clean_answer
    assert clean_answer("Следите за распределением.[1],[2]") == "Следите за распределением.[1][2]"


def test_invention_patent_not_offered_for_tax_patent():
    from shturman.recsys.recommender import other_niche
    assert other_niche("Патент на изобретение: когда нужен и как получить", "Что выгоднее для кофейни: патент или УСН?")
    assert not other_niche("Патент на изобретение: когда нужен и как получить", "Как запатентовать изобретение?")
    assert not other_niche("Патент на розничную торговлю в 2026 году", "Что выгоднее для кофейни: патент или УСН?")


def test_invented_abbreviation_expansion_is_removed():
    from shturman.dialog.answering import drop_unsupported_expansions
    src = "МЧД — машиночитаемая доверенность для «Честного знака». ЕНС — единый налоговый счёт."
    text, dropped = drop_unsupported_expansions("Создайте МЧД (маркетинговую цифровую документацию)[3].", src)
    assert text == "Создайте МЧД[3]." and dropped
    assert drop_unsupported_expansions("ЕНС (Единый налоговый счёт) — это счёт.", src)[1] == []
    assert drop_unsupported_expansions("Подайте форму (КНД 1110355).", src)[1] == []
