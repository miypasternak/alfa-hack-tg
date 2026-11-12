"""Ответ помощника в виде блоков, не зависящих от канала.

Ядро возвращает структуру, а не готовый текст: Telegram-адаптер превращает блоки
в сообщение с кнопками, веб-чат — в HTML. Так одна и та же логика работает и в боте,
и на сайте (требование организаторов о переиспользовании «мозгов»).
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


@dataclass
class Material:
    item_uid: str
    item_type: str
    title: str
    url: str | None
    access: str
    reason: str = ""


@dataclass
class Answer:
    kind: str                                  # answer | clarify | not_found | degraded
    text: str = ""                             # основной текст
    excerpts: list[dict[str, Any]] = field(default_factory=list)   # найденные фрагменты (режим без LLM)
    steps: list[str] = field(default_factory=list)
    sources: list[SourceRef] = field(default_factory=list)
    materials: list[Material] = field(default_factory=list)
    buttons: list[dict[str, str]] = field(default_factory=list)
    trace: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
