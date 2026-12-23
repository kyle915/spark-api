"""1-Click Shareable Buyer Pitch Decks service layer.

Builds a strictly tenant-scoped, buyer-safe snapshot from `/buyer-report` KPIs,
sampling lift, optional opted-in cost-per-unit-sold, retailer breakdown, top
store wins, and curated Live Photo Wall pins.

Security invariants:
- Non-staff users can only list, create, or revoke decks for their own
  authorized workspace tenant (requires consolidated brand access; creation and
  revocation require `can_edit_brand_ops`).
- Passcodes are hashed with Django's PBKDF2-SHA256 `make_password` and checked
  in constant time via `check_password` (`secrets.compare_digest`).
- Internal costs (`totalSupportedCost`, `costPerUnitSold`, `costPerSample`) are
  OFF by default (`include_costs=False`) and double-stripped on public output
  whenever `deck.include_costs` is False.
- Private internal notes, owner emails, agency/provider names, ambassador
  identities, and other tenants' data never enter the public payload.
- Totals and store names count only recaps the brand itself may open, also in a
  deck that Ignite staff make.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from brand_insights.deck_captions import enrich_deck_photos, overlay_snapshot_captions
from brand_insights.models import BuyerPitchDeck
from brand_insights.photo_wall import resolve_deck_photos
from brand_insights.pitch_qbr_data import (
    build_native_recap_buyer_rollup,
    build_pitch_footprint,
    build_pitch_pos_halo,
    build_pitch_shelf_compliance,
    build_pitch_shopper_voice,
    build_pitch_winning_skus,
    scoped_canonical_visits,
    synthesize_fallback_footprint,
    without_outdated_quotes,
)
from events.retailer_aliases import chain_key
from pilot.actions import build_weekly_buyer_store_report
from pilot.costs import quantize_money
from pilot.permissions import ResolvedWorkspaceAccess, log_workspace_audit
from pilot.pos import build_retailer_pos_measurement
from tenants.models import Tenant
from utils.stored_links import BRAND_PICTURE_FOLDERS, RECAP_FILE_FOLDERS, healed_link

logger = logging.getLogger(__name__)

MAX_EXPIRY_DAYS = 365
MAX_TOP_STORE_WINS = 8

DEFAULT_SLIDE_KEYS: tuple[str, ...] = (
    "kpis",
    "footprint",
    "pos_halo",
    "winning_skus",
    "shelf_compliance",
    "merchandising_lift",
    "shopper_voice",
    "retailer_breakdown",
    "top_store_wins",
    "photos",
)
VALID_SLIDE_KEYS = frozenset(DEFAULT_SLIDE_KEYS)
VALID_DECK_TYPES = frozenset({"qbr", "post_wave_followup"})
_SLIDE_KEY_ALIASES: dict[str, str] = {
    "halo": "pos_halo",
    "shelf": "shelf_compliance",
    "merchandising": "merchandising_lift",
    "stores": "top_store_wins",
    "skus": "winning_skus",
    "voice": "shopper_voice",
}


def _canonical_slide_key(raw_key: Any) -> str:
    k = str(raw_key or "").strip()
    return _SLIDE_KEY_ALIASES.get(k, k)


def sanitize_slide_config(raw: Any) -> dict[str, Any]:
    """Sanitize optional slide toggles, ordering, per-slide notes, and SKU focus."""
    if not isinstance(raw, dict):
        return {
            "enabledSlides": list(DEFAULT_SLIDE_KEYS),
            "slideOrder": list(DEFAULT_SLIDE_KEYS),
            "slideNotes": {},
            "skuFilter": [],
        }
    raw_enabled = raw.get("enabledSlides")
    raw_order = raw.get("slideOrder")
    known_in_saved_order = (
        {_canonical_slide_key(k) for k in raw_order}
        if isinstance(raw_order, list) and raw_order
        else set()
    )
    if isinstance(raw_enabled, list) and raw_enabled:
        enabled: list[str] = []
        for k in raw_enabled:
            ck = _canonical_slide_key(k)
            if ck in VALID_SLIDE_KEYS and ck not in enabled:
                enabled.append(ck)
        # Auto-enable newly introduced slides (e.g. merchandising_lift) only on
        # full legacy 9-slide saved configs whose slideOrder predated that slide key.
        legacy_pre_merch_keys = VALID_SLIDE_KEYS - {"merchandising_lift"}
        if (
            known_in_saved_order >= legacy_pre_merch_keys
            and "merchandising_lift" not in known_in_saved_order
            and "merchandising_lift" not in enabled
        ):
            enabled.append("merchandising_lift")
    else:
        enabled = list(DEFAULT_SLIDE_KEYS)
    if isinstance(raw_order, list) and raw_order:
        seen: set[str] = set()
        order: list[str] = []
        for k in raw_order:
            sk = _canonical_slide_key(k)
            if sk in VALID_SLIDE_KEYS and sk not in seen:
                seen.add(sk)
                order.append(sk)
        for k in DEFAULT_SLIDE_KEYS:
            if k not in seen:
                order.append(k)
    else:
        order = list(DEFAULT_SLIDE_KEYS)

    notes_out: dict[str, str] = {}
    raw_notes = raw.get("slideNotes")
    if isinstance(raw_notes, dict):
        for k, v in raw_notes.items():
            sk = _canonical_slide_key(k)
            if sk in VALID_SLIDE_KEYS and v is not None:
                clean_v = str(v).strip()[:400]
                if clean_v:
                    notes_out[sk] = clean_v

    sku_filter: list[str] = []
    raw_skus = raw.get("skuFilter")
    if not isinstance(raw_skus, list):
        raw_skus = raw.get("skuFocus")
    if isinstance(raw_skus, list):
        for s in raw_skus[:20]:
            cs = str(s).strip()[:120]
            if cs and cs not in sku_filter:
                sku_filter.append(cs)

    return {
        "enabledSlides": enabled,
        "slideOrder": order,
        "slideNotes": notes_out,
        "skuFilter": sku_filter,
    }


def hash_passcode(raw_passcode: str) -> str:
    clean = (raw_passcode or "").strip()
    if not clean:
        return ""
    if len(clean) < 4:
        raise ValueError("Passcode must be at least 4 characters.")
    if len(clean) > 64:
        raise ValueError("Passcode must be 64 characters or fewer.")
    return make_password(clean)


def verify_passcode(raw_passcode: str, stored_hash: str) -> bool:
    if not stored_hash:
        return True
    candidate = (raw_passcode or "").strip()
    if not candidate:
        return False
    return check_password(candidate, stored_hash)


def _mint_deck_token() -> str:
    for _ in range(12):
        candidate = f"pd_{secrets.token_urlsafe(24)}"
        if not BuyerPitchDeck.objects.filter(token=candidate).exists():
            return candidate
    raise RuntimeError("Could not mint unique BuyerPitchDeck token.")


def _tenant_brand_snapshot(tenant: Tenant) -> dict[str, Any]:
    manager = getattr(tenant, "themes", None)
    themes = list(manager.all()) if manager is not None else []
    theme = next(
        (t for t in themes if getattr(t, "color_scheme", None) == "light"), None
    )
    if theme is None:
        theme = next(
            (t for t in themes if getattr(t, "color_scheme", None) == "dark"), None
        )
    if theme is None and themes:
        theme = themes[0]
    css = (getattr(theme, "css_variables", None) or {}) if theme else {}
    if not isinstance(css, dict):
        css = {}
    out: dict[str, Any] = {
        "name": tenant.name,
        "slug": tenant.slug,
        "primary": css.get("--color-primary"),
        "cssVariables": css,
    }
    try:
        from tenants.brand_kit_studio import (
            extract_pitch_cover_from_tenant,
            extract_shelf_concept_from_tenant,
        )

        pitch_cover_url, pitch_cover_note = extract_pitch_cover_from_tenant(tenant)
        if pitch_cover_url:
            out["pitchCoverImageUrl"] = pitch_cover_url
            if pitch_cover_note:
                out["pitchCoverNote"] = pitch_cover_note
        shelf_url, shelf_note, shelf_fmt = extract_shelf_concept_from_tenant(tenant)
        if shelf_url:
            out["shelfConceptImageUrl"] = shelf_url
            if shelf_note:
                out["shelfConceptNote"] = shelf_note
            if shelf_fmt:
                out["shelfConceptFormat"] = shelf_fmt
    except Exception:  # noqa: BLE001 — optional visual cover
        logger.debug("pitch cover brand snapshot lookup skipped tenant=%s", tenant.id, exc_info=True)
    return out


def _safe_div_money(numerator: Decimal, denominator: int) -> str | None:
    if denominator <= 0:
        return None
    val = (numerator / Decimal(denominator)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return str(val)


def _build_deck_snapshot(
    access: ResolvedWorkspaceAccess,
    *,
    period_start: date | None,
    period_end: date | None,
    retailer_filter: str,
    market_filter: str,
    provider_uuid: str | None,
    include_costs: bool,
    photos: list[dict[str, Any]],
) -> tuple[date, date, dict[str, Any]]:
    report = build_weekly_buyer_store_report(
        access,
        period_start=period_start,
        period_end=period_end,
        retailer_filter=retailer_filter or None,
        market_filter=market_filter or None,
        provider_uuid=provider_uuid or None,
    )
    eff_start = date.fromisoformat(report["period_start"])
    eff_end = date.fromisoformat(report["period_end"])
    rows = report["rows"]

    pos_data = build_retailer_pos_measurement(
        access, period_start=eff_start, period_end=eff_end
    )

    store_keys_in_report = {r["store_key"] for r in rows}
    # When the deck is scoped (retailer / market / provider filters) and that
    # scope yields zero stores, never fall through to tenant-wide POS lift.
    scoped = bool(
        (retailer_filter or "").strip()
        or (market_filter or "").strip()
        or (provider_uuid or "").strip()
    )

    # Aggregate sampling lift strictly from eligible matched store-weeks in scope.
    total_lift = Decimal("0.00")
    total_baseline = Decimal("0.00")
    has_lift = False
    has_baseline = False
    matched_sku_weeks = 0
    eligible_sku_weeks = 0
    # Scoped + empty report → skip POS entirely (outer guard). Otherwise only
    # aggregate store-weeks whose store_key is in the (filtered) report.
    if pos_data["available"] and (store_keys_in_report or not scoped):
        for sw in pos_data["store_weeks"]:
            if store_keys_in_report and sw["store_key"] not in store_keys_in_report:
                continue
            cells = sw.get("sku_cells") or []
            eligible_sku_weeks += len(cells)
            for cell in cells:
                if cell.get("status") in ("matched", "explicit_zero"):
                    matched_sku_weeks += 1
                if cell.get("incremental_lift_units") is not None:
                    total_lift += Decimal(str(cell["incremental_lift_units"]))
                    has_lift = True
                if cell.get("baseline_units") is not None:
                    total_baseline += Decimal(str(cell["baseline_units"]))
                    has_baseline = True

    sampling_lift_pct: float | None = None
    if has_lift and has_baseline and total_baseline > Decimal("0.00"):
        pct = ((total_lift / total_baseline) * Decimal("100")).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
        sampling_lift_pct = float(pct)

    total_visits = int(report["total_visits"])
    stores_activated = sum(1 for r in rows if int(r["visit_count"]) > 0)
    total_samples = sum(int(r["samples_distributed"] or 0) for r in rows)
    total_rep_units = sum(int(r["rep_observed_units"] or 0) for r in rows)
    rated_units, rate_base = int(report["rated_units"]), int(report["rate_base"])

    adj_values = [
        int(r["adjusted_register_units"])
        for r in rows
        if r.get("adjusted_register_units") is not None
    ]
    total_adj_units: int | None = sum(adj_values) if adj_values else None

    supported_cost_dec = Decimal(str(report["total_supported_cost"] or "0.00"))
    cost_per_unit: str | None = None
    cost_per_unit_basis: str | None = None
    cost_per_sample: str | None = None
    if include_costs:
        if total_adj_units is not None and total_adj_units > 0:
            cost_per_unit = _safe_div_money(supported_cost_dec, total_adj_units)
            cost_per_unit_basis = "adjusted_pos"
        elif total_rep_units > 0:
            cost_per_unit = _safe_div_money(supported_cost_dec, total_rep_units)
            cost_per_unit_basis = "rep_observed"
        if total_samples > 0:
            cost_per_sample = _safe_div_money(supported_cost_dec, total_samples)

    # Retailer banner rollup (buyer-safe, zero agency/internal info)
    retailer_map: dict[str, dict[str, Any]] = {}
    for r in rows:
        banner = (r.get("retailer_banner") or r.get("store_label") or "Retailer").strip()
        bucket = retailer_map.setdefault(
            chain_key(banner) or banner.casefold(),
            {
                "retailerBanner": banner,
                "storesCount": 0,
                "visits": 0,
                "samplesDistributed": 0,
                "repObservedUnits": 0,
                "adjustedRegisterUnits": 0,
                "hasPos": False,
                "supportedCost": Decimal("0.00"),
            },
        )
        bucket["storesCount"] += 1
        bucket["visits"] += int(r["visit_count"] or 0)
        bucket["samplesDistributed"] += int(r["samples_distributed"] or 0)
        bucket["repObservedUnits"] += int(r["rep_observed_units"] or 0)
        if r.get("adjusted_register_units") is not None:
            bucket["adjustedRegisterUnits"] += int(r["adjusted_register_units"])
            bucket["hasPos"] = True
        bucket["supportedCost"] += Decimal(str(r.get("supported_brand_cost") or "0.00"))

    retailer_breakdown: list[dict[str, Any]] = []
    for b in sorted(
        retailer_map.values(),
        key=lambda x: (-x["visits"], -x["repObservedUnits"], x["retailerBanner"].lower()),
    ):
        adj_u = b["adjustedRegisterUnits"] if b["hasPos"] else None
        entry: dict[str, Any] = {
            "retailerBanner": b["retailerBanner"],
            "storesCount": b["storesCount"],
            "visits": b["visits"],
            "samplesDistributed": b["samplesDistributed"],
            "repObservedUnits": b["repObservedUnits"],
            "adjustedRegisterUnits": adj_u,
        }
        if include_costs:
            denom = adj_u if (adj_u is not None and adj_u > 0) else b["repObservedUnits"]
            entry["supportedCost"] = str(quantize_money(b["supportedCost"]))
            entry["costPerUnitSold"] = _safe_div_money(b["supportedCost"], denom)
        retailer_breakdown.append(entry)

    # Top store wins — ranked by POS/observed unit performance then visits
    ranked_stores = sorted(
        rows,
        key=lambda r: (
            -(
                int(r["adjusted_register_units"])
                if r.get("adjusted_register_units") is not None
                else int(r.get("rep_observed_units") or 0)
            ),
            -int(r.get("samples_distributed") or 0),
            -int(r.get("visit_count") or 0),
            (r.get("store_label") or "").lower(),
        ),
    )[:MAX_TOP_STORE_WINS]

    top_store_wins: list[dict[str, Any]] = []
    for r in ranked_stores:
        adj_u = r.get("adjusted_register_units")
        rep_u = int(r.get("rep_observed_units") or 0)
        win: dict[str, Any] = {
            "storeLabel": r["store_label"],
            "retailerBanner": r["retailer_banner"],
            "market": r.get("market") or "",
            "visits": int(r["visit_count"] or 0),
            "samplesDistributed": int(r["samples_distributed"] or 0),
            "repObservedUnits": rep_u,
            "adjustedRegisterUnits": int(adj_u) if adj_u is not None else None,
            "posCoverageLabel": r.get("pos_coverage_label") or "",
            "highlight": r.get("recommendation_summary"),
        }
        if include_costs:
            row_cost = Decimal(str(r.get("supported_brand_cost") or "0.00"))
            denom = int(adj_u) if (adj_u is not None and int(adj_u) > 0) else rep_u
            win["supportedCost"] = str(quantize_money(row_cost))
            win["costPerUnitSold"] = _safe_div_money(row_cost, denom)
        top_store_wins.append(win)

    if not pos_data["available"]:
        pos_cov_label = "POS feed not connected"
    elif scoped and not store_keys_in_report:
        pos_cov_label = "No stores in this deck's filter scope"
    elif eligible_sku_weeks > 0:
        cov_ratio = matched_sku_weeks / eligible_sku_weeks
        pos_cov_label = (
            f"{int(round(cov_ratio * 100))}% store-SKU-week POS coverage "
            f"({matched_sku_weeks}/{eligible_sku_weeks} matched in scope)"
        )
    else:
        cov = pos_data.get("coverage") or {}
        cov_ratio = cov.get("coverage_ratio")
        pos_cov_label = (
            f"{cov.get('matched_store_sku_weeks', 0)}/"
            f"{cov.get('eligible_store_sku_weeks', 0)} matched"
        )
        if cov_ratio is not None:
            pct_cov = int(round(float(cov_ratio) * 100))
            pos_cov_label = f"{pct_cov}% store-SKU-week POS coverage"

    units_per_demo: float | None = (
        float(
            (Decimal(total_rep_units) / Decimal(total_visits)).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        )
        if total_visits > 0
        else None
    )
    conversion_pct: float | None = (
        float(
            min(
                Decimal("100.0"),
                ((Decimal(rated_units) / Decimal(rate_base)) * Decimal("100")).quantize(
                    Decimal("0.1"), rounding=ROUND_HALF_UP
                ),
            )
        )
        if rate_base > 0 and rated_units > 0
        else None
    )

    kpis: dict[str, Any] = {
        "totalVisits": total_visits,
        "storesActivated": stores_activated,
        "totalSamplesDistributed": total_samples,
        "repObservedUnits": total_rep_units,
        "unitsPerDemo": units_per_demo,
        "conversionPct": conversion_pct,
        # What the rate divides by; a deck saved before this has no such key.
        "conversionBase": rate_base if conversion_pct is not None else None,
        "adjustedRegisterUnits": total_adj_units,
        "incrementalLiftUnits": (
            str(quantize_money(total_lift)) if has_lift else None
        ),
        "samplingLiftPct": sampling_lift_pct,
        "posAvailable": bool(pos_data["available"]),
        "posCoverageLabel": pos_cov_label,
        "includeCosts": include_costs,
    }
    if include_costs:
        kpis["totalSupportedCost"] = str(quantize_money(supported_cost_dec))
        kpis["costPerUnitSold"] = cost_per_unit
        kpis["costPerUnitBasis"] = cost_per_unit_basis
        kpis["costPerSample"] = cost_per_sample

    # QBR / Line-Review enrichments: state footprint, 2–4w post-demo POS halo,
    # OSA / shelf compliance, and PII-scrubbed shopper voice.
    scoped_visits = scoped_canonical_visits(
        access.tenant,
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=retailer_filter,
        market_filter=market_filter,
        provider_uuid=provider_uuid,
        every_recap=access.sees_every_recap,
    )
    adj_by_store = {
        r["store_key"]: int(r["adjusted_register_units"])
        for r in rows
        if r.get("adjusted_register_units") is not None
    }
    footprint = build_pitch_footprint(scoped_visits, adj_units_by_store=adj_by_store)

    # Native Spark recaps fallback: Ignite-managed brands log activations via
    # CustomRecap / Recap rather than multi-provider CanonicalVisit CSV imports.
    # Hydrate KPIs, store wins, banner breakdown, and footprint directly from
    # approved recaps when CanonicalVisit has 0 rows in scope.
    if total_visits == 0 and not provider_uuid:
        native = build_native_recap_buyer_rollup(
            access.tenant.id,
            period_start=eff_start,
            period_end=eff_end,
            retailer_filter=retailer_filter,
            market_filter=market_filter,
            max_top_stores=MAX_TOP_STORE_WINS,
        )
        if native["totalVisits"] > 0:
            kpis["totalVisits"] = native["totalVisits"]
            kpis["storesActivated"] = native["storesActivated"]
            kpis["totalSamplesDistributed"] = native["totalSamplesDistributed"]
            kpis["repObservedUnits"] = native["repObservedUnits"]
            kpis["unitsPerDemo"] = native["unitsPerDemo"]
            kpis["conversionPct"] = native["conversionPct"]
            kpis["conversionBase"] = native["conversionBase"]
            retailer_breakdown = native["retailerBreakdown"]
            top_store_wins = native["topStoreWins"]
            footprint = native["footprint"]

    pos_halo = build_pitch_pos_halo(
        access.tenant,
        visits=scoped_visits,
        period_start=eff_start,
        period_end=eff_end,
        scoped=scoped,
    )
    shelf_compliance = build_pitch_shelf_compliance(
        access.tenant.id,
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=retailer_filter,
        market_filter=market_filter,
    )
    shopper_voice = build_pitch_shopper_voice(
        access.tenant.id,
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=retailer_filter,
        market_filter=market_filter,
    )
    winning_skus = build_pitch_winning_skus(
        access.tenant.id,
        access.tenant.name or "",
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=retailer_filter,
        market_filter=market_filter,
    )
    merchandising_lift = build_pitch_merchandising_lift(
        access.tenant.id,
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=retailer_filter,
        market_filter=market_filter,
    )

    snapshot = {
        "brand": _tenant_brand_snapshot(access.tenant),
        "periodStart": eff_start.isoformat(),
        "periodEnd": eff_end.isoformat(),
        "retailerFilter": retailer_filter,
        "marketFilter": market_filter,
        "providerUuid": (provider_uuid or "").strip(),
        "kpis": kpis,
        "winningSkus": winning_skus,
        "retailerBreakdown": retailer_breakdown,
        "topStoreWins": top_store_wins,
        "footprint": footprint,
        "posHalo": pos_halo,
        "shelfCompliance": shelf_compliance,
        "merchandisingLift": merchandising_lift,
        "shopperVoice": shopper_voice,
        "photos": photos,
    }
    return eff_start, eff_end, snapshot


@transaction.atomic
def create_buyer_pitch_deck(
    access: ResolvedWorkspaceAccess,
    *,
    title: str,
    subtitle: str = "",
    buyer_name: str = "",
    intro_note: str = "",
    period_start: date | None = None,
    period_end: date | None = None,
    retailer_filter: str = "",
    market_filter: str = "",
    provider_uuid: str | None = None,
    include_costs: bool = False,
    passcode: str | None = None,
    expires_in_days: int | None = None,
    pinned_photo_ids: list[str | int] | None = None,
    slide_config: dict[str, Any] | None = None,
    deck_type: str = "qbr",
) -> BuyerPitchDeck:
    """Create a snapshot-backed, revocable BuyerPitchDeck for the caller's tenant."""
    if not access.can_view_brand_consolidated or not access.can_edit_brand_ops:
        raise PermissionError(
            "Only brand administrators or reviewers can create Buyer Pitch Decks."
        )

    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("Pitch deck title is required.")

    clean_subtitle = (subtitle or "").strip()[:280]
    clean_buyer = (buyer_name or "").strip()[:140]
    clean_intro = (intro_note or "").strip()[:1500]
    clean_retailer = (retailer_filter or "").strip()[:120]
    clean_market = (market_filter or "").strip()[:120]
    clean_provider = (provider_uuid or "").strip() or None

    pass_hash = hash_passcode(passcode) if passcode and passcode.strip() else ""

    expires_at = None
    if expires_in_days is not None:
        days = int(expires_in_days)
        if days < 1 or days > MAX_EXPIRY_DAYS:
            raise ValueError(
                f"expires_in_days must be between 1 and {MAX_EXPIRY_DAYS}."
            )
        expires_at = timezone.now() + timedelta(days=days)

    validated_photo_ids, photos = resolve_deck_photos(
        access.tenant.id,
        requested_photo_ids=pinned_photo_ids,
        retailer_filter=clean_retailer,
        market_filter=clean_market,
        period_start=period_start,
        period_end=period_end,
    )
    # When using default pinned photos for a retailer/market-scoped QBR deck,
    # float matching retailer/market photos to the front so the buyer sees
    # their own doors first.
    if pinned_photo_ids is None and photos and (clean_retailer or clean_market):
        rf_low = clean_retailer.lower()
        mf_low = clean_market.lower()

        def _photo_scope_rank(p: dict[str, Any]) -> int:
            ret_match = bool(
                rf_low
                and (
                    rf_low in str(p.get("retailer") or "").lower()
                    or rf_low in str(p.get("store") or "").lower()
                )
            )
            mkt_match = bool(
                mf_low
                and (
                    mf_low in str(p.get("market") or "").lower()
                    or mf_low in str(p.get("state") or "").lower()
                )
            )
            if ret_match and mkt_match:
                return 0
            if ret_match:
                return 1
            if mkt_match:
                return 2
            return 3

        paired = sorted(
            zip(validated_photo_ids, photos),
            key=lambda pair: _photo_scope_rank(pair[1]),
        )
        validated_photo_ids = [pid for pid, _ in paired]
        photos = [p for _, p in paired]

    # Whoever makes it, the deck opens on a public link: it counts and names
    # only what the brand's own people may open.
    eff_start, eff_end, snapshot = _build_deck_snapshot(
        replace(access, for_brand_readers=True),
        period_start=period_start,
        period_end=period_end,
        retailer_filter=clean_retailer,
        market_filter=clean_market,
        provider_uuid=clean_provider,
        include_costs=bool(include_costs),
        photos=photos,
    )

    # Sell-story captions from existing photo scores + mentions + shelf
    # (no new vision). Staff intro_note wins; otherwise we draft a leave-behind.
    enriched_photos, sell_story, sell_source = enrich_deck_photos(
        access.tenant.id,
        list(snapshot.get("photos") or []),
        brand_name=(snapshot.get("brand") or {}).get("name") or access.tenant.name,
        kpis=snapshot.get("kpis") or {},
        period_start=eff_start.isoformat(),
        period_end=eff_end.isoformat(),
        intro_note=clean_intro,
    )
    snapshot["photos"] = enriched_photos
    snapshot["sellStory"] = sell_story
    snapshot["sellStorySource"] = sell_source
    clean_slide_cfg = sanitize_slide_config(slide_config)
    clean_deck_type = (
        deck_type.strip().lower()
        if isinstance(deck_type, str) and deck_type.strip().lower() in VALID_DECK_TYPES
        else "qbr"
    )
    if clean_slide_cfg["skuFilter"] and snapshot.get("winningSkus"):
        want_low = {s.casefold() for s in clean_slide_cfg["skuFilter"]}
        filtered_skus = [
            sku
            for sku in snapshot["winningSkus"]
            if any(
                w in str(sku.get("name") or sku.get("productName") or "").casefold()
                for w in want_low
            )
        ]
        if filtered_skus:
            snapshot["winningSkus"] = filtered_skus
    snapshot["slideConfig"] = clean_slide_cfg
    snapshot["deckType"] = clean_deck_type
    if not clean_intro and sell_story:
        clean_intro = sell_story[:1500]

    deck = BuyerPitchDeck.objects.create(
        tenant=access.tenant,
        token=_mint_deck_token(),
        title=clean_title[:180],
        subtitle=clean_subtitle,
        buyer_name=clean_buyer,
        intro_note=clean_intro,
        period_start=eff_start,
        period_end=eff_end,
        retailer_filter=clean_retailer,
        market_filter=clean_market,
        include_costs=bool(include_costs),
        passcode_hash=pass_hash,
        expires_at=expires_at,
        pinned_photo_ids=validated_photo_ids,
        snapshot_payload=snapshot,
        created_by=access.user,
    )

    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="buyer_pitch_deck",
        action="pitch_deck_created",
        target_type="BuyerPitchDeck",
        target_id=str(deck.uuid),
        summary=(
            f"Created Buyer Pitch Deck '{deck.title}'"
            + (f" for {deck.buyer_name}" if deck.buyer_name else "")
            + f" ({len(validated_photo_ids)} photos, costs={'on' if deck.include_costs else 'off'})."
        ),
    )
    return deck


def list_buyer_pitch_decks(access: ResolvedWorkspaceAccess) -> list[BuyerPitchDeck]:
    if not access.can_view_brand_consolidated:
        raise PermissionError(
            "Outside providers cannot list brand Buyer Pitch Decks."
        )
    return list(
        BuyerPitchDeck.objects.select_related("created_by")
        .filter(tenant=access.tenant)
        .order_by("-created_at", "-id")[:50]
    )


@transaction.atomic
def revoke_buyer_pitch_deck(
    access: ResolvedWorkspaceAccess,
    *,
    deck_uuid: str,
) -> BuyerPitchDeck:
    if not access.can_view_brand_consolidated or not access.can_edit_brand_ops:
        raise PermissionError(
            "Only brand administrators or reviewers can revoke Buyer Pitch Decks."
        )
    deck = (
        BuyerPitchDeck.objects.filter(
            tenant=access.tenant, uuid=(deck_uuid or "").strip()
        ).first()
    )
    if deck is None:
        raise ValueError("Buyer pitch deck not found.")
    if deck.revoked_at is None:
        deck.revoked_at = timezone.now()
        deck.revoked_by = access.user
        deck.save(update_fields=["revoked_at", "revoked_by", "updated_at"])
        log_workspace_audit(
            tenant=access.tenant,
            actor=access.user,
            category="buyer_pitch_deck",
            action="pitch_deck_revoked",
            target_type="BuyerPitchDeck",
            target_id=str(deck.uuid),
            summary=f"Revoked Buyer Pitch Deck '{deck.title}'.",
        )
    return deck


def _fresh_deck_photos(deck: BuyerPitchDeck) -> list[dict[str, Any]]:
    """Remint interactive media URLs from durable photo ids on every public
    read. Snapshot photo URLs are never trusted for serving — they may hold
    expired PRIVATE_MEDIA interactive tokens."""
    ids = list(deck.pinned_photo_ids or [])
    if not ids:
        return []
    try:
        _validated, photos = resolve_deck_photos(
            deck.tenant_id,
            requested_photo_ids=ids,
            skip_missing=True,
        )
        return photos
    except (PermissionError, ValueError):
        # Fall back to non-URL snapshot metadata only if remint fails hard.
        return [
            {k: v for k, v in dict(p).items() if k != "url"}
            for p in ((deck.snapshot_payload or {}).get("photos") or [])
        ]


def _sanitize_public_deck_payload(deck: BuyerPitchDeck) -> dict[str, Any]:
    """Serialize a read-only, buyer-safe payload strictly from this deck's
    snapshot. Double-strips cost fields when ``deck.include_costs`` is False.
    Photo URLs are reminted from ``pinned_photo_ids`` on every read."""
    snap = dict(deck.snapshot_payload or {})
    kpis = dict(snap.get("kpis") or {})
    retailer_breakdown = [dict(r) for r in (snap.get("retailerBreakdown") or [])]
    top_store_wins = [dict(s) for s in (snap.get("topStoreWins") or [])]
    photos = overlay_snapshot_captions(
        _fresh_deck_photos(deck),
        snap.get("photos") or [],
    )

    if not deck.include_costs:
        for cost_key in (
            "totalSupportedCost",
            "costPerUnitSold",
            "costPerUnitBasis",
            "costPerSample",
        ):
            kpis.pop(cost_key, None)
        kpis["includeCosts"] = False
        for r in retailer_breakdown:
            r.pop("supportedCost", None)
            r.pop("costPerUnitSold", None)
        for s in top_store_wins:
            s.pop("supportedCost", None)
            s.pop("costPerUnitSold", None)

    brand = dict(snap.get("brand") or {})
    brand.setdefault("name", deck.tenant.name)
    for key in ("pitchCoverImageUrl", "shelfConceptImageUrl"):
        if brand.get(key):
            brand[key] = healed_link(brand[key], BRAND_PICTURE_FOLDERS)
    try:
        from tenants.brand_kit_studio import (
            extract_pitch_cover_from_tenant,
            extract_shelf_concept_from_tenant,
        )

        pitch_cover_url, pitch_cover_note = extract_pitch_cover_from_tenant(deck.tenant)
        if pitch_cover_url:
            brand["pitchCoverImageUrl"] = pitch_cover_url
            if pitch_cover_note:
                brand["pitchCoverNote"] = pitch_cover_note
        shelf_url, shelf_note, shelf_fmt = extract_shelf_concept_from_tenant(
            deck.tenant
        )
        if shelf_url:
            brand["shelfConceptImageUrl"] = shelf_url
            if shelf_note:
                brand["shelfConceptNote"] = shelf_note
            if shelf_fmt:
                brand["shelfConceptFormat"] = shelf_fmt
    except Exception:  # noqa: BLE001 — optional visual cover
        logger.debug("pitch cover sanitize lookup skipped deck=%s", deck.pk, exc_info=True)
    sell_story = (snap.get("sellStory") or "").strip() or (deck.intro_note or "")
    footprint = snap.get("footprint")
    if not isinstance(footprint, dict):
        footprint = synthesize_fallback_footprint(top_store_wins)
    pos_halo = snap.get("posHalo")
    if not isinstance(pos_halo, dict):
        pos_halo = {
            "available": False,
            "note": "Connect retailer POS feeds spanning demo and post-demo weeks to measure 2–4 week velocity halo.",
            "baselineAvgUnits": None,
            "demoWeekLiftPct": None,
            "postDemoHaloPct": None,
            "matchedStores": 0,
            "weeks": [],
        }
    shelf_compliance = snap.get("shelfCompliance")
    if not isinstance(shelf_compliance, dict):
        shelf_compliance = {
            "available": False,
            "auditedVisits": 0,
            "unreadVisits": 0,
            "onShelfCount": 0,
            "notFoundCount": 0,
            "unclearCount": 0,
            "osaRatePct": None,
            "priceTagVisibleCount": 0,
            "priceTagRatePct": None,
            "avgFacings": None,
            "medianPrice": None,
            "oosGapsFlagged": 0,
            "scopedToFilter": False,
        }
    shopper_voice = snap.get("shopperVoice")
    if not isinstance(shopper_voice, dict):
        shopper_voice = {
            "available": False,
            "source": "none",
            "commentCount": 0,
            "recapCount": 0,
            "highlights": [],
            "themes": [],
            "quotes": [],
        }
    shopper_voice, winning_skus = without_outdated_quotes(
        deck.tenant_id,
        shopper_voice,
        [dict(s) for s in (snap.get("winningSkus") or []) if isinstance(s, dict)],
        deck.period_start,
        deck.period_end,
    )
    merchandising_lift = refresh_pitch_merchandising_lift(
        deck,
        snapshot_lift=snap.get("merchandisingLift"),
    )

    return {
        "title": deck.title,
        "subtitle": deck.subtitle,
        "buyerName": deck.buyer_name,
        "introNote": deck.intro_note or sell_story,
        "sellStory": sell_story,
        "sellStorySource": snap.get("sellStorySource") or "",
        "deckType": snap.get("deckType") or "qbr",
        "slideConfig": sanitize_slide_config(snap.get("slideConfig")),
        "periodStart": deck.period_start.isoformat(),
        "periodEnd": deck.period_end.isoformat(),
        "retailerFilter": deck.retailer_filter,
        "marketFilter": deck.market_filter,
        "providerUuid": snap.get("providerUuid") or "",
        "includeCosts": deck.include_costs,
        "requiresPasscode": deck.has_passcode,
        "expiresAt": deck.expires_at.isoformat() if deck.expires_at else None,
        "createdAt": deck.created_at.isoformat(),
        "brand": brand,
        "kpis": kpis,
        "winningSkus": [
            {**s, "imageUrl": healed_link(s.get("imageUrl"), BRAND_PICTURE_FOLDERS)}
            for s in winning_skus
        ],
        "retailerBreakdown": retailer_breakdown,
        "topStoreWins": top_store_wins,
        "footprint": footprint,
        "posHalo": pos_halo,
        "shelfCompliance": shelf_compliance,
        "merchandisingLift": merchandising_lift,
        "shopperVoice": shopper_voice,
        "photos": photos,
    }


@transaction.atomic
def create_post_wave_followup_deck(
    access: ResolvedWorkspaceAccess,
    *,
    request_id: int | None = None,
    retailer_filter: str = "",
    market_filter: str = "",
    buyer_name: str = "",
    include_costs: bool = False,
    slide_config: dict[str, Any] | None = None,
) -> BuyerPitchDeck:
    """1-click Post-Wave Follow-Up Deck built from a completed request or retailer wave."""
    from events.models import Event, Request

    eff_retailer = (retailer_filter or "").strip()
    eff_market = (market_filter or "").strip()
    p_start: date | None = None
    p_end: date | None = None
    wave_label = ""

    if request_id is not None:
        req = (
            Request.objects.select_related("retailer", "state")
            .filter(tenant=access.tenant, id=request_id, deleted_at__isnull=True)
            .first()
        )
        if req is None:
            raise ValueError("Request not found in this workspace.")
        wave_label = (req.name or "").strip()
        if not eff_retailer:
            eff_retailer = (
                getattr(getattr(req, "retailer", None), "name", None)
                or getattr(req, "retailer_name", None)
                or ""
            ).strip()
        if not eff_market and getattr(getattr(req, "state", None), "code", None):
            eff_market = str(req.state.code).strip().upper()
        ev_dates = [
            d.date() if hasattr(d, "date") else d
            for d in Event.objects.filter(request=req).values_list("date", flat=True)
            if d is not None
        ]
        if ev_dates:
            p_start = min(ev_dates)
            p_end = max(ev_dates)
        elif req.date:
            req_d = req.date.date() if hasattr(req.date, "date") else req.date
            p_start = req_d
            p_end = req_d

    if p_start is None or p_end is None:
        today = timezone.localdate()
        p_end = today
        p_start = today - timedelta(days=59)

    brand_name = (access.tenant.name or "Brand").strip()
    scope_part = eff_retailer or wave_label or "Retail Wave"
    title = f"{brand_name} × {scope_part} — Post-Wave Results & Rebook Proposal"
    subtitle = (
        f"In-store demo recap, shelf compliance, and shopper proof ({p_start.isoformat()} – {p_end.isoformat()})"
    )
    return create_buyer_pitch_deck(
        access,
        title=title[:180],
        subtitle=subtitle[:280],
        buyer_name=buyer_name or "",
        period_start=p_start,
        period_end=p_end,
        retailer_filter=eff_retailer,
        market_filter=eff_market,
        include_costs=bool(include_costs),
        slide_config=slide_config,
        deck_type="post_wave_followup",
    )


def resolve_public_pitch_deck(
    token: str,
) -> tuple[BuyerPitchDeck | None, str | None, int]:
    """Resolve a public pitch deck token and enforce revocation + expiry."""
    clean_token = (token or "").strip()
    if not clean_token:
        return None, "not_found", 404
    deck = (
        BuyerPitchDeck.objects.select_related("tenant")
        .filter(token=clean_token)
        .first()
    )
    if deck is None:
        return None, "not_found", 404
    if deck.revoked_at is not None:
        return None, "revoked", 403
    if deck.expires_at is not None and deck.expires_at <= timezone.now():
        return None, "expired", 410
    return deck, None, 200


PITCH_DECK_OPEN_ALERT_TTL_SECONDS = 4 * 3600


def _notify_pitch_deck_opened(deck: BuyerPitchDeck, *, new_view_count: int) -> int:
    """Emit a throttled in-app inbox notification when a shared Buyer Proof Pack is opened.

    Throttled to at most one notification per deck every 4 hours so repeated page
    reloads by a buyer do not flood the creator or client team's inbox.
    Returns the number of PushNotification rows created.
    """
    if not deck.pk:
        return 0
    try:
        from django.core.cache import cache

        cache_key = f"pitch_deck:open_alert:{deck.pk}"
        if not cache.add(cache_key, 1, timeout=PITCH_DECK_OPEN_ALERT_TTL_SECONDS):
            return 0
    except Exception:  # noqa: BLE001
        pass

    from django.db.models import Q

    from ambassadors.models import PushNotification
    from events.distributor_scope import hears_about_brand
    from pilot.models import WorkspaceMembership
    from tenants.models import TenantedUser, User

    recipient_ids: set[int] = set()
    blocked_ws_ids: set[int] = set()
    active_brand_ws_set: set[int] = set()

    if deck.tenant_id:
        ws_ids = WorkspaceMembership.objects.filter(
            hears_about_brand(),
            tenant_id=deck.tenant_id,
            status=WorkspaceMembership.STATUS_ACTIVE,
            provider__isnull=True,
            workspace_role__in=list(WorkspaceMembership.BRAND_ROLES),
            user__is_active=True,
            user__role__slug__in=("client", "spark-admin"),
        ).values_list("user_id", flat=True)[:25]
        active_brand_ws_set = {int(uid) for uid in ws_ids if isinstance(uid, int)}

        provider_ws_ids = {
            int(uid)
            for uid in WorkspaceMembership.objects.filter(
                tenant_id=deck.tenant_id,
            )
            .filter(
                Q(workspace_role__in=list(WorkspaceMembership.PROVIDER_ROLES))
                | Q(provider__isnull=False)
            )
            .values_list("user_id", flat=True)
            if isinstance(uid, int)
        }
        revoked_ws_ids = {
            int(uid)
            for uid in WorkspaceMembership.objects.filter(
                tenant_id=deck.tenant_id,
                status=WorkspaceMembership.STATUS_REVOKED,
            ).values_list("user_id", flat=True)
            if isinstance(uid, int)
        } - active_brand_ws_set
        blocked_ws_ids = provider_ws_ids | revoked_ws_ids

        member_ids = TenantedUser.objects.filter(
            hears_about_brand(),
            tenant_id=deck.tenant_id,
            is_active=True,
            user__is_active=True,
            user__role__slug__in=("client", "spark-admin"),
        ).values_list("user_id", flat=True)[:25]
        recipient_ids.update(
            int(uid)
            for uid in member_ids
            if isinstance(uid, int) and int(uid) not in blocked_ws_ids
        )
        recipient_ids.update(active_brand_ws_set - provider_ws_ids)

    if deck.created_by_id and int(deck.created_by_id) not in blocked_ws_ids:
        if (
            User.objects.filter(pk=deck.created_by_id, is_active=True)
            .filter(
                hears_about_brand(deck, user="pk"),
                Q(role__slug__in=("client", "spark-admin"))
                | Q(is_staff=True)
                | Q(is_superuser=True)
            )
            .exclude(role__slug="ambassador")
            .exists()
        ):
            recipient_ids.add(int(deck.created_by_id))

    if not recipient_ids:
        return 0

    who = (
        (deck.buyer_name or "").strip()
        or (deck.retailer_filter or "").strip()
        or "A retail buyer"
    )
    clean_title = (deck.title or "Buyer Proof Pack").strip()[:120]
    plural = "" if new_view_count == 1 else "s"
    title = f"Buyer Proof Pack opened: {clean_title}"[:255]
    body = f"{who} viewed your shared Proof Pack ({new_view_count} total view{plural})."
    payload = {
        "screen": "reports",
        "deckUuid": str(deck.uuid),
        "retailer": (deck.retailer_filter or "").strip(),
        "tenantId": str(getattr(deck, "tenant_id", "")),
    }
    rows = [
        PushNotification(
            user_id=uid,
            kind="buyer_deck_opened",
            title=title,
            body=body,
            data=payload,
        )
        for uid in sorted(recipient_ids)
    ]
    PushNotification.objects.bulk_create(rows)
    return len(rows)


def record_pitch_deck_view(deck: BuyerPitchDeck) -> None:
    now = timezone.now()
    BuyerPitchDeck.objects.filter(pk=deck.pk).update(
        view_count=F("view_count") + 1,
        last_viewed_at=now,
    )
    try:
        fresh_views = (
            BuyerPitchDeck.objects.filter(pk=deck.pk)
            .values_list("view_count", flat=True)
            .first()
        )
        _notify_pitch_deck_opened(
            deck,
            new_view_count=int(fresh_views or ((deck.view_count or 0) + 1)),
        )
    except Exception:  # noqa: BLE001
        logger.debug("pitch deck open notification skipped deck=%s", deck.pk, exc_info=True)


def locked_pitch_deck_preview(deck: BuyerPitchDeck) -> dict[str, Any]:
    """Minimal metadata for passcode-locked screen — reveals zero KPIs, stores,
    costs, or photos until unlocked."""
    snap_brand = (deck.snapshot_payload or {}).get("brand") or {}
    return {
        "title": deck.title,
        "subtitle": deck.subtitle,
        "buyerName": deck.buyer_name,
        "brandName": snap_brand.get("name") or deck.tenant.name,
        "requiresPasscode": True,
        "expiresAt": deck.expires_at.isoformat() if deck.expires_at else None,
    }


def unlocked_pitch_deck_payload(
    deck: BuyerPitchDeck, *, record_view: bool = True
) -> dict[str, Any]:
    if record_view:
        record_pitch_deck_view(deck)
    return _sanitize_public_deck_payload(deck)


def _empty_merchandising_lift() -> dict[str, Any]:
    return {
        "available": False,
        "auditedVisits": 0,
        "aisleAvgUnits": None,
        "secondaryDisplayMultiplier": None,
        "placements": [],
        "promoTag": None,
        "priceElasticity": None,
        "beforeAfterPairs": [],
    }


def build_pitch_merchandising_lift(
    tenant_id: int,
    *,
    period_start: date,
    period_end: date,
    retailer_filter: str = "",
    market_filter: str = "",
) -> dict[str, Any]:
    """Compute Cooler/Endcap vs. Main Aisle lift, Promo-Tag conversion lift,
    and Repeat-Visit Before/After Shelf Facings photo pairs for Buyer Decks."""
    if not tenant_id:
        return _empty_merchandising_lift()
    try:
        from recaps.program_dashboard_insights import compute_program_dashboard_insights

        clean_ret = (retailer_filter or "").strip()
        clean_mkt = (market_filter or "").strip()
        states = [clean_mkt.upper()] if len(clean_mkt) == 2 and clean_mkt.isalpha() else None
        chains = [clean_ret] if clean_ret else None
        insights = compute_program_dashboard_insights(
            int(tenant_id),
            period_start,
            period_end,
            states=states,
            chains=chains,
        )
    except Exception:  # noqa: BLE001
        logger.debug("pitch merchandising lift build skipped tenant=%s", tenant_id, exc_info=True)
        return _empty_merchandising_lift()

    spl = insights.get("shelf_placement_lift") or {}
    pe = insights.get("price_elasticity") or {}
    raw_pairs = insights.get("shelf_before_after") or []

    placements_out = [
        {
            "level": str(p.get("level") or ""),
            "label": str(p.get("label") or ""),
            "visits": int(p.get("visits") or 0),
            "unitsSold": int(p.get("units_sold") or 0),
            "avgUnitsPerDemo": p.get("avg_units_per_demo"),
            "conversionPct": p.get("conversion_pct"),
            "liftVsAislePct": p.get("lift_vs_aisle_pct"),
        }
        for p in (spl.get("placements") or [])
        if isinstance(p, dict) and int(p.get("visits") or 0) > 0
    ]

    promo_raw = spl.get("promo_tag")
    promo_out = None
    if isinstance(promo_raw, dict) and (
        int(promo_raw.get("promo_visits") or 0) > 0
        or int(promo_raw.get("regular_visits") or 0) > 0
    ):
        promo_out = {
            "promoVisits": int(promo_raw.get("promo_visits") or 0),
            "promoAvgUnits": promo_raw.get("promo_avg_units"),
            "promoConversionPct": promo_raw.get("promo_conversion_pct"),
            "regularVisits": int(promo_raw.get("regular_visits") or 0),
            "regularAvgUnits": promo_raw.get("regular_avg_units"),
            "regularConversionPct": promo_raw.get("regular_conversion_pct"),
            "unitsMultiplier": promo_raw.get("units_multiplier"),
            "conversionDeltaPts": promo_raw.get("conversion_delta_pts"),
        }

    pe_out = None
    pe_tiers = [
        {
            "tierKey": str(t.get("tier_key") or ""),
            "label": str(t.get("label") or ""),
            "visits": int(t.get("visits") or 0),
            "avgPrice": t.get("avg_price"),
            "avgUnitsPerDemo": t.get("avg_units_per_demo"),
            "conversionPct": t.get("conversion_pct"),
            "volumeMultiplier": t.get("volume_multiplier"),
        }
        for t in (pe.get("tiers") or [])
        if isinstance(t, dict) and int(t.get("visits") or 0) > 0
    ]
    if pe_tiers:
        pe_out = {
            "referencePrice": pe.get("reference_price"),
            "optimalTierLabel": pe.get("optimal_tier_label") or "",
            "promoVsPremiumMultiplier": pe.get("promo_vs_premium_multiplier"),
            "tiers": pe_tiers,
        }

    pairs_out = []
    for pair in raw_pairs[:4]:
        if not isinstance(pair, dict):
            continue
        b_url = pair.get("before_photo_url")
        a_url = pair.get("after_photo_url")
        if not b_url and not a_url and pair.get("first_facings") is None and pair.get("latest_facings") is None:
            continue
        pairs_out.append(
            {
                "storeName": str(pair.get("store_name") or ""),
                "chain": str(pair.get("chain") or ""),
                "state": str(pair.get("state") or ""),
                "visitCount": int(pair.get("visit_count") or 0),
                "firstDate": str(pair.get("first_date") or ""),
                "latestDate": str(pair.get("latest_date") or ""),
                "firstFacings": pair.get("first_facings"),
                "latestFacings": pair.get("latest_facings"),
                "facingsDelta": pair.get("facings_delta"),
                "beforePhotoUrl": b_url,
                "afterPhotoUrl": a_url,
                "beforePhotoDate": pair.get("before_photo_date") or pair.get("first_date") or "",
                "afterPhotoDate": pair.get("after_photo_date") or pair.get("latest_date") or "",
            }
        )

    available = bool(placements_out or promo_out or pairs_out)
    return {
        "available": available,
        "auditedVisits": int(spl.get("audited_visits") or 0),
        "aisleAvgUnits": spl.get("aisle_avg_units"),
        "secondaryDisplayMultiplier": spl.get("secondary_display_multiplier"),
        "placements": placements_out,
        "promoTag": promo_out,
        "priceElasticity": pe_out,
        "beforeAfterPairs": pairs_out,
    }


def _photo_link(saved: Any) -> Any:
    """A new link for a recap photo whose link was saved with the deck."""
    return healed_link(saved, RECAP_FILE_FOLDERS)


def refresh_pitch_merchandising_lift(
    deck: BuyerPitchDeck,
    *,
    snapshot_lift: Any = None,
) -> dict[str, Any]:
    """Return fresh merchandising lift + non-expired Before/After photo URLs for
    `/pitch/:token` reads (cached 10m per deck scope + shelf_readings stamp)."""
    from recaps.report_cache import tenant_data_stamp

    scope_digest = hashlib.sha256(
        f"{(deck.retailer_filter or '').strip().lower()}|{(deck.market_filter or '').strip().lower()}".encode(
            "utf-8"
        )
    ).hexdigest()[:16]
    try:
        shelf_stamp = tenant_data_stamp(deck.tenant_id, domain="shelf_readings")
    except Exception:  # noqa: BLE001
        shelf_stamp = ""
    stamp_digest = (
        hashlib.sha256(str(shelf_stamp).encode("utf-8")).hexdigest()[:16]
        if shelf_stamp
        else "0"
    )
    cache_key = (
        f"pitch_merch_lift:v2:{deck.tenant_id}:"
        f"{deck.period_start.isoformat()}:{deck.period_end.isoformat()}:"
        f"{scope_digest}:{stamp_digest}"
    )
    try:
        from django.core.cache import cache

        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
    except Exception:  # noqa: BLE001
        cache = None  # type: ignore[assignment]

    fresh = build_pitch_merchandising_lift(
        deck.tenant_id,
        period_start=deck.period_start,
        period_end=deck.period_end,
        retailer_filter=deck.retailer_filter or "",
        market_filter=deck.market_filter or "",
    )
    if not fresh.get("available") and isinstance(snapshot_lift, dict) and snapshot_lift.get("available"):
        fresh = {
            **snapshot_lift,
            "beforeAfterPairs": [
                {
                    **pair,
                    "beforePhotoUrl": _photo_link(pair.get("beforePhotoUrl")),
                    "afterPhotoUrl": _photo_link(pair.get("afterPhotoUrl")),
                }
                for pair in snapshot_lift.get("beforeAfterPairs") or []
            ],
        }

    try:
        if cache is not None:
            cache.set(cache_key, fresh, timeout=600)
    except Exception:  # noqa: BLE001
        pass
    return fresh


BUYER_INQUIRY_INTENT_LABELS: dict[str, str] = {
    "sample_cases": "Request sample cases",
    "expansion_doors": "Discuss door expansion",
    "buyer_call": "Schedule a buyer call",
    "general": "Follow up on program",
}
BUYER_INQUIRY_STATUSES: tuple[str, ...] = (
    "new",
    "contacted",
    "wave_booked",
    "won",
)
VALID_BUYER_INQUIRY_STATUSES = frozenset(BUYER_INQUIRY_STATUSES)
_SYNTHETIC_SYSTEM_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


def _sync_buyer_inquiry_to_close(
    tenant: Tenant,
    inquiry_payload: dict[str, Any],
    *,
    client: Any = None,
) -> bool:
    """Fail-open Close CRM note helper for retail buyer inquiries.

    Checks whether ``sales_assist.models.CloseLink`` links ``tenant`` to an
    active Close lead and, when Close credentials (or an injected test client)
    are configured, posts a concise note about the inquiry. Never raises or
    blocks inquiry persistence.
    """
    try:
        if not tenant or getattr(tenant, "id", None) is None:
            return False

        from sales_assist.close_client import CloseClient, close_configured
        from sales_assist.models import CloseLink

        if client is None and not close_configured():
            return False

        link = (
            CloseLink.objects.filter(tenant_id=tenant.id, active=True)
            .exclude(close_lead_id="")
            .first()
        )
        if link is None:
            return False

        brand_label = (getattr(tenant, "name", None) or "Brand").strip()
        buyer_name = str(inquiry_payload.get("buyerName") or "").strip() or "Retail Buyer"
        buyer_email = str(inquiry_payload.get("buyerEmail") or "").strip()
        company = str(
            inquiry_payload.get("company") or inquiry_payload.get("retailer") or ""
        ).strip()
        intent_label = str(
            inquiry_payload.get("intentLabel")
            or BUYER_INQUIRY_INTENT_LABELS.get(
                str(inquiry_payload.get("intent") or "general"),
                "Follow up on program",
            )
        ).strip()
        stores_count = str(inquiry_payload.get("storesCount") or "").strip()
        source_kind = str(inquiry_payload.get("sourceKind") or "program").strip()
        deck_title = str(inquiry_payload.get("deckTitle") or "").strip()
        store_name = str(inquiry_payload.get("storeName") or "").strip()
        note_body = str(inquiry_payload.get("note") or "").strip()[:500]

        lines = [
            f"[Spark Buyer Inquiry] {brand_label} — {intent_label}",
            f"Buyer: {buyer_name}" + (f" <{buyer_email}>" if buyer_email else ""),
        ]
        if company:
            lines.append(f"Retailer / Company: {company}")
        if stores_count:
            lines.append(f"Door count: {stores_count}")
        if store_name:
            lines.append(f"Store: {store_name}")
        lines.append(
            f"Source: {source_kind}" + (f" ({deck_title})" if deck_title else "")
        )
        if note_body:
            lines.append(f"Note: {note_body}")

        close = client or CloseClient()
        close.create_note(link.close_lead_id, "\n".join(lines))
        return True
    except Exception:  # noqa: BLE001
        logger.warning(
            "buyer inquiry Close CRM sync failed tenant=%s",
            getattr(tenant, "id", None),
            exc_info=True,
        )
        return False


def record_public_buyer_inquiry(
    *,
    tenant: Tenant,
    source_kind: str,
    token: str,
    name: str,
    email: str,
    company: str = "",
    intent: str = "sample_cases",
    stores_count: str = "",
    note: str = "",
    deck: BuyerPitchDeck | None = None,
    store_key: str = "",
    store_name: str = "",
    source_title: str = "",
    target_id_override: str = "",
) -> Any:
    """Persist a public buyer inquiry in WorkspaceAuditLog(category='buyer_inquiry')
    and fan out an instant PushNotification to brand + Ignite ops inboxes."""
    if not isinstance(tenant, Tenant) or getattr(tenant, "pk", None) is None:
        return None

    from django.db.models import Q

    from ambassadors.models import PushNotification
    from events.distributor_scope import hears_about_brand
    from pilot.models import WorkspaceAuditLog, WorkspaceMembership
    from tenants.models import TenantedUser, User

    intent_key = (intent or "general").strip().lower()
    if intent_key not in BUYER_INQUIRY_INTENT_LABELS:
        intent_key = "general"
    intent_label = BUYER_INQUIRY_INTENT_LABELS[intent_key]

    raw_source = (source_kind or "program").strip().lower()
    if raw_source in {"pitch", "program", "store_dossier", "recap", "report"}:
        norm_source_kind = raw_source
    else:
        norm_source_kind = "program"

    clean_store_key = (store_key or "").strip()[:120]
    clean_store_name = (store_name or "").strip()[:160]
    clean_source_title = (source_title or "").strip()[:180]
    clean_target_id = (target_id_override or "").strip()[:100]

    deck_uuid = str(getattr(deck, "uuid", "") or "") if deck is not None else ""
    if deck is not None:
        deck_title = (getattr(deck, "title", None) or "Buyer Proof Pack").strip()[:180]
        target_type = "buyer_pitch_deck"
        target_id = (deck_uuid or f"pitch:{tenant.id}")[:100]
    elif norm_source_kind == "store_dossier":
        deck_title = (
            clean_source_title
            or (
                f"Store Dossier: {clean_store_name}"
                if clean_store_name
                else f"Store Dossier: {(tenant.name or 'Brand').strip()}"
            )
        )[:180]
        target_type = "store_dossier"
        target_id = (clean_target_id or clean_store_key or f"store_dossier:{tenant.id}")[:100]
    elif norm_source_kind == "recap":
        deck_title = (
            clean_source_title
            or f"Shared Recap: {(tenant.name or 'Brand').strip()}"
        )[:180]
        target_type = "recap_share"
        target_id = (clean_target_id or f"recap:{tenant.id}")[:100]
    elif norm_source_kind == "report":
        deck_title = (
            clean_source_title
            or f"Campaign Report: {(tenant.name or 'Brand').strip()}"
        )[:180]
        target_type = "campaign_report"
        target_id = (clean_target_id or f"report:{tenant.id}")[:100]
    else:
        deck_title = (
            clean_source_title
            or f"Live Program Summary: {(tenant.name or 'Brand').strip()}"
        )[:180]
        target_type = "program_share"
        target_id = (clean_target_id or f"program:{tenant.id}")[:100]

    retailer_scope = (
        (company or "").strip()
        or clean_store_name
        or ((getattr(deck, "retailer_filter", None) or "").strip() if deck is not None else "")
    )[:120]
    market_scope = (
        (getattr(deck, "market_filter", None) or "").strip() if deck is not None else ""
    )[:80]

    metadata: dict[str, Any] = {
        "sourceKind": norm_source_kind,
        "deckUuid": deck_uuid,
        "deckTitle": deck_title,
        "token": ((getattr(deck, "token", None) or token) if deck is not None else token)[:120],
        "retailer": retailer_scope,
        "market": market_scope,
        "buyerName": (name or "").strip()[:120],
        "buyerEmail": (email or "").strip()[:160],
        "company": (company or "").strip()[:120],
        "intent": intent_key,
        "intentLabel": intent_label,
        "storesCount": (stores_count or "").strip()[:40],
        "note": (note or "").strip()[:1000],
        "status": "new",
        "statusUpdatedAt": None,
        "statusNote": "",
    }
    if clean_store_key:
        metadata["storeKey"] = clean_store_key
    if clean_store_name:
        metadata["storeName"] = clean_store_name

    who_summary = f"{metadata['buyerName']} ({metadata['company'] or metadata['buyerEmail']})"
    audit_row = WorkspaceAuditLog.objects.create(
        tenant=tenant,
        actor=None,
        category="buyer_inquiry",
        action=intent_key[:64],
        target_type=target_type,
        target_id=target_id,
        summary=f"{intent_label} from {who_summary}"[:500],
        metadata=metadata,
    )

    try:
        recipient_ids: set[int] = set()

        ws_ids = WorkspaceMembership.objects.filter(
            hears_about_brand(),
            tenant_id=tenant.id,
            status=WorkspaceMembership.STATUS_ACTIVE,
            provider__isnull=True,
            workspace_role__in=list(WorkspaceMembership.BRAND_ROLES),
            user__is_active=True,
            user__role__slug__in=("client", "spark-admin"),
        ).exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS).values_list("user_id", flat=True)[:30]
        active_brand_ws_set = {int(uid) for uid in ws_ids if isinstance(uid, int)}

        # Explicitly exclude any outside agency / provider-scoped or revoked
        # workspace members so confidential retail buyer inquiries never leak.
        provider_ws_ids = {
            int(uid)
            for uid in WorkspaceMembership.objects.filter(tenant_id=tenant.id)
            .filter(
                Q(workspace_role__in=list(WorkspaceMembership.PROVIDER_ROLES))
                | Q(provider__isnull=False)
            )
            .values_list("user_id", flat=True)
            if isinstance(uid, int)
        }
        revoked_ws_ids = {
            int(uid)
            for uid in WorkspaceMembership.objects.filter(
                tenant_id=tenant.id,
                status=WorkspaceMembership.STATUS_REVOKED,
            ).values_list("user_id", flat=True)
            if isinstance(uid, int)
        } - active_brand_ws_set
        blocked_member_ids = provider_ws_ids | revoked_ws_ids

        if deck is not None and deck.created_by_id and int(deck.created_by_id) not in blocked_member_ids:
            if (
                User.objects.filter(pk=deck.created_by_id, is_active=True)
                .filter(
                    hears_about_brand(deck, user="pk"),
                    Q(role__slug__in=("client", "spark-admin"))
                    | Q(is_staff=True)
                    | Q(is_superuser=True)
                )
                .exclude(role__slug="ambassador")
                .exists()
            ):
                recipient_ids.add(int(deck.created_by_id))

        member_ids = TenantedUser.objects.filter(
            hears_about_brand(),
            tenant_id=tenant.id,
            is_active=True,
            user__is_active=True,
            user__role__slug__in=("client", "spark-admin"),
        ).exclude(user__email__in=_SYNTHETIC_SYSTEM_EMAILS).values_list("user_id", flat=True)[:30]
        recipient_ids.update(
            int(uid)
            for uid in member_ids
            if isinstance(uid, int) and int(uid) not in blocked_member_ids
        )
        recipient_ids.update(active_brand_ws_set - provider_ws_ids)

        ops_ids = (
            User.objects.filter(is_active=True)
            .filter(
                Q(is_staff=True)
                | Q(is_superuser=True)
                | Q(role__slug="spark-admin")
            )
            .exclude(username="system")
            .exclude(email__in=_SYNTHETIC_SYSTEM_EMAILS)
            .values_list("id", flat=True)[:30]
        )
        recipient_ids.update(int(uid) for uid in ops_ids if isinstance(uid, int))

        if recipient_ids:
            brand_label = (tenant.name or "Brand").strip()
            title = f"Buyer inquiry · {brand_label}: {intent_label}"[:255]
            doors_bit = f" · {metadata['storesCount']} doors" if metadata["storesCount"] else ""
            co_bit = f" ({metadata['company']})" if metadata["company"] else ""
            note_bit = f" — {metadata['note'][:140]}" if metadata["note"] else ""
            body = f"{metadata['buyerName']}{co_bit} · {metadata['buyerEmail']}{doors_bit}{note_bit}"
            notif_data = {
                "screen": "client-dashboard",
                "tenantId": str(tenant.pk),
                "inquiryUuid": str(audit_row.uuid),
                "sourceKind": metadata["sourceKind"],
                "deckUuid": deck_uuid,
                "retailer": retailer_scope,
                "intent": intent_key,
                "storesCount": metadata["storesCount"],
                "buyerEmail": metadata["buyerEmail"],
            }
            if clean_store_key:
                notif_data["storeKey"] = clean_store_key
            if clean_store_name:
                notif_data["storeName"] = clean_store_name
            PushNotification.objects.bulk_create(
                [
                    PushNotification(
                        user_id=uid,
                        kind="buyer_inquiry",
                        title=title,
                        body=body,
                        data=notif_data,
                    )
                    for uid in sorted(recipient_ids)
                ]
            )
    except Exception:  # noqa: BLE001
        logger.warning("buyer inquiry push notification failed tenant=%s", tenant.id, exc_info=True)

    try:
        from pilot.webhooks import dispatch_webhook_event

        dispatch_webhook_event(
            tenant_id=tenant.id,
            event_type="buyer.inquiry_received",
            data={
                "inquiryUuid": str(audit_row.uuid),
                "sourceKind": metadata["sourceKind"],
                "deckUuid": deck_uuid,
                "deckTitle": deck_title,
                "retailer": retailer_scope,
                "market": market_scope,
                "buyerName": metadata["buyerName"],
                "company": metadata["company"],
                "intent": intent_key,
                "intentLabel": intent_label,
                "storesCount": metadata["storesCount"],
                "storeKey": clean_store_key,
                "storeName": clean_store_name,
                "summary": (
                    f"{intent_label} from {metadata['buyerName']}"
                    + (f" ({metadata['company']})" if metadata["company"] else "")
                )[:300],
                "actionUrl": "https://client.igniteproductions.co/",
            },
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "buyer inquiry webhook dispatch failed tenant=%s", tenant.id, exc_info=True
        )

    _sync_buyer_inquiry_to_close(tenant, metadata)

    return audit_row


def record_store_dossier_buyer_inquiry(
    *,
    tenant: Tenant,
    token: str,
    name: str,
    email: str,
    store_key: str = "",
    store_name: str = "",
    company: str = "",
    intent: str = "sample_cases",
    stores_count: str = "",
    note: str = "",
) -> Any:
    """Record a public buyer inquiry originating from `/store-dossier/:token`."""
    return record_public_buyer_inquiry(
        tenant=tenant,
        source_kind="store_dossier",
        token=token,
        name=name,
        email=email,
        company=company,
        intent=intent,
        stores_count=stores_count,
        note=note,
        store_key=store_key,
        store_name=store_name,
    )


def _serialize_buyer_inquiry_row(row: Any) -> dict[str, Any]:
    meta = row.metadata if isinstance(row.metadata, dict) else {}
    intent_key = str(meta.get("intent") or row.action or "general")
    raw_status = str(meta.get("status") or "new").strip().lower()
    status_val = raw_status if raw_status in VALID_BUYER_INQUIRY_STATUSES else "new"
    raw_updated = meta.get("statusUpdatedAt")
    return {
        "uuid": str(row.uuid),
        "source_kind": str(meta.get("sourceKind") or "pitch"),
        "deck_uuid": str(meta.get("deckUuid") or ""),
        "deck_title": str(meta.get("deckTitle") or row.summary or "Buyer Proof Pack"),
        "token": str(meta.get("token") or ""),
        "retailer": str(meta.get("retailer") or meta.get("company") or ""),
        "market": str(meta.get("market") or ""),
        "buyer_name": str(meta.get("buyerName") or ""),
        "buyer_email": str(meta.get("buyerEmail") or ""),
        "company": str(meta.get("company") or ""),
        "intent": intent_key,
        "intent_label": str(
            meta.get("intentLabel")
            or BUYER_INQUIRY_INTENT_LABELS.get(intent_key, "Follow up on program")
        ),
        "stores_count": str(meta.get("storesCount") or ""),
        "note": str(meta.get("note") or ""),
        "created_at": row.created_at.isoformat(),
        "status": status_val,
        "status_updated_at": str(raw_updated) if raw_updated else None,
        "status_note": str(meta.get("statusNote") or ""),
    }


def list_buyer_inquiries(
    access: ResolvedWorkspaceAccess,
    *,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Return recent buyer inquiries logged via `/pitch/:token`, `/program/:token`, or `/store-dossier/:token`."""
    if not access.can_view_brand_consolidated:
        raise PermissionError("Outside providers cannot list brand buyer inquiries.")

    from pilot.models import WorkspaceAuditLog

    cap = max(1, min(int(limit or 25), 100))
    rows = list(
        WorkspaceAuditLog.objects.filter(
            tenant=access.tenant,
            category="buyer_inquiry",
        ).order_by("-created_at", "-id")[:cap]
    )
    return [_serialize_buyer_inquiry_row(row) for row in rows]


def update_buyer_inquiry_status(
    actor: Any,
    inquiry_uuid: str,
    status: str,
    note: str = "",
    *,
    request: Any = None,
) -> dict[str, Any]:
    """Update a buyer inquiry's workflow status in ``WorkspaceAuditLog.metadata``.

    Zero DB migrations: persists ``status`` (``new``, ``contacted``,
    ``wave_booked``, ``won``), ``statusUpdatedAt``, and ``statusNote`` directly
    on the inquiry's audit row. Strictly restricted to Ignite staff or
    authorized brand-side members of the inquiry's tenant.
    """
    from uuid import UUID

    from pilot.models import WorkspaceAuditLog
    from pilot.permissions import is_ignite_staff_user, resolve_workspace_access

    clean_status = (status or "").strip().lower()
    if clean_status not in VALID_BUYER_INQUIRY_STATUSES:
        raise ValueError(
            f"Invalid inquiry status {status!r}. Allowed: {', '.join(BUYER_INQUIRY_STATUSES)}."
        )

    clean_uuid = (str(inquiry_uuid) if inquiry_uuid is not None else "").strip()
    try:
        normalized_uuid = str(UUID(clean_uuid))
    except (ValueError, TypeError) as exc:
        raise ValueError("Buyer inquiry not found.") from exc

    row = (
        WorkspaceAuditLog.objects.select_related("tenant")
        .filter(uuid=normalized_uuid, category="buyer_inquiry")
        .first()
    )
    if row is None:
        raise ValueError("Buyer inquiry not found.")

    if isinstance(actor, ResolvedWorkspaceAccess):
        access = actor
        actor_user = actor.user
        if not access.is_ignite_admin and access.tenant.id != row.tenant_id:
            raise PermissionError("You do not have access to this buyer inquiry.")
    else:
        actor_user = actor
        if not actor_user or not getattr(actor_user, "is_authenticated", False):
            raise PermissionError("Authentication is required.")
        if not is_ignite_staff_user(actor_user):
            role_slug = (
                getattr(getattr(actor_user, "role", None), "slug", None) or ""
            ).strip().lower()
            if role_slug == "ambassador":
                raise PermissionError(
                    "Ambassadors cannot update buyer inquiry status."
                )
        access = resolve_workspace_access(
            actor_user, tenant=row.tenant, request=request
        )

    if not access.can_view_brand_consolidated or not access.can_edit_brand_ops:
        raise PermissionError(
            "Only brand administrators, reviewers, or Ignite staff can update buyer inquiry status."
        )

    meta = dict(row.metadata) if isinstance(row.metadata, dict) else {}
    now_iso = timezone.now().isoformat()
    clean_note = (note or "").strip()[:1000]
    meta["status"] = clean_status
    meta["statusUpdatedAt"] = now_iso
    meta["statusNote"] = clean_note
    meta["statusUpdatedBy"] = (getattr(actor_user, "email", "") or "").strip()[:160]
    with transaction.atomic():
        row.metadata = meta
        row.save(update_fields=["metadata"])

    return _serialize_buyer_inquiry_row(row)


def inquiry_stats_by_deck_uuid(tenant_id: int) -> dict[str, tuple[int, str | None]]:
    """Batch-load `(inquiry_count, last_inquiry_at_iso)` keyed by `deck.uuid`."""
    from pilot.models import WorkspaceAuditLog

    stats: dict[str, tuple[int, str | None]] = {}
    rows = (
        WorkspaceAuditLog.objects.filter(
            tenant_id=tenant_id,
            category="buyer_inquiry",
            target_type="buyer_pitch_deck",
        )
        .exclude(target_id="")
        .order_by("-created_at", "-id")
        .values_list("target_id", "created_at")[:500]
    )
    for target_id, created_at in rows:
        key = str(target_id)
        prev = stats.get(key)
        iso = created_at.isoformat() if created_at else None
        if prev is None:
            stats[key] = (1, iso)
        else:
            stats[key] = (prev[0] + 1, prev[1] or iso)
    return stats
