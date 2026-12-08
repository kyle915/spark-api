"""Unit, SQL-compilation, and Postgres DB tests for Sample Inventory & Demo Kit Custody."""

from __future__ import annotations

import pytest
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Product, ProductType
from inventory.models import DemoKitCustody, InventoryMovement, StorageStockItem
from inventory.service import (
    active_kit_holders_for_tenant,
    build_inventory_workspace,
    decrement_stock_for_approved_recap,
    record_stock_movement,
    update_demo_kit_custody,
    upsert_demo_kit,
    upsert_storage_stock_item,
)
from recaps.models import ProductSamples, Recap
from staffing.matching import SmartBaSignalInput, score_smart_ba_candidate


def test_inventory_orm_queries_compile_to_sql():
    for qs in (
        StorageStockItem.objects.select_related("product", "tenant").filter(
            tenant_id=1, market="Austin, TX"
        ),
        InventoryMovement.objects.select_related(
            "stock_item", "event", "created_by"
        ).filter(tenant_id=1),
        DemoKitCustody.objects.select_related(
            "ambassador", "ambassador__user", "last_event"
        ).filter(
            tenant_id=1,
            status__in=DemoKitCustody.ACTIVE_BA_HOLD_STATUSES,
        ),
    ):
        sql, _params = qs.query.get_compiler("default").as_sql()
        assert "SELECT" in sql.upper()


def test_smart_ba_scorer_boosts_brand_kit_holder():
    base = SmartBaSignalInput(
        ba_id=101,
        ba_uuid="00000000-0000-0000-0000-000000000101",
        name="Alex Demo",
        email="alex@example.test",
        phone="5125550101",
        units_per_hour=10.0,
        reliability_rate=90.0,
        on_time_checkins=9,
        total_tracked_shifts=10,
        brand_gigs=2,
        brand_certified=False,
        has_active_cert_doc=False,
        is_favorited=False,
        distance_miles=10.0,
        same_state=True,
        is_available=True,
    )
    without_kit = score_smart_ba_candidate(base)
    with_kit = score_smart_ba_candidate(
        SmartBaSignalInput(
            **{
                **base.__dict__,
                "holds_brand_kit": True,
                "held_kit_label": "LD-ATX-01 · Canopy Kit",
            }
        )
    )
    assert with_kit["score"] > without_kit["score"]
    assert with_kit["holds_brand_kit"] is True
    assert with_kit["held_kit_label"] == "LD-ATX-01 · Canopy Kit"
    assert "Holds brand kit" in with_kit["reasons"]
    assert without_kit["holds_brand_kit"] is False


@pytest.mark.django_db(transaction=True)
class TestInventoryAndKitCustody(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Spark Inventory Test Brand")
        self.tenant.checkin_storage_units = [
            {"market": "Austin, TX", "address": "123 Extra Space Way, Austin, TX"}
        ]
        self.tenant.save(update_fields=["checkin_storage_units"])
        self.ptype = ProductType.objects.create(
            name="Sparkling",
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.product = Product.objects.create(
            name="Sparkling Lime 12oz",
            product_type=self.ptype,
            tenant=self.tenant,
            created_by=self.system_user,
        )

    def test_stock_movement_recap_decrement_idempotent_and_kit_custody(self):
        item = upsert_storage_stock_item(
            tenant=self.tenant,
            market="Austin, TX",
            sku_label="Sparkling Lime 12oz",
            product_id=self.product.id,
            unit_type=StorageStockItem.UNIT_CASES,
            quantity_on_hand=10,
            units_per_case=12,
            low_stock_threshold=4,
            actor=self.system_user,
        )
        assert item.storage_address == "123 Extra Space Way, Austin, TX"
        assert item.quantity_on_hand == 10
        assert not item.is_low_stock

        # Inbound shipment adds 5 cases -> 15
        item, mov_in = record_stock_movement(
            tenant=self.tenant,
            stock_item_uuid=str(item.uuid),
            movement_type=InventoryMovement.TYPE_INBOUND,
            quantity_delta=5,
            tracking_number="1Z999AA10123456784",
            note="Restock shipment",
            actor=self.system_user,
        )
        assert item.quantity_on_hand == 15
        assert mov_in.quantity_delta == 5

        # Approved recap with 24 samples at an Austin event auto-decrements 2 cases (idempotently)
        event = self.create_event(
            name="Whole Foods Domain Austin",
            tenant=self.tenant,
            date=timezone.now(),
        )
        event.address = "11920 Domain Dr, Austin, TX"
        event.save(update_fields=["address"])
        recap = Recap.objects.create(
            event=event,
            name="Austin Demo Recap",
            samples_distributed=24,
            approved=True,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        ProductSamples.objects.create(
            recap=recap,
            product=self.product,
            quantity=24,
            created_by=self.system_user,
            updated_by=self.system_user,
        )

        first_dec = decrement_stock_for_approved_recap(recap, is_custom=False)
        second_dec = decrement_stock_for_approved_recap(recap, is_custom=False)
        item.refresh_from_db()
        assert first_dec == 1
        assert second_dec == 1
        assert item.quantity_on_hand == 13  # 15 - 2 (NOT 15 - 4)
        assert (
            InventoryMovement.objects.filter(
                tenant=self.tenant, movement_type=InventoryMovement.TYPE_RECAP_DECREMENT
            ).count()
            == 1
        )

        # Demo kit custody tracking + active holder lookup
        ba_user = self.create_user(
            username="ba-kit-holder",
            email="ba-kit@shopper-test.co",
            role=self.roles["ambassador"],
        )
        ba = self.create_ambassador(user=ba_user, phone="5125550199")
        kit = upsert_demo_kit(
            tenant=self.tenant,
            kit_name="Sampling Table + Cooler",
            kit_code="INV-ATX-01",
            market="Austin, TX",
            status=DemoKitCustody.STATUS_WITH_BA,
            ambassador_id=ba.id,
            tracking_number="1Z999AA10123456784",
            actor=self.system_user,
        )
        holders = active_kit_holders_for_tenant(self.tenant.id, [ba.id])
        assert ba.id in holders
        assert "INV-ATX-01" in holders[ba.id][0]

        # Return to storage clears holder
        kit = update_demo_kit_custody(
            tenant=self.tenant,
            kit_uuid=str(kit.uuid),
            status=DemoKitCustody.STATUS_IN_STORAGE,
        )
        assert kit.ambassador_id is None
        assert active_kit_holders_for_tenant(self.tenant.id, [ba.id]) == {}

        ws = build_inventory_workspace(self.tenant)
        assert ws["total_cases_on_hand"] == 13
        assert len(ws["kits"]) == 1
