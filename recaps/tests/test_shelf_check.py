"""The on-shelf check: reading shelf photos, staff corrections, brand summary.

Runs against the real ``schema_clients`` surface with the web client's own
documents (same field set), the real cron view and the real reader. The
OpenAI call is always mocked at ``utils.ai_text._post_json``; storage is
mocked at ``utils.gcs.download_blob_bytes``.
"""

from __future__ import annotations

import json
import threading
import time
from base64 import b64decode
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, override_settings
from django.utils import timezone
from PIL import Image

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from pilot.models import RegionalAlertSubscription
from pilot.regional_alerts import dispatch_regional_shelf_alerts
from recaps import models as recap_models
from recaps import shelf_check
from recaps.shelf_check import (
    effective_answers,
    interpret_shelf,
    read_pending_shelf_photos,
    visit_answer,
)
from utils.ai_text import AiUnavailable
from utils.tests.media_links import opens_for_good, turn_on

# ── the web client's documents, field for field ─────────────────────

PHOTO_FIELDS = """
    fileId
    fileUrl
    bucketName
    status
    reading { productOnShelf facings priceTagVisible price outOfStockGap }
    correction {
      answers { productOnShelf facings priceTagVisible price outOfStockGap }
      note
      correctedByName
      correctedAt
    }
"""

READINGS = (
    """
query RecapShelfReadingsQuery($recapId: ID!) {
  recapShelfReadings(recapId: $recapId) {
    allowed
    message
    photos { %s }
  }
}
"""
    % PHOTO_FIELDS
)

READ_NOW = (
    """
mutation ReadRecapShelfPhotosMutation($recapId: ID!) {
  readRecapShelfPhotos(recapId: $recapId) {
    allowed
    message
    photos { %s }
  }
}
"""
    % PHOTO_FIELDS
)

CORRECT = (
    """
mutation CorrectShelfReadingMutation($input: CorrectShelfReadingInput!) {
  correctShelfReading(input: $input) {
    success
    message
    photo { %s }
  }
}
"""
    % PHOTO_FIELDS
)

SUMMARY = """
query ShelfSummaryQuery($tenantId: ID!, $startDate: String, $endDate: String) {
  shelfSummary(tenantId: $tenantId, startDate: $startDate, endDate: $endDate) {
    status
    visits
    onShelf
    notFound
    unclear
    priceTagVisible
    unreadVisits
    notFoundStores { storeName eventDate }
    notFoundMore
  }
}
"""

APPROVE = """
mutation Approve($id: ID!, $approved: Boolean!) {
  approveCustomRecap(input: { id: $id, approved: $approved }) {
    success
    customRecap { approved }
  }
}
"""


def _jpeg() -> bytes:
    out = BytesIO()
    Image.new("RGB", (64, 48), (120, 120, 120)).save(out, "JPEG")
    return out.getvalue()


def _answer(**over) -> dict:
    base = {
        "isShelfPhoto": True,
        "productOnShelf": "yes",
        "facings": 6,
        "facingsCountClear": True,
        "priceTagVisible": "yes",
        "price": "3.49",
        "priceLegible": True,
        "outOfStockGap": "no",
    }
    return {**base, **over}


def _reply(payload: dict) -> dict:
    return {"choices": [{"message": {"content": json.dumps(payload)}}]}


# ─── Pure ───────────────────────────────────────────────────────────


def test_interpret_keeps_only_what_the_model_was_sure_of():
    out = interpret_shelf(_answer())
    assert out == {
        "status": "read",
        "product_on_shelf": "yes",
        "facings": 6,
        "price_tag_visible": "yes",
        "price": Decimal("3.49"),
        "out_of_stock_gap": "no",
    }
    # A count that was not clear, and a price that was not legible, are blank.
    assert interpret_shelf(_answer(facingsCountClear=False))["facings"] is None
    assert interpret_shelf(_answer(priceLegible=False))["price"] is None
    assert interpret_shelf(_answer(price="349000"))["price"] is None
    assert interpret_shelf(_answer(facings=400))["facings"] is None
    # No facing count without the product, no price without a tag.
    assert interpret_shelf(_answer(productOnShelf="no"))["facings"] is None
    assert interpret_shelf(_answer(priceTagVisible="unclear"))["price"] is None


def test_unclear_is_an_answer_and_an_odd_value_becomes_unclear():
    out = interpret_shelf(
        _answer(productOnShelf="unclear", priceTagVisible="maybe", outOfStockGap="unclear")
    )
    assert out["status"] == "read"
    assert out["product_on_shelf"] == "unclear"
    assert out["price_tag_visible"] == "unclear"
    assert out["out_of_stock_gap"] == "unclear"


def test_not_a_shelf_photo_and_a_failed_call_are_told_apart():
    assert interpret_shelf(_answer(isShelfPhoto=False))["status"] == "unreadable"
    assert interpret_shelf(None)["status"] == "failed"


def test_a_visit_is_not_found_only_when_every_photo_says_no():
    def photo(on_shelf, tag="unclear"):
        return {"product_on_shelf": on_shelf, "price_tag_visible": tag}

    assert visit_answer([photo("no"), photo("yes")])["product_on_shelf"] == "yes"
    assert visit_answer([photo("no"), photo("no")])["product_on_shelf"] == "no"
    assert visit_answer([photo("no"), photo("unclear")])["product_on_shelf"] == "unclear"
    assert visit_answer([photo("no"), photo("no", "yes")])["price_tag_visible"] == "yes"


# ─── Through the database, the cron view and the schema ─────────────


@pytest.mark.django_db(transaction=True)
class TestShelfCheck(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.OPENAI_API_KEY = "test-key-not-real"
        settings.OPENAI_MODEL = "gpt-6-luna"
        settings.INTERNAL_CRON_SECRET = "cron-secret"

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()

        self.tenant = self.create_tenant(name="Alpha Seltzer")
        self.other = self.create_tenant(name="Beta Brand")
        self.admin = self.create_user(
            username="shelf-admin", email="shelf-admin@test.com", role=self.roles["spark_admin"]
        )
        self.admin.first_name, self.admin.last_name = "Sam", "Staff"
        self.admin.save()
        self.client_user = self.create_user(
            username="shelf-client", email="shelf-client@test.com", role=self.roles["client"]
        )
        self.create_tenanted_user(self.client_user, self.tenant)
        ba_user = self.create_user(
            username="shelf-ba", email="shelf-ba@test.com", role=self.roles["ambassador"]
        )
        ba_user.first_name, ba_user.last_name = "Jordan", "Rivera"
        ba_user.save()
        self.ba = self.create_ambassador(ba_user)

        ptype = event_models.ProductType.objects.create(
            name="Seltzer", tenant=self.tenant, created_by=self.sys
        )
        for name in ("Mango 12oz", "Lime 12oz"):
            event_models.Product.objects.create(
                name=name, product_type=ptype, tenant=self.tenant, created_by=self.sys
            )

        self.file_type = recap_models.FileType.objects.create(name="image", created_by=self.sys)
        self.shelf = recap_models.FileRecapCategory.objects.create(
            name="On Shelf", tenant=self.tenant, created_by=self.sys
        )
        self.table = recap_models.FileRecapCategory.objects.create(
            name="Table Set Up", tenant=self.tenant, created_by=self.sys
        )
        self.retail_type, self.retail_template = self._program(self.tenant, "Retail Sampling")
        self.festival_type, self.festival_template = self._program(self.tenant, "Festival")

        self.today = timezone.now().date()
        self.start = (self.today - timedelta(days=10)).isoformat()
        self.end = self.today.isoformat()

        # No test may reach OpenAI or storage unless it says what they return.
        self.post_patch = patch(
            "utils.ai_text._post_json", side_effect=AiUnavailable("blocked in tests")
        )
        self.post = self.post_patch.start()
        self.download_patch = patch("utils.gcs.download_blob_bytes", return_value=_jpeg())
        self.download = self.download_patch.start()
        yield
        self.post_patch.stop()
        self.download_patch.stop()

    # ── fixtures ──────────────────────────────────────────────────────

    def _program(self, tenant, name):
        etype = event_models.EventType.objects.create(
            name=name, slug=f"shelf-{name.lower().replace(' ', '-')}-{tenant.id}",
            tenant=tenant, created_by=self.sys,
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name=f"{name} form", event_type=etype, tenant=tenant, created_by=self.sys
        )
        return etype, template

    def _recap(self, store, *, approved=True, days_ago=2, retail=True, tenant=None):
        tenant = tenant or self.tenant
        when = timezone.make_aware(
            datetime.combine(self.today - timedelta(days=days_ago), datetime.min.time())
        ) + timedelta(hours=14)
        etype = self.retail_type if retail else self.festival_type
        template = self.retail_template if retail else self.festival_template
        event = event_models.Event.objects.create(
            name=store, tenant=tenant, address="1 Main St", date=when,
            event_type=etype, created_by=self.sys, updated_by=self.sys,
        )
        return recap_models.CustomRecap.objects.create(
            name=f"recap {store}", approved=approved, submitted_at=when, event=event,
            tenant=tenant, custom_recap_template=template, ambassador=self.ba,
            created_by=self.sys,
        )

    def _photo(self, recap, name, category=None):
        return recap_models.CustomRecapFile.objects.create(
            name=name, url=f"recap_files/{name}", custom_recap=recap,
            file_type=self.file_type, file_recap_category=category or self.shelf,
            created_by=self.sys,
        )

    def _reading(self, recap_file, on_shelf="yes", tag="unclear", **over):
        return recap_models.ShelfReading.objects.create(
            custom_recap_file=recap_file, status="read", product_on_shelf=on_shelf,
            price_tag_visible=tag, **over,
        )

    def _model_says(self, *answers):
        queue = list(answers)
        self.post.side_effect = lambda url, payload, headers, timeout: _reply(
            queue.pop(0) if len(queue) > 1 else queue[0]
        )

    async def _run(self, document, variables, user):
        result = await self._execute_query_authenticated(
            document, variables, user, self.endpoint_path
        )
        assert result.errors is None, result.errors
        return result.data

    async def _summary(self, user, tenant=None):
        data = await self._run(
            SUMMARY,
            {"tenantId": str((tenant or self.tenant).id), "startDate": self.start, "endDate": self.end},
            user,
        )
        return data["shelfSummary"]

    # ── reading ───────────────────────────────────────────────────────

    def test_reads_shelf_photos_on_retail_recaps_once_each(self):
        retail = self._recap("Kroger 12")
        festival = self._recap("Summer Fest", retail=False)
        s1 = self._photo(retail, "shelf1.jpg")
        s2 = self._photo(retail, "shelf2.jpg")
        self._photo(retail, "table.jpg", self.table)   # another bucket
        self._photo(retail, "shelf.pdf")               # not an image
        self._photo(festival, "fest-shelf.jpg")        # not a retail recap
        self._model_says(_answer(), _answer(productOnShelf="unclear", priceTagVisible="no"))

        first = read_pending_shelf_photos(limit=10)
        second = read_pending_shelf_photos(limit=10)

        assert self.post.call_count == 2  # the two shelf images, once each
        assert first["read"] == 2 and first["remaining"] == 0
        assert second["read"] == 0
        rows = {r.custom_recap_file_id: r for r in recap_models.ShelfReading.objects.all()}
        assert set(rows) == {s1.id, s2.id}
        assert {r.product_on_shelf for r in rows.values()} == {"yes", "unclear"}

    def test_the_program_dashboard_counts_an_empty_spot_the_reader_saw(self):
        """A stored reading reaches the dashboard, and the gap is read from
        the photos' own answers, whichever photo of the visit showed it."""
        from recaps.program_dashboard_insights import compute_program_dashboard_insights

        for store, answers in (
            ("Kroger 12", [_answer(outOfStockGap="no"), _answer(outOfStockGap="yes")]),
            ("Kroger 14", [_answer(outOfStockGap="no")]),
            ("Kroger 16", [_answer(productOnShelf="no", outOfStockGap="unclear")]),
        ):
            recap = self._recap(store)
            recap.event.address = f"{store[-2:]} Oak St, Austin, TX 78701"
            recap.event.save()
            for n, answer in enumerate(answers):
                self._photo(recap, f"{store}-{n}.jpg")
                self._model_says(answer)
                assert read_pending_shelf_photos(limit=1)["read"] == 1

        data = compute_program_dashboard_insights(self.tenant.id, None, None)

        rows = data["store_action_matrix"]["rows"]
        assert sorted(
            (r["audited_visits"], r["in_stock_pct"], r["oos_count"]) for r in rows
        ) == [(1, 0.0, 1), (1, 100.0, 0), (1, 100.0, 1)]

    def test_a_staff_correction_clears_the_dashboard_gap(self):
        from recaps.program_dashboard_insights import compute_program_dashboard_insights

        photo = self._photo(self._recap("Kroger 12"), "shelf1.jpg")
        self._reading(photo, out_of_stock_gap="yes")
        recap_models.ShelfReadingCorrection.objects.create(
            custom_recap_file=photo,
            product_on_shelf="yes",
            price_tag_visible="yes",
            out_of_stock_gap="no",
            corrected_by=self.admin,
        )
        data = compute_program_dashboard_insights(self.tenant.id, None, None)
        (row,) = data["store_action_matrix"]["rows"]
        assert (row["in_stock_pct"], row["oos_count"]) == (100.0, 0)

    def test_model_is_sent_the_brand_and_products_and_told_to_ignore_people(self):
        self._photo(self._recap("Kroger 12"), "shelf1.jpg")
        self._model_says(_answer())
        read_pending_shelf_photos(limit=10)

        payload = self.post.call_args.args[1]
        system = payload["messages"][0]["content"]
        text = payload["messages"][1]["content"][0]["text"]
        assert "Alpha Seltzer" in text and "Mango 12oz" in text and "Lime 12oz" in text
        assert "Do not identify, describe or mention any person" in system
        for private in ("Jordan", "Rivera", "Kroger", "Main St"):
            assert private not in text and private not in system
        assert payload["messages"][1]["content"][1]["type"] == "image_url"

    def test_each_run_stops_at_its_photo_budget(self):
        recap = self._recap("Kroger 12")
        for i in range(5):
            self._photo(recap, f"s{i}.jpg")
        self._model_says(_answer())

        report = read_pending_shelf_photos(limit=2)

        assert self.post.call_count == 2
        assert report["read"] == 2 and report["remaining"] == 3

    def test_each_run_stops_at_its_time_budget(self, monkeypatch):
        recap = self._recap("Kroger 12")
        for i in range(4):
            self._photo(recap, f"s{i}.jpg")
        self._model_says(_answer())
        clock = iter([0.0, 1.0, 999.0, 999.0, 999.0, 999.0])
        monkeypatch.setattr(shelf_check.time, "monotonic", lambda: next(clock))

        report = shelf_check._read_files(
            shelf_check.pending_shelf_files(), limit=10, max_seconds=30
        )

        assert report["stopped"] == "time"
        assert self.post.call_count == 1

    def test_a_failing_model_stops_the_run_and_is_retried_once_more_only(self):
        recap = self._recap("Kroger 12")
        for i in range(6):
            self._photo(recap, f"s{i}.jpg")

        first = read_pending_shelf_photos(limit=10)  # transport raises: 3 failures
        assert first["failed"] == 3 and first["stopped"] == "failures"
        assert self.post.call_count == 3
        assert set(recap_models.ShelfReading.objects.values_list("status", flat=True)) == {"failed"}

        for _ in range(6):
            read_pending_shelf_photos(limit=10)
        # Six photos, two tries each, then they are left alone.
        assert self.post.call_count == 12
        assert read_pending_shelf_photos(limit=10)["remaining"] == 0

    @pytest.mark.parametrize("status", [429, 503, 401])
    def test_photos_keep_their_tries_when_openai_cannot_answer(self, status):
        from utils.ai_text import _http_error

        recap = self._recap("Kroger 12")
        for i in range(5):
            self._photo(recap, f"s{i}.jpg")
        self.post.side_effect = _http_error(status, '{"error": {"code": ""}}')
        for _ in range(3):
            report = read_pending_shelf_photos(limit=10)
            assert (report["failed"], report["ai_unavailable"]) == (0, True)
            assert report["remaining"] == 5
        self._model_says(_answer())
        assert read_pending_shelf_photos(limit=10)["read"] == 5

    def test_photos_that_get_no_answer_in_time_let_the_others_go_first(self):
        recap = self._recap("Kroger 12")
        old = self._photo(recap, "old.jpg")
        slow = [self._photo(recap, f"slow{i}.jpg").id for i in range(3)]
        tried = []

        def answer(url, payload, headers, timeout):
            image = payload["messages"][1]["content"][1]["image_url"]["url"]
            tried.append(b64decode(image.split(",")[1]))
            if tried[-1] != b"old":
                raise AiUnavailable("AI service timed out.", retryable=True)
            return _reply(_answer())

        self.post.side_effect = answer
        self.download.side_effect = lambda blob, **_k: blob.split("/")[-1][:3].encode()
        with patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **_k: b):
            first = read_pending_shelf_photos(limit=10)
            assert (first["read"], first["stopped"]) == (0, "failures")
            assert tried == [b"slo"] * 3
            tried.clear()
            second = read_pending_shelf_photos(limit=10)
        # The older photo is read, then each slow one is tried once, no more.
        assert second["read"] == 1 and sorted(tried) == [b"old"] + [b"slo"] * 3
        assert recap_models.ShelfReading.objects.get(status="read").custom_recap_file == old
        waiting = recap_models.ShelfReading.objects.filter(status="failed")
        assert set(waiting.values_list("custom_recap_file_id", "attempts")) == {
            (file_id, 0) for file_id in slow
        }
        self.download.side_effect = None
        self._model_says(_answer())
        assert read_pending_shelf_photos(limit=10)["read"] == 3

    def test_every_photo_in_the_batch_is_put_back_at_the_daily_stop(self):
        recap = self._recap("Kroger 12")
        for i in range(3):
            self._photo(recap, f"s{i}.jpg")
        with patch("utils.ai_telemetry.is_daily_spend_cap_exceeded", return_value=True):
            for _ in range(3):
                assert read_pending_shelf_photos(limit=10)["remaining"] == 3
        assert self.post.call_count == 0
        assert not recap_models.ShelfReading.objects.exists()

    def test_the_staff_button_reads_photos_that_used_up_their_tries(self):
        recap = self._recap("Kroger 12")
        recap_models.ShelfReading.objects.create(
            custom_recap_file=self._photo(recap, "s1.jpg"), status="failed", attempts=2
        )
        self._model_says(_answer())
        assert read_pending_shelf_photos(limit=10)["read"] == 0
        assert shelf_check.read_recap_shelf_photos(recap.id)["read"] == 1

    def test_no_key_reads_nothing_and_stores_nothing(self, settings):
        settings.OPENAI_API_KEY = ""
        self._photo(self._recap("Kroger 12"), "shelf1.jpg")

        report = read_pending_shelf_photos(limit=10)

        assert report["ai_unavailable"] is True
        assert self.post.call_count == 0
        assert recap_models.ShelfReading.objects.count() == 0

    def test_cron_view_needs_the_secret_and_caps_the_run(self):
        recap = self._recap("Kroger 12")
        for i in range(3):
            self._photo(recap, f"s{i}.jpg")
        self._model_says(_answer())
        http = Client()

        assert http.post("/internal/cron/read-shelf-photos").status_code in (401, 403)
        res = http.post(
            "/internal/cron/read-shelf-photos",
            data={"limit": "2"},
            HTTP_X_CRON_SECRET="cron-secret",
        )
        assert res.status_code == 200, res.content
        assert res.json()["report"]["read"] == 2
        assert res.json()["report"]["remaining"] == 1
        # An absurd limit is cut to the ceiling, not honoured.
        assert shelf_check.MAX_RUN_LIMIT == 200

    @override_settings(OPENAI_DAILY_SPEND_WARN_USD=5.0, OPENAI_DAILY_SPEND_CAP_USD=10.0)
    def test_background_runs_pause_at_the_spending_warning_and_staff_do_not(self):
        from django.core.cache import cache

        from utils.ai_telemetry import record_ai_usage

        cache.clear()
        recap = self._recap("Kroger 12")
        self._photo(recap, "shelf1.jpg")
        self._tagged(recap, "old.jpg", old=True)
        self._model_says(_answer())
        with patch("utils.ai_telemetry._alert_on_spend"):
            record_ai_usage(kind="seed", model="gpt-6-luna", cost_override_usd=6.0)

            assert read_pending_shelf_photos(limit=10)["ai_unavailable"] is True
            out = StringIO()
            call_command("read_tagged_shelf_photos", "--apply", "--limit", "5", stdout=out)
            assert "AI spending reached the daily warning" in out.getvalue()
            # Nothing was sent, and no photo lost one of its tries.
            assert self.post.call_count == 0
            assert not recap_models.ShelfReading.objects.exists()

            assert shelf_check.read_recap_shelf_photos(recap.id)["read"] == 1
        cache.clear()

    def test_the_catch_up_address_counts_until_apply_is_true(self):
        recap = self._recap("Kroger 12")
        for i in range(3):
            self._tagged(recap, f"old{i}.jpg", old=True)
        self._model_says(_answer())

        def _post(**data):
            res = Client(enforce_csrf_checks=True).post(
                "/internal/cron/read-tagged-shelf-photos",
                data=data, HTTP_X_CRON_SECRET="cron-secret",
            )
            assert res.status_code == 200, res.content
            return res.json()

        counted = _post()
        assert counted["applied"] is False and "Total: 3" in counted["log"]
        assert self.post.call_count == 0

        applied = _post(apply="true", limit="2", tenant=str(self.tenant.id))
        assert applied["applied"] is True and "Read 2," in applied["log"]
        assert self.post.call_count == 2

    # ── staff review ──────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_staff_see_each_photo_and_can_read_one_recap_on_demand(self):
        recap = await sync_to_async(self._recap)("Kroger 12", approved=False)
        photo = await sync_to_async(self._photo)(recap, "shelf1.jpg")
        self._model_says(_answer())

        before = (await self._run(READINGS, {"recapId": str(recap.id)}, self.admin))[
            "recapShelfReadings"
        ]
        assert before["allowed"] is True
        assert [p["status"] for p in before["photos"]] == ["pending"]
        assert self.post.call_count == 0  # looking reads nothing

        after = (await self._run(READ_NOW, {"recapId": str(recap.id)}, self.admin))[
            "readRecapShelfPhotos"
        ]
        assert after["message"] == "Read 1 photo."
        assert after["photos"][0] == {
            "fileId": str(photo.id),
            "fileUrl": after["photos"][0]["fileUrl"],
            "bucketName": "On Shelf",
            "status": "read",
            "reading": {
                "productOnShelf": "yes",
                "facings": 6,
                "priceTagVisible": "yes",
                "price": "3.49",
                "outOfStockGap": "no",
            },
            "correction": None,
        }
        # A second click does not read the photo again.
        again = (await self._run(READ_NOW, {"recapId": str(recap.id)}, self.admin))[
            "readRecapShelfPhotos"
        ]
        assert again["message"] == "No photos left to read."
        assert self.post.call_count == 1

    @pytest.mark.asyncio
    async def test_staff_correction_is_stored_apart_and_wins(self):
        recap = await sync_to_async(self._recap)("Kroger 12")
        photo = await sync_to_async(self._photo)(recap, "shelf1.jpg")
        await sync_to_async(self._reading)(photo, on_shelf="no")

        assert (await self._summary(self.admin))["notFound"] == 1

        data = await self._run(
            CORRECT,
            {
                "input": {
                    "fileId": str(photo.id),
                    "productOnShelf": "yes",
                    "facings": 4,
                    "priceTagVisible": "yes",
                    "price": "2.99",
                    "outOfStockGap": "no",
                    "note": "Bottom shelf, behind the endcap. Jordan confirmed.",
                }
            },
            self.admin,
        )
        payload = data["correctShelfReading"]
        assert payload["success"] is True
        assert payload["photo"]["correction"]["answers"]["productOnShelf"] == "yes"
        assert payload["photo"]["correction"]["correctedByName"] == "Sam Staff"
        # What was read is still on record.
        assert payload["photo"]["reading"]["productOnShelf"] == "no"
        reading = await sync_to_async(recap_models.ShelfReading.objects.get)(
            custom_recap_file=photo
        )
        assert reading.product_on_shelf == "no"

        summary = await self._summary(self.admin)
        assert (summary["onShelf"], summary["notFound"], summary["priceTagVisible"]) == (1, 0, 1)

        # A later run of the reader cannot undo it.
        self._model_says(_answer(productOnShelf="no"))
        await sync_to_async(read_pending_shelf_photos)(limit=10)
        assert self.post.call_count == 0
        assert (await self._summary(self.admin))["onShelf"] == 1

    @pytest.mark.asyncio
    async def test_the_alert_carries_a_photo_link_that_lasts(self, settings):
        turn_on(settings)
        await RegionalAlertSubscription.objects.acreate(
            tenant=self.tenant, name="All stores", recipient_emails="rm@example.com"
        )
        recap = await sync_to_async(self._recap)("Kroger 12")
        corrected = await sync_to_async(self._photo)(recap, "shelf1.jpg")
        await sync_to_async(self._photo)(recap, "shelf2.heic")
        self._model_says(_answer(productOnShelf="no"))
        with patch("utils.cloud_tasks.enqueue", return_value=True) as queue:
            await self._run(
                CORRECT,
                {
                    "input": {
                        "fileId": str(corrected.id),
                        "productOnShelf": "no",
                        "priceTagVisible": "no",
                        "outOfStockGap": "yes",
                    }
                },
                self.admin,
            )
            await sync_to_async(read_pending_shelf_photos)(limit=10)
        queued = [
            call.args[1] for call in queue.call_args_list
            if call.args[0] == "/api/tasks/regional-alert-dispatch"
        ]
        with patch("pilot.regional_alerts._deliver_alert_email") as email:
            for alert in queued:
                await sync_to_async(dispatch_regional_shelf_alerts)(**alert, sync=True)
        for sent in (queued, [call.kwargs for call in email.call_args_list]):
            assert {opens_for_good(alert["photo_url"]) for alert in sent} == {
                "recap_files/shelf1.jpg", "recap_files/shelf2.jpg",
            }

    @pytest.mark.asyncio
    async def test_a_correction_must_be_yes_no_or_unclear(self):
        recap = await sync_to_async(self._recap)("Kroger 12")
        photo = await sync_to_async(self._photo)(recap, "shelf1.jpg")
        data = await self._run(
            CORRECT,
            {
                "input": {
                    "fileId": str(photo.id),
                    "productOnShelf": "probably",
                    "priceTagVisible": "no",
                    "outOfStockGap": "no",
                }
            },
            self.admin,
        )
        assert data["correctShelfReading"]["success"] is False
        assert await sync_to_async(recap_models.ShelfReadingCorrection.objects.count)() == 0

    @pytest.mark.asyncio
    async def test_brand_user_gets_no_per_photo_rows_and_cannot_read_or_correct(self):
        recap = await sync_to_async(self._recap)("Kroger 12")
        photo = await sync_to_async(self._photo)(recap, "shelf1.jpg")
        await sync_to_async(self._reading)(photo)
        await sync_to_async(shelf_check.save_correction)(
            photo, product_on_shelf="yes", facings=3, price_tag_visible="no", price=None,
            out_of_stock_gap="no", note="STAFF ONLY NOTE", user=self.admin,
        )
        self._model_says(_answer())

        seen = (await self._run(READINGS, {"recapId": str(recap.id)}, self.client_user))[
            "recapShelfReadings"
        ]
        assert seen == {"allowed": False, "message": "", "photos": []}
        read = (await self._run(READ_NOW, {"recapId": str(recap.id)}, self.client_user))[
            "readRecapShelfPhotos"
        ]
        assert read["allowed"] is False and read["photos"] == []
        assert self.post.call_count == 0

        result = await self._execute_query_authenticated(
            CORRECT,
            {
                "input": {
                    "fileId": str(photo.id),
                    "productOnShelf": "no",
                    "priceTagVisible": "no",
                    "outOfStockGap": "no",
                }
            },
            self.client_user,
            self.endpoint_path,
        )
        assert result.errors
        correction = await sync_to_async(recap_models.ShelfReadingCorrection.objects.get)(
            custom_recap_file=photo
        )
        assert correction.product_on_shelf == "yes"

        # The summary a brand user does get carries no note and no names.
        summary = await self._summary(self.client_user)
        blob = json.dumps(summary)
        assert "STAFF ONLY NOTE" not in blob
        assert "Jordan" not in blob and "Rivera" not in blob and "Sam" not in blob

    # ── brand summary ─────────────────────────────────────────────────

    def _seed_summary(self):
        found = self._recap("Kroger 12", days_ago=2)
        self._reading(self._photo(found, "a.jpg"), "yes", "yes", facings=5, price=Decimal("3.49"))
        missing = self._recap("Safeway 88", days_ago=3)
        self._reading(self._photo(missing, "b.jpg"), "no", "no")
        self._reading(self._photo(missing, "b2.jpg"), "no", "unclear")
        blurry = self._recap("Target 4", days_ago=4)
        self._reading(self._photo(blurry, "c.jpg"), "unclear")
        # Approved, shelf photo not read yet.
        self._photo(self._recap("Publix 9", days_ago=5), "d.jpg")
        # Not approved: product missing, but a brand must not see it.
        pending = self._recap("PENDING STORE", approved=False, days_ago=2)
        self._reading(self._photo(pending, "e.jpg"), "no")
        # Archived after approval.
        archived = self._recap("ARCHIVED STORE", days_ago=2)
        self._reading(self._photo(archived, "f.jpg"), "no")
        recap_models.CustomRecap.objects.filter(id=archived.id).update(
            archived_at=timezone.now()
        )
        # Before the window.
        old = self._recap("OLD STORE", days_ago=40)
        self._reading(self._photo(old, "g.jpg"), "no")
        # Not a retail visit.
        fest = self._recap("FESTIVAL STORE", retail=False)
        self._reading(self._photo(fest, "h.jpg"), "no")
        # Another brand.
        other_type, other_template = self._program(self.other, "Retail Sampling")
        other_shelf = recap_models.FileRecapCategory.objects.create(
            name="On Shelf", tenant=self.other, created_by=self.sys
        )
        when = timezone.now() - timedelta(days=2)
        other_event = event_models.Event.objects.create(
            name="BETA STORE", tenant=self.other, address="2 Main St", date=when,
            event_type=other_type, created_by=self.sys, updated_by=self.sys,
        )
        other_recap = recap_models.CustomRecap.objects.create(
            name="beta", approved=True, submitted_at=when, event=other_event,
            tenant=self.other, custom_recap_template=other_template, created_by=self.sys,
        )
        self._reading(self._photo(other_recap, "i.jpg", other_shelf), "no")

    @pytest.mark.asyncio
    async def test_brand_summary_counts_approved_retail_visits_only(self):
        await sync_to_async(self._seed_summary)()

        summary = await self._summary(self.client_user)

        assert summary == {
            "status": "ready",
            "visits": 3,
            "onShelf": 1,
            "notFound": 1,
            "unclear": 1,
            "priceTagVisible": 1,
            "unreadVisits": 1,
            "notFoundStores": [
                {
                    "storeName": "Safeway 88",
                    "eventDate": (self.today - timedelta(days=3)).isoformat(),
                }
            ],
            "notFoundMore": 0,
        }
        assert self.post.call_count == 0  # counted from stored answers

    @pytest.mark.asyncio
    async def test_brand_user_cannot_read_another_brands_summary(self):
        await sync_to_async(self._seed_summary)()

        refused = await self._summary(self.client_user, self.other)
        assert refused["status"] == "unavailable" and refused["visits"] == 0
        assert refused["notFoundStores"] == []

        staff = await self._summary(self.admin, self.other)
        assert staff["notFound"] == 1
        assert staff["notFoundStores"][0]["storeName"] == "BETA STORE"

    @pytest.mark.asyncio
    async def test_summary_says_none_when_nothing_has_an_answer(self):
        await sync_to_async(self._photo)(
            await sync_to_async(self._recap)("Publix 9"), "d.jpg"
        )
        summary = await self._summary(self.client_user)
        assert summary["status"] == "none"
        assert summary["visits"] == 0 and summary["unreadVisits"] == 1

    def test_effective_answer_prefers_the_correction(self):
        photo = self._photo(self._recap("Kroger 12"), "a.jpg")
        reading = self._reading(photo, "no")
        assert effective_answers(reading, None)["product_on_shelf"] == "no"
        correction = shelf_check.save_correction(
            photo, product_on_shelf="yes", facings=2, price_tag_visible="unclear",
            price=None, out_of_stock_gap="unclear", user=self.admin,
        )
        assert effective_answers(reading, correction)["product_on_shelf"] == "yes"
        assert effective_answers(None, None) is None

    # ── alerts wait for approval ──────────────────────────────────────

    def _subscribe(self, **over):
        from pilot.models import RegionalAlertSubscription

        return RegionalAlertSubscription.objects.create(
            tenant=self.tenant,
            **{
                "name": "All stores",
                "target_msrp": Decimal("3.49"),
                "recipient_emails": "manager@example.com",
                **over,
            },
        )

    @contextmanager
    def _outbox(self):
        """Everything that would leave: brand webhooks and regional alerts."""
        webhooks: list[dict] = []
        regional: list[dict] = []

        def hook(*, tenant_id, event_type, data):
            if event_type == "shelf.oos_detected":
                webhooks.append(data)

        def enqueue(path, payload, *args, **kwargs):
            if path == "/api/tasks/regional-alert-dispatch":
                regional.append(payload)
            return True

        with (
            patch("pilot.webhooks.dispatch_webhook_event", side_effect=hook),
            patch("utils.cloud_tasks.enqueue", side_effect=enqueue),
        ):
            yield webhooks, regional

    async def _approve(self, recap, approved=True):
        async def quiet(*args, **kwargs):
            return None

        with patch("recaps.mutations._kick_recap_approved_notify", side_effect=quiet):
            data = await self._run(
                APPROVE, {"id": str(recap.id), "approved": approved}, self.admin
            )
        assert data["approveCustomRecap"]["success"] is True

    def _correct(self, photo, **over):
        answers: dict = {
            "product_on_shelf": "yes",
            "facings": 4,
            "price_tag_visible": "yes",
            "price": "3.49",
            "out_of_stock_gap": "no",
            "user": self.admin,
        }
        return shelf_check.save_correction(photo, **{**answers, **over})

    @pytest.mark.asyncio
    async def test_alerts_wait_for_approval_and_go_out_once(self):
        await sync_to_async(self._subscribe)()
        recap = await sync_to_async(self._recap)("Kroger 12", approved=False)
        photo = await sync_to_async(self._photo)(recap, "a.jpg")
        self._model_says(_answer(productOnShelf="no", price="4.99"))

        with self._outbox() as (webhooks, regional):
            await sync_to_async(read_pending_shelf_photos)(limit=5)
            assert webhooks == [] and regional == []

            await self._approve(recap)
            assert [w["fileId"] for w in webhooks] == [str(photo.id)]
            assert webhooks[0]["productOnShelf"] == "no" and "source" not in webhooks[0]
            assert len(regional) == 1
            assert regional[0]["store_name"] == "Kroger 12"
            assert regional[0]["product_on_shelf"] == "no"
            assert regional[0]["observed_price"] == "4.99"

            # Taking the approval back and giving it again sends nothing new.
            await self._approve(recap, approved=False)
            await self._approve(recap)
            assert len(webhooks) == 1 and len(regional) == 1

    @pytest.mark.asyncio
    async def test_a_correction_before_approval_replaces_or_cancels_the_alert(self):
        await sync_to_async(self._subscribe)()
        recap = await sync_to_async(self._recap)("Kroger 12", approved=False)
        cleared = await sync_to_async(self._photo)(recap, "a.jpg")
        changed = await sync_to_async(self._photo)(recap, "b.jpg")
        self._model_says(_answer(productOnShelf="no"))

        with self._outbox() as (webhooks, regional):
            await sync_to_async(read_pending_shelf_photos)(limit=5)
            await sync_to_async(self._correct)(cleared)
            await sync_to_async(self._correct)(changed, price="4.99")
            assert webhooks == [] and regional == []

            await self._approve(recap)
            assert webhooks == []  # neither photo is out of stock any more
            assert len(regional) == 1
            assert regional[0]["photo_url"].endswith("b.jpg")
            assert regional[0]["product_on_shelf"] == "yes"
            assert regional[0]["observed_price"] == "4.99"

    def test_an_approved_recap_alerts_at_once_and_a_later_correction_adds_only_what_is_new(self):
        self._subscribe()
        photo = self._photo(self._recap("Kroger 12"), "a.jpg")
        self._model_says(_answer(productOnShelf="no", priceTagVisible="yes", price="3.49"))

        with self._outbox() as (webhooks, regional):
            read_pending_shelf_photos(limit=5)
            assert len(webhooks) == 1 and len(regional) == 1

            # Still out of stock: already told. The missing tag is new.
            self._correct(photo, product_on_shelf="no", price_tag_visible="no", price=None)
            assert len(webhooks) == 1
            assert len(regional) == 2
            assert regional[1]["product_on_shelf"] is None
            assert regional[1]["out_of_stock_gap"] is None
            assert regional[1]["price_tag_visible"] == "no"

            self._correct(photo, product_on_shelf="no", price_tag_visible="no", price=None)
            assert len(webhooks) == 1 and len(regional) == 2

    def test_archived_and_never_approved_recaps_send_nothing(self):
        self._subscribe()
        waiting = self._photo(self._recap("Kroger 12", approved=False), "a.jpg")
        archived = self._recap("Safeway 88")
        parked = self._photo(archived, "b.jpg")
        archived.archived_at = timezone.now()
        archived.save(update_fields=["archived_at"])

        with self._outbox() as (webhooks, regional):
            for photo in (waiting, parked):
                self._correct(photo, product_on_shelf="no")
                assert shelf_check.send_held_shelf_alerts(photo.custom_recap.id) == 0
        assert webhooks == [] and regional == []

    def test_readings_from_before_the_hold_are_not_sent_again_on_approval(self):
        self._subscribe()
        photo = self._photo(self._recap("Kroger 12"), "a.jpg")
        self._reading(photo, "no")  # stored by the old code, which alerted then

        with self._outbox() as (webhooks, regional):
            assert shelf_check.send_held_shelf_alerts(photo.custom_recap.id) == 0
        assert webhooks == [] and regional == []

    def test_two_approvals_at_the_same_moment_send_one_alert(self):
        recap = self._recap("Kroger 12", approved=False)
        photo = self._photo(recap, "a.jpg")

        def slow(*args, **kwargs):
            time.sleep(0.5)  # long enough for the other one to arrive
            return set()

        def approve():
            try:
                shelf_check.send_held_shelf_alerts(recap.id)
            finally:
                connection.close()

        with self._outbox() as (webhooks, _regional):
            self._correct(photo, product_on_shelf="no")
            recap.approved = True
            recap.save(update_fields=["approved"])
            with patch("pilot.regional_alerts.matching_alert_kinds", side_effect=slow):
                threads = [threading.Thread(target=approve) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
        assert len(webhooks) == 1

    @pytest.mark.asyncio
    async def test_a_broken_alert_never_blocks_an_approval_or_a_correction(self):
        await sync_to_async(self._subscribe)()
        recap = await sync_to_async(self._recap)("Kroger 12", approved=False)
        photo = await sync_to_async(self._photo)(recap, "a.jpg")
        with self._outbox():
            await sync_to_async(self._correct)(photo, product_on_shelf="no")

        with patch(
            "pilot.regional_alerts.matching_alert_kinds", side_effect=RuntimeError("down")
        ):
            await self._approve(recap)
            await sync_to_async(self._correct)(photo, product_on_shelf="no")
        await sync_to_async(recap.refresh_from_db)()
        assert recap.approved is True

    def test_a_brand_side_visit_approval_sends_the_held_alert(self):
        from pilot.models import CanonicalVisit, VisitSubmissionSource
        from pilot.onboarding import approve_canonical_visit_recap
        from pilot.permissions import resolve_workspace_access

        recap = self._recap("Kroger 12", approved=False)
        photo = self._photo(recap, "a.jpg")
        visit = CanonicalVisit.objects.create(
            tenant=self.tenant, event=recap.event, visit_date=self.today,
            store_label="Kroger 12", status=CanonicalVisit.STATUS_NEEDS_REVIEW,
        )
        VisitSubmissionSource.objects.create(
            tenant=self.tenant, canonical_visit=visit, custom_recap=recap
        )
        access = resolve_workspace_access(self.admin, tenant=self.tenant)

        with self._outbox() as (webhooks, _regional):
            self._correct(photo, product_on_shelf="no")
            assert webhooks == []
            approve_canonical_visit_recap(access, visit_uuid=str(visit.uuid))
            approve_canonical_visit_recap(access, visit_uuid=str(visit.uuid))
        assert [w["fileId"] for w in webhooks] == [str(photo.id)]
        assert webhooks[0]["source"] == "staff_correction"

    @pytest.mark.asyncio
    async def test_every_brand_on_a_shared_activation_sends_its_own_alert(self):
        host = await sync_to_async(self._recap)("Kroger 12", approved=False)
        partner = await sync_to_async(self._recap)(
            "Kroger 12 Beta", approved=False, tenant=self.other
        )
        partner.co_activation_parent = host
        await sync_to_async(partner.save)()
        photos = [
            await sync_to_async(self._photo)(recap, name)
            for recap, name in ((host, "a.jpg"), (partner, "b.jpg"))
        ]
        with self._outbox() as (webhooks, _regional):
            for photo in photos:
                await sync_to_async(self._correct)(photo, product_on_shelf="no")
            assert webhooks == []
            await self._approve(host)
        assert sorted(w["fileId"] for w in webhooks) == sorted(str(p.id) for p in photos)

    def test_the_feel_free_backlog_command_sends_held_alerts_with_apply_only(self):
        feel_free = self.create_tenant(name="Feel Free")
        photo = self._photo(
            self._recap("Kroger 12", approved=False, tenant=feel_free), "a.jpg"
        )
        since = f"--since={self.today - timedelta(days=5)}"
        with self._outbox() as (webhooks, _regional):
            self._correct(photo, product_on_shelf="no")
            call_command("approve_feel_free_walkup_recaps", since, stdout=StringIO())
            assert webhooks == []
            call_command(
                "approve_feel_free_walkup_recaps", since, "--apply", stdout=StringIO()
            )
        assert [w["fileId"] for w in webhooks] == [str(photo.id)]

    # ── photos tagged as a shelf display in another section ───────────

    def _tagged(self, recap, name, *, old=False, shows=("shelf_display",), category=None, **over):
        from photo_library.models import RecapPhotoTag

        photo = self._photo(recap, name, category or self.table)
        RecapPhotoTag.objects.create(
            custom_recap_file=photo,
            tenant=recap.tenant,
            **{"status": "tagged", "shows": list(shows), **over},
        )
        cutoff = settings.TAGGED_SHELF_FROM
        recap_models.CustomRecapFile.objects.filter(id=photo.id).update(
            created_at=cutoff - timedelta(days=1) if old else cutoff
        )
        return photo

    def test_the_regular_job_reads_new_tagged_photos_under_the_retail_rule(self):
        retail = self._recap("Kroger 12")
        festival = self._recap("Summer Fest", retail=False)
        new = self._tagged(retail, "new.jpg")
        self._tagged(retail, "old.jpg", old=True)
        self._tagged(retail, "crowd.jpg", shows=("crowd",))
        self._tagged(retail, "receipt.jpg", status="excluded")
        self._tagged(festival, "fest.jpg")
        self._model_says(_answer())

        report = read_pending_shelf_photos(limit=10)

        assert report["read"] == 1 and report["remaining"] == 0
        assert list(
            recap_models.ShelfReading.objects.values_list("custom_recap_file_id", flat=True)
        ) == [new.id]
        # Staff see it on the recap; the unread old one is not listed.
        assert [r["file_id"] for r in shelf_check.recap_shelf_photos(retail.id)] == [new.id]

    def test_moving_the_start_day_needs_only_the_setting(self):
        recap = self._recap("Kroger 12")
        self._tagged(recap, "new.jpg")
        self._model_says(_answer())
        later = settings.TAGGED_SHELF_FROM + timedelta(days=7)

        with override_settings(TAGGED_SHELF_FROM=later):
            assert read_pending_shelf_photos(limit=10)["read"] == 0
            assert shelf_check.old_tagged_shelf_files().count() == 1
        assert shelf_check.old_tagged_shelf_files().count() == 0
        assert read_pending_shelf_photos(limit=10)["read"] == 1

    @pytest.mark.asyncio
    async def test_a_tagged_photo_does_not_move_the_brand_figures(self):
        recap = await sync_to_async(self._recap)("Kroger 12")
        photo = await sync_to_async(self._tagged)(recap, "new.jpg")
        unread = await self._summary(self.client_user)
        await sync_to_async(self._reading)(photo, "yes")
        read = await self._summary(self.client_user)
        assert unread["visits"] == read["visits"] == 0
        assert unread["unreadVisits"] == read["unreadVisits"] == 0

    def test_the_command_only_counts_unless_told_to_read(self):
        recap = self._recap("Kroger 12")
        self._tagged(recap, "old1.jpg", old=True)
        self._tagged(recap, "old2.jpg", old=True)
        self._tagged(recap, "new.jpg")
        self._tagged(recap, "in-shelf.jpg", old=True, category=self.shelf)
        out = StringIO()

        call_command("read_tagged_shelf_photos", stdout=out)

        month = (settings.TAGGED_SHELF_FROM - timedelta(days=1)).strftime("%Y-%m")
        assert f"Alpha Seltzer (#{self.tenant.id}) | {month} | 2 | 2" in out.getvalue()
        assert "Total: 2" in out.getvalue()
        assert self.post.call_count == 0 and self.download.call_count == 0
        assert not recap_models.ShelfReading.objects.exists()

        for bad in (["--apply"], ["--apply", "--limit", "0"], ["--apply", "--limit", "9999"]):
            with pytest.raises(CommandError):
                call_command("read_tagged_shelf_photos", *bad, stdout=StringIO())
        assert self.post.call_count == 0

    def test_old_photos_read_by_the_command_respect_the_limit_and_never_alert(self):
        self._subscribe()
        recap = self._recap("Kroger 12")
        first = self._tagged(recap, "old1.jpg", old=True)
        second = self._tagged(recap, "old2.jpg", old=True)
        self._model_says(_answer(productOnShelf="no", price="4.99"))
        out = StringIO()

        with self._outbox() as (webhooks, regional):
            call_command("read_tagged_shelf_photos", "--apply", "--limit", "1", stdout=out)
            assert self.post.call_count == 1
            assert recap_models.ShelfReading.objects.get().custom_recap_file == second
            assert shelf_check.send_held_shelf_alerts(recap.id) == 0
            self._correct(second, product_on_shelf="no", price="5.99")
            assert shelf_check.send_held_shelf_alerts(recap.id) == 0
        assert webhooks == [] and regional == []
        assert "Read 1," in out.getvalue()
        assert not hasattr(
            recap_models.CustomRecapFile.objects.get(id=first.id), "shelf_reading"
        )
