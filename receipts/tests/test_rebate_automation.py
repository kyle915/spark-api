"""Unit & SQL tests for Consumer Rebate shopper notifications, Mass Pay CSV, and ROI attribution."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce

from receipts.models import ConsumerReceipt
from receipts.notifications import (
    build_paypal_mass_pay_csv,
    notify_receipt_paid,
    notify_receipt_rejected,
    notify_receipt_submitted,
    notify_receipt_validated,
    reupload_url_for_receipt,
)


def _fake_receipt(**overrides):
    base = dict(
        id=42,
        campaign_id=7,
        event_id=None,
        campaign=SimpleNamespace(
            name="Lime Launch Rebate",
            slug="lime-launch",
            reward_amount=Decimal("3.50"),
            payout_note="Lime Launch Rebate",
        ),
        tenant=SimpleNamespace(name="Spark Test Brand"),
        consumer_name="Jordan Shopper",
        consumer_email="jordan@shopper-test.co",
        consumer_phone="5125550142",
        payout_handle="jordanpay",
        payout_method="paypal",
        reward_amount=Decimal("3.50"),
        review_note="Photo was too blurry to read the date.",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_paypal_mass_pay_csv_escapes_formulas_and_skips_incomplete_rows():
    good = _fake_receipt(id=10, payout_handle="buyer@shopper-test.co", reward_amount=Decimal("4.25"))
    formula = _fake_receipt(id=11, payout_handle="=cmd|' /C calc'!A0", reward_amount=Decimal("2.00"))
    missing_recipient = _fake_receipt(id=12, payout_handle="", consumer_email="", reward_amount=Decimal("3.00"))
    zero_reward = _fake_receipt(id=13, payout_handle="ok@shopper-test.co", reward_amount=Decimal("0.00"))

    csv_text, exported, skipped, total = build_paypal_mass_pay_csv(
        [good, formula, missing_recipient, zero_reward]
    )
    assert exported == 2
    assert skipped == 2
    assert total == Decimal("6.25")
    assert "Recipient,Amount,Currency,Unique ID,Note" in csv_text
    assert "buyer@shopper-test.co,4.25,USD,spark-rcpt-10,Lime Launch Rebate" in csv_text
    assert "'=cmd|' /C calc'!A0,2.00,USD,spark-rcpt-11" in csv_text


def test_shopper_lifecycle_notifications_send_email_and_reupload_url():
    receipt = _fake_receipt()
    url = reupload_url_for_receipt(receipt)
    assert url.endswith("/c/lime-launch")

    sent_subjects: list[str] = []

    def _capture_email(*, to_email, subject, html):
        sent_subjects.append(subject)
        if "re-upload" in subject.lower():
            assert "/c/lime-launch" in html
        return True

    with (
        patch("receipts.notifications._send_shopper_email", side_effect=_capture_email),
        patch("receipts.notifications._send_shopper_sms", return_value=False),
    ):
        assert notify_receipt_submitted(receipt)["email"] is True
        assert notify_receipt_validated(receipt)["email"] is True
        assert notify_receipt_rejected(receipt)["email"] is True
        assert notify_receipt_paid(receipt)["email"] is True

    assert len(sent_subjects) == 4
    assert any("received" in s.lower() for s in sent_subjects)
    assert any("approved" in s.lower() for s in sent_subjects)
    assert any("re-upload" in s.lower() for s in sent_subjects)
    assert any("paid" in s.lower() for s in sent_subjects)


def test_demo_rebate_roi_aggregate_sql_compiles():
    qs = ConsumerReceipt.objects.filter(tenant_id=1, event_id__in=[10, 11]).annotate(
        _p=Coalesce("ocr_amount", "amount")
    )
    sql, _params = qs.query.get_compiler("default").as_sql()
    assert "receipts_consumerreceipt" in sql.lower()
    # Also verify Count/Sum filter expressions instantiate cleanly
    _exprs = (
        Count("id", filter=Q(status=ConsumerReceipt.STATUS_VALIDATED)),
        Sum("reward_amount", filter=Q(status=ConsumerReceipt.STATUS_VALIDATED, paid_at__isnull=False)),
    )
    assert len(_exprs) == 2
