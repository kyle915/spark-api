"""Unit & SQL-compilation tests for Worker 4 features:
- spark_mcp get_rebates_summary (amount/ocr_amount Coalesce fix)
- spark_mcp + brand_chat get_voice_intelligence & get_activation_plan_pacing + get_tool(is_admin)
- brand_insights detect_goal_plan_off_pace & rebate.budget_threshold webhook throttle
- photo_library.vision_insights build_vision_telemetry + ProgramDashboardInsightsResult.visionTelemetry
- tenants.faq_proposals generate_faq_proposals_from_ba_questions
- pilot.lifecycle check_pilot_and_onboarding_lifecycle
- digest.cron_views 3 new internal cron endpoints
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.test import RequestFactory, override_settings

from brand_chat import tools as chat_tools
from brand_insights import detectors as insight_detectors, weekly_detectors
from config.schema_client import schema_clients
from digest import cron_views
from photo_library.models import RecapPhotoTag
from photo_library.vision_insights import (
    aggregate_vision_telemetry,
    normalize_crowd_bucket,
    normalize_setting_key,
)
from pilot.lifecycle import (
    check_pilot_and_onboarding_lifecycle,
    classify_onboarding_stall,
    classify_pilot_expiry,
)
from recaps.explain_text import unsupported_numbers, wrong_direction
from recaps.models import PlanRecapLink
from recaps.program_dashboard_insights import (
    ProgramDashboardInsightsResult,
    _hydrate_result,
)
from receipts.models import ReceiptCampaign
from spark_mcp import tools as mcp_tools
from tenants.faq_proposals import (
    AUTO_FAQ_PROPOSAL_PREFIX,
    generate_faq_proposals_from_ba_questions,
    group_unanswered_ba_questions,
)


def _ctx() -> mcp_tools.ToolContext:
    return mcp_tools.ToolContext(
        tenant_id=42,
        tenant_name="Spark Test Brand",
        user_id=7,
        connection=None,
    )


# ─── 1. spark_mcp & brand_chat tools ─────────────────────────────────────────


def test_get_rebates_summary_query_compiles_with_amount_and_ocr_amount():
    qs = ReceiptCampaign.objects.filter(
        tenant_id=42, deleted_at__isnull=True
    ).annotate(
        total_submissions=Count("receipts"),
        validated_count=Count("receipts", filter=Q(receipts__status="validated")),
        paid_count=Count("receipts", filter=Q(receipts__paid_at__isnull=False)),
        total_paid_usd=Sum(
            "receipts__reward_amount",
            filter=Q(receipts__paid_at__isnull=False),
        ),
        committed_usd=Sum(
            "receipts__reward_amount",
            filter=Q(receipts__status="validated", receipts__paid_at__isnull=True),
        ),
        verified_retail_spend_usd=Sum(
            Coalesce("receipts__amount", "receipts__ocr_amount"),
            filter=Q(receipts__status="validated"),
        ),
    )
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "amount" in sql
    assert "ocr_amount" in sql
    assert "receipt_total" not in sql

    fake_campaign = SimpleNamespace(
        name="Summer $2 Back",
        is_active=True,
        total_submissions=15,
        validated_count=10,
        paid_count=8,
        total_paid_usd=Decimal("16.00"),
        committed_usd=Decimal("4.00"),
        verified_retail_spend_usd=Decimal("89.50"),
        budget_cap=Decimal("100.00"),
    )
    with (
        patch("spark_mcp.tools._brand_workspace_access", return_value=None),
        patch("receipts.models.ReceiptCampaign.objects.filter") as mock_filter,
    ):
        mock_filter.return_value.annotate.return_value.order_by.return_value = [
            fake_campaign
        ]
        payload, count = mcp_tools.get_rebates_summary(_ctx(), {})

    assert count == 1
    assert payload["total_verified_retail_spend_usd"] == 89.5
    assert payload["campaigns"][0]["budget_burn_pct"] == 20.0


def test_voice_intelligence_and_plan_pacing_registered_and_admin_get_tool():
    for name in ("get_voice_intelligence", "get_activation_plan_pacing"):
        assert name in mcp_tools.TOOLS
        assert name in chat_tools.CHAT_TOOLS
        assert chat_tools.get_tool(name) is chat_tools.CHAT_TOOLS[name]

    # Verify get_tool respects is_admin flag for ADMIN_OPS_TOOLS
    assert chat_tools.get_tool("ops_unstaffed_weekend_shifts") is None
    assert chat_tools.get_tool("ops_unstaffed_weekend_shifts", is_admin=False) is None
    assert chat_tools.get_tool("ops_unstaffed_weekend_shifts", is_admin=True) is not None

    # Verify OpenAI strict function schemas serialize cleanly for both client & admin
    client_schemas = {
        t["function"]["name"] for t in chat_tools.openai_tools(is_admin=False)
    }
    admin_schemas = {
        t["function"]["name"] for t in chat_tools.openai_tools(is_admin=True)
    }
    assert "get_voice_intelligence" in client_schemas
    assert "get_activation_plan_pacing" in client_schemas
    assert "ops_unstaffed_weekend_shifts" not in client_schemas
    assert "ops_unstaffed_weekend_shifts" in admin_schemas


@pytest.mark.django_db
def test_get_voice_intelligence_delegates_cleanly():
    fake_voice = {
        "recaps_analyzed": 12,
        "purchase_intent": {
            "likely": 8,
            "mixed": 3,
            "unlikely": 1,
            "unknown": 0,
            "likely_pct": 66.7,
        },
        "top_objections": [
            {"label": "Price too high", "count": 4, "share_pct": 33.3}
        ],
        "top_competitors": [
            {"label": "LaCroix", "count": 3, "share_pct": 25.0}
        ],
        "top_themes": [{"label": "Refreshing taste", "count": 7, "share_pct": 58.3}],
        "by_sku": [],
        "by_retailer": [],
        "by_market": [],
        "quote_clusters": [],
        "verbatim_quotes": [],
    }
    with patch(
        "recaps.voice_intelligence.build_voice_intelligence",
        return_value=fake_voice,
    ) as mock_build:
        payload, count = mcp_tools.get_voice_intelligence(
            _ctx(),
            {
                "start_date": "2026-10-01",
                "end_date": "2026-12-01",
                "state": "tx",
                "chain": "Sprouts",
            },
        )

    assert count == 3
    assert payload["recaps_analyzed"] == 12
    assert payload["state"] == "TX"
    assert payload["chain"] == "Sprouts"
    assert payload["top_objections"][0]["label"] == "Price too high"
    mock_build.assert_called_once()
    kwargs = mock_build.call_args.kwargs
    assert kwargs["states"] == ["TX"]
    assert kwargs["chains"] == ["Sprouts"]


def test_get_activation_plan_pacing_sql_compiles_and_returns_progress():
    # Compile PlanRecapLink query to guard against FieldError
    approved_link_q = Q(
        custom_recap__approved=True,
        custom_recap__archived_at__isnull=True,
        custom_recap__exclude_from_aggregates=False,
    ) | Q(
        recap__approved=True,
        recap__archived_at__isnull=True,
    )
    link_qs = (
        PlanRecapLink.objects.filter(
            plan__tenant_id=42,
            plan__request__activation_plan_id__in=[10],
        )
        .filter(approved_link_q)
        .values("plan__request__activation_plan_id")
        .annotate(cnt=Count("id"))
    )
    sql, _params = link_qs.query.get_compiler("default").as_sql()
    assert "activation_plan_id" in sql

    fake_plan = SimpleNamespace(
        id=10,
        name="Q4 Texas Push",
        stage="active",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 12, 31),
        markets=["TX"],
        activation_types=["retail"],
        target_count=40,
        target_samples=4000,
        target_units_sold=800,
        target_cases=100,
        budget_dollars=Decimal("12000.00"),
    )
    fake_pipe = SimpleNamespace(
        planned=30, approved=25, staffed=20, executed=12, verified=10
    )
    fake_out = SimpleNamespace(
        samples_distributed=1200,
        consumers_sampled=1000,
        units_sold=200,
        cases_committed=45,
        actual_spend=4200.0,
        conversion_pct=20.0,
    )
    fake_goals = SimpleNamespace(
        year=2026,
        items=[
            SimpleNamespace(
                metric="products_sold",
                label="Products sold",
                target=5000,
                current=2200,
                pace_pct=44.0,
                last_7=120,
            )
        ],
    )

    with (
        patch("spark_mcp.tools._ops_today", return_value=date(2026, 12, 1)),
        patch("events.models.ActivationPlan.objects.filter") as mock_ap_filter,
        patch(
            "events.activation_plans._outcomes_by_plan_ids",
            return_value={10: fake_out},
        ),
        patch("events.activation_plans._pipeline_for_plan", return_value=fake_pipe),
        patch("recaps.models.PlanRecapLink.objects.filter") as mock_link_filter,
        patch("recaps.report_types._build_tenant_goals", return_value=fake_goals),
    ):
        mock_ap_filter.return_value.filter.return_value.order_by.return_value = [
            fake_plan
        ]
        # First call returns per-plan grouped counts; second returns tenant count
        q1 = MagicMock()
        q1.filter.return_value.values.return_value.annotate.return_value = [
            {"plan__request__activation_plan_id": 10, "cnt": 3}
        ]
        q2 = MagicMock()
        q2.filter.return_value.count.return_value = 5
        mock_link_filter.side_effect = [q1, q2]

        payload, count = mcp_tools.get_activation_plan_pacing(_ctx(), {})

    assert count == 2
    assert payload["plan_count"] == 1
    assert payload["off_pace_plan_count"] == 1
    assert payload["field_plan_recap_links_count"] == 5
    plan_row = payload["plans"][0]
    assert plan_row["pacing_status"] == "off_pace"
    assert plan_row["pipeline"]["linked_field_recaps"] == 3
    assert plan_row["completion_pct"]["count_pct"] == 25.0
    assert plan_row["completion_pct"]["units_sold_pct"] == 25.0
    assert plan_row["completion_pct"]["budget_utilization_pct"] == 35.0
    assert payload["annual_goals"]["has_targets"] is True
    assert payload["annual_goals"]["items"][0]["pace_pct"] == 44.0


# ─── 2. brand_insights detectors & rebate webhook ────────────────────────────


def test_detect_goal_plan_off_pace_and_unsupported_numbers_clean():
    assert insight_detectors.CODE_GOAL_PLAN_OFF_PACE == "goal_plan_off_pace"
    assert weekly_detectors.CODE_GOAL_PLAN_OFF_PACE == "goal_plan_off_pace"

    today = date(2026, 9, 15)  # ~70.7% of year elapsed
    week_start = date(2026, 9, 7)
    week_end = date(2026, 9, 13)

    lagging_plan = SimpleNamespace(
        id=101,
        name="Q3 Southwest Retail Sprint",
        stage="active",
        start_date=date(2026, 7, 1),
        end_date=date(2026, 9, 30),  # 77 / 92 days = 83.7% elapsed
        target_count=40,
        target_units_sold=1000,
    )
    on_track_plan = SimpleNamespace(
        id=102,
        name="Q3 Midwest Rollout",
        stage="active",
        start_date=date(2026, 7, 1),
        end_date=date(2026, 9, 30),
        target_count=20,
        target_units_sold=500,
    )
    early_plan = SimpleNamespace(
        id=103,
        name="Q4 Early Launch",
        stage="active",
        start_date=date(2026, 9, 10),
        end_date=date(2026, 12, 31),  # < 35% elapsed
        target_count=50,
        target_units_sold=2000,
    )

    pipes = {
        101: SimpleNamespace(verified=12),  # 30.0% vs 83.7% -> 53.7 pts behind
        102: SimpleNamespace(verified=16),  # 80.0% vs 83.7% -> on track
        103: SimpleNamespace(verified=0),   # <35% elapsed -> ignored
    }
    outcomes = {
        101: SimpleNamespace(units_sold=200),  # 20.0% vs 83.7% -> 63.7 pts behind (worst!)
        102: SimpleNamespace(units_sold=410),
        103: SimpleNamespace(units_sold=0),
    }

    fake_goal = SimpleNamespace(
        target_consumers_reached=10000,
        target_samples_distributed=0,
        target_products_sold=2000,
        target_total_engagements=0,
    )
    fake_totals = SimpleNamespace(
        consumers_reached=3500,  # 35.0% vs 70.7% -> 35.7 pts behind
        samples_distributed=0,
        products_sold=1300,      # 65.0% vs 70.7% -> within 20 pts
        total_engagements=0,
    )

    with (
        patch("events.models.ActivationPlan.objects.filter") as mock_ap_filter,
        patch(
            "events.activation_plans._outcomes_by_plan_ids", return_value=outcomes
        ),
        patch(
            "events.activation_plans._pipeline_for_plan",
            side_effect=lambda pid: pipes[pid],
        ),
        patch("tenants.models.TenantGoal.objects.filter") as mock_goal_filter,
        patch("recaps.tenant_overview.tenant_kpi_totals", return_value=fake_totals),
    ):
        mock_ap_filter.return_value.order_by.return_value = [
            lagging_plan,
            on_track_plan,
            early_plan,
        ]
        mock_goal_filter.return_value.first.return_value = fake_goal
        findings = weekly_detectors.detect_goal_plan_off_pace(
            42, today, week_start, week_end
        )

    assert len(findings) == 2
    codes = {f.scope_key for f, _, _ in findings}
    assert codes == {"plan:101", "goal:2026:consumers_reached"}
    for finding, s_d, e_d in findings:
        assert (s_d, e_d) == (week_start, week_end)
        assert finding.kind == insight_detectors.KIND_ALERT
        assert finding.code == weekly_detectors.CODE_GOAL_PLAN_OFF_PACE
        assert unsupported_numbers(finding.template, finding.facts_text) == []
        assert wrong_direction(finding.template, finding.directions) is False


def test_detect_rebate_budget_cap_dispatches_throttled_webhook():
    cache.clear()
    today = date(2026, 12, 8)
    week_start = date(2026, 11, 30)
    week_end = date(2026, 12, 6)
    camp = SimpleNamespace(
        id=99,
        uuid="camp-uuid-99",
        name="Holiday Cashback",
        budget_cap=Decimal("1000.00"),
        paid_sum=Decimal("700.00"),
        committed_sum=Decimal("150.00"),
    )

    with (
        patch("receipts.models.ReceiptCampaign.objects.filter") as mock_filter,
        patch("pilot.webhooks.dispatch_webhook_event", return_value=1) as mock_dispatch,
    ):
        mock_filter.return_value.annotate.return_value = [camp]
        res1 = weekly_detectors.detect_rebate_budget_cap(42, today, week_start, week_end)
        res2 = weekly_detectors.detect_rebate_budget_cap(42, today, week_start, week_end)

    assert len(res1) == 1
    assert len(res2) == 1
    assert unsupported_numbers(res1[0][0].template, res1[0][0].facts_text) == []
    # Fired once and throttled on second invocation within 24h
    assert mock_dispatch.call_count == 1
    call_kw = mock_dispatch.call_args.kwargs
    assert call_kw["tenant_id"] == 42
    assert call_kw["event_type"] == "rebate.budget_threshold"
    assert call_kw["data"]["burn_pct"] == 85.0


# ─── 3. photo_library.vision_insights & GraphQL VisionTelemetry ──────────────


def test_vision_telemetry_pure_aggregation_and_sql_compile():
    # SQL compilation check for RecapPhotoTag query
    qs = RecapPhotoTag.objects.filter(
        tenant_id=42,
        status=RecapPhotoTag.STATUS_TAGGED,
        custom_recap_file__custom_recap_id__in=[1, 2],
    ).values(
        "custom_recap_file__custom_recap_id",
        "quality_score",
        "issues",
        "setting",
        "crowd_size",
        "product_ids",
        "product_names",
        "caption",
        "shows",
    )
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "quality_score" in sql
    assert "crowd_size" in sql

    assert normalize_setting_key("indoor_store", caption="Endcap display near checkout") == "endcap"
    assert normalize_setting_key("indoor_store", caption="Chilled cooler grab-and-go") == "cooler"
    assert normalize_setting_key("outdoor_event") == "festival"
    assert normalize_setting_key("bar_restaurant") == "bar"
    assert normalize_crowd_bucket("few") == "small"
    assert normalize_crowd_bucket("group") == "medium"
    assert normalize_crowd_bucket("crowd") == "large"

    photo_rows = [
        {
            "custom_recap_id": 1,
            "quality_score": 90,
            "issues": [],
            "setting": "endcap",
            "crowd_size": "large",
            "product_ids": [10],
            "product_names": ["Blood Orange"],
        },
        {
            "custom_recap_id": 1,
            "quality_score": 80,
            "issues": ["blurry"],
            "setting": "endcap",
            "crowd_size": "small",  # peak for recap 1 remains "large"
            "product_ids": [],
            "product_names": ["Blood Orange"],
        },
        {
            "custom_recap_id": 2,
            "quality_score": 60,
            "issues": ["dark", "obstructed"],
            "setting": "store_aisle",
            "crowd_size": "few",  # maps to "small"
            "product_ids": [99],
            "product_names": ["Mango Chili"],
        },
        {
            "custom_recap_id": 3,
            "quality_score": 70,
            "issues": ["overexposed"],
            "setting": "bar_restaurant",  # maps to "bar"
            "crowd_size": "none",
            "product_ids": [],
            "product_names": [],
        },
    ]
    recap_metrics = {
        1: {"units_sold": 30, "conv_units": 30, "conv_base": 60},
        2: {"units_sold": 10, "conv_units": 10, "conv_base": 50},
        3: {"units_sold": 16, "conv_units": 16, "conv_base": 40},
    }
    reported_skus = {
        1: [{"product_id": 10, "name": "Blood Orange"}],  # matched
        2: [{"product_id": 12, "name": "Lime Twist"}],    # not matched
        3: [{"product_id": 10, "name": "Blood Orange"}],  # no tagged products -> excluded from denominator
    }

    agg = aggregate_vision_telemetry(photo_rows, recap_metrics, reported_skus)
    assert agg["tagged_photo_count"] == 4
    assert agg["avg_quality_score"] == 75.0
    assert agg["issue_counts"]["blurry"] == 1
    assert agg["issue_counts"]["dark"] == 1
    assert agg["issue_counts"]["overexposed"] == 1
    assert agg["issue_counts"]["obstructed"] == 1

    # Endcap has 2 photos on 1 recap -> demos_count=1, avg_units_per_demo=30.0, conv=50.0%
    by_setting = {r["setting"]: r for r in agg["setting_lift"]}
    assert by_setting["endcap"]["photo_count"] == 2
    assert by_setting["endcap"]["demos_count"] == 1
    assert by_setting["endcap"]["avg_units_per_demo"] == 30.0
    assert by_setting["endcap"]["conversion_pct"] == 50.0
    assert by_setting["bar"]["demos_count"] == 1
    assert by_setting["store_aisle"]["avg_units_per_demo"] == 10.0

    by_crowd = {r["bucket"]: r for r in agg["crowd_size_breakdown"]}
    assert by_crowd["large"]["demos_count"] == 1
    assert by_crowd["large"]["avg_units_per_demo"] == 30.0
    assert by_crowd["small"]["demos_count"] == 1
    assert by_crowd["small"]["avg_units_per_demo"] == 10.0
    assert by_crowd["none"]["demos_count"] == 1

    # 1 of 2 evaluated recaps matched -> 50.0%
    assert agg["sku_matched_recaps"] == 1
    assert agg["sku_evaluated_recaps"] == 2
    assert agg["sku_visual_match_rate_pct"] == 50.0

    # Verify GraphQL schema exposes VisionTelemetry and visionTelemetry
    sdl = schema_clients.as_str()
    assert "type VisionTelemetry" in sdl
    assert "visionTelemetry: VisionTelemetry" in sdl

    # Verify hydration works both with and without vision_telemetry
    base_data = {
        "start_date": "2026-10-01",
        "end_date": "2026-12-01",
        "msrp_dispersion": {
            "target_msrp": None,
            "overall_median_price": None,
            "total_observations": 0,
            "total_missing_price_tags": 0,
            "chains": [],
        },
        "funnel": {"visits_count": 0},
        "sku_quadrant": {
            "median_samples": None,
            "median_conversion_pct": None,
            "items": [],
        },
        "store_action_matrix": {
            "median_conversion_pct": None,
            "total_stores": 0,
            "scale_count": 0,
            "restock_count": 0,
            "fix_placement_count": 0,
            "deprioritize_count": 0,
            "needs_data_count": 0,
            "rows": [],
        },
        "shelf_before_after": [],
        "vision_telemetry": agg,
    }
    hydrated = _hydrate_result(base_data)
    assert isinstance(hydrated, ProgramDashboardInsightsResult)
    assert hydrated.vision_telemetry is not None
    assert hydrated.vision_telemetry.tagged_photo_count == 4
    assert hydrated.vision_telemetry.sku_visual_match_rate_pct == 50.0

    del base_data["vision_telemetry"]
    assert _hydrate_result(base_data).vision_telemetry is None


# ─── 4. tenants.faq_proposals & pilot.lifecycle ──────────────────────────────


def test_faq_proposals_grouping_and_dry_run_and_create():
    rows = [
        {"question": "Is this gluten free", "outcome": "not_in_notes"},
        {"question": "  is this gluten free? ", "outcome": "no_notes"},
        {"question": "How much caffeine per can?", "outcome": "no_material"},
        {"question": "Is it vegan?", "outcome": "not_in_notes"},
        {"question": "ok", "outcome": "not_in_notes"},  # too short
    ]
    grouped = group_unanswered_ba_questions(
        rows,
        existing_faqs=[{"question": "Is it vegan?", "answer": "Yes, 100% plant-based."}],
    )
    assert [g["question"] for g in grouped] == [
        "Is this gluten free?",
        "How much caffeine per can?",
    ]
    assert grouped[0]["count"] == 2

    fake_tenant = SimpleNamespace(id=42, name="Aura Brand", shopper_faqs=[])
    mock_proposal = SimpleNamespace(id=505)

    with (
        patch("tenants.faq_proposals.BaProductQuestion.objects.filter") as mock_q_filter,
        patch("tenants.faq_proposals.Tenant.objects.filter", return_value=[fake_tenant]),
        patch("tenants.faq_proposals._has_recent_duplicate_proposal", return_value=False),
    ):
        mock_q_filter.return_value.filter.return_value.values.return_value.order_by.return_value = [
            {"tenant_id": 42, "question": "Is this gluten free?", "outcome": "not_in_notes"},
            {"tenant_id": 42, "question": "Is this gluten free", "outcome": "no_notes"},
        ]
        dry_res = generate_faq_proposals_from_ba_questions(dry_run=True, tenant_id=42)

    assert dry_res["dry_run"] is True
    assert dry_res["proposals_created"] == 0
    assert dry_res["items"][0]["status"] == "dry_run_would_create"
    assert dry_res["items"][0]["question_count"] == 1

    with (
        patch("tenants.faq_proposals.BaProductQuestion.objects.filter") as mock_q_filter,
        patch("tenants.faq_proposals.Tenant.objects.filter", return_value=[fake_tenant]),
        patch("tenants.faq_proposals._has_recent_duplicate_proposal", return_value=False),
        patch(
            "tenants.faq_proposals.BrandKitProposal.objects.create",
            return_value=mock_proposal,
        ) as mock_prop_create,
        patch("tenants.faq_proposals._brand_owner_user_ids", return_value=[11, 12]),
        patch("ambassadors.models.PushNotification.objects.create") as mock_push_create,
    ):
        mock_q_filter.return_value.filter.return_value.values.return_value.order_by.return_value = [
            {"tenant_id": 42, "question": "Is this gluten free?", "outcome": "not_in_notes"},
        ]
        live_res = generate_faq_proposals_from_ba_questions(dry_run=False, tenant_id=42)

    assert live_res["proposals_created"] == 1
    assert live_res["notifications_sent"] == 2
    assert mock_prop_create.call_args.kwargs["summary_note"].startswith(
        AUTO_FAQ_PROPOSAL_PREFIX
    )
    assert mock_push_create.call_count == 2
    assert mock_push_create.call_args.kwargs["kind"] == "brand_kit_faq_draft"


def test_pilot_lifecycle_classification_and_dry_run():
    now = datetime(2026, 12, 8, 12, 0, tzinfo=dt_tz.utc)

    # Onboarding stall buckets
    assert (
        classify_onboarding_stall(
            now - timedelta(hours=24),
            now,
            requests_count=0,
            pos_imports_count=0,
            has_brand_kit=False,
        )
        is None
    )
    assert (
        classify_onboarding_stall(
            now - timedelta(hours=50),
            now,
            requests_count=0,
            pos_imports_count=0,
            has_brand_kit=False,
        )
        == "stalled_48h"
    )
    assert (
        classify_onboarding_stall(
            now - timedelta(days=8),
            now,
            requests_count=0,
            pos_imports_count=0,
            has_brand_kit=False,
        )
        == "stalled_7d"
    )
    assert (
        classify_onboarding_stall(
            now - timedelta(days=8),
            now,
            requests_count=1,
            pos_imports_count=0,
            has_brand_kit=False,
        )
        is None
    )

    # Pilot expiry windows
    assert classify_pilot_expiry(now + timedelta(days=20), now) is None
    assert classify_pilot_expiry(now + timedelta(days=13), now) == "pilot_14d"
    assert classify_pilot_expiry(now + timedelta(days=6), now) == "pilot_7d"
    assert classify_pilot_expiry(now + timedelta(hours=18), now) == "pilot_1d"
    assert classify_pilot_expiry(now - timedelta(hours=1), now) is None

    # Full dry-run sweep with mocked querysets
    t_stalled = SimpleNamespace(
        id=1, name="Stalled Brand", ba_product_notes="", shopper_faqs=[], target_msrp=None
    )
    t_pilot = SimpleNamespace(
        id=2, name="Pilot Brand", ba_product_notes="notes", shopper_faqs=[], target_msrp=None
    )
    prog_row = SimpleNamespace(
        tenant_id=1,
        tenant=t_stalled,
        created_at=now - timedelta(hours=60),
        owner_id=101,
        owner=SimpleNamespace(email="owner@stalled.example"),
    )
    sub_row = SimpleNamespace(
        tenant_id=2,
        tenant=t_pilot,
        status="pilot_active",
        plan_code="pilot_pro",
        pilot_ends_at=now + timedelta(days=6),
        last_payment_status="failed",
        last_payment_error="card_declined",
        billing_owner_id=202,
        billing_owner=SimpleNamespace(email="billing@pilot.example"),
    )

    with (
        patch("pilot.models.BrandOnboardingProgress.objects.select_related") as mock_onb,
        patch("events.models.Request.objects.filter") as mock_req,
        patch("pilot.models.RetailerSalesImport.objects.filter") as mock_pos,
        patch("pilot.models.BrandSubscription.objects.select_related") as mock_sub,
    ):
        mock_onb.return_value.filter.return_value.exclude.return_value.order_by.return_value = [
            prog_row
        ]
        mock_req.return_value.values.return_value.annotate.return_value = []
        mock_pos.return_value.values.return_value.annotate.return_value = []
        mock_sub.return_value.exclude.return_value.order_by.return_value = [sub_row]

        res = check_pilot_and_onboarding_lifecycle(dry_run=True, now=now)

    assert res["dry_run"] is True
    assert res["counts"]["stalled_48h"] == 1
    assert res["counts"]["pilot_7d"] == 1
    assert res["counts"]["failed_payments"] == 1
    assert res["reminders_emitted"] == 0


# ─── 5. digest.cron_views dispatch map & views ───────────────────────────────


def test_cron_views_register_and_dispatch_three_new_endpoints():
    views_map = cron_views._registered_views()
    expected = (
        "send-overdue-invoice-reminders",
        "generate-faq-proposals",
        "check-pilot-lifecycle",
    )
    for slug in expected:
        assert slug in views_map

    rf = RequestFactory()
    with override_settings(INTERNAL_CRON_SECRET="unit-test-secret"):
        # Unauthenticated request must be rejected
        denied = views_map["generate-faq-proposals"].as_view()(
            rf.post("/internal/cron/generate-faq-proposals")
        )
        assert denied.status_code == 401

        # Authenticated GET health checks
        for slug in expected:
            resp = views_map[slug].as_view()(
                rf.get(f"/internal/cron/{slug}", HTTP_X_CRON_SECRET="unit-test-secret")
            )
            assert resp.status_code == 200
            assert json.loads(resp.content)["endpoint"] == slug

        # POST dispatch to send-overdue-invoice-reminders via lazy import
        fake_mod = ModuleType("billing.email_service")
        fake_mod.send_overdue_invoice_reminders = MagicMock(
            return_value={"reminded": 2}
        )
        with patch.dict(sys.modules, {"billing.email_service": fake_mod}):
            resp = views_map["send-overdue-invoice-reminders"].as_view()(
                rf.post(
                    "/internal/cron/send-overdue-invoice-reminders?dry_run=true",
                    HTTP_X_CRON_SECRET="unit-test-secret",
                )
            )
        assert resp.status_code == 200
        body = json.loads(resp.content)
        assert body["ok"] is True
        assert body["dry_run"] is True
        assert body["reminded"] == 2

        # POST dispatch to generate-faq-proposals
        with patch(
            "tenants.faq_proposals.generate_faq_proposals_from_ba_questions",
            return_value={"dry_run": True, "proposals_created": 0},
        ) as mock_faq:
            resp = views_map["generate-faq-proposals"].as_view()(
                rf.post(
                    "/internal/cron/generate-faq-proposals?dry_run=true&lookback_days=7",
                    HTTP_X_CRON_SECRET="unit-test-secret",
                )
            )
        assert resp.status_code == 200
        mock_faq.assert_called_once_with(dry_run=True, tenant_id=None, lookback_days=7)

        # POST dispatch to check-pilot-lifecycle
        with patch(
            "pilot.lifecycle.check_pilot_and_onboarding_lifecycle",
            return_value={"dry_run": True, "reminders_emitted": 0},
        ) as mock_life:
            resp = views_map["check-pilot-lifecycle"].as_view()(
                rf.post(
                    "/internal/cron/check-pilot-lifecycle?dry_run=true&tenant_id=42",
                    HTTP_X_CRON_SECRET="unit-test-secret",
                )
            )
        assert resp.status_code == 200
        mock_life.assert_called_once_with(dry_run=True, tenant_id=42)
