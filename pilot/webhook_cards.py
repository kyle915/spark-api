"""Native Slack Block Kit & Microsoft Teams Adaptive Card formatters for
Spark Outbound Webhooks and Regional Manager Alerts (zero DB migrations).

Wire format is detected automatically from the destination URL host:
  - ``hooks.slack.com`` / ``hooks.slack-gov.com`` -> Slack Block Kit
  - ``*.webhook.office.com`` / ``*.logic.azure.com`` / ``*.powerplatform.com``
    -> Microsoft Teams Adaptive Card
  - Anything else -> canonical Spark JSON envelope (unchanged)

Delivery logs keep storing the canonical Spark JSON envelope so replay
(``replay_webhook_delivery``) and HMAC verification remain intact.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from urllib.parse import quote, urlparse

from django.conf import settings

PROVIDER_GENERIC = "generic"
PROVIDER_SLACK = "slack"
PROVIDER_TEAMS = "teams"

_DEFAULT_CLIENT_PORTAL_URL = "https://client.igniteproductions.co"
_DEFAULT_ADMIN_PORTAL_URL = "https://admin.igniteproductions.co"
_NUMERIC_MONEY_RE = re.compile(r"^-?\$?\s*-?\d+(?:,\d{3})*(?:\.\d+)?$")

_EVENT_TITLES: dict[str, str] = {
    "recap.approved": "Approved Field Recap",
    "request.created": "New Activation Request",
    "shelf.oos_detected": "Shelf Out-of-Stock Alert",
    "event.completed": "Activation Completed",
    "shift.noshow": "No-Show Backup Cascade Alert",
    "invoice.sent": "Client Invoice Sent",
    "case_drop.delivered": "Case Drop Delivery Confirmed",
    "pos.import_completed": "Retailer POS Import Completed",
    "buyer.inquiry_received": "Buyer Inquiry Received",
    "inventory.low_stock_72h": "72-Hour Pre-Shift Low-Stock Alert",
    "staffing.request_created": "Ignite Staffing Request Submitted",
    "rebate.budget_threshold": "Rebate Campaign Budget Alert",
    "recap.client_feedback": "Client Recap Feedback Posted",
    "brand_kit.proposal_submitted": "Brand Kit Update Proposal",
    "webhook.test": "Spark Webhook Test Ping",
    "regional_alert.triggered": "Regional Field Alert",
    "regional_alert.test": "Regional Alert Test Ping",
}


def _public_portal_base(setting_name: str, default: str) -> str:
    raw = str(getattr(settings, setting_name, "") or "").strip().rstrip("/")
    if not raw.startswith("https://"):
        return default
    host = (urlparse(raw).hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1") or host.endswith((".local", ".internal")):
        return default
    return raw


def _client_portal_base() -> str:
    return _public_portal_base("CLIENT_PORTAL_URL", _DEFAULT_CLIENT_PORTAL_URL)


def _admin_portal_base() -> str:
    return _public_portal_base("ADMIN_FRONTEND_URL", _DEFAULT_ADMIN_PORTAL_URL)


def _format_money_value(val: Any) -> str:
    """Format numeric totals cleanly as ``$X,XXX.XX``; keep non-numeric strings as-is."""
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, (int, float, Decimal)):
        try:
            dec = Decimal(str(val))
            if not dec.is_finite():
                return ""
            q = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            return f"-${abs(q):,.2f}" if q < 0 else f"${q:,.2f}"
        except (InvalidOperation, ValueError):
            return str(val)[:200]
    raw = str(val).strip()
    if not raw:
        return ""
    if _NUMERIC_MONEY_RE.fullmatch(raw):
        cleaned = raw.replace("$", "").replace(",", "").replace(" ", "")
        try:
            dec = Decimal(cleaned)
            if dec.is_finite():
                q = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                return f"-${abs(q):,.2f}" if q < 0 else f"${q:,.2f}"
        except (InvalidOperation, ValueError):
            pass
    return raw[:200]


def _sanitize_action_url(raw: Any) -> str | None:
    if not raw:
        return None
    url = str(raw).strip()
    if not url or len(url) > 1000:
        return None
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("https", "http") or not parsed.netloc:
        return None
    return url


def _resolve_action_link(event_type: str, data: dict[str, Any]) -> tuple[str | None, str]:
    """Return ``(url, button_label)`` from explicit ``actionUrl``/``url`` or canonical deep link."""
    explicit_label = str(data.get("actionLabel") or "").strip()[:75]
    explicit_url = _sanitize_action_url(data.get("actionUrl") or data.get("url"))
    if explicit_url:
        return explicit_url, explicit_label or "Open in Spark"

    client_base = _client_portal_base()
    admin_base = _admin_portal_base()

    recap_uuid = str(data.get("recapUuid") or "").strip()
    if recap_uuid:
        return (
            f"{client_base}/recap/view-custom/{quote(recap_uuid, safe='')}",
            explicit_label or "View Recap",
        )

    store_key = str(data.get("storeKey") or "").strip()
    if store_key:
        return (
            f"{client_base}/store/{quote(store_key, safe='')}",
            explicit_label or "View Store",
        )

    invoice_uuid = str(data.get("invoiceUuid") or "").strip()
    if invoice_uuid or event_type == "invoice.sent":
        return f"{client_base}/billing", explicit_label or "View Billing"

    event_links: dict[str, tuple[str, str]] = {
        "buyer.inquiry_received": (f"{client_base}/", "Open Dashboard"),
        "staffing.request_created": (f"{admin_base}/staffing", "Review Staffing Request"),
        "inventory.low_stock_72h": (f"{client_base}/today", "Open Today View"),
        "shift.noshow": (f"{admin_base}/today", "Open Today View"),
        "brand_kit.proposal_submitted": (f"{admin_base}/brand-kit", "Review Brand Kit"),
        "rebate.budget_threshold": (f"{client_base}/rebates", "View Rebates"),
        "recap.client_feedback": (f"{client_base}/recaps", "View Recaps"),
        "pos.import_completed": (f"{client_base}/pos", "View POS Data"),
        "request.created": (f"{client_base}/requests", "View Requests"),
        "case_drop.delivered": (f"{client_base}/", "Open in Spark"),
        "recap.approved": (f"{client_base}/", "Open in Spark"),
        "event.completed": (f"{client_base}/", "Open in Spark"),
        "shelf.oos_detected": (f"{client_base}/", "Open in Spark"),
        "regional_alert.triggered": (f"{client_base}/", "Open in Spark"),
    }
    matched = event_links.get(event_type)
    if matched:
        return matched[0], explicit_label or matched[1]
    return None, ""


def detect_webhook_provider(url: str | None) -> str:
    """Detect native chat card provider from a webhook URL."""
    raw = (url or "").strip()
    if not raw:
        return PROVIDER_GENERIC
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return PROVIDER_GENERIC
    if not host:
        return PROVIDER_GENERIC
    if host == "hooks.slack.com" or host == "hooks.slack-gov.com" or host.endswith(".slack.com"):
        return PROVIDER_SLACK
    if (
        host.endswith(".webhook.office.com")
        or host.endswith(".logic.azure.com")
        or host.endswith(".powerplatform.com")
        or host == "outlook.office.com"
    ):
        return PROVIDER_TEAMS
    return PROVIDER_GENERIC


def _extract_card_details(
    envelope: dict[str, Any],
) -> tuple[str, str, list[tuple[str, str]], str | None, str]:
    event_type = str(envelope.get("event") or "spark.event")
    brand = str(envelope.get("tenantName") or "Spark").strip() or "Spark"
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    title = _EVENT_TITLES.get(
        event_type, event_type.replace(".", " ").replace("_", " ").title()
    )
    headline = f"{brand} · {title}"

    facts: list[tuple[str, str]] = []
    field_map = (
        ("storeName", "Store"),
        ("venue", "Venue"),
        ("retailerBanner", "Retailer"),
        ("retailer", "Retailer"),
        ("stateCode", "State"),
        ("eventDate", "Date"),
        ("title", "Title"),
        ("buyerName", "Buyer"),
        ("company", "Company"),
        ("intentLabel", "Intent"),
        ("campaignName", "Campaign"),
        ("summary", "Summary"),
        ("recipientName", "Received By"),
        ("invoiceNumber", "Invoice"),
        ("requestedShiftCount", "Shifts"),
        ("unitsSold", "Units Sold"),
        ("consumersSampled", "Sampled"),
        ("triggerKind", "Trigger"),
        ("observedPrice", "Observed Price"),
        ("targetMsrp", "Target MSRP"),
        ("reason", "Reason"),
    )
    seen_labels: set[str] = set()
    for key, label in field_map:
        if label in seen_labels:
            continue
        val = data.get(key)
        if val is None or val == "":
            continue
        facts.append((label, str(val)[:200]))
        seen_labels.add(label)

    # Accept both "totalAmount" and "total", formatting numeric totals as $X,XXX.XX.
    raw_total = (
        data.get("totalAmount")
        if data.get("totalAmount") not in (None, "")
        else data.get("total")
    )
    formatted_total = _format_money_value(raw_total)
    if formatted_total:
        facts.append(("Total", formatted_total))

    reasons = data.get("reasons")
    if isinstance(reasons, list) and reasons:
        facts.append(("Details", "; ".join(str(r) for r in reasons[:4])[:240]))

    if not facts:
        for k, v in list(data.items())[:8]:
            if k in ("actionUrl", "url", "actionLabel"):
                continue
            if v is not None and v != "" and not isinstance(v, (dict, list)):
                facts.append((str(k), str(v)[:160]))
            if len(facts) >= 5:
                break

    action_url, action_label = _resolve_action_link(event_type, data)

    fallback = headline
    if facts:
        preview = " · ".join(f"{k}: {v}" for k, v in facts[:3])
        fallback = f"{headline} — {preview}"
    return headline, fallback[:400], facts[:8], action_url, action_label


def format_slack_block_kit(envelope: dict[str, Any]) -> dict[str, Any]:
    headline, fallback, facts, action_url, action_label = _extract_card_details(envelope)
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": headline[:150], "emoji": True},
        }
    ]
    if facts:
        blocks.append(
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*{label}:*\n{val}"}
                    for label, val in facts[:8]
                ],
            }
        )
    if action_url:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {
                            "type": "plain_text",
                            "text": (action_label or "Open in Spark")[:75],
                            "emoji": True,
                        },
                        "url": action_url,
                        "action_id": "spark_open_url",
                    }
                ],
            }
        )
    event_type = str(envelope.get("event") or "")
    blocks.append(
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": f"Spark by Ignite · `{event_type}`"}
            ],
        }
    )
    return {"text": fallback, "blocks": blocks}


def format_teams_adaptive_card(envelope: dict[str, Any]) -> dict[str, Any]:
    headline, fallback, facts, action_url, action_label = _extract_card_details(envelope)
    body: list[dict[str, Any]] = [
        {
            "type": "TextBlock",
            "size": "Medium",
            "weight": "Bolder",
            "text": headline[:180],
            "wrap": True,
        }
    ]
    if facts:
        body.append(
            {
                "type": "FactSet",
                "facts": [{"title": label, "value": val} for label, val in facts[:8]],
            }
        )
    event_type = str(envelope.get("event") or "")
    body.append(
        {
            "type": "TextBlock",
            "size": "Small",
            "isSubtle": True,
            "text": f"Spark by Ignite · {event_type}",
            "wrap": True,
        }
    )
    card_content: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": "1.4",
        "body": body,
    }
    if action_url:
        card_content["actions"] = [
            {
                "type": "Action.OpenUrl",
                "title": (action_label or "Open in Spark")[:75],
                "url": action_url,
            }
        ]
    return {
        "type": "message",
        "text": fallback,
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": card_content,
            }
        ],
    }


def format_wire_payload(url: str | None, envelope: dict[str, Any]) -> bytes:
    """Serialize ``envelope`` into wire JSON bytes (Slack, Teams, or raw Spark)."""
    provider = detect_webhook_provider(url)
    if provider == PROVIDER_SLACK:
        wire_obj = format_slack_block_kit(envelope)
    elif provider == PROVIDER_TEAMS:
        wire_obj = format_teams_adaptive_card(envelope)
    else:
        wire_obj = envelope
    return json.dumps(wire_obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
