"""AI insights: staff run them, and clients read only what they could open."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from recaps.models import ConsumerFeedback, Recap
from tenants.insights.service import InsightsService
from tenants.models import Insights
from utils.tests.client_access_base import ClientAccessCase

LATEST = """query L($tenantId: ID) {
  latestInsights(tenantId: $tenantId) { id uuid fromDate toDate }
}"""

GENERATE = """mutation G($tenantId: ID, $enqueue: Boolean! = false) {
  generateInsights(tenantId: $tenantId, enqueue: $enqueue) {
    success enqueued insights { id }
  }
}"""


@pytest.mark.django_db(transaction=True)
class TestInsightsAccess(ClientAccessCase):
    def _comment(self, text, **recap):
        row = Recap.objects.create(
            name=text, event=self.event_1, created_by=self.staff,
            updated_by=self.staff, **recap,
        )
        ConsumerFeedback.objects.create(
            recap=row, feedback=text, created_by=self.staff, updated_by=self.staff
        )
        return row

    def _run(self, count):
        today = self.now.date()
        return Insights.objects.create(
            tenant=self.brand_a, from_date=today - timedelta(days=1),
            to_date=today + timedelta(days=1), total_feedback_count=count,
        )

    @pytest.fixture(autouse=True)
    def _comments(self, _brands):
        self.good = self._comment("approved", approved=True)
        self._comment("draft", approved=False)
        self._comment("archived", approved=True, archived_at=self.now)
        self.args = {"tenantId": to_base64("TenantType", self.brand_a.id)}

    def test_only_approved_comments_reach_the_model(self):
        with patch.object(InsightsService, "_require_openai_key"):
            rows = InsightsService(self.brand_a)._get_feedback_queryset()
        assert [row.feedback for row in rows] == ["approved"]

    @pytest.mark.asyncio
    async def test_a_run_over_drafts_stays_with_staff(self):
        """Runs made before this change read every recap."""
        await sync_to_async(self._run)(3)
        await self.assert_private(LATEST, "latestInsights", None, **self.args)

    @pytest.mark.asyncio
    async def test_a_run_over_approved_recaps_reaches_the_brand(self):
        await sync_to_async(self._run)(1)
        assert (await self.ask(self.client_a, LATEST, **self.args))["latestInsights"]
        for user in (self.client_b, self.distributor_user):
            data = await self.ask(user, LATEST, **self.args)
            assert data["latestInsights"] is None, user.email
        # Archived afterwards: its comments must leave the brand's page too.
        self.good.archived_at = self.now
        await sync_to_async(self.good.save)()
        data = await self.ask(self.client_a, LATEST, **self.args)
        assert data["latestInsights"] is None

    @pytest.mark.asyncio
    async def test_only_staff_start_a_run(self):
        with patch("tenants.dashboard.mutations.Queues") as queues:
            for user, message in (
                (self.distributor_user, "Distributor accounts have read-only access."),
                (self.ba_user, "Ambassador accounts can't make this change."),
            ):
                result = await self._execute_mutation(
                    GENERATE, {"enqueue": True, **self.args}, self.endpoint_path,
                    user=user,
                )
                assert result.data is None, user.email
                assert result.errors[0].message == message
            for user in (self.client_a, self.client_b):
                data = await self.ask(user, GENERATE, enqueue=True, **self.args)
                assert data["generateInsights"] == {
                    "success": False, "enqueued": False, "insights": None,
                }
            assert not queues.called
            data = await self.ask(self.staff, GENERATE, enqueue=True, **self.args)
            assert data["generateInsights"]["enqueued"] is True
