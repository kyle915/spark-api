"""Shared cron auth, error-formatting, and PostgreSQL advisory lock helpers.

Extracted from ``digest.cron_views`` so domain-specific cron modules stay small
and share one constant-time ``X-Cron-Secret`` guard and advisory-lock helper.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import logging
import threading
import traceback
from typing import Any, Iterator

import psycopg
from django.conf import settings
from django.http import HttpRequest, HttpResponseBase, JsonResponse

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


# Known to this process only, and kept as an attribute of the request object. A
# caller sends an address, headers and a body, and none of them become one.
_CHECKED = object()


def mark_checked(request: HttpRequest) -> None:
    """Note that this request may run jobs.

    ``_check_secret`` does it for a caller it lets in. The server does it for a
    request it made itself, when one job runs other jobs' endpoints as its
    steps: its own caller was checked, and Google's signature opens that one
    address, not each step's.
    """
    setattr(request, "_cron_caller", _CHECKED)


def _check_secret(request: HttpRequest) -> JsonResponse | None:
    """Return a JsonResponse (401/503) if the request fails secret
    validation; None when the caller may proceed.

    The header key opens every endpoint. A request without it may instead
    carry Google's signature, for the endpoints Cloud Scheduler calls.
    """
    if getattr(request, "_cron_caller", None) is _CHECKED:
        return None
    if "X-Cron-Secret" not in request.headers:
        try:
            if google_signed(request):
                mark_checked(request)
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
    # As bytes: compare_digest raises on text with letters outside ASCII.
    if not _hmac.compare_digest(str(provided).encode(), str(expected).encode()):
        return JsonResponse(
            {"ok": False, "error": "unauthorized"}, status=401
        )
    mark_checked(request)
    return None


def locked_answer() -> JsonResponse:
    """For a job that emails or texts people and found another run at work. Not
    a success: the caller tries again, or shows that nothing was done."""
    return JsonResponse({"ok": False, "skipped": "locked"}, status=409)


# Calls that only look something up, on an endpoint that also runs a job.
_LOOK_UPS = ("list", "status", "suggest-links")


def job_ran(request: HttpRequest, response: HttpResponseBase) -> bool:
    """Whether this counts as the job's last run, for the health check.

    Not for a caller that no check let in, whatever it was answered: anybody can
    send OPTIONS and get a 200, or make an endpoint fail. Not for a GET (most
    only answer that they are there), a look-up, settings that were refused, a
    practice run (asked for, or because the caller left out the setting that
    makes it real), or a run that stood down.
    """
    if getattr(request, "_cron_caller", None) is not _CHECKED or request.method != "POST":
        return False

    def asked(name: str) -> str:
        return (request.GET.get(name) or request.POST.get(name) or "").strip().lower()

    def switched_on(name: str) -> bool:
        return asked(name) in ("1", "true", "yes", "on")

    if (
        switched_on("dry_run")
        or asked("action") in _LOOK_UPS
        or asked("find_merchant")
        or response.status_code == 400
    ):
        return False
    try:
        answer = json.loads(getattr(response, "content", b""))
    except ValueError:
        return True
    if not isinstance(answer, dict):
        return True
    if answer.get("skipped") == "locked":
        return False
    if switched_on("apply") or switched_on("execute"):
        return True  # also when a setting on the server holds the changes back
    if answer.get("dry_run") is True:
        return False
    # The brand set-up check changes nothing, and emails staff what it found.
    return switched_on("notify") or all(
        answer.get(name) is not False for name in ("apply", "applied", "executed")
    )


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
def cron_advisory_lock(lock_name: str, *, needed: bool = True) -> Iterator[bool]:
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

    Yields ``True`` without a guard when it is not ``needed`` (a dry run, or a
    run for one brand of a job that writes down each message: neither may make
    the scheduled run stand down), on other databases (local SQLite tests) and
    when the guard's connection cannot be opened.
    """
    from django.db import connection

    if not needed:
        yield True
        return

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
