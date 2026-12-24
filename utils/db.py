"""Helpers for running ORM / DB work off the async event loop safely.

``sync_to_async(fn, thread_sensitive=False)`` runs ``fn`` in a pooled worker
thread. Django database connections are thread-local, and that pool thread
holds its connection across many requests — but Django's per-request
connection cleanup (``close_old_connections`` on the ``request_started`` /
``request_finished`` signals) only fires on the main request thread and never
reaches the pool thread. So a connection the database later closes (a Cloud SQL
idle timeout, a proxy recycle) is reused on the next call and raises
``the connection is closed`` / ``InterfaceError: connection already closed``.

The same trap hits ``thread_sensitive=True`` (asgiref's shared single-thread
executor): gqlauth's JWT middleware and many resolvers run there under ASGI,
and that immortal thread also never sees request-boundary cleanup. See
``utils.jwt_middleware`` and ``ambassadors.push._db_sync``.

This is also why ``close_old_connections()`` alone isn't enough here: with
``CONN_HEALTH_CHECKS`` the per-connection ``health_check_done`` flag is reset by
the request-started signal, which never fires in the pool / executor thread —
so a stale connection can skip its health check and be reused regardless.

:func:`fresh_db_connection` wraps such a callable to **close the thread's
connection before and after** it runs. Django reopens lazily on the next query,
so the wrapped function always gets a healthy connection and never leaks a
stale one back into the pool. Only the off-loop pool threads are affected; the
main request path keeps its ``CONN_MAX_AGE`` pooling untouched.
"""

from __future__ import annotations

import logging
import os
from functools import wraps
from typing import Any, Callable, TypeVar

from django.db import InterfaceError, OperationalError, connection, connections

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def close_thread_connections() -> None:
    """Close every Django DB connection held by the CURRENT thread.

    Use before ORM work on asgiref executor / pool threads that miss
    Django's request_started/request_finished cleanup. Closing must never
    raise into the caller.
    """
    for conn in connections.all(initialized_only=True):
        try:
            conn.close()
        except Exception:
            logger.debug("Failed closing worker-thread DB connection", exc_info=True)


def write_through_a_drop(write: Callable[..., _T], **values: Any) -> _T:
    """Run one small write, and once more on a new connection if this one died.

    For a write that follows a slow call to another service: the database may
    have closed the connection meanwhile. It must be safe to run twice.
    """
    try:
        return write(**values)
    except (InterfaceError, OperationalError):
        if connection.in_atomic_block:
            raise
        connection.close()
        return write(**values)


def fresh_db_connection(fn: Callable[..., _T]) -> Callable[..., _T]:
    """Wrap a sync DB callable so it always runs on a fresh connection.

    Intended for callables handed to ``sync_to_async(..., thread_sensitive=False)``.
    The wrapped callable must fully materialize its result before returning
    (don't return an unevaluated QuerySet — the connection is closed on the way
    out).
    """

    @wraps(fn)
    def _wrapped(*args, **kwargs) -> _T:
        # Drop any stale connection this pooled thread inherited from a prior
        # call; the next ORM access opens a fresh one.
        close_thread_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            # Don't leak a connection back into the pool thread.
            close_thread_connections()

    return _wrapped


async def run_offthread(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Run sync DB/CPU/IO work in a pooled worker thread with clean DB lifecycle.

    Falls back to ``thread_sensitive=True`` on SQLite or inside an atomic block
    so Django ``TestCase`` savepoints remain visible in tests.
    """
    from asgiref.sync import sync_to_async

    if (
        "PYTEST_CURRENT_TEST" in os.environ
        or connection.vendor == "sqlite"
        or connection.in_atomic_block
    ):
        return await sync_to_async(fn, thread_sensitive=True)(*args, **kwargs)
    return await sync_to_async(fresh_db_connection(fn), thread_sensitive=False)(
        *args, **kwargs
    )
