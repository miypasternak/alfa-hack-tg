"""Telegram-адаптер: разметка и полный цикл через Dispatcher с поддельной сессией (без сети)."""
import uuid
from datetime import datetime, timezone

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendChatAction, SendMessage, TelegramMethod,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from shturman.bot.handlers import build_router
from shturman.bot.render import answer_html, callback_data, keyboard, markup, split_html, without_feedback
from shturman.core.settings import get_settings
from shturman.dialog.blocks import Answer, Button, Material, SourceRef
from shturman.dialog.core import AssistantCore
from shturman.llm.fake import FakeProvider
from shturman.llm.gate import LLMGate, ModelSet

S = get_settings()


# ── разметка ───────────────────────────────────────────────────────────────
def test_markup_escapes_and_formats():
    out = markup("**Коротко**: <script> & ок\n- пункт\nЧто сделать:\nНет в материалах: знак")
    assert "<b>Коротко</b>" in out and "&lt;script&gt; &amp; ок" in out and "• пункт" in out
    assert "<b>Что сделать:</b>" in out and "<i>Нет в материалах: знак</i>" in out


def test_answer_html_links_only_whitelisted():
    answer = Answer(
        kind="answer", text="Ответ[1]", notes=["Запомнил: ИП"],
        sources=[SourceRef(1, "Статья <1>", "https://kurs.alfabank.ru/articles/a/", "article", "a:1", refs=[1, 3])],
        materials=[Material("d:1", "document", "Шаблон", "https://evil.example/x", "open", "Шаблон"),
                   Material("s:1", "subscription", "Подписка", "https://kurs.alfabank.ru/subscriptions/s/",
                            "subscription", "Подписка")],
        links=[{"title": "ФНС", "url": "https://www.nalog.gov.ru/"}, {"title": "Чужой", "url": "https://evil.example"}],
    )
    html_text = answer_html(answer, S)
    assert '¹ <a href="https://kurs.alfabank.ru/articles/a/">Статья &lt;1&gt;</a>' in html_text
    assert 'Ответ<a href="https://kurs.alfabank.ru/articles/a/">¹</a>' in html_text
    assert "<i>Запомнил: ИП</i>" in html_text
    assert "evil.example" not in html_text and "· по подписке" in html_text and "nalog.gov.ru" in html_text


def test_materials_and_plan_render():
    answer = Answer(kind="plan", text="Учебный маршрут", materials=[
        Material("c:1", "course", "УСН на маркетплейсах", "https://kurs.alfabank.ru/courses/usn/", "paid", "Курс",
                 slot="system", why="7 уроков", price="3 990 ₽")],
        plan=[{"label": "Разобраться в основах", "title": "Статья", "url": "https://kurs.alfabank.ru/articles/a/",
               "done": True},
              {"label": "Пройти курс", "title": "Курс", "url": "https://evil.example/", "done": False}])
    html_text = answer_html(answer, S)
    assert "· 3 990 ₽" in html_text and "<i>7 уроков</i>" in html_text
    assert "✅ 1. Разобраться в основах" in html_text and "⬜ 2. Пройти курс: Курс" in html_text
    assert "evil.example" not in html_text


def test_keyboard_and_callback_limits():
    long = Button("x", "slot", "tax_regime=" + "я" * 60)
    assert len(callback_data(long).encode()) <= 64
    answer = Answer(kind="answer", buttons=[[Button("👍", "fb", "up:5"), Button("👎", "fb", "down:5")],
                                            [Button("Эксперт", "exp")],
                                            [Button("ФНС", "", url="https://www.nalog.gov.ru/"),
                                             Button("Чужой", "", url="https://evil.example")]])
    kb = keyboard(answer, S)
    assert [b.callback_data for b in kb.inline_keyboard[0]] == ["fb:up:5", "fb:down:5"]
    assert [b.url for b in kb.inline_keyboard[2]] == ["https://www.nalog.gov.ru/"]
    assert [[b.callback_data for b in row] for row in without_feedback(kb).inline_keyboard] == [["exp"], [None]]


def test_split_long_message():
    text = "\n\n".join("абзац " * 120 for _ in range(10))
    parts = split_html(text)
    assert len(parts) > 1 and all(len(p) <= 4000 for p in parts)


# ── полный цикл через Dispatcher ─────────────────────────────────────────────
class FakeSession(BaseSession):
    """Вместо сети записывает вызовы Bot API и возвращает правдоподобные ответы."""

    def __init__(self):
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self._next_id = 100

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText, EditMessageReplyMarkup)):
            self._next_id += 1
            mid = getattr(method, "message_id", None) or self._next_id
            text = getattr(method, "text", None) or "…"
            return Message(message_id=mid, date=datetime.now(timezone.utc), text=text,
                           chat=Chat(id=method.chat_id or 1, type="private"),
                           reply_markup=getattr(method, "reply_markup", None)).as_(bot)
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):  # pragma: no cover - не используется
        yield b""

    def texts(self):
        out = []
        for m in self.calls:
            if isinstance(m, (SendMessage, EditMessageText)):
                out.append(m.text)
        return out


@pytest.fixture
def bot_env(pool):
    session = FakeSession()
    bot = Bot("123456:TEST", session=session, default=DefaultBotProperties(parse_mode="HTML"))
    core = AssistantCore(pool, S, LLMGate(FakeProvider(), ModelSet("main", "fast")))
    dp = Dispatcher()
    dp.include_router(build_router(core, S))
    user_id = int(uuid.uuid4().int % 10**9)
    return bot, dp, session, user_id


def message_update(user_id: int, text: str, chat_type: str = "private") -> Update:
    user = User(id=user_id, is_bot=False, first_name="Тест")
    msg = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=user_id, type=chat_type),
                  from_user=user, text=text)
    return Update(update_id=1, message=msg)


def callback_update(user_id: int, data: str, message_id: int = 101) -> Update:
    user = User(id=user_id, is_bot=False, first_name="Тест")
    msg = Message(message_id=message_id, date=datetime.now(timezone.utc), chat=Chat(id=user_id, type="private"),
                  text="…")
    return Update(update_id=2, callback_query=CallbackQuery(id="cb1", from_user=user, chat_instance="ci",
                                                            message=msg, data=data))


async def test_bot_start_question_and_buttons(bot_env):
    bot, dp, session, uid = bot_env
    await dp.feed_update(bot, message_update(uid, "/start"))
    start = session.calls[-1]
    assert isinstance(start, SendMessage) and "BizHackAI" in start.text
    assert start.reply_markup.inline_keyboard[0][0].callback_data == "stage:idea"

    session.calls.clear()
    await dp.feed_update(bot, message_update(uid, "Как рассчитать авансовый платёж по УСН «Доходы»?"))
    assert isinstance(session.calls[0], SendChatAction)
    assert isinstance(session.calls[1], SendMessage) and "Ищу в материалах" in session.calls[1].text
    final = [m for m in session.calls if isinstance(m, EditMessageText)][-1]
    assert "<b>Источники:</b>" in final.text and "kurs.alfabank.ru" in final.text
    assert any(b.callback_data.startswith("fb:up:") for row in final.reply_markup.inline_keyboard for b in row)

    session.calls.clear()
    fb = next(b.callback_data for row in final.reply_markup.inline_keyboard for b in row
              if b.callback_data.startswith("fb:up:"))
    await dp.feed_update(bot, callback_update(uid, fb))
    assert any(isinstance(m, EditMessageReplyMarkup) for m in session.calls)       # ряд оценок убран
    assert any(isinstance(m, AnswerCallbackQuery) and m.text == "Спасибо, учту!" for m in session.calls)


async def test_bot_clarify_flow_and_non_text(bot_env):
    bot, dp, session, uid = bot_env
    await dp.feed_update(bot, message_update(uid, "Как платить налоги?"))
    clarify = [m for m in session.calls if isinstance(m, (SendMessage, EditMessageText))][-1]
    data = [b.callback_data for row in clarify.reply_markup.inline_keyboard for b in row]
    assert "slot:tax_regime=psn" in data and "dk:tax_regime" in data

    session.calls.clear()
    await dp.feed_update(bot, callback_update(uid, "slot:tax_regime=psn"))
    assert isinstance(session.calls[0], EditMessageReplyMarkup) and session.calls[0].reply_markup is None
    assert any("Запомнил: Патент (ПСН)" in t for t in session.texts())

    session.calls.clear()
    user = User(id=uid, is_bot=False, first_name="Тест")
    sticker = Update(update_id=3, message=Message(message_id=2, date=datetime.now(timezone.utc),
                                                  chat=Chat(id=uid, type="private"), from_user=user))
    await dp.feed_update(bot, sticker)
    assert "только текстовые" in session.calls[-1].text


async def test_bot_ignores_groups_and_limits_rate(bot_env, monkeypatch):
    bot, dp, session, uid = bot_env
    await dp.feed_update(bot, message_update(uid, "Как открыть ООО?", chat_type="group"))
    assert session.calls == []
    for _ in range(S.env.rate_limit_per_min):
        await dp.feed_update(bot, message_update(uid, "Привет"))
    session.calls.clear()
    await dp.feed_update(bot, message_update(uid, "Привет"))
    assert "Слишком много сообщений" in session.calls[-1].text


# ── подключение к Telegram ─────────────────────────────────────────────────
async def test_make_bot_with_proxy_and_custom_api():
    from aiohttp_socks import ProxyConnector

    from shturman.bot.telegram_client import make_bot
    from shturman.core.settings import Env, Settings

    env = Env(telegram_bot_token="123:abc", telegram_proxy="socks5://host.docker.internal:10808",
              telegram_api_url="https://tg-proxy.example.org/")
    bot = make_bot(Settings(env, {}))
    assert bot.session.proxy == "socks5://host.docker.internal:10808"
    assert bot.session._connector_type is ProxyConnector
    assert bot.session.api.base == "https://tg-proxy.example.org/bot{token}/{method}"
    await bot.session.close()


async def test_wait_for_telegram_explains_network_problem():
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import GetMe

    from shturman.bot.telegram_client import wait_for_telegram

    class Down(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            raise TelegramNetworkError(method=GetMe(), message="ClientConnectorError: Cannot connect")

    bot = Bot("123456:TEST", session=Down())
    with pytest.raises(RuntimeError, match="TELEGRAM_PROXY"):
        await wait_for_telegram(bot, S, attempts=2, delay=0)


async def test_presenter_survives_telegram_network_errors(monkeypatch):
    """VPN рвёт соединение: итоговое сообщение всё равно доходит, промежуточные правки пропускаются."""
    import shturman.bot.handlers as h
    from aiogram.exceptions import TelegramNetworkError
    from shturman.dialog.blocks import Answer, Event

    monkeypatch.setattr(h.asyncio, "sleep", _no_sleep)
    session = FakeSession()
    failures = {"left": 2}
    original = session.make_request

    async def flaky(bot, method, timeout=None):
        if failures["left"] and isinstance(method, (SendMessage, EditMessageText)):
            failures["left"] -= 1
            raise TelegramNetworkError(method=method, message="Server disconnected")
        return await original(bot, method, timeout)
    session.make_request = flaky
    bot = Bot("123456:TEST", session=session, default=DefaultBotProperties(parse_mode="HTML"))

    async def events():
        yield Event("status", text="Ищу…")
        yield Event("answer", answer=Answer(kind="answer", text="Готовый ответ"))
    await h.Presenter(bot, 1, S).show(events())
    assert any(isinstance(m, (SendMessage, EditMessageText)) and "Готовый ответ" in m.text for m in session.calls)


async def _no_sleep(*_):
    return None


async def test_final_answer_sent_as_new_message_when_edits_keep_failing(monkeypatch):
    import shturman.bot.handlers as h
    from aiogram.exceptions import TelegramNetworkError
    from shturman.dialog.blocks import Answer, Event

    monkeypatch.setattr(h.asyncio, "sleep", _no_sleep)
    session = FakeSession()
    original = session.make_request

    async def edits_fail(bot, method, timeout=None):
        if isinstance(method, EditMessageText):
            raise TelegramNetworkError(method=method, message="Server disconnected")
        return await original(bot, method, timeout)
    session.make_request = edits_fail
    bot = Bot("123456:TEST", session=session, default=DefaultBotProperties(parse_mode="HTML"))

    async def events():
        yield Event("status", text="Нашёл материалы, формулирую ответ…")
        yield Event("answer", answer=Answer(kind="answer", text="Готовый ответ"))
    await h.Presenter(bot, 1, S).show(events())
    sends = [m for m in session.calls if isinstance(m, SendMessage)]
    assert len(sends) == 2 and "Готовый ответ" in sends[-1].text
