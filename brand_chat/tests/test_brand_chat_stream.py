"""Tests for Ask Spark SSE streaming endpoint (/api/brand-chat/stream)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.test import Client

from brand_chat.models import BrandChatTurn
from spark_mcp.tests.test_mcp import World

pytestmark = [pytest.mark.django_db(transaction=True)]


def _parse_sse(raw: bytes) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    ev_name = ""
    data_lines: list[str] = []
    for line in raw.decode("utf-8").splitlines():
        if not line:
            if data_lines:
                events.append((ev_name, json.loads("\n".join(data_lines))))
                data_lines = []
            ev_name = ""
            continue
        if line.startswith("event:"):
            ev_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    if data_lines:
        events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


@pytest.fixture(autouse=True)
def _settings(settings):
    settings.OPENAI_API_KEY = "sk-test"
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_REASONING = "gpt-6.2-sol"
    settings.BRAND_CHAT_ENABLED = True
    cache.clear()
    yield


def test_stream_endpoint_requires_auth():
    http = Client()
    resp = http.post(
        "/api/brand-chat/stream",
        data=json.dumps({"tenantId": "1", "question": "How did we do?"}),
        content_type="application/json",
    )
    assert resp.status_code == 401


def test_stream_endpoint_emits_status_deltas_and_grounded_done(transactional_db):
    w = World().build()
    http = Client()
    http.force_login(w.brand_user)

    def fake_sse(url, payload, headers, *, timeout):
        if "previous_response_id" not in payload:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "get_program_kpis",
                                "arguments": json.dumps({"start_date": None, "end_date": None}),
                            }
                        ],
                        "usage": {"input_tokens": 500, "output_tokens": 25},
                    }
                },
            )
        else:
            tool_out = json.loads(payload["input"][0]["output"])
            kpis = tool_out["current_period"]
            text = (
                f"You ran {kpis['approved_recaps']} approved recaps and sampled "
                f"{kpis['consumers_sampled']} consumers."
            )
            yield ("response.output_text.delta", {"delta": text[:15]})
            yield ("response.output_text.delta", {"delta": text[15:]})
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_2",
                        "output_text": text,
                        "usage": {
                            "input_tokens": 700,
                            "output_tokens": 40,
                            "input_tokens_details": {"cached_tokens": 400},
                        },
                    }
                },
            )

    with patch("utils.ai_text._post_sse_events", side_effect=fake_sse):
        resp = http.post(
            "/api/brand-chat/stream",
            data=json.dumps(
                {
                    "tenantId": str(w.other.id),  # client pinned to their own brand!
                    "question": "How did the last 30 days go?",
                }
            ),
            content_type="application/json",
        )
        assert resp.status_code == 200
        assert resp["Content-Type"].startswith("text/event-stream")
        raw = b"".join(resp.streaming_content)

    events = _parse_sse(raw)
    names = [name for name, _ in events]
    assert "status" in names
    assert "delta" in names
    assert names[-1] == "done"

    done_payload = events[-1][1]
    assert done_payload["ok"] is True
    assert done_payload["turn"]["status"] == "answered"
    assert done_payload["turn"]["sources"][0]["tool"] == "get_program_kpis"
    assert done_payload["questionsLeftThisHour"] == 19
    turn = BrandChatTurn.objects.get()
    assert turn.tenant_id == w.tenant.id
    assert turn.model == "gpt-6.2-sol"
    assert turn.cost_micro_usd > 0
