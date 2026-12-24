"""A scheduled job that fails partway answers with an error, not a quiet yes.

Google Cloud Scheduler only shows a run as failed when the answer is one.
Running out of time, and a pause by the daily AI limit, are not failures: the
next run carries on.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.test import Client
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import geocoding
from events.models import Event, EventType
from recaps import models as recap_models
from scripts.sync_cloud_scheduler import _catalogue

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def header_key(settings):
    settings.INTERNAL_CRON_SECRET = "key"


def _fire(job_id: str):
    """Send exactly the request the scheduler would."""
    return Client().post(_catalogue()[job_id].build_uri(""), headers={"X-Cron-Secret": "key"})


class TestJobsThatGoBrandByBrand(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def two_brands(self, db):
        self.sys = self.get_system_user()
        self.brands = [self.create_tenant(name=n) for n in ("First Brand", "Second Brand")]
        self.when = timezone.now() - timedelta(days=2)
        for brand in self.brands:
            kind = EventType.objects.create(
                name="Demo", slug=f"demo-{brand.id}", tenant=brand, created_by=self.sys
            )
            template = recap_models.CustomRecapTemplate.objects.create(
                name="Demo", event_type=kind, tenant=brand, created_by=self.sys
            )
            event = Event.objects.create(
                name="Demo", tenant=brand, address="1 Main St", date=self.when,
                event_type=kind, created_by=self.sys, updated_by=self.sys,
            )
            recap_models.CustomRecap.objects.create(
                name="Demo", approved=True, submitted_at=self.when, event=event,
                tenant=brand, custom_recap_template=template, created_by=self.sys,
            )

    def _first_fails(self, answer):
        """Stand in for the work on one brand: the first one breaks."""
        seen: list[object] = []

        def work(brand, *_args, **_kwargs):
            seen.append(getattr(brand, "tenant_id", None) or getattr(brand, "id", brand))
            if len(seen) == 1:
                raise RuntimeError("boom")
            return answer

        return seen, work

    def _both(self, seen):
        return sorted(seen) == sorted(b.id for b in self.brands)

    def test_store_suggestions(self):
        seen, work = self._first_fails(None)
        with mock.patch(
            "recaps.management.commands.propose_recap_retailers.propose_for_event", work
        ):
            assert _fire("propose-recap-retailers").status_code == 500
        assert self._both(seen)

    def test_comment_tags(self):
        result = mock.Mock(calls=0, tagged=0, prompt_chars=0, recaps_with_comments=0)
        seen, work = self._first_fails(result)
        with mock.patch("consumer_mentions.tagging.tag_tenant", work):
            assert _fire("tag-consumer-mentions").status_code == 500
        assert self._both(seen)

    @pytest.mark.parametrize("reason,status", [("no credits left", 500), ("daily ai spend cap", 200)])
    def test_comment_tags_when_the_model_is_out(self, reason, status):
        from utils.ai_text import AiUnavailable

        with mock.patch("consumer_mentions.tagging.tag_tenant", side_effect=AiUnavailable(reason)):
            assert _fire("tag-consumer-mentions").status_code == status

    def test_store_insights(self):
        seen, work = self._first_fails({"found": 0, "written": 1})
        with (
            mock.patch("brand_insights.service.generate_for_tenant", work),
            mock.patch(
                "brand_insights.service.tenants_with_recent_recaps",
                return_value=[b.id for b in self.brands],
            ),
        ):
            response = _fire("brand-insights")
        assert response.status_code == 500
        assert (response.json()["failed"], response.json()["written"]) == (1, 1)
        assert self._both(seen)

    @pytest.mark.parametrize("paused,status", [(False, 500), (True, 200)])
    def test_client_summaries(self, paused, status):
        seen, work = self._first_fails((mock.Mock(), None))
        with (
            mock.patch("recaps.weekly_summary.generate_summary_draft", work),
            mock.patch(
                "recaps.weekly_summary._recap_counts",
                return_value={b.id: 1 for b in self.brands},
            ),
            mock.patch("utils.ai_telemetry._daily_state", return_value="stop" if paused else "ok"),
        ):
            response = _fire("monthly-client-drafts")
        assert response.status_code == status
        assert (response.json()["failed"], response.json()["written"]) == (1, 1)
        assert self._both(seen)

    @pytest.mark.parametrize("paused,status", [(False, 500), (True, 200)])
    def test_comment_themes(self, paused, status):
        with (
            mock.patch("recaps.feedback_themes.gather_comments", return_value=(["a"] * 50, False)),
            mock.patch("recaps.feedback_themes.source_hash", return_value="new"),
            mock.patch(
                "recaps.feedback_themes.get_feedback_themes",
                return_value={"status": "unavailable"},
            ),
            mock.patch("recaps.comment_insights.get_competitor_mentions"),
            mock.patch("recaps.comment_insights.get_product_regions"),
            mock.patch("utils.ai_telemetry._daily_state", return_value="warn" if paused else "ok"),
        ):
            assert _fire("prebuild-feedback-themes").status_code == status

    @pytest.mark.parametrize("error,status", [(None, 200), (RuntimeError("boom"), 500)])
    def test_product_knowledge(self, error, status):
        from product_knowledge.models import KnowledgeRefresh

        slow_site = {"complete": False, "message": "The site did not answer in time."}
        seen, work = self._first_fails(slow_site)
        type(self.brands[0]).objects.update(brand_website_url="https://brand.example")
        with (
            mock.patch("product_knowledge.fetch.make_fetcher"),
            mock.patch("product_knowledge.refresh.refresh_documents", return_value={"complete": True}),
            mock.patch("product_knowledge.refresh.crawl_website", work if error else lambda *a, **k: slow_site),
        ):
            assert _fire("refresh-product-knowledge").status_code == status
        assert not error or self._both(seen)
        assert KnowledgeRefresh.objects.filter(finished_at__isnull=True).count() == 0

    @pytest.mark.parametrize("job_id", ["geocode-events", "geocode-account-map"])
    def test_map_lookups_when_google_does_not_answer(self, job_id):
        from events.models import Request, RequestType

        Event.objects.update(address="12 Main Street, Austin, TX 78701", date=timezone.now())
        Request.objects.create(
            name="Demo", address="12 Main Street, Austin, TX 78701", date=timezone.now(),
            tenant=self.brands[0], created_by=self.sys,
            request_type=RequestType.objects.create(
                name="Demo", tenant=self.brands[0], created_by=self.sys
            ),
        )
        with (
            mock.patch.object(geocoding, "geocoding_status", return_value=""),
            mock.patch.object(
                geocoding, "lookup_address", return_value=(geocoding.NO_KEY, None, "no key")
            ),
        ):
            assert _fire(job_id).status_code == 500


class TestSheetExports(AmbassadorsGraphQLTestCase):
    FAILED = {"ok": False, "error": "write-failed"}
    WROTE = {"ok": True, "rows": 1, "columns": 1, "tab": "Demo Recaps"}

    @pytest.mark.parametrize(
        "job_id,writer",
        [
            ("daily-ld-recaps", "export_ld_recaps_to_sheet.write_ld_recaps"),
            ("daily-ld-summary", "export_ld_summary_to_sheet.write_ld_summary"),
        ],
    )
    def test_a_sheet_that_was_not_written(self, job_id, writer):
        self.create_tenant(name="Liquid Death")
        for result, status in ((self.WROTE, 200), (self.FAILED, 500)):
            with mock.patch(f"recaps.management.commands.{writer}", return_value=result):
                assert _fire(job_id).status_code == status

    @pytest.mark.parametrize(
        "first,status",
        [(WROTE, 200), (FAILED, 500), ({**WROTE, "summary": FAILED}, 500)],
    )
    def test_one_bad_sheet_does_not_stop_the_next(self, first, status):
        for n in (1, 2):
            brand = self.create_tenant(name=f"Sheet Brand {n}")
            brand.recap_export_sheet_url = f"https://docs.google.com/spreadsheets/d/{n}/edit"
            brand.save(update_fields=["recap_export_sheet_url"])
        with mock.patch(
            "recaps.management.commands.export_recaps_to_sheet.refresh_recap_export",
            side_effect=[first, self.WROTE],
        ) as write:
            response = Client().post(
                "/internal/cron/export-recaps-to-sheet?all_linked=true&dry_run=false",
                headers={"X-Cron-Secret": "key"},
            )
        assert response.status_code == status
        assert write.call_count == 2


    @pytest.mark.parametrize("failed,status", [(0, 200), (1, 500)])
    def test_a_staffing_tab_that_could_not_be_read(self, failed, status):
        result = {
            "sources": 2, "failed": failed, "not_stored": 0, "rows": 0, "matched": 0,
            "no_event": 0, "ambiguous": 0, "dry_run": False, "lines": [],
        }
        with mock.patch("events.sheet_staffing.sync_sheet_staffing", return_value=result):
            assert _fire("sheet-staffing-sync").status_code == status

    @pytest.mark.parametrize("broken,status", [("", 200), ("write", 500), ("read", 500)])
    def test_a_tracker_row_that_was_not_added(self, broken, status):
        from events.models import Request, RequestType
        from utils import sheets_mirror

        user = self.get_system_user()
        for n in (1, 2):
            brand = self.create_tenant(name=f"Tracker Brand {n}")
            Request.objects.create(
                name="Demo", date=timezone.now() + timedelta(days=3), address="1 Main St",
                tenant=brand, created_by=user,
                request_type=RequestType.objects.create(name="Demo", tenant=brand, created_by=user),
            )
            # Linked afterwards, so saving the request did not mirror it.
            brand.linked_sheet_url = f"https://docs.google.com/spreadsheets/d/sheet{n}/edit"
            brand.save(update_fields=["linked_sheet_url"])
        service = mock.MagicMock()
        service.spreadsheets().values().get().execute.side_effect = [
            RuntimeError("boom") if broken == "read" else {"values": []}, {"values": []},
        ]
        row = ["", "", "12/25/2026", "", "9a", "1p", "1 Main St", "", ""]
        with (
            mock.patch.object(sheets_mirror, "_service", return_value=service),
            mock.patch.object(
                sheets_mirror, "_tenant_layout", return_value=sheets_mirror.LD_RETAIL_LAYOUT
            ),
            mock.patch.object(sheets_mirror, "_ld_existing_rows", return_value={}),
            mock.patch.object(sheets_mirror, "_ld_retail_row", return_value=row),
            mock.patch.object(
                sheets_mirror, "_ld_upsert_request_row",
                side_effect=[RuntimeError("boom") if broken == "write" else True, True],
            ) as write,
        ):
            response = _fire("reconcile-tracker-rows")
        assert response.status_code == status
        # The second brand still got its row.
        assert write.call_count == (1 if broken == "read" else 2)
        assert f'"written": {1 if broken else 2}' in response.json()["log"]


class TestReceipts:
    READ = {"read": 1, "stopped": "", "ai_unavailable": False, "recap_ids": []}

    @pytest.mark.parametrize(
        "stopped,state,status",
        [
            ("", "ok", 200), ("failures", "ok", 500), ("ai_unavailable", "ok", 500),
            ("failures", "warn", 200), ("ai_unavailable", "stop", 200),
        ],
    )
    def test_when_the_model_does_not_answer(self, stopped, state, status):
        with (
            mock.patch(
                "recaps.receipt_reader.read_pending_receipts",
                return_value={**self.READ, "stopped": stopped},
            ),
            mock.patch("utils.ai_telemetry._daily_state", return_value=state),
        ):
            response = _fire("read-recap-receipts")
        assert response.status_code == status
        assert response.json()["report"]["stopped"] == stopped

    @pytest.mark.parametrize(
        "step,outcome",
        [
            ("receipt_reader.reconcile_stored_readings", {"side_effect": RuntimeError("boom")}),
            ("receipt_flags.check_recaps", {"side_effect": RuntimeError("boom")}),
            ("receipt_flags.check_recaps", {"return_value": {"recaps": 3, "errors": 1}}),
        ],
    )
    def test_when_a_later_step_fails(self, step, outcome, settings):
        settings.RECEIPT_FLAGS_ENABLED = True
        with (
            mock.patch("recaps.receipt_reader.read_pending_receipts", return_value=self.READ),
            mock.patch(f"recaps.{step}", **outcome),
        ):
            response = _fire("read-recap-receipts")
        assert response.status_code == 500
        assert response.json()["report"]["read"] == 1


@pytest.mark.parametrize("failed,status", [(0, 200), (1, 500)])
def test_a_deck_that_could_not_be_built(failed, status):
    report = {"done": 1, "gave_up": 0, "skipped": 0, "failed": failed}
    with mock.patch("recap_decks.builder.finish_pending_builds", return_value=report):
        response = _fire("build-recap-decks")
    assert (response.status_code, response.json()["report"]) == (status, report)


@pytest.mark.parametrize("state,status", [("ok", 500), ("warn", 200), ("stop", 200)])
@pytest.mark.parametrize(
    "job_id,work,stopped",
    [
        ("read-shelf-photos", "recaps.shelf_check.read_pending_shelf_photos", "failures"),
        ("read-shelf-photos", "recaps.shelf_check.read_pending_shelf_photos", "unavailable"),
        ("score-recap-photos", "recaps.photo_picks.score_pending_photos", "model_failing"),
        ("tag-recap-photos", "photo_library.tagging.tag_pending_photos", "ai_unavailable"),
    ],
)
def test_photo_jobs_when_the_model_does_not_answer(job_id, work, stopped, state, status):
    report = {
        "stopped": stopped, "dry_run": False, "model_calls": 0, "pending": 0, "looked_at": 0,
        "copied": 0, "excluded": 0, "unreadable": 0, "errors": 0,
    }
    with (
        mock.patch(work, return_value=report),
        mock.patch("utils.ai_telemetry._daily_state", return_value=state),
    ):
        assert _fire(job_id).status_code == status


@pytest.mark.parametrize(
    "job_id,work,stopped",
    [
        ("read-shelf-photos", "recaps.shelf_check.read_pending_shelf_photos", "time"),
        ("score-recap-photos", "recaps.photo_picks.score_pending_photos", "budget"),
    ],
)
def test_running_out_of_time_is_not_a_failure(job_id, work, stopped):
    with mock.patch(work, return_value={"stopped": stopped}):
        assert _fire(job_id).status_code == 200
