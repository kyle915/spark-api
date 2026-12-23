"""Public (no-JWT) endpoint for a brand's shared program page.

GET /api/public/program/<token> → program totals, markets and field photos.

The signed token names the brand; the brand's ``program_share_enabled``
switch decides whether the link works. A switched-off link answers 404 in
the same shape as an unknown brand, so it does not reveal that it once
existed.
"""

from __future__ import annotations

import logging

from django.db.models import F
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from recaps.program_share import build_program_share
from utils import security_log
from recaps.program_tokens import (
    BadSignature,
    SignatureExpired,
    verify_program_token,
)

logger = logging.getLogger(__name__)

_NOT_AVAILABLE = {
    "error": "not_found",
    "message": "This program link is not available.",
}


@csrf_exempt
@require_http_methods(["GET"])
def public_program_view(request: HttpRequest, token: str) -> JsonResponse:
    try:
        tenant_id = verify_program_token(token)
    except SignatureExpired:
        return JsonResponse(
            {
                "error": "expired",
                "message": "This program link has expired. Please ask for a fresh link.",
            },
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {
                "error": "invalid",
                "message": "This program link is invalid or has been tampered with.",
            },
            status=400,
        )

    from tenants.models import Tenant

    security_log.note(tenant_id=tenant_id)
    tenant = (
        Tenant.objects.prefetch_related("themes")
        .filter(id=tenant_id, program_share_enabled=True)
        .first()
    )
    if tenant is None:
        return JsonResponse(_NOT_AVAILABLE, status=404)
    expires = tenant.program_share_expires_at
    if expires is not None and expires <= timezone.now():
        # An expired link is indistinguishable from one that was turned off.
        return JsonResponse(_NOT_AVAILABLE, status=404)
    try:
        from recaps.report_cache import cached_tenant_report

        payload = cached_tenant_report(
            "public_program_share",
            tenant.id,
            {"v": 2},
            lambda: build_program_share(tenant),
            ttl=300,
            deepcopy_result=False,
            domain="core_recaps",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("public program page failed for tenant=%s: %s", tenant_id, exc)
        return JsonResponse(
            {"error": "unavailable", "message": "This page is temporarily unavailable."},
            status=503,
        )
    try:
        # Count the open. Atomic, and never allowed to break the page.
        Tenant.objects.filter(id=tenant.id).update(
            program_share_views=F("program_share_views") + 1,
            program_share_last_viewed_at=timezone.now(),
        )
    except Exception:  # noqa: BLE001
        logger.warning("could not count program page view for tenant=%s", tenant.id)
    response = JsonResponse(payload)
    response["Cache-Control"] = "private, max-age=300"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


@csrf_exempt
@require_http_methods(["POST"])
def public_program_inquiry_view(request: HttpRequest, token: str) -> JsonResponse:
    """Buyer CTA submission ("Request sample cases / expansion doors") from `/program/:token`."""
    from brand_insights.pitch_views import (
        _parse_inquiry_payload,
        send_public_buyer_inquiry,
    )
    from tenants.models import Tenant
    from utils.abuse.identity import client_ip
    from utils.abuse.limiter import hit

    try:
        tenant_id = verify_program_token(token)
    except SignatureExpired:
        return JsonResponse(
            {"error": "expired", "message": "This program link has expired."},
            status=410,
        )
    except (BadSignature, ValueError):
        return JsonResponse(
            {"error": "invalid", "message": "This program link is invalid."},
            status=400,
        )
    security_log.note(tenant_id=tenant_id)
    tenant = Tenant.objects.filter(id=tenant_id, program_share_enabled=True).first()
    if tenant is None:
        return JsonResponse(_NOT_AVAILABLE, status=404)
    expires = tenant.program_share_expires_at
    if expires is not None and expires <= timezone.now():
        return JsonResponse(_NOT_AVAILABLE, status=404)

    ip = client_ip(request)
    ip_lim = hit(f"program_inquiry_ip:{ip}", limit=10, window_seconds=3600)
    tok_lim = hit(f"program_inquiry_tok:{tenant.id}", limit=20, window_seconds=3600)
    if not ip_lim.allowed or not tok_lim.allowed:
        return JsonResponse(
            {
                "error": "rate_limited",
                "message": "Too many requests right now — please wait a bit and try again.",
            },
            status=429,
        )
    parsed, err = _parse_inquiry_payload(request)
    if err is not None or parsed is None:
        return err  # type: ignore[return-value]

    recipients: list[str] = []
    extra = getattr(tenant, "recap_recipient_emails", None) or []
    if isinstance(extra, (list, tuple)):
        recipients.extend(str(e) for e in extra if e)

    persisted = False
    try:
        from brand_insights.pitch_decks import record_public_buyer_inquiry

        persisted = bool(
            record_public_buyer_inquiry(
                tenant=tenant,
                source_kind="program",
                token=token,
                deck=None,
                **parsed,
            )
        )
    except Exception:  # noqa: BLE001
        logger.exception(
            "program buyer inquiry audit persist failed tenant=%s",
            getattr(tenant, "pk", getattr(tenant, "id", None)),
        )

    sent = send_public_buyer_inquiry(
        brand_name=tenant.name or "Spark Brand",
        source_label=f"Live Program Summary: {tenant.name}",
        recipients=recipients,
        **parsed,
    )
    if not sent and not persisted:
        return JsonResponse(
            {
                "error": "send_failed",
                "message": "We couldn't send your inquiry right now. Please try again in a moment.",
            },
            status=503,
        )
    resp = JsonResponse(
        {"ok": True, "message": "Request sent — the brand team will follow up shortly."}
    )
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp
