"""Google-signed sign-in for the few cron endpoints Cloud Scheduler calls.

Every other caller proves itself with ``X-Cron-Secret``, one key that opens
every ``/internal/cron/*`` endpoint. Copying that key into each Cloud Scheduler
job would let anyone who can view a job read it. Instead, Google signs a
short-lived token for a dedicated service account and sends it as
``Authorization: Bearer <token>``. We accept it only when all of these hold:

* Google's published keys verify the signature, and it has not expired;
* it was issued for this server (``CRON_GOOGLE_AUDIENCE``);
* it belongs to the one account in ``CRON_GOOGLE_SERVICE_ACCOUNT``;
* the endpoint is listed in ``GOOGLE_SIGNED_ENDPOINTS``, and the request asks
  for exactly what is listed there: no setting missing, changed or added.

Off until both settings are set. The header key keeps working either way.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import httpx
import jwt
from django.conf import settings
from django.http import HttpRequest

logger = logging.getLogger(__name__)

GOOGLE_KEYS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_CRON_PREFIX = "/internal/cron/"

# Endpoint -> the whole query string of each planned job. Keep in step with
# GOOGLE_JOBS in scripts/sync_cloud_scheduler.py (a test compares). To change a
# setting without a gap, list the old and the new one until the job on Google
# is updated.
GOOGLE_SIGNED_ENDPOINTS: dict[str, tuple[dict[str, str], ...]] = {
    "abuse-usage-watch": ({"dry_run": "false", "notify": "true", "window_hours": "24"},),
    # alert=true would email staff.
    "audit-brand-group-sheet-config": ({},),
    # execute=true would change data.
    "audit-tenant-onboarding": ({"execute": "false", "notify": "true"},),
    "auto-clock-out": ({"grace_minutes": "120", "lookback_hours": "24", "dry_run": "false"},),
    "build-recap-decks": ({"max_decks": "5"},),
    "check-cron-health": (
        {"dry_run": "false", "throttle_hours": "12", "alert_never_seen": "false"},
    ),
    # The same endpoint also creates links and removes sessions.
    "clock-links": ({"action": "sync", "apply": "true"},),
    "export-ld-recaps": (
        {
            "tenant_slug": "ighn-liquid-death",
            "sheet_url": "https://docs.google.com/spreadsheets/d/1P1k5bpGuce_qAeh1qg9kNI4QjzRYLZhHTDm2vnQQKi0/edit",
            "tab": "Spark Recaps",
            "dry_run": "false",
        },
    ),
    "export-ld-summary": (
        {
            "tenant_slug": "ighn-liquid-death",
            "sheet_url": "https://docs.google.com/spreadsheets/d/1P1k5bpGuce_qAeh1qg9kNI4QjzRYLZhHTDm2vnQQKi0/edit",
            "dry_run": "false",
        },
    ),
    "export-recaps-to-sheet": (
        {
            "tenant_slug": "girl-beer",
            "sheet_url": "https://docs.google.com/spreadsheets/d/1gp0N1MOJ98Sx9MtAhwRYCMKQ5qATVfQkgr9zxZSxWgA/edit",
            "dry_run": "false",
        },
    ),
    "generate-brand-insights": ({"dry_run": "false"},),
    "generate-weekly-client-summaries": (
        {"dry_run": "false", "lookback_weeks": "4"},
        {"period": "month", "dry_run": "false"},
    ),
    "geocode-account-map": ({"execute": "true", "limit": "50"},),
    "geocode-events": ({"dry_run": "false", "limit": "100"},),
    "inventory-ops-alerts": ({"dry_run": "false", "days_ahead": "0", "max_weeks": "2.0"},),
    "link-walkin-recaps-to-requests": (
        {"tenant_slug": "famus-energy", "days_back": "45", "apply": "true", "diagnose": "false"},
    ),
    "prebuild-feedback-themes": ({"dry_run": "false", "max_seconds": "400"},),
    "process-pos-feed-drops": ({"limit": "50"},),
    "propose-recap-retailers": ({"dry_run": "false", "days": "120", "limit": "5"},),
    "read-recap-receipts": (
        {"dry_run": "false", "since_days": "45", "limit": "40", "flags": "on"},
    ),
    "read-shelf-photos": ({"limit": "25", "since_days": "45", "max_seconds": "120"},),
    "recap-data-health": ({"all_time": "false", "email": "true"},),
    "reconcile-tracker-rows": ({"apply": "true"},),
    "refresh-product-knowledge": ({"action": "refresh_all", "limit": "5"},),
    "score-recap-photos": ({"since_days": "45", "limit": "40", "max_photos": "15"},),
    "send-client-weekly-digest": ({"dry_run": "false"},),
    "send-document-expiry-reminders": ({"days": "14", "dry_run": "false"},),
    "send-executive-summary": ({"days": "7", "skip_empty": "true", "dry_run": "false"},),
    # force=true would send a month again.
    "send-monthly-executive-snapshots": ({"dry_run": "false", "force": "false"},),
    "send-saved-view-digests": ({"dry_run": "false"},),
    "send-scheduled-client-reports": ({"dry_run": "false"},),
    "send-weekly-buyer-digest": ({"dry_run": "false"},),
    "shift-confirmations": ({"lead_hours": "26", "alert_hours": "4", "dry_run": "false"},),
    # Its steps are the server's own calls (mark_checked in digest/cron_core.py),
    # so none of them is listed here.
    "shift-ops-tick": ({"dry_run": "false"},),
    "sync-sheet-staffing": ({"dry_run": "false"},),
    "tag-consumer-mentions": ({"dry_run": "false", "max_calls": "30", "max_seconds": "240"},),
    "tag-recap-photos": ({"dry_run": "false", "max_calls": "40", "max_seconds": "120"},),
    "walkup-draft-reminders": (
        {"grace_hours": "3", "max_age_hours": "168", "dry_run": "false"},
    ),
    "weekly-mileage-report": ({"dry_run": "false"},),
}

_KEYS_MAX_AGE_S = 3600
_KEYS_TIMEOUT_S = 2.0  # for each step: connecting, then waiting for the answer
# An unknown key id must not turn every bad request into a call to Google.
_KEYS_RETRY_AFTER_S = 60
_keys_lock = threading.Lock()
_keys: dict[str, Any] = {}
_keys_fetched_at = float("-inf")
_keys_tried_at = float("-inf")


class SigningKeysUnavailable(Exception):
    """Google's public keys could not be fetched, so nothing can be verified."""


def _fetch_keys() -> dict[str, Any]:
    # A slow answer blocks this thread, so it must never be the event loop's:
    # async handlers of the endpoints above check the caller in run_offthread.
    response = httpx.get(GOOGLE_KEYS_URL, timeout=_KEYS_TIMEOUT_S)
    response.raise_for_status()
    return {
        key.key_id: key.key
        for key in jwt.PyJWKSet.from_dict(response.json()).keys
        if key.key_id
    }


def _signing_key(key_id: str) -> Any | None:
    global _keys, _keys_fetched_at, _keys_tried_at

    with _keys_lock:
        now = time.monotonic()
        fresh = now - _keys_fetched_at < _KEYS_MAX_AGE_S
        if not (fresh and key_id in _keys) and (
            now - _keys_tried_at >= _KEYS_RETRY_AFTER_S
        ):
            _keys_tried_at = now
            try:
                _keys = _fetch_keys()
                _keys_fetched_at = now
            except Exception as exc:  # noqa: BLE001 — fall back to cached keys
                logger.warning("Google signing keys unavailable: %s", type(exc).__name__)
        if not _keys:
            raise SigningKeysUnavailable
        return _keys.get(key_id)


def _endpoint_allowed(request: HttpRequest) -> bool:
    if not request.path.startswith(_CRON_PREFIX):
        return False
    planned = GOOGLE_SIGNED_ENDPOINTS.get(request.path[len(_CRON_PREFIX) :], ())
    # Lists, so a setting given twice is refused.
    asked = dict(request.GET.lists())
    return any(
        asked == {name: [value] for name, value in settings.items()} for settings in planned
    )


def google_signed(request: HttpRequest) -> bool:
    """True when Google signed this request for the scheduler's account.

    Raises ``SigningKeysUnavailable`` when the token cannot be checked.
    """
    account = (getattr(settings, "CRON_GOOGLE_SERVICE_ACCOUNT", "") or "").strip()
    audience = (getattr(settings, "CRON_GOOGLE_AUDIENCE", "") or "").strip()
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    if not (account and audience and token) or scheme.lower() != "bearer":
        return False
    if not _endpoint_allowed(request):
        logger.warning("Google-signed cron call refused: not a planned job")
        return False
    try:
        key = _signing_key(str(jwt.get_unverified_header(token).get("kid") or ""))
        if key is None:
            logger.warning("Google-signed cron call refused: unknown signing key")
            return False
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=audience,
            leeway=60,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except jwt.PyJWTError as exc:
        logger.warning("Google-signed cron call refused: %s", type(exc).__name__)
        return False
    if (
        claims["iss"] not in GOOGLE_ISSUERS
        or claims.get("email") != account
        or claims.get("email_verified") is not True
    ):
        logger.warning("Google-signed cron call refused: not the scheduler's account")
        return False
    # The jobs also read settings from a posted form, and Google sends none. Read
    # last: a stranger's form with too many fields is an error that staff hear about.
    if request.POST:
        logger.warning("Google-signed cron call refused: settings in a form")
        return False
    return True
