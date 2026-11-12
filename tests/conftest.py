"""Общие фикстуры. Интеграционные тесты требуют базу с восстановленным дампом и построенным
индексом; если базы нет — они пропускаются, модульные тесты работают всегда."""
import os

import pytest

os.environ.setdefault("EMBEDDING_MODEL", "hash")
os.environ.setdefault("RERANKER_MODEL", "none")


@pytest.fixture(scope="session")
def db():
    import psycopg
    from psycopg.rows import dict_row

    from shturman.core.settings import get_settings

    try:
        conn = psycopg.connect(get_settings().env.dsn, row_factory=dict_row, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"нет подключения к базе: {exc}")
    ready = conn.execute("SELECT to_regclass('kb.chunks') IS NOT NULL AS ok").fetchone()["ok"]
    if not ready:
        conn.close()
        pytest.skip("индекс kb.chunks ещё не построен")
    yield conn
    conn.close()
