"""One definition of "Events" behind every dashboard figure.

Events = distinct events dated in the window with at least one approved,
non-archived recap that counts toward totals. The weekly chart, the store and
state lists, the channel pills, the market map and the headline count must all
print the same number for the same window and filters.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from events.retailer_aliases import accepted_alias_map
from recaps import models as recap_models
from recaps.consumer_breakdown import consumer_rows, tenant_consumer_breakdown
from recaps.tenant_overview import (
    _inclusive_dates_to_window,
    _tenant_event_recap_counts_window,
    tenant_channel_split,
    tenant_conversion_kpis,
    tenant_market_performance,
)

START, END = date(2026, 10, 1), date(2026, 10, 31)
CHANNELS = ("store", "retail", "onprem", "field")

COUNTS_Q = """
query Counts(
  $tenantId: ID!, $startDate: String!, $endDate: String!,
  $states: [String!], $chains: [String!], $channel: String
) {
  tenantConsumerBreakdown(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate,
    states: $states, chains: $chains, channel: $channel
  ) {
    total recaps events approvedRecaps approvedEvents
    byWeek { weekStart consumers recaps events approvedRecaps approvedEvents }
    byMonth { monthStart consumers recaps events approvedRecaps approvedEvents }
    byStore { label kind consumers recaps storeKey events approvedRecaps approvedEvents }
    byRetailer { label kind consumers recaps events approvedRecaps approvedEvents }
    byState { label kind consumers recaps events approvedRecaps approvedEvents }
    storeCount stateCount retailerCount
  }
  tenantChannelSplit(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate,
    states: $states, chains: $chains
  ) {
    totalRecaps totalEvents storeEvents retailEvents onpremEvents fieldEvents
    fieldSampled fieldAvgPerEvent
  }
  tenantConversionKpis(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate,
    states: $states, chains: $chains, channel: $channel
  ) {
    sold engagements pct recaps events
    previousSold previousEngagements previousRecaps previousEvents
    byWeek { weekStart sold base recaps events pct }
    previousByWeek { weekStart sold base recaps events pct }
    byMonth { monthStart sold base recaps events pct }
    previousByMonth { monthStart sold base recaps events pct }
  }
  tenantMarketPerformance(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate,
    states: $states, chains: $chains
  ) { state eventCount recapCount consumersReached }
}
"""


@pytest.mark.django_db(transaction=True)
class TestEventCountParity(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Parity Brand")
        self.other = self.create_tenant(name="Parity Other")
        self.number = recap_models.CustomRecapFieldType.objects.create(
            name="Number", created_by=self.sys
        )
        self.section = recap_models.RecapSection.objects.create(
            name="Sampling", tenant=self.tenant, created_by=self.sys
        )
        self.programs = {
            key: self._program(key, name)
            for key, name in (
                ("retail", "Retail Sampling"),
                ("onprem", "On-Premise"),
                ("field", "Event Activation"),
                ("seeding", "Product Seeding"),
            )
        }
        self.states = {
            code: event_models.State.objects.create(
                name=name, code=code, created_by=self.sys
            )
            for code, name in (("CA", "California"), ("TX", "Texas"), ("NV", "Nevada"))
        }
        self.retailers = {
            name: event_models.Retailer.objects.create(
                name=name, tenant=self.tenant, created_by=self.sys
            )
            for name in ("Costco", "Kroger")
        }
        self.distributors = {
            key: event_models.Distributor.objects.create(
                name=key,
                email=f"{key}@parity.test",
                tenant=self.tenant,
                created_by=self.sys,
            )
            for key in ("north", "south")
        }
        self.request_type = event_models.RequestType.objects.create(
            name="Retail Sampling", tenant=self.tenant, created_by=self.sys
        )

    # -- fixture helpers ------------------------------------------------

    def _program(self, key, name):
        event_type = event_models.EventType.objects.create(
            name=name, slug=f"parity-{key}", tenant=self.tenant, created_by=self.sys
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name=f"Parity {name}",
            event_type=event_type,
            tenant=self.tenant,
            created_by=self.sys,
        )
        fields = {
            short: recap_models.CustomField.objects.create(
                name=label,
                custom_recap_template=template,
                custom_field_type=self.number,
                recap_section=self.section,
                created_by=self.sys,
            )
            for short, label in (
                ("sampled", "Total number of consumers sampled"),
                ("sold", "How many single cans did consumers purchase?"),
                ("dry", "Dry demo? (no product tasted)"),
                ("engaged", "People engaged"),
            )
        }
        return event_type, template, fields

    def _event(
        self,
        day,
        *,
        program="retail",
        state=None,
        store=None,
        distributor=None,
        month=10,
        tenant=None,
        **kwargs,
    ):
        kwargs.setdefault("date", timezone.make_aware(datetime(2026, month, day, 18)))
        return event_models.Event.objects.create(
            name=f"{program} {month}-{day}",
            tenant=tenant or self.tenant,
            address="1 Main St",
            event_type=self.programs[program][0],
            state=self.states[state] if state else None,
            retailer=self.retailers[store] if store else None,
            distributor=self.distributors[distributor] if distributor else None,
            created_by=self.sys,
            updated_by=self.sys,
            **kwargs,
        )

    def _request(self, day, *, distributor=None, **kwargs):
        return event_models.Request.objects.create(
            name="Gig",
            address="1 Main St",
            request_type=self.request_type,
            tenant=self.tenant,
            created_by=self.sys,
            distributor=self.distributors[distributor] if distributor else None,
            date=timezone.make_aware(datetime(2026, 10, day, 18)),
            **kwargs,
        )

    def _custom(
        self, event, *, program="retail", approved=True, archived=False, **answers
    ):
        _type, template, fields = self.programs[program]
        extra = {
            key: answers.pop(key)
            for key in ("exclude_from_aggregates",)
            if key in answers
        }
        recap = recap_models.CustomRecap.objects.create(
            name="r",
            approved=approved,
            event=event,
            tenant=event.tenant,
            custom_recap_template=template,
            created_by=self.sys,
            archived_at=timezone.now() if archived else None,
            **extra,
        )
        for key, value in answers.items():
            recap_models.CustomFieldValue.objects.create(
                custom_recap=recap,
                custom_field=fields[key],
                value=str(value),
                created_by=self.sys,
            )
        return recap

    def _legacy(self, event, *totals, approved=True, products_sold=0):
        """A legacy recap with one engagement row per total (None = blank)."""
        recap = recap_models.Recap.objects.create(
            name="legacy",
            event=event,
            approved=approved,
            products_sold=products_sold,
            created_by=self.sys,
            updated_by=self.sys,
        )
        for total in totals:
            recap_models.ConsumerEngagements.objects.create(
                recap=recap,
                total_consumer=total,
                created_by=self.sys,
                updated_by=self.sys,
            )
        return recap

    def _seed(self):
        """13 counted events (15 recaps) in October, and everything that must not count."""
        # Two approved recaps on one event: one event.
        twice = self._event(6, state="CA", store="Costco", distributor="north")
        self._custom(twice, sampled=100, sold=20)
        self._custom(twice, sampled=40, sold=5)
        # Approved, but nobody wrote down how many were sampled.
        self._custom(self._event(7, state="TX", store="Kroger"))
        self._legacy(self._event(8, state="TX", store="Kroger"))
        # A legacy count left blank is not a zero; a recorded zero is.
        self._legacy(
            self._event(13, state="CA", store="Costco", distributor="north"), None
        )
        self._legacy(self._event(14, state="CA", store="Costco"), 0)
        self._legacy(
            self._event(
                15,
                state="TX",
                store="Kroger",
                request=self._request(15, distributor="south"),
            ),
            60,
            products_sold=12,
        )
        # A dry demo: engaged and sold, nobody sampled.
        self._custom(
            self._event(9, state="TX", store="Kroger", distributor="north"),
            dry="Yes",
            engaged=22,
            sold=3,
        )
        self._custom(
            self._event(20, program="onprem", state="CA"),
            program="onprem",
            sampled=30,
            sold=9,
        )
        self._custom(
            self._event(21, program="field", state="TX"), program="field", sampled=500
        )
        self._custom(self._event(22, program="field", state="TX"), program="field")
        # Neither a store nor a field channel: in the total only.
        self._custom(
            self._event(23, program="seeding", state="CA"),
            program="seeding",
            sampled=10,
        )
        # An old-style and a new-style recap on one event: one event.
        both = self._event(27, state="CA", store="Costco")
        self._legacy(both, 25)
        self._custom(both, sampled=35, sold=4)

        # No date of its own: its start time places it.
        self._custom(
            self._event(
                28,
                state="CA",
                date=None,
                start_time=timezone.make_aware(datetime(2026, 10, 28, 18)),
            ),
            sampled=15,
        )

        # Not counted: only booked, or its one recap waits for approval.
        self._event(10, state="NV")
        self._custom(self._event(11, state="NV"), sampled=999, sold=999, approved=False)
        # Not counted: archived, deleted, kept off the dashboard, agency filing.
        self._custom(self._event(12, state="CA"), sampled=999, sold=999, archived=True)
        self._custom(
            self._event(
                12, state="CA", request=self._request(12, deleted_at=timezone.now())
            ),
            sampled=999,
            sold=999,
        )
        self._custom(
            self._event(12, state="CA", exclude_from_dashboard=True),
            sampled=999,
            sold=999,
        )
        self._custom(
            self._event(12, state="CA"),
            sampled=999,
            sold=999,
            exclude_from_aggregates=True,
        )
        # The event's date wins over its start time: this one is November's.
        self._custom(
            self._event(
                2,
                month=11,
                state="CA",
                store="Costco",
                start_time=timezone.make_aware(datetime(2026, 10, 30, 18)),
            ),
            sampled=999,
            sold=999,
        )
        # The calendar month before.
        self._custom(
            self._event(8, month=9, state="CA", store="Costco"), sampled=80, sold=8
        )
        self._custom(
            self._event(16, month=9, state="CA", store="Costco"), sampled=20, sold=4
        )
        # Another brand.
        self._custom(self._event(6, state="CA", tenant=self.other), sampled=999)

    def _shared(self, **filters):
        cache.clear()
        return _tenant_event_recap_counts_window(
            self.tenant.id, _inclusive_dates_to_window(START, END), **filters
        )

    def _filters(self) -> dict[str, dict]:
        north, south = (self.distributors[k].id for k in ("north", "south"))
        return {
            "none": {},
            "CA": {"states": ["CA"]},
            "TX": {"states": ["TX"]},
            "NV": {"states": ["NV"]},
            "CA and TX": {"states": ["CA", "TX"]},
            "Costco": {"chains": ["Costco"]},
            "Kroger": {"chains": ["Kroger"]},
            "north": {"distributor_ids": [north]},
            "south": {"distributor_ids": [south]},
            "north in TX": {"distributor_ids": [north], "states": ["TX"]},
            "Costco in CA": {"chains": ["Costco"], "states": ["CA"]},
        }

    # -- the count ------------------------------------------------------

    def test_approved_events_equal_the_shared_count_under_every_filter(self):
        self._seed()
        seen = {}
        for name, filters in self._filters().items():
            shared = self._shared(**filters)
            data = tenant_consumer_breakdown(self.tenant.id, START, END, **filters)
            assert (data["approved_events"], data["approved_recaps"]) == shared, name
            seen[name] = shared
        assert seen["none"] == (13, 15)
        # Every filter that should find something did.
        assert {name for name, (events, _r) in seen.items() if not events} == {"NV"}
        assert seen["CA"][0] + seen["TX"][0] == 13

    def test_each_channel_equals_the_shared_count_of_that_channel(self):
        self._seed()
        split = tenant_channel_split(self.tenant.id, START, END)
        assert split["total_events"] == self._shared()[0] == 13
        types = {
            "store": ("retail", "onprem"),
            "retail": ("retail",),
            "onprem": ("onprem",),
            "field": ("field",),
        }
        counts = {
            channel: tenant_consumer_breakdown(
                self.tenant.id, START, END, channel=channel
            )
            for channel in CHANNELS
        }
        for channel, programs in types.items():
            # The shared count has no channel argument, so take every other
            # program off the dashboard and count what is left.
            others = event_models.Event.objects.filter(
                tenant=self.tenant, exclude_from_dashboard=False
            ).exclude(event_type__in=[self.programs[key][0] for key in programs])
            hidden = list(others.values_list("id", flat=True))
            others.update(exclude_from_dashboard=True)
            shared = self._shared()
            event_models.Event.objects.filter(id__in=hidden).update(
                exclude_from_dashboard=False
            )
            data = counts[channel]
            assert (data["approved_events"], data["approved_recaps"]) == shared, channel
            assert split[f"{channel}_events"] == shared[0], channel
        assert {c: counts[c]["approved_events"] for c in CHANNELS} == {
            "store": 10,
            "retail": 9,
            "onprem": 1,
            "field": 2,
        }

    def test_weeks_add_up_to_the_totals(self):
        self._seed()
        cases: list[dict] = [
            *self._filters().values(),
            *({"channel": c} for c in CHANNELS),
        ]
        for filters in cases:
            data = tenant_consumer_breakdown(self.tenant.id, START, END, **filters)
            weeks = data["by_week"]
            for total, week in (
                ("total", "consumers"),
                ("recaps", "recaps"),
                ("events", "events"),
                ("approved_recaps", "approved_recaps"),
                ("approved_events", "approved_events"),
            ):
                assert sum(w[week] for w in weeks) == data[total], (filters, total)
        assert [
            w["week_start"]
            for w in tenant_consumer_breakdown(self.tenant.id, START, END)["by_week"]
        ] == [
            "2026-09-28",
            "2026-10-05",
            "2026-10-12",
            "2026-10-19",
            "2026-10-26",
        ]

    def test_months_add_up_to_the_totals_under_every_filter(self):
        self._seed()
        start, end = date(2026, 9, 1), date(2026, 11, 30)
        cases: list[dict] = [
            *self._filters().values(),
            *({"channel": c} for c in CHANNELS),
        ]
        for filters in cases:
            data = tenant_consumer_breakdown(self.tenant.id, start, end, **filters)
            for total, month in (
                ("total", "consumers"),
                ("recaps", "recaps"),
                ("events", "events"),
                ("approved_recaps", "approved_recaps"),
                ("approved_events", "approved_events"),
            ):
                assert sum(m[month] for m in data["by_month"]) == data[total], filters
            tile = tenant_conversion_kpis(self.tenant.id, start, end, **filters)
            for total, month in (
                ("sold", "sold"),
                ("engagements", "base"),
                ("recaps", "recaps"),
                ("events", "events"),
            ):
                assert sum(m[month] for m in tile["by_month"]) == tile[total], filters

    def test_a_week_across_two_months_is_split_by_event_date(self):
        # Monday September 28 to Sunday October 4, 2026 is one week.
        self._custom(self._event(29, month=9, store="Costco"), sampled=70, sold=7)
        self._custom(self._event(2, month=10, store="Costco"), sampled=30, sold=6)
        # The day before the window opens is in neither.
        self._custom(self._event(14, month=9, store="Costco"), sampled=999, sold=999)
        window = (date(2026, 9, 15), date(2026, 12, 2))

        data = tenant_consumer_breakdown(self.tenant.id, *window)
        assert next(w for w in data["by_week"] if w["consumers"])["consumers"] == 100
        assert [
            (m["month_start"], m["consumers"], m["events"], m["approved_events"])
            for m in data["by_month"]
        ] == [
            ("2026-09-01", 70, 1, 1),
            ("2026-10-01", 30, 1, 1),
            # Nothing happened: the month is there, with zeros.
            ("2026-11-01", 0, 0, 0),
            ("2026-12-01", 0, 0, 0),
        ]
        tile = tenant_conversion_kpis(self.tenant.id, *window)
        assert [
            (m["month_start"], m["sold"], m["base"], m["events"], m["pct"])
            for m in tile["by_month"]
        ] == [
            ("2026-09-01", 7, 70, 1, 10.0),
            ("2026-10-01", 6, 30, 1, 20.0),
            ("2026-11-01", 0, 0, 0, None),
            ("2026-12-01", 0, 0, 0, None),
        ]

    def test_two_recaps_on_one_event_are_one_event_in_its_month(self):
        self._seed()
        data = tenant_consumer_breakdown(self.tenant.id, START, END)
        [october] = data["by_month"]
        assert (october["approved_events"], october["approved_recaps"]) == (13, 15)

    def test_a_whole_month_is_compared_with_the_calendar_month_before(self):
        # October has 31 days: an equal number of days would reach August 31.
        self._custom(self._event(31, month=8, store="Costco"), sampled=999, sold=999)
        self._custom(self._event(1, month=9, store="Costco"), sampled=50, sold=5)
        tile = tenant_conversion_kpis(self.tenant.id, START, END)
        assert (tile["previous_sold"], tile["previous_engagements"]) == (5, 50)
        assert [m["month_start"] for m in tile["previous_by_month"]] == ["2026-09-01"]
        assert tile["previous_label"] == "Sep 1 – Sep 30, 2026"

    def test_a_blank_number_is_approved_but_never_sampled(self):
        self._seed()
        data = tenant_consumer_breakdown(self.tenant.id, START, END)
        # 13 events, 8 of them with a recorded number (one of those is a 0).
        assert (data["events"], data["recaps"], data["total"]) == (8, 10, 815)
        rows = consumer_rows(self.tenant.id, START, END, include_archived=False)
        assert all(r["sampled"] for r in rows)
        assert sorted(r["consumers"] for r in rows) == [
            0,
            10,
            15,
            25,
            30,
            35,
            40,
            60,
            100,
            500,
        ]
        everything = consumer_rows(
            self.tenant.id, START, END, include_archived=False, include_unsampled=True
        )
        blank = [r for r in everything if not r["sampled"]]
        assert everything[: len(rows)] == rows
        assert len(blank) == 5 and {r["consumers"] for r in blank} == {0}

    def test_nobody_recorded_a_number(self):
        self._custom(self._event(7, state="TX", store="Kroger"))
        self._legacy(self._event(13, state="CA", store="Costco"), None, None)
        data = tenant_consumer_breakdown(self.tenant.id, START, END)
        assert (
            (data["approved_events"], data["approved_recaps"])
            == self._shared()
            == (2, 2)
        )
        assert (data["events"], data["recaps"], data["total"]) == (0, 0, 0)
        assert data["by_store"] == data["by_state"] == data["by_retailer"] == []
        assert sum(w["approved_events"] for w in data["by_week"]) == 2

    def test_rows_carry_both_counts(self):
        self._seed()
        data = tenant_consumer_breakdown(self.tenant.id, START, END)
        costco = next(r for r in data["by_retailer"] if r["label"] == "Costco")
        # Oct 6 (2 recaps), 13 (blank), 14 (a recorded 0) and 27 (2 recaps).
        assert (costco["events"], costco["recaps"]) == (3, 5)
        assert (costco["approved_events"], costco["approved_recaps"]) == (4, 6)
        states = {r["label"]: r["approved_events"] for r in data["by_state"]}
        for code, events in states.items():
            assert events == self._shared(states=[code])[0], code

    # -- the channel split ----------------------------------------------

    def test_field_average_divides_by_events_with_a_number(self):
        self._seed()
        split = tenant_channel_split(self.tenant.id, START, END)
        # 500 sampled at one of the two field events; the other left it blank.
        assert (split["field_events"], split["field_sampled"]) == (2, 500)
        assert split["field_avg_per_event"] == 500.0
        assert split["total_recaps"] == 15

    # -- the market map -------------------------------------------------

    def test_market_map_counts_the_same_events_and_keeps_booked_only_states(self):
        self._seed()
        market = {
            r["state"]: r
            for r in tenant_market_performance(self.tenant.id, start=START, end=END)
        }
        assert set(market) == {"CA", "TX", "NV"}
        for code, row in market.items():
            assert (row["event_count"], row["recap_count"]) == self._shared(
                states=[code]
            ), code
        # Two events are booked in Nevada and neither has an approved recap.
        assert (market["NV"]["event_count"], market["NV"]["recap_count"]) == (0, 0)
        assert sum(r["event_count"] for r in market.values()) == 13

    # -- weekly conversion ----------------------------------------------

    def test_conversion_weeks_add_up_to_the_tile(self):
        self._seed()
        cases: list[dict] = [{"channel": c} for c in ("all", *CHANNELS)] + list(
            self._filters().values()
        )
        for kwargs in cases:
            tile = tenant_conversion_kpis(self.tenant.id, START, END, **kwargs)
            for side, weeks in (("", "by_week"), ("previous_", "previous_by_week")):
                for field, total in (
                    ("sold", "sold"),
                    ("base", "engagements"),
                    ("recaps", "recaps"),
                    ("events", "events"),
                ):
                    assert sum(w[field] for w in tile[weeks]) == tile[side + total], (
                        kwargs,
                        side,
                        field,
                    )

    def test_conversion_weeks_values(self):
        self._seed()
        tile = tenant_conversion_kpis(self.tenant.id, START, END)
        # Oct 5: 140 sampled + 22 engaged at the dry demo; 25 + 3 units.
        # Oct 12: the legacy 60 / 12; the blank and the 0 are not in a rate.
        # Oct 19: on-premise 30 / 9. The field event and the seeding are not in it.
        # Oct 26: 35 / 4 plus the legacy 25 and the undated-event 15.
        assert [
            (w["week_start"], w["sold"], w["base"], w["recaps"], w["events"], w["pct"])
            for w in tile["by_week"]
        ] == [
            ("2026-09-28", 0, 0, 0, 0, None),
            ("2026-10-05", 28, 162, 3, 2, 17.3),
            ("2026-10-12", 12, 60, 1, 1, 20.0),
            ("2026-10-19", 9, 30, 1, 1, 30.0),
            ("2026-10-26", 4, 75, 3, 2, 5.3),
        ]
        assert (tile["previous_sold"], tile["previous_engagements"]) == (12, 100)
        assert (tile["previous_recaps"], tile["previous_events"]) == (2, 2)
        assert [w["week_start"] for w in tile["previous_by_week"]] == [
            "2026-08-31",
            "2026-09-07",
            "2026-09-14",
            "2026-09-21",
            "2026-09-28",
        ]

    def test_field_channel_has_empty_conversion_weeks(self):
        self._seed()
        tile = tenant_conversion_kpis(self.tenant.id, START, END, channel="field")
        assert (tile["sold"], tile["engagements"], tile["events"]) == (0, 0, 0)
        assert len(tile["by_week"]) == 5
        assert all(w["pct"] is None and w["events"] == 0 for w in tile["by_week"])

    # -- cost -----------------------------------------------------------

    @pytest.mark.parametrize(
        ("reader", "limit"),
        [
            (tenant_consumer_breakdown, 16),
            (tenant_conversion_kpis, 17),
            (tenant_channel_split, 38),
        ],
    )
    def test_no_more_queries_than_before_the_counts_were_added(self, reader, limit):
        self._seed()
        cache.clear()
        # Spellings are read once per brand and cached; not part of this budget.
        accepted_alias_map(self.tenant.id)
        with CaptureQueriesContext(connection) as ctx:
            reader(self.tenant.id, START, END)
        assert len(ctx) <= limit

    # -- through GraphQL ------------------------------------------------

    def _user(self, role, **kwargs):
        user = self.create_user(
            username=f"{role}@parity.com",
            email=f"{role}@parity.com",
            role=self.roles[role],
            password="password123",
            **kwargs,
        )
        return user

    def _brand_user(self):
        user = self._user("client")
        self.create_tenanted_user(user=user, tenant=self.tenant)
        return user

    def _staff_user(self):
        return self._user("spark_admin", is_staff=True)

    def _distributor_user(self):
        user = self._brand_user()
        event_models.UserDistributor.objects.create(
            user=user, distributor=self.distributors["north"], created_by=self.sys
        )
        return user

    async def _query(self, user, **variables):
        res = await self._execute_mutation(
            COUNTS_Q,
            {
                "tenantId": str(self.tenant.id),
                "startDate": START.isoformat(),
                "endDate": END.isoformat(),
                **variables,
            },
            self.endpoint_path,
            user=user,
        )
        assert res.errors is None, res.errors
        return res.data

    @pytest.mark.asyncio
    @pytest.mark.parametrize("who", ["_brand_user", "_staff_user"])
    async def test_through_the_schema(self, who):
        await sync_to_async(self._seed)()
        user = await sync_to_async(getattr(self, who))()
        data = await self._query(user)
        breakdown = data["tenantConsumerBreakdown"]
        assert (breakdown["approvedEvents"], breakdown["approvedRecaps"]) == (13, 15)
        assert (breakdown["events"], breakdown["recaps"]) == (8, 10)
        assert sum(w["approvedEvents"] for w in breakdown["byWeek"]) == 13
        assert sum(w["events"] for w in breakdown["byWeek"]) == 8
        assert breakdown["byMonth"] == [
            {
                "monthStart": "2026-10-01",
                "consumers": breakdown["total"],
                "recaps": 10,
                "events": 8,
                "approvedRecaps": 15,
                "approvedEvents": 13,
            }
        ]
        for rows in ("byStore", "byRetailer", "byState"):
            assert all(
                r["approvedEvents"] >= r["events"] > 0 for r in breakdown[rows]
            ), rows
        split = data["tenantChannelSplit"]
        assert (split["totalEvents"], split["totalRecaps"]) == (13, 15)
        assert (split["storeEvents"], split["fieldEvents"]) == (10, 2)
        tile = data["tenantConversionKpis"]
        assert (tile["events"], tile["previousEvents"]) == (6, 2)
        assert sum(w["sold"] for w in tile["byWeek"]) == tile["sold"]
        assert sum(w["base"] for w in tile["byWeek"]) == tile["engagements"]
        assert (
            sum(w["base"] for w in tile["previousByWeek"])
            == tile["previousEngagements"]
        )
        assert tile["byMonth"] == [
            {
                "monthStart": "2026-10-01",
                "sold": tile["sold"],
                "base": tile["engagements"],
                "recaps": tile["recaps"],
                "events": 6,
                "pct": tile["pct"],
            }
        ]
        assert [m["monthStart"] for m in tile["previousByMonth"]] == ["2026-09-01"]
        assert tile["byWeek"][0] == {
            "weekStart": "2026-09-28",
            "sold": 0,
            "base": 0,
            "recaps": 0,
            "events": 0,
            "pct": None,
        }
        market = {m["state"]: m["eventCount"] for m in data["tenantMarketPerformance"]}
        assert market["NV"] == 0 and sum(market.values()) == 13

    @pytest.mark.asyncio
    async def test_through_the_schema_with_filters(self):
        await sync_to_async(self._seed)()
        user = await sync_to_async(self._brand_user)()
        for variables, filters in (
            ({"states": ["TX"]}, {"states": ["TX"]}),
            ({"chains": ["Costco"]}, {"chains": ["Costco"]}),
        ):
            shared = await sync_to_async(self._shared)(**filters)
            data = await self._query(user, **variables)
            assert data["tenantConsumerBreakdown"]["approvedEvents"] == shared[0]
            assert data["tenantChannelSplit"]["totalEvents"] == shared[0]
        data = await self._query(user, channel="field")
        assert data["tenantConsumerBreakdown"]["approvedEvents"] == 2
        assert data["tenantConsumerBreakdown"]["events"] == 1

    @pytest.mark.asyncio
    async def test_a_distributor_user_sees_only_their_events(self):
        await sync_to_async(self._seed)()
        user = await sync_to_async(self._distributor_user)()
        shared = await sync_to_async(self._shared)(
            distributor_ids=[self.distributors["north"].id]
        )
        data = await self._query(user)
        assert shared == (3, 4)
        assert data["tenantConsumerBreakdown"]["approvedEvents"] == 3
        assert data["tenantChannelSplit"]["totalEvents"] == 3
        assert sum(m["eventCount"] for m in data["tenantMarketPerformance"]) == 3
