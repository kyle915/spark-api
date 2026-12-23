"""Client-safe Cohort Comparison Matrix & Repeat-Visit Curve analytics.

Zero-migration read-only engines over existing Spark tables:

1. ``tenantCohortMatrix(tenantId, startDate, endDate, groupBy, states, chains)``
   Side-by-side comparison by ``retailer`` (banner) or ``market`` (City, ST):
   demos run, unique stores, consumers sampled, units sold, conversion %,
   avg units/demo, OSA %, avg shelf price vs. target MSRP, POS lift %, and
   brand-visible cost per unit.

2. ``tenantRepeatVisitCurve(tenantId, startDate, endDate, states, chains)``
   Compares performance across store visit ordinals (Visit #1, #2, #3, #4+)
   computed over each physical store's lifetime approved history, plus optimal
   rebook cadence buckets (<3 wks, 3–5 wks, 6–8 wks, 9+ wks) and first-time
   shopper %.

Strictly tenant-scoped, approved/non-archived recaps only, zero BA PII.
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import strawberry

from recaps.chain_names import in_chains
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)


def _round1(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _round2(val: float) -> float:
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _iso_date(raw: str | None) -> date | None:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


@strawberry.type
class CohortMatrixRow:
    cohort_key: str
    label: str
    visits: int
    unique_stores: int
    consumers: int
    units_sold: int
    conversion_pct: float | None = None
    avg_units_per_demo: float | None = None
    avg_consumers_per_demo: float | None = None
    osa_rate_pct: float | None = None
    audited_visits: int = 0
    avg_shelf_price: float | None = None
    price_variance_pct: float | None = None
    pos_lift_pct: float | None = None
    demo_spend: float | None = None
    cost_per_unit: float | None = None


@strawberry.type
class CohortMatrixResult:
    group_by: str
    start_date: str | None = None
    end_date: str | None = None
    target_msrp: float | None = None
    total_visits: int = 0
    total_consumers: int = 0
    total_units_sold: int = 0
    overall_conversion_pct: float | None = None
    rows: list[CohortMatrixRow] = strawberry.field(default_factory=list)


@strawberry.type
class RepeatVisitBucket:
    key: str
    label: str
    visits: int
    unique_stores: int
    consumers: int
    units_sold: int
    avg_consumers: float | None = None
    avg_units_sold: float | None = None
    conversion_pct: float | None = None
    first_time_pct: float | None = None


@strawberry.type
class OneVisitWinnerStore:
    store_key: str
    store_name: str
    address: str = ""
    city: str = ""
    state: str = ""
    retailer: str = ""
    visits: int = 1
    last_visit_date: str = ""
    consumers: int = 0
    units_sold: int = 0
    conversion_pct: float | None = None


@strawberry.type
class FatiguedStoreItem:
    store_key: str
    store_name: str
    address: str = ""
    city: str = ""
    state: str = ""
    retailer: str = ""
    visits: int = 0
    last_visit_date: str = ""
    early_conversion_pct: float | None = None
    recent_conversion_pct: float | None = None
    conversion_drop_pp: float | None = None
    early_avg_units: float | None = None
    recent_avg_units: float | None = None


@strawberry.type
class RepeatVisitCurveResult:
    start_date: str | None = None
    end_date: str | None = None
    total_visits: int = 0
    repeat_store_count: int = 0
    headline: str = ""
    recommended_cadence: str = ""
    sweet_spot_callout: str = ""
    by_visit_ordinal: list[RepeatVisitBucket] = strawberry.field(default_factory=list)
    by_cadence: list[RepeatVisitBucket] = strawberry.field(default_factory=list)
    one_visit_winners: list[OneVisitWinnerStore] = strawberry.field(default_factory=list)
    fatigued_stores: list[FatiguedStoreItem] = strawberry.field(default_factory=list)


def _banner_for_fact(fact: dict[str, Any], aliases: dict[str, str]) -> str:
    from recaps.catalog_hygiene import clean_store_display_name

    town = f"{fact.get('city') or ''}, {fact.get('state') or ''}"
    for cand in (fact.get("store"), fact.get("title_place")):
        cleaned = clean_store_display_name(
            cand, aliases, strip_store_number=True, address=town
        )
        if cleaned:
            return cleaned
    return "Other / Independent"


def _market_for_fact(fact: dict[str, Any]) -> str:
    city = (fact.get("city") or "").strip()
    state = (fact.get("state") or "").strip().upper()
    if city and state:
        return f"{city}, {state}"
    if state:
        return state
    if city:
        return city
    return "Unmapped market"


def _matches_territory(
    fact: dict[str, Any],
    *,
    states_set: set[str],
    chains: list[str],
    aliases: dict[str, str],
    banner: str,
) -> bool:
    if states_set:
        st = (fact.get("state") or "").strip().upper()
        if st not in states_set:
            return False
    return in_chains(banner, chains, aliases)


def _ordinal_bucket(ordinal: int) -> tuple[str, str]:
    if ordinal <= 1:
        return "visit_1", "Visit #1"
    if ordinal == 2:
        return "visit_2", "Visit #2"
    if ordinal == 3:
        return "visit_3", "Visit #3"
    return "visit_4_plus", "Visit #4+"


def _cadence_bucket(days_since_prev: int) -> tuple[str, str]:
    weeks = days_since_prev / 7.0
    if weeks < 3.0:
        return "under_3w", "< 3 wks"
    if weeks < 6.0:
        return "3_5w", "3–5 wks"
    if weeks < 9.0:
        return "6_8w", "6–8 wks"
    return "9_plus_w", "9+ wks"


#: The same gaps between visits, for a sentence.
CADENCE_WORDS = {
    "under_3w": "less than 3 weeks",
    "3_5w": "3–5 weeks",
    "6_8w": "6–8 weeks",
    "9_plus_w": "9 weeks or more",
}


def compute_repeat_visit_curve_from_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure computation for Repeat-Visit Curve & Optimal Rebook Cadence.

    Each input row carries:
      ``store_key``, ``day`` (date), ``in_window`` (bool), ``consumers`` (int|None),
      ``units`` (int|None), ``base`` (int|None), ``ft_num`` (int), ``ft_den`` (int).
    """
    by_store: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        sk = (row.get("store_key") or "").strip()
        day = row.get("day")
        if not sk or day is None:
            continue
        by_store.setdefault(sk, []).append(row)

    ordinal_order = [
        ("visit_1", "Visit #1"),
        ("visit_2", "Visit #2"),
        ("visit_3", "Visit #3"),
        ("visit_4_plus", "Visit #4+"),
    ]
    cadence_order = [
        ("under_3w", "< 3 wks"),
        ("3_5w", "3–5 wks"),
        ("6_8w", "6–8 wks"),
        ("9_plus_w", "9+ wks"),
    ]

    def _empty_bucket() -> dict[str, Any]:
        return {
            "visits": 0,
            "stores": set(),
            "consumers": 0,
            "consumers_n": 0,
            "units": 0,
            "units_n": 0,
            "base": 0,
            "ft_num": 0,
            "ft_den": 0,
        }

    ord_buckets = {k: _empty_bucket() for k, _ in ordinal_order}
    cad_buckets = {k: _empty_bucket() for k, _ in cadence_order}
    repeat_stores_in_window: set[str] = set()
    single_visit_candidates: list[dict[str, Any]] = []
    fatigued_candidates: list[dict[str, Any]] = []
    total_visits = 0

    def _slice_perf(
        slice_rows: list[dict[str, Any]],
    ) -> tuple[int, float | None, float | None]:
        conv_units = 0
        conv_base = 0
        unit_vals: list[int] = []
        for row_item in slice_rows:
            b_raw = row_item.get("base")
            u_raw = row_item.get("units")
            if b_raw:
                u_val = int(u_raw or 0)
                b_val = int(b_raw)
                conv_units += u_val
                conv_base += b_val
                unit_vals.append(u_val)
            elif u_raw is not None:
                unit_vals.append(int(u_raw))
        conv_pct = (
            _round1((conv_units / conv_base) * 100.0) if conv_base >= 10 else None
        )
        avg_units = (
            _round1(sum(unit_vals) / len(unit_vals)) if unit_vals else None
        )
        return conv_base, conv_pct, avg_units

    def _first_non_empty(
        seq: list[dict[str, Any]], *fields: str, upper: bool = False
    ) -> str:
        for item in reversed(seq):
            for fld in fields:
                val = str(item.get(fld) or "").strip()
                if val:
                    return val.upper() if upper else val
        return ""

    def _add(b: dict[str, Any], sk: str, r: dict[str, Any]) -> None:
        b["visits"] += 1
        b["stores"].add(sk)
        if r.get("consumers") is not None:
            b["consumers"] += int(r["consumers"])
            b["consumers_n"] += 1
        if r.get("base"):
            b["units"] += int(r.get("units") or 0)
            b["base"] += int(r["base"])
            b["units_n"] += 1
        elif r.get("units") is not None:
            b["units"] += int(r["units"])
            b["units_n"] += 1
        if r.get("ft_den"):
            b["ft_num"] += int(r.get("ft_num") or 0)
            b["ft_den"] += int(r["ft_den"])

    for sk, store_rows in by_store.items():
        store_rows.sort(key=lambda r: (r["day"], str(r.get("recap_key") or "")))
        if len(store_rows) == 1 and store_rows[0].get("in_window", True):
            r0 = store_rows[0]
            u0 = int(r0.get("units") or 0)
            b0 = int(r0.get("base") or r0.get("consumers") or 0)
            c0 = int(r0.get("consumers") or b0 or 0)
            conv0 = _round1((u0 / b0) * 100.0) if b0 > 0 and u0 > 0 else None
            if u0 > 0 or (conv0 is not None and conv0 > 0):
                single_visit_candidates.append(
                    {
                        "store_key": sk,
                        "store_name": str(r0.get("store") or r0.get("banner") or "Retail Store").strip()
                        or "Retail Store",
                        "address": str(r0.get("address") or "").strip(),
                        "city": str(r0.get("city") or "").strip(),
                        "state": str(r0.get("state") or "").strip().upper(),
                        "retailer": str(r0.get("banner") or "").strip(),
                        "visits": 1,
                        "last_visit_date": r0["day"].isoformat() if isinstance(r0["day"], date) else "",
                        "consumers": c0,
                        "units_sold": u0,
                        "conversion_pct": conv0,
                    }
                )
        elif len(store_rows) >= 4 and any(r.get("in_window", True) for r in store_rows):
            early_base, early_conv, early_avg_u = _slice_perf(store_rows[:2])
            recent_base, recent_conv, recent_avg_u = _slice_perf(store_rows[-2:])
            conv_drop_pp = (
                _round1(early_conv - recent_conv)
                if (
                    early_base >= 10
                    and recent_base >= 10
                    and early_conv is not None
                    and recent_conv is not None
                )
                else None
            )
            has_conv_fatigue = conv_drop_pp is not None and conv_drop_pp >= 5.0
            has_unit_fatigue = (
                early_avg_u is not None
                and recent_avg_u is not None
                and early_avg_u >= 5.0
                and Decimal(str(recent_avg_u))
                <= Decimal(str(early_avg_u)) * Decimal("0.80")
            )
            if has_conv_fatigue or has_unit_fatigue:
                latest_row = store_rows[-1]
                fatigued_candidates.append(
                    {
                        "store_key": sk,
                        "store_name": _first_non_empty(store_rows, "store", "banner")
                        or "Retail Store",
                        "address": _first_non_empty(store_rows, "address"),
                        "city": _first_non_empty(store_rows, "city"),
                        "state": _first_non_empty(store_rows, "state", upper=True),
                        "retailer": _first_non_empty(store_rows, "banner"),
                        "visits": len(store_rows),
                        "last_visit_date": (
                            latest_row["day"].isoformat()
                            if isinstance(latest_row["day"], date)
                            else ""
                        ),
                        "early_conversion_pct": early_conv,
                        "recent_conversion_pct": recent_conv,
                        "conversion_drop_pp": conv_drop_pp,
                        "early_avg_units": early_avg_u,
                        "recent_avg_units": recent_avg_u,
                    }
                )
        prev_day: date | None = None
        for idx, r in enumerate(store_rows, start=1):
            cur_day: date = r["day"]
            gap_days = (cur_day - prev_day).days if prev_day is not None else None
            prev_day = cur_day
            if not r.get("in_window", True):
                continue
            total_visits += 1
            okey, _olabel = _ordinal_bucket(idx)
            _add(ord_buckets[okey], sk, r)
            if idx >= 2:
                repeat_stores_in_window.add(sk)
            if gap_days is not None and gap_days >= 1:
                ckey, _clabel = _cadence_bucket(gap_days)
                _add(cad_buckets[ckey], sk, r)

    def _finish(order: list[tuple[str, str]], store_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for k, label in order:
            b = store_map[k]
            if b["visits"] <= 0:
                continue
            conv = (
                _round1((b["units"] / b["base"]) * 100.0)
                if b["base"] > 0
                else None
            )
            ft_pct = (
                _round1((b["ft_num"] / b["ft_den"]) * 100.0)
                if b["ft_den"] > 0
                else None
            )
            out.append(
                {
                    "key": k,
                    "label": label,
                    "visits": b["visits"],
                    "unique_stores": len(b["stores"]),
                    "consumers": b["consumers"],
                    "units_sold": b["units"],
                    "avg_consumers": (
                        _round1(b["consumers"] / b["consumers_n"])
                        if b["consumers_n"]
                        else None
                    ),
                    "avg_units_sold": (
                        _round1(b["units"] / b["units_n"])
                        if b["units_n"]
                        else None
                    ),
                    "conversion_pct": conv,
                    "first_time_pct": ft_pct,
                }
            )
        return out

    by_ordinal = _finish(ordinal_order, ord_buckets)
    by_cadence = _finish(cadence_order, cad_buckets)

    # Deterministic headline & recommended cadence
    headline = ""
    v1 = next((b for b in by_ordinal if b["key"] == "visit_1"), None)
    repeat_candidates = [b for b in by_ordinal if b["key"] != "visit_1" and b["visits"] >= 2]
    if v1 and repeat_candidates:
        best_repeat = max(
            repeat_candidates,
            key=lambda b: (
                b["conversion_pct"] if b["conversion_pct"] is not None else -1.0,
                b["avg_units_sold"] if b["avg_units_sold"] is not None else -1.0,
            ),
        )
        if v1["conversion_pct"] is not None and best_repeat["conversion_pct"] is not None:
            diff = _round1(best_repeat["conversion_pct"] - v1["conversion_pct"])
            direction = f"+{diff} pp higher" if diff > 0 else (f"{diff} pp" if diff < 0 else "steady")
            headline = (
                f"{best_repeat['label']} converts at {best_repeat['conversion_pct']}% "
                f"vs {v1['conversion_pct']}% on Visit #1 ({direction})."
            )
        elif v1["avg_units_sold"] is not None and best_repeat["avg_units_sold"] is not None:
            headline = (
                f"{best_repeat['label']} averages {best_repeat['avg_units_sold']} units/demo "
                f"vs {v1['avg_units_sold']} on Visit #1."
            )

    recommended_cadence = ""
    best_cad: dict[str, Any] | None = None
    solid_cadence = [b for b in by_cadence if b["visits"] >= 2 and (b["conversion_pct"] is not None or b["avg_units_sold"] is not None)]
    if solid_cadence:
        best = max(
            solid_cadence,
            key=lambda b: (
                b["conversion_pct"] if b["conversion_pct"] is not None else -1.0,
                b["avg_units_sold"] if b["avg_units_sold"] is not None else -1.0,
            ),
        )
        best_cad = best
        gap, visits = CADENCE_WORDS[best["key"]], best["visits"]
        converted, sold = best["conversion_pct"], best["avg_units_sold"]
        did_best = (
            f"converted best, at {converted}%"
            if converted is not None
            else f"sold the most, {sold} units a visit"
        )
        recommended_cadence = (
            f"Go back to a store after {gap}: return visits then {did_best} over {visits} visits."
        )

    # Filter & rank high-converting 1-visit winners ready for Visit #2.
    v1_conv_floor = (
        float(v1["conversion_pct"])
        if v1 and v1.get("conversion_pct") is not None
        else 20.0
    )
    above_floor = [
        c
        for c in single_visit_candidates
        if (c["conversion_pct"] is not None and c["conversion_pct"] >= min(v1_conv_floor, 30.0))
        or (c["conversion_pct"] is None and c["units_sold"] >= 10)
    ]
    winner_pool = above_floor if above_floor else single_visit_candidates
    winner_pool.sort(
        key=lambda c: (
            -(c["conversion_pct"] if c["conversion_pct"] is not None else -1.0),
            -int(c["units_sold"]),
            -int(c["consumers"]),
            c["store_name"].casefold(),
        )
    )
    one_visit_winners = winner_pool[:15]

    def _fatigue_rank_key(item: dict[str, Any]) -> tuple:
        drop_pp = item.get("conversion_drop_pp")
        eff_drop_pp = float(drop_pp) if (drop_pp is not None and drop_pp > 0) else -1.0
        early_u = item.get("early_avg_units")
        recent_u = item.get("recent_avg_units")
        unit_decline_pct = (
            ((float(early_u) - float(recent_u)) / float(early_u)) * 100.0
            if (early_u is not None and recent_u is not None and float(early_u) > 0)
            else -1.0
        )
        unit_decline_abs = (
            float(early_u) - float(recent_u)
            if (early_u is not None and recent_u is not None)
            else -1.0
        )
        return (
            -eff_drop_pp,
            -unit_decline_pct,
            -unit_decline_abs,
            -int(item.get("visits") or 0),
            str(item.get("store_name") or "").casefold(),
        )

    fatigued_candidates.sort(key=_fatigue_rank_key)
    fatigued_stores = fatigued_candidates[:15]

    sweet_spot_callout = ""
    if best_cad and one_visit_winners:
        cad_metric = (
            f"convert at {best_cad['conversion_pct']}%"
            if best_cad["conversion_pct"] is not None
            else f"average {best_cad['avg_units_sold']} units/demo"
        )
        sweet_spot_callout = (
            f"Doors rebooked on a {best_cad['label']} cadence {cad_metric} — "
            f"{len(one_visit_winners)} high-performing 1-visit "
            f"door{'s are' if len(one_visit_winners) != 1 else ' is'} ready for Visit #2."
        )
    elif one_visit_winners:
        sweet_spot_callout = (
            f"{len(one_visit_winners)} high-converting 1-visit "
            f"door{'s have' if len(one_visit_winners) != 1 else ' has'} not been rebooked yet — "
            f"schedule Visit #2 within 3–5 wks to compound velocity."
        )
    elif best_cad:
        sweet_spot_callout = recommended_cadence

    return {
        "total_visits": total_visits,
        "repeat_store_count": len(repeat_stores_in_window),
        "headline": headline,
        "recommended_cadence": recommended_cadence,
        "sweet_spot_callout": sweet_spot_callout,
        "by_visit_ordinal": by_ordinal,
        "by_cadence": by_cadence,
        "one_visit_winners": one_visit_winners,
        "fatigued_stores": fatigued_stores,
    }


def build_cohort_matrix(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    group_by: str = "retailer",
    states: list[str] | None = None,
    chains: list[str] | None = None,
    preloaded_facts: list[dict[str, Any]] | None = None,
    distributor_ids: list[int] | None = None,
    hide_spend: bool = False,
    every_recap: bool = False,
) -> dict[str, Any]:
    """Build Retailer Banner or Market cohort matrix from existing tables."""
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    gb = "market" if (group_by or "").strip().lower() == "market" else "retailer"
    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    eff_hide_spend = bool(hide_spend or norm_dist)
    cache_params: dict[str, Any] = {
        "gb": gb,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
        "every_recap": bool(every_recap),
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist
    if eff_hide_spend:
        cache_params["hide_spend"] = True

    return cached_tenant_report(
        "tenant_cohort_matrix",
        tenant_id,
        cache_params,
        lambda: _build_cohort_matrix_uncached(
            tenant_id,
            start,
            end,
            group_by=gb,
            states=norm_states,
            chains=norm_chains,
            preloaded_facts=preloaded_facts,
            distributor_ids=norm_dist or None,
            hide_spend=eff_hide_spend,
            every_recap=bool(every_recap),
        ),
        deepcopy_result=False,
        domain="pilot_pos",
    )


def _build_cohort_matrix_uncached(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    group_by: str,
    states: list[str],
    chains: list[str],
    preloaded_facts: list[dict[str, Any]] | None = None,
    distributor_ids: list[int] | None = None,
    hide_spend: bool = False,
    every_recap: bool = False,
) -> dict[str, Any]:
    from events.retailer_aliases import accepted_alias_map
    from pilot.models import CanonicalVisit, RetailerSalesRow
    from pilot.visible_rows import supported_cost_counted, visits_counted
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.explain_facts import recap_facts
    from recaps.models import CustomRecapFile
    from recaps.shelf_check import (
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        effective_answers,
        visit_answer,
    )
    from recaps.store_places import tenant_places
    from tenants.brand_kit import effective_target_msrp
    from tenants.models import Tenant

    tenant = Tenant.objects.filter(id=tenant_id).first()
    msrp_dec = effective_target_msrp(tenant) if tenant is not None else None
    target_msrp = float(msrp_dec) if msrp_dec is not None and msrp_dec > 0 else None

    aliases = accepted_alias_map(tenant_id)
    if preloaded_facts is not None:
        facts = preloaded_facts
    elif distributor_ids:
        facts = recap_facts(tenant_id, start, end, distributor_ids=distributor_ids)
    else:
        facts = recap_facts(tenant_id, start, end)
    states_set = {s.upper() for s in states}

    filtered: list[tuple[dict[str, Any], str, str]] = []
    for f in facts:
        banner = _banner_for_fact(f, aliases)
        if not _matches_territory(
            f, states_set=states_set, chains=chains, aliases=aliases, banner=banner
        ):
            continue
        label = _market_for_fact(f) if group_by == "market" else banner
        key = label.casefold()
        filtered.append((f, key, label))

    if not filtered:
        return {
            "group_by": group_by,
            "start_date": start.isoformat() if start else None,
            "end_date": end.isoformat() if end else None,
            "target_msrp": target_msrp,
            "total_visits": 0,
            "total_consumers": 0,
            "total_units_sold": 0,
            "overall_conversion_pct": None,
            "rows": [],
        }

    places = tenant_places(tenant_id)
    event_ids = {int(f["event_id"]) for f, _, _ in filtered if f.get("event_id")}
    event_store_map = places.for_event_ids(event_ids) if event_ids else {}

    # Map custom recap IDs to cohort key for shelf OSA & observed price roll-up.
    custom_recap_cohort: dict[int, str] = {}
    store_key_cohort: dict[str, str] = {}

    buckets: dict[str, dict[str, Any]] = {}
    for f, key, label in filtered:
        b = buckets.setdefault(
            key,
            {
                "key": key,
                "label": label,
                "visits": 0,
                "stores": set(),
                "consumers": 0,
                "consumers_n": 0,
                "units": 0,
                "units_n": 0,
                "base": 0,
                "audited_visits": 0,
                "on_shelf_visits": 0,
                "prices": [],
                "pos_units": 0.0,
                "pos_baseline": 0.0,
                "demo_spend": 0.0,
                "has_spend": False,
            },
        )
        b["visits"] += 1
        skey = event_store_map.get(int(f["event_id"])) if f.get("event_id") else None
        store_ident = skey or f.get("place") or f"{f.get('store') or ''}|{f.get('state') or ''}"
        if store_ident:
            b["stores"].add(store_ident)
        if skey:
            store_key_cohort.setdefault(skey, key)
        if f.get("consumers") is not None:
            b["consumers"] += int(f["consumers"])
            b["consumers_n"] += 1
        if f.get("base"):
            b["units"] += int(f.get("units") or 0)
            b["base"] += int(f["base"])
            b["units_n"] += 1
        elif f.get("units") is not None:
            b["units"] += int(f["units"])
            b["units_n"] += 1
        if f.get("kind") == "custom":
            custom_recap_cohort[int(f["id"])] = key

    # Shelf compliance (OSA % & avg shelf price) from existing shelf readings
    if custom_recap_cohort:
        by_recap: dict[int, list[dict[str, Any]]] = {}
        files = (
            CustomRecapFile.objects.filter(
                custom_recap_id__in=list(custom_recap_cohort.keys()),
                file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
            )
            .filter(_image_q())
            .select_related("shelf_reading", "shelf_correction")
        )
        for rf in files:
            ans = effective_answers(
                getattr(rf, "shelf_reading", None),
                getattr(rf, "shelf_correction", None),
            )
            if ans is not None:
                by_recap.setdefault(rf.custom_recap_id, []).append(ans)
        for rid, known in by_recap.items():
            ckey = custom_recap_cohort.get(rid)
            if not ckey or ckey not in buckets:
                continue
            b = buckets[ckey]
            visit = visit_answer(known)
            b["audited_visits"] += 1
            if visit["product_on_shelf"] == YES:
                b["on_shelf_visits"] += 1
            for ans in known:
                if ans.get("price") is not None:
                    try:
                        b["prices"].append(float(ans["price"]))
                    except (TypeError, ValueError):
                        pass

    # POS lift % per cohort from matched RetailerSalesRow in window
    if store_key_cohort:
        pos_qs = RetailerSalesRow.objects.filter(
            tenant_id=tenant_id,
            sales_import__is_active_version=True,
            match_status=RetailerSalesRow.MATCH_MATCHED,
            store_key__in=list(store_key_cohort.keys()),
        ).exclude(register_units__isnull=True).exclude(baseline_units__isnull=True)
        if start is not None:
            pos_qs = pos_qs.filter(week_start__gte=start)
        if end is not None:
            pos_qs = pos_qs.filter(week_start__lte=end)
        for sk, reg_u, base_u in pos_qs.values_list("store_key", "register_units", "baseline_units"):
            ckey = store_key_cohort.get(sk)
            if not ckey or ckey not in buckets:
                continue
            base_f = float(base_u or 0)
            if base_f > 0:
                buckets[ckey]["pos_units"] += float(reg_u or 0)
                buckets[ckey]["pos_baseline"] += base_f

    # Client-visible brand demo spend from CanonicalVisit (same spend shown on /buyer-report).
    # Suppressed for distributor-scoped and outside field-agency users.
    suppress_spend = bool(hide_spend or distributor_ids)
    if not suppress_spend and (store_key_cohort or event_ids):
        cv_qs = visits_counted(
            CanonicalVisit.objects.filter(
                tenant_id=tenant_id,
                exclude_from_aggregates=False,
            ).exclude(status=CanonicalVisit.STATUS_CANCELLED),
            every_recap=every_recap,
        )
        if start is not None:
            cv_qs = cv_qs.filter(visit_date__gte=start)
        if end is not None:
            cv_qs = cv_qs.filter(visit_date__lte=end)
        for sk, cost, chain_lbl, store_lbl, address, market_lbl, st_code in cv_qs.annotate(
            _cost=supported_cost_counted(every_recap=every_recap)
        ).values_list(
            "store_key",
            "_cost",
            "chain_label",
            "store_label",
            "address",
            "market",
            "state_code",
        ):
            if cost is None or float(cost) <= 0:
                continue
            ckey = store_key_cohort.get(sk or "")
            if not ckey:
                lbl = (
                    (market_lbl or st_code or "").strip()
                    if group_by == "market"
                    else clean_store_display_name(
                        chain_lbl or store_lbl,
                        aliases,
                        strip_store_number=True,
                        address=address,
                    )
                )
                if lbl and lbl.casefold() in buckets:
                    ckey = lbl.casefold()
            if ckey and ckey in buckets:
                buckets[ckey]["demo_spend"] += float(cost)
                buckets[ckey]["has_spend"] = True

    all_prices = [p for b in buckets.values() for p in b["prices"]]
    price_baseline = target_msrp or (
        sum(all_prices) / len(all_prices) if all_prices else None
    )

    rows_out: list[dict[str, Any]] = []
    tot_visits = 0
    tot_consumers = 0
    tot_units = 0
    tot_base = 0
    for b in buckets.values():
        tot_visits += b["visits"]
        tot_consumers += b["consumers"]
        tot_units += b["units"]
        tot_base += b["base"]

        conv = _round1((b["units"] / b["base"]) * 100.0) if b["base"] > 0 else None
        avg_u = _round1(b["units"] / b["units_n"]) if b["units_n"] > 0 else None
        avg_c = _round1(b["consumers"] / b["consumers_n"]) if b["consumers_n"] > 0 else None
        osa = (
            _round1((b["on_shelf_visits"] / b["audited_visits"]) * 100.0)
            if b["audited_visits"] > 0
            else None
        )
        avg_price = (
            _round2(sum(b["prices"]) / len(b["prices"])) if b["prices"] else None
        )
        price_var = (
            _round1(((avg_price - price_baseline) / price_baseline) * 100.0)
            if avg_price is not None and price_baseline and price_baseline > 0
            else None
        )
        pos_lift = (
            _round1(((b["pos_units"] - b["pos_baseline"]) / b["pos_baseline"]) * 100.0)
            if b["pos_baseline"] > 0
            else None
        )
        spend = (
            None
            if suppress_spend
            else (
                _round2(b["demo_spend"])
                if b["has_spend"] and b["demo_spend"] > 0
                else None
            )
        )
        cpu = (
            _round2(spend / b["units"])
            if spend is not None and b["units"] > 0
            else None
        )

        rows_out.append(
            {
                "cohort_key": b["key"],
                "label": b["label"],
                "visits": b["visits"],
                "unique_stores": len(b["stores"]),
                "consumers": b["consumers"],
                "units_sold": b["units"],
                "conversion_pct": conv,
                "avg_units_per_demo": avg_u,
                "avg_consumers_per_demo": avg_c,
                "osa_rate_pct": osa,
                "audited_visits": b["audited_visits"],
                "avg_shelf_price": avg_price,
                "price_variance_pct": price_var,
                "pos_lift_pct": pos_lift,
                "demo_spend": spend,
                "cost_per_unit": cpu,
            }
        )

    rows_out.sort(
        key=lambda r: (-r["units_sold"], -r["visits"], -r["consumers"], r["label"].casefold())
    )
    overall_conv = _round1((tot_units / tot_base) * 100.0) if tot_base > 0 else None
    return {
        "group_by": group_by,
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        "target_msrp": target_msrp,
        "total_visits": tot_visits,
        "total_consumers": tot_consumers,
        "total_units_sold": tot_units,
        "overall_conversion_pct": overall_conv,
        "rows": rows_out[:60],
    }


def build_repeat_visit_curve(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    preloaded_all_facts: list[dict[str, Any]] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    from recaps.report_cache import cached_tenant_report
    from utils.graphql.territory import normalize_chains, normalize_states

    norm_states = sorted(normalize_states(states))
    norm_chains = sorted(normalize_chains(chains), key=str.casefold)
    norm_dist = sorted({int(d) for d in distributor_ids}) if distributor_ids else []
    cache_params: dict[str, Any] = {
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }
    if norm_states:
        cache_params["states"] = norm_states
    if norm_chains:
        cache_params["chains"] = norm_chains
    if norm_dist:
        cache_params["dist"] = norm_dist

    return cached_tenant_report(
        "tenant_repeat_visit_curve",
        tenant_id,
        cache_params,
        lambda: _build_repeat_visit_curve_uncached(
            tenant_id,
            start,
            end,
            states=norm_states,
            chains=norm_chains,
            preloaded_all_facts=preloaded_all_facts,
            distributor_ids=norm_dist or None,
        ),
        deepcopy_result=False,
        domain="pilot_pos",
    )


def _build_repeat_visit_curve_uncached(
    tenant_id: int,
    start: date | None,
    end: date | None,
    *,
    states: list[str],
    chains: list[str],
    preloaded_all_facts: list[dict[str, Any]] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict[str, Any]:
    from events.retailer_aliases import accepted_alias_map
    from recaps.explain_facts import recap_facts
    from recaps.models import ConsumerEngagements, CustomFieldValue
    from recaps.store_places import tenant_places
    from recaps.tenant_overview import (
        _add_audience_from_pairs,
        _asks_first_time,
        _leading_int,
    )

    # Load full lifetime approved history so Visit #1/#2/#3/#4+ is true ordinal at each door.
    if preloaded_all_facts is not None:
        all_facts = preloaded_all_facts
    elif distributor_ids:
        all_facts = recap_facts(tenant_id, None, None, distributor_ids=distributor_ids)
    else:
        all_facts = recap_facts(tenant_id, None, None)
    if not all_facts:
        return {
            "start_date": start.isoformat() if start else None,
            "end_date": end.isoformat() if end else None,
            **compute_repeat_visit_curve_from_rows([]),
        }

    aliases = accepted_alias_map(tenant_id)
    places = tenant_places(tenant_id)
    event_ids = {int(f["event_id"]) for f in all_facts if f.get("event_id")}
    event_store_map = places.for_event_ids(event_ids) if event_ids else {}

    states_set = {s.upper() for s in states}

    custom_ids_in_window: list[int] = []
    legacy_ids_in_window: list[int] = []
    staged: list[dict[str, Any]] = []

    for f in all_facts:
        banner = _banner_for_fact(f, aliases)
        if not _matches_territory(
            f, states_set=states_set, chains=chains, aliases=aliases, banner=banner
        ):
            continue
        day: date = f["day"]
        in_window = (start is None or day >= start) and (end is None or day <= end)
        skey = event_store_map.get(int(f["event_id"])) if f.get("event_id") else None
        if not skey:
            skey = (f.get("place") or "").strip() or (
                f"{(f.get('store') or f.get('title_place') or '').casefold()}|{f.get('state') or ''}"
            )
        if not skey or skey == "|":
            continue
        rkey = f"{'C' if f['kind'] == 'custom' else 'L'}{f['id']}"
        if in_window:
            if f["kind"] == "custom":
                custom_ids_in_window.append(int(f["id"]))
            else:
                legacy_ids_in_window.append(int(f["id"]))
        staged.append(
            {
                "recap_key": rkey,
                "store_key": skey,
                "store": (f.get("store") or f.get("title_place") or "").strip(),
                "banner": banner,
                "city": (f.get("city") or "").strip(),
                "state": (f.get("state") or "").strip().upper(),
                "day": day,
                "in_window": in_window,
                "consumers": f.get("consumers"),
                "units": f.get("units"),
                "base": f.get("base"),
                "ft_num": 0,
                "ft_den": 0,
            }
        )

    ft_by_recap: dict[str, tuple[int, int]] = {}
    if custom_ids_in_window:
        pairs_by_recap: dict[int, list[tuple[str, str]]] = {}
        for rid, fname, val in (
            CustomFieldValue.objects.filter(
                custom_recap_id__in=custom_ids_in_window,
                custom_field__name__icontains="first",
            )
            .values_list("custom_recap_id", "custom_field__name", "value")
            .iterator()
        ):
            if fname and _asks_first_time(fname) and _leading_int(val) is not None:
                pairs_by_recap.setdefault(int(rid), []).append((fname, val))
        for rid, pairs in pairs_by_recap.items():
            aud = {
                "first_time_consumers": 0,
                "brand_aware_consumers": 0,
                "willing_to_purchase": 0,
            }
            _add_audience_from_pairs(pairs, aud)
            ft_by_recap[f"C{rid}"] = (int(aud["first_time_consumers"]), 0)

    if legacy_ids_in_window:
        for rid, total_c, ft_c in ConsumerEngagements.objects.filter(
            recap_id__in=legacy_ids_in_window
        ).values_list("recap_id", "total_consumer", "first_time_consumers"):
            if total_c and int(total_c) > 0:
                prev_ft, prev_tot = ft_by_recap.get(f"L{rid}", (0, 0))
                ft_by_recap[f"L{rid}"] = (
                    prev_ft + max(0, int(ft_c or 0)),
                    prev_tot + max(0, int(total_c or 0)),
                )

    for row in staged:
        ft_entry = ft_by_recap.get(row["recap_key"])
        if ft_entry:
            ft_n, ft_d = ft_entry
            if ft_d <= 0:
                ft_d = int(row["consumers"] or row["base"] or 0)
            if ft_d > 0 and ft_n <= ft_d:
                row["ft_num"] = ft_n
                row["ft_den"] = ft_d

    res = compute_repeat_visit_curve_from_rows(staged)
    winners = list(res.get("one_visit_winners") or [])
    fatigued = list(res.get("fatigued_stores") or [])
    if winners or fatigued:
        from recaps.store_places import store_headers_bulk, valid_key

        canonical_keys = list(
            dict.fromkeys(
                item["store_key"]
                for item in (*winners, *fatigued)
                if valid_key(item.get("store_key"))
            )
        )
        if canonical_keys:
            headers = store_headers_bulk(
                tenant_id, places, canonical_keys, aliases=aliases
            )
            for item in (*winners, *fatigued):
                hdr = headers.get(item["store_key"])
                if hdr:
                    if hdr.get("name"):
                        item["store_name"] = hdr["name"]
                    if hdr.get("address"):
                        item["address"] = hdr["address"]
                    if hdr.get("city"):
                        item["city"] = hdr["city"]
                    if hdr.get("state"):
                        item["state"] = hdr["state"]
    return {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
        **res,
        "one_visit_winners": winners,
        "fatigued_stores": fatigued,
    }


@strawberry.type
class CohortAnalyticsQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_cohort_matrix(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        group_by: str = "retailer",
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> CohortMatrixResult | None:
        """Side-by-side retailer banner or market cohort comparison matrix."""
        from recaps.explain_schema import _scope

        target, staff = await _scope(info, tenant_id)
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)
        req = getattr(info.context, "request", None)
        user = getattr(req, "user", None)

        def _build():
            from events.distributor_scope import user_distributor_ids
            from recaps.data_portability import is_provider_agency_only_user

            dids = (
                None
                if staff
                else (user_distributor_ids(user, target) if user is not None else None)
            )
            hide_spend = bool(dids) or (
                False
                if staff
                else (
                    is_provider_agency_only_user(user, target)
                    if user is not None
                    else False
                )
            )
            extra_kw: dict[str, Any] = {}
            if dids:
                extra_kw["distributor_ids"] = dids
            if hide_spend:
                extra_kw["hide_spend"] = True
            data = build_cohort_matrix(
                target,
                start_d,
                end_d,
                group_by=group_by,
                states=states,
                chains=chains,
                every_recap=bool(staff),
                **extra_kw,
            )
            return CohortMatrixResult(
                group_by=data["group_by"],
                start_date=data["start_date"],
                end_date=data["end_date"],
                target_msrp=data["target_msrp"],
                total_visits=data["total_visits"],
                total_consumers=data["total_consumers"],
                total_units_sold=data["total_units_sold"],
                overall_conversion_pct=data["overall_conversion_pct"],
                rows=[CohortMatrixRow(**r) for r in data["rows"]],
            )

        from utils.db import run_offthread

        try:
            return await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception("tenantCohortMatrix failed tenant=%s", target)
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_repeat_visit_curve(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> RepeatVisitCurveResult | None:
        """Visit #1 vs #2 vs #3 vs #4+ repeat-visit curve & optimal rebook cadence."""
        from recaps.explain_schema import _scope

        target, staff = await _scope(info, tenant_id)
        if target is None:
            return None
        start_d, end_d = _iso_date(start_date), _iso_date(end_date)
        req = getattr(info.context, "request", None)
        user = getattr(req, "user", None)

        def _build():
            from events.distributor_scope import user_distributor_ids

            dids = (
                None
                if staff
                else (user_distributor_ids(user, target) if user is not None else None)
            )
            extra_kw = {"distributor_ids": dids} if dids else {}
            data = build_repeat_visit_curve(
                target, start_d, end_d, states=states, chains=chains, **extra_kw
            )
            return RepeatVisitCurveResult(
                start_date=data["start_date"],
                end_date=data["end_date"],
                total_visits=data["total_visits"],
                repeat_store_count=data["repeat_store_count"],
                headline=data["headline"],
                recommended_cadence=data["recommended_cadence"],
                sweet_spot_callout=data.get("sweet_spot_callout") or "",
                by_visit_ordinal=[RepeatVisitBucket(**b) for b in data["by_visit_ordinal"]],
                by_cadence=[RepeatVisitBucket(**b) for b in data["by_cadence"]],
                one_visit_winners=[
                    OneVisitWinnerStore(**w)
                    for w in (data.get("one_visit_winners") or [])
                ],
                fatigued_stores=[
                    FatiguedStoreItem(**f)
                    for f in (data.get("fatigued_stores") or [])
                ],
            )

        from utils.db import run_offthread

        try:
            return await run_offthread(_build)
        except Exception:  # noqa: BLE001
            logger.exception("tenantRepeatVisitCurve failed tenant=%s", target)
            return None
