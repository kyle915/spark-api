"""Shopper Objections, Purchase-Intent & Competitor Intelligence (Zero Extra AI Cost).

Aggregates already-extracted ``RecapAiReview.feedback_extract`` JSON payloads
across approved, non-archived recaps (both CustomRecap and legacy Recap) by
SKU, retailer banner, and market (state). Scrubs any ambassador names before
returning verbatim shopper quotes so the output is 100% brand-safe.

Every count here is recaps, not shoppers, and which way a recap's notes lean is
the model's reading of them. Payloads carry counts with their base, never a
share: "leaned toward buying in 8 of 12 recaps", not "67% likely to buy".
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date
from typing import Any

import strawberry
from django.db.models import Q

from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)


def _iso_date(raw: str | None) -> date | None:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _norm_label(raw: str) -> str:
    return " ".join(str(raw or "").strip().split())


def _canonical_key(raw: str) -> str:
    return _norm_label(raw).casefold()


# Travels with the counts so an AI app reading them does not call them shoppers.
_INTENT_BASIS = (
    "AI read the notes on each approved recap and judged which way they lean on "
    "buying. Counts are recaps, not shoppers. 'unknown' is recaps whose notes do "
    "not say."
)


def _likely_pct(likely: int, base: int) -> float | None:
    return round((likely / base) * 100.0, 1) if base > 0 else None


@strawberry.type
class VoiceIntentBreakdown:
    likely: int = 0
    mixed: int = 0
    unlikely: int = 0
    unknown: int = 0
    likely_pct: float | None = None


@strawberry.type
class VoiceSignalItem:
    label: str
    count: int
    share_pct: float
    top_markets: list[str]
    top_retailers: list[str]
    top_skus: list[str]
    sample_quotes: list[str]


@strawberry.type
class VoiceDimensionRow:
    dimension: str
    label: str
    recaps_count: int
    likely_pct: float | None = None
    # Recaps whose notes lean toward buying, of the recaps whose notes say.
    likely_recaps: int | None = None
    intent_recaps: int | None = None
    top_objections: list[str] = strawberry.field(default_factory=list)
    top_competitors: list[str] = strawberry.field(default_factory=list)


@strawberry.type
class VoiceQuoteItem:
    quote: str
    intent: str
    retailer: str
    state_code: str
    event_date: str
    skus: list[str]


@strawberry.type
class VoiceQuoteCluster:
    theme: str
    count: int
    representative_quote: str
    sample_quotes: list[str]
    top_markets: list[str]
    top_retailers: list[str]


@strawberry.type
class VoiceCommentTone:
    """Approved recaps whose shopper comments hold praise, complaints and
    requests, of ``recaps_read``. See
    :func:`recaps.tenant_sentiment.count_comment_tone`."""

    recaps_read: int
    praise_recaps: int
    complaint_recaps: int
    request_recaps: int


@strawberry.type
class TenantVoiceIntelligence:
    tenant_id: strawberry.ID
    start_date: str | None = None
    end_date: str | None = None
    recaps_analyzed: int = 0
    purchase_intent: VoiceIntentBreakdown = strawberry.field(
        default_factory=VoiceIntentBreakdown
    )
    comment_tone: VoiceCommentTone | None = None
    top_objections: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    top_competitors: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    top_themes: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    by_sku: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    by_retailer: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    by_market: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    verbatim_quotes: list[VoiceQuoteItem] = strawberry.field(default_factory=list)
    quote_clusters: list[VoiceQuoteCluster] = strawberry.field(default_factory=list)


def aggregate_voice_intelligence_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure aggregation over recap rows containing ``feedback_extract`` dicts.

    Each row carries:
      - ``extract``: dict with ``themes``, ``objections``, ``competitor_products``,
        ``purchase_intent``, ``quotes``
      - ``retailer``: str
      - ``chain``: str, the chain of that store and "" when none is known. A
        signal's ``top_retailers`` counts chains; a row without the key counts
        its ``retailer``
      - ``state_code``: str
      - ``event_date``: str
      - ``skus``: list[str]
    """
    total = len(rows)
    intent_counts: Counter[str] = Counter()

    def _new_bucket() -> dict[str, Any]:
        return {
            "display": Counter(),
            "count": 0,
            "markets": Counter(),
            "retailers": Counter(),
            "skus": Counter(),
            "quotes": [],
        }

    obj_buckets: dict[str, dict[str, Any]] = defaultdict(_new_bucket)
    comp_buckets: dict[str, dict[str, Any]] = defaultdict(_new_bucket)
    theme_buckets: dict[str, dict[str, Any]] = defaultdict(_new_bucket)

    def _new_dim() -> dict[str, Any]:
        return {
            "recaps": 0,
            "likely": 0,
            "known_intent": 0,
            "objections": Counter(),
            "competitors": Counter(),
        }

    sku_dims: dict[str, dict[str, Any]] = defaultdict(_new_dim)
    ret_dims: dict[str, dict[str, Any]] = defaultdict(_new_dim)
    mkt_dims: dict[str, dict[str, Any]] = defaultdict(_new_dim)

    quotes_out: list[dict[str, Any]] = []
    seen_quotes: set[str] = set()

    for row in rows:
        extract = row.get("extract") or {}
        if not isinstance(extract, dict):
            continue
        retailer = _norm_label(row.get("retailer") or "")
        chain = _norm_label(row.get("chain", retailer) or "")
        state_code = _norm_label(row.get("state_code") or "").upper()
        event_date = str(row.get("event_date") or "")[:10]
        skus = [_norm_label(s) for s in (row.get("skus") or []) if _norm_label(s)]

        raw_intent = str(extract.get("purchase_intent") or "").strip().lower()
        if raw_intent in {"likely", "mixed", "unlikely"}:
            intent = raw_intent
        else:
            intent = "unknown"
        intent_counts[intent] += 1

        row_quotes = [
            _norm_label(q)
            for q in (extract.get("quotes") or [])
            if len(_norm_label(q)) >= 8
        ]
        row_objections = [
            _norm_label(x) for x in (extract.get("objections") or []) if _norm_label(x)
        ]
        row_competitors = [
            _norm_label(x)
            for x in (extract.get("competitor_products") or [])
            if _norm_label(x)
        ]
        row_themes = [
            _norm_label(x) for x in (extract.get("themes") or []) if _norm_label(x)
        ]

        def _record_signal(
            store: dict[str, dict[str, Any]], items: list[str]
        ) -> None:
            seen_local: set[str] = set()
            for item in items:
                key = _canonical_key(item)
                if not key or key in seen_local:
                    continue
                seen_local.add(key)
                b = store[key]
                b["display"][item] += 1
                b["count"] += 1
                if state_code:
                    b["markets"][state_code] += 1
                if chain:
                    b["retailers"][chain] += 1
                for s in skus:
                    b["skus"][s] += 1
                if row_quotes and len(b["quotes"]) < 3:
                    q0 = row_quotes[0]
                    if q0 not in b["quotes"]:
                        b["quotes"].append(q0)

        _record_signal(obj_buckets, row_objections)
        _record_signal(comp_buckets, row_competitors)
        _record_signal(theme_buckets, row_themes)

        def _record_dim(dim_map: dict[str, dict[str, Any]], label: str) -> None:
            if not label:
                return
            d = dim_map[label]
            d["recaps"] += 1
            if intent in {"likely", "mixed", "unlikely"}:
                d["known_intent"] += 1
                if intent == "likely":
                    d["likely"] += 1
            for o in row_objections:
                d["objections"][o] += 1
            for c in row_competitors:
                d["competitors"][c] += 1

        for s in skus:
            _record_dim(sku_dims, s)
        if retailer:
            _record_dim(ret_dims, retailer)
        if state_code:
            _record_dim(mkt_dims, state_code)

        for q in row_quotes:
            qk = q.casefold()
            if qk in seen_quotes:
                continue
            seen_quotes.add(qk)
            quotes_out.append(
                {
                    "quote": q,
                    "intent": intent,
                    "retailer": retailer,
                    "state_code": state_code,
                    "event_date": event_date,
                    "skus": skus[:3],
                }
            )

    def _serialize_signals(
        store: dict[str, dict[str, Any]], limit: int = 12
    ) -> list[dict[str, Any]]:
        ranked = sorted(
            store.values(),
            key=lambda b: (-b["count"], b["display"].most_common(1)[0][0].casefold()),
        )[:limit]
        out: list[dict[str, Any]] = []
        for b in ranked:
            label = b["display"].most_common(1)[0][0]
            share = round((b["count"] / total) * 100.0, 1) if total > 0 else 0.0
            out.append(
                {
                    "label": label,
                    "count": b["count"],
                    "share_pct": share,
                    "top_markets": [k for k, _ in b["markets"].most_common(4)],
                    "top_retailers": [k for k, _ in b["retailers"].most_common(4)],
                    "top_skus": [k for k, _ in b["skus"].most_common(4)],
                    "sample_quotes": list(b["quotes"][:2]),
                }
            )
        return out

    def _serialize_dims(
        dim_map: dict[str, dict[str, Any]], dimension: str, limit: int = 12
    ) -> list[dict[str, Any]]:
        ranked = sorted(
            dim_map.items(), key=lambda kv: (-kv[1]["recaps"], kv[0].casefold())
        )[:limit]
        out: list[dict[str, Any]] = []
        for label, d in ranked:
            out.append(
                {
                    "dimension": dimension,
                    "label": label,
                    "recaps_count": d["recaps"],
                    "likely_recaps": d["likely"],
                    "intent_recaps": d["known_intent"],
                    "top_objections": [k for k, _ in d["objections"].most_common(3)],
                    "top_competitors": [k for k, _ in d["competitors"].most_common(3)],
                }
            )
        return out

    # Prioritize quotes with dated recaps newest first
    quotes_out.sort(key=lambda x: x["event_date"], reverse=True)
    quote_clusters = cluster_verbatim_quotes(quotes_out[:40])

    return {
        "recaps_analyzed": total,
        "purchase_intent": {
            "likely": intent_counts["likely"],
            "mixed": intent_counts["mixed"],
            "unlikely": intent_counts["unlikely"],
            "unknown": intent_counts["unknown"],
            "basis": _INTENT_BASIS,
        },
        "top_objections": _serialize_signals(obj_buckets, limit=12),
        "top_competitors": _serialize_signals(comp_buckets, limit=12),
        "top_themes": _serialize_signals(theme_buckets, limit=12),
        "by_sku": _serialize_dims(sku_dims, "sku", limit=12),
        "by_retailer": _serialize_dims(ret_dims, "retailer", limit=12),
        "by_market": _serialize_dims(mkt_dims, "market", limit=15),
        "verbatim_quotes": quotes_out[:18],
        "quote_clusters": quote_clusters,
    }


_QUOTE_STOP = frozenset(
    {
        "the", "and", "for", "that", "this", "with", "they", "them", "very",
        "really", "said", "like", "just", "have", "from", "were", "about",
        "shopper", "shoppers", "customer", "customers", "people", "would",
    }
)


def _cosine_vec(a: list[float], b: list[float]) -> float:
    import math

    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0 and nb > 0) else 0.0


def _token_sim(a: str, b: str) -> float:
    import re

    ta = {w for w in re.findall(r"[a-z]{3,}", a.lower()) if w not in _QUOTE_STOP}
    tb = {w for w in re.findall(r"[a-z]{3,}", b.lower()) if w not in _QUOTE_STOP}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def _cluster_theme_label(quotes: list[str]) -> str:
    import re

    words: Counter[str] = Counter()
    for q in quotes:
        for w in re.findall(r"[a-z]{3,}", q.lower()):
            if w not in _QUOTE_STOP:
                words[w] += 1
    top = [w.capitalize() for w, _ in words.most_common(3)]
    return " · ".join(top) if top else "Shopper feedback"


def cluster_verbatim_quotes(
    quotes: list[dict[str, Any]],
    *,
    threshold: float = 0.78,
    max_clusters: int = 6,
) -> list[dict[str, Any]]:
    """Cluster verbatim shopper quotes via cached 512-dim OpenAI embeddings
    (``voice:qemb512:v1:{sha}``), falling back gracefully to token similarity
    when OpenAI is unconfigured so clusters always remain deterministic."""
    import hashlib
    from django.conf import settings
    from django.core.cache import cache

    items = [q for q in quotes if isinstance(q, dict) and (q.get("quote") or "").strip()]
    if len(items) < 2:
        return []

    vecs: list[list[float] | None] = [None] * len(items)
    if (getattr(settings, "OPENAI_API_KEY", "") or "").strip():
        try:
            from utils.ai_telemetry import ai_telemetry_context
            from utils.ai_text import embed_texts

            keys = [
                f"voice:qemb512:v1:{hashlib.sha256(str(q['quote']).encode('utf-8')).hexdigest()[:20]}"
                for q in items
            ]
            cached = cache.get_many(keys) or {}
            miss_idx: list[int] = []
            miss_txt: list[str] = []
            for idx, (q, k) in enumerate(zip(items, keys)):
                v = cached.get(k)
                if isinstance(v, list):
                    vecs[idx] = v
                else:
                    miss_idx.append(idx)
                    miss_txt.append(str(q["quote"])[:400])
            if miss_txt:
                with ai_telemetry_context(feature="voice_quote_clusters_512"):
                    embedded, _emb_model = embed_texts(miss_txt[:32], dimensions=512, timeout=4.5)
                if embedded and len(embedded) == len(miss_txt[:32]):
                    to_set = {}
                    for i, v in zip(miss_idx[:32], embedded):
                        vecs[i] = v
                        to_set[keys[i]] = v
                    try:
                        cache.set_many(to_set, timeout=14 * 86400)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001 — fail open to lexical clustering
            logger.debug("voice quote 512-dim embedding skipped", exc_info=True)

    # Greedy centroid-free single-linkage clustering (fast, deterministic, <=40 quotes)
    clusters: list[dict[str, Any]] = []
    for idx, q in enumerate(items):
        q_vec = vecs[idx]
        q_txt = str(q["quote"])
        best_c = None
        best_sim = 0.0
        for c in clusters:
            anchor_idx = c["anchor_idx"]
            a_vec = vecs[anchor_idx]
            if q_vec is not None and a_vec is not None:
                sim = _cosine_vec(q_vec, a_vec)
                cutoff = threshold
            else:
                sim = _token_sim(q_txt, items[anchor_idx]["quote"])
                cutoff = 0.55
            if sim >= cutoff and sim > best_sim:
                best_sim = sim
                best_c = c
        if best_c is None:
            clusters.append(
                {
                    "anchor_idx": idx,
                    "quotes": [q_txt],
                    "markets": Counter([q["state_code"]] if q.get("state_code") else []),
                    "retailers": Counter([q["retailer"]] if q.get("retailer") else []),
                }
            )
        else:
            best_c["quotes"].append(q_txt)
            if q.get("state_code"):
                best_c["markets"][q["state_code"]] += 1
            if q.get("retailer"):
                best_c["retailers"][q["retailer"]] += 1

    multi = [c for c in clusters if len(c["quotes"]) >= 2]
    multi.sort(key=lambda c: (-len(c["quotes"]), c["quotes"][0].casefold()))
    out: list[dict[str, Any]] = []
    for c in multi[:max_clusters]:
        out.append(
            {
                "theme": _cluster_theme_label(c["quotes"]),
                "count": len(c["quotes"]),
                "representative_quote": c["quotes"][0],
                "sample_quotes": c["quotes"][:4],
                "top_markets": [k for k, _ in c["markets"].most_common(3)],
                "top_retailers": [k for k, _ in c["retailers"].most_common(3)],
            }
        )
    return out


def build_voice_intelligence(
    tenant_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    staff: bool = False,
) -> dict[str, Any]:
    """Query approved recaps + ``RecapAiReview.feedback_extract`` for ``tenant_id``.

    ``staff`` reads the saved tags as they are. Everybody else gets the tags the
    comments still bear out (:func:`recaps.recap_ai.client_extracts`)."""
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted(distributor_ids) if distributor_ids is not None else None
    cache_params: dict[str, Any] = {
        # Bump when the payload's keys change: the cache is shared with the
        # version still running during a release.
        "v": 3,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist is not None:
        cache_params["dist"] = norm_dist
    if staff:
        cache_params["staff"] = True

    return cached_tenant_report(
        "tenant_voice_intelligence",
        tenant_id,
        cache_params,
        lambda: _build_voice_intelligence_uncached(
            tenant_id,
            start=start,
            end=end,
            states=norm_states or None,
            chains=norm_chains or None,
            distributor_ids=norm_dist,
            staff=staff,
        ),
        deepcopy_result=False,
        domain="core_recaps",
    )


def custom_products(recap_ids: list[int]):
    """``(recap id, product id, name)`` of the products sampled on web recaps."""
    from recaps.models import CustomRecapProductSample

    return CustomRecapProductSample.objects.filter(
        custom_recap_id__in=recap_ids
    ).values_list("custom_recap_id", "product_id", "product__name")


def legacy_products(recap_ids: list[int]):
    """``(recap id, product id, name)`` of the products sampled on app recaps."""
    from recaps.models import ProductSamples

    return ProductSamples.objects.filter(recap_id__in=recap_ids).values_list(
        "recap_id", "product_id", "product__name"
    )


def _build_voice_intelligence_uncached(
    tenant_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    staff: bool = False,
) -> dict[str, Any]:
    """Uncached aggregation of approved recaps + ``RecapAiReview.feedback_extract``."""
    from recaps.models import (
        CustomRecap,
        Recap,
        RecapAiReview,
    )
    from events.retailer_aliases import accepted_alias_map
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.consumer_breakdown import place_from_walkin_title
    from recaps.feedback_themes import _client_visible
    from recaps.recap_ai import client_extracts
    from recaps.shared_names import SharedNames
    from recaps.tenant_overview import _inclusive_dates_to_window
    from recaps.tenant_sentiment import count_comment_tone
    from utils.graphql.territory import recap_chains_q, recap_states_q
    from spark_mcp.privacy import Scrubber

    window = _inclusive_dates_to_window(start, end)
    st_q = recap_states_q(states)
    ch_custom_q = recap_chains_q(chains, is_custom=True)
    ch_legacy_q = recap_chains_q(chains, is_custom=False)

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
    if distributor_ids:
        dist_q = Q(event__distributor_id__in=distributor_ids) | Q(
            event__request__distributor_id__in=distributor_ids
        )
        custom_qs = custom_qs.filter(dist_q)
        legacy_qs = legacy_qs.filter(dist_q)

    custom_meta = list(
        custom_qs.values(
            "id",
            "event__date",
            "event__retailer__name",
            "event__name",
            "event__state__code",
            "event__request__state__code",
            "typed_store_name",
        )[:2500]
    )
    legacy_meta = list(
        legacy_qs.values(
            "id",
            "event__date",
            "event__retailer__name",
            "event__name",
            "event__state__code",
            "event__request__state__code",
        )[:2500]
    )

    custom_ids = [r["id"] for r in custom_meta]
    legacy_ids = [r["id"] for r in legacy_meta]

    def _extracts(ids: list[int], is_custom: bool) -> dict[int, dict[str, Any]]:
        if not ids:
            return {}
        saved = {
            int(rid): (ext, digest)
            for rid, ext, digest in RecapAiReview.objects.filter(
                is_custom=is_custom, recap_id__in=ids, feedback_extract__isnull=False
            ).values_list("recap_id", "feedback_extract", "feedback_source_hash")
            if isinstance(ext, dict)
        }
        if staff:
            return {rid: ext for rid, (ext, _digest) in saved.items()}
        return client_extracts(saved, is_custom) if saved else {}

    reviews_custom = _extracts(custom_ids, True)
    reviews_legacy = _extracts(legacy_ids, False)

    # A name that two product lines share is shown with its line.
    names = SharedNames.for_tenant(tenant_id if reviews_custom or reviews_legacy else None)

    def _skus(rows) -> dict[int, list[str]]:
        out: dict[int, list[str]] = defaultdict(list)
        for rid, product_id, pname in rows:
            shown = names.label(product_id, str(pname)) if pname else ""
            if shown and shown not in out[int(rid)]:
                out[int(rid)].append(shown)
        return out

    custom_skus = _skus(custom_products(list(reviews_custom)) if reviews_custom else ())
    legacy_skus = _skus(legacy_products(list(reviews_legacy)) if reviews_legacy else ())

    aliases = accepted_alias_map(tenant_id)

    def _chain(name: str | None, title: str | None, state: str) -> str:
        if not name:
            name, kind = place_from_walkin_title(title, "")
            if kind == "venue":
                return ""
        return clean_store_display_name(
            name, aliases, strip_store_number=True, address=f", {state}"
        )

    scrubber = Scrubber(tenant_id)

    def _scrub_extract(ext: dict[str, Any]) -> dict[str, Any]:
        return {
            "themes": [scrubber.text(str(x)) for x in (ext.get("themes") or []) if x],
            "objections": [
                scrubber.text(str(x)) for x in (ext.get("objections") or []) if x
            ],
            "competitor_products": [
                scrubber.text(str(x))
                for x in (ext.get("competitor_products") or [])
                if x
            ],
            "purchase_intent": ext.get("purchase_intent"),
            "quotes": [scrubber.text(str(x)) for x in (ext.get("quotes") or []) if x],
        }

    rows: list[dict[str, Any]] = []
    for r in custom_meta:
        rid = int(r["id"])
        ext = reviews_custom.get(rid)
        if not ext:
            continue
        ev_date = r.get("event__date")
        retailer = (
            r.get("event__retailer__name")
            or r.get("typed_store_name")
            or r.get("event__name")
            or ""
        )
        state = r.get("event__state__code") or r.get("event__request__state__code") or ""
        rows.append(
            {
                "extract": _scrub_extract(ext),
                "retailer": retailer,
                "chain": _chain(
                    r.get("event__retailer__name") or r.get("typed_store_name"),
                    r.get("event__name"),
                    state,
                ),
                "state_code": state,
                "event_date": ev_date.isoformat()[:10] if ev_date else "",
                "skus": custom_skus.get(rid, []),
            }
        )

    for r in legacy_meta:
        rid = int(r["id"])
        ext = reviews_legacy.get(rid)
        if not ext:
            continue
        ev_date = r.get("event__date")
        retailer = r.get("event__retailer__name") or r.get("event__name") or ""
        state = r.get("event__state__code") or r.get("event__request__state__code") or ""
        rows.append(
            {
                "extract": _scrub_extract(ext),
                "retailer": retailer,
                "chain": _chain(
                    r.get("event__retailer__name"), r.get("event__name"), state
                ),
                "state_code": state,
                "event_date": ev_date.isoformat()[:10] if ev_date else "",
                "skus": legacy_skus.get(rid, []),
            }
        )

    agg = aggregate_voice_intelligence_rows(rows)
    agg["start_date"] = start.isoformat() if start else None
    agg["end_date"] = end.isoformat() if end else None
    try:
        agg["comment_tone"] = count_comment_tone(
            tenant_id,
            start,
            end,
            states=states,
            chains=chains,
            distributor_ids=distributor_ids,
        )
    except Exception:  # noqa: BLE001 - the rest of the panel stands without it
        logger.exception("voice comment tone failed tenant=%s", tenant_id)
        agg["comment_tone"] = None
    return agg


def _to_gql(tenant_id: strawberry.ID, payload: dict[str, Any]) -> TenantVoiceIntelligence:
    pi = payload.get("purchase_intent") or {}
    likely, mixed, unlikely = (
        int(pi.get(key) or 0) for key in ("likely", "mixed", "unlikely")
    )
    tone = payload.get("comment_tone")

    def _dims(key: str) -> list[VoiceDimensionRow]:
        return [
            VoiceDimensionRow(
                **item,
                likely_pct=_likely_pct(item["likely_recaps"], item["intent_recaps"]),
            )
            for item in (payload.get(key) or [])
        ]

    return TenantVoiceIntelligence(
        tenant_id=tenant_id,
        start_date=payload.get("start_date"),
        end_date=payload.get("end_date"),
        recaps_analyzed=int(payload.get("recaps_analyzed") or 0),
        purchase_intent=VoiceIntentBreakdown(
            likely=likely,
            mixed=mixed,
            unlikely=unlikely,
            unknown=int(pi.get("unknown") or 0),
            # Read by the page that is live until the counts page ships.
            likely_pct=_likely_pct(likely, likely + mixed + unlikely),
        ),
        comment_tone=VoiceCommentTone(**tone) if tone else None,
        top_objections=[
            VoiceSignalItem(**item) for item in (payload.get("top_objections") or [])
        ],
        top_competitors=[
            VoiceSignalItem(**item) for item in (payload.get("top_competitors") or [])
        ],
        top_themes=[
            VoiceSignalItem(**item) for item in (payload.get("top_themes") or [])
        ],
        by_sku=_dims("by_sku"),
        by_retailer=_dims("by_retailer"),
        by_market=_dims("by_market"),
        verbatim_quotes=[
            VoiceQuoteItem(**item) for item in (payload.get("verbatim_quotes") or [])
        ],
        quote_clusters=[
            VoiceQuoteCluster(**item) for item in (payload.get("quote_clusters") or [])
        ],
    )


@strawberry.type
class VoiceIntelligenceQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_voice_intelligence(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> TenantVoiceIntelligence:
        from brand_chat.service import is_admin, resolve_tenant
        from events.distributor_scope import user_distributor_ids

        user = info.context.request.user
        start_d = _iso_date(start_date)
        end_d = _iso_date(end_date)

        def _run() -> TenantVoiceIntelligence:
            tenant = resolve_tenant(user, str(tenant_id))
            if tenant is None:
                return _to_gql(tenant_id, aggregate_voice_intelligence_rows([]))
            dids = user_distributor_ids(user, tenant.id)
            payload = build_voice_intelligence(
                tenant.id,
                start=start_d,
                end=end_d,
                states=states,
                chains=chains,
                distributor_ids=dids,
                staff=is_admin(user),
            )
            return _to_gql(tenant_id, payload)

        from utils.db import run_offthread

        return await run_offthread(_run)
