"""Подключение к PostgreSQL (psycopg 3)."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row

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


def vector_literal(vec) -> str:
    """Вектор в текстовом формате pgvector: '[0.1,0.2,…]'."""
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"
