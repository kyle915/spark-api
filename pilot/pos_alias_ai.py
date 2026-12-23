"""AI-assisted batch POS store & SKU alias matching + atomic bulk resolution."""

from __future__ import annotations

from difflib import SequenceMatcher
import json
import logging
import re
from typing import Any

from django.db import transaction
from django.utils import timezone

from events.models import Product, Retailer, RetailerAlias
from events.retailer_aliases import alias_key as retailer_alias_key, clear_store_names
from pilot.imports import normalize_product_key, store_identity
from pilot.models import ProductAlias, RetailerSalesImport, RetailerSalesRow
from pilot.permissions import ResolvedWorkspaceAccess, log_workspace_audit
from recaps.shared_names import RecapLines, SharedNames

logger = logging.getLogger(__name__)

_STORE_NUM_RE = re.compile(r"#?\b(\d{2,5})\b")

_AI_ALIAS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["suggestions"],
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "kind",
                    "raw_key",
                    "target_id",
                    "confidence",
                    "reason",
                ],
                "properties": {
                    "kind": {"type": "string", "enum": ["store", "product"]},
                    "raw_key": {"type": "string"},
                    "target_id": {"type": ["integer", "null"]},
                    "confidence": {"type": "number"},
                    "reason": {"type": "string"},
                },
            },
        }
    },
}


def _collect_unmatched_groups(tenant_id: int, limit: int = 35) -> tuple[list[dict], list[dict]]:
    """Group active-import unmatched rows by unique store key and SKU key."""
    rows = list(
        RetailerSalesRow.objects.filter(
            tenant_id=tenant_id,
            sales_import__is_active_version=True,
            match_status__in=(
                RetailerSalesRow.MATCH_UNMATCHED_STORE,
                RetailerSalesRow.MATCH_UNMATCHED_PRODUCT,
            ),
        ).only(
            "uuid",
            "match_status",
            "raw_store_name",
            "raw_store_id",
            "raw_retailer",
            "raw_sku",
        )[:500]
    )

    store_groups: dict[str, dict[str, Any]] = {}
    product_groups: dict[str, dict[str, Any]] = {}

    for r in rows:
        if r.match_status == RetailerSalesRow.MATCH_UNMATCHED_STORE:
            raw_label = (r.raw_store_name or r.raw_retailer or "").strip()
            if not raw_label:
                continue
            key = raw_label.lower()
            grp = store_groups.setdefault(
                key,
                {
                    "kind": "store",
                    "raw_key": raw_label,
                    "raw_store_id": (r.raw_store_id or "").strip(),
                    "raw_retailer": (r.raw_retailer or "").strip(),
                    "row_count": 0,
                    "sample_row_uuids": [],
                },
            )
            grp["row_count"] += 1
            if len(grp["sample_row_uuids"]) < 5:
                grp["sample_row_uuids"].append(str(r.uuid))
        elif r.match_status == RetailerSalesRow.MATCH_UNMATCHED_PRODUCT:
            raw_sku = (r.raw_sku or "").strip()
            if not raw_sku:
                continue
            key = raw_sku.lower()
            grp = product_groups.setdefault(
                key,
                {
                    "kind": "product",
                    "raw_key": raw_sku,
                    "row_count": 0,
                    "sample_row_uuids": [],
                },
            )
            grp["row_count"] += 1
            if len(grp["sample_row_uuids"]) < 5:
                grp["sample_row_uuids"].append(str(r.uuid))

    stores_sorted = sorted(
        store_groups.values(), key=lambda g: (-g["row_count"], g["raw_key"])
    )[:limit]
    products_sorted = sorted(
        product_groups.values(), key=lambda g: (-g["row_count"], g["raw_key"])
    )[:limit]
    return stores_sorted, products_sorted


def _fuzzy_match_store(raw_label: str, raw_store_id: str, retailers: list[dict]) -> tuple[dict | None, float, str]:
    clean_raw = raw_label.lower().strip()
    raw_nums = set(_STORE_NUM_RE.findall(f"{raw_label} {raw_store_id}"))
    best: dict | None = None
    best_score = 0.0
    best_reason = ""
    for ret in retailers:
        cand = ret["name"].lower().strip()
        ratio = SequenceMatcher(None, clean_raw, cand).ratio()
        cand_nums = set(_STORE_NUM_RE.findall(ret["name"]))
        if raw_nums and cand_nums and (raw_nums & cand_nums):
            ratio = min(0.98, ratio + 0.28)
            reason = f"Matched store #{sorted(raw_nums & cand_nums)[0]} and name similarity"
        else:
            reason = "Name similarity match"
        if ratio > best_score:
            best_score = ratio
            best = ret
            best_reason = reason
    if best is not None and best_score >= 0.58:
        return best, round(min(0.99, best_score), 2), best_reason
    return None, 0.0, ""


def _fuzzy_match_product(raw_sku: str, products: list[dict]) -> tuple[dict | None, float, str]:
    clean_raw = normalize_product_key(raw_sku)
    best: dict | None = None
    best_score = 0.0
    for prod in products:
        cand = normalize_product_key(prod["name"])
        if not cand:
            continue
        if clean_raw and (clean_raw in cand or cand in clean_raw):
            ratio = 0.90
        else:
            ratio = SequenceMatcher(None, clean_raw, cand).ratio()
        if ratio > best_score:
            best_score = ratio
            best = prod
    if best is not None and best_score >= 0.52:
        return best, round(min(0.99, best_score), 2), "Normalized SKU similarity"
    return None, 0.0, ""


def _in_the_right_line(
    names: SharedNames, raw_sku: str, found: dict, product_by_id: dict[Any, dict]
) -> dict | None:
    """``found``, or the product of that name in the line ``raw_sku`` names.
    No suggestion when two lines share the name and it names neither."""
    right = RecapLines(names).right_product(raw_sku, found["id"])
    return product_by_id.get(right) if right else None


def suggest_pos_aliases_with_ai(
    access: ResolvedWorkspaceAccess,
    *,
    limit: int = 30,
    service_tier: str | None = None,
) -> dict[str, Any]:
    """Propose store and SKU alias mappings for active unmatched POS rows.

    Uses ``utils.ai_text.generate_json(small=True)`` when available and falls back
    deterministically to fuzzy/store-number matching if OpenAI is unconfigured or
    returns no response. Strictly validates every returned ID against tenant rows.
    """
    if not access.can_manage_pos:
        raise PermissionError("You do not have permission to run POS alias matching.")

    store_groups, product_groups = _collect_unmatched_groups(
        access.tenant.id, limit=max(1, min(int(limit or 30), 50))
    )
    if not store_groups and not product_groups:
        return {"source": "deterministic", "suggestions": []}

    retailer_rows = list(
        Retailer.objects.select_related("location", "location__state")
        .filter(tenant=access.tenant)
        .order_by("name")[:200]
    )
    retailers = [
        {
            "id": int(r.id),
            "name": r.name or "",
            "address": r.address or "",
            "city": r.location.name if getattr(r, "location_id", None) and r.location else "",
            "state": (
                r.location.state.code
                if getattr(r, "location_id", None)
                and r.location
                and getattr(r.location, "state_id", None)
                and r.location.state
                else ""
            ),
        }
        for r in retailer_rows
    ]
    retailer_by_id = {r["id"]: r for r in retailers}

    product_rows = list(
        Product.objects.filter(tenant=access.tenant, is_archived=False)
        .order_by("name")[:200]
    )
    names = SharedNames.for_tenant(access.tenant.id)
    products = [
        {"id": int(p.id), "name": names.label(p.id, p.name) if names else p.name or ""}
        for p in product_rows
    ]
    product_by_id = {p["id"]: p for p in products}

    ai_map: dict[tuple[str, str], dict[str, Any]] = {}
    source = "deterministic"

    from utils.ai_text import AiUnavailable, generate_json

    try:
        prompt_payload = {
            "unmatched_stores": [
                {
                    "raw_key": g["raw_key"],
                    "raw_store_id": g["raw_store_id"],
                    "raw_retailer": g["raw_retailer"],
                }
                for g in store_groups
            ],
            "unmatched_products": [{"raw_key": g["raw_key"]} for g in product_groups],
            "candidate_stores": retailers[:120],
            "candidate_products": products[:120],
        }
        system = (
            "You match messy CPG retailer POS export store names and SKU strings to a "
            "brand's canonical stores and products. Only return target_id values that "
            "appear verbatim in candidate_stores (for kind='store') or candidate_products "
            "(for kind='product'). If unsure (<0.55 confidence) or store numbers conflict, "
            "set target_id to null. Keep reasons short (<120 chars)."
        )
        parsed = generate_json(
            system,
            json.dumps(prompt_payload),
            schema=_AI_ALIAS_SCHEMA,
            max_tokens=1600,
            small=True,
            service_tier=service_tier,
            timeout=20.0,
            prompt_cache_key=f"spark:pos_alias:t{access.tenant.id}",
        )
        if isinstance(parsed, dict) and isinstance(parsed.get("suggestions"), list):
            source = "ai"
            for item in parsed["suggestions"]:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "").strip().lower()
                rk = str(item.get("raw_key") or "").strip().lower()
                tid = item.get("target_id")
                if not rk or tid is None:
                    continue
                try:
                    tid_int = int(tid)
                except (TypeError, ValueError):
                    continue
                # Strict tenant candidate validation (zero hallucination/cross-tenant IDs)
                if kind == "store" and tid_int not in retailer_by_id:
                    continue
                if kind == "product" and tid_int not in product_by_id:
                    continue
                conf = max(0.0, min(1.0, float(item.get("confidence") or 0.0)))
                ai_map[(kind, rk)] = {
                    "target_id": tid_int,
                    "confidence": round(conf, 2),
                    "reason": str(item.get("reason") or "AI match")[:160],
                }
    except AiUnavailable:
        source = "deterministic"
    except Exception:  # noqa: BLE001
        logger.warning("AI POS alias suggestion fell back to fuzzy", exc_info=True)
        source = "deterministic"

    suggestions: list[dict[str, Any]] = []
    for g in store_groups:
        hit = ai_map.get(("store", g["raw_key"].lower()))
        if hit:
            ret = retailer_by_id[hit["target_id"]]
            suggestions.append(
                {
                    "kind": "store",
                    "raw_key": g["raw_key"],
                    "row_count": g["row_count"],
                    "sample_row_uuids": g["sample_row_uuids"],
                    "suggested_id": ret["id"],
                    "suggested_label": ret["name"],
                    "confidence": hit["confidence"],
                    "reason": hit["reason"],
                }
            )
        else:
            ret, conf, reason = _fuzzy_match_store(
                g["raw_key"], g["raw_store_id"], retailers
            )
            if ret is not None:
                suggestions.append(
                    {
                        "kind": "store",
                        "raw_key": g["raw_key"],
                        "row_count": g["row_count"],
                        "sample_row_uuids": g["sample_row_uuids"],
                        "suggested_id": ret["id"],
                        "suggested_label": ret["name"],
                        "confidence": conf,
                        "reason": reason,
                    }
                )

    for g in product_groups:
        hit = ai_map.get(("product", g["raw_key"].lower()))
        if hit:
            prod = _in_the_right_line(
                names, g["raw_key"], product_by_id[hit["target_id"]], product_by_id
            )
            if prod is None:
                continue
            suggestions.append(
                {
                    "kind": "product",
                    "raw_key": g["raw_key"],
                    "row_count": g["row_count"],
                    "sample_row_uuids": g["sample_row_uuids"],
                    "suggested_id": prod["id"],
                    "suggested_label": prod["name"],
                    "confidence": hit["confidence"],
                    "reason": hit["reason"],
                }
            )
        else:
            prod, conf, reason = _fuzzy_match_product(g["raw_key"], products)
            if prod is not None:
                prod = _in_the_right_line(names, g["raw_key"], prod, product_by_id)
            if prod is not None:
                suggestions.append(
                    {
                        "kind": "product",
                        "raw_key": g["raw_key"],
                        "row_count": g["row_count"],
                        "sample_row_uuids": g["sample_row_uuids"],
                        "suggested_id": prod["id"],
                        "suggested_label": prod["name"],
                        "confidence": conf,
                        "reason": reason,
                    }
                )

    suggestions.sort(key=lambda s: (-s["confidence"], -s["row_count"], s["raw_key"]))
    return {"source": source, "suggestions": suggestions}


@transaction.atomic
def bulk_apply_pos_alias_resolutions(
    access: ResolvedWorkspaceAccess,
    *,
    mappings: list[dict[str, Any]],
) -> dict[str, int]:
    """Save accepted aliases and cascade-resolve all matching active unmatched POS rows."""
    if not access.can_manage_pos:
        raise PermissionError("You do not have permission to resolve POS aliases.")

    now = timezone.now()
    touched_import_ids: set[int] = set()
    resolved_rows = 0
    aliases_saved = 0

    for item in mappings[:100]:
        kind = str(item.get("kind") or "").strip().lower()
        raw_key = str(item.get("raw_key") or "").strip()
        target_id = item.get("target_id")
        save_alias = bool(item.get("save_alias", True))
        if not raw_key or target_id is None:
            continue

        if kind == "product":
            prod = Product.objects.filter(
                tenant=access.tenant, id=int(target_id)
            ).first()
            if prod is None:
                continue
            if save_alias:
                ak = normalize_product_key(raw_key)
                if ak:
                    ProductAlias.objects.update_or_create(
                        tenant=access.tenant,
                        alias_key=ak,
                        defaults={
                            "alias_name": raw_key[:200],
                            "product": prod,
                            "status": ProductAlias.STATUS_ACCEPTED,
                            "decided_by": access.user,
                            "decided_at": now,
                        },
                    )
                    aliases_saved += 1

            matching_rows = list(
                RetailerSalesRow.objects.filter(
                    tenant=access.tenant,
                    sales_import__is_active_version=True,
                    raw_sku__iexact=raw_key,
                ).exclude(match_status=RetailerSalesRow.MATCH_MATCHED)
            )
            for row in matching_rows:
                row.product = prod
                if (
                    row.week_start is not None
                    and row.register_units is not None
                    and row.store_key
                ):
                    row.match_status = RetailerSalesRow.MATCH_MATCHED
                row.save(update_fields=["product", "match_status"])
                touched_import_ids.add(row.sales_import_id)
                resolved_rows += 1

        elif kind == "store":
            ret = (
                Retailer.objects.select_related("location", "location__state")
                .filter(tenant=access.tenant, id=int(target_id))
                .first()
            )
            if ret is None:
                continue
            if save_alias:
                rk = retailer_alias_key(raw_key)
                if rk:
                    nums = _STORE_NUM_RE.findall(raw_key)
                    RetailerAlias.objects.update_or_create(
                        tenant=access.tenant,
                        alias_key=rk,
                        defaults={
                            "alias_name": raw_key[:255],
                            "canonical_name": (ret.name or "")[:255],
                            "kind": (
                                RetailerAlias.KIND_STORE
                                if nums
                                else RetailerAlias.KIND_CHAIN
                            ),
                            "store_number": nums[0][:16] if nums else "",
                            "source": RetailerAlias.SOURCE_AI,
                            "reason": "Approved from POS AI Alias Match",
                            "status": RetailerAlias.STATUS_ACCEPTED,
                            "decided_by": access.user,
                            "decided_at": now,
                        },
                    )
                    aliases_saved += 1
                    clear_store_names(access.tenant.id)

            loc = ret.location if getattr(ret, "location_id", None) else None
            rcity = loc.name if loc else ""
            rstate = (
                loc.state.code
                if loc and getattr(loc, "state_id", None) and loc.state
                else ""
            )
            s_key, s_label, c_key, _ = store_identity(
                ret.name, ret.address or "", rcity, rstate
            )

            matching_rows = list(
                RetailerSalesRow.objects.filter(
                    tenant=access.tenant,
                    sales_import__is_active_version=True,
                    raw_store_name__iexact=raw_key,
                ).exclude(match_status=RetailerSalesRow.MATCH_MATCHED)
            )
            for row in matching_rows:
                row.retailer_store = ret
                row.store_key = s_key
                row.store_label = s_label
                row.chain_key = c_key
                if (
                    row.week_start is not None
                    and row.register_units is not None
                    and row.product_id is not None
                ):
                    row.match_status = RetailerSalesRow.MATCH_MATCHED
                row.save(
                    update_fields=[
                        "retailer_store",
                        "store_key",
                        "store_label",
                        "chain_key",
                        "match_status",
                    ]
                )
                touched_import_ids.add(row.sales_import_id)
                resolved_rows += 1

    for imp_id in touched_import_ids:
        matched_c = RetailerSalesRow.objects.filter(
            sales_import_id=imp_id, match_status=RetailerSalesRow.MATCH_MATCHED
        ).count()
        total_c = RetailerSalesRow.objects.filter(sales_import_id=imp_id).count()
        RetailerSalesImport.objects.filter(pk=imp_id).update(
            matched_rows=matched_c,
            unmatched_rows=max(0, total_c - matched_c),
        )

    if resolved_rows or aliases_saved:
        log_workspace_audit(
            tenant=access.tenant,
            actor=access.user,
            category="pos",
            action="pos_aliases_bulk_resolved",
            summary=(
                f"Bulk-resolved {resolved_rows} POS rows and saved {aliases_saved} "
                f"reusable store/SKU aliases."
            ),
            metadata={
                "resolved_rows": resolved_rows,
                "aliases_saved": aliases_saved,
                "imports_updated": len(touched_import_ids),
            },
        )
        try:
            from recaps.report_cache import bump_tenant_report_cache

            bump_tenant_report_cache(access.tenant.id)
        except Exception:  # noqa: BLE001
            pass

    return {
        "resolved_rows": resolved_rows,
        "aliases_saved": aliases_saved,
        "imports_updated": len(touched_import_ids),
    }
