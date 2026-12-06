"""Tests for Ops resolution of client recap feedback (zero-migration RecapComment sentinel)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import models as recap_models
from recaps.client_signoff import (
    HAS_FEEDBACK,
    LOOKS_GOOD,
    OPS_RESOLUTION_AUTHOR_EMAIL,
    apply_signoff,
    get_signoff_resolution,
    resolve_client_signoff,
)
from recaps.recap_comments import comments_payload, create_comment
from recaps.share_render import _signoff_payload

RESOLVE_FEEDBACK_MUTATION = """
mutation ResolveFeedback($input: ResolveRecapClientFeedbackInput!) {
  resolveRecapClientFeedback(input: $input) {
    success
    message
    customRecap {
      id
      clientSignoffStatus
      clientSignoffComment
      clientSignoffResolutionNote
      clientSignoffResolvedAt
      clientSignoffResolvedBy
    }
  }
}
"""


def test_get_signoff_resolution_safe_on_fake_recap():
    class _Fake:
        client_signoff_status = HAS_FEEDBACK
        pk = None

    assert get_signoff_resolution(_Fake()) is None


@pytest.mark.django_db(transaction=True)
class TestClientSignoffResolution(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Torch Resolution")
        self.spark_admin = self.create_user(
            username="ops-resolve-admin",
            email="ops-resolve@igniteproductions.co",
            first_name="Kyle",
            last_name="Ops",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="brand-vp-user",
            email="vp@torch.example",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.client_user, tenant=self.tenant)
        now = datetime.now(_tz.utc)
        self.event = self.create_event(
            name="Whole Foods Lamar",
            tenant=self.tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=4),
        )
        self.event_type = self.create_event_type(
            name="Sampling", tenant=self.tenant
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Default Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.recap = recap_models.CustomRecap.objects.create(
            name="Whole Foods Recap",
            tenant=self.tenant,
            event=self.event,
            custom_recap_template=self.template,
            approved=True,
            created_by=self.system_user,
        )

    @pytest.mark.asyncio
    async def test_ops_resolve_reopen_client_guard_and_public_payload(self):
        # Cannot resolve before client leaves sign-off/feedback.
        with pytest.raises(ValueError, match="no client feedback"):
            await sync_to_async(resolve_client_signoff)(
                self.recap, kind="custom", note="Coached BA", actor=self.spark_admin
            )

        # Client submits feedback + normal Q&A comment.
        await sync_to_async(apply_signoff)(
            self.recap,
            status=HAS_FEEDBACK,
            comment="Setup table looked messy — please coach BA.",
            require_approved=True,
        )
        await sync_to_async(create_comment)(
            self.recap,
            kind="custom",
            author_name="Brand VP",
            author_email="vp@torch.example",
            body="Also confirm case count.",
        )

        recap_gid = to_base64("CustomRecap", self.recap.id)

        # Client user cannot resolve feedback.
        client_res = await self._execute_mutation(
            RESOLVE_FEEDBACK_MUTATION,
            variables={
                "input": {
                    "customRecapId": recap_gid,
                    "resolutionNote": "Self resolve attempt",
                }
            },
            user=self.client_user,
        )
        assert client_res.errors is None
        assert client_res.data["resolveRecapClientFeedback"]["success"] is False

        # Ops admin resolves feedback via GraphQL.
        ops_res = await self._execute_mutation(
            RESOLVE_FEEDBACK_MUTATION,
            variables={
                "input": {
                    "customRecapId": recap_gid,
                    "resolutionNote": "Coached BA & updated store kit",
                }
            },
            user=self.spark_admin,
        )
        assert ops_res.errors is None
        payload = ops_res.data["resolveRecapClientFeedback"]
        assert payload["success"] is True
        cr = payload["customRecap"]
        assert cr["clientSignoffResolutionNote"] == "Coached BA & updated store kit"
        assert cr["clientSignoffResolvedBy"] == "Kyle Ops"
        assert cr["clientSignoffResolvedAt"]

        # Public /r/:token signoff payload includes resolution; Q&A thread excludes sentinel.
        signoff_pub = await sync_to_async(_signoff_payload)(self.recap)
        assert signoff_pub is not None
        assert signoff_pub["resolutionNote"] == "Coached BA & updated store kit"
        assert signoff_pub["resolvedBy"] == "Kyle Ops"

        public_comments = await sync_to_async(comments_payload)("custom", self.recap)
        assert len(public_comments) == 1
        assert public_comments[0]["body"] == "Also confirm case count."

        sentinel_count = await sync_to_async(
            recap_models.RecapComment.objects.filter(
                custom_recap=self.recap,
                author_email=OPS_RESOLUTION_AUTHOR_EMAIL,
            ).count
        )()
        assert sentinel_count == 1

        # Reopening clears resolution cleanly.
        reopen_res = await self._execute_mutation(
            RESOLVE_FEEDBACK_MUTATION,
            variables={"input": {"customRecapId": recap_gid, "reopen": True}},
            user=self.spark_admin,
        )
        assert reopen_res.errors is None
        assert reopen_res.data["resolveRecapClientFeedback"]["success"] is True
        assert (
            reopen_res.data["resolveRecapClientFeedback"]["customRecap"][
                "clientSignoffResolutionNote"
            ]
            == ""
        )

        # Re-resolve then client submits fresh feedback -> stale resolution clears automatically.
        await sync_to_async(resolve_client_signoff)(
            self.recap,
            kind="custom",
            note="Coached BA & updated store kit",
            actor=self.spark_admin,
        )
        assert await sync_to_async(get_signoff_resolution)(
            self.recap, kind="custom"
        ) is not None
        await sync_to_async(apply_signoff)(
            self.recap,
            status=HAS_FEEDBACK,
            comment="One more question on total cans sold.",
            require_approved=True,
        )
        assert await sync_to_async(get_signoff_resolution)(
            self.recap, kind="custom"
        ) is None

        await sync_to_async(apply_signoff)(
            self.recap, status=LOOKS_GOOD, comment="", require_approved=True
        )
        assert self.recap.client_signoff_status == LOOKS_GOOD
