"""Два ключа одного провайдера: при ограничении частоты или временном сбое основного запрос уходит на запасной.

Бесплатный GigaChat ограничивает частоту запросов на аккаунт — на показе жюри второй ключ (другой аккаунт)
снимает риск, что бот замолчит. Переключение — на один запрос: следующий снова пробует основной.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from .base import ChatMessage, LLMError

log = logging.getLogger(__name__)


def _transient(exc: Exception) -> bool:
    from .gate import _transient as check
    return check(exc)


class FailoverProvider:
    def __init__(self, primary, backup):
        self.primary, self.backup = primary, backup
        self.name = f"{primary.name}+резерв"

    async def stream(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.2,
                     max_tokens: int = 900) -> AsyncIterator[str]:
        produced = False
        try:
            async for piece in self.primary.stream(messages, model=model, temperature=temperature,
                                                   max_tokens=max_tokens):
                produced = True
                yield piece
            return
        except LLMError as exc:
            if produced or not _transient(exc):
                raise
            log.warning("основной ключ ограничен (%s) — отвечаю через запасной", exc)
        async for piece in self.backup.stream(messages, model=model, temperature=temperature, max_tokens=max_tokens):
            yield piece

    async def complete(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.0,
                       max_tokens: int = 400) -> str:
        try:
            return await self.primary.complete(messages, model=model, temperature=temperature, max_tokens=max_tokens)
        except LLMError as exc:
            if not _transient(exc):
                raise
            log.warning("основной ключ ограничен (%s) — служебный запрос через запасной", exc)
            return await self.backup.complete(messages, model=model, temperature=temperature, max_tokens=max_tokens)

    async def check(self) -> list[str]:
        return await self.primary.check()

    async def aclose(self) -> None:
        for p in (self.primary, self.backup):
            close = getattr(p, "aclose", None)
            if close:
                await close()
