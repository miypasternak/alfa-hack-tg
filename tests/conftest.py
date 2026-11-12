"""Общие фикстуры. Интеграционные тесты требуют базу с восстановленным дампом и построенным
индексом; если базы нет — они пропускаются, модульные тесты работают всегда."""
import os

import pytest

os.environ.setdefault("EMBEDDING_MODEL", "hash")
os.environ["RERANKER_MODEL"] = "none"
os.environ["LLM_PROVIDER"] = "none"


def _connect():
    import psycopg
    from psycopg.rows import dict_row

    from shturman.core.settings import get_settings

    return psycopg.connect(get_settings().env.dsn, row_factory=dict_row, connect_timeout=3, autocommit=True)


@pytest.fixture(scope="session")
def db():
    try:
        conn = _connect()
    except Exception as exc:
        pytest.skip(f"нет подключения к базе: {exc}")
    ready = conn.execute("SELECT to_regclass('kb.chunks') IS NOT NULL AS ok").fetchone()["ok"]
    if not ready:
        conn.close()
        pytest.skip("индекс kb.chunks ещё не построен")
    yield conn
    conn.close()


@pytest.fixture(scope="session")
def pool(db):
    from shturman.core.db import make_pool
    from shturman.store.migrate import migrate

    p = make_pool(max_size=4)
    with p.connection() as conn:
        migrate(conn)
    yield p
    p.close()
