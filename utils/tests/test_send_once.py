"""One scheduled message, once: what is written down, and what is taken back."""

from datetime import date, datetime, timedelta, timezone
import threading
from typing import Any
from unittest import mock

from django.db import connection
from django.test import override_settings
import pytest
import requests
from resend.exceptions import ResendError

from tenants.tests.base import BaseGraphQLTestCase
from utils import send_once as once
from utils.abuse.models import AuditLogEntry
from utils.mailer import Envelope, Mailer, _send_with_retry, may_have_gone_out, same_message
from utils.tests.db_drop import end_this_connection
from utils.tests.mail_service import mail_service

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


def _claimed(*keys: str) -> list[AuditLogEntry]:
    entries = [once.claim(KIND, key) for key in keys]
    claimed = [entry for entry in entries if entry is not None]
    assert len(claimed) == len(keys)
    return claimed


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


def _at(minutes: float):
    """The clock, this long after noon."""
    noon = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    return mock.patch(
        "utils.send_once.timezone.now", return_value=noon + timedelta(minutes=minutes)
    )


def test_the_tries_of_a_refused_message_are_spread_over_two_hours():
    """A job every ten minutes, and a mail service that is down all afternoon."""
    tried = []
    for minute in range(0, 400, 10):
        with _at(minute):
            entry = once.claim(KIND, "k", waits=once.RETRY_WAITS)
            if entry is not None:
                assert once.already_sent(KIND, "k")
                tried.append(minute)
                assert once.tries_used(entry) == len(tried)
                assert once.is_last_try(entry, once.RETRY_WAITS) is (minute == 120)
                once.release(entry, "Refused.")
            assert once.will_be_tried_again(KIND, "k", once.RETRY_WAITS) is (minute < 120)
    assert tried == [0, 10, 30, 60, 120]
    # Without waits the next run may always try.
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


class _Report(Mailer):
    """An email that says when it was written, as many of ours do."""

    def __init__(self, text="Report", to="c@shopper-test.co"):
        self.text, self.to = text, to

    def envelope(self) -> Envelope:
        return Envelope(subject="Report", html=self.text, to_emails=[self.to])


@pytest.mark.parametrize("second_text", ["Report", "Report, one minute later"])
@pytest.mark.parametrize("took_it", [True, False])
def test_an_email_without_an_answer_is_sent_again_but_arrives_once(took_it, second_text):
    with mail_service() as mail:
        mail.down, mail.takes_it = True, took_it
        with pytest.raises(ResendError) as caught:
            once.send_once(KIND, "k", _Report().send_now)
        assert may_have_gone_out(caught.value)
        assert not once.already_sent(KIND, "k")
        assert "may have gone out" in AuditLogEntry.objects.get(kind=KIND).detail
        assert len(mail.inbox) == took_it

        mail.down = False
        assert once.send_once(KIND, "k", _Report(second_text).send_now) == once.SENT
        assert len(mail.inbox) == 1
        assert len(set(mail.asked)) == 1
        assert once.send_once(KIND, "k", _Report().send_now) == once.ALREADY_SENT


def test_staff_hear_that_an_earlier_try_was_taken(caplog):
    """Our words changed, so the mail service says no instead of yes."""
    with mail_service() as mail:
        mail.down = mail.takes_it = True
        with pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report("one").send_now)
        mail.down = False
        once.send_once(KIND, "k", _Report("two").send_now)
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "Check in Resend" in record.getMessage()
    assert f"{KIND} k, brand None" in record.getMessage()
    assert "shopper-test" not in record.getMessage()


def test_a_refused_email_is_a_new_one_the_next_time():
    """The mail service could keep its "no" under the old key."""
    with mail_service() as mail:
        mail.refuses = True
        with pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report().send_now)
        mail.refuses = False
        assert once.send_once(KIND, "k", _Report().send_now) == once.SENT
        assert len(set(mail.asked)) == 2


def test_an_email_that_was_unsure_and_then_refused_stays_the_same_one():
    with mail_service() as mail:
        mail.down = mail.takes_it = True
        with pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report().send_now)
        mail.down, mail.refuses = False, True
        with pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report().send_now)
        mail.refuses = False
        assert once.send_once(KIND, "k", _Report().send_now) == once.SENT
        assert len(mail.inbox) == 1


@pytest.mark.parametrize("reminder", [False, True])
def test_after_a_day_an_unsure_message_ends_with_an_error(caplog, reminder):
    """The mail service forgets the key, so a second copy could arrive."""
    with mail_service() as mail:
        mail.down = True
        with _at(0), pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report().send_now)
        mail.down = False
        caplog.clear()
        with _at(24 * 60):
            entry = once.claim(KIND, "k", repeat_after_a_day=reminder)
    assert (entry is not None) is reminder
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert ["Nobody knows" in e for e in errors] == ([] if reminder else [True])
    # Said once, and never sent again.
    if not reminder:
        with _at(24 * 60 + 10):
            assert once.claim(KIND, "k") is None
        assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1


def test_a_report_that_was_given_up_on_keeps_failing_and_names_the_brand():
    """Otherwise a second start of the job answers "all fine" without sending."""
    brand = BaseGraphQLTestCase().create_tenant(name="Sample Brand")
    with mail_service() as mail:
        mail.down = True
        with _at(0), pytest.raises(ResendError):
            once.send_once(KIND, "k", _Report().send_now, tenant_id=brand.pk)
        mail.down = False
        for minutes in (0, 1, 600):
            with _at(24 * 60 + minutes), pytest.raises(once.NobodyKnows, match="Sample Brand"):
                once.send_once(KIND, "k", _Report().send_now, tenant_id=brand.pk)
            assert not once.already_sent(KIND, "k", tenant_id=brand.pk)
        assert mail.inbox == []
        # A person can still ask for it, and then it is done.
        send = _Report().send_now
        assert once.send_once(KIND, "k", send, tenant_id=brand.pk, again=True) == once.SENT
        assert once.send_once(KIND, "k", send, tenant_id=brand.pk) == once.ALREADY_SENT


def _reminder(text: str) -> None:
    with once.until_answered(KIND, "1"):
        _Report(text).send_now()


def test_a_reminder_with_the_same_words_arrives_once_and_with_other_words_again():
    with mail_service() as mail:
        mail.down = mail.takes_it = True
        for text in ("at 10", "at 10", "at 8"):
            with pytest.raises(ResendError):
                _reminder(text)
        mail.down = False
        _reminder("at 8")
        assert [m["html"] for m in mail.inbox] == ["at 10", "at 8"]
        # Moved back: whoever reads "at 8" last has to hear.
        _reminder("at 10")
        _reminder("at 10")
        assert [m["html"] for m in mail.inbox][2:] == ["at 10", "at 10"]
    # Nothing is open any more, and nobody's address was kept.
    [entry] = AuditLogEntry.objects.filter(kind=KIND)
    assert entry.success and entry.params["keys"] == {}


def test_a_clear_no_leaves_the_earlier_try_open():
    with mail_service() as mail:
        mail.down = mail.takes_it = True
        with pytest.raises(ResendError):
            _reminder("at 10")
        mail.down, mail.refuses = False, True
        with pytest.raises(ResendError):
            _reminder("at 8")
        mail.refuses = False
        with once.until_answered(KIND, "1"):
            pass  # a practice run
        _reminder("at 10")
        assert len(mail.inbox) == 1


def test_one_email_about_other_people_is_another_email():
    with mail_service() as mail:
        mail.down = mail.takes_it = True
        entries = _claimed("a", "b")
        with pytest.raises(ResendError):
            once.send_claimed(entries, _Report("a and b").send_now)
        mail.down = False
        # The same two again: the same email.
        entries = _claimed("a", "b")
        assert once.send_claimed(entries, _Report("a and b").send_now) == once.SENT
        assert len(mail.inbox) == 1

        mail.down = mail.takes_it = True
        with pytest.raises(ResendError):
            once.send_claimed(_claimed("c"), _Report("c").send_now)
        mail.down = False
        entries = _claimed("c", "d")
        assert once.send_claimed(entries, _Report("c and d").send_now) == once.SENT
        assert [m["html"] for m in mail.inbox] == ["a and b", "c", "c and d"]


def test_two_emails_about_one_message_and_an_alert_are_all_sent():
    from utils.error_monitor import _email_staff

    with mail_service() as mail, override_settings(
        BACKEND_ERROR_ALERT_EMAILS=["ops@shopper-test.co"]
    ):
        with same_message("k"):
            _Report("x", to="one@shopper-test.co").send_now()
            _Report("y", to="two@shopper-test.co").send_now()
            _email_staff("Error", "first")
            _email_staff("Error", "second")
        # Outside of it, every email is its own.
        _Report("x", to="one@shopper-test.co").send_now()
    assert len(mail.inbox) == 5


def test_the_same_key_still_being_handled_is_not_an_answer():
    busy = ResendError(
        code=409, error_type="concurrent_idempotent_requests",
        message="Same key in progress.", suggested_action="",
    )
    with (
        mock.patch("utils.mailer.resend.Emails.send", side_effect=busy),
        pytest.raises(ResendError) as caught,
        same_message("k"),
    ):
        _send_with_retry({"to": ["c@d.co"]})
    assert may_have_gone_out(caught.value)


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
