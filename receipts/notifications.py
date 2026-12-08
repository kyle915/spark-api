"""Shopper lifecycle notifications (Email + SMS) & PayPal Mass Pay CSV export
for Consumer Rebate campaigns.

All shopper comms are strictly fail-open (never block public uploads, review
mutations, or batch payouts) and honor outbound suppression / SMS opt-outs.
"""

from __future__ import annotations

import csv
from decimal import Decimal
import html as html_lib
import io
import logging
from typing import Iterable

from django.conf import settings

from receipts.models import ConsumerReceipt
from receipts.tokens import make_event_receipt_token

logger = logging.getLogger(__name__)

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_cell(value: str) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ").strip()
    if text and text[0] in _FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _client_frontend_base() -> str:
    return (
        getattr(settings, "CLIENT_FRONTEND_URL", None)
        or "https://client.igniteproductions.co"
    ).rstrip("/")


def reupload_url_for_receipt(receipt: ConsumerReceipt) -> str:
    base = _client_frontend_base()
    if receipt.campaign_id and getattr(receipt, "campaign", None) and receipt.campaign.slug:
        return f"{base}/c/{receipt.campaign.slug}"
    if receipt.event_id:
        try:
            tok = make_event_receipt_token(receipt.event_id)
            return f"{base}/receipt-upload/{tok}"
        except Exception:  # noqa: BLE001
            pass
    return base


def _brand_label(receipt: ConsumerReceipt) -> str:
    if receipt.campaign_id and getattr(receipt, "campaign", None) and receipt.campaign.name:
        return receipt.campaign.name
    if getattr(receipt, "tenant", None) and receipt.tenant.name:
        return receipt.tenant.name
    return "Spark Rebates"


def _reward_str(receipt: ConsumerReceipt) -> str:
    amt = receipt.reward_amount
    if amt is None and receipt.campaign_id and getattr(receipt, "campaign", None):
        amt = receipt.campaign.reward_amount
    if amt is None:
        return ""
    try:
        dec = Decimal(str(amt))
        if dec > 0:
            return f"${dec:.2f}"
    except Exception:  # noqa: BLE001
        pass
    return ""


def _send_shopper_email(*, to_email: str, subject: str, html: str) -> bool:
    clean = (to_email or "").strip()
    if not clean or "@" not in clean:
        return False
    try:
        from utils.mailer import Envelope, Mailer

        class _ShopperMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(subject=subject, html=html, to_emails=[clean])

        return bool(_ShopperMailer().send())
    except Exception:  # noqa: BLE001
        logger.warning("shopper email skipped subject=%r", subject, exc_info=True)
        return False


def _send_shopper_sms(*, to_phone: str, body: str) -> bool:
    clean = (to_phone or "").strip()
    if not clean:
        return False
    try:
        from ambassadors.shift_sms import (
            normalize_us_phone,
            quo_says_opted_out,
            send_quo_sms,
            sms_configured,
        )
        from utils.outbound import block_if_suppressed

        if not sms_configured():
            return False
        e164 = normalize_us_phone(clean)
        if not e164:
            return False
        if block_if_suppressed("sms", "consumer-receipt"):
            return False
        try:
            if quo_says_opted_out(e164):
                return False
        except Exception:  # noqa: BLE001
            return False
        full_body = f"{body.strip()} Reply STOP to opt out."
        send_quo_sms(to=e164, body=full_body)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("shopper sms skipped", exc_info=True)
        return False


def notify_receipt_submitted(receipt: ConsumerReceipt) -> dict[str, bool]:
    """Confirm receipt upload to shopper via email and/or SMS (fail-open)."""
    brand = _brand_label(receipt)
    greeting = f"Hi {receipt.consumer_name}," if receipt.consumer_name else "Hi there,"
    reward = _reward_str(receipt)
    reward_clause = f" for your {reward} rebate" if reward else ""

    email_sent = _send_shopper_email(
        to_email=receipt.consumer_email or "",
        subject=f"We received your {brand} receipt!",
        html=(
            f"<p>{html_lib.escape(greeting)}</p>"
            f"<p>Thanks for uploading your receipt{html_lib.escape(reward_clause)} "
            f"with <strong>{html_lib.escape(brand)}</strong>.</p>"
            f"<p>Our team is reviewing your receipt now — we'll notify you as soon as "
            f"it's approved and your payout is on the way.</p>"
        ),
    )
    sms_sent = _send_shopper_sms(
        to_phone=receipt.consumer_phone or "",
        body=(
            f"{brand}: We received your receipt{reward_clause}! "
            f"We'll text you once it's verified."
        ),
    )
    return {"email": email_sent, "sms": sms_sent}


def notify_receipt_validated(receipt: ConsumerReceipt) -> dict[str, bool]:
    """Notify shopper their receipt was approved and reward is queued."""
    brand = _brand_label(receipt)
    greeting = f"Hi {receipt.consumer_name}," if receipt.consumer_name else "Hi there,"
    reward = _reward_str(receipt) or "your"
    method = (receipt.payout_method or "paypal").capitalize()
    handle = (receipt.payout_handle or receipt.consumer_email or "").strip()
    dest = f" to {handle} ({method})" if handle else f" via {method}"

    email_sent = _send_shopper_email(
        to_email=receipt.consumer_email or "",
        subject=f"Approved! Your {brand} rebate ({reward}) is on the way",
        html=(
            f"<p>{html_lib.escape(greeting)}</p>"
            f"<p>Great news — your <strong>{html_lib.escape(brand)}</strong> receipt "
            f"has been approved! Your <strong>{html_lib.escape(reward)}</strong> reward "
            f"is queued for payout{html_lib.escape(dest)}.</p>"
            f"<p>You'll receive a confirmation as soon as the transfer is sent.</p>"
        ),
    )
    sms_sent = _send_shopper_sms(
        to_phone=receipt.consumer_phone or "",
        body=f"{brand}: Receipt approved! Your {reward} reward is queued for payout{dest}.",
    )
    return {"email": email_sent, "sms": sms_sent}


def notify_receipt_rejected(receipt: ConsumerReceipt) -> dict[str, bool]:
    """Notify shopper why receipt wasn't approved + 1-tap re-upload link."""
    brand = _brand_label(receipt)
    greeting = f"Hi {receipt.consumer_name}," if receipt.consumer_name else "Hi there,"
    reason = (
        (receipt.review_note or "").strip()
        or "We couldn't clearly read the eligible product, store, or date on the photo."
    )
    reupload = reupload_url_for_receipt(receipt)

    email_sent = _send_shopper_email(
        to_email=receipt.consumer_email or "",
        subject=f"Action needed: re-upload your {brand} receipt",
        html=(
            f"<p>{html_lib.escape(greeting)}</p>"
            f"<p>We couldn't approve your recent <strong>{html_lib.escape(brand)}</strong> "
            f"receipt submission:</p>"
            f"<blockquote style='border-left:3px solid #ccc;padding-left:10px;'>"
            f"{html_lib.escape(reason)}</blockquote>"
            f"<p>Snap a clear photo showing the full receipt (store name, date, and eligible item) "
            f"and re-submit here:<br/>"
            f"<a href='{html_lib.escape(reupload)}'>{html_lib.escape(reupload)}</a></p>"
        ),
    )
    sms_sent = _send_shopper_sms(
        to_phone=receipt.consumer_phone or "",
        body=f"{brand}: We couldn't approve your receipt ({reason[:90]}). Re-upload a clearer photo: {reupload}",
    )
    return {"email": email_sent, "sms": sms_sent}


def notify_receipt_paid(receipt: ConsumerReceipt) -> dict[str, bool]:
    """Confirm rebate payout was sent to the shopper."""
    brand = _brand_label(receipt)
    greeting = f"Hi {receipt.consumer_name}," if receipt.consumer_name else "Hi there,"
    reward = _reward_str(receipt) or "your"
    method = (receipt.payout_method or "paypal").capitalize()
    handle = (receipt.payout_handle or receipt.consumer_email or "").strip()
    dest = f" to {handle} ({method})" if handle else f" via {method}"

    email_sent = _send_shopper_email(
        to_email=receipt.consumer_email or "",
        subject=f"Paid! Your {reward} {brand} rebate has been sent",
        html=(
            f"<p>{html_lib.escape(greeting)}</p>"
            f"<p>Your <strong>{html_lib.escape(reward)}</strong> rebate from "
            f"<strong>{html_lib.escape(brand)}</strong> has been sent{html_lib.escape(dest)}.</p>"
            f"<p>Thanks for trying {html_lib.escape(brand)}!</p>"
        ),
    )
    sms_sent = _send_shopper_sms(
        to_phone=receipt.consumer_phone or "",
        body=f"{brand}: Your {reward} rebate has been sent{dest}! Thanks for trying us.",
    )
    return {"email": email_sent, "sms": sms_sent}


def build_paypal_mass_pay_csv(
    receipts: Iterable[ConsumerReceipt],
) -> tuple[str, int, int, Decimal]:
    """Generate a PayPal Mass Pay / Payouts batch CSV for validated unpaid receipts.

    Columns: ``Recipient,Amount,Currency,Unique ID,Note``
    Returns ``(csv_text, exported_count, skipped_count, total_amount)``.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Recipient", "Amount", "Currency", "Unique ID", "Note"])

    exported = 0
    skipped = 0
    total = Decimal("0.00")

    for r in receipts:
        recipient = (r.payout_handle or r.consumer_email or "").strip()
        amt = r.reward_amount
        if amt is None and r.campaign_id and getattr(r, "campaign", None):
            amt = r.campaign.reward_amount
        try:
            dec = Decimal(str(amt or 0)).quantize(Decimal("0.01"))
        except Exception:  # noqa: BLE001
            dec = Decimal("0.00")

        if not recipient or dec <= Decimal("0.00"):
            skipped += 1
            continue

        note = ""
        if r.campaign_id and getattr(r, "campaign", None):
            note = (r.campaign.payout_note or r.campaign.name or "").strip()
        if not note:
            note = f"{getattr(getattr(r, 'tenant', None), 'name', 'Spark')} Rebate"

        writer.writerow(
            [
                _safe_csv_cell(recipient),
                f"{dec:.2f}",
                "USD",
                f"spark-rcpt-{r.id}",
                _safe_csv_cell(note[:200]),
            ]
        )
        exported += 1
        total += dec

    return buf.getvalue(), exported, skipped, total
