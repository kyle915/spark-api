"""The finance queue shows a brand receipts only from recaps it can open."""

from decimal import Decimal

import pytest
from asgiref.sync import sync_to_async

from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    CostEvidenceLink,
    FinanceException,
    FinanceExceptionAudit,
)
from recaps import models as recap_models
from utils.tests.client_access_base import ClientAccessCase

PACK = """query P($id: String!) {
  financeExceptionDisputePack(exceptionUuid: $id, polish: false) {
    summary source facts suggestedNextStep
  }
}"""
QUEUE = """query { financeExceptionQueue {
  exceptions { uuid explanation sourceLabel disputePack { summary facts } }
  operationalNotices { kind detail }
} }"""
PEOPLE = """query { financeExceptionQueue { exceptions {
  uuid ownerEmail clarificationNote resolutionReason audits { actorEmail note }
} } }"""
VISITS = """query { canonicalVisits { costLines {
  amount evidenceCount evidences { label proofUrl verifiedAmount }
} } }"""


@pytest.mark.django_db(transaction=True)
class TestFinanceEvidence(ClientAccessCase):
    def _receipt(self, merchant, **recap):
        """A visit cost line with one receipt behind it, and its two items."""
        recap = recap_models.CustomRecap.objects.create(
            name="Recap", event=self.event_1, tenant=self.brand_a,
            custom_recap_template=self.template, created_by=self.staff,
            updated_by=self.staff, **recap,
        )
        photo = recap_models.CustomRecapFile.objects.create(
            name=f"{merchant}.jpg", url=f"recap_files/{merchant}.jpg",
            custom_recap=recap, created_by=self.staff,
            file_type=self.create_file_type("Image", extension=".jpg"),
        )
        reading = recap_models.ReceiptReading.objects.create(
            custom_recap_file=photo, status="read", merchant=merchant,
            total=Decimal("339.65"), receipt_date="2026-12-01",
        )
        line = BrandCostLine.objects.create(
            tenant=self.brand_a, canonical_visit=self.visit, category="product",
            description="Product", amount=Decimal("50.00"), created_by=self.staff,
        )
        CostEvidenceLink.objects.create(
            cost_line=line, recap_file=photo, receipt_reading=reading,
            verified_amount=reading.total,
        )
        recap_models.RecapFlag.objects.create(
            tenant=self.brand_a, custom_recap=recap, kind="duplicate_photo",
            severity="low", explanation=f"Photo from {merchant} is here twice.",
        )
        common = {
            "tenant": self.brand_a, "canonical_visit": self.visit,
            "affected_amount": Decimal("50.00"),
        }
        return (
            FinanceException.objects.create(
                exception_type="unmatched_transaction", recap_file=photo,
                source_label=merchant, dedupe_key=f"file:{merchant}",
                explanation=f"Receipt from {merchant} ($339.65) is unmatched.",
                **common,
            ),
            FinanceException.objects.create(
                exception_type="allocation_discrepancy", cost_line=line,
                source_label="Product", dedupe_key=f"line:{merchant}",
                explanation="Shared cost has a $50.00 discrepancy.", **common,
            ),
        )

    @pytest.fixture(autouse=True)
    def _money(self, _brands):
        self.create_tenanted_user(self.staff, self.brand_a)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        self.visit = CanonicalVisit.objects.create(
            tenant=self.brand_a, event=self.event_1, store_key="s1",
            store_label="Store 1", visit_date=self.now.date(),
        )
        self.shared = self._receipt("Kroger", approved=True)
        self.draft = self._receipt("Albertsons", approved=False)
        self.archived = self._receipt("Publix", approved=True, archived_at=self.now)

    @pytest.mark.asyncio
    async def test_dispute_pack(self):
        for receipt, merchant, open_to_brand in (
            (self.shared, "Kroger", True),
            (self.draft, "Albertsons", False),
            (self.archived, "Publix", False),
        ):
            for user, sees in ((self.staff, True), (self.client_a, open_to_brand)):
                for item in receipt:
                    data = await self.ask(user, PACK, id=str(item.uuid))
                    text = str(data["financeExceptionDisputePack"])
                    assert (merchant in text) is sees, (user.email, text)
                    assert ("339.65" in text) is sees
            # The brand's own cost line keeps its item, without the receipt.
            line = await self.ask(self.client_a, PACK, id=str(receipt[1].uuid))
            assert line["financeExceptionDisputePack"]["suggestedNextStep"]

    def _worked_on(self, by, note):
        item = self.shared[1]
        FinanceException.objects.filter(pk=item.pk).update(
            owner=by, clarification_note=note, resolution_reason=note
        )
        FinanceExceptionAudit.objects.filter(exception=item).delete()
        FinanceExceptionAudit.objects.create(
            exception=item, actor=by, action="owner_assigned", note=note
        )

    @pytest.mark.asyncio
    async def test_queue_names_staff_by_short_name(self):
        def people(data):
            (row,) = [
                e for e in data["financeExceptionQueue"]["exceptions"]
                if e["uuid"] == str(self.shared[1].uuid)
            ]
            (audit,) = row["audits"]
            return {row["ownerEmail"], audit["actorEmail"]}, {
                row["clarificationNote"], row["resolutionReason"], audit["note"]
            }

        for by, brand_reads in (
            (self.staff, "Ignite team"), (self.client_a, self.client_a.email),
        ):
            note = f"Assigned owner to {by.email}."
            await sync_to_async(self._worked_on)(by, note)
            assert people(await self.ask(self.staff, PEOPLE)) == ({by.email}, {note})
            assert people(await self.ask(self.client_a, PEOPLE)) == (
                {brand_reads}, {f"Assigned owner to {brand_reads}."}
            )

    @pytest.mark.asyncio
    async def test_queue_and_visit_costs(self):
        for query in (QUEUE, VISITS):
            seen = str(await self.ask(self.staff, query))
            assert "Kroger" in seen and "Albertsons" in seen and "Publix" in seen
            brand = str(await self.ask(self.client_a, query))
            assert "Kroger" in brand
            assert "Albertsons" not in brand and "Publix" not in brand
        lines = [
            line
            for visit in (await self.ask(self.client_a, VISITS))["canonicalVisits"]
            for line in visit["costLines"]
        ]
        assert sorted(line["evidenceCount"] for line in lines) == [0, 0, 1]
