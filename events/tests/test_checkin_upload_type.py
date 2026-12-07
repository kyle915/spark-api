"""Walk-up upload-url content types and field-BA walk-up burst/size safety.

Android Chrome reports a lot of gallery photos as ``application/octet-stream``.
The signed PUT must use the type the browser will actually send, so the
allowlist accepts that string instead of rewriting it.

Also pins the R3 security hardening guarantees for field BAs:
- ``POST /api/public/checkin/<code>/upload-url`` + photo-check + voice-transcribe
  remain unaffected by the 15MB ``DATA_UPLOAD_MAX_MEMORY_SIZE`` cap.
- Shared store/festival Wi-Fi NAT bursts (>120 req/min) on
  ``/api/public/checkin/`` do not hit HTTP 429 under the ``checkin`` tier.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client as DjangoClient
from django.urls import reverse
from django.utils import timezone

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.checkin_tokens import make_checkin_session_token
from events.checkin_views import checkin_upload_content_type


def test_jpeg_and_heic_still_sign():
    assert checkin_upload_content_type("image/jpeg") == "image/jpeg"
    assert checkin_upload_content_type(" image/heic ") == "image/heic"
    assert checkin_upload_content_type("image/heic-sequence") == "image/heic-sequence"


def test_android_octet_stream_is_accepted_as_sent():
    assert (
        checkin_upload_content_type("application/octet-stream")
        == "application/octet-stream"
    )


def test_non_media_is_rejected():
    assert checkin_upload_content_type("text/html") is None
    assert checkin_upload_content_type("application/javascript") is None
    assert checkin_upload_content_type("") is None


@pytest.mark.django_db(transaction=True)
class TestWalkupCheckinHardeningCompatibility(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from events.checkin_views import reset_checkin_rate_limits

        reset_checkin_rate_limits()
        settings.ABUSE_GUARDRAILS_ENABLED = True
        settings.ABUSE_HTTP_RATE_LIMIT_ENABLED = True
        settings.ABUSE_TRUSTED_PROXY_COUNT = 1
        settings.DEBUG = False

        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Walkup Safety Tenant")
        ba_user = self.create_user(
            username="ba-walkup-safety@test.com",
            email="ba-walkup-safety@test.com",
            role=self.roles["ambassador"],
        )
        self.ba = self.create_ambassador(ba_user)
        self.event = self.create_event(
            name="Walkup Safety Store",
            tenant=self.tenant,
            address="100 Main St",
            date=timezone.now(),
        )
        self.event.walkup_code = "CK-SAFE1"
        self.event.save(update_fields=["walkup_code"])
        self.token = make_checkin_session_token(self.event.id, self.ba.id)
        self.client = DjangoClient()
        yield
        reset_checkin_rate_limits()

    def test_upload_url_burst_over_120_rpm_and_photo_voice_unaffected_by_15mb_cap(self):
        upload_url = reverse("events.public_checkin_upload_url", kwargs={"code": self.event.walkup_code})
        photo_check_url = reverse("events.public_checkin_photo_check", kwargs={"code": self.event.walkup_code})
        voice_url = reverse("events.public_checkin_voice_transcribe", kwargs={"code": self.event.walkup_code})

        # 1) 130 photo/video signed upload-url calls in a burst from one Wi-Fi NAT IP
        # must all succeed (no HTTP 429 from rate_limit_middleware).
        with patch("utils.gcs.generate_upload_url", return_value="https://storage.googleapis.com/signed-put") as gen:
            for i in range(130):
                ctype = "video/mp4" if i % 10 == 0 else "image/jpeg"
                ext = "mp4" if ctype == "video/mp4" else "jpg"
                resp = self.client.post(
                    upload_url,
                    data=json.dumps({
                        "session": self.token,
                        "filename": f"photo-{i}.{ext}",
                        "contentType": ctype,
                    }),
                    content_type="application/json",
                    HTTP_X_FORWARDED_FOR="203.0.113.50",
                    HTTP_X_Forwarded_Proto="https",
                )
                assert resp.status_code == 200, (i, resp.status_code, resp.content)
                data = resp.json()
                assert data["uploadUrl"] == "https://storage.googleapis.com/signed-put"
                assert data["blobName"].startswith(f"recap_files/checkin/{self.event.uuid}/")
                assert "camera=(self)" in resp.headers.get("Permissions-Policy", "")
                assert "microphone=(self)" in resp.headers.get("Permissions-Policy", "")
                assert "geolocation=(self)" in resp.headers.get("Permissions-Policy", "")
            assert gen.call_count == 130

        # 2) photo-check (base64 JSON well under 15MB) works cleanly
        with patch(
            "events.checkin_views.classify_photo",
            return_value={"available": True, "bucket": "shelf", "emptyShelf": False, "message": "Looks good"},
        ):
            pc_resp = self.client.post(
                photo_check_url,
                data=json.dumps({
                    "session": self.token,
                    "contentType": "image/jpeg",
                    "imageBase64": "AQID",
                }),
                content_type="application/json",
                HTTP_X_FORWARDED_FOR="203.0.113.50",
            )
            assert pc_resp.status_code == 200, pc_resp.content

        # 3) voice-transcribe multipart upload (<= 10MB VOICE_AUDIO_MAX_BYTES) works under 15MB cap
        audio = SimpleUploadedFile("shift.webm", b"\x1a\x45\xdf\xa3" * 1024, content_type="audio/webm")
        with (
            patch("utils.ai_text.transcribe_audio", return_value="Sampled forty people."),
            patch("events.checkin_views.structure_transcript", return_value={"available": True, "fills": [], "values": [], "filledCount": 0}),
        ):
            v_resp = self.client.post(
                voice_url,
                data={"session": self.token, "audio": audio},
                HTTP_X_FORWARDED_FOR="203.0.113.50",
            )
            assert v_resp.status_code == 200, v_resp.content

    def test_upload_photo_relay_fallback_saves_to_gcs_and_enforces_limits(self):
        relay_url = reverse(
            "events.public_checkin_upload_photo",
            kwargs={"code": self.event.walkup_code},
        )
        photo = SimpleUploadedFile(
            "shelf.jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 512, content_type="image/jpeg"
        )
        with patch("utils.gcs.upload_bytes") as upload_bytes:
            resp = self.client.post(
                relay_url,
                data={
                    "session": self.token,
                    "filename": "shelf.jpg",
                    "contentType": "image/jpeg",
                    "file": photo,
                },
                HTTP_X_FORWARDED_FOR="203.0.113.51",
            )
            assert resp.status_code == 200, resp.content
            payload = resp.json()
            assert payload["relay"] is True
            assert payload["blobName"].startswith(f"recap_files/checkin/{self.event.uuid}/")
            assert upload_bytes.call_count == 1
            blob_arg, bytes_arg = upload_bytes.call_args.args
            assert blob_arg == payload["blobName"]
            assert bytes_arg.startswith(b"\xff\xd8\xff\xe0")
            assert upload_bytes.call_args.kwargs["content_type"] == "image/jpeg"

        # Disallowed MIME type is rejected with 400.
        bad = SimpleUploadedFile("bad.html", b"<script>x</script>", content_type="text/html")
        bad_resp = self.client.post(
            relay_url,
            data={"session": self.token, "contentType": "text/html", "file": bad},
            HTTP_X_FORWARDED_FOR="203.0.113.51",
        )
        assert bad_resp.status_code == 400

        # Declared oversized payload is rejected with 413 before reading into RAM.
        huge_resp = self.client.post(
            relay_url,
            data={"session": self.token},
            CONTENT_LENGTH=str(20 * 1024 * 1024),
            HTTP_X_FORWARDED_FOR="203.0.113.51",
        )
        assert huge_resp.status_code == 413
