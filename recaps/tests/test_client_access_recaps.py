"""Recap PDFs, exports, receipts and the overdue list: who gets them."""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from recaps import models
from utils.tests.client_access_base import ClientAccessCase

MISSING = """query M($tenantId: ID, $lookbackDays: Int!) {
  missingRecapEvents(tenantId: $tenantId, lookbackDays: $lookbackDays) {
    eventUuid eventName venue address stateCode date startTime endTime
    hoursOverdue requestUuid
    suggestedWalkupAttach { orphanEventUuid }
    assignedAmbassadors {
      ambassadorEventUuid ambassadorUuid name email isApproved lastNudgedAt
      lastNudgeChannel
    }
  }
}"""

RECEIPTS = """mutation R($input: ExportExpenseReceiptsInput!) {
  exportExpenseReceipts(input: $input) {
    success message csvText pdfUrl recapCount receiptCount
  }
}"""

PDF = "mutation P($id: ID!) { generateRecapPdf(input: { id: $id }) { success message } }"
CUSTOM_PDF = """mutation P($id: ID!) {
  generateCustomRecapPdf(input: { id: $id }) { success message }
}"""
CAMPAIGN = """mutation P($ids: [ID!]!) {
  generateCampaignReportPdf(input: { recapIds: $ids }) { success message fileUrl }
}"""
ONE_XLSX = "mutation X($id: ID!) { exportRecapXlsx(input: { id: $id }) { success message } }"
ALL_XLSX = """mutation X($tenantId: ID) {
  exportRecapsXlsx(input: { tenantId: $tenantId }) { success message }
}"""


@pytest.mark.django_db(transaction=True)
class TestRecapAccess(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _pdf_type(self, _brands):
        self.pdf = self.create_file_type("PDF", extension=".pdf")

    def _recap(self, event, *, approved=True, **kwargs):
        return models.Recap.objects.create(
            name="Recap", event=event, approved=approved, ambassador=self.ba,
            created_by=self.staff, updated_by=self.staff, **kwargs,
        )

    def _custom_recap(self, event, *, approved=True, **kwargs):
        template = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=event.tenant, created_by=self.staff,
            event_type=self.create_event_type("Retail", event.tenant),
        )
        return models.CustomRecap.objects.create(
            name="Recap", event=event, tenant=event.tenant, approved=approved,
            ambassador=self.ba, custom_recap_template=template,
            created_by=self.staff, updated_by=self.staff, **kwargs,
        )

    async def _can(self, user, query, **args):
        with patch("recaps.mutations.build_recap_pdf", return_value=b"%PDF-1.4"), \
                patch("recaps.mutations.build_campaign_report_pdf", return_value=b"%PDF"), \
                patch("recaps.mutations.upload_bytes"), \
                patch("recaps.mutations.delete_blob"), \
                patch("recaps.mutation_parts.exports.upload_bytes"), \
                patch("recaps.mutation_parts.exports.public_url", return_value="u"):
            ((_name, data),) = (await self.ask(user, query, **args)).items()
        return data["success"]

    @pytest.mark.asyncio
    async def test_overdue_list_is_staff_only(self):
        await self.assert_private(
            MISSING, "missingRecapEvents", [], users=[
                self.client_a, self.distributor_user, self.ba_user,
            ],
            tenantId=to_base64("TenantType", self.brand_a.id), lookbackDays=30,
        )
        # No tenant picked: still nothing, and never another brand's.
        data = await self.ask(self.client_b, MISSING, lookbackDays=30)
        assert data["missingRecapEvents"] == []

    @pytest.mark.asyncio
    async def test_receipts_are_staff_only(self):
        args = {"input": {
            "startDate": "2020-01-01", "endDate": "2040-01-01",
            "tenantId": to_base64("TenantType", self.brand_a.id),
        }}
        with patch("recaps.receipts_export.collect_expense_rows", return_value=[]) as rows:
            for user in (*self.clients(), self.ba_user):
                data = (await self.ask(user, RECEIPTS, **args))["exportExpenseReceipts"]
                assert data["success"] is False and data["csvText"] is None
                assert data["message"] == "You do not have access to this brand."
            assert not rows.called
            staff = (await self.ask(self.staff, RECEIPTS, **args))["exportExpenseReceipts"]
        assert staff["message"] != "You do not have access to this brand."

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make,query", [
        ("_recap", PDF), ("_custom_recap", CUSTOM_PDF),
    ], ids=["legacy", "custom"])
    async def test_pdf_follows_what_the_login_can_open(self, make, query):
        create = sync_to_async(getattr(self, make))
        shared = await create(self.event_1)
        draft = await create(self.event_1, approved=False)
        archived = await create(self.event_1, archived_at=self.now)
        elsewhere = await create(self.event_2)
        for user, allowed in (
            (self.client_b, []),
            (self.client_a, [shared, elsewhere]),
            (self.distributor_user, [shared]),
            (self.ba_user, [shared, draft, archived, elsewhere]),
            (self.other_ba_user, []),
            (self.staff, [shared, draft, archived, elsewhere]),
        ):
            for recap in (shared, draft, archived, elsewhere):
                can = await self._can(user, query, id=str(recap.id))
                assert can is (recap in allowed), (user.email, recap.approved)

    @pytest.mark.asyncio
    async def test_a_distributor_login_exports_only_its_own_events(self):
        own = await sync_to_async(self._recap)(self.event_1)
        other = await sync_to_async(self._recap)(self.event_2)
        assert await self._can(self.distributor_user, ONE_XLSX, id=str(own.id))
        assert not await self._can(self.distributor_user, ONE_XLSX, id=str(other.id))
        assert await self._can(self.client_a, ONE_XLSX, id=str(other.id))

        for user, expected in (
            (self.distributor_user, {own.id}), (self.client_a, {own.id, other.id}),
        ):
            with patch(
                "recaps.mutation_parts.exports.build_recaps_xlsx", return_value=b"x"
            ) as build:
                assert await self._can(
                    user, ALL_XLSX, tenantId=to_base64("TenantType", self.brand_a.id)
                )
            assert {r.id for r in build.call_args.args[0]} == expected

        ids = [to_base64("Recap", other.id)]
        assert not await self._can(self.distributor_user, CAMPAIGN, ids=ids)

    # One write on one recap: (input type, fields beside the recap's id).
    WRITES = {
        "archiveRecap": ("ArchiveRecapInput!", "recap", {"reason": "Old"}),
        "unarchiveRecap": ("UnarchiveRecapInput!", "recap", {}),
        "deleteRecap": ("DeleteRecapInput!", None, {}),
        "archiveCustomRecap": (
            "ArchiveCustomRecapInput!", "customRecap", {"reason": "Old"},
        ),
        "unarchiveCustomRecap": ("UnarchiveCustomRecapInput!", "customRecap", {}),
        "declineCustomRecap": ("DeclineCustomRecapInput!", "customRecap", {}),
        "mapCustomRecapStore": (
            "MapCustomRecapStoreInput!", "customRecap",
            {"retailerId": "00000000-0000-4000-8000-000000000000"},
        ),
        "deleteCustomRecap": ("DeleteCustomRecapInput!", None, {}),
    }

    async def _write(self, user, name, recap):
        kind, field, extra = self.WRITES[name]
        picks = f"{field} {{ uuid totalEngagements }}" if field else ""
        query = f"mutation W($input: {kind}) {{ {name}(input: $input) {{ success message {picks} }} }}"
        data = await self.ask(user, query, input={"id": str(recap.id), **extra})
        return data[name], (data[name].get(field) if field else None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", list(WRITES))
    async def test_a_write_answers_only_about_recaps_the_login_can_open(self, name):
        make = self._custom_recap if "Custom" in name else self._recap
        create = sync_to_async(make)
        states: tuple[dict[str, Any], ...] = (
            {"approved": False}, {"archived_at": self.now},
        )
        for state in states:
            recap = await create(self.event_1, total_engagements=77, **state)
            before = await type(recap).objects.filter(pk=recap.pk).values().aget()
            # A distributor login is refused before any of these runs.
            for user in (self.client_a, self.client_b):
                payload, shown = await self._write(user, name, recap)
                assert payload["success"] is False, (user.email, state)
                assert "recap not found" in payload["message"].lower()
                assert not shown
            after = await type(recap).objects.filter(pk=recap.pk).values().aget()
            assert after == before
        # The brand's own approved recap answers as before, and staff reach all.
        ours = await create(self.event_1)
        payload, _ = await self._write(self.client_a, name, ours)
        assert "recap not found" not in payload["message"].lower()
        draft = await create(self.event_1, approved=False)
        payload, _ = await self._write(self.staff, name, draft)
        assert "recap not found" not in payload["message"].lower()

    @pytest.mark.asyncio
    async def test_a_photo_is_moved_only_on_a_recap_the_login_can_open(self):
        query = """mutation W($input: SetCustomRecapFileCategoryInput!) {
          setCustomRecapFileCategory(input: $input) {
            success message customRecap { uuid }
          }
        }"""

        async def _move(user, recap):
            photo = await models.CustomRecapFile.objects.acreate(
                name="a.jpg", url="a.jpg", custom_recap=recap,
                file_type=self.pdf, created_by=self.staff,
            )
            data = await self.ask(user, query, input={"id": str(photo.id)})
            return data["setCustomRecapFileCategory"]

        create = sync_to_async(self._custom_recap)
        draft = await create(self.event_1, approved=False)
        for user, allowed in (
            (self.client_a, False), (self.other_ba_user, False),
            (self.ba_user, True), (self.staff, True),
        ):
            payload = await _move(user, draft)
            assert payload["success"] is allowed, (user.email, payload)
            assert bool(payload["customRecap"]) is allowed
        assert (await _move(self.client_a, await create(self.event_1)))["success"]

    @pytest.mark.asyncio
    async def test_miles_paid_and_data_checks_are_for_staff_and_the_filer(self):
        from ambassadors.models import PayableMileageClaim

        recap = await sync_to_async(self._custom_recap)(
            self.event_1, data_quality_flags="conversion over 100%"
        )
        await sync_to_async(PayableMileageClaim.objects.create)(
            ambassador=self.ba, event=self.event_1, payable_miles=41,
        )
        query = "query R($id: ID!) { customRecap(id: $id) { payableMiles dataQualityFlags } }"
        for user, shown in (
            (self.client_a, False), (self.distributor_user, False),
            (self.ba_user, True), (self.staff, True),
        ):
            data = await self.ask(user, query, id=str(recap.id))
            assert data["customRecap"] == {
                "payableMiles": 41.0 if shown else None,
                "dataQualityFlags": "conversion over 100%" if shown else "",
            }, user.email

    @pytest.mark.asyncio
    async def test_a_shared_activation_is_archived_for_a_brand_that_opens_all_of_it(self):
        create = sync_to_async(self._custom_recap)
        host = await create(self.event_1)
        other = await create(self.event_b)
        await models.CustomRecap.objects.filter(pk=other.pk).aupdate(
            co_activation_parent=host
        )

        async def _archived():
            return [
                row.archived_at is not None
                async for row in models.CustomRecap.objects.filter(
                    pk__in=[host.pk, other.pk]
                )
            ]

        payload, _ = await self._write(self.client_a, "archiveCustomRecap", host)
        assert payload["success"] is False and await _archived() == [False, False]
        payload, _ = await self._write(self.staff, "archiveCustomRecap", host)
        assert payload["success"] is True and await _archived() == [True, True]

    @pytest.mark.asyncio
    async def test_the_brand_of_the_recap_decides_not_the_brand_named(self):
        """A distributor login on one brand may be a full member of another."""
        await sync_to_async(self.create_tenanted_user)(
            user=self.distributor_user, tenant=self.brand_b
        )
        recap = await sync_to_async(self._custom_recap)(self.event_1)
        for name in ("archiveCustomRecap", "deleteCustomRecap"):
            kind, _field, extra = self.WRITES[name]
            user = await type(self.staff).objects.aget(pk=self.distributor_user.pk)
            # The second field names the other brand.
            result = await self._execute_mutation(
                f"mutation W($input: {kind}, $b: ID!) {{ "
                "clearBrandChat(tenantId: $b) { __typename } "
                f"{name}(input: $input) {{ success message }} }}",
                {
                    "input": {"id": str(recap.id), **extra},
                    "b": to_base64("TenantType", self.brand_b.id),
                },
                self.endpoint_path, user=user,
            )
            assert result.errors or result.data[name]["success"] is False
            assert "not found" in str(result.errors or result.data[name]["message"])
        recap = await models.CustomRecap.objects.aget(pk=recap.pk)
        assert recap.archived_at is None

    @pytest.mark.asyncio
    async def test_bulk_approval_says_nothing_about_waiting_recaps(self):
        draft = await sync_to_async(self._custom_recap)(self.event_1, approved=False)
        picked = """mutation B($input: BulkApproveRecapsInput!) {
          bulkApproveRecaps(input: $input) { success message skippedCount }
        }"""
        clean = """mutation B($input: BulkApproveCleanRecapsInput!) {
          bulkApproveCleanRecaps(input: $input) { success message skippedCount }
        }"""
        for user in (self.client_a, self.client_b):
            for query, args in (
                (picked, {"customRecapIds": [str(draft.id)], "onlyClean": True}),
                (clean, {"tenantId": str(self.brand_a.id)}),
            ):
                ((_n, data),) = (await self.ask(user, query, input=args)).items()
                assert data["success"] is False and not data["skippedCount"]
                assert data["message"] == "You are not authorized to approve recaps."
        data = await self.ask(
            self.staff, clean, input={"tenantId": str(self.brand_a.id)}
        )
        assert data["bulkApproveCleanRecaps"]["message"].startswith("Approved")

    @pytest.mark.asyncio
    async def test_a_left_over_file_is_deleted_by_staff_or_its_uploader(self):
        """An ambassador login takes files off its recaps with removeRecapFile."""
        query = """mutation D($input: DeleteRecapFileInput!) {
          deleteRecapFile(input: $input) { success message }
        }"""

        async def _delete(user, owner):
            left = await models.RecapFile.objects.acreate(
                name="a.jpg", file="a.jpg", file_type=self.pdf, created_by=owner
            )
            with patch("recaps.mutations.delete_blob"):
                user = await type(user).objects.aget(pk=user.pk)
                result = await self._execute_mutation(
                    query, {"input": {"id": str(left.id)}},
                    self.endpoint_path, user=user,
                )
            return bool(result.data and result.data["deleteRecapFile"]["success"])

        assert not await _delete(self.client_b, self.staff)
        assert not await _delete(self.ba_user, self.ba_user)
        assert await _delete(self.client_a, self.client_a)
        assert await _delete(self.staff, self.ba_user)

    @pytest.mark.asyncio
    async def test_an_event_lists_an_ambassadors_own_recaps(self):
        query = """query E($id: ID!) {
          event(id: $id) { recaps { uuid } customRecaps { uuid } }
        }"""
        for make in (self._recap, self._custom_recap):
            await sync_to_async(make)(self.event_1)

        async def _seen(user):
            event = (await self.ask(user, query, id=str(self.event_1.id)))["event"]
            return event and (len(event["recaps"]), len(event["customRecaps"]))

        assert await _seen(self.client_a) == (1, 1)
        assert await _seen(self.ba_user) == (1, 1)
        assert await _seen(self.other_ba_user) in (None, (0, 0))
        assert await _seen(self.staff) == (1, 1)

    @pytest.mark.asyncio
    async def test_a_visit_is_approved_by_whoever_approves_its_recap(self):
        from pilot.models import CanonicalVisit, VisitSubmissionSource

        query = """mutation V($v: String!) {
          approveCanonicalVisitRecap(visitUuid: $v) { ok error }
        }"""

        async def _approve(user, recap):
            visit = await CanonicalVisit.objects.acreate(
                tenant=self.brand_a, store_label="Store", visit_date=self.now.date()
            )
            await VisitSubmissionSource.objects.acreate(
                tenant=self.brand_a, canonical_visit=visit, custom_recap=recap
            )
            data = await self.ask(user, query, v=str(visit.uuid))
            recap = await models.CustomRecap.objects.aget(pk=recap.pk)
            return data["approveCanonicalVisitRecap"]["ok"], recap.approved

        create = sync_to_async(self._custom_recap)
        draft = await create(self.event_1, approved=False)
        assert await _approve(self.client_a, draft) == (False, False)
        assert await _approve(self.client_a, await create(self.event_1)) == (True, True)
        # Staff approve recaps on the recap page or here, in the brand they picked.

    @pytest.mark.asyncio
    async def test_proof_comes_from_a_recap_the_login_can_open(self):
        from pilot.permissions import ResolvedWorkspaceAccess

        def _filter(**kwargs):
            base: dict[str, Any] = dict(
                user=self.client_a, tenant=self.brand_a, membership=None,
                workspace_role="", provider=None, is_ignite_admin=False,
                is_legacy_managed_member=False, can_approve_recaps=True,
                can_approve_finance=False, can_approve_spend=False,
            )
            base.update(kwargs)
            return ResolvedWorkspaceAccess(**base).recap_filter()

        create = sync_to_async(self._custom_recap)
        await create(self.event_1)
        await create(self.event_1, approved=False)
        await create(self.event_1, archived_at=self.now)
        await create(self.event_b)
        cases: tuple[tuple[dict[str, bool], int], ...] = (
            ({"is_legacy_managed_member": True}, 1),
            ({"can_approve_recaps": False}, 3),
            ({"is_ignite_admin": True}, 3),
            ({}, 3),
        )
        for kwargs, count in cases:
            rows = models.CustomRecap.objects.filter(**_filter(**kwargs))
            assert await rows.acount() == count, kwargs
