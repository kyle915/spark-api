"""Shared cron auth, error-formatting, and PostgreSQL advisory lock helpers.

Extracted from ``digest.cron_views`` so domain-specific cron modules stay small
and share one constant-time ``X-Cron-Secret`` guard and advisory-lock helper.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import logging
import threading
import traceback
from typing import Any, Iterator

import psycopg
from django.conf import settings
from django.http import HttpRequest, JsonResponse

from digest.cron_google_auth import SigningKeysUnavailable, google_signed

logger = logging.getLogger(__name__)

def _concise_exc(exc: BaseException) -> dict[str, str]:
    """Concise, log-safe error detail for a cron command that itself crashed:
    exception type + message + the LAST traceback frame (file:line in func).
    Returned in the JSON response so a re-run surfaces the real cause in the
    GitHub Actions log even without Cloud Run / GCP access. Deliberately does
    NOT include the full traceback or any env/secret."""
    message = " ".join(str(exc).split())
    if len(message) > 500:
        message = message[:497] + "..."
    frame = ""
    tb = exc.__traceback__
    if tb is not None:
        last = traceback.extract_tb(tb)[-1]
        frame = f"{last.filename.split('/')[-1]}:{last.lineno} in {last.name}"
    return {
        "type": type(exc).__name__,
        "message": message,
        "frame": frame,
    }


def _check_secret(request: HttpRequest) -> JsonResponse | None:
    """Return a JsonResponse (401/503) if the request fails secret
    validation; None when the caller may proceed.

    The header key opens every endpoint. A request without it may instead
    carry Google's signature, for the endpoints Cloud Scheduler calls.
    """
    if "X-Cron-Secret" not in request.headers:
        try:
            if google_signed(request):
                return None
        except SigningKeysUnavailable:
            return JsonResponse(
                {"ok": False, "error": "google-signing-keys-unavailable"},
                status=503,
            )
    expected = getattr(settings, "INTERNAL_CRON_SECRET", None)
    if not expected:
        # Fail closed if the env var isn't set: better to alert via a
        # 503 than to ship an endpoint that runs jobs for anyone.
        logger.error(
            "INTERNAL_CRON_SECRET is not configured — refusing cron call."
        )
        return JsonResponse(
            {"ok": False, "error": "internal-cron-secret-not-configured"},
            status=503,
        )
    provided = request.headers.get("X-Cron-Secret", "")
    # Constant-time compare to dodge timing-side-channel attacks.
    import hmac as _hmac
    if not _hmac.compare_digest(str(provided), str(expected)):
        return JsonResponse(
            {"ok": False, "error": "unauthorized"}, status=401
        )
    return None


# (lock, thread, asyncio task or None) for every run in this process that holds
# its job. Several jobs take the same lock again further down (the endpoint, then
# the function that does the work); this is how that second take is recognised.
_own_runs: set[tuple[str, int, asyncio.Task[Any] | None]] = set()


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # plain sync code: no event loop on this thread
        return None


def _open_guard(clean_name: str) -> psycopg.Connection[Any]:
    """Open a connection that belongs to one guard and that Django never sees.

    Postgres drops a session lock when its connection closes, and Django's own
    connections close all the time: with ``CONN_MAX_AGE=0`` the AI spend
    tracking and ``utils.db`` close the current one in the middle of a job.
    """
    from django.db import connection

    params = connection.get_connection_params()
    # Shows in pg_stat_activity which job holds what.
    params["application_name"] = clean_name[:63]
    return psycopg.connect(**params, autocommit=True)


def _release_guard(guard: psycopg.Connection[Any], clean_name: str) -> None:
    """Unlock, then close. Never raises, and always closes."""
    held = False
    try:
        # Closing alone would free the lock only once Postgres notices.
        row = guard.execute(
            "SELECT pg_advisory_unlock(hashtext(%s))", [clean_name]
        ).fetchone()
        held = bool(row and row[0])
    except Exception:  # noqa: BLE001 — a dropped connection has already unlocked
        logger.debug("cron_advisory_lock(%s) unlock failed", clean_name, exc_info=True)
    finally:
        guard.close()
    if not held:
        logger.warning(
            "cron_advisory_lock(%s) was lost during the run — another run may "
            "have overlapped it",
            clean_name,
        )


@contextmanager
def cron_advisory_lock(lock_name: str) -> Iterator[bool]:
    """Let one run of a cron job work at a time, across all servers.

    Yields ``True`` when this run may work and ``False``, without waiting, when
    another run holds the job. The guard is a PostgreSQL session advisory lock
    on a connection of its own, so nothing the job does to its database
    connections or transactions can end it. The connection closes when the
    block ends, however it ends, and Postgres frees the lock itself if the
    process dies.

    Take it on the thread that does the work, as the endpoints do inside
    ``run_offthread``. A caller that hangs up cannot stop that thread, so the
    job stays guarded until the work is really over. Taking the same lock again
    on that thread is part of the same run and yields ``True``.

    Yields ``True`` without a guard on other databases (local SQLite tests) and
    when the guard's connection cannot be opened.
    """
    from django.db import connection

    clean_name = f"spark:cron:{(lock_name or '').strip()}"
    if getattr(connection, "vendor", "") != "postgresql":
        yield True
        return

    ensure = getattr(connection, "ensure_connection", None)
    if getattr(ensure, "__name__", "") == "_blocking_wrapper":
        yield True
        return

    thread, task = threading.get_ident(), _current_task()
    run = (clean_name, thread, task)
    # Sync code that holds the job owns its whole thread, event loops included.
    if run in _own_runs or (clean_name, thread, None) in _own_runs:
        yield True
        return

    guard: psycopg.Connection[Any] | None = None
    acquired = True
    try:
        try:
            guard = _open_guard(clean_name)
            row = guard.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))", [clean_name]
            ).fetchone()
            acquired = bool(row and row[0])
        except Exception:  # noqa: BLE001 — fail open on transient DB errors
            logger.warning(
                "cron_advisory_lock(%s) acquire failed — failing open",
                clean_name,
                exc_info=True,
            )
            if guard is not None:
                guard.close()
                guard = None

        if acquired:
            _own_runs.add(run)
        else:
            logger.info("cron_advisory_lock(%s) already held — skipping run", clean_name)
            if guard is not None:
                guard.close()
                guard = None
        yield acquired
    finally:
        _own_runs.discard(run)
        if guard is not None:
            _release_guard(guard, clean_name)
