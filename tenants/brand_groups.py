"""Brand groups: Compare brands tab + per-user access grants.

Every number here is one brand's own figure, computed exactly the way that
brand's dashboard computes it (:func:`conversion_window_totals` — approved,
non-archived, 3rd-party excluded, Retail + On-Premise only). Nothing is
re-derived across brands. Shared traffic (store foot traffic, event
attendance) is never summed across brands: on a co-activation each brand's
recap carries the same shared count.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal, ROUND_HALF_UP
import math
from urllib.parse import quote

import strawberry
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Count, F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from graphql import GraphQLError

from billing.models import Invoice
from events.cancelled import active_event_q
from events.market import market_for
from events.models import Event, Request
from recaps.models import CustomRecap, CustomRecapFile, Recap
from recaps.photo_rank import featured, with_feature_rank
from recaps.tenant_overview import (
    _approved_only,
    _filter_event_window,
    _inclusive_dates_to_window,
    conversion_window_totals,
)
from tenants.models import (
    ARCHIVED_NAME_PREFIX,
    BrandGroup,
    BrandGroupAccess,
    Tenant,
    User,
)
from utils import private_media
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
)

COMPARE_NOTES = [
    "Each brand's numbers are that brand's own recaps — the same figures its dashboard shows.",
    "On a co-activation one shopper can sample more than one brand, so summing "
    "consumers sampled across brands counts sampling moments, not unique people.",
    "Shared traffic (store foot traffic, event attendance) is recorded once per "
    "activation and is never added up across brands.",
    "Conversion is Retail + On-Premise only: units sold ÷ consumers sampled.",
]


def _members(group: BrandGroup) -> list[Tenant]:
    return list(
        Tenant.objects.filter(brand_group_id=group.id)
        .exclude(name__istartswith=ARCHIVED_NAME_PREFIX)
        .order_by("name", "id")
    )


def _brand_row(tenant: Tenant, start: date | None, end: date | None, co_only: bool) -> dict:
    window = _inclusive_dates_to_window(start, end)
    custom = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant.id, archived_at__isnull=True),
            "event__",
            window,
        ),
        "",
    )
    legacy = _approved_only(
        _filter_event_window(
            Recap.objects.filter(event__tenant_id=tenant.id, archived_at__isnull=True),
            "event__",
            window,
        ),
        "",
    )
    co_keys = dict(
        custom.filter(co_activation_key__isnull=False).values_list("id", "co_activation_key")
    )
    if co_only:
        custom = custom.filter(co_activation_key__isnull=False)
        legacy = legacy.none()

    conv = conversion_window_totals(tenant.id, start, end, detail=True)
    rows = conv["recaps"]
    if co_only:
        rows = [r for r in rows if r["kind"] == "custom" and r["id"] in co_keys]
    retail_ids = {(r["kind"], r["id"]) for r in rows}
    counted = [r for r in rows if r["counted"]]
    sampled = sum(int(r["base"] or 0) for r in counted)
    units = sum(int(r["units"] or 0) for r in counted)

    total = custom.count() + legacy.count()
    return {
        "tenant_pk": tenant.id,
        "name": tenant.name,
        "recaps": total,
        "retail_recaps": len(retail_ids),
        "other_recaps": max(0, total - len(retail_ids)),
        "co_activation_recaps": len(co_keys),
        "consumers_sampled": sampled,
        "units_sold": units,
        "conversion_pct": round(units / sampled * 100, 1) if sampled else None,
        "_keys": {str(k) for k in co_keys.values()},
        "_solo": 0 if co_only else total - len(co_keys),
    }


def build_brand_group_compare(
    group: BrandGroup,
    start: date | None,
    end: date | None,
    co_activations_only: bool = False,
) -> dict:
    brands = [_brand_row(t, start, end, co_activations_only) for t in _members(group)]
    co_keys: set[str] = set()
    solo = 0
    for row in brands:
        co_keys |= row.pop("_keys")
        solo += max(0, row.pop("_solo"))
    return {
        "group_pk": group.id,
        "group_name": group.name,
        "start_date": start,
        "end_date": end,
        "co_activations_only": co_activations_only,
        "brands": brands,
        "activations": len(co_keys) + solo,
        "co_activations": len(co_keys),
        "notes": COMPARE_NOTES,
    }


def user_can_compare(user_id: int, group_id: int, is_admin: bool) -> bool:
    if is_admin:
        return True
    return BrandGroupAccess.objects.filter(brand_group_id=group_id, user_id=user_id).exists()


_PORTFOLIO_UPCOMING_DAYS = 45
_PORTFOLIO_UPCOMING_LIMIT = 40
_PORTFOLIO_MAP_STORES_LIMIT = 100
_PORTFOLIO_PHOTOS_LIMIT = 24
_CLOSED_REQUEST_SLUGS = (
    "approved",
    "declined",
    "cancelled",
    "canceled",
    "archived",
    "suspended",
    "completed",
    "rejected",
)


def _dollars_to_cents(value) -> int:
    if value is None:
        return 0
    try:
        dec = Decimal(str(value))
        if not dec.is_finite():
            return 0
        return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:  # noqa: BLE001
        return 0


def _format_cents_usd(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    dollars = Decimal(abs(int(cents))) / Decimal("100")
    return f"{sign}${dollars:,.2f}"


def _valid_lat_lng(lat, lng) -> tuple[float, float] | None:
    if lat is None or lng is None:
        return None
    try:
        la = float(lat)
        lo = float(lng)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(la) and math.isfinite(lo)):
        return None
    if abs(la) > 90.0 or abs(lo) > 180.0:
        return None
    if la == 0.0 and lo == 0.0:
        return None
    return la, lo


def _coords_pair(coords) -> tuple[float, float] | None:
    if isinstance(coords, (list, tuple)) and len(coords) >= 2:
        return _valid_lat_lng(coords[0], coords[1])
    return None


def _safe_related(obj, attr: str):
    if obj is None:
        return None
    try:
        return getattr(obj, attr)
    except Exception:  # noqa: BLE001
        return None


def _event_lat_lng(event: Event | None) -> tuple[float, float] | None:
    if event is None:
        return None
    direct = _coords_pair(getattr(event, "coordinates", None))
    if direct is not None:
        return direct
    mp = _safe_related(event, "map_point")
    if mp is not None and getattr(mp, "status", "") == "ok":
        pt = _valid_lat_lng(getattr(mp, "lat", None), getattr(mp, "lng", None))
        if pt is not None:
            return pt
    req = _safe_related(event, "request") if getattr(event, "request_id", None) else None
    if req is not None:
        req_coords = _coords_pair(getattr(req, "coordinates", None))
        if req_coords is not None:
            return req_coords
        rmp = _safe_related(req, "map_point")
        if rmp is not None and getattr(rmp, "status", "") == "ok":
            pt = _valid_lat_lng(getattr(rmp, "lat", None), getattr(rmp, "lng", None))
            if pt is not None:
                return pt
    return None


def _event_store_name(event: Event | None, recap=None) -> str:
    req = (
        _safe_related(event, "request")
        if event is not None and getattr(event, "request_id", None)
        else None
    )
    candidates = (
        getattr(getattr(recap, "retailer", None), "name", None) if recap is not None else None,
        getattr(recap, "typed_store_name", None) if recap is not None else None,
        getattr(getattr(event, "retailer", None), "name", None) if event is not None else None,
        getattr(getattr(req, "retailer", None), "name", None) if req is not None else None,
        getattr(req, "retailer_name", None) if req is not None else None,
        getattr(event, "name", None) if event is not None else None,
        getattr(recap, "name", None) if recap is not None else None,
    )
    for raw in candidates:
        cleaned = " ".join(str(raw or "").split()).strip()
        if cleaned:
            return cleaned
    return "Store"


def _thumb_url_for(image_url: str) -> str:
    if not image_url:
        return ""
    if private_media.is_media_url(image_url):
        sep = "&" if "?" in image_url else "?"
        return f"{image_url}{sep}w=400"
    base = (
        getattr(settings, "PUBLIC_API_BASE_URL", "")
        or "https://api.igniteproductions.co"
    ).rstrip("/")
    return f"{base}/api/public/img/thumb?path={quote(image_url, safe='')}&w=400"


def _portfolio_open_requests_qs(member_ids: list[int]):
    return Request.objects.filter(
        Q(status__isnull=True) | ~Q(status__slug__in=_CLOSED_REQUEST_SLUGS),
        tenant_id__in=member_ids,
        deleted_at__isnull=True,
    )


def _portfolio_upcoming_events_qs(member_ids: list[int], today: date):
    start_dt = datetime(today.year, today.month, today.day, tzinfo=dt_tz.utc)
    end_dt = start_dt + timedelta(days=_PORTFOLIO_UPCOMING_DAYS + 1)
    return (
        Event.objects.filter(active_event_q(""), tenant_id__in=member_ids)
        .annotate(
            _evtdate=Coalesce(
                "start_time", "date", "request__start_time", "request__date"
            )
        )
        .filter(_evtdate__gte=start_dt, _evtdate__lt=end_dt)
    )


def _portfolio_invoices_qs(member_ids: list[int]):
    return Invoice.objects.filter(
        tenant_id__in=member_ids,
        deleted_at__isnull=True,
        status__in=(Invoice.STATUS_SENT, Invoice.STATUS_PAID),
    )


def _portfolio_custom_recaps_qs(
    member_ids: list[int], window: tuple | None, co_activations_only: bool
):
    qs = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(
                tenant_id__in=member_ids, archived_at__isnull=True
            ),
            "event__",
            window,
        ),
        "",
    )
    if co_activations_only:
        qs = qs.filter(co_activation_key__isnull=False)
    return qs


def _portfolio_legacy_recaps_qs(member_ids: list[int], window: tuple | None):
    return _approved_only(
        _filter_event_window(
            Recap.objects.filter(
                event__tenant_id__in=member_ids, archived_at__isnull=True
            ),
            "event__",
            window,
        ),
        "",
    )


def _portfolio_photos_qs(
    member_ids: list[int], window: tuple | None, co_activations_only: bool
):
    from recaps.photo_picks import _image_q
    from recaps.types import _PAPERWORK_CATEGORY_RE

    qs = CustomRecapFile.objects.filter(
        custom_recap__tenant_id__in=member_ids,
        custom_recap__archived_at__isnull=True,
    )
    qs = _approved_only(qs, "custom_recap__")
    qs = _filter_event_window(qs, "custom_recap__event__", window)
    if co_activations_only:
        qs = qs.filter(custom_recap__co_activation_key__isnull=False)
    qs = qs.filter(_image_q())
    return (
        qs.exclude(file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern)
        .exclude(receipt_reading__status="read")
        .exclude(photo_score__kind__in=["receipt", "screenshot"])
        .exclude(library_tag__status__in=["excluded", "unreadable"])
    )


def _build_qbr_highlights(
    *,
    compare: dict,
    brand_financials: list[dict],
    upcoming_events: list[dict],
    map_stores: list[dict],
) -> list[str]:
    bullets: list[str] = []
    brands = compare.get("brands") or []
    activations = int(compare.get("activations") or 0)
    co_acts = int(compare.get("co_activations") or 0)
    brand_count = len(brands)
    co_clause = f" ({co_acts:,} co-activations)" if co_acts > 0 else ""
    bullets.append(
        f"Portfolio delivered {activations:,} total activation{'s' if activations != 1 else ''}"
        f"{co_clause} across {brand_count} member brand{'s' if brand_count != 1 else ''}."
    )

    total_sampled = sum(int(b.get("consumers_sampled") or 0) for b in brands)
    total_units = sum(int(b.get("units_sold") or 0) for b in brands)
    if total_sampled > 0:
        blended_pct = round(total_units / total_sampled * 100.0, 1)
        bullets.append(
            f"Field teams recorded {total_sampled:,} sampling moments and {total_units:,} "
            f"units sold ({blended_pct:.1f}% blended retail conversion)."
        )
    else:
        bullets.append(
            f"Total units sold across the selected window: {total_units:,} "
            "(no retail conversion base logged yet)."
        )

    converting = [
        b
        for b in brands
        if b.get("conversion_pct") is not None and int(b.get("consumers_sampled") or 0) > 0
    ]
    if converting:
        top = max(
            converting,
            key=lambda b: (float(b["conversion_pct"]), int(b.get("units_sold") or 0)),
        )
        bullets.append(
            f"Top brand by conversion: {top['name']} at {float(top['conversion_pct']):.1f}% "
            f"({int(top['units_sold']):,} units sold across {int(top['consumers_sampled']):,} sampled)."
        )
    elif brands:
        top_vol = max(brands, key=lambda b: (int(b.get("recaps") or 0), b["name"]))
        if int(top_vol.get("recaps") or 0) > 0:
            bullets.append(
                f"Most active brand: {top_vol['name']} with {int(top_vol['recaps']):,} approved recaps."
            )

    if map_stores:
        states = sorted({s["state"] for s in map_stores if s.get("state")})
        state_clause = (
            f" across {len(states)} state{'s' if len(states) != 1 else ''}"
            + (f" ({', '.join(states[:6])})" if states else "")
            if states
            else ""
        )
        bullets.append(
            f"Active retail footprint spans {len(map_stores):,} geocoded "
            f"store{'s' if len(map_stores) != 1 else ''}{state_clause}."
        )

    total_upcoming = sum(int(r.get("upcoming_events") or 0) for r in brand_financials)
    total_open_reqs = sum(int(r.get("open_requests") or 0) for r in brand_financials)
    bullets.append(
        f"Pipeline ahead: {total_upcoming:,} upcoming activation{'s' if total_upcoming != 1 else ''} "
        f"scheduled over the next {_PORTFOLIO_UPCOMING_DAYS} days and "
        f"{total_open_reqs:,} open request{'s' if total_open_reqs != 1 else ''} awaiting review."
    )

    total_invoiced = sum(int(r.get("invoiced_cents") or 0) for r in brand_financials)
    total_outstanding = sum(int(r.get("outstanding_cents") or 0) for r in brand_financials)
    total_overdue = sum(int(r.get("overdue_cents") or 0) for r in brand_financials)
    overdue_note = (
        f" ({_format_cents_usd(total_overdue)} overdue)" if total_overdue > 0 else ""
    )
    bullets.append(
        f"Billing status: {_format_cents_usd(total_invoiced)} invoiced, "
        f"{_format_cents_usd(total_outstanding)} outstanding{overdue_note}."
    )
    return bullets[:6]


def build_brand_group_portfolio(
    group: BrandGroup,
    start: date | None,
    end: date | None,
    co_activations_only: bool = False,
    *,
    today: date | None = None,
) -> dict:
    """Assemble the unified Multi-Brand Executive Portfolio payload for ``group``."""
    from recaps.photo_gallery import _image_url

    ref_today = today or timezone.localdate()
    members = _members(group)
    member_ids = [int(t.id) for t in members]
    tenant_names = {int(t.id): t.name or "" for t in members}

    compare = build_brand_group_compare(group, start, end, co_activations_only)
    window = _inclusive_dates_to_window(start, end)

    if not member_ids:
        return {
            "group_pk": group.id,
            "group_name": group.name,
            "start_date": start,
            "end_date": end,
            "compare": compare,
            "brand_financials": [],
            "upcoming_events": [],
            "map_stores": [],
            "recent_photos": [],
            "qbr_highlights": _build_qbr_highlights(
                compare=compare,
                brand_financials=[],
                upcoming_events=[],
                map_stores=[],
            ),
        }

    # 1. Open requests & upcoming event counts per member brand
    open_req_counts: dict[int, int] = {
        int(row["tenant_id"]): int(row["cnt"] or 0)
        for row in _portfolio_open_requests_qs(member_ids)
        .values("tenant_id")
        .annotate(cnt=Count("id"))
        if row.get("tenant_id") is not None
    }

    upcoming_base_qs = _portfolio_upcoming_events_qs(member_ids, ref_today)
    upcoming_counts: dict[int, int] = {
        int(row["tenant_id"]): int(row["cnt"] or 0)
        for row in upcoming_base_qs.values("tenant_id").annotate(cnt=Count("id"))
        if row.get("tenant_id") is not None
    }

    # 2. Invoices per member brand
    invoiced_cents: dict[int, int] = {}
    outstanding_cents: dict[int, int] = {}
    overdue_cents: dict[int, int] = {}
    for inv in _portfolio_invoices_qs(member_ids).values(
        "tenant_id", "status", "total", "issue_date", "due_date", "created_at"
    ):
        tid = int(inv["tenant_id"])
        cents = _dollars_to_cents(inv.get("total"))
        inv_date = inv.get("issue_date")
        if inv_date is None and inv.get("created_at") is not None:
            inv_date = inv["created_at"].date()
        in_window = True
        if start is not None and (inv_date is None or inv_date < start):
            in_window = False
        if end is not None and (inv_date is None or inv_date > end):
            in_window = False
        if in_window:
            invoiced_cents[tid] = invoiced_cents.get(tid, 0) + cents
        if inv.get("status") == Invoice.STATUS_SENT:
            outstanding_cents[tid] = outstanding_cents.get(tid, 0) + cents
            due = inv.get("due_date")
            if due is not None and due < ref_today:
                overdue_cents[tid] = overdue_cents.get(tid, 0) + cents

    brand_financials: list[dict] = [
        {
            "tenant_pk": int(t.id),
            "name": t.name or "",
            "open_requests": open_req_counts.get(int(t.id), 0),
            "upcoming_events": upcoming_counts.get(int(t.id), 0),
            "invoiced_cents": invoiced_cents.get(int(t.id), 0),
            "outstanding_cents": outstanding_cents.get(int(t.id), 0),
            "overdue_cents": overdue_cents.get(int(t.id), 0),
        }
        for t in members
    ]

    # 3. Upcoming non-cancelled events across member brands (next 45d, max 40)
    upcoming_objs = list(
        upcoming_base_qs.select_related(
            "tenant",
            "status",
            "location",
            "location__state",
            "state",
            "map_point",
            "request",
            "request__map_point",
        ).order_by("_evtdate", "id")[:_PORTFOLIO_UPCOMING_LIMIT]
    )
    upcoming_events: list[dict] = []
    for ev in upcoming_objs:
        mkt = market_for(ev)
        pt = _event_lat_lng(ev)
        req = _safe_related(ev, "request") if getattr(ev, "request_id", None) else None
        starts_dt = (
            getattr(ev, "start_time", None)
            or getattr(ev, "date", None)
            or getattr(req, "start_time", None)
            or getattr(req, "date", None)
        )
        ends_dt = (
            getattr(ev, "new_end_time", None)
            or getattr(ev, "end_time", None)
            or getattr(req, "end_time", None)
        )
        status_label = (
            getattr(getattr(ev, "status", None), "name", None)
            or getattr(getattr(ev, "status", None), "slug", None)
            or "Scheduled"
        )
        upcoming_events.append(
            {
                "event_uuid": str(ev.uuid),
                "tenant_pk": int(ev.tenant_id),
                "brand_name": tenant_names.get(int(ev.tenant_id))
                or (getattr(getattr(ev, "tenant", None), "name", None) or ""),
                "name": ev.name or "",
                "address": ev.address or "",
                "city": mkt.city or "",
                "state": mkt.state_code or "",
                "starts_at": starts_dt.isoformat() if starts_dt else None,
                "ends_at": ends_dt.isoformat() if ends_dt else None,
                "status": str(status_label),
                "latitude": pt[0] if pt is not None else None,
                "longitude": pt[1] if pt is not None else None,
            }
        )

    # 4. Geocoded store clusters across member brands (max 100)
    recap_metrics: dict[tuple[str, int], tuple[int, int]] = {}
    for t in members:
        conv = conversion_window_totals(int(t.id), start, end, detail=True)
        for row in conv.get("recaps") or []:
            if not row.get("counted"):
                continue
            kind = str(row.get("kind") or "")
            rid = int(row.get("id") or 0)
            if rid <= 0:
                continue
            recap_metrics[(kind, rid)] = (
                int(row.get("base") or 0),
                int(row.get("units") or 0),
            )

    clusters: dict[tuple[float, float], dict] = {}

    def _add_to_cluster(
        *,
        event: Event | None,
        brand_name: str,
        store_name: str,
        sampled: int = 0,
        units: int = 0,
    ) -> None:
        pt = _event_lat_lng(event)
        if pt is None or event is None:
            return
        key = (round(pt[0], 3), round(pt[1], 3))
        mkt = market_for(event)
        canonical_event_id = int(getattr(event, "co_activation_host_id", None) or event.id)
        entry = clusters.get(key)
        if entry is None:
            entry = {
                "store_name": store_name,
                "address": (event.address or "").strip(),
                "city": mkt.city or "",
                "state": mkt.state_code or "",
                "latitude": pt[0],
                "longitude": pt[1],
                "brand_names": set(),
                "event_ids": set(),
                "units_sold": 0,
                "consumers_sampled": 0,
            }
            clusters[key] = entry
        if brand_name:
            entry["brand_names"].add(brand_name)
        entry["event_ids"].add(canonical_event_id)
        entry["consumers_sampled"] += max(0, int(sampled))
        entry["units_sold"] += max(0, int(units))

    custom_recaps = list(
        _portfolio_custom_recaps_qs(member_ids, window, co_activations_only)
        .select_related(
            "tenant",
            "retailer",
            "location",
            "location__state",
            "state",
            "event",
            "event__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "event__map_point",
            "event__request",
            "event__request__retailer",
            "event__request__map_point",
        )
        .order_by("-id")[:2000]
    )
    for cr in custom_recaps:
        sampled, units = recap_metrics.get(("custom", int(cr.id)), (0, 0))
        _add_to_cluster(
            event=cr.event,
            brand_name=tenant_names.get(int(cr.tenant_id)) or "",
            store_name=_event_store_name(cr.event, cr),
            sampled=sampled,
            units=units,
        )

    if not co_activations_only:
        legacy_recaps = list(
            _portfolio_legacy_recaps_qs(member_ids, window)
            .select_related(
                "retailer",
                "location",
                "location__state",
                "state",
                "event",
                "event__tenant",
                "event__retailer",
                "event__location",
                "event__location__state",
                "event__state",
                "event__map_point",
                "event__request",
                "event__request__retailer",
                "event__request__map_point",
            )
            .order_by("-id")[:2000]
        )
        for lr in legacy_recaps:
            sampled, units = recap_metrics.get(("legacy", int(lr.id)), (0, 0))
            _add_to_cluster(
                event=lr.event,
                brand_name=tenant_names.get(int(lr.event.tenant_id)) or "",
                store_name=_event_store_name(lr.event, lr),
                sampled=sampled,
                units=units,
            )

        for ev in upcoming_objs:
            _add_to_cluster(
                event=ev,
                brand_name=tenant_names.get(int(ev.tenant_id)) or "",
                store_name=_event_store_name(ev),
            )

    map_stores: list[dict] = []
    for entry in clusters.values():
        sampled = int(entry["consumers_sampled"])
        units = int(entry["units_sold"])
        map_stores.append(
            {
                "store_name": entry["store_name"],
                "address": entry["address"],
                "city": entry["city"],
                "state": entry["state"],
                "latitude": float(entry["latitude"]),
                "longitude": float(entry["longitude"]),
                "brand_names": sorted(entry["brand_names"], key=str.lower),
                "events_count": len(entry["event_ids"]),
                "units_sold": units,
                "consumers_sampled": sampled,
                "conversion_pct": round(units / sampled * 100.0, 1) if sampled > 0 else None,
            }
        )
    map_stores.sort(
        key=lambda row: (
            -row["units_sold"],
            -row["consumers_sampled"],
            -row["events_count"],
            row["store_name"].lower(),
        )
    )
    map_stores = map_stores[:_PORTFOLIO_MAP_STORES_LIMIT]

    # 5. The best of the recent approved field photos across member brands
    # (max 24). A blurry, dark or tiny one only when there is no other.
    photo_candidates = featured(
        with_feature_rank(_portfolio_photos_qs(member_ids, window, co_activations_only))
        .select_related(
            "file_recap_category",
            "custom_recap",
            "custom_recap__tenant",
            "custom_recap__retailer",
            "custom_recap__event",
            "custom_recap__event__retailer",
            "custom_recap__event__request",
            "custom_recap__event__request__retailer",
            "library_tag",
            "photo_score",
        )
        .order_by(F("custom_recap__event__date").desc(nulls_last=True), "-custom_recap_id", "id")[
            : _PORTFOLIO_PHOTOS_LIMIT * 4
        ]
    )
    recent_photos: list[dict] = []
    seen_urls: set[str] = set()
    for recap_file in photo_candidates:
        tag = _safe_related(recap_file, "library_tag")
        if tag is not None and "receipt" in (getattr(tag, "shows", None) or []):
            continue
        url = _image_url(recap_file)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        recap = recap_file.custom_recap
        ev = getattr(recap, "event", None)
        when = getattr(ev, "date", None) or getattr(ev, "start_time", None)
        score = _safe_related(recap_file, "photo_score")
        caption = (
            (tag.caption if tag is not None and getattr(tag, "status", "") == "tagged" else "")
            or (getattr(score, "caption", "") or "")
            or (getattr(getattr(recap_file, "file_recap_category", None), "name", "") or "")
        )
        recent_photos.append(
            {
                "url": url,
                "thumb_url": _thumb_url_for(url),
                "brand_name": tenant_names.get(int(recap.tenant_id))
                or (getattr(getattr(recap, "tenant", None), "name", None) or ""),
                "store_name": _event_store_name(ev, recap),
                "event_date": when.date().isoformat() if when else "",
                "caption": caption,
            }
        )
        if len(recent_photos) >= _PORTFOLIO_PHOTOS_LIMIT:
            break

    qbr_highlights = _build_qbr_highlights(
        compare=compare,
        brand_financials=brand_financials,
        upcoming_events=upcoming_events,
        map_stores=map_stores,
    )

    return {
        "group_pk": group.id,
        "group_name": group.name,
        "start_date": start,
        "end_date": end,
        "compare": compare,
        "brand_financials": brand_financials,
        "upcoming_events": upcoming_events,
        "map_stores": map_stores,
        "recent_photos": recent_photos,
        "qbr_highlights": qbr_highlights,
    }


@strawberry.type
class BrandCompareRow:
    tenant_pk: int
    name: str
    recaps: int
    retail_recaps: int
    other_recaps: int
    co_activation_recaps: int
    consumers_sampled: int
    units_sold: int
    conversion_pct: float | None


@strawberry.type
class BrandGroupCompare:
    group_pk: int
    group_name: str
    start_date: date | None
    end_date: date | None
    co_activations_only: bool
    brands: list[BrandCompareRow]
    activations: int
    co_activations: int
    notes: list[str]


@strawberry.type
class BrandPortfolioFinancialRow:
    tenant_pk: int
    name: str
    open_requests: int
    upcoming_events: int
    invoiced_cents: int
    outstanding_cents: int
    overdue_cents: int


@strawberry.type
class BrandPortfolioEventRow:
    event_uuid: str
    tenant_pk: int
    brand_name: str
    name: str
    address: str
    city: str
    state: str
    starts_at: str | None
    ends_at: str | None
    status: str
    latitude: float | None
    longitude: float | None


@strawberry.type
class BrandPortfolioStoreRow:
    store_name: str
    address: str
    city: str
    state: str
    latitude: float
    longitude: float
    brand_names: list[str]
    events_count: int
    units_sold: int
    consumers_sampled: int
    conversion_pct: float | None


@strawberry.type
class BrandPortfolioPhotoRow:
    url: str
    thumb_url: str
    brand_name: str
    store_name: str
    event_date: str
    caption: str


@strawberry.type
class BrandGroupPortfolio:
    group_pk: int
    group_name: str
    start_date: date | None
    end_date: date | None
    compare: BrandGroupCompare
    brand_financials: list[BrandPortfolioFinancialRow]
    upcoming_events: list[BrandPortfolioEventRow]
    map_stores: list[BrandPortfolioStoreRow]
    recent_photos: list[BrandPortfolioPhotoRow]
    qbr_highlights: list[str]


@strawberry.type
class BrandGroupAccessGrant:
    user_pk: int
    email: str
    name: str
    granted_at: str


class _Scope(SparkGraphQLMixin):
    async def caller(self, info: strawberry.Info) -> tuple[User, bool]:
        user = await self.get_user(info)
        role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
        return user, _is_admin_access(role_slug, is_staff, is_super, email)


def _group_for_tenant(raw_tenant_id) -> BrandGroup | None:
    try:
        tenant_id = resolve_id_to_int(raw_tenant_id)
    except Exception:  # noqa: BLE001
        return None
    tenant = Tenant.objects.select_related("brand_group").filter(id=tenant_id).first()
    return tenant.brand_group if tenant else None


def _grants(group_id: int) -> list[BrandGroupAccessGrant]:
    rows = (
        BrandGroupAccess.objects.filter(brand_group_id=group_id)
        .select_related("user")
        .order_by("user__email")
    )
    return [
        BrandGroupAccessGrant(
            user_pk=row.user_id,
            email=row.user.email or "",
            name=" ".join(
                part for part in (row.user.first_name, row.user.last_name) if part
            ),
            granted_at=row.created_at.isoformat(),
        )
        for row in rows
    ]


@strawberry.type
class BrandGroupQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def can_compare_brands(self, info: strawberry.Info, tenant_id: strawberry.ID) -> bool:
        """Whether the caller may open this brand's Compare brands tab."""
        user, is_admin = await _Scope().caller(info)

        def _go() -> bool:
            group = _group_for_tenant(tenant_id)
            return bool(group) and user_can_compare(user.id, group.id, is_admin)

        return await sync_to_async(_go)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def brand_group_compare(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: date | None = None,
        end_date: date | None = None,
        co_activations_only: bool = False,
    ) -> BrandGroupCompare | None:
        """Side-by-side KPIs for every brand in ``tenant_id``'s group.

        Ignite staff, or users with an explicit brand-group grant. ``null``
        for everyone else.
        """
        user, is_admin = await _Scope().caller(info)

        def _go():
            group = _group_for_tenant(tenant_id)
            if group is None or not user_can_compare(user.id, group.id, is_admin):
                return None
            data = build_brand_group_compare(group, start_date, end_date, co_activations_only)
            return BrandGroupCompare(
                **{k: v for k, v in data.items() if k != "brands"},
                brands=[BrandCompareRow(**row) for row in data["brands"]],
            )

        return await sync_to_async(_go, thread_sensitive=True)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def brand_group_portfolio(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: date | None = None,
        end_date: date | None = None,
        co_activations_only: bool = False,
    ) -> BrandGroupPortfolio | None:
        """Unified multi-brand executive portfolio rollup for ``tenant_id``'s group.

        Enforces the exact same ``user_can_compare`` authorization check as
        ``brandGroupCompare`` (Ignite staff or explicit ``BrandGroupAccess``
        grant; ``null`` for everyone else).
        """
        user, is_admin = await _Scope().caller(info)

        def _go():
            group = _group_for_tenant(tenant_id)
            if group is None or not user_can_compare(user.id, group.id, is_admin):
                return None
            data = build_brand_group_portfolio(
                group, start_date, end_date, co_activations_only
            )
            compare_data = data["compare"]
            return BrandGroupPortfolio(
                group_pk=data["group_pk"],
                group_name=data["group_name"],
                start_date=data["start_date"],
                end_date=data["end_date"],
                compare=BrandGroupCompare(
                    **{k: v for k, v in compare_data.items() if k != "brands"},
                    brands=[BrandCompareRow(**row) for row in compare_data["brands"]],
                ),
                brand_financials=[
                    BrandPortfolioFinancialRow(**row)
                    for row in data["brand_financials"]
                ],
                upcoming_events=[
                    BrandPortfolioEventRow(**row) for row in data["upcoming_events"]
                ],
                map_stores=[
                    BrandPortfolioStoreRow(**row) for row in data["map_stores"]
                ],
                recent_photos=[
                    BrandPortfolioPhotoRow(**row) for row in data["recent_photos"]
                ],
                qbr_highlights=list(data["qbr_highlights"]),
            )

        return await sync_to_async(_go, thread_sensitive=True)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def brand_group_access(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> list[BrandGroupAccessGrant]:
        """Users granted the Compare tab (Ignite staff only)."""
        _, is_admin = await _Scope().caller(info)
        if not is_admin:
            return []

        def _go():
            group = _group_for_tenant(tenant_id)
            return _grants(group.id) if group else []

        return await sync_to_async(_go)()


@strawberry.type
class BrandGroupMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_brand_group_access(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        email: str,
        granted: bool,
    ) -> list[BrandGroupAccessGrant]:
        """Grant or revoke one user's Compare tab access (Ignite staff only).

        The user must already belong to a brand in the group.
        """
        actor, is_admin = await _Scope().caller(info)
        if not is_admin:
            raise GraphQLError("Only Ignite staff can change brand group access.")

        def _go():
            group = _group_for_tenant(tenant_id)
            if group is None:
                raise GraphQLError("This brand isn't in a brand group.")
            address = (email or "").strip().lower()
            user = User.objects.filter(email__iexact=address).first()
            if user is None:
                raise GraphQLError("No Spark user with that email.")
            if granted:
                member = user.tenanted_users.filter(
                    Q(tenant__brand_group_id=group.id), is_active=True
                ).exists()
                if not member:
                    raise GraphQLError("That user isn't on any brand in this group.")
                BrandGroupAccess.objects.get_or_create(
                    brand_group=group, user=user, defaults={"granted_by": actor}
                )
            else:
                BrandGroupAccess.objects.filter(brand_group=group, user=user).delete()
            return _grants(group.id)

        return await sync_to_async(_go)()
