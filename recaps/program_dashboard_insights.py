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

from datetime import date
import logging
from statistics import median
from typing import Any

from asgiref.sync import sync_to_async
import strawberry

from recaps.report_cache import REPORT_CACHE_TTL_SECONDS, cached_tenant_report
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

MAX_PRICE_SANITY = 500.0
MAX_MATRIX_ROWS = 48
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
    """Classify SKUs into 2x2 performance quadrants by sample reach x conversion."""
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


def build_store_action_matrix(store_buckets: list[dict[str, Any]]) -> dict[str, Any]:
    """Bucket stores by Shelf Readiness x Demo Conversion into 4 action cohorts."""
    eligible = [b for b in store_buckets if int(b.get("visits_count") or 0) > 0]
    if not eligible:
        return {
            "median_conversion_pct": None,
            "total_stores": 0,
            "scale_count": 0,
            "restock_count": 0,
            "fix_placement_count": 0,
            "deprioritize_count": 0,
            "rows": [],
        }

    convs = [
        float(b["conversion_pct"])
        for b in eligible
        if b.get("conversion_pct") is not None
    ]
    med_conv = _round1(median(convs)) if convs else None

    counts = {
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

        if audited > 0:
            shelf_ready = in_stock is not None and in_stock >= 80.0 and oos == 0
            if high_conv and shelf_ready:
                bucket = "scale_rebook"
                reason = "High conversion and consistent shelf stock — top rebook candidate."
            elif high_conv and not shelf_ready:
                bucket = "restock_first"
                reason = (
                    f"Strong conversion ({conv:.0f}%), but shelf gaps spotted — confirm restock before rebooking."
                    if conv is not None
                    else "Strong conversion, but shelf gaps spotted — confirm restock before rebooking."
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
                reason = "Below-median conversion and repeated shelf gaps — pause until stock stabilizes."
        else:
            if high_conv:
                bucket = "scale_rebook"
                reason = "Above-median conversion; capture a shelf photo on the next visit."
            elif conv is not None:
                bucket = "fix_placement_price"
                reason = "Below-median conversion; audit shelf placement and price tag next visit."
            else:
                bucket = "fix_placement_price"
                reason = "Needs conversion and shelf-audit data to rank for rebooking."

        counts[bucket] += 1
        rows.append(
            {
                "store_key": str(b.get("store_key") or ""),
                "store_name": str(b.get("store_name") or "").strip(),
                "chain": str(b.get("chain") or "").strip(),
                "state": str(b.get("state") or "").strip().upper(),
                "visits_count": int(b.get("visits_count") or 0),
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


# ─── DB aggregation ──────────────────────────────────────────────────────────


def compute_program_dashboard_insights(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> dict[str, Any]:
    """Compute all 4 Program Dashboard Insights panels for a tenant & filter window."""
    from events.retailer_aliases import accepted_alias_map
    from pilot.models import CanonicalVisit
    from recaps.cohort_analytics import _banner_for_fact, _matches_territory
    from recaps.explain_facts import recap_facts
    from recaps.models import CustomRecapFile, ReceiptReading
    from recaps.photo_gallery import _image_url
    from recaps.shelf_check import (
        NO,
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        effective_answers,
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
    chains_low = [c.casefold() for c in clean_chains]

    aliases = accepted_alias_map(tenant_id)
    facts = recap_facts(tenant_id, start, end)

    filtered: list[tuple[dict[str, Any], str]] = []
    for fact in facts:
        banner = _banner_for_fact(fact, aliases)
        if not _matches_territory(
            fact, states_set=states_set, chains_low=chains_low, banner=banner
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
    chain_prices: dict[str, dict[str, Any]] = {}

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
        sb["visits_count"] += 1
        if fact.get("consumers") is not None:
            c_val = int(fact["consumers"])
            tot_consumers += c_val
            sb["consumers_sampled"] += c_val
        if fact.get("base"):
            u_val = int(fact.get("units") or 0)
            b_val = int(fact["base"])
            tot_units += u_val
            tot_conv_units += u_val
            tot_conv_base += b_val
            sb["units_sold"] += u_val
            sb["conv_units"] += u_val
            sb["conv_base"] += b_val
        elif fact.get("units") is not None:
            u_val = int(fact["units"])
            tot_units += u_val
            sb["units_sold"] += u_val

        if fact.get("kind") == "custom":
            custom_recap_meta[int(fact["id"])] = {
                "store_key": store_key,
                "chain": banner,
                "day": fact["day"].isoformat() if fact.get("day") else "",
            }

    # Shelf readings & shelf photos across filtered custom recaps.
    if custom_recap_meta:
        shelf_files = (
            CustomRecapFile.objects.filter(
                custom_recap_id__in=list(custom_recap_meta.keys()),
                file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
            )
            .filter(_image_q())
            .select_related("shelf_reading", "shelf_correction")
            .order_by("id")
        )
        by_recap_shelf: dict[int, list[tuple[dict[str, Any] | None, str | None]]] = {}
        for rf in shelf_files:
            ans = effective_answers(
                getattr(rf, "shelf_reading", None),
                getattr(rf, "shelf_correction", None),
            )
            url = _image_url(rf)
            if ans is not None or url:
                by_recap_shelf.setdefault(rf.custom_recap_id, []).append((ans, url))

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

            known_answers = [ans for ans, _ in entries if ans is not None]
            first_photo_url = next((url for _, url in entries if url), None)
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
                if ans.get("facings") is not None:
                    try:
                        recap_facings.append(int(ans["facings"]))
                    except (TypeError, ValueError):
                        pass

            in_stock_visit: bool | None = None
            if known_answers and sb is not None:
                visit = visit_answer(known_answers)
                sb["audited_visits"] += 1
                if visit["product_on_shelf"] == YES:
                    sb["in_stock_visits"] += 1
                    in_stock_visit = True
                elif visit["product_on_shelf"] == NO:
                    in_stock_visit = False
                if (
                    visit["product_on_shelf"] == NO
                    or visit["out_of_stock_gap"] == YES
                ):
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

    # Brand demo spend (client-visible canonical visits; never BA payroll).
    brand_spend_total = 0.0
    has_brand_spend = False
    if tot_visits > 0:
        cv_qs = CanonicalVisit.objects.filter(
            tenant_id=tenant_id,
            exclude_from_aggregates=False,
        ).exclude(status=CanonicalVisit.STATUS_CANCELLED)
        if start is not None:
            cv_qs = cv_qs.filter(visit_date__gte=start)
        if end is not None:
            cv_qs = cv_qs.filter(visit_date__lte=end)
        if clean_states:
            cv_qs = cv_qs.filter(state_code__in=clean_states)
        for cost, chain_lbl, store_lbl in cv_qs.values_list(
            "cached_supported_cost", "chain_label", "store_label"
        ):
            if cost is None or float(cost) <= 0:
                continue
            if chains_low:
                hay = f"{chain_lbl or ''} {store_lbl or ''}".casefold()
                if not any(ch in hay for ch in chains_low):
                    continue
            brand_spend_total += float(cost)
            has_brand_spend = True

    # SKU scorecard (fast cached path, zero LLM calls).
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
        if spend_out is not None and tot_consumers > 0
        else None
    )
    cost_per_unit = (
        _round2(spend_out / tot_units)
        if spend_out is not None and tot_units > 0
        else None
    )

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
            "samples_per_consumer": samples_per_consumer,
            "brand_spend": spend_out,
            "cost_per_trial": cost_per_trial,
            "cost_per_unit": cost_per_unit,
        },
        "sku_quadrant": build_sku_quadrant(sku_rows),
        "store_action_matrix": build_store_action_matrix(store_buckets_for_matrix),
        "shelf_before_after": build_shelf_before_after(store_timelines),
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
class TrialToSaleFunnel:
    visits_count: int = 0
    consumers_sampled: int = 0
    samples_poured: int = 0
    units_sold: int = 0
    conversion_pct: float | None = None
    samples_per_consumer: float | None = None
    brand_spend: float | None = None
    cost_per_trial: float | None = None
    cost_per_unit: float | None = None


@strawberry.type
class SkuQuadrantItem:
    product_id: strawberry.ID
    product_name: str
    category: str
    demos_count: int = 0
    samples_count: int = 0
    units_sold: int = 0
    conversion_pct: float | None = None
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
    rows: list[StoreActionMatrixRow] = strawberry.field(default_factory=list)


@strawberry.type
class ShelfVisitSnapshot:
    recap_id: strawberry.ID
    visit_date: str
    facings: int | None = None
    in_stock: bool | None = None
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


def _hydrate_result(data: dict[str, Any]) -> ProgramDashboardInsightsResult:
    msrp = data["msrp_dispersion"]
    quad = data["sku_quadrant"]
    mat = data["store_action_matrix"]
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
        funnel=TrialToSaleFunnel(**data["funnel"]),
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
                        price=t["price"],
                        photo_url=t["photo_url"],
                    )
                    for t in s["timeline"]
                ],
            )
            for s in data["shelf_before_after"]
        ],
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

        target, _staff = await _scope(info, tenant_id)
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)
        clean_states = sorted(
            {s.strip().upper() for s in (states or []) if s and s.strip()}
        )
        clean_chains = sorted(
            {c.strip().casefold() for c in (chains or []) if c and c.strip()}
        )

        def _build() -> ProgramDashboardInsightsResult:
            cache_params = {
                "start": start_d.isoformat() if start_d else None,
                "end": end_d.isoformat() if end_d else None,
                "states": clean_states,
                "chains": clean_chains,
            }
            data = cached_tenant_report(
                "tenant_program_dashboard_insights",
                target,
                cache_params,
                lambda: compute_program_dashboard_insights(
                    target,
                    start_d,
                    end_d,
                    states=states,
                    chains=chains,
                ),
                deepcopy_result=False,
                ttl=REPORT_CACHE_TTL_SECONDS,
            )
            return _hydrate_result(data)

        try:
            return await sync_to_async(_build, thread_sensitive=True)()
        except Exception:  # noqa: BLE001
            logger.exception(
                "tenantProgramDashboardInsights failed tenant=%s", target
            )
            return None
