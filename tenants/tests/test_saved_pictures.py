"""Brand kit studio pictures and pitch deck covers saved as an address."""

from __future__ import annotations

from datetime import date

import pytest
from django.test import Client

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from brand_insights.models import BuyerPitchDeck
from tenants.brand_kit_studio import (
    PITCH_COVER_INSIGHT_KIND,
    PITCH_COVER_SOURCE_HASH,
    SHELF_CONCEPT_INSIGHT_KIND,
    SHELF_CONCEPT_SOURCE_HASH,
    SKU_PREV_INSIGHT_KIND,
    extract_ideal_setup_from_tenant,
    extract_pitch_cover_from_tenant,
    extract_previous_sku_blob,
    extract_shelf_concept_from_tenant,
)
from tenants.models import TenantCommentInsight
from utils.tests.media_links import STORE, old_link, opens_for_good, turn_on

COVER = "brand-kit/pitch-cover/7/cover.jpg"
SHELF = "brand-kit/shelf-concept/7/shelf.jpg"
SETUP = "brand-kit/setup/7/table.jpg"
SKU = "products/studio/7/sku.png"


@pytest.mark.django_db
class TestSavedPictures(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        turn_on(settings)
        self.setup_default_roles()
        self.tenant = self.create_tenant(name="Picture Brand", slug="picture-brand")

    def _save(self, kind, source_hash, **payload):
        TenantCommentInsight.objects.update_or_create(
            tenant=self.tenant,
            kind=kind,
            source_hash=source_hash,
            defaults={"payload": payload},
        )

    def _deck(self, **snapshot):
        return BuyerPitchDeck.objects.create(
            tenant=self.tenant,
            title="Deck",
            token="PICTURES-1",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 3, 31),
            snapshot_payload={"brand": {"name": "Picture Brand"}, "kpis": {}, **snapshot},
        )

    @pytest.mark.parametrize(
        "saved",
        [
            {"imageUrl": STORE + COVER, "blobName": COVER},
            {"imageUrl": STORE + "brand-kit/other.jpg", "blobName": COVER},
            {"imageUrl": STORE + COVER},
            {"imageUrl": "", "blobName": COVER},
            {"imageUrl": "", "blobName": STORE + COVER},
        ],
    )
    def test_cover_and_shelf_concept(self, saved):
        self._save(PITCH_COVER_INSIGHT_KIND, PITCH_COVER_SOURCE_HASH, note="n", **saved)
        self._save(
            SHELF_CONCEPT_INSIGHT_KIND,
            SHELF_CONCEPT_SOURCE_HASH,
            **{k: v.replace(COVER, SHELF) for k, v in saved.items()},
        )
        url, note = extract_pitch_cover_from_tenant(self.tenant)
        assert (opens_for_good(url), note) == (COVER, "n")
        assert opens_for_good(extract_shelf_concept_from_tenant(self.tenant)[0]) == SHELF

        brand = Client().get(f"/api/public/pitch/{self._deck().token}/").json()["brand"]
        assert opens_for_good(brand["pitchCoverImageUrl"]) == COVER
        assert opens_for_good(brand["shelfConceptImageUrl"]) == SHELF

    def test_saved_one_day_link(self):
        self._save(
            PITCH_COVER_INSIGHT_KIND, PITCH_COVER_SOURCE_HASH, imageUrl=old_link(COVER)
        )
        assert opens_for_good(extract_pitch_cover_from_tenant(self.tenant)[0]) == COVER

    def test_other_addresses_are_left_alone(self):
        for url in ("https://cdn.example/cover.jpg", STORE + "documents/a.pdf"):
            self._save(PITCH_COVER_INSIGHT_KIND, PITCH_COVER_SOURCE_HASH, imageUrl=url)
            assert extract_pitch_cover_from_tenant(self.tenant)[0] == url

    def test_pictures_saved_inside_a_deck(self):
        deck = self._deck(
            brand={
                "name": "Picture Brand",
                "pitchCoverImageUrl": STORE + COVER,
                "shelfConceptImageUrl": old_link(SHELF),
            },
            winningSkus=[
                {"skuName": "A", "imageUrl": STORE + SKU},
                {"skuName": "B", "imageUrl": None},
                {"skuName": "C", "imageUrl": STORE + "documents/a.pdf"},
            ],
        )
        body = Client().get(f"/api/public/pitch/{deck.token}/").json()
        assert opens_for_good(body["brand"]["pitchCoverImageUrl"]) == COVER
        assert opens_for_good(body["brand"]["shelfConceptImageUrl"]) == SHELF
        first, second, third = body["winningSkus"]
        assert opens_for_good(first["imageUrl"]) == SKU
        assert second["imageUrl"] is None
        assert third["imageUrl"] == STORE + "documents/a.pdf"

    def test_before_and_after_photos_saved_inside_a_deck(self):
        before, after = "recap_files/before.jpg", "recaps/after.jpg"
        deck = self._deck(
            merchandisingLift={
                "available": True,
                "beforeAfterPairs": [
                    {
                        "storeName": "Kroger 12",
                        "beforePhotoUrl": old_link(before),
                        "afterPhotoUrl": STORE + after,
                    },
                    {
                        "storeName": "Kroger 14",
                        "beforePhotoUrl": STORE + "documents/a.pdf",
                        "afterPhotoUrl": None,
                    },
                ],
            }
        )
        for _ in range(2):  # built, then read back from the cache
            body = Client().get(f"/api/public/pitch/{deck.token}/").json()
            first, second = body["merchandisingLift"]["beforeAfterPairs"]
            assert first["storeName"] == "Kroger 12"
            assert opens_for_good(first["beforePhotoUrl"]) == before
            assert opens_for_good(first["afterPhotoUrl"]) == after
            assert second["beforePhotoUrl"] == STORE + "documents/a.pdf"
            assert second["afterPhotoUrl"] is None

    def test_previous_product_picture(self):
        self._save(
            SKU_PREV_INSIGHT_KIND, "sku:5", blobName=SKU, imageUrl=STORE + SKU
        )
        blob, url = extract_previous_sku_blob(self.tenant, product_id=5)
        assert blob == SKU
        assert opens_for_good(url) == SKU

        self._save(SKU_PREV_INSIGHT_KIND, "sku:5", blobName="documents/a.pdf")
        assert not extract_previous_sku_blob(self.tenant, product_id=5)[1]

    def test_ideal_setup(self):
        self.tenant.checkin_resources = [
            {"label": "Ideal Tasting Table Setup", "kind": "image", "url": STORE + SETUP}
        ]
        assert opens_for_good(extract_ideal_setup_from_tenant(self.tenant)[0]) == SETUP
