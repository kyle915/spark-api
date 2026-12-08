"""Kalshi unbranded clock in/out + photo-only standing check-in tests."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.test import Client, override_settings

from ambassadors import checkin_web
from ambassadors.recap_preview import PreviewUnavailable, build_recap_preview
from ambassadors.shift_sms import message_for
from recaps.management.commands.setup_kalshi_checkin import (
    ARCHIVED_PROGRAM_NAME,
    CODE_PREFIX,
    PHOTO_BUCKETS,
    PROGRAM_NAME,
    SPEC,
    TEMPLATE_NAME,
    TENANT_NAME,
    TENANT_SLUG,
)
from tenants.tests.base import BaseGraphQLTestCase

VALID_SECRET = "test-cron-secret-value-only-for-tests"
KALSHI_CRON_URL = "/internal/cron/setup-kalshi-checkin"

FIELD_NAMES = [f[0] for _, fields in SPEC for f in fields]


class TestKalshiSpec:
    def test_zero_custom_fields_for_photo_only_checkin(self):
        assert SPEC == []
        assert FIELD_NAMES == []

    def test_zero_brand_mentions_in_public_template_or_buckets(self):
        full_spec_text = str(SPEC) + str(PHOTO_BUCKETS) + TEMPLATE_NAME
        for forbidden in (
            "Kalshi",
            "White Claw",
            "Surge",
            "Hiyo",
            "Jimmy Johns",
            "Breakaway",
            "Dude Wipes",
        ):
            assert forbidden.lower() not in full_spec_text.lower()

    def test_photo_buckets_accept_photo_and_video(self):
        assert PHOTO_BUCKETS == [
            {
                "name": "Photos",
                "accept": "image/*,video/*",
                "helper": "Take a photo or choose from your library",
            },
        ]

    def test_brand_constants(self):
        assert CODE_PREFIX == "KA-"
        assert TEMPLATE_NAME == "Shift Photos"
        assert PROGRAM_NAME == "Event Activation"
        assert TENANT_SLUG == "kalshi"
        assert TENANT_NAME == "Kalshi"


class TestUnbrandedPhotosOnlyCheckinHelpers:
    def test_recognizes_kalshi_by_slug_request_url_name_or_code(self):
        assert checkin_web.is_unbranded_photos_only_checkin(
            SimpleNamespace(slug="kalshi", name="Kalshi", checkin_code="KA-FE8ZXR")
        )
        assert checkin_web.is_unbranded_photos_only_checkin(
            SimpleNamespace(slug="other", request_url_name="rjhq-kalshi", name="", checkin_code="")
        )
        assert checkin_web.is_unbranded_photos_only_checkin(
            SimpleNamespace(slug="other", request_url_name="", name="", checkin_code="KA-FE8ZXR")
        )
        assert not checkin_web.is_unbranded_photos_only_checkin(
            SimpleNamespace(slug="liquid-death", request_url_name="ighn-liquid-death", name="Liquid Death", checkin_code="LD-123456")
        )

    def test_brand_payload_strips_all_kalshi_identity_and_logo(self):
        tenant = SimpleNamespace(
            name="Kalshi",
            slug="kalshi",
            request_url_name="rjhq-kalshi",
            checkin_code="KA-FE8ZXR",
            image=SimpleNamespace(name="tenants/1794433508781_kalshi-logo.svg"),
            theme={"--p": "#09C285"},
        )
        brand = checkin_web._brand_payload(tenant)
        assert brand == {
            "name": "",
            "primaryColor": None,
            "image": None,
            "logoUrl": None,
            "requestUrlName": None,
        }
        assert "kalshi" not in json.dumps(brand).lower()

    def test_scrub_unbranded_checkin_text_removes_all_kalshi_variants(self):
        assert (
            checkin_web.scrub_unbranded_checkin_text(
                "10/24/2026 - West Mall Drive, Cleveland, Ohio 44114 (Kalshi)"
            )
            == "10/24/2026 - West Mall Drive, Cleveland, Ohio 44114"
        )
        assert (
            checkin_web.scrub_unbranded_checkin_text("Kalshi · Event Activation Recap")
            == "Event Activation Recap"
        )
        assert checkin_web.scrub_unbranded_checkin_text("Kalshi") == ""
        assert checkin_web.scrub_unbranded_checkin_text("rjhq-kalshi") == ""

    def test_strip_for_photos_only_leaves_zero_kalshi_mentions_anywhere(self):
        raw_payload = {
            "mode": "tenant",
            "needsEventDetails": True,
            "brand": {
                "name": "Kalshi",
                "primaryColor": "#09C285",
                "image": "https://storage.googleapis.com/sparkio-production/tenants/1794433508781_kalshi-logo.svg",
                "logoUrl": "https://storage.googleapis.com/sparkio-production/tenants/1794433508781_kalshi-logo.svg",
                "requestUrlName": "rjhq-kalshi",
            },
            "event": {
                "uuid": "01900000-0000-7000-8000-000000000001",
                "name": "10/24/2026 - West Mall Drive, Cleveland, Ohio 44114 (Kalshi)",
                "address": "West Mall Drive, Cleveland, Ohio 44114",
                "storeManagerName": "Kalshi Lead",
                "storeManagerPhone": "555-0100",
                "eventType": {"id": "139", "name": "Event Activation"},
            },
            "recentLocations": [
                {
                    "name": "10/24/2026 - West Mall Drive, Cleveland, Ohio 44114 (Kalshi)",
                    "address": "West Mall Drive, Cleveland, Ohio 44114",
                }
            ],
            "resources": [{"label": "Kalshi Guide", "kind": "pdf", "url": "https://example.com/kalshi.pdf"}],
            "trainingUrl": "https://example.com/kalshi.pdf",
            "template": {
                "id": "42",
                "name": "Kalshi · Event Activation Recap",
                "productSamples": True,
                "productSales": True,
                "sections": [
                    {
                        "id": "1",
                        "name": "Feedback",
                        "fields": [
                            {
                                "id": "99",
                                "name": "What percent of consumer had heard of or tried Kalshi before?",
                                "required": True,
                                "type": "text",
                                "options": [],
                            }
                        ],
                    }
                ],
                "products": [{"id": "1", "name": "Kalshi Merch", "imageUrl": None}],
            },
            "photoBuckets": [
                {
                    "id": "77",
                    "name": "Kalshi Activation Photos",
                    "helper": "Kalshi photos",
                    "min": 3,
                    "accept": "image/*,video/*",
                }
            ],
            "storePrepKit": {"notes": "Kalshi"},
            "productQa": {"hasNotes": True},
            "brandReadiness": {"hasHub": True},
        }
        cleaned = checkin_web.strip_for_photos_only(raw_payload)
        dumped = json.dumps(cleaned)
        assert "kalshi" not in dumped.lower()
        assert cleaned["photosOnly"] is True
        assert cleaned["timesheetOnly"] is False
        assert cleaned["recentLocations"] == []
        assert cleaned["resources"] == []
        assert cleaned["trainingUrl"] == ""
        assert cleaned["template"]["name"] == "Photos"
        assert cleaned["template"]["sections"] == []
        assert cleaned["template"]["products"] == []
        assert cleaned["photoBuckets"] == [
            {
                "id": "77",
                "name": "Photos",
                "helper": "Take a photo or choose from your library",
                "min": 0,
                "accept": "image/*,video/*",
            }
        ]
        assert cleaned["event"]["name"] == "10/24/2026 - West Mall Drive, Cleveland, Ohio 44114"

    def test_shift_sms_omits_kalshi_name_and_recap_wording(self):
        from ambassadors.models import ShiftSms

        amb = SimpleNamespace(user=SimpleNamespace(first_name="Alex"))
        ev = SimpleNamespace(
            id=1,
            tenant_id=1,
            tenant=SimpleNamespace(
                name="Kalshi",
                slug="kalshi",
                request_url_name="rjhq-kalshi",
                checkin_code="KA-FE8ZXR",
            ),
            name="10/24/2026 - West Mall Drive (Kalshi)",
            address="West Mall Drive, Cleveland, OH",
            start_time=None,
            timezone=None,
            retailer=None,
        )
        pre = message_for(
            kind=ShiftSms.KIND_PRE_SHIFT,
            ambassador=amb,
            event=ev,
            url="https://client.igniteproductions.co/checkin/KA-FE8ZXR",
        )
        due = message_for(
            kind=ShiftSms.KIND_RECAP_DUE,
            ambassador=amb,
            event=ev,
            url="https://client.igniteproductions.co/checkin/KA-FE8ZXR",
        )
        assert "kalshi" not in pre.lower()
        assert "kalshi" not in due.lower()
        assert "recap" not in pre.lower()
        assert "recap" not in due.lower()


@pytest.mark.django_db(transaction=True)
class TestKalshiSetupCommand(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.user = self.get_system_user()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

    def _run(self, **kw):
        out = io.StringIO()
        call_command("setup_kalshi_checkin", stdout=out, **kw)
        return out.getvalue()

    def test_dry_run_creates_nothing(self):
        from recaps.models import CustomRecapTemplate
        from tenants.models import Tenant

        log = self._run(tenant="kalshi")
        assert "DRY-RUN" in log
        assert TENANT_NAME in log
        assert not Tenant.objects.filter(slug=TENANT_SLUG).exists()
        assert not CustomRecapTemplate.objects.filter(name=TEMPLATE_NAME).exists()

    def test_apply_creates_zero_field_photo_template_and_preserves_existing_code(self):
        from recaps.models import CustomField, CustomRecapTemplate, FileRecapCategory
        from tenants.models import Tenant

        log = self._run(tenant="kalshi", apply=True)
        assert "APPLIED" in log
        tenant = Tenant.objects.get(slug=TENANT_SLUG)
        tenant.checkin_code = "KA-FE8ZXR"
        tenant.save(update_fields=["checkin_code"])

        log2 = self._run(tenant="kalshi", apply=True)
        tenant.refresh_from_db()
        assert tenant.checkin_code == "KA-FE8ZXR"
        assert "already set" in log2
        assert tenant.checkin_location_mode == Tenant.CHECKIN_LOCATION_ADDRESS
        assert tenant.checkin_photo_buckets == {PROGRAM_NAME: PHOTO_BUCKETS}
        assert tenant.checkin_event_type is not None
        assert tenant.checkin_event_type.name == PROGRAM_NAME
        assert list(
            tenant.checkin_event_types.values_list("name", flat=True)
        ) == [PROGRAM_NAME]
        assert FileRecapCategory.objects.filter(tenant=tenant, name="Photos").exists()

        tpl = CustomRecapTemplate.objects.get(tenant=tenant, name=TEMPLATE_NAME)
        assert CustomField.objects.filter(custom_recap_template=tpl).count() == 0
        assert tpl.event_type.name == PROGRAM_NAME
        assert tpl.product_samples is False

        with pytest.raises(PreviewUnavailable):
            build_recap_preview("KA-FE8ZXR")

    def test_apply_archives_legacy_template_with_recaps_without_data_loss(self):
        from django.utils import timezone

        from events.models import Event
        from recaps.models import (
            CustomField,
            CustomFieldValue,
            CustomRecap,
            CustomRecapFieldType,
            CustomRecapTemplate,
            RecapSection,
        )
        from tenants.models import Tenant

        self._run(tenant="kalshi", apply=True)
        tenant = Tenant.objects.get(slug=TENANT_SLUG)
        et = tenant.checkin_event_type
        # Remove fresh template to simulate pre-migration prod state with a filed recap
        CustomRecapTemplate.objects.filter(tenant=tenant, name=TEMPLATE_NAME).delete()

        legacy_tpl = CustomRecapTemplate.objects.create(
            tenant=tenant,
            name="Kalshi · Event Activation Recap",
            event_type=et,
            created_by=self.user,
        )
        sec = RecapSection.objects.create(
            tenant=tenant, name="Feedback", order=0, created_by=self.user
        )
        ft, _ = CustomRecapFieldType.objects.get_or_create(
            name="text", defaults={"created_by": self.user}
        )
        cf = CustomField.objects.create(
            custom_recap_template=legacy_tpl,
            recap_section=sec,
            custom_field_type=ft,
            name="What percent of consumer had heard of or tried Kalshi before?",
            required=True,
            created_by=self.user,
        )
        ev = Event.objects.create(
            name="10/24/2026 - West Mall Drive (Kalshi)",
            tenant=tenant,
            event_type=et,
            date=timezone.now(),
            created_by=self.user,
        )
        recap = CustomRecap.objects.create(
            name=ev.name,
            event=ev,
            tenant=tenant,
            custom_recap_template=legacy_tpl,
            submitted_at=timezone.now(),
            created_by=self.user,
        )
        CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=cf,
            value="40%",
            created_by=self.user,
        )

        self._run(tenant="kalshi", apply=True)

        legacy_tpl.refresh_from_db()
        assert legacy_tpl.event_type.name == ARCHIVED_PROGRAM_NAME
        assert CustomFieldValue.objects.filter(custom_recap=recap).count() == 1

        active_tpls = list(
            CustomRecapTemplate.objects.filter(tenant=tenant, event_type=et)
        )
        assert len(active_tpls) == 1
        assert active_tpls[0].name == TEMPLATE_NAME
        assert CustomField.objects.filter(custom_recap_template=active_tpls[0]).count() == 0

        resolved = checkin_web.resolve_template_for_event(ev)
        assert resolved is not None
        assert resolved.id == active_tpls[0].id


@pytest.mark.django_db
class TestKalshiSetupCronView:
    def test_valid_secret_fires_command(self):
        client = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            from unittest.mock import patch

            with patch("digest.cron_views.call_command") as mock_call:
                resp = client.post(
                    KALSHI_CRON_URL,
                    {"tenant": "kalshi"},
                    HTTP_X_CRON_SECRET=VALID_SECRET,
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["apply"] is False
        mock_call.assert_called_once()
        assert mock_call.call_args[0][0] == "setup_kalshi_checkin"

    def test_bad_secret_returns_401(self):
        client = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            from unittest.mock import patch

            with patch("digest.cron_views.call_command") as mock_call:
                resp = client.post(
                    KALSHI_CRON_URL,
                    HTTP_X_CRON_SECRET="wrong",
                )
        assert resp.status_code == 401
        mock_call.assert_not_called()
