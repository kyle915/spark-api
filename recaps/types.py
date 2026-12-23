from __future__ import annotations

import asyncio
import copy
import logging
import re

import strawberry_django
import strawberry
from strawberry.dataloader import DataLoader
from strawberry.relay import Node
from typing import Iterable, List
from django.db.models import Q
from strawberry.scalars import JSON

from events import types as event_types
from events.market import tidy_city
from events.retailer_aliases import accepted_alias_map
from jobs import types as job_types
from ambassadors import types as ambassador_types
from tenants import types as tenant_types
from . import models
from asgiref.sync import sync_to_async
from utils.gcs import public_url
from utils.stored_links import answer_file_key, recap_file_key
from .catalog_hygiene import clean_store_display_name
from .heic_conversion import display_blob_name, is_heic_blob
from .recap_types import recap_type_key
from . import metric_mapping
from .numbers import is_clean_count, parse_count
from .shared_answers import shared_answer as _shared_answer
from utils.graphql.ba_privacy import (
    BaPrivate,
    BaViewer,
    resolve_ba_viewer,
    short_ba_name,
)
from utils.graphql.permissions import _is_admin_access, resolve_request_user_access

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pure derivation helpers for the CustomRecap list-card scalars.
#
# These replicate, byte-for-byte, the client-side logic in
# spark-front-client `SparkRecapsList.tsx` (customSoldUnits /
# customConsumersSampled / isImage) so that moving the math server-side
# does NOT change the numbers/thumbnail the cards already display. The
# logic lives in module-level functions (not inline in the resolvers) so
# the unit tests can exercise the exact regex/parse rules without a DB.
# ---------------------------------------------------------------------------

# Event Date fallback chain, shared by the `event_date` resolver. Pulled out
# as a module-level pure helper (like the card-derivation helpers above) so the
# fallback can be unit-tested without standing up the Strawberry schema, and so
# it mirrors the PDF's `recaps.pdf._event_date`. Returns the first available of
#     event.date → event.start_time → request.date → request.start_time
# as a raw datetime/date (caller isoformat()s it), or None when all are absent.
# Null-safe: tolerates a None event / None request / missing attrs.
def _resolve_event_date(event):
    if event is None:
        return None
    value = getattr(event, "date", None) or getattr(event, "start_time", None)
    if not value:
        request = getattr(event, "request", None)
        if request is not None:
            value = getattr(request, "date", None) or getattr(
                request, "start_time", None
            )
    return value or None


# Matches the whole word can(s) or pack(s) in a field NAME — e.g. "Single
# Cans", "Packs Sold" — while excluding "willing to purchase"-style fields.
# Mirrors SOLD_FIELD_RE = /\b(cans?|packs?)\b/i. This is the PRIMARY (granular
# SKU) matcher used by drink tenants (Girl Beer, Total Wireless).
_SOLD_FIELD_RE = re.compile(r"\b(cans?|packs?)\b", re.IGNORECASE)

# "Units moved" FALLBACK for templates that don't break sales into cans/packs.
# Covers "sold", "bought", and "purchase/purchased" phrasings — Stone House
# Bread (bread) logs actual sales as "How many products did consumers PURCHASE
# during the event?", with no "sold" in the label (an earlier \bsold\b-only
# matcher missed it). Only consulted when NO cans/packs field exists, so
# cans/packs (drink) templates are unaffected. Non-numeric matches (e.g. a
# "Sold out?" yes/no) are dropped by the int parse.
_SOLD_FALLBACK_RE = re.compile(r"\b(sold|bought|purchase[ds]?)\b", re.IGNORECASE)

# Per-SKU lines ("Units sold: Almond Oil") outrank a rolled-up
# "Total units sold today" so the total is not added on top of the parts.
_SOLD_SKU_LINE_RE = re.compile(r"units sold\s*:", re.IGNORECASE)

# Same rule for cans/packs: a "# of Total Cans Sold" rollup is not added on
# top of "single cans" / "packs" lines on the same recap. Brew Dr recaps
# filed across its Aug 2026 template switch carry both.
_SOLD_ROLLUP_RE = re.compile(r"\btotal\b", re.IGNORECASE)

# Intent/likelihood phrasing that must NEVER be counted as actual sales even
# though it contains "purchase" — e.g. "willing to purchase", "would not be
# willing to purchase", "likely to purchase". The same Stone House Bread
# template has both "...would be willing to purchase..." (intent) and "...did
# consumers purchase during the event" (actual); only the latter is a sale.
# "Reasons to decline to purchase" (Torch) is a prose question, never a count:
# on a template with no cans/packs field it reached the fallback, and the old
# digit-strip reader turned its answer into numbers like 253010.
_SOLD_EXCLUDE_RE = re.compile(
    r"willing|intent|would|interested|likely|plan\s+to|declin|\breasons?\b",
    re.IGNORECASE,
)

# Give-away wording. Torch's guerilla template asks "TOTAL - how many cans
# did you give away?": the word "cans" made it a SOLD line, so free samples
# were reported to the client as sales. A field worded as giving product away
# (given / handed out / sampled / free / comped / donated / distributed) is
# never a sale. A name that ALSO says sold / bought / purchased is still a
# sale ("Cans sold to consumers who sampled"), so the exclusion only bites
# names with no sale word at all. A field staff confirmed as units sold
# (recaps.metric_mapping) is decided by that confirmation, not by this.
_GIVEAWAY_RE = re.compile(
    r"\b(?:give|gave|given|giving|giveaways?|hand(?:ed|ing)?\s*out|"
    r"sampl(?:e|es|ed|ing)|free|comp(?:s|ed|limentary)|donat\w*|"
    r"distribut\w*)\b",
    re.IGNORECASE,
)
_SALE_WORD_RE = re.compile(r"\b(?:sold|sells?|sales?|bought|purchase[ds]?)\b", re.IGNORECASE)


def _is_giveaway_name(name: str | None) -> bool:
    """True when a field name counts product given away, not sold.

    Shared by every SOLD reader (the recap list's soldUnits, the cans / packs
    splits on the dashboard, Program KPIs and the campaign report), so free
    samples never count as sales on one screen and not another."""
    if not name:
        return False
    return bool(_GIVEAWAY_RE.search(name)) and not _SALE_WORD_RE.search(name)


# First field whose NAME contains "consumer(s) sampled".
#
# The second alternative covers the QUESTION form. Feel Free's template asks
# "How many TOTAL consumers did you sample?" — the same metric worded
# naturally, matching nothing, so their consumers-sampled KPI would have read
# "—" forever with the number sitting right there in the recap. Kept narrow
# (the words stay adjacent apart from "did you") so it can't swallow prose;
# _SAMPLED_DESC_EXCLUDE_RE below remains the backstop for descriptive fields.
#
# The third alternative is Total Wireless / G7's BA Event Recap wording:
# "How many consumers did you interact with?" — same count, same KPI.
_CONSUMERS_SAMPLED_RE = re.compile(
    r"consumers?\s+sampled|"
    r"consumers?\s+did\s+you\s+sample|"
    r"consumers?\s+did\s+you\s+interact",
    re.IGNORECASE,
)

# Tier 2 fallback used ONLY when a template has no explicit "consumers sampled"
# (or demographics "who sampled (total)") field. Covers engagement-led brand
# templates that ask for people approached/interacted/served instead of tasting:
#   - Luckin Coffee: "Number of people approached and engaged"
#   - Bastion Buntin / Brand Revolution / Breakaway: "How many people did you
#     [personally] interact with...?"
#   - Dude Wipes: "Consumer interaction count"
#   - Sipli: "Number of unique people served"
# Never preempts Girl Beer's "Men/Women who sampled (Total)" or any explicit
# consumers-sampled field.
_ENGAGED_FALLBACK_RE = re.compile(
    r"people\s+approached\s+and\s+engaged|"
    r"people\s+did\s+you\s+(?:\w+\s+)?interact\s+with|"
    r"consumer\s+interaction\s+count|"
    r"unique\s+people\s+served",
    re.IGNORECASE,
)

# A field can MENTION "consumers sampled" in its label yet be a free-text
# DESCRIPTION, not a count — e.g. Stone House Bread's "General demographics of
# consumers sampled (age range, gender, ethnicity)". Its prose answer
# ("...ranged from 19 to ...60s...") would digit-strip into a bogus 1960 and
# blow up the consumers-sampled total. Names matching this are descriptive, so
# they're never treated as the count.
_SAMPLED_DESC_EXCLUDE_RE = re.compile(
    r"demographic|age\s*range|ethnicit|gender", re.IGNORECASE
)

# Demographics-style sampled totals — Girl Beer's template counts sampled
# consumers as "Men who sampled (Total)" / "Women who sampled (Total)"
# rows instead of one "Consumers Sampled" field. Only "(Total)" rows are
# summed; the per-age-bracket rows would double count.
_SAMPLED_TOTAL_RE = re.compile(
    r"who\s+sampled\s*\(\s*total\s*\)", re.IGNORECASE
)

# Free-text "samples handed out" headline (Girl Beer: "Total Samples
# Given Out") — the samples-distributed fallback when a template has no
# structured product-sample rows.
_SAMPLES_GIVEN_RE = re.compile(
    r"samples?\s+(given|distributed|handed)", re.IGNORECASE
)

# Account / corporate-card SPEND fields — the dollar amount a BA put on the
# account card at the event. Drives the export's "Account Spend" column.
# Matches "Account Spend", "Amount Spent", "Total Spend", "Corporate Card
# Spend", "Spend ($)". Deliberately avoids a bare "spent" (would catch "time
# spent setting up"); the boolean "Corporate Card Used?" matches but its
# yes/no value parses to None and is skipped, so it never fakes a $ amount.
_ACCOUNT_SPEND_RE = re.compile(
    r"account\s*spend|corporate\s*card|amount\s*spent|total\s*spend|\bspend\b",
    re.IGNORECASE,
)

_DRY_DEMO_FIELD_RE = re.compile(r"\bdry\s*demo\b", re.IGNORECASE)
_PEOPLE_ENGAGED_RE = re.compile(r"^\s*people\s+engaged\b", re.IGNORECASE)
_YES_VALUES = frozenset({"yes", "y", "true", "1"})

# Custom field that names the brand ambassador — the export's BA-name
# fallback for recaps with no linked Spark ambassador and no typed
# external_ba_name (imported / form-entered BAs). Conservative on purpose:
# only fields that clearly name the BA, not a free "your name" that could be
# a store-contact field.
_BA_NAME_FIELD_RE = re.compile(
    r"brand\s*ambassador|ambassador'?s?\s*name|\bba\s*name\b|"
    r"rep\s*name|promoter\s*name|field\s*rep",
    re.IGNORECASE,
)

# external_ba_name for a viewer who is neither staff nor the recap's own BA.
_ba_typed_name = BaPrivate(
    lambda recap: short_ba_name(recap.external_ba_name) or None,
    owner="ambassador_id",
    columns=("external_ba_name",),
)


async def _reads_ba_names(recap, viewer: BaViewer) -> bool:
    """True when the viewer may read this recap's BA name as typed."""
    if viewer.sees_all:
        return True
    if not viewer.ambassador_ids:
        return False
    if "ambassador_id" not in getattr(recap, "__dict__", {}):
        return viewer.is_own(
            await sync_to_async(lambda: getattr(recap, "ambassador_id", None))()
        )
    return viewer.is_own(recap.ambassador_id)


# A resolved public URL is treated as a renderable hero image only when it
# ends in one of these extensions (optionally followed by a query string).
# Mirrors the frontend isImage = /\.(jpe?g|png|webp|gif)(\?|$)/i — note it
# deliberately does NOT include heic/heif, matching the frontend, whose
# list card requests the raw `url` (HEIC there falls back to a separate
# decoder and is never chosen as the <img> hero).
_IMAGE_URL_RE = re.compile(r"\.(jpe?g|png|webp|gif)(\?|$)", re.IGNORECASE)


def _parse_recap_int(value: str | None) -> int | None:
    """The count in a recap answer, or None. Delegates to
    :func:`recaps.numbers.parse_count`, the one reader every recap number
    goes through ("1,234" -> 1234, "~30" -> 30, "20-30" -> 20, prose and
    negatives -> None). Kept under this name for its many importers."""
    return parse_count(value)


def _sold_units_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> int | None:
    """Sum the parsed values of the template's "sold" fields.

    `fields` is an iterable of (name, value) pairs. Two tiers:
      1. PRIMARY — fields whose NAME matches cans/packs (the granular SKU
         breakdown drink tenants use). If any parse to a finite int, return
         their sum.
      2. FALLBACK — only when NO cans/packs field exists: fields whose NAME
         says sold/bought/purchased (e.g. Stone House Bread's "How many
         products did consumers PURCHASE during the event?"), EXCLUDING
         intent phrasing ("willing to purchase", "would purchase") so
         purchase intent is never counted as a sale. Lets bread/other-unit
         templates populate SOLD instead of showing "—".

    Returns None when neither tier finds a numeric match, so non-sales
    templates show "—" rather than a misleading 0.
    """
    lines = _sold_unit_lines(fields)
    return sum(n for _, n in lines) if lines else None


def _sold_unit_lines(
    fields: Iterable[tuple[str | None, str | None]],
    *,
    exclude_giveaway: bool = True,
) -> list[tuple[str, int]]:
    """The (field name, parsed count) pairs `_sold_units_from_fields` sums —
    each counted as-is (a pack is 1 unit, never multiplied by pack size).

    A field staff confirmed (:mod:`recaps.metric_mapping`) is decided by that
    confirmation alone: it is a sold line when confirmed as units sold and is
    left out otherwise. The name vocabulary below runs only over fields
    nobody has confirmed.

    ``exclude_giveaway=False`` is the rule before give-away wording was
    excluded; only the read-only impact audit
    (:mod:`recaps.number_fixes_audit`) passes it."""
    decided, pairs = metric_mapping.split_decided(fields)
    confirmed_lines = []
    for name, value in decided:
        if name.metric not in metric_mapping.SOLD_METRICS:
            continue
        parsed = _parse_recap_int(value) if _is_clean_count(value) else None
        if parsed is not None:
            confirmed_lines.append((name, parsed))

    def _match(pattern, exclude=None):
        out = []
        for name, value in pairs:
            if not name or not pattern.search(name):
                continue
            if exclude is not None and exclude.search(name):
                continue
            if exclude_giveaway and _is_giveaway_name(name):
                continue  # free product handed out is not a sale
            parsed = _parse_recap_int(value)
            if parsed is not None:
                out.append((name, parsed))
        return out

    cans_packs = _match(_SOLD_FIELD_RE)
    parts = [line for line in cans_packs if not _SOLD_ROLLUP_RE.search(line[0])]
    if parts:
        cans_packs = parts
    sku_lines = _match(_SOLD_SKU_LINE_RE, exclude=_SOLD_EXCLUDE_RE)
    by_wording = (
        sku_lines
        or cans_packs
        or _match(_SOLD_FALLBACK_RE, exclude=_SOLD_EXCLUDE_RE)
    )
    if confirmed_lines:
        if sku_lines:
            # When granular "Units sold: <SKU>" lines are present (e.g. dynamic
            # per-SKU sales capture), avoid double-counting staff-confirmed
            # generic aggregate/rollup fields ("Total cans sold", "How many
            # single cans did consumers purchase?"). Keep any confirmed field
            # that names a specific SKU or uses "Units sold:".
            generic_agg_re = re.compile(
                r"^(?:how\s+many\s+)?(?:total\s+|single\s+|individual\s+)?"
                r"(?:units?|cans?|packs?|bottles?|cases?|products?)\s+"
                r"(?:did\s+(?:consumers?|customers?|shoppers?)\s+)?"
                r"(?:sold|purchased?|bought)",
                re.IGNORECASE,
            )
            kept_confirmed = [
                line
                for line in confirmed_lines
                if not _SOLD_ROLLUP_RE.search(line[0])
                and not generic_agg_re.search(str(line[0]).strip())
            ]
            return kept_confirmed + sku_lines if kept_confirmed else sku_lines
        return confirmed_lines + by_wording
    return by_wording


def _is_clean_count(value: str | None) -> bool:
    """True when the value is just a number, not prose. Guards the
    consumers-sampled matcher: a free-text field that merely mentions
    'consumers sampled' (a demographics answer like '...19 to 60s...') must
    NOT be read as a count (that produced a bogus 1960). See
    :func:`recaps.numbers.is_clean_count` for the accepted shapes."""
    return is_clean_count(value)


def _consumers_sampled_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> int | None:
    """Parsed value of the FIRST 'consumers sampled' COUNT field, else None.

    Mirrors customConsumersSampled — returns the first finite parse and stops;
    None when no such field has a numeric value. Skips fields that only
    DESCRIBE the sampled consumers (demographics / age range / gender /
    ethnicity) or whose value is free text rather than a clean number, so a
    prose answer can't be digit-mashed into a bogus total.

    A field staff confirmed as consumers sampled (:mod:`recaps.metric_mapping`)
    wins over the wording match; a field confirmed as anything else is never
    read as this count. The clean-number guard applies to confirmed fields
    too.
    """
    decided, pairs = metric_mapping.split_decided(fields)
    confirmed_total = 0
    confirmed_hit = False
    for name, value in decided:
        if name.metric != metric_mapping.CONSUMERS_SAMPLED:
            continue
        if not _is_clean_count(value):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            confirmed_total += parsed
            confirmed_hit = True
    if confirmed_hit:
        return confirmed_total
    for name, value in pairs:
        if not name or not _CONSUMERS_SAMPLED_RE.search(name):
            continue
        if _SAMPLED_DESC_EXCLUDE_RE.search(name):
            continue  # descriptive field, not a count
        if not _is_clean_count(value):
            continue  # free-text value — don't mash prose into a number
        parsed = _parse_recap_int(value)
        if parsed is not None:
            return parsed
    # No "consumers sampled" field — fall back to demographics totals
    # ("Men/Women who sampled (Total)", Girl Beer style), summed.
    total = 0
    matched = False
    for name, value in pairs:
        if not name or not _SAMPLED_TOTAL_RE.search(name):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            total += parsed
            matched = True
    if matched:
        return total
    # Tier 2 fallback ONLY when the template has neither a "consumers sampled"
    # nor a demographics "who sampled (Total)" count (Luckin Coffee, Brand
    # Revolution, Bastion Buntin, Breakaway, Dude Wipes, Sipli).
    for name, value in pairs:
        if not name or not _ENGAGED_FALLBACK_RE.search(name):
            continue
        if _SAMPLED_DESC_EXCLUDE_RE.search(name):
            continue
        if not _is_clean_count(value):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            return parsed
    return None


def _tried_before_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> int | None:
    """Parsed value of the 'had tried … before' COUNT field, else None.

    Liquid Death / Feel Free / Sipli ask prior-trier counts with wording like
    'had tried a … flavor before'. Used to derive first-time consumers when a
    template has no explicit 'first time' field.
    """
    for name, value in fields:
        if not name or metric_mapping.confirmed_metric_of(name) is not None:
            continue
        label = name.lower()
        if "tried" not in label or "before" not in label:
            continue
        if "percent" in label or "%" in label:
            continue
        if not _is_clean_count(value):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            return parsed
    return None


_CONFIRMED_ENGAGEMENT_KEYS = {
    metric_mapping.FIRST_TIME: "first_time_consumers",
    metric_mapping.BRAND_AWARE: "brand_aware_consumers",
    metric_mapping.WILLING_TO_BUY: "willing_to_purchase_consumers",
}


def _engagement_totals_from_field_pairs(
    pairs: Iterable[tuple[str | None, str | None]],
) -> dict[str, int]:
    """Map custom recap engagement fields onto the four consumer metrics.

    Shared by the campaign-report PDF cover and ``report_service`` so the
    dashboard and bulk-download rollup never drift. Uses the canonical
    ``_consumers_sampled_from_fields`` matcher (LD/Feel Free question phrasing)
    and derives first-time as ``sampled − tried_before`` when a template logs
    prior triers but not an explicit first-time count.
    """
    out = {
        "total_consumer": 0,
        "first_time_consumers": 0,
        "brand_aware_consumers": 0,
        "willing_to_purchase_consumers": 0,
    }
    demographic_sampled = 0
    all_pairs = list(pairs)
    # Fields staff confirmed are counted by that confirmation; the wording
    # rules below see only the fields nobody has confirmed.
    decided, pair_list = metric_mapping.split_decided(all_pairs)
    for name, value in decided:
        key = _CONFIRMED_ENGAGEMENT_KEYS.get(name.metric)
        if key is None:
            continue
        parsed = _parse_recap_int(value) if _is_clean_count(value) else None
        if parsed is not None:
            out[key] += parsed
    for name, value in pair_list:
        label = (name or "").lower()
        parsed = _parse_recap_int(value)
        if parsed is None:
            continue
        if "consumers sampled" in label:
            out["total_consumer"] += parsed
        elif _SAMPLED_TOTAL_RE.search(label):
            demographic_sampled += parsed
        elif "first time" in label:
            out["first_time_consumers"] += parsed
        elif "knew about" in label:
            out["brand_aware_consumers"] += parsed
        elif "willing to purchase" in label and "not" not in label:
            out["willing_to_purchase_consumers"] += parsed

    consumers_sampled = _consumers_sampled_from_fields(all_pairs)
    if consumers_sampled is not None:
        out["total_consumer"] = consumers_sampled
    elif out["total_consumer"] == 0 and demographic_sampled:
        out["total_consumer"] = demographic_sampled

    if out["first_time_consumers"] == 0:
        tried_before = _tried_before_from_fields(pair_list)
        total = out["total_consumer"]
        if tried_before is not None and total:
            out["first_time_consumers"] = max(0, total - tried_before)

    return out


def _samples_given_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> int | None:
    """Sum of every "samples given/distributed/handed out" field, else
    None. Girl Beer's "Total Samples Given Out" is the canonical case —
    a free-text samples headline on templates that don't use structured
    product-sample rows.

    A field staff confirmed as samples given counts whatever its wording; a
    field confirmed as something else never does."""
    decided, pairs = metric_mapping.split_decided(fields)
    total = 0
    matched = False
    for name, value in decided:
        if name.metric != metric_mapping.SAMPLES_GIVEN:
            continue
        parsed = _parse_recap_int(value) if _is_clean_count(value) else None
        if parsed is not None:
            total += parsed
            matched = True
    for name, value in pairs:
        if not name or not _SAMPLES_GIVEN_RE.search(name):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            total += parsed
            matched = True
    return total if matched else None


def _parse_recap_money(value: str | None) -> float | None:
    """Parse a custom-field value as a money amount (float).

    Like `_parse_recap_int` but keeps the decimal point so "$152.30" and
    "1,234.50" parse to 152.3 / 1234.5. Strips every char that isn't a
    digit, '.', or '-'. Returns None when nothing numeric remains (so a
    "Yes"/"No" corporate-card flag yields no fake amount)."""
    if value is None:
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(value))
    if not cleaned or cleaned in ("-", ".", "-.", "."):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _account_spend_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> float | None:
    """Sum of every account/corporate-card SPEND field's money value, else
    None. None (not 0) when the template has no spend field, so the export
    shows a blank cell rather than a misleading $0."""
    total = 0.0
    matched = False
    for name, value in fields:
        if not name or not _ACCOUNT_SPEND_RE.search(name):
            continue
        parsed = _parse_recap_money(value)
        if parsed is not None:
            total += parsed
            matched = True
    return total if matched else None


def _is_dry_demo_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> bool:
    """True when a "Dry demo?" field on the recap is answered yes. A dry demo
    is a shift where no product was tasted, so conversion pairs its
    purchases with People engaged instead of consumers sampled."""
    for name, value in fields:
        if not name or not _DRY_DEMO_FIELD_RE.search(name):
            continue
        if (value or "").strip().lower() in _YES_VALUES:
            return True
    return False


def _people_engaged_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> int | None:
    """Value of the first "People engaged" field, else None. Separate from
    consumers sampled: on a dry demo nobody tasted, but the BA still talked
    with people."""
    for name, value in fields:
        if not name or not _PEOPLE_ENGAGED_RE.search(name):
            continue
        parsed = _parse_recap_int(value)
        if parsed is not None:
            return parsed
    return None


def _ba_name_from_fields(
    fields: Iterable[tuple[str | None, str | None]],
) -> str | None:
    """First non-empty value of a custom field that names the BA, else None.
    The export's last-resort BA attribution when neither a linked Spark
    ambassador nor a typed external_ba_name is present."""
    for name, value in fields:
        if not name or not _BA_NAME_FIELD_RE.search(name):
            continue
        text = (value or "").strip()
        if text:
            return text
    return None


# Money / paperwork photo buckets: never the picture of the activation.
# Mirrors NOT_A_FIELD_PHOTO_RE in the web client (src/utils/fieldPhoto.ts).
_PAPERWORK_CATEGORY_RE = re.compile(
    r"receipt|spend|expense|invoice|mileage|odometer|paperwork|signature",
    re.IGNORECASE,
)


def _feature_rank_sql(info):
    """The photo rank for the query optimizer (``CustomRecapFile.lead_last``)."""
    from recaps.photo_rank import feature_rank_case

    return feature_rank_case()


def _is_paperwork_file(f) -> bool:
    """True when a recap file sits in a receipts/paperwork bucket.

    Reads only an ALREADY-LOADED category (the list prefetch select_relates
    it). Never triggers a query: this runs inside async resolvers, where a
    lazy FK load would raise, and an unknown category is treated as a normal
    photo."""
    state = getattr(f, "_state", None)
    cache = getattr(state, "fields_cache", None) or {}
    category = cache.get("file_recap_category")
    if category is None:
        category = f.__dict__.get("file_recap_category")
    name = getattr(category, "name", None) if category is not None else None
    return bool(name and _PAPERWORK_CATEGORY_RE.search(name))


def _is_image_url(url: str | None) -> bool:
    """True when the resolved URL ends in a browser-renderable image
    extension (jpg/jpeg/png/webp/gif). Mirrors the frontend isImage."""
    return bool(url and _IMAGE_URL_RE.search(url))


# Exact image extensions used by the list-card photo prefetch and photo counts.
_VISIBLE_PHOTO_EXTENSIONS: tuple[str, ...] = (
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".heic",
    ".heif",
)

# Categories hidden from client/external photo counts: paperwork/receipts
# plus explicit internal/staff-only buckets.
_CLIENT_HIDDEN_PHOTO_CATEGORY_RE = re.compile(
    rf"{_PAPERWORK_CATEGORY_RE.pattern}|internal|staff[\s_-]*only",
    re.IGNORECASE,
)


def visible_photo_file_q(
    field_name: str, *, exclude_paperwork: bool = False
) -> Q:
    """ORM predicate matching visible image files on RecapFile/CustomRecapFile.

    When ``exclude_paperwork`` is True (client/external viewers), excludes
    receipt, expense/spend, invoice, mileage, paperwork, signature, and
    internal/staff-only categories while keeping uncategorized photos.
    """
    img_q = Q()
    for ext in _VISIBLE_PHOTO_EXTENSIONS:
        img_q |= Q(**{f"{field_name}__iendswith": ext})
    if exclude_paperwork:
        img_q &= Q(file_recap_category__isnull=True) | ~Q(
            file_recap_category__name__iregex=_CLIENT_HIDDEN_PHOTO_CATEGORY_RE.pattern
        )
    return img_q


def _is_visible_photo_path(raw) -> bool:
    if not raw:
        return False
    path = getattr(raw, "name", None) or str(raw)
    if not path:
        return False
    clean = path.split("?", 1)[0].split("#", 1)[0].strip().lower()
    return clean.endswith(_VISIBLE_PHOTO_EXTENSIONS)


def _is_client_hidden_photo_file(f) -> bool:
    """True when a recap file sits in a receipt/paperwork/internal-only bucket."""
    state = getattr(f, "_state", None)
    cache = getattr(state, "fields_cache", None) or {}
    category = cache.get("file_recap_category")
    if category is None:
        category = getattr(f, "__dict__", {}).get("file_recap_category")
    name = getattr(category, "name", None) if category is not None else None
    return bool(name and _CLIENT_HIDDEN_PHOTO_CATEGORY_RE.search(name))


def _category_is_loaded(f) -> bool:
    if getattr(f, "file_recap_category_id", None) is None:
        return True
    state = getattr(f, "_state", None)
    cache = getattr(state, "fields_cache", None) or {}
    return (
        "file_recap_category" in cache
        or "file_recap_category" in getattr(f, "__dict__", {})
    )


def _count_visible_photos(
    files: Iterable,
    *,
    path_attr: str,
    exclude_paperwork: bool,
) -> int:
    count = 0
    for f in files:
        raw = getattr(f, "__dict__", {}).get(path_attr)
        if raw is None:
            raw = getattr(f, path_attr, None)
        if not _is_visible_photo_path(raw):
            continue
        if exclude_paperwork and _is_client_hidden_photo_file(f):
            continue
        count += 1
    return count


async def _request_confirmed_metrics(info) -> dict:
    """Staff-confirmed field metrics, loaded once per GraphQL request.

    The recap list resolves soldUnits / consumersSampled per row; each row
    awaits the same task, so the whole page costs one small query however
    many recaps it lists.
    """
    import asyncio

    holder = getattr(getattr(info, "context", None), "request", None)
    task = getattr(holder, "_spark_confirmed_metrics", None) if holder else None
    if task is None:
        task = asyncio.ensure_future(
            sync_to_async(metric_mapping.confirmed_metrics, thread_sensitive=True)()
        )
        if holder is not None:
            try:
                holder._spark_confirmed_metrics = task
            except Exception:
                logger.debug(
                    "Failed caching _spark_confirmed_metrics task on holder",
                    exc_info=True,
                )
    try:
        return await task
    except Exception:
        # The mapping could not be read: every field stays on its wording.
        return {}


def _prefetched(instance, attr_name: str):
    """Return the prefetched related objects for ``attr_name`` as a list
    when they were prefetched on ``instance``, else None.

    Reading ``_prefetched_objects_cache`` is pure in-memory (no DB I/O), so
    a resolver can use it synchronously inside the async request loop with
    no ``sync_to_async`` thread hop and without tripping Django's async
    guard. The recaps LIST serializes up to ~2000 rows; per-row thread hops
    (custom aggregates) or, worse, per-row ORM queries (legacy hero_file /
    recap_files_count went through ``RecapFile.objects.filter(recap=self)``,
    bypassing the prefetch → an N+1) cost 45-71s per page load. The list
    resolvers already prefetch these relations, so the cache is populated;
    the sync_to_async path below is only the non-prefetched fallback (e.g.
    a single-object fetch that didn't prefetch)."""
    cache = getattr(instance, "_prefetched_objects_cache", None)
    if cache and attr_name in cache:
        return list(cache[attr_name])
    return None


async def _resolve_recap_type(instance) -> str:
    """List rows carry the SQL ``_recap_type`` annotation; else classify."""
    annotated = getattr(instance, "_recap_type", None)
    if annotated:
        return str(annotated)
    return await sync_to_async(recap_type_key, thread_sensitive=True)(instance)


@strawberry.type
class CoActivationInfo:
    key: str
    is_primary: bool
    brand_names: List[str]


def _fk_chain_loaded(obj, *attrs: str) -> bool:
    """True when every FK hop in ``attrs`` is already cached in ``_state.fields_cache``."""
    cur = obj
    for attr in attrs:
        if cur is None:
            return True
        state = getattr(cur, "_state", None)
        fc = getattr(state, "fields_cache", None) if state is not None else None
        if not isinstance(fc, dict) or attr not in fc:
            return False
        cur = fc[attr]
    return True


def _co_activation_info(recap) -> CoActivationInfo | None:
    key = getattr(recap, "co_activation_key", None)
    if not key:
        return None
    others = (
        models.CustomRecap.objects.filter(co_activation_key=key)
        .exclude(id=recap.id)
        .select_related("tenant")
        .order_by("id")
    )
    names: list[str] = []
    for row in others:
        name = (row.tenant.name or "").strip() if row.tenant_id else ""
        if name and name not in names:
            names.append(name)
    return CoActivationInfo(
        key=str(key),
        is_primary=recap.co_activation_parent_id is None,
        brand_names=names,
    )


async def _batch_load_co_activations(
    keys: list[tuple[str, int, bool]],
) -> list[CoActivationInfo | None]:
    """Batch-load co-activation sibling brand names across a page of custom recaps."""
    unique_keys = list({k for k, _rid, _is_primary in keys if k})
    if not unique_keys:
        return [None] * len(keys)

    def _load() -> list[CoActivationInfo | None]:
        rows_by_key: dict[str, list[tuple[int, str]]] = {}
        for row_id, co_key, tenant_name in (
            models.CustomRecap.objects.filter(co_activation_key__in=unique_keys)
            .order_by("id")
            .values_list("id", "co_activation_key", "tenant__name")
        ):
            name = (tenant_name or "").strip()
            rows_by_key.setdefault(str(co_key), []).append((int(row_id), name))

        out: list[CoActivationInfo | None] = []
        for co_key, recap_id, is_primary in keys:
            if not co_key:
                out.append(None)
                continue
            names: list[str] = []
            for other_id, name in rows_by_key.get(co_key, ()):
                if other_id == recap_id or not name or name in names:
                    continue
                names.append(name)
            out.append(
                CoActivationInfo(
                    key=co_key,
                    is_primary=is_primary,
                    brand_names=names,
                )
            )
        return out

    return await sync_to_async(_load, thread_sensitive=True)()


@strawberry.type
class RecapMetricEditType:
    id: strawberry.ID
    batch: str
    field_key: str
    field_label: str
    old_value: str | None
    new_value: str | None
    reason: str
    edited_by_name: str | None
    edited_at: str


@strawberry.type
class RetailerProposalType:
    """Spark's suggested retailer for an event that has none. Staff only."""

    id: strawberry.ID
    name: str
    confidence: str
    source: str
    source_label: str
    reason: str
    is_new_retailer: bool


async def _request_is_admin(info: strawberry.Info) -> bool:
    """Resolve and cache admin status once per GraphQL request + user.

    Shares one in-flight asyncio Task per (event loop, user) on ``request`` so
    concurrent field resolvers across N recap rows resolve admin access once
    and wake up in the same event-loop tick (enabling DataLoader batching).
    """
    request = getattr(getattr(info, "context", None), "request", None)
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False

    cache_key = (
        getattr(user, "pk", None),
        (getattr(user, "email", "") or "").strip().lower(),
    )
    if request is not None:
        result_cache = getattr(request, "_spark_recap_is_admin_cache", None)
        if isinstance(result_cache, dict) and cache_key in result_cache:
            return bool(result_cache[cache_key])

    async def _compute() -> bool:
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        return bool(_is_admin_access(role_slug, is_staff, is_super, email))

    if request is None:
        return await _compute()

    loop = asyncio.get_running_loop()
    task_key = (id(loop), cache_key)
    task_cache = getattr(request, "_spark_recap_is_admin_tasks", None)
    if not isinstance(task_cache, dict):
        task_cache = {}
        try:
            setattr(request, "_spark_recap_is_admin_tasks", task_cache)
        except Exception:
            return await _compute()

    task = task_cache.get(task_key)
    if task is None or task.done():
        task = asyncio.ensure_future(_compute())
        task_cache[task_key] = task

    try:
        is_admin = await task
    finally:
        if task_cache.get(task_key) is task:
            task_cache.pop(task_key, None)

    result_cache = getattr(request, "_spark_recap_is_admin_cache", None)
    if not isinstance(result_cache, dict):
        result_cache = {}
        try:
            setattr(request, "_spark_recap_is_admin_cache", result_cache)
        except Exception:
            result_cache = None
    if isinstance(result_cache, dict):
        result_cache[cache_key] = is_admin
    return is_admin


def _get_request_dataloader(
    info: strawberry.Info, attr_name: str, load_fn
) -> DataLoader | None:
    """Return a request-scoped Strawberry DataLoader bound to the running loop."""
    request = getattr(getattr(info, "context", None), "request", None)
    if request is None:
        return None
    loop = asyncio.get_running_loop()
    cached = getattr(request, attr_name, None)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] is loop:
        return cached[1]
    loader = DataLoader(load_fn=load_fn, loop=loop)
    try:
        setattr(request, attr_name, (loop, loader))
    except Exception:
        return None
    return loader


async def _load_store_names(tenant_ids: list[int]) -> list[dict[str, str]]:
    def _load() -> list[dict[str, str]]:
        return [accepted_alias_map(t) for t in tenant_ids]

    return await sync_to_async(_load, thread_sensitive=True)()


async def _shown_store_name(
    info: strawberry.Info, recap, name: str | None
) -> str | None:
    """A recap's store as the brand's reports name it. The brand's names are
    read once per request, however many recaps are listed."""
    if not name:
        return None
    tenant_id = await _recap_tenant_id(recap)
    if not tenant_id:
        return name
    loader = _get_request_dataloader(info, "_spark_store_names_loader", _load_store_names)
    names = (
        await loader.load(tenant_id)
        if loader is not None
        else (await _load_store_names([tenant_id]))[0]
    )
    return clean_store_display_name(name, names) or name


async def _recap_tenant_id(recap) -> int | None:
    """``tenant_id`` of a recap, or of its event; loads neither when they
    are already in memory."""
    event = getattr(getattr(recap, "_state", None), "fields_cache", {}).get("event")
    for row in (recap, event):
        loaded = getattr(row, "__dict__", {}).get("tenant_id")
        if loaded:
            return int(loaded)

    def _get() -> int | None:
        return getattr(recap, "tenant_id", None) or getattr(
            getattr(recap, "event", None), "tenant_id", None
        )

    return await sync_to_async(_get)()


async def _batch_load_retailer_proposals(
    event_ids: list[int],
) -> list[RetailerProposalType | None]:
    """Batch-load pending retailer proposals for a page of events (<=2 queries)."""
    unique_ids = list({eid for eid in event_ids if eid})
    if not unique_ids:
        return [None] * len(event_ids)

    def _load() -> list[RetailerProposalType | None]:
        from events.models import Event

        from .retailer_proposals import SOURCE_LABELS, event_has_retailer

        proposals_by_event_id: dict[int, models.RetailerProposal] = {}
        for row in (
            models.RetailerProposal.objects.filter(
                event_id__in=unique_ids,
                status=models.RetailerProposal.STATUS_PENDING,
            ).order_by("id")
        ):
            proposals_by_event_id.setdefault(row.event_id, row)

        if not proposals_by_event_id:
            return [None] * len(event_ids)

        events_by_id = {
            ev.id: ev
            for ev in Event.objects.select_related("request").filter(
                id__in=list(proposals_by_event_id.keys())
            )
        }

        out: list[RetailerProposalType | None] = []
        for eid in event_ids:
            row = proposals_by_event_id.get(eid)
            if row is None:
                out.append(None)
                continue
            event = events_by_id.get(eid)
            if event is None or event_has_retailer(event):
                out.append(None)
                continue
            out.append(
                RetailerProposalType(
                    id=strawberry.ID(str(row.uuid)),
                    name=row.proposed_name,
                    confidence=row.confidence,
                    source=row.source,
                    source_label=SOURCE_LABELS.get(row.source, row.source),
                    reason=row.reason,
                    is_new_retailer=row.retailer_id is None,
                )
            )
        return out

    return await sync_to_async(_load, thread_sensitive=True)()


async def _retailer_proposal_for_admin(
    info: strawberry.Info, event_id: int | None
) -> RetailerProposalType | None:
    """The pending suggestion for this event; None for clients, BAs and
    anonymous share views, and once the event has a retailer."""
    if not event_id:
        return None
    if not await _request_is_admin(info):
        return None

    try:
        key = int(event_id)
    except (TypeError, ValueError):
        return None

    loader = _get_request_dataloader(
        info, "_spark_retailer_proposal_loader", _batch_load_retailer_proposals
    )
    if loader is not None:
        return await loader.load(key)
    return (await _batch_load_retailer_proposals([key]))[0]


def _serialize_metric_edit(row) -> RecapMetricEditType:
    editor = row.edited_by
    name = None
    if editor is not None:
        name = (
            f"{editor.first_name or ''} {editor.last_name or ''}".strip()
            or editor.email
        )
    return RecapMetricEditType(
        id=strawberry.ID(str(row.id)),
        batch=str(row.batch),
        field_key=row.field_key,
        field_label=row.field_label,
        old_value=row.old_value,
        new_value=row.new_value,
        reason=row.reason,
        edited_by_name=name,
        edited_at=row.edited_at.isoformat(),
    )


async def _batch_load_metric_edits(
    keys: list[tuple[str, int]],
) -> list[list[RecapMetricEditType]]:
    """Batch-load RecapMetricEdit rows by ('recap_id', pk) / ('custom_recap_id', pk)."""
    recap_ids = sorted({pk for field_name, pk in keys if field_name == "recap_id"})
    custom_recap_ids = sorted(
        {pk for field_name, pk in keys if field_name == "custom_recap_id"}
    )
    if not recap_ids and not custom_recap_ids:
        return [[] for _ in keys]

    def _load() -> list[list[RecapMetricEditType]]:
        grouped: dict[tuple[str, int], list[RecapMetricEditType]] = {}
        if recap_ids:
            for row in models.RecapMetricEdit.objects.filter(
                recap_id__in=recap_ids
            ).select_related("edited_by"):
                grouped.setdefault(("recap_id", row.recap_id), []).append(
                    _serialize_metric_edit(row)
                )
        if custom_recap_ids:
            for row in models.RecapMetricEdit.objects.filter(
                custom_recap_id__in=custom_recap_ids
            ).select_related("edited_by"):
                grouped.setdefault(
                    ("custom_recap_id", row.custom_recap_id), []
                ).append(_serialize_metric_edit(row))
        return [list(grouped.get(k, ())) for k in keys]

    return await sync_to_async(_load, thread_sensitive=True)()


async def _metric_edits_for_admin(
    info: strawberry.Info, **recap_filter
) -> List[RecapMetricEditType]:
    """Staff edit history; empty for clients, BAs and anonymous share views."""
    if not await _request_is_admin(info):
        return []

    if len(recap_filter) == 1:
        ((filter_key, filter_val),) = recap_filter.items()
        if filter_key in ("recap_id", "custom_recap_id"):
            if filter_val is None:
                return []
            try:
                key = (filter_key, int(filter_val))
            except (TypeError, ValueError):
                return []
            loader = _get_request_dataloader(
                info, "_spark_metric_edits_loader", _batch_load_metric_edits
            )
            if loader is not None:
                return await loader.load(key)
            return (await _batch_load_metric_edits([key]))[0]

    def _load() -> List[RecapMetricEditType]:
        return [
            _serialize_metric_edit(row)
            for row in models.RecapMetricEdit.objects.filter(
                **recap_filter
            ).select_related("edited_by")
        ]

    return await sync_to_async(_load, thread_sensitive=True)()


@strawberry.type
class RecapTypeCount:
    key: str
    label: str
    count: int


@strawberry.type
class RecapTypeCounts:
    total: int
    types: List[RecapTypeCount]


@strawberry_django.type(models.RecapFile)
class RecapFile(Node):
    uuid: str
    name: str
    approved: bool
    file_type_id: strawberry.ID
    file_recap_category_id: strawberry.ID | None
    created_at: str
    updated_at: str

    file_type: ambassador_types.FileType
    file_recap_category: FileRecapCategory | None

    # We deliberately use a different Python method name (file_url) and
    # alias it back to the GraphQL field name `file` via the strawberry
    # `name=` arg. A resolver literally named `file` would shadow the
    # Django FileField on the instance and force a fresh per-row DB
    # lookup — fatal for the recaps list which serializes 9.4k file
    # rows per request.
    @strawberry.field(name="file")
    async def file_url(self) -> str | None:
        """Return the public URL for the recap file if one exists.

        Two-step (mirrors CustomRecapFile.url_str):
        1. Fast path — __dict__ when the column is loaded.
        2. Slow path — `refresh_from_db(fields=["file"])` wrapped in
           sync_to_async when the column was deferred. Previously the
           bare getattr fallback raised SynchronousOnlyOperation in
           async Django and silently returned None — the bug that
           produced empty <img src> tags on recap pages even though
           the bucket had every blob.
        """
        field_file = self.__dict__.get("file")
        if field_file is None:
            def _reload():
                self.refresh_from_db(fields=["file"])
                return self.__dict__.get("file")
            try:
                field_file = await sync_to_async(
                    _reload, thread_sensitive=True
                )()
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        blob_name = recap_file_key(blob)
        return public_url(blob_name)

    @strawberry.field(name="displayUrl")
    async def display_url(self) -> str | None:
        """Browser-renderable URL for this file.

        For HEIC uploads we serve the `.jpg` sibling path (conversion is
        scheduled at upload) so the frontend can use a plain <img>.
        Missing siblings 404 and the client falls back to `file`. No GCS
        HEAD — that used to serialize N round-trips on every detail load.
        """
        field_file = self.__dict__.get("file")
        if field_file is None:
            def _reload():
                self.refresh_from_db(fields=["file"])
                return self.__dict__.get("file")
            try:
                field_file = await sync_to_async(
                    _reload, thread_sensitive=True
                )()
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        blob_name = recap_file_key(blob)
        # Rewrite HEIC → .jpg sibling in-process. Do NOT HEAD GCS here:
        # a Liquid Death recap can have dozens of HEICs and those
        # round-trips serialized the whole GraphQL response. Conversion
        # is scheduled at upload; the client falls back to `file`/`url`
        # if the sibling is not ready yet.
        return public_url(display_blob_name(blob_name))


@strawberry.type
class RecapFileDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    recap_file: RecapFile | None = None


@strawberry.type
class RecapExportResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    file_url: str | None = None


@strawberry.type
class RecapFileUrlResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    file_url: str | None = None


@strawberry.type
class MissingRecapAmbassadorInfo:
    """Shape of an assigned BA on a recap-missing event row.

    Surfaced to the /recaps/missing UI so the admin can see who was on
    the shift, then either nudge them via push or file the recap on
    their behalf.
    """

    # AmbassadorEvent.uuid — what the nudge mutation takes.
    ambassador_event_uuid: strawberry.ID
    # Ambassador.uuid — passed to /recap/create?event=…&ambassador=…
    # when admin clicks "File for them".
    ambassador_uuid: strawberry.ID
    name: str
    email: str | None = None
    # Whether the BA accepted the invite (is_approved). Pending invites
    # haven't formally said yes; the admin may want to nudge them
    # differently or skip nudging entirely.
    is_approved: bool
    # ISO timestamp of the last recap nudge for this BA+event
    # (AmbassadorEvent.recap_nudge_sent_at) — cron timely nudge or an
    # admin click on /recaps/missing. Null when never nudged. Powers the
    # "last nudged" chip and the 12h skip on Nudge all overdue.
    last_nudged_at: str | None = None
    # Channel of the last nudge. Today only "push" (Expo). Reserved so
    # SMS/email fallbacks can surface a channel pill without another
    # schema bump.
    last_nudge_channel: str | None = None


@strawberry.type
class SuggestedWalkupAttachType:
    """High-confidence filed walk-up that clears this Missing / DUE row.

    Same match rules as ``link_walkin_recaps_to_requests``: unique
    same-day place match. Staff tap Attach on /recaps/missing to set
    ``request_id`` on the orphan Event; sibling filed-recap logic then
    drops the empty Tracker shell from Recaps due.
    """

    orphan_event_uuid: strawberry.ID
    orphan_event_name: str
    orphan_address: str | None = None
    request_uuid: strawberry.ID
    confidence: str = "safe"


@strawberry.type
class MissingRecapEventType:
    """One row in the /recaps/missing report — an event that's already
    over but doesn't have a recap yet.
    """

    event_uuid: strawberry.ID
    # Human-friendly fallback chain for the row label: event name →
    # retailer name → "(shift)". Lets the UI skip the null-check it'd
    # otherwise scatter across the row template.
    event_name: str
    venue: str | None = None
    address: str | None = None
    state_code: str | None = None
    date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    # Hours since the shift ended (end_time, falling back to start_time).
    # Lets the UI render an "OVERDUE 18h" chip without re-computing
    # local dates from the date/time strings.
    hours_overdue: int | None = None
    # Deep-link target so the row can deep-link to the parent request
    # on the Master Tracker.
    request_uuid: strawberry.ID | None = None
    # All BAs assigned to this shift — admin can nudge any of them.
    assigned_ambassadors: List[MissingRecapAmbassadorInfo] = strawberry.field(
        default_factory=list,
    )
    # When a filed walk-up uniquely matches this row's request, the
    # admin can 1-click attach instead of nudging for a duplicate file.
    suggested_walkup_attach: SuggestedWalkupAttachType | None = None


@strawberry.type
class DismissedMissingRecapType:
    """One dismissed Missing Recaps row: staff said no recap is owed for
    this ambassador on this event (or, with no ambassador, for the event
    as a whole). Listed on the "Dismissed" tab so it can be restored.
    """

    # RecapDismissal.uuid — what restoreMissingRecaps takes.
    dismissal_uuid: strawberry.ID
    event_uuid: strawberry.ID
    event_name: str
    address: str | None = None
    state_code: str | None = None
    date: str | None = None
    end_time: str | None = None
    # Null when the whole event was dismissed (a shift with nobody on it).
    ambassador_uuid: strawberry.ID | None = None
    ambassador_name: str | None = None
    ambassador_email: str | None = None
    reason: str
    reason_label: str
    note: str = ""
    dismissed_by_name: str
    dismissed_at: str
    # A recap was filed for the event after all — the dismissal no longer
    # changes anything; shown so staff are not surprised by it.
    recap_filed: bool = False


@strawberry.type
class DismissMissingRecapsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    dismissed_count: int = 0
    # The dismissals now in force for what was asked — handed straight back
    # to restoreMissingRecaps by the "Undo" on the toast.
    dismissal_uuids: List[strawberry.ID] = strawberry.field(default_factory=list)


@strawberry.type
class RestoreMissingRecapsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    restored_count: int = 0


@strawberry.type
class NudgeRecapResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    # Number of devices the push hit (Expo "ok" tickets). 0 means the
    # BA has no registered devices — UI surfaces a clearer hint than
    # a generic "failed".
    devices_notified: int | None = None
    # ISO timestamp stamped on AmbassadorEvent.recap_nudge_sent_at after
    # a successful nudge attempt (same field the hourly cron uses).
    last_nudged_at: str | None = None
    last_nudge_channel: str | None = None


@strawberry.type
class AttachWalkupOrphanResponse:
    """Result of 1-click or bulk orphan walk-up → Tracker request attach."""

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    linked_count: int = 0
    orphan_event_uuid: strawberry.ID | None = None
    request_uuid: strawberry.ID | None = None


@strawberry.type
class ExecutiveSummaryRow:
    """One ranked row in the top-stores / top-BAs lists."""

    label: str
    primary_metric: int
    secondary_metric: str | None = None


@strawberry.type
class ExecutiveSummaryType:
    """GraphQL projection of digest.exec_services.ExecutiveSummary.

    Powers the dashboard "Pace" widget — same numbers the weekly
    email surfaces, exposed live so kyle can refresh and see the
    delta without waiting for Monday morning.
    """

    tenant_id: strawberry.ID
    tenant_name: str
    period_label: str
    recap_count: int
    consumer_reach: int
    samples_distributed: int
    top_stores: List[ExecutiveSummaryRow] = strawberry.field(
        default_factory=list,
    )
    top_bas: List[ExecutiveSummaryRow] = strawberry.field(
        default_factory=list,
    )
    # Same delta logic the email template uses. None means no prior
    # period available (e.g. tenant is brand new).
    recap_count_delta: int | None = None
    consumer_reach_delta: int | None = None
    recap_count_delta_chip: str | None = None
    consumer_reach_delta_chip: str | None = None
    # A line for a brand while its latest demos are still being approved.
    note: str | None = None


@strawberry_django.type(models.ConsumerEngagements)
class ConsumerEngagements(Node):
    uuid: str
    total_consumer: int | None
    first_time_consumers: int | None
    brand_aware_consumers: int | None
    willing_to_purchase_consumers: int | None
    not_willing_consumers: int | None
    created_at: str
    updated_at: str


@strawberry_django.type(models.ProductSamples)
class ProductSamples(Node):
    uuid: str
    product: event_types.Product
    quantity: int
    created_at: str
    updated_at: str


@strawberry_django.type(models.TypeOfGood)
class TypeOfGood(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry_django.type(models.FileRecapCategory)
class FileRecapCategory(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry_django.type(models.SalesPerformance)
class SalesPerformance(Node):
    uuid: str
    product: event_types.Product
    type_of_good: TypeOfGood
    price: float
    created_at: str
    updated_at: str


@strawberry_django.type(models.ConsumerFeedback)
class ConsumerFeedback(Node):
    uuid: str
    demographics: str | None
    feedback: str | None
    quotes: str | None
    positive_stories: str | None
    reasons_to_decline: str | None
    created_at: str
    updated_at: str


@strawberry_django.type(models.AccountFeedback)
class AccountFeedback(Node):
    uuid: str
    do_differently_feedback: str | None
    feedback: str | None
    corpo_card: str | None
    was_corpo_card_used: bool
    created_at: str
    updated_at: str


@strawberry_django.type(models.Recap)
class Recap(Node):
    uuid: str
    name: str
    approved: bool
    approved_at: str | None
    shared_at: str | None
    archived_at: str | None
    archive_reason: str
    client_signoff_status: str
    client_signoff_comment: str
    client_signoff_at: str | None
    filling_for_ambassador: bool
    event: event_types.Event
    event_id: strawberry.ID
    ambassador: ambassador_types.Ambassador | None
    external_ba_name: str | None = strawberry_django.field(
        only=["external_ba_name", "ambassador_id"], extensions=[_ba_typed_name]
    )
    job_id: strawberry.ID | None
    job: job_types.Job | None
    retailer_id: strawberry.ID | None
    retailer: event_types.Retailer | None
    location_id: strawberry.ID | None
    location: event_types.Location | None
    state_id: strawberry.ID | None
    state: event_types.State | None
    approved_by: tenant_types.SparkUserType | None
    archived_by: tenant_types.SparkUserType | None
    created_at: str
    updated_at: str

    total_engagements: int | None
    products_sold: int | None
    total_cans_sold: int | None
    total_packs_sold: int | None
    total_earnings: float | None
    account_spend_amount: float | None
    traffic_description: str | None
    competitive_presence: str | None

    # Relationships
    consumer_engagements: List[ConsumerEngagements]
    product_samples: List[ProductSamples]
    sales_performance: List[SalesPerformance]
    consumer_feedback: List[ConsumerFeedback]
    account_feedback: List[AccountFeedback]

    # NOTE: we use models.RecapFile.objects.filter(recap=self) instead
    # of self.recap_files.all() because defining a method named
    # `recap_files` on a strawberry type shadows the Django reverse-
    # accessor of the same name. Inside the resolver body, `self.recap_files`
    # would resolve to the bound method (not the manager), and `.all()`
    # would silently fail — returning [] for every recap in the API
    # despite the DB having the rows. Going through the model manager
    # directly side-steps the name collision. List resolvers prefetch
    # ``recap_files`` (images only) and annotate ``_recap_files_count``.

    @strawberry.field
    async def client_signoff_resolution_note(self) -> str:
        from recaps.client_signoff import get_signoff_resolution

        res = await sync_to_async(get_signoff_resolution)(self, kind="legacy")
        return (res or {}).get("note") or ""

    @strawberry.field
    async def client_signoff_resolved_at(self) -> str | None:
        from recaps.client_signoff import get_signoff_resolution

        res = await sync_to_async(get_signoff_resolution)(self, kind="legacy")
        return (res or {}).get("at")

    @strawberry.field
    async def client_signoff_resolved_by(self, info: strawberry.Info) -> str:
        from recaps.client_signoff import get_signoff_resolution, shown_resolved_by

        res = await sync_to_async(get_signoff_resolution)(self, kind="legacy")
        name = (res or {}).get("by") or ""
        viewer = await resolve_ba_viewer(info)
        return name if viewer.sees_all else shown_resolved_by(name)

    @strawberry.field
    def submitted_at(self) -> str | None:
        """GraphQL alias for the persisted ``submited_at`` typo column."""
        value = getattr(self, "submited_at", None)
        if value is None:
            return None
        try:
            return value.isoformat()
        except AttributeError:
            return str(value)

    @strawberry.field
    async def metric_edits(self, info: strawberry.Info) -> List[RecapMetricEditType]:
        """Staff corrections to this recap, newest first (admins only)."""
        return await _metric_edits_for_admin(info, recap_id=self.pk)

    @strawberry.field
    async def recap_file(self) -> RecapFile | None:
        """Return first linked recap file for backward compatibility."""
        cached = _prefetched(self, "recap_files")
        if cached is not None:
            return min(cached, key=lambda f: f.id) if cached else None
        first = await sync_to_async(
            lambda: models.RecapFile.objects.filter(recap=self)
            .order_by("id")
            .first(),
            thread_sensitive=True,
        )()
        return first

    @strawberry.field
    async def recap_file_id(self) -> strawberry.ID | None:
        """Return id for the first linked recap file."""
        cached = _prefetched(self, "recap_files")
        if cached is not None:
            first = min(cached, key=lambda f: f.id) if cached else None
            return strawberry.ID(str(first.id)) if first else None
        first = await sync_to_async(
            lambda: models.RecapFile.objects.filter(recap=self)
            .order_by("id")
            .first(),
            thread_sensitive=True,
        )()
        return strawberry.ID(str(first.id)) if first else None

    @strawberry.field
    async def recap_files(self) -> List[RecapFile]:
        """Return all recap files linked to this recap.

        Prefer the prefetched cache (list + detail querysets already
        prefetch ``recap_files``). A fresh ``RecapFile.objects.filter``
        ignores that prefetch and N+1s the list."""
        cached = _prefetched(self, "recap_files")
        if cached is not None:
            return sorted(cached, key=lambda f: f.id)
        return await sync_to_async(
            lambda: list(
                models.RecapFile.objects.filter(recap=self).order_by("id")
            ),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def recap_files_count(self) -> int:
        """Count of files linked to this recap. List queryset annotates
        ``_recap_files_count`` (true COUNT, not the image-only prefetch
        length). Fall back to the prefetch cache, then a COUNT query."""
        annotated = getattr(self, "_recap_files_count", None)
        if annotated is not None:
            return int(annotated)
        cached = _prefetched(self, "recap_files")
        if cached is not None:
            return len(cached)
        return await sync_to_async(
            lambda: models.RecapFile.objects.filter(recap=self).count(),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def recap_photos_count(self, info: strawberry.Info) -> int:
        """Count of visible image photos linked to this recap.

        Counts only image files (.jpg/.jpeg/.png/.webp/.gif/.heic/.heif) and,
        for client/external callers, excludes receipt/paperwork/internal-only
        categories. List queryset annotates ``_recap_photos_count`` via a
        correlated scalar Subquery (zero N+1); falls back to prefetched files
        or a direct COUNT query when accessed outside the list resolver.
        """
        annotated = getattr(self, "_recap_photos_count", None)
        if annotated is not None:
            return int(annotated)
        exclude_paperwork = not await _request_is_admin(info)
        cached = _prefetched(self, "recap_files")
        if cached is not None and (
            not exclude_paperwork or all(_category_is_loaded(f) for f in cached)
        ):
            return _count_visible_photos(
                cached, path_attr="file", exclude_paperwork=exclude_paperwork
            )
        return await sync_to_async(
            lambda: models.RecapFile.objects.filter(
                visible_photo_file_q("file", exclude_paperwork=exclude_paperwork),
                recap=self,
            ).count(),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def hero_file(self) -> RecapFile | None:
        """First renderable image attached to this recap, if any.

        Used by the /recaps list card to render a single thumbnail
        without round-tripping the full recapFiles array.

        Picking order:
          1. Any JPG/PNG/WEBP/GIF — most browsers render these natively.
          2. Fall back to HEIC/HEIF — the frontend has a libheif
             decoder for these on the detail page, and Safari/iOS
             render them natively. Better to show a real (decoded)
             photo than the empty-diamond placeholder.
          3. Skip PDFs / video / unknown — those can't <img src>.
        """
        WEB_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
        HEIC_EXTS = (".heic", ".heif")
        SKIP_EXTS = (".pdf", ".mp4", ".mov", ".webm", ".doc", ".docx", ".xlsx")

        def _pick(files):
            heic_fallback = None
            for f in files:
                path = (getattr(f, "file", None) or "")
                if not path:
                    continue
                try:
                    path = str(path).lower()
                except Exception:
                    continue
                clean = path.split("?", 1)[0]
                if clean.endswith(SKIP_EXTS):
                    continue
                if clean.endswith(WEB_EXTS):
                    return f
                if clean.endswith(HEIC_EXTS) and heic_fallback is None:
                    heic_fallback = f
            return heic_fallback

        # List path: files are prefetched — pick in-memory (no per-row query).
        cached = _prefetched(self, "recap_files")
        if cached is not None:
            return _pick(sorted(cached, key=lambda f: f.id))
        qs = await sync_to_async(
            lambda: list(
                models.RecapFile.objects.filter(recap=self).order_by("id")
            ),
            thread_sensitive=True,
        )()
        return _pick(qs)

    @strawberry.field(deprecation_reason="Use ambassador instead.")
    def ambassadors(self) -> List[ambassador_types.Ambassador]:
        """Backward-compatible ambassador list wrapper."""
        return [self.ambassador] if self.ambassador else []

    @strawberry.field
    def request_store_managers(self) -> List[event_types.RequestStoreManager]:
        """Return store managers associated with the recap's request."""
        if not self.event or not self.event.request:
            return []
        return list(self.event.request.requests_stores_manager.all())

    @strawberry.field
    def share_token(self) -> str:
        """Signed public-share token for this recap. The web client
        prefixes it onto ``/r/<token>``; the token IS the auth for
        ``GET /api/public/recap/<token>``."""
        from recaps.recap_tokens import make_recap_token

        return make_recap_token("legacy", int(self.id))

    # Flat list-card labels so RecapsQuery does not nest
    # event → retailer → request. Same walk as CustomRecap.
    @strawberry.field
    async def event_date(self) -> str | None:
        if not getattr(self, "event_id", None):
            return None

        @sync_to_async
        def _get():
            d = _resolve_event_date(getattr(self, "event", None))
            return d.isoformat() if d else None

        return await _get()

    @strawberry.field
    async def retailer_proposal(self, info: strawberry.Info) -> RetailerProposalType | None:
        """Spark's suggested retailer when this recap's event has none."""
        return await _retailer_proposal_for_admin(info, getattr(self, "event_id", None))

    @strawberry.field
    async def event_retailer(self, info: strawberry.Info) -> str | None:
        if not getattr(self, "event_id", None):
            return None

        @sync_to_async
        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                rec_ret = getattr(self, "retailer", None)
                return (getattr(rec_ret, "name", None) or "").strip() or None
            retailer = getattr(ev, "retailer", None)
            name = (getattr(retailer, "name", None) or "").strip() if retailer else ""
            if name:
                return name
            req = getattr(ev, "request", None)
            if req is not None:
                req_retailer = getattr(req, "retailer", None)
                req_name = (
                    (getattr(req_retailer, "name", None) or "").strip()
                    if req_retailer
                    else ""
                )
                if req_name:
                    return req_name
                fallback = (getattr(req, "retailer_name", None) or "").strip()
                if fallback:
                    return fallback
            rec_ret = getattr(self, "retailer", None)
            return (getattr(rec_ret, "name", None) or "").strip() or None

        return await _shown_store_name(info, self, await _get())

    @strawberry.field
    async def event_state(self) -> str | None:
        """2-letter code when we have a State FK; else a name or address."""
        if not getattr(self, "event_id", None):
            return None

        @sync_to_async
        def _get():
            ev = getattr(self, "event", None)
            retailer = getattr(ev, "retailer", None) if ev else None
            r_loc = getattr(retailer, "location", None) if retailer else None
            candidates = (
                getattr(ev, "state", None) if ev else None,
                getattr(r_loc, "state", None) if r_loc else None,
                getattr(self, "state", None),
            )
            for st in candidates:
                code = (getattr(st, "code", None) or "").strip() if st else ""
                if code:
                    return code
                name = (getattr(st, "name", None) or "").strip() if st else ""
                if name:
                    return name
            addr = (getattr(ev, "address", None) or "").strip() if ev else ""
            return addr or None

        return await _get()

    @strawberry.field
    async def request_uuid(self) -> str | None:
        if not getattr(self, "event_id", None):
            return None

        @sync_to_async
        def _get():
            ev = getattr(self, "event", None)
            req = getattr(ev, "request", None) if ev else None
            uid = getattr(req, "uuid", None) if req else None
            return str(uid) if uid else None

        return await _get()

    @strawberry.field
    async def recap_type(self) -> str:
        """retail / onprem / event / guerilla / seeding (``recaps.recap_types``)."""
        return await _resolve_recap_type(self)

    @strawberry.field
    async def request_type_name(self) -> str | None:
        if not getattr(self, "event_id", None):
            return None

        @sync_to_async
        def _get():
            ev = getattr(self, "event", None)
            req = getattr(ev, "request", None) if ev else None
            rtype = getattr(req, "request_type", None) if req else None
            name = (getattr(rtype, "name", None) or "").strip() if rtype else ""
            return name or None

        return await _get()


@strawberry.type
class RecapDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    recap: Recap | None = None


@strawberry.type
class BulkRecapsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    updated_count: int = 0
    skipped_count: int = 0


@strawberry.type
class ShareRecapByEmailResponse:
    """Result of emailing the public recap link from the Share modal."""

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    share_url: str | None = None
    sent_count: int = 0


@strawberry.type
class ShareRecapsByEmailResponse:
    """Result of the bulk Share / Email action on the Recaps list.

    `sent_count` is recipients emailed (one digest email each);
    `shared_count` is how many of the requested recaps were actually
    included + stamped shared — the two differ when some selected ids
    fail the per-recap gate (cross-tenant, unapproved-for-client).
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    sent_count: int = 0
    shared_count: int = 0


@strawberry.type
class DeleteRecapResponse:
    """Result of deleting a legacy Recap.

    Returns the deleted recap's uuid so the client can drop the row
    from Relay's store / the recaps list without a full refetch.
    Mirrors events.types.DeleteRequestResponse.
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    deleted_recap_uuid: str | None = None


@strawberry_django.type(models.CustomRecap)
class CustomRecap(Node):
    uuid: str
    name: str
    submitted_at: str | None
    total_engagements: int | None
    filling_for_ambassador: bool
    late: bool
    incomplete: bool
    approved: bool
    approved_at: str | None
    shared_at: str | None
    archived_at: str | None
    archive_reason: str
    client_signoff_status: str
    client_signoff_comment: str
    client_signoff_at: str | None
    used_corpo_card: bool
    # Non-empty when the submit-time guard flagged implausible parsed KPIs
    # (conversion >100%, absurd counts). Surfaced so admins see a warning.
    data_quality_flags: str = strawberry_django.field(
        only=["data_quality_flags", "ambassador_id"],
        extensions=[BaPrivate("", owner="ambassador_id")],
    )
    timezone_id: strawberry.ID | None

    event_id: strawberry.ID
    event: event_types.Event
    ambassador_id: strawberry.ID | None
    ambassador: ambassador_types.Ambassador | None
    external_ba_name: str | None = strawberry_django.field(
        only=["external_ba_name", "ambassador_id"], extensions=[_ba_typed_name]
    )
    is_third_party: bool
    exclude_from_aggregates: bool
    source_label: str
    typed_store_name: str
    typed_store_address: str
    store_mapping_status: str
    store_suggestions: JSON
    job_id: strawberry.ID | None
    job: job_types.Job | None
    retailer_id: strawberry.ID | None
    retailer: event_types.Retailer | None
    location_id: strawberry.ID | None
    location: event_types.Location | None
    state_id: strawberry.ID | None
    state: event_types.State | None
    custom_recap_template_id: strawberry.ID
    custom_recap_template: "CustomRecapTemplate"
    approved_by: tenant_types.SparkUserType | None
    archived_by: tenant_types.SparkUserType | None
    created_at: str
    updated_at: str
    custom_recap_product_sample: List["CustomRecapProductSample"]
    custom_recap_sale_performance: List["CustomRecapSalePerformance"]
    custom_recap_files: List["CustomRecapFile"]

    @strawberry.field
    async def client_signoff_resolution_note(self) -> str:
        from recaps.client_signoff import get_signoff_resolution

        res = await sync_to_async(get_signoff_resolution)(self, kind="custom")
        return (res or {}).get("note") or ""

    @strawberry.field
    async def client_signoff_resolved_at(self) -> str | None:
        from recaps.client_signoff import get_signoff_resolution

        res = await sync_to_async(get_signoff_resolution)(self, kind="custom")
        return (res or {}).get("at")

    @strawberry.field
    async def client_signoff_resolved_by(self, info: strawberry.Info) -> str:
        from recaps.client_signoff import get_signoff_resolution, shown_resolved_by

        res = await sync_to_async(get_signoff_resolution)(self, kind="custom")
        name = (res or {}).get("by") or ""
        viewer = await resolve_ba_viewer(info)
        return name if viewer.sees_all else shown_resolved_by(name)

    @strawberry.field
    async def custom_field(self, info: strawberry.Info) -> List["CustomField"]:
        """
        Return template fields enriched with the value submitted in this custom recap.
        Value source: CustomFieldValue table.

        Reads directly from ``_prefetched_objects_cache`` when populated so
        list queries do not issue fresh per-row manager queries, and shallow-
        copies each ``CustomField`` before attaching per-recap values so
        sibling recaps sharing a prefetched template never overwrite each other.
        """
        as_typed = await _reads_ba_names(self, await resolve_ba_viewer(info))

        def _enrich(values, template_fields) -> list["CustomField"]:
            value_by_field_id = {
                item.custom_field_id: item for item in values
            }
            fields: list[CustomField] = []
            for raw_field in template_fields:
                custom_field = (
                    copy.copy(raw_field)
                    if hasattr(raw_field, "_state")
                    else raw_field
                )
                custom_field_value = value_by_field_id.get(custom_field.id)
                answer = custom_field_value.value if custom_field_value else None
                if not as_typed:
                    answer = _shared_answer(custom_field.name, answer)
                setattr(custom_field, "_custom_recap_value", answer)
                setattr(
                    custom_field,
                    "_custom_field_value_id",
                    custom_field_value.id if custom_field_value else None,
                )
                fields.append(custom_field)
            return fields

        cached_values = _prefetched(self, "custom_field_value")
        state = getattr(self, "_state", None)
        fields_cache = getattr(state, "fields_cache", None) or {}
        template = fields_cache.get("custom_recap_template")
        if template is None and not hasattr(self, "_state"):
            template = getattr(self, "custom_recap_template", None)
        cached_fields = (
            _prefetched(template, "custom_field") if template is not None else None
        )
        if cached_values is not None and cached_fields is not None:
            return _enrich(cached_values, cached_fields)

        def _load_fallback() -> list["CustomField"]:
            vals = (
                cached_values
                if cached_values is not None
                else list(self.custom_field_value.all())
            )
            tpl = (
                template
                if template is not None
                else getattr(self, "custom_recap_template", None)
            )
            if tpl is None:
                return []
            tpl_fields = (
                cached_fields
                if cached_fields is not None
                else _prefetched(tpl, "custom_field")
            )
            if tpl_fields is None:
                tpl_fields = list(tpl.custom_field.all())
            return _enrich(vals, tpl_fields)

        return await sync_to_async(_load_fallback, thread_sensitive=True)()

    @strawberry.field
    async def metric_edits(self, info: strawberry.Info) -> List[RecapMetricEditType]:
        """Staff corrections to this recap, newest first (admins only)."""
        return await _metric_edits_for_admin(info, custom_recap_id=self.pk)

    @strawberry.field(
        description=(
            "Set when this recap is one brand's slice of a multi-brand "
            "activation. Names only — never another brand's numbers."
        )
    )
    async def co_activation(self, info: strawberry.Info) -> CoActivationInfo | None:
        key = getattr(self, "co_activation_key", None)
        if not key:
            return None
        load_key = (
            str(key),
            int(self.id),
            getattr(self, "co_activation_parent_id", None) is None,
        )
        loader = _get_request_dataloader(
            info, "_spark_co_activation_loader", _batch_load_co_activations
        )
        if loader is not None:
            return await loader.load(load_key)
        return await sync_to_async(_co_activation_info)(self)

    # ---- Lightweight list-card aggregates -----------------------------
    #
    # The web recaps LIST renders small cards. It used to over-fetch the
    # whole customField array + the full customRecapFiles array per row
    # (thousands of rows for big tenants) just to derive a few numbers
    # client-side. These resolvers move those derivations server-side as
    # scalars so the list query can drop those arrays.
    #
    # No N+1: the list resolver (`custom_recaps` in recaps/queries.py)
    # builds its queryset via CustomRecapQueriesService.get_queryset(),
    # which explicitly prefetch_related()s `custom_field_value` (with its
    # `custom_field`) and `custom_recap_files`. The connection is then
    # materialized by utils.graphql.relay.connection_from_queryset_async,
    # a hand-rolled builder that runs the queryset through plain Django
    # ORM (count()/list()) — it does NOT route through the strawberry-
    # django optimizer, so those prefetches survive even when the GraphQL
    # query no longer SELECTs the arrays. Each resolver therefore reads
    # straight from the prefetch cache (`.all()` on the reverse manager),
    # issuing zero per-row queries. The `.all()` access is wrapped in
    # sync_to_async only because Strawberry runs resolvers in the
    # request's async loop; on a populated prefetch cache it does no I/O.

    @strawberry.field
    async def sold_units(self, info: strawberry.Info) -> int | None:
        """SOLD = sum of every cans/packs custom field's integer value.

        Replicates the frontend's customSoldUnits: match field NAMEs on
        /\\b(cans?|packs?)\\b/i, parse each value (strip non [0-9-], then
        parseInt). None when the template has no such field (so non-unit
        templates render "—", not a misleading 0).

        A field staff confirmed as units sold counts whatever it is called
        (:mod:`recaps.metric_mapping`)."""
        confirmed = await _request_confirmed_metrics(info)

        def _compute(values):
            return _sold_units_from_fields(
                metric_mapping.tagged_pairs(values, confirmed)
            )

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def consumers_sampled(self, info: strawberry.Info) -> int | None:
        """Value of the FIRST 'consumers sampled' custom field, else None.

        Replicates the frontend's customConsumersSampled: first field NAME
        matching /consumers?\\s+sampled/i, value parsed the same way.

        A field staff confirmed as consumers sampled wins over the wording
        match (:mod:`recaps.metric_mapping`)."""
        confirmed = await _request_confirmed_metrics(info)

        def _compute(values):
            return _consumers_sampled_from_fields(
                metric_mapping.tagged_pairs(values, confirmed)
            )

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def is_dry_demo(self) -> bool:
        """True when the BA answered "Dry demo?" = Yes (no product tasted).
        Conversion then uses People engaged as this recap's base."""

        def _compute(values):
            pairs = [
                (getattr(v.custom_field, "name", None), v.value)
                for v in values
            ]
            return _is_dry_demo_from_fields(pairs)

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def people_engaged(self) -> int | None:
        """Value of the "People engaged" custom field, else None."""

        def _compute(values):
            pairs = [
                (getattr(v.custom_field, "name", None), v.value)
                for v in values
            ]
            return _people_engaged_from_fields(pairs)

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def account_spend(self) -> float | None:
        """Account / corporate-card SPEND logged on this recap, as a number
        for the export's "Account Spend" column. Sum of every custom field
        whose NAME matches account-spend phrasing and whose value parses as
        money. None (blank cell) when the template has no spend field."""

        def _compute(values):
            pairs = [
                (getattr(v.custom_field, "name", None), v.value)
                for v in values
            ]
            return _account_spend_from_fields(pairs)

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def ba_display_name(self, info: strawberry.Info) -> str | None:
        """BA name for the export when no Spark ambassador is linked. The
        linked ambassador (when present) is preferred client-side via the
        `ambassador` edge; this scalar covers external / imported recaps:
        the typed external_ba_name first, else a custom field that names the
        BA. None when nothing identifies the BA. Reads only the loaded
        column + the already-prefetched field values — no per-row I/O, so no
        ambassador N+1. "First L." for anyone but staff and the BA."""
        as_typed = await _reads_ba_names(self, await resolve_ba_viewer(info))

        def _shown(name: str | None) -> str | None:
            return name if as_typed else (short_ba_name(name) or None)

        external = (self.external_ba_name or "").strip()
        if external:
            return _shown(external)

        def _compute(values):
            pairs = [
                (getattr(v.custom_field, "name", None), v.value)
                for v in values
            ]
            return _shown(_ba_name_from_fields(pairs))

        cached = _prefetched(self, "custom_field_value")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(self.custom_field_value.all()),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def hero_image_url(self) -> str | None:
        """Public URL of the image that stands for this custom recap.

        The best-ranked image (``recaps/photo_rank.py``); the first one filed
        when none stands out. A browser image (jpg/jpeg/png/webp/gif) uses
        raw ``public_url``; a HEIC / HEIF is rewritten to its JPG sibling via
        ``display_blob_name`` — so a phone-only photo gallery still gets a
        hero instead of None.
        """
        from recaps.photo_rank import RANK_NEVER, rank_of, with_feature_rank

        def _image_url(f):
            field_file = f.__dict__.get("url")
            if not field_file:
                return None
            try:
                blob = field_file.name
            except Exception:
                blob = str(field_file)
            blob_name = recap_file_key(blob)
            if not blob_name:
                return None
            url = public_url(blob_name)
            if _is_image_url(url):
                return url
            if is_heic_blob(blob_name):
                return public_url(display_blob_name(blob_name))
            return None

        def _compute(files):
            # A receipt is often the first file on a recap, and a receipt is
            # not the picture of the activation. Take the lowest rank, first
            # filed on a tie; only if every image is paperwork is a paperwork
            # image used, so a card never loses its thumbnail.
            best_url, best_rank = None, None
            for f in files:
                url = _image_url(f)
                if not url:
                    continue
                rank = RANK_NEVER if _is_paperwork_file(f) else rank_of(f)
                if best_rank is None or rank < best_rank:
                    best_url, best_rank = url, rank
            return best_url

        cached = _prefetched(self, "custom_recap_files")
        if cached is not None:
            return _compute(cached)
        return await sync_to_async(
            lambda: _compute(
                with_feature_rank(
                    models.CustomRecapFile.objects.filter(
                        custom_recap_id=self.__dict__["id"]
                    )
                ).order_by("id")
            ),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def recap_type(self) -> str:
        """retail / onprem / event / guerilla / seeding (``recaps.recap_types``)."""
        return await _resolve_recap_type(self)

    @strawberry.field
    async def custom_recap_files_count(self) -> int:
        """Total number of files attached to this custom recap.

        List queryset annotates ``_custom_recap_files_count`` so the
        image-only hero prefetch does not under-count PDFs/receipts."""
        annotated = getattr(self, "_custom_recap_files_count", None)
        if annotated is not None:
            return int(annotated)
        cached = _prefetched(self, "custom_recap_files")
        if cached is not None:
            return len(cached)
        return await sync_to_async(
            lambda: self.custom_recap_files.count(),
            thread_sensitive=True,
        )()

    @strawberry.field
    async def custom_recap_photos_count(self, info: strawberry.Info) -> int:
        """Count of visible image photos attached to this custom recap.

        Counts only image files (.jpg/.jpeg/.png/.webp/.gif/.heic/.heif) and,
        for client/external callers, excludes receipt/paperwork/internal-only
        categories. List queryset annotates ``_custom_recap_photos_count`` via
        a correlated scalar Subquery (zero N+1); falls back to prefetched
        files or a direct COUNT query when accessed outside the list resolver.
        """
        annotated = getattr(self, "_custom_recap_photos_count", None)
        if annotated is not None:
            return int(annotated)
        exclude_paperwork = not await _request_is_admin(info)
        cached = _prefetched(self, "custom_recap_files")
        if cached is not None and (
            not exclude_paperwork or all(_category_is_loaded(f) for f in cached)
        ):
            return _count_visible_photos(
                cached, path_attr="url", exclude_paperwork=exclude_paperwork
            )
        return await sync_to_async(
            lambda: models.CustomRecapFile.objects.filter(
                visible_photo_file_q("url", exclude_paperwork=exclude_paperwork),
                custom_recap=self,
            ).count(),
            thread_sensitive=True,
        )()

    @strawberry.field
    def share_token(self) -> str:
        """Signed public-share token for this custom recap. The web
        client prefixes it onto ``/r/<token>``; the token IS the auth
        for ``GET /api/public/recap/<token>``."""
        from recaps.recap_tokens import make_recap_token

        return make_recap_token("custom", int(self.id))

    # ---- Linked-event location (for the recap "Information" panel) ----
    #
    # The recap card surfaces only the event NAME, and the recap's own
    # retailer/location/state FKs are usually null on custom recaps (they
    # live on the linked Event and its Request instead) — so a client
    # opening the recap sees "Retailer -" with no address/city/state and
    # can't tell where the event actually happened. These resolvers walk
    # the recap → event → (retailer / location / state / request) chain
    # and expose a flat, client-readable location block.
    #
    # Each resolver is `async def` with an inner `@sync_to_async` helper
    # that touches the lazy FK chain: Strawberry runs resolvers in the
    # request's async loop, and on a freshly-fetched recap these FKs are
    # NOT select_related'd, so a bare `self.event.retailer` access raises
    # SynchronousOnlyOperation. This mirrors the FK-access pattern already
    # used by ChatThread.ambassador_name / job_name in chats/types.py and
    # the file resolvers above. All paths are null-safe — a recap with no
    # linked event (or an event with no retailer/location/state/request)
    # returns None rather than raising.

    @strawberry.field
    async def event_date(self) -> str | None:
        """Date of the linked event (the day the activation happened).

        Falls back through the available date-bearing fields so recaps whose
        Event predates the create-path fix (#718, which started copying
        ``request.date`` into ``Event.date``) still resolve a date. Those
        older events have ``Event.date IS NULL`` but ``Event.start_time``
        populated (and the date also lives on the parent Request), so we
        prefer, in order:
            event.date → event.start_time → request.date → request.start_time
        Each is ``.isoformat()``-ed; all accesses are null-safe (mirrors the
        ``getattr``-chain style of ``event_state`` below). Returns None only
        when every source is truly absent.
        """
        if not getattr(self, "event_id", None):
            return None

        def _get():
            d = _resolve_event_date(getattr(self, "event", None))
            return d.isoformat() if d else None

        if _fk_chain_loaded(self, "event", "request"):
            return _get()
        return await sync_to_async(_get)()

    @strawberry.field
    async def event_address(self) -> str | None:
        """Street address where the event happened.

        Preference: the event's own address (most specific to the
        activation) → the linked retailer's address → the parent
        request's retailer address → the request's address.
        """
        if not getattr(self, "event_id", None):
            return None

        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                return None
            addr = (getattr(ev, "address", None) or "").strip()
            if addr:
                return addr
            retailer = getattr(ev, "retailer", None)
            r_addr = (getattr(retailer, "address", None) or "").strip() if retailer else ""
            if r_addr:
                return r_addr
            req = getattr(ev, "request", None)
            if req is not None:
                req_retailer_addr = (getattr(req, "retailer_address", None) or "").strip()
                if req_retailer_addr:
                    return req_retailer_addr
                req_addr = (getattr(req, "address", None) or "").strip()
                if req_addr:
                    return req_addr
            return None

        if _fk_chain_loaded(self, "event", "retailer") and _fk_chain_loaded(
            self, "event", "request"
        ):
            return _get()
        return await sync_to_async(_get)()

    @strawberry.field
    async def event_venue(self, info: strawberry.Info) -> str | None:
        """Venue / store name for the event — the physical place a client
        would look for. Pulls the linked retailer's name, falling back to
        the request's retailer name."""
        if not getattr(self, "event_id", None):
            return None

        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                return None
            retailer = getattr(ev, "retailer", None)
            name = (getattr(retailer, "name", None) or "").strip() if retailer else ""
            if name:
                return name
            req = getattr(ev, "request", None)
            req_name = (getattr(req, "retailer_name", None) or "").strip() if req else ""
            return req_name or None

        loaded = _fk_chain_loaded(self, "event", "retailer") and _fk_chain_loaded(
            self, "event", "request"
        )
        name = _get() if loaded else await sync_to_async(_get)()
        return await _shown_store_name(info, self, name)

    @strawberry.field
    async def retailer_proposal(self, info: strawberry.Info) -> RetailerProposalType | None:
        """Spark's suggested retailer when this recap's event has none."""
        return await _retailer_proposal_for_admin(info, getattr(self, "event_id", None))

    @strawberry.field
    async def event_retailer(self, info: strawberry.Info) -> str | None:
        """Retailer name for the linked event.

        Walks the event chain (event.retailer → request.retailer →
        request.retailer_name) so the panel shows a real retailer even
        when the recap's own `retailer` FK is null — which it usually is
        on custom recaps, producing the "Retailer -" the client sees.
        """
        if not getattr(self, "event_id", None):
            return None

        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                return None
            retailer = getattr(ev, "retailer", None)
            name = (getattr(retailer, "name", None) or "").strip() if retailer else ""
            if name:
                return name
            req = getattr(ev, "request", None)
            if req is not None:
                req_retailer = getattr(req, "retailer", None)
                req_retailer_name = (
                    (getattr(req_retailer, "name", None) or "").strip()
                    if req_retailer
                    else ""
                )
                if req_retailer_name:
                    return req_retailer_name
                req_name = (getattr(req, "retailer_name", None) or "").strip()
                if req_name:
                    return req_name
            return None

        loaded = _fk_chain_loaded(self, "event", "retailer") and _fk_chain_loaded(
            self, "event", "request", "retailer"
        )
        name = _get() if loaded else await sync_to_async(_get)()
        return await _shown_store_name(info, self, name)

    @strawberry.field
    async def event_city(self) -> str | None:
        """City of the event — the linked Location's name (falling back to
        the retailer's location)."""
        if not getattr(self, "event_id", None):
            return None

        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                return None
            for row in (ev, getattr(ev, "retailer", None)):
                loc = getattr(row, "location", None)
                city = tidy_city(getattr(loc, "name", None))
                if city:
                    return city
            return None

        if _fk_chain_loaded(self, "event", "location") and _fk_chain_loaded(
            self, "event", "retailer", "location"
        ):
            return _get()
        return await sync_to_async(_get)()

    @strawberry.field
    async def event_state(self) -> str | None:
        """State of the event. Prefers the event's State FK, falling back
        to the event location's state, then the retailer location's
        state."""
        if not getattr(self, "event_id", None):
            return None

        def _get():
            ev = getattr(self, "event", None)
            if ev is None:
                return None
            st = getattr(ev, "state", None)
            name = (getattr(st, "name", None) or "").strip() if st else ""
            if name:
                return name
            loc = getattr(ev, "location", None)
            loc_state = getattr(loc, "state", None) if loc else None
            loc_state_name = (
                (getattr(loc_state, "name", None) or "").strip() if loc_state else ""
            )
            if loc_state_name:
                return loc_state_name
            retailer = getattr(ev, "retailer", None)
            r_loc = getattr(retailer, "location", None) if retailer else None
            r_state = getattr(r_loc, "state", None) if r_loc else None
            r_state_name = (
                (getattr(r_state, "name", None) or "").strip() if r_state else ""
            )
            return r_state_name or None

        if (
            _fk_chain_loaded(self, "event", "state")
            and _fk_chain_loaded(self, "event", "location", "state")
            and _fk_chain_loaded(self, "event", "retailer", "location", "state")
        ):
            return _get()
        return await sync_to_async(_get)()

    @strawberry.field(extensions=[BaPrivate(owner="ambassador_id")])
    async def payable_miles(self) -> float | None:
        """Feel Free storage→stops payable miles for this BA + event.

        Looked up from PayableMileageClaim (itinerary captured on check-in).
        None when the brand doesn't use payable mileage or no claim exists.
        """
        amb_id = getattr(self, "ambassador_id", None)
        event_id = getattr(self, "event_id", None)
        if not amb_id or not event_id:
            return None

        @sync_to_async
        def _get():
            from ambassadors.models import PayableMileageClaim

            claim = (
                PayableMileageClaim.objects.filter(
                    ambassador_id=amb_id, event_id=event_id
                )
                .order_by("-id")
                .first()
            )
            if claim is None or claim.payable_miles is None:
                return None
            return float(claim.payable_miles)

        return await _get()


# Custom-field IMAGE answers store a raw blob key in ``value`` and the web
# app used to prepend the bucket URL itself — which stops working once the
# bucket is private. ``mediaUrl`` resolves such a value server-side, for the
# same answers that a save checks (``answer_file_key``).
def custom_field_value_media_url(value: str | None) -> str | None:
    blob = answer_file_key(value)
    return public_url(display_blob_name(blob)) if blob else None


@strawberry_django.type(models.CustomFieldValue)
class CustomFieldValue(Node):
    uuid: str
    value: str
    custom_field_id: strawberry.ID
    custom_field: "CustomField"
    created_at: str
    updated_at: str

    @strawberry_django.field(name="mediaUrl", only=["value"])
    def media_url(self) -> str | None:
        """Browser-loadable URL when ``value`` is a recap photo key, else
        null. HEIC keys resolve to their converted .jpg sibling."""
        return custom_field_value_media_url(self.__dict__.get("value"))


@strawberry_django.type(models.CustomRecapProductSample)
class CustomRecapProductSample(Node):
    uuid: str
    product: event_types.Product
    quantity: int
    created_at: str
    updated_at: str


@strawberry_django.type(models.CustomRecapSalePerformance)
class CustomRecapSalePerformance(Node):
    uuid: str
    product: event_types.Product
    type_of_good: TypeOfGood
    price: float
    created_at: str
    updated_at: str


@strawberry_django.type(models.CustomRecapFile)
class CustomRecapFile(Node):
    uuid: str
    name: str
    approved: bool
    file_type_id: strawberry.ID
    file_recap_category_id: strawberry.ID | None
    created_at: str
    updated_at: str

    file_type: ambassador_types.FileType
    file_recap_category: FileRecapCategory | None

    @strawberry.field(name="url")
    async def url_str(self) -> str | None:
        """Return the public URL for the custom recap file if any.

        Two-step:
        1. Read from __dict__ when the column is loaded (the optimizer
           usually selects every column on a one-shot customRecap
           lookup, so this is the fast path).
        2. If the column is deferred — which happens when the
           strawberry-django optimizer trims to only-the-fields-Relay-
           asked-for and the parent is a *plural* connection — pull the
           row's `url` via `refresh_from_db` inside `sync_to_async`.
           The previous implementation did a bare `getattr(self, "url")`
           that raised `SynchronousOnlyOperation` in async Django and
           the broad `except` silently returned None. That's exactly
           what produced 62 × `<img src="">` on the custom-recap
           detail page even though the DB had every blob path.
        """
        # Fast path: column already on instance.
        field_file = self.__dict__.get("url")
        if field_file is None:
            # Slow path: refresh just the `url` column so we don't pull
            # the whole row twice. Async-safe.
            def _reload():
                self.refresh_from_db(fields=["url"])
                return self.__dict__.get("url")
            try:
                field_file = await sync_to_async(
                    _reload, thread_sensitive=True
                )()
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        blob_name = recap_file_key(blob)
        return public_url(blob_name)

    @strawberry.field(name="displayUrl")
    async def display_url(self) -> str | None:
        """Browser-renderable URL for this custom-recap file.

        HEIC originals resolve to their `.jpg` sibling path (conversion
        is scheduled at upload) so the gallery can render a plain <img>.
        Missing siblings 404 and the client falls back to `url`. No GCS
        HEAD on the GraphQL hot path.
        """
        field_file = self.__dict__.get("url")
        if field_file is None:
            def _reload():
                self.refresh_from_db(fields=["url"])
                return self.__dict__.get("url")
            try:
                field_file = await sync_to_async(
                    _reload, thread_sensitive=True
                )()
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        blob_name = recap_file_key(blob)
        # Rewrite HEIC → .jpg sibling in-process. Do NOT HEAD GCS here:
        # a Liquid Death recap can have dozens of HEICs and those
        # round-trips serialized the whole GraphQL response. Conversion
        # is scheduled at upload; the client falls back to `file`/`url`
        # if the sibling is not ready yet.
        return public_url(display_blob_name(blob_name))

    @strawberry_django.field(annotate={"_feature_rank": _feature_rank_sql})
    async def lead_last(self) -> bool:
        """True when this photo belongs after the others: blurry, dark, washed
        out or too small (``recaps/photo_rank.py``), or not a photo to feature.

        The recap reads load the rank with the files, and ``annotate`` does
        it wherever the optimizer builds the query. A single file handed back
        some other way (a mutation) looks its own rank up, so the answer is
        never a silent False.
        """
        from recaps.photo_rank import leads_last, with_feature_rank

        if "_feature_rank" in self.__dict__:
            return leads_last(self)

        def _load() -> bool:
            row = with_feature_rank(
                models.CustomRecapFile.objects.filter(id=self.__dict__["id"]).only("id")
            ).first()
            return row is not None and leads_last(row)

        return await sync_to_async(_load, thread_sensitive=True)()


@strawberry.type
class RecapClientSignoffResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    recap: Recap | None = None
    custom_recap: CustomRecap | None = None


@strawberry.type
class CustomRecapDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_recap: CustomRecap | None = None


@strawberry.type
class RetailerProposalResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    retailer_name: str | None = None


@strawberry.type
class DeleteCustomRecapResponse:
    """Result of deleting a CustomRecap.

    Returns the deleted recap's uuid so the client can prune it from
    Relay's store / the recaps list without a full refetch. Mirrors
    DeleteRecapResponse / events.types.DeleteRequestResponse.
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    deleted_custom_recap_uuid: str | None = None


@strawberry.type
class ImportConnecteamRecapPdfStat:
    """One row in the importer's per-field report. Tells the admin
    exactly which PDF labels mapped where and at what confidence."""

    pdf_label: str
    pdf_value: str
    field_name: str | None = None
    field_id: strawberry.ID | None = None
    score: float | None = None  # null when exact match
    skipped_reason: str | None = None  # null when value imported


@strawberry.type
class ImportConnecteamRecapPdfResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_recap: CustomRecap | None = None
    matched_count: int = 0
    unmatched_count: int = 0
    # How many embedded photos we pulled out of the PDF and attached to the
    # recap. 0 means the PDF carried no usable images — the frontend uses
    # this to route the admin into the manual photo-upload workflow.
    images_attached: int = 0
    queued: bool = False
    job_id: str | None = None
    stats: list[ImportConnecteamRecapPdfStat] = strawberry.field(
        default_factory=list,
    )


@strawberry.type
class ConnecteamImportJob:
    """Poll status for an async Connecteam PDF import."""

    job_id: str
    status: str
    message: str | None = None
    custom_recap: CustomRecap | None = None
    matched_count: int = 0
    unmatched_count: int = 0
    images_attached: int = 0


@strawberry.type
class ConnecteamRawPair:
    """One raw label/value pair lifted straight from the PDF — returned
    alongside the mapped fields so the admin can eyeball anything the
    auto-mapper didn't recognize and copy it in by hand."""

    label: str
    value: str


@strawberry.type
class ParseConnecteamRecapPdfResponse:
    """Read-only parse of a Connecteam PDF for the standard recap form.
    Every mapped field is a string so the frontend can drop it straight
    into the create form's inputs. Null = the parser found nothing for
    that field. Nothing here is persisted — the admin reviews, edits, and
    submits via createRecap."""

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None

    # Consumer-engagement numbers (strings, ready for the form inputs).
    total_consumer: str | None = None
    first_time: str | None = None
    brand_aware: str | None = None
    willing: str | None = None
    not_willing: str | None = None
    # Sales.
    products_sold: str | None = None
    total_cans_sold: str | None = None
    total_packs_sold: str | None = None
    account_spend: str | None = None
    # Free-text sections.
    traffic_description: str | None = None
    competitive_presence: str | None = None
    quotes: str | None = None
    feedback: str | None = None
    demographics: str | None = None
    positive_stories: str | None = None
    reasons_to_decline: str | None = None
    do_differently: str | None = None
    account_notes: str | None = None

    matched_count: int = 0
    raw_pairs: list[ConnecteamRawPair] = strawberry.field(
        default_factory=list,
    )


@strawberry.type
class CustomRecapFileDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_recap_file: CustomRecapFile | None = None


@strawberry_django.type(models.CustomField)
class CustomField(Node):
    uuid: str
    name: str
    required: bool
    order: int
    placeholder: str
    custom_recap_template_id: strawberry.ID
    custom_field_type_id: strawberry.ID
    custom_field_type: "CustomRecapFieldType"
    recap_section_id: strawberry.ID
    recap_section: "RecapSection"
    created_at: str
    updated_at: str

    @strawberry_django.field(only=["options", "name"])
    async def options(self) -> list[str]:
        """Choices for 'select' / 'multiselect' fields; [] for other types.

        `only=["options", "name"]` keeps those columns in the strawberry-django
        optimizer selection. Without it the optimizer deferred `options` and
        every choice field came back [] — Feel Free's 'Which products were
        sampled?' rendered 'No options configured' despite having options.

        Products Sampled is special: when the template's tenant has Product
        catalog rows, those win over the frozen JSON list so a new SKU shows
        on the bottom pills as soon as it lands in /products (same source as
        the upper Product Samples grid). Other choice fields and catalog-empty
        tenants still fall back to the stored options.
        Read stored options via __dict__ to avoid recursing into this resolver.
        """
        raw = self.__dict__.get("options")
        stored = [str(o) for o in raw] if isinstance(raw, list) else []
        name = self.__dict__.get("name")
        if name is None:
            name = getattr(self, "name", None)

        from recaps.products_sampled import is_products_sampled_field

        if not is_products_sampled_field(name):
            return stored

        @sync_to_async
        def _from_catalog() -> list[str]:
            from recaps.products_sampled import resolve_field_options

            return resolve_field_options(self, stored)

        return await _from_catalog()

    @strawberry.field
    def value(self) -> str | None:
        """Value for this field in a specific custom recap context, if present."""
        return getattr(self, "_custom_recap_value", None)

    @strawberry.field
    def custom_field_value_id(self) -> strawberry.ID | None:
        """Custom field value ID for this recap context, if present."""
        return getattr(self, "_custom_field_value_id", None)

    @strawberry.field(name="mediaUrl")
    def media_url(self) -> str | None:
        """Browser-loadable URL when this recap's ``value`` is a recap photo
        key (IMAGE fields), else null. The web app used to build a bucket
        URL from the raw key, which stops working on a private bucket."""
        return custom_field_value_media_url(
            getattr(self, "_custom_recap_value", None)
        )


@strawberry.type
class CustomFieldDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_field: CustomField | None = None


@strawberry_django.type(models.CustomRecapTemplate)
class CustomRecapTemplate(Node):
    uuid: str
    name: str
    product_samples: bool
    sales_performance: bool
    layout: JSON
    event_type_id: strawberry.ID
    event_type: event_types.EventType
    tenant_id: strawberry.ID
    tenant: tenant_types.TenantType
    created_at: str
    updated_at: str
    custom_field: List[CustomField]


@strawberry.type
class CustomRecapTemplateDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_recap_template: CustomRecapTemplate | None = None


@strawberry_django.type(models.CustomRecapFieldType)
class CustomRecapFieldType(Node):
    uuid: str
    name: str
    created_at: str
    updated_at: str


@strawberry.type
class CustomRecapFieldTypeDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    custom_recap_field_type: CustomRecapFieldType | None = None


@strawberry_django.type(models.RecapSection)
class RecapSection(Node):
    uuid: str
    name: str
    order: int
    tenant_id: strawberry.ID
    created_at: str
    updated_at: str


@strawberry.type
class RecapSectionDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    recap_section: RecapSection | None = None


@strawberry.type
class DeleteRecapSectionResponse:
    """Result of deleting a RecapSection.

    Returns the deleted section's uuid so the client can drop it from
    the Relay store / template-builder UI without a full refetch.
    Mirrors DeleteRecapResponse (deleted_recap_uuid).
    """

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    deleted_recap_section_uuid: str | None = None


@strawberry.type
class RecapListResponse:
    total_pages: int
    recaps: List[Recap]


@strawberry.type
class ReceiptPhotoAdvisoryType:
    kind: str
    message: str
    receipt_count: int | None = None


@strawberry.type
class ReadReceiptPhotoResponse:
    """Pre-submit receipt scan response mirroring public checkin receipt-read."""

    success: bool
    available: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    proposed_spend: str | None = None
    receipt_total: str | None = None
    brand_product_subtotal: str | None = None
    excluded_non_brand_total: str | None = None
    excluded_non_brand_count: int = 0
    merchant: str = ""
    store_number: str = ""
    receipt_date: str | None = None
    dedupe_key: str = ""
    advisories: list[ReceiptPhotoAdvisoryType] = strawberry.field(
        default_factory=list,
    )
