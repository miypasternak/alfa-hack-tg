"""Разбиение материала на фрагменты по структуре: заголовки → абзацы."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .textnorm import Segment

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


@dataclass(frozen=True)
class Chunk:
    section: str  # заголовок раздела, в котором лежит фрагмент ("" — без раздела)
    text: str


def _split_long(text: str, max_chars: int) -> list[str]:
    """Режем слишком длинный абзац по предложениям, в крайнем случае — по длине."""
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []
    current = ""
    for sentence in _SENTENCE_END.split(text):
        while len(sentence) > max_chars:
            cut = sentence.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > max_chars:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        parts.append(current)
    return parts


def chunk_segments(
    segments: list[Segment],
    target_chars: int = 1200,
    max_chars: int = 1700,
    min_chars: int = 200,
    overlap_chars: int = 250,
) -> list[Chunk]:
    """Собирает абзацы в фрагменты ~target_chars. Новый раздел начинает новый фрагмент,
    если текущий уже не слишком мал. Соседние фрагменты одного раздела перекрываются
    последним абзацем (не длиннее overlap_chars)."""
    chunks: list[Chunk] = []
    section = ""
    paragraphs: list[str] = []
    size = 0

    def emit(carry: bool) -> None:
        nonlocal paragraphs, size
        if not paragraphs:
            return
        chunks.append(Chunk(section, "\n".join(paragraphs)))
        tail = paragraphs[-1]
        if carry and len(paragraphs) > 1 and len(tail) <= overlap_chars:
            paragraphs, size = [tail], len(tail)
        else:
            paragraphs, size = [], 0

    for seg in segments:
        if seg.kind == "heading":
            if size >= min_chars:
                emit(carry=False)
                section = seg.text
            elif paragraphs:
                # текущий кусок слишком мал — не дробим, заголовок вливаем в текст
                paragraphs.append(seg.text)
                size += len(seg.text)
            else:
                section = seg.text
            continue
        for part in _split_long(seg.text, max_chars):
            if size and size + len(part) > target_chars and size >= min_chars:
                emit(carry=True)
            if size and size + len(part) > max_chars:
                emit(carry=False)
            paragraphs.append(part)
            size += len(part) + 1

    if paragraphs:
        text = "\n".join(paragraphs)
        if chunks and len(text) < min_chars and chunks[-1].section == section \
                and len(chunks[-1].text) + len(text) <= max_chars:
            # короткий хвост приклеиваем к предыдущему фрагменту (без дублирования перекрытия)
            prev = chunks.pop()
            extra = [p for p in paragraphs if p not in prev.text]
            chunks.append(Chunk(section, "\n".join([prev.text, *extra])))
        else:
            chunks.append(Chunk(section, text))
    return chunks
