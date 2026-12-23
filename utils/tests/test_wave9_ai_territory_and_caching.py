"""Wave 9 backend verification tests:
- Fast local unit + ORM SQL-compilation tests (runs locally without Postgres)
- Full PostgreSQL `@pytest.mark.django_db(transaction=True)` integration tests for CI
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import strawberry
from asgiref.sync import async_to_sync
from django.core.cache import cache
from django.test import RequestFactory
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from events.distributor_scope import recap_distributor_q
from pilot.actions import build_weekly_buyer_store_report
from pilot.costs import build_brand_cost_rollups
from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    RetailerSalesImport,
    RetailerSalesRow,
    WorkspaceMembership,
    WorkspaceProfile,
)
from pilot.permissions import ResolvedWorkspaceAccess
from pilot.pos import build_retailer_pos_measurement, pos_row_matches_territory
from recaps import models as recap_models
from recaps.bi_export_views import bi_csv_export_view
from recaps.data_portability import build_client_dataset_tables
from recaps.explain_schema import _scoped_window_key
from recaps.explain_text import unsupported_numbers
from recaps.feedback_themes import get_feedback_themes
from recaps.program_tokens import make_program_token
from recaps.program_views import public_program_view
from recaps.recap_tokens import make_recap_token
from recaps.share_views import public_recap_pdf_view
from recaps.sku_scorecard import (
    SkuRetailerPerformance,
    SkuScorecardItem,
    TenantSkuScorecard,
)
from spark_mcp.tools import (
    ToolContext,
    _effective_chains,
    _effective_distributor_ids,
    _effective_states,
    get_sku_scorecard,
)
from tenants import brand_kit_studio
from tenants.models import TenantFeedbackThemes
from utils.db import run_offthread


# ---------------------------------------------------------------------------
# Fast local unit & ORM SQL-compilation tests (no Postgres required)
# ---------------------------------------------------------------------------


def test_unsupported_numbers_allows_idioms_and_catches_real_ratios():
    assert unsupported_numbers("Conversion improved this quarter.", set()) == []
    assert unsupported_numbers("Quarter-over-quarter lift held steady.", set()) == []
    assert unsupported_numbers("In the first half, third-party demos ran well.", set()) == []
    assert unsupported_numbers("No one reported shelf issues.", set()) == []
    assert unsupported_numbers("Units sold doubled across the market.", set()) != []
    assert unsupported_numbers("Conversions tripled last month.", set()) != []
    assert unsupported_numbers("Three stores ran out of stock.", set()) != []


@pytest.mark.django_db
def test_get_sku_scorecard_unit_serializes_retailer_performance():
    fake_scorecard = TenantSkuScorecard(
        items=[
            SkuScorecardItem(
                product_id=strawberry.ID("101"),
                product_name="Yuzu Ginger 12oz",
                category="RTD",
                image_url=None,
                demos_count=2,
                samples_count=80,
                units_sold=24,
                units_per_demo=12.0,
                conversion_pct=30.0,
                first_time_pct=60.0,
                themes_source="rules",
                top_retailers=[
                    SkuRetailerPerformance(
                        retailer_name="H-E-B",
                        demos_count=2,
                        samples_count=80,
                        units_sold=24,
                        units_per_demo=12.0,
                        conversion_pct=30.0,
                    )
                ],
                feedback_themes=[],
                sample_quotes=[],
            )
        ],
        total_skus=1,
        total_demos=2,
        total_samples=80,
        total_units_sold=24,
        unattributed_units_sold=0,
        retailers=["H-E-B"],
        start_date=None,
        end_date=None,
    )
    ctx = ToolContext(
        tenant_id=42,
        tenant_name="Wave 9 Brand",
        user_id=1,
        connection=None,
        states=["TX"],
        chains=["H-E-B"],
    )
    with patch(
        "recaps.sku_scorecard._compute_scorecard_sync",
        return_value=fake_scorecard,
    ) as mock_sc:
        result, _row_count = get_sku_scorecard(ctx, {})

    assert result["total_skus"] == 1
    assert result["skus"][0]["top_retailers"] == [
        {
            "retailer": "H-E-B",
            "demos": 2,
            "samples": 80,
            "units_sold": 24,
            "conversion_pct": 30.0,
        }
    ]
    call_kwargs = mock_sc.call_args.kwargs
    assert call_kwargs["states"] == ["TX"]
    assert call_kwargs["chains"] == ["H-E-B"]


def test_tool_context_effective_territory_and_distributor_intersection():
    ctx = ToolContext(
        tenant_id=42,
        tenant_name="Wave 9 Brand",
        user_id=1,
        connection=None,
        states=["TX", "CO"],
        chains=["H-E-B"],
        distributor_ids=[7, 9],
    )
    assert _effective_states(ctx, arg_states=["CA"]) == ["__NO_STATE_MATCH__"]
    assert _effective_states(ctx, arg_states=["tx"]) == ["TX"]
    assert _effective_states(ctx) == ["TX", "CO"]
    with patch("spark_mcp.tools.accepted_alias_map", return_value={}):
        assert _effective_chains(ctx, arg_chains=["Whole Foods"]) == ["__NO_CHAIN_MATCH__"]
        assert _effective_chains(ctx, arg_chains=["heb"]) == ["heb"]
        # Part of a pinned chain's name does not open every store with that text.
        for other in ("e", "H-E-B Liquor Barn", "B"):
            assert _effective_chains(ctx, arg_chains=[other]) == ["__NO_CHAIN_MATCH__"], other
    assert _effective_distributor_ids(ctx) == [7, 9]


def test_scoped_window_key_preserves_national_key_and_caps_length():
    nat = _scoped_window_key("2026-11-01..2026-11-30", None, None, None)
    assert nat == "2026-11-01..2026-11-30"
    tx = _scoped_window_key("2026-11-01..2026-11-30", ["TX"], ["H-E-B"], None)
    assert tx != nat
    assert len(tx) <= 190
    huge = _scoped_window_key(
        "2026-11-01..2026-11-30",
        ["TX", "CA", "NY"],
        [f"Retailer Chain Number {i}" for i in range(40)],
        [1, 2, 3],
    )
    assert len(huge) <= 190


def test_recap_distributor_q_sql_compiles_for_all_join_prefixes():
    for qs in (
        recap_models.Recap.objects.filter(recap_distributor_q([1, 2], event_prefix="event__")),
        recap_models.CustomRecap.objects.filter(
            recap_distributor_q([1, 2], event_prefix="event__")
        ),
        recap_models.ConsumerFeedback.objects.filter(
            recap_distributor_q([1, 2], event_prefix="recap__event__")
        ),
        recap_models.CustomFieldValue.objects.filter(
            recap_distributor_q([1, 2], event_prefix="custom_recap__event__")
        ),
    ):
        sql, params = qs.query.get_compiler("default").as_sql()
        assert sql
        assert params


def test_pos_row_matches_territory_unit():
    row_tx = SimpleNamespace(
        store_key="heb-austin-1",
        store_label="H-E-B Austin #1",
        chain_key="heb",
        raw_retailer="H-E-B",
        raw_store_name="H-E-B Austin #1",
        raw_row={"state": "TX"},
    )
    row_ca = SimpleNamespace(
        store_key="erewhon-la-1",
        store_label="Erewhon Venice",
        chain_key="erewhon",
        raw_retailer="Erewhon",
        raw_store_name="Erewhon Venice",
        raw_row={"state": "CA"},
    )
    store_meta = {
        "heb-austin-1": ("TX", "h-e-b austin #1"),
        "erewhon-la-1": ("CA", "erewhon venice"),
    }
    assert pos_row_matches_territory(
        row_tx, store_meta=store_meta, state_set={"TX"}, chain_needles=["h-e-b"]
    )
    assert not pos_row_matches_territory(
        row_ca, store_meta=store_meta, state_set={"TX"}, chain_needles=[]
    )
    assert not pos_row_matches_territory(
        row_tx, store_meta=store_meta, state_set=set(), chain_needles=["erewhon"]
    )


def test_async_views_and_run_offthread_unit():
    assert inspect.iscoroutinefunction(bi_csv_export_view)
    assert inspect.iscoroutinefunction(brand_kit_studio.brand_kit_studio_sku_packshot_view)
    assert inspect.iscoroutinefunction(
        brand_kit_studio.brand_kit_studio_revert_sku_packshot_view
    )
    assert inspect.iscoroutinefunction(brand_kit_studio.brand_kit_studio_pitch_cover_view)
    assert inspect.iscoroutinefunction(brand_kit_studio.brand_kit_studio_ideal_setup_view)
    assert inspect.iscoroutinefunction(
        brand_kit_studio.brand_kit_studio_shelf_concept_view
    )
    assert async_to_sync(run_offthread)(lambda x, y: x + y, 3, 4) == 7


def test_data_pack_reuses_single_recap_facts_call_unit():
    fake_tenant = SimpleNamespace(id=77, name="Wave 9 Brand", slug="wave-9")
    fake_facts = [
        {
            "id": 10,
            "kind": "legacy",
            "event_id": 500,
            "day": date(2026, 11, 4),
            "store": "H-E-B",
            "title_place": "H-E-B",
            "place": "H-E-B",
            "city": "Austin",
            "state": "TX",
            "consumers": 50,
            "units": 15,
            "base": 50,
        }
    ]
    fake_places = SimpleNamespace(for_event_ids=lambda ids: {500: "heb-1"})
    with (
        patch("recaps.explain_facts.recap_facts", return_value=fake_facts) as mock_facts,
        patch("events.retailer_aliases.accepted_alias_map", return_value={}),
        patch("recaps.store_places.tenant_places", return_value=fake_places),
        patch(
            "recaps.cohort_analytics.build_cohort_matrix",
            return_value={"rows": []},
        ) as mock_cm,
        patch(
            "recaps.cohort_analytics.build_repeat_visit_curve",
            return_value={"by_visit_ordinal": []},
        ) as mock_rvc,
    ):
        tables = build_client_dataset_tables(
            fake_tenant, datasets=["recaps", "stores", "cohorts"]
        )
    assert mock_facts.call_count == 1
    assert mock_cm.call_args.kwargs["preloaded_facts"] == fake_facts
    assert mock_rvc.call_args.kwargs["preloaded_all_facts"] == fake_facts
    assert len(tables["recaps"][1]) == 1
    assert len(tables["stores"][1]) == 1


# ---------------------------------------------------------------------------
# PostgreSQL CI integration tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
class TestWave9AiTerritoryAndCaching(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Wave 9 Brand")
        self.tx_state, _ = event_models.State.objects.get_or_create(
            code="TX", defaults={"name": "Texas", "created_by": self.system_user}
        )
        self.ca_state, _ = event_models.State.objects.get_or_create(
            code="CA", defaults={"name": "California", "created_by": self.system_user}
        )
        self.tx_event = self.create_event(
            name="TX Demo @ HEB",
            tenant=self.tenant,
            state=self.tx_state,
            date=timezone.now() - timedelta(days=3),
        )
        self.ca_event = self.create_event(
            name="CA Demo @ Erewhon",
            tenant=self.tenant,
            state=self.ca_state,
            date=timezone.now() - timedelta(days=2),
        )
        self.tx_recap = recap_models.Recap.objects.create(
            name="HEB Recap",
            event=self.tx_event,
            created_by=self.system_user,
            updated_by=self.system_user,
            total_engagements=50,
            approved=True,
        )
        self.ca_recap = recap_models.Recap.objects.create(
            name="Erewhon Recap",
            event=self.ca_event,
            created_by=self.system_user,
            updated_by=self.system_user,
            total_engagements=40,
            approved=True,
        )

    def test_territory_summary_parity_pos_buyer_report_and_demo_costs(self):
        WorkspaceProfile.objects.update_or_create(
            tenant=self.tenant,
            defaults={
                "mode": WorkspaceProfile.MODE_MANAGED,
                "plan_tier": WorkspaceProfile.PLAN_MANAGED_SOW,
            },
        )
        access = ResolvedWorkspaceAccess(
            user=self.system_user,
            tenant=self.tenant,
            membership=None,
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
            provider=None,
            is_ignite_admin=True,
            is_legacy_managed_member=True,
            can_approve_recaps=True,
            can_approve_finance=True,
            can_approve_spend=True,
        )
        ptype = event_models.ProductType.objects.create(
            name="Beverage", tenant=self.tenant, created_by=self.system_user
        )
        sku = event_models.Product.objects.create(
            name="Yuzu Ginger",
            tenant=self.tenant,
            product_type=ptype,
            created_by=self.system_user,
        )
        week_start = date(2026, 11, 2)
        week_end = date(2026, 11, 8)
        v_tx = CanonicalVisit.objects.create(
            tenant=self.tenant,
            store_key="heb-austin-1",
            store_label="H-E-B Austin #1",
            chain_label="H-E-B",
            city="Austin",
            state_code="TX",
            visit_date=date(2026, 11, 4),
            status=CanonicalVisit.STATUS_COMPLETED,
            cached_supported_cost=Decimal("250.00"),
        )
        v_ca = CanonicalVisit.objects.create(
            tenant=self.tenant,
            store_key="erewhon-la-1",
            store_label="Erewhon Venice",
            chain_label="Erewhon",
            city="Los Angeles",
            state_code="CA",
            visit_date=date(2026, 11, 5),
            status=CanonicalVisit.STATUS_COMPLETED,
            cached_supported_cost=Decimal("400.00"),
        )
        BrandCostLine.objects.create(
            tenant=self.tenant,
            canonical_visit=v_tx,
            category=BrandCostLine.CAT_DEMO_FEE,
            description="Demo fee TX",
            amount=Decimal("250.00"),
            evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
            settlement_status=BrandCostLine.SETTLEMENT_INVOICED,
        )
        BrandCostLine.objects.create(
            tenant=self.tenant,
            canonical_visit=v_ca,
            category=BrandCostLine.CAT_DEMO_FEE,
            description="Demo fee CA",
            amount=Decimal("400.00"),
            evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
            settlement_status=BrandCostLine.SETTLEMENT_INVOICED,
        )
        imp = RetailerSalesImport.objects.create(
            tenant=self.tenant,
            retailer_banner="Multi",
            owner=self.system_user,
            period_start=week_start,
            period_end=week_end,
            filename="pos.csv",
            file_sha256="a" * 64,
            is_active_version=True,
        )
        RetailerSalesRow.objects.create(
            tenant=self.tenant,
            sales_import=imp,
            row_number=1,
            store_key="heb-austin-1",
            raw_store_name="H-E-B Austin #1",
            raw_retailer="H-E-B",
            product=sku,
            week_start=week_start,
            week_end=week_end,
            match_status=RetailerSalesRow.MATCH_MATCHED,
            register_units=120,
            baseline_units=Decimal("80"),
        )
        RetailerSalesRow.objects.create(
            tenant=self.tenant,
            sales_import=imp,
            row_number=2,
            store_key="erewhon-la-1",
            raw_store_name="Erewhon Venice",
            raw_retailer="Erewhon",
            product=sku,
            week_start=week_start,
            week_end=week_end,
            match_status=RetailerSalesRow.MATCH_MATCHED,
            register_units=200,
            baseline_units=Decimal("100"),
        )

        pos_tx = build_retailer_pos_measurement(
            access, period_start=week_start, period_end=week_end, states=["TX"]
        )
        assert pos_tx["available"] is True
        assert pos_tx["totals"]["register_units"] == 120
        assert len(pos_tx["store_weeks"]) == 1

        costs_tx = build_brand_cost_rollups(
            access, group_by="store", period_start=week_start, period_end=week_end, states=["TX"]
        )
        assert len(costs_tx) == 1
        assert costs_tx[0]["visit_count"] == 1
        assert Decimal(costs_tx[0]["supported_cost"]) == Decimal("250.00")

        buyer_tx = build_weekly_buyer_store_report(
            access, period_start=week_start, period_end=week_end, states=["TX"]
        )
        assert buyer_tx["total_visits"] == 1
        assert Decimal(buyer_tx["total_supported_cost"]) == Decimal("250.00")
        assert len(buyer_tx["rows"]) == 1
        assert buyer_tx["rows"][0]["store_key"] == "heb-austin-1"

    def test_scoped_feedback_themes_and_what_changed_do_not_clobber_national_rows(self):
        national_payload = {
            "themes": [
                {
                    "section": "liked",
                    "label": "National baseline theme",
                    "recap_count": 2,
                    "quote": "Great citrus finish.",
                }
            ],
            "sentences": [],
        }
        national = TenantFeedbackThemes.objects.create(
            tenant=self.tenant,
            source_hash="national-hash",
            payload=national_payload,
            comment_count=9,
            recap_count=2,
        )
        scoped = get_feedback_themes(
            self.tenant.id, None, None, states=["TX"], chains=["H-E-B"]
        )
        assert isinstance(scoped, dict)
        national.refresh_from_db()
        assert national.payload == national_payload

    def test_public_recap_pdf_cache_and_program_view_counter(self):
        rf = RequestFactory()
        token = make_recap_token("legacy", self.tx_recap.id)
        with patch(
            "recaps.share_views.render_shared_recap_pdf",
            return_value=b"%PDF-1.4 wave9",
        ) as mock_render:
            r1 = asyncio.run(
                public_recap_pdf_view(rf.get(f"/api/public/recap/{token}/pdf"), token)
            )
            r2 = asyncio.run(
                public_recap_pdf_view(rf.get(f"/api/public/recap/{token}/pdf"), token)
            )
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1["X-PDF-Cache"] == "MISS"
        assert r2["X-PDF-Cache"] == "HIT"
        assert mock_render.call_count == 1

        self.tenant.program_share_enabled = True
        self.tenant.program_share_views = 0
        self.tenant.save(update_fields=["program_share_enabled", "program_share_views"])
        ptok = make_program_token(self.tenant.id)
        with patch(
            "recaps.program_views.build_program_share",
            return_value={"brand": self.tenant.name, "totals": {}},
        ) as mock_prog:
            p1 = public_program_view(rf.get(f"/api/public/program/{ptok}"), ptok)
            p2 = public_program_view(rf.get(f"/api/public/program/{ptok}"), ptok)
        assert p1.status_code == 200
        assert p2.status_code == 200
        assert mock_prog.call_count == 1
        self.tenant.refresh_from_db()
        assert self.tenant.program_share_views == 2

    def test_data_pack_reuses_single_recap_facts_call(self):
        fake_facts = [
            {
                "id": self.tx_recap.id,
                "kind": "legacy",
                "event_id": self.tx_event.id,
                "day": date(2026, 11, 4),
                "store": "H-E-B",
                "title_place": "H-E-B",
                "place": "H-E-B",
                "city": "Austin",
                "state": "TX",
                "consumers": 50,
                "units": 15,
                "base": 50,
            }
        ]
        with patch(
            "recaps.explain_facts.recap_facts",
            return_value=fake_facts,
        ) as mock_facts:
            tables = build_client_dataset_tables(
                self.tenant, datasets=["recaps", "stores", "cohorts"]
            )
        assert mock_facts.call_count == 1
        assert len(tables["recaps"][1]) == 1
        assert len(tables["stores"][1]) == 1
