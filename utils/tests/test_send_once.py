"""One scheduled message, once: what is written down, and what is taken back."""

from datetime import date, datetime, timezone
import threading
from typing import Any
from unittest import mock

from django.db import connection
import pytest
import requests
from resend.exceptions import ResendError

from utils import send_once as once
from utils.abuse.models import AuditLogEntry
from utils.mailer import _send_with_retry, may_have_gone_out
from utils.tests.db_drop import end_this_connection

pytestmark = pytest.mark.django_db

KIND = "test_message"


def _no_answer(cause: Exception) -> Exception:
    """The error Resend's own library raises when a request gets no answer."""
    with mock.patch("requests.request", side_effect=cause), mock.patch("time.sleep"):
        try:
            _send_with_retry({"from": "a@b.co", "to": ["c@d.co"], "subject": "s", "html": "h"})
        except Exception as exc:  # noqa: BLE001
            return exc
    raise AssertionError("the send should have failed")


def _refused() -> requests.ConnectionError:
    try:
        requests.get("http://127.0.0.1:9", timeout=2)
    except requests.ConnectionError as exc:
        return exc
    raise AssertionError("nothing should listen there")


def test_a_message_goes_out_once():
    send = mock.Mock(return_value=True)
    assert once.send_once(KIND, "2026-12", send, tenant_id=5) == once.SENT
    assert once.send_once(KIND, "2026-12", send, tenant_id=5) == once.ALREADY_SENT
    assert send.call_count == 1
    # Another month, or another brand, is another message.
    assert once.send_once(KIND, "2027-01", send, tenant_id=5) == once.SENT
    assert once.send_once(KIND, "2026-12", send, tenant_id=6) == once.SENT


def test_the_message_is_written_down_before_it_is_sent():
    seen = []

    def send():
        seen.append(once.already_sent(KIND, "k"))
        return True

    once.send_once(KIND, "k", send)
    assert seen == [True]


def test_a_refused_message_is_sent_by_the_next_run():
    with pytest.raises(once.NotAccepted):
        once.send_once(KIND, "k", lambda: False)
    assert not once.already_sent(KIND, "k")
    assert once.send_once(KIND, "k", lambda: True) == once.SENT


def test_a_message_refused_again_and_again_keeps_one_record():
    for tries in (1, 2, 3):
        entry = once.claim(KIND, "k", tries=3)
        assert entry is not None
        assert once.already_sent(KIND, "k")
        assert once.tries_used(entry) == tries
        once.release(entry, "Refused.")
    assert once.claim(KIND, "k", tries=3) is None
    # Without a limit the next run may always try.
    assert once.claim(KIND, "k") is not None
    assert AuditLogEntry.objects.filter(kind=KIND).count() == 1


def test_another_copy_on_request_has_its_own_record():
    once.send_once(KIND, "k", lambda: True)
    assert once.send_once(KIND, "k", lambda: True, again=True) == once.SENT
    assert AuditLogEntry.objects.filter(kind=KIND).count() == 2
    assert once.send_once(KIND, "k", lambda: True) == once.ALREADY_SENT


def test_an_error_before_the_message_left_is_sent_by_the_next_run():
    with pytest.raises(ValueError):
        once.send_once(KIND, "k", mock.Mock(side_effect=ValueError("bad template")))
    assert not once.already_sent(KIND, "k")


def test_nobody_to_send_to_is_not_written_down_as_sent():
    assert once.send_once(KIND, "k", lambda: None) == once.NOBODY
    assert not once.already_sent(KIND, "k")


def test_no_answer_after_sending_is_never_sent_again():
    lost = _no_answer(requests.ReadTimeout("Read timed out."))
    assert may_have_gone_out(lost)
    with pytest.raises(ResendError):
        once.send_once(KIND, "k", mock.Mock(side_effect=lost))
    again = mock.Mock(return_value=True)
    assert once.send_once(KIND, "k", again) == once.ALREADY_SENT
    again.assert_not_called()
    assert "may have gone out" in AuditLogEntry.objects.get(kind=KIND).detail


@pytest.mark.parametrize("cause", [requests.ConnectTimeout("no route"), None])
def test_a_mail_service_that_was_never_reached_is_tried_again(cause):
    error = _no_answer(cause or _refused())
    assert not may_have_gone_out(error)
    with pytest.raises(ResendError):
        once.send_once(KIND, "k", mock.Mock(side_effect=error))
    assert not once.already_sent(KIND, "k")


def _http(status, body, content_type="application/json"):
    return mock.Mock(
        status_code=status, content=body.encode(), headers={"Content-Type": content_type}
    )


def _send(*answers) -> tuple[Any, Any]:
    """Send one email to a mail service that gives these answers."""
    with mock.patch("requests.request", side_effect=answers) as request, mock.patch("time.sleep"):
        try:
            return _send_with_retry({"to": ["c@d.co"]}), request
        except ResendError as exc:
            return exc, request


@pytest.mark.parametrize(
    "answer",
    [
        _http(504, "<html>Gateway Timeout</html>", "text/html"),
        _http(500, '{"statusCode": 500, "name": "application_error", "message": "x"}'),
        _http(502, '{"message": "Internal server error"}'),
    ],
)
def test_a_server_error_does_not_say_whether_the_email_was_taken(answer):
    error, request = _send(answer, answer, answer)
    assert may_have_gone_out(error)
    # Each try carries the same key, so the mail service sends one email at most.
    assert len({c.kwargs["headers"]["Idempotency-Key"] for c in request.call_args_list}) == 1

    result, request = _send(answer, _http(200, '{"id": "re_1"}'))
    assert result == {"id": "re_1"}


def test_an_answer_nobody_can_read_may_have_gone_out():
    error, _ = _send(_http(200, "<html>ok</html>", "text/html"))
    assert may_have_gone_out(error)


@pytest.mark.parametrize(
    "answer",
    [
        _http(422, '{"statusCode": 422, "name": "validation_error", "message": "x"}'),
        _http(429, '{"statusCode": 429, "name": "rate_limit_exceeded", "message": "x"}'),
        _http(403, "<html>Blocked</html>", "text/html"),
    ],
)
def test_a_refusal_is_a_refusal(answer):
    error, _ = _send(answer, answer, answer)
    assert not may_have_gone_out(error)


def test_one_try_without_an_answer_counts_whatever_the_last_try_says():
    rejected = ResendError(
        code=409, error_type="concurrent_idempotent_requests",
        message="Same key in progress.", suggested_action="",
    )
    lost = ResendError(
        code=500, error_type="HttpClientError", message="Read timed out.", suggested_action="",
    )
    with (
        mock.patch("utils.mailer.resend.Emails.send", side_effect=[lost, rejected]),
        mock.patch("time.sleep"),
        pytest.raises(ResendError) as caught,
    ):
        _send_with_retry({})
    assert caught.value is rejected
    assert may_have_gone_out(caught.value)


def test_days_and_weeks_are_counted_where_we_work():
    # 2:30 AM UTC on a Monday is still Sunday evening in California.
    late_sunday = datetime(2026, 12, 21, 2, 30, tzinfo=timezone.utc)
    assert once.ops_day(late_sunday) == date(2026, 12, 20)
    assert once.ops_week(late_sunday) == date(2026, 12, 14)
    assert once.ops_week(datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc)) == date(2026, 12, 21)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("answer", [False, ValueError("bad template"), None])
def test_a_refused_message_is_not_lost_when_the_database_drops(answer):
    def send():
        end_this_connection()
        if isinstance(answer, Exception):
            raise answer
        return answer

    try:
        once.send_once(KIND, "k", send)
    except (once.NotAccepted, ValueError):
        pass
    assert once.send_once(KIND, "k", lambda: True) == once.SENT


@pytest.mark.django_db(transaction=True)
def test_runs_at_the_same_moment_send_one_message():
    sent = []
    ready = threading.Barrier(4)

    def run():
        try:
            ready.wait(timeout=20)
            once.send_once(KIND, "k", lambda: sent.append(1) or True)
        finally:
            connection.close()

    runs = [threading.Thread(target=run) for _ in range(4)]
    for thread in runs:
        thread.start()
    for thread in runs:
        thread.join(timeout=30)
    assert sent == [1]
