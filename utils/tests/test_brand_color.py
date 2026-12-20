from types import SimpleNamespace
from typing import Any, cast

from ambassadors.checkin_web import _brand_primary_color
from events.envelopes import brand_accent
from recaps.envelopes import DailyRetailRollupMailer
from recaps.pdf import _DEFAULT_PDF_ACCENT, _recap_accent_color
from utils.brand_color import (
    hex_relative_luminance,
    normalize_brand_hex,
    tenant_brand_hex,
)


def _fake_tenant(css_variables: dict | None):
    theme = SimpleNamespace(css_variables=css_variables)
    themes = SimpleNamespace(first=lambda: theme)
    return SimpleNamespace(themes=themes, name="Test Brand")


def test_normalize_brand_hex_preserves_valid_six_digit_hex_and_spark_lime():
    assert normalize_brand_hex("#C8A058") == "#C8A058"
    assert normalize_brand_hex("  #c5f546 ") == "#c5f546"
    assert normalize_brand_hex("#830dff") == "#830dff"


def test_normalize_brand_hex_expands_three_digit_hex():
    assert normalize_brand_hex("#369") == "#336699"
    assert normalize_brand_hex("#fff") is None
    assert normalize_brand_hex("#fff", max_luminance=None) == "#ffffff"


def test_normalize_brand_hex_rejects_near_white_colors():
    assert normalize_brand_hex("#FFFFFF") is None
    assert normalize_brand_hex("#FAF9F5") is None
    assert normalize_brand_hex("#F4F4F0") is None
    lum = hex_relative_luminance("#FAF9F5")
    assert lum is not None and lum > 0.85


def test_normalize_brand_hex_converts_oklch_to_safe_hex_and_rejects_white_oklch():
    converted = normalize_brand_hex("oklch(50% 0.2 200)")
    assert converted is not None
    assert converted.startswith("#") and len(converted) == 7
    assert normalize_brand_hex("oklch(0.6 0.22 260 / 1)") is not None
    # Near-white oklch is rejected for light surfaces:
    assert normalize_brand_hex("oklch(98% 0.01 90)") is None


def test_tenant_brand_hex_falls_through_near_white_primary_to_recap_brand():
    tenant = _fake_tenant(
        {
            "--color-primary": "#FAF9F5",
            "--recap-brand": "#D97757",
        }
    )
    assert tenant_brand_hex(tenant) == "#D97757"
    assert brand_accent(tenant) == "#D97757"
    assert _brand_primary_color(tenant) == "#D97757"


def test_pdf_and_rollup_accents_fall_back_cleanly_when_primary_is_white_or_oklch():
    white_tenant = _fake_tenant({"--color-primary": "#FFFFFF"})
    recap = SimpleNamespace(event=SimpleNamespace(tenant=white_tenant), tenant=white_tenant)
    assert _recap_accent_color(recap) == _DEFAULT_PDF_ACCENT
    assert brand_accent(white_tenant) is None
    assert _brand_primary_color(white_tenant) is None

    oklch_tenant = _fake_tenant({"--color-primary": "oklch(55% 0.19 250)"})
    recap_oklch = SimpleNamespace(event=SimpleNamespace(tenant=oklch_tenant), tenant=oklch_tenant)
    pdf_hex = _recap_accent_color(recap_oklch)
    assert pdf_hex.startswith("#") and len(pdf_hex) == 7 and pdf_hex != _DEFAULT_PDF_ACCENT

    dummy_rollup: Any = SimpleNamespace(report_date=None, rows=[])
    mailer_white = DailyRetailRollupMailer(
        recipients=["ops@igniteproductions.co"],
        tenant_name="Dark Brand",
        rollup=cast(Any, dummy_rollup),
        brand_color="#FAF9F5",
    )
    assert mailer_white.brand_color == "#c5f546"

    mailer_oklch = DailyRetailRollupMailer(
        recipients=["ops@igniteproductions.co"],
        tenant_name="Daisy Brand",
        rollup=cast(Any, dummy_rollup),
        brand_color="oklch(55% 0.19 250)",
    )
    assert mailer_oklch.brand_color == pdf_hex
