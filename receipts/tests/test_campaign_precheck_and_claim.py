"""Tests for 1-request consumer rebate payload, instant receipt pre-check,
OCR cache reuse on submit, stateless signed claim-status tracking, and shared
recap repeat-demo brand fields.
"""

from __future__ import annotations

import base64
import json
from datetime import date, datetime, timezone as _tz
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import Client as DjangoClient
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from receipts import models as receipt_models
from receipts.tokens import make_receipt_claim_token, verify_receipt_claim_token
from receipts.views import _mask_payout_handle
from recaps.share_render import _tenant_brand
from tenants.models import TenantTheme

# Minimal valid 1x1 PNG bytes for upload / precheck tests.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_TINY_PNG_DATA_URL = f"data:image/png;base64,{base64.b64encode(_TINY_PNG).decode('ascii')}"


@pytest.fixture(autouse=True)
def _gcs_bucket_and_cache(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    cache.clear()
    yield
    cache.clear()


def test_mask_payout_handle_masks_emails_and_handles():
    assert _mask_payout_handle("alex.shopper@example.com") == "a***r@example.com"
    assert _mask_payout_handle("ab@example.com") == "a***@example.com"
    assert _mask_payout_handle("@kylepay") == "@k***y"
    assert _mask_payout_handle("jo") == "j***"
    assert _mask_payout_handle("") == ""


def test_claim_token_round_trip():
    token = make_receipt_claim_token(campaign_id=42, receipt_id=991)
    assert verify_receipt_claim_token(token) == (42, 991)


def test_share_render_tenant_brand_includes_request_url_name_and_slug():
    tenant = SimpleNamespace(
        id=9,
        name="Meadowlark Botanicals",
        image="tenants/images/meadowlark.png",
        slug="meadowlark",
        request_url_name="meadowlark-botanicals",
    )
    recap = SimpleNamespace(
        event=SimpleNamespace(tenant=tenant),
        tenant=tenant,
    )
    brand = _tenant_brand(recap)
    assert brand["name"] == "Meadowlark Botanicals"
    assert brand["requestUrlName"] == "meadowlark-botanicals"
    assert brand["tenantSlug"] == "meadowlark"


@pytest.mark.django_db(transaction=True)
class TestCampaignPrecheckAndClaimStatus(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.http = DjangoClient()
        self.tenant = self.create_tenant(name="Meadowlark Citrus")
        self.tenant.image = "tenants/images/meadowlark.png"
        self.tenant.request_url_name = "meadowlark-citrus"
        self.tenant.slug = "meadowlark-citrus"
        self.tenant.save(update_fields=["image", "request_url_name", "slug"])

        TenantTheme.objects.create(
            tenant=self.tenant,
            color_scheme="dark",
            css_variables={"--color-primary": "#059669", "--color-accent": "#f59e0b"},
        )

        self.campaign = receipt_models.ReceiptCampaign.objects.create(
            tenant=self.tenant,
            name="Yuzu Ginger Trial Rebate",
            slug="yuzu-ginger-trial",
            headline="Get $3 back on your first can",
            description="Snap your receipt to claim $3 via PayPal or Venmo.",
            product="Yuzu Ginger 12oz",
            reward_amount=Decimal("3.00"),
            is_active=True,
        )

    def test_public_campaign_includes_brand_theme_and_cache_control(self):
        resp = self.http.get(f"/api/public/campaigns/{self.campaign.slug}")
        assert resp.status_code == 200
        assert "public" in resp["Cache-Control"]
        assert "max-age=60" in resp["Cache-Control"]
        data = resp.json()["campaign"]
        assert data["brandName"] == "Meadowlark Citrus"
        assert data["tenantRequestUrlName"] == "meadowlark-citrus"
        assert data["brandLogoUrl"] and "meadowlark.png" in data["brandLogoUrl"]
        assert data["brandVars"]["--color-primary"] == "#059669"

    def test_precheck_caches_ocr_and_submit_returns_trackable_claim_token(self):
        fake_precheck = {
            "ocr_store": "Central Market Austin",
            "ocr_amount": Decimal("4.99"),
            "ocr_date": date(2026, 12, 8),
            "ocr_text": "CENTRAL MARKET\nMEADOWLARK YUZU GINGER 12OZ 4.99\nTOTAL 4.99",
            "ocr_ran_at": datetime(2026, 12, 9, 12, 0, tzinfo=_tz.utc),
            "is_flagged": False,
            "flag_reason": "",
        }

        with (
            patch(
                "receipts.views.precheck.run_upload_precheck",
                return_value=fake_precheck,
            ) as mock_precheck,
            patch(
                "receipts.views.precheck.detect_duplicate_receipt",
                return_value=(False, ""),
            ),
            patch(
                "receipts.views.upload_bytes",
                return_value="consumer-receipts/meadowlark/rcpt.png",
            ),
            patch("receipts.notifications.notify_receipt_submitted", return_value={}),
        ):
            # 1. Instant pre-check on photo pick
            pre_resp = self.http.post(
                f"/api/public/campaigns/{self.campaign.slug}/precheck",
                data=json.dumps({"image": _TINY_PNG_DATA_URL}),
                content_type="application/json",
            )
            assert pre_resp.status_code == 200
            pre_body = pre_resp.json()
            assert pre_body["ok"] is True
            assert pre_body["precheck"]["storeName"] == "Central Market Austin"
            assert pre_body["precheck"]["purchaseDate"] == "2026-12-08"
            assert pre_body["precheck"]["amount"] == "4.99"
            assert mock_precheck.call_count == 1

            # 2. Submit reuses cached OCR (no second Vision API call)
            sub_resp = self.http.post(
                f"/api/public/campaigns/{self.campaign.slug}/submit",
                data=json.dumps(
                    {
                        "image": _TINY_PNG_DATA_URL,
                        "consumerName": "Jordan Buyer",
                        "consumerEmail": "jordan@example.com",
                        "payoutMethod": "paypal",
                        "payoutHandle": "jordan.pay@example.com",
                        "storeName": "Central Market Austin",
                        "purchaseDate": "2026-12-08",
                        "amount": "4.99",
                        "product": "Yuzu Ginger 12oz",
                    }
                ),
                content_type="application/json",
            )
            assert sub_resp.status_code == 200
            assert mock_precheck.call_count == 1  # Cache hit!
            sub_body = sub_resp.json()
            assert sub_body["ok"] is True
            claim_token = sub_body["claimToken"]
            assert claim_token
            assert sub_body["receiptCode"].startswith("RC-")

        # 3. Stateless status tracker progresses through received -> validated -> paid -> rejected
        st_resp = self.http.get(
            f"/api/public/campaigns/{self.campaign.slug}/claim/{claim_token}"
        )
        assert st_resp.status_code == 200
        assert "no-store" in st_resp["Cache-Control"]
        st_data = st_resp.json()
        assert st_data["ok"] is True
        claim = st_data["claim"]
        assert claim["stage"] == "received"
        assert claim["maskedHandle"] == "j***y@example.com"
        assert claim["rewardLabel"] == "$3.00"
        assert claim["reviewNote"] == ""

        # Wrong slug rejected (404 not_found)
        wrong_slug = self.http.get(
            f"/api/public/campaigns/other-campaign/claim/{claim_token}"
        )
        assert wrong_slug.status_code == 404
        assert wrong_slug.json()["error"] == "not_found"

        # Tampered token rejected (400 invalid_claim)
        tampered = self.http.get(
            f"/api/public/campaigns/{self.campaign.slug}/claim/{claim_token}tamper"
        )
        assert tampered.status_code == 400
        assert tampered.json()["error"] == "invalid_claim"

        # Validated -> Paid -> Rejected transitions
        receipt = receipt_models.ConsumerReceipt.objects.get(campaign=self.campaign)
        receipt.status = receipt_models.ConsumerReceipt.STATUS_VALIDATED
        receipt.reviewed_at = timezone.now()
        receipt.save(update_fields=["status", "reviewed_at"])

        val_data = self.http.get(
            f"/api/public/campaigns/{self.campaign.slug}/claim/{claim_token}"
        ).json()["claim"]
        assert val_data["stage"] == "validated"

        receipt.paid_at = timezone.now()
        receipt.save(update_fields=["paid_at"])
        paid_data = self.http.get(
            f"/api/public/campaigns/{self.campaign.slug}/claim/{claim_token}"
        ).json()["claim"]
        assert paid_data["stage"] == "paid"
        assert paid_data["paidAt"]

        receipt.status = receipt_models.ConsumerReceipt.STATUS_REJECTED
        receipt.paid_at = None
        receipt.review_note = "Date was cut off at the top of the receipt."
        receipt.save(update_fields=["status", "paid_at", "review_note"])
        rej_data = self.http.get(
            f"/api/public/campaigns/{self.campaign.slug}/claim/{claim_token}"
        ).json()["claim"]
        assert rej_data["stage"] == "rejected"
        assert "cut off" in rej_data["reviewNote"]
