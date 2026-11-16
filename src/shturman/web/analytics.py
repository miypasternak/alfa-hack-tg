"""Продуктовая аналитика для вкладки «Аналитика»: только агрегаты, без персональных данных.

Воронка «вопрос → ответ → подборка → переход», CTR рекомендаций по ступеням, оценки, заявки эксперту,
вопросы без ответа (сигнал редакции), напоминания и скорость ответа.
"""
from __future__ import annotations

from typing import Any

import psycopg

KINDS = ["answer", "partial", "clarify", "not_found", "offtopic", "degraded", "guarded"]


def _one(conn: psycopg.Connection, sql: str, params: tuple = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    return list(row.values())[0] if row else None


def collect(conn: psycopg.Connection, days: int = 30) -> dict[str, Any]:
    since = f"now() - interval '{int(days)} days'"
    out: dict[str, Any] = {"days": days}

    out["users"] = _one(conn, f"""SELECT count(DISTINCT user_id) FROM app.messages
                                  WHERE role = 'user' AND created_at > {since}""") or 0
    out["channels"] = {r["channel"]: r["n"] for r in conn.execute(f"""
        SELECT u.channel, count(DISTINCT m.user_id) AS n FROM app.messages m JOIN app.users u ON u.id = m.user_id
        WHERE m.role = 'user' AND m.created_at > {since} AND u.channel IN ('telegram', 'web')
        GROUP BY 1""").fetchall()}
    out["questions"] = _one(conn, f"""SELECT count(*) FROM app.messages
                                      WHERE role = 'user' AND kind = 'question' AND created_at > {since}""") or 0
    out["answers"] = {r["kind"]: r["n"] for r in conn.execute(f"""
        SELECT kind, count(*) AS n FROM app.messages
        WHERE role = 'assistant' AND kind = ANY(%s) AND created_at > {since} GROUP BY 1""", (KINDS,)).fetchall()}
    lat = conn.execute(f"""
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY (trace->>'total_ms')::float) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY (trace->>'total_ms')::float) AS p95
        FROM app.messages WHERE role = 'assistant' AND kind IN ('answer', 'partial')
          AND trace ? 'total_ms' AND created_at > {since}""").fetchone()
    out["latency_ms"] = {"p50": round(lat["p50"] or 0), "p95": round(lat["p95"] or 0)}

    # подборки и переходы
    shown = {r["slot"]: r["n"] for r in conn.execute(f"""
        SELECT item->>'slot' AS slot, count(*) AS n
        FROM app.events e, jsonb_array_elements(e.props->'items') item
        WHERE e.name = 'reco_shown' AND e.ts > {since} GROUP BY 1""").fetchall()}
    clicks = conn.execute(f"""
        SELECT props->>'kind' AS kind, coalesce(props->>'slot', '') AS slot, count(*) AS n,
               count(DISTINCT user_id) AS users
        FROM app.events WHERE name = 'rec_click' AND ts > {since} GROUP BY 1, 2""").fetchall()
    by_slot = {r["slot"]: r["n"] for r in clicks if r["kind"] == "material"}
    names = {"now": "Сейчас: шаблон или калькулятор", "next": "Дальше: бесплатный курс", "system": "Системно: платное"}
    out["ctr"] = [{"slot": s, "title": names[s], "shown": shown.get(s, 0), "clicks": by_slot.get(s, 0),
                   "ctr": round(by_slot.get(s, 0) / shown[s], 3) if shown.get(s) else None}
                  for s in ("now", "next", "system")]
    source_clicks = sum(r["n"] for r in clicks if r["kind"] == "source")
    answers_with_sources = (out["answers"].get("answer", 0) + out["answers"].get("partial", 0))
    out["source_ctr"] = round(source_clicks / answers_with_sources, 3) if answers_with_sources else None
    out["clicks_total"] = sum(r["n"] for r in clicks)

    with_recs = _one(conn, f"""SELECT count(DISTINCT user_id) FROM app.events
                               WHERE name = 'reco_shown' AND ts > {since}""") or 0
    clicked = _one(conn, f"""SELECT count(DISTINCT user_id) FROM app.events
                             WHERE name = 'rec_click' AND ts > {since}""") or 0
    answered = _one(conn, f"""SELECT count(DISTINCT user_id) FROM app.messages
                              WHERE role = 'assistant' AND kind IN ('answer', 'partial') AND created_at > {since}""") or 0
    out["funnel"] = [
        {"step": "Задали вопрос", "users": out["users"]},
        {"step": "Получили ответ по материалам", "users": answered},
        {"step": "Увидели подборку", "users": with_recs},
        {"step": "Перешли на платформу", "users": clicked},
    ]

    fb = conn.execute(f"""SELECT count(*) FILTER (WHERE value > 0) AS up, count(*) FILTER (WHERE value < 0) AS down
                          FROM app.feedback WHERE created_at > {since}""").fetchone()
    out["feedback"] = {"up": fb["up"], "down": fb["down"]}
    out["reasons"] = [{"reason": r["reason"], "n": r["n"]} for r in conn.execute(f"""
        SELECT reason, count(*) AS n FROM app.feedback WHERE value < 0 AND reason IS NOT NULL AND created_at > {since}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 5""").fetchall()]

    out["paid"] = {
        "shown": _one(conn, f"SELECT count(*) FROM app.events WHERE name = 'paid_slot_shown' AND ts > {since}") or 0,
        "declined": _one(conn, f"SELECT count(*) FROM app.events WHERE name = 'paid_declined' AND ts > {since}") or 0,
    }
    out["leads"] = {
        "total": _one(conn, f"SELECT count(*) FROM app.leads WHERE created_at > {since}") or 0,
        "recent": [r["question"] for r in conn.execute(f"""
            SELECT question FROM app.leads WHERE created_at > {since} ORDER BY created_at DESC LIMIT 5""").fetchall()],
    }
    out["gaps"] = [{"query": r["q"], "n": r["n"], "topics": r["topics"] or []} for r in conn.execute(f"""
        SELECT min(query) AS q, count(*) AS n, (array_agg(nearest_topics ORDER BY created_at DESC))[1] AS topics
        FROM app.kb_gaps WHERE created_at > {since}
        GROUP BY lower(regexp_replace(query, '[^а-яёa-z0-9 ]', '', 'gi'))
        ORDER BY count(*) DESC, max(created_at) DESC LIMIT 8""").fetchall()]

    out["reminders"] = {
        "active": _one(conn, """SELECT count(*) FROM app.reminders WHERE status = 'active' AND kind IN ('once', 'rrule')""") or 0,
        "tax_users": _one(conn, """SELECT count(DISTINCT user_id) FROM app.reminders WHERE kind = 'tax' AND status = 'active'""") or 0,
        "digest_users": _one(conn, """SELECT count(*) FROM app.reminders WHERE kind = 'digest' AND status = 'active'""") or 0,
        "sent": _one(conn, f"SELECT count(*) FROM app.events WHERE name = 'reminder_sent' AND ts > {since}") or 0,
        "disabled": _one(conn, f"SELECT count(*) FROM app.events WHERE name = 'reminder_disabled' AND ts > {since}") or 0,
    }
    out["daily"] = [{"day": r["d"].isoformat(), "questions": r["n"]} for r in conn.execute(f"""
        SELECT date_trunc('day', created_at)::date AS d, count(*) AS n FROM app.messages
        WHERE role = 'user' AND kind = 'question' AND created_at > {since} GROUP BY 1 ORDER BY 1""").fetchall()]
    return out
