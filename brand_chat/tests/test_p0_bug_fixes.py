"""Regression tests for Backend Worker 1 P0 bug fixes.

Covers:
1. `brand_chat.admin_ops_tools` — SQL compilation & live execution with zero invalid
   `deleted_at` filters on Tenant / CustomRecap / Recap.
2. `brand_chat.service` — `resolve_tenant` via `Tenant.active()`, `build_sources`
   admin ops tool visibility, and `store_links` custom vs legacy recap routes.
3. `digest.services` — soft-deleted pending requests, cancelled upcoming shifts,
   unfiled recaps gate + CustomRecap/Recap exclusion + active/co-activation filters.
4. `recaps.weekly_digest` — active, non-co-activation, dashboard-included filters.
5. `recaps.report_cache` & `utils.sidebar_counts_cache` — `_IGNORED_SIGNAL_MODELS`
   hardening (`AuditLogEntry` + high-churn models) and 5s in-process stamp memo.
6. `pilot.saved_views` — filter forwarding on Shelf Voice & SKU Scorecard plus
   dedicated `SURFACE_RETAILER_POS` digest + CSV handling.
7. `scripts.sync_cloud_scheduler` — `refresh-product-knowledge` and `sales-assist`
   `CronJobSpec` entries synced with `check_cron_health.EXPECTED_MAX_HOURS`.
8. `utils.ai_telemetry` — fail-open DB spend mirror in `UsageBucket` surviving
   cache clears / Cloud Run scale-to-zero restarts.
"""

from __future__ import annotations

import datetime
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.db import connection
from django.db.models.query import QuerySet
from django.test import override_settings
from django.utils import timezone

from ambassadors.models import Ambassador, AmbassadorEvent
from brand_chat import admin_ops_tools, service as chat_service
from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS
from digest.services import (
    build_pending_approvals,
    build_unfiled_recaps,
    build_upcoming_shifts,
)
from events.models import Event, EventStatus, Request, RequestStatus, RequestType
from pilot.models import SavedReportView
from pilot.saved_views import (
    SURFACE_RETAILER_POS,
    SURFACE_SKU_SCORECARD,
    sanitize_saved_view_filters,
    send_saved_report_view_digest,
)
from recaps import report_cache
from recaps.models import CustomRecap, CustomRecapTemplate, Recap
from recaps.weekly_digest import build_weekly_digest
from scripts import sync_cloud_scheduler
from spark_mcp.tools import ToolContext
from tenants.models import Role, Tenant, User
from tenants.tests.base import BaseGraphQLTestCase
from utils import ai_telemetry, sidebar_counts_cache
from utils.abuse.models import UsageBucket


# ─── 1. Fast non-DB ORM SQL compilation checks (<1s) ───────────────


def test_real_admin_ops_service_and_digest_functions_compile_all_orm_sql():
    """Execute the REAL functions and compile every Django QuerySet they build."""
    compiled_sql: list[str] = []

    def _compile(qs: QuerySet) -> str:
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()
        compiled_sql.append(sql)
        return sql

    def _fake_fetch_all(self: QuerySet) -> None:
        if self._result_cache is None:
            _compile(self)
            self._result_cache = []

    def _fake_count(self: QuerySet) -> int:
        _compile(self)
        return 0

    def _fake_first(self: QuerySet):
        _compile(self)
        return None

    ctx = ToolContext(tenant_id=1, tenant_name="Test Brand", user_id=1, connection=None)
    fake_admin = SimpleNamespace(
        pk=1,
        is_authenticated=True,
        is_active=True,
        is_staff=True,
        is_superuser=True,
        role=SimpleNamespace(slug="spark-admin"),
    )
    fake_tenant = Tenant(id=1, name="Test Brand", slug="test-brand")

    with (
        patch.object(QuerySet, "_fetch_all", _fake_fetch_all),
        patch.object(QuerySet, "count", _fake_count),
        patch.object(QuerySet, "first", _fake_first),
    ):
        # All 4 Admin Ops tools
        for fn in (
            admin_ops_tools.ops_unstaffed_weekend_shifts,
            admin_ops_tools.ops_recap_sla_breaches,
            admin_ops_tools.ops_low_stock_runway_portfolio,
            admin_ops_tools.ops_overdue_kits_and_compliance_queue,
        ):
            payload, count = fn(ctx, {})
            assert isinstance(payload, dict)
            assert isinstance(count, int)

        # brand_chat.service.resolve_tenant(allow_admin_default=True) -> Tenant.active()
        chat_service.resolve_tenant(fake_admin, None, allow_admin_default=True)

        # digest.services
        assert build_pending_approvals(fake_tenant).count == 0
        assert build_upcoming_shifts(fake_tenant).count == 0
        assert build_unfiled_recaps(fake_tenant).count == 0
        with patch(
            "digest.services.missing_recaps_disabled_for_tenant", return_value=True
        ):
            gated = build_unfiled_recaps(fake_tenant)
            assert gated.count == 0 and gated.rows == []

        # recaps.weekly_digest (event queries)
        with (
            patch("recaps.weekly_digest._tenant_kpi_totals_window"),
            patch(
                "recaps.weekly_digest._tenant_event_recap_counts_window",
                return_value=(0, 0),
            ),
            patch("recaps.weekly_digest._shared_recaps_window", return_value=[]),
            patch("recaps.weekly_digest._store_coverage", return_value=None),
        ):
            wd = build_weekly_digest(1)
            assert wd.completed_activations == 0
            assert wd.upcoming_total == 0

    # Ensure we actually compiled all the queries across every tested path.
    assert len(compiled_sql) >= 15
    assert any("[ARCHIVED]" in sql or "tenants_tenant" in sql for sql in compiled_sql)
    assert any("co_activation_host_id" in sql for sql in compiled_sql)
    assert any("exclude_from_dashboard" in sql for sql in compiled_sql)


# ─── 2. brand_chat.service: build_sources & store_links ────────────


def test_brand_chat_build_sources_respects_is_admin():
    runs = [
        {
            "name": "ops_unstaffed_weekend_shifts",
            "args": {},
            "payload": {"start_date": "2026-12-11", "end_date": "2026-12-13"},
            "ok": True,
            "rows": 3,
        }
    ]

    # Clients / non-ops mode must not surface Admin Ops tools as sources.
    assert (
        chat_service.build_sources(
            runs, ["ops_unstaffed_weekend_shifts"], is_admin=False
        )
        == []
    )

    admin_sources = chat_service.build_sources(
        runs, ["ops_unstaffed_weekend_shifts"], is_admin=True
    )
    assert len(admin_sources) == 1
    assert admin_sources[0]["tool"] == "ops_unstaffed_weekend_shifts"
    assert admin_sources[0]["link"] == "/schedule"
    assert admin_sources[0]["label"] == "Unstaffed shifts"


def test_brand_chat_store_links_emits_custom_and_legacy_recap_routes():
    runs = [
        {
            "name": "list_recaps",
            "ok": True,
            "payload": {
                "recaps": [
                    {
                        "recap_id": "custom-uuid-111",
                        "kind": "custom",
                        "store": "Whole Foods Lamar",
                    },
                    {
                        "recap_id": "legacy-uuid-222",
                        "kind": "legacy",
                        "store": "Central Market Westgate",
                    },
                    {
                        "uuid": "url-custom-333",
                        "store": "Sprouts South Congress",
                        "url": "https://client.igniteproductions.co/recap/view-custom/url-custom-333",
                    },
                ]
            },
        }
    ]
    answer = (
        "Top stores were Whole Foods Lamar, Central Market Westgate, "
        "and Sprouts South Congress."
    )
    with patch("recaps.store_places.named_store_links", return_value=[]):
        links = chat_service.store_links(1, answer, runs)

    by_label = {item["label"]: item["url"] for item in links}
    assert by_label["Whole Foods Lamar"] == "/recap/view-custom/custom-uuid-111"
    assert by_label["Central Market Westgate"] == "/recap/view/legacy-uuid-222"
    assert by_label["Sprouts South Congress"] == "/recap/view-custom/url-custom-333"


# ─── 3. report_cache & sidebar_counts_cache ────────────────────────


def test_cache_ignored_signal_models_include_audit_and_high_churn():
    expected_present = {
        "AuditLogEntry",
        "WorkspaceAuditLog",
        "LocationPing",
        "PushNotification",
        "WebhookDelivery",
        "McpToolCall",
        "McpThrottle",
        "WalkupRecapDraft",
        "ShiftSms",
        "RegionalAlertDelivery",
        "CheckinFieldIssue",
        "BrandChatTurn",
        "AmbassadorReadLog",
    }
    for mod in (report_cache, sidebar_counts_cache):
        assert "AbuseAuditEvent" not in mod._IGNORED_SIGNAL_MODELS
        assert expected_present.issubset(mod._IGNORED_SIGNAL_MODELS)

    # Ignored model mutations must not bump epochs or clear sidebar cache.
    epoch_before = report_cache._REPORT_MUTATION_EPOCH
    sb_epoch_before = sidebar_counts_cache._EPOCH
    for name in ("AuditLogEntry", "LocationPing", "WorkspaceAuditLog", "ShiftSms"):
        fake_sender = type(name, (), {})
        report_cache._on_any_model_mutation(sender=fake_sender)
        sidebar_counts_cache.invalidate_sidebar_counts(sender=fake_sender)
    assert report_cache._REPORT_MUTATION_EPOCH == epoch_before
    assert sidebar_counts_cache._EPOCH == sb_epoch_before


def test_report_cache_stamp_memo_caches_within_5s_and_busts_on_invalidation():
    report_cache.bump_tenant_report_cache(None)
    calls = {"n": 0}

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, _sql, _params):
            calls["n"] += 1

        def fetchone(self):
            return (f"stamp-{calls['n']}",)

    with (
        override_settings(REPORT_CACHE_STAMP_TTL_SECONDS=5.0),
        patch.object(report_cache.connection, "cursor", return_value=_FakeCursor()),
    ):
        s1 = report_cache._tenant_db_stamp(99)
        s2 = report_cache._tenant_db_stamp(99)
        assert s1 == s2 == "stamp-1"
        assert calls["n"] == 1

        # Ignored model signal does not bust the 5s stamp memo.
        report_cache._on_any_model_mutation(sender=type("LocationPing", (), {}))
        assert report_cache._tenant_db_stamp(99) == "stamp-1"
        assert calls["n"] == 1

        # Explicit invalidation busts immediately.
        report_cache.invalidate_tenant_reports(99)
        assert report_cache._tenant_db_stamp(99) == "stamp-2"
        assert calls["n"] == 2

        # Non-ignored model signal busts immediately.
        report_cache._on_any_model_mutation(sender=type("CustomRecap", (), {}))
        assert report_cache._tenant_db_stamp(99) == "stamp-3"
        assert calls["n"] == 3


# ─── 4. pilot.saved_views filter forwarding + Retailer POS surface ─


@pytest.mark.django_db
def test_saved_views_forwards_filters_and_handles_retailer_pos_surface():
    cleaned = sanitize_saved_view_filters(
        {
            "range": "90d",
            "states": ["TX", "CA"],
            "chains": "Whole Foods, H-E-B",
            "retailerFilter": "Sprouts",
            "marketFilter": "Austin, TX",
            "productIds": [10, 20],
            "storeKey": "s42",
        }
    )
    assert cleaned["states"] == "TX,CA"
    assert cleaned["productIds"] == "10,20"
    assert cleaned["storeKey"] == "s42"

    fake_tenant = SimpleNamespace(id=77, name="Demo Brand")
    fake_access = SimpleNamespace(tenant=fake_tenant, can_view_brand_consolidated=True)

    # 1) Shelf Voice forwards states (including marketFilter state) & chains (including retailerFilter).
    shelf_view = SimpleNamespace(
        tenant=fake_tenant,
        name="TX Shelf Slice",
        surface=SavedReportView.SURFACE_SHELF_VOICE,
        filters={
            "range": "30d",
            "states": "CA",
            "marketFilter": "Austin, TX",
            "chains": "Whole Foods",
            "retailerFilter": "H-E-B",
        },
        export_format=SavedReportView.FORMAT_CSV,
        recipient_emails="ops@brand.example",
    )
    with (
        patch("pilot.saved_views.system_workspace_access", return_value=fake_access),
        patch(
            "recaps.shelf_voice_hub.build_shelf_voice_hub",
            return_value={
                "audited_visits": 4,
                "osa_rate_pct": 92.5,
                "price_tag_rate_pct": 95.0,
                "missing_tag_count": 1,
                "oos_gaps_count": 0,
                "median_price": "3.99",
                "competitor_markets": [],
                "competitor_promos": [],
                "stores": [{"store_name": "Whole Foods Austin", "visit_count": 4}],
            },
        ) as mock_shelf,
    ):
        res = send_saved_report_view_digest(shelf_view, dry_run=True)
        assert res["status"] == "dry_run"
        assert res["row_count"] == 1
        _, kwargs = mock_shelf.call_args
        assert kwargs["states"] == ["CA", "TX"]
        assert kwargs["chains"] == ["Whole Foods", "H-E-B"]

    # 2) SKU Scorecard forwards states, chains, and product_ids.
    sku_view = SimpleNamespace(
        tenant=fake_tenant,
        name="Core SKUs TX",
        surface=SURFACE_SKU_SCORECARD,
        filters={
            "range": "90d",
            "states": "TX",
            "retailerFilter": "Whole Foods",
            "productIds": "11,22",
        },
        export_format=SavedReportView.FORMAT_CSV,
        recipient_emails="ops@brand.example",
    )
    fake_sc = SimpleNamespace(
        items=[
            SimpleNamespace(
                product_name="Lime Seltzer",
                category="Beverage",
                demos_count=5,
                samples_count=200,
                units_sold=40,
                units_per_demo=8.0,
                conversion_pct=20.0,
                first_time_pct=75.0,
            )
        ],
        total_skus=1,
        total_demos=5,
        total_samples=200,
        total_units_sold=40,
    )
    with (
        patch("pilot.saved_views.system_workspace_access", return_value=fake_access),
        patch(
            "recaps.sku_scorecard._compute_scorecard_sync",
            return_value=fake_sc,
        ) as mock_sc,
    ):
        res = send_saved_report_view_digest(sku_view, dry_run=True)
        assert res["status"] == "dry_run"
        assert res["row_count"] == 1
        _, kwargs = mock_sc.call_args
        assert kwargs["states"] == ["TX"]
        assert kwargs["chains"] == ["Whole Foods"]
        assert kwargs["product_ids"] == [11, 22]

    # 3) Retailer POS calls build_retailer_pos_measurement (NOT buyer store report) & builds POS CSV.
    pos_view = SimpleNamespace(
        tenant=fake_tenant,
        name="Whole Foods POS Lift",
        surface=SURFACE_RETAILER_POS,
        filters={"range": "90d", "storeKey": "s42"},
        export_format=SavedReportView.FORMAT_CSV,
        recipient_emails="ops@brand.example",
        save=MagicMock(),
    )
    fake_pos_payload = {
        "available": True,
        "coverage": {
            "matched_store_sku_weeks": 8,
            "eligible_store_sku_weeks": 10,
            "coverage_ratio": "0.8000",
        },
        "totals": {
            "adjusted_register_units": 320,
            "incremental_lift_units": "84.00",
            "incremental_contribution": "210.00",
            "roi": "0.4500",
            "lift_withheld_reason": None,
            "roi_withheld_reason": None,
        },
        "store_weeks": [
            {
                "store_label": "Whole Foods #101",
                "week_start": "2026-11-02",
                "week_end": "2026-11-08",
                "demo_count": 1,
                "rep_observed_units": 30,
                "register_units": 120,
                "crew_purchased_units": 2,
                "adjusted_register_units": 118,
                "observed_vs_baseline_diff": "32.00",
                "incremental_lift_units": "32.00",
                "eligible_brand_cost": "150.00",
                "incremental_contribution": "80.00",
                "roi": "0.4500",
                "roi_withheld_reason": None,
            }
        ],
    }
    captured_mailer = {}

    class _SpyMailer:
        def __init__(self, **kwargs):
            captured_mailer.update(kwargs)

        def send_now(self):
            return True

    with (
        patch("pilot.saved_views.system_workspace_access", return_value=fake_access),
        patch(
            "pilot.pos.build_retailer_pos_measurement",
            return_value=fake_pos_payload,
        ) as mock_pos,
        patch("pilot.saved_views.build_weekly_buyer_store_report") as mock_buyer,
        # The daily count reads the brand's plan, and this brand is not stored.
        patch("pilot.saved_views.over_daily_limit", return_value=""),
        patch("pilot.envelopes.SavedViewDigestMailer", _SpyMailer),
    ):
        res = send_saved_report_view_digest(pos_view, dry_run=False)
        assert res["status"] == "sent"
        assert res["row_count"] == 1
        mock_pos.assert_called_once()
        assert mock_pos.call_args.kwargs["store_key"] == "s42"
        mock_buyer.assert_not_called()
        metrics_map = dict(captured_mailer["metrics"])
        assert metrics_map["POS coverage"] == "8/10 (80.0%)"
        assert metrics_map["Incremental lift"] == "84.00 units"
        assert metrics_map["Demo ROI"] == "45.0%"
        assert "Whole Foods #101" in (captured_mailer["csv_text"] or "")


# ─── 5. scripts.sync_cloud_scheduler entries ───────────────────────


def test_cloud_scheduler_includes_refresh_product_knowledge_and_sales_assist():
    by_id = {spec.job_id: spec for spec in sync_cloud_scheduler.SCHEDULED_JOBS}
    assert len(sync_cloud_scheduler.SCHEDULED_JOBS) == 48

    rpk = by_id["refresh-product-knowledge"]
    assert rpk.slug == "refresh-product-knowledge"
    assert rpk.schedule == "0 9 * * 1"
    assert dict(rpk.query_params).get("action") == "refresh_all"
    assert rpk.workflow_file == "refresh-product-knowledge.yml"
    assert rpk.slug in EXPECTED_MAX_HOURS

    sa = by_id["sales-assist"]
    assert sa.slug == "sales-assist"
    assert sa.schedule == "17 15-23/2 * * 1-5"
    assert sa.workflow_file == "sales-assist.yml"
    assert sa.slug in EXPECTED_MAX_HOURS
    assert "sales-assist-renewals-due" in by_id
    assert "sales-assist-renewals-quarterly" in by_id

    for new_cron in (
        "send-overdue-invoice-reminders",
        "generate-faq-proposals",
        "check-pilot-lifecycle",
    ):
        assert new_cron in by_id
        # The owner keeps these off, so the health check does not expect them.
        assert new_cron in sync_cloud_scheduler.LEFT_ON_GITHUB
        assert new_cron not in EXPECTED_MAX_HOURS


# ─── 6. utils.ai_telemetry fail-open without DB ────────────────────


def test_ai_telemetry_fail_open_when_db_blocked_and_merges_db_spend():
    cache.clear()
    with override_settings(OPENAI_DAILY_SPEND_CAP_USD=0.5):
        usd = ai_telemetry.record_ai_usage(
            kind="json",
            model="gpt-6.1-terra",
            input_tokens=500_000,
            output_tokens=100_000,
        )
        assert usd > 0.5
        assert ai_telemetry.is_daily_spend_cap_exceeded() is True

    # Simulate cache wiped by scale-to-zero restart while DB mirror holds spend.
    cache.clear()
    with (
        override_settings(OPENAI_DAILY_SPEND_CAP_USD=10.0),
        patch.object(ai_telemetry, "_read_db_spend_usd", return_value=(12.5, 42)),
    ):
        snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
        assert snap["dailySpendUsd"] == 12.5
        assert snap["calls"] == 42
        assert snap["capExceeded"] is True
        assert ai_telemetry.is_daily_spend_cap_exceeded() is True
    # $10 is also the default stop, so the next tests would find AI switched off.
    cache.clear()

    # Verify Postgres upsert path fails open cleanly on DatabaseError.
    with (
        patch.object(ai_telemetry, "_db_access_available", return_value=True),
        patch.object(ai_telemetry.connection, "cursor", side_effect=RuntimeError("db down")),
    ):
        ai_telemetry._persist_spend_to_db(2.5)
        assert ai_telemetry._read_db_spend_usd(hours=24) == (0.0, 0)


# ─── 7. Full DB integration tests (PostgreSQL CI) ──────────────────


@pytest.mark.skipif(
    connection.vendor == "sqlite",
    reason="ArrayField migrations run on PostgreSQL CI shard suite",
)
@pytest.mark.django_db(transaction=True)
class TestP0BugFixesDatabase(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.archived_tenant = self.create_tenant(name="[ARCHIVED] Retired Brand")
        self.active_tenant = self.create_tenant(name="Live Active Brand")

    def test_resolve_tenant_uses_active_tenants_only(self):
        admin = self.create_user(
            username="p0-admin",
            email="p0-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        admin.is_staff = True
        admin.save(update_fields=["is_staff"])

        # Archived tenant has lower ID, but allow_admin_default picks Tenant.active().
        assert self.archived_tenant.id < self.active_tenant.id
        resolved = chat_service.resolve_tenant(admin, None, allow_admin_default=True)
        assert resolved is not None
        assert not resolved.is_archived

    def test_all_four_admin_ops_tools_execute_without_field_errors(self):
        ctx = ToolContext(
            tenant_id=self.active_tenant.id,
            tenant_name=self.active_tenant.name,
            user_id=self.sys.pk,
            connection=None,
        )
        for fn in (
            admin_ops_tools.ops_unstaffed_weekend_shifts,
            admin_ops_tools.ops_recap_sla_breaches,
            admin_ops_tools.ops_low_stock_runway_portfolio,
            admin_ops_tools.ops_overdue_kits_and_compliance_queue,
        ):
            payload, count = fn(ctx, {})
            assert isinstance(payload, dict)
            assert isinstance(count, int)

    def test_digest_services_filters_soft_deleted_cancelled_and_custom_recaps(self):
        now = timezone.now()
        rt = RequestType.objects.create(
            name="Demo", tenant=self.active_tenant, created_by=self.sys
        )
        st_pending = RequestStatus.objects.create(
            name="Pending", slug="pending", tenant=self.active_tenant, created_by=self.sys
        )
        ev_active_st = EventStatus.objects.create(
            name="Scheduled", slug="scheduled", tenant=self.active_tenant, created_by=self.sys
        )
        ev_cancel_st = EventStatus.objects.create(
            name="Cancelled", slug="cancelled", tenant=self.active_tenant, created_by=self.sys
        )

        # Pending approvals: live old request counted, soft-deleted old request excluded.
        old_ts = now - timedelta(hours=48)
        r_live = Request.objects.create(
            name="Live Pending",
            address="100 Main St",
            tenant=self.active_tenant,
            request_type=rt,
            status=st_pending,
            created_by=self.sys,
        )
        r_del = Request.objects.create(
            name="Deleted Pending",
            address="101 Main St",
            tenant=self.active_tenant,
            request_type=rt,
            status=st_pending,
            deleted_at=now,
            created_by=self.sys,
        )
        Request.objects.filter(id__in=[r_live.id, r_del.id]).update(created_at=old_ts)
        pending = build_pending_approvals(self.active_tenant)
        assert pending.count == 1
        assert pending.rows[0]["label"] == "Live Pending"

        # Upcoming shifts: cancelled event excluded, active event included.
        ba_role, _ = Role.objects.get_or_create(
            slug="ambassador", defaults={"name": "Ambassador"}
        )
        ba_user = User.objects.create_user(
            username="p0-ba", email="p0-ba@example.com", password="pw", role=ba_role
        )
        ba = Ambassador.objects.create(user=ba_user, created_by=self.sys)
        ev_soon_ok = Event.objects.create(
            name="Live Upcoming Shift",
            address="1 St",
            tenant=self.active_tenant,
            status=ev_active_st,
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=1, hours=4),
            created_by=self.sys,
        )
        ev_soon_cancelled = Event.objects.create(
            name="Cancelled Upcoming Shift",
            address="2 St",
            tenant=self.active_tenant,
            status=ev_cancel_st,
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=1, hours=4),
            created_by=self.sys,
        )
        AmbassadorEvent.objects.create(
            tenant=self.active_tenant,
            event=ev_soon_ok,
            ambassador=ba,
            is_approved=True,
            created_by=self.sys,
        )
        AmbassadorEvent.objects.create(
            tenant=self.active_tenant,
            event=ev_soon_cancelled,
            ambassador=ba,
            is_approved=True,
            created_by=self.sys,
        )
        upcoming = build_upcoming_shifts(self.active_tenant)
        assert upcoming.count == 1
        assert upcoming.rows[0]["event_label"] == "Live Upcoming Shift"

        # Unfiled recaps: excludes submitted CustomRecap, cancelled events, co-activation slices.
        et = self.create_event_type("Retail", self.active_tenant) if hasattr(self, "create_event_type") else None
        if et is None:
            from events.models import EventType

            et = EventType.objects.create(
                name="Retail", tenant=self.active_tenant, created_by=self.sys
            )
        tmpl = CustomRecapTemplate.objects.create(
            name="Standard",
            event_type=et,
            tenant=self.active_tenant,
            created_by=self.sys,
        )
        past_end = now - timedelta(hours=12)
        ev_unfiled = Event.objects.create(
            name="Truly Unfiled",
            address="3 St",
            tenant=self.active_tenant,
            status=ev_active_st,
            start_time=past_end - timedelta(hours=4),
            end_time=past_end,
            created_by=self.sys,
        )
        ev_filed_custom = Event.objects.create(
            name="Filed Custom",
            address="4 St",
            tenant=self.active_tenant,
            status=ev_active_st,
            start_time=past_end - timedelta(hours=4),
            end_time=past_end,
            created_by=self.sys,
        )
        CustomRecap.objects.create(
            name="Done Custom",
            event=ev_filed_custom,
            tenant=self.active_tenant,
            custom_recap_template=tmpl,
            submitted_at=now - timedelta(hours=2),
            created_by=self.sys,
        )
        Event.objects.create(
            name="Cancelled Past",
            address="5 St",
            tenant=self.active_tenant,
            status=ev_cancel_st,
            start_time=past_end - timedelta(hours=4),
            end_time=past_end,
            created_by=self.sys,
        )
        Event.objects.create(
            name="Co-Activation Slice",
            address="6 St",
            tenant=self.active_tenant,
            status=ev_active_st,
            co_activation_host=ev_unfiled,
            start_time=past_end - timedelta(hours=4),
            end_time=past_end,
            created_by=self.sys,
        )

        unfiled = build_unfiled_recaps(self.active_tenant)
        assert unfiled.count == 1
        assert unfiled.rows[0]["label"] == "Truly Unfiled"

        # Respects missing_recaps_disabled_for_tenant gate.
        with patch(
            "digest.services.missing_recaps_disabled_for_tenant", return_value=True
        ):
            gated = build_unfiled_recaps(self.active_tenant)
            assert gated.count == 0
            assert gated.rows == []

    def test_weekly_digest_excludes_cancelled_co_activation_and_dashboard_excluded(self):
        anchor = timezone.make_aware(datetime.datetime(2026, 6, 15, 10, 30, 0))
        ev_active_st = EventStatus.objects.create(
            name="Scheduled", slug="scheduled", tenant=self.active_tenant, created_by=self.sys
        )
        ev_cancel_st = EventStatus.objects.create(
            name="Cancelled", slug="cancelled", tenant=self.active_tenant, created_by=self.sys
        )

        # Trailing week: 1 real + 1 cancelled + 1 excluded_from_dashboard + 1 co_activation slice.
        host_past = Event.objects.create(
            name="Real Past",
            address="10 Main St",
            tenant=self.active_tenant,
            status=ev_active_st,
            start_time=anchor - timedelta(days=2),
            created_by=self.sys,
        )
        Event.objects.create(
            name="Cancelled Past",
            address="11 Main St",
            tenant=self.active_tenant,
            status=ev_cancel_st,
            start_time=anchor - timedelta(days=2),
            created_by=self.sys,
        )
        excluded_past = Event.objects.create(
            name="Dashboard Excluded Past",
            address="12 Main St",
            tenant=self.active_tenant,
            status=ev_active_st,
            exclude_from_dashboard=True,
            start_time=anchor - timedelta(days=2),
            created_by=self.sys,
        )
        Event.objects.create(
            name="Co-Act Slice Past",
            address="13 Main St",
            tenant=self.active_tenant,
            status=ev_active_st,
            co_activation_host=host_past,
            start_time=anchor - timedelta(days=2),
            created_by=self.sys,
        )

        # Events are counted from their approved recaps, as on the dashboard.
        for event in (host_past, excluded_past):
            Recap.objects.create(
                name=f"Recap {event.name}",
                event=event,
                approved=True,
                created_by=self.sys,
                updated_by=self.sys,
            )

        # Upcoming week: 1 real + 1 cancelled + 1 excluded_from_dashboard.
        Event.objects.create(
            name="Real Upcoming",
            address="20 Main St",
            tenant=self.active_tenant,
            status=ev_active_st,
            start_time=anchor + timedelta(days=2),
            created_by=self.sys,
        )
        Event.objects.create(
            name="Cancelled Upcoming",
            address="21 Main St",
            tenant=self.active_tenant,
            status=ev_cancel_st,
            start_time=anchor + timedelta(days=2),
            created_by=self.sys,
        )
        Event.objects.create(
            name="Dashboard Excluded Upcoming",
            address="22 Main St",
            tenant=self.active_tenant,
            status=ev_active_st,
            exclude_from_dashboard=True,
            start_time=anchor + timedelta(days=2),
            created_by=self.sys,
        )

        digest = build_weekly_digest(self.active_tenant.id, anchor)
        assert digest.completed_activations == 1
        assert digest.upcoming_total == 1
        assert [u.name for u in digest.upcoming] == ["Real Upcoming"]

    def test_ai_telemetry_daily_spend_cap_survives_cache_clear_via_db_mirror(self):
        cache.clear()
        UsageBucket.objects.filter(
            user_id=ai_telemetry._DB_SYNTHETIC_USER_ID,
            operation=ai_telemetry._DB_SPEND_OPERATION,
        ).delete()

        with override_settings(OPENAI_DAILY_SPEND_CAP_USD=1.0):
            usd = ai_telemetry.record_ai_usage(
                kind="json",
                model="gpt-6.1-terra",
                input_tokens=1_000_000,
                output_tokens=100_000,
            )
            assert usd >= 1.0
            assert ai_telemetry.is_daily_spend_cap_exceeded() is True

            # Simulate Cloud Run scale-to-zero / cold restart wiping LocMemCache.
            cache.clear()
            snap = ai_telemetry.get_ai_telemetry_snapshot(hours=24)
            assert snap["dailySpendUsd"] >= 1.0
            assert snap["capExceeded"] is True
            assert ai_telemetry.is_daily_spend_cap_exceeded() is True
