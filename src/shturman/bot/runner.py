"""Telegram-часть приложения: подключение к Telegram с повторами и long polling."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from ..core.settings import Settings
from ..dialog.core import AssistantCore
from .handlers import build_router
from .telegram_client import wait_for_telegram

log = logging.getLogger("bot")

COMMANDS = [
    BotCommand(command="start", description="Начать заново"),
    BotCommand(command="help", description="Что я умею"),
    BotCommand(command="plan", description="Мой учебный маршрут"),
    BotCommand(command="profile", description="Что я знаю о вашем бизнесе"),
    BotCommand(command="taxes", description="Налоговый календарь"),
    BotCommand(command="reminders", description="Мои напоминания"),
    BotCommand(command="settings", description="Часовой пояс, тихие часы, подборки"),
    BotCommand(command="expert", description="Передать вопрос эксперту"),
    BotCommand(command="forget", description="Удалить мои данные"),
]


SHORT_DESCRIPTION = "Помощник предпринимателя: налоги, документы, сотрудники, продажи — ответы со ссылками на материалы"
DESCRIPTION = (
    "Спросите о налогах, отчётности, сотрудниках, маркетинге или маркетплейсах — отвечу по проверенным материалам "
    "платформы и поставлю ссылку на источник у каждого утверждения.\n\n"
    "Ещё умею:\n"
    "• показать сроки налогов для вашего режима и напомнить о них;\n"
    "• напомнить о деле: «напомни в пятницу в 10 оплатить аренду»;\n"
    "• подобрать шаблон, калькулятор или курс и собрать учебный маршрут;\n"
    "• передать вопрос эксперту, если в материалах ответа нет.\n\n"
    "Пишу первым только о том, что вы включили сами."
)


async def _decorate(bot: Bot, settings: Settings) -> None:
    """Описание бота (видно до «Старт») и кнопка меню «Под капотом», если у стенда есть HTTPS."""
    from aiogram.types import MenuButtonWebApp, WebAppInfo
    try:
        await bot.set_my_short_description(SHORT_DESCRIPTION[:120])
        await bot.set_my_description(DESCRIPTION[:512])
        base = settings.env.public_base_url.rstrip("/")
        if base.startswith("https://"):
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Под капотом", web_app=WebAppInfo(url=base + "/")))
    except Exception as exc:  # оформление не должно мешать запуску
        log.warning("не удалось обновить описание бота: %s", exc)


async def run_bot(bot: Bot, core: AssistantCore, settings: Settings, llm=None) -> None:
    """Не завершается при недоступном Telegram: веб-чат в том же процессе продолжает работать,
    а бот переподключается с паузой до 5 минут."""
    dp = Dispatcher()
    dp.include_router(build_router(core, settings))
    pause = 30
    while True:
        try:
            me = await wait_for_telegram(bot, settings)
            break
        except RuntimeError as exc:
            log.error("%s Повторю через %d с.", exc, pause)
            await asyncio.sleep(pause)
            pause = min(pause * 2, 300)
    commands = COMMANDS + ([BotCommand(command="demo", description="Демо-режим для показа")]
                           if settings.env.demo_mode else [])
    await bot.set_my_commands(commands)
    core.bot_username = me.username  # веб-панель показывает кнопку и QR-код «Открыть в Telegram»
    await _decorate(bot, settings)
    log.info("бот @%s запущен; LLM: %s", me.username, llm.name if llm else "нет (режим без LLM)")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=False)
