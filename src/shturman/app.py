"""Единая точка запуска: Telegram-бот, веб-чат с панелью «Под капотом» и планировщик напоминаний
в одном процессе (python -m shturman.app).

Один процесс — одна копия модели эмбеддингов и каталога в памяти: на сервере с 4 ГБ это экономит
около гигабайта. Режим задаёт APP_MODE: all (по умолчанию), bot — только Telegram, web — только веб-чат.
Без токена Telegram веб-чат всё равно работает: жюри может проверить «мозги» помощника в браузере.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .core.db import make_pool
from .core.settings import Settings, get_settings, setup_logging
from .dialog.core import AssistantCore
from .llm.base import LLMError
from .llm.factory import build_llm
from .llm.gate import LLMGate
from .reminders.scheduler import Scheduler
from .store.migrate import migrate

log = logging.getLogger("app")


async def check_llm(llm: LLMGate | None) -> None:
    if not llm:
        log.warning("LLM не настроена (LLM_PROVIDER=none или нет ключа): ответы — цитатами из материалов")
        return
    try:
        models = await llm.check()
        log.info("LLM подключена: %s; доступно моделей: %d", llm.name, len(models))
        missing = [m for m in (llm.models.main, llm.models.fast, llm.models.fallback)
                   if m and models and m not in models]
        if missing:
            log.warning("в списке моделей провайдера нет: %s (доступны: %s)", ", ".join(missing), ", ".join(models[:15]))
    except (LLMError, asyncio.TimeoutError) as exc:
        log.error("LLM недоступна, работаю без неё, пока она не заработает: %s", exc)


async def build_core(settings: Settings):
    pool = make_pool()
    with pool.connection() as conn:
        migrate(conn)
        ready = conn.execute("SELECT to_regclass('kb.chunks') IS NOT NULL AS ok").fetchone()["ok"]
    if not ready:
        log.error("Индекс не построен: сначала должен отработать сервис indexer.")
        sys.exit(2)
    llm = build_llm(settings)
    await check_llm(llm)
    core = AssistantCore(pool, settings, llm)
    log.info("прогреваю модель эмбеддингов…")
    await asyncio.to_thread(core.embedder.embed_query, "прогрев")
    return pool, llm, core


async def main(mode: str | None = None) -> None:
    setup_logging()
    settings = get_settings()
    mode = (mode or settings.env.app_mode or "all").lower()
    want_bot = mode in ("all", "bot")
    want_web = mode in ("all", "web")
    if want_bot and not settings.env.telegram_bot_token:
        if not want_web:
            log.error("Не задан TELEGRAM_BOT_TOKEN. Получите токен у @BotFather и впишите его в .env (см. README).")
            sys.exit(0)
        log.warning("TELEGRAM_BOT_TOKEN не задан — работает только веб-чат")
        want_bot = False

    pool, llm, core = await build_core(settings)
    senders: dict = {}
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows без Docker
            pass
    tasks: list[asyncio.Task] = [asyncio.create_task(stop.wait(), name="stop")]
    inbox = None

    if want_web:
        import uvicorn

        from .web.api import Inbox, create_app
        inbox = Inbox()
        senders["web"] = inbox.send
        app = create_app(core, settings, inbox)
        config = uvicorn.Config(app, host="0.0.0.0", port=settings.env.web_port, log_level="warning",
                                proxy_headers=True, forwarded_allow_ips="*")
        server = uvicorn.Server(config)
        tasks.append(asyncio.create_task(server.serve(), name="web"))
        log.info("веб-чат: http://localhost:%d", settings.env.web_port)
        if settings.env.public_base_url and not settings.env.analytics_token:
            log.warning("ANALYTICS_TOKEN не задан: аналитика стенда открыта всем, тексты вопросов в ней скрыты")

    bot = None
    if want_bot:
        from .bot.runner import run_bot
        from .bot.telegram_client import make_bot
        from .bot.handlers import make_lead_notifier, make_sender
        bot = make_bot(settings)
        senders["telegram"] = make_sender(bot, settings)
        if settings.env.expert_chat_id:
            core.lead_listeners.append(make_lead_notifier(bot, settings.env.expert_chat_id))
            log.info("заявки экспертам отправляются в чат %s", settings.env.expert_chat_id)
        tasks.append(asyncio.create_task(run_bot(bot, core, settings, llm), name="telegram"))

    async def send(user: dict, answer):
        sender = senders.get(user["channel"])
        if sender is None:
            return None
        return await sender(user, answer)

    scheduler = Scheduler(pool, core.reminders, send, interval=settings.env.scheduler_interval,
                          per_day=settings.env.reminders_per_day, channels=tuple(senders))
    tasks.append(asyncio.create_task(scheduler.run_forever(), name="reminders"))

    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t.exception():
                log.error("компонент %s остановился с ошибкой: %r", t.get_name(), t.exception())
    finally:
        scheduler.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if bot:
            await bot.session.close()
        if llm:
            await llm.aclose()
        pool.close()


if __name__ == "__main__":
    asyncio.run(main())
