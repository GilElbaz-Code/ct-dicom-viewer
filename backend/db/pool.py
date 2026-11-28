"""One connection pool per process, opened on first use."""

import threading

from psycopg import Connection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

from core.config import settings

_pool: ConnectionPool[Connection[DictRow]] | None = None
_lock = threading.Lock()  # concurrent first requests must build one pool, not one each


def pool() -> ConnectionPool[Connection[DictRow]]:
    global _pool
    if _pool is None:
        with _lock:
            if _pool is None:
                # dict_row: every query returns plain dicts, which the API turns into Pydantic models.
                _pool = ConnectionPool(
                    conninfo=settings.database_url,
                    connection_class=Connection[DictRow],
                    kwargs={
                        "row_factory": dict_row,
                        "options": f"-c statement_timeout={settings.statement_timeout_ms} "
                        f"-c lock_timeout={settings.lock_timeout_ms}",
                    },
                    check=ConnectionPool[
                        Connection[DictRow]
                    ].check_connection,  # tested before use: survives a DB restart
                    min_size=1,
                    max_size=settings.pool_size,
                    timeout=settings.pool_wait_seconds,
                    open=True,
                )
    return _pool


def close_pool() -> None:
    """Close an existing pool without creating an unused one during shutdown."""
    global _pool
    with _lock:
        if _pool is not None:
            _pool.close()
            _pool = None
