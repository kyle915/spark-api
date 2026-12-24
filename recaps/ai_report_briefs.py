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

import hashlib
import json
import logging
import re
from datetime import date, timedelta
from typing import Any, Callable

import strawberry
from django.utils import timezone

from recaps.explain_text import unsupported_numbers
from recaps.period_change import (
    Change,
    percent_change,
    point_change,
    previous_window,
    whole_period,
)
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

_ACTIVATION_PLAN_BRIEF_SYSTEM_PROMPT = (
    "You are an executive CPG field-marketing strategist writing a crisp, "
    "client-facing Activation Plan Readout for brand leadership.\n"
    "RULES:\n"
    "1. Return ONLY a JSON object matching the schema: "
    '{"headline": string, "summary": string, "bullets": [string, string, string]}.\n'
    "2. headline: 6-12 words capturing the plan's pacing, execution progress, "
    "or sampling conversion story.\n"
    "3. summary: 2-3 clear sentences summarizing plan status, event pacing "
    "against target, sampling and sales outcomes, and standout channels or markets.\n"
    "4. bullets: 3 concise, concrete takeaways covering wins, pacing watchouts, "
    "and recommended next actions on markets, venues, or focus SKUs grounded "
    "strictly in the FACTS.\n"
    "5. STRICT GROUNDING: Cite ONLY numbers that appear verbatim in the FACTS "
    "block. Never invent, extrapolate, estimate, or round into new numbers. "
    "Never mention internal staffing roles, brand ambassadors, internal labor "
    "costs, OCR, or AI models.\n"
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


def _recaps(n: int) -> str:
    return "1 recap" if int(n) == 1 else f"{int(n)} recaps"


def _signals(items: list[dict[str, Any]]) -> str:
    return "; ".join(f"{i['label']} ({_recaps(i['count'])})" for i in items[:3])


def _buying_line(voice: dict[str, Any]) -> str | None:
    """Which way the notes lean on buying, as recaps with their base."""
    pi = voice.get("purchase_intent") or {}
    likely, mixed, unlikely = (
        int(pi.get(key) or 0) for key in ("likely", "mixed", "unlikely")
    )
    base = likely + mixed + unlikely
    if base <= 0:
        return None
    return (
        f"Notes leaned toward buying in {likely} of {_recaps(base)} "
        "(recaps, not shoppers; recaps whose notes do not say are left out)"
    )


def _change_fact(label: str, change: Change) -> str | None:
    """The FACTS line for a change, or the line telling the model not to work
    one out itself: it is given both raw numbers and would."""
    if change.kind == "none":
        return None
    if change.shown_value is not None:
        return f"{label} change vs prior period: {change.label}"
    reason = change.note or f'say "{change.label}" instead.'
    return f"Do not state a percent change in {label.lower()} for this period: {reason}"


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
        prior_start, prior_end = previous_window(eff_start, eff_end)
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
        cur_n, prior_n = int(recap_count or 0), int(prior_recaps or 0)
        sampled_change = percent_change(
            sampled, prior_sampled, current_count=cur_n, previous_count=prior_n
        )
        sold_change = percent_change(
            sold, prior_sold, current_count=cur_n, previous_count=prior_n
        )
        for fact in (
            _change_fact("Consumers sampled", sampled_change),
            _change_fact("Units sold", sold_change),
        ):
            if fact:
                lines.append(fact)
        if conv_pct is not None:
            lines.append(
                f"Conversion rate: {conv_pct:.1f}% ({conv_sold:,} units from {conv_base:,} conversion-eligible samples)"
            )
            conv_change = point_change(
                conv_pct,
                p_conv_pct,
                current_count=cur_n,
                previous_count=prior_n,
                current_base=conv_base,
                previous_base=p_conv_base,
            )
            if conv_change.shown_value is not None:
                lines.append(
                    f"Prior conversion rate: {p_conv_pct:.1f}% (change: {conv_change.label})"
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

        buying = _buying_line(voice or {})
        if buying:
            lines.append(buying)
        top_themes = (voice or {}).get("top_themes") or []
        if top_themes:
            lines.append("Top shopper comment themes: " + _signals(top_themes))
        top_objections = (voice or {}).get("top_objections") or []
        if top_objections:
            lines.append("Top shopper objections: " + _signals(top_objections))
        top_markets = (voice or {}).get("by_market") or []
        if top_markets:
            lines.append(
                "Markets in the shopper comments: "
                + "; ".join(
                    f"{m['label']} ({_recaps(m['recaps_count'])})"
                    for m in top_markets[:3]
                )
            )

        facts_block = "\n".join(lines)

        whole = whole_period(eff_start, eff_end)
        prior_name = f"the {whole} before" if whole else f"the prior {span_days}-day window"

        def _fallback() -> dict[str, Any]:
            conv_clause = (
                f" at {conv_pct:.1f}% conversion ({conv_sold:,} of {conv_base:,} eligible samples)"
                if conv_pct is not None
                else ""
            )
            delta_clause = (
                f" Units sold moved {sold_change.label} versus {prior_name}."
                if sold_change.kind == "change"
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
                    f"Address the top shopper objection — {top_obj['label']} ({_recaps(top_obj['count'])}) — in upcoming demo talking points."
                )
            if top_themes:
                top_th = top_themes[0]
                fb_bullets.append(
                    f"Shoppers commented on {top_th['label']} in {_recaps(top_th['count'])}; plan talking points and buyer follow-ups around it."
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
        "tenant_program_ai_brief_v2",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=3600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
        domain="core_recaps",
        share=False,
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
    """Build (and cache) a grounded Shelf + Shopper Voice merchandising action brief.

    Shelf readings can't be limited to a distributor yet, so a distributor
    login gets no brief rather than the whole brand's stores."""
    if distributor_ids:
        return {
            "ok": False,
            "headline": "",
            "summary": "",
            "bullets": [],
            "generated_at": timezone.now().isoformat(),
            "reason": "Shelf results are not available for distributor accounts yet.",
        }
    eff_start, eff_end = _resolve_date_span(start_date, end_date, default_days=90)
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)

    cache_params: dict[str, Any] = {
        "start": eff_start.isoformat(),
        "end": eff_end.isoformat(),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains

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
            lines.append(f"OSA change vs prior window: {float(hub['osa_delta_pp']):+.1f} pts")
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
            lines.append("Shopper objections in same window: " + _signals(top_objections))
        top_competitors = (voice or {}).get("top_competitors") or []
        if top_competitors:
            lines.append("Competitors named by shoppers: " + _signals(top_competitors))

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
                    f"Pair shelf fixes with messaging that counters {top_obj['label']} ({_recaps(top_obj['count'])})."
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
        "shelf_voice_ai_brief_v2",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=3600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
        domain="shelf_readings",
        share=False,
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
    every_recap: bool = False,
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
        "every_recap": bool(every_recap),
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
            # Shelf readings can't be limited to a distributor yet.
            if not norm_dist:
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
                    distributor_ids=norm_dist,
                    every_recap=every_recap,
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

        buying = _buying_line(voice)
        if buying:
            lines.append(buying)
        top_themes = voice.get("top_themes") or []
        if top_themes:
            lines.append("Top shopper comment themes: " + _signals(top_themes))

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
                    f"Shoppers commented on {th0['label']} in {_recaps(th0['count'])}."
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
        domain="core_recaps",
        share=False,
    )


def generate_activation_plan_brief(
    *,
    tenant_id: int,
    plan_id: int,
    plan_title: str,
    status: str,
    target_events: int | None,
    summary_payload: dict[str, Any],
) -> dict[str, Any]:
    """Build (and cache) a grounded executive AI readout for one Activation Plan."""
    clean_title = " ".join(str(plan_title or "").split()).strip() or f"Plan #{int(plan_id)}"
    clean_status = " ".join(str(status or "").split()).strip().lower() or "active"
    payload = summary_payload if isinstance(summary_payload, dict) else {}
    payload_fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]

    cache_params: dict[str, Any] = {
        "plan_id": int(plan_id),
        "status": clean_status,
        "target_events": int(target_events) if target_events is not None else None,
        "plan_title": clean_title,
        "fp": payload_fingerprint,
    }

    def _compute() -> dict[str, Any]:
        kpis = payload.get("kpis") if isinstance(payload.get("kpis"), dict) else {}
        pacing = payload.get("pacing") if isinstance(payload.get("pacing"), dict) else {}
        targets = payload.get("targets") if isinstance(payload.get("targets"), dict) else {}

        def _int_from(*candidates: Any) -> int:
            for val in candidates:
                if val is not None and not isinstance(val, bool):
                    try:
                        return int(val)
                    except (TypeError, ValueError):
                        continue
            return 0

        def _float_opt(*candidates: Any) -> float | None:
            for val in candidates:
                if val is not None and not isinstance(val, bool):
                    try:
                        return float(val)
                    except (TypeError, ValueError):
                        continue
            return None

        planned = _int_from(
            pacing.get("planned"),
            kpis.get("planned_count"),
            payload.get("planned_count"),
            payload.get("planned"),
        )
        approved = _int_from(
            pacing.get("approved"),
            kpis.get("approved_count"),
            payload.get("approved_count"),
        )
        staffed = _int_from(
            pacing.get("staffed"),
            kpis.get("staffed_count"),
            payload.get("staffed_count"),
        )
        executed = _int_from(
            pacing.get("executed"),
            kpis.get("executed_count"),
            payload.get("executed_count"),
        )
        verified = _int_from(
            pacing.get("verified"),
            kpis.get("verified_count"),
            pacing.get("completed"),
            payload.get("verified_count"),
            payload.get("completed"),
        )
        sampled = _int_from(
            kpis.get("consumers_sampled"),
            payload.get("consumers_sampled"),
        )
        samples_dist = _int_from(
            kpis.get("samples_distributed"),
            payload.get("samples_distributed"),
        )
        units_sold = _int_from(
            kpis.get("units_sold"),
            payload.get("units_sold"),
        )
        cases_committed = _int_from(
            kpis.get("cases_committed"),
            payload.get("cases_committed"),
        )
        first_time = _int_from(
            kpis.get("first_time_consumers"),
            payload.get("first_time_consumers"),
        )
        conv_pct = _float_opt(
            kpis.get("conversion_pct"),
            payload.get("conversion_pct"),
        )

        eff_target_events = (
            int(target_events)
            if target_events is not None
            else (
                int(pacing["target_events"])
                if pacing.get("target_events") is not None
                else None
            )
        )
        pace_pct = _float_opt(pacing.get("pace_pct"), payload.get("pace_pct"))
        if pace_pct is None and eff_target_events and eff_target_events > 0:
            pace_pct = round((verified / float(eff_target_events)) * 100.0, 1)

        raw_channels = payload.get("by_channel") or payload.get("channels") or []
        channels = [c for c in raw_channels if isinstance(c, dict)] if isinstance(raw_channels, list) else []

        raw_markets = payload.get("top_markets") or payload.get("by_market") or []
        markets = [m for m in raw_markets if isinstance(m, dict)] if isinstance(raw_markets, list) else []

        raw_venues = payload.get("top_venues") or []
        venues = [v for v in raw_venues if isinstance(v, dict)] if isinstance(raw_venues, list) else []

        raw_skus = payload.get("top_skus") or payload.get("skus") or []
        skus = [s for s in raw_skus if isinstance(s, dict)] if isinstance(raw_skus, list) else []

        if (
            planned == 0
            and approved == 0
            and verified == 0
            and sampled == 0
            and samples_dist == 0
            and units_sold == 0
            and cases_committed == 0
            and not markets
            and not venues
            and not skus
        ):
            return {
                "ok": False,
                "headline": "",
                "summary": "",
                "bullets": [],
                "generated_at": timezone.now().isoformat(),
                "reason": "No activation stops or approved outcomes recorded on this plan yet.",
            }

        lines: list[str] = [
            f"Plan: {clean_title}",
            f"Status: {clean_status}",
        ]
        start_s = str(payload.get("start_date") or "").strip()
        end_s = str(payload.get("end_date") or "").strip()
        if start_s and end_s:
            lines.append(f"Plan window: {start_s} to {end_s}")
        elif start_s:
            lines.append(f"Plan start date: {start_s}")
        elif end_s:
            lines.append(f"Plan end date: {end_s}")

        if eff_target_events is not None:
            lines.append(f"Target events: {eff_target_events}")
        lines.append(
            f"Pipeline: {planned} planned, {approved} approved, {staffed} staffed, "
            f"{executed} executed, {verified} verified"
        )
        if pace_pct is not None and eff_target_events:
            lines.append(
                f"Event pacing vs target: {pace_pct:.1f}% verified ({verified} of {eff_target_events} target events)"
            )
            if eff_target_events > planned:
                gap = eff_target_events - planned
                lines.append(f"Unscheduled gap to target: {gap} events still need to be planned")

        if sampled > 0:
            lines.append(f"Consumers sampled: {sampled:,}")
        if samples_dist > 0 and samples_dist != sampled:
            lines.append(f"Samples distributed: {samples_dist:,}")
        if units_sold > 0:
            lines.append(f"Units sold: {units_sold:,}")
        if conv_pct is not None:
            lines.append(f"Conversion rate: {conv_pct:.1f}%")
        if cases_committed > 0:
            lines.append(f"Cases committed: {cases_committed:,}")
        if first_time > 0:
            lines.append(f"First-time consumers: {first_time:,}")

        for tkey, label in (
            ("target_samples", "Target samples"),
            ("target_units_sold", "Target units sold"),
            ("target_cases", "Target cases"),
        ):
            tval = targets.get(tkey)
            if tval is not None and int(tval) > 0:
                lines.append(f"{label}: {int(tval):,}")

        if channels:
            ch_parts: list[str] = []
            for ch in channels[:4]:
                lbl = str(ch.get("label") or ch.get("channel") or "").strip()
                if not lbl:
                    continue
                bits = [f"{_int_from(ch.get('planned'))} planned", f"{_int_from(ch.get('verified'))} verified"]
                if _int_from(ch.get("samples")) > 0:
                    bits.append(f"{_int_from(ch.get('samples')):,} samples")
                if _int_from(ch.get("units_sold")) > 0:
                    bits.append(f"{_int_from(ch.get('units_sold')):,} units sold")
                if _int_from(ch.get("cases_committed")) > 0:
                    bits.append(f"{_int_from(ch.get('cases_committed')):,} cases")
                ch_parts.append(f"{lbl} ({', '.join(bits)})")
            if ch_parts:
                lines.append("Channel mix: " + "; ".join(ch_parts))

        if markets:
            mk_parts: list[str] = []
            for mk in markets[:5]:
                name = str(mk.get("market") or mk.get("name") or "").strip()
                if not name:
                    continue
                bits = [f"{_int_from(mk.get('planned'))} planned", f"{_int_from(mk.get('verified'))} verified"]
                if _int_from(mk.get("samples")) > 0:
                    bits.append(f"{_int_from(mk.get('samples')):,} samples")
                if _int_from(mk.get("units_sold")) > 0:
                    bits.append(f"{_int_from(mk.get('units_sold')):,} units sold")
                mk_parts.append(f"{name} ({', '.join(bits)})")
            if mk_parts:
                lines.append("Top markets: " + "; ".join(mk_parts))

        if venues:
            vn_parts: list[str] = []
            for vn in venues[:5]:
                vname = str(vn.get("venue") or vn.get("name") or "").strip()
                if not vname:
                    continue
                loc_bits = [b for b in (vn.get("city"), vn.get("state")) if b]
                loc_str = f" ({', '.join(str(b) for b in loc_bits)})" if loc_bits else ""
                bits = [f"{_int_from(vn.get('visits'))} visits"]
                if _int_from(vn.get("consumers_sampled")) > 0:
                    bits.append(f"{_int_from(vn.get('consumers_sampled')):,} sampled")
                if _int_from(vn.get("units_sold")) > 0:
                    bits.append(f"{_int_from(vn.get('units_sold')):,} units sold")
                v_conv = _float_opt(vn.get("conversion_pct"))
                if v_conv is not None:
                    bits.append(f"{v_conv:.1f}% conversion")
                if _int_from(vn.get("cases_committed")) > 0:
                    bits.append(f"{_int_from(vn.get('cases_committed')):,} cases")
                vn_parts.append(f"{vname}{loc_str}: {', '.join(bits)}")
            if vn_parts:
                lines.append("Top venues: " + "; ".join(vn_parts))

        if skus:
            sku_parts: list[str] = []
            for sku in skus[:5]:
                sname = str(sku.get("name") or sku.get("product") or "").strip()
                if not sname:
                    continue
                s_samples = _int_from(sku.get("samples"))
                s_visits = _int_from(sku.get("visits"))
                if s_samples > 0:
                    sku_parts.append(f"{sname} ({s_samples:,} samples across {s_visits} visits)")
                elif s_visits > 0:
                    sku_parts.append(f"{sname} ({s_visits} visits)")
                else:
                    sku_parts.append(sname)
            if sku_parts:
                lines.append("Top SKUs: " + "; ".join(sku_parts))

        focus_retailers = [str(r).strip() for r in (payload.get("focus_retailers") or []) if str(r).strip()]
        if focus_retailers:
            lines.append("Focus retailers: " + ", ".join(focus_retailers[:5]))
        focus_skus = [str(s).strip() for s in (payload.get("focus_skus") or []) if str(s).strip()]
        if focus_skus:
            lines.append("Focus SKUs: " + ", ".join(focus_skus[:5]))

        facts_block = "\n".join(lines)

        def _fallback() -> dict[str, Any]:
            if verified > 0 and eff_target_events:
                headline = f"{clean_title}: {verified} of {eff_target_events} activations verified"
            elif units_sold > 0:
                headline = f"{clean_title}: {sampled:,} sampled and {units_sold:,} units sold"
            else:
                headline = f"{clean_title}: {planned} planned activations ({clean_status})"

            pace_clause = (
                f" ({pace_pct:.1f}% of the {eff_target_events}-event target)"
                if pace_pct is not None and eff_target_events
                else ""
            )
            outcome_bits: list[str] = []
            if sampled > 0:
                outcome_bits.append(f"{sampled:,} consumers sampled")
            if units_sold > 0:
                outcome_bits.append(f"{units_sold:,} units sold")
            if conv_pct is not None:
                outcome_bits.append(f"{conv_pct:.1f}% conversion")
            if cases_committed > 0:
                outcome_bits.append(f"{cases_committed:,} cases committed")
            outcome_sentence = (
                " Recorded outcomes total " + ", ".join(outcome_bits) + "."
                if outcome_bits
                else " Outcomes will populate as activations complete and recaps are approved."
            )
            summary = (
                f"{clean_title} ({clean_status}) tracks {planned} planned, {approved} approved, "
                f"and {verified} verified activations{pace_clause}.{outcome_sentence}"
            )

            fb_bullets: list[str] = []
            if venues:
                top_v = venues[0]
                vname = str(top_v.get("venue") or top_v.get("name") or "").strip()
                if vname:
                    v_sold = _int_from(top_v.get("units_sold"))
                    v_sampled = _int_from(top_v.get("consumers_sampled"))
                    if v_sold > 0:
                        fb_bullets.append(
                            f"Top venue {vname} generated {v_sold:,} units sold across {_int_from(top_v.get('visits'))} visits."
                        )
                    elif v_sampled > 0:
                        fb_bullets.append(
                            f"Top venue {vname} reached {v_sampled:,} consumers across {_int_from(top_v.get('visits'))} visits."
                        )
            if markets:
                top_m = markets[0]
                mname = str(top_m.get("market") or top_m.get("name") or "").strip()
                if mname:
                    fb_bullets.append(
                        f"{mname} leads market volume with {_int_from(top_m.get('planned'))} planned and {_int_from(top_m.get('verified'))} verified stops."
                    )
            if eff_target_events and eff_target_events > planned:
                gap = eff_target_events - planned
                fb_bullets.append(
                    f"Schedule {gap} additional activations to close the gap to the {eff_target_events}-event target."
                )
            elif skus:
                top_s = skus[0]
                sname = str(top_s.get("name") or top_s.get("product") or "").strip()
                if sname:
                    s_samples = _int_from(top_s.get("samples"))
                    if s_samples > 0:
                        fb_bullets.append(
                            f"Keep inventory aligned behind {sname}, leading sampling with {s_samples:,} samples."
                        )
                    else:
                        fb_bullets.append(
                            f"Keep inventory aligned behind {sname} across {_int_from(top_s.get('visits'))} planned visits."
                        )
            if not fb_bullets:
                fb_bullets.append(
                    f"Move {planned} planned stops through approval and verification to hit plan targets."
                )
            return {
                "ok": True,
                "headline": headline,
                "summary": summary,
                "bullets": fb_bullets[:3],
                "reason": None,
            }

        return _generate_grounded_brief(
            _ACTIVATION_PLAN_BRIEF_SYSTEM_PROMPT,
            facts_block,
            cache_key_hint=f"spark:plan_brief:t{int(tenant_id)}:p{int(plan_id)}",
            fallback_fn=_fallback,
        )

    return cached_tenant_report(
        "activation_plan_ai_brief",
        int(tenant_id),
        cache_params,
        _compute,
        ttl=600,
        should_cache=lambda d: bool(d.get("ok")),
        deepcopy_result=False,
        domain="core_recaps",
        share=False,
    )
