"""Учебный маршрут по теме: 3–6 шагов от вводного материала к практике и курсу."""
from __future__ import annotations

from ..dialog.answering import coverage_text, title_match
from ..retrieval.search import Searcher
from .catalog import Catalog

STEP_LABELS = {
    "intro": "Разобраться в основах",
    "deeper": "Углубиться",
    "practice": "Применить на практике",
    "course": "Пройти курс",
    "next": "Следующий курс",
}


def _relevant(query: str, title: str, text: str = "") -> bool:
    return title_match(query, title) or coverage_text(query, f"{title} {text}") >= 0.5


def build_plan(searcher: Searcher, catalog: Catalog, query: str) -> list[dict]:
    steps: list[dict] = []
    seen: set[str] = set()

    def add(uid: str, kind: str) -> bool:
        item = catalog.get(uid)
        if not item or uid in seen or not item.recommendable:
            return False
        seen.add(uid)
        steps.append({"uid": uid, "title": item.title, "url": item.url, "type": item.item_type,
                      "label": STEP_LABELS[kind], "done": False})
        return True

    articles = searcher.search(f"{query} основы с чего начать", final_k=8, kinds=["text"], access=["open"],
                               item_types=["article"])
    relevant_articles = [h for h in articles if _relevant(query, h.title, h.text)]
    if relevant_articles:
        add(relevant_articles[0].item_uid, "intro")
    tools = searcher.search(query, final_k=6, kinds=["card"], item_types=["document", "calculator"])
    for h in tools:
        if _relevant(query, h.title, h.text) and add(h.item_uid, "practice"):
            break
    courses = searcher.search(query, final_k=6, kinds=["card"], item_types=["course"], access=["open"])
    course_uid = None
    for h in courses:
        if _relevant(query, h.title, h.text) and add(h.item_uid, "course"):
            course_uid = h.item_uid
            break
    if course_uid:
        for link in sorted(catalog.links.get(course_uid, []), key=lambda l: -l.weight):
            target = catalog.get(link.to_uid)
            if link.kind == "co_occurrence" and target and target.access == "open" and add(target.uid, "next"):
                break
    # если по теме мало практики и курсов — добираем статьями для углубления
    for h in relevant_articles[1:]:
        if len(steps) >= 3:
            break
        add(h.item_uid, "deeper")
    order = ["intro", "deeper", "practice", "course", "next"]
    labels = {v: k for k, v in STEP_LABELS.items()}
    steps.sort(key=lambda s: order.index(labels[s["label"]]))
    return steps[:6]
