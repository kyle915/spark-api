"""Tests for Case Drop / Product Seeding carrier tracking + public 1-tap QR delivery proof."""

from __future__ import annotations

import json
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client
from django.utils import timezone as dj_tz

from events import models as em
from events.activation_plans import _build_plan_results, _merge_tracking_note
from events.case_drop_proof import (
    extract_delivery_proof,
    make_case_drop_token,
    merge_delivery_proof,
    parse_carrier_tracking,
    verify_case_drop_token,
)
from events.tests.base import EventsGraphQLTestCase
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.media_links import STORE, old_link, opens_now, turn_on

_IS_SQLITE = connection.vendor == "sqlite"


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests(request):
    """Avoid forcing Postgres ArrayField migrations on SQLite for fast unit tests."""
    if not _IS_SQLITE and request.node.get_closest_marker("django_db"):
        request.getfixturevalue("db")


@pytest.fixture(scope="session", autouse=True)
def _apply_migrations_for_reused_db(request):
    if _IS_SQLITE:
        return
    request.getfixturevalue("django_db_setup")
    blocker = request.getfixturevalue("django_db_blocker")
    from django.core.management import call_command

    with blocker.unblock():
        call_command("migrate", interactive=False, verbosity=0)


def test_carrier_tracking_detection_ups_fedex_usps_dhl_and_url():
    ups = parse_carrier_tracking("Drop off\n[Tracking: UPS 1Z999AA10123456784]")
    assert ups is not None
    assert ups["carrier"] == "UPS"
    assert ups["trackingNumber"] == "1Z999AA10123456784"
    assert "ups.com/track?tracknum=1Z999AA10123456784" in (ups["trackingUrl"] or "")

    usps = parse_carrier_tracking("[Tracking: 9400111899223857410099]")
    assert usps is not None
    assert usps["carrier"] == "USPS"
    assert "tools.usps.com" in (usps["trackingUrl"] or "")

    fedex = parse_carrier_tracking("[Tracking: FedEx 794644790138]")
    assert fedex is not None
    assert fedex["carrier"] == "FedEx"
    assert "fedex.com/fedextrack" in (fedex["trackingUrl"] or "")

    dhl = parse_carrier_tracking("[Tracking: DHL 1234567890]")
    assert dhl is not None
    assert dhl["carrier"] == "DHL"
    assert "dhl.com" in (dhl["trackingUrl"] or "")

    direct = parse_carrier_tracking("[Tracking: https://track.example.com/pkg/42]")
    assert direct is not None
    assert direct["trackingUrl"] == "https://track.example.com/pkg/42"

    assert parse_carrier_tracking("Normal store note without tracking") is None


def test_delivery_proof_roundtrip_preserves_tracking_and_notes():
    notes = _merge_tracking_note("Leave with receiver", "UPS 1Z999AA10123456784")
    merged = merge_delivery_proof(
        notes,
        {
            "confirmedAt": "2026-12-06T18:00:00+00:00",
            "recipientName": "Sam Buyer",
            "note": "Put cold cases in cooler #2",
            "photoUrl": "https://storage.googleapis.com/spark/case-drops/1/2/box.jpg",
        },
    )
    assert merged is not None
    assert "Leave with receiver" in merged
    assert "[Tracking: UPS 1Z999AA10123456784]" in merged
    parsed = extract_delivery_proof(merged, 2)
    assert parsed is not None
    assert parsed["recipientName"] == "Sam Buyer"
    assert parsed["note"] == "Put cold cases in cooler #2"
    assert parsed["photoUrl"] == "https://storage.googleapis.com/spark/case-drops/1/2/box.jpg"


class TestSavedProofPhoto:
    """Photos saved as an address, and photo values typed into request notes."""

    PHOTO = "case-drops/1/2/box.jpg"

    @pytest.fixture(autouse=True)
    def private_media(self, settings):
        turn_on(settings)

    def _read(self, photo: dict[str, Any]) -> dict[str, Any]:
        saved = {"confirmedAt": "2026-12-06T18:00:00+00:00", **photo}
        proof = extract_delivery_proof(f"[DeliveryProof: {json.dumps(saved)}]", 2)
        assert proof is not None
        return proof

    @pytest.mark.parametrize(
        "photo",
        [
            {"photoBlob": PHOTO},
            {"photoUrl": STORE + PHOTO},
            {"photoUrl": old_link},
            {"photoBlob": "documents/w9.pdf", "photoUrl": STORE + PHOTO},
        ],
    )
    def test_case_drop_photo_opens(self, photo):
        photo = {k: v(self.PHOTO) if callable(v) else v for k, v in photo.items()}
        proof = self._read(photo)
        assert opens_now(proof["photoUrl"]) == self.PHOTO
        # Saving again keeps the key, never the link that was just made.
        again = merge_delivery_proof("Note", proof)
        assert again is not None
        assert self.PHOTO in again and "media/o/" not in again

    def test_other_files_get_no_link(self):
        rows: list[tuple[dict[str, Any], str | None]] = [
            ({"photoBlob": "documents/w9.pdf"}, None),
            # Sent in for another request.
            ({"photoBlob": "case-drops/1/3/box.jpg"}, None),
            ({"photoBlob": "case-drops/2/box.jpg"}, None),
            ({"photoUrl": STORE + "recap_files/a.jpg"}, STORE + "recap_files/a.jpg"),
            ({"photoUrl": "https://cdn.example/a.jpg"}, "https://cdn.example/a.jpg"),
            ({"photoUrl": "case-drops/1/2/box.jpg"}, None),
            ({"photoUrl": ["x"], "photoBlob": 5}, None),
            ({}, None),
        ]
        for photo, shown in rows:
            assert self._read(photo)["photoUrl"] == shown


def test_case_drop_token_roundtrip_and_tamper_rejected():
    tok = make_case_drop_token(4242)
    assert verify_case_drop_token(tok) == 4242
    with pytest.raises(Exception):
        verify_case_drop_token(tok + "tampered")


@pytest.mark.skipif(
    _IS_SQLITE,
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)
@pytest.mark.django_db(transaction=True)
class TestCaseDropPublicQrProof(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Liquid Death")
        self.sys = self.get_system_user()
        self.req_type = em.RequestType.objects.create(
            name="Product Seeding / Case Drop",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.approved_status = self.create_request_status(
            name="Approved", tenant=self.tenant, slug="approved"
        )
        self.done_status = self.create_request_status(
            name="Done", tenant=self.tenant, slug="done"
        )
        self.plan = em.ActivationPlan.objects.create(
            tenant=self.tenant,
            name="Q1 Buyer Case Drops",
            activation_types=["product_seeding"],
            target_count=5,
            created_by=self.sys,
        )
        self.req = em.Request.objects.create(
            tenant=self.tenant,
            activation_plan=self.plan,
            request_type=self.req_type,
            status=self.approved_status,
            name="Equinox Venice Case Drop",
            retailer_name="Equinox Venice",
            address="1001 Abbot Kinney Blvd, Venice, CA",
            coordinates=[0.0, 0.0],
            date=dj_tz.now(),
            cases_to_be_shipped="4",
            ba_count=0,
            onsite_poc="Jamie Manager",
            notes=_merge_tracking_note("Front desk drop", "UPS 1Z999AA10123456784"),
            created_by=self.sys,
        )

    def test_public_case_drop_get_confirm_and_plan_results_photo(self, monkeypatch):
        tok = make_case_drop_token(self.req.id)
        http = Client()

        # 1) Public GET returns display metadata + carrier tracking URL.
        get_res = http.get(f"/api/public/case-drop/{tok}")
        assert get_res.status_code == 200
        body = get_res.json()
        assert body["brandName"] == "Liquid Death"
        assert body["venueName"] == "Equinox Venice"
        assert body["casesCommitted"] == 4
        assert body["alreadyConfirmed"] is False
        assert body["tracking"]["carrier"] == "UPS"
        assert "ups.com" in body["tracking"]["trackingUrl"]

        # 2) 1-tap JSON confirmation (no photo yet) marks delivered immediately.
        confirm_res = http.post(
            f"/api/public/case-drop/{tok}/confirm",
            data=json.dumps(
                {"recipientName": "Jamie", "note": "Received at front desk"}
            ),
            content_type="application/json",
        )
        assert confirm_res.status_code == 200
        c_body = confirm_res.json()
        assert c_body["ok"] is True
        assert c_body["alreadyConfirmed"] is True
        assert c_body["statusSlug"] == "done"
        assert c_body["deliveryProof"]["recipientName"] == "Jamie"

        self.req.refresh_from_db()
        assert self.req.status.slug == "done"

        # 3) Follow-up multipart photo upload attaches photo & surfaces in Plan Results gallery.
        uploaded_blobs: list[tuple[str, str]] = []

        def _fake_upload(blob_name: str, data: bytes, content_type: str = "image/jpeg"):
            assert isinstance(blob_name, str)
            assert isinstance(data, (bytes, bytearray))
            uploaded_blobs.append((blob_name, content_type))
            return blob_name

        monkeypatch.setattr("events.case_drop_proof.upload_bytes", _fake_upload)
        monkeypatch.setattr(
            "events.case_drop_proof.public_url",
            lambda blob: f"https://storage.googleapis.com/spark-test/{blob}",
        )

        photo_file = SimpleUploadedFile(
            "box.jpg", b"\xff\xd8\xff\xe0fakejpegbytes", content_type="image/jpeg"
        )
        photo_res = http.post(
            f"/api/public/case-drop/{tok}/confirm",
            data={"photo": photo_file, "note": "Display set up"},
        )
        assert photo_res.status_code == 200
        p_body = photo_res.json()
        assert p_body["ok"] is True
        assert len(uploaded_blobs) == 1
        assert p_body["deliveryProof"]["photoUrl"].startswith(
            "https://storage.googleapis.com/spark-test/case-drops/"
        )
        assert p_body["deliveryProof"]["recipientName"] == "Jamie"

        results = _build_plan_results(self.plan, approved_only=False)
        assert results.kpis.verified_count == 1
        assert any(
            ph.url == p_body["deliveryProof"]["photoUrl"] for ph in results.photos
        )


@pytest.mark.django_db(transaction=True)
class TestProofPhotoOnTheRequest(ClientAccessCase):
    PAGE = """{ requests(first: 10) { edges { node {
      uuid caseDropDeliveryProof { recipientName photoUrl } } } } }"""

    @pytest.mark.asyncio
    async def test_only_a_photo_sent_in_for_this_request(self, settings):
        turn_on(settings)
        own = f"case-drops/{self.brand_a.id}/{self.request_1.id}/box.jpg"
        other = f"case-drops/{self.brand_b.id}/{self.request_b.id}/box.jpg"
        for photo, opened in (
            ({"photoBlob": own}, own),
            ({"photoUrl": old_link(own)}, own),
            ({"photoBlob": other}, None),
            ({"photoUrl": old_link(other)}, None),
        ):
            saved = {"confirmedAt": "2026-12-06T18:00:00+00:00", **photo}
            await em.Request.objects.filter(pk=self.request_1.pk).aupdate(
                notes=f"[DeliveryProof: {json.dumps(saved)}]"
            )
            data = await self.ask(self.client_a, self.PAGE)
            proof = next(
                edge["node"]["caseDropDeliveryProof"]
                for edge in data["requests"]["edges"]
                if edge["node"]["uuid"] == str(self.request_1.uuid)
            )
            if opened:
                assert opens_now(proof["photoUrl"]) == opened
            else:
                assert proof["photoUrl"] == photo.get("photoUrl")  # Not renewed.
