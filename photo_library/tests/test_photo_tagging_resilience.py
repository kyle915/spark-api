"""Resilience tests for photo_library tagging & photo_picks image opening.

Covers the Cloud Run HTTP 503 failure modes:
  * oversized GCS blobs rejected via metadata before downloading bytes;
  * oversized downloads & oversized pixel dimensions rejected before full load;
  * single-pass PIL JPEG encoding closes images before OpenAI network I/O;
  * crash-quarantine checkpoint leaves a poison photo marked ``unreadable``
    (``decode_crash``) if a native crash/OOM kills the worker mid-decode,
    while still leaving zero rows behind on transient ``AiUnavailable``;
  * ``TagRecapPhotosView`` clamps ``max_seconds`` (<=120) and ``max_files`` (<=200).
"""

from __future__ import annotations

import json
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory, override_settings
from django.utils import timezone
from PIL import Image, ImageDraw

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from photo_library.cron import CRON_MAX_FILES, CRON_MAX_SECONDS, TagRecapPhotosView
from photo_library.models import RecapPhotoTag
from photo_library.tagging import tag_pending_photos
from recaps import models as recap_models
from recaps.photo_picks import (
    MAX_OPEN_IMAGE_PIXELS,
    MAX_PHOTO_BLOB_BYTES,
    _encode_vision_jpeg,
    _open,
)
from utils.ai_text import AiUnavailable


def _sample_jpeg(seed: int = 3, size=(1600, 1200)) -> bytes:
    im = Image.new("RGB", size, (seed * 31 % 255, seed * 73 % 255, seed * 47 % 255))
    draw = ImageDraw.Draw(im)
    draw.rectangle([40, 40, 400, 300], fill=(220, 110, 40))
    out = BytesIO()
    im.save(out, format="JPEG", quality=85)
    im.close()
    return out.getvalue()


def _vision_reply() -> dict:
    return {
        "kind": "sampling",
        "sharp": True,
        "wellLit": True,
        "productVisible": True,
        "brandingVisible": True,
        "usefulness": 84,
        "caption": "Sampling table set up by the cooler aisle",
        "shows": ["product_on_table"],
        "products": [],
        "peoplePresent": False,
        "crowdSize": "none",
        "setting": "indoor_store",
        "issues": [],
    }


# ─── Non-DB unit tests ──────────────────────────────────────────────


def test_open_skips_oversized_gcs_blob_without_downloading_bytes(settings):
    settings.GS_BUCKET_NAME = "spark-test-bucket"
    fake_meta = SimpleNamespace(size=MAX_PHOTO_BLOB_BYTES + 1024)
    fake_bucket = MagicMock()
    fake_bucket.get_blob.return_value = fake_meta
    fake_client = MagicMock()
    fake_client.bucket.return_value = fake_bucket

    recap_file = SimpleNamespace(url="recap_files/huge-video.jpg")
    with patch("utils.gcs.get_gcs_client", return_value=fake_client):
        data, image = _open(recap_file)

    assert data == b"__oversized__"
    assert image is None
    fake_bucket.get_blob.assert_called_once_with("recap_files/huge-video.jpg")
    fake_bucket.blob.assert_not_called()


def test_open_rejects_oversized_downloaded_payload():
    recap_file = SimpleNamespace(url="recap_files/giant.jpg")
    huge = b"\xff\xd8\xff" + (b"0" * MAX_PHOTO_BLOB_BYTES)
    with patch("utils.gcs.download_blob_bytes", side_effect=lambda _n: huge):
        data, image = _open(recap_file)
    assert data == b"__oversized__"
    assert image is None


def test_open_rejects_oversized_pixel_dimensions_before_loading():
    recap_file = SimpleNamespace(url="recap_files/bomb.png")
    fake_im = MagicMock()
    fake_im.size = (10_000, 6_000)  # 60 MP > MAX_OPEN_IMAGE_PIXELS (50 MP)
    assert 10_000 * 6_000 > MAX_OPEN_IMAGE_PIXELS

    with (
        patch("utils.gcs.download_blob_bytes", side_effect=lambda _n: b"fake-bytes"),
        patch("PIL.Image.open", return_value=fake_im),
    ):
        data, image = _open(recap_file)

    assert data == b"fake-bytes"
    assert image is None
    fake_im.load.assert_not_called()
    fake_im.close.assert_called_once()


def test_encode_vision_jpeg_downscales_and_converts_rgba_single_pass():
    im = Image.new("RGBA", (2400, 1800), (40, 120, 200, 255))
    try:
        encoded = _encode_vision_jpeg(im, max_dim=1024, quality=72)
    finally:
        im.close()

    assert encoded.startswith(b"\xff\xd8\xff")
    with Image.open(BytesIO(encoded)) as decoded:
        assert decoded.mode == "RGB"
        assert max(decoded.size) == 1024
        assert decoded.size == (1024, 768)


@override_settings(INTERNAL_CRON_SECRET="tag-secret")
def test_tag_recap_photos_cron_clamps_max_seconds_and_max_files():
    rf = RequestFactory()
    captured: list[tuple] = []

    def _fake_call_command(name, *args, **_kwargs):
        captured.append((name, list(args)))

    from contextlib import contextmanager

    @contextmanager
    def _acquired(_name: str):
        yield True

    with (
        patch("photo_library.cron.cron_advisory_lock", _acquired),
        patch("photo_library.cron.call_command", side_effect=_fake_call_command),
    ):
        # Scheduled workflow on main sends max_seconds=240; view must clamp to 120.
        resp = TagRecapPhotosView.as_view()(
            rf.post(
                "/internal/cron/tag-recap-photos",
                {"dry_run": "false", "max_calls": "100", "max_seconds": "240", "max_files": "999"},
                HTTP_X_CRON_SECRET="tag-secret",
            )
        )
        assert resp.status_code == 200
        assert json.loads(resp.content)["dry_run"] is False

        # Omitting max_seconds / max_files applies the safe defaults.
        resp_default = TagRecapPhotosView.as_view()(
            rf.post(
                "/internal/cron/tag-recap-photos",
                {"dry_run": "true"},
                HTTP_X_CRON_SECRET="tag-secret",
            )
        )
        assert resp_default.status_code == 200

    assert captured[0][0] == "tag_recap_photos"
    args0 = captured[0][1]
    assert "--apply" in args0
    assert args0[args0.index("--max-seconds") + 1] == str(CRON_MAX_SECONDS)
    assert args0[args0.index("--max-files") + 1] == str(CRON_MAX_FILES)

    args1 = captured[1][1]
    assert "--apply" not in args1
    assert args1[args1.index("--max-seconds") + 1] == str(CRON_MAX_SECONDS)
    assert args1[args1.index("--max-files") + 1] == str(CRON_MAX_FILES)


# ─── Postgres DB integration tests ──────────────────────────────────


@pytest.mark.django_db(transaction=True)
class TestPhotoTaggingResilienceDb(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        settings.OPENAI_API_KEY = "test-key"
        settings.GS_BUCKET_NAME = "spark-test-bucket"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Photo Resilience Brand")
        ba_user = self.create_user(
            username="resilience-ba",
            email="resilience-ba@test.com",
            role=self.roles["ambassador"],
            first_name="Alex",
            last_name="Taylor",
        )
        self.ba = self.create_ambassador(ba_user)
        self.et = event_models.EventType.objects.create(
            name="Sampling",
            slug="photo-resilience-sampling",
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.tpl = recap_models.CustomRecapTemplate.objects.create(
            name="Standard Recap",
            event_type=self.et,
            tenant=self.tenant,
            created_by=self.sys,
        )
        self.file_type = recap_models.FileType.objects.create(
            name="image", created_by=self.sys
        )
        self.category = recap_models.FileRecapCategory.objects.create(
            name="Sampling photos", tenant=self.tenant, created_by=self.sys
        )
        when = timezone.make_aware(datetime(2026, 12, 10, 12))
        self.event = event_models.Event.objects.create(
            name="Resilience Event",
            tenant=self.tenant,
            address="100 Main St, Phoenix, AZ",
            date=when,
            event_type=self.et,
            created_by=self.sys,
            updated_by=self.sys,
        )
        self.recap = recap_models.CustomRecap.objects.create(
            name="Resilience Recap",
            approved=True,
            submitted_at=when,
            event=self.event,
            tenant=self.tenant,
            custom_recap_template=self.tpl,
            ambassador=self.ba,
            created_by=self.sys,
        )

    def _add_file(self, name: str) -> recap_models.CustomRecapFile:
        return recap_models.CustomRecapFile.objects.create(
            name=name,
            url=f"recap_files/{name}",
            custom_recap=self.recap,
            file_type=self.file_type,
            file_recap_category=self.category,
            created_by=self.sys,
        )

    def test_poison_file_crash_is_quarantined_and_next_run_skips_it(self):
        poison = self._add_file("poison.jpg")
        healthy = self._add_file("healthy.jpg")
        healthy_bytes = _sample_jpeg(seed=9)

        opened_ids: list[int] = []
        opened_images: list[Image.Image] = []

        def _crashing_open(recap_file):
            opened_ids.append(recap_file.id)
            if recap_file.id == poison.id:
                # Simulates an uncatchable container OOM (SIGKILL) / libheif SIGSEGV.
                raise SystemExit(137)
            im = Image.open(BytesIO(healthy_bytes))
            im.load()
            opened_images.append(im)
            return healthy_bytes, im

        def _vision(_sys, _user, **kwargs):
            # PIL image must already be closed before OpenAI network I/O begins.
            assert opened_images, "expected healthy image to have been opened"
            with pytest.raises(ValueError, match="closed image"):
                _ = opened_images[-1].im
            assert kwargs.get("timeout") == 25.0
            assert kwargs.get("deadline") is not None
            return _vision_reply()

        with (
            patch("recaps.photo_picks._open", side_effect=_crashing_open),
            patch("photo_library.tagging.generate_vision_json", side_effect=_vision),
        ):
            with pytest.raises(SystemExit):
                tag_pending_photos(dry_run=False, tenant_id=self.tenant.id)

        # Poison file is already quarantined in Postgres even though the worker crashed.
        poison_tag = RecapPhotoTag.objects.get(custom_recap_file=poison)
        assert poison_tag.status == RecapPhotoTag.STATUS_UNREADABLE
        assert poison_tag.excluded_reason == "decode_crash"

        # Next cron tick skips poison.jpg completely and tags healthy.jpg cleanly.
        opened_ids.clear()
        with (
            patch("recaps.photo_picks._open", side_effect=_crashing_open),
            patch("photo_library.tagging.generate_vision_json", side_effect=_vision),
        ):
            report = tag_pending_photos(dry_run=False, tenant_id=self.tenant.id)

        assert opened_ids == [healthy.id]
        assert report["tagged"] == 1
        assert report["errors"] == 0
        healthy_tag = RecapPhotoTag.objects.get(custom_recap_file=healthy)
        assert healthy_tag.status == RecapPhotoTag.STATUS_TAGGED
        assert healthy_tag.origin == "vision"

    def test_checkpoint_is_removed_before_ai_unavailable_so_photo_retries_later(self):
        photo = self._add_file("retry-me.jpg")
        jpg = _sample_jpeg(seed=11)

        with (
            patch("utils.gcs.download_blob_bytes", side_effect=lambda _n: jpg),
            patch(
                "photo_library.tagging.generate_vision_json",
                side_effect=AiUnavailable("temporary outage"),
            ),
        ):
            report = tag_pending_photos(dry_run=False, tenant_id=self.tenant.id)

        assert report["stopped"] == "ai_unavailable"
        assert not RecapPhotoTag.objects.filter(custom_recap_file=photo).exists()
