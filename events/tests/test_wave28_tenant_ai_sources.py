"""Wave 28 (P0-6): Grounded ``TenantAiAnswer.sources`` unit tests.

Covers:
1. ``TenantAiSource`` and ``TenantAiAnswer.sources`` Strawberry schema fields & SDL.
2. ``_build_tenant_ai_sources`` across ``recap`` (custom & legacy), ``event``, and
   ``tenant`` scopes — including ``/store/<store_key>`` vs ``/account-map?q=...``
   fallback and ``/requests/create?venue=...`` repeat-wave links.
3. Strict internal Spark URL safety (rejecting path traversal, external/protocol-
   relative URLs, control characters, and malformed store keys / UUIDs).
4. ``client_safe=True`` brand-ambassador PII scrubbing across labels & query params.
5. ``tenant_ai_answer`` resolver attachment of ``sources`` (non-DB unit verification).
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from recaps.report_types import (
    TenantAiAnswer,
    TenantAiSource,
    _build_tenant_ai_sources,
    _is_safe_internal_spark_link,
)
from recaps.scoped_ai import ScopeBlock

RECAP_UUID = "11111111-2222-3333-4444-555555555555"
EVENT_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _relay_id(type_name: str, token: str) -> str:
    return base64.b64encode(f"{type_name}:{token}".encode()).decode("ascii")


def test_tenant_ai_source_strawberry_schema_fields_and_sdl():
    src = TenantAiSource(
        tool="recap_scope",
        label="Whole Foods Lamar",
        link=f"/recap/view-custom/{RECAP_UUID}",
    )
    assert src.tool == "recap_scope"
    assert src.label == "Whole Foods Lamar"
    assert src.link == f"/recap/view-custom/{RECAP_UUID}"

    empty_answer = TenantAiAnswer(ok=False, answer="", reason="Missing question.")
    assert empty_answer.sources == []

    populated = TenantAiAnswer(ok=True, answer="Great shift.", sources=[src])
    assert len(populated.sources) == 1
    assert populated.sources[0] == src

    schema_path = Path(__file__).resolve().parents[2] / "schema_clients.graphql"
    sdl = schema_path.read_text(encoding="utf-8")
    assert "type TenantAiSource {" in sdl
    assert "tool: String!" in sdl
    assert "label: String!" in sdl
    assert "link: String!" in sdl
    assert "sources: [TenantAiSource!]!" in sdl


def test_recap_scope_custom_with_store_key_and_repeat_wave():
    block = ScopeBlock(
        text="\n".join(
            [
                "SCOPE: single recap (custom)",
                "RECAP: Whole Foods Lamar Weekend Demo",
                "STORE: Whole Foods Lamar",
                "STATUS: approved",
            ]
        ),
        has_filed_data=True,
        kind="recap",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        block,
        RECAP_UUID,
        "",
        client_safe=True,
        store_key="s101",
    )

    assert [s.tool for s in sources] == ["recap_scope", "store_profile", "repeat_wave"]
    assert sources[0].link == f"/recap/view-custom/{RECAP_UUID}"
    assert sources[0].label == "Whole Foods Lamar Weekend Demo"
    assert sources[1].link == "/store/s101"
    assert sources[1].label == "Whole Foods Lamar"
    parsed_wave = urlsplit(sources[2].link)
    assert parsed_wave.path == "/requests/create"
    assert parse_qs(parsed_wave.query)["venue"] == ["Whole Foods Lamar"]


def test_recap_scope_legacy_without_store_key_falls_back_to_account_map():
    block = ScopeBlock(
        text="\n".join(
            [
                "SCOPE: single recap (legacy)",
                "RECAP: Sprouts South Congress Recap",
                "STORE: Sprouts #214 & Market",
            ]
        ),
        has_filed_data=True,
        kind="recap",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        block,
        _relay_id("Recap", RECAP_UUID),
        "",
        client_safe=True,
    )

    assert [s.tool for s in sources] == ["recap_scope", "account_map", "repeat_wave"]
    assert sources[0].link == f"/recap/view/{RECAP_UUID}"
    parsed_map = urlsplit(sources[1].link)
    assert parsed_map.path == "/account-map"
    assert parse_qs(parsed_map.query)["q"] == ["Sprouts #214 & Market"]
    parsed_wave = urlsplit(sources[2].link)
    assert parsed_wave.path == "/requests/create"
    assert parse_qs(parsed_wave.query)["venue"] == ["Sprouts #214 & Market"]


def test_recap_scope_without_store_metadata_omits_store_and_wave_links():
    block = ScopeBlock(
        text="SCOPE: single recap (custom)\nRECAP: Untitled Shift\nSTORED KPIs:\n- total_engagements: 14",
        has_filed_data=True,
        kind="recap",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        block,
        RECAP_UUID,
        "",
        client_safe=True,
    )
    assert len(sources) == 1
    assert sources[0].tool == "recap_scope"
    assert sources[0].link == f"/recap/view-custom/{RECAP_UUID}"


def test_event_scope_generates_event_store_and_repeat_wave_links():
    block = ScopeBlock(
        text="\n".join(
            [
                "SCOPE: single event",
                "EVENT: Central Market Westgate Saturday Tasting",
                "DATE: 2026-12-12",
                "---",
                "SCOPE: single recap (custom)",
                "STORE: Central Market Westgate",
            ]
        ),
        has_filed_data=True,
        kind="event",
    )
    with_key = _build_tenant_ai_sources(
        "event",
        block,
        "",
        _relay_id("Event", EVENT_UUID),
        client_safe=True,
        store_key="e409",
    )
    assert [s.tool for s in with_key] == ["event_scope", "store_profile", "repeat_wave"]
    assert with_key[0].link == f"/event/view/{EVENT_UUID}"
    assert with_key[0].label == "Central Market Westgate Saturday Tasting"
    assert with_key[1].link == "/store/e409"
    assert with_key[1].label == "Central Market Westgate"
    assert parse_qs(urlsplit(with_key[2].link).query)["venue"] == [
        "Central Market Westgate"
    ]

    without_key = _build_tenant_ai_sources(
        "event",
        block,
        "",
        EVENT_UUID,
        client_safe=True,
    )
    assert [s.tool for s in without_key] == [
        "event_scope",
        "account_map",
        "repeat_wave",
    ]
    assert parse_qs(urlsplit(without_key[1].link).query)["q"] == [
        "Central Market Westgate"
    ]


def test_tenant_scope_returns_performance_and_recommended_actions_links():
    sources = _build_tenant_ai_sources(
        "tenant",
        "CLIENT OVERVIEW: Torch Beverage",
        "",
        "",
        client_safe=True,
    )
    assert [(s.label, s.link) for s in sources] == [
        ("Program performance", "/client-dashboard#performance"),
        ("Recommended actions", "/client-dashboard#recommended-actions"),
    ]


def test_url_safety_blocks_traversal_external_and_script_injection():
    assert _is_safe_internal_spark_link("/client-dashboard#performance") is True
    assert _is_safe_internal_spark_link("/store/s101") is True
    assert _is_safe_internal_spark_link("//evil.example/phish") is False
    assert _is_safe_internal_spark_link("/\\evil.example") is False
    assert _is_safe_internal_spark_link("javascript:alert(1)") is False
    assert _is_safe_internal_spark_link("https://evil.example/store/s101") is False
    assert _is_safe_internal_spark_link("/store/s101\r\nSet-Cookie: a=1") is False
    assert _is_safe_internal_spark_link("/recap/view/../../etc/passwd") is False

    hostile_block = SimpleNamespace(
        text="SCOPE: single recap (custom)\nSTORE: Total Wine #402",
        uuid="../../etc/passwd",
        store_key="../admin?x=1",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        hostile_block,
        "javascript:alert(1)",
        "",
        client_safe=True,
    )
    # Invalid UUID and invalid store_key are rejected; safe Account Map & Repeat Wave survive.
    assert all(_is_safe_internal_spark_link(s.link) for s in sources)
    assert all("etc/passwd" not in s.link for s in sources)
    assert all("javascript:" not in s.link.lower() for s in sources)
    assert [s.tool for s in sources] == ["account_map", "repeat_wave"]


def test_client_safe_scrubs_ba_pii_from_labels_and_query_params():
    block = ScopeBlock(
        text="\n".join(
            [
                "SCOPE: single recap (custom)",
                "RECAP: Whole Foods #104 - Jordan Rivera (jordan@ba.test, 512-555-0199)",
                "STORE: Whole Foods #104 - BA: Jordan Rivera",
                "BA: Jordan Rivera",
            ]
        ),
        has_filed_data=True,
        kind="recap",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        block,
        RECAP_UUID,
        "",
        client_safe=True,
        ba_names=["Jordan Rivera"],
    )
    assert len(sources) == 3
    for src in sources:
        combined = f"{src.label} {src.link}".lower()
        assert "jordan" not in combined
        assert "rivera" not in combined
        assert "jordan@ba.test" not in combined
        assert "512-555-0199" not in combined
    assert sources[0].label == "Whole Foods #104"
    assert sources[1].label == "Whole Foods #104"
    assert parse_qs(urlsplit(sources[1].link).query)["q"] == ["Whole Foods #104"]
    assert parse_qs(urlsplit(sources[2].link).query)["venue"] == ["Whole Foods #104"]

    # When a store field is purely a BA name, client_safe omits empty store/wave links.
    ba_only_block = ScopeBlock(
        text="SCOPE: single recap (custom)\nRECAP: Jordan Rivera\nSTORE: Jordan Rivera\nBA: Jordan Rivera",
        has_filed_data=True,
        kind="recap",
    )
    ba_only_sources = _build_tenant_ai_sources(
        "recap",
        ba_only_block,
        RECAP_UUID,
        "",
        client_safe=True,
        ba_names=["Jordan Rivera"],
    )
    assert len(ba_only_sources) == 1
    assert ba_only_sources[0].label == "Filed recap"
    assert ba_only_sources[0].link == f"/recap/view-custom/{RECAP_UUID}"


def test_client_safe_preserves_legitimate_store_names_like_sams_club():
    block = ScopeBlock(
        text="SCOPE: single recap (custom)\nRECAP: Sam's Club #402 Demo\nSTORE: Sam's Club #402\nBA: Sam Taylor",
        has_filed_data=True,
        kind="recap",
    )
    sources = _build_tenant_ai_sources(
        "recap",
        block,
        RECAP_UUID,
        "",
        client_safe=True,
        ba_names=["Sam Taylor"],
    )
    assert sources[1].label == "Sam's Club #402"
    assert parse_qs(urlsplit(sources[1].link).query)["q"] == ["Sam's Club #402"]


def test_tenant_ai_answer_resolver_attaches_grounded_sources():
    from recaps.report_types import CampaignReportQueries

    recap_block = ScopeBlock(
        text="SCOPE: single recap (custom)\nRECAP: Whole Foods Lamar\nSTORE: Whole Foods Lamar\nSTORED KPIs:\n- total_engagements: 40",
        has_filed_data=True,
        kind="recap",
    )

    async def _run():
        resolver = CampaignReportQueries()
        with (
            patch(
                "recaps.report_types._CampaignReportService.resolve_target_tenant_id",
                new=AsyncMock(return_value=42),
            ),
            patch(
                "recaps.report_types._CampaignReportService.is_staff_caller",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "recaps.report_types.build_recap_scope",
                return_value=recap_block,
            ),
            patch(
                "recaps.report_types._resolve_recap_source_meta",
                return_value={
                    "record_uuid": RECAP_UUID,
                    "is_custom": True,
                    "store_key": "s101",
                    "store_name": "Whole Foods Lamar",
                    "ba_names": ["Jordan Rivera"],
                },
            ),
            patch(
                "recaps.report_types.generate_structured_answer",
                return_value=("40 consumers engaged with strong trial.", None),
            ),
        ):
            return await resolver.tenant_ai_answer(
                info=SimpleNamespace(context=SimpleNamespace(request=None)),
                tenant_id="42",
                question="How did this recap perform?",
                recap_id=RECAP_UUID,
            )

    answer = asyncio.run(_run())
    assert answer.ok is True
    assert answer.answer == "40 consumers engaged with strong trial."
    assert [(s.tool, s.link) for s in answer.sources] == [
        ("recap_scope", f"/recap/view-custom/{RECAP_UUID}"),
        ("store_profile", "/store/s101"),
        ("repeat_wave", "/requests/create?venue=Whole+Foods+Lamar"),
    ]
