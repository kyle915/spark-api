"""Dedicated Flavor / SKU Launch Scorecard (R12 + R10 Territory compatible).

Computes per-SKU performance strictly from approved, client-visible recaps
(``recaps.feedback_themes._client_visible``) within an optional date window
and optional R10 territory filters (``states``, ``chains``):

* ``demosCount``, ``samplesCount``, ``unitsSold`` (per-SKU ``Units sold: <SKU>``
  lines first; single-SKU recap fallback only — never splitting multi-SKU totals),
  ``unitsPerDemo``, ``conversionPct``. ``firstTimePct`` is always null: a recap
  asks how many people were new per demo, not per product.
* Every conversion rate is the main dashboard's, split by product: the same
  demos (retail and on-premise), units and base
  (``recaps.tenant_overview.recap_conversion_rows``), see :func:`_rate_parts`.
  Demos, samples and units sold count every demo.
* ``topRetailers`` — top 5 retail chains by the shared chain rule
  (``recaps.chain_names``).
* ``feedbackThemes`` — AI-grouped via ``OPENAI_MODEL_SMALL`` with 900s Django
  cache and instant deterministic keyword/theme fallback.
* ``sampleQuotes`` — 3–5 real shopper quotes with strict zero BA PII scrubbing.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from datetime import date
import hashlib
import json
import logging
import os
import re
import threading
import time

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q, Sum
from graphql import GraphQLError
import strawberry

from ambassadors.models import AmbassadorEvent
from events.models import Product
from events.retailer_aliases import accepted_alias_map, alias_key
from events.routing import extract_state_code
from recaps import metric_mapping
from recaps.catalog_hygiene import (
    clean_store_display_name,
    format_sku_name_map,
    is_placeholder_sku_name as _is_placeholder_sku_name,
)
from recaps.chain_names import chain_label
from recaps.comment_insights import (
    normalise,
    product_words,
)
from recaps.feedback_themes import (
    _EMPTY_ANSWERS,
    _HAS_LETTERS_RE,
    _REMOVED,
    _client_visible,
    _flatten,
    _full_name,
    is_comment_field,
    without_contact_details,
)
from recaps.models import (
    ConsumerEngagements,
    ConsumerFeedback,
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
)
from recaps.period_change import percent_change, point_change, previous_window
from recaps.product_choice_fields import (
    catalog_keys_for_products,
    is_product_choice_field,
    option_product_name,
)
from recaps.products_sampled import is_products_sampled_field
from recaps.report_cache import REPORT_CACHE_TTL_SECONDS, cached_tenant_report
from recaps.scoped_ai import _BA_NAME_FIELD_RE, _hide_names
from recaps.shared_names import RecapLines, SharedNames
from recaps.consumer_breakdown import place_from_walkin_title
from tenants.models import TenantCommentInsight
from recaps.tenant_overview import (
    _CUSTOM_KPI_NAME_RE,
    _confirmed_metrics_for,
    _conversion_sample_base_from_fields,
    _inclusive_dates_to_window,
    recap_conversion_rows,
)
from recaps.types import (
    _SOLD_EXCLUDE_RE,
    _SOLD_ROLLUP_RE,
    _is_clean_count,
    _is_giveaway_name,
    _parse_recap_int,
    _sold_unit_lines,
)
from utils.abuse.limiter import hit
from utils.ai_text import AiUnavailable, generate_json
from utils.db import fresh_db_connection
from utils.stored_links import CATALOG_PICTURE_FOLDERS, saved_file_url
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import IsClientOrSparkAdmin
from utils.graphql.territory import recap_chains_q, recap_states_q
from utils.text_clip import clip_words

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 24
MAX_LIMIT = 200
MAX_TOP_RETAILERS = 5
MAX_SAMPLE_QUOTES = 5
MAX_AI_SKUS_PER_CALL = 6
MAX_AI_COMMENTS_PER_SKU = 40
# The page waits this long for new comment themes. An answer that comes later
# is saved and shown on the next view.
AI_WALL_DEADLINE_SECONDS = 3.0
# Nobody waits for the call itself, so the slower, cheaper lane gets the time
# it needs.
AI_CALL_TIMEOUT_SECONDS = 45.0
# The same comments are asked about at most once in this time, answered or not.
AI_ASK_AGAIN_SECONDS = 600
# Calls one server process may have open, all brands together. A product that
# finds no free place is not asked; a later view asks.
MAX_AI_CALLS_OPEN = 6
_AI_SLOTS = threading.BoundedSemaphore(MAX_AI_CALLS_OPEN)
_AI_EXECUTOR = ThreadPoolExecutor(
    max_workers=MAX_AI_CALLS_OPEN, thread_name_prefix="sku-themes"
)
KIND_SKU_THEMES = "sku_themes"
THEMES_CACHE_TTL_SECONDS = 900
DEGRADED_REPORT_CACHE_TTL_SECONDS = 60
MAX_QUOTE_CHARS = 180
MAX_THEME_QUOTE_CHARS = 160
MAX_THEME_LABEL_CHARS = 60

THEME_CATEGORIES = ("taste", "price", "packaging", "appeal")
THEME_LABELS = {
    "taste": "Taste & refreshment",
    "price": "Price & value",
    "packaging": "Packaging & appeal",
    "appeal": "Purchase intent & repeat",
}
THEME_SENTIMENTS = ("positive", "mixed", "negative", "neutral")

_THEME_PATTERNS = {
    "taste": re.compile(
        r"\b(taste\w*|flavor\w*|flavour\w*|sweet\w*|refresh\w*|crisp|tart|bitter|sour|"
        r"smooth|aftertaste|delicious|yummy|strong|bold|light|watery|chalky|bland)\b",
        re.IGNORECASE,
    ),
    "price": re.compile(
        r"\b(price\w*|expensive|cheap\w*|cost\w*|worth|value|deal|promo\w*|discount\w*|"
        r"bogo|sale|afford\w*|pricy|pricey)\b|\$\d+",
        re.IGNORECASE,
    ),
    "packaging": re.compile(
        r"\b(pack\w*|can|cans|bottle\w*|label\w*|design|look\w*|color\w*|size|oz|"
        r"visual|display|shelf|cute|cool|appeal\w*|aesthetic)\b",
        re.IGNORECASE,
    ),
    "appeal": re.compile(
        r"\b(buy|bought|purchas\w*|stock|carry|store|again|recommend|love\w*|favorite|obsessed)\b",
        re.IGNORECASE,
    ),
}
_POSITIVE_CUE_RE = re.compile(
    r"\b(love\w*|great|amazing|good|delicious|yummy|refresh\w*|crisp|worth|buy|bought|"
    r"favorite|obsessed|recommend|cool|cute|enjoy\w*)\b",
    re.IGNORECASE,
)
_NEGATIVE_CUE_RE = re.compile(
    r"\b(expensive|pricy|pricey|too\s+sweet|bitter|sour|watery|chalky|bland|"
    r"didn.?t\s+like|did\s+not\s+like|not\s+buy|pass|passed|too\s+much|no\s+thanks|"
    r"bad|awful|weird)\b",
    re.IGNORECASE,
)

# Extra PII & internal payout scrubbing beyond feedback_themes.clean_comment.
_STREET_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9.'-]+\s+){1,4}"
    r"(?:street|st|avenue|ave|boulevard|blvd|road|rd|drive|dr|lane|ln|court|ct|"
    r"way|parkway|pkwy|circle|cir|highway|hwy|trail|trl|place|pl)\.?"
    r"(?:\s+(?:suite|ste|apt|unit|#)\s*[A-Za-z0-9-]+)?\b",
    re.IGNORECASE,
)
_PAYMENT_OR_INTERNAL_RE = re.compile(
    r"\b(venmo|cash\s*app|cashapp|zelle|paypal|ssn|social\s+security|routing\s+number|"
    r"bank\s+account|hourly|per\s+hour|mileage|reimburs\w*|invoice|payout|pay\s+rate|"
    r"direct\s+deposit)\b|\$\s*\d+(?:\.\d{1,2})?\s*/\s*(?:hr|hour)\b"
    r"|\b\d{13,19}\b|\B@[A-Za-z0-9_]{2,}\b",
    re.IGNORECASE,
)

def _format_sku_display_names(
    pids: list[int],
    product_by_id: dict[int, Product],
    tenant_name: str,
) -> dict[int, str]:
    """Build clean, collision-free display names for active SKUs on a scorecard."""
    return format_sku_name_map(
        {pid: (product_by_id[pid].name or "") for pid in pids},
        tenant_name,
    )


# ---------------------------------------------------------------------------
# Per-SKU sold-line parsing & catalog matching
# ---------------------------------------------------------------------------

_SKU_SOLD_PREFIX_RE = re.compile(
    r"^(?:how\s+many\s+|#\s*of\s+|number\s+of\s+|total\s+)?"
    r"(?:(?:single|individual|\d+\s*-?)\s*)?"
    r"(?:units?|cans?|packs?|bottles?|cases?|products?)?"
    r"\s*(?:sold|purchased|bought)"
    r"(?:\s+(?:today|at\s+event|during\s+event))?"
    r"\s*[:\-–—]\s*(?P<sku>.+?)\s*\??$",
    re.IGNORECASE,
)

_SKU_SOLD_SUFFIX_RE = re.compile(
    r"^(?:how\s+many\s+|#\s*of\s+|number\s+of\s+)?"
    r"(?P<sku>.+?)\s*"
    r"(?:[:\-–—]\s*)?"
    r"(?:(?:single|individual|\d+\s*-?)\s*)?"
    r"\b(?:units?|cans?|packs?|bottles?|cases?)\s+"
    r"(?:sold|purchased|bought)\b.*$",
    re.IGNORECASE,
)

_SKU_BARE_SOLD_RE = re.compile(
    r"^(?:how\s+many\s+|#\s*of\s+|number\s+of\s+)?"
    r"(?P<sku>.+?)\s*(?:[:\-–—]\s*|\s+)"
    r"(?:sold|purchased|bought)(?:\s+(?:today|total))?\s*\??$",
    re.IGNORECASE,
)

_SKU_CONTAINER_PREFIX_RE = re.compile(
    r"^(?:(?:single|individual|\d+\s*-?)\s*)?"
    r"(?:units?|cans?|packs?|bottles?|cases?)"
    r"\s*[:\-–—]\s*(?P<sku>.+?)\s*\??$",
    re.IGNORECASE,
)

_SKU_CONTAINER_SUFFIX_RE = re.compile(
    r"^(?P<sku>.+?)\s*(?:[:\-–—]\s*|\s+)"
    r"(?:(?:single|individual|\d+\s*-?)\s*)?"
    r"(?:cans?|packs?|bottles?|cases?)\s*\??$",
    re.IGNORECASE,
)

_SOLD_LABEL_STOPWORDS = frozenset(
    """
    a an the and or of in on at to by for with from during today event demo
    how many number total all overall combined net gross
    unit units can cans pack packs pk bottle bottles case cases box boxes
    product products item items single singles individual
    sold sell sells sale sales bought buy purchase purchased purchases
    qty quantity count movement moved
    consumer consumers customer customers shopper shoppers people did were was
    """.split()
)

_SIZE_OR_CONTAINER_TOKEN_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?(?:oz|floz|ml|l|mg|mcg|g|kg|pk|pack|packs|ct|count)"
    r"|\d+\s*pack|can|cans|bottle|bottles|pack|packs|pk|case|cases|single|singles|oz|fl|mg|ml)$",
    re.IGNORECASE,
)

_PACK_HINT_RE = re.compile(
    r"\b(?:\d+\s*-?\s*(?:pack|packs|pk)|packs?|cases?|multi-?pack|box(?:es)?)\b",
    re.IGNORECASE,
)
_SINGLE_HINT_RE = re.compile(
    r"\b(?:single(?:s)?|individual|cans?|bottles?|12oz|16oz|8oz|14oz)\b",
    re.IGNORECASE,
)

_AMBIGUOUS_SKU = -1

_NON_SAMPLED_SKU_PICKER_RE = re.compile(
    r"\b(?:out\s+of\s+stock|oos|low\s+stock|missing|unavailable|not\s+available|sold\s+out|void)\b",
    re.IGNORECASE,
)
_SAMPLED_SKUS_FIELD_RE = re.compile(
    r"(?:products?|flavors?|flavours?|skus?|variet(?:y|ies)|expressions?)\s+"
    r"(?:sampled|tasted|poured|served|featured|available(?:\s+to\s+taste)?)"
    r"|(?:what|which)\s+(?:products?|flavors?|flavours?|skus?|variet(?:y|ies))\s+"
    r"(?:were|did\s+you)\s+(?:sample\w*|taste\w*|pour\w*|serve\w*|feature\w*|available)",
    re.IGNORECASE,
)
_SAMPLED_SKU_NUMERIC_EXCLUDE_RE = re.compile(
    r"\b(?:sold|purchased|bought|how\s+many|number\s+of|total\s+samples)\b",
    re.IGNORECASE,
)
_EXTRA_SOLD_CONTAINER_RE = re.compile(
    r"\b(?:bottles?|cases?|units?)\b",
    re.IGNORECASE,
)
_SAMPLED_LIST_SPLIT_RE = re.compile(r"[\n;|,]+")


def _float_conversion_pct(sold: float, sampled: float) -> float | None:
    """Honest conversion % from float numerators/denominators (never >100%)."""
    if sold <= 0 or sampled <= 0 or sold > sampled + 1e-6:
        return None
    return round((sold / sampled) * 100.0, 1)


def _rate_parts(
    counted: dict | None,
    *,
    real: set[int],
    poured: dict[int, int],
    picked: set[int],
    sold: dict[int, int],
    unsure: frozenset[int] = frozenset(),
) -> dict[int, tuple[float, float]]:
    """``{product_id: (units, base)}``: one demo's part in each product's rate.

    ``counted`` is what the main dashboard's rate counts at the demo
    (``recap_conversion_rows``), None when it leaves the demo out. Its products
    share that base in proportion to the samples logged for each (``poured``),
    so together they divide by exactly what the dashboard divides by. Without
    counts by product, the ones the form names as sampled (``picked``) share it
    equally, or else the ones with a sold line (``sold``). A placeholder such
    as "Nonactive" (not in ``real``) takes a share only where nothing else is
    named.

    A product sold there without samples of its own is not in the result: it
    has nothing to divide its units by, and the people sampled belong to the
    products they tried. A combined units total is shared like the base.

    ``unsure`` are the products a sold line there may be about, when its name
    belongs to two product lines and nothing says which. What they sold is not
    known, so they are left out rather than counted as nothing sold.
    """
    if not counted:
        return {}
    weights = (
        {pid: qty for pid, qty in poured.items() if pid in real}
        or dict.fromkeys(picked or sold, 1)
        or poured
    )
    total = sum(weights.values())
    parts: dict[int, tuple[float, float]] = {}
    for pid, weight in weights.items():
        if pid in unsure:
            continue
        share = weight / total
        units = sold.get(pid, 0) if sold else counted["units"] * share
        parts[pid] = (float(units), counted["base"] * share)
    return parts


def _is_sampled_sku_field(
    fname_str: str,
    ftype_name: str | None,
    foptions: object,
    catalog_keys: set[str],
) -> bool:
    """True when a CustomField captures which catalog SKUs were tasted/sampled."""
    if not fname_str or _NON_SAMPLED_SKU_PICKER_RE.search(fname_str):
        return False
    if is_products_sampled_field(fname_str):
        return True
    if _SAMPLED_SKU_NUMERIC_EXCLUDE_RE.search(fname_str):
        return False
    if is_product_choice_field(
        name=fname_str,
        type_name=ftype_name,
        options=foptions if isinstance(foptions, list) else None,
        catalog_keys=catalog_keys,
    ):
        return True
    return bool(_SAMPLED_SKUS_FIELD_RE.search(fname_str))


def _sampled_labels(raw_val: str | None) -> list[str]:
    """The product labels in a Products Sampled / flavors-tasted answer."""
    text = str(raw_val or "").strip()
    if not text:
        return []
    tokens: list[str] = []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                tokens = [str(item) for item in parsed if item is not None]
        except (ValueError, TypeError):
            tokens = []
    if not tokens:
        tokens = _SAMPLED_LIST_SPLIT_RE.split(text)

    labels: list[str] = []
    for raw_tok in tokens:
        tok = str(raw_tok or "").strip().lstrip("•*- ").strip()
        if not tok:
            continue
        if tok.casefold().strip(" .!-") in _EMPTY_ANSWERS:
            continue
        if _is_clean_count(tok):
            continue
        labels.append(tok)
    return labels


def _parse_sampled_sku_pids(
    raw_val: str | None,
    sku_matcher: "_SkuLabelMatcher",
    valid_pids: set[int],
    *,
    recap: str = "",
    recap_lines: RecapLines | None = None,
) -> set[int]:
    """Resolve a Products Sampled / flavors-tasted CustomFieldValue to catalog PIDs.

    A name whose product line stays open comes back as its "line not known" id."""
    out: set[int] = set()
    for tok in _sampled_labels(raw_val):
        bare = option_product_name(tok)
        pid = sku_matcher.match(
            bare, full_field_name=tok, label=tok, recap=recap, recap_lines=recap_lines
        )
        if pid is None and bare != tok:
            pid = sku_matcher.match(
                tok, full_field_name=tok, recap=recap, recap_lines=recap_lines
            )
        if pid is not None and (pid in valid_pids or sku_matcher.is_open(pid)):
            out.add(pid)
    return out


def _has_meaningful_sku_tokens(label: str) -> bool:
    tokens = [t for t in normalise(label).split() if t not in _SOLD_LABEL_STOPWORDS]
    return any(any(ch.isalpha() for ch in t) for t in tokens)


def _extract_sold_sku_label(
    field_name: str,
    *,
    is_confirmed_sold: bool = False,
    from_sold_lines: bool = False,
) -> str | None:
    """Extract the SKU label from a per-SKU sold recap field name, or None.

    Supports real template shapes:
    - ``Units/Cans/Packs/Bottles/Cases sold: <SKU>`` and ``... - <SKU>``
    - ``<SKU> units/cans/packs/bottles/cases sold`` (and ``<SKU> - Cans Sold``)
    - ``<SKU> sold`` / ``<SKU> - Sold``
    - ``<SKU> cans/packs`` (only when already accepted by ``_sold_unit_lines``)
    - Staff-confirmed ``metric_mapping`` sold fields that name a SKU anywhere in
      their label (e.g. ``"Peach Sales"`` or ``"Black Cherry 4pk Movement"``).
    """
    raw = " ".join((field_name or "").split())
    if not raw:
        return None
    if not is_confirmed_sold:
        if _SOLD_EXCLUDE_RE.search(raw) or _is_giveaway_name(raw):
            return None

    for pattern in (_SKU_SOLD_PREFIX_RE, _SKU_SOLD_SUFFIX_RE, _SKU_BARE_SOLD_RE):
        m = pattern.match(raw)
        if m:
            candidate = (m.group("sku") or "").strip(" :-–—|()[]")
            if candidate and _has_meaningful_sku_tokens(candidate):
                return candidate
            # Matched an aggregate phrasing like "Total cans sold" or
            # "How many single cans did consumers purchase?" — not per-SKU.
            if not is_confirmed_sold:
                return None

    if from_sold_lines and not _SOLD_ROLLUP_RE.search(raw):
        for pattern in (_SKU_CONTAINER_PREFIX_RE, _SKU_CONTAINER_SUFFIX_RE):
            m = pattern.match(raw)
            if m:
                candidate = (m.group("sku") or "").strip(" :-–—|()[]")
                if candidate and _has_meaningful_sku_tokens(candidate):
                    return candidate

    if is_confirmed_sold and _has_meaningful_sku_tokens(raw):
        return raw
    return None


def _strip_leading_tokens(tokens: list[str], drop_set: set[str]) -> list[str]:
    idx = 0
    while idx < len(tokens) and tokens[idx] in drop_set:
        idx += 1
    return tokens[idx:] if idx < len(tokens) else tokens


_NUM_UNIT_JOIN_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s+(oz|floz|ml|l|mg|mcg|g|kg|pk|pack|packs|ct|count)\b",
    re.IGNORECASE,
)


def _numeric_unit_tokens(norm_text: str) -> frozenset[str]:
    joined = _NUM_UNIT_JOIN_RE.sub(
        lambda m: f"{m.group(1)}{'pk' if m.group(2).lower().startswith('p') else m.group(2).lower()}",
        norm_text,
    )
    out: set[str] = set()
    for tok in joined.split():
        if any(ch.isdigit() for ch in tok):
            if tok.endswith("packs"):
                tok = tok[:-5] + "pk"
            elif tok.endswith("pack"):
                tok = tok[:-4] + "pk"
            out.add(tok)
    return frozenset(out)


def _strip_size_and_container_tokens(tokens: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        # Skip "4 pack" / "6 pk" / "12 oz" pairs.
        if (
            tok.isdigit()
            and i + 1 < len(tokens)
            and tokens[i + 1] in {"pack", "packs", "pk", "oz", "fl", "mg", "ml", "ct", "count", "can", "cans"}
        ):
            i += 2
            continue
        if _SIZE_OR_CONTAINER_TOKEN_RE.match(tok):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


_SKU_WORD_NOISE = _SOLD_LABEL_STOPWORDS | frozenset(
    {"flavor", "flavour", "flavored", "flavoured", "variety", "sample", "samples"}
)


def _sku_distinctive_words(text: str, brand_tokens: set[str]) -> frozenset[str]:
    """Distinctive alphabetic words for a SKU or sold-field label.

    Unlike ``comment_insights.product_words`` (which drops ``"original"`` and
    ``"classic"`` for free-text comments), this retains flagship flavor names
    while stripping brand tokens, sizes, containers, and sold-field boilerplate.
    """
    tokens = [t for t in normalise(text).split() if t not in brand_tokens]
    tokens = _strip_size_and_container_tokens(tokens)
    return frozenset(
        t
        for t in tokens
        if len(t) >= 3
        and t not in _SKU_WORD_NOISE
        and not any(ch.isdigit() for ch in t)
    )


class _SkuLabelMatcher:
    """Matches extracted per-SKU sold labels against a tenant's Product catalog.

    Tier precedence (first unambiguous match wins; ambiguous collisions return None):
      1. Exact normalized full catalog name (and display-formatted name).
      2. Brand-stripped short name (full or size/container-stripped when unique).
      3. Unambiguous ``product_words`` match (exact word-set first, then maximal
         specific subset), narrowed strictly by numeric/size or pack/single cues
         only when that resolves to exactly one catalog SKU.

    A name that two product lines share is then settled by ``recaps.shared_names``:
    the line in the label, else the one line the recap leaves. When it stays open
    the answer is an id that is no product (:meth:`is_open`), so what was logged
    under that name is still there to be counted. ``catalog`` is every product of
    the brand: a label can name a line that has none of ``products``.
    """

    def __init__(
        self,
        products: list[Product],
        tenant_name: str,
        catalog: list[Product] | None = None,
    ) -> None:
        self.names = SharedNames(
            (p.id, p.name, getattr(getattr(p, "product_type", None), "name", ""))
            for p in catalog or products
        )
        self.tenant_name = tenant_name or ""
        self.brand_tokens = set(normalise(self.tenant_name).split())
        display_names = format_sku_name_map(
            {p.id: (p.name or "") for p in products if p.name},
            self.tenant_name,
        )

        self.exact_by_norm: dict[str, int] = {}
        self.short_by_norm: dict[str, int] = {}
        self.size_stripped_by_norm: dict[str, int] = {}
        self.words_to_pids: dict[frozenset[str], list[int]] = {}
        self.product_meta: dict[int, tuple[frozenset[str], frozenset[str], bool]] = {}

        def _put_unique(table: dict[str, int], key: str, pid: int) -> None:
            if not key:
                return
            existing = table.get(key)
            if existing is None:
                table[key] = pid
            elif existing != pid:
                table[key] = _AMBIGUOUS_SKU

        for p in products:
            if not p.name:
                continue
            full_norm = normalise(p.name)
            if not full_norm:
                continue
            self.exact_by_norm.setdefault(full_norm, p.id)

            disp_norm = normalise(display_names.get(p.id, ""))
            if disp_norm and disp_norm != full_norm:
                _put_unique(self.short_by_norm, disp_norm, p.id)

            tokens = full_norm.split()
            brand_stripped = _strip_leading_tokens(tokens, self.brand_tokens)
            brand_stripped_str = " ".join(brand_stripped)
            _put_unique(self.short_by_norm, brand_stripped_str, p.id)

            # Also strip brand tokens appearing anywhere when meaningful words remain.
            no_brand = [t for t in tokens if t not in self.brand_tokens]
            if no_brand and no_brand != brand_stripped:
                _put_unique(self.short_by_norm, " ".join(no_brand), p.id)

            size_stripped = _strip_size_and_container_tokens(brand_stripped)
            if size_stripped:
                _put_unique(self.size_stripped_by_norm, " ".join(size_stripped), p.id)

            p_words = _sku_distinctive_words(p.name, self.brand_tokens)
            if p_words:
                self.words_to_pids.setdefault(p_words, []).append(p.id)
            num_tokens = _numeric_unit_tokens(full_norm)
            is_pack = bool(_PACK_HINT_RE.search(p.name))
            self.product_meta[p.id] = (p_words, num_tokens, is_pack)

    def _disambiguate(
        self, candidate_pids: list[int], sku_label: str, full_field_name: str
    ) -> int | None:
        if len(candidate_pids) == 1:
            return candidate_pids[0]
        if not candidate_pids:
            return None

        ctx = f"{sku_label} {full_field_name}".strip()
        label_nums = _numeric_unit_tokens(normalise(sku_label))
        ctx_nums = _numeric_unit_tokens(normalise(ctx))
        nums = label_nums or ctx_nums

        pool = list(candidate_pids)
        if nums:
            num_hits = [
                pid for pid in pool if nums <= self.product_meta[pid][1]
            ]
            if len(num_hits) == 1:
                return num_hits[0]
            if num_hits:
                pool = num_hits

        wants_pack = bool(_PACK_HINT_RE.search(ctx))
        wants_single = bool(_SINGLE_HINT_RE.search(ctx)) and not wants_pack
        if wants_pack:
            pack_hits = [pid for pid in pool if self.product_meta[pid][2]]
            if len(pack_hits) == 1:
                return pack_hits[0]
        elif wants_single:
            single_hits = [pid for pid in pool if not self.product_meta[pid][2]]
            if len(single_hits) == 1:
                return single_hits[0]

        return None

    def is_open(self, pid: int) -> bool:
        """Whether an id stands for a shared name whose line is not known."""
        return pid in self.names.undecided_ids()

    def match(
        self,
        sku_label: str,
        *,
        full_field_name: str = "",
        label: str | None = None,
        recap: str = "",
        recap_lines: RecapLines | None = None,
    ) -> int | None:
        """The product ``sku_label`` names on ``recap``. ``label`` is the whole
        label, when the product line was cut off ``sku_label``."""
        if not self.names:
            return self._match_name(sku_label, full_field_name=full_field_name)
        label = label or sku_label
        written = self.names.read(label)
        if written is None or written.name not in self.names:
            pid = self._match_name(sku_label, full_field_name=full_field_name)
            name = self.names.shared_name(pid)
            if name is None:
                return pid
            if written is not None:
                # The label is another product's full name: 7.5mg, not 75mg.
                line = self.names.only_line(written.name)
                return self.names.product_ids(written.name, line)[0]
            written = self.names.written_line(label, name)
        line = (recap_lines or RecapLines(self.names)).settle(written, recap)
        in_line = self.names.product_ids(written.name, line)
        return in_line[0] if in_line else self.names.undecided_id(written.name)

    def _match_name(self, sku_label: str, *, full_field_name: str = "") -> int | None:
        cand_norm = normalise(sku_label)
        if not cand_norm:
            return None

        # Tier 1: Exact normalized full catalog name.
        exact_pid = self.exact_by_norm.get(cand_norm)
        if exact_pid is not None:
            return exact_pid

        # Tier 2: Brand-stripped & size-stripped unique short names.
        cand_tokens = cand_norm.split()
        cand_brand_stripped = _strip_leading_tokens(cand_tokens, self.brand_tokens)
        cand_brand_str = " ".join(cand_brand_stripped)
        for key in (cand_norm, cand_brand_str):
            pid = self.short_by_norm.get(key)
            if pid is not None and pid != _AMBIGUOUS_SKU:
                return pid

        cleaned_tokens = [
            t for t in cand_brand_stripped if t not in _SOLD_LABEL_STOPWORDS
        ]
        cleaned_str = " ".join(cleaned_tokens)
        if cleaned_str:
            pid = self.exact_by_norm.get(cleaned_str)
            if pid is not None:
                return pid
            pid = self.short_by_norm.get(cleaned_str)
            if pid is not None and pid != _AMBIGUOUS_SKU:
                return pid

        size_stripped = _strip_size_and_container_tokens(cleaned_tokens or cand_brand_stripped)
        size_stripped_str = " ".join(size_stripped)
        if size_stripped_str:
            pid = self.size_stripped_by_norm.get(size_stripped_str)
            if pid is not None and pid != _AMBIGUOUS_SKU:
                return pid

        # Tier 3: Unambiguous distinctive-word match.
        cand_words = _sku_distinctive_words(sku_label, self.brand_tokens)
        if not cand_words:
            return None

        exact_word_hits = self.words_to_pids.get(cand_words)
        if exact_word_hits:
            return self._disambiguate(exact_word_hits, sku_label, full_field_name)

        subset_hits: list[tuple[int, int]] = []  # (len(p_words), pid)
        for p_words, pids in self.words_to_pids.items():
            if p_words <= cand_words:
                for pid in pids:
                    subset_hits.append((len(p_words), pid))
        if subset_hits:
            max_len = max(wlen for wlen, _ in subset_hits)
            best_pids = [pid for wlen, pid in subset_hits if wlen == max_len]
            return self._disambiguate(best_pids, sku_label, full_field_name)

        return None


def _in_the_right_line(
    named: list[int],
    comment: str,
    recap: str,
    on_recap: set[int],
    recap_lines: RecapLines,
) -> list[int]:
    """The products a comment names, without those of another product line.

    "Loved the peach" spells the Peach of every line. It is about the line the
    comment names with it, else the one this demo had, else neither."""
    names = recap_lines.names
    lines: dict[str, str | None] = {}
    kept: list[int] = []
    for pid in named:
        name = names.shared_name(pid)
        if name is None:
            kept.append(pid)
            continue
        if name not in lines:
            lines[name] = names.line_beside(comment, name)
            if lines[name] is None:
                here = {
                    names.line_of(other)
                    for other in on_recap
                    if names.shared_name(other) == name
                }
                if len(here) == 1:
                    lines[name] = here.pop()
                elif not here:
                    lines[name] = recap_lines.line(name, recap)
        if names.line_of(pid) == lines[name]:
            kept.append(pid)
    return kept


_SKU_THEMES_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["themes"],
    "properties": {
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["category", "label", "sentiment", "comments", "quote"],
                "properties": {
                    "category": {"type": "string", "enum": list(THEME_CATEGORIES)},
                    "label": {"type": "string"},
                    "sentiment": {"type": "string", "enum": list(THEME_SENTIMENTS)},
                    "comments": {"type": "array", "items": {"type": "integer"}},
                    "quote": {"type": "integer"},
                },
            },
        }
    },
}

_SKU_THEMES_SYSTEM = (
    "You group shopper comments from in-store product sampling events for a single "
    "SKU into structured feedback themes. Use ONLY the numbered comments provided. "
    "Group related comments into up to 4 themes using categories: 'taste' (flavor, "
    "sweetness, refreshment), 'price' (price, value, promos), 'packaging' (can, "
    "bottle, design, shelf appeal), and 'appeal' (purchase intent, repeat interest). "
    "Set sentiment to 'positive', 'mixed', 'negative', or 'neutral'. In 'comments', "
    "list the 1-based numbers of matching comments. In 'quote', pick the single best "
    "1-based comment number representing that theme. Never invent numbers or quotes "
    "and never include any personal names or contact details."
)


@strawberry.type
class SkuRetailerPerformance:
    retailer_name: str
    demos_count: int
    samples_count: int
    units_sold: int
    units_per_demo: float | None = None
    conversion_pct: float | None = None


@strawberry.type
class SkuFeedbackTheme:
    category: str
    label: str
    sentiment: str
    mention_count: int
    quote: str | None = None


@strawberry.type
class SkuSampleQuote:
    text: str
    retailer_name: str | None = None
    state: str | None = None
    event_date: str | None = None


@strawberry.type
class SkuTrendPoint:
    week_start: str
    demos: int
    samples: int
    units_sold: int
    conversion_pct: float | None = None


@strawberry.type
class SkuScorecardItem:
    product_id: strawberry.ID
    product_name: str
    category: str
    image_url: str | None = None
    demos_count: int = 0
    samples_count: int = 0
    units_sold: int = 0
    units_per_demo: float | None = None
    conversion_pct: float | None = None
    # Always null and 0. No recap form asks who was new to the brand per
    # product; the demo's one answer would be given to everything poured there.
    first_time_pct: float | None = None
    conversion_sampled_base: int = 0
    first_time_base: int = 0
    themes_source: str = "none"
    top_retailers: list[SkuRetailerPerformance] = strawberry.field(default_factory=list)
    feedback_themes: list[SkuFeedbackTheme] = strawberry.field(default_factory=list)
    sample_quotes: list[SkuSampleQuote] = strawberry.field(default_factory=list)
    prior_demos_count: int | None = None
    prior_samples_count: int | None = None
    prior_units_sold: int | None = None
    prior_conversion_pct: float | None = None
    units_delta_pct: float | None = None
    conversion_delta_pp: float | None = None
    weekly_trend: list[SkuTrendPoint] = strawberry.field(default_factory=list)
    # ``product_name`` with its line in front when another line has the name too,
    # for texts and lists that do not show the category. Empty when it is the same.
    name_with_line: strawberry.Private[str] = ""
    # The ``source_hash`` of themes made from exactly the comments counted here.
    themes_key: strawberry.Private[str] = ""
    # What ``conversion_pct`` divides, and the demos behind it. Field events and
    # demos with nothing to divide by are in ``demos_count`` only.
    rated_units: strawberry.Private[float] = 0.0
    rated_base: strawberry.Private[float] = 0.0
    rated_demos: strawberry.Private[int | None] = None
    # For ``audit_sku_conversion``: demos whose units the rate leaves out, and
    # the rate with every demo in and only logged samples to divide by.
    unrated_demos: strawberry.Private[int] = 0
    conversion_pct_all_demos: strawberry.Private[float | None] = None


@strawberry.type
class TenantSkuScorecard:
    items: list[SkuScorecardItem]
    total_skus: int
    total_demos: int
    total_samples: int
    total_units_sold: int
    unattributed_units_sold: int = 0
    retailers: list[SkuRetailerPerformance] = strawberry.field(default_factory=list)
    start_date: str | None = None
    end_date: str | None = None


def _parse_iso_date(raw: str | None, field_name: str) -> date | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError as exc:
        raise GraphQLError(f"Invalid {field_name}; expected YYYY-MM-DD.") from exc


def _resolve_event_date(event_date, start_time, req_date) -> str | None:
    for dt in (event_date, start_time, req_date):
        if dt is None:
            continue
        if hasattr(dt, "date"):
            return dt.date().isoformat()
        if isinstance(dt, date):
            return dt.isoformat()
    return None


def _resolve_chain_name(
    *,
    aliases: dict[str, str],
    event_name: str | None,
    address: str | None,
    event_type: str | None,
    candidates: tuple[str | None, ...],
) -> str:
    for cand in candidates:
        cleaned = clean_store_display_name(cand, aliases, strip_store_number=True)
        if cleaned:
            return cleaned
    label, _kind = place_from_walkin_title(event_name, address, event_type)
    return clean_store_display_name(label, aliases, strip_store_number=True)


_TRAILING_BA_SIGNOFF_RE = re.compile(
    r"\s*[-–—]\s*"
    r"([A-Za-z][A-Za-z'\u2019.-]{0,30})"
    r"(?:\s+[A-Za-z]\.?)?"
    r"(?:\s*(?:,\s*BA|\(\s*BA\s*\)))?"
    r"\s*[.!?]*$",
    flags=re.IGNORECASE,
)


def _scrub_quote(
    raw, full_names: list[str], ba_tokens: set[str] | frozenset[str]
) -> str | None:
    text = _flatten(raw)
    if not text or not _HAS_LETTERS_RE.search(text):
        return None
    if text.casefold().strip(" .!-") in _EMPTY_ANSWERS:
        return None
    if _PAYMENT_OR_INTERNAL_RE.search(text):
        return None
    text = without_contact_details(_hide_names(text, full_names))
    text = _STREET_ADDRESS_RE.sub(_REMOVED, text)
    if _REMOVED in text:
        return None
    # Strip trailing BA sign-offs like "- Sarah", "— Jordan.", "— O’Connor.",
    # "— Jordan?", "— Jordan R.", "— Jordan, BA.", or "— Jordan (BA)".
    if ba_tokens:
        normalized_tokens = (
            ba_tokens
            if isinstance(ba_tokens, frozenset)
            else {tok.replace("\u2019", "'").casefold() for tok in ba_tokens}
        )
        m = _TRAILING_BA_SIGNOFF_RE.search(text)
        if m:
            candidate = (
                m.group(1).rstrip(".!?").replace("\u2019", "'").casefold()
            )
            if len(candidate) >= 2 and candidate in normalized_tokens:
                text = text[: m.start()].strip()
    if not text or not _HAS_LETTERS_RE.search(text):
        return None
    if len(text) > MAX_QUOTE_CHARS:
        text = clip_words(text, MAX_QUOTE_CHARS)
    return text


def _deterministic_themes(comments: list[dict]) -> tuple[str, list[SkuFeedbackTheme]]:
    if not comments:
        return "none", []
    matched: dict[str, list[dict]] = {cat: [] for cat in THEME_CATEGORIES}
    for row in comments:
        txt = row["text"]
        for cat, pat in _THEME_PATTERNS.items():
            if pat.search(txt):
                matched[cat].append(row)

    out: list[SkuFeedbackTheme] = []
    for cat in THEME_CATEGORIES:
        rows = matched[cat]
        if not rows:
            continue
        pos = sum(1 for r in rows if _POSITIVE_CUE_RE.search(r["text"]))
        neg = sum(1 for r in rows if _NEGATIVE_CUE_RE.search(r["text"]))
        if pos and neg:
            sentiment = "mixed"
        elif neg:
            sentiment = "negative"
        elif pos:
            sentiment = "positive"
        else:
            sentiment = "neutral"
        quote = clip_words(rows[0]["text"], MAX_THEME_QUOTE_CHARS)
        out.append(
            SkuFeedbackTheme(
                category=cat,
                label=THEME_LABELS[cat],
                sentiment=sentiment,
                mention_count=len(rows),
                quote=quote,
            )
        )
    out.sort(key=lambda item: (-item.mention_count, item.category))
    return ("deterministic" if out else "none"), out


def _persist_ai_themes_enabled() -> bool:
    """Persist AI SKU themes in Postgres across Cloud Run instances by default.

    Under pytest, defaults to False unless ``settings.SKU_SCORECARD_PERSIST_AI_THEMES``
    is explicitly enabled so tests calling ``cache.clear()`` stay isolated.
    """
    explicit = getattr(settings, "SKU_SCORECARD_PERSIST_AI_THEMES", None)
    if explicit is not None:
        return bool(explicit)
    return "PYTEST_CURRENT_TEST" not in os.environ


def _serialize_ai_themes(themes: list[SkuFeedbackTheme]) -> dict:
    return {
        "themes": [
            {
                "category": t.category,
                "label": t.label,
                "sentiment": t.sentiment,
                "mention_count": int(t.mention_count),
                "quote": t.quote,
            }
            for t in themes
        ]
    }


def _deserialize_ai_themes(payload: object) -> tuple[str, list[SkuFeedbackTheme]] | None:
    if not isinstance(payload, dict):
        return None
    raw_list = payload.get("themes")
    if not isinstance(raw_list, list) or not raw_list:
        return None
    out: list[SkuFeedbackTheme] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        cat = str(entry.get("category") or "").strip().lower()
        if cat not in THEME_CATEGORIES:
            continue
        sentiment = str(entry.get("sentiment") or "").strip().lower()
        if sentiment not in THEME_SENTIMENTS:
            sentiment = "neutral"
        label = " ".join(str(entry.get("label") or "").split())[:MAX_THEME_LABEL_CHARS] or THEME_LABELS[cat]
        try:
            count = int(entry.get("mention_count") or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        raw_quote = entry.get("quote")
        quote = str(raw_quote)[:MAX_THEME_QUOTE_CHARS] if isinstance(raw_quote, str) and raw_quote else None
        out.append(
            SkuFeedbackTheme(
                category=cat,
                label=label,
                sentiment=sentiment,
                mention_count=count,
                quote=quote,
            )
        )
    if not out:
        return None
    return "ai", out


def _ai_themes_for_sku(
    product_name: str,
    comments: list[dict],
    *,
    tenant_id: int | None = None,
) -> tuple[str, list[SkuFeedbackTheme]] | None:
    """The themes the model found, an empty list when it found none, or
    ``None`` when there was no answer."""
    capped = comments[:MAX_AI_COMMENTS_PER_SKU]
    numbered = "\n".join(
        f"{idx}. {row['text']}" for idx, row in enumerate(capped, start=1)
    )
    user_prompt = f"SKU: {product_name}\n\nCOMMENTS:\n{numbered}"
    try:
        raw = generate_json(
            _SKU_THEMES_SYSTEM,
            user_prompt,
            schema=_SKU_THEMES_SCHEMA,
            max_tokens=600,
            small=True,
            service_tier="flex",
            prompt_cache_key=f"spark:sku_themes:t{tenant_id or 0}",
            timeout=AI_CALL_TIMEOUT_SECONDS,
            reasoning_effort="low",
        )
    except AiUnavailable:
        return None
    except Exception:  # noqa: BLE001
        logger.exception("SKU scorecard AI themes failed for %s", product_name)
        return None
    if not isinstance(raw, dict):
        return None
    raw_themes = raw.get("themes")
    if not isinstance(raw_themes, list):
        return None

    by_cat: dict[str, SkuFeedbackTheme] = {}
    for entry in raw_themes:
        if not isinstance(entry, dict):
            continue
        cat = str(entry.get("category") or "").strip().lower()
        if cat not in THEME_CATEGORIES or cat in by_cat:
            continue
        sentiment = str(entry.get("sentiment") or "").strip().lower()
        if sentiment not in THEME_SENTIMENTS:
            sentiment = "neutral"
        indices: list[int] = []
        seen_idx: set[int] = set()
        for raw_idx in entry.get("comments") or []:
            if isinstance(raw_idx, bool):
                continue
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if 1 <= idx <= len(capped) and idx not in seen_idx:
                seen_idx.add(idx)
                indices.append(idx)
        if not indices:
            continue
        label = " ".join(str(entry.get("label") or "").split())[:MAX_THEME_LABEL_CHARS]
        if not label:
            label = THEME_LABELS[cat]
        q_idx = entry.get("quote")
        quote_text: str | None = None
        if isinstance(q_idx, int) and not isinstance(q_idx, bool) and 1 <= q_idx <= len(capped):
            quote_text = clip_words(capped[q_idx - 1]["text"], MAX_THEME_QUOTE_CHARS)
        else:
            quote_text = clip_words(capped[indices[0] - 1]["text"], MAX_THEME_QUOTE_CHARS)
        by_cat[cat] = SkuFeedbackTheme(
            category=cat,
            label=label,
            sentiment=sentiment,
            mention_count=len(indices),
            quote=quote_text,
        )
    if raw_themes and not by_cat:
        return None  # themes that fit none of the comments: not an answer to keep
    themes = sorted(by_cat.values(), key=lambda item: (-item.mention_count, item.category))
    return "ai", themes


def _ask_and_keep_themes(
    *,
    product_name: str,
    comments: list[dict],
    tenant_id: int,
    cache_key: str,
    source_hash: str,
    start_d: date | None,
    end_d: date | None,
    persist_db: bool,
) -> tuple[str, list[SkuFeedbackTheme]] | None:
    """Ask for one product's themes and save the answer, whether or not the
    page is still waiting for it."""
    answer = _ai_themes_for_sku(product_name, comments, tenant_id=tenant_id)
    if answer is None:
        return None
    if persist_db:
        try:
            TenantCommentInsight.objects.update_or_create(
                tenant_id=tenant_id,
                kind=KIND_SKU_THEMES,
                source_hash=source_hash,
                defaults={
                    "start_date": start_d,
                    "end_date": end_d,
                    "payload": _serialize_ai_themes(answer[1]),
                },
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "SKU scorecard theme store failed tenant=%s hash=%s", tenant_id, source_hash
            )
    themes = answer if answer[1] else _deterministic_themes(comments)
    cache.set(cache_key, themes, THEMES_CACHE_TTL_SECONDS)
    return themes


def _start_ai_themes(
    *, tenant_id: int, source_hash: str, persist_db: bool, **job
) -> Future | None:
    """Start asking for one product's themes, or ``None`` when every place is
    taken or these comments were asked about in the last ten minutes.

    If the server stops before the answer is in, nothing is saved and a view
    after those ten minutes asks again.
    """
    if not _AI_SLOTS.acquire(blocking=False):
        return None
    slots, future = _AI_SLOTS, None
    try:
        claim = f"sku-themes-asked:{tenant_id}:{source_hash}"
        if cache.add(claim, 1, AI_ASK_AGAIN_SECONDS) and (
            # The cache is this server's own; the counter is shared by all.
            not persist_db or hit(claim, 1, AI_ASK_AGAIN_SECONDS).allowed
        ):
            future = _AI_EXECUTOR.submit(
                fresh_db_connection(_ask_and_keep_themes),
                tenant_id=tenant_id,
                source_hash=source_hash,
                persist_db=persist_db,
                **job,
            )
            future.add_done_callback(lambda _done: slots.release())
        return future
    finally:
        if future is None:
            slots.release()


def _compute_scorecard_sync(
    *,
    tenant_id: int,
    tenant_name: str,
    start_d: date | None,
    end_d: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    product_ids: list[int] | None,
    limit: int,
    skip_ai_themes: bool = False,
    distributor_ids: list[int] | None = None,
) -> TenantSkuScorecard:
    api_key = "" if skip_ai_themes else (getattr(settings, "OPENAI_API_KEY", "") or "")
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict = {
        "tenant_name": tenant_name,
        "start": start_d.isoformat() if start_d else None,
        "end": end_d.isoformat() if end_d else None,
        "states": sorted({(s or "").strip().upper() for s in (states or []) if (s or "").strip()}),
        "chains": sorted({(c or "").strip().casefold() for c in (chains or []) if (c or "").strip()}),
        "product_ids": sorted(set(product_ids)) if product_ids is not None else None,
        "limit": int(limit),
        "ai": bool(api_key),
    }
    if norm_dist:
        cache_params["dist"] = norm_dist
    cache_state = {"ai_failed": False}
    return cached_tenant_report(
        # v3: the main dashboard's rate. v4: names two product lines share.
        "tenant_sku_scorecard_v4",
        tenant_id,
        cache_params,
        lambda: _compute_scorecard_uncached(
            tenant_id=tenant_id,
            tenant_name=tenant_name,
            start_d=start_d,
            end_d=end_d,
            states=states,
            chains=chains,
            product_ids=product_ids,
            limit=limit,
            cache_state=cache_state,
            skip_ai_themes=skip_ai_themes,
            distributor_ids=norm_dist or None,
        ),
        deepcopy_result=False,
        ttl=lambda _: (
            DEGRADED_REPORT_CACHE_TTL_SECONDS
            if cache_state["ai_failed"]
            else REPORT_CACHE_TTL_SECONDS
        ),
        domain="core_recaps",
    )


def _compute_scorecard_uncached(
    *,
    tenant_id: int,
    tenant_name: str,
    start_d: date | None,
    end_d: date | None,
    states: list[str] | None,
    chains: list[str] | None,
    product_ids: list[int] | None,
    limit: int,
    cache_state: dict[str, bool],
    skip_ai_themes: bool = False,
    distributor_ids: list[int] | None = None,
) -> TenantSkuScorecard:
    all_products = list(
        Product.objects.filter(tenant_id=tenant_id)
        .select_related("product_type")
        .order_by("id")
    )
    if not all_products:
        return TenantSkuScorecard(
            items=[],
            total_skus=0,
            total_demos=0,
            total_samples=0,
            total_units_sold=0,
            start_date=start_d.isoformat() if start_d else None,
            end_date=end_d.isoformat() if end_d else None,
        )

    product_by_id = {p.id: p for p in all_products}
    target_product_ids = (
        {pid for pid in product_ids if pid in product_by_id}
        if product_ids is not None
        else {
            pid
            for pid, p in product_by_id.items()
            if not _is_placeholder_sku_name(p.name)
        }
    )
    active_catalog = [
        p
        for p in all_products
        if p.name and (not _is_placeholder_sku_name(p.name) or p.id in target_product_ids)
    ]
    sku_matcher = _SkuLabelMatcher(active_catalog, tenant_name, all_products)
    catalog_keys = catalog_keys_for_products(active_catalog)
    valid_active_pids = {p.id for p in active_catalog}
    if not target_product_ids:
        return TenantSkuScorecard(
            items=[],
            total_skus=0,
            total_demos=0,
            total_samples=0,
            total_units_sold=0,
            start_date=start_d.isoformat() if start_d else None,
            end_date=end_d.isoformat() if end_d else None,
        )

    aliases = accepted_alias_map(tenant_id)
    chains = [chain_label(c, aliases) for c in chains or []]
    window = _inclusive_dates_to_window(start_d, end_d)
    st_q = recap_states_q(states)
    ch_legacy_q = recap_chains_q(chains, is_custom=False)
    ch_custom_q = recap_chains_q(chains, is_custom=True)

    custom_qs = _client_visible(
        CustomRecap.objects.filter(tenant_id=tenant_id),
        "event__",
        "",
        window,
    )
    legacy_qs = _client_visible(
        Recap.objects.filter(event__tenant_id=tenant_id),
        "event__",
        "",
        window,
    )
    if st_q is not None:
        custom_qs = custom_qs.filter(st_q)
        legacy_qs = legacy_qs.filter(st_q)
    if ch_custom_q is not None:
        custom_qs = custom_qs.filter(ch_custom_q)
    if ch_legacy_q is not None:
        legacy_qs = legacy_qs.filter(ch_legacy_q)
    dist_q = None
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        dist_q = recap_distributor_q(distributor_ids)
        custom_qs = custom_qs.filter(dist_q)
        legacy_qs = legacy_qs.filter(dist_q)

    recaps: dict[str, dict] = {}
    custom_ids: list[int] = []
    custom_template_ids: set[int] = set()
    legacy_ids: list[int] = []
    event_ids: set[int] = set()
    recap_ba_raw: dict[str, tuple[str, str, str]] = {}

    for row in custom_qs.values(
        "id",
        "event_id",
        "custom_recap_template_id",
        "event__date",
        "event__start_time",
        "event__request__date",
        "event__address",
        "event__name",
        "event__event_type__name",
        "event__state__code",
        "state__code",
        "retailer__name",
        "event__retailer__name",
        "event__request__retailer__name",
        "event__request__retailer_name",
        "typed_store_name",
        "total_engagements",
        "ambassador__user__first_name",
        "ambassador__user__last_name",
        "external_ba_name",
    ).iterator():
        rid = int(row["id"])
        key = f"C{rid}"
        eid = int(row["event_id"])
        tpl_id = row.get("custom_recap_template_id")
        if tpl_id:
            custom_template_ids.add(int(tpl_id))
        custom_ids.append(rid)
        event_ids.add(eid)
        state = (
            row.get("event__state__code")
            or row.get("state__code")
            or extract_state_code(row.get("event__address"))
            or ""
        ).upper()
        chain = _resolve_chain_name(
            aliases=aliases,
            event_name=row.get("event__name"),
            address=row.get("event__address"),
            event_type=row.get("event__event_type__name"),
            candidates=(
                row.get("retailer__name"),
                row.get("event__retailer__name"),
                row.get("event__request__retailer__name"),
                row.get("event__request__retailer_name"),
                row.get("typed_store_name"),
            ),
        )
        recaps[key] = {
            "kind": "custom",
            "id": rid,
            "event_id": eid,
            "event_date": _resolve_event_date(
                row.get("event__date"),
                row.get("event__start_time"),
                row.get("event__request__date"),
            ),
            "state": state or None,
            "chain": chain,
            "total_engagements": int(row.get("total_engagements") or 0),
            "legacy_sold": 0,
        }
        recap_ba_raw[key] = (
            row.get("ambassador__user__first_name") or "",
            row.get("ambassador__user__last_name") or "",
            row.get("external_ba_name") or "",
        )

    for row in legacy_qs.values(
        "id",
        "event_id",
        "event__date",
        "event__start_time",
        "event__request__date",
        "event__address",
        "event__name",
        "event__event_type__name",
        "event__state__code",
        "state__code",
        "retailer__name",
        "event__retailer__name",
        "event__request__retailer__name",
        "event__request__retailer_name",
        "total_engagements",
        "products_sold",
        "ambassador__user__first_name",
        "ambassador__user__last_name",
        "external_ba_name",
    ).iterator():
        rid = int(row["id"])
        key = f"L{rid}"
        eid = int(row["event_id"])
        legacy_ids.append(rid)
        event_ids.add(eid)
        state = (
            row.get("event__state__code")
            or row.get("state__code")
            or extract_state_code(row.get("event__address"))
            or ""
        ).upper()
        chain = _resolve_chain_name(
            aliases=aliases,
            event_name=row.get("event__name"),
            address=row.get("event__address"),
            event_type=row.get("event__event_type__name"),
            candidates=(
                row.get("retailer__name"),
                row.get("event__retailer__name"),
                row.get("event__request__retailer__name"),
                row.get("event__request__retailer_name"),
            ),
        )
        recaps[key] = {
            "kind": "legacy",
            "id": rid,
            "event_id": eid,
            "event_date": _resolve_event_date(
                row.get("event__date"),
                row.get("event__start_time"),
                row.get("event__request__date"),
            ),
            "state": state or None,
            "chain": chain,
            "total_engagements": int(row.get("total_engagements") or 0),
            "legacy_sold": max(0, int(row.get("products_sold") or 0)),
        }
        recap_ba_raw[key] = (
            row.get("ambassador__user__first_name") or "",
            row.get("ambassador__user__last_name") or "",
            row.get("external_ba_name") or "",
        )

    if not recaps:
        return TenantSkuScorecard(
            items=[],
            total_skus=0,
            total_demos=0,
            total_samples=0,
            total_units_sold=0,
            start_date=start_d.isoformat() if start_d else None,
            end_date=end_d.isoformat() if end_d else None,
        )

    names = sku_matcher.names
    recap_lines = RecapLines(names, custom_ids, legacy_ids)

    # Structured product samples per (recap_key, product_id).
    recap_sku_samples: dict[str, dict[int, int]] = {}
    if custom_ids:
        for rid, pid, qty in (
            CustomRecapProductSample.objects.filter(
                custom_recap_id__in=custom_ids, quantity__gt=0
            )
            .values_list("custom_recap_id", "product_id", "quantity")
            .iterator()
        ):
            rkey = f"C{rid}"
            sku_map = recap_sku_samples.setdefault(rkey, {})
            sku_map[int(pid)] = sku_map.get(int(pid), 0) + int(qty)

    if legacy_ids:
        for rid, pid, qty in (
            ProductSamples.objects.filter(recap_id__in=legacy_ids, quantity__gt=0)
            .values_list("recap_id", "product_id", "quantity")
            .iterator()
        ):
            rkey = f"L{rid}"
            sku_map = recap_sku_samples.setdefault(rkey, {})
            sku_map[int(pid)] = sku_map.get(int(pid), 0) + int(qty)

    # Custom recap field values: sold lines, sampled-SKU pickers, sample base,
    # and comments.
    recap_sku_sold: dict[str, dict[int, int]] = {}
    recap_choice_skus: dict[str, set[int]] = {}
    recap_sold_total: dict[str, int] = {}
    recap_unmatched_sold: dict[str, int] = {}
    recap_sample_base: dict[str, int] = {}
    form_answers: list[tuple[int, int, str | None]] = []
    staged_custom_comments: list[tuple[int, str]] = []
    staged_legacy_comments: list[tuple[int, tuple[str | None, ...]]] = []

    if custom_ids:
        confirmed = _confirmed_metrics_for(tenant_id)
        field_q = Q(custom_recap_template__tenant_id=tenant_id)
        if custom_template_ids:
            field_q |= Q(custom_recap_template_id__in=list(custom_template_ids))
        if confirmed:
            field_q |= Q(id__in=list(confirmed))

        kpi_tagged_by_fid: dict[int, str] = {}
        comment_fids: set[int] = set()
        sampled_sku_fids: set[int] = set()

        for fid, fname, ftype_name, foptions in CustomField.objects.filter(field_q).values_list(
            "id", "name", "custom_field_type__name", "options"
        ):
            fid_int = int(fid)
            fname_str = fname or ""
            if (
                _CUSTOM_KPI_NAME_RE.search(fname_str)
                or _EXTRA_SOLD_CONTAINER_RE.search(fname_str)
                or fid_int in confirmed
            ):
                kpi_tagged_by_fid[fid_int] = metric_mapping.tag_name(
                    fname_str, fid_int, confirmed
                )
            if not _BA_NAME_FIELD_RE.search(fname_str) and is_comment_field(fname_str):
                comment_fids.add(fid_int)
            if fid_int not in confirmed and _is_sampled_sku_field(
                fname_str, ftype_name, foptions, catalog_keys
            ):
                sampled_sku_fids.add(fid_int)

        wanted_fids = set(kpi_tagged_by_fid) | comment_fids | sampled_sku_fids
        kpi_pairs_by_recap: dict[int, list[tuple[str | None, str | None]]] = {}

        if wanted_fids:
            # Avoid SQL `.order_by("id")` so PostgreSQL always uses B-tree index
            # scans on `custom_recap_id` instead of scanning `recaps_customfieldvalue_pkey`.
            cfv_rows = list(
                CustomFieldValue.objects.filter(
                    custom_recap_id__in=custom_ids,
                    custom_field_id__in=list(wanted_fids),
                ).values_list("id", "custom_recap_id", "custom_field_id", "value")
            )
            cfv_rows.sort(key=lambda r: r[0])
            form_answers = [row[1:] for row in cfv_rows]
            for _cfv_id, rid, fid, val in cfv_rows:
                rid_int = int(rid)
                fid_int = int(fid)
                if fid_int in kpi_tagged_by_fid:
                    kpi_pairs_by_recap.setdefault(rid_int, []).append(
                        (kpi_tagged_by_fid[fid_int], val)
                    )
                if fid_int in comment_fids and val and val.strip():
                    staged_custom_comments.append((rid_int, val))
                if fid_int in sampled_sku_fids and val and val.strip():
                    matched_choice = _parse_sampled_sku_pids(
                        val,
                        sku_matcher,
                        valid_active_pids,
                        recap=f"C{rid_int}",
                        recap_lines=recap_lines,
                    )
                    if matched_choice:
                        recap_choice_skus.setdefault(f"C{rid_int}", set()).update(
                            matched_choice
                        )

        for rid in custom_ids:
            rkey = f"C{rid}"
            pairs = kpi_pairs_by_recap.get(rid, [])
            sold_lines = _sold_unit_lines(pairs)
            sold_val = sum(u for _, u in sold_lines) if sold_lines else None
            if sold_val is not None and sold_val > 0:
                recap_sold_total[rkey] = int(sold_val)

            # Match per-SKU sold lines across real template shapes (Units/Cans/
            # Packs/Bottles/Cases sold: <SKU>, ... - <SKU>, <SKU> cans/packs
            # sold, plus staff-confirmed metric_mapping sold fields naming a SKU).
            unmatched_non_rollup = 0
            for fname, units in sold_lines:
                if units <= 0:
                    continue
                fname_str = str(fname or "")
                is_confirmed_sold = (
                    metric_mapping.confirmed_metric_of(fname)
                    in metric_mapping.SOLD_METRICS
                )
                sku_label = _extract_sold_sku_label(
                    fname_str,
                    is_confirmed_sold=is_confirmed_sold,
                    from_sold_lines=True,
                )
                matched_pid = (
                    sku_matcher.match(
                        sku_label,
                        full_field_name=fname_str,
                        recap=rkey,
                        recap_lines=recap_lines,
                    )
                    if sku_label
                    else None
                )
                if matched_pid is not None:
                    smap = recap_sku_sold.setdefault(rkey, {})
                    smap[matched_pid] = smap.get(matched_pid, 0) + int(units)
                elif not _SOLD_ROLLUP_RE.search(fname_str):
                    unmatched_non_rollup += int(units)

            # Fallback scan: if a recap had both a generic cans/packs field and
            # explicit per-SKU Bottles/Cases/Units sold lines that _sold_unit_lines
            # bypassed due to cans/packs precedence, extract those explicit lines too.
            if rkey not in recap_sku_sold:
                for fname, raw_val in pairs:
                    if not fname:
                        continue
                    confirmed_metric = metric_mapping.confirmed_metric_of(fname)
                    if (
                        confirmed_metric is not None
                        and confirmed_metric not in metric_mapping.SOLD_METRICS
                    ):
                        continue
                    is_confirmed_sold = confirmed_metric in metric_mapping.SOLD_METRICS
                    fname_str = str(fname)
                    sku_label = _extract_sold_sku_label(
                        fname_str,
                        is_confirmed_sold=is_confirmed_sold,
                        from_sold_lines=False,
                    )
                    if not sku_label:
                        continue
                    parsed_units = (
                        _parse_recap_int(raw_val)
                        if (not is_confirmed_sold or _is_clean_count(raw_val))
                        else None
                    )
                    if parsed_units is None or parsed_units <= 0:
                        continue
                    matched_pid = sku_matcher.match(
                        sku_label,
                        full_field_name=fname_str,
                        recap=rkey,
                        recap_lines=recap_lines,
                    )
                    if matched_pid is not None:
                        smap = recap_sku_sold.setdefault(rkey, {})
                        smap[matched_pid] = smap.get(matched_pid, 0) + int(parsed_units)
                if rkey in recap_sku_sold:
                    prev_sold_total = recap_sold_total.get(rkey, 0)
                    explicit_sum = sum(recap_sku_sold[rkey].values())
                    recap_sold_total[rkey] = max(prev_sold_total, explicit_sum)
                    unmatched_non_rollup = max(0, prev_sold_total - explicit_sum)

            if rkey in recap_sku_sold and unmatched_non_rollup > 0:
                recap_unmatched_sold[rkey] = unmatched_non_rollup

            base = _conversion_sample_base_from_fields(pairs)
            if base is None:
                base = recaps[rkey]["total_engagements"] or sum(
                    recap_sku_samples.get(rkey, {}).values()
                )
            recap_sample_base[rkey] = max(0, int(base or 0))

    if legacy_ids:
        eng_by_recap: dict[int, int] = {}
        for rid, total_c in ConsumerEngagements.objects.filter(
            recap_id__in=legacy_ids
        ).values_list("recap_id", "total_consumer"):
            eng_by_recap[int(rid)] = eng_by_recap.get(int(rid), 0) + max(
                0, int(total_c or 0)
            )
        for rid in legacy_ids:
            rkey = f"L{rid}"
            if recaps[rkey]["legacy_sold"] > 0:
                recap_sold_total[rkey] = recaps[rkey]["legacy_sold"]
            base = eng_by_recap.get(rid, 0) or recaps[rkey]["total_engagements"] or sum(
                recap_sku_samples.get(rkey, {}).values()
            )
            recap_sample_base[rkey] = max(0, int(base or 0))

    # Determine SKUs featured per recap BEFORE querying AmbassadorEvent / scrubbing quotes.
    recap_skus: dict[str, set[int]] = {}
    for rkey, smap in recap_sku_samples.items():
        for pid in smap:
            recap_skus.setdefault(rkey, set()).add(pid)
    for rkey, smap in recap_sku_sold.items():
        sampled = {*recap_sku_samples.get(rkey, ()), *recap_choice_skus.get(rkey, ())}
        for pid in names.sold_beside(smap, sampled):
            recap_skus.setdefault(rkey, set()).add(pid)
    for rkey, cset in recap_choice_skus.items():
        for pid in cset:
            recap_skus.setdefault(rkey, set()).add(pid)

    real_pids = {
        pid for pid, p in product_by_id.items() if not _is_placeholder_sku_name(p.name)
    }
    # What the main dashboard's rate counts at each demo, split by product.
    # Every product poured takes its share, on this page or not, so a product
    # has the same rate with and without a product filter.
    rate_rows = recap_conversion_rows(legacy_qs, custom_qs, form_answers)
    rate_parts = {
        rkey: _rate_parts(
            rate_rows.get(rkey),
            real=real_pids,
            poured=recap_sku_samples.get(rkey, {}),
            picked=recap_choice_skus.get(rkey, set()),
            sold=recap_sku_sold.get(rkey, {}),
            unsure=names.unsure_beside(recap_sku_sold.get(rkey, {})),
        )
        for rkey in recap_skus
    }

    legacy_ids_with_skus = [rid for rid in legacy_ids if f"L{rid}" in recap_skus]
    if legacy_ids_with_skus:
        fb_rows = list(
            ConsumerFeedback.objects.filter(recap_id__in=legacy_ids_with_skus).values_list(
                "id",
                "recap_id",
                "quotes",
                "positive_stories",
                "feedback",
                "reasons_to_decline",
            )
        )
        fb_rows.sort(key=lambda r: r[0], reverse=True)
        for _fb_id, rid, quotes, stories, feedback, decline in fb_rows:
            if quotes or stories or feedback or decline:
                staged_legacy_comments.append(
                    (int(rid), (quotes, stories, feedback, decline))
                )

    staged_custom_comments = [
        (rid_int, val)
        for rid_int, val in staged_custom_comments
        if f"C{rid_int}" in recap_skus
    ]

    # Only load AmbassadorEvent BA names for events that actually carry comments on SKU recaps.
    comment_recap_keys: set[str] = {f"C{rid}" for rid, _ in staged_custom_comments} | {
        f"L{rid}" for rid, _ in staged_legacy_comments
    }
    raw_comments: list[tuple[str, str, str]] = []  # (recap_key, event_date, text)

    if comment_recap_keys:
        comment_event_ids = {recaps[rkey]["event_id"] for rkey in comment_recap_keys}
        booked_by_event: dict[int, list[str]] = {}
        for eid, first, last in AmbassadorEvent.objects.filter(
            event_id__in=comment_event_ids
        ).values_list(
            "event_id", "ambassador__user__first_name", "ambassador__user__last_name"
        ):
            name = _full_name(first, last)
            if name:
                booked_by_event.setdefault(int(eid), []).append(name)

        recap_ba_names: dict[str, tuple[list[str], frozenset[str]]] = {}
        for rkey in comment_recap_keys:
            rmeta = recaps[rkey]
            first, last, external = recap_ba_raw.get(rkey, ("", "", ""))
            names_set: set[str] = set()
            for nm in (
                _full_name(first, last),
                external.strip(),
                *booked_by_event.get(rmeta["event_id"], []),
            ):
                if nm:
                    names_set.add(nm)
            tokens_set: set[str] = set()
            for nm in names_set:
                for part in nm.split():
                    if len(part) >= 2:
                        tokens_set.add(part.replace("\u2019", "'").casefold())
            ordered = sorted(names_set, key=len, reverse=True)
            recap_ba_names[rkey] = (ordered, frozenset(tokens_set))

        # Custom recap comments (newest id first).
        for rid_int, val in reversed(staged_custom_comments):
            rkey = f"C{rid_int}"
            full_names, tokens = recap_ba_names[rkey]
            cleaned = _scrub_quote(val, full_names, tokens)
            if cleaned:
                raw_comments.append((rkey, recaps[rkey]["event_date"] or "", cleaned))

        for rid_int, vals in staged_legacy_comments:
            rkey = f"L{rid_int}"
            full_names, tokens = recap_ba_names[rkey]
            for val in vals:
                if not val:
                    continue
                cleaned = _scrub_quote(val, full_names, tokens)
                if cleaned:
                    raw_comments.append(
                        (rkey, recaps[rkey]["event_date"] or "", cleaned)
                    )

    # A shared name whose line stays open is counted like a product, so the
    # brand's totals keep its demos, samples and units and the products beside
    # it get none of them. It is never shown as one: see ``active_pids``.
    open_pids = names.undecided_ids() if product_ids is None else frozenset()
    sku_stats: dict[int, dict] = {}
    for pid in (*target_product_ids, *open_pids):
        sku_stats[pid] = {
            "event_ids": set(),
            "samples": 0,
            "sold": 0,
            "conv_sold": 0.0,
            "conv_base": 0.0,
            "rated_event_ids": set(),
            "all_sold": 0.0,  # every demo's units and base, before the rule below
            "all_base": 0.0,
            "unrated_event_ids": set(),
            "retailers": {},  # chain_key -> {name, event_ids, samples, sold, conv_sold, conv_base}
            "comments": [],
            "weeks": {},  # week_start_iso -> {event_ids, samples, sold, conv_sold, conv_base}
        }

    from datetime import timedelta as _td

    for rkey, pids_on_recap in recap_skus.items():
        active_on_recap = [p for p in sorted(pids_on_recap) if p in sku_stats]
        if not active_on_recap:
            continue
        rmeta = recaps[rkey]
        eid = rmeta["event_id"]
        ev_date_str = rmeta.get("event_date") or ""
        week_iso = ""
        if ev_date_str:
            try:
                ev_d = date.fromisoformat(ev_date_str[:10])
                week_iso = (ev_d - _td(days=ev_d.weekday())).isoformat()
            except ValueError:
                week_iso = ""
        chain = rmeta["chain"]
        ckey = alias_key(chain) if chain else ""
        explicit_sold_map = recap_sku_sold.get(rkey, {})
        has_explicit_sold = bool(explicit_sold_map)
        single_sku = len(active_on_recap) == 1
        raw_samples_map = recap_sku_samples.get(rkey, {})
        sum_structured_samples = sum(raw_samples_map.get(p, 0) for p in active_on_recap)
        has_structured_samples = sum_structured_samples > 0
        r_base = recap_sample_base.get(rkey, 0)
        r_sold = recap_sold_total.get(rkey, 0)
        explicit_active_sold = sum(explicit_sold_map.get(p, 0) for p in active_on_recap)
        n_active = len(active_on_recap)
        unsure = names.unsure_beside(explicit_sold_map)

        for idx, pid in enumerate(active_on_recap):
            st = sku_stats[pid]
            st["event_ids"].add(eid)
            if has_structured_samples:
                samples_qty = raw_samples_map.get(pid, 0)
            elif r_base > 0:
                q_s, rem_s = divmod(r_base, n_active)
                samples_qty = q_s + (1 if idx < rem_s else 0)
            else:
                samples_qty = 0
            st["samples"] += samples_qty

            # Strict direct unitsSold: explicit per-SKU lines first, single-SKU
            # fallback only — never splitting multi-SKU combined totals into unitsSold.
            if has_explicit_sold:
                sold_qty = explicit_sold_map.get(pid, 0)
            elif single_sku:
                sold_qty = r_sold
            else:
                sold_qty = 0
            st["sold"] += sold_qty

            # The rate before it followed the main dashboard, kept only for
            # ``audit_sku_conversion`` to show next to the new one:
            # - Single-SKU demos: take max(samples_qty, r_base) so shelf-can counts
            #   never inflate conversion above 100%.
            # - Multi-SKU demos with explicit per-SKU sold lines: use structured
            #   samples per SKU (scaling r_base when structured counts logged cans
            #   opened < sold), or equal r_base share when only choice pills exist.
            # - Multi-SKU demos with combined event totals only: weight the event's
            #   sales and sample base by each SKU's sample share so every active SKU
            #   gets an honest conversion rate instead of dropping or corrupting
            #   denominators on solo+multi SKUs.
            old_sold = 0.0
            old_base = 0.0
            if single_sku:
                old_sold = float(sold_qty)
                old_base = float(max(samples_qty, r_base))
            elif has_explicit_sold:
                old_sold = float(sold_qty)
                if has_structured_samples:
                    if sum_structured_samples < explicit_active_sold and r_base >= explicit_active_sold:
                        old_base = float(r_base) * (
                            raw_samples_map.get(pid, 0) / float(sum_structured_samples)
                        )
                    else:
                        old_base = float(raw_samples_map.get(pid, 0))
                elif r_base > 0:
                    old_base = float(r_base) / float(n_active)
            else:
                eff_base = max(r_base, sum_structured_samples)
                if eff_base > 0:
                    share = (
                        raw_samples_map.get(pid, 0) / float(sum_structured_samples)
                        if has_structured_samples
                        else (1.0 / float(n_active))
                    )
                    old_sold = float(r_sold) * share
                    old_base = float(eff_base) * share

            st["all_sold"] += old_sold
            st["all_base"] += old_base

            conv_sold_add, conv_base_add = 0.0, 0.0
            if pid in rate_parts[rkey]:
                conv_sold_add, conv_base_add = rate_parts[rkey][pid]
                st["rated_event_ids"].add(eid)
            elif old_sold > 0 or pid in unsure:
                st["unrated_event_ids"].add(eid)
            st["conv_sold"] += conv_sold_add
            st["conv_base"] += conv_base_add

            if week_iso:
                wb = st["weeks"].setdefault(
                    week_iso,
                    {
                        "event_ids": set(),
                        "samples": 0,
                        "sold": 0,
                        "conv_sold": 0.0,
                        "conv_base": 0.0,
                    },
                )
                wb["event_ids"].add(eid)
                wb["samples"] += samples_qty
                wb["sold"] += sold_qty
                wb["conv_sold"] += conv_sold_add
                wb["conv_base"] += conv_base_add

            if ckey:
                ret = st["retailers"].setdefault(
                    ckey,
                    {
                        "retailer_name": chain,
                        "event_ids": set(),
                        "samples": 0,
                        "sold": 0,
                        "conv_sold": 0.0,
                        "conv_base": 0.0,
                    },
                )
                ret["event_ids"].add(eid)
                ret["samples"] += samples_qty
                ret["sold"] += sold_qty
                ret["conv_sold"] += conv_sold_add
                ret["conv_base"] += conv_base_add

    # Precompile product name matchers once (exact parity with comment_insights.names_product
    # without repeating NFKD unicode normalization + 6 regexes per comment x product pair).
    compiled_products: list[tuple[int, str, str, frozenset[str]]] = []
    if raw_comments:
        for p in all_products:
            if not p.name:
                continue
            p_norm = normalise(p.name)
            if not p_norm:
                continue
            compiled_products.append(
                (
                    p.id,
                    f" {p_norm} ",
                    p_norm.replace(" ", ""),
                    frozenset(product_words(p.name, tenant_name)),
                )
            )

    # Attribute comments to SKUs (newest event first).
    raw_comments.sort(key=lambda item: item[1], reverse=True)
    seen_sku_comment: set[tuple[int, str]] = set()
    for rkey, ev_date, text in raw_comments:
        pids_on_recap = recap_skus.get(rkey, set())
        if not pids_on_recap:
            continue
        norm_text = normalise(text)
        rmeta = recaps[rkey]
        if norm_text:
            padded_comment = f" {norm_text} "
            comment_words = set(norm_text.split())
            named_all = [
                pid
                for pid, p_spaced, p_nospace, p_words in compiled_products
                if p_spaced in padded_comment
                or p_nospace in comment_words
                or (p_words and p_words <= comment_words)
            ]
        else:
            named_all = []
        if named_all and names:
            named_all = _in_the_right_line(
                named_all, norm_text, rkey, pids_on_recap, recap_lines
            )
            assigned = [pid for pid in named_all if pid in sku_stats]
            explicit_match = True
        elif named_all:
            assigned = [pid for pid in named_all if pid in sku_stats]
            explicit_match = True
        elif len(pids_on_recap) == 1:
            only_pid = next(iter(pids_on_recap))
            assigned = [only_pid] if only_pid in sku_stats else []
            explicit_match = False
        else:
            assigned = []
            explicit_match = False

        for pid in assigned:
            dedup_key = (pid, text.casefold())
            if dedup_key in seen_sku_comment:
                continue
            seen_sku_comment.add(dedup_key)
            sku_stats[pid]["comments"].append(
                {
                    "text": text,
                    "retailer_name": rmeta["chain"] or None,
                    "state": rmeta["state"],
                    "event_date": ev_date or None,
                    "explicit": explicit_match,
                }
            )

    # Filter to SKUs with actual activity (samples, demos, or units sold) and rank.
    active_pids = [
        pid
        for pid, st in sku_stats.items()
        if pid not in open_pids
        and (st["event_ids"] or st["samples"] > 0 or st["sold"] > 0)
    ]
    display_name_by_pid = _format_sku_display_names(
        active_pids, product_by_id, tenant_name
    )
    active_pids.sort(
        key=lambda pid: (
            -sku_stats[pid]["sold"],
            -sku_stats[pid]["samples"],
            -len(sku_stats[pid]["event_ids"]),
            display_name_by_pid.get(pid, product_by_id[pid].name or "").casefold(),
        )
    )

    total_skus = len(active_pids)
    all_demo_events: set[int] = set()
    total_samples = 0
    total_units_sold = 0
    for pid in active_pids:
        st = sku_stats[pid]
        all_demo_events.update(st["event_ids"])
        total_samples += st["samples"]
        total_units_sold += st["sold"]
    for pid in open_pids:
        # Its units go to ``unattributed_units_sold`` below.
        all_demo_events.update(sku_stats[pid]["event_ids"])
        total_samples += sku_stats[pid]["samples"]

    # Units sold logged on approved recaps in this window that could not be
    # attributed to an active SKU (e.g. multi-SKU demos with only an aggregate
    # total or recaps without per-SKU rows), so the UI can reconcile against
    # the Program report tab.
    active_pid_set = set(active_pids) | open_pids
    total_window_sold = 0
    for rkey in recaps:
        explicit_map = recap_sku_sold.get(rkey)
        if explicit_map:
            total_window_sold += (
                sum(qty for pid, qty in explicit_map.items() if pid in active_pid_set)
                + recap_unmatched_sold.get(rkey, 0)
            )
        else:
            pids_here = recap_skus.get(rkey, set())
            if pids_here and not (pids_here & active_pid_set):
                # Recap featured only retired placeholder SKUs (e.g. Nonactive) or
                # out-of-filter productIds — omit from unattributed count.
                continue
            total_window_sold += recap_sold_total.get(rkey, 0)
    unattributed_units_sold = (
        max(0, total_window_sold - total_units_sold) if product_ids is None else 0
    )

    # Window-level retailer rollup across all approved recaps (including
    # multi-SKU combined-total recaps without a per-SKU split), so Top Retailers
    # on Conversion % and Units Sold reflects every banner in the window.
    window_retailers: dict[str, dict] = {}
    for rkey, rmeta in recaps.items():
        chain = rmeta["chain"]
        if not chain:
            continue
        pids_here = recap_skus.get(rkey, set())
        if product_ids is not None and not (pids_here & target_product_ids):
            continue
        if pids_here and not (pids_here & active_pid_set):
            continue
        explicit_map = recap_sku_sold.get(rkey)
        if explicit_map:
            rec_sold = sum(
                qty for pid, qty in explicit_map.items() if pid in active_pid_set
            ) + (recap_unmatched_sold.get(rkey, 0) if product_ids is None else 0)
        else:
            rec_sold = recap_sold_total.get(rkey, 0)
        rec_samples = max(
            recap_sample_base.get(rkey, 0),
            sum(
                qty
                for pid, qty in recap_sku_samples.get(rkey, {}).items()
                if pid in active_pid_set
            ),
        )
        ckey = alias_key(chain)
        wr = window_retailers.setdefault(
            ckey,
            {
                "retailer_name": chain,
                "event_ids": set(),
                "samples": 0,
                "sold": 0,
                "conv_sold": 0.0,
                "conv_base": 0.0,
            },
        )
        wr["event_ids"].add(rmeta["event_id"])
        wr["samples"] += rec_samples
        wr["sold"] += rec_sold
        if product_ids is None:
            # The whole demo, as the main dashboard counts this retailer.
            if rkey in rate_rows:
                wr["conv_sold"] += rate_rows[rkey]["units"]
                wr["conv_base"] += rate_rows[rkey]["base"]
        else:
            for pid, (part_sold, part_base) in rate_parts.get(rkey, {}).items():
                if pid in active_pid_set:
                    wr["conv_sold"] += part_sold
                    wr["conv_base"] += part_base

    window_retailer_rows = sorted(
        window_retailers.values(),
        key=lambda r: (
            -r["sold"],
            -len(r["event_ids"]),
            -r["samples"],
            r["retailer_name"].casefold(),
        ),
    )[:MAX_LIMIT]
    scorecard_retailers = [
        SkuRetailerPerformance(
            retailer_name=r["retailer_name"],
            demos_count=len(r["event_ids"]),
            samples_count=r["samples"],
            units_sold=r["sold"],
            units_per_demo=(
                round(r["sold"] / len(r["event_ids"]), 1) if r["event_ids"] else None
            ),
            conversion_pct=_float_conversion_pct(r["conv_sold"], r["conv_base"]),
        )
        for r in window_retailer_rows
    ]

    shown_pids = active_pids[:limit]

    # Resolve feedbackThemes: LocMemCache -> durable Postgres TenantCommentInsight
    # -> OPENAI_MODEL_SMALL (reasoning_effort="low"), which saves its answer even
    # when the page has stopped waiting -> instant deterministic fallback.
    api_key = "" if skip_ai_themes else (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    ai_flag = "1" if api_key else "0"
    persist_db = bool(api_key) and _persist_ai_themes_enabled()
    theme_results: dict[int, tuple[str, list[SkuFeedbackTheme]]] = {}
    themes_keys: dict[int, str] = {}
    db_candidates: list[tuple[int, list[dict], str, str]] = []

    for pid in shown_pids:
        comments = sku_stats[pid]["comments"]
        if not comments:
            theme_results[pid] = ("none", [])
            continue
        digest = hashlib.sha256(
            "\n".join(c["text"] for c in comments[:MAX_AI_COMMENTS_PER_SKU]).encode(
                "utf-8"
            )
        ).hexdigest()[:28]
        source_hash = themes_keys[pid] = f"v2:{pid}:{digest}"
        # The rule-based themes read every comment, not only the first ones.
        every_comment = hashlib.sha256(
            "\n".join(c["text"] for c in comments).encode("utf-8")
        ).hexdigest()[:28]
        cache_key = (
            f"sku_scorecard_themes:v2:{ai_flag}:{tenant_id}:{pid}:{every_comment}"
        )
        cached = cache.get(cache_key)
        if cached is not None:
            theme_results[pid] = cached
            continue
        if api_key and len(comments) >= 3:
            db_candidates.append((pid, comments, cache_key, source_hash))
        else:
            det = _deterministic_themes(comments)
            cache.set(cache_key, det, THEMES_CACHE_TTL_SECONDS)
            theme_results[pid] = det

    stored_by_hash: dict[str, object] = {}
    if persist_db and db_candidates:
        try:
            stored_by_hash = dict(
                TenantCommentInsight.objects.filter(
                    tenant_id=tenant_id,
                    kind=KIND_SKU_THEMES,
                    source_hash__in=[sh for _, _, _, sh in db_candidates],
                ).values_list("source_hash", "payload")
            )
        except Exception:  # noqa: BLE001
            logger.debug("SKU scorecard DB theme lookup skipped tenant=%s", tenant_id)

    ai_pending: list[tuple[int, str, list[dict], str, str]] = []
    for pid, comments, cache_key, source_hash in db_candidates:
        if source_hash in stored_by_hash:
            deserialized = _deserialize_ai_themes(stored_by_hash[source_hash])
            if stored_by_hash[source_hash] == _serialize_ai_themes([]):
                # Asked, and the model found no theme in these comments.
                deserialized = _deterministic_themes(comments)
            if deserialized is not None:
                cache.set(cache_key, deserialized, THEMES_CACHE_TTL_SECONDS)
                theme_results[pid] = deserialized
                continue
        if len(ai_pending) < MAX_AI_SKUS_PER_CALL:
            ai_pending.append(
                (pid, product_by_id[pid].name or "", comments, cache_key, source_hash)
            )
        else:
            det = _deterministic_themes(comments)
            cache.set(cache_key, det, THEMES_CACHE_TTL_SECONDS)
            theme_results[pid] = det

    if ai_pending:
        give_up_at = time.monotonic() + AI_WALL_DEADLINE_SECONDS
        futures: dict[int, Future] = {}
        for pid, pname, comments, cache_key, source_hash in ai_pending:
            future = _start_ai_themes(
                product_name=pname,
                comments=comments,
                tenant_id=tenant_id,
                cache_key=cache_key,
                source_hash=source_hash,
                start_d=start_d,
                end_d=end_d,
                persist_db=persist_db,
            )
            if future is not None:
                futures[pid] = future
        done, _not_done = wait(
            futures.values(), timeout=max(0.0, give_up_at - time.monotonic())
        )
        for pid, _pname, comments, _cache_key, _source_hash in ai_pending:
            res = None
            future = futures.get(pid)
            if future is not None and future in done:
                try:
                    res = future.result()
                except Exception:  # noqa: BLE001
                    logger.exception("SKU scorecard AI themes failed tenant=%s", tenant_id)
            if res is None:
                # Not kept for this product: its answer may still be on its way.
                cache_state["ai_failed"] = True
                res = _deterministic_themes(comments)
            theme_results[pid] = res

    # Lightweight prior-period rollup (skipping AI themes/quotes) when a bounded
    # date window is selected, so each SKU card can display MoM/prior-period deltas.
    prior_by_pid: dict[int, dict[str, int | float | None]] = {}
    if start_d is not None and end_d is not None and shown_pids:
        try:
            prev_start, prev_end = previous_window(start_d, end_d)
            prev_window = _inclusive_dates_to_window(prev_start, prev_end)
            prev_c_qs = _client_visible(
                CustomRecap.objects.filter(tenant_id=tenant_id),
                "event__",
                "",
                prev_window,
            )
            prev_l_qs = _client_visible(
                Recap.objects.filter(event__tenant_id=tenant_id),
                "event__",
                "",
                prev_window,
            )
            if st_q is not None:
                prev_c_qs = prev_c_qs.filter(st_q)
                prev_l_qs = prev_l_qs.filter(st_q)
            if ch_custom_q is not None:
                prev_c_qs = prev_c_qs.filter(ch_custom_q)
            if ch_legacy_q is not None:
                prev_l_qs = prev_l_qs.filter(ch_legacy_q)
            if dist_q is not None:
                prev_c_qs = prev_c_qs.filter(dist_q)
                prev_l_qs = prev_l_qs.filter(dist_q)

            prev_c_rows = list(
                prev_c_qs.values_list("id", "event_id", "total_engagements", "custom_recap_template_id")
            )
            prev_l_rows = list(
                prev_l_qs.values_list("id", "event_id", "total_engagements", "products_sold")
            )
            if prev_c_rows or prev_l_rows:
                prev_c_ids = [int(r[0]) for r in prev_c_rows]
                prev_l_ids = [int(r[0]) for r in prev_l_rows]
                prev_meta = {
                    f"C{int(r[0])}": {"eid": int(r[1]), "eng": int(r[2] or 0), "lsold": 0}
                    for r in prev_c_rows
                }
                for r in prev_l_rows:
                    prev_meta[f"L{int(r[0])}"] = {
                        "eid": int(r[1]),
                        "eng": int(r[2] or 0),
                        "lsold": max(0, int(r[3] or 0)),
                    }
                p_samples: dict[str, dict[int, int]] = {}
                if prev_c_ids:
                    for rid, pid_v, qty in CustomRecapProductSample.objects.filter(
                        custom_recap_id__in=prev_c_ids, quantity__gt=0
                    ).values_list("custom_recap_id", "product_id", "quantity"):
                        sm = p_samples.setdefault(f"C{rid}", {})
                        sm[int(pid_v)] = sm.get(int(pid_v), 0) + int(qty)
                if prev_l_ids:
                    for rid, pid_v, qty in ProductSamples.objects.filter(
                        recap_id__in=prev_l_ids, quantity__gt=0
                    ).values_list("recap_id", "product_id", "quantity"):
                        sm = p_samples.setdefault(f"L{rid}", {})
                        sm[int(pid_v)] = sm.get(int(pid_v), 0) + int(qty)

                p_lines = RecapLines(names, prev_c_ids, prev_l_ids)
                p_sku_sold: dict[str, dict[int, int]] = {}
                p_choice_skus: dict[str, set[int]] = {}
                p_sold_tot: dict[str, int] = {}
                p_base: dict[str, int] = {}
                p_answers: list[tuple[int, int, str | None]] = []
                if prev_c_ids:
                    p_tids = {int(r[3]) for r in prev_c_rows if r[3]}
                    confirmed_p = _confirmed_metrics_for(tenant_id)
                    fq_p = Q(custom_recap_template__tenant_id=tenant_id)
                    if p_tids:
                        fq_p |= Q(custom_recap_template_id__in=list(p_tids))
                    if confirmed_p:
                        fq_p |= Q(id__in=list(confirmed_p))
                    kpi_map_p: dict[int, str] = {}
                    sampled_fids_p: set[int] = set()
                    for fid, fn, ftype_name, foptions in CustomField.objects.filter(fq_p).values_list(
                        "id", "name", "custom_field_type__name", "options"
                    ):
                        fid_i = int(fid)
                        fn_s = fn or ""
                        if (
                            _CUSTOM_KPI_NAME_RE.search(fn_s)
                            or _EXTRA_SOLD_CONTAINER_RE.search(fn_s)
                            or fid_i in confirmed_p
                        ):
                            kpi_map_p[fid_i] = metric_mapping.tag_name(
                                fn_s, fid_i, confirmed_p
                            )
                        if fid_i not in confirmed_p and _is_sampled_sku_field(
                            fn_s, ftype_name, foptions, catalog_keys
                        ):
                            sampled_fids_p.add(fid_i)
                    wanted_p_fids = set(kpi_map_p) | sampled_fids_p
                    pairs_p: dict[int, list[tuple[str | None, str | None]]] = {}
                    if wanted_p_fids:
                        p_answers = list(
                            CustomFieldValue.objects.filter(
                                custom_recap_id__in=prev_c_ids,
                                custom_field_id__in=list(wanted_p_fids),
                            ).values_list("custom_recap_id", "custom_field_id", "value")
                        )
                        for rid, fid, val in p_answers:
                            rid_i = int(rid)
                            fid_i = int(fid)
                            if fid_i in kpi_map_p:
                                pairs_p.setdefault(rid_i, []).append(
                                    (kpi_map_p[fid_i], val)
                                )
                            if fid_i in sampled_fids_p and val and val.strip():
                                matched_cp = _parse_sampled_sku_pids(
                                    val,
                                    sku_matcher,
                                    valid_active_pids,
                                    recap=f"C{rid_i}",
                                    recap_lines=p_lines,
                                )
                                if matched_cp:
                                    p_choice_skus.setdefault(f"C{rid_i}", set()).update(
                                        matched_cp
                                    )
                    for rid in prev_c_ids:
                        rk = f"C{rid}"
                        prs = pairs_p.get(rid, [])
                        slines = _sold_unit_lines(prs)
                        stot = sum(u for _, u in slines) if slines else 0
                        if stot > 0:
                            p_sold_tot[rk] = int(stot)
                        for fn, u in slines:
                            if u <= 0:
                                continue
                            fn_s = str(fn or "")
                            ics = metric_mapping.confirmed_metric_of(fn) in metric_mapping.SOLD_METRICS
                            slbl = _extract_sold_sku_label(fn_s, is_confirmed_sold=ics, from_sold_lines=True)
                            mpid = (
                                sku_matcher.match(
                                    slbl, full_field_name=fn_s, recap=rk, recap_lines=p_lines
                                )
                                if slbl
                                else None
                            )
                            if mpid is not None:
                                sm = p_sku_sold.setdefault(rk, {})
                                sm[mpid] = sm.get(mpid, 0) + int(u)
                        if rk not in p_sku_sold:
                            for fn, raw_v in prs:
                                if not fn:
                                    continue
                                cm = metric_mapping.confirmed_metric_of(fn)
                                if cm is not None and cm not in metric_mapping.SOLD_METRICS:
                                    continue
                                ics = cm in metric_mapping.SOLD_METRICS
                                fn_s = str(fn)
                                slbl = _extract_sold_sku_label(
                                    fn_s, is_confirmed_sold=ics, from_sold_lines=False
                                )
                                if not slbl:
                                    continue
                                pu = (
                                    _parse_recap_int(raw_v)
                                    if (not ics or _is_clean_count(raw_v))
                                    else None
                                )
                                if pu is None or pu <= 0:
                                    continue
                                mpid = sku_matcher.match(
                                    slbl, full_field_name=fn_s, recap=rk, recap_lines=p_lines
                                )
                                if mpid is not None:
                                    sm = p_sku_sold.setdefault(rk, {})
                                    sm[mpid] = sm.get(mpid, 0) + int(pu)
                            if rk in p_sku_sold:
                                p_sold_tot[rk] = max(
                                    p_sold_tot.get(rk, 0),
                                    sum(p_sku_sold[rk].values()),
                                )
                        b_val = _conversion_sample_base_from_fields(prs)
                        if b_val is None:
                            b_val = prev_meta[rk]["eng"] or sum(p_samples.get(rk, {}).values())
                        p_base[rk] = max(0, int(b_val or 0))
                if prev_l_ids:
                    prev_legacy_ce_by_rid: dict[int, int] = {}
                    for ce_row in (
                        ConsumerEngagements.objects.filter(recap_id__in=prev_l_ids)
                        .values("recap_id")
                        .annotate(tc=Sum("total_consumer"))
                    ):
                        prev_legacy_ce_by_rid[int(ce_row["recap_id"])] = int(
                            ce_row["tc"] or 0
                        )
                    for rid in prev_l_ids:
                        rk = f"L{rid}"
                        if prev_meta[rk]["lsold"] > 0:
                            p_sold_tot[rk] = prev_meta[rk]["lsold"]
                        p_base[rk] = max(
                            0,
                            int(
                                prev_legacy_ce_by_rid.get(rid, 0)
                                or prev_meta[rk]["eng"]
                                or sum(p_samples.get(rk, {}).values())
                            ),
                        )

                p_rate_rows = recap_conversion_rows(prev_l_qs, prev_c_qs, p_answers)
                p_acc: dict[int, dict] = {
                    pid: {
                        "eids": set(),
                        "rated_eids": set(),
                        "samples": 0,
                        "sold": 0,
                        "conv_sold": 0.0,
                        "conv_base": 0.0,
                    }
                    for pid in (*shown_pids, *open_pids)
                }
                all_p_rkeys = (
                    set(p_samples.keys())
                    | set(p_sku_sold.keys())
                    | set(p_choice_skus.keys())
                )
                for rk in all_p_rkeys:
                    pids_here = set(p_samples.get(rk, {})) | p_choice_skus.get(rk, set())
                    pids_here |= names.sold_beside(p_sku_sold.get(rk, {}), pids_here)
                    active_p = [p for p in sorted(pids_here) if p in p_acc]
                    if not active_p:
                        continue
                    single = len(active_p) == 1
                    exp_sold = p_sku_sold.get(rk, {})
                    has_exp = bool(exp_sold)
                    raw_ps = p_samples.get(rk, {})
                    sum_ps = sum(raw_ps.get(p, 0) for p in active_p)
                    has_ps = sum_ps > 0
                    rb = p_base.get(rk, 0)
                    rs = p_sold_tot.get(rk, 0)
                    n_ap = len(active_p)
                    parts_p = _rate_parts(
                        p_rate_rows.get(rk),
                        real=real_pids,
                        poured=raw_ps,
                        picked=p_choice_skus.get(rk, set()),
                        sold=exp_sold,
                        unsure=names.unsure_beside(exp_sold),
                    )
                    for idx, pid in enumerate(active_p):
                        a = p_acc[pid]
                        a["eids"].add(prev_meta[rk]["eid"])
                        if has_ps:
                            sq = raw_ps.get(pid, 0)
                        elif rb > 0:
                            q_s, rem_s = divmod(rb, n_ap)
                            sq = q_s + (1 if idx < rem_s else 0)
                        else:
                            sq = 0
                        a["samples"] += sq
                        uq = exp_sold.get(pid, 0) if has_exp else (rs if single else 0)
                        a["sold"] += uq
                        if pid in parts_p:
                            a["rated_eids"].add(prev_meta[rk]["eid"])
                            a["conv_sold"] += parts_p[pid][0]
                            a["conv_base"] += parts_p[pid][1]
                for pid, a in p_acc.items():
                    if a["eids"] or a["samples"] > 0 or a["sold"] > 0:
                        p_conv = _float_conversion_pct(a["conv_sold"], a["conv_base"])
                        prior_by_pid[pid] = {
                            "demos": len(a["eids"]),
                            "samples": a["samples"],
                            "sold": a["sold"],
                            "conv": p_conv,
                            "conv_base": int(round(a["conv_base"])),
                            "rated_demos": len(a["rated_eids"]),
                        }
        except Exception:  # noqa: BLE001
            prior_by_pid = {}

    items: list[SkuScorecardItem] = []
    for pid in shown_pids:
        product = product_by_id[pid]
        shown_name = display_name_by_pid.get(pid, product.name or "")
        st = sku_stats[pid]
        demos_count = len(st["event_ids"])
        samples_count = st["samples"]
        units_sold = st["sold"]
        units_per_demo = (
            round(units_sold / demos_count, 1) if demos_count > 0 else None
        )
        conversion_pct = _float_conversion_pct(st["conv_sold"], st["conv_base"])

        retailer_rows = sorted(
            st["retailers"].values(),
            key=lambda r: (
                -r["sold"],
                -len(r["event_ids"]),
                -r["samples"],
                r["retailer_name"].casefold(),
            ),
        )[:MAX_TOP_RETAILERS]
        top_retailers = [
            SkuRetailerPerformance(
                retailer_name=r["retailer_name"],
                demos_count=len(r["event_ids"]),
                samples_count=r["samples"],
                units_sold=r["sold"],
                units_per_demo=(
                    round(r["sold"] / len(r["event_ids"]), 1)
                    if r["event_ids"]
                    else None
                ),
                conversion_pct=_float_conversion_pct(r["conv_sold"], r["conv_base"]),
            )
            for r in retailer_rows
        ]

        # Sample quotes: prefer explicit SKU mentions, newest first, up to 5.
        explicit_qs = [c for c in st["comments"] if c["explicit"]]
        implicit_qs = [c for c in st["comments"] if not c["explicit"]]
        ordered_quotes = (explicit_qs + implicit_qs)[:MAX_SAMPLE_QUOTES]
        sample_quotes = [
            SkuSampleQuote(
                text=q["text"],
                retailer_name=q["retailer_name"],
                state=q["state"],
                event_date=q["event_date"],
            )
            for q in ordered_quotes
        ]

        blob = getattr(product.image, "name", None) if product.image else None
        img_url = saved_file_url(blob, CATALOG_PICTURE_FOLDERS)
        themes_source, feedback_themes = theme_results.get(pid, ("none", []))

        weekly_trend = [
            SkuTrendPoint(
                week_start=wk,
                demos=len(wb["event_ids"]),
                samples=wb["samples"],
                units_sold=wb["sold"],
                conversion_pct=_float_conversion_pct(wb["conv_sold"], wb["conv_base"]),
            )
            for wk, wb in sorted(st["weeks"].items())[-16:]
        ]

        p_info = prior_by_pid.get(pid)
        prior_demos = int(p_info["demos"]) if p_info else None
        prior_samples = int(p_info["samples"]) if p_info else None
        prior_sold = int(p_info["sold"]) if p_info else None
        prior_conv = p_info["conv"] if p_info else None
        units_delta_pct = percent_change(
            units_sold, prior_sold, current_count=demos_count, previous_count=prior_demos or 0
        ).shown_value
        prior_conv_base = (
            int(p_info.get("conv_base") if p_info.get("conv_base") is not None else p_info["samples"])
            if p_info
            else 0
        )
        cur_conv_base = int(round(st["conv_base"] or 0))
        conv_delta_pp = point_change(
            conversion_pct,
            prior_conv,
            # Demos in the rate, so a change never rests on a few of many.
            current_count=len(st["rated_event_ids"]),
            previous_count=int(p_info["rated_demos"] or 0) if p_info else 0,
            current_base=cur_conv_base,
            previous_base=prior_conv_base,
        ).shown_value

        items.append(
            SkuScorecardItem(
                product_id=strawberry.ID(str(product.id)),
                product_name=shown_name,
                category=getattr(product.product_type, "name", "")
                if product.product_type_id
                else "",
                image_url=img_url,
                demos_count=demos_count,
                samples_count=samples_count,
                units_sold=units_sold,
                units_per_demo=units_per_demo,
                conversion_pct=conversion_pct,
                conversion_sampled_base=cur_conv_base,
                themes_source=themes_source,
                top_retailers=top_retailers,
                feedback_themes=feedback_themes,
                sample_quotes=sample_quotes,
                prior_demos_count=prior_demos,
                prior_samples_count=prior_samples,
                prior_units_sold=prior_sold,
                prior_conversion_pct=float(prior_conv) if prior_conv is not None else None,
                units_delta_pct=units_delta_pct,
                conversion_delta_pp=conv_delta_pp,
                weekly_trend=weekly_trend,
                name_with_line=names.label(pid, shown_name) if names.shared_name(pid) else "",
                themes_key=themes_keys.get(pid, ""),
                rated_units=st["conv_sold"],
                rated_base=st["conv_base"],
                rated_demos=len(st["rated_event_ids"]),
                unrated_demos=len(st["unrated_event_ids"]),
                conversion_pct_all_demos=_float_conversion_pct(
                    st["all_sold"], st["all_base"]
                ),
            )
        )

    return TenantSkuScorecard(
        items=items,
        total_skus=total_skus,
        total_demos=len(all_demo_events),
        total_samples=total_samples,
        total_units_sold=total_units_sold,
        unattributed_units_sold=unattributed_units_sold,
        retailers=scorecard_retailers,
        start_date=start_d.isoformat() if start_d else None,
        end_date=end_d.isoformat() if end_d else None,
    )


@strawberry.type
class SkuScorecardQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def tenant_sku_scorecard(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
        product_ids: list[strawberry.ID] | None = None,
        limit: int | None = None,
    ) -> TenantSkuScorecard:
        """Per-SKU performance scorecard from approved, client-visible recaps."""
        tenant = await SparkGraphQLMixin().get_user_tenant(info, tenant_id=tenant_id)
        start_d = _parse_iso_date(start_date, "startDate")
        end_d = _parse_iso_date(end_date, "endDate")
        if start_d is not None and end_d is not None and start_d > end_d:
            raise GraphQLError("startDate must be on or before endDate.")

        parsed_product_ids: list[int] | None = None
        if product_ids is not None:
            parsed_product_ids = []
            for raw_pid in product_ids:
                try:
                    parsed_product_ids.append(resolve_id_to_int(raw_pid))
                except Exception as exc:  # noqa: BLE001
                    raise GraphQLError("Invalid product ID.") from exc

        eff_limit = DEFAULT_LIMIT if limit is None else max(1, min(int(limit), MAX_LIMIT))
        req = getattr(info.context, "request", None)
        user = getattr(req, "user", None)

        def _build() -> TenantSkuScorecard:
            from events.distributor_scope import user_distributor_ids

            dids = user_distributor_ids(user, tenant.id) if user is not None else None
            extra_kw = {"distributor_ids": dids} if dids else {}
            return _compute_scorecard_sync(
                tenant_id=tenant.id,
                tenant_name=tenant.name or "",
                start_d=start_d,
                end_d=end_d,
                states=states,
                chains=chains,
                product_ids=parsed_product_ids,
                limit=eff_limit,
                **extra_kw,
            )

        from utils.db import run_offthread

        return await run_offthread(_build)
