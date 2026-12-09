"""Which gigs a brand's job board lists, and how they read publicly.

A gig is either:
1. An upcoming Event whose Request came from a live field marketing plan, OR
2. An upcoming Retail Sampling (or other non-plan) Event with an open posted
   ``jobs.Job`` or an explicit ``JobBoardGig`` override.

Admin overrides (open shifts, listed, public notes) live on ``JobBoardGig``.
Backup waitlist entries for full gigs live in ``WorkspaceAuditLog`` under
``category="jobboard_waitlist"`` (zero migrations).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from ambassadors.checkin_web import _brand_payload
from ambassadors.models import AmbassadorEvent
from events.event_confirmations import training_url_for
from events.field_marketing import MARKET_TIMEZONES, MARKETS, SAMPLING_LABELS
from events.managers import EventManager
from events.market import market_for
from events.models import Event, FieldMarketingEvent
from jobboard.config import JobBoardConfig, job_board_config_for
from jobboard.models import JobBoard, JobBoardGig
from jobs.models import Job
from utils.tz import resolve_zoneinfo

STAFFING_EMAIL = "staffing@igniteproductions.co"
WAITLIST_CATEGORY = "jobboard_waitlist"

DEAD_STATUS_SLUGS = {"cancelled", "canceled", "declined", "rejected"}
APPROVED_REQUEST_SLUGS = EventManager.APPROVED_REQUEST_STATUS_SLUGS

GIG_TYPE_LABELS = {
    FieldMarketingEvent.ACTIVITY_EVENT_ACTIVATION: "Event Activation",
    FieldMarketingEvent.ACTIVITY_SPONSORSHIP: "Event Activation",
    FieldMarketingEvent.ACTIVITY_GUERILLA: "Guerilla",
    FieldMarketingEvent.ACTIVITY_FULL_CAN: "Guerilla",
    FieldMarketingEvent.ACTIVITY_POUR: "Guerilla",
    FieldMarketingEvent.ACTIVITY_PRODUCT_SEEDING: "Product Seeding",
    FieldMarketingEvent.ACTIVITY_RETAIL_SUPPORT: "Retail Support",
    FieldMarketingEvent.ACTIVITY_SALES_SUPPORT: "Sales Support",
}

MARKET_LABELS = {key: label for key, label, *_ in MARKETS}

_BA_COUNT_RE = re.compile(r"BA count:\s*(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class _RetailSamplingPlanStub:
    """Safe stand-in for ``Gig.plan`` on non-plan Retail Sampling events so
    external readers like ``jobboard.mail`` never hit ``AttributeError``."""

    request: Any = None
    sampling_format: str = ""
    activity: str = ""
    name: str = ""
    market: str = ""
    address: str = ""
    sku_names: tuple[str, ...] = ()
    days: int = 1
    ambassador_count: int = 0
    is_synthetic: bool = True

    def __bool__(self) -> bool:
        return False


# ── Pay rate helpers ──────────────────────────────────────────────────


def _to_positive_decimal(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        val = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not val.is_finite() or val <= 0:
        return None
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def resolve_hourly_rate(
    event: Event,
    *,
    job: Job | None = None,
    default_hourly_rate: Decimal | None = None,
) -> Decimal | None:
    """Resolve hourly pay rate from Job.hourly_rate -> Job.rate -> EventType -> tenant default."""
    if job is not None:
        direct = _to_positive_decimal(getattr(job, "hourly_rate", None))
        if direct is not None:
            return direct
        rate_obj = getattr(job, "rate", None)
        if rate_obj is not None:
            rate_type_name = (
                getattr(getattr(rate_obj, "rate_type", None), "name", None) or ""
            ).lower()
            if not rate_type_name or "hour" in rate_type_name:
                from_rate = _to_positive_decimal(getattr(rate_obj, "amount", None))
                if from_rate is not None:
                    return from_rate

    et_rate = _to_positive_decimal(
        getattr(getattr(event, "event_type", None), "hourly_rate", None)
    )
    if et_rate is not None:
        return et_rate

    return _to_positive_decimal(default_hourly_rate)


def resolve_duration_hours(
    starts_at: datetime | None,
    ends_at: datetime | None,
    *,
    job: Job | None = None,
) -> Decimal | None:
    if job is not None:
        total_hours = _to_positive_decimal(getattr(job, "total_hours", None))
        if total_hours is not None:
            return total_hours
    if starts_at is not None and ends_at is not None and ends_at > starts_at:
        seconds = Decimal(str((ends_at - starts_at).total_seconds()))
        hours = (seconds / Decimal("3600")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if hours > 0:
            return hours
    return None


def compute_estimated_payout(
    hourly_rate: Decimal | None, duration_hours: Decimal | None
) -> Decimal | None:
    if hourly_rate is None or duration_hours is None:
        return None
    if hourly_rate <= 0 or duration_hours <= 0:
        return None
    return (hourly_rate * duration_hours).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


# ── Waitlist helpers ──────────────────────────────────────────────────


def waitlist_queryset(tenant_id: int, event_uuids: list[str] | None = None):
    from pilot.models import WorkspaceAuditLog

    qs = WorkspaceAuditLog.objects.filter(
        tenant_id=tenant_id,
        category=WAITLIST_CATEGORY,
        action="joined",
    ).order_by("created_at", "id")
    if event_uuids is not None:
        qs = qs.filter(target_id__in=list(event_uuids))
    return qs


def waitlist_entries_for_events(
    tenant_id: int, event_uuids: list[str] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Return ordered, phone-deduplicated waitlist entries keyed by ``gig_uuid``."""
    if not tenant_id:
        return {}
    if event_uuids is not None and not event_uuids:
        return {}
    rows = waitlist_queryset(tenant_id, event_uuids=event_uuids).values_list(
        "uuid", "target_id", "metadata", "created_at"
    )
    by_gig: dict[str, list[dict[str, Any]]] = {}
    seen_phone: dict[str, set[str]] = {}
    for log_uuid, target_id, metadata, created_at in rows:
        meta = metadata if isinstance(metadata, dict) else {}
        gig_uuid = str(meta.get("gig_uuid") or target_id or "").strip()
        phone = str(meta.get("phone") or "").strip()
        if not gig_uuid:
            continue
        dedupe_key = phone or str(meta.get("email") or "").strip().lower() or str(log_uuid)
        seen = seen_phone.setdefault(gig_uuid, set())
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        by_gig.setdefault(gig_uuid, []).append(
            {
                "id": str(log_uuid),
                "gig_uuid": gig_uuid,
                "event_id": meta.get("event_id"),
                "ambassador_id": meta.get("ambassador_id"),
                "name": str(meta.get("name") or "").strip(),
                "phone": phone,
                "email": str(meta.get("email") or "").strip().lower(),
                "note": str(meta.get("note") or "").strip(),
                "joined_at": str(
                    meta.get("joined_at")
                    or (created_at.isoformat() if created_at else "")
                ),
            }
        )
    return by_gig


def waitlist_counts_by_uuid(tenant_id: int, event_uuids: list[str]) -> dict[str, int]:
    entries = waitlist_entries_for_events(tenant_id, event_uuids=event_uuids)
    return {gid: len(items) for gid, items in entries.items()}


def waitlist_candidates_for_event(event: Event) -> list[dict[str, Any]]:
    """Ordered backup waitlist candidates for one Event (for ops & staffing cascade)."""
    if event is None or not getattr(event, "tenant_id", None) or not getattr(event, "uuid", None):
        return []
    gig_uuid = str(event.uuid)
    return waitlist_entries_for_events(int(event.tenant_id), event_uuids=[gig_uuid]).get(
        gig_uuid, []
    )


# ── Gigs ──────────────────────────────────────────────────────────────


@dataclass
class Gig:
    event: Event
    plan: FieldMarketingEvent | _RetailSamplingPlanStub | None
    override: JobBoardGig | None
    booked: int
    job: Job | None = None
    waitlist_count: int = 0
    default_hourly_rate: Decimal | None = None

    @property
    def has_plan(self) -> bool:
        return self.plan is not None and not getattr(self.plan, "is_synthetic", False)

    @property
    def shift_kind(self) -> str:
        return "plan" if self.has_plan else "retail_sampling"

    @property
    def open_shifts(self) -> int:
        if self.override is not None:
            return self.override.open_shifts
        if self.has_plan:
            return default_open_shifts(self.plan)
        return default_open_shifts_for_event(self.event, job=self.job)

    @property
    def listed(self) -> bool:
        return self.override.listed if self.override is not None else True

    @property
    def spots_left(self) -> int:
        return max(self.open_shifts - self.booked, 0)

    @property
    def on_board(self) -> bool:
        return self.listed and self.open_shifts > 0

    @property
    def zone(self) -> ZoneInfo:
        return gig_zone(self.event, self.plan if self.has_plan else None)

    @property
    def starts_at(self) -> datetime:
        return self.event.start_time or self.event.date

    @property
    def ends_at(self) -> datetime | None:
        end = self.event.end_time
        if end and self.starts_at and end > self.starts_at:
            return end
        return None

    @property
    def type_label(self) -> str:
        if self.has_plan:
            return GIG_TYPE_LABELS.get(self.plan.activity, "Event Activation")
        et_name = (
            getattr(getattr(self.event, "event_type", None), "name", None) or ""
        ).strip()
        return et_name or "Retail Sampling"

    @property
    def venue(self) -> str:
        if self.has_plan:
            return (self.plan.name or self.event.name or "").strip()
        retailer_name = (
            getattr(getattr(self.event, "retailer", None), "name", None)
            or getattr(getattr(getattr(self.event, "request", None), "retailer", None), "name", None)
            or ""
        ).strip()
        return (self.event.name or retailer_name or "").strip()

    @property
    def area(self) -> str:
        """City, ST from the event's address, else the plan's market name."""
        label = market_for(self.event).label
        if self.has_plan:
            label = label or market_for(self.plan).label
            return label or MARKET_LABELS.get(self.plan.market, "")
        if label:
            return label
        state_code = (
            getattr(getattr(self.event, "state", None), "code", None) or ""
        ).strip().upper()
        return state_code

    @property
    def skus(self) -> list[str]:
        if self.has_plan:
            return [s for s in (self.plan.sku_names or []) if str(s).strip()]
        return []

    @property
    def public_notes(self) -> str:
        return (self.override.public_notes or "").strip() if self.override is not None else ""

    @property
    def hourly_rate(self) -> Decimal | None:
        return resolve_hourly_rate(
            self.event,
            job=self.job,
            default_hourly_rate=self.default_hourly_rate,
        )

    @property
    def duration_hours(self) -> Decimal | None:
        return resolve_duration_hours(self.starts_at, self.ends_at, job=self.job)

    @property
    def estimated_payout(self) -> Decimal | None:
        return compute_estimated_payout(self.hourly_rate, self.duration_hours)


def default_open_shifts_for_event(event: Event, *, job: Job | None = None) -> int:
    needed = getattr(job, "needed_ambassadors", None) if job is not None else None
    if needed and int(needed) > 0:
        return int(needed)
    req = getattr(event, "request", None)
    notes = getattr(req, "notes", None) or ""
    match = _BA_COUNT_RE.search(notes)
    if match and int(match.group(1)) > 0:
        return int(match.group(1))
    return 1


def default_open_shifts(
    plan: FieldMarketingEvent | _RetailSamplingPlanStub | None,
    *,
    event: Event | None = None,
    job: Job | None = None,
) -> int:
    if plan is not None and not getattr(plan, "is_synthetic", False):
        if plan.ambassador_count and plan.ambassador_count > 0:
            return int(plan.ambassador_count)
        notes = getattr(plan.request, "notes", None) or ""
        match = _BA_COUNT_RE.search(notes)
        if match and int(match.group(1)) > 0:
            return int(match.group(1))
        return 1
    if event is not None:
        return default_open_shifts_for_event(event, job=job)
    return 1


def gig_zone(
    event: Event, plan: FieldMarketingEvent | _RetailSamplingPlanStub | None = None
) -> ZoneInfo:
    if plan is not None and not getattr(plan, "is_synthetic", False):
        market_zone = MARKET_TIMEZONES.get((plan.market or "").strip().lower())
        if market_zone:
            return ZoneInfo(market_zone)
    return resolve_zoneinfo(event.timezone) or ZoneInfo("America/New_York")


def _live_plans(tenant) -> dict[int, FieldMarketingEvent]:
    plans = (
        FieldMarketingEvent.objects.filter(
            tenant=tenant,
            deleted_at__isnull=True,
            request__isnull=False,
            request__deleted_at__isnull=True,
        )
        .select_related("request", "request__status")
        .order_by("id")
    )
    by_request: dict[int, FieldMarketingEvent] = {}
    for plan in plans:
        status = getattr(plan.request.status, "slug", None) or ""
        if status.lower() in DEAD_STATUS_SLUGS:
            continue
        by_request.setdefault(plan.request_id, plan)
    return by_request


def _gigs_events_queryset(
    tenant,
    *,
    now: datetime,
    plan_request_ids: list[int],
    event_ids=None,
):
    """Unified upcoming events queryset: FieldMarketingEvent plans + open Retail Sampling shifts."""
    has_posted_job = Exists(
        Job.objects.filter(
            event_id=OuterRef("pk"),
            tenant=tenant,
            deleted_at__isnull=True,
            closed=False,
            lifecycle_status=Job.STATUS_POSTED,
        )
    )
    has_board_override = Exists(
        JobBoardGig.objects.filter(
            event_id=OuterRef("pk"),
            tenant=tenant,
        )
    )
    eligibility = has_posted_job | has_board_override
    if plan_request_ids:
        eligibility = Q(request_id__in=plan_request_ids) | eligibility

    events = (
        Event.objects.filter(tenant=tenant, co_activation_host__isnull=True)
        .filter(Q(start_time__gt=now) | Q(start_time__isnull=True, date__gt=now))
        .filter(eligibility)
        .exclude(status__slug__in=DEAD_STATUS_SLUGS)
        .exclude(request__deleted_at__isnull=False)
        .select_related(
            "timezone",
            "state",
            "location",
            "status",
            "event_type",
            "retailer",
            "request",
            "request__retailer",
        )
    )
    if event_ids is not None:
        events = events.filter(id__in=list(event_ids))
    return events


def list_gigs(tenant, *, now: datetime | None = None, event_ids=None) -> list[Gig]:
    """Every upcoming plan gig and open Retail Sampling gig for the brand, by start time."""
    now = now or timezone.now()
    plans = _live_plans(tenant)
    events = list(
        _gigs_events_queryset(
            tenant,
            now=now,
            plan_request_ids=list(plans),
            event_ids=event_ids,
        )
    )
    if not events:
        return []
    ids = [e.id for e in events]
    uuids = [str(e.uuid) for e in events if getattr(e, "uuid", None)]

    overrides = {g.event_id: g for g in JobBoardGig.objects.filter(event_id__in=ids)}
    booked = dict(
        AmbassadorEvent.objects.filter(event_id__in=ids, is_approved=True)
        .values("event_id")
        .annotate(n=Count("id"))
        .values_list("event_id", "n")
    )
    jobs_by_event: dict[int, Job] = {}
    for job in (
        Job.objects.filter(event_id__in=ids, deleted_at__isnull=True)
        .select_related("rate", "rate__rate_type")
        .order_by("event_id", "id")
    ):
        existing = jobs_by_event.get(job.event_id)
        if existing is None or (
            existing.lifecycle_status != Job.STATUS_POSTED
            and job.lifecycle_status == Job.STATUS_POSTED
        ):
            jobs_by_event[job.event_id] = job

    waitlist_counts = waitlist_counts_by_uuid(tenant.id, uuids)
    config = job_board_config_for(tenant)
    default_rate = config.default_hourly_rate if config is not None else None

    gigs: list[Gig] = []
    for e in events:
        plan = plans.get(e.request_id)
        if plan is None:
            plan = _RetailSamplingPlanStub(request=getattr(e, "request", None))
        gigs.append(
            Gig(
                event=e,
                plan=plan,
                override=overrides.get(e.id),
                booked=booked.get(e.id, 0),
                job=jobs_by_event.get(e.id),
                waitlist_count=waitlist_counts.get(str(e.uuid), 0),
                default_hourly_rate=default_rate,
            )
        )
    gigs.sort(key=lambda g: (g.starts_at, g.event.id))
    return gigs


def pending_plans(tenant, *, now: datetime | None = None) -> list[FieldMarketingEvent]:
    """Upcoming plans sent to Ignite whose request has no event yet.

    Approving a request creates its event, so most of these are still
    pending; ``waiting_reason`` says which step is actually missing.
    """
    now = now or timezone.now()
    plans = _live_plans(tenant)
    with_events = set(
        Event.objects.filter(tenant=tenant, request_id__in=list(plans)).values_list(
            "request_id", flat=True
        )
    )
    today = timezone.localdate(now)
    return [
        p
        for rid, p in plans.items()
        if rid not in with_events and (p.starts_on is None or p.starts_on >= today)
    ]


@dataclass(frozen=True)
class WaitingReason:
    code: str
    label: str
    action: str | None


def waiting_reason(plan: FieldMarketingEvent) -> WaitingReason:
    """Why an upcoming plan's request isn't on the board, and the fix, if any."""
    status = plan.request.status
    slug = (getattr(status, "slug", None) or "").lower()
    name = getattr(status, "name", None) or slug or "no status"
    if status is None:
        return WaitingReason("no_status", "No status: never reached Approvals", "Approve & post")
    if slug in APPROVED_REQUEST_SLUGS:
        return WaitingReason("no_event", "Approved, but its event was never created", "Post to board")
    if slug == "pending":
        return WaitingReason("pending", "Pending: not approved yet", "Approve & post")
    if slug == "queue":
        return WaitingReason("queue", "In Queue for Ignite: not approved yet", "Approve & post")
    return WaitingReason("other", f"Request is {name}", None)


# ── Labels ────────────────────────────────────────────────────────────


def _clock(dt: datetime) -> str:
    return dt.strftime("%-I:%M %p")


def date_label(gig: Gig) -> str:
    start = gig.starts_at.astimezone(gig.zone)
    label = start.strftime("%a, %b %-d")
    days = int(gig.plan.days or 1) if gig.has_plan else 1
    if days > 1:
        last = start + timedelta(days=days - 1)
        label = f"{label} – {last.strftime('%a, %b %-d')}"
    return label


def time_label(gig: Gig) -> str:
    if gig.event.start_time is None:
        return "Time TBD"
    start = gig.starts_at.astimezone(gig.zone)
    end = gig.ends_at.astimezone(gig.zone) if gig.ends_at else None
    tz = start.strftime("%Z")
    if end is None:
        return f"{_clock(start)} {tz}".strip()
    return f"{_clock(start)} – {_clock(end)} {tz}".strip()


def public_gig(gig: Gig) -> dict:
    """What anyone with the link may see: city, venue, times, pay, and the admin's
    public notes. Never the street address, applicant PII, or plan/request notes."""
    rate = gig.hourly_rate
    hours = gig.duration_hours
    payout = gig.estimated_payout
    return {
        "id": str(gig.event.uuid),
        "startsAt": gig.starts_at.isoformat(),
        "dateLabel": date_label(gig),
        "timeLabel": time_label(gig),
        "market": gig.area,
        "venue": gig.venue,
        "typeLabel": gig.type_label,
        "shiftKind": gig.shift_kind,
        "sampling": (
            SAMPLING_LABELS.get(gig.plan.sampling_format or "", "")
            if gig.has_plan
            else ""
        ),
        "skus": gig.skus,
        "brief": gig.public_notes,
        "openShifts": gig.open_shifts,
        "spotsLeft": gig.spots_left,
        "full": gig.spots_left <= 0,
        "hourlyRate": float(rate) if rate is not None else None,
        "durationHours": float(hours) if hours is not None else None,
        "estimatedPayout": float(payout) if payout is not None else None,
        "waitlistCount": int(gig.waitlist_count),
    }


# ── Board ─────────────────────────────────────────────────────────────


def board_for_tenant(tenant, *, allow_generic: bool = False) -> JobBoard | None:
    if job_board_config_for(tenant, allow_generic=allow_generic) is None:
        return None
    board, _ = JobBoard.objects.get_or_create(tenant=tenant)
    return board


def board_for_token(token: str) -> tuple[JobBoard, JobBoardConfig] | None:
    token = (token or "").strip()
    if not token:
        return None
    board = JobBoard.objects.select_related("tenant").filter(token=token).first()
    if board is None:
        return None
    config = job_board_config_for(board.tenant)
    if config is None:
        return None
    return board, config


def public_board_payload(board: JobBoard, config: JobBoardConfig, *, now=None) -> dict:
    from academy.models import TrainingQuizQuestion
    from academy.readiness import (
        active_hub_for_tenant,
        credential_label,
        normalize_required_credentials,
        public_training_url_for_code,
    )

    gigs = [g for g in list_gigs(board.tenant, now=now) if g.on_board]
    markets = sorted({g.area for g in gigs if g.area})
    hub = active_hub_for_tenant(board.tenant_id)
    training_hub = None
    if hub is not None:
        req_creds = normalize_required_credentials(getattr(hub, "required_credentials", []))
        has_quiz = TrainingQuizQuestion.objects.filter(
            hub_id=hub.id, is_active=True
        ).exists()
        training_hub = {
            "code": hub.code,
            "url": public_training_url_for_code(hub.code),
            "title": hub.title or "",
            "hasQuiz": has_quiz,
            "enforcementMode": hub.enforcement_mode,
            "requiredCredentials": [
                {"docType": c, "label": credential_label(c)} for c in req_creds
            ],
        }
    brand_info = {
        **_brand_payload(board.tenant),
        "label": config.brand_label,
        "tagline": config.tagline
        or f"Pick up upcoming {config.brand_label} brand ambassador shifts with Ignite.",
        "trainingUrl": config.training_url or training_url_for(board.tenant),
    }
    return {
        "brand": brand_info,
        "gigs": [public_gig(g) for g in gigs],
        "markets": markets,
        "contactEmail": STAFFING_EMAIL,
        "trainingHub": training_hub,
    }
