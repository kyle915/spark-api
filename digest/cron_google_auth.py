"""Google-signed sign-in for the few cron endpoints Cloud Scheduler calls.

Every other caller proves itself with ``X-Cron-Secret``, one key that opens
every ``/internal/cron/*`` endpoint. Copying that key into each Cloud Scheduler
job would let anyone who can view a job read it. Instead, Google signs a
short-lived token for a dedicated service account and sends it as
``Authorization: Bearer <token>``. We accept it only when all of these hold:

* Google's published keys verify the signature, and it has not expired;
* it was issued for this server (``CRON_GOOGLE_AUDIENCE``);
* it belongs to the one account in ``CRON_GOOGLE_SERVICE_ACCOUNT``;
* the endpoint is listed in ``GOOGLE_SIGNED_ENDPOINTS``.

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

# Endpoint -> query parameters that must have exactly these values. Keep in
# step with GOOGLE_JOBS in scripts/sync_cloud_scheduler.py (a test compares).
GOOGLE_SIGNED_ENDPOINTS: dict[str, dict[str, str]] = {
    "auto-clock-out": {},
    "build-recap-decks": {},
    # The same endpoint also creates links and removes sessions.
    "clock-links": {"action": "sync"},
    "process-pos-feed-drops": {},
    "read-recap-receipts": {},
    "reconcile-tracker-rows": {},
    "sync-sheet-staffing": {},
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
    required = GOOGLE_SIGNED_ENDPOINTS.get(request.path[len(_CRON_PREFIX) :])
    if required is None:
        return False
    return all(request.GET.get(name) == value for name, value in required.items())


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
        logger.warning("Google-signed cron call refused: endpoint not on the list")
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
        claims["iss"] in GOOGLE_ISSUERS
        and claims.get("email") == account
        and claims.get("email_verified") is True
    ):
        return True
    logger.warning("Google-signed cron call refused: not the scheduler's account")
    return False
