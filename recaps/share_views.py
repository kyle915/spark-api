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

from recaps.aggregates import client_can_open
from recaps.recap_tokens import BadSignature, SignatureExpired, verify_recap_token
from recaps.share_render import (
    load_shared_recap,
    recap_to_public_dict,
    render_shared_recap_pdf,
)
from utils import security_log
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
        resp = JsonResponse(
            {
                "error": "expired",
                "message": "This recap link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    except (BadSignature, ValueError):
        resp = JsonResponse(
            {
                "error": "invalid",
                "message": "This recap link is invalid or has been tampered with.",
            },
            status=400,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp


@csrf_exempt
@require_http_methods(["GET"])
def public_recap_view(request: HttpRequest, token: str) -> HttpResponse:
    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified

    recap = load_shared_recap(kind, recap_id)
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
        resp = JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp
    resp = JsonResponse({"recap": recap_to_public_dict(kind, recap)})
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


_PUBLIC_RECAP_PDF_CACHE_TTL_SECONDS = 600


def _recap_pdf_cache_key(kind: str, recap_id: int, recap) -> str:
    """Versioned cache key capturing recap identity, updated_at, approval, files
    & the store names staff accepted."""
    from events.retailer_aliases import names_version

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
    tenant_id = getattr(recap, "tenant_id", None) or getattr(
        getattr(recap, "event", None), "tenant_id", None
    )
    raw = "|".join(
        [
            str(kind),
            str(recap_id),
            str(getattr(recap, "uuid", "") or ""),
            updated_str,
            "1" if getattr(recap, "approved", False) else "0",
            file_sig,
            names_version(tenant_id) if isinstance(tenant_id, int) else "",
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
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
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
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["GET"])
async def public_recap_pdf_view(request: HttpRequest, token: str) -> HttpResponse:
    """Async off-thread wrapper for branded recap PDF streaming."""
    from utils.db import run_offthread

    return await run_offthread(_public_recap_pdf_sync, request, token)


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
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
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
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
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


_RECAP_VIEW_BEACON_THROTTLE_SECONDS = 600


@csrf_exempt
@require_http_methods(["POST"])
def public_recap_view_beacon(request: HttpRequest, token: str) -> HttpResponse:
    """Cache-throttled view beacon for ``/r/:token`` (zero DB migrations)."""
    from brand_insights.pitch_views import _is_automated_preview

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified

    recap = load_shared_recap(kind, recap_id)
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
        resp = JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    if _is_automated_preview(request):
        resp = JsonResponse({"ok": True, "recorded": False})
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    ip = client_ip(request) or "unknown"
    ip_hash = hashlib.sha256(ip.encode("utf-8")).hexdigest()[:16]
    tok_hash = hashlib.sha256((token or "").encode("utf-8")).hexdigest()[:16]
    throttle_key = f"pub_recap_view:v1:{kind}:{recap_id}:{ip_hash}:{tok_hash}"
    throttled = False
    try:
        throttled = not cache.add(
            throttle_key, 1, timeout=_RECAP_VIEW_BEACON_THROTTLE_SECONDS
        )
    except Exception:  # noqa: BLE001 — fail open if cache unavailable
        throttled = False
    if throttled:
        resp = JsonResponse({"ok": True, "recorded": False})
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    event = getattr(recap, "event", None)
    tenant = getattr(event, "tenant", None) or getattr(recap, "tenant", None)
    recorded = False
    if tenant is not None and getattr(tenant, "pk", None) is not None:
        try:
            from pilot.models import WorkspaceAuditLog

            recap_uuid = str(getattr(recap, "uuid", "") or "")
            target_id = (recap_uuid or f"{kind}:{recap_id}")[:100]
            recap_name = (
                getattr(recap, "name", None)
                or getattr(event, "name", None)
                or "Shared recap"
            ).strip()
            WorkspaceAuditLog.objects.create(
                tenant=tenant,
                actor=None,
                category="recap_share",
                action="view",
                target_type="recap_share",
                target_id=target_id,
                summary=f"Shared recap viewed: {recap_name}"[:500],
                metadata={
                    "kind": kind,
                    "recapId": int(recap_id),
                    "recapUuid": recap_uuid,
                    "ipHash": ip_hash,
                },
            )
            recorded = True
        except Exception:  # noqa: BLE001 — never 500 a view beacon
            logger.warning(
                "public recap view beacon audit write failed kind=%s id=%s",
                kind,
                recap_id,
                exc_info=True,
            )

    resp = JsonResponse({"ok": True, "recorded": recorded})
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@csrf_exempt
@require_http_methods(["POST"])
def public_recap_inquiry_view(request: HttpRequest, token: str) -> HttpResponse:
    """Buyer CTA submission ("Request sample cases / expansion doors") from ``/r/:token``."""
    from brand_insights.pitch_views import (
        _parse_inquiry_payload,
        send_public_buyer_inquiry,
    )
    from tenants.models import parse_recipient_emails
    from utils.abuse.limiter import hit

    verified = _verify_or_4xx(token)
    if isinstance(verified, HttpResponse):
        return verified
    kind, recap_id = verified

    recap = load_shared_recap(kind, recap_id)
    security_log.note_record(recap)
    if recap is None or not client_can_open(recap):
        resp = JsonResponse(
            {"error": "not_found", "message": "Recap not found."}, status=404
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    ip = client_ip(request)
    ip_lim = hit(f"recap_inquiry_ip:{ip}", limit=10, window_seconds=3600)
    tok_lim = hit(f"recap_inquiry_tok:{kind}:{recap_id}", limit=20, window_seconds=3600)
    if not ip_lim.allowed or not tok_lim.allowed:
        resp = JsonResponse(
            {
                "error": "rate_limited",
                "message": "Too many requests right now — please wait a bit and try again.",
            },
            status=429,
        )
        retry = max(
            int(getattr(ip_lim, "retry_after", 0)),
            int(getattr(tok_lim, "retry_after", 0)),
            1,
        )
        resp["Retry-After"] = str(retry)
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    parsed, err = _parse_inquiry_payload(request)
    if err is not None or parsed is None:
        return err  # type: ignore[return-value]

    event = getattr(recap, "event", None)
    tenant = getattr(event, "tenant", None) or getattr(recap, "tenant", None)
    brand_name = getattr(tenant, "name", None) or "Spark Brand"
    recap_title = (
        getattr(recap, "name", None)
        or getattr(event, "name", None)
        or brand_name
    ).strip()
    source_label = f"Shared Recap: {recap_title}"
    recap_uuid = str(getattr(recap, "uuid", "") or "")
    target_id = recap_uuid or f"recap:{kind}:{recap_id}"

    recipients: list[str] = []
    raw_recips = getattr(tenant, "recap_recipient_emails", None) or ""
    if isinstance(raw_recips, str):
        recipients.extend(parse_recipient_emails(raw_recips))
    elif isinstance(raw_recips, (list, tuple)):
        recipients.extend(str(e) for e in raw_recips if e)

    persisted = False
    if tenant is not None:
        try:
            from brand_insights.pitch_decks import record_public_buyer_inquiry

            persisted = bool(
                record_public_buyer_inquiry(
                    tenant=tenant,
                    source_kind="recap",
                    token=token,
                    deck=None,
                    source_title=source_label,
                    target_id_override=target_id,
                    **parsed,
                )
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "recap buyer inquiry audit persist failed kind=%s id=%s",
                kind,
                recap_id,
            )

    sent = send_public_buyer_inquiry(
        brand_name=brand_name,
        source_label=source_label,
        recipients=recipients,
        **parsed,
    )
    if not sent and not persisted:
        resp = JsonResponse(
            {
                "error": "send_failed",
                "message": "We couldn't send your inquiry right now. Please try again in a moment.",
            },
            status=503,
        )
        resp["Cache-Control"] = "no-store"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    resp = JsonResponse(
        {"ok": True, "message": "Request sent — the brand team will follow up shortly."}
    )
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp
