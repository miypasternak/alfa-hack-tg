"""Ссылки с учётом переходов: url в ответе заменяется на {стенд}/r/<token>, переход записывается и сразу
перенаправляется на страницу платформы. Работает, только если задан PUBLIC_BASE_URL и запущен веб-сервер."""
from __future__ import annotations

import secrets
from typing import Any

import psycopg

from ..dialog.blocks import Answer


def _token() -> str:
    return secrets.token_urlsafe(6)


def track_answer(conn: psycopg.Connection, user_id: int, answer: Answer, base_url: str) -> int:
    base = base_url.rstrip("/")
    rows: list[tuple[Any, ...]] = []

    def wrap(url: str | None, kind: str, item_uid: str | None = None, slot: str | None = None) -> str | None:
        if not url or url.startswith(base):
            return url
        token = _token()
        rows.append((token, user_id, answer.message_id, url, item_uid, kind, slot))
        return f"{base}/r/{token}"

    for s in answer.sources:
        s.url = wrap(s.url, "source", s.item_uid)
    for m in answer.materials:
        m.url = wrap(m.url, "material", m.item_uid, m.slot or None)
    for step in answer.plan:
        step["url"] = wrap(step.get("url"), "plan", step.get("item_uid") or step.get("uid"))
    for link in answer.links:
        link["url"] = wrap(link.get("url"), "official")
    for row in answer.buttons:
        for b in row:
            if b.url:
                b.url = wrap(b.url, "button")
    if rows:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO app.links (token, user_id, message_id, url, item_uid, kind, slot)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""", rows)
    return len(rows)


def resolve_click(conn: psycopg.Connection, token: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM app.links WHERE token = %s", (token,)).fetchone()
    if not row:
        return None
    conn.execute("INSERT INTO app.clicks (token) VALUES (%s)", (token,))
    conn.execute("INSERT INTO app.events (user_id, name, props) VALUES (%s, 'rec_click', %s)",
                 (row["user_id"], psycopg.types.json.Jsonb({
                     "kind": row["kind"], "slot": row["slot"], "item_uid": row["item_uid"],
                     "message_id": row["message_id"]})))
    return row
