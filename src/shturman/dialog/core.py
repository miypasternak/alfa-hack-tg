"""AssistantCore — «мозг» помощника, не знающий о Telegram.

Шаг 1 (этот файл): линейный путь без LLM — вопрос → гибридный поиск → найденные фрагменты
со ссылками. Он же останется режимом деградации, когда LLM недоступна.
Шаг 2 добавит поверх роутер намерений, управляемого агента, уточнения и профиль.
"""
from __future__ import annotations

import re
import time
from typing import Any

import psycopg

from ..core.settings import Settings
from ..retrieval.embedder import get_embedder
from ..retrieval.reranker import get_reranker
from ..retrieval.search import Hit, Searcher
from .blocks import Answer, Material, SourceRef

_WORD = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)
_TYPE_LABEL = {
    "article": "Статья", "document": "Шаблон", "calculator": "Калькулятор", "course": "Курс",
    "lesson": "Урок", "glossary": "Термин", "webinar": "Вебинар", "podcast": "Подкаст",
    "subscription": "Подписка",
}
# Материалы-«инструменты» и продукты: их показываем в блоке «Что ещё пригодится».
_MATERIAL_TYPES = ["document", "calculator", "course", "webinar", "podcast", "subscription"]


_STOP = {w[:5] for w in (
    "как", "что", "это", "для", "при", "или", "если", "чтобы", "когда", "где", "какой", "какие", "какая",
    "можно", "нужно", "надо", "мне", "мой", "моя", "свой", "есть", "быть", "такое", "чем", "кто", "куда",
    "зачем", "почему", "сколько", "ли", "же", "бы", "по", "на", "за", "из", "от", "до", "под", "над", "про",
)}


def _stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(text.lower().replace("ё", "е")) if len(w) > 2}


def best_excerpt(query: str, text: str, limit: int = 320) -> str:
    """Самый близкий к вопросу абзац фрагмента, обрезанный по границе предложения."""
    q = _stems(query)
    paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    if not paragraphs:
        return ""
    best = max(paragraphs, key=lambda p: (len(q & _stems(p)), -abs(len(p) - limit)))
    idx = paragraphs.index(best)
    out = best
    while len(out) < limit * 0.6 and idx + 1 < len(paragraphs):  # короткий абзац дополняем следующим
        idx += 1
        out = f"{out} {paragraphs[idx]}"
    if len(out) > limit:
        cut = max(out.rfind(". ", 0, limit), out.rfind("; ", 0, limit))
        out = out[: cut + 1] if cut > limit * 0.5 else out[:limit].rsplit(" ", 1)[0] + "…"
    return out


class AssistantCore:
    def __init__(self, conn: psycopg.Connection, settings: Settings):
        self.s = settings
        self.searcher = Searcher(
            conn, settings,
            get_embedder(settings.env.embedding_model),
            get_reranker(settings.env.reranker_model),
        )

    def handle(self, text: str) -> Answer:
        started = time.monotonic()
        query = text.strip()
        trace: dict[str, Any] = {"query": query, "mode": "no_llm"}

        t0 = time.monotonic()
        # Отвечаем только по открытым текстам; карточки курсов и шаблонов ищем отдельно.
        hits = self.searcher.search(query, kinds=["text"], access=["open"])
        trace["search_ms"] = round((time.monotonic() - t0) * 1000)
        trace["retrieval"] = [_hit_trace(h) for h in hits]

        t0 = time.monotonic()
        cards = self.searcher.search(query, final_k=4, kinds=["card"], item_types=_MATERIAL_TYPES)
        trace["materials_ms"] = round((time.monotonic() - t0) * 1000)

        if not self._confident(query, hits):
            trace["decision"] = {"type": "not_found", "reason": "найденные фрагменты не покрывают вопрос"}
            trace["total_ms"] = round((time.monotonic() - started) * 1000)
            return Answer(
                kind="not_found",
                text="В материалах платформы пока нет проверенной информации об этом.",
                materials=self._materials(cards, exclude=set()),
                trace=trace,
            )

        top: list[Hit] = []
        for h in hits:  # в коротком ответе — по одному фрагменту от материала
            if h.item_uid not in {x.item_uid for x in top}:
                top.append(h)
        top = top[:3]
        sources, excerpts = [], []
        for n, h in enumerate(top, start=1):
            sources.append(SourceRef(n, h.title, h.url, h.item_type, h.item_uid))
            excerpts.append({"n": n, "title": h.title, "section": h.section,
                             "text": best_excerpt(query, h.text)})
        trace["decision"] = {"type": "degraded", "reason": "LLM не подключена — показываю найденные фрагменты"}
        trace["total_ms"] = round((time.monotonic() - started) * 1000)
        return Answer(
            kind="degraded",
            text="Вот что нашлось в материалах по вашему вопросу:",
            excerpts=excerpts,
            sources=sources,
            materials=self._materials(cards, exclude={h.item_uid for h in top}),
            trace=trace,
        )

    @staticmethod
    def _confident(query: str, hits: list[Hit]) -> bool:
        """Грубый шлюз для режима без LLM. Есть реранкер — верим его оценке. Нет — требуем, чтобы
        хотя бы один из лучших фрагментов покрывал не меньше половины значимых слов вопроса:
        одной близости векторов мало. На шаге 2 заменяется шлюзом уверенности с порогами,
        подобранными на эталонном наборе."""
        if not hits:
            return False
        if "rerank" in hits[0].scores:
            return hits[0].scores["rerank"] >= 0.3
        q = _stems(query) - _STOP
        if not q:
            return False
        coverage = max(len(q & _stems(f"{h.title} {h.section} {h.text}")) / len(q) for h in hits[:3])
        return coverage >= 0.5

    @staticmethod
    def _materials(cards: list[Hit], exclude: set[str]) -> list[Material]:
        out = []
        for h in cards:
            if h.item_uid in exclude or not h.recommendable:
                continue
            out.append(Material(h.item_uid, h.item_type, h.title, h.url, h.access,
                                reason=_TYPE_LABEL.get(h.item_type, h.item_type)))
        return out[:3]


def _hit_trace(h: Hit) -> dict[str, Any]:
    return {"chunk_id": h.chunk_id, "item_uid": h.item_uid, "item_type": h.item_type, "title": h.title,
            "section": h.section, "access": h.access, "scores": h.scores}


def render_plain(answer: Answer) -> str:
    """Текстовое представление ответа (для консоли и тестов)."""
    lines = [answer.text]
    for e in answer.excerpts:
        head = f"[{e['n']}] {e['title']}" + (f" › {e['section']}" if e["section"] else "")
        lines += ["", head, e["text"]]
    if answer.sources:
        lines += ["", "Источники:"] + [f"  {s.n}. {s.title} — {s.url}" for s in answer.sources]
    if answer.materials:
        lines += ["", "Что ещё пригодится:"]
        for m in answer.materials:
            mark = {"subscription": " (по подписке)", "paid": " (платно)"}.get(m.access, "")
            lines.append(f"  • {m.reason}: {m.title}{mark} — {m.url}")
    return "\n".join(lines)
