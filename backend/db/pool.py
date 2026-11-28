"""One connection pool per process, opened on first use."""

import os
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
                    check=ConnectionPool.check_connection,  # tested before use, so a database restart is survived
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


def _forget_parent_pool() -> None:
    """In a forked child: drop the parent's pool without closing it, and replace a lock the parent may have held."""
    global _pool, _lock
    _pool = None
    _lock = threading.Lock()


# The RQ worker forks a child process per job. A pool created in the parent (its failure callback runs there)
# must not be shared with the child: the child opens its own. psycopg never closes a parent's connection in a child.
if hasattr(os, "register_at_fork"):  # not on Windows, where nothing forks
    os.register_at_fork(after_in_child=_forget_parent_pool)
