"""Доступ к напоминаниям и настройкам проактивности (схема app). Синхронные функции для потоков."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

_FIELDS = {"title", "payload", "rrule", "start_at", "next_run_at", "status", "ignored_streak", "kind"}
_USER_FIELDS = {"timezone", "quiet_start", "quiet_end", "proactive_mode"}


def user_settings(conn: psycopg.Connection, user_id: int) -> dict[str, Any]:
    return conn.execute(
        """SELECT id, channel, external_id, timezone, quiet_start, quiet_end, proactive_mode, blocked_at
           FROM app.users WHERE id = %s""", (user_id,)).fetchone()


def update_user(conn: psycopg.Connection, user_id: int, **fields: Any) -> None:
    fields = {k: v for k, v in fields.items() if k in _USER_FIELDS}
    if not fields:
        return
    sets = ", ".join(f"{k} = %s" for k in fields)
    conn.execute(f"UPDATE app.users SET {sets} WHERE id = %s", (*fields.values(), user_id))


def create(conn: psycopg.Connection, user_id: int, kind: str, title: str, *, start_at: datetime,
           next_run_at: datetime | None, rrule: str | None = None, payload: dict | None = None,
           tax_event_code: str | None = None) -> int:
    params = (user_id, kind, title, Jsonb(payload or {}), rrule, start_at, next_run_at, tax_event_code)
    if kind == "tax":
        sql = """INSERT INTO app.reminders (user_id, kind, title, payload, rrule, start_at, next_run_at, tax_event_code)
                 VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                 ON CONFLICT (user_id, tax_event_code) WHERE kind = 'tax'
                 DO UPDATE SET status = 'active', title = EXCLUDED.title, payload = EXCLUDED.payload,
                               next_run_at = EXCLUDED.next_run_at, ignored_streak = 0, updated_at = now()
                 RETURNING id"""
    elif kind == "digest":
        sql = """INSERT INTO app.reminders (user_id, kind, title, payload, rrule, start_at, next_run_at, tax_event_code)
                 VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                 ON CONFLICT (user_id) WHERE kind = 'digest'
                 DO UPDATE SET status = 'active', title = EXCLUDED.title, rrule = EXCLUDED.rrule,
                               payload = app.reminders.payload || EXCLUDED.payload,
                               start_at = EXCLUDED.start_at, next_run_at = EXCLUDED.next_run_at,
                               ignored_streak = 0, updated_at = now()
                 RETURNING id"""
    else:
        sql = """INSERT INTO app.reminders (user_id, kind, title, payload, rrule, start_at, next_run_at, tax_event_code)
                 VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id"""
    return conn.execute(sql, params).fetchone()["id"]


def get(conn: psycopg.Connection, reminder_id: int, user_id: int | None = None) -> dict[str, Any] | None:
    if user_id is None:
        return conn.execute("SELECT * FROM app.reminders WHERE id = %s", (reminder_id,)).fetchone()
    return conn.execute("SELECT * FROM app.reminders WHERE id = %s AND user_id = %s",
                        (reminder_id, user_id)).fetchone()


def list_for_user(conn: psycopg.Connection, user_id: int, kinds: tuple[str, ...] = ("once", "rrule"),
                  statuses: tuple[str, ...] = ("active", "paused")) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT * FROM app.reminders WHERE user_id = %s AND kind = ANY(%s) AND status = ANY(%s)
           ORDER BY status, next_run_at NULLS LAST, id""", (user_id, list(kinds), list(statuses))).fetchall()


def update(conn: psycopg.Connection, reminder_id: int, **fields: Any) -> None:
    fields = {k: (Jsonb(v) if k == "payload" else v) for k, v in fields.items() if k in _FIELDS}
    if not fields:
        return
    sets = ", ".join(f"{k} = %s" for k in fields)
    conn.execute(f"UPDATE app.reminders SET {sets}, updated_at = now() WHERE id = %s",
                 (*fields.values(), reminder_id))


def delete(conn: psycopg.Connection, reminder_id: int, user_id: int) -> bool:
    return conn.execute("DELETE FROM app.reminders WHERE id = %s AND user_id = %s",
                        (reminder_id, user_id)).rowcount > 0


def set_status_all(conn: psycopg.Connection, user_id: int, status: str, kinds: tuple[str, ...]) -> int:
    return conn.execute(
        """UPDATE app.reminders SET status = %s, updated_at = now()
           WHERE user_id = %s AND kind = ANY(%s) AND status IN ('active', 'paused')""",
        (status, user_id, list(kinds))).rowcount


def tax_codes(conn: psycopg.Connection, user_id: int) -> set[str]:
    rows = conn.execute("""SELECT tax_event_code FROM app.reminders
                           WHERE user_id = %s AND kind = 'tax' AND status = 'active'""", (user_id,)).fetchall()
    return {r["tax_event_code"] for r in rows}


# ── доставка ──────────────────────────────────────────────────────────────
def due(conn: psycopg.Connection, now: datetime, limit: int = 200,
        user_ids: list[int] | None = None) -> list[dict[str, Any]]:
    """Наступившие напоминания. Вызывается внутри транзакции: строки блокируются (SKIP LOCKED),
    поэтому два экземпляра бота не возьмут одно напоминание."""
    return conn.execute(
        """SELECT r.*, u.channel, u.external_id, u.timezone, u.quiet_start, u.quiet_end, u.proactive_mode,
                  u.blocked_at
           FROM app.reminders r JOIN app.users u ON u.id = r.user_id
           WHERE r.status = 'active' AND r.next_run_at <= %s AND (%s::bigint[] IS NULL OR r.user_id = ANY(%s))
           ORDER BY r.user_id, r.next_run_at
           LIMIT %s
           FOR UPDATE OF r SKIP LOCKED""", (now, user_ids, user_ids, limit)).fetchall()


def claim(conn: psycopg.Connection, reminder_id: int, user_id: int, scheduled_at: datetime,
          status: str = "claimed") -> int | None:
    """Ключ идемпотентности — (напоминание, срабатывание): повторная попытка не создаст второй доставки."""
    row = conn.execute(
        """INSERT INTO app.reminder_deliveries (reminder_id, user_id, scheduled_at, status)
           VALUES (%s, %s, %s, %s) ON CONFLICT (reminder_id, scheduled_at) DO NOTHING RETURNING id""",
        (reminder_id, user_id, scheduled_at, status)).fetchone()
    return row["id"] if row else None


def finish_delivery(conn: psycopg.Connection, delivery_ids: list[int], status: str,
                    message_id: int | None = None) -> None:
    conn.execute(
        """UPDATE app.reminder_deliveries SET status = %s, message_id = %s,
                  sent_at = CASE WHEN %s IN ('sent', 'merged') THEN now() ELSE sent_at END
           WHERE id = ANY(%s)""", (status, message_id, status, delivery_ids))


def last_sent(conn: psycopg.Connection, reminder_id: int) -> dict[str, Any] | None:
    return conn.execute(
        """SELECT * FROM app.reminder_deliveries WHERE reminder_id = %s AND status IN ('sent', 'merged')
           ORDER BY scheduled_at DESC LIMIT 1""", (reminder_id,)).fetchone()


def record_action(conn: psycopg.Connection, reminder_id: int, action: str) -> None:
    """Реакция на последнее доставленное напоминание: сбрасывает счётчик игнорирования."""
    conn.execute(
        """UPDATE app.reminder_deliveries SET action = %s, acted_at = now()
           WHERE id = (SELECT id FROM app.reminder_deliveries WHERE reminder_id = %s
                       AND status IN ('sent', 'merged') ORDER BY scheduled_at DESC LIMIT 1)""",
        (action, reminder_id))
    conn.execute("UPDATE app.reminders SET ignored_streak = 0 WHERE id = %s", (reminder_id,))


# Что бот присылает по своей инициативе: дайджест, налоговые сроки, «изучить материал». На это действует
# дневной лимит. Свои напоминания пользователя («напомни в 15:00 …») приходят всегда в назначенное время.
PROACTIVE_SQL = "(r.kind IN ('digest', 'tax') OR coalesce((r.payload->>'learn')::boolean, false))"


def sent_since(conn: psycopg.Connection, user_id: int, since: datetime) -> int:
    """Сколько сообщений по инициативе бота получил пользователь (объединённое — одно сообщение)."""
    row = conn.execute(
        f"""SELECT count(DISTINCT coalesce(d.message_id::text, d.id::text)) AS n
            FROM app.reminder_deliveries d JOIN app.reminders r ON r.id = d.reminder_id
            WHERE d.user_id = %s AND d.status IN ('sent', 'merged') AND d.sent_at >= %s AND {PROACTIVE_SQL}""",
        (user_id, since)).fetchone()
    return int(row["n"])


def retry_later(conn: psycopg.Connection, reminder_ids: list[int], now: datetime,
                max_attempts: int = 3) -> list[int]:
    """Сообщение не ушло из-за сети: срабатывание повторяется через 1, 2, 3 минуты. Возвращает id,
    для которых попытки исчерпаны."""
    exhausted: list[int] = []
    for row in conn.execute("SELECT id, status, payload FROM app.reminders WHERE id = ANY(%s)",
                            (reminder_ids,)).fetchall():
        payload = dict(row["payload"] or {})
        attempt = int(payload.get("send_retry", 0)) + 1
        if attempt > max_attempts or row["status"] == "paused":
            payload.pop("send_retry", None)
            conn.execute("UPDATE app.reminders SET payload = %s WHERE id = %s", (Jsonb(payload), row["id"]))
            exhausted.append(row["id"])
            continue
        payload["send_retry"] = attempt
        conn.execute("""UPDATE app.reminders SET status = 'active', payload = %s, sent_count = greatest(sent_count - 1, 0),
                        next_run_at = %s + make_interval(mins => %s), updated_at = now() WHERE id = %s""",
                     (Jsonb(payload), now, attempt, row["id"]))
    return exhausted


def clear_retry(conn: psycopg.Connection, reminder_ids: list[int]) -> None:
    conn.execute("""UPDATE app.reminders SET payload = payload - 'send_retry'
                    WHERE id = ANY(%s) AND payload ? 'send_retry'""", (reminder_ids,))
