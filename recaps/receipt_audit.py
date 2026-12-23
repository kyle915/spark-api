"""Receipt OCR -> POS Crew Purchase Adjustment staging helpers.

Automatically converts itemized brand-product lines from a read ``ReceiptReading``
into idempotent ``pilot.models.CrewPurchaseAdjustment`` records so POS lift
calculations subtract verified in-period BA/crew product purchases without
double-counting when OCR is re-run.
"""

from __future__ import annotations

from datetime import date, datetime
from difflib import SequenceMatcher
import logging
from typing import Any

from django.db import transaction
from django.utils import timezone

from recaps.shared_names import RecapLines, SharedNames

logger = logging.getLogger(__name__)

OCR_CREW_ADJUSTMENT_REF_PREFIX = "ocr-reading:"


def _extract_date(val: Any) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return timezone.localtime(val).date() if timezone.is_aware(val) else val.date()
    if isinstance(val, date):
        return val
    raw = str(val).strip()
    if len(raw) >= 10:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    return None


def _parse_positive_qty(raw_qty: Any) -> int:
    if raw_qty is None or isinstance(raw_qty, bool):
        return 0
    try:
        num = float(str(raw_qty).strip())
    except (TypeError, ValueError):
        return 0
    if num <= 0 or num != num or num == float("inf"):
        return 0
    return max(1, int(round(num)))


def _match_brand_product(
    item_name: str,
    *,
    product_lookup: dict[str, Any],
    active_products: list[Any],
    normalize_fn,
    recap_lines: RecapLines,
    recap: str,
) -> Any | None:
    """The brand product a printed name is. A name that two product lines share
    needs the line on the receipt or on its recap, else it is no match."""
    clean_key = normalize_fn(item_name)
    if clean_key:
        exact = product_lookup.get(clean_key)
        if exact is not None:
            return exact

    best_prod = None
    best_score = 0.0
    if clean_key:
        for prod in active_products:
            cand = normalize_fn(getattr(prod, "name", "") or "")
            if not cand:
                continue
            if clean_key in cand or cand in clean_key:
                score = 0.92
            else:
                score = SequenceMatcher(None, clean_key, cand).ratio()
            if score > best_score:
                best_score = score
                best_prod = prod
        if best_prod is not None and best_score >= 0.55:
            right = recap_lines.right_product(item_name, best_prod.id, recap)
            if right in (None, best_prod.id):
                return best_prod if right else None
            return next((p for p in active_products if p.id == right), None)

    # Single-SKU brand fallback when receipt prints a heavily abbreviated label.
    if len(active_products) == 1:
        return active_products[0]
    return None


def _resolve_store_key_and_banner(
    *, visit: Any, event: Any, reading: Any
) -> tuple[str, str]:
    from brand_insights.facts import store_identity

    store_key = (getattr(visit, "store_key", "") or "").strip()
    banner = (getattr(visit, "chain_label", "") or "").strip()
    if not store_key and event is not None:
        retailer_name = (
            getattr(getattr(event, "retailer", None), "name", "") or ""
        ).strip()
        loc = getattr(event, "location", None) if getattr(event, "location_id", None) else None
        city = getattr(loc, "name", "") or "" if loc else ""
        state_code = ""
        if getattr(event, "state_id", None) and getattr(event, "state", None):
            state_code = getattr(event.state, "code", "") or ""
        elif loc and getattr(loc, "state_id", None) and getattr(loc, "state", None):
            state_code = getattr(loc.state, "code", "") or ""
        if retailer_name or getattr(event, "address", ""):
            s_key, _s_label, _c_key, c_label = store_identity(
                retailer_name,
                getattr(event, "address", "") or "",
                city,
                state_code,
            )
            store_key = s_key
            banner = banner or c_label or retailer_name

    if not store_key and (getattr(reading, "merchant", "") or "").strip():
        addr = (
            (getattr(reading, "address", "") or "").strip()
            or (
                f"#{reading.store_number}"
                if (getattr(reading, "store_number", "") or "").strip()
                else ""
            )
        )
        s_key, _s_label, _c_key, c_label = store_identity(
            reading.merchant,
            addr,
            getattr(reading, "city", "") or "",
            getattr(reading, "state_code", "") or "",
        )
        store_key = s_key
        banner = banner or c_label or reading.merchant

    if not banner:
        banner = (
            (getattr(reading, "merchant", "") or "").strip()
            or (
                getattr(getattr(event, "retailer", None), "name", "") or ""
                if event is not None
                else ""
            )
        )
    return store_key[:200], banner[:150]


def stage_crew_purchase_adjustments_from_reading(reading: Any) -> list[Any]:
    """Idempotently stage ``CrewPurchaseAdjustment`` rows for brand line items on ``reading``.

    Safe to re-run whenever OCR refreshes a ``ReceiptReading``:
    - Deduplicates by ``(receipt_reading, product)`` using deterministic
      ``transaction_ref = "ocr-reading:<reading_id>:product:<product_id>"``.
    - Aggregates multiple line items for the same SKU on one receipt.
    - Updates quantities/dates in place on re-read and prunes stale OCR-staged rows
      if a reading is re-read with fewer brand items or fails OCR.
    - Never mutates or deletes manually created adjustments (``created_by`` set).
    """
    if reading is None or getattr(reading, "pk", None) is None:
        return []

    from events.models import Product
    from pilot.imports import build_product_lookup, normalize_product_key
    from pilot.models import (
        CanonicalVisit,
        CostEvidenceLink,
        CrewPurchaseAdjustment,
    )
    from pilot.pos import monday_of_week
    from pilot.workspaces import ensure_canonical_visit_for_event
    from recaps.models import ReceiptReading

    row = (
        ReceiptReading.objects.select_related(
            "custom_recap_file",
            "custom_recap_file__custom_recap",
            "custom_recap_file__custom_recap__tenant",
            "custom_recap_file__custom_recap__event",
            "custom_recap_file__custom_recap__event__retailer",
            "custom_recap_file__custom_recap__event__location",
            "custom_recap_file__custom_recap__event__location__state",
            "custom_recap_file__custom_recap__event__state",
        )
        .filter(pk=reading.pk)
        .first()
    )
    if row is None:
        return []

    ref_prefix = f"{OCR_CREW_ADJUSTMENT_REF_PREFIX}{row.id}:"

    # If a re-read downgraded this reading out of STATUS_READ, remove stale auto-staged rows only.
    if row.status != ReceiptReading.STATUS_READ:
        CrewPurchaseAdjustment.objects.filter(
            receipt_reading_id=row.id,
            created_by__isnull=True,
            transaction_ref__startswith=ref_prefix,
        ).delete()
        return []

    raw_items = row.line_items if isinstance(row.line_items, list) else []
    brand_items: list[tuple[str, int]] = []
    for item in raw_items:
        if not isinstance(item, dict) or not item.get("isBrand"):
            continue
        units = _parse_positive_qty(item.get("qty"))
        if units <= 0:
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        brand_items.append((name, units))

    if not brand_items:
        CrewPurchaseAdjustment.objects.filter(
            receipt_reading_id=row.id,
            created_by__isnull=True,
            transaction_ref__startswith=ref_prefix,
        ).delete()
        return []

    recap_file = row.custom_recap_file
    recap = getattr(recap_file, "custom_recap", None) if recap_file else None
    tenant = getattr(recap, "tenant", None) if recap else None
    event = getattr(recap, "event", None) if recap else None
    if recap_file is None or recap is None or tenant is None:
        return []

    visit: CanonicalVisit | None = None
    if recap.event_id:
        visit = CanonicalVisit.objects.filter(
            tenant=tenant, event_id=recap.event_id
        ).first()
        if visit is None and event is not None:
            visit = ensure_canonical_visit_for_event(event)
    if visit is None:
        return []

    store_key, retailer_banner = _resolve_store_key_and_banner(
        visit=visit, event=event, reading=row
    )
    if not store_key:
        return []

    event_date = (
        _extract_date(getattr(event, "date", None))
        or _extract_date(getattr(event, "start_time", None))
        or _extract_date(getattr(visit, "visit_date", None))
        or _extract_date(row.receipt_date)
        or timezone.localdate()
    )
    purchase_date = _extract_date(row.receipt_date) or event_date
    week_start = monday_of_week(event_date)

    product_lookup = build_product_lookup(tenant)
    active_products = list(
        Product.objects.filter(tenant=tenant, is_archived=False).order_by("id")[:200]
    )

    recap_lines = RecapLines(SharedNames.for_tenant(tenant.id), [recap.id])

    units_by_product: dict[int, tuple[Product, int]] = {}
    for item_name, units in brand_items:
        prod = _match_brand_product(
            item_name,
            product_lookup=product_lookup,
            active_products=active_products,
            normalize_fn=normalize_product_key,
            recap_lines=recap_lines,
            recap=f"C{recap.id}",
        )
        if prod is None:
            continue
        prev = units_by_product.get(prod.id)
        units_by_product[prod.id] = (prod, (prev[1] if prev else 0) + units)

    cost_line_id = (
        CostEvidenceLink.objects.filter(receipt_reading_id=row.id)
        .values_list("cost_line_id", flat=True)
        .first()
    )

    staged: list[CrewPurchaseAdjustment] = []
    active_refs: set[str] = set()

    with transaction.atomic():
        for prod_id, (prod, total_units) in units_by_product.items():
            tx_ref = f"{ref_prefix}product:{prod_id}"[:120]
            active_refs.add(tx_ref)

            # Never duplicate if a user already manually linked this reading+product.
            manual_existing = CrewPurchaseAdjustment.objects.filter(
                tenant=tenant,
                receipt_reading=row,
                product=prod,
                created_by__isnull=False,
            ).first()
            if manual_existing is not None:
                staged.append(manual_existing)
                continue

            existing_auto = (
                CrewPurchaseAdjustment.objects.filter(
                    tenant=tenant,
                    receipt_reading=row,
                    product=prod,
                    created_by__isnull=True,
                )
                .order_by("id")
                .first()
            )
            if existing_auto is not None:
                existing_auto.canonical_visit = visit
                existing_auto.store_key = store_key
                existing_auto.retailer_banner = retailer_banner
                existing_auto.week_start = week_start
                existing_auto.purchase_date = purchase_date
                existing_auto.units_purchased = total_units
                existing_auto.recap_file = recap_file
                existing_auto.cost_line_id = cost_line_id
                existing_auto.transaction_ref = tx_ref
                existing_auto.save(
                    update_fields=[
                        "canonical_visit",
                        "store_key",
                        "retailer_banner",
                        "week_start",
                        "purchase_date",
                        "units_purchased",
                        "recap_file",
                        "cost_line",
                        "transaction_ref",
                    ]
                )
                # Clean up any accidental duplicate auto rows for same reading+product.
                CrewPurchaseAdjustment.objects.filter(
                    tenant=tenant,
                    receipt_reading=row,
                    product=prod,
                    created_by__isnull=True,
                ).exclude(pk=existing_auto.pk).delete()
                staged.append(existing_auto)
            else:
                adj = CrewPurchaseAdjustment.objects.create(
                    tenant=tenant,
                    canonical_visit=visit,
                    product=prod,
                    store_key=store_key,
                    retailer_banner=retailer_banner,
                    week_start=week_start,
                    purchase_date=purchase_date,
                    units_purchased=total_units,
                    receipt_reading=row,
                    recap_file=recap_file,
                    cost_line_id=cost_line_id,
                    transaction_ref=tx_ref,
                    created_by=None,
                )
                staged.append(adj)

        stale_qs = CrewPurchaseAdjustment.objects.filter(
            tenant=tenant,
            receipt_reading=row,
            created_by__isnull=True,
            transaction_ref__startswith=ref_prefix,
        )
        if active_refs:
            stale_qs = stale_qs.exclude(transaction_ref__in=active_refs)
        stale_qs.delete()

    return staged
