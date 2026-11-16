"""Создание клиента Telegram с учётом прокси и проверка доступности Bot API."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError

from ..core.settings import Settings

log = logging.getLogger(__name__)

NETWORK_HINT = (
    "Не удаётся подключиться к Telegram Bot API ({target}). Похоже, Telegram недоступен из этой сети "
    "(блокировка или замедление у провайдера). Варианты: включите VPN в режиме для всей системы; "
    "или укажите в .env прокси только для Telegram — TELEGRAM_PROXY=socks5://host.docker.internal:ПОРТ "
    "(порт локального прокси вашего VPN-клиента); или запустите бот на сервере за пределами этой сети. "
    "Подробнее — README, раздел «Telegram недоступен»."
)


def make_bot(settings: Settings) -> Bot:
    env = settings.env
    session_kwargs = {}
    if env.telegram_proxy:
        session_kwargs["proxy"] = env.telegram_proxy
    if env.telegram_api_url:
        session_kwargs["api"] = TelegramAPIServer.from_base(env.telegram_api_url.rstrip("/"))
    session = AiohttpSession(**session_kwargs) if session_kwargs else None
    return Bot(env.telegram_bot_token, session=session,
               default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))


def target_of(settings: Settings) -> str:
    base = settings.env.telegram_api_url or "api.telegram.org"
    return f"{base} через прокси {settings.env.telegram_proxy}" if settings.env.telegram_proxy else base


async def wait_for_telegram(bot: Bot, settings: Settings, attempts: int = 5, delay: float = 5.0):
    """Подключение к Bot API с повторами. Возвращает данные бота или поднимает понятную ошибку."""
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await bot.get_me()
        except TelegramUnauthorizedError as exc:
            raise RuntimeError("Telegram отклонил токен: проверьте TELEGRAM_BOT_TOKEN в .env "
                               "(@BotFather → /mybots → бот → API Token).") from exc
        except (TelegramNetworkError, OSError, asyncio.TimeoutError) as exc:
            last = exc
            log.warning("Telegram недоступен (попытка %d из %d): %s", attempt, attempts, exc)
            await asyncio.sleep(delay * attempt)
    raise RuntimeError(NETWORK_HINT.format(target=target_of(settings))) from last
