"""Purchase intent, brand awareness and event counts on the Event Dashboard.

Both sides of a rate come from the same recaps, and an event is counted the
same way in the current period, the prior period, the months and the shared
brand total. Everything runs through the real ``schema_clients``, as a brand
user and as Ignite staff.
"""

from datetime import datetime, timezone as dt_timezone
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from recaps import models as recap_models
from recaps.tenant_overview import (
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
)
from tenants.models import Goal

DASHBOARD = """
query EventDashboard($filters: EventDashboardFiltersInput) {
  eventDashboard(filters: $filters) {
    metrics {
      totalEvents consumersSampled brandAwareness purchaseIntent
      brandAwarenessBase purchaseIntentBase comparisonPeriod
      comparisonValues {
        totalEvents consumersSampled brandAwareness purchaseIntent
        brandAwarenessBase purchaseIntentBase
      }
    }
    monthlyTrends {
      dataPoints { month consumersSampled willingToPurchase conversionRate eventsCount }
    }
    performanceInsights {
      knewAboutBrand knewAboutBrandPercentage
      willingToPurchase willingToPurchasePercentage growthRate
    }
    recentEvents { name consumers intentRate }
    goalsProgress { name current }
  }
}
"""

QUARTER = "Q3 2026"
NOW = datetime(2026, 8, 12, 18, tzinfo=dt_timezone.utc)
LAST_YEAR = datetime(2025, 8, 12, 18, tzinfo=dt_timezone.utc)


@pytest.mark.django_db(transaction=True)
class TestDashboardRates(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Rates Brand")
        self.other = self.create_tenant(name="Rates Other")
        self.kits = {t.id: self._kit(t) for t in (self.tenant, self.other)}
        self.admin = self.create_user(
            username="rates-admin",
            email="rates-admin@test.com",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="rates-client",
            email="rates-client@test.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)

    # ── fixtures ──────────────────────────────────────────────────────

    def _kit(self, tenant) -> dict[str, Any]:
        event_type = self.create_event_type(name="Retail Sampling", tenant=tenant)
        template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail", event_type=event_type, tenant=tenant, created_by=self.sys
        )
        number, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name="Number", defaults={"created_by": self.sys}
        )
        section = recap_models.RecapSection.objects.create(
            name="Numbers", tenant=tenant, created_by=self.sys
        )
        fields = {
            key: recap_models.CustomField.objects.create(
                name=name,
                custom_recap_template=template,
                custom_field_type=number,
                recap_section=section,
                created_by=self.sys,
            )
            for key, name in (
                ("sampled", "Total number of consumers sampled"),
                ("willing", "How many were willing to purchase?"),
                ("aware", "How many knew about the brand?"),
            )
        }
        return {"event_type": event_type, "template": template, "fields": fields}

    def _event(self, day=NOW, tenant=None, **kwargs):
        kwargs.setdefault("date", day)
        return self.create_event(
            name=kwargs.pop("name", "Demo"), tenant=tenant or self.tenant, **kwargs
        )

    def _legacy(self, event=None, *, day=NOW, approved=True, archived=False, **counts):
        """``counts``: sampled, willing, aware. Left out means not recorded."""
        recap = recap_models.Recap.objects.create(
            name="legacy",
            event=event or self._event(day),
            total_engagements=0,
            approved=approved,
            archived_at=day if archived else None,
            created_by=self.sys,
            updated_by=self.sys,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=counts.get("sampled"),
            willing_to_purchase_consumers=counts.get("willing"),
            brand_aware_consumers=counts.get("aware"),
            created_by=self.sys,
        )
        return recap

    def _custom(
        self,
        event=None,
        *,
        day=NOW,
        tenant=None,
        approved=True,
        archived=False,
        aggregated=True,
        **counts,
    ):
        tenant = tenant or self.tenant
        kit = self.kits[tenant.id]
        recap = recap_models.CustomRecap.objects.create(
            name="custom",
            event=event or self._event(day, tenant),
            tenant=tenant,
            custom_recap_template=kit["template"],
            approved=approved,
            archived_at=day if archived else None,
            exclude_from_aggregates=not aggregated,
            created_by=self.sys,
        )
        for key, value in counts.items():
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=kit["fields"][key],
                value=str(value),
                created_by=self.sys,
            )
        return recap

    async def _ask(self, user, **filters):
        cache.clear()
        filters.setdefault("quarter", QUARTER)
        result = await self._execute_query_authenticated(
            DASHBOARD, {"filters": filters}, user, self.endpoint_path
        )
        assert result.errors is None, result.errors
        return result.data["eventDashboard"]

    async def _both(self, **filters):
        """The brand's dashboard, which a brand user and staff must agree on."""
        filters.setdefault("tenantId", str(self.tenant.id))
        brand = await self._ask(self.client_user, **filters)
        staff = await self._ask(self.admin, **filters)
        for key in ("metrics", "monthlyTrends", "performanceInsights"):
            assert brand[key] == staff[key]
        return brand

    # ── rates ─────────────────────────────────────────────────────────

    def _mixed(self, day, scale=1):
        """750 sampled. Only 250 of them, on three recaps, sit beside an
        answer: 50 willing and 25 aware."""
        self._custom(day=day, sampled=100 * scale, willing=40 * scale, aware=20 * scale)
        self._custom(day=day, sampled=500 * scale)  # sampled, no answer
        self._custom(day=day, willing=30, aware=30)  # answer, nobody sampled
        self._custom(day=day, sampled=50 * scale, willing=0, aware=0)  # recorded zero
        self._legacy(day=day, sampled=100 * scale, willing=10 * scale, aware=5 * scale)
        self._legacy(day=day, willing=9, aware=9)  # null legacy total

    @pytest.mark.asyncio
    async def test_both_sides_of_a_rate_come_from_the_same_recaps(self):
        def _seed():
            self._mixed(NOW)
            self._mixed(LAST_YEAR, scale=2)

        await sync_to_async(_seed)()
        data = await self._both()

        metrics = data["metrics"]
        assert metrics["consumersSampled"] == 750
        assert (metrics["purchaseIntent"], metrics["purchaseIntentBase"]) == (20.0, 250)
        assert (metrics["brandAwareness"], metrics["brandAwarenessBase"]) == (10.0, 250)

        prior = metrics["comparisonValues"]
        assert metrics["comparisonPeriod"] == "Q3 2025"
        assert prior["consumersSampled"] == 1500
        assert (prior["purchaseIntent"], prior["purchaseIntentBase"]) == (20.0, 500)
        assert (prior["brandAwareness"], prior["brandAwarenessBase"]) == (10.0, 500)

        [month] = data["monthlyTrends"]["dataPoints"]
        assert (month["consumersSampled"], month["eventsCount"]) == (750, 6)
        assert (month["willingToPurchase"], month["conversionRate"]) == (50, 20.0)

        # The counts printed beside each percent are the ones it is made from.
        insights = data["performanceInsights"]
        assert (
            insights["willingToPurchase"],
            insights["willingToPurchasePercentage"],
        ) == (50, 20.0)
        assert (insights["knewAboutBrand"], insights["knewAboutBrandPercentage"]) == (
            25,
            10.0,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shape", ["custom", "legacy"])
    @pytest.mark.parametrize(
        ("recorded", "rate", "base"),
        [
            ({"willing": 30, "aware": 30}, None, None),
            ({"sampled": 80}, None, None),
            ({}, None, None),
            ({"sampled": 80, "willing": 0, "aware": 0}, 0.0, 80),
            ({"sampled": 0, "willing": 0, "aware": 0}, None, None),
        ],
        ids=[
            "answer, no sampled count",
            "sampled count, no answer",
            "nothing recorded",
            "recorded zero",
            "nobody sampled",
        ],
    )
    async def test_one_recap_alone(self, shape, recorded, rate, base):
        def _seed():
            for day in (NOW, LAST_YEAR):
                getattr(self, f"_{shape}")(day=day, **recorded)

        await sync_to_async(_seed)()
        data = await self._both()

        metrics, prior = data["metrics"], data["metrics"]["comparisonValues"]
        assert metrics["consumersSampled"] == recorded.get("sampled", 0)
        for name in ("purchaseIntent", "brandAwareness"):
            assert (metrics[name], metrics[f"{name}Base"]) == (rate, base)
            # The prior floats never were null, so the base says "not recorded".
            assert (prior[name], prior[f"{name}Base"]) == (0.0, base)
        for month in data["monthlyTrends"]["dataPoints"]:
            assert month["conversionRate"] == 0.0

    @pytest.mark.asyncio
    async def test_no_recaps_at_all(self):
        data = await self._both()
        metrics = data["metrics"]
        assert (metrics["totalEvents"], metrics["consumersSampled"]) == (0, 0)
        assert (metrics["purchaseIntent"], metrics["purchaseIntentBase"]) == (
            None,
            None,
        )
        prior = metrics["comparisonValues"]
        assert (prior["totalEvents"], prior["purchaseIntent"]) == (0, 0.0)
        assert prior["purchaseIntentBase"] is None
        assert data["monthlyTrends"]["dataPoints"] == []
        assert data["performanceInsights"]["growthRate"] == 0.0

    @pytest.mark.asyncio
    async def test_a_narrowed_view_uses_the_same_rule(self):
        def _seed():
            self._mixed(NOW)
            state = event_models.State.objects.create(
                name="Texas", code="TX", created_by=self.sys
            )
            event_models.Event.objects.update(state=state)
            # Another state, which must stay out.
            self._custom(sampled=1000, willing=1000, aware=1000)
            return state.id

        state_id = await sync_to_async(_seed)()
        metrics = (await self._both(stateId=str(state_id)))["metrics"]
        assert (metrics["totalEvents"], metrics["consumersSampled"]) == (6, 750)
        assert (metrics["purchaseIntent"], metrics["purchaseIntentBase"]) == (20.0, 250)

    @pytest.mark.asyncio
    async def test_the_event_list_and_goals_use_the_same_rule(self):
        def _seed():
            event = self._event(name="Two recaps", rmm_asigned=self.client_user)
            self._custom(event, sampled=100, willing=40, aware=20)
            self._custom(event, sampled=300)
            self._legacy(event, willing=7, aware=7)
            Goal.objects.create(
                tenant=self.tenant,
                user=self.client_user,
                year=2026,
                purchase_intent_goal=50,
                brand_awareness_goal=50,
                consumer_sampling_goal=1000,
            )

        await sync_to_async(_seed)()
        data = await self._both()
        assert data["recentEvents"] == [
            {"name": "Two recaps", "consumers": 400, "intentRate": 40.0}
        ]
        current = {g["name"]: g["current"] for g in data["goalsProgress"]}
        assert sorted(current.values()) == [20.0, 40.0, 400.0]

    # ── events ────────────────────────────────────────────────────────

    def _event_cases(self, day):
        """Three events that count on ``day``, and one of every kind that
        doesn't."""
        twice = self._event(day)
        self._custom(twice, sampled=10)
        self._legacy(twice, sampled=10)
        self._custom(day=day)  # approved, with nothing recorded on it
        # No date: the start time places it.
        self._custom(self._event(day, date=None, start_time=day), sampled=10)

        self._event(day, name="no recap")
        self._custom(day=day, approved=False, sampled=1)
        self._custom(day=day, archived=True, sampled=1)
        self._legacy(day=day, archived=True, sampled=1)
        self._custom(day=day, aggregated=False, sampled=1)
        self._custom(self._event(day, exclude_from_dashboard=True), sampled=1)
        gone = event_models.Request.objects.create(
            name="deleted",
            address="1 Main St",
            tenant=self.tenant,
            created_by=self.sys,
            deleted_at=day,
            request_type=self.create_request_type(
                name=f"Retail {day.year}", tenant=self.tenant
            ),
        )
        self._custom(self._event(day, request=gone), sampled=1)
        # Dated in another quarter, though its start time is in this one.
        self._custom(
            self._event(day, date=day.replace(month=2), start_time=day), sampled=1
        )

    @pytest.mark.asyncio
    async def test_events_are_counted_one_way_everywhere(self):
        def _seed():
            self._event_cases(NOW)
            self._event_cases(LAST_YEAR)
            state = event_models.State.objects.create(
                name="Texas", code="TX", created_by=self.sys
            )
            event_models.Event.objects.update(state=state)
            window = _inclusive_dates_to_window(
                NOW.date().replace(month=7, day=1), NOW.date().replace(month=9, day=30)
            )
            return state.id, _tenant_event_recap_counts_window(self.tenant.id, window)

        state_id, (shared_events, shared_recaps) = await sync_to_async(_seed)()
        assert (shared_events, shared_recaps) == (3, 4)

        whole = (await self._both())["metrics"]
        narrowed_view = await self._both(stateId=str(state_id))
        narrowed = narrowed_view["metrics"]
        every_brand = (await self._ask(self.admin))["metrics"]
        own_brands = (await self._ask(self.client_user))["metrics"]
        for metrics in (whole, narrowed, every_brand, own_brands):
            assert metrics["totalEvents"] == 3
            assert metrics["comparisonValues"]["totalEvents"] == 3
        [month] = narrowed_view["monthlyTrends"]["dataPoints"]
        assert month["eventsCount"] == 3

    @pytest.mark.asyncio
    async def test_growth_compares_two_periods_counted_the_same_way(self):
        def _seed():
            for _ in range(12):
                self._custom(day=NOW, sampled=10)
            for _ in range(10):
                self._custom(day=LAST_YEAR, sampled=10)
            # Neither side may count these.
            for day in (NOW, LAST_YEAR):
                for _ in range(5):
                    self._event(day)
                    self._custom(day=day, approved=False, sampled=10)

        await sync_to_async(_seed)()
        data = await self._both()
        assert data["metrics"]["totalEvents"] == 12
        assert data["metrics"]["comparisonValues"]["totalEvents"] == 10
        assert data["performanceInsights"]["growthRate"] == 20.0

        # One approved recap fewer last year is too few to compare against.
        def _unapprove_one():
            recap = recap_models.CustomRecap.objects.filter(
                event__date=LAST_YEAR, approved=True
            )[0]
            recap.approved = False
            recap.save(update_fields=["approved"])

        await sync_to_async(_unapprove_one)()
        data = await self._both()
        assert data["metrics"]["comparisonValues"]["totalEvents"] == 9
        assert data["performanceInsights"]["growthRate"] == 0.0

    # ── tenant isolation ──────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_a_brand_user_never_reads_another_brands_totals(self):
        def _seed():
            self._custom(tenant=self.other, sampled=900, willing=90, aware=90)
            self._custom(
                tenant=self.other, day=LAST_YEAR, sampled=800, willing=80, aware=80
            )

        await sync_to_async(_seed)()
        theirs = await self._ask(self.client_user, tenantId=str(self.other.id))
        for figures in (theirs["metrics"], theirs["metrics"]["comparisonValues"]):
            assert (figures["totalEvents"], figures["consumersSampled"]) == (0, 0)
            assert figures["purchaseIntentBase"] is None
            assert figures["brandAwarenessBase"] is None
        staff = await self._ask(self.admin, tenantId=str(self.other.id))
        assert staff["metrics"]["consumersSampled"] == 900
