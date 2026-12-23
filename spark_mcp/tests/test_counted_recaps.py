"""Which recaps the connector's numbers are made from.

One store per state a recap can be in. A brand's login counts the recaps in
its program report and the visits that never had a recap; Ignite staff count
every row that is stored. Everything goes through POST /mcp with a real token.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from gqlauth.models import UserStatus

from events import models as em
from pilot.finance import AUTO_MATCH_RECAP_SPEND_SOURCE_PREFIX
from pilot.models import (
    BrandCostLine,
    CanonicalVisit,
    CostEvidenceLink,
    CrewPurchaseAdjustment,
    RetailerSalesImport,
    RetailerSalesRow,
    VisitSubmissionSource,
)
from pilot.pos import monday_of_week
from recaps import models as rm
from recaps.receipt_audit import OCR_CREW_ADJUSTMENT_REF_PREFIX
from recaps.sku_scorecard import KIND_SKU_THEMES
from spark_mcp.tests.test_mcp import _ops_today, call, connect
from tenants.models import TenantCommentInsight

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

# State of the recap → dollars of its receipt. Every sum of these is unique.
SPEND = {
    "open": 10,
    "no_recap": 20,
    "sent_back": 40,
    "archived": 80,
    "deleted_request": 160,
    "off_dashboard": 320,
    "removed": 640,
}
COUNTED = ("open", "no_recap")
CLIENT_SPEND = sum(SPEND[s] for s in COUNTED)
STAFF_SPEND = sum(SPEND.values())


class Shops:
    def __init__(self, world):
        self.w = world
        self.sys, self.tenant = world.sys, world.tenant
        # The shared fixture's own demos are too old to be in these counts.
        em.Event.objects.filter(tenant=self.tenant).update(
            date=timezone.now() - timedelta(days=900), start_time=None
        )
        self.today = _ops_today()
        self.day = self.today - timedelta(days=2)
        self.when = timezone.make_aware(datetime.combine(self.day, time(19)))
        self.window = {
            "start_date": (self.today - timedelta(days=25)).isoformat(),
            "end_date": self.today.isoformat(),
        }
        self.product = em.Product.objects.get(tenant=self.tenant, name="AlphaFizz")
        self.request_type = em.RequestType.objects.filter(tenant=self.tenant).first()
        self.image = rm.FileType.objects.create(name="image/jpeg", created_by=self.sys)

        staff = world.create_user(
            username="ops@staff.test", email="ops@staff.test", password="pw-staff-123",
            role=world.roles["spark_admin"], is_staff=True,
        )
        world.create_tenanted_user(user=staff, tenant=self.tenant)
        UserStatus.objects.filter(user=staff).update(verified=True)
        self.client = Client()
        self.brand_token = connect(
            self.client, "maya@alphabrew.test", "pw-alpha-123", self.tenant
        )["access_token"]
        self.staff_token = connect(
            Client(), "ops@staff.test", "pw-staff-123", self.tenant
        )["access_token"]

    def ask(self, token, tool, **args):
        out = call(self.client, token, tool, args)
        assert out["isError"] is False, out
        return out["structuredContent"]

    def both(self, tool, **args):
        """The answer for the brand's login, then for staff."""
        return (
            self.ask(self.brand_token, tool, **args),
            self.ask(self.staff_token, tool, **args),
        )

    def event(self, state, *, plan=None):
        store = em.Retailer.objects.create(
            name=f"Shop {state}", tenant=self.tenant, created_by=self.sys
        )
        address = f"{store.pk} Main St, Fresno, CA"
        request = em.Request.objects.create(
            name=f"Shop {state}", address=address, tenant=self.tenant,
            request_type=self.request_type, retailer=store, date=self.when,
            activation_plan=plan, created_by=self.sys,
            deleted_at=self.when if state == "deleted_request" else None,
        )
        event = self.w._event(
            self.tenant, self.when, retailer=store, state=self.w.ca, et=self.w.et
        )
        event.request = request
        event.address = address
        event.exclude_from_dashboard = state == "off_dashboard"
        event.save()
        return event

    def recap(self, event, state, **kwargs):
        return rm.CustomRecap.objects.create(
            name=f"Recap {state}", event=event, tenant=self.tenant,
            custom_recap_template=self.w.template, created_by=self.sys,
            approved=state != "sent_back", submitted_at=self.when,
            archived_at=self.when if state == "archived" else None, **kwargs,
        )

    def visit(self, state, dollars):
        """A visit with a receipt, and the register week of its store."""
        event = self.event(state)
        visit = CanonicalVisit.objects.create(
            tenant=self.tenant, event=event, request=event.request,
            retailer=event.retailer, event_type=self.w.et,
            store_key=f"shop-{state}", store_label=f"Shop {state}",
            chain_key=f"shop-{state}", chain_label=f"Shop {state}",
            state_code="CA", visit_date=self.day,
            status=CanonicalVisit.STATUS_COMPLETED, samples_distributed=dollars,
            cached_supported_cost=Decimal(dollars), cached_total_cost=Decimal(dollars),
        )
        line = BrandCostLine(
            tenant=self.tenant, canonical_visit=visit, amount=Decimal(dollars),
            category=BrandCostLine.CAT_PRODUCT,
            source_type=BrandCostLine.SOURCE_EXPENSE_RECEIPT,
            settlement_status=BrandCostLine.SETTLEMENT_PAID,
            evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
        )
        if state == "no_recap":
            line.save()
            return visit
        recap = self.recap(event, state)
        VisitSubmissionSource.objects.create(
            tenant=self.tenant, canonical_visit=visit, custom_recap=recap,
            source_kind=VisitSubmissionSource.KIND_PORTAL_RECAP,
        )
        line.source_reference = f"{AUTO_MATCH_RECAP_SPEND_SOURCE_PREFIX}{recap.pk}"
        line.save()
        self.crew_purchase(visit, recap, units=dollars)
        if state == "removed":
            rm.CustomRecapFile.objects.filter(custom_recap=recap).delete()
            recap.delete()
        return visit

    def receipt(self, recap):
        return rm.ReceiptReading.objects.create(
            custom_recap_file=rm.CustomRecapFile.objects.create(
                custom_recap=recap, file_type=self.image, name="receipt.jpg",
                created_by=self.sys,
            ),
            status=rm.ReceiptReading.STATUS_READ,
        )

    def crew_purchase(self, visit, recap, *, units):
        reading = self.receipt(recap)
        CrewPurchaseAdjustment.objects.create(
            tenant=self.tenant, canonical_visit=visit, product=self.product,
            store_key=visit.store_key, retailer_banner=visit.chain_label,
            week_start=monday_of_week(self.day), purchase_date=self.day,
            units_purchased=units, receipt_reading=reading,
            recap_file=reading.custom_recap_file,
            transaction_ref=f"{OCR_CREW_ADJUSTMENT_REF_PREFIX}{reading.pk}:1",
        )

    def register_week(self, visit, *, units):
        week = monday_of_week(self.day)
        feed = RetailerSalesImport.objects.create(
            tenant=self.tenant, retailer_banner=visit.chain_label,
            period_start=week, period_end=week + timedelta(days=6), file_sha256="0" * 64,
        )
        RetailerSalesRow.objects.create(
            tenant=self.tenant, sales_import=feed, row_number=1,
            store_key=visit.store_key, store_label=visit.store_label,
            chain_key=visit.chain_key, product=self.product, week_start=week,
            week_end=week + timedelta(days=6), register_units=units,
            baseline_units=Decimal("5"),
        )


@pytest.fixture
def shops(world):
    return Shops(world)


def _money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"))


# ─── Visits, receipts and register units ───────────────────────────


def test_costs_count_visits_whose_recap_the_reader_may_open(shops):
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    brand, staff = shops.both("get_demo_cost_summary", **shops.window)
    assert {r["label"] for r in brand["rollups"]} == {
        f"Shop {s}" for s in COUNTED
    }
    assert brand["totals"]["visit_count"] == len(COUNTED)
    assert _money(brand["totals"]["known_total_cost"]) == CLIENT_SPEND
    assert staff["totals"]["visit_count"] == len(SPEND)
    assert _money(staff["totals"]["known_total_cost"]) == STAFF_SPEND


def test_budget_and_buyer_report_count_the_same_visits(shops):
    for state, dollars in SPEND.items():
        shops.visit(state, dollars)
    month = shops.day.strftime("%Y-%m")
    brand, staff = shops.both("get_budget_pacing_and_roi_leaderboard", month=month)
    for out, spend, states in ((brand, CLIENT_SPEND, COUNTED), (staff, STAFF_SPEND, SPEND)):
        assert _money(out["budget_pacing"]["spent_amount"]) == spend
        assert out["budget_pacing"]["visit_count"] == len(states)
        assert {r["label"] for r in out["leaderboard"]} == {f"Shop {s}" for s in states}

    brand, staff = shops.both(
        "get_buyer_report_and_merchandising_lift", limit=25, **shops.window
    )
    for out, spend, states in ((brand, CLIENT_SPEND, COUNTED), (staff, STAFF_SPEND, SPEND)):
        report = out["buyer_report"]
        assert report["total_visits"] == len(states)
        assert _money(report["total_supported_cost"]) == spend
        assert {s["store_label"] for s in report["top_stores"]} == {
            f"Shop {s}" for s in states
        }


def test_a_visit_keeps_its_fee_when_the_receipt_is_left_out(shops):
    """Two people at one demo: one recap is open, the other was sent back."""
    visit = shops.visit("open", 10)
    waiting = shops.recap(visit.event, "sent_back")
    reading = shops.receipt(waiting)
    line = BrandCostLine.objects.create(
        tenant=shops.tenant, canonical_visit=visit, amount=Decimal("40"),
        category=BrandCostLine.CAT_PRODUCT,
        source_type=BrandCostLine.SOURCE_EXPENSE_RECEIPT,
        settlement_status=BrandCostLine.SETTLEMENT_PAID,
        evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
    )
    CostEvidenceLink.objects.create(
        cost_line=line, receipt_reading=reading, recap_file=reading.custom_recap_file
    )
    BrandCostLine.objects.create(
        tenant=shops.tenant, canonical_visit=visit, amount=Decimal("300"),
        category=BrandCostLine.CAT_DEMO_FEE,
        settlement_status=BrandCostLine.SETTLEMENT_INVOICED,
        evidence_status=BrandCostLine.EVIDENCE_SUPPORTED,
    )
    brand, staff = shops.both("get_demo_cost_summary", **shops.window)
    assert _money(brand["totals"]["known_total_cost"]) == 310
    assert _money(staff["totals"]["known_total_cost"]) == 350


def test_register_units_leave_out_receipts_the_reader_cannot_open(shops):
    visit = shops.visit("open", 10)
    shops.crew_purchase(visit, shops.recap(visit.event, "sent_back"), units=40)
    shops.register_week(visit, units=100)
    brand, staff = shops.both("get_store_velocity_and_roi", **shops.window)
    assert brand["top_skus"][0]["adjusted_register_units"] == 90
    assert staff["top_skus"][0]["adjusted_register_units"] == 50
    assert brand["top_skus"][0]["register_units"] == 100


def test_a_recap_stops_counting_as_soon_as_it_is_archived(shops):
    visit = shops.visit("open", 10)
    shops.visit("no_recap", 20)

    def answers():
        cost = shops.ask(shops.brand_token, "get_demo_cost_summary", **shops.window)
        report = shops.ask(
            shops.brand_token, "get_buyer_report_and_merchandising_lift", **shops.window
        )
        return cost["totals"]["visit_count"], report["buyer_report"]["total_visits"]

    assert answers() == (2, 2)
    recap = visit.event.custom_recap.get()
    recap.archived_at = timezone.now()
    recap.save()
    assert answers() == (1, 1)
    recap.archived_at = None
    recap.save()
    assert answers() == (2, 2)


def _two_recap_visit(shops):
    """Two people at one demo. The visit holds the numbers of the first recap."""
    visit = shops.visit("open", 10)
    first = visit.event.custom_recap.get()
    second = shops.recap(visit.event, "open")
    rm.CustomFieldValue.objects.create(
        custom_recap=second, custom_field=shops.w.sampled, value="7", created_by=shops.sys
    )
    numbers = {"samples_distributed": 60, "consumers_sampled": 60, "rep_observed_units": 12}
    visit.submissions.update(**numbers)
    CanonicalVisit.objects.filter(pk=visit.pk).update(**numbers)
    # The register report needs a sales file. This one is of another store.
    shops.register_week(
        CanonicalVisit(store_key="far", store_label="Far", chain_key="far", chain_label="Far"),
        units=100,
    )
    return visit, first


def _visit_numbers(shops, token):
    """Samples and units of the one visit, as each report gives them."""
    month = shops.day.strftime("%Y-%m")
    report = shops.ask(
        token, "get_buyer_report_and_merchandising_lift", **shops.window
    )["buyer_report"]
    (store,) = (s for s in report["top_stores"] if s["store_label"] == "Shop open")
    velocity = shops.ask(token, "get_store_velocity_and_roi", **shops.window)
    board = shops.ask(token, "get_budget_pacing_and_roi_leaderboard", month=month)
    (row,) = board["leaderboard"]
    assert report["total_visits"] == 1
    return (
        store["samples_distributed"],
        store["rep_observed_units"],
        velocity["totals"]["rep_observed_units"],
        row["units"] or 0,
    )


@pytest.mark.parametrize("change", ["archived", "sent_back", "removed"])
def test_a_visit_takes_its_numbers_from_the_recap_that_is_open(shops, change):
    _visit, first = _two_recap_visit(shops)
    assert _visit_numbers(shops, shops.brand_token) == (60, 12, 12, 12)
    if change == "removed":
        rm.CustomRecapFile.objects.filter(custom_recap=first).delete()
        first.delete()
    else:
        first.approved = change != "sent_back"
        first.archived_at = timezone.now() if change == "archived" else None
        first.save()
    assert _visit_numbers(shops, shops.brand_token) == (7, 0, 0, 0)
    assert _visit_numbers(shops, shops.staff_token) == (60, 12, 12, 12)


def test_a_visit_keeps_what_another_source_sent(shops):
    visit, first = _two_recap_visit(shops)
    VisitSubmissionSource.objects.create(
        tenant=shops.tenant, canonical_visit=visit, rep_observed_units=5,
        source_kind=VisitSubmissionSource.KIND_PROVIDER_CSV,
    )
    CanonicalVisit.objects.filter(pk=visit.pk).update(rep_observed_units=17)
    assert _visit_numbers(shops, shops.brand_token) == (60, 17, 17, 17)
    first.archived_at = timezone.now()
    first.save()
    assert _visit_numbers(shops, shops.brand_token) == (7, 5, 5, 5)
    assert _visit_numbers(shops, shops.staff_token) == (60, 17, 17, 17)


def test_a_visit_of_a_recap_that_was_removed_is_not_counted(shops):
    """Older recaps and check-ins filed as a recap. A check-in sent as a form
    never had a recap, so its visit stays."""
    kinds = VisitSubmissionSource
    for dollars, sent in (
        (1, {"source_kind": kinds.KIND_LEGACY_RECAP}),
        (2, {"source_kind": kinds.KIND_WALKUP_CHECKIN}),
        (4, {"source_kind": kinds.KIND_WALKUP_CHECKIN, "raw_row": {"photos": []}}),
        (8, {"source_kind": kinds.KIND_PROVIDER_CSV}),
    ):
        kinds.objects.create(
            tenant=shops.tenant, canonical_visit=shops.visit("no_recap", dollars), **sent
        )
    brand, staff = shops.both("get_demo_cost_summary", **shops.window)
    assert _money(brand["totals"]["known_total_cost"]) == 12
    assert _money(staff["totals"]["known_total_cost"]) == 15


def test_more_visits_do_not_mean_more_queries(shops, monkeypatch):
    # One call in a hundred also clears out old rows, picked at random.
    monkeypatch.setattr("spark_mcp.throttle.random.random", lambda: 0.5)

    def queries(tool, **args):
        cache.clear()
        with CaptureQueriesContext(connection) as seen:
            shops.ask(shops.brand_token, tool, **args)
        return len(seen)

    asked = [
        ("get_demo_cost_summary", shops.window),
        ("get_store_velocity_and_roi", shops.window),
        ("get_budget_pacing_and_roi_leaderboard", {"month": shops.day.strftime("%Y-%m")}),
        ("get_buyer_report_and_merchandising_lift", shops.window),
    ]
    shops.register_week(shops.visit("open", 10), units=100)
    shops.visit("sent_back", 40)
    for tool, args in asked:
        queries(tool, **args)  # The first call also fills caches kept in memory.
    few = [queries(tool, **args) for tool, args in asked]
    for state in ("archived", "deleted_request", "off_dashboard", "removed", "no_recap"):
        shops.visit(state, SPEND[state])
    assert [queries(tool, **args) for tool, args in asked] == few


# ─── Shopper themes, store signals and plans ───────────────────────


def _comment_field(shops):
    text = rm.CustomRecapFieldType.objects.create(name="Text", created_by=shops.sys)
    return rm.CustomField.objects.create(
        name="Consumer comments", custom_recap_template=shops.w.template,
        custom_field_type=text, recap_section=rm.RecapSection.objects.first(),
        created_by=shops.sys,
    )


def test_stored_themes_are_used_for_exactly_the_comments_shown(shops, monkeypatch):
    from recaps import sku_scorecard

    field = _comment_field(shops)
    said = ("Lovely citrus taste", "Great price for the size", "Kids liked the can")
    recaps = {}
    for state in ("open", "archived"):
        event = shops.event(state)
        recap = recaps[state] = shops.recap(event, "open")
        rm.CustomRecapProductSample.objects.create(
            custom_recap=recap, product=shops.product, quantity=5, created_by=shops.sys
        )
        for line in said if state == "open" else ("Only this shopper said purple",):
            rm.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value=line, created_by=shops.sys
            )
    items = []
    real = sku_scorecard._compute_scorecard_sync

    def keep(*args, **kwargs):
        out = real(*args, **kwargs)
        items.extend(out.items)
        return out

    monkeypatch.setattr(sku_scorecard, "_compute_scorecard_sync", keep)
    args = {**shops.window}
    shops.ask(shops.brand_token, "get_sku_scorecard", **args)
    key = next(i.themes_key for i in items if i.themes_key)
    TenantCommentInsight.objects.create(
        tenant=shops.tenant, kind=KIND_SKU_THEMES, source_hash=key,
        payload={"themes": [{
            "category": "taste", "label": "Purple flavor", "sentiment": "positive",
            "mention_count": 1, "quote": "Only this shopper said purple",
        }]},
    )
    for out in shops.both("get_sku_scorecard", **args):
        assert "said purple" in str(out)

    recaps["archived"].archived_at = timezone.now()
    recaps["archived"].save()
    brand, staff = shops.both("get_sku_scorecard", **args)
    assert "purple" not in str(brand).lower()
    assert "citrus" in str(brand).lower()
    assert "said purple" in str(staff)


def test_store_signals_come_from_recaps_in_the_program_report(shops):
    field = _comment_field(shops)
    for state in ("open", "sent_back", "archived", "deleted_request", "off_dashboard"):
        rm.CustomFieldValue.objects.create(
            custom_recap=shops.recap(shops.event(state), state), custom_field=field,
            value="Store was out of stock and the manager wants to reorder two cases",
            created_by=shops.sys,
        )

    def stores(out):
        text = str(out)
        return {s for s in SPEND if f"Shop {s}" in text}

    for tool, args in (
        ("get_store_signals", {}),
        ("get_store_signals", {"lookback_days": 30}),
        ("get_recommended_next_actions", {"focus": "restock"}),
    ):
        brand, staff = shops.both(tool, **args)
        assert stores(brand) == {"open"}, (tool, args)
        assert {"open", "deleted_request", "off_dashboard"} <= stores(staff), (tool, args)
        assert "sent_back" not in stores(staff)


def test_a_distributor_login_follows_the_same_rule_on_its_own_events(shops):
    from tenants.models import User

    city = em.Location.objects.create(
        name="Fresno", code="FAT", zip="93650", state=shops.w.ca, created_by=shops.sys
    )
    ours, theirs = (
        em.Distributor.objects.create(
            name=name, email="d@test.test", location=city, tenant=shops.tenant,
            created_by=shops.sys,
        )
        for name in ("North Route", "South Route")
    )
    em.UserDistributor.objects.create(
        name="Rep", distributor=ours, created_by=shops.sys,
        user=User.objects.get(email="maya@alphabrew.test"),
    )
    field = _comment_field(shops)
    for state in ("open", "off_dashboard", "archived", "no_recap"):
        event = shops.event(state)
        em.Request.objects.filter(pk=event.request_id).update(
            distributor=theirs if state == "no_recap" else ours
        )
        rm.CustomFieldValue.objects.create(
            custom_recap=shops.recap(event, state), custom_field=field,
            value="Store was out of stock and the manager wants to reorder two cases",
            created_by=shops.sys,
        )
    for tool, args in (
        ("get_store_signals", {}),
        ("get_recommended_next_actions", {"focus": "restock"}),
    ):
        text = str(shops.ask(shops.brand_token, tool, **args))
        assert {s for s in SPEND if f"Shop {s}" in text} == {"open"}, tool


def test_a_store_dossier_leaves_out_recaps_that_are_not_in_the_report(shops):
    for state, consumers in (("open", "11"), ("deleted_request", "500"), ("archived", "700")):
        rm.CustomFieldValue.objects.create(
            custom_recap=shops.recap(shops.event(state), state),
            custom_field=shops.w.sampled, value=consumers, created_by=shops.sys,
        )
    seen = str(shops.ask(shops.brand_token, "get_store_dossier_and_coverage", store_query="Shop open"))
    assert "11" in seen
    for state in ("deleted_request", "archived"):
        out = shops.ask(
            shops.brand_token, "get_store_dossier_and_coverage", store_query=f"Shop {state}"
        )
        assert "500" not in str(out) and "700" not in str(out)


def test_plan_results_count_recaps_in_the_program_report(shops):
    plan = em.ActivationPlan.objects.create(
        name="Winter push", tenant=shops.tenant, created_by=shops.sys,
        start_date=shops.today - timedelta(days=20),
        end_date=shops.today + timedelta(days=20), target_count=10,
    )
    for state, consumers in (("open", "100"), ("off_dashboard", "7000")):
        rm.CustomFieldValue.objects.create(
            custom_recap=shops.recap(shops.event(state, plan=plan), state),
            custom_field=shops.w.sampled, value=consumers, created_by=shops.sys,
        )
    brand, staff = (
        out["plans"][0] for out in shops.both("get_activation_plan_pacing")
    )
    assert brand["actuals"]["consumers_sampled"] == 100
    assert staff["actuals"]["consumers_sampled"] == 7100
    assert (brand["pipeline"]["verified"], staff["pipeline"]["verified"]) == (1, 2)
    # How many stops were carried out is the same number for everybody.
    assert brand["pipeline"]["executed"] == staff["pipeline"]["executed"] == 2


def test_field_plan_links_count_recaps_in_the_program_report(shops):
    for state in ("open", "deleted_request", "off_dashboard", "archived", "sent_back"):
        rm.PlanRecapLink.objects.create(
            plan=em.FieldMarketingEvent.objects.create(
                tenant=shops.tenant, starts_on=shops.day, name=f"Plan {state}",
                created_by=shops.sys,
            ),
            custom_recap=shops.recap(shops.event(state), state),
            metric_keys=["samples"],
        )
    brand, staff = shops.both("get_activation_plan_pacing")
    assert brand["field_plan_recap_links_count"] == 1
    assert staff["field_plan_recap_links_count"] == 3


# ─── Shelf photos in the buyer report ──────────────────────────────


def test_the_buyer_report_answers_when_a_shelf_photo_was_read(shops):
    recap = shops.recap(shops.event("open"), "open")
    shelf = rm.FileRecapCategory.objects.create(
        name="On Shelf", tenant=shops.tenant, created_by=shops.sys
    )
    for gap in ("no", "yes"):
        rm.ShelfReading.objects.create(
            custom_recap_file=rm.CustomRecapFile.objects.create(
                custom_recap=recap, file_type=shops.image, name=f"{gap}.jpg",
                url=f"recap_files/{gap}.jpg", file_recap_category=shelf,
                created_by=shops.sys,
            ),
            status=rm.ShelfReading.STATUS_READ, product_on_shelf="yes",
            price_tag_visible="yes", out_of_stock_gap=gap,
        )
    out = shops.ask(
        shops.brand_token, "get_buyer_report_and_merchandising_lift", **shops.window
    )
    assert "shelf_placement_lift" in out
