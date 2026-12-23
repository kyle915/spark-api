"""An ambassador's headshot, resume, photos and files saved as an address."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from ambassadors.models import AmbassadorEvent, AmbassadorFile, AmbassadorPhoto
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Event
from chats.models import ChatMessageAttachment, ChatThread
from documents.models import AmbassadorDocument
from utils.tests.media_links import STORE, old_link, opens_now, turn_on
from utils.uploaded_files import FILE_REFUSED, upload_name

HEAD, RESUME, PHOTO = "ba/headshot/a.jpg", "ba/resume/a.pdf", "ba/photo/a.jpg"

DETAIL = """
query Detail($uuid: ID!, $tenant: ID) {
  ambassadorProfileDetail(ambassadorUuid: $uuid, tenantId: $tenant) {
    headshotUrl resumeUrl photos { imageUrl }
  }
  ambassadorProfile(uuid: $uuid) {
    ambassador { headshotUrl resumeUrl }
    files { name url }
  }
}
"""

EDIT = """
mutation Edit($input: UpdateBaProfileInput!) {
  updateBaProfile(input: $input) {
    success message ambassador { headshotUrl resumeUrl photos { imageUrl } }
  }
}
"""

UPSERT = """
mutation Upsert($input: UpsertAmbassadorProfileInput!) {
  upsertAmbassadorProfile(input: $input) { success message }
}
"""

SEND = """
mutation Send($input: SendChatMessageInput!) {
  sendChatMessage(input: $input) { attachments { url } }
}
"""

ADD_DOCUMENT = """
mutation Add($input: AddDocumentInput!) {
  addDocument(input: $input) { success message document { file } }
}
"""

MY_DOCUMENTS = "query { myDocuments { title file } }"

DELETE_DOCUMENT = """
mutation Delete($input: DeleteDocumentInput!) {
  deleteDocument(input: $input) { success message }
}
"""


@pytest.mark.django_db(transaction=True)
class TestAmbassadorFileLinks(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        turn_on(settings)
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="File Brand", slug="ba-file-brand")
        self.staff = self.create_user(
            username="staff@bafiles.test", email="staff@bafiles.test",
            role=roles["spark_admin"], is_staff=True, is_superuser=True,
        )
        self.ba_user = self.create_user(
            username="ba@bafiles.test", email="ba@bafiles.test",
            role=roles["ambassador"], first_name="Bea",
        )
        self.ba = self.create_ambassador(self.ba_user, is_active=True)
        AmbassadorEvent.objects.create(
            ambassador=self.ba, tenant=self.tenant, created_by=self.staff,
            event=Event.objects.create(
                name="Demo", tenant=self.tenant, date=timezone.now(),
                address="1 Main St", coordinates=[30.2, -97.7], created_by=self.staff,
            ),
        )

    async def _ask(self, query, variables, who, schema="clients"):
        from config.schema_client import schema_clients
        from config.schema_mobile import schema_mobile

        self.schema = schema_clients if schema == "clients" else schema_mobile
        result = await self._execute_mutation(
            query, variables, f"/api/v1/graphql/{schema}", user=who
        )
        assert not result.errors, result.errors
        return result.data

    async def _detail(self):
        ids = {"uuid": str(self.ba.uuid), "tenant": str(self.tenant.id)}
        return await self._ask(DETAIL, ids, self.staff)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("prefix", ["", STORE])
    async def test_profile_files_open(self, prefix):
        def _save():
            self.ba.headshot, self.ba.resume = prefix + HEAD, prefix + RESUME
            self.ba.save()
            AmbassadorPhoto.objects.create(ambassador=self.ba, image=prefix + PHOTO)

        await sync_to_async(_save)()
        data = await self._detail()
        for row in (
            data["ambassadorProfileDetail"],
            data["ambassadorProfile"]["ambassador"],
        ):
            assert opens_now(row["headshotUrl"]) == HEAD
            assert opens_now(row["resumeUrl"]) == RESUME
        (photo,) = data["ambassadorProfileDetail"]["photos"]
        assert opens_now(photo["imageUrl"]) == PHOTO

    @pytest.mark.asyncio
    async def test_addresses_outside_the_profile_folders_show_nothing(self):
        def _save():
            self.ba.headshot = STORE + "documents/w9.pdf"
            self.ba.resume = "https://elsewhere.example/cv.pdf"
            self.ba.save()

        await sync_to_async(_save)()
        data = await self._detail()
        row = data["ambassadorProfileDetail"]
        assert (row["headshotUrl"], row["resumeUrl"]) == (None, None)

    @pytest.mark.asyncio
    async def test_file_list(self):
        saved = {
            "address": STORE + RESUME,
            "old link": old_link(RESUME),
            "website": "https://example.com/cv.pdf",
            "bare key": RESUME,
            "recap": STORE + "recap_files/a.jpg",
            "nothing": None,
        }

        def _save():
            for name, url in saved.items():
                AmbassadorFile.objects.create(
                    ambassador=self.ba, name=name, url=url, created_by=self.staff
                )

        await sync_to_async(_save)()
        data = await self._detail()
        shown = {f["name"]: f["url"] for f in data["ambassadorProfile"]["files"]}
        for name in ("address", "old link"):
            assert opens_now(shown.pop(name)) == RESUME
        assert shown == {name: saved[name] for name in shown}
        assert len(shown) == 4

    @pytest.mark.asyncio
    async def test_self_edit_takes_own_uploads_only(self):
        for bad in (
            "documents/w9.pdf",
            STORE + "recap_files/a.jpg",
            "users/x.jpg",
            HEAD,
            STORE + HEAD,
            old_link(HEAD),
            upload_name(self.staff.pk, "ba/headshot", ".jpg"),
        ):
            for field, value in (("headshot", bad), ("resume", bad), ("eventPhotos", [bad])):
                data = await self._ask(
                    EDIT, {"input": {"bio": "New", field: value}}, self.ba_user, "mobile"
                )
                assert data["updateBaProfile"]["success"] is False
        await sync_to_async(self.ba.refresh_from_db)()
        assert (self.ba.headshot or "", self.ba.resume or "") == ("", "")
        assert self.ba.bio != "New"

        head = upload_name(self.ba_user.pk, "ba/headshot", ".jpg")
        resume = upload_name(self.ba_user.pk, "ba/resume", ".pdf")
        photo = upload_name(self.ba_user.pk, "ba/photo", ".jpg")
        data = await self._ask(
            EDIT,
            {"input": {"headshot": head, "resume": STORE + resume,
                       "eventPhotos": [old_link(photo)]}},
            self.ba_user, "mobile",
        )
        row = data["updateBaProfile"]["ambassador"]
        assert opens_now(row["headshotUrl"]) == head
        assert opens_now(row["resumeUrl"]) == resume
        assert opens_now(row["photos"][0]["imageUrl"]) == photo

    @pytest.mark.asyncio
    async def test_self_edit_may_send_back_what_is_on_the_profile(self):
        def _save():
            self.ba.headshot = "users/1712_me.jpg"
            self.ba.save()

        await sync_to_async(_save)()
        data = await self._ask(
            EDIT,
            {"input": {"headshot": old_link("users/1712_me.jpg"), "bio": "New"}},
            self.ba_user, "mobile",
        )
        assert data["updateBaProfile"]["success"] is True
        await sync_to_async(self.ba.refresh_from_db)()
        assert (self.ba.headshot, self.ba.bio) == ("users/1712_me.jpg", "New")

    @pytest.mark.asyncio
    async def test_staff_edit_takes_files_from_the_right_folders(self):
        target = {"ambassadorUuid": str(self.ba.uuid)}
        website = "https://example.com/cv.pdf"
        refused: tuple[dict[str, Any], ...] = (
            {"image": "documents/w9.pdf"},
            {"image": old_link("recaps/exports/all.xlsx")},
            {"files": [{"name": "cv", "url": STORE + "documents/w9.pdf"}]},
        )
        for fields in refused:
            data = await self._ask(UPSERT, {"input": {**target, **fields}}, self.staff)
            assert data["upsertAmbassadorProfile"] == {
                "success": False, "message": FILE_REFUSED,
            }
        fields = {
            "image": "users/bea.jpg",
            "files": [{"name": "cv", "url": STORE + RESUME}, {"name": "site", "url": website}],
        }
        data = await self._ask(UPSERT, {"input": {**target, **fields}}, self.staff)
        assert data["upsertAmbassadorProfile"]["success"] is True
        await sync_to_async(self.ba_user.refresh_from_db)()
        assert self.ba_user.image.name == "users/bea.jpg"
        shown = {f["name"]: f["url"] for f in (await self._detail())["ambassadorProfile"]["files"]}
        assert opens_now(shown["cv"]) == RESUME
        assert shown["site"] == website

    @pytest.mark.asyncio
    async def test_chat_files(self):
        thread = await sync_to_async(ChatThread.objects.create)(
            tenant=self.tenant, ambassador=self.ba, created_by=self.staff
        )

        async def send(file):
            from config.schema_mobile import schema_mobile

            self.schema = schema_mobile
            return await self._execute_mutation(
                SEND,
                {"input": {"threadUuid": str(thread.uuid), "attachments": [{"file": file}]}},
                "/api/v1/graphql/mobile",
                user=self.ba_user,
            )

        other = "chat_attachments/someone.jpg"
        for typed in (
            other, STORE + other, old_link(other), "documents/w9.pdf",
            upload_name(self.staff.pk, "chat_attachments", ".jpg"),
            upload_name(self.ba_user.pk, "documents", ".jpg"),
        ):
            result = await send(typed)
            assert [e.message for e in result.errors] == [FILE_REFUSED]
        assert not await sync_to_async(ChatMessageAttachment.objects.exists)()

        mine = upload_name(self.ba_user.pk, "chat_attachments", ".jpg")
        result = await send(mine)
        assert not result.errors, result.errors
        row = result.data["sendChatMessage"]["attachments"][0]
        assert opens_now(row["url"]) == mine

        saved = await sync_to_async(ChatMessageAttachment.objects.get)()
        for key, opens in ((other, True), ("documents/w9.pdf", False)):
            saved.file = key
            assert bool(await _chat_url(saved)) is opens

    @pytest.mark.asyncio
    async def test_documents(self):
        for typed in (
            "documents/someone.pdf", STORE + "documents/someone.pdf",
            old_link("documents/someone.pdf"), "recaps/a.jpg",
            upload_name(self.staff.pk, "documents", ".pdf"),
            upload_name(self.ba_user.pk, "uploads", ".pdf"),
        ):
            data = await self._ask(
                ADD_DOCUMENT, {"input": {"docType": "other", "file": typed}},
                self.ba_user, "mobile",
            )
            assert data["addDocument"]["message"] == FILE_REFUSED
        assert not await sync_to_async(AmbassadorDocument.objects.exists)()

        mine = upload_name(self.ba_user.pk, "documents", ".pdf")
        data = await self._ask(
            ADD_DOCUMENT, {"input": {"docType": "other", "file": mine}}, self.ba_user, "mobile"
        )
        assert opens_now(data["addDocument"]["document"]["file"]) == mine

        # A row from before this check that names some other file.
        def _typed_earlier():
            return AmbassadorDocument.objects.create(
                ambassador=self.ba, doc_type="other", title="old", file="recaps/a.jpg"
            )

        row = await sync_to_async(_typed_earlier)()
        shown = await self._ask(MY_DOCUMENTS, {}, self.ba_user, "mobile")
        links = {d["title"]: d["file"] for d in shown["myDocuments"]}
        assert links["old"] is None
        with patch("documents.mutations.delete_blob") as delete:
            await self._ask(
                DELETE_DOCUMENT, {"input": {"uuid": str(row.uuid)}}, self.ba_user, "mobile"
            )
            delete.assert_not_called()
            document = await sync_to_async(AmbassadorDocument.objects.get)()
            await self._ask(
                DELETE_DOCUMENT, {"input": {"uuid": str(document.uuid)}}, self.ba_user, "mobile"
            )
            delete.assert_called_once_with(mine)


async def _chat_url(row):
    from chats.types import ChatMessageAttachment as ChatFile

    return await cast(Any, ChatFile).url(row)
