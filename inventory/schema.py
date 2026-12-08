"""GraphQL queries & mutations for Sample Inventory and Demo Kit Custody."""

from __future__ import annotations

from datetime import date
from typing import List

import strawberry
from asgiref.sync import sync_to_async

from inventory.models import DemoKitCustody, InventoryMovement, StorageStockItem
from inventory.service import (
    _ambassador_name,
    _carrier_tracking_url,
    build_inventory_workspace,
    record_stock_movement,
    update_demo_kit_custody,
    upsert_demo_kit,
    upsert_storage_stock_item,
)
from recaps.explain_schema import _scope
from tenants.models import Tenant
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated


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


@strawberry.type
class InventoryQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def inventory_workspace(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
    ) -> InventoryWorkspaceDto | None:
        target, is_staff = await _scope(info, tenant_id)
        if target is None:
            return None

        def _load():
            tenant = Tenant.objects.filter(id=target).first()
            if tenant is None:
                return None
            ws = build_inventory_workspace(tenant)
            return InventoryWorkspaceDto(
                tenant_id=strawberry.ID(str(tenant.id)),
                tenant_name=tenant.name or "",
                can_manage=bool(is_staff),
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
                    _movement_dto(m, is_staff=bool(is_staff))
                    for m in ws["movements"]
                ],
                kits=[_kit_dto(k, is_staff=bool(is_staff)) for k in ws["kits"]],
            )

        return await sync_to_async(_load, thread_sensitive=True)()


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
        target, _is_staff = await _scope(info, tenant_id)
        if target is None:
            return InventoryActionPayload(
                ok=False, message="Not authorized for this brand."
            )
        qty = abs(int(quantity_delta or 0))
        if qty <= 0 or qty > 10000:
            return InventoryActionPayload(
                ok=False, message="Enter a positive shipment quantity (1–10,000)."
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
                    movement_type=InventoryMovement.TYPE_INBOUND,
                    quantity_delta=qty,
                    tracking_number=tracking_number,
                    note=(note or "Client inbound replenishment shipment").strip()[:400],
                    actor=actor,
                )
            except Exception as exc:  # noqa: BLE001
                return InventoryActionPayload(ok=False, message=str(exc))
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
