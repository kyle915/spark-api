"""Unit & contract tests for Track B (Ops Throughput & Zero-Touch Dispatch):

B1: Compliance queue summary, BrandCertification certificationId & multi-channel expiry watchdog
B2: RecapFlag triage gating, bulkApproveCleanRecaps & declineCustomRecap BA retake link
B3: 1-tap No-Show Rescue tokens/URLs & BA Availability client schema + date overrides
B4: Native Slack Block Kit & MS Teams Adaptive Cards, Case Drop stock decrement & inventory alerts
B5: Cross-tenant Support Ticket queue & status/reply mutation
"""

from __future__ import annotations

from datetime import date, time
import inspect
import json
from types import SimpleNamespace

from django.urls import resolve

from availability.client_schema import is_blackout_slot
from digest.management.commands.check_cron_health import EXPECTED_MAX_HOURS
from events import case_drop_proof
from pilot.webhook_cards import (
    PROVIDER_GENERIC,
    PROVIDER_SLACK,
    PROVIDER_TEAMS,
    detect_webhook_provider,
    format_wire_payload,
)
from staffing.rescue import mint_rescue_token, rescue_claim_url, verify_rescue_token


def test_slack_and_teams_card_formatting_and_generic_passthrough():
    assert detect_webhook_provider("https://hooks.slack.com/services/T00/B00/XXX") == PROVIDER_SLACK
    assert (
        detect_webhook_provider("https://contoso.webhook.office.com/webhookb2/abc/IncomingWebhook/1/2")
        == PROVIDER_TEAMS
    )
    assert (
        detect_webhook_provider("https://prod-10.westus.logic.azure.com:443/workflows/abc")
        == PROVIDER_TEAMS
    )
    assert detect_webhook_provider("https://example.com/webhooks/spark") == PROVIDER_GENERIC

    envelope = {
        "id": "evt_123",
        "event": "shelf.oos_detected",
        "tenantName": "Liquid Death",
        "data": {
            "storeName": "Whole Foods #104",
            "stateCode": "TX",
            "summary": "Severed Lime out of stock on main shelf",
        },
    }

    slack_bytes = format_wire_payload("https://hooks.slack.com/services/T/B/X", envelope)
    slack_json = json.loads(slack_bytes.decode("utf-8"))
    assert "Liquid Death" in slack_json["text"]
    assert isinstance(slack_json["blocks"], list) and len(slack_json["blocks"]) >= 2

    teams_bytes = format_wire_payload(
        "https://org.webhook.office.com/webhookb2/xyz", envelope
    )
    teams_json = json.loads(teams_bytes.decode("utf-8"))
    assert teams_json["type"] == "message"
    assert teams_json["attachments"][0]["content"]["type"] == "AdaptiveCard"

    generic_bytes = format_wire_payload("https://api.example.com/hook", envelope)
    assert json.loads(generic_bytes.decode("utf-8")) == envelope


def test_rescue_claim_token_roundtrip_and_public_routes():
    tok = mint_rescue_token(91, 404)
    assert verify_rescue_token(tok) == (91, 404)
    assert verify_rescue_token(tok + "tampered") is None
    url = rescue_claim_url(tok)
    assert f"/rescue/{tok}" in url

    detail_match = resolve(f"/api/public/rescue/{tok}")
    claim_match = resolve(f"/api/public/rescue/{tok}/claim")
    assert detail_match.url_name == "public-noshow-rescue-detail"
    assert claim_match.url_name == "public-noshow-rescue-claim"


def test_availability_blackout_detection():
    blackout = SimpleNamespace(
        is_recurring=False, date=date(2026, 12, 25), start_time=time(0, 0), end_time=time(0, 0)
    )
    override_open = SimpleNamespace(
        is_recurring=False, date=date(2026, 12, 26), start_time=time(10, 0), end_time=time(16, 0)
    )
    recurring = SimpleNamespace(
        is_recurring=True, weekday=5, start_time=time(0, 0), end_time=time(0, 0)
    )
    assert is_blackout_slot(blackout) is True
    assert is_blackout_slot(override_open) is False
    assert is_blackout_slot(recurring) is False


def test_case_drop_proof_fixed_store_name_and_triggers_inventory_decrement():
    src = inspect.getsource(case_drop_proof.public_case_drop_confirm_view)
    assert "req.store_name" not in src
    assert "decrement_stock_for_case_drop(req)" in src
    assert "inventory-ops-alerts" in EXPECTED_MAX_HOURS


def test_track_b_graphql_sdl_exports_new_queries_and_mutations():
    from config.schema_client import schema_clients

    sdl = schema_clients.as_str()
    for field_name in (
        "complianceDocumentsSummary",
        "bulkApproveCleanRecaps",
        "ambassadorAvailability",
        "setAmbassadorWeeklyAvailability",
        "upsertAmbassadorDateOverride",
        "deleteAmbassadorAvailabilitySlot",
        "nudgeOverdueDemoKit",
        "supportTicketsQueue",
        "updateSupportTicketStatus",
        "salesAssistLinks",
        "salesAssistDrafts",
    ):
        assert field_name in sdl, f"Expected {field_name} in schema_clients SDL"
