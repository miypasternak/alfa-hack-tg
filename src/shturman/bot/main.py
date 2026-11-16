"""Запуск только Telegram-бота (с планировщиком напоминаний): python -m shturman.bot.main.
Обычно используется python -m shturman.app — бот и веб-чат в одном процессе."""
from __future__ import annotations

import asyncio

from ..app import main as app_main
from .runner import COMMANDS  # noqa: F401 — для обратной совместимости импортов


def main() -> None:
    asyncio.run(app_main("bot"))


if __name__ == "__main__":
    main()
