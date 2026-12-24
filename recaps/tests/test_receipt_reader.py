"""Receipt reading, the spend-vs-receipts review check, and the check-in
field-issue beacon."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from recaps import models as recap_models
from recaps.checkin_issue_schema import summarize_issues
from recaps.receipt_reader import (
    ERROR_NO_ANSWER,
    ERROR_READING_FAILED,
    compare_spend_to_receipts,
    READER_VERSION,
    interpret_reading,
    parse_store_number,
    parse_total,
    pending_receipt_files,
    read_pending_receipts,
    requeue_failed_receipts,
)
from utils.ai_telemetry import (
    _brand_of_call,
    is_daily_spend_cap_exceeded,
    record_ai_event,
)
from utils.ai_text import AiUnavailable


# ─── Pure ───────────────────────────────────────────────────────────


def test_parse_total_accepts_only_plausible_amounts():
    assert parse_total("38.11") == Decimal("38.11")
    assert parse_total("$1,253.42") == Decimal("1253.42")
    assert parse_total("17.9") == Decimal("17.90")
    assert parse_total("0") is None
    assert parse_total("3001217321615444") is None  # a barcode, not a total
    assert parse_total("12.345") is None
    assert parse_total("total") is None
    assert parse_total("9999.00") is None  # above the plausibility cap


def _model(total="38.11", lines=None, **extra):
    return {
        "isReceipt": True, "totalLegible": True, "total": total,
        "merchant": "H-E-B", "storeNumber": "", "date": "2026-10-10",
        "lines": lines if lines is not None else [], **extra,
    }


RECEIPT_ANSWER = _model("41.43", [{"amount": "41.43", "kind": "charge"}])


def test_store_number_is_digits_only():
    assert parse_store_number("#614") == "614"
    assert parse_store_number("0092") == "92"
    assert parse_store_number("Store 540") == "540"
    assert parse_store_number("") == ""
    assert parse_store_number("8005551212") == ""  # a phone number


def test_single_charge_receipt_keeps_total_and_store():
    out = interpret_reading(_model("41.43", [{"amount": "41.43", "kind": "charge"}], storeNumber="#658"))
    assert out["status"] == "read"
    assert out["total"] == Decimal("41.43")
    assert out["store_number"] == "658"
    assert out["charges"] == ["41.43"]


def test_card_screenshot_with_two_charges_sums():
    lines = [{"amount": "22.42", "kind": "charge"}, {"amount": "11.56", "kind": "charge"}]
    out = interpret_reading(_model("33.98", lines))
    assert out["total"] == Decimal("33.98")
    assert out["charges"] == ["22.42", "11.56"]


def test_purchase_refund_repurchase_nets():
    lines = [
        {"amount": "14.94", "kind": "charge"},
        {"amount": "14.94", "kind": "refund"},
        {"amount": "14.94", "kind": "charge"},
    ]
    out = interpret_reading(_model("14.94", lines))
    assert out["total"] == Decimal("14.94")
    assert out["charges"] == ["14.94", "-14.94", "14.94"]


def test_refund_only_receipt_is_negative():
    out = interpret_reading(_model("-7.59", [{"amount": "7.59", "kind": "refund"}]))
    assert out["status"] == "read"
    assert out["total"] == Decimal("-7.59")


def test_lines_that_disagree_with_total_are_dropped():
    out = interpret_reading(_model("38.11", [{"amount": "30.00", "kind": "charge"}]))
    assert out["total"] == Decimal("38.11")
    assert out["charges"] == ["38.11"]


def test_half_read_lines_fall_back_to_total():
    out = interpret_reading(_model("38.11", [{"amount": "n/a", "kind": "charge"}]))
    assert out["total"] == Decimal("38.11")
    assert out["charges"] == ["38.11"]


def test_interpret_reading_is_unreadable_unless_confident():
    good = {"isReceipt": True, "totalLegible": True, "total": "40.66",
            "merchant": "Smart & Final", "date": "2026-10-10"}
    out = interpret_reading(good)
    assert out == {"status": "read", "total": Decimal("40.66"),
                   "merchant": "Smart & Final", "receipt_date": "2026-10-10",
                   "store_number": "", "charges": ["40.66"]}
    assert interpret_reading({**good, "totalLegible": False})["status"] == "unreadable"
    assert interpret_reading({**good, "isReceipt": False})["status"] == "unreadable"
    assert interpret_reading({**good, "total": "n/a"})["status"] == "unreadable"
    assert interpret_reading(None)["status"] == "unreadable"
    assert interpret_reading({**good, "date": "10/10/26"})["receipt_date"] == ""


def _read(total):
    return {"status": "read", "total": Decimal(str(total))}


def test_compare_flags_entered_spend_far_from_the_receipts():
    # Fresh Vintage, Oct 11: $300 entered, five receipts totalling $138.63.
    out = compare_spend_to_receipts(
        300, [_read(38.11), _read(40.66), _read(23.92), _read(17.97), _read(17.97)], 5
    )
    assert out["status"] == "flag"
    assert "$300.00 entered, receipts total $138.63" == out["label"]
    assert "$161.37 more than 5 receipts" in out["detail"]


def test_compare_passes_within_tolerance():
    assert compare_spend_to_receipts(38.50, [_read(38.11)], 1)["status"] == "pass"
    assert compare_spend_to_receipts(100, [_read(96)], 1)["status"] == "pass"  # 5%
    assert compare_spend_to_receipts(100, [_read(94)], 1)["status"] == "flag"


def test_two_photos_of_one_receipt_count_once():
    one = {**_read(38.30), "fingerprint": "same", "ticket_key": "t", "loose_key": "l"}
    # The second photo may miss the store's name, so only the loose key is there.
    for again in (dict(one), {**_read(38.30), "fingerprint": "", "ticket_key": "", "loose_key": "l"}):
        for photos in ([one, again], [again, one]):
            out = compare_spend_to_receipts(38.30, photos, 2)
            assert out["status"] == "pass"
            assert "1 receipt total $38.30" in out["detail"]
    # Two stores can print one ticket number on one day.
    stores = [{**_read(10), "loose_key": "l", "fingerprint": n, "store_number": n} for n in ("903", "412")]
    assert compare_spend_to_receipts(20, stores, 2)["status"] == "pass"
    # A return has its purchase's keys: both count.
    returned = {**one, "total": Decimal("-38.30")}
    for photos in ([one, returned], [returned, one]):
        assert "receipts total $0.00" in compare_spend_to_receipts(38.30, photos, 2)["label"]
    # Two receipts that only cost the same are still two.
    for other in ({**_read(38.30), "fingerprint": "other"}, _read(38.30)):
        assert compare_spend_to_receipts(38.30, [one, other], 2)["status"] == "flag"
    assert compare_spend_to_receipts(38.30, [_read(38.30), _read(38.30)], 2)["status"] == "flag"


def test_compare_is_na_when_it_would_be_a_guess():
    assert compare_spend_to_receipts(None, [_read(10)], 1)["status"] == "na"
    assert compare_spend_to_receipts(50, [], 0)["status"] == "na"
    # One of two receipts has not been read yet.
    assert compare_spend_to_receipts(50, [_read(20)], 2)["status"] == "na"
    # Nothing readable at all.
    assert compare_spend_to_receipts(50, [{"status": "unreadable", "total": None}], 1)["status"] == "na"


def test_compare_with_an_unreadable_receipt_only_flags_overage():
    unreadable = {"status": "unreadable", "total": None}
    # Entered more than what could be read: the unread receipt may explain it.
    assert compare_spend_to_receipts(100, [_read(40), unreadable], 2)["status"] == "na"
    # Receipts already exceed what was entered: that is a real mismatch.
    out = compare_spend_to_receipts(20, [_read(60), unreadable], 2)
    assert out["status"] == "flag" and "more than the $20.00 entered" in out["label"]


def test_summarize_issues_groups_by_kind_most_frequent_first():
    t = timezone.now()
    out = summarize_issues(
        [
            ("photo_upload_failed", 1, t, "timeout"),
            ("gps_denied", 2, t, ""),
            ("photo_upload_failed", 1, t, "old"),
            ("photo_upload_failed", 3, t, ""),
        ]
    )
    assert [s["kind"] for s in out] == ["photo_upload_failed", "gps_denied"]
    assert out[0]["count"] == 3 and out[0]["events"] == 2
    assert out[0]["last_detail"] == "timeout"
    assert out[0]["label"] == "Photo uploads failed"


# ─── With the database ──────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
class TestReceiptReadingDb(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Receipt Brand")
        self.et = event_models.EventType.objects.create(
            name="Retail Sampling", slug="receipt-retail", tenant=self.tenant,
            created_by=self.sys,
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Receipt Retail", event_type=self.et, tenant=self.tenant,
            created_by=self.sys,
        )
        self.file_type = recap_models.FileType.objects.create(
            name="image", created_by=self.sys
        )
        self.receipts = recap_models.FileRecapCategory.objects.create(
            name="Expense Receipts", tenant=self.tenant, created_by=self.sys
        )
        self.booth = recap_models.FileRecapCategory.objects.create(
            name="Booth setup", tenant=self.tenant, created_by=self.sys
        )
        when = timezone.make_aware(datetime(2026, 10, 11, 12))
        self.event = event_models.Event.objects.create(
            name="Costco", tenant=self.tenant, address="1 Main St", date=when,
            event_type=self.et, created_by=self.sys, updated_by=self.sys,
        )
        self.recap = recap_models.CustomRecap.objects.create(
            name="r", approved=True, submitted_at=when, event=self.event,
            tenant=self.tenant, custom_recap_template=self.template,
            created_by=self.sys,
        )

    def _file(self, name, category):
        return recap_models.CustomRecapFile.objects.create(
            name=name, url=f"recap_files/{name}", custom_recap=self.recap,
            file_type=self.file_type, file_recap_category=category,
            created_by=self.sys,
        )

    def test_reads_each_receipt_once_and_ignores_other_photos(self):
        r1 = self._file("r1.jpg", self.receipts)
        r2 = self._file("r2.jpg", self.receipts)
        self._file("booth.jpg", self.booth)
        self._file("scan.pdf", self.receipts)  # not an image

        answers = iter(
            [
                {"status": "read", "total": Decimal("38.11"), "merchant": "Walmart", "receipt_date": ""},
                {"status": "unreadable", "total": None, "merchant": "", "receipt_date": ""},
            ]
        )
        with patch("utils.gcs.download_blob_bytes", return_value=b"img"), patch(
            "utils.gcs.extract_blob_name_from_url", side_effect=lambda u: u
        ), patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **k: b), patch(
            "recaps.receipt_reader.read_receipt_image", side_effect=lambda *a, **k: next(answers)
        ) as reader:
            first = read_pending_receipts(limit=10)
            second = read_pending_receipts(limit=10)

        assert reader.call_count == 2  # only the two receipt images, once each
        assert first["read"] == 1 and first["unreadable"] == 1 and first["skipped"] == 0
        assert second["read"] == 0 and second["unreadable"] == 0
        rows = dict(
            recap_models.ReceiptReading.objects.values_list("custom_recap_file_id", "status")
        )
        assert set(rows) == {r1.id, r2.id}
        assert sorted(rows.values()) == ["read", "unreadable"]

    def test_reread_older_fills_new_fields_once(self):
        r1 = self._file("old.jpg", self.receipts)
        recap_models.ReceiptReading.objects.create(
            custom_recap_file=r1, status="read", total=Decimal("9.96"), merchant="H-E-B",
        )  # written by the v1 reader
        new = {
            "status": "read", "total": Decimal("9.96"), "merchant": "H-E-B",
            "receipt_date": "2026-10-04", "store_number": "291", "charges": ["9.96"],
        }
        with patch("utils.gcs.download_blob_bytes", return_value=b"img"), patch(
            "utils.gcs.extract_blob_name_from_url", side_effect=lambda u: u
        ), patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **k: b), patch(
            "recaps.receipt_reader.read_receipt_image", return_value=new
        ) as reader:
            plain = read_pending_receipts(limit=10)
            first = read_pending_receipts(limit=10, reread_older=True)
            second = read_pending_receipts(limit=10, reread_older=True)

        assert plain["read"] == 0  # without the flag, an old reading is left alone
        assert first["read"] == 1 and second["read"] == 0
        assert reader.call_count == 1
        row = recap_models.ReceiptReading.objects.get(custom_recap_file=r1)
        assert row.store_number == "291"
        assert row.charges == ["9.96"]
        assert row.reader_version == READER_VERSION

    def _run(self, answers, **kwargs):
        """One run where the model gives ``answers`` in turn. A string is a
        failure of that kind, recorded the way utils.ai_text records it."""
        left = iter(answers)

        def vision(*args, **kw):
            answer = next(left)
            if not isinstance(answer, str):
                return answer
            try:
                raise type("Failed", (AiUnavailable,), {"kind": answer})("down")
            except AiUnavailable:
                record_ai_event(model="gpt-6.1-terra", error=True)
            return None

        with patch("utils.gcs.download_blob_bytes", return_value=b"img"), patch(
            "utils.gcs.extract_blob_name_from_url", side_effect=lambda u: u
        ), patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **k: b), patch(
            "recaps.receipt_reader.generate_vision_json", side_effect=vision
        ) as model:
            report = read_pending_receipts(limit=10, **kwargs)
        report["calls"] = model.call_count
        return report

    def _rows(self):
        return list(
            recap_models.ReceiptReading.objects.order_by("custom_recap_file_id").values_list(
                "status", "attempts"
            )
        )

    def test_an_outage_uses_no_tries_and_ends_the_run(self):
        for n in range(5):
            self._file(f"r{n}.jpg", self.receipts)
        for kind in ("quota", "access", "outage"):
            report = self._run([kind] * 5)
            assert report["calls"] == 3
            assert report["stopped"] == "failures"
            assert report["kept_waiting"] == 3 and report["failed"] == 0
            assert report["ai_unavailable"] is True
            # Still unread, so a later run tries them.
            assert self._rows() == ([("pending", 0)] * 3 if kind == "outage" else [])
            assert report["model_calls_today"] == 0
        after = self._run([RECEIPT_ANSWER] * 5)
        assert after["read"] == 5 and after["stopped"] == ""

    def test_the_report_says_when_nothing_was_answered(self):
        for n in range(2):
            self._file(f"r{n}.jpg", self.receipts)
        # Too few to stop the run, but the model answered none of them.
        assert self._run(["outage"] * 2)["stopped"] == "ai_unavailable"
        assert self._run([RECEIPT_ANSWER, "outage"])["stopped"] == ""
        with patch(
            "recaps.receipt_reader.read_receipt_image", side_effect=AiUnavailable("no key")
        ):
            assert self._run([])["stopped"] == "ai_unavailable"

    def test_receipts_that_get_no_answer_in_time_let_the_others_go_first(self):
        self._file("old.jpg", self.receipts)
        slow = [self._file(f"slow{n}.jpg", self.receipts).id for n in range(3)]
        recap_models.ReceiptReading.objects.create(
            custom_recap_file_id=slow[0], status="failed", attempts=2
        )
        first = self._run(["outage"] * 3)
        assert (first["calls"], first["stopped"]) == (3, "failures")
        # The next run reads the older one, then tries each slow one once.
        second = self._run([RECEIPT_ANSWER] + ["outage"] * 3)
        assert (second["read"], second["calls"], second["kept_waiting"]) == (1, 4, 3)
        assert self._rows() == [("read", 1), ("failed", 2), ("pending", 0), ("pending", 0)]
        assert second["recap_ids"] == [self.recap.id]
        # The one that has waited longest is first among them.
        assert [f.id for f in pending_receipt_files()] == slow[::-1]
        done = self._run([RECEIPT_ANSWER] * 3)
        assert done["read"] == 3
        assert not recap_models.ReceiptReading.objects.exclude(error="").exists()

    def test_an_outage_during_a_recheck_keeps_the_reading_there_was(self):
        r1 = self._file("r1.jpg", self.receipts)
        recap_models.ReceiptReading.objects.create(
            custom_recap_file=r1, status="read", total=Decimal("9.96"), attempts=1,
        )
        report = self._run(["outage"], file_ids=[r1.id])
        assert report["ai_unavailable"] is True and report["kept_waiting"] == 1
        row = recap_models.ReceiptReading.objects.get(custom_recap_file=r1)
        assert (row.status, row.total, row.attempts) == ("read", Decimal("9.96"), 1)

    def test_a_photo_the_model_refuses_uses_a_try(self):
        self._file("r1.jpg", self.receipts)
        self._file("r2.jpg", self.receipts)
        report = self._run([RECEIPT_ANSWER, "refused"])
        assert report["failed"] == 1 and report["kept_waiting"] == 0
        assert report["ai_unavailable"] is False
        assert self._rows() == [("failed", 1), ("read", 1)]

    def test_a_run_where_nothing_works_stops_after_three(self):
        for n in range(5):
            self._file(f"r{n}.jpg", self.receipts)
        report = self._run(["other"] * 5)
        assert report["calls"] == 3 and report["stopped"] == "failures"
        assert self._rows() == [("failed", 1)] * 3

    def test_the_hourly_run_waits_at_the_warning_and_a_recheck_does_not(self):
        r1 = self._file("r1.jpg", self.receipts)
        seen = []

        def vision(*args, **kwargs):
            seen.append((is_daily_spend_cap_exceeded(), _brand_of_call()))
            return RECEIPT_ANSWER

        with patch("utils.gcs.download_blob_bytes", return_value=b"img"), patch(
            "utils.gcs.extract_blob_name_from_url", side_effect=lambda u: u
        ), patch("recaps.pdf.downscale_image_bytes", side_effect=lambda b, **k: b), patch(
            "recaps.receipt_reader.generate_vision_json", side_effect=vision
        ), patch("utils.ai_telemetry._daily_state", return_value="warn"):
            read_pending_receipts(limit=10)
            read_pending_receipts(limit=10, file_ids=[r1.id])
        assert seen == [(True, self.tenant.id), (False, self.tenant.id)]

    def test_requeue_lists_first_and_only_touches_failed_ai_calls(self):
        def failed(name, error, **extra):
            return recap_models.ReceiptReading.objects.create(
                custom_recap_file=self._file(name, self.receipts),
                **{"status": "failed", "attempts": 3, "error": error, **extra},
            )

        lost = [failed("a.jpg", ERROR_NO_ANSWER), failed("b.jpg", ERROR_READING_FAILED)]
        others = [
            failed("c.jpg", "Photo could not be downloaded"),
            failed("d.jpg", ERROR_NO_ANSWER, attempts=2),  # still has a try left
            failed("e.jpg", "", status="unreadable"),
        ]
        old = recap_models.CustomRecap.objects.create(
            name="old", approved=True, event=self.event, tenant=self.tenant,
            custom_recap_template=self.template, created_by=self.sys,
        )
        recap_models.CustomRecap.objects.filter(id=old.id).update(
            created_at=timezone.now() - timedelta(days=60)
        )
        too_old = failed("f.jpg", ERROR_NO_ANSWER)
        recap_models.CustomRecapFile.objects.filter(
            id=too_old.custom_recap_file.pk
        ).update(custom_recap=old)
        everything = recap_models.ReceiptReading.objects.order_by("id")
        before = list(everything.values_list("id", "status", "attempts", "error"))

        dry = requeue_failed_receipts()
        assert dry == {
            "dryRun": True, "sinceDays": 45, "found": 2, "tooOld": 1,
            "byBrand": [{"brand": "Receipt Brand", "count": 2}], "requeued": 0,
        }
        assert list(everything.values_list("id", "status", "attempts", "error")) == before

        assert requeue_failed_receipts(apply=True)["requeued"] == 2
        for row in lost:
            row.refresh_from_db()
            assert (row.status, row.attempts, row.error) == ("pending", 0, "")
        for row in [*others, too_old]:
            old_error = row.error
            row.refresh_from_db()
            assert row.status != "pending" and row.error == old_error
        assert requeue_failed_receipts(apply=True)["requeued"] == 0

    def test_requeue_endpoint_is_for_ignite_admins_and_lists_by_default(self):
        reading = recap_models.ReceiptReading.objects.create(
            custom_recap_file=self._file("a.jpg", self.receipts),
            status="failed", attempts=3, error=ERROR_NO_ANSWER,
        )
        url = "/api/admin/ai-telemetry/requeue-receipts"
        who = "utils.ai_telemetry_views._authenticated_user"
        allowed = "utils.ai_telemetry_views.user_grants_ignite_admin"

        def post(body=None):
            return Client(enforce_csrf_checks=True).post(
                url, json.dumps(body or {}), content_type="application/json"
            )

        def status():
            reading.refresh_from_db()
            return reading.status

        assert post({"apply": True}).status_code == 401
        with patch(who, return_value=self.sys), patch(allowed, return_value=False):
            assert post({"apply": True}).status_code == 403
        assert status() == "failed"
        with patch(who, return_value=self.sys), patch(allowed, return_value=True):
            assert Client().get(url).status_code == 405
            for body in ({}, {"apply": "true"}, {"apply": 1}):
                assert post(body).json()["receipts"]["dryRun"] is True
            assert status() == "failed"
            assert post({"apply": True}).json()["receipts"]["requeued"] == 1
        assert status() == "pending"

    def test_field_issue_beacon_stores_known_kinds_only(self):
        self.tenant.checkin_code = "RB-TEST12"
        self.tenant.save(update_fields=["checkin_code"])
        client = Client()

        def post(body):
            return client.post(
                "/api/public/checkin/RB-TEST12/client-event",
                data=json.dumps(body),
                content_type="application/json",
            )

        assert post({"kind": "photo_upload_failed", "detail": "PUT   timed out\n after 3 tries"}).status_code == 204
        assert post({"kind": "not_a_kind", "detail": "x"}).status_code == 204
        assert Client().post(
            "/api/public/checkin/NOPE-000000/client-event",
            data=json.dumps({"kind": "gps_denied"}),
            content_type="application/json",
        ).status_code == 204

        rows = list(
            recap_models.CheckinFieldIssue.objects.values_list("kind", "detail", "tenant_id")
        )
        assert rows == [("photo_upload_failed", "PUT timed out after 3 tries", self.tenant.id)]

    def test_a_clock_button_press_is_recorded_but_is_not_an_issue(self):
        from recaps.checkin_issue_schema import summarize_issues

        self.tenant.checkin_code = "RB-TEST12"
        self.tenant.save(update_fields=["checkin_code"])
        res = Client().post(
            "/api/public/checkin/RB-TEST12/client-event",
            data=json.dumps({"kind": "punch_tapped", "detail": "clock in 2026-11-14T16:45:00Z"}),
            content_type="application/json",
        )
        assert res.status_code == 204
        row = recap_models.CheckinFieldIssue.objects.get()
        assert (row.kind, row.detail) == ("punch_tapped", "clock in 2026-11-14T16:45:00Z")
        # The staff issue summary reads only real problems.
        issues = (
            recap_models.CheckinFieldIssue.objects.exclude(
                kind__in=recap_models.CheckinFieldIssue.NON_ISSUE_KINDS
            ).values_list("kind", "event_id", "created_at", "detail")
        )
        assert summarize_issues(issues) == []
