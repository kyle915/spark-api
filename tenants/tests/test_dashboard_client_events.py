"""The Home and Recap dashboards of a brand, a distributor and Ignite staff.

Brand A has a demo for each of two distributors, and one of the first
distributor that is kept off the dashboard. The numbers of a demo sit in their
own decimal place, so a total names the demos it was made from.
"""

import json

import pytest
from django.core.cache import cache

from recaps import models as rm
from tenants.models import InsightReport, Insights
from utils.tests.client_access_base import ClientAccessCase

HOME = """query H($filters: EventDashboardFiltersInput) {
  eventDashboard(filters: $filters) {
    globalKpis { productsSold }
    metrics { totalEvents consumersSampled
              comparisonValues { totalEvents consumersSampled } }
    monthlyTrends { dataPoints { eventsCount consumersSampled } }
    recentEvents { name }
  }
}"""
RECAPS = """query R($filters: RecapDashboardFiltersInput) {
  recapDashboard(filters: $filters) {
    metrics { totalConsumersSampled totalPurchases
              comparisonValues { totalConsumersSampled totalPurchases } }
    marketAnalysis { dataPoints { marketName consumers demos } }
  }
}"""
OPTIONS = """query {
  eventDashboardFilterOptions { rmms { name } }
  recapDashboardFilterOptions { rmms { name } }
}"""
INSIGHTS = "query L($t: ID) { latestInsights(tenantId: $t) { reports { title } } }"


@pytest.mark.django_db(transaction=True)
class TestDashboardEvents(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _demos(self, _brands):
        cache.clear()
        self.create_tenanted_user(self.staff, self.brand_a)
        self.lead = self._login("lead", "client", first_name="Rita", last_name="Vance")
        template = rm.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        # The dashboard compares a quarter with the same one a year before.
        for years, first, second, off in ((0, 1, 100, 10), (1, 2, 200, 20)):
            when = self.now.replace(year=self.now.year - years, day=15)
            for store, shoppers in (
                ("Store One", first), ("Store Two", second), ("Store Off", off),
            ):
                request, event, _ = self._demo(self.brand_a, store)
                for row in (request, event):
                    row.date = row.start_time = when
                    if store != "Store Two":
                        row.distributor = self.distributor_1
                if store == "Store Off":
                    event.exclude_from_dashboard = True
                    event.rmm_asigned = self.lead
                request.save()
                event.save()
                recap = rm.Recap.objects.create(
                    name=store, event=event, approved=True, products_sold=shoppers,
                    created_by=self.staff,
                )
                rm.Recap.objects.filter(pk=recap.pk).update(created_at=when)
                rm.ConsumerEngagements.objects.create(
                    recap=recap, total_consumer=shoppers, created_by=self.staff
                )
                custom = rm.CustomRecap.objects.create(
                    name=store, event=event, tenant=self.brand_a, approved=True,
                    custom_recap_template=template, total_engagements=shoppers,
                    created_by=self.staff, updated_by=self.staff,
                )
                rm.CustomRecap.objects.filter(pk=custom.pk).update(created_at=when)
        quarter = (self.now.month - 1) // 3 + 1
        self.filters = {
            "tenantId": str(self.brand_a.pk), "quarter": f"Q{quarter} {self.now.year}",
        }

    def _readers(self):
        """(login, demos, their shoppers, shoppers a year before)."""
        return (
            (self.client_a, 2, 101, 202),
            (self.distributor_user, 1, 1, 2),
            (self.staff, 3, 111, 222),
        )

    @pytest.mark.asyncio
    async def test_home(self):
        """Every login counts the same demos. The demo kept off the dashboard is
        only in the list that staff work from."""
        for user, demos, shoppers, before, listed in (
            (self.client_a, 2, 101, 202, False),
            (self.distributor_user, 1, 1, 2, False),
            (self.staff, 2, 101, 202, True),
        ):
            data = await self.ask(user, HOME, filters=self.filters)
            self._home_is(data["eventDashboard"], demos, shoppers, before, listed)

    def _home_is(self, page, demos, shoppers, before, listed):
        assert page["metrics"]["totalEvents"] == demos
        assert page["metrics"]["consumersSampled"] == shoppers
        assert page["metrics"]["comparisonValues"] == {
            "totalEvents": demos, "consumersSampled": before,
        }
        assert page["globalKpis"]["productsSold"] == shoppers
        months = page["monthlyTrends"]["dataPoints"]
        assert sum(m["consumersSampled"] for m in months) == shoppers
        assert sum(m["eventsCount"] for m in months) == demos
        assert ("Store Off" in json.dumps(page["recentEvents"])) is listed

    @pytest.mark.asyncio
    async def test_staff_can_look_at_the_page_of_the_brand(self):
        data = await self.ask(
            self.staff, HOME, filters={**self.filters, "clientView": True}
        )
        self._home_is(data["eventDashboard"], 2, 101, 202, listed=False)

    @pytest.mark.asyncio
    async def test_recaps(self):
        for user, demos, shoppers, before in self._readers():
            data = await self.ask(user, RECAPS, filters=self.filters)
            page = data["recapDashboard"]
            assert page["metrics"] == {
                "totalConsumersSampled": shoppers, "totalPurchases": shoppers,
                "comparisonValues": {
                    "totalConsumersSampled": before, "totalPurchases": before,
                },
            }
            markets = page["marketAnalysis"]["dataPoints"]
            assert len(markets) == demos
            assert sum(m["consumers"] for m in markets) == shoppers

    @pytest.mark.asyncio
    async def test_markets_of_custom_recaps(self):
        await rm.ConsumerEngagements.objects.all().adelete()
        await rm.Recap.objects.all().adelete()
        for user, demos, shoppers, _before in self._readers():
            data = await self.ask(user, RECAPS, filters=self.filters)
            markets = data["recapDashboard"]["marketAnalysis"]["dataPoints"]
            assert (len(markets), sum(m["demos"] for m in markets)) == (demos, shoppers)

    @pytest.mark.asyncio
    async def test_filter_lists(self):
        for user, listed in (
            (self.client_a, False), (self.distributor_user, False), (self.staff, True),
        ):
            data = await self.ask(user, OPTIONS)
            for page in data.values():
                assert ("Rita Vance" in json.dumps(page)) is listed, user.email

    @pytest.mark.asyncio
    async def test_a_summary_of_comments_the_brand_cannot_open(self):
        recap = await rm.Recap.objects.filter(name="Store Off").afirst()
        await rm.ConsumerFeedback.objects.acreate(recap=recap, quotes="Too sweet")
        today = self.now.date()
        run = await Insights.objects.acreate(
            tenant=self.brand_a, from_date=today, to_date=today, total_feedback_count=1
        )
        await InsightReport.objects.acreate(
            insights=run, title="Too sweet", content="Too sweet", priority="high"
        )
        for user, shown in ((self.client_a, False), (self.staff, True)):
            data = await self.ask(user, INSIGHTS, t=str(self.brand_a.pk))
            assert ("Too sweet" in json.dumps(data)) is shown
