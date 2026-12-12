"""Public (no-JWT) HTTP endpoints for a shared recap.

The signed share token IS the authorization — these views take no JWT and
no cookie, exactly like the campaign-report flow:

* GET /api/public/recap/<token>        → recap as camelCase JSON.
* GET /api/public/recap/<token>/pdf    → the branded recap PDF.

Bad / expired tokens 4xx in the SAME shape as the report flow:
``400`` invalid, ``410`` expired, ``404`` recap gone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from recaps.recap_tokens import BadSignature, SignatureExpired, verify_recap_token
from recaps.share_render import (
    load_shared_recap,
    recap_to_public_dict,
    render_shared_recap_pdf,
)
from utils.abuse.identity import client_ip
from utils.abuse.limiter import hit as limiter_hit

logger = logging.getLogger(__name__)

_RECAP_ACTION_DEFAULTS = {
    "comment": (10, 30, 15, 40),
    "signoff": (10, 30, 10, 30),
}


def _recap_action_rate_limit_429(retry_after: int) -> JsonResponse:
    resp = JsonResponse(
        {
            "error": "rate_limited",
            "message": "Too many requests — please wait a moment and try again.",
        },
        status=429,
    )
    resp["Retry-After"] = str(max(int(retry_after), 1))
    resp["Cache-Control"] = "no-store"
    return resp


def _check_recap_action_rate_limit(
    request: HttpRequest, *, action: str, token: str
) -> HttpResponse | None:
    """Enforce Postgres-backed per-IP and per-token rate limits on public recap
    comment/signoff writes (with Django cache fallback when DB is unavailable)."""
    if not getattr(settings, "ABUSE_GUARDRAILS_ENABLED", True):
        return None
    if not getattr(settings, "ABUSE_HTTP_RATE_LIMIT_ENABLED", True):
        return None

    def_ip_min, def_ip_hr, def_tok_min, def_tok_hr = _RECAP_ACTION_DEFAULTS.get(
        action, (10, 30, 15, 40)
    )
    prefix = f"PUBLIC_RECAP_{action.upper()}"
    ip = client_ip(request)
    token_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]
    ip_min = int(getattr(settings, f"{prefix}_IP_PER_MINUTE", def_ip_min))
    ip_hr = int(getattr(settings, f"{prefix}_IP_PER_HOUR", def_ip_hr))
    tok_min = int(getattr(settings, f"{prefix}_TOKEN_PER_MINUTE", def_tok_min))
    tok_hr = int(getattr(settings, f"{prefix}_TOKEN_PER_HOUR", def_tok_hr))

    rules = [
        (f"pub:recap_{action}:ip:{ip}:1m", ip_min, 60),
        (f"pub:recap_{action}:ip:{ip}:1h", ip_hr, 3600),
        (f"pub:recap_{action}:tok:{token_hash}:1m", tok_min, 60),
        (f"pub:recap_{action}:tok:{token_hash}:1h", tok_hr, 3600),
    ]
    active = [(k[:200], lim, win) for k, lim, win in rules if lim > 0]
    if not active:
        return None

    db_blocked = (
        getattr(getattr(connection, "ensure_connection", None), "__name__", "")
        == "_blocking_wrapper"
    )
    degraded = db_blocked
    worst_retry = 0
    if not db_blocked:
        for key, lim, win in active:
            try:
                res = limiter_hit(key, lim, win)
            except Exception:  # noqa: BLE001
                degraded = True
                break
            if res.degraded:
                degraded = True
                break
            if not res.allowed and res.retry_after > worst_retry:
                worst_retry = res.retry_after
        if not degraded:
            return _recap_action_rate_limit_429(worst_retry) if worst_retry > 0 else None

    now = time.time()
    worst_retry = 0
    try:
        for key, lim, win in active:
            bucket = int(now // win)
            retry_after = int((bucket + 1) * win - now) + 1
            ckey = f"rl:v1:{key}:{bucket}"
            if cache.add(ckey, 1, timeout=win + 5):
                count = 1
            else:
                try:
                    count = int(cache.incr(ckey))
                except Exception:  # noqa: BLE001
                    count = int(cache.get(ckey) or 0) + 1
                    cache.set(ckey, count, timeout=win + 5)
            if count > lim and retry_after > worst_retry:
                worst_retry = retry_after
    except Exception:  # noqa: BLE001 — fail open if cache errors
        return None
    return _recap_action_rate_limit_429(worst_retry) if worst_retry > 0 else None


def _verify_or_4xx(token: str):
    try:
        return verify_recap_token(token)
    except SignatureExpired:
        return JsonResponse(
            {
                "error": "expired",
                "message": "This recap link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {
                "error": "invalid",
                "message": "This recap link is invalid or has been tampered with.",
            },
            status=400,
        )


@csrf_exempt
@require_http_methods(["GET"])
def public_recap_view(request: HttpRequest, token: str) -> HttpResponse:
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified

    recap = load_shared_recap(kind, recap_id)
    if recap is None or not _is_client_visible(recap):
        return JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
    return JsonResponse({"recap": recap_to_public_dict(kind, recap)})


_PUBLIC_RECAP_PDF_CACHE_TTL_SECONDS = 600


def _recap_pdf_cache_key(kind: str, recap_id: int, recap) -> str:
    """Versioned cache key capturing recap identity, updated_at, approval & files."""
    updated = getattr(recap, "updated_at", None)
    updated_str = updated.isoformat() if hasattr(updated, "isoformat") else str(updated or "")
    file_sig = ""
    try:
        if kind == "custom":
            mgr = getattr(recap, "custom_recap_files", None)
        else:
            mgr = getattr(recap, "recap_files", None)
        if mgr is not None:
            f_ids = list(mgr.order_by("id").values_list("id", flat=True))
            file_sig = f"{len(f_ids)}:{f_ids[-1] if f_ids else 0}"
    except Exception:  # noqa: BLE001
        file_sig = ""
    raw = "|".join(
        [
            str(kind),
            str(recap_id),
            str(getattr(recap, "uuid", "") or ""),
            updated_str,
            "1" if getattr(recap, "approved", False) else "0",
            file_sig,
        ]
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"pub_pdf:recap:v1:{kind}:{recap_id}:{digest}"


def _public_recap_pdf_sync(request: HttpRequest, token: str) -> HttpResponse:
    from recaps.report_views import _check_pdf_rate_limit

    limited = _check_pdf_rate_limit(request)
    if limited is not None:
        return limited

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified

    recap = load_shared_recap(kind, recap_id)
    if recap is None or not _is_client_visible(recap):
        return JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )

    cache_key = _recap_pdf_cache_key(kind, recap_id, recap)
    pdf_bytes: bytes | None = None
    cache_hit = False
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, (bytes, bytearray)) and cached:
            pdf_bytes = bytes(cached)
            cache_hit = True
    except Exception:  # noqa: BLE001 — fail open if cache unavailable
        pdf_bytes = None

    if pdf_bytes is None:
        try:
            pdf_bytes = render_shared_recap_pdf(kind, recap)
        except Exception:
            logger.exception(
                "recap_share_pdf: render failed for kind=%s id=%s", kind, recap_id
            )
            return JsonResponse(
                {"error": "pdf_failed", "message": "Failed to render recap PDF."},
                status=500,
            )
        try:
            if pdf_bytes:
                cache.set(
                    cache_key, pdf_bytes, timeout=_PUBLIC_RECAP_PDF_CACHE_TTL_SECONDS
                )
        except Exception:  # noqa: BLE001
            pass

    slug = (getattr(recap, "uuid", None) or recap_id)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="recap-{slug}.pdf"'
    response["X-PDF-Cache"] = "HIT" if cache_hit else "MISS"
    response["Cache-Control"] = "private, max-age=300"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_recap_pdf_view(request: HttpRequest, token: str) -> HttpResponse:
    """Async off-thread wrapper for branded recap PDF streaming."""
    from utils.db import run_offthread

    return await run_offthread(_public_recap_pdf_sync, request, token)


def _is_client_visible(recap) -> bool:
    """Clients only ever comment on approved, non-archived recaps."""
    return bool(getattr(recap, "approved", False)) and getattr(recap, "archived_at", None) is None


@csrf_exempt
@require_http_methods(["POST"])
def public_recap_comment_view(request: HttpRequest, token: str) -> HttpResponse:
    limited = _check_recap_action_rate_limit(request, action="comment", token=token)
    if limited is not None:
        return limited
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified
    recap = load_shared_recap(kind, recap_id)
    if recap is None or not _is_client_visible(recap):
        return JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse(
            {"error": "invalid", "message": "Invalid JSON."}, status=400
        )
    from recaps.recap_comments import create_comment, notify_ops_comment

    try:
        comment = create_comment(
            recap,
            kind=kind,
            author_name=body.get("authorName"),
            author_email=body.get("authorEmail"),
            body=body.get("body"),
        )
    except ValueError as e:
        return JsonResponse({"error": "invalid", "message": str(e)}, status=400)
    notify_ops_comment(recap, kind=kind, comment=comment)
    return JsonResponse({"recap": recap_to_public_dict(kind, recap)}, status=201)


@csrf_exempt
@require_http_methods(["POST"])
def public_recap_signoff_view(request: HttpRequest, token: str) -> HttpResponse:
    limited = _check_recap_action_rate_limit(request, action="signoff", token=token)
    if limited is not None:
        return limited
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified
    recap = load_shared_recap(kind, recap_id)
    if recap is None or not _is_client_visible(recap):
        return JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse(
            {"error": "invalid", "message": "Invalid JSON."}, status=400
        )
    from recaps.client_signoff import apply_signoff, notify_ops_signoff

    try:
        apply_signoff(
            recap,
            status=str(body.get("status") or ""),
            comment=body.get("comment"),
        )
    except ValueError as e:
        return JsonResponse({"error": "invalid", "message": str(e)}, status=400)
    notify_ops_signoff(recap, kind=kind)
    return JsonResponse({"recap": recap_to_public_dict(kind, recap)})
