"""The assistant answers for the chain that was asked about, never for more
than the chains the page is pinned to, and names stores as the reports do."""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.utils import timezone

from brand_insights.tests.test_one_store_name_everywhere import NEW, OLD, _Base
from events import models as em
from recaps.consumer_breakdown import tenant_consumer_breakdown
from spark_mcp.tools import (
    _IMPOSSIBLE_CHAIN,
    ToolContext,
    _effective_chains,
    get_consumer_breakdown,
    get_recommended_next_actions,
    get_store_dossier_and_coverage,
    get_store_performance,
    get_store_signals,
    list_pending_approvals,
    list_upcoming_events,
)

WINDOW = {"start_date": "2026-11-01", "end_date": "2026-11-30"}
SIGNAL = {"stockout_risk": {"flagged": True, "detail": "Down to 3 cans"}}


@pytest.mark.django_db
class TestChainScope(_Base):
    def _ctx(self, **scope) -> ToolContext:
        return ToolContext(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            user_id=self.staff.id,
            connection=None,
            **scope,
        )

    def test_a_question_cannot_leave_the_pinned_chains(self):
        ctx = self._ctx(chains=["Target", OLD])
        for asked, allowed in (
            ("Super Target", ["Super Target"]),
            (NEW, [NEW]),
            ("Target Liquor", [_IMPOSSIBLE_CHAIN]),
            ("Market", [_IMPOSSIBLE_CHAIN]),
            ("t", [_IMPOSSIBLE_CHAIN]),
            ("Walmart", [_IMPOSSIBLE_CHAIN]),
        ):
            assert _effective_chains(ctx, arg_chain=asked) == allowed, asked
        assert _effective_chains(ctx) == ["Target", OLD]

    def test_store_and_chain_rows(self):
        for store in (
            "JOES MARKET #4",
            "Joe's Market #5",
            "Joes Market Deli",
            "Walmart Austin",
        ):
            self._recap(store)
        rows = get_store_performance(self._ctx(), dict(WINDOW))[0]["stores"]
        assert {(r["store"], r["chain"]) for r in rows} == {
            ("Joes Market #4", NEW),
            ("Joe's Market #5", NEW),
            ("Joes Market Deli", "Joes Market Deli"),
            ("Walmart Austin", "Walmart"),
        }
        one = get_store_performance(self._ctx(), {**WINDOW, "chain": OLD})[0]["stores"]
        assert {r["store"] for r in one} == {"Joes Market #4", "Joe's Market #5"}

        asked = {**WINDOW, "by": "chain"}
        answer = {
            r["label"]: (r["recaps"], r["consumers"])
            for r in get_consumer_breakdown(self._ctx(), asked)[0]["rows"]
        }
        page = tenant_consumer_breakdown(
            self.tenant.id, date(2026, 11, 1), date(2026, 11, 30)
        )
        assert answer == {NEW: (2, 20), "Joes Market Deli": (1, 10), "Walmart": (1, 10)}
        assert answer == {
            r["label"]: (r["recaps"], r["consumers"]) for r in page["by_retailer"]
        }

    def test_field_signals_and_next_steps(self):
        for store in ("JOES MARKET #4", "Joes Market Deli", "Walmart Austin"):
            self._recap(store, store_signals=SIGNAL)

        def finding(subject, body, scope_key):
            return SimpleNamespace(
                subject=subject,
                body=body,
                scope_key=scope_key,
                kind="recommendation",
                code="top_store",
                facts={},
            )

        view = {
            "recommendations": [
                finding("Joes Market #4", "Sells well.", "store:joesmarket#4"),
                finding(
                    "Joes Market Deli",
                    "Better than Joes Market.",
                    "store:joesmarketdeli",
                ),
                finding("", "Not found at Joes Market #4.", "brand"),
            ],
            "alerts": [finding(NEW, "Conversion dropped.", "chain:joesmarket")],
        }
        for chosen in (OLD, NEW):
            signals = get_store_signals(self._ctx(), {"chain": chosen})[0]
            assert [s["store_name"] for s in signals["signals"]] == ["Joes Market #4"]
            with (
                patch("brand_insights.service.brand_view", return_value=view),
                patch(
                    "spark_mcp.tools._can_view_consolidated_actions", return_value=True
                ),
            ):
                steps = get_recommended_next_actions(self._ctx(), {"chain": chosen})[0]
            assert [r["subject"] for r in steps["rebook_recommendations"]] == [
                "Joes Market #4"
            ]
            assert [r["subject"] for r in steps["alerts"]] == [NEW]
            assert [r["store_name"] for r in steps["restock_signals"]] == [
                "Joes Market #4"
            ]

    def test_a_store_is_looked_up_inside_the_chosen_chain(self):
        for store in ("Joes Market #4", "Joes Market Deli"):
            self._recap(store)
        ask: dict[str, Any] = {"store_query": "Market"}
        found = {
            chosen: [
                m["name"]
                for m in get_store_dossier_and_coverage(
                    self._ctx(), {**ask, "chains": [chosen]}
                )[0]["matching_stores"]
            ]
            for chosen in (OLD, "Joes Market Deli", "Market")
        }
        assert len(found[OLD]) == 1 and found[OLD][0].endswith("#4")
        assert found["Joes Market Deli"] == ["Joes Market Deli"]
        assert found["Market"] == []

    def test_schedule_and_approvals_use_the_reports_name(self):
        soon = timezone.now() + timedelta(days=3)
        event = self._event("JOES MARKET #4", date=soon, start_time=soon, end_time=soon)
        for slug, name in (("approved", "Approved"), ("pending", "Pending")):
            request = em.Request.objects.create(
                name="Tour",
                address="1 Main St, Austin, TX 78701",
                tenant=self.tenant,
                retailer=event.retailer,
                date=soon,
                start_time=soon,
                created_by=self.sys,
                status=self.create_request_status(
                    name=name, tenant=self.tenant, slug=slug
                ),
                request_type=self.create_request_type(name=name, tenant=self.tenant),
            )
            if slug == "approved":
                em.Event.objects.filter(pk=event.pk).update(request=request)
        coming = list_upcoming_events(self._ctx(), {})[0]["events"]
        assert {(e["source"], e["store"]) for e in coming} == {
            ("event", "Joes Market #4"),
            ("request", "Joes Market #4"),
        }
        recap = self._recap("JOES MARKET #9")
        type(recap).objects.filter(pk=recap.pk).update(approved=False)
        waiting = list_pending_approvals(self._ctx(), {})[0]
        assert [r["store"] for r in waiting["pending_requests"]] == ["Joes Market #4"]
        assert [r["store"] for r in waiting["recaps_awaiting_approval"]] == [
            "Joes Market #9"
        ]
