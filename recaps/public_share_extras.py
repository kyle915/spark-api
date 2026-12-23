"""Public signed-token read-only views for Shareable Store Dossiers & Curated Photo Albums.

Zero DB migrations — uses Django's stateless cryptographic signing
(``django.core.signing.dumps`` / ``loads``) with 90-day expiry, strict
``staff=False`` / approved-only scoping, zero BA PII, zero cost figures,
and ``Cache-Control: private, no-store`` + ``X-Robots-Tag: noindex, nofollow``.

Routes (mounted under ``/api/public/`` via ``recaps/report_urls.py``):
* ``GET  /api/public/store-dossier/<token>``
* ``POST /api/public/store-dossier/<token>/inquiry``
* ``GET  /api/public/photo-album/<token>``
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

from django.core import signing
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from utils import security_log

logger = logging.getLogger(__name__)

STORE_DOSSIER_SALT = "spark.store-dossier.v1"
PHOTO_ALBUM_SALT = "spark.photo-album.v1"
SHARE_MAX_AGE_SECONDS = 90 * 24 * 60 * 60


def _no_store_json(payload: dict[str, Any], *, status: int = 200) -> JsonResponse:
    resp = JsonResponse(payload, status=status)
    resp["Cache-Control"] = "private, no-store"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _brand_header(tenant) -> dict[str, Any]:
    from recaps.share_render import _tenant_logo_url

    logo_url = _tenant_logo_url(tenant)
    primary = None
    css: dict[str, Any] = {}
    try:
        manager = getattr(tenant, "themes", None)
        themes = list(manager.all()) if manager is not None else []
        theme = (
            next((t for t in themes if getattr(t, "color_scheme", None) == "light"), None)
            or next((t for t in themes if getattr(t, "color_scheme", None) == "dark"), None)
            or (themes[0] if themes else None)
        )
        raw_css = getattr(theme, "css_variables", None) or {}
        if isinstance(raw_css, dict):
            css = raw_css
            primary = css.get("--color-primary")
    except Exception:  # noqa: BLE001
        primary = None
        css = {}
    return {
        "name": getattr(tenant, "name", None) or "Brand",
        "slug": getattr(tenant, "slug", None) or "",
        "logoUrl": logo_url,
        "primary": primary,
        "cssVariables": css,
    }


def _public_store_dossier_sync(request: HttpRequest, token: str) -> JsonResponse:
    """Client/buyer-safe read-only Store Dossier resolved from signed token."""
    from recaps.store_profile import build_store_profile
    from tenants.models import Tenant

    try:
        data = signing.loads(
            token, salt=STORE_DOSSIER_SALT, max_age=SHARE_MAX_AGE_SECONDS
        )
    except signing.SignatureExpired:
        return _no_store_json(
            {"ok": False, "error": "expired", "message": "This store dossier link has expired."},
            status=410,
        )
    except signing.BadSignature:
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier link."},
            status=400,
        )

    if not isinstance(data, dict) or not data.get("t") or not data.get("k"):
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier payload."},
            status=400,
        )

    tenant_id = int(data["t"])
    security_log.note(tenant_id=tenant_id)
    store_key = str(data["k"]).strip()
    tenant = Tenant.objects.prefetch_related("themes").filter(id=tenant_id).first()
    if tenant is None:
        return _no_store_json(
            {"ok": False, "error": "not_found", "message": "Store dossier not found."},
            status=404,
        )

    profile = build_store_profile(tenant_id, store_key, staff=False)
    if profile is None:
        return _no_store_json(
            {"ok": False, "error": "not_found", "message": "Store dossier not found."},
            status=404,
        )

    bm = profile.benchmark
    sa = profile.shelf_audit
    sba = getattr(profile, "shelf_before_after", None)
    fs = getattr(profile, "field_signals", None)
    ph = profile.pos_halo
    rb = profile.rebates

    return _no_store_json(
        {
            "ok": True,
            "brand": _brand_header(tenant),
            "profile": {
                "storeKey": profile.store_key,
                "name": profile.name,
                "address": profile.address,
                "city": profile.city,
                "state": profile.state,
                "summary": profile.summary,
                "totals": {
                    "visits": profile.totals.visits,
                    "upcoming": profile.totals.upcoming,
                    "approvedRecaps": profile.totals.approved_recaps,
                    "consumers": profile.totals.consumers,
                    "unitsSold": profile.totals.units_sold,
                    "conversion": profile.totals.conversion,
                    "conversionBase": profile.totals.conversion_base,
                    "averageConsumers": profile.totals.average_consumers,
                    "averageUnitsSold": profile.totals.average_units_sold,
                    "firstVisit": profile.totals.first_visit,
                    "lastVisit": profile.totals.last_visit,
                },
                "benchmark": (
                    {
                        "brandAvgConversion": bm.brand_avg_conversion,
                        "brandAvgConsumers": bm.brand_avg_consumers,
                        "brandAvgUnitsSold": bm.brand_avg_units_sold,
                        "chainName": bm.chain_name,
                        "chainAvgConversion": bm.chain_avg_conversion,
                        "chainAvgConsumers": bm.chain_avg_consumers,
                        "chainAvgUnitsSold": bm.chain_avg_units_sold,
                        "conversionVsBrandPp": bm.conversion_vs_brand_pp,
                        "conversionVsChainPp": bm.conversion_vs_chain_pp,
                    }
                    if bm is not None
                    else None
                ),
                "shelfAudit": (
                    {
                        "auditedVisits": sa.audited_visits,
                        "osaRatePct": sa.osa_rate_pct,
                        "priceTagRatePct": sa.price_tag_rate_pct,
                        "oosGapVisits": sa.oos_gap_visits,
                        "avgFacings": sa.avg_facings,
                        "latestPrice": sa.latest_price,
                        "targetMsrp": sa.target_msrp,
                        "priceDriftPct": sa.price_drift_pct,
                        "recentChecks": [
                            {
                                "eventDate": c.event_date,
                                "productOnShelf": c.product_on_shelf,
                                "priceTagVisible": c.price_tag_visible,
                                "outOfStockGap": c.out_of_stock_gap,
                                "facings": c.facings,
                                "price": c.price,
                                "photoUrl": getattr(c, "photo_url", None),
                            }
                            for c in sa.recent_checks
                        ],
                    }
                    if sa is not None
                    else None
                ),
                "shelfBeforeAfter": (
                    {
                        "beforePhotoUrl": sba.before_photo_url,
                        "afterPhotoUrl": sba.after_photo_url,
                        "beforeDate": sba.before_date,
                        "afterDate": sba.after_date,
                        "firstFacings": sba.first_facings,
                        "latestFacings": sba.latest_facings,
                        "facingsDelta": sba.facings_delta,
                        "visitCount": sba.visit_count,
                    }
                    if sba is not None
                    else None
                ),
                "fieldSignals": (
                    {
                        "hasSignals": fs.has_signals,
                        "managerContact": fs.manager_contact,
                        "managerNote": fs.manager_note,
                        "managerDate": fs.manager_date,
                        "reorderDetail": fs.reorder_detail,
                        "reorderDate": fs.reorder_date,
                        "competitorBrand": fs.competitor_brand,
                        "competitorDetail": fs.competitor_detail,
                        "competitorDate": fs.competitor_date,
                        "stockoutDetail": fs.stockout_detail,
                        "stockoutDate": fs.stockout_date,
                    }
                    if fs is not None and fs.has_signals
                    else None
                ),
                "posHalo": (
                    {
                        "available": ph.available,
                        "note": ph.note,
                        "baselineAvgUnits": ph.baseline_avg_units,
                        "demoWeekLiftPct": ph.demo_week_lift_pct,
                        "postDemoHaloPct": ph.post_demo_halo_pct,
                        "weeks": [
                            {
                                "offset": w.offset,
                                "label": w.label,
                                "avgUnits": w.avg_units,
                                "totalUnits": w.total_units,
                                "storeWeeks": w.store_weeks,
                                "liftPct": w.lift_pct,
                            }
                            for w in ph.weeks
                        ],
                    }
                    if ph is not None
                    else None
                ),
                "rebates": (
                    {
                        "submitted": rb.submitted,
                        "validated": rb.validated,
                        "paid": rb.paid,
                        "receiptPurchaseTotal": rb.receipt_purchase_total,
                        "redemptionRatePct": rb.redemption_rate_pct,
                    }
                    if rb is not None
                    else None
                ),
                "visits": [
                    {
                        "date": v.date,
                        "title": v.title,
                        "activationType": v.activation_type,
                        "status": v.status,
                        "consumers": v.consumers,
                        "unitsSold": v.units_sold,
                        "conversion": v.conversion,
                        "conversionBase": v.conversion_base,
                    }
                    for v in profile.visits[:40]
                    if v.status != "recap_in_review"
                ],
                "products": [
                    {"label": p.label, "samples": p.samples, "sold": p.sold}
                    for p in profile.products
                ],
                "comments": [
                    {"text": c.text, "kind": c.kind} for c in profile.comments
                ],
                "photos": [
                    {
                        "url": p.url,
                        "category": p.category,
                        "eventDate": p.event_date,
                    }
                    for p in profile.photos
                ],
            },
        }
    )


@require_GET
async def public_store_dossier_view(request: HttpRequest, token: str) -> JsonResponse:
    """Async off-thread public Store Dossier view."""
    from utils.db import run_offthread

    return await run_offthread(_public_store_dossier_sync, request, token)


@csrf_exempt
@require_http_methods(["POST"])
def public_store_dossier_inquiry_view(
    request: HttpRequest, token: str
) -> JsonResponse:
    """Buyer CTA submission from a shared Store Dossier (`/store-dossier/:token`)."""
    from brand_insights.pitch_decks import record_public_buyer_inquiry
    from brand_insights.pitch_views import (
        _parse_inquiry_payload,
        send_public_buyer_inquiry,
    )
    from recaps.store_profile import build_store_profile
    from tenants.models import Tenant, parse_recipient_emails
    from utils.abuse.identity import client_ip
    from utils.abuse.limiter import hit

    try:
        data = signing.loads(
            token, salt=STORE_DOSSIER_SALT, max_age=SHARE_MAX_AGE_SECONDS
        )
    except signing.SignatureExpired:
        return _no_store_json(
            {"ok": False, "error": "expired", "message": "This store dossier link has expired."},
            status=410,
        )
    except signing.BadSignature:
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier link."},
            status=400,
        )

    if not isinstance(data, dict) or not data.get("t") or not data.get("k"):
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier payload."},
            status=400,
        )

    try:
        tenant_id = int(data["t"])
    except (TypeError, ValueError):
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier payload."},
            status=400,
        )
    store_key = str(data["k"]).strip()
    if not store_key:
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid store dossier payload."},
            status=400,
        )

    security_log.note(tenant_id=tenant_id)
    tenant = Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        return _no_store_json(
            {"ok": False, "error": "not_found", "message": "Store dossier not found."},
            status=404,
        )

    ip = client_ip(request)
    ip_lim = hit(f"store_dossier_inquiry_ip:{ip}", limit=10, window_seconds=3600)
    tok_lim = hit(
        f"store_dossier_inquiry_tok:{tenant.id}:{store_key[:40]}",
        limit=20,
        window_seconds=3600,
    )
    if not ip_lim.allowed or not tok_lim.allowed:
        return _no_store_json(
            {
                "ok": False,
                "error": "rate_limited",
                "message": "Too many requests right now — please wait a bit and try again.",
            },
            status=429,
        )

    parsed, err = _parse_inquiry_payload(request)
    if err is not None or parsed is None:
        return err  # type: ignore[return-value]

    store_name = str(data.get("n") or "").strip()
    if not store_name:
        try:
            profile = build_store_profile(tenant_id, store_key, staff=False)
            if profile is not None and getattr(profile, "name", None):
                store_name = str(profile.name).strip()
        except Exception:  # noqa: BLE001 — fallback to store_key
            store_name = ""
    if not store_name:
        store_name = store_key

    inquiry_uuid = ""
    persisted = False
    try:
        sig = inspect.signature(record_public_buyer_inquiry)
        has_var_kw = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        call_kwargs: dict[str, Any] = {
            "tenant": tenant,
            "source_kind": "store_dossier",
            "token": token,
            "deck": None,
            **parsed,
        }
        accepted_store_kwargs = False
        if has_var_kw or "store_key" in sig.parameters:
            call_kwargs["store_key"] = store_key
            accepted_store_kwargs = True
        if has_var_kw or "store_name" in sig.parameters:
            call_kwargs["store_name"] = store_name
            accepted_store_kwargs = True

        audit_row = record_public_buyer_inquiry(**call_kwargs)
        if audit_row is not None:
            persisted = True
            inquiry_uuid = str(getattr(audit_row, "uuid", "") or "")
            if not accepted_store_kwargs and getattr(audit_row, "pk", None):
                meta = dict(getattr(audit_row, "metadata", None) or {})
                meta["sourceKind"] = "store_dossier"
                meta["storeKey"] = store_key[:120]
                meta["storeName"] = store_name[:180]
                if not meta.get("retailer"):
                    meta["retailer"] = store_name[:120]
                audit_row.metadata = meta
                audit_row.target_type = "store_dossier"
                audit_row.target_id = f"store:{tenant.id}:{store_key}"[:100]
                audit_row.save(update_fields=["metadata", "target_type", "target_id"])
    except Exception:  # noqa: BLE001
        logger.exception(
            "store dossier buyer inquiry audit persist failed tenant=%s store=%s",
            tenant.id,
            store_key,
        )

    recipients: list[str] = []
    raw_recips = getattr(tenant, "recap_recipient_emails", None) or ""
    if isinstance(raw_recips, str):
        recipients.extend(parse_recipient_emails(raw_recips))
    elif isinstance(raw_recips, (list, tuple)):
        recipients.extend(str(e) for e in raw_recips if e)

    sent = send_public_buyer_inquiry(
        brand_name=tenant.name or "Spark Brand",
        source_label=f"Store Dossier: {store_name}",
        recipients=recipients,
        **parsed,
    )
    if not sent and not persisted:
        return _no_store_json(
            {
                "ok": False,
                "error": "send_failed",
                "message": "We couldn't send your inquiry right now. Please try again in a moment.",
            },
            status=503,
        )
    return _no_store_json(
        {
            "ok": True,
            "inquiryUuid": inquiry_uuid,
            "message": "Request sent — the brand team will follow up shortly.",
        }
    )


@require_GET
def public_photo_album_view(request: HttpRequest, token: str) -> JsonResponse:
    """Client/buyer-safe read-only Curated Photo Album resolved from signed token."""
    from brand_insights.photo_wall import resolve_deck_photos
    from tenants.models import Tenant

    try:
        data = signing.loads(
            token, salt=PHOTO_ALBUM_SALT, max_age=SHARE_MAX_AGE_SECONDS
        )
    except signing.SignatureExpired:
        return _no_store_json(
            {"ok": False, "error": "expired", "message": "This photo album link has expired."},
            status=410,
        )
    except signing.BadSignature:
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid photo album link."},
            status=400,
        )

    if not isinstance(data, dict) or not data.get("t") or not isinstance(data.get("ids"), list):
        return _no_store_json(
            {"ok": False, "error": "invalid", "message": "Invalid photo album payload."},
            status=400,
        )

    tenant_id = int(data["t"])
    security_log.note(tenant_id=tenant_id)
    photo_ids = [str(pid) for pid in data["ids"][:48] if pid]
    tenant = Tenant.objects.prefetch_related("themes").filter(id=tenant_id).first()
    if tenant is None:
        return _no_store_json(
            {"ok": False, "error": "not_found", "message": "Photo album not found."},
            status=404,
        )

    _validated, photos = resolve_deck_photos(
        tenant_id, requested_photo_ids=photo_ids, max_photos=48, skip_missing=True
    )
    return _no_store_json(
        {
            "ok": True,
            "brand": _brand_header(tenant),
            "title": str(data.get("title") or f"{tenant.name} Field Photo Album"),
            "note": str(data.get("note") or ""),
            "createdAt": str(data.get("createdAt") or ""),
            "photos": [
                {
                    "id": str(p.get("id") or ""),
                    "url": str(p.get("url") or ""),
                    "category": str(p.get("category") or ""),
                    "caption": str(p.get("caption") or ""),
                    "store": str(p.get("store") or ""),
                    "retailer": str(p.get("retailer") or ""),
                    "market": str(p.get("market") or ""),
                    "state": str(p.get("state") or ""),
                    "eventDate": str(p.get("event_date") or ""),
                }
                for p in photos
                if p.get("url")
            ],
        }
    )
