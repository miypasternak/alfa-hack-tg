"""Запуск Telegram-бота: python -m shturman.bot.main"""
from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Dispatcher
from aiogram.types import BotCommand

from ..core.db import make_pool
from ..core.settings import get_settings, setup_logging
from ..dialog.core import AssistantCore
from ..llm.base import LLMError
from ..llm.factory import build_llm
from ..store.migrate import migrate
from .handlers import build_router
from .telegram_client import make_bot, wait_for_telegram

log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="start", description="Начать заново"),
    BotCommand(command="help", description="Что я умею"),
    BotCommand(command="plan", description="Мой учебный маршрут"),
    BotCommand(command="profile", description="Что я знаю о вашем бизнесе"),
    BotCommand(command="expert", description="Передать вопрос эксперту"),
    BotCommand(command="forget", description="Удалить мои данные"),
]


async def main() -> None:
    setup_logging()
    settings = get_settings()
    if not settings.env.telegram_bot_token:
        log.error("Не задан TELEGRAM_BOT_TOKEN. Получите токен у @BotFather и впишите его в .env (см. README).")
        sys.exit(0)  # не ошибка контейнера: без токена бот просто не запускается

    pool = make_pool()
    with pool.connection() as conn:
        migrate(conn)
        ready = conn.execute("SELECT to_regclass('kb.chunks') IS NOT NULL AS ok").fetchone()["ok"]
    if not ready:
        log.error("Индекс не построен: сначала должен отработать сервис indexer.")
        sys.exit(2)

    llm = build_llm(settings)
    if llm:
        try:
            models = await llm.check()
            log.info("LLM подключена: %s; доступно моделей: %d", llm.name, len(models))
            missing = [m for m in (llm.models.main, llm.models.fast, llm.models.fallback)
                       if m and models and m not in models]
            if missing:
                log.warning("в списке моделей провайдера нет: %s (доступны: %s)", ", ".join(missing),
                            ", ".join(models[:15]))
        except (LLMError, asyncio.TimeoutError) as exc:
            log.error("LLM недоступна, бот будет отвечать в режиме без LLM, пока она не заработает: %s", exc)

    core = AssistantCore(pool, settings, llm)
    log.info("прогреваю модель эмбеддингов…")
    await asyncio.to_thread(core.embedder.embed_query, "прогрев")

    bot = make_bot(settings)
    dp = Dispatcher()
    dp.include_router(build_router(core, settings))
    try:
        try:
            me = await wait_for_telegram(bot, settings)
        except RuntimeError as exc:
            log.error("%s", exc)
            await asyncio.sleep(30)  # чтобы перезапуск контейнера не превращался в поток ошибок
            sys.exit(1)
        await bot.set_my_commands(COMMANDS)
        log.info("бот @%s запущен; LLM: %s", me.username, llm.name if llm else "нет (режим без LLM)")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        if llm:
            await llm.aclose()
        pool.close()


if __name__ == "__main__":
    asyncio.run(main())
