"""The website, the connector and the all-brands page compare a period with the
same dates: a whole month with the whole month before it, anything else with
the same number of days just before it."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from django.utils import timezone
from strawberry.relay import to_base64

from pilot.tests.test_milestone1_workspaces_and_isolation import _gql_exec
from recaps import models as rm
from recaps.period_change import PREVIOUS_PERIOD, previous_window
from spark_mcp.tests.test_counted_recaps import Shops
from spark_mcp.tools import TOOLS
from tenants.models import User

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_mcp_settings"),
]

WEBSITE = """query W($t: ID!, $start: String, $end: String) {
  tenantKpiComparison(tenantId: $t, startDate: $start, endDate: $end) {
    current { consumersReached } previous { consumersReached }
  }
  multiBrandPortfolio(startDate: $start, endDate: $end) {
    totalConsumersSampled priorTotalConsumersSampled
  }
}"""


@pytest.fixture
def shops(world):
    return Shops(world)


def _short_month_after_a_long_one(today: date) -> tuple[date, date]:
    end = today.replace(day=1) - timedelta(days=1)
    while True:
        start = end.replace(day=1)
        before = start - timedelta(days=1)
        if before.day > end.day:
            return start, end
        end = before


def _file(shops, day, consumers):
    event = shops.w._event(
        shops.tenant, timezone.make_aware(datetime.combine(day, time(19))),
        retailer=shops.w.alpha_store, state=shops.w.ca, et=shops.w.et,
    )
    rm.CustomFieldValue.objects.create(
        custom_recap=shops.recap(event, "open"), custom_field=shops.w.sampled,
        value=str(consumers), created_by=shops.sys,
    )


@pytest.mark.parametrize("whole_month", [True, False])
def test_everything_compares_with_the_same_dates(shops, whole_month):
    start, end = _short_month_after_a_long_one(shops.today)
    if not whole_month:
        end -= timedelta(days=1)
    first_before, last_before = previous_window(start, end)
    # On the first day of the longer month: outside an equal number of days.
    first_of_month = last_before.replace(day=1)
    for _ in range(10):
        _file(shops, first_of_month, 7)
        _file(shops, last_before, 20)
        _file(shops, start, 40)
    before = 10 * (20 + (7 if whole_month else 0))
    assert (first_before == first_of_month) == whole_month

    dates = {"start_date": start.isoformat(), "end_date": end.isoformat()}
    for email, kpis, drivers in zip(
        ("maya@alphabrew.test", "ops@staff.test"),
        shops.both("get_program_kpis", **dates),
        shops.both("get_period_change_drivers", **dates),
    ):
        site = _gql_exec(
            WEBSITE, user=User.objects.get(email=email), tenant=shops.tenant,
            variables={
                "t": to_base64("TenantType", shops.tenant.id),
                "start": dates["start_date"], "end": dates["end_date"],
            },
        )
        assert site.errors is None and site.data is not None, site.errors
        shown = site.data["tenantKpiComparison"]
        brands = site.data["multiBrandPortfolio"]
        assert {
            "website": shown["previous"]["consumersReached"],
            "all brands": brands["priorTotalConsumersSampled"],
            "connector": kpis["previous_period"]["consumers_sampled"],
            "drivers": drivers["consumers_sampled_before"],
        } == dict.fromkeys(("website", "all brands", "connector", "drivers"), before)
        assert {
            shown["current"]["consumersReached"], brands["totalConsumersSampled"],
            kpis["current_period"]["consumers_sampled"], drivers["consumers_sampled"],
        } == {400}
        window = (first_before.isoformat(), last_before.isoformat())
        previous = kpis["previous_period"]
        assert (previous["start_date"], previous["end_date"]) == window
        assert (drivers["previous_start_date"], drivers["previous_end_date"]) == window
        for said in (kpis["basis"], drivers["basis"]):
            assert PREVIOUS_PERIOD in said


def test_the_connector_says_which_dates_it_compares_with(shops):
    empty = shops.ask(
        shops.brand_token, "get_period_change_drivers",
        start_date="2026-01-01", end_date="2026-01-31",
    )
    assert empty["available"] is False
    texts = [
        empty["basis"],
        TOOLS["get_program_kpis"].description,
        TOOLS["get_period_change_drivers"].description,
    ]
    for text in texts:
        assert PREVIOUS_PERIOD in text
    assert "equal" not in " ".join([*texts, empty["message"]])
