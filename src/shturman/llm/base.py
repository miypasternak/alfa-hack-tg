"""Общий интерфейс языковой модели.

Любой провайдер (GigaChat, OpenAI-совместимый API: Ollama, cloud.ru, будущий эндпоинт банка)
реализует два метода: потоковую генерацию и обычный ответ. Остальной код не знает,
какой провайдер подключён, — переключение делается переменными окружения.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol


@dataclass(frozen=True)
class ChatMessage:
    role: str  # system | user | assistant
    content: str


class LLMError(Exception):
    """Сбой провайдера: сеть, авторизация, лимит, таймаут. Вызывающий код переходит в запасной режим."""


class LLMProvider(Protocol):
    name: str

    def stream(self, messages: list[ChatMessage], *, model: str, temperature: float,
               max_tokens: int) -> AsyncIterator[str]: ...

    async def complete(self, messages: list[ChatMessage], *, model: str, temperature: float,
                       max_tokens: int) -> str: ...

    async def aclose(self) -> None: ...
