"""Recaps, reports and brand pages for a distributor login: its own events.

Brand A has a demo for each of two distributors, each with one approved recap.
"""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.db.models import Value
from strawberry.relay import to_base64

from brand_insights.models import BuyerPitchDeck
from events import models as em
from events.models import UserDistributor
from events.torch_retail_routing import EXECUTION_EVENT
from recaps import models
from tenants.models import Goal, SupportTicket, Tenant
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.recap_answers import add_signal_answer

ONE, TWO, BEE = "Store One", "Store Two", "Store Bee"

RECAP = "query R($uuid: ID!) { recap(uuid: $uuid) { id name totalEngagements } }"
CUSTOM = "query R($uuid: ID) { customRecap(uuid: $uuid) { id name totalEngagements } }"
CAMPAIGN = """query C($id: ID!) { campaignReport(requestId: $id) {
  title shareToken kpis { events recaps } } }"""
CAMPAIGN_AI = """query C($id: ID!) {
  campaignReportAiSummary(requestId: $id) { ok summary }
  campaignReportAiAnswer(requestId: $id, question: "How did it go?") { ok answer } }"""
ASK = """query A($tenantId: ID!, $recapId: ID, $eventId: ID) {
  tenantAiAnswer(tenantId: $tenantId, question: "What did shoppers say?",
                 recapId: $recapId, eventId: $eventId) { ok answer reason } }"""
COUNTS = """query T($tenantId: ID!) {
  tenantActivationBreakdown(tenantId: $tenantId) { byType { name count } }
  tenantProgramHealth(tenantId: $tenantId) { scheduled filed approved missing } }"""
STORES = "query S($tenantId: ID!) { tenantStoreLinks(tenantId: $tenantId) { name storeKey } }"
STORE_KEY = """query K($tenantId: ID!, $recapId: ID!) {
  recapStoreKey(tenantId: $tenantId, recapId: $recapId) }"""
SHARE = """query S($tenantId: ID) {
  programShareLink(tenantId: $tenantId) { enabled token views } }"""
BRIEF = """query B($tenantId: ID!) {
  programBrief(tenantId: $tenantId, startDate: "2026-12-01", endDate: "2026-12-31") {
    enough approvedRecaps } }"""
INSIGHTS = """query I($tenantId: ID!) {
  tenantInsights(tenantId: $tenantId) { items { title } }
  tenantSampleNext(tenantId: $tenantId) { items { name } } }"""
KINDS = "query K($tenantId: ID) { recapListKinds(tenantId: $tenantId) { hasLegacy hasCustom } }"
ROSTER = """query R($tenantId: ID!) {
  brandReadinessRoster(tenantId: $tenantId, daysAhead: 30) {
    totalUpcomingBas rows { name nextShiftVenue } } }"""
PORTFOLIO = """query P { multiBrandPortfolio {
  canAccessPortfolio brandCount brands { tenantName } } }"""
SIGNALS = """query S($tenantId: ID) {
  accountMapStoreSignals(tenantId: $tenantId) { storeName managerContact }
  clientSignalCounts(tenantId: $tenantId) { oosCount leadsCount deckActivityCount } }"""
MARKETS = """query M($tenantId: ID!, $start: String!, $end: String!) {
  tenantMetroBreakdown(tenantId: $tenantId, startDate: $start, endDate: $end) {
    metros weeks { cells { metro recapCount } } } }"""
FIELD_RECAPS = """query F($tenantId: ID) {
  fieldMarketingEventRecaps(tenantId: $tenantId) { rows { name } } }"""
GOALS = """query G($tenantId: ID!) {
  goalsList(tenantId: $tenantId, year: 2026) { eventTargetGoal user { email } } }"""
TICKETS = "query T($tenantId: ID!) { tenantSupportTickets(tenantId: $tenantId) { subject } }"


def _as_event(queryset):
    """Every recap counts as a field event, whatever its form is called."""
    return queryset.annotate(_recap_type=Value(EXECUTION_EVENT))


def stores(data) -> set[str]:
    text = json.dumps(data)
    return {name for name in (ONE, TWO, BEE) if name in text}


@pytest.mark.django_db(transaction=True)
class TestDistributorRecapReads(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _records(self, _brands):
        self.a = to_base64("TenantType", self.brand_a.id)
        self.b = to_base64("TenantType", self.brand_b.id)
        self.old, self.custom = {}, {}
        for store, event in (
            (ONE, self.event_1), (TWO, self.event_2), (BEE, self.event_b),
        ):
            self.old[store] = models.Recap.objects.create(
                name=f"{store} recap", event=event, approved=True,
                ambassador=self.ba, total_engagements=5,
                created_by=self.staff, updated_by=self.staff,
            )
            models.ConsumerFeedback.objects.create(
                recap=self.old[store], quotes=f"{store} shoppers loved it",
            )
            template = models.CustomRecapTemplate.objects.create(
                name="Form", tenant=event.tenant, created_by=self.staff,
                event_type=self.create_event_type(f"{store} type", event.tenant),
            )
            em.Request.objects.filter(pk=event.request.id).update(
                request_type=em.RequestType.objects.create(
                    name=f"{store} demo", tenant=event.tenant, created_by=self.staff
                ),
                status=em.RequestStatus.objects.create(
                    name=f"Approved {store}", slug="approved", tenant=event.tenant,
                    created_by=self.staff,
                ),
            )
            self.custom[store] = models.CustomRecap.objects.create(
                name=f"{store} form", event=event, tenant=event.tenant,
                approved=True, ambassador=self.ba, custom_recap_template=template,
                created_by=self.staff, updated_by=self.staff,
            )
        # A distributor on brand A who reads all of brand B.
        self.mixed = self._login("mixed", "client", self.brand_a)
        self.create_tenanted_user(self.mixed, self.brand_b)
        UserDistributor.objects.create(
            name="Rep", distributor=self.distributor_1, user=self.mixed,
            created_by=self.staff,
        )

    async def _opens(self, user, query, field, **args) -> bool:
        """Whether the login is given the record. Refused reads as not there."""
        result = await self._execute_mutation(
            query, args, self.endpoint_path, user=user
        )
        for error in result.errors or ():
            assert error.message in (
                "Recap not found.", "It looks like you are not a member of this tenant."
            )
        return bool(result.data and result.data[field])

    @pytest.mark.asyncio
    async def test_one_recap(self):
        for query, field, rows in (
            (RECAP, "recap", self.old), (CUSTOM, "customRecap", self.custom),
        ):
            for user, allowed in (
                (self.distributor_user, {ONE}), (self.mixed, {ONE, BEE}),
                (self.client_a, {ONE, TWO}), (self.client_b, {BEE}),
                (self.staff, {ONE, TWO, BEE}),
            ):
                for store, row in rows.items():
                    opens = await self._opens(user, query, field, uuid=str(row.uuid))
                    assert opens is (store in allowed), (user.email, field, store)

    @pytest.mark.asyncio
    async def test_campaign_report(self):
        requests = {ONE: self.request_1, TWO: self.request_2, BEE: self.request_b}
        with patch("recaps.report_types.generate_summary", return_value="Went well"), \
                patch("recaps.report_types.generate_structured_answer",
                      return_value=("Went well", None)):
            for user, allowed in (
                (self.distributor_user, {ONE}),
                (self.client_a, {ONE, TWO}), (self.client_b, {BEE}),
                (self.staff, {ONE, TWO, BEE}),
            ):
                for store, request in requests.items():
                    args = {"id": str(request.id)}
                    opens = await self._opens(user, CAMPAIGN, "campaignReport", **args)
                    assert opens is (store in allowed), (user.email, store)
                    result = await self._execute_mutation(
                        CAMPAIGN_AI, args, self.endpoint_path, user=user
                    )
                    for field in ("campaignReportAiSummary", "campaignReportAiAnswer"):
                        told = bool(result.data and result.data[field]["ok"])
                        assert told is opens, (user.email, field, store, result)

    @pytest.mark.asyncio
    async def test_ask_ai_reads_only_its_own_events(self):
        with patch(
            "recaps.report_types.generate_structured_answer",
            return_value=("They loved it.", None),
        ) as model:
            for user, expected in (
                (self.distributor_user, {ONE}), (self.client_a, {ONE, TWO}),
            ):
                model.reset_mock()
                data = await self.ask(user, ASK, tenantId=self.a)
                assert data["tenantAiAnswer"]["ok"] is True, data
                assert stores(str(model.call_args)) == expected, user.email
            for args in (
                {"recapId": str(self.old[TWO].uuid)}, {"eventId": str(self.event_2.id)},
            ):
                model.reset_mock()
                data = await self.ask(
                    self.distributor_user, ASK, tenantId=self.a, **args
                )
                assert data["tenantAiAnswer"]["ok"] is False
                assert not model.called
                data = await self.ask(self.client_a, ASK, tenantId=self.a, **args)
                assert data["tenantAiAnswer"]["ok"] is True

    @pytest.mark.asyncio
    async def test_counts_and_stores(self):
        for query in (COUNTS, STORES):
            # The brand first: what it is given must not be kept for the next.
            for user, tenant, expected in (
                (self.client_a, self.a, {ONE, TWO}),
                (self.distributor_user, self.a, {ONE}),
                (self.mixed, self.a, {ONE}), (self.mixed, self.b, {BEE}),
                (self.client_a, self.a, {ONE, TWO}),
            ):
                data = await self.ask(user, query, tenantId=tenant)
                assert stores(data) == expected, (user.email, data)
        brand = await self.ask(self.client_a, COUNTS, tenantId=self.a)
        mine = await self.ask(self.distributor_user, COUNTS, tenantId=self.a)
        assert brand["tenantProgramHealth"]["scheduled"] == 2
        assert mine["tenantProgramHealth"]["scheduled"] == 1

        links = {}
        for user in (self.client_a, self.distributor_user):
            data = await self.ask(user, STORES, tenantId=self.a)
            links[user] = {r["name"]: r["storeKey"] for r in data["tenantStoreLinks"]}
        # The same store has the same page for both.
        assert links[self.distributor_user].items() <= links[self.client_a].items()
        for user, opens in ((self.client_a, True), (self.distributor_user, False)):
            data = await self.ask(
                user, STORE_KEY, tenantId=self.a, recapId=str(self.old[TWO].uuid)
            )
            assert bool(data["recapStoreKey"]) is opens, user.email

    @pytest.mark.asyncio
    async def test_pages_about_the_whole_brand(self):
        await Tenant.objects.filter(pk=self.brand_a.pk).aupdate(
            program_share_enabled=True
        )
        brand = await self.ask(self.client_a, SHARE, tenantId=self.a)
        assert brand["programShareLink"]["enabled"] is True
        assert brand["programShareLink"]["token"]
        mine = await self.ask(self.distributor_user, SHARE, tenantId=self.a)
        assert mine["programShareLink"] == {"enabled": False, "token": None, "views": 0}

        assert (await self.ask(self.client_a, BRIEF, tenantId=self.a))["programBrief"]
        data = await self.ask(self.distributor_user, BRIEF, tenantId=self.a)
        assert data["programBrief"] is None
        for user in (self.client_a, self.distributor_user, self.staff):
            data = await self.ask(user, INSIGHTS, tenantId=self.a)
            assert user != self.distributor_user or TWO not in str(data), data

    @pytest.mark.asyncio
    async def test_field_signals(self):
        def _signals():
            text = models.CustomRecapFieldType.objects.create(name="Text", created_by=self.staff)
            section = models.RecapSection.objects.create(
                name="Notes", tenant=self.brand_a, created_by=self.staff
            )
            for store, recap in self.custom.items():
                models.CustomFieldValue.objects.create(
                    custom_recap=recap,
                    custom_field=models.CustomField.objects.create(
                        name="Store notes", custom_field_type=text, recap_section=section,
                        custom_recap_template=recap.custom_recap_template,
                        created_by=self.staff,
                    ),
                    value=f"Only two cans left. Wants a case. {store} buyer. Ask for a reorder.",
                    created_by=self.staff,
                )
                recap.store_signals = {
                    "has_signal": True,
                    "stockout_risk": {"flagged": True, "detail": "Only two cans left"},
                    "reorder_opportunity": {"flagged": True, "detail": "Wants a case"},
                    "manager_contact": {"flagged": True, "contact": f"{store} buyer",
                                        "detail": "Ask for a reorder"},
                }
                recap.save(update_fields=["store_signals"])
                add_signal_answer(recap)
            BuyerPitchDeck.objects.create(
                tenant=self.brand_a, title="Deck", token="deck-token", view_count=3,
                period_start=self.now.date(), period_end=self.now.date(),
            )

        await sync_to_async(_signals)()
        for user, expected, decks in (
            (self.client_a, {ONE, TWO}, 1), (self.distributor_user, {ONE}, 0),
            (self.client_a, {ONE, TWO}, 1), (self.staff, {ONE, TWO}, 1),
        ):
            data = await self.ask(user, SIGNALS, tenantId=self.a)
            assert stores(data["accountMapStoreSignals"]) == expected, user.email
            counts = data["clientSignalCounts"]
            assert counts["leadsCount"] == len(expected), (user.email, counts)
            assert counts["deckActivityCount"] == decks, (user.email, counts)

    @pytest.mark.asyncio
    async def test_markets_by_week(self):
        def _name():
            for store, event in ((ONE, self.event_1), (TWO, self.event_2)):
                em.Event.objects.filter(pk=event.pk).update(
                    name=f"{store} — Downtown · 6/11"
                )

        await sync_to_async(_name)()
        day = self.now.date()
        window = {
            "start": str(day - timedelta(days=40)), "end": str(day + timedelta(days=40)),
        }
        for user, expected in (
            (self.client_a, [ONE, TWO]), (self.distributor_user, [ONE]),
            (self.client_a, [ONE, TWO]), (self.staff, [ONE, TWO]),
        ):
            data = await self.ask(user, MARKETS, tenantId=self.a, **window)
            assert data["tenantMetroBreakdown"]["metros"] == expected, user.email

    @pytest.mark.asyncio
    async def test_field_event_recaps(self):
        await Tenant.objects.filter(pk=self.brand_a.pk).aupdate(slug="torch-thc")
        with patch("events.field_marketing_recaps.with_recap_type", _as_event):
            for user, expected in (
                (self.client_a, {ONE, TWO}), (self.distributor_user, {ONE}),
                (self.staff, {ONE, TWO}),
            ):
                data = await self.ask(user, FIELD_RECAPS, tenantId=self.a)
                assert stores(data) == expected, user.email

    @pytest.mark.asyncio
    async def test_kinds_of_recap(self):
        await models.ConsumerFeedback.objects.filter(
            recap__event=self.event_1
        ).adelete()
        await models.Recap.objects.filter(event=self.event_1).adelete()
        for user, has_legacy in ((self.client_a, True), (self.distributor_user, False)):
            data = await self.ask(user, KINDS, tenantId=self.a)
            assert data["recapListKinds"] == {
                "hasLegacy": has_legacy, "hasCustom": True,
            }, user.email

    @pytest.mark.asyncio
    async def test_who_is_booked_next(self):
        def _book():
            self._book(self.other_ba, self.event_2, approved=True)
            soon = self.now + timedelta(days=3)
            em.Event.objects.filter(tenant=self.brand_a).update(
                date=soon, start_time=soon, end_time=soon + timedelta(hours=3)
            )

        await sync_to_async(_book)()
        for user, count in (
            (self.client_a, 2), (self.distributor_user, 1), (self.staff, 2),
        ):
            data = await self.ask(user, ROSTER, tenantId=self.a)
            assert data["brandReadinessRoster"]["totalUpcomingBas"] == count
            assert len(data["brandReadinessRoster"]["rows"]) == count

    @pytest.mark.asyncio
    async def test_the_rollup_of_brands_leaves_out_the_distributor_brand(self):
        async def _brands(user):
            data = (await self.ask(user, PORTFOLIO))["multiBrandPortfolio"]
            return {row["tenantName"] for row in data["brands"]}

        assert self.brand_a.name not in await _brands(self.distributor_user)
        assert self.brand_a.name not in await _brands(self.mixed)
        both = await sync_to_async(self._login)("both", "client", self.brand_a)
        await sync_to_async(self.create_tenanted_user)(both, self.brand_b)
        assert await _brands(both) == {self.brand_a.name, self.brand_b.name}

    @pytest.mark.asyncio
    async def test_goals_and_support_tickets_are_its_own(self):
        def _add():
            for user, number in ((self.client_a, 40), (self.distributor_user, 7)):
                Goal.objects.create(
                    tenant=self.brand_a, user=user, year=2026, event_target_goal=number
                )
                SupportTicket.objects.create(
                    tenant=self.brand_a, created_by=user, subject=f"Ticket {number}",
                    body="Help",
                )

        await sync_to_async(_add)()
        for user, numbers in (
            (self.client_a, {7, 40}), (self.distributor_user, {7}),
            (self.staff, {7, 40}),
        ):
            data = await self.ask(user, GOALS, tenantId=self.a)
            assert {g["eventTargetGoal"] for g in data["goalsList"]} == numbers
            data = await self.ask(user, TICKETS, tenantId=self.a)
            assert {t["subject"] for t in data["tenantSupportTickets"]} == {
                f"Ticket {number}" for number in numbers
            }
