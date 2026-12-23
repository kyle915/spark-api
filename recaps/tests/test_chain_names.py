"""One row per chain, one row per store, and a filter that agrees with both."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime

import pytest
from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events import models as event_models
from events.retailer_aliases import (
    accepted_alias_map,
    alias_key,
    decide_group,
    is_junk_name,
)
from recaps import models as recap_models
from recaps.catalog_hygiene import clean_store_display_name
from recaps.chain_names import (
    _JUNK,
    _KNOWN_SHORT,
    _KNOWN_TAIL,
    _OTHER_SHORT,
    _OTHER_TAIL,
    _SEP,
    _letters_like,
    _replace,
    _spelled,
    _whole,
    _without_number,
    chain_label,
    in_chains,
    known_chain,
    total_wine_name,
)
from recaps.consumer_breakdown import tenant_consumer_breakdown
from recaps.recap_location import CHAINS
from utils.graphql.territory import event_chains_q, normalize_chains

# ─── The rule, name by name ─────────────────────────────────────────

AUSTIN = "1200 Main St, Austin, TX 78701"

JOINS = [
    # numbers
    ("H-E-B #614", "", "H-E-B"),
    ("Heb 725", "", "H-E-B"),
    ("HEB #725", "", "H-E-B"),
    ("Walmart Store #44", "", "Walmart"),
    ("Stop & Shop 12", "", "Stop & Shop"),
    ("7-Eleven #33", "", "7-Eleven"),
    # locations
    ("Total Wine & More (Sarasota)", "", "Total Wine & More"),
    ("Total Wine #903 Palm Beach Gardens", "", "Total Wine & More"),
    ("Total Wine & More (Orlando) #909", "", "Total Wine & More"),
    ("Walmart - Austin", "", "Walmart"),
    ("Walmart Austin", AUSTIN, "Walmart"),
    ("Walmart Austin", "9 Austin St, Dallas, TX 75201", "Walmart"),
    ("Total Wine Plano", "", "Total Wine & More"),
    ("Giant York", "17 Q St, York, PA 17401", "Giant"),
    ("Total Wine / Park Lane Dallas", "", "Total Wine & More"),
    ("TOTAL WINE & MORE COBB", "", "Total Wine & More"),
    ("Whole Foods Lamar", "", "Whole Foods Market"),
    ("Whole Foods Market The Domain #5", "", "Whole Foods Market"),
    ("Walmart Deer Park", "", "Walmart"),
    ("Kroger Town Center", "", "Kroger"),
    ("Walmart Diamond Bar", "1 A St, Diamond Bar, CA 91765", "Walmart"),
    # store codes and formats
    ("Target T-1045", "", "Target"),
    ("Target T1045", "", "Target"),
    ("Target Store T1045", "", "Target"),
    ("Target Store #T-1045 (Reno)", "", "Target"),
    ("Target Express", "", "Target"),
    # spellings
    ("Walmart Supercenter", "", "Walmart"),
    ("Walmart Neighborhood Market #5", "", "Walmart"),
    ("Costco Wholesale", "", "Costco"),
    ("Super Target", "", "Target"),
    ("SuperTarget", "", "Target"),
    ("TRADER JOES", "", "Trader Joe's"),
    ("Total Wines and More", "", "Total Wine & More"),
    ("TotalWine", "", "Total Wine & More"),
    ("Total O’Fallon", "", "Total Wine & More"),
    ("BevMo!", "", "BevMo!"),
    # neighbours in the list stay two chains
    ("Giant", "", "Giant"),
    ("Giant Food #3", "", "Giant"),
    ("Giant Eagle #4", "", "Giant Eagle"),
    ("Giant - Eagle", "", "Giant Eagle"),
    ("Central Market", "", "Central Market"),
    ("Sam's Club #12", "", "Sam's Club"),
]

STAYS_OUT = [
    ("Target Liquor", ""),
    ("Target (Liquor)", ""),
    ("Target - Liquor", ""),
    ("Giant Wine & Spirits", ""),
    ("Total Wine Bar", ""),
    ("Total Vine", ""),
    ("Kroger Field", ""),
    ("Target Center", ""),
    ("Target Wine & Spirits Omaha", "1 A St, Omaha, NE 68101"),
    ("Walmart Pharmacy", ""),
    ("Walmart AMP", ""),
    ("Costco Gas Station", ""),
    ("Giant York", "9 York St, Dallas, TX 75201"),
    ("Central Market Plano", ""),
    ("Fresh Market House", AUSTIN),
    ("Costcutter", ""),
]


# A chain's own longer name, as its stores write it.
OWN_NAMES = [
    ("Spec's Wine, Spirits & Finer Foods", "Spec's"),
    ("Spec's Wines, Spirits & Finer Foods", "Spec's"),
    ("Spec's Liquor Store", "Spec's"),
    ("Walgreens Pharmacy", "Walgreens"),
    ("Kroger Food & Pharmacy", "Kroger"),
    ("Binny's Beverage", "Binny's Beverage Depot"),
    ("Twin Liquors Fine Wine & Spirits", "Twin Liquors"),
    ("Giant Food Store", "Giant"),
    ("Giant Food Stores", "Giant"),
    ("The Giant Company", "Giant"),
    ("Ralphs Grocery", "Ralphs"),
    ("Ingles Market", "Ingles"),
    ("Cardenas Market", "Cardenas Markets"),
    ("Northgate Gonzalez Market", "Northgate Market"),
    ("Northgate González Market", "Northgate Market"),
    ("ShopRite Supermarket", "ShopRite"),
    ("Stater Bros. Markets", "Stater Bros."),
    ("Stater Brothers Market", "Stater Bros."),
    ("Harris Teeter Supermarket", "Harris Teeter"),
    ("Albertsons Market", "Albertsons"),
    ("King Soopers Marketplace", "King Soopers"),
    ("Winn-Dixie Marketplace", "Winn-Dixie"),
    ("Fry's Food Store", "Fry's Food Stores"),
    ("Hannaford Supermarkets", "Hannaford"),
    ("Stop & Shop Supermarket", "Stop & Shop"),
    ("Raley's Supermarket", "Raley's"),
    ("Gelson's Markets", "Gelson's"),
    ("Erewhon Market", "Erewhon"),
    ("Hy-Vee Food Store", "Hy-Vee"),
    ("Circle K Stores", "Circle K"),
    ("Target Store", "Target"),
]


def _chain_of(name, address=""):
    found = known_chain(name, address)
    return found.chain if found else None


@pytest.mark.parametrize("name,address,chain", JOINS)
def test_a_store_joins_its_chain(name, address, chain):
    assert _chain_of(name, address) == chain
    assert chain_label(name, None, address) == chain


@pytest.mark.parametrize("name,chain", OWN_NAMES)
def test_a_chains_own_longer_name_is_the_chain(name, chain):
    # The same with and without what is typed after it.
    for tail in ("", " #12", " 6012", " (Northside)", " - Omaha"):
        assert _chain_of(f"{name}{tail}") == chain, f"{name}{tail}"
        assert _chain_of(f"{name}{tail}".upper()) == chain, f"{name}{tail}"


@pytest.mark.parametrize("name,address", STAYS_OUT)
def test_a_name_that_only_starts_like_a_chain_stays_out(name, address):
    assert known_chain(name, address) is None
    assert chain_label(name, None, address) == name


@pytest.mark.parametrize("chain", CHAINS)
def test_every_listed_chain_takes_its_numbers_and_locations(chain):
    for name in (
        chain,
        f"{chain} #12",
        f"{chain} 0123",
        f"{chain} (Northside)",
        f"{chain} - Omaha",
    ):
        assert _chain_of(name) == chain, name
        assert _chain_of(name.upper()) == chain, name
    assert known_chain(f"{chain} Wine Bar") is None


def test_names_that_are_no_known_chain():
    # Without its number and bracketed location, and otherwise as it is.
    assert chain_label("Joe's Market #12") == "Joe's Market"
    assert chain_label("Foo Cellars (Lakeview)") == "Foo Cellars"
    assert chain_label("Joe's Market 1045") == "Joe's Market"
    # A store code stays whole: there is no shop called "Joe's Market T".
    for name in (
        "Studio 54",
        "Bar - Grill",
        "7-11",
        "ABC Liquors",
        "Joe's Market T-1045",
        "Joe's Market T1045",
    ):
        assert chain_label(name) == name


def test_total_wine_is_one_name_at_store_level_and_keeps_its_stores():
    for name in (
        "Total Wine",
        "Total Wines",
        "Total Wine & More",
        "Total Wine and More",
        "Total Wines & More",
        "TotalWine",
        "Total Ofallon",
        "Total O'Fallon",
    ):
        assert clean_store_display_name(name) == "Total Wine & More", name
    assert clean_store_display_name("Total Wine #903") == "Total Wine & More #903"
    assert clean_store_display_name("total wine 0903") == "Total Wine & More #903"
    assert (
        clean_store_display_name("Total Wine (Sarasota)")
        == "Total Wine & More (Sarasota)"
    )
    assert clean_store_display_name("Total Wine Bar") == "Total Wine Bar"
    assert total_wine_name("Total Vine") == ""
    # Other chains are not renamed at store level.
    assert clean_store_display_name("Heb 725") == "Heb 725"
    assert clean_store_display_name("Walmart Supercenter") == "Walmart Supercenter"


def test_the_name_staff_accepted_labels_the_chain():
    assert chain_label("Heb 725", {"h-e-b": "HEB"}) == "HEB"
    assert chain_label("Total Wines #4", {"total wine": "TW&M"}) == "TW&M"
    assert (
        clean_store_display_name("Total Wines #4", {"total wine": "TW&M"}) == "TW&M #4"
    )
    # A name for one format is not a name for the whole chain.
    assert (
        chain_label("Walmart", {"walmart super center": "Walmart Supercenter"})
        == "Walmart"
    )


@pytest.mark.parametrize(
    "raw,shown",
    [
        ("h-e-b", "H-E-B"),
        ("H-E-B", "H-E-B"),
        ("heb", "HEB"),
        ("bevmo!", "BevMo!"),
        ("BevMo!", "BevMo!"),
        ("cvs", "CVS"),
        ("CVS PHARMACY", "CVS Pharmacy"),
        ("mcallen liquor", "McAllen Liquor"),
        ("O'FALLON WINE CELLAR", "O'Fallon Wine Cellar"),
        ("ST. LOUIS CELLAR", "St. Louis Cellar"),
        ("DEKALB PACKAGE STORE", "DeKalb Package Store"),
        ("lol liquor", "Lol Liquor"),
        ("trader joe's", "Trader Joe's"),
        ("KROGER", "KROGER"),
    ],
)
def test_title_casing_keeps_names_intact(raw, shown):
    assert clean_store_display_name(raw) == shown


def test_the_sql_junk_rule_is_the_python_one():
    names = [
        "Liquors",
        "Liquor Store",
        "Store",
        "N/A",
        "N.A.",
        "null",
        "",
        "A",
        "12",
        "Joe's",
        "Fine Wine & Spirits",
        "The Shop",
        "Target",
        "TBD",
        "unknown",
        "Not specified",
        "Co.",
        "Wine Cellar",
        "#5",
        "Total Wine",
        "Studio 54",
    ]
    for name in names:
        assert bool(re.match(_JUNK, name, re.I)) == is_junk_name(name), name


TAILS = [
    *("", " ", "!", " #12", " 725", " Store 9", " store #0012", " No. 7", "-101"),
    *(" 12", " 1234567", " (Sarasota)", " (Liquor)", " - Austin", " - 12", " Store"),
    *(" #12 (Austin)", " #903 Palm Beach Gardens", " 12 Main St", ", TX", " Austin #4"),
    *(" T-1045", " T1045", " Store T1045", " - 1045", "-1045", " / Austin", " B 1045"),
]


def test_the_quick_tail_takes_nothing_the_full_tail_does_not():
    quick = 0
    for short, full in ((_KNOWN_SHORT, _KNOWN_TAIL), (_OTHER_SHORT, _OTHER_TAIL)):
        for tail in TAILS:
            if re.match(_whole(["Village Grocer"], short), f"Village Grocer{tail}"):
                quick += 1
                assert re.match(
                    _whole(["Village Grocer"], full), f"Village Grocer{tail}"
                ), tail
    assert quick > 10


def test_a_longer_spelling_needs_no_letters_of_its_own():
    assert _letters_like(["walmart", "walmartsupercenter", "wal", "heb"]) == [
        "%H%E%B%",
        "%W%A%L%",
    ]


def test_the_filter_holds_each_chain_once():
    assert normalize_chains(
        ["HEB", " h-e-b", "Target", "SuperTarget", "Joe's", "joe's"]
    ) == [
        "HEB",
        "Target",
        "Joe's",
    ]
    assert in_chains("Heb 725", ["H-E-B"]) and not in_chains(
        "Target Liquor", ["Target"]
    )


# ─── Rows, stores and filter over real records ──────────────────────

# (retailer row, name typed on the request, walk-in title, address)
STORES = [
    ("H-E-B #614", "", "", "1 A St, Austin, TX 78701"),
    ("Heb 725", "", "", "2 B St, Dallas, TX 75201"),
    ("HEB", "", "", "3 C St, Waco, TX 76701"),
    ("", "h-e-b", "", "4 D St, Tyler, TX 75701"),
    ("Central Market", "", "", "5 E St, Austin, TX 78701"),
    ("Walmart Supercenter", "", "", "6 F St, Austin, TX 78701"),
    ("Walmart Austin", "", "", "7 G St, Austin, TX 78701"),
    ("Walmart - Plano", "", "", "8 H St, Plano, TX 75023"),
    ("Sam's Club #12", "", "", "9 I St, Plano, TX 75023"),
    ("Super Target", "", "", "10 J St, Omaha, NE 68101"),
    ("Target", "", "", "11 K St, Omaha, NE 68101"),
    ("Target Liquor", "", "", "12 L St, Omaha, NE 68101"),
    ("Total Wine", "", "", "13 M St, Tampa, FL 33601"),
    ("Total Wines & More #903", "", "", "14 N St, Miami, FL 33101"),
    ("Total Wine & More (Sarasota)", "", "", "15 O St, Sarasota, FL 34230"),
    ("Total Wine Bar", "", "", "16 P St, Miami, FL 33101"),
    ("Giant", "", "", "17 Q St, York, PA 17401"),
    ("Giant Eagle #4", "", "", "18 R St, Erie, PA 16501"),
    ("Giant Wine & Spirits", "", "", "19 S St, Erie, PA 16501"),
    ("Kroger Field", "", "", "20 T St, Lexington, KY 40506"),
    ("Joe's Market", "", "", "21 U St, Erie, PA 16501"),
    ("JOES MARKET", "", "", "22 V St, York, PA 17401"),
    ("Joe's Market #12", "", "", "23 W St, York, PA 17401"),
    ("ABC Liquor", "", "", "24 X St, Miami, FL 33101"),
    ("ABC Liquors", "", "", "25 Y St, Miami, FL 33101"),
    ("Liquor Store", "kroger #055", "", "26 Z St, Athens, GA 30601"),
    (
        "",
        "",
        "10/8/2026 - 27 Aa St, Ames, IA 50010 (Hy-Vee) · Torch",
        "27 Aa St, Ames, IA 50010",
    ),
    (
        "",
        "",
        "10/8/2026 - 28 Bb St, Ames, IA 50010 (hy-vee #7)",
        "28 Bb St, Ames, IA 50010",
    ),
    ("", "", "", "29 Cc St, Ames, IA 50010"),
]
# Names with a place, a format or a store code after them, and the row of each.
PLACED = [
    ("Target T-1045", "1 A St, Reno, NV 89501", "Target"),
    ("Target Store T1046", "2 B St, Reno, NV 89501", "Target"),
    ("Target Express", "3 C St, Reno, NV 89501", "Target"),
    ("target", "4 D St, Omaha, NE 68101", "Target"),
    ("Target Center", "5 E St, Minneapolis, MN 55403", "Target Center"),
    ("Target Liquor Reno", "6 F St, Reno, NV 89501", "Target Liquor Reno"),
    ("Whole Foods Lamar", "525 N Lamar Blvd, Austin, TX 78703", "Whole Foods Market"),
    ("Whole Foods Market", "8 H St, Austin, TX 78703", "Whole Foods Market"),
    ("Total Wine / Park Lane Dallas", "9 I St, Dallas, TX 75231", "Total Wine & More"),
    ("Total Wine Bar", "10 J St, Dallas, TX 75231", "Total Wine Bar"),
    ("Giant York", "11 K St, York, PA 17401", "Giant"),
    ("Giant York", "12 York St, Dallas, TX 75231", "Giant York"),
    ("Joe's Market", "13 M St, York, PA 17401", "Joe's Market"),
    ("Joe's Market 1045", "14 N St, York, PA 17401", "Joe's Market"),
    ("Joe's Market T-1045", "15 O St, York, PA 17401", "Joe's Market T-1045"),
]


@pytest.mark.django_db(transaction=True)
class TestChainRows(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        cache.clear()
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Chain Brand")
        self.et = event_models.EventType.objects.create(
            name="Retail Sampling",
            slug="chain-retail",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.request_type = event_models.RequestType.objects.create(
            name="Retail", tenant=self.tenant, created_by=self.sys
        )
        self.when = timezone.make_aware(datetime(2026, 10, 8, 18))

    def _recap(self, retailer, typed, title, address, consumers):
        row = None
        if retailer:
            row, _ = event_models.Retailer.objects.get_or_create(
                name=retailer, tenant=self.tenant, defaults={"created_by": self.sys}
            )
        request = None
        if typed:
            request = event_models.Request.objects.create(
                name="Gig",
                address=address,
                request_type=self.request_type,
                tenant=self.tenant,
                created_by=self.sys,
                date=self.when,
                retailer_name=typed,
            )
        event = event_models.Event.objects.create(
            name=title or "Gig",
            tenant=self.tenant,
            address=address,
            date=self.when,
            event_type=self.et,
            created_by=self.sys,
            updated_by=self.sys,
            retailer=row,
            request=request,
        )
        recap = recap_models.Recap.objects.create(
            name="r",
            event=event,
            approved=True,
            created_by=self.sys,
            updated_by=self.sys,
        )
        recap_models.ConsumerEngagements.objects.create(
            recap=recap,
            total_consumer=consumers,
            created_by=self.sys,
            updated_by=self.sys,
        )
        return recap

    def _seed(self):
        # Powers of two: a total says exactly which stores are in it.
        for i, store in enumerate(STORES):
            self._recap(*store, consumers=2**i)

    def _alias(self, name, canonical, status="accepted"):
        return event_models.RetailerAlias.objects.create(
            tenant=self.tenant,
            alias_name=name,
            alias_key=alias_key(name),
            canonical_name=canonical,
            kind="chain",
            status=status,
            source="rule",
            group_key=name,
        )

    def _report(self, chains=None):
        cache.clear()
        return tenant_consumer_breakdown(
            self.tenant.id, date(2026, 10, 1), date(2026, 10, 31), chains=chains
        )

    def _assert_filter_agrees(self, report):
        for row in report["by_retailer"]:
            if row["kind"] == "missing":
                continue
            only = self._report([row["label"]])
            assert (only["total"], only["recaps"]) == (
                row["consumers"],
                row["recaps"],
            ), row

    def test_one_row_per_chain_and_the_filter_returns_what_it_counted(self):
        self._seed()
        report = self._report()
        rows = {
            r["label"]: r["recaps"]
            for r in report["by_retailer"]
            if r["kind"] != "missing"
        }
        assert rows == {
            "H-E-B": 4,
            "Central Market": 1,
            "Walmart": 3,
            "Sam's Club": 1,
            "Target": 2,
            "Target Liquor": 1,
            "Total Wine & More": 3,
            "Total Wine Bar": 1,
            "Giant": 1,
            "Giant Eagle": 1,
            "Giant Wine & Spirits": 1,
            "Kroger Field": 1,
            "Joe's Market": 3,
            "ABC Liquor": 1,
            "ABC Liquors": 1,
            "Kroger": 1,
            "Hy-Vee": 2,
        }
        assert report["store_count"] == len(STORES) - 1  # one names no store
        assert sum(r["consumers"] for r in report["by_retailer"]) == report["total"]
        self._assert_filter_agrees(report)

    def test_an_ampersand_with_or_without_spaces_is_one_store(self):
        together = [
            "J&H Foodmart (Marathon)",
            "J & H Foodmart",
            "J and H Foodmart #3",
            "K&L Wines #2",
            "K&L Wines",
            "A&P (Reno)",
        ]
        apart = ["Jandh Foodmart", "KL Wines", "AP", "A and Prime"]
        for i, name in enumerate([*together, *apart]):
            self._recap(name, "", f"Gig {i}", f"{i} A St, Austin, TX 78701", 1)
        report = self._report()
        assert {r["label"]: r["recaps"] for r in report["by_retailer"]} == {
            "J & H Foodmart": 3,
            "K&L Wines": 2,
            "A&P": 1,
            **dict.fromkeys(apart, 1),
        }
        self._assert_filter_agrees(report)
        assert self._report(["J&H Foodmart"])["recaps"] == 3

    def test_a_place_format_or_store_code_stays_in_its_chain(self):
        for i, (name, address, _) in enumerate(PLACED):
            self._recap(name, "", f"Gig {i}", address, consumers=2**i)
        report = self._report()
        rows = {r["label"]: r["consumers"] for r in report["by_retailer"]}
        expected: dict[str, int] = defaultdict(int)
        for i, (*_, chain) in enumerate(PLACED):
            expected[chain] += 2**i
        assert rows == expected
        self._assert_filter_agrees(report)
        # Any spelling of the chain chooses the same stores.
        for chosen, chain in (
            ("whole foods", "Whole Foods Market"),
            ("TARGET", "Target"),
            ("Total Wine", "Total Wine & More"),
        ):
            assert self._report([chosen])["total"] == expected[chain], chosen

    def _rows_of(self, stores, written_in="retailer"):
        """The chain rows of (name, address) stores: which stores are in each."""
        for i, (name, address) in enumerate(stores):
            names = {
                "retailer": (name, "", f"Gig {i}"),
                "request": ("", name, f"Gig {i}"),
                "title": ("", "", f"10/8/2026 - {address or 'Main St'} ({name}) · Demo"),
            }[written_in]
            self._recap(*names, address, consumers=2**i)
        report = self._report()
        self._assert_filter_agrees(report)
        return {
            r["label"]: [
                stores[i][0] for i in range(len(stores)) if r["consumers"] & 2**i
            ]
            for r in report["by_retailer"]
        }

    def test_a_town_with_a_store_number_is_in_the_row_and_in_the_filter(self):
        stores = [
            ("Jewel Chicago #3123", "1 A St, Chicago, IL 60601", "Jewel-Osco"),
            ("Jewel-Osco", "2 B St, Peoria, IL 61602", "Jewel-Osco"),
            ("BJ's Plano #12", "3 C St, Plano, TX 75023", "BJ's Wholesale Club"),
            ("Central Market Plano #552", "4 D St, Plano, TX 75023", "Central Market"),
            ("Ralphs Hollywood #33", "5 E St, Hollywood, CA 90028", "Ralphs"),
            ("Giant York #6012", "6 F St, York, PA 17401", "Giant"),
            ("Giant York Store 6013", "7 G St, York, PA 17401", "Giant"),
            ("Giant York 6014", "8 H St, York, PA 17401", "Giant"),
            # Another town: only a name that starts like the chain.
            ("Giant York #6012", "9 York St, Dallas, TX 75201", "Giant York"),
            ("Jewel Chicago #7", "10 J St, Reno, NV 89501", "Jewel Chicago"),
        ]
        expected = defaultdict(list)
        for name, _, chain in stores:
            expected[chain].append(name)
        assert self._rows_of([store[:2] for store in stores]) == expected

    @pytest.mark.parametrize("written_in", ["retailer", "request", "title"])
    def test_a_store_written_with_a_dash_and_with_brackets_is_in_one_chain(
        self, written_in
    ):
        rows = self._rows_of(
            [
                ("LOL Liquors", "1 A St, San Antonio, TX 78244"),
                ("LOL Liquors (Foster)", "6322 FM 78, San Antonio, TX 78244"),
                ("LOL Liquors - Foster", "6322 FM 78, San Antonio, TX 78244"),
                ("LOL Liquors - Foster", "6322 FM 78, San Antonio, TX 78244"),
                ("LOL Liquors - Foster #4", "6322 FM 78, San Antonio, TX 78244"),
                ("LOL Liquors - Converse", "8 FM 1976, Converse, TX 78109"),
                ("LOL Liquors - O'Connor", "9 O'Connor Rd, San Antonio, TX 78233"),
                ("LOL Liquors (Schertz) #9", "10 FM 78, Schertz, TX 78154"),
                ("LOL Liquors - Schertz", ""),
                # The same for a chain whose name is a common word.
                ("Giant (Queen Street)", "2 Queen St, York, PA 17403"),
                ("Giant Queen Street", "2 Queen St, York, PA 17403"),
                ("Giant Market Street", "3 Market St, York, PA 17403"),
            ],
            written_in,
        )
        assert rows == {
            "LOL Liquors": [
                "LOL Liquors",
                "LOL Liquors (Foster)",
                "LOL Liquors - Foster",
                "LOL Liquors - Foster",
                "LOL Liquors - Foster #4",
                "LOL Liquors - Converse",
                "LOL Liquors (Schertz) #9",
                "LOL Liquors - Schertz",
            ],
            "LOL Liquors - O'Connor": ["LOL Liquors - O'Connor"],
            "Giant": ["Giant (Queen Street)", "Giant Queen Street"],
            "Giant Market Street": ["Giant Market Street"],
        }

    def test_a_town_comes_off_a_name_only_when_the_brand_uses_it_alone(self):
        rows = self._rows_of(
            [
                # "Village Grocer" is only ever written with something after it.
                ("Village Grocer #12", "1 A St, Austin, TX 78701"),
                ("Village Grocer York", "2 B St, York, PA 17401"),
                ("Corner Spot", "3 C St, Austin, TX 78701"),
                ("Corner Spot York #7", "4 D St, York, PA 17401"),
            ]
        )
        assert rows == {
            "Village Grocer": ["Village Grocer #12"],
            "Village Grocer York": ["Village Grocer York"],
            "Corner Spot": ["Corner Spot", "Corner Spot York #7"],
        }

    def test_a_dash_and_a_bracket_staff_keep_apart_stay_apart(self):
        self._alias("LOL Liquors - Foster", "LOL Liquors (Foster)", status="dismissed")
        rows = self._rows_of(
            [
                ("LOL Liquors (Foster)", "6322 FM 78, San Antonio, TX 78244"),
                ("LOL Liquors - Foster", "6322 FM 78, San Antonio, TX 78244"),
            ]
        )
        assert rows == {
            "LOL Liquors": ["LOL Liquors (Foster)"],
            "LOL Liquors - Foster": ["LOL Liquors - Foster"],
        }

    def test_choosing_a_chain_takes_its_own_longer_names(self):
        stores = [
            (f"{name}{tail}", f"{i} A St, Omaha, NE 68101")
            for i, name in enumerate(
                ("Spec's Wine, Spirits & Finer Foods", "Walgreens Pharmacy",
                 "Giant Food Stores", "Stater Bros. Markets", "Ingles Market")
            )
            for tail in ("", " #12")
        ]
        assert set(self._rows_of(stores)) == {
            "Spec's", "Walgreens", "Giant", "Stater Bros.", "Ingles",
        }

    def test_a_chain_row_is_the_sum_of_its_stores(self):
        self._seed()
        report = self._report()
        stores = defaultdict(lambda: [0, 0])
        address = {a.split(", ")[1]: a for *_, a in STORES}
        for row in report["by_store"]:
            if row["kind"] != "named":
                continue
            name, _, where = row["label"].partition(" — ")
            chain = chain_label(
                name, accepted_alias_map(self.tenant.id), address[where.split(",")[0]]
            )
            stores[chain][0] += row["consumers"]
            stores[chain][1] += row["recaps"]
        assert {
            r["label"]: [r["consumers"], r["recaps"]]
            for r in report["by_retailer"]
            if r["kind"] == "named"
        } == dict(stores)

    def test_the_filter_follows_accepted_aliases(self):
        self._alias("Heb 725", "Joe's Market")  # staff say it is another shop
        self._alias("ABC Liquors", "ABC Liquor")
        self._alias("Target Liquor", "Target")
        self._alias("total wine", "TW & M")
        self._seed()
        report = self._report()
        rows = {
            r["label"]: r["recaps"]
            for r in report["by_retailer"]
            if r["kind"] != "missing"
        }
        assert rows["H-E-B"] == 3 and rows["Joe's Market"] == 4
        assert rows["ABC Liquor"] == 2 and rows["Target"] == 3 and rows["TW & M"] == 3
        self._assert_filter_agrees(report)

    def test_a_spelling_staff_dismissed_stays_apart_but_total_wine_merges(self):
        self._alias("joes market", "Joe's Market", status="dismissed")
        self._alias("total wine", "Total Wine & More", status="dismissed")
        self._seed()
        report = self._report()
        rows = {
            r["label"]: r["recaps"]
            for r in report["by_retailer"]
            if r["kind"] != "missing"
        }
        assert rows["Joe's Market"] == 2 and rows["Joes Market"] == 1
        assert rows["Total Wine & More"] == 3
        self._assert_filter_agrees(report)

    def test_the_list_filter_and_the_database_filter_agree(self):
        names = [
            ("Village Grocer", "1 A St, Austin, TX 78701"),
            ("village grocer #12", "2 A St, Austin, TX 78701"),
            ("The Old Mill", "3 A St, Austin, TX 78701"),
            ("Mill & Grain", "4 A St, Austin, TX 78701"),
            ("Mill and Grain #7", "5 A St, Austin, TX 78701"),
            ("Corner Spot", "6 A St, Austin, TX 78701"),
            ("Corner Spot", "7 A St, Reno, NV 89501"),
            ("Odd Shop", "8 A St, Austin, TX 78701"),
            ("Walmart #12", "9 A St, Austin, TX 78701"),
            ("Joe's Liquor " + "x" * 80, "10 A St, Austin, TX 78701"),
            ("HEB", "11 A St, Austin, TX 78701"),
            ("HEB #3", "12 A St, Austin, TX 78701"),
        ]
        for i, (name, address) in enumerate(names):
            self._recap(name, "", f"Gig {i}", address, 1)
        # Names written nothing like the one staff gave them.
        self._alias("The Old Mill", "Mill & Grain")
        self._alias("Village Grocer", "Walmart")
        self._alias("Corner Spot", "Giant Austin")
        # One spelling of a known chain, not the chain's numbered stores.
        self._alias("HEB", "Mill & Grain")
        # What another brand calls its stores changes nothing here.
        other = self.create_tenant(name="Other Chain Brand")
        self._alias("Odd Shop", "Walmart").delete()
        event_models.RetailerAlias.objects.create(
            tenant=other,
            alias_name="Odd Shop",
            alias_key="odd shop",
            canonical_name="Walmart",
            kind="chain",
            status="accepted",
            source="rule",
            group_key="odd",
        )
        cache.clear()
        known = accepted_alias_map(self.tenant.id)
        found = {}
        for chosen in ("Walmart", "Giant", "Mill & Grain", "Odd Shop", "H-E-B"):
            listed = {a for n, a in names if in_chains(n, [chosen], known, a)}
            queried = set(
                event_models.Event.objects.filter(event_chains_q([chosen])).values_list(
                    "address", flat=True
                )
            )
            assert queried == listed, chosen
            found[chosen] = sorted(int(a.split(" ")[0]) for a in listed)
        assert found == {
            "Walmart": [1, 2, 9],
            "Giant": [6],
            "Mill & Grain": [3, 4, 5, 11],
            "Odd Shop": [8],
            "H-E-B": [12],
        }
        counted = {r["label"]: r["recaps"] for r in self._report()["by_retailer"]}
        assert {c: counted[c] for c in found} == {c: len(a) for c, a in found.items()}

    def test_a_store_number_comes_off_the_same_with_the_quick_pattern(self):
        heads = ("Village Grocer", "Studio 54", "Bar 7", "Corner Store", "(Old) Mill")
        event_models.Retailer.objects.bulk_create(
            event_models.Retailer(
                name=f"{head}{tail}", tenant=self.tenant, created_by=self.sys
            )
            for head in heads
            for tail in TAILS
        )
        rows = event_models.Retailer.objects.annotate(
            quick=_spelled(_without_number(F("name"))),
            full=_spelled(_replace(F("name"), rf"{_OTHER_TAIL}{_SEP}$")),
        ).values_list("name", "quick", "full")
        assert len(rows) == len(heads) * len(TAILS)
        assert [row for row in rows if row[1] != row[2]] == []
        assert (
            dict((n, q) for n, q, _ in rows)["Village Grocer #12"] == "village grocer"
        )

    def test_accepted_names_are_read_once_not_once_per_event(self):
        self._seed()
        self._alias("Heb 725", "Joe's Market")
        self._alias("Corner Spot", "H-E-B")
        self._alias("joes market", "Joe's Market", status="dismissed")
        for chosen in ("Joe's Market", "H-E-B"):
            plan = event_models.Event.objects.filter(event_chains_q([chosen])).explain(
                analyze=True
            )
            reads = re.findall(r"events_retaileralias.*?loops=(\d+)", plan)
            assert reads and set(reads) == {"1"}, plan

    def test_reading_reports_changes_no_stored_name(self):
        self._seed()

        def stored():
            return (
                sorted(event_models.Retailer.objects.values_list("id", "name")),
                sorted(event_models.Request.objects.values_list("id", "retailer_name")),
                sorted(
                    event_models.Event.objects.values_list("id", "name", "retailer_id")
                ),
                event_models.RetailerAlias.objects.count(),
            )

        before = stored()
        self._assert_filter_agrees(self._report())
        assert stored() == before

    def test_spellings_are_cached_and_a_decision_clears_them(self):
        self._seed()
        cache.clear()
        with CaptureQueriesContext(connection) as cold:
            accepted_alias_map(self.tenant.id)
        with CaptureQueriesContext(connection) as warm:
            accepted_alias_map(self.tenant.id)
        assert len(cold) == 6 and len(warm) == 1
        assert clean_store_display_name(
            "JOES MARKET", accepted_alias_map(self.tenant.id)
        ) == ("Joe's Market")
        self._alias("joes market", "Joe's Market", status="proposed")
        decide_group(self.tenant.id, "joes market", "dismiss", actor=self.sys)
        assert clean_store_display_name(
            "JOES MARKET", accepted_alias_map(self.tenant.id)
        ) == ("Joes Market")
        # Writers never see an automatic merge.
        assert accepted_alias_map(self.tenant.id, spellings=False) == {}

    @pytest.mark.asyncio
    async def test_staff_and_brand_see_the_same_chain_rows(self):
        await sync_to_async(self._seed)()
        client = await sync_to_async(self.create_user)(
            username="c@chain.com",
            email="c@chain.com",
            role=self.roles["client"],
            password="password123",
        )
        await sync_to_async(self.create_tenanted_user)(user=client, tenant=self.tenant)
        staff = await sync_to_async(self.create_user)(
            username="s@chain.com",
            email="s@chain.com",
            role=self.roles["spark_admin"],
            password="password123",
        )
        query = """
        query B($t: ID!, $chains: [String!]) {
          tenantConsumerBreakdown(tenantId: $t, startDate: "2026-10-01", endDate: "2026-10-31",
                                  chains: $chains) {
            total byRetailer { label recaps } byStore { label recaps }
          }
        }
        """
        seen = []
        for user in (client, staff):
            for chains in (None, ["Heb"]):
                result = await self._execute_mutation(
                    query, {"t": str(self.tenant.id), "chains": chains}, user=user
                )
                assert result.errors is None, result.errors
                seen.append(result.data["tenantConsumerBreakdown"])
        assert seen[:2] == seen[2:]
        assert [r["label"] for r in seen[1]["byRetailer"]] == ["H-E-B"]
        assert len(seen[1]["byStore"]) == 4
