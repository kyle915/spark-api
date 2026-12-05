"""Tests for quiet-mode approveRequest/declineRequest and public approval co-brand payload."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase
from django.utils import timezone
from strawberry.relay import to_base64

from events.models import Request, RequestActivityLog, RequestStatus
from events.views import _serialize_request_for_public
from tenants.models import Role, Tenant, UserTenant

User = get_user_model()


class TestSilentRequestApprovalsAndPublicBrand(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="Liquid Death",
            slug="liquid-death",
            request_url_name="ighn-liquid-death",
        )
        self.pending, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant,
            slug="pending",
            defaults={"name": "Pending", "is_default": True},
        )
        self.approved, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant,
            slug="approved",
            defaults={"name": "Approved"},
        )
        self.declined, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant,
            slug="declined",
            defaults={"name": "Declined"},
        )
        self.admin_role, _ = Role.objects.get_or_create(
            slug=Role.SPARK_ADMIN_SLUG, defaults={"name": "Spark Admin"}
        )
        self.client_role, _ = Role.objects.get_or_create(
            slug=Role.CLIENT_SLUG, defaults={"name": "Client"}
        )
        self.admin = User.objects.create_user(
            email="admin-quiet@igniteproductions.co",
            password="pw",
            role=self.admin_role,
        )
        self.client_user = User.objects.create_user(
            email="brand-quiet@liquiddeath.com",
            password="pw",
            role=self.client_role,
        )
        UserTenant.objects.get_or_create(user=self.client_user, tenant=self.tenant)

    def test_public_approval_payload_includes_tenant_slug_and_brand_block(self):
        req = Request.objects.create(
            tenant=self.tenant,
            name="Whole Foods #101",
            status=self.pending,
        )
        payload = _serialize_request_for_public(req)
        self.assertEqual(payload["tenantName"], "Liquid Death")
        self.assertEqual(payload["tenantSlug"], "liquid-death")
        self.assertIsInstance(payload["brand"], dict)
        self.assertEqual(payload["brand"]["name"], "Liquid Death")

    async def test_silent_approve_and_decline_are_admin_only_and_send_zero_emails(self):
        from asgiref.sync import sync_to_async
        from schema_clients import schema

        old_ts = timezone.now() - timedelta(days=10)
        r_approve = await sync_to_async(Request.objects.create)(
            tenant=self.tenant,
            name="Silent Approve Store",
            status=self.pending,
            requestor_email="rep@liquiddeath.com",
        )
        r_decline = await sync_to_async(Request.objects.create)(
            tenant=self.tenant,
            name="Silent Decline Store",
            status=self.pending,
            requestor_email="rep@liquiddeath.com",
        )
        await sync_to_async(
            Request.objects.filter(pk__in=[r_approve.pk, r_decline.pk]).update
        )(created_at=old_ts, updated_at=old_ts)

        class _FakeReq:
            def __init__(self, user):
                self.user = user
                self.META = {}

        approve_gid = to_base64("RequestNode", r_approve.pk)
        decline_gid = to_base64("RequestNode", r_decline.pk)

        approve_q = """
            mutation ($input: ApproveRequestInput!) {
                approveRequest(input: $input) { success message }
            }
        """
        decline_q = """
            mutation ($input: DeclineRequestInput!) {
                declineRequest(input: $input) { success message }
            }
        """

        # Non-admin client cannot use silent mode.
        denied = await schema.execute(
            approve_q,
            variable_values={"input": {"id": approve_gid, "silent": True}},
            context_value={"request": _FakeReq(self.client_user)},
        )
        self.assertIsNone(denied.errors)
        self.assertFalse(denied.data["approveRequest"]["success"])
        self.assertIn("Spark admins", denied.data["approveRequest"]["message"])

        # SparkAdmin quiet approve & decline succeed with zero emails and preserved updated_at.
        mail.outbox.clear()
        with patch("events.mutations._notify_requestor_for_request_approved") as m_app, patch(
            "events.mutations._notify_requestor_for_request_declined"
        ) as m_dec:
            res_app = await schema.execute(
                approve_q,
                variable_values={"input": {"id": approve_gid, "silent": True}},
                context_value={"request": _FakeReq(self.admin)},
            )
            res_dec = await schema.execute(
                decline_q,
                variable_values={
                    "input": {
                        "id": decline_gid,
                        "declineReason": "Quiet cleanup",
                        "silent": True,
                    }
                },
                context_value={"request": _FakeReq(self.admin)},
            )
        self.assertIsNone(res_app.errors)
        self.assertTrue(res_app.data["approveRequest"]["success"])
        self.assertIsNone(res_dec.errors)
        self.assertTrue(res_dec.data["declineRequest"]["success"])
        m_app.assert_not_called()
        m_dec.assert_not_called()
        self.assertEqual(len(mail.outbox), 0)

        await sync_to_async(r_approve.refresh_from_db)()
        await sync_to_async(r_decline.refresh_from_db)()
        self.assertEqual(r_approve.status_id, self.approved.pk)
        self.assertEqual(r_decline.status_id, self.declined.pk)
        self.assertEqual(r_approve.updated_at, old_ts)
        self.assertEqual(r_decline.updated_at, old_ts)
        log_count = await sync_to_async(
            RequestActivityLog.objects.filter(
                request_id__in=[r_approve.pk, r_decline.pk]
            ).count
        )()
        self.assertEqual(log_count, 2)
