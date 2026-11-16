"""Подключение к PostgreSQL (psycopg 3): одиночные соединения и пул для бота."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .settings import get_settings


@contextmanager
def connect(autocommit: bool = False) -> Iterator[psycopg.Connection]:
    conn = psycopg.connect(get_settings().env.dsn, row_factory=dict_row, autocommit=autocommit)
    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            conn.rollback()
        raise
    finally:
        conn.close()


def make_pool(min_size: int = 1, max_size: int = 8) -> ConnectionPool:
    """Пул соединений. Каждое соединение — autocommit: короткие независимые запросы бота."""
    pool = ConnectionPool(
        get_settings().env.dsn, min_size=min_size, max_size=max_size, open=True,
        kwargs={"row_factory": dict_row, "autocommit": True}, name="shturman",
    )
    pool.wait(timeout=30)
    return pool


def vector_literal(vec) -> str:
    """Вектор в текстовом формате pgvector: '[0.1,0.2,…]'."""
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"
