"""Per-BA performance leaderboard for ONE tenant (pure aggregation, no AI).

The Brand-Ambassador sibling of :mod:`recaps.tenant_overview`: instead of
rolling a tenant's whole program into KPI totals, this ranks the *people*
who worked for that tenant. For every BA with any activity FOR THIS TENANT
— a recap filed for the tenant's events, a roster row
(:class:`ambassadors.models.AmbassadorEvent`) on the tenant's events, or a
rating (:class:`ambassadors.models.AmbassadorRating`) on the tenant's gigs
— we compute a compact per-BA dict and sort it into a leaderboard.

Design rules (mirroring :mod:`recaps.tenant_overview`):

* **Every metric is SCOPED TO THIS TENANT.** A BA who also works for other
  brands must not have that activity counted here. Each source is filtered
  to the tenant before it is grouped:

  - recaps — legacy :class:`recaps.models.Recap` through the event
    (``event__tenant_id`` — Recap has no direct tenant FK, the same join
    :mod:`recaps.tenant_overview` uses) + custom
    :class:`recaps.models.CustomRecap` via its direct ``tenant_id``;
  - shifts — :class:`ambassadors.models.AmbassadorEvent` via its own
    ``tenant_id`` (the roster row's tenant, equal to the event's tenant);
  - ratings — :class:`ambassadors.models.AmbassadorRating` via its own
    ``tenant_id`` (set from the gig's tenant at create time).

* **Efficient ORM aggregation, never load every row into Python.** Each
  metric is a single ``.values("ambassador_id").annotate(Count/Avg)``
  GROUP BY evaluated in the database; we only ever materialise the small
  per-BA result maps and the bounded BA-name lookup, never the full recap /
  roster / rating tables.

* **Bounded output.** Only real Spark BAs (an ``Ambassador`` FK) are ranked
  — free-text ``external_ba_name`` credits have no stable id to rank or
  de-duplicate across sources, so they're intentionally excluded (they
  still show on the per-campaign report roster). The result is hard-capped
  at :data:`MAX_LEADERBOARD_ROWS`.

* **Defensive: never raise out of the builder.** Each sub-query is wrapped
  so a single failing metric degrades to "no contribution" (an empty map)
  rather than blowing up the whole leaderboard, matching the never-raise
  posture of the report surface.

``year`` windows each source over calendar year ``Y`` (``None`` = all-time,
no extra ``WHERE``). Work metrics — shifts worked + recaps filed — window on
the EVENT date (:func:`recaps.tenant_overview._filter_event_year`, the same
basis as the KPI roll-up / monthly trend / market heatmap / hero), so a BA is
credited in the period the work happened, not when the row was imported.
Ratings alone stay on ``created_at`` (their event FK is nullable — see
:func:`_ratings`).

On the deliberately-omitted reliability / on-time metric, see
:data:`RELIABILITY_SUPPORTED`.

Everything here is synchronous Django ORM — the GraphQL resolver in
:mod:`recaps.report_types` wraps the single entry point
:func:`tenant_ba_leaderboard` in ``sync_to_async``.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
import logging

from django.db.models import Avg, Count, Exists, OuterRef, Q, Sum
from django.utils import timezone

from ambassadors.models import Ambassador, AmbassadorEvent, AmbassadorRating, Attendance
from recaps.models import (
    ConsumerEngagements,
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
)
from recaps.tenant_overview import (
    _coerce_event_window,
    _filter_event_window,
    _filter_window,
    kpi_field_map_for_templates,
)
from recaps.types import (
    _consumers_sampled_from_fields,
    _samples_given_from_fields,
    _sold_units_from_fields,
)
from staffing.late_shifts import late_people

log = logging.getLogger(__name__)

# Hard cap on the number of BAs returned. A tenant with thousands of BAs
# still returns a bounded, sortable list; we log when the tail is dropped.
MAX_LEADERBOARD_ROWS = 100

RELIABILITY_SUPPORTED = True

_CANCELLED_STATUS_SLUGS = frozenset({"cancelled", "canceled", "rejected", "declined"})


def _ba_display_name(ambassador, *, mask_email: bool = False) -> str:
    """Human-readable BA name from the linked user, with stable fallbacks.

    Copies :func:`recaps.report_service._ba_display_name`: "First Last" when
    present, else the user's email, else a generic placeholder.

    ``mask_email=True`` is every caller who is not staff: "First L." and no
    email.
    """
    user = getattr(ambassador, "user", None)
    if mask_email:
        from utils.graphql.ba_privacy import short_ba_user_name

        return short_ba_user_name(user) or "(ambassador)"
    if user is not None:
        full = " ".join(
            part
            for part in (
                (getattr(user, "first_name", "") or "").strip(),
                (getattr(user, "last_name", "") or "").strip(),
            )
            if part
        ).strip()
        if full:
            return full
        email = getattr(user, "email", None)
        if email:
            return email
    return "(ambassador)"


def _scope_event_qs(
    qs,
    *,
    prefix: str = "event__",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
):
    if not states and not chains and not distributor_ids:
        return qs
    from events.distributor_scope import recap_distributor_q
    from utils.graphql.territory import event_chains_q, event_states_q

    st_q = event_states_q(states, prefix=prefix)
    if st_q is not None:
        qs = qs.filter(st_q)
    ch_q = event_chains_q(chains, prefix=prefix)
    if ch_q is not None:
        qs = qs.filter(ch_q)
    if distributor_ids:
        qs = qs.filter(recap_distributor_q(distributor_ids, event_prefix=prefix))
    return qs


def _scope_recap_qs(
    qs,
    *,
    is_custom: bool,
    recap_prefix: str = "",
    event_prefix: str = "event__",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
):
    if approved_only:
        qs = qs.filter(**{f"{recap_prefix}approved": True})
    if not states and not chains and not distributor_ids:
        return qs
    from events.distributor_scope import recap_distributor_q
    from utils.graphql.territory import recap_chains_q, recap_states_q

    st_q = recap_states_q(
        states, recap_prefix=recap_prefix, event_prefix=event_prefix
    )
    if st_q is not None:
        qs = qs.filter(st_q)
    ch_q = recap_chains_q(
        chains,
        is_custom=is_custom,
        recap_prefix=recap_prefix,
        event_prefix=event_prefix,
    )
    if ch_q is not None:
        qs = qs.filter(ch_q)
    if distributor_ids:
        qs = qs.filter(recap_distributor_q(distributor_ids, event_prefix=event_prefix))
    return qs


def _count_by_ambassador(queryset) -> dict[int, int]:
    """``{ambassador_id: COUNT(*)}`` grouping ``queryset`` by ``ambassador_id``.

    A single database ``GROUP BY`` + ``COUNT`` over the (already
    tenant-scoped) queryset; only the per-BA buckets come back, never the
    rows. Rows with a null ``ambassador_id`` are skipped — they can't be
    attributed to a rankable BA (e.g. an external typed-name recap). Returns
    an empty map on any failure so a single broken metric never raises.
    """
    out: dict[int, int] = {}
    try:
        rows = (
            queryset.values("ambassador_id")
            .annotate(_n=Count("id"))
            .values_list("ambassador_id", "_n")
        )
        for ambassador_id, n in rows:
            if ambassador_id is None:
                continue
            out[int(ambassador_id)] = out.get(int(ambassador_id), 0) + int(n or 0)
    except Exception:  # noqa: BLE001 — degrade this metric, never raise.
        log.exception("tenant_ba_leaderboard: count aggregation failed")
        return {}
    return out


def _ratings_by_ambassador(queryset) -> dict[int, tuple[float, int]]:
    """``{ambassador_id: (avg_score, count)}`` over a rating queryset.

    A single ``GROUP BY`` + ``Avg``/``Count`` on ``score`` in the database
    (the rating rows never enter Python). ``avg_score`` is a float; ``count``
    is the number of ratings. Null ``ambassador_id`` rows are skipped.
    Returns an empty map on any failure so a rating-query problem degrades
    the rating columns to "unrated" rather than raising.
    """
    out: dict[int, tuple[float, int]] = {}
    try:
        rows = (
            queryset.values("ambassador_id")
            .annotate(_avg=Avg("score"), _n=Count("id"))
            .values_list("ambassador_id", "_avg", "_n")
        )
        for ambassador_id, avg_score, n in rows:
            if ambassador_id is None or avg_score is None:
                continue
            out[int(ambassador_id)] = (float(avg_score), int(n or 0))
    except Exception:  # noqa: BLE001 — degrade ratings, never raise.
        log.exception("tenant_ba_leaderboard: rating aggregation failed")
        return {}
    return out


def _shifts_worked(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
) -> dict[int, int]:
    """Per-BA shift count: tenant-scoped :class:`AmbassadorEvent` roster rows."""
    qs = _filter_event_window(
        AmbassadorEvent.objects.filter(tenant_id=tenant_id),
        "event__",
        window,
    )
    if approved_only:
        # Approving a recap has not always approved its booking, so an
        # approved recap counts as a worked shift too.
        done = {
            "event_id": OuterRef("event_id"),
            "ambassador_id": OuterRef("ambassador_id"),
            "approved": True,
            "archived_at__isnull": True,
        }
        qs = qs.filter(
            Q(is_approved=True)
            | Exists(Recap.objects.filter(**done))
            | Exists(CustomRecap.objects.filter(**done))
        )
    qs = _scope_event_qs(
        qs,
        prefix="event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
    )
    return _count_by_ambassador(qs)


def _recaps_filed(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
) -> dict[int, int]:
    """Per-BA recap count across BOTH recap shapes, tenant-scoped."""
    legacy_qs = _scope_recap_qs(
        _filter_event_window(
            Recap.objects.filter(
                event__tenant_id=tenant_id,
                ambassador__isnull=False,
                archived_at__isnull=True,
            ),
            "event__",
            window,
        ),
        is_custom=False,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        approved_only=approved_only,
    )
    custom_qs = _scope_recap_qs(
        _filter_event_window(
            CustomRecap.objects.filter(
                tenant_id=tenant_id,
                ambassador__isnull=False,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            ),
            "event__",
            window,
        ),
        is_custom=True,
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        approved_only=approved_only,
    )
    legacy = _count_by_ambassador(legacy_qs)
    custom = _count_by_ambassador(custom_qs)
    merged: dict[int, int] = dict(legacy)
    for ambassador_id, n in custom.items():
        merged[ambassador_id] = merged.get(ambassador_id, 0) + n
    return merged


def _ratings(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[int, tuple[float, int]]:
    """Per-BA ``(avg_score, count)`` over the tenant's gig ratings."""
    qs = _filter_window(
        AmbassadorRating.objects.filter(tenant_id=tenant_id),
        "created_at",
        window,
    )
    if states or chains or distributor_ids:
        qs = _scope_event_qs(
            qs,
            prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
    return _ratings_by_ambassador(qs)


def _shown_ambassadors(
    tenant_id: int, ba_ids: set[int], distributor_ids: list[int] | None
) -> set[int]:
    """The ones of ``ba_ids`` a brand's own people are shown, at any date."""
    from events.distributor_scope import recap_distributor_q
    from utils.graphql.ba_privacy import shown_brand_work

    own = recap_distributor_q(distributor_ids) if distributor_ids else None
    return {
        ba_id
        for rows in shown_brand_work([tenant_id], lambda _: own)
        for ba_id in rows.filter(ambassador_id__in=ba_ids).values_list(
            "ambassador_id", flat=True
        )
    }


def _names_for(
    ambassador_ids: set[int], *, mask_email: bool = False
) -> dict[int, str]:
    """``{ambassador_id: display_name}`` for a set of BA ids, one query."""
    if not ambassador_ids:
        return {}
    try:
        rows = Ambassador.objects.filter(id__in=ambassador_ids).select_related(
            "user"
        )
        return {ba.id: _ba_display_name(ba, mask_email=mask_email) for ba in rows}
    except Exception:  # noqa: BLE001 — name lookup must never sink the list.
        log.exception("tenant_ba_leaderboard: name lookup failed")
        return {}


def _sort_key(entry: dict) -> tuple:
    """Leaderboard ordering key: avg_rating desc (unrated last), then
    consumers_reached / recaps_filed / shifts_worked desc.

    Python sorts ascending, so we negate the "desc" metrics. ``avg_rating``
    is ``None`` for unrated BAs; we map that to a sentinel that sorts AFTER
    every real average (rated BAs first, best first) while keeping rated BAs
    ordered by their score. The final ``ba_id`` tiebreak makes the order
    fully deterministic.
    """
    avg = entry["avg_rating"]
    # rated -> (0, -avg) sorts before unrated (1, 0); higher avg sorts first.
    rating_rank = (0, -avg) if avg is not None else (1, 0.0)
    return (
        rating_rank,
        -entry.get("consumers_reached", 0),
        -entry["recaps_filed"],
        -entry["shifts_worked"],
        entry["ba_id"],
    )



def _sum_by_ambassador(queryset, sum_field: str, ambassador_path: str = "ambassador_id") -> dict[int, int]:
    """``{ambassador_id: SUM(sum_field)}`` for a tenant-scoped queryset.

    Database GROUP BY; null ambassador ids skipped. Degrades to {} on error.
    """
    out: dict[int, int] = {}
    try:
        rows = (
            queryset.values(ambassador_path)
            .annotate(_v=Sum(sum_field))
            .values_list(ambassador_path, "_v")
        )
        for ambassador_id, n in rows:
            if ambassador_id is None:
                continue
            out[int(ambassador_id)] = out.get(int(ambassador_id), 0) + int(n or 0)
    except Exception:  # noqa: BLE001
        log.exception("tenant_ba_leaderboard: sum aggregation failed")
        return {}
    return out


def _resolve_banner(aliases: dict[str, str], *candidates: str | None) -> str:
    """Resolve a normalized retailer banner key (lowercased, store number stripped)."""
    from recaps.catalog_hygiene import clean_store_display_name

    for raw in candidates:
        if not raw:
            continue
        cleaned = clean_store_display_name(raw, aliases, strip_store_number=True)
        if cleaned:
            return cleaned.casefold()
    return ""


def _recap_metrics_and_banners(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
) -> dict:
    """Single-pass per-recap rollup for consumers, units sold, banner-normalized
    conversion bases, and per-BA recapped event ids."""
    from events.retailer_aliases import accepted_alias_map

    recaps_filed: dict[int, int] = {}
    consumers_reached: dict[int, int] = {}
    units_sold: dict[int, int] = {}
    ba_conv: dict[int, list[int]] = {}
    banner_totals: dict[str, list[int]] = {}
    ba_banner_totals: dict[int, dict[str, list[int]]] = defaultdict(dict)
    recap_events_by_ba: dict[int, set[int]] = defaultdict(set)

    try:
        aliases = accepted_alias_map(tenant_id)
    except Exception:  # noqa: BLE001
        aliases = {}

    def _record_conv(ba_id: int | None, banner: str, sampled: int, sold: int) -> None:
        if sampled <= 0 or sold > sampled:
            return
        if banner:
            bt = banner_totals.setdefault(banner, [0, 0])
            bt[0] += sold
            bt[1] += sampled
        if ba_id is not None:
            bc = ba_conv.setdefault(ba_id, [0, 0])
            bc[0] += sold
            bc[1] += sampled
            if banner:
                bb = ba_banner_totals[ba_id].setdefault(banner, [0, 0])
                bb[0] += sold
                bb[1] += sampled

    # 1. Legacy Recaps (include ambassador_id=None rows for brand banner avg!)
    try:
        legacy_qs = _scope_recap_qs(
            _filter_event_window(
                Recap.objects.filter(
                    event__tenant_id=tenant_id,
                    archived_at__isnull=True,
                ),
                "event__",
                window,
            ),
            is_custom=False,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
            approved_only=approved_only,
        )
        legacy_rows = list(
            legacy_qs.values_list(
                "id",
                "ambassador_id",
                "event_id",
                "total_engagements",
                "products_sold",
                "retailer__name",
                "event__retailer__name",
                "event__request__retailer__name",
                "event__request__retailer_name",
            )
        )
        ce_by_recap: dict[int, int] = {}
        if legacy_rows:
            for rid, tot in (
                ConsumerEngagements.objects.filter(
                    recap_id__in=[r[0] for r in legacy_rows]
                )
                .values("recap_id")
                .annotate(_v=Sum("total_consumer"))
                .values_list("recap_id", "_v")
            ):
                ce_by_recap[int(rid)] = max(0, int(tot or 0))
        for (
            rid,
            ba_id,
            ev_id,
            tot_eng,
            prod_sold,
            r_ret,
            ev_ret,
            req_ret,
            req_name,
        ) in legacy_rows:
            ce_val = ce_by_recap.get(int(rid), 0)
            sampled = ce_val or max(0, int(tot_eng or 0))
            sold = max(0, int(prod_sold or 0))
            banner = _resolve_banner(aliases, r_ret, ev_ret, req_ret, req_name)
            ba_int = int(ba_id) if ba_id is not None else None
            if ba_int is not None:
                recaps_filed[ba_int] = recaps_filed.get(ba_int, 0) + 1
                if ce_val > 0:
                    consumers_reached[ba_int] = (
                        consumers_reached.get(ba_int, 0) + ce_val
                    )
                elif sampled > 0:
                    consumers_reached[ba_int] = (
                        consumers_reached.get(ba_int, 0) + sampled
                    )
                if sold > 0:
                    units_sold[ba_int] = units_sold.get(ba_int, 0) + sold
                if ev_id is not None:
                    recap_events_by_ba[ba_int].add(int(ev_id))
            _record_conv(ba_int, banner, sampled, sold)
    except Exception:  # noqa: BLE001
        log.exception("tenant_ba_leaderboard: legacy recap metrics failed")

    # 2. Custom Recaps
    try:
        custom_qs = _scope_recap_qs(
            _filter_event_window(
                CustomRecap.objects.filter(
                    tenant_id=tenant_id,
                    archived_at__isnull=True,
                    exclude_from_aggregates=False,
                ),
                "event__",
                window,
            ),
            is_custom=True,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
            approved_only=approved_only,
        )
        custom_rows = list(
            custom_qs.values_list(
                "id",
                "ambassador_id",
                "event_id",
                "custom_recap_template_id",
                "total_engagements",
                "retailer__name",
                "typed_store_name",
                "event__retailer__name",
                "event__request__retailer__name",
                "event__request__retailer_name",
            )
        )
        per_recap_fields: dict[int, list[tuple[str | None, str | None]]] = {}
        if custom_rows:
            tpl_ids = {int(r[3]) for r in custom_rows if r[3] is not None}
            tagged_by_fid = kpi_field_map_for_templates(tenant_id, tpl_ids)
            if tagged_by_fid:
                for rid, fid, val in (
                    CustomFieldValue.objects.filter(
                        custom_recap_id__in=[r[0] for r in custom_rows],
                        custom_field_id__in=list(tagged_by_fid),
                    )
                    .values_list("custom_recap_id", "custom_field_id", "value")
                    .order_by("custom_recap_id", "id")
                    .iterator(chunk_size=5000)
                ):
                    per_recap_fields.setdefault(int(rid), []).append(
                        (tagged_by_fid.get(int(fid)), val)
                    )

        for (
            rid,
            ba_id,
            ev_id,
            _tpl_id,
            tot_eng,
            r_ret,
            typed_store,
            ev_ret,
            req_ret,
            req_name,
        ) in custom_rows:
            fields = per_recap_fields.get(int(rid), [])
            eng_val = max(0, int(tot_eng or 0))
            sampled_fields = (
                _consumers_sampled_from_fields(fields)
                or _samples_given_from_fields(fields)
                or 0
            )
            sampled = eng_val if eng_val > 0 else max(0, int(sampled_fields))
            sold = max(0, int(_sold_units_from_fields(fields) or 0))
            banner = _resolve_banner(
                aliases, r_ret, typed_store, ev_ret, req_ret, req_name
            )
            ba_int = int(ba_id) if ba_id is not None else None
            if ba_int is not None:
                recaps_filed[ba_int] = recaps_filed.get(ba_int, 0) + 1
                if sampled > 0:
                    consumers_reached[ba_int] = (
                        consumers_reached.get(ba_int, 0) + sampled
                    )
                if sold > 0:
                    units_sold[ba_int] = units_sold.get(ba_int, 0) + sold
                if ev_id is not None:
                    recap_events_by_ba[ba_int].add(int(ev_id))
            _record_conv(ba_int, banner, sampled, sold)
    except Exception:  # noqa: BLE001
        log.exception("tenant_ba_leaderboard: custom recap metrics failed")

    return {
        "recaps_filed": recaps_filed,
        "consumers_reached": consumers_reached,
        "units_sold": units_sold,
        "ba_conv": ba_conv,
        "banner_totals": banner_totals,
        "ba_banner_totals": ba_banner_totals,
        "recap_events_by_ba": recap_events_by_ba,
    }


def _samples_distributed(
    tenant_id: int,
    window: tuple | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
) -> dict[int, int]:
    """Per-BA samples from legacy ProductSamples + custom structured samples."""
    legacy_qs = _scope_recap_qs(
        _filter_event_window(
            ProductSamples.objects.filter(
                recap__event__tenant_id=tenant_id,
                recap__ambassador__isnull=False,
                recap__archived_at__isnull=True,
            ),
            "recap__event__",
            window,
        ),
        is_custom=False,
        recap_prefix="recap__",
        event_prefix="recap__event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        approved_only=approved_only,
    )
    custom_qs = _scope_recap_qs(
        _filter_event_window(
            CustomRecapProductSample.objects.filter(
                custom_recap__tenant_id=tenant_id,
                custom_recap__ambassador__isnull=False,
                custom_recap__archived_at__isnull=True,
                custom_recap__exclude_from_aggregates=False,
            ),
            "custom_recap__event__",
            window,
        ),
        is_custom=True,
        recap_prefix="custom_recap__",
        event_prefix="custom_recap__event__",
        states=states,
        chains=chains,
        distributor_ids=distributor_ids,
        approved_only=approved_only,
    )
    legacy = _sum_by_ambassador(
        legacy_qs, "quantity", ambassador_path="recap__ambassador_id"
    )
    custom = _sum_by_ambassador(
        custom_qs, "quantity", ambassador_path="custom_recap__ambassador_id"
    )
    merged = dict(legacy)
    for ba_id, n in custom.items():
        merged[ba_id] = merged.get(ba_id, 0) + n
    return merged


def _hours_and_reliability(
    tenant_id: int,
    window: tuple | None,
    *,
    recap_events_by_ba: dict[int, set[int]],
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[dict[int, float], dict[int, float]]:
    """Compute per-BA ``(hours_worked, reliability_pct)`` from approved
    ``AmbassadorEvent`` assignments + ``Attendance`` clock punches.

    * ``hours_worked``: sum of actual ``(last clock_out - first clock_in)``
      durations per ``(event, ambassador)``, falling back to the event's
      scheduled ``(end_time - start_time)`` for completed/past approved shifts,
      unless the late-ambassador check found that the person did not come.
    * ``reliability_pct``: ``completed / assigned * 100`` (1 dp) across past
      or no-show-alerted approved shifts (``AmbassadorEvent.is_approved=True``),
      where a shift counts as completed when the BA clocked in or filed a
      non-archived recap for that event. Unapproved applications
      (``is_approved=False``) are excluded from the denominator.
    """
    hours_by_ba: dict[int, float] = {}
    reliability_by_ba: dict[int, float] = {}
    try:
        now = timezone.now()
        ae_qs = (
            _filter_event_window(
                AmbassadorEvent.objects.filter(
                    tenant_id=tenant_id,
                    is_approved=True,
                ),
                "event__",
                window,
            )
            .filter(
                Q(event__request__isnull=True)
                | Q(event__request__deleted_at__isnull=True)
            )
            .exclude(event__status__slug__in=_CANCELLED_STATUS_SLUGS)
            .exclude(event__request__status__slug__in=_CANCELLED_STATUS_SLUGS)
        )
        ae_qs = _scope_event_qs(
            ae_qs,
            prefix="event__",
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
        approved_rows = list(
            ae_qs.values_list(
                "ambassador_id",
                "event_id",
                "event__date",
                "event__start_time",
                "event__end_time",
                "no_show_alerted_at",
            )
        )

        event_ids: set[int] = {int(r[1]) for r in approved_rows if r[1] is not None}
        for ev_set in recap_events_by_ba.values():
            event_ids.update(ev_set)
        if not event_ids:
            return hours_by_ba, reliability_by_ba

        any_attendance: set[tuple[int, int]] = set()
        ins: dict[tuple[int, int], object] = {}
        outs: dict[tuple[int, int], object] = {}
        for ev_id, amb_id, src, when in Attendance.objects.filter(
            event_id__in=list(event_ids),
            ambassador_id__isnull=False,
        ).values_list("event_id", "ambassador_id", "source__name", "clock_time"):
            if ev_id is None or amb_id is None:
                continue
            key = (int(ev_id), int(amb_id))
            any_attendance.add(key)
            if when is None:
                continue
            if src == "clock_in":
                if key not in ins or when < ins[key]:
                    ins[key] = when
            elif src == "clock_out":
                if key not in outs or when > outs[key]:
                    outs[key] = when

        starts = [r[3] for r in approved_rows if r[3] is not None]
        # The emails about a shift go out from a few hours before its start.
        late = late_people(min(starts) - timedelta(days=1)) if starts else set()

        # Track unique (ba_id, event_id) pairs so duplicate roster rows don't double-count.
        seen_pairs: set[tuple[int, int]] = set()
        assigned_past: dict[int, set[int]] = defaultdict(set)
        completed_past: dict[int, set[int]] = defaultdict(set)

        for ba_id, ev_id, ev_date, st, en, no_show_at in approved_rows:
            if ba_id is None or ev_id is None:
                continue
            ba_i, ev_i = int(ba_id), int(ev_id)
            if (ba_i, ev_i) in seen_pairs:
                continue
            seen_pairs.add((ba_i, ev_i))

            key = (ev_i, ba_i)
            has_recap = ev_i in recap_events_by_ba.get(ba_i, set())
            has_att = key in any_attendance
            eff_dt = st or ev_date
            is_past = eff_dt is not None and eff_dt <= now
            no_show = no_show_at is not None or (
                (ba_i, ev_i) in late and not has_att and not has_recap
            )

            if is_past or no_show_at is not None or has_att or has_recap:
                assigned_past[ba_i].add(ev_i)
                if has_att or has_recap:
                    completed_past[ba_i].add(ev_i)

            t_in, t_out = ins.get(key), outs.get(key)
            if t_in is not None and t_out is not None and t_out > t_in:
                hours_by_ba[ba_i] = (
                    hours_by_ba.get(ba_i, 0.0)
                    + (t_out - t_in).total_seconds() / 3600.0
                )
            elif (
                st is not None
                and en is not None
                and en > st
                and not no_show
                and (is_past or has_recap)
            ):
                hours_by_ba[ba_i] = (
                    hours_by_ba.get(ba_i, 0.0)
                    + (en - st).total_seconds() / 3600.0
                )

        # Include real clock pairs on recapped events where no approved AmbassadorEvent existed.
        for (ev_i, ba_i), t_in in ins.items():
            if (ba_i, ev_i) in seen_pairs:
                continue
            t_out = outs.get((ev_i, ba_i))
            if t_out is not None and t_out > t_in:
                hours_by_ba[ba_i] = (
                    hours_by_ba.get(ba_i, 0.0)
                    + (t_out - t_in).total_seconds() / 3600.0
                )

        for ba_i, assigned_events in assigned_past.items():
            if assigned_events:
                comp = len(completed_past.get(ba_i, set()))
                reliability_by_ba[ba_i] = round(
                    (comp / len(assigned_events)) * 100.0, 1
                )
    except Exception:  # noqa: BLE001
        log.exception("tenant_ba_leaderboard: hours/reliability aggregation failed")

    return hours_by_ba, reliability_by_ba


def tenant_ba_leaderboard(
    tenant_id: int,
    year: int | None = None,
    *,
    start=None,
    end=None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    approved_only: bool = False,
    mask_email: bool = False,
) -> list[dict]:
    """Rank the BAs who worked for ONE tenant by performance.

    Returns a list of per-BA dicts, best first, including zero-migration
    efficiency, reliability, and banner-normalized conversion metrics.
    ``approved_only`` counts approved bookings and approved recaps, and ranks
    only the BAs who have one.
    """
    window = _coerce_event_window(year=year, start=start, end=end)
    scope_kw = {
        "states": states,
        "chains": chains,
        "distributor_ids": distributor_ids,
    }
    try:
        shifts = _shifts_worked(
            tenant_id, window, approved_only=approved_only, **scope_kw
        )
        recap_data = _recap_metrics_and_banners(
            tenant_id, window, approved_only=approved_only, **scope_kw
        )
        recaps = recap_data["recaps_filed"]
        consumers = recap_data["consumers_reached"]
        units_sold_map = recap_data["units_sold"]
        ba_conv = recap_data["ba_conv"]
        banner_totals = recap_data["banner_totals"]
        ba_banner_totals = recap_data["ba_banner_totals"]
        recap_events_by_ba = recap_data["recap_events_by_ba"]

        ratings = _ratings(tenant_id, window, **scope_kw)
        samples = _samples_distributed(
            tenant_id, window, approved_only=approved_only, **scope_kw
        )
        hours_by_ba, reliability_by_ba = _hours_and_reliability(
            tenant_id,
            window,
            recap_events_by_ba=recap_events_by_ba,
            **scope_kw,
        )
    except Exception:  # noqa: BLE001 — belt-and-suspenders; helpers already guard.
        log.exception(
            "tenant_ba_leaderboard: aggregation failed for tenant %s", tenant_id
        )
        return []

    # The BA universe is every id that showed up in ANY tenant-scoped source.
    ba_ids: set[int] = (
        set(shifts)
        | set(recaps)
        | set(ratings)
        | set(consumers)
        | set(samples)
        | set(units_sold_map)
    )
    if approved_only and ba_ids:
        ba_ids = _shown_ambassadors(tenant_id, ba_ids, distributor_ids)
    if not ba_ids:
        return []

    names = _names_for(ba_ids, mask_email=mask_email)

    entries: list[dict] = []
    for ba_id in ba_ids:
        avg_count = ratings.get(ba_id)
        if avg_count is not None:
            avg_rating: float | None = round(avg_count[0], 2)
            ratings_count = avg_count[1]
        else:
            avg_rating = None
            ratings_count = 0

        ba_consumers = consumers.get(ba_id, 0)
        ba_samples = samples.get(ba_id, 0)
        ba_units = units_sold_map.get(ba_id, 0)

        conv_pair = ba_conv.get(ba_id)
        if conv_pair and conv_pair[1] > 0:
            conversion_pct: float | None = round(
                (conv_pair[0] / conv_pair[1]) * 100.0, 1
            )
        else:
            conversion_pct = None

        raw_hours = hours_by_ba.get(ba_id, 0.0)
        hours_worked = round(raw_hours, 1)
        samples_base = ba_samples if ba_samples > 0 else ba_consumers
        samples_per_hour = (
            round(samples_base / raw_hours, 1) if raw_hours > 0 else None
        )
        units_per_hour = (
            round(ba_units / raw_hours, 1) if raw_hours > 0 else None
        )

        # Banner-normalized conversion delta (percentage points vs brand average
        # at the exact same retailer banners this BA worked).
        conv_vs_banner: float | None = None
        ba_banners = ba_banner_totals.get(ba_id)
        if ba_banners:
            tot_ba_sampled = 0
            tot_ba_sold = 0
            expected_sold = 0.0
            for bkey, (b_sold, b_sampled) in ba_banners.items():
                brand_bt = banner_totals.get(bkey)
                if not brand_bt or brand_bt[1] <= 0 or b_sampled <= 0:
                    continue
                tot_ba_sampled += b_sampled
                tot_ba_sold += b_sold
                expected_sold += b_sampled * (brand_bt[0] / brand_bt[1])
            if tot_ba_sampled > 0:
                actual_b_pct = (tot_ba_sold / tot_ba_sampled) * 100.0
                expected_b_pct = (expected_sold / tot_ba_sampled) * 100.0
                conv_vs_banner = round(actual_b_pct - expected_b_pct, 1)

        entries.append(
            {
                "ba_id": ba_id,
                "name": names.get(ba_id) or "(ambassador)",
                "shifts_worked": shifts.get(ba_id, 0),
                "recaps_filed": recaps.get(ba_id, 0),
                "consumers_reached": ba_consumers,
                "samples_distributed": ba_samples,
                "units_sold": ba_units,
                "conversion_pct": conversion_pct,
                "hours_worked": hours_worked,
                "samples_per_hour": samples_per_hour,
                "units_per_hour": units_per_hour,
                "avg_rating": avg_rating,
                "ratings_count": ratings_count,
                "reliability_pct": reliability_by_ba.get(ba_id),
                "conversion_vs_banner_avg_pts": conv_vs_banner,
            }
        )

    entries.sort(key=_sort_key)

    if len(entries) > MAX_LEADERBOARD_ROWS:
        log.info(
            "tenant_ba_leaderboard: tenant %s has %d BAs; truncating to %d",
            tenant_id,
            len(entries),
            MAX_LEADERBOARD_ROWS,
        )
        entries = entries[:MAX_LEADERBOARD_ROWS]

    return entries
