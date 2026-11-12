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
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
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
