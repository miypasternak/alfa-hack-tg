"""Очередь, таймауты и запасная модель поверх любого провайдера.

У бесплатного GigaChat один поток: одновременно выполняется один запрос на весь аккаунт.
Поэтому все обращения идут через семафор, а вызывающий код может узнать, что запрос
ждёт очереди, и показать это пользователю.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import AsyncIterator

from .base import ChatMessage, LLMError, LLMProvider

log = logging.getLogger(__name__)


@dataclass
class ModelSet:
    main: str           # ответы пользователю
    fast: str           # служебные задачи: разбор реплики, планирование поиска
    fallback: str | None = None  # если основная модель недоступна


class LLMGate:
    def __init__(self, provider: LLMProvider, models: ModelSet, concurrency: int = 1,
                 first_token_timeout: float = 45.0, total_timeout: float = 120.0):
        self.provider = provider
        self.models = models
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._waiting = 0
        self.first_token_timeout = first_token_timeout
        self.total_timeout = total_timeout

    @property
    def name(self) -> str:
        return f"{self.provider.name}:{self.models.main}"

    def busy(self) -> bool:
        """True, если новый запрос встанет в очередь."""
        return self._sem.locked()

    @property
    def queue_length(self) -> int:
        return self._waiting

    async def _acquire(self) -> None:
        self._waiting += 1
        try:
            await self._sem.acquire()
        finally:
            self._waiting -= 1

    async def stream(self, messages: list[ChatMessage], *, fast: bool = False, temperature: float = 0.2,
                     max_tokens: int = 900) -> AsyncIterator[str]:
        """Поток кусочков текста. При сбое основной модели ДО первого кусочка пробует запасную."""
        models = [self.models.fast] if fast else [self.models.main]
        if not fast and self.models.fallback and self.models.fallback != self.models.main:
            models.append(self.models.fallback)
        await self._acquire()
        try:
            last_error: Exception | None = None
            for model in models:
                started = time.monotonic()
                produced = False
                try:
                    agen = self.provider.stream(messages, model=model, temperature=temperature,
                                                max_tokens=max_tokens).__aiter__()
                    while True:
                        timeout = self.first_token_timeout if not produced else \
                            max(1.0, self.total_timeout - (time.monotonic() - started))
                        try:
                            piece = await asyncio.wait_for(agen.__anext__(), timeout=timeout)
                        except StopAsyncIteration:
                            break
                        produced = True
                        yield piece
                    return
                except (LLMError, asyncio.TimeoutError) as exc:
                    last_error = exc
                    if produced:  # часть ответа уже показана — переключаться поздно
                        raise LLMError(f"обрыв генерации: {exc}") from exc
                    log.warning("модель %s недоступна: %s", model, exc)
            raise LLMError(str(last_error) if last_error else "нет доступной модели")
        finally:
            self._sem.release()

    async def complete(self, messages: list[ChatMessage], *, fast: bool = True, temperature: float = 0.0,
                       max_tokens: int = 400) -> str:
        model = self.models.fast if fast else self.models.main
        await self._acquire()
        try:
            return await asyncio.wait_for(
                self.provider.complete(messages, model=model, temperature=temperature, max_tokens=max_tokens),
                timeout=self.first_token_timeout,
            )
        except asyncio.TimeoutError as exc:
            raise LLMError(f"таймаут {self.first_token_timeout:.0f} с") from exc
        finally:
            self._sem.release()

    async def check(self) -> list[str]:
        """Доступные модели провайдера; LLMError, если подключиться не удалось."""
        check = getattr(self.provider, "check", None)
        if check is None:
            return []
        return await asyncio.wait_for(check(), timeout=self.first_token_timeout)

    async def aclose(self) -> None:
        await self.provider.aclose()
