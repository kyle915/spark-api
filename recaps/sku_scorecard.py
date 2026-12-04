"""Dedicated Flavor / SKU Launch Scorecard (R12 + R10 Territory compatible).

Computes per-SKU performance strictly from approved, client-visible recaps
(``recaps.feedback_themes._client_visible``) within an optional date window
and optional R10 territory filters (``states``, ``chains``):

* ``demosCount``, ``samplesCount``, ``unitsSold`` (per-SKU ``Units sold: <SKU>``
  lines first; single-SKU recap fallback only — never splitting multi-SKU totals),
  ``unitsPerDemo``, ``conversionPct``, ``firstTimePct``.
* ``topRetailers`` — top 5 retail chains via store-name precedence,
  ``split_store_number``, and accepted ``RetailerAlias`` folding.
* ``feedbackThemes`` — AI-grouped via ``OPENAI_MODEL_SMALL`` with 900s Django
  cache and instant deterministic keyword/theme fallback.
* ``sampleQuotes`` — 3–5 real shopper quotes with strict zero BA PII scrubbing.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date
import hashlib
import logging
import os
import re

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from graphql import GraphQLError
import strawberry

from ambassadors.models import AmbassadorEvent
from events.models import Product
from events.retailer_aliases import (
    accepted_alias_map,
    alias_key,
    resolve_store_name,
    split_store_number,
)
from events.routing import extract_state_code
from recaps import metric_mapping
from recaps.catalog_hygiene import (
    clean_store_display_name,
    format_sku_name_map,
    is_placeholder_sku_name as _is_placeholder_sku_name,
)
from recaps.comment_insights import (
    _SOLD_SKU_IREGEX,
    _SOLD_SKU_LINE_RE,
    normalise,
    product_words,
)
from recaps.feedback_themes import (
    _EMAIL_RE,
    _EMPTY_ANSWERS,
    _HAS_LETTERS_RE,
    _PHONE_RE,
    _REMOVED,
    _client_visible,
    _flatten,
    _full_name,
    is_comment_field,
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
from recaps.report_cache import REPORT_CACHE_TTL_SECONDS, cached_tenant_report
from recaps.scoped_ai import _BA_NAME_FIELD_RE, _hide_names
from recaps.consumer_breakdown import place_from_walkin_title
from tenants.models import TenantCommentInsight
from recaps.tenant_overview import (
    _CUSTOM_KPI_NAME_RE,
    _add_audience_from_pairs,
    _asks_first_time,
    _confirmed_metrics_for,
    _conversion_pct,
    _conversion_sample_base_from_fields,
    _inclusive_dates_to_window,
    _leading_int,
    _sold_units_from_fields,
)
from recaps.types import _sold_unit_lines
from utils.ai_text import AiUnavailable, _small_model, generate_json
from utils.gcs import extract_blob_name_from_url, public_url
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import IsClientOrSparkAdmin
from utils.graphql.territory import recap_chains_q, recap_states_q
from utils.text_clip import clip_words

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 24
MAX_LIMIT = 50
MAX_TOP_RETAILERS = 5
MAX_SAMPLE_QUOTES = 5
MAX_AI_SKUS_PER_CALL = 6
MAX_AI_COMMENTS_PER_SKU = 40
AI_CALL_TIMEOUT_SECONDS = 2.8
AI_WALL_DEADLINE_SECONDS = 3.0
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
    first_time_pct: float | None = None
    themes_source: str = "none"
    top_retailers: list[SkuRetailerPerformance] = strawberry.field(default_factory=list)
    feedback_themes: list[SkuFeedbackTheme] = strawberry.field(default_factory=list)
    sample_quotes: list[SkuSampleQuote] = strawberry.field(default_factory=list)


@strawberry.type
class TenantSkuScorecard:
    items: list[SkuScorecardItem]
    total_skus: int
    total_demos: int
    total_samples: int
    total_units_sold: int
    unattributed_units_sold: int = 0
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
    text = _hide_names(text, full_names)
    text = _EMAIL_RE.sub(_REMOVED, text)
    text = _PHONE_RE.sub(_REMOVED, text)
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
    product_name: str, comments: list[dict]
) -> tuple[str, list[SkuFeedbackTheme]] | None:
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
            timeout=AI_CALL_TIMEOUT_SECONDS,
            models=(_small_model(),),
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
    if not by_cat:
        return None
    themes = sorted(by_cat.values(), key=lambda item: (-item.mention_count, item.category))
    return "ai", themes


def _expand_chains_with_aliases(
    chains: list[str] | None, aliases: dict[str, str]
) -> list[str] | None:
    if not chains:
        return chains
    cleaned = [" ".join(str(c).split()) for c in chains if str(c).strip()]
    if not cleaned:
        return None
    if not aliases:
        return cleaned

    target_keys: set[str] = set()
    expanded: list[str] = []
    seen_keys: set[str] = set()

    def _add(term: str) -> None:
        key = alias_key(term)
        if key and key not in seen_keys:
            seen_keys.add(key)
            expanded.append(term)

    for raw in cleaned:
        _add(raw)
        target_keys.add(alias_key(raw))
        canonical = resolve_store_name(raw, aliases)
        if canonical:
            _add(canonical)
            target_keys.add(alias_key(canonical))

    for ak, canonical in aliases.items():
        resolved = resolve_store_name(canonical, aliases) or canonical
        res_key = alias_key(resolved)
        base_key = alias_key(split_store_number(resolved)[0])
        if res_key in target_keys or (base_key and base_key in target_keys):
            _add(ak)

    return expanded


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
) -> TenantSkuScorecard:
    api_key = getattr(settings, "OPENAI_API_KEY", "") or ""
    cache_params = {
        "tenant_name": tenant_name,
        "start": start_d.isoformat() if start_d else None,
        "end": end_d.isoformat() if end_d else None,
        "states": sorted({(s or "").strip().upper() for s in (states or []) if (s or "").strip()}),
        "chains": sorted({(c or "").strip().casefold() for c in (chains or []) if (c or "").strip()}),
        "product_ids": sorted(set(product_ids)) if product_ids is not None else None,
        "limit": int(limit),
        "ai": bool(api_key),
    }
    cache_state = {"ai_failed": False}
    return cached_tenant_report(
        "tenant_sku_scorecard",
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
        ),
        deepcopy_result=False,
        ttl=lambda _: (
            DEGRADED_REPORT_CACHE_TTL_SECONDS
            if cache_state["ai_failed"]
            else REPORT_CACHE_TTL_SECONDS
        ),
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
    catalog_by_norm = {normalise(p.name): p.id for p in all_products if p.name}
    target_product_ids = (
        {pid for pid in product_ids if pid in product_by_id}
        if product_ids is not None
        else {
            pid
            for pid, p in product_by_id.items()
            if not _is_placeholder_sku_name(p.name)
        }
    )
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
    expanded_chains = _expand_chains_with_aliases(chains, aliases)
    window = _inclusive_dates_to_window(start_d, end_d)
    st_q = recap_states_q(states)
    ch_legacy_q = recap_chains_q(expanded_chains, is_custom=False)
    ch_custom_q = recap_chains_q(expanded_chains, is_custom=True)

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

    # Custom recap field values: sold lines, audience/first-time, sample base, and comments.
    recap_sku_sold: dict[str, dict[int, int]] = {}
    recap_sold_total: dict[str, int] = {}
    recap_sample_base: dict[str, int] = {}
    recap_first_time: dict[str, tuple[int, int]] = {}  # (first_time, base)
    staged_custom_comments: list[tuple[int, str]] = []
    staged_legacy_comments: list[tuple[int, tuple[str | None, ...]]] = []

    if custom_ids:
        confirmed = _confirmed_metrics_for(tenant_id)
        field_q = Q(custom_recap_template__tenant_id=tenant_id)
        if custom_template_ids:
            field_q |= Q(custom_recap_template_id__in=list(custom_template_ids))
        if confirmed:
            field_q |= Q(id__in=list(confirmed))

        sold_sku_field_re = re.compile(_SOLD_SKU_IREGEX, re.IGNORECASE)

        kpi_tagged_by_fid: dict[int, str] = {}
        sold_sku_name_by_fid: dict[int, str] = {}
        comment_fids: set[int] = set()

        for fid, fname in CustomField.objects.filter(field_q).values_list("id", "name"):
            fid_int = int(fid)
            fname_str = fname or ""
            if _CUSTOM_KPI_NAME_RE.search(fname_str) or fid_int in confirmed:
                kpi_tagged_by_fid[fid_int] = metric_mapping.tag_name(
                    fname_str, fid_int, confirmed
                )
            if sold_sku_field_re.search(fname_str):
                sold_sku_name_by_fid[fid_int] = fname_str
            if not _BA_NAME_FIELD_RE.search(fname_str) and is_comment_field(fname_str):
                comment_fids.add(fid_int)

        wanted_fids = set(kpi_tagged_by_fid) | set(sold_sku_name_by_fid) | comment_fids
        kpi_pairs_by_recap: dict[int, list[tuple[str | None, str | None]]] = {}
        sold_pairs_by_recap: dict[int, list[tuple[str | None, str | None]]] = {}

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
            for _cfv_id, rid, fid, val in cfv_rows:
                rid_int = int(rid)
                fid_int = int(fid)
                if fid_int in kpi_tagged_by_fid:
                    kpi_pairs_by_recap.setdefault(rid_int, []).append(
                        (kpi_tagged_by_fid[fid_int], val)
                    )
                if fid_int in sold_sku_name_by_fid:
                    sold_pairs_by_recap.setdefault(rid_int, []).append(
                        (sold_sku_name_by_fid[fid_int], val)
                    )
                if fid_int in comment_fids and val and val.strip():
                    staged_custom_comments.append((rid_int, val))

        for rid in custom_ids:
            rkey = f"C{rid}"
            pairs = kpi_pairs_by_recap.get(rid, [])
            sold_val = _sold_units_from_fields(pairs)
            if sold_val is not None and sold_val > 0:
                recap_sold_total[rkey] = int(sold_val)

            # Per-SKU explicit "Units sold: <Product>" lines.
            for fname, units in _sold_unit_lines(sold_pairs_by_recap.get(rid, [])):
                if not _SOLD_SKU_LINE_RE.search(fname or ""):
                    continue
                suffix = normalise(fname.split(":", 1)[1])
                matched_pid = catalog_by_norm.get(suffix)
                if matched_pid is not None and units > 0:
                    smap = recap_sku_sold.setdefault(rkey, {})
                    smap[matched_pid] = smap.get(matched_pid, 0) + int(units)

            base = _conversion_sample_base_from_fields(pairs)
            if base is None:
                base = recaps[rkey]["total_engagements"] or sum(
                    recap_sku_samples.get(rkey, {}).values()
                )
            recap_sample_base[rkey] = max(0, int(base or 0))

            if any(
                _asks_first_time(name) and _leading_int(val) is not None
                for name, val in pairs
            ):
                aud = {
                    "first_time_consumers": 0,
                    "brand_aware_consumers": 0,
                    "willing_to_purchase": 0,
                }
                _add_audience_from_pairs(pairs, aud)
                ft_base = recap_sample_base[rkey]
                if ft_base > 0:
                    recap_first_time[rkey] = (
                        int(aud["first_time_consumers"]),
                        ft_base,
                    )

    if legacy_ids:
        eng_by_recap: dict[int, tuple[int, int]] = {}
        for rid, total_c, ft_c in ConsumerEngagements.objects.filter(
            recap_id__in=legacy_ids
        ).values_list("recap_id", "total_consumer", "first_time_consumers"):
            prev_t, prev_f = eng_by_recap.get(int(rid), (0, 0))
            eng_by_recap[int(rid)] = (
                prev_t + max(0, int(total_c or 0)),
                prev_f + max(0, int(ft_c or 0)),
            )
        for rid in legacy_ids:
            rkey = f"L{rid}"
            if recaps[rkey]["legacy_sold"] > 0:
                recap_sold_total[rkey] = recaps[rkey]["legacy_sold"]
            total_c, ft_c = eng_by_recap.get(rid, (0, 0))
            base = total_c or recaps[rkey]["total_engagements"] or sum(
                recap_sku_samples.get(rkey, {}).values()
            )
            recap_sample_base[rkey] = max(0, int(base or 0))
            if rid in eng_by_recap and base > 0:
                recap_first_time[rkey] = (ft_c, base)

    # Determine SKUs featured per recap BEFORE querying AmbassadorEvent / scrubbing quotes.
    recap_skus: dict[str, set[int]] = {}
    for rkey, smap in recap_sku_samples.items():
        for pid in smap:
            recap_skus.setdefault(rkey, set()).add(pid)
    for rkey, smap in recap_sku_sold.items():
        for pid in smap:
            recap_skus.setdefault(rkey, set()).add(pid)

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

    sku_stats: dict[int, dict] = {}
    for pid in target_product_ids:
        sku_stats[pid] = {
            "event_ids": set(),
            "samples": 0,
            "sold": 0,
            "conv_base": 0,
            "ft_num": 0,
            "ft_den": 0,
            "retailers": {},  # chain_key -> {name, event_ids, samples, sold}
            "comments": [],
        }

    for rkey, pids_on_recap in recap_skus.items():
        rmeta = recaps[rkey]
        eid = rmeta["event_id"]
        chain = rmeta["chain"]
        ckey = alias_key(chain) if chain else ""
        explicit_sold_map = recap_sku_sold.get(rkey, {})
        has_explicit_sold = bool(explicit_sold_map)
        single_sku = len(pids_on_recap) == 1

        for pid in pids_on_recap:
            if pid not in sku_stats:
                continue
            st = sku_stats[pid]
            st["event_ids"].add(eid)
            samples_qty = recap_sku_samples.get(rkey, {}).get(pid, 0)
            st["samples"] += samples_qty

            if has_explicit_sold:
                sold_qty = explicit_sold_map.get(pid, 0)
            elif single_sku:
                sold_qty = recap_sold_total.get(rkey, 0)
            else:
                sold_qty = 0
            st["sold"] += sold_qty

            # Conversion denominator: on single-SKU demos, BAs often log shelf cans
            # opened in `ProductSamples.quantity` (e.g. 2–3 cans poured into 60 cups)
            # while logging actual shoppers sampled in `recap_sample_base`. Take the
            # larger of the two on single-SKU demos so shelf-stock counts never inflate
            # conversion above 100%.
            if single_sku:
                st["conv_base"] += max(samples_qty, recap_sample_base.get(rkey, 0))
            elif samples_qty > 0:
                st["conv_base"] += samples_qty

            if rkey in recap_first_time:
                ft_num, ft_den = recap_first_time[rkey]
                st["ft_num"] += ft_num
                st["ft_den"] += ft_den

            if ckey:
                ret = st["retailers"].setdefault(
                    ckey,
                    {
                        "retailer_name": chain,
                        "event_ids": set(),
                        "samples": 0,
                        "sold": 0,
                    },
                )
                ret["event_ids"].add(eid)
                ret["samples"] += samples_qty
                ret["sold"] += sold_qty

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
        if named_all:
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
        if st["event_ids"] or st["samples"] > 0 or st["sold"] > 0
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

    # Units sold logged on approved recaps in this window that could not be
    # attributed to an active SKU (e.g. multi-SKU demos with only an aggregate
    # total or recaps without per-SKU rows), so the UI can reconcile against
    # the Program report tab.
    active_pid_set = set(active_pids)
    total_window_sold = 0
    for rkey in recaps:
        explicit_map = recap_sku_sold.get(rkey)
        if explicit_map:
            total_window_sold += sum(
                qty for pid, qty in explicit_map.items() if pid in active_pid_set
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

    shown_pids = active_pids[:limit]

    # Resolve feedbackThemes: LocMemCache -> durable Postgres TenantCommentInsight
    # -> single-wave bounded OPENAI_MODEL_SMALL (reasoning_effort="low") -> instant deterministic fallback.
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    ai_flag = "1" if api_key else "0"
    persist_db = bool(api_key) and _persist_ai_themes_enabled()
    theme_results: dict[int, tuple[str, list[SkuFeedbackTheme]]] = {}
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
        cache_key = f"sku_scorecard_themes:v2:{ai_flag}:{tenant_id}:{pid}:{digest}"
        cached = cache.get(cache_key)
        if cached is not None:
            theme_results[pid] = cached
            continue
        if api_key and len(comments) >= 3:
            source_hash = f"v2:{pid}:{digest}"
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
        to_persist: list[tuple[str, list[SkuFeedbackTheme]]] = []
        pool = ThreadPoolExecutor(max_workers=max(1, len(ai_pending)))
        try:
            fut_map = {
                pool.submit(_ai_themes_for_sku, pname, comments): (
                    pid,
                    comments,
                    cache_key,
                    source_hash,
                )
                for pid, pname, comments, cache_key, source_hash in ai_pending
            }
            done, _not_done = wait(
                list(fut_map.keys()), timeout=AI_WALL_DEADLINE_SECONDS
            )
            for fut, (pid, comments, cache_key, source_hash) in fut_map.items():
                ai_res = None
                if fut in done:
                    try:
                        ai_res = fut.result(timeout=0)
                    except Exception:  # noqa: BLE001
                        ai_res = None
                if ai_res is None:
                    cache_state["ai_failed"] = True
                    res = _deterministic_themes(comments)
                    cache.set(cache_key, res, DEGRADED_REPORT_CACHE_TTL_SECONDS)
                else:
                    res = ai_res
                    cache.set(cache_key, res, THEMES_CACHE_TTL_SECONDS)
                    if persist_db and res[0] == "ai" and res[1]:
                        to_persist.append((source_hash, res[1]))
                theme_results[pid] = res
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if persist_db and to_persist:
            for source_hash, ai_themes in to_persist:
                try:
                    TenantCommentInsight.objects.update_or_create(
                        tenant_id=tenant_id,
                        kind=KIND_SKU_THEMES,
                        source_hash=source_hash,
                        defaults={
                            "start_date": start_d,
                            "end_date": end_d,
                            "payload": _serialize_ai_themes(ai_themes),
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "SKU scorecard DB theme store skipped tenant=%s hash=%s",
                        tenant_id,
                        source_hash,
                    )

    items: list[SkuScorecardItem] = []
    for pid in shown_pids:
        product = product_by_id[pid]
        st = sku_stats[pid]
        demos_count = len(st["event_ids"])
        samples_count = st["samples"]
        units_sold = st["sold"]
        units_per_demo = (
            round(units_sold / demos_count, 1) if demos_count > 0 else None
        )
        conversion_pct = (
            _conversion_pct(units_sold, st["conv_base"])
            if units_sold <= st["conv_base"]
            else None
        )
        first_time_pct = (
            round((st["ft_num"] / st["ft_den"]) * 100, 1)
            if st["ft_den"] > 0
            else None
        )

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
        img_url = public_url(extract_blob_name_from_url(blob)) if blob else None
        themes_source, feedback_themes = theme_results.get(pid, ("none", []))

        items.append(
            SkuScorecardItem(
                product_id=strawberry.ID(str(product.id)),
                product_name=display_name_by_pid.get(pid, product.name or ""),
                category=getattr(product.product_type, "name", "")
                if product.product_type_id
                else "",
                image_url=img_url,
                demos_count=demos_count,
                samples_count=samples_count,
                units_sold=units_sold,
                units_per_demo=units_per_demo,
                conversion_pct=conversion_pct,
                first_time_pct=first_time_pct,
                themes_source=themes_source,
                top_retailers=top_retailers,
                feedback_themes=feedback_themes,
                sample_quotes=sample_quotes,
            )
        )

    return TenantSkuScorecard(
        items=items,
        total_skus=total_skus,
        total_demos=len(all_demo_events),
        total_samples=total_samples,
        total_units_sold=total_units_sold,
        unattributed_units_sold=unattributed_units_sold,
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

        return await sync_to_async(_compute_scorecard_sync, thread_sensitive=True)(
            tenant_id=tenant.id,
            tenant_name=tenant.name or "",
            start_d=start_d,
            end_d=end_d,
            states=states,
            chains=chains,
            product_ids=parsed_product_ids,
            limit=eff_limit,
        )
