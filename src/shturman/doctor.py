"""Диагностика окружения: python -m shturman.doctor

Проверяет по очереди: базу и индекс, языковую модель (авторизация и пробный ответ),
доступ к Telegram Bot API (напрямую и через TELEGRAM_PROXY). Ничего не меняет.
"""
from __future__ import annotations

import asyncio
import time

from .core.db import connect
from .core.settings import get_settings
from .llm.base import ChatMessage
from .llm.factory import build_llm

OK, FAIL, WARN = "✅", "❌", "⚠️"


def line(mark: str, text: str) -> None:
    print(f"{mark} {text}", flush=True)


def check_db() -> None:
    try:
        with connect() as conn:
            articles = conn.execute('SELECT count(*) AS n FROM "Articles"').fetchone()["n"]
            meta = conn.execute("SELECT embedding_model, stats FROM kb.index_meta").fetchone()
        line(OK, f"База: {articles} статей; индекс: {meta['stats']['chunks']} фрагментов, модель {meta['embedding_model']}")
    except Exception as exc:
        line(FAIL, f"База или индекс: {exc}")


async def check_llm() -> None:
    s = get_settings()
    llm = build_llm(s)
    if not llm:
        line(WARN, f"LLM не настроена (LLM_PROVIDER={s.env.llm_provider}); бот работает в режиме без LLM")
        return
    try:
        models = await llm.check()
        line(OK, f"{llm.provider.name}: авторизация прошла, моделей доступно: {len(models)}")
        if models:
            line(" ", "   " + ", ".join(models[:20]))
        started = time.monotonic()
        answer = await llm.complete([ChatMessage("user", "Ответь одним словом: столица России?")], fast=False,
                                    max_tokens=10)
        line(OK, f"Пробный ответ модели {llm.models.main} за {time.monotonic() - started:.1f} с: {answer.strip()[:40]}")
    except Exception as exc:
        line(FAIL, f"{llm.provider.name}: {exc}")
    finally:
        await llm.aclose()


async def check_telegram() -> None:
    import aiohttp

    s = get_settings()
    base = (s.env.telegram_api_url or "https://api.telegram.org").rstrip("/")
    targets = [("напрямую", None)]
    if s.env.telegram_proxy:
        targets.append((f"через прокси {s.env.telegram_proxy}", s.env.telegram_proxy))
    for name, proxy in targets:
        connector = None
        if proxy:
            from aiohttp_socks import ProxyConnector

            connector = ProxyConnector.from_url(proxy)
        try:
            async with aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=15)) as session:
                token = s.env.telegram_bot_token or "0:none"
                async with session.get(f"{base}/bot{token}/getMe") as resp:
                    data = await resp.json(content_type=None)
            if data.get("ok"):
                line(OK, f"Telegram {name}: бот @{data['result']['username']}")
            elif resp.status == 401 or data.get("error_code") == 401:
                line(FAIL if s.env.telegram_bot_token else WARN,
                     f"Telegram {name}: сеть доступна, но токен не принят — проверьте TELEGRAM_BOT_TOKEN")
            else:
                line(WARN, f"Telegram {name}: ответ {resp.status} {data}")
        except Exception as exc:
            line(FAIL, f"Telegram {name}: нет соединения ({type(exc).__name__}: {exc}). "
                       "Telegram недоступен из этой сети — см. README, раздел «Telegram недоступен».")


async def main() -> None:
    print("Диагностика BizHackAI\n")
    check_db()
    await check_llm()
    await check_telegram()


if __name__ == "__main__":
    asyncio.run(main())
