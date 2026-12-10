"""Tests for Ignite-admin-only GET /api/admin/ops-triage."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client as DjangoClient
from django.utils import timezone
from strawberry.relay import to_base64

from ambassadors.models import AmbassadorEvent
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Request, RequestStatus, RequestType
from recaps.models import Recap
from receipts.models import ConsumerReceipt


@pytest.mark.django_db(transaction=True)
class TestAdminOpsTriageView(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.http = DjangoClient()

        self.admin_user = self.create_user(
            username="ops-triage-admin",
            email="ops-triage-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="ops-triage-client",
            email="ops-triage-client@brand.co",
            role=self.roles["client"],
        )

        self.tenant_urgent = self.create_tenant(name="Alpha Beverage")
        self.tenant_calm = self.create_tenant(name="Beta Snacks")
        self.tenant_archived = self.create_tenant(name="[ARCHIVED] Old Brand")

    def test_requires_authentication_and_ignite_admin(self):
        anon = self.http.get("/api/admin/ops-triage")
        assert anon.status_code == 401
        assert anon.json()["error"] == "authentication_required"

        with patch("utils.ops_triage_views._authenticated_user", return_value=self.client_user):
            forbidden = self.http.get("/api/admin/ops-triage")
        assert forbidden.status_code == 403
        assert forbidden.json()["error"] == "forbidden"

    def test_aggregates_cross_tenant_queues_and_excludes_archived(self):
        now = timezone.now()
        pending_status, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant_urgent,
            slug="pending",
            defaults={"name": "Pending", "created_by": self.admin_user},
        )
        req_type = RequestType.objects.create(
            name="Retail Demo",
            tenant=self.tenant_urgent,
            created_by=self.admin_user,
        )

        # Urgent tenant: 1 overdue (>72h) approval + 1 >24h unapproved recap + 1 pending receipt
        req = Request.objects.create(
            tenant=self.tenant_urgent,
            status=pending_status,
            request_type=req_type,
            name="Urgent Demo Request",
            date=now,
            address="123 Main St",
            coordinates=[0.0, 0.0],
            created_by=self.admin_user,
        )
        Request.objects.filter(pk=req.pk).update(created_at=now - timedelta(hours=80))

        event_urgent = self.create_event(
            name="Urgent Store Event",
            tenant=self.tenant_urgent,
            date=now - timedelta(days=2),
            start_time=now - timedelta(days=2),
            end_time=now - timedelta(days=2) + timedelta(hours=4),
        )
        Recap.objects.create(
            name="Urgent Filed Recap",
            event=event_urgent,
            submited_at=now - timedelta(hours=30),
            approved=False,
            created_by=self.admin_user,
        )
        ConsumerReceipt.objects.create(
            tenant=self.tenant_urgent,
            image="consumer-receipts/alpha/1.jpg",
            status=ConsumerReceipt.STATUS_PENDING,
        )

        # Calm tenant: 1 pending walk-up + 1 validated receipt awaiting payout
        event_calm = self.create_event(
            name="Calm Store Event",
            tenant=self.tenant_calm,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        amb_user = self.create_user(
            username="sam-walkup",
            email="sam.walker@test.co",
            role=self.roles["ambassador"],
        )
        amb = self.create_ambassador(user=amb_user)
        AmbassadorEvent.objects.create(
            event=event_calm,
            ambassador=amb,
            tenant=self.tenant_calm,
            source=AmbassadorEvent.SOURCE_WALKUP,
            is_approved=False,
            created_by=self.admin_user,
        )
        ConsumerReceipt.objects.create(
            tenant=self.tenant_calm,
            image="consumer-receipts/beta/1.jpg",
            status=ConsumerReceipt.STATUS_VALIDATED,
            paid_at=None,
        )

        # Archived tenant: should be excluded even with pending items
        ConsumerReceipt.objects.create(
            tenant=self.tenant_archived,
            image="consumer-receipts/old/1.jpg",
            status=ConsumerReceipt.STATUS_PENDING,
        )

        with patch("utils.ops_triage_views._authenticated_user", return_value=self.admin_user):
            resp = self.http.get("/api/admin/ops-triage")

        assert resp.status_code == 200
        assert resp["Cache-Control"] == "private, no-store"
        body = resp.json()
        assert body["ok"] is True

        brands = body["brands"]
        brand_names = [b["name"] for b in brands]
        by_name = {b["name"]: b for b in brands}
        assert "[ARCHIVED] Old Brand" not in by_name
        assert "Alpha Beverage" in by_name
        assert "Beta Snacks" in by_name
        assert brand_names.index("Alpha Beverage") < brand_names.index("Beta Snacks")

        alpha = by_name["Alpha Beverage"]
        assert alpha["id"] == to_base64("TenantType", self.tenant_urgent.pk)
        assert alpha["pendingApprovals"] == 1
        assert alpha["overdueApprovals72h"] == 1
        assert alpha["recapsNeedsReview"] == 1
        assert alpha["overdueRecaps24h"] == 1
        assert alpha["pendingReceipts"] == 1

        beta = by_name["Beta Snacks"]
        assert beta["pendingWalkups"] == 1
        assert beta["awaitingPayoutReceipts"] == 1

        totals = body["totals"]
        assert totals["pendingApprovals"] >= 1
        assert totals["overdueApprovals72h"] >= 1
        assert totals["recapsNeedsReview"] >= 1
        assert totals["overdueRecaps24h"] >= 1
        assert totals["pendingWalkups"] >= 1
        assert totals["pendingReceipts"] >= 1
        assert totals["awaitingPayoutReceipts"] >= 1
        assert totals["brandsWithWork"] >= 2
