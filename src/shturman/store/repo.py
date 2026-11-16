"""Доступ к данным помощника (схема app). Синхронные функции: вызываются из потоков."""
from __future__ import annotations

import json
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


def get_or_create_user(conn: psycopg.Connection, channel: str, external_id: str,
                       source_payload: str | None = None) -> tuple[int, bool]:
    row = conn.execute(
        """INSERT INTO app.users (channel, external_id, source_payload) VALUES (%s, %s, %s)
           ON CONFLICT (channel, external_id) DO UPDATE SET last_seen_at = now(), blocked_at = NULL
           RETURNING id, (xmax = 0) AS created""",
        (channel, str(external_id), source_payload),
    ).fetchone()
    return row["id"], row["created"]


def mark_blocked(conn: psycopg.Connection, user_id: int) -> None:
    conn.execute("UPDATE app.users SET blocked_at = now() WHERE id = %s", (user_id,))


def delete_user(conn: psycopg.Connection, user_id: int) -> None:
    """Каскадно удаляет профиль, историю, заявки, оценки и события."""
    conn.execute("DELETE FROM app.users WHERE id = %s", (user_id,))


# ── профиль ────────────────────────────────────────────────────────────────
def load_profile(conn: psycopg.Connection, user_id: int) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT slot, value, source, confidence FROM app.profile_slots WHERE user_id = %s", (user_id,)
    ).fetchall()
    return {r["slot"]: {"value": r["value"], "source": r["source"], "confidence": r["confidence"]} for r in rows}


def save_slot(conn: psycopg.Connection, user_id: int, slot: str, value: str, source: str,
              confidence: float = 1.0) -> None:
    conn.execute(
        """INSERT INTO app.profile_slots (user_id, slot, value, source, confidence) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (user_id, slot) DO UPDATE SET value = EXCLUDED.value, source = EXCLUDED.source,
               confidence = EXCLUDED.confidence, updated_at = now()""",
        (user_id, slot, value, source, confidence),
    )


def delete_slot(conn: psycopg.Connection, user_id: int, slot: str) -> None:
    conn.execute("DELETE FROM app.profile_slots WHERE user_id = %s AND slot = %s", (user_id, slot))


# ── сессия ─────────────────────────────────────────────────────────────────
def load_session(conn: psycopg.Connection, user_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT state FROM app.sessions WHERE user_id = %s", (user_id,)).fetchone()
    return dict(row["state"]) if row else {}


def save_session(conn: psycopg.Connection, user_id: int, state: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO app.sessions (user_id, state) VALUES (%s, %s)
           ON CONFLICT (user_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()""",
        (user_id, Jsonb(state)),
    )


# ── сообщения, заявки, пробелы, оценки, события ───────────────────────────
def add_message(conn: psycopg.Connection, user_id: int, role: str, text: str, kind: str | None = None,
                trace: dict | None = None) -> int:
    row = conn.execute(
        "INSERT INTO app.messages (user_id, role, kind, text, trace) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (user_id, role, kind, text, Jsonb(json.loads(json.dumps(trace, default=str))) if trace else None),
    ).fetchone()
    return row["id"]


def recent_dialog(conn: psycopg.Connection, user_id: int, limit: int = 6, minutes: int = 30) -> list[dict]:
    rows = conn.execute(
        """SELECT role, kind, text FROM app.messages
           WHERE user_id = %s AND created_at > now() - make_interval(mins => %s)
           ORDER BY id DESC LIMIT %s""",
        (user_id, minutes, limit),
    ).fetchall()
    return list(reversed(rows))


def add_lead(conn: psycopg.Connection, user_id: int, question: str, profile: dict, kind: str = "expert") -> int:
    row = conn.execute(
        "INSERT INTO app.leads (user_id, kind, question, profile) VALUES (%s, %s, %s, %s) RETURNING id",
        (user_id, kind, question, Jsonb(profile)),
    ).fetchone()
    return row["id"]


def add_gap(conn: psycopg.Connection, user_id: int | None, query: str, topics: list[str]) -> None:
    conn.execute("INSERT INTO app.kb_gaps (user_id, query, nearest_topics) VALUES (%s, %s, %s)",
                 (user_id, query, topics))


def add_feedback(conn: psycopg.Connection, user_id: int, message_id: int | None, value: int,
                 reason: str | None = None) -> None:
    conn.execute("INSERT INTO app.feedback (message_id, user_id, value, reason) VALUES (%s, %s, %s, %s)",
                 (message_id, user_id, value, reason))


def add_event(conn: psycopg.Connection, user_id: int | None, name: str, props: dict | None = None) -> None:
    conn.execute("INSERT INTO app.events (user_id, name, props) VALUES (%s, %s, %s)",
                 (user_id, name, Jsonb(props or {})))


# ── учебный маршрут ────────────────────────────────────────────────────────
def load_plan(conn: psycopg.Connection, user_id: int) -> dict | None:
    row = conn.execute("SELECT topic, steps FROM app.learning_plans WHERE user_id = %s", (user_id,)).fetchone()
    return {"topic": row["topic"], "steps": list(row["steps"])} if row else None


def save_plan(conn: psycopg.Connection, user_id: int, topic: str, steps: list[dict]) -> None:
    conn.execute(
        """INSERT INTO app.learning_plans (user_id, topic, steps) VALUES (%s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET topic = EXCLUDED.topic, steps = EXCLUDED.steps, updated_at = now()""",
        (user_id, topic, Jsonb(steps)),
    )
