"""Unit tests for Cloud Tasks offload handlers and Enterprise Webhooks hardening."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import MagicMock, patch

from django.test import RequestFactory, override_settings

from pilot.models import WebhookEndpoint
from pilot.webhooks import (
    AUTO_PAUSE_FAILURE_THRESHOLD,
    SUPPORTED_EVENT_SET,
    _is_retryable_failure,
)
from tasks import views as task_views
from utils import cloud_tasks


def test_all_eight_enterprise_webhook_events_registered():
    expected = {
        "recap.approved",
        "request.created",
        "shelf.oos_detected",
        "event.completed",
        "shift.noshow",
        "invoice.sent",
        "case_drop.delivered",
        "pos.import_completed",
    }
    assert expected.issubset(SUPPORTED_EVENT_SET)
    assert set(WebhookEndpoint.SUPPORTED_EVENTS) == expected
    assert AUTO_PAUSE_FAILURE_THRESHOLD == 10


def test_webhook_retryable_failure_classification():
    assert _is_retryable_failure(None, "timed out") is True
    assert _is_retryable_failure(429, "HTTP 429: Too Many Requests") is True
    assert _is_retryable_failure(500, "HTTP 500: Internal Server Error") is True
    assert _is_retryable_failure(503, "HTTP 503: Service Unavailable") is True
    assert _is_retryable_failure(400, "HTTP 400: Bad Request") is False
    assert _is_retryable_failure(404, "HTTP 404: Not Found") is False
    assert _is_retryable_failure(None, "Webhook URL resolves to a private or loopback IP") is False


@override_settings(
    GS_PROJECT_ID="spark-test",
    CLOUD_TASKS_QUEUE="spark-bg",
    CLOUD_TASKS_LOCATION="us-central1",
    CLOUD_TASKS_HANDLER_BASE_URL="https://api.test.local",
    CLOUD_TASKS_SECRET="s3cr3t",
    OUTBOUND_DISABLED=False,
)
def test_cloud_tasks_enqueue_includes_schedule_time_when_delayed():
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200, text="ok")
    mock_session.post.return_value = mock_resp

    with (
        patch("utils.cloud_tasks._get_authorized_session", return_value=mock_session),
        patch("utils.cloud_tasks.block_if_suppressed", return_value=False),
    ):
        ok = cloud_tasks.enqueue(
            "/api/tasks/webhook-deliver",
            {"endpoint_uuid": "ep-1", "attempt": 2},
            schedule_delay_seconds=120,
        )
    assert ok is True
    _, kwargs = mock_session.post.call_args
    task_obj = kwargs["json"]["task"]
    assert "scheduleTime" in task_obj
    assert task_obj["scheduleTime"].endswith("Z")
    assert task_obj["httpRequest"]["url"] == "https://api.test.local/api/tasks/webhook-deliver"


@override_settings(CLOUD_TASKS_SECRET="task-secret-xyz")
def test_new_cloud_task_handlers_enforce_secret_and_dispatch():
    rf = RequestFactory()
    for view_fn in (
        task_views.webhook_deliver_view,
        task_views.regional_alert_dispatch_view,
        task_views.calendar_sync_ambassador_view,
        task_views.notify_nearby_bas_view,
        task_views.send_push_view,
    ):
        bad_req = rf.post("/api/tasks/test", data="{}", content_type="application/json")
        assert asyncio.run(view_fn(bad_req)).status_code == 403

    req = rf.post(
        "/api/tasks/webhook-deliver",
        data=json.dumps(
            {
                "endpoint_uuid": "11111111-1111-1111-1111-111111111111",
                "event_type": "invoice.sent",
                "data": {"invoiceNumber": "INV-0001"},
                "attempt": 1,
            }
        ),
        content_type="application/json",
        HTTP_X_TASKS_SECRET="task-secret-xyz",
    )
    fake_delivery = MagicMock(status="delivered", http_status=200)
    with patch(
        "pilot.webhooks.deliver_webhook_task_payload", return_value=fake_delivery
    ) as mock_deliv:
        resp = asyncio.run(task_views.webhook_deliver_view(req))
    assert resp.status_code == 200
    assert json.loads(resp.content)["ok"] is True
    mock_deliv.assert_called_once()
