"""The dashboard's counts for each kind of login.

Brand A has a demo for each of two distributors, brand B has one. Every demo
has one approved recap; brand A's first also has one waiting for review. A
brand login reads its brand's approved recaps, a distributor login its own
events' approved recaps.
"""

from datetime import timedelta

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from events import models as em
from recaps import models
from recaps.models import CustomRecapFile
from tenants.models import Tenant
from utils.tests.client_access_base import ClientAccessCase

# store -> (consumers sampled, units sold)
FILED = {"Store One": (40, 10), "Store Two": (60, 30), "Store Bee": (25, 5)}
ONE, TWO, BEE = FILED
WAITING = 7000

BREAKDOWN = """query B($t: ID!, $s: String, $e: String) {
  tenantConsumerBreakdown(tenantId: $t, startDate: $s, endDate: $e) {
    total recaps events approvedRecaps approvedEvents
    byWeek { consumers recaps events approvedRecaps approvedEvents }
    byMonth { monthStart consumers recaps events approvedRecaps approvedEvents }
    byStore { label consumers events approvedRecaps approvedEvents } } }"""
CONVERSION = """query C($t: ID!, $s: String!, $e: String!) {
  tenantConversionKpis(tenantId: $t, startDate: $s, endDate: $e) {
    sold engagements events previousEvents recaps
    byWeek { sold base recaps events } previousByWeek { sold base recaps events }
    byMonth { sold base recaps events } previousByMonth { sold base recaps events } } }"""
COMPARISON = """query C($t: ID!, $s: String!, $e: String!) {
  tenantKpiComparison(tenantId: $t, startDate: $s, endDate: $e) {
    period current { events recaps consumersReached productsSold }
    months { month recaps consumersSampled unitsSold } } }"""
EXPLAIN = """query E($t: ID!, $s: String!, $e: String!, $states: [String!]) {
  tenantKpiExplanation(tenantId: $t, metric: "consumers_reached",
                       startDate: $s, endDate: $e, states: $states) {
    total recapsCounted summary excluded { key recaps } canFixMapping } }"""
SPLIT = """query S($t: ID!, $s: String!, $e: String!) {
  tenantChannelSplit(tenantId: $t, startDate: $s, endDate: $e) {
    totalEvents totalRecaps storeEvents storeSampled } }"""
EFFICIENCY = """query F($t: ID!, $s: String!, $e: String!) {
  tenantFieldEfficiency(tenantId: $t, startDate: $s, endDate: $e) {
    total { recaps conversionSold conversionBase }
    topStores { label conversionSold conversionBase }
    heatmap { conversionSold conversionBase } } }"""
FUNNEL = """query P($t: ID!, $s: String!, $e: String!) {
  tenantProgramDashboardInsights(tenantId: $t, startDate: $s, endDate: $e) {
    funnel { visitsCount consumersSampled unitsSold conversionBase brandSpend } } }"""
HIGHLIGHT = """query H($t: ID!, $month: String!) {
  monthHighlight(tenantId: $t, month: $month) {
    recaps store { name conversionBase unitsSold } } }"""
GALLERY = """query G($t: ID!, $s: String!, $e: String!) {
  tenantPhotoGallery(tenantId: $t, startDate: $s, endDate: $e) {
    total photos { store leadLast } } }"""
MARKETS = """query M($t: ID!, $s: String!, $e: String!) {
  tenantMarketPerformance(tenantId: $t, startDate: $s, endDate: $e) {
    state eventCount recapCount consumersReached } }"""
CARDS = """query D($t: ID!) {
  eventDashboard(filters: {tenantId: $t, quarter: "%s"}) { metrics {
    totalEvents consumersSampled brandAwarenessBase purchaseIntentBase
    comparisonValues { totalEvents brandAwarenessBase purchaseIntentBase } } } }"""
FILE = """query R($uuid: ID) { customRecap(uuid: $uuid) {
  name customRecapFiles { leadLast } } }"""
STORE_KEY = "query K($t: ID!, $r: ID!) { recapStoreKey(tenantId: $t, recapId: $r) }"
STORE = """query P($t: ID!, $key: String!) {
  storeProfile(tenantId: $t, storeKey: $key) {
    totals { consumers unitsSold conversionBase }
    visits { conversionBase recapUuid } } }"""
PORTFOLIO = """query P($s: String, $e: String) {
  multiBrandPortfolio(startDate: $s, endDate: $e) {
    totalEventsApproved priorTotalEventsApproved totalConversionSold totalConversionBase
    brands { tenantName eventsApproved conversionSold conversionBase } } }"""
SNAPSHOT = """query S($t: ID, $y: Int, $m: Int) {
  executiveSnapshot(tenantId: $t, year: $y, month: $m) { tenantName changeNote } }"""
NUMBER = "query N($r: ID!) { recapStoreNumber(recapId: $r) { recapId chain number note } }"
DECIDE = """mutation D($r: ID!) {
  decideRecapStoreNumber(input: {recapId: $r, action: "set", number: "614"}) {
    success updatedRecaps storeNumber { number } } }"""


@pytest.mark.django_db(transaction=True)
class TestDashboardReadsByLogin(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _filed(self, _brands):
        self.a = to_base64("TenantType", self.brand_a.id)
        self.b = to_base64("TenantType", self.brand_b.id)
        self.day = self.event_1.date.date()
        # The two weeks before it hold nothing, so "previous" reads 0.
        self.window = {
            "s": (self.day - timedelta(days=3)).isoformat(),
            "e": (self.day + timedelta(days=3)).isoformat(),
        }
        number = models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.staff
        )
        self.forms, self.recaps = {}, {}
        for tenant in (self.brand_a, self.brand_b):
            form = models.CustomRecapTemplate.objects.create(
                name="Retail Sampling", tenant=tenant, created_by=self.staff,
                event_type=self.create_event_type("Retail Sampling", tenant),
            )
            section = models.RecapSection.objects.create(
                name="Numbers", tenant=tenant, created_by=self.staff
            )
            self.forms[tenant.id] = form, [
                models.CustomField.objects.create(
                    name=name, custom_recap_template=form, custom_field_type=number,
                    recap_section=section, created_by=self.staff,
                )
                for name in (
                    "Total number of consumers sampled", "Units sold",
                    "How many knew about the brand?",
                    "How many were willing to purchase?",
                )
            ]
        for (store, (sampled, sold)), event in zip(
            FILED.items(), (self.event_1, self.event_2, self.event_b)
        ):
            em.Request.objects.filter(pk=event.request.pk).update(
                request_type=em.RequestType.objects.create(
                    name="Retail Sampling", tenant=event.tenant, created_by=self.staff
                )
            )
            self.recaps[store] = self._recap(store, event, sampled, sold)
        self.waiting = self._recap(
            "Waiting", self.event_1, WAITING, WAITING, approved=False
        )

    def _recap(self, name, event, sampled, sold, approved=True):
        form, fields = self.forms[event.tenant_id]
        recap = models.CustomRecap.objects.create(
            name=name, event=event, tenant=event.tenant, approved=approved,
            retailer=event.retailer, ambassador=self.ba, custom_recap_template=form,
            created_by=self.staff, updated_by=self.staff,
        )
        for field, value in zip(fields, (sampled, sold, sampled, sampled)):
            models.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value=str(value),
                created_by=self.staff,
            )
        kind, _ = models.FileType.objects.get_or_create(
            name="Image", defaults={"created_by": self.staff}
        )
        CustomRecapFile.objects.create(
            name=f"{name}.jpg", custom_recap=recap, url=f"recaps/{name}.jpg",
            file_type=kind, created_by=self.staff, updated_by=self.staff,
        )
        return recap

    def _reads(self):
        """Each login on brand A and the stores it reads. The brand comes first
        and last: what it is given is never kept for the distributor."""
        return (
            (self.client_a, (ONE, TWO)), (self.distributor_user, (ONE,)),
            (self.client_a, (ONE, TWO)),
        )

    async def _per_login(self, query, field, **more):
        for user, stores in self._reads():
            data = await self.ask(user, query, t=self.a, **{**self.window, **more})
            assert str(WAITING) not in str(data), (user.email, data)
            sampled = sum(FILED[s][0] for s in stores)
            sold = sum(FILED[s][1] for s in stores)
            yield user, stores, sampled, sold, data[field]

    async def _other_brand(self, query, field, **more):
        """What a login on brand B is given when it asks for brand A."""
        result = await self._execute_mutation(
            query, {"t": self.a, **self.window, **more}, self.endpoint_path,
            user=self.client_b,
        )
        return str((result.data or {}).get(field))

    @pytest.mark.asyncio
    async def test_consumer_breakdown(self):
        async for _u, stores, sampled, _sold, got in self._per_login(
            BREAKDOWN, "tenantConsumerBreakdown"
        ):
            count = len(stores)
            assert got["total"] == sampled
            for row in (got, *got["byStore"]):
                assert row["events"] == row["approvedRecaps"] == row["approvedEvents"]
            assert got["approvedRecaps"] == got["approvedEvents"] == count
            for split in ("byWeek", "byMonth", "byStore"):
                assert sum(r["consumers"] for r in got[split]) == sampled, split
                for key in ("events", "approvedRecaps", "approvedEvents"):
                    assert sum(r[key] for r in got[split]) == count, (split, key)
            assert TWO in str(got["byStore"]) or TWO not in stores
            assert TWO not in str(got["byStore"]) or TWO in stores
        assert ONE not in await self._other_brand(BREAKDOWN, "tenantConsumerBreakdown")

    @pytest.mark.asyncio
    async def test_conversion_by_week_and_month(self):
        async for _u, stores, sampled, sold, got in self._per_login(
            CONVERSION, "tenantConversionKpis"
        ):
            assert (got["sold"], got["engagements"]) == (sold, sampled)
            assert got["events"] == got["recaps"] == len(stores)
            assert got["previousEvents"] == 0
            for split in ("byWeek", "byMonth"):
                rows = got[split]
                assert sum(r["sold"] for r in rows) == sold
                assert sum(r["base"] for r in rows) == sampled
                assert sum(r["events"] for r in rows) == len(stores)
            for split in ("previousByWeek", "previousByMonth"):
                assert not any(r["base"] for r in got[split])

    @pytest.mark.asyncio
    async def test_comparison_by_dates(self):
        await Tenant.objects.filter(pk=self.brand_a.pk).aupdate(
            insights_trend_series=Tenant.TREND_SERIES_SALES
        )
        async for _u, stores, sampled, sold, got in self._per_login(
            COMPARISON, "tenantKpiComparison"
        ):
            assert got["period"] == "dates"
            assert got["current"] == {
                "events": len(stores), "recaps": len(stores),
                "consumersReached": sampled, "productsSold": sold,
            }
            assert sum(m["recaps"] for m in got["months"]) == len(stores)
            assert sum(m["consumersSampled"] for m in got["months"]) == sampled
            assert sum(m["unitsSold"] for m in got["months"]) == sold

    @pytest.mark.asyncio
    async def test_why_a_tile_shows_its_number(self):
        brand = await self.ask(self.client_a, EXPLAIN, t=self.a, **self.window)
        got = brand["tenantKpiExplanation"]
        assert (got["total"], got["recapsCounted"]) == (100, 2)
        # What waits for review is for Ignite staff.
        assert got["excluded"] == [] and got["canFixMapping"] is False
        assert "7,000" not in str(got) and str(WAITING) not in str(got)
        staff = await self.ask(self.staff, EXPLAIN, t=self.a, **self.window)
        assert [b["key"] for b in staff["tenantKpiExplanation"]["excluded"]] == [
            "pending_approval"
        ]
        for more in ({}, {"states": ["IL"]}):
            mine = await self.ask(
                self.distributor_user, EXPLAIN, t=self.a, **self.window, **more
            )
            assert mine["tenantKpiExplanation"] is None

    @pytest.mark.asyncio
    async def test_channels_and_markets(self):
        async for _u, stores, sampled, _sold, got in self._per_login(
            SPLIT, "tenantChannelSplit"
        ):
            assert got["totalEvents"] == got["totalRecaps"] == len(stores)
            assert got["storeSampled"] == sampled
        async for _u, stores, sampled, _sold, got in self._per_login(
            MARKETS, "tenantMarketPerformance"
        ):
            assert sum(r["eventCount"] for r in got) in (0, len(stores))
            assert sum(r["consumersReached"] for r in got) in (0, sampled)

    @pytest.mark.asyncio
    async def test_efficiency_and_funnel(self):
        async for _u, stores, sampled, sold, got in self._per_login(
            EFFICIENCY, "tenantFieldEfficiency"
        ):
            counts = {"conversionSold": sold, "conversionBase": sampled}
            assert got["total"] == {"recaps": len(stores), **counts}
            assert (TWO in str(got["topStores"])) <= (TWO in stores)
            for key, value in counts.items():
                assert sum(cell[key] for cell in got["heatmap"]) <= value
        async for _u, stores, sampled, sold, got in self._per_login(
            FUNNEL, "tenantProgramDashboardInsights"
        ):
            assert got["funnel"] == {
                "visitsCount": len(stores), "consumersSampled": sampled,
                "unitsSold": sold, "conversionBase": sampled, "brandSpend": None,
            }

    @pytest.mark.asyncio
    async def test_month_highlight_and_photos(self, monkeypatch, settings):
        settings.GS_BUCKET_NAME = "test-bucket"
        monkeypatch.setattr("recaps.month_highlight.MIN_MONTH_RECAPS", 1)
        async for _u, stores, _sampled, _sold, got in self._per_login(
            HIGHLIGHT, "monthHighlight", month=self.day.strftime("%Y-%m")
        ):
            best = stores[-1]
            assert got["recaps"] == len(stores)
            assert got["store"]["name"].startswith(best)
            assert got["store"]["conversionBase"] == FILED[best][0]
            assert got["store"]["unitsSold"] == FILED[best][1]
        async for _u, stores, _sampled, _sold, got in self._per_login(
            GALLERY, "tenantPhotoGallery"
        ):
            assert got["total"] == len(stores)
            assert {p["store"] for p in got["photos"]} == set(stores)
            assert {p["leadLast"] for p in got["photos"]} == {False}

    @pytest.mark.asyncio
    async def test_cards_of_the_quarter(self):
        quarter = f"Q{(self.day.month - 1) // 3 + 1} {self.day.year}"
        for user, stores in self._reads():
            data = await self.ask(user, CARDS % quarter, t=self.a)
            got = data["eventDashboard"]["metrics"]
            sampled = sum(FILED[s][0] for s in stores)
            assert got["totalEvents"] == len(stores)
            assert got["consumersSampled"] == sampled
            assert got["brandAwarenessBase"] == got["purchaseIntentBase"] == sampled
            assert got["comparisonValues"] == {
                "totalEvents": 0, "brandAwarenessBase": None, "purchaseIntentBase": None,
            }

    @pytest.mark.asyncio
    async def test_photos_on_a_recap(self):
        for user, opens in (
            (self.client_a, {ONE, TWO}), (self.distributor_user, {ONE}),
            (self.client_b, {BEE}), (self.staff, {ONE, TWO, BEE, "Waiting"}),
        ):
            for name, recap in {**self.recaps, "Waiting": self.waiting}.items():
                result = await self._execute_mutation(
                    FILE, {"uuid": str(recap.uuid)}, self.endpoint_path, user=user
                )
                row = result.data and result.data["customRecap"]
                assert bool(row) is (name in opens), (user.email, name)
                if row:
                    assert row["customRecapFiles"] == [{"leadLast": False}]

    @pytest.mark.asyncio
    async def test_store_page(self):
        for store in (ONE, TWO):
            data = await self.ask(
                self.client_a, STORE_KEY, t=self.a, r=str(self.recaps[store].uuid)
            )
            key = data["recapStoreKey"]
            assert key
            for user, stores in self._reads():
                data = await self.ask(user, STORE, t=self.a, key=key)
                if store not in stores:
                    assert data["storeProfile"] is None
                    continue
                sampled, sold = FILED[store]
                got = data["storeProfile"]
                assert got["totals"] == {
                    "consumers": sampled, "unitsSold": sold, "conversionBase": sampled,
                }
                assert str(self.waiting.uuid) not in str(got)
                bases = {v["conversionBase"] for v in got["visits"]}
                assert bases <= {sampled, None} and sampled in bases

    @pytest.mark.asyncio
    async def test_rollup_of_brands(self):
        def counts(stores):
            return {
                "eventsApproved": len(stores),
                "conversionSold": sum(FILED[s][1] for s in stores),
                "conversionBase": sum(FILED[s][0] for s in stores),
            }

        for user, brands in (
            (self.client_a, {self.brand_a.name: (ONE, TWO)}),
            (self.client_b, {self.brand_b.name: (BEE,)}),
            (self.distributor_user, {}),
        ):
            data = await self.ask(user, PORTFOLIO, **self.window)
            got = data["multiBrandPortfolio"]
            rows = {row.pop("tenantName"): row for row in got["brands"]}
            assert rows == {name: counts(s) for name, s in brands.items()}
            total = counts([s for group in brands.values() for s in group])
            assert got["totalEventsApproved"] == total["eventsApproved"]
            assert got["totalConversionSold"] == total["conversionSold"]
            assert got["totalConversionBase"] == total["conversionBase"]
            assert got["priorTotalEventsApproved"] == 0

    @pytest.mark.asyncio
    async def test_month_page_is_the_whole_brands(self):
        args = {"t": self.a, "y": self.day.year, "m": self.day.month}
        data = await self.ask(self.client_a, SNAPSHOT, **args)
        assert data["executiveSnapshot"]["tenantName"] == self.brand_a.name
        for user in (self.distributor_user, self.client_b):
            result = await self._execute_mutation(
                SNAPSHOT, args, self.endpoint_path, user=user
            )
            assert self.brand_a.name not in str(result.data), user.email

    @pytest.mark.asyncio
    async def test_store_number_is_staff_only(self):
        recap = self.recaps[ONE]
        await self.assert_private(NUMBER, "recapStoreNumber", None, r=str(recap.id))
        for user in self.clients():
            result = await self._execute_mutation(
                DECIDE, {"r": str(recap.id)}, self.endpoint_path, user=user
            )
            payload = result.data and result.data["decideRecapStoreNumber"]
            assert not payload or payload == {
                "success": False, "updatedRecaps": 0, "storeNumber": None,
            }
            fresh = await sync_to_async(models.CustomRecap.objects.get)(pk=recap.pk)
            assert not fresh.store_number
