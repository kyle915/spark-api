"""Physical Demo Kit Custody & Market Storage Sample Inventory models.

Kept in its own Django app (like ``store_logistics`` and ``staffing``) so
migration leaves stay clean and isolated from ``events`` / ``recaps``.
"""

from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q
from uuid6 import uuid7


class StorageStockItem(models.Model):
    """Per-brand sample stock ledger row in a market storage unit or warehouse."""

    UNIT_CASES = "cases"
    UNIT_UNITS = "units"
    UNIT_BOTTLES = "bottles"
    UNIT_KITS = "kits"
    UNIT_CHOICES = [
        (UNIT_CASES, "Cases"),
        (UNIT_UNITS, "Units / Cans"),
        (UNIT_BOTTLES, "Bottles"),
        (UNIT_KITS, "Sample Kits"),
    ]

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="storage_stock_items",
    )
    market = models.CharField(max_length=120, db_index=True)
    storage_address = models.CharField(max_length=300, blank=True, default="")
    product = models.ForeignKey(
        "events.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_stock_items",
    )
    sku_label = models.CharField(max_length=180)
    unit_type = models.CharField(
        max_length=24, choices=UNIT_CHOICES, default=UNIT_CASES
    )
    quantity_on_hand = models.IntegerField(default=0)
    units_per_case = models.PositiveIntegerField(default=12)
    low_stock_threshold = models.PositiveIntegerField(default=5)
    notes = models.TextField(blank=True, default="")
    last_low_stock_alert_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="storage_stock_items_created",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["market", "sku_label", "id"]
        indexes = [
            models.Index(
                fields=["tenant", "market"],
                name="inv_stock_ten_mkt_idx",
            ),
            models.Index(
                fields=["tenant", "quantity_on_hand"],
                name="inv_stock_ten_qty_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "market", "sku_label"],
                name="inv_stock_ten_mkt_sku_uniq",
            ),
        ]

    @property
    def is_low_stock(self) -> bool:
        return int(self.quantity_on_hand) <= int(self.low_stock_threshold)

    def __str__(self) -> str:
        return f"StorageStockItem({self.tenant_id}, {self.market}: {self.sku_label} = {self.quantity_on_hand})"


class InventoryMovement(models.Model):
    """Immutable audit log of stock changes (inbound shipments, recap usage, adjustments)."""

    TYPE_INBOUND = "inbound_shipment"
    TYPE_RECAP_DECREMENT = "recap_decrement"
    TYPE_MANUAL_ADJUST = "manual_adjust"
    TYPE_TRANSFER_OUT = "transfer_out"
    TYPE_TRANSFER_IN = "transfer_in"
    TYPE_CASE_DROP = "case_drop"
    TYPE_CHOICES = [
        (TYPE_INBOUND, "Inbound Shipment"),
        (TYPE_RECAP_DECREMENT, "Recap Auto-Decrement"),
        (TYPE_MANUAL_ADJUST, "Manual Adjustment"),
        (TYPE_TRANSFER_OUT, "Transfer Out"),
        (TYPE_TRANSFER_IN, "Transfer In"),
        (TYPE_CASE_DROP, "Case Drop Fulfillment"),
    ]

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="inventory_movements",
    )
    stock_item = models.ForeignKey(
        StorageStockItem,
        on_delete=models.CASCADE,
        related_name="movements",
    )
    movement_type = models.CharField(
        max_length=32, choices=TYPE_CHOICES, default=TYPE_MANUAL_ADJUST
    )
    quantity_delta = models.IntegerField()
    quantity_after = models.IntegerField()
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    # Idempotency guard for automated decrements (e.g. "custom_recap:42:stock:9").
    reference_key = models.CharField(
        max_length=120, blank=True, default="", db_index=True
    )
    tracking_number = models.CharField(max_length=120, blank=True, default="")
    note = models.CharField(max_length=400, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inventory_movements_created",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["tenant", "-created_at"],
                name="inv_mov_ten_created_idx",
            ),
            models.Index(
                fields=["stock_item", "-created_at"],
                name="inv_mov_item_created_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "reference_key"],
                condition=~Q(reference_key=""),
                name="inv_mov_uniq_ref_key",
            ),
        ]

    def __str__(self) -> str:
        sign = "+" if self.quantity_delta >= 0 else ""
        return f"InventoryMovement({self.stock_item_id}, {sign}{self.quantity_delta} -> {self.quantity_after})"


class DemoKitCustody(models.Model):
    """Tracks reusable physical demo kits (tables, coolers, canopies, shirts, signage)
    across storage hubs and Brand Ambassadors."""

    STATUS_IN_STORAGE = "in_storage"
    STATUS_SHIPPED = "shipped"
    STATUS_WITH_BA = "with_ba"
    STATUS_RETURN_REQUESTED = "return_requested"
    STATUS_RETIRED = "retired"
    STATUS_CHOICES = [
        (STATUS_IN_STORAGE, "In Storage"),
        (STATUS_SHIPPED, "Shipped to BA"),
        (STATUS_WITH_BA, "Held by BA"),
        (STATUS_RETURN_REQUESTED, "Return Requested"),
        (STATUS_RETIRED, "Retired"),
    ]

    ACTIVE_BA_HOLD_STATUSES = (
        STATUS_WITH_BA,
        STATUS_SHIPPED,
        STATUS_RETURN_REQUESTED,
    )

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        related_name="demo_kits",
    )
    kit_code = models.CharField(max_length=64, db_index=True)
    kit_name = models.CharField(max_length=160)
    contents = models.TextField(blank=True, default="")
    market = models.CharField(max_length=120, blank=True, default="")
    status = models.CharField(
        max_length=24,
        choices=STATUS_CHOICES,
        default=STATUS_IN_STORAGE,
        db_index=True,
    )
    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="held_demo_kits",
    )
    last_event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="demo_kits",
    )
    tracking_number = models.CharField(max_length=120, blank=True, default="")
    carrier = models.CharField(max_length=32, blank=True, default="")
    assigned_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    return_due_at = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="demo_kits_created",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        indexes = [
            models.Index(
                fields=["tenant", "status"],
                name="inv_kit_ten_status_idx",
            ),
            models.Index(
                fields=["tenant", "ambassador", "status"],
                name="inv_kit_ten_ba_stat_idx",
            ),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "kit_code"],
                name="inv_kit_ten_code_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"DemoKitCustody({self.tenant_id}, {self.kit_code} [{self.status}])"
