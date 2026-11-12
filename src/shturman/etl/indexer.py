"""Сборка поискового индекса: дамп → материалы → фрагменты → эмбеддинги → схема kb.

Запуск:  python -m shturman.etl.indexer [--force]

Идемпотентность: в kb.index_meta хранится отпечаток дампа, модель эмбеддингов и версия
алгоритма. Если ничего не изменилось, повторный запуск завершается за секунду.
Новый индекс строится в одной транзакции: либо заменяет старый целиком, либо не меняет ничего.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from collections import Counter

import psycopg

from ..core.db import connect, vector_literal
from ..core.settings import Settings, get_settings, setup_logging
from ..retrieval.embedder import get_embedder
from .chunker import chunk_segments
from .source import Item, Source
from .stats import compute_links, compute_stats

log = logging.getLogger("indexer")

PIPELINE_VERSION = "1"  # увеличить при изменении чанкинга или схемы — индекс пересоберётся


def _ddl(dim: int) -> str:
    return f"""
    DROP TABLE IF EXISTS kb.chunks, kb.item_links, kb.glossary, kb.items CASCADE;

    CREATE TABLE kb.items (
        uid             text PRIMARY KEY,
        item_type       text NOT NULL,
        source_id       uuid NOT NULL,
        title           text NOT NULL,
        slug            text,
        url             text,
        access          text NOT NULL,           -- open | subscription | paid | closed
        recommendable   boolean NOT NULL,
        description     text NOT NULL DEFAULT '',
        topics          text[] NOT NULL DEFAULT '{{}}',
        tags            text[] NOT NULL DEFAULT '{{}}',
        industries      text[] NOT NULL DEFAULT '{{}}',
        audience        text,                    -- novice | experienced | NULL
        course_uid      text,
        ord             integer,
        duration        text,
        cost            integer,
        published_at    timestamptz,
        updated_at      timestamptz,
        popularity      integer NOT NULL DEFAULT 0,
        rating_bayes    real,
        rating_count    integer NOT NULL DEFAULT 0,
        completion_rate real,
        extra           jsonb NOT NULL DEFAULT '{{}}'
    );
    CREATE INDEX ON kb.items (item_type);
    CREATE INDEX ON kb.items (access);
    CREATE INDEX ON kb.items USING gin (topics);

    CREATE TABLE kb.chunks (
        id         bigserial PRIMARY KEY,
        item_uid   text NOT NULL REFERENCES kb.items(uid) ON DELETE CASCADE,
        kind       text NOT NULL,                -- card (карточка материала) | text (фрагмент открытого текста)
        section    text NOT NULL DEFAULT '',
        text       text NOT NULL,
        tsv        tsvector,
        tsv_simple tsvector,
        embedding  vector({dim})
    );

    CREATE TABLE kb.glossary (
        term      text PRIMARY KEY,
        item_uid  text NOT NULL REFERENCES kb.items(uid) ON DELETE CASCADE,
        short_def text NOT NULL,
        url       text
    );

    CREATE TABLE kb.item_links (
        from_uid text NOT NULL,
        to_uid   text NOT NULL,
        kind     text NOT NULL,                  -- recommended | next | co_occurrence
        weight   real NOT NULL,
        PRIMARY KEY (from_uid, to_uid, kind)
    );
    CREATE INDEX ON kb.item_links (from_uid);
    """


_META_DDL = """
CREATE SCHEMA IF NOT EXISTS kb;
CREATE TABLE IF NOT EXISTS kb.index_meta (
    id              integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    fingerprint     text NOT NULL,
    embedding_model text NOT NULL,
    dim             integer NOT NULL,
    pipeline        text NOT NULL,
    built_at        timestamptz NOT NULL DEFAULT now(),
    stats           jsonb NOT NULL
);
"""


def embed_text(item: Item, section: str, text: str) -> str:
    """Текст для эмбеддинга: к фрагменту добавляется контекст «материал › раздел»."""
    head = item.title if not section or section == item.title else f"{item.title} › {section}"
    if item.item_type == "lesson" and item.extra.get("course_title"):
        head = f"{item.extra['course_title']} › {head}"
    return f"{head}\n{text}"


def build_chunks(items: list[Item], settings: Settings) -> list[dict]:
    cfg = settings.cfg("chunking", {}) or {}
    rows: list[dict] = []
    for item in items:
        rows.append({"item": item, "kind": "card", "section": "", "text": item.card_text})
        if item.access != "open" or not item.segments:
            continue  # закрытые материалы представлены только карточкой
        for ch in chunk_segments(
            item.segments,
            target_chars=cfg.get("target_chars", 1200), max_chars=cfg.get("max_chars", 1700),
            min_chars=cfg.get("min_chars", 200), overlap_chars=cfg.get("overlap_chars", 250),
        ):
            rows.append({"item": item, "kind": "text", "section": ch.section, "text": ch.text})
    return rows


def is_current(conn: psycopg.Connection, fingerprint: str, model: str) -> bool:
    row = conn.execute("SELECT * FROM kb.index_meta WHERE id = 1").fetchone()
    if not row:
        return False
    exists = conn.execute("SELECT to_regclass('kb.chunks') IS NOT NULL AS ok").fetchone()["ok"]
    return bool(
        exists and row["fingerprint"] == fingerprint and row["embedding_model"] == model
        and row["pipeline"] == PIPELINE_VERSION
    )


def run(force: bool = False) -> dict:
    settings = get_settings()
    model_name = settings.env.embedding_model
    started = time.monotonic()

    with connect() as conn:
        if not conn.execute("""SELECT to_regclass('public."Articles"') IS NOT NULL AS ok""").fetchone()["ok"]:
            log.error("В базе нет таблиц «Альфа-Курса». Сначала должен отработать сервис restore "
                      "(положите дамп в ./data — см. README).")
            sys.exit(2)
        conn.execute(_META_DDL)
        source = Source(conn, settings)
        fingerprint = source.fingerprint()
        if not force and is_current(conn, fingerprint, model_name):
            log.info("Индекс актуален — пересборка не нужна (используйте --force, чтобы пересобрать).")
            return conn.execute("SELECT stats FROM kb.index_meta").fetchone()["stats"]

        log.info("Читаю материалы из дампа…")
        items = source.load_all()
        stats = compute_stats(conn, items, settings.cfg("rating.bayes_prior_weight", 20))
        links = compute_links(conn, items)

    chunks = build_chunks(items, settings)
    log.info("Материалов: %d, фрагментов: %d. Считаю эмбеддинги (%s)…", len(items), len(chunks), model_name)

    embedder = get_embedder(model_name)
    t_embed = time.monotonic()
    texts = [embed_text(c["item"], c["section"], c["text"]) for c in chunks]
    vectors = []
    step = 256
    for start in range(0, len(texts), step):
        vectors.extend(embedder.embed_passages(texts[start:start + step]))
        done = min(start + step, len(texts))
        if done == len(texts) or (start // step) % 5 == 4:
            rate = done / max(time.monotonic() - t_embed, 1e-6)
            log.info("  эмбеддинги: %d / %d (%.0f в секунду)", done, len(texts), rate)
    embed_seconds = time.monotonic() - t_embed

    report = {
        "items": len(items),
        "chunks": len(chunks),
        "by_type": dict(Counter(i.item_type for i in items)),
        "by_access": dict(Counter(i.access for i in items)),
        "text_chunks_by_type": dict(Counter(c["item"].item_type for c in chunks if c["kind"] == "text")),
        "without_url": sum(1 for i in items if not i.url),
        "links": len(links),
        "embedding_dim": embedder.dim,
        "embed_seconds": round(embed_seconds, 1),
    }

    log.info("Записываю индекс…")
    with connect() as conn:
        conn.execute(_ddl(embedder.dim))
        with conn.cursor() as cur:
            with cur.copy(
                """COPY kb.items (uid, item_type, source_id, title, slug, url, access, recommendable, description,
                   topics, tags, industries, audience, course_uid, ord, duration, cost, published_at, updated_at,
                   popularity, rating_bayes, rating_count, completion_rate, extra) FROM STDIN"""
            ) as copy:
                for i in items:
                    st = stats.get(i.uid)
                    copy.write_row((
                        i.uid, i.item_type, i.source_id, i.title, i.slug, i.url, i.access, i.recommendable,
                        i.description, i.topics, i.tags, i.industries, i.audience, i.course_uid, i.order,
                        i.duration, i.cost, i.published_at, i.updated_at,
                        st.popularity if st else 0, st.rating_bayes if st else None,
                        st.rating_count if st else 0, st.completion_rate if st else None,
                        json.dumps(i.extra, ensure_ascii=False, default=str),
                    ))
            with cur.copy("COPY kb.chunks (item_uid, kind, section, text, embedding) FROM STDIN") as copy:
                for c, vec in zip(chunks, vectors):
                    copy.write_row((c["item"].uid, c["kind"], c["section"], c["text"], vector_literal(vec)))
            with cur.copy("COPY kb.item_links (from_uid, to_uid, kind, weight) FROM STDIN") as copy:
                for link in links:
                    copy.write_row(link)
            cur.execute(
                """INSERT INTO kb.glossary (term, item_uid, short_def, url)
                   SELECT DISTINCT ON (lower(title)) lower(title), uid, left(description, 400), url
                   FROM kb.items WHERE item_type = 'glossary' AND description <> ''
                   ORDER BY lower(title), uid"""
            )
            # Полнотекстовые векторы: заголовок материала весомее раздела, раздел — весомее текста.
            cur.execute(
                """UPDATE kb.chunks c SET
                     tsv = setweight(to_tsvector('russian', i.title), 'A')
                        || setweight(to_tsvector('russian', c.section), 'B')
                        || setweight(to_tsvector('russian', c.text), 'C'),
                     tsv_simple = to_tsvector('simple', i.title || ' ' || c.section || ' ' || c.text)
                   FROM kb.items i WHERE i.uid = c.item_uid"""
            )
            cur.execute("CREATE INDEX chunks_tsv_idx ON kb.chunks USING gin (tsv)")
            cur.execute("CREATE INDEX chunks_tsv_simple_idx ON kb.chunks USING gin (tsv_simple)")
            cur.execute("CREATE INDEX chunks_item_idx ON kb.chunks (item_uid)")
            cur.execute("CREATE INDEX chunks_embedding_idx ON kb.chunks USING hnsw (embedding vector_cosine_ops)")
            report["total_seconds"] = round(time.monotonic() - started, 1)
            cur.execute(
                """INSERT INTO kb.index_meta (id, fingerprint, embedding_model, dim, pipeline, built_at, stats)
                   VALUES (1, %s, %s, %s, %s, now(), %s)
                   ON CONFLICT (id) DO UPDATE SET fingerprint = EXCLUDED.fingerprint,
                     embedding_model = EXCLUDED.embedding_model, dim = EXCLUDED.dim,
                     pipeline = EXCLUDED.pipeline, built_at = now(), stats = EXCLUDED.stats""",
                (fingerprint, model_name, embedder.dim, PIPELINE_VERSION, json.dumps(report, ensure_ascii=False)),
            )
    with connect(autocommit=True) as conn:
        conn.execute("ANALYZE kb.items")
        conn.execute("ANALYZE kb.chunks")

    log.info("Готово за %.0f с. Отчёт:\n%s", report["total_seconds"], json.dumps(report, ensure_ascii=False, indent=2))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Сборка поискового индекса из дампа «Альфа-Курса»")
    parser.add_argument("--force", action="store_true", help="пересобрать, даже если индекс актуален")
    args = parser.parse_args()
    setup_logging()
    run(force=args.force)


if __name__ == "__main__":
    main()
