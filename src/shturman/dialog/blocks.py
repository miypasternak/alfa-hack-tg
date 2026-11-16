"""Ответ помощника и события в виде структур, не зависящих от канала.

Ядро выдаёт поток событий: status («Ищу в материалах…»), delta (текст ответа по мере генерации)
и answer (итоговый ответ с источниками и кнопками). Telegram-адаптер превращает их в сообщение,
которое редактируется на глазах; веб-чат — в HTML. Логика одна для всех каналов.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class SourceRef:
    n: int
    title: str
    url: str | None
    item_type: str
    item_uid: str
    refs: list[int] = field(default_factory=list)  # номера ссылок [n] в тексте на этот материал


@dataclass
class Material:
    item_uid: str
    item_type: str
    title: str
    url: str | None
    access: str
    reason: str = ""          # тип материала для подписи: «Шаблон», «Курс»…
    slot: str = ""            # now | next | system — ступень лестницы ценности
    why: str = ""             # почему именно этот материал
    price: str = ""           # «3 990 ₽», «по подписке»


@dataclass
class Button:
    text: str
    action: str          # короткий код действия: slot, dk, opt, exp, fb …
    arg: str = ""
    url: str | None = None  # кнопка-ссылка (тогда action не используется)


@dataclass
class Attachment:
    filename: str
    content: bytes
    caption: str = ""
    mime: str = "text/calendar"


@dataclass
class Answer:
    kind: str            # answer | partial | clarify | not_found | offtopic | degraded | info
    text: str = ""
    notes: list[str] = field(default_factory=list)     # короткие строки перед ответом («Запомнил…»)
    excerpts: list[dict[str, Any]] = field(default_factory=list)
    sources: list[SourceRef] = field(default_factory=list)
    materials: list[Material] = field(default_factory=list)
    materials_title: str = "Что ещё пригодится"
    links: list[dict[str, str]] = field(default_factory=list)  # официальные источники {title, url}
    buttons: list[list[Button]] = field(default_factory=list)  # ряды кнопок
    plan: list[dict[str, Any]] = field(default_factory=list)   # шаги учебного маршрута
    attachments: list["Attachment"] = field(default_factory=list)  # файлы к ответу (.ics)
    replace: bool = False  # заменить сообщение, на кнопку которого нажали (меню, переключатели)
    message_id: int | None = None
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["attachments"] = [{"filename": a.filename, "caption": a.caption, "mime": a.mime, "size": len(a.content)}
                               for a in self.attachments]
        return data


@dataclass
class Event:
    type: str            # status | delta | step | answer
    text: str = ""
    answer: Answer | None = None
    data: dict[str, Any] | None = None  # для step: {"step": "search", "ms": 120, "ok": true}
