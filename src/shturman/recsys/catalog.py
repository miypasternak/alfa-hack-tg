"""Каталог материалов в памяти: атрибуты, связи, исторические показатели курсов.

Каталог небольшой (≈1,7 тыс. материалов, ≈4 тыс. связей), поэтому загружается целиком при старте
и не требует запросов к базе на каждый ответ.
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict
from dataclasses import dataclass, field

import psycopg

log = logging.getLogger(__name__)


@dataclass
class ItemMeta:
    uid: str
    item_type: str
    source_id: str
    title: str
    url: str | None
    access: str
    recommendable: bool
    description: str
    topics: list[str]
    tags: list[str]
    industries: list[str]
    audience: str | None
    course_uid: str | None
    cost: int | None
    popularity: int
    rating_bayes: float | None
    completion_rate: float | None
    extra: dict
    transition_rate: float | None = None   # доля начавших курс, кто потом взял ещё один
    card: str = ""

    @property
    def is_paid_product(self) -> bool:
        return self.access in ("paid", "subscription")


@dataclass
class Link:
    to_uid: str
    kind: str      # recommended | next | co_occurrence
    weight: float


@dataclass
class Catalog:
    items: dict[str, ItemMeta] = field(default_factory=dict)
    links: dict[str, list[Link]] = field(default_factory=lambda: defaultdict(list))
    by_source: dict[str, str] = field(default_factory=dict)
    max_popularity: int = 1
    subscription_uid: str | None = None

    @classmethod
    def load(cls, conn: psycopg.Connection) -> "Catalog":
        cat = cls()
        rows = conn.execute(
            """SELECT i.uid, i.item_type, i.source_id::text AS source_id, i.title, i.url, i.access, i.recommendable,
                      i.description, i.topics, i.tags, i.industries, i.audience, i.course_uid, i.cost, i.popularity,
                      i.rating_bayes, i.completion_rate, i.extra,
                      (SELECT c.text FROM kb.chunks c WHERE c.item_uid = i.uid AND c.kind = 'card' LIMIT 1) AS card
               FROM kb.items i"""
        ).fetchall()
        for r in rows:
            meta = ItemMeta(
                uid=r["uid"], item_type=r["item_type"], source_id=r["source_id"], title=r["title"], url=r["url"],
                access=r["access"], recommendable=r["recommendable"], description=r["description"] or "",
                topics=list(r["topics"] or []), tags=list(r["tags"] or []), industries=list(r["industries"] or []),
                audience=r["audience"], course_uid=r["course_uid"], cost=r["cost"], popularity=r["popularity"] or 0,
                rating_bayes=r["rating_bayes"], completion_rate=r["completion_rate"], extra=r["extra"] or {},
                card=r["card"] or "",
            )
            cat.items[meta.uid] = meta
            cat.by_source[meta.source_id] = meta.uid
            if meta.item_type == "subscription":
                cat.subscription_uid = meta.uid
        for r in conn.execute("SELECT from_uid, to_uid, kind, weight FROM kb.item_links").fetchall():
            cat.links[r["from_uid"]].append(Link(r["to_uid"], r["kind"], float(r["weight"])))
        cat.max_popularity = max((i.popularity for i in cat.items.values()), default=1) or 1
        cat._load_transitions(conn)
        log.info("каталог: %d материалов, %d связей", len(cat.items), sum(len(v) for v in cat.links.values()))
        return cat

    def _load_transitions(self, conn: psycopg.Connection) -> None:
        """Результативность курса: доля пользователей, взявших после него ещё один курс."""
        try:
            rows = conn.execute(
                """WITH uc AS (
                       SELECT "UserId" AS u, "CourseId"::text AS c,
                              min(coalesce("StudyingStartDate", "Created")) AS t
                       FROM "CourseUserBindings" WHERE NOT "IsDeleted" GROUP BY 1, 2)
                   SELECT a.c, count(*) AS n,
                          count(*) FILTER (WHERE EXISTS (SELECT 1 FROM uc b WHERE b.u = a.u AND b.t > a.t)) AS nxt
                   FROM uc a GROUP BY a.c"""
            ).fetchall()
        except psycopg.Error as exc:  # дамп без таблиц активности — показатель просто не используется
            log.warning("нет данных об активности: %s", exc)
            return
        for r in rows:
            uid = self.by_source.get(r["c"])
            if uid and r["n"] >= 10:
                self.items[uid].transition_rate = r["nxt"] / r["n"]

    def get(self, uid: str) -> ItemMeta | None:
        return self.items.get(uid)

    def popularity_score(self, item: ItemMeta) -> float:
        return math.log1p(item.popularity) / math.log1p(self.max_popularity)

    def course_of(self, item: ItemMeta) -> ItemMeta | None:
        return self.items.get(item.course_uid) if item.course_uid else None

    def subscription(self) -> ItemMeta | None:
        return self.items.get(self.subscription_uid) if self.subscription_uid else None

    def included_in_subscription(self) -> list[ItemMeta]:
        sub = self.subscription()
        if not sub:
            return []
        return [self.items[u] for u in sub.extra.get("included", []) if u in self.items]

    def subscription_price(self) -> int | None:
        sub = self.subscription()
        return sub.cost if sub else None
