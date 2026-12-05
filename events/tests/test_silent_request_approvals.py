"""Tests for quiet-mode approveRequest/declineRequest and public approval co-brand payload."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.core import mail
from django.utils import timezone

from events.models import Event, Request, RequestActivityLog
from events.tests.base import EventsGraphQLTestCase
from events.views import _serialize_request_for_public


@pytest.mark.django_db(transaction=True)
class TestSilentRequestApprovalsAndPublicBrand(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(
            name="Liquid Death",
            slug="liquid-death",
            request_url_name="ighn-liquid-death",
        )
        self.admin = self.create_user(
            username="quiet-admin",
            email="admin-quiet@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        self.create_tenanted_user(user=self.admin, tenant=self.tenant)
        self.client_user = self.create_user(
            username="quiet-client",
            email="brand-quiet@liquiddeath.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.client_user, tenant=self.tenant)

        self.pending = self.create_request_status(
            name="Pending",
            tenant=self.tenant,
            slug="pending",
            is_default=True,
        )
        self.approved = self.create_request_status(
            name="Approved",
            tenant=self.tenant,
            slug="approved",
            create_event=True,
        )
        self.declined = self.create_request_status(
            name="Declined",
            tenant=self.tenant,
            slug="declined",
        )
        self.request_type = self.create_request_type(
            name="Sampling",
            tenant=self.tenant,
        )

    def test_public_approval_payload_includes_tenant_slug_and_brand_block(self):
        req = Request.objects.create(
            tenant=self.tenant,
            name="Whole Foods #101",
            address="123 Main St",
            request_type=self.request_type,
            status=self.pending,
            created_by=self.sys,
        )
        payload = _serialize_request_for_public(req)
        assert payload["tenantName"] == "Liquid Death"
        assert payload["tenantSlug"] == "liquid-death"
        assert isinstance(payload["brand"], dict)
        assert payload["brand"]["name"] == "Liquid Death"

    @pytest.mark.asyncio
    async def test_silent_approve_and_decline_are_admin_only_and_send_zero_emails(self):
        old_ts = timezone.now() - timedelta(days=10)
        r_approve = await sync_to_async(Request.objects.create)(
            tenant=self.tenant,
            name="Silent Approve Store",
            address="123 Main St",
            request_type=self.request_type,
            status=self.pending,
            requestor_email="rep@liquiddeath.com",
            created_by=self.sys,
        )
        r_decline = await sync_to_async(Request.objects.create)(
            tenant=self.tenant,
            name="Silent Decline Store",
            address="456 Oak Ave",
            request_type=self.request_type,
            status=self.pending,
            requestor_email="rep@liquiddeath.com",
            created_by=self.sys,
        )
        await sync_to_async(
            Request.objects.filter(pk__in=[r_approve.pk, r_decline.pk]).update
        )(created_at=old_ts, updated_at=old_ts)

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
        denied = await self._execute_mutation_authenticated(
            approve_q,
            {"input": {"id": str(r_approve.id), "silent": True}},
            user=self.client_user,
        )
        assert denied.errors is None, denied.errors
        assert denied.data["approveRequest"]["success"] is False
        assert "Spark admins" in denied.data["approveRequest"]["message"]

        # SparkAdmin quiet approve & decline succeed with zero emails, zero Event
        # materialization, and preserved updated_at.
        mail.outbox.clear()
        with patch(
            "events.mutations._notify_requestor_for_request_approved"
        ) as m_app, patch(
            "events.mutations._notify_requestor_for_request_declined"
        ) as m_dec:
            res_app = await self._execute_mutation_authenticated(
                approve_q,
                {"input": {"id": str(r_approve.id), "silent": True}},
                user=self.admin,
            )
            res_dec = await self._execute_mutation_authenticated(
                decline_q,
                {
                    "input": {
                        "id": str(r_decline.id),
                        "declineReason": "Quiet cleanup",
                        "silent": True,
                    }
                },
                user=self.admin,
            )

        assert res_app.errors is None, res_app.errors
        assert res_app.data["approveRequest"]["success"] is True, res_app.data
        assert res_dec.errors is None, res_dec.errors
        assert res_dec.data["declineRequest"]["success"] is True, res_dec.data
        m_app.assert_not_called()
        m_dec.assert_not_called()
        assert len(mail.outbox) == 0

        await sync_to_async(r_approve.refresh_from_db)()
        await sync_to_async(r_decline.refresh_from_db)()
        assert r_approve.status_id == self.approved.pk
        assert r_decline.status_id == self.declined.pk
        assert r_approve.updated_at == old_ts
        assert r_decline.updated_at == old_ts
        event_count = await sync_to_async(
            Event.objects.filter(tenant=self.tenant).count
        )()
        assert event_count == 0
        log_count = await sync_to_async(
            RequestActivityLog.objects.filter(
                request_id__in=[r_approve.pk, r_decline.pk]
            ).count
        )()
        assert log_count == 2
