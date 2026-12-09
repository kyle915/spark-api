"""Resend webhook receiver for bounce and spam-complaint auto-suppression.

Mounted at ``POST /api/webhooks/resend``. Authenticates every request with
Svix HMAC-SHA256 signatures (``svix-id``, ``svix-timestamp``,
``svix-signature``) against ``RESEND_WEBHOOK_SECRET`` and fails closed
(HTTP 403) when the secret is unset, headers are missing, the timestamp is
outside ±300 seconds, or no ``v1,<base64>`` signature matches.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any

from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from utils.email_suppression import (
    EVENT_BOUNCED,
    EVENT_COMPLAINED,
    record_email_suppression,
)

logger = logging.getLogger(__name__)

SVIX_TOLERANCE_SECONDS = 300
_HANDLED_EVENTS = frozenset({EVENT_BOUNCED, EVENT_COMPLAINED})


def _get_webhook_secret() -> str:
    return (
        getattr(settings, "RESEND_WEBHOOK_SECRET", "")
        or os.environ.get("RESEND_WEBHOOK_SECRET", "")
    ).strip()


def _decode_svix_secret(secret: str) -> bytes | None:
    if not secret:
        return None
    if secret.startswith("whsec_"):
        encoded = secret[len("whsec_") :]
        if not encoded:
            return None
        try:
            return base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return None
    return secret.encode("utf-8")


def verify_svix_signature(
    *,
    raw_body: bytes,
    svix_id: str | None,
    svix_timestamp: str | None,
    svix_signature: str | None,
    secret: str | None = None,
    now: float | None = None,
    tolerance_seconds: int = SVIX_TOLERANCE_SECONDS,
) -> bool:
    """Verify Svix HMAC-SHA256 webhook headers. Fails closed on any error."""
    resolved_secret = _get_webhook_secret() if secret is None else (secret or "").strip()
    secret_bytes = _decode_svix_secret(resolved_secret)
    if not secret_bytes:
        return False

    sid = (svix_id or "").strip()
    sts = (svix_timestamp or "").strip()
    ssig = (svix_signature or "").strip()
    if not sid or not sts or not ssig:
        return False

    try:
        ts_int = int(sts)
    except ValueError:
        return False

    current_ts = time.time() if now is None else float(now)
    if abs(current_ts - ts_int) > tolerance_seconds:
        return False

    try:
        body_text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return False

    signed_payload = f"{sid}.{sts}.{body_text}".encode("utf-8")
    expected_sig = base64.b64encode(
        hmac.new(secret_bytes, signed_payload, hashlib.sha256).digest()
    ).decode("ascii")

    for token in ssig.split():
        version, sep, candidate = token.partition(",")
        if sep != "," or version != "v1" or not candidate:
            continue
        if hmac.compare_digest(expected_sig, candidate):
            return True
    return False


def _extract_recipients(data: dict[str, Any]) -> list[str]:
    raw_to = data.get("to")
    if isinstance(raw_to, str):
        return [raw_to] if raw_to.strip() else []
    if isinstance(raw_to, list):
        return [str(item) for item in raw_to if isinstance(item, str) and item.strip()]
    return []


@csrf_exempt
def resend_webhook_view(request: HttpRequest) -> JsonResponse:
    """Handle Resend webhook POSTs for ``email.bounced`` and ``email.complained``."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed"}, status=405)

    raw_body = request.body or b""
    svix_id = request.headers.get("svix-id")
    svix_timestamp = request.headers.get("svix-timestamp")
    svix_signature = request.headers.get("svix-signature")

    if not verify_svix_signature(
        raw_body=raw_body,
        svix_id=svix_id,
        svix_timestamp=svix_timestamp,
        svix_signature=svix_signature,
    ):
        logger.warning(
            "Rejected Resend webhook: invalid or missing Svix signature (svix_id=%s)",
            (svix_id or "-")[:64],
        )
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"ok": False, "error": "Invalid payload"}, status=400)

    event_type = str(payload.get("type") or "").strip().lower()
    if event_type not in _HANDLED_EVENTS:
        return JsonResponse({"ok": True, "ignored": True}, status=200)

    data = payload.get("data")
    if not isinstance(data, dict):
        return JsonResponse({"ok": True, "suppressed": 0}, status=200)

    bounce = data.get("bounce") if isinstance(data.get("bounce"), dict) else {}
    bounce_type = str(bounce.get("type") or "").strip()
    reason = str(
        bounce.get("message")
        or bounce.get("subType")
        or data.get("reason")
        or ""
    ).strip()

    suppressed_count = 0
    for recipient in _extract_recipients(data):
        if record_email_suppression(
            recipient,
            event_type=event_type,
            reason=reason,
            bounce_type=bounce_type,
            svix_id=svix_id or "",
        ):
            suppressed_count += 1

    return JsonResponse({"ok": True, "suppressed": suppressed_count}, status=200)
