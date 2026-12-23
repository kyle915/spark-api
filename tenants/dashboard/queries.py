"""
Dashboard queries for client dashboards.

This module provides GraphQL queries for Event Dashboard and Recap Dashboard data including:
- Event Dashboard filter options
- Event Dashboard with metrics, trends, insights, and recent events
- Recap Dashboard filter options
- Recap Dashboard with metrics, trends, insights, market analysis, and RMM performance

All queries are optimized for performance using database-level aggregations.
"""
import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

import strawberry
from django.db.models import (
    Case,
    Count,
    Exists,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Sum,
    When,
)
from django.db.models.functions import TruncMonth
from django.utils import timezone

from events import models as event_models
from events.distributor_scope import caller_distributor_ids
from recaps.aggregates import aggregate_custom_recap_q, client_counted_q
from recaps.models import ConsumerEngagements, CustomFieldValue, CustomRecap, Recap
from tenants import models as tenant_models
from utils.db import run_offthread
from utils.graphql.ba_privacy import (
    STAFF_TEAM_NAME,
    BaViewer,
    ba_user_hidden,
    resolve_ba_viewer,
    short_ba_name_parts,
    shown_user_name,
    viewer_for,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated
from utils.graphql.validation import clamp_percentage
from . import inputs, types
from .goals_service import build_goals_progress, get_current_values_for_user, get_goals
from .rates import answers, rate, rate_sums
from .services import DashboardQueriesService

logger = logging.getLogger(__name__)


async def _enforce_distributor_dashboard_scope(info, filters, input_cls, allowed_tenant_ids):
    """Pin dashboard filters to assigned distributor IDs for broker/distributor users."""
    from copy import copy
    from events.distributor_scope import user_distributor_ids

    user = getattr(getattr(info.context, "request", None), "user", None)
    tid = None
    if filters and getattr(filters, "tenant_id", None):
        try:
            tid = int(resolve_id_to_int(str(filters.tenant_id)))
        except Exception:  # noqa: BLE001
            tid = None
    if tid is None and allowed_tenant_ids and len(allowed_tenant_ids) == 1:
        tid = next(iter(allowed_tenant_ids))
    dist_ids = await run_offthread(user_distributor_ids, user, tid)
    if not dist_ids:
        return filters

    scoped = copy(filters) if filters is not None else input_cls()
    requested: list[int] = []
    if getattr(scoped, "distributor_id", None):
        try:
            requested.append(int(resolve_id_to_int(str(scoped.distributor_id))))
        except Exception:  # noqa: BLE001
            pass
    for raw in getattr(scoped, "distributor_ids", None) or []:
        try:
            requested.append(int(resolve_id_to_int(str(raw))))
        except Exception:  # noqa: BLE001
            pass
    effective = (
        sorted(set(requested) & set(dist_ids)) if requested else dist_ids
    )
    scoped.distributor_id = None
    scoped.distributor_ids = [strawberry.ID(str(d)) for d in (effective or [-1])]
    return scoped


def _own_filter_rows(rows, user, event_prefix: str = "", tenant_field: str = "tenant_id"):
    """What the filter lists of a brand login are built from: its rows, and the
    ones of these whose distributor it may be shown. A distributor login gets
    its own events, and only its own name."""
    from events.distributor_scope import distributor_rows_q, recap_distributor_q

    events = distributor_rows_q(
        user, lambda ids: recap_distributor_q(ids, event_prefix), tenant_field
    )
    if events is None:
        return rows, rows
    names = distributor_rows_q(
        user,
        lambda ids: Q(**{f"{event_prefix}request__distributor_id__in": ids}),
        tenant_field,
    )
    rows = rows.filter(events)
    return rows, rows.filter(names)


def _narrowed(filters) -> bool:
    """True when the dashboard is filtered below "one brand, one window"
    (RMM, distributor, state or retailer) — the shared per-tenant consumer
    rollup doesn't take those filters, so such views keep their own sum."""
    if not filters:
        return False
    return any(
        getattr(filters, name, None)
        for name in (
            "rmm_asigned_id", "distributor_id", "distributor_ids",
            "state_id", "state_ids", "retailer_id", "retailer_ids",
            "states", "chains",
        )
    )


def _client_recaps(recaps):
    """The ``Recap`` / ``CustomRecap`` rows a brand login counts."""
    from recaps.feedback_themes import _client_visible

    return _client_visible(recaps, "event__", "", None)


def _insights_safe_for_client(insights_model, user) -> bool:
    """False when the text may quote a comment this caller cannot open: a run
    that read recaps which are not approved (or are archived), or any run for
    a distributor login, whose events are only part of it."""
    from events.distributor_scope import is_distributor_scoped_user
    from recaps.feedback_themes import _client_visible
    from recaps.models import ConsumerFeedback

    if is_distributor_scoped_user(user, insights_model.tenant_id):
        return False
    comments = ConsumerFeedback.objects.filter(
        recap__event__tenant_id=insights_model.tenant_id,
        created_at__date__gte=insights_model.from_date,
        created_at__date__lte=insights_model.to_date,
        created_at__lte=insights_model.created_at,
    )
    visible = _client_visible(comments, "recap__event__", "recap__", None).count()
    return insights_model.total_feedback_count <= visible


def _insights_model_to_graphql_sync(
    insights_model, clean: Callable[[str], str] = str
) -> types.Insights:
    """Synchronous builder for GraphQL Insights type from an ORM Insights instance.
    ``clean`` is applied to the written text."""
    priority_order = Case(
        When(priority="high", then=3),
        When(priority="medium", then=2),
        When(priority="low", then=1),
        default=0,
        output_field=IntegerField(),
    )
    reports_list_data = list(
        insights_model.reports.all()
        .annotate(priority_order=priority_order)
        .order_by("-priority_order", "created_at")
    )
    reports_list = [
        types.InsightReport(
            id=strawberry.ID(str(r.id)),
            uuid=str(r.uuid),
            title=clean(r.title),
            content=clean(r.content),
            priority=r.priority,
            createdAt=r.created_at.isoformat(),
        )
        for r in reports_list_data
    ]
    return types.Insights(
        id=strawberry.ID(str(insights_model.id)),
        uuid=str(insights_model.uuid),
        tenantId=strawberry.ID(str(insights_model.tenant.id)),
        fromDate=insights_model.from_date.isoformat(),
        toDate=insights_model.to_date.isoformat(),
        totalFeedbackCount=insights_model.total_feedback_count,
        reports=reports_list,
        createdAt=insights_model.created_at.isoformat(),
    )


async def insights_model_to_graphql(insights_model) -> types.Insights:
    """
    Build GraphQL Insights type from an ORM Insights instance.
    Reused by latest_insights query and generateInsights mutation.
    """
    return await run_offthread(_insights_model_to_graphql_sync, insights_model)



_PACK_SIZE_RE_STR = r"(\d+)\s*-?\s*pack"

# Canonical event_dashboard section names (lowercase). Callers may pass
# camelCase (globalKpis, recentEvents); we normalize before matching.
_EVENT_DASHBOARD_SECTIONS = frozenset({
    "metrics",
    "trends",
    "insights",
    "globalkpis",
    "recentevents",
    "goals",
})


def _normalize_event_dashboard_sections(
    sections: list[str] | None,
) -> frozenset[str] | None:
    """Return requested section names, or None for full (legacy) behavior.

    None/empty input → None (compute everything). Unknown names are ignored.
    """
    if not sections:
        return None
    wanted = frozenset(
        (s or "").strip().lower()
        for s in sections
        if (s or "").strip()
    ) & _EVENT_DASHBOARD_SECTIONS
    return wanted or None


def _empty_event_dashboard_metrics() -> types.EventDashboardMetrics:
    return types.EventDashboardMetrics(
        total_events=0,
        consumers_sampled=0,
        brand_awareness=0.0,
        purchase_intent=0.0,
        comparison_period=None,
        comparison_values=None,
    )


def _empty_monthly_trends() -> types.MonthlyPerformanceTrend:
    return types.MonthlyPerformanceTrend(data_points=[])


def _empty_performance_insights() -> types.PerformanceInsights:
    return types.PerformanceInsights(
        knew_about_brand=0,
        knew_about_brand_percentage=0.0,
        willing_to_purchase=0,
        willing_to_purchase_percentage=0.0,
        best_month=None,
        growth_rate=0.0,
    )


def _empty_global_kpis() -> types.RecapGlobalKPIs:
    return types.RecapGlobalKPIs(
        single_cans_sold=0,
        multi_packs_sold=0,
        pack_cans_equivalent=0,
        products_sold=0,
        by_rmm=[],
    )


def _pack_size_from_label(label: str) -> int:
    """Cans per pack parsed from a sales-field label ("Peach 6-packs
    Sold" → 6). Defaults to 12 when the label doesn't say — the legacy
    Liquid Death assumption the dashboard always made."""
    import re as _re

    m = _re.search(_PACK_SIZE_RE_STR, label or "", _re.IGNORECASE)
    if not m:
        return 12
    try:
        return max(1, int(m.group(1)))
    except ValueError:
        return 12


def _goal_progress_to_graphql(progress_items: list[dict]) -> list[types.GoalProgress]:
    """Map service progress dicts to GraphQL GoalProgress types."""
    return [
        types.GoalProgress(
            name=p["name"],
            target=p["target"],
            current=p["current"],
            percentage_complete=p["percentage_complete"],
        )
        for p in progress_items
    ]


_UNSET_SCOPE = object()


async def _resolve_goals_progress(
    info,
    service,
    filters,
    start_date: date,
    end_date: date,
    *,
    allowed_tenant_ids: set[int] | None | object = _UNSET_SCOPE,
) -> list[types.GoalProgress] | None:
    """
    Resolve goals progress for a target user in the dashboard date range.

    By default, the target user is the authenticated user. When an RMM filter
    (rmm_asigned_id) is provided, and the requester has sufficient permissions
    (client within the same authorized tenant, or spark-admin), the target user
    becomes the filtered RMM so that the "Goals Progress" section matches the
    Event Dashboard RMM filter.

    Enforces ``allowed_tenant_ids`` validation on ``filters.tenant_id`` and
    rejects foreign tenant IDs and foreign ``rmm_asigned_id`` values for
    non-staff callers.
    """
    from .dashboard_scope import DashboardScope

    user = info.context.request.user
    if allowed_tenant_ids is _UNSET_SCOPE:
        try:
            allowed_tenant_ids = await DashboardScope().accessible_tenant_ids(info)
        except Exception:  # noqa: BLE001
            allowed_tenant_ids = set()

    requested_tenant_id = service._resolve_filter_tenant_id(filters)
    if (
        requested_tenant_id is not None
        and allowed_tenant_ids is not None
        and requested_tenant_id not in allowed_tenant_ids
    ):
        return None

    rmm_filter_id = getattr(filters, "rmm_asigned_id", None) if filters else None
    filtered_rmm_id: int | None = None
    if rmm_filter_id is not None:
        try:
            filtered_rmm_id = resolve_id_to_int(rmm_filter_id)
        except (TypeError, ValueError):
            filtered_rmm_id = None

    is_spark_admin = False
    is_client = False
    if filtered_rmm_id is not None and filtered_rmm_id != user.id:
        is_spark_admin = (
            allowed_tenant_ids is None
            or bool(getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
            or (await user.role.is_spark_admin if getattr(user, "role", None) else False)
        )
        is_client = await user.role.is_client if getattr(user, "role", None) else False

    year = getattr(filters, "year", None) if filters else None
    if year is None:
        year = start_date.year

    def _load_progress() -> list[types.GoalProgress] | None:
        if requested_tenant_id is not None:
            resolved_tenant_id = requested_tenant_id
        else:
            resolved_tenant_id = (
                tenant_models.TenantedUser.objects.filter(
                    user=user, is_active=True
                )
                .values_list("tenant_id", flat=True)
                .first()
            )
            if (
                resolved_tenant_id is not None
                and allowed_tenant_ids is not None
                and resolved_tenant_id not in allowed_tenant_ids
            ):
                resolved_tenant_id = next(iter(sorted(allowed_tenant_ids)), None)
        if resolved_tenant_id is None:
            return None

        target_user_id = user.id
        if filtered_rmm_id is not None and filtered_rmm_id != user.id:
            if is_spark_admin:
                target_user_id = filtered_rmm_id
            elif is_client:
                rmm_in_tenant = (
                    tenant_models.TenantedUser.objects.filter(
                        tenant_id=resolved_tenant_id,
                        user_id=filtered_rmm_id,
                        is_active=True,
                    ).exists()
                    or event_models.Event.objects.filter(
                        tenant_id=resolved_tenant_id,
                        rmm_asigned_id=filtered_rmm_id,
                    ).exists()
                )
                if not rmm_in_tenant:
                    return None
                target_user_id = filtered_rmm_id

        goal_model = get_goals(resolved_tenant_id, target_user_id, year)
        if goal_model is None:
            return None

        current_vals = get_current_values_for_user(
            resolved_tenant_id, target_user_id, start_date, end_date
        )
        progress_items = build_goals_progress(goal_model, current_vals)
        return _goal_progress_to_graphql(progress_items) if progress_items else None

    return await run_offthread(_load_progress)


def _manager_names(user_ids, *, staff: bool) -> dict[int, str]:
    """``{user id: name}`` of field managers, ordered by name. Only Ignite
    staff read a staff member's full name or email."""
    viewer = viewer_for(staff=staff)
    managers = tenant_models.User.objects.filter(pk__in=user_ids).order_by(
        "first_name", "last_name", "email"
    )
    return {
        user.pk: shown_user_name(viewer, user) or STAFF_TEAM_NAME for user in managers
    }


def _goal_model_to_graphql(
    goal_model, viewer: BaViewer, current: dict | None = None
) -> types.Goal:
    """Build Goal GraphQL type from ORM Goal and optional current values dict.

    An ambassador's or a staff member's goal shows ``viewer`` a short name and
    no email, unless the viewer is Ignite staff or that person."""
    goal_user = goal_model.user
    first_name, last_name = goal_user.first_name, goal_user.last_name
    email = goal_user.email
    if not viewer.sees_all and ba_user_hidden.hides(viewer, goal_user):
        first_name, last_name = short_ba_name_parts(first_name, last_name)
        email = ""
    return types.Goal(
        id=strawberry.ID(str(goal_model.id)),
        uuid=str(goal_model.uuid),
        tenant_id=strawberry.ID(str(goal_model.tenant_id)),
        user=types.GoalUser(
            id=strawberry.ID(str(goal_user.id)),
            uuid=str(goal_user.uuid),
            email=email,
            first_name=first_name,
            last_name=last_name,
        ),
        user_id=strawberry.ID(str(goal_model.user_id)),
        year=goal_model.year,
        event_target_goal=goal_model.event_target_goal,
        consumer_sampling_goal=goal_model.consumer_sampling_goal,
        brand_awareness_goal=goal_model.brand_awareness_goal,
        purchase_intent_goal=goal_model.purchase_intent_goal,
        female_participation_goal=goal_model.female_participation_goal,
        first_time_buyers_goal=goal_model.first_time_buyers_goal,
        current_events_count=current.get("current_events_count") if current else None,
        current_consumer_sampling=current.get("current_consumer_sampling") if current else None,
        current_brand_awareness=current.get("current_brand_awareness") if current else None,
        current_purchase_intent=current.get("current_purchase_intent") if current else None,
        current_first_time_buyers=current.get("current_first_time_buyers") if current else None,
        current_female_participation=current.get("current_female_participation") if current else None,
    )


def _empty_custom_sums() -> dict:
    return {
        "consumers": 0,
        "brand": 0,
        "willing": 0,
        "cans": 0,
        "packs": 0,
        "sampled_total": 0,
        "pack_cans": 0,
        # The two sides of each rate: answers and consumers sampled, only from
        # recaps that recorded both. A recorded 0 counts.
        "brand_in_base": 0,
        "brand_base": 0,
        "willing_in_base": 0,
        "willing_base": 0,
        "products_sold": 0,
        "by_month": {},
        "by_event": {},
    }


def _sum_custom_recap_metrics_for_events(
    events_qs,
    visible_q: Q,
    *,
    include_monthly: bool = False,
    include_by_event: bool = False,
) -> dict:
    """Fold custom-recap CustomFieldValue metrics for ``events_qs`` in one pass.

    Reuses the shared matchers (``parse_count``, ``metric_mapping``,
    ``_sold_units_from_fields``, ``_consumers_sampled_from_fields``) so the
    Event Dashboard hero, period comparison, monthly trend, and recent-events
    timeline all see the same numbers as Program KPIs and the recap list.
    """
    from recaps import metric_mapping
    from recaps.numbers import parse_count
    from recaps.types import (
        _consumers_sampled_from_fields,
        _is_giveaway_name,
        _sold_units_from_fields,
    )

    sums = _empty_custom_sums()

    cfv_qs = CustomFieldValue.objects.filter(
        visible_q,
        custom_recap__event__in=events_qs,
        custom_recap__exclude_from_aggregates=False,
    )
    if include_monthly:
        from recaps.tenant_overview import _event_date_expr

        cfv_qs = cfv_qs.annotate(
            _evtdate=_event_date_expr("custom_recap__event__")
        )
        rows = list(
            cfv_qs.values_list(
                "custom_recap_id",
                "custom_field_id",
                "custom_field__name",
                "value",
                "custom_recap__event_id",
                "_evtdate",
            )
        )
    elif include_by_event:
        rows = list(
            cfv_qs.values_list(
                "custom_recap_id",
                "custom_field_id",
                "custom_field__name",
                "value",
                "custom_recap__event_id",
            )
        )
    else:
        rows = list(
            cfv_qs.values_list(
                "custom_recap_id",
                "custom_field_id",
                "custom_field__name",
                "value",
            )
        )

    if not rows:
        return sums

    confirmed = metric_mapping.confirmed_metrics(field_ids={row[1] for row in rows})
    by_recap: dict[int, list[tuple[object, str | None]]] = {}
    recap_event: dict[int, int] = {}
    recap_month: dict[int, str] = {}
    # Only recaps that recorded an answer are in these, a recorded 0 included.
    recap_brand: dict[int, int] = {}
    recap_willing: dict[int, int] = {}

    for row in rows:
        recap_id, field_id, name, value = row[0], row[1], row[2], row[3]
        if include_monthly:
            ev_id, evtdate = row[4], row[5]
            if ev_id is not None:
                recap_event[recap_id] = int(ev_id)
            if evtdate is not None and recap_id not in recap_month:
                recap_month[recap_id] = evtdate.strftime("%Y-%m")
        elif include_by_event:
            ev_id = row[4]
            if ev_id is not None:
                recap_event[recap_id] = int(ev_id)

        name = metric_mapping.tag_name(name, field_id, confirmed)
        by_recap.setdefault(recap_id, []).append((name, value))
        low = (name or "").lower()
        num = parse_count(value)
        if num is None:
            continue
        decided = metric_mapping.confirmed_metric_of(name)
        if decided is not None:
            if decided == metric_mapping.BRAND_AWARE:
                recap_brand[recap_id] = recap_brand.get(recap_id, 0) + num
            elif decided == metric_mapping.WILLING_TO_BUY:
                recap_willing[recap_id] = recap_willing.get(recap_id, 0) + num
            elif decided == metric_mapping.UNITS_SOLD_SINGLE:
                sums["cans"] += num
            elif decided == metric_mapping.UNITS_SOLD_PACK:
                sums["packs"] += num
                sums["pack_cans"] += num * (
                    name.pack_size or _pack_size_from_label(low)
                )
            continue
        if "knew about" in low:
            recap_brand[recap_id] = recap_brand.get(recap_id, 0) + num
        elif "willing to purchase" in low and "not" not in low:
            recap_willing[recap_id] = recap_willing.get(recap_id, 0) + num
        elif _is_giveaway_name(name):
            pass  # cans handed out free are not sold
        elif "single can" in low:
            sums["cans"] += num
        elif "pack" in low:
            sums["packs"] += num
            sums["pack_cans"] += num * _pack_size_from_label(low)

    sums["brand"] = sum(recap_brand.values())
    sums["willing"] = sum(recap_willing.values())
    by_month = sums["by_month"]
    by_event = sums["by_event"]
    for recap_id, pairs in by_recap.items():
        sold = _sold_units_from_fields(pairs)
        if sold is not None:
            sums["products_sold"] += sold
        cs = _consumers_sampled_from_fields(pairs)
        aware = recap_brand.get(recap_id)
        willing = recap_willing.get(recap_id)
        if cs is not None:
            sums["consumers"] += cs
            if aware is not None:
                sums["brand_in_base"] += aware
                sums["brand_base"] += cs
            if willing is not None:
                sums["willing_in_base"] += willing
                sums["willing_base"] += cs

        in_base = cs is not None and willing is not None
        if include_monthly and (cs is not None or willing):
            m_str = recap_month.get(recap_id)
            if m_str:
                bucket = by_month.setdefault(
                    m_str,
                    {
                        "consumers": 0,
                        "willing": 0,
                        "willing_in_base": 0,
                        "willing_base": 0,
                    },
                )
                bucket["consumers"] += cs or 0
                bucket["willing"] += willing or 0
                if in_base:
                    bucket["willing_in_base"] += willing
                    bucket["willing_base"] += cs

        if include_by_event and cs is not None:
            ev_id = recap_event.get(recap_id)
            if ev_id is not None:
                ev_bucket = by_event.setdefault(
                    ev_id, {"consumers": 0, "willing_in_base": 0, "willing_base": 0}
                )
                ev_bucket["consumers"] += cs
                if in_base:
                    ev_bucket["willing_in_base"] += willing
                    ev_bucket["willing_base"] += cs

    return sums


def _with_counted_recap(events_qs):
    """Events with an approved, unarchived recap that counts toward totals.

    The rule of ``tenant_overview._tenant_event_recap_counts_window``, for a
    view that helper can't take: several brands, or less than a whole one.
    """
    of_event = {"event_id": OuterRef("pk")}
    return events_qs.filter(
        Exists(Recap.objects.filter(client_counted_q(), **of_event))
        | Exists(
            CustomRecap.objects.filter(
                client_counted_q(), aggregate_custom_recap_q(), **of_event
            )
        )
    )


def _event_recap_counts(
    events_qs, start: date, end: date, whole_brand_id: int | None
) -> tuple[int, int]:
    """``(events, recaps)`` counted for one period of the Event Dashboard.

    A whole brand reads the shared count, so its total can't differ from the
    one printed on the brand's other screens.
    """
    if whole_brand_id:
        from recaps.tenant_overview import (
            _inclusive_dates_to_window,
            _tenant_event_recap_counts_window,
        )

        return _tenant_event_recap_counts_window(
            whole_brand_id, _inclusive_dates_to_window(start, end)
        )
    recaps = (
        Recap.objects.filter(client_counted_q(), event__in=events_qs).count()
        + CustomRecap.objects.filter(
            client_counted_q(), aggregate_custom_recap_q(), event__in=events_qs
        ).count()
    )
    return _with_counted_recap(events_qs).count(), recaps


@dataclass(frozen=True)
class _PeriodConsumers:
    """Consumers sampled in one period, and the two rates made from them.

    Each base is None when no recap recorded both an answer and a sampled
    count. The counts are the ones their rate is made from; with no base they
    are simply what was recorded.
    """

    sampled: int
    brand_aware: int
    brand_awareness: float | None
    brand_awareness_base: int | None
    willing: int
    purchase_intent: float | None
    purchase_intent_base: int | None


_NO_CONSUMERS = _PeriodConsumers(0, 0, None, None, 0, None, None)


def _period_consumers(
    events_qs, custom: dict, start: date, end: date, whole_brand_id: int | None
) -> _PeriodConsumers:
    """Fold legacy engagements and ``custom`` sums for one period.

    The current and the prior period both come through here, so they can't
    be counted two ways.
    """
    legacy = ConsumerEngagements.objects.filter(
        client_counted_q("recap__"), recap__event__in=events_qs
    ).aggregate(
        consumers=Sum("total_consumer", default=0),
        **rate_sums(
            brand="brand_aware_consumers", willing="willing_to_purchase_consumers"
        ),
    )
    total = {name: value + custom[name] for name, value in legacy.items()}

    sampled = total["consumers"]
    if whole_brand_id:
        # The same rows as the weekly chart under this figure.
        from recaps.consumer_breakdown import consumers_sampled_total

        sampled = consumers_sampled_total(whole_brand_id, start, end)

    return _PeriodConsumers(
        sampled=sampled,
        brand_aware=answers(total, "brand"),
        brand_awareness=rate(total, "brand"),
        brand_awareness_base=total["brand_base"] or None,
        willing=answers(total, "willing"),
        purchase_intent=rate(total, "willing"),
        purchase_intent_base=total["willing_base"] or None,
    )


def _growth_rate(
    current: int, previous: int, *, current_recaps: int, previous_recaps: int
) -> float:
    """Percent change since last year, 0.0 when the two can't be compared."""
    from recaps.period_change import percent_change

    change = percent_change(
        current,
        previous,
        current_count=current_recaps,
        previous_count=previous_recaps,
    )
    return change.shown_value or 0.0


@strawberry.type
class DashboardQueries:
    """Dashboard queries for client dashboards."""

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_dashboard_filter_options(
        self,
        info: strawberry.Info,
    ) -> types.EventDashboardFilterOptions:
        """Get available filter options for Event Dashboard.

        Tenant-scoped: an admin sees global filter options across all tenants;
        a client/non-admin sees only options drawn from their own tenant(s)'
        events so a client can't enumerate another brand's distributors/RMMs.
        """
        from .dashboard_scope import DashboardScope

        service = DashboardQueriesService()
        scope = DashboardScope()
        try:
            allowed_tenant_ids = await scope.accessible_tenant_ids(info)
        except Exception:  # noqa: BLE001
            allowed_tenant_ids = set()

        user = info.context.request.user

        def _execute_sync() -> types.EventDashboardFilterOptions:
            from recaps import models as recap_models

            # Get events that have recaps. Admins -> all tenants; a non-admin
            # is constrained to their own tenant(s).
            event_recaps = recap_models.Recap.objects.filter(event_id=OuterRef("pk"))
            if allowed_tenant_ids is not None:
                event_recaps = _client_recaps(event_recaps)
            events_with_recaps = event_models.Event.objects.filter(
                Exists(event_recaps)
            )
            named = events_with_recaps
            if allowed_tenant_ids is not None:
                events_with_recaps, named = _own_filter_rows(
                    events_with_recaps.filter(tenant_id__in=allowed_tenant_ids), user
                )

            # Get unique distributors from events with recaps
            distributors_data = list(
                named.select_related('request__distributor')
                .filter(request__distributor__isnull=False)
                .values('request__distributor_id', 'request__distributor__name')
                .distinct()
                .order_by('request__distributor__name')
            )

            distributors = [
                types.DistributorOption(
                    id=str(item['request__distributor_id']),
                    name=item['request__distributor__name']
                )
                for item in distributors_data
            ] if distributors_data else None

            # Get unique assigned RMM users from events
            rmm_names = _manager_names(
                events_with_recaps.filter(rmm_asigned__isnull=False)
                .values('rmm_asigned_id'),
                staff=allowed_tenant_ids is None,
            )
            rmms = [
                types.RetailerOption(
                    id=strawberry.ID(str(pk)), name=name, address=''
                )
                for pk, name in rmm_names.items()
            ] or None

            # Get available quarters derived dynamically from scoped events/recaps
            quarters_list = service._get_available_quarters(
                years_back=2,
                allowed_tenant_ids=allowed_tenant_ids,
            )
            quarters = [
                types.QuarterOption(value=q, label=q)
                for q in quarters_list
            ] if quarters_list else None

            # Get tenants user has access to
            tenanted_users = list(
                tenant_models.TenantedUser.objects.filter(
                    user=user,
                    is_active=True
                ).select_related('tenant')
                .values('tenant_id', 'tenant__name')
                .distinct()
            )

            tenants = [
                types.TenantOption(
                    id=str(item['tenant_id']),
                    name=item['tenant__name']
                )
                for item in tenanted_users
            ] if tenanted_users else None

            return types.EventDashboardFilterOptions(
                distributors=distributors,
                rmms=rmms,
                quarters=quarters,
                tenants=tenants
            )

        # Cache key folds in the caller's effective tenant scope so a client's
        # own-tenant options are never served from the admin/global slot.
        scope_token = await scope.cache_scope_token(info)
        base_key = service._generate_cache_key(
            'event_dashboard_filter_options',
            0,  # Use 0 as tenant_id for admin/global queries
            None,
        )
        cache_key = f"{base_key}:{scope_token}"
        ttl = service._get_cache_ttl('event_dashboard_filter_options')

        # Try to get from cache
        from django.core.cache import cache
        cached_result = cache.get(cache_key)
        if cached_result is not None:
            return cached_result

        # Cache miss - execute in a single pooled offthread hop
        result = await run_offthread(_execute_sync)

        # Cache the result
        cache.set(cache_key, result, ttl)

        return result

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_dashboard(
        self,
        info: strawberry.Info,
        filters: inputs.EventDashboardFiltersInput | None = None,
    ) -> types.EventDashboard:
        """Get Event Dashboard data with metrics, trends, insights, and recent events.

        Tenant-scoped: an admin sees the global cross-tenant dashboard (and
        may narrow with an optional ``tenantId`` filter); a client/non-admin
        is constrained to the tenant(s) they belong to so they can't read
        another brand's aggregate metrics. The effective scope is folded into
        the cache key so scopes never share a cached result.
        """
        from .dashboard_scope import DashboardScope

        service = DashboardQueriesService()
        scope = DashboardScope()
        try:
            allowed_tenant_ids = await scope.accessible_tenant_ids(info)
        except Exception:  # noqa: BLE001
            allowed_tenant_ids = set()
        filters = await _enforce_distributor_dashboard_scope(
            info, filters, inputs.EventDashboardFiltersInput, allowed_tenant_ids
        )

        def _execute_sync() -> types.EventDashboard:
            from recaps.tenant_overview import (
                _event_date_expr,
                _filter_event_window,
                _inclusive_dates_to_window,
            )

            start_date, end_date = service._get_event_dashboard_date_range(
                filters)

            def _events_in(start: date, end: date, *, off_dashboard: bool = False):
                """Events dated in the window, by the rule every client total
                uses: one date per event, no deleted requests, nothing kept
                out of dashboards or totals. Admins see all tenants; everyone
                else only their own. ``off_dashboard`` keeps the events left
                out of dashboards, for a list only staff read."""
                return _filter_event_window(
                    service._apply_event_dashboard_filters(
                        event_models.Event.objects.all(),
                        filters,
                        allowed_tenant_ids=allowed_tenant_ids,
                    ),
                    "",
                    _inclusive_dates_to_window(start, end),
                    include_off_dashboard=off_dashboard,
                )

            base_queryset = _events_in(start_date, end_date)

            # One whole brand, when this caller may read it: its totals come
            # from the shared per-brand helpers.
            whole_brand_id = service._resolve_filter_tenant_id(filters)
            if _narrowed(filters) or (
                allowed_tenant_ids is not None
                and whole_brand_id not in allowed_tenant_ids
            ):
                whole_brand_id = None

            # Section short-circuit: None → full dashboard; otherwise only
            # compute requested sections and stub the rest.
            wanted = _normalize_event_dashboard_sections(
                getattr(filters, "sections", None) if filters else None
            )

            def _want(name: str) -> bool:
                return wanted is None or name in wanted

            want_metrics = _want("metrics")
            want_trends = _want("trends")
            want_insights = _want("insights")
            want_global_kpis = _want("globalkpis")
            want_recent = _want("recentevents")
            # Heavy consumers / custom-metric fold-in — skip for recentEvents-only.
            need_consumer_agg = want_metrics or want_insights or want_global_kpis
            need_monthly = want_trends or want_insights
            need_total_events = want_metrics or want_insights

            metrics = _empty_event_dashboard_metrics()
            monthly_trends = _empty_monthly_trends()
            performance_insights = _empty_performance_insights()
            recent_events = None
            global_kpis = _empty_global_kpis()

            total_events = total_recaps = 0
            monthly_data_points: list = []

            def _custom_sums(events_qs, **kwargs) -> dict:
                try:
                    return _sum_custom_recap_metrics_for_events(
                        events_qs, client_counted_q("custom_recap__"), **kwargs
                    )
                except Exception:
                    logger.warning(
                        "event_dashboard: custom-recap metric fold-in failed",
                        exc_info=True,
                    )
                    return _empty_custom_sums()

            if need_total_events:
                total_events, total_recaps = _event_recap_counts(
                    base_queryset, start_date, end_date, whole_brand_id
                )

            # Load custom-recap metrics once when any consumer/trend section needs them.
            custom = _empty_custom_sums()
            if need_consumer_agg or need_monthly:
                custom = _custom_sums(base_queryset, include_monthly=need_monthly)
            consumers = (
                _period_consumers(
                    base_queryset, custom, start_date, end_date, whole_brand_id
                )
                if need_total_events
                else _NO_CONSUMERS
            )

            # Same quarter last year, counted exactly like the current period.
            prior_label = comparison_values = None
            prior_events = prior_recaps = 0
            if need_total_events and filters and filters.quarter:
                try:
                    current_start, _ = service._parse_quarter(filters.quarter)
                    quarter_num = (current_start.month - 1) // 3 + 1
                    label = f"Q{quarter_num} {current_start.year - 1}"
                    prior_start, prior_end = service._parse_quarter(label)
                except ValueError:
                    pass
                else:
                    prior_label = label
                    prior_queryset = _events_in(prior_start, prior_end)
                    prior_events, prior_recaps = _event_recap_counts(
                        prior_queryset, prior_start, prior_end, whole_brand_id
                    )
                    if want_metrics:
                        prior = _period_consumers(
                            prior_queryset,
                            _custom_sums(prior_queryset),
                            prior_start,
                            prior_end,
                            whole_brand_id,
                        )
                        comparison_values = types.ComparisonValues(
                            total_events=prior_events,
                            consumers_sampled=prior.sampled,
                            brand_awareness=prior.brand_awareness or 0.0,
                            purchase_intent=prior.purchase_intent or 0.0,
                            brand_awareness_base=prior.brand_awareness_base,
                            purchase_intent_base=prior.purchase_intent_base,
                        )

            if want_metrics:
                metrics = types.EventDashboardMetrics(
                    total_events=total_events,
                    consumers_sampled=consumers.sampled,
                    brand_awareness=consumers.brand_awareness,
                    purchase_intent=consumers.purchase_intent,
                    comparison_period=prior_label,
                    comparison_values=comparison_values,
                    brand_awareness_base=consumers.brand_awareness_base,
                    purchase_intent_base=consumers.purchase_intent_base,
                )

            if need_monthly:
                # Monthly Performance Trends — merge legacy ConsumerEngagements
                # with custom-recap monthly totals so custom-recap tenants populate
                # monthly_trends and best_month accurately.
                months: dict[str, dict[str, int]] = {}
                monthly_data = (
                    ConsumerEngagements.objects.filter(
                        client_counted_q("recap__"),
                        recap__event__in=base_queryset,
                    )
                    .annotate(month=TruncMonth(_event_date_expr("recap__event__")))
                    .values('month')
                    .annotate(
                        consumers=Sum('total_consumer', default=0),
                        **rate_sums(willing='willing_to_purchase_consumers'),
                    )
                    .order_by('month')
                )
                for item in monthly_data:
                    months[item.pop('month').strftime('%Y-%m')] = item
                for month_str, bucket in custom["by_month"].items():
                    month = months.setdefault(month_str, dict.fromkeys(bucket, 0))
                    for name, value in bucket.items():
                        month[name] += value

                month_events = {
                    month.strftime('%Y-%m'): count
                    for month, count in _with_counted_recap(base_queryset)
                    .annotate(month=TruncMonth("_evtdate"))
                    .values_list("month")
                    .annotate(Count("id"))
                    .order_by("month")
                }

                for month_str, month in sorted(months.items()):
                    monthly_data_points.append(
                        types.MonthlyDataPoint(
                            month=month_str,
                            consumers_sampled=month["consumers"],
                            willing_to_purchase=answers(month, "willing"),
                            conversion_rate=round(rate(month, "willing") or 0.0, 1),
                            events_count=month_events.get(month_str, 0),
                        )
                    )

            if want_trends:
                monthly_trends = types.MonthlyPerformanceTrend(
                    data_points=monthly_data_points
                )

            if want_insights:
                # Best Month (month with highest consumers sampled)
                best_month_data = None
                if monthly_data_points:
                    best_month_point = max(
                        monthly_data_points,
                        key=lambda x: x.consumers_sampled
                    )
                    best_month_data = types.BestMonth(
                        month=best_month_point.month,
                        events_count=best_month_point.events_count,
                        consumers_count=best_month_point.consumers_sampled
                    )

                performance_insights = types.PerformanceInsights(
                    knew_about_brand=consumers.brand_aware,
                    knew_about_brand_percentage=consumers.brand_awareness,
                    willing_to_purchase=consumers.willing,
                    willing_to_purchase_percentage=consumers.purchase_intent,
                    best_month=best_month_data,
                    growth_rate=_growth_rate(
                        total_events,
                        prior_events,
                        current_recaps=total_recaps,
                        previous_recaps=prior_recaps,
                    ),
                )

            if want_recent:
                from zoneinfo import ZoneInfo

                # The timeline is a work list, not a total: Ignite staff see
                # every recap on it, and events kept off the dashboard. Brand
                # users see approved recaps, and the events that are counted.
                client_only = allowed_tenant_ids is not None or bool(
                    getattr(filters, "client_view", None)
                )

                def _visible(prefix: str) -> Q:
                    return client_counted_q(prefix) if client_only else Q()

                ops_tz = ZoneInfo("America/Los_Angeles")
                ops_today = timezone.now().astimezone(ops_tz).date()
                listed_events = (
                    base_queryset
                    if client_only
                    else _events_in(start_date, end_date, off_dashboard=True)
                )
                recent_events_qs = listed_events.select_related(
                    'request__retailer'
                ).prefetch_related(
                    Prefetch(
                        'recaps',
                        queryset=Recap.objects.filter(
                            _visible("")
                        ).prefetch_related('consumer_engagements'),
                    )
                ).annotate(
                    _timeline_recapped=Count(
                        'custom_recap',
                        distinct=True,
                        **(
                            {"filter": _visible("custom_recap__")}
                            if client_only else {}
                        ),
                    ),
                ).order_by('-_evtdate', '-id')[:10]

                recent_events_list = list(recent_events_qs)

                custom_by_event: dict = {}
                if recent_events_list:
                    recent_eids = [ev.id for ev in recent_events_list]
                    try:
                        recent_cm = _sum_custom_recap_metrics_for_events(
                            event_models.Event.objects.filter(id__in=recent_eids),
                            _visible("custom_recap__"),
                            include_by_event=True,
                        )
                        custom_by_event = recent_cm["by_event"]
                    except Exception:
                        logger.warning(
                            "event_dashboard: recent_events custom-recap fold-in failed",
                            exc_info=True,
                        )

                recent_events = []
                for event in recent_events_list:
                    retailer_name = None
                    if event.request and event.request.retailer:
                        retailer_name = event.request.retailer.name

                    sums = custom_by_event.get(event.id) or {
                        "consumers": 0, "willing_in_base": 0, "willing_base": 0
                    }
                    legacy_recaps = list(event.recaps.all())
                    for recap in legacy_recaps:
                        for ce in recap.consumer_engagements.all():
                            if ce.total_consumer is None:
                                continue
                            sums["consumers"] += ce.total_consumer
                            willing = ce.willing_to_purchase_consumers
                            if willing is not None:
                                sums["willing_in_base"] += willing
                                sums["willing_base"] += ce.total_consumer

                    when = event._evtdate
                    if timezone.is_aware(when):
                        when = when.astimezone(ops_tz)
                    event_day = when.date()
                    recapped = bool(legacy_recaps) or event._timeline_recapped > 0
                    if event_day > ops_today:
                        status = "Upcoming"
                    elif event_day == ops_today:
                        status = "Today"
                    elif recapped:
                        status = "Recapped"
                    else:
                        status = "Recap pending"

                    recent_events.append(
                        types.RecentEvent(
                            id=str(event.id),
                            name=event.name,
                            date=event_day.isoformat(),
                            location=retailer_name or '',
                            consumers=sums["consumers"],
                            intent_rate=round(rate(sums, "willing") or 0.0, 1),
                            status=status,
                        )
                    )
                if not recent_events:
                    recent_events = None

            if want_global_kpis:
                recap_queryset = Recap.objects.filter(
                    client_counted_q(), event__in=base_queryset
                )

                global_kpis_data = recap_queryset.aggregate(
                    single_cans_sold=Sum('total_cans_sold', default=0),
                    multi_packs_sold=Sum('total_packs_sold', default=0),
                    products_sold=Sum('products_sold', default=0),
                )
                legacy_packs = global_kpis_data.get('multi_packs_sold') or 0
                pack_cans_equivalent = legacy_packs * 12 + custom["pack_cans"]

                global_kpis_data['single_cans_sold'] = (
                    global_kpis_data.get('single_cans_sold') or 0
                ) + custom["cans"]
                global_kpis_data['multi_packs_sold'] = (
                    global_kpis_data.get('multi_packs_sold') or 0
                ) + custom["packs"]

                global_by_rmm_data = list(
                    recap_queryset.select_related('event__rmm_asigned')
                    .filter(event__rmm_asigned__isnull=False)
                    .values('event__rmm_asigned_id')
                    .annotate(
                        single_cans_sold=Sum('total_cans_sold', default=0),
                        multi_packs_sold=Sum('total_packs_sold', default=0),
                    )
                    .order_by(
                        'event__rmm_asigned__first_name',
                        'event__rmm_asigned__last_name',
                        'event__rmm_asigned__email',
                    )
                )
                rmm_names = _manager_names(
                    [item['event__rmm_asigned_id'] for item in global_by_rmm_data],
                    staff=allowed_tenant_ids is None,
                )

                global_kpis_by_rmm = [
                    types.RecapGlobalKPIByRMM(
                        rmm_id=str(item['event__rmm_asigned_id']),
                        rmm_name=rmm_names.get(item['event__rmm_asigned_id'], ''),
                        single_cans_sold=item['single_cans_sold'] or 0,
                        multi_packs_sold=item['multi_packs_sold'] or 0,
                    )
                    for item in global_by_rmm_data
                ]

                products_sold_total = (
                    global_kpis_data.get('products_sold') or 0
                ) + custom["products_sold"]

                global_kpis = types.RecapGlobalKPIs(
                    single_cans_sold=global_kpis_data['single_cans_sold'] or 0,
                    multi_packs_sold=global_kpis_data['multi_packs_sold'] or 0,
                    pack_cans_equivalent=pack_cans_equivalent,
                    products_sold=products_sold_total,
                    by_rmm=global_kpis_by_rmm
                )

            # Per-user goals_progress is computed outside the shared tenant cache
            # below so User A's personal goals can never leak to User B.
            return types.EventDashboard(
                metrics=metrics,
                global_kpis=global_kpis,
                monthly_trends=monthly_trends,
                performance_insights=performance_insights,
                recent_events=recent_events,
                goals_progress=None,
            )

        # Cache shared tenant dashboard payload (goals_progress=None) using
        # versioned, stamp-safe report_cache for single-tenant views, with
        # SHA-256 fallback for multi-tenant global admin views.
        tenant_id_for_cache = service._resolve_filter_tenant_id(filters) or 0
        filter_dict = service._extract_event_dashboard_filter_values(filters)
        version = service._get_cache_version(
            'event_dashboard', tenant_id_for_cache)
        scope_token = await scope.cache_scope_token(info)
        ttl = service._get_cache_ttl('event_dashboard')

        if tenant_id_for_cache:
            from recaps.report_cache import cached_tenant_report

            base_result = await run_offthread(
                lambda: cached_tenant_report(
                    "event_dashboard_v2",
                    int(tenant_id_for_cache),
                    {
                        "scope": scope_token,
                        "v": version,
                        "f": filter_dict,
                    },
                    _execute_sync,
                    ttl=ttl,
                    deepcopy_result=False,
                    domain="core_recaps",
                )
            )
        else:
            from django.core.cache import cache

            filter_str = json.dumps(sorted(filter_dict.items()), sort_keys=True)
            filter_hash = hashlib.sha256(filter_str.encode()).hexdigest()[:32]
            cache_key = (
                f"dashboard:event_dashboard_v2:0:"
                f"{scope_token}:v{version}:{filter_hash}"
            )
            base_result = cache.get(cache_key)
            if base_result is None:
                base_result = await run_offthread(_execute_sync)
                cache.set(cache_key, base_result, ttl)

        wanted_sections = _normalize_event_dashboard_sections(
            getattr(filters, "sections", None) if filters else None
        )
        want_goals_outer = wanted_sections is None or "goals" in wanted_sections
        if not want_goals_outer:
            return base_result

        start_date_outer, end_date_outer = service._get_event_dashboard_date_range(
            filters
        )
        user_goals_progress = await _resolve_goals_progress(
            info,
            service,
            filters,
            start_date_outer,
            end_date_outer,
            allowed_tenant_ids=allowed_tenant_ids,
        )
        return types.EventDashboard(
            metrics=base_result.metrics,
            global_kpis=base_result.global_kpis,
            monthly_trends=base_result.monthly_trends,
            performance_insights=base_result.performance_insights,
            recent_events=base_result.recent_events,
            goals_progress=user_goals_progress,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_dashboard_filter_options(
        self,
        info: strawberry.Info,
    ) -> types.RecapDashboardFilterOptions:
        """Get available filter options for Recap Dashboard.

        Tenant-scoped: an admin sees global filter options across all tenants;
        a client/non-admin sees only options drawn from their own tenant(s)'
        recaps so a client can't enumerate another brand's distributors/RMMs.
        """
        from .dashboard_scope import DashboardScope

        service = DashboardQueriesService()
        scope = DashboardScope()
        try:
            allowed_tenant_ids = await scope.accessible_tenant_ids(info)
        except Exception:  # noqa: BLE001
            allowed_tenant_ids = set()

        user = info.context.request.user

        def _execute_sync() -> types.RecapDashboardFilterOptions:
            from recaps import models as recap_models

            # Get recaps. Admins -> all tenants; a non-admin is constrained to
            # their own tenant(s).
            recaps = recap_models.Recap.objects.all()
            named = recaps
            if allowed_tenant_ids is not None:
                recaps, named = _own_filter_rows(
                    _client_recaps(
                        recaps.filter(event__tenant_id__in=allowed_tenant_ids)
                    ),
                    user,
                    "event__",
                    "event__tenant_id",
                )

            # Get unique distributors from recaps
            distributors_data = list(
                named.select_related('event__request__distributor')
                .filter(event__request__distributor__isnull=False)
                .values('event__request__distributor_id', 'event__request__distributor__name')
                .distinct()
                .order_by('event__request__distributor__name')
            )

            distributors = [
                types.DistributorOption(
                    id=str(item['event__request__distributor_id']),
                    name=item['event__request__distributor__name']
                )
                for item in distributors_data
            ] if distributors_data else None

            # Get unique assigned RMM users from recap events
            rmm_names = _manager_names(
                recaps.filter(event__rmm_asigned__isnull=False)
                .values('event__rmm_asigned_id'),
                staff=allowed_tenant_ids is None,
            )
            rmms = [
                types.RetailerOption(
                    id=strawberry.ID(str(pk)), name=name, address=''
                )
                for pk, name in rmm_names.items()
            ] or None

            # Get available quarters derived dynamically from scoped events/recaps
            quarters_list = service._get_available_quarters(
                years_back=2,
                allowed_tenant_ids=allowed_tenant_ids,
            )
            quarters = [
                types.QuarterOption(value=q, label=q)
                for q in quarters_list
            ] if quarters_list else None

            # Get tenants user has access to
            tenanted_users = list(
                tenant_models.TenantedUser.objects.filter(
                    user=user,
                    is_active=True
                ).select_related('tenant')
                .values('tenant_id', 'tenant__name')
                .distinct()
            )

            tenants = [
                types.TenantOption(
                    id=str(item['tenant_id']),
                    name=item['tenant__name']
                )
                for item in tenanted_users
            ] if tenanted_users else None

            return types.RecapDashboardFilterOptions(
                distributors=distributors,
                rmms=rmms,
                quarters=quarters,
                tenants=tenants
            )

        # Cache key folds in the caller's effective tenant scope so a client's
        # own-tenant options are never served from the admin/global slot.
        scope_token = await scope.cache_scope_token(info)
        base_key = service._generate_cache_key(
            'recap_dashboard_filter_options',
            0,  # Use 0 as tenant_id for admin/global queries
            None,
        )
        cache_key = f"{base_key}:{scope_token}"
        ttl = service._get_cache_ttl('recap_dashboard_filter_options')

        # Try to get from cache
        from django.core.cache import cache
        cached_result = cache.get(cache_key)
        if cached_result is not None:
            return cached_result

        # Cache miss - execute in a single pooled offthread hop
        result = await run_offthread(_execute_sync)

        # Cache the result
        cache.set(cache_key, result, ttl)

        return result

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_dashboard(
        self,
        info: strawberry.Info,
        filters: inputs.RecapDashboardFiltersInput | None = None,
    ) -> types.RecapDashboard:
        """Get Recap Dashboard data with metrics, trends, insights, market analysis, and RMM performance.

        Tenant-scoped: an admin sees the global cross-tenant dashboard (and
        may narrow with an optional ``tenantId`` filter); a client/non-admin
        is constrained to the tenant(s) they belong to so they can't read
        another brand's aggregate metrics. The effective scope is folded into
        the cache key so scopes never share a cached result.
        """
        from .dashboard_scope import DashboardScope

        service = DashboardQueriesService()
        scope = DashboardScope()
        try:
            allowed_tenant_ids = await scope.accessible_tenant_ids(info)
        except Exception:  # noqa: BLE001
            allowed_tenant_ids = set()
        filters = await _enforce_distributor_dashboard_scope(
            info, filters, inputs.RecapDashboardFiltersInput, allowed_tenant_ids
        )

        def _execute_sync() -> types.RecapDashboard:
            from recaps import models as recap_models
            from utils.date_bounds import date_range_q

            # Build base queryset. Admins see all tenants (the global admin
            # dashboard); a non-admin is constrained to their own tenant(s).
            base_queryset = recap_models.Recap.objects.all()
            if allowed_tenant_ids is not None:
                base_queryset = _client_recaps(
                    base_queryset.filter(event__tenant_id__in=allowed_tenant_ids)
                )
            # Only further-filter by tenant if explicitly provided in filters
            base_queryset = service._apply_recap_dashboard_filters(
                base_queryset,
                filters,
                allowed_tenant_ids=allowed_tenant_ids,
            )

            # Get date range (defaults to current quarter if not provided)
            start_date, end_date = service._get_recap_dashboard_date_range(
                filters)

            # Apply date range filter to queryset using index-friendly UTC bounds
            base_queryset = base_queryset.filter(
                date_range_q("event__date", start=start_date, end=end_date)
                | date_range_q("event__start_time", start=start_date, end=end_date)
                | date_range_q("event__request__date", start=start_date, end=end_date)
                | date_range_q("created_at", start=start_date, end=end_date)
            )

            # Key Metrics
            # Aggregate ConsumerEngagements separately from scalar Recap fields
            # so 1-to-N ConsumerEngagements rows can never fan out scalar sums.
            consumers_data = recap_models.ConsumerEngagements.objects.filter(
                recap__in=base_queryset
            ).aggregate(
                total_consumers=Sum('total_consumer', default=0),
                **rate_sums(
                    willing='willing_to_purchase_consumers',
                    first_time='first_time_consumers',
                    brand_aware='brand_aware_consumers',
                ),
            )

            total_consumers_sampled = consumers_data['total_consumers'] or 0
            # Single scalar aggregate for purchases, revenue, and recap count
            # (reused below for growth_rate so base_queryset.count() isn't run twice).
            recap_totals = base_queryset.aggregate(
                total_purchases=Sum('products_sold', default=0),
                total_revenue=Sum('total_earnings', default=0),
                recaps_count=Count('id'),
            )
            total_purchases = recap_totals['total_purchases'] or 0
            revenue_generated = recap_totals['total_revenue'] or 0.0
            current_recaps_count = recap_totals['recaps_count'] or 0

            # Conversion Rate
            conversion_rate = rate(consumers_data, "willing") or 0.0

            # Comparison values + previous-period recap count (computed ONCE and
            # reused for growth_rate below, eliminating duplicate prev_recaps queries).
            comparison_period = None
            comparison_values = None
            prev_recaps_count: int | None = None
            if filters and filters.quarter:
                try:
                    current_start, _current_end = service._parse_quarter(
                        filters.quarter)
                    prev_year = current_start.year - 1
                    quarter_num = (current_start.month - 1) // 3 + 1
                    prev_quarter = f"Q{quarter_num} {prev_year}"
                    prev_start, prev_end = service._parse_quarter(prev_quarter)

                    comparison_period = prev_quarter

                    prev_recaps = recap_models.Recap.objects.all()
                    if allowed_tenant_ids is not None:
                        prev_recaps = _client_recaps(prev_recaps)
                    prev_recaps = service._apply_recap_dashboard_filters(
                        prev_recaps,
                        filters,
                        allowed_tenant_ids=allowed_tenant_ids,
                        apply_date_filters=False,
                    )
                    prev_recaps = prev_recaps.filter(
                        date_range_q("event__date", start=prev_start, end=prev_end)
                        | date_range_q("event__start_time", start=prev_start, end=prev_end)
                        | date_range_q("event__request__date", start=prev_start, end=prev_end)
                        | date_range_q("created_at", start=prev_start, end=prev_end)
                    )

                    prev_consumers_data = recap_models.ConsumerEngagements.objects.filter(
                        recap__in=prev_recaps
                    ).aggregate(
                        total_consumers=Sum('total_consumer', default=0),
                        **rate_sums(willing='willing_to_purchase_consumers'),
                    )

                    prev_total_consumers = prev_consumers_data['total_consumers'] or 0

                    prev_totals = prev_recaps.aggregate(
                        total_purchases=Sum('products_sold', default=0),
                        total_revenue=Sum('total_earnings', default=0),
                        recaps_count=Count('id'),
                    )
                    prev_total_purchases = prev_totals['total_purchases'] or 0
                    prev_revenue = prev_totals['total_revenue'] or 0.0
                    prev_recaps_count = prev_totals['recaps_count'] or 0

                    comparison_values = types.RecapComparisonValues(
                        total_consumers_sampled=prev_total_consumers,
                        total_purchases=prev_total_purchases,
                        conversion_rate=rate(prev_consumers_data, "willing") or 0.0,
                        revenue_generated=float(prev_revenue)
                    )
                except ValueError:
                    pass

            metrics = types.RecapDashboardMetrics(
                total_consumers_sampled=total_consumers_sampled,
                total_purchases=total_purchases,
                conversion_rate=round(conversion_rate, 1),
                revenue_generated=float(revenue_generated),
                comparison_period=comparison_period,
                comparison_values=comparison_values
            )

            # Monthly Trends — aggregate scalar Recap metrics separately from
            # 1-to-N ConsumerEngagements so multi-row engagements never fan out
            # recaps_count, purchases, or revenue.
            monthly_recap_data = list(
                base_queryset.annotate(
                    month=TruncMonth('event__date')
                ).values('month')
                .annotate(
                    recaps_count=Count('id'),
                    purchases=Sum('products_sold', default=0),
                    revenue=Sum('total_earnings', default=0),
                )
                .order_by('month')
            )
            monthly_eng_data = list(
                ConsumerEngagements.objects.filter(recap__in=base_queryset)
                .annotate(month=TruncMonth('recap__event__date'))
                .values('month')
                .annotate(
                    consumers=Sum('total_consumer', default=0),
                    **rate_sums(willing='willing_to_purchase_consumers'),
                )
                .order_by('month')
            )
            monthly_eng_by_month = {item['month']: item for item in monthly_eng_data}

            monthly_points = []
            for item in monthly_recap_data:
                m_bucket = item['month']
                month_str = m_bucket.strftime('%Y-%m') if m_bucket else ''
                eng_month = monthly_eng_by_month.get(m_bucket)
                conversion_month = (
                    rate(eng_month, "willing") if eng_month else None
                ) or 0.0

                monthly_points.append(
                    types.RecapMonthlyDataPoint(
                        month=month_str,
                        consumers_sampled=eng_month['consumers'] if eng_month else 0,
                        purchases=item['purchases'] or 0,
                        conversion_rate=round(conversion_month, 1),
                        revenue=float(item['revenue'] or 0),
                        recaps_count=item['recaps_count'] or 0
                    )
                )

            monthly_trends = types.RecapMonthlyTrends(
                data_points=monthly_points
            )

            # Market Analysis (grouped by retailer) - run before performance_insights
            # so we can derive top_converting_market, highest_willingness_to_buy,
            # strongest_brand_awareness, and rmm_performance.
            # Aggregate scalar Recap columns separately from 1-to-N ConsumerEngagements
            # to prevent cartesian fan-out inflation on purchases / demos.
            recaps_with_retailer = base_queryset.filter(retailer__isnull=False)
            recaps_event_retailer = base_queryset.filter(
                retailer__isnull=True,
                event__request__retailer__isnull=False,
            )

            market_scalar_recap = list(
                recaps_with_retailer
                .values('retailer_id', 'retailer__name')
                .annotate(
                    purchases=Sum('products_sold', default=0),
                    demos=Sum('total_engagements', default=0),
                )
            )
            market_eng_recap = list(
                ConsumerEngagements.objects.filter(recap__in=recaps_with_retailer)
                .values('recap__retailer_id', 'recap__retailer__name')
                .annotate(
                    consumers=Sum('total_consumer', default=0),
                    **rate_sums(willing='willing_to_purchase_consumers'),
                    brand_aware=Sum('brand_aware_consumers', default=0),
                )
            )

            market_scalar_event = list(
                recaps_event_retailer
                .values('event__request__retailer_id', 'event__request__retailer__name')
                .annotate(
                    purchases=Sum('products_sold', default=0),
                    demos=Sum('total_engagements', default=0),
                )
            )
            market_eng_event = list(
                ConsumerEngagements.objects.filter(recap__in=recaps_event_retailer)
                .values(
                    'recap__event__request__retailer_id',
                    'recap__event__request__retailer__name',
                )
                .annotate(
                    consumers=Sum('total_consumer', default=0),
                    **rate_sums(willing='willing_to_purchase_consumers'),
                    brand_aware=Sum('brand_aware_consumers', default=0),
                )
            )

            market_dict: dict = {}

            def _add_market_row(
                r_id,
                r_name,
                *,
                consumers=0,
                purchases=0,
                demos=0,
                willing=0,
                willing_in_base=0,
                willing_base=0,
                brand_aware=0,
            ):
                if r_id not in market_dict:
                    market_dict[r_id] = {
                        'market_id': r_id,
                        'market_name': r_name,
                        'consumers': 0,
                        'purchases': 0,
                        'demos': 0,
                        'willing': 0,
                        'willing_in_base': 0,
                        'willing_base': 0,
                        'brand_aware': 0,
                    }
                market_dict[r_id]['consumers'] += consumers or 0
                market_dict[r_id]['purchases'] += purchases or 0
                market_dict[r_id]['demos'] += demos or 0
                market_dict[r_id]['willing'] += willing or 0
                market_dict[r_id]['willing_in_base'] += willing_in_base
                market_dict[r_id]['willing_base'] += willing_base
                market_dict[r_id]['brand_aware'] += brand_aware or 0

            for item in market_scalar_recap:
                _add_market_row(
                    item['retailer_id'],
                    item['retailer__name'],
                    purchases=item['purchases'],
                    demos=item['demos'],
                )
            for item in market_eng_recap:
                _add_market_row(
                    item['recap__retailer_id'],
                    item['recap__retailer__name'],
                    consumers=item['consumers'],
                    willing=item['willing'],
                    willing_in_base=item['willing_in_base'],
                    willing_base=item['willing_base'],
                    brand_aware=item['brand_aware'],
                )
            for item in market_scalar_event:
                _add_market_row(
                    item['event__request__retailer_id'],
                    item['event__request__retailer__name'],
                    purchases=item['purchases'],
                    demos=item['demos'],
                )
            for item in market_eng_event:
                _add_market_row(
                    item['recap__event__request__retailer_id'],
                    item['recap__event__request__retailer__name'],
                    consumers=item['consumers'],
                    willing=item['willing'],
                    willing_in_base=item['willing_in_base'],
                    willing_base=item['willing_base'],
                    brand_aware=item['brand_aware'],
                )

            market_points = []
            for market in market_dict.values():
                market_consumers = market['consumers']
                market_conversion = rate(market, "willing") or 0.0
                market_efficiency = clamp_percentage(
                    (market['purchases'] / market_consumers * 100)
                    if market_consumers > 0 else 0.0
                )
                market_points.append(
                    types.MarketPerformanceData(
                        market_id=str(market['market_id']),
                        market_name=market['market_name'] or '',
                        consumers=market_consumers,
                        purchases=market['purchases'],
                        conversion=round(market_conversion, 1),
                        demos=market['demos'],
                        efficiency=round(market_efficiency, 1)
                    )
                )

            # Performance Insights
            new_customers_percentage = rate(consumers_data, "first_time") or 0.0
            brand_awareness_percentage = rate(consumers_data, "brand_aware") or 0.0

            # Best Month (most active = month with most recaps)
            best_month = None
            if monthly_points:
                best_point = max(
                    monthly_points, key=lambda x: x.recaps_count)
                best_month = types.BestRecapMonth(
                    month=best_point.month,
                    recaps_count=best_point.recaps_count,
                    consumers_count=best_point.consumers_sampled
                )

            # Derive performance insight cards from market data (no extra queries)
            top_converting_market = None
            if market_points:
                top = max(market_points, key=lambda x: x.conversion)
                top_converting_market = types.TopConvertingMarket(
                    market_name=top.market_name,
                    conversion_rate=top.conversion
                )
            highest_willingness_to_buy = None
            if market_dict:
                best_willing = max(
                    market_dict.values(),
                    key=lambda m: m['willing']
                )
                if best_willing['willing'] > 0:
                    highest_willingness_to_buy = types.MarketWithWillingness(
                        market_name=best_willing['market_name'] or '',
                        willing_count=best_willing['willing']
                    )
            strongest_brand_awareness = None
            if market_dict:
                best_aware = max(
                    market_dict.values(),
                    key=lambda m: m['brand_aware']
                )
                if best_aware['brand_aware'] > 0:
                    strongest_brand_awareness = types.MarketWithBrandAwareness(
                        market_name=best_aware['market_name'] or '',
                        brand_aware_count=best_aware['brand_aware']
                    )

            # Growth Rate (recaps vs last year — reuses prev_recaps_count & current_recaps_count)
            growth_rate = _growth_rate(
                current_recaps_count,
                prev_recaps_count or 0,
                current_recaps=current_recaps_count,
                previous_recaps=prev_recaps_count or 0,
            )

            performance_insights = types.RecapPerformanceInsights(
                new_customers_sampled=answers(consumers_data, "first_time"),
                new_customers_percentage=round(new_customers_percentage, 1),
                brand_awareness=answers(consumers_data, "brand_aware"),
                brand_awareness_percentage=round(
                    brand_awareness_percentage, 1),
                willing_to_purchase=answers(consumers_data, "willing"),
                willing_to_purchase_percentage=round(conversion_rate, 1),
                best_month=best_month,
                growth_rate=growth_rate,
                top_converting_market=top_converting_market,
                highest_willingness_to_buy=highest_willingness_to_buy,
                strongest_brand_awareness=strongest_brand_awareness
            )

            # Market Analysis should include approved recaps and approved custom recaps only.
            approved_recaps_queryset = base_queryset.filter(
                approved=True, archived_at__isnull=True
            )

            approved_custom_recaps_queryset = recap_models.CustomRecap.objects.filter(
                approved=True,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            )
            if allowed_tenant_ids is not None:
                approved_custom_recaps_queryset = _client_recaps(
                    approved_custom_recaps_queryset
                )
            approved_custom_recaps_queryset = service._apply_recap_dashboard_filters(
                approved_custom_recaps_queryset,
                filters,
                allowed_tenant_ids=allowed_tenant_ids,
                apply_date_filters=False,
            )
            approved_custom_recaps_queryset = approved_custom_recaps_queryset.filter(
                date_range_q("event__date", start=start_date, end=end_date)
                | date_range_q("event__start_time", start=start_date, end=end_date)
                | date_range_q("event__request__date", start=start_date, end=end_date)
                | date_range_q("created_at", start=start_date, end=end_date)
            )

            # Aggregate scalar Recap columns separately from 1-to-N ConsumerEngagements
            # so multi-row engagements never fan out products_sold or total_engagements.
            approved_market_data_recap = list(
                approved_recaps_queryset
                .filter(retailer__isnull=False)
                .values('retailer_id', 'retailer__name')
                .annotate(
                    purchases=Sum('products_sold', default=0),
                    demos=Sum('total_engagements', default=0),
                )
            )
            approved_market_eng_recap = list(
                ConsumerEngagements.objects.filter(
                    recap__in=approved_recaps_queryset.filter(retailer__isnull=False)
                )
                .values('recap__retailer_id', 'recap__retailer__name')
                .annotate(
                    consumers=Sum('total_consumer', default=0),
                    **rate_sums(willing='willing_to_purchase_consumers'),
                )
            )

            approved_market_data_event = list(
                approved_recaps_queryset
                .filter(
                    retailer__isnull=True,
                    event__request__retailer__isnull=False
                )
                .values('event__request__retailer_id', 'event__request__retailer__name')
                .annotate(
                    purchases=Sum('products_sold', default=0),
                    demos=Sum('total_engagements', default=0),
                )
            )
            approved_market_eng_event = list(
                ConsumerEngagements.objects.filter(
                    recap__in=approved_recaps_queryset.filter(
                        retailer__isnull=True,
                        event__request__retailer__isnull=False,
                    )
                )
                .values(
                    'recap__event__request__retailer_id',
                    'recap__event__request__retailer__name',
                )
                .annotate(
                    consumers=Sum('total_consumer', default=0),
                    **rate_sums(willing='willing_to_purchase_consumers'),
                )
            )

            # Never join 1-to-N CustomRecapProductSample onto CustomRecap when summing
            # total_engagements (avoids 4-6x cartesian fan-out), and never conflate
            # samples handed out with purchases (read actual sold units from KPI fields).
            custom_market_data_recap = list(
                approved_custom_recaps_queryset
                .filter(retailer__isnull=False)
                .values('retailer_id', 'retailer__name')
                .annotate(
                    demos=Sum('total_engagements', default=0),
                )
            )

            custom_market_data_event = list(
                approved_custom_recaps_queryset
                .filter(
                    retailer__isnull=True,
                    event__request__retailer__isnull=False
                )
                .values('event__request__retailer_id', 'event__request__retailer__name')
                .annotate(
                    demos=Sum('total_engagements', default=0),
                )
            )

            def _custom_market_sold_by_retailer() -> list[tuple[int, str, int]]:
                from recaps.tenant_overview import (
                    _sold_units_from_fields,
                    kpi_field_map_for_templates,
                )

                recap_markets = list(
                    approved_custom_recaps_queryset.filter(
                        Q(retailer__isnull=False)
                        | Q(event__request__retailer__isnull=False)
                    ).values_list(
                        'id',
                        'tenant_id',
                        'retailer_id',
                        'retailer__name',
                        'event__request__retailer_id',
                        'event__request__retailer__name',
                        'custom_recap_template_id',
                    )
                )
                if not recap_markets:
                    return []
                recap_ids = [r[0] for r in recap_markets]
                market_by_recap = {}
                tenant_ids = set()
                template_ids = set()
                for rid, tid, r_id, r_name, ev_r_id, ev_r_name, tpl_id in recap_markets:
                    mid = r_id if r_id is not None else ev_r_id
                    mname = r_name if r_id is not None else ev_r_name
                    if mid is not None:
                        market_by_recap[rid] = (mid, mname)
                    if tid:
                        tenant_ids.add(int(tid))
                    if tpl_id:
                        template_ids.add(int(tpl_id))
                tagged_by_fid: dict[int, str] = {}
                for tid in tenant_ids:
                    tagged_by_fid.update(kpi_field_map_for_templates(tid, template_ids))
                if not tagged_by_fid:
                    return []
                per_recap_pairs: dict[int, list[tuple[str | None, str | None]]] = {}
                for rid, fid, val in (
                    CustomFieldValue.objects.filter(
                        custom_recap_id__in=recap_ids,
                        custom_field_id__in=list(tagged_by_fid),
                    )
                    .values_list('custom_recap_id', 'custom_field_id', 'value')
                    .iterator()
                ):
                    per_recap_pairs.setdefault(rid, []).append(
                        (tagged_by_fid.get(int(fid)), val)
                    )
                sold_by_market: dict[int, tuple[str, int]] = {}
                for rid, pairs in per_recap_pairs.items():
                    sold = _sold_units_from_fields(pairs)
                    if sold and sold > 0 and rid in market_by_recap:
                        mid, mname = market_by_recap[rid]
                        prev_name, prev_qty = sold_by_market.get(mid, (mname, 0))
                        sold_by_market[mid] = (prev_name or mname, prev_qty + int(sold))
                return [(mid, nm, qty) for mid, (nm, qty) in sold_by_market.items()]

            custom_market_sold = _custom_market_sold_by_retailer()

            market_analysis_dict = {}

            def _accumulate_market(
                market_id,
                market_name,
                consumers=0,
                purchases=0,
                demos=0,
                willing_in_base=0,
                willing_base=0,
            ):
                if market_id not in market_analysis_dict:
                    market_analysis_dict[market_id] = {
                        'market_id': market_id,
                        'market_name': market_name,
                        'consumers': 0,
                        'purchases': 0,
                        'demos': 0,
                        'willing_in_base': 0,
                        'willing_base': 0,
                    }
                market_analysis_dict[market_id]['consumers'] += consumers or 0
                market_analysis_dict[market_id]['purchases'] += purchases or 0
                market_analysis_dict[market_id]['demos'] += demos or 0
                market_analysis_dict[market_id]['willing_in_base'] += willing_in_base
                market_analysis_dict[market_id]['willing_base'] += willing_base

            for item in approved_market_data_recap:
                _accumulate_market(
                    item['retailer_id'],
                    item['retailer__name'],
                    purchases=item['purchases'],
                    demos=item['demos'],
                )
            for item in approved_market_eng_recap:
                _accumulate_market(
                    item['recap__retailer_id'],
                    item['recap__retailer__name'],
                    consumers=item['consumers'],
                    willing_in_base=item['willing_in_base'],
                    willing_base=item['willing_base'],
                )

            for item in approved_market_data_event:
                _accumulate_market(
                    item['event__request__retailer_id'],
                    item['event__request__retailer__name'],
                    purchases=item['purchases'],
                    demos=item['demos'],
                )
            for item in approved_market_eng_event:
                _accumulate_market(
                    item['recap__event__request__retailer_id'],
                    item['recap__event__request__retailer__name'],
                    consumers=item['consumers'],
                    willing_in_base=item['willing_in_base'],
                    willing_base=item['willing_base'],
                )

            for item in custom_market_data_recap:
                _accumulate_market(
                    item['retailer_id'],
                    item['retailer__name'],
                    demos=item['demos'],
                )

            for item in custom_market_data_event:
                _accumulate_market(
                    item['event__request__retailer_id'],
                    item['event__request__retailer__name'],
                    demos=item['demos'],
                )

            for mid, mname, qty in custom_market_sold:
                _accumulate_market(mid, mname, purchases=qty)

            market_analysis_points = []
            for market in market_analysis_dict.values():
                market_consumers = market['consumers']
                market_conversion = rate(market, "willing") or 0.0
                market_efficiency = clamp_percentage(
                    (market['purchases'] / market_consumers * 100)
                    if market_consumers > 0 else 0.0
                )
                market_analysis_points.append(
                    types.MarketPerformanceData(
                        market_id=str(market['market_id']),
                        market_name=market['market_name'] or '',
                        consumers=market_consumers,
                        purchases=market['purchases'],
                        conversion=round(market_conversion, 1),
                        demos=market['demos'],
                        efficiency=round(market_efficiency, 1)
                    )
                )

            market_analysis_points.sort(key=lambda x: x.consumers, reverse=True)

            market_analysis = types.MarketPerformanceAnalysis(
                data_points=market_analysis_points
            )

            # RMM Performance (grouped by retailer, reusing fan-out-free market_dict)
            rmm_points = []
            for market in market_dict.values():
                rmm_points.append(
                    types.RMMPerformanceData(
                        rmm_id=str(market['market_id']),
                        rmm_name=market['market_name'] or '',
                        consumers_sampled=market['consumers'],
                        demos=market['demos'],
                        conversion_rate=round(rate(market, "willing") or 0.0, 1)
                    )
                )

            # Sort by consumers_sampled descending
            rmm_points.sort(key=lambda x: x.consumers_sampled, reverse=True)

            rmm_performance = types.RMMPerformance(
                data_points=rmm_points
            )

            return types.RecapDashboard(
                metrics=metrics,
                monthly_trends=monthly_trends,
                performance_insights=performance_insights,
                market_analysis=market_analysis,
                rmm_performance=rmm_performance
            )

        # Generate cache key with Recap Dashboard filter extraction
        # Use tenant_id from filters if provided, otherwise use 0 for global cache
        tenant_id_for_cache = service._resolve_filter_tenant_id(filters) or 0
        filter_dict = service._extract_recap_dashboard_filter_values(filters)
        filter_str = json.dumps(sorted(filter_dict.items()), sort_keys=True)
        filter_hash = hashlib.md5(filter_str.encode()).hexdigest()
        version = service._get_cache_version(
            'recap_dashboard', tenant_id_for_cache)
        scope_token = await scope.cache_scope_token(info)
        cache_key = (
            f"dashboard:recap_dashboard:{tenant_id_for_cache}:"
            f"{scope_token}:v{version}:{filter_hash}"
        )
        ttl = service._get_cache_ttl('recap_dashboard')

        # Try to get from cache
        from django.core.cache import cache
        cached_result = cache.get(cache_key)
        if cached_result is not None:
            return cached_result

        # Cache miss - execute in a single pooled offthread hop
        result = await run_offthread(_execute_sync)

        # Cache the result
        cache.set(cache_key, result, ttl)

        return result

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def latest_insights(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> types.Insights | None:
        """Get the latest Insights ordered by created_at for a tenant.

        Tenant-scoped: a client/non-admin only reads insights for a tenant
        they actually belong to (a supplied ``tenantId`` for another brand is
        rejected -> ``null``); with no ``tenantId`` they get their own
        tenant's. Admins -> any tenant. Never raises past the auth gate.
        """
        from .dashboard_scope import DashboardScope

        try:
            resolved_tenant_id = await DashboardScope().resolve_scoped_tenant_id(
                info, tenant_id
            )
        except Exception:  # noqa: BLE001
            return None
        if not resolved_tenant_id:
            return None

        is_admin = await DashboardScope().is_admin_request(info)
        user = info.context.request.user

        def _load_latest() -> types.Insights | None:
            latest = (
                tenant_models.Insights.objects.filter(
                    tenant_id=resolved_tenant_id
                )
                .select_related("tenant")
                .order_by("-created_at")
                .first()
            )
            if not latest:
                return None
            if is_admin:
                return _insights_model_to_graphql_sync(latest)
            if not _insights_safe_for_client(latest, user):
                return None
            from spark_mcp.privacy import Scrubber

            return _insights_model_to_graphql_sync(
                latest, Scrubber(latest.tenant.id).text
            )

        return await run_offthread(_load_latest)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def goals(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int,
        user_id: strawberry.ID | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        quarter: str | None = None,
    ) -> types.Goal | None:
        """Get goals for a user for the given tenant and year. Optionally include current values if start_date/end_date or quarter is provided."""
        from utils.graphql.validation import parse_iso_date_optional

        user = info.context.request.user
        target_user_id = user.id
        if user_id is not None:
            try:
                target_user_id = resolve_id_to_int(user_id)
            except (TypeError, ValueError):
                return None

        try:
            resolved_tenant_id = resolve_id_to_int(tenant_id)
        except (TypeError, ValueError):
            return None

        # Only allow fetching own goals unless same user
        if target_user_id != user.id:
            return None

        start_d: date | None = None
        end_d: date | None = None
        if quarter:
            service = DashboardQueriesService()
            try:
                start_d, end_d = service._parse_quarter(quarter)
            except ValueError:
                pass
        if start_d is None and start_date is not None:
            start_d = parse_iso_date_optional(start_date, "startDate")
        if end_d is None and end_date is not None:
            end_d = parse_iso_date_optional(end_date, "endDate")

        viewer = await resolve_ba_viewer(info)

        def _load_goals() -> types.Goal | None:
            has_access = tenant_models.TenantedUser.objects.filter(
                user=user,
                tenant_id=resolved_tenant_id,
                is_active=True,
            ).exists()
            if not has_access:
                return None

            goal_model = get_goals(resolved_tenant_id, target_user_id, year)
            if goal_model is None:
                return None

            current: dict | None = None
            if start_d is not None and end_d is not None:
                current = get_current_values_for_user(
                    resolved_tenant_id, target_user_id, start_d, end_d
                )
            return _goal_model_to_graphql(goal_model, viewer, current)

        return await run_offthread(_load_goals)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def goals_list(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        year: int | None = None,
        user_id: strawberry.ID | None = None,
    ) -> list[types.Goal]:
        """
        List goals for a tenant.

        - if userId is provided, returns goals for that user
        - if userId is not provided, returns all goals for the tenant

        Tenant-scoped: a client/non-admin only sees goals for a tenant they
        actually belong to (a supplied ``tenantId`` for another brand is
        rejected -> ``[]``), so a client can't read another tenant's users'
        goals + names. A distributor login sees its own goals only. Admins ->
        any tenant. Never raises past the auth gate.
        """
        from .dashboard_scope import DashboardScope

        try:
            resolved_tenant_id = await DashboardScope().resolve_scoped_tenant_id(
                info, tenant_id
            )
        except Exception:  # noqa: BLE001
            return []
        if not resolved_tenant_id:
            return []
        distributor_ids = await caller_distributor_ids(info, resolved_tenant_id)

        target_user_id: int | None = None
        if user_id is not None:
            try:
                target_user_id = resolve_id_to_int(user_id)
            except (TypeError, ValueError):
                return []

        viewer = await resolve_ba_viewer(info)

        def _load_goals_list() -> list[types.Goal]:
            queryset = tenant_models.Goal.objects.filter(
                tenant_id=resolved_tenant_id
            ).select_related("user")
            if distributor_ids:
                queryset = queryset.filter(user_id=info.context.request.user.id)
            if year is not None:
                queryset = queryset.filter(year=year)
            if target_user_id is not None:
                queryset = queryset.filter(user_id=target_user_id)
            goal_models = list(queryset.order_by("-year", "user_id"))
            return [
                _goal_model_to_graphql(goal_model, viewer)
                for goal_model in goal_models
            ]

        return await run_offthread(_load_goals_list)
