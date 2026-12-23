"""Buyer-safe QBR / Line-Review dataset builders for BuyerPitchDeck snapshots.

Computes four strictly tenant-scoped, buyer-safe sections stored inside
``BuyerPitchDeck.snapshot_payload`` (no DB migrations required):

1. ``footprint`` — US state and market activation totals for the choropleth map.
2. ``posHalo`` — 2–4 week post-demo POS velocity trajectory vs pre-demo baseline.
3. ``shelfCompliance`` — On-shelf availability (OSA), price-tag compliance,
   average facings, and median retail shelf price from stored ``ShelfReading`` /
   ``ShelfReadingCorrection`` rows (staff notes never leave this module).
4. ``shopperVoice`` — AI-distilled themes and PII-scrubbed verbatim shopper
   quotes from approved recaps (no ambassador names, emails, or phone numbers).
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from typing import Any

from django.db.models import Q

from brand_insights.facts import SavedKeys
from events.distributor_scope import recap_distributor_q
from events.retailer_aliases import accepted_alias_map, chain_key
from pilot.imports import brand_included_visits_queryset
from pilot.models import CanonicalVisit, RetailerSalesImport, RetailerSalesRow
from pilot.pos import monday_of_week
from pilot.recap_outcomes import count_open_recaps
from recaps.chain_names import in_chains

logger = logging.getLogger(__name__)

_US_STATE_CODES = frozenset(
    {
        "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
        "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
        "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
        "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
        "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    }
)
_STATE_SUFFIX_RE = re.compile(r"(?:,\s*|\b)([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?\s*$")

MAX_FOOTPRINT_MARKETS = 12
MAX_VOICE_THEMES = 6
MAX_VOICE_QUOTES = 6
MAX_WINNING_SKUS = 8


def _recap_in_chain(recap, chain: str, aliases: dict[str, str]) -> bool:
    """Is this recap's store in ``chain``? A buyer only sees their own chain, so
    this is the exact rule the chain rows use: "Target" is not "Target Liquor"."""
    from recaps.field_efficiency import _resolve_efficiency_store

    return in_chains(
        _resolve_efficiency_store(recap, aliases),
        [chain],
        aliases,
        getattr(recap.event, "address", None),
    )


def matches_market_scope(
    *,
    market_filter: str | None,
    state_code: str | None = None,
    city: str | None = None,
    address: str | None = None,
    market: str | None = None,
) -> bool:
    mf = (market_filter or "").strip()
    if not mf:
        return True
    mf_low = mf.casefold()
    resolved_st = extract_state_code(state_code, market, address)
    if len(mf) == 2 and mf.upper() in _US_STATE_CODES:
        return resolved_st == mf.upper()
    haystack = " ".join(
        part for part in (market, city, state_code, resolved_st, address) if part
    ).casefold()
    return mf_low in haystack


def extract_state_code(*candidates: str | None) -> str:
    """Resolve a 2-letter US postal state code from explicit or address/market text."""
    for raw in candidates:
        text = (raw or "").strip()
        if not text:
            continue
        upper = text.upper()
        if len(upper) == 2 and upper in _US_STATE_CODES:
            return upper
        match = _STATE_SUFFIX_RE.search(upper)
        if match and match.group(1) in _US_STATE_CODES:
            return match.group(1)
    return ""


def _round1(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _round2_str(value: Decimal | float) -> str:
    return str(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def scoped_canonical_visits(
    tenant,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
    provider_uuid: str | None = None,
    distributor_ids: list[int] | None = None,
    every_recap: bool = False,
) -> list[CanonicalVisit]:
    """Return included CanonicalVisits matching the exact buyer-report scope.

    The visits carry today's store keys, as the buyer report's rows do. They
    are for reading only: never save them.
    """
    qs = brand_included_visits_queryset(tenant, every_recap=every_recap).filter(
        visit_date__gte=period_start,
        visit_date__lte=period_end,
    )
    if provider_uuid:
        qs = qs.filter(primary_provider__uuid=provider_uuid)
    if distributor_ids:
        qs = qs.filter(
            recap_distributor_q(distributor_ids)
            | Q(request__distributor_id__in=distributor_ids)
        )
    visits = list(qs)
    count_open_recaps(visits, tenant.id)
    SavedKeys(accepted_alias_map(tenant.id, spellings=False)).restate(visits)
    if market_filter:
        mf = market_filter.strip().lower()
        visits = [
            v
            for v in visits
            if mf in (v.market or "").lower()
            or mf in (v.city or "").lower()
            or mf in (v.state_code or "").lower()
        ]
    if retailer_filter:
        aliases = accepted_alias_map(tenant.id)
        visits = [
            v
            for v in visits
            if in_chains(
                v.chain_label or v.store_label, [retailer_filter], aliases, v.address
            )
        ]
    return visits


def build_pitch_footprint(
    visits: list[CanonicalVisit],
    *,
    adj_units_by_store: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Aggregate activation footprint by US state and top market."""
    adj_map = adj_units_by_store or {}
    state_buckets: dict[str, dict[str, Any]] = {}
    market_buckets: dict[tuple[str, str], dict[str, Any]] = {}

    for v in visits:
        st = extract_state_code(v.state_code, v.market, v.address)
        market_label = (v.market or v.city or st or "").strip()
        sk = v.store_key or f"visit:{v.id}"
        samples = int(v.samples_distributed or 0)
        rep_u = int(v.rep_observed_units or 0)

        if st:
            sb = state_buckets.setdefault(
                st,
                {
                    "state": st,
                    "storeKeys": set(),
                    "visits": 0,
                    "samples": 0,
                    "repUnits": 0,
                },
            )
            sb["storeKeys"].add(sk)
            sb["visits"] += 1
            sb["samples"] += samples
            sb["repUnits"] += rep_u

        if market_label:
            mkey = (market_label.lower(), st)
            mb = market_buckets.setdefault(
                mkey,
                {
                    "market": market_label,
                    "state": st,
                    "storeKeys": set(),
                    "visits": 0,
                    "samples": 0,
                    "repUnits": 0,
                },
            )
            mb["storeKeys"].add(sk)
            mb["visits"] += 1
            mb["samples"] += samples
            mb["repUnits"] += rep_u

    states_out: list[dict[str, Any]] = []
    for sb in state_buckets.values():
        reg_vals = [adj_map[sk] for sk in sb["storeKeys"] if sk in adj_map]
        states_out.append(
            {
                "state": sb["state"],
                "stores": len(sb["storeKeys"]),
                "visits": sb["visits"],
                "samples": sb["samples"],
                "repUnits": sb["repUnits"],
                "registerUnits": sum(reg_vals) if reg_vals else None,
            }
        )
    states_out.sort(key=lambda r: (-r["visits"], -r["samples"], r["state"]))

    markets_out: list[dict[str, Any]] = []
    for mb in market_buckets.values():
        markets_out.append(
            {
                "market": mb["market"],
                "state": mb["state"],
                "stores": len(mb["storeKeys"]),
                "visits": mb["visits"],
                "samples": mb["samples"],
                "repUnits": mb["repUnits"],
            }
        )
    markets_out.sort(key=lambda r: (-r["visits"], -r["samples"], r["market"].lower()))

    return {
        "statesCount": len(states_out),
        "marketsCount": len(markets_out),
        "states": states_out,
        "topMarkets": markets_out[:MAX_FOOTPRINT_MARKETS],
    }


def synthesize_fallback_footprint(
    top_store_wins: list[dict[str, Any]],
) -> dict[str, Any]:
    """Derive a lightweight footprint for legacy decks minted before QBR enrichment."""
    state_buckets: dict[str, dict[str, Any]] = {}
    market_buckets: dict[str, dict[str, Any]] = {}
    for row in top_store_wins:
        market = str(row.get("market") or "").strip()
        st = extract_state_code(market, str(row.get("storeLabel") or ""))
        visits = int(row.get("visits") or 0)
        samples = int(row.get("samplesDistributed") or 0)
        rep_u = int(row.get("repObservedUnits") or 0)
        if st:
            sb = state_buckets.setdefault(
                st,
                {
                    "state": st,
                    "stores": 0,
                    "visits": 0,
                    "samples": 0,
                    "repUnits": 0,
                    "registerUnits": None,
                },
            )
            sb["stores"] += 1
            sb["visits"] += visits
            sb["samples"] += samples
            sb["repUnits"] += rep_u
        if market:
            mb = market_buckets.setdefault(
                market.lower(),
                {
                    "market": market,
                    "state": st,
                    "stores": 0,
                    "visits": 0,
                    "samples": 0,
                    "repUnits": 0,
                },
            )
            mb["stores"] += 1
            mb["visits"] += visits
            mb["samples"] += samples
            mb["repUnits"] += rep_u

    states = sorted(
        state_buckets.values(), key=lambda r: (-r["visits"], -r["samples"], r["state"])
    )
    markets = sorted(
        market_buckets.values(),
        key=lambda r: (-r["visits"], -r["samples"], r["market"].lower()),
    )[:MAX_FOOTPRINT_MARKETS]
    return {
        "statesCount": len(states),
        "marketsCount": len(markets),
        "states": states,
        "topMarkets": markets,
    }


def compute_pos_halo_from_rows(
    demo_weeks_by_store: dict[str, list[date]],
    sales_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure computation of Pre-demo baseline -> Demo Week -> Weeks +1..+4 POS halo.

    Each ``sales_rows`` entry has:
      ``store_key``, ``product_id``, ``week_start``, ``register_units``,
      ``baseline_units`` (optional Decimal/float/None).
    """
    if not demo_weeks_by_store or not sales_rows:
        return {
            "available": False,
            "note": "Connect retailer POS feeds spanning demo and post-demo weeks to measure 2–4 week velocity halo.",
            "baselineAvgUnits": None,
            "demoWeekLiftPct": None,
            "postDemoHaloPct": None,
            "matchedStores": 0,
            "weeks": [],
        }

    # Deduplicate rows by (store_key, product_id, week_start)
    dedup: dict[tuple[str, int, date], dict[str, Any]] = {}
    for row in sales_rows:
        sk = row.get("store_key")
        pid = row.get("product_id")
        wk = row.get("week_start")
        units = row.get("register_units")
        if not sk or pid is None or wk is None or units is None:
            continue
        dedup[(str(sk), int(pid), wk)] = row

    bucket_units: dict[int, list[float]] = {k: [] for k in (-1, 0, 1, 2, 3, 4)}
    inline_baselines: list[float] = []
    matched_stores: set[str] = set()

    for (sk, _pid, wk), row in dedup.items():
        demo_weeks = demo_weeks_by_store.get(sk)
        if not demo_weeks:
            continue
        units_val = float(row["register_units"])
        base_raw = row.get("baseline_units")

        # Find nearest demo week on or before wk within 0..4 weeks
        best_post: int | None = None
        for dw in demo_weeks:
            diff_days = (wk - dw).days
            if 0 <= diff_days <= 28 and diff_days % 7 == 0:
                offset = diff_days // 7
                if best_post is None or offset < best_post:
                    best_post = offset
        if best_post is not None:
            bucket_units[best_post].append(units_val)
            matched_stores.add(sk)
            if best_post == 0 and base_raw is not None:
                inline_baselines.append(float(base_raw))
            continue

        # Otherwise check pre-demo baseline window (-4..-1 weeks before earliest/any demo)
        for dw in demo_weeks:
            diff_days = (wk - dw).days
            if -28 <= diff_days <= -7 and diff_days % 7 == 0:
                bucket_units[-1].append(units_val)
                matched_stores.add(sk)
                break

    has_demo_or_post = any(bucket_units[k] for k in (0, 1, 2, 3, 4))
    if not has_demo_or_post:
        return {
            "available": False,
            "note": "No matched retailer POS store-weeks found in this deck's store and date scope yet.",
            "baselineAvgUnits": None,
            "demoWeekLiftPct": None,
            "postDemoHaloPct": None,
            "matchedStores": 0,
            "weeks": [],
        }

    baseline_samples = bucket_units[-1] or inline_baselines
    baseline_avg: float | None = (
        _round1(sum(baseline_samples) / len(baseline_samples))
        if baseline_samples
        else None
    )

    labels = {
        -1: "Pre-demo baseline",
        0: "Demo week",
        1: "Week +1",
        2: "Week +2",
        3: "Week +3",
        4: "Week +4",
    }

    weeks_out: list[dict[str, Any]] = []
    if baseline_avg is not None:
        weeks_out.append(
            {
                "offset": -1,
                "label": labels[-1],
                "avgUnits": baseline_avg,
                "totalUnits": int(round(sum(baseline_samples))),
                "storeWeeks": len(baseline_samples),
                "liftPct": 0.0,
            }
        )

    for offset in (0, 1, 2, 3, 4):
        vals = bucket_units[offset]
        if not vals:
            continue
        avg_u = _round1(sum(vals) / len(vals))
        lift_pct: float | None = None
        if baseline_avg is not None and baseline_avg > 0:
            lift_pct = _round1(((avg_u - baseline_avg) / baseline_avg) * 100.0)
        weeks_out.append(
            {
                "offset": offset,
                "label": labels[offset],
                "avgUnits": avg_u,
                "totalUnits": int(round(sum(vals))),
                "storeWeeks": len(vals),
                "liftPct": lift_pct,
            }
        )

    demo_week_lift: float | None = None
    if bucket_units[0] and baseline_avg is not None and baseline_avg > 0:
        demo_avg = sum(bucket_units[0]) / len(bucket_units[0])
        demo_week_lift = _round1(((demo_avg - baseline_avg) / baseline_avg) * 100.0)

    post_vals = [v for k in (1, 2, 3, 4) for v in bucket_units[k]]
    post_halo_pct: float | None = None
    if post_vals and baseline_avg is not None and baseline_avg > 0:
        post_avg = sum(post_vals) / len(post_vals)
        post_halo_pct = _round1(((post_avg - baseline_avg) / baseline_avg) * 100.0)

    return {
        "available": True,
        "note": (
            "Average matched register units per store-SKU-week before, during, "
            "and 1–4 weeks after in-store demos."
        ),
        "baselineAvgUnits": baseline_avg,
        "demoWeekLiftPct": demo_week_lift,
        "postDemoHaloPct": post_halo_pct,
        "matchedStores": len(matched_stores),
        "weeks": weeks_out,
    }


def build_pitch_pos_halo(
    tenant,
    *,
    visits: list[CanonicalVisit],
    period_start: date,
    period_end: date,
    scoped: bool,
) -> dict[str, Any]:
    """Load active POS rows spanning 4 weeks pre-demo to 4 weeks post-demo and compute halo."""
    if not RetailerSalesImport.objects.filter(
        tenant=tenant, is_active_version=True
    ).exists():
        return compute_pos_halo_from_rows({}, [])

    # Visits and sales may be saved under two spellings of one store's name.
    keys = SavedKeys(accepted_alias_map(tenant.id, spellings=False))
    demo_weeks_by_store: dict[str, list[date]] = {}
    for v in visits:
        if not v.store_key:
            continue
        wk = monday_of_week(v.visit_date)
        wks = demo_weeks_by_store.setdefault(
            keys.store(v.store_key, v.chain_label or v.store_label), []
        )
        if wk not in wks:
            wks.append(wk)
    if not demo_weeks_by_store:
        return compute_pos_halo_from_rows({}, [])

    window_start = monday_of_week(period_start) - timedelta(days=28)
    window_end = monday_of_week(period_end) + timedelta(days=28)

    matched = RetailerSalesRow.objects.filter(
        tenant=tenant,
        sales_import__is_active_version=True,
        match_status=RetailerSalesRow.MATCH_MATCHED,
        week_start__gte=window_start,
        week_start__lte=window_end,
    )
    saved_keys = {
        saved
        for saved, label in matched.order_by()
        .values_list("store_key", "store_label")
        .distinct()
        if keys.store(saved, label) in demo_weeks_by_store
    }
    rows_qs = (
        matched.filter(store_key__in=saved_keys)
        .exclude(product_id__isnull=True)
        .exclude(register_units__isnull=True)
    )

    sales_rows = [
        {
            "store_key": keys.store(r.store_key, r.store_label),
            "product_id": r.product_id,
            "week_start": r.week_start,
            "register_units": r.register_units,
            "baseline_units": r.baseline_units,
        }
        for r in rows_qs.only(
            "store_key",
            "store_label",
            "product_id",
            "week_start",
            "register_units",
            "baseline_units",
        )
    ]
    return compute_pos_halo_from_rows(demo_weeks_by_store, sales_rows)


def build_pitch_shelf_compliance(
    tenant_id: int,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
) -> dict[str, Any]:
    """Buyer-safe OSA, price-tag compliance, facings, and shelf price snapshot."""
    from recaps.models import CustomRecap, CustomRecapFile
    from recaps.shelf_check import (
        NO,
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        effective_answers,
        retail_recap_q,
        visit_answer,
    )
    from recaps.tenant_overview import (
        _approved_only,
        _filter_event_window,
        _inclusive_dates_to_window,
    )

    window = _inclusive_dates_to_window(period_start, period_end)
    recaps_qs = (
        _approved_only(
            _filter_event_window(
                CustomRecap.objects.filter(tenant_id=tenant_id).filter(retail_recap_q()),
                "event__",
                window,
            ),
            "",
        )
        .filter(archived_at__isnull=True)
        .select_related(
            "retailer",
            "event",
            "event__retailer",
            "event__request__retailer",
            "event__event_type",
            "event__location",
            "event__location__state",
        )
    )

    rf = (retailer_filter or "").strip()
    mf = (market_filter or "").strip().lower()
    scoped = bool(rf or mf)
    aliases = accepted_alias_map(tenant_id) if rf else {}

    recap_ids: list[int] = []
    for rec in recaps_qs:
        ev = getattr(rec, "event", None)
        if rf and not _recap_in_chain(rec, rf, aliases):
            continue
        if mf:
            if ev is not None:
                loc = getattr(ev, "location", None)
                loc_text = " ".join(
                    filter(
                        None,
                        [
                            getattr(ev, "address", None),
                            getattr(loc, "name", None) if loc else None,
                            getattr(getattr(loc, "state", None), "code", None)
                            if loc
                            else None,
                        ],
                    )
                ).lower()
            else:
                loc_text = ""
            if mf not in loc_text:
                continue
        recap_ids.append(rec.id)

    if not recap_ids:
        return {
            "available": False,
            "auditedVisits": 0,
            "unreadVisits": 0,
            "onShelfCount": 0,
            "notFoundCount": 0,
            "unclearCount": 0,
            "osaRatePct": None,
            "priceTagVisibleCount": 0,
            "priceTagRatePct": None,
            "avgFacings": None,
            "medianPrice": None,
            "oosGapsFlagged": 0,
            "scopedToFilter": scoped,
        }

    files = (
        CustomRecapFile.objects.filter(
            custom_recap_id__in=recap_ids,
            file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
        )
        .filter(_image_q())
        .select_related("shelf_reading", "shelf_correction")
    )

    by_recap: dict[int, list[dict[str, Any] | None]] = {}
    facings_vals: list[int] = []
    price_vals: list[float] = []
    oos_gaps = 0

    for rf_obj in files:
        ans = effective_answers(
            getattr(rf_obj, "shelf_reading", None),
            getattr(rf_obj, "shelf_correction", None),
        )
        by_recap.setdefault(rf_obj.custom_recap_id, []).append(ans)
        if ans is not None:
            if ans.get("facings") is not None:
                try:
                    facings_vals.append(int(ans["facings"]))
                except (TypeError, ValueError):
                    pass
            if ans.get("price") is not None:
                try:
                    price_vals.append(float(ans["price"]))
                except (TypeError, ValueError):
                    pass
            if ans.get("out_of_stock_gap") == YES:
                oos_gaps += 1

    audited = 0
    on_shelf = 0
    not_found = 0
    unclear = 0
    price_tag = 0
    unread = 0

    for answers in by_recap.values():
        known = [a for a in answers if a is not None]
        if not known:
            unread += 1
            continue
        visit = visit_answer(known)
        audited += 1
        if visit["product_on_shelf"] == YES:
            on_shelf += 1
        elif visit["product_on_shelf"] == NO:
            not_found += 1
        else:
            unclear += 1
        if visit["price_tag_visible"] == YES:
            price_tag += 1

    if audited == 0:
        return {
            "available": False,
            "auditedVisits": 0,
            "unreadVisits": unread,
            "onShelfCount": 0,
            "notFoundCount": 0,
            "unclearCount": 0,
            "osaRatePct": None,
            "priceTagVisibleCount": 0,
            "priceTagRatePct": None,
            "avgFacings": None,
            "medianPrice": None,
            "oosGapsFlagged": 0,
            "scopedToFilter": scoped,
        }

    return {
        "available": True,
        "auditedVisits": audited,
        "unreadVisits": unread,
        "onShelfCount": on_shelf,
        "notFoundCount": not_found,
        "unclearCount": unclear,
        "osaRatePct": _round1((on_shelf / audited) * 100.0),
        "priceTagVisibleCount": price_tag,
        "priceTagRatePct": _round1((price_tag / audited) * 100.0),
        "avgFacings": (
            _round1(sum(facings_vals) / len(facings_vals)) if facings_vals else None
        ),
        "medianPrice": _round2_str(median(price_vals)) if price_vals else None,
        "oosGapsFlagged": oos_gaps,
        "scopedToFilter": scoped,
    }


def build_pitch_shopper_voice(
    tenant_id: int,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
) -> dict[str, Any]:
    """Assemble AI-distilled shopper themes + PII-scrubbed verbatim shopper quotes.

    Uses cached ``TenantFeedbackThemes`` when unscoped and present; when scoped
    by ``retailer_filter`` or ``market_filter``, restricts strictly to approved
    recaps matching that retailer/market so buyer readouts never leak quotes from
    another chain.
    """
    from recaps.feedback_themes import (
        STATUS_READY,
        _client_visible,
        _short_quote,
        gather_comments,
        source_hash,
    )
    from tenants.models import TenantFeedbackThemes

    rf_clean = (retailer_filter or "").strip()
    mf_clean = (market_filter or "").strip()
    scoped = bool(rf_clean or mf_clean)

    legacy_ids: list[int] | None = None
    custom_ids: list[int] | None = None
    if scoped:
        from recaps.models import CustomRecap, Recap
        from recaps.tenant_overview import _inclusive_dates_to_window

        aliases = accepted_alias_map(tenant_id)
        window = _inclusive_dates_to_window(period_start, period_end)
        custom_qs = _client_visible(
            CustomRecap.objects.filter(tenant_id=tenant_id),
            "event__",
            "",
            window,
        ).select_related(
            "retailer",
            "location",
            "location__state",
            "event",
            "event__retailer",
            "event__state",
            "event__location",
            "event__location__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        )
        legacy_qs = _client_visible(
            Recap.objects.filter(event__tenant_id=tenant_id),
            "event__",
            "",
            window,
        ).select_related(
            "event",
            "event__retailer",
            "event__state",
            "event__location",
            "event__location__state",
            "event__event_type",
            "event__request",
            "event__request__retailer",
        )
        custom_ids = []
        for cr in custom_qs:
            if rf_clean and not _recap_in_chain(cr, rf_clean, aliases):
                continue
            ev = cr.event
            loc = getattr(ev, "location", None) if ev else getattr(cr, "location", None)
            st_code = (
                getattr(getattr(ev, "state", None), "code", None)
                if ev and getattr(ev, "state", None)
                else getattr(getattr(loc, "state", None), "code", None)
                if loc and getattr(loc, "state", None)
                else None
            )
            if mf_clean and not matches_market_scope(
                market_filter=mf_clean,
                state_code=st_code,
                city=getattr(loc, "name", None) if loc else None,
                address=getattr(ev, "address", None) if ev else None,
            ):
                continue
            custom_ids.append(cr.id)

        legacy_ids = []
        for lr in legacy_qs:
            if rf_clean and not _recap_in_chain(lr, rf_clean, aliases):
                continue
            ev = lr.event
            loc = getattr(ev, "location", None) if ev else None
            st_code = (
                getattr(getattr(ev, "state", None), "code", None)
                if ev and getattr(ev, "state", None)
                else getattr(getattr(loc, "state", None), "code", None)
                if loc and getattr(loc, "state", None)
                else None
            )
            if mf_clean and not matches_market_scope(
                market_filter=mf_clean,
                state_code=st_code,
                city=getattr(loc, "name", None) if loc else None,
                address=getattr(ev, "address", None) if ev else None,
            ):
                continue
            legacy_ids.append(lr.id)

    try:
        comments, _truncated = gather_comments(
            tenant_id,
            period_start,
            period_end,
            legacy_ids=legacy_ids,
            custom_ids=custom_ids,
        )
    except Exception:  # noqa: BLE001
        logger.exception("pitch_qbr_data: gather_comments failed tenant=%s", tenant_id)
        return {
            "available": False,
            "source": "none",
            "commentCount": 0,
            "recapCount": 0,
            "highlights": [],
            "themes": [],
            "quotes": [],
        }

    recap_count = len({c.recap for c in comments})
    if not comments:
        return {
            "available": False,
            "source": "none",
            "commentCount": 0,
            "recapCount": 0,
            "highlights": [],
            "themes": [],
            "quotes": [],
        }

    # Fast path: reuse stored AI-distilled themes if present for this exact window
    # (or latest stored themes overlapping this tenant).
    digest = source_hash(comments)
    stored = (
        TenantFeedbackThemes.objects.filter(
            tenant_id=tenant_id, source_hash=digest
        ).first()
    )
    if stored is not None and isinstance(stored.payload, dict):
        raw_themes = list(stored.payload.get("themes") or [])
        raw_sentences = list(stored.payload.get("sentences") or [])
        themes_out: list[dict[str, Any]] = []
        quotes_out: list[dict[str, Any]] = []
        seen_quotes: set[str] = set()
        for t in raw_themes[:MAX_VOICE_THEMES]:
            if not isinstance(t, dict):
                continue
            label = str(t.get("label") or "").strip()
            quote = str(t.get("quote") or "").strip()
            section = str(t.get("section") or "liked").strip()
            rcount = int(t.get("recap_count") or 0)
            if not label:
                continue
            themes_out.append(
                {
                    "section": section,
                    "label": label,
                    "recapCount": rcount,
                    "quote": quote,
                }
            )
            if quote and quote.lower() not in seen_quotes and len(quotes_out) < MAX_VOICE_QUOTES:
                seen_quotes.add(quote.lower())
                quotes_out.append(
                    {"section": section, "label": label, "quote": quote}
                )
        highlights = [
            {
                "section": str(s.get("section") or "liked"),
                "text": str(s.get("text") or "").strip(),
            }
            for s in raw_sentences
            if isinstance(s, dict) and str(s.get("text") or "").strip()
        ]
        if themes_out or quotes_out:
            return {
                "available": True,
                "source": STATUS_READY,
                "commentCount": len(comments),
                "recapCount": recap_count,
                "highlights": highlights,
                "themes": themes_out,
                "quotes": quotes_out,
            }

    # Deterministic fallback: combine stored RecapMentionTag themes + clean verbatim quotes
    themes_counter: Counter[str] = Counter()
    try:
        from consumer_mentions.tagging import current_tags

        recap_keys = {c.recap for c in comments if c.recap}
        if recap_keys:
            for tag in current_tags(tenant_id, recap_keys):
                for item in tag.themes or []:
                    if not isinstance(item, dict):
                        continue
                    label = str(item.get("label") or item.get("theme") or "").strip()
                    if label and label.lower() != "other":
                        themes_counter[label] += 1
    except Exception:  # noqa: BLE001
        logger.debug("pitch_qbr_data: mention tags unavailable", exc_info=True)

    section_for_kind = {
        "general": "liked",
        "decline": "passed",
        "question": "asked",
    }
    quotes_out = []
    seen_q: set[str] = set()
    # Prefer rich general/positive comments first, then questions & objections
    ordered = sorted(
        comments,
        key=lambda c: (
            0 if c.kind == "general" else (1 if c.kind == "question" else 2),
            -len(c.text),
        ),
    )
    for c in ordered:
        q = _short_quote(c.text)
        if not q or len(q) < 16 or q.lower() in seen_q:
            continue
        seen_q.add(q.lower())
        quotes_out.append(
            {
                "section": section_for_kind.get(c.kind, "liked"),
                "label": (
                    "Shopper feedback"
                    if c.kind == "general"
                    else ("Shopper question" if c.kind == "question" else "Objection noted")
                ),
                "quote": q,
            }
        )
        if len(quotes_out) >= MAX_VOICE_QUOTES:
            break

    themes_out = [
        {
            "section": "liked",
            "label": label,
            "recapCount": count,
            "quote": quotes_out[idx]["quote"] if idx < len(quotes_out) else "",
        }
        for idx, (label, count) in enumerate(
            themes_counter.most_common(MAX_VOICE_THEMES)
        )
    ]

    return {
        "available": bool(quotes_out or themes_out),
        "source": "quotes",
        "commentCount": len(comments),
        "recapCount": recap_count,
        "highlights": [],
        "themes": themes_out,
        "quotes": quotes_out,
    }


def _quote_words(text: Any) -> str:
    """The words alone, so two ways of tidying one comment still match."""
    return " ".join(re.findall(r"\w+", str(text or "").casefold()))


def without_outdated_quotes(
    tenant_id: int,
    voice: dict[str, Any],
    skus: list[dict[str, Any]],
    period_start: date,
    period_end: date,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A saved deck's shopper voice and top products without the quotes that no
    recap of the deck's dates holds any more, because staff removed or
    corrected them. The summary sentences are left out: nothing says which
    comments they came from, and no page shows them."""
    from consumer_mentions.tagging import recap_comments
    from consumer_mentions.trends import visible_recaps
    from recaps.feedback_themes import _short_quote

    themes = [t for t in voice.get("themes") or [] if isinstance(t, dict)]
    quotes = [q for q in voice.get("quotes") or [] if isinstance(q, dict)]
    current: set[str] = set()
    said: list[str] = []
    if any(item.get("quote") for item in [*themes, *quotes]) or any(
        sku.get("topQuote") for sku in skus
    ):
        keys = list(visible_recaps(tenant_id, period_start, period_end))
        for rows in recap_comments(tenant_id, keys).values():
            current.update(_short_quote(comment.text) for comment in rows)
            said.extend(f" {_quote_words(comment.text)} " for comment in rows)

    def _still_said(quote: Any) -> bool:
        words = _quote_words(quote)
        return bool(words) and any(f" {words} " in comment for comment in said)

    return {
        **voice,
        "highlights": [],
        "themes": [t if t.get("quote") in current else {**t, "quote": ""} for t in themes],
        "quotes": [q for q in quotes if q.get("quote") in current],
    }, [
        sku if _still_said(sku.get("topQuote")) else {**sku, "topQuote": None}
        for sku in skus
    ]


def build_pitch_winning_skus(
    tenant_id: int,
    tenant_name: str,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
    limit: int = MAX_WINNING_SKUS,
) -> list[dict[str, Any]]:
    """Compute top-performing SKUs from SKU Scorecard scoped to retailer/market."""
    from recaps.sku_scorecard import _compute_scorecard_sync

    rf_clean = (retailer_filter or "").strip()
    mf_clean = (market_filter or "").strip()
    chains = [rf_clean] if rf_clean else None
    states: list[str] | None = None
    if mf_clean:
        st_code = extract_state_code(mf_clean)
        if st_code and (len(mf_clean) == 2 or mf_clean.upper().endswith(st_code)):
            states = [st_code]

    try:
        scorecard = _compute_scorecard_sync(
            tenant_id=tenant_id,
            tenant_name=tenant_name or "",
            start_d=period_start,
            end_d=period_end,
            states=states,
            chains=chains,
            product_ids=None,
            limit=limit,
            # A deck shows no comment themes, and it is made inside one
            # transaction: asking here would keep other pages waiting for it.
            skip_ai_themes=True,
        )
    except Exception:  # noqa: BLE001
        logger.exception("pitch_qbr_data: build_pitch_winning_skus failed tenant=%s", tenant_id)
        return []

    total_sold = int(scorecard.total_units_sold or 0)
    total_samples = int(scorecard.total_samples or 0)
    out: list[dict[str, Any]] = []
    for item in scorecard.items or []:
        sold = int(item.units_sold or 0)
        samples = int(item.samples_count or 0)
        demos = int(item.demos_count or 0)
        share_pct: float | None = None
        if total_sold > 0 and sold > 0:
            share_pct = _round1((sold / total_sold) * 100.0)
        elif total_sold == 0 and total_samples > 0 and samples > 0:
            share_pct = _round1((samples / total_samples) * 100.0)
        top_quote = (
            item.sample_quotes[0].text
            if getattr(item, "sample_quotes", None)
            else None
        )
        out.append(
            {
                "skuName": item.product_name,
                "category": item.category or "",
                "imageUrl": item.image_url,
                "demosCount": demos,
                "samplesCount": samples,
                "unitsSold": sold,
                "unitsPerDemo": item.units_per_demo,
                "conversionPct": item.conversion_pct,
                "conversionBase": item.conversion_sampled_base,
                "firstTimePct": item.first_time_pct,
                "sharePct": share_pct,
                "topQuote": top_quote,
            }
        )
    return out


def build_native_recap_buyer_rollup(
    tenant_id: int,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
    max_top_stores: int = 8,
) -> dict[str, Any]:
    """Synthesize buyer-safe KPIs, store wins, banner breakdown, and footprint
    directly from approved native CustomRecap + Recap rows when CanonicalVisit
    has no rows in scope."""
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.feedback_themes import _client_visible
    from recaps.field_efficiency import _resolve_efficiency_store
    from recaps.models import (
        ConsumerEngagements,
        CustomFieldValue,
        CustomRecap,
        CustomRecapProductSample,
        ProductSamples,
        Recap,
    )
    from recaps.recap_types import CONVERSION_RECAP_TYPES, recap_type_key
    from recaps.tenant_overview import (
        _conversion_pct,
        _conversion_sample_base_from_fields,
        _inclusive_dates_to_window,
        _sold_units_from_fields,
        form_conversion_base,
        kpi_field_map_for_templates,
    )
    from recaps.types import _consumers_sampled_from_fields

    aliases = accepted_alias_map(tenant_id)
    window = _inclusive_dates_to_window(period_start, period_end)
    rf_clean = (retailer_filter or "").strip()
    mf_clean = (market_filter or "").strip()

    custom_recaps = list(
        _client_visible(
            CustomRecap.objects.filter(tenant_id=tenant_id),
            "event__",
            "",
            window,
        ).select_related(
            "retailer",
            "state",
            "location",
            "location__state",
            "custom_recap_template",
            "custom_recap_template__event_type",
            "event",
            "event__retailer",
            "event__state",
            "event__location",
            "event__location__state",
            "event__event_type",
            "event__custom_recap_template",
            "event__request",
            "event__request__retailer",
            "event__request__request_type",
        )
    )
    legacy_recaps = list(
        _client_visible(
            Recap.objects.filter(event__tenant_id=tenant_id),
            "event__",
            "",
            window,
        ).select_related(
            "retailer",
            "state",
            "location",
            "location__state",
            "event",
            "event__retailer",
            "event__state",
            "event__location",
            "event__location__state",
            "event__event_type",
            "event__custom_recap_template",
            "event__request",
            "event__request__retailer",
            "event__request__request_type",
        )
    )
    # Scope retail Buyer Proof Packs strictly to In-Store & On-Premise doors
    # whenever store activations exist so one-off field events/festivals do
    # not skew per-door retail velocity benchmarks.
    store_custom = [r for r in custom_recaps if recap_type_key(r) in CONVERSION_RECAP_TYPES]
    store_legacy = [r for r in legacy_recaps if recap_type_key(r) in CONVERSION_RECAP_TYPES]
    if store_custom or store_legacy:
        custom_recaps = store_custom
        legacy_recaps = store_legacy

    pairs: dict[int, list[tuple[str | None, str | None]]] = {}
    custom_sample_sums: dict[int, int] = {}
    template_ids = {
        int(r.custom_recap_template_id)
        for r in custom_recaps
        if getattr(r, "custom_recap_template_id", None)
    }
    if custom_recaps:
        custom_recap_ids = [r.id for r in custom_recaps]
        for rid, qty in CustomRecapProductSample.objects.filter(
            custom_recap_id__in=custom_recap_ids, quantity__gt=0
        ).values_list("custom_recap_id", "quantity"):
            custom_sample_sums[int(rid)] = custom_sample_sums.get(int(rid), 0) + int(qty)
        if template_ids:
            kpi_by_fid = kpi_field_map_for_templates(tenant_id, template_ids)
            if kpi_by_fid:
                vals = (
                    CustomFieldValue.objects.filter(
                        custom_recap_id__in=custom_recap_ids,
                        custom_field_id__in=list(kpi_by_fid),
                    )
                    .values_list("custom_recap_id", "custom_field_id", "value")
                    .order_by("custom_recap_id", "id")
                )
                for rid, fid, val in vals.iterator(chunk_size=5000):
                    pairs.setdefault(rid, []).append((kpi_by_fid[int(fid)], val))

    legacy_eng_by_recap: dict[int, int] = {}
    legacy_sample_sums: dict[int, int] = {}
    if legacy_recaps:
        legacy_recap_ids = [r.id for r in legacy_recaps]
        for rid, total_c in ConsumerEngagements.objects.filter(
            recap_id__in=legacy_recap_ids
        ).values_list("recap_id", "total_consumer"):
            legacy_eng_by_recap[int(rid)] = legacy_eng_by_recap.get(int(rid), 0) + max(
                0, int(total_c or 0)
            )
        for rid, qty in ProductSamples.objects.filter(
            recap_id__in=legacy_recap_ids, quantity__gt=0
        ).values_list("recap_id", "quantity"):
            legacy_sample_sums[int(rid)] = legacy_sample_sums.get(int(rid), 0) + int(qty)

    visit_records: list[dict[str, Any]] = []

    def _collect(rec_obj, *, sampled: int, conv_base: int, sold: int, key_prefix: str) -> None:
        if getattr(rec_obj, "exclude_from_aggregates", False):
            return
        store_label = _resolve_efficiency_store(rec_obj, aliases)
        ev = getattr(rec_obj, "event", None)
        address = getattr(ev, "address", None) if ev else ""
        if rf_clean and not in_chains(store_label, [rf_clean], aliases, address):
            return
        loc = getattr(ev, "location", None) if ev else getattr(rec_obj, "location", None)
        city = getattr(loc, "name", None) if loc else ""
        st_raw = (
            getattr(getattr(ev, "state", None), "code", None)
            if ev and getattr(ev, "state", None)
            else getattr(getattr(loc, "state", None), "code", None)
            if loc and getattr(loc, "state", None)
            else ""
        )
        if mf_clean and not matches_market_scope(
            market_filter=mf_clean,
            state_code=st_raw,
            city=city,
            address=address,
        ):
            return

        banner = (
            clean_store_display_name(
                store_label, aliases, strip_store_number=True, address=address
            )
            or store_label
            or "Retail Store"
        )
        st_code = extract_state_code(st_raw, address)
        market_disp = ", ".join(p for p in (city, st_code) if p) or st_code or city or ""
        store_key = (
            f"{store_label.casefold()}|{st_code}"
            if store_label
            else f"{key_prefix}:{rec_obj.id}"
        )
        visit_records.append(
            {
                "event_key": f"ev:{ev.id}" if ev else f"{key_prefix}:{rec_obj.id}",
                "store_key": store_key,
                "store_label": store_label or banner,
                "banner": banner,
                "market": market_disp,
                "state": st_code,
                "sampled": max(0, int(sampled or 0)),
                "conv_base": max(0, int(conv_base or 0)),
                "sold": max(0, int(sold or 0)),
            }
        )

    for cr in custom_recaps:
        flds = pairs.get(cr.id, [])
        sampled_val = (
            _consumers_sampled_from_fields(flds)
            or int(getattr(cr, "total_engagements", 0) or 0)
            or custom_sample_sums.get(cr.id, 0)
        )
        form_base = form_conversion_base(flds)
        conv_base_val = (
            form_base
            if form_base is not None
            else _conversion_sample_base_from_fields(flds) or sampled_val
        )
        sold_val = _sold_units_from_fields(flds) or 0
        _collect(
            cr,
            sampled=sampled_val,
            conv_base=conv_base_val,
            sold=sold_val,
            key_prefix="cr",
        )

    for lr in legacy_recaps:
        s_val = (
            legacy_eng_by_recap.get(lr.id, 0)
            or int(getattr(lr, "total_engagements", 0) or 0)
            or legacy_sample_sums.get(lr.id, 0)
        )
        u_val = max(0, int(getattr(lr, "products_sold", 0) or 0))
        _collect(
            lr,
            sampled=s_val,
            conv_base=s_val,
            sold=u_val,
            key_prefix="lr",
        )

    if not visit_records:
        return {
            "totalVisits": 0,
            "storesActivated": 0,
            "totalSamplesDistributed": 0,
            "repObservedUnits": 0,
            "unitsPerDemo": None,
            "conversionPct": None,
            "conversionBase": None,
            "retailerBreakdown": [],
            "topStoreWins": [],
            "footprint": {"statesCount": 0, "marketsCount": 0, "states": [], "topMarkets": []},
        }

    distinct_events = {v["event_key"] for v in visit_records}
    distinct_stores = {v["store_key"] for v in visit_records}
    total_visits = len(distinct_events)
    total_samples = sum(v["sampled"] for v in visit_records)
    total_conv_base = sum(v["conv_base"] for v in visit_records)
    total_sold = sum(v["sold"] for v in visit_records)
    units_per_demo = _round1(total_sold / total_visits) if total_visits > 0 else None
    # The main dashboard's rule: units count toward the rate only where that
    # recap has people or samples to divide them by.
    rated_sold = sum(v["sold"] for v in visit_records if v["conv_base"] > 0)
    conversion_pct = (
        _conversion_pct(rated_sold, total_conv_base)
        if total_conv_base > 0 and rated_sold <= total_conv_base
        else None
    )

    banner_buckets: dict[str, dict[str, Any]] = {}
    store_buckets: dict[str, dict[str, Any]] = {}
    state_buckets: dict[str, dict[str, Any]] = {}
    market_buckets: dict[tuple[str, str], dict[str, Any]] = {}

    for v in visit_records:
        bkey = chain_key(v["banner"]) or v["banner"].casefold()
        bb = banner_buckets.setdefault(
            bkey,
            {
                "retailerBanner": v["banner"],
                "stores": set(),
                "events": set(),
                "samplesDistributed": 0,
                "repObservedUnits": 0,
            },
        )
        bb["stores"].add(v["store_key"])
        bb["events"].add(v["event_key"])
        bb["samplesDistributed"] += v["sampled"]
        bb["repObservedUnits"] += v["sold"]

        sb = store_buckets.setdefault(
            v["store_key"],
            {
                "storeLabel": v["store_label"],
                "retailerBanner": v["banner"],
                "market": v["market"],
                "events": set(),
                "samplesDistributed": 0,
                "repObservedUnits": 0,
            },
        )
        sb["events"].add(v["event_key"])
        sb["samplesDistributed"] += v["sampled"]
        sb["repObservedUnits"] += v["sold"]

        if v["state"]:
            stb = state_buckets.setdefault(
                v["state"],
                {
                    "state": v["state"],
                    "stores": set(),
                    "events": set(),
                    "samples": 0,
                    "repUnits": 0,
                },
            )
            stb["stores"].add(v["store_key"])
            stb["events"].add(v["event_key"])
            stb["samples"] += v["sampled"]
            stb["repUnits"] += v["sold"]

        if v["market"]:
            mkey = (v["market"].casefold(), v["state"])
            mkb = market_buckets.setdefault(
                mkey,
                {
                    "market": v["market"],
                    "state": v["state"],
                    "stores": set(),
                    "events": set(),
                    "samples": 0,
                    "repUnits": 0,
                },
            )
            mkb["stores"].add(v["store_key"])
            mkb["events"].add(v["event_key"])
            mkb["samples"] += v["sampled"]
            mkb["repUnits"] += v["sold"]

    retailer_breakdown = [
        {
            "retailerBanner": b["retailerBanner"],
            "storesCount": len(b["stores"]),
            "visits": len(b["events"]),
            "samplesDistributed": b["samplesDistributed"],
            "repObservedUnits": b["repObservedUnits"],
            "adjustedRegisterUnits": None,
        }
        for b in sorted(
            banner_buckets.values(),
            key=lambda x: (
                -len(x["events"]),
                -x["repObservedUnits"],
                x["retailerBanner"].casefold(),
            ),
        )
    ]

    top_store_wins = [
        {
            "storeLabel": s["storeLabel"],
            "retailerBanner": s["retailerBanner"],
            "market": s["market"],
            "visits": len(s["events"]),
            "samplesDistributed": s["samplesDistributed"],
            "repObservedUnits": s["repObservedUnits"],
            "adjustedRegisterUnits": None,
            "posCoverageLabel": "",
            "highlight": (
                f"{_round1(s['repObservedUnits'] / len(s['events']))} units / demo"
                if s["events"] and s["repObservedUnits"] > 0
                else None
            ),
        }
        for s in sorted(
            store_buckets.values(),
            key=lambda x: (
                -x["repObservedUnits"],
                -x["samplesDistributed"],
                -len(x["events"]),
                x["storeLabel"].casefold(),
            ),
        )[:max_top_stores]
    ]

    states_out = [
        {
            "state": stb["state"],
            "stores": len(stb["stores"]),
            "visits": len(stb["events"]),
            "samples": stb["samples"],
            "repUnits": stb["repUnits"],
            "registerUnits": None,
        }
        for stb in sorted(
            state_buckets.values(),
            key=lambda x: (-len(x["events"]), -x["samples"], x["state"]),
        )
    ]
    markets_out = [
        {
            "market": mkb["market"],
            "state": mkb["state"],
            "stores": len(mkb["stores"]),
            "visits": len(mkb["events"]),
            "samples": mkb["samples"],
            "repUnits": mkb["repUnits"],
        }
        for mkb in sorted(
            market_buckets.values(),
            key=lambda x: (-len(x["events"]), -x["samples"], x["market"].casefold()),
        )[:MAX_FOOTPRINT_MARKETS]
    ]

    return {
        "totalVisits": total_visits,
        "storesActivated": len(distinct_stores),
        "totalSamplesDistributed": total_samples,
        "repObservedUnits": total_sold,
        "unitsPerDemo": units_per_demo,
        "conversionPct": conversion_pct,
        "conversionBase": total_conv_base if conversion_pct is not None else None,
        "retailerBreakdown": retailer_breakdown,
        "topStoreWins": top_store_wins,
        "footprint": {
            "statesCount": len(states_out),
            "marketsCount": len(market_buckets),
            "states": states_out,
            "topMarkets": markets_out,
        },
    }
