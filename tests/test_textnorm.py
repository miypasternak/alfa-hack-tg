from shturman.etl.textnorm import Segment, block_to_segments, html_to_segments, plain


def test_html_headings_and_paragraphs():
    html = '<h2><span style="color:red">Сроки</span></h2><p>Аванс до <b>28 апреля</b>.</p><p><br></p><p>Дальше.</p>'
    assert html_to_segments(html) == [
        Segment("heading", "Сроки"), Segment("text", "Аванс до 28 апреля."), Segment("text", "Дальше."),
    ]


def test_html_lists_links_and_junk():
    html = ('<ul><li>Первый</li><li>Второй <a href="https://example.com/x">по ссылке</a></li></ul>'
            '<script>alert(1)</script><p>﻿Текст&nbsp;с   пробелами</p><img src="x.png">')
    texts = [s.text for s in html_to_segments(html)]
    assert texts == ["— Первый", "— Второй по ссылке", "Текст с пробелами"]
    assert "example.com" not in " ".join(texts)  # внешние адреса в текст не попадают


def test_plain_text_and_empty():
    assert html_to_segments("Просто строка") == [Segment("text", "Просто строка")]
    assert html_to_segments("") == [] and html_to_segments(None) == []
    assert plain("<p>Раз</p><p>Два</p>") == "Раз Два"


def test_callout_block():
    params = '{"title": "Важно", "description": "<p>Срок — 28-е число.</p>", "color": "#EF3124"}'
    assert block_to_segments(2, None, params) == [Segment("text", "Важно. Срок — 28-е число.")]


def test_list_block():
    params = '{"title": "Что учесть:", "isOrderedList": false, "items": ["Раз", "<b>Два</b>"]}'
    assert block_to_segments(4, None, params) == [Segment("text", "Что учесть:\n— Раз\n— Два")]


def test_quote_file_example_blocks():
    assert block_to_segments(3, None, '{"text": "Цитата"}') == [Segment("text", "«Цитата»")]
    assert block_to_segments(6, None, '{"fileName": "Бланк.docx"}')[0].text == "Файл для скачивания: Бланк.docx"
    assert block_to_segments(13, None, '{"title": "Пример", "text": "<p>ООО платит</p>"}')[0].text == "Пример: ООО платит"


def test_non_text_blocks_and_broken_json_are_skipped():
    for block_type in (1, 5, 7, 8, 9, 14, 99):
        assert block_to_segments(block_type, "<p>x</p>", '{"alt": "картинка", "utm": "https://promo"}') == []
    assert block_to_segments(2, None, "{broken") == []
    assert block_to_segments(4, None, '["не объект"]') == []
