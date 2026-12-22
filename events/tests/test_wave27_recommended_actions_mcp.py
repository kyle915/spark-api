"""Wave 27 (Item 3a): ``get_recommended_next_actions`` MCP & Ask Spark tests.

Covers:
1. Tool registration in ``spark_mcp.tools.TOOLS`` and ``brand_chat.tools.CHAT_TOOLS``,
   strict OpenAI function schema (``additionalProperties: False``), deep-link wiring,
   and ``summarize_args`` compatibility.
2. Safe handling of all-``None`` arguments (required by
   ``test_no_ba_personal_data_reaches_the_model_or_the_reader``).
3. ``focus`` filtering (``all``, ``rebook``, ``restock``, ``buyer_leads``, ``decks``),
   validation errors (``ToolInputError``), and ``limit`` capping.
4. Brand ambassador PII scrubbing across recommendations, alerts, store signals,
   and URL-encoded deep-links.
5. Territory (``state``, ``chain``), impossible scope, distributor, and outside-agency
   isolation, plus SQL compilation for ``recap_distributor_q``.
6. Actionable Spark deep-links (``/client-dashboard#recommended-actions``,
   ``/requests/create?...``, ``/stores/...``, ``/account-map?q=...``,
   ``/buyer-report...``).
7. End-to-end ``@pytest.mark.django_db(transaction=True)`` test for PostgreSQL CI.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.utils import timezone

from brand_chat import tools as chat_tools
from spark_mcp import tools as mcp_tools
from spark_mcp.tools import (
    RECOMMENDED_ACTION_FOCUSES,
    ToolContext,
    ToolInputError,
    get_recommended_next_actions,
)
from utils.tests.recap_answers import add_signal_answer


def _ctx(**kwargs) -> ToolContext:
    return ToolContext(
        tenant_id=kwargs.get("tenant_id", 42),
        tenant_name=kwargs.get("tenant_name", "Alpha Brew"),
        user_id=kwargs.get("user_id", 7),
        connection=kwargs.get("connection", None),
        states=kwargs.get("states", None),
        chains=kwargs.get("chains", None),
        distributor_ids=kwargs.get("distributor_ids", None),
    )


def _insight(
    *,
    kind: str = "recommendation",
    code: str = "top_store",
    scope_key: str = "store:s101",
    subject: str = "Whole Foods Lamar, Austin, TX",
    body: str = "Converted 42.0% across 3 visits.",
    facts: dict | None = None,
):
    return SimpleNamespace(
        id=1,
        kind=kind,
        code=code,
        scope_key=scope_key,
        subject=subject,
        body=body,
        facts=facts or {},
        period_start=date(2026, 12, 7),
        period_end=date(2026, 12, 13),
    )


def _sample_signals() -> list[dict]:
    return [
        {
            "recap_uuid": "11111111-1111-1111-1111-111111111111",
            "store_key": "s101",
            "store_name": "Whole Foods Lamar",
            "chain": "Whole Foods",
            "address": "525 N Lamar Blvd, Austin, TX",
            "city": "Austin",
            "state_code": "TX",
            "event_date": "2026-12-10",
            "stockout_risk": "Sold out of Mango 4-packs by 2pm.",
            "reorder_opportunity": "Grocery buyer asked for 6 extra cases.",
            "manager_contact": "Buyer Alex",
            "manager_note": "Wants endcap display next week.",
            "competitor_brand": "",
            "competitor_promo": "",
            "rmm_email": "internal-rmm@igniteproductions.co",
            "distributor_name": "UNFI",
        },
        {
            "recap_uuid": "22222222-2222-2222-2222-222222222222",
            "store_key": "",
            "store_name": "Sprouts Santa Monica",
            "chain": "Sprouts",
            "address": "1447 Lincoln Blvd, Santa Monica, CA",
            "city": "Santa Monica",
            "state_code": "CA",
            "event_date": "2026-12-11",
            "stockout_risk": "",
            "reorder_opportunity": "Needs 4 cases before weekend.",
            "manager_contact": "Store manager Pat",
            "manager_note": "",
            "competitor_brand": "",
            "competitor_promo": "",
            "rmm_email": "ca-rmm@igniteproductions.co",
            "distributor_name": "KeHE",
        },
        {
            "recap_uuid": "33333333-3333-3333-3333-333333333333",
            "store_key": "s303",
            "store_name": "H-E-B Mueller",
            "chain": "",
            "address": "",
            "city": "Austin",
            "state_code": "TX",
            "event_date": "2026-12-12",
            "stockout_risk": "",
            "reorder_opportunity": "",
            "manager_contact": "",
            "manager_note": "",
            "competitor_brand": "Poppi",
            "competitor_promo": "Poppi BOGO on endcap",
            "rmm_email": "internal-rmm@igniteproductions.co",
            "distributor_name": "UNFI",
        },
    ]


# ─── 1. Registration, Schema & BrandChat Wiring ────────────────────


def test_tool_registration_schema_and_brand_chat_wiring():
    name = "get_recommended_next_actions"
    assert name in mcp_tools.TOOLS
    assert name in chat_tools.CHAT_TOOLS
    assert name not in chat_tools.ADMIN_OPS_TOOLS
    assert chat_tools.get_recommended_next_actions is mcp_tools.get_recommended_next_actions
    assert (
        chat_tools._TOOL_DEEP_LINKS[name]
        == "/client-dashboard#recommended-actions"
    )

    mcp_tool = mcp_tools.TOOLS[name]
    schema = mcp_tool.input_schema
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    props = schema["properties"]
    assert set(props.keys()) == {"focus", "state", "chain", "limit"}
    assert props["focus"]["enum"] == list(RECOMMENDED_ACTION_FOCUSES)
    assert props["limit"]["minimum"] == 1
    assert props["limit"]["maximum"] == 20
    assert mcp_tool.definition()["annotations"]["readOnlyHint"] is True

    chat_tool = chat_tools.CHAT_TOOLS[name]
    assert chat_tool.label == "Recommended next actions"
    assert chat_tool.link == "/client-dashboard#recommended-actions"
    assert chat_tool.link_label == "Recommended actions"

    openai_defs = {t["function"]["name"]: t for t in chat_tools.openai_tools()}
    assert name in openai_defs
    fn = openai_defs[name]["function"]
    assert fn["strict"] is True
    assert fn["parameters"]["additionalProperties"] is False
    assert set(fn["parameters"]["required"]) == {"focus", "state", "chain", "limit"}

    summary = mcp_tools.summarize_args(
        {"focus": "restock", "state": "TX", "chain": "Whole Foods", "limit": 5}
    )
    assert summary == {
        "focus": "restock",
        "state": "TX",
        "chain": "Whole Foods",
        "limit": 5,
    }


# ─── 2. All-None Arguments Safety ──────────────────────────────────


def test_all_none_arguments_succeed_cleanly():
    ctx = _ctx()
    all_none = {
        k: None
        for k in chat_tools.CHAT_TOOLS["get_recommended_next_actions"].parameters[
            "properties"
        ]
    }
    with (
        patch(
            "brand_insights.service.brand_view",
            return_value={"recommendations": [], "alerts": []},
        ),
        patch(
            "recaps.store_signals.list_account_map_store_signals",
            return_value=[],
        ),
        patch(
            "recaps.store_signals.compute_client_signal_counts",
            return_value={"oos_count": 0, "leads_count": 0, "deck_activity_count": 0},
        ),
    ):
        payload, count = get_recommended_next_actions(ctx, all_none)
        run_payload, run_count, ok = chat_tools.run(
            ctx, "get_recommended_next_actions", all_none
        )

    assert count == 0
    assert payload["focus"] == "all"
    assert payload["state"] is None
    assert payload["chain"] is None
    assert payload["untrusted_text_note"] == mcp_tools.UNTRUSTED_NOTE
    assert payload["actions"] == []
    assert payload["signal_counts"] == {
        "oos_stores": 0,
        "buyer_leads": 0,
        "engaged_buyer_decks": 0,
    }
    assert payload["buyer_report_link"] == "/buyer-report"
    assert ok is True
    assert run_count == 0
    assert run_payload["focus"] == "all"


# ─── 3. Focus Filtering, Validation & Limit Capping ────────────────


def test_focus_filtering_validation_and_limit_capping():
    ctx = _ctx()
    view = {
        "recommendations": [
            _insight(
                kind="recommendation",
                code="top_store",
                subject="Whole Foods Lamar, TX",
                body="Top converter at 40%.",
            ),
            _insight(
                kind="recommendation",
                code="repeat_no_product",
                scope_key="store:s202",
                subject="Central Market Austin, TX",
                body="Missing product on 2 visits.",
            ),
        ],
        "alerts": [
            _insight(
                kind="alert",
                code="no_product_week",
                scope_key="brand",
                subject="",
                body="Product not found at 2 stores last week.",
            )
        ],
    }
    signals = _sample_signals()
    counts = {"oos_count": 3, "leads_count": 2, "deck_activity_count": 4}

    with (
        patch(
            "spark_mcp.tools._brand_workspace_access",
            return_value=SimpleNamespace(can_view_consolidated=True),
        ),
        patch("brand_insights.service.brand_view", return_value=view) as spy_view,
        patch(
            "recaps.store_signals.list_account_map_store_signals",
            return_value=signals,
        ) as spy_sig,
        patch(
            "recaps.store_signals.compute_client_signal_counts",
            return_value=counts,
        ) as spy_counts,
    ):
        # focus=all combines all 3 sources
        p_all, n_all = get_recommended_next_actions(ctx, {"focus": "all"})
        assert spy_view.call_count == 1
        assert spy_sig.call_count == 1
        assert spy_counts.call_count == 1
        action_types = {a["action_type"] for a in p_all["actions"]}
        assert action_types == {"rebook", "alert", "restock", "buyer_lead", "deck_followup"}
        assert n_all == len(p_all["actions"]) == 7
        assert p_all["signal_counts"] == {
            "oos_stores": 3,
            "buyer_leads": 2,
            "engaged_buyer_decks": 4,
        }

        # focus=rebook queries ONLY brand_view
        spy_view.reset_mock()
        spy_sig.reset_mock()
        spy_counts.reset_mock()
        p_rebook, n_rebook = get_recommended_next_actions(ctx, {"focus": "rebook"})
        assert spy_view.call_count == 1
        assert spy_sig.call_count == 0
        assert spy_counts.call_count == 0
        assert n_rebook == 3
        assert {a["action_type"] for a in p_rebook["actions"]} == {"rebook", "alert"}
        assert p_rebook["signal_counts"] is None

        # focus=restock queries ONLY store_signals and tags restock items
        spy_view.reset_mock()
        spy_sig.reset_mock()
        spy_counts.reset_mock()
        p_restock, n_restock = get_recommended_next_actions(ctx, {"focus": "restock"})
        assert spy_view.call_count == 0
        assert spy_sig.call_count == 1
        assert spy_counts.call_count == 0
        assert n_restock == 1
        assert [a["action_type"] for a in p_restock["actions"]] == ["restock"]
        assert p_restock["actions"][0]["store_name"] == "Whole Foods Lamar"

        # focus=buyer_leads queries ONLY store_signals and tags buyer_lead items
        spy_sig.reset_mock()
        p_leads, n_leads = get_recommended_next_actions(ctx, {"focus": "buyer_leads"})
        assert spy_sig.call_count == 1
        assert n_leads == 2
        assert [a["action_type"] for a in p_leads["actions"]] == [
            "buyer_lead",
            "buyer_lead",
        ]
        # Competitor-only row (H-E-B Mueller) is excluded from restock/buyer_leads
        assert all(a["store_name"] != "H-E-B Mueller" for a in p_leads["actions"])

        # focus=decks queries ONLY compute_client_signal_counts
        spy_view.reset_mock()
        spy_sig.reset_mock()
        spy_counts.reset_mock()
        p_decks, n_decks = get_recommended_next_actions(ctx, {"focus": "decks"})
        assert spy_view.call_count == 0
        assert spy_sig.call_count == 0
        assert spy_counts.call_count == 1
        assert n_decks == 1
        assert p_decks["actions"][0]["action_type"] == "deck_followup"
        assert p_decks["signal_counts"] == {
            "oos_stores": 3,
            "buyer_leads": 2,
            "engaged_buyer_decks": 4,
        }
        assert p_decks["buyer_report_link"] == "/buyer-report"

        # limit caps combined actions and per-section lists
        p_cap, n_cap = get_recommended_next_actions(ctx, {"focus": "all", "limit": 3})
        assert n_cap == 3
        assert len(p_cap["actions"]) == 3
        assert p_cap["returned"] == 3
        assert p_cap["total_matching"] == 7

    # Invalid non-null focus values raise ToolInputError
    for bad_focus in ("invalid", "", "   ", 123, True):
        with pytest.raises(ToolInputError, match="focus must be one of"):
            get_recommended_next_actions(ctx, {"focus": bad_focus})

    # Invalid limit values raise ToolInputError
    for bad_limit in (0, 21, True, "abc"):
        with pytest.raises(ToolInputError):
            get_recommended_next_actions(ctx, {"limit": bad_limit})

    # Invalid state raises ToolInputError
    with pytest.raises(ToolInputError, match="two-letter state code"):
        get_recommended_next_actions(ctx, {"state": "TEXAS"})


# ─── 4. BA PII Scrubbing Across Sources & URL-Encoded Links ────────


def test_ba_pii_scrubbing_across_all_sources_and_links():
    cache.clear()
    ctx = _ctx(tenant_id=99)
    ba_name = "Zelda Quixotewright"
    ba_standin = "Yorick Standinfield"
    ba_email = "zelda.quixote@ba-mail.test"
    ba_phone = "415-555-0199"

    view = {
        "recommendations": [
            _insight(
                subject=f"Whole Foods with {ba_name} ({ba_email})",
                body=f"Call {ba_name} or {ba_standin} at {ba_phone} ({ba_email}) to rebook.",
            )
        ],
        "alerts": [
            _insight(
                kind="alert",
                code="no_product_week",
                subject=f"Alert for {ba_standin}",
                body=f"Text {ba_phone} or email {ba_email} about stockout.",
            )
        ],
    }
    signals = [
        {
            "recap_uuid": "44444444-4444-4444-4444-444444444444",
            "store_key": "",
            "store_name": f"Market staffed by {ba_name}",
            "chain": f"Chain {ba_email}",
            "address": f"100 Main St, ask {ba_phone}",
            "city": "Austin",
            "state_code": "TX",
            "event_date": "2026-12-10",
            "stockout_risk": f"Out of stock reported by {ba_name} at {ba_phone}",
            "reorder_opportunity": f"Email {ba_email} or {ba_standin} for 5 cases",
            "manager_contact": f"Manager {ba_name}",
            "manager_note": f"Call {ba_phone} / {ba_email}",
            "rmm_email": "secret-rmm@igniteproductions.co",
            "distributor_name": "UNFI",
        }
    ]

    with (
        patch(
            "spark_mcp.tools._brand_workspace_access",
            return_value=SimpleNamespace(can_view_consolidated=True),
        ),
        patch(
            "spark_mcp.privacy.ambassador_names",
            return_value=[ba_name, ba_standin],
        ),
        patch("brand_insights.service.brand_view", return_value=view),
        patch(
            "recaps.store_signals.list_account_map_store_signals",
            return_value=signals,
        ),
        patch(
            "recaps.store_signals.compute_client_signal_counts",
            return_value={"oos_count": 1, "leads_count": 1, "deck_activity_count": 0},
        ),
    ):
        payload, count = get_recommended_next_actions(ctx, {})

    assert count == 4
    assert payload["untrusted_text_note"] == mcp_tools.UNTRUSTED_NOTE
    blob = json.dumps(payload).lower()
    for secret in (
        ba_name.lower(),
        "zelda",
        "quixotewright",
        ba_standin.lower(),
        "yorick",
        "standinfield",
        ba_email.lower(),
        "zelda.quixote",
        ba_phone,
        "4155550199",
        "secret-rmm@igniteproductions.co",
    ):
        assert secret not in blob, f"Leaked PII secret {secret!r} in payload: {blob}"
    assert "a brand ambassador" in blob
    assert "[email removed]" in blob
    assert "[phone removed]" in blob


# ─── 5. Territory, Impossible Scope, Agency & Distributor Isolation ─


def test_territory_impossible_scope_and_agency_distributor_isolation():
    view = {
        "recommendations": [
            _insight(
                subject="Whole Foods Lamar, Austin, TX",
                body="Strong conversion in Austin, TX.",
            ),
            _insight(
                subject="Sprouts Santa Monica, CA",
                body="Product sold out in 2 visits or more in California.",
            ),
        ],
        "alerts": [
            _insight(
                kind="alert",
                code="chain_conversion_drop",
                subject="Whole Foods",
                body="Whole Foods conversion dipped in Texas.",
            ),
        ],
    }
    signals = _sample_signals()
    counts = {"oos_count": 2, "leads_count": 2, "deck_activity_count": 5}

    with (
        patch(
            "spark_mcp.tools._brand_workspace_access",
            return_value=SimpleNamespace(can_view_consolidated=True),
        ),
        patch("brand_insights.service.brand_view", return_value=view) as spy_view,
        patch(
            "recaps.store_signals.list_account_map_store_signals",
            return_value=signals,
        ) as spy_sig,
        patch(
            "recaps.store_signals.compute_client_signal_counts",
            return_value=counts,
        ) as spy_counts,
    ):
        # State + chain scoping
        p_tx_wf, n_tx_wf = get_recommended_next_actions(
            _ctx(), {"state": "TX", "chain": "Whole Foods"}
        )
        assert n_tx_wf > 0
        assert all(
            "Sprouts" not in json.dumps(a) for a in p_tx_wf["actions"]
        )
        assert spy_counts.call_args.kwargs["states"] == ["TX"]
        assert spy_counts.call_args.kwargs["chains"] == ["Whole Foods"]

        # State="IN" must NOT false-match lowercase "in" in English prose!
        p_in, n_in = get_recommended_next_actions(_ctx(), {"focus": "rebook", "state": "IN"})
        assert n_in == 0
        assert p_in["rebook_recommendations"] == []
        assert p_in["alerts"] == []

        # Impossible scope (pinned CA vs requested TX) returns 0 without calling readers
        spy_view.reset_mock()
        spy_sig.reset_mock()
        spy_counts.reset_mock()
        p_imp, n_imp = get_recommended_next_actions(
            _ctx(states=["CA"]), {"state": "TX"}
        )
        assert n_imp == 0
        assert p_imp["actions"] == []
        assert p_imp["signal_counts"] == {
            "oos_stores": 0,
            "buyer_leads": 0,
            "engaged_buyer_decks": 0,
        }
        spy_view.assert_not_called()
        spy_sig.assert_not_called()
        spy_counts.assert_not_called()

        # Agency-scoped context (agency_id set) skips brand_view and zeroes deck count
        spy_view.reset_mock()
        spy_counts.reset_mock()
        agency_ctx = SimpleNamespace(
            tenant_id=42,
            tenant_name="Alpha Brew",
            user_id=7,
            connection=None,
            states=None,
            chains=None,
            distributor_ids=None,
            agency_id=99,
        )
        p_agency, _ = get_recommended_next_actions(agency_ctx, {"focus": "all"})
        spy_view.assert_not_called()
        assert p_agency["scoped_restricted"] is True
        assert p_agency["rebook_recommendations"] == []
        assert p_agency["alerts"] == []
        assert p_agency["signal_counts"]["engaged_buyer_decks"] == 0
        assert all(a["action_type"] != "deck_followup" for a in p_agency["actions"])

        # Outside-agency via _brand_workspace_access ToolInputError also isolates
        spy_view.reset_mock()
        with patch(
            "spark_mcp.tools._brand_workspace_access",
            side_effect=ToolInputError("Outside field agencies cannot see consolidated data."),
        ):
            p_provider, _ = get_recommended_next_actions(_ctx(), {"focus": "all"})
        spy_view.assert_not_called()
        assert p_provider["scoped_restricted"] is True
        assert p_provider["signal_counts"]["engaged_buyer_decks"] == 0

        # Distributor-scoped context skips brand_view, zeroes deck count, and filters signals
        spy_view.reset_mock()
        fake_qs = MagicMock()
        fake_qs.filter.return_value = fake_qs
        fake_qs.values_list.return_value = ["11111111-1111-1111-1111-111111111111"]
        with patch(
            "recaps.models.CustomRecap.objects.filter",
            return_value=fake_qs,
        ):
            p_dist, _ = get_recommended_next_actions(
                _ctx(distributor_ids=[7]), {"focus": "all"}
            )
        spy_view.assert_not_called()
        assert p_dist["scoped_restricted"] is True
        assert p_dist["signal_counts"]["engaged_buyer_decks"] == 0
        assert {a["store_name"] for a in p_dist["actions"]} == {"Whole Foods Lamar"}


# ─── 6. Actionable Deep-Links Verification ─────────────────────────


def test_actionable_deep_links_for_recommendations_signals_and_decks():
    ctx = _ctx()
    view = {
        "recommendations": [
            _insight(
                scope_key="store:s101",
                subject="Whole Foods Lamar",
                body="Top store.",
            ),
            _insight(
                scope_key="brand",
                subject="",
                body="Brand-level insight with no subject.",
            ),
        ],
        "alerts": [],
    }
    signals = [
        _sample_signals()[0],  # has store_key="s101", chain="Whole Foods", address
        {
            **_sample_signals()[1],
            "chain": "",
            "address": "",
            "store_key": "",
        },  # no store_key, no chain, no address
    ]
    with (
        patch(
            "spark_mcp.tools._brand_workspace_access",
            return_value=SimpleNamespace(can_view_consolidated=True),
        ),
        patch("brand_insights.service.brand_view", return_value=view),
        patch(
            "recaps.store_signals.list_account_map_store_signals",
            return_value=signals,
        ),
        patch(
            "recaps.store_signals.compute_client_signal_counts",
            return_value={"oos_count": 1, "leads_count": 2, "deck_activity_count": 2},
        ),
    ):
        payload, _ = get_recommended_next_actions(ctx, {"focus": "all"})

    # Recommendation with subject
    rec_with_subj = payload["rebook_recommendations"][0]
    assert rec_with_subj["workbench_link"] == "/client-dashboard#recommended-actions"
    rec_wave = urlsplit(rec_with_subj["schedule_wave_link"])
    assert rec_wave.path == "/requests/create"
    assert parse_qs(rec_wave.query) == {"venue": ["Whole Foods Lamar"]}
    rec_map = urlsplit(rec_with_subj["account_map_link"])
    assert rec_map.path == "/account-map"
    assert parse_qs(rec_map.query) == {"q": ["Whole Foods Lamar"]}

    # Recommendation without subject omits venue/map deep-links cleanly
    rec_no_subj = payload["rebook_recommendations"][1]
    assert rec_no_subj["workbench_link"] == "/client-dashboard#recommended-actions"
    assert rec_no_subj["schedule_wave_link"] is None
    assert rec_no_subj["account_map_link"] is None

    # Signal WITH store_key, address, and chain
    restock = payload["restock_signals"][0]
    assert restock["store_profile_link"] == "/stores/s101"
    sig_wave = urlsplit(restock["schedule_wave_link"])
    assert sig_wave.path == "/requests/create"
    assert parse_qs(sig_wave.query) == {
        "venue": ["Whole Foods Lamar"],
        "address": ["525 N Lamar Blvd, Austin, TX"],
    }
    bp = urlsplit(restock["buyer_pack_link"])
    assert bp.path == "/buyer-report"
    assert parse_qs(bp.query) == {"chain": ["Whole Foods"]}
    am = urlsplit(restock["account_map_link"])
    assert am.path == "/account-map"
    assert parse_qs(am.query) == {"q": ["Whole Foods Lamar"]}

    # Signal WITHOUT store_key, address, or chain falls back cleanly
    lead_fallback = next(
        x for x in payload["buyer_leads"] if x["store_name"] == "Sprouts Santa Monica"
    )
    assert lead_fallback["store_profile_link"] == lead_fallback["account_map_link"]
    assert lead_fallback["store_profile_link"].startswith("/account-map?q=")
    assert lead_fallback["buyer_pack_link"] == "/buyer-report"
    fb_wave = urlsplit(lead_fallback["schedule_wave_link"])
    assert parse_qs(fb_wave.query) == {"venue": ["Sprouts Santa Monica"]}

    # Top-level buyer report link & deck action link
    assert payload["buyer_report_link"] == "/buyer-report"
    deck_action = next(
        a for a in payload["actions"] if a["action_type"] == "deck_followup"
    )
    assert deck_action["buyer_report_link"] == "/buyer-report"


# ─── 7. ORM Query SQL Compilation Test (AGENTS.md Guardrail) ───────


def test_distributor_signal_filter_orm_sql_compiles():
    from events.distributor_scope import recap_distributor_q
    from recaps.models import CustomRecap

    qs = (
        CustomRecap.objects.filter(
            tenant_id=42,
            uuid__in=[uuid.uuid4(), uuid.uuid4()],
        )
        .filter(recap_distributor_q([7, 8]))
        .values_list("uuid", flat=True)
    )
    sql, params = qs.query.get_compiler("default").as_sql()
    assert "recaps_customrecap" in sql.lower()
    assert "distributor_id" in sql.lower()
    assert 7 in params and 8 in params


# ─── 8. End-to-End PostgreSQL DB Integration Test ──────────────────


@pytest.mark.django_db(transaction=True)
def test_recommended_next_actions_db_end_to_end_and_isolation():
    from ambassadors.models import AmbassadorEvent
    from ambassadors.tests.base import AmbassadorsGraphQLTestCase
    from brand_insights.models import BrandInsight, BuyerPitchDeck
    from events import models as event_models
    from pilot.models import ProviderOrganization, WorkspaceMembership
    from recaps import models as recap_models
    from recaps.report_cache import bump_tenant_report_cache

    cache.clear()
    bump_tenant_report_cache(None)

    helper = AmbassadorsGraphQLTestCase()
    roles = helper.setup_default_roles()
    sys_user = helper.get_system_user()
    tenant = helper.create_tenant(name="Alpha Wave27")
    other_tenant = helper.create_tenant(name="Omega Wave27")

    brand_user = helper.create_user(
        username="brand-w27@alpha.test",
        email="brand-w27@alpha.test",
        role=roles["client"],
    )
    helper.create_tenanted_user(user=brand_user, tenant=tenant)

    agency_user = helper.create_user(
        username="agency-w27@partner.test",
        email="agency-w27@partner.test",
        role=roles["client"],
    )
    provider = ProviderOrganization.objects.create(
        name="Outside Field Agency",
        slug="outside-field-agency-w27",
        created_by=sys_user,
    )
    WorkspaceMembership.objects.create(
        tenant=tenant,
        user=agency_user,
        provider=provider,
        membership_scope=f"provider:{provider.id}",
        workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
        status=WorkspaceMembership.STATUS_ACTIVE,
        created_by=sys_user,
    )

    ba_first, ba_last = "Zelda", "Quixotewright"
    ba_email = "zelda-w27@ba-mail.test"
    ba_phone = "512-555-0199"
    ba_user = helper.create_user(
        username=ba_email,
        email=ba_email,
        role=roles["ambassador"],
        first_name=ba_first,
        last_name=ba_last,
    )
    helper.create_tenanted_user(user=ba_user, tenant=tenant)
    ba = helper.create_ambassador(ba_user, address="100 Secret Ln", phone=ba_phone)

    tx = event_models.State.objects.create(name="Texas", code="TX", created_by=sys_user)
    ca = event_models.State.objects.create(
        name="California", code="CA", created_by=sys_user
    )
    dist_a = event_models.Distributor.objects.create(
        name="UNFI", tenant=tenant, state=tx, created_by=sys_user, updated_by=sys_user
    )
    dist_b = event_models.Distributor.objects.create(
        name="KeHE", tenant=tenant, state=ca, created_by=sys_user, updated_by=sys_user
    )
    wf_store = event_models.Retailer.objects.create(
        name="Whole Foods Lamar", tenant=tenant, created_by=sys_user
    )
    sp_store = event_models.Retailer.objects.create(
        name="Sprouts Santa Monica", tenant=tenant, created_by=sys_user
    )
    omega_store = event_models.Retailer.objects.create(
        name="OmegaSecretMart", tenant=other_tenant, created_by=sys_user
    )
    et = event_models.EventType.objects.create(
        name="Retail Sampling", slug="w27-retail", tenant=tenant, created_by=sys_user
    )
    et_o = event_models.EventType.objects.create(
        name="Retail Sampling",
        slug="w27-retail-o",
        tenant=other_tenant,
        created_by=sys_user,
    )
    tpl = recap_models.CustomRecapTemplate.objects.create(
        name="W27 Template", event_type=et, tenant=tenant, created_by=sys_user
    )
    tpl_o = recap_models.CustomRecapTemplate.objects.create(
        name="W27 Other Template",
        event_type=et_o,
        tenant=other_tenant,
        created_by=sys_user,
    )

    today = mcp_tools._ops_today()
    monday = today - timedelta(days=today.weekday())
    now = timezone.now()

    # Published recommendation (with BA PII that MUST be scrubbed) + draft (MUST stay hidden)
    BrandInsight.objects.create(
        tenant=tenant,
        kind=BrandInsight.KIND_RECOMMENDATION,
        code="top_store",
        scope_key="store:s-wf",
        period_start=monday,
        period_end=today,
        rank=1,
        subject="Whole Foods Lamar, TX",
        template="Strong velocity.",
        body=f"Strong velocity at Whole Foods Lamar, TX. Contact {ba_first} {ba_last} at {ba_phone}.",
        status=BrandInsight.STATUS_PUBLISHED,
        generated_at=now,
    )
    BrandInsight.objects.create(
        tenant=tenant,
        kind=BrandInsight.KIND_RECOMMENDATION,
        code="low_sales",
        scope_key="store:s-draft",
        period_start=monday,
        period_end=today,
        rank=2,
        subject="DraftHiddenStore, TX",
        template="Draft only.",
        body="DraftOnlySecretInsight must never appear.",
        status=BrandInsight.STATUS_DRAFT,
        generated_at=now,
    )
    BrandInsight.objects.create(
        tenant=other_tenant,
        kind=BrandInsight.KIND_RECOMMENDATION,
        code="top_store",
        scope_key="store:s-omega",
        period_start=monday,
        period_end=today,
        rank=1,
        subject="OmegaSecretMart, TX",
        template="Omega secret.",
        body="OmegaSecretInsight must never leak.",
        status=BrandInsight.STATUS_PUBLISHED,
        generated_at=now,
    )

    # Approved recaps with store signals for Dist A (TX) and Dist B (CA), plus unapproved recap
    past = timezone.make_aware(datetime.combine(today - timedelta(days=3), time(18)))
    ev_a = event_models.Event.objects.create(
        name="WF Demo",
        tenant=tenant,
        address="525 N Lamar Blvd, Austin, TX",
        date=past,
        event_type=et,
        retailer=wf_store,
        state=tx,
        distributor=dist_a,
        created_by=sys_user,
        updated_by=sys_user,
    )
    AmbassadorEvent.objects.create(
        ambassador=ba,
        tenant=tenant,
        event=ev_a,
        is_approved=True,
        created_by=sys_user,
        updated_by=sys_user,
    )
    recap_models.CustomRecap.objects.create(
        name="WF Recap",
        approved=True,
        submitted_at=past,
        event=ev_a,
        tenant=tenant,
        custom_recap_template=tpl,
        ambassador=ba,
        store_signals={
            "has_signal": True,
            "stockout_risk": {
                "flagged": True,
                "detail": f"Out of stock on Lime — {ba_first} {ba_last} ({ba_email})",
            },
            "reorder_opportunity": {
                "flagged": True,
                "detail": "Buyer requested 8 cases via UNFI",
            },
            "manager_contact": {"flagged": False, "contact": "", "detail": ""},
            "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
        },
        created_by=sys_user,
    )

    ev_b = event_models.Event.objects.create(
        name="Sprouts Demo",
        tenant=tenant,
        address="1447 Lincoln Blvd, Santa Monica, CA",
        date=past,
        event_type=et,
        retailer=sp_store,
        state=ca,
        distributor=dist_b,
        created_by=sys_user,
        updated_by=sys_user,
    )
    recap_models.CustomRecap.objects.create(
        name="Sprouts Recap",
        approved=True,
        submitted_at=past,
        event=ev_b,
        tenant=tenant,
        custom_recap_template=tpl,
        store_signals={
            "has_signal": True,
            "stockout_risk": {"flagged": False, "detail": ""},
            "reorder_opportunity": {
                "flagged": True,
                "detail": "KeHE buyer wants 4 cases",
            },
            "manager_contact": {"flagged": False, "contact": "", "detail": ""},
            "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
        },
        created_by=sys_user,
    )

    # Unapproved recap must NOT surface
    ev_unapp = event_models.Event.objects.create(
        name="Unapproved Demo",
        tenant=tenant,
        address="999 Draft Rd, Austin, TX",
        date=past,
        event_type=et,
        retailer=wf_store,
        state=tx,
        distributor=dist_a,
        created_by=sys_user,
        updated_by=sys_user,
    )
    recap_models.CustomRecap.objects.create(
        name="Unapproved Recap",
        approved=False,
        submitted_at=past,
        event=ev_unapp,
        tenant=tenant,
        custom_recap_template=tpl,
        store_signals={
            "has_signal": True,
            "stockout_risk": {
                "flagged": True,
                "detail": "UnapprovedSecretStockout must not appear",
            },
            "reorder_opportunity": {"flagged": False, "detail": ""},
            "manager_contact": {"flagged": False, "contact": "", "detail": ""},
            "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
        },
        created_by=sys_user,
    )

    # Other tenant recap must NOT leak
    ev_o = event_models.Event.objects.create(
        name="Omega Demo",
        tenant=other_tenant,
        address="1 Omega Way, Austin, TX",
        date=past,
        event_type=et_o,
        retailer=omega_store,
        state=tx,
        created_by=sys_user,
        updated_by=sys_user,
    )
    recap_models.CustomRecap.objects.create(
        name="Omega Recap",
        approved=True,
        submitted_at=past,
        event=ev_o,
        tenant=other_tenant,
        custom_recap_template=tpl_o,
        store_signals={
            "has_signal": True,
            "stockout_risk": {"flagged": True, "detail": "OmegaSecretStockout"},
            "reorder_opportunity": {"flagged": False, "detail": ""},
            "manager_contact": {"flagged": False, "contact": "", "detail": ""},
            "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
        },
        created_by=sys_user,
    )

    for recap in recap_models.CustomRecap.objects.filter(store_signals__isnull=False):
        add_signal_answer(recap)

    # Engaged shared buyer deck
    BuyerPitchDeck.objects.create(
        tenant=tenant,
        token="w27-pitch-token-1",
        title="Whole Foods Q4 Deck",
        period_start=today - timedelta(days=30),
        period_end=today,
        view_count=3,
        created_by=brand_user,
    )

    # 1) Full brand user sees published rec, approved signals, deck count, and ZERO PII/drafts/other-brand
    brand_ctx = ToolContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        user_id=brand_user.pk,
        connection=None,
    )
    payload, count = get_recommended_next_actions(
        brand_ctx, {"focus": None, "state": None, "chain": None, "limit": None}
    )
    assert count >= 4
    assert payload["scoped_restricted"] is False
    assert payload["signal_counts"]["engaged_buyer_decks"] == 1
    assert len(payload["rebook_recommendations"]) == 1
    blob = json.dumps(payload)
    for forbidden in (
        ba_first,
        ba_last,
        ba_email,
        ba_phone,
        "DraftHiddenStore",
        "DraftOnlySecretInsight",
        "UnapprovedSecretStockout",
        "OmegaSecretMart",
        "OmegaSecretInsight",
        "OmegaSecretStockout",
    ):
        assert forbidden not in blob, f"Forbidden token {forbidden!r} leaked"

    # 2) Outside field agency user sees NO consolidated recs/alerts and 0 engaged_buyer_decks
    agency_ctx = ToolContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        user_id=agency_user.pk,
        connection=None,
    )
    ag_payload, _ = get_recommended_next_actions(agency_ctx, {"focus": "all"})
    assert ag_payload["scoped_restricted"] is True
    assert ag_payload["rebook_recommendations"] == []
    assert ag_payload["alerts"] == []
    assert ag_payload["signal_counts"]["engaged_buyer_decks"] == 0

    # 3) Distributor-scoped user sees ONLY Distributor A's signals, no consolidated recs, 0 decks
    dist_ctx = ToolContext(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        user_id=brand_user.pk,
        connection=None,
        distributor_ids=[dist_a.id],
    )
    dist_payload, _ = get_recommended_next_actions(dist_ctx, {"focus": "all"})
    assert dist_payload["scoped_restricted"] is True
    assert dist_payload["rebook_recommendations"] == []
    assert dist_payload["signal_counts"]["engaged_buyer_decks"] == 0
    dist_stores = {a.get("store_name") for a in dist_payload["actions"]}
    assert "Whole Foods Lamar" in dist_stores
    assert "Sprouts Santa Monica" not in dist_stores
