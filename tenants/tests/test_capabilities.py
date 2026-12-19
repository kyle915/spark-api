"""Unit tests for centralized tenant brand capability policies."""

from __future__ import annotations

from types import SimpleNamespace

from ambassadors.checkin_web import is_feel_free_tenant
from events.event_confirmations import (
    _with_sheet_training_extras,
    is_liquid_death_tenant,
    is_mab_tenant,
)
from tenants.capabilities import (
    tenant_auto_labels_multi_shift_recap,
    tenant_confirmation_product_fallback,
    tenant_prefers_legacy_confirmation_products,
)


def _tenant(**kwargs):
    base = {"slug": "", "name": "", "request_url_name": ""}
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_liquid_death_policy_matches_expected_identities():
    ld = _tenant(slug="liquid-death", name="Liquid Death", request_url_name="ighn-liquid-death")
    assert is_liquid_death_tenant(ld) is True
    assert tenant_prefers_legacy_confirmation_products(ld) is True
    assert tenant_confirmation_product_fallback(ld) == "liquid_death"
    assert is_liquid_death_tenant(_tenant(slug="torch-thc", name="Torch")) is False


def test_mark_anthony_policy_and_extra_training_resources():
    mab = _tenant(slug="mark-anthony-brands", name="Mark Anthony Brands")
    assert is_mab_tenant(mab) is True
    assert tenant_confirmation_product_fallback(mab) == "mab"
    extras = _with_sheet_training_extras(mab, [])
    assert len(extras) == 1
    assert "Long Drink BA Sampling Guide" == extras[0]["label"]
    assert "/training/mark-anthony-brands/ba-training-guide.pdf" in extras[0]["url"]


def test_torch_fallback_and_feel_free_multi_shift_policy():
    torch = _tenant(slug="keee-torch-thc", name="Torch", request_url_name="keee-torch-thc")
    assert tenant_confirmation_product_fallback(torch) == "torch"
    assert tenant_prefers_legacy_confirmation_products(torch) is False
    assert tenant_auto_labels_multi_shift_recap(torch) is False

    ff = _tenant(slug="feel-free", name="Feel Free", request_url_name="bl00-feel-free")
    assert is_feel_free_tenant(ff) is True
    assert tenant_auto_labels_multi_shift_recap(ff) is True
    assert tenant_auto_labels_multi_shift_recap(_tenant(slug="other", name="Other")) is False
