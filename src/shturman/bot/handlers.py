"""Telegram-адаптер: превращает сообщения и нажатия в вызовы AssistantCore, а события ядра —
в одно сообщение, которое редактируется на глазах (статус → текст по мере генерации → итог)."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import defaultdict, deque
from typing import AsyncIterator

from aiogram import Bot, F, Router
from aiogram.enums import ChatAction, ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from ..core.settings import Settings
from ..dialog import texts
from ..dialog.blocks import Event
from ..dialog.core import AssistantCore, UserRef
from .render import answer_html, keyboard, split_html, streaming_html, without_feedback

log = logging.getLogger(__name__)
EDIT_INTERVAL = 1.2  # Telegram ограничивает частоту правок одного сообщения


class Presenter:
    """Показывает поток событий одним сообщением: создаёт его на первом событии и правит дальше."""

    def __init__(self, bot: Bot, chat_id: int, settings: Settings):
        self.bot, self.chat_id, self.s = bot, chat_id, settings
        self.message: Message | None = None
        self._last_edit = 0.0
        self._last_html = ""

    async def _send(self, html_text: str, markup=None) -> Message:
        return await self.bot.send_message(self.chat_id, html_text, reply_markup=markup)

    async def _edit(self, html_text: str, markup=None, force: bool = False) -> None:
        if self.message is None:
            self.message = await self._send(html_text, markup)
            self._last_edit, self._last_html = time.monotonic(), html_text
            return
        if html_text == self._last_html and markup is None and not force:
            return
        try:
            await self.message.edit_text(html_text, reply_markup=markup)
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            await self.message.edit_text(html_text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "not modified" not in str(exc):
                raise
        self._last_edit, self._last_html = time.monotonic(), html_text

    async def show(self, events: AsyncIterator[Event]) -> None:
        async for ev in events:
            if ev.type == "status":
                await self._edit(ev.text)
            elif ev.type == "delta":
                if time.monotonic() - self._last_edit >= EDIT_INTERVAL:
                    await self._edit(streaming_html(ev.text))
            elif ev.type == "answer" and ev.answer:
                await self._final(ev)

    async def _final(self, ev: Event) -> None:
        answer = ev.answer
        html_text = answer_html(answer, self.s)
        markup = keyboard(answer, self.s)
        parts = split_html(html_text)
        try:
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                if i == 0:
                    await self._edit(part, markup if last else None, force=True)
                else:
                    await self._send(part, markup if last else None)
        except TelegramBadRequest as exc:
            # Неразобранный HTML не должен оставить пользователя без ответа: отправляем текстом.
            log.warning("не удалось отправить HTML (%s) — отправляю без разметки", exc)
            await self.bot.send_message(self.chat_id, answer.text or "…", parse_mode=None, reply_markup=markup)
        self.message = None  # следующий ответ потока — отдельным сообщением


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[int, deque[float]] = defaultdict(deque)

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        q = self._hits[user_id]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


def build_router(core: AssistantCore, settings: Settings) -> Router:
    router = Router(name="shturman")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    limiter = RateLimiter(settings.env.rate_limit_per_min)
    locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def ref_of(user_id: int) -> UserRef:
        return UserRef("telegram", str(user_id))

    async def run(bot: Bot, chat_id: int, user_id: int, events: AsyncIterator[Event]) -> None:
        lock = locks[user_id]
        if lock.locked():
            await bot.send_message(chat_id, texts.BUSY_USER)
            return
        async with lock:
            try:
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
                await Presenter(bot, chat_id, settings).show(events)
            except TelegramForbiddenError:
                log.info("пользователь %s заблокировал бота", user_id)
                await core.mark_blocked(ref_of(user_id))
            except Exception:
                code = uuid.uuid4().hex[:8]
                log.exception("ошибка обработки (код %s)", code)
                try:
                    await bot.send_message(chat_id, texts.ERROR.format(code=code))
                except Exception:
                    pass

    @router.message(CommandStart())
    async def on_start(message: Message, command: CommandObject, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id,
                  core.start(ref_of(message.from_user.id), (command.args or "")[:64] or None))

    @router.message(Command("help"))
    async def on_help(message: Message, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id, core.help(ref_of(message.from_user.id)))

    @router.message(Command("profile"))
    async def on_profile(message: Message, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id, core.profile_view(ref_of(message.from_user.id)))

    @router.message(Command("plan"))
    async def on_plan(message: Message, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id, core.plan_view(ref_of(message.from_user.id)))

    @router.message(Command("expert"))
    async def on_expert(message: Message, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id, core.expert(ref_of(message.from_user.id)))

    @router.message(Command("forget"))
    async def on_forget(message: Message, bot: Bot) -> None:
        await run(bot, message.chat.id, message.from_user.id, core.forget(ref_of(message.from_user.id)))

    @router.message(F.text)
    async def on_text(message: Message, bot: Bot) -> None:
        user_id = message.from_user.id
        if message.text.startswith("/"):
            await message.answer(texts.HELP.split("\n\n")[0] + "\n\nКоманды: /help, /plan, /profile, /expert, /forget")
            return
        if not limiter.allow(user_id):
            await message.answer(texts.TOO_FAST)
            return
        await run(bot, message.chat.id, user_id, core.handle_message(ref_of(user_id), message.text))

    @router.message()
    async def on_other(message: Message) -> None:
        await message.answer(texts.ONLY_TEXT)

    @router.callback_query(F.data)
    async def on_button(query: CallbackQuery, bot: Bot) -> None:
        action, _, arg = (query.data or "").partition(":")
        user_id = query.from_user.id
        if query.message and query.message.chat.type != ChatType.PRIVATE:
            await query.answer()
            return
        if not limiter.allow(user_id):
            await query.answer(texts.TOO_FAST, show_alert=False)
            return
        # Кнопки выбора одноразовые: убираем их, чтобы не нажимали повторно.
        try:
            if action == "fb":
                await query.message.edit_reply_markup(reply_markup=without_feedback(query.message.reply_markup))
            elif action in {"slot", "dk", "gen", "opt", "stage", "expok", "expno", "forgetok", "forgetno",
                            "pset", "pdel", "fbr", "pdone", "nopaid"}:
                await query.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass

        events = core.handle_action(ref_of(user_id), action, arg)
        toast_shown = False

        async def without_toasts() -> AsyncIterator[Event]:
            nonlocal toast_shown
            async for ev in events:
                if ev.type == "answer" and ev.answer and ev.answer.kind == "toast":
                    await query.answer(ev.answer.text)
                    toast_shown = True
                    continue
                yield ev

        await run(bot, query.message.chat.id, user_id, without_toasts())
        if not toast_shown:
            try:
                await query.answer()
            except TelegramBadRequest:
                pass

    return router
