"""ASGI-compatible per-IP HTTP rate-limit middleware for unauthenticated surfaces.

Protects ``/api/public/*`` (with a higher media tier for ``/api/public/img/`` and
``/api/public/media/``, a generous ``checkin`` burst tier for
``/api/public/checkin/*`` and ``/api/public/clock/*`` so 50–100 field-BA walk-up
photo/video uploads on shared Wi-Fi NAT IPs never hit 429, and exempting the
HMAC-verified Stripe webhook), ``/oauth/*``, and ``/mcp`` / ``/mcp/`` using
:mod:`utils.abuse.limiter`.

Placed immediately after ``CorsMiddleware`` so ``429`` responses keep
``Access-Control-Allow-Origin`` headers for browser callers and never incur
session/JWT database work on floods. Fails open on database errors.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from asgiref.sync import iscoroutinefunction
from django.conf import settings
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import sync_and_async_middleware

from .identity import client_ip
from .limiter import RateLimitResult, ahit_many, hit_many

logger = logging.getLogger("spark.abuse")

_STRIPE_WEBHOOK_PATH = "/api/public/stripe-billing/webhook"

_TIER_SETTINGS: dict[str, tuple[str, int, str, int]] = {
    "media": (
        "ABUSE_HTTP_MEDIA_PER_MINUTE",
        600,
        "ABUSE_HTTP_MEDIA_PER_HOUR",
        10000,
    ),
    "checkin": (
        "ABUSE_HTTP_CHECKIN_PER_MINUTE",
        600,
        "ABUSE_HTTP_CHECKIN_PER_HOUR",
        10000,
    ),
    "public": (
        "ABUSE_HTTP_PUBLIC_PER_MINUTE",
        120,
        "ABUSE_HTTP_PUBLIC_PER_HOUR",
        2000,
    ),
    "oauth": (
        "ABUSE_HTTP_OAUTH_PER_MINUTE",
        60,
        "ABUSE_HTTP_OAUTH_PER_HOUR",
        600,
    ),
    "mcp": (
        "ABUSE_HTTP_MCP_PER_MINUTE",
        120,
        "ABUSE_HTTP_MCP_PER_HOUR",
        3000,
    ),
}


def _classify_path(path: str) -> str | None:
    """Return rate-limit tier name for ``path``, or ``None`` if exempt."""
    if not path:
        return None
    if path.rstrip("/") == _STRIPE_WEBHOOK_PATH:
        return None
    if path.startswith("/api/public/img/") or path.startswith("/api/public/media/"):
        return "media"
    if (
        path == "/api/public/checkin"
        or path.startswith("/api/public/checkin/")
        or path == "/api/public/clock"
        or path.startswith("/api/public/clock/")
    ):
        return "checkin"
    if path.startswith("/api/public/"):
        return "public"
    if path == "/oauth" or path.startswith("/oauth/"):
        return "oauth"
    if path == "/mcp" or path.startswith("/mcp/"):
        return "mcp"
    return None


def _rules_for_request(request: HttpRequest) -> list[tuple[str, int, int]] | None:
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None
    if request.method == "OPTIONS":
        return None

    path = getattr(request, "path_info", "") or getattr(request, "path", "") or ""
    bucket = _classify_path(path)
    if bucket is None:
        return None

    min_key, min_default, hr_key, hr_default = _TIER_SETTINGS[bucket]
    per_minute = int(getattr(settings, min_key, min_default))
    per_hour = int(getattr(settings, hr_key, hr_default))
    ip = client_ip(request)
    return [
        (f"http:{bucket}:ip{ip}:1m", per_minute, 60),
        (f"http:{bucket}:ip{ip}:1h", per_hour, 3600),
    ]


def _rate_limited_response(blocked: RateLimitResult) -> HttpResponse:
    resp = JsonResponse(
        {
            "error": "rate_limited",
            "message": "Too many requests — slow down and try again shortly.",
        },
        status=429,
    )
    resp["Retry-After"] = str(max(int(blocked.retry_after), 1))
    resp["Cache-Control"] = "no-store"
    return resp


@sync_and_async_middleware
def rate_limit_middleware(get_response: Callable):
    """Per-IP HTTP rate limiting for ``/api/public/*``, ``/oauth/*``, and ``/mcp``."""

    if iscoroutinefunction(get_response):

        async def middleware(request: HttpRequest):
            rules = _rules_for_request(request)
            if rules:
                try:
                    blocked = await ahit_many(rules)
                except DatabaseError:
                    logger.warning(
                        "HTTP rate limiter failed — failing open", exc_info=True
                    )
                    blocked = None
                if blocked is not None:
                    return _rate_limited_response(blocked)
            return await get_response(request)

    else:

        def middleware(request: HttpRequest):  # type: ignore[misc]
            rules = _rules_for_request(request)
            if rules:
                try:
                    blocked = hit_many(rules)
                except DatabaseError:
                    logger.warning(
                        "HTTP rate limiter failed — failing open", exc_info=True
                    )
                    blocked = None
                if blocked is not None:
                    return _rate_limited_response(blocked)
            return get_response(request)

    return middleware
