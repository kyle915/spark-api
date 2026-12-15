"""Wave 32 Track 1 tests: concurrent parallel tool execution in Ask Spark.

Covers:
- Auto-mode safety gate (_should_parallelize_tool_batch) across batch size,
  explicit overrides, settings toggle, SQLite, PostgreSQL, and atomic blocks
- Concurrent execution wall-clock speedup across OpenAI Chat Completions,
  OpenAI Responses SSE streaming, Anthropic Messages, and Anthropic SSE streaming
- Exact deterministic call_id / tool_use_id and result.runs ordering even when
  later tools finish much earlier than earlier tools
- Mid-batch max_tool_calls enforcement preserving cap errors in original order
- Worker exception isolation & Django DB connection cleanup in _run_tool_batch
- brand_chat.service deterministic runs alignment helper and thread-safe locking
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from brand_chat import service as bc_service
from utils import ai_text, anthropic_text


@pytest.fixture(autouse=True)
def _clean_ai_settings(settings):
    cache.clear()
    settings.OPENAI_API_KEY = "sk-openai-wave32"
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_REASONING = "gpt-6.2-sol"
    settings.ANTHROPIC_API_KEY = "sk-ant-wave32"
    settings.ANTHROPIC_MODEL = "claude-sonnet-5-5"
    settings.ANTHROPIC_FALLBACK_MODEL = "claude-haiku-5-5"
    settings.AI_PROSE_PROVIDER = "openai"
    settings.AI_ASK_SPARK_PROVIDER = "openai"
    settings.AI_CROSS_PROVIDER_FAILOVER = False
    settings.OPENAI_DAILY_SPEND_CAP_USD = 50.0
    settings.OPENAI_PARALLEL_TOOL_EXECUTION = True
    yield
    cache.clear()


def _sample_tools() -> list[dict]:
    return [
        ai_text.strict_function_tool(
            name,
            f"Run {name}",
            {"properties": {"slot": {"type": "integer"}}},
        )
        for name in ("tool_a", "tool_b", "tool_c", "tool_d")
    ]


# ---------------------------------------------------------------------------
# Auto-mode safety gate & _run_tool_batch unit tests
# ---------------------------------------------------------------------------


def test_should_parallelize_tool_batch_safety_gate(settings):
    # Single or empty batches never spawn threads even with explicit override.
    assert ai_text._should_parallelize_tool_batch(0, True) is False
    assert ai_text._should_parallelize_tool_batch(1, True) is False
    assert ai_text._should_parallelize_tool_batch(1, None) is False

    # Explicit overrides take precedence for multi-tool batches.
    assert ai_text._should_parallelize_tool_batch(3, True) is True
    assert ai_text._should_parallelize_tool_batch(3, False) is False

    # Auto mode: SQLite -> False.
    fake_sqlite = SimpleNamespace(vendor="sqlite", in_atomic_block=False)
    with patch("django.db.connection", fake_sqlite):
        assert ai_text._should_parallelize_tool_batch(3, None) is False

    # Auto mode: PostgreSQL inside atomic transaction block -> False.
    fake_pg_atomic = SimpleNamespace(vendor="postgresql", in_atomic_block=True)
    with patch("django.db.connection", fake_pg_atomic):
        assert ai_text._should_parallelize_tool_batch(3, None) is False

    # Auto mode: PostgreSQL outside atomic block -> True.
    fake_pg = SimpleNamespace(vendor="postgresql", in_atomic_block=False)
    with patch("django.db.connection", fake_pg):
        assert ai_text._should_parallelize_tool_batch(3, None) is True

        # Setting kill switch disables auto mode even on PostgreSQL.
        settings.OPENAI_PARALLEL_TOOL_EXECUTION = False
        assert ai_text._should_parallelize_tool_batch(3, None) is False


def test_run_tool_batch_isolates_worker_exceptions_and_cleans_db_connections():
    close_calls: list[str] = []

    def fake_close_old():
        close_calls.append(threading.current_thread().name)

    fake_conn = SimpleNamespace(connection=object())

    def flaky_tool(name: str, args: dict) -> tuple[str, bool]:
        if name == "tool_b":
            raise RuntimeError("transient tool failure")
        return json.dumps({"tool": name, "slot": args["slot"]}), True

    calls = [
        ("c1", "tool_a", {"slot": 1}),
        ("c2", "tool_b", {"slot": 2}),
        ("c3", "tool_c", {"slot": 3}),
    ]
    with (
        patch("django.db.connection", fake_conn),
        patch("django.db.close_old_connections", side_effect=fake_close_old),
    ):
        results = ai_text._run_tool_batch(calls, flaky_tool, parallel_tools=True)

    assert [r[0] for r in results] == ["c1", "c2", "c3"]
    assert results[0][4] is True
    assert json.loads(results[0][3]) == {"tool": "tool_a", "slot": 1}
    assert results[1][4] is False
    assert json.loads(results[1][3]) == {"error": "Tool execution failed."}
    assert results[2][4] is True
    assert json.loads(results[2][3]) == {"tool": "tool_c", "slot": 3}
    assert len(close_calls) == 3
    assert all(name.startswith("spark-ai-tool") for name in close_calls)


# ---------------------------------------------------------------------------
# Concurrent speedup tests (3 x 0.12s < 0.28s wall-clock)
# ---------------------------------------------------------------------------


def test_chat_with_tools_parallel_speedup(monkeypatch):
    round_num = 0

    def fake_post(url, payload, headers, *, timeout):
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call_{i}",
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps({"slot": i}),
                                    },
                                }
                                for i, name in enumerate(("tool_a", "tool_b", "tool_c"), 1)
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }
        return {
            "choices": [{"message": {"role": "assistant", "content": "All three done."}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 15},
        }

    monkeypatch.setattr(ai_text, "_post_json", fake_post)

    def slow_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.12)
        return json.dumps({"name": name, "slot": args["slot"]}), True

    t0 = time.monotonic()
    res = ai_text.chat_with_tools(
        [{"role": "user", "content": "Run 3 tools"}],
        _sample_tools(),
        slow_tool,
        parallel_tools=True,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.28, f"Expected concurrent speedup (<0.28s), got {elapsed:.3f}s"
    assert res.text == "All three done."
    assert [r.name for r in res.runs] == ["tool_a", "tool_b", "tool_c"]


def test_iter_responses_chat_with_tools_parallel_speedup(monkeypatch):
    round_num = 0

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        nonlocal round_num
        round_num += 1
        if round_num == 1:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_par_1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": f"call_{i}",
                                "name": name,
                                "arguments": json.dumps({"slot": i}),
                            }
                            for i, name in enumerate(("tool_a", "tool_b", "tool_c"), 1)
                        ],
                        "usage": {"input_tokens": 100, "output_tokens": 20},
                    }
                },
            )
        else:
            yield ("response.output_text.delta", {"delta": "Streamed parallel result."})
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_par_2",
                        "output_text": "Streamed parallel result.",
                        "usage": {"input_tokens": 120, "output_tokens": 15},
                    }
                },
            )

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)

    def slow_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.12)
        return json.dumps({"name": name, "slot": args["slot"]}), True

    t0 = time.monotonic()
    events = list(
        ai_text.iter_responses_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "Run 3 tools"}],
            _sample_tools(),
            slow_tool,
            parallel_tools=True,
        )
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.28, f"Expected concurrent speedup (<0.28s), got {elapsed:.3f}s"
    tool_starts = [v["name"] for k, v in events if k == "tool_start"]
    assert tool_starts == ["tool_a", "tool_b", "tool_c"]
    final = [v for k, v in events if k == "result"][0]
    assert final.text == "Streamed parallel result."
    assert [r.name for r in final.runs] == ["tool_a", "tool_b", "tool_c"]


def test_anthropic_chat_with_tools_parallel_speedup(settings, monkeypatch):
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    round_num = 0

    def fake_post(url, payload, headers, *, timeout):
        nonlocal round_num
        round_num += 1
        assert "anthropic.com" in url
        if round_num == 1:
            return {
                "id": "msg_par_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": f"toolu_{i}",
                        "name": name,
                        "input": {"slot": i},
                    }
                    for i, name in enumerate(("tool_a", "tool_b", "tool_c"), 1)
                ],
                "usage": {"input_tokens": 100, "output_tokens": 25},
            }
        return {
            "id": "msg_par_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Claude parallel done."}],
            "usage": {"input_tokens": 130, "output_tokens": 20},
        }

    monkeypatch.setattr(ai_text, "_post_json", fake_post)

    def slow_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.12)
        return json.dumps({"name": name, "slot": args["slot"]}), True

    # Also verifies chat_with_tools forwards parallel_tools to anthropic_chat_with_tools.
    t0 = time.monotonic()
    res = ai_text.chat_with_tools(
        [{"role": "user", "content": "Run 3 tools"}],
        _sample_tools(),
        slow_tool,
        parallel_tools=True,
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.28, f"Expected concurrent speedup (<0.28s), got {elapsed:.3f}s"
    assert res.text == "Claude parallel done."
    assert [r.name for r in res.runs] == ["tool_a", "tool_b", "tool_c"]


def test_iter_anthropic_chat_with_tools_parallel_speedup(settings, monkeypatch):
    settings.AI_ASK_SPARK_PROVIDER = "anthropic"
    round_num = 0

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        nonlocal round_num
        round_num += 1
        assert "anthropic.com" in url
        if round_num == 1:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 90}}},
            )
            for idx, name in enumerate(("tool_a", "tool_b", "tool_c")):
                yield (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_{idx + 1}",
                            "name": name,
                            "input": {},
                        },
                    },
                )
                yield (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps({"slot": idx + 1}),
                        },
                    },
                )
                yield ("content_block_stop", {"type": "content_block_stop", "index": idx})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 30}})
            yield ("message_stop", {"type": "message_stop"})
        else:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 110}}},
            )
            yield (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            )
            yield (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "Claude SSE parallel done."},
                },
            )
            yield ("content_block_stop", {"type": "content_block_stop", "index": 0})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 18}})
            yield ("message_stop", {"type": "message_stop"})

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)

    def slow_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.12)
        return json.dumps({"name": name, "slot": args["slot"]}), True

    # Also verifies iter_responses_chat_with_tools forwards parallel_tools to Claude stream.
    t0 = time.monotonic()
    events = list(
        ai_text.iter_responses_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "Run 3 tools"}],
            _sample_tools(),
            slow_tool,
            parallel_tools=True,
        )
    )
    elapsed = time.monotonic() - t0

    assert elapsed < 0.28, f"Expected concurrent speedup (<0.28s), got {elapsed:.3f}s"
    tool_starts = [v["name"] for k, v in events if k == "tool_start"]
    assert tool_starts == ["tool_a", "tool_b", "tool_c"]
    final = [v for k, v in events if k == "result"][0]
    assert final.text == "Claude SSE parallel done."
    assert [r.name for r in final.runs] == ["tool_a", "tool_b", "tool_c"]


# ---------------------------------------------------------------------------
# Deterministic ordering under staggered completion (0.14s / 0.06s / 0.01s)
# ---------------------------------------------------------------------------


def _staggered_tool(completion_order: list[str], lock: threading.Lock):
    delays = {"tool_a": 0.14, "tool_b": 0.06, "tool_c": 0.01}

    def _run(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(delays[name])
        with lock:
            completion_order.append(name)
        return json.dumps({"tool": name, "slot": args["slot"]}), True

    return _run


def test_deterministic_ordering_chat_with_tools(monkeypatch):
    sent_payloads: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        sent_payloads.append(json.loads(json.dumps(payload)))
        if len(sent_payloads) == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {"name": "tool_a", "arguments": '{"slot": 1}'},
                                },
                                {
                                    "id": "call_2",
                                    "type": "function",
                                    "function": {"name": "tool_b", "arguments": '{"slot": 2}'},
                                },
                                {
                                    "id": "call_3",
                                    "type": "function",
                                    "function": {"name": "tool_c", "arguments": '{"slot": 3}'},
                                },
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            }
        return {
            "choices": [{"message": {"role": "assistant", "content": "Ordered"}}],
            "usage": {"prompt_tokens": 60, "completion_tokens": 10},
        }

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    completed: list[str] = []
    res = ai_text.chat_with_tools(
        [{"role": "user", "content": "Order check"}],
        _sample_tools(),
        _staggered_tool(completed, threading.Lock()),
        parallel_tools=True,
    )

    assert completed == ["tool_c", "tool_b", "tool_a"]
    assert [r.name for r in res.runs] == ["tool_a", "tool_b", "tool_c"]
    tool_msgs = [m for m in sent_payloads[1]["messages"] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2", "call_3"]
    assert [json.loads(m["content"])["tool"] for m in tool_msgs] == [
        "tool_a",
        "tool_b",
        "tool_c",
    ]


def test_deterministic_ordering_iter_responses_and_stream_wrapper(monkeypatch):
    sent_payloads: list[dict] = []

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        sent_payloads.append(json.loads(json.dumps(payload)))
        if len(sent_payloads) == 1:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_ord_1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call_1",
                                "name": "tool_a",
                                "arguments": '{"slot": 1}',
                            },
                            {
                                "type": "function_call",
                                "call_id": "call_2",
                                "name": "tool_b",
                                "arguments": '{"slot": 2}',
                            },
                            {
                                "type": "function_call",
                                "call_id": "call_3",
                                "name": "tool_c",
                                "arguments": '{"slot": 3}',
                            },
                        ],
                        "usage": {"input_tokens": 50, "output_tokens": 10},
                    }
                },
            )
        else:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_ord_2",
                        "output_text": "Ordered stream",
                        "usage": {"input_tokens": 60, "output_tokens": 10},
                    }
                },
            )

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)
    completed: list[str] = []
    started: list[str] = []
    res = ai_text.stream_responses_chat_with_tools(
        "Instructions",
        [{"role": "user", "content": "Order check"}],
        _sample_tools(),
        _staggered_tool(completed, threading.Lock()),
        on_tool_start=lambda name, _args: started.append(name),
        parallel_tools=True,
    )

    assert completed == ["tool_c", "tool_b", "tool_a"]
    assert started == ["tool_a", "tool_b", "tool_c"]
    assert [r.name for r in res.runs] == ["tool_a", "tool_b", "tool_c"]
    round2_input = sent_payloads[1]["input"]
    assert [item["call_id"] for item in round2_input] == ["call_1", "call_2", "call_3"]
    assert [json.loads(item["output"])["tool"] for item in round2_input] == [
        "tool_a",
        "tool_b",
        "tool_c",
    ]


def test_deterministic_ordering_anthropic_chat_and_stream(monkeypatch):
    sent_chat: list[dict] = []

    def fake_post(url, payload, headers, *, timeout):
        sent_chat.append(json.loads(json.dumps(payload)))
        if len(sent_chat) == 1:
            return {
                "id": "msg_ord_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "tool_a", "input": {"slot": 1}},
                    {"type": "tool_use", "id": "toolu_2", "name": "tool_b", "input": {"slot": 2}},
                    {"type": "tool_use", "id": "toolu_3", "name": "tool_c", "input": {"slot": 3}},
                ],
                "usage": {"input_tokens": 50, "output_tokens": 15},
            }
        return {
            "id": "msg_ord_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Anthropic ordered"}],
            "usage": {"input_tokens": 60, "output_tokens": 15},
        }

    monkeypatch.setattr(ai_text, "_post_json", fake_post)
    completed_chat: list[str] = []
    res = anthropic_text.anthropic_chat_with_tools(
        [{"role": "user", "content": "Order check"}],
        _sample_tools(),
        _staggered_tool(completed_chat, threading.Lock()),
        parallel_tools=True,
    )

    assert completed_chat == ["tool_c", "tool_b", "tool_a"]
    assert [r.name for r in res.runs] == ["tool_a", "tool_b", "tool_c"]
    tool_result_blocks = sent_chat[1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in tool_result_blocks] == ["toolu_1", "toolu_2", "toolu_3"]
    assert [json.loads(b["content"])["tool"] for b in tool_result_blocks] == [
        "tool_a",
        "tool_b",
        "tool_c",
    ]
    openai_tool_msgs = [m for m in res.messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in openai_tool_msgs] == ["toolu_1", "toolu_2", "toolu_3"]

    # Now verify iter_anthropic_chat_with_tools
    sent_sse: list[dict] = []

    def fake_sse(url, payload, headers, *, timeout, cancel_event=None):
        sent_sse.append(json.loads(json.dumps(payload)))
        if len(sent_sse) == 1:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 40}}},
            )
            for idx, name in enumerate(("tool_a", "tool_b", "tool_c")):
                yield (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_s{idx + 1}",
                            "name": name,
                            "input": {"slot": idx + 1},
                        },
                    },
                )
                yield ("content_block_stop", {"type": "content_block_stop", "index": idx})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 20}})
            yield ("message_stop", {"type": "message_stop"})
        else:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 60}}},
            )
            yield (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": "Anthropic SSE ordered"},
                },
            )
            yield ("content_block_stop", {"type": "content_block_stop", "index": 0})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 10}})
            yield ("message_stop", {"type": "message_stop"})

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_sse)
    completed_sse: list[str] = []
    events = list(
        anthropic_text.iter_anthropic_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "Order check"}],
            _sample_tools(),
            _staggered_tool(completed_sse, threading.Lock()),
            parallel_tools=True,
        )
    )
    assert completed_sse == ["tool_c", "tool_b", "tool_a"]
    assert [v["name"] for k, v in events if k == "tool_start"] == ["tool_a", "tool_b", "tool_c"]
    sse_final = [v for k, v in events if k == "result"][0]
    assert [r.name for r in sse_final.runs] == ["tool_a", "tool_b", "tool_c"]
    sse_tool_results = sent_sse[1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in sse_tool_results] == ["toolu_s1", "toolu_s2", "toolu_s3"]
    assert [json.loads(b["content"])["tool"] for b in sse_tool_results] == [
        "tool_a",
        "tool_b",
        "tool_c",
    ]


# ---------------------------------------------------------------------------
# Mid-batch max_tool_calls cap across all four tool-calling engines
# ---------------------------------------------------------------------------


def test_max_tool_calls_cap_mid_batch_all_engines(monkeypatch):
    # 1. chat_with_tools: 4 emitted calls, max_tool_calls=2 -> 2 concurrent + 2 capped in order
    sent_chat: list[dict] = []

    def fake_openai_post(url, payload, headers, *, timeout):
        sent_chat.append(json.loads(json.dumps(payload)))
        if len(sent_chat) == 1:
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": f"call_{i}",
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps({"slot": i}),
                                    },
                                }
                                for i, name in enumerate(
                                    ("tool_a", "tool_b", "tool_c", "tool_d"), 1
                                )
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 15},
            }
        return {
            "choices": [{"message": {"role": "assistant", "content": "Capped chat answer"}}],
            "usage": {"prompt_tokens": 70, "completion_tokens": 10},
        }

    executed_chat: list[str] = []
    lock_chat = threading.Lock()

    def run_chat_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.08 if name == "tool_a" else 0.01)
        with lock_chat:
            executed_chat.append(name)
        return json.dumps({"ran": name}), True

    monkeypatch.setattr(ai_text, "_post_json", fake_openai_post)
    chat_res = ai_text.chat_with_tools(
        [{"role": "user", "content": "Run 4"}],
        _sample_tools(),
        run_chat_tool,
        max_tool_calls=2,
        parallel_tools=True,
    )
    assert chat_res.stopped == "tool_cap"
    assert [r.name for r in chat_res.runs] == ["tool_a", "tool_b"]
    assert set(executed_chat) == {"tool_a", "tool_b"}
    chat_tool_msgs = [m for m in sent_chat[1]["messages"] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in chat_tool_msgs] == [
        "call_1",
        "call_2",
        "call_3",
        "call_4",
    ]
    assert json.loads(chat_tool_msgs[0]["content"]) == {"ran": "tool_a"}
    assert json.loads(chat_tool_msgs[1]["content"]) == {"ran": "tool_b"}
    assert "limit" in json.loads(chat_tool_msgs[2]["content"])["error"].lower()
    assert "limit" in json.loads(chat_tool_msgs[3]["content"])["error"].lower()
    assert sent_chat[1]["tool_choice"] == "none"

    # 2. iter_responses_chat_with_tools: 4 emitted calls, max_tool_calls=2
    sent_resp: list[dict] = []

    def fake_resp_sse(url, payload, headers, *, timeout, cancel_event=None):
        sent_resp.append(json.loads(json.dumps(payload)))
        if len(sent_resp) == 1:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_cap_1",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": f"rcall_{i}",
                                "name": name,
                                "arguments": json.dumps({"slot": i}),
                            }
                            for i, name in enumerate(
                                ("tool_a", "tool_b", "tool_c", "tool_d"), 1
                            )
                        ],
                        "usage": {"input_tokens": 50, "output_tokens": 15},
                    }
                },
            )
        else:
            yield (
                "response.completed",
                {
                    "response": {
                        "id": "resp_cap_2",
                        "output_text": "Capped responses answer",
                        "usage": {"input_tokens": 70, "output_tokens": 10},
                    }
                },
            )

    executed_resp: list[str] = []
    lock_resp = threading.Lock()

    def run_resp_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.08 if name == "tool_a" else 0.01)
        with lock_resp:
            executed_resp.append(name)
        return json.dumps({"ran": name}), True

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_resp_sse)
    resp_events = list(
        ai_text.iter_responses_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "Run 4"}],
            _sample_tools(),
            run_resp_tool,
            max_tool_calls=2,
            parallel_tools=True,
        )
    )
    assert [v["name"] for k, v in resp_events if k == "tool_start"] == ["tool_a", "tool_b"]
    resp_res = [v for k, v in resp_events if k == "result"][0]
    assert resp_res.stopped == "tool_cap"
    assert [r.name for r in resp_res.runs] == ["tool_a", "tool_b"]
    assert set(executed_resp) == {"tool_a", "tool_b"}
    resp_outputs = sent_resp[1]["input"]
    assert [item["call_id"] for item in resp_outputs] == [
        "rcall_1",
        "rcall_2",
        "rcall_3",
        "rcall_4",
    ]
    assert json.loads(resp_outputs[0]["output"]) == {"ran": "tool_a"}
    assert json.loads(resp_outputs[1]["output"]) == {"ran": "tool_b"}
    assert "limit" in json.loads(resp_outputs[2]["output"])["error"].lower()
    assert "limit" in json.loads(resp_outputs[3]["output"])["error"].lower()
    assert sent_resp[1]["tool_choice"] == "none"

    # 3. anthropic_chat_with_tools: 4 emitted calls, max_tool_calls=2
    sent_ant: list[dict] = []

    def fake_ant_post(url, payload, headers, *, timeout):
        sent_ant.append(json.loads(json.dumps(payload)))
        if len(sent_ant) == 1:
            return {
                "id": "msg_cap_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"toolu_{i}", "name": name, "input": {"slot": i}}
                    for i, name in enumerate(("tool_a", "tool_b", "tool_c", "tool_d"), 1)
                ],
                "usage": {"input_tokens": 50, "output_tokens": 15},
            }
        return {
            "id": "msg_cap_2",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Capped Claude answer"}],
            "usage": {"input_tokens": 70, "output_tokens": 10},
        }

    executed_ant: list[str] = []
    lock_ant = threading.Lock()

    def run_ant_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.08 if name == "tool_a" else 0.01)
        with lock_ant:
            executed_ant.append(name)
        return json.dumps({"ran": name}), True

    monkeypatch.setattr(ai_text, "_post_json", fake_ant_post)
    ant_res = anthropic_text.anthropic_chat_with_tools(
        [{"role": "user", "content": "Run 4"}],
        _sample_tools(),
        run_ant_tool,
        max_tool_calls=2,
        parallel_tools=True,
    )
    assert ant_res.stopped == "tool_cap"
    assert [r.name for r in ant_res.runs] == ["tool_a", "tool_b"]
    assert set(executed_ant) == {"tool_a", "tool_b"}
    ant_results = sent_ant[1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in ant_results] == [
        "toolu_1",
        "toolu_2",
        "toolu_3",
        "toolu_4",
    ]
    assert json.loads(ant_results[0]["content"]) == {"ran": "tool_a"}
    assert json.loads(ant_results[1]["content"]) == {"ran": "tool_b"}
    assert "limit" in json.loads(ant_results[2]["content"])["error"].lower()
    assert "limit" in json.loads(ant_results[3]["content"])["error"].lower()

    # 4. iter_anthropic_chat_with_tools: 4 emitted calls, max_tool_calls=2
    sent_ant_sse: list[dict] = []

    def fake_ant_sse(url, payload, headers, *, timeout, cancel_event=None):
        sent_ant_sse.append(json.loads(json.dumps(payload)))
        if len(sent_ant_sse) == 1:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
            )
            for idx, name in enumerate(("tool_a", "tool_b", "tool_c", "tool_d")):
                yield (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_cap_{idx + 1}",
                            "name": name,
                            "input": {"slot": idx + 1},
                        },
                    },
                )
                yield ("content_block_stop", {"type": "content_block_stop", "index": idx})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 20}})
            yield ("message_stop", {"type": "message_stop"})
        else:
            yield (
                "message_start",
                {"type": "message_start", "message": {"usage": {"input_tokens": 70}}},
            )
            yield (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": "Capped Claude SSE answer"},
                },
            )
            yield ("content_block_stop", {"type": "content_block_stop", "index": 0})
            yield ("message_delta", {"type": "message_delta", "usage": {"output_tokens": 12}})
            yield ("message_stop", {"type": "message_stop"})

    executed_ant_sse: list[str] = []
    lock_ant_sse = threading.Lock()

    def run_ant_sse_tool(name: str, args: dict) -> tuple[str, bool]:
        time.sleep(0.08 if name == "tool_a" else 0.01)
        with lock_ant_sse:
            executed_ant_sse.append(name)
        return json.dumps({"ran": name}), True

    monkeypatch.setattr(ai_text, "_post_sse_events", fake_ant_sse)
    ant_sse_events = list(
        anthropic_text.iter_anthropic_chat_with_tools(
            "Instructions",
            [{"role": "user", "content": "Run 4"}],
            _sample_tools(),
            run_ant_sse_tool,
            max_tool_calls=2,
            parallel_tools=True,
        )
    )
    assert [v["name"] for k, v in ant_sse_events if k == "tool_start"] == ["tool_a", "tool_b"]
    ant_sse_res = [v for k, v in ant_sse_events if k == "result"][0]
    assert ant_sse_res.stopped == "tool_cap"
    assert [r.name for r in ant_sse_res.runs] == ["tool_a", "tool_b"]
    assert set(executed_ant_sse) == {"tool_a", "tool_b"}
    ant_sse_results = sent_ant_sse[1]["messages"][-1]["content"]
    assert [b["tool_use_id"] for b in ant_sse_results] == [
        "toolu_cap_1",
        "toolu_cap_2",
        "toolu_cap_3",
        "toolu_cap_4",
    ]
    assert json.loads(ant_sse_results[0]["content"]) == {"ran": "tool_a"}
    assert json.loads(ant_sse_results[1]["content"]) == {"ran": "tool_b"}
    assert "limit" in json.loads(ant_sse_results[2]["content"])["error"].lower()
    assert "limit" in json.loads(ant_sse_results[3]["content"])["error"].lower()


# ---------------------------------------------------------------------------
# brand_chat.service deterministic runs alignment & lock safety
# ---------------------------------------------------------------------------


def test_brand_chat_align_runs_to_result_orders_duplicates_and_preserves_leftovers():
    # Simulated concurrent completion order: tool_c finished 1st, dup #1 of tool_a 2nd,
    # tool_b 3rd, dup #2 of tool_a 4th, plus an unmatched extra entry.
    raw_runs = [
        {"name": "tool_c", "args": {"k": 3}, "text": '{"v": 3}', "ok": True, "rows": 3},
        {"name": "tool_a", "args": {"k": "first"}, "text": '{"v": 1}', "ok": True, "rows": 1},
        {"name": "tool_b", "args": {"k": 2}, "text": '{"v": 2}', "ok": True, "rows": 2},
        {"name": "tool_a", "args": {"k": "second"}, "text": '{"v": 1}', "ok": True, "rows": 4},
        {"name": "extra_tool", "args": {}, "text": '{"v": 9}', "ok": True, "rows": 9},
    ]
    ordered = [
        ai_text.ToolRun("tool_a", {}, '{"v": 1}', True),
        ai_text.ToolRun("tool_b", {}, '{"v": 2}', True),
        ai_text.ToolRun("tool_c", {}, '{"v": 3}', True),
        ai_text.ToolRun("tool_a", {}, '{"v": 1}', True),
    ]

    aligned = bc_service._align_runs_to_result(raw_runs, ordered)
    assert [r["name"] for r in aligned] == [
        "tool_a",
        "tool_b",
        "tool_c",
        "tool_a",
        "extra_tool",
    ]
    # Duplicate (name, text) entries are consumed FIFO so neither is overwritten or lost.
    assert aligned[0]["args"] == {"k": "first"}
    assert aligned[3]["args"] == {"k": "second"}
    assert aligned[4]["rows"] == 9
    # Empty ordered_runs leaves raw_runs intact.
    assert bc_service._align_runs_to_result(raw_runs, []) == raw_runs
    assert bc_service._align_runs_to_result([], ordered) == []


def test_brand_chat_ask_and_ask_stream_lock_and_align_concurrent_tool_runs():
    fake_user = SimpleNamespace(pk=7, is_active=True, is_authenticated=True)
    fake_tenant = SimpleNamespace(id=42, name="Alpha Brew")

    def fake_chat_tools_run(ctx, name, args, *, is_admin=False):
        delays = {
            "get_program_kpis": 0.10,
            "get_store_performance": 0.05,
            "list_recaps": 0.01,
        }
        time.sleep(delays.get(name, 0.01))
        return {"tool": name, "count": len(name)}, 1, True

    saved_turns: list = []

    class FakeTurn:
        STATUS_ANSWERED = "answered"
        STATUS_FAILED = "failed"
        STATUS_LIMITED = "limited"
        STATUS_NOT_GROUNDED = "not_grounded"

        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)
            self.uuid = "11111111-1111-1111-1111-111111111111"
            self.sources = []
            self.links = []
            self.tools_used = []
            self.tool_calls = 0
            self.answer = ""
            self.status = ""
            self.created_at = None

        def save(self):
            saved_turns.append(self)

    def fake_chat_with_tools(messages, tools, run_tool, **kwargs):
        calls = [
            ("c1", "get_program_kpis", {"start_date": None, "end_date": None}),
            (
                "c2",
                "get_store_performance",
                {
                    "start_date": None,
                    "end_date": None,
                    "sort_by": None,
                    "min_recaps": None,
                    "state": None,
                },
            ),
            (
                "c3",
                "list_recaps",
                {"start_date": None, "end_date": None, "limit": None, "cursor": None},
            ),
        ]
        batch = ai_text._run_tool_batch(calls, run_tool, parallel_tools=True)
        res = ai_text.ChatResult()
        res.model = "gpt-6.2-sol"
        res.runs = [ai_text.ToolRun(n, a, out, ok) for _cid, n, a, out, ok in batch]
        res.text = json.dumps(
            {
                "answer": "Program summary looks solid.",
                "used_tools": ["get_program_kpis", "get_store_performance", "list_recaps"],
            }
        )
        return res

    def fake_iter_responses(instructions, input_items, tools, run_tool, **kwargs):
        calls = [
            ("c1", "get_program_kpis", {"start_date": None, "end_date": None}),
            (
                "c2",
                "get_store_performance",
                {
                    "start_date": None,
                    "end_date": None,
                    "sort_by": None,
                    "min_recaps": None,
                    "state": None,
                },
            ),
            (
                "c3",
                "list_recaps",
                {"start_date": None, "end_date": None, "limit": None, "cursor": None},
            ),
        ]
        for _cid, name, args in calls:
            yield ("tool_start", {"name": name, "args": args})
        batch = ai_text._run_tool_batch(calls, run_tool, parallel_tools=True)
        res = ai_text.ChatResult()
        res.model = "gpt-6.2-sol"
        res.runs = [ai_text.ToolRun(n, a, out, ok) for _cid, n, a, out, ok in batch]
        res.text = "Program summary looks solid."
        yield ("delta", "Program summary looks solid.")
        yield ("result", res)

    scrubber_mock = MagicMock()
    scrubber_mock.deep.side_effect = lambda p: p
    scrubber_mock.text.side_effect = lambda t: t

    with (
        patch("brand_chat.models.BrandChatTurn", FakeTurn),
        patch("brand_chat.service.check_limits", return_value=None),
        patch("brand_chat.service._history_messages", return_value=([], [])),
        patch("brand_chat.service._questions_left", return_value=19),
        patch("brand_chat.service.store_links", return_value=[]),
        patch("brand_chat.help_knowledge.is_ignite_admin_user", return_value=False),
        patch("brand_chat.help_knowledge.is_restricted_internal_topic", return_value=False),
        patch("events.distributor_scope.user_distributor_ids", return_value=None),
        patch("spark_mcp.privacy.Scrubber", return_value=scrubber_mock),
        patch("brand_chat.tools.run", side_effect=fake_chat_tools_run),
        patch("utils.ai_text.chat_with_tools", side_effect=fake_chat_with_tools),
        patch("utils.ai_text.iter_responses_chat_with_tools", side_effect=fake_iter_responses),
    ):
        ask_turn = bc_service.ask(fake_user, fake_tenant, "Give me a full overview")
        stream_events = list(
            bc_service.ask_stream(fake_user, fake_tenant, "Give me a full overview")
        )

    expected_order = ["get_program_kpis", "get_store_performance", "list_recaps"]
    assert [t["name"] for t in ask_turn.tools_used] == expected_order
    assert [s["tool"] for s in ask_turn.sources] == expected_order

    assert stream_events[-1][0] == "done"
    stream_turn = saved_turns[-1]
    assert [t["name"] for t in stream_turn.tools_used] == expected_order
    assert [s["tool"] for s in stream_turn.sources] == expected_order
