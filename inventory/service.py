"""Business logic for Sample Inventory & Demo Kit Custody."""

from __future__ import annotations

import logging
import math
import secrets
from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from ambassadors.models import Ambassador
from ambassadors.payable_mileage import (
    market_hint_for_event,
    resolve_storage_unit,
    tenant_storage_units,
)
from events.models import Event, Product
from inventory.models import DemoKitCustody, InventoryMovement, StorageStockItem
from tenants.models import Tenant
from utils.db import write_through_a_drop
from utils.mailer import may_have_gone_out
from utils.send_once import claim, ops_day, release

logger = logging.getLogger(__name__)

LOW_STOCK_ALERT_COOLDOWN = timedelta(hours=24)


def _carrier_tracking_url(tracking: str) -> tuple[str, str]:
    """Return ``(carrier, url)`` using ``events.case_drop_proof`` parser when available."""
    raw = (tracking or "").strip()
    if not raw:
        return ("", "")
    try:
        from events.case_drop_proof import parse_carrier_tracking

        parsed = parse_carrier_tracking(raw, allow_raw=True)
        if isinstance(parsed, dict):
            return (
                str(parsed.get("carrier") or ""),
                str(parsed.get("trackingUrl") or parsed.get("url") or ""),
            )
    except Exception:  # noqa: BLE001
        pass
    up = raw.upper().replace(" ", "")
    if up.startswith("1Z"):
        return ("UPS", f"https://www.ups.com/track?tracknum={up}")
    if up.isdigit() and len(up) in (12, 15, 20, 22):
        return ("FedEx", f"https://www.fedex.com/fedextrack/?trknbr={up}")
    return ("", "")


def _ambassador_name(amb: Ambassador | None) -> str:
    if amb is None:
        return ""
    user = getattr(amb, "user", None)
    if user is not None:
        full = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
        if full:
            return full
        email = (getattr(user, "email", "") or "").strip()
        if email:
            return email
    return f"Ambassador #{amb.id}"


def _send_low_stock_alert(item: StorageStockItem) -> bool:
    """Fail-open ops + brand-admin email whenever a stock item crosses into low stock.

    Respects per-user ``NotificationPreference`` opt-out for ``low_stock_alerts``.
    """
    now = timezone.now()
    if (
        item.last_low_stock_alert_at is not None
        and (now - item.last_low_stock_alert_at) < LOW_STOCK_ALERT_COOLDOWN
    ):
        return False

    ops_recipients = [
        addr.strip()
        for addr in (getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", []) or [])
        if isinstance(addr, str) and "@" in addr
    ]
    brand_recipients: list[str] = []
    try:
        from events.distributor_scope import hears_about_brand
        from pilot.models import WorkspaceMembership
        from tenants.models import parse_recipient_emails

        for email in (
            WorkspaceMembership.objects.filter(
                hears_about_brand(),
                tenant_id=item.tenant_id,
                status=WorkspaceMembership.STATUS_ACTIVE,
                workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
            )
            .values_list("user__email", flat=True)
        ):
            if email and "@" in str(email):
                brand_recipients.append(str(email).strip())
        recap_emails = parse_recipient_emails(
            getattr(item.tenant, "recap_recipient_emails", "") or ""
        )
        brand_recipients.extend(recap_emails)
    except Exception:  # noqa: BLE001
        logger.debug("low stock brand recipient lookup skipped", exc_info=True)

    # Deduplicate while preserving order
    seen_low: set[str] = set()
    recipients: list[str] = []
    for addr in [*ops_recipients, *brand_recipients]:
        low = addr.strip().lower()
        if low and "@" in low and low not in seen_low:
            seen_low.add(low)
            recipients.append(addr.strip())

    # Respect NotificationPreference opt-out for low_stock_alerts
    if recipients:
        try:
            from utils.notification_prefs import _muted_lower_any_context

            muted = _muted_lower_any_context("low_stock_alerts", recipients)
            if muted:
                recipients = [r for r in recipients if r.lower() not in muted]
        except Exception:  # noqa: BLE001
            pass

    if not recipients:
        return False

    try:
        from utils.mailer import Envelope, Mailer

        brand = getattr(item.tenant, "name", "Spark")
        subject = f"[Spark Low Stock] {brand} — {item.sku_label} ({item.market})"
        html = (
            f"<p><strong>Low sample stock alert for {brand}</strong></p>"
            f"<p><strong>Market:</strong> {item.market}<br/>"
            f"<strong>SKU / Item:</strong> {item.sku_label}<br/>"
            f"<strong>On hand:</strong> {item.quantity_on_hand} {item.unit_type} "
            f"(threshold: {item.low_stock_threshold})</p>"
            + (
                f"<p><strong>Storage address:</strong> {item.storage_address}</p>"
                if item.storage_address
                else ""
            )
            + "<p>Log an inbound replenishment shipment in Spark Sample Stock before upcoming demos run out of product.</p>"
        )

        class _LowStockMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=subject,
                    html=html,
                    to_emails=recipients,
                )

        # Stamped before it is sent, so two runs cannot both send it.
        before = item.last_low_stock_alert_at
        mine = StorageStockItem.objects.filter(
            Q(last_low_stock_alert_at__isnull=True)
            | Q(last_low_stock_alert_at__lte=now - LOW_STOCK_ALERT_COOLDOWN),
            pk=item.pk,
        ).update(last_low_stock_alert_at=now)
        if not mine:
            return False
        sent = False
        try:
            sent = bool(_LowStockMailer().send_now())
        except Exception as exc:
            sent = may_have_gone_out(exc)
            raise
        finally:
            if sent:
                item.last_low_stock_alert_at = now
            else:
                write_through_a_drop(
                    StorageStockItem.objects.filter(
                        pk=item.pk, last_low_stock_alert_at=now
                    ).update,
                    last_low_stock_alert_at=before,
                )
        return sent
    except Exception:  # noqa: BLE001
        logger.warning("low stock email skipped stock_item=%s", item.id, exc_info=True)
        return False


def _send_kit_return_notice(kit: DemoKitCustody, *, again: bool = True) -> bool:
    """Fail-open email + SMS nudge to the BA holding a kit when return is requested.

    True when one of the two went out, or may have. The daily reminder passes
    ``again=False``: it stays quiet for a kit whose holder heard from us today.
    """
    amb = kit.ambassador
    if amb is None:
        return False
    notice = claim(
        "kit_return",
        f"{kit.pk}:{amb.pk}:{ops_day().isoformat()}",
        tenant_id=getattr(kit, "tenant_id", None),
        again=again,
    )
    if notice is None:
        return False
    brand = getattr(kit.tenant, "name", "Spark")
    ba_name = _ambassador_name(amb)
    due_txt = f" by {kit.return_due_at.isoformat()}" if kit.return_due_at else ""
    sent_any = False

    email = (getattr(getattr(amb, "user", None), "email", "") or "").strip()
    if email:
        try:
            from utils.mailer import Envelope, Mailer

            subject = f"Return requested: {brand} demo kit ({kit.kit_code})"
            html = (
                f"<p>Hi {ba_name},</p>"
                f"<p>Ignite Ops has requested the return of your <strong>{brand}</strong> "
                f"demo kit (<strong>{kit.kit_name}</strong> · <code>{kit.kit_code}</code>){due_txt}.</p>"
                + (f"<p><strong>Notes:</strong> {kit.notes}</p>" if kit.notes else "")
                + "<p>Reply to Ignite Ops if you need a prepaid return label or drop-off storage instructions.</p>"
            )

            class _KitReturnMailer(Mailer):
                def envelope(self) -> Envelope:
                    return Envelope(subject=subject, html=html, to_emails=[email])

            if _KitReturnMailer().send_now():
                sent_any = True
        except Exception as exc:  # noqa: BLE001
            sent_any = may_have_gone_out(exc)
            logger.warning("kit return email skipped kit=%s", kit.id, exc_info=True)

    phone = (getattr(amb, "phone", "") or "").strip()
    if phone and not getattr(amb, "sms_opt_out", False):
        try:
            from ambassadors.shift_sms import (
                normalize_us_phone,
                send_quo_sms,
                sms_configured,
                text_may_have_gone_out,
            )
            from utils.outbound import block_if_suppressed

            to = normalize_us_phone(phone)
            if to and sms_configured() and not block_if_suppressed("sms", "kit-return"):
                body = (
                    f"Ignite Ops: Please return your {brand} demo kit ({kit.kit_code}){due_txt}. "
                    f"Reply if you need a return label. Reply STOP to opt out."
                )
                try:
                    send_quo_sms(to=to, body=body)
                except Exception as exc:
                    sent_any = sent_any or text_may_have_gone_out(exc)
                    raise
                sent_any = True
        except Exception:  # noqa: BLE001
            logger.warning("kit return SMS skipped kit=%s", kit.id, exc_info=True)

    if not sent_any:
        release(notice, "Neither the email nor the text went out.")
    return sent_any


@transaction.atomic
def upsert_storage_stock_item(
    *,
    tenant: Tenant,
    market: str,
    sku_label: str,
    stock_item_uuid: str | None = None,
    product_id: int | None = None,
    storage_address: str | None = None,
    unit_type: str = StorageStockItem.UNIT_CASES,
    quantity_on_hand: int | None = None,
    units_per_case: int = 12,
    low_stock_threshold: int = 5,
    notes: str = "",
    actor=None,
) -> StorageStockItem:
    clean_market = (market or "").strip()
    clean_sku = (sku_label or "").strip()
    if not clean_market:
        raise ValueError("Market is required.")
    if not clean_sku:
        raise ValueError("SKU / item label is required.")

    valid_units = {c[0] for c in StorageStockItem.UNIT_CHOICES}
    clean_unit = (unit_type or StorageStockItem.UNIT_CASES).strip().lower()
    if clean_unit not in valid_units:
        clean_unit = StorageStockItem.UNIT_CASES

    product = None
    if product_id is not None:
        product = Product.objects.filter(id=product_id, tenant=tenant).first()
        if product is None:
            raise ValueError("Selected product does not belong to this brand.")
        if not clean_sku:
            clean_sku = product.name

    resolved_addr = (storage_address or "").strip()
    if not resolved_addr:
        unit_info = resolve_storage_unit(tenant, clean_market)
        if unit_info and unit_info.get("address"):
            resolved_addr = str(unit_info["address"]).strip()

    item: StorageStockItem | None = None
    if stock_item_uuid:
        item = StorageStockItem.objects.select_for_update().filter(
            tenant=tenant, uuid=stock_item_uuid
        ).first()
        if item is None:
            raise ValueError("Stock item not found.")
    else:
        item = StorageStockItem.objects.select_for_update().filter(
            tenant=tenant,
            market__iexact=clean_market,
            sku_label__iexact=clean_sku,
        ).first()

    created = item is None
    if item is None:
        initial_qty = int(quantity_on_hand) if quantity_on_hand is not None else 0
        item = StorageStockItem.objects.create(
            tenant=tenant,
            market=clean_market,
            storage_address=resolved_addr[:300],
            product=product,
            sku_label=clean_sku[:180],
            unit_type=clean_unit,
            quantity_on_hand=initial_qty,
            units_per_case=max(1, int(units_per_case or 12)),
            low_stock_threshold=max(0, int(low_stock_threshold if low_stock_threshold is not None else 5)),
            notes=(notes or "")[:2000],
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
        )
        if initial_qty != 0:
            InventoryMovement.objects.create(
                tenant=tenant,
                stock_item=item,
                movement_type=(
                    InventoryMovement.TYPE_INBOUND
                    if initial_qty > 0
                    else InventoryMovement.TYPE_MANUAL_ADJUST
                ),
                quantity_delta=initial_qty,
                quantity_after=initial_qty,
                note="Initial stock balance",
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
            )
    else:
        prev_qty = int(item.quantity_on_hand)
        item.market = clean_market
        if resolved_addr:
            item.storage_address = resolved_addr[:300]
        if product is not None or product_id is not None:
            item.product = product
        item.sku_label = clean_sku[:180]
        item.unit_type = clean_unit
        item.units_per_case = max(1, int(units_per_case or item.units_per_case or 12))
        item.low_stock_threshold = max(
            0,
            int(
                low_stock_threshold
                if low_stock_threshold is not None
                else item.low_stock_threshold
            ),
        )
        item.notes = (notes or "")[:2000]
        delta = 0
        if quantity_on_hand is not None:
            new_qty = int(quantity_on_hand)
            delta = new_qty - prev_qty
            item.quantity_on_hand = new_qty
        item.save()
        if delta != 0:
            InventoryMovement.objects.create(
                tenant=tenant,
                stock_item=item,
                movement_type=InventoryMovement.TYPE_MANUAL_ADJUST,
                quantity_delta=delta,
                quantity_after=item.quantity_on_hand,
                note="Balance edited in Inventory Hub",
                created_by=actor if getattr(actor, "is_authenticated", False) else None,
            )

    if not created and item.is_low_stock:
        _send_low_stock_alert(item)
    return item


@transaction.atomic
def record_stock_movement(
    *,
    tenant: Tenant,
    stock_item_uuid: str,
    movement_type: str,
    quantity_delta: int,
    tracking_number: str = "",
    note: str = "",
    event: Event | None = None,
    reference_key: str = "",
    actor=None,
) -> tuple[StorageStockItem, InventoryMovement]:
    valid_types = {c[0] for c in InventoryMovement.TYPE_CHOICES}
    clean_type = (movement_type or InventoryMovement.TYPE_MANUAL_ADJUST).strip().lower()
    if clean_type not in valid_types:
        raise ValueError(f"Unknown movement type: {movement_type}")

    delta = int(quantity_delta)
    if delta == 0:
        raise ValueError("Quantity change must be non-zero.")

    # Normalize sign for convenience when callers enter positive numbers for outbound types.
    if clean_type in {
        InventoryMovement.TYPE_RECAP_DECREMENT,
        InventoryMovement.TYPE_TRANSFER_OUT,
        InventoryMovement.TYPE_CASE_DROP,
    } and delta > 0:
        delta = -delta
    elif clean_type in {
        InventoryMovement.TYPE_INBOUND,
        InventoryMovement.TYPE_TRANSFER_IN,
    } and delta < 0:
        delta = abs(delta)

    item = (
        StorageStockItem.objects.select_for_update()
        .filter(tenant=tenant, uuid=stock_item_uuid)
        .first()
    )
    if item is None:
        raise ValueError("Stock item not found.")

    ref = (reference_key or "").strip()[:120]
    if ref:
        existing = InventoryMovement.objects.filter(
            tenant=tenant, reference_key=ref
        ).first()
        if existing is not None:
            return item, existing

    was_low = item.is_low_stock
    new_qty = int(item.quantity_on_hand) + delta
    item.quantity_on_hand = new_qty
    item.save(update_fields=["quantity_on_hand", "updated_at"])

    movement = InventoryMovement.objects.create(
        tenant=tenant,
        stock_item=item,
        movement_type=clean_type,
        quantity_delta=delta,
        quantity_after=new_qty,
        event=event,
        reference_key=ref,
        tracking_number=(tracking_number or "").strip()[:120],
        note=(note or "").strip()[:400],
        created_by=actor if getattr(actor, "is_authenticated", False) else None,
    )

    if item.is_low_stock and (not was_low or delta < 0):
        _send_low_stock_alert(item)
    elif delta < 0:
        # Proactive runway check: alert even before hitting static threshold if
        # scheduled waves will exhaust remaining stock within 2 weeks.
        try:
            runway_map = compute_stock_runway(tenant, [item])
            r_info = runway_map.get(item.id)
            wks = r_info.get("estimated_weeks_of_supply") if r_info else None
            if (
                r_info
                and r_info.get("upcoming_demos_in_market", 0) > 0
                and wks is not None
                and float(wks) <= 2.0
            ):
                _send_low_stock_alert(item)
        except Exception:  # noqa: BLE001
            pass
    return item, movement


@transaction.atomic
def upsert_demo_kit(
    *,
    tenant: Tenant,
    kit_name: str,
    kit_uuid: str | None = None,
    kit_code: str = "",
    contents: str = "",
    market: str = "",
    status: str = DemoKitCustody.STATUS_IN_STORAGE,
    ambassador_id: int | None = None,
    tracking_number: str = "",
    return_due_at: date | None = None,
    notes: str = "",
    actor=None,
) -> DemoKitCustody:
    clean_name = (kit_name or "").strip()
    if not clean_name:
        raise ValueError("Kit name is required.")

    valid_statuses = {c[0] for c in DemoKitCustody.STATUS_CHOICES}
    clean_status = (status or DemoKitCustody.STATUS_IN_STORAGE).strip().lower()
    if clean_status not in valid_statuses:
        raise ValueError(f"Invalid kit status: {status}")

    amb: Ambassador | None = None
    if ambassador_id is not None:
        amb = Ambassador.objects.select_related("user").filter(id=ambassador_id).first()
        if amb is None:
            raise ValueError("Selected ambassador not found.")

    if clean_status in DemoKitCustody.ACTIVE_BA_HOLD_STATUSES and amb is None:
        raise ValueError("Assign a Brand Ambassador for shipped/held/return-requested kits.")
    if clean_status in {DemoKitCustody.STATUS_IN_STORAGE, DemoKitCustody.STATUS_RETIRED}:
        amb = None

    clean_tracking = (tracking_number or "").strip()[:120]
    carrier, _ = _carrier_tracking_url(clean_tracking)
    now = timezone.now()

    kit: DemoKitCustody | None = None
    if kit_uuid:
        kit = (
            DemoKitCustody.objects.select_for_update()
            .filter(tenant=tenant, uuid=kit_uuid)
            .first()
        )
        if kit is None:
            raise ValueError("Demo kit not found.")

    prev_status = kit.status if kit else ""
    if kit is None:
        code = (kit_code or "").strip().upper()[:64]
        if not code:
            prefix = "".join(ch for ch in (tenant.name or "KIT").upper() if ch.isalnum())[:4] or "KIT"
            code = f"{prefix}-{secrets.token_hex(2).upper()}"
        kit = DemoKitCustody.objects.create(
            tenant=tenant,
            kit_code=code,
            kit_name=clean_name[:160],
            contents=(contents or "").strip()[:2000],
            market=(market or "").strip()[:120],
            status=clean_status,
            ambassador=amb,
            tracking_number=clean_tracking,
            carrier=carrier[:32],
            assigned_at=now if amb is not None else None,
            confirmed_at=now if clean_status == DemoKitCustody.STATUS_WITH_BA else None,
            return_due_at=return_due_at,
            notes=(notes or "").strip()[:2000],
            created_by=actor if getattr(actor, "is_authenticated", False) else None,
        )
    else:
        if kit_code and kit_code.strip():
            kit.kit_code = kit_code.strip().upper()[:64]
        kit.kit_name = clean_name[:160]
        kit.contents = (contents or "").strip()[:2000]
        kit.market = (market or "").strip()[:120]
        kit.status = clean_status
        if amb is not None and amb.id != kit.ambassador_id:
            kit.assigned_at = now
        kit.ambassador = amb
        if clean_status == DemoKitCustody.STATUS_WITH_BA and kit.confirmed_at is None:
            kit.confirmed_at = now
        if clean_status == DemoKitCustody.STATUS_IN_STORAGE:
            kit.confirmed_at = None
            kit.return_due_at = None
        else:
            kit.return_due_at = return_due_at
        kit.tracking_number = clean_tracking
        kit.carrier = carrier[:32]
        kit.notes = (notes or "").strip()[:2000]
        kit.save()

    if (
        clean_status == DemoKitCustody.STATUS_RETURN_REQUESTED
        and prev_status != DemoKitCustody.STATUS_RETURN_REQUESTED
    ):
        _send_kit_return_notice(kit)
    return kit


@transaction.atomic
def update_demo_kit_custody(
    *,
    tenant: Tenant,
    kit_uuid: str,
    status: str,
    ambassador_id: int | None = None,
    tracking_number: str | None = None,
    return_due_at: date | None = None,
    notes: str | None = None,
) -> DemoKitCustody:
    kit = (
        DemoKitCustody.objects.select_for_update()
        .filter(tenant=tenant, uuid=kit_uuid)
        .first()
    )
    if kit is None:
        raise ValueError("Demo kit not found.")

    valid_statuses = {c[0] for c in DemoKitCustody.STATUS_CHOICES}
    clean_status = (status or "").strip().lower()
    if clean_status not in valid_statuses:
        raise ValueError(f"Invalid kit status: {status}")

    prev_status = kit.status
    now = timezone.now()

    if ambassador_id is not None:
        amb = Ambassador.objects.select_related("user").filter(id=ambassador_id).first()
        if amb is None:
            raise ValueError("Selected ambassador not found.")
        if kit.ambassador_id != amb.id:
            kit.assigned_at = now
        kit.ambassador = amb

    if clean_status in DemoKitCustody.ACTIVE_BA_HOLD_STATUSES and kit.ambassador_id is None:
        raise ValueError("Assign a Brand Ambassador first.")

    if clean_status in {DemoKitCustody.STATUS_IN_STORAGE, DemoKitCustody.STATUS_RETIRED}:
        kit.ambassador = None
        kit.confirmed_at = None
        kit.return_due_at = None
    elif clean_status == DemoKitCustody.STATUS_WITH_BA:
        kit.confirmed_at = now
        if kit.assigned_at is None:
            kit.assigned_at = now
    elif clean_status == DemoKitCustody.STATUS_SHIPPED:
        if kit.assigned_at is None:
            kit.assigned_at = now

    if tracking_number is not None:
        clean_tracking = tracking_number.strip()[:120]
        kit.tracking_number = clean_tracking
        carrier, _ = _carrier_tracking_url(clean_tracking)
        kit.carrier = carrier[:32]
    if return_due_at is not None and clean_status not in {
        DemoKitCustody.STATUS_IN_STORAGE,
        DemoKitCustody.STATUS_RETIRED,
    }:
        kit.return_due_at = return_due_at
    if notes is not None:
        kit.notes = notes.strip()[:2000]

    kit.status = clean_status
    kit.save()

    if (
        clean_status == DemoKitCustody.STATUS_RETURN_REQUESTED
        and prev_status != DemoKitCustody.STATUS_RETURN_REQUESTED
    ):
        _send_kit_return_notice(kit)
    return kit


def active_kit_holders_for_tenant(
    tenant_id: int, ambassador_ids: list[int] | set[int]
) -> dict[int, list[str]]:
    """Return ``{ambassador_id: ["LD-ATX-01 · Canopy Kit", ...]}`` for active kit holders."""
    ids = [int(aid) for aid in ambassador_ids if aid is not None]
    if not tenant_id or not ids:
        return {}
    out: dict[int, list[str]] = {}
    rows = DemoKitCustody.objects.filter(
        tenant_id=tenant_id,
        ambassador_id__in=ids,
        status__in=DemoKitCustody.ACTIVE_BA_HOLD_STATUSES,
    ).values_list("ambassador_id", "kit_code", "kit_name")
    for amb_id, code, name in rows:
        if amb_id is None:
            continue
        label = f"{code} · {name}" if code else name
        out.setdefault(int(amb_id), []).append(label)
    return out


def _match_stock_items_for_market(tenant: Tenant, event: Event) -> list[StorageStockItem]:
    """Find ``StorageStockItem`` rows matching the event's storage unit or market name."""
    items = list(
        StorageStockItem.objects.select_related("product", "tenant").filter(tenant=tenant)
    )
    if not items:
        return []

    hint = market_hint_for_event(event)
    unit = resolve_storage_unit(tenant, hint)
    target_markets: list[str] = []
    if unit and unit.get("market"):
        target_markets.append(str(unit["market"]).strip().lower())
    if hint:
        target_markets.append(hint.strip().lower())

    matched: list[StorageStockItem] = []
    for item in items:
        mkt = (item.market or "").strip().lower()
        if not mkt:
            continue
        if any(mkt == t or mkt in t or t in mkt for t in target_markets if t):
            matched.append(item)
        else:
            # City token fallback (e.g. "Austin" in "123 Congress Ave, Austin, TX")
            city = mkt.split(",")[0].strip()
            if len(city) >= 4 and hint and city in hint.lower():
                matched.append(item)
    return matched


def decrement_stock_for_approved_recap(recap, *, is_custom: bool) -> int:
    """Best-effort, idempotent stock auto-decrement when a recap is approved.

    Matches the event's market storage stock rows against sampled SKUs (or total
    samples fallback when only one market stock row exists). Never raises so
    inventory errors can never block recap approval.
    """
    try:
        event = getattr(recap, "event", None)
        if event is None or not getattr(event, "tenant_id", None):
            return 0
        tenant = getattr(event, "tenant", None) or Tenant.objects.filter(
            id=event.tenant_id
        ).first()
        if tenant is None:
            return 0

        market_items = _match_stock_items_for_market(tenant, event)
        if not market_items:
            return 0

        # Gather per-product sampled counts from recap rows.
        samples_by_product: dict[int, int] = {}
        total_samples = 0
        if is_custom:
            from recaps.models import CustomRecapProductSample

            for prod_id, qty in CustomRecapProductSample.objects.filter(
                custom_recap_id=recap.id
            ).values_list("product_id", "quantity"):
                q = int(qty or 0)
                if q > 0:
                    total_samples += q
                    if prod_id:
                        samples_by_product[int(prod_id)] = (
                            samples_by_product.get(int(prod_id), 0) + q
                        )
            if total_samples == 0:
                try:
                    from recaps.types import _samples_given_from_fields

                    total_samples = int(
                        _samples_given_from_fields(getattr(recap, "fields", None)) or 0
                    )
                except Exception:  # noqa: BLE001
                    total_samples = 0
        else:
            from recaps.models import ProductSamples

            for prod_id, qty in ProductSamples.objects.filter(
                recap_id=recap.id
            ).values_list("product_id", "quantity"):
                q = int(qty or 0)
                if q > 0:
                    total_samples += q
                    if prod_id:
                        samples_by_product[int(prod_id)] = (
                            samples_by_product.get(int(prod_id), 0) + q
                        )
            if total_samples == 0:
                total_samples = int(getattr(recap, "samples_distributed", 0) or 0)

        if total_samples <= 0:
            return 0

        recap_kind = "custom_recap" if is_custom else "recap"
        decremented = 0

        for item in market_items:
            consumed_units = 0
            if item.product_id and item.product_id in samples_by_product:
                consumed_units = samples_by_product[item.product_id]
            elif len(market_items) == 1 and not samples_by_product:
                consumed_units = total_samples
            if consumed_units <= 0:
                continue

            if item.unit_type == StorageStockItem.UNIT_CASES:
                upc = max(1, int(item.units_per_case or 12))
                delta = -max(1, int(math.ceil(consumed_units / float(upc))))
            else:
                delta = -consumed_units

            ref_key = f"{recap_kind}:{recap.id}:stock:{item.id}"
            try:
                _, mov = record_stock_movement(
                    tenant=tenant,
                    stock_item_uuid=str(item.uuid),
                    movement_type=InventoryMovement.TYPE_RECAP_DECREMENT,
                    quantity_delta=delta,
                    event=event,
                    reference_key=ref_key,
                    note=f"Auto-decremented from approved {recap_kind.replace('_', ' ')} ({consumed_units} sampled)",
                )
                if mov.quantity_delta < 0:
                    decremented += 1
            except IntegrityError:
                continue
        return decremented
    except Exception:  # noqa: BLE001
        logger.warning(
            "inventory auto-decrement skipped recap=%s custom=%s",
            getattr(recap, "id", None),
            is_custom,
            exc_info=True,
        )
        return 0


def compute_stock_runway(
    tenant: Tenant,
    stock_items: list[StorageStockItem],
    *,
    today: date | None = None,
) -> dict[int, dict[str, Any]]:
    """Estimate upcoming demo demand, weeks of supply, and projected runout date
    for each stock item from upcoming scheduled events + historical burn rate."""
    if not stock_items:
        return {}
    ref_today = today or timezone.localdate()
    horizon_end = ref_today + timedelta(days=60)

    # Upcoming events in next 60 days for this brand
    upcoming_events = list(
        Event.objects.filter(
            tenant=tenant,
            date__date__gte=ref_today,
            date__date__lte=horizon_end,
        )
        .exclude(request__deleted_at__isnull=False)
        .select_related("location", "state", "request")
        .order_by("date")[:400]
    )

    # Historical average burn per demo per stock item (from recent recap_decrement movements)
    burn_by_item: dict[int, list[int]] = {}
    for sid, delta in (
        InventoryMovement.objects.filter(
            tenant=tenant,
            stock_item_id__in=[s.id for s in stock_items],
            movement_type=InventoryMovement.TYPE_RECAP_DECREMENT,
            quantity_delta__lt=0,
        )
        .order_by("-created_at")
        .values_list("stock_item_id", "quantity_delta")[:500]
    ):
        burn_by_item.setdefault(int(sid), []).append(abs(int(delta)))

    # Map each upcoming event to matching market stock items
    event_dates_by_item: dict[int, list[date]] = {s.id: [] for s in stock_items}
    for ev in upcoming_events:
        ev_dt = getattr(ev, "date", None)
        ev_day = ev_dt.date() if hasattr(ev_dt, "date") else ev_dt
        if not isinstance(ev_day, date):
            continue
        hint = (market_hint_for_event(ev) or "").strip().lower()
        for item in stock_items:
            mkt = (item.market or "").strip().lower()
            if not mkt:
                continue
            city = mkt.split(",")[0].strip()
            if hint and (mkt == hint or mkt in hint or hint in mkt or (len(city) >= 4 and city in hint)):
                event_dates_by_item[item.id].append(ev_day)

    runway: dict[int, dict[str, Any]] = {}
    for item in stock_items:
        ev_days = sorted(event_dates_by_item.get(item.id, []))
        upcoming_count = len(ev_days)
        hist = burn_by_item.get(item.id, [])
        if hist:
            per_demo = sum(hist) / len(hist)
        elif item.unit_type == StorageStockItem.UNIT_CASES:
            per_demo = 1.5
        else:
            per_demo = float(max(12, int(item.units_per_case or 12)))

        est_needed = round(upcoming_count * per_demo, 1)
        qty = max(0, int(item.quantity_on_hand))
        weeks_of_supply: float | None = None
        runout_date: str | None = None

        if upcoming_count > 0 and per_demo > 0:
            # Weekly burn rate over the 60-day (~8.57-week) horizon
            weekly_burn = (upcoming_count * per_demo) / (60.0 / 7.0)
            if weekly_burn > 0:
                weeks_of_supply = round(qty / weekly_burn, 1)
            # Walk scheduled event dates chronologically to find exact runout event
            remaining = float(qty)
            for d in ev_days:
                remaining -= per_demo
                if remaining <= 0:
                    runout_date = d.isoformat()
                    break
            if runout_date is None and weeks_of_supply is not None and weeks_of_supply <= 26:
                runout_date = (ref_today + timedelta(days=int(round(weeks_of_supply * 7)))).isoformat()

        runway[item.id] = {
            "upcoming_demos_in_market": upcoming_count,
            "estimated_cases_needed": est_needed,
            "estimated_weeks_of_supply": weeks_of_supply,
            "projected_runout_date": runout_date,
        }
    return runway


def build_inventory_workspace(tenant: Tenant) -> dict[str, Any]:
    """Assemble stock items, recent movements, kits, runway forecasts, and storage units."""

    def _compute() -> dict[str, Any]:
        stock_items = list(
            StorageStockItem.objects.select_related("product")
            .filter(tenant=tenant)
            .order_by("market", "sku_label", "id")
        )
        movements = list(
            InventoryMovement.objects.select_related("stock_item", "event", "created_by")
            .filter(tenant=tenant)
            .order_by("-created_at", "-id")[:60]
        )
        kits = list(
            DemoKitCustody.objects.select_related("ambassador", "ambassador__user", "last_event")
            .filter(tenant=tenant)
            .order_by("-updated_at", "-id")
        )
        storage_units = tenant_storage_units(tenant)
        runway_by_item = compute_stock_runway(tenant, stock_items)

        low_stock_count = sum(1 for s in stock_items if s.is_low_stock)
        total_cases_on_hand = sum(
            max(0, int(s.quantity_on_hand))
            for s in stock_items
            if s.unit_type == StorageStockItem.UNIT_CASES
        )
        active_ba_kits = sum(
            1 for k in kits if k.status in DemoKitCustody.ACTIVE_BA_HOLD_STATUSES
        )
        return_pending_kits = sum(
            1 for k in kits if k.status == DemoKitCustody.STATUS_RETURN_REQUESTED
        )

        return {
            "tenant": tenant,
            "stock_items": stock_items,
            "runway_by_item": runway_by_item,
            "movements": movements,
            "kits": kits,
            "storage_units": storage_units,
            "low_stock_count": low_stock_count,
            "total_cases_on_hand": total_cases_on_hand,
            "active_ba_kits": active_ba_kits,
            "return_pending_kits": return_pending_kits,
        }

    tenant_id = getattr(tenant, "id", None)
    if tenant_id is not None:
        from recaps.report_cache import cached_tenant_report

        return cached_tenant_report(
            "inventory_workspace",
            int(tenant_id),
            {"tenant_id": int(tenant_id)},
            _compute,
            ttl=180,
            domain="core_recaps",
        )
    return _compute()


def decrement_stock_for_case_drop(req) -> int:
    """Idempotently decrement market sample stock when a store confirms a Case Drop QR.

    Uses `reference_key = f"case_drop:{req.id}:stock:{item.id}"` so duplicate
    confirmations never double-decrement. Returns the count of stock items updated.
    """
    try:
        tenant = getattr(req, "tenant", None)
        if tenant is None:
            return 0
        items = list(
            StorageStockItem.objects.filter(tenant=tenant).select_related("product")
        )
        if not items:
            return 0

        # Determine requested cases (default 1 when confirmed without explicit count).
        cases_qty = 1
        raw_cases = getattr(req, "cases_to_be_shipped", None)
        if raw_cases is not None and str(raw_cases).strip():
            try:
                from events.activation_plans import _parse_int_cases

                parsed = _parse_int_cases(raw_cases)
                if parsed and parsed > 0:
                    cases_qty = int(parsed)
            except Exception:  # noqa: BLE001
                try:
                    cases_qty = max(1, int(str(raw_cases).strip().split()[0]))
                except Exception:  # noqa: BLE001
                    cases_qty = 1

        # Narrow by market / state if matching rows exist.
        loc = getattr(req, "location", None)
        state = getattr(req, "state", None)
        hints = [
            (getattr(loc, "name", "") or "").strip().lower(),
            (getattr(state, "code", "") or "").strip().lower(),
            (getattr(state, "name", "") or "").strip().lower(),
            (getattr(req, "address", "") or "").strip().lower(),
        ]
        hints = [h for h in hints if h]

        matched_market = [
            it
            for it in items
            if it.market
            and any(it.market.strip().lower() in h or h in it.market.strip().lower() for h in hints)
        ]
        candidates = matched_market or (items if len(items) == 1 else [])
        if not candidates:
            return 0

        req_prod_ids = set(
            req.request_product.exclude(product_id__isnull=True).values_list(
                "product_id", flat=True
            )
            if hasattr(req, "request_product")
            else []
        )
        if req_prod_ids:
            candidates = [it for it in candidates if it.product_id in req_prod_ids]
            if not candidates:
                untyped = [it for it in matched_market if it.product_id is None]
                candidates = untyped if len(untyped) == 1 else []
        elif len(candidates) > 1:
            untyped = [it for it in matched_market if it.product_id is None]
            candidates = untyped if len(untyped) == 1 else []
        if not candidates:
            return 0

        store_label = (
            (req.retailer.name if getattr(req, "retailer_id", None) and req.retailer else "")
            or getattr(req, "retailer_name", "")
            or getattr(req, "name", "")
            or "store"
        )
        decremented = 0
        for item in candidates:
            delta = (
                -cases_qty
                if item.unit_type == StorageStockItem.UNIT_CASES
                else -(cases_qty * max(1, int(item.units_per_case or 12)))
            )
            ref_key = f"case_drop:{req.id}:stock:{item.id}"
            try:
                _, mov = record_stock_movement(
                    tenant=tenant,
                    stock_item_uuid=str(item.uuid),
                    movement_type=InventoryMovement.TYPE_CASE_DROP,
                    quantity_delta=delta,
                    reference_key=ref_key,
                    note=f"Auto-decremented from Case Drop delivery at {store_label} ({cases_qty} case{'s' if cases_qty != 1 else ''})",
                )
                if mov.quantity_delta < 0:
                    decremented += 1
            except IntegrityError:
                continue
        return decremented
    except Exception:  # noqa: BLE001
        logger.warning(
            "case drop stock decrement skipped request=%s",
            getattr(req, "id", None),
            exc_info=True,
        )
        return 0


def send_overdue_kit_return_reminders(
    *, days_ahead: int = 0, dry_run: bool = False
) -> dict[str, int]:
    """Notify BAs holding demo kits whose `return_due_at` is past due (or due within
    `days_ahead`), at most once a day per kit."""
    today = timezone.localdate()
    cutoff = today + timedelta(days=max(0, int(days_ahead)))
    kits = list(
        DemoKitCustody.objects.select_related("tenant", "ambassador", "ambassador__user")
        .filter(
            status__in=DemoKitCustody.ACTIVE_BA_HOLD_STATUSES,
            return_due_at__isnull=False,
            return_due_at__lte=cutoff,
            ambassador__isnull=False,
        )
        .order_by("return_due_at", "id")
    )
    notified = 0
    for kit in kits:
        if dry_run:
            notified += 1
            continue
        if _send_kit_return_notice(kit, again=False):
            notified += 1
    return {"checked": len(kits), "notified": notified}


def send_low_runway_stock_alerts(
    *, max_weeks: float = 2.0, dry_run: bool = False
) -> dict[str, int]:
    """Proactively alert brands/ops when projected stock runway falls to `<= max_weeks`
    ahead of upcoming scheduled demos (respects 24h cooldown per item)."""
    stock_items = list(
        StorageStockItem.objects.select_related("tenant", "product").order_by(
            "tenant_id", "market", "id"
        )
    )
    by_tenant: dict[int, list[StorageStockItem]] = {}
    for item in stock_items:
        by_tenant.setdefault(item.tenant_id, []).append(item)

    checked = 0
    alerted = 0
    for _tid, items in by_tenant.items():
        tenant = items[0].tenant
        runway_map = compute_stock_runway(tenant, items)
        for item in items:
            checked += 1
            r_info = runway_map.get(item.id) or {}
            wks = r_info.get("estimated_weeks_of_supply")
            upcoming = int(r_info.get("upcoming_demos_in_market") or 0)
            at_risk = item.is_low_stock or (
                upcoming > 0 and wks is not None and float(wks) <= float(max_weeks)
            )
            if not at_risk:
                continue
            if dry_run:
                alerted += 1
                continue
            if _send_low_stock_alert(item):
                alerted += 1
    return {"checked": checked, "alerted": alerted}
