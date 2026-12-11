"""Strength of Nature (Motions Xpress) Event walk-up setup tests."""

from __future__ import annotations

import io
import re
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Q
from django.test import Client, override_settings

from recaps.management.commands.setup_strength_of_nature_checkin import (
    CODE_PREFIX,
    EVENT_SPEC_FIELDS,
    PHOTO_BUCKETS,
    PRODUCTS,
    PRODUCT_TYPE_NAME,
    PROGRAM_NAME,
    ROLE_ID_ADMIN,
    SAMPLE_QTY_LAYOUT,
    TEAM_RECAP_LABEL,
    TEAM_RECAP_TITLE,
    TEMPLATE_NAME,
    TENANT_NAME,
    TENANT_SLUG,
    build_spec,
)
from recaps.metric_mapping import (
    BRAND_AWARE,
    CONSUMERS_SAMPLED,
    FIRST_TIME,
    SAMPLES_GIVEN,
    WILLING_TO_BUY,
    vocabulary_metrics,
)
from recaps.types import _sold_unit_lines
from tenants.tests.base import BaseGraphQLTestCase

VALID_SECRET = "test-cron-secret-value-only-for-tests"
SON_CRON_URL = "/internal/cron/setup-strength-of-nature-checkin"


class TestStrengthOfNatureSpec:
    def test_brand_and_catalog_constants(self):
        assert TENANT_NAME == "Strength of Nature"
        assert TENANT_SLUG == "strength-of-nature"
        assert CODE_PREFIX == "SON-"
        assert TEMPLATE_NAME == "Strength of Nature · Event Recap"
        assert PROGRAM_NAME == "Event"
        assert PRODUCT_TYPE_NAME == "Motions"
        assert PRODUCTS == [
            {"name": "Motions Xpress", "product_type": "Motions", "sku": ""}
        ]
        assert SAMPLE_QTY_LAYOUT == {
            "sampleQtyLabel": "Samples distributed",
            "sampleQtyTotalLabel": "Total samples distributed",
        }
        assert TEAM_RECAP_LABEL == "Submitted by Strength of Nature team"
        assert TEAM_RECAP_TITLE == "Strength of Nature · Client team recaps (no clock)"

    def test_photo_buckets(self):
        assert [b["name"] for b in PHOTO_BUCKETS] == [
            "Activation Set Up",
            "Consumer Sampling Pictures",
            "Expense Receipts",
        ]
        for bucket in PHOTO_BUCKETS:
            assert "capture" not in bucket
            assert "camera" not in str(bucket).lower()

    def test_zero_beverage_or_other_brand_copy(self):
        blob = (
            str(EVENT_SPEC_FIELDS)
            + str(PHOTO_BUCKETS)
            + str(SAMPLE_QTY_LAYOUT)
            + TEMPLATE_NAME
            + TENANT_NAME
        )
        for pattern in (
            r"\bcans?\b",
            r"\bpours?\b",
            r"\btast(?:e|ing)\b",
            r"\bdrinks?\b",
            r"\bflavors?\b",
            r"21\+",
            r"liquid death",
            r"dude wipes",
            r"feel free",
            r"white claw",
            r"\btorch\b",
            r"\bkalshi\b",
        ):
            assert not re.search(pattern, blob, re.IGNORECASE), (
                f"Unexpected beverage/other-brand wording matched {pattern!r}"
            )

    def test_vocabulary_metrics_and_no_sold_lines(self):
        spec = build_spec(["Motions — Motions Xpress"])
        field_names = [fname for _, fields in spec for fname, *_ in fields]
        assert len(spec) == 4
        assert len(field_names) == 18

        mapped = vocabulary_metrics(field_names)
        assert mapped["How many TOTAL consumers did you sample?"] == CONSUMERS_SAMPLED
        assert mapped["Total samples distributed"] == SAMPLES_GIVEN
        assert mapped["First Time consumers?"] == FIRST_TIME
        assert (
            mapped[
                "How many consumers that were engaged with knew about Motions Xpress?"
            ]
            == BRAND_AWARE
        )
        assert (
            mapped[
                "How many consumers would be willing to purchase Motions Xpress "
                "after learning about / trying it?"
            ]
            == WILLING_TO_BUY
        )
        assert _sold_unit_lines([(n, "5") for n in field_names]) == []

    def test_kinds_are_canonical_and_not_image(self):
        kinds = {
            kind
            for _, fields in build_spec(["Motions — Motions Xpress"])
            for _, kind, *_ in fields
        }
        assert kinds <= {"text", "number", "longtext", "select", "multiselect"}
        assert "image" not in kinds

    def test_orm_queries_compile_cleanly(self):
        from tenants.models import Tenant, TenantedUser

        User = get_user_model()
        for qs in (
            Tenant.objects.filter(slug__iexact=TENANT_SLUG).order_by("id"),
            User.objects.filter(
                Q(role_id=ROLE_ID_ADMIN) | Q(is_superuser=True) | Q(is_staff=True),
                is_active=True,
            )
            .distinct()
            .order_by("id"),
            TenantedUser.objects.filter(is_active=True).order_by("id"),
        ):
            sql, _params = qs.query.get_compiler("default").as_sql()
            assert sql


@pytest.mark.django_db(transaction=True)
class TestStrengthOfNatureSetupCommand(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.user = self.get_system_user()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])

    def _run(self, **kw):
        out = io.StringIO()
        call_command("setup_strength_of_nature_checkin", stdout=out, **kw)
        return out.getvalue()

    def test_dry_run_creates_nothing(self):
        from events.models import Product
        from recaps.models import CustomRecapTemplate
        from tenants.models import Tenant

        log = self._run(tenant="strength-of-nature")
        assert "DRY-RUN" in log
        assert TENANT_NAME in log
        assert "Motions Xpress" in log
        assert not Tenant.objects.filter(slug=TENANT_SLUG).exists()
        assert not CustomRecapTemplate.objects.filter(name=TEMPLATE_NAME).exists()
        assert not Product.objects.filter(name="Motions Xpress").exists()

    def test_unrelated_or_substring_tenant_needle_is_rejected(self):
        from tenants.models import Tenant

        other = self.create_tenant(
            name="Strength of Nature Extra",
            slug="strength-of-nature-extra",
            request_url_name="strength-of-nature-extra",
        )
        for bad in ("torch", "strength-of-nature-extra"):
            with pytest.raises(CommandError, match="not the Strength of Nature tenant"):
                self._run(tenant=bad)
        other.refresh_from_db()
        assert other.checkin_code in (None, "")
        assert not Tenant.objects.filter(slug=TENANT_SLUG).exists()

    def test_apply_creates_tenant_catalog_template_admin_links_and_preview(self):
        from ambassadors import checkin_web
        from ambassadors.recap_preview import build_recap_preview
        from events.models import (
            EventStatus,
            EventType,
            Product,
            ProductType,
            RequestStatus,
            RequestType,
        )
        from jobs.models import RateType
        from recaps.models import (
            CustomField,
            CustomRecapTemplate,
            FileRecapCategory,
            TypeOfGood,
        )
        from tenants.models import Tenant, TenantedUser

        log = self._run(tenant="strength-of-nature", apply=True)
        assert "APPLIED" in log

        tenant = Tenant.objects.get(slug=TENANT_SLUG)
        assert tenant.name == TENANT_NAME
        assert tenant.request_url_name == TENANT_SLUG
        assert tenant.auto_approve_requests is False
        assert tenant.checkin_code and tenant.checkin_code.startswith("SON-")
        assert tenant.checkin_team_code and tenant.checkin_team_code.startswith("SON-")
        assert tenant.checkin_team_code != tenant.checkin_code
        assert tenant.checkin_team_label == TEAM_RECAP_LABEL
        assert tenant.checkin_team_title == TEAM_RECAP_TITLE
        assert checkin_web.is_recap_only_code(tenant.checkin_team_code, tenant) is True
        assert checkin_web.is_third_party_code(tenant.checkin_team_code, tenant) is False
        assert tenant.checkin_location_mode == Tenant.CHECKIN_LOCATION_ADDRESS
        assert tenant.checkin_photo_buckets == {PROGRAM_NAME: PHOTO_BUCKETS}
        assert tenant.checkin_event_type is not None
        assert tenant.checkin_event_type.name == PROGRAM_NAME
        assert tenant.checkin_event_type.is_default is True
        assert list(tenant.checkin_event_types.values_list("name", flat=True)) == [
            PROGRAM_NAME
        ]

        # Zero onboarding seed gaps.
        assert FileRecapCategory.objects.filter(tenant=tenant).count() >= 3
        assert EventType.objects.filter(tenant=tenant).exists()
        assert EventStatus.objects.filter(tenant=tenant).exists()
        assert RequestType.objects.filter(tenant=tenant).exists()
        assert RequestStatus.objects.filter(tenant=tenant, name="Pending", is_default=True).exists()
        assert RateType.objects.filter(tenant=tenant).exists()
        assert TypeOfGood.objects.filter(tenant=tenant).exists()

        # Admin membership linked so workspace is immediately visible.
        assert TenantedUser.objects.filter(
            user=self.user, tenant=tenant, is_active=True
        ).exists()

        # Motions Xpress product catalog.
        product = Product.objects.get(tenant=tenant, name="Motions Xpress")
        assert product.product_type is not None
        assert product.product_type.name == PRODUCT_TYPE_NAME
        assert product.is_archived is False

        # Recap template & fields.
        tpl = CustomRecapTemplate.objects.get(tenant=tenant, name=TEMPLATE_NAME)
        assert tpl.event_type.name == PROGRAM_NAME
        assert tpl.product_samples is True
        assert tpl.sales_performance is False
        assert tpl.layout["sampleQtyLabel"] == "Samples distributed"
        assert tpl.layout["sampleQtyTotalLabel"] == "Total samples distributed"
        fields = list(
            CustomField.objects.filter(custom_recap_template=tpl).order_by(
                "recap_section__order", "order", "id"
            )
        )
        assert len(fields) == 18
        ps_field = next(f for f in fields if f.name == "Products Sampled")
        assert ps_field.options == ["Motions — Motions Xpress"]

        # Live public check-in preview matches.
        preview = build_recap_preview(tenant.checkin_code)
        assert preview["brand"]["name"] == TENANT_NAME
        assert preview["template"]["name"] == TEMPLATE_NAME
        assert preview["template"]["productSamples"] is True
        assert preview["template"]["sampleQtyLabel"] == "Samples distributed"
        assert preview["template"]["products"] == [
            {"name": "Motions Xpress", "category": "Motions"}
        ]
        assert [b["name"] for b in preview["photoBuckets"]] == [
            "Activation Set Up",
            "Consumer Sampling Pictures",
            "Expense Receipts",
        ]
        team_preview = build_recap_preview(tenant.checkin_team_code)
        assert team_preview["template"]["name"] == TEMPLATE_NAME

        # Idempotent re-run: preserves BOTH codes AND any extra SKU added later.
        code = tenant.checkin_code
        team_code = tenant.checkin_team_code
        ptype = ProductType.objects.get(tenant=tenant, name=PRODUCT_TYPE_NAME)
        Product.objects.create(
            tenant=tenant,
            product_type=ptype,
            name="Motions Xpress 1.0 Natural Black",
            created_by=self.user,
        )
        log2 = self._run(tenant="strength-of-nature", apply=True)
        tenant.refresh_from_db()
        assert tenant.checkin_code == code
        assert tenant.checkin_team_code == team_code
        assert "already set" in log2
        assert Product.objects.filter(tenant=tenant).count() == 2
        ps_field.refresh_from_db()
        assert ps_field.options == [
            "Motions — Motions Xpress",
            "Motions — Motions Xpress 1.0 Natural Black",
        ]


@pytest.mark.django_db
class TestStrengthOfNatureSetupCronView:
    def test_valid_secret_fires_command(self):
        client = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            with patch("digest.cron_views.call_command") as mock_call:
                resp = client.post(
                    SON_CRON_URL,
                    {"tenant": "strength-of-nature"},
                    HTTP_X_CRON_SECRET=VALID_SECRET,
                )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["apply"] is False
        mock_call.assert_called_once()
        assert mock_call.call_args[0][0] == "setup_strength_of_nature_checkin"

    def test_command_error_returns_400(self):
        client = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            with patch(
                "digest.cron_views.call_command",
                side_effect=CommandError("not the Strength of Nature tenant"),
            ):
                resp = client.post(
                    SON_CRON_URL,
                    {"tenant": "torch"},
                    HTTP_X_CRON_SECRET=VALID_SECRET,
                )
        assert resp.status_code == 400
        assert resp.json()["error"] == "bad-input"

    def test_bad_secret_returns_401(self):
        client = Client()
        with override_settings(INTERNAL_CRON_SECRET=VALID_SECRET):
            with patch("digest.cron_views.call_command") as mock_call:
                resp = client.post(
                    SON_CRON_URL,
                    HTTP_X_CRON_SECRET="wrong",
                )
        assert resp.status_code == 401
        mock_call.assert_not_called()
