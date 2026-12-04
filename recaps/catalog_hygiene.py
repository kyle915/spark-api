"""Shared SKU & store display hygiene for Program, Client Dashboard, and SKU Scorecard.

Ensures every brand-facing surface agrees on:
* Retired / tombstone placeholder SKUs ("Nonactive", "Inactive", "Do Not Use", etc.)
  being excluded from charts, rankings, and regional leaders.
* Legacy ALL-CAPS SKU imports ("TORCH STRAWBERRY LEMONADE 10G") being smart-cased
  ("Strawberry Lemonade 10g") with unit-aware formatting ("10mg", "12oz", "4-Pack")
  and collision-safe stripping of redundant leading brand prefixes.
* Store / retailer names rejecting bare category placeholders ("Liquors",
  "Liquor Store", "Grocery", "Store", "N/A"), smart-casing all-lowercase typed
  names ("lol liquor" -> "Lol Liquor"), and canonicalizing known Total Wine
  shorthand ("Total Ofallon" -> "Total Wine & More").
"""

from __future__ import annotations

import re

from events.retailer_aliases import (
    alias_key,
    is_junk_name,
    resolve_store_name,
    split_store_number,
)

# Retired / tombstone Product catalog entries (e.g. "Nonactive", "Inactive", "Do Not Use")
# that admins rename when retiring old SKUs because `events_product` has no `is_active` flag.
_NON_SKU_PLACEHOLDER_RE = re.compile(
    r"^\s*(?:non[-\s]*active|in[-\s]*active|not\s+active|deactivated|archived|"
    r"do\s+not\s+use|dnu|n/?a|none|null|unknown|placeholder|retired|discontinued)\s*$",
    re.IGNORECASE,
)

_UNIT_TOKEN_RE = re.compile(
    r"^(\d+(?:\.\d+)?)(MG|MCG|G|KG|OZ|FLOZ|ML|L|PK|CT)$",
    re.IGNORECASE,
)
_PACK_TOKEN_RE = re.compile(r"^(\d+)-(PACK|PK|CT)$", re.IGNORECASE)
_KEEP_UPPER_ACRONYMS = frozenset(
    {"THC", "CBD", "CBG", "CBN", "IPA", "RTD", "NA", "BBQ", "XO", "VSOP", "USA"}
)
_LOWER_CONNECTORS = frozenset({"and", "or", "with", "of", "in", "by", "for", "the"})

# Chain-level matcher (used when collapsing store locations to retail banners).
_TOTAL_WINE_CHAIN_RE = re.compile(
    r"^(?:total\s+wine(?:\s+(?:&|and)\s+more)?\b|total\s+o'?fallon\b)",
    re.IGNORECASE,
)
# Store-base matcher (preserves distinct suffixes like "#903 Palm Beach Gardens"
# and RetailerAlias choices like "Total Wine", while canonicalizing typo/shorthand
# "Total Ofallon" / "Total O'Fallon" / "Total Wine and More" -> "Total Wine & More").
_TOTAL_WINE_BASE_RE = re.compile(
    r"^(?:total\s+wine\s+(?:&|and)\s+more|total\s+o'?fallon)$",
    re.IGNORECASE,
)
_LOWERCASE_STORE_CONNECTORS = frozenset({"&", "and", "of"})


def is_placeholder_sku_name(name: str | None) -> bool:
    """Return True when ``name`` is blank or a retired/tombstone SKU placeholder."""
    if not name or not name.strip():
        return True
    return bool(_NON_SKU_PLACEHOLDER_RE.match(name))


def smart_case_shouting_sku(raw: str) -> tuple[str, bool]:
    """Convert ALL-CAPS legacy SKU names ('TORCH WATERMELON 10MG') to clean Title Case.

    Leaves already mixed-case names ('Strawberry Lemonade 10mg 4-Pack', 'iPhone')
    completely untouched. Returns ``(formatted, was_shouting)``.
    """
    cleaned = " ".join((raw or "").split())
    letters = [ch for ch in cleaned if ch.isalpha()]
    if len(letters) < 3 or not all(ch.isupper() for ch in letters):
        return cleaned, False

    out_tokens: list[str] = []
    for idx, tok in enumerate(cleaned.split(" ")):
        m_unit = _UNIT_TOKEN_RE.match(tok)
        if m_unit:
            num, unit = m_unit.group(1), m_unit.group(2).lower()
            if unit == "ml":
                unit = "mL"
            out_tokens.append(f"{num}{unit}")
            continue
        m_pack = _PACK_TOKEN_RE.match(tok)
        if m_pack:
            num, suffix = m_pack.group(1), m_pack.group(2).capitalize()
            out_tokens.append(f"{num}-{suffix}")
            continue
        bare = tok.strip("()[]")
        if bare.upper() in _KEEP_UPPER_ACRONYMS:
            out_tokens.append(tok.upper())
            continue
        if idx > 0 and tok.lower() in _LOWER_CONNECTORS:
            out_tokens.append(tok.lower())
            continue
        out_tokens.append(
            "-".join(part.capitalize() for part in tok.split("-"))
        )
    return " ".join(out_tokens), True


def format_sku_name_map(
    raw_by_id: dict[int, str],
    tenant_name: str = "",
) -> dict[int, str]:
    """Build clean, collision-free display names for active SKUs of a tenant.

    Preserves deterministic ordering by iterating ``raw_by_id`` in insertion order.
    """
    brand_words = [
        re.sub(r"[^A-Za-z0-9]", "", w)
        for w in (tenant_name or "").split()
    ]
    brand_lead = brand_words[0] if brand_words and len(brand_words[0]) >= 3 else ""

    staged: dict[int, tuple[str, bool]] = {}
    non_shouting_total = 0
    non_shouting_prefixed = 0
    for pid, raw_val in raw_by_id.items():
        raw = (raw_val or "").strip()
        formatted, was_shouting = smart_case_shouting_sku(raw)
        staged[pid] = (formatted, was_shouting)
        if not was_shouting:
            non_shouting_total += 1
            if brand_lead and formatted.casefold().startswith(f"{brand_lead.casefold()} "):
                non_shouting_prefixed += 1

    # Strip redundant leading brand prefix on legacy ALL-CAPS imports when
    # normal mixed-case SKUs omit the brand prefix and stripping stays unique.
    majority_omits_brand = bool(brand_lead) and (
        non_shouting_total == 0 or non_shouting_prefixed * 2 < non_shouting_total
    )
    taken_keys = {
        fmt.casefold()
        for fmt, was_shouting in staged.values()
        if not was_shouting
    }

    final_names: dict[int, str] = {}
    for pid, (fmt, was_shouting) in staged.items():
        candidate = fmt
        if (
            was_shouting
            and majority_omits_brand
            and fmt.casefold().startswith(f"{brand_lead.casefold()} ")
        ):
            stripped = fmt[len(brand_lead) :].strip(" -–—:")
            if len(stripped) >= 4 and stripped.casefold() not in taken_keys:
                candidate = stripped
        taken_keys.add(candidate.casefold())
        final_names[pid] = candidate
    return final_names


def _smart_case_lowercase_store(name: str) -> str:
    """Capitalize all-lowercase typed store names ('lol liquor' -> 'Lol Liquor')
    while leaving mixed-case and acronym names ('HEB', 'H-E-B', 'Binny\\'s') alone."""
    if not any(ch.isalpha() for ch in name) or name != name.lower():
        return name
    return " ".join(
        w if w in _LOWERCASE_STORE_CONNECTORS and i > 0 else w.capitalize()
        for i, w in enumerate(name.split(" "))
    )


def clean_store_display_name(
    raw: str | None,
    aliases: dict[str, str] | None = None,
    *,
    strip_store_number: bool = False,
) -> str:
    """Clean a store or chain label for Program report, Dashboard, or SKU Scorecard.

    Returns ``""`` when ``raw`` is empty or a generic/junk placeholder
    (e.g. ``"Liquors"``, ``"Liquor Store"``, ``"Store"``, ``"Unknown"``), so
    multi-candidate callers naturally fall back to the next recorded retailer
    or walk-in place.
    """
    cleaned = " ".join((raw or "").split())
    if not cleaned or is_junk_name(cleaned):
        return ""

    alias_map = aliases or {}
    explicit_alias_hit = alias_key(cleaned) in alias_map
    resolved = resolve_store_name(cleaned, alias_map).strip() if alias_map else cleaned
    if not resolved or is_junk_name(resolved):
        return ""

    base, number, marked = split_store_number(resolved)

    if strip_store_number:
        if number and not marked and len(number) < 3:
            base = resolved
        chain = resolve_store_name((base or resolved).strip(), alias_map).strip() if alias_map else (base or resolved).strip()
        if not chain or is_junk_name(chain):
            return ""
        if _TOTAL_WINE_CHAIN_RE.match(chain):
            canonical_tw = resolve_store_name("Total Wine & More", alias_map).strip() if alias_map else ""
            return canonical_tw or "Total Wine & More"
        return _smart_case_lowercase_store(chain)

    # Store-level mode: keep marked store numbers ("H-E-B #614", "HEB #725")
    # under their own store-level RetailerAlias rules (never rewriting "HEB #725"
    # from a banner-only "HEB -> H-E-B" alias before the store alias is accepted),
    # while still rejecting junk bases, fixing "Total Ofallon", and casing lowercase.
    if marked and base:
        if is_junk_name(base):
            return ""
        if explicit_alias_hit:
            return _smart_case_lowercase_store(resolved)
        if _TOTAL_WINE_BASE_RE.match(base):
            clean_base = (
                resolve_store_name("Total Wine & More", alias_map).strip()
                if alias_map
                else ""
            ) or "Total Wine & More"
        else:
            clean_base = _smart_case_lowercase_store(base)
        return f"{clean_base} #{number}"

    if not explicit_alias_hit and _TOTAL_WINE_BASE_RE.match(resolved):
        canonical_tw = (
            resolve_store_name("Total Wine & More", alias_map).strip()
            if alias_map
            else ""
        )
        return canonical_tw or "Total Wine & More"

    return _smart_case_lowercase_store(resolved)
