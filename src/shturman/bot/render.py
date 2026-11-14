"""Ответ ядра → HTML-сообщение Telegram и инлайн-клавиатура. Чистые функции, без сети."""
from __future__ import annotations

import html
import re

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..core.settings import Settings
from ..dialog.blocks import Answer, Button
from ..dialog.links import allowed

TELEGRAM_LIMIT = 4096
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_BULLET = re.compile(r"^\s*[-*•]\s+", re.MULTILINE)
_HEADING = re.compile(r"^\s*#{1,6}\s*(.+)$", re.MULTILINE)
_PARTIAL = re.compile(r"^(«?Нет в материалах:.*)$", re.MULTILINE | re.IGNORECASE)
_STEPS = re.compile(r"^(Что сделать:)\s*$", re.MULTILINE)
_ACCESS_MARK = {"subscription": " · по подписке", "paid": " · платно"}


def markup(text: str) -> str:
    """Лёгкая разметка ответа модели → безопасный HTML Telegram."""
    out = html.escape(text, quote=False)
    out = _HEADING.sub(r"<b>\1</b>", out)
    out = _BOLD.sub(r"<b>\1</b>", out)
    out = _BULLET.sub("• ", out)
    out = _STEPS.sub(r"<b>\1</b>", out)
    out = _PARTIAL.sub(r"<i>\1</i>", out)
    return out


def _link(title: str, url: str | None, settings: Settings) -> str:
    title = html.escape(title, quote=False)
    if url and allowed(url, settings):
        return f'<a href="{html.escape(url)}">{title}</a>'
    return title


def answer_html(answer: Answer, settings: Settings) -> str:
    parts: list[str] = []
    if answer.notes:
        parts.append("\n".join(f"<i>{html.escape(n, quote=False)}</i>" for n in answer.notes))
    if answer.text:
        parts.append(markup(answer.text))
    for e in answer.excerpts:
        head = html.escape(e["title"] + (f" › {e['section']}" if e.get("section") else ""), quote=False)
        parts.append(f"<b>[{e['n']}] {head}</b>\n{html.escape(e['text'], quote=False)}")
    if answer.sources:
        lines = ["<b>Источники:</b>"]
        for s in answer.sources:
            refs = ", ".join(str(n) for n in (s.refs or [s.n]))
            lines.append(f"{refs}. {_link(s.title, s.url, settings)}")
        parts.append("\n".join(lines))
    if answer.materials:
        lines = [f"<b>{html.escape(answer.materials_title)}:</b>"]
        for m in answer.materials:
            reason = f"{html.escape(m.reason)}: " if m.reason else ""
            price = f" · {html.escape(m.price)}" if m.price else _ACCESS_MARK.get(m.access, "")
            why = f"\n  <i>{html.escape(m.why, quote=False)}</i>" if m.why else ""
            lines.append(f"• {reason}{_link(m.title, m.url, settings)}{price}{why}")
        parts.append("\n".join(lines))
    if answer.plan:
        lines = []
        for i, step in enumerate(answer.plan, start=1):
            mark = "✅" if step.get("done") else "⬜"
            lines.append(f"{mark} {i}. {html.escape(step['label'])}: {_link(step['title'], step['url'], settings)}")
        parts.append("\n".join(lines))
    if answer.links:
        links = [f"↗ {_link(x['title'], x['url'], settings)}" for x in answer.links if allowed(x["url"], settings)]
        if links:
            parts.append("<b>Официальный источник:</b>\n" + "\n".join(links))
    return "\n\n".join(parts)


def streaming_html(text: str) -> str:
    """Промежуточный вид ответа во время генерации."""
    return markup(text) + " ▌"


def callback_data(button: Button) -> str:
    data = f"{button.action}:{button.arg}" if button.arg else button.action
    encoded = data.encode("utf-8")
    if len(encoded) > 64:  # ограничение Telegram
        data = encoded[:64].decode("utf-8", "ignore")
    return data


def keyboard(answer: Answer, settings: Settings) -> InlineKeyboardMarkup | None:
    rows = []
    for row in answer.buttons:
        out = []
        for b in row:
            if b.url:
                if allowed(b.url, settings):
                    out.append(InlineKeyboardButton(text=b.text, url=b.url))
            else:
                out.append(InlineKeyboardButton(text=b.text, callback_data=callback_data(b)))
        if out:
            rows.append(out)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def without_feedback(markup_: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    """Клавиатура без ряда «Полезно / Не помогло» — после оценки он больше не нужен."""
    if not markup_:
        return None
    rows = [row for row in markup_.inline_keyboard
            if not any((b.callback_data or "").startswith("fb:") for b in row)]
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def split_html(text: str, limit: int = TELEGRAM_LIMIT - 96) -> list[str]:
    """Делит длинное сообщение по абзацам (теги не пересекают границы абзацев)."""
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            cut = cut if cut > limit // 2 else limit
            chunks.append(para[:cut])
            para = para[cut:].lstrip("\n")
        current = para
    if current:
        chunks.append(current)
    return chunks
