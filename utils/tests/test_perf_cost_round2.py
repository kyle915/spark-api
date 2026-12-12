"""Regression tests for Round-2 Spark speed + GCP cost optimizations:
  1. Batch store-insights & POS evidence loading (`build_known_stores_map`, `build_store_evidence_batch`)
  2. GCS client reuse & immutable `Cache-Control` metadata (`utils/gcs.py`)
  3. Per-request GraphQL user-access memoization (`resolve_request_user_access`)
  4. 15s `sidebarCounts` TTL cache + instant model-signal invalidation (`utils/sidebar_counts_cache.py`)
  5. Consolidated `/internal/cron/shift-ops-tick` endpoint + per-step `CronRun` heartbeats
"""

from __future__ import annotations

import asyncio
from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from django.http import HttpRequest
from django.test import RequestFactory, override_settings
from django.utils import timezone

from brand_insights.models import BrandInsight
from digest.cron_views import ShiftOpsTickView
from digest.models import CronRun
from events.models import Request, RequestStatus, RequestType
from pilot.actions import (
    build_known_stores_map,
    build_store_evidence_batch,
    build_store_evidence_for_insight,
)
from pilot.models import CanonicalVisit, WorkspaceMembership
from pilot.permissions import resolve_workspace_access
from tenants.models import Role, Tenant, User
from utils import gcs
from utils.graphql.permissions import resolve_request_user_access
from utils.sidebar_counts_cache import (
    cached_sidebar_value,
    invalidate_sidebar_counts,
)


def test_gcs_upload_bytes_sets_immutable_and_image_cache_control(settings):
    settings.GS_BUCKET_NAME = "sparkio-test"
    settings.GS_PROJECT_ID = "spark-test"
    settings.GS_CREDENTIALS = None

    mock_blob = MagicMock()
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob
    mock_client_instance = MagicMock()
    mock_client_instance.bucket.return_value = mock_bucket

    with patch.object(gcs.storage, "Client", return_value=mock_client_instance):
        gcs.upload_bytes("thumbs/w400/recaps/photo1.jpg.webp", b"webp", content_type="image/webp")
        assert mock_blob.cache_control == gcs.IMMUTABLE_CACHE_CONTROL

        mock_blob_recap = MagicMock()
        mock_bucket.blob.return_value = mock_blob_recap
        gcs.upload_bytes("recaps/abc-123.jpg", b"jpeg", content_type="image/jpeg")
        assert mock_blob_recap.cache_control == gcs.IMMUTABLE_CACHE_CONTROL

        mock_blob_logo = MagicMock()
        mock_bucket.blob.return_value = mock_blob_logo
        gcs.upload_bytes("tenants/images/logo.png", b"png", content_type="image/png")
        assert mock_blob_logo.cache_control == gcs.IMAGE_CACHE_CONTROL

        mock_blob_pdf = MagicMock()
        mock_blob_pdf.cache_control = None
        mock_bucket.blob.return_value = mock_blob_pdf
        gcs.upload_bytes("recaps/pdfs/report.pdf", b"%PDF", content_type="application/pdf")
        assert mock_blob_pdf.cache_control is None


@pytest.mark.django_db
def test_resolve_request_user_access_memoizes_per_request(django_assert_num_queries):
    role, _ = Role.objects.get_or_create(slug="client", defaults={"name": "Client"})
    user = User.objects.create_user(
        email="memo-client@example.com",
        username="memo-client@example.com",
        password="pw",
        role=role,
    )
    req = HttpRequest()

    first = asyncio.run(resolve_request_user_access(user, request=req))
    assert first[0] == "client"

    with django_assert_num_queries(0):
        second = asyncio.run(resolve_request_user_access(user, request=req))
    assert second == first


@pytest.mark.django_db
def test_sidebar_counts_cache_hits_and_invalidates_on_model_save():
    invalidate_sidebar_counts()
    calls = {"n": 0}

    def _compute():
        calls["n"] += 1
        return calls["n"] * 10

    assert cached_sidebar_value(("test_counts", 1), _compute) == 10
    # Second read within 15s hits in-memory cache without re-running _compute.
    assert cached_sidebar_value(("test_counts", 1), _compute) == 10
    assert calls["n"] == 1

    # Saving a watched model (`Request`) immediately invalidates the cache.
    role, _ = Role.objects.get_or_create(slug="spark-admin", defaults={"name": "Admin"})
    admin = User.objects.create_user(
        email="cache-admin@example.com",
        username="cache-admin@example.com",
        password="pw",
        role=role,
        is_staff=True,
    )
    tenant = Tenant.objects.create(
        name="Cache Brand", request_url_name="cache-brand", created_by=admin
    )
    rtype = RequestType.objects.create(tenant=tenant, name="Sampling", created_by=admin)
    rstatus = RequestStatus.objects.create(
        tenant=tenant, name="Pending", slug="pending", created_by=admin
    )
    Request.objects.create(
        tenant=tenant,
        request_type=rtype,
        status=rstatus,
        created_by=admin,
    )

    assert cached_sidebar_value(("test_counts", 1), _compute) == 20
    assert calls["n"] == 2


@pytest.mark.django_db
def test_store_evidence_batch_matches_single_store_helper():
    role, _ = Role.objects.get_or_create(slug="client", defaults={"name": "Client"})
    owner = User.objects.create_user(
        email="batch-brand@example.com",
        username="batch-brand@example.com",
        password="pw",
        role=role,
    )
    tenant = Tenant.objects.create(
        name="Batch Brand", request_url_name="batch-brand", created_by=owner
    )
    WorkspaceMembership.objects.create(
        tenant=tenant,
        user=owner,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        status=WorkspaceMembership.STATUS_ACTIVE,
    )
    CanonicalVisit.objects.create(
        tenant=tenant,
        store_key="whole-foods-101",
        store_label="Whole Foods #101",
        chain_key="whole-foods",
        visit_date=date(2026, 11, 10),
        status=CanonicalVisit.STATUS_COMPLETED,
        rep_observed_units=42,
    )
    ins1 = BrandInsight.objects.create(
        tenant=tenant,
        kind="recommendation",
        code="rebook_top_store",
        scope_key="store:whole-foods-101",
        subject="Whole Foods #101",
        body="Strong velocity",
        template="Strong velocity",
        facts_text="visits=1",
        facts={"visits": 1},
        source="rule",
        status="published",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 20),
        generated_at=timezone.now(),
    )
    access = resolve_workspace_access(owner, tenant=tenant)
    single = build_store_evidence_for_insight(access, ins1, "whole-foods-101")
    batched = build_store_evidence_batch(access, [ins1])
    known = build_known_stores_map(tenant)

    assert "whole-foods-101" in known
    assert batched[ins1.id]["visit_count"] == single["visit_count"]
    assert batched[ins1.id]["supported_brand_cost"] == single["supported_brand_cost"]
    assert batched[ins1.id]["adjusted_register_units"] == single["adjusted_register_units"]


@pytest.mark.django_db(transaction=True)
@override_settings(INTERNAL_CRON_SECRET="test-cron-secret-xyz")
def test_shift_ops_tick_guards_secret_and_records_step_heartbeats():
    rf = RequestFactory()
    unauth = rf.post("/internal/cron/shift-ops-tick")
    assert asyncio.run(ShiftOpsTickView.as_view()(unauth)).status_code == 401

    authed = rf.post(
        "/internal/cron/shift-ops-tick?dry_run=true",
        HTTP_X_CRON_SECRET="test-cron-secret-xyz",
    )
    resp = asyncio.run(ShiftOpsTickView.as_view()(authed))
    assert resp.status_code == 200
    recorded = set(CronRun.objects.values_list("name", flat=True))
    assert {
        "activation-reminders",
        "ambassador-job-reminders",
        "send-open-shift-alerts",
        "pre-shift-checklists",
        "shift-sms",
        "send-event-confirmations",
        "no-show-alerts",
        "noshow-cascade",
        "clock-links",
    }.issubset(recorded)
