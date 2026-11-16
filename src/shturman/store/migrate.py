"""Применение SQL-миграций схемы app. Выполняется при старте бота (и API).

Миграции — файлы NNN_*.sql в этом каталоге, применяются по порядку, каждая один раз.
Advisory-lock исключает гонку, если стартуют несколько процессов одновременно.
"""
from __future__ import annotations

import logging
from pathlib import Path

import psycopg

log = logging.getLogger(__name__)
_DIR = Path(__file__).parent / "migrations"
_LOCK_ID = 7_301_2026


def migrate(conn: psycopg.Connection) -> list[str]:
    applied: list[str] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        conn.execute("CREATE SCHEMA IF NOT EXISTS app")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS app.schema_migrations (
                   name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        done = {r[0] if isinstance(r, tuple) else r["name"]
                for r in conn.execute("SELECT name FROM app.schema_migrations").fetchall()}
        for path in sorted(_DIR.glob("*.sql")):
            if path.name in done:
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO app.schema_migrations (name) VALUES (%s)", (path.name,))
            applied.append(path.name)
    for name in applied:
        log.info("миграция применена: %s", name)
    return applied
