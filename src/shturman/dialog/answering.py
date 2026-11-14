"""Подготовка запроса к модели и проверка её ответа."""
from __future__ import annotations

import json
import re
from functools import lru_cache

from ..core.settings import ROOT
from ..llm.base import ChatMessage
from ..retrieval.search import Hit
from .links import strip_urls

NO_ANSWER = "НЕТ_ОТВЕТА"
OFFTOPIC = "ВНЕ_ТЕМЫ"
_MARKERS = (NO_ANSWER, OFFTOPIC)
_CITE = re.compile(r"\[(\d{1,2})\]")
_WORD = re.compile(r"[0-9a-zа-яё]+", re.IGNORECASE)
_PARTIAL = re.compile(r"^\s*«?нет в материалах\s*:?", re.IGNORECASE | re.MULTILINE)
_STOP = {w[:5] for w in (
    "как", "что", "это", "для", "при", "или", "если", "чтобы", "когда", "где", "какой", "какие", "какая",
    "можно", "нужно", "надо", "мне", "мой", "моя", "свой", "есть", "быть", "такое", "чем", "кто", "куда",
    "зачем", "почему", "сколько", "ли", "же", "бы", "по", "на", "за", "из", "от", "до", "под", "над", "про",
    "вас", "вам", "ваш", "это", "этот", "эта", "так", "также", "только", "очень", "еще", "ещё", "уже",
)}


@lru_cache
def prompt(name: str) -> str:
    return (ROOT / "config" / "prompts" / f"{name}.md").read_text(encoding="utf-8").strip()


def stems(text: str) -> set[str]:
    return {w[:5] for w in _WORD.findall(text.lower().replace("ё", "е")) if len(w) > 2} - _STOP


def coverage(query: str, hits: list[Hit], top: int = 3) -> float:
    """Доля значимых слов вопроса, встречающихся хотя бы в одном из лучших фрагментов."""
    q = stems(query)
    if not q or not hits:
        return 0.0
    return max(len(q & stems(f"{h.title} {h.section} {h.text}")) / len(q) for h in hits[:top])


def coverage_text(query: str, text: str) -> float:
    """Доля значимых слов вопроса, встречающихся в тексте."""
    q = stems(query)
    return len(q & stems(text)) / len(q) if q else 0.0


def build_answer_messages(question: str, hits: list[Hit], profile_text: str, novice: bool,
                          history: list[dict], bot_name: str) -> list[ChatMessage]:
    audience = ("Пользователь начинающий: объясняй термины простыми словами, без канцелярита."
                if novice else "Пользователь с опытом: отвечай по делу, без лишних пояснений.")
    system = prompt("answer").format(bot_name=bot_name, audience=audience)
    parts = []
    if profile_text:
        parts.append(f"Профиль пользователя: {profile_text}.")
    if history:
        lines = []
        for m in history[-4:]:
            who = "Пользователь" if m["role"] == "user" else "Помощник"
            lines.append(f"{who}: {m['text'][:300]}")
        parts.append("Недавний диалог:\n" + "\n".join(lines))
    parts.append(f"Вопрос: {question}")
    sources = []
    for n, h in enumerate(hits, start=1):
        title = h.title + (f" › {h.section}" if h.section and h.section != h.title else "")
        sources.append(f'<source id="{n}" title="{_attr(title)}">\n{h.text}\n</source>')
    parts.append("Источники:\n" + "\n\n".join(sources))
    return [ChatMessage("system", system), ChatMessage("user", "\n\n".join(parts))]


def build_plan_messages(message: str, previous_question: str | None) -> list[ChatMessage]:
    user = f"Предыдущий вопрос: {previous_question}\n" if previous_question else ""
    user += f"Последнее сообщение: {message}"
    return [ChatMessage("system", prompt("plan")), ChatMessage("user", user)]


def parse_plan(raw: str, limit: int = 3) -> list[str]:
    match = re.search(r"\{.*\}", raw or "", re.DOTALL)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    queries = data.get("queries") if isinstance(data, dict) else None
    if not isinstance(queries, list):
        return []
    out = []
    for q in queries:
        if isinstance(q, str) and 3 <= len(q.strip()) <= 300 and q.strip() not in out:
            out.append(q.strip())
    return out[:limit]


def _head(text: str) -> str:
    return text.strip().strip("«»\"'.").upper()


def is_no_answer(text: str) -> bool:
    head = _head(text)
    return head.startswith(NO_ANSWER) or (len(head) < 40 and NO_ANSWER in head)


def is_offtopic(text: str) -> bool:
    head = _head(text)
    return head.startswith(OFFTOPIC) or (len(head) < 40 and OFFTOPIC in head)


def might_be_marker(prefix: str) -> bool:
    """Пока начало ответа может оказаться служебным маркером, его не показываем."""
    head = prefix.strip().strip("«»\"'").upper()
    return any(m.startswith(head) or head.startswith(m) for m in _MARKERS)


def is_marker(text: str) -> bool:
    return is_no_answer(text) or is_offtopic(text)


# совместимость со старым именем
might_be_no_answer = might_be_marker


def clean_answer(text: str) -> str:
    text = strip_urls(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def cited(text: str, n_sources: int) -> list[int]:
    out = []
    for m in _CITE.findall(text):
        n = int(m)
        if 1 <= n <= n_sources and n not in out:
            out.append(n)
    return out


def drop_invalid_citations(text: str, n_sources: int) -> str:
    return _CITE.sub(lambda m: m.group(0) if 1 <= int(m.group(1)) <= n_sources else "", text)


def overlap_grounded(text: str, hits: list[Hit], threshold: float = 0.55) -> bool:
    """Запасная проверка, если модель забыла поставить ссылки: слова ответа должны браться из источников."""
    a = stems(_PARTIAL.sub("", text))
    if len(a) < 5:
        return False
    src = set().union(*(stems(f"{h.title} {h.text}") for h in hits)) if hits else set()
    return len(a & src) / len(a) >= threshold


def is_partial(text: str) -> bool:
    return bool(_PARTIAL.search(text))


def _attr(value: str) -> str:
    return value.replace('"', "'").replace("<", "‹").replace(">", "›")


# Частые слова вопросов, по которым близость названий не оценить (первые 4 буквы).
_GENERIC4 = {w[:4] for w in (
    "получить", "сделать", "нужно", "можно", "делать", "какой", "какие", "чтобы", "есть", "этот", "бизнес",
    "предприниматель", "свой", "своё", "сколько", "когда", "зачем", "почему", "очень", "особенно", "также",
    "может", "будет", "быть", "сейчас", "начать", "хочу", "работа", "работать", "компания", "вопрос", "нужен",
    "лучше", "правильно", "сделать", "оформить", "узнать", "помощь", "помочь", "году", "года",
)}


def _roots(text: str) -> set[str]:
    return {w[:4] for w in _WORD.findall(text.lower().replace("ё", "е")) if len(w) > 3} - _GENERIC4


def title_overlap(query: str, title: str) -> int:
    """Сколько значимых слов вопроса (по первым 4 буквам) есть в названии материала."""
    return len(_roots(query) & _roots(title))


def title_match(query: str, title: str) -> bool:
    """Есть ли у вопроса и названия материала общее значимое слово."""
    return title_overlap(query, title) > 0
