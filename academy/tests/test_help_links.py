"""Training pages, check-in buttons and prep links that point at our own files.

A saved plain address, or a saved link that lasted a day, must come back as a
link that keeps opening: on the public pages, in the studios, and in emails.
"""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.test import Client
from django.utils import timezone

from academy.models import TrainingHub, TrainingResource
from ambassadors.checkin_web import build_public_context, build_tenant_context
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from config.schema_client import schema_clients
from events.event_confirmations import (
    EventConfirmationMailer,
    email_training_resources,
    training_url_for,
)
from events.models import EventConfirmation
from jobboard.config import build_generic_job_board_config
from product_knowledge import documents
from recaps.store_prep_kit import build_store_prep_kit
from tenants.models import BrandKitProposal, Tenant
from tenants.standing_checkin import apply_resources
from utils.private_media import media_url
from utils.tests.media_links import BUCKET, STORE, old_link, opens_for_good, turn_on
from utils.uploaded_files import FILE_REFUSED, upload_name

GUIDE = "training-assets/7/guide.pdf"
SHEET = "training-assets/7/sheet.pdf"
SETUP = "brand-kit/setup/7/table.jpg"
OUTSIDE = "https://www.youtube.com/watch?v=abcdefghijk"
PRIVATE = STORE + "documents/private.pdf"
OTHER_BRAND = "training-assets/99/guide.pdf"

STUDIO = """query Q($t: ID!) { brandTrainingStudio(tenantId: $t) {
  resources { title url embedUrl } } }"""
UPSERT = """mutation M($input: UpsertTrainingResourceInput!) {
  upsertTrainingResource(input: $input) {
    success message studio { resources { title url } } } }"""
PROPOSE = """mutation P($input: ProposeBrandKitUpdateInput!) {
  proposeBrandKitUpdate(input: $input) {
    success message proposal { id proposedPrepLinks { label url } } } }"""
REVIEW = """mutation R($input: ReviewBrandKitProposalInput!) {
  reviewBrandKitProposal(input: $input) {
    success message brandKit { trainingUrl prepLinks { label url } } } }"""
KIT = """query K($t: ID!) { brandKit(tenantId: $t) {
  trainingUrl prepLinks { label url }
  pendingProposals { proposedPrepLinks { label url } } } }"""
TENANT = "query T($id: ID!) { tenant(id: $id) { checkinResources { label url } } }"
CONFIG = """mutation C($input: UpdateStandingCheckinConfigInput!) {
  updateStandingCheckinConfig(input: $input) {
    success message resources { label url } } }"""


def _by_label(rows, name="label"):
    return {row[name]: row["url"] for row in rows}


@pytest.mark.django_db(transaction=True)
class TestHelpLinks(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        turn_on(settings)
        self.schema = schema_clients
        self.endpoint = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(
            name="Help Brand",
            slug="help-brand",
            checkin_resources=[
                {"label": "Guide", "kind": "pdf", "url": STORE + GUIDE},
                {"label": "Sheet", "kind": "pdf", "url": old_link(SHEET)},
                {"label": "Table", "kind": "image", "url": STORE + SETUP},
                {"label": "Video", "kind": "link", "url": OUTSIDE},
                {"label": "Other", "kind": "link", "url": PRIVATE},
            ],
            checkin_training_url=old_link(GUIDE),
        )
        self.admin = self.create_user(
            username="help-admin@igniteproductions.co",
            email="help-admin@igniteproductions.co",
            role=self.roles["spark_admin"],
        )
        self.member = self.create_user(
            username="help-member@example.com",
            email="help-member@example.com",
            role=self.roles["client"],
        )
        self.create_tenanted_user(user=self.member, tenant=self.tenant)
        self.hub = TrainingHub.objects.create(
            tenant=self.tenant, code="HLP-TEST01", title="Help hub"
        )
        for order, (title, kind, url) in enumerate(
            [
                ("Guide", "pdf", STORE + GUIDE),
                ("Sheet", "pdf", old_link(SHEET)),
                ("Video", "video", OUTSIDE),
                ("Page", "page", "/training/help/page"),
                ("Other", "pdf", PRIVATE),
            ]
        ):
            TrainingResource.objects.create(
                hub=self.hub, title=title, kind=kind, url=url, order=order
            )

    def _check(self, urls, *, image=True):
        assert opens_for_good(urls["Guide"]) == GUIDE
        assert opens_for_good(urls["Sheet"]) == SHEET
        if image:
            assert opens_for_good(urls["Table"]) == SETUP
        assert urls["Video"] == OUTSIDE
        # A file outside the folders these links are filled from is not opened.
        assert urls["Other"] == PRIVATE

    async def _run(self, query, variables, user):
        res = await self._execute_query_authenticated(
            query, variables, user, self.endpoint
        )
        assert res.errors is None, res.errors
        return res.data

    # -- training pages ---------------------------------------------------

    def test_public_training_page(self):
        body = Client().get(f"/api/public/training/{self.hub.code}").json()
        urls = _by_label(body["resources"], "title")
        self._check(urls, image=False)
        assert urls["Page"] == "/training/help/page"

    @pytest.mark.asyncio
    async def test_training_studio(self):
        data = await self._run(STUDIO, {"t": str(self.tenant.id)}, self.member)
        rows = data["brandTrainingStudio"]["resources"]
        self._check(_by_label(rows, "title"), image=False)
        assert "youtube-nocookie" in rows[2]["embedUrl"]

    @pytest.mark.asyncio
    async def test_saving_an_upload_keeps_a_lasting_link(self):
        async def save(title, url):
            data = await self._run(
                UPSERT,
                {"input": {"tenantId": str(self.tenant.id), "title": title, "url": url}},
                self.member,
            )
            out = data["upsertTrainingResource"]
            if not out["success"]:
                return out["message"]
            row = await TrainingResource.objects.aget(hub=self.hub, title=title)
            return row.url

        upload = upload_name(self.member.pk, "products/training-hub", ".pdf")
        assert opens_for_good(await save("New", old_link(upload, days=0))) == upload
        assert await save("Outside", OUTSIDE) == OUTSIDE
        assert await save("Typed", "https://example.com/" + GUIDE) == (
            "https://example.com/" + GUIDE
        )
        # A file that somebody else uploaded.
        for number, url in enumerate(
            (PRIVATE, STORE + GUIDE, old_link(GUIDE), old_link("documents/private.pdf"))
        ):
            assert await save(f"Typed {number}", url) == FILE_REFUSED
        # The page sends back what it was shown.
        shown = media_url(GUIDE, durable=True)
        assert await save("Again", shown) == shown

    @pytest.mark.asyncio
    async def test_editing_a_row_keeps_its_file(self):
        row = await TrainingResource.objects.aget(hub=self.hub, title="Other")
        data = await self._run(
            UPSERT,
            {
                "input": {
                    "tenantId": str(self.tenant.id), "resourceId": str(row.pk),
                    "title": "Renamed", "url": PRIVATE,
                }
            },
            self.member,
        )
        assert data["upsertTrainingResource"]["success"] is True, data
        await row.arefresh_from_db()
        assert (row.title, row.url) == ("Renamed", PRIVATE)

    async def _save_guide(self, url, **extra):
        fields = {"tenantId": str(self.tenant.id), "title": "Typed", "url": url, **extra}
        data = await self._run(UPSERT, {"input": fields}, self.member)
        return data["upsertTrainingResource"]

    @pytest.mark.asyncio
    async def test_a_long_address_is_refused_and_never_cut(self):
        start = f"https://storage.googleapis.com/{BUCKET}/{OTHER_BRAND}"
        address = start.replace(f"/{BUCKET}", f"{'/' * (501 - len(start))}{BUCKET}")
        assert len(address) == 500
        outside = "https://example.com/".ljust(500, "a")
        for url in (address + "/../a", outside + "a", f" {outside}a "):
            out = await self._save_guide(url)
            assert (out["success"], out["message"]) == (
                False, "URL must be 500 characters or fewer.",
            )
        assert not await TrainingResource.objects.filter(title="Typed").aexists()
        assert (await self._save_guide(f" {outside} "))["success"] is True
        row = await TrainingResource.objects.aget(hub=self.hub, title="Typed")
        assert row.url == outside

    @pytest.mark.asyncio
    async def test_a_page_path_does_not_stand_for_a_file(self):
        assert (await self._save_guide(f"/{OTHER_BRAND}"))["success"] is True
        row = await TrainingResource.objects.aget(hub=self.hub, title="Typed")
        for url in (STORE + OTHER_BRAND, old_link(OTHER_BRAND)):
            out = await self._save_guide(url, resourceId=str(row.pk))
            assert (out["success"], out["message"]) == (False, FILE_REFUSED)
        await row.arefresh_from_db()
        assert row.url == f"/{OTHER_BRAND}"

    # -- check-in pages and emails ----------------------------------------

    def test_check_in_pages(self):
        event = self.create_event(
            name="Shift", tenant=self.tenant, address="1 Main St", date=timezone.now()
        )
        for payload in (build_tenant_context(self.tenant), build_public_context(event)):
            self._check(_by_label(payload["resources"]))
            assert opens_for_good(payload["trainingUrl"]) == GUIDE
        self._check(_by_label(build_store_prep_kit(event)["resources"]))

    def test_an_address_without_https_still_opens(self):
        self.tenant.checkin_resources = None
        self.tenant.checkin_training_url = (STORE + GUIDE).removeprefix("https://")
        assert opens_for_good(training_url_for(self.tenant)) == GUIDE

    def test_confirmation_email(self):
        assert opens_for_good(training_url_for(self.tenant)) == GUIDE
        urls = _by_label(email_training_resources(self.tenant))
        assert "Table" not in urls  # pictures are not email buttons
        self._check(urls, image=False)

        row = EventConfirmation.objects.create(
            tenant=self.tenant,
            ba_name="Sample",
            ba_email="sample@example.com",
            store_name="Store",
            starts_at=timezone.now() + timedelta(days=2),
        )
        html = EventConfirmationMailer(
            row, EventConfirmation.STAGE_BOOKED
        ).envelope().render_template()
        assert urls["Guide"] in html
        assert STORE + GUIDE not in html

    def test_job_board(self):
        config = build_generic_job_board_config(self.tenant)
        assert opens_for_good(config.training_url) == GUIDE
        config = build_generic_job_board_config(
            self.tenant, metadata={"training_url": STORE + SHEET}
        )
        assert opens_for_good(config.training_url) == SHEET

    @pytest.mark.asyncio
    async def test_check_in_studio(self):
        data = await self._run(TENANT, {"id": str(self.tenant.id)}, self.admin)
        self._check(_by_label(data["tenant"]["checkinResources"]))

        data = await self._run(
            CONFIG,
            {
                "input": {
                    "tenantId": str(self.tenant.id),
                    "resources": [
                        {"label": "New", "kind": "pdf", "url": old_link(SHEET, days=0)},
                        {"label": "Video", "kind": "link", "url": OUTSIDE},
                    ],
                }
            },
            self.admin,
        )
        assert data["updateStandingCheckinConfig"]["success"] is True, data
        saved = await Tenant.objects.aget(pk=self.tenant.pk)
        urls = _by_label(saved.checkin_resources)
        assert opens_for_good(urls["New"]) == SHEET
        assert urls["Video"] == OUTSIDE
        assert opens_for_good(saved.checkin_training_url) == SHEET

    def test_bad_rows_are_still_refused(self):
        rows: list[list[Any]] = [[{"label": "x", "url": ""}], ["nope"], [{"label": "x"}]]
        for bad in rows:
            with pytest.raises(ValueError):
                apply_resources(self.tenant, bad, clear=False)

    # -- brand kit ----------------------------------------------------------

    @pytest.mark.asyncio
    async def test_prep_links_from_proposal_to_live(self):
        tid = str(self.tenant.id)

        async def propose(*links):
            data = await self._run(
                PROPOSE,
                {"input": {"tenantId": tid, "proposedPrepLinks": list(links)}},
                self.member,
            )
            return data["proposeBrandKitUpdate"]

        upload = upload_name(self.member.pk, "products/training-prep", ".pdf")
        out = await propose(
            {"label": "New", "kind": "pdf", "url": old_link(upload, days=0)},
            # The rows that the brand has now.
            {"label": "Guide", "kind": "pdf", "url": media_url(GUIDE, durable=True)},
            {"label": "Sheet", "kind": "pdf", "url": old_link(SHEET)},
            {"label": "Table", "kind": "image", "url": STORE + SETUP},
            {"label": "Video", "kind": "link", "url": OUTSIDE},
            {"label": "Other", "kind": "link", "url": PRIVATE},
        )
        assert out["success"] is True, out
        urls = _by_label(out["proposal"]["proposedPrepLinks"])
        assert opens_for_good(urls["New"]) == upload
        self._check(urls)
        stored = await BrandKitProposal.objects.aget(tenant=self.tenant)
        self._check(_by_label(stored.proposed_prep_links))

        # A file that somebody else uploaded, for this brand or another one.
        for key in ("training-assets/other-brand.pdf", "products/a.jpg", "documents/a.pdf"):
            for url in (STORE + key, old_link(key)):
                refused = await propose({"label": "X", "kind": "pdf", "url": url})
                assert (refused["success"], refused["message"]) == (False, FILE_REFUSED)

        # A proposal saved before this change is healed when it is read.
        await BrandKitProposal.objects.filter(pk=stored.pk).aupdate(
            proposed_prep_links=[
                {"label": "Guide", "kind": "pdf", "url": old_link(GUIDE)}
            ]
        )
        data = await self._run(KIT, {"t": tid}, self.member)
        kit = data["brandKit"]
        self._check(_by_label(kit["prepLinks"]))
        assert opens_for_good(kit["trainingUrl"]) == GUIDE
        pending = kit["pendingProposals"][0]["proposedPrepLinks"]
        assert opens_for_good(pending[0]["url"]) == GUIDE

        data = await self._run(
            REVIEW,
            {"input": {"proposalId": out["proposal"]["id"], "decision": "APPROVE"}},
            self.admin,
        )
        assert data["reviewBrandKitProposal"]["success"] is True, data
        saved = await sync_to_async(Tenant.objects.get)(pk=self.tenant.pk)
        assert opens_for_good(saved.checkin_resources[0]["url"]) == GUIDE

    @pytest.mark.asyncio
    async def test_a_page_path_among_prep_links_does_not_stand_for_a_file(self):
        async def propose(url):
            link = {"label": "Page", "kind": "pdf", "url": url}
            fields = {"tenantId": str(self.tenant.id), "proposedPrepLinks": [link]}
            data = await self._run(PROPOSE, {"input": fields}, self.member)
            return data["proposeBrandKitUpdate"]

        out = await propose(f"/{OTHER_BRAND}")
        data = await self._run(
            REVIEW,
            {"input": {"proposalId": out["proposal"]["id"], "decision": "APPROVE"}},
            self.admin,
        )
        assert data["reviewBrandKitProposal"]["success"] is True, data
        await self.tenant.arefresh_from_db()
        assert self.tenant.checkin_resources[0]["url"] == f"/{OTHER_BRAND}"
        for url in (STORE + OTHER_BRAND, old_link(OTHER_BRAND)):
            out = await propose(url)
            assert (out["success"], out["message"]) == (False, FILE_REFUSED)

    # -- answers from brand documents ---------------------------------------

    def test_brand_documents_are_read_by_key(self):
        refs = {(d.location, d.is_blob) for d in documents.discover(self.tenant)}
        assert (GUIDE, True) in refs
        assert (SHEET, True) in refs
        assert not any("private.pdf" in location for location, _ in refs)
        assert ("https://client.igniteproductions.co/training/help/page", False) in refs
        assert "googleapis" not in json.dumps(sorted(refs))
