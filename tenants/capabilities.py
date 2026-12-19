"""Centralized tenant identity specs and brand capability policies.

``Tenant`` does not currently carry a general-purpose ``extra_config`` JSON
column (and changes here remain schema-migration-free). Rather than scattering
hardcoded brand slug checks across feature modules, brand-specific fallbacks
and defaults live in this single registry.

When a database-backed tenant flag or config column is later added, switch
the relevant helper here without touching feature callers.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BrandIdentitySpec:
    """Matching rules for legacy brand-scoped behaviors."""

    slugs: frozenset[str] = frozenset()
    url_names: frozenset[str] = frozenset()
    exact_names: frozenset[str] = frozenset()
    name_substrings: tuple[str, ...] = ()
    slug_suffixes: tuple[str, ...] = ()
    url_suffixes: tuple[str, ...] = ()


def _norm_key(value: str | None) -> str:
    return (value or "").strip().lower()


def matches_tenant_identity(tenant, spec: BrandIdentitySpec) -> bool:
    """Return True when ``tenant`` matches any identifier in ``spec``."""
    if tenant is None:
        return False
    slug = _norm_key(getattr(tenant, "slug", None))
    url = _norm_key(getattr(tenant, "request_url_name", None))
    name = _norm_key(getattr(tenant, "name", None))
    if slug and (
        slug in spec.slugs
        or any(slug.endswith(suffix) for suffix in spec.slug_suffixes)
    ):
        return True
    if url and (
        url in spec.url_names
        or any(url.endswith(suffix) for suffix in spec.url_suffixes)
    ):
        return True
    if name and (
        name in spec.exact_names
        or any(sub in name for sub in spec.name_substrings)
    ):
        return True
    return False


LIQUID_DEATH_TENANT_SLUG = "liquid-death"
LIQUID_DEATH_ROUTED_URL_NAME = "ighn-liquid-death"
MAB_TENANT_SLUG = "mark-anthony-brands"
TORCH_TENANT_SLUG = "keee-torch-thc"

TORCH_FIELD_MARKETING_SLUGS = frozenset({"torch", "torch-thc", "keee-torch-thc"})
REAL_AMERICAN_BEER_SLUGS = frozenset({"real-american-beer"})
FIELD_MARKETING_SLUGS = TORCH_FIELD_MARKETING_SLUGS | REAL_AMERICAN_BEER_SLUGS

# Tenants whose public request form applies the RMM territory map.
# Keys match the public form URL segment: /spark-form/ighn-liquid-death.
ROUTED_TENANT_SLUGS: frozenset[str] = frozenset({LIQUID_DEATH_ROUTED_URL_NAME})

LIQUID_DEATH_IDENTITY = BrandIdentitySpec(
    slugs=frozenset({LIQUID_DEATH_TENANT_SLUG, LIQUID_DEATH_ROUTED_URL_NAME}),
    url_names=frozenset({LIQUID_DEATH_ROUTED_URL_NAME, LIQUID_DEATH_TENANT_SLUG}),
    exact_names=frozenset({"liquid death"}),
)

MAB_IDENTITY = BrandIdentitySpec(
    slugs=frozenset({MAB_TENANT_SLUG, "mab", "mark-anthony"}),
    name_substrings=("mark anthony",),
)

TORCH_IDENTITY = BrandIdentitySpec(
    slugs=TORCH_FIELD_MARKETING_SLUGS,
    url_names=TORCH_FIELD_MARKETING_SLUGS,
)

REAL_AMERICAN_BEER_IDENTITY = BrandIdentitySpec(
    slugs=REAL_AMERICAN_BEER_SLUGS,
    url_names=REAL_AMERICAN_BEER_SLUGS,
)

FEEL_FREE_IDENTITY = BrandIdentitySpec(
    slugs=frozenset({"feel-free", "feelfree", "bl00-feel-free", "bl00feelfree"}),
    url_names=frozenset({"feel-free", "feelfree", "bl00-feel-free", "bl00feelfree"}),
    exact_names=frozenset({"feel free"}),
    slug_suffixes=("-feel-free",),
    url_suffixes=("-feel-free",),
)

_MAB_EXTRA_TRAINING_RESOURCES: tuple[tuple[str, str, str], ...] = (
    (
        "Long Drink BA Sampling Guide",
        "/training/mark-anthony-brands/ba-training-guide.pdf",
        "Shopper sampling guide — story, SKUs, dos and don'ts",
    ),
)


def matches_liquid_death(tenant) -> bool:
    """True for the Liquid Death brand (spark-form ``ighn-liquid-death``)."""
    return matches_tenant_identity(tenant, LIQUID_DEATH_IDENTITY)


def matches_mark_anthony(tenant) -> bool:
    """True for Mark Anthony Brands (White Claw / Mike's / Long Drink)."""
    return matches_tenant_identity(tenant, MAB_IDENTITY)


def matches_feel_free(tenant) -> bool:
    """True for the Feel Free brand only (standing link ``FF-YMMK3Q``)."""
    return matches_tenant_identity(tenant, FEEL_FREE_IDENTITY)


def matches_torch_field_marketing(tenant) -> bool:
    """True for Torch THC tenants matched strictly by slug or ``request_url_name``."""
    return matches_tenant_identity(tenant, TORCH_IDENTITY)


def matches_real_american_beer(tenant) -> bool:
    """True for Real American Beer tenants matched by slug or ``request_url_name``."""
    return matches_tenant_identity(tenant, REAL_AMERICAN_BEER_IDENTITY)


def matches_field_marketing(tenant) -> bool:
    """True for brands enrolled in Field Marketing Plans & Scorecard."""
    return matches_torch_field_marketing(tenant) or matches_real_american_beer(tenant)


def tenant_field_marketing_program(tenant) -> str | None:
    """Return ``"torch"`` or ``"real_american_beer"`` (slug first, then URL name)."""
    if tenant is None:
        return None
    slug = _norm_key(getattr(tenant, "slug", None))
    if slug in TORCH_FIELD_MARKETING_SLUGS:
        return "torch"
    if slug in REAL_AMERICAN_BEER_SLUGS:
        return "real_american_beer"
    url_name = _norm_key(getattr(tenant, "request_url_name", None))
    if url_name in TORCH_FIELD_MARKETING_SLUGS:
        return "torch"
    if url_name in REAL_AMERICAN_BEER_SLUGS:
        return "real_american_beer"
    return None


def tenant_uses_liquid_death_job_email_template(tenant) -> bool:
    """Whether ambassador job mailers should render the Liquid Death templates."""
    return _norm_key(getattr(tenant, "slug", None)) == LIQUID_DEATH_TENANT_SLUG


def is_routed_public_form_slug(tenant_slug: str | None) -> bool:
    """Whether a public form slug uses the RMM territory map."""
    return (tenant_slug or "") in ROUTED_TENANT_SLUGS


def tenant_prefers_legacy_confirmation_products(tenant) -> bool:
    """Whether Event Confirmation SKU options prefer the spark-form list over DB rows.

    Liquid Death keeps its spark-form list authoritative so the picker and the
    public request form cannot drift.
    """
    return matches_liquid_death(tenant)


def tenant_confirmation_product_fallback(tenant) -> str | None:
    """Static fallback SKU catalog key when live Product rows are empty."""
    from events.torch_portal import is_torch_tenant

    if matches_liquid_death(tenant):
        return "liquid_death"
    if is_torch_tenant(tenant):
        return "torch"
    if matches_mark_anthony(tenant):
        return "mab"
    return None


def tenant_extra_confirmation_training_resources(
    tenant,
) -> tuple[tuple[str, str, str], ...]:
    """Brand-specific confirmation PDF buttons appended when missing from walk-up."""
    from events.brand_group_sheet import PIVOT_EMAIL_BUTTONS, PIVOT_TENANT_SLUG

    slug = (getattr(tenant, "slug", "") or "").strip()
    if slug == PIVOT_TENANT_SLUG:
        return PIVOT_EMAIL_BUTTONS
    if matches_mark_anthony(tenant):
        return _MAB_EXTRA_TRAINING_RESOURCES
    return ()


def tenant_auto_labels_multi_shift_recap(tenant) -> bool:
    """Whether a ``force_new`` standing recap auto-fills ordinal shift labels.

    Only Feel Free auto-labels ("Second shift", "Third shift", ...); other
    standing brands stay unlabeled unless the check-in page supplies a label.
    """
    return matches_feel_free(tenant)
