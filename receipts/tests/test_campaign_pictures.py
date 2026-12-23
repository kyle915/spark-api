"""Pictures on a receipt campaign: which are taken, and which open."""

import pytest
from asgiref.sync import sync_to_async
from django.test import Client

from receipts.models import ReceiptCampaign
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.media_links import STORE, old_link, opens_now, turn_on
from utils.uploaded_files import FILE_REFUSED, upload_name

FIELDS = "success message campaign { id heroImage productImage }"
CREATE = """mutation($input: CreateReceiptCampaignInput!) {
  createReceiptCampaign(input: $input) { %s } }""" % FIELDS
UPDATE = """mutation($input: UpdateReceiptCampaignInput!) {
  updateReceiptCampaign(input: $input) { %s } }""" % FIELDS

OTHER = "receipt-campaign-images/hero/other-brand.jpg"


@pytest.mark.django_db(transaction=True)
class TestCampaignPictures(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _links(self, _brands, settings):
        turn_on(settings)

    async def _save(self, query, **values):
        (answer,) = (await self.ask(self.client_a, query, input=values)).values()
        return answer

    @pytest.mark.asyncio
    async def test_only_an_upload_of_ones_own(self):
        hero = upload_name(self.client_a.pk, "receipt-campaign-images/hero", ".jpg")
        made = await self._save(CREATE, name="Rebate", heroImage=hero)
        assert made["success"], made
        assert opens_now(made["campaign"]["heroImage"]) == hero
        assert made["campaign"]["productImage"] is None
        row = await ReceiptCampaign.objects.aget()

        for sent in (
            OTHER, STORE + OTHER, old_link(OTHER), "documents/w9.pdf",
            upload_name(self.client_a.pk, "documents", ".pdf"),
        ):
            for query, extra in ((CREATE, {"name": "B"}), (UPDATE, {"id": str(row.pk)})):
                for field in ("heroImage", "productImage"):
                    answer = await self._save(query, **extra, **{field: sent})
                    assert (answer["success"], answer["message"]) == (False, FILE_REFUSED)
        assert await ReceiptCampaign.objects.acount() == 1

        # Sent back as it is, or cleared.
        for sent in (hero, made["campaign"]["heroImage"]):
            answer = await self._save(UPDATE, id=str(row.pk), heroImage=sent)
            assert opens_now(answer["campaign"]["heroImage"]) == hero
        answer = await self._save(UPDATE, id=str(row.pk), heroImage="")
        assert answer["success"] and answer["campaign"]["heroImage"] is None

    @pytest.mark.asyncio
    async def test_a_row_from_before_the_check(self):
        row = await ReceiptCampaign.objects.acreate(
            tenant=self.brand_a, name="Old", slug=f"old-{self.uid}", is_active=True,
            hero_image=STORE + "documents/w9.pdf",
            product_image=STORE + "products/can.png",
        )
        page = await sync_to_async(Client().get)(
            f"/api/public/campaigns/{row.slug}"
        )
        assert page.status_code == 200, page.content
        body = page.json()
        body = body.get("campaign", body)
        assert body["heroImage"] is None
        assert opens_now(body["productImage"]) == "products/can.png"
