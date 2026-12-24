"""The jobs Google may run are harmless when two runs overlap or repeat.

Google can deliver a start twice, a slow run can meet the next one, and staff
can start a job by hand while it runs. Each job must then do its work once.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
from unittest import mock

import psycopg
import pytest
from django.core import mail
from django.db import connection, connections
from django.test import Client
from django.utils import timezone
from PIL import Image

from ambassadors.models import AmbassadorEvent, Attendance, PushNotification, Source
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.models import CronRun
from events.models import Event, EventType, Retailer
from pilot.models import PosFeedConfig, PosFeedDrop
from recap_decks import builder
from recap_decks.models import ClientRecapDeck
from recaps import models as recap_models
from scripts.sync_cloud_scheduler import GOOGLE_JOBS, _catalogue
from timeclock import sheets
from timeclock.models import ClockLink, ClockSession
from timeclock.tests.fake_sheets import FakeSheets
from utils.send_once import send_once

pytestmark = pytest.mark.django_db(transaction=True)

# Lock name where it is not simply the endpoint's.
LOCKS = {"clock-links": "clock-links-sync"}


def _fire(job_id: str) -> dict:
    """Send exactly the request Google would, and return the JSON answer."""
    url = _catalogue()[job_id].build_uri("")
    try:
        response = Client().post(url, headers={"X-Cron-Secret": "key"})
        assert response.status_code == 200, response.content
        return response.json()
    finally:
        if threading.current_thread() is not threading.main_thread():
            connections.close_all()


def _fire_together(job_id: str) -> list[dict]:
    with ThreadPoolExecutor(2) as pool:
        return [f.result(timeout=60) for f in [pool.submit(_fire, job_id) for _ in range(2)]]


def _meet_before(real):
    """Hold each caller until the other arrives, or 2s: the worst overlap."""
    gate = threading.Barrier(2)

    def wrapper(*args, **kwargs):
        try:
            gate.wait(timeout=2)
        except threading.BrokenBarrierError:
            pass
        return real(*args, **kwargs)

    return wrapper


@contextmanager
def _no_lock(name):
    yield True


@pytest.fixture(autouse=True)
def like_the_live_server(settings, monkeypatch):
    settings.INTERNAL_CRON_SECRET = "key"
    # As deployed: a database connection is not kept once it is let go.
    monkeypatch.setitem(connections.settings["default"], "CONN_MAX_AGE", 0)
    connection.close()


class _FakeAi:
    """Stands in for the HTTP call to the AI provider, and for nothing else.

    During call number ``meanwhile_at`` it runs ``meanwhile`` on another
    thread, as if a second server had started the same job just then.
    """

    def __init__(self, reply: dict, *, meanwhile, meanwhile_at: int):
        self.reply = reply
        self.meanwhile, self.meanwhile_at = meanwhile, meanwhile_at
        self.asked: list[str] = []
        self.answers: list[dict] = []

    def post(self, _url, *, json: dict, **_kwargs):
        self.asked.append(str(json["messages"][-1]["content"]))
        if len(self.asked) == self.meanwhile_at:
            with ThreadPoolExecutor(1) as pool:
                self.answers.append(pool.submit(self.meanwhile).result(timeout=60))
        return mock.Mock(status_code=200, json=lambda: self.reply)


def _ai_reply(content: dict) -> dict:
    return {
        "model": "test-model",
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 1000, "completion_tokens": 100},
    }


@contextmanager
def _another_run_of(slug: str):
    """A second server is doing this job right now."""
    params = connection.get_connection_params()
    login = {k: params[k] for k in ("host", "port", "user", "password", "dbname") if params.get(k)}
    with psycopg.connect(**login, autocommit=True) as other_run:
        other_run.execute(
            "SELECT pg_advisory_lock(hashtext(%s))", [f"spark:cron:{LOCKS.get(slug, slug)}"]
        )
        yield


# check-cron-health has no lock: it writes its one email a day down before it
# sends it (see test_two_checks_together_send_one_email).
@pytest.mark.parametrize("job_id", [j for j in GOOGLE_JOBS if j != "check-cron-health"])
def test_a_run_stands_down_while_another_holds_the_job(job_id):
    spec = _catalogue()[job_id]
    with _another_run_of(spec.slug):
        response = Client().post(spec.build_uri(""), headers={"X-Cron-Secret": "key"})
    # A message job answers 409, so a start that met another is tried again.
    assert (response.status_code, response.json()) in (
        (200, {"ok": True, "skipped": "locked"}),
        (409, {"ok": False, "skipped": "locked"}),
    )


def test_two_checks_together_send_one_email(monkeypatch):
    CronRun.objects.create(
        name="shift-sms", last_run_at=timezone.now() - timedelta(hours=5), last_ok=True
    )
    sent: list[str] = []
    monkeypatch.setattr(
        "tenants.support._resolve_ignite_recipients", lambda: ["ops@igniteproductions.co"]
    )
    monkeypatch.setattr(
        "utils.mailer.Mailer.send_now",
        lambda self: sent.append(self.envelope().subject) or True,
    )
    monkeypatch.setattr(
        "digest.management.commands.check_cron_health.send_once", _meet_before(send_once)
    )
    assert [answer["ok"] for answer in _fire_together("check-cron-health")] == [True, True]
    assert sent == ["[Spark] 1 scheduled job is not working"]


class TestAutoClockOut(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def open_shift(self, db):
        roles = self.setup_default_roles()
        tenant = self.create_tenant(name="Double Run Tenant")
        admin = self.create_user(
            username="double-admin", email="double-admin@test.com", role=roles["spark_admin"]
        )
        ba = self.create_user(
            username="double-ba", email="double-ba@test.com", role=roles["ambassador"]
        )
        ambassador = self.create_ambassador(ba)
        end = timezone.now() - timedelta(hours=5)
        start = end - timedelta(hours=4)
        self.event = self.create_event(
            name="Left open", tenant=tenant, date=start, start_time=start, end_time=end
        )
        AmbassadorEvent.objects.create(
            ambassador=ambassador,
            event=self.event,
            tenant=tenant,
            is_approved=True,
            created_by=admin,
        )
        source, _ = Source.objects.get_or_create(name="clock_in")
        Attendance.objects.create(
            ambassador=ambassador, event=self.event, source=source, clock_time=start
        )

    def _clock_outs(self):
        return Attendance.objects.filter(event=self.event, source__name="clock_out").count()

    def _overlap(self):
        from ambassadors import mutations

        meet = _meet_before(mutations._ensure_source)
        with mock.patch("ambassadors.mutations._ensure_source", side_effect=meet):
            return _fire_together("auto-clock-out")

    def test_two_runs_together_close_the_shift_once(self):
        answers = self._overlap()
        assert [a.get("skipped") for a in answers].count("locked") == 1
        assert self._clock_outs() == 1

    def test_without_the_lock_it_would_close_twice(self):
        with mock.patch("digest.cron_views.cron_advisory_lock", _no_lock):
            self._overlap()
        assert self._clock_outs() == 2

    def test_a_second_run_a_minute_later_adds_nothing(self):
        _fire("auto-clock-out")
        assert "none left clocked-in" in _fire("auto-clock-out")["log"]
        assert self._clock_outs() == 1


    def test_it_leaves_one_note_in_spark_and_sends_nothing(self, settings):
        settings.MOBILE_APP_ENABLED = False  # as live: the phone app is retired
        self._overlap()
        note = PushNotification.objects.get()
        assert (note.title, note.user.username) == ("We clocked you out", "double-ba")
        assert mail.outbox == []


class TestJobsThatCallAi(AmbassadorsGraphQLTestCase):
    """Tracking the cost of an AI call closes the job's database connection."""

    @pytest.fixture(autouse=True)
    def program(self, db, settings):
        settings.OPENAI_API_KEY = "test-key"
        settings.OPENAI_DAILY_SPEND_CAP_USD = 50.0
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Overlap Tenant")
        self.event_type = EventType.objects.create(
            name="Demo", slug="overlap-demo", tenant=self.tenant, created_by=self.sys
        )
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Demo", event_type=self.event_type, tenant=self.tenant, created_by=self.sys
        )
        self.when = timezone.now() - timedelta(days=2)
        event = Event.objects.create(
            name="Demo", tenant=self.tenant, address="1 Main St", date=self.when,
            event_type=self.event_type, created_by=self.sys, updated_by=self.sys,
            retailer=Retailer.objects.create(
                name="Store", tenant=self.tenant, created_by=self.sys
            ),
        )
        self.recap = recap_models.CustomRecap.objects.create(
            name="Demo", approved=True, submitted_at=self.when, event=event,
            tenant=self.tenant, custom_recap_template=self.template, created_by=self.sys,
        )

    def _receipts(self, count: int) -> dict[str, bytes]:
        photos: dict[str, bytes] = {}
        file_type = recap_models.FileType.objects.create(name="image", created_by=self.sys)
        category = recap_models.FileRecapCategory.objects.create(
            name="Expense Receipts", tenant=self.tenant, created_by=self.sys
        )
        for n in range(count):
            out = BytesIO()
            Image.new("RGB", (300, 400), (50 * n, 90, 120)).save(out, format="JPEG")
            photos[f"recap_files/receipt-{n}.jpg"] = out.getvalue()
            recap_models.CustomRecapFile.objects.create(
                name=f"receipt-{n}.jpg", url=f"recap_files/receipt-{n}.jpg",
                custom_recap=self.recap, file_type=file_type,
                file_recap_category=category, created_by=self.sys,
            )
        return photos

    def test_a_run_started_halfway_reads_no_receipt_again(self):
        photos = self._receipts(4)
        ai = _FakeAi(
            _ai_reply({
                "isReceipt": True, "totalLegible": True, "total": "38.11",
                "merchant": "Store", "storeNumber": "", "date": "", "lines": [],
            }),
            meanwhile=lambda: _fire("read-recap-receipts"),
            meanwhile_at=3,
        )
        with mock.patch("utils.ai_text._http_session", return_value=ai), mock.patch(
            "utils.gcs.download_blob_bytes", side_effect=lambda blob, **_: photos[blob]
        ):
            first = _fire("read-recap-receipts")
        assert ai.answers == [{"ok": True, "skipped": "locked"}]
        assert first["report"]["read"] == 4
        assert len(ai.asked) == len(set(ai.asked)) == 4, "one AI call per photo"
        readings = recap_models.ReceiptReading.objects.values_list("status", "attempts")
        assert list(readings) == [("read", 1)] * 4

    def test_a_run_started_halfway_writes_no_deck_again(self, monkeypatch):
        monkeypatch.setattr(builder, "INLINE_MAX_RECAPS", 0)  # leave them for the job
        for offset in (0, 1):
            start = self.when.date() - timedelta(days=5 + offset)
            builder.start_deck(self.tenant, start, timezone.now().date(), self.sys)
        assert set(ClientRecapDeck.objects.values_list("status", flat=True)) == {"building"}
        ai = _FakeAi(
            _ai_reply({
                "summary": "The program ran at one store.", "takeaways": [], "next_steps": [],
            }),
            meanwhile=lambda: _fire("build-recap-decks"),
            meanwhile_at=1,
        )
        with mock.patch("utils.ai_text._http_session", return_value=ai):
            first = _fire("build-recap-decks")
        assert ai.answers == [{"ok": True, "skipped": "locked"}]
        assert first["report"] == {"done": 2, "gave_up": 0, "skipped": 0, "failed": 0}
        assert len(ai.asked) == 2, "one AI call per deck"
        decks = ClientRecapDeck.objects.values_list("status", "build_attempts")
        assert list(decks) == [("draft", 1)] * 2


class TestReconcileTrackerRows(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def missing_row(self, db):
        from events.models import Request, RequestType
        from utils import sheets_mirror

        tenant = self.create_tenant(name="Tracker Tenant")
        user = self.get_system_user()
        request = Request.objects.create(
            name="Missing from the sheet",
            date=timezone.now() + timedelta(days=3),
            address="1 Main St",
            tenant=tenant,
            request_type=RequestType.objects.create(
                name="Demo", tenant=tenant, created_by=user
            ),
            created_by=user,
        )
        # Linked afterwards, so saving the request did not already mirror it.
        tenant.linked_sheet_url = "https://docs.google.com/spreadsheets/d/sheet123/edit"
        tenant.save(update_fields=["linked_sheet_url"])
        self.uuid = str(request.uuid)
        self.rows: list[str] = []
        self.before_write = lambda: None

        def keyed(*_args):
            return {uuid: n for n, uuid in enumerate(self.rows, start=2)}

        def upsert(_svc, _sheet_id, _tab, req):
            # Like the real one: look for the row, then add it.
            found = str(req.uuid) in self.rows
            self.before_write()
            if not found:
                self.rows.append(str(req.uuid))
            return True

        service = mock.MagicMock()
        service.spreadsheets().values().get().execute.return_value = {"values": []}
        row = ["", "", "12/25/2026", "", "9:00 AM", "1:00 PM", "1 Main St", "", ""]
        with (
            mock.patch.object(sheets_mirror, "_service", return_value=service),
            mock.patch.object(
                sheets_mirror, "_tenant_layout", return_value=sheets_mirror.LD_RETAIL_LAYOUT
            ),
            mock.patch.object(sheets_mirror, "_ld_existing_rows", side_effect=keyed),
            mock.patch.object(sheets_mirror, "_ld_retail_row", return_value=row),
            mock.patch.object(sheets_mirror, "_ld_upsert_request_row", side_effect=upsert),
        ):
            yield

    def _overlap(self):
        self.before_write = _meet_before(lambda: None)
        return _fire_together("reconcile-tracker-rows")

    def test_two_runs_together_add_the_row_once(self):
        answers = self._overlap()
        assert [a.get("skipped") for a in answers].count("locked") == 1
        assert self.rows == [self.uuid]

    def test_without_the_lock_it_would_add_it_twice(self):
        with mock.patch("digest.cron_views.cron_advisory_lock", _no_lock):
            self._overlap()
        assert self.rows == [self.uuid, self.uuid]

    def test_a_second_run_a_minute_later_adds_nothing(self):
        assert _fire("reconcile-tracker-rows")["report"]["written"] == 1
        assert _fire("reconcile-tracker-rows")["report"]["missing"] == 0
        assert self.rows == [self.uuid]


class TestClockLinksSync:
    @pytest.fixture(autouse=True)
    def unsynced_session(self, db):
        book = FakeSheets()
        book.add_spreadsheet("sheet123", ["Sheet1"])
        self.book = book
        ClockSession.objects.create(
            link=ClockLink.objects.create(label="Street team", sheet_id="sheet123"),
            first_name="Dana",
            last_name="Reyes",
            email="dana@example.com",
            market="Phoenix",
            address="1 Main St",
            clock_in_at=timezone.now(),
        )
        with mock.patch("timeclock.sheets._service", return_value=book):
            yield

    def _rows(self):
        return len(self.book.grid("sheet123", sheets.TAB)) - 1

    def test_two_runs_together_write_one_row(self):
        with mock.patch("timeclock.sheets.sync_dirty", side_effect=_meet_before(sheets.sync_dirty)):
            answers = _fire_together("clock-links-sync")
        assert [a.get("skipped") for a in answers].count("locked") == 1
        assert self._rows() == 1

    def test_a_row_that_was_not_written_is_a_failed_run(self):
        url = _catalogue()["clock-links-sync"].build_uri("")
        with mock.patch("timeclock.sheets._write", side_effect=OSError("down")):
            answer = Client().post(url, headers={"X-Cron-Secret": "key"})
        assert answer.status_code == 500 and "failed=1" in answer.json()["log"]
        assert "synced=1" in _fire("clock-links-sync")["log"]

    def test_a_second_run_a_minute_later_has_nothing_to_do(self):
        assert "synced=1" in _fire("clock-links-sync")["log"]
        assert "synced=0 failed=0 attempted=0" in _fire("clock-links-sync")["log"]
        assert self._rows() == 1


    def test_the_switch_to_the_ten_minute_job_misses_and_repeats_nothing(self):
        """While both are on, they start in the same minute. Whichever comes
        second leaves the clock links to the other, and still does its own work."""
        with _another_run_of("clock-links"):
            tick = _fire("shift-ops-tick")
        assert tick["failed"] == []
        assert sheets.TAB not in self.book.tabs["sheet123"], "nothing written yet"
        _fire("shift-ops-tick")
        assert self._rows() == 1
        assert "synced=0" in _fire("clock-links-sync")["log"]
        assert self._rows() == 1


class TestPosFeedDrops(AmbassadorsGraphQLTestCase):
    def test_a_second_run_a_minute_later_takes_no_drop_again(self):
        tenant = self.create_tenant(name="Feed Tenant")
        config = PosFeedConfig.objects.create(tenant=tenant)
        PosFeedDrop.objects.create(tenant=tenant, feed_config=config)
        assert "pending=1" in _fire("process-pos-feed-drops")["log"]
        assert "pending=0" in _fire("process-pos-feed-drops")["log"]
