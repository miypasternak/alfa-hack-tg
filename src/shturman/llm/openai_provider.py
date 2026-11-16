"""Любой OpenAI-совместимый API: Ollama (локально), cloud.ru, vLLM, OpenRouter, эндпоинт банка.

Реализовано напрямую на httpx: нужен только /chat/completions, а лишняя зависимость
от SDK с частыми мажорными версиями не нужна.
"""
from __future__ import annotations

import json
from typing import AsyncIterator

import httpx

from .base import ChatMessage, LLMError


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(self, base_url: str, api_key: str = "", timeout: float = 120.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers,
                                        timeout=httpx.Timeout(timeout, connect=10.0), transport=transport)

    @staticmethod
    def _body(messages: list[ChatMessage], model: str, temperature: float, max_tokens: int, stream: bool) -> dict:
        return {
            "model": model, "stream": stream, "temperature": temperature, "max_tokens": max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }

    async def stream(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.2,
                     max_tokens: int = 900) -> AsyncIterator[str]:
        body = self._body(messages, model, temperature, max_tokens, stream=True)
        try:
            async with self.client.stream("POST", "/chat/completions", json=body) as resp:
                if resp.status_code >= 400:
                    detail = (await resp.aread()).decode("utf-8", "replace")[:300]
                    raise LLMError(f"HTTP {resp.status_code}: {detail}")
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        delta = json.loads(data)["choices"][0].get("delta", {}).get("content")
                    except (ValueError, KeyError, IndexError):
                        continue
                    if delta:
                        yield delta
        except LLMError:
            raise
        except httpx.HTTPError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc

    async def complete(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.0,
                       max_tokens: int = 400) -> str:
        body = self._body(messages, model, temperature, max_tokens, stream=False)
        try:
            resp = await self.client.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {resp.text[:300]}")
        try:
            return resp.json()["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError) as exc:
            raise LLMError(f"неожиданный ответ API: {resp.text[:200]}") from exc

    async def check(self) -> list[str]:
        try:
            resp = await self.client.get("/models")
        except httpx.HTTPError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return [m.get("id", "?") for m in resp.json().get("data", [])]
        except ValueError:
            return []

    async def aclose(self) -> None:
        await self.client.aclose()
