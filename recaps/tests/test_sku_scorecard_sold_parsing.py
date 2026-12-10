"""Pure-Python unit tests for SKU scorecard per-SKU sold field parsing and matching."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from recaps.sku_scorecard import (
    MAX_LIMIT,
    _SkuLabelMatcher,
    _extract_sold_sku_label,
    _float_conversion_pct,
    _is_sampled_sku_field,
    _parse_sampled_sku_pids,
)


@dataclass
class _FakeProduct:
    id: int
    name: str


class TestExtractSoldSkuLabel:
    @pytest.mark.parametrize(
        ("field_name", "expected"),
        [
            ("Units sold: Tropical Punch", "Tropical Punch"),
            ("Cans sold: Black Cherry 10mg", "Black Cherry 10mg"),
            ("Cans sold - Peach", "Peach"),
            ("4-Packs sold – Mango Chill", "Mango Chill"),
            ("Bottles sold — Ginger Lemon", "Ginger Lemon"),
            ("Cases purchased: Classic Lime", "Classic Lime"),
            ("Single cans sold: Berry Blast", "Berry Blast"),
            ("Sold: Superberry", "Superberry"),
            ("Tropical Punch units sold", "Tropical Punch"),
            ("Peach cans sold", "Peach"),
            ("How many Mango Chill 4-packs sold?", "Mango Chill"),
            ("Classic Lime - Bottles Sold", "Classic Lime"),
            ("Superberry sold", "Superberry"),
            ("Superberry - Sold", "Superberry"),
        ],
    )
    def test_extracts_explicit_per_sku_sold_shapes(self, field_name, expected):
        assert _extract_sold_sku_label(field_name, from_sold_lines=True) == expected

    def test_extracts_container_shape_only_when_from_sold_lines(self):
        assert (
            _extract_sold_sku_label("Peach cans", from_sold_lines=True) == "Peach"
        )
        assert (
            _extract_sold_sku_label("4-Packs: Mango Chill", from_sold_lines=True)
            == "Mango Chill"
        )
        # Without from_sold_lines=True, bare container labels don't claim to be sold lines.
        assert _extract_sold_sku_label("Peach cans", from_sold_lines=False) is None

    @pytest.mark.parametrize(
        "field_name",
        [
            "Total cans sold",
            "Total units sold",
            "How many single cans did consumers purchase?",
            "Single cans sold",
            "4-Packs sold",
            "Units sold",
            "Products purchased during the event",
            "How many consumers would be willing to purchase Peach?",
            "Reasons to decline to purchase Tropical Punch",
            "TOTAL - how many Peach cans did you give away?",
            "Peach cans sampled",
            "Free Tropical Punch cans handed out",
        ],
    )
    def test_rejects_aggregates_intent_and_giveaways(self, field_name):
        assert _extract_sold_sku_label(field_name, from_sold_lines=True) is None
        assert _extract_sold_sku_label(field_name, from_sold_lines=False) is None

    def test_confirmed_sold_fields_allow_custom_wording_naming_a_sku(self):
        assert (
            _extract_sold_sku_label(
                "Peach Retail Movement", is_confirmed_sold=True, from_sold_lines=True
            )
            == "Peach Retail Movement"
        )
        # Generic confirmed aggregate has no meaningful SKU tokens.
        assert (
            _extract_sold_sku_label(
                "Total Units Movement", is_confirmed_sold=True, from_sold_lines=True
            )
            is None
        )


class TestSkuLabelMatcher:
    def setup_method(self):
        self.products = [
            _FakeProduct(1, "Torch THC Peach 10mg 12oz"),
            _FakeProduct(2, "Torch THC Black Cherry 10mg 12oz"),
            _FakeProduct(3, "Torch THC Black Cherry 25mg 12oz"),
            _FakeProduct(4, "Torch THC Black Cherry 10mg 4-Pack"),
            _FakeProduct(5, "Torch THC Mango Chill 12oz"),
            _FakeProduct(6, "Torch THC Original"),
        ]
        self.matcher = _SkuLabelMatcher(self.products, tenant_name="Torch THC")

    def test_exact_and_brand_stripped_matching(self):
        assert self.matcher.match("Torch THC Mango Chill 12oz") == 5
        assert self.matcher.match("Mango Chill 12oz") == 5
        assert self.matcher.match("Mango Chill") == 5
        assert self.matcher.match("Original") == 6

    def test_size_stripped_unique_flavor_matches(self):
        # Only one Peach SKU exists in catalog, so size/potency can be omitted.
        assert self.matcher.match("Peach", full_field_name="Cans sold - Peach") == 1
        assert (
            self.matcher.match(
                "Peach Retail Movement", full_field_name="Peach Retail Movement"
            )
            == 1
        )

    def test_ambiguous_variants_never_guess(self):
        # Black Cherry has 10mg can, 25mg can, and 10mg 4-Pack.
        assert (
            self.matcher.match(
                "Black Cherry", full_field_name="Units sold: Black Cherry"
            )
            is None
        )
        # Even with "Cans sold", both 10mg and 25mg single cans exist -> ambiguous.
        assert (
            self.matcher.match(
                "Black Cherry", full_field_name="Cans sold: Black Cherry"
            )
            is None
        )
        # With 10mg only, both 10mg single can and 10mg 4-Pack exist -> ambiguous.
        assert (
            self.matcher.match(
                "Black Cherry 10mg", full_field_name="Units sold: Black Cherry 10mg"
            )
            is None
        )

    def test_disambiguates_when_potency_or_pack_yields_single_sku(self):
        # 25mg uniquely selects id=3 (handles both "25mg" and "25 mg").
        assert (
            self.matcher.match(
                "Black Cherry 25mg", full_field_name="Units sold: Black Cherry 25mg"
            )
            == 3
        )
        assert (
            self.matcher.match(
                "Black Cherry 25 mg", full_field_name="Units sold: Black Cherry 25 mg"
            )
            == 3
        )
        # 10mg + Single Cans uniquely selects id=2.
        assert (
            self.matcher.match(
                "Black Cherry 10mg",
                full_field_name="Single Cans sold: Black Cherry 10mg",
            )
            == 2
        )
        # 10mg + 4-Packs uniquely selects id=4.
        assert (
            self.matcher.match(
                "Black Cherry 10mg", full_field_name="4-Packs sold: Black Cherry 10mg"
            )
            == 4
        )
        # Bare "4-Packs sold: Black Cherry" also uniquely selects id=4 (only pack variant).
        assert (
            self.matcher.match(
                "Black Cherry", full_field_name="4-Packs sold: Black Cherry"
            )
            == 4
        )

    def test_unknown_flavor_returns_none(self):
        assert self.matcher.match("Blue Raspberry") is None
        assert self.matcher.match("Total Retail Movement") is None

    def test_max_limit_supports_large_catalogs(self):
        assert MAX_LIMIT >= 200

    def test_end_to_end_with_sold_unit_lines_and_confirmed_metric_mapping(self):
        from recaps import metric_mapping
        from recaps.types import _SOLD_ROLLUP_RE, _sold_unit_lines

        pairs = [
            ("Cans sold - Peach", "9"),
            ("Mango Chill cans sold", "7"),
            ("Cans sold: Black Cherry 25mg", "4"),
            ("Cans sold: Black Cherry", "6"),
            (
                metric_mapping.MappedName(
                    "Original Retail Movement", metric_mapping.UNITS_SOLD_SINGLE
                ),
                "5",
            ),
            ("Total cans sold", "31"),
        ]
        sold_lines = _sold_unit_lines(pairs)
        matched: dict[int, int] = {}
        unmatched = 0
        for fname, units in sold_lines:
            is_confirmed = (
                metric_mapping.confirmed_metric_of(fname)
                in metric_mapping.SOLD_METRICS
            )
            label = _extract_sold_sku_label(
                str(fname), is_confirmed_sold=is_confirmed, from_sold_lines=True
            )
            pid = (
                self.matcher.match(label, full_field_name=str(fname))
                if label
                else None
            )
            if pid is not None:
                matched[pid] = matched.get(pid, 0) + units
            elif not _SOLD_ROLLUP_RE.search(str(fname)):
                unmatched += units

        assert matched == {1: 9, 5: 7, 3: 4, 6: 5}
        assert unmatched == 6


class TestSampledSkuChoiceFieldsAndConversionMath:
    def setup_method(self):
        self.products = [
            _FakeProduct(10, "Rest-in-Peach"),
            _FakeProduct(11, "Mango Chainsaw"),
            _FakeProduct(12, "Severed Lime"),
            _FakeProduct(13, "Killer Cola"),
        ]
        self.matcher = _SkuLabelMatcher(self.products, tenant_name="Liquid Death")
        self.catalog_keys = {
            "rest-in-peach",
            "iced tea — rest-in-peach",
            "mango chainsaw",
            "sparkling — mango chainsaw",
            "severed lime",
            "killer cola",
        }

    def test_identifies_sampled_sku_fields_and_rejects_oos_or_sold_counts(self):
        assert _is_sampled_sku_field(
            "Products Sampled", "multiselect", None, self.catalog_keys
        )
        assert _is_sampled_sku_field(
            "Cases Dropped by SKU", "multiselect", None, self.catalog_keys
        )
        assert _is_sampled_sku_field(
            "What flavors were available to taste?", "text", None, self.catalog_keys
        )
        assert _is_sampled_sku_field(
            "Flavors poured",
            "multiselect",
            ["Iced Tea — Rest-in-Peach", "Sparkling — Mango Chainsaw"],
            self.catalog_keys,
        )
        # Out-of-stock pickers and numeric count / sold fields must NOT count as sampled SKUs.
        assert not _is_sampled_sku_field(
            "Out of stock SKUs",
            "multiselect",
            ["Iced Tea — Rest-in-Peach"],
            self.catalog_keys,
        )
        assert not _is_sampled_sku_field(
            "How many single cans did consumers purchase?",
            "number",
            None,
            self.catalog_keys,
        )
        assert not _is_sampled_sku_field(
            "Total Samples Given Out", "number", None, self.catalog_keys
        )

    def test_parses_json_array_and_delimited_sampled_skus(self):
        valid = {10, 11, 12, 13}
        json_val = '["Iced Tea — Rest-in-Peach", "Sparkling — Mango Chainsaw", "Nonactive"]'
        assert _parse_sampled_sku_pids(json_val, self.matcher, valid) == {10, 11}

        csv_val = "Severed Lime, Killer Cola, 42, N/A"
        assert _parse_sampled_sku_pids(csv_val, self.matcher, valid) == {12, 13}

        multiline_val = "• Rest-in-Peach\n- Severed Lime"
        assert _parse_sampled_sku_pids(multiline_val, self.matcher, valid) == {10, 12}

    def test_float_conversion_pct_guards_zero_and_over_100pct(self):
        assert _float_conversion_pct(0.0, 50.0) is None
        assert _float_conversion_pct(10.0, 0.0) is None
        assert _float_conversion_pct(5.0, 2.0) is None  # never >100%
        assert _float_conversion_pct(45.0, 140.0) == 32.1
        assert _float_conversion_pct(29.0, 80.0) == 36.2
        assert _float_conversion_pct(20.0, 20.0) == 100.0

