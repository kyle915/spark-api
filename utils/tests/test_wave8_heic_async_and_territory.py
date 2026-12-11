"""Wave 8 regressions: universal .HEIC vision/PDF normalization, thread_sensitive=False
offloading on heavy AI/WeasyPrint resolvers, compact embedding caps, and territory
scoping on tenantCompetitorMentions / tenantProductRegions."""

from __future__ import annotations

import base64
import inspect
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from recaps import comment_insights, pdf as recap_pdf
from utils import ai_text

_API_ROOT = Path(__file__).resolve().parents[2]


def _make_jpeg_bytes(width: int = 40, height: int = 40) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(180, 90, 45)).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_downscale_image_bytes_always_transcodes_heic_even_when_jpeg_is_larger():
    # Compact synthetic HEIC header (< 60 bytes) — smaller than a re-encoded JPEG,
    # reproducing the exact bug where force_jpeg=False returned raw HEIC bytes.
    fake_heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    assert recap_pdf.detect_image_type(fake_heic) == "heic"

    sample_im = Image.new("RGB", (32, 32), color=(20, 120, 200))

    class _FakeOpened:
        def __enter__(self):
            return sample_im

        def __exit__(self, *args):
            return False

    with (
        patch.object(recap_pdf, "register_heif_opener"),
        patch.object(recap_pdf.Image, "open", return_value=_FakeOpened()),
    ):
        result = recap_pdf.downscale_image_bytes(fake_heic, max_dim=960, quality=75, force_jpeg=False)

    assert result.startswith(b"\xff\xd8\xff")
    assert len(result) > len(fake_heic)


def test_normalize_vision_image_transcodes_heic_and_fixes_mime():
    fake_heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    jpeg = _make_jpeg_bytes()

    with patch("recaps.pdf.downscale_image_bytes", return_value=jpeg) as mock_downscale:
        out_bytes, mime = ai_text._normalize_vision_image(fake_heic, "image/heic")

    assert mock_downscale.called
    assert mock_downscale.call_args.kwargs.get("force_jpeg") is True
    assert out_bytes == jpeg
    assert mime == "image/jpeg"


def test_generate_vision_and_multi_vision_send_jpeg_data_url_for_heic(monkeypatch):
    fake_heic = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
    jpeg = _make_jpeg_bytes()
    expected_b64 = base64.b64encode(jpeg).decode("ascii")
    captured: list[dict] = []

    def _fake_post(url, payload, headers, timeout=30.0):
        captured.append(payload)
        if url == ai_text.OPENAI_RESPONSES_URL:
            return {"output_text": '{"ok": true}', "usage": {}}
        return {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {},
        }

    monkeypatch.setattr(ai_text, "_auth_headers", lambda **_kw: {"Authorization": "Bearer test"})
    monkeypatch.setattr(ai_text, "_post_json_with_tier", _fake_post)
    monkeypatch.setattr(ai_text, "_log_usage", lambda *_a, **_kw: None)

    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ok"],
        "properties": {"ok": {"type": "boolean"}},
    }

    with patch("recaps.pdf.downscale_image_bytes", return_value=jpeg):
        res_single = ai_text.generate_vision_json(
            "sys",
            "usr",
            image_bytes=fake_heic,
            content_type="image/heic",
            schema=schema,
        )
        res_multi = ai_text.generate_multi_vision_json(
            "sys",
            "usr",
            images=[(fake_heic, "image/heic"), (jpeg, "application/octet-stream")],
            schema=schema,
        )

    assert res_single == {"ok": True}
    assert res_multi == {"ok": True}
    assert len(captured) == 2

    single_url = captured[0]["messages"][1]["content"][1]["image_url"]["url"]
    assert single_url == f"data:image/jpeg;base64,{expected_b64}"

    multi_blocks = captured[1]["input"][0]["content"][1:]
    assert len(multi_blocks) == 2
    for block in multi_blocks:
        assert block["image_url"] == f"data:image/jpeg;base64,{expected_b64}"


def test_heavy_resolvers_use_thread_sensitive_false_and_fresh_db_connection():
    for rel in (
        "recaps/comment_insights.py",
        "brand_insights/schema.py",
        "recaps/client_deck_schema.py",
    ):
        src = (_API_ROOT / rel).read_text(encoding="utf-8")
        assert "thread_sensitive=False" in src, rel
        assert "fresh_db_connection" in src, rel


def test_comment_insight_graphql_queries_expose_optional_states_and_chains():
    mentions_sig = inspect.signature(comment_insights.CommentInsightQueries.tenant_competitor_mentions)
    regions_sig = inspect.signature(comment_insights.CommentInsightQueries.tenant_product_regions)
    for sig in (mentions_sig, regions_sig):
        assert "states" in sig.parameters
        assert sig.parameters["states"].default is None
        assert "chains" in sig.parameters
        assert sig.parameters["chains"].default is None


def test_live_embedding_request_paths_use_compact_batch_and_tight_timeouts():
    photo_src = (_API_ROOT / "photo_library/search.py").read_text(encoding="utf-8")
    amb_src = (_API_ROOT / "ambassadors/services.py").read_text(encoding="utf-8")
    voice_src = (_API_ROOT / "recaps/voice_intelligence.py").read_text(encoding="utf-8")

    assert "missing_texts[:32], dimensions=512, timeout=4.5" in photo_src
    assert "timeout=4.0" in photo_src
    assert "miss_txt[:32], dimensions=512, timeout=4.5" in amb_src
    assert "timeout=4.0" in amb_src
    assert "miss_txt[:32], dimensions=512, timeout=4.5" in voice_src
