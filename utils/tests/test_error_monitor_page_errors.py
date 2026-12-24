"""Errors on the event loop, where the database cannot be used: a thread of its
own saves them and emails staff."""
import asyncio
import json
import logging
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import strawberry
from asgiref.sync import sync_to_async
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied
from django.db import OperationalError, connection, transaction
from django.db.models import F, UUIDField
from django.test import RequestFactory
from django.utils import timezone
from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError

from digest.models import BackendErrorEvent
from utils import error_monitor
from utils.error_monitor import report_backend_error
from utils.graphql.monitored_schema import MonitoredJwtSchema
from utils.outbound import suppress_outbound

SIGNATURE = "RuntimeError:spark.graphql:process_errors:broken"


@strawberry.type
class Query:
    @strawberry.field
    async def broken(self, words: str = "kaput") -> str:
        raise RuntimeError(words)

    @strawberry.field
    async def also_broken(self) -> str:
        raise RuntimeError("kaput")

    @strawberry.field
    async def refused(self, how: str, typed: str = "Pat Smith, 12 Elm St") -> str:
        if how == "partner":
            raise PermissionError("Outside providers cannot view this.")
        if how == "client":
            raise PermissionDenied("Only staff can view this.")
        if how == "tenant":
            raise ValueError("Not allowed for this tenant.")
        if how == "file":
            raise PermissionError(13, "Permission denied", "/code/report.pdf")
        if how in ("nul", "half"):
            text = "a\x00" if how == "nul" else "a\ud800"
            await sync_to_async(BackendErrorEvent.objects.filter(signature=text).exists)()
        if how == "month":
            date.fromisoformat("9999-99-01")
        if how == "ours":
            raise ValueError("Invalid tenant id.")
        if how == "filter":
            BackendErrorEvent.objects.filter(pk=typed)
        if how == "library":
            json.loads("")
        if how == "uuid":
            UUIDField().to_python(typed)
        return str(int(typed))


schema = MonitoredJwtSchema(query=Query)


def page() -> SimpleNamespace:
    request = RequestFactory().post("/")
    setattr(request, USER_OR_ERROR_KEY, UserOrError(user=AnonymousUser()))
    return SimpleNamespace(request=request, response=None)


def finish() -> None:
    """Wait until the thread has nothing left to save."""
    end = time.monotonic() + 20
    while error_monitor._waiting.unfinished_tasks:
        assert time.monotonic() < end, "the thread did not finish"
        time.sleep(0.01)


def ask(query: str) -> None:
    """Run a page request on an event loop, then let the thread finish."""

    async def request():
        return await schema.execute(query, context_value=page())

    result = asyncio.run(request())
    assert result.errors
    finish()


def log_on_the_loop(name: str, function: str = "resolver") -> None:
    async def request():
        logger = logging.getLogger("spark.test.pages")
        logger.handle(
            logger.makeRecord(
                logger.name, logging.ERROR, __file__, 1, "%s failed", (name,), None, function
            )
        )

    logger = logging.getLogger("spark.test.pages")
    handler = error_monitor.ErrorEventLogHandler()
    logger.addHandler(handler)
    logger.propagate = False
    try:
        asyncio.run(request())
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    finish()


def crash(n: int) -> dict:
    return {
        "signature": f"X:{n}",
        "message": "m",
        "location": "",
        "tb": "",
        "notice_every": None,
        "email": True,
    }


@pytest.fixture
def alerts(settings):
    settings.BACKEND_ERRORS_SAVED_LATER = True
    settings.BACKEND_ERROR_ALERTS_ENABLED = True
    with patch("utils.error_monitor._send_alert") as send:
        yield send
        finish()


def test_the_count_of_recent_alerts_compiles():
    sql, _ = error_monitor._alerts_since(timezone.now()).query.get_compiler("default").as_sql()
    assert "last_alerted_at" in sql


@pytest.mark.django_db(transaction=True)
class TestPageErrors:
    def test_an_error_in_a_page_request_is_saved_and_emailed(self, alerts):
        ask("{ broken }")
        row = BackendErrorEvent.objects.get()
        assert (row.signature, row.count) == (SIGNATURE, 1)
        assert "kaput" in row.message and "Traceback" in row.traceback
        alerts.assert_called_once()

    def test_each_field_counts_as_its_own_fault_whatever_the_page_calls_it(self, alerts):
        ask("{ broken }")
        ask("{ a1: broken }")
        ask("{ a2: broken }")
        ask("{ alsoBroken }")
        counts = dict(BackendErrorEvent.objects.values_list("signature", "count"))
        assert counts == {SIGNATURE: 3, f"{SIGNATURE[:-6]}alsoBroken": 1}
        assert alerts.call_count == 2

    def test_the_same_fault_is_emailed_once_a_day(self, alerts):
        ask("{ broken }")
        rows = BackendErrorEvent.objects.filter(signature=SIGNATURE)
        rows.update(last_alerted_at=F("last_alerted_at") - timedelta(hours=22))
        ask("{ broken }")
        assert alerts.call_count == 1
        rows.update(last_alerted_at=F("last_alerted_at") - timedelta(hours=2))
        ask("{ broken }")
        assert alerts.call_count == 2

    def test_many_faults_at_once_send_a_few_emails(self, alerts):
        for n in range(8):
            log_on_the_loop("report", f"resolver_{n}")
        assert BackendErrorEvent.objects.count() == 8
        assert alerts.call_count == error_monitor.PAGE_ALERTS_AN_HOUR
        # The ones that were left out are emailed when they happen again later.
        BackendErrorEvent.objects.update(last_alerted_at=F("last_alerted_at") - timedelta(hours=2))
        log_on_the_loop("report", "resolver_7")
        assert alerts.call_count == error_monitor.PAGE_ALERTS_AN_HOUR + 1

    def test_private_details_are_left_out(self, alerts):
        ask('{ broken(words: "no such person: pat@example.com, password=hunter22x") }')
        row = BackendErrorEvent.objects.get()
        for text in (row.message, row.traceback):
            assert "no such person" in text
            assert "pat@example.com" not in text and "hunter22x" not in text

    def test_an_email_that_was_refused_is_sent_an_hour_later(self, alerts):
        alerts.return_value = False
        ask("{ broken }")
        ask("{ broken }")
        assert alerts.call_count == 1
        BackendErrorEvent.objects.update(last_alerted_at=F("last_alerted_at") - timedelta(hours=1))
        alerts.return_value = None
        ask("{ broken }")
        assert alerts.call_count == 2

    def test_a_character_the_database_refuses_is_left_out(self, alerts):
        # Not through a page: parallel test runs cannot pass on a log with half a character.
        log_on_the_loop("one\x00two \ud800 three")
        assert BackendErrorEvent.objects.get().message == "onetwo ? three failed"

    @pytest.mark.parametrize("how", ["partner", "client", "tenant"])
    def test_a_refusal_is_not_an_error(self, alerts, how):
        ask(f'{{ refused(how: "{how}") }}')
        assert not BackendErrorEvent.objects.exists()

    @pytest.mark.parametrize(
        "how,kind",
        [
            ("ours", "ValueError"),
            ("filter", "ValueError"),
            ("uuid", "ValidationError"),
            ("number", "ValueError"),
            ("nul", "DataError"),
            ("half", "UnicodeEncodeError"),
            ("month", "ValueError"),
        ],
    )
    def test_a_wrong_value_is_listed_without_an_email(self, alerts, how, kind):
        ask(f'{{ refused(how: "{how}") }}')
        row = BackendErrorEvent.objects.get()
        assert row.signature == f"{kind}:spark.graphql:process_errors:refused"
        assert "Pat Smith" not in row.message + row.traceback
        alerts.assert_not_called()

    @pytest.mark.parametrize("query", ["{ broken(", '{ broken(words: "\\ud800") }', "{ nothing }"])
    def test_a_query_that_cannot_be_read_is_not_a_fault(self, alerts, query):
        ask(query)
        alerts.assert_not_called()

    @pytest.mark.parametrize("how", ["file", "library"])
    def test_a_fault_of_the_same_kind_is_emailed(self, alerts, how):
        ask(f'{{ refused(how: "{how}") }}')
        alerts.assert_called_once()

    def test_the_last_email_of_the_hour_says_so(self, settings):
        settings.BACKEND_ERRORS_SAVED_LATER = settings.BACKEND_ERROR_ALERTS_ENABLED = True
        with patch("utils.error_monitor._email_staff") as send:
            for n in range(error_monitor.PAGE_ALERTS_AN_HOUR + 1):
                log_on_the_loop("report", f"resolver_{n}")
        said = ["no more of these" in call.args[1] for call in send.call_args_list]
        assert said == [False] * (error_monitor.PAGE_ALERTS_AN_HOUR - 1) + [True]

    def test_no_email_while_messages_are_held_back(self, alerts):
        with suppress_outbound():
            ask("{ broken }")
        assert BackendErrorEvent.objects.get().last_alerted_at is None
        alerts.assert_not_called()

    def test_nothing_waits_when_it_is_off(self, alerts, settings, caplog):
        settings.BACKEND_ERRORS_SAVED_LATER = False
        ask("{ broken }")
        assert not BackendErrorEvent.objects.exists()
        assert "reporting failed" not in caplog.text


@pytest.mark.django_db(transaction=True)
class TestThreads:
    def test_an_error_outlives_the_transaction_it_happened_in(self, alerts):
        with pytest.raises(ZeroDivisionError), transaction.atomic():
            report_backend_error(signature="X:y", message="m")
            finish()
            1 / 0  # noqa: B018
        assert BackendErrorEvent.objects.get().count == 1
        alerts.assert_called_once()

    def test_a_slow_email_does_not_hold_up_other_errors(self, alerts):
        """The email of one thread's error, while a page logs another one."""
        sending, done = threading.Event(), threading.Event()

        def slow(row, more):
            if "slow" in row.signature:
                sending.set()
                assert done.wait(20)

        alerts.side_effect = slow
        logger = logging.getLogger("spark.test.pages")
        handler = error_monitor.ErrorEventLogHandler()
        logger.addHandler(handler)

        def other_thread():
            try:
                logger.error("mine", extra={"graphql_field": "slow"})
            finally:
                connection.close()

        thread = threading.Thread(target=other_thread)
        try:
            thread.start()
            assert sending.wait(20)

            async def request():
                logger.error("a page")

            started = time.monotonic()
            asyncio.run(request())
            assert time.monotonic() - started < 5
        finally:
            done.set()
            thread.join(20)
            logger.removeHandler(handler)
        finish()


@pytest.mark.django_db(transaction=True)
class TestDatabaseAway:
    @pytest.fixture(autouse=True)
    def quick(self, monkeypatch):
        monkeypatch.setattr(error_monitor, "_TRY_AGAIN_AFTER", (0, 0))

    @pytest.mark.parametrize("on_the_loop", [True, False])
    def test_an_error_is_saved_once_the_database_is_back(self, alerts, on_the_loop):
        real, tries = BackendErrorEvent.objects.get_or_create, []

        def away_once(**values):
            tries.append(values)
            if len(tries) == 1:
                raise OperationalError("remaining connection slots are reserved")
            return real(**values)

        with patch.object(BackendErrorEvent.objects, "get_or_create", side_effect=away_once):
            if on_the_loop:
                ask("{ broken }")
            else:
                report_backend_error(signature="X:y", message="m")
                finish()
        assert len(tries) == 2
        assert BackendErrorEvent.objects.get().count == 1
        alerts.assert_called_once()

    def test_a_connection_lost_after_the_count_does_not_count_twice(self, alerts):
        ask("{ broken }")
        real, tries = BackendErrorEvent.refresh_from_db, []

        def lost_once(row, *args, **kwargs):
            tries.append(row)
            if len(tries) == 1:
                raise OperationalError("server closed the connection unexpectedly")
            return real(row, *args, **kwargs)

        with patch.object(BackendErrorEvent, "refresh_from_db", lost_once):
            ask("{ broken }")
        assert len(tries) == 2
        assert BackendErrorEvent.objects.get().count == 2

    def test_after_an_outage_staff_get_a_few_emails(self, alerts):
        away = OperationalError("remaining connection slots are reserved")
        with patch.object(BackendErrorEvent.objects, "get_or_create", side_effect=away):
            for n in range(8):
                assert not error_monitor._save(crash(n))
        for n in range(8):
            error_monitor._save_later(crash(n))
        finish()
        assert BackendErrorEvent.objects.count() == 8
        assert alerts.call_count == error_monitor.PAGE_ALERTS_AN_HOUR

    def test_it_gives_up_when_the_database_stays_away(self, alerts, caplog):
        away = OperationalError("remaining connection slots are reserved")
        with patch.object(BackendErrorEvent.objects, "get_or_create", side_effect=away) as save:
            ask("{ broken }")
        assert save.call_count == 3
        assert "reporting failed" in caplog.text
        ask("{ broken }")
        assert BackendErrorEvent.objects.get().count == 1

    def test_a_storm_does_not_hold_up_the_page(self, alerts, monkeypatch, caplog):
        full = error_monitor.queue.Queue(maxsize=1)
        full.put_nowait({})

        async def request():
            return await schema.execute("{ broken }", context_value=page())

        with monkeypatch.context() as patched:
            patched.setattr(error_monitor, "_waiting", full)
            started = time.monotonic()
            assert asyncio.run(request()).errors
        assert time.monotonic() - started < 5
        assert "one left out" in caplog.text
