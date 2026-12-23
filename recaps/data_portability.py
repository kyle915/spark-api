"""Client-Owned Data Portability: 6-tab Sheets Sync, Full Brand Data Pack (.xlsx),
Authenticated BI CSV Feeds, and Shareable Curated Photo Albums.

Zero DB migrations. Strictly tenant-scoped, approved-only, ZERO BA PII and
ZERO shopper PII across every tab, workbook, CSV feed, and signed share link.
"""

from __future__ import annotations

import base64
import csv
import io
import logging
import time
from datetime import date, timedelta
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
from django.core import signing
from django.utils import timezone

from events.market import place_key
from recaps.chain_names import in_chains
from utils import security_log
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)

BI_FEED_SALT = "spark.bi-feed.v1"
BI_FEED_MAX_AGE_SECONDS = 365 * 24 * 60 * 60
BI_FEED_AUDIT_CATEGORY = "data_portability"
BI_FEED_REVOKED_ACTION = "bi_feed_tokens_revoked"
BRAND_ONLY_DATASETS = frozenset({"pos", "rebates", "inventory"})
PHOTO_ALBUM_SALT = "spark.photo-album.v1"

DATASET_SPECS: tuple[tuple[str, str, str], ...] = (
    ("recaps", "Approved Recaps", "Approved event recaps with store, date, consumers, units & conversion (BA PII stripped)"),
    ("stores", "Store Metrics", "Per-store lifetime/window activation totals, conversion, OSA & shelf price"),
    ("skus", "SKU Scorecard", "Per-SKU demos, samples, attributed units sold, conversion & top retailer"),
    ("shelf", "Shelf Audits", "Audited store shelf compliance, OSA %, facings, observed price & drift"),
    ("pos", "POS Velocity", "Matched retailer POS store-week register units, baseline & incremental lift"),
    ("rebates", "Rebates Summary", "Anonymized consumer rebate campaign & store totals (zero shopper PII)"),
    ("cohorts", "Cohorts & Repeat Curve", "Retailer & market cohort matrix plus Visit #1/#2/#3/#4+ repeat conversion curve"),
    ("inventory", "Sample Stock Runway", "Market sample stock on hand, upcoming scheduled demand, weeks of supply & runout dates"),
)
VALID_DATASETS = frozenset(k for k, _, _ in DATASET_SPECS)
DATASET_TAB_NAME = {k: tab for k, tab, _ in DATASET_SPECS}


def _iso_date(raw: str | None) -> date | None:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _round1(val: float) -> float:
    return round(float(val), 1)


def _safe_csv_cell(val: Any) -> Any:
    """Neutralize spreadsheet formula injection on string cells."""
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{val}"
    return val


def build_client_dataset_table(
    tenant,
    dataset: str,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    preloaded_facts: list[dict[str, Any]] | None = None,
    preloaded_all_facts: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    """Build ``(headers, rows)`` for one client-safe dataset (ZERO BA / shopper PII)."""
    ds = (dataset or "").strip().lower()
    if ds == "recaps":
        return _dataset_recaps(
            tenant.id,
            start=start,
            end=end,
            states=states,
            chains=chains,
            preloaded_facts=preloaded_facts,
        )
    if ds == "stores":
        return _dataset_stores(
            tenant.id,
            start=start,
            end=end,
            states=states,
            chains=chains,
            preloaded_facts=preloaded_facts,
        )
    if ds == "skus":
        return _dataset_skus(tenant, start=start, end=end, states=states, chains=chains)
    if ds == "shelf":
        return _dataset_shelf(tenant.id, start=start, end=end, states=states, chains=chains)
    if ds == "pos":
        return _dataset_pos(tenant, start=start, end=end, states=states, chains=chains)
    if ds == "rebates":
        return _dataset_rebates(tenant.id, start=start, end=end)
    if ds == "cohorts":
        return _dataset_cohorts(
            tenant.id,
            start=start,
            end=end,
            states=states,
            chains=chains,
            preloaded_facts=preloaded_facts,
            preloaded_all_facts=preloaded_all_facts,
        )
    if ds == "inventory":
        return _dataset_inventory(tenant)
    raise ValueError(f"Unsupported dataset: {dataset!r}")


def _dataset_recaps(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    preloaded_facts: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    from events.retailer_aliases import accepted_alias_map
    from recaps.cohort_analytics import _banner_for_fact, _matches_territory
    from recaps.explain_facts import recap_facts
    from utils.graphql.territory import normalize_chains, normalize_states

    aliases = accepted_alias_map(tenant_id)
    states_set = {s.upper() for s in normalize_states(states)}
    chain_names = normalize_chains(chains)

    facts = (
        list(preloaded_facts)
        if preloaded_facts is not None
        else recap_facts(tenant_id, start, end)
    )
    facts.sort(key=lambda r: (r["day"], int(r["id"])), reverse=True)

    headers = [
        "Event Date",
        "Retailer Banner",
        "Store",
        "City",
        "State",
        "Consumers Sampled",
        "Units Sold",
        "Conversion %",
        "Recap Kind",
    ]
    rows: list[list[Any]] = []
    for f in facts:
        banner = _banner_for_fact(f, aliases)
        if not _matches_territory(
            f, states_set=states_set, chains=chain_names, aliases=aliases, banner=banner
        ):
            continue
        store_name = f.get("store") or f.get("title_place") or banner
        base = f.get("base") or 0
        units = f.get("units")
        conv = _round1((units / base) * 100.0) if base and units is not None else ""
        rows.append(
            [
                f["day"].isoformat() if f.get("day") else "",
                banner,
                store_name,
                f.get("city") or "",
                f.get("state") or "",
                f["consumers"] if f.get("consumers") is not None else "",
                units if units is not None else "",
                conv,
                f.get("kind") or "custom",
            ]
        )
    return headers, rows


def _dataset_stores(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    preloaded_facts: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    from events.retailer_aliases import accepted_alias_map
    from recaps.cohort_analytics import _banner_for_fact, _matches_territory
    from recaps.explain_facts import recap_facts
    from recaps.store_places import tenant_places
    from utils.graphql.territory import normalize_chains, normalize_states

    aliases = accepted_alias_map(tenant_id)
    states_set = {s.upper() for s in normalize_states(states)}
    chain_names = normalize_chains(chains)

    facts = (
        preloaded_facts
        if preloaded_facts is not None
        else recap_facts(tenant_id, start, end)
    )
    places = tenant_places(tenant_id)
    event_ids = {int(f["event_id"]) for f in facts if f.get("event_id")}
    ev_map = places.for_event_ids(event_ids) if event_ids else {}

    by_store: dict[str, dict[str, Any]] = {}
    for f in facts:
        banner = _banner_for_fact(f, aliases)
        if not _matches_territory(
            f, states_set=states_set, chains=chain_names, aliases=aliases, banner=banner
        ):
            continue
        skey = ev_map.get(int(f["event_id"])) if f.get("event_id") else ""
        store_lbl = f.get("store") or f.get("title_place") or banner
        ident = skey or f"{store_lbl.casefold()}|{place_key(f.get('city'), f.get('state'))}"
        b = by_store.setdefault(
            ident,
            {
                "store": store_lbl,
                "banner": banner,
                "city": f.get("city") or "",
                "state": f.get("state") or "",
                "visits": 0,
                "consumers": 0,
                "units": 0,
                "base": 0,
                "first": f["day"],
                "last": f["day"],
            },
        )
        b["visits"] += 1
        if f.get("consumers") is not None:
            b["consumers"] += int(f["consumers"])
        if f.get("base"):
            b["base"] += int(f["base"])
            b["units"] += int(f.get("units") or 0)
        elif f.get("units") is not None:
            b["units"] += int(f["units"])
        if f.get("day"):
            if b["first"] is None or f["day"] < b["first"]:
                b["first"] = f["day"]
            if b["last"] is None or f["day"] > b["last"]:
                b["last"] = f["day"]

    headers = [
        "Store",
        "Retailer Banner",
        "City",
        "State",
        "Approved Demos",
        "Consumers Sampled",
        "Units Sold",
        "Avg Units / Demo",
        "Conversion %",
        "First Visit",
        "Last Visit",
    ]
    ordered = sorted(
        by_store.values(),
        key=lambda r: (-r["units"], -r["visits"], r["store"].casefold()),
    )
    rows: list[list[Any]] = []
    for b in ordered:
        conv = _round1((b["units"] / b["base"]) * 100.0) if b["base"] > 0 else ""
        avg_u = _round1(b["units"] / b["visits"]) if b["visits"] > 0 else ""
        rows.append(
            [
                b["store"],
                b["banner"],
                b["city"],
                b["state"],
                b["visits"],
                b["consumers"],
                b["units"],
                avg_u,
                conv,
                b["first"].isoformat() if b["first"] else "",
                b["last"].isoformat() if b["last"] else "",
            ]
        )
    return headers, rows


def _dataset_skus(
    tenant,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
) -> tuple[list[str], list[list[Any]]]:
    from recaps.sku_scorecard import _compute_scorecard_sync

    sc = _compute_scorecard_sync(
        tenant_id=tenant.id,
        tenant_name=tenant.name or "",
        start_d=start,
        end_d=end,
        states=states,
        chains=chains,
        product_ids=None,
        limit=200,
        skip_ai_themes=True,  # the file has no comment themes
    )
    headers = [
        "SKU",
        "Category",
        "Demos",
        "Samples Distributed",
        "Attributed Units Sold",
        "Units / Demo",
        "Conversion %",
        "Top Retailer",
    ]
    rows: list[list[Any]] = []
    for item in sc.items:
        top_ret = item.top_retailers[0].retailer_name if item.top_retailers else ""
        rows.append(
            [
                item.product_name,
                item.category,
                item.demos_count,
                item.samples_count,
                item.units_sold,
                item.units_per_demo if item.units_per_demo is not None else "",
                item.conversion_pct if item.conversion_pct is not None else "",
                top_ret,
            ]
        )
    return headers, rows


def _dataset_shelf(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
) -> tuple[list[str], list[list[Any]]]:
    from recaps.shelf_voice_hub import build_shelf_voice_hub

    hub = build_shelf_voice_hub(
        tenant_id, start, end, states=states, chains=chains
    )
    headers = [
        "Store",
        "Market",
        "State",
        "Audited Visits",
        "Latest Audit Date",
        "Latest Status",
        "OSA %",
        "Missing Tag Visits",
        "OOS Gap Visits",
        "Latest Facings",
        "Avg Facings",
        "Latest Shelf Price ($)",
        "Price Drift vs Median %",
        "Stockout Signal",
        "Competitor Promo",
    ]
    rows: list[list[Any]] = []
    for s in hub.get("stores") or []:
        rows.append(
            [
                s.get("store_name") or "",
                s.get("market") or "",
                s.get("state_code") or "",
                s.get("visit_count") or 0,
                s.get("latest_date") or "",
                s.get("latest_status") or "",
                s["osa_rate_pct"] if s.get("osa_rate_pct") is not None else "",
                s.get("missing_tag_visits") or 0,
                s.get("oos_gap_visits") or 0,
                s["latest_facings"] if s.get("latest_facings") is not None else "",
                s["avg_facings"] if s.get("avg_facings") is not None else "",
                s.get("latest_price") or "",
                s["price_drift_pct"] if s.get("price_drift_pct") is not None else "",
                s.get("stockout_signal") or "",
                s.get("competitor_promo") or "",
            ]
        )
    return headers, rows


def _dataset_pos(
    tenant,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
) -> tuple[list[str], list[list[Any]]]:
    from events.retailer_aliases import accepted_alias_map
    from pilot.models import RetailerSalesRow
    from utils.graphql.territory import normalize_chains, normalize_states

    qs = (
        RetailerSalesRow.objects.filter(
            tenant=tenant,
            sales_import__is_active_version=True,
            match_status=RetailerSalesRow.MATCH_MATCHED,
        )
        .select_related(
            "product",
            "sales_import",
            "retailer_store",
            "retailer_store__location",
            "retailer_store__location__state",
        )
        .order_by("-week_start", "raw_retailer", "raw_store_name")
    )
    if start is not None:
        qs = qs.filter(week_start__gte=start)
    if end is not None:
        qs = qs.filter(week_start__lte=end)

    states_set = {s.upper() for s in normalize_states(states)}
    chain_names = normalize_chains(chains)
    aliases = accepted_alias_map(tenant.pk) if chain_names else {}

    headers = [
        "Week Start",
        "Week End",
        "Retailer Banner",
        "Store",
        "SKU",
        "Register Units",
        "Sales Dollars ($)",
        "Baseline Units",
        "Lift vs Baseline %",
    ]
    rows: list[list[Any]] = []
    for r in qs[:2500]:
        banner = (r.raw_retailer or getattr(r.sales_import, "retailer_banner", "") or "").strip()
        store = (r.raw_store_name or r.raw_store_id or r.store_key or "").strip()
        if states_set:
            raw_state = ""
            if r.retailer_store_id and r.retailer_store and r.retailer_store.location_id:
                loc = r.retailer_store.location
                if loc and loc.state_id and loc.state:
                    raw_state = (loc.state.code or loc.state.name or "").strip()
            if not raw_state and isinstance(r.raw_row, dict):
                for key in ("state", "State", "STATE", "store_state", "Store State"):
                    val = r.raw_row.get(key)
                    if val and str(val).strip():
                        raw_state = str(val).strip()
                        break
            norm_states = normalize_states([raw_state]) if raw_state else []
            if not norm_states or not any(s.upper() in states_set for s in norm_states):
                continue
        if chain_names and not any(in_chains(n, chain_names, aliases) for n in (banner, store)):
            continue
        lift = ""
        if r.register_units is not None and r.baseline_units is not None and float(r.baseline_units) > 0:
            lift = _round1(
                ((float(r.register_units) - float(r.baseline_units)) / float(r.baseline_units)) * 100.0
            )
        rows.append(
            [
                r.week_start.isoformat() if r.week_start else "",
                r.week_end.isoformat() if r.week_end else "",
                banner,
                store,
                r.product.name if r.product_id and r.product else (r.raw_sku or ""),
                int(r.register_units) if r.register_units is not None else "",
                f"{float(r.sales_dollars):.2f}" if r.sales_dollars is not None else "",
                f"{float(r.baseline_units):.1f}" if r.baseline_units is not None else "",
                lift,
            ]
        )
    return headers, rows


def _dataset_rebates(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
) -> tuple[list[str], list[list[Any]]]:
    """Strictly anonymized consumer rebate campaign & store totals — ZERO shopper PII."""
    from django.db.models import Count, Q, Sum
    from django.db.models.functions import Coalesce
    from receipts.models import ConsumerReceipt

    qs = ConsumerReceipt.objects.filter(tenant_id=tenant_id)
    if start is not None:
        qs = qs.filter(submitted_at__date__gte=start)
    if end is not None:
        qs = qs.filter(submitted_at__date__lte=end)

    grouped = (
        qs.values("campaign__name", "store_name", "product")
        .annotate(
            submitted=Count("id"),
            validated=Count("id", filter=Q(status=ConsumerReceipt.STATUS_VALIDATED)),
            paid=Count(
                "id",
                filter=Q(status=ConsumerReceipt.STATUS_VALIDATED, paid_at__isnull=False),
            ),
            rejected=Count("id", filter=Q(status=ConsumerReceipt.STATUS_REJECTED)),
            rebate_paid=Sum(
                "reward_amount",
                filter=Q(status=ConsumerReceipt.STATUS_VALIDATED, paid_at__isnull=False),
            ),
            purchase_total=Sum(Coalesce("ocr_amount", "amount")),
        )
        .order_by("-validated", "-submitted")
    )
    headers = [
        "Campaign",
        "Store",
        "Product",
        "Submitted",
        "Validated",
        "Paid",
        "Rejected",
        "Rebates Paid ($)",
        "Verified Retail Purchase ($)",
    ]
    rows: list[list[Any]] = []
    for row in grouped[:2000]:
        rows.append(
            [
                row.get("campaign__name") or "General",
                row.get("store_name") or "Unmapped store",
                row.get("product") or "",
                int(row.get("submitted") or 0),
                int(row.get("validated") or 0),
                int(row.get("paid") or 0),
                int(row.get("rejected") or 0),
                f"{float(row['rebate_paid']):.2f}" if row.get("rebate_paid") is not None else "0.00",
                f"{float(row['purchase_total']):.2f}" if row.get("purchase_total") is not None else "0.00",
            ]
        )
    return headers, rows


def _dataset_cohorts(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    preloaded_facts: list[dict[str, Any]] | None = None,
    preloaded_all_facts: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    """Retailer cohort rows + Visit #1/#2/#3/#4+ repeat-visit curve (ZERO PII)."""
    from recaps.cohort_analytics import build_cohort_matrix, build_repeat_visit_curve

    matrix = build_cohort_matrix(
        tenant_id,
        start,
        end,
        group_by="retailer",
        states=states,
        chains=chains,
        preloaded_facts=preloaded_facts,
    )
    curve = build_repeat_visit_curve(
        tenant_id,
        start,
        end,
        states=states,
        chains=chains,
        preloaded_all_facts=preloaded_all_facts,
    )
    headers = [
        "Section",
        "Cohort / Bucket",
        "Visits",
        "Unique Stores",
        "Consumers Sampled",
        "Units Sold",
        "Conversion %",
        "Avg Units / Demo",
        "OSA %",
        "Avg Shelf Price ($)",
        "POS Lift %",
        "First-Time Shoppers %",
    ]
    rows: list[list[Any]] = []
    for r in matrix.get("rows") or []:
        rows.append(
            [
                "Retailer Cohort",
                r.get("label") or "",
                int(r.get("visits") or 0),
                int(r.get("unique_stores") or 0),
                int(r.get("consumers") or 0),
                int(r.get("units_sold") or 0),
                r["conversion_pct"] if r.get("conversion_pct") is not None else "",
                r["avg_units_per_demo"] if r.get("avg_units_per_demo") is not None else "",
                r["osa_rate_pct"] if r.get("osa_rate_pct") is not None else "",
                f"{float(r['avg_shelf_price']):.2f}" if r.get("avg_shelf_price") is not None else "",
                r["pos_lift_pct"] if r.get("pos_lift_pct") is not None else "",
                "",
            ]
        )
    for b in curve.get("by_visit_ordinal") or []:
        rows.append(
            [
                "Repeat Visit Curve",
                b.get("label") or b.get("key") or "",
                int(b.get("visits") or 0),
                int(b.get("unique_stores") or 0),
                int(b.get("consumers") or 0),
                int(b.get("units_sold") or 0),
                b["conversion_pct"] if b.get("conversion_pct") is not None else "",
                b["avg_units_sold"] if b.get("avg_units_sold") is not None else "",
                "",
                "",
                "",
                b["first_time_pct"] if b.get("first_time_pct") is not None else "",
            ]
        )
    return headers, rows


def _dataset_inventory(tenant) -> tuple[list[str], list[list[Any]]]:
    """Client-safe market sample stock & runway snapshot (ZERO BA PII)."""
    from inventory.models import StorageStockItem
    from inventory.service import compute_stock_runway

    stock_items = list(
        StorageStockItem.objects.select_related("product")
        .filter(tenant=tenant)
        .order_by("market", "sku_label", "id")
    )
    runway_map = compute_stock_runway(tenant, stock_items)
    headers = [
        "Market",
        "Storage Location",
        "SKU",
        "Unit Type",
        "Qty On Hand",
        "Low Stock Threshold",
        "Upcoming Demos (60d)",
        "Est. Needed (60d)",
        "Weeks of Supply",
        "Projected Runout Date",
        "Status",
    ]
    rows: list[list[Any]] = []
    for item in stock_items:
        rw = runway_map.get(item.id) or {}
        wos = rw.get("estimated_weeks_of_supply")
        qty = int(item.quantity_on_hand or 0)
        threshold = int(item.low_stock_threshold or 0)
        if qty <= 0:
            status = "Out of Stock"
        elif (wos is not None and float(wos) <= 2.0) or (threshold > 0 and qty <= threshold):
            status = "Low Runway"
        else:
            status = "Healthy"
        rows.append(
            [
                item.market or "",
                item.storage_address or "",
                (item.product.name if item.product_id and item.product else item.sku_label) or "",
                item.unit_type or "cases",
                qty,
                threshold,
                int(rw.get("upcoming_demos_in_market") or 0),
                rw["estimated_cases_needed"] if rw.get("estimated_cases_needed") is not None else "",
                wos if wos is not None else "",
                rw.get("projected_runout_date") or "",
                status,
            ]
        )
    return headers, rows


def build_client_dataset_tables(
    tenant,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    datasets: list[str] | None = None,
) -> dict[str, tuple[list[str], list[list[Any]]]]:
    wanted = [d for d in (datasets or [k for k, _, _ in DATASET_SPECS]) if d in VALID_DATASETS]
    facts_consumers = {"recaps", "stores", "cohorts"}
    shared_all_facts: list[dict[str, Any]] | None = None
    shared_window_facts: list[dict[str, Any]] | None = None
    if len(facts_consumers.intersection(wanted)) >= 2:
        from recaps.explain_facts import recap_facts

        if "cohorts" in wanted:
            shared_all_facts = recap_facts(tenant.id, None, None)
            shared_window_facts = [
                f
                for f in shared_all_facts
                if (start is None or (f.get("day") is not None and f["day"] >= start))
                and (end is None or (f.get("day") is not None and f["day"] <= end))
            ]
        else:
            shared_window_facts = recap_facts(tenant.id, start, end)

    out: dict[str, tuple[list[str], list[list[Any]]]] = {}
    for ds in wanted:
        out[ds] = build_client_dataset_table(
            tenant,
            ds,
            start=start,
            end=end,
            states=states,
            chains=chains,
            preloaded_facts=shared_window_facts,
            preloaded_all_facts=shared_all_facts,
        )
    return out


def render_dataset_csv(headers: list[str], rows: list[list[Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    for row in rows:
        writer.writerow([_safe_csv_cell(v) for v in row])
    return buf.getvalue()


def build_full_brand_data_pack_xlsx(
    tenant,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> tuple[bytes, dict[str, int]]:
    """Build a formatted 6-sheet Excel (.xlsx) workbook with zero BA/shopper PII."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    # Remove default sheet after creating the first real sheet
    default_ws = wb.active
    tables = build_client_dataset_tables(
        tenant, start=start, end=end, states=states, chains=chains
    )
    counts: dict[str, int] = {}
    header_fill = PatternFill(start_color="14181F", end_color="14181F", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)

    for ds_key, tab_title, _desc in DATASET_SPECS:
        headers, rows = tables.get(ds_key, ([], []))
        ws = wb.create_sheet(title=tab_title[:31])
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="left", vertical="center")
        for row in rows:
            ws.append([_safe_csv_cell(v) for v in row])
        ws.freeze_panes = "A2"
        # Auto-size columns reasonably
        for col_idx, h in enumerate(headers, start=1):
            max_len = len(str(h))
            for r in rows[:100]:
                if col_idx - 1 < len(r):
                    max_len = max(max_len, len(str(r[col_idx - 1] or "")))
            col_letter = ws.cell(row=1, column=col_idx).column_letter
            ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 42)
        counts[tab_title] = len(rows)

    if default_ws is not None and len(wb.sheetnames) > 1:
        wb.remove(default_ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), counts


def is_provider_agency_only_user(user, tenant_id: int) -> bool:
    """True when ``user`` only belongs to ``tenant_id`` via an outside field agency
    (``WorkspaceMembership.PROVIDER_ROLES``) and holds no brand-side membership.
    Ignite staff/superusers are never treated as outside agency users."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
        return False
    from utils.graphql.permissions import email_grants_ignite_admin

    if email_grants_ignite_admin(getattr(user, "email", "") or ""):
        return False
    role_obj = getattr(user, "role", None)
    if role_obj and getattr(role_obj, "slug", "") == "spark-admin":
        return False

    from events.distributor_scope import is_distributor_scoped_user

    if is_distributor_scoped_user(user, tenant_id):
        return True

    from pilot.models import WorkspaceMembership

    active_roles = set(
        WorkspaceMembership.objects.filter(
            tenant_id=tenant_id,
            user=user,
            status=WorkspaceMembership.STATUS_ACTIVE,
        ).values_list("workspace_role", flat=True)
    )
    if not active_roles:
        return False
    if active_roles & WorkspaceMembership.BRAND_ROLES:
        return False
    return bool(active_roles & WorkspaceMembership.PROVIDER_ROLES)


def _request_user(info: strawberry.Info):
    request = getattr(info.context, "request", None)
    return getattr(request, "user", None) if request is not None else None


def _bi_feed_revoked_before_ts(tenant_id: int) -> float:
    """Latest revocation cutoff timestamp (epoch seconds) stored in WorkspaceAuditLog."""
    from pilot.models import WorkspaceAuditLog

    row = (
        WorkspaceAuditLog.objects.filter(
            tenant_id=tenant_id,
            category=BI_FEED_AUDIT_CATEGORY,
            action=BI_FEED_REVOKED_ACTION,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if row is None:
        return 0.0
    meta = row.metadata if isinstance(row.metadata, dict) else {}
    raw_ts = meta.get("revoked_before_ts")
    if raw_ts is not None:
        try:
            return float(raw_ts)
        except (TypeError, ValueError):
            pass
    return float(row.created_at.timestamp())


def revoke_bi_feed_tokens(tenant_id: int, *, actor=None) -> float:
    """Immediately invalidate all previously minted BI CSV feed tokens for ``tenant_id``."""
    from pilot.models import WorkspaceAuditLog

    cutoff = time.time()
    WorkspaceAuditLog.objects.create(
        tenant_id=int(tenant_id),
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        category=BI_FEED_AUDIT_CATEGORY,
        action=BI_FEED_REVOKED_ACTION,
        target_type="Tenant",
        target_id=str(int(tenant_id)),
        summary="Revoked active BI CSV feed tokens.",
        metadata={"revoked_before_ts": cutoff},
    )
    return cutoff


def mint_bi_feed_token(tenant_id: int, *, min_iat: float | None = None) -> str:
    iat = time.time()
    if min_iat is not None and iat <= min_iat:
        iat = min_iat + 0.001
    return signing.dumps(
        {"t": int(tenant_id), "v": 2, "iat": round(iat, 6)},
        salt=BI_FEED_SALT,
        compress=True,
    )


def verify_bi_feed_token(token: str) -> int | None:
    try:
        data = signing.loads(token, salt=BI_FEED_SALT, max_age=BI_FEED_MAX_AGE_SECONDS)
    except (signing.SignatureExpired, signing.BadSignature):
        return None
    if not isinstance(data, dict) or not data.get("t"):
        return None
    tid = int(data["t"])
    try:
        token_iat = float(data.get("iat") or 0.0)
    except (TypeError, ValueError):
        token_iat = 0.0
    try:
        revoked_before = _bi_feed_revoked_before_ts(tid)
    except Exception:  # noqa: BLE001
        logger.warning("BI feed revocation lookup failed tenant=%s", tid, exc_info=True)
        return None
    if revoked_before > 0.0 and token_iat <= revoked_before:
        return None
    return tid


@strawberry.type
class BiDatasetDescriptor:
    key: str
    label: str
    description: str
    url_path: str


@strawberry.type
class ClientSheetSyncConfig:
    sheet_url: str
    service_account_email: str
    configured: bool
    available_tabs: list[str]
    datasets: list[BiDatasetDescriptor]


@strawberry.type
class ClientSheetSyncResult:
    ok: bool
    message: str
    sheet_url: str = ""
    tabs_synced: int = 0
    total_rows: int = 0


@strawberry.type
class BrandDataPackExportResult:
    ok: bool
    message: str = ""
    filename: str = ""
    mime_type: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    is_base64: bool = True
    content: str = ""
    total_rows: int = 0


@strawberry.type
class BiFeedTokenResult:
    ok: bool
    message: str = ""
    token: str = ""
    expires_at: str = ""
    datasets: list[BiDatasetDescriptor] = strawberry.field(default_factory=list)


@strawberry.type
class PhotoAlbumShareResult:
    ok: bool
    message: str = ""
    token: str = ""
    url_path: str = ""
    photo_count: int = 0
    expires_at: str = ""


@strawberry.type
class DataPortabilityQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client_sheet_sync_config(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> ClientSheetSyncConfig | None:
        from recaps.explain_schema import _scope
        from recaps.recap_sheet_export import SERVICE_ACCOUNT_EMAIL
        from tenants.models import Tenant

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return None
        from utils.db import run_offthread

        from events.distributor_scope import works_shifts_only

        user = _request_user(info)
        if not is_staff and (
            await run_offthread(is_provider_agency_only_user, user, target)
            or await run_offthread(works_shifts_only, getattr(user, "pk", 0), target)
        ):
            return None

        def _load():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return None
            url = (getattr(tenant, "recap_export_sheet_url", None) or "").strip()
            return ClientSheetSyncConfig(
                sheet_url=url,
                service_account_email=SERVICE_ACCOUNT_EMAIL,
                configured=bool(url),
                available_tabs=[tab for _, tab, _ in DATASET_SPECS],
                datasets=[
                    BiDatasetDescriptor(
                        key=key,
                        label=tab,
                        description=desc,
                        url_path=f"/api/exports/v1/{key}.csv",
                    )
                    for key, tab, desc in DATASET_SPECS
                ],
            )

        return await sync_to_async(_load, thread_sensitive=True)()


@strawberry.type
class DataPortabilityMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def save_client_sheet_sync_url(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        sheet_url: str,
    ) -> ClientSheetSyncResult:
        from recaps.explain_schema import _scope
        from tenants.models import Tenant
        from utils.sheets_mirror import extract_sheet_id

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return ClientSheetSyncResult(ok=False, message="Not authorized for this brand.")
        from utils.db import run_offthread

        if not is_staff and await run_offthread(
            is_provider_agency_only_user, _request_user(info), target
        ):
            return ClientSheetSyncResult(
                ok=False,
                message="Outside field agencies cannot configure brand-consolidated Google Sheets exports.",
            )

        clean_url = (sheet_url or "").strip()
        if clean_url and not extract_sheet_id(clean_url):
            return ClientSheetSyncResult(
                ok=False,
                message="Paste a valid Google Sheets URL (https://docs.google.com/spreadsheets/d/...).",
            )

        def _save():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return ClientSheetSyncResult(ok=False, message="Brand not found.")
            tenant.recap_export_sheet_url = clean_url or None
            tenant.save(update_fields=["recap_export_sheet_url"])
            return ClientSheetSyncResult(
                ok=True,
                message="Google Sheet link saved." if clean_url else "Google Sheet link cleared.",
                sheet_url=clean_url,
            )

        return await sync_to_async(_save, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def trigger_client_sheet_sync(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        sheet_url: str | None = None,
    ) -> ClientSheetSyncResult:
        from recaps.explain_schema import _scope
        from recaps.recap_sheet_export import sync_client_brand_sheet
        from tenants.models import Tenant

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return ClientSheetSyncResult(ok=False, message="Not authorized for this brand.")
        from utils.db import run_offthread

        if not is_staff and await run_offthread(
            is_provider_agency_only_user, _request_user(info), target
        ):
            return ClientSheetSyncResult(
                ok=False,
                message="Outside field agencies cannot sync brand-consolidated POS or rebate datasets.",
            )

        def _sync():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return ClientSheetSyncResult(ok=False, message="Brand not found.")
            res = sync_client_brand_sheet(tenant, sheet_url=(sheet_url or "").strip() or None)
            if not res.get("ok"):
                return ClientSheetSyncResult(
                    ok=False,
                    message=str(res.get("detail") or res.get("error") or "Sheet sync failed."),
                    sheet_url=(sheet_url or tenant.recap_export_sheet_url or ""),
                )
            return ClientSheetSyncResult(
                ok=True,
                message=f"Synced {res.get('tabs_synced', 0)} tabs ({res.get('total_rows', 0):,} rows) to Google Sheets.",
                sheet_url=(sheet_url or tenant.recap_export_sheet_url or ""),
                tabs_synced=int(res.get("tabs_synced") or 0),
                total_rows=int(res.get("total_rows") or 0),
            )

        return await run_offthread(_sync)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_full_brand_data_pack(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> BrandDataPackExportResult:
        from recaps.explain_schema import _scope
        from tenants.models import Tenant

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return BrandDataPackExportResult(ok=False, message="Not authorized for this brand.")
        from utils.db import run_offthread

        if not is_staff and await run_offthread(
            is_provider_agency_only_user, _request_user(info), target
        ):
            return BrandDataPackExportResult(
                ok=False,
                message="Outside field agencies cannot export brand-consolidated data packs.",
            )
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)

        def _export():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return BrandDataPackExportResult(ok=False, message="Brand not found.")
            raw_bytes, counts = build_full_brand_data_pack_xlsx(
                tenant, start=start_d, end=end_d, states=states, chains=chains
            )
            security_log.note(rows=sum(counts.values()))
            slug = (tenant.slug or "brand").strip() or "brand"
            stamp = timezone.localdate().isoformat()
            return BrandDataPackExportResult(
                ok=True,
                message=f"Exported {len(counts)} tabs ({sum(counts.values()):,} rows).",
                filename=f"{slug}-spark-data-pack-{stamp}.xlsx",
                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                is_base64=True,
                content=base64.b64encode(raw_bytes).decode("ascii"),
                total_rows=sum(counts.values()),
            )

        try:
            return await run_offthread(_export)
        except Exception as exc:  # noqa: BLE001
            logger.exception("exportFullBrandDataPack failed tenant=%s: %s", target, exc)
            return BrandDataPackExportResult(
                ok=False, message="Could not build Excel data pack right now."
            )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def mint_bi_feed_token(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        revoke_previous: bool = False,
    ) -> BiFeedTokenResult:
        from recaps.explain_schema import _scope

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return BiFeedTokenResult(ok=False, message="Not authorized for this brand.")
        user = _request_user(info)
        from utils.db import run_offthread

        if not is_staff and await run_offthread(
            is_provider_agency_only_user, user, target
        ):
            return BiFeedTokenResult(
                ok=False,
                message="Outside field agencies cannot mint brand-consolidated BI CSV feed links.",
            )

        def _mint():
            min_iat: float | None = None
            if revoke_previous:
                min_iat = revoke_bi_feed_tokens(target, actor=user)
            return mint_bi_feed_token(target, min_iat=min_iat)

        token = await run_offthread(_mint)
        expires_at = (timezone.now() + timedelta(days=365)).isoformat()
        return BiFeedTokenResult(
            ok=True,
            message=(
                "Previous BI feed links revoked and new read-only links generated."
                if revoke_previous
                else "Read-only BI CSV feed links generated."
            ),
            token=token,
            expires_at=expires_at,
            datasets=[
                BiDatasetDescriptor(
                    key=key,
                    label=tab,
                    description=desc,
                    url_path=f"/api/exports/v1/{key}.csv?token={token}",
                )
                for key, tab, desc in DATASET_SPECS
            ],
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def revoke_bi_feed_tokens(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> BiFeedTokenResult:
        from recaps.explain_schema import _scope

        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return BiFeedTokenResult(ok=False, message="Not authorized for this brand.")
        user = _request_user(info)
        from utils.db import run_offthread

        if not is_staff and await run_offthread(
            is_provider_agency_only_user, user, target
        ):
            return BiFeedTokenResult(
                ok=False,
                message="Outside field agencies cannot manage brand-consolidated BI feed links.",
            )

        await run_offthread(revoke_bi_feed_tokens, target, actor=user)
        return BiFeedTokenResult(
            ok=True,
            message="All previously generated BI CSV feed links have been revoked.",
            token="",
            expires_at="",
            datasets=[],
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_photo_album_share_link(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        photo_ids: list[str],
        title: str = "",
        note: str = "",
    ) -> PhotoAlbumShareResult:
        from brand_insights.photo_wall import resolve_deck_photos
        from recaps.explain_schema import _scope
        from tenants.models import Tenant

        target, _staff = await _scope(info, tenant_id)
        if target is None:
            return PhotoAlbumShareResult(ok=False, message="Not authorized for this brand.")
        clean_ids = [str(pid).strip() for pid in (photo_ids or []) if str(pid).strip()][:48]
        if not clean_ids:
            return PhotoAlbumShareResult(
                ok=False, message="Select at least one photo to create a shareable album."
            )

        def _mint():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return PhotoAlbumShareResult(ok=False, message="Brand not found.")
            validated_ids, _photos = resolve_deck_photos(
                target, requested_photo_ids=clean_ids, max_photos=48
            )
            if not validated_ids:
                return PhotoAlbumShareResult(
                    ok=False, message="No approved photos matched your selection."
                )
            now = timezone.now()
            payload = {
                "t": int(target),
                "ids": [str(pid) for pid in validated_ids],
                "title": (title or f"{tenant.name} Field Photo Album").strip()[:140],
                "note": (note or "").strip()[:500],
                "createdAt": now.isoformat(),
            }
            tok = signing.dumps(payload, salt=PHOTO_ALBUM_SALT, compress=True)
            expires = (now + timedelta(days=90)).isoformat()
            return PhotoAlbumShareResult(
                ok=True,
                message=f"Curated photo album link ready ({len(validated_ids)} photos).",
                token=tok,
                url_path=f"/photo-album/{tok}",
                photo_count=len(validated_ids),
                expires_at=expires,
            )

        from utils.db import run_offthread

        try:
            return await run_offthread(_mint)
        except Exception as exc:  # noqa: BLE001
            logger.exception("createPhotoAlbumShareLink failed tenant=%s: %s", target, exc)
            return PhotoAlbumShareResult(
                ok=False, message="Could not create photo album link right now."
            )
