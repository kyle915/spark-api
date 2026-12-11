"""The completion ceiling sent to OpenAI leaves room for a reasoning model."""

from unittest.mock import patch

from django.test import override_settings

from utils import ai_text


def _reply(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_small_caps_are_raised_to_the_reasoning_floor():
    with patch("utils.ai_text._post_json", return_value=_reply("ok")) as post:
        assert ai_text.generate_summary("system", "user", max_tokens=400) == "ok"
    payload = post.call_args.args[1]
    assert payload["model"] == "gpt-6.1-terra"
    assert payload["max_completion_tokens"] == ai_text._MIN_COMPLETION_TOKENS


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_larger_caps_are_left_alone():
    with patch("utils.ai_text._post_json", return_value=_reply("ok")) as post:
        ai_text.generate_summary("system", "user", max_tokens=8000)
    assert post.call_args.args[1]["max_completion_tokens"] == 8000


@override_settings(
    OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra", OPENAI_MODEL_SMALL="gpt-5-mini"
)
def test_sorting_jobs_use_the_small_model_and_writing_uses_the_main_one():
    with patch("utils.ai_text._post_json", return_value=_reply('{"a": 1}')) as post:
        ai_text.generate_json("s", "u", schema={"type": "object"}, small=True)
        ai_text.generate_json("s", "u", schema={"type": "object"})
    assert [c.args[1]["model"] for c in post.call_args_list] == ["gpt-5-mini", "gpt-6.1-terra"]


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra", OPENAI_MODEL_SMALL="")
def test_no_small_model_set_means_everything_uses_the_main_one():
    with patch("utils.ai_text._post_json", return_value=_reply('{"a": 1}')) as post:
        ai_text.generate_json("s", "u", schema={"type": "object"}, small=True)
    assert post.call_args.args[1]["model"] == "gpt-6.1-terra"


@override_settings(OPENAI_API_KEY="test-key")
def test_generate_json_with_explicit_models_walks_flagship_chain_without_mini():
    calls: list[str] = []

    def fake_post(url, payload, headers, timeout=30.0):
        calls.append(payload["model"])
        assert "temperature" not in payload
        assert payload["max_completion_tokens"] >= ai_text._MIN_COMPLETION_TOKENS
        if payload["model"] in ("gpt-6.1-terra", "gpt-5.4"):
            raise ai_text.AiUnavailable("model unavailable")
        return _reply('{"ok": true}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        out = ai_text.generate_json(
            "s",
            "u",
            schema={"type": "object"},
            max_tokens=500,
            models=("gpt-6.1-terra", "gpt-5.4", "gpt-4.1", "gpt-4o"),
        )
    assert out == {"ok": True}
    assert calls == ["gpt-6.1-terra", "gpt-5.4", "gpt-4.1"]
    assert "gpt-5-mini" not in calls
    assert "gpt-4o-mini" not in calls


@override_settings(OPENAI_API_KEY="test-key")
def test_generate_json_reasoning_effort_sent_only_to_reasoning_models():
    seen: list[dict] = []

    def fake_post(url, payload, headers, timeout=30.0):
        seen.append(payload)
        return _reply('{"ok": true}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        ai_text.generate_json(
            "s",
            "u",
            schema={"type": "object"},
            models=("gpt-5-mini",),
            reasoning_effort="low",
        )
        ai_text.generate_json(
            "s",
            "u",
            schema={"type": "object"},
            models=("gpt-4o-mini",),
            reasoning_effort="low",
        )

    assert seen[0]["model"] == "gpt-5-mini"
    assert seen[0]["reasoning_effort"] == "low"
    assert seen[1]["model"] == "gpt-4o-mini"
    assert "reasoning_effort" not in seen[1]


@override_settings(
    OPENAI_API_KEY="test-key",
    OPENAI_MODEL="gpt-6.1-terra",
    OPENAI_MODEL_SMALL="gpt-6.1-terra",
)
def test_gpt_6_1_terra_uses_low_effort_for_small_jobs_and_default_medium_for_main():
    from django.conf import settings

    assert settings.OPENAI_MODEL == "gpt-6.1-terra"
    assert settings.OPENAI_MODEL_SMALL == "gpt-6.1-terra"

    seen: list[dict] = []

    def fake_post(url, payload, headers, timeout=30.0):
        seen.append(payload)
        return _reply('{"ok": true}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        # Small/fast JSON, vision, and summary jobs send reasoning_effort="none" on gpt-6.1-terra
        ai_text.generate_json("s", "u", schema={"type": "object"}, small=True)
        ai_text.generate_vision_json(
            "s",
            "u",
            image_bytes=b"\xff\xd8\xff",
            content_type="image/jpeg",
            schema={"type": "object"},
            small=True,
        )
        ai_text.generate_summary("s", "u", small=True)
        # Main writing / summary jobs omit reasoning_effort so gpt-6.1-terra uses default medium effort
        ai_text.generate_summary("s", "u", small=False)

    assert [p["model"] for p in seen] == [
        "gpt-6.1-terra",
        "gpt-6.1-terra",
        "gpt-6.1-terra",
        "gpt-6.1-terra",
    ]
    assert seen[0]["reasoning_effort"] == "none"
    assert seen[1]["reasoning_effort"] == "none"
    assert seen[2]["reasoning_effort"] == "none"
    assert "reasoning_effort" not in seen[3]


@override_settings(OPENAI_API_KEY="test-key", OPENAI_MODEL="gpt-6.1-terra")
def test_prompt_cache_key_attached_for_gpt_6_and_omitted_for_legacy_fallback():
    seen: list[dict] = []

    def fake_post(url, payload, headers, timeout=30.0):
        seen.append(payload)
        return _reply('{"answer": "ok", "used_tools": []}')

    with patch("utils.ai_text._post_json", side_effect=fake_post):
        ai_text.chat_with_tools(
            [{"role": "system", "content": "static rules"}, {"role": "user", "content": "hi"}],
            [],
            lambda _n, _a: ("{}", True),
            prompt_cache_key="spark:chat:t42:usr",
        )
        ai_text.generate_json(
            "static system",
            "user",
            schema={"type": "object"},
            models=("gpt-4o-mini",),
            prompt_cache_key="spark:json:test",
        )

    assert seen[0]["model"] == "gpt-6.1-terra"
    assert seen[0]["prompt_cache_key"] == "spark:chat:t42:usr"
    assert seen[1]["model"] == "gpt-4o-mini"
    assert "prompt_cache_key" not in seen[1]
