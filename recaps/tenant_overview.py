"""Tenant-wide activity overview for the freeform Q&A feature.

This is the client-level sibling of :mod:`recaps.report_service` (which
rolls up ONE :class:`events.models.Request` into a campaign report). Here
we summarize a *whole tenant's* program — every campaign, every event,
every recap — into a single compact plaintext block that
:func:`recaps.report_types.tenant_ai_answer` hands to OpenAI as the only
source of truth for the model's answer.

Design rules:

* **Efficient ORM aggregation, never load every recap into Python.** The
  headline counts and the summable KPIs come from ``Count`` / ``Sum``
  annotations evaluated in the database. A tenant with 50k recaps does
  NOT pull 50k rows into the request process. The only rows we ever
  materialize are the small, hard-capped tails: the ten most recent
  events and (where they can't be summed in SQL) the KPI-relevant
  custom-field VALUE rows + the recent consumer quotes.
* **Mirror the per-campaign KPI math.** The same nine KPIs
  ``report_service`` sums per campaign (consumers_reached,
  samples_distributed, products_sold, cans_sold, packs_sold,
  total_engagements, first_time_consumers, brand_aware_consumers,
  willing_to_purchase) are summed here across BOTH recap shapes — legacy
  :class:`recaps.models.Recap` (typed columns + the consumer/sample
  children) and custom-template :class:`recaps.models.CustomRecap` (one
  typed column + free-text ``CustomFieldValue`` rows, label-matched with
  the exact rules ``report_service`` / ``recaps.types`` use) — so the
  tenant block agrees with the campaign reports.
* **Bounded output regardless of tenant size.** Counts and sums are O(1)
  lines. The recent-events and quotes sections are hard-capped
  (:data:`MAX_RECENT_EVENTS` / :data:`MAX_RECENT_QUOTES`), and each quote
  is length-trimmed, so the whole block stays a few dozen lines and the
  AI prompt stays small whether the tenant ran 3 events or 30,000.

Everything here is synchronous Django ORM — the GraphQL resolver wraps the
single entry point :func:`build_tenant_overview` in ``sync_to_async``.
"""

from __future__ import annotations

from utils.text_clip import clip_words
import json
import re
from dataclasses import asdict, dataclass, fields as dataclass_fields
from datetime import date, timedelta
from collections.abc import Iterable
from typing import cast

from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q, Sum, TextField, Value
from django.db.models.functions import Coalesce, NullIf, TruncMonth
from django.utils import timezone

from events.cancelled import live_event_q
from events.distributor_scope import event_distributor_q, recap_distributor_q
from events.models import Event, Request
from recaps.models import (
    ConsumerEngagements,
    ConsumerFeedback,
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
)
from recaps import metric_mapping
from recaps.aggregates import client_counted_q, exclude_non_aggregate_recaps
from recaps.period_change import previous_window
from recaps.report_service import (
    _confirmed_metrics_for,
    _format_date_range,
    _leading_int,
)
from recaps.types import (
    _consumers_sampled_from_fields,
    _is_dry_demo_from_fields,
    _people_engaged_from_fields,
    _samples_given_from_fields,
    _sold_unit_lines,
    _sold_units_from_fields,
)
from tenants.models import Tenant

# Hard caps so the prompt stays small no matter how big the tenant is.
MAX_RECENT_EVENTS = 10
MAX_RECENT_QUOTES = 10

# Trim any single quote so one rambling note can't dominate the block.
MAX_QUOTE_CHARS = 240

# How many trailing calendar months the monthly trend covers. Bounding the
# window keeps the structured KPI query's GROUP BY result to <=12 rows
# regardless of how long the tenant has been active.
MONTHLY_TREND_MONTHS = 12


@dataclass(frozen=True)
class TenantKpiTotals:
    """The nine summable per-tenant KPIs — the single source of truth.

    Identical field set to the per-campaign ``CampaignReportKpis`` KPI
    block. Produced once by :func:`tenant_kpi_totals` (legacy ``Recap`` +
    custom ``CustomRecap``, summed field-by-field) and consumed by BOTH the
    plaintext :func:`build_tenant_overview` (the text Q&A) and the
    structured ``tenantKpis`` GraphQL resolver, so the two can never drift.
    """

    consumers_reached: int = 0
    samples_distributed: int = 0
    products_sold: int = 0
    cans_sold: int = 0
    packs_sold: int = 0
    total_engagements: int = 0
    first_time_consumers: int = 0
    brand_aware_consumers: int = 0
    willing_to_purchase: int = 0


@dataclass(frozen=True)
class TenantKpiMonth:
    """One calendar month of a tenant's activity for the trend chart.

    ``month`` is ``"YYYY-MM"``. ``recaps`` / ``engagements`` / ``samples``
    are database aggregates over that month (see :func:`tenant_monthly_trend`).
    """

    month: str
    recaps: int = 0
    engagements: int = 0
    samples: int = 0
    consumers_sampled: int = 0
    units_sold: int = 0


def _sum(queryset, field: str) -> int:
    """Database-side ``Sum`` of one nullable integer column, coerced to int.

    Returns 0 for an empty queryset / all-null column (``Sum`` yields
    ``None`` there). The aggregation runs in Postgres — the rows never
    enter Python.
    """
    total = queryset.aggregate(_t=Sum(field))["_t"]
    return int(total or 0)


def _inclusive_dates_to_window(
    start: date | None, end: date | None
) -> tuple | None:
    """Half-open ``[start, end)`` from inclusive calendar dates.

    Both sides may be ``None`` (→ ``None`` = all-time). One-sided windows
    are supported: open start uses a far-past floor so ``_filter_event_window``
    still gets a ``(start, end)`` pair; open end leaves ``end=None``.
    """
    if start is None and end is None:
        return None
    anchor = timezone.now().replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if start is None:
        start_dt = anchor.replace(year=2000, month=1, day=1)
    else:
        start_dt = anchor.replace(
            year=start.year, month=start.month, day=start.day
        )
    if end is None:
        return start_dt, None
    end_dt = anchor.replace(
        year=end.year, month=end.month, day=end.day
    ) + timedelta(days=1)
    return start_dt, end_dt


def _coerce_event_window(
    year: int | None = None,
    start: date | None = None,
    end: date | None = None,
) -> tuple | None:
    """Prefer explicit inclusive dates over calendar ``year``; else all-time.

    Insights page ranges pass ``start``/``end``. Year-scoped callers keep
    using ``year``. Explicit dates win when both are provided so a 30d
    window never accidentally expands to the whole year.
    """
    if start is not None or end is not None:
        return _inclusive_dates_to_window(start, end)
    if year is not None:
        return _year_bounds(year)
    return None


def _year_bounds(year: int) -> tuple:
    """Half-open, timezone-aware ``[start, end)`` for calendar ``year``.

    ``start`` is Jan 1 00:00 of ``year`` and ``end`` is Jan 1 00:00 of the
    NEXT year, both in the active timezone (built off ``timezone.now()`` so
    they carry the same tzinfo the rest of this module uses). Half-open so a
    ``created_at`` exactly at the year boundary lands in exactly one year
    (``__gte start`` / ``__lt end``).
    """
    anchor = timezone.now().replace(
        month=1, day=1, hour=0, minute=0, second=0, microsecond=0
    )
    start = anchor.replace(year=year)
    end = anchor.replace(year=year + 1)
    return start, end


def _filter_window(queryset, date_field: str, window: tuple | None):
    """Narrow ``queryset`` to ``date_field`` within a half-open ``window``.

    ``window`` is a ``(start, end)`` pair of tz-aware datetimes (the shape
    :func:`_year_bounds` returns) applied as ``date_field__gte=start`` /
    ``date_field__lt=end`` — the SAME field/lookup convention
    :func:`_filter_year` has always used, factored out so the period
    comparison can window by an arbitrary ``[start, end)`` (a month,
    quarter, or year) and still reconcile exactly with
    :func:`tenant_kpi_totals`. ``window=None`` returns the queryset
    UNTOUCHED — the all-time path that keeps the byte-for-byte SQL the
    Ask-AI / Insights callers depend on.
    """
    if window is None:
        return queryset
    start, end = window
    return queryset.filter(
        **{f"{date_field}__gte": start, f"{date_field}__lt": end}
    )


def _filter_year(queryset, date_field: str, year: int | None):
    """Narrow ``queryset`` to ``date_field`` within calendar ``year``.

    ``year=None`` is the all-time path: the queryset is returned UNTOUCHED
    (no extra ``WHERE`` clause), so callers that pass no year keep their
    exact previous SQL — this is what preserves the byte-for-byte all-time
    behavior the Ask-AI and Insights callers depend on. When a year is
    given, apply the half-open :func:`_year_bounds` window on ``date_field``.

    A thin wrapper over :func:`_filter_window`: a year is just the
    :func:`_year_bounds` ``[start, end)`` window, so the period comparison
    (which windows by month/quarter/year) and the year filter share one
    field/lookup code path and can never drift.
    """
    window = None if year is None else _year_bounds(year)
    return _filter_window(queryset, date_field, window)


def _event_date_expr(prefix: str):
    """The effective EVENT datetime used to window a row, as a DB expression.

    Coalesces the event's own ``date``, then its ``start_time``, then its
    request's ``date`` — the SAME three fields, in the same priority, the
    Event Dashboard hero windows on (``tenants/dashboard/queries.py``). Using
    it here puts the tenant-KPI rollup on the same basis as the hero and the
    per-campaign reports: a row counts toward the period its EVENT happened
    in, not the period its recap row was created/imported in (``created_at``,
    which drifts for backfilled data and made "this year" read lower than a
    30-day window).

    ``prefix`` is the ORM path from the row to its Event:
      * ``""``                       on Event itself
      * ``"event__"``                on Recap / CustomRecap
      * ``"recap__event__"``         on ConsumerEngagements / ProductSamples
      * ``"custom_recap__event__"``  on CustomRecap children / CustomFieldValue
    """
    return Coalesce(
        f"{prefix}date", f"{prefix}start_time", f"{prefix}request__date"
    )


def _filter_event_window(
    queryset,
    prefix: str,
    window: tuple | None,
    *,
    include_non_aggregate: bool = False,
    include_off_dashboard: bool = False,
):
    """Narrow ``queryset`` to rows whose effective EVENT date is in ``window``.

    ``window`` is a half-open ``(start, end)`` pair of tz-aware datetimes (or
    ``(start, None)`` for an open-ended floor, which the trailing trend uses).
    ``window=None`` returns the queryset UNTOUCHED — the all-time path, so
    all-time totals are unchanged by the event-date basis; only WINDOWED
    (year / quarter / month / week) queries move off ``created_at``. Rows
    whose event has none of date/start_time/request.date are excluded (no
    date to place them in a period — same as the hero).

    Events flagged ``exclude_from_dashboard`` are dropped from EVERY path
    (windowed AND all-time), since every dashboard/report queryset funnels
    through here — a one-off event in a different campaign phase/market
    shouldn't skew a program's KPIs, metro breakdown, or geo map. ``default
    False`` makes this a no-op for every normal event.
    ``include_off_dashboard`` is only for a list of events that Ignite staff
    work from, never for a total or anything a brand reads.
    """
    if not include_off_dashboard:
        queryset = queryset.filter(**{f"{prefix}exclude_from_dashboard": False})
    # Drop recaps whose parent Request was soft-deleted. deleteRequest
    # (events.mutations) only sets Request.deleted_at — it deliberately leaves
    # the linked Event + Recap/CustomRecap rows intact — so a "deleted" test
    # event's recap otherwise keeps counting in every KPI, count, monthly
    # trend, and geo figure (Kyle: built a Brew Dr. test event+recap, deleted
    # it, dashboard still showed 100/100/100 · 1 event/1 recap). Standalone
    # events (no request) are KEPT, mirroring events.queries.EventQueriesService
    # (`request__isnull=True OR request__deleted_at__isnull=True`). Unconditional
    # (applies to the all-time path too), like the exclude_from_dashboard filter
    # above — a deleted request should never resurface, windowed or not.
    queryset = queryset.filter(live_event_q(prefix))
    # 3rd-party / agency recaps (exclude_from_aggregates) stay in Recaps but
    # never roll into a total — every Insights path funnels through here.
    # ``include_non_aggregate`` is only for the KPI explanation
    # (:mod:`recaps.kpi_explain`), which reports what those recaps WOULD add.
    if not include_non_aggregate:
        queryset = exclude_non_aggregate_recaps(queryset, prefix)
    if window is None:
        return queryset
    start, end = window
    qs = queryset.annotate(_evtdate=_event_date_expr(prefix)).filter(
        _evtdate__gte=start
    )
    if end is not None:
        qs = qs.filter(_evtdate__lt=end)
    return qs


def _approved_only(queryset, approved_prefix: str):
    """Keep only admin-approved recaps (or rows joined through them).

    Insights / tenantKpis must not count Needs-review submits — clients only
    see approved recaps, and Program KPIs should match that honesty bar.
    ``approved_prefix`` is the ORM path to the Recap/CustomRecap ``approved``
    flag (``""`` on Recap/CustomRecap itself, ``"recap__"`` /
    ``"custom_recap__"`` on children).
    """
    return queryset.filter(client_counted_q(approved_prefix))


# Which recaps a KPI read covers. "counted" is the only scope any tile uses;
# the other two exist so the KPI explanation (recaps.kpi_explain) can say what
# the recaps a tile leaves out would add, through the SAME aggregation code.
SCOPE_COUNTED = "counted"
SCOPE_PENDING = "pending"
SCOPE_NON_AGGREGATE = "non_aggregate"


def _scoped_rows(queryset, prefix: str, window: tuple | None, recap_prefix: str, scope: str):
    """Window + recap-scope filter for one KPI source queryset.

    ``SCOPE_COUNTED`` is exactly ``_approved_only(_filter_event_window(...))``
    — the tile path, unchanged SQL. ``SCOPE_PENDING`` keeps recaps waiting
    for approval (not approved, not archived). ``SCOPE_NON_AGGREGATE`` keeps
    custom recaps flagged ``exclude_from_aggregates`` (not archived); legacy
    recaps have no such flag, so callers skip them for that scope.
    """
    if scope == SCOPE_COUNTED:
        return _approved_only(_filter_event_window(queryset, prefix, window), recap_prefix)
    if scope == SCOPE_PENDING:
        return _filter_event_window(queryset, prefix, window).filter(
            **{f"{recap_prefix}approved": False, f"{recap_prefix}archived_at__isnull": True}
        )
    if scope == SCOPE_NON_AGGREGATE:
        return _filter_event_window(
            queryset, prefix, window, include_non_aggregate=True
        ).filter(
            **{
                f"{recap_prefix}exclude_from_aggregates": True,
                f"{recap_prefix}archived_at__isnull": True,
            }
        )
    raise ValueError(f"unknown KPI scope {scope!r}")


def _filter_event_year(queryset, prefix: str, year: int | None):
    """Narrow ``queryset`` to rows whose effective EVENT date is in ``year``.

    The event-date sibling of :func:`_filter_year`: a calendar year is just
    the :func:`_year_bounds` ``[start, end)`` window applied on the coalesced
    event date (:func:`_event_date_expr`) instead of ``created_at``.
    ``year=None`` returns the queryset UNTOUCHED (all-time), so all-time
    rollups keep their exact previous SQL — only windowed reads move onto the
    event-date basis, matching the hero + program KPIs (#839).
    """
    window = None if year is None else _year_bounds(year)
    return _filter_event_window(queryset, prefix, window)


def _apply_recap_territory_and_distributor(
    queryset,
    *,
    is_custom: bool,
    recap_prefix: str = "",
    event_prefix: str = "event__",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    if not states and not chains and not distributor_ids:
        return queryset
    from events.distributor_scope import recap_distributor_q
    from utils.graphql.territory import recap_chains_q, recap_states_q

    st_q = recap_states_q(
        states, recap_prefix=recap_prefix, event_prefix=event_prefix
    )
    if st_q is not None:
        queryset = queryset.filter(st_q)
    ch_q = recap_chains_q(
        chains,
        is_custom=is_custom,
        recap_prefix=recap_prefix,
        event_prefix=event_prefix,
    )
    if ch_q is not None:
        queryset = queryset.filter(ch_q)
    if distributor_ids:
        queryset = queryset.filter(
            recap_distributor_q(distributor_ids, event_prefix=event_prefix)
        )
    return queryset


def _apply_request_territory_and_distributor(
    queryset,
    *,
    prefix: str = "",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    if not states and not chains and not distributor_ids:
        return queryset
    from utils.graphql.territory import request_chains_q, request_states_q

    st_q = request_states_q(states, prefix=prefix)
    if st_q is not None:
        queryset = queryset.filter(st_q)
    ch_q = request_chains_q(chains, prefix=prefix)
    if ch_q is not None:
        queryset = queryset.filter(ch_q)
    if distributor_ids:
        queryset = queryset.filter(**{f"{prefix}distributor_id__in": distributor_ids})
    return queryset


def _legacy_kpis_window(
    tenant_id: int,
    window: tuple | None,
    *,
    scope: str = SCOPE_COUNTED,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, int]:
    """Sum the legacy :class:`recaps.models.Recap` KPIs over a ``[start, end)``.

    The window-based core of :func:`_legacy_kpis`. Recap has no direct
    tenant FK, so every queryset is scoped through the event
    (``…__event__tenant_id`` / ``event__tenant_id``) — the same join
    ``tenants.insights`` and the recap lists use. Each line is a single
    aggregate query; no Recap row is loaded into Python.

    ``window`` is a ``(start, end)`` half-open pair applied per-source on the
    effective EVENT date (see :func:`_filter_event_window` — event date /
    start_time / request date, the same basis as the hero), or ``None`` for
    the all-time path that leaves every queryset untouched. The period
    comparison passes a month /
    quarter / year window here so its figures reconcile with
    :func:`tenant_kpi_totals` for the matching window.
    """
    if scope == SCOPE_NON_AGGREGATE:
        # Legacy recaps carry no exclude_from_aggregates flag.
        return {key: 0 for key in _LEGACY_KPI_KEYS}
    recaps = _apply_recap_territory_and_distributor(
        _scoped_rows(
            Recap.objects.filter(event__tenant_id=tenant_id), "event__", window, "", scope
        ),
        is_custom=False,
        recap_prefix="",
        event_prefix="event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    engagements = _apply_recap_territory_and_distributor(
        _scoped_rows(
            ConsumerEngagements.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
            window,
            "recap__",
            scope,
        ),
        is_custom=False,
        recap_prefix="recap__",
        event_prefix="recap__event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    samples = _apply_recap_territory_and_distributor(
        _scoped_rows(
            ProductSamples.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
            window,
            "recap__",
            scope,
        ),
        is_custom=False,
        recap_prefix="recap__",
        event_prefix="recap__event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    recap_agg = recaps.aggregate(
        total_engagements=Coalesce(Sum("total_engagements"), 0),
        products_sold=Coalesce(Sum("products_sold"), 0),
        cans_sold=Coalesce(Sum("total_cans_sold"), 0),
        packs_sold=Coalesce(Sum("total_packs_sold"), 0),
    )
    eng_agg = engagements.aggregate(
        consumers_reached=Coalesce(Sum("total_consumer"), 0),
        first_time_consumers=Coalesce(Sum("first_time_consumers"), 0),
        brand_aware_consumers=Coalesce(Sum("brand_aware_consumers"), 0),
        willing_to_purchase=Coalesce(Sum("willing_to_purchase_consumers"), 0),
    )
    consumers_reached = int(eng_agg["consumers_reached"] or 0)
    return {
        "total_engagements": int(recap_agg["total_engagements"] or 0),
        "products_sold": int(recap_agg["products_sold"] or 0),
        "cans_sold": int(recap_agg["cans_sold"] or 0),
        "packs_sold": int(recap_agg["packs_sold"] or 0),
        "consumers_reached": consumers_reached,
        "first_time_consumers": int(eng_agg["first_time_consumers"] or 0),
        "brand_aware_consumers": int(eng_agg["brand_aware_consumers"] or 0),
        "willing_to_purchase": int(eng_agg["willing_to_purchase"] or 0),
        # Samples distributed = consumers sampled (kyle's rule: one sample per
        # person sampled). Fall back to the structured ProductSamples quantity
        # only for a tenant that logs no consumer count.
        "samples_distributed": consumers_reached or _sum(samples, "quantity"),
    }


_LEGACY_KPI_KEYS = (
    "total_engagements",
    "products_sold",
    "cans_sold",
    "packs_sold",
    "consumers_reached",
    "first_time_consumers",
    "brand_aware_consumers",
    "willing_to_purchase",
    "samples_distributed",
)


def _legacy_kpis(tenant_id: int, year: int | None = None) -> dict[str, int]:
    """Sum the legacy :class:`recaps.models.Recap` KPIs for one tenant/year.

    The calendar-year wrapper over :func:`_legacy_kpis_window`: ``year``
    becomes its :func:`_year_bounds` window (``year=None`` → no window,
    untouched all-time SQL), so the year filter and the period comparison
    share one aggregation code path and can never drift.
    """
    window = None if year is None else _year_bounds(year)
    return _legacy_kpis_window(tenant_id, window)


# Custom recaps keep most KPIs as free-text CustomFieldValue rows keyed by
# the field NAME. They can't be summed in SQL, so we pull ONLY the
# KPI-relevant value rows (filtered by a name regex in the DB) and parse
# them in Python — a bounded slice, not the full recap tree. The patterns
# mirror recaps.report_service._custom_engagement_totals +
# recaps.types._sold_units_from_fields / _consumers_sampled_from_fields.
_CUSTOM_KPI_NAME_RE = re.compile(
    r"consumers? sampled|first time|knew about|willing to purchase"
    # The other two wordings recaps.types._CONSUMERS_SAMPLED_RE accepts.
    # Without them a field worded "How many TOTAL consumers did you sample?"
    # was dropped here, in SQL, before the matcher could count it: Liquid
    # Death's second template version lost ~28,000 consumers from the
    # by-week / by-store / by-state totals this way.
    r"|consumers? did you sample|consumers? did you interact"
    r"|cans?|packs?"
    # SOLD fallback vocabulary (mirror of recaps.types._SOLD_FALLBACK_RE):
    # non-drink tenants log sales as "...did consumers PURCHASE...",
    # "...bought...", or "...sold" with no cans/packs. This gate runs in SQL
    # BEFORE the per-recap matchers, so it MUST stay a SUPERSET of every
    # downstream matcher's vocabulary — otherwise rows are dropped before
    # _sold_units_from_fields sees them, which silently zeroed "Products Sold"
    # for Stone House Bread (bread). Intent rows ("willing to purchase") are
    # still fetched here but excluded from the sold total by _SOLD_EXCLUDE_RE.
    r"|sold|bought|purchase[ds]?"
    # Girl Beer vocabulary: demographics sampled totals + free-text
    # samples headline (see recaps.types._SAMPLED_TOTAL_RE/_SAMPLES_GIVEN_RE)
    r"|who sampled|samples? (given|distributed|handed)"
    # Dry demo flag and People engaged — the dry-demo CONV base.
    r"|dry ?demo|people engaged"
    # Engagement-led brand fallback vocabulary (mirror of
    # recaps.types._ENGAGED_FALLBACK_RE — Luckin Coffee, Bastion Buntin,
    # Brand Revolution, Breakaway, Dude Wipes, Sipli).
    r"|people\s+approached\s+and\s+engaged"
    r"|people\s+did\s+you\s+(?:\w+\s+)?interact"
    r"|consumer\s+interaction\s+count"
    r"|unique\s+people\s+served",
    re.IGNORECASE,
)


def _kpi_gate(tenant_id: int | None = None):
    """``(SQL name gate, confirmed map)`` for the KPI value-row readers.

    The gate is the name vocabulary, widened to every field staff confirmed
    (:mod:`recaps.metric_mapping`) — a confirmed field can be worded any way
    and must not be dropped in SQL before a matcher sees it. With nothing
    confirmed the gate is the bare name regex, as it always was.
    """
    confirmed = (
        _confirmed_metrics_for(tenant_id)
        if tenant_id is not None
        else _all_confirmed_metrics()
    )
    return metric_mapping.kpi_name_gate(_CUSTOM_KPI_NAME_RE.pattern, confirmed), confirmed


def kpi_field_map_for_templates(
    tenant_id: int,
    template_ids: set[int] | list[int] | None = None,
) -> dict[int, str]:
    """Pre-classify a tenant's KPI-relevant ``CustomField`` rows in Python so
    ``CustomFieldValue`` queries can run a zero-JOIN ``custom_field_id__in``
    B-tree index scan instead of ``JOIN recaps_customfield WHERE name ~* ...``.
    """
    from recaps.models import CustomField

    confirmed = _confirmed_metrics_for(tenant_id)
    q = Q(custom_recap_template__tenant_id=tenant_id)
    if template_ids:
        q |= Q(custom_recap_template_id__in=list(template_ids))
    if confirmed:
        q |= Q(id__in=list(confirmed))

    tagged_by_fid: dict[int, str] = {}
    for fid, fname in CustomField.objects.filter(q).values_list("id", "name"):
        if _CUSTOM_KPI_NAME_RE.search(fname or "") or fid in confirmed:
            tagged_by_fid[int(fid)] = metric_mapping.tag_name(fname, fid, confirmed)
    return tagged_by_fid


def _all_confirmed_metrics() -> dict:
    try:
        return metric_mapping.confirmed_metrics()
    except Exception:
        return {}


_AUDIENCE_KEYS = {
    metric_mapping.FIRST_TIME: "first_time_consumers",
    metric_mapping.BRAND_AWARE: "brand_aware_consumers",
    metric_mapping.WILLING_TO_BUY: "willing_to_purchase",
}


def _asks_first_time(name) -> bool:
    """True when this field is the recap's first-time count: confirmed as
    such, or (nobody has confirmed it) worded "first time"."""
    decided = metric_mapping.confirmed_metric_of(name)
    if decided is not None:
        return decided == metric_mapping.FIRST_TIME
    return "first time" in (name or "").lower()


def _add_audience_from_pairs(
    pairs: list[tuple[str | None, str | None]], out: dict[str, int]
) -> None:
    """Add one recap's first-time / brand-aware / willing-to-purchase counts."""
    for name, value in pairs:
        label = (name or "").lower()
        val = _leading_int(value)
        if val is None:
            continue
        decided = metric_mapping.confirmed_metric_of(name)
        if decided is not None:
            # Staff confirmed this field: count it by that, not by wording.
            key = _AUDIENCE_KEYS.get(decided)
            if key is not None:
                out[key] += val
            continue
        if "first time" in label:
            out["first_time_consumers"] += val
        elif "knew about" in label:
            out["brand_aware_consumers"] += val
        elif "willing to purchase" in label and "not" not in label:
            out["willing_to_purchase"] += val


def _custom_kpis_window(
    tenant_id: int,
    window: tuple | None,
    *,
    scope: str = SCOPE_COUNTED,
    trace: dict | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, int]:
    """Sum the custom-template :class:`recaps.models.CustomRecap` KPIs over a window.

    The window-based core of :func:`_custom_kpis`. ``total_engagements`` is
    a typed column → summed in the DB. The four consumer metrics + sold
    units live in free-text ``CustomFieldValue`` rows; we fetch only the
    KPI-relevant rows (``custom_field__name`` matched by
    :data:`_CUSTOM_KPI_NAME_RE` in SQL), grouped per recap, and apply the
    same label/parse rules the per-campaign report uses so the totals agree.
    We never load a CustomRecap object — only the matched (recap_id, name,
    value) value rows.

    ``window`` is a ``(start, end)`` half-open pair applied per-source on the
    effective EVENT date (see :func:`_filter_event_window`; the custom value
    rows are windowed via ``custom_recap__event__``, consistent with the
    structured sums and the monthly trend), or ``None`` for the all-time path
    that leaves every queryset untouched. The period comparison passes a month
    / quarter / year window here so its figures reconcile with
    :func:`tenant_kpi_totals` for the matching window.
    """
    out = {
        "total_engagements": _sum(
            _apply_recap_territory_and_distributor(
                _scoped_rows(
                    CustomRecap.objects.filter(tenant_id=tenant_id),
                    "event__",
                    window,
                    "",
                    scope,
                ),
                is_custom=True,
                recap_prefix="",
                event_prefix="event__",
                states=states,
                chains=chains,
                distributor_ids=distributor_ids,
            ),
            "total_engagements",
        ),
        "consumers_reached": 0,
        "first_time_consumers": 0,
        "brand_aware_consumers": 0,
        "willing_to_purchase": 0,
        "products_sold": 0,
        "cans_sold": 0,
        "packs_sold": 0,
        "samples_distributed": 0,
    }

    # Structured custom samples sum cleanly in SQL.
    structured_samples = _sum(
        _apply_recap_territory_and_distributor(
            _scoped_rows(
                CustomRecapProductSample.objects.filter(custom_recap__tenant_id=tenant_id),
                "custom_recap__event__",
                window,
                "custom_recap__",
                scope,
            ),
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        ),
        "quantity",
    )

    # Zero-JOIN B-tree scan on pre-classified KPI field IDs instead of regex JOIN on CustomField.
    tagged_by_fid = kpi_field_map_for_templates(tenant_id)
    per_recap: dict[int, list[tuple[str | None, str | None]]] = {}
    if tagged_by_fid:
        rows = (
            _apply_recap_territory_and_distributor(
                _scoped_rows(
                    CustomFieldValue.objects.filter(
                        custom_field_id__in=list(tagged_by_fid),
                        custom_recap__tenant_id=tenant_id,
                    ),
                    "custom_recap__event__",
                    window,
                    "custom_recap__",
                    scope,
                ),
                is_custom=True,
                recap_prefix="custom_recap__",
                event_prefix="custom_recap__event__",
                states=states,
                chains=chains,
                distributor_ids=distributor_ids,
            )
            .values_list("custom_recap_id", "custom_field_id", "value")
            .order_by("custom_recap_id")
        )
        for recap_id, field_id, value in rows.iterator():
            per_recap.setdefault(recap_id, []).append(
                (tagged_by_fid.get(int(field_id)), value)
            )

    sampled_total = 0
    samples_given_total = 0
    for pairs in per_recap.values():
        _add_audience_from_pairs(pairs, out)

        consumers_sampled = _consumers_sampled_from_fields(pairs)
        if consumers_sampled is not None:
            out["consumers_reached"] += int(consumers_sampled)
            sampled_total += int(consumers_sampled)

        samples_given = _samples_given_from_fields(pairs)
        if samples_given is not None:
            samples_given_total += int(samples_given)

        sold_lines = _sold_unit_lines(pairs)
        if sold_lines:
            out["products_sold"] += sum(count for _, count in sold_lines)
            for name, count in sold_lines:
                decided = metric_mapping.confirmed_metric_of(name)
                if decided is not None:
                    if decided == metric_mapping.UNITS_SOLD_SINGLE:
                        out["cans_sold"] += count
                    elif decided == metric_mapping.UNITS_SOLD_PACK:
                        out["packs_sold"] += count
                elif _CANS_RE.search(name):
                    out["cans_sold"] += count
                elif _PACKS_RE.search(name):
                    out["packs_sold"] += count

    # Samples distributed = consumers sampled (kyle's rule: one sample per
    # person sampled, fleet-wide). `out["consumers_reached"]` is the summed
    # "consumers sampled" headline; fall back to the explicit "samples given
    # out" free-text headline, then structured per-SKU quantities, only when a
    # template logs no consumers-sampled count.
    out["samples_distributed"] = (
        out["consumers_reached"] or samples_given_total or structured_samples
    )
    if trace is not None:
        # The explanation re-reads each recap's (name, value) pairs with the
        # same matchers; it never re-queries or re-gates the rows.
        trace["per_recap"] = per_recap
        trace["structured_samples"] = structured_samples
        trace["samples_given_total"] = samples_given_total
    return out


def _custom_kpis(tenant_id: int, year: int | None = None) -> dict[str, int]:
    """Sum the custom :class:`recaps.models.CustomRecap` KPIs for one tenant/year.

    The calendar-year wrapper over :func:`_custom_kpis_window`: ``year``
    becomes its :func:`_year_bounds` window (``year=None`` → no window,
    untouched all-time SQL), so the year filter and the period comparison
    share one aggregation code path and can never drift.
    """
    window = None if year is None else _year_bounds(year)
    return _custom_kpis_window(tenant_id, window)


def _tenant_kpi_totals_window(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantKpiTotals:
    """Legacy + custom KPI totals over a ``[start, end)`` window, field-by-field.

    The window-based core of :func:`tenant_kpi_totals`: sums the legacy and
    custom KPIs over the same ``window`` and adds them field-by-field.
    ``window=None`` is the all-time roll-up. The period comparison calls
    this once per period; the public :func:`tenant_kpi_totals` is the
    calendar-year wrapper, so a comparison period and a year filter over the
    same span return identical totals.
    """
    legacy = _legacy_kpis_window(
        tenant_id,
        window,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    custom = _custom_kpis_window(
        tenant_id,
        window,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    return TenantKpiTotals(
        **{
            f.name: int(legacy.get(f.name, 0)) + int(custom.get(f.name, 0))
            for f in dataclass_fields(TenantKpiTotals)
        }
    )


def tenant_kpi_totals(
    tenant_id: int,
    year: int | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> TenantKpiTotals:
    """Legacy + custom KPI totals for one tenant, summed field-by-field.

    THE single source of truth for this tenant's nine summable KPIs. Both
    :func:`build_tenant_overview` (the plaintext Q&A block) and the
    structured ``tenantKpis`` GraphQL resolver call this, so the text and
    the chart numbers can never diverge. All sums are database aggregates
    (see :func:`_legacy_kpis` / :func:`_custom_kpis`); no recap row is
    loaded into Python beyond the bounded free-text custom value rows.

    ``year=None`` (the default, and what the Ask-AI overview + Insights
    callers pass) sums over ALL of the tenant's recaps unchanged. ``year=Y``
    restricts every underlying aggregate to recaps whose ``created_at`` falls
    in calendar year ``Y``.

    The calendar-year wrapper over :func:`_tenant_kpi_totals_window`, so the
    year filter and the period comparison share one aggregation code path.
    """
    window = None if year is None else _year_bounds(year)
    scope_kw: dict = {}
    if states:
        scope_kw["states"] = states
    if chains:
        scope_kw["chains"] = chains
    if distributor_ids:
        scope_kw["distributor_ids"] = distributor_ids
    return _tenant_kpi_totals_window(tenant_id, window, **scope_kw)


def _tenant_event_recap_counts_window(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[int, int]:
    """``(event_count, recap_count)`` over a ``[start, end)`` window — both COUNTs.

    THE definition of "Events" on every dashboard, report and email. Events =
    distinct events dated in the window with at least one approved,
    non-archived recap that counts toward totals. Two recaps on one event
    count once. Standalone events count. Deleted requests and events or
    recaps marked excluded do not.

    The window-based core of :func:`tenant_event_recap_counts`.
    ``recap_count`` unions BOTH shapes (legacy ``Recap`` joined through the
    event + custom ``CustomRecap`` via its direct tenant FK), exactly like
    the overview's headline. Each line is a single ``COUNT(*)``; no rows
    enter Python.

    ``window`` is a ``(start, end)`` half-open pair applied per-source on the
    effective EVENT date (see :func:`_filter_event_window` — events by their
    own date, each recap shape via ``event__`` — the same basis the totals
    and trend use), or ``None`` to leave every count unfiltered. The period
    comparison passes a month / quarter / year window here.
    """
    legacy_recaps = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                Recap.objects.filter(event__tenant_id=tenant_id), "event__", window
            ),
            "",
        ),
        is_custom=False,
        recap_prefix="",
        event_prefix="event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    custom_recaps = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                CustomRecap.objects.filter(tenant_id=tenant_id), "event__", window
            ),
            "",
        ),
        is_custom=True,
        recap_prefix="",
        event_prefix="event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    legacy_agg = legacy_recaps.aggregate(
        recaps=Count("id"),
        events=Count("event_id", distinct=True),
    )
    custom_agg = custom_recaps.aggregate(
        recaps=Count("id"),
        events=Count("event_id", distinct=True),
    )
    legacy_recap_count = int(legacy_agg["recaps"] or 0)
    custom_recap_count = int(custom_agg["recaps"] or 0)
    legacy_event_count = int(legacy_agg["events"] or 0)
    custom_event_count = int(custom_agg["events"] or 0)
    # "Events" = distinct events that actually produced an approved recap
    # across BOTH recap shapes (never transferring event_id lists into Python).
    # In the common single-shape case this stays strictly 2 aggregate queries;
    # when both legacy and custom recaps exist in-window, deduct shared events
    # via Exists so union semantics stay exact.
    if legacy_event_count and custom_event_count:
        overlap = (
            Event.objects.filter(tenant_id=tenant_id)
            .filter(
                Exists(legacy_recaps.filter(event_id=OuterRef("pk"))),
                Exists(custom_recaps.filter(event_id=OuterRef("pk"))),
            )
            .count()
        )
        event_count = legacy_event_count + custom_event_count - overlap
    else:
        event_count = legacy_event_count + custom_event_count
    return event_count, legacy_recap_count + custom_recap_count


def tenant_event_recap_counts(
    tenant_id: int,
    year: int | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[int, int]:
    """``(event_count, recap_count)`` for one tenant — both DB counts.

    Shared by :func:`build_tenant_overview` (the headline line) and the
    structured ``tenantKpis`` resolver so the ``events`` / ``recaps``
    figures match the text block. ``recap_count`` unions BOTH shapes
    (legacy ``Recap`` joined through the event + custom ``CustomRecap`` via
    its direct tenant FK), exactly like the overview's headline. Each line
    is a single ``COUNT(*)``; no rows enter Python.

    "Events" is defined in :func:`_tenant_event_recap_counts_window`. When
    ``year`` is given, both counts are narrowed to recaps whose event is
    dated in that calendar year; ``year=None`` counts all time.

    The calendar-year wrapper over :func:`_tenant_event_recap_counts_window`,
    so the year filter and the period comparison share one count code path.
    """
    window = None if year is None else _year_bounds(year)
    scope_kw: dict = {}
    if states:
        scope_kw["states"] = states
    if chains:
        scope_kw["chains"] = chains
    if distributor_ids:
        scope_kw["distributor_ids"] = distributor_ids
    return _tenant_event_recap_counts_window(tenant_id, window, **scope_kw)


# ---------------------------------------------------------------------------
# Period-over-period comparison ("this period vs last").
#
# The dashboard's ``tenantKpis`` only scopes by calendar YEAR, so the
# frontend cannot build a month-over-month (or quarter-over-quarter) delta on
# its own across the full nine-KPI set. ``tenant_kpi_comparison`` returns BOTH
# the most-recent-COMPLETE period and the one immediately before it, each as a
# full KPI roll-up, leaving the % deltas to the frontend.
#
# CRITICAL — complete periods only. We deliberately NEVER use the in-progress
# current month / quarter / year: comparing a partial current period against a
# full prior one manufactures a misleading drop (the same "-100% halted"
# partial-period distortion the Momentum insight bucket already had to correct
# for). So "current" is always the most recent period that has fully ELAPSED,
# and "previous" is the complete period before that.
# ---------------------------------------------------------------------------

# The period granularities ``tenant_kpi_comparison`` accepts.
COMPARISON_PERIODS = ("month", "quarter", "year")

# Abbreviated month names for the human labels ("May 2026"), indexed 1-12.
# Hard-coded (not ``strftime``) so the label is locale-independent and stable
# across environments.
_MONTH_ABBR = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _month_start(year: int, month: int):
    """Tz-aware midnight of the first day of ``year``-``month``.

    Built off ``timezone.now()`` so it carries the same tzinfo the rest of
    this module uses (matching :func:`_year_bounds`), then pinned to the
    given year/month. ``month`` is 1-12.
    """
    return timezone.now().replace(
        year=year,
        month=month,
        day=1,
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )


def _add_months(year: int, month: int, delta: int) -> tuple:
    """Shift the ``(year, month)`` pair by ``delta`` whole months (1-12 month).

    Pure integer math (no dateutil), the same approach
    :func:`_trend_window_start` uses: collapse to a month ordinal, add the
    delta, expand back. ``delta`` may be negative.
    """
    total = (year * 12 + (month - 1)) + delta
    y, m = divmod(total, 12)
    return y, m + 1


def _month_comparison_windows() -> tuple:
    """The two COMPLETE-month windows + labels: ``(cur_window, cur_label, prev_window, prev_label)``.

    "Current" is the most recent FULLY-ELAPSED calendar month — i.e. the
    month BEFORE the one ``now`` falls in (the current calendar month is
    still in progress, so it is never used). "Previous" is the month before
    that. Each window is the half-open ``[first-of-month, first-of-next)``
    pair, identical in shape to :func:`_year_bounds`, so the totals reconcile
    with :func:`tenant_kpi_totals`. E.g. for a mid-June-2026 "now":
    current = May 2026, previous = Apr 2026.
    """
    now = timezone.now()
    # Most recent complete month = one month before the current (in-progress) one.
    cur_y, cur_m = _add_months(now.year, now.month, -1)
    prev_y, prev_m = _add_months(cur_y, cur_m, -1)

    cur_start = _month_start(cur_y, cur_m)
    cur_end = _month_start(*_add_months(cur_y, cur_m, 1))
    prev_start = _month_start(prev_y, prev_m)
    prev_end = cur_start  # previous month ends where the current one begins

    cur_label = f"{_MONTH_ABBR[cur_m]} {cur_y}"
    prev_label = f"{_MONTH_ABBR[prev_m]} {prev_y}"
    return (cur_start, cur_end), cur_label, (prev_start, prev_end), prev_label


def _quarter_comparison_windows() -> tuple:
    """The two COMPLETE-quarter windows + labels.

    Quarters are Q1=Jan-Mar, Q2=Apr-Jun, Q3=Jul-Sep, Q4=Oct-Dec. "Current"
    is the most recent FULLY-ELAPSED quarter — the quarter BEFORE the one
    ``now`` falls in (the in-progress quarter is never used) — and "previous"
    is the quarter before that (rolling back across the year boundary as
    needed). Each window is the half-open ``[first-of-quarter,
    first-of-next-quarter)`` pair, so the totals reconcile with
    :func:`tenant_kpi_totals`. E.g. for a "now" in Q2 2026 (Apr-Jun):
    current = Q1 2026, previous = Q4 2025.
    """
    now = timezone.now()
    current_q = (now.month - 1) // 3  # 0-based index of the in-progress quarter
    # Most recent complete quarter = the one before the in-progress quarter.
    # Work in a 0-based "quarter ordinal" (year*4 + quarter_index) so the
    # year rollover is plain integer math.
    cur_ord = (now.year * 4 + current_q) - 1
    prev_ord = cur_ord - 1

    def _q_window_and_label(ordinal: int) -> tuple:
        y, q = divmod(ordinal, 4)  # q is 0-based (0..3)
        start_month = q * 3 + 1
        start = _month_start(y, start_month)
        end = _month_start(*_add_months(y, start_month, 3))
        return (start, end), f"Q{q + 1} {y}"

    cur_window, cur_label = _q_window_and_label(cur_ord)
    prev_window, prev_label = _q_window_and_label(prev_ord)
    return cur_window, cur_label, prev_window, prev_label


def _year_comparison_windows() -> tuple:
    """The two COMPLETE-year windows + labels.

    "Current" is the most recent FULLY-ELAPSED calendar year — i.e. LAST
    year, since the current calendar year is still in progress and is never
    used — and "previous" is the year before that. Each window is the
    half-open :func:`_year_bounds` pair, so the totals reconcile with
    ``tenant_kpi_totals(year=...)`` for the matching year. E.g. for a 2026
    "now": current = 2025, previous = 2024.
    """
    now = timezone.now()
    cur_year = now.year - 1
    prev_year = cur_year - 1
    return (
        _year_bounds(cur_year),
        str(cur_year),
        _year_bounds(prev_year),
        str(prev_year),
    )


# Dispatch table: granularity -> the function returning its two complete
# windows + labels. ``tenant_kpi_comparison`` looks the period up here.
_COMPARISON_WINDOW_BUILDERS = {
    "month": _month_comparison_windows,
    "quarter": _quarter_comparison_windows,
    "year": _year_comparison_windows,
}


def _period_totals(
    tenant_id: int,
    window: tuple,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """The full KPI roll-up for one period window as a plain dict.

    Combines the event/recap COUNTs and the nine summable KPIs over the SAME
    ``window``, reusing the window-based cores
    (:func:`_tenant_event_recap_counts_window` /
    :func:`_tenant_kpi_totals_window`) so a period's figures reconcile with
    :func:`tenant_kpi_totals` for a matching span. Returns the eleven keys
    the ``TenantKpiTotals`` GraphQL type carries (``events`` / ``recaps`` +
    the nine KPI fields).
    """
    scope_kw: dict = {}
    if states:
        scope_kw["states"] = states
    if chains:
        scope_kw["chains"] = chains
    if distributor_ids:
        scope_kw["distributor_ids"] = distributor_ids
    event_count, recap_count = _tenant_event_recap_counts_window(
        tenant_id, window, **scope_kw
    )
    totals = _tenant_kpi_totals_window(tenant_id, window, **scope_kw)
    out = {"events": event_count, "recaps": recap_count}
    for f in dataclass_fields(TenantKpiTotals):
        out[f.name] = int(getattr(totals, f.name, 0) or 0)
    return out


def tenant_kpi_comparison(
    tenant_id: int,
    period: str = "month",
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """"This period vs last" KPI deltas for one tenant — both periods, full set.

    Picks the most recent COMPLETE period of the requested granularity and
    the complete period immediately before it, then computes the FULL KPI
    roll-up (event/recap counts + the nine summable KPIs, the same set as
    :func:`tenant_kpi_totals`) for BOTH, scoped to each period's half-open
    ``created_at`` window. The frontend computes the % deltas from the two.

    ``period`` is one of :data:`COMPARISON_PERIODS` (``"month"`` /
    ``"quarter"`` / ``"year"``); anything else falls back to ``"month"``.
    With ``start`` and ``end`` (inclusive event dates) the period is those
    dates instead, compared with
    :func:`recaps.period_change.previous_window`, and ``period`` reads back
    ``"dates"``.

    COMPLETE periods only — see the module comment above: "current" is the
    most recent period that has fully ELAPSED (never the in-progress current
    month/quarter/year, which would manufacture a false drop), and
    "previous" is the complete period before it. For a mid-June-2026 "now":

    * ``month``   → current "May 2026", previous "Apr 2026"
    * ``quarter`` → current "Q1 2026", previous "Q4 2025"
    * ``year``    → current "2025", previous "2024"

    Returns a plain dict (no framework types) the resolver maps onto
    ``TenantKpiComparison``::

        {
            "period": "month",
            "current_label": "May 2026",
            "previous_label": "Apr 2026",
            "current":  {<events, recaps, + nine KPIs>},
            "previous": {<events, recaps, + nine KPIs>},
        }

    All figures are database aggregates over the bounded windows (no recap
    row materialized beyond the small free-text custom value rows
    :func:`_custom_kpis_window` already pulls), so the cost is independent of
    tenant size.
    """
    if start is not None and end is not None:
        period = "dates"
        prev_start, prev_end = previous_window(start, end)
        cur_window = cast(tuple, _inclusive_dates_to_window(start, end))
        prev_window = cast(tuple, _inclusive_dates_to_window(prev_start, prev_end))
        cur_label = date_range_label(start, end)
        prev_label = date_range_label(prev_start, prev_end)
    else:
        if period not in _COMPARISON_WINDOW_BUILDERS:
            period = "month"
        builder = _COMPARISON_WINDOW_BUILDERS[period]
        cur_window, cur_label, prev_window, prev_label = builder()
    scope_kw: dict = {}
    if states:
        scope_kw["states"] = states
    if chains:
        scope_kw["chains"] = chains
    if distributor_ids:
        scope_kw["distributor_ids"] = distributor_ids
    current = _period_totals(tenant_id, cur_window, **scope_kw)
    previous = _period_totals(tenant_id, prev_window, **scope_kw)
    if tenant_trend_program(tenant_id) == Tenant.TREND_SERIES_SALES:
        current["program"] = sales_program_metrics(
            tenant_id, *window_to_inclusive_dates(cur_window), **scope_kw
        )
        previous["program"] = sales_program_metrics(
            tenant_id, *window_to_inclusive_dates(prev_window), **scope_kw
        )
    prev_recaps = (previous.get("program") or previous)["recaps"]
    cur_recaps = (current.get("program") or current)["recaps"]
    months = []
    if start is not None and end is not None:
        trend = tenant_monthly_trend(
            tenant_id, dates=(start, end), sales="program" in current, **scope_kw
        )
        months = [asdict(m) for m in trend]
    return {
        "period": period,
        "current_label": cur_label,
        "previous_label": prev_label,
        "current": current,
        "previous": previous,
        "months": months,
        "sparse_note": sparse_base_note(
            (prev_label, int(prev_recaps)), (cur_label, int(cur_recaps))
        ),
    }


def _trend_window_start():
    """First day (midnight, tz-aware) of the oldest month in the trend.

    Anchored to *now* so the window is the current month plus the
    preceding ``MONTHLY_TREND_MONTHS - 1`` — e.g. with 12 and a May 2026
    "now", it starts at 2026-06-01 minus 12 months = 2025-06-01. We floor
    to the first of the month so ``TruncMonth`` buckets line up with the
    window edge.
    """
    now = timezone.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    # Step back (MONTHLY_TREND_MONTHS - 1) whole months from this month's
    # first day, doing the year/month math by hand to avoid a dateutil dep.
    total = (month_start.year * 12 + (month_start.month - 1)) - (
        MONTHLY_TREND_MONTHS - 1
    )
    year, month = divmod(total, 12)
    return month_start.replace(year=year, month=month + 1)


def _month_key(value) -> str | None:
    """Format a ``TruncMonth`` bucket value as ``"YYYY-MM"`` (None if null)."""
    if value is None:
        return None
    return f"{value.year:04d}-{value.month:02d}"


def _bucket_counts(
    queryset, date_field: str, *, count: bool = False, sum_field: str | None = None
) -> dict[str, int]:
    """Group ``queryset`` by ``TruncMonth(date_field)`` and aggregate per month.

    Returns ``{"YYYY-MM": value}``. Either counts rows (``count=True``) or
    sums ``sum_field``. Pure database aggregation: the GROUP BY runs in the
    DB and only the (<=12, after windowing) month buckets come back.
    """
    if count:
        agg = Count("id")
    else:
        agg = Sum(sum_field)
    rows = (
        queryset.annotate(_m=TruncMonth(date_field))
        .values("_m")
        .annotate(_v=agg)
        .values_list("_m", "_v")
    )
    out: dict[str, int] = {}
    for bucket, value in rows:
        key = _month_key(bucket)
        if key is None:
            continue
        out[key] = out.get(key, 0) + int(value or 0)
    return out


def _trend_window(year: int | None):
    """``(start, end, num_months)`` describing the trend's month window.

    * ``year=None`` — the trailing window: ``start`` is
      :func:`_trend_window_start` (this month minus
      ``MONTHLY_TREND_MONTHS - 1``), ``end`` is ``None`` (no upper bound,
      so the SQL stays exactly ``created_at >= start``), and ``num_months``
      is :data:`MONTHLY_TREND_MONTHS`.
    * ``year=Y`` — a calendar-year window: ``start`` / ``end`` are the
      half-open :func:`_year_bounds` of ``Y``. A PAST year spans all twelve
      months (Jan→Dec); the CURRENT year stops at the current month
      (Jan→this month, no future padding); a FUTURE year yields zero months.
    """
    if year is None:
        return _trend_window_start(), None, MONTHLY_TREND_MONTHS

    start, end = _year_bounds(year)
    now = timezone.now()
    if year < now.year:
        num_months = 12
    elif year == now.year:
        num_months = now.month
    else:
        # Future year: nothing to chart yet.
        num_months = 0
    return start, end, num_months


def tenant_monthly_trend(
    tenant_id: int,
    year: int | None = None,
    *,
    dates: tuple[date, date] | None = None,
    sales: bool = False,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[TenantKpiMonth]:
    """Calendar months of a tenant's activity, oldest → newest, zero-filled.

    One :class:`TenantKpiMonth` per month in the window (months with no
    activity are zero-filled, so the series is always a bounded, contiguous
    set the frontend can chart directly). The window depends on ``year``
    (see :func:`_trend_window`):

    * ``year=None`` — the last :data:`MONTHLY_TREND_MONTHS` calendar months
      (the trailing window), UNCHANGED from the original behavior.
    * ``year=Y`` — the months of calendar year ``Y``: Jan→Dec for a past
      year, Jan→current month for the current year (future months are NOT
      padded), and an empty series for a future year.
    * ``dates=(first, last)`` — inclusive event dates instead of a year: every
      month they touch, counting only what falls inside them.

    Each metric is a database ``TruncMonth`` + ``Count``/``Sum`` over BOTH
    recap shapes, anchored to the recap's ``created_at`` (the non-null
    timestamp both shapes share and that the recap lists order by):

    * ``recaps``      — COUNT of legacy ``Recap`` + custom ``CustomRecap``.
    * ``engagements`` — SUM of the typed ``total_engagements`` column on
      each shape (mirrors :func:`tenant_kpi_totals`' engagement math).
    * ``samples``     — SUM of the STRUCTURED sample quantities
      (``ProductSamples`` + ``CustomRecapProductSample``). Unlike the
      headline ``samples_distributed`` in :func:`tenant_kpi_totals`, this
      deliberately omits the custom free-text "consumers sampled" fallback:
      that value lives in per-recap ``CustomFieldValue`` rows that can't be
      bucketed by month in pure SQL, and loading them per row would break
      the "never materialize every recap" rule. The monthly series is an
      activity *shape* for charting, not the authoritative grand total — so
      it stays SQL-only and bounded; the headline KPIs remain exact.

    All five querysets are scoped to ``tenant_id`` and floored to the window
    so the GROUP BY never returns more than the window's months.

    ``sales=True`` (tenants on the ``sales`` trend series) also fills
    ``consumers_sampled`` / ``units_sold`` from
    :func:`conversion_window_totals` — the Conversion tile's base and sold,
    bucketed by event month — so the monthly bars sum to that tile.
    """
    if dates is not None:
        start, end = cast(tuple, _inclusive_dates_to_window(*dates))
        num_months = (dates[1].year - dates[0].year) * 12 + dates[1].month - dates[0].month + 1
    else:
        start, end, num_months = _trend_window(year)

    def _windowed(queryset, prefix):
        """Floor to ``start`` (cap at ``end`` for a year window) on the
        effective EVENT date, annotating ``_evtdate`` so the per-month
        ``TruncMonth`` buckets group by event date too — the same basis the
        headline totals and the hero use. Excludes soft-deleted requests and
        ``exclude_from_dashboard`` events to stay in lockstep with KPI totals.
        """
        queryset = exclude_non_aggregate_recaps(queryset, prefix)
        queryset = queryset.filter(
            live_event_q(prefix), **{f"{prefix}exclude_from_dashboard": False}
        )
        queryset = queryset.annotate(_evtdate=_event_date_expr(prefix))
        queryset = queryset.filter(_evtdate__gte=start)
        if end is not None:
            queryset = queryset.filter(_evtdate__lt=end)
        return queryset

    legacy_recaps = _approved_only(
        _windowed(
            Recap.objects.filter(event__tenant_id=tenant_id), "event__"
        ),
        "",
    )
    custom_recaps = _approved_only(
        _windowed(
            CustomRecap.objects.filter(tenant_id=tenant_id), "event__"
        ),
        "",
    )
    legacy_samples = _approved_only(
        _windowed(
            ProductSamples.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
        ),
        "recap__",
    )
    custom_samples = _approved_only(
        _windowed(
            CustomRecapProductSample.objects.filter(
                custom_recap__tenant_id=tenant_id
            ),
            "custom_recap__event__",
        ),
        "custom_recap__",
    )

    if states or chains or distributor_ids:
        legacy_recaps = _apply_recap_territory_and_distributor(
            legacy_recaps,
            is_custom=False,
            recap_prefix="",
            event_prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        custom_recaps = _apply_recap_territory_and_distributor(
            custom_recaps,
            is_custom=True,
            recap_prefix="",
            event_prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        legacy_samples = _apply_recap_territory_and_distributor(
            legacy_samples,
            is_custom=False,
            recap_prefix="recap__",
            event_prefix="recap__event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        custom_samples = _apply_recap_territory_and_distributor(
            custom_samples,
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )

    recap_counts: dict[str, int] = {}
    engagement_counts: dict[str, int] = {}
    for src in (legacy_recaps, custom_recaps):
        bucket_rows = (
            src.annotate(_m=TruncMonth("_evtdate"))
            .values("_m")
            .annotate(_c=Count("id"), _e=Coalesce(Sum("total_engagements"), 0))
            .values_list("_m", "_c", "_e")
        )
        for bucket, c_val, e_val in bucket_rows:
            key = _month_key(bucket)
            if key is None:
                continue
            recap_counts[key] = recap_counts.get(key, 0) + int(c_val or 0)
            engagement_counts[key] = engagement_counts.get(key, 0) + int(e_val or 0)

    sample_counts: dict[str, int] = {}
    for src in (legacy_samples, custom_samples):
        for key, val in _bucket_counts(
            src, "_evtdate", sum_field="quantity"
        ).items():
            sample_counts[key] = sample_counts.get(key, 0) + val

    conversion_months: dict[str, dict[str, int]] = {}
    if sales and num_months:
        w_end = None if end is None else (end - timedelta(days=1)).date()
        conv_kw: dict = {"by_month": True}
        if states:
            conv_kw["states"] = states
        if chains:
            conv_kw["chains"] = chains
        if distributor_ids:
            conv_kw["distributor_ids"] = distributor_ids
        conversion_months = conversion_window_totals(
            tenant_id, start.date(), w_end, **conv_kw
        )["months"]

    # Zero-fill every month in the window, oldest -> newest, so the series
    # is contiguous and bounded regardless of which months had activity.
    months: list[TenantKpiMonth] = []
    year_cursor, month = start.year, start.month
    for _ in range(num_months):
        key = f"{year_cursor:04d}-{month:02d}"
        months.append(
            TenantKpiMonth(
                month=key,
                recaps=recap_counts.get(key, 0),
                engagements=engagement_counts.get(key, 0),
                samples=sample_counts.get(key, 0),
                consumers_sampled=conversion_months.get(key, {}).get("base", 0),
                units_sold=conversion_months.get(key, {}).get("sold", 0),
            )
        )
        month += 1
        if month > 12:
            month = 1
            year_cursor += 1
    return months


# Field path from each recap shape to its event's 2-letter US state code.
# Events carry a dedicated ``state`` FK (``events.models.Event.state`` -> a
# ``State`` whose ``code`` is the "CA"-style abbreviation the Master
# Tracker's MARKET column and ``_recent_event_lines`` use). Both recap
# shapes reach it through their (non-null) ``event`` FK, so grouping by this
# path is a single join and yields the code the frontend map keys on.
_LEGACY_STATE_PATH = "event__state__code"
_CUSTOM_STATE_PATH = "event__state__code"
# A custom recap's state: its event's, else the recap's own ``state`` FK
# (filled by hand or by the recap location normalizer,
# :mod:`recaps.recap_location`). Annotated by :func:`_with_custom_state`.
_CUSTOM_STATE_ANNOTATION = "_custom_state"


def _with_custom_state(queryset, prefix: str = ""):
    """``queryset`` annotated with :data:`_CUSTOM_STATE_ANNOTATION`: the
    event's state code, falling back to the custom recap's own state code.
    ``prefix`` is the path from the queryset's model to the CustomRecap
    ("" for CustomRecap itself, "custom_recap__" for its child rows)."""
    return queryset.annotate(
        **{
            _CUSTOM_STATE_ANNOTATION: Coalesce(
                NullIf(F(f"{prefix}{_CUSTOM_STATE_PATH}"), Value("")),
                NullIf(F(f"{prefix}state__code"), Value("")),
            )
        }
    )

# The six summable per-state KPIs. ``event_count`` / ``recap_count`` are
# COUNTs handled separately; these are SUMs that mirror the matching
# ``TenantKpiTotals`` fields (same DB columns / parse rules as
# :func:`tenant_kpi_totals`) so a state's row agrees with the tenant total
# when summed across states.
_MARKET_KPI_FIELDS = (
    "consumers_reached",
    "samples_distributed",
    "products_sold",
    "total_engagements",
)


def _blank_market_row(state: str) -> dict:
    """A zeroed per-state row keyed by the 2-letter ``state`` code."""
    row = {
        "state": state,
        "event_count": 0,
        "recap_count": 0,
    }
    for field in _MARKET_KPI_FIELDS:
        row[field] = 0
    return row


def _grouped_sum(queryset, group_path: str, sum_field: str) -> dict[str, int]:
    """``{state_code: SUM(sum_field)}`` grouping ``queryset`` by ``group_path``.

    A single ``.values(group_path).annotate(Sum(...))`` — the GROUP BY runs
    in the database and only the (<= ~50) per-state buckets come back; no row
    is loaded into Python. Rows whose state code is null/blank are dropped so
    they never become a map bucket.
    """
    rows = (
        queryset.values(group_path)
        .annotate(_v=Sum(sum_field))
        .values_list(group_path, "_v")
    )
    out: dict[str, int] = {}
    for code, value in rows:
        if not code:
            continue
        out[code] = out.get(code, 0) + int(value or 0)
    return out


def _grouped_count(queryset, group_path: str) -> dict[str, int]:
    """``{state_code: COUNT(*)}`` grouping ``queryset`` by ``group_path``.

    Database-side ``GROUP BY`` + ``COUNT`` (see :func:`_grouped_sum`); blank
    state codes are skipped.
    """
    rows = (
        queryset.values(group_path)
        .annotate(_v=Count("id"))
        .values_list(group_path, "_v")
    )
    out: dict[str, int] = {}
    for code, value in rows:
        if not code:
            continue
        out[code] = out.get(code, 0) + int(value or 0)
    return out


def _grouped_sum_state_or_address(
    queryset, state_path: str, address_path: str, sum_field: str
) -> dict[str, int]:
    """``{state_code: SUM(sum_field)}`` like :func:`_grouped_sum`, but when a
    row's ``state_path`` (the event State FK) is blank it falls back to the
    state parsed out of ``address_path`` (the event address) — the exact same
    precedence the per-recap consumers/products loop in
    :func:`_custom_market_kpis` already uses.

    Without this, structured samples / engagements on events that carry a full
    address but NO State FK (Feel Free's summer FL/TX sampling program) group
    under a null code and get dropped from the map, undercounting the state
    view. Grouping is still a DB-side ``GROUP BY (state, address)`` — only the
    small set of (state, address) buckets comes back, never a full row.
    """
    from events.routing import extract_state_code

    rows = (
        queryset.values(state_path, address_path)
        .annotate(_v=Sum(sum_field))
        .values_list(state_path, address_path, "_v")
    )
    out: dict[str, int] = {}
    for code, address, value in rows:
        code = code or extract_state_code(address)
        if not code:
            continue
        out[code] = out.get(code, 0) + int(value or 0)
    return out


def _grouped_count_state_or_address(
    queryset, state_path: str, address_path: str
) -> dict[str, int]:
    """``{state_code: COUNT(*)}`` like :func:`_grouped_count`, falling back
    to :func:`events.routing.extract_state_code` on ``address_path`` when
    ``state_path`` is blank — matching :func:`_grouped_sum_state_or_address`
    and :func:`_custom_market_kpis` so address-only events never display KPIs
    with ``event_count=0, recap_count=0``.
    """
    from events.routing import extract_state_code

    rows = (
        queryset.values(state_path, address_path)
        .annotate(_v=Count("id"))
        .values_list(state_path, address_path, "_v")
    )
    out: dict[str, int] = {}
    for code, address, value in rows:
        code = code or extract_state_code(address)
        if not code:
            continue
        out[code] = out.get(code, 0) + int(value or 0)
    return out


def _recaps_and_events_by_state(
    queryset, state_path: str, address_path: str
) -> tuple[dict[str, int], dict[str, set[int]]]:
    """``({state: recaps}, {state: event ids})`` for a recap queryset.

    Same state placement as :func:`_grouped_count_state_or_address`. The ids
    come back (one row per event) so an event with a legacy and a custom
    recap can be counted once.
    """
    from events.routing import extract_state_code

    recaps: dict[str, int] = {}
    events: dict[str, set[int]] = {}
    rows = (
        queryset.values(state_path, address_path, "event_id")
        .annotate(_v=Count("id"))
        .values_list(state_path, address_path, "event_id", "_v")
    )
    for code, address, event_id, count in rows:
        code = code or extract_state_code(address)
        if not code:
            continue
        recaps[code] = recaps.get(code, 0) + int(count or 0)
        events.setdefault(code, set()).add(int(event_id))
    return recaps, events


def _legacy_market_kpis(
    tenant_id: int,
    year: int | None = None,
    *,
    window: tuple | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, dict]:
    """Per-state legacy :class:`recaps.models.Recap` KPIs for one tenant."""
    from utils.graphql.territory import recap_chains_q, recap_states_q

    if window is None:
        window = _coerce_event_window(year=year)
    recaps = _approved_only(
        _filter_event_window(
            Recap.objects.filter(event__tenant_id=tenant_id), "event__", window
        ),
        "",
    )
    engagements = _approved_only(
        _filter_event_window(
            ConsumerEngagements.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
            window,
        ),
        "recap__",
    )
    samples = _approved_only(
        _filter_event_window(
            ProductSamples.objects.filter(recap__event__tenant_id=tenant_id),
            "recap__event__",
            window,
        ),
        "recap__",
    )
    st_q = recap_states_q(states, recap_prefix="", event_prefix="event__")
    ch_q = recap_chains_q(chains, is_custom=False, recap_prefix="", event_prefix="event__")
    if st_q is not None:
        recaps = recaps.filter(st_q)
        engagements = engagements.filter(
            recap_states_q(states, recap_prefix="recap__", event_prefix="recap__event__")
        )
        samples = samples.filter(
            recap_states_q(states, recap_prefix="recap__", event_prefix="recap__event__")
        )
    if ch_q is not None:
        recaps = recaps.filter(ch_q)
        engagements = engagements.filter(
            recap_chains_q(
                chains, is_custom=False, recap_prefix="recap__", event_prefix="recap__event__"
            )
        )
        samples = samples.filter(
            recap_chains_q(
                chains, is_custom=False, recap_prefix="recap__", event_prefix="recap__event__"
            )
        )
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        recaps = recaps.filter(recap_distributor_q(distributor_ids))
        engagements = engagements.filter(
            recap_distributor_q(distributor_ids, event_prefix="recap__event__")
        )
        samples = samples.filter(
            recap_distributor_q(distributor_ids, event_prefix="recap__event__")
        )

    eng_path = f"recap__{_LEGACY_STATE_PATH}"
    sample_path = f"recap__{_LEGACY_STATE_PATH}"

    per_state: dict[str, dict] = {}

    def _merge(code_map: dict[str, int], field: str) -> None:
        for code, value in code_map.items():
            per_state.setdefault(code, {})[field] = (
                per_state.get(code, {}).get(field, 0) + value
            )

    _merge(
        _grouped_sum_state_or_address(
            recaps, _LEGACY_STATE_PATH, "event__address", "total_engagements"
        ),
        "total_engagements",
    )
    _merge(
        _grouped_sum_state_or_address(
            recaps, _LEGACY_STATE_PATH, "event__address", "products_sold"
        ),
        "products_sold",
    )
    _merge(
        _grouped_sum_state_or_address(
            engagements, eng_path, "recap__event__address", "total_consumer"
        ),
        "consumers_reached",
    )
    _merge(
        _grouped_sum_state_or_address(
            samples, sample_path, "recap__event__address", "quantity"
        ),
        "samples_distributed",
    )
    return per_state


def _custom_market_kpis(
    tenant_id: int,
    year: int | None = None,
    *,
    window: tuple | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, dict]:
    """Per-state custom :class:`recaps.models.CustomRecap` KPIs for one tenant."""
    from events.routing import extract_state_code
    from utils.graphql.territory import recap_chains_q, recap_states_q

    if window is None:
        window = _coerce_event_window(year=year)
    custom_recaps = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant_id), "event__", window
        ),
        "",
    )
    structured_samples_qs = _approved_only(
        _filter_event_window(
            CustomRecapProductSample.objects.filter(
                custom_recap__tenant_id=tenant_id
            ),
            "custom_recap__event__",
            window,
        ),
        "custom_recap__",
    )
    st_q = recap_states_q(states, recap_prefix="", event_prefix="event__")
    ch_q = recap_chains_q(chains, is_custom=True, recap_prefix="", event_prefix="event__")
    if st_q is not None:
        custom_recaps = custom_recaps.filter(st_q)
        structured_samples_qs = structured_samples_qs.filter(
            recap_states_q(
                states, recap_prefix="custom_recap__", event_prefix="custom_recap__event__"
            )
        )
    if ch_q is not None:
        custom_recaps = custom_recaps.filter(ch_q)
        structured_samples_qs = structured_samples_qs.filter(
            recap_chains_q(
                chains,
                is_custom=True,
                recap_prefix="custom_recap__",
                event_prefix="custom_recap__event__",
            )
        )
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        custom_recaps = custom_recaps.filter(recap_distributor_q(distributor_ids))
        structured_samples_qs = structured_samples_qs.filter(
            recap_distributor_q(distributor_ids, event_prefix="custom_recap__event__")
        )

    per_state: dict[str, dict] = {}

    def _bucket(code: str) -> dict:
        return per_state.setdefault(code, {})

    # Typed engagement column groups cleanly in SQL — same address fallback as
    # the samples/consumers below so a no-State-FK event isn't dropped.
    for code, value in _grouped_sum_state_or_address(
        _with_custom_state(custom_recaps),
        _CUSTOM_STATE_ANNOTATION,
        "event__address",
        "total_engagements",
    ).items():
        _bucket(code)["total_engagements"] = (
            _bucket(code).get("total_engagements", 0) + value
        )

    # Structured custom samples group cleanly in SQL — with the address
    # fallback so no-State-FK events (Feel Free's FL/TX program) still land on
    # the map instead of being dropped under a null code.
    structured_by_state = _grouped_sum_state_or_address(
        _with_custom_state(structured_samples_qs, "custom_recap__"),
        _CUSTOM_STATE_ANNOTATION,
        "custom_recap__event__address",
        "quantity",
    )

    # Zero-JOIN B-tree scan on pre-classified KPI field IDs instead of regex JOIN on CustomField.
    tagged_by_fid = kpi_field_map_for_templates(tenant_id)
    per_recap: dict[int, dict] = {}
    if tagged_by_fid:
        cfv_qs = _approved_only(
            _filter_event_window(
                CustomFieldValue.objects.filter(
                    custom_field_id__in=list(tagged_by_fid),
                    custom_recap__tenant_id=tenant_id,
                ),
                "custom_recap__event__",
                window,
            ),
            "custom_recap__",
        )
        if st_q is not None:
            cfv_qs = cfv_qs.filter(
                recap_states_q(
                    states,
                    recap_prefix="custom_recap__",
                    event_prefix="custom_recap__event__",
                )
            )
        if ch_q is not None:
            cfv_qs = cfv_qs.filter(
                recap_chains_q(
                    chains,
                    is_custom=True,
                    recap_prefix="custom_recap__",
                    event_prefix="custom_recap__event__",
                )
            )
        if distributor_ids:
            from events.distributor_scope import recap_distributor_q

            cfv_qs = cfv_qs.filter(
                recap_distributor_q(
                    distributor_ids, event_prefix="custom_recap__event__"
                )
            )
        rows = cfv_qs.values_list(
            "custom_recap_id",
            f"custom_recap__{_CUSTOM_STATE_PATH}",
            "custom_recap__state__code",
            "custom_recap__event__address",
            "custom_field_id",
            "value",
        ).order_by("custom_recap_id")

        for recap_id, state_code, recap_state, address, field_id, value in rows.iterator():
            entry = per_recap.setdefault(
                recap_id,
                {"state": state_code or recap_state, "address": address, "pairs": []},
            )
            entry["pairs"].append((tagged_by_fid.get(int(field_id)), value))

    # Per-state free-text "consumers sampled" and "samples given out" totals
    # so samples_distributed follows the exact same precedence as
    # tenant_kpi_totals / _custom_kpis_window: consumers_reached FIRST ->
    # samples_given_total -> structured_samples.
    sampled_by_state: dict[str, int] = {}
    samples_given_by_state: dict[str, int] = {}

    for entry in per_recap.values():
        # Prefer the event's State FK; when it's blank, fall back to parsing
        # the state out of the event address ("…, Austin, TX 78759, USA" ->
        # "TX"). Events created without a State FK but WITH a full address
        # were otherwise silently dropped from the map (the Neutonic Austin
        # recap case).
        code = entry["state"] or extract_state_code(entry.get("address"))
        if not code:
            # No event state AND none parseable from the address -> can't
            # place this recap on the map; its KPIs are dropped from the
            # per-state view (it still counts in the whole-tenant
            # tenant_kpi_totals, which doesn't group by state).
            continue
        pairs = entry["pairs"]
        bucket = _bucket(code)

        consumers_sampled = _consumers_sampled_from_fields(pairs)
        if consumers_sampled is not None:
            bucket["consumers_reached"] = (
                bucket.get("consumers_reached", 0) + int(consumers_sampled)
            )
            sampled_by_state[code] = (
                sampled_by_state.get(code, 0) + int(consumers_sampled)
            )

        samples_given = _samples_given_from_fields(pairs)
        if samples_given is not None:
            samples_given_by_state[code] = (
                samples_given_by_state.get(code, 0) + int(samples_given)
            )

        sold = _sold_units_from_fields(pairs)
        if sold is not None:
            bucket["products_sold"] = bucket.get("products_sold", 0) + int(sold)

    # samples_distributed per state matches _custom_kpis_window precedence:
    # consumers_reached FIRST -> samples_given_total -> structured_samples.
    for code in (
        set(sampled_by_state)
        | set(samples_given_by_state)
        | set(structured_by_state)
    ):
        if not code:
            continue
        _bucket(code)["samples_distributed"] = (
            sampled_by_state.get(code, 0)
            or samples_given_by_state.get(code, 0)
            or structured_by_state.get(code, 0)
        )
    return per_state


def tenant_market_performance(
    tenant_id: int,
    year: int | None = None,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Per-US-state KPI roll-up for one tenant, for the geographic heatmap.

    ``event_count`` is events with an approved, counted recap (the definition
    in :func:`_tenant_event_recap_counts_window`). A state with only booked
    events keeps its row, with ``event_count`` 0.
    """
    from utils.graphql.territory import (
        event_chains_q,
        event_states_q,
        recap_chains_q,
        recap_states_q,
    )

    window = _coerce_event_window(year=year, start=start, end=end)
    ev_qs = _filter_event_window(Event.objects.filter(tenant_id=tenant_id), "", window)
    ev_st_q = event_states_q(states, prefix="")
    ev_ch_q = event_chains_q(chains, prefix="")
    if ev_st_q is not None:
        ev_qs = ev_qs.filter(ev_st_q)
    if ev_ch_q is not None:
        ev_qs = ev_qs.filter(ev_ch_q)
    if distributor_ids:
        from events.distributor_scope import event_distributor_q

        ev_qs = ev_qs.filter(event_distributor_q(distributor_ids))
    booked_states = _grouped_count_state_or_address(ev_qs, "state__code", "address")

    leg_qs = _approved_only(
        _filter_event_window(
            Recap.objects.filter(event__tenant_id=tenant_id), "event__", window
        ),
        "",
    )
    leg_st_q = recap_states_q(states, recap_prefix="", event_prefix="event__")
    leg_ch_q = recap_chains_q(chains, is_custom=False, recap_prefix="", event_prefix="event__")
    if leg_st_q is not None:
        leg_qs = leg_qs.filter(leg_st_q)
    if leg_ch_q is not None:
        leg_qs = leg_qs.filter(leg_ch_q)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        leg_qs = leg_qs.filter(recap_distributor_q(distributor_ids))
    legacy_recap_counts, legacy_events = _recaps_and_events_by_state(
        leg_qs, _LEGACY_STATE_PATH, "event__address"
    )

    cust_qs = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant_id), "event__", window
        ),
        "",
    )
    cust_st_q = recap_states_q(states, recap_prefix="", event_prefix="event__")
    cust_ch_q = recap_chains_q(chains, is_custom=True, recap_prefix="", event_prefix="event__")
    if cust_st_q is not None:
        cust_qs = cust_qs.filter(cust_st_q)
    if cust_ch_q is not None:
        cust_qs = cust_qs.filter(cust_ch_q)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        cust_qs = cust_qs.filter(recap_distributor_q(distributor_ids))
    custom_recap_counts, custom_events = _recaps_and_events_by_state(
        _with_custom_state(cust_qs),
        _CUSTOM_STATE_ANNOTATION,
        "event__address",
    )

    dist_kw = {"distributor_ids": distributor_ids} if distributor_ids else {}
    legacy_kpis = _legacy_market_kpis(
        tenant_id, window=window, states=states, chains=chains, **dist_kw
    )
    custom_kpis = _custom_market_kpis(
        tenant_id, window=window, states=states, chains=chains, **dist_kw
    )

    # Union every state code that showed up in any of the per-state maps.
    codes = (
        set(booked_states)
        | set(legacy_recap_counts)
        | set(custom_recap_counts)
        | set(legacy_kpis)
        | set(custom_kpis)
    )

    rows: list[dict] = []
    for code in sorted(codes):
        if not code:
            continue
        row = _blank_market_row(code)
        row["event_count"] = len(
            legacy_events.get(code, set()) | custom_events.get(code, set())
        )
        row["recap_count"] = legacy_recap_counts.get(
            code, 0
        ) + custom_recap_counts.get(code, 0)
        for field in _MARKET_KPI_FIELDS:
            row[field] = legacy_kpis.get(code, {}).get(field, 0) + custom_kpis.get(
                code, {}
            ).get(field, 0)
        rows.append(row)
    return rows


def _metro_from_event_name(name: str | None) -> str | None:
    """The metro-market label from an event named "<Market> — <Corridor> ·
    <date>", e.g. ``"Miami — Wynwood · 9/24"`` -> ``"Miami"``.

    Some tenants (Feel Free's Guerrilla Field Sampling program) name every
    event this way rather than carrying a structured city/market field —
    their imported events have no ``Location``/``State`` FK, and even their
    address text doesn't reliably resolve to the right label (Ft.
    Lauderdale's warehouse address is in Plantation, FL; Tampa/St. Pete's is
    in Pinellas Park, FL — see ``events/management/commands/
    import_event_schedule.py``). This convention-based prefix is the ONLY
    reliable metro signal for these tenants.

    Splits on the FIRST `` — `` (em dash WITH surrounding spaces, so a plain
    hyphen inside a venue name like "7-Eleven — Main St" still splits
    correctly — only the em-dash separator matters). Returns ``None`` for
    names that don't contain it, so tenants without this convention simply
    produce no metro rows (see :func:`tenant_metro_breakdown`).
    """
    if not name:
        return None
    parts = name.split(" — ", 1)
    if len(parts) != 2:
        return None
    metro = parts[0].strip()
    return metro or None


def tenant_metro_breakdown(
    tenant_id: int,
    start,
    end,
    event_type_id: int | None = None,
    *,
    approved_only: bool = True,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Week-by-metro-market KPI roll-up for tenants whose events follow the
    "<Market> — <Corridor> · <date>" naming convention (see
    :func:`_metro_from_event_name`) — built for Feel Free's Guerrilla Field
    Sampling program, which runs identical weekly Thu–Sun shifts across
    several metro markets with no structured city/market field to GROUP BY.

    Buckets every tenant :class:`recaps.models.CustomRecap` (+ its event)
    whose effective EVENT date (:func:`_event_date_expr` — the SAME
    date/start_time/request-date priority the hero + per-state rollup use)
    falls in the half-open ``[start, end)`` window into (ISO year, ISO week,
    metro) cells, using the SAME free-text KPI parsing
    (:func:`recaps.types._consumers_sampled_from_fields` /
    ``_sold_units_from_fields``) :func:`_custom_market_kpis` uses — so a
    metro's numbers agree with the tenant's all-time / per-state totals.
    ``event_type_id`` optionally restricts to one :class:`events.models.
    EventType` (e.g. Feel Free's "Field Sampling").

    Unlike the per-state rollup, grouping happens in PYTHON, not SQL — the
    metro label comes from free-text ``Event.name``, not a DB column. Volume
    is bounded (one tenant, one caller-chosen date window — at most a few
    hundred rows for a summer-long weekly program), so this never approaches
    the whole-tenant-history scale the per-state functions are built to
    avoid loading into Python.

    Returns ``{"metros": [str, ...], "weeks": [{"iso_year", "iso_week",
    "week_start" (date, the Monday of that ISO week), "cells": {metro:
    {event_count, recap_count, consumers_reached, samples_distributed,
    products_sold, total_engagements}}}, ...]}``. ``metros`` is every
    distinct label seen, sorted; ``weeks`` is sorted by (iso_year,
    iso_week) ascending. A tenant whose events in-window don't follow the
    naming convention returns ``{"metros": [], "weeks": []}`` — the
    frontend uses an empty ``metros`` list to hide the whole section.
    """
    base = CustomRecap.objects.filter(
        tenant_id=tenant_id,
        archived_at__isnull=True,
    )
    if event_type_id is not None:
        base = base.filter(event__event_type_id=event_type_id)
    windowed = _filter_event_window(base, "event__", (start, end))
    if approved_only:
        windowed = _approved_only(windowed, "")
    windowed = _apply_recap_territory_and_distributor(
        windowed,
        is_custom=True,
        recap_prefix="",
        event_prefix="event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )

    # One bounded pass: id + the two fields needed to place the row, plus
    # the typed engagement column (cheap — no need for a second query just
    # to sum it, since grouping can't happen in SQL anyway).
    recap_rows = list(
        windowed.values_list("id", "event_id", "event__name", "_evtdate", "total_engagements")
    )
    if not recap_rows:
        return {"metros": [], "weeks": []}

    # recap_id -> (metro, iso_year, iso_week); rows whose event name doesn't
    # match the convention (or has no placeable date, which _filter_event_window
    # already excludes) are dropped — same "can't place this row" posture
    # _custom_market_kpis takes for a stateless event.
    placement: dict[int, tuple[str, int, int]] = {}
    event_ids: dict[int, int] = {}
    week_starts: dict[tuple[int, int], date] = {}
    engagement_totals: dict[tuple[str, int, int], int] = {}
    for recap_id, event_id, name, evtdate, total_engagements in recap_rows:
        metro = _metro_from_event_name(name)
        if not metro:
            continue
        d = evtdate.date()
        iso_year, iso_week, _ = d.isocalendar()
        key = (metro, iso_year, iso_week)
        placement[recap_id] = key
        event_ids[recap_id] = event_id
        week_starts.setdefault((iso_year, iso_week), d - timedelta(days=d.isoweekday() - 1))
        engagement_totals[key] = engagement_totals.get(key, 0) + int(total_engagements or 0)

    if not placement:
        return {"metros": [], "weeks": []}

    recap_ids = list(placement.keys())

    # Event + recap counts per bucket. event_count is DISTINCT events (a
    # market/week usually has one event per corridor stop, but don't assume
    # 1:1 with recaps).
    counts: dict[tuple[str, int, int], dict] = {}
    events_seen: dict[tuple[str, int, int], set] = {}
    for recap_id, key in placement.items():
        counts.setdefault(key, {"event_count": 0, "recap_count": 0})
        counts[key]["recap_count"] += 1
        events_seen.setdefault(key, set()).add(event_ids[recap_id])
    for key, ev_ids in events_seen.items():
        counts[key]["event_count"] = len(ev_ids)

    # Structured product-sample quantities, bounded to the placed recaps —
    # mirrors _custom_market_kpis' structured-samples-per-state pass.
    structured_totals: dict[tuple[str, int, int], int] = {}
    for recap_id, quantity in CustomRecapProductSample.objects.filter(
        custom_recap_id__in=recap_ids
    ).values_list("custom_recap_id", "quantity"):
        key = placement.get(recap_id)
        if key is None:
            continue
        structured_totals[key] = structured_totals.get(key, 0) + int(quantity or 0)

    # Zero-JOIN B-tree scan on pre-classified KPI field IDs.
    per_recap_pairs: dict[int, list[tuple[str | None, str | None]]] = {}
    tagged_by_fid = kpi_field_map_for_templates(tenant_id)
    if tagged_by_fid:
        for recap_id, field_id, value in (
            CustomFieldValue.objects.filter(
                custom_field_id__in=list(tagged_by_fid),
                custom_recap_id__in=recap_ids,
            )
            .values_list("custom_recap_id", "custom_field_id", "value")
            .order_by("custom_recap_id")
        ):
            per_recap_pairs.setdefault(recap_id, []).append(
                (tagged_by_fid.get(int(field_id)), value)
            )

    sampled_totals: dict[tuple[str, int, int], int] = {}
    samples_given_totals: dict[tuple[str, int, int], int] = {}
    products_totals: dict[tuple[str, int, int], int] = {}
    for recap_id, pairs in per_recap_pairs.items():
        key = placement.get(recap_id)
        if key is None:
            continue
        consumers_sampled = _consumers_sampled_from_fields(pairs)
        if consumers_sampled is not None:
            sampled_totals[key] = sampled_totals.get(key, 0) + int(consumers_sampled)
        samples_given = _samples_given_from_fields(pairs)
        if samples_given is not None:
            samples_given_totals[key] = samples_given_totals.get(key, 0) + int(
                samples_given
            )
        sold = _sold_units_from_fields(pairs)
        if sold is not None:
            products_totals[key] = products_totals.get(key, 0) + int(sold)

    metros = sorted({metro for metro, _, _ in placement.values()})
    week_keys = sorted({(iso_year, iso_week) for _, iso_year, iso_week in placement.values()})

    weeks = []
    for iso_year, iso_week in week_keys:
        cells = {}
        for metro in metros:
            key = (metro, iso_year, iso_week)
            if key not in counts:
                continue
            consumers_reached = sampled_totals.get(key, 0)
            cells[metro] = {
                "event_count": counts[key]["event_count"],
                "recap_count": counts[key]["recap_count"],
                "consumers_reached": consumers_reached,
                # Matches tenant_kpi_totals / _custom_kpis_window precedence:
                # consumers_reached FIRST -> samples_given_total -> structured_samples.
                "samples_distributed": (
                    consumers_reached
                    or samples_given_totals.get(key, 0)
                    or structured_totals.get(key, 0)
                ),
                "products_sold": products_totals.get(key, 0),
                "total_engagements": engagement_totals.get(key, 0),
            }
        weeks.append(
            {
                "iso_year": iso_year,
                "iso_week": iso_week,
                "week_start": week_starts[(iso_year, iso_week)],
                "cells": cells,
            }
        )

    return {"metros": metros, "weeks": weeks}


# Fixed activation-type buckets the Insights "By activation type" card shows.
# Classification mirrors the legacy client-side regex so labels stay stable;
# counting happens in SQL (GROUP BY request_type) so we never roll up a
# first-N page of requests in the browser.
_ACTIVATION_BUCKETS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("retail", "Retail samplings", re.compile(r"retail", re.I)),
    ("onprem", "On-premise", re.compile(r"on[-\s]?prem|bar|venue", re.I)),
    ("event", "Events", re.compile(r"event|activation|festival|pop[-\s]?up", re.I)),
)

# Statuses that count as "confirmed + completed" on the Insights card —
# same slug/name substrings the previous client rollup used.
_ACTIVATION_STATUS_Q = (
    Q(status__slug__icontains="done")
    | Q(status__slug__icontains="complete")
    | Q(status__slug__icontains="scheduled")
    | Q(status__slug__icontains="confirm")
    | Q(status__slug__icontains="approved")
    | Q(status__name__icontains="done")
    | Q(status__name__icontains="complete")
    | Q(status__name__icontains="scheduled")
    | Q(status__name__icontains="confirm")
    | Q(status__name__icontains="approved")
)


def _activation_bucket_for_type_name(name: str | None) -> tuple[str, str]:
    """Map a RequestType name onto one activation bucket (key, label).

    Product Seeding is checked before Event patterns so names like
    ``Liquid Death-Product Seeding`` never match ``activation``. Insights
    folds ``seeding`` into ``other`` (CONV stays Retail + On-prem only);
    the Recaps list filter uses ``seeding`` explicitly.
    """
    text = name or ""
    if re.search(r"product\s*seeding|\bseeding\b", text, re.I):
        return "seeding", "Product Seeding"
    for key, label, pattern in _ACTIVATION_BUCKETS:
        if pattern.search(text):
            return key, label
    return "other", "Other"


def _walkup_activation_counts(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, int]:
    """Request-less events with an approved, non-archived recap, per bucket.

    Same event-date window, 3rd-party exclusion and type order (Event type →
    template name) as :func:`conversion_window_totals`, so a walk-up demo is
    counted once in the bucket its recap converts in.
    """
    window = _inclusive_dates_to_window(start, end)
    event_types: dict[int, str | None] = {}
    sources = (
        (
            True,
            CustomRecap.objects.filter(tenant_id=tenant_id),
            Coalesce(
                "event__event_type__name",
                "custom_recap_template__name",
                output_field=TextField(),
            ),
        ),
        (
            False,
            Recap.objects.filter(event__tenant_id=tenant_id),
            F("event__event_type__name"),
        ),
    )
    for is_custom, queryset, type_expr in sources:
        scoped = _apply_recap_territory_and_distributor(
            _approved_only(
                _filter_event_window(
                    queryset.filter(
                        archived_at__isnull=True, event__request__isnull=True
                    ),
                    "event__",
                    window,
                ),
                "",
            ),
            is_custom=is_custom,
            recap_prefix="",
            event_prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        rows = (
            scoped.annotate(_walkup_type=type_expr)
            .values_list("event_id", "_walkup_type")
            .order_by("event_id", "id")
        )
        for event_id, type_name in rows:
            if event_id is not None and event_types.get(event_id) is None:
                event_types[event_id] = type_name

    counts: dict[str, int] = {}
    for type_name in event_types.values():
        key, _ = _activation_bucket_for_type_name(type_name)
        if key == "seeding":
            key = "other"
        counts[key] = counts.get(key, 0) + 1
    return counts


def tenant_activation_breakdown(
    tenant_id: int,
    start: date | None = None,
    end: date | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Server-side activation-type counts for one tenant.

    Aggregates :class:`events.models.Request` rows (not the first 2000
    edges of a connection) grouped by ``request_type``, then folds those
    into the three Insights buckets (Retail / On-premise / Events) plus
    an ``other`` catch-all. Soft-deleted requests are excluded.

    ``start`` / ``end`` are inclusive calendar dates on ``Request.date``
    (the scheduled activation day). Either bound may be ``None`` to leave
    that side open.

    Returns::

        {
          "buckets": [{"key", "label", "count"}, ...],  # fixed order, always 4
          "by_type": [{"request_type_id", "name", "count"}, ...],
        }
    """
    qs = Request.objects.filter(
        tenant_id=tenant_id,
        deleted_at__isnull=True,
    ).filter(_ACTIVATION_STATUS_Q)
    qs = _apply_request_territory_and_distributor(
        qs,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )

    if start is not None or end is not None:
        from utils.date_bounds import date_range_q

        qs = qs.filter(date_range_q("date", start=start, end=end))

    type_rows = list(
        qs.values("request_type_id", "request_type__name")
        .annotate(count=Count("id"))
        .order_by("-count", "request_type__name")
    )

    bucket_counts = {key: 0 for key, _, _ in _ACTIVATION_BUCKETS}
    bucket_counts["other"] = 0
    by_type: list[dict] = []
    for row in type_rows:
        name = row.get("request_type__name") or "Untitled"
        count = int(row.get("count") or 0)
        if count <= 0:
            continue
        type_id = row.get("request_type_id")
        by_type.append(
            {
                "request_type_id": str(type_id) if type_id is not None else None,
                "name": name,
                "count": count,
            }
        )
        key, _ = _activation_bucket_for_type_name(name)
        # Insights chart stays Retail / On-prem / Events / Other.
        # Seeding is filterable on Recaps but not a fifth Insights slice,
        # and must stay out of CONV (Retail + On-prem only).
        if key == "seeding":
            key = "other"
        bucket_counts[key] = bucket_counts.get(key, 0) + count

    if Tenant.objects.filter(
        id=tenant_id, activation_mix_includes_walkups=True
    ).exists():
        scope_kw: dict = {}
        if states:
            scope_kw["states"] = states
        if chains:
            scope_kw["chains"] = chains
        if distributor_ids:
            scope_kw["distributor_ids"] = distributor_ids
        for key, count in _walkup_activation_counts(
            tenant_id, start, end, **scope_kw
        ).items():
            bucket_counts[key] = bucket_counts.get(key, 0) + count

    buckets = [
        {"key": key, "label": label, "count": bucket_counts[key]}
        for key, label, _ in _ACTIVATION_BUCKETS
    ]
    buckets.append(
        {"key": "other", "label": "Other", "count": bucket_counts["other"]}
    )
    return {"buckets": buckets, "by_type": by_type}




def tenant_program_health(
    tenant_id: int,
    start: date | None = None,
    end: date | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Scheduled → filed → approved funnel for one tenant + date window.

    Counts :class:`events.models.Request` rows (same confirmed/completed
    status filter as activation breakdown) whose ``Request.date`` falls in
    the inclusive ``[start, end]`` window. Soft-deleted requests are
    excluded.

    * ``scheduled`` — requests in window (the funnel top).
    * ``filed`` — those with at least one *filed* recap on any child event
      (legacy or custom; empty clock-out shells do not count — see
      :mod:`recaps.filed`).
    * ``approved`` — those with at least one filed + ``approved=True`` recap.
    * ``missing`` — scheduled minus filed, minus un-filed requests whose
      every event staff dismissed as owing no recap (drill target for
      /recaps/missing, which leaves those out too). ``scheduled``,
      ``filed`` and ``approved`` never read dismissals.

    Returns ints only; never raises (callers degrade to zeros).
    """
    from recaps.filed import custom_filed_q, legacy_filed_q

    qs = Request.objects.filter(
        tenant_id=tenant_id,
        deleted_at__isnull=True,
    ).filter(_ACTIVATION_STATUS_Q)
    qs = _apply_request_territory_and_distributor(
        qs,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )

    if start is not None or end is not None:
        from utils.date_bounds import date_range_q

        qs = qs.filter(date_range_q("date", start=start, end=end))

    scheduled = qs.count()

    filed_q = (
        Exists(
            Recap.objects.filter(event__request_id=OuterRef("pk")).filter(
                legacy_filed_q()
            )
        )
        | Exists(
            CustomRecap.objects.filter(event__request_id=OuterRef("pk")).filter(
                custom_filed_q()
            )
        )
    )
    approved_q = (
        Exists(
            Recap.objects.filter(
                event__request_id=OuterRef("pk"), approved=True
            ).filter(legacy_filed_q())
        )
        | Exists(
            CustomRecap.objects.filter(
                event__request_id=OuterRef("pk"), approved=True
            ).filter(custom_filed_q())
        )
    )

    filed = qs.annotate(_filed=filed_q).filter(_filed=True).count()
    approved = qs.annotate(_approved=approved_q).filter(_approved=True).count()
    from recaps.dismissals import request_dismissed_q

    not_owed = (
        qs.annotate(_filed=filed_q)
        .filter(_filed=False)
        .filter(request_dismissed_q())
        .count()
    )
    missing = max(0, scheduled - filed - not_owed)
    return {
        "scheduled": int(scheduled),
        "filed": int(filed),
        "approved": int(approved),
        "missing": int(missing),
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
    }


def _retail_onprem_type_q(name_field: str) -> Q:
    """Match RequestType names that count toward Retail + On-Premise CONV.

    Mirrors ``recaps.queries._activation_bucket_name_q(..., "retail")`` (which
    folds on-prem into retail for the Recaps list) and excludes Product
    Seeding so seeding never lands in the conversion rate.
    """
    retail_q = Q(**{f"{name_field}__icontains": "retail"})
    onprem_q = (
        Q(**{f"{name_field}__iregex": r"on[-\s]?prem"})
        | Q(**{f"{name_field}__icontains": "bar"})
        | Q(**{f"{name_field}__icontains": "venue"})
    )
    seeding_q = Q(**{f"{name_field}__iregex": r"product\s*seeding|\bseeding\b"})
    return (retail_q | onprem_q) & ~seeding_q


def _conversion_type_q(name_field: str, channel: str | None = None) -> Q:
    """Channel-scoped conversion Q for ``retail``, ``onprem``, or combined ``store``."""
    from recaps.recap_types import CHANNEL_ONPREM, CHANNEL_RETAIL, normalize_channel_filter

    norm_channel, _ = normalize_channel_filter(channel)
    retail_q = Q(**{f"{name_field}__icontains": "retail"})
    onprem_q = (
        Q(**{f"{name_field}__iregex": r"on[-\s]?prem"})
        | Q(**{f"{name_field}__icontains": "bar"})
        | Q(**{f"{name_field}__icontains": "venue"})
    )
    seeding_q = Q(**{f"{name_field}__iregex": r"product\s*seeding|\bseeding\b"})
    if norm_channel == CHANNEL_RETAIL:
        return retail_q & ~onprem_q & ~seeding_q
    if norm_channel == CHANNEL_ONPREM:
        return onprem_q & ~seeding_q
    return (retail_q | onprem_q) & ~seeding_q


def _conversion_pct(sold: float, sampled: float) -> float | None:
    """Honest CONV — both sides must be > 0 (same gate as Recaps list strip)."""
    if sold <= 0 or sampled <= 0:
        return None
    return round((sold / sampled) * 100, 1)


def _conversion_sample_base_from_fields(
    pairs: list[tuple[str | None, str | None]],
) -> int | None:
    """Denominator for CONV: samples given, else consumers sampled.

    Torch / LD / Feel Free log consumers sampled; Girl Beer logs samples
    given. Prefer an explicit samples-given count when present so we never
    conflate people sampled with units handed out when both exist.
    """
    samples_given = _samples_given_from_fields(pairs)
    if samples_given is not None:
        return int(samples_given)
    consumers_sampled = _consumers_sampled_from_fields(pairs)
    if consumers_sampled is not None:
        return int(consumers_sampled)
    return None


def form_conversion_base(
    pairs: list[tuple[str | None, str | None]],
) -> int | None:
    """The recap's CONV denominator where its form outranks anything else
    logged, as :func:`custom_conversion_rows` reads it: People engaged on a dry
    demo (0 when blank), and 0 when nobody sampled was the typed answer. None
    when the form leaves it to the counts a report already uses."""
    if _is_dry_demo_from_fields(pairs):
        return max(0, _people_engaged_from_fields(pairs) or 0)
    base = _conversion_sample_base_from_fields(pairs)
    return 0 if base is not None and base <= 0 else None


def conversion_recaps(queryset, *, custom: bool, channel: str | None = None):
    """The recaps of ``queryset`` whose activation type counts toward CONV.

    The type is the Request's, else the Event's own (standing walk-up / agency
    events have no Request), else the recap template's name. Keying on the
    Request alone dropped every walk-up recap from CONV.
    """
    names = ["event__request__request_type__name", "event__event_type__name"]
    if custom:
        names.append("custom_recap_template__name")
    return queryset.annotate(
        _conv_type=Coalesce(*names, output_field=TextField()),
        _evtdate=_event_date_expr("event__"),
    ).filter(_conversion_type_q("_conv_type", channel))


def recap_conversion_rows(
    legacy, custom, answers: Iterable[tuple[int, int, str | None]] | None = None
) -> dict[str, dict]:
    """What the main dashboard's rate counts at each recap of two querysets,
    keyed ``L<id>`` / ``C<id>``: its ``base`` and ``units``.

    For a report that splits the rate further, such as by product. A recap the
    rate leaves out (a field event, nothing to divide by) is not in the result.
    """
    legacy_rows = legacy_conversion_rows(
        list(
            conversion_recaps(legacy, custom=False).values(
                "id", "products_sold", "total_engagements"
            )
        )
    )
    engagements = {
        int(rid): int(total or 0)
        for rid, total in conversion_recaps(custom, custom=True).values_list(
            "id", "total_engagements"
        )
    }
    custom_rows = custom_conversion_rows(list(engagements), engagements, answers)
    return {
        f"{kind}{row['id']}": row
        for kind, rows in (("L", legacy_rows), ("C", custom_rows))
        for row in rows
        if row["counted"]
    }


def conversion_window_totals(
    tenant_id: int,
    w_start: date | None,
    w_end: date | None,
    *,
    detail: bool = False,
    by_month: bool = False,
    by_week: bool = False,
    approved_between: tuple | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    channel: str | None = None,
) -> dict:
    """Retail + On-Premise CONV totals for one inclusive window.

    The single source of truth behind :func:`tenant_conversion_kpis`.
    ``detail=True`` adds ``recaps``: one row per recap the conversion
    queryset selected (approved, non-archived, in-window, Retail/On-Prem
    by Request type → Event type → template name) with its base, units and
    whether it landed in the rate — so audits reconcile against the exact
    set Insights counts instead of re-deriving it. ``by_month=True`` adds
    ``months``: ``{"YYYY-MM": {"sold", "base", "recaps", "events"}}`` over
    the recaps that land in the rate, bucketed by event date, so a monthly
    series sums to the window's ``sold`` / ``base`` exactly. ``by_week=True``
    adds ``weeks`` the same way, keyed by the week's Monday. ``events`` is
    the distinct events behind the ``n`` recaps in the rate.
    ``approved_between`` (half-open
    tz-aware ``(start, end)``) further narrows to recaps approved in that
    span — the daily roll-up's "approved yesterday" set.
    """
    from recaps.consumer_breakdown import week_start
    from recaps.recap_types import CHANNEL_FIELD, normalize_channel_filter

    norm_channel, _ = normalize_channel_filter(channel)
    if norm_channel == CHANNEL_FIELD:
        empty_out: dict = {
            "sold": 0,
            "base": 0,
            "n": 0,
            "events": 0,
            "dry_sold": 0,
            "dry_base": 0,
            "dry_n": 0,
            "unpaired": [],
        }
        if detail:
            empty_out["recaps"] = []
        if by_month:
            empty_out["months"] = {}
        if by_week:
            empty_out["weeks"] = {}
        return empty_out

    window = _inclusive_dates_to_window(w_start, w_end)
    approved_q = Q()
    if approved_between is not None:
        approved_q = Q(
            approved_at__gte=approved_between[0], approved_at__lt=approved_between[1]
        )
    detail_rows: list[dict] = []
    months: dict[str, dict] = {}
    weeks: dict[date, dict] = {}
    counted_events: set[int] = set()

    def _add_counted(evtdate, base: int, units: int, event_id: int | None) -> None:
        """One recap that landed in the rate, in its month and its week."""
        if event_id is not None:
            counted_events.add(event_id)
        key = _month_key(evtdate)
        if key is None:
            return
        for bucket in (
            months.setdefault(key, {"sold": 0, "base": 0, "recaps": 0, "events": set()}),
            weeks.setdefault(
                week_start(evtdate.date()),
                {"sold": 0, "base": 0, "recaps": 0, "events": set()},
            ),
        ):
            bucket["base"] += base
            bucket["sold"] += units
            bucket["recaps"] += 1
            if event_id is not None:
                bucket["events"].add(event_id)

    from utils.graphql.territory import recap_chains_q, recap_states_q

    legacy_state_q = recap_states_q(states)
    legacy_chain_q = recap_chains_q(chains, is_custom=False)
    custom_state_q = recap_states_q(states)
    custom_chain_q = recap_chains_q(chains, is_custom=True)

    legacy_base_qs = Recap.objects.filter(
        approved_q, event__tenant_id=tenant_id, archived_at__isnull=True
    )
    if legacy_state_q is not None:
        legacy_base_qs = legacy_base_qs.filter(legacy_state_q)
    if legacy_chain_q is not None:
        legacy_base_qs = legacy_base_qs.filter(legacy_chain_q)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        legacy_base_qs = legacy_base_qs.filter(recap_distributor_q(distributor_ids))
    legacy = conversion_recaps(
        _approved_only(_filter_event_window(legacy_base_qs, "event__", window), ""),
        custom=False,
        channel=norm_channel,
    )
    legacy_meta = {
        row["id"]: row
        for row in legacy.values(
            "id",
            "event_id",
            "products_sold",
            "total_engagements",
            "_conv_type",
            "_evtdate",
        )
    }
    sold = 0
    sampled = 0
    counted_n = 0
    for row in legacy_conversion_rows(list(legacy_meta.values())):
        meta = legacy_meta[row["id"]]
        if row["counted"]:
            sampled += row["base"]
            sold += row["units"]
            counted_n += 1
            _add_counted(meta["_evtdate"], row["base"], row["units"], meta["event_id"])
        if detail:
            detail_rows.append({"kind": "legacy", "conv_type": meta["_conv_type"], **row})

    custom_base_qs = CustomRecap.objects.filter(
        approved_q, tenant_id=tenant_id, archived_at__isnull=True
    )
    if custom_state_q is not None:
        custom_base_qs = custom_base_qs.filter(custom_state_q)
    if custom_chain_q is not None:
        custom_base_qs = custom_base_qs.filter(custom_chain_q)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        custom_base_qs = custom_base_qs.filter(recap_distributor_q(distributor_ids))
    custom = conversion_recaps(
        _approved_only(_filter_event_window(custom_base_qs, "event__", window), ""),
        custom=True,
        channel=norm_channel,
    )
    custom_meta = {
        row["id"]: row
        for row in custom.values(
            "id", "event_id", "total_engagements", "_conv_type", "_evtdate"
        )
    }
    custom_ids = list(custom_meta)
    rows_out = custom_conversion_rows(
        custom_ids,
        {rid: int(row["total_engagements"] or 0) for rid, row in custom_meta.items()},
    )

    dry_sold = 0
    dry_base = 0
    dry_n = 0
    unpaired: list[int] = []
    for row in rows_out:
        if row["counted"]:
            counted_n += 1
            meta = custom_meta[row["id"]]
            _add_counted(meta["_evtdate"], row["base"], row["units"], meta["event_id"])
            if row["dry"]:
                dry_base += row["base"]
                dry_sold += row["units"]
                dry_n += 1
            else:
                sampled += row["base"]
                sold += row["units"]
        elif row["dry"]:
            unpaired.append(row["id"])
        if detail:
            detail_rows.append(
                {"kind": "custom", "conv_type": custom_meta[row["id"]]["_conv_type"], **row}
            )

    out: dict = {
        "sold": sold + dry_sold,
        "base": sampled + dry_base,
        "n": counted_n,
        "events": len(counted_events),
        "dry_sold": dry_sold,
        "dry_base": dry_base,
        "dry_n": dry_n,
        "unpaired": sorted(unpaired),
    }
    if detail:
        out["recaps"] = detail_rows
    if by_month:
        out["months"] = {
            key: {**month, "events": len(month["events"])} for key, month in months.items()
        }
    if by_week:
        out["weeks"] = {
            monday: {**week, "events": len(week["events"])} for monday, week in weeks.items()
        }
    return out


def _conversion_weeks(totals: dict, start: date, end: date) -> list[dict]:
    """``conversion_window_totals(by_week=True)`` as one row per Monday from
    ``start``'s week to ``end``'s, zero-filled. The rows add up to the window
    exactly; ``pct`` is None when a side is zero, never 0%."""
    from recaps.consumer_breakdown import week_start

    rows: list[dict] = []
    monday, last = week_start(start), week_start(end)
    while monday <= last:
        week = totals["weeks"].get(monday) or {"sold": 0, "base": 0, "recaps": 0, "events": 0}
        rows.append(
            {
                "week_start": monday.isoformat(),
                **week,
                "pct": _conversion_pct(week["sold"], week["base"]),
            }
        )
        monday += timedelta(days=7)
    return rows


def _conversion_months(totals: dict, start: date, end: date) -> list[dict]:
    """:func:`_conversion_weeks` by calendar month of the event."""
    from recaps.consumer_breakdown import months_between

    rows: list[dict] = []
    for month_start in months_between(start, end):
        month = totals["months"].get(_month_key(month_start)) or {
            "sold": 0,
            "base": 0,
            "recaps": 0,
            "events": 0,
        }
        rows.append(
            {
                "month_start": month_start.isoformat(),
                **month,
                "pct": _conversion_pct(month["sold"], month["base"]),
            }
        )
    return rows


def legacy_conversion_rows(recaps: list[dict]) -> list[dict]:
    """Per-recap CONV base + units for legacy recaps (the Insights rule).

    ``recaps`` holds each recap's ``id``, ``products_sold`` and
    ``total_engagements``. The base is consumers sampled
    (ConsumerEngagements), then structured ProductSamples qty, then typed
    total_engagements as last resort. Units only count where that recap has a
    base, so a recap with nobody sampled can't add purchases with no
    denominator.
    """
    if not recaps:
        return []
    ids = [row["id"] for row in recaps]
    consumers_by_recap = {
        int(row["recap_id"]): int(row["qty"] or 0)
        for row in ConsumerEngagements.objects.filter(recap_id__in=ids)
        .values("recap_id")
        .annotate(qty=Coalesce(Sum("total_consumer"), 0))
    }
    samples_by_recap = {
        int(row["recap_id"]): int(row["qty"] or 0)
        for row in ProductSamples.objects.filter(recap_id__in=ids)
        .values("recap_id")
        .annotate(qty=Coalesce(Sum("quantity"), 0))
    }
    out: list[dict] = []
    for row in recaps:
        rid = int(row["id"])
        base = (
            consumers_by_recap.get(rid)
            or samples_by_recap.get(rid)
            or int(row["total_engagements"] or 0)
        )
        out.append(
            {
                "id": rid,
                "dry": False,
                "base": base if base > 0 else None,
                "units": max(0, int(row["products_sold"] or 0)),
                "counted": base > 0,
                "reason": "" if base > 0 else "no_base",
            }
        )
    return out


def custom_conversion_rows(
    custom_ids: list[int],
    engagements_fallback: dict[int, int] | None = None,
    answers: Iterable[tuple[int, int, str | None]] | None = None,
) -> list[dict]:
    """Per-recap CONV base + units for custom recaps (the Insights rule).

    Product retail and on-premise: samples given, else consumers sampled,
    else structured product sample qty, else ``total_engagements``. People
    engaged is not that base. Dry demo (promoting, no product poured):
    People engaged only — missing or 0 stays unpaired, with no fallback to
    consumers sampled, samples given, samples poured, or total engagements.
    ``counted`` is whether the recap lands in the rate; units are reported
    either way. ``answers`` (recap id, field id, value) saves a second read
    where the caller has the form answers already.
    """
    if not custom_ids:
        return []
    fallback = engagements_fallback
    if fallback is None:
        fallback = {
            row["id"]: int(row["total_engagements"] or 0)
            for row in CustomRecap.objects.filter(id__in=custom_ids).values(
                "id", "total_engagements"
            )
        }

    # Free-text sold + sample base on the selected recaps only (zero-JOIN field ID scan).
    per_recap: dict[int, list[tuple[str | None, str | None]]] = {}
    tids = list(
        CustomRecap.objects.filter(id__in=custom_ids)
        .values_list("tenant_id", flat=True)
        .distinct()
    )
    tagged_by_fid: dict[int, str] = {}
    for tid in tids:
        if tid:
            tagged_by_fid.update(kpi_field_map_for_templates(int(tid)))
    if tagged_by_fid:
        if answers is None:
            answers = (
                CustomFieldValue.objects.filter(
                    custom_field_id__in=list(tagged_by_fid),
                    custom_recap_id__in=custom_ids,
                )
                .values_list("custom_recap_id", "custom_field_id", "value")
                .order_by("custom_recap_id")
                .iterator()
            )
        for recap_id, field_id, value in answers:
            name = tagged_by_fid.get(int(field_id))
            if name is not None:
                per_recap.setdefault(int(recap_id), []).append((name, value))

    structured_by_recap: dict[int, int] = {}
    for row in (
        CustomRecapProductSample.objects.filter(custom_recap_id__in=custom_ids)
        .values("custom_recap_id")
        .annotate(qty=Coalesce(Sum("quantity"), 0))
    ):
        structured_by_recap[int(row["custom_recap_id"])] = int(row["qty"] or 0)

    out: list[dict] = []
    for rid in custom_ids:
        pairs = per_recap.get(rid, [])
        units_raw = _sold_units_from_fields(pairs)
        units = max(0, int(units_raw)) if units_raw is not None else 0
        if _is_dry_demo_from_fields(pairs):
            engaged = _people_engaged_from_fields(pairs)
            ok = engaged is not None and engaged > 0
            out.append(
                {
                    "id": int(rid),
                    "dry": True,
                    "base": int(engaged) if ok else None,
                    "units": units,
                    "units_blank": units_raw is None,
                    "counted": ok,
                    "reason": "" if ok else "unpaired_dry_demo",
                }
            )
            continue
        base = _conversion_sample_base_from_fields(pairs)
        if base is None:
            structured = structured_by_recap.get(rid, 0)
            base = structured or fallback.get(rid, 0) or None
        ok = bool(base) and base > 0
        out.append(
            {
                "id": int(rid),
                "dry": False,
                "base": int(base) if ok else None,
                "units": units,
                "units_blank": units_raw is None,
                "counted": ok,
                "reason": "" if ok else "no_base",
            }
        )
    return out


# A compared period with fewer approved recaps than this (on either side) is
# too thin for a change: every period-over-period surface (Period comparison,
# Conversion tile, Trial quality, Momentum) hides its change chip and says
# why, instead of printing ">500%" off two recaps.
SPARSE_BASE_MIN_RECAPS = 10


def thin_period(*periods: tuple[str, int]) -> tuple[str, int] | None:
    """First ``(label, recaps)`` under :data:`SPARSE_BASE_MIN_RECAPS`, else None."""
    for label, recaps in periods:
        if recaps < SPARSE_BASE_MIN_RECAPS:
            return label, int(recaps)
    return None


def sparse_base_note(*periods: tuple[str, int]) -> str | None:
    """Panel note naming the thin period when changes must be hidden, else None."""
    thin = thin_period(*periods)
    if thin is None:
        return None
    label, recaps = thin
    noun = "recap" if recaps == 1 else "recaps"
    return f"{label} had only {recaps:,} {noun} — % changes hidden."


def tenant_trend_program(tenant_id: int) -> str:
    """The tenant's ``insights_trend_series`` ("activity" or "sales")."""
    return (
        Tenant.objects.filter(id=tenant_id)
        .values_list("insights_trend_series", flat=True)
        .first()
        or Tenant.TREND_SERIES_ACTIVITY
    )


def tenant_tracks_dry_demos(tenant_id: int) -> bool:
    """True when one of the tenant's recap templates asks "Dry demo?"."""
    return CustomField.objects.filter(
        custom_recap_template__tenant_id=tenant_id,
        name__iregex=r"dry\s*demo",
    ).exists()


def window_to_inclusive_dates(window: tuple | None) -> tuple:
    """Half-open datetime ``(start, end)`` → inclusive ``(date, date)``."""
    if window is None:
        return None, None
    start, end = window
    return (
        start.date() if start is not None else None,
        (end - timedelta(days=1)).date() if end is not None else None,
    )


_CANS_RE = re.compile(r"\bcans?\b", re.IGNORECASE)
_PACKS_RE = re.compile(r"\bpacks?\b", re.IGNORECASE)


def sales_program_metrics(
    tenant_id: int,
    w_start: date | None,
    w_end: date | None,
    *,
    approved_between: tuple | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """THE Torch-style ("sales" trend series) metric set for one window.

    Every number comes from the recaps that land in the Conversion tile's
    rate (:func:`conversion_window_totals`: approved, non-archived,
    Retail / On-Premise, 3rd-party excluded, paired per recap). Product
    retail contributes consumers sampled; dry demos contribute people
    engaged. The rate is (sold product + sold dry) / (sampled product +
    engaged dry). Program KPIs, the Insights cards and the
    Period comparison all read this, so they agree with Conversion and the
    Monthly trend for the same dates.
    """
    conv_kw: dict = {"detail": True, "approved_between": approved_between}
    if states:
        conv_kw["states"] = states
    if chains:
        conv_kw["chains"] = chains
    if distributor_ids:
        conv_kw["distributor_ids"] = distributor_ids
    conv = conversion_window_totals(tenant_id, w_start, w_end, **conv_kw)
    counted = [r for r in conv["recaps"] if r["counted"]]
    custom_ids = [r["id"] for r in counted if r["kind"] == "custom"]
    legacy_ids = [r["id"] for r in counted if r["kind"] == "legacy"]

    out = {
        "recaps": len(counted),
        "demos": 0,
        # Blended CONV base (product sampled + dry people engaged). The dry
        # portion alone is ``dry_people_engaged``, not this field.
        "consumers_sampled": int(conv["base"]),
        "units_sold": int(conv["sold"]),
        "cans_sold": 0,
        "packs_sold": 0,
        "conversion_pct": (
            round(conv["sold"] / conv["base"] * 100, 1) if conv["base"] else None
        ),
        "dry_demos": int(conv["dry_n"]),
        # People engaged on counted dry recaps — not their consumers-sampled count.
        "dry_people_engaged": int(conv["dry_base"]),
        "unpaired_dry_demos": len(conv["unpaired"]),
        "first_time_consumers": 0,
        "first_time_base": 0,
        "brand_aware_consumers": 0,
        "willing_to_purchase": 0,
    }
    custom_base = {r["id"]: int(r["base"]) for r in counted if r["kind"] == "custom"}

    event_ids = set(
        CustomRecap.objects.filter(id__in=custom_ids).values_list("event_id", flat=True)
    ) | set(Recap.objects.filter(id__in=legacy_ids).values_list("event_id", flat=True))
    event_ids.discard(None)
    out["demos"] = len(event_ids)

    per_recap: dict[int, list[tuple[str | None, str | None]]] = {}
    tagged_by_fid = kpi_field_map_for_templates(tenant_id) if custom_ids else {}
    if tagged_by_fid:
        for recap_id, field_id, value in (
            CustomFieldValue.objects.filter(
                custom_field_id__in=list(tagged_by_fid),
                custom_recap_id__in=custom_ids,
            )
            .values_list("custom_recap_id", "custom_field_id", "value")
            .order_by("custom_recap_id")
            .iterator()
        ):
            per_recap.setdefault(recap_id, []).append(
                (tagged_by_fid.get(int(field_id)), value)
            )
    for recap_id, pairs in per_recap.items():
        _add_audience_from_pairs(pairs, out)
        # Trial quality's denominator: only recaps whose template asked
        # first-time (Brew Dr's Aug v1 template didn't).
        if any(
            _asks_first_time(name) and _leading_int(value) is not None
            for name, value in pairs
        ):
            out["first_time_base"] += custom_base.get(recap_id, 0)
        for name, count in _sold_unit_lines(pairs):
            decided = metric_mapping.confirmed_metric_of(name)
            if decided is not None:
                if decided == metric_mapping.UNITS_SOLD_SINGLE:
                    out["cans_sold"] += count
                elif decided == metric_mapping.UNITS_SOLD_PACK:
                    out["packs_sold"] += count
            elif _CANS_RE.search(name):
                out["cans_sold"] += count
            elif _PACKS_RE.search(name):
                out["packs_sold"] += count

    if legacy_ids:
        legacy_aud = ConsumerEngagements.objects.filter(recap_id__in=legacy_ids).aggregate(
            ft=Coalesce(Sum("first_time_consumers"), 0),
            ba=Coalesce(Sum("brand_aware_consumers"), 0),
            wp=Coalesce(Sum("willing_to_purchase_consumers"), 0),
        )
        out["first_time_consumers"] += int(legacy_aud["ft"])
        out["first_time_base"] += sum(
            int(r["base"]) for r in counted if r["kind"] == "legacy"
        )
        out["brand_aware_consumers"] += int(legacy_aud["ba"])
        out["willing_to_purchase"] += int(legacy_aud["wp"])
    return out


EMAILS_COLLECTED_FIELD = "Email addresses collected"
EMAIL_METHOD_FIELD = "Collection method"


def _choice_values(raw: str | None) -> list[str]:
    """A multi-select answer (JSON list, else comma text) as clean strings."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = text.split(",")
    if not isinstance(parsed, list):
        parsed = [parsed]
    return [str(v).strip() for v in parsed if str(v).strip()]


def emails_collected_metrics(
    tenant_id: int,
    w_start: date | None,
    w_end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Email sign-ups BAs recorded, across every program, for one window.

    Approved, non-archived, 3rd-party excluded (via
    :func:`_filter_event_window`). Only recaps that answered "Email addresses
    collected" count — a blank is not a zero — and the total is its own
    figure, never folded into consumers sampled or reach.
    """
    window = _inclusive_dates_to_window(w_start, w_end)
    rows = _apply_recap_territory_and_distributor(
        _approved_only(
            _filter_event_window(
                CustomFieldValue.objects.filter(
                    custom_recap__tenant_id=tenant_id,
                    custom_recap__archived_at__isnull=True,
                    custom_field__name__iexact=EMAILS_COLLECTED_FIELD,
                ),
                "custom_recap__event__",
                window,
            ),
            "custom_recap__",
        ),
        is_custom=True,
        recap_prefix="custom_recap__",
        event_prefix="custom_recap__event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    ).values_list("custom_recap_id", "value")
    per_recap: dict[int, int] = {}
    for recap_id, value in rows:
        count = _leading_int(value)
        if count is not None:
            per_recap[recap_id] = max(0, count)
    methods: dict[str, int] = {}
    if per_recap:
        for value in CustomFieldValue.objects.filter(
            custom_recap_id__in=list(per_recap),
            custom_field__name__iexact=EMAIL_METHOD_FIELD,
        ).values_list("value", flat=True):
            for method in _choice_values(value):
                methods[method] = methods.get(method, 0) + 1
    return {
        "emails": sum(per_recap.values()),
        "recaps": len(per_recap),
        "methods": sorted(methods.items(), key=lambda kv: (-kv[1], kv[0])),
    }


def date_range_label(a: date, b: date) -> str:
    """"Oct 1 – Oct 31, 2026"; one date when both ends are the same day."""
    if a == b:
        return a.strftime("%b %-d, %Y")
    if a.year == b.year:
        return f"{a.strftime('%b %-d')} – {b.strftime('%b %-d, %Y')}"
    return f"{a.strftime('%b %-d, %Y')} – {b.strftime('%b %-d, %Y')}"


def tenant_conversion_kpis(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    channel: str | None = None,
) -> dict:
    """Retail + On-Premise conversion for an inclusive date window + prior twin.

    Sold (products purchased / cans+packs) ÷ the per-recap base on
    approved, non-archived recaps whose activation type (Request type,
    else Event type, else template name) classifies as Retail or
    On-Premise (Event / Seeding / unclassified excluded). Product retail
    uses samples given / consumers sampled. A dry demo uses people engaged
    only; a missing or zero people-engaged count adds neither sold nor
    base (no fallback to consumers sampled). ``dry_engagements`` is that
    people-engaged total. Dry demos with no people engaged are listed in
    ``unpaired_dry_recap_ids``. Returns the window and the one before it
    (:func:`recaps.period_change.previous_window`) so Insights can show a
    period delta without a second round-trip. ``by_week`` / ``by_month`` and
    their ``previous_`` twins split each window by event date.

    The ``engagements`` key is the blended CONV denominator (product
    sampled + dry people engaged) kept under that GraphQL name.
    """
    if start is None or end is None:
        return {
            "sold": 0,
            "engagements": 0,
            "pct": None,
            "previous_sold": 0,
            "previous_engagements": 0,
            "previous_pct": None,
            "recaps": 0,
            "previous_recaps": 0,
            "events": 0,
            "previous_events": 0,
            "by_week": [],
            "previous_by_week": [],
            "by_month": [],
            "previous_by_month": [],
            "sparse_note": None,
            "dry_sold": 0,
            "dry_engagements": 0,
            "dry_recaps": 0,
            "unpaired_dry_recap_ids": [],
            "current_label": None,
            "previous_label": None,
            "start_date": None,
            "end_date": None,
        }

    from recaps.recap_types import CHANNEL_ALL, normalize_channel_filter
    from recaps.report_cache import cached_tenant_report

    norm_channel, _ = normalize_channel_filter(channel)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "states": sorted({(s or "").strip().upper() for s in (states or []) if (s or "").strip()}),
        "chains": sorted({(c or "").strip().casefold() for c in (chains or []) if (c or "").strip()}),
    }
    if norm_dist:
        cache_params["dist"] = norm_dist
    if norm_channel != CHANNEL_ALL:
        cache_params["channel"] = norm_channel

    # Neither is None here; a name the nested function can rely on for that.
    first_day, last_day = start, end

    def _compute() -> dict:
        prev_start, prev_end = previous_window(first_day, last_day)
        dist_kw = {"distributor_ids": norm_dist} if norm_dist else {}
        ch_kw = {"channel": norm_channel} if norm_channel != CHANNEL_ALL else {}
        scope: dict = {"states": states, "chains": chains, **dist_kw, **ch_kw}
        split: dict = {"by_week": True, "by_month": True}
        cur = conversion_window_totals(tenant_id, start, end, **split, **scope)
        prev = conversion_window_totals(tenant_id, prev_start, prev_end, **split, **scope)
        cur_sold, cur_sampled = cur["sold"], cur["base"]
        prev_sold, prev_sampled = prev["sold"], prev["base"]

        cur_label = date_range_label(first_day, last_day)
        prev_label = date_range_label(prev_start, prev_end)
        return {
            "sold": int(cur_sold),
            "engagements": int(cur_sampled),
            "pct": _conversion_pct(cur_sold, cur_sampled),
            "previous_sold": int(prev_sold),
            "previous_engagements": int(prev_sampled),
            "previous_pct": _conversion_pct(prev_sold, prev_sampled),
            "recaps": int(cur["n"]),
            "previous_recaps": int(prev["n"]),
            "events": int(cur["events"]),
            "previous_events": int(prev["events"]),
            "by_week": _conversion_weeks(cur, first_day, last_day),
            "previous_by_week": _conversion_weeks(prev, prev_start, prev_end),
            "by_month": _conversion_months(cur, first_day, last_day),
            "previous_by_month": _conversion_months(prev, prev_start, prev_end),
            "sparse_note": sparse_base_note(
                (prev_label, int(prev["n"])), (cur_label, int(cur["n"]))
            ),
            "dry_sold": int(cur["dry_sold"]),
            "dry_engagements": int(cur["dry_base"]),
            "dry_recaps": int(cur["dry_n"]),
            "unpaired_dry_recap_ids": cur["unpaired"],
            "current_label": cur_label,
            "previous_label": prev_label,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }

    return cached_tenant_report(
        # v3: adds the monthly splits; a whole month, quarter or year compares
        # with the one before it.
        "tenant_conversion_kpis_v3",
        tenant_id,
        cache_params,
        _compute,
        domain="core_recaps",
    )


def _combine_conversion_window_totals(a: dict, b: dict) -> dict:
    """Combine two disjoint ``conversion_window_totals`` dicts without a 3rd DB scan."""
    return {
        "sold": int(a.get("sold") or 0) + int(b.get("sold") or 0),
        "base": int(a.get("base") or 0) + int(b.get("base") or 0),
        "n": int(a.get("n") or 0) + int(b.get("n") or 0),
        "dry_sold": int(a.get("dry_sold") or 0) + int(b.get("dry_sold") or 0),
        "dry_base": int(a.get("dry_base") or 0) + int(b.get("dry_base") or 0),
        "dry_n": int(a.get("dry_n") or 0) + int(b.get("dry_n") or 0),
        "unpaired": sorted(
            set(a.get("unpaired") or ()) | set(b.get("unpaired") or ())
        ),
    }


def tenant_channel_split(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Split approved program performance into In-Store Retail, On-Premise, and Field Events.

    Zero DB migrations; reuses ``recaps.recap_types`` classification,
    ``consumer_rows``, and ``conversion_window_totals`` under ``cached_tenant_report``.
    """
    from collections import defaultdict

    from ambassadors.models import Attendance
    from events.models import Event
    from recaps.consumer_breakdown import consumer_rows, locate_rows
    from recaps.recap_types import (
        CHANNEL_ONPREM,
        CHANNEL_RETAIL,
        FIELD_RECAP_TYPES,
        RECAP_TYPE_ONPREM,
        RECAP_TYPE_RETAIL,
        classify_recap_type_from_names,
    )
    from recaps.report_cache import cached_tenant_report
    from recaps.types import (
        _account_spend_from_fields,
        _people_engaged_from_fields,
    )
    from utils.graphql.territory import (
        normalize_chains,
        normalize_states,
        recap_chains_q,
        recap_states_q,
    )

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in (distributor_ids or [])})
    cache_params: dict = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    def _compute() -> dict:
        dist_kw = {"distributor_ids": norm_dist} if norm_dist else {}
        rows_all = consumer_rows(
            tenant_id,
            start,
            end,
            include_archived=False,
            states=norm_states or None,
            chains=norm_chains or None,
            **dist_kw,
        )
        # Doors are physical stores, not store names: 40 Total Wines are 40.
        rows_all = locate_rows(tenant_id, rows_all)
        rows_store = [
            r
            for r in rows_all
            if (r.get("recap_type") or RECAP_TYPE_RETAIL)
            in (RECAP_TYPE_RETAIL, RECAP_TYPE_ONPREM)
        ]
        rows_field = [
            r
            for r in rows_all
            if (r.get("recap_type") or RECAP_TYPE_RETAIL) in FIELD_RECAP_TYPES
        ]

        # Also count approved recaps that may have 0 sampled or dry-demo/spend entries.
        window = _inclusive_dates_to_window(start, end)
        custom_st_q = recap_states_q(norm_states or None)
        custom_ch_q = recap_chains_q(norm_chains or None, is_custom=True)
        legacy_st_q = recap_states_q(norm_states or None)
        legacy_ch_q = recap_chains_q(norm_chains or None, is_custom=False)

        custom_qs = _approved_only(
            _filter_event_window(
                CustomRecap.objects.filter(
                    tenant_id=tenant_id, archived_at__isnull=True
                ),
                "event__",
                window,
            ),
            "",
        )
        legacy_qs = _approved_only(
            _filter_event_window(
                Recap.objects.filter(
                    event__tenant_id=tenant_id, archived_at__isnull=True
                ),
                "event__",
                window,
            ),
            "",
        )
        if custom_st_q is not None:
            custom_qs = custom_qs.filter(custom_st_q)
        if custom_ch_q is not None:
            custom_qs = custom_qs.filter(custom_ch_q)
        if legacy_st_q is not None:
            legacy_qs = legacy_qs.filter(legacy_st_q)
        if legacy_ch_q is not None:
            legacy_qs = legacy_qs.filter(legacy_ch_q)
        if norm_dist:
            from events.distributor_scope import recap_distributor_q

            custom_qs = custom_qs.filter(recap_distributor_q(norm_dist))
            legacy_qs = legacy_qs.filter(recap_distributor_q(norm_dist))

        recap_meta: dict[tuple[str, int], dict] = {}
        onprem_custom_ids: list[int] = []
        field_custom_ids: list[int] = []
        field_legacy_ids: list[int] = []
        field_event_ids: set[int] = set()
        onprem_account_spend = 0.0

        for (
            rid,
            ev_id,
            tpl_name,
            tpl_et,
            ev_et,
            ev_tpl,
            req_rt,
        ) in custom_qs.values_list(
            "id",
            "event_id",
            "custom_recap_template__name",
            "custom_recap_template__event_type__name",
            "event__event_type__name",
            "event__custom_recap_template__name",
            "event__request__request_type__name",
        ).iterator():
            rtype = classify_recap_type_from_names(
                tpl_name, tpl_et, ev_et, ev_tpl, req_rt
            )
            recap_meta[("custom", int(rid))] = {
                "recap_type": rtype,
                "event_id": int(ev_id) if ev_id is not None else None,
            }
            if rtype == RECAP_TYPE_ONPREM:
                onprem_custom_ids.append(int(rid))
            elif rtype in FIELD_RECAP_TYPES:
                field_custom_ids.append(int(rid))
                if ev_id is not None:
                    field_event_ids.add(int(ev_id))

        for (
            rid,
            ev_id,
            ev_et,
            ev_tpl,
            req_rt,
            acct_spend,
            tot_eng,
        ) in legacy_qs.values_list(
            "id",
            "event_id",
            "event__event_type__name",
            "event__custom_recap_template__name",
            "event__request__request_type__name",
            "account_spend_amount",
            "total_engagements",
        ).iterator():
            rtype = classify_recap_type_from_names(ev_et, ev_tpl, req_rt)
            recap_meta[("legacy", int(rid))] = {
                "recap_type": rtype,
                "event_id": int(ev_id) if ev_id is not None else None,
                "total_engagements": int(tot_eng or 0),
            }
            if rtype == RECAP_TYPE_ONPREM and acct_spend is not None and float(acct_spend) > 0:
                onprem_account_spend += float(acct_spend)
            elif rtype in FIELD_RECAP_TYPES:
                field_legacy_ids.append(int(rid))
                if ev_id is not None:
                    field_event_ids.add(int(ev_id))

        # Populate fallback account spend & people engaged from custom fields.
        if onprem_custom_ids:
            op_pairs: dict[int, list[tuple[str | None, str | None]]] = {}
            for cid, fname, val in CustomFieldValue.objects.filter(
                custom_recap_id__in=onprem_custom_ids
            ).values_list("custom_recap_id", "custom_field__name", "value").iterator():
                op_pairs.setdefault(int(cid), []).append((fname, val))
            for cid in onprem_custom_ids:
                amt = _account_spend_from_fields(op_pairs.get(cid, []))
                if amt is not None and amt > 0:
                    onprem_account_spend += float(amt)

        field_people_engaged_extra = 0
        # Purchase intent on field events: answers over consumers sampled, only
        # from recaps that recorded both. A recorded 0 is an answer.
        field_intent_num = 0
        field_intent_den = 0
        field_willing: dict[int, int] = {}
        if field_custom_ids:
            f_pairs: dict[int, list[tuple[str | None, str | None]]] = {}
            for cid, fname, val in CustomFieldValue.objects.filter(
                custom_recap_id__in=field_custom_ids
            ).values_list("custom_recap_id", "custom_field__name", "value").iterator():
                f_pairs.setdefault(int(cid), []).append((fname, val))
            for cid in field_custom_ids:
                plist = f_pairs.get(cid, [])
                pe = _people_engaged_from_fields(plist)
                if pe is not None and pe > 0:
                    field_people_engaged_extra += int(pe)
                answered: defaultdict[str, int] = defaultdict(int)
                _add_audience_from_pairs(plist, answered)
                if "willing_to_purchase" in answered:
                    field_willing[cid] = answered["willing_to_purchase"]

        if field_legacy_ids:
            leg_aud = ConsumerEngagements.objects.filter(
                recap_id__in=field_legacy_ids,
                total_consumer__isnull=False,
                willing_to_purchase_consumers__isnull=False,
            ).aggregate(
                c=Coalesce(Sum("total_consumer"), 0),
                wp=Coalesce(Sum("willing_to_purchase_consumers"), 0),
            )
            field_intent_num += int(leg_aud["wp"] or 0)
            field_intent_den += int(leg_aud["c"] or 0)

        # Compute field hours (clocked duration first, else scheduled duration).
        field_hours = 0.0
        if field_event_ids:
            ins: dict[tuple[int, int], object] = {}
            outs: dict[tuple[int, int], object] = {}
            for ev_id, amb_id, src, when in Attendance.objects.filter(
                event_id__in=list(field_event_ids),
                ambassador_id__isnull=False,
                source__name__in=("clock_in", "clock_out"),
            ).values_list("event_id", "ambassador_id", "source__name", "clock_time"):
                if ev_id is None or amb_id is None or when is None:
                    continue
                key = (int(ev_id), int(amb_id))
                if src == "clock_in":
                    if key not in ins or when < ins[key]:
                        ins[key] = when
                elif src == "clock_out":
                    if key not in outs or when > outs[key]:
                        outs[key] = when
            clocked_by_ev: dict[int, float] = {}
            for (ev_id, amb_id), cin in ins.items():
                cout = outs.get((ev_id, amb_id))
                if cout is None:
                    continue
                secs = (cout - cin).total_seconds()
                if 600 <= secs <= 18 * 3600:
                    clocked_by_ev[ev_id] = clocked_by_ev.get(ev_id, 0.0) + (
                        secs / 3600.0
                    )
            for ev_id, st, et in Event.objects.filter(
                id__in=field_event_ids
            ).values_list("id", "start_time", "end_time"):
                eid = int(ev_id)
                if eid in clocked_by_ev:
                    field_hours += clocked_by_ev[eid]
                elif st and et:
                    secs = (et - st).total_seconds()
                    if 600 <= secs <= 18 * 3600:
                        field_hours += secs / 3600.0

        retail_recaps = 0
        onprem_recaps = 0
        field_recaps = 0
        retail_event_ids: set[int] = set()
        onprem_event_ids: set[int] = set()
        field_ev_seen: set[int] = set()

        for (_k, _rid), meta in recap_meta.items():
            rt = meta["recap_type"]
            eid = meta["event_id"]
            if rt == RECAP_TYPE_RETAIL:
                retail_recaps += 1
                if eid is not None:
                    retail_event_ids.add(eid)
            elif rt == RECAP_TYPE_ONPREM:
                onprem_recaps += 1
                if eid is not None:
                    onprem_event_ids.add(eid)
            elif rt in FIELD_RECAP_TYPES:
                field_recaps += 1
                if eid is not None:
                    field_ev_seen.add(eid)

        retail_sampled = 0
        onprem_sampled = 0
        field_sampled = 0
        retail_doors: set[str] = set()
        onprem_accounts: set[str] = set()
        field_venues: set[str] = set()

        for r in rows_store:
            rt = r.get("recap_type") or RECAP_TYPE_RETAIL
            c = int(r.get("consumers") or 0)
            place = r.get("door") or ""
            if rt == RECAP_TYPE_RETAIL:
                retail_sampled += c
                if place:
                    retail_doors.add(place)
            elif rt == RECAP_TYPE_ONPREM:
                onprem_sampled += c
                if place:
                    onprem_accounts.add(place)

        field_sampled_events: set[int] = set()
        for r in rows_field:
            c = int(r.get("consumers") or 0)
            place = r.get("door") or ""
            field_sampled += c
            if r.get("event") is not None:
                field_sampled_events.add(int(r["event"]))
            if place:
                field_venues.add(place)
            if r.get("kind") == "custom" and r.get("id") in field_willing:
                field_intent_num += field_willing[r["id"]]
                field_intent_den += c

        # Channel-scoped conversion totals: retail and onprem are disjoint and
        # union to the exact store channel predicate, so derive conv_store in
        # Python instead of running a 3rd redundant conversion_window_totals scan.
        conv_retail = conversion_window_totals(
            tenant_id,
            start,
            end,
            states=norm_states or None,
            chains=norm_chains or None,
            channel=CHANNEL_RETAIL,
            **dist_kw,
        )
        conv_onprem = conversion_window_totals(
            tenant_id,
            start,
            end,
            states=norm_states or None,
            chains=norm_chains or None,
            channel=CHANNEL_ONPREM,
            **dist_kw,
        )
        conv_store = _combine_conversion_window_totals(conv_retail, conv_onprem)

        store_events = len(retail_event_ids | onprem_event_ids)
        retail_events = len(retail_event_ids)
        onprem_events = len(onprem_event_ids)
        field_events = len(field_ev_seen)
        total_events = len(
            {m["event_id"] for m in recap_meta.values() if m["event_id"] is not None}
        )
        store_sampled = retail_sampled + onprem_sampled
        field_people_engaged = max(field_sampled, field_people_engaged_extra)
        field_samples_per_hour = (
            round(field_sampled / field_hours, 1)
            if field_hours > 0 and field_sampled > 0
            else None
        )
        # Only events that recorded a sampled number: one whose count was left
        # blank would drag the average down as if nobody came.
        field_avg_per_event = (
            round(field_sampled / len(field_sampled_events), 1)
            if field_sampled_events and field_sampled > 0
            else None
        )
        field_purchase_intent_pct = (
            round(min(100.0, (field_intent_num / field_intent_den) * 100.0), 1)
            if field_intent_den > 0
            else None
        )

        store_recaps = retail_recaps + onprem_recaps
        has_multiple = bool(
            (store_recaps > 0 and field_recaps > 0)
            or (retail_recaps > 0 and onprem_recaps > 0)
        )
        return {
            "has_multiple_channels": has_multiple,
            "retail_recaps": retail_recaps,
            "onprem_recaps": onprem_recaps,
            "field_recaps": field_recaps,
            "total_recaps": len(recap_meta),
            "total_events": total_events,
            "store_events": store_events,
            "store_sampled": store_sampled,
            "store_units_sold": int(conv_store["sold"]),
            "store_conversion_base": int(conv_store["base"]),
            "store_conversion_pct": _conversion_pct(
                int(conv_store["sold"]), int(conv_store["base"])
            ),
            "store_doors_hit": len(retail_doors | onprem_accounts),
            "retail_events": retail_events,
            "retail_sampled": retail_sampled,
            "retail_units_sold": int(conv_retail["sold"]),
            "retail_conversion_pct": _conversion_pct(
                int(conv_retail["sold"]), int(conv_retail["base"])
            ),
            "retail_doors_hit": len(retail_doors),
            "onprem_events": onprem_events,
            "onprem_sampled": onprem_sampled,
            "onprem_units_sold": int(conv_onprem["sold"]),
            "onprem_conversion_pct": _conversion_pct(
                int(conv_onprem["sold"]), int(conv_onprem["base"])
            ),
            "onprem_account_spend": round(onprem_account_spend, 2),
            "onprem_accounts_hit": len(onprem_accounts),
            "field_events": field_events,
            "field_sampled": field_sampled,
            "field_people_engaged": field_people_engaged,
            "field_hours": round(field_hours, 1),
            "field_samples_per_hour": field_samples_per_hour,
            "field_avg_per_event": field_avg_per_event,
            "field_purchase_intent_pct": field_purchase_intent_pct,
            "field_venues_hit": len(field_venues),
        }

    return cached_tenant_report(
        # v3: adds total_events; the field average divides by sampled events.
        "tenant_channel_split_v3",
        tenant_id,
        cache_params,
        _compute,
        domain="core_recaps",
    )


# Cap so Program pulse stays a short strip — never a full catalog dump.
SKU_PULSE_LIMIT = 8


def _sku_pulse_label(name: str | None, type_name: str | None) -> str | None:
    """Catalog-style ``Type — Name`` when a product type exists."""
    from recaps.catalog_hygiene import is_placeholder_sku_name

    product = (name or "").strip()
    if not product or is_placeholder_sku_name(product):
        return None
    cat = (type_name or "").strip()
    if cat and is_placeholder_sku_name(cat):
        cat = ""
    return f"{cat} — {product}" if cat else product


def tenant_sku_pulse(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    limit: int = SKU_PULSE_LIMIT,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """Top catalog SKUs by samples handed out (approved recaps only).

    Sums structured ``CustomRecapProductSample`` + legacy ``ProductSamples``
    quantities in the inclusive event-date window. No session-count fallback —
    session hits are not units handed out and must not look like sample volume.

    Products purchased is intentionally omitted here: Torch and most custom
    templates log purchased as free-text totals (cans/packs), not per catalog
    row. Pair this with :func:`tenant_conversion_kpis` sold for the aggregate
    purchased figure — never invent a per-SKU purchased column.

    Returns::

        {
          "mode": "quantity" | "none",
          "items": [{"product": str, "samples": int}, ...],  # top ``limit``
          "total_samples": int,
          "start_date": str | None,
          "end_date": str | None,
        }
    """
    from recaps.catalog_hygiene import format_sku_name_map, is_placeholder_sku_name
    from recaps.report_cache import cached_tenant_report
    from tenants.models import Tenant
    from utils.graphql.territory import (
        normalize_chains,
        normalize_states,
        recap_chains_q,
        recap_states_q,
    )

    if start is None or end is None:
        return {
            "mode": "none",
            "items": [],
            "total_samples": 0,
            "start_date": None,
            "end_date": None,
        }

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "limit": max(0, int(limit)),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    def _compute() -> dict:
        window = _inclusive_dates_to_window(start, end)
        by_product: dict[int, dict] = {}

        def _accumulate(rows) -> None:
            for row in rows:
                pid = row.get("product_id")
                if pid is None:
                    continue
                qty = int(row.get("total") or 0)
                if qty <= 0:
                    continue
                raw_name = (row.get("product__name") or "").strip()
                if not raw_name or is_placeholder_sku_name(raw_name):
                    continue
                key = int(pid)
                bucket = by_product.get(key)
                if bucket is None:
                    by_product[key] = {
                        "raw_name": raw_name,
                        "type_name": row.get("product__product_type__name"),
                        "samples": qty,
                    }
                else:
                    bucket["samples"] += qty

        custom_qs = _approved_only(
            _filter_event_window(
                CustomRecapProductSample.objects.filter(
                    custom_recap__tenant_id=tenant_id
                ),
                "custom_recap__event__",
                window,
            ),
            "custom_recap__",
        )
        c_st_q = recap_states_q(
            norm_states,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        c_ch_q = recap_chains_q(
            norm_chains,
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        if c_st_q is not None:
            custom_qs = custom_qs.filter(c_st_q)
        if c_ch_q is not None:
            custom_qs = custom_qs.filter(c_ch_q)
        if norm_dist:
            from events.distributor_scope import recap_distributor_q

            custom_qs = custom_qs.filter(
                recap_distributor_q(norm_dist, event_prefix="custom_recap__event__")
            )
        custom_rows = custom_qs.values(
            "product_id", "product__name", "product__product_type__name"
        ).annotate(total=Coalesce(Sum("quantity"), 0))
        _accumulate(custom_rows)

        legacy_qs = _approved_only(
            _filter_event_window(
                ProductSamples.objects.filter(recap__event__tenant_id=tenant_id),
                "recap__event__",
                window,
            ),
            "recap__",
        )
        l_st_q = recap_states_q(
            norm_states, recap_prefix="recap__", event_prefix="recap__event__"
        )
        l_ch_q = recap_chains_q(
            norm_chains,
            is_custom=False,
            recap_prefix="recap__",
            event_prefix="recap__event__",
        )
        if l_st_q is not None:
            legacy_qs = legacy_qs.filter(l_st_q)
        if l_ch_q is not None:
            legacy_qs = legacy_qs.filter(l_ch_q)
        if norm_dist:
            from events.distributor_scope import recap_distributor_q

            legacy_qs = legacy_qs.filter(
                recap_distributor_q(norm_dist, event_prefix="recap__event__")
            )
        legacy_rows = legacy_qs.values(
            "product_id", "product__name", "product__product_type__name"
        ).annotate(total=Coalesce(Sum("quantity"), 0))
        _accumulate(legacy_rows)

        if by_product:
            tenant_name = (
                Tenant.objects.filter(id=tenant_id).values_list("name", flat=True).first()
                or ""
            )
            ordered_pids = sorted(
                by_product,
                key=lambda pid: (-int(by_product[pid]["samples"]), pid),
            )
            display_names = format_sku_name_map(
                {pid: by_product[pid]["raw_name"] for pid in ordered_pids},
                tenant_name,
            )
        else:
            ordered_pids = []
            display_names = {}

        merged_by_label: dict[str, dict] = {}
        for pid in ordered_pids:
            entry = by_product[pid]
            clean_name = display_names.get(pid) or entry["raw_name"]
            label = _sku_pulse_label(clean_name, entry["type_name"])
            if not label:
                continue
            fold_key = label.casefold()
            existing = merged_by_label.get(fold_key)
            if existing is None:
                merged_by_label[fold_key] = {
                    "product": label,
                    "samples": int(entry["samples"]),
                }
            else:
                existing["samples"] += int(entry["samples"])

        items = sorted(
            merged_by_label.values(),
            key=lambda row: (-int(row["samples"]), str(row["product"])),
        )
        total_samples = sum(int(row["samples"]) for row in items)
        top = items[: max(0, int(limit))]

        return {
            "mode": "quantity" if top else "none",
            "items": [
                {"product": row["product"], "samples": int(row["samples"])}
                for row in top
            ],
            "total_samples": int(total_samples),
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
        }

    return cached_tenant_report(
        "tenant_sku_pulse",
        tenant_id,
        cache_params,
        _compute,
        domain="core_recaps",
    )


def tenant_field_cadence(
    tenant_id: int,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """This-week field pulse: scheduled next 7d vs approved recaps last 7d.

    Scheduled uses Tracker Request.date (confirmed/completed) for today→+6.
    Approved recaps use the Insights event-date / approved-only count for
    today-6→today — not the old 30D scheduled→filed funnel.
    """
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    today = timezone.localdate()
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "today": today.isoformat(),
        "states": norm_states,
        "chains": norm_chains,
    }
    if norm_dist:
        cache_params["dist"] = norm_dist

    def _compute() -> dict:
        schedule_start = today
        schedule_end = today + timedelta(days=6)
        approved_start = today - timedelta(days=6)
        approved_end = today

        scope_kw: dict = {}
        if norm_states:
            scope_kw["states"] = norm_states
        if norm_chains:
            scope_kw["chains"] = norm_chains
        if norm_dist:
            scope_kw["distributor_ids"] = norm_dist

        scheduled = tenant_program_health(
            tenant_id, start=schedule_start, end=schedule_end, **scope_kw
        )["scheduled"]
        window = _inclusive_dates_to_window(approved_start, approved_end)
        _, approved_recaps = _tenant_event_recap_counts_window(
            tenant_id, window, **scope_kw
        )
        return {
            "scheduled_next_7": int(scheduled),
            "approved_recaps_last_7": int(approved_recaps),
            "schedule_start": schedule_start.isoformat(),
            "schedule_end": schedule_end.isoformat(),
            "approved_start": approved_start.isoformat(),
            "approved_end": approved_end.isoformat(),
        }

    return cached_tenant_report(
        "tenant_field_cadence",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=300,
        domain="core_recaps",
    )


# An event is live unless the Request it hangs off was soft-deleted
# (deleteRequest only sets Request.deleted_at; the event and its recaps stay).
# Standalone events have no request and are kept.
_LIVE_REQUEST_Q = Q(request__isnull=True) | Q(request__deleted_at__isnull=True)


def _recent_event_lines(
    tenant_id: int,
    *,
    client_safe: bool = False,
    distributor_ids: list[int] | None = None,
) -> list[str]:
    """Up to :data:`MAX_RECENT_EVENTS` recent events as 'name · date · city, ST'.

    Ordered most-recent-first by event date (NULL dates last). Only the
    capped slice is materialized; ``select_related`` avoids per-row joins.
    ``client_safe`` leaves out events under a soft-deleted request.
    """
    events = Event.objects.filter(tenant_id=tenant_id)
    if client_safe:
        events = events.filter(_LIVE_REQUEST_Q)
    if distributor_ids:
        events = events.filter(event_distributor_q(distributor_ids))
    events = events.select_related("location", "state").order_by("-date", "-id")[
        :MAX_RECENT_EVENTS
    ]
    lines: list[str] = []
    for ev in events:
        name = (getattr(ev, "name", None) or "").strip() or "(event)"
        date_val = getattr(ev, "date", None)
        date_str = date_val.strftime("%b %-d, %Y") if date_val else "no date"
        city = getattr(getattr(ev, "location", None), "name", None)
        state = getattr(getattr(ev, "state", None), "name", None)
        where = ", ".join(p for p in (city, state) if p) or "location n/a"
        lines.append(f"- {name} · {date_str} · {where}")
    return lines


def _clean_quote(text: str | None) -> str | None:
    """Collapse whitespace + length-trim a single quote (None if empty)."""
    if not text:
        return None
    cleaned = " ".join(str(text).split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_QUOTE_CHARS:
        cleaned = clip_words(cleaned, MAX_QUOTE_CHARS)
    return cleaned


def _recent_quote_lines(
    tenant_id: int,
    *,
    client_safe: bool = False,
    distributor_ids: list[int] | None = None,
) -> list[str]:
    """Up to :data:`MAX_RECENT_QUOTES` recent consumer quotes/highlights.

    Pulls only the ``quotes`` / ``positive_stories`` text columns from the
    most recent legacy :class:`recaps.models.ConsumerFeedback` rows (scoped
    through ``recap__event__tenant_id``), deduped on cleaned text. Custom
    recaps store highlights as free-text fields with no reliable typed
    column, so — to keep this bounded and cheap — the quotes section draws
    from legacy feedback only; the KPI sums above still cover both shapes.
    """
    rows = ConsumerFeedback.objects.filter(recap__event__tenant_id=tenant_id)
    if client_safe:
        # What a client may be shown: approved, not archived, and not under
        # a soft-deleted request. A needs-review recap's quotes stay out.
        rows = rows.filter(
            Q(recap__event__request__isnull=True)
            | Q(recap__event__request__deleted_at__isnull=True),
            recap__approved=True,
            recap__archived_at__isnull=True,
        )
    if distributor_ids:
        rows = rows.filter(
            recap_distributor_q(distributor_ids, event_prefix="recap__event__")
        )
    rows = rows.order_by("-created_at", "-id").values_list(
        "quotes", "positive_stories"
    )
    lines: list[str] = []
    seen: set[str] = set()
    for quotes, stories in rows.iterator():
        for raw in (quotes, stories):
            cleaned = _clean_quote(raw)
            if not cleaned:
                continue
            key = cleaned.lower()
            if key in seen:
                continue
            seen.add(key)
            lines.append(f'- "{cleaned}"')
            if len(lines) >= MAX_RECENT_QUOTES:
                return lines
    return lines


def build_tenant_overview(
    tenant_id: int,
    *,
    client_safe: bool = False,
    distributor_ids: list[int] | None = None,
) -> str:
    """Render a compact plaintext summary of ONE tenant's whole dataset.

    Includes the brand/tenant name; headline totals (# campaigns, #
    events, # recaps, overall activity date range); the nine summed KPIs
    (same field set as the per-campaign report, across both recap shapes);
    up to ten most recent events; and up to ten recent consumer quotes.

    Every total is a database aggregate and the two list sections are
    hard-capped, so the output stays a few dozen lines regardless of how
    much activity the tenant has — keeping the downstream AI prompt
    small. Raises :class:`tenants.models.Tenant.DoesNotExist` if no tenant
    matches ``tenant_id`` (the resolver translates that to a degradation
    reason).

    ``client_safe`` is for a brand user's Ask AI question. The KPI totals
    and counts are approved-only for everyone; with ``client_safe`` the
    quotes are too, and events and dates under a soft-deleted request are
    left out. Staff callers leave it off and get the text they always got.
    ``distributor_ids`` keeps the whole text to those distributors' events.
    """
    tenant = Tenant.objects.get(id=tenant_id)

    # Headline counts — each a single COUNT(*) in the DB. Event/recap
    # counts come from the shared helper the structured resolver also uses.
    campaigns = Request.objects.filter(tenant_id=tenant_id, deleted_at__isnull=True)
    if distributor_ids:
        campaigns = campaigns.filter(distributor_id__in=distributor_ids)
    campaign_count = campaigns.count()
    event_count, recap_count = tenant_event_recap_counts(
        tenant_id, distributor_ids=distributor_ids
    )

    # Overall activity date range over the tenant's events (reuse the
    # campaign report's label formatter). Min/Max are computed in the DB —
    # a single aggregate query, no event rows pulled into Python.
    span_events = Event.objects.filter(tenant_id=tenant_id, date__isnull=False)
    if client_safe:
        span_events = span_events.filter(_LIVE_REQUEST_Q)
    if distributor_ids:
        span_events = span_events.filter(event_distributor_q(distributor_ids))
    span = span_events.aggregate(_lo=Min("date"), _hi=Max("date"))
    lo, hi = span["_lo"], span["_hi"]
    if lo and hi:
        # Synthesize the two endpoints into the shape _format_date_range
        # expects (objects exposing a `.date` datetime).
        class _D:
            def __init__(self, d):
                self.date = d

        date_range = _format_date_range([_D(lo), _D(hi)])
    else:
        date_range = None

    kpis = tenant_kpi_totals(tenant_id, distributor_ids=distributor_ids)

    lines = [
        f"Brand: {tenant.name or 'N/A'}",
        f"Campaigns (requests): {campaign_count}",
        f"Events: {event_count}",
        f"Recaps: {recap_count}",
        f"Activity date range: {date_range or 'N/A'}",
        "",
        "Aggregate KPIs across all recaps:",
        f"- Consumers reached: {kpis.consumers_reached}",
        f"- Samples distributed: {kpis.samples_distributed}",
        f"- Products sold: {kpis.products_sold}",
        f"- Cans sold: {kpis.cans_sold}",
        f"- Packs sold: {kpis.packs_sold}",
        f"- Total engagements: {kpis.total_engagements}",
        f"- First-time consumers: {kpis.first_time_consumers}",
        f"- Brand-aware consumers: {kpis.brand_aware_consumers}",
        f"- Willing to purchase: {kpis.willing_to_purchase}",
    ]

    event_lines = _recent_event_lines(
        tenant_id, client_safe=client_safe, distributor_ids=distributor_ids
    )
    if event_lines:
        lines.append("")
        lines.append(f"Most recent events (up to {MAX_RECENT_EVENTS}):")
        lines.extend(event_lines)

    quote_lines = _recent_quote_lines(
        tenant_id, client_safe=client_safe, distributor_ids=distributor_ids
    )
    if quote_lines:
        lines.append("")
        lines.append(f"Recent consumer quotes (up to {MAX_RECENT_QUOTES}):")
        lines.extend(quote_lines)

    return "\n".join(lines)
