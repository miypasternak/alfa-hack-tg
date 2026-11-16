"""Подменная модель для тестов и демонстрации без ключей: отвечает по заданному сценарию."""
from __future__ import annotations

import re
from typing import AsyncIterator, Callable

from .base import ChatMessage, LLMError


def default_answer(messages: list[ChatMessage]) -> str:
    """Собирает «ответ» из первого источника с корректной ссылкой [1]."""
    user = messages[-1].content
    match = re.search(r'<source id="1"[^>]*>\n(.*?)\n</source>', user, re.DOTALL)
    if not match:
        return "НЕТ_ОТВЕТА"
    first = match.group(1).strip().split("\n")[0][:300]
    return f"{first} [1]\n\nЧто сделать:\n1. Изучите материал по ссылке [1].\n2. Примените к своей ситуации."


class FakeProvider:
    name = "fake"

    def __init__(self, answer: Callable[[list[ChatMessage]], str] = default_answer,
                 plan: Callable[[list[ChatMessage]], str] | None = None, fail: bool = False, chunk: int = 20):
        self.answer = answer
        self.plan = plan or (lambda m: '{"queries": []}')
        self.fail = fail
        self.chunk = chunk
        self.calls: list[tuple[str, list[ChatMessage]]] = []

    async def stream(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.2,
                     max_tokens: int = 900) -> AsyncIterator[str]:
        self.calls.append((f"stream:{model}", messages))
        if self.fail:
            raise LLMError("подменная модель: сбой")
        text = self.answer(messages)
        for i in range(0, len(text), self.chunk):
            yield text[i:i + self.chunk]

    async def complete(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.0,
                       max_tokens: int = 400) -> str:
        self.calls.append((f"complete:{model}", messages))
        if self.fail:
            raise LLMError("подменная модель: сбой")
        return self.plan(messages)

    async def aclose(self) -> None:
        return None
