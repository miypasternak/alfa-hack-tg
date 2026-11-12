"""Проверки на реальном дампе: индекс собран правильно, поиск находит нужное, закрытое не утекло."""
import pytest

from shturman.core.settings import get_settings
from shturman.dialog.core import AssistantCore
from shturman.retrieval.embedder import get_embedder
from shturman.retrieval.reranker import get_reranker
from shturman.retrieval.search import Searcher


@pytest.fixture(scope="module")
def searcher(db):
    s = get_settings()
    model = db.execute("SELECT embedding_model FROM kb.index_meta").fetchone()["embedding_model"]
    return Searcher(db, s, get_embedder(model), get_reranker("none"))


def one(db, sql, params=None):
    return db.execute(sql, params).fetchone()


def test_catalog_counts_match_dump(db):
    assert one(db, 'SELECT count(*) AS n FROM "Articles"')["n"] == 855
    assert one(db, "SELECT count(*) AS n FROM kb.items WHERE item_type = 'glossary'")["n"] == 351
    assert one(db, "SELECT count(*) AS n FROM kb.items WHERE item_type = 'document'")["n"] == 247
    assert one(db, "SELECT count(*) AS n FROM kb.items WHERE item_type = 'calculator'")["n"] == 7


def test_only_published_items_are_indexed(db):
    drafts = one(db, '''SELECT count(*) AS n FROM kb.items i JOIN "Articles" a ON a."Id" = i.source_id
                        JOIN "Statuses" s ON s."Id" = a."StatusId" WHERE s."Title" <> 'Опубликовано' ''')["n"]
    assert drafts == 0


def test_restricted_items_have_card_only(db):
    leaked = one(db, """SELECT count(*) AS n FROM kb.chunks c JOIN kb.items i ON i.uid = c.item_uid
                        WHERE i.access <> 'open' AND c.kind <> 'card'""")["n"]
    assert leaked == 0


def test_no_lesson_of_restricted_course_is_indexed(db):
    leaked = one(db, '''
        SELECT count(*) AS n FROM kb.items i
        JOIN "CourseLessonBindings" b ON b."LessonId" = i.source_id
        JOIN "Courses" c ON c."Id" = b."CourseId"
        LEFT JOIN "CourseTypes" t ON t."Id" = c."TypeId"
        WHERE i.item_type = 'lesson'
          AND (t."Title" IS DISTINCT FROM 'Открытый' OR c."IsClosed" OR c."Cost" IS NOT NULL
               OR c."Id" IN (SELECT "CourseId" FROM "CourseSubscriptions"))''')["n"]
    assert leaked == 0


def test_restricted_lesson_text_is_absent_from_index(db):
    """Берём длинные абзацы из уроков платных и подписочных курсов и ищем их в индексе дословно."""
    rows = db.execute('''
        SELECT e."HtmlContent"::text AS html FROM "LessonEmbedItems" e
        JOIN "CourseLessonBindings" b ON b."LessonId" = e."LessonId"
        JOIN "Courses" c ON c."Id" = b."CourseId" JOIN "CourseTypes" t ON t."Id" = c."TypeId"
        WHERE e."Type" = 0 AND t."Title" IN ('Платный', 'По подписке') AND length(e."HtmlContent") > 400
        LIMIT 60''').fetchall()
    assert rows, "в дампе должны быть тексты закрытых уроков"
    from shturman.etl.textnorm import html_to_segments

    checked = 0
    for r in rows:
        for seg in html_to_segments(r["html"]):
            if seg.kind == "text" and len(seg.text) > 150:
                probe = seg.text[20:140]
                found = one(db, "SELECT count(*) AS n FROM kb.chunks WHERE position(%s in text) > 0", (probe,))["n"]
                assert found == 0, f"текст закрытого урока найден в индексе: {probe[:60]}…"
                checked += 1
    assert checked >= 20


def test_paid_and_subscription_products_exist_with_urls(db):
    paid = db.execute("SELECT title, url, cost FROM kb.items WHERE access = 'paid'").fetchall()
    assert paid and all(p["url"] and p["cost"] for p in paid)
    sub = one(db, "SELECT url, cost, extra FROM kb.items WHERE item_type = 'subscription'")
    assert sub["url"].endswith("/subscriptions/subscription/") and sub["cost"]
    assert len(sub["extra"]["included"]) >= 4


def test_every_item_has_platform_url(db):
    base = get_settings().env.platform_base_url
    bad = one(db, "SELECT count(*) AS n FROM kb.items WHERE url IS NULL OR url NOT LIKE %s", (base + "/%",))["n"]
    assert bad == 0


def test_every_chunk_has_embedding_and_tsv(db):
    assert one(db, "SELECT count(*) AS n FROM kb.chunks WHERE embedding IS NULL OR tsv IS NULL")["n"] == 0


@pytest.mark.parametrize("query, expected_slug", [
    ("как рассчитать авансовый платёж по УСН", "avansovye-platezhi-na-usn"),
    ("когда сдавать 6-НДФЛ", "kak-zapolnit-i-sdat-otchyot-6-ndfl"),
    ("блокировка счёта по 115-ФЗ", "115-fz-chto-eto-i-kak-izbezhat-blokirovki-scheta"),
    ("как открыть ООО", "kak-otkryt-ooo"),
])
def test_search_finds_expected_article(db, searcher, query, expected_slug):
    hits = searcher.search(query, final_k=5, kinds=["text"])
    slugs = [one(db, "SELECT slug FROM kb.items WHERE uid = %s", (h.item_uid,))["slug"] for h in hits]
    assert expected_slug in slugs, f"{query!r}: {slugs}"


def test_search_exact_code_finds_document(searcher):
    hits = searcher.search("форма Р21001", final_k=3)
    assert hits[0].item_type == "document" and "Р21001" in hits[0].title


def test_search_filters(searcher):
    hits = searcher.search("маркетплейсы", final_k=5, kinds=["card"], item_types=["course", "subscription"])
    assert hits and all(h.kind == "card" and h.item_type in ("course", "subscription") for h in hits)
    assert len({h.item_uid for h in searcher.search("налоги ИП", final_k=6)}) >= 3  # не один материал на всю выдачу


def test_core_answers_from_open_texts_only(db):
    answer = AssistantCore(db, get_settings()).handle("как рассчитать авансовый платёж по УСН")
    assert answer.kind == "degraded" and answer.sources and answer.excerpts
    assert all(s.url.startswith("https://kurs.alfabank.ru/") for s in answer.sources)
    assert len({s.item_uid for s in answer.sources}) == len(answer.sources)
    assert all(r["access"] == "open" for r in answer.trace["retrieval"])


def test_core_admits_when_nothing_found(db):
    answer = AssistantCore(db, get_settings()).handle("рецепт борща со свёклой и чесночными пампушками")
    assert answer.kind == "not_found" and not answer.excerpts


def test_indexer_is_idempotent(db):
    from shturman.etl.indexer import is_current
    from shturman.etl.source import Source

    meta = one(db, "SELECT fingerprint, embedding_model FROM kb.index_meta")
    assert Source(db, get_settings()).fingerprint() == meta["fingerprint"]
    assert is_current(db, meta["fingerprint"], meta["embedding_model"])
    assert not is_current(db, "другой-дамп", meta["embedding_model"])
