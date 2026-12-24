"""One page about one physical store, for one brand.

``storeProfile(tenantId, storeKey)``: every visit to the store, what its
approved recaps add up to, what consumers said there, its photos, and a
short summary written from those figures.

What a store is comes from the Account Map (:mod:`events.account_stores`,
through :mod:`recaps.store_places`). The key in the URL is not trusted: the
tenant's own grouping is rebuilt and the key looked up in it, so a key that
belongs to another brand is not found.

Figures are the dashboards' figures (:func:`recaps.explain_facts.recap_facts`):
approved, not archived, request not deleted, by event date. They are the
same for staff and for the brand. Comments come from
:func:`recaps.feedback_themes.gather_comments` (consumer-comment fields
only, never an ambassador's "Notes", with ambassador names, emails and
phone numbers taken out). Photos are the approved recaps' images without
receipts and other paperwork. No cost figure of any kind is read.

Ignite staff also get ``staff``: who worked the store, the recaps still in
review, and the review checks that flagged. For a brand user ``staff`` is
null and a visit never says a recap is in review.

The summary is two or three sentences built here from the totals. The
model may only reword them (:mod:`recaps.explain_text`): every number in
its text must be one it was given, or the built sentences are used. The
text is stored per store and written again only when the figures change.

READ-ONLY.
"""

from __future__ import annotations

import logging
from datetime import date

import strawberry
from utils.db import run_offthread
from django.db.models import Sum
from django.db.models.functions import Coalesce

from events.distributor_scope import caller_distributor_ids, distributor_has_event
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

KIND = "store_profile"
MAX_VISITS = 200
MAX_COMMENTS = 12
MAX_PHOTOS = 24
MAX_PRODUCTS = 12
MAX_PEOPLE = 25
# Review checks are run one recap at a time: only the newest few.
MAX_FLAG_RECAPS = 10

VISIT_UPCOMING = "upcoming"
VISIT_APPROVED = "recap_approved"
VISIT_IN_REVIEW = "recap_in_review"
VISIT_NO_RECAP = "no_approved_recap"


@strawberry.type
class StoreVisit:
    event_id: strawberry.ID
    event_uuid: str
    request_uuid: str | None
    title: str
    date: str | None
    activation_type: str
    # upcoming | recap_approved | no_approved_recap, and for staff only
    # recap_in_review.
    status: str
    recap_uuid: str | None
    # "custom" / "legacy", for the recap link.
    recap_kind: str | None
    consumers: int | None
    units_sold: int | None
    conversion: float | None
    # What conversion divides by. Null when no recap here counts for it.
    conversion_base: int | None


@strawberry.type
class StoreTotals:
    visits: int
    upcoming: int
    approved_recaps: int
    consumers: int
    units_sold: int
    # Percent, one decimal. Null when no approved recap has a base.
    conversion: float | None
    average_consumers: float | None
    average_units_sold: float | None
    first_visit: str | None
    last_visit: str | None
    # What conversion divides by: people or samples counted for conversion on
    # retail and on-premise recaps. consumers covers every approved recap.
    conversion_base: int = 0


@strawberry.type
class StoreProduct:
    label: str
    samples: int
    # Only where recaps log sales per product; never split from a total.
    sold: int | None


@strawberry.type
class StoreComment:
    text: str
    # general | decline | question
    kind: str
    recap_uuid: str | None
    recap_kind: str | None


@strawberry.type
class StorePhoto:
    url: str
    category: str
    recap_uuid: str
    event_date: str


@strawberry.type
class StorePerson:
    name: str
    visits: int
    last_date: str | None


@strawberry.type
class StoreFlag:
    recap_uuid: str
    recap_kind: str
    date: str | None
    labels: list[str]


@strawberry.type
class StoreStaffView:
    people: list[StorePerson]
    flags: list[StoreFlag]
    in_review: int


@strawberry.type
class StoreRebateSummary:
    submitted: int = 0
    validated: int = 0
    paid: int = 0
    rejected: int = 0
    rebate_paid: float = 0.0
    rebate_committed: float = 0.0
    receipt_purchase_total: float = 0.0
    redemption_rate_pct: float | None = None


@strawberry.type
class StoreBenchmark:
    brand_avg_conversion: float | None = None
    brand_avg_consumers: float | None = None
    brand_avg_units_sold: float | None = None
    chain_name: str = ""
    chain_avg_conversion: float | None = None
    chain_avg_consumers: float | None = None
    chain_avg_units_sold: float | None = None
    conversion_vs_brand_pp: float | None = None
    conversion_vs_chain_pp: float | None = None


@strawberry.type
class StoreShelfCheckItem:
    event_date: str
    recap_uuid: str
    product_on_shelf: str
    price_tag_visible: str
    out_of_stock_gap: str
    facings: int | None = None
    price: str | None = None
    photo_url: str | None = None


@strawberry.type
class StoreShelfBeforeAfter:
    before_photo_url: str
    after_photo_url: str
    before_date: str
    after_date: str
    first_facings: int | None = None
    latest_facings: int | None = None
    facings_delta: int | None = None
    visit_count: int = 0


@strawberry.type
class StoreFieldSignals:
    has_signals: bool = False
    manager_contact: str = ""
    manager_note: str = ""
    manager_date: str = ""
    reorder_detail: str = ""
    reorder_date: str = ""
    competitor_brand: str = ""
    competitor_detail: str = ""
    competitor_date: str = ""
    stockout_detail: str = ""
    stockout_date: str = ""


@strawberry.type
class StoreShelfAuditSummary:
    audited_visits: int = 0
    osa_rate_pct: float | None = None
    price_tag_rate_pct: float | None = None
    oos_gap_visits: int = 0
    avg_facings: float | None = None
    latest_price: str | None = None
    target_msrp: str | None = None
    price_drift_pct: float | None = None
    recent_checks: list[StoreShelfCheckItem] = strawberry.field(default_factory=list)


@strawberry.type
class StorePosHaloWeek:
    offset: int
    label: str
    avg_units: float
    total_units: int
    store_weeks: int
    lift_pct: float | None = None


@strawberry.type
class StorePosHalo:
    available: bool
    note: str
    baseline_avg_units: float | None = None
    demo_week_lift_pct: float | None = None
    post_demo_halo_pct: float | None = None
    weeks: list[StorePosHaloWeek] = strawberry.field(default_factory=list)


@strawberry.type
class StoreProfile:
    store_key: str
    name: str
    address: str
    city: str
    state: str
    summary: str
    # "model", "template", or "none" when there is no approved recap.
    summary_source: str
    totals: StoreTotals
    visits: list[StoreVisit]
    visit_total: int
    products: list[StoreProduct]
    comments: list[StoreComment]
    photos: list[StorePhoto]
    # Null for anyone who is not Ignite staff.
    staff: StoreStaffView | None
    logistics_notes: str = ""
    logistics_notes_updated_at: str | None = None
    lat: float | None = None
    lng: float | None = None
    rebates: StoreRebateSummary | None = None
    benchmark: StoreBenchmark | None = None
    shelf_audit: StoreShelfAuditSummary | None = None
    shelf_before_after: StoreShelfBeforeAfter | None = None
    field_signals: StoreFieldSignals | None = None
    pos_halo: StorePosHalo | None = None
    share_token: str = ""


def build_store_shelf_before_after(
    dated_visits: list[dict],
) -> StoreShelfBeforeAfter | None:
    """Build earliest-vs-latest shelf photo comparison when >=2 visits have photos."""
    with_photos = [
        v
        for v in dated_visits
        if v.get("photo_url") and v.get("event_date")
    ]
    if len(with_photos) < 2:
        return None
    ordered = sorted(
        with_photos,
        key=lambda v: (str(v["event_date"]), int(v.get("cid") or 0)),
    )
    first = ordered[0]
    latest = ordered[-1]
    if first["photo_url"] == latest["photo_url"] and first["event_date"] == latest["event_date"]:
        return None
    f_first = first.get("facings")
    f_latest = latest.get("facings")
    if f_first is None:
        f_first = next(
            (v.get("facings") for v in ordered if v.get("facings") is not None),
            None,
        )
    if f_latest is None:
        f_latest = next(
            (v.get("facings") for v in reversed(ordered) if v.get("facings") is not None),
            None,
        )
    delta = (
        int(f_latest) - int(f_first)
        if f_first is not None and f_latest is not None
        else None
    )
    return StoreShelfBeforeAfter(
        before_photo_url=str(first["photo_url"]),
        after_photo_url=str(latest["photo_url"]),
        before_date=str(first["event_date"]),
        after_date=str(latest["event_date"]),
        first_facings=int(f_first) if f_first is not None else None,
        latest_facings=int(f_latest) if f_latest is not None else None,
        facings_delta=delta,
        visit_count=len(ordered),
    )


def aggregate_store_field_signals(
    dated_signals: list[tuple[str, dict]],
) -> StoreFieldSignals | None:
    """Pick the most recent client-safe field signal across each of the 4 categories."""
    if not dated_signals:
        return None
    mgr_contact = ""
    mgr_note = ""
    mgr_date = ""
    reorder_det = ""
    reorder_dt = ""
    comp_brand = ""
    comp_det = ""
    comp_dt = ""
    stock_det = ""
    stock_dt = ""

    for day_str, sig in dated_signals:
        if not isinstance(sig, dict) or not sig.get("has_signal"):
            continue
        if not mgr_note and not mgr_contact:
            mc = sig.get("manager_contact") or {}
            if mc.get("flagged") and (mc.get("contact") or mc.get("detail")):
                mgr_contact = str(mc.get("contact") or "").strip()
                mgr_note = str(mc.get("detail") or "").strip()
                mgr_date = day_str
        if not reorder_det:
            ro = sig.get("reorder_opportunity") or {}
            if ro.get("flagged") and ro.get("detail"):
                reorder_det = str(ro.get("detail") or "").strip()
                reorder_dt = day_str
        if not comp_det:
            cp = sig.get("competitor_promo") or {}
            if cp.get("flagged") and cp.get("detail"):
                comp_brand = str(cp.get("competitor") or "").strip()
                comp_det = str(cp.get("detail") or "").strip()
                comp_dt = day_str
        if not stock_det:
            sr = sig.get("stockout_risk") or {}
            if sr.get("flagged") and sr.get("detail"):
                stock_det = str(sr.get("detail") or "").strip()
                stock_dt = day_str

    has_any = bool(mgr_contact or mgr_note or reorder_det or comp_det or stock_det)
    if not has_any:
        return None
    return StoreFieldSignals(
        has_signals=True,
        manager_contact=mgr_contact,
        manager_note=mgr_note,
        manager_date=mgr_date,
        reorder_detail=reorder_det,
        reorder_date=reorder_dt,
        competitor_brand=comp_brand,
        competitor_detail=comp_det,
        competitor_date=comp_dt,
        stockout_detail=stock_det,
        stockout_date=stock_dt,
    )


@strawberry.type
class StoreLink:
    name: str
    store_key: str


def long_date(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def _rate(units: int, base: int) -> float | None:
    return round(units / base * 100, 1) if base else None


def _activation(*names) -> str:
    from recaps.recap_types import RECAP_TYPE_RETAIL, recap_type_for_name

    for name in names:
        key = recap_type_for_name(name)
        if key:
            return key
    return RECAP_TYPE_RETAIL


def _store_events(
    tenant_id: int, places, key: str, distributor_ids: list[int] | None = None
) -> dict[int, dict]:
    from events.distributor_scope import event_distributor_q
    from recaps.store_places import live_events

    events = live_events(tenant_id)
    if distributor_ids:
        events = events.filter(event_distributor_q(distributor_ids))
    ids = [pk for pk, store in places.for_events(events).items() if store == key]
    out: dict[int, dict] = {}
    rows = (
        events.filter(id__in=ids)
        .annotate(_day=Coalesce("date", "start_time", "request__date"))
        .values_list(
            "id",
            "uuid",
            "name",
            "_day",
            "request__uuid",
            "event_type__name",
            "custom_recap_template__name",
            "request__request_type__name",
        )
    )
    for pk, uuid, name, day, request_uuid, type_name, template, request_type in rows:
        out[pk] = {
            "uuid": str(uuid),
            "name": (name or "").strip(),
            "day": day.date() if day else None,
            "request_uuid": str(request_uuid) if request_uuid else None,
            "type": _activation(type_name, template, request_type),
        }
    return out


def _store_recaps(event_ids) -> list[dict]:
    """Every non-archived recap on these events, whatever its approval."""
    from recaps.models import CustomRecap, Recap

    out: list[dict] = []
    for kind, model in (("custom", CustomRecap), ("legacy", Recap)):
        rows = model.objects.filter(
            event_id__in=list(event_ids), archived_at__isnull=True
        ).values_list("id", "uuid", "event_id", "approved")
        for pk, uuid, event_id, approved in rows:
            out.append(
                {
                    "kind": kind,
                    "id": pk,
                    "uuid": str(uuid),
                    "event_id": event_id,
                    "approved": bool(approved),
                }
            )
    return out


def _products(
    tenant_id: int, custom_ids: list[int], legacy_ids: list[int]
) -> list[dict]:
    """Products sampled on these recaps and, where recaps carry a
    "Units sold: <product>" line, how many of each sold."""
    from recaps.models import (
        CustomFieldValue,
        CustomRecapProductSample,
        ProductSamples,
    )
    from recaps.shared_names import RecapLines, SharedNames, held_product
    from recaps.tenant_overview import _sku_pulse_label
    from recaps.types import _SOLD_SKU_LINE_RE, _parse_recap_int

    products: dict[int, dict] = {}
    for rows in (
        CustomRecapProductSample.objects.filter(custom_recap_id__in=custom_ids),
        ProductSamples.objects.filter(recap_id__in=legacy_ids),
    ):
        grouped = rows.values(
            "product_id", "product__name", "product__product_type__name"
        ).annotate(total=Coalesce(Sum("quantity"), 0))
        for row in grouped:
            qty = int(row["total"] or 0)
            label = _sku_pulse_label(row["product__name"], row["product__product_type__name"])
            if qty <= 0 or not label:
                continue
            held = products.setdefault(
                int(row["product_id"]),
                {
                    "label": label,
                    "name": (row["product__name"] or "").strip(),
                    "samples": 0,
                    "sold": None,
                },
            )
            held["samples"] += qty

    by_name = {p["name"].casefold(): p for p in products.values() if p["name"]}
    if by_name and custom_ids:
        lines = CustomFieldValue.objects.filter(
            custom_recap_id__in=custom_ids,
            custom_field__name__iregex=_SOLD_SKU_LINE_RE.pattern,
        ).values_list("custom_recap_id", "custom_field__name", "value")
        recap_lines = RecapLines(SharedNames.for_tenant(tenant_id), custom_ids)
        for recap_id, name, value in lines.iterator():
            label = _SOLD_SKU_LINE_RE.split(name or "", maxsplit=1)[-1]
            meant = recap_lines.products(label, f"C{recap_id}")
            if meant is None:
                product = by_name.get(" ".join(label.split()).casefold())
                if product is None:
                    product = held_product(products, recap_lines.names.labelled(label))
            else:
                product = held_product(products, meant)
            parsed = _parse_recap_int(value)
            if product is None or parsed is None:
                continue
            product["sold"] = (product["sold"] or 0) + max(0, parsed)
    out = sorted(products.values(), key=lambda p: (-p["samples"], p["label"].casefold()))
    return out[:MAX_PRODUCTS]


def _photos(tenant_id: int, custom_ids: list[int]) -> list[dict]:
    from recaps.photo_gallery import _base_queryset, _image_url
    from recaps.photo_rank import poor_last, with_feature_rank
    from recaps.types import _PAPERWORK_CATEGORY_RE

    if not custom_ids:
        return []
    files = (
        with_feature_rank(_base_queryset(tenant_id, None, None))
        .filter(custom_recap_id__in=custom_ids)
        .exclude(file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern)
        .select_related("file_recap_category", "custom_recap", "custom_recap__event")
        .order_by("-custom_recap__event__date", "-custom_recap_id", "id")[: MAX_PHOTOS * 2]
    )
    out: list[dict] = []
    for f in poor_last(files):
        url = _image_url(f)
        if not url:
            continue
        event = getattr(f.custom_recap, "event", None)
        when = getattr(event, "date", None) or getattr(event, "start_time", None)
        out.append(
            {
                "url": url,
                "category": getattr(f.file_recap_category, "name", None) or "",
                "recap_uuid": str(f.custom_recap.uuid),
                "event_date": when.date().isoformat() if when else "",
            }
        )
        if len(out) >= MAX_PHOTOS:
            break
    return out


def _full_name(first, last, fallback="") -> str:
    name = " ".join(part for part in ((first or "").strip(), (last or "").strip()) if part)
    return name or (fallback or "").strip()


def _staff_view(events: dict[int, dict], recaps: list[dict]) -> StoreStaffView:
    """Who clocked in or filed a recap at the store, and what review flagged."""
    from ambassadors.models import Ambassador, Attendance
    from recaps.models import CustomRecap, Recap
    from recaps.recap_review_checks import flagged_review_checks

    worked: dict[object, set[int]] = {}
    clocked = (
        Attendance.objects.filter(
            event_id__in=list(events), ambassador__isnull=False, source__name="clock_in"
        )
        .values_list("ambassador_id", "event_id")
        .distinct()
    )
    for ambassador_id, event_id in clocked:
        worked.setdefault(ambassador_id, set()).add(event_id)
    for model in (CustomRecap, Recap):
        filed = model.objects.filter(
            event_id__in=list(events), archived_at__isnull=True
        ).values_list("ambassador_id", "external_ba_name", "event_id")
        for ambassador_id, external, event_id in filed:
            if ambassador_id:
                worked.setdefault(ambassador_id, set()).add(event_id)
            elif (external or "").strip():
                worked.setdefault(external.strip(), set()).add(event_id)

    names = {
        pk: _full_name(first, last, email)
        for pk, first, last, email in Ambassador.objects.filter(
            id__in=[k for k in worked if isinstance(k, int)]
        ).values_list("id", "user__first_name", "user__last_name", "user__email")
    }
    people: list[StorePerson] = []
    for who, event_ids in worked.items():
        name = names.get(who, "") if isinstance(who, int) else str(who)
        days = [events[e]["day"] for e in event_ids if events.get(e, {}).get("day")]
        people.append(
            StorePerson(
                name=name or "(unnamed)",
                visits=len(event_ids),
                last_date=max(days).isoformat() if days else None,
            )
        )
    people.sort(key=lambda p: (-p.visits, p.name.casefold()))

    newest = sorted(
        recaps,
        key=lambda r: (events.get(r["event_id"], {}).get("day") or date.min, r["id"]),
        reverse=True,
    )[:MAX_FLAG_RECAPS]
    flags: list[StoreFlag] = []
    for recap in newest:
        found = flagged_review_checks(recap["id"], is_custom=recap["kind"] == "custom")
        labels = [item["label"] for item in found if item.get("label")]
        if not labels:
            continue
        day = events.get(recap["event_id"], {}).get("day")
        flags.append(
            StoreFlag(
                recap_uuid=recap["uuid"],
                recap_kind=recap["kind"],
                date=day.isoformat() if day else None,
                labels=labels,
            )
        )
    return StoreStaffView(
        people=people[:MAX_PEOPLE],
        flags=flags,
        in_review=sum(1 for r in recaps if not r["approved"]),
    )


def summary_draft(name: str, totals: dict, top_product: str | None):
    """The built summary and the figures behind it, or None when the store
    has no approved recap to summarise."""
    from recaps.explain_text import Draft, n, pct, plural

    recaps = totals["approved_recaps"]
    if recaps <= 0:
        return None
    store = name or "This store"
    first, last = totals["first_recap"], totals["last_recap"]
    if first == last:
        when = f"on {long_date(first)}"
    else:
        when = f"between {long_date(first)} and {long_date(last)}"
    sentences = [f"{store} has {plural(recaps, 'approved recap')} {when}."]
    figures = (
        f"Those recaps recorded {n(totals['consumers'])} consumers sampled "
        f"and {n(totals['units_sold'])} units sold"
    )
    counted = (
        f"{n(totals['units_sold'])} sold of {n(totals['conversion_base'])} "
        "counted for conversion"
    )
    if totals["conversion"] is not None:
        figures += f", a conversion rate of {pct(totals['conversion'])}% ({counted})"
    sentences.append(figures + ".")
    if top_product:
        sentences.append(f"The product sampled most was {top_product}.")
    facts = [
        f"Store: {store}.",
        f"Approved recaps: {n(recaps)}.",
        f"First approved recap: {long_date(first)}. Latest: {long_date(last)}.",
        f"Consumers sampled: {n(totals['consumers'])}.",
        f"Units sold: {n(totals['units_sold'])}.",
    ]
    if totals["conversion"] is not None:
        facts.append(f"Conversion rate: {pct(totals['conversion'])}% ({counted}).")
    if top_product:
        facts.append(f"Product sampled most: {top_product}.")
    return Draft(key="summary", template=" ".join(sentences), facts="\n".join(facts))


def _parse_valid_coordinates(raw) -> tuple[float, float] | None:
    """Parse a stored ``[lat, lng]`` pair if finite and inside service area."""
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        return None
    try:
        lat = float(raw[0])
        lng = float(raw[1])
    except (TypeError, ValueError):
        return None
    import math

    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    from events.map_points import in_service_area

    if not in_service_area(lat, lng):
        return None
    return lat, lng


def _store_coordinates(
    tenant_id: int, places, key: str
) -> tuple[float | None, float | None]:
    """Return the freshest valid ``(lat, lng)`` for a store key, if known."""
    from events.map_points import _stored_point
    from events.models import Event, Request

    req_ids = places.requests_of(key)
    if req_ids:
        for req in (
            Request.objects.filter(tenant_id=tenant_id, pk__in=req_ids)
            .select_related("map_point")
            .order_by("-pk")
        ):
            pt = _stored_point(req, getattr(req, "map_point", None))
            if pt is not None:
                return pt
            coords = _parse_valid_coordinates(getattr(req, "coordinates", None))
            if coords is not None:
                return coords

    ev_ids = places.events_of(key)
    if ev_ids:
        for ev in (
            Event.objects.filter(tenant_id=tenant_id, pk__in=ev_ids)
            .select_related("map_point")
            .order_by("-pk")
        ):
            try:
                mp = ev.map_point
            except Exception:  # noqa: BLE001
                mp = None
            pt = _stored_point(ev, mp)
            if pt is not None:
                return pt
            coords = _parse_valid_coordinates(getattr(ev, "coordinates", None))
            if coords is not None:
                return coords

    return None, None


def _build_store_profile_uncached(
    tenant_id: int,
    raw_key,
    *,
    staff: bool,
    today: date,
    distributor_ids: list[int] | None = None,
    note_only: bool = False,
    staff_text: bool = False,
) -> StoreProfile | None:
    from recaps import explain_text
    from recaps.explain_facts import recap_facts
    from recaps.feedback_themes import gather_comments
    from recaps.store_places import store_header, tenant_places, valid_key

    key = valid_key(raw_key)
    if key is None:
        from store_logistics.service import (
            get_store_logistics_note,
            resolve_non_request_store,
        )

        non_req = resolve_non_request_store(tenant_id, str(raw_key or ""))
        if non_req is None:
            return None
        logistics_notes, logistics_notes_updated_at = get_store_logistics_note(
            tenant_id,
            store_key=non_req["key"],
            store_name=non_req["name"],
            address=non_req["address"],
            coordinates=non_req["coordinates"],
        )
        non_req_coords = _parse_valid_coordinates(non_req.get("coordinates"))
        return StoreProfile(
            store_key=non_req["key"],
            name=non_req["name"],
            address=non_req["address"],
            city=non_req["city"],
            state=non_req["state"],
            summary="",
            summary_source="none",
            totals=StoreTotals(
                visits=0,
                upcoming=0,
                approved_recaps=0,
                consumers=0,
                units_sold=0,
                conversion=None,
                average_consumers=None,
                average_units_sold=None,
                first_visit=None,
                last_visit=None,
            ),
            visits=[],
            visit_total=0,
            products=[],
            comments=[],
            photos=[],
            staff=StoreStaffView(people=[], flags=[], in_review=0) if staff else None,
            logistics_notes=logistics_notes,
            logistics_notes_updated_at=logistics_notes_updated_at,
            lat=non_req_coords[0] if non_req_coords else None,
            lng=non_req_coords[1] if non_req_coords else None,
        )
    places = tenant_places(tenant_id)
    if not places.has(key):
        return None
    header = store_header(tenant_id, places, key)
    events = _store_events(tenant_id, places, key, distributor_ids)
    if distributor_ids and not events:
        return None
    recaps = _store_recaps(events)
    by_recap = {(r["kind"], r["id"]): r for r in recaps}

    # The dashboards' rows, kept to this store's events (also keep all_facts for
    # store vs. brand/chain benchmarking with zero extra DB work).
    all_facts = recap_facts(tenant_id, None, None)
    facts = [f for f in all_facts if f["event_id"] in events]
    custom_ids = [f["id"] for f in facts if f["kind"] == "custom"]
    legacy_ids = [f["id"] for f in facts if f["kind"] == "legacy"]

    per_event: dict[int, dict] = {}
    for fact in facts:
        held = per_event.setdefault(
            fact["event_id"],
            {"consumers": None, "units": None, "base": None, "recap": None},
        )
        for name in ("consumers", "units", "base"):
            if fact[name] is not None:
                held[name] = (held[name] or 0) + fact[name]
        if held["recap"] is None:
            held["recap"] = by_recap.get((fact["kind"], fact["id"]))
    in_review = {r["event_id"]: r for r in recaps if not r["approved"]}

    visits: list[tuple] = []
    for pk, event in events.items():
        figures = per_event.get(pk)
        recap = figures["recap"] if figures else None
        if figures:
            status = VISIT_APPROVED
        elif event["day"] and event["day"] > today:
            status = VISIT_UPCOMING
        elif staff and pk in in_review:
            status, recap = VISIT_IN_REVIEW, in_review[pk]
        else:
            status = VISIT_NO_RECAP
        visits.append(
            (
                event["day"] or date.min,
                pk,
                StoreVisit(
                    event_id=strawberry.ID(str(pk)),
                    event_uuid=event["uuid"],
                    request_uuid=event["request_uuid"],
                    title=event["name"] or header["name"] or "Visit",
                    date=event["day"].isoformat() if event["day"] else None,
                    activation_type=event["type"],
                    status=status,
                    recap_uuid=recap["uuid"] if recap else None,
                    recap_kind=recap["kind"] if recap else None,
                    consumers=figures["consumers"] if figures else None,
                    units_sold=figures["units"] if figures else None,
                    conversion=(
                        _rate(figures["units"] or 0, figures["base"] or 0)
                        if figures
                        else None
                    ),
                    conversion_base=figures["base"] if figures else None,
                ),
            )
        )
    visits.sort(key=lambda item: (item[0], item[1]), reverse=True)

    with_consumers = [f["consumers"] for f in facts if f["consumers"] is not None]
    counted = [f for f in facts if f["base"]]
    consumers = sum(with_consumers)
    units = sum(f["units"] or 0 for f in counted)
    base = sum(f["base"] for f in counted)
    past = sorted(e["day"] for e in events.values() if e["day"] and e["day"] <= today)
    recap_days = sorted(f["day"] for f in facts)
    totals = {
        "visits": len(past),
        "upcoming": sum(1 for e in events.values() if e["day"] and e["day"] > today),
        "approved_recaps": len(facts),
        "consumers": consumers,
        "units_sold": units,
        "conversion": _rate(units, base),
        "conversion_base": base,
        "average_consumers": (
            round(consumers / len(with_consumers), 1) if with_consumers else None
        ),
        "average_units_sold": round(units / len(counted), 1) if counted else None,
        "first_visit": past[0].isoformat() if past else None,
        "last_visit": past[-1].isoformat() if past else None,
        "first_recap": recap_days[0] if recap_days else None,
        "last_recap": recap_days[-1] if recap_days else None,
    }

    products = _products(tenant_id, custom_ids, legacy_ids)
    summary, source = "", "none"
    draft = summary_draft(
        header["name"], totals, products[0]["label"] if products else None
    )
    if draft is not None and distributor_ids:
        # The written text is kept per store, so it is not made per distributor.
        summary, source = draft.template, explain_text.SOURCE_TEMPLATE
    elif draft is not None and not note_only:
        written = explain_text.write(tenant_id, KIND, key, [draft])[0]
        summary, source = written.text, written.source

    comments: list[StoreComment] = []
    if (custom_ids or legacy_ids) and not note_only:
        found, _cut = gather_comments(
            tenant_id, None, None, legacy_ids=legacy_ids, custom_ids=custom_ids
        )
        for comment in found[:MAX_COMMENTS]:
            kind = "custom" if comment.recap.startswith("C") else "legacy"
            recap = by_recap.get((kind, int(comment.recap[1:])))
            comments.append(
                StoreComment(
                    text=comment.text,
                    kind=comment.kind,
                    recap_uuid=recap["uuid"] if recap else None,
                    recap_kind=kind if recap else None,
                )
            )

    from store_logistics.service import get_store_logistics_note

    logistics_notes, logistics_notes_updated_at = get_store_logistics_note(
        tenant_id,
        store_key=key,
        store_name=header["name"],
        address=header["address"],
    )

    store_lat, store_lng = _store_coordinates(tenant_id, places, key)

    rebate_summary: StoreRebateSummary | None = None
    if events and not note_only:
        try:
            from decimal import Decimal as _Dec
            from django.db.models import Count as _Count, Q as _Q, Sum as _Sum
            from django.db.models.functions import Coalesce as _Coalesce
            from receipts.models import ConsumerReceipt

            agg = ConsumerReceipt.objects.filter(
                tenant_id=tenant_id,
                event_id__in=list(events.keys()),
            ).aggregate(
                submitted=_Count("id"),
                validated=_Count(
                    "id", filter=_Q(status=ConsumerReceipt.STATUS_VALIDATED)
                ),
                paid=_Count(
                    "id",
                    filter=_Q(
                        status=ConsumerReceipt.STATUS_VALIDATED,
                        paid_at__isnull=False,
                    ),
                ),
                rejected=_Count(
                    "id", filter=_Q(status=ConsumerReceipt.STATUS_REJECTED)
                ),
                rebate_paid=_Sum(
                    "reward_amount",
                    filter=_Q(
                        status=ConsumerReceipt.STATUS_VALIDATED,
                        paid_at__isnull=False,
                    ),
                ),
                rebate_committed=_Sum(
                    "reward_amount",
                    filter=_Q(status=ConsumerReceipt.STATUS_VALIDATED),
                ),
                purchase_total=_Sum(_Coalesce("ocr_amount", "amount")),
            )
            sub_c = int(agg.get("submitted") or 0)
            if sub_c > 0:
                val_c = int(agg.get("validated") or 0)
                consumers_total = int(totals.get("consumers") or 0)
                rebate_summary = StoreRebateSummary(
                    submitted=sub_c,
                    validated=val_c,
                    paid=int(agg.get("paid") or 0),
                    rejected=int(agg.get("rejected") or 0),
                    rebate_paid=float(agg.get("rebate_paid") or _Dec("0")),
                    rebate_committed=float(agg.get("rebate_committed") or _Dec("0")),
                    receipt_purchase_total=float(agg.get("purchase_total") or _Dec("0")),
                    redemption_rate_pct=(
                        round((val_c / float(consumers_total)) * 100.0, 1)
                        if consumers_total > 0
                        else None
                    ),
                )
        except Exception:  # noqa: BLE001
            rebate_summary = None

    # Benchmark: this store vs brand average and same-banner chain average
    benchmark: StoreBenchmark | None = None
    try:
        from events.retailer_aliases import accepted_alias_map
        from recaps.catalog_hygiene import clean_store_display_name

        if all_facts and not note_only and not distributor_ids:
            aliases_bm = accepted_alias_map(tenant_id)
            store_chain = clean_store_display_name(
                header["name"], aliases_bm, strip_store_number=True
            )
            b_cons = [f["consumers"] for f in all_facts if f["consumers"] is not None]
            b_cnt = [f for f in all_facts if f["base"]]
            b_units = sum(f["units"] or 0 for f in b_cnt)
            b_base = sum(f["base"] for f in b_cnt)
            brand_conv = _rate(b_units, b_base)
            brand_avg_c = round(sum(b_cons) / len(b_cons), 1) if b_cons else None
            brand_avg_u = round(b_units / len(b_cnt), 1) if b_cnt else None

            chain_conv = None
            chain_avg_c = None
            chain_avg_u = None
            if store_chain:
                c_facts = [
                    f
                    for f in all_facts
                    if clean_store_display_name(
                        f.get("store") or f.get("title_place"),
                        aliases_bm,
                        strip_store_number=True,
                    ).casefold()
                    == store_chain.casefold()
                ]
                if len(c_facts) >= 2:
                    c_cons = [f["consumers"] for f in c_facts if f["consumers"] is not None]
                    c_cnt = [f for f in c_facts if f["base"]]
                    c_units = sum(f["units"] or 0 for f in c_cnt)
                    c_base = sum(f["base"] for f in c_cnt)
                    chain_conv = _rate(c_units, c_base)
                    chain_avg_c = round(sum(c_cons) / len(c_cons), 1) if c_cons else None
                    chain_avg_u = round(c_units / len(c_cnt), 1) if c_cnt else None

            st_conv = totals["conversion"]
            benchmark = StoreBenchmark(
                brand_avg_conversion=brand_conv,
                brand_avg_consumers=brand_avg_c,
                brand_avg_units_sold=brand_avg_u,
                chain_name=store_chain or "",
                chain_avg_conversion=chain_conv,
                chain_avg_consumers=chain_avg_c,
                chain_avg_units_sold=chain_avg_u,
                conversion_vs_brand_pp=(
                    round(st_conv - brand_conv, 1)
                    if st_conv is not None and brand_conv is not None
                    else None
                ),
                conversion_vs_chain_pp=(
                    round(st_conv - chain_conv, 1)
                    if st_conv is not None and chain_conv is not None
                    else None
                ),
            )
    except Exception:  # noqa: BLE001
        benchmark = None

    # Store-level Shelf Audit, Before/After Shelf Photos & Field Signals (client-safe)
    shelf_audit: StoreShelfAuditSummary | None = None
    shelf_before_after: StoreShelfBeforeAfter | None = None
    field_signals: StoreFieldSignals | None = None
    if custom_ids:
        fact_by_cid = {
            int(f["id"]): f for f in facts if f["kind"] == "custom"
        }
        try:
            from recaps.models import CustomRecapFile
            from recaps.photo_gallery import _image_url
            from recaps.photo_rank import lead_photo_urls, with_feature_rank
            from recaps.shelf_check import (
                SHELF_CATEGORY_IREGEX,
                YES,
                _image_q,
                effective_answers,
                visit_answer,
            )
            from tenants.brand_kit import _format_msrp, effective_target_msrp
            from tenants.models import Tenant

            tenant_obj = Tenant.objects.filter(id=tenant_id).first()
            msrp_dec = effective_target_msrp(tenant_obj) if tenant_obj is not None else None
            target_msrp_str = _format_msrp(msrp_dec)
            target_msrp_f = float(msrp_dec) if msrp_dec is not None and msrp_dec > 0 else None

            by_recap_ans: dict[int, list[dict]] = {}
            recap_files = (
                with_feature_rank(
                    CustomRecapFile.objects.filter(
                        custom_recap_id__in=custom_ids,
                        file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
                    )
                )
                .exclude(library_tag__status="excluded")
                .filter(_image_q())
                .select_related("shelf_reading", "shelf_correction")
                .order_by("id")
            )
            by_recap_photo_url = lead_photo_urls(recap_files, _image_url)
            for rf in recap_files:
                ans = effective_answers(
                    getattr(rf, "shelf_reading", None),
                    getattr(rf, "shelf_correction", None),
                )
                if ans is not None:
                    by_recap_ans.setdefault(rf.custom_recap_id, []).append(ans)

            if by_recap_photo_url:
                dated_photo_visits: list[dict] = []
                for cid, p_url in by_recap_photo_url.items():
                    day_val = fact_by_cid.get(cid, {}).get("day")
                    if not day_val:
                        continue
                    ans_list = by_recap_ans.get(cid) or []
                    c_facings = [
                        int(a["facings"]) for a in ans_list if a.get("facings") is not None
                    ]
                    dated_photo_visits.append(
                        {
                            "cid": cid,
                            "event_date": day_val.isoformat(),
                            "photo_url": p_url,
                            "facings": max(c_facings) if c_facings else None,
                        }
                    )
                shelf_before_after = build_store_shelf_before_after(dated_photo_visits)

            if by_recap_ans:
                checks: list[StoreShelfCheckItem] = []
                on_shelf_v = 0
                tag_v = 0
                oos_v = 0
                facings_vals: list[int] = []
                price_vals: list[tuple[date, float]] = []

                ordered_cids = sorted(
                    by_recap_ans.keys(),
                    key=lambda cid: (
                        fact_by_cid.get(cid, {}).get("day") or date.min,
                        cid,
                    ),
                    reverse=True,
                )
                for cid in ordered_cids:
                    known = by_recap_ans[cid]
                    v_ans = visit_answer(known)
                    if v_ans["product_on_shelf"] == YES:
                        on_shelf_v += 1
                    if v_ans["price_tag_visible"] == YES:
                        tag_v += 1
                    has_oos = any(a.get("out_of_stock_gap") == YES for a in known)
                    if has_oos:
                        oos_v += 1
                    c_facings = [
                        int(a["facings"]) for a in known if a.get("facings") is not None
                    ]
                    c_prices = [
                        float(a["price"]) for a in known if a.get("price") is not None
                    ]
                    facings_vals.extend(c_facings)
                    day_val = fact_by_cid.get(cid, {}).get("day") or date.min
                    if c_prices:
                        price_vals.append((day_val, c_prices[-1]))
                    rec_meta = by_recap.get(("custom", cid))
                    checks.append(
                        StoreShelfCheckItem(
                            event_date=day_val.isoformat() if day_val != date.min else "",
                            recap_uuid=rec_meta["uuid"] if rec_meta else "",
                            product_on_shelf=str(v_ans["product_on_shelf"]),
                            price_tag_visible=str(v_ans["price_tag_visible"]),
                            out_of_stock_gap="yes" if has_oos else "no",
                            facings=c_facings[-1] if c_facings else None,
                            price=f"{c_prices[-1]:.2f}" if c_prices else None,
                            photo_url=by_recap_photo_url.get(cid),
                        )
                    )

                audited_n = len(ordered_cids)
                latest_p = price_vals[0][1] if price_vals else None
                drift_pct = (
                    round(((latest_p - target_msrp_f) / target_msrp_f) * 100.0, 1)
                    if latest_p is not None and target_msrp_f and target_msrp_f > 0
                    else None
                )
                shelf_audit = StoreShelfAuditSummary(
                    audited_visits=audited_n,
                    osa_rate_pct=round((on_shelf_v / audited_n) * 100.0, 1),
                    price_tag_rate_pct=round((tag_v / audited_n) * 100.0, 1),
                    oos_gap_visits=oos_v,
                    avg_facings=(
                        round(sum(facings_vals) / len(facings_vals), 1)
                        if facings_vals
                        else None
                    ),
                    latest_price=f"{latest_p:.2f}" if latest_p is not None else None,
                    target_msrp=target_msrp_str,
                    price_drift_pct=drift_pct,
                    recent_checks=checks[:12],
                )
        except Exception:  # noqa: BLE001
            shelf_audit = None

        try:
            from recaps.models import CustomRecap
            from recaps.saved_text import read_signals

            sig_rows = list(
                CustomRecap.objects.filter(
                    id__in=custom_ids, archived_at__isnull=True
                ).values_list("id", "store_signals")
            )
            signals = read_signals(
                dict(sig_rows), tenant_id=tenant_id, staff=staff or staff_text
            )

            sig_rows.sort(
                key=lambda item: (
                    fact_by_cid.get(int(item[0]), {}).get("day") or date.min,
                    int(item[0]),
                ),
                reverse=True,
            )
            dated_sigs: list[tuple[str, dict]] = []
            for cid, _raw in sig_rows:
                day_obj = fact_by_cid.get(int(cid), {}).get("day")
                day_str = day_obj.isoformat() if isinstance(day_obj, date) else ""
                sig = signals[cid]
                if sig.get("has_signal"):
                    dated_sigs.append((day_str, sig))
            field_signals = aggregate_store_field_signals(dated_sigs)
        except Exception:  # noqa: BLE001
            field_signals = None

    # Store-level live 2–4 week POS halo trajectory
    pos_halo: StorePosHalo | None = None
    try:
        from brand_insights.pitch_qbr_data import build_pitch_pos_halo
        from pilot.imports import brand_included_visits_queryset
        from tenants.models import Tenant

        t_obj = Tenant.objects.filter(id=tenant_id).first()
        if t_obj is not None and not note_only and not distributor_ids:
            store_visits = list(
                brand_included_visits_queryset(t_obj, every_recap=staff).filter(
                    store_key=key
                )
            )
            if store_visits:
                v_dates = [v.visit_date for v in store_visits if v.visit_date]
                if v_dates:
                    raw_halo = build_pitch_pos_halo(
                        t_obj,
                        visits=store_visits,
                        period_start=min(v_dates),
                        period_end=max(v_dates),
                        scoped=True,
                    )
                    if raw_halo.get("available"):
                        pos_halo = StorePosHalo(
                            available=True,
                            note=str(raw_halo.get("note") or ""),
                            baseline_avg_units=raw_halo.get("baselineAvgUnits"),
                            demo_week_lift_pct=raw_halo.get("demoWeekLiftPct"),
                            post_demo_halo_pct=raw_halo.get("postDemoHaloPct"),
                            weeks=[
                                StorePosHaloWeek(
                                    offset=int(w["offset"]),
                                    label=str(w["label"]),
                                    avg_units=float(w["avgUnits"]),
                                    total_units=int(w["totalUnits"]),
                                    store_weeks=int(w["storeWeeks"]),
                                    lift_pct=w.get("liftPct"),
                                )
                                for w in (raw_halo.get("weeks") or [])
                            ],
                        )
    except Exception:  # noqa: BLE001
        pos_halo = None

    from django.core import signing

    share_token = signing.dumps(
        {"t": int(tenant_id), "k": key},
        salt="spark.store-dossier.v1",
        compress=True,
    )

    return StoreProfile(
        store_key=key,
        name=header["name"],
        address=header["address"],
        city=header["city"],
        state=header["state"],
        summary=summary,
        summary_source=source,
        totals=StoreTotals(
            **{
                k: v
                for k, v in totals.items()
                if k not in ("first_recap", "last_recap")
            }
        ),
        visits=[visit for _day, _pk, visit in visits[:MAX_VISITS]],
        visit_total=len(visits),
        products=[
            StoreProduct(label=p["label"], samples=p["samples"], sold=p["sold"])
            for p in products
        ],
        comments=comments,
        photos=(
            [] if note_only else [StorePhoto(**p) for p in _photos(tenant_id, custom_ids)]
        ),
        staff=_staff_view(events, recaps) if staff else None,
        logistics_notes=logistics_notes,
        logistics_notes_updated_at=logistics_notes_updated_at,
        lat=store_lat,
        lng=store_lng,
        rebates=rebate_summary,
        benchmark=benchmark,
        shelf_audit=shelf_audit,
        shelf_before_after=shelf_before_after,
        field_signals=field_signals,
        pos_halo=pos_halo,
        # The shared page covers the whole brand's visits to the store.
        share_token="" if distributor_ids else share_token,
    )


def build_store_profile(
    tenant_id: int,
    raw_key,
    *,
    staff: bool,
    today: date | None = None,
    distributor_ids: list[int] | None = None,
    note_only: bool = False,
    staff_text: bool = False,
) -> StoreProfile | None:
    """``distributor_ids`` keeps it to one distributor's visits, with no brand
    averages, retail sales or share link, and None without a visit. ``note_only``
    is for a reader of the name, totals and field signals: no model call, no
    comments, photos or comparisons. ``staff_text`` is for Ignite staff reading
    the brand's page: the saved store signals as they are, nothing else more."""
    from events.live_board import _ops_today
    from recaps.report_cache import cached_tenant_report

    eff_today = today or _ops_today()
    clean_key = str(raw_key or "").strip()
    return cached_tenant_report(
        # v2: adds conversion_base to the totals and visits.
        # v3: names two product lines share.
        "storeProfile_v3",
        int(tenant_id),
        {
            "key": clean_key,
            "staff": bool(staff),
            "today": eff_today.isoformat(),
            "distributors": sorted(distributor_ids or []),
            "note_only": bool(note_only),
            "staff_text": bool(staff_text),
        },
        lambda: _build_store_profile_uncached(
            int(tenant_id),
            clean_key,
            staff=bool(staff),
            today=eff_today,
            distributor_ids=distributor_ids,
            note_only=bool(note_only),
            staff_text=bool(staff_text),
        ),
        deepcopy_result=False,
        domain="all",
        # Its text comes from the AI service.
        share=False,
    )


def recap_store_key(
    tenant_id: int,
    raw_recap_id: str,
    *,
    staff: bool,
    distributor_ids: list[int] | None = None,
) -> str | None:
    """The store a recap was filed at, or None when it cannot be told, or
    when the caller may not see the recap."""
    from recaps.scoped_ai import _load_recap
    from recaps.store_places import tenant_places

    recap = _load_recap(tenant_id, str(raw_recap_id or ""), client_safe=not staff)
    if recap is None or not getattr(recap, "event_id", None):
        return None
    if not distributor_has_event(distributor_ids, recap.event_id):
        return None
    return tenant_places(tenant_id).for_event_ids([recap.event_id]).get(recap.event_id)


@strawberry.type
class StoreProfileQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def store_profile(
        self, info: strawberry.Info, tenant_id: strawberry.ID, store_key: str
    ) -> StoreProfile | None:
        """One store of one brand. Null when the key is not a store of the
        brand the caller may read."""
        from recaps.explain_schema import _scope

        target, staff = await _scope(info, tenant_id)
        if target is None:
            return None
        user = info.context.request.user

        def _build(brand_id: int) -> StoreProfile | None:
            from events.distributor_scope import user_distributor_ids

            return build_store_profile(
                brand_id,
                store_key,
                staff=staff,
                distributor_ids=user_distributor_ids(user, brand_id),
            )

        try:
            return await run_offthread(_build, target)
        except Exception as exc:  # noqa: BLE001
            logger.exception("storeProfile failed tenant=%s: %s", target, exc)
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_store_key(
        self, info: strawberry.Info, tenant_id: strawberry.ID, recap_id: strawberry.ID
    ) -> str | None:
        """The store key for a recap's store name link."""
        from recaps.explain_schema import _scope

        target, staff = await _scope(info, tenant_id)
        if target is None:
            return None
        distributor_ids = await caller_distributor_ids(info, target)
        try:
            return await run_offthread(
                lambda: recap_store_key(
                    target,
                    str(recap_id),
                    staff=staff,
                    distributor_ids=distributor_ids,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("recapStoreKey failed tenant=%s: %s", target, exc)
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_store_links(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> list[StoreLink]:
        """Retailer names that are exactly one store, for linking a chart
        row to its store page. A banner with several locations is left out."""
        from recaps.explain_schema import _scope
        from recaps.store_places import named_store_links

        target, _staff = await _scope(info, tenant_id)
        if target is None:
            return []
        distributor_ids = await caller_distributor_ids(info, target)
        try:
            rows = await run_offthread(
                lambda: named_store_links(target, distributor_ids)
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("tenantStoreLinks failed tenant=%s: %s", target, exc)
            return []
        return [StoreLink(name=r["name"], store_key=r["store_key"]) for r in rows]
