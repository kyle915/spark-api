"""Grounded Executive & Shelf Merchandising AI Briefs (zero DB migrations).

Uses :func:`utils.ai_text.generate_summary` with ``reasoning=True``
(``gpt-6.2-sol`` primary with 24h prompt caching + automatic
``claude-sonnet-5-5`` cross-provider hot failover), verifies every numeral
against the supplied facts block with
:func:`recaps.explain_text.unsupported_numbers` (1 corrective retry, then
deterministic facts-grounded fallback), and caches results per tenant and
filter window via :func:`recaps.report_cache.cached_tenant_report`.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, timedelta
from typing import Any, Callable

import strawberry
from django.utils import timezone

from recaps.explain_text import unsupported_numbers
from recaps.report_cache import cached_tenant_report
from utils.ai_text import AiUnavailable, generate_summary, repair_utf8_mojibake
from utils.graphql.territory import normalize_chains, normalize_states

logger = logging.getLogger(__name__)


@strawberry.type
class ReportAiBrief:
    """Grounded AI executive or merchandising readout (cached per window)."""

    ok: bool
    headline: str
    summary: str
    bullets: list[str] = strawberry.field(default_factory=list)
    generated_at: str | None = None
    reason: str | None = None

_PROGRAM_BRIEF_SYSTEM_PROMPT = (
    "You are an executive brand-marketing analyst writing a crisp client-facing "
    "program readout for a consumer packaged goods (CPG) brand.\n"
    "RULES:\n"
    "1. Return ONLY a JSON object with keys: "
    '{"headline": string, "summary": string, "bullets": [string, string, string]}.\n'
    "2. headline: 6-12 words naming the core story of the period.\n"
    "3. summary: 2-3 clear sentences explaining what changed, why it moved, and "
    "what stands out across volume, conversion, and shopper feedback.\n"
    "4. bullets: 3 concise, concrete action recommendations (rebook, restock, "
    "pricing, or flavor focus) grounded strictly in the FACTS.\n"
    "5. STRICT GROUNDING: Cite ONLY numbers that appear verbatim in the FACTS "
    "block. Never invent, extrapolate, estimate, or round into new numbers. "
    "Never mention internal staffing roles, ambassadors, OCR, or AI models.\n"
)

_SHELF_BRIEF_SYSTEM_PROMPT = (
    "You are a CPG retail merchandising strategist writing a client-facing "
    "Shelf & Shopper Action Brief for brand and broker leaders.\n"
    "RULES:\n"
    "1. Return ONLY a JSON object with keys: "
    '{"headline": string, "summary": string, "bullets": [string, string, string]}.\n'
    "2. headline: 6-12 words capturing shelf health and priority execution risk.\n"
    "3. summary: 1-2 crisp sentences connecting on-shelf availability (OSA), "
    "price-tag compliance, pricing drift, and shopper objections or competitor pressure.\n"
    "4. bullets: 3 actionable merchandising/broker steps referencing specific "
    "stores, banners, markets, or competitors present in the FACTS.\n"
    "5. STRICT GROUNDING: Cite ONLY numbers that appear verbatim in the FACTS "
    "block. Never invent or extrapolate figures. Never mention internal ops roles, "
    "OCR, or AI models.\n"
)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)
_BULLET_PREFIX_RE = re.compile(r"^(?:[-*•]|\d+[.)])\s+")


def _resolve_date_span(
    start_date: date | None,
    end_date: date | None,
    *,
    default_days: int = 30,
) -> tuple[date, date]:
    today = timezone.localdate()
    eff_end = end_date or today
    eff_start = start_date or (eff_end - timedelta(days=max(default_days - 1, 0)))
    if eff_start > eff_end:
        eff_start, eff_end = eff_end, eff_start
    return eff_start, eff_end


def _parse_brief_payload(raw: str) -> tuple[str, str, list[str]]:
    """Extract ``(headline, summary, bullets)`` from JSON or clean plain text."""
    cleaned = repair_utf8_mojibake((raw or "").strip())
    if not cleaned:
        return "", "", []

    stripped = _FENCE_RE.sub("", cleaned).strip()
    start_idx = stripped.find("{")
    end_idx = stripped.rfind("}")
    if start_idx != -1 and end_idx > start_idx:
        candidate = stripped[start_idx : end_idx + 1]
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                headline = repair_utf8_mojibake(str(obj.get("headline") or "").strip())
                summary = repair_utf8_mojibake(str(obj.get("summary") or "").strip())
                raw_bullets = obj.get("bullets") or []
                bullets = [
                    _BULLET_PREFIX_RE.sub("", repair_utf8_mojibake(str(b).strip()))
                    for b in raw_bullets
                    if str(b).strip()
                ][:3]
                if summary or bullets:
                    return headline, summary, bullets
        except Exception:  # noqa: BLE001
            pass

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    bullets: list[str] = []
    prose: list[str] = []
    for ln in lines:
        if _BULLET_PREFIX_RE.match(ln):
            bullets.append(_BULLET_PREFIX_RE.sub("", ln).strip())
        else:
            prose.append(ln)
    headline = prose[0][:140] if len(prose) >= 2 and len(prose[0]) <= 110 else ""
    summary = " ".join(prose[1:] if headline else prose).strip()
    return headline, summary, bullets[:3]


def _generate_grounded_brief(
    system_prompt: str,
    facts_block: str,
    *,
    cache_key_hint: str,
    fallback_fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run ``generate_summary(reasoning=True)`` with ``unsupported_numbers`` verification."""
    generated_at = timezone.now().isoformat()
    prompt = f"FACTS:\n{facts_block}\n\nWrite the JSON brief now."

    def _attempt(user_prompt: str) -> tuple[str, str, list[str], list[str]]:
        raw = generate_summary(
            system_prompt,
            user_prompt,
            max_tokens=700,
            reasoning=True,
            prompt_cache_key=cache_key_hint,
        )
        headline, summary, bullets = _parse_brief_payload(raw)
        combined = "\n".join(p for p in [headline, summary, *bullets] if p)
        bad = unsupported_numbers(combined, facts_block) if combined else ["empty"]
        return headline, summary, bullets, bad

    try:
        headline, summary, bullets, bad = _attempt(prompt)
        if bad and (summary or bullets):
            retry_prompt = (
                f"FACTS:\n{facts_block}\n\n"
                f"Your previous draft included unsupported numbers ({', '.join(bad[:8])}). "
                "Rewrite the JSON brief using ONLY exact figures printed in FACTS."
            )
            headline, summary, bullets, bad = _attempt(retry_prompt)

        if not bad and (summary or bullets):
            return {
                "ok": True,
                "headline": headline or "Executive readout",
                "summary": summary,
                "bullets": bullets,
                "generated_at": generated_at,
                "reason": None,
            }
        logger.info(
            "ai_report_briefs grounding fallback key=%s bad=%s",
            cache_key_hint,
            bad[:6],
        )
    except AiUnavailable as exc:
        logger.info("ai_report_briefs AI unavailable key=%s err=%s", cache_key_hint, exc)
    except Exception:  # noqa: BLE001
        logger.exception("ai_report_briefs generation failed key=%s", cache_key_hint)

    fallback = fallback_fn()
    fallback.setdefault("generated_at", generated_at)
    return fallback


def _pct_delta_str(cur: int, prev: int) -> str | None:
    if prev <= 0:
        return None
    delta = round(((cur - prev) / float(prev)) * 100.0, 1)
    sign = "+" if delta > 0 else ""
    return f"{sign}{delta:.1f}%"


def generate_program_executive_brief(
    tenant_id: int,
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build (and cache) a grounded executive brief for a brand's reporting window."""
    eff_start, eff_end = _resolve_date_span(start_date, end_date, default_days=30)
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted(distributor_ids) if distributor_ids is not None else None

    cache_params: dict[str, Any] = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist is not None:
        cache_params["dist"] = norm_dist

    def _compute() -> dict[str, Any]:
        from recaps.tenant_overview import (
            _inclusive_dates_to_window,
            _tenant_event_recap_counts_window,
            _tenant_kpi_totals_window,
            conversion_window_totals,
            tenant_sku_pulse,
        )
        from recaps.voice_intelligence import build_voice_intelligence

        scope_kw: dict[str, Any] = {}
        if norm_states:
            scope_kw["states"] = norm_states
        if norm_chains:
            scope_kw["chains"] = norm_chains
        if norm_dist is not None:
            scope_kw["distributor_ids"] = norm_dist

        window = _inclusive_dates_to_window(eff_start, eff_end)
        span_days = (eff_end - eff_start).days + 1
        prior_end = eff_start - timedelta(days=1)
        prior_start = prior_end - timedelta(days=max(span_days - 1, 0))
        prior_window = _inclusive_dates_to_window(prior_start, prior_end)

        kpis = _tenant_kpi_totals_window(int(tenant_id), window, **scope_kw)
        ev_count, recap_count = _tenant_event_recap_counts_window(
            int(tenant_id), window, **scope_kw
        )
        conv = conversion_window_totals(int(tenant_id), eff_start, eff_end, **scope_kw)
        prior_kpis = _tenant_kpi_totals_window(int(tenant_id), prior_window, **scope_kw)
        prior_ev, prior_recaps = _tenant_event_recap_counts_window(
            int(tenant_id), prior_window, **scope_kw
        )
        prior_conv = conversion_window_totals(
            int(tenant_id), prior_start, prior_end, **scope_kw
        )

        sampled = int(kpis.consumers_reached or 0)
        sold = int(kpis.products_sold or 0)
        prior_sampled = int(prior_kpis.consumers_reached or 0)
        prior_sold = int(prior_kpis.products_sold or 0)

        conv_base = int(conv.get("base") or 0)
        conv_sold = int(conv.get("sold") or 0)
        conv_pct = round((conv_sold / float(conv_base)) * 100.0, 1) if conv_base > 0 else None

        p_conv_base = int(prior_conv.get("base") or 0)
        p_conv_sold = int(prior_conv.get("sold") or 0)
        p_conv_pct = (
            round((p_conv_sold / float(p_conv_base)) * 100.0, 1)
            if p_conv_base > 0
            else None
        )

        if int(ev_count or 0) == 0 and int(recap_count or 0) == 0 and sampled == 0 and sold == 0:
            return {
                "ok": False,
                "headline": "",
                "summary": "",
                "bullets": [],
                "generated_at": timezone.now().isoformat(),
                "reason": "No approved activation data in this reporting period yet.",
            }

        sku_pulse = tenant_sku_pulse(
            int(tenant_id), eff_start, eff_end, limit=3, **scope_kw
        )
        voice = build_voice_intelligence(
            int(tenant_id), start=eff_start, end=eff_end, **scope_kw
        )

        lines: list[str] = [
            f"Reporting window: {eff_start.isoformat()} to {eff_end.isoformat()} ({span_days} days)",
            f"Events run: {int(ev_count or 0)} (prior period: {int(prior_ev or 0)})",
            f"Approved recaps: {int(recap_count or 0)} (prior period: {int(prior_recaps or 0)})",
            f"Consumers sampled: {sampled:,} (prior period: {prior_sampled:,})",
            f"Units sold: {sold:,} (prior period: {prior_sold:,})",
        ]
        sampled_delta = _pct_delta_str(sampled, prior_sampled)
        if sampled_delta:
            lines.append(f"Consumers sampled change vs prior period: {sampled_delta}")
        sold_delta = _pct_delta_str(sold, prior_sold)
        if sold_delta:
            lines.append(f"Units sold change vs prior period: {sold_delta}")
        if conv_pct is not None:
            lines.append(
                f"Conversion rate: {conv_pct:.1f}% ({conv_sold:,} units from {conv_base:,} conversion-eligible samples)"
            )
            if p_conv_pct is not None and conv_base >= 10 and p_conv_base >= 10:
                pp = round(conv_pct - p_conv_pct, 1)
                sign = "+" if pp > 0 else ""
                lines.append(
                    f"Prior conversion rate: {p_conv_pct:.1f}% (change: {sign}{pp:.1f} percentage points)"
                )

        sku_items = (sku_pulse or {}).get("items") or []
        if sku_items:
            sku_parts = [
                f"{it['product']} ({int(it['samples']):,} samples)"
                for it in sku_items[:3]
                if it.get("product")
            ]
            if sku_parts:
                lines.append("Top sampled SKUs: " + "; ".join(sku_parts))

        pi = (voice or {}).get("purchase_intent") or {}
        if pi.get("likely_pct") is not None:
            lines.append(f"Shopper purchase intent (likely): {pi['likely_pct']}%")
        top_themes = (voice or {}).get("top_themes") or []
        if top_themes:
            lines.append(
                "Top shopper praise themes: "
                + "; ".join(f"{t['label']} ({t['mentions']} mentions)" for t in top_themes[:3])
            )
        top_objections = (voice or {}).get("top_objections") or []
        if top_objections:
            lines.append(
                "Top shopper objections: "
                + "; ".join(f"{o['label']} ({o['mentions']} mentions)" for o in top_objections[:3])
            )
        top_markets = (voice or {}).get("by_market") or []
        if top_markets:
            lines.append(
                "Active markets: "
                + "; ".join(
                    f"{m['label']} ({m['recaps']} recaps)" for m in top_markets[:3]
                )
            )

        facts_block = "\n".join(lines)

        def _fallback() -> dict[str, Any]:
            conv_clause = (
                f" at {conv_pct:.1f}% conversion ({conv_sold:,} of {conv_base:,} eligible samples)"
                if conv_pct is not None
                else ""
            )
            delta_clause = (
                f" Units sold moved {sold_delta} versus the prior {span_days}-day window."
                if sold_delta
                else ""
            )
            summary = (
                f"Across {int(ev_count or 0)} events from {eff_start.isoformat()} to "
                f"{eff_end.isoformat()}, the program sampled {sampled:,} consumers and "
                f"drove {sold:,} units sold{conv_clause}.{delta_clause}"
            )
            fb_bullets: list[str] = []
            if sku_items:
                top_sku = sku_items[0]
                fb_bullets.append(
                    f"Prioritize inventory behind {top_sku['product']}, which led sampling with {int(top_sku['samples']):,} samples."
                )
            if top_objections:
                top_obj = top_objections[0]
                fb_bullets.append(
                    f"Address the top shopper objection — {top_obj['label']} ({top_obj['mentions']} mentions) — in upcoming demo talking points."
                )
            if top_themes:
                top_th = top_themes[0]
                fb_bullets.append(
                    f"Reinforce {top_th['label']} ({top_th['mentions']} mentions) across shelf signage and buyer follow-ups."
                )
            if not fb_bullets:
                fb_bullets.append(
                    f"Build on momentum across {int(recap_count or 0)} approved recaps by rebooking top-converting doors."
                )
            return {
                "ok": True,
                "headline": f"Program readout ({eff_start.isoformat()} to {eff_end.isoformat()})",
                "summary": summary,
                "bullets": fb_bullets[:3],
                "reason": None,
            }

        return _generate_grounded_brief(
            _PROGRAM_BRIEF_SYSTEM_PROMPT,
            facts_block,
            cache_key_hint=f"spark:prog_brief:t{tenant_id}",
            fallback_fn=_fallback,
        )

    return cached_tenant_report(
        "tenant_program_ai_brief",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=3600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
    )


def generate_shelf_merchandising_brief(
    tenant_id: int,
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build (and cache) a grounded Shelf + Shopper Voice merchandising action brief."""
    eff_start, eff_end = _resolve_date_span(start_date, end_date, default_days=90)
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted(distributor_ids) if distributor_ids is not None else None

    cache_params: dict[str, Any] = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist is not None:
        cache_params["dist"] = norm_dist

    def _compute() -> dict[str, Any]:
        from recaps.shelf_voice_hub import build_shelf_voice_hub
        from recaps.voice_intelligence import build_voice_intelligence

        hub_kwargs: dict[str, Any] = {}
        voice_kwargs: dict[str, Any] = {}
        if norm_states:
            hub_kwargs["states"] = norm_states
            voice_kwargs["states"] = norm_states
        if norm_chains:
            hub_kwargs["chains"] = norm_chains
            voice_kwargs["chains"] = norm_chains
        if norm_dist is not None:
            voice_kwargs["distributor_ids"] = norm_dist

        hub = build_shelf_voice_hub(int(tenant_id), eff_start, eff_end, **hub_kwargs)
        voice = build_voice_intelligence(
            int(tenant_id), start=eff_start, end=eff_end, **voice_kwargs
        )

        audited = int(hub.get("audited_visits") or 0)
        stores = hub.get("stores") or []
        promos = hub.get("competitor_promos") or []
        if audited == 0 and not stores and not promos:
            return {
                "ok": False,
                "headline": "",
                "summary": "",
                "bullets": [],
                "generated_at": timezone.now().isoformat(),
                "reason": "No shelf audits or competitor observations in this window yet.",
            }

        osa_pct = hub.get("osa_rate_pct")
        tag_pct = hub.get("price_tag_rate_pct")
        on_shelf = int(hub.get("on_shelf_count") or 0)
        not_found = int(hub.get("not_found_count") or 0)
        missing_tags = int(hub.get("missing_tag_count") or 0)
        oos_gaps = int(hub.get("oos_gaps_count") or 0)
        median_price = hub.get("median_price")
        min_price = hub.get("min_price")
        max_price = hub.get("max_price")

        lines: list[str] = [
            f"Window: {hub.get('start_date') or eff_start.isoformat()} to {hub.get('end_date') or eff_end.isoformat()}",
            f"Audited store visits: {audited} ({on_shelf} on shelf, {not_found} not found)",
        ]
        if osa_pct is not None:
            lines.append(f"On-shelf availability (OSA): {osa_pct}%")
        if hub.get("osa_delta_pp") is not None:
            sign = "+" if float(hub["osa_delta_pp"]) > 0 else ""
            lines.append(f"OSA change vs prior window: {sign}{hub['osa_delta_pp']} pp")
        if tag_pct is not None:
            lines.append(f"Price tag visibility: {tag_pct}% ({missing_tags} visits missing price tags)")
        if oos_gaps > 0:
            lines.append(f"Out-of-stock gaps observed: {oos_gaps}")
        if median_price:
            price_range = (
                f" (range ${min_price} to ${max_price})"
                if min_price and max_price and min_price != max_price
                else ""
            )
            lines.append(f"Median shelf price: ${median_price}{price_range}")

        risk_stores = [
            s
            for s in stores
            if s.get("not_found_visits", 0) > 0
            or s.get("missing_tag_visits", 0) > 0
            or s.get("oos_gap_visits", 0) > 0
        ][:5]
        if risk_stores:
            store_parts = []
            for s in risk_stores:
                issues = []
                if s.get("not_found_visits"):
                    issues.append(f"{s['not_found_visits']} not found")
                if s.get("oos_gap_visits"):
                    issues.append(f"{s['oos_gap_visits']} OOS gap")
                if s.get("missing_tag_visits"):
                    issues.append(f"{s['missing_tag_visits']} missing price tag")
                if s.get("latest_price"):
                    issues.append(f"${s['latest_price']}")
                store_parts.append(
                    f"{s['store_name']} ({s.get('market') or s.get('state_code') or 'store'}): "
                    + ", ".join(issues)
                )
            lines.append("Priority stores needing merchandising fixes: " + "; ".join(store_parts))

        if promos:
            promo_parts = [
                f"{p['competitor_brand']} at {p['store_name']} ({p.get('market') or p.get('state_code') or ''})"
                for p in promos[:4]
                if p.get("competitor_brand")
            ]
            if promo_parts:
                lines.append("Observed competitor shelf promos: " + "; ".join(promo_parts))

        top_objections = (voice or {}).get("top_objections") or []
        if top_objections:
            lines.append(
                "Shopper objections in same window: "
                + "; ".join(f"{o['label']} ({o['mentions']} mentions)" for o in top_objections[:3])
            )
        top_competitors = (voice or {}).get("top_competitors") or []
        if top_competitors:
            lines.append(
                "Competitors named by shoppers: "
                + "; ".join(f"{c['label']} ({c['mentions']} mentions)" for c in top_competitors[:3])
            )

        facts_block = "\n".join(lines)

        def _fallback() -> dict[str, Any]:
            osa_txt = f"{osa_pct}% on-shelf availability" if osa_pct is not None else f"{audited} shelf audits"
            tag_txt = (
                f" and {tag_pct}% price-tag visibility ({missing_tags} missing tags)"
                if tag_pct is not None
                else ""
            )
            summary = f"Across {audited} audited visits, shelf compliance stands at {osa_txt}{tag_txt}."
            fb_bullets: list[str] = []
            if risk_stores:
                top_risk = risk_stores[0]
                fb_bullets.append(
                    f"Dispatch a shelf check to {top_risk['store_name']} to resolve missing stock or signage."
                )
            if missing_tags > 0:
                fb_bullets.append(
                    f"Request updated shelf tags across the {missing_tags} visits missing visible pricing."
                )
            if top_objections:
                top_obj = top_objections[0]
                fb_bullets.append(
                    f"Pair shelf fixes with messaging that counters {top_obj['label']} ({top_obj['mentions']} mentions)."
                )
            elif promos:
                p0 = promos[0]
                fb_bullets.append(
                    f"Monitor {p0['competitor_brand']} promotional activity noted at {p0['store_name']}."
                )
            return {
                "ok": True,
                "headline": "Shelf compliance & shopper merchandising brief",
                "summary": summary,
                "bullets": fb_bullets[:3],
                "reason": None,
            }

        return _generate_grounded_brief(
            _SHELF_BRIEF_SYSTEM_PROMPT,
            facts_block,
            cache_key_hint=f"spark:shelf_brief:t{tenant_id}",
            fallback_fn=_fallback,
        )

    return cached_tenant_report(
        "shelf_voice_ai_brief",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=3600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
    )
