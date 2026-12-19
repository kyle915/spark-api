"""Unit tests for generic workspace preview helpers & tenant-configured market rosters."""

from __future__ import annotations

from types import SimpleNamespace

from events.field_marketing import _configured_market_tuples, _market_tuples
from tenants.workspace_preview import (
    PREVIEW_DOMAIN,
    PREVIEW_NOTE_PREFIX,
    preview_seeder_email,
)


def test_preview_seeder_email_is_deterministic_and_scoped():
    email = preview_seeder_email("Acme Beverage Co.")
    assert email.endswith(f"@{PREVIEW_DOMAIN}")
    assert "acme-beverage-co" in email
    assert PREVIEW_NOTE_PREFIX == "[spark-preview]"


def test_configured_market_tuples_reads_tenant_checkin_markets():
    tenant = SimpleNamespace(
        slug="acme-drinks",
        request_url_name="acme-drinks",
        checkin_markets=[
            "plain-string-ignored",
            {
                "key": "pacific_nw",
                "label": "Pacific NW",
                "managerName": "Alex Rivera",
                "managerEmail": "alex@acmedrinks.example",
                "managerPhone": "503-555-0100",
            },
            {
                "label": "Mountain West",
                "manager": "Taylor Kim",
            },
        ],
    )
    rows = _configured_market_tuples(tenant)
    assert rows == (
        (
            "pacific-nw",
            "Pacific NW",
            "Alex Rivera",
            "alex@acmedrinks.example",
            "503-555-0100",
        ),
        ("mountain-west", "Mountain West", "Taylor Kim", "", ""),
    )
    # _market_tuples prefers tenant config over any hardcoded brand list.
    assert _market_tuples(tenant) == rows


def test_configured_market_tuples_falls_back_cleanly_for_string_lists():
    rab = SimpleNamespace(
        slug="real-american-beer",
        request_url_name="real-american-beer",
        checkin_markets=["Midwest", "Southeast", "Texas", "Southwest"],
    )
    assert _configured_market_tuples(rab) is None
    rab_keys = [row[0] for row in _market_tuples(rab)]
    assert rab_keys == ["midwest", "southeast", "texas", "southwest"]
