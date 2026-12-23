"""Proactive "what's notable" insights for one tenant — DETERMINISTIC.

The dashboard surfaces a short list of headline observations about a client's
activation program — consumers sampled, samples handed out (when distinct),
sales, new audience, and momentum — WITHOUT the user asking. This module owns
the computation of those buckets.

This used to ask OpenAI for 3–6 free-form themes. That was inconsistent
run-to-run and, worse, once dramatized the CURRENT/empty month (a month that
hasn't started yet) as a scary "-100% collapse". It has been replaced with
FIXED, deterministic, templated buckets computed straight from the shared
:mod:`recaps.tenant_overview` aggregates — no AI call, no token cost, and the
same numbers the ``tenantKpis`` charts show.

* :func:`build_insight_buckets` — the deterministic builder. Returns ``[]`` for
  a tenant with no activity, otherwise the fixed buckets:
  ``reach`` (consumers sampled), optional ``sampling`` only when sample units
  differ from consumers, ``sales``, ``new_audience``, ``momentum`` — except
  ``momentum`` is omitted when the tenant has fewer than one *active* month
  (so we never emit a misleading card). Each bucket is a dict
  ``{key, title, detail, sentiment, metric}`` with every number formatted with
  thousands separators; a number is NEVER fabricated. The same headcount is
  NEVER labeled both "consumers reached" and "samples handed out".
* :func:`build_tenant_insights` — thin back-compat wrapper that returns
  :func:`build_insight_buckets` (so the snapshot/cron path keeps working
  without any AI code). It never raises; any error degrades to ``[]``.
* :func:`get_or_refresh_tenant_insights` — the snapshot front door, retained
  so the cron command and any cached path keep a stable signature. Buckets are
  cheap and deterministic, so it simply computes them live and (when there is
  something to show) persists a snapshot; it NEVER raises.

Design rules (mirroring the rest of the report surface):

* **Reuse, don't re-aggregate.** Every number comes from
  :func:`recaps.tenant_overview.tenant_kpi_totals`,
  :func:`recaps.tenant_overview.tenant_event_recap_counts`, and
  :func:`recaps.tenant_overview.tenant_monthly_trend`, so the buckets agree
  with the ``tenantKpis`` chart and the text overview.
* **Never invent a number, never dramatize an empty month.** The Momentum
  bucket compares only months that actually have activity, so the empty
  current/future month can never become a "-100%" card. Whether a change is
  shown at all is :mod:`recaps.period_change`'s call, as everywhere else.
* **One definition per metric.** Consumers sampled ≠ samples handed out;
  when the API mirrors one into the other, Insights shows a single card.

Everything here is synchronous Django ORM — the GraphQL resolver computes the
buckets live and the cron command calls the entry points directly.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from django.utils import timezone

from recaps.period_change import Change, percent_change, point_change
from recaps.tenant_overview import (
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    _tenant_kpi_totals_window,
    emails_collected_metrics,
    sales_program_metrics,
    tenant_event_recap_counts,
    tenant_kpi_totals,
    tenant_monthly_trend,
    tenant_trend_program,
)

# Sentiments the frontend knows how to render. Buckets only ever set one of
# these three; anything else would be normalised to "neutral" downstream.
_VALID_SENTIMENTS = frozenset({"positive", "neutral", "attention"})

# A month-over-month drop at least this steep flips Momentum to "attention"
# (a meaningful decline worth a callout) rather than plain "neutral".
_MOMENTUM_ATTENTION_PCT = -25

# Abbreviated month names indexed 1..12 (index 0 unused), for "2026-04" -> "Apr".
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


def _short_month(month: str) -> str:
    """Shorten a ``"YYYY-MM"`` trend key to a month abbreviation (``"Apr"``).

    Falls back to the raw input if it can't be parsed, so a malformed key
    never raises — it just renders verbatim.
    """
    try:
        _year, mm = month.split("-")
        idx = int(mm)
    except (ValueError, AttributeError):
        return month
    if 1 <= idx <= 12:
        return _MONTH_ABBR[idx]
    return month


def _momentum_bucket(trend: list) -> dict | None:
    """Build the Momentum bucket from the monthly trend, or None to skip it.

    THE fix for the old "-100% halted" bug: we only ever look at months that
    actually have activity (any of recaps / engagements / samples > 0), so the
    empty current/future month at the tail of the trend can never be compared
    against a real prior month and dramatized as a collapse.

    * ``>= 2`` active months — compare the latest active month's engagements
      against the previous active month's under the shared change rule
      (:mod:`recaps.period_change`). Sentiment is ``positive`` when up,
      ``attention`` on a meaningful drop (<= -25%), else ``neutral``.
    * ``== 1`` active month — no comparison to make; report it as the peak so
      far. Sentiment ``neutral``.
    * ``0`` active months — return None so no (misleading) card is emitted.
    """
    active = [m for m in trend if m.recaps or m.engagements or m.samples]
    if not active:
        return None

    latest = active[-1]
    latest_short = _short_month(latest.month)

    if len(active) == 1:
        return {
            "key": "momentum",
            "title": "Momentum",
            "metric": f"Peak: {latest_short}",
            "detail": (
                f"Strongest month so far: {latest.month} with "
                f"{latest.engagements:,} engagements."
            ),
            "sentiment": "neutral",
        }

    prior = active[-2]
    prior_short = _short_month(prior.month)
    latest_eng = latest.engagements
    prior_eng = prior.engagements

    change = percent_change(
        latest_eng,
        prior_eng,
        current_count=latest.recaps,
        previous_count=prior.recaps,
        prior_label=prior_short,
    )
    return _momentum_card(
        change,
        prior_short,
        f"{latest_eng:,} engagements in {latest.month} vs {prior_eng:,} in {prior.month}",
    )


def _momentum_card(change: Change, prior_label: str, lead: str) -> dict:
    """The Momentum card for one :mod:`recaps.period_change` result. ``lead``
    names both raw numbers; the note says why when no change may be shown."""
    sentiment = "neutral"
    if change.kind == "large":
        metric = change.label
        sentiment = "positive"
    elif change.kind == "flat":
        metric = f"No change vs {prior_label}"
    elif change.kind == "change":
        up = change.direction == "up"
        metric = f"{'▲' if up else '▼'} {change.label.lstrip('+-')} vs {prior_label}"
        if up:
            sentiment = "positive"
        elif (change.value or 0) <= _MOMENTUM_ATTENTION_PCT:
            sentiment = "attention"
    else:
        metric = f"n/a vs {prior_label}"
    return {
        "key": "momentum",
        "title": "Momentum",
        "metric": metric,
        "detail": f"{lead}. {change.note}".strip(),
        "sentiment": sentiment,
    }


def _day_span(start: date, end: date) -> str:
    """``"Oct 1–3"`` for a same-month inclusive span."""
    mon = _MONTH_ABBR[start.month]
    if start == end:
        return f"{mon} {start.day}"
    return f"{mon} {start.day}–{end.day}"


def _sales_momentum_bucket(
    tenant_id: int,
    today: date | None = None,
    *,
    distributor_ids: list[int] | None = None,
) -> dict | None:
    """Units sold month-to-date vs the same days of the prior month.

    Like-for-like on purpose: comparing a 3-day-old month with a whole prior
    month is what printed "▼ 74% vs Sep" on Oct 3.
    """
    today = today or timezone.localdate()
    cur_start = today.replace(day=1)
    prev_month_end = cur_start - timedelta(days=1)
    prev_start = prev_month_end.replace(day=1)
    prev_end = min(prev_start + timedelta(days=today.day - 1), prev_month_end)
    cur = sales_program_metrics(
        tenant_id, cur_start, today, distributor_ids=distributor_ids
    )
    prev = sales_program_metrics(
        tenant_id, prev_start, prev_end, distributor_ids=distributor_ids
    )
    if cur["recaps"] == 0 and prev["recaps"] == 0:
        return None

    cur_label = _day_span(cur_start, today)
    prev_label = _day_span(prev_start, prev_end)
    cur_units, prev_units = cur["units_sold"], prev["units_sold"]
    lead = (
        f"{cur_units:,} units sold {cur_label} (month to date) vs "
        f"{prev_units:,} {prev_label}"
    )

    # The rate is per person, so its base is people ("consumers_sampled" is
    # the whole conversion base, dry demos included).
    points = point_change(
        cur["conversion_pct"],
        prev["conversion_pct"],
        current_count=cur["recaps"],
        previous_count=prev["recaps"],
        current_base=cur["consumers_sampled"],
        previous_base=prev["consumers_sampled"],
    )
    if cur["conversion_pct"] is not None and prev["conversion_pct"] is not None:
        lead += f" · conversion {cur['conversion_pct']}% vs {prev['conversion_pct']}%"
        if points.kind == "change":
            lead += f" ({points.label})"
    change = percent_change(
        cur_units,
        prev_units,
        current_count=cur["recaps"],
        previous_count=prev["recaps"],
        prior_label=prev_label,
    )
    return _momentum_card(change, prev_label, lead)


def _sales_buckets(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    distributor_ids: list[int] | None = None,
) -> list[dict]:
    """Cards for ``sales`` trend-series tenants (Torch).

    Everything but Momentum comes from
    :func:`recaps.tenant_overview.sales_program_metrics` for the window, so
    the cards match Conversion, Program KPIs and the Monthly trend. No
    engagements: Torch tracks consumers sampled and units sold.
    """
    m = sales_program_metrics(tenant_id, start, end, distributor_ids=distributor_ids)
    momentum = _sales_momentum_bucket(tenant_id, distributor_ids=distributor_ids)
    emails = _emails_bucket(tenant_id, start, end, distributor_ids=distributor_ids)
    if m["recaps"] == 0 and momentum is None and emails is None:
        return []

    sampled = m["consumers_sampled"]
    # Distinct events behind the conversion rate, so it can be fewer than the
    # brand's Events total.
    events = m["demos"]
    reach_detail = (
        f"{sampled:,} consumers sampled across {events:,} "
        f"event{'' if events == 1 else 's'} counted for conversion"
    )
    if m["dry_demos"]:
        reach_detail += (
            f" · includes {m['dry_demos']:,} dry demo"
            f"{'' if m['dry_demos'] == 1 else 's'} counted by people engaged "
            f"({m['dry_people_engaged']:,})"
        )
    reach_detail += "."

    units = m["units_sold"]
    sales_detail = (
        f"{units:,} units sold ({m['cans_sold']:,} single cans · "
        f"{m['packs_sold']:,} packs"
    )
    other = units - m["cans_sold"] - m["packs_sold"]
    if other > 0:
        sales_detail += f" · {other:,} other"
    sales_detail += ")"
    if m["conversion_pct"] is not None:
        sales_detail += f" · {m['conversion_pct']}% conversion"
    sales_detail += "."

    buckets = [
        {
            "key": "reach",
            "title": "Consumers sampled",
            "metric": f"{sampled:,}",
            "detail": reach_detail,
            "sentiment": "positive" if sampled > 0 else "neutral",
        },
        {
            "key": "sales",
            "title": "Units sold",
            "metric": f"{units:,}",
            "detail": sales_detail,
            "sentiment": "positive" if units > 0 else "neutral",
        },
        {
            "key": "new_audience",
            "title": "New audience",
            "metric": f"{m['first_time_consumers']:,}",
            "detail": (
                f"{m['first_time_consumers']:,} first-time consumers · "
                f"{m['brand_aware_consumers']:,} brand-aware · "
                f"{m['willing_to_purchase']:,} willing to purchase."
            ),
            "sentiment": "positive" if m["first_time_consumers"] > 0 else "neutral",
        },
    ]
    if emails is not None:
        buckets.append(emails)
    if momentum is not None:
        buckets.append(momentum)
    return buckets


def _emails_bucket(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    distributor_ids: list[int] | None = None,
) -> dict | None:
    """"Emails collected" — only when at least one recap in the window answered.

    Every program counts (sign-ups aren't a conversion metric), and the
    figure is never merged into consumers sampled.
    """
    e = emails_collected_metrics(
        tenant_id, start, end, distributor_ids=distributor_ids
    )
    if e["recaps"] == 0:
        return None
    n = e["recaps"]
    detail = (
        f"{e['emails']:,} email addresses collected on {n:,} "
        f"recap{'' if n == 1 else 's'} that recorded it"
    )
    if e["methods"]:
        detail += " (method: " + " · ".join(f"{m} on {c:,}" for m, c in e["methods"]) + ")"
    detail += ". Not counted in consumers sampled."
    return {
        "key": "emails",
        "title": "Emails collected",
        "metric": f"{e['emails']:,}",
        "detail": detail,
        "sentiment": "positive" if e["emails"] > 0 else "neutral",
    }


def build_insight_buckets_scoped(
    tenant_id: int,
    start: date | None = None,
    end: date | None = None,
    *,
    distributor_ids: list[int] | None = None,
) -> tuple[list[dict], str | None]:
    """Buckets plus a scope label for the panel header.

    ``sales`` tenants are scoped to the inclusive ``start``..``end`` page
    range (``None`` = all time); other tenants keep whole-program buckets
    and no label. ``distributor_ids`` keeps every card to those distributors'
    own events.
    """
    from tenants.models import Tenant

    if tenant_trend_program(tenant_id) != Tenant.TREND_SERIES_SALES:
        return build_insight_buckets(tenant_id, distributor_ids=distributor_ids), None
    if start is None and end is None:
        label = "All time"
    else:
        label = f"{start or 'start'} → {end or 'today'}"
    return (
        _sales_buckets(tenant_id, start, end, distributor_ids=distributor_ids),
        label,
    )


def _activity_cards(event_count: int, recap_count: int, k, trend: list) -> list[dict]:
    """Activity-program cards. ``trend=[]`` omits momentum (not a week figure)."""
    if (
        event_count == 0
        and recap_count == 0
        and not any(
            (
                k.consumers_reached,
                k.samples_distributed,
                k.products_sold,
                k.cans_sold,
                k.packs_sold,
                k.total_engagements,
                k.first_time_consumers,
                k.brand_aware_consumers,
                k.willing_to_purchase,
            )
        )
    ):
        return []

    buckets: list[dict] = []

    # Consumers sampled (people). The API often mirrors this into
    # samples_distributed when no separate sample-unit count exists ("kyle's
    # rule"). Showing the same number twice as "reach" AND "samples handed
    # out" is a lie — collapse to one consumers-sampled card unless the
    # sample-unit total is actually distinct.
    consumers = k.consumers_reached or k.samples_distributed
    samples = k.samples_distributed
    samples_distinct = samples > 0 and samples != consumers

    reach_detail = (
        f"{consumers:,} consumers sampled across "
        f"{event_count:,} events"
    )
    if k.total_engagements > 0 and k.total_engagements != consumers:
        reach_detail += f" · {k.total_engagements:,} engagements"
    reach_detail += "."
    buckets.append(
        {
            "key": "reach",
            "title": "Consumers sampled",
            "metric": f"{consumers:,}",
            "detail": reach_detail,
            "sentiment": "positive" if consumers > 0 else "neutral",
        }
    )

    # Samples handed out (units) — only when distinct from consumers sampled.
    if samples_distinct:
        sampling_detail = f"{samples:,} samples handed out"
        if event_count > 0:
            avg = round(samples / event_count)
            sampling_detail += f", ~{avg:,}/event"
        sampling_detail += "."
        buckets.append(
            {
                "key": "sampling",
                "title": "Samples handed out",
                "metric": f"{samples:,}",
                "detail": sampling_detail,
                "sentiment": "positive",
            }
        )

    sales_detail = f"{k.products_sold:,} products sold"
    if k.cans_sold > 0 or k.packs_sold > 0:
        sales_detail += f" ({k.cans_sold:,} cans · {k.packs_sold:,} packs)"
    sales_detail += "."
    buckets.append(
        {
            "key": "sales",
            "title": "Sales",
            "metric": f"{k.products_sold:,}",
            "detail": sales_detail,
            "sentiment": "positive" if k.products_sold > 0 else "neutral",
        }
    )

    buckets.append(
        {
            "key": "new_audience",
            "title": "New audience",
            "metric": f"{k.first_time_consumers:,}",
            "detail": (
                f"{k.first_time_consumers:,} first-time consumers · "
                f"{k.brand_aware_consumers:,} brand-aware · "
                f"{k.willing_to_purchase:,} willing to purchase."
            ),
            "sentiment": "positive" if k.first_time_consumers > 0 else "neutral",
        }
    )

    momentum = _momentum_bucket(trend)
    if momentum is not None:
        buckets.append(momentum)

    return buckets


def build_insight_buckets_for_week(
    tenant_id: int, start: date, end: date
) -> list[dict]:
    """The same cards as the dashboard, limited to one inclusive week.

    Sales tenants use :func:`_sales_buckets` so conversion stays Retail +
    On-Premise. Momentum compares calendar months, so it is dropped — a
    week narration must not quote a month-over-month figure as the week.
    """
    from tenants.models import Tenant

    if tenant_trend_program(tenant_id) == Tenant.TREND_SERIES_SALES:
        return [
            bucket
            for bucket in _sales_buckets(tenant_id, start, end)
            if bucket.get("key") != "momentum"
        ]

    window = _inclusive_dates_to_window(start, end)
    event_count, recap_count = _tenant_event_recap_counts_window(tenant_id, window)
    totals = _tenant_kpi_totals_window(tenant_id, window)
    return _activity_cards(event_count, recap_count, totals, [])


def build_insight_buckets(
    tenant_id: int, *, distributor_ids: list[int] | None = None
) -> list[dict]:
    """Deterministic proactive-insight buckets for one tenant (or ``[]``).

    Pulls the headline counts, the nine summable KPIs, and the monthly trend
    from the shared :mod:`recaps.tenant_overview` helpers (so every figure
    matches the ``tenantKpis`` chart) and assembles the fixed buckets.

    Returns ``[]`` when the tenant has NO activity at all (no events, no
    recaps, and every KPI total zero). Otherwise returns the buckets in this
    order — ``reach`` (consumers sampled), optional ``sampling`` only when
    samples handed out is a DISTINCT count, ``sales``, ``new_audience``,
    ``momentum`` — each a dict ``{key, title, detail, sentiment, metric}`` with
    every number formatted with thousands separators. ``momentum`` is omitted
    when the tenant has fewer than one active month (see
    :func:`_momentum_bucket`), so the card count is three to five.

    Synchronous Django ORM; callers wrap it as needed. Numbers are only ever
    read from the aggregates — never fabricated.
    """
    from tenants.models import Tenant

    if tenant_trend_program(tenant_id) == Tenant.TREND_SERIES_SALES:
        return _sales_buckets(
            tenant_id, None, None, distributor_ids=distributor_ids
        )

    event_count, recap_count = tenant_event_recap_counts(
        tenant_id, distributor_ids=distributor_ids
    )
    totals = tenant_kpi_totals(tenant_id, distributor_ids=distributor_ids)
    trend = tenant_monthly_trend(tenant_id, distributor_ids=distributor_ids)
    return _activity_cards(event_count, recap_count, totals, trend)


def build_tenant_insights(tenant_id: int) -> list[dict]:
    """Back-compat entry point — now the deterministic buckets, never AI.

    Kept so the snapshot/cron path keeps a stable name. Delegates to
    :func:`build_insight_buckets` and returns ``[]`` on ANY error (matching
    the original never-raise contract) so a single tenant's data hiccup can't
    abort a batch refresh.
    """
    try:
        return build_insight_buckets(tenant_id)
    except Exception:
        return []


def get_or_refresh_tenant_insights(
    tenant_id: int, max_age_hours: int = 24
) -> tuple[list[dict], datetime | None]:
    """Compute (and snapshot) the deterministic insight buckets for a tenant.

    Retained as the snapshot front door so the daily cron command keeps the
    same call. Now that the buckets are deterministic and cheap there is no AI
    call to amortise, so this simply:

    * computes the buckets live via :func:`build_tenant_insights`;
    * persists a fresh :class:`tenants.models.TenantInsightSnapshot` when there
      is something to show (so the cron keeps producing the historical record
      / cache rows other code may read), and returns those items + timestamp;
    * when there are no buckets, returns ``([], now)`` and writes nothing.

    ``max_age_hours`` is accepted for signature compatibility but no longer
    gates a network call (deterministic compute is always fresh). NEVER raises:
    any DB/compute error degrades to ``([], None)``.
    """
    # Imported lazily so this module stays importable without Django apps
    # loaded (e.g. for unit-testing the pure bucket/helper functions).
    from tenants.models import TenantInsightSnapshot

    try:
        items = build_tenant_insights(tenant_id)
        if items:
            snapshot = TenantInsightSnapshot.objects.create(
                tenant_id=tenant_id, items=items
            )
            return snapshot.items, snapshot.generated_at
        return [], timezone.now()
    except Exception:
        return [], None
