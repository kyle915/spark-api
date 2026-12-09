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
import threading
import time
from collections.abc import Callable

from asgiref.sync import iscoroutinefunction
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import sync_and_async_middleware

from .identity import client_ip
from .limiter import RateLimitResult, ahit_many, hit_many

logger = logging.getLogger("spark.abuse")
_MEDIA_CACHE_LOCK = threading.Lock()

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


def _bucket_and_rules_for_request(
    request: HttpRequest,
) -> tuple[str | None, list[tuple[str, int, int]] | None]:
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None, None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None, None
    if request.method == "OPTIONS":
        return None, None

    path = getattr(request, "path_info", "") or getattr(request, "path", "") or ""
    bucket = _classify_path(path)
    if bucket is None:
        return None, None

    min_key, min_default, hr_key, hr_default = _TIER_SETTINGS[bucket]
    per_minute = int(getattr(settings, min_key, min_default))
    per_hour = int(getattr(settings, hr_key, hr_default))
    ip = client_ip(request)
    return bucket, [
        (f"http:{bucket}:ip{ip}:1m", per_minute, 60),
        (f"http:{bucket}:ip{ip}:1h", per_hour, 3600),
    ]


def _rules_for_request(request: HttpRequest) -> list[tuple[str, int, int]] | None:
    _, rules = _bucket_and_rules_for_request(request)
    return rules


def _use_cache_limiter(bucket: str | None, request: HttpRequest) -> bool:
    """Read-only media/thumb GETs use fast cache counters instead of Postgres writes."""
    return bucket == "media" and (request.method or "").upper() in ("GET", "HEAD")


def _hit_many_cache(
    rules: list[tuple[str, int, int]], *, now: float | None = None
) -> RateLimitResult | None:
    """Fast cache-backed fixed-window counter for high-volume read-only media GETs.

    Eliminates 60+ serialized Postgres ``INSERT ... ON CONFLICT DO UPDATE``
    writes per gallery page load while preserving real per-IP 1m / 1h
    throttling. Fails open on cache backend errors.
    """
    active = [(k[:200], lim, win) for k, lim, win in rules if lim > 0]
    if not active:
        return None
    ts = time.time() if now is None else now
    worst: RateLimitResult | None = None
    for key, limit, window in active:
        window_idx = int(ts // window)
        retry_after = int((window_idx + 1) * window - ts) + 1
        cache_key = f"abuse:rl:{key}:{window_idx}"
        try:
            with _MEDIA_CACHE_LOCK:
                if cache.add(cache_key, 1, timeout=window + 5):
                    count = 1
                else:
                    try:
                        count = int(cache.incr(cache_key))
                    except ValueError:
                        cache.set(cache_key, 1, timeout=window + 5)
                        count = 1
        except Exception:  # noqa: BLE001 — fail open like Postgres limiter
            logger.warning(
                "Cache HTTP media rate limiter failed for %s — failing open",
                key,
                exc_info=True,
            )
            continue
        if count > limit:
            res = RateLimitResult(False, count, limit, window, retry_after, key=key)
            if worst is None or res.retry_after > worst.retry_after:
                worst = res
    return worst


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
            bucket, rules = _bucket_and_rules_for_request(request)
            if rules:
                if _use_cache_limiter(bucket, request):
                    blocked = _hit_many_cache(rules)
                else:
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
            bucket, rules = _bucket_and_rules_for_request(request)
            if rules:
                if _use_cache_limiter(bucket, request):
                    blocked = _hit_many_cache(rules)
                else:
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
