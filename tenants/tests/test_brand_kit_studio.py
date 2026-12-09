"""Unit & integration tests for Nano Banana Brand Kit Studio endpoints."""

from __future__ import annotations

import base64
import io
import json
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from PIL import Image

from academy.training_views import _brand_kit_payload
from events.models import Product, ProductType
from tenants.brand_kit_studio import (
    IDEAL_SETUP_RESOURCE_LABEL,
    _normalize_ideal_setup_jpeg,
    _normalize_studio_packshot_png,
    extract_ideal_setup_from_tenant,
)
from tenants.models import Role, Tenant, TenantedUser, User


def _make_sample_image_bytes(
    *,
    fmt: str = "JPEG",
    size: tuple[int, int] = (200, 300),
    bg_color: tuple[int, ...] = (255, 255, 255),
    fg_color: tuple[int, ...] = (30, 120, 60),
) -> bytes:
    mode = "RGBA" if len(bg_color) == 4 else "RGB"
    img = Image.new(mode, size, bg_color)
    for x in range(size[0] // 3, (size[0] * 2) // 3):
        for y in range(size[1] // 4, (size[1] * 3) // 4):
            img.putpixel((x, y), fg_color)
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _fake_httpx_response(status_code: int, payload: dict):
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


def test_normalize_studio_packshot_removes_uniform_backdrop_and_preserves_alpha():
    # Opaque white studio backdrop -> flood-removed to transparent 640x640 RGBA
    opaque_png = _make_sample_image_bytes(
        fmt="PNG",
        size=(180, 260),
        bg_color=(252, 252, 252),
        fg_color=(24, 98, 52),
    )
    out_bytes = _normalize_studio_packshot_png(opaque_png)
    with Image.open(io.BytesIO(out_bytes)) as out_img:
        assert out_img.format == "PNG"
        assert out_img.mode == "RGBA"
        assert out_img.size == (640, 640)
        assert out_img.getpixel((0, 0))[3] == 0
        assert out_img.getpixel((320, 320))[3] == 255

    # Native transparent RGBA PNG -> preserved & centered on 640x640
    native_alpha_png = _make_sample_image_bytes(
        fmt="PNG",
        size=(160, 240),
        bg_color=(0, 0, 0, 0),
        fg_color=(200, 90, 40, 255),
    )
    out_native = _normalize_studio_packshot_png(native_alpha_png)
    with Image.open(io.BytesIO(out_native)) as out_img:
        assert out_img.size == (640, 640)
        assert out_img.getpixel((0, 0))[3] == 0
        assert out_img.getpixel((320, 320))[3] == 255


def test_normalize_ideal_setup_jpeg_outputs_4x3_rgb():
    raw = _make_sample_image_bytes(fmt="PNG", size=(800, 800))
    out = _normalize_ideal_setup_jpeg(raw)
    with Image.open(io.BytesIO(out)) as img:
        assert img.format == "JPEG"
        assert img.mode == "RGB"
        assert img.size == (1024, 768)


@pytest.mark.django_db
class TestBrandKitStudioEndpoints:
    def setup_method(self):
        import uuid

        uid = uuid.uuid4().hex[:8]
        self.client_role = (
            Role.objects.filter(slug="client").first()
            or Role.objects.filter(name="Client").first()
            or Role.objects.create(slug="client", name=f"Client {uid}")
        )
        self.admin_role = (
            Role.objects.filter(slug="spark-admin").first()
            or Role.objects.filter(name="Spark Admin").first()
            or Role.objects.create(slug="spark-admin", name=f"Spark Admin {uid}")
        )
        self.admin_user = User.objects.create_user(
            username=f"ignite_admin_studio_{uid}",
            email=f"ops-studio-{uid}@igniteproductions.co",
            password="pw-strong-password-123!",
            is_staff=True,
            role=self.admin_role,
        )
        self.client_user = User.objects.create_user(
            username=f"brand_owner_studio_{uid}",
            email=f"owner-{uid}@meadowlark.example",
            password="pw-strong-password-123!",
            role=self.client_role,
        )
        self.tenant_a = Tenant.objects.create(
            name="Meadowlark Studio Co",
            slug=f"meadowlark-studio-{uid}",
            ba_product_notes="Serve ice-cold at 38F. Highlight zero added sugar.",
            target_msrp="2.99",
            checkin_resources=[
                {
                    "label": "Spring Sell Sheet",
                    "kind": "pdf",
                    "url": "https://example.com/sell-sheet.pdf",
                }
            ],
            created_by=self.admin_user,
        )
        self.tenant_b = Tenant.objects.create(
            name="Other Brand Co",
            slug=f"other-brand-studio-{uid}",
            created_by=self.admin_user,
        )
        TenantedUser.objects.create(
            user=self.client_user, tenant=self.tenant_a, is_active=True
        )
        self.ptype = ProductType.objects.create(
            name="Sparkling Tonic", tenant=self.tenant_a, created_by=self.admin_user
        )
        self.ptype_b = ProductType.objects.create(
            name="Soda", tenant=self.tenant_b, created_by=self.admin_user
        )
        self.product_a = Product.objects.create(
            name="Yuzu Ginger 12oz",
            description="Bright citrus tonic",
            product_type=self.ptype,
            tenant=self.tenant_a,
            created_by=self.admin_user,
        )
        self.product_b = Product.objects.create(
            name="Foreign SKU 12oz",
            product_type=self.ptype_b,
            tenant=self.tenant_b,
            created_by=self.admin_user,
        )

    @override_settings(GEMINI_API_KEY="", GEMINI_IMAGE_MODEL="gemini-nano-banana-2.1")
    def test_status_auth_idor_and_unconfigured_state(self):
        c = Client()
        assert c.get(f"/api/brand-kit/studio/status?tenantId={self.tenant_a.id}").status_code == 401

        c.force_login(self.client_user)
        # Cross-tenant IDOR blocked with 403
        forbidden = c.get(f"/api/brand-kit/studio/status?tenantId={self.tenant_b.id}")
        assert forbidden.status_code == 403

        # Own tenant succeeds and gracefully reports unconfigured key
        ok = c.get(f"/api/brand-kit/studio/status?tenantId={self.tenant_a.id}")
        assert ok.status_code == 200
        data = ok.json()
        assert data["ok"] is True
        assert data["configured"] is False
        assert data["available"] is False
        assert data["model"] == "gemini-nano-banana-2.1"
        assert "GEMINI_API_KEY" in (data["reason"] or "")

    @override_settings(
        GEMINI_API_KEY="test-gemini-key",
        GEMINI_IMAGE_MODEL="gemini-nano-banana-2.1",
        OPENAI_DAILY_SPEND_CAP_USD=50.0,
    )
    def test_sku_packshot_upload_generates_png_updates_product_and_records_telemetry(self):
        c = Client()
        c.force_login(self.client_user)

        phone_jpg = _make_sample_image_bytes(
            fmt="JPEG", size=(320, 420), bg_color=(180, 175, 165), fg_color=(40, 110, 75)
        )
        model_png = _make_sample_image_bytes(
            fmt="PNG",
            size=(256, 256),
            bg_color=(0, 0, 0, 0),
            fg_color=(50, 150, 90, 255),
        )
        fake_payload = {
            "id": "int_123",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "image",
                            "mime_type": "image/png",
                            "data": base64.b64encode(model_png).decode("ascii"),
                        }
                    ],
                }
            ],
            "usage": {"total_input_tokens": 512, "total_output_tokens": 1280},
        }
        uploaded_blobs: list[tuple[str, bytes, str]] = []

        def fake_upload(blob_name, data, content_type="application/octet-stream", **_kw):
            uploaded_blobs.append((blob_name, data, content_type))

        with (
            mock.patch(
                "tenants.brand_kit_studio.httpx.Client.post",
                return_value=_fake_httpx_response(200, fake_payload),
            ) as mock_post,
            mock.patch("tenants.brand_kit_studio.upload_bytes", side_effect=fake_upload),
            mock.patch(
                "tenants.brand_kit_studio.public_url",
                side_effect=lambda b, **_kw: f"https://storage.googleapis.com/spark/{b}",
            ),
            mock.patch("tenants.brand_kit_studio.record_ai_usage") as mock_tel,
            mock.patch(
                "tenants.brand_kit_studio.is_daily_spend_cap_exceeded",
                return_value=False,
            ),
        ):
            upload_file = SimpleUploadedFile(
                "can.jpg", phone_jpg, content_type="image/jpeg"
            )
            resp = c.post(
                "/api/brand-kit/studio/sku-packshot",
                data={
                    "tenantId": str(self.tenant_a.id),
                    "productId": str(self.product_a.id),
                    "styleNotes": "Chilled condensation beads",
                    "file": upload_file,
                },
            )

        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["ok"] is True
        assert body["productId"] == str(self.product_a.id)
        assert body["model"] == "gemini-nano-banana-2.1"
        assert body["imageUrl"].startswith("https://storage.googleapis.com/spark/products/studio/")

        # Verify Interactions API contract
        assert mock_post.call_count == 1
        sent_json = mock_post.call_args.kwargs["json"]
        assert sent_json["model"] == "gemini-nano-banana-2.1"
        assert sent_json["store"] is False
        assert sent_json["response_format"]["background"] == "transparent"
        assert len(sent_json["input"]) == 2
        assert sent_json["input"][1]["type"] == "image"

        # Verify Product.image persisted with zero DB migrations
        self.product_a.refresh_from_db()
        assert self.product_a.image.name.startswith(
            f"products/studio/{self.tenant_a.id}/sku_{self.product_a.id}_"
        )
        assert self.product_a.updated_by_id == self.client_user.id

        # Verify uploaded PNG is 640x640 RGBA transparent
        assert len(uploaded_blobs) == 1
        assert uploaded_blobs[0][2] == "image/png"
        with Image.open(io.BytesIO(uploaded_blobs[0][1])) as saved_png:
            assert saved_png.size == (640, 640)
            assert saved_png.mode == "RGBA"
            assert saved_png.getpixel((0, 0))[3] == 0

        # Telemetry recorded
        assert mock_tel.call_count == 1
        assert mock_tel.call_args.kwargs["kind"] == "brand_kit_sku_packshot"
        assert mock_tel.call_args.kwargs["tenant_id"] == self.tenant_a.id

    @override_settings(GEMINI_API_KEY="test-gemini-key")
    def test_sku_packshot_blocks_cross_tenant_product_and_daily_spend_cap(self):
        c = Client()
        c.force_login(self.client_user)

        # Product belongs to tenant_b while requesting tenant_a -> 404
        resp = c.post(
            "/api/brand-kit/studio/sku-packshot",
            data=json.dumps(
                {"tenantId": str(self.tenant_a.id), "productId": str(self.product_b.id)}
            ),
            content_type="application/json",
        )
        assert resp.status_code == 404

        # Spend cap exceeded -> 429 before any external call
        phone_jpg = _make_sample_image_bytes(fmt="JPEG", size=(100, 120))
        with mock.patch(
            "tenants.brand_kit_studio.is_daily_spend_cap_exceeded", return_value=True
        ):
            capped = c.post(
                "/api/brand-kit/studio/sku-packshot",
                data={
                    "tenantId": str(self.tenant_a.id),
                    "productId": str(self.product_a.id),
                    "file": SimpleUploadedFile("p.jpg", phone_jpg, content_type="image/jpeg"),
                },
            )
        assert capped.status_code == 429
        assert capped.json()["error"] == "daily_cap_exceeded"

    @override_settings(GEMINI_API_KEY="test-gemini-key")
    def test_ideal_tasting_setup_persists_in_checkin_resources_and_training_hub(self):
        c = Client()
        c.force_login(self.admin_user)

        # Give product_a an existing blob so Ideal Setup attaches it as a multimodal reference
        self.product_a.image.name = "products/studio/yuzu.png"
        self.product_a.save(update_fields=["image"])
        sku_ref = _make_sample_image_bytes(fmt="PNG", size=(120, 180))
        gen_jpg = _make_sample_image_bytes(fmt="JPEG", size=(640, 480))
        fake_payload = {
            "id": "int_setup_1",
            "output_image": {
                "mime_type": "image/jpeg",
                "data": base64.b64encode(gen_jpg).decode("ascii"),
            },
        }

        with (
            mock.patch("tenants.brand_kit_studio.download_blob_bytes", return_value=sku_ref),
            mock.patch(
                "tenants.brand_kit_studio.httpx.Client.post",
                return_value=_fake_httpx_response(200, fake_payload),
            ) as mock_post,
            mock.patch("tenants.brand_kit_studio.upload_bytes"),
            mock.patch(
                "tenants.brand_kit_studio.public_url",
                side_effect=lambda b, **_kw: f"https://storage.googleapis.com/spark/{b}",
            ),
            mock.patch("tenants.brand_kit_studio.record_ai_usage") as mock_tel,
            mock.patch(
                "tenants.brand_kit_studio.is_daily_spend_cap_exceeded",
                return_value=False,
            ),
        ):
            resp = c.post(
                "/api/brand-kit/studio/ideal-setup",
                data=json.dumps(
                    {
                        "tenantId": str(self.tenant_a.id),
                        "setupNotes": "Use black linen cloth, stainless ice bucket, 3 SKUs forward",
                        "tableStyle": "Upscale specialty grocer",
                    }
                ),
                content_type="application/json",
            )

        assert resp.status_code == 200, resp.content
        body = resp.json()
        assert body["ok"] is True
        assert body["skuCountReferenced"] == 1
        assert body["imageUrl"].startswith("https://storage.googleapis.com/spark/brand-kit/setup/")

        # Multimodal prompt included the SKU reference image
        sent_input = mock_post.call_args.kwargs["json"]["input"]
        assert len(sent_input) == 2
        assert sent_input[1]["type"] == "image"

        # Persisted in Tenant.checkin_resources alongside existing Spring Sell Sheet
        self.tenant_a.refresh_from_db()
        labels = [r["label"] for r in self.tenant_a.checkin_resources]
        assert labels[0] == IDEAL_SETUP_RESOURCE_LABEL
        assert "Spring Sell Sheet" in labels

        url, note = extract_ideal_setup_from_tenant(self.tenant_a)
        assert url == body["imageUrl"]
        assert "black linen cloth" in note

        # Flows directly into public /training/:code Brand Kit payload!
        hub_kit = _brand_kit_payload(self.tenant_a)
        assert hub_kit["idealSetupImageUrl"] == body["imageUrl"]
        assert "black linen cloth" in hub_kit["idealSetupNote"]
        assert mock_tel.call_count == 1
        assert mock_tel.call_args.kwargs["kind"] == "brand_kit_ideal_setup"
