"""Преобразование HTML и JSON-блоков редактора платформы в чистый текст.

Текст материала в дампе лежит в таблицах *EmbedItems блоками. У блока есть Type:
  0  — HTML (основной текст)            5  — видео            9  — тест/опрос
  1  — картинка                         6  — файл             13 — «пример» (title + text)
  2  — врезка (title + description)     7  — галерея          14 — калькулятор
  3  — цитата (text)                    8  — промо-баннер
  4  — список (title + items[])
Картинки, видео, галереи, баннеры и тесты в поисковый текст не идут.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, NavigableString, Tag

_ZERO_WIDTH = re.compile(r"[​‌‍⁠﻿­]")
_SPACES = re.compile(r"[ \t   ]+")
_BLOCK_TAGS = {"p", "div", "li", "tr", "blockquote", "pre", "table", "ul", "ol", "section", "br"}
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_SKIP_TAGS = {"script", "style", "iframe", "img", "svg", "figure", "video", "audio", "button", "form"}


@dataclass(frozen=True)
class Segment:
    """Кусок текста материала: заголовок раздела или абзац."""

    kind: str  # "heading" | "text"
    text: str


def clean_text(text: str) -> str:
    text = _ZERO_WIDTH.sub("", text or "")
    text = _SPACES.sub(" ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


def html_to_segments(html: str | None) -> list[Segment]:
    """HTML → последовательность заголовков и абзацев. Ссылки заменяются их текстом."""
    if not html or not html.strip():
        return []
    if "<" not in html:
        text = clean_text(html)
        return [Segment("text", text)] if text else []

    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all(_SKIP_TAGS):
        tag.decompose()

    segments: list[Segment] = []
    buf: list[str] = []

    def flush() -> None:
        text = clean_text("".join(buf))
        buf.clear()
        if text:
            segments.append(Segment("text", text))

    def walk(node: Tag) -> None:
        for child in node.children:
            if isinstance(child, NavigableString):
                buf.append(str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in _HEADINGS:
                flush()
                title = clean_text(child.get_text(" "))
                if title:
                    segments.append(Segment("heading", title))
            elif name == "br":
                buf.append("\n")
            elif name == "li":
                flush()
                buf.append("— ")
                walk(child)
                flush()
            elif name in ("td", "th"):
                walk(child)
                buf.append(" | ")
            elif name in _BLOCK_TAGS:
                flush()
                walk(child)
                flush()
            else:
                walk(child)

    walk(soup.body or soup)
    flush()
    return segments


def _params(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def block_to_segments(block_type: int, html: str | None, params_raw: str | None) -> list[Segment]:
    """Блок редактора → сегменты текста. Неизвестные и нетекстовые типы дают пустой список."""
    if block_type == 0:
        return html_to_segments(html)

    params = _params(params_raw)
    out: list[Segment] = []

    if block_type == 2:  # врезка
        title = clean_text(str(params.get("title") or ""))
        body = html_to_segments(params.get("description"))
        if title and body:
            body[0] = Segment(body[0].kind, f"{title}. {body[0].text}") if body[0].kind == "text" else body[0]
        elif title:
            out.append(Segment("text", title))
        out.extend(body)
    elif block_type == 3:  # цитата
        text = clean_text(str(params.get("text") or ""))
        if text:
            out.append(Segment("text", f"«{text}»"))
    elif block_type == 4:  # список
        title = clean_text(str(params.get("title") or ""))
        items = params.get("items") or []
        lines = []
        for item in items:
            item_text = " ".join(s.text for s in html_to_segments(str(item)))
            if item_text:
                lines.append(f"— {item_text}")
        if lines:
            head = f"{title}\n" if title else ""
            out.append(Segment("text", head + "\n".join(lines)))
    elif block_type == 6:  # файл для скачивания
        name = clean_text(str(params.get("fileName") or ""))
        if name:
            out.append(Segment("text", f"Файл для скачивания: {name}"))
    elif block_type == 13:  # пример
        title = clean_text(str(params.get("title") or ""))
        body = " ".join(s.text for s in html_to_segments(params.get("text")))
        if body:
            out.append(Segment("text", f"{title}: {body}" if title else body))
    return out


def plain(html: str | None) -> str:
    """HTML → одна строка текста (для описаний и карточек)."""
    return " ".join(s.text.replace("\n", " ") for s in html_to_segments(html)).strip()
