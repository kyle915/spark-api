"""5 additional weekly BrandInsight detectors (zero DB migrations).

1. ``msrp_price_drift`` (alert, ``store:<key>``): shelf price drifting >= 8%
   from target MSRP (or brand median) across audited stores in the last 30d.
2. ``market_stock_runway`` (alert, ``market:<slug>``): market storage stock
   with upcoming scheduled demos and <= 2.0 weeks of estimated supply.
3. ``store_fatigue_rebook`` (recommendation, ``cadence:repeat_visits``):
   repeat-visit conversion drop at Visit #4+ or optimal rebook cadence.
4. ``sku_retailer_mismatch`` (recommendation, ``sku:<id>``): breakout SKU
   converting >= 1.25x brand SKU average at a lead retailer banner.
5. ``rebate_budget_cap`` (alert, ``rebate:<id>``): active consumer rebate
   campaign >= 80% through its budget cap.

Every number printed in ``Finding.template`` also appears in ``facts_text`` so
``recaps.explain_text.accept`` validates cleanly.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from decimal import Decimal

from brand_insights import detectors
from brand_insights.detectors import Finding

logger = logging.getLogger(__name__)

CODE_MSRP_PRICE_DRIFT = "msrp_price_drift"
CODE_MARKET_STOCK_RUNWAY = "market_stock_runway"
CODE_STORE_FATIGUE_REBOOK = "store_fatigue_rebook"
CODE_SKU_RETAILER_MISMATCH = "sku_retailer_mismatch"
CODE_REBATE_BUDGET_CAP = "rebate_budget_cap"

MSRP_DRIFT_MIN_PCT = 8.0
MSRP_DRIFT_MAX_FINDINGS = 3
RUNWAY_MAX_WEEKS = 2.0
RUNWAY_MAX_FINDINGS = 3
REBATE_WARN_PCT = 80.0


def _slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned[:60] or "market"


def detect_msrp_price_drift(
    tenant_id: int, today: date, week_start: date, week_end: date
) -> list[tuple[Finding, date, date]]:
    from recaps.shelf_voice_hub import build_shelf_voice_hub, classify_price_drift_pct
    from tenants.brand_kit import effective_target_msrp
    from tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        return []
    start = today - timedelta(days=30)
    hub = build_shelf_voice_hub(tenant_id, start, today)
    target = effective_target_msrp(tenant)
    raw_baseline = target if target is not None else hub.get("median_price")
    try:
        baseline = (
            float(raw_baseline)
            if raw_baseline is not None and str(raw_baseline).strip() != ""
            else 0.0
        )
    except (TypeError, ValueError):
        baseline = 0.0
    if baseline <= 0:
        return []

    drifts: list[tuple[float, dict]] = []
    for st in hub.get("stores") or []:
        latest = st.get("latest_price")
        if latest is None or str(latest).strip() == "":
            continue
        try:
            latest_f = float(latest)
        except (TypeError, ValueError):
            continue
        pct_diff = classify_price_drift_pct(latest_f, baseline)
        if pct_diff is None or abs(pct_diff) < MSRP_DRIFT_MIN_PCT:
            continue
        drifts.append((abs(pct_diff), {**st, "latest_price": latest_f, "drift_pct": pct_diff}))

    drifts.sort(key=lambda x: -x[0])
    out: list[tuple[Finding, date, date]] = []
    for idx, (_abs_pct, st) in enumerate(drifts[:MSRP_DRIFT_MAX_FINDINGS], start=1):
        store_label = str(
            st.get("store_name")
            or st.get("store_label")
            or st.get("retailer")
            or "Store"
        ).strip()
        store_key = str(st.get("store_key") or _slug(store_label))
        latest_price = float(st["latest_price"])
        drift_pct = round(float(st["drift_pct"]), 1)
        direction_word = "above" if drift_pct > 0 else "below"
        abs_drift = abs(drift_pct)
        baseline_label = "target MSRP" if target is not None else "brand median"
        template = (
            f"{store_label} was audited at ${latest_price:.2f}, {abs_drift:.1f}% "
            f"{direction_word} {baseline_label} (${baseline:.2f})."
        )
        facts_text = (
            f"Store: {store_label}\n"
            f"Audited shelf price: ${latest_price:.2f}\n"
            f"Baseline ({baseline_label}): ${baseline:.2f}\n"
            f"Drift: {abs_drift:.1f}% {direction_word}"
        )
        finding = Finding(
            kind=detectors.KIND_ALERT,
            code=CODE_MSRP_PRICE_DRIFT,
            scope_key=f"store:{store_key}",
            subject=store_label,
            rank=idx,
            template=template,
            facts_text=facts_text,
            facts={
                "store_label": store_label,
                "latest_price": latest_price,
                "baseline_price": round(float(baseline), 2),
                "drift_pct": drift_pct,
                "direction": direction_word,
            },
            directions={"price": "up" if drift_pct > 0 else "down"},
        )
        out.append((finding, week_start, week_end))
    return out


def detect_market_stock_runway(
    tenant_id: int, today: date, week_start: date, week_end: date
) -> list[tuple[Finding, date, date]]:
    from inventory.models import StorageStockItem
    from inventory.service import compute_stock_runway
    from tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        return []
    items = list(
        StorageStockItem.objects.filter(tenant_id=tenant_id)
        .select_related("product")
        .order_by("market", "sku_label")
    )
    if not items:
        return []
    runway = compute_stock_runway(tenant, items, today=today)
    at_risk: list[tuple[float, StorageStockItem, dict]] = []
    for item in items:
        rw = runway.get(item.id) or {}
        upcoming = int(rw.get("upcoming_demos_in_market") or 0)
        wks = rw.get("estimated_weeks_of_supply")
        if upcoming > 0 and wks is not None and float(wks) <= RUNWAY_MAX_WEEKS:
            at_risk.append((float(wks), item, rw))
    at_risk.sort(key=lambda x: x[0])

    out: list[tuple[Finding, date, date]] = []
    for idx, (wks, item, rw) in enumerate(at_risk[:RUNWAY_MAX_FINDINGS], start=1):
        upcoming = int(rw.get("upcoming_demos_in_market") or 0)
        needed = round(float(rw.get("estimated_cases_needed") or 0), 1)
        wks_r = round(wks, 1)
        runout = rw.get("projected_runout_date") or ""
        subject = f"{item.market} — {item.sku_label}"
        runout_clause = f" (est. runout {runout})" if runout else ""
        template = (
            f"{item.market} has {item.quantity_on_hand} {item.unit_type} of "
            f"{item.sku_label} left (~{wks_r:.1f} weeks of supply) for "
            f"{upcoming} upcoming demos needing ~{needed:.1f} cases{runout_clause}."
        )
        facts_text = (
            f"Market: {item.market}\n"
            f"SKU: {item.sku_label}\n"
            f"On hand: {item.quantity_on_hand} {item.unit_type}\n"
            f"Upcoming demos (60d): {upcoming}\n"
            f"Estimated cases needed: {needed:.1f}\n"
            f"Estimated weeks of supply: {wks_r:.1f}\n"
            f"Projected runout: {runout}"
        )
        finding = Finding(
            kind=detectors.KIND_ALERT,
            code=CODE_MARKET_STOCK_RUNWAY,
            scope_key=f"market:{_slug(item.market)}:{item.id}",
            subject=subject[:200],
            rank=idx,
            template=template,
            facts_text=facts_text,
            facts={
                "market": item.market,
                "sku_label": item.sku_label,
                "quantity_on_hand": item.quantity_on_hand,
                "upcoming_demos": upcoming,
                "estimated_cases_needed": needed,
                "estimated_weeks_of_supply": wks_r,
                "projected_runout_date": runout,
            },
            directions={"supply": "down"},
        )
        out.append((finding, week_start, week_end))
    return out


def detect_store_fatigue_rebook(
    tenant_id: int, today: date, rec_start: date, rec_end: date
) -> list[tuple[Finding, date, date]]:
    from recaps.cohort_analytics import build_repeat_visit_curve

    start = today - timedelta(days=180)
    curve = build_repeat_visit_curve(tenant_id, start, today)
    ordinals = {
        str(row.get("key") or row.get("bucket")): row
        for row in (curve.get("by_visit_ordinal") or [])
        if isinstance(row, dict) and (row.get("key") or row.get("bucket"))
    }
    v1 = ordinals.get("visit_1")
    v4 = ordinals.get("visit_4_plus") or ordinals.get("visit_3")
    if not v1 or not v4:
        return []
    if int(v1.get("visits") or 0) < 5 or int(v4.get("visits") or 0) < 3:
        return []
    c1 = v1.get("conversion_pct")
    c4 = v4.get("conversion_pct")
    if c1 is None or c4 is None or float(c1) <= 0:
        return []

    c1_f = round(float(c1), 1)
    c4_f = round(float(c4), 1)
    v4_label = "4th+ visits" if ordinals.get("visit_4_plus") else "3rd visits"
    v4_count = int(v4.get("visits") or 0)
    v1_count = int(v1.get("visits") or 0)
    rec_cadence = str(curve.get("recommended_cadence") or "").strip().rstrip(".")

    def _cadence_suffix(prefix: str) -> str:
        if not rec_cadence:
            return ""
        if rec_cadence.lower().startswith("best rebook cadence:"):
            return f" {rec_cadence}."
        return f" {prefix}: {rec_cadence}."

    if c4_f <= c1_f * 0.85:
        drop_pts = round(c1_f - c4_f, 1)
        cadence_clause = _cadence_suffix("Best repeat cadence so far")
        template = (
            f"Repeat-store conversion cools from {c1_f:.1f}% on Visit 1 ({v1_count} demos) "
            f"to {c4_f:.1f}% on {v4_label} ({v4_count} demos, -{drop_pts:.1f} pts) — rotate "
            f"fatigued doors before rebooking.{cadence_clause}"
        )
        facts_text = (
            f"Visit 1 conversion: {c1_f:.1f}% across {v1_count} demos\n"
            f"{v4_label} conversion: {c4_f:.1f}% across {v4_count} demos\n"
            f"Drop: {drop_pts:.1f} percentage points\n"
            f"Recommended cadence: {rec_cadence}"
        )
        finding = Finding(
            kind=detectors.KIND_RECOMMENDATION,
            code=CODE_STORE_FATIGUE_REBOOK,
            scope_key="cadence:repeat_visits",
            subject="Repeat-Visit Cadence & Fatigue",
            rank=1,
            template=template,
            facts_text=facts_text,
            facts={
                "visit_1_conversion_pct": c1_f,
                "later_conversion_pct": c4_f,
                "drop_pts": drop_pts,
                "recommended_cadence": rec_cadence,
            },
            directions={"conversion": "down"},
        )
        return [(finding, rec_start, rec_end)]

    if c4_f >= c1_f * 1.15:
        lift_pts = round(c4_f - c1_f, 1)
        cadence_clause = _cadence_suffix("Sweet spot cadence")
        template = (
            f"Repeat visits compound strongly: conversion climbs from {c1_f:.1f}% on Visit 1 "
            f"({v1_count} demos) to {c4_f:.1f}% on {v4_label} ({v4_count} demos, +{lift_pts:.1f} pts).{cadence_clause}"
        )
        facts_text = (
            f"Visit 1 conversion: {c1_f:.1f}% across {v1_count} demos\n"
            f"{v4_label} conversion: {c4_f:.1f}% across {v4_count} demos\n"
            f"Lift: {lift_pts:.1f} percentage points\n"
            f"Recommended cadence: {rec_cadence}"
        )
        finding = Finding(
            kind=detectors.KIND_RECOMMENDATION,
            code=CODE_STORE_FATIGUE_REBOOK,
            scope_key="cadence:repeat_visits",
            subject="Optimal Repeat-Visit Window",
            rank=1,
            template=template,
            facts_text=facts_text,
            facts={
                "visit_1_conversion_pct": c1_f,
                "later_conversion_pct": c4_f,
                "lift_pts": lift_pts,
                "recommended_cadence": rec_cadence,
            },
            directions={"conversion": "up"},
        )
        return [(finding, rec_start, rec_end)]
    return []


def detect_sku_retailer_mismatch(
    tenant_id: int, today: date, rec_start: date, rec_end: date
) -> list[tuple[Finding, date, date]]:
    from recaps.sku_scorecard import _compute_scorecard_sync
    from tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        return []
    start = today - timedelta(days=90)
    sc = _compute_scorecard_sync(
        tenant_id=tenant_id,
        tenant_name=tenant.name or "",
        start_d=start,
        end_d=today,
        states=None,
        chains=None,
        product_ids=None,
        limit=25,
        skip_ai_themes=True,
    )
    items = [
        it
        for it in (sc.items or [])
        if it.demos_count >= 3 and it.conversion_pct is not None and it.top_retailers
    ]
    if len(items) < 2:
        return []
    avg_conv = sum(float(it.conversion_pct or 0.0) for it in items) / len(items)
    if avg_conv <= 0:
        return []

    best = max(items, key=lambda it: float(it.conversion_pct or 0.0))
    best_conv = round(float(best.conversion_pct or 0.0), 1)
    avg_conv_r = round(avg_conv, 1)
    if best_conv < avg_conv_r * 1.25:
        return []

    lead_banner = best.top_retailers[0]
    if isinstance(lead_banner, str):
        lead_name = lead_banner.strip() or "top retailer"
    elif isinstance(lead_banner, dict):
        lead_name = (
            str(lead_banner.get("retailer_name") or lead_banner.get("name") or "").strip()
            or "top retailer"
        )
    else:
        lead_name = (
            str(
                getattr(lead_banner, "retailer_name", "")
                or getattr(lead_banner, "name", "")
                or ""
            ).strip()
            or "top retailer"
        )
    template = (
        f"{best.product_name} is a breakout SKU at {best_conv:.1f}% conversion across "
        f"{best.demos_count} demos (vs. {avg_conv_r:.1f}% brand SKU avg), led by {lead_name} — "
        f"expand it into under-indexed banners."
    )
    facts_text = (
        f"SKU: {best.product_name}\n"
        f"SKU conversion: {best_conv:.1f}% across {best.demos_count} demos\n"
        f"Brand SKU average conversion: {avg_conv_r:.1f}%\n"
        f"Lead banner: {lead_name}"
    )
    finding = Finding(
        kind=detectors.KIND_RECOMMENDATION,
        code=CODE_SKU_RETAILER_MISMATCH,
        scope_key=f"sku:{best.product_id}",
        subject=f"{best.product_name} @ {lead_name}"[:200],
        rank=1,
        template=template,
        facts_text=facts_text,
        facts={
            "product_id": best.product_id,
            "product_name": best.product_name,
            "conversion_pct": best_conv,
            "brand_avg_conversion_pct": avg_conv_r,
            "demos_count": best.demos_count,
            "lead_banner": lead_name,
        },
        directions={"conversion": "up"},
    )
    return [(finding, rec_start, rec_end)]


def detect_rebate_budget_cap(
    tenant_id: int, today: date, week_start: date, week_end: date
) -> list[tuple[Finding, date, date]]:
    from django.db.models import Q, Sum
    from receipts.models import ReceiptCampaign

    campaigns = list(
        ReceiptCampaign.objects.filter(
            tenant_id=tenant_id,
            is_active=True,
            deleted_at__isnull=True,
            budget_cap__isnull=False,
            budget_cap__gt=Decimal("0"),
        ).annotate(
            paid_sum=Sum(
                "receipts__reward_amount",
                filter=Q(receipts__paid_at__isnull=False),
            ),
            committed_sum=Sum(
                "receipts__reward_amount",
                filter=Q(receipts__status="validated", receipts__paid_at__isnull=True),
            ),
        )
    )
    out: list[tuple[Finding, date, date]] = []
    for idx, camp in enumerate(campaigns, start=1):
        cap = float(camp.budget_cap or 0)
        if cap <= 0:
            continue
        spent = float(camp.paid_sum or 0) + float(camp.committed_sum or 0)
        burn_pct = round((spent / cap) * 100.0, 1)
        if burn_pct < REBATE_WARN_PCT:
            continue
        state_word = "reached its cap" if burn_pct >= 100.0 else "nearing its cap"
        template = (
            f"Rebate campaign {camp.name} is {state_word}: ${spent:,.2f} of "
            f"${cap:,.2f} committed/paid ({burn_pct:.1f}%)."
        )
        facts_text = (
            f"Campaign: {camp.name}\n"
            f"Spent + committed: ${spent:,.2f}\n"
            f"Budget cap: ${cap:,.2f}\n"
            f"Utilization: {burn_pct:.1f}%"
        )
        finding = Finding(
            kind=detectors.KIND_ALERT,
            code=CODE_REBATE_BUDGET_CAP,
            scope_key=f"rebate:{camp.id}",
            subject=f"Rebate Cap · {camp.name}"[:200],
            rank=idx,
            template=template,
            facts_text=facts_text,
            facts={
                "campaign_id": camp.id,
                "campaign_name": camp.name,
                "spent_usd": round(spent, 2),
                "budget_cap_usd": round(cap, 2),
                "burn_pct": burn_pct,
            },
            directions={"spend": "up"},
        )
        out.append((finding, week_start, week_end))
    return out


def run_weekly_intelligence_detectors(
    tenant_id: int,
    today: date,
    rec_period: tuple[date, date],
    alert_period: tuple[date, date],
) -> list[tuple[Finding, date, date]]:
    """Run all 5 fail-isolated weekly intelligence detectors for ``tenant_id``."""
    rec_start, rec_end = rec_period
    week_start, week_end = alert_period
    out: list[tuple[Finding, date, date]] = []
    for name, fn in (
        ("msrp_price_drift", lambda: detect_msrp_price_drift(tenant_id, today, week_start, week_end)),
        ("market_stock_runway", lambda: detect_market_stock_runway(tenant_id, today, week_start, week_end)),
        ("store_fatigue_rebook", lambda: detect_store_fatigue_rebook(tenant_id, today, rec_start, rec_end)),
        ("sku_retailer_mismatch", lambda: detect_sku_retailer_mismatch(tenant_id, today, rec_start, rec_end)),
        ("rebate_budget_cap", lambda: detect_rebate_budget_cap(tenant_id, today, week_start, week_end)),
    ):
        try:
            out.extend(fn())
        except Exception:  # noqa: BLE001
            logger.exception("weekly detector %s failed tenant=%s", name, tenant_id)
    return out
