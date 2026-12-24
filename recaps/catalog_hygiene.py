"""Shared SKU & store display hygiene for Program, Client Dashboard, and SKU Scorecard.

Ensures every brand-facing surface agrees on:
* Retired / tombstone placeholder SKUs ("Nonactive", "Inactive", "Do Not Use", etc.)
  being excluded from charts, rankings, and regional leaders.
* Legacy ALL-CAPS SKU imports ("TORCH STRAWBERRY LEMONADE 10G") being smart-cased
  ("Strawberry Lemonade 10g") with unit-aware formatting ("10mg", "12oz", "4-Pack")
  and collision-safe stripping of redundant leading brand prefixes.
* Store / retailer names rejecting bare category placeholders ("Liquors",
  "Liquor Store", "Grocery", "Store", "N/A"), smart-casing all-lowercase typed
  and ALL-CAPS names ("lol liquor" -> "Lol Liquor", "KROGER MARKETPLACE" ->
  "Kroger Marketplace") without harming "H-E-B", "CVS" or "O'Fallon". Which
  spellings are one store or one chain is decided in
  :mod:`events.retailer_aliases` and :mod:`recaps.chain_names`.
"""

from __future__ import annotations

import re

from events.market import case_place_word
from events.retailer_aliases import (
    StoreNames,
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


# Store words whose capitals are part of the name.
_STORE_WORDS = {
    w.casefold(): w
    for w in (
        "HEB", "ABC", "USA", "LLC", "IGA", "NYC", "AJ's", "BJ's", "CJ's", "TJ's",
        "BevMo", "BevMo!", "Co-op", "WinCo", "ShopRite", "ACME", "QFC", "II", "III",
    )
}
# Short words with no vowel that are words, not initials.
_NOT_INITIALS = frozenset(
    {"st", "mt", "ft", "dr", "jr", "sr", "mr", "ms", "mrs", "rd", "ln", "ct", "sq", "hwy", "blvd", "pkwy"}
)


def _case_store_word(word: str) -> str:
    low = word.casefold()
    if low in _STORE_WORDS:
        return _STORE_WORDS[low]
    if "-" in word:
        # "h-e-b" is initials; "hy-vee" and "7-eleven" are words.
        return "-".join(
            p.upper() if len(p) == 1 else _case_store_word(p) for p in word.split("-")
        )
    letters = re.sub(r"[^a-z]", "", low)
    if 2 <= len(letters) <= 3 and letters == low and not set(low) & set("aeiouy"):
        if low not in _NOT_INITIALS:
            return word.upper()
    letters_at = re.search(r"[a-z]", low)
    if letters_at is None:
        return low
    start = letters_at.start()
    return low[:start] + case_place_word(low[start:])


def _smart_case_store(name: str) -> str:
    """Capitalize a store name typed all in lowercase ('lol liquor' -> 'Lol
    Liquor') or, when it has several words, all in capitals. A mixed-case name
    and a single word in capitals ('HEB', 'KROGER') are left as typed."""
    if not any(ch.isalpha() for ch in name):
        return name
    if name != name.lower() and not (name == name.upper() and len(name.split()) > 1):
        return name
    return " ".join(
        w.lower() if w.lower() in _LOWERCASE_STORE_CONNECTORS and i > 0 else _case_store_word(w)
        for i, w in enumerate(name.split(" "))
    )


def clean_store_display_name(
    raw: str | None,
    aliases: dict[str, str] | None = None,
    *,
    strip_store_number: bool = False,
    address: str | None = "",
) -> str:
    """Clean a store or chain label for Program report, Dashboard, or SKU Scorecard.

    ``strip_store_number=True`` gives the chain the store belongs to
    (:func:`recaps.chain_names.chain_label`) instead of the store. With the
    store's ``address``, its own town typed after the name comes off too.

    Returns ``""`` when ``raw`` is empty or a generic/junk placeholder
    (e.g. ``"Liquors"``, ``"Liquor Store"``, ``"Store"``, ``"Unknown"``), so
    multi-candidate callers naturally fall back to the next recorded retailer
    or walk-in place.

    A tenant's map (:class:`events.retailer_aliases.StoreNames`) remembers the
    names it already cleaned: a report reads a few hundred stores thousands of
    times. The map is made anew for each calculation.
    """
    if not isinstance(aliases, StoreNames):
        return _clean_store_display_name(raw, aliases, strip_store_number, address)
    asked = (raw, strip_store_number, address if strip_store_number else "")
    cleaned = aliases.cleaned.get(asked)
    if cleaned is None:
        cleaned = _clean_store_display_name(raw, aliases, strip_store_number, address)
        aliases.cleaned[asked] = cleaned
    return cleaned


def _clean_store_display_name(
    raw: str | None,
    aliases: dict[str, str] | None,
    strip_store_number: bool,
    address: str | None,
) -> str:
    from recaps.chain_names import chain_label, total_wine_name

    cleaned = " ".join((raw or "").split())
    if not cleaned or is_junk_name(cleaned):
        return ""

    staff_named = alias_key(cleaned) in (aliases or {})
    resolved = resolve_store_name(cleaned, aliases).strip()
    if not staff_named:
        resolved = total_wine_name(resolved, aliases) or resolved
    if not resolved or is_junk_name(resolved):
        return ""

    # A marked store number ("H-E-B #614", "HEB #725") stays under its own
    # store-level alias: never rewritten from a banner-only "HEB -> H-E-B"
    # alias before the store's own is accepted.
    base, number, marked = split_store_number(resolved)
    if marked and base and is_junk_name(base):
        return ""
    if strip_store_number:
        return _smart_case_store(chain_label(resolved, aliases, address))
    # "LOL #4" as staff wrote it is "LOL", not the two words of "TOTAL VINE".
    if marked and base and (not staff_named or resolved == f"{base} #{number}"):
        return f"{_smart_case_store(base)} #{number}"
    return _smart_case_store(resolved)
