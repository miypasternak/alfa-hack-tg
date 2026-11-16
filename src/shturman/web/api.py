"""Веб-API и веб-чат с панелью «Под капотом». Тот же AssistantCore, что у Telegram-бота.

Организаторы: «логику Telegram-агента должно быть можно переиспользовать на сайте». Здесь это видно:
веб-чат — второй тонкий адаптер к ядру, ответы те же, а справа показан разбор каждого ответа.

  POST /api/chat     {sid, text}            → поток событий (SSE): status, delta, answer, done
  POST /api/action   {sid, action, arg}     → нажатие кнопки, тоже поток
  POST /api/command  {sid, command}         → /profile, /taxes, /reminders, /plan, /settings …
  GET  /api/state    ?sid=                  → профиль, рычаг баланса, LLM, персоны
  POST /api/persona  {sid, id}              → заполнить профиль демо-персоной
  POST /api/balance  {sid, value}           → COMMERCE_BALANCE для этой сессии
  GET  /api/inbox    ?sid=                  → напоминания, которые планировщик «отправил» в веб-чат
  GET  /health
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..bot.render import answer_html, streaming_html
from ..core.settings import Settings
from ..dialog import texts
from ..dialog.blocks import Answer, Event
from ..dialog.core import AssistantCore, UserRef
from ..dialog.links import allowed
from ..dialog.profile import SLOT_LABELS, label
from ..reminders.flow import _reset_profile, load_personas
from ..store import repo
from ..store.tracking import resolve_click
from .analytics import collect as collect_analytics

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
_SID = re.compile(r"^[a-f0-9-]{16,64}$")
DELTA_INTERVAL = 0.2
COMMANDS = {"start", "help", "profile", "plan", "taxes", "reminders", "settings", "expert", "forget", "demo"}
CHANNEL = "web"
TYPE_LABEL = {"article": "Статья", "document": "Шаблон", "calculator": "Калькулятор", "course": "Курс",
              "lesson": "Урок", "glossary": "Термин", "webinar": "Вебинар", "podcast": "Подкаст",
              "subscription": "Подписка"}


class ChatIn(BaseModel):
    sid: str
    text: str = Field(min_length=1, max_length=2000)


class ActionIn(BaseModel):
    sid: str
    action: str = Field(min_length=1, max_length=16)
    arg: str = Field(default="", max_length=64)


class CommandIn(BaseModel):
    sid: str
    command: str


class PersonaIn(BaseModel):
    sid: str
    id: str


class BalanceIn(BaseModel):
    sid: str
    value: float = Field(ge=0.0, le=1.0)


class Inbox:
    """Доставка напоминаний в веб-чат: планировщик кладёт сюда, страница забирает раз в 15 секунд."""

    def __init__(self, keep: int = 20):
        self.items: dict[str, deque] = defaultdict(lambda: deque(maxlen=keep))
        self.settings: Settings | None = None

    async def send(self, user: dict, answer: Answer) -> int | None:
        self.items[user["external_id"]].append(answer)
        return None

    def take(self, sid: str) -> list[Answer]:
        q = self.items.pop(sid, None)
        return list(q) if q else []


class WebLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= self.per_minute:
            return False
        q.append(now)
        return True


def _json_safe(data: Any) -> Any:
    return json.loads(json.dumps(data, default=str, ensure_ascii=False))


def answer_payload(answer: Answer, settings: Settings) -> dict[str, Any]:
    """Ответ ядра → данные для страницы. HTML тот же, что в Telegram (уже экранирован и с белым списком ссылок)."""
    buttons = []
    for row in answer.buttons:
        out = []
        for b in row:
            if b.url:
                if allowed(b.url, settings):
                    out.append({"text": b.text, "url": b.url})
            else:
                out.append({"text": b.text, "action": b.action, "arg": b.arg})
        if out:
            buttons.append(out)
    ok = lambda u: u if u and allowed(u, settings) else None  # noqa: E731
    numbered = any(x.refs for x in answer.sources) or bool(answer.excerpts)
    return {
        "kind": answer.kind, "html": answer_html(answer, settings), "body": answer_html(answer, settings, body_only=True),
        "sources": [{"n": (x.refs[0] if x.refs else x.n) if numbered else None, "title": x.title, "url": ok(x.url),
                     "type": TYPE_LABEL.get(x.item_type, "")} for x in answer.sources],
        "materials": [{"title": m.title, "url": ok(m.url), "type": m.reason or TYPE_LABEL.get(m.item_type, ""),
                       "why": m.why, "price": m.price, "slot": m.slot, "access": m.access} for m in answer.materials],
        "materials_title": answer.materials_title,
        "plan": [{"label": st.get("label", ""), "title": st.get("title", ""), "url": ok(st.get("url")),
                  "done": bool(st.get("done"))} for st in answer.plan],
        "links": [{"title": x["title"], "url": x["url"]} for x in answer.links if allowed(x["url"], settings)],
        "buttons": buttons, "replace": answer.replace,
        "message_id": answer.message_id, "trace": _json_safe(answer.trace),
        "attachments": [{"filename": a.filename, "caption": a.caption, "mime": a.mime,
                         "data": base64.b64encode(a.content).decode("ascii")}
                        for a in answer.attachments if len(a.content) <= 256_000],
    }


def _sse(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def create_app(core: AssistantCore, settings: Settings, inbox: Inbox | None = None) -> FastAPI:
    app = FastAPI(title="BizHackAI", docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    inbox = inbox or Inbox()
    limiter = WebLimiter(settings.env.web_rate_limit_per_min)
    locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def check(request: Request, sid: str) -> UserRef:
        if not _SID.match(sid or ""):
            raise HTTPException(400, "неверный идентификатор сессии")
        client = request.client.host if request.client else "?"
        if not limiter.allow(client) or not limiter.allow(f"sid:{sid}"):
            raise HTTPException(429, texts.TOO_FAST)
        return UserRef(CHANNEL, sid)

    async def stream(sid: str, events: AsyncIterator[Event]) -> AsyncIterator[bytes]:
        lock = locks[sid]
        if lock.locked():
            yield _sse("answer", {"kind": "toast", "html": texts.BUSY_USER, "buttons": [], "trace": {}})
            yield _sse("done", {})
            return
        async with lock:
            last_delta = 0.0
            try:
                async for ev in events:
                    if ev.type == "status":
                        yield _sse("status", {"text": ev.text})
                    elif ev.type == "step":
                        yield _sse("step", dict(ev.data or {}, text=ev.text))
                    elif ev.type == "delta":
                        if time.monotonic() - last_delta >= DELTA_INTERVAL:
                            last_delta = time.monotonic()
                            yield _sse("delta", {"html": streaming_html(ev.text)})
                    elif ev.type == "answer" and ev.answer:
                        yield _sse("answer", answer_payload(ev.answer, settings))
            except Exception:
                code = uuid.uuid4().hex[:8]
                log.exception("ошибка веб-чата (код %s)", code)
                yield _sse("error", {"text": texts.ERROR.format(code=code)})
            yield _sse("done", {})

    def sse_response(gen: AsyncIterator[bytes]) -> StreamingResponse:
        return StreamingResponse(gen, media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith("/api/docs"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org")  # кнопка «Под капотом» в Telegram
        return response

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/r/{token}", include_in_schema=False)
    async def redirect(token: str) -> RedirectResponse:
        """Переход по ссылке из ответа: записываем клик и сразу ведём на платформу (или госсайт)."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,16}", token):
            raise HTTPException(404, "ссылка не найдена")

        def resolve():
            with core.pool.connection() as conn:
                return resolve_click(conn, token)
        row = await asyncio.to_thread(resolve)
        if not row or not allowed(row["url"], settings):
            raise HTTPException(404, "ссылка не найдена")
        return RedirectResponse(row["url"], status_code=302)

    @app.get("/api/analytics")
    async def analytics(request: Request, days: int = 30, token: str = "") -> dict[str, Any]:
        if settings.env.analytics_token and token != settings.env.analytics_token:
            raise HTTPException(403, "нужен токен аналитики")
        days = max(1, min(days, 365))

        def run():
            with core.pool.connection() as conn:
                return collect_analytics(conn, days)
        data = await asyncio.to_thread(run)
        if settings.env.public_base_url and not settings.env.analytics_token:
            # открытый стенд без токена: цифры показываем, а вопросы пользователей — нет
            data["gaps"] = [{"query": "", "n": g["n"], "topics": g["topics"]} for g in data.get("gaps", [])]
            data["gaps_hidden"] = True
        return data

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "llm": core.llm.name if core.llm else None,
                "bot_username": getattr(core, "bot_username", None), "bot_name": settings.env.bot_name,
                "llm_busy": bool(core.llm and core.llm.busy()), "llm_queue": core.llm.queue_length if core.llm else 0, "materials": len(core.catalog.items),
                "embedding_model": core.embedding_model}

    @app.get("/api/qr.svg", include_in_schema=False)
    async def qr() -> Response:
        """QR-код на бота — чтобы жюри открыло его с телефона прямо с экрана."""
        username = getattr(core, "bot_username", None)
        if not username:
            raise HTTPException(404, "бот не подключён")
        import io

        import segno
        buf = io.BytesIO()
        segno.make(f"https://t.me/{username}", error="m").save(buf, kind="svg", scale=5, border=1,
                                                              dark="#141A33", light="#FFFFFF")
        return Response(buf.getvalue(), media_type="image/svg+xml")

    @app.post("/api/chat")
    async def chat(body: ChatIn, request: Request) -> StreamingResponse:
        ref = check(request, body.sid)
        return sse_response(stream(body.sid, core.handle_message(ref, body.text)))

    @app.post("/api/action")
    async def action(body: ActionIn, request: Request) -> StreamingResponse:
        ref = check(request, body.sid)
        return sse_response(stream(body.sid, core.handle_action(ref, body.action, body.arg)))

    @app.post("/api/command")
    async def command(body: CommandIn, request: Request) -> StreamingResponse:
        ref = check(request, body.sid)
        name = body.command.lstrip("/").lower()
        if name not in COMMANDS:
            raise HTTPException(400, "неизвестная команда")
        handler = {"start": core.start, "help": core.help, "profile": core.profile_view, "plan": core.plan_view,
                   "taxes": core.taxes_view, "reminders": core.reminders_view, "settings": core.settings_view,
                   "expert": core.expert, "forget": core.forget, "demo": core.demo_view}[name]
        return sse_response(stream(body.sid, handler(ref)))

    def _state(ref: UserRef) -> dict[str, Any]:
        with core.pool.connection() as conn:
            uid = repo.get_or_create_user(conn, ref.channel, ref.external_id)[0]
            profile = repo.load_profile(conn, uid)
            session = repo.load_session(conn, uid)
        return {
            "bot_name": settings.env.bot_name,
            "llm": core.llm.name if core.llm else None,
            "demo": settings.env.demo_mode,
            "balance": float(session.get("commerce_balance", core.recommender.balance)),
            "balance_default": core.recommender.balance,
            "persona": session.get("persona"),
            "profile": [{"slot": s, "title": SLOT_LABELS.get(s, s), "value": label(s, v["value"])}
                        for s, v in profile.items()],
            "personas": [{"id": p["id"], "name": p["name"]} for p in load_personas()],
        }

    @app.get("/api/state")
    async def state(sid: str, request: Request) -> dict[str, Any]:
        if not _SID.match(sid or ""):
            raise HTTPException(400, "неверный идентификатор сессии")
        return await asyncio.to_thread(_state, UserRef(CHANNEL, sid))

    @app.post("/api/persona")
    async def persona(body: PersonaIn, request: Request) -> dict[str, Any]:
        ref = check(request, body.sid)
        found = next((p for p in load_personas() if p["id"] == body.id), None)
        if not found:
            raise HTTPException(404, "нет такой персоны")

        def apply() -> None:
            with core.pool.connection() as conn:
                uid = repo.get_or_create_user(conn, ref.channel, ref.external_id)[0]
                session = repo.load_session(conn, uid)
                _reset_profile(conn, uid, everything=True)
                for slot, value in (found.get("profile") or {}).items():
                    repo.save_slot(conn, uid, slot, str(value), "demo")
                keep = {k: session[k] for k in ("commerce_balance",) if k in session}
                repo.save_session(conn, uid, dict(keep, persona=found["id"]))
                repo.add_event(conn, uid, "demo_persona", {"persona": found["id"], "channel": CHANNEL})
        await asyncio.to_thread(apply)
        return await asyncio.to_thread(_state, ref)

    @app.post("/api/balance")
    async def balance(body: BalanceIn, request: Request) -> dict[str, Any]:
        ref = check(request, body.sid)

        def apply() -> None:
            with core.pool.connection() as conn:
                uid = repo.get_or_create_user(conn, ref.channel, ref.external_id)[0]
                session = repo.load_session(conn, uid)
                session["commerce_balance"] = round(body.value, 2)
                repo.save_session(conn, uid, session)
        await asyncio.to_thread(apply)
        return {"balance": round(body.value, 2)}

    @app.get("/api/inbox")
    async def get_inbox(sid: str) -> JSONResponse:
        if not _SID.match(sid or ""):
            raise HTTPException(400, "неверный идентификатор сессии")
        return JSONResponse({"items": [answer_payload(a, settings) for a in inbox.take(sid)]})

    return app
