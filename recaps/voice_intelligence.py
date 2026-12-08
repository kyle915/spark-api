"""Shopper Objections, Purchase-Intent & Competitor Intelligence (Zero Extra AI Cost).

Aggregates already-extracted ``RecapAiReview.feedback_extract`` JSON payloads
across approved, non-archived recaps (both CustomRecap and legacy Recap) by
SKU, retailer banner, and market (state). Scrubs any ambassador names before
returning verbatim shopper quotes so the output is 100% brand-safe.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import date
from typing import Any

import strawberry
from asgiref.sync import sync_to_async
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
class TenantVoiceIntelligence:
    tenant_id: strawberry.ID
    start_date: str | None = None
    end_date: str | None = None
    recaps_analyzed: int = 0
    purchase_intent: VoiceIntentBreakdown = strawberry.field(
        default_factory=VoiceIntentBreakdown
    )
    top_objections: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    top_competitors: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    top_themes: list[VoiceSignalItem] = strawberry.field(default_factory=list)
    by_sku: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    by_retailer: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    by_market: list[VoiceDimensionRow] = strawberry.field(default_factory=list)
    verbatim_quotes: list[VoiceQuoteItem] = strawberry.field(default_factory=list)


def aggregate_voice_intelligence_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure aggregation over recap rows containing ``feedback_extract`` dicts.

    Each row carries:
      - ``extract``: dict with ``themes``, ``objections``, ``competitor_products``,
        ``purchase_intent``, ``quotes``
      - ``retailer``: str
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
                if retailer:
                    b["retailers"][retailer] += 1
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

    known_intent = (
        intent_counts["likely"] + intent_counts["mixed"] + intent_counts["unlikely"]
    )
    likely_pct = (
        round((intent_counts["likely"] / known_intent) * 100.0, 1)
        if known_intent > 0
        else None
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
            lp = (
                round((d["likely"] / d["known_intent"]) * 100.0, 1)
                if d["known_intent"] > 0
                else None
            )
            out.append(
                {
                    "dimension": dimension,
                    "label": label,
                    "recaps_count": d["recaps"],
                    "likely_pct": lp,
                    "top_objections": [k for k, _ in d["objections"].most_common(3)],
                    "top_competitors": [k for k, _ in d["competitors"].most_common(3)],
                }
            )
        return out

    # Prioritize quotes with dated recaps newest first
    quotes_out.sort(key=lambda x: x["event_date"], reverse=True)

    return {
        "recaps_analyzed": total,
        "purchase_intent": {
            "likely": intent_counts["likely"],
            "mixed": intent_counts["mixed"],
            "unlikely": intent_counts["unlikely"],
            "unknown": intent_counts["unknown"],
            "likely_pct": likely_pct,
        },
        "top_objections": _serialize_signals(obj_buckets, limit=12),
        "top_competitors": _serialize_signals(comp_buckets, limit=12),
        "top_themes": _serialize_signals(theme_buckets, limit=12),
        "by_sku": _serialize_dims(sku_dims, "sku", limit=12),
        "by_retailer": _serialize_dims(ret_dims, "retailer", limit=12),
        "by_market": _serialize_dims(mkt_dims, "market", limit=15),
        "verbatim_quotes": quotes_out[:18],
    }


def build_voice_intelligence(
    tenant_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Query approved recaps + ``RecapAiReview.feedback_extract`` for ``tenant_id``."""
    from recaps.models import (
        CustomRecap,
        CustomRecapProductSample,
        ProductSamples,
        Recap,
        RecapAiReview,
    )
    from recaps.tenant_overview import (
        _client_visible,
        _inclusive_dates_to_window,
        recap_chains_q,
        recap_states_q,
    )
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

    reviews_custom: dict[int, dict[str, Any]] = {}
    if custom_ids:
        for rid, ext in RecapAiReview.objects.filter(
            is_custom=True, recap_id__in=custom_ids, feedback_extract__isnull=False
        ).values_list("recap_id", "feedback_extract"):
            if isinstance(ext, dict):
                reviews_custom[int(rid)] = ext

    reviews_legacy: dict[int, dict[str, Any]] = {}
    if legacy_ids:
        for rid, ext in RecapAiReview.objects.filter(
            is_custom=False, recap_id__in=legacy_ids, feedback_extract__isnull=False
        ).values_list("recap_id", "feedback_extract"):
            if isinstance(ext, dict):
                reviews_legacy[int(rid)] = ext

    custom_skus: dict[int, list[str]] = defaultdict(list)
    if reviews_custom:
        for rid, pname in CustomRecapProductSample.objects.filter(
            custom_recap_id__in=list(reviews_custom.keys())
        ).values_list("custom_recap_id", "product__name"):
            if pname and pname not in custom_skus[int(rid)]:
                custom_skus[int(rid)].append(str(pname))

    legacy_skus: dict[int, list[str]] = defaultdict(list)
    if reviews_legacy:
        for rid, pname in ProductSamples.objects.filter(
            recap_id__in=list(reviews_legacy.keys())
        ).values_list("recap_id", "product__name"):
            if pname and pname not in legacy_skus[int(rid)]:
                legacy_skus[int(rid)].append(str(pname))

    scrubber = Scrubber(tenant_id)

    def _scrub_extract(ext: dict[str, Any]) -> dict[str, Any]:
        return {
            "themes": [scrubber.scrub(str(x)) for x in (ext.get("themes") or []) if x],
            "objections": [
                scrubber.scrub(str(x)) for x in (ext.get("objections") or []) if x
            ],
            "competitor_products": [
                scrubber.scrub(str(x))
                for x in (ext.get("competitor_products") or [])
                if x
            ],
            "purchase_intent": ext.get("purchase_intent"),
            "quotes": [scrubber.scrub(str(x)) for x in (ext.get("quotes") or []) if x],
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
                "state_code": state,
                "event_date": ev_date.isoformat()[:10] if ev_date else "",
                "skus": legacy_skus.get(rid, []),
            }
        )

    agg = aggregate_voice_intelligence_rows(rows)
    agg["start_date"] = start.isoformat() if start else None
    agg["end_date"] = end.isoformat() if end else None
    return agg


def _to_gql(tenant_id: strawberry.ID, payload: dict[str, Any]) -> TenantVoiceIntelligence:
    pi = payload.get("purchase_intent") or {}
    return TenantVoiceIntelligence(
        tenant_id=tenant_id,
        start_date=payload.get("start_date"),
        end_date=payload.get("end_date"),
        recaps_analyzed=int(payload.get("recaps_analyzed") or 0),
        purchase_intent=VoiceIntentBreakdown(
            likely=int(pi.get("likely") or 0),
            mixed=int(pi.get("mixed") or 0),
            unlikely=int(pi.get("unlikely") or 0),
            unknown=int(pi.get("unknown") or 0),
            likely_pct=pi.get("likely_pct"),
        ),
        top_objections=[
            VoiceSignalItem(**item) for item in (payload.get("top_objections") or [])
        ],
        top_competitors=[
            VoiceSignalItem(**item) for item in (payload.get("top_competitors") or [])
        ],
        top_themes=[
            VoiceSignalItem(**item) for item in (payload.get("top_themes") or [])
        ],
        by_sku=[VoiceDimensionRow(**item) for item in (payload.get("by_sku") or [])],
        by_retailer=[
            VoiceDimensionRow(**item) for item in (payload.get("by_retailer") or [])
        ],
        by_market=[
            VoiceDimensionRow(**item) for item in (payload.get("by_market") or [])
        ],
        verbatim_quotes=[
            VoiceQuoteItem(**item) for item in (payload.get("verbatim_quotes") or [])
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
        from brand_chat.service import resolve_tenant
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
            )
            return _to_gql(tenant_id, payload)

        return await sync_to_async(_run, thread_sensitive=True)()
