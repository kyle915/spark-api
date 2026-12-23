"""Unit & SDL contract tests for Client Data, Views, Self-Serve & PII Masking pillars.

Pure/non-DB tests (run fast locally AND in Postgres CI shards) covering:
1. Repeat-visit curve & optimal rebook cadence math (`recaps.cohort_analytics`)
2. 7x4 Weekday x Daypart heatmap & conversion % (`recaps.field_efficiency`)
3. `SAMPLE_NEXT_FOR_CLIENTS` default=True (`recaps.sample_next`)
4. Signed BI feed tokens & CSV formula neutralization (`recaps.data_portability`)
5. Slide config sanitization (`brand_insights.pitch_decks`)
6. Saved Views surfaces (`sku_scorecard`, `roi_pacing`) + strict filter whitelist (`pilot.saved_views`)
7. Inventory BA PII masking for non-staff callers (`inventory.schema`)
8. Receipts shopper PII masking & exact SDL preservation (`receipts.types`)
9. Full `schema_clients` GraphQL SDL export contract check for all new queries/mutations/types.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings


class TestRepeatVisitCurveMath:
    def test_ordinals_and_rebook_cadence_buckets(self):
        from recaps.cohort_analytics import compute_repeat_visit_curve_from_rows

        rows = [
            # Store A: Visit #1 (Jan 1), Visit #2 (+28d -> 3-5 wks), Visit #3 (+56d -> 6-8 wks)
            {
                "recap_key": "C1",
                "store_key": "store_a",
                "day": date(2026, 1, 1),
                "in_window": True,
                "consumers": 50,
                "units": 10,
                "base": 50,
                "ft_num": 40,
                "ft_den": 50,
            },
            {
                "recap_key": "C2",
                "store_key": "store_a",
                "day": date(2026, 1, 29),
                "in_window": True,
                "consumers": 60,
                "units": 18,
                "base": 60,
                "ft_num": 36,
                "ft_den": 60,
            },
            {
                "recap_key": "C3",
                "store_key": "store_a",
                "day": date(2026, 3, 26),
                "in_window": True,
                "consumers": 50,
                "units": 20,
                "base": 50,
                "ft_num": 25,
                "ft_den": 50,
            },
            # Store B: Visit #1 (Jan 5), Visit #2 (+28d -> 3-5 wks)
            {
                "recap_key": "C4",
                "store_key": "store_b",
                "day": date(2026, 1, 5),
                "in_window": True,
                "consumers": 50,
                "units": 10,
                "base": 50,
                "ft_num": 45,
                "ft_den": 50,
            },
            {
                "recap_key": "C5",
                "store_key": "store_b",
                "day": date(2026, 2, 2),
                "in_window": True,
                "consumers": 60,
                "units": 24,
                "base": 60,
                "ft_num": 30,
                "ft_den": 60,
            },
        ]
        res = compute_repeat_visit_curve_from_rows(rows)
        assert res["total_visits"] == 5
        assert res["repeat_store_count"] == 2
        by_ord = {b["key"]: b for b in res["by_visit_ordinal"]}
        assert by_ord["visit_1"]["conversion_pct"] == 20.0
        assert by_ord["visit_2"]["conversion_pct"] == 35.0
        assert by_ord["visit_3"]["conversion_pct"] == 40.0
        assert by_ord["visit_1"]["first_time_pct"] == 85.0
        assert by_ord["visit_2"]["first_time_pct"] == 55.0

        by_cad = {b["key"]: b for b in res["by_cadence"]}
        assert by_cad["3_5w"]["visits"] == 2
        assert by_cad["3_5w"]["conversion_pct"] == 35.0
        assert by_cad["6_8w"]["visits"] == 1
        assert "after 3–5 weeks" in res["recommended_cadence"]
        assert "Visit #2" in res["headline"]


class TestFieldEfficiencyHeatmap:
    def test_heatmap_28_cells_and_conversion_pct(self):
        from recaps.field_efficiency import summarize_efficiency

        rows = [
            {"sampled": 50, "sold": 15, "hours": 4.0, "weekday": 4, "hour": 12, "store": "Whole Foods #1"},
            {"sampled": 40, "sold": 12, "hours": 4.0, "weekday": 4, "hour": 13, "store": "Whole Foods #2"},
            {"sampled": 60, "sold": 12, "hours": 4.0, "weekday": 5, "hour": 15, "store": "HEB #4"},
        ]
        for r in rows:
            r.update(conv_sold=r["sold"], conv_base=r["sampled"])
        # Sold, but not in the program's conversion rate.
        rows.append({"sampled": 0, "sold": 9, "hours": 4.0, "weekday": 5, "hour": 15, "store": "HEB #4"})
        summary = summarize_efficiency(rows)
        assert len(summary["heatmap"]) == 28
        fri_mid = next(
            c for c in summary["heatmap"] if c["weekday"] == "Fri" and c["daypart"] == "Midday"
        )
        assert fri_mid["recaps"] == 2
        assert fri_mid["sampled"] == 90
        assert fri_mid["sold"] == 27
        assert fri_mid["conversion_pct"] == 30.0
        assert fri_mid["avg_units_per_visit"] == 13.5
        assert summary["total"]["sold"] == 48
        assert summary["total"]["conversion_sold"] == 39
        assert summary["total"]["conversion_base"] == 150
        assert summary["total"]["conversion_pct"] == 26.0


class TestSampleNextDefaultAndBiPortability:
    def test_sample_next_clients_enabled_by_default(self):
        from recaps.sample_next import clients_may_see

        assert clients_may_see() is True
        with override_settings(SAMPLE_NEXT_FOR_CLIENTS=False):
            assert clients_may_see() is False

    def test_bi_feed_token_roundtrip_and_csv_formula_neutralization(self):
        from unittest.mock import patch

        from recaps.data_portability import (
            mint_bi_feed_token,
            render_dataset_csv,
            verify_bi_feed_token,
        )

        tok = mint_bi_feed_token(42)
        with patch("recaps.data_portability._bi_feed_revoked_before_ts", return_value=0.0):
            assert verify_bi_feed_token(tok) == 42
            assert verify_bi_feed_token(tok + "tampered") is None

        csv_out = render_dataset_csv(
            ["Store", "Note"],
            [["=SUM(A1:A2)", "+cmd|' /C calc'!A0"], ["Normal Store", "Great demo"]],
        )
        assert "'=SUM(A1:A2)" in csv_out
        assert "'+cmd|' /C calc'!A0" in csv_out
        assert "Normal Store,Great demo" in csv_out


class TestSavedViewsAndSlideConfig:
    def test_saved_views_new_surfaces_and_strict_filter_whitelist(self):
        from pilot.saved_views import VALID_SURFACES, sanitize_saved_view_filters

        assert "sku_scorecard" in VALID_SURFACES
        assert "roi_pacing" in VALID_SURFACES
        cleaned = sanitize_saved_view_filters(
            {
                "range": "90d",
                "states": "TX,CA",
                "groupBy": "retailer",
                "month": "2026-12",
                "unknownKey": "drop_me",
            }
        )
        assert cleaned == {
            "range": "90d",
            "states": "TX,CA",
            "groupBy": "retailer",
            "month": "2026-12",
        }
        assert "unknownKey" not in cleaned

    def test_slide_config_sanitization(self):
        from brand_insights.pitch_decks import sanitize_slide_config

        cfg = sanitize_slide_config(
            {
                "enabledSlides": ["kpis", "pos_halo", "bogus_slide"],
                "slideOrder": ["pos_halo", "kpis"],
                "slideNotes": {"kpis": "Strong Q4 lift!", "bogus": "drop"},
                "skuFilter": ["Mango", "Lime"],
            }
        )
        assert cfg["enabledSlides"] == ["kpis", "pos_halo"]
        assert cfg["slideOrder"][:2] == ["pos_halo", "kpis"]
        assert cfg["slideNotes"] == {"kpis": "Strong Q4 lift!"}
        assert cfg["skuFilter"] == ["Mango", "Lime"]


class TestPiiMasking:
    def test_inventory_kit_and_movement_mask_ba_pii_for_non_staff(self):
        from inventory.schema import _kit_dto, _movement_dto

        now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
        amb = SimpleNamespace(
            id=99,
            phone="555-867-5309",
            user=SimpleNamespace(first_name="Jane", last_name="Doe", email="jane.ba@example.com"),
        )
        kit = SimpleNamespace(
            id=1,
            uuid="kit-uuid-1",
            kit_code="KIT-01",
            kit_name="Canopy Kit",
            contents="Tent + Table",
            market="Austin, TX",
            status="with_ba",
            ambassador_id=99,
            ambassador=amb,
            tracking_number="1Z999AA10123456784",
            carrier="UPS",
            assigned_at=now,
            confirmed_at=now,
            return_due_at=None,
            notes="Handle with care",
            updated_at=now,
        )
        staff_dto = _kit_dto(kit, is_staff=True)
        assert staff_dto.ambassador_name == "Jane Doe"
        assert staff_dto.ambassador_email == "jane.ba@example.com"
        assert staff_dto.ambassador_phone == "555-867-5309"

        client_dto = _kit_dto(kit, is_staff=False)
        assert client_dto.ambassador_id is None
        assert client_dto.ambassador_name == "Assigned in field"
        assert client_dto.ambassador_email == ""
        assert client_dto.ambassador_phone == ""

        mov = SimpleNamespace(
            id=2,
            uuid="mov-uuid-1",
            stock_item=SimpleNamespace(uuid="stk-1", market="Austin, TX", sku_label="Lime 12pk"),
            movement_type="inbound",
            quantity_delta=10,
            quantity_after=25,
            event_id=None,
            event=None,
            tracking_number="",
            note="Restock",
            created_by=SimpleNamespace(
                first_name="Ops", last_name="Person", email="ops@igniteproductions.co", is_staff=True
            ),
            created_at=now,
        )
        client_mov = _movement_dto(mov, is_staff=False)
        assert "@" not in client_mov.actor_name
        assert client_mov.actor_name == "Ignite Ops"

    @pytest.mark.asyncio
    async def test_receipt_type_masks_shopper_pii_for_non_staff(self):
        from receipts.types import ConsumerReceiptType

        receipt = SimpleNamespace(
            consumer_name="Alice Shopper",
            consumer_email="alice@example.com",
            consumer_phone="555-000-1111",
            payout_method="paypal",
            payout_handle="@aliceshopper",
            reward_amount=5,
        )

        with patch("receipts.types._viewer_is_staff_for_receipts", return_value=False):
            assert await ConsumerReceiptType.consumer_name(receipt, None) is None
            assert await ConsumerReceiptType.consumer_email(receipt, None) is None
            assert await ConsumerReceiptType.consumer_phone(receipt, None) is None
            assert await ConsumerReceiptType.payout_method(receipt, None) is None
            assert await ConsumerReceiptType.payout_handle(receipt, None) is None
            assert await ConsumerReceiptType.payout_link(receipt, None) is None

        with patch("receipts.types._viewer_is_staff_for_receipts", return_value=True):
            assert await ConsumerReceiptType.consumer_name(receipt, None) == "Alice Shopper"
            assert await ConsumerReceiptType.consumer_email(receipt, None) == "alice@example.com"
            assert await ConsumerReceiptType.payout_handle(receipt, None) == "@aliceshopper"
            link = await ConsumerReceiptType.payout_link(receipt, None)
            assert link and "paypal.me/aliceshopper" in link


class TestGraphqlSchemaContract:
    def test_new_queries_mutations_and_types_present_in_clients_sdl(self):
        from config.schema_client import schema_clients

        sdl = str(schema_clients)
        for token in (
            "tenantCohortMatrix(",
            "tenantRepeatVisitCurve(",
            "clientSheetSyncConfig(",
            "saveClientSheetSyncUrl(",
            "triggerClientSheetSync(",
            "exportFullBrandDataPack(",
            "mintBiFeedToken(",
            "createPhotoAlbumShareLink(",
            "receiptCampaignAnalytics(",
            "logClientReplenishmentShipment(",
            "createPostWaveFollowupDeck(",
            "type EfficiencyHeatmapCell",
            "type PosHaloSummary",
            "type StoreBenchmark",
            "type StoreShelfAuditSummary",
            "type StorePosHalo",
            "type SkuTrendPoint",
            "type ShelfTrendPoint",
            "type MonthlyPacingPoint",
            "type ReceiptCampaignAnalytics",
        ):
            assert token in sdl, f"Expected {token!r} in schema_clients SDL"
