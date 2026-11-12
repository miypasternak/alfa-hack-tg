"""Гибридный поиск по базе знаний.

Три списка кандидатов сливаются через Reciprocal Rank Fusion:
  1. полнотекстовый (PostgreSQL FTS, русская морфология) — точные слова;
  2. точные коды («6-НДФЛ», «115-ФЗ», «КНД 1150063») — без морфологии;
  3. векторный (pgvector) — смысл, синонимы, разговорные формулировки.
Затем — реранкер и ограничение «не больше N фрагментов одного материала».
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import psycopg

from ..core.db import vector_literal
from ..core.settings import Settings
from .embedder import Embedder
from .reranker import Reranker

# Токен-«код»: содержит цифру — «6-НДФЛ», «115-ФЗ», «1150063», «Р21001». Такие обозначения морфология
# только портит, поэтому ищем их отдельно и точно. Аббревиатуры без цифр (УСН, НДС) слишком часты,
# чтобы быть отдельным сигналом, — с ними справляется обычный полнотекстовый поиск.
_CODE = re.compile(r"(?<![\w-])[\w-]*\d[\w-]*(?![\w-])")


@dataclass
class Hit:
    chunk_id: int
    item_uid: str
    kind: str
    section: str
    text: str
    item_type: str
    title: str
    url: str | None
    access: str
    recommendable: bool
    topics: list[str]
    updated_at: object | None
    scores: dict[str, float] = field(default_factory=dict)

    @property
    def score(self) -> float:
        return self.scores.get("rerank", self.scores.get("rrf", 0.0))


def extract_codes(query: str) -> list[str]:
    codes = []
    for token in _CODE.findall(query):
        token = token.strip("-").lower()
        # одиночные числа («2026», «6») кодами не считаем: это годы, проценты и суммы
        if len(token) >= 3 and not (token.isdigit() and len(token) < 5) and token not in codes:
            codes.append(token)
    return codes


def rrf_merge(ranked_lists: list[tuple[list[int], float]], k: int = 60) -> dict[int, float]:
    """ranked_lists: [(список id в порядке убывания релевантности, вес списка), …] → {id: оценка}."""
    scores: dict[int, float] = {}
    for ids, weight in ranked_lists:
        for rank, chunk_id in enumerate(ids, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + weight / (k + rank)
    return scores


class Searcher:
    def __init__(self, conn: psycopg.Connection, settings: Settings, embedder: Embedder, reranker: Reranker):
        self.conn = conn
        self.s = settings
        self.embedder = embedder
        self.reranker = reranker
        # Точнее приближённый векторный поиск (по умолчанию 40): корпус небольшой, цена — миллисекунды.
        self.conn.execute("SET hnsw.ef_search = 120")

    # ── отдельные списки кандидатов ───────────────────────────────────────
    def _filters(self, item_types: list[str] | None, kinds: list[str] | None, access: list[str] | None):
        sql, params = "", []
        if item_types:
            sql += " AND i.item_type = ANY(%s)"
            params.append(item_types)
        if kinds:
            sql += " AND c.kind = ANY(%s)"
            params.append(kinds)
        if access:
            sql += " AND i.access = ANY(%s)"
            params.append(access)
        return sql, params

    def fts(self, query: str, limit: int, flt=("", [])) -> list[tuple[int, float]]:
        # OR-запрос из лексем вопроса: «AND» слишком строг для разговорных формулировок.
        rows = self.conn.execute(
            f"""WITH q AS (
                    SELECT (SELECT string_agg(quote_literal(l), ' | ')
                            FROM unnest(tsvector_to_array(to_tsvector('russian', %s))) AS l)::tsquery AS tsq)
                SELECT c.id, ts_rank_cd(c.tsv, q.tsq, 32) AS rank
                FROM kb.chunks c JOIN kb.items i ON i.uid = c.item_uid, q
                WHERE q.tsq IS NOT NULL AND c.tsv @@ q.tsq {flt[0]}
                ORDER BY rank DESC LIMIT %s""",
            (query, *flt[1], limit),
        ).fetchall()
        return [(r["id"], float(r["rank"])) for r in rows]

    def codes(self, query: str, limit: int, flt=("", [])) -> list[tuple[int, float]]:
        codes = extract_codes(query)
        if not codes:
            return []
        rows = self.conn.execute(
            f"""WITH q AS (SELECT (SELECT string_agg('(' || phraseto_tsquery('simple', code)::text || ')', ' | ')
                                   FROM unnest(%s::text[]) AS code
                                   WHERE phraseto_tsquery('simple', code)::text <> '')::tsquery AS tsq)
                SELECT c.id, ts_rank(c.tsv_simple, q.tsq) AS rank
                FROM kb.chunks c JOIN kb.items i ON i.uid = c.item_uid, q
                WHERE q.tsq IS NOT NULL AND c.tsv_simple @@ q.tsq {flt[0]}
                ORDER BY rank DESC LIMIT %s""",
            (codes, *flt[1], limit),
        ).fetchall()
        return [(r["id"], float(r["rank"])) for r in rows]

    def vector(self, query: str, limit: int, flt=("", [])) -> list[tuple[int, float]]:
        vec = vector_literal(self.embedder.embed_query(query))
        rows = self.conn.execute(
            f"""SELECT c.id, 1 - (c.embedding <=> %s::vector) AS sim
                FROM kb.chunks c JOIN kb.items i ON i.uid = c.item_uid
                WHERE TRUE {flt[0]}
                ORDER BY c.embedding <=> %s::vector LIMIT %s""",
            (vec, *flt[1], vec, limit),
        ).fetchall()
        return [(r["id"], float(r["sim"])) for r in rows]

    # ── основной вход ─────────────────────────────────────────────────────
    def search(
        self,
        query: str,
        final_k: int | None = None,
        item_types: list[str] | None = None,
        kinds: list[str] | None = None,
        access: list[str] | None = None,
        rerank: bool = True,
    ) -> list[Hit]:
        cfg = self.s.cfg("search", {}) or {}
        final_k = final_k or cfg.get("final_k", 6)
        flt = self._filters(item_types, kinds, access)

        fts = self.fts(query, cfg.get("fts_k", 40), flt)
        codes = self.codes(query, cfg.get("fts_k", 40), flt)
        vec = self.vector(query, cfg.get("vector_k", 40), flt)

        fused = rrf_merge(
            [([i for i, _ in fts], 1.0), ([i for i, _ in codes], cfg.get("code_boost", 1.0)),
             ([i for i, _ in vec], 1.0)],
            k=cfg.get("rrf_k", 60),
        )
        if not fused:
            return []
        ordered = sorted(fused, key=fused.get, reverse=True)
        pool = ordered[: max(cfg.get("rerank_k", 12), final_k) * 2]

        rows = self.conn.execute(
            """SELECT c.id, c.item_uid, c.kind, c.section, c.text, i.item_type, i.title, i.url, i.access,
                      i.recommendable, i.topics, i.updated_at
               FROM kb.chunks c JOIN kb.items i ON i.uid = c.item_uid WHERE c.id = ANY(%s)""",
            (pool,),
        ).fetchall()
        by_id = {r["id"]: r for r in rows}
        raw = {"fts": dict(fts), "codes": dict(codes), "vector": dict(vec)}

        hits: list[Hit] = []
        for chunk_id in pool:
            r = by_id.get(chunk_id)
            if not r:
                continue
            scores = {"rrf": round(fused[chunk_id], 5)}
            for name, values in raw.items():
                if chunk_id in values:
                    scores[name] = round(values[chunk_id], 4)
            hits.append(Hit(
                chunk_id=r["id"], item_uid=r["item_uid"], kind=r["kind"], section=r["section"], text=r["text"],
                item_type=r["item_type"], title=r["title"], url=r["url"], access=r["access"],
                recommendable=r["recommendable"], topics=r["topics"], updated_at=r["updated_at"], scores=scores,
            ))

        # Сначала разнообразие по материалам, затем реранкер по оставшимся.
        hits = self._limit_per_item(hits, cfg.get("per_item_limit", 2))[: cfg.get("rerank_k", 12)]
        if rerank:
            scored = self.reranker.score(query, [f"{h.title}. {h.section}\n{h.text}"[:2000] for h in hits])
            if scored is not None:
                for h, value in zip(hits, scored):
                    h.scores["rerank"] = round(value, 4)
                hits.sort(key=lambda h: h.scores["rerank"], reverse=True)
        return hits[:final_k]

    @staticmethod
    def _limit_per_item(hits: list[Hit], limit: int) -> list[Hit]:
        seen: dict[str, int] = {}
        out = []
        for h in hits:
            if seen.get(h.item_uid, 0) < limit:
                out.append(h)
                seen[h.item_uid] = seen.get(h.item_uid, 0) + 1
        return out
