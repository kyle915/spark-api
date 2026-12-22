"""The read-only tools brand chat may call, all pinned to one brand.

Ten of them are the official Spark MCP tools (``spark_mcp.tools``), run
with the same code so a number in chat is the number on the dashboard and
in an AI app: program KPIs, recaps, consumer breakdown, upcoming events,
pending approvals, the published weekly summary, shelf compliance, demo
cost, store velocity / ROI, and competitor mentions. Four more are added
here, each built on the reader the dashboard already uses:

* ``get_store_performance`` — per store: recaps, consumers sampled, units
  sold and conversion, from :func:`recaps.explain_facts.recap_facts` (the
  Conversion tile's basis);
* ``get_store_recommendations`` — the Where to go next and Alerts cards
  (:func:`brand_insights.service.brand_view`, PUBLISHED rows only, for
  staff too);
* ``get_consumer_mention_trends`` — themes and other brands consumers
  mention, month by month (:func:`consumer_mentions.trends.get_mention_trends`);
* ``search_consumer_comments`` — consumer comments on approved recaps
  (:func:`recaps.feedback_themes.gather_comments`, ambassador names,
  emails and phone numbers already taken out).

Nothing here writes. The tenant comes from :class:`spark_mcp.tools.ToolContext`,
never from the model's arguments: no tool has a tenant argument. Cost and
POS tools enforce brand-consolidated access (agency isolation).

Every payload is passed through :class:`spark_mcp.privacy.Scrubber` before
the model sees it (``brand_chat.service``). Free text that came from the
field (comments, store names, summaries) is marked untrusted in the
payload and in the system prompt.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
import re
from urllib.parse import urlencode


from spark_mcp import tools as mcp

from . import admin_ops_tools as ops_tools

MAX_STORE_ROWS = mcp.MAX_STORE_ROWS
MAX_COMMENT_ROWS = mcp.MAX_COMMENT_ROWS
STORE_SORTS = mcp.STORE_SORTS
WAVE_STRATEGIES = ("balanced", "high_conversion", "overdue", "high_volume")
MAX_WAVE_STORES = 25
DEFAULT_WAVE_STORES = 12
_JS_WEEKDAY_SHORT = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
UNTRUSTED_NOTE = mcp.UNTRUSTED_NOTE

# Re-export promoted MCP tools so callers importing from brand_chat.tools stay compatible.
get_store_performance = mcp.get_store_performance
get_consumer_mention_trends = mcp.get_consumer_mention_trends
search_consumer_comments = mcp.search_consumer_comments
get_period_change_drivers = mcp.get_period_change_drivers
get_recommended_next_actions = mcp.get_recommended_next_actions


def get_store_recommendations(ctx: mcp.ToolContext, args: dict) -> tuple[dict, int]:
    from brand_insights.service import brand_view

    if mcp._effective_distributor_ids(ctx):
        raise mcp.ToolInputError(
            "Store recommendations are written about the whole brand, so they are "
            "restricted to full brand workspace members."
        )
    # Published findings only, whoever is asking: chat is the brand's view.
    view = brand_view(ctx.tenant_id, include_drafts=False)

    def _row(r) -> dict:
        return {
            "kind": r.kind,
            "about": r.subject or None,
            "finding": r.body,
            "period_start": r.period_start.isoformat(),
            "period_end": r.period_end.isoformat(),
        }

    recs = [_row(r) for r in view["recommendations"]]
    alerts = [_row(r) for r in view["alerts"]]
    return (
        {
            "brand": ctx.tenant_name,
            "basis": (
                "Store recommendations and alerts worked out from approved recaps "
                "and reviewed by Ignite before publishing. Only published ones are listed."
            ),
            "untrusted_text_note": UNTRUSTED_NOTE,
            "recommendations": recs,
            "alerts": alerts,
        },
        len(recs) + len(alerts),
    )


def resolve_wave_window(raw_month: object, today: date) -> tuple[date, date]:
    """Resolve optional ``YYYY-MM`` target month to an upcoming ``(start, end)`` window."""
    from .dates import month_window, next_month_bounds

    if raw_month is None or (isinstance(raw_month, str) and not raw_month.strip()):
        win_start, win_end = next_month_bounds(today)
        return max(win_start, today + timedelta(days=1)), win_end
    if not isinstance(raw_month, str):
        raise mcp.ToolInputError("target_month must be YYYY-MM.")
    m = re.fullmatch(r"(\d{4})-(\d{2})", raw_month.strip())
    if not m:
        raise mcp.ToolInputError("target_month must be YYYY-MM (for example 2026-12).")
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        raise mcp.ToolInputError("target_month month must be 01 through 12.")
    # Shift stale training years or already-passed months onto the next occurrence.
    if (year, month) < (today.year, today.month):
        year = today.year if month >= today.month else today.year + 1
    win_start, win_end = month_window(year, month)
    if win_start <= today <= win_end:
        win_start = min(win_end, today + timedelta(days=1))
    return win_start, win_end


def _format_days_label(days: list[int]) -> str:
    ordered = sorted({d for d in days if 0 <= d <= 6}, key=lambda d: (d == 0, d))
    if ordered == [5, 6, 0]:
        return "Fri–Sun"
    if ordered == [5, 6]:
        return "Fri–Sat"
    if ordered == [6, 0]:
        return "Sat–Sun"
    return ", ".join(_JS_WEEKDAY_SHORT[d] for d in ordered) or "Fri–Sat"


def build_wave_proposal(
    *,
    brand_name: str,
    today: date,
    win_start: date,
    win_end: date,
    store_count: int,
    strategy: str,
    state_filter: str | None,
    directory: dict[str, dict],
    upcoming_keys: set[str],
    recap_rows: list[dict],
    event_store_map: dict[int, str],
    shift_samples: list[tuple[int, int, int]],
) -> tuple[dict, int]:
    """Pure ranking & deep-link builder for ``propose_demo_wave``."""
    by_name_state: dict[tuple[str, str], str] = {}
    for skey, meta in directory.items():
        nm = (meta.get("name") or "").strip().casefold()
        st = (meta.get("state") or "").strip().upper()
        if nm and (nm, st) not in by_name_state:
            by_name_state[(nm, st)] = skey
        if nm and (nm, "") not in by_name_state:
            by_name_state[(nm, "")] = skey

    stats: dict[str, dict] = defaultdict(
        lambda: {
            "recaps": 0,
            "consumers": 0,
            "units": 0,
            "base": 0,
            "counted": 0,
            "last_day": None,
            "fallback_name": "",
            "fallback_city": "",
            "fallback_state": "",
        }
    )

    for row in recap_rows:
        if not row.get("store") and row.get("title_place_kind") == "venue":
            continue
        ev_id = int(row.get("event_id") or 0)
        skey = event_store_map.get(ev_id)
        store_label = (row.get("store") or row.get("title_place") or "").strip()
        row_state = (row.get("state") or "").strip().upper()
        if not skey and store_label:
            skey = by_name_state.get((store_label.casefold(), row_state)) or by_name_state.get(
                (store_label.casefold(), "")
            )
        if not skey:
            if not store_label:
                continue
            skey = f"name:{store_label.casefold()}:{row_state}"
        held = stats[skey]
        held["recaps"] += 1
        held["consumers"] += int(row.get("consumers") or 0)
        if row.get("base") is not None:
            held["counted"] += 1
            held["base"] += int(row.get("base") or 0)
            held["units"] += int(row.get("units") or 0)
        day = row.get("day")
        if isinstance(day, date) and (held["last_day"] is None or day > held["last_day"]):
            held["last_day"] = day
        if store_label and not held["fallback_name"]:
            held["fallback_name"] = store_label
        if row.get("city") and not held["fallback_city"]:
            held["fallback_city"] = str(row["city"]).strip()
        if row_state and not held["fallback_state"]:
            held["fallback_state"] = row_state

    all_keys = set(directory.keys()) | set(stats.keys())
    excluded_upcoming = 0
    candidates: list[dict] = []

    for skey in all_keys:
        meta = directory.get(skey, {})
        held = stats.get(skey)
        name = (meta.get("name") or (held["fallback_name"] if held else "") or "").strip()
        if not name:
            continue
        st = ((meta.get("state") or (held["fallback_state"] if held else "")) or "").strip().upper()
        city = ((meta.get("city") or (held["fallback_city"] if held else "")) or "").strip()
        if state_filter and st != state_filter:
            continue
        if skey in upcoming_keys:
            excluded_upcoming += 1
            continue
        recaps_n = int(held["recaps"]) if held else 0
        consumers_n = int(held["consumers"]) if held else 0
        units_n = (int(held["units"]) if held["counted"] else None) if held else None
        conv_pct = (
            round(100.0 * held["units"] / held["base"], 1)
            if held and held["base"]
            else None
        )
        last_day: date | None = held["last_day"] if held else None
        days_since = (today - last_day).days if last_day else None

        if strategy == "overdue" and recaps_n > 0 and days_since is not None and days_since < 45:
            continue

        if recaps_n == 0:
            reason = "Never visited on roster"
        elif days_since is not None and days_since >= 60:
            reason = f"{days_since} days since last visit"
        elif conv_pct is not None and conv_pct >= 25.0:
            reason = f"{conv_pct}% historical conversion"
        else:
            reason = f"{consumers_n} consumers across {recaps_n} {'visit' if recaps_n == 1 else 'visits'}"

        candidates.append(
            {
                "store_key": skey if skey.startswith(("s", "e")) else None,
                "store": name,
                "city": city or None,
                "state": st or None,
                "recaps": recaps_n,
                "consumers_sampled": consumers_n,
                "units_sold": units_n,
                "conversion_pct": conv_pct,
                "last_visit_date": last_day.isoformat() if last_day else None,
                "days_since_last_visit": days_since,
                "reason": reason,
            }
        )

    def _score(item: dict) -> tuple:
        conv = item["conversion_pct"] or 0.0
        vol = item["consumers_sampled"] or 0
        recaps_n = item["recaps"] or 0
        days = item["days_since_last_visit"]
        has_key = 1 if item["store_key"] else 0
        if strategy == "high_conversion":
            return (item["conversion_pct"] is not None, conv, vol, has_key)
        if strategy == "high_volume":
            return (recaps_n > 0, vol, conv, has_key)
        if strategy == "overdue":
            rest = days if days is not None else 365
            return (days is not None and days >= 60, rest, conv, vol, has_key)
        # balanced: reward proven conversion + volume + rested stores (>=21d since last demo)
        rest_bonus = 1.0 if (days is None or days >= 21) else 0.35
        composite = round(rest_bonus * ((conv * 2.0) + min(vol / 10.0, 60.0) + min((days or 45) / 5.0, 25.0)), 3)
        return (recaps_n > 0, composite, conv, vol, has_key)

    candidates.sort(key=_score, reverse=True)
    chosen = candidates[:store_count]
    for idx, row in enumerate(chosen, start=1):
        row["rank"] = idx

    # Peak weekday + shift hours from historical shifts (fallback Fri-Sat 12:00-16:00).
    if len(shift_samples) >= 3:
        day_counts = Counter(js_day for js_day, _, _ in shift_samples)
        top_days = [d for d, _ in day_counts.most_common(3)]
        weekdays = sorted(top_days[:3] if len(chosen) >= 12 else top_days[:2], key=lambda d: (d == 0, d))
        hour_counts = Counter((sh, eh) for _, sh, eh in shift_samples if 6 <= sh <= 20 and eh > sh)
        if hour_counts:
            best_sh, best_eh = hour_counts.most_common(1)[0][0]
            start_hhmm = f"{best_sh:02d}:00"
            end_hhmm = f"{min(best_eh, 23):02d}:00"
        else:
            start_hhmm, end_hhmm = "12:00", "16:00"
    else:
        weekdays = [5, 6, 0] if len(chosen) >= 12 else [5, 6]
        start_hhmm, end_hhmm = "12:00", "16:00"

    days_label = _format_days_label(weekdays)
    hours_param = f"{start_hhmm}-{end_hhmm}"
    hours_label = f"{start_hhmm}–{end_hhmm}"
    month_label = win_start.strftime("%B %Y")

    store_keys = [r["store_key"] for r in chosen if r.get("store_key")]
    store_names = [r["store"] for r in chosen]
    query_params: dict[str, str] = {
        "wave": "1",
        "waveStart": win_start.isoformat(),
        "waveEnd": win_end.isoformat(),
        "waveDays": ",".join(str(d) for d in weekdays),
        "waveHours": hours_param,
    }
    if store_keys:
        query_params["waveStores"] = ",".join(store_keys)
    if store_names:
        query_params["waveNames"] = "|".join(store_names[:MAX_WAVE_STORES])
    if state_filter:
        query_params["state"] = state_filter
    wave_url = f"/account-map?{urlencode(query_params)}" if chosen else "/account-map"
    wave_summary = f"{month_label} · {days_label} · {hours_label}"

    return (
        {
            "brand": brand_name,
            "target_month": month_label,
            "window_start": win_start.isoformat(),
            "window_end": win_end.isoformat(),
            "strategy": strategy,
            "state": state_filter,
            "recommended_days": days_label,
            "recommended_hours": hours_label,
            "candidate_pool_count": len(candidates),
            "already_scheduled_excluded": excluded_upcoming,
            "proposed_count": len(chosen),
            "wave_url": wave_url,
            "wave_summary": wave_summary,
            "basis": (
                "Draft wave ranked from the brand's own approved recaps over the last "
                "365 days and Account Map store roster, excluding stores that already "
                "have an upcoming scheduled request or event. Nothing has been booked "
                "yet: clicking the wave button opens Account Map with these stores, "
                "dates, weekdays, and shift hours pre-loaded for review."
            ),
            "untrusted_text_note": UNTRUSTED_NOTE,
            "stores": chosen,
        },
        len(chosen),
    )


def _load_tenant_wave_inputs(
    tenant_id: int,
    today: date,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> tuple[dict[str, dict], set[str], list[dict], dict[int, str], list[tuple[int, int, int]]]:
    from zoneinfo import ZoneInfo

    from events.distributor_scope import event_distributor_q
    from events.market import parse_address_geo
    from events.models import Request
    from events.retailer_aliases import accepted_alias_map, resolve_store_name
    from recaps.explain_facts import recap_facts
    from recaps.store_places import live_events, tenant_places
    from utils.graphql.territory import (
        event_chains_q,
        event_states_q,
        request_chains_q,
        request_states_q,
    )

    if mcp._is_impossible_scope(states, chains):
        return {}, set(), [], {}, []

    places = tenant_places(tenant_id)
    aliases = accepted_alias_map(tenant_id)
    name_counts: dict[str, Counter[str]] = defaultdict(Counter)
    directory: dict[str, dict] = {}
    upcoming_keys: set[str] = set()

    req_qs = Request.objects.filter(tenant_id=tenant_id, deleted_at__isnull=True)
    req_st_q = request_states_q(states)
    if req_st_q is not None:
        req_qs = req_qs.filter(req_st_q)
    req_ch_q = request_chains_q(chains)
    if req_ch_q is not None:
        req_qs = req_qs.filter(req_ch_q)
    if distributor_ids:
        req_qs = req_qs.filter(distributor_id__in=distributor_ids)

    req_rows = req_qs.values_list(
        "pk", "retailer__name", "retailer_name", "name", "address", "state__code", "date"
    )
    for pk, retailer, typed, req_name, addr, st_code, req_dt in req_rows.order_by("pk"):
        skey = places.index.store_for_request(int(pk))
        if not skey:
            continue
        label = next((s.strip() for s in (retailer, typed, req_name) if s and s.strip()), "")
        if label:
            name_counts[skey][resolve_store_name(label, aliases)] += 1
        entry = directory.setdefault(skey, {"name": "", "address": "", "city": "", "state": ""})
        if not entry["address"] and (addr or "").strip():
            entry["address"] = addr.strip()
            geo = parse_address_geo(entry["address"])
            entry["city"] = (geo.city or "").strip()
            entry["state"] = (st_code or geo.state_code or "").upper()
        if not entry["state"] and st_code:
            entry["state"] = st_code.upper()
        if req_dt is not None:
            req_day = req_dt.date() if hasattr(req_dt, "date") else req_dt
            if isinstance(req_day, date) and req_day >= today:
                upcoming_keys.add(skey)

    for skey, counts in name_counts.items():
        if counts and skey in directory:
            directory[skey]["name"] = counts.most_common(1)[0][0]

    scoped_events_qs = live_events(tenant_id)
    ev_st_q = event_states_q(states)
    if ev_st_q is not None:
        scoped_events_qs = scoped_events_qs.filter(ev_st_q)
    ev_ch_q = event_chains_q(chains)
    if ev_ch_q is not None:
        scoped_events_qs = scoped_events_qs.filter(ev_ch_q)
    if distributor_ids:
        scoped_events_qs = scoped_events_qs.filter(event_distributor_q(distributor_ids))

    has_scope = bool(states or chains or distributor_ids)
    if has_scope:
        scoped_event_ids = set(scoped_events_qs.values_list("id", flat=True))
        e_keys = sorted(
            {
                skey
                for ev_id, skey in places.index.by_event.items()
                if ev_id in scoped_event_ids
                and skey.startswith("e")
                and skey not in directory
            }
        )
    else:
        e_keys = sorted(
            {
                skey
                for skey in places.index.by_event.values()
                if skey.startswith("e") and skey not in directory
            }
        )
    if e_keys:
        from recaps.store_places import store_header

        for skey in e_keys:
            hdr = store_header(tenant_id, places, skey)
            if hdr.get("name") or hdr.get("address"):
                directory[skey] = {
                    "name": hdr.get("name", ""),
                    "address": hdr.get("address", ""),
                    "city": hdr.get("city", ""),
                    "state": hdr.get("state", ""),
                }

    future_events = scoped_events_qs.filter(start_time__date__gte=today)
    upcoming_keys.update(places.for_events(future_events).values())

    hist_start = today - timedelta(days=365)
    scope_kw = {
        k: v
        for k, v in (
            ("states", states),
            ("chains", chains),
            ("distributor_ids", distributor_ids),
        )
        if v
    }
    recaps = recap_facts(tenant_id, hist_start, today, **scope_kw)
    event_ids = {int(r["event_id"]) for r in recaps if r.get("event_id")}
    event_store_map = places.for_event_ids(event_ids)

    ops_tz = ZoneInfo("America/Los_Angeles")
    shift_samples: list[tuple[int, int, int]] = []
    if event_ids:
        recent_cutoff = today - timedelta(days=180)
        ev_times = (
            scoped_events_qs.filter(id__in=event_ids, start_time__date__gte=recent_cutoff)
            .values_list("start_time", "end_time")[:400]
        )
        for st_dt, en_dt in ev_times:
            if not st_dt:
                continue
            local_st = st_dt.astimezone(ops_tz)
            local_en = en_dt.astimezone(ops_tz) if en_dt else None
            js_day = (local_st.date().weekday() + 1) % 7
            end_hour = local_en.hour if local_en and local_en > local_st else min(local_st.hour + 4, 23)
            shift_samples.append((js_day, local_st.hour, end_hour))

    return directory, upcoming_keys, recaps, event_store_map, shift_samples


def propose_demo_wave(ctx: mcp.ToolContext, args: dict) -> tuple[dict, int]:
    store_count = mcp._int_arg(args, "store_count", DEFAULT_WAVE_STORES, 1, MAX_WAVE_STORES)
    strategy = args.get("strategy") or "balanced"
    if strategy not in WAVE_STRATEGIES:
        raise mcp.ToolInputError("strategy must be one of: " + ", ".join(WAVE_STRATEGIES) + ".")
    state_filter = mcp._clean_state_arg(args.get("state"))
    chain_arg = mcp._clean_text_arg(args.get("chain"), "chain")
    states = mcp._effective_states(ctx, arg_state=state_filter, arg_states=args.get("states"))
    chains = mcp._effective_chains(ctx, arg_chain=chain_arg, arg_chains=args.get("chains"))
    dist_ids = mcp._effective_distributor_ids(ctx)
    today = today_date()
    win_start, win_end = resolve_wave_window(args.get("target_month"), today)
    if mcp._is_impossible_scope(states, chains):
        directory, upcoming_keys, recaps, event_store_map, shift_samples = (
            {},
            set(),
            [],
            {},
            [],
        )
    else:
        directory, upcoming_keys, recaps, event_store_map, shift_samples = (
            _load_tenant_wave_inputs(
                ctx.tenant_id,
                today,
                states=states,
                chains=chains,
                distributor_ids=dist_ids,
            )
        )
    effective_state_filter = state_filter or (
        states[0]
        if states and len(states) == 1 and states[0] != mcp._IMPOSSIBLE_STATE
        else None
    )
    return build_wave_proposal(
        brand_name=ctx.tenant_name,
        today=today,
        win_start=win_start,
        win_end=win_end,
        store_count=store_count,
        strategy=strategy,
        state_filter=effective_state_filter,
        directory=directory,
        upcoming_keys=upcoming_keys,
        recap_rows=recaps,
        event_store_map=event_store_map,
        shift_samples=shift_samples,
    )


# ─── Registry ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class ChatTool:
    name: str
    label: str
    description: str
    parameters: dict
    handler: object
    # Where in Spark the brand sees this data (a client route).
    link: str
    link_label: str


def _from_mcp(name: str, label: str, link: str, link_label: str) -> ChatTool:
    tool = mcp.TOOLS[name]
    return ChatTool(
        name, label, tool.description, tool.input_schema, tool.handler, link, link_label
    )


_DATE_PROPS = dict(mcp._DATE_PROPS)

_TOOL_DEEP_LINKS: dict[str, str] = {
    "get_program_kpis": "/client-dashboard#performance",
    "list_recaps": "/recaps/list",
    "get_consumer_breakdown": "/client-dashboard#performance",
    "list_upcoming_events": "/upcoming",
    "list_pending_approvals": "/my-approvals",
    "get_weekly_summary": "/client-dashboard",
    "get_shelf_compliance_summary": "/shelf-voice",
    "get_demo_cost_summary": "/demo-costs",
    "get_store_velocity_and_roi": "/retailer-pos",
    "get_competitor_mentions": "/client-dashboard#performance",
    "get_sku_scorecard": "/reports/sku-scorecard",
    "get_cohort_and_repeat_curves": "/reports",
    "get_sample_stock_runway": "/sample-stock",
    "get_rebates_summary": "/reports/rebates",
    "get_voice_intelligence": "/shelf-voice",
    "get_activation_plan_pacing": "/plans",
    "get_period_change_drivers": "/client-dashboard#performance",
    "get_store_performance": "/account-map",
    "get_store_recommendations": "/client-dashboard",
    "get_consumer_mention_trends": "/client-dashboard#performance",
    "search_consumer_comments": "/client-dashboard#performance",
    "propose_demo_wave": "/account-map",
    "get_store_signals": "/account-map",
    "get_budget_pacing_and_roi_leaderboard": "/roi-pacing",
    "get_buyer_report_and_merchandising_lift": "/buyer-report",
    "get_store_dossier_and_coverage": "/account-map",
    "get_recommended_next_actions": "/client-dashboard#recommended-actions",
}

CHAT_TOOLS: dict[str, ChatTool] = {
    t.name: t
    for t in [
        _from_mcp("get_program_kpis", "Program KPIs", _TOOL_DEEP_LINKS["get_program_kpis"], "Performance"),
        _from_mcp("list_recaps", "Recaps", _TOOL_DEEP_LINKS["list_recaps"], "Recaps"),
        _from_mcp(
            "get_consumer_breakdown",
            "Consumer breakdown",
            _TOOL_DEEP_LINKS["get_consumer_breakdown"],
            "Performance",
        ),
        _from_mcp("list_upcoming_events", "Upcoming events", _TOOL_DEEP_LINKS["list_upcoming_events"], "Upcoming"),
        ChatTool(
            "list_pending_approvals",
            "Pending approvals",
            mcp.PENDING_APPROVALS_DESCRIPTION,
            {"type": "object", "properties": {}, "additionalProperties": False},
            mcp.list_pending_approvals,
            _TOOL_DEEP_LINKS["list_pending_approvals"],
            "Approvals",
        ),
        _from_mcp("get_weekly_summary", "Weekly summary", _TOOL_DEEP_LINKS["get_weekly_summary"], "Home"),
        _from_mcp(
            "get_shelf_compliance_summary",
            "Shelf compliance",
            _TOOL_DEEP_LINKS["get_shelf_compliance_summary"],
            "Shelf & Voice",
        ),
        _from_mcp("get_demo_cost_summary", "Demo costs", _TOOL_DEEP_LINKS["get_demo_cost_summary"], "Demo costs"),
        _from_mcp(
            "get_store_velocity_and_roi",
            "Store velocity and ROI",
            _TOOL_DEEP_LINKS["get_store_velocity_and_roi"],
            "Retailer POS",
        ),
        _from_mcp(
            "get_competitor_mentions",
            "Competitor mentions",
            _TOOL_DEEP_LINKS["get_competitor_mentions"],
            "Performance",
        ),
        _from_mcp(
            "get_sku_scorecard",
            "SKU scorecard",
            _TOOL_DEEP_LINKS["get_sku_scorecard"],
            "SKU Scorecard",
        ),
        _from_mcp(
            "get_cohort_and_repeat_curves",
            "Cohorts & repeat curves",
            _TOOL_DEEP_LINKS["get_cohort_and_repeat_curves"],
            "Reports",
        ),
        _from_mcp(
            "get_sample_stock_runway",
            "Sample stock runway",
            _TOOL_DEEP_LINKS["get_sample_stock_runway"],
            "Sample Stock",
        ),
        _from_mcp(
            "get_rebates_summary",
            "Rebates & trial",
            _TOOL_DEEP_LINKS["get_rebates_summary"],
            "Rebates",
        ),
        _from_mcp(
            "get_voice_intelligence",
            "Shopper voice intelligence",
            _TOOL_DEEP_LINKS["get_voice_intelligence"],
            "Shelf & Voice",
        ),
        _from_mcp(
            "get_activation_plan_pacing",
            "Plan & goal pacing",
            _TOOL_DEEP_LINKS["get_activation_plan_pacing"],
            "Activation Plans",
        ),
        _from_mcp(
            "get_period_change_drivers",
            "Period change drivers",
            _TOOL_DEEP_LINKS["get_period_change_drivers"],
            "Performance",
        ),
        _from_mcp(
            "get_store_performance",
            "Store performance",
            _TOOL_DEEP_LINKS["get_store_performance"],
            "Account map",
        ),
        ChatTool(
            "get_store_recommendations",
            "Store recommendations",
            "The brand's published store recommendations (stores worth a return "
            "visit, stores to fix) and alerts about last week, as shown on the "
            "Home page. Reviewed by Ignite before they are published.",
            {"type": "object", "properties": {}},
            get_store_recommendations,
            _TOOL_DEEP_LINKS["get_store_recommendations"],
            "Home",
        ),
        _from_mcp(
            "get_consumer_mention_trends",
            "What consumers mention",
            _TOOL_DEEP_LINKS["get_consumer_mention_trends"],
            "Performance",
        ),
        _from_mcp(
            "search_consumer_comments",
            "Consumer comments",
            _TOOL_DEEP_LINKS["search_consumer_comments"],
            "Performance",
        ),
        ChatTool(
            "propose_demo_wave",
            "Draft demo wave",
            "Rank candidate stores from historical approved recaps and the Account "
            "Map roster (excluding stores that already have an upcoming scheduled "
            "visit) and prepare a pre-loaded Account Map Wave Planner link with "
            "recommended dates, weekdays, and shift hours. Read-only: creates no "
            "requests until the user reviews and submits on Account Map. Use when "
            "asked to plan, recommend, or build an upcoming wave of demos (e.g. "
            "'Plan next month's 20 demos' or 'Build an overdue TX wave').",
            {
                "type": "object",
                "properties": {
                    "store_count": {
                        "type": "integer",
                        "description": "Number of stores to propose in the draft wave (1-25, default 12).",
                    },
                    "strategy": {
                        "type": "string",
                        "enum": list(WAVE_STRATEGIES),
                        "description": "Store ranking strategy: balanced (default), high_conversion, overdue, or high_volume.",
                    },
                    "state": {
                        "type": "string",
                        "description": "Optional two-letter state code (e.g. CA, TX) to scope the wave.",
                    },
                    "chain": {
                        "type": "string",
                        "description": "Optional retailer banner name filter to scope the wave.",
                    },
                    "target_month": {
                        "type": "string",
                        "description": "Optional target month as YYYY-MM (e.g. 2026-12). Defaults to next month.",
                    },
                },
            },
            propose_demo_wave,
            _TOOL_DEEP_LINKS["propose_demo_wave"],
            "Open Wave Planner",
        ),
        _from_mcp(
            "get_store_signals",
            "Store signals",
            _TOOL_DEEP_LINKS["get_store_signals"],
            "Account map",
        ),
        _from_mcp(
            "get_budget_pacing_and_roi_leaderboard",
            "Budget pacing & ROI",
            _TOOL_DEEP_LINKS["get_budget_pacing_and_roi_leaderboard"],
            "ROI & Pacing",
        ),
        _from_mcp(
            "get_buyer_report_and_merchandising_lift",
            "Buyer report & merchandising lift",
            _TOOL_DEEP_LINKS["get_buyer_report_and_merchandising_lift"],
            "Buyer Report",
        ),
        _from_mcp(
            "get_store_dossier_and_coverage",
            "Store dossier & coverage",
            _TOOL_DEEP_LINKS["get_store_dossier_and_coverage"],
            "Store Profile",
        ),
        _from_mcp(
            "get_recommended_next_actions",
            "Recommended next actions",
            _TOOL_DEEP_LINKS["get_recommended_next_actions"],
            "Recommended actions",
        ),
    ]
}


ADMIN_OPS_TOOLS: dict[str, ChatTool] = {
    t.name: t
    for t in [
        ChatTool(
            "ops_unstaffed_weekend_shifts",
            "Unstaffed shifts",
            "Ignite Admin Ops only: list unstaffed shifts across all brands (or just "
            "the active brand) for the upcoming weekend (Fri-Sun) or the next N days.",
            {
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": ["weekend", "upcoming"],
                        "description": "Use 'weekend' (default) for Fri-Sun or 'upcoming' for next N days.",
                    },
                    "days_ahead": {
                        "type": "integer",
                        "description": "Optional number of days ahead (1-30) when scope is 'upcoming'.",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_unstaffed_weekend_shifts,
            "/schedule",
            "Staffing Board",
        ),
        ChatTool(
            "ops_recap_sla_breaches",
            "SLA breaches",
            "Ignite Admin Ops only: cross-brand pending approval requests open >72h, "
            "completed shifts missing a recap >72h, and unapproved recaps waiting >72h.",
            {
                "type": "object",
                "properties": {
                    "sla_hours": {
                        "type": "integer",
                        "description": "SLA age threshold in hours (default 72).",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_recap_sla_breaches,
            "/approvals",
            "Approvals & Missing Recaps",
        ),
        ChatTool(
            "ops_low_stock_runway_portfolio",
            "Low stock runway",
            "Ignite Admin Ops only: scan all brands' market storage stock for SKUs "
            "with <=2 weeks of estimated supply or below low-stock threshold.",
            {
                "type": "object",
                "properties": {
                    "max_weeks": {
                        "type": "number",
                        "description": "Runway alert threshold in weeks (default 2.0).",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_low_stock_runway_portfolio,
            "/inventory",
            "Inventory & Kits",
        ),
        ChatTool(
            "ops_overdue_kits_and_compliance_queue",
            "Overdue kits & compliance",
            "Ignite Admin Ops only: overdue BA demo kits past return due date plus "
            "the compliance credential queue (pending, expired, expiring <=30d).",
            {
                "type": "object",
                "properties": {
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_overdue_kits_and_compliance_queue,
            "/people/compliance",
            "Compliance Queue",
        ),
        ChatTool(
            "ops_ba_schedule_conflicts",
            "BA schedule conflicts & overtime",
            "Ignite Admin Ops only: scan upcoming shifts across all active brands "
            "for cross-brand BA double-bookings, <30m tight turnarounds, and "
            ">=40h weekly overtime warnings.",
            {
                "type": "object",
                "properties": {
                    "days_ahead": {
                        "type": "integer",
                        "description": "Number of upcoming days to scan (1-30, default 7).",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit reported conflicts to BAs scheduled on the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_ba_schedule_conflicts,
            "/schedule",
            "Calendar Staffing",
        ),
        ChatTool(
            "ops_clean_recap_triage_queue",
            "Recaps triage queue",
            "Ignite Admin Ops only: cross-brand pending recap review queue split "
            "into Clean (ready for bulk approval) vs Needs Eyes (blocking filing, "
            "photo, or math issues), with total pending counts and oldest queue age in hours.",
            {
                "type": "object",
                "properties": {
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_clean_recap_triage_queue,
            "/recaps/list",
            "Recaps Triage",
        ),
        ChatTool(
            "ops_ba_reliability_lookup",
            "BA reliability scorecard",
            "Ignite Admin Ops only: unified BA reliability scorecard over a rolling "
            "window (show-up %, on-time clock-in %, recap-on-time %, drops/claims, "
            "open flags, average rating). Optionally filter by brand name or active brand.",
            {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Rolling lookback window in days (1-365, default 90).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of ambassadors to return (1-100, default 20).",
                    },
                    "brand": {
                        "type": "string",
                        "description": "Optional active brand name filter (case-insensitive substring match).",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_ba_reliability_lookup,
            "/people/ambassadors",
            "BA Reliability",
        ),
        ChatTool(
            "ops_unbilled_revenue_summary",
            "Unbilled revenue summary",
            "Ignite Admin Ops only: summarize completed unbilled events and estimated "
            "billable revenue ready to invoice across brands (or the active brand).",
            {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Optional ISO start date YYYY-MM-DD (default: 90 days ago).",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "Optional ISO end date YYYY-MM-DD (default: today).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of brands to include (1-50, default 20).",
                    },
                    "current_brand_only": {
                        "type": "boolean",
                        "description": "Set true to limit to the active brand; false (default) scans all brands.",
                    },
                },
            },
            ops_tools.ops_unbilled_revenue_summary,
            "/billing",
            "Billing & Invoices",
        ),
        ChatTool(
            "ops_ai_spend_status",
            "AI spend & cache status",
            "Ignite Admin Ops only: read-only OpenAI spend, daily cap state, prompt "
            "cache-hit %, and top callers (features, models, tenants) for the last 24h and 7d.",
            {
                "type": "object",
                "properties": {},
            },
            ops_tools.ops_ai_spend_status,
            "/system-health",
            "System Health",
        ),
    ]
}


def is_admin_ops_tool(name: str) -> bool:
    return name in ADMIN_OPS_TOOLS


def get_tool(name: str, *, is_admin: bool = False) -> ChatTool | None:
    if name in CHAT_TOOLS:
        return CHAT_TOOLS[name]
    if is_admin and name in ADMIN_OPS_TOOLS:
        return ADMIN_OPS_TOOLS[name]
    return None


def openai_tools(*, is_admin: bool = False) -> list[dict]:
    from utils.ai_text import strict_function_tool

    pool = list(CHAT_TOOLS.values())
    if is_admin:
        pool.extend(ADMIN_OPS_TOOLS.values())
    return [strict_function_tool(t.name, t.description, t.parameters) for t in pool]


def today_date() -> date:
    return mcp._ops_today()


def today_iso() -> str:
    return today_date().isoformat()


def run(
    ctx: mcp.ToolContext, name: str, args: dict, *, is_admin: bool = False
) -> tuple[dict, int, bool]:
    """``(payload, rows, ok)``. Never raises: a bad argument or a failure is
    a payload with ``error`` the model can read."""
    import logging

    tool = get_tool(name, is_admin=is_admin)
    if tool is None:
        return {"error": f"There is no tool called {name[:60]}."}, 0, False
    # Strict schemas send every argument; null means "not given".
    clean = {k: v for k, v in (args or {}).items() if v is not None and k in tool.parameters.get("properties", {})}
    try:
        payload, count = tool.handler(ctx, clean)
        return payload, count, True
    except mcp.ToolInputError as exc:
        return {"error": str(exc)}, 0, False
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("brand chat tool %s failed tenant=%s", name, ctx.tenant_id)
        return {"error": "This data could not be read right now."}, 0, False
