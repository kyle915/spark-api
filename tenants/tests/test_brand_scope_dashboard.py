"""The dashboard totals never come from a brand the login is not on."""

import pytest

from recaps.models import ConsumerEngagements, Recap
from utils.tests.client_access_base import ClientAccessCase

TOTAL = """query D($filters: EventDashboardFiltersInput) {
  eventDashboard(filters: $filters) { metrics { consumersSampled } } }"""


@pytest.mark.django_db(transaction=True)
class TestDashboardTotals(ClientAccessCase):
    async def _recap(self, event, consumers):
        recap = await Recap.objects.acreate(
            name="Recap", event=event, approved=True, created_by=self.staff,
        )
        await ConsumerEngagements.objects.acreate(
            recap=recap, total_consumer=consumers, created_by=self.staff,
        )

    @pytest.mark.asyncio
    async def test_consumers_sampled(self):
        await self._recap(self.event_1, 7)
        await self._recap(self.event_b, 40)

        async def _total(user, brand):
            data = await self.ask(
                user, TOTAL, filters={"tenantId": str(brand.pk)}
            )
            return data["eventDashboard"]["metrics"]["consumersSampled"]

        assert await _total(self.client_a, self.brand_a) == 7
        assert await _total(self.client_b, self.brand_b) == 40
        assert await _total(self.staff, self.brand_b) == 40
        for user in (self.client_a, self.distributor_user, self.ba_user):
            assert await _total(user, self.brand_b) != 40, user.email
