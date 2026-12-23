"""Comprehensive unit, ORM SQL-compile & integration tests for Track C Intelligence & Workflows:
- C1: Voice intelligence aggregation (objections, purchase intent, competitors) + 5 weekly BrandInsight detectors
- C2: 4 new brand-safe Spark MCP / Ask Spark tools + 4 Ignite Admin cross-brand Ops tools & strict isolation
- C3: Cohorts & Inventory BI export datasets, distributor scoping (UserDistributor), optional-time reschedule,
      web/client Announcements visibility, and Demo Costs receipt evidence links.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from announcements.models import Announcement
from brand_chat import admin_ops_tools, tools as chat_tools
from brand_chat.dates import system_prompt
from brand_insights import detectors as insight_detectors
from brand_insights import weekly_detectors
from events.client_reschedule import (
    RescheduleError,
    reschedule_event_sync,
    reschedule_request_sync,
)
from events.distributor_scope import (
    event_distributor_q,
    is_distributor_scoped_user,
    recap_distributor_q,
    user_distributor_ids,
)
from events.models import Distributor, Event, Request, RequestType, UserDistributor
from inventory.models import StorageStockItem
from pilot.actions import eligible_stores_for_insight
from pilot.models import CanonicalVisit
from pilot.permissions import resolve_workspace_access
from recaps.data_portability import (
    BRAND_ONLY_DATASETS,
    DATASET_SPECS,
    VALID_DATASETS,
    build_client_dataset_table,
)
from recaps.models import CustomRecap
from recaps.voice_intelligence import aggregate_voice_intelligence_rows
from spark_mcp import tools as mcp_tools
from tenants.models import Role, Tenant, TenantedUser

User = get_user_model()


# ─── C1: Voice Intelligence & Weekly Detectors ────────────────────


def test_voice_intelligence_aggregates_objections_intent_competitors_and_slices():
    rows = [
        {
            "retailer": "Kroger",
            "state_code": "TX",
            "event_date": "2026-11-20",
            "skus": ["Mango Chili", "Berry Lime"],
            "extract": {
                "objections": ["Price too high", "Too spicy"],
                "competitor_products": ["Poppi", "Olipop"],
                "themes": ["Refreshing flavor", "Price sensitivity"],
                "purchase_intent": "likely",
                "quotes": ["Loved the Mango Chili but $3.99 feels steep."],
            },
        },
        {
            "retailer": "Kroger",
            "state_code": "TX",
            "event_date": "2026-11-22",
            "skus": ["Mango Chili"],
            "extract": {
                "objections": ["price too high"],
                "competitor_products": ["Poppi"],
                "themes": ["Refreshing flavor"],
                "purchase_intent": "mixed",
                "quotes": ["Picked up a 4-pack after tasting."],
            },
        },
        {
            "retailer": "Whole Foods",
            "state_code": "CA",
            "event_date": "2026-11-25",
            "skus": ["Berry Lime"],
            "extract": {
                "objections": ["Never heard of brand"],
                "competitor_products": ["Spindrift"],
                "themes": ["Clean ingredients"],
                "purchase_intent": "unlikely",
                "quotes": [],
            },
        },
    ]

    result = aggregate_voice_intelligence_rows(rows)
    assert result["recaps_analyzed"] == 3
    assert result["purchase_intent"]["likely"] == 1
    assert result["purchase_intent"]["mixed"] == 1
    assert result["purchase_intent"]["unlikely"] == 1
    # Counts with their base, never a share, in what AI apps and briefs read.
    assert "likely_pct" not in result["purchase_intent"]
    assert "recaps, not shoppers" in result["purchase_intent"]["basis"]
    kroger = next(r for r in result["by_retailer"] if r["label"] == "Kroger")
    assert (kroger["likely_recaps"], kroger["intent_recaps"]) == (1, 2)
    assert "likely_pct" not in kroger

    top_obj = result["top_objections"][0]
    assert top_obj["label"].lower() == "price too high"
    assert top_obj["count"] == 2
    assert "Kroger" in top_obj["top_retailers"]
    assert "TX" in top_obj["top_markets"]
    assert "Mango Chili" in top_obj["top_skus"]

    top_comp = result["top_competitors"][0]
    assert top_comp["label"] == "Poppi"
    assert top_comp["count"] == 2

    assert any(s["label"] == "Mango Chili" for s in result["by_sku"])
    assert any(r["label"] == "Kroger" for r in result["by_retailer"])
    assert any(m["label"] == "TX" for m in result["by_market"])


def test_weekly_detectors_register_codes_and_eligible_stores_skip_non_store_prefixes():
    assert insight_detectors.CODE_MSRP_PRICE_DRIFT == "msrp_price_drift"
    assert insight_detectors.CODE_SKU_RETAILER_MISMATCH in insight_detectors.GO_BACK_CODES
    assert insight_detectors.CODE_STORE_FATIGUE_REBOOK in insight_detectors.GO_BACK_CODES
    assert insight_detectors.CODE_MARKET_STOCK_RUNWAY == "market_stock_runway"
    assert insight_detectors.CODE_REBATE_BUDGET_CAP == "rebate_budget_cap"

    for prefix_key in ("market:TX", "sku:12", "rebate:99", "cadence:repeat"):
        fake_insight = SimpleNamespace(
            scope_key=prefix_key,
            code=insight_detectors.CODE_MARKET_STOCK_RUNWAY,
            evidence={},
        )
        assert eligible_stores_for_insight(fake_insight) == []


def test_msrp_price_drift_and_sku_retailer_mismatch_detectors():
    today = date(2026, 12, 7)
    week_start = date(2026, 12, 1)
    week_end = date(2026, 12, 7)
    fake_tenant = SimpleNamespace(id=1, name="TrackC Brand")

    with (
        patch("tenants.models.Tenant.objects.filter") as mock_tenant_filter,
        patch("tenants.brand_kit.effective_target_msrp", return_value=3.00),
        patch("recaps.shelf_voice_hub.build_shelf_voice_hub") as mock_hub,
        patch("recaps.sku_scorecard._compute_scorecard_sync") as mock_sku,
    ):
        mock_tenant_filter.return_value.first.return_value = fake_tenant
        mock_hub.return_value = {
            "median_price": 3.00,
            "stores": [
                {
                    "store_key": "store-kroger-1",
                    "store_label": "Kroger #101",
                    "retailer": "Kroger",
                    "state_code": "TX",
                    "latest_price": 3.99,
                }
            ],
        }
        drift = weekly_detectors.detect_msrp_price_drift(1, today, week_start, week_end)
        assert len(drift) == 1
        assert drift[0][0].code == insight_detectors.CODE_MSRP_PRICE_DRIFT
        assert drift[0][0].scope_key == "store:store-kroger-1"

        mock_sku.return_value = SimpleNamespace(
            items=[
                SimpleNamespace(
                    product_id="55",
                    product_name="Mango Chili",
                    demos_count=6,
                    conversion_pct=32.0,
                    top_retailers=["HEB", "Kroger"],
                ),
                SimpleNamespace(
                    product_id="56",
                    product_name="Plain Citrus",
                    demos_count=6,
                    conversion_pct=12.0,
                    top_retailers=["Kroger"],
                ),
            ]
        )
        mismatch = weekly_detectors.detect_sku_retailer_mismatch(
            1, today, week_start, week_end
        )
        assert len(mismatch) == 1
        assert mismatch[0][0].code == insight_detectors.CODE_SKU_RETAILER_MISMATCH
        assert mismatch[0][0].scope_key == "sku:55"


# ─── C2: Spark MCP + Admin Ops Ask Spark Tools & Isolation ────────


def test_mcp_and_chat_tools_isolation_and_new_tools():
    expected_new = {
        "get_sku_scorecard",
        "get_cohort_and_repeat_curves",
        "get_sample_stock_runway",
        "get_rebates_summary",
        "get_store_signals",
        "get_budget_pacing_and_roi_leaderboard",
        "get_buyer_report_and_merchandising_lift",
        "get_store_dossier_and_coverage",
    }
    assert expected_new.issubset(set(mcp_tools.TOOLS.keys()))
    assert expected_new.issubset(set(chat_tools.CHAT_TOOLS.keys()))
    assert expected_new.issubset(set(chat_tools._TOOL_DEEP_LINKS.keys()))
    assert "list_pending_approvals" not in mcp_tools.TOOLS

    ops_names = set(chat_tools.ADMIN_OPS_TOOLS.keys())
    assert ops_names == {
        "ops_unstaffed_weekend_shifts",
        "ops_recap_sla_breaches",
        "ops_low_stock_runway_portfolio",
        "ops_overdue_kits_and_compliance_queue",
        "ops_ba_schedule_conflicts",
        "ops_clean_recap_triage_queue",
        "ops_ba_reliability_lookup",
        "ops_unbilled_revenue_summary",
        "ops_ai_spend_status",
    }
    # Admin Ops tools MUST NEVER leak into brand MCP or client-facing openai_tools()
    assert ops_names.isdisjoint(set(mcp_tools.TOOLS.keys()))
    assert ops_names.isdisjoint(set(chat_tools.CHAT_TOOLS.keys()))

    client_tool_defs = chat_tools.openai_tools(is_admin=False)
    client_tool_names = {t["function"]["name"] for t in client_tool_defs}
    admin_tool_names = {t["function"]["name"] for t in chat_tools.openai_tools(is_admin=True)}
    assert ops_names.isdisjoint(client_tool_names)
    assert ops_names.issubset(admin_tool_names)
    for tdef in client_tool_defs:
        params = tdef["function"]["parameters"]
        assert tdef["function"]["strict"] is True
        assert params["additionalProperties"] is False
        assert not any("tenant" in k or "brand" in k for k in params["properties"])

    # Non-admin call to any admin ops tool is strictly refused
    ctx = mcp_tools.ToolContext(tenant_id=1, tenant_name="Test Brand", user_id=1, connection=None)
    for ops_tool_name in ("ops_recap_sla_breaches", "ops_clean_recap_triage_queue"):
        payload, rows, ok = chat_tools.run(ctx, ops_tool_name, {}, is_admin=False)
        assert ok is False
        assert rows == 0
        assert ops_tool_name in payload["error"]

    # Client portal host/origin detection prevents Ops tools from activating on client.igniteproductions.co
    req_client = SimpleNamespace(
        META={"HTTP_ORIGIN": "https://client.igniteproductions.co", "HTTP_HOST": "api.igniteproductions.co"},
        headers={},
    )
    req_admin = SimpleNamespace(
        META={"HTTP_ORIGIN": "https://admin.igniteproductions.co", "HTTP_HOST": "api.igniteproductions.co"},
        headers={},
    )
    assert admin_ops_tools.is_client_portal_request(req_client) is True
    assert admin_ops_tools.is_client_portal_request(req_admin) is False

    ops_prompt = system_prompt("Test Brand", date(2026, 12, 7), is_admin=True, ops_mode=True)
    assert "Ignite Ops" in ops_prompt


def test_track_c_orm_queries_compile_cleanly():
    """Fast local SQL compilation check for every new ORM query (AGENTS.md invariant)."""
    for qs in (
        UserDistributor.objects.select_related("user", "distributor").filter(
            distributor__tenant_id=1
        ),
        Event.objects.filter(event_distributor_q([1, 2])),
        CustomRecap.objects.filter(recap_distributor_q([1, 2])),
        Announcement.objects.select_related("created_by").filter(
            tenant_id__in=[1],
            published_at__isnull=False,
            audience__in=("all_clients", "all"),
        ),
        CanonicalVisit.objects.prefetch_related(
            "cost_lines__evidence_links__recap_file"
        ),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()


# ─── C3: BI Exports, Distributor Scoping & Optional-Time Reschedule ─


@pytest.mark.django_db(transaction=True)
def test_bi_exports_include_cohorts_and_inventory_datasets():
    assert "cohorts" in VALID_DATASETS
    assert "inventory" in VALID_DATASETS
    assert "inventory" in BRAND_ONLY_DATASETS
    assert len(DATASET_SPECS) == 8

    admin_role, _ = Role.objects.get_or_create(slug="spark-admin", defaults={"name": "Admin"})
    admin_user = User.objects.create_user(
        username="bi_owner_c3", email="bi@igniteproductions.co", password="pw", role=admin_role, is_staff=True
    )
    tenant = Tenant.objects.create(
        name="TrackC Brand", slug="trackc-brand", created_by=admin_user
    )
    StorageStockItem.objects.create(
        tenant=tenant,
        market="Austin",
        storage_address="Austin, TX",
        sku_label="Mango Chili 12pk",
        unit_type=StorageStockItem.UNIT_CASES,
        quantity_on_hand=3,
        low_stock_threshold=5,
    )

    c_headers, c_rows = build_client_dataset_table(tenant, "cohorts")
    assert "Section" in c_headers
    assert "Conversion %" in c_headers
    assert isinstance(c_rows, list)

    i_headers, i_rows = build_client_dataset_table(tenant, "inventory")
    assert "Weeks of Supply" in i_headers
    assert len(i_rows) == 1
    assert i_rows[0][0] == "Austin"
    assert i_rows[0][-1] == "Low Runway"


@pytest.mark.django_db(transaction=True)
def test_distributor_scope_blocks_writes_and_consolidated_costs():
    client_role, _ = Role.objects.get_or_create(slug="client", defaults={"name": "Client"})
    admin_role, _ = Role.objects.get_or_create(slug="spark-admin", defaults={"name": "Admin"})

    admin_user = User.objects.create_user(
        username="admin_c3", email="admin@igniteproductions.co", password="pw", role=admin_role, is_staff=True
    )
    broker_user = User.objects.create_user(
        username="broker_c3", email="broker@unfi.com", password="pw", role=client_role
    )
    tenant = Tenant.objects.create(
        name="Broker Brand", slug="broker-brand", created_by=admin_user
    )
    TenantedUser.objects.create(user=broker_user, tenant=tenant, is_active=True)
    dist = Distributor.objects.create(name="UNFI West", tenant=tenant, created_by=admin_user)
    UserDistributor.objects.create(
        name="broker@unfi.com · UNFI West",
        user=broker_user,
        distributor=dist,
        created_by=admin_user,
    )

    assert user_distributor_ids(admin_user, tenant.id) is None
    assert user_distributor_ids(broker_user, tenant.id) == [dist.id]
    assert is_distributor_scoped_user(broker_user, tenant.id) is True

    with pytest.raises(PermissionError, match="Distributor accounts"):
        resolve_workspace_access(broker_user, tenant=tenant)


@pytest.mark.django_db(transaction=True)
def test_reschedule_event_and_request_preserve_hours_when_omitted():
    admin_role, _ = Role.objects.get_or_create(slug="spark-admin", defaults={"name": "Admin"})
    admin_user = User.objects.create_user(
        username="admin_resch", email="ops@igniteproductions.co", password="pw", role=admin_role, is_staff=True
    )
    tenant = Tenant.objects.create(
        name="Resch Brand", slug="resch-brand", created_by=admin_user
    )

    future_day = timezone.localdate() + timedelta(days=5)
    target_day = timezone.localdate() + timedelta(days=8)
    start_dt = datetime(future_day.year, future_day.month, future_day.day, 17, 0, tzinfo=dt_tz.utc)
    end_dt = datetime(future_day.year, future_day.month, future_day.day, 20, 0, tzinfo=dt_tz.utc)

    event = Event.objects.create(
        name="HEB Sampling",
        tenant=tenant,
        date=start_dt,
        start_time=start_dt,
        end_time=end_dt,
        created_by=admin_user,
    )
    outcome = reschedule_event_sync(
        event_id=event.id,
        actor=admin_user,
        is_admin=True,
        date=target_day.isoformat(),
    )
    assert outcome.new_start.date() == target_day
    assert outcome.new_end > outcome.new_start

    req_type = RequestType.objects.create(
        name="Retail Demo",
        tenant=tenant,
        created_by=admin_user,
    )
    req = Request.objects.create(
        tenant=tenant,
        request_type=req_type,
        date=start_dt,
        start_time=start_dt,
        end_time=end_dt,
        created_by=admin_user,
    )
    moved_req, _zone, _os, _oe, new_s, new_e = reschedule_request_sync(
        request_id=req.id,
        actor=admin_user,
        is_admin=True,
        date=target_day.isoformat(),
    )
    assert moved_req.id == req.id
    assert new_s.date() == target_day
    assert new_e > new_s

    # Past date is refused cleanly
    with pytest.raises(RescheduleError):
        reschedule_request_sync(
            request_id=req.id,
            actor=admin_user,
            is_admin=True,
            date=(timezone.localdate() - timedelta(days=2)).isoformat(),
        )


# ─── Wave 20 Track B2: Fatigued Doors, 5 New Ask Spark Tools & Triage 2.0 ──


def test_wave20_repeat_visit_curve_detects_and_ranks_fatigued_doors_and_sdl():
    from config.schema_client import schema_clients
    from recaps.cohort_analytics import compute_repeat_visit_curve_from_rows

    rows = []
    # Store 1: 4 visits, conversion drops 40% -> 20% (20.0 pp drop, base=100)
    for idx, (day_off, units) in enumerate([(0, 42), (28, 38), (56, 22), (84, 18)]):
        rows.append(
            {
                "recap_key": f"C1{idx}",
                "store_key": "s101",
                "store": "Whole Foods Lamar",
                "banner": "Whole Foods",
                "city": "Austin",
                "state": "TX",
                "day": date(2026, 7, 1) + timedelta(days=day_off),
                "in_window": idx >= 2,
                "consumers": 100,
                "units": units,
                "base": 100,
            }
        )
    # Store 2: 4 visits, conversion drops 35% -> 28% (7.0 pp drop)
    for idx, (day_off, units) in enumerate([(0, 36), (28, 34), (56, 29), (84, 27)]):
        rows.append(
            {
                "recap_key": f"C2{idx}",
                "store_key": "s102",
                "store": "Sprouts Mueller",
                "banner": "Sprouts",
                "city": "Austin",
                "state": "TX",
                "day": date(2026, 7, 2) + timedelta(days=day_off),
                "in_window": True,
                "consumers": 100,
                "units": units,
                "base": 100,
            }
        )
    # Store 3: 4 visits, no conversion base (<10), but avg units drop 20.0 -> 14.0 (<= 80%)
    for idx, (day_off, units) in enumerate([(0, 22), (28, 18), (56, 15), (84, 13)]):
        rows.append(
            {
                "recap_key": f"C3{idx}",
                "store_key": "s103",
                "store": "H-E-B Hancock",
                "banner": "H-E-B",
                "city": "Austin",
                "state": "TX",
                "day": date(2026, 7, 3) + timedelta(days=day_off),
                "in_window": True,
                "consumers": None,
                "units": units,
                "base": None,
            }
        )
    # Store 4: Only 3 visits -> excluded (< 4 visits)
    for idx, (day_off, units) in enumerate([(0, 50), (28, 45), (56, 10)]):
        rows.append(
            {
                "recap_key": f"C4{idx}",
                "store_key": "s104",
                "store": "Short History Market",
                "banner": "Market",
                "day": date(2026, 7, 4) + timedelta(days=day_off),
                "in_window": True,
                "consumers": 100,
                "units": units,
                "base": 100,
            }
        )
    # Store 5: 4 visits, all outside window -> excluded
    for idx, (day_off, units) in enumerate([(0, 45), (28, 45), (56, 15), (84, 15)]):
        rows.append(
            {
                "recap_key": f"C5{idx}",
                "store_key": "s105",
                "store": "Out Of Window Mart",
                "banner": "Mart",
                "day": date(2026, 1, 1) + timedelta(days=day_off),
                "in_window": False,
                "consumers": 100,
                "units": units,
                "base": 100,
            }
        )
    # Store 6: 4 visits, compounding upward -> excluded
    for idx, (day_off, units) in enumerate([(0, 20), (28, 24), (56, 30), (84, 34)]):
        rows.append(
            {
                "recap_key": f"C6{idx}",
                "store_key": "s106",
                "store": "Compounding Grocer",
                "banner": "Grocer",
                "day": date(2026, 7, 5) + timedelta(days=day_off),
                "in_window": True,
                "consumers": 100,
                "units": units,
                "base": 100,
            }
        )

    res = compute_repeat_visit_curve_from_rows(rows)
    fatigued = res["fatigued_stores"]
    assert [f["store_key"] for f in fatigued] == ["s101", "s102", "s103"]
    assert fatigued[0]["visits"] == 4
    assert fatigued[0]["early_conversion_pct"] == 40.0
    assert fatigued[0]["recent_conversion_pct"] == 20.0
    assert fatigued[0]["conversion_drop_pp"] == 20.0
    assert fatigued[0]["early_avg_units"] == 40.0
    assert fatigued[0]["recent_avg_units"] == 20.0
    assert fatigued[2]["conversion_drop_pp"] is None
    assert fatigued[2]["early_avg_units"] == 20.0
    assert fatigued[2]["recent_avg_units"] == 14.0

    sdl = schema_clients.as_str()
    assert "type FatiguedStoreItem" in sdl
    assert "fatiguedStores: [FatiguedStoreItem!]!" in sdl


def test_wave20_cost_bucket_totals_and_sku_scorecard_enrichment():
    from recaps.sku_scorecard import (
        SkuFeedbackTheme,
        SkuRetailerPerformance,
        SkuScorecardItem,
        TenantSkuScorecard,
    )

    # 1. _cost_bucket_totals computes real cost_per_sample & cost_per_observed_unit
    rollups_from_costs = [
        {
            "visit_count": 2,
            "complete_visit_count": 2,
            "incomplete_visit_count": 0,
            "total_cost": "500.00",
            "known_total_cost": "500.00",
            "supported_cost": "500.00",
            "invoiced_cost": "500.00",
            "paid_cost": "500.00",
            "estimated_cost": "0.00",
            "has_incomplete_costs": False,
            "cost_per_sample": "1.00",  # implies 500 samples
            "cost_per_observed_unit": "10.00",  # implies 50 units
        },
        {
            "visit_count": 2,
            "complete_visit_count": 2,
            "incomplete_visit_count": 0,
            "total_cost": "300.00",
            "known_total_cost": "300.00",
            "supported_cost": "300.00",
            "invoiced_cost": "300.00",
            "paid_cost": "300.00",
            "estimated_cost": "0.00",
            "has_incomplete_costs": False,
            "cost_per_sample": "2.00",  # implies 150 samples
            "cost_per_observed_unit": "6.00",  # implies 50 units
        },
    ]
    totals = mcp_tools._cost_bucket_totals(rollups_from_costs)
    assert totals["total_cost"] == "800.00"
    assert totals["cost_per_sample"] == "1.23"  # 800 / 650
    assert totals["cost_per_observed_unit"] == "8.00"  # 800 / 100

    # Incomplete row keeps total_cost, cost_per_sample, cost_per_observed_unit None
    incomplete_totals = mcp_tools._cost_bucket_totals(
        [
            {
                **rollups_from_costs[0],
                "incomplete_visit_count": 1,
                "has_incomplete_costs": True,
                "total_cost": None,
            }
        ]
    )
    assert incomplete_totals["total_cost"] is None
    assert incomplete_totals["cost_per_sample"] is None
    assert incomplete_totals["cost_per_observed_unit"] is None

    # 2. get_sku_scorecard exposes conversion_delta_pp, units_delta_pct,
    #    conversion_sampled_base, and cached TenantCommentInsight SKU themes (no LLM)
    fake_sc = TenantSkuScorecard(
        items=[
            SkuScorecardItem(
                product_id="55",
                product_name="Mango Chili",
                category="Beverage",
                demos_count=6,
                samples_count=240,
                units_sold=72,
                units_per_demo=12.0,
                conversion_pct=30.0,
                first_time_pct=65.0,
                conversion_sampled_base=240,
                conversion_delta_pp=4.5,
                units_delta_pct=18.2,
                themes_source="deterministic",
                feedback_themes=[
                    SkuFeedbackTheme(
                        category="taste",
                        label="Taste & refreshment",
                        sentiment="positive",
                        mention_count=5,
                        quote="Crisp mango finish.",
                    )
                ],
                top_retailers=[
                    SkuRetailerPerformance(
                        retailer_name="H-E-B",
                        demos_count=4,
                        samples_count=160,
                        units_sold=52,
                        conversion_pct=32.5,
                    )
                ],
            )
        ],
        total_skus=1,
        total_demos=6,
        total_samples=240,
        total_units_sold=72,
    )
    ctx = mcp_tools.ToolContext(tenant_id=1, tenant_name="Test Brand", user_id=1, connection=None)
    cached_theme_payload = {
        "55": [
            {
                "category": "taste",
                "label": "Bright citrus heat",
                "sentiment": "positive",
                "mention_count": 9,
                "quote": "Loved the subtle chili kick.",
            }
        ]
    }
    with (
        patch("recaps.sku_scorecard._compute_scorecard_sync", return_value=fake_sc) as mock_sc,
        patch("spark_mcp.tools._cached_sku_themes_by_pid", return_value=cached_theme_payload),
    ):
        payload, n = mcp_tools.get_sku_scorecard(ctx, {})
    assert n == 1
    assert mock_sc.call_args.kwargs["skip_ai_themes"] is True
    sku_row = payload["skus"][0]
    assert sku_row["conversion_sampled_base"] == 240
    assert sku_row["conversion_delta_pp"] == 4.5
    assert sku_row["units_delta_pct"] == 18.2
    assert sku_row["themes_source"] == "cached_ai"
    assert sku_row["feedback_themes"][0]["label"] == "Bright citrus heat"


def test_wave20_five_new_ask_spark_tools_and_cost_isolation():
    from decimal import Decimal

    from brand_insights.roi_pacing import LeaderboardRow, PacingSummary
    from events.admin_payloads import AccountMapCoverageData
    from recaps.ops_clean_queue import OpsCleanRecapTenantGroupType
    from recaps.store_profile import StoreProfile, StoreTotals

    ctx = mcp_tools.ToolContext(tenant_id=10, tenant_name="Alpha Brew", user_id=2, connection=None)
    dist_ctx = mcp_tools.ToolContext(
        tenant_id=10, tenant_name="Alpha Brew", user_id=2, connection=None, distributor_ids=[7]
    )

    # 1. get_store_signals filters by signal_type/state/chain and scrubs emails/phones
    fake_signals = [
        {
            "recap_uuid": "r-1",
            "store_key": "s10",
            "store_name": "Whole Foods Lamar",
            "chain": "Whole Foods",
            "city": "Austin",
            "state_code": "TX",
            "event_date": "2026-12-01",
            "stockout_risk": "Sold out of Mango — call 512-555-0199",
            "reorder_opportunity": "",
            "manager_contact": "Store manager Sam",
            "manager_note": "Ask sam@store.test for endcap",
            "competitor_brand": "",
            "competitor_promo": "",
            "rmm_email": "rmm@ignite.test",
            "distributor_name": "UNFI",
        },
        {
            "recap_uuid": "r-2",
            "store_key": "s11",
            "store_name": "Sprouts Denver",
            "chain": "Sprouts",
            "city": "Denver",
            "state_code": "CO",
            "event_date": "2026-12-02",
            "stockout_risk": "",
            "reorder_opportunity": "Buyer requested 6 cases",
            "manager_contact": "",
            "manager_note": "",
            "competitor_brand": "Poppi",
            "competitor_promo": "Poppi BOGO on endcap",
            "rmm_email": "rmm@ignite.test",
            "distributor_name": "KeHE",
        },
    ]
    with patch(
        "recaps.store_signals.list_account_map_store_signals",
        return_value=fake_signals,
    ):
        sig_payload, sig_n = mcp_tools.get_store_signals(
            ctx, {"signal_type": "stockout", "state": "TX"}
        )
    assert sig_n == 1
    assert sig_payload["signals"][0]["store_name"] == "Whole Foods Lamar"
    assert "512-555-0199" not in str(sig_payload)
    assert "sam@store.test" not in str(sig_payload)
    assert "rmm@ignite.test" not in str(sig_payload)

    # 2. get_budget_pacing_and_roi_leaderboard honors distributor/agency cost isolation
    restricted_payload, restricted_n = mcp_tools.get_budget_pacing_and_roi_leaderboard(
        dist_ctx, {"group_by": "retailer"}
    )
    assert restricted_n == 0
    assert restricted_payload["cost_restricted"] is True
    assert restricted_payload["available"] is False
    assert restricted_payload["budget_pacing"] is None
    assert restricted_payload["leaderboard"] == []

    fake_access = SimpleNamespace(tenant=SimpleNamespace(id=10), can_view_brand_consolidated=True)
    fake_pacing = PacingSummary(
        month=date(2026, 12, 1),
        month_end=date(2026, 12, 31),
        target_amount=Decimal("10000.00"),
        spent_amount=Decimal("4200.00"),
        committed_amount=Decimal("1800.00"),
        projected_amount=Decimal("6000.00"),
        elapsed_days=13,
        days_in_month=31,
        elapsed_pct=Decimal("0.42"),
        expected_spend_to_date=Decimal("4200.00"),
        pace_status="on_track",
        pace_note="Spending is within about 15% of expected pace.",
        visit_count=12,
        incomplete_cost_visits=1,
        can_edit_budget=True,
        targets=[],
        ntb_consumers=210,
        ntb_base=300,
        ntb_share_pct=70.0,
        cost_per_ntb_trier=Decimal("20.00"),
    )
    fake_board = [
        LeaderboardRow(
            group_key="whole-foods",
            group_label="Whole Foods",
            visit_count=6,
            demo_dollars=Decimal("2400.00"),
            units=240,
            sales_dollars=Decimal("1200.00"),
            units_per_dollar=Decimal("0.10"),
            revenue_per_dollar=Decimal("0.50"),
            note="",
            ntb_consumers=120,
            ntb_share_pct=72.0,
            cost_per_ntb_trier=Decimal("20.00"),
        )
    ]
    with (
        patch("spark_mcp.tools._brand_workspace_access", return_value=fake_access),
        patch("brand_insights.roi_pacing.compute_budget_pacing", return_value=fake_pacing),
        patch("brand_insights.roi_pacing.compute_roi_leaderboard", return_value=fake_board),
    ):
        roi_payload, roi_n = mcp_tools.get_budget_pacing_and_roi_leaderboard(
            ctx, {"group_by": "retailer", "days": 30}
        )
    assert roi_n == 1
    assert roi_payload["cost_restricted"] is False
    assert roi_payload["budget_pacing"]["spent_amount"] == "4200.00"
    assert roi_payload["leaderboard"][0]["label"] == "Whole Foods"

    # 3. get_buyer_report_and_merchandising_lift wraps buyer report + merchandising lift
    fake_buyer_report = {
        "period_start": "2026-11-14",
        "period_end": "2026-12-13",
        "pos_available": True,
        "total_visits": 8,
        "total_supported_cost": "3200.00",
        "rows": [
            {
                "store_key": "s10",
                "store_label": "Whole Foods Lamar",
                "retailer_banner": "Whole Foods",
                "market": "Austin",
                "visit_count": 4,
                "supported_brand_cost": "1600.00",
                "total_brand_cost": "1600.00",
                "has_incomplete_cost": False,
                "samples_distributed": 200,
                "rep_observed_units": 60,
                "matched_register_units": 90,
                "adjusted_register_units": 86,
                "pos_coverage_label": "4/4 (100%)",
                "recommendation_code": "rebook_winner",
                "recommendation_summary": "Strong velocity",
                "current_action_type": "rebook",
                "current_action_status": "assigned",
                "current_action_owner": "owner@brand.test",
                "current_action_provider": "Ignite",
            },
            {
                "store_key": "s11",
                "store_label": "Sprouts South",
                "retailer_banner": "Sprouts",
                "market": "Austin",
                "visit_count": 2,
                "supported_brand_cost": "800.00",
                "total_brand_cost": "800.00",
                "has_incomplete_cost": False,
                "samples_distributed": 90,
                "rep_observed_units": 20,
                "matched_register_units": None,
                "adjusted_register_units": None,
                "pos_coverage_label": "0/0",
                "recommendation_code": "restock_oos",
                "recommendation_summary": "Shelf gap spotted",
                "current_action_type": "restock",
                "current_action_status": "awaiting_verification",
                "current_action_owner": "ops@brand.test",
                "current_action_provider": "Ignite",
            },
        ],
    }
    fake_insights = {
        "shelf_placement_lift": {
            "audited_visits": 10,
            "aisle_avg_units": 12.0,
            "secondary_display_multiplier": 1.75,
            "placements": [{"level": "cooler", "label": "Chilled Cooler", "visits": 4, "avg_units_per_demo": 21.0}],
            "promo_tag": {"promo_visits": 5, "units_multiplier": 1.35},
            "adjacent_competitors": [{"brand": "Poppi", "sightings": 6, "share_pct": 60.0}],
        },
        "price_elasticity": {
            "reference_price": 3.49,
            "reference_source": "target_msrp",
            "total_priced_visits": 12,
            "optimal_tier_label": "Promo (< $3.21)",
            "promo_vs_premium_multiplier": 1.6,
            "tiers": [{"tier_key": "promo", "label": "Promo (< $3.21)", "visits": 4, "avg_units_per_demo": 22.0}],
        },
    }
    with (
        patch("spark_mcp.tools._brand_workspace_access", return_value=fake_access),
        patch("pilot.actions.build_weekly_buyer_store_report", return_value=fake_buyer_report),
        patch("recaps.report_cache.cached_tenant_report", return_value=fake_insights),
    ):
        buyer_payload, _ = mcp_tools.get_buyer_report_and_merchandising_lift(ctx, {})
    assert buyer_payload["buyer_report_restricted"] is False
    assert buyer_payload["open_recommendation_counts"] == {
        "rebook": 1,
        "restock": 1,
        "hold": 0,
        "total": 2,
    }
    assert buyer_payload["shelf_placement_lift"]["secondary_display_multiplier"] == 1.75
    assert buyer_payload["price_elasticity"]["optimal_tier_label"] == "Promo (< $3.21)"
    assert "owner@brand.test" not in str(buyer_payload)

    # Distributor caller gets restricted buyer_report (zero spend) while keeping merchandising summaries
    with patch("recaps.report_cache.cached_tenant_report", return_value=fake_insights):
        dist_buyer_payload, _ = mcp_tools.get_buyer_report_and_merchandising_lift(dist_ctx, {})
    assert dist_buyer_payload["buyer_report_restricted"] is True
    assert dist_buyer_payload["buyer_report"] is None
    assert dist_buyer_payload["shelf_placement_lift"]["audited_visits"] == 10

    # 4. get_store_dossier_and_coverage returns coverage + optional store dossier (staff=False)
    fake_cov = AccountMapCoverageData(
        roster_total=50, sampled=12, repeat=8, never_visited=30, planned=5
    )
    fake_profile = StoreProfile(
        store_key="s10",
        name="Whole Foods Lamar",
        address="525 N Lamar Blvd, Austin, TX",
        city="Austin",
        state="TX",
        summary="Strong repeat door with 32% conversion.",
        summary_source="template",
        totals=StoreTotals(
            visits=4,
            upcoming=1,
            approved_recaps=3,
            consumers=180,
            units_sold=58,
            conversion=32.2,
            average_consumers=60.0,
            average_units_sold=19.3,
            first_visit="2026-09-01",
            last_visit="2026-12-01",
        ),
        visits=[],
        visit_total=4,
        products=[],
        comments=[],
        photos=[],
        staff=None,
    )
    with (
        patch("events.admin_payloads.compute_account_map_coverage", return_value=fake_cov),
        patch("recaps.store_profile.build_store_profile", return_value=fake_profile) as mock_prof,
        patch("spark_mcp.tools._brand_workspace_access", return_value=fake_access),
    ):
        cov_payload, cov_n = mcp_tools.get_store_dossier_and_coverage(
            ctx, {"store_key": "s10"}
        )
    assert cov_n == 2
    assert mock_prof.call_args.kwargs["staff"] is False
    assert cov_payload["coverage"]["never_visited"] == 30
    assert cov_payload["coverage"]["repeat_visited"] == 8
    assert cov_payload["store_dossier"]["name"] == "Whole Foods Lamar"
    assert cov_payload["store_dossier"]["totals"]["conversion_pct"] == 32.2

    # 5. ops_clean_recap_triage_queue aggregates cross-brand and honors current_brand_only
    fake_groups = [
        OpsCleanRecapTenantGroupType(
            tenant_id="10",
            tenant_name="Alpha Brew",
            clean_count=4,
            needs_eyes_count=1,
            total_pending_count=5,
            oldest_pending_days=2,
            sample_recap_uuids=["u1", "u2"],
        ),
        OpsCleanRecapTenantGroupType(
            tenant_id="20",
            tenant_name="Beta Tonic",
            clean_count=3,
            needs_eyes_count=2,
            total_pending_count=5,
            oldest_pending_days=4,
            sample_recap_uuids=["u3"],
        ),
    ]
    with patch(
        "recaps.ops_clean_queue.build_ops_clean_recap_queue",
        return_value=fake_groups,
    ):
        all_ops, all_n = admin_ops_tools.ops_clean_recap_triage_queue(ctx, {})
        brand_ops, brand_n = admin_ops_tools.ops_clean_recap_triage_queue(
            ctx, {"current_brand_only": True}
        )
    assert all_n == 10
    assert all_ops["clean_count"] == 7
    assert all_ops["needs_eyes_count"] == 3
    assert all_ops["total_pending"] == 10
    assert all_ops["oldest_age_hours"] == 96.0
    assert brand_n == 5
    assert brand_ops["clean_count"] == 4
    assert brand_ops["needs_eyes_count"] == 1
    assert brand_ops["oldest_age_hours"] == 48.0


def test_wave20_review_triage_non_blocking_shelf_signals_and_orm_compile():
    from recaps.ops_clean_queue import (
        pending_custom_tenant_rollup_qs,
        pending_legacy_tenant_rollup_qs,
    )
    from recaps.review_triage import (
        LABEL_CLEAN,
        LABEL_NEEDS_EYES,
        _shelf_reasons_from_files,
        recap_review_triage,
        recap_review_triage_for_ids,
    )
    from recaps.shelf_check import NO, YES, effective_answers
    from tenants.models import TenantCommentInsight

    # Non-blocking shelf_oos_gap + shelf_missing_price_tag -> clean + merchandising_signals
    f_merch_only = SimpleNamespace(
        shelf_reading=SimpleNamespace(
            status="read",
            product_on_shelf=YES,
            out_of_stock_gap=YES,
            price_tag_visible=NO,
            facings=None,
            price=None,
        ),
        shelf_correction=None,
    )
    blocking, merch = _shelf_reasons_from_files(
        [f_merch_only], "read", YES, NO, effective_answers
    )
    assert blocking == []
    assert {m["code"] for m in merch} == {"shelf_oos_gap", "shelf_missing_price_tag"}

    # Blocking shelf_product_missing -> blocking + needs_eyes
    f_missing = SimpleNamespace(
        shelf_reading=SimpleNamespace(
            status="read",
            product_on_shelf=NO,
            out_of_stock_gap=YES,
            price_tag_visible=YES,
            facings=None,
            price=None,
        ),
        shelf_correction=None,
    )
    blocking2, merch2 = _shelf_reasons_from_files(
        [f_missing], "read", YES, NO, effective_answers
    )
    assert {b["code"] for b in blocking2} == {"shelf_product_missing"}
    assert {m["code"] for m in merch2} == {"shelf_oos_gap"}

    # Staff correction clears both blocking and merchandising signals
    f_corrected = SimpleNamespace(
        shelf_reading=f_missing.shelf_reading,
        shelf_correction=SimpleNamespace(
            product_on_shelf=YES,
            out_of_stock_gap=NO,
            price_tag_visible=YES,
            price=None,
            facings=None,
        ),
    )
    blocking3, merch3 = _shelf_reasons_from_files(
        [f_corrected], "read", YES, NO, effective_answers
    )
    assert blocking3 == []
    assert merch3 == []

    # Invalid ID shape includes merchandising_signals
    assert recap_review_triage("not-an-int") == {
        "label": LABEL_CLEAN,
        "reasons": [],
        "merchandising_signals": [],
    }

    # Batch triage marks merch-only recap CLEAN while preserving merchandising_signals
    with (
        patch("recaps.review_triage._gather_many", return_value=({}, {})),
        patch("recaps.review_triage._staff_flag_reasons_for_ids", return_value={}),
        patch("recaps.review_triage._photo_score_reasons_for_ids", return_value={}),
        patch(
            "recaps.review_triage._shelf_reasons_for_ids",
            return_value={
                1: (blocking, merch),
                2: (blocking2, merch2),
            },
        ),
    ):
        batched = recap_review_triage_for_ids([1, 2], is_custom=True)
    assert batched[1]["label"] == LABEL_CLEAN
    assert batched[1]["reasons"] == []
    assert {s["code"] for s in batched[1]["merchandising_signals"]} == {
        "shelf_oos_gap",
        "shelf_missing_price_tag",
    }
    assert batched[2]["label"] == LABEL_NEEDS_EYES
    assert {r["code"] for r in batched[2]["reasons"]} == {"shelf_product_missing"}
    assert {s["code"] for s in batched[2]["merchandising_signals"]} == {"shelf_oos_gap"}

    # SQL compilation check for Wave 20 queries
    for qs in (
        TenantCommentInsight.objects.filter(
            tenant_id=1, kind="sku_themes", source_hash__startswith="v2:55:"
        ).order_by("-generated_at", "-id"),
        pending_custom_tenant_rollup_qs(),
        pending_legacy_tenant_rollup_qs(),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()
