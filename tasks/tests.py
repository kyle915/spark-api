"""A retried recap-approved task must not re-run the PDF render."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.test import RequestFactory, override_settings

from recaps import models
from tasks.views import checkin_recap_finalize_view, recap_approved_notify_view

SECRET = "tasks-test-secret"


def _call(retry_count: str | None, *, html_only: bool = False):
    headers = {"HTTP_X_TASKS_SECRET": SECRET}
    if retry_count is not None:
        headers["HTTP_X_CLOUDTASKS_TASKRETRYCOUNT"] = retry_count
    request = RequestFactory().post(
        "/api/tasks/recap-approved-notify",
        data=json.dumps({"recap_id": 1443, "recap_kind": "custom", "html_only": html_only}),
        content_type="application/json",
        **headers,
    )
    recap = SimpleNamespace(id=1443)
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


def test_retry_after_crash_sends_link_only():
    response, ensure_pdf, notify = _call("1")

    assert response.status_code == 200
    ensure_pdf.assert_not_awaited()
    assert notify.await_args.kwargs["html_only"] is True


def test_garbage_retry_header_is_treated_as_first_attempt():
    _, ensure_pdf, _ = _call("abc")

    ensure_pdf.assert_awaited_once()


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
