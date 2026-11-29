"""Tests for R6b thumbnail pre-warming across recap & HEIC conversion paths."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz
import io
from unittest import mock

import pytest
from PIL import Image

from ambassadors.models import FileType
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import heic_conversion
from recaps import models as recap_models


def _jpeg_bytes(width=1200, height=800) -> bytes:
    img = Image.new("RGB", (width, height), (30, 90, 150))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


ADD_RECAP_FILE_MUTATION = """
mutation AddRecapFile($recapId: ID!, $file: String!) {
  addRecapFile(input: { recapId: $recapId, file: $file }) {
    success
    message
  }
}
"""

ADD_CUSTOM_RECAP_FILE_MUTATION = """
mutation AddCustomRecapFile($customRecapId: ID!, $file: String!) {
  addCustomRecapFile(input: { customRecapId: $customRecapId, file: $file }) {
    success
    message
  }
}
"""

UPDATE_CUSTOM_RECAP_MUTATION = """
mutation UpdateCustomRecap(
  $id: ID!
  $eventId: ID!
  $templateId: ID!
  $name: String!
  $files: [RecapFileInput!]
) {
  updateCustomRecap(
    input: {
      id: $id
      eventId: $eventId
      customRecapTemplateId: $templateId
      name: $name
      files: $files
    }
  ) {
    success
    message
  }
}
"""


@pytest.mark.django_db(transaction=True)
class TestRecapThumbPrewarm(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from config.schema_client import schema_clients

        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v615204/graphql/clients"
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Prewarm Brand")
        self.admin = self.create_user(
            username="admin-prewarm",
            email="admin-prewarm@igniteproductions.co",
            role=self.roles["spark_admin"],
            is_staff=True,
        )
        now = datetime.now(_tz.utc)
        self.event = self.create_event(
            name="Whole Foods Prewarm",
            tenant=self.tenant,
            date=now,
            start_time=now,
            end_time=now + timedelta(hours=3),
        )
        self.event_type = self.create_event_type(name="Sampling", tenant=self.tenant)
        self.template = recap_models.CustomRecapTemplate.objects.create(
            name="Prewarm Template",
            event_type=self.event_type,
            tenant=self.tenant,
            created_by=self.system_user,
        )
        self.file_type = FileType.objects.create(name="image", created_by=self.system_user)
        self.recap = recap_models.Recap.objects.create(
            name="Legacy Recap",
            event=self.event,
            created_by=self.system_user,
            updated_by=self.system_user,
        )
        self.custom_recap = recap_models.CustomRecap.objects.create(
            name="Custom Recap",
            event=self.event,
            tenant=self.tenant,
            custom_recap_template=self.template,
            created_by=self.system_user,
            updated_by=self.system_user,
        )

    @pytest.mark.asyncio
    async def test_add_recap_file_prewarms_non_heic_and_skips_heic(self):
        with (
            mock.patch("utils.thumb_views.schedule_photo_thumbs") as sched,
            mock.patch("recaps.heic_conversion.schedule_jpg_sibling") as heic_sched,
        ):
            res = await self._execute_mutation(
                ADD_RECAP_FILE_MUTATION,
                {"recapId": str(self.recap.id), "file": "recaps/non-heic-1.jpg"},
                user=self.admin,
            )
            assert res.errors is None
            assert res.data["addRecapFile"]["success"] is True
            sched.assert_called_once_with(["recaps/non-heic-1.jpg"])
            heic_sched.assert_not_called()

        with (
            mock.patch("utils.thumb_views.schedule_photo_thumbs") as sched,
            mock.patch("recaps.heic_conversion.schedule_jpg_sibling") as heic_sched,
        ):
            res_heic = await self._execute_mutation(
                ADD_RECAP_FILE_MUTATION,
                {"recapId": str(self.recap.id), "file": "recaps/iphone-1.heic"},
                user=self.admin,
            )
            assert res_heic.errors is None
            assert res_heic.data["addRecapFile"]["success"] is True
            sched.assert_not_called()
            heic_sched.assert_called_once()

    @pytest.mark.asyncio
    async def test_add_custom_recap_file_prewarms_non_heic(self):
        with mock.patch("utils.thumb_views.schedule_photo_thumbs") as sched:
            res = await self._execute_mutation(
                ADD_CUSTOM_RECAP_FILE_MUTATION,
                {
                    "customRecapId": str(self.custom_recap.id),
                    "file": "recaps/custom-add-1.jpg",
                },
                user=self.admin,
            )
        assert res.errors is None
        assert res.data["addCustomRecapFile"]["success"] is True
        sched.assert_called_once_with(["recaps/custom-add-1.jpg"])

    @pytest.mark.asyncio
    async def test_update_custom_recap_prewarms_new_non_heic_files(self):
        with mock.patch("utils.thumb_views.schedule_photo_thumbs") as sched:
            res = await self._execute_mutation(
                UPDATE_CUSTOM_RECAP_MUTATION,
                {
                    "id": str(self.custom_recap.id),
                    "eventId": str(self.event.id),
                    "templateId": str(self.template.id),
                    "name": "Updated Custom Recap",
                    "files": [{"file": "recaps/custom-update-1.jpg"}],
                },
                user=self.admin,
            )
        assert res.errors is None
        assert res.data["updateCustomRecap"]["success"] is True
        sched.assert_called_once_with(["recaps/custom-update-1.jpg"])

    def test_heic_conversion_prewarms_webp_thumbs_best_effort(self, monkeypatch):
        raw_jpg = _jpeg_bytes()
        store: dict[str, bytes] = {"recaps/shot.heic": b"fake-heic"}

        monkeypatch.setattr(heic_conversion, "_HEIC_SUPPORT", True)
        monkeypatch.setattr(heic_conversion, "blob_exists", lambda b: b in store)
        monkeypatch.setattr(heic_conversion, "download_blob_bytes", lambda b: store.get(b))
        monkeypatch.setattr(
            heic_conversion,
            "upload_bytes",
            lambda b, data, content_type="": store.__setitem__(b, data),
        )
        monkeypatch.setattr(
            heic_conversion, "convert_heic_bytes_to_jpg", lambda _b: raw_jpg
        )

        # 1. ensure_jpg_sibling_blob prewarms WebP thumbs
        with mock.patch("utils.thumb_views.materialize_thumbs_from_bytes") as mat:
            out = heic_conversion.ensure_jpg_sibling_blob("recaps/shot.heic")
        assert out == "recaps/shot.jpg"
        mat.assert_called_once_with("recaps/shot.jpg", raw_jpg)

        # 2. ensure_jpg_sibling prewarms WebP thumbs and survives prewarm failure
        store2 = {"recaps/legacy.heic": b"fake-heic"}
        monkeypatch.setattr(heic_conversion, "blob_exists", lambda b: b in store2)
        monkeypatch.setattr(heic_conversion, "download_blob_bytes", lambda b: store2.get(b))
        monkeypatch.setattr(
            heic_conversion,
            "upload_bytes",
            lambda b, data, content_type="": store2.__setitem__(b, data),
        )
        with mock.patch(
            "utils.thumb_views.materialize_thumbs_from_bytes",
            side_effect=RuntimeError("thumb boom"),
        ) as mat2:
            sibling = heic_conversion.ensure_jpg_sibling(
                heic_blob_name="recaps/legacy.heic",
                recap_id=self.recap.id,
                file_type=self.file_type,
                file_recap_category=None,
                created_by=self.admin,
            )
        assert sibling is not None
        assert sibling.file == "recaps/legacy.jpg"
        mat2.assert_called_once_with("recaps/legacy.jpg", raw_jpg)
