"""Tests for authenticated `readReceiptPhoto` mutation and raised
`multiple_receipts` review flag severity."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ambassadors.checkin_receipt_ocr import check_multiple_receipts
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps.receipt_flags import multiple_receipt_flags

READ_RECEIPT_PHOTO = """
mutation ReadReceiptPhoto($input: ReadReceiptPhotoInput!) {
  readReceiptPhoto(input: $input) {
    success
    available
    message
    proposedSpend
    receiptTotal
    merchant
    advisories {
      kind
      message
      receiptCount
    }
  }
}
"""

SAMPLE_JPEG_B64 = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 64).decode("ascii")


def test_multiple_receipt_flag_severity_is_medium():
    fake_reading = SimpleNamespace(
        custom_recap_file_id=42,
        raw={"receiptCount": 2},
    )
    flags = multiple_receipt_flags([fake_reading])
    assert len(flags) == 1
    assert flags[0]["kind"] == "multiple_receipts"
    assert flags[0]["severity"] == "medium"
    assert "2 receipts" in flags[0]["explanation"]


def test_multiple_receipt_advisory_message_directs_separate_photos():
    adv = check_multiple_receipts({"receipt_count": 2})
    assert adv is not None
    assert adv["kind"] == "multiple_receipts"
    assert adv["receiptCount"] == 2
    assert "2 receipts" in adv["message"]
    assert "separate photo" in adv["message"]
    assert check_multiple_receipts({"receipt_count": 1}) is None


@pytest.mark.django_db(transaction=True)
class TestReadReceiptPhotoMutation(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.tenant = self.create_tenant(name="Receipt Brand A")
        self.other_tenant = self.create_tenant(name="Receipt Brand B")
        self.client_user = self.create_user(
            username="client-receipt-scan",
            email="client-receipt-scan@test.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.admin_user = self.create_user(
            username="admin-receipt-scan",
            email="admin-receipt-scan@test.com",
            role=self.roles["spark_admin"],
        )
        self.own_event = self.create_event(
            name="Sprouts #412 Demo",
            tenant=self.tenant,
        )
        self.foreign_event = self.create_event(
            name="Secret Target #999 Demo",
            tenant=self.other_tenant,
        )

    @pytest.mark.asyncio
    async def test_returns_multiple_receipts_advisory_and_spend(self):
        fake_result = {
            "available": True,
            "proposedSpend": "17.97",
            "receiptTotal": "17.97",
            "brandProductSubtotal": "13.96",
            "excludedNonBrandTotal": None,
            "excludedNonBrandCount": 0,
            "merchant": "Sunoco",
            "storeNumber": "",
            "receiptDate": "2026-12-04",
            "dedupeKey": "k-1",
            "advisories": [
                {
                    "kind": "multiple_receipts",
                    "message": "This photo shows 2 receipts. Spark can only read one per photo — remove this shot and upload a separate photo for each receipt.",
                    "receiptCount": 2,
                }
            ],
            "message": "",
        }
        with patch(
            "ambassadors.checkin_receipt_ocr.read_checkin_receipt",
            return_value=fake_result,
        ) as mock_read:
            result = await self._execute_mutation_authenticated(
                READ_RECEIPT_PHOTO,
                {
                    "input": {
                        "imageBase64": SAMPLE_JPEG_B64,
                        "contentType": "image/jpeg",
                        "eventId": str(self.own_event.id),
                    }
                },
                self.client_user,
                self.endpoint_path,
            )

        assert result.errors is None, result.errors
        payload = result.data["readReceiptPhoto"]
        assert payload["success"] is True
        assert payload["available"] is True
        assert payload["proposedSpend"] == "17.97"
        assert len(payload["advisories"]) == 1
        assert payload["advisories"][0]["kind"] == "multiple_receipts"
        assert payload["advisories"][0]["receiptCount"] == 2
        assert mock_read.call_args.kwargs["event"].id == self.own_event.id

    @pytest.mark.asyncio
    async def test_foreign_event_id_is_dropped_before_ocr(self):
        fake_result = {
            "available": True,
            "proposedSpend": "10.00",
            "receiptTotal": "10.00",
            "brandProductSubtotal": "10.00",
            "excludedNonBrandTotal": None,
            "excludedNonBrandCount": 0,
            "merchant": "Sunoco",
            "storeNumber": "",
            "receiptDate": None,
            "dedupeKey": "k-2",
            "advisories": [],
            "message": "",
        }
        with patch(
            "ambassadors.checkin_receipt_ocr.read_checkin_receipt",
            return_value=fake_result,
        ) as mock_read:
            result = await self._execute_mutation_authenticated(
                READ_RECEIPT_PHOTO,
                {
                    "input": {
                        "imageBase64": SAMPLE_JPEG_B64,
                        "contentType": "image/jpeg",
                        "eventId": str(self.foreign_event.id),
                    }
                },
                self.client_user,
                self.endpoint_path,
            )

        assert result.errors is None, result.errors
        assert result.data["readReceiptPhoto"]["success"] is True
        assert mock_read.call_args.kwargs["event"] is None

    @pytest.mark.asyncio
    async def test_invalid_base64_degrades_cleanly_without_error(self):
        result = await self._execute_mutation_authenticated(
            READ_RECEIPT_PHOTO,
            {
                "input": {
                    "imageBase64": "not-valid-base64!!!",
                    "contentType": "image/jpeg",
                }
            },
            self.admin_user,
            self.endpoint_path,
        )
        assert result.errors is None, result.errors
        payload = result.data["readReceiptPhoto"]
        assert payload["success"] is True
        assert payload["available"] is False
        assert payload["advisories"] == []
