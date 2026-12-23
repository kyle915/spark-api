"""Every conversion rate comes with the count it divides by.

A field event at the same store is people sampled that no rate may use, so
the sampled count and the conversion base always differ here. Also the change
since last month on the executive snapshot, and purchase intent on field
events. Runs through the real ``schema_clients``, as a brand user and as staff.
"""

from datetime import date, datetime, timezone as dt_timezone
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.test import Client

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from recaps import models as recap_models
from recaps.store_places import tenant_places
from utils.ai_text import AiUnavailable

FUNNEL = """
query($tenantId: ID!, $startDate: String, $endDate: String) {
  tenantProgramDashboardInsights(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate
  ) {
    funnel { consumersSampled unitsSold conversionPct conversionBase }
  }
}
"""

STORE = """
query($tenantId: ID!, $storeKey: String!) {
  storeProfile(tenantId: $tenantId, storeKey: $storeKey) {
    summary shareToken
    totals { consumers unitsSold conversion conversionBase }
    visits { date status consumers unitsSold conversion conversionBase }
  }
}
"""

HIGHLIGHT = """
query($tenantId: ID!, $month: String!) {
  monthHighlight(tenantId: $tenantId, month: $month) {
    caption
    store { consumers unitsSold conversion conversionBase }
  }
}
"""

PORTFOLIO = """
query($startDate: String, $endDate: String, $tenantIds: [ID!]) {
  multiBrandPortfolio(startDate: $startDate, endDate: $endDate, tenantIds: $tenantIds) {
    totalEventsApproved priorTotalEventsApproved
    totalRecapsApproved priorTotalRecapsApproved
    totalConsumersSampled totalUnitsSold
    overallConversionPct totalConversionSold totalConversionBase
    recapsDeltaPct consumersSampledDeltaPct unitsSoldDeltaPct conversionDeltaPp
    brands {
      tenantName eventsApproved recapsApproved consumersSampled unitsSold
      conversionPct conversionSold conversionBase
    }
  }
}
"""

SNAPSHOT = """
query($tenantId: ID!, $year: Int, $month: Int) {
  executiveSnapshot(tenantId: $tenantId, year: $year, month: $month) {
    changeNote
    kpis { key label formattedValue deltaLabel direction }
    topDoors { storeName market recaps consumersSampled unitsSold conversionLabel }
  }
}
"""

CHANNELS = """
query($tenantId: ID!, $startDate: String, $endDate: String) {
  tenantChannelSplit(tenantId: $tenantId, startDate: $startDate, endDate: $endDate) {
    fieldSampled fieldPurchaseIntentPct
  }
}
"""

OCTOBER = {"startDate": "2026-10-01", "endDate": "2026-10-31"}


def _pct(sold, base):
    return round(sold / base * 100, 1)


@pytest.mark.django_db(transaction=True)
class TestConversionBase(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Base Brand")
        self.second = self.create_tenant(name="Base Second")
        self.texas = event_models.State.objects.create(
            name="Texas", code="TX", created_by=self.sys
        )
        self.kits = {
            (tenant.id, channel): self._kit(tenant, channel)
            for tenant in (self.tenant, self.second)
            for channel in ("Retail Sampling", "Festival")
        }
        self.admin = self.create_user(
            username="base-admin",
            email="base-admin@test.com",
            role=self.roles["spark_admin"],
        )
        self.client_user = self.create_user(
            username="base-client",
            email="base-client@test.com",
            role=self.roles["client"],
        )
        for tenant in (self.tenant, self.second):
            self.create_tenanted_user(self.client_user, tenant)
        with patch("utils.ai_text.generate_json", side_effect=AiUnavailable("off")):
            yield

    # ── fixtures ──────────────────────────────────────────────────────

    def _kit(self, tenant, channel) -> dict[str, Any]:
        event_type = self.create_event_type(name=channel, tenant=tenant)
        template = recap_models.CustomRecapTemplate.objects.create(
            name=channel, event_type=event_type, tenant=tenant, created_by=self.sys
        )
        number, _ = recap_models.CustomRecapFieldType.objects.get_or_create(
            name="Number", defaults={"created_by": self.sys}
        )
        section = recap_models.RecapSection.objects.create(
            name=f"{channel} numbers", tenant=tenant, created_by=self.sys
        )
        retailer, _ = event_models.Retailer.objects.get_or_create(
            name="Kroger", tenant=tenant, defaults={"created_by": self.sys}
        )
        return {
            "event_type": event_type,
            "template": template,
            "retailer": retailer,
            "request_type": self.create_request_type(name=channel, tenant=tenant),
            "fields": {
                key: recap_models.CustomField.objects.create(
                    name=name,
                    custom_recap_template=template,
                    custom_field_type=number,
                    recap_section=section,
                    created_by=self.sys,
                )
                for key, name in (
                    ("sampled", "Total number of consumers sampled"),
                    ("sold", "Cans sold"),
                    ("willing", "How many were willing to purchase?"),
                    ("given", "Samples given"),
                )
            },
        }

    def _event(
        self, day, *, channel="Retail Sampling", tenant=None, street="100 Texas Ave"
    ):
        tenant = tenant or self.tenant
        kit = self.kits[(tenant.id, channel)]
        address = f"{street}, Houston, TX 77001"
        request = event_models.Request.objects.create(
            name="Kroger demo",
            address=address,
            tenant=tenant,
            state=self.texas,
            retailer=kit["retailer"],
            request_type=kit["request_type"],
            created_by=self.sys,
        )
        return self.create_event(
            name=f"Kroger {day}",
            tenant=tenant,
            address=address,
            state=self.texas,
            date=datetime(day.year, day.month, day.day, 18, tzinfo=dt_timezone.utc),
            retailer=kit["retailer"],
            event_type=kit["event_type"],
            request=request,
        )

    def _recap(
        self,
        day,
        *,
        event=None,
        channel="Retail Sampling",
        tenant=None,
        street="100 Texas Ave",
        approved=True,
        **counts,
    ):
        tenant = tenant or self.tenant
        kit = self.kits[(tenant.id, channel)]
        recap = recap_models.CustomRecap.objects.create(
            name="recap",
            approved=approved,
            tenant=tenant,
            event=event
            or self._event(day, channel=channel, tenant=tenant, street=street),
            custom_recap_template=kit["template"],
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

    def _legacy(
        self,
        day,
        *,
        channel="Retail Sampling",
        street="100 Texas Ave",
        sampled,
        willing=None,
        sold=0,
    ):
        recap = recap_models.Recap.objects.create(
            name="legacy",
            event=self._event(day, channel=channel, street=street),
            total_engagements=0,
            products_sold=sold,
            approved=True,
            created_by=self.sys,
            updated_by=self.sys,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=sampled,
            willing_to_purchase_consumers=willing,
            created_by=self.sys,
        )

    def _october(self):
        """Five retail recaps, 450 sampled and 85 sold, and a field event at
        the first store with 900 more people."""
        for i in range(4):
            self._recap(date(2026, 10, 5 + i), sampled=100, sold=20)
        self._recap(date(2026, 10, 9), sampled=50, sold=5, street="9 Elm St")
        self._recap(date(2026, 10, 10), channel="Festival", sampled=900, sold=3)
        self._recap(date(2026, 10, 11), approved=False, sampled=5000, sold=5000)

    async def _ask(self, query, user, **variables):
        cache.clear()
        result = await self._execute_query_authenticated(
            query, variables, user, self.endpoint_path
        )
        assert result.errors is None, result.errors
        [answer] = result.data.values()
        return answer

    async def _both(self, query, **variables):
        variables.setdefault("tenantId", str(self.tenant.id))
        brand = await self._ask(query, self.client_user, **variables)
        assert await self._ask(query, self.admin, **variables) == brand
        return brand

    # ── the base beside each rate ─────────────────────────────────────

    @pytest.mark.asyncio
    async def test_the_funnel_rate_comes_with_its_base(self):
        await sync_to_async(self._october)()
        funnel = (await self._both(FUNNEL, **OCTOBER))["funnel"]
        assert funnel["consumersSampled"] == 1350
        assert (funnel["unitsSold"], funnel["conversionBase"]) == (85, 450)
        assert funnel["conversionPct"] == _pct(85, 450)

    @pytest.mark.asyncio
    async def test_a_field_event_alone_has_no_rate_and_no_base(self):
        await sync_to_async(self._recap)(
            date(2026, 10, 10), channel="Festival", sampled=900, sold=3
        )
        funnel = (await self._both(FUNNEL, **OCTOBER))["funnel"]
        assert funnel["consumersSampled"] == 900
        assert (funnel["conversionPct"], funnel["conversionBase"]) == (None, 0)

    @pytest.mark.asyncio
    async def test_a_store_rate_comes_with_its_base_here_and_on_the_public_page(self):
        await sync_to_async(self._october)()

        def _key():
            request = event_models.Request.objects.filter(tenant=self.tenant).order_by(
                "pk"
            )[0]
            return tenant_places(self.tenant.id).index.store_for_request(request.pk)

        key = await sync_to_async(_key)()
        # The public link is signed on each build, so it differs every time.
        store = await self._ask(
            STORE, self.client_user, tenantId=str(self.tenant.id), storeKey=key
        )
        totals = store["totals"]
        assert totals == {
            "consumers": 1300,
            "unitsSold": 80,
            "conversion": _pct(80, 400),
            "conversionBase": 400,
        }
        assert (
            "a conversion rate of 20% (80 sold of 400 counted for conversion)"
            in (store["summary"])
        )
        visits = {v["date"]: v for v in store["visits"]}
        retail, field = visits["2026-10-05"], visits["2026-10-10"]
        assert (retail["conversion"], retail["conversionBase"]) == (20.0, 100)
        assert (field["consumers"], field["conversion"], field["conversionBase"]) == (
            900,
            None,
            None,
        )

        page = await sync_to_async(Client().get)(
            f"/api/public/store-dossier/{store['shareToken']}"
        )
        profile = page.json()["profile"]
        assert profile["totals"]["conversionBase"] == 400
        public = {v["date"]: v["conversionBase"] for v in profile["visits"]}
        assert (public["2026-10-05"], public["2026-10-10"]) == (100, None)

    @pytest.mark.asyncio
    async def test_the_month_highlight_comes_with_its_base(self):
        await sync_to_async(self._october)()
        highlight = await self._both(HIGHLIGHT, month="2026-10")
        assert highlight["store"] == {
            "consumers": 1300,
            "unitsSold": 80,
            "conversion": _pct(80, 400),
            "conversionBase": 400,
        }
        assert "a 20% conversion on 400 counted for conversion." in highlight["caption"]

    @pytest.mark.asyncio
    async def test_the_portfolio_counts_events_and_shows_what_each_rate_is_made_of(
        self,
    ):
        def _seed():
            self._october()
            # A second recap on one event: one event, two recaps.
            event = self._event(date(2026, 10, 12), tenant=self.second)
            for _ in range(2):
                self._recap(None, event=event, tenant=self.second, sampled=100, sold=30)
            self._recap(date(2026, 9, 20), sampled=10, sold=1)

        await sync_to_async(_seed)()
        brands = [str(self.tenant.id), str(self.second.id)]
        view = await self._both(PORTFOLIO, tenantIds=brands, **OCTOBER)
        rows = {row["tenantName"]: row for row in view["brands"]}
        first, second = rows["Base Brand"], rows["Base Second"]
        assert (first["eventsApproved"], first["recapsApproved"]) == (6, 6)
        assert (second["eventsApproved"], second["recapsApproved"]) == (1, 2)
        assert (first["conversionSold"], first["conversionBase"]) == (85, 450)
        assert (second["conversionSold"], second["conversionBase"]) == (60, 200)
        for row in rows.values():
            assert row["conversionPct"] == _pct(
                row["conversionSold"], row["conversionBase"]
            )

        assert (view["totalEventsApproved"], view["totalRecapsApproved"]) == (7, 8)
        assert (view["priorTotalEventsApproved"], view["priorTotalRecapsApproved"]) == (
            1,
            1,
        )
        assert (view["totalConversionSold"], view["totalConversionBase"]) == (145, 650)
        assert view["overallConversionPct"] == _pct(145, 650)
        # Eight recaps against one: no change is shown.
        for key in (
            "recapsDeltaPct",
            "consumersSampledDeltaPct",
            "unitsSoldDeltaPct",
            "conversionDeltaPp",
        ):
            assert view[key] is None

    # ── the snapshot's stores ─────────────────────────────────────────

    async def _snapshot(self):
        data = await self._both(SNAPSHOT, year=2026, month=10)
        doors = [
            (
                door["market"],
                door["recaps"],
                door["consumersSampled"],
                door["unitsSold"],
                door["conversionLabel"],
            )
            for door in data["topDoors"]
        ]
        return {k["key"]: k["formattedValue"] for k in data["kpis"]}, doors

    @pytest.mark.asyncio
    async def test_the_snapshot_rate_and_stores_are_the_dashboards(self):
        """The field event is in the people sampled and in no rate, and the
        store it was at is ranked on its demos alone."""
        await sync_to_async(self._october)()
        kpis, doors = await self._snapshot()
        assert kpis["sampled"] == "1,350"
        assert kpis["conversion"] == f"{_pct(85, 450)}%"
        assert doors == [
            ("Houston, TX", 4, 400, 80, "20.0%"),
            ("Houston, TX", 1, 50, 5, "10.0%"),
        ]

    @pytest.mark.asyncio
    async def test_the_snapshot_ranks_a_store_on_both_kinds_of_recap(self):
        def _seed():
            day = date(2026, 10, 5)
            self._recap(day, sampled=700, sold=70)
            self._legacy(day, sampled=700, sold=210)
            self._legacy(day, sampled=80, sold=40, street="22 Oak St")
            self._legacy(day, sampled=90, sold=45, street="7 Fair Way", channel="Festival")

        await sync_to_async(_seed)()
        kpis, doors = await self._snapshot()
        assert (kpis["recaps"], kpis["sampled"]) == ("4", "1,570")
        assert kpis["conversion"] == f"{_pct(320, 1480)}%"
        assert doors == [
            ("Houston, TX", 1, 80, 40, "50.0%"),
            ("Houston, TX", 2, 1400, 280, "20.0%"),
        ]

    @pytest.mark.asyncio
    async def test_the_snapshot_says_what_a_rate_is_made_of_when_it_is_not_people(self):
        """A brand that records samples handed out has them under its rates."""
        await sync_to_async(self._recap)(
            date(2026, 10, 5), sampled=100, given=160, sold=40
        )
        kpis, doors = await self._snapshot()
        assert kpis["conversion"] == "25.0%"
        assert doors == [("Houston, TX", 1, 100, 40, "25.0% (40 of 160)")]

    # ── change since last month ───────────────────────────────────────

    @pytest.mark.asyncio
    async def test_the_snapshot_shows_a_change_only_when_both_months_can_carry_it(self):
        def _seed():
            for month, recaps, sold in ((9, 10, 2), (10, 12, 3), (11, 3, 3)):
                for day in range(1, recaps + 1):
                    self._legacy(date(2026, month, day), sampled=10, sold=sold)

        await sync_to_async(_seed)()

        async def _month(month):
            data = await self._both(SNAPSHOT, year=2026, month=month)
            return (
                data["changeNote"],
                {
                    k["key"]: (k["formattedValue"], k["deltaLabel"], k["direction"])
                    for k in data["kpis"]
                },
                [k["label"] for k in data["kpis"]],
            )

        note, october, labels = await _month(10)
        assert labels[:2] == ["Events", "Approved recaps"]
        assert october == {
            "activations": ("12", "+20%", "up"),
            "recaps": ("12", "+20%", "up"),
            "sampled": ("120", "+20%", "up"),
            "units_sold": ("36", "+80%", "up"),
            "conversion": ("30.0%", "+10.0 pts", "up"),
        }
        assert note == ""

        note, november, _ = await _month(11)
        assert {label for _, label, _ in november.values()} == {""}
        assert note == (
            "No change shown: this period had 3 approved recaps. "
            "A comparison needs at least 10."
        )

        note, september, _ = await _month(9)
        assert september["activations"] == ("10", "New", "flat")
        assert september["conversion"] == ("20.0%", "", "flat")
        assert note == (
            "No approved recaps in August 2026, so there is nothing to compare."
        )

    # ── purchase intent on field events ───────────────────────────────

    @pytest.mark.asyncio
    async def test_field_intent_uses_only_recaps_that_recorded_both(self):
        def _seed():
            day = date(2026, 10, 10)
            self._recap(day, channel="Festival", sampled=100, willing=40)
            self._recap(day, channel="Festival", sampled=100, willing=0)
            self._recap(day, channel="Festival", sampled=700)
            self._recap(day, channel="Festival", willing=30)
            for sampled, willing in ((200, 40), (None, 50), (300, None)):
                self._legacy(day, channel="Festival", sampled=sampled, willing=willing)
            # Retail answers are not field answers.
            self._recap(day, sampled=100, willing=100)

        await sync_to_async(_seed)()
        split = await self._both(CHANNELS, **OCTOBER)
        assert split["fieldSampled"] == 1400
        assert split["fieldPurchaseIntentPct"] == 20.0  # 80 of 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("counts", "expected"),
        [
            ({"sampled": 100, "willing": 0}, 0.0),
            ({"sampled": 100}, None),
            ({"willing": 30}, None),
        ],
        ids=["recorded zero", "sampled count, no answer", "answer, no sampled count"],
    )
    async def test_field_intent_from_one_recap(self, counts, expected):
        await sync_to_async(self._recap)(
            date(2026, 10, 10), channel="Festival", **counts
        )
        split = await self._both(CHANNELS, **OCTOBER)
        assert split["fieldPurchaseIntentPct"] == expected
