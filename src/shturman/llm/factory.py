"""Создание LLM по настройкам окружения. Нет ключа или LLM_PROVIDER=none → None (режим без LLM)."""
from __future__ import annotations

import logging
import os
from pathlib import Path

from ..core.settings import Settings
from .gate import LLMGate, ModelSet

log = logging.getLogger(__name__)


def build_llm(settings: Settings) -> LLMGate | None:
    env = settings.env
    provider_name = (env.llm_provider or "none").strip().lower()
    if provider_name == "gigachat":
        if not env.gigachat_credentials:
            log.warning("LLM_PROVIDER=gigachat, но GIGACHAT_CREDENTIALS не задан — работаю без LLM")
            return None
        from .gigachat_provider import GigaChatProvider

        def giga(credentials: str) -> GigaChatProvider:
            return GigaChatProvider(
                credentials=credentials, scope=env.gigachat_scope,
                base_url=env.gigachat_base_url or None, ca_bundle_file=_ca_bundle(env.gigachat_ca_bundle_file),
                verify_ssl=env.gigachat_verify_ssl, timeout=env.llm_timeout,
            )
        provider = giga(env.gigachat_credentials)
        if env.gigachat_credentials_backup:
            from .failover import FailoverProvider
            provider = FailoverProvider(provider, giga(env.gigachat_credentials_backup))
            log.info("запасной ключ GigaChat подключён: при лимите основного ответит он")
        models = ModelSet(main=env.llm_model or "GigaChat-2-Max", fast=env.llm_fast_model or "GigaChat-2",
                          fallback=env.llm_fallback_model or "GigaChat-2-Pro")
        concurrency = env.llm_concurrency or 1
    elif provider_name in ("openai_compat", "openai", "ollama"):
        from .openai_provider import OpenAICompatProvider

        base_url = env.llm_base_url or ("http://ollama:11434/v1" if provider_name == "ollama" else "")
        if not base_url:
            log.warning("LLM_PROVIDER=%s, но LLM_BASE_URL не задан — работаю без LLM", provider_name)
            return None
        provider = OpenAICompatProvider(base_url, env.llm_api_key, timeout=env.llm_timeout)
        main = env.llm_model or "qwen2.5:7b-instruct"
        models = ModelSet(main=main, fast=env.llm_fast_model or main, fallback=env.llm_fallback_model or None)
        concurrency = env.llm_concurrency or 2
    else:
        if provider_name != "none":
            log.warning("неизвестный LLM_PROVIDER=%s — работаю без LLM", provider_name)
        return None
    log.info("LLM: %s, модели: ответ=%s, служебная=%s, запасная=%s", provider.name,
             models.main, models.fast, models.fallback)
    return LLMGate(provider, models, concurrency=concurrency,
                   first_token_timeout=env.llm_timeout, total_timeout=env.llm_timeout * 2)


def _ca_bundle(explicit: str | None) -> str | None:
    """Путь к набору корневых сертификатов: явный → собранный при сборке образа → системный."""
    for candidate in (explicit, os.getenv("SSL_CERT_FILE"), "/etc/ssl/certs/ca-certificates.crt"):
        if candidate and Path(candidate).is_file():
            return candidate
    return None
