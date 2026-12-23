"""One name per store and one row per chain, on the screens beside the report:
Account Map, request totals, store links, top doors and city lists. Code that
matches or writes stored data still reads only the names staff accepted.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from config.schema_client import schema_clients
from events import models as em
from events.market import tidy_city
from events.request_intake import match_store
from events.retailer_aliases import accepted_alias_map, alias_key
from events.retailer_merge import merge_retailers_in_tenant
from events.tests.base import EventsGraphQLTestCase
from recaps import models as rm
from recaps.recap_location import ChainIndex
from recaps.store_places import named_store_links

MAP_QUERY = """
query AccountMapQuery($tenantId: ID, $first: Int, $offset: Int) {
  accountMapPins(tenantId: $tenantId, first: $first, offset: $offset) {
    address name retailerName locationName storeKey
  }
}
"""

ROLLUP_QUERY = """
query Rollup($tenantId: ID!, $startDate: Date!, $endDate: Date!, $chains: [String!]) {
  tenantRequestsRollup(
    tenantId: $tenantId, startDate: $startDate, endDate: $endDate, chains: $chains
  ) { totalCount topRetailers { name count } }
}
"""


@pytest.mark.parametrize(
    "typed,shown",
    [
        ("POMONA", "Pomona"),
        ("pomona ", "Pomona"),
        ("st. louis", "St. Louis"),
        ("DEKALB", "DeKalb"),
        ("MCALLEN", "McAllen"),
        ("O'FALLON", "O'Fallon"),
        ("O'Fallon", "O'Fallon"),
        ("McAllen", "McAllen"),
        ("DeKalb", "DeKalb"),
        ("Winston-Salem", "Winston-Salem"),
        ("NY", "NY"),
        ("", ""),
        (None, ""),
    ],
)
def test_a_city_reads_one_way(typed, shown):
    assert tidy_city(typed) == shown


@pytest.mark.django_db(transaction=True)
class TestOneNameOnEveryScreen(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Screens Brand")
        self.admin = self.create_user(
            username="screens-admin",
            email="screens@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        self.client_user = self.create_user(
            username="screens-client",
            email="screens-client@brand.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        self.rt = em.RequestType.objects.create(
            name="Retail", tenant=self.tenant, created_by=self.sys
        )
        self.approved = em.RequestStatus.objects.create(
            name="Approved", tenant=self.tenant, created_by=self.sys
        )
        self.when = timezone.now() - timedelta(days=3)

    def _request(self, store, address, point=(27.95, -82.46)):
        retailer, _ = em.Retailer.objects.get_or_create(
            name=store, tenant=self.tenant, defaults={"created_by": self.sys}
        )
        return em.Request.objects.create(
            name="visit",
            address=address,
            request_type=self.rt,
            tenant=self.tenant,
            created_by=self.sys,
            status=self.approved,
            retailer=retailer,
            date=self.when,
            coordinates=list(point),
        )

    def _filed(self, request, sampled, sold):
        """An approved recap of the visit, with its two counts."""
        event = self.create_event(
            name="shift",
            tenant=self.tenant,
            request=request,
            date=self.when,
            address=request.address,
        )
        em.Event.objects.filter(pk=event.pk).update(retailer=request.retailer)
        made = {"created_by": self.sys}
        kind, _ = em.EventType.objects.get_or_create(
            name="Retail", slug="screens-retail", tenant=self.tenant, defaults=made
        )
        template, _ = rm.CustomRecapTemplate.objects.get_or_create(
            name="Retail", event_type=kind, tenant=self.tenant, defaults=made
        )
        recap = rm.CustomRecap.objects.create(
            name="filed",
            tenant=self.tenant,
            event_id=event.pk,
            approved=True,
            custom_recap_template=template,
            **made,
        )
        text, _ = rm.CustomRecapFieldType.objects.get_or_create(
            name="Number", defaults=made
        )
        section, _ = rm.RecapSection.objects.get_or_create(
            name="Visit", tenant=self.tenant, defaults=made
        )
        for name, value in (("Consumers sampled", sampled), ("Cans sold", sold)):
            field, _ = rm.CustomField.objects.get_or_create(
                name=name,
                custom_recap_template=template,
                custom_field_type=text,
                recap_section=section,
                defaults=made,
            )
            rm.CustomFieldValue.objects.create(
                custom_recap=recap, custom_field=field, value=str(value), **made
            )

    def _seed(self):
        self._request("Total Wine", "1 A St, POMONA, CA 91766", [34.05, -117.75])
        self._request("TOTAL WINES #903", "2 B St, Tampa, FL 33602", [27.95, -82.46])
        self._request("HEB #614", "3 C St, Austin, TX 78701", [30.27, -97.74])
        self._request("Total Wine Bar", "4 D St, Tampa, FL 33602", [27.96, -82.47])
        self._request("Joes market", "5 E St, Tampa, FL 33602", [27.97, -82.48])

    @pytest.mark.asyncio
    async def test_one_brand_and_all_brand_maps_name_a_store_the_same_way(self):
        from asgiref.sync import sync_to_async

        await sync_to_async(self._seed)()
        names = []
        for tenant_id in (str(self.tenant.id), None):
            result = await self._execute_mutation(
                MAP_QUERY,
                {"tenantId": tenant_id, "first": 50, "offset": 0},
                user=self.admin,
            )
            assert result.errors is None, result.errors
            names.append(
                {
                    p["address"]: (p["name"], p["retailerName"], p["locationName"])
                    for p in result.data["accountMapPins"]
                }
            )
        one, every = names
        assert one == every
        shown = {address: row[1] for address, row in one.items()}
        assert shown["1 A St, POMONA, CA 91766"] == "Total Wine & More"
        assert shown["2 B St, Tampa, FL 33602"] == "Total Wine & More #903"
        assert shown["4 D St, Tampa, FL 33602"] == "Total Wine Bar"
        assert one["1 A St, POMONA, CA 91766"][2] == "Pomona"

    @pytest.mark.asyncio
    async def test_request_totals_merge_a_chain_before_the_list_is_cut(self):
        from asgiref.sync import sync_to_async

        from events.request_rollups import TOP_RETAILERS_LIMIT

        def seed():
            for i in range(TOP_RETAILERS_LIMIT + 2):
                for _ in range(2):
                    self._request(
                        f"Corner {chr(65 + i)} Shop", f"{i} Z St, Tampa, FL 33602"
                    )
            for i, name in enumerate(
                ("Walmart #1", "Walmart #22", "WALMART", "Wal-Mart")
            ):
                self._request(name, f"{i} Y St, Tampa, FL 33602")

        await sync_to_async(seed)()
        window = {
            "tenantId": str(self.tenant.id),
            "startDate": (self.when.date() - timedelta(days=2)).isoformat(),
            "endDate": (self.when.date() + timedelta(days=2)).isoformat(),
        }
        for user in (self.admin, self.client_user):
            result = await self._execute_mutation(ROLLUP_QUERY, window, user=user)
            assert result.errors is None, result.errors
            top = result.data["tenantRequestsRollup"]["topRetailers"]
            assert top[0] == {"name": "Walmart", "count": 4}
            assert len(top) == TOP_RETAILERS_LIMIT
        only = await self._execute_mutation(
            ROLLUP_QUERY, {**window, "chains": ["Walmart"]}, user=self.client_user
        )
        assert only.errors is None, only.errors
        assert only.data["tenantRequestsRollup"]["totalCount"] == 4

    def test_a_store_link_opens_from_a_merged_label_and_from_the_typed_name(self):
        self._seed()
        links = {
            row["name"]: row["store_key"] for row in named_store_links(self.tenant.id)
        }
        # Two stores: the label is all of them, under any spelling.
        assert "Total Wine & More" not in links and "Total Wine" not in links
        assert links["Total Wine & More #903"] == links["TOTAL WINES #903"]
        # The chain has one store, so its row on the chart opens it.
        assert links["H-E-B"] == links["HEB #614"]
        assert links["Total Wine Bar"] not in (
            links["H-E-B"],
            links["Total Wine & More #903"],
        )

    def test_two_branches_in_one_state_are_two_doors(self):
        from pilot.executive_snapshot import _top_converting_doors_for_window
        from recaps.tenant_overview import conversion_window_totals

        tampa = ("1 A St, Tampa, FL 33602", [27.95, -82.46])
        for store, place, sold in (
            ("Total Wine", tampa, 10),
            ("Total Wine & More", ("2 B St, Miami, FL 33101", [25.77, -80.19]), 40),
            # The first store again, typed another way.
            ("TOTAL WINES", tampa, 20),
        ):
            self._filed(self._request(store, *place), sampled=100, sold=sold)
        day = self.when.date()
        window = (day - timedelta(days=2), day + timedelta(days=2))
        rate = conversion_window_totals(self.tenant.id, *window, detail=True)
        doors = _top_converting_doors_for_window(
            self.tenant.id, *window, conversion_recaps=rate["recaps"]
        )
        assert [
            (d["store_name"], d["recaps"], d["consumers_sampled"], d["units_sold"])
            for d in doors
        ] == [("Total Wine & More", 1, 100, 40), ("Total Wine & More", 2, 200, 30)]

    def test_matching_stored_data_reads_only_accepted_names(self):
        self._seed()
        em.RetailerAlias.objects.create(
            tenant=self.tenant,
            alias_name="Joes market",
            alias_key=alias_key("Joes market"),
            canonical_name="Joe's Market",
            kind="chain",
            status="accepted",
            source="rule",
            group_key="joes",
        )
        cache.clear()
        reading = accepted_alias_map(self.tenant.id)
        matching = accepted_alias_map(self.tenant.id, spellings=False)
        assert matching == {alias_key("Joes market"): "Joe's Market"}
        assert reading[alias_key("Joes market")] == "Joe's Market"
        assert ChainIndex.for_tenant(self.tenant.id).aliases == matching
        # Request intake answers with a name Spark holds, as it always has.
        held = ["Total Wine", "H-E-B"]
        assert match_store("Total Wine 903", held, matching) == ("Total Wine", "903")
        assert match_store("Heb 725", held, matching) == ("H-E-B", "725")
        assert match_store("Total Wine & More", held, matching) == ("", "")

    def test_a_retailers_sales_file_is_keyed_as_before(self):
        from pilot.pos import _resolve_pos_store

        self._request("Total Wine", "1 A St, Tampa, FL 33602")
        for name, store_id, key, label in (
            ("Total Wine", "", "totalwine@1 A St", "Total Wine (Tampa, FL)"),
            (
                "Total Wine & More",
                "903",
                "totalwineandmore#903",
                "Total Wine & More #903",
            ),
        ):
            store_key, store_label, _chain, _row, matched, _why = _resolve_pos_store(
                tenant=self.tenant,
                retailer_banner=name,
                raw_store_id=store_id,
                raw_store_name=name,
                aliases=accepted_alias_map(self.tenant.id, spellings=False),
                address="1 A St",
                city="Tampa",
                state_code="FL",
            )
            assert (store_key, store_label, matched) == (key, label, True)

    def test_merging_two_retailers_clears_the_names(self):
        self._seed()
        source = em.Retailer.objects.get(name="Joes market", tenant=self.tenant)
        target = em.Retailer.objects.create(
            name="Joe & Sons Market", tenant=self.tenant, created_by=self.sys
        )
        accepted_alias_map(self.tenant.id)
        with CaptureQueriesContext(connection) as again:
            accepted_alias_map(self.tenant.id)
        merge_retailers_in_tenant(
            source_retailer_id=source.id, target_retailer_id=target.id, actor=self.admin
        )
        after = accepted_alias_map(self.tenant.id)
        assert after[alias_key("Joes market")] == "Joe & Sons Market"
        assert len(again) <= 1  # the accepted aliases; the spellings are cached
