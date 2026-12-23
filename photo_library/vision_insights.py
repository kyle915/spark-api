"""Zero-migration Vision Telemetry aggregator over ``RecapPhotoTag`` rows.

Joins already-tagged recap photos (``photo_library.RecapPhotoTag``) to approved
custom recap metrics and reported SKU samples/sales to quantify:

1. Photo quality score & issue counts (``blurry``, ``dark``, ``overexposed``,
   ``obstructed``, ``low_resolution``).
2. Setting lift (``endcap``, ``cooler``, ``store_aisle``, ``festival``, ``bar``):
   demo conversion % and avg units sold/demo per activation setting.
3. Crowd size breakdown (``none``, ``small``, ``medium``, ``large``): photo
   counts, demo counts, avg units/demo, and conversion % per crowd bucket.
4. SKU visual match rate %: percentage of recaps with visually tagged product
   names where at least one reported sampled or sold SKU was spotted in the
   recap's setup photos.

READ-ONLY, tenant-scoped, zero DB migrations, zero extra AI calls.
"""

from __future__ import annotations

from datetime import date
from typing import Any

SETTING_ORDER: tuple[str, ...] = (
    "endcap",
    "cooler",
    "store_aisle",
    "festival",
    "bar",
)
SETTING_DISPLAY_LABELS: dict[str, str] = {
    "endcap": "Endcap Display",
    "cooler": "Cooler / Chilled",
    "store_aisle": "Store Aisle",
    "festival": "Festival / Outdoor",
    "bar": "Bar / On-Premise",
    "other": "Other Setting",
}

CROWD_ORDER: tuple[str, ...] = ("none", "small", "medium", "large")
CROWD_DISPLAY_LABELS: dict[str, str] = {
    "none": "None",
    "small": "Small (1–5)",
    "medium": "Medium (6–15)",
    "large": "Large (15+)",
}
_CROWD_RANK: dict[str, int] = {
    "none": 0,
    "small": 1,
    "medium": 2,
    "large": 3,
}
_CROWD_NORMALIZE: dict[str, str] = {
    "none": "none",
    "few": "small",
    "small": "small",
    "group": "medium",
    "medium": "medium",
    "crowd": "large",
    "large": "large",
}

TRACKED_ISSUES: tuple[str, ...] = (
    "blurry",
    "dark",
    "overexposed",
    "obstructed",
    "low_resolution",
)


def _round1(val: float | None) -> float | None:
    return round(float(val), 1) if val is not None else None


def normalize_setting_key(
    raw_setting: str | None,
    *,
    caption: str | None = None,
    shows: list[str] | None = None,
) -> str | None:
    """Normalize ``RecapPhotoTag.setting`` (plus caption cues) onto lift buckets."""
    key = (raw_setting or "").strip().lower().replace("-", "_").replace(" ", "_")
    cap = (caption or "").strip().lower()
    if key in SETTING_ORDER:
        return key
    if key in {"bar_restaurant", "on_premise", "restaurant", "nightlife"}:
        return "bar"
    if key in {"outdoor_event", "outdoor", "event", "concert", "street"}:
        return "festival"
    if key in {"indoor_store", "retail", "store", "aisle", "shelf"}:
        if any(tok in cap for tok in ("endcap", "end cap", "end-cap")):
            return "endcap"
        if any(tok in cap for tok in ("cooler", "fridge", "refrigerat", "chilled", "cold box")):
            return "cooler"
        return "store_aisle"
    if key == "other" or not key:
        if any(tok in cap for tok in ("endcap", "end cap", "end-cap")):
            return "endcap"
        if any(tok in cap for tok in ("cooler", "fridge", "refrigerat", "chilled")):
            return "cooler"
        if any(tok in cap for tok in ("festival", "outdoor", "tent", "canopy")):
            return "festival"
        if any(tok in cap for tok in ("bar", "taproom", "restaurant", "pub")):
            return "bar"
        if shows and any(s in {"shelf_display", "product_on_table"} for s in shows):
            return "store_aisle"
        return None
    return None


def normalize_crowd_bucket(raw_crowd: str | None) -> str | None:
    """Map vocabulary crowd sizes (none/few/group/crowd) or small/medium/large."""
    key = (raw_crowd or "").strip().lower()
    return _CROWD_NORMALIZE.get(key)


def _norm_sku(raw: str | None) -> str:
    return " ".join(str(raw or "").strip().lower().split())


def _sku_matches(tagged_names: set[str], tagged_ids: set[int], reported: list[Any]) -> bool:
    for entry in reported:
        if isinstance(entry, dict):
            pid = entry.get("product_id")
            if pid is not None and int(pid) in tagged_ids:
                return True
            r_name = _norm_sku(entry.get("name"))
        else:
            r_name = _norm_sku(entry)
        if not r_name:
            continue
        for t_name in tagged_names:
            if not t_name:
                continue
            if t_name == r_name or t_name in r_name or r_name in t_name:
                return True
    return False


def aggregate_vision_telemetry(
    photo_rows: list[dict[str, Any]],
    recap_metrics: dict[int, dict[str, Any]],
    recap_reported_skus: dict[int, list[Any]] | None = None,
) -> dict[str, Any]:
    """Pure aggregator over tagged photo rows, recap metrics, and reported SKUs."""
    reported_map = recap_reported_skus or {}
    tagged_count = len(photo_rows)
    quality_scores: list[int] = []
    issue_counts: dict[str, int] = {k: 0 for k in TRACKED_ISSUES}

    setting_photos: dict[str, int] = {k: 0 for k in SETTING_ORDER}
    setting_recaps: dict[str, set[int]] = {k: set() for k in SETTING_ORDER}

    crowd_photos: dict[str, int] = {k: 0 for k in CROWD_ORDER}
    recap_peak_crowd: dict[int, str] = {}

    recap_tagged_names: dict[int, set[str]] = {}
    recap_tagged_ids: dict[int, set[int]] = {}

    for row in photo_rows:
        rid_raw = row.get("custom_recap_id")
        rid = int(rid_raw) if rid_raw is not None else None

        q = row.get("quality_score")
        if q is not None:
            try:
                quality_scores.append(int(q))
            except (TypeError, ValueError):
                pass

        for raw_issue in row.get("issues") or []:
            ikey = str(raw_issue or "").strip().lower()
            if ikey in issue_counts:
                issue_counts[ikey] += 1

        setting_key = normalize_setting_key(
            row.get("setting"),
            caption=row.get("caption"),
            shows=row.get("shows"),
        )
        if setting_key in setting_photos:
            setting_photos[setting_key] += 1
            if rid is not None and rid in recap_metrics:
                setting_recaps[setting_key].add(rid)

        crowd_key = normalize_crowd_bucket(row.get("crowd_size"))
        if crowd_key in crowd_photos:
            crowd_photos[crowd_key] += 1
            if rid is not None and rid in recap_metrics:
                prev = recap_peak_crowd.get(rid)
                if prev is None or _CROWD_RANK[crowd_key] > _CROWD_RANK[prev]:
                    recap_peak_crowd[rid] = crowd_key

        if rid is not None:
            names = [
                _norm_sku(n)
                for n in (row.get("product_names") or [])
                if _norm_sku(n)
            ]
            if names:
                recap_tagged_names.setdefault(rid, set()).update(names)
            for raw_pid in row.get("product_ids") or []:
                try:
                    recap_tagged_ids.setdefault(rid, set()).add(int(raw_pid))
                except (TypeError, ValueError):
                    pass

    avg_quality = (
        _round1(sum(quality_scores) / len(quality_scores))
        if quality_scores
        else None
    )

    setting_lift: list[dict[str, Any]] = []
    for skey in SETTING_ORDER:
        p_count = setting_photos[skey]
        rids = setting_recaps[skey]
        if p_count == 0 and not rids:
            continue
        demos = len(rids)
        units = sum(int(recap_metrics[r].get("units_sold") or 0) for r in rids)
        conv_u = sum(int(recap_metrics[r].get("conv_units") or 0) for r in rids)
        conv_b = sum(int(recap_metrics[r].get("conv_base") or 0) for r in rids)
        setting_lift.append(
            {
                "setting": skey,
                "label": SETTING_DISPLAY_LABELS[skey],
                "photo_count": p_count,
                "demos_count": demos,
                "units_sold": units,
                "avg_units_per_demo": _round1(units / demos) if demos > 0 else None,
                "conversion_pct": (
                    _round1((conv_u / conv_b) * 100.0) if conv_b > 0 else None
                ),
            }
        )
    setting_lift.sort(
        key=lambda r: (
            -(r["avg_units_per_demo"] if r["avg_units_per_demo"] is not None else -1.0),
            -(r["demos_count"] or 0),
            SETTING_ORDER.index(r["setting"]),
        )
    )

    crowd_recaps: dict[str, list[int]] = {k: [] for k in CROWD_ORDER}
    for rid, cbucket in recap_peak_crowd.items():
        crowd_recaps[cbucket].append(rid)

    crowd_breakdown: list[dict[str, Any]] = []
    for ckey in CROWD_ORDER:
        rids = crowd_recaps[ckey]
        demos = len(rids)
        units = sum(int(recap_metrics[r].get("units_sold") or 0) for r in rids)
        conv_u = sum(int(recap_metrics[r].get("conv_units") or 0) for r in rids)
        conv_b = sum(int(recap_metrics[r].get("conv_base") or 0) for r in rids)
        crowd_breakdown.append(
            {
                "bucket": ckey,
                "label": CROWD_DISPLAY_LABELS[ckey],
                "photo_count": crowd_photos[ckey],
                "demos_count": demos,
                "avg_units_per_demo": _round1(units / demos) if demos > 0 else None,
                "conversion_pct": (
                    _round1((conv_u / conv_b) * 100.0) if conv_b > 0 else None
                ),
            }
        )

    sku_evaluated = 0
    sku_matched = 0
    for rid, t_names in recap_tagged_names.items():
        if not t_names:
            continue
        reported = reported_map.get(rid) or []
        if not reported:
            continue
        sku_evaluated += 1
        if _sku_matches(t_names, recap_tagged_ids.get(rid, set()), reported):
            sku_matched += 1

    sku_match_rate = (
        _round1((sku_matched / sku_evaluated) * 100.0)
        if sku_evaluated > 0
        else None
    )

    return {
        "tagged_photo_count": tagged_count,
        "avg_quality_score": avg_quality,
        "issue_counts": issue_counts,
        "setting_lift": setting_lift,
        "crowd_size_breakdown": crowd_breakdown,
        "sku_visual_match_rate_pct": sku_match_rate,
        "sku_matched_recaps": sku_matched,
        "sku_evaluated_recaps": sku_evaluated,
    }


def build_vision_telemetry(
    tenant_id: int,
    start_d: date | None,
    end_d: date | None,
    *,
    states: list[str] | None = None,
    chains: list[str] | None = None,
) -> dict[str, Any]:
    """Build vision telemetry for ``tenant_id`` over ``[start_d, end_d]``."""
    from events.retailer_aliases import accepted_alias_map
    from photo_library.models import RecapPhotoTag
    from recaps.cohort_analytics import _banner_for_fact, _matches_territory
    from recaps.explain_facts import recap_facts
    from recaps.models import CustomRecapProductSample, CustomRecapSalePerformance

    clean_states = {s.strip().upper() for s in (states or []) if s and s.strip()}
    clean_chains = [c.strip() for c in (chains or []) if c and c.strip()]
    aliases = accepted_alias_map(tenant_id) if (clean_states or clean_chains) else {}

    recap_metrics: dict[int, dict[str, Any]] = {}
    for fact in recap_facts(tenant_id, start_d, end_d):
        if fact.get("kind") != "custom":
            continue
        if clean_states or clean_chains:
            banner = _banner_for_fact(fact, aliases)
            if not _matches_territory(
                fact,
                states_set=clean_states,
                chains=clean_chains,
                aliases=aliases,
                banner=banner,
            ):
                continue
        rid = int(fact["id"])
        has_base = bool(fact.get("base"))
        units = int(fact.get("units") or 0)
        recap_metrics[rid] = {
            "units_sold": units,
            "conv_units": units if has_base else 0,
            "conv_base": int(fact["base"]) if has_base else 0,
            "consumers_sampled": int(fact.get("consumers") or 0),
        }

    if not recap_metrics:
        return aggregate_vision_telemetry([], {}, {})

    tag_qs = RecapPhotoTag.objects.filter(
        tenant_id=tenant_id,
        status=RecapPhotoTag.STATUS_TAGGED,
        custom_recap_file__custom_recap_id__in=list(recap_metrics.keys()),
    ).values(
        "custom_recap_file__custom_recap_id",
        "quality_score",
        "issues",
        "setting",
        "crowd_size",
        "product_ids",
        "product_names",
        "caption",
        "shows",
    )

    photo_rows: list[dict[str, Any]] = []
    tagged_recap_ids: set[int] = set()
    for row in tag_qs:
        rid = int(row["custom_recap_file__custom_recap_id"])
        tagged_recap_ids.add(rid)
        photo_rows.append(
            {
                "custom_recap_id": rid,
                "quality_score": row.get("quality_score"),
                "issues": list(row.get("issues") or []),
                "setting": row.get("setting") or "",
                "crowd_size": row.get("crowd_size") or "",
                "product_ids": list(row.get("product_ids") or []),
                "product_names": list(row.get("product_names") or []),
                "caption": row.get("caption") or "",
                "shows": list(row.get("shows") or []),
            }
        )

    if not photo_rows:
        return aggregate_vision_telemetry([], recap_metrics, {})

    reported_skus: dict[int, list[dict[str, Any]]] = {}
    for rid, pid, pname in CustomRecapProductSample.objects.filter(
        custom_recap_id__in=list(tagged_recap_ids),
        quantity__gt=0,
    ).values_list("custom_recap_id", "product_id", "product__name"):
        if pname:
            reported_skus.setdefault(int(rid), []).append(
                {"product_id": int(pid), "name": str(pname)}
            )

    for rid, pid, pname in CustomRecapSalePerformance.objects.filter(
        custom_recap_id__in=list(tagged_recap_ids),
    ).values_list("custom_recap_id", "product_id", "product__name"):
        if pname:
            reported_skus.setdefault(int(rid), []).append(
                {"product_id": int(pid), "name": str(pname)}
            )

    return aggregate_vision_telemetry(photo_rows, recap_metrics, reported_skus)
