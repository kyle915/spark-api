"""Shared cron auth, error-formatting, and PostgreSQL advisory lock helpers.

Extracted from ``digest.cron_views`` so domain-specific cron modules stay small
and share one constant-time ``X-Cron-Secret`` guard and advisory-lock helper.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
import traceback
from typing import Iterator

from django.conf import settings
from django.http import HttpRequest, JsonResponse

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
    """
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


@contextmanager
def cron_advisory_lock(lock_name: str) -> Iterator[bool]:
    """Acquire a non-blocking PostgreSQL session advisory lock for a cron job.

    Uses ``SELECT pg_try_advisory_lock(hashtext(%s))`` and releases via
    ``SELECT pg_advisory_unlock(hashtext(%s))`` in ``finally``. Yields ``True``
    when this worker holds the lock (or when running on non-PostgreSQL backends
    such as local SQLite unit tests, failing open cleanly) and ``False`` when
    another worker already holds it.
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

    acquired = False
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(hashtext(%s))", [clean_name])
            row = cursor.fetchone()
            acquired = bool(row and row[0])
    except Exception:  # noqa: BLE001 — fail open on transient DB errors
        logger.warning(
            "cron_advisory_lock(%s) acquire failed — failing open",
            clean_name,
            exc_info=True,
        )
        yield True
        return

    if not acquired:
        logger.info("cron_advisory_lock(%s) already held — skipping run", clean_name)
        yield False
        return

    try:
        yield True
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", [clean_name])
        except Exception:  # noqa: BLE001 — session drop releases advisory lock anyway
            logger.debug(
                "cron_advisory_lock(%s) unlock failed (session likely closed)",
                clean_name,
                exc_info=True,
            )

