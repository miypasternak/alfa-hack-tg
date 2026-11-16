"""Планировщик напоминаний: раз в N секунд берёт из базы наступившие и отправляет их.

Почему не APScheduler: всё состояние уже в PostgreSQL (next_run_at), поэтому достаточно цикла
«выбрать наступившее → отметить доставку → отправить». Перезапуск контейнера ничего не теряет,
а уникальный ключ (напоминание, срабатывание) не даёт отправить одно и то же дважды.

Правила «не навязываться» применяются здесь же:
  • режим «тишина» и заблокированный бот — срабатывание пропускается, расписание идёт дальше;
  • не больше N сообщений в день (кроме дня налогового срока) — остальное переносится на утро;
  • несколько напоминаний в одну минуту — одно сообщение;
  • три повторяющихся напоминания подряд без реакции — пауза и вопрос «реже или отключить?».
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from typing import Awaitable, Callable

from ..dialog.blocks import Answer
from ..store import repo
from . import store
from .flow import ReminderFlow, _local_start, _tax_profile
from .schedule import after_quiet, next_occurrence, to_local, to_utc

log = logging.getLogger(__name__)
AUTOPAUSE_AFTER = 3


class Blocked(Exception):
    """Пользователь заблокировал бота — канал сообщает об этом исключением."""


class Retry(Exception):
    """Временный сбой связи с каналом — срабатывание стоит повторить через минуту."""


Sender = Callable[[dict, Answer], Awaitable[int | None]]


@dataclass
class Batch:
    user: dict
    answer: Answer
    delivery_ids: list[int] = field(default_factory=list)
    reminder_ids: list[int] = field(default_factory=list)


def _proactive(it: dict) -> bool:
    return it["kind"] in ("digest", "tax") or bool((it["payload"] or {}).get("learn"))


class Scheduler:
    def __init__(self, pool, flow: ReminderFlow, send: Sender, *, interval: float = 20.0, per_day: int = 2,
                 channels: tuple[str, ...] = ("telegram",), user_ids: list[int] | None = None):
        self.pool = pool
        self.flow = flow
        self.cal = flow.cal
        self.send = send
        self.interval = interval
        self.per_day = per_day
        self.channels = channels
        self.user_ids = user_ids  # только эти пользователи (для тестов на общей базе)
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        log.info("планировщик напоминаний запущен (каждые %.0f с)", self.interval)
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("ошибка планировщика — повторю на следующем шаге")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def tick(self, now: datetime | None = None) -> int:
        """Один проход. Возвращает число отправленных сообщений."""
        now = now or datetime.now(timezone.utc)
        batches = await asyncio.to_thread(self._prepare, now)
        sent = 0
        for b in batches:
            status, message_id = "sent", None
            try:
                message_id = await self.send(b.user, b.answer)
                sent += 1
            except Retry as exc:
                status = "failed"
                exhausted = await asyncio.to_thread(self._with_conn, store.retry_later, b.reminder_ids, now)
                log.warning("напоминание пользователю %s не ушло (%s) — %s", b.user["id"], exc,
                            "попытки исчерпаны" if exhausted else "повторю через минуту")
            except Blocked:
                status = "failed"
                await asyncio.to_thread(self._with_conn, repo.mark_blocked, b.user["id"])
                await asyncio.to_thread(self._with_conn, repo.add_event, b.user["id"], "bot_blocked", {})
            except Exception:
                status = "failed"
                log.exception("не удалось отправить напоминание пользователю %s", b.user["id"])
            final = "merged" if status == "sent" and len(b.delivery_ids) > 1 else status
            await asyncio.to_thread(self._with_conn, store.finish_delivery, b.delivery_ids, final, message_id)
            if status == "sent":
                await asyncio.to_thread(self._with_conn, store.clear_retry, b.reminder_ids)
                await asyncio.to_thread(self._with_conn, repo.add_event, b.user["id"], "reminder_sent",
                                        {"reminders": b.reminder_ids, "merged": len(b.reminder_ids) > 1})
        return sent

    def _with_conn(self, fn, *args):
        with self.pool.connection() as conn:
            return fn(conn, *args)

    # ── подготовка в одной транзакции ─────────────────────────────────────
    def _prepare(self, now: datetime) -> list[Batch]:
        batches: list[Batch] = []
        with self.pool.connection() as conn, conn.transaction():
            rows = store.due(conn, now, user_ids=self.user_ids)
            for _, group in groupby(rows, key=lambda r: r["user_id"]):
                items = list(group)
                batch = self._prepare_user(conn, items, now)
                if batch:
                    batches.append(batch)
        return batches

    def _prepare_user(self, conn, items: list[dict], now: datetime) -> Batch | None:
        first = items[0]
        user = {k: first[k] for k in ("channel", "external_id", "timezone", "quiet_start", "quiet_end",
                                      "proactive_mode", "blocked_at")}
        user["id"] = first["user_id"]
        zone = user["timezone"]
        now_local = to_local(now, zone)
        demo = all((it["payload"] or {}).get("demo") for it in items)
        profile = _tax_profile({s: v["value"] for s, v in repo.load_profile(conn, user["id"]).items()})

        # канал без доставки, бот заблокирован, режим «тишина» — пропускаем срабатывание
        silent = (user["channel"] not in self.channels or user["blocked_at"] is not None
                  or (user["proactive_mode"] == "off" and not demo))
        ready: list[dict] = []
        for it in items:
            info = self._next(it, user, now_local, profile)
            if info is None:
                continue
            if info.get("skip"):  # срок больше не касается пользователя (сменился режим) — выключаем молча
                self._advance(conn, it, info, zone, sent=False)
                continue
            if silent:
                store.claim(conn, it["id"], user["id"], it["next_run_at"], status="skipped")
                self._advance(conn, it, info, zone, sent=False)
                continue
            ready.append((it, info))

        if not ready:
            return None
        # лимит сообщений в день — только на то, что бот шлёт сам (кроме дня налогового срока и демо);
        # напоминания, которые пользователь поставил себе сам, приходят в назначенное время
        if not demo:
            midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
            if store.sent_since(conn, user["id"], to_utc(midnight, zone)) >= self.per_day:
                urgent = [(it, info) for it, info in ready
                          if info.get("stage") == "due" or not _proactive(it)]
                for it, info in ready:
                    if (it, info) in urgent:
                        continue
                    tomorrow = (midnight + timedelta(days=1)).replace(hour=max(user["quiet_end"], 9))
                    store.update(conn, it["id"], next_run_at=to_utc(tomorrow, zone))
                ready = urgent
                if not ready:
                    return None

        batch_items: list[dict] = []
        delivery_ids: list[int] = []
        for it, info in ready:
            did = store.claim(conn, it["id"], user["id"], it["next_run_at"])
            if did is None:  # это срабатывание уже обработано
                self._advance(conn, it, info, zone, sent=False)
                continue
            delivery_ids.append(did)
            autopause = self._ignored(conn, it)
            if autopause:
                info["autopause"] = True
            self._advance(conn, it, info, zone, sent=True)
            batch_items.append(dict(it, _next=info.get("next_shown"), _due=info.get("due"),
                                    _stage=info.get("stage"), _autopause=autopause))
        if not batch_items:
            return None
        answer = self.flow.compose(conn, user, batch_items)
        if answer is None:
            store.finish_delivery(conn, delivery_ids, "skipped")
            return None
        return Batch(user, answer, delivery_ids, [it["id"] for it in batch_items])

    def _next(self, it: dict, user: dict, now_local: datetime, profile: dict) -> dict | None:
        """Что сейчас срабатывает и когда следующее срабатывание."""
        zone = user["timezone"]
        payload = it["payload"] or {}
        fire_local = to_local(it["next_run_at"], zone)
        after = max(fire_local, now_local)
        quiet = (user["quiet_start"], user["quiet_end"]) if not payload.get("demo") else (0, 0)
        if it["kind"] == "tax":
            event = self.cal.by_code.get(it["tax_event_code"] or "")
            if event is None or not self.cal.applies(event, profile):
                return {"next": None, "off": True, "skip": True}
            paid = payload.get("paid_due")
            paid_d = date.fromisoformat(paid) if paid else None
            current = self.cal.next_fire(event, fire_local - timedelta(hours=12), skip_due=paid_d)
            if current is None:
                return {"next": None, "off": True, "skip": True}
            _, due, stage = current
            nxt = self.cal.next_fire(event, after, skip_due=paid_d)
            nxt_local = after_quiet(nxt[0], *quiet) if nxt else None
            return {"next": nxt_local, "due": due, "stage": stage, "last_due": due.date.isoformat()}
        if it["kind"] == "once":
            return {"next": None, "done": True}
        start = _local_start(it, zone)
        nxt = next_occurrence(start, it["rrule"], after)
        shown = nxt
        if nxt and (it["kind"] == "digest" or payload.get("learn")):
            nxt = after_quiet(nxt, *quiet)
            shown = nxt
        return {"next": nxt, "next_shown": shown, "done": nxt is None}

    @staticmethod
    def _ignored(conn, it: dict) -> bool:
        """Повторяющееся напоминание трижды подряд осталось без реакции → пауза с вопросом."""
        if it["kind"] not in ("rrule", "digest") or (it["payload"] or {}).get("demo"):
            return False
        prev = store.last_sent(conn, it["id"])
        streak = it["ignored_streak"] + 1 if prev and prev["action"] is None else 0
        it["ignored_streak"] = streak
        return streak >= AUTOPAUSE_AFTER

    @staticmethod
    def _advance(conn, it: dict, info: dict, zone: str, sent: bool) -> None:
        payload = dict(it["payload"] or {})
        fields: dict = {}
        if info.get("last_due"):
            payload["last_due"] = info["last_due"]
            fields["payload"] = payload
        if info.get("autopause"):
            payload["autopaused"] = True
            fields.update(status="paused", payload=payload, ignored_streak=0)
        elif info.get("off"):
            fields.update(status="off", next_run_at=None)
        elif info.get("next") is None:
            fields.update(status="done", next_run_at=None)
        if "next_run_at" not in fields and not info.get("autopause"):
            fields["next_run_at"] = to_utc(info["next"], zone) if info.get("next") else None
        if sent:
            fields["ignored_streak"] = 0 if info.get("autopause") else it.get("ignored_streak", 0)
            conn.execute("UPDATE app.reminders SET sent_count = sent_count + 1, last_sent_at = now() WHERE id = %s",
                         (it["id"],))
        store.update(conn, it["id"], **fields)
