"""Tests for hasClientFeedback recap filter + StoreProfile lat/lng coordinates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz

import pytest
from strawberry.relay import to_base64

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.client_signoff import HAS_FEEDBACK, apply_signoff
from recaps.store_profile import _parse_valid_coordinates

CLIENT_FEEDBACK_QUERY = """
query ClientFeedback($tenantId: ID!) {
  customRecaps(first: 20, filters: { tenantId: $tenantId, hasClientFeedback: true }) {
    edges {
      node {
        id
        name
        clientSignoffStatus
        clientSignoffComment
      }
    }
  }
}
"""

STORE_PROFILE_COORDS_QUERY = """
query StoreCoords($tenantId: ID!, $storeKey: String!) {
  storeProfile(tenantId: $tenantId, storeKey: $storeKey) {
    storeKey
    name
    lat
    lng
  }
}
"""


def test_parse_valid_coordinates_filters_invalid_and_zero_pairs():
    assert _parse_valid_coordinates([30.2672, -97.7431]) == (30.2672, -97.7431)
    assert _parse_valid_coordinates([0.0, 0.0]) is None
    assert _parse_valid_coordinates([float("nan"), -97.7]) is None
    assert _parse_valid_coordinates(["bad", "vals"]) is None
    assert _parse_valid_coordinates([]) is None
    assert _parse_valid_coordinates(None) is None


@pytest.mark.django_db(transaction=True)
class TestInboxFeedbackAndStoreCoords(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Inbox Feedback Brand")
        self.client_user = self.create_user(
            username="inbox-client-user",
            email="buyer@inboxbrand.example",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.client_user, tenant=self.tenant)

        now = datetime.now(_tz.utc)
        self.req_type = self.create_request_type(name="Retail Sampling", tenant=self.tenant)
        self.req_status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved"
        )
        self.request_row = event_models.Request.objects.create(
            tenant=self.tenant,
            request_type=self.req_type,
            status=self.req_status,
            name="Whole Foods Lamar",
            retailer_name="Whole Foods Lamar",
            address="525 N Lamar Blvd, Austin, TX 78703",
            coordinates=[30.2705, -97.7532],
            date=now,
            created_by=self.system_user,
        )
        self.event = self.create_event(
            name="Whole Foods Lamar",
            tenant=self.tenant,
            address="525 N Lamar Blvd, Austin, TX 78703",
            coordinates=[30.2705, -97.7532],
            request=self.request_row,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.event_type = self.create_event_type(name="Sampling", tenant=self.tenant)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Default Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.with_feedback = recap_models.CustomRecap.objects.create(
            name="With Feedback Recap",
            tenant=self.tenant,
            event=self.event,
            custom_recap_template=self.template,
            approved=True,
            created_by=self.system_user,
        )
        self.without_feedback = recap_models.CustomRecap.objects.create(
            name="No Feedback Recap",
            tenant=self.tenant,
            event=self.event,
            custom_recap_template=self.template,
            approved=True,
            created_by=self.system_user,
        )
        apply_signoff(
            self.with_feedback,
            status=HAS_FEEDBACK,
            comment="Great crowd — please double check cans sold.",
            require_approved=True,
        )

    @pytest.mark.asyncio
    async def test_has_client_feedback_filter_and_store_profile_coords(self):
        tenant_gid = to_base64("Tenant", self.tenant.id)
        fb_res = await self._execute_mutation(
            CLIENT_FEEDBACK_QUERY,
            variables={"tenantId": tenant_gid},
            user=self.client_user,
        )
        assert fb_res.errors is None
        edges = fb_res.data["customRecaps"]["edges"]
        assert len(edges) == 1
        assert edges[0]["node"]["name"] == "With Feedback Recap"
        assert edges[0]["node"]["clientSignoffStatus"] == HAS_FEEDBACK

        store_key = f"s{self.request_row.id}"
        sp_res = await self._execute_mutation(
            STORE_PROFILE_COORDS_QUERY,
            variables={"tenantId": tenant_gid, "storeKey": store_key},
            user=self.client_user,
        )
        assert sp_res.errors is None
        profile = sp_res.data["storeProfile"]
        assert profile is not None
        assert abs(profile["lat"] - 30.2705) < 1e-4
        assert abs(profile["lng"] - (-97.7532)) < 1e-4
