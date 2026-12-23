"""SPA-35: Live Photo Wall pins + shareable Buyer Pitch Decks.

Covers tenant isolation, passcode hashing, cost stripping on public
payloads, pin uniqueness, and public token resolve (404/403/410).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from unittest.mock import patch

from django.test import Client as HttpClient, TransactionTestCase, override_settings
from django.utils import timezone
from gqlauth.models import UserStatus

from brand_insights.deck_captions import _photo_facts_for_ids
from brand_insights.models import BuyerPitchDeck, PhotoWallPin
from brand_insights.photo_wall import toggle_photo_wall_pin
from brand_insights.pitch_decks import (
    create_buyer_pitch_deck,
    hash_passcode,
    list_buyer_pitch_decks,
    locked_pitch_deck_preview,
    resolve_public_pitch_deck,
    revoke_buyer_pitch_deck,
    unlocked_pitch_deck_payload,
    verify_passcode,
)
from consumer_mentions.models import RecapMentionTag
from consumer_mentions.tagging import recap_comments, source_hash
from events import models as event_models
from pilot.models import WorkspaceMembership
from pilot.permissions import resolve_workspace_access
from pilot.workspaces import create_or_update_provider, upsert_workspace_membership
from recaps import models as recap_models
from tenants.models import Role, Tenant, User
from tenants.tests.base import ensure_role


def _make_user(email: str, role_slug: str = Role.CLIENT_SLUG) -> User:
    role = ensure_role(role_slug.replace("-", " ").title(), slug=role_slug)
    user = User.objects.create_user(
        email=email,
        username=email,
        password="test-password-123",
        first_name=email.split("@")[0].title(),
        last_name="Tester",
        role=role,
    )
    UserStatus.objects.update_or_create(user=user, defaults={"verified": True})
    return user


@override_settings(ALLOWED_HOSTS=["*"])
class PitchDeckPhotoWallTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.admin = _make_user(
            "ops-admin-pitch@example.com", Role.SPARK_ADMIN_SLUG
        )
        self.brand_a = Tenant.objects.create(
            name="Brand A Pitch", slug="brand-a-pitch", created_by=self.admin
        )
        self.brand_b = Tenant.objects.create(
            name="Brand B Pitch", slug="brand-b-pitch", created_by=self.admin
        )
        self.brand_admin = _make_user("brand-admin-pitch@example.com")
        staff_a = resolve_workspace_access(self.admin, tenant=self.brand_a)
        upsert_workspace_membership(
            staff_a,
            target_user=self.brand_admin,
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        )
        self.access_a = resolve_workspace_access(
            self.brand_admin, tenant=self.brand_a
        )

        self.provider_user = _make_user("provider-pitch@example.com")
        agency = create_or_update_provider(
            self.access_a,
            name="Agency Pitch Co",
            contact_email="ops@agency-pitch.example",
        )
        upsert_workspace_membership(
            self.access_a,
            target_user=self.provider_user,
            workspace_role=WorkspaceMembership.ROLE_PROVIDER_MANAGER,
            provider=agency,
        )
        self.access_provider = resolve_workspace_access(
            self.provider_user, tenant=self.brand_a
        )

        self.et = event_models.EventType.objects.create(
            name="Retail Sampling Pitch",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Pitch Retail",
            event_type=self.et,
            tenant=self.brand_a,
            created_by=self.admin,
        )
        self.file_type = recap_models.FileType.objects.create(
            name="image/jpeg", created_by=self.admin
        )
        self.cat_a = recap_models.FileRecapCategory.objects.create(
            name="Sampling photos", tenant=self.brand_a, created_by=self.admin
        )
        self.cat_b = recap_models.FileRecapCategory.objects.create(
            name="Sampling photos", tenant=self.brand_b, created_by=self.admin
        )
        when = timezone.make_aware(datetime(2026, 10, 12, 15))
        self.event = event_models.Event.objects.create(
            name="Sprouts demo",
            tenant=self.brand_a,
            address="1 Main St",
            date=when,
            event_type=self.et,
            created_by=self.admin,
            updated_by=self.admin,
        )
        self.recap = recap_models.CustomRecap.objects.create(
            name="Sprouts recap",
            tenant=self.brand_a,
            event=self.event,
            custom_recap_template=self.template,
            approved=True,
            submitted_at=when,
            created_by=self.admin,
        )
        self.photo = recap_models.CustomRecapFile.objects.create(
            name="demo.jpg",
            url="recap_files/pitch-demo/photo.jpg",
            custom_recap=self.recap,
            file_type=self.file_type,
            file_recap_category=self.cat_a,
            created_by=self.admin,
        )

        other_et = event_models.EventType.objects.create(
            name="Other ET", tenant=self.brand_b, created_by=self.admin
        )
        other_template = recap_models.CustomRecapTemplate.objects.create(
            name="Other Retail",
            event_type=other_et,
            tenant=self.brand_b,
            created_by=self.admin,
        )
        other_event = event_models.Event.objects.create(
            name="Other",
            tenant=self.brand_b,
            address="2 Main St",
            date=when,
            event_type=other_et,
            created_by=self.admin,
            updated_by=self.admin,
        )
        other_recap = recap_models.CustomRecap.objects.create(
            name="Other recap",
            tenant=self.brand_b,
            event=other_event,
            custom_recap_template=other_template,
            approved=True,
            submitted_at=when,
            created_by=self.admin,
        )
        self.other_photo = recap_models.CustomRecapFile.objects.create(
            name="other.jpg",
            url="recap_files/other/photo.jpg",
            custom_recap=other_recap,
            file_type=self.file_type,
            file_recap_category=self.cat_b,
            created_by=self.admin,
        )

    def test_passcode_hash_roundtrip_and_reject(self):
        hashed = hash_passcode("buyer-secret")
        self.assertTrue(hashed)
        self.assertTrue(verify_passcode("buyer-secret", hashed))
        self.assertFalse(verify_passcode("wrong", hashed))
        self.assertFalse(verify_passcode("", hashed))
        with self.assertRaises(ValueError):
            hash_passcode("ab")

    def test_provider_cannot_pin_or_create_deck(self):
        with self.assertRaises(PermissionError):
            toggle_photo_wall_pin(
                self.access_provider, photo_id=self.photo.id, pinned=True
            )
        with self.assertRaises(PermissionError):
            create_buyer_pitch_deck(self.access_provider, title="Nope")

    def test_pin_toggle_unique_and_tenant_scoped(self):
        out = toggle_photo_wall_pin(
            self.access_a, photo_id=self.photo.id, pinned=True, note="Endcap"
        )
        self.assertTrue(out["is_pinned"])
        self.assertEqual(PhotoWallPin.objects.filter(tenant=self.brand_a).count(), 1)
        out2 = toggle_photo_wall_pin(
            self.access_a, photo_id=self.photo.id, pinned=True, note="Cooler"
        )
        self.assertTrue(out2["is_pinned"])
        self.assertEqual(out2["pin_note"], "Cooler")
        self.assertEqual(PhotoWallPin.objects.filter(tenant=self.brand_a).count(), 1)
        with self.assertRaises(PermissionError):
            toggle_photo_wall_pin(
                self.access_a, photo_id=self.other_photo.id, pinned=True
            )
        out3 = toggle_photo_wall_pin(
            self.access_a, photo_id=self.photo.id, pinned=False
        )
        self.assertFalse(out3["is_pinned"])
        self.assertEqual(PhotoWallPin.objects.filter(tenant=self.brand_a).count(), 0)

    def _fake_report(self, cost: str = "250.00"):
        return {
            "period_start": (date.today() - timedelta(days=27)).isoformat(),
            "period_end": date.today().isoformat(),
            "pos_available": False,
            "total_visits": 2,
            "total_supported_cost": cost,
            "rated_units": 12,
            "rate_base": 40,
            "rows": [
                {
                    "store_key": "sprouts:101",
                    "store_label": "Sprouts #101",
                    "retailer_banner": "Sprouts Farmers Market",
                    "market": "Austin, TX",
                    "providers": [],
                    "visit_count": 2,
                    "supported_brand_cost": cost,
                    "total_brand_cost": cost,
                    "has_incomplete_cost": False,
                    "samples_distributed": 40,
                    "rep_observed_units": 12,
                    "matched_register_units": None,
                    "adjusted_register_units": None,
                    "pos_coverage_label": "POS feed not connected",
                    "recommendation_id": None,
                    "recommendation_code": None,
                    "recommendation_summary": "Strong endcap",
                    "current_action_uuid": None,
                    "current_action_type": None,
                    "current_action_status": None,
                    "current_action_owner": None,
                    "current_action_provider": None,
                }
            ],
        }

    def _fake_pos(self):
        return {
            "available": False,
            "unavailable_message": "No POS",
            "retailer_banners": [],
            "coverage": {},
            "totals": {},
            "store_weeks": [],
        }

    def test_create_deck_strips_costs_by_default_and_public_resolve(self):
        toggle_photo_wall_pin(self.access_a, photo_id=self.photo.id, pinned=True)

        with (
            patch(
                "brand_insights.pitch_decks.build_weekly_buyer_store_report",
                return_value=self._fake_report(),
            ),
            patch(
                "brand_insights.pitch_decks.build_retailer_pos_measurement",
                return_value=self._fake_pos(),
            ),
            patch(
                "brand_insights.photo_wall._image_url",
                return_value="https://example.com/photo.jpg",
            ),
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="Sprouts Line Review",
                buyer_name="Category Buyer",
                passcode="open-sesame",
                expires_in_days=14,
                include_costs=False,
            )

        self.assertFalse(deck.include_costs)
        self.assertTrue(deck.has_passcode)
        self.assertEqual(len(list_buyer_pitch_decks(self.access_a)), 1)

        found, reason, status = resolve_public_pitch_deck(deck.token)
        self.assertEqual(status, 200)
        self.assertIsNone(reason)
        self.assertEqual(found.pk, deck.pk)

        locked = locked_pitch_deck_preview(deck)
        self.assertTrue(locked["requiresPasscode"])
        self.assertNotIn("kpis", locked)
        self.assertNotIn("photos", locked)

        self.assertEqual(deck.pinned_photo_ids, [self.photo.id])
        # Public reads remint interactive URLs from durable blob ids — patch
        # the URL helper outside create so stale snapshot tokens are unused.
        with patch(
            "brand_insights.photo_wall._image_url",
            return_value="https://example.com/photo-reminted.jpg",
        ):
            payload = unlocked_pitch_deck_payload(deck)
        self.assertEqual(payload["title"], "Sprouts Line Review")
        self.assertNotIn("totalSupportedCost", payload["kpis"])
        self.assertFalse(payload["kpis"]["includeCosts"])
        self.assertEqual(
            (payload["kpis"]["conversionPct"], payload["kpis"]["conversionBase"]), (30.0, 40)
        )
        for row in payload["retailerBreakdown"]:
            self.assertNotIn("supportedCost", row)
        self.assertGreaterEqual(len(payload["photos"]), 1)
        self.assertEqual(
            payload["photos"][0]["url"],
            "https://example.com/photo-reminted.jpg",
        )

        http = HttpClient()
        locked_res = http.get(f"/api/public/pitch/{deck.token}/")
        self.assertEqual(locked_res.status_code, 200)
        locked_body = locked_res.json()
        self.assertTrue(locked_body["locked"])
        self.assertTrue(locked_body["requiresPasscode"])

        bad = http.post(
            f"/api/public/pitch/{deck.token}/",
            data=json.dumps({"passcode": "wrong"}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 403)

        with patch(
            "brand_insights.photo_wall._image_url",
            return_value="https://example.com/photo-reminted.jpg",
        ):
            ok = http.post(
                f"/api/public/pitch/{deck.token}/",
                data=json.dumps({"passcode": "open-sesame"}),
                content_type="application/json",
            )
        self.assertEqual(ok.status_code, 200)
        body = ok.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["locked"])
        self.assertNotIn("totalSupportedCost", body["kpis"])
        self.assertGreaterEqual(len(body["photos"]), 1)

        revoke_buyer_pitch_deck(self.access_a, deck_uuid=str(deck.uuid))
        revoked = http.get(f"/api/public/pitch/{deck.token}/")
        self.assertEqual(revoked.status_code, 403)
        self.assertEqual(revoked.json()["error"], "revoked")

    def test_expired_and_missing_tokens(self):
        deck = BuyerPitchDeck.objects.create(
            tenant=self.brand_a,
            token="pd_expired_token_test_xyz",
            title="Expired",
            period_start=date.today() - timedelta(days=7),
            period_end=date.today(),
            expires_at=timezone.now() - timedelta(hours=1),
            snapshot_payload={"brand": {"name": "Brand A"}, "kpis": {}, "photos": []},
            created_by=self.brand_admin,
        )
        _d, reason, status = resolve_public_pitch_deck(deck.token)
        self.assertEqual(reason, "expired")
        self.assertEqual(status, 410)
        _d2, reason2, status2 = resolve_public_pitch_deck("pd_missing")
        self.assertEqual(reason2, "not_found")
        self.assertEqual(status2, 404)

    def test_include_costs_opt_in_keeps_cost_fields(self):
        with (
            patch(
                "brand_insights.pitch_decks.build_weekly_buyer_store_report",
                return_value=self._fake_report("100.00"),
            ),
            patch(
                "brand_insights.pitch_decks.build_retailer_pos_measurement",
                return_value=self._fake_pos(),
            ),
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="With costs",
                include_costs=True,
            )
        payload = unlocked_pitch_deck_payload(deck)
        self.assertTrue(payload["includeCosts"])
        self.assertEqual(payload["kpis"]["totalSupportedCost"], "100.00")
        self.assertIsNotNone(payload["kpis"]["costPerSample"])

    def test_scoped_empty_report_excludes_tenant_wide_pos(self):
        empty_report = {
            **self._fake_report(),
            "total_visits": 0,
            "rows": [],
        }
        pos_with_other_store = {
            "available": True,
            "unavailable_message": None,
            "retailer_banners": ["Other"],
            "coverage": {
                "matched_store_sku_weeks": 2,
                "eligible_store_sku_weeks": 2,
                "coverage_ratio": 1.0,
            },
            "totals": {},
            "store_weeks": [
                {
                    "store_key": "other:999",
                    "sku_cells": [
                        {
                            "status": "matched",
                            "incremental_lift_units": "12.0",
                            "baseline_units": "10.0",
                        }
                    ],
                }
            ],
        }
        with (
            patch(
                "brand_insights.pitch_decks.build_weekly_buyer_store_report",
                return_value=empty_report,
            ),
            patch(
                "brand_insights.pitch_decks.build_retailer_pos_measurement",
                return_value=pos_with_other_store,
            ),
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="Empty Sprouts filter",
                retailer_filter="Sprouts",
            )
        kpis = deck.snapshot_payload["kpis"]
        self.assertIsNone(kpis["samplingLiftPct"])
        self.assertIsNone(kpis["incrementalLiftUnits"])
        self.assertIn("No stores", kpis["posCoverageLabel"])

    def test_passcode_attempts_are_rate_limited(self):
        with (
            patch(
                "brand_insights.pitch_decks.build_weekly_buyer_store_report",
                return_value=self._fake_report(),
            ),
            patch(
                "brand_insights.pitch_decks.build_retailer_pos_measurement",
                return_value=self._fake_pos(),
            ),
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="Rate limit deck",
                passcode="secret-code",
            )
        http = HttpClient()
        with patch(
            "brand_insights.pitch_views.hit",
            return_value=type(
                "R",
                (),
                {
                    "allowed": False,
                    "retry_after": 42,
                    "count": 99,
                    "limit": 20,
                    "window_seconds": 900,
                    "degraded": False,
                    "key": "x",
                },
            )(),
        ):
            res = http.post(
                f"/api/public/pitch/{deck.token}/",
                data=json.dumps({"passcode": "wrong"}),
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 429)
        self.assertEqual(res.json()["error"], "rate_limited")
        self.assertEqual(res["Retry-After"], "42")

    def test_public_payload_remints_photos_from_ids(self):
        toggle_photo_wall_pin(self.access_a, photo_id=self.photo.id, pinned=True)
        with (
            patch(
                "brand_insights.pitch_decks.build_weekly_buyer_store_report",
                return_value=self._fake_report(),
            ),
            patch(
                "brand_insights.pitch_decks.build_retailer_pos_measurement",
                return_value=self._fake_pos(),
            ),
            patch(
                "brand_insights.photo_wall._image_url",
                return_value="https://example.com/stale-token.jpg",
            ),
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="Remint photos",
            )
        # Stale interactive URL left in the snapshot on purpose.
        deck.snapshot_payload["photos"] = [
            {
                "id": str(self.photo.id),
                "url": "https://example.com/expired-interactive-token.jpg",
                "category": "Sampling photos",
                "caption": "",
                "store": "Sprouts",
                "retailer": "Sprouts",
                "market": "",
                "state": "",
                "eventDate": "",
                "skus": [],
            }
        ]
        deck.save(update_fields=["snapshot_payload"])
        with patch(
            "brand_insights.photo_wall._image_url",
            return_value="https://example.com/fresh-interactive.jpg",
        ):
            payload = unlocked_pitch_deck_payload(deck)
        self.assertEqual(len(payload["photos"]), 1)
        self.assertEqual(
            payload["photos"][0]["url"],
            "https://example.com/fresh-interactive.jpg",
        )

    def test_chain_scoped_buyer_proof_pack_hydrates_native_recaps_skus_voice_and_photos(
        self,
    ):
        tw_retailer = event_models.Retailer.objects.create(
            name="Total Wine & More #204",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        heb_retailer = event_models.Retailer.objects.create(
            name="H-E-B #725",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        ptype = event_models.ProductType.objects.create(
            name="Sparkling Water",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        sku_lime = event_models.Product.objects.create(
            name="Severed Lime",
            product_type=ptype,
            tenant=self.brand_a,
            created_by=self.admin,
        )
        sku_retired = event_models.Product.objects.create(
            name="Nonactive",
            product_type=ptype,
            tenant=self.brand_a,
            created_by=self.admin,
        )

        ft_number = recap_models.CustomRecapFieldType.objects.create(
            name="number",
            created_by=self.admin,
        )
        ft_textarea = recap_models.CustomRecapFieldType.objects.create(
            name="textarea",
            created_by=self.admin,
        )
        sec_kpis = recap_models.RecapSection.objects.create(
            name="KPIs & Feedback",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        f_sampled = recap_models.CustomField.objects.create(
            name="Consumers Sampled",
            custom_field_type=ft_number,
            recap_section=sec_kpis,
            custom_recap_template=self.template,
            created_by=self.admin,
        )
        f_sold_total = recap_models.CustomField.objects.create(
            name="Units Sold",
            custom_field_type=ft_number,
            recap_section=sec_kpis,
            custom_recap_template=self.template,
            created_by=self.admin,
        )
        f_sold_lime = recap_models.CustomField.objects.create(
            name="Units sold: Severed Lime",
            custom_field_type=ft_number,
            recap_section=sec_kpis,
            custom_recap_template=self.template,
            created_by=self.admin,
        )
        f_feedback = recap_models.CustomField.objects.create(
            name="Consumer Feedback",
            custom_field_type=ft_textarea,
            recap_section=sec_kpis,
            custom_recap_template=self.template,
            created_by=self.admin,
        )

        when_oct = timezone.make_aware(datetime(2026, 10, 18, 16))
        ev_tw = event_models.Event.objects.create(
            name="Total Wine demo",
            tenant=self.brand_a,
            retailer=tw_retailer,
            address="500 Lamar Blvd, Austin, TX 78703",
            date=when_oct,
            event_type=self.et,
            created_by=self.admin,
            updated_by=self.admin,
        )
        cr_tw = recap_models.CustomRecap.objects.create(
            name="Total Wine #204 recap",
            tenant=self.brand_a,
            event=ev_tw,
            retailer=tw_retailer,
            custom_recap_template=self.template,
            approved=True,
            submitted_at=when_oct,
            created_by=self.admin,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=cr_tw,
            product=sku_lime,
            quantity=80,
            created_by=self.admin,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=cr_tw,
            product=sku_retired,
            quantity=10,
            created_by=self.admin,
        )
        recap_models.CustomFieldValue.objects.bulk_create(
            [
                recap_models.CustomFieldValue(
                    custom_recap=cr_tw,
                    custom_field=f_sampled,
                    value="80",
                    created_by=self.admin,
                ),
                recap_models.CustomFieldValue(
                    custom_recap=cr_tw,
                    custom_field=f_sold_total,
                    value="28",
                    created_by=self.admin,
                ),
                recap_models.CustomFieldValue(
                    custom_recap=cr_tw,
                    custom_field=f_sold_lime,
                    value="28",
                    created_by=self.admin,
                ),
                recap_models.CustomFieldValue(
                    custom_recap=cr_tw,
                    custom_field=f_feedback,
                    value="Total Wine shoppers loved the crisp lime bite and bought 12-packs immediately.",
                    created_by=self.admin,
                ),
            ]
        )
        shelf_cat = recap_models.FileRecapCategory.objects.create(
            name="Shelf display",
            tenant=self.brand_a,
            created_by=self.admin,
        )
        tw_photo = recap_models.CustomRecapFile.objects.create(
            name="tw_shelf.jpg",
            url="recap_files/pitch-demo/tw-shelf.jpg",
            custom_recap=cr_tw,
            file_type=self.file_type,
            file_recap_category=shelf_cat,
            created_by=self.admin,
        )

        # Competing retailer in same date window — must NOT leak into Total Wine readout
        ev_heb = event_models.Event.objects.create(
            name="HEB demo",
            tenant=self.brand_a,
            retailer=heb_retailer,
            address="100 Congress Ave, Houston, TX 77002",
            date=when_oct,
            event_type=self.et,
            created_by=self.admin,
            updated_by=self.admin,
        )
        cr_heb = recap_models.CustomRecap.objects.create(
            name="HEB #725 recap",
            tenant=self.brand_a,
            event=ev_heb,
            retailer=heb_retailer,
            custom_recap_template=self.template,
            approved=True,
            submitted_at=when_oct,
            created_by=self.admin,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=cr_heb,
            product=sku_lime,
            quantity=120,
            created_by=self.admin,
        )
        recap_models.CustomFieldValue.objects.bulk_create(
            [
                recap_models.CustomFieldValue(
                    custom_recap=cr_heb,
                    custom_field=f_sampled,
                    value="120",
                    created_by=self.admin,
                ),
                recap_models.CustomFieldValue(
                    custom_recap=cr_heb,
                    custom_field=f_sold_total,
                    value="50",
                    created_by=self.admin,
                ),
                recap_models.CustomFieldValue(
                    custom_recap=cr_heb,
                    custom_field=f_feedback,
                    value="HEB shoppers asked for berry multipacks in aisle four.",
                    created_by=self.admin,
                ),
            ]
        )
        recap_models.CustomRecapFile.objects.create(
            name="heb_shelf.jpg",
            url="recap_files/pitch-demo/heb-shelf.jpg",
            custom_recap=cr_heb,
            file_type=self.file_type,
            file_recap_category=shelf_cat,
            created_by=self.admin,
        )

        with patch(
            "brand_insights.photo_wall._image_url",
            side_effect=lambda rf: f"https://cdn.example/{rf.name}",
        ):
            deck = create_buyer_pitch_deck(
                self.access_a,
                title="Total Wine Buyer Proof Pack",
                retailer_filter="Total Wine & More",
                period_start=date(2026, 10, 1),
                period_end=date(2026, 10, 31),
            )
            payload = unlocked_pitch_deck_payload(deck)

        self.assertEqual(payload["kpis"]["storesActivated"], 1)
        self.assertEqual(payload["kpis"]["totalVisits"], 1)
        self.assertEqual(payload["kpis"]["totalSamplesDistributed"], 80)
        self.assertEqual(payload["kpis"]["repObservedUnits"], 28)
        self.assertEqual(payload["kpis"]["unitsPerDemo"], 28.0)
        self.assertEqual(payload["kpis"]["conversionPct"], 35.0)
        self.assertEqual(payload["kpis"]["conversionBase"], 80)
        # A deck saved before the base was kept shows its numbers as saved.
        del deck.snapshot_payload["kpis"]["conversionBase"]
        deck.save(update_fields=["snapshot_payload"])
        deck.refresh_from_db()
        saved = unlocked_pitch_deck_payload(deck)["kpis"]
        self.assertEqual(saved["conversionPct"], 35.0)
        self.assertNotIn("conversionBase", saved)

        sku_names = [s["skuName"] for s in payload["winningSkus"]]
        self.assertEqual(sku_names, ["Severed Lime"])
        self.assertEqual(payload["winningSkus"][0]["unitsSold"], 28)
        self.assertEqual(payload["winningSkus"][0]["unitsPerDemo"], 28.0)
        self.assertEqual(payload["winningSkus"][0]["sharePct"], 100.0)
        self.assertEqual(payload["winningSkus"][0]["conversionPct"], 35.0)
        self.assertEqual(payload["winningSkus"][0]["conversionBase"], 80)

        quotes_joined = " ".join(q["quote"] for q in payload["shopperVoice"]["quotes"])
        self.assertIn("crisp lime bite", quotes_joined)
        self.assertNotIn("HEB shoppers", quotes_joined)

        self.assertEqual(len(payload["photos"]), 1)
        self.assertEqual(payload["photos"][0]["id"], str(tw_photo.id))
        self.assertIn("tw_shelf.jpg", payload["photos"][0]["url"])

        # A comment staff correct after the deck was made leaves the deck.
        comment = recap_models.CustomFieldValue.objects.get(
            custom_recap=cr_tw, custom_field=f_feedback
        )
        RecapMentionTag.objects.create(
            tenant=self.brand_a,
            recap_key=f"C{cr_tw.id}",
            source_hash=source_hash(recap_comments(self.brand_a.id)[f"C{cr_tw.id}"]),
            themes=[{"theme": "lime", "label": "Loves the lime", "polarity": "praise"}],
        )
        facts = _photo_facts_for_ids(self.brand_a.id, [tw_photo.id])
        self.assertEqual(facts[tw_photo.id]["mention_themes"], ["Loves the lime"])
        before = payload["shopperVoice"]
        said = "Total Wine shoppers loved the crisp lime bite"
        deck.snapshot_payload["winningSkus"][0]["topQuote"] = said
        sku = unlocked_pitch_deck_payload(deck)["winningSkus"][0]
        self.assertEqual(sku["topQuote"], said)
        deck.snapshot_payload["shopperVoice"]["highlights"] = [
            {"section": "liked", "text": "Shoppers loved the lime."}
        ]
        deck.snapshot_payload["shopperVoice"]["themes"] = [
            {"section": "liked", "label": "Loves the lime", "recapCount": 1,
             "quote": before["quotes"][0]["quote"]}
        ]
        comment.value = "Total Wine shoppers were in a hurry today."
        comment.save()
        after = unlocked_pitch_deck_payload(deck)
        voice = after["shopperVoice"]
        self.assertIsNone(after["winningSkus"][0]["topQuote"])
        self.assertEqual(after["winningSkus"][0]["unitsSold"], 28)
        self.assertEqual(voice["highlights"], [])
        self.assertEqual(len(before["quotes"]), 1)
        self.assertEqual(voice["quotes"], [])
        self.assertEqual(
            [(t["label"], t["quote"]) for t in voice["themes"]], [("Loves the lime", "")]
        )
        facts = _photo_facts_for_ids(self.brand_a.id, [tw_photo.id])
        self.assertEqual(facts[tw_photo.id]["mention_themes"], [])

    def test_unlocked_pitch_deck_view_emits_throttled_brand_only_open_notifications(self):
        from django.core.cache import cache

        from ambassadors.models import PushNotification

        cache.clear()
        PushNotification.objects.filter(kind="buyer_deck_opened").delete()

        deck = create_buyer_pitch_deck(
            self.access_a,
            title="Sprouts Q4 Category Review",
            buyer_name="Elena Vasquez",
            retailer_filter="Sprouts",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
        )
        unlocked_pitch_deck_payload(deck)
        deck.refresh_from_db()
        self.assertEqual(deck.view_count, 1)
        self.assertIsNotNone(deck.last_viewed_at)

        notifs = list(
            PushNotification.objects.filter(kind="buyer_deck_opened")
        )
        notified_users = {n.user_id for n in notifs}
        self.assertIn(self.brand_admin.id, notified_users)
        self.assertNotIn(self.provider_user.id, notified_users)
        self.assertTrue(any("Elena Vasquez" in n.body for n in notifs))

        # Second open within 4h increments view_count without duplicate inbox spam
        unlocked_pitch_deck_payload(deck)
        deck.refresh_from_db()
        self.assertEqual(deck.view_count, 2)
        self.assertEqual(
            PushNotification.objects.filter(kind="buyer_deck_opened").count(),
            len(notifs),
        )
