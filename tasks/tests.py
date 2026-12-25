"""A retried recap-approved task must not re-run the PDF render."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.db import OperationalError
from django.test import RequestFactory, override_settings

from recaps import models
from tasks.views import (
    RECAP_EMAIL_WAITS,
    checkin_recap_finalize_view,
    recap_approved_notify_view,
    try_recap_email_later,
)
from utils.mailer import SAME_MESSAGE_FOR

SECRET = "tasks-test-secret"


def _call(retry_count: str | None, *, html_only: bool = False, tries: int = 0, told=None):
    headers = {"HTTP_X_TASKS_SECRET": SECRET}
    if retry_count is not None:
        headers["HTTP_X_CLOUDTASKS_TASKRETRYCOUNT"] = retry_count
    request = RequestFactory().post(
        "/api/tasks/recap-approved-notify",
        data=json.dumps(
            {"recap_id": 1443, "recap_kind": "custom", "html_only": html_only, "tries": tries}
        ),
        content_type="application/json",
        **headers,
    )
    recap = SimpleNamespace(id=1443, approved=True, client_notified_at=told)
    manager = MagicMock()
    manager.select_related.return_value.get.return_value = recap
    ensure_pdf = AsyncMock()
    notify = AsyncMock()
    with override_settings(CLOUD_TASKS_SECRET=SECRET), patch.object(
        models.CustomRecap, "objects", manager
    ), patch("recaps.mutations._ensure_recap_pdf_for_notify", ensure_pdf), patch(
        "recaps.mutations._notify_recap_approved_to_rmm_or_clients", notify
    ):
        response = async_to_sync(recap_approved_notify_view)(request)
    return response, ensure_pdf, notify


@pytest.mark.parametrize("retry_count", [None, "0"])
def test_first_attempt_renders_pdf(retry_count):
    response, ensure_pdf, notify = _call(retry_count)

    assert response.status_code == 200
    ensure_pdf.assert_awaited_once()
    assert notify.await_args.kwargs["html_only"] is False


@pytest.mark.parametrize("tries, made_anew", [(0, {}), (1, {"force": True})])
def test_a_later_try_makes_the_pdf_again(tries, made_anew):
    """A photo may have been taken off the recap since the first try."""
    _, ensure_pdf, _ = _call(None, tries=tries)

    ensure_pdf.assert_awaited_once()
    assert ensure_pdf.await_args.kwargs == made_anew


def test_no_pdf_is_made_when_everybody_has_the_email_by_now():
    _, ensure_pdf, _ = _call(None, tries=1, told="2026-12-24T12:00:00Z")

    ensure_pdf.assert_not_awaited()


def test_retry_after_crash_sends_link_only():
    response, ensure_pdf, notify = _call("1")

    assert response.status_code == 200
    ensure_pdf.assert_not_awaited()
    assert notify.await_args.kwargs["html_only"] is True


def test_garbage_retry_header_is_treated_as_first_attempt():
    _, ensure_pdf, _ = _call("abc")

    ensure_pdf.assert_awaited_once()


# --- an email the mail provider did not take ---------------------------------


def _email_task(
    body: dict, notify, *, approved: bool = True, portal: bool = False, unreadable: bool = False
):
    """One call of the task. Returns the answer, the emails tried and what was
    queued for later, as (body, seconds)."""
    request = RequestFactory().post(
        "/api/tasks/recap-approved-notify",
        data=json.dumps({"recap_id": 1443, "recap_kind": "custom", "html_only": True, **body}),
        content_type="application/json",
        HTTP_X_TASKS_SECRET=SECRET,
    )
    model = models.Recap if body.get("recap_kind") == "legacy" else models.CustomRecap

    def off_the_loop(*_args, **_kwargs):
        # The queue is asked over the network, so never on the server's event loop.
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return True

    manager = MagicMock()
    manager.select_related.return_value.get.return_value = SimpleNamespace(
        id=1443, approved=approved
    )
    if unreadable:
        manager.select_related.return_value.get.side_effect = OperationalError("away")
    with override_settings(CLOUD_TASKS_SECRET=SECRET), patch.object(
        model, "objects", manager
    ), patch("recaps.mutations._notify_recap_approved_to_rmm_or_clients", notify), patch(
        "recaps.mutation_parts.notify.is_torch_portal_recap", return_value=portal
    ), patch("recaps.aggregates.put_away", return_value=False), patch(
        "recaps.mutations._ensure_recap_pdf_for_notify", AsyncMock()
    ), patch("utils.cloud_tasks.enqueue", side_effect=off_the_loop) as queue:
        response = async_to_sync(recap_approved_notify_view)(request)
    assert response.status_code == 200
    queued = [
        (call.args[0], call.args[1], call.kwargs["schedule_delay_seconds"])
        for call in queue.call_args_list
    ]
    return notify.await_count, queued


@pytest.mark.parametrize("kind", ["legacy", "custom"])
@pytest.mark.parametrize("html_only", [True, False])
def test_a_refused_recap_email_is_tried_again_later_and_then_given_to_staff(kind, html_only):
    body: dict = {"recap_kind": kind, "html_only": html_only}
    waits = []
    for _try in RECAP_EMAIL_WAITS:
        tried, queued = _email_task(body, AsyncMock(return_value=False))
        assert tried == 1
        ((path, body, wait),) = queued
        assert path == "/api/tasks/recap-approved-notify"
        assert (body["recap_id"], body["recap_kind"], body["html_only"]) == (1443, kind, html_only)
        waits.append(wait)
    assert tuple(waits) == RECAP_EMAIL_WAITS

    with patch("tasks.views.logger") as log:
        tried, queued = _email_task(body, AsyncMock(return_value=False))
    assert (tried, queued) == (1, [])
    assert "by hand" in log.error.call_args.args[0]


def test_every_try_falls_in_the_day_in_which_a_lost_answer_may_be_tried_again():
    assert sum(RECAP_EMAIL_WAITS) < SAME_MESSAGE_FOR.total_seconds()


@pytest.mark.parametrize("outcome", [True, None])
def test_a_recap_email_that_was_sent_or_had_nobody_is_not_queued_again(outcome):
    assert _email_task({}, AsyncMock(return_value=outcome)) == (1, [])


def test_an_error_on_the_way_is_tried_again_too():
    tried, queued = _email_task({}, AsyncMock(side_effect=RuntimeError("database is down")))
    assert tried == 1
    assert [body["tries"] for _path, body, _wait in queued] == [1]


@pytest.mark.parametrize("body, tries", [({}, 1), ({"tries": 2}, 3)])
def test_a_recap_that_cannot_be_read_is_tried_again_too(body, tries):
    """The queue's own three tries follow each other within a second."""
    tried, queued = _email_task(body, AsyncMock(), unreadable=True)
    assert tried == 0
    assert [body["tries"] for _path, body, _wait in queued] == [tries]


@pytest.mark.parametrize(
    "body, approved, portal, tried",
    [
        # Taken back while the email waited: nobody is sent a recap that is not approved.
        ({"tries": 1}, False, False, 0),
        ({"tries": 1}, True, False, 1),
        # A portal recap goes to its people when it is filed, before anybody approves it.
        ({"tries": 1}, False, True, 1),
        ({}, False, True, 1),
    ],
)
def test_a_later_try_looks_at_the_approval_again(body, approved, portal, tried):
    result, _queued = _email_task(
        body, AsyncMock(return_value=True), approved=approved, portal=portal
    )
    assert result == tried


@pytest.mark.parametrize("tries", [True, -3, "2", None, 1.5])
def test_a_garbled_count_is_a_first_try(tries):
    _tried, queued = _email_task({"tries": tries}, AsyncMock(return_value=False))
    assert [body["tries"] for _path, body, _wait in queued] == [1]


def test_staff_hear_at_once_when_the_later_try_cannot_be_queued():
    with patch("utils.cloud_tasks.enqueue", return_value=False), patch(
        "tasks.views.logger"
    ) as log:
        try_recap_email_later(1443, "custom", True, 0)
    assert log.error.called


@pytest.mark.parametrize(
    "others, says",
    [
        (["legacy recap=7", "custom recap=1443", "custom recap=8"], "legacy recap=7, custom recap=8."),
        (["custom recap=1443"], "custom recap=1443, tries=5."),
        ([f"custom recap={n}" for n in range(60)], "custom recap=49 and 10 more."),
        # This recap is named whatever happens.
        (OperationalError("away"), "custom recap=1443, tries=5."),
    ],
)
def test_the_last_word_names_every_recap_in_the_same_trouble(others, says):
    """Staff get one email an hour about this, however many recaps it is about."""
    with patch(
        "recaps.mutation_parts.notify.recaps_whose_email_is_missing", side_effect=[others]
    ), patch("utils.cloud_tasks.enqueue") as queue, patch("tasks.views.logger") as log:
        try_recap_email_later(1443, "custom", True, len(RECAP_EMAIL_WAITS))
    queue.assert_not_called()
    text, *values = log.error.call_args.args
    message = text % tuple(values)
    assert "custom recap=1443, tries=5." in message
    assert message.endswith(says)


@pytest.mark.parametrize("notify", [True, False])
def test_a_queued_recap_job_keeps_whether_to_email(notify):
    """Photos added to a filed recap queue the same job without the emails."""
    from ambassadors.finalize_recap import enqueue_finalize_recap

    with patch("utils.cloud_tasks.enqueue_or_background") as queue:
        enqueue_finalize_recap(1443, **({} if notify else {"notify": False}))
    path, payload, _fallback = queue.call_args.args
    # Unchanged for a recap that is filed, so jobs already queued mean the same.
    assert payload == ({"recap_id": 1443} if notify else {"recap_id": 1443, "notify": False})

    request = RequestFactory().post(
        path, data=json.dumps(payload), content_type="application/json",
        HTTP_X_TASKS_SECRET=SECRET,
    )
    with override_settings(CLOUD_TASKS_SECRET=SECRET), patch(
        "ambassadors.finalize_recap.run_finalize_recap", return_value=True
    ) as run:
        response = async_to_sync(checkin_recap_finalize_view)(request)
    assert response.status_code == 200
    assert run.call_args.args == (1443,)
    assert run.call_args.kwargs.get("notify", True) is notify
