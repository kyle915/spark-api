"""Coverage for the on-demand recap photo thumbnail endpoint."""

import io

import pytest
from PIL import Image

from utils import thumb_views
from utils.thumb_views import _is_non_image_blob


def _jpeg_bytes(width=1200, height=800) -> bytes:
    img = Image.new("RGB", (width, height), (90, 120, 40))
    out = io.BytesIO()
    img.save(out, format="JPEG")
    return out.getvalue()


def _jpeg_with_orientation(orientation, width=2000, height=1000) -> bytes:
    """A JPEG whose pixels are stored one way but tagged to display rotated.
    Orientation 6 = "rotate 90° for display", so a 2000x1000 landscape source
    should DISPLAY as 1000x2000 portrait."""
    img = Image.new("RGB", (width, height), (90, 120, 40))
    exif = img.getexif()
    exif[0x0112] = orientation  # 0x0112 = EXIF Orientation tag
    out = io.BytesIO()
    img.save(out, format="JPEG", exif=exif)
    return out.getvalue()


def _rgba_png_bytes(width=1200, height=800) -> bytes:
    img = Image.new("RGBA", (width, height), (90, 120, 40, 128))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


@pytest.fixture
def gcs(monkeypatch):
    """In-memory stand-in for the GCS helpers the view uses."""
    from django.core.cache import cache

    cache.clear()
    store: dict[str, bytes] = {"recaps/photo.jpg": _jpeg_bytes()}
    content_types: dict[str, str] = {}

    def fake_upload(name, data, content_type="", **_kwargs):
        store[name] = data
        content_types[name] = content_type

    monkeypatch.setattr(
        thumb_views, "blob_exists", lambda name: name in store
    )
    monkeypatch.setattr(
        thumb_views, "download_blob_bytes", lambda name: store.get(name)
    )
    monkeypatch.setattr(thumb_views, "upload_bytes", fake_upload)
    monkeypatch.setattr(
        thumb_views, "public_url", lambda name: f"https://gcs/{name}"
    )
    store_meta = {"store": store, "content_types": content_types}
    _ = store_meta
    return store


class TestNonImageDetection:
    def test_recap_pdf_path_and_magic(self):
        blob = (
            "recaps/pdfs/custom-01a00c6a-0960-7074-a5a5-d4f0f6dd1a76"
            "-20260816212122.pdf"
        )
        assert _is_non_image_blob(blob) is True
        assert _is_non_image_blob("recaps/photos/mystery", b"%PDF-1.4 x") is True
        assert _is_non_image_blob("recaps/notes.csv") is True
        assert _is_non_image_blob("recaps/photo.jpg") is False
        assert _is_non_image_blob("recaps/photo.heic") is False
        assert _is_non_image_blob("recaps/photos/mystery") is False


@pytest.mark.django_db
class TestThumbEndpoint:
    URL = "/api/public/img/thumb"

    def test_generates_resizes_and_redirects(self, client, gcs):
        resp = client.get(self.URL, {"path": "recaps/photo.jpg", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/thumbs/w400/recaps/photo.jpg.webp"
        assert resp["Cache-Control"] == "public, max-age=31536000, immutable"
        assert "Accept" in [v.strip() for v in resp["Vary"].split(",")]
        thumb = Image.open(
            io.BytesIO(gcs["thumbs/w400/recaps/photo.jpg.webp"])
        )
        assert thumb.format == "WEBP"
        assert thumb.width == 400
        # Aspect ratio preserved (1200x800 → 400x266ish).
        assert 260 <= thumb.height <= 270

    def test_applies_exif_orientation(self, client, gcs):
        # A 2000x1000 landscape source tagged orientation=6 should DISPLAY as
        # 1000x2000 portrait. The thumbnail must bake that rotation in, not
        # resize the raw sideways pixels (the "sideways in the grid" bug).
        gcs["recaps/rotated.jpg"] = _jpeg_with_orientation(6, 2000, 1000)
        resp = client.get(self.URL, {"path": "recaps/rotated.jpg", "w": "400"})
        assert resp.status_code == 302
        thumb = Image.open(
            io.BytesIO(gcs["thumbs/w400/recaps/rotated.jpg.webp"])
        )
        assert thumb.format == "WEBP"
        # Corrected orientation → portrait 400x800, not sideways 400x200.
        assert thumb.width == 400
        assert thumb.height == 800

    def test_existing_thumb_skips_regeneration(self, client, gcs, monkeypatch):
        gcs["thumbs/w400/recaps/photo.jpg.webp"] = b"cached"

        def boom(name):  # download must never be called
            raise AssertionError("regenerated despite cached thumb")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        resp = client.get(self.URL, {"path": "recaps/photo.jpg", "w": "400"})
        assert resp.status_code == 302
        assert "thumbs/w400" in resp["Location"]

    def test_accepts_full_public_url_and_clamps_width(self, client, gcs):
        resp = client.get(
            self.URL,
            {
                "path": "https://storage.googleapis.com/bucket/recaps/photo.jpg",
                "w": "9999",  # not whitelisted → clamps to 400
            },
        )
        assert resp.status_code == 302
        assert "thumbs/w400" in resp["Location"]

    def test_pdf_is_skipped_without_pillow(self, client, gcs, monkeypatch, caplog):
        blob = (
            "recaps/pdfs/custom-01a00c6a-0960-7074-a5a5-d4f0f6dd1a76"
            "-20260816212122.pdf"
        )
        gcs[blob] = b"%PDF-1.4 recap document"

        def boom(name):
            raise AssertionError(f"downloaded non-image blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        with caplog.at_level("ERROR"):
            resp = client.get(self.URL, {"path": blob, "w": "400"})
        assert resp.status_code == 404
        assert f"thumbs/w400/{blob}.webp" not in gcs
        assert "Thumb generation failed" not in caplog.text

    def test_pdf_magic_bytes_skip_misnamed_blob(self, client, gcs, caplog):
        # No extension → no guessed content-type; skip is from %PDF magic.
        gcs["recaps/photos/mystery"] = b"%PDF-1.4 not an image"
        with caplog.at_level("ERROR"):
            resp = client.get(
                self.URL, {"path": "recaps/photos/mystery", "w": "400"}
            )
        assert resp.status_code == 404
        assert "thumbs/w400/recaps/photos/mystery.webp" not in gcs
        assert "Thumb generation failed" not in caplog.text

    def test_non_image_content_type_is_skipped(self, client, gcs, monkeypatch):
        gcs["recaps/notes.csv"] = b"name,cans\nA,2"

        def boom(name):
            raise AssertionError(f"downloaded non-image blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        resp = client.get(self.URL, {"path": "recaps/notes.csv", "w": "400"})
        assert resp.status_code == 404

    def test_heic_redirects_to_sibling_thumb_without_pillow(
        self, client, gcs, monkeypatch
    ):
        gcs["recaps/IMG_1.heic"] = b"fake-heic-bytes"
        gcs["recaps/IMG_1.jpg"] = _jpeg_bytes()
        gcs["thumbs/w400/recaps/IMG_1.jpg.webp"] = b"cached-sibling-thumb"

        def boom(name):
            raise AssertionError(f"must not download HEIC blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        resp = client.get(self.URL, {"path": "recaps/IMG_1.heic", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/thumbs/w400/recaps/IMG_1.jpg.webp"

    def test_heic_redirects_to_sibling_public_url_when_thumb_missing(
        self, client, gcs, monkeypatch
    ):
        gcs["recaps/IMG_2.heic"] = b"fake-heic-bytes"
        gcs["recaps/IMG_2.jpg"] = _jpeg_bytes()

        def boom(name):
            raise AssertionError(f"must not download HEIC blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        resp = client.get(self.URL, {"path": "recaps/IMG_2.heic", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/recaps/IMG_2.jpg"

    def test_heic_without_sibling_skips_pillow(self, client, gcs, monkeypatch):
        gcs["recaps/lonely.heic"] = b"fake-heic-bytes"

        def boom(name):
            raise AssertionError(f"must not download HEIC blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        resp = client.get(self.URL, {"path": "recaps/lonely.heic", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/recaps/lonely.heic"

    def test_small_original_is_not_upscaled(self, client, gcs):
        gcs["recaps/tiny.jpg"] = _jpeg_bytes(width=200, height=150)
        resp = client.get(self.URL, {"path": "recaps/tiny.jpg", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/recaps/tiny.jpg"

    def test_bad_paths_rejected(self, client, gcs):
        assert client.get(self.URL, {"path": ""}).status_code == 400
        assert (
            client.get(
                self.URL, {"path": "thumbs/w400/recaps/photo.jpg.webp"}
            ).status_code
            == 400
        )

    def test_jpg_fallback_via_query_param_and_accept_header(self, client, gcs):
        resp_q = client.get(
            self.URL, {"path": "recaps/photo.jpg", "w": "400", "format": "jpg"}
        )
        assert resp_q.status_code == 302
        assert resp_q["Location"] == "https://gcs/thumbs/w400/recaps/photo.jpg.jpg"
        jpg_thumb = Image.open(io.BytesIO(gcs["thumbs/w400/recaps/photo.jpg.jpg"]))
        assert jpg_thumb.format == "JPEG"
        assert jpg_thumb.width == 400

        # Legacy non-WebP Accept header also gets JPEG.
        gcs["recaps/legacy.jpg"] = _jpeg_bytes()
        resp_h = client.get(
            self.URL,
            {"path": "recaps/legacy.jpg", "w": "400"},
            HTTP_ACCEPT="image/jpeg, image/png",
        )
        assert resp_h.status_code == 302
        assert resp_h["Location"] == "https://gcs/thumbs/w400/recaps/legacy.jpg.jpg"
        assert "Accept" in [v.strip() for v in resp_h["Vary"].split(",")]

    def test_rgba_png_preserves_alpha_in_webp(self, client, gcs):
        gcs["products/logo.png"] = _rgba_png_bytes()
        resp = client.get(self.URL, {"path": "products/logo.png", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/thumbs/w400/products/logo.png.webp"
        thumb = Image.open(io.BytesIO(gcs["thumbs/w400/products/logo.png.webp"]))
        assert thumb.format == "WEBP"
        assert "A" in thumb.mode

    def test_webp_upload_uses_image_webp_and_quality_80(self, client, monkeypatch):
        store = {"recaps/q.jpg": _jpeg_bytes()}
        seen_ctypes = {}

        def fake_upload(name, data, content_type=""):
            store[name] = data
            seen_ctypes[name] = content_type

        monkeypatch.setattr(thumb_views, "blob_exists", lambda name: name in store)
        monkeypatch.setattr(thumb_views, "download_blob_bytes", lambda name: store.get(name))
        monkeypatch.setattr(thumb_views, "upload_bytes", fake_upload)
        monkeypatch.setattr(thumb_views, "public_url", lambda name: f"https://gcs/{name}")

        assert thumb_views._WEBP_QUALITY == 80
        resp = client.get(self.URL, {"path": "recaps/q.jpg", "w": "400"})
        assert resp.status_code == 302
        assert seen_ctypes["thumbs/w400/recaps/q.jpg.webp"] == "image/webp"

    def test_webp_failure_falls_back_to_existing_jpg_or_original(
        self, client, gcs, monkeypatch
    ):
        # 1. Existing .jpg thumb survives when WebP encoding fails.
        gcs["thumbs/w400/recaps/photo.jpg.jpg"] = b"legacy-jpg-thumb"

        def boom_webp(_img):
            raise RuntimeError("webp encode boom")

        monkeypatch.setattr(thumb_views, "_encode_webp", boom_webp)
        resp = client.get(self.URL, {"path": "recaps/photo.jpg", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/thumbs/w400/recaps/photo.jpg.jpg"

        # 2. If no .jpg thumb exists either, falls back to original blob URL.
        gcs["recaps/other.jpg"] = _jpeg_bytes()
        resp2 = client.get(self.URL, {"path": "recaps/other.jpg", "w": "400"})
        assert resp2.status_code == 302
        assert resp2["Location"] == "https://gcs/recaps/other.jpg"

    def test_private_media_preserves_private_cache_and_referrer(
        self, client, gcs, monkeypatch, settings
    ):
        settings.PRIVATE_MEDIA_ENABLED = True
        settings.GS_BUCKET_NAME = "bkt"
        monkeypatch.setattr(
            thumb_views,
            "serve_url",
            lambda blob: (f"https://signed/{blob}", 900),
        )
        from utils import private_media

        tok = private_media.mint_token("recaps/photo.jpg")
        resp = client.get(
            self.URL,
            {"path": f"https://api.test/api/public/media/o/{tok}/photo.jpg", "w": "400"},
        )
        assert resp.status_code == 302
        assert resp["Location"] == "https://signed/thumbs/w400/recaps/photo.jpg.webp"
        assert resp["Cache-Control"] == "private, max-age=900"
        assert resp["Referrer-Policy"] == "no-referrer"
        assert "Accept" in [v.strip() for v in resp["Vary"].split(",")]

    def test_missing_jpg_sibling_self_heals_from_uppercase_heic_inline_and_under_cloud_tasks(
        self, client, gcs, monkeypatch
    ):
        from utils import cloud_tasks

        # Simulate a historic Liquid Death / iPhone .HEIC upload whose `.jpg`
        # sibling was never materialized, requested via rewritten `displayUrl`.
        gcs["recaps/IMG_99.HEIC"] = b"raw-heic-payload"
        monkeypatch.setattr(
            thumb_views,
            "convert_heic_bytes_to_jpg",
            lambda data: _jpeg_bytes(1200, 800) if data == b"raw-heic-payload" else None,
        )
        # Even when Cloud Tasks is enabled (production Cloud Run), a missing `.jpg`
        # backed by an existing `.HEIC` must self-heal immediately instead of 302ing
        # to a 404 `.jpg`.
        monkeypatch.setattr(cloud_tasks, "_is_enabled", lambda: True)

        resp = client.get(self.URL, {"path": "recaps/IMG_99.jpg", "w": "400"})
        assert resp.status_code == 302
        assert resp["Location"] == "https://gcs/thumbs/w400/recaps/IMG_99.jpg.webp"
        assert "recaps/IMG_99.jpg" in gcs
        assert "thumbs/w400/recaps/IMG_99.jpg.webp" in gcs
        assert "thumbs/w800/recaps/IMG_99.jpg.webp" in gcs

    def test_url_encoded_spaces_and_hash_in_public_url_resolve_to_real_blob(
        self, client, gcs
    ):
        gcs["recaps/Kroger #342 Table Setup (1).jpg"] = _jpeg_bytes()
        resp = client.get(
            self.URL,
            {
                "path": "https://storage.googleapis.com/bucket/recaps/Kroger%20%23342%20Table%20Setup%20(1).jpg",
                "w": "400",
            },
        )
        assert resp.status_code == 302
        from urllib.parse import unquote

        assert " " not in resp["Location"]
        assert (
            unquote(resp["Location"])
            == "https://gcs/thumbs/w400/recaps/Kroger #342 Table Setup (1).jpg.webp"
        )
        assert "thumbs/w400/recaps/Kroger #342 Table Setup (1).jpg.webp" in gcs


class TestThumbSelfHealPureUnit:
    """Fast non-DB unit tests verifying on-demand HEIC→JPG healing and URL decoding."""

    def test_resolve_thumb_heals_missing_jpg_from_heic_even_with_cloud_tasks(
        self, gcs, monkeypatch
    ):
        from utils import cloud_tasks

        gcs["recaps/IMG_42.HEIC"] = b"heic-raw"
        monkeypatch.setattr(
            thumb_views,
            "convert_heic_bytes_to_jpg",
            lambda data: _jpeg_bytes(1200, 800) if data == b"heic-raw" else None,
        )
        monkeypatch.setattr(cloud_tasks, "_is_enabled", lambda: True)

        target = thumb_views.resolve_thumb_blob("recaps/IMG_42.jpg", 400)
        assert target == "thumbs/w400/recaps/IMG_42.jpg.webp"
        assert "recaps/IMG_42.jpg" in gcs
        assert "thumbs/w400/recaps/IMG_42.jpg.webp" in gcs
        assert "thumbs/w800/recaps/IMG_42.jpg.webp" in gcs

    def test_heic_path_without_sibling_still_skips_inline_download(
        self, gcs, monkeypatch
    ):
        gcs["recaps/direct.heic"] = b"heic-raw"

        def boom(name):
            raise AssertionError(f"must not download HEIC blob {name}")

        monkeypatch.setattr(thumb_views, "download_blob_bytes", boom)
        assert thumb_views.resolve_thumb_blob("recaps/direct.heic", 400) == "recaps/direct.heic"

    def test_resolve_requested_blob_unquotes_spaces_and_hash(self):
        blob, status = thumb_views.resolve_requested_blob(
            "https://storage.googleapis.com/bucket/recaps/Kroger%20%23342%20Photo%20(1).jpg"
        )
        assert status == 200
        assert blob == "recaps/Kroger #342 Photo (1).jpg"
