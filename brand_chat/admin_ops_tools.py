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
5. ``ops_ba_schedule_conflicts`` — upcoming cross-brand BA double-bookings,
   <30m tight turnarounds, and >=40h weekly overtime warnings across active brands.
6. ``ops_clean_recap_triage_queue`` — cross-brand pending recap review queue split
   into Clean (ready for bulk approval) vs Needs Eyes with oldest queue age in hours.
7. ``ops_ba_reliability_lookup`` — unified staff-only BA reliability scorecard
   (show-up %, on-time clock-in %, recap-on-time %, drops/claims, open flags, ratings).
8. ``ops_unbilled_revenue_summary`` — agency-wide completed unbilled events and
   estimated billable revenue rollup ready to invoice.
9. ``ops_ai_spend_status`` — read-only OpenAI spend, cache-hit %, cap state, and
   top callers across the last 24h and 7d.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time as dtime, timedelta
from types import SimpleNamespace
from urllib.parse import urlparse

from django.db.models import Count, Exists, OuterRef, Q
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
    base_qs = (
        Event.objects.filter(
            active_event_q(""),
            start_time__gte=start_dt,
            start_time__lte=end_dt,
            co_activation_host__isnull=True,
            tenant_id__in=Tenant.active().values("id"),
        )
        .annotate(_has_ba=Exists(has_approved_ba))
        .filter(_has_ba=False)
    )
    if tenant_only:
        base_qs = base_qs.filter(tenant_id=ctx.tenant_id)

    # Aggregate true total, by_brand, and brands_affected across the FULL
    # queryset before slicing sample rows.
    by_brand: dict[str, int] = {}
    total = 0
    for row in base_qs.values("tenant__name").annotate(cnt=Count("id")):
        bname = row.get("tenant__name") or "Unknown"
        cnt = int(row.get("cnt") or 0)
        by_brand[bname] = by_brand.get(bname, 0) + cnt
        total += cnt

    rows = []
    for ev in (
        base_qs.select_related("tenant", "retailer", "state")
        .order_by("start_time")[:30]
    ):
        bname = ev.tenant.name if ev.tenant else "Unknown"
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
        total,
    )


def ops_recap_sla_breaches(ctx: mcp.ToolContext, args: dict) -> tuple[dict, int]:
    """Cross-brand SLA breaches: pending requests >72h, missing recaps >72h, unapproved recaps >72h."""
    from events.missing_recaps_gate import missing_recaps_disabled_for_tenant
    from events.models import Request
    from recaps.filed import (
        custom_filed_q,
        legacy_filed_q,
        missing_recap_events_queryset,
    )
    from recaps.models import CustomRecap, Recap
    from tenants.models import Tenant

    now = timezone.now()
    sla_hours = max(12, min(336, int(args.get("sla_hours") or 72)))
    cutoff = now - timedelta(hours=sla_hours)
    tenant_only = bool(args.get("current_brand_only"))
    opt_tid = ctx.tenant_id if tenant_only else None
    active_tenant_ids = Tenant.active().values("id")

    # 1. Pending approval requests older than sla_hours (full-queryset counts)
    req_base_qs = Request.objects.filter(
        deleted_at__isnull=True,
        tenant_id__in=active_tenant_ids,
        status__slug__in=("pending", "queue"),
        created_at__lte=cutoff,
    )
    if opt_tid is not None:
        req_base_qs = req_base_qs.filter(tenant_id=opt_tid)

    req_by_brand: dict[str, int] = {}
    req_total = 0
    for row in req_base_qs.values("tenant__name").annotate(cnt=Count("id")):
        bname = row.get("tenant__name") or "Unknown"
        cnt = int(row.get("cnt") or 0)
        req_by_brand[bname] = req_by_brand.get(bname, 0) + cnt
        req_total += cnt

    req_sample = []
    for r in (
        req_base_qs.select_related("tenant", "retailer")
        .order_by("created_at")[:25]
    ):
        bname = r.tenant.name if r.tenant else "Unknown"
        req_sample.append(
            {
                "brand": bname,
                "request_uuid": str(r.uuid),
                "name": r.name or (r.retailer.name if r.retailer else "Request"),
                "created_at": r.created_at.isoformat()[:10],
            }
        )

    # 2. Completed shifts missing a filed recap > sla_hours (full-queryset counts)
    missing_base_qs = missing_recap_events_queryset(
        lookback_days=30, tenant_id=opt_tid
    ).filter(end_time__lte=cutoff, tenant_id__in=active_tenant_ids)

    missing_by_brand: dict[str, int] = {}
    missing_total = 0
    # Keep "id" in values_list so missing_recap_events_queryset's Max()
    # annotation stays grouped per Event rather than collapsing per tenant.
    for _ev_id, bname, slug, req_slug in missing_base_qs.values_list(
        "id", "tenant__name", "tenant__slug", "tenant__request_url_name"
    ):
        if (slug or req_slug) and missing_recaps_disabled_for_tenant(
            SimpleNamespace(slug=slug, request_url_name=req_slug)
        ):
            continue
        label = bname or "Unknown"
        missing_by_brand[label] = missing_by_brand.get(label, 0) + 1
        missing_total += 1

    missing_rows = []
    for ev in (
        missing_base_qs.select_related("tenant", "retailer")
        .order_by("end_time")[:40]
    ):
        if ev.tenant and missing_recaps_disabled_for_tenant(ev.tenant):
            continue
        bname = ev.tenant.name if ev.tenant else "Unknown"
        if len(missing_rows) < 20:
            missing_rows.append(
                {
                    "brand": bname,
                    "event_uuid": str(ev.uuid),
                    "event_name": ev.name or (ev.retailer.name if ev.retailer else "Event"),
                    "date": ev.date.isoformat()[:10] if ev.date else "",
                }
            )

    # 3. Unapproved filed recaps waiting review > sla_hours (exclude empty stubs)
    custom_unapp = CustomRecap.objects.filter(
        custom_filed_q(),
        approved=False,
        archived_at__isnull=True,
        tenant_id__in=active_tenant_ids,
        created_at__lte=cutoff,
    )
    legacy_unapp = Recap.objects.filter(
        legacy_filed_q(),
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
            "missing_recaps_breaching_sla": missing_total,
            "missing_recaps_by_brand": [
                {"brand": k, "count": v}
                for k, v in sorted(missing_by_brand.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
            "missing_recaps_sample": missing_rows[:10],
            "unapproved_recaps_breaching_sla": unapproved_overdue,
        },
        req_total + missing_total + unapproved_overdue,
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


WEEKLY_OVERTIME_THRESHOLD_HOURS = 40.0


def ops_ba_schedule_conflicts(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Cross-brand BA double-bookings, <30m tight turnarounds, and >=40h weekly overtime."""
    from ambassadors.models import AmbassadorEvent
    from events.calendar_staffing import (
        CROSS_BRAND_TIGHT_TURNAROUND_MIN,
        _classify_shift_conflict,
        _event_scheduled_hours,
        _format_hhmm_window,
        _shift_bounds_utc,
        _user_display_name,
    )
    from events.cancelled import active_event_q, event_is_called_off
    from events.venue_day import venue_local_date
    from jobs.models import Job
    from staffing.conflicts import (
        ASSUMED_SHIFT_HOURS,
        MIN_TRAVEL_BUFFER_MINUTES,
        _norm_address,
    )
    from tenants.models import Tenant

    today = mcp._ops_today()
    raw_days = args.get("days_ahead")
    try:
        days_ahead = max(1, min(30, int(raw_days if raw_days is not None else 7)))
    except (TypeError, ValueError):
        days_ahead = 7
    tenant_only = bool(args.get("current_brand_only"))

    start_d = today
    end_d = today + timedelta(days=days_ahead)
    # Expand to full Mon–Sun ISO weeks covering [start_d, end_d] for >=40h overtime.
    week_lo = start_d - timedelta(days=start_d.weekday())
    week_hi = end_d + timedelta(days=(6 - end_d.weekday()))
    buf_lo = week_lo - timedelta(days=1)
    buf_hi = week_hi + timedelta(days=1)

    bookings = list(
        AmbassadorEvent.objects.select_related(
            "ambassador",
            "ambassador__user",
            "event",
            "event__tenant",
            "event__timezone",
            "event__status",
            "event__request",
            "event__request__status",
            "event__retailer",
        )
        .filter(
            active_event_q("event__"),
            ~Q(event__status__slug="archived"),
            ~Q(event__request__status__slug="archived"),
            is_approved=True,
            ambassador__isnull=False,
            event__isnull=False,
            event__co_activation_host__isnull=True,
            event__tenant_id__in=Tenant.active().values("id"),
        )
        .filter(
            Q(event__start_time__date__range=(buf_lo, buf_hi))
            | Q(
                event__start_time__isnull=True,
                event__date__date__range=(buf_lo, buf_hi),
            )
        )
        .order_by("event__start_time", "event__date", "id")
    )

    event_ids = sorted({int(ae.event_id) for ae in bookings if ae.event_id})
    job_hours_by_event: dict[int, float] = {}
    if event_ids:
        for ev_id, tot_hrs in (
            Job.objects.filter(event_id__in=event_ids, deleted_at__isnull=True)
            .order_by("created_at", "id")
            .values_list("event_id", "total_hours")
        ):
            if ev_id is not None and tot_hrs is not None and float(tot_hrs) > 0:
                job_hours_by_event[int(ev_id)] = float(tot_hrs)

    shifts_by_amb: dict[int, list[tuple[object, object]]] = defaultdict(list)
    amb_meta: dict[int, tuple[str, str]] = {}
    seen_amb_ev: set[tuple[int, int]] = set()

    for ae in bookings:
        ev = getattr(ae, "event", None)
        amb = getattr(ae, "ambassador", None)
        if ev is None or amb is None or not getattr(ev, "id", None):
            continue
        if event_is_called_off(ev):
            continue
        apk = int(amb.id)
        epk = int(ev.id)
        if (apk, epk) in seen_amb_ev:
            continue
        ev_day = venue_local_date(ev)
        if ev_day is None or not (week_lo <= ev_day <= week_hi):
            continue
        seen_amb_ev.add((apk, epk))
        if apk not in amb_meta:
            amb_meta[apk] = (
                str(amb.uuid),
                _user_display_name(getattr(amb, "user", None)) or "Ambassador",
            )
        shifts_by_amb[apk].append((ev_day, ev))

    double_bookings: list[dict] = []
    tight_turnarounds: list[dict] = []
    overtime_warnings: list[dict] = []
    affected_amb_ids: set[int] = set()
    tight_min = min(CROSS_BRAND_TIGHT_TURNAROUND_MIN, MIN_TRAVEL_BUFFER_MINUTES)

    def _ev_addr(ev) -> str:
        addr = _norm_address(getattr(ev, "address", None))
        if not addr and getattr(ev, "request_id", None):
            addr = _norm_address(
                getattr(getattr(ev, "request", None), "address", None)
            )
        return addr

    def _ev_brand(ev) -> str:
        return (
            getattr(getattr(ev, "tenant", None), "name", None) or "Unknown"
        ).strip()

    def _ev_label(ev) -> str:
        return (
            getattr(ev, "name", None)
            or getattr(getattr(ev, "retailer", None), "name", None)
            or "Shift"
        ).strip()

    for apk, day_events in shifts_by_amb.items():
        amb_uuid, ba_name = amb_meta[apk]

        # 1. Pairwise overlap & <30m tight-turnaround scan inside [start_d, end_d].
        timed: list[tuple[object, object, datetime, datetime]] = []
        for ev_day, ev in day_events:
            s_utc, e_utc = _shift_bounds_utc(ev)
            if s_utc is None or e_utc is None:
                continue
            if e_utc == s_utc:
                hrs = _event_scheduled_hours(ev, job_hours_by_event) or float(
                    ASSUMED_SHIFT_HOURS
                )
                e_utc = s_utc + timedelta(hours=hrs)
            timed.append((ev_day, ev, s_utc, e_utc))
        timed.sort(key=lambda item: (item[2], item[3], int(item[1].id)))

        for i in range(len(timed)):
            day_a, ev_a, a_start, a_end = timed[i]
            for j in range(i + 1, len(timed)):
                day_b, ev_b, b_start, b_end = timed[j]
                if (b_start - a_end).total_seconds() >= tight_min * 60:
                    break
                # Only report conflicts touching the requested [start_d, end_d] window.
                if not (
                    (start_d <= day_a <= end_d) or (start_d <= day_b <= end_d)
                ):
                    continue
                if tenant_only and (
                    ev_a.tenant_id != ctx.tenant_id
                    and ev_b.tenant_id != ctx.tenant_id
                ):
                    continue
                kind_gap = _classify_shift_conflict(a_start, a_end, b_start, b_end)
                if kind_gap is None:
                    continue
                kind, gap_min = kind_gap
                cross_brand = ev_a.tenant_id != ev_b.tenant_id
                if kind == "tight" and not cross_brand:
                    addr_a, addr_b = _ev_addr(ev_a), _ev_addr(ev_b)
                    if addr_a and addr_b and addr_a == addr_b:
                        continue
                entry = {
                    "ambassador_uuid": amb_uuid,
                    "ambassador_name": ba_name,
                    "date": min(day_a, day_b).isoformat(),
                    "cross_brand": cross_brand,
                    "brand_a": _ev_brand(ev_a),
                    "event_a_uuid": str(ev_a.uuid),
                    "event_a_name": _ev_label(ev_a),
                    "window_a": _format_hhmm_window(ev_a),
                    "brand_b": _ev_brand(ev_b),
                    "event_b_uuid": str(ev_b.uuid),
                    "event_b_name": _ev_label(ev_b),
                    "window_b": _format_hhmm_window(ev_b),
                }
                affected_amb_ids.add(apk)
                if kind == "overlap":
                    double_bookings.append(entry)
                else:
                    entry["gap_minutes"] = gap_min
                    tight_turnarounds.append(entry)

        # 2. Weekly >=40h overtime scan across all active brands (Mon–Sun weeks).
        by_week: dict[object, list[tuple[object, float]]] = defaultdict(list)
        for ev_day, ev in day_events:
            wk_mon = ev_day - timedelta(days=ev_day.weekday())
            hrs = _event_scheduled_hours(ev, job_hours_by_event)
            if hrs <= 0:
                hrs = float(ASSUMED_SHIFT_HOURS)
            by_week[wk_mon].append((ev, hrs))

        for wk_mon, wk_items in by_week.items():
            wk_sun = wk_mon + timedelta(days=6)
            if wk_sun < start_d or wk_mon > end_d:
                continue
            wk_hours = round(sum(h for _, h in wk_items), 2)
            if wk_hours < WEEKLY_OVERTIME_THRESHOLD_HOURS:
                continue
            if tenant_only and not any(
                ev.tenant_id == ctx.tenant_id for ev, _ in wk_items
            ):
                continue
            brands = sorted({_ev_brand(ev) for ev, _ in wk_items})
            affected_amb_ids.add(apk)
            overtime_warnings.append(
                {
                    "ambassador_uuid": amb_uuid,
                    "ambassador_name": ba_name,
                    "week_start": wk_mon.isoformat(),
                    "week_end": wk_sun.isoformat(),
                    "total_hours": wk_hours,
                    "overtime_hours": round(
                        wk_hours - WEEKLY_OVERTIME_THRESHOLD_HOURS, 2
                    ),
                    "shift_count": len(wk_items),
                    "brands": brands,
                    "cross_brand": len(brands) > 1,
                }
            )

    double_bookings.sort(key=lambda r: (r["date"], r["ambassador_name"]))
    tight_turnarounds.sort(
        key=lambda r: (r["gap_minutes"], r["date"], r["ambassador_name"])
    )
    overtime_warnings.sort(
        key=lambda r: (-r["total_hours"], r["week_start"], r["ambassador_name"])
    )

    total_issues = (
        len(double_bookings) + len(tight_turnarounds) + len(overtime_warnings)
    )
    return (
        {
            "window": f"next {days_ahead} days",
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "tight_turnaround_threshold_minutes": tight_min,
            "overtime_threshold_hours": WEEKLY_OVERTIME_THRESHOLD_HOURS,
            "total_conflicts": len(double_bookings) + len(tight_turnarounds),
            "double_bookings_count": len(double_bookings),
            "tight_turnarounds_count": len(tight_turnarounds),
            "overtime_warnings_count": len(overtime_warnings),
            "ambassadors_affected": len(affected_amb_ids),
            "double_bookings": double_bookings[:25],
            "tight_turnarounds": tight_turnarounds[:25],
            "overtime_warnings": overtime_warnings[:25],
        },
        total_issues,
    )


def ops_clean_recap_triage_queue(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Cross-brand (or active-brand) pending recap triage queue: Clean vs Needs Eyes."""
    from recaps.ops_clean_queue import (
        build_ops_clean_recap_queue,
        pending_custom_tenant_rollup_qs,
        pending_legacy_tenant_rollup_qs,
    )

    now = timezone.now()
    tenant_only = bool(args.get("current_brand_only"))
    groups = list(build_ops_clean_recap_queue(now=now) or [])
    if tenant_only:
        groups = [g for g in groups if str(g.tenant_id) == str(ctx.tenant_id)]

    matched_tids = {str(g.tenant_id) for g in groups}
    oldest_dt_overall: datetime | None = None
    brand_oldest_dt: dict[str, datetime] = {}
    if matched_tids:
        try:
            for qs, id_key in (
                (pending_custom_tenant_rollup_qs(), "tenant_id"),
                (pending_legacy_tenant_rollup_qs(), "event__tenant_id"),
            ):
                for row in qs:
                    tid_str = str(row.get(id_key) or "")
                    if tid_str not in matched_tids:
                        continue
                    odt = row.get("oldest")
                    if odt is None:
                        continue
                    prev_brand = brand_oldest_dt.get(tid_str)
                    if prev_brand is None or odt < prev_brand:
                        brand_oldest_dt[tid_str] = odt
                    if oldest_dt_overall is None or odt < oldest_dt_overall:
                        oldest_dt_overall = odt
        except RuntimeError as exc:
            if "Database access not allowed" not in str(exc):
                raise
        except Exception:  # noqa: BLE001
            pass

    clean_count = sum(int(g.clean_count or 0) for g in groups)
    needs_eyes_count = sum(int(g.needs_eyes_count or 0) for g in groups)
    total_pending = sum(int(g.total_pending_count or 0) for g in groups)

    if oldest_dt_overall is not None:
        oldest_age_hours = round(
            max(0.0, (now - oldest_dt_overall).total_seconds() / 3600.0), 1
        )
    elif groups:
        max_days = max(int(g.oldest_pending_days or 0) for g in groups)
        oldest_age_hours = round(float(max_days) * 24.0, 1)
    else:
        oldest_age_hours = 0.0

    by_brand: list[dict] = []
    for g in groups[:25]:
        tid_str = str(g.tenant_id)
        b_odt = brand_oldest_dt.get(tid_str)
        b_age_hours = (
            round(max(0.0, (now - b_odt).total_seconds() / 3600.0), 1)
            if b_odt is not None
            else round(float(g.oldest_pending_days or 0) * 24.0, 1)
        )
        by_brand.append(
            {
                "tenant_id": tid_str,
                "brand": g.tenant_name,
                "clean_count": int(g.clean_count or 0),
                "needs_eyes_count": int(g.needs_eyes_count or 0),
                "total_pending": int(g.total_pending_count or 0),
                "oldest_pending_days": int(g.oldest_pending_days or 0),
                "oldest_age_hours": b_age_hours,
                "sample_recap_uuids": list(g.sample_recap_uuids or [])[:5],
            }
        )

    return (
        {
            "scope": "current_brand" if tenant_only else "all_brands",
            "brand": ctx.tenant_name if tenant_only else "All active brands",
            "clean_count": clean_count,
            "needs_eyes_count": needs_eyes_count,
            "total_pending": total_pending,
            "oldest_age_hours": oldest_age_hours,
            "brands_with_pending": len(groups),
            "brands_ready_for_bulk_approve": sum(
                1 for g in groups if int(g.clean_count or 0) > 0
            ),
            "by_brand": by_brand,
        },
        total_pending,
    )


def ops_ba_reliability_lookup(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Unified staff-only BA reliability scorecard lookup (optionally filtered by brand)."""
    from ambassadors.reliability import build_unified_ba_reliability_scorecard
    from tenants.models import Tenant

    try:
        days = max(1, min(365, int(args.get("days") or 90)))
    except (TypeError, ValueError):
        days = 90
    try:
        limit = max(1, min(100, int(args.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    tenant_only = bool(args.get("current_brand_only"))
    brand_query = str(args.get("brand") or "").strip()

    tenant_id: int | None = None
    brand_label = "All active brands"
    scope = "all_brands"
    if tenant_only:
        tenant_id = ctx.tenant_id
        brand_label = ctx.tenant_name
        scope = "current_brand"
    elif brand_query:
        matched = (
            Tenant.active().filter(name__icontains=brand_query).order_by("id").first()
        )
        if matched is None:
            return (
                {
                    "scope": "brand_filter",
                    "brand": brand_query,
                    "days": days,
                    "total_returned": 0,
                    "ambassadors": [],
                    "note": f"No active brand matched '{brand_query}'.",
                },
                0,
            )
        tenant_id = int(matched.id)
        brand_label = matched.name
        scope = "brand_filter"

    rows = list(
        build_unified_ba_reliability_scorecard(
            tenant_id=tenant_id,
            days=days,
            limit=limit,
        )
        or []
    )
    return (
        {
            "scope": scope,
            "brand": brand_label,
            "days": days,
            "total_returned": len(rows),
            "ambassadors": rows[:limit],
        },
        len(rows),
    )


def ops_unbilled_revenue_summary(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Agency-wide (or active-brand) completed unbilled events and estimated revenue rollup."""
    from datetime import date as _date

    from billing.schema import compute_unbilled_revenue_rollup
    from utils.graphql.mixins import resolve_id_to_int

    today = mcp._ops_today()
    raw_start = str(args.get("start_date") or "").strip()
    raw_end = str(args.get("end_date") or "").strip()
    try:
        end_d = _date.fromisoformat(raw_end) if raw_end else today
    except ValueError as exc:
        raise mcp.ToolInputError("end_date must be YYYY-MM-DD.") from exc
    try:
        start_d = (
            _date.fromisoformat(raw_start)
            if raw_start
            else (end_d - timedelta(days=89))
        )
    except ValueError as exc:
        raise mcp.ToolInputError("start_date must be YYYY-MM-DD.") from exc
    if end_d < start_d:
        raise mcp.ToolInputError("end_date must be on or after start_date.")
    try:
        limit = max(1, min(50, int(args.get("limit") or 20)))
    except (TypeError, ValueError):
        limit = 20
    tenant_only = bool(args.get("current_brand_only"))

    rollup = compute_unbilled_revenue_rollup(start_d, end_d)
    rows = list(getattr(rollup, "rows", None) or [])
    if tenant_only:
        filtered = []
        for row in rows:
            matched_id: int | None = None
            try:
                matched_id = int(resolve_id_to_int(str(row.tenant_id)))
            except Exception:  # noqa: BLE001
                matched_id = None
            if (
                matched_id is not None and matched_id == ctx.tenant_id
            ) or (
                matched_id is None
                and str(row.tenant_name or "").strip().casefold()
                == str(ctx.tenant_name or "").strip().casefold()
            ):
                filtered.append(row)
        rows = filtered

    total_events = sum(int(r.unbilled_events_count or 0) for r in rows)
    total_revenue = round(sum(float(r.estimated_revenue or 0.0) for r in rows), 2)
    brands = [
        {
            "tenant_id": str(r.tenant_id),
            "brand": str(r.tenant_name),
            "unbilled_events_count": int(r.unbilled_events_count or 0),
            "estimated_revenue": round(float(r.estimated_revenue or 0.0), 2),
            "earliest_date": r.earliest_date,
            "latest_date": r.latest_date,
        }
        for r in rows[:limit]
    ]
    return (
        {
            "scope": "current_brand" if tenant_only else "all_brands",
            "start_date": start_d.isoformat(),
            "end_date": end_d.isoformat(),
            "ready_to_invoice_brands": len(rows),
            "total_unbilled_events": total_events,
            "total_estimated_revenue": total_revenue,
            "brands": brands,
        },
        total_events,
    )


def ops_ai_spend_status(
    ctx: mcp.ToolContext, args: dict
) -> tuple[dict, int]:
    """Read-only OpenAI spend, cache-hit %, cap state, and top callers (24h & 7d)."""
    from utils.ai_telemetry import get_ai_telemetry_snapshot

    snap_24h = get_ai_telemetry_snapshot(hours=24) or {}
    snap_7d = get_ai_telemetry_snapshot(hours=168) or {}

    def _summarize(snap: dict) -> dict:
        return {
            "window_hours": int(snap.get("windowHours") or 0),
            "calls": int(snap.get("calls") or 0),
            "errors": int(snap.get("errors") or 0),
            "fallbacks": int(snap.get("fallbacks") or 0),
            "input_tokens": int(snap.get("inputTokens") or 0),
            "cached_tokens": int(snap.get("cachedTokens") or 0),
            "output_tokens": int(snap.get("outputTokens") or 0),
            "reasoning_tokens": int(snap.get("reasoningTokens") or 0),
            "cache_hit_rate_pct": float(snap.get("cacheHitRatePct") or 0.0),
            "flex_share_pct": float(snap.get("flexSharePct") or 0.0),
            "avg_latency_ms": int(snap.get("avgLatencyMs") or 0),
            "spend_usd": float(snap.get("windowSpendUsd") or 0.0),
            "top_features": list(snap.get("byFeature") or [])[:8],
            "top_models": list(snap.get("byModel") or [])[:8],
            "top_tenants": list(snap.get("byTenant") or [])[:8],
        }

    return (
        {
            "daily_spend_usd": float(snap_24h.get("dailySpendUsd") or 0.0),
            "daily_cap_usd": float(snap_24h.get("dailyCapUsd") or 0.0),
            "cap_exceeded": bool(snap_24h.get("capExceeded")),
            "store_disabled": bool(snap_24h.get("storeDisabled", True)),
            "prompt_cache_retention": str(snap_24h.get("promptCacheRetention") or ""),
            "last_24h": _summarize(snap_24h),
            "last_7d": _summarize(snap_7d),
        },
        int(snap_24h.get("calls") or 0),
    )
