"""Files from pages that were open during the update (utils/old_upload_names.py)."""

from __future__ import annotations

import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from events.models import ProductType
from utils import old_upload_names
from utils.graphql.gcs_schema import build_upload_blob_name
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.media_links import STORE, old_link, opens_now, turn_on
from utils.uploaded_files import FILE_REFUSED, FileSender

DOWNLOAD = "query Download($filePath: String!) { getDownloadUrl(filePath: $filePath) }"
CREATE_PRODUCT = """
mutation Create($input: CreateProductInput!) {
  createProduct(input: $input) { success message product { image } }
}
"""


def old_name(folder="products", ext=".png"):
    """What ``getUploadUrl`` answered before the update."""
    # The first letters never read as a time near today, which a new name has.
    return f"{folder}/f{uuid.uuid4().hex[1:]}{ext}"


@pytest.mark.django_db(transaction=True)
class TestOldUploadNames(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _store(self, _brands, settings, monkeypatch):
        turn_on(settings)
        monkeypatch.setattr(old_upload_names, "ENDS", timezone.now() + timedelta(days=1))
        self.age = timedelta(hours=1)  # of every file in the store
        self.kind = ProductType.objects.create(
            name="Can", tenant=self.brand_a, created_by=self.staff
        )
        with patch("utils.old_upload_names.get_gcs_client") as client:
            self.look_up = client.return_value.bucket.return_value.get_blob
            self.look_up.side_effect = lambda key: SimpleNamespace(
                time_created=timezone.now() - self.age
            )
            yield

    async def _download(self, user, key):
        result = await self._execute_mutation(
            DOWNLOAD, {"filePath": key}, self.endpoint_path, user=user
        )
        return None if result.errors else opens_now(result.data["getDownloadUrl"])

    async def _create(self, user, image):
        fields = {"name": "P", "productTypeId": str(self.kind.id), "tenantId": str(self.brand_a.id)}
        answer = (await self.ask(user, CREATE_PRODUCT, input={**fields, "image": image}))[
            "createProduct"
        ]
        return opens_now(answer["product"]["image"]) if answer["success"] else answer["message"]

    @pytest.mark.asyncio
    async def test_an_open_page_can_send_its_file_once(self):
        key = old_name()
        assert await self._download(self.client_a, key) == key
        assert await self._create(self.client_a, key) == key
        # Now a product names it, so it is not a spare upload any more.
        assert await self._create(self.client_b, key) != key
        assert await self._create(self.client_a, STORE + key) == FILE_REFUSED
        assert await self._download(self.client_a, key) is None

    @pytest.mark.asyncio
    async def test_every_way_a_page_sends_it(self):
        for form in (lambda key: STORE + key, lambda key: old_link(key, days=0)):
            key = old_name()
            assert await self._create(self.client_a, form(key)) == key

    @pytest.mark.asyncio
    async def test_only_a_recent_file(self):
        self.age = timedelta(hours=25)
        assert await self._create(self.client_a, old_name()) == FILE_REFUSED
        self.look_up.side_effect = lambda key: None  # not in the store
        assert await self._create(self.client_a, old_name()) == FILE_REFUSED
        self.look_up.side_effect = OSError("no answer")
        assert await self._create(self.client_a, old_name()) == FILE_REFUSED

    @pytest.mark.asyncio
    async def test_only_in_the_folders_of_the_field(self):
        assert await self._create(self.client_a, old_name("documents")) == FILE_REFUSED

    @pytest.mark.asyncio
    async def test_nothing_after_the_end(self, monkeypatch):
        monkeypatch.setattr(old_upload_names, "ENDS", timezone.now())
        assert await self._create(self.client_a, old_name()) == FILE_REFUSED
        assert await self._download(self.client_a, old_name()) is None
        assert not self.look_up.called

    @pytest.mark.asyncio
    async def test_other_names_are_not_looked_up(self):
        new_kind = build_upload_blob_name("products/a.png", self.client_b.pk)
        # A name of the new kind can have the same shape by chance.
        same_shape = f"products/{int(time.time()):08x}{'0' * 4}4{'0' * 3}8{'0' * 15}.png"
        for key in (
            new_kind,
            same_shape,
            "products/can.png",
            old_name("recap_files/checkin/1"),
            old_name("consumer-receipts/1"),
            old_name("connecteam-imports/jobs"),
        ):
            assert await self._create(self.client_a, key) == FILE_REFUSED, key
        assert await self._create(self.staff, "products/can.png") == "products/can.png"
        assert not self.look_up.called

    def test_what_is_searched(self):
        keys = [old_name(folder) for folder in ("recaps/photos", "uploads", "ba/headshot")]
        files = [{"file": keys[0]}, {"file": keys[1]}]
        sent = {"input": {"files": files, "values": [keys[2]], "n": 3, "x": None}}
        assert old_upload_names.accepted(sent, 1) == set(keys)
        assert old_upload_names.accepted(sent, None) == frozenset()
        many = [old_name() for _ in range(60)]
        self.look_up.reset_mock()
        assert len(old_upload_names.accepted({"files": many}, 1)) == 50
        assert self.look_up.call_count == 50

    def test_the_log_holds_no_file_name(self, caplog):
        key = old_name()
        with caplog.at_level("INFO", logger=old_upload_names.__name__):
            assert old_upload_names.accepted([key], 7) == {key}
        assert "folder=products user=7" in caplog.text
        assert key.rpartition("/")[2] not in caplog.text


def test_a_sender_keeps_to_the_folders():
    key = old_name()
    sender = FileSender(1, older=frozenset({key}))
    assert sender.uploaded(key) and not sender.uploaded(None)
    assert sender.may_use(key, ("products/",))
    assert not sender.may_use(key, ("uploads/",))
    assert not FileSender(1).may_use(key, ("products/",))
