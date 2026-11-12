"""Главный инвариант защиты платного контента: текст есть только у открытых материалов."""
from shturman.core.settings import Env, Settings
from shturman.etl.indexer import build_chunks
from shturman.etl.source import Item, Source, strictest
from shturman.etl.textnorm import Segment

SETTINGS = Settings(Env(), {
    "urls": {"course": "/courses/{slug}/", "article": "/articles/{slug}/"},
    "access": {}, "industries": {}, "chunking": {},
})


def test_strictest_order():
    assert strictest("open", "subscription") == "subscription"
    assert strictest("paid", "subscription") == "paid"
    assert strictest("open", "paid", "closed") == "closed"


def test_unknown_access_type_is_closed():
    source = Source(conn=None, settings=SETTINGS)  # соединение для этого метода не нужно
    assert source.access_by_type_title("Открытый") == "open"
    assert source.access_by_type_title("По подписке") == "subscription"
    assert source.access_by_type_title("Платный") == "paid"
    assert source.access_by_type_title(None) == "closed"
    assert source.access_by_type_title("Что-то новое") == "closed"


def test_finish_strips_text_of_restricted_items():
    source = Source(conn=None, settings=SETTINGS)
    for access in ("subscription", "paid", "closed"):
        item = Item("course", "id", "Курс", "slug", access=access, segments=[Segment("text", "СЕКРЕТНЫЙ ТЕКСТ УРОКА")])
        assert source._finish(item).segments == []
    opened = Item("article", "id", "Статья", "slug", access="open", segments=[Segment("text", "Открытый текст")])
    assert source._finish(opened).segments


def test_build_chunks_never_emits_text_for_restricted_items():
    secret = "СЕКРЕТНЫЙ ТЕКСТ УРОКА " * 30
    paid = Item("course", "1", "Платный курс", "p", access="paid", card_text="Платный курс: описание.",
                segments=[Segment("text", secret)])  # даже если текст каким-то образом остался
    free = Item("article", "2", "Статья", "a", access="open", card_text="Статья: описание.",
                segments=[Segment("text", "Открытый текст статьи. " * 20)])
    rows = build_chunks([paid, free], SETTINGS)
    paid_rows = [r for r in rows if r["item"] is paid]
    assert [r["kind"] for r in paid_rows] == ["card"]
    assert all("СЕКРЕТНЫЙ" not in r["text"] for r in rows)
    assert any(r["kind"] == "text" for r in rows if r["item"] is free)


def test_recommendable_requires_url_and_not_closed():
    assert not Item("course", "1", "Курс", access="closed", url="https://x").recommendable
    assert not Item("course", "1", "Курс", access="open", url=None).recommendable
    assert Item("course", "1", "Курс", access="paid", url="https://x").recommendable


def test_url_templates():
    assert SETTINGS.url_for("course", "abc") == "https://kurs.alfabank.ru/courses/abc/"
    assert SETTINGS.url_for("course", None) is None
    assert SETTINGS.url_for("unknown", "abc") is None
