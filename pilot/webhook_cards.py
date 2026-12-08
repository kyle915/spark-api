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
from typing import Any
from urllib.parse import urlparse

PROVIDER_GENERIC = "generic"
PROVIDER_SLACK = "slack"
PROVIDER_TEAMS = "teams"

_EVENT_TITLES: dict[str, str] = {
    "recap.approved": "Approved Field Recap",
    "request.created": "New Activation Request",
    "shelf.oos_detected": "Shelf Out-of-Stock Alert",
    "event.completed": "Activation Completed",
    "shift.noshow": "No-Show Backup Cascade Alert",
    "invoice.sent": "Client Invoice Sent",
    "case_drop.delivered": "Case Drop Delivery Confirmed",
    "pos.import_completed": "Retailer POS Import Completed",
    "webhook.test": "Spark Webhook Test Ping",
    "regional_alert.triggered": "Regional Field Alert",
    "regional_alert.test": "Regional Alert Test Ping",
}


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


def _extract_card_details(envelope: dict[str, Any]) -> tuple[str, str, list[tuple[str, str]]]:
    event_type = str(envelope.get("event") or "spark.event")
    brand = str(envelope.get("tenantName") or "Spark").strip() or "Spark"
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    title = _EVENT_TITLES.get(event_type, event_type.replace(".", " ").replace("_", " ").title())
    headline = f"{brand} · {title}"

    facts: list[tuple[str, str]] = []
    field_map = (
        ("storeName", "Store"),
        ("venue", "Venue"),
        ("stateCode", "State"),
        ("eventDate", "Date"),
        ("summary", "Summary"),
        ("recipientName", "Received By"),
        ("invoiceNumber", "Invoice"),
        ("totalAmount", "Total"),
        ("unitsSold", "Units Sold"),
        ("consumersSampled", "Sampled"),
        ("triggerKind", "Trigger"),
        ("observedPrice", "Observed Price"),
        ("targetMsrp", "Target MSRP"),
        ("reason", "Reason"),
    )
    for key, label in field_map:
        val = data.get(key)
        if val is None or val == "":
            continue
        facts.append((label, str(val)[:200]))

    reasons = data.get("reasons")
    if isinstance(reasons, list) and reasons:
        facts.append(("Details", "; ".join(str(r) for r in reasons[:4])[:240]))

    if not facts:
        for k, v in list(data.items())[:5]:
            if v is not None and v != "" and not isinstance(v, (dict, list)):
                facts.append((str(k), str(v)[:160]))

    fallback = headline
    if facts:
        preview = " · ".join(f"{k}: {v}" for k, v in facts[:3])
        fallback = f"{headline} — {preview}"
    return headline, fallback[:400], facts[:8]


def format_slack_block_kit(envelope: dict[str, Any]) -> dict[str, Any]:
    headline, fallback, facts = _extract_card_details(envelope)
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
    headline, fallback, facts = _extract_card_details(envelope)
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
    return {
        "type": "message",
        "text": fallback,
        "attachments": [
            {
                "contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None,
                "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard",
                    "version": "1.4",
                    "body": body,
                },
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
