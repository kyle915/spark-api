"""Admin-only Cross-Brand Ops AI tools for Ask Spark (Admin Portal only).

NEVER registered in ``spark_mcp.tools.TOOLS`` and NEVER exposed to brand
clients or when an admin is previewing the Client Portal host
(``client.igniteproductions.co`` / ``spark.igniteproductions.co``).

Covers:
1. ``ops_unstaffed_weekend_shifts`` — upcoming weekend (or N-day) shifts with no
   approved brand ambassador assigned.
2. ``ops_recap_sla_breaches`` — missing recaps (>72h), unapproved recaps (>72h),
   and pending approval requests open >72h across brands.
3. ``ops_low_stock_runway_portfolio`` — cross-brand markets with <=2 weeks of
   estimated sample stock runway or below low-stock threshold.
4. ``ops_overdue_kits_and_compliance_queue`` — overdue demo kits held by BAs +
   pending/expiring/expired compliance credential counts and top items.
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta
from urllib.parse import urlparse

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from spark_mcp import tools as mcp


def is_client_portal_request(request) -> bool:
    """Return True when the request originates from the client portal host."""
    if request is None:
        return False
    headers = getattr(request, "headers", None) or {}
    meta = getattr(request, "META", None) or {}
    candidates = (
        headers.get("Origin") or meta.get("HTTP_ORIGIN") or "",
        headers.get("Referer") or meta.get("HTTP_REFERER") or "",
    )
    for raw in candidates:
        raw = str(raw).strip()
        if not raw:
            continue
        try:
            host = (urlparse(raw).hostname or "").lower()
        except ValueError:
            host = ""
        if host.startswith("client.") or host.startswith("spark."):
            return True
    return False


def _upcoming_weekend_bounds(today) -> tuple:
    """Return (Friday, Sunday) dates for the current or upcoming weekend."""
    # weekday(): Mon=0 .. Fri=4, Sat=5, Sun=6
    wd = today.weekday()
    if wd <= 4:
        fri = today + timedelta(days=4 - wd)
        sun = fri + timedelta(days=2)
    elif wd == 5:
        fri = today
        sun = today + timedelta(days=1)
    else:
        fri = today
        sun = today
    return fri, sun


def ops_unstaffed_weekend_shifts(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Cross-brand unstaffed upcoming weekend (or next N days) shifts."""
    from ambassadors.models import AmbassadorEvent
    from events.cancelled import active_event_q
    from events.models import Event
    from tenants.models import Tenant

    today = mcp._ops_today()
    days_ahead = args.get("days_ahead")
    scope = str(args.get("scope") or "weekend").strip().lower()
    tenant_only = bool(args.get("current_brand_only"))

    if scope == "upcoming" or (isinstance(days_ahead, int) and days_ahead > 0):
        n_days = max(1, min(30, int(days_ahead or 7)))
        start_d = today
        end_d = today + timedelta(days=n_days)
        window_label = f"next {n_days} days"
    else:
        start_d, end_d = _upcoming_weekend_bounds(today)
        window_label = f"upcoming weekend ({start_d.isoformat()} to {end_d.isoformat()})"

    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(start_d, dtime.min), tz)
    end_dt = timezone.make_aware(datetime.combine(end_d, dtime.max), tz)

    has_approved_ba = AmbassadorEvent.objects.filter(
        event_id=OuterRef("pk"), is_approved=True
    )
    qs = (
        Event.objects.filter(
            active_event_q(""),
            start_time__gte=start_dt,
            start_time__lte=end_dt,
            co_activation_host__isnull=True,
            tenant_id__in=Tenant.active().values("id"),
        )
        .annotate(_has_ba=Exists(has_approved_ba))
        .filter(_has_ba=False)
        .select_related("tenant", "retailer", "state")
        .order_by("start_time")
    )
    if tenant_only:
        qs = qs.filter(tenant_id=ctx.tenant_id)

    total = qs.count()
    rows = []
    by_brand: dict[str, int] = {}
    for ev in qs[:30]:
        bname = ev.tenant.name if ev.tenant else "Unknown"
        by_brand[bname] = by_brand.get(bname, 0) + 1
        rows.append(
            {
                "brand": bname,
                "event_uuid": str(ev.uuid),
                "event_name": ev.name or (ev.retailer.name if ev.retailer else "Shift"),
                "date": ev.date.isoformat()[:10] if ev.date else "",
                "state": ev.state.code if ev.state else "",
            }
        )

    brand_summary = [
        {"brand": k, "unstaffed_shifts": v}
        for k, v in sorted(by_brand.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return (
        {
            "window": window_label,
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "total_unstaffed_shifts": total,
            "brands_affected": len(by_brand),
            "by_brand": brand_summary[:15],
            "shifts": rows,
        },
        len(rows),
    )


def ops_recap_sla_breaches(ctx: mcp.ToolContext, args: dict) -> tuple[dict, int]:
    """Cross-brand SLA breaches: pending requests >72h, missing recaps >72h, unapproved recaps >72h."""
    from events.missing_recaps_gate import missing_recaps_disabled_for_tenant
    from events.models import Request
    from recaps.filed import missing_recap_events_queryset
    from recaps.models import CustomRecap, Recap
    from tenants.models import Tenant

    now = timezone.now()
    sla_hours = max(12, min(336, int(args.get("sla_hours") or 72)))
    cutoff = now - timedelta(hours=sla_hours)
    tenant_only = bool(args.get("current_brand_only"))
    opt_tid = ctx.tenant_id if tenant_only else None
    active_tenant_ids = Tenant.active().values("id")

    # 1. Pending approval requests older than sla_hours
    req_qs = Request.objects.filter(
        deleted_at__isnull=True,
        tenant_id__in=active_tenant_ids,
        status__slug__in=("pending", "queue"),
        created_at__lte=cutoff,
    ).select_related("tenant", "retailer")
    if opt_tid is not None:
        req_qs = req_qs.filter(tenant_id=opt_tid)
    req_total = req_qs.count()
    req_by_brand: dict[str, int] = {}
    req_sample = []
    for r in req_qs.order_by("created_at")[:25]:
        bname = r.tenant.name if r.tenant else "Unknown"
        req_by_brand[bname] = req_by_brand.get(bname, 0) + 1
        req_sample.append(
            {
                "brand": bname,
                "request_uuid": str(r.uuid),
                "name": r.name or (r.retailer.name if r.retailer else "Request"),
                "created_at": r.created_at.isoformat()[:10],
            }
        )

    # 2. Completed shifts missing a filed recap > sla_hours
    missing_qs = (
        missing_recap_events_queryset(lookback_days=30, tenant_id=opt_tid)
        .filter(end_time__lte=cutoff, tenant_id__in=active_tenant_ids)
        .select_related("tenant", "retailer")
    )
    missing_rows = []
    missing_by_brand: dict[str, int] = {}
    for ev in missing_qs.order_by("end_time")[:40]:
        if ev.tenant and missing_recaps_disabled_for_tenant(ev.tenant):
            continue
        bname = ev.tenant.name if ev.tenant else "Unknown"
        missing_by_brand[bname] = missing_by_brand.get(bname, 0) + 1
        if len(missing_rows) < 20:
            missing_rows.append(
                {
                    "brand": bname,
                    "event_uuid": str(ev.uuid),
                    "event_name": ev.name or (ev.retailer.name if ev.retailer else "Event"),
                    "date": ev.date.isoformat()[:10] if ev.date else "",
                }
            )

    # 3. Unapproved recaps waiting review > sla_hours
    custom_unapp = CustomRecap.objects.filter(
        approved=False,
        archived_at__isnull=True,
        tenant_id__in=active_tenant_ids,
        created_at__lte=cutoff,
    )
    legacy_unapp = Recap.objects.filter(
        approved=False,
        archived_at__isnull=True,
        event__tenant_id__in=active_tenant_ids,
        created_at__lte=cutoff,
    )
    if opt_tid is not None:
        custom_unapp = custom_unapp.filter(tenant_id=opt_tid)
        legacy_unapp = legacy_unapp.filter(event__tenant_id=opt_tid)
    unapproved_overdue = custom_unapp.count() + legacy_unapp.count()

    return (
        {
            "sla_hours": sla_hours,
            "pending_requests_breaching_sla": req_total,
            "pending_requests_by_brand": [
                {"brand": k, "count": v}
                for k, v in sorted(req_by_brand.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
            "pending_requests_sample": req_sample[:10],
            "missing_recaps_breaching_sla": sum(missing_by_brand.values()),
            "missing_recaps_by_brand": [
                {"brand": k, "count": v}
                for k, v in sorted(missing_by_brand.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
            "missing_recaps_sample": missing_rows[:10],
            "unapproved_recaps_breaching_sla": unapproved_overdue,
        },
        req_total + sum(missing_by_brand.values()) + unapproved_overdue,
    )


def ops_low_stock_runway_portfolio(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Cross-brand markets with <=2 weeks of estimated sample stock runway or low stock."""
    from collections import defaultdict
    from inventory.models import StorageStockItem
    from inventory.service import compute_stock_runway
    from tenants.models import Tenant

    today = mcp._ops_today()
    max_weeks = float(args.get("max_weeks") or 2.0)
    max_weeks = max(0.5, min(8.0, max_weeks))
    tenant_only = bool(args.get("current_brand_only"))

    qs = StorageStockItem.objects.filter(
        tenant_id__in=Tenant.active().values("id")
    ).select_related("tenant", "product")
    if tenant_only:
        qs = qs.filter(tenant_id=ctx.tenant_id)

    by_tenant: dict[int, list[StorageStockItem]] = defaultdict(list)
    tenants_map: dict[int, Tenant] = {}
    for item in qs:
        by_tenant[item.tenant_id].append(item)
        tenants_map[item.tenant_id] = item.tenant

    at_risk = []
    for tid, items in by_tenant.items():
        tenant = tenants_map[tid]
        rw_map = compute_stock_runway(tenant, items, today=today)
        for item in items:
            rw = rw_map.get(item.id) or {}
            wks = rw.get("estimated_weeks_of_supply")
            upcoming = int(rw.get("upcoming_demos_in_market") or 0)
            is_low_runway = upcoming > 0 and wks is not None and float(wks) <= max_weeks
            if not (is_low_runway or item.is_low_stock):
                continue
            at_risk.append(
                {
                    "brand": tenant.name,
                    "market": item.market,
                    "sku": item.sku_label,
                    "quantity_on_hand": item.quantity_on_hand,
                    "unit_type": item.unit_type,
                    "low_stock_threshold": item.low_stock_threshold,
                    "upcoming_demos_60d": upcoming,
                    "estimated_weeks_of_supply": round(float(wks), 1) if wks is not None else None,
                    "projected_runout_date": rw.get("projected_runout_date"),
                    "reason": "low_runway" if is_low_runway else "below_threshold",
                }
            )

    at_risk.sort(
        key=lambda r: (
            r["estimated_weeks_of_supply"]
            if r["estimated_weeks_of_supply"] is not None
            else 999.0,
            r["quantity_on_hand"],
        )
    )
    return (
        {
            "max_weeks_threshold": max_weeks,
            "total_at_risk_items": len(at_risk),
            "brands_affected": len({r["brand"] for r in at_risk}),
            "items": at_risk[:25],
        },
        len(at_risk),
    )


def ops_overdue_kits_and_compliance_queue(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Cross-brand overdue BA demo kits + compliance credential review queue summary."""
    from documents.models import AmbassadorDocument, DocumentStatus, VerificationStatus
    from inventory.models import DemoKitCustody
    from tenants.models import Tenant

    today = mcp._ops_today()
    expiring_cutoff = today + timedelta(days=30)
    tenant_only = bool(args.get("current_brand_only"))

    kits_qs = DemoKitCustody.objects.filter(
        status__in=DemoKitCustody.ACTIVE_BA_HOLD_STATUSES,
        return_due_at__isnull=False,
        return_due_at__lte=today,
        tenant_id__in=Tenant.active().values("id"),
    ).select_related("tenant", "ambassador__user")
    if tenant_only:
        kits_qs = kits_qs.filter(tenant_id=ctx.tenant_id)

    overdue_kits = []
    for k in kits_qs.order_by("return_due_at")[:20]:
        u = k.ambassador.user if k.ambassador else None
        ba_name = (
            f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
            or getattr(u, "email", "")
            or "Unassigned"
        )
        days_overdue = (today - k.return_due_at).days if k.return_due_at else 0
        overdue_kits.append(
            {
                "brand": k.tenant.name if k.tenant else "",
                "kit_code": k.kit_code,
                "kit_name": k.kit_name,
                "market": k.market,
                "ambassador_name": ba_name,
                "return_due_at": k.return_due_at.isoformat() if k.return_due_at else "",
                "days_overdue": days_overdue,
            }
        )

    docs_base = AmbassadorDocument.objects.exclude(status=DocumentStatus.ARCHIVED)
    pending_docs = docs_base.filter(
        verification_status=VerificationStatus.PENDING
    ).count()
    expired_docs = docs_base.filter(
        expires_on__isnull=False, expires_on__lt=today
    ).count()
    expiring_soon_docs = docs_base.filter(
        expires_on__isnull=False,
        expires_on__gte=today,
        expires_on__lte=expiring_cutoff,
    ).count()
    urgent_docs = []
    for d in (
        docs_base.filter(
            Q(verification_status=VerificationStatus.PENDING)
            | Q(expires_on__isnull=False, expires_on__lte=expiring_cutoff)
        )
        .select_related("ambassador__user")
        .order_by("expires_on", "-created_at")[:15]
    ):
        u = d.ambassador.user if d.ambassador else None
        ba_name = (
            f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
            or getattr(u, "email", "")
            or "Ambassador"
        )
        urgent_docs.append(
            {
                "ambassador_name": ba_name,
                "doc_type": d.doc_type,
                "title": d.title,
                "verification_status": d.verification_status,
                "expires_on": d.expires_on.isoformat() if d.expires_on else None,
            }
        )

    total = len(overdue_kits) + pending_docs + expired_docs + expiring_soon_docs
    return (
        {
            "overdue_demo_kits_count": kits_qs.count(),
            "overdue_demo_kits": overdue_kits,
            "compliance_pending_review": pending_docs,
            "compliance_expired": expired_docs,
            "compliance_expiring_30d": expiring_soon_docs,
            "compliance_urgent_items": urgent_docs,
        },
        total,
    )
