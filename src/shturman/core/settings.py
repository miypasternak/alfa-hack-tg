"""Настройки: переменные окружения + config/settings.yaml."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[3]


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_user: str = "alfa"
    postgres_password: str = ""
    postgres_db: str = "alfa_course"
    postgres_host: str = "db"
    postgres_port: int = 5432

    embedding_model: str = "intfloat/multilingual-e5-small"
    reranker_model: str = "none"

    # LLM
    llm_provider: str = "gigachat"            # gigachat | openai_compat | ollama | none
    llm_model: str = ""                       # модель для ответов
    llm_fast_model: str = ""                  # служебная модель (разбор реплики, план поиска)
    llm_fallback_model: str = ""              # запасная модель
    llm_base_url: str = ""                    # для openai_compat / ollama
    llm_api_key: str = ""
    llm_timeout: float = 45.0
    llm_concurrency: int = 0                  # 0 — по умолчанию для провайдера (GigaChat: 1 поток)
    gigachat_credentials: str = ""
    gigachat_scope: str = "GIGACHAT_API_PERS"
    gigachat_base_url: str = ""
    gigachat_ca_bundle_file: str = ""
    gigachat_verify_ssl: bool = True

    # Рекомендации: 0 — платное только по запросу, 0.5 — по готовности, 1 — всегда при релевантности
    commerce_balance: float = 0.5

    # Telegram
    telegram_bot_token: str = ""
    telegram_proxy: str = ""                  # socks5://… или http://… — только для запросов к Telegram
    telegram_api_url: str = ""                # свой сервер Bot API или обратный прокси вместо api.telegram.org
    bot_name: str = "BizHackAI"
    rate_limit_per_min: int = 10
    app_mode: str = "all"                     # all — бот, веб-панель и планировщик в одном процессе | bot | web
    web_port: int = 8080
    web_rate_limit_per_min: int = 20          # ограничение запросов веб-чата с одного адреса
    public_base_url: str = ""                 # адрес стенда (http://IP или https://домен): ссылки идут через /r/<id>
    analytics_token: str = ""                 # если задан — /api/analytics только с ?token=…
    expert_chat_id: str = ""                  # чат экспертов в Telegram: сюда приходят заявки «нет ответа»
    gigachat_credentials_backup: str = ""     # запасной ключ GigaChat: при лимите основного
    answer_cache_ttl: int = 86400             # кэш ответов на частые вопросы, с (0 — выключен)
    demo_mode: bool = False                   # /demo: напоминание через минуту, персоны, без тихих часов
    scheduler_interval: float = 20.0          # как часто планировщик проверяет наступившие напоминания, с
    reminders_per_day: int = 2                # не больше N сообщений от бота в день (кроме сроков налогов)
    platform_base_url: str = "https://kurs.alfabank.ru"
    log_level: str = "INFO"
    config_path: str = Field(default=str(ROOT / "config" / "settings.yaml"))

    @property
    def dsn(self) -> str:
        return (
            f"host={self.postgres_host} port={self.postgres_port} dbname={self.postgres_db} "
            f"user={self.postgres_user} password={self.postgres_password}"
        )


class Settings:
    """Объединяет окружение и YAML. Доступ к YAML — через cfg('a.b.c')."""

    def __init__(self, env: Env | None = None, yaml_data: dict[str, Any] | None = None):
        self.env = env or Env()
        if yaml_data is None:
            path = Path(self.env.config_path)
            yaml_data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.data: dict[str, Any] = yaml_data or {}

    def cfg(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def url_for(self, item_type: str, slug: str | None) -> str | None:
        """Ссылка на материал платформы. Без slug ссылки нет — материал не рекомендуем."""
        if not slug:
            return None
        template = self.cfg(f"urls.{item_type}")
        if not template:
            return None
        return self.env.platform_base_url.rstrip("/") + template.format(slug=slug.strip("/"))


@lru_cache
def get_settings() -> Settings:
    return Settings()


def setup_logging() -> None:
    import logging

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
