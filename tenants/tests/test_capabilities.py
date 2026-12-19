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
    is_routed_public_form_slug,
    matches_field_marketing,
    matches_real_american_beer,
    matches_torch_field_marketing,
    tenant_auto_labels_multi_shift_recap,
    tenant_confirmation_product_fallback,
    tenant_field_marketing_program,
    tenant_prefers_legacy_confirmation_products,
    tenant_uses_liquid_death_job_email_template,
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


def test_field_marketing_routing_and_job_email_policies():
    torch = _tenant(slug="torch-thc", name="Torch THC", request_url_name="keee-torch-thc")
    rab = _tenant(slug="real-american-beer", name="Real American Beer")
    mixed = _tenant(slug="real-american-beer", request_url_name="torch")
    ld = _tenant(slug="liquid-death", name="Liquid Death", request_url_name="ighn-liquid-death")
    ld_alias = _tenant(slug="ighn-liquid-death", name="Liquid Death")

    assert matches_torch_field_marketing(torch) is True
    assert matches_torch_field_marketing(rab) is False
    assert matches_real_american_beer(rab) is True
    assert matches_field_marketing(torch) is True
    assert matches_field_marketing(rab) is True
    assert matches_field_marketing(ld) is False

    assert tenant_field_marketing_program(torch) == "torch"
    assert tenant_field_marketing_program(rab) == "real_american_beer"
    # Slug takes precedence over request_url_name to match legacy mail opt-in.
    assert tenant_field_marketing_program(mixed) == "real_american_beer"
    assert tenant_field_marketing_program(ld) is None

    assert tenant_uses_liquid_death_job_email_template(ld) is True
    assert tenant_uses_liquid_death_job_email_template(ld_alias) is False
    assert tenant_uses_liquid_death_job_email_template(torch) is False

    assert is_routed_public_form_slug("ighn-liquid-death") is True
    assert is_routed_public_form_slug("liquid-death") is False
    assert is_routed_public_form_slug(None) is False
