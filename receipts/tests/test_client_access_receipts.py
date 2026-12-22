"""Why a shopper's receipt was flagged or turned down is Ignite's note."""

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from receipts.models import ConsumerReceipt
from receipts.types import ConsumerReceiptType
from utils.tests.client_access_base import ClientAccessCase

# The full list the admin Receipts page asks for.
RECEIPTS = """query R($filters: ConsumerReceiptFiltersInput) {
  receipts(first: 20, filters: $filters) {
    totalCount
    edges { node {
      id uuid status submittedAt createdAt updatedAt eventId eventName
      consumerName consumerEmail consumerPhone storeName purchaseDate amount
      product reviewNote reviewedAt publicUrl campaign { id name } campaignName
      payoutMethod payoutHandle rewardAmount paidAt payoutLink isFlagged
      flagReason ocrStore ocrAmount ocrDate ocrText ocrRanAt precheckStatus
      precheckSummary matchedProduct
      reviewedBy { uuid email firstName lastName }
    } }
  }
}"""


@pytest.mark.django_db(transaction=True)
class TestReceiptNotes(ClientAccessCase):
    @pytest.mark.asyncio
    async def test_notes_are_for_staff(self, monkeypatch):
        # The three precheck fields call this on the record, which lacks it, so
        # today they fail for everyone. Lent here to check what they would say.
        monkeypatch.setattr(
            ConsumerReceipt, "_get_precheck",
            ConsumerReceiptType._get_precheck, raising=False,
        )
        await sync_to_async(ConsumerReceipt.objects.create)(
            tenant=self.brand_a, event=self.event_1, image="r/1.png",
            status="rejected", is_flagged=True, store_name="Store One",
            flag_reason="Same handle as our own ambassador",
            review_note="Looks like staff fraud",
        )

        async def row(user):
            data = await self.ask(
                user, RECEIPTS,
                filters={"tenantId": to_base64("TenantType", self.brand_a.id)},
            )
            return data["receipts"]["edges"][0]["node"]

        seen = await row(self.client_a)
        assert seen["storeName"] == "Store One"
        assert seen["isFlagged"] is True
        assert seen["reviewNote"] is None and seen["flagReason"] is None
        assert seen["precheckSummary"] == "Possible duplicate submission."
        staff = await row(self.staff)
        assert staff["reviewNote"] == "Looks like staff fraud"
        assert staff["flagReason"] == staff["precheckSummary"]
        assert staff["flagReason"] == "Same handle as our own ambassador"
