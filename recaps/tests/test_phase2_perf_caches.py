"""Regression tests for Phase 2 performance caches, 1,000-pin brand Account Map cap,
TrackerStatusCounts micro-cache, and GPT-6.1 Terra prompt_cache_key routing."""

from __future__ import annotations

from datetime import date, datetime, timezone as dt_tz
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from brand_chat.dates import system_prompt
from events import admin_payloads
from events.account_stores import build_store_index
from events.models import Request, RequestStatus, RequestType, Retailer
from events.request_rollups import compute_tenant_requests_rollup
from events.tests.base import EventsGraphQLTestCase
from recaps.report_types import (
    _build_activation_breakdown,
    _build_program_health,
    _build_tenant_kpis,
)
from recaps.store_profile import build_store_profile
from store_logistics.models import StoreLogisticsNote
from utils.abuse.graphql_extension import GuardrailsExtension
from utils.sidebar_counts_cache import cached_sidebar_value, invalidate_sidebar_counts


@pytest.mark.django_db
class TestPhase2PerfCaches(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.setup_default_roles()
        self.sys = self.get_system_user()
        uid = str(uuid.uuid4())[:8]
        self.tenant = self.create_tenant(name="Phase2 Cache Brand", slug=f"p2-{uid}")

    def test_account_map_store_index_and_coverage_cache_and_invalidate(self):
        cache.clear()
        rt = RequestType.objects.create(
            name="Retail Demo", tenant=self.tenant, created_by=self.sys
        )
        status, _ = RequestStatus.objects.get_or_create(
            slug="approved",
            tenant=self.tenant,
            defaults={"name": "Approved", "created_by": self.sys},
        )
        ret = Retailer.objects.create(
            name="Whole Foods",
            address="100 Main St",
            tenant=self.tenant,
            created_by=self.sys,
        )
        req = Request.objects.create(
            name="WF Austin",
            address="525 N Lamar Blvd, Austin, TX 78703",
            coordinates=[30.2701, -97.7536],
            date=timezone.now(),
            request_type=rt,
            status=status,
            retailer=ret,
            tenant=self.tenant,
            created_by=self.sys,
        )

        fixed_now = datetime(2026, 12, 4, 12, 0, tzinfo=dt_tz.utc)
        idx1 = build_store_index(self.tenant.id, now=fixed_now)
        assert req.pk in idx1.by_request

        with patch("events.account_stores._compute_store_index") as spy_idx:
            idx2 = build_store_index(self.tenant.id, now=fixed_now)
            spy_idx.assert_not_called()
        assert idx2.by_request == idx1.by_request

        cov1 = admin_payloads.compute_account_map_coverage(self.tenant.id)
        assert cov1.roster_total == 1
        with patch(
            "events.admin_payloads._compute_account_map_coverage_uncached"
        ) as spy_cov:
            cov2 = admin_payloads.compute_account_map_coverage(self.tenant.id)
            spy_cov.assert_not_called()
        assert cov2 == cov1

        # Adding a new retailer + request invalidates both caches immediately
        ret2 = Retailer.objects.create(
            name="Sprouts",
            address="200 Oak St",
            tenant=self.tenant,
            created_by=self.sys,
        )
        req2 = Request.objects.create(
            name="Sprouts Austin",
            address="4006 S Lamar Blvd, Austin, TX 78704",
            coordinates=[30.2367, -97.7916],
            date=timezone.now(),
            request_type=rt,
            status=status,
            retailer=ret2,
            tenant=self.tenant,
            created_by=self.sys,
        )
        cov3 = admin_payloads.compute_account_map_coverage(self.tenant.id)
        assert cov3.roster_total == 2
        idx3 = build_store_index(self.tenant.id, now=fixed_now)
        assert req2.pk in idx3.by_request

    def test_rollup_kpis_health_and_store_profile_cache_and_invalidate(self):
        cache.clear()
        rt = RequestType.objects.create(
            name="Retail Demo", tenant=self.tenant, created_by=self.sys
        )
        status, _ = RequestStatus.objects.get_or_create(
            slug="completed",
            tenant=self.tenant,
            defaults={"name": "Completed", "created_by": self.sys},
        )
        req = Request.objects.create(
            name="HEB Mueller",
            address="1801 E 51st St, Austin, TX 78723",
            coordinates=[30.3016, -97.7077],
            date=datetime(2026, 12, 1, 16, 0, tzinfo=dt_tz.utc),
            request_type=rt,
            status=status,
            tenant=self.tenant,
            created_by=self.sys,
        )

        rollup1 = compute_tenant_requests_rollup(tenant_id=self.tenant.id)
        assert rollup1.total_count == 1
        with patch(
            "events.request_rollups._compute_tenant_requests_rollup_uncached"
        ) as spy_r:
            assert compute_tenant_requests_rollup(tenant_id=self.tenant.id).total_count == 1
            spy_r.assert_not_called()

        kpis1 = _build_tenant_kpis(self.tenant.id, 2026)
        with patch("recaps.report_types.tenant_kpi_totals") as spy_k:
            assert _build_tenant_kpis(self.tenant.id, 2026) == kpis1
            spy_k.assert_not_called()

        ab1 = _build_activation_breakdown(
            self.tenant.id, date(2026, 1, 1), date(2026, 12, 31)
        )
        with patch("recaps.report_types.tenant_activation_breakdown") as spy_ab:
            assert (
                _build_activation_breakdown(
                    self.tenant.id, date(2026, 1, 1), date(2026, 12, 31)
                )
                == ab1
            )
            spy_ab.assert_not_called()

        ph1 = _build_program_health(
            self.tenant.id, date(2026, 1, 1), date(2026, 12, 31)
        )
        assert ph1.scheduled == 1
        with patch("recaps.report_types.tenant_program_health") as spy_ph:
            assert (
                _build_program_health(
                    self.tenant.id, date(2026, 1, 1), date(2026, 12, 31)
                ).scheduled
                == 1
            )
            spy_ph.assert_not_called()

        s_key = f"s{req.pk}"
        prof1 = build_store_profile(
            self.tenant.id, s_key, staff=True, today=date(2026, 12, 4)
        )
        assert prof1 is not None
        with patch("recaps.store_profile._build_store_profile_uncached") as spy_sp:
            prof2 = build_store_profile(
                self.tenant.id, s_key, staff=True, today=date(2026, 12, 4)
            )
            spy_sp.assert_not_called()
        assert prof2 is not None and prof2.store_key == s_key

        # Updating logistics note or adding a request invalidates immediately
        StoreLogisticsNote.objects.create(
            tenant=self.tenant,
            place_key=f"{self.tenant.id}|manual|{s_key}",
            store_key_hint=s_key,
            store_name="HEB Mueller",
            notes="Check in at customer service desk",
        )
        prof3 = build_store_profile(
            self.tenant.id, s_key, staff=True, today=date(2026, 12, 4)
        )
        assert prof3 is not None

        Request.objects.create(
            name="HEB South Congress",
            address="2400 S Congress Ave, Austin, TX 78704",
            coordinates=[30.2403, -97.7524],
            date=datetime(2026, 12, 2, 16, 0, tzinfo=dt_tz.utc),
            request_type=rt,
            status=status,
            tenant=self.tenant,
            created_by=self.sys,
        )
        assert compute_tenant_requests_rollup(tenant_id=self.tenant.id).total_count == 2
        assert (
            _build_program_health(
                self.tenant.id, date(2026, 1, 1), date(2026, 12, 31)
            ).scheduled
            == 2
        )

        # Direct QuerySet.update() on Tenant settings (bypassing post_save & updated_at)
        # immediately busts _build_tenant_kpis via the tenants_tenant DB stamp.
        from tenants.models import Tenant

        assert [s.key for s in _build_tenant_kpis(self.tenant.id).trend_series] == [
            "engagements",
            "samples",
        ]
        Tenant.objects.filter(id=self.tenant.id).update(
            insights_trend_series=Tenant.TREND_SERIES_SALES
        )
        assert [s.key for s in _build_tenant_kpis(self.tenant.id).trend_series] == [
            "consumersSampled",
            "unitsSold",
        ]

    @override_settings(SIDEBAR_COUNTS_CACHE_TTL_SECONDS=15.0)
    def test_tracker_status_counts_micro_cache_invalidates_on_request_save(self):
        invalidate_sidebar_counts()
        rt = RequestType.objects.create(
            name="Retail Demo", tenant=self.tenant, created_by=self.sys
        )
        status, _ = RequestStatus.objects.get_or_create(
            slug="pending",
            tenant=self.tenant,
            defaults={"name": "Pending", "created_by": self.sys},
        )

        calls = 0

        def _compute():
            nonlocal calls
            calls += 1
            return admin_payloads.compute_tracker_status_counts(
                Request.objects.filter(tenant=self.tenant, deleted_at__isnull=True)
            )

        c1 = cached_sidebar_value(
            ("tracker_status_counts", self.tenant.id, "", ()), _compute
        )
        c2 = cached_sidebar_value(
            ("tracker_status_counts", self.tenant.id, "", ()), _compute
        )
        assert calls == 1
        assert c1.total == 0 and c2.total == 0

        Request.objects.create(
            name="New Req",
            address="100 Congress Ave, Austin, TX 78701",
            request_type=rt,
            status=status,
            tenant=self.tenant,
            created_by=self.sys,
        )
        c3 = cached_sidebar_value(
            ("tracker_status_counts", self.tenant.id, "", ()), _compute
        )
        assert calls == 2
        assert c3.total == 1


def test_brand_page_cap_allows_1000_account_map_pins_while_clamping_other_lists_to_200():
    from graphql import OperationDefinitionNode, parse

    doc = parse(
        """
        query TestCaps($pinFirst: Int, $reqFirst: Int) {
          accountMapPins(first: $pinFirst) { id }
          requests(first: $reqFirst) { edges { node { id } } }
        }
        """
    )
    op = next(d for d in doc.definitions if isinstance(d, OperationDefinitionNode))
    variables = {"pinFirst": 1000, "reqFirst": 500}
    GuardrailsExtension._clamp_page_sizes(
        op,
        {},
        variables,
        200,
        field_caps={"accountMapPins": 1000},
    )
    assert variables["pinFirst"] == 1000
    assert variables["reqFirst"] == 200

    variables_over = {"pinFirst": 2000}
    GuardrailsExtension._clamp_page_sizes(
        op,
        {},
        variables_over,
        200,
        field_caps={"accountMapPins": 1000},
    )
    assert variables_over["pinFirst"] == 1000


def test_system_prompt_places_static_rules_prefix_before_dynamic_brand_and_date():
    p1 = system_prompt("Liquid Death", date(2026, 12, 4), is_admin=False)
    p2 = system_prompt("Pivot Energy", date(2026, 12, 5), is_admin=True)
    # First 1,500+ chars are 100% identical across brands and dates for KV prefix caching
    assert p1[:1500] == p2[:1500]
    assert "Liquid Death" in p1
    assert "Pivot Energy" in p2
