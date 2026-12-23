"""Places that look a product up by a typed, printed or saved name, for a brand
whose two product lines share it.

Every brand, store and number here is made up.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.db.models.sql.compiler import SQLCompiler

from ambassadors.tests.two_line_brand import LAGOON, SUMMIT, TwoLineBrand, ticked
from events import models as event_models
from events.request_intake import match_products, product_catalog
from pilot.pos_alias_ai import _fuzzy_match_product, _in_the_right_line
from recaps import models as recap_models
from recaps.shared_names import RecapLines, SharedNames
from tenants.models import Tenant

OLD, NEW = (LAGOON, "Quince"), (SUMMIT, "Quince")
KELP, BIRCH = (LAGOON, "Kelp"), (SUMMIT, "Birch")
CATALOG = [
    ("u1", "Quince", LAGOON),
    ("u2", "Kelp", LAGOON),
    ("u3", "Quince", SUMMIT),
    ("u4", "Birch", SUMMIT),
]


# ─── a pasted request ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "typed, uuid",
    [
        ("The Summit Tonic Quince", "u3"),
        ("quince - the summit tonic", "u3"),
        ("Lagoon Fizz — Quince", "u1"),
        ("Birch", "u4"),
    ],
)
def test_a_typed_line_picks_its_product(typed, uuid):
    matched, unmatched = match_products([typed], CATALOG)
    assert [row[0] for row in matched] == [uuid]
    assert unmatched == []


def test_a_typed_name_of_two_lines_is_left_for_a_person():
    assert match_products(["Quince", "Kelp"], CATALOG) == ([("u2", "Kelp")], ["Quince"])


def test_the_same_name_twice_in_one_line_still_picks_the_first():
    one_line = [(uuid, name, LAGOON) for uuid, name, _line in CATALOG]
    assert match_products(["quince"], one_line) == ([("u1", "Quince")], [])


# ─── suggestions for a register file ────────────────────────────────


def test_a_suggestion_needs_the_line():
    names = SharedNames([(1, "Quince", LAGOON), (2, "Quince", SUMMIT), (3, "Kelp", LAGOON)])
    offered = {
        pid: {"id": pid, "name": label}
        for pid, label in ((1, ticked(*OLD)), (2, ticked(*NEW)), (3, "Kelp"))
    }

    def suggested(raw):
        found = _fuzzy_match_product(raw, list(offered.values()))[0]
        assert found is not None
        right = _in_the_right_line(names, raw, found, offered)
        return right and right["id"]

    assert suggested("quince") is None
    assert suggested("the summit tonic quince") == 2
    assert suggested("summit tonic quince 12 oz") == 2
    assert suggested("quince 12 oz lagoon fizz") == 1
    assert suggested("kelp 12oz") == 3


# ─── every query compiles ───────────────────────────────────────────


def _saved_plan_sku(tenant):
    from events import field_marketing as fm

    with pytest.raises(fm.FieldMarketingError):
        fm._clean_skus(tenant, ["Quince"], event_models.FieldMarketingEvent.ACTIVITY_GUERILLA)


def _offered(tenant):
    from events.field_marketing import sku_catalog

    return sku_catalog(tenant)


def _lookup(tenant):
    from pilot.imports import build_product_lookup

    return build_product_lookup(tenant)


@pytest.mark.parametrize(
    "ask",
    [
        lambda tenant: product_catalog(tenant.pk),
        _offered,
        _saved_plan_sku,
        _lookup,
    ],
    ids=["request form", "plan catalog", "saved plan", "file lookup"],
)
def test_the_queries_compile(monkeypatch, ask):
    """Compiles what each one sends, against an empty answer: no database."""
    sent = []

    def compile_only(self, *_args, **_kwargs):
        sent.append(self.as_sql()[0])
        return []

    monkeypatch.setattr(SQLCompiler, "execute_sql", compile_only)
    ask(Tenant(pk=1, name="Made Up Drinks"))
    assert sent and all(sql.startswith("SELECT") for sql in sent)


@pytest.mark.django_db(transaction=True)
class TestLookupsWithSharedNames(TwoLineBrand):
    # Files with a product column.

    def lookup(self):
        from pilot.imports import build_product_lookup

        return build_product_lookup(self.tenant)

    def test_a_file_reads_the_line_and_never_guesses(self):
        from pilot.imports import resolve_products_from_cell

        cell = "The Summit Tonic - Quince; Quince Lagoon Fizz; Quince; Birch"
        matched, unmatched = resolve_products_from_cell(cell, self.lookup())
        assert [row["product_id"] for row in matched] == [
            self.products[pair].id for pair in (NEW, OLD, BIRCH)
        ]
        assert unmatched == ["Quince"]

    def test_a_products_own_name_goes_before_a_line_and_a_name(self):
        own = self.product(LAGOON, "The Summit Tonic Moss")
        self.product(LAGOON, "Moss")
        summit = self.product(SUMMIT, "Moss")
        assert self.lookup()["the summit tonic moss"].id == own.id
        assert self.lookup()["moss the summit tonic"].id == summit.id

    def test_words_that_fit_two_products_are_left_for_a_person(self):
        for name in ("Red", "Red Berry"):
            self.lines[name] = event_models.ProductType.objects.create(name=name, **self.by)
        for line, name in (("Red", "Berry Mix"), ("Red Berry", "Mix")):
            self.product(line, name)
            self.product(LAGOON, name)
        lookup = self.lookup()
        assert "red berry mix" not in lookup
        assert {"berry mix red", "mix red berry", "lagoon fizz mix"} <= set(lookup)

    def test_importing_the_same_product_list_again_creates_nothing(self):
        from tenants.launch import import_products

        rows = [
            {"name": name, "product_type": line}
            for line, name in (*self.products, (LAGOON, "Moss"), (SUMMIT, "Moss"))
        ]
        made = [
            import_products(tenant=self.tenant, creator=self.sys, rows=rows)["created"]
            for _time in range(2)
        ]
        assert made == [2, 0]

    def test_the_only_line_still_sold_takes_the_bare_name(self):
        event_models.Product.objects.filter(id=self.products[NEW].id).update(is_archived=True)
        assert self.lookup()["quince"].id == self.products[OLD].id

    def test_a_name_someone_accepted_stays_accepted(self):
        from pilot.models import ProductAlias

        ProductAlias.objects.create(
            tenant=self.tenant,
            alias_name="Quince",
            alias_key="quince",
            product=self.products[NEW],
            status=ProductAlias.STATUS_ACCEPTED,
        )
        assert self.lookup()["quince"].id == self.products[NEW].id

    # A receipt.

    def receipt_product(self, printed, recap):
        from pilot.imports import normalize_product_key
        from recaps.receipt_audit import _match_brand_product

        found = _match_brand_product(
            printed,
            product_lookup=self.lookup(),
            active_products=list(
                event_models.Product.objects.filter(tenant=self.tenant).order_by("id")
            ),
            normalize_fn=normalize_product_key,
            recap_lines=RecapLines(SharedNames.for_tenant(self.tenant.id), [recap.id]),
            recap=f"C{recap.id}",
        )
        return found and found.id

    def test_a_receipt_follows_its_print_then_its_demo(self):
        demo = self.demo(poured={NEW: 5})
        assert self.receipt_product("QUINCE 12OZ", demo) == self.products[NEW].id
        assert self.receipt_product("LAGOON FIZZ QUINCE 12OZ", demo) == self.products[OLD].id
        assert self.receipt_product("KELP 12OZ", demo) == self.products[KELP].id
        assert self.receipt_product("QUINCE 12OZ", self.demo()) is None

    # The connector's register sales.

    def test_register_sales_keep_the_lines_apart(self):
        from spark_mcp import tools

        cells = [
            {"product_id": self.products[pair].id, "product_name": name, "register_units": units}
            for pair, name, units in ((OLD, "Quince", 5), (NEW, "Quince", 7), (KELP, "Kelp", 1))
        ]
        ctx: Any = SimpleNamespace(
            tenant_id=self.tenant.id, tenant_name=self.tenant.name, user=self.sys
        )
        with (
            patch.object(tools, "_brand_workspace_access", return_value=None),
            patch.object(tools, "_effective_states", return_value=None),
            patch.object(tools, "_effective_chains", return_value=None),
            patch(
                "pilot.pos.build_retailer_pos_measurement",
                return_value={"available": True, "store_weeks": [{"sku_cells": cells}]},
            ),
        ):
            out, _count = tools.get_store_velocity_and_roi(
                ctx, {"start_date": "2026-09-01", "end_date": "2026-09-28"}
            )
        assert {row["sku"]: row["register_units"] for row in out["top_skus"]} == {
            ticked(*OLD): 5,
            ticked(*NEW): 7,
            "Kelp": 1,
        }

    def test_the_return_list_names_the_line(self):
        from brand_insights.roi_pacing import compute_roi_leaderboard
        from pilot.models import CanonicalVisit, RetailerSalesImport, RetailerSalesRow

        month = date(2026, 9, 1)
        store = {"store_key": "corner:1", "store_label": "Corner Market 1", "chain_key": "corner"}
        visit = CanonicalVisit.objects.create(
            tenant=self.tenant,
            visit_date=month,
            status=CanonicalVisit.STATUS_COMPLETED,
            event_type=self.event_type,
            **store,
        )
        access: Any = SimpleNamespace(
            tenant=self.tenant,
            provider_id=None,
            is_provider_scoped=False,
            can_view_brand_consolidated=True,
            sees_every_recap=True,
        )

        def labels():
            rows = compute_roi_leaderboard(
                access,
                month=month,
                group_by="sku",
                today=date(2026, 10, 1),
                preloaded_visits=[visit],
            )
            return {row.group_label for row in rows}

        self.demo(poured={OLD: 5, NEW: 5, KELP: 5})
        assert labels() == {ticked(*OLD), ticked(*NEW), "Kelp"}
        # From here on the list is made of register sales.
        file = RetailerSalesImport.objects.create(
            tenant=self.tenant,
            retailer_banner="Corner Market",
            owner=self.sys,
            period_start=month,
            period_end=date(2026, 9, 30),
            filename="sales.csv",
            file_sha256="a" * 64,
        )
        for number, pair in enumerate((OLD, NEW, BIRCH), 1):
            RetailerSalesRow.objects.create(
                sales_import=file,
                tenant=self.tenant,
                row_number=number,
                week_start=month,
                week_end=date(2026, 9, 7),
                product=self.products[pair],
                register_units=number,
                match_status=RetailerSalesRow.MATCH_MATCHED,
                **store,
            )
        assert labels() == {ticked(*OLD), ticked(*NEW), "Birch"}

    # Field marketing plans.

    def test_a_plan_offers_and_books_the_line(self):
        from events import field_marketing as fm

        assert fm.sku_catalog(self.tenant) == [
            "Birch",
            ticked(LAGOON, "Fig"),
            ticked(SUMMIT, "Fig"),
            "Kelp",
            ticked(*OLD),
            ticked(*NEW),
        ]
        activity = event_models.FieldMarketingEvent.ACTIVITY_GUERILLA
        picks = [ticked(*NEW), "Kelp", "Fig"]
        # "Fig" is what a plan saved before this could hold.
        assert fm._clean_skus(self.tenant, picks, activity) == picks
        with pytest.raises(fm.FieldMarketingError):
            fm._clean_skus(self.tenant, [ticked(LAGOON, "Birch")], activity)

        request = self.request()
        plan: Any = SimpleNamespace(tenant=self.tenant, sku_names=picks)
        fm._attach_request_products(request, plan, self.sys)
        assert list(
            event_models.RequestProduct.objects.filter(request=request)
            .order_by("id")
            .values_list("product_id", flat=True)
        ) == [self.products[NEW].id, self.products[KELP].id]

    def test_a_plans_results_name_the_line(self):
        from events.plan_results import skus_not_on_recaps
        from recaps import plan_metrics as pm

        recap = self.demo(poured={OLD: 5, NEW: 7, KELP: 1})
        (samples,) = [
            metric
            for metric in pm.recap_metrics(recap, pm.KIND_CUSTOM)
            if metric.key == pm.SAMPLES_BY_SKU
        ]
        assert samples.value == 13
        assert dict(samples.parts) == {ticked(*OLD): 5, ticked(*NEW): 7, "Kelp": 1}

        planned = [ticked(*NEW), "Quince", "Fig", ticked(LAGOON, "Fig"), "Birch"]
        assert skus_not_on_recaps(self.tenant.id, planned, dict(samples.parts)) == [
            "Fig",
            ticked(LAGOON, "Fig"),
            "Birch",
        ]

    # A new brand's product list.

    def test_a_product_list_with_two_lines_keeps_both(self):
        from tenants.launch import import_products, preview_catalog_entries

        tenant = self.create_tenant(name="Other Drinks", slug="made-up-other")
        rows = [
            {"name": "Plum", "product_type": "Still"},
            {"name": "Plum", "product_type": "Sparkling"},
            {"name": "Sage", "product_type": "Still"},
        ]
        assert preview_catalog_entries(tenant, rows) == [
            ("Still", "Plum"),
            ("Sparkling", "Plum"),
            ("Still", "Sage"),
        ]
        first = import_products(tenant=tenant, creator=self.sys, rows=rows)
        again = import_products(tenant=tenant, creator=self.sys, rows=rows)
        assert (first["created"], first["reused"]) == (3, 0)
        assert (again["created"], again["reused"]) == (0, 3)
        assert len(preview_catalog_entries(tenant, rows)) == 3

    def test_a_product_that_only_changed_line_is_still_the_same_product(self):
        from tenants.launch import import_products

        rows = [{"name": "Kelp", "product_type": "New Line"}]
        result = import_products(tenant=self.tenant, creator=self.sys, rows=rows)
        assert (result["created"], result["reused"]) == (0, 1)

    # Renaming one of the two.

    def test_a_rename_leaves_the_other_lines_answers(self):
        from recaps.rename_catalog_labels import rename_catalog_label

        demos = {
            "labelled": self.demo(ticks=[ticked(*NEW), ticked(*OLD)]),
            "bare, its form": self.demo(ticks=["Quince"], form=self.summit_form),
            "bare, other line": self.demo(ticks=["Quince"], poured={OLD: 1}),
            "bare, open": self.demo(ticks=["Quince"]),
        }
        rename_catalog_label(
            user=self.staff(), product_id=self.products[NEW].id, product_type_id=None, name="Pear"
        )
        answers = {
            what: recap_models.CustomFieldValue.objects.get(
                custom_recap=demo, custom_field__name="Products Sampled"
            ).value
            for what, demo in demos.items()
        }
        assert ticked(SUMMIT, "Pear") in answers["labelled"]
        assert ticked(*OLD) in answers["labelled"]
        assert answers["bare, its form"] == '["Pear"]'
        assert answers["bare, other line"] == '["Quince"]'
        assert answers["bare, open"] == '["Quince"]'

    def rename(self, name, *, product=None, line=None):
        from recaps.rename_catalog_labels import rename_catalog_label

        rename_catalog_label(
            user=self.staff(),
            product_id=product and self.products[product].id,
            product_type_id=line and self.lines[line].id,
            name=name,
        )

    def sold_fields(self):
        return set(
            recap_models.CustomField.objects.filter(
                custom_recap_template=self.form, name__startswith="Units sold"
            ).values_list("name", flat=True)
        )

    def test_a_sold_field_with_its_line_follows_the_rename(self):
        self.demo(sold={ticked(*NEW): 3, ticked(*OLD): 4, "Quince": 1, "Birch": 2})
        self.rename("Pear", product=NEW)
        assert self.sold_fields() == {
            "Units sold: The Summit Tonic — Pear",
            "Units sold: Lagoon Fizz — Quince",
            "Units sold: Quince",
            "Units sold: Birch",
        }
        self.rename("Lagoon Water", line=LAGOON)
        assert "Units sold: Lagoon Water — Quince" in self.sold_fields()

    def staff(self):
        return SimpleNamespace(
            id=None, is_authenticated=True, is_superuser=True, is_staff=True
        )
