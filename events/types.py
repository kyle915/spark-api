from __future__ import annotations

from typing import Any, List, TYPE_CHECKING, Annotated

import strawberry
import strawberry_django
from strawberry.relay import Node

import dataclasses
import datetime
import logging
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from asgiref.sync import sync_to_async
from tenants.types import SparkUserType, TenantType
from utils.graphql.ba_privacy import (
    BaViewer,
    StaffEmailPrivate,
    resolve_ba_viewer,
    short_ba_name,
    short_ba_user_name,
)
from utils.stored_links import CATALOG_PICTURE_FOLDERS, saved_file_url

from . import models
from .cancelled import live_event_q
from .co_brands import co_brand_lines, co_brand_rows
from .distributor_scope import caller_distributor_ids
from .market import market_for

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from events.activation_plans import ActivationPlanType
    from recaps.types import CustomRecap, CustomRecapTemplate, Recap


async def _request_was_deleted(event) -> bool:
    """Whether the request behind this event was deleted. Asks the database
    only when the answer is not already on the loaded row."""
    loaded = event.__dict__
    if "request_id" in loaded and loaded["request_id"] is None:
        return False
    request = event._state.fields_cache.get("request")
    if request is not None and "deleted_at" in request.__dict__:
        return request.deleted_at is not None
    return not await models.Event.objects.filter(live_event_q(""), pk=event.pk).aexists()


def _serialize_dt(value, offset_minutes: int = 0):
    """Serialize datetime applying explicit offset (minutes) and no server TZ conversion.

    DEPRECATED for any caller that has access to a TimeZone row — use
    `_serialize_dt_for_tz` instead. This signature only knows about a
    fixed offset and therefore can't get DST right (the canonical case:
    Pacific rows stored with offset -480 under-shift during PDT by 1 hour,
    which is exactly the symptom Kyle reported on Liquid Death edits).
    Kept for `date`-only fields where DST doesn't matter and for any
    legacy resolvers we haven't migrated yet.
    """
    if not value:
        return None
    # Normalize to UTC to remove server TZ influence
    if hasattr(value, "tzinfo") and timezone.is_aware(value):
        value = value.astimezone(datetime.timezone.utc)
    # If naive, assume stored in UTC
    if not hasattr(value, "tzinfo") or not timezone.is_aware(value):
        value = value.replace(tzinfo=datetime.timezone.utc)
    # Apply desired offset (event/request timezone)
    value = value + datetime.timedelta(minutes=offset_minutes)
    return value.replace(tzinfo=None).isoformat()


def _serialize_dt_for_tz(value, tz_row):
    """DST-aware variant — converts a UTC datetime to a naive ISO string
    in the request/event's local timezone. Use this for `start_time` /
    `end_time` resolvers so PDT-vs-PST is computed against the actual
    datetime, not a static `TimeZone.offset` int.
    """
    # Import inside the function to avoid a circular import when
    # utils/tz.py is imported during Django startup before events.types
    # has finished registering its strawberry types.
    from utils.tz import naive_local_iso

    return naive_local_iso(value, tz_row)


def _get_field(instance, name: str):
    """Safely fetch a model field value, bypassing descriptor overrides."""
    try:
        field = instance._meta.get_field(name)
        return field.value_from_object(instance)
    except Exception:
        return None


def _market_sync_ready(obj) -> bool:
    """True when ``location`` (and its ``state``) and ``state`` are already loaded."""
    state = getattr(obj, "_state", None)
    fc = getattr(state, "fields_cache", None) if state is not None else None
    if not isinstance(fc, dict):
        return False
    if "location" not in fc or "state" not in fc:
        return False
    loc = fc["location"]
    if loc is not None:
        loc_state = getattr(loc, "_state", None)
        loc_fc = getattr(loc_state, "fields_cache", None) if loc_state is not None else None
        if not isinstance(loc_fc, dict) or "state" not in loc_fc:
            return False
    return True


def _get_offset_minutes_from_instance(instance) -> int:
    """Return timezone offset in minutes without extra queries.

    DEPRECATED in favor of resolving the full TimeZone row and using
    `_serialize_dt_for_tz`. Kept so any callers we haven't migrated
    yet keep working.
    """
    try:
        tz = getattr(instance, "timezone", None)
        return int(tz.offset) if tz and tz.offset is not None else 0
    except Exception:
        return 0


_TZ_ROW_BY_ID_CACHE: dict[int, models.TimeZone] = {}


def _get_tz_row_from_instance(instance):
    """Return the TimeZone instance attached to an event/request, or None."""
    try:
        state = getattr(instance, "_state", None)
        fields_cache = getattr(state, "fields_cache", None)
        if isinstance(fields_cache, dict) and "timezone" in fields_cache:
            tz = fields_cache["timezone"]
            if tz is not None and getattr(tz, "id", None) is not None:
                _TZ_ROW_BY_ID_CACHE[tz.id] = tz
            return tz
        tz_id = getattr(instance, "timezone_id", None)
        if tz_id is None:
            return None
        if tz_id in _TZ_ROW_BY_ID_CACHE:
            return _TZ_ROW_BY_ID_CACHE[tz_id]
        try:
            for row in models.TimeZone.objects.all():
                _TZ_ROW_BY_ID_CACHE[row.id] = row
        except Exception:
            logger.warning(
                "Failed populating TimeZone cache for tz_id=%s",
                tz_id,
                exc_info=True,
            )
        if tz_id in _TZ_ROW_BY_ID_CACHE:
            return _TZ_ROW_BY_ID_CACHE[tz_id]
        return getattr(instance, "timezone", None)
    except Exception:
        return None


@strawberry_django.type(models.EventType)
class EventType(Node):
    uuid: str
    name: str
    is_default: bool
    slug: str | None
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class EventTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    event_type: EventType | None = None


@strawberry_django.type(models.TimeZone)
class TimeZone(Node):
    uuid: str
    name: str
    code: str
    offset: int
    created_at: str
    updated_at: str


@strawberry.type
class TimeZoneResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    timezone: TimeZone | None = None


@strawberry_django.type(models.EventStatus)
class EventStatus(Node):
    uuid: str
    name: str
    slug: str
    is_default: bool
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class EventStatusDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    event_status: EventStatus | None = None


@strawberry_django.type(models.State)
class State(Node):
    uuid: str
    name: str
    code: str
    created_at: str
    updated_at: str


@strawberry_django.type(models.Location)
class Location(Node):
    uuid: str
    name: str
    code: str
    zip: str
    state: State | None = None
    created_at: str
    updated_at: str


@strawberry.type
class LocationDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    location: Location | None = None


@strawberry_django.type(models.Client)
class Client(Node):
    uuid: str
    name: str
    email: str = strawberry_django.field(extensions=[StaffEmailPrivate("email", "")])
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class ClientDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    client: Client | None = None


@strawberry_django.type(models.Distributor)
class Distributor(Node):
    uuid: str
    name: str
    email: str | None = strawberry_django.field(
        extensions=[StaffEmailPrivate("email")]
    )
    tenant_id: strawberry.ID
    location: Location | None = None
    state: State | None = None
    created_at: str
    updated_at: str


@strawberry.type
class DistributorDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    distributor: Distributor | None = None


@strawberry_django.type(models.Retailer)
class Retailer(Node):
    uuid: str
    name: str
    address: str | None
    store_contact: str | None
    is_national: bool
    tenant_id: strawberry.ID
    location: Location | None = None
    created_at: str
    updated_at: str


@strawberry.type
class RetailerDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    retailer: Retailer | None = None


@strawberry_django.type(models.ProductType)
class ProductType(Node):
    uuid: str
    name: str
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class ProductTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    product_type: ProductType | None = None


@strawberry_django.type(models.Product)
class Product(Node):
    uuid: str
    name: str
    description: str | None = None
    is_archived: bool = False
    product_type: ProductType | None = None
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str

    @strawberry.field(name="archivedAt")
    def archived_at_iso(self) -> str | None:
        val = self.__dict__.get("archived_at")
        if val is None:
            try:
                val = getattr(self, "archived_at", None)
            except Exception:
                return None
        if not val:
            return None
        return val.isoformat() if hasattr(val, "isoformat") else str(val)

    @strawberry.field(name="image")
    def image_url(self) -> str | None:
        """Return the public URL for the product image if one exists.

        Aliased via name= so the resolver method doesn't shadow the
        Django ImageField on `self`.

        Pattern: __dict__ fast path, then a getattr fallback wrapped
        in a broad except. Bare __dict__-only is too strict (breaks
        optimizer-deferred queries); bare getattr triggers FieldFile
        lazy load → refresh_from_db → SynchronousOnlyOperation in
        async resolvers. The try/except gives us the fallback's
        coverage without the crash — if we can't read the column,
        return None.
        """
        field_file = self.__dict__.get("image")
        if field_file is None:
            try:
                field_file = getattr(self, "image", None)
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        return saved_file_url(blob, CATALOG_PICTURE_FOLDERS)


@strawberry.type
class RequestCoBrandType:
    tenant_pk: int
    tenant_name: str
    products: List[Product]


@strawberry.type
class ProductDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    product: Product | None = None


@strawberry.type
class RenameCatalogLabelResponse:
    success: bool
    message: str
    recaps_updated: int
    client_mutation_id: strawberry.ID | None = None


@strawberry_django.type(models.RequestType)
class RequestType(Node):
    uuid: str
    name: str
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class RequestTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_type: RequestType | None = None


@strawberry_django.type(models.BillingEntity)
class BillingEntity(Node):
    uuid: str
    name: str
    state: State | None = None
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class BillingEntityDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    billing_entity: BillingEntity | None = None


@strawberry_django.type(models.RequestStatus)
class RequestStatus(Node):
    uuid: str
    name: str
    slug: str
    create_event: bool
    is_default: bool
    created_at: str
    updated_at: str


@strawberry.type
class RequestStatusDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_status: RequestStatus | None = None


@strawberry.type
class OpenShiftAdminType:
    """Admin-side view of a shift-swap slot — a shift a BA dropped that
    reopened for self-serve claim. ``status`` is "open" (still claimable) or
    "claimed" (another BA grabbed it). Surfaced on the request so RMMs see
    swap activity at a glance."""

    uuid: strawberry.ID
    event_uuid: strawberry.ID
    event_name: str | None
    released_by_name: str | None
    claimed_by_name: str | None
    claimed_at: str | None
    created_at: str | None
    status: str


@strawberry.type
class CaseDropDeliveryProofType:
    """Recipient-confirmed delivery proof for an unstaffed Case Drop stop."""

    confirmed_at: str
    recipient_name: str
    note: str
    photo_url: str | None = None


@strawberry_django.type(models.Request)
class Request(Node):
    uuid: str

    @strawberry.field
    def name(self) -> str:
        return _get_field(self, "name") or ""

    @strawberry.field
    def date(self) -> str | None:
        return _serialize_dt_for_tz(
            _get_field(self, "date"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def start_time(self) -> str | None:
        # Use the DST-aware path so a Pacific request renders 12:00 PM
        # in May (PDT) and 12:00 PM in February (PST) without depending
        # on a static -480/-420 minutes field. See utils/tz.py.
        return _serialize_dt_for_tz(
            _get_field(self, "start_time"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def end_time(self) -> str | None:
        return _serialize_dt_for_tz(
            _get_field(self, "end_time"), _get_tz_row_from_instance(self)
        )

    address: str
    decline_reason: str | None = None
    reviewed: bool
    scheduling_status: str | None = None
    is_non_active_product_required: bool | None = None
    account_spend_amount: str | None = None
    event_assets_needed: str | None = None
    load_in_time: str | None = None
    onsite_poc: str | None = None
    additional_team_details: str | None = None
    cases_to_be_shipped: str | None = None
    store_number: str | None = None
    ba_count: int | None = None
    notes: str | None = None
    coordinates: List[float]
    requestor_email: str | None = strawberry_django.field(
        extensions=[StaffEmailPrivate("requestor_email")]
    )
    client_name: str | None = None
    client_email: str | None = strawberry_django.field(
        extensions=[StaffEmailPrivate("client_email")]
    )
    distributor_name: str | None = None
    distributor_email: str | None = strawberry_django.field(
        extensions=[StaffEmailPrivate("distributor_email")]
    )
    retailer_name: str | None = None
    retailer_address: str | None = None
    retailer_store_contact: str | None = None
    store_manager_name: str | None = None
    store_manager_phone: str | None = None
    timezone: TimeZone | None = None
    client: Client | None = None
    billing_entity: BillingEntity | None = None
    distributor: Distributor | None = None
    retailer: Retailer | None = None
    location: Location | None = None
    state: State | None = None

    @strawberry.field
    async def market(self) -> str | None:
        """"City, ST" from this request's own address (then its location /
        state). Never the shared banner retailer's location."""
        if _market_sync_ready(self):
            return market_for(self).label
        return (await sync_to_async(market_for)(self)).label

    @strawberry.field
    async def market_state_code(self) -> str | None:
        if _market_sync_ready(self):
            return market_for(self).state_code
        return (await sync_to_async(market_for)(self)).state_code

    @strawberry.field
    async def case_drop_proof_token(self) -> str | None:
        """Signed public token for /drop/:token QR confirmation on Case Drops."""
        from events.activation_plans import classify_request_channel
        from events.case_drop_proof import make_case_drop_token

        def _compute() -> str | None:
            rt = getattr(self, "request_type", None)
            rt_name = getattr(rt, "name", None)
            ch = classify_request_channel(
                rt_name, getattr(self, "cases_to_be_shipped", None)
            )
            if ch != "product_seeding":
                return None
            pk = getattr(self, "id", None)
            if not pk:
                return None
            return make_case_drop_token(int(pk))

        return await sync_to_async(_compute)()

    @strawberry.field
    def carrier_tracking_url(self) -> str | None:
        """Direct UPS / FedEx / USPS / DHL tracking URL when tracking # is present."""
        from events.case_drop_proof import parse_carrier_tracking

        parsed = parse_carrier_tracking(getattr(self, "notes", None))
        return parsed["trackingUrl"] if parsed else None

    @strawberry.field
    def case_drop_delivery_proof(self) -> CaseDropDeliveryProofType | None:
        """Structured delivery confirmation metadata from /drop/:token QR scan."""
        from events.case_drop_proof import extract_delivery_proof

        proof = extract_delivery_proof(getattr(self, "notes", None), getattr(self, "id", 0))
        if not proof:
            return None
        return CaseDropDeliveryProofType(
            confirmed_at=proof["confirmedAt"],
            recipient_name=proof["recipientName"],
            note=proof["note"],
            photo_url=proof["photoUrl"],
        )

    @strawberry.field
    async def activation_plan(self, info: strawberry.Info) -> Annotated[
        "ActivationPlanType", strawberry.lazy("events.activation_plans")
    ] | None:
        """Optional Activation Plan this request belongs to (FMM slate).

        List rows return the plan identity only (pipeline zeros) so Master
        Tracker stays cheap; Plan detail recomputes pipeline counts. A
        distributor login gets the plan's name and dates, not the brand's
        brief, budget and targets.
        """
        from events.activation_plans import (
            ActivationPlanPipeline,
            ActivationPlanType,
            _empty_outcomes,
        )

        plan_id = getattr(self, "activation_plan_id", None)
        if not plan_id:
            return None

        # Prefer the select_related cache from RequestQueriesService._SELECT_RELATED
        # so list resolvers (TrackerListQuery) do not fire an N+1 query per row.
        state = getattr(self, "_state", None)
        fields_cache = getattr(state, "fields_cache", None) if state is not None else None
        if isinstance(fields_cache, dict) and "activation_plan" in fields_cache:
            plan = fields_cache["activation_plan"]
        else:
            def _load():
                return models.ActivationPlan.objects.filter(id=plan_id).first()

            plan = await sync_to_async(_load)()
        if plan is None:
            return None
        if await caller_distributor_ids(info, getattr(plan, "tenant_id", None)):
            return ActivationPlanType(
                id=strawberry.ID(str(plan.id)),
                uuid=str(plan.uuid),
                name=plan.name or "",
                concept_brief="",
                start_date=plan.start_date.isoformat() if plan.start_date else None,
                end_date=plan.end_date.isoformat() if plan.end_date else None,
                markets=[],
            )
        budget_val = getattr(plan, "budget_dollars", None)
        return ActivationPlanType(
            id=strawberry.ID(str(plan.id)),
            uuid=str(plan.uuid),
            name=plan.name or "",
            concept_brief=plan.concept_brief or "",
            start_date=plan.start_date.isoformat() if plan.start_date else None,
            end_date=plan.end_date.isoformat() if plan.end_date else None,
            markets=list(plan.markets or []),
            activation_types=list(getattr(plan, "activation_types", None) or []),
            stage=(getattr(plan, "stage", None) or "active").strip() or "active",
            target_count=plan.target_count,
            target_samples=getattr(plan, "target_samples", None),
            target_units_sold=getattr(plan, "target_units_sold", None),
            target_cases=getattr(plan, "target_cases", None),
            budget_dollars=float(budget_val) if budget_val is not None else None,
            focus_retailers=list(getattr(plan, "focus_retailers", None) or []),
            focus_skus=list(getattr(plan, "focus_skus", None) or []),
            request_count=0,
            pipeline=ActivationPlanPipeline(
                planned=0, approved=0, staffed=0, executed=0, verified=0
            ),
            outcomes=_empty_outcomes(),
        )

    @strawberry.field
    async def store_managers(self) -> List[RequestStoreManager]:
        cached = getattr(self, "_prefetched_objects_cache", {}).get(
            "requests_stores_manager"
        )
        if cached is not None:
            return list(cached)
        return await sync_to_async(list)(self.requests_stores_manager.all())

    @strawberry.field
    async def products(self) -> List[Product]:
        cached = getattr(self, "_prefetched_objects_cache", {}).get("request_product")
        if cached is not None:
            return [item.product for item in cached if item.product]
        items = await sync_to_async(list)(
            self.request_product.select_related("product").all()
        )
        return [item.product for item in items if item.product]

    @strawberry.field
    async def product_names(self) -> List[str]:
        """Distinct product names for Master Tracker SKU cell (no nested products)."""

        def _collect(rows) -> list[str]:
            names: list[str] = []
            seen: set[str] = set()
            for item in rows:
                product = getattr(item, "product", None)
                name = (getattr(product, "name", None) or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
            for line in co_brand_lines(self):
                if line not in seen:
                    seen.add(line)
                    names.append(line)
            return names

        prefetch = getattr(self, "_prefetched_objects_cache", {}) or {}
        if "request_product" in prefetch and "co_brands" in prefetch:
            return _collect(prefetch["request_product"])

        def _go() -> list[str]:
            cached = prefetch.get("request_product")
            rows = (
                list(cached)
                if cached is not None
                else list(self.request_product.select_related("product").all())
            )
            return _collect(rows)

        return await sync_to_async(_go)()

    @strawberry.field(description="Other brands sampled on a multi-brand activation.")
    async def co_brands(self) -> List["RequestCoBrandType"]:
        def _collect() -> list[RequestCoBrandType]:
            return [
                RequestCoBrandType(
                    tenant_pk=row.tenant_id,
                    tenant_name=row.tenant.name,
                    products=sorted(row.products.all(), key=lambda p: p.name or ""),
                )
                for row in co_brand_rows(self)
            ]

        prefetch = getattr(self, "_prefetched_objects_cache", {}) or {}
        if "co_brands" in prefetch:
            return _collect()

        return await sync_to_async(_collect)()

    @staticmethod
    def _open_shifts_prefetched(self_req) -> bool:
        req_pc = getattr(self_req, "_prefetched_objects_cache", None)
        if not isinstance(req_pc, dict) or "event_set" not in req_pc:
            return False
        for ev in req_pc["event_set"]:
            ev_pc = getattr(ev, "_prefetched_objects_cache", None)
            if not isinstance(ev_pc, dict) or "open_shifts" not in ev_pc:
                return False
            for r in ev_pc["open_shifts"]:
                r_state = getattr(r, "_state", None)
                r_fc = getattr(r_state, "fields_cache", None) if r_state is not None else None
                if not isinstance(r_fc, dict):
                    return False
                if getattr(r, "released_by_id", None) is not None and "released_by" not in r_fc:
                    return False
                if getattr(r, "claimed_by_id", None) is not None and "claimed_by" not in r_fc:
                    return False
        return True

    @staticmethod
    def _open_shift_rows(self_req) -> list:
        """Collect open-shift admin rows from prefetch (shared by list + scalars)."""
        memo = getattr(self_req, "_cached_open_shift_rows", None)
        if memo is not None:
            return memo

        def _name(u):
            if not u:
                return None
            full = (
                (getattr(u, "first_name", "") or "")
                + " "
                + (getattr(u, "last_name", "") or "")
            ).strip()
            return full or getattr(u, "email", None)

        ev_cache = getattr(self_req, "_prefetched_objects_cache", {}).get("event_set")
        events = list(ev_cache) if ev_cache is not None else list(
            self_req.event_set.all()
        )
        out: list[OpenShiftAdminType] = []
        for ev in events:
            os_cache = getattr(ev, "_prefetched_objects_cache", {}).get("open_shifts")
            rows = (
                list(os_cache)
                if os_cache is not None
                else list(
                    ev.open_shifts.select_related("released_by", "claimed_by").all()
                )
            )
            for r in rows:
                out.append(
                    OpenShiftAdminType(
                        uuid=strawberry.ID(str(r.uuid)),
                        event_uuid=strawberry.ID(str(getattr(ev, "uuid", ""))),
                        event_name=getattr(ev, "name", None),
                        released_by_name=_name(getattr(r, "released_by", None)),
                        claimed_by_name=_name(getattr(r, "claimed_by", None)),
                        claimed_at=(
                            r.claimed_at.isoformat()
                            if getattr(r, "claimed_at", None)
                            else None
                        ),
                        created_at=(
                            r.created_at.isoformat()
                            if getattr(r, "created_at", None)
                            else None
                        ),
                        status="claimed" if getattr(r, "claimed_at", None) else "open",
                    )
                )
        out.sort(key=lambda x: x.created_at or "", reverse=True)
        if Request._open_shifts_prefetched(self_req):
            try:
                setattr(self_req, "_cached_open_shift_rows", out)
            except Exception:
                pass
        return out

    @staticmethod
    def _open_shift_rows_for(self_req, viewer: BaViewer) -> list:
        """The same rows with "First L." names unless the viewer is staff."""
        rows = Request._open_shift_rows(self_req)
        if viewer.sees_all:
            return list(rows)
        return [
            dataclasses.replace(
                r,
                released_by_name=short_ba_name(r.released_by_name) or None,
                claimed_by_name=short_ba_name(r.claimed_by_name) or None,
            )
            for r in rows
        ]

    @strawberry.field
    async def open_shifts(self, info: strawberry.Info) -> List[OpenShiftAdminType]:
        """Shift-swap activity across this request's events — dropped slots
        that reopened for self-serve claim (open or claimed). Reads from the
        event_set__open_shifts prefetch when present (no N+1)."""
        viewer = await resolve_ba_viewer(info)
        if Request._open_shifts_prefetched(self):
            return Request._open_shift_rows_for(self, viewer)
        return await sync_to_async(Request._open_shift_rows_for)(self, viewer)

    @strawberry.field
    async def open_shifts_open(self) -> int:
        """Count of still-open dropped shifts (Master Tracker chip)."""
        if Request._open_shifts_prefetched(self):
            return sum(1 for r in Request._open_shift_rows(self) if r.status == "open")

        def _go() -> int:
            return sum(1 for r in Request._open_shift_rows(self) if r.status == "open")

        return await sync_to_async(_go)()

    @strawberry.field
    async def open_shifts_total(self) -> int:
        """Total open+claimed dropped shifts for this request."""
        if Request._open_shifts_prefetched(self):
            return len(Request._open_shift_rows(self))

        def _go() -> int:
            return len(Request._open_shift_rows(self))

        return await sync_to_async(_go)()

    @strawberry.field
    async def open_shifts_tooltip(self, info: strawberry.Info) -> str:
        """Single tooltip string for Master Tracker open-shift chip."""
        viewer = await resolve_ba_viewer(info)

        def _fmt(rows: list) -> str:
            parts: list[str] = []
            for s in rows:
                who = s.released_by_name or "A BA"
                if s.status == "claimed":
                    claim = (
                        f" → claimed by {s.claimed_by_name}"
                        if s.claimed_by_name
                        else " → claimed"
                    )
                    parts.append(f"{who} dropped{claim}")
                else:
                    parts.append(f"{who} dropped — still open")
            return " · ".join(parts)

        if Request._open_shifts_prefetched(self):
            return _fmt(Request._open_shift_rows_for(self, viewer))

        def _go() -> str:
            return _fmt(Request._open_shift_rows_for(self, viewer))

        return await sync_to_async(_go)()

    @staticmethod
    def _event_activation_key(ev) -> tuple:
        """Sort key for canonical Tracker event — newest activation first.

        Prefers ``date``, then ``start_time``, then highest id. Missing dates
        sort last so a dated reschedule beats an undated shell.
        """
        from datetime import datetime as _dt

        d = getattr(ev, "date", None)
        st = getattr(ev, "start_time", None)
        # date may be date or datetime depending on column; normalize.
        if d is not None and not isinstance(d, _dt):
            try:
                d = _dt.combine(d, _dt.min.time())
            except Exception:
                d = None
        if st is not None and not isinstance(st, _dt):
            st = None
        anchor = d or st
        return (
            1 if anchor is not None else 0,
            anchor or _dt.min.replace(tzinfo=None),
            int(getattr(ev, "id", 0) or 0),
        )

    @staticmethod
    def _events_newest_first(events: list) -> list:
        return sorted(events, key=Request._event_activation_key, reverse=True)

    @staticmethod
    def _norm_addr(value: str | None) -> str:
        return " ".join((value or "").lower().split())

    @staticmethod
    def _pick_canonical_event(events: list):
        """Primary activation for Tracker DATE / click — newest by date."""
        ordered = Request._events_newest_first(events)
        return ordered[0] if ordered else None

    @staticmethod
    def _pick_recap_event(events: list, *, request_address: str | None = None):
        """Event that holds a filed recap matching this request's venue when possible.

        Preference:
        1. Newest event with filed recaps whose address matches the request
        2. Newest event with any filed recaps
        """
        with_recaps = [
            ev for ev in events if Request._recap_total_cached(ev) > 0
        ]
        if not with_recaps:
            return None
        req_addr = Request._norm_addr(request_address)
        if req_addr:
            matched = [
                ev
                for ev in with_recaps
                if req_addr in Request._norm_addr(getattr(ev, "address", None))
                or Request._norm_addr(getattr(ev, "address", None)) in req_addr
            ]
            if matched:
                return Request._events_newest_first(matched)[0]
        return Request._events_newest_first(with_recaps)[0]

    @strawberry.field
    async def event(self) -> Event | None:
        """Canonical activation for this request — newest by date/id.

        Master Tracker used to take ``event_set.first()`` (lowest PK). After
        a reschedule or multi-day fork that pointed at the stale empty event
        while recaps lived on the newer date / address.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        if cached is not None:
            return Request._pick_canonical_event(list(cached))

        def _go():
            events = list(self.event_set.all())
            return Request._pick_canonical_event(events)

        return await sync_to_async(_go)()

    @strawberry.field
    async def events(self) -> List["Event"]:
        """All events for this request, oldest first.

        A request can spawn multiple events when an activation is
        scheduled across multiple days or venues. Front-end uses this
        to render the Field Reports panel — one section per event,
        each with its recap(s). Sorted by start_time/date ascending
        regardless of prefetch order (list prefetch is newest-first).
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        if cached is not None:
            return list(reversed(Request._events_newest_first(list(cached))))
        return await sync_to_async(list)(
            self.event_set.order_by("date", "start_time", "id")
        )

    # --- Scalar recap rollups for the Master Tracker list ---
    #
    # The tracker LIST view used to select `events { recaps { id }
    # customRecaps { id } }` per request purely to compute a recap COUNT +
    # find which event holds a recap — thousands of nested id objects over
    # the wire + into the Relay store for a big tenant. These three scalars
    # collapse that to flat numbers, computed from the SAME event_set /
    # event_set__recaps / event_set__custom_recap prefetch caches the detail
    # view already loads (no N+1, prefetch untouched). "Filed" = recap EXISTS
    # (legacy OR custom-template), matching /recaps/missing — counted off the
    # prefetch cache, so it is not approval-filtered.

    # NOTE: logic is inlined per-resolver on purpose. `self` here is the
    # Django Request model instance (strawberry_django passes the model as
    # root), NOT this type — so calling helper METHODS on self throws
    # AttributeError ('Request' object has no attribute ...). Inlining keeps
    # every access a real model attribute/manager.

    @staticmethod
    def _recap_total(ev) -> int:
        """Filed recaps (legacy + custom) on one event. Empty clock-out
        stubs do not count. DB-fallback variant: counts the (already
        filed-filtered) prefetch cache when present, else issues a
        filtered COUNT. Only call this inside sync_to_async. Called as
        Request._recap_total(ev) — never via self."""
        from recaps.filed import (
            count_filed_from_cache,
            custom_filed_q,
            legacy_filed_q,
        )

        ev_pc = getattr(ev, "_prefetched_objects_cache", {})
        r = ev_pc.get("recaps")
        cr = ev_pc.get("custom_recap")
        rc = (
            count_filed_from_cache(r, is_custom=False)
            if r is not None
            else ev.recaps.filter(legacy_filed_q()).count()
        )
        crc = (
            count_filed_from_cache(cr, is_custom=True)
            if cr is not None
            else ev.custom_recap.filter(custom_filed_q()).count()
        )
        return rc + crc

    @staticmethod
    def _recap_total_cached(ev) -> int:
        """Filed recaps on one event, counted from the prefetch cache.
        List prefetch is already filtered to filed rows; detail prefetch
        loads full rows and is filtered in memory. Missing cache → 0."""
        from recaps.filed import count_filed_from_cache

        ev_pc = getattr(ev, "_prefetched_objects_cache", {})
        r = ev_pc.get("recaps")
        cr = ev_pc.get("custom_recap")
        return count_filed_from_cache(r or [], is_custom=False) + (
            count_filed_from_cache(cr or [], is_custom=True)
        )

    # These three scalars are resolved once PER ROW — ~1,000× on the Master
    # Tracker. The event_set / recaps / custom_recap prefetch caches are always
    # present there, so we count straight off them IN MEMORY (no query, and —
    # critically — no sync_to_async, which at 3×1,000 thread hops was seconds of
    # the load). sync_to_async is used ONLY on the rare no-prefetch fallback.

    @strawberry.field
    async def recaps_filed_count(self) -> int:
        """Total *filed* recaps (legacy + custom-template) across this
        request's events — empty clock-out stubs do not count. Powers
        the Master Tracker RECAP chip and client completion %."""
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        if cached is not None:
            return sum(Request._recap_total_cached(ev) for ev in cached)

        def _count():
            return sum(Request._recap_total(ev) for ev in self.event_set.all())

        return await sync_to_async(_count)()

    @strawberry.field
    async def recap_event_uuid(self) -> str | None:
        """UUID of the event that holds the filed recap for this request.

        Prefers an event whose address matches the request (same venue), then
        the newest event with filed content — so a "N RECAP" row click lands
        on the shift that matches the Tracker row, not the oldest empty shell.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        if cached is not None:
            picked = Request._pick_recap_event(
                list(cached),
                request_address=getattr(self, "address", None),
            )
            return str(getattr(picked, "uuid", "")) or None if picked else None

        def _find():
            events = list(self.event_set.all())
            with_recaps = [
                ev for ev in events if Request._recap_total(ev) > 0
            ]
            if not with_recaps:
                return None
            req_addr = Request._norm_addr(getattr(self, "address", None))
            if req_addr:
                matched = [
                    ev
                    for ev in with_recaps
                    if req_addr
                    in Request._norm_addr(getattr(ev, "address", None))
                    or Request._norm_addr(getattr(ev, "address", None))
                    in req_addr
                ]
                if matched:
                    return str(
                        getattr(
                            Request._events_newest_first(matched)[0], "uuid", ""
                        )
                    ) or None
            return str(
                getattr(
                    Request._events_newest_first(with_recaps)[0], "uuid", ""
                )
            ) or None

        return await sync_to_async(_find)()

    @strawberry.field
    async def recap_dismissed(self) -> bool:
        """True when staff dismissed every event on this request as owing
        no recap — the Master Tracker must not show "Recap due" for it.

        Resolved once PER ROW on the tracker, so it reads the
        ``event_set__recap_dismissals`` / ``ambassadors_events`` prefetch
        caches in memory (no query, no thread hop). The single filtered
        EXISTS below is the no-prefetch fallback only.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        events = list(cached) if cached is not None else None
        if events is not None and not events:
            return False
        if events is not None and all(
            "recap_dismissals" in getattr(ev, "_prefetched_objects_cache", {})
            and "ambassadors_events" in getattr(ev, "_prefetched_objects_cache", {})
            for ev in events
        ):
            for ev in events:
                ev_pc = ev._prefetched_objects_cache
                rows = ev_pc["recap_dismissals"]
                if not rows:
                    return False  # nothing dismissed on this event: owed
                if any(d.ambassador_id is None for d in rows):
                    continue  # the whole event was dismissed
                done = {d.ambassador_id for d in rows}
                if any(
                    ae.ambassador_id not in done
                    for ae in ev_pc["ambassadors_events"]
                ):
                    return False
            return True

        def _check() -> bool:
            from events.models import Request as RequestModel
            from recaps.dismissals import request_dismissed_q

            return (
                RequestModel.objects.filter(pk=self.pk)
                .filter(request_dismissed_q())
                .exists()
            )

        return await sync_to_async(_check)()

    @strawberry.field
    async def events_count(self) -> int:
        """Number of events on this request — lets the tracker tell "no events"
        (none) apart from "events but no recap yet" (due)."""
        cached = getattr(self, "_prefetched_objects_cache", {}).get("event_set")
        if cached is not None:
            return len(cached)
        return await sync_to_async(self.event_set.count)()

    request_type: RequestType | None = None
    status: RequestStatus | None = None
    tenant_id: strawberry.ID
    tenant: TenantType | None = None
    rmm_asigned: SparkUserType | None = None
    created_by: SparkUserType | None = None
    updated_by: SparkUserType | None = None
    approved_by: SparkUserType | None = None
    created_at: str
    updated_at: str

    @strawberry.field
    async def activity_log(
        self, info: strawberry.Info
    ) -> List["RequestActivityLogEntry"]:
        """Audit trail of every meaningful change to this request.

        Newest first. Powers the timeline panel on the front-end
        request detail page so kyle / RMMs can answer "who did what
        when" without going to the DB.
        """
        from .activity_log import activity_entry_fields, visible_activity
        from .models import RequestActivityLog as _Log

        rows, is_staff = await visible_activity(
            info, _Log.objects.filter(request=self)
        )
        rows = rows.select_related("actor_user").order_by("-created_at")[:200]
        return [
            RequestActivityLogEntry(**activity_entry_fields(r, is_staff=is_staff))
            async for r in rows
        ]


@strawberry.type
class RequestActivityLogEntry:
    """Single entry in a request's append-only audit trail.

    `metadata_json` is shipped as a string-encoded JSON blob (not a raw
    JSON scalar) so the GraphQL schema stays portable across clients
    without needing a JSON scalar definition. The front-end parses on
    read.
    """

    uuid: str
    kind: str
    summary: str
    metadata_json: str
    actor_email: str | None
    actor_name: str | None
    created_at: str


@strawberry_django.type(models.RequestStoreManager)
class RequestStoreManager(Node):
    uuid: str
    name: str
    phone: str
    request_id: strawberry.ID | None = None
    request: Request | None = None
    tenant_id: strawberry.ID | None = None
    created_at: str
    updated_at: str


@strawberry.type
class RequestStoreManagerDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_store_manager: RequestStoreManager | None = None


@strawberry.type
class RequestDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: Request | None = None


@strawberry.type
class BulkCloneRequestResponse:
    """Result of `bulkCloneRequest`. `created_count` is the number of
    new requests actually saved; `created_uuids` lets the UI deep-link
    to each one (or open a filtered Master Tracker view).
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    created_count: int = 0
    created_uuids: list[str] = strawberry.field(default_factory=list)


@strawberry.type
class CreateRecurringRequestSeriesResponse:
    """Result of ``createRecurringRequestSeries``."""

    success: bool
    message: str
    created_count: int = 0
    created_request_uuids: list[str] = strawberry.field(default_factory=list)
    created_dates: list[str] = strawberry.field(default_factory=list)
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class RequestBatchRowResult:
    row_number: int
    success: bool
    message: str
    request_id: strawberry.ID | None = None
    request_uuid: str | None = None
    # True when the row was a duplicate and intentionally skipped (not
    # created, not a failure).
    skipped: bool = False


@strawberry.type
class RequestBatchImportResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    total_rows: int
    success_count: int
    failed_count: int
    rolled_back: bool
    errors: List[str]
    rows: List[RequestBatchRowResult]
    skipped_count: int = 0


@strawberry.type
class RequestBatchTemplateResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    # Public URL to a GCS-hosted copy. Legacy path — requires the
    # Cloud Run service account to have storage.objects.create on
    # the import-templates prefix. Kept for backward compat.
    file_url: str | None = None
    # Base64-encoded XLSX bytes inlined into the response. Preferred
    # — no GCS round-trip, no IAM dependencies, ~30 kB inline is
    # cheap. Front-end decodes into a Blob and triggers download.
    file_base64: str | None = None
    file_name: str | None = None


@strawberry.type
class RequestListResponse:
    total_pages: int
    requests: List[Request]


@strawberry.type
class EventAmbassador:
    """A single BA assigned to an event, for the roster panel.

    Flattens an AmbassadorEvent row down to what the /event/view
    roster UI needs: who they are (name/email) and whether they've
    confirmed (`is_approved=True`) versus are still just invited.
    """

    uuid: strawberry.ID
    name: str
    email: str
    is_approved: bool
    # Day-before confirmation stamps (ISO 8601, null until set):
    # `confirmation_requested_at` — the T-24h "confirm you're in" push went
    # out; `confirmed_at` — the BA tapped confirm or arrived/clocked in.
    # Roster chips derive from the pair: confirmed ✓ / asked-but-silent ⏳ /
    # not asked yet —.
    confirmation_requested_at: str | None = None
    confirmed_at: str | None = None


def _approved_filers(event: Any) -> set[int] | None:
    """Ambassadors with an approved recap on this event, read from recaps that
    came with the list; None when the list did not bring them."""
    cache = getattr(event, "_prefetched_objects_cache", {})
    if "recaps" not in cache or "custom_recap" not in cache:
        return None
    filers: set[int] = set()
    for recap in (*cache["recaps"], *cache["custom_recap"]):
        if not {"ambassador_id", "approved", "archived_at"} <= recap.__dict__.keys():
            return None
        if recap.approved and recap.archived_at is None and recap.ambassador_id:
            filers.add(recap.ambassador_id)
    return filers


def _shown_bookings(event: Any) -> QuerySet:
    """The bookings a brand is shown for this event. Approving a recap has not
    always approved its booking, so an approved recap is enough."""
    from ambassadors.models import AmbassadorEvent
    from recaps.models import CustomRecap, Recap

    done = {
        "event_id": OuterRef("event_id"),
        "ambassador_id": OuterRef("ambassador_id"),
        "approved": True,
        "archived_at__isnull": True,
    }
    return AmbassadorEvent.objects.filter(event_id=event.pk).filter(
        Q(is_approved=True)
        | Exists(Recap.objects.filter(**done))
        | Exists(CustomRecap.objects.filter(**done))
    )


@strawberry_django.type(models.Event)
class Event(Node):
    uuid: str
    coordinates: List[float] | None = None
    address: str
    is_national: bool
    notes: str | None = None
    request: Request | None = None
    retailer: Retailer | None = None
    distributor: Distributor | None = None
    location: Location | None = None
    state: State | None = None
    created_at: str
    updated_at: str
    tenant_id: strawberry.ID
    tenant: TenantType | None = None
    event_type: EventType | None = None
    status: EventStatus | None = None
    timezone: TimeZone | None = None
    rmm_asigned: SparkUserType | None = None
    custom_recap_template_id: strawberry.ID

    @strawberry.field
    async def custom_recap_template(
        self,
    ) -> Annotated["CustomRecapTemplate", strawberry.lazy("recaps.types")] | None:
        """The recap template for this event.

        Resolution order (first hit wins):
          1. the event's directly-linked template FK, if set;
          2. the template of a recap ALREADY filed for this event — the
             desktop already bound a template to this exact event, so it's
             authoritative (this is the Feel Free case: the approved recap
             in the dashboard points straight at the template);
          3. the tenant's template for this event's event type — the same
             tenant + event_type match the desktop recap form uses;
          4. the tenant's sole template (or sole non-Event-Activation one).

        Nearly all events have no direct `custom_recap_template_id` FK, so
        without this fallback `customRecapTemplate` was null for them. The
        mobile app gates custom-vs-legacy recap on this field, so it was
        filing the legacy photo-only form even when a matching template
        existed — the "nothing to collect the info" bug on Feel Free, whose
        events carry no matching event_type. The fallbacks align app + desktop.
        """
        from recaps.models import (
            CustomRecap as CustomRecapModel,
            CustomRecapTemplate as CustomRecapTemplateModel,
        )

        def _resolve():
            if self.custom_recap_template_id:
                return CustomRecapTemplateModel.objects.filter(
                    id=self.custom_recap_template_id
                ).first()
            if not self.tenant_id:
                return None
            # A recap already filed for THIS event is the strongest signal:
            # desktop bound a specific template to it (Feel Free's approved
            # recap). Unambiguous even when the tenant has multiple templates.
            existing_tpl_id = (
                CustomRecapModel.objects.filter(event_id=self.id)
                .order_by("-id")
                .values_list("custom_recap_template_id", flat=True)
                .first()
            )
            if existing_tpl_id:
                tpl = CustomRecapTemplateModel.objects.filter(
                    id=existing_tpl_id
                ).first()
                if tpl:
                    return tpl
            tenant_qs = CustomRecapTemplateModel.objects.filter(
                tenant_id=self.tenant_id
            )
            # Prefer the tenant + event-type match (the desktop form's match).
            # One-per-event-type is the norm; order by id for determinism.
            if self.event_type_id:
                match = (
                    tenant_qs.filter(event_type_id=self.event_type_id)
                    .order_by("id")
                    .first()
                )
                if match:
                    return match
            # Last resort: the event carries no (or a non-matching) event
            # type — see recaps.template_fallback.
            from recaps.template_fallback import fallback_template

            return fallback_template(tenant_qs)

        return await sync_to_async(_resolve, thread_sensitive=True)()

    @strawberry.field
    async def tenant_image(self) -> str | None:
        """Return the public URL for the tenant image if one exists."""
        tenant = await sync_to_async(lambda: self.tenant, thread_sensitive=True)()
        if not tenant:
            return None
        image = await sync_to_async(lambda: tenant.image, thread_sensitive=True)()
        if not image:
            return None
        try:
            blob = image.name
        except Exception:
            blob = str(image)
        return saved_file_url(blob, CATALOG_PICTURE_FOLDERS)

    @strawberry.field
    def name(self) -> str:
        return _get_field(self, "name") or ""

    @strawberry.field
    def date(self) -> str | None:
        return _serialize_dt_for_tz(
            _get_field(self, "date"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def start_time(self) -> str | None:
        # DST-aware — see Request.start_time above.
        return _serialize_dt_for_tz(
            _get_field(self, "start_time"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def end_time(self) -> str | None:
        return _serialize_dt_for_tz(
            _get_field(self, "end_time"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def new_end_time(self) -> str | None:
        return _serialize_dt_for_tz(
            _get_field(self, "new_end_time"), _get_tz_row_from_instance(self)
        )

    @strawberry.field
    def local_date(self) -> str | None:
        """The shift's calendar day at the venue, "YYYY-MM-DD".

        `date` and `startTime` are venue wall-clock strings, but day views
        need one agreed day per event: this is it (start time first, else
        date; Pacific when the event has no zone). Same rule the live board
        and the BA's Active/Upcoming split use.
        """
        from events.venue_day import OPS_TZ
        from utils.tz import resolve_zoneinfo

        source = _get_field(self, "start_time") or _get_field(self, "date")
        if not source:
            return None
        if not isinstance(source, datetime.datetime):
            return source.isoformat()
        if source.tzinfo is None:
            source = source.replace(tzinfo=datetime.timezone.utc)
        from zoneinfo import ZoneInfo

        zone = resolve_zoneinfo(_get_tz_row_from_instance(self)) or ZoneInfo(OPS_TZ)
        return source.astimezone(zone).date().isoformat()

    @strawberry.field
    async def recaps(
        self,
        info: strawberry.Info,
    ) -> List[Annotated["Recap", strawberry.lazy("recaps.types")]]:
        """All recaps filed against this event, newest first.

        Used by the front-end Field Reports panel on /request/view to
        surface what BAs reported in for the activation. Empty list
        is normal — recap is filed post-event.

        Client-only users (tenant-side, no Ignite escalation) see only
        approved recaps. Drafts / unapproved recaps would otherwise
        leak through here even though /recap/list filters them — a
        client viewing a Request page could read raw BA submissions
        before they're approved. Archived recaps are excluded the same
        way, and so are those of a deleted request (never client-visible).
        An ambassador's login sees its own.
        """
        # Local import to avoid circular import at module load time
        # (events.types ⇄ recaps.queries pull in each other).
        from recaps.queries import _is_client_only_user

        is_client_only = await _is_client_only_user(info)
        if is_client_only and await _request_was_deleted(self):
            return []
        viewer = await resolve_ba_viewer(info)

        def _client_visible(r) -> bool:
            if viewer.ambassador_login and not viewer.is_own(r.ambassador_id):
                return False
            return bool(getattr(r, "approved", False)) and getattr(
                r, "archived_at", None
            ) is None

        cached = getattr(self, "_prefetched_objects_cache", {}).get("recaps")
        if cached is not None:
            recaps = list(cached)
            if is_client_only:
                recaps = [r for r in recaps if _client_visible(r)]
            return recaps

        qs = self.recaps.order_by("-created_at")
        if is_client_only:
            qs = qs.filter(approved=True, archived_at__isnull=True)
        if viewer.ambassador_login:
            qs = qs.filter(ambassador_id__in=viewer.ambassador_ids)
        return await sync_to_async(list)(qs)

    @strawberry.field
    async def assigned_ambassadors_count(self, info: strawberry.Info) -> int:
        """Total BAs assigned to this event (invited + confirmed).

        For Ignite staff, every AmbassadorEvent row for the event regardless
        of approval state; for anyone else, the ones ``ambassadors`` lists for
        a brand: an approved booking, or an approved recap by that ambassador. Powers the Master Tracker "BA assigned"
        indicator. Reuses the `event_set__ambassadors_events` prefetch
        on the requests resolver (no extra query per row); falls back to
        a single COUNT when the relation wasn't prefetched.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get(
            "ambassadors_events"
        )
        if not (await resolve_ba_viewer(info)).sees_all:
            done = _approved_filers(self)
            if cached is None or done is None:
                return await _shown_bookings(self).acount()
            return sum(1 for ae in cached if ae.is_approved or ae.ambassador_id in done)
        if cached is not None:
            return len(cached)
        return await sync_to_async(self.ambassadors_events.count)()

    @strawberry.field
    async def confirmed_ambassadors_count(self) -> int:
        """BAs confirmed (is_approved=True) for this event.

        Subset of assignedAmbassadorsCount. Same prefetch-reuse strategy:
        counts in python off the prefetched list when available, else a
        single filtered COUNT.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get(
            "ambassadors_events"
        )
        if cached is not None:
            return sum(1 for ae in cached if ae.is_approved)
        return await sync_to_async(
            self.ambassadors_events.filter(is_approved=True).count
        )()

    @strawberry.field
    async def ambassadors(self, info: strawberry.Info) -> List[EventAmbassador]:
        """Full BA roster for this event — powers the /event/view panel.

        Ignite staff get every booking with full name and email. Anyone else
        gets approved bookings, and those with an approved recap, as "First L." with no email; an
        ambassador still gets their own booking in full.

        Each entry is one AmbassadorEvent flattened to name/email plus
        `is_approved` so the UI can split confirmed BAs from still-invited
        ones. Reuses the `ambassadors_events` prefetch when present (the
        list resolver primes it); otherwise issues one select_related
        query. All ORM access — including walking ambassador__user — is
        done inside a single sync_to_async block so a non-prefetched
        relation can't trip SynchronousOnlyOperation.
        """
        cached = getattr(self, "_prefetched_objects_cache", {}).get(
            "ambassadors_events"
        )
        viewer = await resolve_ba_viewer(info)

        def _build() -> List[EventAmbassador]:
            if cached is not None:
                rows = list(cached)
            else:
                rows = list(
                    self.ambassadors_events.select_related(
                        "ambassador__user"
                    ).all()
                )
            shown = set()
            if not viewer.sees_all:
                shown = set(_shown_bookings(self).values_list("pk", flat=True))
            roster: List[EventAmbassador] = []
            for ae in rows:
                in_full = viewer.sees_all or viewer.is_own(ae.ambassador_id)
                if not in_full and ae.pk not in shown:
                    continue
                user = getattr(ae.ambassador, "user", None)
                if in_full:
                    full_name = (user.get_full_name() if user else "") or ""
                    email = (user.email if user else "") or ""
                else:
                    full_name = short_ba_user_name(user) or "Ambassador"
                    email = ""
                roster.append(
                    EventAmbassador(
                        uuid=str(ae.uuid),
                        name=full_name or email,
                        email=email,
                        is_approved=ae.is_approved,
                        confirmation_requested_at=(
                            ae.confirmation_requested_at.isoformat()
                            if ae.confirmation_requested_at
                            else None
                        ),
                        confirmed_at=(
                            ae.confirmed_at.isoformat()
                            if ae.confirmed_at
                            else None
                        ),
                    )
                )
            return roster

        return await sync_to_async(_build)()

    @strawberry.field
    async def recaps_filed_count(self) -> int:
        """Recaps already *filed* for this event — legacy AND custom
        families combined. Empty clock-out stubs do not count.
        Prefetch-aware like the sibling resolvers; the fallback is two
        filtered COUNTs (the picker pages 25 rows)."""
        from recaps.filed import (
            count_filed_from_cache,
            custom_filed_q,
            legacy_filed_q,
        )

        cached_legacy = getattr(self, "_prefetched_objects_cache", {}).get(
            "recaps"
        )
        cached_custom = getattr(self, "_prefetched_objects_cache", {}).get(
            "custom_recap"
        )
        if cached_legacy is not None and cached_custom is not None:
            return count_filed_from_cache(
                cached_legacy, is_custom=False
            ) + count_filed_from_cache(cached_custom, is_custom=True)

        def _count() -> int:
            legacy = (
                count_filed_from_cache(cached_legacy, is_custom=False)
                if cached_legacy is not None
                else self.recaps.filter(legacy_filed_q()).count()
            )
            custom = (
                count_filed_from_cache(cached_custom, is_custom=True)
                if cached_custom is not None
                else self.custom_recap.filter(custom_filed_q()).count()
            )
            return legacy + custom

        return await sync_to_async(_count)()

    @strawberry.field
    async def custom_recaps(
        self,
        info: strawberry.Info,
    ) -> List[Annotated["CustomRecap", strawberry.lazy("recaps.types")]]:
        """Custom-template recaps (per-tenant schemas) tied to this event.

        Same shape as `recaps` but for tenants on the custom recap
        builder (Borjomi, Carbliss, etc.). The Master Tracker chip
        considers an event "recap filed" if EITHER list is non-empty,
        so this needs to be queryable alongside `recaps`.

        Client-only users (tenant-side, no Ignite escalation) see only
        approved recaps — same gate as `recaps`. Without this, an
        unapproved custom recap leaks to the client through the event
        even though the customRecaps query resolver filters them out
        (e.g. a Connecteam-imported draft visible on a Request page).
        Archived recaps are excluded the same way, and so are those of a
        deleted request (never client-visible).
        """
        # Local import to avoid circular import at module load time
        # (events.types ⇄ recaps.queries pull in each other).
        from recaps.queries import _is_client_only_user

        is_client_only = await _is_client_only_user(info)
        if is_client_only and await _request_was_deleted(self):
            return []
        viewer = await resolve_ba_viewer(info)

        def _client_visible(r) -> bool:
            if viewer.ambassador_login and not viewer.is_own(r.ambassador_id):
                return False
            return bool(getattr(r, "approved", False)) and getattr(
                r, "archived_at", None
            ) is None

        cached = getattr(self, "_prefetched_objects_cache", {}).get(
            "custom_recap"
        )
        if cached is not None:
            recaps = list(cached)
            if is_client_only:
                recaps = [r for r in recaps if _client_visible(r)]
            return recaps

        qs = self.custom_recap.order_by("-created_at")
        if is_client_only:
            qs = qs.filter(approved=True, archived_at__isnull=True)
        if viewer.ambassador_login:
            qs = qs.filter(ambassador_id__in=viewer.ambassador_ids)
        return await sync_to_async(list)(qs)


@strawberry.type
class EventListResponse:
    total_pages: int
    events: List[Event]


@strawberry.type
class EventDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    event: Event | None = None


@strawberry.type
class EventWithRequestDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    event: Event | None = None
    request: Request | None = None


@strawberry.type
class ApproveRequestResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: Request | None = None
    event: Event | None = None


@strawberry.type
class DeclineRequestResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: Request | None = None


@strawberry.type
class RescheduleEventResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    event: Event | None = None
    request_moved: bool = False


@strawberry.type
class RescheduleRequestResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request: Request | None = None


@strawberry.type
class BulkRescheduleEventsResponse:
    success: bool
    message: str
    moved_count: int = 0
    skipped_count: int = 0
    moved_event_ids: list[strawberry.ID] = strawberry.field(default_factory=list)
    skipped_reasons: list[str] = strawberry.field(default_factory=list)
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class CancelDemoResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_code: str | None = None


@strawberry.type
class DeleteRequestResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    deleted_request_uuid: str | None = None


@strawberry.type
class NotifyNoteMentionResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    sent_count: int = 0
    failed_emails: List[str] | None = None


@strawberry.type
class SidebarRequestCounts:
    """Integer badges the admin sidebar used to tally from 2,000 Request rows.

    ``done_30d`` = filed (submitted) recaps in the last 30 days.
    """

    tracker: int
    approvals: int
    approvals_sla_breach: int
    upcoming: int
    done_30d: int
    recaps_due: int


@strawberry.type
class RecapListKinds:
    """Cheap existence flags so the recaps list can skip empty legacy/custom tabs."""

    has_legacy: bool
    has_custom: bool


@strawberry.type
class TrackerStatusBucket:
    """One status chip count for the Master Tracker."""

    slug: str
    count: int


@strawberry.type
class TrackerStatusCounts:
    """Status chip + market dropdown totals without downloading tracker rows."""

    total: int
    buckets: List[TrackerStatusBucket]
    market_codes: List[str]


@strawberry.type
class SidebarAlertCandidate:
    """Recent request activity the sidebar unread-alerts chip keys locally."""

    id: strawberry.ID
    created_at: str
    updated_at: str
    status_slug: str


@strawberry.type
class AccountMapPin:
    """One plottable request for Account Map. No Master Tracker rollups."""

    id: strawberry.ID
    name: str
    address: str
    lat: float
    lng: float
    status_slug: str
    date: str | None
    retailer_name: str
    location_name: str
    state_code: str
    coverage_class: str = "never_visited"
    visit_count: int = 0
    planned: bool = False
    # Rows sharing a store_key are one physical store: draw one pin.
    store_key: str = ""
    # "request" | "event" | "geocoded" — where lat/lng came from.
    location_source: str = "request"
    # The store's newest filed visit (ISO datetime), None when never visited.
    last_visit_date: str | None = None
    # Coarse activation channel ("retail" | "onprem" | "event") for Account Map filters.
    channel: str | None = None


@strawberry.type
class AccountMapCoverage:
    """Roster coverage counts: sampled (1 filed visit), repeat (>1), never (0)."""

    roster_total: int
    sampled: int
    repeat: int
    never_visited: int
    planned: int
