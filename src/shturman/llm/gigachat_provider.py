"""GigaChat (Сбер) через официальный SDK `gigachat`.

SDK сам получает и обновляет OAuth-токен по ключу авторизации. Для TLS нужен корневой
сертификат НУЦ Минцифры («Russian Trusted Root CA»): Dockerfile кладёт его в общий
набор сертификатов, путь передаётся через ca_bundle_file.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from .base import ChatMessage, LLMError

log = logging.getLogger(__name__)


class GigaChatProvider:
    name = "gigachat"

    def __init__(self, credentials: str, scope: str = "GIGACHAT_API_PERS", base_url: str | None = None,
                 ca_bundle_file: str | None = None, verify_ssl: bool = True, timeout: float = 60.0):
        from gigachat import GigaChat

        kwargs: dict = {
            "credentials": credentials, "scope": scope, "timeout": timeout,
            "verify_ssl_certs": verify_ssl, "max_retries": 2,
        }
        if base_url:
            kwargs["base_url"] = base_url
        if ca_bundle_file and verify_ssl:
            kwargs["ca_bundle_file"] = ca_bundle_file
        self.client = GigaChat(**kwargs)

    @staticmethod
    def _payload(messages: list[ChatMessage], model: str, temperature: float, max_tokens: int) -> dict:
        return {
            "model": model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": max(temperature, 0.01),  # GigaChat не принимает ровно 0
            "max_tokens": max_tokens,
        }

    async def stream(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.2,
                     max_tokens: int = 900) -> AsyncIterator[str]:
        try:
            async for chunk in self.client.astream(self._payload(messages, model, temperature, max_tokens)):
                if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as exc:  # SDK бросает свои классы, httpx — свои; для нас это один сбой
            raise LLMError(_describe(exc)) from exc

    async def complete(self, messages: list[ChatMessage], *, model: str, temperature: float = 0.0,
                       max_tokens: int = 400) -> str:
        try:
            resp = await self.client.achat(self._payload(messages, model, temperature, max_tokens))
        except Exception as exc:
            raise LLMError(_describe(exc)) from exc
        return resp.choices[0].message.content or "" if resp.choices else ""

    async def check(self) -> list[str]:
        """Проверка подключения: авторизация + список доступных моделей."""
        try:
            models = await self.client.aget_models()
        except Exception as exc:
            raise LLMError(_describe(exc)) from exc
        return [m.id_ for m in models.data]

    async def aclose(self) -> None:
        await self.client.aclose()


def _describe(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    if "certificate" in lowered or "ssl" in lowered:
        text += (" — не удалось проверить сертификат GigaChat. Положите «Russian Trusted Root CA» в каталог"
                 " certs/ (см. README) или временно задайте GIGACHAT_VERIFY_SSL=false.")
    elif "401" in lowered or "authentication" in lowered or "unauthorized" in lowered:
        text += " — проверьте GIGACHAT_CREDENTIALS (ключ авторизации из личного кабинета) и GIGACHAT_SCOPE."
    return text[:500]
