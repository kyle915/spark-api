"""The product scorecard's conversion rates are the main dashboard's, by product.

Every brand, store and number here is made up.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from fractions import Fraction
from io import StringIO
import json
import random
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from brand_chat import tools as chat_tools
from brand_insights import weekly_detectors
from brand_insights.pitch_qbr_data import build_pitch_winning_skus
from events import models as event_models
from pilot import envelopes, saved_views
from pilot.models import SavedReportView
from recaps import data_portability
from recaps import models as recap_models
from recaps.period_change import min_recaps
from recaps.program_dashboard_insights import compute_program_dashboard_insights
from recaps.sku_scorecard import _compute_scorecard_uncached, _rate_parts
from recaps.tenant_overview import conversion_recaps, conversion_window_totals
from spark_mcp.tools import ToolContext

START, END = date(2026, 9, 2), date(2026, 9, 29)  # four weeks, not a calendar month
BEFORE = START - timedelta(days=28)
FIZZ, ZING, MINT = "Berry Fizz", "Citrus Zing", "Mint Splash"
RETIRED = "Nonactive"
STORES = ("Corner Market", "Harbor Grocer")
# Whether the main dashboard's rate counts a demo of this type.
TYPES = {
    "Retail Sampling": True,
    "On-Premise": True,
    "Bar Night": True,
    "Event Activation": False,
    "Retail Product Seeding": False,
    None: False,
}


def _pct(units, base):
    """A rate as the scorecard shows it: blank over 100% or with nothing sold."""
    if units <= 0 or base <= 0 or units > base:
        return None
    return float(100 * Fraction(units) / Fraction(base))


def _same(shown, expected):
    return shown == (
        None if expected is None else pytest.approx(expected, abs=0.0501)
    )


class Count:
    """The rate counted by hand from what was made up, without the app's code."""

    def __init__(self, demos):
        self.units, self.base = Fraction(0), Fraction(0)  # the whole program
        self.parts = defaultdict(lambda: [Fraction(0), Fraction(0)])
        self.rated = defaultdict(int)
        self.no_product = [Fraction(0), Fraction(0)]
        self.unlogged = Fraction(0)  # units of a product nobody logged samples of
        self.stores = defaultdict(lambda: [Fraction(0), Fraction(0)])
        for demo in demos:
            self._add(demo)

    @staticmethod
    def _base(demo):
        poured = sum(demo["poured"].values())
        if demo["legacy"]:
            return demo["consumers"] or poured or demo["engagements"]
        if demo["dry"]:
            return demo["engaged"] or 0
        for typed in (demo["given"], demo["sampled"]):
            if typed is not None:
                return typed
        return poured or demo["engagements"]

    def _add(self, demo):
        base = self._base(demo)
        if not TYPES[demo["type"]] or base <= 0:
            return
        units = sum(demo["lines"].values()) or demo["total"]
        self.units += units
        self.base += base
        real = {p: q for p, q in demo["poured"].items() if p != RETIRED}
        weights = real or dict.fromkeys(demo["picked"] or demo["lines"], 1)
        if not weights:
            self.no_product[0] += units
            self.no_product[1] += base
        if weights or not demo["poured"]:
            self.stores[demo["store"]][0] += units
            self.stores[demo["store"]][1] += base
        week = demo["day"] - timedelta(days=demo["day"].weekday())
        for product, weight in weights.items():
            share = Fraction(weight, sum(weights.values()))
            sold = demo["lines"].get(product, 0) if demo["lines"] else units * share
            self.rated[product] += 1
            for key in (product, (product, demo["store"]), (product, week.isoformat())):
                self.parts[key][0] += sold
                self.parts[key][1] += base * share
        if weights:
            self.unlogged += sum(
                sold for product, sold in demo["lines"].items() if product not in weights
            )

    def pct(self, key):
        return _pct(*self.parts[key])


@pytest.mark.django_db(transaction=True)
class TestProductRatesMatchTheDashboard(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        cache.clear()
        settings.GS_BUCKET_NAME = "spark-test-bkt"
        settings.OPENAI_API_KEY = ""
        self.sys = self.get_system_user()
        self.text = self._field_type("text")
        self.number = self._field_type("number")
        self.brands = 0
        self._brand()

    def _field_type(self, name):
        return recap_models.CustomRecapFieldType.objects.get_or_create(
            name=name, defaults={"created_by": self.sys}
        )[0]

    def _brand(self):
        """A new brand with three products, a retired one, and one demo form."""
        self.brands += 1
        n = self.brands
        self.tenant = self.create_tenant(name=f"Made Up Drinks {n}", slug=f"made-up-{n}")
        by = {"tenant": self.tenant, "created_by": self.sys}
        location = self.create_location(
            name="Town", code=f"T{n}", zip_code="00000", tenant=self.tenant
        )
        self.stores = {
            name: self.create_retailer(
                name=name,
                address="1 Example Street",
                store_contact="manager",
                location=location,
                tenant=self.tenant,
            )
            for name in STORES
        }
        self.types = {
            name: event_models.EventType.objects.create(
                name=name, slug=f"{name}-{n}".lower().replace(" ", "-"), **by
            )
            for name in TYPES
            if name
        }
        self.form = recap_models.CustomRecapTemplate.objects.create(
            name="Demo Form", event_type=self.types["Event Activation"], **by
        )
        section = recap_models.RecapSection.objects.create(name="Results", **by)
        self.fields = {
            key: recap_models.CustomField.objects.create(
                name=label,
                custom_recap_template=self.form,
                custom_field_type=self.text if key in ("dry", "picked") else self.number,
                recap_section=section,
                created_by=self.sys,
            )
            for key, label in {
                "dry": "Dry demo?",
                "engaged": "People engaged",
                "given": "Total samples given out",
                "sampled": "Total consumers sampled",
                "total": "Total cans sold",
                "picked": "Products sampled",
                "bottles": f"Bottles sold: {ZING}",
                "unknown": "Units sold: Old Recipe",
                **{p: f"Units sold: {p}" for p in (FIZZ, ZING, MINT)},
            }.items()
        }
        kind = event_models.ProductType.objects.create(name="Can", **by)
        self.products = {
            name: event_models.Product.objects.create(name=name, product_type=kind, **by)
            for name in (FIZZ, ZING, MINT, RETIRED)
        }

    def _demo(self, day=START, type="Retail Sampling", *, store=STORES[0], legacy=False, **made_up):
        demo: dict[str, Any] = {
            "day": day,
            "type": type,
            "store": store,
            "legacy": legacy,
            "poured": {},
            "picked": [],
            "lines": {},
            "total": 0,
            "dry": False,
            "engaged": None,
            "given": None,
            "sampled": None,
            "consumers": 0,
            "engagements": 0,
            "extra": {},
            **made_up,
        }
        when = timezone.make_aware(datetime.combine(day, time(12)))
        event = event_models.Event.objects.create(
            name="Demo",
            tenant=self.tenant,
            date=when,
            event_type=self.types.get(type),
            retailer=self.stores[store],
            created_by=self.sys,
        )
        common = {
            "name": "Recap",
            "approved": True,
            "event": event,
            "retailer": self.stores[store],
            "total_engagements": demo["engagements"],
            "created_by": self.sys,
        }
        if legacy:
            recap = recap_models.Recap.objects.create(
                products_sold=demo["total"], **common
            )
            if demo["consumers"]:
                recap_models.ConsumerEngagements.objects.create(
                    recap=recap, total_consumer=demo["consumers"], created_by=self.sys
                )
            poured_model, owner = recap_models.ProductSamples, "recap"
        else:
            recap = recap_models.CustomRecap.objects.create(
                tenant=self.tenant, custom_recap_template=self.form, **common
            )
            answers = {
                "dry": "Yes" if demo["dry"] else None,
                "engaged": demo["engaged"],
                "given": demo["given"],
                "sampled": demo["sampled"],
                "total": demo["total"] or None,
                "picked": json.dumps(demo["picked"]) if demo["picked"] else None,
                **demo["lines"],
                **demo["extra"],
            }
            for key, value in answers.items():
                if value is not None:
                    recap_models.CustomFieldValue.objects.create(
                        custom_recap=recap,
                        custom_field=self.fields[key],
                        value=str(value),
                        created_by=self.sys,
                    )
            poured_model, owner = recap_models.CustomRecapProductSample, "custom_recap"
        for name, quantity in demo["poured"].items():
            poured_model.objects.create(
                product=self.products[name],
                quantity=quantity,
                created_by=self.sys,
                **{owner: recap},
            )
        return demo

    def _card(self, start=START, end=END, **scope):
        return _compute_scorecard_uncached(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            start_d=start,
            end_d=end,
            states=None,
            chains=scope.get("chains"),
            product_ids=scope.get("product_ids"),
            limit=scope.get("limit", 50),
            cache_state={"ai_failed": False},
            skip_ai_themes=True,
        )

    def _items(self, **scope):
        return {item.product_name: item for item in self._card(**scope).items}

    def _main(self, start=START, end=END, **scope):
        return conversion_window_totals(self.tenant.id, start, end, **scope)

    def _together(self, items):
        return (
            sum(item.rated_units for item in items.values()),
            sum(item.rated_base for item in items.values()),
        )

    # Which demos count.

    @pytest.mark.parametrize("name", [t for t, counts in TYPES.items() if not counts])
    @pytest.mark.parametrize("legacy", [False, True])
    def test_a_field_event_is_in_no_rate_and_in_every_other_figure(self, name, legacy):
        for day in (START, BEFORE):
            self._demo(day, poured={FIZZ: 50}, total=10)
            self._demo(day, name, poured={FIZZ: 100}, total=90, legacy=legacy)
        card = self._card()
        fizz = card.items[0]

        assert (fizz.demos_count, fizz.samples_count, fizz.units_sold) == (2, 150, 100)
        assert (fizz.prior_demos_count, fizz.prior_units_sold) == (2, 100)
        assert fizz.units_per_demo == 50.0
        (store,), (week,) = fizz.top_retailers, fizz.weekly_trend
        assert (store.demos_count, store.units_sold) == (2, 100)
        assert (week.demos, week.units_sold) == (2, 100)
        assert (card.retailers[0].demos_count, card.retailers[0].units_sold) == (2, 100)

        assert self._main()["sold"] == 10 and self._main()["base"] == 50
        assert [
            fizz.conversion_pct,
            fizz.prior_conversion_pct,
            store.conversion_pct,
            week.conversion_pct,
            card.retailers[0].conversion_pct,
        ] == [20.0] * 5
        assert (fizz.conversion_sampled_base, fizz.rated_demos) == (50, 1)

    def test_only_field_events_is_no_rate_not_zero(self):
        self._demo(type="Event Activation", poured={FIZZ: 100}, total=30)
        card = self._card()
        assert card.items[0].units_sold == 30
        assert card.items[0].conversion_pct is None
        assert card.items[0].top_retailers[0].conversion_pct is None
        assert card.items[0].weekly_trend[0].conversion_pct is None
        assert card.retailers[0].conversion_pct is None

    # What a demo divides by.

    def test_people_sampled_are_the_base_when_more_was_poured(self):
        self._demo(sampled=40, poured={FIZZ: 90, ZING: 30}, lines={FIZZ: 12, ZING: 5})
        items = self._items()
        # 40 people, three quarters of the samples were Berry Fizz.
        assert (items[FIZZ].rated_base, items[ZING].rated_base) == (30, 10)
        assert (items[FIZZ].conversion_pct, items[ZING].conversion_pct) == (40.0, 50.0)
        assert self._together(items) == (17, self._main()["base"])
        assert (items[FIZZ].samples_count, items[ZING].samples_count) == (90, 30)

    def test_opened_cans_never_stand_in_for_the_people_sampled(self):
        # Two cans poured into sixty cups.
        self._demo(sampled=60, poured={FIZZ: 2}, total=15)
        assert self._items()[FIZZ].conversion_pct == 25.0

    @pytest.mark.parametrize("legacy", [False, True])
    def test_poured_samples_outrank_total_engagements_as_on_the_dashboard(self, legacy):
        for day in (START, BEFORE):
            self._demo(day, poured={FIZZ: 40}, engagements=200, total=10, legacy=legacy)
        assert self._main()["base"] == 40
        fizz = self._items()[FIZZ]
        assert (fizz.conversion_pct, fizz.prior_conversion_pct) == (25.0, 25.0)

    def test_a_combined_total_is_shared_like_the_base(self):
        self._demo(given=50, poured={FIZZ: 60, ZING: 20}, total=20)
        items = self._items()
        assert (items[FIZZ].rated_units, items[FIZZ].rated_base) == (15, 37.5)
        assert (items[ZING].rated_units, items[ZING].rated_base) == (5, 12.5)
        assert (items[FIZZ].units_sold, items[ZING].units_sold) == (0, 0)

    def test_a_retired_product_takes_no_share_from_the_real_ones(self):
        self._demo(sampled=60, poured={FIZZ: 20, RETIRED: 40}, total=12)
        items = self._items()
        assert self._together(items) == (12, 60)
        assert items[FIZZ].conversion_pct == 20.0
        # Asking for the retired one changes nothing for the others.
        ids = [self.products[name].id for name in (FIZZ, RETIRED)]
        asked = self._items(product_ids=ids)
        assert (asked[FIZZ].conversion_pct, asked[RETIRED].conversion_pct) == (20.0, None)

    # What still differs, one made-up example each.

    def test_units_of_a_product_nobody_logged_samples_of_have_no_rate(self):
        self._demo(sampled=50, poured={FIZZ: 50}, lines={FIZZ: 10, ZING: 6})
        items = self._items()
        assert items[FIZZ].conversion_pct == 20.0
        assert (items[ZING].units_sold, items[ZING].conversion_pct) == (6, None)
        assert (items[ZING].rated_demos, items[ZING].unrated_demos) == (0, 1)
        # The products add up to the dashboard's base, and to its units less 6.
        assert self._together(items) == (10, 50)
        assert (self._main()["sold"], self._main()["base"]) == (16, 50)

    def test_a_demo_that_names_no_product_is_on_the_dashboard_only(self):
        self._demo(sampled=50, poured={FIZZ: 50}, total=10)
        self._demo(sampled=30, total=15)
        card = self._card()
        assert (card.items[0].rated_units, card.items[0].rated_base) == (10, 50)
        assert (self._main()["sold"], self._main()["base"]) == (25, 80)
        # A retailer's rate is of its demos, so it has both.
        assert card.retailers[0].conversion_pct == 31.2

    def test_a_demo_of_only_a_retired_product_is_on_the_dashboard_only(self):
        self._demo(sampled=50, poured={FIZZ: 50}, total=10)
        self._demo(sampled=30, poured={RETIRED: 30}, total=15)
        assert self._together(self._items()) == (10, 50)
        assert (self._main()["sold"], self._main()["base"]) == (25, 80)

    def test_units_of_a_name_outside_the_catalog_belong_to_no_product(self):
        self._demo(poured={FIZZ: 50}, lines={FIZZ: 10}, extra={"unknown": 4})
        assert self._together(self._items()) == (10, 50)
        assert (self._main()["sold"], self._main()["base"]) == (14, 50)

    def test_bottles_by_product_beside_a_cans_total(self):
        # The dashboard counts the cans. The bottles say which product sold.
        self._demo(poured={ZING: 50}, total=10, extra={"bottles": 4})
        items = self._items()
        assert (items[ZING].units_sold, items[ZING].rated_units) == (4, 4)
        assert (self._main()["sold"], self._main()["base"]) == (10, 50)

    def test_over_a_hundred_percent_stays_blank(self):
        self._demo(poured={FIZZ: 10}, total=15)
        fizz = self._items()[FIZZ]
        assert fizz.conversion_pct is None
        assert (fizz.rated_units, fizz.rated_base) == (15, 10)
        assert (self._main()["sold"], self._main()["base"]) == (15, 10)

    # Many brands, any mix of forms.

    def _random_demo(self, rng, day, *, tidy):
        """One made-up demo. A ``tidy`` one ties everything sold to a product."""
        real = rng.sample([FIZZ, ZING, MINT], rng.randint(1, 3))
        demo: dict[str, Any] = {
            "type": rng.choice(
                ["Retail Sampling"] * 4
                + ["On-Premise", "On-Premise", "Bar Night", "Event Activation"]
                + ["Event Activation", "Retail Product Seeding", None]
            ),
            "store": rng.choice(STORES),
            "legacy": rng.random() < 0.25,
            "engagements": rng.choice([0, 0, rng.randint(1, 300)]),
        }
        style = rng.choice(["poured", "poured", "poured", "cans", "picked", "none"])
        if style == "poured":
            demo["poured"] = {p: rng.randint(1, 120) for p in real}
        elif style == "cans":
            demo["poured"] = {p: rng.randint(1, 3) for p in real}
        elif style == "picked" and not demo["legacy"]:
            demo["picked"] = real
        elif tidy:
            demo["poured"] = {p: 10 for p in real}
        if rng.random() < 0.2 and (demo.get("poured") or not tidy):
            demo["poured"] = {**demo.get("poured", {}), RETIRED: rng.randint(1, 80)}
        if demo["legacy"]:
            demo["consumers"] = rng.choice([0, rng.randint(1, 150)])
            demo["total"] = rng.choice([0, rng.randint(1, 40)])
            return self._demo(day, **demo)
        if rng.random() < 0.2:
            demo["dry"] = True
            demo["engaged"] = rng.choice([None, 0, rng.randint(1, 150)])
        for typed in ("given", "sampled"):
            if rng.random() < 0.4:
                demo[typed] = rng.choice([0, rng.randint(1, 150), rng.randint(1, 150)])
        demo["total"] = rng.choice([0, rng.randint(1, 40)])
        if rng.random() < 0.5:
            sellers = real if tidy else [FIZZ, ZING, MINT]
            demo["lines"] = {
                p: rng.randint(1, 25) for p in rng.sample(sellers, rng.randint(1, len(sellers)))
            }
        return self._demo(day, **demo)

    @pytest.mark.parametrize("tidy", [True, False])
    @pytest.mark.parametrize("part", range(3))
    def test_random_brands_add_up_to_the_dashboard(self, tidy, part):
        rng = random.Random(f"{tidy}-{part}")
        rated = differing = 0
        for _ in range(6):
            self._brand()
            days = [BEFORE + timedelta(days=rng.randrange(56)) for _ in range(18)]
            demos = [self._random_demo(rng, day, tidy=tidy) for day in days]
            now = Count(d for d in demos if d["day"] >= START)
            prior = Count(d for d in demos if d["day"] < START)
            card = self._card()
            items = {item.product_name: item for item in card.items}
            main = self._main()

            # The made-up numbers, counted by hand, are the dashboard's.
            assert (main["sold"], main["base"]) == (now.units, now.base)

            for name in (FIZZ, ZING, MINT):
                item = items.get(name)
                if item is None:
                    assert not now.parts[name][1]
                    continue
                units, base = now.parts[name]
                assert item.rated_units == pytest.approx(float(units))
                assert item.rated_base == pytest.approx(float(base))
                assert item.rated_demos == now.rated[name]
                assert abs(item.conversion_sampled_base - base) <= Fraction(501, 1000)
                assert _same(item.conversion_pct, now.pct(name))
                assert _same(item.prior_conversion_pct, prior.pct(name))
                for store in item.top_retailers:
                    assert _same(store.conversion_pct, now.pct((name, store.retailer_name)))
                for week in item.weekly_trend:
                    assert _same(week.conversion_pct, now.pct((name, week.week_start)))
                rated += item.conversion_pct is not None
                # One product on its own has the same rate as on the full page.
                (alone,) = self._card(product_ids=[self.products[name].id]).items
                assert alone.conversion_pct == item.conversion_pct
                assert alone.prior_conversion_pct == item.prior_conversion_pct

            # Together the products are the dashboard, less what names no product.
            units, base = self._together(items)
            assert units == pytest.approx(
                float(now.units - now.unlogged - now.no_product[0])
            )
            assert base == pytest.approx(float(now.base - now.no_product[1]))
            if tidy:
                assert units == pytest.approx(main["sold"])
                assert base == pytest.approx(main["base"])
            differing += bool(now.unlogged or now.no_product[1])

            for store in card.retailers:
                assert _same(store.conversion_pct, _pct(*now.stores[store.retailer_name]))
                if tidy:
                    at_store = self._main(chains=[store.retailer_name])
                    assert _same(
                        store.conversion_pct, _pct(at_store["sold"], at_store["base"])
                    )
        assert rated > 3
        assert bool(differing) is not tidy

    # Everything that shows a product's rate.

    def _brand_with_a_field_event(self, *, today):
        """Berry Fizz: 10 of 50 at each demo. Citrus Zing: 5 of 50. A field
        event would lift both, and so would nothing else."""
        for back in (3, 10, 17):
            day = today - timedelta(days=back)
            self._demo(day, sampled=50, poured={FIZZ: 80}, total=10)
            self._demo(day, sampled=50, poured={ZING: 80}, total=5)
        day = today - timedelta(days=5)
        for product in (FIZZ, ZING):
            self._demo(day, "Event Activation", poured={product: 100}, total=95)
        return today - timedelta(days=27), today

    def test_every_place_that_shows_a_product_rate_follows(self, monkeypatch):
        start, end = self._brand_with_a_field_event(today=timezone.localdate())
        main = self._main(start, end)
        assert (main["sold"], main["base"]) == (45, 300)
        rates = {FIZZ: 20.0, ZING: 10.0}

        for chains in (None, [STORES[0]]):
            headers, rows = data_portability._dataset_skus(
                self.tenant, start=start, end=end, states=None, chains=chains
            )
            column = headers.index("Conversion %")
            assert {row[0]: row[column] for row in rows} == rates

        view = SavedReportView.objects.create(
            tenant=self.tenant,
            name="Products",
            surface=saved_views.SURFACE_SKU_SCORECARD,
            export_format=SavedReportView.FORMAT_CSV,
            recipient_emails="reader@example.com",
        )
        files = []
        monkeypatch.setattr(
            envelopes,
            "SavedViewDigestMailer",
            lambda **mail: SimpleNamespace(
                send_now=lambda: bool(files.append(mail["csv_text"]) or True)
            ),
        )
        assert saved_views.send_saved_report_view_digest(view)["status"] == "sent"
        (report,) = files
        assert f"{FIZZ},Can,4,340,125,31.2,20.0%" in report
        assert f"{ZING},Can,4,340,110,27.5,10.0%" in report

        insights = compute_program_dashboard_insights(self.tenant.id, start, end)
        quadrant = insights["sku_quadrant"]
        assert quadrant["median_conversion_pct"] == 15.0
        assert {i["product_name"]: i["conversion_pct"] for i in quadrant["items"]} == rates

        for retailer in ("", STORES[0]):
            pack = build_pitch_winning_skus(
                self.tenant.id,
                self.tenant.name,
                period_start=start,
                period_end=end,
                retailer_filter=retailer,
            )
            assert {s["skuName"]: s["conversionPct"] for s in pack} == rates
            assert {s["conversionBase"] for s in pack} == {150}

        ctx = ToolContext(
            tenant_id=self.tenant.id,
            tenant_name=self.tenant.name,
            user_id=0,
            connection=None,
        )
        asked = {"start_date": start.isoformat(), "end_date": end.isoformat()}
        payload, _count, ok = chat_tools.run(ctx, "get_sku_scorecard", asked)
        assert ok
        assert {s["sku"]: s["conversion_pct"] for s in payload["skus"]} == rates
        assert {s["conversion_sampled_base"] for s in payload["skus"]} == {150}

    @pytest.mark.parametrize(
        ("type", "sold"), [("Event Activation", 30), ("Retail Sampling", 90)]
    )
    def test_a_product_without_a_rate_is_not_called_slow(self, type, sold):
        """A field event gives nothing to divide by, and 90 sold of 60 is over
        100%: neither says how fast the product sells. Nobody buying does."""
        self._demo(poured={FIZZ: 100}, total=20)
        self._demo(poured={MINT: 40})
        self._demo(type=type, poured={ZING: 60}, total=sold)
        assert {name: item.conversion_pct for name, item in self._items().items()} == {
            FIZZ: 20.0,
            ZING: None,
            MINT: None,
        }
        quadrant = compute_program_dashboard_insights(self.tenant.id, START, END)[
            "sku_quadrant"
        ]
        assert {i["product_name"]: i["quadrant"] for i in quadrant["items"]} == {
            FIZZ: "workhorse_winner",
            MINT: "slow_mover",
        }
        assert quadrant["median_samples"] == 60

    def test_the_weekly_line_names_the_demos_in_the_rate(self):
        today = timezone.localdate()
        self._brand_with_a_field_event(today=today)
        week = today - timedelta(days=6)
        ((finding, _start, _end),) = weekly_detectors.detect_sku_retailer_mismatch(
            self.tenant.id, today, week, today
        )
        assert finding.template.startswith(
            f"{FIZZ} converted 20.0% over 3 demos, against an average of 15.0%"
        )
        assert finding.facts["demos_count"] == 3

    def test_field_events_do_not_make_a_product_seen_often_enough(self):
        today = timezone.localdate()
        for product, sold in ((FIZZ, 10), (ZING, 2)):
            self._demo(today - timedelta(days=3), poured={product: 50}, total=sold)
            for back in (4, 5):
                self._demo(
                    today - timedelta(days=back),
                    "Event Activation",
                    poured={product: 50},
                    total=5,
                )
        assert not weekly_detectors.detect_sku_retailer_mismatch(
            self.tenant.id, today, today - timedelta(days=6), today
        )

    def test_a_change_needs_enough_demos_in_the_rate_on_both_sides(self):
        enough = min_recaps()
        for day, sold in ((START, 20), (BEFORE, 10)):
            for later in range(enough):
                self._demo(day + timedelta(days=later), poured={FIZZ: 100}, total=sold)
        assert self._items()[FIZZ].conversion_delta_pp == 10.0
        # The same rates, with one demo in the earlier rate and the rest field events.
        self._brand()
        for later in range(enough):
            self._demo(START + timedelta(days=later), poured={FIZZ: 100}, total=20)
            self._demo(
                BEFORE + timedelta(days=later),
                "Event Activation" if later else "Retail Sampling",
                poured={FIZZ: 100},
                total=10,
            )
        fizz = self._items()[FIZZ]
        assert (fizz.prior_demos_count, fizz.prior_conversion_pct) == (enough, 10.0)
        assert fizz.conversion_delta_pp is None

    def test_the_audit_puts_the_products_next_to_the_dashboard(self):
        self._demo(sampled=50, poured={FIZZ: 80}, lines={FIZZ: 10, ZING: 6})
        self._demo(type="Event Activation", poured={FIZZ: 100}, total=95)
        out = StringIO()
        call_command("audit_sku_conversion", "--tenant", str(self.tenant.id), stdout=out)
        assert f"{self.tenant.name} | {FIZZ} | 58.3% | 20.0% | 1" in out.getvalue()
        assert (
            f"{self.tenant.name} | all products together: 10 of 50, 20.0% | "
            "main dashboard: 16 of 50, 32.0%"
        ) in out.getvalue()

    # The queries.

    def test_the_rate_queries_compile(self):
        for model, custom in ((recap_models.CustomRecap, True), (recap_models.Recap, False)):
            for channel in (None, "retail", "onprem"):
                queryset = conversion_recaps(
                    model.objects.filter(archived_at__isnull=True),
                    custom=custom,
                    channel=channel,
                )
                sql, _params = queryset.query.get_compiler("default").as_sql()
                assert "COALESCE" in sql
                assert ("customrecaptemplate" in sql.lower()) is custom
                assert list(queryset) == []

    def test_queries_stay_flat_as_recaps_grow(self):
        def seed(weeks):
            for week in weeks:
                for legacy in (False, True):
                    for first in (START, BEFORE):
                        self._demo(
                            first + timedelta(days=7 * week),
                            poured={FIZZ: 20, ZING: 20},
                            total=4,
                            legacy=legacy,
                        )

        def queries():
            with CaptureQueriesContext(connection) as seen:
                self._card()
            return len(seen)

        seed([0])
        queries()  # what is remembered between pages is read once
        few = queries()
        seed([0, 1, 1, 2, 2, 3, 3])
        assert queries() == few


@pytest.mark.parametrize(
    ("logged", "parts"),
    [
        # Samples of each product share the base; the units stay where they sold.
        (
            {"poured": {1: 30, 2: 10}, "sold": {1: 6, 3: 4}},
            {1: (6.0, 30.0), 2: (0.0, 10.0)},
        ),
        # A combined total is shared like the base.
        ({"poured": {1: 3, 2: 1}}, {1: (9.0, 30.0), 2: (3.0, 10.0)}),
        # No counts by product: the ones named as sampled, else the ones sold.
        ({"picked": {1, 2}, "sold": {1: 6, 3: 4}}, {1: (6.0, 20.0), 2: (0.0, 20.0)}),
        ({"sold": {1: 6}}, {1: (6.0, 40.0)}),
        # 9 is a placeholder: it has a share only where nothing else is named.
        ({"poured": {1: 5, 9: 95}}, {1: (12.0, 40.0)}),
        ({"poured": {9: 95}}, {9: (12.0, 40.0)}),
        ({}, {}),
    ],
)
def test_one_demo_split_by_product(logged, parts):
    given: dict[str, Any] = {"poured": {}, "picked": set(), "sold": {}, **logged}
    demo = {"units": 12, "base": 40}
    assert _rate_parts(demo, real={1, 2, 3}, **given) == parts
    # A demo the dashboard leaves out is in no product's rate.
    assert _rate_parts(None, real={1, 2, 3}, **given) == {}


def test_a_product_without_a_count_of_rated_demos_keeps_its_own():
    assert weekly_detectors._rated_demos(SimpleNamespace(demos_count=4)) == 4
    assert weekly_detectors._rated_demos(SimpleNamespace(demos_count=4, rated_demos=0)) == 0
