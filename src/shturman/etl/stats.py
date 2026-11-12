"""Производные данные из пользовательской активности: популярность, рейтинг, завершаемость, связи.

Что есть в дампе (и чего нет):
  • CourseUserBindings — зачисления на курсы. Почти все — на открытые курсы; покупок практически нет
    (IsPaid = true у 22 записей), поэтому «историческую конверсию в покупку» из этих данных честно
    не посчитать. Используем то, что есть: популярность, долю завершивших, переходы между курсами.
  • CourseUserLessonBindings — пройденные уроки.
  • UserRatings — оценки уроков (и калькуляторов), шкала 1–5.
  • RecommendedItems — редакционные связи «источник → рекомендуемый материал».
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass

import psycopg

from .source import Item

log = logging.getLogger(__name__)


@dataclass
class ItemStats:
    popularity: int = 0
    rating_bayes: float | None = None
    rating_count: int = 0
    completion_rate: float | None = None


def _q(conn: psycopg.Connection, sql: str, params: tuple | None = None) -> list[dict]:
    return conn.execute(sql, params).fetchall()


def compute_stats(conn: psycopg.Connection, items: list[Item], prior_weight: float = 20) -> dict[str, ItemStats]:
    by_source = {i.source_id: i for i in items}
    stats: dict[str, ItemStats] = defaultdict(ItemStats)

    # Курсы: сколько людей начали и какая доля завершила.
    for r in _q(conn, '''SELECT "CourseId"::text AS id, count(DISTINCT "UserId") AS users,
                                count(*) FILTER (WHERE "IsCompleted") AS done
                         FROM "CourseUserBindings" WHERE NOT "IsDeleted" GROUP BY 1'''):
        item = by_source.get(r["id"])
        if item:
            st = stats[item.uid]
            st.popularity = r["users"]
            st.completion_rate = round(r["done"] / r["users"], 4) if r["users"] else None

    # Уроки: сколько раз пройдены.
    for r in _q(conn, 'SELECT "LessonId"::text AS id, count(*) AS n FROM "CourseUserLessonBindings" GROUP BY 1'):
        item = by_source.get(r["id"])
        if item:
            stats[item.uid].popularity = r["n"]

    # Оценки. Байесовское среднее: материал с одной «пятёркой» не обгоняет материал с сотней оценок 4,7.
    rows = _q(conn, '''SELECT "EntityId"::text AS id, count(*) AS n, avg("Value")::float AS mean
                       FROM "UserRatings" WHERE NOT "IsDeleted" GROUP BY 1''')
    total_n = sum(r["n"] for r in rows)
    global_mean = (sum(r["mean"] * r["n"] for r in rows) / total_n) if total_n else 0.0
    page_to_calc = {i.extra.get("page_id"): i for i in items if i.item_type == "calculator" and i.extra.get("page_id")}
    for r in rows:
        item = by_source.get(r["id"]) or page_to_calc.get(r["id"])
        bayes = (prior_weight * global_mean + r["mean"] * r["n"]) / (prior_weight + r["n"])
        if item:
            st = stats[item.uid]
            st.rating_bayes, st.rating_count = round(bayes, 3), r["n"]
    # Рейтинг курса — по оценкам всех его уроков (включая уроки, не попавшие в индекс).
    for r in _q(conn, '''SELECT b."CourseId"::text AS cid, count(*) AS n, avg(ur."Value")::float AS mean
                         FROM "UserRatings" ur JOIN "CourseLessonBindings" b ON b."LessonId" = ur."EntityId"
                         WHERE NOT ur."IsDeleted" GROUP BY 1'''):
        item = by_source.get(r["cid"])
        if item and r["n"]:
            st = stats[item.uid]
            st.rating_bayes = round((prior_weight * global_mean + r["mean"] * r["n"]) / (prior_weight + r["n"]), 3)
            st.rating_count = r["n"]
    return stats


def compute_links(conn: psycopg.Connection, items: list[Item]) -> list[tuple[str, str, str, float]]:
    """Связи между материалами: (from_uid, to_uid, kind, weight)."""
    by_source = {i.source_id: i for i in items}
    # Лендинги курсов имеют свои id; сопоставляем с курсами по адресу страницы.
    course_by_slug = {i.slug: i for i in items if i.item_type == "course" and i.slug}
    for r in _q(conn, 'SELECT "Id"::text AS id, "Url"::text AS slug FROM "Landings" WHERE NOT "IsDeleted"'):
        if r["slug"] in course_by_slug:
            by_source.setdefault(r["id"], course_by_slug[r["slug"]])

    links: dict[tuple[str, str, str], float] = {}

    # 1. Редакционные рекомендации платформы: Id — источник, ItemId — что рекомендовано.
    for r in _q(conn, 'SELECT "Id"::text AS src, "ItemId"::text AS dst, "Order" AS ord FROM "RecommendedItems"'):
        a, b = by_source.get(r["src"]), by_source.get(r["dst"])
        if a and b and a.uid != b.uid:
            weight = round(1.0 / (1 + (r["ord"] or 0)), 3)
            key = (a.uid, b.uid, "recommended")
            links[key] = max(links.get(key, 0), weight)

    # 2. Следующий урок внутри курса.
    by_course: dict[str, list[Item]] = defaultdict(list)
    for i in items:
        if i.item_type == "lesson" and i.course_uid:
            by_course[i.course_uid].append(i)
    for lessons in by_course.values():
        lessons.sort(key=lambda x: (x.order is None, x.order or 0))
        for prev, nxt in zip(lessons, lessons[1:]):
            links[(prev.uid, nxt.uid, "next")] = 1.0

    # 3. Совместное прохождение курсов: кто начал курс A, тот чаще среднего начинает курс B (lift).
    rows = _q(conn, '''
        WITH uc AS (SELECT DISTINCT "UserId" AS u, "CourseId" AS c FROM "CourseUserBindings" WHERE NOT "IsDeleted"),
             n AS (SELECT c, count(*) AS n FROM uc GROUP BY c),
             total AS (SELECT count(DISTINCT u) AS t FROM uc)
        SELECT a.c::text AS a, b.c::text AS b, count(*) AS both, na.n AS na, nb.n AS nb, total.t
        FROM uc a JOIN uc b ON a.u = b.u AND a.c <> b.c
        JOIN n na ON na.c = a.c JOIN n nb ON nb.c = b.c, total
        GROUP BY a.c, b.c, na.n, nb.n, total.t HAVING count(*) >= 5''')
    per_source: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for r in rows:
        a, b = by_source.get(r["a"]), by_source.get(r["b"])
        if not (a and b):
            continue
        lift = (r["both"] / r["na"]) / (r["nb"] / r["t"])
        if lift > 1.0:
            per_source[a.uid].append((lift, b.uid))
    for src, lst in per_source.items():
        for lift, dst in sorted(lst, reverse=True)[:5]:
            links[(src, dst, "co_occurrence")] = round(min(lift, 20.0), 3)

    log.info("связи: %d", len(links))
    return [(a, b, k, w) for (a, b, k), w in links.items()]
