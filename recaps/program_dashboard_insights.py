"""Read-only Program Dashboard Insights for client reporting.

Powers four zero-migration, zero-LLM analytical panels on Program Reports:

1. **Retailer Price Dispersion & MSRP Strip** — observed shelf + receipt unit
   prices per retailer banner against Target MSRP, plus missing price-tag counts.
2. **Trial-to-Sale Conversion Funnel & SKU Performance Quadrant** — visits ->
   consumers sampled -> samples poured -> units sold -> brand cost/trial &
   cost/unit, paired with a 2x2 SKU quadrant (Workhorse Winners, Hidden Gems,
   Traffic Drivers, Slow Movers).
3. **Store Action Matrix** — classifies stores by shelf readiness x demo
   conversion into Scale / Rebook, Restock First, Fix Placement or Price, and
   Deprioritize.
4. **Before/After Shelf Facings Trend & Photo Divider** — repeat-visit store
   timelines of shelf facings, stock status, and earliest vs. latest shelf photos.

READ-ONLY. Strictly tenant-scoped; never exposes BA names or BA payroll.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
import logging
from statistics import median
from typing import Any

import strawberry

from recaps.chain_names import in_chains
from recaps.report_cache import REPORT_CACHE_TTL_SECONDS, cached_tenant_report
from utils.db import run_offthread
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

MAX_PRICE_SANITY = 500.0
MAX_MATRIX_ROWS = 48
# A store's conversion is only ranked once at least this many samples are
# behind it; below that a handful of sales swings the rate by whole points.
MIN_STORE_CONVERSION_BASE = 30
MAX_BEFORE_AFTER_STORES = 18
MAX_QUADRANT_SKUS = 24


def _round1(value: float | None) -> float | None:
    return round(float(value), 1) if value is not None else None


def _round2(value: float | None) -> float | None:
    return round(float(value), 2) if value is not None else None


def _iso_date(raw: str | None) -> date | None:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _clean_price(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val <= 0 or val > MAX_PRICE_SANITY:
        return None
    return round(val, 2)


def _extract_receipt_brand_unit_prices(line_items: Any) -> list[float]:
    """Pull sane per-unit prices for brand items from a ReceiptReading.line_items list."""
    if not isinstance(line_items, list):
        return []
    out: list[float] = []
    for item in line_items:
        if not isinstance(item, dict) or not item.get("isBrand"):
            continue
        unit_price = _clean_price(item.get("unitPrice"))
        if unit_price is None:
            amount = _clean_price(item.get("amount"))
            try:
                qty = float(item.get("qty") or 0)
            except (TypeError, ValueError):
                qty = 0.0
            if amount is not None and qty > 0:
                unit_price = _clean_price(amount / qty)
        if unit_price is not None:
            out.append(unit_price)
    return out


# ─── Pure builders (unit-testable without DB) ────────────────────────────────


def build_msrp_dispersion(
    *,
    chain_observations: dict[str, dict[str, Any]],
    target_msrp: float | None,
) -> dict[str, Any]:
    """Summarize observed shelf & receipt unit prices per chain vs Target MSRP."""
    all_prices: list[float] = []
    rows: list[dict[str, Any]] = []
    total_missing_tags = 0

    for chain_label, bucket in chain_observations.items():
        shelf_prices = [
            p for p in (_clean_price(v) for v in bucket.get("shelf_prices", [])) if p is not None
        ]
        receipt_prices = [
            p
            for p in (_clean_price(v) for v in bucket.get("receipt_prices", []))
            if p is not None
        ]
        prices = shelf_prices + receipt_prices
        missing_tags = int(bucket.get("missing_price_tag_count") or 0)
        audited_photos = int(bucket.get("audited_shelf_photos") or 0)
        if not prices and missing_tags == 0:
            continue
        all_prices.extend(prices)
        total_missing_tags += missing_tags

        med = _round2(median(prices)) if prices else None
        avg = _round2(sum(prices) / len(prices)) if prices else None
        min_p = _round2(min(prices)) if prices else None
        max_p = _round2(max(prices)) if prices else None
        rows.append(
            {
                "chain": chain_label,
                "observations": len(prices),
                "shelf_observations": len(shelf_prices),
                "receipt_observations": len(receipt_prices),
                "min_price": min_p,
                "median_price": med,
                "max_price": max_p,
                "avg_price": avg,
                "variance_pct": None,
                "missing_price_tag_count": missing_tags,
                "audited_shelf_photos": audited_photos,
            }
        )

    overall_median = _round2(median(all_prices)) if all_prices else None
    baseline = (
        float(target_msrp)
        if target_msrp is not None and target_msrp > 0
        else overall_median
    )
    for row in rows:
        if row["median_price"] is not None and baseline and baseline > 0:
            row["variance_pct"] = _round1(
                ((row["median_price"] - baseline) / baseline) * 100.0
            )

    rows.sort(
        key=lambda r: (
            -(r["observations"] or 0),
            -(r["missing_price_tag_count"] or 0),
            r["chain"].casefold(),
        )
    )
    return {
        "target_msrp": _round2(target_msrp) if target_msrp and target_msrp > 0 else None,
        "overall_median_price": overall_median,
        "total_observations": len(all_prices),
        "total_missing_price_tags": total_missing_tags,
        "chains": rows[:16],
    }


def build_sku_quadrant(sku_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify SKUs into 2x2 performance quadrants by sample reach x conversion.

    A SKU whose rate is not known has no place on the conversion side, so it is
    not listed, though its samples still count in the median. ``sold_none`` marks
    one that people tried and nobody bought: its rate is blank too, but it is low.
    """
    active = [
        r
        for r in sku_rows
        if int(r.get("samples_count") or 0) > 0 or int(r.get("units_sold") or 0) > 0
    ]
    if not active:
        return {
            "median_samples": None,
            "median_conversion_pct": None,
            "items": [],
        }

    samples_vals = [float(r.get("samples_count") or 0) for r in active]
    conv_vals = [
        float(r["conversion_pct"])
        for r in active
        if r.get("conversion_pct") is not None
    ]
    med_samples = _round1(median(samples_vals)) if samples_vals else None
    med_conv = _round1(median(conv_vals)) if conv_vals else None

    out: list[dict[str, Any]] = []
    for r in active:
        samples = int(r.get("samples_count") or 0)
        conv = _round1(r.get("conversion_pct"))
        if conv is None and not r.get("sold_none"):
            continue
        high_samples = med_samples is not None and samples >= med_samples
        high_conv = med_conv is not None and conv is not None and conv >= med_conv

        if high_samples and high_conv:
            quadrant = "workhorse_winner"
        elif (not high_samples) and high_conv:
            quadrant = "hidden_gem"
        elif high_samples and (not high_conv):
            quadrant = "traffic_driver"
        else:
            quadrant = "slow_mover"

        out.append(
            {
                "product_id": str(r.get("product_id") or ""),
                "product_name": str(r.get("product_name") or "").strip(),
                "category": str(r.get("category") or "").strip(),
                "demos_count": int(r.get("demos_count") or 0),
                "samples_count": samples,
                "units_sold": int(r.get("units_sold") or 0),
                "conversion_pct": conv,
                "first_time_pct": _round1(r.get("first_time_pct")),
                "quadrant": quadrant,
            }
        )

    out.sort(
        key=lambda item: (
            -(item["units_sold"] or 0),
            -(item["samples_count"] or 0),
            item["product_name"].casefold(),
        )
    )
    return {
        "median_samples": med_samples,
        "median_conversion_pct": med_conv,
        "items": out[:MAX_QUADRANT_SKUS],
    }


def build_top_ntb_retailers(
    retailer_buckets: dict[str, dict[str, int]],
    *,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Rank retailer banners by New-to-Brand shopper recruitment share."""
    rows: list[dict[str, Any]] = []
    for retailer, bucket in retailer_buckets.items():
        name = (retailer or "").strip()
        ft_num = max(0, int(bucket.get("ft_num") or 0))
        ft_den = max(0, int(bucket.get("ft_den") or 0))
        visits = max(0, int(bucket.get("visits") or 0))
        if not name or ft_den <= 0:
            continue
        share = _round1((min(ft_num, ft_den) / ft_den) * 100.0) or 0.0
        rows.append(
            {
                "retailer": name,
                "visits_count": visits,
                "first_time_consumers": min(ft_num, ft_den),
                "sampled_base": ft_den,
                "ntb_share_pct": share,
            }
        )
    rows.sort(
        key=lambda r: (
            -(r["ntb_share_pct"] or 0.0),
            -(r["first_time_consumers"] or 0),
            r["retailer"].casefold(),
        )
    )
    return rows[:limit]


def load_ntb_by_recap(
    custom_ids: list[int],
    legacy_ids: list[int],
    consumers_by_key: dict[str, int] | None = None,
    *,
    custom_field_ids: list[int] | None = None,
) -> dict[str, tuple[int, int]]:
    """Return ``{"C<id>"|"L<id>": (first_time_consumers, sampled_base)}``."""
    from recaps.models import ConsumerEngagements, CustomFieldValue
    from recaps.tenant_overview import (
        _add_audience_from_pairs,
        _asks_first_time,
        _leading_int,
    )

    raw_map: dict[str, tuple[int, int]] = {}
    if custom_ids and (custom_field_ids is None or len(custom_field_ids) > 0):
        pairs_by_recap: dict[int, list[tuple[str, str]]] = {}
        if custom_field_ids is not None:
            for rid, val in (
                CustomFieldValue.objects.filter(
                    custom_recap_id__in=custom_ids,
                    custom_field_id__in=custom_field_ids,
                )
                .values_list("custom_recap_id", "value")
                .iterator()
            ):
                parsed = _leading_int(val)
                if parsed is not None:
                    prev_ft, _prev_d = raw_map.get(f"C{int(rid)}", (0, 0))
                    raw_map[f"C{int(rid)}"] = (prev_ft + max(0, int(parsed)), 0)
        else:
            for rid, fname, val in (
                CustomFieldValue.objects.filter(
                    custom_recap_id__in=custom_ids,
                    custom_field__name__icontains="first",
                )
                .values_list("custom_recap_id", "custom_field__name", "value")
                .iterator()
            ):
                if fname and _asks_first_time(fname) and _leading_int(val) is not None:
                    pairs_by_recap.setdefault(int(rid), []).append((fname, val))
            for rid, pairs in pairs_by_recap.items():
                aud = {
                    "first_time_consumers": 0,
                    "brand_aware_consumers": 0,
                    "willing_to_purchase": 0,
                }
                _add_audience_from_pairs(pairs, aud)
                raw_map[f"C{rid}"] = (max(0, int(aud["first_time_consumers"])), 0)

    if legacy_ids:
        for rid, total_c, ft_c in ConsumerEngagements.objects.filter(
            recap_id__in=legacy_ids
        ).values_list("recap_id", "total_consumer", "first_time_consumers"):
            if total_c and int(total_c) > 0:
                prev_ft, prev_tot = raw_map.get(f"L{rid}", (0, 0))
                raw_map[f"L{rid}"] = (
                    prev_ft + max(0, int(ft_c or 0)),
                    prev_tot + max(0, int(total_c or 0)),
                )

    out: dict[str, tuple[int, int]] = {}
    c_lookup = consumers_by_key or {}
    for rkey, (ft_n, ft_d) in raw_map.items():
        denom = ft_d if ft_d > 0 else max(0, int(c_lookup.get(rkey) or 0))
        if denom > 0 and 0 <= ft_n <= denom:
            out[rkey] = (ft_n, denom)
    return out


def visit_shelf(photo_answers: list[dict[str, Any]]) -> tuple[bool | None, bool]:
    """One visit's shelf as ``(in_stock, empty_spot)``. Pure.

    Not in stock: the product was not on the shelf, or a photo shows an empty
    spot. None: the photos do not say. ``empty_spot`` tells the second case
    from the first.
    """
    from recaps.shelf_check import NO, YES, visit_answer

    on_shelf = visit_answer(photo_answers)["product_on_shelf"]
    if on_shelf == NO:
        return False, False
    if any(a.get("out_of_stock_gap") == YES for a in photo_answers):
        return False, True
    return (True if on_shelf == YES else None), False


def _shelf_gaps(visits: int) -> str:
    if visits >= 2:
        return "repeated shelf gaps"
    if visits == 1:
        return "a shelf gap at 1 visit"
    return "no shelf photo that clearly shows it in stock"


def build_store_action_matrix(store_buckets: list[dict[str, Any]]) -> dict[str, Any]:
    """Bucket stores by Shelf Readiness x Demo Conversion into 4 action cohorts,
    plus ``needs_data`` for stores whose conversion rests on fewer than
    :data:`MIN_STORE_CONVERSION_BASE` samples. Those stores never set the
    median and are never told to rebook or stop."""
    eligible = [b for b in store_buckets if int(b.get("visits_count") or 0) > 0]
    if not eligible:
        return {
            "median_conversion_pct": None,
            "total_stores": 0,
            "scale_count": 0,
            "restock_count": 0,
            "fix_placement_count": 0,
            "deprioritize_count": 0,
            "needs_data_count": 0,
            "rows": [],
        }

    def _base(b: dict[str, Any]) -> int:
        raw = b.get("conv_base")
        return int((b.get("consumers_sampled") if raw is None else raw) or 0)

    convs = [
        float(b["conversion_pct"])
        for b in eligible
        if b.get("conversion_pct") is not None
        and _base(b) >= MIN_STORE_CONVERSION_BASE
    ]
    med_conv = _round1(median(convs)) if convs else None

    counts = {
        "needs_data": 0,
        "scale_rebook": 0,
        "restock_first": 0,
        "fix_placement_price": 0,
        "deprioritize": 0,
    }
    rows: list[dict[str, Any]] = []
    for b in eligible:
        conv = _round1(b.get("conversion_pct"))
        audited = int(b.get("audited_visits") or 0)
        in_stock = _round1(b.get("in_stock_pct"))
        oos = int(b.get("oos_count") or 0)
        missing_tags = int(b.get("missing_price_tag_count") or 0)
        high_conv = (
            conv is not None and med_conv is not None and conv >= med_conv
        )
        visits = int(b.get("visits_count") or 0)
        base = _base(b)

        if conv is None:
            bucket = "needs_data"
            reason = "No samples and sales recorded together yet, so there is no conversion to rank."
        elif base < MIN_STORE_CONVERSION_BASE:
            bucket = "needs_data"
            reason = (
                f"Only {base} sample{'' if base == 1 else 's'} behind this rate. "
                f"Run another demo before deciding."
            )
        elif audited > 0:
            shelf_ready = in_stock is not None and in_stock >= 80.0 and oos == 0
            if high_conv and shelf_ready:
                bucket = "scale_rebook"
                reason = "High conversion and consistent shelf stock — top rebook candidate."
            elif high_conv and not shelf_ready:
                bucket = "restock_first"
                reason = (
                    f"Strong conversion ({conv:.0f}%), but {_shelf_gaps(oos)} — "
                    f"{'confirm restock' if oos else 'check the shelf'} before rebooking."
                )
            elif (not high_conv) and shelf_ready:
                bucket = "fix_placement_price"
                reason = (
                    "Stocked on shelf, but missing price tags — fix pricing visibility before next demo."
                    if missing_tags > 0
                    else "Stocked on shelf, but below-median conversion — review placement, pricing, or sampling pitch."
                )
            else:
                bucket = "deprioritize"
                reason = (
                    f"Below-median conversion and {_shelf_gaps(oos)} — pause until "
                    f"{'stock stabilizes' if oos >= 2 else 'the shelf is checked'}."
                )
        else:
            if high_conv:
                bucket = "scale_rebook"
                reason = "Above-median conversion; capture a shelf photo on the next visit."
            else:
                bucket = "fix_placement_price"
                reason = "Below-median conversion; audit shelf placement and price tag next visit."

        if bucket == "scale_rebook" and visits == 1:
            reason = "Strong first demo. Book a second to confirm it."

        counts[bucket] += 1
        rows.append(
            {
                "store_key": str(b.get("store_key") or ""),
                "store_name": str(b.get("store_name") or "").strip(),
                "chain": str(b.get("chain") or "").strip(),
                "state": str(b.get("state") or "").strip().upper(),
                "visits_count": visits,
                "conversion_base": base,
                "audited_visits": audited,
                "consumers_sampled": int(b.get("consumers_sampled") or 0),
                "units_sold": int(b.get("units_sold") or 0),
                "conversion_pct": conv,
                "in_stock_pct": in_stock,
                "avg_facings": _round1(b.get("avg_facings")),
                "oos_count": oos,
                "missing_price_tag_count": missing_tags,
                "bucket": bucket,
                "reason": reason,
            }
        )

    priority = {
        "scale_rebook": 0,
        "restock_first": 1,
        "fix_placement_price": 2,
        "deprioritize": 3,
        "needs_data": 4,
    }
    rows.sort(
        key=lambda r: (
            priority.get(r["bucket"], 9),
            -(r["units_sold"] or 0),
            -(r["visits_count"] or 0),
            r["store_name"].casefold(),
        )
    )
    return {
        "median_conversion_pct": med_conv,
        "total_stores": len(eligible),
        "scale_count": counts["scale_rebook"],
        "restock_count": counts["restock_first"],
        "fix_placement_count": counts["fix_placement_price"],
        "deprioritize_count": counts["deprioritize"],
        "needs_data_count": counts["needs_data"],
        "rows": rows[:MAX_MATRIX_ROWS],
    }


def build_shelf_before_after(
    store_timelines: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build repeat-visit shelf facings trend + before/after photo pairs per store."""
    results: list[dict[str, Any]] = []
    for entry in store_timelines:
        snaps = sorted(
            entry.get("snapshots", []),
            key=lambda s: (str(s.get("visit_date") or ""), str(s.get("recap_id") or "")),
        )
        if len(snaps) < 2:
            continue

        facings_snaps = [s for s in snaps if s.get("facings") is not None]
        photo_snaps = [s for s in snaps if s.get("photo_url")]

        # Require either >=2 shelf photos (for the draggable divider) or >=2 facings points.
        if len(photo_snaps) < 2 and len(facings_snaps) < 2:
            continue

        first_facings = facings_snaps[0]["facings"] if facings_snaps else None
        latest_facings = facings_snaps[-1]["facings"] if facings_snaps else None
        facings_delta = (
            int(latest_facings) - int(first_facings)
            if first_facings is not None and latest_facings is not None
            else None
        )

        before_snap = photo_snaps[0] if len(photo_snaps) >= 2 else None
        after_snap = photo_snaps[-1] if len(photo_snaps) >= 2 else None

        results.append(
            {
                "store_key": str(entry.get("store_key") or ""),
                "store_name": str(entry.get("store_name") or "").strip(),
                "chain": str(entry.get("chain") or "").strip(),
                "state": str(entry.get("state") or "").strip().upper(),
                "visit_count": len(snaps),
                "first_date": str(snaps[0]["visit_date"]),
                "latest_date": str(snaps[-1]["visit_date"]),
                "first_facings": first_facings,
                "latest_facings": latest_facings,
                "facings_delta": facings_delta,
                "before_photo_url": before_snap["photo_url"] if before_snap else None,
                "after_photo_url": after_snap["photo_url"] if after_snap else None,
                "before_photo_date": before_snap["visit_date"] if before_snap else None,
                "after_photo_date": after_snap["visit_date"] if after_snap else None,
                "timeline": snaps[-12:],
            }
        )

    # Prefer stores with BOTH before/after photos AND more repeat visits.
    results.sort(
        key=lambda r: (
            0 if (r["before_photo_url"] and r["after_photo_url"]) else 1,
            -(r["visit_count"] or 0),
            -(abs(r["facings_delta"]) if r["facings_delta"] is not None else -1),
            r["store_name"].casefold(),
        )
    )
    return results[:MAX_BEFORE_AFTER_STORES]


PLACEMENT_PRIORITY = ("cooler", "endcap", "eye_level", "mid", "top", "bottom")
PLACEMENT_LABELS: dict[str, str] = {
    "cooler": "Chilled Cooler",
    "endcap": "Endcap Display",
    "eye_level": "Eye-Level Shelf",
    "mid": "Mid Aisle Shelf",
    "top": "Top Shelf",
    "bottom": "Bottom Shelf",
}
AISLE_PLACEMENT_LEVELS = {"eye_level", "mid", "top", "bottom"}
SECONDARY_PLACEMENT_LEVELS = {"cooler", "endcap"}


def build_weekly_sales_series(
    weekly_buckets: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Chronological Monday-aligned weekly units sold and conversion series."""
    out: list[dict[str, Any]] = []
    for week_start in sorted(weekly_buckets.keys()):
        b = weekly_buckets[week_start]
        demos = int(b.get("demos_count") or 0)
        consumers = int(b.get("consumers_sampled") or 0)
        units = int(b.get("units_sold") or 0)
        conv_units = int(b.get("conv_units") or 0)
        conv_base = int(b.get("conv_base") or 0)
        out.append(
            {
                "week_start": week_start,
                "demos_count": demos,
                "consumers_sampled": consumers,
                "units_sold": units,
                "avg_units_per_demo": _round1(units / demos) if demos > 0 else None,
                "conversion_pct": (
                    _round1((conv_units / conv_base) * 100.0)
                    if conv_base > 0
                    else None
                ),
            }
        )
    return out


def build_shelf_placement_lift(
    visit_telemetry: list[dict[str, Any]],
) -> dict[str, Any]:
    """Quantify units/demo & conversion by shelf placement, promo tag, and adjacent competitors."""
    by_level: dict[str, dict[str, int]] = {}
    aisle_visits = 0
    aisle_units = 0
    secondary_visits = 0
    secondary_units = 0

    promo_stats = {
        "yes": {"visits": 0, "units": 0, "conv_units": 0, "conv_base": 0},
        "no": {"visits": 0, "units": 0, "conv_units": 0, "conv_base": 0},
    }
    comp_sightings: dict[str, dict[str, Any]] = {}
    audited_visits = 0

    for row in visit_telemetry:
        level = str(row.get("shelf_level") or "unclear").strip().lower()
        promo = str(row.get("promo_tag_visible") or "unclear").strip().lower()
        comps = row.get("adjacent_competitors") or []
        units = int(row.get("units_sold") or 0)
        conv_u = int(row.get("conv_units") or 0)
        conv_b = int(row.get("conv_base") or 0)

        has_signal = (
            level in PLACEMENT_LABELS
            or promo in ("yes", "no")
            or bool(comps)
        )
        if has_signal:
            audited_visits += 1

        if level in PLACEMENT_LABELS:
            lb = by_level.setdefault(
                level,
                {"visits": 0, "units": 0, "conv_units": 0, "conv_base": 0},
            )
            lb["visits"] += 1
            lb["units"] += units
            lb["conv_units"] += conv_u
            lb["conv_base"] += conv_b
            if level in AISLE_PLACEMENT_LEVELS:
                aisle_visits += 1
                aisle_units += units
            elif level in SECONDARY_PLACEMENT_LEVELS:
                secondary_visits += 1
                secondary_units += units

        if promo in ("yes", "no"):
            pb = promo_stats[promo]
            pb["visits"] += 1
            pb["units"] += units
            pb["conv_units"] += conv_u
            pb["conv_base"] += conv_b

        seen_visit_comps: set[str] = set()
        for raw_c in comps:
            clean = " ".join(str(raw_c or "").split())[:60]
            if not clean:
                continue
            ckey = clean.casefold()
            if ckey in seen_visit_comps:
                continue
            seen_visit_comps.add(ckey)
            entry = comp_sightings.setdefault(
                ckey, {"brand": clean, "sightings": 0}
            )
            entry["sightings"] += 1

    aisle_avg = (aisle_units / aisle_visits) if aisle_visits > 0 else None
    secondary_avg = (
        (secondary_units / secondary_visits) if secondary_visits > 0 else None
    )
    secondary_mult = (
        _round2(secondary_avg / aisle_avg)
        if secondary_avg is not None and aisle_avg is not None and aisle_avg > 0
        else None
    )

    placements: list[dict[str, Any]] = []
    for level in PLACEMENT_PRIORITY:
        lb = by_level.get(level)
        if not lb or lb["visits"] <= 0:
            continue
        avg_u = _round1(lb["units"] / lb["visits"])
        conv = (
            _round1((lb["conv_units"] / lb["conv_base"]) * 100.0)
            if lb["conv_base"] > 0
            else None
        )
        lift_pct = (
            _round1(((lb["units"] / lb["visits"] - aisle_avg) / aisle_avg) * 100.0)
            if aisle_avg is not None and aisle_avg > 0
            else None
        )
        placements.append(
            {
                "level": level,
                "label": PLACEMENT_LABELS[level],
                "visits": lb["visits"],
                "units_sold": lb["units"],
                "avg_units_per_demo": avg_u,
                "conversion_pct": conv,
                "lift_vs_aisle_pct": lift_pct,
            }
        )

    placements.sort(
        key=lambda r: (
            -(r["avg_units_per_demo"] or 0.0),
            -(r["visits"] or 0),
            PLACEMENT_PRIORITY.index(r["level"]),
        )
    )

    p_yes = promo_stats["yes"]
    p_no = promo_stats["no"]
    promo_avg_u = (
        _round1(p_yes["units"] / p_yes["visits"]) if p_yes["visits"] > 0 else None
    )
    reg_avg_u = (
        _round1(p_no["units"] / p_no["visits"]) if p_no["visits"] > 0 else None
    )
    promo_conv = (
        _round1((p_yes["conv_units"] / p_yes["conv_base"]) * 100.0)
        if p_yes["conv_base"] > 0
        else None
    )
    reg_conv = (
        _round1((p_no["conv_units"] / p_no["conv_base"]) * 100.0)
        if p_no["conv_base"] > 0
        else None
    )
    promo_mult = (
        _round2((p_yes["units"] / p_yes["visits"]) / (p_no["units"] / p_no["visits"]))
        if p_yes["visits"] > 0
        and p_no["visits"] > 0
        and (p_no["units"] / p_no["visits"]) > 0
        else None
    )
    conv_delta = (
        _round1(promo_conv - reg_conv)
        if promo_conv is not None and reg_conv is not None
        else None
    )

    comp_rows = [
        {
            "brand": item["brand"],
            "sightings": item["sightings"],
            "share_pct": (
                _round1((item["sightings"] / audited_visits) * 100.0)
                if audited_visits > 0
                else 0.0
            )
            or 0.0,
        }
        for item in comp_sightings.values()
    ]
    comp_rows.sort(key=lambda r: (-(r["sightings"] or 0), r["brand"].casefold()))

    return {
        "audited_visits": audited_visits,
        "aisle_avg_units": _round1(aisle_avg),
        "secondary_display_multiplier": secondary_mult,
        "placements": placements,
        "promo_tag": {
            "promo_visits": p_yes["visits"],
            "promo_avg_units": promo_avg_u,
            "promo_conversion_pct": promo_conv,
            "regular_visits": p_no["visits"],
            "regular_avg_units": reg_avg_u,
            "regular_conversion_pct": reg_conv,
            "units_multiplier": promo_mult,
            "conversion_delta_pts": conv_delta,
        },
        "adjacent_competitors": comp_rows[:10],
    }


def build_price_elasticity(
    *,
    visit_prices: list[dict[str, Any]],
    target_msrp: float | None,
) -> dict[str, Any]:
    """Bucket priced demos into Promo / Standard / Above-MSRP tiers vs velocity & conversion."""
    valid = [
        row
        for row in visit_prices
        if _clean_price(row.get("price")) is not None
    ]
    if not valid:
        has_msrp = target_msrp is not None and target_msrp > 0
        return {
            "reference_price": _round2(target_msrp) if has_msrp else None,
            "reference_source": "target_msrp" if has_msrp else "none",
            "total_priced_visits": 0,
            "optimal_tier_label": None,
            "promo_vs_premium_multiplier": None,
            "tiers": [],
        }

    prices = [float(_clean_price(r["price"]) or 0.0) for r in valid]
    has_msrp = target_msrp is not None and target_msrp > 0
    ref_price = float(target_msrp) if has_msrp else float(median(prices))
    ref_source = "target_msrp" if has_msrp else "observed_median"

    low_cut = round(ref_price * 0.92, 2)
    high_cut = round(ref_price * 1.08, 2)

    tier_defs = [
        (
            "promo",
            f"Promo (< ${low_cut:.2f})" if has_msrp else f"Value (< ${low_cut:.2f})",
        ),
        (
            "standard",
            (
                f"At MSRP (${low_cut:.2f}–${high_cut:.2f})"
                if has_msrp
                else f"Mid-tier (${low_cut:.2f}–${high_cut:.2f})"
            ),
        ),
        (
            "premium",
            (
                f"Above MSRP (> ${high_cut:.2f})"
                if has_msrp
                else f"Premium (> ${high_cut:.2f})"
            ),
        ),
    ]
    buckets: dict[str, dict[str, Any]] = {
        key: {
            "label": lbl,
            "prices": [],
            "visits": 0,
            "units_sold": 0,
            "conv_units": 0,
            "conv_base": 0,
        }
        for key, lbl in tier_defs
    }

    for row in valid:
        p = float(_clean_price(row["price"]) or 0.0)
        if p < low_cut:
            tkey = "promo"
        elif p <= high_cut:
            tkey = "standard"
        else:
            tkey = "premium"
        tb = buckets[tkey]
        tb["prices"].append(p)
        tb["visits"] += 1
        tb["units_sold"] += int(row.get("units_sold") or 0)
        tb["conv_units"] += int(row.get("conv_units") or 0)
        tb["conv_base"] += int(row.get("conv_base") or 0)

    tiers_out: list[dict[str, Any]] = []
    for key, _lbl in tier_defs:
        tb = buckets[key]
        if tb["visits"] <= 0:
            continue
        p_list: list[float] = tb["prices"]
        raw_avg_units = tb["units_sold"] / tb["visits"]
        conv = (
            _round1((tb["conv_units"] / tb["conv_base"]) * 100.0)
            if tb["conv_base"] > 0
            else None
        )
        tiers_out.append(
            {
                "tier_key": key,
                "label": tb["label"],
                "visits": tb["visits"],
                "min_price": _round2(min(p_list)),
                "max_price": _round2(max(p_list)),
                "avg_price": _round2(sum(p_list) / len(p_list)),
                "units_sold": tb["units_sold"],
                "avg_units_per_demo": _round1(raw_avg_units),
                "_raw_avg_units": raw_avg_units,
                "conversion_pct": conv,
                "volume_multiplier": None,
            }
        )

    highest_raw_avg = (
        tiers_out[-1]["_raw_avg_units"] if len(tiers_out) >= 2 else None
    )
    for t in tiers_out:
        if highest_raw_avg is not None and highest_raw_avg > 0:
            t["volume_multiplier"] = _round2(t["_raw_avg_units"] / highest_raw_avg)
        del t["_raw_avg_units"]

    optimal = max(
        tiers_out,
        key=lambda t: (
            t["avg_units_per_demo"] if t["avg_units_per_demo"] is not None else -1.0,
            t["conversion_pct"] if t["conversion_pct"] is not None else -1.0,
        ),
    )
    promo_vs_premium = (
        tiers_out[0]["volume_multiplier"] if len(tiers_out) >= 2 else None
    )

    return {
        "reference_price": _round2(ref_price),
        "reference_source": ref_source,
        "total_priced_visits": len(valid),
        "optimal_tier_label": optimal["label"] if optimal else None,
        "promo_vs_premium_multiplier": promo_vs_premium,
        "tiers": tiers_out,
    }


POS_HALO_OFFSETS: tuple[tuple[int, str], ...] = (
    (-2, "Wk -2"),
    (-1, "Wk -1"),
    (0, "Demo wk"),
    (1, "Wk +1"),
    (2, "Wk +2"),
    (3, "Wk +3"),
    (4, "Wk +4"),
)


def build_pos_halo_curve(
    *,
    store_demo_weeks: dict[str, set[date]],
    pos_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Align matched POS weekly register sales around each store's demo week (-2..+4)."""
    empty = {
        "matched_stores": 0,
        "pre_demo_avg_units": None,
        "demo_week_avg_units": None,
        "post_demo_avg_units": None,
        "during_demo_lift_pct": None,
        "post_demo_halo_pct": None,
        "points": [],
    }
    if not store_demo_weeks or not pos_rows:
        return empty

    # Sum multi-SKU register & baseline units per (store_key, monday).
    store_week_pos: dict[tuple[str, date], dict[str, Any]] = {}
    for row in pos_rows:
        skey = str(row.get("store_key") or "").strip()
        w_raw = row.get("week_start")
        if not skey or not isinstance(w_raw, date):
            continue
        monday = w_raw - timedelta(days=w_raw.weekday())
        cell = store_week_pos.setdefault(
            (skey, monday),
            {"register_units": 0.0, "baseline_units": 0.0, "has_baseline": False},
        )
        cell["register_units"] += float(row.get("register_units") or 0.0)
        if row.get("baseline_units") is not None:
            cell["baseline_units"] += float(row["baseline_units"])
            cell["has_baseline"] = True

    if not store_week_pos:
        return empty

    offset_buckets: dict[int, dict[str, Any]] = {
        off: {"reg": [], "base": []} for off, _ in POS_HALO_OFFSETS
    }
    contributing_stores: set[str] = set()

    for skey, demo_mondays in store_demo_weeks.items():
        for demo_monday in sorted(demo_mondays):
            norm_demo = demo_monday - timedelta(days=demo_monday.weekday())
            # Fallback baseline for a store-demo when POS import lacks baseline_units:
            # use pre-demo weeks (-2, -1) register average for that store.
            pre_vals = [
                store_week_pos[(skey, norm_demo + timedelta(days=pre_off * 7))]["register_units"]
                for pre_off in (-2, -1)
                if (skey, norm_demo + timedelta(days=pre_off * 7)) in store_week_pos
            ]
            fallback_pre = (sum(pre_vals) / len(pre_vals)) if pre_vals else None

            matched_any = False
            for off, _lbl in POS_HALO_OFFSETS:
                target_week = norm_demo + timedelta(days=off * 7)
                cell = store_week_pos.get((skey, target_week))
                if cell is None:
                    continue
                matched_any = True
                offset_buckets[off]["reg"].append(cell["register_units"])
                base_val = (
                    cell["baseline_units"]
                    if cell["has_baseline"] and cell["baseline_units"] > 0
                    else fallback_pre
                )
                if base_val is not None and base_val > 0:
                    offset_buckets[off]["base"].append(base_val)
            if matched_any:
                contributing_stores.add(skey)

    if not contributing_stores:
        return empty

    points: list[dict[str, Any]] = []
    pre_regs: list[float] = []
    pre_bases: list[float] = []
    demo_regs: list[float] = []
    demo_bases: list[float] = []
    post_regs: list[float] = []
    post_bases: list[float] = []

    for off, lbl in POS_HALO_OFFSETS:
        regs: list[float] = offset_buckets[off]["reg"]
        bases: list[float] = offset_buckets[off]["base"]
        avg_reg = (sum(regs) / len(regs)) if regs else None
        avg_base = (sum(bases) / len(bases)) if bases else None
        lift = (
            _round1(((avg_reg - avg_base) / avg_base) * 100.0)
            if avg_reg is not None and avg_base is not None and avg_base > 0
            else None
        )
        points.append(
            {
                "offset_weeks": off,
                "label": lbl,
                "store_weeks": len(regs),
                "avg_register_units": _round1(avg_reg),
                "avg_baseline_units": _round1(avg_base),
                "lift_pct": lift,
            }
        )
        if off < 0:
            pre_regs.extend(regs)
            pre_bases.extend(bases)
        elif off == 0:
            demo_regs.extend(regs)
            demo_bases.extend(bases)
        else:
            post_regs.extend(regs)
            post_bases.extend(bases)

    pre_avg = (sum(pre_regs) / len(pre_regs)) if pre_regs else None
    demo_avg = (sum(demo_regs) / len(demo_regs)) if demo_regs else None
    post_avg = (sum(post_regs) / len(post_regs)) if post_regs else None

    demo_ref_base = (
        (sum(demo_bases) / len(demo_bases))
        if demo_bases
        else pre_avg
    )
    post_ref_base = (
        (sum(post_bases) / len(post_bases))
        if post_bases
        else pre_avg
    )
    during_lift = (
        _round1(((demo_avg - demo_ref_base) / demo_ref_base) * 100.0)
        if demo_avg is not None and demo_ref_base is not None and demo_ref_base > 0
        else None
    )
    post_halo = (
        _round1(((post_avg - post_ref_base) / post_ref_base) * 100.0)
        if post_avg is not None and post_ref_base is not None and post_ref_base > 0
        else None
    )

    return {
        "matched_stores": len(contributing_stores),
        "pre_demo_avg_units": _round1(pre_avg),
        "demo_week_avg_units": _round1(demo_avg),
        "post_demo_avg_units": _round1(post_avg),
        "during_demo_lift_pct": during_lift,
        "post_demo_halo_pct": post_halo,
        "points": points,
    }


# ─── DB aggregation ──────────────────────────────────────────────────────────


def tell_stores_apart(stores: list[dict[str, Any]]) -> None:
    """Give stores that share a name in one state their town, then their
    street, by the rule the store rankings use
    (:func:`recaps.consumer_breakdown.label_stores`). The state is its own
    column, so a name leaves it out."""
    from events.models import Event
    from recaps.consumer_breakdown import label_stores, spellings

    spelled = spellings(sb["store_name"] for sb in stores)
    alike: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for sb in sorted(stores, key=lambda s: s["store_key"]):
        sb["store_name"] = spelled.get(sb["store_name"].casefold(), sb["store_name"])
        alike.setdefault((sb["store_name"].casefold(), sb["state"]), []).append(sb)
    groups = [group for group in alike.values() if len(group) > 1]
    if not groups:
        return
    addresses = dict(
        Event.objects.filter(
            pk__in={sb["event_id"] for group in groups for sb in group if sb["event_id"]}
        ).values_list("pk", "address")
    )
    for group in groups:
        labels = label_stores(
            [
                {
                    "name": sb["store_name"],
                    "where": sb["city"],
                    "address": (addresses.get(sb["event_id"]) or "").strip(),
                }
                for sb in group
            ]
        )
        for sb, label in zip(group, labels):
            sb["store_name"] = label


def compute_program_dashboard_insights(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    hide_spend: bool = False,
    every_recap: bool = False,
) -> dict[str, Any]:
    """Compute all 4 Program Dashboard Insights panels for a tenant & filter window."""
    from events.retailer_aliases import accepted_alias_map
    from django.db.models import Exists, OuterRef

    from pilot.models import BrandCostLine, CanonicalVisit, RetailerSalesRow
    from pilot.visible_rows import supported_cost_counted, visits_counted
    from recaps.cohort_analytics import _banner_for_fact, _matches_territory
    from recaps.consumer_breakdown import store_name
    from recaps.explain_facts import recap_facts
    from recaps.models import CustomRecapFile, ReceiptReading
    from recaps.photo_gallery import _image_url
    from recaps.photo_rank import lead_photo_urls, with_feature_rank
    from recaps.shelf_check import (
        NO,
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        effective_answers,
        load_shelf_telemetry_map,
        visit_answer,
    )
    from recaps.sku_scorecard import _compute_scorecard_sync
    from recaps.store_places import tenant_places
    from tenants.brand_kit import effective_target_msrp
    from tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    tenant_name = (tenant.name or "").strip() if tenant is not None else ""
    msrp_dec = effective_target_msrp(tenant) if tenant is not None else None
    target_msrp = float(msrp_dec) if msrp_dec is not None and msrp_dec > 0 else None

    clean_states = [s.strip().upper() for s in (states or []) if s and s.strip()]
    clean_chains = [c.strip() for c in (chains or []) if c and c.strip()]
    states_set = set(clean_states)

    aliases = accepted_alias_map(tenant_id)
    if distributor_ids:
        facts = recap_facts(tenant_id, start, end, distributor_ids=distributor_ids)
    else:
        facts = recap_facts(tenant_id, start, end)

    filtered: list[tuple[dict[str, Any], str]] = []
    for fact in facts:
        banner = _banner_for_fact(fact, aliases)
        if not _matches_territory(
            fact, states_set=states_set, chains=clean_chains, aliases=aliases, banner=banner
        ):
            continue
        filtered.append((fact, banner))

    places = tenant_places(tenant_id)
    event_ids = {int(f["event_id"]) for f, _ in filtered if f.get("event_id")}
    event_store_map = places.for_event_ids(event_ids) if event_ids else {}

    tot_visits = len(filtered)
    tot_consumers = 0
    tot_units = 0
    tot_conv_units = 0
    tot_conv_base = 0

    custom_recap_meta: dict[int, dict[str, Any]] = {}
    stores: dict[str, dict[str, Any]] = {}
    store_names: dict[str, Counter] = defaultdict(Counter)
    chain_prices: dict[str, dict[str, Any]] = {}
    weekly_buckets: dict[str, dict[str, Any]] = {}
    store_demo_weeks: dict[str, set[date]] = {}

    for fact, banner in filtered:
        skey = (
            event_store_map.get(int(fact["event_id"]))
            if fact.get("event_id")
            else None
        )
        raw_store = (
            (fact.get("store") or "").strip()
            or (fact.get("title_place") or "").strip()
            or banner
        )
        state = (fact.get("state") or "").strip().upper()
        store_key = (
            skey
            or fact.get("place")
            or f"{raw_store.casefold()}|{state}"
        )
        display_store = raw_store or banner or "Store"

        sb = stores.setdefault(
            store_key,
            {
                "store_key": store_key,
                "store_name": display_store,
                "chain": banner,
                "state": state,
                "city": "",
                "event_id": None,
                "visits_count": 0,
                "consumers_sampled": 0,
                "units_sold": 0,
                "conv_units": 0,
                "conv_base": 0,
                "audited_visits": 0,
                "in_stock_visits": 0,
                "oos_count": 0,
                "missing_price_tag_count": 0,
                "facings_list": [],
                "snapshots": [],
            },
        )
        store_names[store_key][display_store] += 1
        sb["visits_count"] += 1
        sb["city"] = sb["city"] or (fact.get("city") or "")
        sb["event_id"] = sb["event_id"] or fact.get("event_id")
        fact_consumers = 0
        fact_units = 0
        fact_conv_u = 0
        fact_conv_b = 0
        if fact.get("consumers") is not None:
            c_val = int(fact["consumers"])
            fact_consumers = c_val
            tot_consumers += c_val
            sb["consumers_sampled"] += c_val
        if fact.get("base"):
            u_val = int(fact.get("units") or 0)
            b_val = int(fact["base"])
            fact_units = u_val
            fact_conv_u = u_val
            fact_conv_b = b_val
            tot_units += u_val
            tot_conv_units += u_val
            tot_conv_base += b_val
            sb["units_sold"] += u_val
            sb["conv_units"] += u_val
            sb["conv_base"] += b_val
        elif fact.get("units") is not None:
            u_val = int(fact["units"])
            fact_units = u_val
            tot_units += u_val
            sb["units_sold"] += u_val

        fact_day = fact.get("day")
        if isinstance(fact_day, date):
            week_key = (fact_day - timedelta(days=fact_day.weekday())).isoformat()
            wb = weekly_buckets.setdefault(
                week_key,
                {
                    "demos_count": 0,
                    "consumers_sampled": 0,
                    "units_sold": 0,
                    "conv_units": 0,
                    "conv_base": 0,
                },
            )
            wb["demos_count"] += 1
            wb["consumers_sampled"] += fact_consumers
            wb["units_sold"] += fact_units
            wb["conv_units"] += fact_conv_u
            wb["conv_base"] += fact_conv_b
            if store_key:
                store_demo_weeks.setdefault(store_key, set()).add(
                    fact_day - timedelta(days=fact_day.weekday())
                )

        if fact.get("kind") == "custom":
            custom_recap_meta[int(fact["id"])] = {
                "store_key": store_key,
                "chain": banner,
                "day": fact_day.isoformat() if isinstance(fact_day, date) else "",
                "consumers_sampled": fact_consumers,
                "units_sold": fact_units,
                "conv_units": fact_conv_u,
                "conv_base": fact_conv_b,
                "observed_prices": [],
            }

    visit_telemetry_rows: list[dict[str, Any]] = []

    # Shelf readings, visual telemetry & shelf photos across filtered custom recaps.
    if custom_recap_meta:
        shelf_files_list = list(
            with_feature_rank(
                CustomRecapFile.objects.filter(
                    custom_recap_id__in=list(custom_recap_meta.keys()),
                    file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
                )
            )
            .filter(_image_q())
            .select_related("shelf_reading", "shelf_correction")
            .order_by("id")
        )
        telemetry_map = load_shelf_telemetry_map([rf.id for rf in shelf_files_list])
        photo_urls = lead_photo_urls(shelf_files_list, _image_url)

        by_recap_shelf: dict[
            int, list[tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]]
        ] = {}
        for rf in shelf_files_list:
            ans = effective_answers(
                getattr(rf, "shelf_reading", None),
                getattr(rf, "shelf_correction", None),
            )
            url = _image_url(rf)
            tel = telemetry_map.get(rf.id)
            if ans is not None or url or tel:
                by_recap_shelf.setdefault(rf.custom_recap_id, []).append(
                    (ans, url, tel)
                )

        for rid, entries in by_recap_shelf.items():
            meta = custom_recap_meta.get(rid)
            if not meta:
                continue
            skey = meta["store_key"]
            chain_lbl = meta["chain"]
            cb = chain_prices.setdefault(
                chain_lbl,
                {
                    "shelf_prices": [],
                    "receipt_prices": [],
                    "missing_price_tag_count": 0,
                    "audited_shelf_photos": 0,
                },
            )
            sb = stores.get(skey)

            known_answers = [ans for ans, _, _ in entries if ans is not None]
            first_photo_url = photo_urls.get(rid)
            known_tels = [tel for _, _, tel in entries if isinstance(tel, dict)]
            recap_facings: list[int] = []
            recap_prices: list[float] = []
            recap_missing_tags = 0

            for ans in known_answers:
                cb["audited_shelf_photos"] += 1
                if ans.get("price_tag_visible") == NO:
                    cb["missing_price_tag_count"] += 1
                    recap_missing_tags += 1
                p = _clean_price(ans.get("price"))
                if p is not None:
                    cb["shelf_prices"].append(p)
                    recap_prices.append(p)
                    meta["observed_prices"].append(p)
                if ans.get("facings") is not None:
                    try:
                        recap_facings.append(int(ans["facings"]))
                    except (TypeError, ValueError):
                        pass

            if known_tels:
                seen_levels = {
                    str(t.get("shelf_level") or "").strip().lower()
                    for t in known_tels
                }
                chosen_level = next(
                    (lvl for lvl in PLACEMENT_PRIORITY if lvl in seen_levels),
                    "unclear",
                )
                promo_vals = {
                    str(t.get("promo_tag_visible") or "").strip().lower()
                    for t in known_tels
                }
                chosen_promo = (
                    YES
                    if YES in promo_vals
                    else (NO if NO in promo_vals else "unclear")
                )
                merged_comps: list[str] = []
                for t in known_tels:
                    raw_c = t.get("adjacent_competitors")
                    if isinstance(raw_c, list):
                        merged_comps.extend(str(c) for c in raw_c if c)
                visit_telemetry_rows.append(
                    {
                        "shelf_level": chosen_level,
                        "promo_tag_visible": chosen_promo,
                        "adjacent_competitors": merged_comps,
                        "units_sold": meta["units_sold"],
                        "conv_units": meta["conv_units"],
                        "conv_base": meta["conv_base"],
                        "consumers_sampled": meta["consumers_sampled"],
                    }
                )

            in_stock_visit: bool | None = None
            empty_spot = False
            if known_answers and sb is not None:
                in_stock_visit, empty_spot = visit_shelf(known_answers)
                sb["audited_visits"] += 1
                # On the shelf at all: a visit with an empty spot counts here
                # and in oos_count.
                if visit_answer(known_answers)["product_on_shelf"] == YES:
                    sb["in_stock_visits"] += 1
                if in_stock_visit is False:
                    sb["oos_count"] += 1
                sb["missing_price_tag_count"] += recap_missing_tags
                if recap_facings:
                    sb["facings_list"].append(max(recap_facings))

            if sb is not None and meta["day"] and (first_photo_url or recap_facings):
                sb["snapshots"].append(
                    {
                        "recap_id": str(rid),
                        "visit_date": meta["day"],
                        "facings": max(recap_facings) if recap_facings else None,
                        "in_stock": in_stock_visit,
                        "empty_spot": empty_spot,
                        "price": _round2(median(recap_prices)) if recap_prices else None,
                        "photo_url": first_photo_url,
                    }
                )

        # Receipt unit prices across filtered custom recaps (brand items only).
        receipt_rows = ReceiptReading.objects.filter(
            status=ReceiptReading.STATUS_READ,
            custom_recap_file__custom_recap_id__in=list(custom_recap_meta.keys()),
        ).values_list("custom_recap_file__custom_recap_id", "line_items")
        for rid, line_items in receipt_rows:
            meta = custom_recap_meta.get(rid)
            if not meta:
                continue
            unit_prices = _extract_receipt_brand_unit_prices(line_items)
            if not unit_prices:
                continue
            meta["observed_prices"].extend(unit_prices)
            cb = chain_prices.setdefault(
                meta["chain"],
                {
                    "shelf_prices": [],
                    "receipt_prices": [],
                    "missing_price_tag_count": 0,
                    "audited_shelf_photos": 0,
                },
            )
            cb["receipt_prices"].extend(unit_prices)

    visit_prices_rows: list[dict[str, Any]] = [
        {
            "price": float(median(meta["observed_prices"])),
            "units_sold": meta["units_sold"],
            "conv_units": meta["conv_units"],
            "conv_base": meta["conv_base"],
            "consumers_sampled": meta["consumers_sampled"],
        }
        for meta in custom_recap_meta.values()
        if meta["observed_prices"]
    ]

    pos_rows_raw: list[dict[str, Any]] = []
    if store_demo_weeks:
        all_demo_mondays = [w for ws in store_demo_weeks.values() for w in ws]
        min_w = min(all_demo_mondays)
        max_w = max(all_demo_mondays)
        pos_qs = RetailerSalesRow.objects.filter(
            tenant_id=tenant_id,
            sales_import__is_active_version=True,
            match_status=RetailerSalesRow.MATCH_MATCHED,
            store_key__in=list(store_demo_weeks.keys()),
            week_start__isnull=False,
            register_units__isnull=False,
            week_start__gte=min_w - timedelta(days=21),
            week_start__lte=max_w + timedelta(days=35),
        )
        for skey_val, w_start, reg_u, base_u in pos_qs.values_list(
            "store_key", "week_start", "register_units", "baseline_units"
        ):
            pos_rows_raw.append(
                {
                    "store_key": skey_val,
                    "week_start": w_start,
                    "register_units": int(reg_u or 0),
                    "baseline_units": float(base_u) if base_u is not None else None,
                }
            )

    # Brand demo spend (client-visible canonical visits; never BA payroll).
    # Suppressed for distributor-scoped and outside field-agency users.
    brand_spend_total = 0.0
    has_brand_spend = False
    # Spend with no demo fee is receipts only: show it, but divide nothing by it.
    labor_missing = False
    suppress_spend = bool(hide_spend or distributor_ids)
    if not suppress_spend and tot_visits > 0:
        cv_qs = visits_counted(
            CanonicalVisit.objects.filter(
                tenant_id=tenant_id,
                exclude_from_aggregates=False,
            ).exclude(status=CanonicalVisit.STATUS_CANCELLED),
            every_recap=every_recap,
        )
        if start is not None:
            cv_qs = cv_qs.filter(visit_date__gte=start)
        if end is not None:
            cv_qs = cv_qs.filter(visit_date__lte=end)
        if clean_states:
            cv_qs = cv_qs.filter(state_code__in=clean_states)
        has_fee = Exists(
            BrandCostLine.objects.filter(
                canonical_visit_id=OuterRef("pk"),
                category=BrandCostLine.CAT_DEMO_FEE,
                amount__isnull=False,
            )
        )
        for cost, chain_lbl, store_lbl, address, fee in cv_qs.annotate(
            _has_fee=has_fee,
            _cost=supported_cost_counted(every_recap=every_recap),
        ).values_list("_cost", "chain_label", "store_label", "address", "_has_fee"):
            if not in_chains(chain_lbl or store_lbl, clean_chains, aliases, address):
                continue
            labor_missing = labor_missing or not fee
            if cost is None or float(cost) <= 0:
                continue
            brand_spend_total += float(cost)
            has_brand_spend = True

    # New-to-Brand shopper economics across filtered window recaps.
    custom_fact_ids = [
        int(f["id"]) for f, _ in filtered if f.get("kind") == "custom"
    ]
    legacy_fact_ids = [
        int(f["id"]) for f, _ in filtered if f.get("kind") != "custom"
    ]
    consumers_by_rkey: dict[str, int] = {}
    for f, _ in filtered:
        rkey = f"{'C' if f.get('kind') == 'custom' else 'L'}{f['id']}"
        consumers_by_rkey[rkey] = int(f.get("consumers") or f.get("base") or 0)
    ntb_map = load_ntb_by_recap(
        custom_fact_ids, legacy_fact_ids, consumers_by_rkey
    )
    tot_ft_num = 0
    tot_ft_den = 0
    retailer_ntb_buckets: dict[str, dict[str, int]] = {}
    for f, banner in filtered:
        rkey = f"{'C' if f.get('kind') == 'custom' else 'L'}{f['id']}"
        entry = ntb_map.get(rkey)
        if not entry:
            continue
        ft_n, ft_d = entry
        tot_ft_num += ft_n
        tot_ft_den += ft_d
        rb = retailer_ntb_buckets.setdefault(
            banner, {"visits": 0, "ft_num": 0, "ft_den": 0}
        )
        rb["visits"] += 1
        rb["ft_num"] += ft_n
        rb["ft_den"] += ft_d

    # SKU scorecard (fast cached path, zero LLM calls).
    sc_extra = {"distributor_ids": distributor_ids} if distributor_ids else {}
    scorecard = _compute_scorecard_sync(
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        start_d=start,
        end_d=end,
        states=clean_states or None,
        chains=clean_chains or None,
        product_ids=None,
        limit=MAX_QUADRANT_SKUS,
        skip_ai_themes=True,
        **sc_extra,
    )
    sku_rows = [
        {
            "product_id": str(item.product_id),
            "product_name": item.product_name,
            "category": item.category,
            "demos_count": item.demos_count,
            "samples_count": item.samples_count,
            "units_sold": item.units_sold,
            "conversion_pct": item.conversion_pct,
            "sold_none": item.rated_base > 0 and item.rated_units <= 0,
            "first_time_pct": getattr(item, "first_time_pct", None),
        }
        for item in (scorecard.items or [])
    ]

    samples_poured = int(getattr(scorecard, "total_samples", 0) or 0)
    overall_conv = (
        _round1((tot_conv_units / tot_conv_base) * 100.0)
        if tot_conv_base > 0
        else None
    )
    samples_per_consumer = (
        _round2(samples_poured / tot_consumers)
        if samples_poured > 0 and tot_consumers > 0
        else None
    )
    spend_out = _round2(brand_spend_total) if has_brand_spend and brand_spend_total > 0 else None
    cost_per_trial = (
        _round2(spend_out / tot_consumers)
        if spend_out is not None and tot_consumers > 0 and not labor_missing
        else None
    )
    cost_per_unit = (
        _round2(spend_out / tot_units)
        if spend_out is not None and tot_units > 0 and not labor_missing
        else None
    )
    ntb_share_pct = (
        _round1((tot_ft_num / tot_ft_den) * 100.0)
        if tot_ft_den > 0
        else None
    )
    cost_per_ntb_trier = (
        _round2(spend_out / tot_ft_num)
        if spend_out is not None and tot_ft_num > 0 and not labor_missing
        else None
    )
    top_ntb_retailers = build_top_ntb_retailers(retailer_ntb_buckets)

    for store_key, sb in stores.items():
        sb["store_name"] = store_name(store_names[store_key])
    tell_stores_apart(list(stores.values()))
    store_buckets_for_matrix: list[dict[str, Any]] = []
    store_timelines: list[dict[str, Any]] = []
    for sb in stores.values():
        conv = (
            _round1((sb["conv_units"] / sb["conv_base"]) * 100.0)
            if sb["conv_base"] > 0
            else None
        )
        in_stock = (
            _round1((sb["in_stock_visits"] / sb["audited_visits"]) * 100.0)
            if sb["audited_visits"] > 0
            else None
        )
        avg_facings = (
            _round1(sum(sb["facings_list"]) / len(sb["facings_list"]))
            if sb["facings_list"]
            else None
        )
        store_buckets_for_matrix.append(
            {
                "store_key": sb["store_key"],
                "store_name": sb["store_name"],
                "chain": sb["chain"],
                "state": sb["state"],
                "visits_count": sb["visits_count"],
                "audited_visits": sb["audited_visits"],
                "consumers_sampled": sb["consumers_sampled"],
                "units_sold": sb["units_sold"],
                "conv_base": sb["conv_base"],
                "conversion_pct": conv,
                "in_stock_pct": in_stock,
                "avg_facings": avg_facings,
                "oos_count": sb["oos_count"],
                "missing_price_tag_count": sb["missing_price_tag_count"],
            }
        )
        if sb["snapshots"]:
            store_timelines.append(
                {
                    "store_key": sb["store_key"],
                    "store_name": sb["store_name"],
                    "chain": sb["chain"],
                    "state": sb["state"],
                    "snapshots": sb["snapshots"],
                }
            )

    vision_telemetry_data: dict[str, Any] | None = None
    try:
        from photo_library.vision_insights import build_vision_telemetry

        # build_vision_telemetry does not filter by distributor_ids yet;
        # skip when distributor-scoped to avoid leaking cross-distributor totals.
        if not distributor_ids:
            vision_telemetry_data = build_vision_telemetry(
                tenant_id,
                start,
                end,
                states=clean_states or None,
                chains=clean_chains or None,
            )
    except Exception:  # noqa: BLE001 — fail-open so insights never crash on empty/untagged tenants
        logger.debug("vision telemetry build skipped tenant=%s", tenant_id, exc_info=True)
        vision_telemetry_data = None

    return {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "msrp_dispersion": build_msrp_dispersion(
            chain_observations=chain_prices,
            target_msrp=target_msrp,
        ),
        "funnel": {
            "visits_count": tot_visits,
            "consumers_sampled": tot_consumers,
            "samples_poured": samples_poured,
            "units_sold": tot_units,
            "conversion_pct": overall_conv,
            "conversion_base": tot_conv_base,
            "samples_per_consumer": samples_per_consumer,
            "brand_spend": spend_out,
            "cost_per_trial": cost_per_trial,
            "cost_per_unit": cost_per_unit,
            "first_time_consumers": tot_ft_num,
            "first_time_base": tot_ft_den,
            "ntb_share_pct": ntb_share_pct,
            "cost_per_ntb_trier": cost_per_ntb_trier,
            "top_ntb_retailers": top_ntb_retailers,
        },
        "sku_quadrant": build_sku_quadrant(sku_rows),
        "store_action_matrix": build_store_action_matrix(store_buckets_for_matrix),
        "shelf_before_after": build_shelf_before_after(store_timelines),
        "weekly_units": build_weekly_sales_series(weekly_buckets),
        "shelf_placement_lift": build_shelf_placement_lift(visit_telemetry_rows),
        "price_elasticity": build_price_elasticity(
            visit_prices=visit_prices_rows,
            target_msrp=target_msrp,
        ),
        "pos_halo_curve": build_pos_halo_curve(
            store_demo_weeks=store_demo_weeks,
            pos_rows=pos_rows_raw,
        ),
        "vision_telemetry": vision_telemetry_data,
    }


# ─── Strawberry GraphQL types & Query ────────────────────────────────────────


@strawberry.type
class MsrpDispersionChainRow:
    chain: str
    observations: int
    shelf_observations: int
    receipt_observations: int
    min_price: float | None = None
    median_price: float | None = None
    max_price: float | None = None
    avg_price: float | None = None
    variance_pct: float | None = None
    missing_price_tag_count: int = 0
    audited_shelf_photos: int = 0


@strawberry.type
class MsrpDispersionResult:
    target_msrp: float | None = None
    overall_median_price: float | None = None
    total_observations: int = 0
    total_missing_price_tags: int = 0
    chains: list[MsrpDispersionChainRow] = strawberry.field(default_factory=list)


@strawberry.type
class NtbRetailerShareRow:
    retailer: str
    visits_count: int = 0
    first_time_consumers: int = 0
    sampled_base: int = 0
    ntb_share_pct: float = 0.0


@strawberry.type
class TrialToSaleFunnel:
    visits_count: int = 0
    consumers_sampled: int = 0
    samples_poured: int = 0
    units_sold: int = 0
    conversion_pct: float | None = None
    # What conversion_pct divides by: people or samples counted for conversion
    # on retail and on-premise recaps. consumers_sampled covers every recap.
    conversion_base: int = 0
    samples_per_consumer: float | None = None
    brand_spend: float | None = None
    cost_per_trial: float | None = None
    cost_per_unit: float | None = None
    first_time_consumers: int = 0
    first_time_base: int = 0
    ntb_share_pct: float | None = None
    cost_per_ntb_trier: float | None = None
    top_ntb_retailers: list[NtbRetailerShareRow] = strawberry.field(
        default_factory=list
    )


@strawberry.type
class SkuQuadrantItem:
    product_id: strawberry.ID
    product_name: str
    category: str
    demos_count: int = 0
    samples_count: int = 0
    units_sold: int = 0
    conversion_pct: float | None = None
    first_time_pct: float | None = None
    quadrant: str = "slow_mover"


@strawberry.type
class SkuQuadrantResult:
    median_samples: float | None = None
    median_conversion_pct: float | None = None
    items: list[SkuQuadrantItem] = strawberry.field(default_factory=list)


@strawberry.type
class StoreActionMatrixRow:
    store_key: str
    store_name: str
    chain: str
    state: str
    visits_count: int = 0
    audited_visits: int = 0
    consumers_sampled: int = 0
    units_sold: int = 0
    conversion_base: int = 0
    conversion_pct: float | None = None
    in_stock_pct: float | None = None
    avg_facings: float | None = None
    oos_count: int = 0
    missing_price_tag_count: int = 0
    bucket: str = "fix_placement_price"
    reason: str = ""


@strawberry.type
class StoreActionMatrixResult:
    median_conversion_pct: float | None = None
    total_stores: int = 0
    scale_count: int = 0
    restock_count: int = 0
    fix_placement_count: int = 0
    deprioritize_count: int = 0
    needs_data_count: int = 0
    rows: list[StoreActionMatrixRow] = strawberry.field(default_factory=list)


@strawberry.type
class ShelfVisitSnapshot:
    recap_id: strawberry.ID
    visit_date: str
    facings: int | None = None
    # False also when the photos show an empty spot; ``empty_spot`` then says
    # that it was the spot, not the product missing. The store action matrix
    # counts the same visits.
    in_stock: bool | None = None
    empty_spot: bool = False
    price: float | None = None
    photo_url: str | None = None


@strawberry.type
class ShelfBeforeAfterStore:
    store_key: str
    store_name: str
    chain: str
    state: str
    visit_count: int = 0
    first_date: str = ""
    latest_date: str = ""
    first_facings: int | None = None
    latest_facings: int | None = None
    facings_delta: int | None = None
    before_photo_url: str | None = None
    after_photo_url: str | None = None
    before_photo_date: str | None = None
    after_photo_date: str | None = None
    timeline: list[ShelfVisitSnapshot] = strawberry.field(default_factory=list)


@strawberry.type
class WeeklySalesPoint:
    week_start: str
    demos_count: int = 0
    consumers_sampled: int = 0
    units_sold: int = 0
    avg_units_per_demo: float | None = None
    conversion_pct: float | None = None


@strawberry.type
class ShelfPlacementRow:
    level: str
    label: str
    visits: int = 0
    units_sold: int = 0
    avg_units_per_demo: float | None = None
    conversion_pct: float | None = None
    lift_vs_aisle_pct: float | None = None


@strawberry.type
class PromoTagLiftSummary:
    promo_visits: int = 0
    promo_avg_units: float | None = None
    promo_conversion_pct: float | None = None
    regular_visits: int = 0
    regular_avg_units: float | None = None
    regular_conversion_pct: float | None = None
    units_multiplier: float | None = None
    conversion_delta_pts: float | None = None


@strawberry.type
class AdjacentCompetitorRow:
    brand: str
    sightings: int = 0
    share_pct: float = 0.0


@strawberry.type
class ShelfPlacementLiftResult:
    audited_visits: int = 0
    aisle_avg_units: float | None = None
    secondary_display_multiplier: float | None = None
    placements: list[ShelfPlacementRow] = strawberry.field(default_factory=list)
    promo_tag: PromoTagLiftSummary = strawberry.field(
        default_factory=PromoTagLiftSummary
    )
    adjacent_competitors: list[AdjacentCompetitorRow] = strawberry.field(
        default_factory=list
    )


@strawberry.type
class PriceElasticityTierRow:
    tier_key: str
    label: str
    visits: int = 0
    min_price: float | None = None
    max_price: float | None = None
    avg_price: float | None = None
    units_sold: int = 0
    avg_units_per_demo: float | None = None
    conversion_pct: float | None = None
    volume_multiplier: float | None = None


@strawberry.type
class PriceElasticityResult:
    reference_price: float | None = None
    reference_source: str = "none"
    total_priced_visits: int = 0
    optimal_tier_label: str | None = None
    promo_vs_premium_multiplier: float | None = None
    tiers: list[PriceElasticityTierRow] = strawberry.field(default_factory=list)


@strawberry.type
class PosHaloCurvePoint:
    offset_weeks: int
    label: str
    store_weeks: int = 0
    avg_register_units: float | None = None
    avg_baseline_units: float | None = None
    lift_pct: float | None = None


@strawberry.type
class PosHaloCurveResult:
    matched_stores: int = 0
    pre_demo_avg_units: float | None = None
    demo_week_avg_units: float | None = None
    post_demo_avg_units: float | None = None
    during_demo_lift_pct: float | None = None
    post_demo_halo_pct: float | None = None
    points: list[PosHaloCurvePoint] = strawberry.field(default_factory=list)


@strawberry.type
class VisionIssueCounts:
    blurry: int = 0
    dark: int = 0
    overexposed: int = 0
    obstructed: int = 0
    low_resolution: int = 0


@strawberry.type
class VisionSettingLiftRow:
    setting: str
    label: str
    photo_count: int = 0
    demos_count: int = 0
    units_sold: int = 0
    avg_units_per_demo: float | None = None
    conversion_pct: float | None = None


@strawberry.type
class VisionCrowdBucketRow:
    bucket: str
    label: str
    photo_count: int = 0
    demos_count: int = 0
    avg_units_per_demo: float | None = None
    conversion_pct: float | None = None


@strawberry.type
class VisionTelemetry:
    tagged_photo_count: int = 0
    avg_quality_score: float | None = None
    issue_counts: VisionIssueCounts = strawberry.field(
        default_factory=VisionIssueCounts
    )
    setting_lift: list[VisionSettingLiftRow] = strawberry.field(default_factory=list)
    crowd_size_breakdown: list[VisionCrowdBucketRow] = strawberry.field(
        default_factory=list
    )
    sku_visual_match_rate_pct: float | None = None
    sku_matched_recaps: int = 0
    sku_evaluated_recaps: int = 0


@strawberry.type
class ProgramDashboardInsightsResult:
    start_date: str | None = None
    end_date: str | None = None
    msrp_dispersion: MsrpDispersionResult = strawberry.field(
        default_factory=MsrpDispersionResult
    )
    funnel: TrialToSaleFunnel = strawberry.field(default_factory=TrialToSaleFunnel)
    sku_quadrant: SkuQuadrantResult = strawberry.field(
        default_factory=SkuQuadrantResult
    )
    store_action_matrix: StoreActionMatrixResult = strawberry.field(
        default_factory=StoreActionMatrixResult
    )
    shelf_before_after: list[ShelfBeforeAfterStore] = strawberry.field(
        default_factory=list
    )
    weekly_units: list[WeeklySalesPoint] = strawberry.field(default_factory=list)
    shelf_placement_lift: ShelfPlacementLiftResult = strawberry.field(
        default_factory=ShelfPlacementLiftResult
    )
    price_elasticity: PriceElasticityResult = strawberry.field(
        default_factory=PriceElasticityResult
    )
    pos_halo_curve: PosHaloCurveResult = strawberry.field(
        default_factory=PosHaloCurveResult
    )
    vision_telemetry: VisionTelemetry | None = None


def _hydrate_result(data: dict[str, Any]) -> ProgramDashboardInsightsResult:
    msrp = data["msrp_dispersion"]
    quad = data["sku_quadrant"]
    mat = data["store_action_matrix"]
    spl = data.get("shelf_placement_lift") or {}
    pel = data.get("price_elasticity") or {}
    pos = data.get("pos_halo_curve") or {}
    promo_raw = spl.get("promo_tag") or {}
    return ProgramDashboardInsightsResult(
        start_date=data["start_date"],
        end_date=data["end_date"],
        msrp_dispersion=MsrpDispersionResult(
            target_msrp=msrp["target_msrp"],
            overall_median_price=msrp["overall_median_price"],
            total_observations=msrp["total_observations"],
            total_missing_price_tags=msrp["total_missing_price_tags"],
            chains=[MsrpDispersionChainRow(**r) for r in msrp["chains"]],
        ),
        funnel=TrialToSaleFunnel(
            **{
                k: v
                for k, v in data["funnel"].items()
                if k != "top_ntb_retailers"
            },
            top_ntb_retailers=[
                NtbRetailerShareRow(**r)
                for r in (data["funnel"].get("top_ntb_retailers") or [])
            ],
        ),
        sku_quadrant=SkuQuadrantResult(
            median_samples=quad["median_samples"],
            median_conversion_pct=quad["median_conversion_pct"],
            items=[
                SkuQuadrantItem(
                    product_id=strawberry.ID(str(i["product_id"])),
                    product_name=i["product_name"],
                    category=i["category"],
                    demos_count=i["demos_count"],
                    samples_count=i["samples_count"],
                    units_sold=i["units_sold"],
                    conversion_pct=i["conversion_pct"],
                    first_time_pct=i.get("first_time_pct"),
                    quadrant=i["quadrant"],
                )
                for i in quad["items"]
            ],
        ),
        store_action_matrix=StoreActionMatrixResult(
            median_conversion_pct=mat["median_conversion_pct"],
            total_stores=mat["total_stores"],
            scale_count=mat["scale_count"],
            restock_count=mat["restock_count"],
            fix_placement_count=mat["fix_placement_count"],
            deprioritize_count=mat["deprioritize_count"],
            needs_data_count=mat["needs_data_count"],
            rows=[StoreActionMatrixRow(**r) for r in mat["rows"]],
        ),
        shelf_before_after=[
            ShelfBeforeAfterStore(
                store_key=s["store_key"],
                store_name=s["store_name"],
                chain=s["chain"],
                state=s["state"],
                visit_count=s["visit_count"],
                first_date=s["first_date"],
                latest_date=s["latest_date"],
                first_facings=s["first_facings"],
                latest_facings=s["latest_facings"],
                facings_delta=s["facings_delta"],
                before_photo_url=s["before_photo_url"],
                after_photo_url=s["after_photo_url"],
                before_photo_date=s["before_photo_date"],
                after_photo_date=s["after_photo_date"],
                timeline=[
                    ShelfVisitSnapshot(
                        recap_id=strawberry.ID(str(t["recap_id"])),
                        visit_date=t["visit_date"],
                        facings=t["facings"],
                        in_stock=t["in_stock"],
                        empty_spot=t.get("empty_spot", False),
                        price=t["price"],
                        photo_url=t["photo_url"],
                    )
                    for t in s["timeline"]
                ],
            )
            for s in data["shelf_before_after"]
        ],
        weekly_units=[
            WeeklySalesPoint(**w) for w in (data.get("weekly_units") or [])
        ],
        shelf_placement_lift=ShelfPlacementLiftResult(
            audited_visits=spl.get("audited_visits", 0),
            aisle_avg_units=spl.get("aisle_avg_units"),
            secondary_display_multiplier=spl.get("secondary_display_multiplier"),
            placements=[
                ShelfPlacementRow(**p) for p in (spl.get("placements") or [])
            ],
            promo_tag=PromoTagLiftSummary(**promo_raw) if promo_raw else PromoTagLiftSummary(),
            adjacent_competitors=[
                AdjacentCompetitorRow(**c)
                for c in (spl.get("adjacent_competitors") or [])
            ],
        ),
        price_elasticity=PriceElasticityResult(
            reference_price=pel.get("reference_price"),
            reference_source=pel.get("reference_source", "none"),
            total_priced_visits=pel.get("total_priced_visits", 0),
            optimal_tier_label=pel.get("optimal_tier_label"),
            promo_vs_premium_multiplier=pel.get("promo_vs_premium_multiplier"),
            tiers=[
                PriceElasticityTierRow(**t) for t in (pel.get("tiers") or [])
            ],
        ),
        pos_halo_curve=PosHaloCurveResult(
            matched_stores=pos.get("matched_stores", 0),
            pre_demo_avg_units=pos.get("pre_demo_avg_units"),
            demo_week_avg_units=pos.get("demo_week_avg_units"),
            post_demo_avg_units=pos.get("post_demo_avg_units"),
            during_demo_lift_pct=pos.get("during_demo_lift_pct"),
            post_demo_halo_pct=pos.get("post_demo_halo_pct"),
            points=[
                PosHaloCurvePoint(**pt) for pt in (pos.get("points") or [])
            ],
        ),
        vision_telemetry=_hydrate_vision_telemetry(data.get("vision_telemetry")),
    )


def _hydrate_vision_telemetry(raw: dict[str, Any] | None) -> VisionTelemetry | None:
    if not isinstance(raw, dict):
        return None
    issues_raw = raw.get("issue_counts") or {}
    return VisionTelemetry(
        tagged_photo_count=int(raw.get("tagged_photo_count") or 0),
        avg_quality_score=raw.get("avg_quality_score"),
        issue_counts=VisionIssueCounts(
            blurry=int(issues_raw.get("blurry") or 0),
            dark=int(issues_raw.get("dark") or 0),
            overexposed=int(issues_raw.get("overexposed") or 0),
            obstructed=int(issues_raw.get("obstructed") or 0),
            low_resolution=int(issues_raw.get("low_resolution") or 0),
        ),
        setting_lift=[
            VisionSettingLiftRow(**row) for row in (raw.get("setting_lift") or [])
        ],
        crowd_size_breakdown=[
            VisionCrowdBucketRow(**row)
            for row in (raw.get("crowd_size_breakdown") or [])
        ],
        sku_visual_match_rate_pct=raw.get("sku_visual_match_rate_pct"),
        sku_matched_recaps=int(raw.get("sku_matched_recaps") or 0),
        sku_evaluated_recaps=int(raw.get("sku_evaluated_recaps") or 0),
    )


@strawberry.type
class ProgramDashboardInsightsQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_program_dashboard_insights(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ProgramDashboardInsightsResult | None:
        """Retailer MSRP dispersion, trial-to-sale funnel & SKU quadrant,
        store action matrix, and repeat-visit before/after shelf progress."""
        from recaps.explain_schema import _scope

        target, staff = await _scope(info, tenant_id)
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)
        clean_states = sorted(
            {s.strip().upper() for s in (states or []) if s and s.strip()}
        )
        clean_chains = sorted(
            {c.strip().casefold() for c in (chains or []) if c and c.strip()}
        )
        req = getattr(info.context, "request", None)
        user = getattr(req, "user", None)

        def _build() -> ProgramDashboardInsightsResult:
            from events.distributor_scope import user_distributor_ids
            from recaps.data_portability import is_provider_agency_only_user

            dids = (
                None
                if staff
                else (user_distributor_ids(user, target) if user is not None else None)
            )
            hide_spend = bool(dids) or (
                False
                if staff
                else (
                    is_provider_agency_only_user(user, target)
                    if user is not None
                    else False
                )
            )
            cache_params: dict[str, Any] = {
                "start": start_d.isoformat() if start_d else None,
                "end": end_d.isoformat() if end_d else None,
                "states": clean_states,
                "chains": clean_chains,
                "every_recap": bool(staff),
            }
            if dids:
                cache_params["dist"] = sorted({int(d) for d in dids})
            if hide_spend:
                cache_params["hide_spend"] = True
            extra_kw: dict[str, Any] = {}
            if dids:
                extra_kw["distributor_ids"] = dids
            if hide_spend:
                extra_kw["hide_spend"] = True
            data = cached_tenant_report(
                # v4: adds the funnel's conversion_base.
                "tenant_program_dashboard_insights_v4",
                target,
                cache_params,
                lambda: compute_program_dashboard_insights(
                    target,
                    start_d,
                    end_d,
                    states=states,
                    chains=chains,
                    every_recap=bool(staff),
                    **extra_kw,
                ),
                deepcopy_result=False,
                ttl=REPORT_CACHE_TTL_SECONDS,
                domain="all",
            )
            return _hydrate_result(data)

        try:
            return await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception(
                "tenantProgramDashboardInsights failed tenant=%s", target
            )
            return None
