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
        updated = _month(h.updated_at)
        date = f' updated="{updated}"' if updated else ""
        sources.append(f'<source id="{n}" title="{_attr(title)}"{date}>\n{h.text}\n</source>')
    parts.append("Источники:\n" + "\n\n".join(sources))
    return [ChatMessage("system", system), ChatMessage("user", "\n\n".join(parts))]


def _month(value) -> str | None:
    """Дата обновления материала: модель выбирает свежие цифры, если источники расходятся."""
    if not value:
        return None
    try:
        return value.strftime("%Y-%m")
    except AttributeError:
        return str(value)[:7] or None


def offer_expert(text: str) -> str:
    """«Нет в материалах: X» → «Нет в материалах: X — могу передать этот вопрос эксперту.»
    Вместо плашки над ответом: пробел виден там, где о нём речь, и не перечёркивает ответ."""
    lines = text.split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if _PARTIAL.match(lines[i]):
            if "эксперт" not in lines[i].lower():
                lines[i] = lines[i].rstrip().rstrip(".") + " — могу передать этот вопрос эксперту."
            break
    return "\n".join(lines)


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


_UNSUPPORTED = re.compile(r"\[?\s*нет\s+в\s+источниках\s*\]?", re.IGNORECASE)
_SENTENCE = re.compile(r"[^.!?\n]*[.!?]?")


def drop_unsupported(text: str) -> tuple[str, int]:
    """Модель иногда помечает утверждения без опоры «[НЕТ В ИСТОЧНИКАХ]». Такие утверждения не показываем:
    убираем предложение (или пункт списка) целиком и возвращаем, сколько убрано."""
    if not _UNSUPPORTED.search(text):
        return text, 0
    removed = 0
    lines = []
    for line in text.split("\n"):
        if not _UNSUPPORTED.search(line):
            lines.append(line)
            continue
        if re.match(r"^\s*(\d+[.)]|[-•*—])\s", line):  # пункт списка — убираем целиком
            removed += 1
            continue
        kept = []
        for sent in _SENTENCE.findall(line):
            if _UNSUPPORTED.search(sent):
                removed += 1
            elif sent.strip():
                kept.append(sent.strip())
        if kept:
            lines.append(" ".join(kept))
    return "\n".join(lines), removed


# Слова, из которых модель собирает пометку о пробеле, но которые ничего не говорят о его теме.
_GAP_FILLER = stems("информация информации конкретно конкретная конкретный отдельно отдельные данные данных сведения "
                    "подробности подробно именно случай случае применение применения особенности порядок для вашего "
                    "вашей ваш ваша режим режима режиме материалах")


def drop_profile_gaps(text: str, question: str, profile_text: str) -> tuple[str, list[str]]:
    """«Нет в материалах: информация конкретно по УСН «Доходы»», когда об УСН не спрашивали: модель взяла режим
    из профиля и отметила пробел, которого в вопросе нет. Такую пометку убираем — иначе полный ответ выглядит
    неполным и предлагает эксперта. Пометка остаётся, если в ней есть хоть одно слово вопроса."""
    q, prof = stems(question), stems(profile_text) - _GAP_FILLER
    dropped: list[str] = []
    lines = []
    for line in text.split("\n"):
        m = _PARTIAL.match(line)
        if m:
            gap = stems(line[m.end():]) - _GAP_FILLER
            if gap and not (gap & q) and gap & prof and gap <= prof | _GAP_FILLER:
                dropped.append(line.strip())
                continue
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(), dropped


# Пробел про данные самого пользователя — не пробел в материалах: «реквизиты вашей налоговой»,
# «ваш текущий доход», «частный случай пользователя». Таких сведений в материалах платформы быть не может.
_PERSONAL_GAP = re.compile(r"\bваш\w*|\bвас\b|пользовател\w*|индивидуальн\w*|частн\w* случа\w*|"
                           r"\bсвоего\b|\bсвоей\b|\bсвоих\b", re.IGNORECASE)


def drop_personal_gaps(text: str) -> tuple[str, list[str]]:
    """Убирает пометки «Нет в материалах» про данные пользователя и пометки со ссылкой на источник
    («Нет в материалах: … [3]» — раз есть источник, это в материалах есть)."""
    dropped: list[str] = []
    lines = []
    for line in text.split("\n"):
        m = _PARTIAL.match(line)
        if m and (_PERSONAL_GAP.search(line[m.end():]) or _CITE.search(line)):
            dropped.append(line.strip())
            continue
        lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(), dropped


# «в 2025 году они составляют 53 658 рублей» в 2026-м — цифра прошлого года без пометки выглядит действующей.
_PAST_FIGURE = re.compile(r"\bв\s+(20\d\d)\s+году\b[^.!?\n]*?\d[\d\s]*(?:[.,]\d+)?\s*(?:руб|млн|тыс|₽|%)",
                          re.IGNORECASE)


def flag_past_figures(text: str, year: int) -> tuple[str, int]:
    """Сразу после суммы за прошлый год добавляет «(данные за N год — актуальную сумму уточните)»."""
    out, pos, flagged = [], 0, 0
    for m in _PAST_FIGURE.finditer(text):
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end()) % (len(text) + 1)
        line = text[line_start:line_end if line_end else len(text)]
        # рядом уже есть цифра текущего года («в 2025-м — …, в 2026-м — …») — сравнение, а не устаревшая цифра
        if int(m.group(1)) >= year or "уточн" in text[m.end():m.end() + 80].lower() or str(year) in line:
            continue
        unit = re.match(r"\w*\.?", text[m.end():])
        end = m.end() + (unit.end() if unit else 0)
        out.append(text[pos:end] + f" (данные за {m.group(1)} год — актуальную сумму уточните)")
        pos, flagged = end, flagged + 1
    out.append(text[pos:])
    return "".join(out), flagged


_EXPANSION = re.compile(r"\b([А-ЯЁA-Z]{2,6})\s*\(([^()\n]{4,80})\)")


def drop_unsupported_expansions(text: str, sources_text: str) -> tuple[str, list[str]]:
    """«МЧД (маркетинговая цифровая документация)» — расшифровка, придуманная моделью: в источниках МЧД —
    машиночитаемая доверенность. Расшифровку в скобках оставляем, только если её слова есть в источниках."""
    src = stems(sources_text)
    dropped: list[str] = []

    def fix(m: re.Match[str]) -> str:
        words = stems(m.group(2))
        if not words or len(words & src) / len(words) >= 0.5:
            return m.group(0)
        dropped.append(m.group(0))
        return m.group(1)

    return _EXPANSION.sub(fix, text), dropped


def clean_answer(text: str) -> str:
    text = strip_urls(text)
    text = re.sub(r"\]\s*,\s*\[", "][", text)  # «[1],[2]» → «[1][2]»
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
    # слишком общие слова: «документы», «учёт», «небольшой» не делают материал подходящим
    "документ", "документы", "учёт", "учета", "небольшой", "малый", "малого", "первый", "первых", "новый",
    "стоит", "стоимость", "стоимости",
)}


def _roots(text: str) -> set[str]:
    return {w[:4] for w in _WORD.findall(text.lower().replace("ё", "е")) if len(w) > 3} - _GENERIC4


def question_roots(text: str) -> set[str]:
    return _roots(text)


def title_overlap(query: str, title: str) -> int:
    """Сколько значимых слов вопроса (по первым 4 буквам) есть в названии материала."""
    return len(_roots(query) & _roots(title))


def title_match(query: str, title: str) -> bool:
    """Есть ли у вопроса и названия материала общее значимое слово."""
    return title_overlap(query, title) > 0


# Строка, состоящая только из ссылок: «[1], [2], [3], [6].» или «Источники: [1][2]».
_CITE_LINE = re.compile(r"^\s*(?:источник\w*\s*:?\s*)?(?:\[\d{1,2}\][\s,.;]*)+$", re.IGNORECASE | re.MULTILINE)
_SPACE_BEFORE_CITE = re.compile(r"[ \t]+(?=\[\d{1,2}\])")
_CITE_GROUP = re.compile(r"(?:\[\d{1,2}\]){2,}")  # «[1][3][1][2]» → «[1][3][2]»
_DUP_CITE = re.compile(r"(\[(\d{1,2})\])(?:\s*\[\2\])+")


def renumber_citations(text: str, item_of: dict[int, str]) -> tuple[str, list[int], list[int]]:
    """Наводит порядок в ссылках ответа.

    • убирает строки, состоящие только из номеров (модель иногда собирает их в конце);
    • перенумеровывает по порядку первого появления в тексте: 1, 2, 3, 6 → 1, 2, 3, 4;
    • фрагменты одного материала получают общий номер; повторы подряд схлопываются.
    item_of: номер фрагмента → материал. Возвращает (текст, исходные номера по новым номерам,
    исходные номера из удалённых строк — если внутри текста ссылок не осталось).
    """
    tail_refs = [int(n) for m in _CITE_LINE.finditer(text) for n in re.findall(r"\[(\d{1,2})\]", m.group(0))]
    text = _CITE_LINE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    order: list[str] = []          # материалы в порядке первого упоминания
    first_ref: dict[str, int] = {}  # материал → исходный номер фрагмента
    for m in _CITE.finditer(text):
        n = int(m.group(1))
        uid = item_of.get(n)
        if uid and uid not in first_ref:
            first_ref[uid] = n
            order.append(uid)
    new_of = {uid: i for i, uid in enumerate(order, start=1)}

    def sub(m: re.Match[str]) -> str:
        uid = item_of.get(int(m.group(1)))
        return f"[{new_of[uid]}]" if uid in new_of else ""

    text = _CITE.sub(sub, text)
    text = _SPACE_BEFORE_CITE.sub("", text)
    text = _DUP_CITE.sub(r"\1", text)
    text = _CITE_GROUP.sub(lambda m: "".join(dict.fromkeys(re.findall(r"\[\d{1,2}\]", m.group(0)))), text)
    leftover = [] if order else [n for n in dict.fromkeys(tail_refs) if n in item_of]
    return text.strip(), [first_ref[uid] for uid in order], leftover
