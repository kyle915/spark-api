from __future__ import annotations

from collections import defaultdict
from datetime import date as _date

import strawberry
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from strawberry.relay import to_base64

from billing import models, queries
from billing.mutations import (
    BillingMutations,
    _EXCLUDED_EVENT_STATUS_SLUGS,
    _match_provider_agreement,
)
from billing.rate_cards import RateCardMutations, RateCardQueries
from utils.db import run_offthread
from utils.graphql.permissions import IsSparkAdminAccess

_COMPLETED_EVENT_STATUS_SLUGS = ("completed", "done", "finished")


@strawberry.type
class UnbilledRevenueTenantRow:
    tenant_id: str
    tenant_name: str
    unbilled_events_count: int = 0
    estimated_revenue: float = 0.0
    earliest_date: str | None = None
    latest_date: str | None = None


@strawberry.type
class UnbilledRevenueRollup:
    start_date: str
    end_date: str
    rows: list[UnbilledRevenueTenantRow] = strawberry.field(default_factory=list)
    total_unbilled_events: int = 0
    total_estimated_revenue: float = 0.0


def unbilled_events_queryset(start_date: _date, end_date: _date, *, now=None):
    """Agency-wide completed events (approved recap, completed shift, or
    completed status) in ``[start_date, end_date]`` not yet linked to a
    non-void, non-deleted ``InvoiceLineItem``.

    Uses ``Exists(...)`` subqueries (never multi-table reverse joins +
    ``.distinct()``) to stay PostgreSQL-safe and avoid cartesian fan-out.
    """
    from ambassadors.models import AmbassadorEvent, Attendance
    from events.models import Event
    from recaps.models import CustomRecap, Recap
    from tenants.models import ARCHIVED_NAME_PREFIX

    now = now or timezone.now()

    has_approved_custom_recap = Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"),
            approved=True,
            archived_at__isnull=True,
        )
    )
    has_approved_legacy_recap = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"),
            approved=True,
            archived_at__isnull=True,
        )
    )
    has_clock_out = Exists(
        Attendance.objects.filter(
            event_id=OuterRef("pk"),
            source__name="clock_out",
        )
    )
    has_approved_roster = Exists(
        AmbassadorEvent.objects.filter(
            event_id=OuterRef("pk"),
            is_approved=True,
        )
    )
    already_billed = Exists(
        models.InvoiceLineItem.objects.filter(
            event_id=OuterRef("pk"),
            invoice__deleted_at__isnull=True,
        ).exclude(invoice__status=models.Invoice.STATUS_VOID)
    )

    return (
        Event.objects.filter(
            date__date__gte=start_date,
            date__date__lte=end_date,
            tenant__isnull=False,
        )
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .exclude(status__slug__in=_EXCLUDED_EVENT_STATUS_SLUGS)
        .exclude(request__status__slug__in=_EXCLUDED_EVENT_STATUS_SLUGS)
        .exclude(tenant__name__istartswith=ARCHIVED_NAME_PREFIX)
        .filter(
            Q(status__slug__in=_COMPLETED_EVENT_STATUS_SLUGS)
            | has_approved_custom_recap
            | has_approved_legacy_recap
            | has_clock_out
            | (Q(end_time__lt=now) & has_approved_roster)
        )
        .filter(~already_billed)
        .select_related("tenant")
        .only(
            "id",
            "tenant_id",
            "tenant__name",
            "event_type_id",
            "date",
            "start_time",
            "end_time",
        )
        .order_by("date", "id")
    )


def compute_unbilled_revenue_rollup(
    start_date: _date, end_date: _date, *, now=None
) -> UnbilledRevenueRollup:
    """Compute per-tenant unbilled completed events + estimated revenue."""
    from ambassadors.attendance_hours import clock_facts, scheduled_hours, worked_hours
    from ambassadors.models import AmbassadorEvent
    from events.pnl import estimate_event_billable_revenue
    from pilot.models import ProviderAgreement

    events = list(unbilled_events_queryset(start_date, end_date, now=now)[:5000])
    if not events:
        return UnbilledRevenueRollup(
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            rows=[],
            total_unbilled_events=0,
            total_estimated_revenue=0.0,
        )

    event_ids = [ev.id for ev in events]
    tenant_ids = {ev.tenant_id for ev in events if ev.tenant_id is not None}

    # 1 bulk ProviderAgreement fetch across all tenants in scope.
    agreements_by_tenant: dict[int, list] = defaultdict(list)
    for ag in (
        ProviderAgreement.objects.filter(tenant_id__in=tenant_ids, is_active=True)
        .select_related("provider")
        .order_by("-id")
    ):
        agreements_by_tenant[ag.tenant_id].append(ag)

    # 1 bulk roster + 1 bulk clock_facts fetch for worked hours.
    roster_by_event: dict[int, list[int]] = defaultdict(list)
    for ev_id, amb_id in AmbassadorEvent.objects.filter(
        event_id__in=event_ids, is_approved=True, ambassador_id__isnull=False
    ).values_list("event_id", "ambassador_id"):
        roster_by_event[ev_id].append(amb_id)

    facts = clock_facts(event_ids)

    by_tenant: dict[int, dict] = {}
    for ev in events:
        tid = ev.tenant_id
        ev_date = ev.date.date() if getattr(ev, "date", None) else None
        sched = scheduled_hours(
            getattr(ev, "start_time", None), getattr(ev, "end_time", None)
        )
        amb_ids = roster_by_event.get(ev.id) or []
        hours_total = 0.0
        if amb_ids:
            for aid in amb_ids:
                wh, _est = worked_hours(facts.get((ev.id, aid)), sched)
                if wh is not None:
                    hours_total += wh
        elif sched is not None:
            hours_total = float(sched)

        ag = _match_provider_agreement(
            agreements_by_tenant.get(tid, []),
            event_type_id=getattr(ev, "event_type_id", None),
            ev_date=ev_date,
        )
        est_rev = estimate_event_billable_revenue(ag, hours_total=hours_total) or 0.0

        bucket = by_tenant.setdefault(
            tid,
            {
                "tenant_name": getattr(getattr(ev, "tenant", None), "name", "") or "(unnamed)",
                "count": 0,
                "rev": 0.0,
                "earliest": None,
                "latest": None,
            },
        )
        bucket["count"] += 1
        bucket["rev"] += est_rev
        if ev_date is not None:
            if bucket["earliest"] is None or ev_date < bucket["earliest"]:
                bucket["earliest"] = ev_date
            if bucket["latest"] is None or ev_date > bucket["latest"]:
                bucket["latest"] = ev_date

    rows = [
        UnbilledRevenueTenantRow(
            tenant_id=to_base64("TenantType", tid),
            tenant_name=b["tenant_name"],
            unbilled_events_count=b["count"],
            estimated_revenue=round(b["rev"], 2),
            earliest_date=b["earliest"].isoformat() if b["earliest"] else None,
            latest_date=b["latest"].isoformat() if b["latest"] else None,
        )
        for tid, b in by_tenant.items()
    ]
    rows.sort(
        key=lambda r: (
            -r.estimated_revenue,
            -r.unbilled_events_count,
            r.tenant_name.lower(),
        )
    )
    return UnbilledRevenueRollup(
        start_date=start_date.isoformat(),
        end_date=end_date.isoformat(),
        rows=rows,
        total_unbilled_events=sum(r.unbilled_events_count for r in rows),
        total_estimated_revenue=round(sum(r.estimated_revenue for r in rows), 2),
    )


@strawberry.type
class BillingQueryClient(
    queries.BillingQueries,
    RateCardQueries,
):
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def unbilled_revenue_rollup(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
    ) -> UnbilledRevenueRollup:
        """Agency-wide staff-only rollup of completed unbilled events and
        estimated billable revenue per tenant over ``[startDate, endDate]``."""
        try:
            start = _date.fromisoformat(str(start_date))
            end = _date.fromisoformat(str(end_date))
        except (TypeError, ValueError):
            return UnbilledRevenueRollup(
                start_date=str(start_date),
                end_date=str(end_date),
                rows=[],
                total_unbilled_events=0,
                total_estimated_revenue=0.0,
            )
        if end < start:
            return UnbilledRevenueRollup(
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                rows=[],
                total_unbilled_events=0,
                total_estimated_revenue=0.0,
            )
        return await run_offthread(compute_unbilled_revenue_rollup, start, end)


@strawberry.type
class BillingMutationsClient(
    BillingMutations,
    RateCardMutations,
):
    pass
