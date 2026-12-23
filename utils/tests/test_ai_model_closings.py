"""OpenAI models that close in January and February 2027, and what replaces them.

Each new model is asked first. The old one is a fallback that Spark stops
using on its closing day. Nothing here calls the network.
"""

from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.test import RequestFactory, override_settings

from events import checkin_views
from utils import ai_telemetry, ai_text

BEFORE = dt.date(2027, 1, 1)
SCHEMA = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
JPEG = b"\xff\xd8\xff\xe0photo"


@pytest.fixture
def on(monkeypatch):
    """Set the date Spark thinks it is."""

    def _set(day: dt.date) -> None:
        monkeypatch.setattr(ai_text, "_today", lambda: day)

    _set(BEFORE)
    return _set


@pytest.fixture(autouse=True)
def _openai_only(settings):
    settings.OPENAI_API_KEY = "test-key"
    settings.ANTHROPIC_API_KEY = ""
    settings.OPENAI_MODEL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_SMALL = "gpt-6.1-terra"
    settings.OPENAI_MODEL_REASONING = "gpt-6.2-sol"
    settings.OPENAI_TRANSCRIBE_MODEL = "gpt-transcribe"


def _reply(status: int, body: dict | bytes) -> MagicMock:
    resp = MagicMock(status_code=status, headers={})
    if isinstance(body, bytes):
        resp.content, resp.text = body, ""
    else:
        resp.text = json.dumps(body)
        resp.json.return_value = body
    return resp


def _session(*replies: MagicMock) -> MagicMock:
    sess = MagicMock()
    sess.post.side_effect = list(replies)
    return sess


def _refusal(status: int = 404, code: str = "model_not_found") -> MagicMock:
    return _reply(status, {"error": {"message": "no", "code": code, "type": "invalid_request_error"}})


def _using(sess: MagicMock):
    return patch("utils.ai_text._http_session", return_value=sess)


# --- which models are asked, and until when -------------------------------


def test_new_fallback_comes_first_and_the_old_one_stops_on_its_closing_day(on):
    on(dt.date(2027, 1, 13))
    assert ai_text._model_candidates() == ["gpt-6.1-terra", "gpt-6-luna", "gpt-4o-mini"]
    on(dt.date(2027, 1, 14))
    assert ai_text._model_candidates() == ["gpt-6.1-terra", "gpt-6-luna"]
    assert ai_text._model_candidates(small=True) == ["gpt-6.1-terra", "gpt-6-luna"]
    assert ai_text._model_candidates(reasoning=True) == [
        "gpt-6.2-sol",
        "gpt-6.1-terra",
        "gpt-6-luna",
    ]


@pytest.mark.parametrize("stale", ["gpt-4o-mini", "gpt-4o-mini-2024-07-18", "GPT-4.1"])
def test_a_closed_model_left_in_the_settings_is_skipped(on, settings, stale):
    settings.OPENAI_MODEL = stale
    assert ai_text._model_candidates()[0] == stale
    on(dt.date(2027, 1, 14))
    assert ai_text._model_candidates() == ["gpt-6-luna"]


def test_a_closing_name_does_not_close_a_different_model(on):
    # gpt-4o-mini closes six weeks before gpt-4o-mini-transcribe.
    on(dt.date(2027, 1, 14))
    assert ai_text._open_models(["gpt-4o-mini", "gpt-4o-mini-transcribe", "gpt-4o"]) == [
        "gpt-4o-mini-transcribe",
        "gpt-4o",
    ]


def test_every_default_model_is_still_open_after_the_last_closing(on):
    on(dt.date(2027, 3, 1))
    assert ai_text._transcribe_models() == ["gpt-transcribe"]
    assert not ai_text._model_is_closed(ai_text.DEFAULT_REALTIME_MODEL)
    assert not ai_text._model_is_closed(ai_text._FALLBACK_MODEL)


# --- why a call failed ----------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (ai_text._http_error(429, '{"error": {"code": "insufficient_quota"}}'), "quota"),
        (
            ai_text._http_error(
                429, '{"error": {"code": "credits", "type": "insufficient_quota"}}'
            ),
            "quota",
        ),
        (ai_text._http_error(429, '{"error": {"code": "project_spend_limit_exceeded"}}'), "quota"),
        (
            ai_text._http_error(
                400,
                '{"error": {"type": "invalid_request_error", '
                '"message": "Your credit balance is too low to access the API."}}',
            ),
            "quota",
        ),
        (ai_text._http_error(402, ""), "quota"),
        (ai_text._http_error(429, '{"error": {"code": "rate_limit_exceeded"}}'), "outage"),
        (ai_text._http_error(503, "<html>down</html>"), "outage"),
        (ai_text._http_error(520, ""), "outage"),
        (ai_text.AiUnavailable("AI service timed out.", retryable=True), "outage"),
        (ai_text._body_error({"code": "server_error", "message": "oops"}), "outage"),
        (ai_text._http_error(404, '{"error": {"code": "model_not_found"}}'), "access"),
        (ai_text._http_error(400, '{"error": {"message": "bad image"}}'), "refused"),
        (ai_text._http_error(401, '{"error": {"code": "invalid_api_key"}}'), "access"),
        (ai_text._http_error(403, "<html>no</html>"), "access"),
        (ai_text.AiUnavailable("AI service returned an empty message."), "other"),
    ],
)
def test_kind_says_why_the_call_failed(exc, kind):
    assert exc.kind == kind


def test_kind_is_read_only_and_names_sparks_own_daily_stop():
    with patch("utils.ai_telemetry.is_daily_spend_cap_exceeded", return_value=True):
        with pytest.raises(ai_text.AiUnavailable) as caught:
            ai_text._auth_headers()
    assert caught.value.kind == "cap"
    with pytest.raises(AttributeError):
        setattr(caught.value, "kind", "other")


def test_a_timeout_reads_as_an_outage():
    import requests

    sess = MagicMock()
    sess.post.side_effect = requests.exceptions.Timeout()
    with _using(sess), patch("utils.ai_text.time.sleep"):
        with pytest.raises(ai_text.AiUnavailable) as caught:
            ai_text.generate_summary("s", "u")
    assert caught.value.kind == "outage"


def test_empty_credits_are_asked_once_not_retried_or_resent_without_flex(on):
    sess = _session(_reply(429, {"error": {"code": "insufficient_quota", "message": "no credits"}}))
    with _using(sess), patch("utils.ai_text.time.sleep") as sleep:
        assert ai_text.generate_json("s", "u", schema=SCHEMA, service_tier="flex") is None
    assert sess.post.call_count == 1
    sleep.assert_not_called()


# --- photos and receipts --------------------------------------------------


@pytest.mark.parametrize("small", [True, False])
def test_a_refused_photo_is_left_unread_not_sent_to_a_weaker_model(on, small):
    sess = _session(_refusal(400, "invalid_image"))
    meta: dict = {}
    with _using(sess):
        out = ai_text.generate_vision_json(
            "s", "u", image_bytes=JPEG, content_type="image/jpeg", schema=SCHEMA, small=small, meta=meta
        )
    assert out is None
    assert [c.kwargs["json"]["model"] for c in sess.post.call_args_list] == ["gpt-6.1-terra"]
    assert meta == {"error_kind": "refused"}


def test_a_refused_multi_page_receipt_is_left_unread(on):
    sess = _session(_refusal())
    meta: dict = {}
    with _using(sess):
        out = ai_text.generate_multi_vision_json(
            "s", "u", images=[(JPEG, "image/jpeg")] * 2, schema=SCHEMA, meta=meta
        )
    assert out is None
    assert sess.post.call_count == 1
    assert meta == {"error_kind": "access"}


def test_a_photo_read_during_an_outage_says_so(on):
    sess = _session(*[_reply(503, {}) for _ in range(6)])
    meta: dict = {}
    with _using(sess), patch("utils.ai_text.time.sleep"):
        assert (
            ai_text.generate_vision_json(
                "s", "u", image_bytes=JPEG, content_type="image/jpeg", schema=SCHEMA, meta=meta
            )
            is None
        )
    assert meta["error_kind"] == "outage"


# --- voice recaps ---------------------------------------------------------


def test_a_voice_recap_uses_the_new_model_and_its_language_list(on):
    sess = _session(_reply(200, {"text": " Sampled 45. ", "usage": {"type": "duration", "seconds": 120}}))
    with _using(sess), patch("utils.ai_telemetry.record_ai_usage") as recorded:
        text = ai_text.transcribe_audio(
            b"a" * 900, content_type="audio/mp4", prompt="Mango, Lime", language="es"
        )
    assert text == "Sampled 45."
    fields = sess.post.call_args.kwargs["data"]
    assert fields == {
        "model": "gpt-transcribe",
        "response_format": "json",
        "languages[]": ["es"],
        "prompt": "Mango, Lime",
    }
    # Two minutes at $0.0045 a minute, with no made-up token count.
    assert recorded.call_args.kwargs["cost_override_usd"] == pytest.approx(0.009)
    assert recorded.call_args.kwargs["input_tokens"] == 0


def test_a_voice_recap_falls_back_to_the_old_model_only_until_it_closes(on):
    on(dt.date(2027, 2, 25))
    sess = _session(_refusal(), _reply(200, {"text": "Hi"}))
    with _using(sess):
        assert ai_text.transcribe_audio(b"a" * 900, content_type="audio/webm") == "Hi"
    old = sess.post.call_args_list[1].kwargs["data"]
    assert old["model"] == "gpt-4o-transcribe"
    assert old["language"] == "en"
    assert "languages[]" not in old

    on(dt.date(2027, 2, 26))
    sess = _session(_refusal())
    with _using(sess), pytest.raises(ai_text.AiUnavailable) as caught:
        ai_text.transcribe_audio(b"a" * 900, content_type="audio/webm")
    assert caught.value.kind == "access"
    assert sess.post.call_count == 1


# --- live voice -----------------------------------------------------------


def test_live_voice_uses_the_new_models(on):
    sess = _session(_reply(200, {"value": "ek_1", "expires_at": 1}))
    with _using(sess):
        out = ai_text.create_realtime_client_secret(instructions="Hi", voice="sage", language="es")
    assert out["model"] == "gpt-realtime-2.1-mini"
    session = sess.post.call_args.kwargs["json"]["session"]
    assert session["model"] == "gpt-realtime-2.1-mini"
    assert session["audio"]["input"]["transcription"] == {
        "model": "gpt-transcribe",
        "languages": ["es"],
    }


def _pairs_tried(sess: MagicMock) -> list[tuple[str, str]]:
    sessions = [c.kwargs["json"]["session"] for c in sess.post.call_args_list]
    return [(s["model"], s["audio"]["input"]["transcription"]["model"]) for s in sessions]


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (
            dt.date(2027, 1, 19),
            [
                ("gpt-realtime-2.1-mini", "gpt-transcribe"),
                ("gpt-realtime-2.1-mini", "gpt-4o-mini-transcribe"),
                ("gpt-realtime-mini", "gpt-transcribe"),
                ("gpt-realtime-mini", "gpt-4o-mini-transcribe"),
            ],
        ),
        (
            dt.date(2027, 1, 20),
            [
                ("gpt-realtime-2.1-mini", "gpt-transcribe"),
                ("gpt-realtime-2.1-mini", "gpt-4o-mini-transcribe"),
            ],
        ),
        (dt.date(2027, 2, 26), [("gpt-realtime-2.1-mini", "gpt-transcribe")]),
    ],
)
def test_live_voice_tries_older_models_only_until_they_close(on, day, expected):
    on(day)
    sess = _session(*[_refusal() for _ in expected])
    with _using(sess), pytest.raises(ai_text.AiUnavailable) as caught:
        ai_text.create_realtime_client_secret(instructions="Hi")
    assert caught.value.kind == "access"
    assert _pairs_tried(sess) == expected


def test_live_voice_keeps_the_new_model_when_only_its_writer_is_refused(on):
    sess = _session(_refusal(400, "invalid_value"), _reply(200, {"value": "ek_2"}))
    with _using(sess):
        out = ai_text.create_realtime_client_secret(instructions="Hi")
    assert (out["model"], out["clientSecret"]) == ("gpt-realtime-2.1-mini", "ek_2")


# --- the spoken prep brief ------------------------------------------------


def test_the_spoken_brief_stops_without_a_request_on_its_closing_day(on):
    on(dt.date(2027, 1, 5))
    assert ai_text.speech_audio_available() is True
    sess = _session(_reply(200, b"mp3"))
    with _using(sess):
        assert ai_text.generate_speech_audio("Brief") == b"mp3"

    on(dt.date(2027, 1, 6))
    assert ai_text.speech_audio_available() is False
    sess = MagicMock()
    with _using(sess), pytest.raises(ai_text.AiUnavailable):
        ai_text.generate_speech_audio("Brief")
    sess.post.assert_not_called()


def test_the_checkin_page_is_told_when_the_spoken_brief_is_gone(on):
    built = {"storePrepKit": {"skus": ["Mango"], "talkingPoints": "Zero sugar"}}
    with patch.object(checkin_views.checkin_web, "build_public_context", return_value=built):
        assert checkin_views._public_context(None, None)["storePrepKit"]["audioAvailable"] is True
        on(dt.date(2027, 1, 6))
        kit = checkin_views._public_context(None, None)["storePrepKit"]
    # The written brief is still all there.
    assert kit == {"skus": ["Mango"], "talkingPoints": "Zero sugar", "audioAvailable": False}


# --- what the public pages say when voice is off ---------------------------


@pytest.mark.parametrize("view_name", ["public_checkin_realtime_token", "public_checkin_prep_audio"])
def test_the_checkin_page_never_shows_the_technical_reason(view_name):
    request = RequestFactory().post(
        "/x", data=json.dumps({"session": "s", "lang": "en"}), content_type="application/json"
    )
    event = SimpleNamespace(
        id=1, name="Store", tenant_id=3, tenant=SimpleNamespace(id=3, name="Brand")
    )
    down = ai_text.AiUnavailable("Daily AI spend cap exceeded", allow_fallback=False)
    with (
        patch.object(checkin_views, "_over_limit", return_value=False),
        patch.object(
            checkin_views, "_load_session", return_value=((event, SimpleNamespace(id=2)), None)
        ),
        patch.object(checkin_views.checkin_web, "serialize_template", return_value={}),
        patch("recaps.store_prep_kit.build_store_prep_kit", return_value={}),
        patch.object(checkin_views, "_build_prep_audio_script", return_value="Brief"),
        patch("utils.ai_text.create_realtime_client_secret", side_effect=down),
        patch("utils.ai_text.generate_speech_audio", side_effect=down),
    ):
        response = async_to_sync(getattr(checkin_views, view_name))(request, "abc123")
    assert response.status_code == 503
    body = json.loads(response.content)
    assert body["available"] is False
    assert "unavailable right now" in body["message"]
    assert "spend" not in body["message"].lower()


# --- Ask Spark's backup connection ----------------------------------------

TOOLS = [ai_text.strict_function_tool("sales", "Sales", {"properties": {"days": {"type": "integer"}}})]
ANSWER = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def _said(text: str) -> dict:
    return {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}


def test_tool_questions_go_to_the_api_the_main_models_take_tools_on(on):
    sess = _session(
        _reply(
            200,
            {
                "output": [
                    {"type": "reasoning", "id": "rs_1"},
                    {"type": "function_call", "call_id": "c1", "name": "sales", "arguments": '{"days": 7}'},
                ]
            },
        ),
        _reply(200, _said('{"answer": "12 sold"}')),
    )
    with _using(sess):
        result = ai_text.chat_with_tools(
            [{"role": "system", "content": "Rules"}, {"role": "user", "content": "How many?"}],
            TOOLS,
            lambda name, args: (json.dumps({"sold": 12, "days": args["days"]}), True),
            reasoning=True,
            response_schema=ANSWER,
        )
    assert result.model == "gpt-6.2-sol"
    assert result.text == '{"answer": "12 sold"}'
    assert [c.args[0] for c in sess.post.call_args_list] == [ai_text.OPENAI_RESPONSES_URL] * 2
    first, second = (c.kwargs["json"] for c in sess.post.call_args_list)
    assert "messages" not in first and "max_completion_tokens" not in first
    assert first["instructions"] == "Rules"
    assert first["input"] == [{"role": "user", "content": "How many?"}]
    assert first["tools"][0]["name"] == "sales"
    assert first["text"]["format"]["schema"] == ANSWER
    assert second["input"][1:] == [
        {"type": "function_call", "call_id": "c1", "name": "sales", "arguments": '{"days": 7}'},
        {"type": "function_call_output", "call_id": "c1", "output": '{"sold": 12, "days": 7}'},
    ]
    # The follow-up number check replays this conversation in chat form.
    assert result.messages[-1]["role"] == "tool"


def test_the_number_check_rewrite_keeps_the_main_model(on):
    """It sends the tools but forbids calling them, which the main models
    also refuse on Chat Completions."""
    sess = _session(_reply(200, _said("12")))
    with _using(sess):
        result = ai_text.chat_with_tools(
            [{"role": "user", "content": "Fix the numbers"}],
            TOOLS,
            lambda _n, _a: ("{}", True),
            allow_tools=False,
            max_tool_calls=0,
            max_rounds=1,
            reasoning=True,
        )
    assert (result.model, result.text) == ("gpt-6.2-sol", "12")
    assert sess.post.call_args.args[0] == ai_text.OPENAI_RESPONSES_URL
    assert sess.post.call_args.kwargs["json"]["tool_choice"] == "none"


def test_the_old_fallback_still_gets_tools_the_old_way(on):
    chat = {"choices": [{"message": {"content": "ok"}}]}
    sess = _session(_refusal(), _refusal(), _reply(200, chat))
    with _using(sess):
        result = ai_text.chat_with_tools(
            [{"role": "user", "content": "Hi"}], TOOLS, lambda _n, _a: ("{}", True)
        )
    assert result.model == "gpt-4o-mini"
    last = sess.post.call_args
    assert last.args[0] == ai_text.OPENAI_CHAT_COMPLETIONS_URL
    assert last.kwargs["json"]["messages"] == [{"role": "user", "content": "Hi"}]


def test_flex_is_not_asked_for_on_a_model_without_it():
    assert ai_text._resolve_service_tier("flex", "gpt-6.2-sol") is None
    assert ai_text._resolve_service_tier("flex", "gpt-6-luna") == "flex"


@override_settings(OPENAI_DAILY_SPEND_CAP_USD=0)
def test_minute_billing_reaches_the_spend_total():
    with patch("utils.ai_telemetry._persist_spend_to_db"):
        usd = ai_telemetry.record_ai_usage(
            kind="transcribe",
            model="gpt-transcribe",
            cost_override_usd=ai_text._transcribe_cost_usd("gpt-transcribe", {}, 240_000),
        )
    # No length in the reply: 240,000 bytes at 32 kbps is one minute.
    assert usd == pytest.approx(0.0045)
