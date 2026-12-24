"""Errors on the event loop, where the database cannot be used: a thread of its
own saves them and emails staff."""
import asyncio
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import strawberry
from django.contrib.auth.models import AnonymousUser
from django.db import OperationalError
from django.db.models import F
from django.test import RequestFactory
from django.utils import timezone
from gqlauth.core.middlewares import USER_OR_ERROR_KEY, UserOrError

from digest.models import BackendErrorEvent
from utils import error_monitor
from utils.error_monitor import report_backend_error
from utils.graphql.monitored_schema import MonitoredJwtSchema
from utils.outbound import suppress_outbound

SIGNATURE = "ValueError:spark.graphql:process_errors:broken"


@strawberry.type
class Query:
    @strawberry.field
    async def broken(self, words: str = "kaput") -> str:
        raise ValueError(words)

    @strawberry.field
    async def also_broken(self) -> str:
        raise ValueError("kaput")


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
