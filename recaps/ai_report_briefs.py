"""Grounded Executive, Shelf Merchandising & Retailer Pitch AI Briefs (zero DB migrations).

Uses :func:`utils.ai_text.generate_json` with strict ``_REPORT_BRIEF_SCHEMA``
and ``reasoning=True`` (``gpt-6.2-sol`` primary with 24h prompt caching +
automatic ``claude-sonnet-5-5`` cross-provider hot failover), verifies every
numeral against the supplied facts block with
:func:`recaps.explain_text.unsupported_numbers` (1 corrective retry, then
deterministic facts-grounded fallback), and caches results per tenant and
filter window via :func:`recaps.report_cache.cached_tenant_report`.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from typing import Any, Callable

import strawberry
from django.utils import timezone

from recaps.explain_text import unsupported_numbers
from recaps.report_cache import cached_tenant_report
from utils.ai_text import AiUnavailable, generate_json, repair_utf8_mojibake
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

_REPORT_BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "bullets"],
    "properties": {
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "bullets": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
}

_RETAILER_PITCH_NOTE_SYSTEM_PROMPT = (
    "You are a CPG retail category and buyer-presentation strategist writing a "
    "crisp, buyer-ready executive note for a retailer QBR or Post-Wave Follow-Up deck.\n"
    "RULES:\n"
    "1. Return ONLY a JSON object matching the schema: "
    '{"headline": string, "summary": string, "bullets": [string, string, string]}.\n'
    "2. headline: 6-12 words naming the core buyer value story (velocity, conversion, "
    "POS halo, shelf health, or expansion momentum).\n"
    "3. summary: 2-3 clear, buyer-ready sentences framing activation scale, "
    "conversion or POS lift, and shelf readiness for the requested deck type and scope.\n"
    "4. bullets: 3 concise, concrete buyer proof points grounded strictly in the FACTS "
    "(door productivity, conversion/halo proof, shelf compliance, or next-wave ask).\n"
    "5. STRICT GROUNDING: Cite ONLY numbers that appear verbatim in the FACTS "
    "block. Never invent, extrapolate, estimate, or round into new numbers. "
    "Never mention internal staffing roles, brand ambassadors, demo spend/costs, "
    "OCR, or AI models.\n"
)

_BULLET_PREFIX_RE = re.compile(r"^(?:[-*•]|\d+[.)])\s+")


def _parse_optional_date(val: date | str | None) -> date | None:
    if val is None or isinstance(val, date):
        return val
    text = str(val).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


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


def _extract_brief_fields(raw: dict[str, Any] | None) -> tuple[str, str, list[str]]:
    """Normalize structured ``(headline, summary, bullets)`` from strict JSON."""
    if not isinstance(raw, dict):
        return "", "", []
    headline = repair_utf8_mojibake(str(raw.get("headline") or "").strip())
    summary = repair_utf8_mojibake(str(raw.get("summary") or "").strip())
    raw_bullets = raw.get("bullets") or []
    bullets = [
        _BULLET_PREFIX_RE.sub("", repair_utf8_mojibake(str(b).strip()))
        for b in (raw_bullets if isinstance(raw_bullets, list) else [])
        if str(b).strip()
    ][:3]
    return headline, summary, bullets


def _generate_grounded_brief(
    system_prompt: str,
    facts_block: str,
    *,
    cache_key_hint: str,
    fallback_fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Run ``generate_json(..., schema=_REPORT_BRIEF_SCHEMA, reasoning=True)`` with ``unsupported_numbers`` verification."""
    generated_at = timezone.now().isoformat()
    prompt = f"FACTS:\n{facts_block}\n\nWrite the JSON brief now."

    def _attempt(user_prompt: str) -> tuple[str, str, list[str], list[str]]:
        raw = generate_json(
            system_prompt,
            user_prompt,
            schema=_REPORT_BRIEF_SCHEMA,
            schema_name="report_ai_brief",
            max_tokens=900,
            reasoning=True,
            prompt_cache_key=cache_key_hint,
        )
        headline, summary, bullets = _extract_brief_fields(raw)
        combined = "\n".join(p for p in [headline, summary, *bullets] if p)
        bad = unsupported_numbers(combined, facts_block) if combined else ["empty"]
        return headline, summary, bullets, bad

    try:
        headline, summary, bullets, bad = _attempt(prompt)
        if bad and (summary or bullets):
            retry_prompt = (
                f"FACTS:\n{facts_block}\n\n"
                "Write a corrected JSON brief using ONLY exact figures printed in FACTS "
                f"(your previous draft included unsupported numbers: {', '.join(bad[:8])})."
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


def generate_retailer_pitch_note(
    tenant_id: int,
    *,
    retailer_banner: str | None = None,
    market: str | None = None,
    start_date: date | str | None = None,
    end_date: date | str | None = None,
    deck_type: str = "qbr",
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Build (and cache) a grounded buyer-ready QBR / Post-Wave executive note."""
    eff_start, eff_end = _resolve_date_span(
        _parse_optional_date(start_date),
        _parse_optional_date(end_date),
        default_days=90,
    )
    clean_banner = " ".join((retailer_banner or "").split()).strip()
    clean_market = " ".join((market or "").split()).strip()
    raw_deck = (deck_type or "qbr").strip().lower()
    norm_deck = (
        "post_wave"
        if raw_deck
        in (
            "post_wave",
            "post-wave",
            "post_wave_followup",
            "followup",
            "follow_up",
            "recap",
        )
        else "qbr"
    )
    deck_label = (
        "Post-Wave Follow-Up"
        if norm_deck == "post_wave"
        else "Quarterly Business Review (QBR)"
    )
    norm_dist = (
        sorted({int(d) for d in distributor_ids})
        if distributor_ids is not None
        else None
    )

    cache_params: dict[str, Any] = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
        "deck_type": norm_deck,
    }
    if clean_banner:
        cache_params["banner"] = clean_banner.casefold()
    if clean_market:
        cache_params["market"] = clean_market.casefold()
    if norm_dist is not None:
        cache_params["dist"] = norm_dist

    def _compute() -> dict[str, Any]:
        from recaps.cohort_analytics import build_cohort_matrix

        span_days = (eff_end - eff_start).days + 1
        market_states = sorted(normalize_states([clean_market])) if clean_market else []
        banner_chains = [clean_banner] if clean_banner else None
        filter_market_in_python = bool(clean_market and not market_states)
        group_by = "market" if filter_market_in_python else "retailer"

        cohort: dict[str, Any] = {}
        try:
            cohort = (
                build_cohort_matrix(
                    int(tenant_id),
                    eff_start,
                    eff_end,
                    group_by=group_by,
                    states=market_states or None,
                    chains=banner_chains,
                    distributor_ids=norm_dist,
                    hide_spend=True,
                )
                or {}
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "retailer_pitch_ai_note cohort matrix skipped tenant=%s",
                tenant_id,
                exc_info=True,
            )

        rows = list(cohort.get("rows") or [])
        if filter_market_in_python:
            needle = clean_market.casefold()
            rows = [r for r in rows if needle in str(r.get("label") or "").casefold()]
            visits = sum(int(r.get("visits") or 0) for r in rows)
            unique_stores = sum(int(r.get("unique_stores") or 0) for r in rows)
            consumers = sum(int(r.get("consumers") or 0) for r in rows)
            units_sold = sum(int(r.get("units_sold") or 0) for r in rows)
            conv_pct = rows[0].get("conversion_pct") if len(rows) == 1 else None
        else:
            visits = int(cohort.get("total_visits") or 0)
            unique_stores = sum(int(r.get("unique_stores") or 0) for r in rows)
            consumers = int(cohort.get("total_consumers") or 0)
            units_sold = int(cohort.get("total_units_sold") or 0)
            conv_pct = cohort.get("overall_conversion_pct")

        hub: dict[str, Any] = {}
        try:
            from recaps.shelf_voice_hub import build_shelf_voice_hub

            hub_kw: dict[str, Any] = {}
            if market_states:
                hub_kw["states"] = market_states
            if banner_chains:
                hub_kw["chains"] = banner_chains
            hub = (
                build_shelf_voice_hub(int(tenant_id), eff_start, eff_end, **hub_kw)
                or {}
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "retailer_pitch_ai_note shelf hub skipped tenant=%s",
                tenant_id,
                exc_info=True,
            )

        pos_halo: dict[str, Any] = {}
        try:
            from brand_insights.pitch_qbr_data import (
                build_pitch_pos_halo,
                scoped_canonical_visits,
            )
            from tenants.models import Tenant

            tenant_obj = Tenant.objects.filter(id=int(tenant_id)).first()
            if tenant_obj is not None:
                scoped_visits = scoped_canonical_visits(
                    tenant_obj,
                    period_start=eff_start,
                    period_end=eff_end,
                    retailer_filter=clean_banner,
                    market_filter=clean_market,
                )
                pos_halo = (
                    build_pitch_pos_halo(
                        tenant_obj,
                        visits=scoped_visits,
                        period_start=eff_start,
                        period_end=eff_end,
                        scoped=bool(clean_banner or clean_market),
                    )
                    or {}
                )
        except Exception:  # noqa: BLE001
            logger.debug(
                "retailer_pitch_ai_note pos halo skipped tenant=%s",
                tenant_id,
                exc_info=True,
            )

        voice: dict[str, Any] = {}
        try:
            from recaps.voice_intelligence import build_voice_intelligence

            voice_kw: dict[str, Any] = {}
            if market_states:
                voice_kw["states"] = market_states
            if banner_chains:
                voice_kw["chains"] = banner_chains
            if norm_dist is not None:
                voice_kw["distributor_ids"] = norm_dist
            voice = (
                build_voice_intelligence(
                    int(tenant_id), start=eff_start, end=eff_end, **voice_kw
                )
                or {}
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "retailer_pitch_ai_note voice intel skipped tenant=%s",
                tenant_id,
                exc_info=True,
            )

        # Prefer cohort-scoped shelf figures when narrowed to a city/metro market
        # that build_shelf_voice_hub does not filter at the city level.
        audited_visits = int(hub.get("audited_visits") or 0)
        osa_pct = hub.get("osa_rate_pct")
        tag_pct = hub.get("price_tag_rate_pct")
        median_price = hub.get("median_price")
        if filter_market_in_python and rows:
            audited_visits = sum(int(r.get("audited_visits") or 0) for r in rows)
            osa_pct = rows[0].get("osa_rate_pct") if len(rows) == 1 else None
            tag_pct = None
            median_price = rows[0].get("avg_shelf_price") if len(rows) == 1 else None

        has_pos_halo = bool(isinstance(pos_halo, dict) and pos_halo.get("available"))
        if (
            visits == 0
            and consumers == 0
            and units_sold == 0
            and audited_visits == 0
            and not has_pos_halo
        ):
            return {
                "ok": False,
                "headline": "",
                "summary": "",
                "bullets": [],
                "generated_at": timezone.now().isoformat(),
                "reason": "No approved activation data in this retailer pitch scope yet.",
            }

        scope_parts: list[str] = []
        if clean_banner:
            scope_parts.append(f"Retailer banner: {clean_banner}")
        if clean_market:
            scope_parts.append(f"Market: {clean_market}")
        scope_label = " | ".join(scope_parts) if scope_parts else "All retail banners & markets"

        lines: list[str] = [
            f"Deck type: {deck_label}",
            f"Scope: {scope_label}",
            f"Reporting window: {eff_start.isoformat()} to {eff_end.isoformat()} ({span_days} days)",
        ]
        if visits > 0:
            stores_clause = (
                f" across {unique_stores} stores" if unique_stores > 0 else ""
            )
            lines.append(f"Approved demos completed: {visits}{stores_clause}")
        if consumers > 0:
            lines.append(f"Consumers sampled: {consumers:,}")
        if units_sold > 0:
            lines.append(f"Units sold during activations: {units_sold:,}")
        if conv_pct is not None:
            lines.append(f"Sampling conversion rate: {conv_pct}%")

        if len(rows) == 1:
            row0 = rows[0]
            if row0.get("avg_units_per_demo") is not None:
                lines.append(f"Average units sold per demo: {row0['avg_units_per_demo']}")
            if row0.get("avg_consumers_per_demo") is not None:
                lines.append(
                    f"Average consumers sampled per demo: {row0['avg_consumers_per_demo']}"
                )
            if row0.get("pos_lift_pct") is not None:
                sign = "+" if float(row0["pos_lift_pct"]) > 0 else ""
                lines.append(f"Cohort POS lift vs baseline: {sign}{row0['pos_lift_pct']}%")
        elif rows:
            top_parts: list[str] = []
            for r in rows[:3]:
                bits = [f"{int(r.get('visits') or 0)} demos"]
                if int(r.get("units_sold") or 0) > 0:
                    bits.append(f"{int(r['units_sold']):,} units sold")
                if r.get("conversion_pct") is not None:
                    bits.append(f"{r['conversion_pct']}% conversion")
                if r.get("pos_lift_pct") is not None:
                    sign = "+" if float(r["pos_lift_pct"]) > 0 else ""
                    bits.append(f"{sign}{r['pos_lift_pct']}% POS lift")
                top_parts.append(f"{r['label']} ({', '.join(bits)})")
            if top_parts:
                lines.append("Top cohorts in scope: " + "; ".join(top_parts))

        if cohort.get("target_msrp") is not None:
            lines.append(f"Target MSRP: ${cohort['target_msrp']:.2f}")

        if audited_visits > 0:
            shelf_bits = [f"{audited_visits} audited store visits"]
            if osa_pct is not None:
                shelf_bits.append(f"{osa_pct}% on-shelf availability (OSA)")
            if tag_pct is not None:
                shelf_bits.append(f"{tag_pct}% price-tag visibility")
            if median_price is not None:
                shelf_bits.append(f"${median_price} shelf price")
            lines.append("Shelf execution: " + ", ".join(shelf_bits))

        if has_pos_halo:
            halo_bits: list[str] = []
            if pos_halo.get("matchedStores"):
                halo_bits.append(f"{int(pos_halo['matchedStores'])} matched POS stores")
            if pos_halo.get("baselineAvgUnits") is not None:
                halo_bits.append(
                    f"{pos_halo['baselineAvgUnits']} pre-demo baseline units/store-SKU-week"
                )
            if pos_halo.get("demoWeekLiftPct") is not None:
                sign = "+" if float(pos_halo["demoWeekLiftPct"]) > 0 else ""
                halo_bits.append(f"{sign}{pos_halo['demoWeekLiftPct']}% demo-week POS lift")
            if pos_halo.get("postDemoHaloPct") is not None:
                sign = "+" if float(pos_halo["postDemoHaloPct"]) > 0 else ""
                halo_bits.append(
                    f"{sign}{pos_halo['postDemoHaloPct']}% 1-4 week post-demo POS halo"
                )
            if halo_bits:
                lines.append("Matched POS halo: " + "; ".join(halo_bits))

        pi = voice.get("purchase_intent") or {}
        if pi.get("likely_pct") is not None:
            lines.append(f"Shopper purchase intent (likely): {pi['likely_pct']}%")
        top_themes = voice.get("top_themes") or []
        if top_themes:
            lines.append(
                "Top shopper praise themes: "
                + "; ".join(
                    f"{t['label']} ({t['mentions']} mentions)" for t in top_themes[:3]
                )
            )

        facts_block = "\n".join(lines)

        def _fallback() -> dict[str, Any]:
            target_label = clean_banner or clean_market or "the retail program"
            conv_clause = (
                f" at {conv_pct}% sampling conversion" if conv_pct is not None else ""
            )
            store_clause = f" across {unique_stores} stores" if unique_stores > 0 else ""
            if visits > 0:
                summary = (
                    f"From {eff_start.isoformat()} to {eff_end.isoformat()}, {target_label} "
                    f"completed {visits} approved demos{store_clause}, sampling {consumers:,} "
                    f"consumers and driving {units_sold:,} units sold{conv_clause}."
                )
            else:
                summary = (
                    f"From {eff_start.isoformat()} to {eff_end.isoformat()}, {target_label} "
                    f"logged {audited_visits} audited store visits"
                    + (f" at {osa_pct}% on-shelf availability." if osa_pct is not None else ".")
                )

            fb_bullets: list[str] = []
            if has_pos_halo and pos_halo.get("postDemoHaloPct") is not None:
                sign = "+" if float(pos_halo["postDemoHaloPct"]) > 0 else ""
                fb_bullets.append(
                    f"Matched POS data across {int(pos_halo.get('matchedStores') or 0)} stores "
                    f"shows {sign}{pos_halo['postDemoHaloPct']}% post-demo velocity halo over 1-4 weeks."
                )
            elif has_pos_halo and pos_halo.get("demoWeekLiftPct") is not None:
                sign = "+" if float(pos_halo["demoWeekLiftPct"]) > 0 else ""
                fb_bullets.append(
                    f"Matched POS data recorded {sign}{pos_halo['demoWeekLiftPct']}% demo-week lift."
                )
            if osa_pct is not None:
                fb_bullets.append(
                    f"Shelf audits across {audited_visits} visits recorded {osa_pct}% on-shelf availability."
                )
            if top_themes:
                th0 = top_themes[0]
                fb_bullets.append(
                    f"Shopper feedback highlighted {th0['label']} ({th0['mentions']} mentions)."
                )
            elif rows:
                r0 = rows[0]
                fb_bullets.append(
                    f"{r0['label']} led activity with {int(r0.get('visits') or 0)} demos and {int(r0.get('units_sold') or 0):,} units sold."
                )
            if not fb_bullets:
                fb_bullets.append(
                    f"Expand next-wave sampling across top-performing doors from the {visits} completed demos."
                )
            return {
                "ok": True,
                "headline": f"{deck_label} note: {target_label}",
                "summary": summary,
                "bullets": fb_bullets[:3],
                "reason": None,
            }

        return _generate_grounded_brief(
            _RETAILER_PITCH_NOTE_SYSTEM_PROMPT,
            facts_block,
            cache_key_hint=f"spark:pitch_note:t{tenant_id}",
            fallback_fn=_fallback,
        )

    return cached_tenant_report(
        "retailer_pitch_ai_note",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=3600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
    )
