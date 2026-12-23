"""The address behind a cost line's proof: what may be saved, and what opens."""

from decimal import Decimal

import pytest

from pilot.models import BrandCostLine, CanonicalVisit, CostEvidenceLink, FinanceException
from recaps import models as recap_models
from utils.private_media import media_url
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.media_links import (
    STORE,
    old_link,
    opens_for_good,
    opens_now,
    turn_on,
)
from utils.uploaded_files import FILE_REFUSED, upload_name

SAVE = """mutation S($line: String!, $url: String!) {
  linkCostEvidence(costLineUuid: $line, proofUrl: $url) { ok error }
}"""
ATTACH = """mutation A($item: String!, $url: String!) {
  attachFinanceExceptionProof(exceptionUuid: $item, proofUrl: $url) { ok error }
}"""
VISITS = "query { canonicalVisits { costLines { evidences { proofUrl } } } }"


@pytest.mark.django_db(transaction=True)
class TestCostProofLinks(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _money(self, _brands, settings):
        turn_on(settings)
        self.create_tenanted_user(self.staff, self.brand_a)
        self.image = self.create_file_type("Image", extension=".jpg")
        visit = CanonicalVisit.objects.create(
            tenant=self.brand_a, event=self.event_1, store_key="s1",
            store_label="Store 1", visit_date=self.now.date(),
        )
        self.line = BrandCostLine.objects.create(
            tenant=self.brand_a, canonical_visit=visit, category="product",
            description="Product", amount=Decimal("50.00"), created_by=self.staff,
        )
        self.item = FinanceException.objects.create(
            tenant=self.brand_a, canonical_visit=visit, cost_line=self.line,
            exception_type="allocation_discrepancy", source_label="Product",
            dedupe_key="line", explanation="Off by $50.", affected_amount=Decimal(50),
        )
        self.own = self._receipt(self.event_1, "own")
        self.draft = self._receipt(self.event_1, "draft", approved=False)
        self.other = self._receipt(self.event_b, "other")
        self.agency = f"provider-submissions/tenant-{self.brand_a.id}/CODE/a.jpg"

    def _receipt(self, event, name, approved=True):
        """A receipt photo on a recap of ``event``."""
        recap = recap_models.CustomRecap.objects.create(
            name="Recap", event=event, tenant=event.tenant, approved=approved,
            custom_recap_template=recap_models.CustomRecapTemplate.objects.create(
                name="Form", tenant=event.tenant, created_by=self.staff,
                event_type=self.create_event_type(f"Retail {name}", event.tenant),
            ),
            created_by=self.staff, updated_by=self.staff,
        )
        key = f"recap_files/{name}-receipt.jpg"
        recap_models.CustomRecapFile.objects.create(
            name=name, url=key, custom_recap=recap, file_type=self.image,
            created_by=self.staff,
        )
        return key

    async def _send(self, user, url):
        data = await self.ask(user, SAVE, line=str(self.line.uuid), url=url)
        return data["linkCostEvidence"]

    async def _shown(self, user):
        """The proof addresses on the brand's only cost line."""
        data = await self.ask(user, VISITS)
        return [
            proof["proofUrl"]
            for visit in data["canonicalVisits"]
            for line in visit["costLines"]
            for proof in line["evidences"]
        ]

    @pytest.mark.asyncio
    async def test_a_brand_cannot_save_another_file(self):
        other_brand = f"provider-submissions/tenant-{self.brand_a.id}9/CODE/a.jpg"
        for key in (
            self.other, self.draft, other_brand, "documents/w9.pdf",
            "recaps/exports/all.xlsx", upload_name(self.client_b.pk, "recaps", ".jpg"),
            upload_name(self.client_a.pk, "documents", ".pdf"),
        ):
            for url in (STORE + key, old_link(key)):
                assert await self._send(self.client_a, url) == {
                    "ok": False, "error": FILE_REFUSED,
                }, url
        assert not await CostEvidenceLink.objects.aexists()

    @pytest.mark.asyncio
    async def test_the_same_check_on_a_finance_item(self):
        data = await self.ask(
            self.staff, ATTACH, item=str(self.item.uuid), url=STORE + "documents/w9.pdf"
        )
        assert data["attachFinanceExceptionProof"]["error"] == FILE_REFUSED

    @pytest.mark.asyncio
    async def test_its_own_files_open_later_too(self):
        upload = upload_name(self.client_a.pk, "recaps", ".jpg")
        for key in (self.own, self.agency, upload):
            for url in (STORE + key, old_link(key)):
                assert await self._send(self.client_a, url) == {"ok": True, "error": None}
                saved = await CostEvidenceLink.objects.aget()
                assert opens_for_good(saved.proof_url) == key
                (shown,) = await self._shown(self.client_a)
                assert opens_now(shown) == key
                await CostEvidenceLink.objects.all().adelete()

    @pytest.mark.asyncio
    async def test_a_lasting_link_and_another_website(self):
        lasting = media_url(self.other, durable=True)
        for url in (lasting, "https://agency.example/slip.pdf"):
            assert (await self._send(self.client_a, url))["ok"]

    @pytest.mark.asyncio
    async def test_a_long_address_is_refused_and_never_cut(self):
        url = "https://agency.example/".ljust(500, "a")
        assert await self._send(self.client_a, url + "b") == {
            "ok": False, "error": "The proof address must be 500 characters or fewer.",
        }
        assert (await self._send(self.client_a, f" {url} "))["ok"]
        assert (await CostEvidenceLink.objects.aget()).proof_url == url

    @pytest.mark.asyncio
    async def test_rows_from_before_the_check(self):
        async def shown_for(url, person):
            await CostEvidenceLink.objects.all().adelete()
            await CostEvidenceLink.objects.acreate(
                cost_line=self.line, proof_url=url, linked_by=person
            )
            return (await self._shown(self.client_a))[0]

        for key in (self.other, self.draft, "documents/w9.pdf"):
            for url in (STORE + key, old_link(key)):
                for person in (self.client_a, None):
                    assert await shown_for(url, person) == url
        for key in (self.own, self.agency):
            for url in (STORE + key, old_link(key)):
                for person in (self.client_a, None):
                    assert opens_now(await shown_for(url, person)) == key
        assert opens_now(await shown_for(STORE + self.draft, self.staff)) == self.draft

    @pytest.mark.asyncio
    async def test_a_photo_does_not_open_once_its_request_is_deleted(self):
        assert (await self._send(self.client_a, STORE + self.own))["ok"]
        await CostEvidenceLink.objects.all().adelete()
        await CostEvidenceLink.objects.acreate(
            cost_line=self.line, proof_url=STORE + self.own, linked_by=None
        )
        (shown,) = await self._shown(self.client_a)
        assert opens_now(shown) == self.own

        self.request_1.deleted_at = self.now
        await self.request_1.asave(update_fields=["deleted_at"])
        # The address as it was saved, which opens nothing.
        assert all(url == STORE + self.own for url in await self._shown(self.client_a))
        assert await self._send(self.client_a, STORE + self.own) == {
            "ok": False, "error": FILE_REFUSED,
        }
