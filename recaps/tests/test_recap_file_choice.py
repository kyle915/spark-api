"""Which files a recap action takes, and which files a recap page opens."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async

from config.schema_mobile import schema_mobile
from recaps.connecteam import MatchResult
from recaps.models import (
    CustomField,
    CustomFieldValue,
    CustomRecap,
    CustomRecapFieldType,
    CustomRecapFile,
    CustomRecapTemplate,
    Recap,
    RecapFile,
    RecapSection,
)
from recaps.share_render import recap_to_public_dict
from utils.private_media import media_url
from utils.stored_links import RECAP_FILE_FOLDERS, answer_file_key
from utils.tests.client_access_base import ClientAccessCase
from utils.tests.media_links import (
    STORE,
    excel_photos,
    longer_answers,
    old_link,
    opens_for_good,
    opens_now,
    turn_on,
)
from utils.uploaded_files import FILE_REFUSED, upload_name

ANSWER = "success message"
ADD = """mutation($input: AddRecapFileInput!) { addRecapFile(input: $input) { %s } }"""
ADD_CUSTOM = """mutation($input: AddCustomRecapFileInput!) {
  addCustomRecapFile(input: $input) { %s } }"""
CREATE = """mutation($input: CreateRecapInput!) { createRecap(input: $input) { %s } }"""
CREATE_CUSTOM = """mutation($input: CreateCustomRecapInput!) {
  createCustomRecap(input: $input) { %s } }"""
UPDATE = """mutation($input: UpdateRecapInput!) { updateRecap(input: $input) { %s } }"""
UPDATE_CUSTOM = """mutation($input: UpdateCustomRecapInput!) {
  updateCustomRecap(input: $input) { %s } }"""
UPDATE_MOBILE = """mutation($input: UpdateCustomRecapMobileInput!) {
  updateCustomRecapMobile(input: $input) { %s } }"""
REMOVE = """mutation($input: RemoveRecapFileInput!) {
  removeRecapFile(input: $input) { %s } }"""
IMPORT = """mutation($input: ImportConnecteamRecapPdfInput!) {
  importConnecteamRecapPdf(input: $input) { %s } }"""
PAGE = "query($id: ID!) { recap(uuid: $id) { recapFiles { file displayUrl } } }"
PAGE_CUSTOM = """query($id: ID!) { customRecap(uuid: $id) {
  customRecapFiles { url displayUrl } customField { value mediaUrl } } }"""

MINE = "recap_files/mine.jpg"
OTHER = "recap_files/other-brand.jpg"
LOOSE = "documents/w9.pdf"


@pytest.mark.django_db(transaction=True)
class TestRecapFileChoice(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _recaps(self, _brands, settings):
        turn_on(settings)
        self.image = self.create_file_type("Image", extension=".jpg")
        by = {"created_by": self.staff, "updated_by": self.staff}
        form = CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        self.form = form
        self.question = CustomField.objects.create(
            name="Best photo", custom_recap_template=form, order=0,
            custom_field_type=CustomRecapFieldType.objects.create(
                name="image", created_by=self.staff
            ),
            recap_section=RecapSection.objects.create(
                tenant=self.brand_a, name="Photos", order=0, created_by=self.staff
            ),
            created_by=self.staff,
        )
        self.recap = Recap.objects.create(
            name="Old form", event=self.event_1, ambassador=self.ba, **by
        )
        self.custom = CustomRecap.objects.create(
            name="New form", event=self.event_1, tenant=self.brand_a,
            custom_recap_template=form, ambassador=self.ba, **by
        )
        for key in (MINE, LOOSE):
            self._row(key)
            self._custom_row(key)
        with patch("recaps.mutations.delete_blob") as self.deleted:
            yield

    def _row(self, key):
        return RecapFile.objects.create(
            name="a", file=key, recap=self.recap, file_type=self.image,
            created_by=self.staff,
        )

    def _custom_row(self, key):
        return CustomRecapFile.objects.create(
            name="a", url=key, custom_recap=self.custom, file_type=self.image,
            created_by=self.staff,
        )

    def _upload(self, user):
        return upload_name(user.pk, "recaps/photos", ".jpg")

    async def _do(self, user, query, **values):
        (answer,) = (await self.ask(user, query % ANSWER, input=values)).values()
        return answer["message"] if not answer["success"] else True

    async def _keys(self, model=CustomRecapFile, column="url"):
        return await sync_to_async(lambda: sorted(model.objects.values_list(column, flat=True)))()

    async def _approve(self, approved=True):
        for model in (Recap, CustomRecap):
            await model.objects.all().aupdate(approved=approved)

    async def _saves(self, user):
        """Each action of this login that puts a photo on a recap, as
        ``name: call(sent)``. A brand adds to an approved recap, an ambassador
        edits a draft, staff do both."""
        await self._approve(user is self.client_a)
        names = {
            self.client_a: ("add", "create", "answer"),
            self.ba_user: ("update", "create", "answer"),
        }.get(user, ("add", "update", "create", "answer"))
        event = str(self.event_1.uuid)
        saves = {
            "add": lambda sent: self._do(
                user, ADD, recapId=str(self.recap.id), file=sent
            ),
            "add custom": lambda sent: self._do(
                user, ADD_CUSTOM, customRecapId=str(self.custom.id), file=sent
            ),
            "create": lambda sent: self._do(
                user, CREATE, name="R", eventId=event, files=[{"file": sent}]
            ),
            "create custom": lambda sent: self._do(
                user, CREATE_CUSTOM, name="R", eventId=event,
                customRecapTemplateId=str(self.form.id), files=[{"file": sent}],
            ),
            "answer": lambda sent: self._do(
                user, CREATE_CUSTOM, name="R", eventId=event,
                customRecapTemplateId=str(self.form.id),
                customFieldValues=[{"customFieldId": str(self.question.id), "value": sent}],
            ),
            "update": lambda sent: self._do(
                user, UPDATE, id=str(self.recap.id), name="R", eventId=event,
                files=[{"file": media_url(MINE)}, {"file": sent}],
            ),
            "update custom": lambda sent: self._do(
                user, UPDATE_CUSTOM, id=str(self.custom.id), name="R", eventId=event,
                customRecapTemplateId=str(self.form.id),
                files=[{"file": media_url(MINE)}, {"file": sent}],
            ),
        }
        return {name: save for name, save in saves.items() if name.startswith(names)}

    @pytest.mark.asyncio
    async def test_a_file_of_somebody_else_is_refused(self):
        rows = await self._keys(), await self._keys(RecapFile, "file")
        for user in (self.client_a, self.ba_user):
            sent = [OTHER, STORE + OTHER, old_link(OTHER), self._upload(self.client_b)]
            for name, save in (await self._saves(user)).items():
                for value in sent if name == "answer" else [*sent, LOOSE]:
                    assert await save(value) == FILE_REFUSED, (user.email, name, value)
        assert (await self._keys(), await self._keys(RecapFile, "file")) == rows
        assert not await CustomFieldValue.objects.aexists()

    @pytest.mark.asyncio
    async def test_a_fresh_upload_is_taken(self):
        for user in (self.client_a, self.ba_user, self.staff):
            for name, save in (await self._saves(user)).items():
                assert await save(self._upload(user)) is True, (user.email, name)
        # Staff can also pick a file that is already in Spark.
        assert await (await self._saves(self.staff))["add"](OTHER) is True

    @pytest.mark.asyncio
    async def test_the_app_save(self):
        self.schema = schema_mobile
        for sent, answer in ((OTHER, FILE_REFUSED), (self._upload(self.ba_user), True)):
            assert answer == await self._do(
                self.ba_user, UPDATE_MOBILE, id=str(self.custom.id), name="R",
                files={"add": [{"file": sent}]},
            )

    @pytest.mark.asyncio
    async def test_a_file_without_a_link_stays_on_the_recap(self):
        """The page leaves out what it cannot show. That is not a removal."""
        event = str(self.event_1.uuid)
        await self._approve()
        page = await self.ask(self.client_a, PAGE_CUSTOM, id=str(self.custom.uuid))
        files = page["customRecap"]["customRecapFiles"]
        shown = [row["url"] for row in files if row["url"]]
        assert [opens_now(url) for url in shown] == [MINE]
        assert not [row for row in files if row["displayUrl"] and LOOSE in row["displayUrl"]]
        page = await self.ask(self.client_a, PAGE, id=str(self.recap.uuid))
        assert sorted(bool(row["file"]) for row in page["recap"]["recapFiles"]) == [False, True]

        assert await self._do(
            self.staff, UPDATE_CUSTOM, id=str(self.custom.id), name="R",
            eventId=event, customRecapTemplateId=str(self.form.id),
            files=[{"file": url} for url in shown],
        ) is True
        assert await self._do(
            self.staff, UPDATE, id=str(self.recap.id), name="R", eventId=event,
            files=[{"file": shown[0]}],
        ) is True
        assert await self._keys() == await self._keys(RecapFile, "file") == [LOOSE, MINE]
        assert not self.deleted.called

    @pytest.mark.asyncio
    async def test_only_a_spare_file_is_deleted(self):
        alone = await sync_to_async(self._row)("recap_files/alone.jpg")
        shared = await RecapFile.objects.aget(file=MINE)  # also on the other form
        loose = await RecapFile.objects.aget(file=LOOSE)
        for row in (alone, shared, loose):
            assert await self._do(self.staff, REMOVE, id=str(row.pk)) is True
        (call,) = self.deleted.call_args_list
        assert call.args == ("recap_files/alone.jpg",)

    @pytest.mark.asyncio
    async def test_a_photo_that_an_answer_names_is_not_deleted(self):
        event, form = str(self.event_1.uuid), str(self.form.id)

        async def save(**values):
            assert await self._do(
                self.ba_user, UPDATE_CUSTOM, id=str(self.custom.id), name="R",
                eventId=event, customRecapTemplateId=form, **values,
            ) is True

        for folder in RECAP_FILE_FOLDERS:
            photo, spare, new = (
                upload_name(self.ba_user.pk, folder.rstrip("/"), ".jpg") for _ in range(3)
            )
            await save(
                files=[{"file": photo}, {"file": spare}],
                customFieldValues=[{"customFieldId": str(self.question.id), "value": photo}],
            )
            self.deleted.reset_mock()
            await save(files=[{"file": new}])
            assert [call.args[0] for call in self.deleted.call_args_list] == [spare]

    @pytest.mark.asyncio
    async def test_answers(self):
        async def answer(value):
            return await self._do(
                self.ba_user, UPDATE_CUSTOM, id=str(self.custom.id), name="R",
                eventId=str(self.event_1.uuid), customRecapTemplateId=str(self.form.id),
                customFieldValues=[{"customFieldId": str(self.question.id), "value": value}],
            )

        async def shown():
            page = await self.ask(self.staff, PAGE_CUSTOM, id=str(self.custom.uuid))
            (row,) = page["customRecap"]["customField"]
            return row["mediaUrl"]

        for text in ("Great day, recaps/uploads went well", "See uploads/ later", LOOSE):
            assert await answer(text) is True
            assert await shown() is None
        assert await answer(OTHER) == FILE_REFUSED
        for folder in RECAP_FILE_FOLDERS:
            mine = upload_name(self.ba_user.pk, folder.rstrip("/"), ".jpg")
            assert await answer(mine) is True
            assert opens_now(await shown()) == mine
        for text in longer_answers(OTHER):
            assert await answer(text) is True, text
            assert await shown() is None
        # Sent back unchanged by the edit page, also when it is an older photo.
        await CustomFieldValue.objects.filter(custom_recap=self.custom).aupdate(value=MINE)
        assert await answer(MINE) is True

    @pytest.mark.asyncio
    async def test_a_report_to_import_is_the_senders_own(self):
        async def send(path):
            return await self._do(
                self.client_a, IMPORT, eventId=str(self.event_1.id),
                customRecapTemplateId=str(self.form.id), pdfGcsPath=path,
            )

        with (
            patch("recaps.mutation_parts.connecteam.write_connecteam_job"),
            patch("recaps.mutation_parts.connecteam.enqueue_connecteam_import") as queued,
        ):
            for path in (
                "connecteam-imports/other-brand.pdf",
                upload_name(self.client_b.pk, "connecteam-imports", ".pdf"),
            ):
                assert await send(path) == "Invalid PDF upload path."
            assert not queued.called
            assert await send(
                upload_name(self.client_a.pk, "connecteam-imports", ".pdf")
            ) is True
            assert queued.called

    @pytest.mark.asyncio
    async def test_a_report_to_import_cannot_name_a_file(self):
        parsed = SimpleNamespace(raw_pairs=[("a", "b")], page_texts=["a"], images=[])
        matches = [
            MatchResult(pdf_label="Photo", field_id=self.question.id, pdf_value=value)
            for value in (OTHER, "12 cans")
        ]
        with (
            patch("recaps.connecteam.parse_pdf_bytes", return_value=parsed),
            patch("recaps.connecteam.match_fields", return_value=matches),
        ):
            sent = base64.b64encode(b"%PDF-1.4 fake").decode()
            assert await self._do(
                self.client_a, IMPORT, eventId=str(self.event_1.id),
                customRecapTemplateId=str(self.form.id), pdfBase64=sent,
            ) is True
        values = CustomFieldValue.objects.values_list("value", flat=True)
        assert [value async for value in values] == ["12 cans"]

    def test_the_shared_page_opens_only_answers_that_a_save_checks(self):
        answer = CustomFieldValue.objects.create(
            custom_recap=self.custom, custom_field=self.question, created_by=self.staff
        )
        for key, opens in ((MINE, True), ("recap_files/9/abcdef", False)):
            for value in (key, STORE + key):
                answer.value = value
                answer.save()
                recap = CustomRecap.objects.get(pk=self.custom.pk)
                (field,) = recap_to_public_dict("custom", recap)["fields"]
                assert bool(answer_file_key(value)) is opens
                url = field["imageUrl"]
                assert (url and opens_now(url)) == (key if opens else None), value

    @pytest.mark.asyncio
    async def test_the_excel_opens_only_answers_that_a_save_checks(self):
        async def photos_after(user, value):
            await CustomFieldValue.objects.all().adelete()
            assert await (await self._saves(user))["answer"](value) is True, value
            assert await CustomFieldValue.objects.aexists()
            return await sync_to_async(excel_photos)(self.brand_a)

        await CustomRecapFile.objects.all().adelete()
        await RecapFile.objects.all().adelete()
        for user in (self.client_a, self.ba_user):
            for value in longer_answers(OTHER):
                assert await photos_after(user, value) == [], value
            mine = self._upload(user)
            (url,) = await photos_after(user, mine)
            assert opens_for_good(url) == mine
        site = "https://photos.example/a.jpg"
        for value in (site, f"see {site}", json.dumps([{"url": site}])):
            assert await photos_after(self.client_a, value) == [site]
