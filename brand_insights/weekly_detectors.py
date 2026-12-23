"""6 additional weekly BrandInsight detectors (zero DB migrations).

1. ``msrp_price_drift`` (alert, ``store:<key>``): shelf price drifting >= 8%
   from target MSRP (or brand median) across audited stores in the last 30d.
2. ``market_stock_runway`` (alert, ``market:<slug>``): market storage stock
   with upcoming scheduled demos and <= 2.0 weeks of estimated supply.
3. ``store_fatigue_rebook`` (recommendation, ``cadence:repeat_visits``):
   conversion on the fourth visit or later against the first one.
4. ``sku_retailer_mismatch`` (recommendation, ``sku:<id>``): a product
   converting >= 1.25x the average of the brand's products.
5. ``rebate_budget_cap`` (alert, ``rebate:<id>``): active consumer rebate
   campaign >= 80% through its budget cap (also fires throttled webhook).
6. ``goal_plan_off_pace`` (alert, ``plan:<id>`` / ``goal:<year>:<metric>``):
   active ActivationPlan or annual TenantGoal lagging elapsed window by >= 20 pts.

Every number printed in ``Finding.template`` also appears in ``facts_text`` so
``recaps.explain_text.accept`` validates cleanly.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from brand_insights import detectors
from brand_insights.detectors import Finding
from recaps.explain_text import plural

logger = logging.getLogger(__name__)

CODE_MSRP_PRICE_DRIFT = "msrp_price_drift"
CODE_MARKET_STOCK_RUNWAY = "market_stock_runway"
CODE_STORE_FATIGUE_REBOOK = "store_fatigue_rebook"
CODE_SKU_RETAILER_MISMATCH = "sku_retailer_mismatch"
CODE_REBATE_BUDGET_CAP = "rebate_budget_cap"
CODE_GOAL_PLAN_OFF_PACE = "goal_plan_off_pace"

MSRP_DRIFT_MIN_PCT = 8.0
MSRP_DRIFT_MAX_FINDINGS = 3
RUNWAY_MAX_WEEKS = 2.0
RUNWAY_MAX_FINDINGS = 3
REBATE_WARN_PCT = 80.0
REBATE_WEBHOOK_THROTTLE_SECONDS = 86400
PLAN_MIN_ELAPSED_PCT = 35.0
PLAN_OFF_PACE_GAP_PTS = 20.0
GOAL_PLAN_MAX_FINDINGS = 3
SKU_MIN_DEMOS = 3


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
        baseline_label = (
            "your target price" if target is not None else "the middle price across your stores"
        )
        template = (
            f"The shelf price at {store_label} was ${latest_price:.2f}, {abs_drift:.1f}% "
            f"{direction_word} {baseline_label} (${baseline:.2f}). "
            f"Ask the store to check it."
        )
        facts_text = (
            f"Store: {store_label}\n"
            f"Shelf price seen: ${latest_price:.2f}\n"
            f"Compared with {baseline_label}: ${baseline:.2f}\n"
            f"Difference: {abs_drift:.1f}% {direction_word}"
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
        runs_out = date.fromisoformat(runout).strftime("%b %-d") if runout else ""
        by_when = f" before {runs_out}, when it is due to run out" if runs_out else ""
        template = (
            f"{item.market} has {item.quantity_on_hand} {item.unit_type} of "
            f"{item.sku_label} left, about {wks_r:.1f} weeks of supply. "
            f"{plural(upcoming, 'demo')} coming up there will need about "
            f"{needed:.1f} cases. Send more{by_when}."
        )
        facts_text = (
            f"Market: {item.market}\n"
            f"Product: {item.sku_label}\n"
            f"On hand: {item.quantity_on_hand} {item.unit_type}\n"
            f"Upcoming demos (60d): {upcoming}\n"
            f"Estimated cases needed: {needed:.1f}\n"
            f"Estimated weeks of supply: {wks_r:.1f}\n"
            f"Due to run out: {runs_out}"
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


def _store_and_town(store: dict) -> str:
    """The store's name, with its town when the name does not say it."""
    name = str(store.get("store_name") or "").strip()
    city = str(store.get("city") or "").strip()
    if not city or city.casefold() in name.casefold():
        return name
    return f"{name} — {', '.join(p for p in (city, store.get('state')) if p)}"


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
    later = "the fourth visit or later" if ordinals.get("visit_4_plus") else "the third visit"
    v4_count = int(v4.get("visits") or 0)
    v1_count = int(v1.get("visits") or 0)
    when = str(curve.get("recommended_cadence") or "").strip()
    rates = (
        f"First visit conversion: {c1_f:.1f}% across {v1_count} demos\n"
        f"Conversion on {later}: {c4_f:.1f}% across {v4_count} demos\n"
    )

    if c4_f <= c1_f * 0.85:
        drop_pts = round(c1_f - c4_f, 1)
        store = next(
            (
                f
                for f in curve.get("fatigued_stores") or []
                if (f.get("conversion_drop_pp") or 0) > 0
            ),
            None,
        )
        if store:
            name = _store_and_town(store)
            early = f"{float(store['early_conversion_pct']):.1f}%"
            recent = f"{float(store['recent_conversion_pct']):.1f}%"
            action = (
                f"{name} fell the most, from {early} on its first two visits to "
                f"{recent} on its last two: book other stores before it."
            )
            store_fact = (
                f"Store that fell the most: {name}, from {early} on its first two "
                f"visits to {recent} on its last two\n"
            )
        else:
            action = "Book stores you have not been to before going back."
            store_fact = ""
        template = (
            f"Repeat visits convert less: {c4_f:.1f}% on {later} ({v4_count} demos), "
            f"against {c1_f:.1f}% on the first ({v1_count} demos). {action} {when}"
        ).strip()
        facts_text = (
            f"{rates}Drop: {drop_pts:.1f} percentage points\n{store_fact}"
            f"When to go back: {when}"
        )
        finding = Finding(
            kind=detectors.KIND_RECOMMENDATION,
            code=CODE_STORE_FATIGUE_REBOOK,
            scope_key="cadence:repeat_visits",
            subject="Repeat visits",
            rank=1,
            template=template,
            facts_text=facts_text,
            facts={
                "visit_1_conversion_pct": c1_f,
                "later_conversion_pct": c4_f,
                "drop_pts": drop_pts,
                "recommended_cadence": when,
            },
            directions={"conversion": "down"},
        )
        return [(finding, rec_start, rec_end)]

    if c4_f >= c1_f * 1.15:
        lift_pts = round(c4_f - c1_f, 1)
        store = next(
            (
                w
                for w in curve.get("one_visit_winners") or []
                if w.get("conversion_pct") is not None
            ),
            None,
        )
        if store:
            name = _store_and_town(store)
            once = f"{float(store['conversion_pct']):.1f}%"
            action = f"{name} has had one visit, at {once} conversion: book it again."
            store_fact = f"Best store with one visit so far: {name}, at {once} conversion\n"
        else:
            action = "Book another visit at the stores that sold the most."
            store_fact = ""
        template = (
            f"Repeat visits convert more: {c4_f:.1f}% on {later} ({v4_count} demos), "
            f"against {c1_f:.1f}% on the first ({v1_count} demos). {action} {when}"
        ).strip()
        facts_text = (
            f"{rates}Lift: {lift_pts:.1f} percentage points\n{store_fact}"
            f"When to go back: {when}"
        )
        finding = Finding(
            kind=detectors.KIND_RECOMMENDATION,
            code=CODE_STORE_FATIGUE_REBOOK,
            scope_key="cadence:repeat_visits",
            subject="Repeat visits",
            rank=1,
            template=template,
            facts_text=facts_text,
            facts={
                "visit_1_conversion_pct": c1_f,
                "later_conversion_pct": c4_f,
                "lift_pts": lift_pts,
                "recommended_cadence": when,
            },
            directions={"conversion": "up"},
        )
        return [(finding, rec_start, rec_end)]
    return []


def _rated_demos(item: Any) -> int:
    """Demos behind a product's conversion rate: its retail and on-premise ones."""
    rated = getattr(item, "rated_demos", None)
    return int(item.demos_count if rated is None else rated)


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
        if _rated_demos(it) >= SKU_MIN_DEMOS and it.conversion_pct is not None and it.top_retailers
    ]
    if len(items) < 2:
        return []
    avg_conv = sum(float(it.conversion_pct or 0.0) for it in items) / len(items)
    if avg_conv <= 0:
        return []

    best = max(items, key=lambda it: float(it.conversion_pct or 0.0))
    best_name = getattr(best, "name_with_line", "") or best.product_name
    best_conv = round(float(best.conversion_pct or 0.0), 1)
    best_demos = _rated_demos(best)
    avg_conv_r = round(avg_conv, 1)
    if best_conv < avg_conv_r * 1.25:
        return []

    lead_banner = best.top_retailers[0]
    if isinstance(lead_banner, str):
        lead_name = lead_banner.strip()
    elif isinstance(lead_banner, dict):
        lead_name = str(
            lead_banner.get("retailer_name") or lead_banner.get("name") or ""
        ).strip()
    else:
        lead_name = str(
            getattr(lead_banner, "retailer_name", "")
            or getattr(lead_banner, "name", "")
            or ""
        ).strip()
    sold_most = f" It sold the most at {lead_name}." if lead_name else ""
    template = (
        f"{best_name} converted {best_conv:.1f}% over {best_demos} demos, "
        f"against an average of {avg_conv_r:.1f}% for your products with "
        f"{SKU_MIN_DEMOS} or more demos.{sold_most} Demo it at more of your retailers."
    )
    facts_text = (
        f"Product: {best_name}\n"
        f"Its conversion: {best_conv:.1f}% across {best_demos} demos\n"
        f"Average conversion of the products with {SKU_MIN_DEMOS} or more demos: "
        f"{avg_conv_r:.1f}%\n"
        f"Retailer where it sold the most: {lead_name or 'not known'}"
    )
    finding = Finding(
        kind=detectors.KIND_RECOMMENDATION,
        code=CODE_SKU_RETAILER_MISMATCH,
        scope_key=f"sku:{best.product_id}",
        subject=" at ".join(filter(None, (best_name, lead_name)))[:200],
        rank=1,
        template=template,
        facts_text=facts_text,
        facts={
            "product_id": best.product_id,
            "product_name": best_name,
            "conversion_pct": best_conv,
            "brand_avg_conversion_pct": avg_conv_r,
            "demos_count": best_demos,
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

        # Best-effort, 24h-throttled outbound webhook on budget threshold crossing.
        try:
            from django.core.cache import cache
            from pilot.webhooks import dispatch_webhook_event

            throttle_key = f"rebate:budget_threshold:v1:{tenant_id}:{camp.id}"
            if cache.add(throttle_key, 1, timeout=REBATE_WEBHOOK_THROTTLE_SECONDS):
                dispatch_webhook_event(
                    tenant_id=tenant_id,
                    event_type="rebate.budget_threshold",
                    data={
                        "campaign_id": camp.id,
                        "campaign_uuid": str(getattr(camp, "uuid", "") or ""),
                        "campaign_name": camp.name,
                        "spent_usd": round(spent, 2),
                        "budget_cap_usd": round(cap, 2),
                        "burn_pct": burn_pct,
                        "threshold_pct": REBATE_WARN_PCT,
                        "reached_cap": burn_pct >= 100.0,
                    },
                )
        except Exception:  # noqa: BLE001 — fail-open; never drop insight on webhook error
            logger.debug(
                "rebate.budget_threshold webhook dispatch skipped tenant=%s campaign=%s",
                tenant_id,
                camp.id,
                exc_info=True,
            )
    return out


def detect_goal_plan_off_pace(
    tenant_id: int, today: date, week_start: date, week_end: date
) -> list[tuple[Finding, date, date]]:
    """Flag active ActivationPlans and annual TenantGoals lagging elapsed time by >= 20 pts."""
    from events.activation_plans import _outcomes_by_plan_ids, _pipeline_for_plan
    from events.models import ActivationPlan
    from recaps.report_types import _TENANT_GOAL_METRICS
    from recaps.tenant_overview import tenant_kpi_totals
    from tenants.models import TenantGoal

    candidates: list[tuple[float, Finding]] = []

    # 1) Active ActivationPlan pacing checks
    active_plans = list(
        ActivationPlan.objects.filter(
            tenant_id=tenant_id,
            stage="active",
            start_date__isnull=False,
            end_date__isnull=False,
            start_date__lte=today,
            end_date__gte=week_start,
        ).order_by("end_date", "id")[:20]
    )
    if active_plans:
        outcomes_map = _outcomes_by_plan_ids(
            [p.id for p in active_plans], approved_only=True
        )
        for plan in active_plans:
            if plan.start_date is None or plan.end_date is None or plan.end_date < plan.start_date:
                continue
            total_days = (plan.end_date - plan.start_date).days + 1
            if total_days <= 0:
                continue
            elapsed_days = max(0, min(total_days, (today - plan.start_date).days + 1))
            elapsed_pct = round((elapsed_days / total_days) * 100.0, 1)
            if elapsed_pct < PLAN_MIN_ELAPSED_PCT:
                continue

            pipe = _pipeline_for_plan(plan.id)
            out_summary = outcomes_map.get(plan.id)
            metric_checks: list[tuple[str, str, int, int]] = []
            if plan.target_count and int(plan.target_count) > 0:
                metric_checks.append(
                    ("target_count", "activations", int(pipe.verified), int(plan.target_count))
                )
            if plan.target_units_sold and int(plan.target_units_sold) > 0:
                units_actual = int(getattr(out_summary, "units_sold", 0) or 0)
                metric_checks.append(
                    (
                        "target_units_sold",
                        "units sold",
                        units_actual,
                        int(plan.target_units_sold),
                    )
                )

            worst: tuple[float, str, str, int, int, float] | None = None
            for m_key, m_label, actual, target in metric_checks:
                comp_pct = round((actual / target) * 100.0, 1)
                gap_pts = round(elapsed_pct - comp_pct, 1)
                if gap_pts >= PLAN_OFF_PACE_GAP_PTS:
                    if worst is None or gap_pts > worst[0]:
                        worst = (gap_pts, m_key, m_label, actual, target, comp_pct)

            if worst is None:
                continue

            gap_pts, m_key, m_label, actual, target, comp_pct = worst
            plan_name = (plan.name or f"Plan #{plan.id}").strip()
            template = (
                f"Activation plan {plan_name} is behind pace on {m_label}: "
                f"{actual:,} of {target:,} ({comp_pct:.1f}%) with "
                f"{elapsed_pct:.1f}% of the window elapsed ({gap_pts:.1f} pts behind)."
            )
            facts_text = (
                f"Plan: {plan_name}\n"
                f"Metric: {m_label}\n"
                f"Actual: {actual:,}\n"
                f"Target: {target:,}\n"
                f"Completion: {comp_pct:.1f}%\n"
                f"Window elapsed: {elapsed_pct:.1f}%\n"
                f"Gap behind schedule: {gap_pts:.1f} pts"
            )
            candidates.append(
                (
                    gap_pts,
                    Finding(
                        kind=detectors.KIND_ALERT,
                        code=CODE_GOAL_PLAN_OFF_PACE,
                        scope_key=f"plan:{plan.id}",
                        subject=f"Plan Pacing · {plan_name}"[:200],
                        rank=0,
                        template=template,
                        facts_text=facts_text,
                        facts={
                            "source": "activation_plan",
                            "plan_id": plan.id,
                            "plan_name": plan_name,
                            "metric": m_key,
                            "actual": actual,
                            "target": target,
                            "completion_pct": comp_pct,
                            "time_elapsed_pct": elapsed_pct,
                            "gap_pts": gap_pts,
                        },
                        directions={"pace": "down"},
                    ),
                )
            )

    # 2) Annual TenantGoal pacing checks
    year_start = date(today.year, 1, 1)
    year_end = date(today.year, 12, 31)
    year_days = (year_end - year_start).days + 1
    year_elapsed_pct = round(
        min(100.0, (max(1, (today - year_start).days + 1) / year_days) * 100.0), 1
    )
    if year_elapsed_pct >= PLAN_MIN_ELAPSED_PCT:
        goal = TenantGoal.objects.filter(tenant_id=tenant_id, year=today.year).first()
        if goal is not None:
            has_any_target = any(
                int(getattr(goal, tf, 0) or 0) > 0
                for _, _, tf, _ in _TENANT_GOAL_METRICS
            )
            if has_any_target:
                totals = tenant_kpi_totals(tenant_id, year=today.year)
                for metric_key, label, target_field, current_field in _TENANT_GOAL_METRICS:
                    target = int(getattr(goal, target_field, 0) or 0)
                    if target <= 0:
                        continue
                    current = int(getattr(totals, current_field, 0) or 0)
                    comp_pct = round((current / target) * 100.0, 1)
                    gap_pts = round(year_elapsed_pct - comp_pct, 1)
                    if gap_pts < PLAN_OFF_PACE_GAP_PTS:
                        continue
                    template = (
                        f"{today.year} annual goal for {label} is behind pace: "
                        f"{current:,} of {target:,} ({comp_pct:.1f}%) with "
                        f"{year_elapsed_pct:.1f}% of {today.year} elapsed "
                        f"({gap_pts:.1f} pts behind)."
                    )
                    facts_text = (
                        f"Year: {today.year}\n"
                        f"Goal metric: {label}\n"
                        f"Actual: {current:,}\n"
                        f"Annual target: {target:,}\n"
                        f"Completion: {comp_pct:.1f}%\n"
                        f"Year elapsed: {year_elapsed_pct:.1f}%\n"
                        f"Gap behind schedule: {gap_pts:.1f} pts"
                    )
                    candidates.append(
                        (
                            gap_pts,
                            Finding(
                                kind=detectors.KIND_ALERT,
                                code=CODE_GOAL_PLAN_OFF_PACE,
                                scope_key=f"goal:{today.year}:{metric_key}",
                                subject=f"{today.year} Goal · {label}"[:200],
                                rank=0,
                                template=template,
                                facts_text=facts_text,
                                facts={
                                    "source": "tenant_goal",
                                    "year": today.year,
                                    "metric": metric_key,
                                    "label": label,
                                    "actual": current,
                                    "target": target,
                                    "completion_pct": comp_pct,
                                    "time_elapsed_pct": year_elapsed_pct,
                                    "gap_pts": gap_pts,
                                },
                                directions={"pace": "down"},
                            ),
                        )
                    )

    candidates.sort(key=lambda pair: (-pair[0], pair[1].scope_key))
    out: list[tuple[Finding, date, date]] = []
    for idx, (_gap, finding) in enumerate(candidates[:GOAL_PLAN_MAX_FINDINGS], start=1):
        finding.rank = idx
        out.append((finding, week_start, week_end))
    return out


def run_weekly_intelligence_detectors(
    tenant_id: int,
    today: date,
    rec_period: tuple[date, date],
    alert_period: tuple[date, date],
) -> list[tuple[Finding, date, date]]:
    """Run all 6 fail-isolated weekly intelligence detectors for ``tenant_id``."""
    rec_start, rec_end = rec_period
    week_start, week_end = alert_period
    out: list[tuple[Finding, date, date]] = []
    for name, fn in (
        ("msrp_price_drift", lambda: detect_msrp_price_drift(tenant_id, today, week_start, week_end)),
        ("market_stock_runway", lambda: detect_market_stock_runway(tenant_id, today, week_start, week_end)),
        ("store_fatigue_rebook", lambda: detect_store_fatigue_rebook(tenant_id, today, rec_start, rec_end)),
        ("sku_retailer_mismatch", lambda: detect_sku_retailer_mismatch(tenant_id, today, rec_start, rec_end)),
        ("rebate_budget_cap", lambda: detect_rebate_budget_cap(tenant_id, today, week_start, week_end)),
        ("goal_plan_off_pace", lambda: detect_goal_plan_off_pace(tenant_id, today, week_start, week_end)),
    ):
        try:
            out.extend(fn())
        except Exception:  # noqa: BLE001
            logger.exception("weekly detector %s failed tenant=%s", name, tenant_id)
    return out
