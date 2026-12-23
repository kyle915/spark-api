"""Activation Plans — multi-channel campaign planning, co-approval & results hub.

Supports four activation channels (single or multi-channel plans):
- ``retail``            — Retail Sampling (in-store demos)
- ``event_activation``  — Event Activations (festivals, sponsorships, run clubs)
- ``field_sampling``    — Field Sampling (street teams, guerilla drops)
- ``product_seeding``   — Product Seeding / Case Drops (account/office/buyer drops)

Execution still flows Request → approve → staff → Today → Recap; Plans group
those requests with targets, budget, focus retailers/SKUs, batch approval,
Wave Builder auto-attach, and live plan-scoped outcome attribution.
"""

from __future__ import annotations

import datetime
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any, List

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Case, Count, Exists, IntegerField, OuterRef, Q, Sum, When
from django.utils import timezone as dj_tz
from graphql import GraphQLError
from strawberry import relay

from events import models
from events.distributor_scope import (
    caller_distributor_ids,
    event_distributor_q,
    user_distributor_ids,
)
from events.inputs import BaseTenantInput
from events.market import tidy_city
from events.retailer_aliases import accepted_alias_map
from events.staffing_board import _accessible_tenants
from recaps.ai_report_briefs import ReportAiBrief
from recaps.catalog_hygiene import clean_store_display_name
from recaps.report_cache import bump_tenant_report_cache, cached_tenant_report
from recaps.shared_names import SharedNames
from utils.db import run_offthread
from utils.graphql.ba_privacy import (
    STAFF_TEAM_NAME,
    PersonPrivate,
    short_ba_user_name,
)
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import (
    SparkGraphQLMixin,
    resolve_id_to_int,
)
from utils.graphql.permissions import IsClientOrSparkAdmin, StrictIsAuthenticated
from utils.graphql.territory import (
    event_chains_q,
    event_states_q,
    request_chains_q,
    request_states_q,
)
from utils.utils import build_mutation_response

logger = logging.getLogger(__name__)

PLAN_CHANNEL_ORDER: tuple[str, ...] = (
    "retail",
    "event_activation",
    "field_sampling",
    "product_seeding",
)

PLAN_CHANNELS: dict[str, str] = {
    "retail": "Retail Sampling",
    "event_activation": "Event Activations",
    "field_sampling": "Field Sampling",
    "product_seeding": "Product Seeding / Case Drops",
}

PLAN_CHANNEL_REQUEST_TYPE_NAMES: dict[str, str] = {
    "retail": "Retail Sampling",
    "event_activation": "Event Activation",
    "field_sampling": "Field Sampling",
    "product_seeding": "Product Seeding / Case Drop",
}

PLAN_STAGES: frozenset[str] = frozenset(
    {"draft", "proposed", "active", "completed"}
)

_LEADING_INT_RE = re.compile(r"(\d+)")
_MONEY_RE = re.compile(r"(-?\d+(?:\.\d+)?)")
_TRACKING_LINE_RE = re.compile(r"(?im)^\s*\[tracking:[^\]]*\]\s*$\n?")

_FULFILLMENT_STATUS_MAP: dict[str, str] = {
    "pending": "pending",
    "approved": "approved",
    "shipped": "scheduled",
    "scheduled": "scheduled",
    "delivered": "done",
    "done": "done",
}


def _is_drop_only_stop(channel: str, ba_count: int | None) -> bool:
    """Return True for unstaffed Product Seeding / Case Drop stops (no BA shift)."""
    return channel == "product_seeding" and (ba_count is None or ba_count <= 0)


def _is_drop_only_request(req) -> bool:
    rt_name = getattr(getattr(req, "request_type", None), "name", None)
    ch = classify_request_channel(
        rt_name, getattr(req, "cases_to_be_shipped", None)
    )
    return _is_drop_only_stop(ch, getattr(req, "ba_count", None))


def _merge_tracking_note(
    existing_notes: str | None, tracking_note: str | None
) -> str | None:
    """Upsert or remove a `[Tracking: ...]` line inside Request.notes."""
    if tracking_note is None:
        return existing_notes
    base = _TRACKING_LINE_RE.sub("", existing_notes or "").strip()
    clean_tracking = tracking_note.strip()
    if not clean_tracking:
        return base or None
    tag = f"[Tracking: {clean_tracking[:160]}]"
    return f"{base}\n{tag}" if base else tag


def _valid_lat_lng(lat: float | None, lng: float | None) -> list[float]:
    if lat is None or lng is None:
        return []
    try:
        la = float(lat)
        ln = float(lng)
    except (TypeError, ValueError):
        return []
    if not (-90.0 <= la <= 90.0 and -180.0 <= ln <= 180.0):
        return []
    if la == 0.0 and ln == 0.0:
        return []
    return [la, ln]


def _resolve_stop_coordinates(
    tenant_id: int,
    address: str,
    venue_name: str,
    lat: float | None = None,
    lng: float | None = None,
) -> list[float]:
    """Use caller-supplied lat/lng or auto-lookup known coordinates for the account."""
    direct = _valid_lat_lng(lat, lng)
    if direct:
        return direct

    addr = (address or "").strip()
    venue = (venue_name or "").strip()
    if not addr and not venue:
        return []

    lookup_q = Q()
    if addr:
        lookup_q |= Q(address__iexact=addr) | Q(retailer_address__iexact=addr)
    if venue:
        lookup_q |= Q(retailer_name__iexact=venue)

    prior_reqs = (
        models.Request.objects.filter(
            tenant_id=tenant_id, deleted_at__isnull=True
        )
        .filter(lookup_q)
        .exclude(coordinates=[])
        .order_by("-id")
        .values_list("coordinates", flat=True)[:5]
    )
    for coords in prior_reqs:
        if isinstance(coords, (list, tuple)) and len(coords) >= 2:
            valid = _valid_lat_lng(coords[0], coords[1])
            if valid:
                return valid

    rmp_q = Q()
    if addr:
        rmp_q |= Q(request__address__iexact=addr)
    if venue:
        rmp_q |= Q(request__retailer_name__iexact=venue)
    rmp = (
        models.RequestMapPoint.objects.filter(
            request__tenant_id=tenant_id,
            status=models.RequestMapPoint.STATUS_OK,
            lat__isnull=False,
            lng__isnull=False,
        )
        .filter(rmp_q)
        .order_by("-id")
        .first()
    )
    if rmp is not None:
        valid = _valid_lat_lng(rmp.lat, rmp.lng)
        if valid:
            return valid

    emp_q = Q()
    if addr:
        emp_q |= Q(event__address__iexact=addr)
    if venue:
        emp_q |= Q(event__name__iexact=venue)
    emp = (
        models.EventMapPoint.objects.filter(
            event__tenant_id=tenant_id,
            status=models.EventMapPoint.STATUS_OK,
            lat__isnull=False,
            lng__isnull=False,
        )
        .filter(emp_q)
        .order_by("-id")
        .first()
    )
    if emp is not None:
        valid = _valid_lat_lng(emp.lat, emp.lng)
        if valid:
            return valid

    return []


def _parse_date(value: str | None) -> datetime.date | None:
    if not value:
        return None
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise GraphQLError(f"Invalid date {value!r}; use YYYY-MM-DD.") from exc


def _parse_hhmm(value: str | None, default: datetime.time) -> datetime.time:
    raw = (value or "").strip()
    if not raw:
        return default
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if not m:
        raise GraphQLError(f"Invalid time {value!r}; use HH:MM (24-hour).")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise GraphQLError(f"Invalid time {value!r}; use HH:MM (24-hour).")
    return datetime.time(hour, minute)


def _clean_markets(markets: list[str] | None) -> list[str]:
    if not markets:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in markets:
        label = (m or "").strip()[:64]
        if not label:
            continue
        key = label.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


def _clean_tags(values: list[str] | None, *, max_len: int = 120) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        label = (v or "").strip()[:max_len]
        if not label:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


def _clean_channels(values: list[str] | None) -> list[str]:
    if not values:
        return []
    picked: set[str] = set()
    for raw in values:
        norm = (raw or "").strip().lower().replace("-", "_").replace(" ", "_")
        if norm in ("case_drop", "case_drops", "seeding", "product_seeding_case_drops"):
            norm = "product_seeding"
        elif norm in ("event", "events", "event_activations"):
            norm = "event_activation"
        elif norm in ("field", "guerilla", "street_team"):
            norm = "field_sampling"
        elif norm in ("retail_sampling", "store_demo", "demos"):
            norm = "retail"
        if norm in PLAN_CHANNELS:
            picked.add(norm)
    return [c for c in PLAN_CHANNEL_ORDER if c in picked]


def _clean_stage(value: str | None, *, default: str = "active") -> str:
    raw = (value or "").strip().lower()
    if not raw:
        return default
    if raw not in PLAN_STAGES:
        raise GraphQLError(
            f"Invalid stage {value!r}; use draft, proposed, active, or completed."
        )
    return raw


def _parse_budget(value: float | None) -> Decimal | None:
    if value is None:
        return None
    try:
        dec = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise GraphQLError("Invalid budgetDollars amount.") from exc
    if dec < 0:
        raise GraphQLError("budgetDollars must be non-negative.")
    return dec


def _parse_int_cases(raw: Any) -> int:
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    m = _LEADING_INT_RE.search(str(raw))
    return int(m.group(1)) if m else 0


def _parse_money_float(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float, Decimal)):
        val = float(raw)
        return val if val > 0 else 0.0
    cleaned = str(raw).replace(",", "").replace("$", "").strip()
    m = _MONEY_RE.search(cleaned)
    if not m:
        return 0.0
    try:
        val = float(m.group(1))
        return val if val > 0 else 0.0
    except ValueError:
        return 0.0


def classify_request_channel(
    request_type_name: str | None, cases_to_be_shipped: str | None = None
) -> str:
    """Map a Request's request_type.name onto one of the four plan channels."""
    low = (request_type_name or "").strip().lower()
    if any(tok in low for tok in ("seed", "case drop", "case_drop", "drop")):
        return "product_seeding"
    if any(tok in low for tok in ("field", "guerilla", "street")):
        return "field_sampling"
    if any(
        tok in low
        for tok in ("event", "festival", "sponsor", "on-premise", "on premise")
    ):
        return "event_activation"
    if any(tok in low for tok in ("retail", "demo", "store")):
        return "retail"
    if _parse_int_cases(cases_to_be_shipped) > 0:
        return "product_seeding"
    return "retail"


@strawberry.type
class ActivationPlanPipeline:
    """PINATA-style Planned → Approved → Staffed → Executed → Verified."""

    planned: int
    approved: int
    staffed: int
    executed: int
    verified: int
    # Stops that wrapped with no recap filed, by the /recaps/missing rule.
    recaps_due: int = 0


@strawberry.type
class ActivationPlanChannelCount:
    channel: str
    label: str
    count: int


@strawberry.type
class ActivationPlanOutcomeSummary:
    consumers_sampled: int
    samples_distributed: int
    units_sold: int
    cases_committed: int
    conversion_pct: float | None
    actual_spend: float
    pending_approval_count: int
    channel_counts: List[ActivationPlanChannelCount]
    # What conversion_pct was made from. A rate over several plans is the sum of
    # the units over the sum of the bases.
    conversion_units: int = 0
    conversion_base: int = 0


def _empty_outcomes() -> ActivationPlanOutcomeSummary:
    return ActivationPlanOutcomeSummary(
        consumers_sampled=0,
        samples_distributed=0,
        units_sold=0,
        cases_committed=0,
        conversion_pct=None,
        actual_spend=0.0,
        pending_approval_count=0,
        channel_counts=[],
    )


def _empty_pipeline() -> ActivationPlanPipeline:
    return ActivationPlanPipeline(
        planned=0, approved=0, staffed=0, executed=0, verified=0
    )


@strawberry.type
class ActivationPlanType:
    id: strawberry.ID
    uuid: str
    name: str
    concept_brief: str
    start_date: str | None
    end_date: str | None
    markets: List[str]
    activation_types: List[str] = strawberry.field(default_factory=list)
    stage: str = "active"
    request_count: int = 0
    pipeline: ActivationPlanPipeline = strawberry.field(
        default_factory=_empty_pipeline
    )
    outcomes: ActivationPlanOutcomeSummary = strawberry.field(
        default_factory=_empty_outcomes
    )
    target_count: int | None = None
    target_samples: int | None = None
    target_units_sold: int | None = None
    target_cases: int | None = None
    budget_dollars: float | None = None
    focus_retailers: List[str] = strawberry.field(default_factory=list)
    focus_skus: List[str] = strawberry.field(default_factory=list)
    owner_id: strawberry.ID | None = None
    # The user the two lines under it are copied from.
    owner: strawberry.Private[Any] = None
    owner_name: str | None = strawberry.field(
        default=None,
        extensions=[
            PersonPrivate(
                lambda plan: short_ba_user_name(plan.owner) or STAFF_TEAM_NAME,
                person="owner",
            )
        ],
    )
    owner_email: str | None = strawberry.field(
        default=None, extensions=[PersonPrivate(person="owner")]
    )


@strawberry.type
class ActivationPlanResultsKpis:
    planned_count: int
    approved_count: int
    staffed_count: int
    executed_count: int
    verified_count: int
    consumers_sampled: int
    samples_distributed: int
    units_sold: int
    cans_sold: int
    packs_sold: int
    cases_committed: int
    conversion_pct: float | None
    first_time_consumers: int
    actual_spend: float
    cost_per_sample: float | None
    cost_per_unit: float | None


@strawberry.type
class ActivationPlanChannelBreakdown:
    channel: str
    label: str
    planned: int
    verified: int
    samples: int
    units_sold: int
    cases_committed: int


@strawberry.type
class ActivationPlanWeekRow:
    week_start: str
    planned: int
    completed: int
    samples: int
    units_sold: int


@strawberry.type
class ActivationPlanVenueRow:
    venue: str
    city: str | None
    state: str | None
    channel: str
    visits: int
    consumers_sampled: int
    units_sold: int
    conversion_pct: float | None
    cases_committed: int


@strawberry.type
class ActivationPlanMarketRow:
    market: str
    planned: int
    verified: int
    samples: int
    units_sold: int
    conversion_pct: float | None = None


@strawberry.type
class ActivationPlanSkuRow:
    name: str
    samples: int
    visits: int


@strawberry.type
class ActivationPlanPhotoRow:
    url: str
    caption: str | None
    venue: str | None
    date: str | None
    recap_uuid: str | None


@strawberry.type
class ActivationPlanQuoteRow:
    text: str
    source: str | None


@strawberry.type
class ActivationPlanResultsType:
    plan_id: strawberry.ID
    plan_uuid: str
    kpis: ActivationPlanResultsKpis
    by_channel: List[ActivationPlanChannelBreakdown]
    weekly: List[ActivationPlanWeekRow]
    top_venues: List[ActivationPlanVenueRow]
    by_market: List[ActivationPlanMarketRow]
    skus: List[ActivationPlanSkuRow]
    photos: List[ActivationPlanPhotoRow]
    quotes: List[ActivationPlanQuoteRow]


@strawberry.type
class ProgramPacingType:
    """Tenant-scoped activation pacing against a plan/contract target."""

    completed: int
    scheduled: int
    target: int | None
    remaining: int | None
    pace_pct: float | None
    plan_name: str | None = None
    start_date: str | None = None
    end_date: str | None = None


@strawberry.type
class ActivationPlanDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class AttachRequestsToPlanResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    updated_count: int = 0
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class AddPlanActivationResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_uuid: str | None = None
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class ApprovePlanPendingRequestsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    approved_count: int = 0
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class BulkAddPlanActivationsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    created_count: int = 0
    failed_count: int = 0
    request_uuids: List[str] = strawberry.field(default_factory=list)
    errors: List[str] = strawberry.field(default_factory=list)
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class UpdatePlanStopResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    request_uuid: str | None = None
    status_slug: str | None = None
    activation_plan: ActivationPlanType | None = None


@strawberry.input
class CreateActivationPlanInput(BaseTenantInput):
    name: str
    concept_brief: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    markets: list[str] | None = None
    activation_types: list[str] | None = None
    stage: str | None = None
    target_count: int | None = None
    target_samples: int | None = None
    target_units_sold: int | None = None
    target_cases: int | None = None
    budget_dollars: float | None = None
    focus_retailers: list[str] | None = None
    focus_skus: list[str] | None = None
    owner_id: strawberry.ID | None = None


@strawberry.input
class UpdateActivationPlanInput(SparkGraphQLInput):
    id: strawberry.ID
    name: str | None = None
    concept_brief: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    markets: list[str] | None = None
    activation_types: list[str] | None = None
    stage: str | None = None
    target_count: int | None = None
    clear_target_count: bool | None = None
    target_samples: int | None = None
    clear_target_samples: bool | None = None
    target_units_sold: int | None = None
    clear_target_units_sold: bool | None = None
    target_cases: int | None = None
    clear_target_cases: bool | None = None
    budget_dollars: float | None = None
    clear_budget_dollars: bool | None = None
    focus_retailers: list[str] | None = None
    focus_skus: list[str] | None = None
    owner_id: strawberry.ID | None = None
    clear_owner: bool | None = None


@strawberry.input
class DeleteActivationPlanInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class AttachRequestsToPlanInput(SparkGraphQLInput):
    activation_plan_id: strawberry.ID
    request_ids: list[strawberry.ID]


@strawberry.input
class DetachRequestsFromPlanInput(SparkGraphQLInput):
    request_ids: list[strawberry.ID]


@strawberry.input
class AddPlanActivationInput(SparkGraphQLInput):
    activation_plan_id: strawberry.ID
    channel: str
    venue_name: str
    address: str
    city: str | None = None
    state_code: str | None = None
    date: str
    start_time: str | None = "12:00"
    end_time: str | None = "16:00"
    cases_to_drop: int | None = None
    ba_count: int | None = None
    load_in_time: str | None = None
    event_assets_needed: str | None = None
    additional_team_details: str | None = None
    onsite_poc: str | None = None
    product_ids: list[strawberry.ID] | None = None
    notes: str | None = None
    tracking_note: str | None = None
    lat: float | None = None
    lng: float | None = None


@strawberry.input
class PlanStopDraftInput(SparkGraphQLInput):
    channel: str
    venue_name: str
    address: str
    city: str | None = None
    state_code: str | None = None
    date: str
    start_time: str | None = "12:00"
    end_time: str | None = "16:00"
    cases_to_drop: int | None = None
    ba_count: int | None = None
    load_in_time: str | None = None
    event_assets_needed: str | None = None
    additional_team_details: str | None = None
    onsite_poc: str | None = None
    product_ids: list[strawberry.ID] | None = None
    notes: str | None = None
    tracking_note: str | None = None
    lat: float | None = None
    lng: float | None = None


@strawberry.input
class BulkAddPlanActivationsInput(SparkGraphQLInput):
    activation_plan_id: strawberry.ID
    stops: list[PlanStopDraftInput]


@strawberry.input
class UpdatePlanStopInput(SparkGraphQLInput):
    request_id: strawberry.ID
    fulfillment_status: str | None = None
    date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    cases_to_drop: int | None = None
    ba_count: int | None = None
    load_in_time: str | None = None
    event_assets_needed: str | None = None
    additional_team_details: str | None = None
    onsite_poc: str | None = None
    tracking_note: str | None = None


@strawberry.input
class ApprovePlanPendingRequestsInput(SparkGraphQLInput):
    activation_plan_id: strawberry.ID


def _empty_pipeline() -> ActivationPlanPipeline:
    return ActivationPlanPipeline(
        planned=0,
        approved=0,
        staffed=0,
        executed=0,
        verified=0,
    )


def _pipelines_by_plan_ids(
    plan_ids: list[int],
    *,
    client_view: bool = False,
) -> dict[int, ActivationPlanPipeline]:
    """Aggregate pipeline counts for live (non-deleted) requests across plans in ONE SQL query.

    Unstaffed Product Seeding / Case Drop stops (drop-only) do not require BA
    staffing or field recaps: once approved they count as ready/staffed, and
    once marked delivered (status__slug='done') they count as executed &
    verified.

    With ``client_view``, a recap on an event kept off the dashboard does not
    make a stop verified: its results do not count toward the plan either.
    """
    if not plan_ids:
        return {}
    from recaps import models as rm
    from recaps.filed import (
        MISSING_RECAPS_MAX_LOOKBACK_DAYS,
        custom_filed_q,
        legacy_filed_q,
        missing_recap_events_queryset,
    )

    drop_only_q = (
        Q(request_type__name__icontains="seed")
        | Q(request_type__name__icontains="case drop")
        | Q(request_type__name__icontains="case_drop")
        | Q(request_type__name__icontains="drop")
    ) & (Q(ba_count__isnull=True) | Q(ba_count__lte=0))

    filed_legacy = rm.Recap.objects.filter(
        legacy_filed_q(),
        event__request_id=OuterRef("pk"),
        archived_at__isnull=True,
    )
    filed_custom = rm.CustomRecap.objects.filter(
        custom_filed_q(),
        event__request_id=OuterRef("pk"),
        archived_at__isnull=True,
    )
    verified_legacy = rm.Recap.objects.filter(
        legacy_filed_q(),
        event__request_id=OuterRef("pk"),
        approved=True,
        archived_at__isnull=True,
    )
    verified_custom = rm.CustomRecap.objects.filter(
        custom_filed_q(),
        event__request_id=OuterRef("pk"),
        approved=True,
        archived_at__isnull=True,
    )
    if client_view:
        from recaps.feedback_themes import _client_visible

        verified_legacy, verified_custom = (
            _client_visible(rows, "event__", "", None, include_non_aggregate=True)
            for rows in (verified_legacy, verified_custom)
        )

    rows = (
        models.Request.objects.filter(
            activation_plan_id__in=plan_ids, deleted_at__isnull=True
        )
        .annotate(
            _has_filed=Exists(filed_legacy) | Exists(filed_custom),
            _has_verified=Exists(verified_legacy) | Exists(verified_custom),
        )
        .values("activation_plan_id")
        .annotate(
            planned=Count("id"),
            approved=Sum(
                Case(
                    When(
                        status__slug__in=["approved", "scheduled", "done"],
                        then=1,
                    ),
                    default=0,
                    output_field=IntegerField(),
                )
            ),
            staffed=Sum(
                Case(
                    When(
                        Q(status__slug__in=["scheduled", "done"])
                        | (drop_only_q & Q(status__slug="approved")),
                        then=1,
                    ),
                    default=0,
                    output_field=IntegerField(),
                )
            ),
            executed=Sum(
                Case(
                    When(
                        Q(_has_filed=True)
                        | (drop_only_q & Q(status__slug="done")),
                        then=1,
                    ),
                    default=0,
                    output_field=IntegerField(),
                )
            ),
            verified=Sum(
                Case(
                    When(
                        Q(_has_verified=True)
                        | (drop_only_q & Q(status__slug="done")),
                        then=1,
                    ),
                    default=0,
                    output_field=IntegerField(),
                )
            ),
        )
    )

    due = dict(
        missing_recap_events_queryset(lookback_days=MISSING_RECAPS_MAX_LOOKBACK_DAYS)
        .filter(request__in=models.Request.objects.filter(
            activation_plan_id__in=plan_ids, deleted_at__isnull=True
        ).exclude(drop_only_q))
        .order_by()
        .values("request__activation_plan_id")
        .annotate(n=Count("request_id", distinct=True))
        .values_list("request__activation_plan_id", "n")
    )

    out: dict[int, ActivationPlanPipeline] = {
        int(pid): _empty_pipeline() for pid in plan_ids
    }
    for row in rows:
        pid = row.get("activation_plan_id")
        if pid is None:
            continue
        out[int(pid)] = ActivationPlanPipeline(
            planned=int(row["planned"] or 0),
            approved=int(row["approved"] or 0),
            staffed=int(row["staffed"] or 0),
            executed=int(row["executed"] or 0),
            verified=int(row["verified"] or 0),
            recaps_due=int(due.get(pid, 0)),
        )
    return out


def _pipeline_for_plan(
    plan_id: int, *, client_view: bool = False
) -> ActivationPlanPipeline:
    """Aggregate pipeline counts for live (non-deleted) requests on one plan."""
    return _pipelines_by_plan_ids([plan_id], client_view=client_view).get(
        plan_id, _empty_pipeline()
    )


def _request_recaps_for_reporting(
    req, *, approved_only: bool, client_view: bool = False
) -> tuple[list, list]:
    """Return (legacy_recaps, custom_recaps) for one prefetched Request.

    ``client_view`` leaves out events kept off the dashboard, as the brand's
    program report does."""
    from recaps.report_service import _all, _client_visible

    legacy: list = []
    custom: list = []
    for ev in _all(req, "event_set"):
        if client_view and ev.exclude_from_dashboard:
            continue
        for r in _all(ev, "recaps"):
            if getattr(r, "archived_at", None) is not None:
                continue
            if approved_only and not _client_visible(r):
                continue
            legacy.append(r)
        for cr in _all(ev, "custom_recap"):
            if getattr(cr, "archived_at", None) is not None:
                continue
            if approved_only and not _client_visible(cr):
                continue
            custom.append(cr)
    return legacy, custom


def _add_to_rate(rate: list[int], one, pairs=()) -> None:
    """Add one recap's KPIs to a ``[people, units]`` rate. Units count only where
    that recap has people to divide them by, the main dashboard's rule
    (``tenant_overview.custom_conversion_rows``). ``pairs`` are a custom recap's
    answers: they decide a dry demo or a typed 0, and samples given out come
    before people sampled."""
    from recaps.tenant_overview import (
        _conversion_sample_base_from_fields,
        form_conversion_base,
    )

    pairs = list(pairs)
    people = form_conversion_base(pairs)
    if people is None:
        people = int(
            _conversion_sample_base_from_fields(pairs)
            or one.consumers_reached
            or one.samples_distributed
            or one.total_engagements
            or 0
        )
    if people > 0:
        rate[0] += people
        rate[1] += int(one.products_sold or 0)


def _rate_pct(rate: list[int]) -> float | None:
    people, units = rate
    return round((units / people) * 100.0, 1) if people > 0 and units > 0 else None


def _outcomes_by_plan_ids(
    plan_ids: list[int],
    *,
    approved_only: bool,
    include_internal_labor: bool = False,
    client_view: bool = False,
) -> dict[int, ActivationPlanOutcomeSummary]:
    """Bulk-compute live outcomes + channel counts for a batch of plan IDs."""
    if not plan_ids:
        return {}
    from recaps.report_service import (
        CampaignReportKpis,
        _accumulate_custom,
        _accumulate_legacy,
        _confirmed_metrics_for,
        _custom_field_pairs,
    )

    # Lean KPI-only prefetch: skip recap_files, custom_recap_files,
    # consumer_feedback, and ambassador__user so 50+ plans never load
    # thousands of photo/comment blobs.
    requests = list(
        models.Request.objects.filter(
            activation_plan_id__in=plan_ids, deleted_at__isnull=True
        )
        .select_related("status", "request_type")
        .prefetch_related(
            "event_set",
            "event_set__recaps",
            "event_set__recaps__consumer_engagements",
            "event_set__recaps__product_samples",
            "event_set__custom_recap",
            "event_set__custom_recap__custom_recap_product_sample",
            "event_set__custom_recap__custom_field_value__custom_field",
            "event_set__custom_recap__custom_recap_template",
        )
    )

    confirmed_by_tenant: dict[int | None, dict] = {}
    buckets: dict[int, dict[str, Any]] = {}
    for pid in plan_ids:
        buckets[pid] = {
            "kpis": CampaignReportKpis(),
            "rate": [0, 0],
            "cases": 0,
            "spend": 0.0,
            "pending": 0,
            "channels": {},
        }

    for req in requests:
        pid = getattr(req, "activation_plan_id", None)
        if pid not in buckets:
            continue
        b = buckets[pid]
        slug = (getattr(getattr(req, "status", None), "slug", None) or "").lower()
        if slug == "pending":
            b["pending"] += 1

        rt_name = getattr(getattr(req, "request_type", None), "name", None)
        ch = classify_request_channel(
            rt_name, getattr(req, "cases_to_be_shipped", None)
        )
        b["channels"][ch] = b["channels"].get(ch, 0) + 1
        b["cases"] += _parse_int_cases(getattr(req, "cases_to_be_shipped", None))
        b["spend"] += _parse_money_float(getattr(req, "account_spend_amount", None))

        legacy, custom = _request_recaps_for_reporting(
            req, approved_only=approved_only, client_view=client_view
        )
        tid = getattr(req, "tenant_id", None)
        if tid not in confirmed_by_tenant:
            confirmed_by_tenant[tid] = _confirmed_metrics_for(tid)
        confirmed = confirmed_by_tenant[tid]

        for r in legacy:
            _accumulate_legacy(r, b["kpis"])
            one = CampaignReportKpis()
            _accumulate_legacy(r, one)
            _add_to_rate(b["rate"], one)
            b["spend"] += _parse_money_float(
                getattr(r, "account_spend_amount", None)
            )
            if include_internal_labor:
                b["spend"] += _parse_money_float(
                    getattr(r, "total_earnings", None)
                )
        for cr in custom:
            if not getattr(cr, "exclude_from_aggregates", False):
                _accumulate_custom(cr, b["kpis"], confirmed)
                one = CampaignReportKpis()
                _accumulate_custom(cr, one, confirmed)
                _add_to_rate(b["rate"], one, _custom_field_pairs(cr, confirmed))

    out: dict[int, ActivationPlanOutcomeSummary] = {}
    for pid, b in buckets.items():
        k = b["kpis"]
        sampled = int(k.consumers_reached or k.samples_distributed or 0)
        sold = int(k.products_sold or 0)
        ch_counts = [
            ActivationPlanChannelCount(
                channel=ch,
                label=PLAN_CHANNELS[ch],
                count=b["channels"][ch],
            )
            for ch in PLAN_CHANNEL_ORDER
            if b["channels"].get(ch, 0) > 0
        ]
        out[pid] = ActivationPlanOutcomeSummary(
            consumers_sampled=sampled,
            samples_distributed=int(k.samples_distributed or 0),
            units_sold=sold,
            cases_committed=int(b["cases"]),
            conversion_pct=_rate_pct(b["rate"]),
            actual_spend=round(float(b["spend"]), 2),
            pending_approval_count=int(b["pending"]),
            channel_counts=ch_counts,
            conversion_units=b["rate"][1],
            conversion_base=b["rate"][0],
        )
    return out


def _serialize_plan(
    plan: models.ActivationPlan,
    *,
    approved_only: bool = False,
    include_internal_labor: bool = False,
    client_view: bool = False,
    outcomes_override: ActivationPlanOutcomeSummary | None = None,
    pipeline_override: ActivationPlanPipeline | None = None,
) -> ActivationPlanType:
    pipe = (
        pipeline_override
        if pipeline_override is not None
        else _pipeline_for_plan(plan.id, client_view=client_view)
    )
    outcomes = (
        outcomes_override
        if outcomes_override is not None
        else _outcomes_by_plan_ids(
            [plan.id],
            approved_only=approved_only,
            include_internal_labor=include_internal_labor,
            client_view=client_view,
        ).get(plan.id, _empty_outcomes())
    )
    owner = getattr(plan, "owner", None)
    owner_name = None
    owner_email = None
    owner_id = None
    if owner is not None:
        owner_id = strawberry.ID(str(owner.id))
        first = (getattr(owner, "first_name", None) or "").strip()
        last = (getattr(owner, "last_name", None) or "").strip()
        owner_name = f"{first} {last}".strip() or None
        owner_email = getattr(owner, "email", None) or None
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
        request_count=pipe.planned,
        pipeline=pipe,
        outcomes=outcomes,
        owner_id=owner_id,
        owner=owner,
        owner_name=owner_name,
        owner_email=owner_email,
    )


def _week_monday_iso(dt_val) -> str | None:
    if dt_val is None:
        return None
    d = dt_val.date() if hasattr(dt_val, "date") else dt_val
    if not isinstance(d, datetime.date):
        return None
    monday = d - datetime.timedelta(days=d.weekday())
    return monday.isoformat()


def _build_plan_results(
    plan: models.ActivationPlan,
    *,
    approved_only: bool,
    include_internal_labor: bool = False,
    client_view: bool = False,
) -> ActivationPlanResultsType:
    """Aggregate complete plan-scoped campaign outcomes, channels, photos & quotes (cached)."""
    cache_params = {
        "plan_id": int(plan.id),
        "updated_at": str(getattr(plan, "updated_at", "") or ""),
        "approved_only": bool(approved_only),
        "include_internal_labor": bool(include_internal_labor),
        "client_view": bool(client_view),
    }
    return cached_tenant_report(
        "activation_plan_results",
        int(plan.tenant_id),
        cache_params,
        lambda: _build_plan_results_uncached(
            plan,
            approved_only=approved_only,
            include_internal_labor=include_internal_labor,
            client_view=client_view,
        ),
        ttl=300,
        domain="all",
    )


def _build_plan_results_uncached(
    plan: models.ActivationPlan,
    *,
    approved_only: bool,
    include_internal_labor: bool = False,
    client_view: bool = False,
) -> ActivationPlanResultsType:
    """Uncached aggregation of plan-scoped campaign outcomes, channels, photos & quotes."""
    from recaps.report_service import (
        CampaignReportKpis,
        MAX_PHOTOS,
        _accumulate_custom,
        _accumulate_legacy,
        _all,
        _collect_highlights,
        _confirmed_metrics_for,
        _custom_field_pairs,
        _file_public_url,
        _is_image_url,
        report_request_queryset,
    )

    pipe = _pipeline_for_plan(plan.id, client_view=client_view)
    requests = list(
        report_request_queryset()
        .filter(activation_plan_id=plan.id, deleted_at__isnull=True)
        .select_related("status", "request_type", "retailer", "location", "state")
        .prefetch_related("request_product__product")
    )

    confirmed = _confirmed_metrics_for(plan.tenant_id)
    aliases = accepted_alias_map(plan.tenant.pk)
    total_kpis = CampaignReportKpis()
    total_cases = 0
    total_spend = 0.0

    channel_map: dict[str, dict[str, Any]] = {}
    week_map: dict[str, dict[str, int]] = {}
    venue_map: dict[str, dict[str, Any]] = {}
    market_map: dict[str, dict[str, Any]] = {}
    names = SharedNames.for_tenant(getattr(plan, "tenant_id"))
    sku_map: dict[str, dict[str, int]] = {}
    all_legacy: list = []
    all_custom: list = []
    photos: list[ActivationPlanPhotoRow] = []
    seen_photo_urls: set[str] = set()

    def _add_photo(url: str | None, caption: str | None, venue: str | None, date_str: str | None, recap_uuid: str | None):
        if len(photos) >= MAX_PHOTOS or not url or not _is_image_url(url):
            return
        if url in seen_photo_urls:
            return
        seen_photo_urls.add(url)
        photos.append(
            ActivationPlanPhotoRow(
                url=url,
                caption=caption,
                venue=venue,
                date=date_str,
                recap_uuid=recap_uuid,
            )
        )

    for req in requests:
        rt_name = getattr(getattr(req, "request_type", None), "name", None)
        ch = classify_request_channel(
            rt_name, getattr(req, "cases_to_be_shipped", None)
        )
        req_cases = _parse_int_cases(getattr(req, "cases_to_be_shipped", None))
        total_cases += req_cases
        req_spend = _parse_money_float(getattr(req, "account_spend_amount", None))
        total_spend += req_spend

        venue = (
            getattr(getattr(req, "retailer", None), "name", None)
            or getattr(req, "retailer_name", None)
            or getattr(req, "name", None)
            or getattr(req, "address", None)
            or "Activation stop"
        ).strip()
        venue = clean_store_display_name(venue, aliases) or venue
        city = tidy_city(getattr(getattr(req, "location", None), "name", None)) or None
        state = getattr(getattr(req, "state", None), "code", None)
        market = (state or city or "Other").strip()

        ev_list = _all(req, "event_set")
        first_ev_date = getattr(ev_list[0], "date", None) if ev_list else None
        effective_dt = first_ev_date or getattr(req, "date", None)
        date_iso = (
            effective_dt.date().isoformat()
            if hasattr(effective_dt, "date")
            else (effective_dt.isoformat() if isinstance(effective_dt, datetime.date) else None)
        )
        week_key = _week_monday_iso(effective_dt)

        legacy, custom = _request_recaps_for_reporting(
            req, approved_only=approved_only, client_view=client_view
        )
        all_legacy.extend(legacy)
        all_custom.extend(custom)

        req_kpis = CampaignReportKpis()
        req_rate = [0, 0]
        for r in legacy:
            one = CampaignReportKpis()
            _accumulate_legacy(r, one)
            _add_to_rate(req_rate, one)
            _accumulate_legacy(r, req_kpis)
            _accumulate_legacy(r, total_kpis)
            total_spend += _parse_money_float(getattr(r, "account_spend_amount", None))
            if include_internal_labor:
                total_spend += _parse_money_float(getattr(r, "total_earnings", None))
            r_uuid = str(getattr(r, "uuid", "") or "") or None
            for f in _all(r, "recap_files"):
                _add_photo(
                    _file_public_url(f, "file"),
                    getattr(f, "name", None) or venue,
                    venue,
                    date_iso,
                    r_uuid,
                )
            for ps in _all(r, "product_samples"):
                pname = (getattr(ps, "name", None) or "").strip()
                qty = int(getattr(ps, "quantity", 0) or 0)
                if pname:
                    entry = sku_map.setdefault(pname, {"samples": 0, "visits": 0})
                    entry["samples"] += max(0, qty)
                    entry["visits"] += 1

        for cr in custom:
            if not getattr(cr, "exclude_from_aggregates", False):
                one = CampaignReportKpis()
                _accumulate_custom(cr, one, confirmed)
                _add_to_rate(req_rate, one, _custom_field_pairs(cr, confirmed))
                _accumulate_custom(cr, req_kpis, confirmed)
                _accumulate_custom(cr, total_kpis, confirmed)
            cr_uuid = str(getattr(cr, "uuid", "") or "") or None
            for f in _all(cr, "custom_recap_files"):
                _add_photo(
                    _file_public_url(f, "url"),
                    getattr(f, "name", None) or venue,
                    venue,
                    date_iso,
                    cr_uuid,
                )
            for ps in _all(cr, "custom_recap_product_sample"):
                pname = (getattr(ps, "name", None) or "").strip()
                qty = int(getattr(ps, "quantity", 0) or 0)
                if pname:
                    entry = sku_map.setdefault(pname, {"samples": 0, "visits": 0})
                    entry["samples"] += max(0, qty)
                    entry["visits"] += 1

        # If no recap product_samples logged yet, still track planned SKUs by visit count.
        if not legacy and not custom:
            for rp in _all(req, "request_product"):
                prod = getattr(rp, "product", None)
                pname = (getattr(prod, "name", None) or "").strip()
                if pname:
                    pname = names.label(prod.id, pname)
                    entry = sku_map.setdefault(pname, {"samples": 0, "visits": 0})
                    entry["visits"] += 1

        # Include recipient-uploaded Case Drop QR proof photos in the plan gallery.
        if ch == "product_seeding":
            from events.case_drop_proof import extract_delivery_proof

            drop_proof = extract_delivery_proof(getattr(req, "notes", None), req.id)
            if drop_proof and drop_proof.get("photoUrl"):
                proof_caption = (
                    drop_proof.get("note")
                    or (
                        f"Delivered · {drop_proof['recipientName']}"
                        if drop_proof.get("recipientName")
                        else f"Delivery confirmed · {venue}"
                    )
                )
                _add_photo(
                    drop_proof["photoUrl"],
                    proof_caption,
                    venue,
                    date_iso,
                    None,
                )

        req_status_slug = (
            getattr(getattr(req, "status", None), "slug", None) or ""
        ).lower()
        drop_delivered = (
            _is_drop_only_stop(ch, getattr(req, "ba_count", None))
            and req_status_slug == "done"
        )
        has_verified = (
            drop_delivered
            or any(getattr(r, "approved", False) for r in legacy)
            or any(getattr(cr, "approved", False) for cr in custom)
        )
        req_sampled = int(req_kpis.consumers_reached or req_kpis.samples_distributed or 0)
        req_samples = int(req_kpis.samples_distributed or req_sampled)
        req_sold = int(req_kpis.products_sold or 0)

        ch_entry = channel_map.setdefault(
            ch,
            {
                "planned": 0,
                "verified": 0,
                "samples": 0,
                "units_sold": 0,
                "cases_committed": 0,
            },
        )
        ch_entry["planned"] += 1
        if has_verified:
            ch_entry["verified"] += 1
        ch_entry["samples"] += req_samples
        ch_entry["units_sold"] += req_sold
        ch_entry["cases_committed"] += req_cases

        if week_key:
            w = week_map.setdefault(
                week_key, {"planned": 0, "completed": 0, "samples": 0, "units_sold": 0}
            )
            w["planned"] += 1
            if has_verified:
                w["completed"] += 1
            w["samples"] += req_samples
            w["units_sold"] += req_sold

        mk = market_map.setdefault(
            market,
            {"planned": 0, "verified": 0, "samples": 0, "units_sold": 0, "rate": [0, 0]},
        )
        mk["planned"] += 1
        if has_verified:
            mk["verified"] += 1
        mk["samples"] += req_samples
        mk["units_sold"] += req_sold
        mk["rate"][0] += req_rate[0]
        mk["rate"][1] += req_rate[1]

        vkey = f"{venue.lower()}|{(state or '').upper()}|{ch}"
        ve = venue_map.setdefault(
            vkey,
            {
                "venue": venue,
                "city": city,
                "state": state,
                "channel": ch,
                "visits": 0,
                "consumers_sampled": 0,
                "units_sold": 0,
                "rate": [0, 0],
                "cases_committed": 0,
            },
        )
        ve["visits"] += 1
        ve["rate"][0] += req_rate[0]
        ve["rate"][1] += req_rate[1]
        ve["consumers_sampled"] += req_sampled
        ve["units_sold"] += req_sold
        ve["cases_committed"] += req_cases

    total_sampled = int(
        total_kpis.consumers_reached or total_kpis.samples_distributed or 0
    )
    total_samples = int(total_kpis.samples_distributed or total_sampled)
    total_sold = int(total_kpis.products_sold or 0)
    # Every stop is in one market, so the plan's rate is the market rows added up.
    total_rate = [sum(mk["rate"][side] for mk in market_map.values()) for side in (0, 1)]
    spend_basis = (
        total_spend
        if total_spend > 0
        else (float(plan.budget_dollars) if plan.budget_dollars else 0.0)
    )
    cost_per_sample = (
        round(spend_basis / total_samples, 2)
        if spend_basis > 0 and total_samples > 0
        else None
    )
    cost_per_unit = (
        round(spend_basis / total_sold, 2)
        if spend_basis > 0 and total_sold > 0
        else None
    )

    by_channel = [
        ActivationPlanChannelBreakdown(
            channel=ch,
            label=PLAN_CHANNELS[ch],
            planned=channel_map[ch]["planned"],
            verified=channel_map[ch]["verified"],
            samples=channel_map[ch]["samples"],
            units_sold=channel_map[ch]["units_sold"],
            cases_committed=channel_map[ch]["cases_committed"],
        )
        for ch in PLAN_CHANNEL_ORDER
        if ch in channel_map
    ]

    weekly = [
        ActivationPlanWeekRow(
            week_start=wk,
            planned=vals["planned"],
            completed=vals["completed"],
            samples=vals["samples"],
            units_sold=vals["units_sold"],
        )
        for wk, vals in sorted(week_map.items())
    ]

    venue_rows = sorted(
        venue_map.values(),
        key=lambda v: (
            -v["units_sold"],
            -v["consumers_sampled"],
            -v["cases_committed"],
            -v["visits"],
            v["venue"].lower(),
        ),
    )[:20]
    top_venues = [
        ActivationPlanVenueRow(
            venue=v["venue"],
            city=v["city"],
            state=v["state"],
            channel=v["channel"],
            visits=v["visits"],
            consumers_sampled=v["consumers_sampled"],
            units_sold=v["units_sold"],
            conversion_pct=_rate_pct(v["rate"]),
            cases_committed=v["cases_committed"],
        )
        for v in venue_rows
    ]

    by_market = [
        ActivationPlanMarketRow(
            market=m,
            planned=vals["planned"],
            verified=vals["verified"],
            samples=vals["samples"],
            units_sold=vals["units_sold"],
            conversion_pct=_rate_pct(vals["rate"]),
        )
        for m, vals in sorted(
            market_map.items(), key=lambda kv: (-kv[1]["planned"], kv[0])
        )
    ]

    skus = [
        ActivationPlanSkuRow(
            name=name,
            samples=vals["samples"],
            visits=vals["visits"],
        )
        for name, vals in sorted(
            sku_map.items(),
            key=lambda kv: (-kv[1]["samples"], -kv[1]["visits"], kv[0].lower()),
        )[:20]
    ]

    raw_quotes = _collect_highlights(all_legacy, all_custom)
    quotes = [
        ActivationPlanQuoteRow(text=q.text, source=q.source) for q in raw_quotes
    ]

    return ActivationPlanResultsType(
        plan_id=strawberry.ID(str(plan.id)),
        plan_uuid=str(plan.uuid),
        kpis=ActivationPlanResultsKpis(
            planned_count=pipe.planned,
            approved_count=pipe.approved,
            staffed_count=pipe.staffed,
            executed_count=pipe.executed,
            verified_count=pipe.verified,
            consumers_sampled=total_sampled,
            samples_distributed=total_samples,
            units_sold=total_sold,
            cans_sold=int(total_kpis.cans_sold or 0),
            packs_sold=int(total_kpis.packs_sold or 0),
            cases_committed=int(total_cases),
            conversion_pct=_rate_pct(total_rate),
            first_time_consumers=int(total_kpis.first_time_consumers or 0),
            actual_spend=round(float(total_spend), 2),
            cost_per_sample=cost_per_sample,
            cost_per_unit=cost_per_unit,
        ),
        by_channel=by_channel,
        weekly=weekly,
        top_venues=top_venues,
        by_market=by_market,
        skus=skus,
        photos=photos,
        quotes=quotes,
    )


def _member_tenant_ids(user_id) -> set[int]:
    from tenants.models import TenantedUser

    return set(
        TenantedUser.objects.filter(user_id=user_id, is_active=True).values_list(
            "tenant_id", flat=True
        )
    )


def _writable_plan(plan_id: int, user_id, is_admin: bool) -> models.ActivationPlan:
    """The plan, if the caller may change it: admins any brand, everyone
    else only a brand they're an active member of. A plan in another brand
    answers "not found", so a probe can't confirm it exists."""
    plan = (
        models.ActivationPlan.objects.select_related("tenant", "owner")
        .filter(id=plan_id)
        .first()
    )
    if plan is None or (
        not is_admin and plan.tenant_id not in _member_tenant_ids(user_id)
    ):
        raise GraphQLError("Plan not found.")
    return plan


def _check_owner(owner_id: int | None, tenant_id: int, is_admin: bool) -> None:
    """A non-admin may only name an owner from the plan's own brand."""
    if owner_id is None or is_admin:
        return
    from tenants.models import TenantedUser

    if not TenantedUser.objects.filter(
        user_id=owner_id, tenant_id=tenant_id, is_active=True
    ).exists():
        raise GraphQLError("Owner must be a member of this brand.")


def _ensure_channel_request_type(
    tenant: models.Tenant, channel: str, created_by
) -> models.RequestType:
    """Find or create a matching RequestType on the tenant for a plan channel."""
    existing = list(
        models.RequestType.objects.filter(tenant_id=tenant.id).order_by("id")
    )
    target_name = PLAN_CHANNEL_REQUEST_TYPE_NAMES[channel]
    for rt in existing:
        if (rt.name or "").strip().lower() == target_name.lower():
            return rt
    for rt in existing:
        if classify_request_channel(rt.name) == channel:
            return rt
    return models.RequestType.objects.create(
        name=target_name,
        tenant=tenant,
        created_by=created_by,
        updated_by=created_by,
    )


def _preferred_utc_offset_hours(state_code: str | None) -> int:
    st = (state_code or "").strip().upper()
    if st in {"CA", "OR", "WA", "NV"}:
        return -8
    if st in {"AZ", "CO", "ID", "MT", "NM", "UT", "WY"}:
        return -7
    if st in {
        "AL",
        "AR",
        "IA",
        "IL",
        "KS",
        "LA",
        "MN",
        "MO",
        "MS",
        "ND",
        "NE",
        "OK",
        "SD",
        "TN",
        "TX",
        "WI",
    }:
        return -6
    return -5


def _resolve_plan_timezone(state_code: str | None) -> models.TimeZone | None:
    """Pick a reasonable TimeZone row from state code or fallback."""
    tzs = list(models.TimeZone.objects.all().order_by("id"))
    if not tzs:
        return None
    preferred_offset = _preferred_utc_offset_hours(state_code)
    for cand in tzs:
        raw_off = int(cand.offset or 0)
        cand_hours = raw_off // 60 if abs(raw_off) > 24 else raw_off
        if cand_hours == preferred_offset:
            return cand
    return tzs[0]


def _fixed_tz_for_plan(
    tz_row: models.TimeZone | None,
    *,
    state_code: str | None = None,
) -> datetime.timezone:
    if tz_row is not None:
        raw_off = int(tz_row.offset or 0)
        offset_minutes = raw_off if abs(raw_off) > 24 else raw_off * 60
    else:
        offset_minutes = _preferred_utc_offset_hours(state_code) * 60
    return datetime.timezone(datetime.timedelta(minutes=offset_minutes))


def _local_to_utc(
    d: datetime.date,
    t: datetime.time,
    tz_row: models.TimeZone | None,
    *,
    state_code: str | None = None,
) -> datetime.datetime:
    fixed_tz = _fixed_tz_for_plan(tz_row, state_code=state_code)
    return datetime.datetime.combine(d, t, tzinfo=fixed_tz).astimezone(
        datetime.timezone.utc
    )


def _utc_to_local(
    dt: datetime.datetime | None,
    tz_row: models.TimeZone | None,
    *,
    state_code: str | None = None,
) -> datetime.datetime | None:
    if dt is None:
        return None
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)
    return aware.astimezone(_fixed_tz_for_plan(tz_row, state_code=state_code))


class ActivationPlanService(SparkGraphQLMixin):
    async def resolve_tenant_for_user(self, info, tenant_id: strawberry.ID | None):
        user = await self.get_user(info)
        is_spark = await self.is_admin_request(info, user=user)
        if is_spark and tenant_id:
            return await self._get_tenant_without_membership(tenant_id)
        resolved = None
        if tenant_id not in (None, ""):
            resolved = resolve_id_to_int(tenant_id)
        return await self.get_tenant(user, resolved)


@strawberry.type
class ActivationPlanQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activation_plans(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        first: int | None = 50,
    ) -> List[ActivationPlanType]:
        service = ActivationPlanService()
        user = await service.get_user(info)
        is_admin = await service.is_admin_request(info, user=user)
        tenant = await service.resolve_tenant_for_user(info, tenant_id)
        # A plan is the brand's: its budget and targets, and the results of
        # every distributor in it.
        if await caller_distributor_ids(info, tenant.id):
            return []

        def _list() -> list[ActivationPlanType]:
            rows = list(
                models.ActivationPlan.objects.filter(tenant_id=tenant.id)
                .select_related("owner")
                .order_by("-start_date", "-created_at")[
                    : max(1, min(first or 50, 200))
                ]
            )
            plan_ids = [p.id for p in rows]
            pipelines_map = _pipelines_by_plan_ids(
                plan_ids, client_view=not is_admin
            )
            outcomes_map = _outcomes_by_plan_ids(
                plan_ids,
                approved_only=not is_admin,
                include_internal_labor=is_admin,
                client_view=not is_admin,
            )
            return [
                _serialize_plan(
                    p,
                    approved_only=not is_admin,
                    include_internal_labor=is_admin,
                    client_view=not is_admin,
                    outcomes_override=outcomes_map.get(p.id, _empty_outcomes()),
                    pipeline_override=pipelines_map.get(p.id, _empty_pipeline()),
                )
                for p in rows
            ]

        return await run_offthread(_list)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activation_plan(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> ActivationPlanType | None:
        service = ActivationPlanService()
        user = await service.get_user(info)
        is_admin = await service.is_admin_request(info, user=user)

        def _get() -> ActivationPlanType | None:
            qs = models.ActivationPlan.objects.select_related("owner")
            if id:
                pk = resolve_id_to_int(id)
                plan = qs.filter(id=pk).first()
            elif uuid:
                plan = qs.filter(uuid=uuid).first()
            else:
                raise GraphQLError("Provide id or uuid.")
            if plan is None:
                return None
            if not is_admin:
                from tenants.models import TenantedUser

                ok = TenantedUser.objects.filter(
                    user_id=user.id, tenant_id=plan.tenant_id, is_active=True
                ).exists()
                brand_id = getattr(plan, "tenant_id", None)
                if not ok or user_distributor_ids(user, brand_id, is_admin=False):
                    return None
            return _serialize_plan(
                plan,
                approved_only=not is_admin,
                include_internal_labor=is_admin,
                client_view=not is_admin,
            )

        return await run_offthread(_get)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activation_plan_results(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> ActivationPlanResultsType | None:
        service = ActivationPlanService()
        user = await service.get_user(info)
        is_admin = await service.is_admin_request(info, user=user)

        def _get() -> ActivationPlanResultsType | None:
            qs = models.ActivationPlan.objects.select_related("tenant")
            if id:
                pk = resolve_id_to_int(id)
                plan = qs.filter(id=pk).first()
            elif uuid:
                plan = qs.filter(uuid=uuid).first()
            else:
                raise GraphQLError("Provide id or uuid.")
            if plan is None:
                return None
            if not is_admin:
                from tenants.models import TenantedUser

                ok = TenantedUser.objects.filter(
                    user_id=user.id, tenant_id=plan.tenant_id, is_active=True
                ).exists()
                brand_id = getattr(plan, "tenant_id", None)
                if not ok or user_distributor_ids(user, brand_id, is_admin=False):
                    return None
            return _build_plan_results(
                plan,
                approved_only=not is_admin,
                include_internal_labor=is_admin,
                client_view=not is_admin,
            )

        return await run_offthread(_get)

    @strawberry.field(permission_classes=[StrictIsAuthenticated, IsClientOrSparkAdmin])
    async def activation_plan_ai_brief(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> ReportAiBrief:
        """Grounded AI executive readout for one Activation Plan (cached)."""
        service = ActivationPlanService()
        user = await service.get_user(info)
        is_admin = await service.is_admin_request(info, user=user)

        def _compute() -> ReportAiBrief:
            from recaps.ai_report_briefs import generate_activation_plan_brief

            qs = models.ActivationPlan.objects.select_related("tenant")
            if id:
                pk = resolve_id_to_int(id)
                plan = qs.filter(id=pk).first()
            elif uuid:
                plan = qs.filter(uuid=uuid).first()
            else:
                return ReportAiBrief(
                    ok=False,
                    headline="",
                    summary="",
                    bullets=[],
                    reason="Provide id or uuid.",
                )
            if plan is None:
                return ReportAiBrief(
                    ok=False,
                    headline="",
                    summary="",
                    bullets=[],
                    reason="Plan not found.",
                )
            if not is_admin:
                from tenants.models import TenantedUser

                ok = TenantedUser.objects.filter(
                    user_id=user.id, tenant_id=plan.tenant_id, is_active=True
                ).exists()
                brand_id = getattr(plan, "tenant_id", None)
                if not ok or user_distributor_ids(user, brand_id, is_admin=False):
                    return ReportAiBrief(
                        ok=False,
                        headline="",
                        summary="",
                        bullets=[],
                        reason="Plan not found.",
                    )

            results = _build_plan_results(
                plan,
                approved_only=not is_admin,
                include_internal_labor=is_admin,
                client_view=not is_admin,
            )
            kpis = results.kpis
            target_events = plan.target_count
            pace_pct = (
                round((kpis.verified_count / float(target_events)) * 100.0, 1)
                if target_events and target_events > 0
                else None
            )
            summary_payload = {
                "start_date": plan.start_date.isoformat() if plan.start_date else None,
                "end_date": plan.end_date.isoformat() if plan.end_date else None,
                "approved_only": not is_admin,
                "pacing": {
                    "planned": kpis.planned_count,
                    "approved": kpis.approved_count,
                    "staffed": kpis.staffed_count,
                    "executed": kpis.executed_count,
                    "verified": kpis.verified_count,
                    "target_events": target_events,
                    "pace_pct": pace_pct,
                },
                "kpis": {
                    "planned_count": kpis.planned_count,
                    "approved_count": kpis.approved_count,
                    "staffed_count": kpis.staffed_count,
                    "executed_count": kpis.executed_count,
                    "verified_count": kpis.verified_count,
                    "consumers_sampled": kpis.consumers_sampled,
                    "samples_distributed": kpis.samples_distributed,
                    "units_sold": kpis.units_sold,
                    "cases_committed": kpis.cases_committed,
                    "conversion_pct": kpis.conversion_pct,
                    "first_time_consumers": kpis.first_time_consumers,
                },
                "targets": {
                    "target_events": target_events,
                    "target_samples": getattr(plan, "target_samples", None),
                    "target_units_sold": getattr(plan, "target_units_sold", None),
                    "target_cases": getattr(plan, "target_cases", None),
                },
                "by_channel": [
                    {
                        "channel": c.channel,
                        "label": c.label,
                        "planned": c.planned,
                        "verified": c.verified,
                        "samples": c.samples,
                        "units_sold": c.units_sold,
                        "cases_committed": c.cases_committed,
                    }
                    for c in results.by_channel
                ],
                "top_markets": [
                    {
                        "market": m.market,
                        "planned": m.planned,
                        "verified": m.verified,
                        "samples": m.samples,
                        "units_sold": m.units_sold,
                    }
                    for m in results.by_market[:6]
                ],
                "top_venues": [
                    {
                        "venue": v.venue,
                        "city": v.city,
                        "state": v.state,
                        "channel": v.channel,
                        "visits": v.visits,
                        "consumers_sampled": v.consumers_sampled,
                        "units_sold": v.units_sold,
                        "conversion_pct": v.conversion_pct,
                        "cases_committed": v.cases_committed,
                    }
                    for v in results.top_venues[:6]
                ],
                "top_skus": [
                    {
                        "name": s.name,
                        "samples": s.samples,
                        "visits": s.visits,
                    }
                    for s in results.skus[:6]
                ],
                "focus_retailers": list(getattr(plan, "focus_retailers", None) or [])[:6],
                "focus_skus": list(getattr(plan, "focus_skus", None) or [])[:6],
            }
            data = generate_activation_plan_brief(
                tenant_id=int(plan.tenant_id),
                plan_id=int(plan.id),
                plan_title=(plan.name or "").strip() or f"Plan #{plan.id}",
                status=(getattr(plan, "stage", None) or "active").strip() or "active",
                target_events=target_events,
                summary_payload=summary_payload,
            )
            return ReportAiBrief(
                ok=bool(data.get("ok")),
                headline=str(data.get("headline") or ""),
                summary=str(data.get("summary") or ""),
                bullets=[str(b) for b in (data.get("bullets") or [])],
                generated_at=data.get("generated_at"),
                reason=data.get("reason"),
            )

        try:
            return await run_offthread(_compute)
        except Exception:  # noqa: BLE001
            logger.exception("activation_plan_ai_brief failed id=%s uuid=%s", id, uuid)
            return ReportAiBrief(
                ok=False,
                headline="",
                summary="",
                bullets=[],
                reason="The activation plan readout could not be generated.",
            )

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def program_pacing(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        activation_plan_id: strawberry.ID | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ProgramPacingType:
        """Tenant-scoped completed / scheduled / target activation pacing. A
        distributor login counts its own events, with no brand target."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        tid = resolve_id_to_int(tenant_id)
        if not is_admin and tid not in (allowed or set()):
            raise GraphQLError("Not allowed for this tenant.")
        distributor_ids = await caller_distributor_ids(info, tid)

        start_d = _parse_date(start_date)
        end_d = _parse_date(end_date)
        plan_pk = resolve_id_to_int(activation_plan_id) if activation_plan_id else None

        def _compute() -> ProgramPacingType:
            from django.db.models import Sum
            from django.db.models.functions import Coalesce
            from recaps import models as rm
            from recaps.filed import custom_filed_q, legacy_filed_q
            from recaps.tenant_overview import (
                _ACTIVATION_STATUS_Q,
                _inclusive_dates_to_window,
            )

            eff_start = start_d
            eff_end = end_d
            plan = None
            if plan_pk is not None:
                plan = models.ActivationPlan.objects.filter(
                    id=plan_pk, tenant_id=tid
                ).first()
                if plan is None:
                    raise GraphQLError("Plan not found.")
                if eff_start is None and plan.start_date is not None:
                    eff_start = plan.start_date
                if eff_end is None and plan.end_date is not None:
                    eff_end = plan.end_date
                target = plan.target_count
                plan_name = plan.name
            else:
                plan_name = None
                plan_qs = models.ActivationPlan.objects.filter(
                    tenant_id=tid, target_count__isnull=False
                )
                if eff_start is not None:
                    plan_qs = plan_qs.filter(
                        Q(end_date__isnull=True) | Q(end_date__gte=eff_start)
                    )
                if eff_end is not None:
                    plan_qs = plan_qs.filter(
                        Q(start_date__isnull=True) | Q(start_date__lte=eff_end)
                    )
                agg = plan_qs.aggregate(total=Sum("target_count"))
                target = agg["total"]
            if distributor_ids:
                target = plan_name = None

            approved_legacy = rm.Recap.objects.filter(
                legacy_filed_q(),
                event_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
            )
            approved_custom = rm.CustomRecap.objects.filter(
                custom_filed_q(),
                event_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            )
            ev_qs = models.Event.objects.filter(
                tenant_id=tid, exclude_from_dashboard=False
            ).filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
            if plan is not None:
                ev_qs = ev_qs.filter(request__activation_plan_id=plan.id)
            if distributor_ids:
                ev_qs = ev_qs.filter(event_distributor_q(distributor_ids))
            window = _inclusive_dates_to_window(eff_start, eff_end)
            if window is not None:
                win_start, win_end = window
                ev_qs = ev_qs.annotate(
                    _evtdate=Coalesce("date", "start_time", "request__date")
                ).filter(_evtdate__gte=win_start)
                if win_end is not None:
                    ev_qs = ev_qs.filter(_evtdate__lt=win_end)
            st_ev_q = event_states_q(states)
            if st_ev_q is not None:
                ev_qs = ev_qs.filter(st_ev_q)
            ch_ev_q = event_chains_q(chains)
            if ch_ev_q is not None:
                ev_qs = ev_qs.filter(ch_ev_q)
            completed = (
                ev_qs.annotate(
                    _has_approved=Exists(approved_legacy) | Exists(approved_custom)
                )
                .filter(_has_approved=True)
                .count()
            )

            req_approved_legacy = rm.Recap.objects.filter(
                legacy_filed_q(),
                event__request_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
            )
            req_approved_custom = rm.CustomRecap.objects.filter(
                custom_filed_q(),
                event__request_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            )
            req_qs = models.Request.objects.filter(
                tenant_id=tid, deleted_at__isnull=True
            ).filter(_ACTIVATION_STATUS_Q)
            if plan is not None:
                req_qs = req_qs.filter(activation_plan_id=plan.id)
            if distributor_ids:
                req_qs = req_qs.filter(distributor_id__in=distributor_ids)
            if eff_start is not None:
                req_qs = req_qs.filter(date__date__gte=eff_start)
            if eff_end is not None:
                req_qs = req_qs.filter(date__date__lte=eff_end)
            st_req_q = request_states_q(states)
            if st_req_q is not None:
                req_qs = req_qs.filter(st_req_q)
            ch_req_q = request_chains_q(chains)
            if ch_req_q is not None:
                req_qs = req_qs.filter(ch_req_q)
            scheduled = (
                req_qs.annotate(
                    _has_approved=Exists(req_approved_legacy)
                    | Exists(req_approved_custom)
                )
                .filter(_has_approved=False)
                .count()
            )

            if target is not None:
                target_int = int(target)
                remaining = max(0, target_int - completed - scheduled)
                pace_pct = (
                    round((completed / target_int) * 100, 1)
                    if target_int > 0
                    else None
                )
            else:
                target_int = None
                remaining = None
                pace_pct = None

            return ProgramPacingType(
                completed=completed,
                scheduled=scheduled,
                target=target_int,
                remaining=remaining,
                pace_pct=pace_pct,
                plan_name=plan_name,
                start_date=eff_start.isoformat() if eff_start else None,
                end_date=eff_end.isoformat() if eff_end else None,
            )

        return await run_offthread(_compute)


def _create_plan_stop_record(
    *,
    plan: models.ActivationPlan,
    user,
    is_admin: bool,
    channel_raw: str,
    venue_name_raw: str,
    address_raw: str,
    city_raw: str | None,
    state_code_raw: str | None,
    date_raw: str,
    start_time_raw: str | None,
    end_time_raw: str | None,
    cases_to_drop: int | None,
    ba_count: int | None,
    onsite_poc_raw: str | None,
    product_ids_raw: list[strawberry.ID] | None,
    notes_raw: str | None,
    tracking_note_raw: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    load_in_time_raw: str | None = None,
    event_assets_needed_raw: str | None = None,
    additional_team_details_raw: str | None = None,
) -> tuple[models.Request, str]:
    """Validate and persist one multi-channel stop / case drop onto a plan."""
    from events.wave_requests import (
        _ensure_retailer_account,
        _resolve_event_type_id,
    )

    channels = _clean_channels([channel_raw])
    if not channels:
        raise GraphQLError(
            "Invalid channel; use retail, event_activation, field_sampling, or product_seeding."
        )
    channel = channels[0]

    venue_name = (venue_name_raw or "").strip()[:200]
    if not venue_name:
        raise GraphQLError("Venue or recipient name is required.")
    address = (address_raw or "").strip()
    if not address:
        raise GraphQLError("Street address is required.")

    event_date = _parse_date(date_raw)
    if event_date is None:
        raise GraphQLError("Activation date is required.")

    drop_only = _is_drop_only_stop(channel, ba_count)
    default_start = datetime.time(10, 0) if drop_only else datetime.time(12, 0)
    default_end = datetime.time(11, 0) if drop_only else datetime.time(16, 0)
    start_t = _parse_hhmm(start_time_raw, default_start)
    end_t = _parse_hhmm(end_time_raw, default_end)

    if cases_to_drop is not None and cases_to_drop < 0:
        raise GraphQLError("casesToDrop must be non-negative.")
    if ba_count is not None and ba_count < 0:
        raise GraphQLError("baCount must be non-negative.")

    prod_ids = [
        resolve_id_to_int(pid) for pid in (product_ids_raw or []) if pid
    ]

    tenant = plan.tenant
    request_type = _ensure_channel_request_type(tenant, channel, user)

    state_code = (state_code_raw or "").strip().upper()
    state_obj = (
        models.State.objects.filter(
            Q(code__iexact=state_code) | Q(name__iexact=state_code)
        ).first()
        if state_code
        else None
    )
    location_obj = None
    city_clean = (city_raw or "").strip()
    if city_clean:
        loc_qs = models.Location.objects.filter(name__iexact=city_clean)
        if state_obj is not None:
            loc_qs = loc_qs.filter(state_id=state_obj.id)
        location_obj = loc_qs.first()
        if location_obj is None and state_obj is not None:
            location_obj = models.Location.objects.create(
                name=city_clean[:50],
                code=city_clean.upper().replace(" ", "_")[:50],
                zip="",
                state=state_obj,
                created_by=user,
            )

    tz_row = _resolve_plan_timezone(state_code)
    utc_start = _local_to_utc(
        event_date, start_t, tz_row, state_code=state_code
    )
    end_date_val = (
        event_date + datetime.timedelta(days=1)
        if end_t <= start_t
        else event_date
    )
    utc_end = _local_to_utc(
        end_date_val, end_t, tz_row, state_code=state_code
    )

    auto_approve = is_admin or bool(
        getattr(tenant, "auto_approve_requests", False)
    )
    status_slug = "approved" if auto_approve else "pending"
    req_status = (
        models.RequestStatus.objects.filter(
            tenant_id=tenant.id, slug=status_slug
        ).first()
        or models.RequestStatus.objects.filter(slug=status_slug).first()
        or models.RequestStatus.objects.filter(tenant_id=tenant.id).first()
    )

    req_name = (
        f"{PLAN_CHANNEL_REQUEST_TYPE_NAMES[channel]} · "
        f"{venue_name} · {event_date.strftime('%m/%d/%Y')}"
    )[:200]

    retailer_id = _ensure_retailer_account(
        tenant.id,
        venue_name,
        location_obj.id if location_obj else None,
        user,
    )

    coords = _resolve_stop_coordinates(
        tenant.id, address, venue_name, lat=lat, lng=lng
    )
    scheduling_status = (
        models.SchedulingStatus.ALREADY_SCHEDULED
        if (drop_only or ba_count == 0)
        else models.SchedulingStatus.NEEDS_SCHEDULING
    )
    stored_ba_count = 0 if drop_only else ba_count

    req_obj = models.Request.objects.create(
        tenant=tenant,
        activation_plan=plan,
        created_by=user,
        approved_by=user if auto_approve else None,
        reviewed=auto_approve,
        status=req_status,
        name=req_name,
        date=utc_start,
        start_time=utc_start,
        end_time=utc_end,
        address=address,
        scheduling_status=scheduling_status,
        cases_to_be_shipped=(
            str(cases_to_drop)
            if cases_to_drop is not None and cases_to_drop > 0
            else None
        ),
        ba_count=stored_ba_count,
        load_in_time=(load_in_time_raw or "").strip()[:64] or None,
        event_assets_needed=(event_assets_needed_raw or "").strip() or None,
        additional_team_details=(
            (additional_team_details_raw or "").strip() or None
        ),
        onsite_poc=(onsite_poc_raw or "").strip()[:254] or None,
        notes=_merge_tracking_note(
            (notes_raw or "").strip() or None, tracking_note_raw
        ),
        coordinates=coords,
        requestor_email=(getattr(user, "email", None) or "").strip() or None,
        retailer_name=venue_name[:50],
        retailer_address=address,
        retailer_id=retailer_id,
        timezone=tz_row,
        request_type=request_type,
        location=location_obj,
        state=state_obj,
    )

    if prod_ids:
        valid_pks = list(
            models.Product.objects.filter(
                id__in=prod_ids, tenant_id=tenant.id
            ).values_list("id", flat=True)
        )
        for pid in valid_pks:
            models.RequestProduct.objects.create(
                request=req_obj,
                product_id=pid,
                tenant=tenant,
                created_by=user,
            )

    if auto_approve and not drop_only:
        ev_type_id = _resolve_event_type_id(
            tenant_id=tenant.id,
            request_type=request_type,
            explicit_event_type_id=None,
        )
        ev_status = (
            models.EventStatus.objects.filter(
                tenant_id=tenant.id, slug="approved"
            ).first()
            or models.EventStatus.objects.filter(slug="approved").first()
        )
        if ev_type_id is not None and ev_status is not None:
            models.Event.objects.create(
                tenant=tenant,
                request=req_obj,
                event_type_id=ev_type_id,
                status=ev_status,
                timezone=tz_row,
                name=req_name,
                date=utc_start,
                start_time=utc_start,
                end_time=utc_end,
                address=address,
                notes=req_obj.notes or "",
                coordinates=coords or None,
                retailer_id=retailer_id,
                location=location_obj,
                state=state_obj,
                created_by=user,
            )

    existing_types = list(plan.activation_types or [])
    if existing_types and channel not in existing_types:
        plan.activation_types = _clean_channels([*existing_types, channel])
        plan.updated_by = user
        plan.save(
            update_fields=["activation_types", "updated_by", "updated_at"]
        )

    return req_obj, channel


@strawberry.type
class ActivationPlanMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_activation_plan(
        self,
        info: strawberry.Info,
        input: CreateActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            tenant = await service.resolve_tenant_for_user(info, input.tenant_id)
            name = (input.name or "").strip()
            if not name:
                raise GraphQLError("Plan name is required.")

            owner_id = None
            if input.owner_id:
                owner_id = resolve_id_to_int(input.owner_id)
            is_admin = await service.is_admin_request(info, user=user)

            def _create() -> models.ActivationPlan:
                _check_owner(owner_id, tenant.id, is_admin)
                for fname, val in (
                    ("targetCount", input.target_count),
                    ("targetSamples", input.target_samples),
                    ("targetUnitsSold", input.target_units_sold),
                    ("targetCases", input.target_cases),
                ):
                    if val is not None and val < 0:
                        raise GraphQLError(f"{fname} must be non-negative.")
                default_stage = "active" if is_admin else "proposed"
                plan = models.ActivationPlan.objects.create(
                    name=name,
                    concept_brief=(input.concept_brief or "").strip(),
                    start_date=_parse_date(input.start_date),
                    end_date=_parse_date(input.end_date),
                    markets=_clean_markets(input.markets),
                    activation_types=_clean_channels(input.activation_types),
                    stage=_clean_stage(input.stage, default=default_stage),
                    target_count=input.target_count,
                    target_samples=input.target_samples,
                    target_units_sold=input.target_units_sold,
                    target_cases=input.target_cases,
                    budget_dollars=_parse_budget(input.budget_dollars),
                    focus_retailers=_clean_tags(input.focus_retailers),
                    focus_skus=_clean_tags(input.focus_skus),
                    tenant=tenant,
                    owner_id=owner_id or user.id,
                    created_by=user,
                    updated_by=user,
                )
                bump_tenant_report_cache(plan.tenant_id)
                return plan

            plan = await sync_to_async(_create)()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan created.",
                input_obj=input,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_activation_plan(
        self,
        info: strawberry.Info,
        input: UpdateActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            pk = resolve_id_to_int(input.id)
            is_admin = await service.is_admin_request(info, user=user)

            def _update() -> models.ActivationPlan:
                plan = _writable_plan(pk, user.id, is_admin)
                if input.name is not None:
                    name = input.name.strip()
                    if not name:
                        raise GraphQLError("Plan name cannot be empty.")
                    plan.name = name
                if input.concept_brief is not None:
                    plan.concept_brief = input.concept_brief.strip()
                if input.start_date is not None:
                    plan.start_date = (
                        _parse_date(input.start_date) if input.start_date else None
                    )
                if input.end_date is not None:
                    plan.end_date = (
                        _parse_date(input.end_date) if input.end_date else None
                    )
                if input.markets is not None:
                    plan.markets = _clean_markets(input.markets)
                if input.activation_types is not None:
                    plan.activation_types = _clean_channels(input.activation_types)
                if input.stage is not None:
                    plan.stage = _clean_stage(input.stage, default=plan.stage or "active")
                if input.clear_target_count:
                    plan.target_count = None
                elif input.target_count is not None:
                    if input.target_count < 0:
                        raise GraphQLError("targetCount must be non-negative.")
                    plan.target_count = input.target_count
                if input.clear_target_samples:
                    plan.target_samples = None
                elif input.target_samples is not None:
                    if input.target_samples < 0:
                        raise GraphQLError("targetSamples must be non-negative.")
                    plan.target_samples = input.target_samples
                if input.clear_target_units_sold:
                    plan.target_units_sold = None
                elif input.target_units_sold is not None:
                    if input.target_units_sold < 0:
                        raise GraphQLError("targetUnitsSold must be non-negative.")
                    plan.target_units_sold = input.target_units_sold
                if input.clear_target_cases:
                    plan.target_cases = None
                elif input.target_cases is not None:
                    if input.target_cases < 0:
                        raise GraphQLError("targetCases must be non-negative.")
                    plan.target_cases = input.target_cases
                if input.clear_budget_dollars:
                    plan.budget_dollars = None
                elif input.budget_dollars is not None:
                    plan.budget_dollars = _parse_budget(input.budget_dollars)
                if input.focus_retailers is not None:
                    plan.focus_retailers = _clean_tags(input.focus_retailers)
                if input.focus_skus is not None:
                    plan.focus_skus = _clean_tags(input.focus_skus)
                if input.clear_owner:
                    plan.owner_id = None
                elif input.owner_id:
                    owner_id = resolve_id_to_int(input.owner_id)
                    _check_owner(owner_id, plan.tenant_id, is_admin)
                    plan.owner_id = owner_id
                plan.updated_by = user
                plan.save()
                bump_tenant_report_cache(plan.tenant_id)
                return plan

            plan = await sync_to_async(_update)()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan updated.",
                input_obj=input,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_activation_plan(
        self,
        info: strawberry.Info,
        input: DeleteActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        """Detach requests then delete the plan row (requests stay live)."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            pk = resolve_id_to_int(input.id)
            is_admin = await service.is_admin_request(info, user=user)

            def _delete() -> None:
                plan = _writable_plan(pk, user.id, is_admin)
                tid = plan.tenant_id
                models.Request.objects.filter(activation_plan_id=pk).update(
                    activation_plan_id=None
                )
                plan.delete()
                bump_tenant_report_cache(tid)

            await sync_to_async(_delete)()
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan deleted. Requests were detached, not deleted.",
                input_obj=input,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def attach_requests_to_plan(
        self,
        info: strawberry.Info,
        input: AttachRequestsToPlanInput,
    ) -> AttachRequestsToPlanResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            plan_id = resolve_id_to_int(input.activation_plan_id)
            req_ids = [resolve_id_to_int(rid) for rid in (input.request_ids or [])]
            if not req_ids:
                raise GraphQLError("Provide at least one request id.")

            is_admin = await service.is_admin_request(info, user=user)

            def _attach() -> tuple[models.ActivationPlan, int]:
                plan = _writable_plan(plan_id, user.id, is_admin)
                updated = models.Request.objects.filter(
                    id__in=req_ids,
                    tenant_id=plan.tenant_id,
                    deleted_at__isnull=True,
                ).update(activation_plan_id=plan.id)
                plan.updated_by = user
                plan.save(update_fields=["updated_by", "updated_at"])
                bump_tenant_report_cache(plan.tenant_id)
                return plan, updated

            plan, updated = await sync_to_async(_attach)()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=True,
                message=f"Attached {updated} request(s) to plan.",
                input_obj=input,
                updated_count=updated,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def detach_requests_from_plan(
        self,
        info: strawberry.Info,
        input: DetachRequestsFromPlanInput,
    ) -> AttachRequestsToPlanResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            req_ids = [resolve_id_to_int(rid) for rid in (input.request_ids or [])]
            if not req_ids:
                raise GraphQLError("Provide at least one request id.")
            is_admin = await service.is_admin_request(info, user=user)

            def _detach() -> int:
                qs = models.Request.objects.filter(
                    id__in=req_ids, deleted_at__isnull=True
                )
                if not is_admin:
                    qs = qs.filter(tenant_id__in=_member_tenant_ids(user.id))
                affected_tenants = set(qs.values_list("tenant_id", flat=True))
                updated = qs.update(activation_plan_id=None)
                for tid in affected_tenants:
                    bump_tenant_report_cache(tid)
                return updated

            updated = await sync_to_async(_detach)()
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=True,
                message=f"Detached {updated} request(s) from plan.",
                input_obj=input,
                updated_count=updated,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def add_plan_activation(
        self,
        info: strawberry.Info,
        input: AddPlanActivationInput,
    ) -> AddPlanActivationResponse:
        """Fast multi-channel stop / case-drop creator attached directly to a plan."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            plan_pk = resolve_id_to_int(input.activation_plan_id)
            is_admin = await service.is_admin_request(info, user=user)

            def _create_stop() -> tuple[models.ActivationPlan, str, str]:
                plan = _writable_plan(plan_pk, user.id, is_admin)
                req_obj, channel = _create_plan_stop_record(
                    plan=plan,
                    user=user,
                    is_admin=is_admin,
                    channel_raw=input.channel,
                    venue_name_raw=input.venue_name,
                    address_raw=input.address,
                    city_raw=input.city,
                    state_code_raw=input.state_code,
                    date_raw=input.date,
                    start_time_raw=input.start_time,
                    end_time_raw=input.end_time,
                    cases_to_drop=input.cases_to_drop,
                    ba_count=input.ba_count,
                    load_in_time_raw=input.load_in_time,
                    event_assets_needed_raw=input.event_assets_needed,
                    additional_team_details_raw=input.additional_team_details,
                    onsite_poc_raw=input.onsite_poc,
                    product_ids_raw=input.product_ids,
                    notes_raw=input.notes,
                    tracking_note_raw=input.tracking_note,
                    lat=input.lat,
                    lng=input.lng,
                )
                bump_tenant_report_cache(plan.tenant_id)
                return plan, str(req_obj.uuid), channel

            plan, req_uuid, channel = await sync_to_async(
                _create_stop, thread_sensitive=True
            )()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            return build_mutation_response(
                AddPlanActivationResponse,
                success=True,
                message=f"Added {PLAN_CHANNEL_REQUEST_TYPE_NAMES[channel]} to plan.",
                input_obj=input,
                request_uuid=req_uuid,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                AddPlanActivationResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                AddPlanActivationResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_add_plan_activations(
        self,
        info: strawberry.Info,
        input: BulkAddPlanActivationsInput,
    ) -> BulkAddPlanActivationsResponse:
        """Batch-create 1..100 stops or case drops directly onto a plan."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            plan_pk = resolve_id_to_int(input.activation_plan_id)
            is_admin = await service.is_admin_request(info, user=user)
            stops = list(input.stops or [])
            if not stops:
                raise GraphQLError("Provide at least one stop to add.")
            if len(stops) > 100:
                raise GraphQLError("Add up to 100 stops per batch.")

            def _create_batch() -> tuple[
                models.ActivationPlan, list[str], list[str]
            ]:
                plan = _writable_plan(plan_pk, user.id, is_admin)
                uuids: list[str] = []
                errs: list[str] = []
                for idx, stop in enumerate(stops, start=1):
                    try:
                        req_obj, _ch = _create_plan_stop_record(
                            plan=plan,
                            user=user,
                            is_admin=is_admin,
                            channel_raw=stop.channel,
                            venue_name_raw=stop.venue_name,
                            address_raw=stop.address,
                            city_raw=stop.city,
                            state_code_raw=stop.state_code,
                            date_raw=stop.date,
                            start_time_raw=stop.start_time,
                            end_time_raw=stop.end_time,
                            cases_to_drop=stop.cases_to_drop,
                            ba_count=stop.ba_count,
                            load_in_time_raw=stop.load_in_time,
                            event_assets_needed_raw=stop.event_assets_needed,
                            additional_team_details_raw=stop.additional_team_details,
                            onsite_poc_raw=stop.onsite_poc,
                            product_ids_raw=stop.product_ids,
                            notes_raw=stop.notes,
                            tracking_note_raw=stop.tracking_note,
                            lat=stop.lat,
                            lng=stop.lng,
                        )
                        uuids.append(str(req_obj.uuid))
                    except GraphQLError as row_exc:
                        label = (stop.venue_name or f"Row {idx}").strip()
                        errs.append(f"{label}: {row_exc}")
                if uuids:
                    bump_tenant_report_cache(plan.tenant_id)
                return plan, uuids, errs

            plan, uuids, errs = await sync_to_async(
                _create_batch, thread_sensitive=True
            )()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            created_count = len(uuids)
            failed_count = len(errs)
            if created_count == 0:
                return build_mutation_response(
                    BulkAddPlanActivationsResponse,
                    success=False,
                    message=errs[0] if errs else "No stops could be created.",
                    input_obj=input,
                    created_count=0,
                    failed_count=failed_count,
                    request_uuids=[],
                    errors=errs,
                    activation_plan=serialized,
                )
            msg = (
                f"Added {created_count} stop{'s' if created_count != 1 else ''} to plan"
                + (f" ({failed_count} skipped)." if failed_count else ".")
            )
            return build_mutation_response(
                BulkAddPlanActivationsResponse,
                success=True,
                message=msg,
                input_obj=input,
                created_count=created_count,
                failed_count=failed_count,
                request_uuids=uuids,
                errors=errs,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                BulkAddPlanActivationsResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                BulkAddPlanActivationsResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_plan_stop(
        self,
        info: strawberry.Info,
        input: UpdatePlanStopInput,
    ) -> UpdatePlanStopResponse:
        """Update inline stop fulfillment status, tracking note, date, cases, or POC."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            from tenants.models import Role

            role_slug = await sync_to_async(
                lambda: getattr(getattr(user, "role", None), "slug", "") or ""
            )()
            if role_slug == Role.AMBASSADOR_SLUG:
                raise GraphQLError("Ambassadors cannot update plan stops.")

            req_pk = resolve_id_to_int(input.request_id)
            is_admin = await service.is_admin_request(info, user=user)

            target_slug: str | None = None
            if input.fulfillment_status is not None:
                norm_status = input.fulfillment_status.strip().lower()
                if norm_status not in _FULFILLMENT_STATUS_MAP:
                    raise GraphQLError(
                        "Invalid fulfillmentStatus; use pending, approved, shipped, or delivered."
                    )
                target_slug = _FULFILLMENT_STATUS_MAP[norm_status]

            parsed_date = (
                _parse_date(input.date) if input.date is not None else None
            )
            parsed_start_t = (
                _parse_hhmm(input.start_time, datetime.time(12, 0))
                if input.start_time is not None and input.start_time.strip()
                else None
            )
            parsed_end_t = (
                _parse_hhmm(input.end_time, datetime.time(16, 0))
                if input.end_time is not None and input.end_time.strip()
                else None
            )
            if input.cases_to_drop is not None and input.cases_to_drop < 0:
                raise GraphQLError("casesToDrop must be non-negative.")
            if input.ba_count is not None and input.ba_count < 0:
                raise GraphQLError("baCount must be non-negative.")

            def _update_stop() -> tuple[
                models.ActivationPlan | None, str, str | None
            ]:
                from events.wave_requests import _resolve_event_type_id

                req = (
                    models.Request.objects.filter(
                        id=req_pk, deleted_at__isnull=True
                    )
                    .select_related(
                        "status",
                        "request_type",
                        "timezone",
                        "location",
                        "state",
                        "activation_plan",
                    )
                    .first()
                )
                if req is None:
                    raise GraphQLError("Activation stop not found.")
                if not is_admin and req.tenant_id not in _member_tenant_ids(
                    user.id
                ):
                    raise GraphQLError(
                        "Not authorized to update this activation stop."
                    )
                if req.activation_plan_id is not None:
                    _writable_plan(req.activation_plan_id, user.id, is_admin)

                update_fields: set[str] = {"updated_at"}

                if input.ba_count is not None:
                    req.ba_count = input.ba_count
                    update_fields.add("ba_count")
                    if (
                        input.ba_count == 0
                        and req.scheduling_status
                        == models.SchedulingStatus.NEEDS_SCHEDULING
                    ):
                        req.scheduling_status = (
                            models.SchedulingStatus.ALREADY_SCHEDULED
                        )
                        update_fields.add("scheduling_status")
                    elif (
                        input.ba_count > 0
                        and req.scheduling_status
                        == models.SchedulingStatus.ALREADY_SCHEDULED
                        and getattr(getattr(req, "status", None), "slug", None)
                        in ("pending", "queue", "approved")
                    ):
                        req.scheduling_status = (
                            models.SchedulingStatus.NEEDS_SCHEDULING
                        )
                        update_fields.add("scheduling_status")

                drop_only = _is_drop_only_request(req)

                if target_slug is not None:
                    next_status = (
                        models.RequestStatus.objects.filter(
                            tenant_id=req.tenant_id, slug=target_slug
                        ).first()
                        or models.RequestStatus.objects.filter(
                            slug=target_slug
                        ).first()
                    )
                    if next_status is None:
                        raise GraphQLError(
                            f"Request status {target_slug!r} is not configured."
                        )
                    req.status = next_status
                    update_fields.add("status")
                    if target_slug in ("approved", "scheduled", "done"):
                        if req.approved_by_id is None:
                            req.approved_by = user
                            update_fields.add("approved_by")
                        if not req.reviewed:
                            req.reviewed = True
                            update_fields.add("reviewed")
                    if drop_only and target_slug in (
                        "approved",
                        "scheduled",
                        "done",
                    ):
                        req.scheduling_status = (
                            models.SchedulingStatus.ALREADY_SCHEDULED
                        )
                        update_fields.add("scheduling_status")

                if (
                    parsed_date is not None
                    or parsed_start_t is not None
                    or parsed_end_t is not None
                ):
                    state_code = (
                        getattr(getattr(req, "state", None), "code", None) or ""
                    ).upper()
                    tz_row = req.timezone or _resolve_plan_timezone(state_code)
                    existing_local_start = _utc_to_local(
                        req.start_time or req.date, tz_row, state_code=state_code
                    )
                    existing_local_end = _utc_to_local(
                        req.end_time, tz_row, state_code=state_code
                    )
                    effective_date = (
                        parsed_date
                        or (
                            existing_local_start.date()
                            if existing_local_start is not None
                            else dj_tz.now().date()
                        )
                    )
                    default_start = (
                        datetime.time(10, 0)
                        if drop_only
                        else datetime.time(12, 0)
                    )
                    default_end = (
                        datetime.time(11, 0)
                        if drop_only
                        else datetime.time(16, 0)
                    )
                    effective_start_t = (
                        parsed_start_t
                        or (
                            existing_local_start.time().replace(
                                second=0, microsecond=0
                            )
                            if existing_local_start is not None
                            else default_start
                        )
                    )
                    effective_end_t = (
                        parsed_end_t
                        or (
                            existing_local_end.time().replace(
                                second=0, microsecond=0
                            )
                            if existing_local_end is not None
                            else default_end
                        )
                    )
                    utc_start = _local_to_utc(
                        effective_date,
                        effective_start_t,
                        tz_row,
                        state_code=state_code,
                    )
                    end_date_val = (
                        effective_date + datetime.timedelta(days=1)
                        if effective_end_t <= effective_start_t
                        else effective_date
                    )
                    utc_end = _local_to_utc(
                        end_date_val,
                        effective_end_t,
                        tz_row,
                        state_code=state_code,
                    )
                    req.date = utc_start
                    req.start_time = utc_start
                    req.end_time = utc_end
                    update_fields.update({"date", "start_time", "end_time"})
                    models.Event.objects.filter(request_id=req.id).update(
                        date=utc_start,
                        start_time=utc_start,
                        end_time=utc_end,
                    )

                if input.cases_to_drop is not None:
                    req.cases_to_be_shipped = (
                        str(input.cases_to_drop)
                        if input.cases_to_drop > 0
                        else None
                    )
                    update_fields.add("cases_to_be_shipped")

                if input.load_in_time is not None:
                    req.load_in_time = input.load_in_time.strip()[:64] or None
                    update_fields.add("load_in_time")

                if input.event_assets_needed is not None:
                    req.event_assets_needed = (
                        input.event_assets_needed.strip() or None
                    )
                    update_fields.add("event_assets_needed")

                if input.additional_team_details is not None:
                    req.additional_team_details = (
                        input.additional_team_details.strip() or None
                    )
                    update_fields.add("additional_team_details")

                if input.onsite_poc is not None:
                    req.onsite_poc = input.onsite_poc.strip()[:254] or None
                    update_fields.add("onsite_poc")

                if input.tracking_note is not None:
                    req.notes = _merge_tracking_note(
                        req.notes, input.tracking_note
                    )
                    update_fields.add("notes")

                req.save(update_fields=sorted(update_fields))

                current_slug = getattr(getattr(req, "status", None), "slug", None)
                should_ensure_event = (
                    target_slug == "approved"
                    or (
                        input.ba_count is not None
                        and input.ba_count > 0
                        and current_slug == "approved"
                    )
                )
                if (
                    should_ensure_event
                    and not drop_only
                    and not models.Event.objects.filter(
                        request_id=req.id
                    ).exists()
                ):
                    approved_ev_status = (
                        models.EventStatus.objects.filter(
                            tenant_id=req.tenant_id, slug="approved"
                        ).first()
                        or models.EventStatus.objects.filter(
                            slug="approved"
                        ).first()
                    )
                    ev_type_id = _resolve_event_type_id(
                        tenant_id=req.tenant_id,
                        request_type=req.request_type,
                        explicit_event_type_id=None,
                    )
                    if approved_ev_status is not None and ev_type_id is not None:
                        models.Event.objects.create(
                            tenant_id=req.tenant_id,
                            request=req,
                            event_type_id=ev_type_id,
                            status=approved_ev_status,
                            timezone_id=req.timezone_id,
                            name=req.name,
                            date=req.date or req.start_time or dj_tz.now(),
                            start_time=req.start_time or req.date,
                            end_time=req.end_time,
                            address=req.address,
                            notes=req.notes or "",
                            coordinates=req.coordinates or None,
                            retailer_id=req.retailer_id,
                            location_id=req.location_id,
                            state_id=req.state_id,
                            created_by=user,
                        )

                plan = req.activation_plan
                final_slug = getattr(getattr(req, "status", None), "slug", None)
                bump_tenant_report_cache(req.tenant_id)
                return plan, str(req.uuid), final_slug

            plan, req_uuid, final_slug = await sync_to_async(
                _update_stop, thread_sensitive=True
            )()
            serialized = (
                await sync_to_async(_serialize_plan)(
                    plan,
                    approved_only=not is_admin,
                    include_internal_labor=is_admin,
                    client_view=not is_admin,
                )
                if plan is not None
                else None
            )
            return build_mutation_response(
                UpdatePlanStopResponse,
                success=True,
                message="Updated activation stop.",
                input_obj=input,
                request_uuid=req_uuid,
                status_slug=final_slug,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                UpdatePlanStopResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                UpdatePlanStopResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_plan_pending_requests(
        self,
        info: strawberry.Info,
        input: ApprovePlanPendingRequestsInput,
    ) -> ApprovePlanPendingRequestsResponse:
        """Batch-approve all pending requests on a plan (admin or brand client)."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            from tenants.models import Role

            role_slug = await sync_to_async(
                lambda: getattr(getattr(user, "role", None), "slug", "") or ""
            )()
            if role_slug == Role.AMBASSADOR_SLUG:
                raise GraphQLError("Ambassadors cannot approve plan requests.")

            plan_pk = resolve_id_to_int(input.activation_plan_id)
            is_admin = await service.is_admin_request(info, user=user)

            def _approve_all() -> tuple[models.ActivationPlan, int]:
                from events.wave_requests import _resolve_event_type_id

                plan = _writable_plan(plan_pk, user.id, is_admin)
                pending_qs = list(
                    models.Request.objects.filter(
                        activation_plan_id=plan.id,
                        tenant_id=plan.tenant_id,
                        deleted_at__isnull=True,
                        status__slug="pending",
                    ).select_related("request_type", "timezone", "location", "state")
                )
                if not pending_qs:
                    return plan, 0

                approved_req_status = (
                    models.RequestStatus.objects.filter(
                        tenant_id=plan.tenant_id, slug="approved"
                    ).first()
                    or models.RequestStatus.objects.filter(
                        slug="approved"
                    ).first()
                )
                if approved_req_status is None:
                    raise GraphQLError("Approved request status is not configured.")
                approved_ev_status = (
                    models.EventStatus.objects.filter(
                        tenant_id=plan.tenant_id, slug="approved"
                    ).first()
                    or models.EventStatus.objects.filter(
                        slug="approved"
                    ).first()
                )

                approved_count = 0
                for req in pending_qs:
                    drop_only = _is_drop_only_request(req)
                    req.status = approved_req_status
                    req.approved_by = user
                    req.reviewed = True
                    update_fields = [
                        "status",
                        "approved_by",
                        "reviewed",
                        "updated_at",
                    ]
                    if drop_only:
                        req.scheduling_status = (
                            models.SchedulingStatus.ALREADY_SCHEDULED
                        )
                        update_fields.append("scheduling_status")
                    req.save(update_fields=update_fields)
                    if (
                        not drop_only
                        and approved_ev_status is not None
                        and not models.Event.objects.filter(request_id=req.id).exists()
                    ):
                        ev_type_id = _resolve_event_type_id(
                            tenant_id=plan.tenant_id,
                            request_type=req.request_type,
                            explicit_event_type_id=None,
                        )
                        if ev_type_id is not None:
                            models.Event.objects.create(
                                tenant_id=plan.tenant_id,
                                request=req,
                                event_type_id=ev_type_id,
                                status=approved_ev_status,
                                timezone_id=req.timezone_id,
                                name=req.name,
                                date=req.date or req.start_time or dj_tz.now(),
                                start_time=req.start_time or req.date,
                                end_time=req.end_time,
                                address=req.address,
                                notes=req.notes or "",
                                coordinates=req.coordinates or None,
                                retailer_id=req.retailer_id,
                                location_id=req.location_id,
                                state_id=req.state_id,
                                created_by=user,
                            )
                    approved_count += 1

                if plan.stage == "proposed":
                    plan.stage = "active"
                plan.updated_by = user
                plan.save(update_fields=["stage", "updated_by", "updated_at"])
                bump_tenant_report_cache(plan.tenant_id)
                return plan, approved_count

            plan, count = await sync_to_async(_approve_all, thread_sensitive=True)()
            serialized = await sync_to_async(_serialize_plan)(
                plan, approved_only=not is_admin, include_internal_labor=is_admin
            )
            return build_mutation_response(
                ApprovePlanPendingRequestsResponse,
                success=True,
                message=(
                    f"Approved {count} pending activation{'s' if count != 1 else ''}."
                    if count
                    else "No pending activations on this plan."
                ),
                input_obj=input,
                approved_count=count,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ApprovePlanPendingRequestsResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ApprovePlanPendingRequestsResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
