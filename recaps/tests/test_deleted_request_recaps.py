"""A recap leaves a brand's pages, files, emails and links with its request.

Deleting a request keeps the event and its recaps. Ignite staff still open
those recaps; the brand and its distributors do not. A recap with no request
behind it stays, and so does one on an event kept off the dashboard.
"""

import io
import json
import zipfile
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import sync_to_async
from django.core import mail, signing
from django.core.management import call_command
from django.db.models import Value
from django.test import AsyncClient, Client
from strawberry.relay import to_base64

from brand_insights import photo_wall
from brand_insights.models import BuyerPitchDeck, PhotoWallPin
from brand_insights.pitch_decks import _fresh_deck_photos
from events import models as em
from events.admin_payloads import retailer_visit_counts
from events.torch_retail_routing import EXECUTION_EVENT
from pilot.models import CanonicalVisit
from pilot.permissions import resolve_workspace_access
from pilot.workspaces import create_workspace_shared_link
from receipts.models import ConsumerReceipt
from recaps import models
from recaps.envelopes import RecapApprovedNotificationMailer
from recaps.program_share import _program_period_events_queryset, program_photos
from recaps.public_share_extras import PHOTO_ALBUM_SALT
from recaps.recap_tokens import make_recap_token
from recaps.weekly_digest import _shared_recaps_window
from tenants.insights.service import InsightsService
from utils.tests.client_access_base import ClientAccessCase

LIVE, GONE, LOOSE, ASIDE = "Live", "Gone", "Loose", "Aside"
SHOWN = {LIVE, LOOSE, ASIDE}
EVERY = {*SHOWN, GONE}

LISTS = """query L($recaps: RecapFiltersInput, $custom: CustomRecapFiltersInput) {
  recaps(filters: $recaps, first: 50) { totalCount edges { node { name } } }
  customRecaps(filters: $custom, first: 50) { totalCount edges { node { name } } }
  recapTypeCounts(filters: $custom) { total }
}"""
PAGES = {
    "legacy": "query R($uuid: ID!) { page: recap(uuid: $uuid) { name } }",
    "custom": "query R($uuid: ID) { page: customRecap(uuid: $uuid) { name } }",
}
SHEETS = {
    "legacy": """mutation X($tenantId: ID) {
      exportRecapsXlsx(input: { tenantId: $tenantId }) { success } }""",
    "custom": """mutation X($tenantId: ID) {
      exportCustomRecapsXlsx(input: { tenantId: $tenantId }) { success } }""",
}
ONE_SHEET = {
    "legacy": """mutation X($id: ID!) {
      done: exportRecapXlsx(input: { id: $id }) { success } }""",
    "custom": """mutation X($id: ID!) {
      done: exportCustomRecapXlsx(input: { id: $id }) { success } }""",
}
ONE_PDF = {
    "legacy": """mutation P($id: ID!) {
      done: generateRecapPdf(input: { id: $id }) { success } }""",
    "custom": """mutation P($id: ID!) {
      done: generateCustomRecapPdf(input: { id: $id }) { success } }""",
}
FILE = """mutation F($uuid: ID!) {
  done: recapFileDownloadUrl(input: { uuid: $uuid }) { success } }"""
CAMPAIGN = """mutation P($ids: [ID!]!) {
  done: generateCampaignReportPdf(input: { recapIds: $ids }) { success } }"""
SHARE = {
    "legacy": """mutation S($id: ID!) {
      done: shareRecapByEmail(input: {
        recapId: $id, recipients: ["buyer@store.test"] }) { success } }""",
    "custom": """mutation S($id: ID!) {
      done: shareRecapByEmail(input: {
        customRecapId: $id, recipients: ["buyer@store.test"] }) { success } }""",
}
SHARE_MANY = {
    "legacy": """mutation S($id: ID!) {
      done: shareRecapsByEmail(input: {
        recapIds: [$id], recipients: ["buyer@store.test"] }) { success } }""",
    "custom": """mutation S($id: ID!) {
      done: shareRecapsByEmail(input: {
        customRecapIds: [$id], recipients: ["buyer@store.test"] }) { success } }""",
}
MARK_SHARED = {
    "legacy": """mutation S($id: ID!) {
      done: markRecapsShared(input: { recapIds: [$id] }) { success } }""",
    "custom": """mutation S($id: ID!) {
      done: markRecapsShared(input: { customRecapIds: [$id] }) { success } }""",
}
APPROVE = {
    "legacy": """mutation A($id: ID!) {
      done: approveRecap(input: { id: $id, approved: true }) { success } }""",
    "custom": """mutation A($id: ID!) {
      done: approveCustomRecap(input: { id: $id, approved: true }) { success } }""",
}
THROUGH_RECEIPTS = """query R($filters: ConsumerReceiptFiltersInput) {
  receipts(filters: $filters, first: 50) { edges { node { event {
    name recaps { name } customRecaps { name } } } } } }"""
FIELD_EVENTS = """query F($tenantId: ID) {
  fieldMarketingEventRecaps(tenantId: $tenantId) { rows { name } } }"""


@pytest.mark.django_db(transaction=True)
class TestDeletedRequestRecaps(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _recaps(self, _brands):
        self.tenant_gid = to_base64("TenantType", self.brand_a.id)
        self.events: dict[str, Any] = {LIVE: self.event_1}
        for word in (GONE, LOOSE, ASIDE):
            _request, event, _distributor = self._demo(self.brand_a, f"Store {word}")
            em.Event.objects.filter(pk=event.pk).update(distributor=self.distributor_1)
            self.events[word] = event
        em.Request.objects.filter(event=self.events[GONE]).update(deleted_at=self.now)
        em.Event.objects.filter(pk=self.events[LOOSE].pk).update(request=None)
        em.Event.objects.filter(pk=self.events[ASIDE].pk).update(
            exclude_from_dashboard=True
        )
        self.pdf_type = self.create_file_type("PDF", extension=".pdf")
        photo = self.create_file_type("Photo", extension=".jpg")
        template = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        self.rows: dict[str, dict[str, models.Recap | models.CustomRecap]] = {
            "legacy": {}, "custom": {},
        }
        self.files: dict[str, dict[str, models.RecapFile | models.CustomRecapFile]] = {
            "legacy": {}, "custom": {},
        }
        for word, event in self.events.items():
            em.Event.objects.filter(pk=event.pk).update(name=f"{word} event")
            shared = {
                "name": word, "event": event, "approved": True,
                "ambassador": self.ba, "shared_at": self.now,
                "created_by": self.staff, "updated_by": self.staff,
            }
            legacy = models.Recap.objects.create(**shared)
            custom = models.CustomRecap.objects.create(
                tenant=self.brand_a, custom_recap_template=template,
                submitted_at=self.now, **shared,
            )
            self.rows["legacy"][word], self.rows["custom"][word] = legacy, custom
            self.files["legacy"][word] = models.RecapFile.objects.create(
                name=word, recap=legacy, file_type=photo, approved=True,
                file=f"recap_files/{word}-old.jpg", created_by=self.staff,
            )
            self.files["custom"][word] = models.CustomRecapFile.objects.create(
                name=word, custom_recap=custom, file_type=photo, approved=True,
                url=f"recap_files/{word}-new.jpg", created_by=self.staff,
            )

    def _readers(self):
        return (
            (self.client_a, SHOWN), (self.distributor_user, SHOWN), (self.staff, EVERY),
        )

    async def _done(self, user, query, **args) -> bool:
        with patch("recaps.mutations.build_recap_pdf", return_value=b"%PDF-1.4"), \
                patch("recaps.mutations.upload_bytes"), \
                patch("recaps.mutations.delete_blob"), \
                patch("recaps.mutation_parts.exports.upload_bytes"), \
                patch("recaps.mutation_parts.exports.public_url", return_value="u"):
            return (await self.ask(user, query, **args))["done"]["success"]

    @pytest.mark.asyncio
    async def test_lists_and_their_counts(self):
        args = {"recaps": {"tenantId": self.tenant_gid}, "custom": {"tenantId": self.tenant_gid}}
        for user, words in self._readers():
            data = await self.ask(user, LISTS, **args)
            for field in ("recaps", "customRecaps"):
                names = {edge["node"]["name"] for edge in data[field]["edges"]}
                assert names == words, (user.email, field)
                assert data[field]["totalCount"] == len(words), (user.email, field)
            assert data["recapTypeCounts"]["total"] == 2 * len(words), user.email

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_one_recap(self, kind):
        for user, words in self._readers():
            for word, row in self.rows[kind].items():
                data = await self.ask(user, PAGES[kind], uuid=str(row.uuid))
                assert bool(data["page"]) is (word in words), (user.email, word)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_excel_of_every_recap(self, kind):
        for user, words in self._readers():
            with patch("recaps.mutation_parts.exports.upload_bytes") as put, \
                    patch("recaps.mutation_parts.exports.public_url", return_value="u"):
                await self.ask(user, SHEETS[kind], tenantId=self.tenant_gid)
            with zipfile.ZipFile(io.BytesIO(put.call_args.args[1])) as book:
                text = "".join(book.read(name).decode() for name in book.namelist())
            found = {word for word in EVERY if f"{word} event" in text}
            assert found == words, user.email

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_files_of_one_recap(self, kind):
        for user, words in self._readers():
            for word, row in self.rows[kind].items():
                for query in (ONE_SHEET[kind], ONE_PDF[kind]):
                    done = await self._done(user, query, id=str(row.id))
                    assert done is (word in words), (user.email, word, query)
                done = await self._done(
                    user, FILE, uuid=str(self.files[kind][word].uuid)
                )
                assert done is (word in words), (user.email, word)

    @pytest.mark.asyncio
    async def test_campaign_pdf(self):
        ids = [
            to_base64(name, row.id)
            for name, kind in (("Recap", "legacy"), ("CustomRecap", "custom"))
            for row in self.rows[kind].values()
        ]
        for user, words in self._readers():
            with patch(
                "recaps.mutations.build_campaign_report_pdf", return_value=b"%PDF"
            ) as build, patch("recaps.mutations.public_url", return_value="u"):
                assert await self._done(user, CAMPAIGN, ids=ids), user.email
            used = [*build.call_args.args, *build.call_args.kwargs.values()]
            (recaps,) = [arg for arg in used if isinstance(arg, list) and arg]
            names = [row[0].name if isinstance(row, tuple) else row.name for row in recaps]
            assert sorted(names) == sorted([*words, *words])
        gone = [to_base64("Recap", self.rows["legacy"][GONE].id)]
        assert await self._done(self.client_a, CAMPAIGN, ids=gone) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_share_by_email(self, kind):
        # A recap the brand filed itself follows the same rule.
        model = type(self.rows[kind][GONE])
        for filed_by in (self.staff, self.client_a):
            await model.objects.aupdate(created_by=filed_by)
            for query in (SHARE[kind], SHARE_MANY[kind]):
                for user, words in ((self.client_a, SHOWN), (self.staff, EVERY)):
                    for word, row in self.rows[kind].items():
                        mail.outbox = []
                        done = await self._done(user, query, id=str(row.id))
                        assert done is (word in words), (user.email, word, query)
                        assert bool(mail.outbox) is (word in words)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_mark_as_shared(self, kind):
        for user, words in ((self.client_a, SHOWN), (self.staff, EVERY)):
            for word, row in self.rows[kind].items():
                done = await self._done(user, MARK_SHARED[kind], id=str(row.id))
                assert done is (word in words), (user.email, word)

    @pytest.fixture
    def post(self, settings):
        """Who the brand's approval emails and connected systems heard about."""
        settings.CLOUD_TASKS_SECRET = "queue-secret"
        heard = SimpleNamespace(mails=[], hooks=[], pdfs=[])

        async def pdf(recap):
            heard.pdfs.append(recap.name)

        def hook(**notice):
            heard.hooks.append((notice["event_type"], notice["data"]["recapUuid"]))

        with patch.object(
            RecapApprovedNotificationMailer, "send_now",
            lambda mailer: heard.mails.append((mailer.recap.name, *mailer.to_emails)),
        ), patch("recaps.mutation_parts.notify._ensure_recap_pdf_for_notify", pdf), patch(
            "recaps.mutations._ensure_recap_pdf_for_notify", pdf
        ), patch(
            "recaps.mutation_parts.notify._resolve_recap_pdf_attachment", return_value=None
        ), patch("recaps.mutation_parts.notify.one_signal_client.send_push"), patch(
            "pilot.webhooks.dispatch_webhook_event", hook
        ):
            yield heard

    async def _not_yet_told(self, kind, **fields):
        model = type(self.rows[kind][LIVE])
        await model.objects.aupdate(client_notified_at=None, **fields)

    async def _stamped(self, kind):
        model = type(self.rows[kind][LIVE])
        told = model.objects.filter(client_notified_at__isnull=False)
        return {name async for name in told.values_list("name", flat=True)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_approving_tells_the_brand(self, kind, post):
        await self._not_yet_told(kind, approved=False)
        for row in self.rows[kind].values():
            assert await self._done(self.staff, APPROVE[kind], id=str(row.id))
            await row.arefresh_from_db()
            assert row.approved is True
        assert {name for name, *_to in post.mails} == SHOWN
        assert {to for _name, *everyone in post.mails for to in everyone} >= {
            self.client_a.email, self.distributor_user.email,
        }
        assert set(post.pdfs) == SHOWN
        shown = {str(self.rows[kind][word].uuid) for word in SHOWN}
        for notice in ("recap.approved", "event.completed"):
            assert {uuid for name, uuid in post.hooks if name == notice} == shown
        # Not marked as told, so it can still be sent if the request comes back.
        assert await self._stamped(kind) == SHOWN

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    async def test_an_approval_email_already_queued(self, kind, post):
        await self._not_yet_told(kind)
        web = AsyncClient()
        for row in self.rows[kind].values():
            answer = await web.post(
                "/api/tasks/recap-approved-notify",
                json.dumps({"recap_id": row.id, "recap_kind": kind}),
                content_type="application/json",
                headers={"X-Tasks-Secret": "queue-secret"},
            )
            assert answer.status_code == 200
        assert {name for name, *_to in post.mails} == set(post.pdfs) == SHOWN
        assert await self._stamped(kind) == SHOWN

    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    def test_sending_approval_emails_again(self, kind, post):
        type(self.rows[kind][LIVE]).objects.update(client_notified_at=None)
        out = io.StringIO()
        since = (self.now - timedelta(days=3)).date().isoformat()
        call_command(
            "resend_recap_approved_since", since=since, kind=kind, stdout=out
        )
        assert {name for name, *_to in post.mails} == set(post.pdfs) == SHOWN
        assert f"#{self.rows[kind][GONE].id} recipients=0" in out.getvalue()
        assert f"sent={len(SHOWN)} " in out.getvalue()
        post.mails.clear()
        em.Request.objects.filter(event=self.events[GONE]).update(deleted_at=None)
        call_command(
            "resend_recap_approved_since", since=since, kind=kind, stdout=io.StringIO()
        )
        assert {name for name, *_to in post.mails} == {GONE}

    @pytest.mark.parametrize("kind", ["legacy", "custom"])
    def test_links_already_sent(self, kind):
        web = Client()
        with patch("recaps.share_views.render_shared_recap_pdf", return_value=b"%PDF"):
            for word, row in self.rows[kind].items():
                link = f"/api/public/recap/{make_recap_token(kind, row.id)}"
                expected = 200 if word in SHOWN else 404
                assert web.get(link).status_code == expected, word
                assert web.get(f"{link}/pdf").status_code == expected, word
                for page, body in (
                    ("comments", {"name": "Pat", "body": "Nice"}),
                    ("signoff", {"status": "looks_good"}),
                ):
                    answer = web.post(
                        f"{link}/{page}", json.dumps(body), content_type="application/json"
                    )
                    assert (answer.status_code == 404) is (word not in SHOWN), (word, page)

    def test_weekly_email(self):
        window = (self.now - timedelta(days=1), self.now + timedelta(days=1))
        links = _shared_recaps_window(self.brand_a.id, window)
        assert sorted(link.name for link in links) == sorted([*SHOWN, *SHOWN])

    def test_store_visit_counts(self):
        visits = retailer_visit_counts(self.brand_a.id)
        for word, event in self.events.items():
            assert visits.get(event.retailer_id, 0) == (1 if word in SHOWN else 0), word

    def test_program_page(self):
        period = _program_period_events_queryset(self.brand_a.id)
        assert {event.name.split()[0] for event in period} == SHOWN
        with patch(
            "recaps.program_share.public_url", side_effect=lambda name, **_kw: f"https://x/{name}"
        ):
            urls = " ".join(item["url"] for item in program_photos(self.brand_a.id))
        # The page shows photos of the recaps its totals count, so an event kept
        # off the dashboard has none here.
        assert {word for word in EVERY if word in urls} == SHOWN - {ASIDE}

    def test_photo_wall_and_saved_albums(self):
        access = resolve_workspace_access(self.client_a, self.brand_a)
        photos = self.files["custom"]
        for photo in photos.values():
            PhotoWallPin.objects.create(tenant=self.brand_a, custom_recap_file=photo)
        ids: list[str | int] = [str(photo.id) for photo in photos.values()]
        shown = {str(photos[word].id) for word in SHOWN}
        album = signing.dumps({"t": self.brand_a.id, "ids": ids}, salt=PHOTO_ALBUM_SALT)
        deck = BuyerPitchDeck(
            tenant=self.brand_a, title="Deck", token="deck", pinned_photo_ids=ids
        )
        with patch("brand_insights.photo_wall._image_url", return_value="https://x/1.jpg"):
            wall = photo_wall.get_photo_wall(access)["photos"]
            page = Client().get(f"/api/public/photo-album/{album}")
            assert {str(photo["id"]) for photo in wall} == shown
            assert {str(photo["id"]) for photo in _fresh_deck_photos(deck)} == shown
            assert {photo["id"] for photo in page.json()["photos"]} == shown
            # A new album or deck still has to name photos the brand can use.
            with pytest.raises(PermissionError):
                photo_wall.resolve_deck_photos(self.brand_a.id, requested_photo_ids=ids)
        assert len(photo_wall.list_pinned_photo_refs(access)) == len(shown)

    def test_feedback_insights(self):
        for recap in self.rows["legacy"].values():
            models.ConsumerFeedback.objects.create(recap=recap, created_by=self.staff)
        with patch.object(InsightsService, "_require_openai_key"):
            rows = InsightsService(self.brand_a)._get_feedback_queryset()
        assert {row.recap.name for row in rows} == SHOWN

    @pytest.mark.asyncio
    async def test_field_events(self):
        def _as_event(queryset):
            return queryset.annotate(_recap_type=Value(EXECUTION_EVENT))

        with patch("events.field_marketing_recaps.with_recap_type", _as_event), patch(
            "events.field_marketing_recaps._require_torch_user", return_value=self.brand_a
        ):
            for user, words in self._readers():
                data = await self.ask(user, FIELD_EVENTS, tenantId=self.tenant_gid)
                text = str(data["fieldMarketingEventRecaps"]["rows"])
                assert {word for word in EVERY if word in text} == words, user.email

    def test_visit_link(self):
        access = resolve_workspace_access(self.client_a, self.brand_a)
        web = Client()
        for word, event in self.events.items():
            visit = CanonicalVisit.objects.create(
                tenant=self.brand_a, event=event, store_label=word,
                visit_date=self.now.date(),
            )
            link = create_workspace_shared_link(access, visit_uuid=str(visit.uuid))
            answer = web.get(f"/api/public/workspace-share/{link.token}")
            assert answer.status_code == (200 if word in SHOWN else 404), word

    @pytest.mark.asyncio
    async def test_recaps_read_through_an_event(self):
        @sync_to_async
        def _receipts():
            for event in self.events.values():
                ConsumerReceipt.objects.create(
                    tenant=self.brand_a, event=event, image="receipts/one.jpg"
                )

        await _receipts()
        for user, words in ((self.client_a, SHOWN), (self.staff, EVERY)):
            data = await self.ask(
                user, THROUGH_RECEIPTS, filters={"tenantId": self.tenant_gid}
            )
            events = [edge["node"]["event"] for edge in data["receipts"]["edges"]]
            for field in ("recaps", "customRecaps"):
                names = {row["name"] for event in events for row in event[field]}
                assert names == words, (user.email, field)
