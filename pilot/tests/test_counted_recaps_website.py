"""Which recaps the website's cost, register, plan and program numbers count.

The same stores as ``spark_mcp/tests/test_counted_recaps.py``, asked through
the website's schema as the brand's login and as Ignite staff.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.test import Client
from strawberry.relay import to_base64

from events import models as em
from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec
from recaps import models as rm
from spark_mcp.tests.test_counted_recaps import (
    CLIENT_SPEND,
    COUNTED,
    SPEND,
    STAFF_SPEND,
    Shops,
    _money,
)
from spark_mcp.tests.test_mcp import _mcp_settings, world  # noqa: F401
from tenants.models import User

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

MONEY = """query M($start: String, $end: String) {
  brandCostDashboard(groupBy: "store", periodStart: $start, periodEnd: $end) {
    rollups { label visitCount knownTotalCost }
  }
  weeklyBuyerStoreReport(periodStart: $start, periodEnd: $end) {
    totalVisits totalSupportedCost rows { storeLabel }
  }
}"""

BUDGET = """query B($month: String) {
  demoBudgetPacingAndLeaderboard(month: $month) {
    spentAmount visitCount leaderboard { groupLabel }
  }
}"""

REGISTER = """query R($start: String, $end: String) {
  retailerPosDashboard(periodStart: $start, periodEnd: $end) {
    registerUnits crewPurchasedUnits adjustedRegisterUnits
  }
}"""

BRANDS = """query S($start: String, $end: String) {
  multiBrandPortfolio(startDate: $start, endDate: $end) {
    brands { tenantName spendAmount }
  }
}"""

PROGRAM = """query P($tenantId: ID!, $start: String, $end: String) {
  tenantProgramDashboardInsights(tenantId: $tenantId, startDate: $start, endDate: $end) {
    funnel { visitsCount brandSpend }
    storeActionMatrix { rows { storeName auditedVisits oosCount } }
  }
}"""

PLANS = """query A($tenantId: ID, $id: ID) {
  activationPlans(tenantId: $tenantId) {
    pipeline { executed verified } outcomes { consumersSampled }
  }
  activationPlanResults(id: $id) {
    kpis { executedCount verifiedCount consumersSampled }
  }
}"""


DECK = """mutation D($start: String, $end: String) {
  createBuyerPitchDeck(
    title: "Line review", periodStart: $start, periodEnd: $end, includeCosts: true
  ) { ok error deck { token } }
}"""

FOLLOWUP = """mutation F($market: String) {
  createPostWaveFollowupDeck(marketFilter: $market, includeCosts: true) {
    ok error deck { token }
  }
}"""


@pytest.fixture
def shops(world):  # noqa: F811
    return Shops(world)


def _both(shops, query, **variables):
    """The answer for the brand's login, then for staff."""
    out = []
    for email in ("maya@alphabrew.test", "ops@staff.test"):
        result = _gql_exec(
            query, user=User.objects.get(email=email), tenant=shops.tenant,
            variables=variables,
        )
        assert result.errors is None, result.errors
        out.append(result.data)
    return out


def _window(shops):
    return {"start": shops.window["start_date"], "end": shops.window["end_date"]}


def test_costs_buyer_report_and_budget(shops):
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    money = _both(shops, MONEY, **_window(shops))
    budget = _both(shops, BUDGET, month=shops.day.strftime("%Y-%m"))
    for i, (spend, states) in enumerate(((CLIENT_SPEND, COUNTED), (STAFF_SPEND, SPEND))):
        labels = {f"Shop {s}" for s in states}
        rollups = money[i]["brandCostDashboard"]["rollups"]
        assert {r["label"] for r in rollups} == labels
        assert sum(_money(r["knownTotalCost"]) for r in rollups) == spend
        report = money[i]["weeklyBuyerStoreReport"]
        assert report["totalVisits"] == len(states)
        assert _money(report["totalSupportedCost"]) == spend
        assert {r["storeLabel"] for r in report["rows"]} == labels
        pacing = budget[i]["demoBudgetPacingAndLeaderboard"]
        assert _money(pacing["spentAmount"]) == spend
        assert pacing["visitCount"] == len(states)
        assert {r["groupLabel"] for r in pacing["leaderboard"]} == labels


def test_spend_of_all_brands_together(shops):
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    for data, spend in zip(_both(shops, BRANDS, **_window(shops)), (CLIENT_SPEND, STAFF_SPEND)):
        rows = {
            b["tenantName"]: _money(b["spendAmount"])
            for b in data["multiBrandPortfolio"]["brands"]
        }
        assert rows[shops.tenant.name] == spend


def test_register_units(shops):
    visit = shops.visit("open", 10)
    shops.crew_purchase(visit, shops.recap(visit.event, "sent_back"), units=40)
    shops.register_week(visit, units=100)
    brand, staff = (
        d["retailerPosDashboard"] for d in _both(shops, REGISTER, **_window(shops))
    )
    assert (brand["crewPurchasedUnits"], brand["adjustedRegisterUnits"]) == (10, 90)
    assert (staff["crewPurchasedUnits"], staff["adjustedRegisterUnits"]) == (50, 50)


def test_program_insights_answer_when_a_shelf_photo_was_read(shops):
    visit = shops.visit("open", 10)
    shops.visit("sent_back", 40)
    shelf = rm.FileRecapCategory.objects.create(
        name="On Shelf", tenant=shops.tenant, created_by=shops.sys
    )
    for gap in ("no", "yes"):
        rm.ShelfReading.objects.create(
            custom_recap_file=rm.CustomRecapFile.objects.create(
                custom_recap=visit.event.custom_recap.get(), file_type=shops.image,
                name=f"{gap}.jpg", url=f"recap_files/{gap}.jpg",
                file_recap_category=shelf, created_by=shops.sys,
            ),
            status=rm.ShelfReading.STATUS_READ, product_on_shelf="yes",
            price_tag_visible="yes", out_of_stock_gap=gap,
        )
    brand, staff = (
        d["tenantProgramDashboardInsights"]
        for d in _both(
            shops, PROGRAM, tenantId=to_base64("TenantType", shops.tenant.id),
            **_window(shops),
        )
    )
    for out in (brand, staff):
        assert out["funnel"]["visitsCount"] == 1
        (store,) = out["storeActionMatrix"]["rows"]
        assert (store["auditedVisits"], store["oosCount"]) == (1, 1)
    assert Decimal(str(brand["funnel"]["brandSpend"])) == 10
    assert Decimal(str(staff["funnel"]["brandSpend"])) == 50


def test_activation_plan_results(shops):
    plan = em.ActivationPlan.objects.create(
        name="Winter push", tenant=shops.tenant, created_by=shops.sys, target_count=10
    )
    for state, consumers in (("open", "100"), ("off_dashboard", "7000")):
        rm.CustomFieldValue.objects.create(
            custom_recap=shops.recap(shops.event(state, plan=plan), state),
            custom_field=shops.w.sampled, value=consumers, created_by=shops.sys,
        )
    brand, staff = _both(
        shops, PLANS, tenantId=to_base64("TenantType", shops.tenant.id),
        id=to_base64("ActivationPlanType", plan.id),
    )
    for out, consumers, verified in ((brand, 100, 1), (staff, 7100, 2)):
        (row,) = out["activationPlans"]
        assert row["outcomes"]["consumersSampled"] == consumers
        assert row["pipeline"] == {"executed": 2, "verified": verified}
        assert out["activationPlanResults"]["kpis"] == {
            "executedCount": 2, "verifiedCount": verified, "consumersSampled": consumers,
        }


@pytest.mark.parametrize("field", ["createBuyerPitchDeck", "createPostWaveFollowupDeck"])
def test_a_deck_on_a_public_link_counts_what_the_brand_may_open(shops, field):
    """Whoever makes it: the reader is somebody outside with the link."""
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    query, variables = (
        (DECK, _window(shops)) if field == "createBuyerPitchDeck" else (FOLLOWUP, {"market": "CA"})
    )
    decks = []
    for data in _both(shops, query, **variables):
        assert data[field]["ok"], data
        reply = Client().get(f"/api/public/pitch/{data[field]['deck']['token']}/")
        assert reply.status_code == 200
        decks.append(reply.json())
    for deck in decks:
        assert deck["kpis"]["totalVisits"] == len(COUNTED)
        assert deck["kpis"]["totalSamplesDistributed"] == CLIENT_SPEND
        assert _money(deck["kpis"]["totalSupportedCost"]) == CLIENT_SPEND
        text = str(deck)
        assert [s for s in SPEND if f"Shop {s}" in text] == list(COUNTED)
    assert decks[0]["kpis"] == decks[1]["kpis"]
