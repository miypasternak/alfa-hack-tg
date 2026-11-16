"""Третий уровень защиты платного контента: проверка готового ответа на совпадение с закрытыми текстами.

Первые два уровня — архитектурные: тексты платных, подписочных и закрытых материалов не попадают
в индекс, а значит, и в модель. Эта проверка — страховка «на выходе»: если в ответе встречается
фрагмент из 8 слов подряд, совпадающий с текстом закрытого урока или статьи, ответ не показывается.

Фрагменты, которые встречаются и в открытых уроках (курсы платформы иногда дублируют друг друга),
исключаются, чтобы не блокировать законный ответ по открытому материалу.
"""
from __future__ import annotations

import logging
import re

import psycopg

from ..etl.textnorm import block_to_segments

log = logging.getLogger(__name__)
SHINGLE = 8
_WORD = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return [w.lower().replace("ё", "е") for w in _WORD.findall(text)]


def shingles(text: str, size: int = SHINGLE) -> set[int]:
    words = _words(text)
    return {hash(tuple(words[i:i + size])) for i in range(len(words) - size + 1)}


class LeakGuard:
    def __init__(self, restricted: set[int], threshold: int = 2):
        self.restricted = restricted
        self.threshold = threshold

    @classmethod
    def load(cls, conn: psycopg.Connection) -> "LeakGuard":
        open_lessons = {r["source_id"] for r in conn.execute(
            "SELECT source_id::text AS source_id FROM kb.items WHERE item_type = 'lesson' AND access = 'open'")}
        closed_articles = {r["source_id"] for r in conn.execute(
            "SELECT source_id::text AS source_id FROM kb.items WHERE item_type = 'article' AND access <> 'open'")}
        restricted: set[int] = set()
        allowed: set[int] = set()
        for r in conn.execute('''SELECT "LessonId"::text AS pid, "Type" AS t, "HtmlContent"::text AS html,
                                        "Params"::text AS params FROM "LessonEmbedItems"'''):
            text = " ".join(s.text for s in block_to_segments(r["t"], r["html"], r["params"]))
            (allowed if r["pid"] in open_lessons else restricted).update(shingles(text))
        if closed_articles:
            for r in conn.execute('''SELECT "Type" AS t, "HtmlContent"::text AS html, "Params"::text AS params
                                     FROM "ArticleEmbedItems" WHERE "ArticleId"::text = ANY(%s)''',
                                  (list(closed_articles),)):
                restricted.update(shingles(" ".join(s.text for s in block_to_segments(r["t"], r["html"], r["params"]))))
        restricted -= allowed
        log.info("проверка на утечку: %d фрагментов закрытых текстов", len(restricted))
        return cls(restricted)

    def matches(self, text: str) -> int:
        return len(shingles(text) & self.restricted)

    def is_leak(self, text: str) -> bool:
        return self.matches(text) >= self.threshold
