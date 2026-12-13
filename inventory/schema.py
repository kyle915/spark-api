"""GraphQL queries & mutations for Sample Inventory and Demo Kit Custody."""

from __future__ import annotations

from datetime import date
from html import escape
import logging
from typing import Any, List
import uuid as uuid_lib

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from ambassadors.payable_mileage import resolve_storage_unit
from events.distributor_scope import user_distributor_ids
from inventory.models import DemoKitCustody, InventoryMovement, StorageStockItem
from inventory.service import (
    _ambassador_name,
    _carrier_tracking_url,
    build_inventory_workspace,
    compute_stock_runway,
    record_stock_movement,
    update_demo_kit_custody,
    upsert_demo_kit,
    upsert_storage_stock_item,
)
from pilot.models import WorkspaceAuditLog
from recaps.data_portability import is_provider_agency_only_user
from recaps.explain_schema import _scope
from recaps.report_cache import bump_tenant_report_cache
from tenants.models import Tenant
from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated
from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email

logger = logging.getLogger(__name__)


@strawberry.type
class StorageUnitPresetDto:
    market: str
    address: str


@strawberry.type
class StorageStockItemDto:
    id: strawberry.ID
    uuid: str
    market: str
    storage_address: str
    product_id: strawberry.ID | None
    product_name: str | None
    sku_label: str
    unit_type: str
    quantity_on_hand: int
    units_per_case: int
    low_stock_threshold: int
    is_low_stock: bool
    notes: str
    last_low_stock_alert_at: str | None
    updated_at: str
    upcoming_demos_in_market: int = 0
    estimated_cases_needed: float = 0.0
    estimated_weeks_of_supply: float | None = None
    projected_runout_date: str | None = None


@strawberry.type
class InventoryMovementDto:
    id: strawberry.ID
    uuid: str
    stock_item_uuid: str
    market: str
    sku_label: str
    movement_type: str
    quantity_delta: int
    quantity_after: int
    event_name: str | None
    tracking_number: str
    tracking_url: str
    note: str
    actor_name: str
    created_at: str


@strawberry.type
class DemoKitCustodyDto:
    id: strawberry.ID
    uuid: str
    kit_code: str
    kit_name: str
    contents: str
    market: str
    status: str
    ambassador_id: strawberry.ID | None
    ambassador_name: str
    ambassador_email: str
    ambassador_phone: str
    tracking_number: str
    carrier: str
    tracking_url: str
    assigned_at: str | None
    confirmed_at: str | None
    return_due_at: str | None
    notes: str
    updated_at: str


@strawberry.type
class InventoryWorkspaceDto:
    tenant_id: strawberry.ID
    tenant_name: str
    can_manage: bool
    low_stock_count: int
    total_cases_on_hand: int
    active_ba_kits: int
    return_pending_kits: int
    storage_units: List[StorageUnitPresetDto]
    stock_items: List[StorageStockItemDto]
    recent_movements: List[InventoryMovementDto]
    kits: List[DemoKitCustodyDto]


@strawberry.type
class InventoryActionPayload:
    ok: bool
    message: str
    stock_item: StorageStockItemDto | None = None
    kit: DemoKitCustodyDto | None = None


def _stock_dto(item: StorageStockItem, runway: dict | None = None) -> StorageStockItemDto:
    rw = runway or {}
    return StorageStockItemDto(
        id=strawberry.ID(str(item.id)),
        uuid=str(item.uuid),
        market=item.market,
        storage_address=item.storage_address or "",
        product_id=strawberry.ID(str(item.product_id)) if item.product_id else None,
        product_name=item.product.name if item.product_id and item.product else None,
        sku_label=item.sku_label,
        unit_type=item.unit_type,
        quantity_on_hand=int(item.quantity_on_hand),
        units_per_case=int(item.units_per_case),
        low_stock_threshold=int(item.low_stock_threshold),
        is_low_stock=bool(item.is_low_stock),
        notes=item.notes or "",
        last_low_stock_alert_at=(
            item.last_low_stock_alert_at.isoformat()
            if item.last_low_stock_alert_at
            else None
        ),
        updated_at=item.updated_at.isoformat(),
        upcoming_demos_in_market=int(rw.get("upcoming_demos_in_market") or 0),
        estimated_cases_needed=float(rw.get("estimated_cases_needed") or 0.0),
        estimated_weeks_of_supply=rw.get("estimated_weeks_of_supply"),
        projected_runout_date=rw.get("projected_runout_date"),
    )


def _movement_dto(mov: InventoryMovement, *, is_staff: bool = True) -> InventoryMovementDto:
    _, track_url = _carrier_tracking_url(mov.tracking_number or "")
    actor = mov.created_by
    actor_name = ""
    if mov.movement_type == InventoryMovement.TYPE_RECAP_DECREMENT:
        actor_name = "Recap auto-sync"
    elif not is_staff:
        # Never expose staff/BA emails or personal identifiers on client portal views.
        if actor is not None:
            is_brand_actor = not bool(getattr(actor, "is_staff", False))
            actor_name = "Brand team" if is_brand_actor else "Ignite Ops"
    elif actor is not None:
        actor_name = (
            f"{getattr(actor, 'first_name', '') or ''} {getattr(actor, 'last_name', '') or ''}".strip()
            or getattr(actor, "email", "")
            or ""
        )
    return InventoryMovementDto(
        id=strawberry.ID(str(mov.id)),
        uuid=str(mov.uuid),
        stock_item_uuid=str(mov.stock_item.uuid),
        market=mov.stock_item.market,
        sku_label=mov.stock_item.sku_label,
        movement_type=mov.movement_type,
        quantity_delta=int(mov.quantity_delta),
        quantity_after=int(mov.quantity_after),
        event_name=mov.event.name if mov.event_id and mov.event else None,
        tracking_number=mov.tracking_number or "",
        tracking_url=track_url,
        note=mov.note or "",
        actor_name=actor_name,
        created_at=mov.created_at.isoformat(),
    )


def _kit_dto(kit: DemoKitCustody, *, is_staff: bool = True) -> DemoKitCustodyDto:
    carrier, track_url = _carrier_tracking_url(kit.tracking_number or "")
    amb = kit.ambassador
    return DemoKitCustodyDto(
        id=strawberry.ID(str(kit.id)),
        uuid=str(kit.uuid),
        kit_code=kit.kit_code,
        kit_name=kit.kit_name,
        contents=kit.contents or "",
        market=kit.market or "",
        status=kit.status,
        ambassador_id=(
            strawberry.ID(str(kit.ambassador_id))
            if is_staff and kit.ambassador_id
            else None
        ),
        ambassador_name=(
            _ambassador_name(amb)
            if is_staff
            else ("Assigned in field" if kit.ambassador_id else "")
        ),
        ambassador_email=(
            (getattr(getattr(amb, "user", None), "email", "") or "")
            if is_staff and amb is not None
            else ""
        ),
        ambassador_phone=(
            (getattr(amb, "phone", "") or "")
            if is_staff and amb is not None
            else ""
        ),
        tracking_number=kit.tracking_number or "",
        carrier=kit.carrier or carrier,
        tracking_url=track_url,
        assigned_at=kit.assigned_at.isoformat() if kit.assigned_at else None,
        confirmed_at=kit.confirmed_at.isoformat() if kit.confirmed_at else None,
        return_due_at=kit.return_due_at.isoformat() if kit.return_due_at else None,
        notes=kit.notes or "",
        updated_at=kit.updated_at.isoformat(),
    )


def _parse_optional_date(raw: str | None) -> date | None:
    if not raw or not str(raw).strip():
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError as exc:
        raise ValueError("Date must be YYYY-MM-DD.") from exc


def _lookup_stock_item_for_restock(
    stock_item_id: str, *, tenant_id: int | None = None
) -> StorageStockItem | None:
    raw = str(stock_item_id or "").strip()
    if not raw:
        return None
    qs = StorageStockItem.objects.select_related("tenant", "product")
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    try:
        parsed_uuid = uuid_lib.UUID(raw)
        return qs.filter(uuid=parsed_uuid).first()
    except (ValueError, AttributeError):
        pass
    try:
        pk = resolve_id_to_int(raw)
    except Exception:  # noqa: BLE001
        return None
    return qs.filter(id=pk).first()


def _send_restock_shipment_email(
    *,
    item: StorageStockItem,
    recipient_email: str,
    cases_requested: int,
    storage_address: str,
    runway: dict[str, Any],
    notes: str,
    actor=None,
) -> bool:
    brand_name = (getattr(item.tenant, "name", None) or "Spark Brand").strip()
    unit_label = item.unit_type or StorageStockItem.UNIT_CASES
    upcoming_demos = int(runway.get("upcoming_demos_in_market") or 0)
    est_cases = runway.get("estimated_cases_needed")
    est_weeks = runway.get("estimated_weeks_of_supply")
    runout_date = runway.get("projected_runout_date")

    runway_parts: list[str] = [f"{upcoming_demos} upcoming scheduled demo(s) in {item.market}"]
    if est_cases:
        runway_parts.append(f"~{est_cases} cases estimated demand")
    if est_weeks is not None:
        runway_parts.append(f"~{est_weeks} weeks of supply on hand")
    if runout_date:
        runway_parts.append(f"projected runout {runout_date}")
    runway_summary = " · ".join(runway_parts)

    actor_email = (getattr(actor, "email", "") or "").strip()
    actor_name = (
        f"{getattr(actor, 'first_name', '') or ''} {getattr(actor, 'last_name', '') or ''}".strip()
        or actor_email
        or "Brand team"
    )
    headers: dict[str, str] = {}
    if actor_email and "@" in actor_email and not is_placeholder_recipient_email(actor_email):
        headers["Reply-To"] = actor_email

    subject = (
        f"[Restock Shipment Request] {brand_name} — "
        f"{cases_requested} {unit_label} of {item.sku_label} ({item.market})"
    )
    qty_detail = f"{cases_requested} {unit_label}"
    if unit_label == StorageStockItem.UNIT_CASES and item.units_per_case:
        qty_detail += f" ({item.units_per_case} units/case)"

    rows = [
        ("Brand", brand_name),
        ("SKU / Item", item.sku_label),
        ("Market", item.market),
        ("Requested shipment", qty_detail),
        (
            "Current on-hand",
            f"{int(item.quantity_on_hand)} {unit_label} (low-stock threshold: {int(item.low_stock_threshold)})",
        ),
        ("Upcoming demos & runway", runway_summary),
        (
            "Ship-to storage address",
            storage_address or "Confirm ship-to storage address with Ignite Ops",
        ),
        ("Requested by", actor_name),
    ]
    rows_html = "".join(
        f"<tr><td style='padding:6px 14px 6px 0;color:#52524e'><strong>{escape(k)}</strong></td>"
        f"<td style='padding:6px 0'>{escape(v)}</td></tr>"
        for k, v in rows
    )
    notes_html = (
        f"<p style='margin-top:14px;padding:12px 14px;background:#f7f7f4;border-radius:8px;white-space:pre-wrap'>"
        f"<strong>Notes:</strong><br/>{escape(notes)}</p>"
        if notes
        else ""
    )
    html = (
        "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;color:#14160f;line-height:1.5'>"
        f"<h2 style='margin:0 0 8px'>Sample restock shipment request · {escape(brand_name)}</h2>"
        "<p style='margin:0 0 14px;color:#52524e'>Please coordinate a replenishment shipment for upcoming field demos.</p>"
        f"<table style='border-collapse:collapse;font-size:14px'>{rows_html}</table>"
        f"{notes_html}"
        "</div>"
    )

    class _RestockRequestMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(
                subject=subject,
                html=html,
                to_emails=[recipient_email],
                headers=headers,
            )

    try:
        return bool(_RestockRequestMailer().send())
    except Exception:  # noqa: BLE001 — audit log still records the request
        logger.warning(
            "restock shipment email failed stock_item=%s recipient=%s",
            item.id,
            recipient_email,
            exc_info=True,
        )
        return False


def execute_restock_shipment_request(
    *,
    item: StorageStockItem,
    recipient_email: str,
    cases_requested: int,
    notes: str = "",
    actor=None,
) -> tuple[bool, str, dict[str, Any], WorkspaceAuditLog]:
    """Validate, email the warehouse/3PL/distributor, and audit-log a restock request."""
    clean_email = (recipient_email or "").strip()
    try:
        validate_email(clean_email)
    except ValidationError as exc:
        raise ValueError("Enter a valid warehouse, 3PL, or distributor email address.") from exc
    if is_placeholder_recipient_email(clean_email):
        raise ValueError("Enter a real warehouse, 3PL, or distributor email address.")

    qty = int(cases_requested or 0)
    if qty <= 0 or qty > 10000:
        raise ValueError("Enter a positive shipment quantity (1–10,000).")

    clean_notes = (notes or "").strip()[:1000]
    runway_map = compute_stock_runway(item.tenant, [item])
    runway = runway_map.get(item.id) or {}

    storage_addr = (item.storage_address or "").strip()
    if not storage_addr:
        unit_info = resolve_storage_unit(item.tenant, item.market)
        if unit_info and unit_info.get("address"):
            storage_addr = str(unit_info["address"]).strip()

    email_sent = _send_restock_shipment_email(
        item=item,
        recipient_email=clean_email,
        cases_requested=qty,
        storage_address=storage_addr,
        runway=runway,
        notes=clean_notes,
        actor=actor,
    )

    audit_row = WorkspaceAuditLog.objects.create(
        tenant=item.tenant,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        category="inventory_restock",
        action="restock_requested",
        target_type="StorageStockItem",
        target_id=str(item.uuid),
        summary=(
            f"Requested {qty} {item.unit_type} of {item.sku_label} "
            f"({item.market}) from {clean_email}"
        )[:500],
        metadata={
            "stock_item_id": int(item.id),
            "stock_item_uuid": str(item.uuid),
            "sku_label": item.sku_label,
            "market": item.market,
            "storage_address": storage_addr,
            "recipient_email": clean_email,
            "cases_requested": qty,
            "unit_type": item.unit_type,
            "quantity_on_hand": int(item.quantity_on_hand),
            "upcoming_demos_in_market": int(runway.get("upcoming_demos_in_market") or 0),
            "estimated_cases_needed": float(runway.get("estimated_cases_needed") or 0.0),
            "estimated_weeks_of_supply": runway.get("estimated_weeks_of_supply"),
            "projected_runout_date": runway.get("projected_runout_date"),
            "notes": clean_notes,
            "email_sent": bool(email_sent),
        },
    )
    msg = (
        f"Restock request emailed to {clean_email} for {qty} {item.unit_type} of {item.sku_label}."
        if email_sent
        else f"Restock request logged for {qty} {item.unit_type} of {item.sku_label} (email delivery deferred)."
    )
    return email_sent, msg, runway, audit_row


def _assert_brand_inventory_access(
    user: Any, target: int, *, is_admin: bool
) -> None:
    if is_admin:
        return
    if is_provider_agency_only_user(user, target) or bool(
        user_distributor_ids(user, target)
    ):
        raise GraphQLError(
            "Sample inventory management is restricted to full brand workspace members."
        )


@strawberry.type
class InventoryQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def inventory_workspace(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> InventoryWorkspaceDto | None:
        target, is_admin = await _scope(info, tenant_id)
        if target is None:
            return None
        user = getattr(getattr(info.context, "request", None), "user", None)

        def _load():
            _assert_brand_inventory_access(user, target, is_admin=bool(is_admin))
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return None
            ws = build_inventory_workspace(tenant)
            return InventoryWorkspaceDto(
                tenant_id=strawberry.ID(str(tenant.id)),
                tenant_name=tenant.name or "",
                can_manage=bool(is_admin),
                low_stock_count=ws["low_stock_count"],
                total_cases_on_hand=ws["total_cases_on_hand"],
                active_ba_kits=ws["active_ba_kits"],
                return_pending_kits=ws["return_pending_kits"],
                storage_units=[
                    StorageUnitPresetDto(
                        market=str(u.get("market") or ""),
                        address=str(u.get("address") or ""),
                    )
                    for u in ws["storage_units"]
                    if u.get("market")
                ],
                stock_items=[
                    _stock_dto(s, ws.get("runway_by_item", {}).get(s.id))
                    for s in ws["stock_items"]
                ],
                recent_movements=[
                    _movement_dto(m, is_staff=bool(is_admin))
                    for m in ws["movements"]
                ],
                kits=[_kit_dto(k, is_staff=bool(is_admin)) for k in ws["kits"]],
            )

        return await run_offthread(_load)


@strawberry.type
class InventoryMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def upsert_storage_stock_item(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        market: str,
        sku_label: str,
        stock_item_uuid: str | None = None,
        product_id: strawberry.ID | None = None,
        storage_address: str | None = None,
        unit_type: str = "cases",
        quantity_on_hand: int | None = None,
        units_per_case: int = 12,
        low_stock_threshold: int = 5,
        notes: str = "",
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can manage sample stock."
            )

        pid = resolve_id_to_int(product_id) if product_id else None
        actor = info.context.request.user

        def _run():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return InventoryActionPayload(ok=False, message="Brand not found.")
            try:
                item = upsert_storage_stock_item(
                    tenant=tenant,
                    market=market,
                    sku_label=sku_label,
                    stock_item_uuid=stock_item_uuid,
                    product_id=pid,
                    storage_address=storage_address,
                    unit_type=unit_type,
                    quantity_on_hand=quantity_on_hand,
                    units_per_case=units_per_case,
                    low_stock_threshold=low_stock_threshold,
                    notes=notes,
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
            bump_tenant_report_cache(target)
            item = StorageStockItem.objects.select_related("product").get(pk=item.pk)
            return InventoryActionPayload(
                ok=True, message="Stock item saved.", stock_item=_stock_dto(item)
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def record_inventory_movement(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        stock_item_uuid: str,
        movement_type: str,
        quantity_delta: int,
        tracking_number: str = "",
        note: str = "",
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can log stock movements."
            )

        actor = info.context.request.user

        def _run():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return InventoryActionPayload(ok=False, message="Brand not found.")
            try:
                item, _ = record_stock_movement(
                    tenant=tenant,
                    stock_item_uuid=stock_item_uuid,
                    movement_type=movement_type,
                    quantity_delta=quantity_delta,
                    tracking_number=tracking_number,
                    note=note,
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
            bump_tenant_report_cache(target)
            item = StorageStockItem.objects.select_related("product").get(pk=item.pk)
            return InventoryActionPayload(
                ok=True, message="Stock movement recorded.", stock_item=_stock_dto(item)
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def log_client_replenishment_shipment(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        stock_item_uuid: str,
        quantity_delta: int,
        tracking_number: str = "",
        note: str = "",
    ) -> InventoryActionPayload:
        """Self-serve brand action to log an inbound replenishment shipment."""
        target, is_admin = await _scope(info, tenant_id)
        if target is None:
            return InventoryActionPayload(
                ok=False, message="Not authorized for this brand."
            )
        user = getattr(getattr(info.context, "request", None), "user", None)

        def _run():
            _assert_brand_inventory_access(user, target, is_admin=bool(is_admin))
            qty = abs(int(quantity_delta or 0))
            if qty <= 0 or qty > 10000:
                return InventoryActionPayload(
                    ok=False, message="Enter a positive shipment quantity (1–10,000)."
                )
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return InventoryActionPayload(ok=False, message="Brand not found.")
            try:
                item, _ = record_stock_movement(
                    tenant=tenant,
                    stock_item_uuid=stock_item_uuid,
                    movement_type=InventoryMovement.TYPE_INBOUND,
                    quantity_delta=qty,
                    tracking_number=tracking_number,
                    note=(note or "Client inbound replenishment shipment").strip()[:400],
                    actor=user,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
            bump_tenant_report_cache(target)
            item = StorageStockItem.objects.select_related("product").get(pk=item.pk)
            return InventoryActionPayload(
                ok=True,
                message=f"Replenishment shipment logged (+{qty} {item.unit_type}).",
                stock_item=_stock_dto(item),
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_storage_stock_item(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        stock_item_uuid: str,
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can remove stock items."
            )

        def _run():
            deleted, _ = StorageStockItem.objects.filter(
                tenant_id=target, uuid=stock_item_uuid
            ).delete()
            if not deleted:
                return InventoryActionPayload(ok=False, message="Stock item not found.")
            bump_tenant_report_cache(target)
            return InventoryActionPayload(ok=True, message="Stock item deleted.")

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def upsert_demo_kit(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        kit_name: str,
        kit_uuid: str | None = None,
        kit_code: str = "",
        contents: str = "",
        market: str = "",
        status: str = "in_storage",
        ambassador_id: strawberry.ID | None = None,
        tracking_number: str = "",
        return_due_at: str | None = None,
        notes: str = "",
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can manage demo kits."
            )

        amb_int = resolve_id_to_int(ambassador_id) if ambassador_id else None
        actor = info.context.request.user

        def _run():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return InventoryActionPayload(ok=False, message="Brand not found.")
            try:
                due = _parse_optional_date(return_due_at)
                kit = upsert_demo_kit(
                    tenant=tenant,
                    kit_name=kit_name,
                    kit_uuid=kit_uuid,
                    kit_code=kit_code,
                    contents=contents,
                    market=market,
                    status=status,
                    ambassador_id=amb_int,
                    tracking_number=tracking_number,
                    return_due_at=due,
                    notes=notes,
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
            bump_tenant_report_cache(target)
            kit = DemoKitCustody.objects.select_related(
                "ambassador", "ambassador__user"
            ).get(pk=kit.pk)
            return InventoryActionPayload(
                ok=True, message="Demo kit saved.", kit=_kit_dto(kit)
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_demo_kit_custody(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        kit_uuid: str,
        status: str,
        ambassador_id: strawberry.ID | None = None,
        tracking_number: str | None = None,
        return_due_at: str | None = None,
        notes: str | None = None,
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can update kit custody."
            )

        amb_int = resolve_id_to_int(ambassador_id) if ambassador_id else None

        def _run():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return InventoryActionPayload(ok=False, message="Brand not found.")
            try:
                due = _parse_optional_date(return_due_at) if return_due_at else None
                kit = update_demo_kit_custody(
                    tenant=tenant,
                    kit_uuid=kit_uuid,
                    status=status,
                    ambassador_id=amb_int,
                    tracking_number=tracking_number,
                    return_due_at=due,
                    notes=notes,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
            bump_tenant_report_cache(target)
            kit = DemoKitCustody.objects.select_related(
                "ambassador", "ambassador__user"
            ).get(pk=kit.pk)
            return InventoryActionPayload(
                ok=True, message="Kit custody updated.", kit=_kit_dto(kit)
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_demo_kit(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        kit_uuid: str,
    ) -> InventoryActionPayload:
        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can remove demo kits."
            )

        def _run():
            deleted, _ = DemoKitCustody.objects.filter(
                tenant_id=target, uuid=kit_uuid
            ).delete()
            if not deleted:
                return InventoryActionPayload(ok=False, message="Demo kit not found.")
            bump_tenant_report_cache(target)
            return InventoryActionPayload(ok=True, message="Demo kit deleted.")

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def nudge_overdue_demo_kit(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        kit_uuid: str,
    ) -> InventoryActionPayload:
        """Admin-only 1-click return reminder (Email + SMS) to the BA holding a kit."""
        from inventory.service import _send_kit_return_notice

        target, is_staff = await _scope(info, tenant_id)
        if target is None or not is_staff:
            return InventoryActionPayload(
                ok=False, message="Only Ignite staff can nudge kit returns."
            )

        def _run():
            kit = (
                DemoKitCustody.objects.select_related(
                    "tenant", "ambassador", "ambassador__user"
                )
                .filter(tenant_id=target, uuid=kit_uuid)
                .first()
            )
            if kit is None:
                return InventoryActionPayload(ok=False, message="Demo kit not found.")
            if kit.ambassador is None:
                return InventoryActionPayload(
                    ok=False, message="This kit is not currently assigned to an ambassador."
                )
            sent = _send_kit_return_notice(kit)
            return InventoryActionPayload(
                ok=sent,
                message=(
                    "Sent demo kit return reminder (email/SMS) to ambassador."
                    if sent
                    else "Could not deliver reminder — check ambassador email/phone or opt-out."
                ),
                kit=_kit_dto(kit),
            )

        return await sync_to_async(_run, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def request_restock_shipment(
        self,
        info: strawberry.Info,
        stock_item_id: strawberry.ID,
        recipient_email: str,
        cases_requested: int,
        notes: str = "",
        tenant_id: strawberry.ID | None = None,
    ) -> InventoryActionPayload:
        """1-click restock shipment email to warehouse/3PL/distributor + audit log."""
        explicit_target: int | None = None
        if tenant_id is not None:
            explicit_target, _is_staff = await _scope(info, tenant_id)
            if explicit_target is None:
                return InventoryActionPayload(
                    ok=False, message="Not authorized for this brand."
                )

        def _load_item() -> StorageStockItem | None:
            return _lookup_stock_item_for_restock(
                str(stock_item_id), tenant_id=explicit_target
            )

        item = await sync_to_async(_load_item, thread_sensitive=True)()
        if item is None:
            return InventoryActionPayload(ok=False, message="Stock item not found.")

        if explicit_target is None:
            scoped_target, _is_staff = await _scope(
                info, strawberry.ID(str(item.tenant_id))
            )
            if scoped_target != item.tenant_id:
                return InventoryActionPayload(ok=False, message="Stock item not found.")

        actor = getattr(getattr(info.context, "request", None), "user", None)

        def _execute() -> InventoryActionPayload:
            try:
                _sent, message, runway, _audit = execute_restock_shipment_request(
                    item=item,
                    recipient_email=recipient_email,
                    cases_requested=cases_requested,
                    notes=notes,
                    actor=actor,
                )
            except ValueError as exc:
                return InventoryActionPayload(ok=False, message=str(exc))
            return InventoryActionPayload(
                ok=True,
                message=message,
                stock_item=_stock_dto(item, runway),
            )

        return await sync_to_async(_execute, thread_sensitive=True)()
