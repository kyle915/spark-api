"""Tests for ``approve_pending_requests`` + ``/internal/cron/approve-pending-requests``."""

from __future__ import annotations

import io
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import resolve
from django.utils import timezone

from events.admin_payloads import (
    compute_sidebar_request_counts,
    list_alert_candidates,
    scoped_requests,
)
from events.models import Request, RequestActivityLog, RequestStatus
from tenants.models import Tenant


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
        import json

        self.assertEqual(json.loads(missing_tenant.content)["error"], "missing-tenant")


class TestApprovePendingRequestsCommand(TestCase):
    """End-to-end DB verification: tenant isolation, zero emails, preserved updated_at, 0 approvals."""

    def setUp(self):
        self.ld = Tenant.objects.create(name="Liquid Death", slug="liquid-death")
        self.other = Tenant.objects.create(name="Other Brand", slug="other-brand")

        self.ld_pending, _ = RequestStatus.objects.get_or_create(
            tenant=self.ld, slug="pending", defaults={"name": "Pending", "is_default": True}
        )
        self.ld_queue, _ = RequestStatus.objects.get_or_create(
            tenant=self.ld, slug="queue", defaults={"name": "Queue"}
        )
        self.ld_approved, _ = RequestStatus.objects.get_or_create(
            tenant=self.ld, slug="approved", defaults={"name": "Approved"}
        )
        self.ld_declined, _ = RequestStatus.objects.get_or_create(
            tenant=self.ld, slug="declined", defaults={"name": "Declined"}
        )

        self.other_pending, _ = RequestStatus.objects.get_or_create(
            tenant=self.other, slug="pending", defaults={"name": "Pending", "is_default": True}
        )
        RequestStatus.objects.get_or_create(
            tenant=self.other, slug="approved", defaults={"name": "Approved"}
        )

        old_ts = timezone.now() - timedelta(days=20)
        self.r1 = Request.objects.create(
            tenant=self.ld,
            name="Tom Thumb 2580",
            status=self.ld_pending,
            requestor_email="w.legear@liquiddeath.com",
        )
        self.r2 = Request.objects.create(
            tenant=self.ld,
            name="HEB 725",
            status=self.ld_queue,
            requestor_email="j.wilson@liquiddeath.com",
        )
        self.r_declined = Request.objects.create(
            tenant=self.ld,
            name="Declined Demo",
            status=self.ld_declined,
        )
        self.r_deleted = Request.objects.create(
            tenant=self.ld,
            name="Deleted Pending Demo",
            status=self.ld_pending,
            deleted_at=old_ts,
        )
        self.r_other = Request.objects.create(
            tenant=self.other,
            name="Other Brand Pending",
            status=self.other_pending,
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
        self.assertEqual(before.approvals, 2)

        # 1) Dry-run writes nothing
        dry_out = io.StringIO()
        call_command(
            "approve_pending_requests", "--tenant", "liquid-death", stdout=dry_out
        )
        self.r1.refresh_from_db()
        self.assertEqual(self.r1.status_id, self.ld_pending.id)
        self.assertIn("DRY-RUN", dry_out.getvalue())

        # 2) Apply via cron endpoint clears only Liquid Death pending/queue rows,
        # sends zero emails, preserves updated_at (no 48h unread inbox spike),
        # and records RequestActivityLog rows.
        mail.outbox.clear()
        with patch("events.signals.upsert_request_row") as mock_sheets:
            resp = self.client.post(
                "/internal/cron/approve-pending-requests",
                {"tenant": "liquid-death", "apply": "true"},
                HTTP_X_CRON_SECRET="s3cr3t-token",
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["ok"])
        self.assertIn("after sidebar approvals=0", body["log"])
        self.assertEqual(len(mail.outbox), 0)
        mock_sheets.assert_not_called()

        self.r1.refresh_from_db()
        self.r2.refresh_from_db()
        self.r_declined.refresh_from_db()
        self.r_deleted.refresh_from_db()
        self.r_other.refresh_from_db()

        self.assertEqual(self.r1.status_id, self.ld_approved.id)
        self.assertEqual(self.r2.status_id, self.ld_approved.id)
        self.assertEqual(self.r1.updated_at, self.old_ts)
        self.assertEqual(self.r2.updated_at, self.old_ts)
        self.assertEqual(self.r_declined.status_id, self.ld_declined.id)
        self.assertEqual(self.r_deleted.status_id, self.ld_pending.id)
        self.assertEqual(self.r_other.status_id, self.other_pending.id)

        after = compute_sidebar_request_counts(
            scoped_requests(self.ld.id), tenant_id=self.ld.id
        )
        self.assertEqual(after.approvals, 0)
        self.assertEqual(list_alert_candidates(scoped_requests(self.ld.id)), [])

        logs = list(
            RequestActivityLog.objects.filter(
                tenant=self.ld, request_id__in=[self.r1.id, self.r2.id]
            )
        )
        self.assertEqual(len(logs), 2)
