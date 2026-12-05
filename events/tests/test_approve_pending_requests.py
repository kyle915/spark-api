"""Tests for ``approve_pending_requests`` + ``/internal/cron/approve-pending-requests``."""

from __future__ import annotations

import io
import json
from datetime import timedelta

import pytest
from django.core import mail
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils import timezone

from events.admin_payloads import (
    compute_sidebar_request_counts,
    list_alert_candidates,
    scoped_requests,
)
from events.models import Event, Request, RequestActivityLog
from events.tests.base import EventsGraphQLTestCase


class TestApprovePendingRequestsCronAuth(TestCase):
    """Secret gate + required tenant validation."""

    @override_settings(INTERNAL_CRON_SECRET="s3cr3t-token")
    def test_rejects_missing_secret_and_missing_tenant(self):
        rf = RequestFactory()
        match = resolve("/internal/cron/approve-pending-requests")
        unauth = match.func(
            rf.post("/internal/cron/approve-pending-requests"), **match.kwargs
        )
        self.assertEqual(unauth.status_code, 401)

        missing_tenant = match.func(
            rf.post(
                "/internal/cron/approve-pending-requests",
                {},
                HTTP_X_CRON_SECRET="s3cr3t-token",
            ),
            **match.kwargs,
        )
        self.assertEqual(missing_tenant.status_code, 400)
        self.assertEqual(json.loads(missing_tenant.content)["error"], "missing-tenant")


@pytest.mark.django_db(transaction=True)
class TestApprovePendingRequestsCommand(EventsGraphQLTestCase):
    """End-to-end DB verification: tenant isolation, zero emails, preserved updated_at, 0 approvals."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.sys = self.get_system_user()
        self.ld = self.create_tenant(name="Liquid Death", slug="liquid-death")
        self.other = self.create_tenant(name="Other Brand", slug="other-brand")

        self.ld_pending = self.create_request_status(
            name="Pending", tenant=self.ld, slug="pending", is_default=True
        )
        self.ld_queue = self.create_request_status(
            name="Queue", tenant=self.ld, slug="queue"
        )
        self.ld_approved = self.create_request_status(
            name="Approved", tenant=self.ld, slug="approved", create_event=True
        )
        self.ld_declined = self.create_request_status(
            name="Declined", tenant=self.ld, slug="declined"
        )
        self.ld_type = self.create_request_type(name="Sampling", tenant=self.ld)

        self.other_pending = self.create_request_status(
            name="Pending", tenant=self.other, slug="pending", is_default=True
        )
        self.create_request_status(
            name="Approved", tenant=self.other, slug="approved", create_event=True
        )
        self.other_type = self.create_request_type(name="Sampling", tenant=self.other)

        old_ts = timezone.now() - timedelta(days=20)
        self.r1 = Request.objects.create(
            tenant=self.ld,
            name="Tom Thumb 2580",
            address="2580 Main St",
            request_type=self.ld_type,
            status=self.ld_pending,
            requestor_email="w.legear@liquiddeath.com",
            created_by=self.sys,
        )
        self.r2 = Request.objects.create(
            tenant=self.ld,
            name="HEB 725",
            address="725 Oak Blvd",
            request_type=self.ld_type,
            status=self.ld_queue,
            requestor_email="j.wilson@liquiddeath.com",
            created_by=self.sys,
        )
        self.r_declined = Request.objects.create(
            tenant=self.ld,
            name="Declined Demo",
            address="101 Elm St",
            request_type=self.ld_type,
            status=self.ld_declined,
            created_by=self.sys,
        )
        self.r_deleted = Request.objects.create(
            tenant=self.ld,
            name="Deleted Pending Demo",
            address="202 Pine St",
            request_type=self.ld_type,
            status=self.ld_pending,
            deleted_at=old_ts,
            created_by=self.sys,
        )
        self.r_other = Request.objects.create(
            tenant=self.other,
            name="Other Brand Pending",
            address="303 Cedar Ave",
            request_type=self.other_type,
            status=self.other_pending,
            created_by=self.sys,
        )
        Request.objects.filter(
            pk__in=[self.r1.pk, self.r2.pk, self.r_declined.pk, self.r_other.pk]
        ).update(created_at=old_ts, updated_at=old_ts)
        self.old_ts = old_ts

    @override_settings(INTERNAL_CRON_SECRET="s3cr3t-token")
    def test_dry_run_leaves_rows_untouched_and_apply_clears_silently(self):
        before = compute_sidebar_request_counts(
            scoped_requests(self.ld.id), tenant_id=self.ld.id
        )
        assert before.approvals == 2

        # 1) Dry-run writes nothing
        dry_out = io.StringIO()
        call_command(
            "approve_pending_requests", "--tenant", "liquid-death", stdout=dry_out
        )
        self.r1.refresh_from_db()
        assert self.r1.status_id == self.ld_pending.id
        assert "DRY-RUN" in dry_out.getvalue()

        # 2) Apply via cron endpoint clears only Liquid Death pending/queue rows,
        # sends zero emails, preserves updated_at (no 48h unread inbox spike),
        # creates zero Event rows, and records RequestActivityLog rows.
        mail.outbox.clear()
        resp = Client().post(
            "/internal/cron/approve-pending-requests",
            {"tenant": "liquid-death", "apply": "true"},
            HTTP_X_CRON_SECRET="s3cr3t-token",
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert "after sidebar approvals=0" in body["log"]
        assert len(mail.outbox) == 0
        assert Event.objects.filter(tenant=self.ld).count() == 0

        self.r1.refresh_from_db()
        self.r2.refresh_from_db()
        self.r_declined.refresh_from_db()
        self.r_deleted.refresh_from_db()
        self.r_other.refresh_from_db()

        assert self.r1.status_id == self.ld_approved.id
        assert self.r2.status_id == self.ld_approved.id
        assert self.r1.updated_at == self.old_ts
        assert self.r2.updated_at == self.old_ts
        assert self.r_declined.status_id == self.ld_declined.id
        assert self.r_deleted.status_id == self.ld_pending.id
        assert self.r_other.status_id == self.other_pending.id

        after = compute_sidebar_request_counts(
            scoped_requests(self.ld.id), tenant_id=self.ld.id
        )
        assert after.approvals == 0
        assert list_alert_candidates(scoped_requests(self.ld.id)) == []

        logs = list(
            RequestActivityLog.objects.filter(
                tenant=self.ld, request_id__in=[self.r1.id, self.r2.id]
            )
        )
        assert len(logs) == 2
