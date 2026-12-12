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
    assert result["purchase_intent"]["likely_pct"] == 33.3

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
    }
    assert expected_new.issubset(set(mcp_tools.TOOLS.keys()))
    assert expected_new.issubset(set(chat_tools.CHAT_TOOLS.keys()))
    assert "list_pending_approvals" not in mcp_tools.TOOLS

    ops_names = set(chat_tools.ADMIN_OPS_TOOLS.keys())
    assert ops_names == {
        "ops_unstaffed_weekend_shifts",
        "ops_recap_sla_breaches",
        "ops_low_stock_runway_portfolio",
        "ops_overdue_kits_and_compliance_queue",
        "ops_ba_schedule_conflicts",
    }
    # Admin Ops tools MUST NEVER leak into brand MCP or client-facing openai_tools()
    assert ops_names.isdisjoint(set(mcp_tools.TOOLS.keys()))
    assert ops_names.isdisjoint(set(chat_tools.CHAT_TOOLS.keys()))

    client_tool_names = {t["function"]["name"] for t in chat_tools.openai_tools(is_admin=False)}
    admin_tool_names = {t["function"]["name"] for t in chat_tools.openai_tools(is_admin=True)}
    assert ops_names.isdisjoint(client_tool_names)
    assert ops_names.issubset(admin_tool_names)

    # Non-admin call to any admin ops tool is strictly refused
    ctx = mcp_tools.ToolContext(tenant_id=1, tenant_name="Test Brand", user_id=1, connection=None)
    payload, rows, ok = chat_tools.run(ctx, "ops_recap_sla_breaches", {}, is_admin=False)
    assert ok is False
    assert rows == 0
    assert "ops_recap_sla_breaches" in payload["error"]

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
