"""Chart notes, and cost rates that wait for every pay rate."""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest

from brand_insights.chart_notes import notes_between
from brand_insights.models import ChartNote
from events.tests.base import EventsGraphQLTestCase

ADD = """mutation($t: ID!, $d: String!, $k: String!, $x: String!) {
  addChartNote(tenantId: $t, date: $d, kind: $k, text: $x) {
    success message note { id date kind text } } }"""
REMOVE = "mutation($id: ID!) { removeChartNote(id: $id) { success message } }"
READ = """query($t: ID!, $s: String!, $e: String!) {
  chartNotes(tenantId: $t, startDate: $s, endDate: $e) { id date kind text } }"""


def test_range_query_compiles():
    qs = notes_between(1, date(2026, 12, 1), date(2026, 12, 31))
    assert "chartnote" in str(qs.query).lower()


@pytest.mark.django_db(transaction=True)
class TestChartNotes(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.tenant = self.create_tenant(name="Brand")
        self.other = self.create_tenant(name="Other")
        self.staff = self.create_user(
            username="cn-staff", email="cn-staff@igniteproductions.co",
            role=roles["spark_admin"], is_staff=True,
        )
        self.brand = self.create_user(
            username="cn-brand", email="cn-brand@brand.test", role=roles["client"]
        )
        self.create_tenanted_user(self.brand, self.tenant)
        self.outsider = self.create_user(
            username="cn-out", email="cn-out@other.test", role=roles["client"]
        )
        self.create_tenanted_user(self.outsider, self.other)

    async def _add(self, user, **over):
        values = {
            "t": str(self.tenant.id), "d": "2026-12-03", "k": "launch",
            "x": "  Peach   12-pack ", **over,
        }
        res = await self._execute_mutation(ADD, values, user=user)
        assert not res.errors, res.errors
        return res.data["addChartNote"]

    async def _read(self, user, start="2026-12-01", end="2026-12-31"):
        res = await self._execute_mutation(
            READ, {"t": str(self.tenant.id), "s": start, "e": end}, user=user
        )
        assert not res.errors, res.errors
        return res.data["chartNotes"]

    @pytest.mark.asyncio
    async def test_staff_write_and_only_that_brand_reads(self):
        first = await self._add(self.staff)
        again = await self._add(self.staff)
        assert first["success"] and first["note"] == again["note"]
        assert first["note"]["text"] == "Peach 12-pack"

        assert await self._read(self.brand) == [first["note"]]
        assert await self._read(self.outsider) == []
        assert await self._read(self.brand, end="2026-12-02") == []
        assert len(await self._read(self.brand, "2026-12-03", "2026-12-03")) == 1

    @pytest.mark.asyncio
    async def test_a_brand_user_cannot_write(self):
        note = (await self._add(self.staff))["note"]
        assert (await self._add(self.brand, x="Mine"))["success"] is False
        res = await self._execute_mutation(REMOVE, {"id": note["id"]}, user=self.brand)
        assert res.data["removeChartNote"]["success"] is False
        assert await self._read(self.brand) == [note]

        res = await self._execute_mutation(REMOVE, {"id": note["id"]}, user=self.staff)
        assert res.data["removeChartNote"]["success"] is True
        assert await self._read(self.brand) == []

    @pytest.mark.asyncio
    async def test_bad_notes_are_refused(self):
        for bad in (
            {"d": "soon"}, {"k": "party"}, {"x": "  "}, {"x": "a" * 81}, {"t": "999999"},
        ):
            assert (await self._add(self.staff, **bad))["success"] is False, bad
        assert not await ChartNote.objects.aexists()


def _event(**over):
    return {
        "event_id": 1, "ba_count": 1, "hours": 4.0, "labor_cost": 100.0,
        "spend": 25.0, "total_cost": 125.0, "missing_rates": 0,
        "billable_revenue": None, "invoiced_revenue": None, "is_billed": False, **over,
    }


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ([_event(), _event()], (5.0, 25.0)),
        ([_event(), _event(missing_rates=1, labor_cost=0.0)], (None, None)),
        ([_event(), _event(ba_count=0, labor_cost=0.0)], (None, None)),
    ],
)
def test_cost_rates_wait_for_every_pay_rate(events, expected):
    from events.campaign_pnl import _compute_tenant_cost_row

    with (
        patch("events.pnl.event_pnl_rows", return_value=events),
        patch(
            "events.campaign_pnl._program_output",
            return_value={"samples": 50, "engagements": 60, "units_sold": 10},
        ),
    ):
        entry = _compute_tenant_cost_row(1, "Brand", date(2026, 12, 1), date(2026, 12, 31))
    assert entry is not None
    row = entry["row"]
    assert (row.cost_per_sample, row.cost_per_unit_sold) == expected
    assert (row.cost_per_engagement is None) == (expected[0] is None)
    assert row.total_cost == 250.0 and row.samples == 50
