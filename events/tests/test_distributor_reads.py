"""A distributor login reads its own events; the rest of the brand is not its own.

Brand A has a demo for each of two distributors. The names carry the store, so
each answer can be read for whose rows are in it.
"""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.models import Attendance, Source
from billing.models import Invoice
from events import models as em
from events.models import UserDistributor
from jobs.models import TenantFavoriteAmbassador
from receipts.models import ConsumerReceipt, ReceiptCampaign
from recaps import models as rm
from tenants.models import BaProductQuestion
from utils.tests.client_access_base import ClientAccessCase

ONE, TWO, BEE = "Store One", "Store Two", "Store Bee"

MANAGERS = """query M($tenantId: ID) {
  requestStoreManagers(first: 9, filters: { tenantId: $tenantId }) {
    totalCount edges { node { id name phone } } } }"""
MANAGER = "query M($uuid: ID) { requestStoreManager(uuid: $uuid) { name phone } }"
PINS = """query P($tenantId: ID) {
  accountMapPins(tenantId: $tenantId) { id name address retailerName storeKey }
  accountMapPinTotal(tenantId: $tenantId)
  accountMapCoverage(tenantId: $tenantId) { rosterTotal sampled neverVisited } }"""
COUNTS = """query C($tenantId: ID) {
  sidebarRequestCounts(tenantId: $tenantId) { tracker approvals recapsDue }
  sidebarAlertCandidates(tenantId: $tenantId) { id }
  trackerStatusCounts(filters: { tenantId: $tenantId }) { total }
  tenantRequestsRollup(tenantId: $tenantId) {
    totalCount topRetailers { name count } } }"""
JOBS = """query J($tenantId: ID) {
  jobs(first: 9, filters: { tenantId: $tenantId }) {
    totalCount edges { node { id name address } } } }"""
JOB = "query J($uuid: ID) { job(uuid: $uuid) { name address } }"
BRIEFING = "query B($jobId: ID!) { jobBriefing(jobId: $jobId) { title body } }"
FAVORITES = """query F($tenantId: ID) {
  favoriteAmbassadors(tenantId: $tenantId) { uuid note } }"""
RECEIPTS = """query R($tenantId: ID) {
  receipts(first: 9, filters: { tenantId: $tenantId }) {
    totalCount edges { node { id storeName amount } } } }"""
CAMPAIGNS = """query R($tenantId: ID) {
  receiptCampaigns(filters: { tenantId: $tenantId }) {
    name receiptsCount pendingCount budgetCap budgetRemaining }
  receiptCampaignAnalytics(tenantId: $tenantId) {
    submitted pending receiptPurchaseTotal topStores { storeName submitted }
    campaigns { name submitted } } }"""
PLANS = """query P($tenantId: ID!, $id: ID!) {
  activationPlans(tenantId: $tenantId) { id name budgetDollars targetCount }
  activationPlan(id: $id) { name budgetDollars }
  activationPlanResults(id: $id) { kpis { plannedCount } }
  programPacing(tenantId: $tenantId) {
    completed scheduled target remaining pacePct planName } }"""
PLAN_ON_REQUEST = """query P($tenantId: ID!) {
  requests(first: 9, filters: { tenantId: $tenantId }) { edges { node {
    name activationPlan {
      id name conceptBrief budgetDollars targetCount targetSamples focusRetailers
      markets requestCount pipeline { planned } } } } } }"""
REQUEST_NAMES = """query P($tenantId: ID!) {
  requests(first: 9, filters: { tenantId: $tenantId }) { edges { node { name } } } }"""
PLAN_BRIEF = "query B($id: ID!) { activationPlanAiBrief(id: $id) { ok reason } }"
FIELD_PLAN = """query F($planId: String!) {
  fieldMarketingPlanResults(planId: $planId) { planName counted } }"""
LIVE = """query L($tenantId: ID) {
  clientLiveActivations(tenantId: $tenantId) {
    totalToday activations { store } photos { id store } } }"""
FIELD_BOARD = """query F($tenantId: ID) {
  fieldMarketing(tenantId: $tenantId) { available events { name } kpis { key } } }"""
SEARCH = """query S($tenantId: ID) {
  jumpSearch(q: "store", tenantId: $tenantId, first: 9) {
    requests { name } events { name } stores { key storeKey name } recaps { name } } }"""
INVOICES = """query I($tenantId: ID) {
  invoices(filters: { tenantId: $tenantId }) { number total } }"""
INVOICE = "query I($id: ID!) { invoice(id: $id) { number total } }"
ACCOUNTS = """query A($tenantId: ID!) {
  accountListEntries(tenantId: $tenantId) { name address } }"""
STAFFING = """query S($start: String!, $end: String!, $tenantId: ID) {
  staffingBoard(startDate: $start, endDate: $end, tenantId: $tenantId) {
    eventName } }"""


DISTRIBUTORS = """query D($tenantId: ID) {
  distributors(first: 9, filters: { tenantId: $tenantId }) {
    totalCount edges { node { name email } } } }"""
DISTRIBUTOR = "query D($uuid: ID) { distributor(uuid: $uuid) { name email } }"
FILTER_LISTS = """query F {
  eventDashboardFilterOptions { distributors { name } rmms { name } }
  recapDashboardFilterOptions { distributors { name } rmms { name } } }"""


TRAINING = """query T($tenantId: ID!) {
  brandTrainingStudio(tenantId: $tenantId) {
    tenantName recentQuestions { question answer outcome askedAt source } } }"""


FIND = """query S($tenantId: ID!, $list: String!) {
  listSearch(tenantId: $tenantId, list: $list, filter: { store: "Store" }) {
    total rows { store consumers } } }"""
LIBRARY = """query L($tenantId: ID!) {
  photoLibrary(tenantId: $tenantId) { total inScope photos { store } } }"""
TEAM = "query T($tenantId: ID) { rmmClients(tenantId: $tenantId) { email } }"


def stores(data) -> set[str]:
    """Which demos an answer has rows of."""
    text = json.dumps(data)
    return {name for name in (ONE, TWO, BEE) if name in text}


@pytest.mark.django_db(transaction=True)
class TestDistributorReads(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _records(self, _brands):
        self.a = to_base64("TenantType", self.brand_a.id)
        self.b = to_base64("TenantType", self.brand_b.id)
        self.demos = [
            (ONE, self.request_1, self.event_1, [41.88, -87.63]),
            (TWO, self.request_2, self.event_2, [41.95, -87.70]),
            (BEE, self.request_b, self.event_b, [41.80, -87.60]),
        ]
        approved = {}
        for tenant in (self.brand_a, self.brand_b):
            approved[tenant.id] = em.RequestStatus.objects.create(
                name="Approved", slug="approved", tenant=tenant,
                created_by=self.staff,
            )
        for _store, request, _event, point in self.demos:
            em.Request.objects.filter(pk=request.pk).update(
                coordinates=point, status=approved[request.tenant.id]
            )

        # A distributor on brand A who reads all of brand B.
        self.mixed = self._login("mixed", "client", self.brand_a)
        self.create_tenanted_user(self.mixed, self.brand_b)
        UserDistributor.objects.create(
            name="Rep", distributor=self.distributor_1, user=self.mixed,
            created_by=self.staff,
        )

    async def _seen(
        self,
        query,
        dist=frozenset({ONE}),
        brand=frozenset({ONE, TWO}),
        other=frozenset(),
        **args,
    ):
        """Each login's stores in the answer: a distributor its own, its brand
        and Ignite all of the brand's, another brand none of them."""
        for user, expected in (
            # The brand first: what it is given must not be kept for the next.
            (self.client_a, brand), (self.distributor_user, dist),
            (self.client_a, brand),
        ):
            data = await self.ask(user, query, **args)
            assert stores(data) == expected, (user.email, data)
        # Another brand is refused, or sees its own when it names no brand.
        result = await self._execute_mutation(
            query, args, self.endpoint_path, user=self.client_b
        )
        assert not stores(result.data) & {ONE, TWO}, result.data
        args_b = {**args, "tenantId": self.b} if "tenantId" in args else args
        assert stores(await self.ask(self.client_b, query, **args_b)) == other
        staff = await self.ask(self.staff, query, **args)
        assert brand <= stores(staff), staff
        return await self.ask(self.distributor_user, query, **args)

    async def _nothing_for_the_distributor(self, query, field, empty, **args):
        assert (await self.ask(self.client_a, query, **args))[field] != empty
        assert (await self.ask(self.staff, query, **args))[field] != empty
        assert (await self.ask(self.distributor_user, query, **args))[field] == empty

    @pytest.mark.asyncio
    async def test_store_managers(self):
        def _add():
            return [
                em.RequestStoreManager.objects.create(
                    name=f"{store} manager", phone="312-555-0100", request=request,
                    tenant=request.tenant, created_by=self.staff,
                )
                for store, request, _event, _point in self.demos
            ]

        managers = await sync_to_async(_add)()
        data = await self._seen(MANAGERS, other={BEE}, tenantId=self.a)
        assert data["requestStoreManagers"]["totalCount"] == 1
        for manager, dist in ((managers[0], {ONE}), (managers[1], set())):
            await self._seen(
                MANAGER, dist=dist, brand=stores(manager.name), uuid=str(manager.uuid)
            )

    @pytest.mark.asyncio
    async def test_map_and_its_totals(self):
        data = await self._seen(PINS, other={BEE}, tenantId=self.a)
        assert data["accountMapPinTotal"] == len(data["accountMapPins"]) == 1
        assert data["accountMapCoverage"]["rosterTotal"] == 1
        brand = await self.ask(self.client_a, PINS, tenantId=self.a)
        assert brand["accountMapPinTotal"] == 2
        assert brand["accountMapCoverage"]["rosterTotal"] == 2
        # A store has the same key for both, so links keep working.
        keys = {pin["id"]: pin["storeKey"] for pin in brand["accountMapPins"]}
        for pin in data["accountMapPins"]:
            assert keys[pin["id"]] == pin["storeKey"]

    @pytest.mark.asyncio
    async def test_menu_counts(self):
        # Looked at since it came in, so each one is an alert.
        await em.Request.objects.aupdate(created_at=self.now - timedelta(hours=3))
        data = await self._seen(COUNTS, other={BEE}, tenantId=self.a)
        brand = await self.ask(self.client_a, COUNTS, tenantId=self.a)
        for mine, all_of_it in (
            (data["tenantRequestsRollup"]["totalCount"],
             brand["tenantRequestsRollup"]["totalCount"]),
            (data["trackerStatusCounts"]["total"],
             brand["trackerStatusCounts"]["total"]),
            (len(data["sidebarAlertCandidates"]),
             len(brand["sidebarAlertCandidates"])),
            (data["sidebarRequestCounts"]["tracker"],
             brand["sidebarRequestCounts"]["tracker"]),
        ):
            assert (mine, all_of_it) == (1, 2), (data, brand)

    @pytest.mark.asyncio
    async def test_jobs(self):
        def _add():
            made = [
                self.create_job(
                    name=f"{store} job", code=f"J{event.id}", address=f"1 {store} St",
                    event=event, tenant=event.tenant,
                    job_title=self.create_job_title("BA", event.tenant),
                )
                for store, _request, event, _point in self.demos
            ]
            TenantFavoriteAmbassador.objects.create(
                tenant=self.brand_a, ambassador=self.ba, note="Great at demos"
            )
            return made

        jobs = await sync_to_async(_add)()
        data = await self._seen(JOBS, other={BEE}, tenantId=self.a)
        assert data["jobs"]["totalCount"] == 1
        await self._seen(JOB, dist=set(), brand={TWO}, uuid=str(jobs[1].uuid))
        await self._seen(JOB, brand={ONE}, uuid=str(jobs[0].uuid))
        await self._nothing_for_the_distributor(
            FAVORITES, "favoriteAmbassadors", [], tenantId=self.a
        )
        mixed = await self.ask(self.mixed, JOBS, tenantId=self.b)
        assert stores(mixed) == {BEE}

    @pytest.mark.asyncio
    async def test_receipts(self):
        def _add():
            for store, _request, event, _point in self.demos:
                campaign = ReceiptCampaign.objects.create(
                    tenant=event.tenant, name=f"{store} rebate", reward_amount=2,
                    slug=f"r{event.id}", budget_cap=500,
                )
                ConsumerReceipt.objects.create(
                    tenant=event.tenant, event=event, image=f"{event.id}.png",
                    status="pending", store_name=store, amount=10, campaign=campaign,
                )

        await sync_to_async(_add)()
        data = await self._seen(RECEIPTS, other={BEE}, tenantId=self.a)
        assert data["receipts"]["totalCount"] == 1
        data = await self._seen(CAMPAIGNS, other={BEE}, tenantId=self.a)
        assert [c["budgetCap"] for c in data["receiptCampaigns"]] == [None]
        assert data["receiptCampaignAnalytics"]["submitted"] == 1
        brand = await self.ask(self.client_a, CAMPAIGNS, tenantId=self.a)
        assert [c["budgetCap"] for c in brand["receiptCampaigns"]] == ["500.00"] * 2
        assert [c["receiptsCount"] for c in brand["receiptCampaigns"]] == [1, 1]
        assert brand["receiptCampaignAnalytics"]["submitted"] == 2

    @pytest.mark.asyncio
    async def test_plans(self):
        def _add():
            plan = em.ActivationPlan.objects.create(
                name="Summer", tenant=self.brand_a, target_count=10,
                budget_dollars=5000, concept_brief="Win the city",
                focus_retailers=["Mart"],
            )
            em.Request.objects.filter(tenant=self.brand_a).update(activation_plan=plan)
            return plan

        plan = await sync_to_async(_add)()
        args = {"tenantId": self.a, "id": str(plan.id)}
        brand = await self.ask(self.client_a, PLANS, **args)
        assert brand["activationPlans"][0]["budgetDollars"] == 5000
        assert brand["activationPlanResults"]["kpis"]["plannedCount"] == 2
        assert brand["programPacing"]["target"] == 10
        assert brand["programPacing"]["scheduled"] == 2
        data = await self.ask(self.distributor_user, PLANS, **args)
        assert data["activationPlans"] == []
        assert data["activationPlan"] is data["activationPlanResults"] is None
        assert data["programPacing"] == {
            "completed": 0, "scheduled": 1, "target": None, "remaining": None,
            "pacePct": None, "planName": None,
        }
        brief = await self.ask(self.distributor_user, PLAN_BRIEF, id=str(plan.id))
        assert brief["activationPlanAiBrief"]["reason"] == "Plan not found."

        # Its own request still says which plan it is part of, no more.
        data = await self._seen(PLAN_ON_REQUEST, other={BEE}, tenantId=self.a)
        ((mine,),) = [data["requests"]["edges"]]
        assert mine["node"]["activationPlan"] == {
            "id": str(plan.id), "name": "Summer", "conceptBrief": "",
            "budgetDollars": None, "targetCount": None, "targetSamples": None,
            "focusRetailers": [], "markets": [], "requestCount": 0,
            "pipeline": {"planned": 0},
        }
        with patch(
            "events.distributor_scope.user_distributor_ids", return_value=None
        ) as looked_up:
            await self.ask(self.client_a, REQUEST_NAMES, tenantId=self.a)
            for_the_list = looked_up.call_count
            brand = await self.ask(self.client_a, PLAN_ON_REQUEST, tenantId=self.a)
            for_the_plans = looked_up.call_count - 2 * for_the_list
        for edge in brand["requests"]["edges"]:
            assert edge["node"]["activationPlan"]["budgetDollars"] == 5000
        # Asked once for the list, not once for each row.
        assert len(brand["requests"]["edges"]) == 2
        assert for_the_plans == 1

    @pytest.mark.asyncio
    async def test_field_plan_results_are_the_whole_brands(self):
        plan = await em.FieldMarketingEvent.objects.acreate(
            tenant=self.brand_a, market="CHI", activity="event_activation",
            name="Fair", starts_on=self.now.date(),
        )
        for user in (self.client_a, self.staff):
            data = await self.ask(user, FIELD_PLAN, planId=str(plan.uuid))
            assert data["fieldMarketingPlanResults"]["planName"] == "Fair"
        for user in (self.distributor_user, self.client_b):
            result = await self._execute_mutation(
                FIELD_PLAN, {"planId": str(plan.uuid)}, self.endpoint_path, user=user
            )
            assert result.errors[0].message == "That plan isn't available."

    @pytest.mark.asyncio
    async def test_field_plan_board_is_the_whole_brands(self):
        await em.FieldMarketingEvent.objects.acreate(
            tenant=self.brand_a, market="houston", activity="event_activation",
            name="Fair", starts_on=self.now.date(),
        )
        await type(self.brand_a).objects.filter(pk=self.brand_a.pk).aupdate(
            slug="torch-thc"
        )
        for user, events in (
            (self.client_a, [{"name": "Fair"}]), (self.staff, [{"name": "Fair"}]),
            (self.distributor_user, []), (self.client_b, []),
        ):
            board = (await self.ask(user, FIELD_BOARD, tenantId=self.a))["fieldMarketing"]
            assert (board["available"], board["events"]) == (bool(events), events)

    @pytest.mark.asyncio
    async def test_quick_search(self):
        def _add():
            for store, request, event, _point in self.demos:
                em.Retailer.objects.create(
                    name=f"{store} listing", tenant=request.tenant, created_by=self.staff
                )
                rm.Recap.objects.create(
                    name=f"{store} recap", event=event, approved=True,
                    ambassador=self.ba, created_by=self.staff, updated_by=self.staff,
                )

        await sync_to_async(_add)()
        data = await self._seen(SEARCH, other={BEE}, tenantId=self.a)
        brand = await self.ask(self.client_a, SEARCH, tenantId=self.a)
        for kind in ("requests", "events", "stores", "recaps"):
            assert stores(data["jumpSearch"][kind]) == {ONE}, kind
            assert stores(brand["jumpSearch"][kind]) == {ONE, TWO}, kind
        # The store opens the same page for both.
        keys = {row["name"]: row["storeKey"] for row in brand["jumpSearch"]["stores"]}
        for row in data["jumpSearch"]["stores"]:
            assert row["storeKey"] == keys[row["name"]] != None  # noqa: E711

    @pytest.mark.asyncio
    async def test_invoices_are_the_whole_brands(self):
        invoice = await Invoice.objects.acreate(
            tenant=self.brand_a, status=Invoice.STATUS_SENT, total=500
        )
        await self._nothing_for_the_distributor(
            INVOICES, "invoices", [], tenantId=self.a
        )
        await self._nothing_for_the_distributor(
            INVOICE, "invoice", None, id=str(invoice.uuid)
        )

    @pytest.mark.asyncio
    async def test_live_now(self):
        def _open_all():
            # The name a check-in writes. The board lists an open shift whatever
            # its date, so this also holds just after midnight Pacific.
            source = Source.objects.create(name="clock_in", created_by=self.staff)
            start = self.now - timedelta(minutes=30)
            for _store, _request, event, _point in self.demos:
                em.Event.objects.filter(pk=event.pk).update(
                    date=start, start_time=start, end_time=start + timedelta(hours=3)
                )
                if event.pk != self.event_1.pk:
                    self._book(self.ba, event, approved=True)
                Attendance.objects.create(
                    ambassador=self.ba, event=event, source=source,
                    clock_time=start, coordinates=[41.8, -87.6],
                )

        await sync_to_async(_open_all)()
        data = await self._seen(LIVE, other={BEE}, tenantId=self.a)
        assert data["clientLiveActivations"]["totalToday"] == 1
        # Without a brand it is every brand of the login: all of B, own of A.
        mixed = await self.ask(self.mixed, LIVE)
        assert stores(mixed) == {ONE, BEE}

    @pytest.mark.asyncio
    async def test_link_to_the_live_page_of_the_brand(self):
        async def _link(user, tenant):
            result = await self._execute_mutation(
                "query T($t: ID!) { clientLiveToken(tenantId: $t) }", {"t": tenant},
                self.endpoint_path, user=user,
            )
            return bool(result.data and result.data["clientLiveToken"])

        assert await _link(self.client_a, self.a) and await _link(self.staff, self.a)
        assert await _link(self.mixed, self.b)
        assert not await _link(self.mixed, self.a)
        assert not await _link(self.distributor_user, self.a)

    def _recap_photos(self):
        for _store, _request, event, _point in self.demos:
            template = rm.CustomRecapTemplate.objects.create(
                name="Form", tenant=event.tenant, created_by=self.staff,
                event_type=self.create_event_type("Retail", event.tenant),
            )
            recap = rm.CustomRecap.objects.create(
                name="Recap", event=event, tenant=event.tenant, approved=True,
                ambassador=self.ba, custom_recap_template=template,
                created_by=self.staff, updated_by=self.staff,
            )
            rm.CustomRecapFile.objects.create(
                custom_recap=recap, name="p.jpg", approved=True,
                url=f"recaps/{event.id}.jpg",
                file_type=self.create_file_type("JPG", extension=".jpg"),
                file_recap_category=rm.FileRecapCategory.objects.create(
                    name="Event Photos", tenant=event.tenant, created_by=self.staff
                ),
                created_by=self.staff,
            )

    @pytest.mark.asyncio
    async def test_live_photos(self, settings):
        settings.GS_BUCKET_NAME = "test-bucket"
        await sync_to_async(self._recap_photos)()
        data = await self._seen(LIVE, other={BEE}, tenantId=self.a)
        assert len(data["clientLiveActivations"]["photos"]) == 1
        assert stores(await self.ask(self.mixed, LIVE)) == {ONE, BEE}

    @pytest.mark.asyncio
    async def test_uploaded_account_list(self):
        await em.AccountListEntry.objects.acreate(
            tenant=self.brand_a, name="Corner Shop", address="9 Oak", dedupe_key="x"
        )
        await self._nothing_for_the_distributor(
            ACCOUNTS, "accountListEntries", [], tenantId=self.a
        )

    @pytest.mark.asyncio
    async def test_all_of_the_brand_it_is_a_full_member_of(self):
        days = {
            "start": (self.now - timedelta(days=5)).date().isoformat(),
            "end": self.now.date().isoformat(),
        }
        # The board lists every brand of the login.
        assert stores(await self.ask(self.mixed, STAFFING, **days)) == {ONE, BEE}
        for query in (PINS, COUNTS):
            assert stores(await self.ask(self.mixed, query, tenantId=self.a)) == {ONE}
            assert stores(await self.ask(self.mixed, query, tenantId=self.b)) == {BEE}

    @pytest.mark.asyncio
    async def test_distributor_names(self):
        data = await self._seen(DISTRIBUTORS, other={BEE}, tenantId=self.a)
        assert data["distributors"]["totalCount"] == 1
        for (store, request, *_), dist in zip(self.demos[:2], ({ONE}, set())):
            await self._seen(
                DISTRIBUTOR, dist=dist, brand={store},
                uuid=str(request.distributor.uuid),
            )
        assert stores(await self.ask(self.mixed, DISTRIBUTORS, tenantId=self.a)) == {ONE}
        assert stores(await self.ask(self.mixed, DISTRIBUTORS, tenantId=self.b)) == {BEE}

    @pytest.mark.asyncio
    async def test_dashboard_filter_lists(self):
        def _add():
            for store, _request, event, _point in self.demos:
                event.rmm_asigned = self.create_user(
                    username=f"m{event.id}", email=f"m{event.id}@test.com",
                    role=self.roles["client"], first_name=store,
                )
                event.save()
                rm.Recap.objects.create(
                    name="Recap", event=event, approved=True,
                    created_by=self.staff, updated_by=self.staff,
                )
            # Another distributor's request on an event of its own.
            em.Event.objects.filter(pk=self.event_2.pk).update(
                distributor=self.distributor_1
            )

        await sync_to_async(_add)()
        both = {ONE, TWO}
        data = await self._seen(FILTER_LISTS, dist=both, other={BEE})
        for options in data.values():
            assert stores(options["distributors"]) == {ONE}
            assert stores(options["rmms"]) == both
        data = await self.ask(self.mixed, FILTER_LISTS)
        for options in data.values():
            assert stores(options["distributors"]) == {ONE, BEE}

    @pytest.mark.asyncio
    async def test_questions_asked_about_the_brand(self):
        for brand in (self.brand_a, self.brand_b):
            await BaProductQuestion.objects.acreate(
                tenant=brand, question=f"What is in {brand.name}?", answer="Tea",
                outcome=BaProductQuestion.OUTCOME_ANSWERED,
            )

        async def _asked(user, tenant):
            data = await self.ask(user, TRAINING, tenantId=tenant)
            assert data["brandTrainingStudio"]["tenantName"]
            return len(data["brandTrainingStudio"]["recentQuestions"])

        assert await _asked(self.client_a, self.a) == await _asked(self.staff, self.a) == 1
        assert await _asked(self.mixed, self.b) == 1
        assert await _asked(self.mixed, self.a) == 0
        assert await _asked(self.distributor_user, self.a) == 0

    @pytest.mark.asyncio
    async def test_search_and_photo_library(self, settings):
        settings.GS_BUCKET_NAME = "test-bucket"
        await sync_to_async(self._recap_photos)()
        for kind in ("recaps", "events"):
            data = await self._seen(FIND, other={BEE}, tenantId=self.a, list=kind)
            assert data["listSearch"]["total"] == 1
            data = await self.ask(self.mixed, FIND, tenantId=self.b, list=kind)
            assert stores(data) == {BEE}
        data = await self._seen(LIBRARY, other={BEE}, tenantId=self.a)
        assert data["photoLibrary"]["total"] == data["photoLibrary"]["inScope"] == 1
        assert stores(await self.ask(self.mixed, LIBRARY, tenantId=self.b)) == {BEE}

    @pytest.mark.asyncio
    async def test_logins_of_the_brand(self):
        def _other():
            user = self._login("rival", "client", self.brand_a)
            UserDistributor.objects.create(
                name="Rep", user=user, created_by=self.staff,
                distributor=self.request_2.distributor,
            )
            return user

        other = await sync_to_async(_other)()

        async def _emails(user, tenant):
            data = await self.ask(user, TEAM, tenantId=tenant)
            return {row["email"] for row in data["rmmClients"]}

        for user in (self.client_a, self.staff):
            assert {other.email, self.distributor_user.email} <= await _emails(user, self.a)
        for user in (self.mixed, self.distributor_user):
            seen = await _emails(user, self.a)
            assert other.email not in seen
            assert {self.client_a.email, self.distributor_user.email} <= seen
        assert self.client_b.email in await _emails(self.mixed, self.b)
