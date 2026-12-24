"""Saved Report Views & Scheduled Custom Digest Exports (Friday broker/distributor emails).

Allows regional managers and brand admins to save filtered report slices
(e.g. ``"Texas Whole Foods · Last 90d"``) and optionally schedule automated
email digests with filtered CSV attachments.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, timedelta
from typing import Any

from django.db import close_old_connections
from django.utils import timezone

from events.retailer_aliases import accepted_alias_map
from events.retailer_names import current_retailers
from pilot.actions import (
    build_weekly_buyer_store_report,
    export_weekly_buyer_report_csv,
)
from pilot.models import SavedReportView
from pilot.permissions import ResolvedWorkspaceAccess, log_workspace_audit
from pilot.pos import system_workspace_access
from pilot.report_mail import over_daily_limit
from tenants.models import Tenant, parse_recipient_emails
from utils.csv_safety import safe_csv_row
from utils.mailer import may_have_gone_out
from utils.send_once import ALREADY_SENT, NO_ANSWER_NOTE, SENT, NotAccepted, send_once

logger = logging.getLogger(__name__)

SURFACE_RETAILER_POS = SavedReportView.SURFACE_RETAILER_POS
SURFACE_SKU_SCORECARD = "sku_scorecard"
SURFACE_ROI_PACING = "roi_pacing"

VALID_SURFACES = {
    SavedReportView.SURFACE_BUYER_REPORT,
    SavedReportView.SURFACE_PROGRAM_REPORT,
    SavedReportView.SURFACE_SHELF_VOICE,
    SURFACE_RETAILER_POS,
    SURFACE_SKU_SCORECARD,
    SURFACE_ROI_PACING,
}
VALID_CADENCES = {
    SavedReportView.CADENCE_WEEKLY,
    SavedReportView.CADENCE_BIWEEKLY,
    SavedReportView.CADENCE_MONTHLY,
}
VALID_FORMATS = {
    SavedReportView.FORMAT_CSV,
    SavedReportView.FORMAT_SUMMARY,
}
DAY_LABELS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(val: str) -> str:
    return _SLUG_RE.sub("-", (val or "view").lower()).strip("-")[:48] or "view"


def sanitize_saved_view_filters(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only whitelisted scalar filter keys so stored JSON stays bounded & clean."""
    if not isinstance(raw, dict):
        return {}
    allowed_keys = (
        "range",
        "customStart",
        "customEnd",
        "customFrom",
        "customTo",
        "retailerFilter",
        "marketFilter",
        "providerUuid",
        "storeFilter",
        "storeQuery",
        "storeKey",
        "targetMsrp",
        "states",
        "chains",
        "productIds",
        "groupBy",
        "sortBy",
        "month",
        "skuFilter",
        "datePreset",
        "comparePrior",
        "photos",
        "lens",
    )
    out: dict[str, Any] = {}
    for k in allowed_keys:
        v = raw.get(k)
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            s = ",".join(str(item).strip() for item in v if str(item).strip())[:120]
        else:
            s = str(v).strip()[:120]
        if s:
            out[k] = s
    return out


def resolve_saved_view_window(
    filters: dict[str, Any],
    *,
    today: date | None = None,
) -> tuple[date | None, date | None, str]:
    """Resolve a saved view's relative or custom range into inclusive (start, end, label)."""
    ref = today or timezone.localdate()
    rng = str(filters.get("range") or "90d").strip().lower()
    if rng in {"30", "30d"}:
        start = ref - timedelta(days=29)
        return start, ref, f"{start.isoformat()} → {ref.isoformat()} (Last 30d)"
    if rng in {"90", "90d"}:
        start = ref - timedelta(days=89)
        return start, ref, f"{start.isoformat()} → {ref.isoformat()} (Last 90d)"
    if rng in {"180", "180d"}:
        start = ref - timedelta(days=179)
        return start, ref, f"{start.isoformat()} → {ref.isoformat()} (Last 180d)"
    if rng in {"12m", "365", "365d"}:
        start = ref - timedelta(days=364)
        return start, ref, f"{start.isoformat()} → {ref.isoformat()} (Last 12m)"
    if rng == "ytd":
        start = date(ref.year, 1, 1)
        return start, ref, f"{start.isoformat()} → {ref.isoformat()} (YTD)"
    if rng == "all":
        return None, None, "All time"
    if rng == "custom":
        cs = str(filters.get("customStart") or filters.get("customFrom") or "").strip()[:10]
        ce = str(filters.get("customEnd") or filters.get("customTo") or "").strip()[:10]
        try:
            d1 = date.fromisoformat(cs) if cs else None
            d2 = date.fromisoformat(ce) if ce else None
            if d1 and d2 and d1 <= d2:
                return d1, d2, f"{d1.isoformat()} → {d2.isoformat()}"
        except ValueError:
            pass
    start = ref - timedelta(days=89)
    return start, ref, f"{start.isoformat()} → {ref.isoformat()} (Last 90d)"


def _parse_filter_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [s.strip() for s in re.split(r"[,;]+", str(raw))]
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def _extract_state_code(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) == 2 and text.isalpha():
        return text.upper()
    m = re.search(r",\s*([A-Za-z]{2})\b", text)
    if m:
        return m.group(1).upper()
    return None


def _resolve_territory_filters(
    filters: dict[str, Any], tenant_id: int
) -> tuple[list[str] | None, list[str] | None]:
    states: list[str] = []
    seen_states: set[str] = set()
    for st in _parse_filter_list(filters.get("states")):
        code = st.strip().upper()
        if len(code) == 2 and code.isalpha() and code not in seen_states:
            seen_states.add(code)
            states.append(code)
    market_raw = str(filters.get("marketFilter") or "").strip()
    if market_raw:
        market_state = _extract_state_code(market_raw)
        if market_state and market_state not in seen_states:
            seen_states.add(market_state)
            states.append(market_state)

    chains: list[str] = []
    seen_chains: set[str] = set()
    for ch in _parse_filter_list(filters.get("chains")):
        key = ch.casefold()
        if key not in seen_chains:
            seen_chains.add(key)
            chains.append(ch)
    retailer_raw = str(filters.get("retailerFilter") or "").strip()
    if retailer_raw:
        key = retailer_raw.casefold()
        if key not in seen_chains:
            seen_chains.add(key)
            chains.append(retailer_raw)

    if chains:
        # A saved view keeps the name a retailer had when it was saved.
        chains = current_retailers(chains, accepted_alias_map(tenant_id))

    return (states or None), (chains or None)


def _parse_product_ids(filters: dict[str, Any]) -> list[int] | None:
    raw = filters.get("productIds")
    if not raw:
        return None
    from utils.graphql.mixins import resolve_id_to_int

    out: list[int] = []
    seen: set[int] = set()
    for token in _parse_filter_list(raw):
        pid: int | None = None
        if token.isdigit():
            pid = int(token)
        else:
            try:
                pid = int(resolve_id_to_int(token))
            except Exception:  # noqa: BLE001
                pid = None
        if pid is not None and pid > 0 and pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out or None


def describe_saved_view_filters(filters: dict[str, Any]) -> str:
    parts: list[str] = []
    if filters.get("retailerFilter"):
        parts.append(f"Retailer: {filters['retailerFilter']}")
    if filters.get("marketFilter"):
        parts.append(f"Market: {filters['marketFilter']}")
    if filters.get("states"):
        states_str = ", ".join(_parse_filter_list(filters["states"]))
        if states_str:
            parts.append(f"States: {states_str}")
    if filters.get("chains"):
        chains_str = ", ".join(_parse_filter_list(filters["chains"]))
        if chains_str:
            parts.append(f"Chains: {chains_str}")
    if filters.get("storeFilter") and filters["storeFilter"] != "all":
        parts.append(f"Status: {filters['storeFilter']}")
    if filters.get("targetMsrp"):
        parts.append(f"Target MSRP: ${filters['targetMsrp']}")
    if filters.get("storeQuery"):
        parts.append(f"Search: {filters['storeQuery']}")
    return " · ".join(parts) if parts else "All stores & markets"


def is_saved_view_due_today(
    view: SavedReportView,
    *,
    today: date | None = None,
) -> bool:
    """Return True if an enabled scheduled view should fire on ``today``."""
    if not view.schedule_enabled:
        return False
    ref = today or timezone.localdate()
    if view.schedule_day_of_week != ref.weekday():
        return False
    if view.last_sent_at is not None:
        last_day = timezone.localtime(view.last_sent_at).date()
        delta_days = (ref - last_day).days
        if delta_days < 1:
            return False
        if view.schedule_cadence == SavedReportView.CADENCE_BIWEEKLY and delta_days < 12:
            return False
        if view.schedule_cadence == SavedReportView.CADENCE_MONTHLY and delta_days < 25:
            return False
    return True


def list_saved_report_views(
    access: ResolvedWorkspaceAccess,
    *,
    surface: str | None = None,
) -> list[SavedReportView]:
    qs = SavedReportView.objects.filter(tenant=access.tenant).order_by("name", "id")
    if surface and surface.strip():
        qs = qs.filter(surface=surface.strip())
    return list(qs)


def upsert_saved_report_view(
    access: ResolvedWorkspaceAccess,
    *,
    view_uuid: str | None = None,
    name: str,
    surface: str = SavedReportView.SURFACE_BUYER_REPORT,
    filters: dict[str, Any] | None = None,
    schedule_enabled: bool = False,
    schedule_cadence: str = SavedReportView.CADENCE_WEEKLY,
    schedule_day_of_week: int = 4,
    export_format: str = SavedReportView.FORMAT_CSV,
    recipient_emails: str = "",
) -> SavedReportView:
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Give your saved view a name.")

    clean_surface = (surface or SavedReportView.SURFACE_BUYER_REPORT).strip()
    if clean_surface not in VALID_SURFACES:
        raise ValueError(f"Unsupported report surface: {clean_surface!r}")

    clean_cadence = (schedule_cadence or SavedReportView.CADENCE_WEEKLY).strip()
    if clean_cadence not in VALID_CADENCES:
        raise ValueError(f"Unsupported schedule cadence: {clean_cadence!r}")

    clean_format = (export_format or SavedReportView.FORMAT_CSV).strip()
    if clean_format not in VALID_FORMATS:
        raise ValueError(f"Unsupported export format: {clean_format!r}")

    day_int = int(schedule_day_of_week)
    if day_int < 0 or day_int > 6:
        raise ValueError("Schedule day of week must be between 0 (Mon) and 6 (Sun).")

    parsed_emails = parse_recipient_emails(recipient_emails or "")
    if schedule_enabled and not parsed_emails:
        raise ValueError(
            "Add at least one recipient email (e.g. distributor or broker) before enabling scheduled digests."
        )

    clean_filters = sanitize_saved_view_filters(filters)

    if view_uuid:
        view = SavedReportView.objects.filter(
            tenant=access.tenant, uuid=view_uuid
        ).first()
        if view is None:
            raise ValueError("Saved view not found in this workspace.")
        view.name = clean_name
        view.surface = clean_surface
        view.filters = clean_filters
        view.schedule_enabled = bool(schedule_enabled)
        view.schedule_cadence = clean_cadence
        view.schedule_day_of_week = day_int
        view.export_format = clean_format
        view.recipient_emails = ", ".join(parsed_emails)
        view.save()
        action = "saved_view.updated"
    else:
        view = SavedReportView.objects.create(
            tenant=access.tenant,
            name=clean_name,
            surface=clean_surface,
            filters=clean_filters,
            schedule_enabled=bool(schedule_enabled),
            schedule_cadence=clean_cadence,
            schedule_day_of_week=day_int,
            export_format=clean_format,
            recipient_emails=", ".join(parsed_emails),
            created_by=access.user if getattr(access.user, "pk", None) else None,
        )
        action = "saved_view.created"

    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="reporting",
        action=action,
        summary=(
            f"{'Updated' if view_uuid else 'Created'} saved view '{view.name}'"
            f" ({'scheduled ' + DAY_LABELS[day_int] if view.schedule_enabled else 'manual'})."
        ),
        metadata={"view_uuid": str(view.uuid), "surface": view.surface},
    )
    return view


def delete_saved_report_view(
    access: ResolvedWorkspaceAccess,
    *,
    view_uuid: str,
) -> bool:
    view = SavedReportView.objects.filter(
        tenant=access.tenant, uuid=view_uuid
    ).first()
    if view is None:
        return False
    name = view.name
    view.delete()
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="reporting",
        action="saved_view.deleted",
        summary=f"Deleted saved view '{name}'.",
        metadata={"view_uuid": str(view_uuid)},
    )
    return True


def _build_shelf_voice_csv(hub: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Store",
            "Market",
            "State",
            "Audited Visits",
            "OSA %",
            "Latest Status",
            "Missing Tag Visits",
            "OOS Gap Visits",
            "Latest Facings",
            "Latest Price",
            "Price Drift %",
            "Stockout Signal",
            "Competitor Promo",
        ]
    )
    for row in hub.get("stores") or []:
        writer.writerow(
            safe_csv_row(
                [
                    row.get("store_name") or "",
                    row.get("market") or "",
                    row.get("state_code") or "",
                    row.get("visit_count") or 0,
                    f"{row['osa_rate_pct']}%" if row.get("osa_rate_pct") is not None else "",
                    row.get("latest_status") or "",
                    row.get("missing_tag_visits") or 0,
                    row.get("oos_gap_visits") or 0,
                    row.get("latest_facings") if row.get("latest_facings") is not None else "",
                    f"${row['latest_price']}" if row.get("latest_price") else "",
                    f"{row['price_drift_pct']}%" if row.get("price_drift_pct") is not None else "",
                    row.get("stockout_signal") or "",
                    row.get("competitor_promo") or "",
                ]
            )
        )
    return buf.getvalue()


def _build_retailer_pos_csv(pos: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Store",
            "Week Start",
            "Week End",
            "Demos",
            "Rep Observed Units",
            "Register Units",
            "Crew Purchased Units",
            "Adjusted Register Units",
            "Baseline Diff",
            "Incremental Lift Units",
            "Eligible Brand Cost",
            "Incremental Contribution",
            "ROI",
            "ROI Note",
        ]
    )
    for row in pos.get("store_weeks") or []:
        writer.writerow(
            safe_csv_row(
                [
                    row.get("store_label") or "",
                    row.get("week_start") or "",
                    row.get("week_end") or "",
                    row.get("demo_count") or 0,
                    row.get("rep_observed_units") or 0,
                    row.get("register_units") if row.get("register_units") is not None else "",
                    row.get("crew_purchased_units") or 0,
                    (
                        row.get("adjusted_register_units")
                        if row.get("adjusted_register_units") is not None
                        else ""
                    ),
                    row.get("observed_vs_baseline_diff") or "",
                    row.get("incremental_lift_units") or "",
                    f"${row['eligible_brand_cost']}" if row.get("eligible_brand_cost") else "",
                    (
                        f"${row['incremental_contribution']}"
                        if row.get("incremental_contribution")
                        else ""
                    ),
                    row.get("roi") or "",
                    row.get("roi_withheld_reason") or "",
                ]
            )
        )
    return buf.getvalue()


def send_saved_report_view_digest(
    view: SavedReportView,
    *,
    dry_run: bool = False,
    force: bool = False,
    override_email: str = "",
    once_key: str = "",
) -> dict[str, Any]:
    """Execute a saved view's filter slice and send its formatted digest email.

    ``once_key`` is what the schedule passes: one email for that key, however
    often its job is started. A person who presses Send always gets it.
    """
    from pilot.envelopes import SavedViewDigestMailer

    tenant = view.tenant
    recipients = (
        parse_recipient_emails(override_email)
        if override_email.strip()
        else parse_recipient_emails(view.recipient_emails or "")
    )
    if not recipients:
        return {"status": "skipped_no_recipients", "recipients": []}

    filters = view.filters if isinstance(view.filters, dict) else {}
    period_start, period_end, period_label = resolve_saved_view_window(filters)
    filter_summary = describe_saved_view_filters(filters)
    access = system_workspace_access(tenant, for_brand_readers=True)

    metrics: list[tuple[str, str]]
    csv_text: str | None = None
    row_count = 0

    if view.surface == SavedReportView.SURFACE_SHELF_VOICE:
        from recaps.shelf_voice_hub import build_shelf_voice_hub

        states, chains = _resolve_territory_filters(filters, tenant.id)
        hub = build_shelf_voice_hub(
            tenant.id,
            period_start,
            period_end,
            states=states,
            chains=chains,
        )
        stores = hub.get("stores") or []
        row_count = len(stores)
        metrics = [
            ("Audited shelf visits", str(hub.get("audited_visits") or 0)),
            (
                "On-shelf availability (OSA)",
                f"{hub['osa_rate_pct']}%" if hub.get("osa_rate_pct") is not None else "—",
            ),
            (
                "Price-tag compliance",
                f"{hub['price_tag_rate_pct']}%"
                if hub.get("price_tag_rate_pct") is not None
                else "—",
            ),
            ("Missing price tags", str(hub.get("missing_tag_count") or 0)),
            ("OOS shelf gaps", str(hub.get("oos_gaps_count") or 0)),
            (
                "Median shelf price",
                f"${hub['median_price']}" if hub.get("median_price") else "—",
            ),
            ("Competitor market signals", str(len(hub.get("competitor_markets") or []))),
        ]
        if view.export_format == SavedReportView.FORMAT_CSV:
            csv_text = _build_shelf_voice_csv(hub)
        has_content = bool(
            (hub.get("audited_visits") or 0) > 0
            or (hub.get("competitor_markets") or [])
            or (hub.get("competitor_promos") or [])
        )
    elif view.surface == SURFACE_SKU_SCORECARD:
        from recaps.sku_scorecard import _compute_scorecard_sync

        states, chains = _resolve_territory_filters(filters, tenant.id)
        product_ids = _parse_product_ids(filters)
        sc = _compute_scorecard_sync(
            tenant_id=tenant.id,
            tenant_name=tenant.name or "",
            start_d=period_start,
            end_d=period_end,
            states=states,
            chains=chains,
            product_ids=product_ids,
            limit=50,
            skip_ai_themes=True,  # the digest has no comment themes
        )
        row_count = len(sc.items)
        metrics = [
            ("Active SKUs", str(sc.total_skus)),
            ("Demos in window", str(sc.total_demos)),
            ("Total samples", str(sc.total_samples)),
            ("Attributed units sold", str(sc.total_units_sold)),
        ]
        if view.export_format == SavedReportView.FORMAT_CSV:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["SKU", "Category", "Demos", "Samples", "Units Sold", "Units/Demo", "Conversion %"])
            for item in sc.items:
                w.writerow(
                    safe_csv_row(
                        [
                            item.product_name,
                            item.category,
                            item.demos_count,
                            item.samples_count,
                            item.units_sold,
                            item.units_per_demo if item.units_per_demo is not None else "",
                            f"{item.conversion_pct}%" if item.conversion_pct is not None else "",
                        ]
                    )
                )
            csv_text = buf.getvalue()
        has_content = bool(sc.items)
    elif view.surface == SURFACE_RETAILER_POS:
        from pilot.pos import build_retailer_pos_measurement

        pos = build_retailer_pos_measurement(
            access,
            period_start=period_start,
            period_end=period_end,
            store_key=filters.get("storeKey") or None,
        )
        cov = pos.get("coverage") or {}
        totals = pos.get("totals") or {}
        store_weeks = pos.get("store_weeks") or []
        row_count = len(store_weeks)
        matched_cells = int(cov.get("matched_store_sku_weeks") or 0)
        eligible_cells = int(cov.get("eligible_store_sku_weeks") or 0)
        cov_ratio_raw = cov.get("coverage_ratio")
        if cov_ratio_raw is not None and eligible_cells > 0:
            cov_pct = round(float(cov_ratio_raw) * 100.0, 1)
            cov_display = f"{matched_cells}/{eligible_cells} ({cov_pct}%)"
        elif eligible_cells > 0:
            cov_display = f"{matched_cells}/{eligible_cells}"
        else:
            cov_display = "—"
        roi_raw = totals.get("roi")
        roi_display = (
            f"{round(float(roi_raw) * 100.0, 1)}%"
            if roi_raw is not None
            else (totals.get("roi_withheld_reason") or "Withheld")
        )
        lift_raw = totals.get("incremental_lift_units")
        lift_display = (
            f"{lift_raw} units"
            if lift_raw is not None
            else (totals.get("lift_withheld_reason") or "Withheld")
        )
        metrics = [
            ("POS coverage", cov_display),
            ("Store-weeks in slice", str(row_count)),
            (
                "Adjusted register units",
                str(totals["adjusted_register_units"])
                if totals.get("adjusted_register_units") is not None
                else "—",
            ),
            ("Incremental lift", lift_display),
            (
                "Incremental contribution",
                f"${totals['incremental_contribution']}"
                if totals.get("incremental_contribution") is not None
                else "—",
            ),
            ("Demo ROI", roi_display),
        ]
        if view.export_format == SavedReportView.FORMAT_CSV:
            csv_text = _build_retailer_pos_csv(pos)
        has_content = bool(pos.get("available") and (row_count > 0 or matched_cells > 0))
    elif view.surface == SURFACE_ROI_PACING:
        from brand_insights.roi_pacing import (
            compute_budget_pacing,
            compute_roi_leaderboard,
            parse_month,
        )

        m_start = parse_month(filters.get("month"))
        gb = filters.get("groupBy") if filters.get("groupBy") in {"retailer", "market", "sku"} else "retailer"
        sb = filters.get("sortBy") if filters.get("sortBy") in {"units_per_dollar", "revenue_per_dollar"} else "units_per_dollar"
        pacing = compute_budget_pacing(access, month=m_start)
        board = compute_roi_leaderboard(access, month=m_start, group_by=gb, sort_by=sb)  # type: ignore[arg-type]
        row_count = len(board)
        metrics = [
            ("Month", pacing.month.strftime("%B %Y")),
            ("Monthly budget", f"${pacing.target_amount}" if pacing.target_amount is not None else "Not set"),
            ("Spent to date", f"${pacing.spent_amount}"),
            ("Committed", f"${pacing.committed_amount}"),
            ("Projected", f"${pacing.projected_amount}"),
            ("Visits", str(pacing.visit_count)),
        ]
        if view.export_format == SavedReportView.FORMAT_CSV:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Group", "Visits", "Demo Dollars", "Units", "Sales Dollars", "Units/Dollar", "Revenue/Dollar", "Note"])
            for r in board:
                w.writerow(
                    safe_csv_row(
                        [
                            r.group_label,
                            r.visit_count,
                            str(r.demo_dollars),
                            r.units if r.units is not None else "",
                            str(r.sales_dollars) if r.sales_dollars is not None else "",
                            str(r.units_per_dollar) if r.units_per_dollar is not None else "",
                            str(r.revenue_per_dollar) if r.revenue_per_dollar is not None else "",
                            r.note,
                        ]
                    )
                )
            csv_text = buf.getvalue()
        has_content = bool(pacing.visit_count > 0 or board)
    else:
        report = build_weekly_buyer_store_report(
            access,
            period_start=period_start,
            period_end=period_end,
            retailer_filter=filters.get("retailerFilter") or None,
            market_filter=filters.get("marketFilter") or None,
            provider_uuid=filters.get("providerUuid") or None,
        )
        rows = report.get("rows") or []
        row_count = len(rows)
        metrics = [
            ("Stores in slice", str(row_count)),
            ("Visits in window", str(report.get("total_visits") or 0)),
            ("Supported brand cost", f"${report.get('total_supported_cost') or '0.00'}"),
            (
                "Retailer POS data",
                "Available" if report.get("pos_available") else "Withheld (no POS file)",
            ),
        ]
        if view.export_format == SavedReportView.FORMAT_CSV:
            csv_text = export_weekly_buyer_report_csv(report)
        has_content = bool(row_count or (report.get("total_visits") or 0))

    if not has_content and not force:
        if not dry_run:
            view.last_send_status = "skipped_empty"
            view.last_send_error = ""
            view.save(update_fields=["last_send_status", "last_send_error", "updated_at"])
        return {
            "status": "skipped_empty",
            "recipients": recipients,
            "row_count": row_count,
            "period_label": period_label,
        }

    if dry_run:
        return {
            "status": "dry_run",
            "recipients": recipients,
            "row_count": row_count,
            "period_label": period_label,
        }

    refusal = over_daily_limit(tenant, recipients)
    if refusal:
        view.last_send_status = "failed"
        view.last_send_error = refusal
        view.save(update_fields=["last_send_status", "last_send_error", "updated_at"])
        return {
            "status": "skipped_limit",
            "reason": refusal,
            "recipients": [],
            "row_count": row_count,
            "period_label": period_label,
        }

    filename = f"{_slug(tenant.name)}_{_slug(view.name)}.csv"
    mailer = SavedViewDigestMailer(
        recipients=recipients,
        tenant_name=tenant.name or "Brand",
        view_name=view.name,
        filter_summary=filter_summary,
        period_label=period_label,
        metrics=metrics,
        csv_text=csv_text,
        csv_filename=filename,
    )
    note = "Mail provider did not accept delivery."
    try:
        if once_key:
            result = send_once(
                "saved_view_digest",
                f"{view.pk}:{once_key}",
                mailer.send_now,
                tenant_id=tenant.pk,
                again=force,
            )
            if result == ALREADY_SENT:
                # A run that was cut off sent it and could not note it here.
                # Without the date a monthly report would go again next week.
                view.last_sent_at = timezone.now()
                view.last_send_status = "sent"
                view.save(update_fields=["last_sent_at", "last_send_status", "updated_at"])
                return {
                    "status": "skipped_already_sent",
                    "recipients": recipients,
                    "row_count": row_count,
                    "period_label": period_label,
                }
            sent = result == SENT
        else:
            sent = mailer.send_now()
    except NotAccepted:
        sent = False
    except Exception as exc:
        # A person who pressed Send reads the error instead.
        if not once_key or not may_have_gone_out(exc):
            raise
        # The next run of the day sends it as the same email: no second copy.
        logger.exception("Saved view digest may have gone out, view=%s", view.pk)
        sent, note = False, NO_ANSWER_NOTE
    now = timezone.now()
    if sent is True:
        view.last_sent_at = now
        view.last_send_status = "sent"
        view.last_send_error = ""
        view.save(
            update_fields=[
                "last_sent_at",
                "last_send_status",
                "last_send_error",
                "updated_at",
            ]
        )
        return {
            "status": "sent",
            "recipients": recipients,
            "row_count": row_count,
            "period_label": period_label,
        }

    view.last_send_status = "failed"
    view.last_send_error = note
    view.save(update_fields=["last_send_status", "last_send_error", "updated_at"])
    return {
        "status": "failed",
        "recipients": recipients,
        "row_count": row_count,
        "period_label": period_label,
    }


def send_due_saved_view_digests(
    *,
    dry_run: bool = False,
    force: bool = False,
    tenant_id: int | None = None,
    view_uuid: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Run scheduled saved-view digests due on ``today`` across active tenants.

    One that fails is marked failed and the rest still go out. The next run of
    the day tries it again.
    """
    qs = SavedReportView.objects.select_related("tenant").filter(
        schedule_enabled=True,
        tenant__in=Tenant.active(),
    )
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    if view_uuid:
        qs = qs.filter(uuid=view_uuid)

    ref = today or timezone.localdate()
    summary = {"checked": 0, "sent": 0, "skipped": 0, "failed": 0, "details": []}
    for view in list(qs):
        if not force and not is_saved_view_due_today(view, today=ref):
            continue
        summary["checked"] += 1
        try:
            res = send_saved_report_view_digest(
                view, dry_run=dry_run, force=force, once_key=ref.isoformat()
            )
        except Exception:  # noqa: BLE001 - the other reports still go out
            logger.exception("Saved view digest failed, view=%s", view.pk)
            close_old_connections()
            res = {"status": "failed"}
            if not dry_run:
                # The brand reads this one, so it does not quote the error.
                view.last_send_status = "failed"
                view.last_send_error = "The report could not be built or sent."
                view.save(
                    update_fields=["last_send_status", "last_send_error", "updated_at"]
                )
        st = res.get("status", "failed")
        if st in {"sent", "dry_run"}:
            summary["sent"] += 1
        elif st.startswith("skipped"):
            summary["skipped"] += 1
        else:
            summary["failed"] += 1
        summary["details"].append(
            {
                "view_uuid": str(view.uuid),
                "name": view.name,
                "tenant_id": view.tenant_id,
                **res,
            }
        )
    return summary
