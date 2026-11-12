"""Чтение материалов из восстановленного дампа (схема public).

Единственное место в проекте, которое знает структуру исходной базы.
Наружу отдаёт список Item — материалов с определённым уровнем доступа.

Главное правило: текст (segments) заполняется ТОЛЬКО у материалов с access == "open".
Для платных, подписочных и закрытых материалов наружу уходит лишь карточка,
собранная из открытых полей описания. Так платный контент не попадает ни в индекс,
ни в LLM — утечка исключена на уровне данных, а не промпта.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

from ..core.settings import Settings
from .textnorm import Segment, block_to_segments, clean_text, plain

log = logging.getLogger(__name__)

PUBLISHED = "Опубликовано"
# Строгость доступа: чем правее, тем строже. Неизвестное значение = closed («по умолчанию закрыто»).
ACCESS_ORDER = ["open", "subscription", "paid", "closed"]


@dataclass
class Item:
    item_type: str
    source_id: str
    title: str
    slug: str | None = None
    url: str | None = None
    access: str = "closed"
    description: str = ""
    card_text: str = ""
    segments: list[Segment] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    industries: list[str] = field(default_factory=list)
    audience: str | None = None
    course_uid: str | None = None
    order: int | None = None
    duration: str | None = None
    cost: int | None = None
    published_at: datetime | None = None
    updated_at: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def uid(self) -> str:
        return f"{self.item_type}:{self.source_id}"

    @property
    def recommendable(self) -> bool:
        # Закрытые материалы доступны не всем, без ссылки рекомендовать нечего.
        return self.access != "closed" and bool(self.url)


def strictest(*levels: str) -> str:
    return max(levels, key=ACCESS_ORDER.index)


class Source:
    def __init__(self, conn: psycopg.Connection, settings: Settings):
        self.conn = conn
        self.s = settings
        acc = settings.cfg("access", {})
        self._type_access = {
            acc.get("open_type", "Открытый"): "open",
            acc.get("subscription_type", "По подписке"): "subscription",
            acc.get("paid_type", "Платный"): "paid",
            acc.get("closed_type", "Закрытый"): "closed",
        }
        self._audience_map: dict[str, str] = settings.cfg("industries.audience", {}) or {}
        self._industry_ignore = set(settings.cfg("industries.ignore", []) or [])
        self._topics_ignore = set(settings.cfg("topics_ignore", []) or [])
        self._taxonomy: dict[str, dict[str, list[str]]] | None = None
        self._cs_access: dict[str, str] | None = None

    # ── вспомогательное ────────────────────────────────────────────────────
    def q(self, sql: str, params: tuple | None = None) -> list[dict]:
        return self.conn.execute(sql, params).fetchall()

    def access_by_type_title(self, title: str | None) -> str:
        """Название типа доступа → уровень. Пустое или незнакомое → closed."""
        return self._type_access.get((title or "").strip(), "closed")

    def _load_taxonomy(self) -> None:
        """Темы, теги, отрасли и тип доступа из ContentSettings (общая таблица для всех сущностей)."""
        tax: dict[str, dict[str, list[str]]] = defaultdict(lambda: {"topics": [], "tags": [], "industries": []})
        for kind, table, ref, fk in (
            ("topics", "ContentSettingsTopics", "Topics", "TopicId"),
            ("tags", "ContentSettingsTags", "Tags", "TagId"),
            ("industries", "ContentSettingsIndustries", "Industries", "IndustryId"),
        ):
            rows = self.q(
                f'''SELECT cs."EntityId"::text AS eid, btrim(r."Title"::text) AS title
                    FROM "ContentSettings" cs
                    JOIN "{table}" b ON b."ContentSettingsId" = cs."Id"
                    JOIN "{ref}" r ON r."Id" = b."{fk}"
                    WHERE NOT cs."IsDeleted" AND NOT r."IsDeleted"
                    ORDER BY cs."EntityId", b."Order"'''
            )
            for row in rows:
                if row["title"] and row["title"] not in tax[row["eid"]][kind]:
                    tax[row["eid"]][kind].append(row["title"])
        self._taxonomy = tax
        self._cs_access = {
            r["eid"]: self.access_by_type_title(r["type_title"])
            for r in self.q(
                '''SELECT cs."EntityId"::text AS eid, ct."Title"::text AS type_title
                   FROM "ContentSettings" cs LEFT JOIN "CourseTypes" ct ON ct."Id" = cs."TypeId"
                   WHERE NOT cs."IsDeleted"'''
            )
        }

    def _apply_taxonomy(self, item: Item, entity_id: str | None = None) -> None:
        if self._taxonomy is None:
            self._load_taxonomy()
        assert self._taxonomy is not None
        tax = self._taxonomy.get(entity_id or item.source_id)
        if not tax:
            return
        item.topics = [t for t in tax["topics"] if t not in self._topics_ignore]
        item.tags = list(tax["tags"])
        for title in tax["industries"]:
            if title in self._audience_map:
                item.audience = self._audience_map[title]
            elif title not in self._industry_ignore:
                item.industries.append(title)

    def cs_access(self, entity_id: str) -> str | None:
        if self._cs_access is None:
            self._load_taxonomy()
        assert self._cs_access is not None
        return self._cs_access.get(entity_id)

    def _blocks(self, table: str, fk: str) -> dict[str, list[Segment]]:
        """Все блоки таблицы *EmbedItems, сгруппированные по родителю, в исходном порядке."""
        out: dict[str, list[Segment]] = defaultdict(list)
        with self.conn.cursor(name=f"blocks_{table.lower()}") as cur:
            cur.itersize = 2000
            cur.execute(
                f'''SELECT "{fk}"::text AS pid, "Type" AS t, "HtmlContent"::text AS html, "Params"::text AS params
                    FROM "{table}" ORDER BY "{fk}", "Order", "Id"'''
            )
            for row in cur:
                out[row["pid"]].extend(block_to_segments(row["t"], row["html"], row["params"]))
        return out

    def _finish(self, item: Item) -> Item:
        item.url = self.s.url_for(item.item_type, item.slug)
        if item.access != "open":
            item.segments = []  # страховка: закрытый текст не покидает модуль
        return item

    # ── материалы ──────────────────────────────────────────────────────────
    def articles(self) -> list[Item]:
        blocks = self._blocks("ArticleEmbedItems", "ArticleId")
        rows = self.q(
            f'''SELECT a."Id"::text AS id, a."Title"::text AS title, a."Url"::text AS slug,
                       a."Description"::text AS descr, a."CardDescription"::text AS card_descr,
                       a."Duration"::text AS duration, a."IsPublic", a."IsClosed",
                       a."Published", a."Modified", subj."Title"::text AS subject
                FROM "Articles" a
                JOIN "Statuses" s ON s."Id" = a."StatusId"
                LEFT JOIN "ArticleSubjects" subj ON subj."Id" = a."SubjectId"
                WHERE s."Title" = %s AND NOT a."IsDeleted"''',
            (PUBLISHED,),
        )
        items = []
        for r in rows:
            access = self.cs_access(r["id"]) or "closed"
            if r["IsClosed"] or not r["IsPublic"]:
                access = "closed"
            descr = plain(r["descr"]) or plain(r["card_descr"])
            item = Item(
                "article", r["id"], clean_text(r["title"]), r["slug"], access=access, description=descr,
                duration=r["duration"], published_at=r["Published"], updated_at=r["Modified"],
            )
            self._apply_taxonomy(item)
            if r["subject"] and r["subject"] not in item.topics:
                item.topics.insert(0, r["subject"].strip())
            item.segments = blocks.get(r["id"], [])
            item.card_text = _card("Статья", item.title, descr, topics=item.topics)
            items.append(self._finish(item))
        return items

    def glossary(self) -> list[Item]:
        blocks = self._blocks("GlossaryEmbedItems", "GlossaryId")
        rows = self.q(
            '''SELECT g."Id"::text AS id, g."Title"::text AS title, g."Url"::text AS slug,
                      g."Description"::text AS descr, g."Published", g."Modified"
               FROM "Glossary" g JOIN "Statuses" s ON s."Id" = g."StatusId"
               WHERE s."Title" = %s AND NOT g."IsDeleted"''',
            (PUBLISHED,),
        )
        items = []
        for r in rows:
            descr = plain(r["descr"])
            item = Item(
                "glossary", r["id"], clean_text(r["title"]), r["slug"], access="open", description=descr,
                published_at=r["Published"], updated_at=r["Modified"],
            )
            item.segments = blocks.get(r["id"], [])
            if not descr and item.segments:
                first = next((s.text for s in item.segments if s.kind == "text"), "")
                item.description = descr = first[:400]
            item.card_text = _card("Термин", item.title, descr)
            items.append(self._finish(item))
        return items

    def documents(self) -> list[Item]:
        blocks = self._blocks("DocumentEmbedItems", "DocumentId")
        rows = self.q(
            '''SELECT d."Id"::text AS id, d."Title"::text AS title, d."Url"::text AS slug,
                      d."Description"::text AS descr, d."Extension", d."Published", d."Modified",
                      t."Title"::text AS doc_type
               FROM "Documents" d JOIN "Statuses" s ON s."Id" = d."StatusId"
               LEFT JOIN "DocumentTypes" t ON t."Id" = d."TypeId"
               WHERE s."Title" = %s AND NOT d."IsDeleted"''',
            (PUBLISHED,),
        )
        items = []
        for r in rows:
            descr = plain(r["descr"])
            item = Item(
                "document", r["id"], clean_text(r["title"]), r["slug"],
                access=self.cs_access(r["id"]) or "closed", description=descr,
                published_at=r["Published"], updated_at=r["Modified"],
                extra={"doc_type": r["doc_type"], "extension": (r["Extension"] or "").lower()},
            )
            self._apply_taxonomy(item)
            if r["doc_type"] and r["doc_type"] not in item.topics:
                item.topics.append(r["doc_type"].strip())
            item.segments = blocks.get(r["id"], [])
            ext = f" Формат файла: {item.extra['extension']}." if item.extra["extension"] else ""
            item.card_text = _card("Шаблон документа", item.title, descr + ext, topics=item.topics)
            items.append(self._finish(item))
        return items

    def calculators(self) -> list[Item]:
        page_blocks = self._blocks("CalculatorPageEmbedItems", "CalculatorPageId")
        pages = {
            r["slug"]: r["id"]
            for r in self.q(
                '''SELECT p."Id"::text AS id, p."Url"::text AS slug FROM "CalculatorPages" p
                   JOIN "Statuses" s ON s."Id" = p."StatusId" WHERE s."Title" = %s AND NOT p."IsDeleted"''',
                (PUBLISHED,),
            )
        }
        items = []
        for r in self.q(
            '''SELECT "Id"::text AS id, "Title"::text AS title, "Url"::text AS slug,
                      "Description" AS descr, "Modified" FROM "Calculators" WHERE NOT "IsDeleted"'''
        ):
            descr = plain(r["descr"])
            item = Item("calculator", r["id"], clean_text(r["title"]), r["slug"], access="open",
                        description=descr, updated_at=r["Modified"])
            page_id = pages.get(r["slug"])
            if page_id:
                item.segments = page_blocks.get(page_id, [])
                item.extra["page_id"] = page_id
            item.card_text = _card("Онлайн-калькулятор", item.title, descr)
            items.append(self._finish(item))
        return items

    def courses_and_lessons(self) -> list[Item]:
        info: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for r in self.q(
            '''SELECT ib."CourseId"::text AS cid, it."Title"::text AS kind,
                      ib."Title"::text AS title, ib."Description"::text AS descr
               FROM "CourseInfoBindings" ib JOIN "CourseInfoTypes" it ON it."Id" = ib."CourseInfoTypeId"
               ORDER BY ib."CourseId", ib."Order"'''
        ):
            text = " — ".join(x for x in (clean_text(r["title"] or ""), plain(r["descr"])) if x)
            if text:
                info[r["cid"]][r["kind"]].append(text)

        sub_courses = {r["cid"] for r in self.q('SELECT "CourseId"::text AS cid FROM "CourseSubscriptions"')}
        tariffs = {
            r["cid"]: r["cost"]
            for r in self.q(
                'SELECT "CourseId"::text AS cid, min("Cost") AS cost FROM "CourseTariffBindings" GROUP BY 1'
            )
        }

        courses: dict[str, Item] = {}
        for r in self.q(
            '''SELECT c."Id"::text AS id, c."Title"::text AS title, c."Url"::text AS slug,
                      c."Description"::text AS descr, c."DescriptionAdditional"::text AS descr2,
                      c."Target"::text AS target, c."Duration", c."LessonQuantity", c."Cost", c."Rating",
                      c."IsClosed", c."IsPartner", c."IsCertified", c."Published", c."Modified",
                      ct."Title"::text AS type_title
               FROM "Courses" c JOIN "Statuses" s ON s."Id" = c."StatusId"
               LEFT JOIN "CourseTypes" ct ON ct."Id" = c."TypeId"
               WHERE s."Title" = %s AND NOT c."IsDeleted"''',
            (PUBLISHED,),
        ):
            access = self.access_by_type_title(r["type_title"])
            cs = self.cs_access(r["id"])
            if cs:
                access = strictest(access, cs)
            cost = r["Cost"] or tariffs.get(r["id"])
            if cost:
                access = strictest(access, "paid")
            if r["id"] in sub_courses:
                access = strictest(access, "subscription")
            if r["IsClosed"]:
                access = "closed"
            descr = " ".join(x for x in (plain(r["descr"]), plain(r["descr2"])) if x)
            item = Item(
                "course", r["id"], clean_text(r["title"]), r["slug"], access=access, description=descr,
                duration=r["Duration"], cost=cost, published_at=r["Published"], updated_at=r["Modified"],
                extra={
                    "lessons_count": r["LessonQuantity"], "platform_rating": r["Rating"],
                    "is_partner": r["IsPartner"], "is_certified": r["IsCertified"],
                    "for_whom": info[r["id"]].get("Кому подойдет", []),
                    "outcomes": info[r["id"]].get("Что вы получите от обучения", []),
                    "target": plain(r["target"]),
                },
            )
            self._apply_taxonomy(item)
            courses[r["id"]] = item

        # Уроки: связи с курсами. Группы (разделы курса) — не материалы, а заголовки программы.
        bindings = self.q(
            '''SELECT b."CourseId"::text AS cid, b."LessonId"::text AS lid, b."Order" AS ord,
                      b."ParentGroupId"::text AS parent, b."IsTrial", b."IsClosed" AS b_closed,
                      l."Title"::text AS title, l."Description"::text AS descr, l."IsGroup",
                      l."Duration", l."Modified", lt."Title"::text AS ltype
               FROM "CourseLessonBindings" b
               JOIN "Lessons" l ON l."Id" = b."LessonId"
               LEFT JOIN "LessonTypes" lt ON lt."Id" = l."TypeId"
               WHERE NOT b."IsDeleted" AND NOT l."IsDeleted"
               ORDER BY b."CourseId", b."ParentGroupId" NULLS FIRST, b."Order"'''
        )
        program: dict[str, list[str]] = defaultdict(list)
        lesson_rows: dict[str, list[dict]] = defaultdict(list)
        for b in bindings:
            if b["cid"] not in courses:
                continue  # курс не опубликован
            title = clean_text(b["title"] or "")
            if b["IsGroup"]:
                if title:
                    program[b["cid"]].append(title)
                continue
            if title and b["ltype"] != "Тест":
                program[b["cid"]].append(title)
            lesson_rows[b["lid"]].append(b)

        for cid, course in courses.items():
            course.extra["program"] = program.get(cid, [])
            course.card_text = _course_card(course)
            self._finish(course)

        blocks = self._blocks("LessonEmbedItems", "LessonId")
        lessons: list[Item] = []
        for lid, rows in lesson_rows.items():
            # Урок открыт, только если открыты ВСЕ курсы, в которые он входит.
            access = strictest(*(
                "closed" if (b["b_closed"] and not b["IsTrial"]) else courses[b["cid"]].access for b in rows
            ))
            if access != "open":
                continue  # платные, подписочные и закрытые уроки в индекс не попадают вовсе
            b = rows[0]
            if b["ltype"] == "Тест":
                continue
            course = courses[b["cid"]]
            segments = blocks.get(lid, [])
            descr = plain(b["descr"])
            if not segments and not descr:
                continue  # видеоурок без текста: искать не по чему, его представляет карточка курса
            item = Item(
                "lesson", lid, clean_text(b["title"] or ""), course.slug, access="open", description=descr,
                course_uid=course.uid, order=b["ord"], duration=b["Duration"], updated_at=b["Modified"],
                topics=list(course.topics), tags=list(course.tags), industries=list(course.industries),
                audience=course.audience,
                extra={"course_title": course.title, "lesson_type": b["ltype"]},
            )
            item.segments = segments
            item.card_text = _card(f"Урок бесплатного курса «{course.title}»", item.title, descr, topics=item.topics)
            lessons.append(self._finish(item))
        return [*courses.values(), *lessons]

    def webinars(self) -> list[Item]:
        info: dict[str, list[str]] = defaultdict(list)
        for r in self.q(
            '''SELECT "WebinarId"::text AS wid, "Title"::text AS title, "Description"::text AS descr
               FROM "WebinarInfoBindings" ORDER BY "WebinarId", "Order"'''
        ):
            text = " — ".join(x for x in (clean_text(r["title"] or ""), plain(r["descr"])) if x)
            if text:
                info[r["wid"]].append(text)
        items = []
        for r in self.q(
            '''SELECT w."Id"::text AS id, w."Title"::text AS title, w."Url"::text AS slug,
                      w."Description"::text AS descr, w."DescriptionExt"::text AS descr2, w."IsClosed",
                      w."StartsAt", w."Duration", w."Modified"
               FROM "Webinars" w JOIN "Statuses" s ON s."Id" = w."StatusId"
               WHERE s."Title" = %s AND NOT w."IsDeleted"''',
            (PUBLISHED,),
        ):
            access = "closed" if r["IsClosed"] else (self.cs_access(r["id"]) or "closed")
            descr = " ".join(x for x in (plain(r["descr"]), plain(r["descr2"])) if x)
            item = Item(
                "webinar", r["id"], clean_text(r["title"]), r["slug"], access=access, description=descr,
                duration=r["Duration"], published_at=r["StartsAt"], updated_at=r["Modified"],
                extra={"starts_at": r["StartsAt"].isoformat() if r["StartsAt"] else None,
                       "agenda": info.get(r["id"], [])},
            )
            self._apply_taxonomy(item)
            agenda = (" На вебинаре: " + "; ".join(item.extra["agenda"]) + ".") if item.extra["agenda"] else ""
            item.card_text = _card("Вебинар", item.title, descr + agenda, topics=item.topics)
            items.append(self._finish(item))
        return items

    def podcasts(self) -> list[Item]:
        details: dict[str, list[str]] = defaultdict(list)
        for r in self.q('SELECT "PodcastId"::text AS pid, "Title", "Description" FROM "PodcastDetails" ORDER BY "PodcastId", "Order"'):
            text = " — ".join(x for x in (clean_text(r["Title"] or ""), plain(r["Description"])) if x)
            if text:
                details[r["pid"]].append(text)
        subs = {r["pid"] for r in self.q('SELECT "PodcastId"::text AS pid FROM "PodcastSubscriptions"')}
        items = []
        for r in self.q(
            '''SELECT p."Id"::text AS id, p."Title"::text AS title, p."Url"::text AS slug,
                      p."Description"::text AS descr, p."DescriptionExt"::text AS descr2, p."Duration",
                      p."Cost", p."IsClosed", p."Published", p."Modified", ct."Title"::text AS type_title
               FROM "Podcasts" p JOIN "Statuses" s ON s."Id" = p."StatusId"
               LEFT JOIN "CourseTypes" ct ON ct."Id" = p."TypeId"
               WHERE s."Title" = %s AND NOT p."IsDeleted"''',
            (PUBLISHED,),
        ):
            access = self.access_by_type_title(r["type_title"])
            cs = self.cs_access(r["id"])
            if cs:
                access = strictest(access, cs)
            if r["id"] in subs:
                access = strictest(access, "subscription")
            if r["Cost"]:
                access = strictest(access, "paid")
            if r["IsClosed"]:
                access = "closed"
            descr = " ".join(x for x in (plain(r["descr"]), plain(r["descr2"])) if x)
            item = Item(
                "podcast", r["id"], clean_text(r["title"]), r["slug"], access=access, description=descr,
                duration=r["Duration"], cost=r["Cost"], published_at=r["Published"], updated_at=r["Modified"],
                extra={"details": details.get(r["id"], [])},
            )
            self._apply_taxonomy(item)
            inside = (" В выпуске: " + "; ".join(item.extra["details"]) + ".") if item.extra["details"] else ""
            item.card_text = _card("Подкаст", item.title, descr + inside, topics=item.topics)
            items.append(self._finish(item))
        return items

    def subscriptions(self, catalog: list[Item]) -> list[Item]:
        """Подписка как продукт: что в неё входит и сколько стоит."""
        by_id = {i.source_id: i for i in catalog}
        items = []
        for r in self.q(
            '''SELECT s."Id"::text AS id, s."Title"::text AS title, s."Url" AS slug, s."Description"::text AS descr
               FROM "Subscription" s WHERE NOT s."IsDeleted"'''
        ):
            tariffs = self.q(
                '''SELECT "Title"::text AS title, "Cost", "DiscountCost", "IsMain" FROM "SubscriptionTariffs"
                   WHERE "SubscriptionId" = %s ORDER BY "IsMain" DESC, "Cost"''', (r["id"],))
            included_ids = [x["id"] for x in self.q(
                '''SELECT "CourseId"::text AS id FROM "CourseSubscriptions" WHERE "SubscriptionId" = %s
                   UNION ALL SELECT "PodcastId"::text FROM "PodcastSubscriptions" WHERE "SubscriptionId" = %s''',
                (r["id"], r["id"]))]
            included = [by_id[i] for i in included_ids if i in by_id]
            main = tariffs[0] if tariffs else None
            cost = (main["DiscountCost"] or main["Cost"]) if main else None
            title = f"Подписка «{clean_text(r['title'])}»"
            inside = "; ".join(f"{_TYPE_RU.get(i.item_type, i.item_type)} «{i.title}»" for i in included)
            topics = sorted({t for i in included for t in i.topics})
            descr = plain(r["descr"]) or "Доступ ко всем курсам и подкастам по подписке."
            item = Item(
                "subscription", r["id"], title, r["slug"], access="subscription", description=descr, cost=cost,
                topics=topics,
                extra={"tariffs": [dict(t) for t in tariffs], "included": [i.uid for i in included]},
            )
            price = f" Стоимость: от {cost} ₽ в месяц." if cost else ""
            item.card_text = _card("Подписка", title, f"{descr} В подписку входят: {inside}.{price}", topics=topics)
            items.append(self._finish(item))
        return items

    def load_all(self) -> list[Item]:
        items: list[Item] = []
        for name, loader in (
            ("articles", self.articles), ("glossary", self.glossary), ("documents", self.documents),
            ("calculators", self.calculators), ("courses+lessons", self.courses_and_lessons),
            ("webinars", self.webinars), ("podcasts", self.podcasts),
        ):
            part = loader()
            log.info("источник %-16s → %d", name, len(part))
            items.extend(part)
        items.extend(self.subscriptions(items))
        return [i for i in items if i.title]

    def fingerprint(self) -> str:
        """Отпечаток содержимого дампа: меняется, если данные в базе другие."""
        row = self.q(
            '''SELECT md5(concat_ws('|',
                 (SELECT count(*) || ':' || coalesce(max("Modified")::text,'') FROM "Articles"),
                 (SELECT count(*) FROM "ArticleEmbedItems"),
                 (SELECT count(*) || ':' || coalesce(max("Modified")::text,'') FROM "Courses"),
                 (SELECT count(*) || ':' || coalesce(max("Modified")::text,'') FROM "Lessons"),
                 (SELECT count(*) FROM "LessonEmbedItems"),
                 (SELECT count(*) || ':' || coalesce(max("Modified")::text,'') FROM "Documents"),
                 (SELECT count(*) || ':' || coalesce(max("Modified")::text,'') FROM "Glossary"),
                 (SELECT count(*) FROM "CourseUserBindings"),
                 (SELECT count(*) FROM "UserRatings")
               )) AS fp'''
        )
        return row[0]["fp"]


_TYPE_RU = {
    "article": "статья", "course": "курс", "lesson": "урок", "document": "шаблон документа",
    "glossary": "термин", "webinar": "вебинар", "podcast": "подкаст", "calculator": "калькулятор",
    "subscription": "подписка",
}


def _card(kind: str, title: str, descr: str, topics: list[str] | None = None) -> str:
    parts = [f"{kind}: {title}."]
    if descr:
        parts.append(descr)
    if topics:
        parts.append("Темы: " + ", ".join(topics[:5]) + ".")
    return " ".join(parts)


def _course_card(course: Item) -> str:
    """Карточка курса только из открытых полей: описание, «кому подойдёт», «что получите», программа.
    Тексты уроков сюда не попадают."""
    kind = {"open": "Бесплатный курс", "subscription": "Курс по подписке",
            "paid": "Платный курс", "closed": "Закрытый курс"}[course.access]
    e = course.extra
    parts = [f"{kind}: {course.title}."]
    if course.description:
        parts.append(course.description)
    if e.get("target"):
        parts.append(e["target"])
    if e.get("for_whom"):
        parts.append("Кому подойдёт: " + "; ".join(e["for_whom"]) + ".")
    if e.get("outcomes"):
        parts.append("Что вы получите: " + "; ".join(e["outcomes"]) + ".")
    if e.get("program"):
        parts.append("Программа: " + "; ".join(e["program"][:25]) + ".")
    facts = []
    if e.get("lessons_count"):
        facts.append(f"уроков: {e['lessons_count']}")
    if course.duration:
        facts.append(f"длительность: {course.duration}")
    if course.cost:
        facts.append(f"стоимость: {course.cost} ₽")
    if facts:
        parts.append("(" + ", ".join(facts) + ")")
    if course.topics:
        parts.append("Темы: " + ", ".join(course.topics[:5]) + ".")
    return " ".join(parts)
