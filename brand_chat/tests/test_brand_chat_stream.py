"""Tests for Ask Spark SSE streaming endpoint (/api/brand-chat/stream)."""

from __future__ import annotations

import json
import threading
from unittest.mock import patch

import pytest
import requests
from django.core.cache import cache
from django.test import Client

from brand_chat import service
from brand_chat.models import BrandChatTurn
from spark_mcp.tests.test_mcp import World
from utils.ai_telemetry import get_ai_telemetry_snapshot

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


class _Reply:
    """An open OpenAI stream, one line at a time."""

    status_code = 200
    headers: dict = {}

    def __init__(self, *events: dict):
        self._lines = [x for e in events for x in (f"data: {json.dumps(e)}".encode(), b"")]

    def iter_lines(self, decode_unicode=False):
        yield from self._lines

    def close(self):
        pass


_STARTED = {"type": "response.created", "response": {"id": "r1", "usage": None}}
_TEXT = {"type": "response.output_text.delta", "delta": "You sampled plenty of people. " * 4}


def _ask_and_stop(w, *, leave: bool):
    """Ask, then press stop (or close the page) at the first words."""
    cancel = threading.Event()
    stream = service.ask_stream(
        w.brand_user, w.tenant, "How did the last 30 days go?", cancel_event=cancel
    )
    for name, _payload in stream:
        if name == "delta":
            cancel.set()
            if leave:
                break
    del stream


@pytest.mark.parametrize("leave", [False, True])
def test_a_stopped_question_counts_toward_every_limit(transactional_db, leave):
    w = World().build()
    with patch("utils.ai_text._http_session") as session:
        session.return_value.post.side_effect = lambda *a, **k: _Reply(_STARTED, _TEXT, _TEXT)
        _ask_and_stop(w, leave=leave)
        assert session.return_value.post.call_count == 1

    used = service.usage(w.brand_user.pk, w.tenant.id)
    assert used["user_last_hour"] == used["tenant_today"] == 1
    assert used["tenant_spend_micro"] == used["all_spend_micro"] > 0
    spent = get_ai_telemetry_snapshot(hours=24)["dailySpendUsd"]
    assert spent == pytest.approx(used["all_spend_micro"] / 1_000_000, rel=0.01)
    # It only counts. The chat history looks as it did before.
    turn = BrandChatTurn.objects.get()
    assert (turn.status, turn.question, turn.answer) == ("stopped", "", "")
    assert service.visible_turns(w.brand_user.pk, w.tenant.id) == (None, [])
    assert service.list_sessions(w.brand_user.pk, w.tenant.id) == []


def test_a_question_stopped_before_anything_was_sent_is_not_counted(transactional_db):
    w = World().build()
    cancel = threading.Event()
    with patch("utils.ai_text._http_session") as session:
        for _event in service.ask_stream(w.brand_user, w.tenant, "How are we doing?", cancel_event=cancel):
            cancel.set()
        assert session.return_value.post.call_count == 0
    assert not BrandChatTurn.objects.exists()


class _Drops(_Reply):
    """A stream that goes silent after what it already sent."""

    def iter_lines(self, decode_unicode=False):
        yield from self._lines
        raise requests.exceptions.ConnectionError("Read timed out.")


def _ask(w) -> list[tuple[str, dict]]:
    return list(service.ask_stream(w.brand_user, w.tenant, "How did the last 30 days go?"))


_TOOL_CALL = {
    "type": "response.completed",
    "response": {
        "id": "r1",
        "usage": {"input_tokens": 500, "output_tokens": 20},
        "output": [
            {"type": "function_call", "call_id": "1", "name": "get_program_kpis", "arguments": "{}"}
        ],
    },
}


@pytest.mark.parametrize("before", [[], [_Reply(_TOOL_CALL)]])
def test_a_stalled_answer_is_asked_again_when_nothing_was_shown(transactional_db, before):
    w = World().build()
    replies = list(before)
    again = {"output_text": '{"answer": "All good.", "used_tools": []}'}
    with (
        patch("utils.ai_text._http_session") as session,
        patch("utils.ai_text._post_json", return_value=again) as post,
    ):
        session.return_value.post.side_effect = lambda *a, **k: (
            replies.pop() if replies else _Drops(_STARTED)
        )
        events = _ask(w)
    assert post.call_count == 1
    assert (events[-1][0], events[-1][1]["turn"]["answer"]) == ("done", "All good.")
    assert get_ai_telemetry_snapshot(hours=24)["errors"] == 1


def test_claude_takes_over_a_stalled_answer(transactional_db, settings):
    settings.ANTHROPIC_API_KEY = "sk-ant-test"
    w = World().build()
    claude = _Reply(
        {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "All good."}},
        {"type": "message_delta", "usage": {"output_tokens": 5}},
    )
    with patch("utils.ai_text._http_session") as session:
        session.return_value.post.side_effect = lambda url, **k: (
            claude if "anthropic" in url else _Drops(_STARTED)
        )
        events = _ask(w)
    assert events[-1][1]["turn"]["answer"] == "All good."
    assert get_ai_telemetry_snapshot(hours=24)["fallbacks"] >= 1


def test_an_answer_that_drops_halfway_ends_cleanly_and_is_recorded(transactional_db):
    w = World().build()
    with (
        patch("utils.ai_text._http_session") as session,
        patch("utils.ai_text._post_json") as post,
    ):
        session.return_value.post.side_effect = lambda *a, **k: _Drops(_STARTED, _TEXT)
        events = _ask(w)
    assert post.call_count == 0
    assert events[-1][1]["turn"]["status"] == "failed"
    snap = get_ai_telemetry_snapshot(hours=24)
    assert snap["errors"] == 1 and snap["dailySpendUsd"] > 0
    assert BrandChatTurn.objects.get().cost_micro_usd > 0
