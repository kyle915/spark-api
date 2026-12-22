"""Rule-based recap review checks (roadmap #3): deterministic, no AI/score."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from ambassadors.models import Attendance, FileType, Source
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import models as recap_models
from recaps.recap_review_checks import (
    flagged_review_checks,
    flagged_review_checks_for_ids,
    recap_review_checks,
)


def _staff_checks(recap):
    return _by_code(
        recap_review_checks(recap.id, is_custom=True, include_staff_only=True)
    )


def _by_code(result):
    return {c["code"]: c for c in result}


@pytest.mark.django_db(transaction=True)
class TestRecapReviewChecks(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Review Brand")
        self.tenant.checkin_photo_buckets = [
            {"name": "Sampling Photos"},
            {"name": "Product Spend", "min": 1},
            {"name": "Optional Extra", "min": 0},
        ]
        self.tenant.save(update_fields=["checkin_photo_buckets"])
        start = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        self.event = self.create_event(
            name="Store Demo", tenant=self.tenant,
            start_time=start, end_time=start + timedelta(hours=2),
        )
        # create_event may not accept times; set explicitly.
        self.event.start_time = start
        self.event.end_time = start + timedelta(hours=2)
        self.event.coordinates = [40.0, -74.0]
        self.event.save()
        self.file_type = FileType.objects.create(name="image", created_by=self.system_user)
        self.sampling_cat = recap_models.FileRecapCategory.objects.create(
            name="Sampling Photos", tenant=self.tenant, created_by=self.system_user)
        self.spend_cat = recap_models.FileRecapCategory.objects.create(
            name="Product Spend", tenant=self.tenant, created_by=self.system_user)
        self.event_type = self.create_event_type(name="Retail Sampling", tenant=self.tenant)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Review Template", event_type=self.event_type, tenant=self.tenant,
            created_by=self.system_user)
        self.field_type = recap_models.CustomRecapFieldType.objects.create(
            name="text", created_by=self.system_user)
        self.section = recap_models.RecapSection.objects.create(
            name="S", tenant=self.tenant, created_by=self.system_user)

    def _recap(self, **kw):
        defaults = dict(name="custom", event=self.event, tenant=self.tenant,
                        custom_recap_template=self.template,
                        created_by=self.system_user, updated_by=self.system_user,
                        total_engagements=100)
        defaults.update(kw)
        return recap_models.CustomRecap.objects.create(**defaults)

    def _file(self, recap, blob, cat=None):
        return recap_models.CustomRecapFile.objects.create(
            name=blob, url=blob, file_type=self.file_type, custom_recap=recap,
            file_recap_category=cat, created_by=self.system_user)

    def _value(self, recap, name, value):
        field = recap_models.CustomField.objects.create(
            name=name, custom_recap_template=self.template,
            custom_field_type=self.field_type, recap_section=self.section,
            created_by=self.system_user)
        return recap_models.CustomFieldValue.objects.create(
            custom_recap=recap, custom_field=field, value=value,
            created_by=self.system_user)

    def _attendance(self, recap, coords, when):
        source, _ = Source.objects.get_or_create(name="clock_in")
        return Attendance.objects.create(
            clock_time=when, coordinates=coords, event=self.event,
            ambassador=recap.ambassador, source=source)

    def test_clean_recap_passes_and_optional_bucket_skipped(self):
        recap = self._recap()
        self._file(recap, "recap_files/a.jpg", self.sampling_cat)
        self._file(recap, "recap_files/b.jpg", self.spend_cat)
        checks = _staff_checks(recap)
        assert checks["photo_buckets"]["status"] == "pass"
        assert checks["duplicate_photos"]["status"] == "pass"
        assert checks["engagements_rate"]["status"] == "pass"
        assert checks["gps_distance"]["status"] == "na"  # no clock fix yet

    def test_engagements_rate_flags_only_absurd(self):
        recap = self._recap(total_engagements=5000)  # 2500/hr over 2h
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["engagements_rate"]["status"] == "flag"
        assert "5000" in checks["engagements_rate"]["label"]

    def test_engagements_rate_busy_but_plausible_passes(self):
        recap = self._recap(total_engagements=500)  # 250/hr over 2h
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["engagements_rate"]["status"] == "pass"

    def test_gps_far_flags_and_shows_distance(self):
        recap = self._recap()
        self._attendance(recap, [41.0, -74.0], timezone.now())  # ~69 mi north
        checks = _staff_checks(recap)
        assert checks["gps_distance"]["status"] == "flag"
        assert "mi" in checks["gps_distance"]["label"]

    def _punch(self, recap, kind, coords, when):
        source, _ = Source.objects.get_or_create(name=kind)
        return Attendance.objects.create(
            clock_time=when, coordinates=coords, event=self.event,
            ambassador=recap.ambassador, source=source)

    def test_clock_out_far_from_venue_flags(self):
        recap = self._recap()
        t0 = self.event.start_time
        self._punch(recap, "clock_in", [40.0005, -74.0005], t0)
        self._punch(recap, "clock_out", [40.09, -74.0], t0 + timedelta(hours=2))  # ~6 mi
        checks = _staff_checks(recap)
        assert checks["gps_distance"]["status"] == "pass"
        assert checks["clock_out_distance"]["status"] == "flag"
        assert "mi" in checks["clock_out_distance"]["label"]

    def test_clock_out_near_passes_and_missing_fix_is_na(self):
        recap = self._recap()
        t0 = self.event.start_time
        self._punch(recap, "clock_in", [40.0005, -74.0005], t0)
        checks = _staff_checks(recap)
        assert checks["clock_out_distance"]["status"] == "na"
        assert checks["shift_overrun"]["status"] == "na"
        self._punch(recap, "clock_out", [40.0005, -74.0005], t0 + timedelta(hours=2))
        checks = _staff_checks(recap)
        assert checks["clock_out_distance"]["status"] == "pass"

    def test_shift_overrun_flags_a_forgotten_clock_out(self):
        recap = self._recap()
        t0 = self.event.start_time
        self._punch(recap, "clock_in", None, t0)
        self._punch(recap, "clock_out", None, t0 + timedelta(hours=7, minutes=9))
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["shift_overrun"]["status"] == "flag"  # 7h for a 2h shift
        assert "late check-out" in checks["shift_overrun"]["label"]

    def test_shift_a_little_over_passes(self):
        recap = self._recap()
        t0 = self.event.start_time
        self._punch(recap, "clock_in", None, t0)
        self._punch(recap, "clock_out", None, t0 + timedelta(hours=2, minutes=45))
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["shift_overrun"]["status"] == "pass"

    def test_gps_near_passes(self):
        recap = self._recap()
        self._attendance(recap, [40.001, -74.001], timezone.now())
        checks = _staff_checks(recap)
        assert checks["gps_distance"]["status"] == "pass"

    def test_missing_bucket_named(self):
        recap = self._recap()
        self._file(recap, "recap_files/a.jpg", self.spend_cat)
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["photo_buckets"]["status"] == "flag"
        assert "Sampling Photos" in checks["photo_buckets"]["label"]
        assert "Optional Extra" not in checks["photo_buckets"]["label"]

    def test_duplicate_photo_flagged(self):
        recap = self._recap()
        self._file(recap, "recap_files/same.jpg", self.sampling_cat)
        self._file(recap, "recap_files/same.jpg", self.sampling_cat)
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["duplicate_photos"]["status"] == "flag"
        assert "same.jpg" in checks["duplicate_photos"]["label"]

    def test_spend_without_receipt_flagged(self):
        recap = self._recap()
        self._file(recap, "recap_files/a.jpg", self.sampling_cat)
        self._value(recap, "Total spend", "42.50")
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["spend_without_receipt"]["status"] == "flag"
        assert "42.50" in checks["spend_without_receipt"]["label"]

    def test_spend_with_product_spend_photo_passes(self):
        recap = self._recap()
        self._file(recap, "recap_files/a.jpg", self.spend_cat)
        self._value(recap, "Product Spend", "42.50")
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["spend_without_receipt"]["status"] == "pass"

    def test_no_spend_is_na_and_missing_recap_all_na(self):
        recap = self._recap()
        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["spend_without_receipt"]["status"] == "na"
        missing = recap_review_checks(999_999_999, is_custom=True)
        assert all(c["status"] == "na" for c in missing)
        assert recap_review_checks("nope") == missing or all(
            c["status"] == "na" for c in recap_review_checks("nope"))

    def test_legacy_recap_shape(self):
        recap = recap_models.Recap.objects.create(
            name="legacy", event=self.event, total_engagements=10,
            account_spend_amount="25.00",
            created_by=self.system_user, updated_by=self.system_user)
        recap_models.RecapFile.objects.create(
            name="x.jpg", file="recap_files/x.jpg", file_type=self.file_type,
            recap=recap, file_recap_category=self.sampling_cat,
            created_by=self.system_user)
        checks = _by_code(recap_review_checks(recap.id, is_custom=False))
        assert checks["engagements_rate"]["status"] == "pass"
        assert checks["spend_without_receipt"]["status"] == "flag"


@pytest.mark.django_db(transaction=True)
class TestRecapReviewChecksResolver(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Resolver Brand")
        start = timezone.now().replace(hour=10, minute=0, second=0, microsecond=0)
        self.event = self.create_event(name="Demo", tenant=self.tenant)
        self.event.start_time = start
        self.event.end_time = start + timedelta(hours=2)
        self.event.save()
        self.admin = self.create_user(
            username="review-admin", email="review-admin@test.com",
            role=self.roles["spark_admin"])
        self.event_type = self.create_event_type(name="Retail", tenant=self.tenant)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="T", event_type=self.event_type, tenant=self.tenant,
            created_by=self.system_user)
        self.recap = recap_models.CustomRecap.objects.create(
            name="c", event=self.event, tenant=self.tenant,
            custom_recap_template=self.template, total_engagements=5000,
            created_by=self.system_user, updated_by=self.system_user)

    @pytest.mark.asyncio
    async def test_resolver_returns_checks_and_missing_is_na(self):
        result = await self._execute_query_authenticated(
            """
            query Q($recapId: ID!, $isCustom: Boolean) {
              recapReviewChecks(recapId: $recapId, isCustom: $isCustom) {
                code label status detail
              }
            }
            """,
            {"recapId": str(self.recap.id), "isCustom": True},
            self.admin, self.endpoint_path)
        assert result.errors is None, f"errored: {result.errors}"
        checks = {c["code"]: c for c in result.data["recapReviewChecks"]}
        assert checks["engagements_rate"]["status"] == "flag"
        missing = await self._execute_query_authenticated(
            """
            query Q($recapId: ID!) {
              recapReviewChecks(recapId: $recapId) { code status }
            }
            """,
            {"recapId": "987654321"}, self.admin, self.endpoint_path)
        assert missing.errors is None
        assert all(c["status"] == "na" for c in missing.data["recapReviewChecks"])

    @pytest.mark.asyncio
    async def test_batched_review_flags_returns_flagged_only(self):
        from asgiref.sync import sync_to_async

        clean = await sync_to_async(
            recap_models.CustomRecap.objects.create, thread_sensitive=True
        )(
            name="clean", event=self.event, tenant=self.tenant,
            custom_recap_template=self.template, total_engagements=40,
            created_by=self.system_user, updated_by=self.system_user)
        result = await self._execute_query_authenticated(
            """
            query Q($ids: [ID!]!, $isCustom: Boolean!) {
              recapReviewFlags(recapIds: $ids, isCustom: $isCustom) {
                recapId
                flags { code label }
              }
            }
            """,
            {
                "ids": [str(self.recap.id), str(clean.id)],
                "isCustom": True,
            },
            self.admin,
            self.endpoint_path,
        )
        assert result.errors is None, f"errored: {result.errors}"
        by_id = {
            str(row["recapId"]): row["flags"]
            for row in result.data["recapReviewFlags"]
        }
        flagged_codes = {f["code"] for f in by_id[str(self.recap.id)]}
        assert "engagements_rate" in flagged_codes
        assert by_id[str(clean.id)] == []

    def test_flagged_helpers_omit_pass_and_na(self):
        flags = flagged_review_checks(self.recap.id, is_custom=True)
        assert any(f["code"] == "engagements_rate" for f in flags)
        assert all("status" not in f for f in flags)
        batched = flagged_review_checks_for_ids(
            [self.recap.id], is_custom=True
        )
        assert batched[self.recap.id] == flags

    @pytest.mark.asyncio
    async def test_ba_submit_checks_reach_the_reviewer(self):
        """What the check-in found at submit, through the real schema, in
        the detail checks and the Needs-review flags."""
        from asgiref.sync import sync_to_async

        payload = {
            "version": 1,
            "checkedAt": "2026-11-24T17:00:00+00:00",
            "items": [
                {
                    "code": "sold_line_zero",
                    "severity": "warning",
                    "message": "You entered 15 for “4-for-$6 upgrades” but 0 "
                    "for “$1 tins sold”. Is that right?",
                    "staff": "15 “4-for-$6 upgrades”, 0 “$1 tins sold”",
                    "fieldIds": ["11", "12"],
                    "confirmed": True,
                    "shown": True,
                },
                {
                    "code": "clock_out_before_in",
                    "severity": "error",
                    "message": "Your clock-out is earlier than your clock-in.",
                    "staff": "Clock-out recorded before clock-in",
                    "fieldIds": [],
                    "confirmed": False,
                    "shown": False,
                },
            ],
        }
        await sync_to_async(
            recap_models.CustomRecap.objects.filter(id=self.recap.id).update,
            thread_sensitive=True,
        )(submit_checks=payload)

        result = await self._execute_query_authenticated(
            """
            query Q($recapId: ID!, $isCustom: Boolean) {
              recapReviewChecks(recapId: $recapId, isCustom: $isCustom) {
                code label status detail
              }
            }
            """,
            {"recapId": str(self.recap.id), "isCustom": True},
            self.admin, self.endpoint_path)
        assert result.errors is None, f"errored: {result.errors}"
        checks = {c["code"]: c for c in result.data["recapReviewChecks"]}
        upgrades = checks["ba_check_sold_line_zero"]
        assert upgrades["status"] == "flag"
        assert upgrades["label"] == (
            "BA confirmed: 15 “4-for-$6 upgrades”, 0 “$1 tins sold”"
        )
        assert upgrades["detail"].startswith("Worth a look. The BA was asked:")
        clock = checks["ba_check_clock_out_before_in"]
        assert clock["label"] == "Found at submit: Clock-out recorded before clock-in"
        assert clock["detail"].startswith("Likely error.")

        flags = await self._execute_query_authenticated(
            """
            query Q($ids: [ID!]!, $isCustom: Boolean!) {
              recapReviewFlags(recapIds: $ids, isCustom: $isCustom) {
                recapId
                flags { code label }
              }
            }
            """,
            {"ids": [str(self.recap.id)], "isCustom": True},
            self.admin, self.endpoint_path)
        assert flags.errors is None, f"errored: {flags.errors}"
        codes = {f["code"] for f in flags.data["recapReviewFlags"][0]["flags"]}
        assert {"ba_check_sold_line_zero", "ba_check_clock_out_before_in"} <= codes

        # A brand user of the SAME tenant never gets them, by either field, on a
        # recap the brand can open.
        self.recap.approved = True
        await sync_to_async(self.recap.save)(update_fields=["approved"])
        client = await sync_to_async(self.create_user, thread_sensitive=True)(
            username="review-client", email="review-client@brand-example.com",
            role=self.roles["client"])
        await sync_to_async(self.create_tenanted_user, thread_sensitive=True)(
            client, self.tenant)
        as_client = await self._execute_query_authenticated(
            """
            query Q($recapId: ID!, $isCustom: Boolean) {
              recapReviewChecks(recapId: $recapId, isCustom: $isCustom) {
                code label status detail
              }
            }
            """,
            {"recapId": str(self.recap.id), "isCustom": True},
            client, self.endpoint_path)
        assert as_client.errors is None, f"errored: {as_client.errors}"
        client_codes = [c["code"] for c in as_client.data["recapReviewChecks"]]
        # Same tenant, so the ordinary checks still come back...
        assert "engagements_rate" in client_codes
        # ...but nothing the BA was asked at submit.
        assert not any(code.startswith("ba_check_") for code in client_codes)
        assert "BA confirmed" not in str(as_client.data)

        client_flags = await self._execute_query_authenticated(
            """
            query Q($ids: [ID!]!, $isCustom: Boolean!) {
              recapReviewFlags(recapIds: $ids, isCustom: $isCustom) {
                recapId
                flags { code label }
              }
            }
            """,
            {"ids": [str(self.recap.id)], "isCustom": True},
            client, self.endpoint_path)
        assert client_flags.errors is None, f"errored: {client_flags.errors}"
        flag_codes = {
            f["code"] for f in client_flags.data["recapReviewFlags"][0]["flags"]
        }
        assert "engagements_rate" in flag_codes
        assert not any(code.startswith("ba_check_") for code in flag_codes)

        # Needs-eyes triage is staff only as a whole; staff see the reason.
        triage_q = """
            query Q($ids: [ID!]!, $isCustom: Boolean!) {
              recapReviewTriage(recapIds: $ids, isCustom: $isCustom) {
                recapId label reasons { code label source }
              }
            }
            """
        staff_triage = await self._execute_query_authenticated(
            triage_q, {"ids": [str(self.recap.id)], "isCustom": True},
            self.admin, self.endpoint_path)
        assert staff_triage.errors is None, f"errored: {staff_triage.errors}"
        reasons = {
            r["code"] for r in staff_triage.data["recapReviewTriage"][0]["reasons"]
        }
        assert "ba_check_sold_line_zero" in reasons
        client_triage = await self._execute_query_authenticated(
            triage_q, {"ids": [str(self.recap.id)], "isCustom": True},
            client, self.endpoint_path)
        assert client_triage.errors is not None or not client_triage.data

    def test_staff_only_rows_are_off_unless_asked_for(self):
        recap_models.CustomRecap.objects.filter(id=self.recap.id).update(
            submit_checks={"items": [{
                "code": "sold_total_zero", "severity": "error",
                "message": "m", "staff": "s", "confirmed": True, "shown": True,
            }]}
        )
        plain = [c["code"] for c in recap_review_checks(self.recap.id, is_custom=True)]
        staff = [
            c["code"]
            for c in recap_review_checks(
                self.recap.id, is_custom=True, include_staff_only=True
            )
        ]
        assert "ba_check_sold_total_zero" not in plain
        assert "ba_check_sold_total_zero" in staff
        assert flagged_review_checks_for_ids([self.recap.id], is_custom=True)[
            self.recap.id
        ] == [f for f in flagged_review_checks(self.recap.id, is_custom=True)]
        assert not any(
            f["code"].startswith("ba_check_")
            for f in flagged_review_checks(self.recap.id, is_custom=True)
        )

    def test_old_recaps_without_submit_checks_are_unchanged(self):
        recap_models.CustomRecap.objects.filter(id=self.recap.id).update(
            submit_checks=None
        )
        codes = [
            c["code"]
            for c in recap_review_checks(
                self.recap.id, is_custom=True, include_staff_only=True
            )
        ]
        assert not any(code.startswith("ba_check_") for code in codes)


class TestPureOutOfTemplateAndSalesMathChecks:
    """Pure unit tests (no DB required) for out_of_template_skus and sales_exceed_sampled."""

    def test_out_of_template_skus_flags_cayman_jack_on_long_drink_template(self):
        from recaps.recap_review_checks import _Facts, _check_out_of_template_skus

        facts = _Facts()
        facts.template_product_types = ["The Finnish Long Drink"]
        facts.sampled_choice_checks = [
            (
                "Products Sampled",
                [
                    "Cayman Jack — Mango Margarita",
                    "Cayman Jack · Grilled Pineapple Margarita",
                    "The Finnish Long Drink — Pineapple",
                ],
                [
                    "The Finnish Long Drink — Pineapple",
                    "The Finnish Long Drink — Traditional Citrus",
                ],
            )
        ]
        res = _check_out_of_template_skus(facts)
        assert res["status"] == "flag"
        assert "Cayman Jack" in res["label"]
        assert "2 unlisted SKU" in res["detail"]

    def test_out_of_template_skus_passes_valid_long_drink_and_separator_variants(self):
        from recaps.recap_review_checks import _Facts, _check_out_of_template_skus

        facts = _Facts()
        facts.template_product_types = ["The Finnish Long Drink"]
        facts.sampled_choice_checks = [
            (
                "Products Sampled",
                [
                    "The Finnish Long Drink · Pineapple",
                    "The Finnish Long Drink — Traditional Citrus",
                ],
                [
                    "The Finnish Long Drink — Pineapple",
                    "The Finnish Long Drink — Traditional Citrus",
                ],
            )
        ]
        res = _check_out_of_template_skus(facts)
        assert res["status"] == "pass"

    def test_out_of_template_skus_flags_out_of_type_product_sample_rows(self):
        from recaps.recap_review_checks import _Facts, _check_out_of_template_skus

        facts = _Facts()
        facts.template_product_types = ["The Finnish Long Drink"]
        facts.product_sample_rows = [
            ("Mango Margarita", "Cayman Jack", 12),
            ("Pineapple", "The Finnish Long Drink", 24),
        ]
        res = _check_out_of_template_skus(facts)
        assert res["status"] == "flag"
        assert "Cayman Jack — Mango Margarita" in res["label"]

    def test_out_of_template_skus_passes_explicit_custom_flavor_options(self):
        from recaps.recap_review_checks import _Facts, _check_out_of_template_skus

        facts = _Facts()
        facts.sampled_choice_checks = [
            ("Products sampled", ["Mango", "Lime"], ["Mango", "Lime", "Peach"])
        ]
        res = _check_out_of_template_skus(facts)
        assert res["status"] == "pass"

    def test_sales_exceed_sampled_flags_and_skips_dry_demos(self):
        from recaps.recap_review_checks import _Facts, _check_sales_exceed_sampled

        flagged = _Facts()
        flagged.products_sold = 85
        flagged.consumers_reached = 30
        flagged.samples = 30
        res = _check_sales_exceed_sampled(flagged)
        assert res["status"] == "flag"
        assert "85" in res["label"] and "30" in res["label"]

        ok = _Facts()
        ok.products_sold = 35
        ok.consumers_reached = 20
        ok.samples = 60  # multiple pours per consumer
        assert _check_sales_exceed_sampled(ok)["status"] == "pass"

        dry = _Facts()
        dry.products_sold = 50
        dry.consumers_reached = 10
        dry.is_dry_or_seeding = True
        assert _check_sales_exceed_sampled(dry)["status"] == "na"


@pytest.mark.django_db(transaction=True)
class TestOutOfTemplateSkuAndSalesMathDb(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from events.models import Product, ProductType

        self.roles = self.setup_default_roles()
        self.user = self.get_system_user()
        self.tenant = self.create_tenant(name="MAB Review Check Brand")
        self.et = self.create_event_type(name="Retail Sampling", tenant=self.tenant)
        self.ld_type = ProductType.objects.create(
            tenant=self.tenant, name="The Finnish Long Drink", created_by=self.user
        )
        self.cj_type = ProductType.objects.create(
            tenant=self.tenant, name="Cayman Jack", created_by=self.user
        )
        self.ld_sku = Product.objects.create(
            tenant=self.tenant,
            product_type=self.ld_type,
            name="Pineapple",
            created_by=self.user,
        )
        self.cj_sku = Product.objects.create(
            tenant=self.tenant,
            product_type=self.cj_type,
            name="Mango Margarita",
            created_by=self.user,
        )
        self.tpl = recap_models.CustomRecapTemplate.objects.create(
            tenant=self.tenant,
            name="Mark Anthony Brands-Retail Sampling",
            event_type=self.et,
            layout={"productsSampledProductTypes": ["The Finnish Long Drink"]},
            created_by=self.user,
        )
        self.multi = recap_models.CustomRecapFieldType.objects.create(
            name="multiselect", created_by=self.user
        )
        self.num = recap_models.CustomRecapFieldType.objects.create(
            name="number", created_by=self.user
        )
        self.sec = recap_models.RecapSection.objects.create(
            tenant=self.tenant, name="Sampling", order=0, created_by=self.user
        )
        self.f_products = recap_models.CustomField.objects.create(
            custom_recap_template=self.tpl,
            recap_section=self.sec,
            custom_field_type=self.multi,
            name="Products Sampled",
            options=["The Finnish Long Drink — Pineapple"],
            order=0,
            created_by=self.user,
        )
        self.f_sampled = recap_models.CustomField.objects.create(
            custom_recap_template=self.tpl,
            recap_section=self.sec,
            custom_field_type=self.num,
            name="Total number of consumers sampled",
            order=1,
            created_by=self.user,
        )
        self.f_sold = recap_models.CustomField.objects.create(
            custom_recap_template=self.tpl,
            recap_section=self.sec,
            custom_field_type=self.num,
            name="Single cans sold",
            order=2,
            created_by=self.user,
        )
        self.event = self.create_event(
            name="Total Wine Long Drink",
            tenant=self.tenant,
            event_type=self.et,
        )

    def test_db_flags_out_of_template_sku_and_sales_exceeding_sampled(self):
        import json

        from recaps.review_triage import recap_review_triage

        recap = recap_models.CustomRecap.objects.create(
            name="Polluted Long Drink Recap",
            event=self.event,
            tenant=self.tenant,
            custom_recap_template=self.tpl,
            created_by=self.user,
            updated_by=self.user,
            total_engagements=25,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=self.f_products,
            value=json.dumps(
                [
                    "Cayman Jack — Mango Margarita",
                    "The Finnish Long Drink — Pineapple",
                ]
            ),
            created_by=self.user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=self.f_sampled,
            value="25",
            created_by=self.user,
        )
        recap_models.CustomFieldValue.objects.create(
            custom_recap=recap,
            custom_field=self.f_sold,
            value="60",
            created_by=self.user,
        )
        recap_models.CustomRecapProductSample.objects.create(
            custom_recap=recap,
            product=self.cj_sku,
            quantity=10,
            created_by=self.user,
        )

        checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert checks["out_of_template_skus"]["status"] == "flag"
        assert "Cayman Jack — Mango Margarita" in checks["out_of_template_skus"]["label"]
        assert checks["sales_exceed_sampled"]["status"] == "flag"
        triage = recap_review_triage(recap.id, is_custom=True)
        assert triage["label"] == "needs_eyes"
        assert any(r["code"] == "out_of_template_skus" for r in triage["reasons"])

        # After removing Cayman Jack and fixing cans sold <= sampled, both pass.
        recap_models.CustomFieldValue.objects.filter(
            custom_recap=recap, custom_field=self.f_products
        ).update(value=json.dumps(["The Finnish Long Drink — Pineapple"]))
        recap_models.CustomFieldValue.objects.filter(
            custom_recap=recap, custom_field=self.f_sold
        ).update(value="12")
        recap_models.CustomRecapProductSample.objects.filter(
            custom_recap=recap, product=self.cj_sku
        ).delete()

        clean_checks = _by_code(recap_review_checks(recap.id, is_custom=True))
        assert clean_checks["out_of_template_skus"]["status"] == "pass"
        assert clean_checks["sales_exceed_sampled"]["status"] == "pass"
