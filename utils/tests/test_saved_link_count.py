"""private_media_audit --db: totals of saved addresses, and nothing but totals."""

from __future__ import annotations

from importlib import import_module
from io import StringIO

import pytest
from django.apps import apps
from django.core.management import call_command

from academy.models import TrainingHub, TrainingResource
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from utils import saved_link_count
from utils.private_media import media_url
from utils.saved_link_count import count_saved_links
from utils.tests.media_links import API, STORE, old_link, turn_on

SECRET = "zebra-crossing"  # stands for anything that must not be printed


def test_every_listed_column_exists():
    listed = {*saved_link_count.RENEWED_ON_READ, *saved_link_count.BARE_KEYS_OPEN}
    searched = {
        f"{model._meta.label}.{field.name}" for model, field in saved_link_count._columns()
    }
    assert listed - searched == set()


# The module that reads each column back, and the folder lists it reads it with.
READERS = {
    "academy.TrainingResource.url": ("academy.training_views", "BRAND_HELP_FOLDERS"),
    "ambassadors.Ambassador.headshot": ("utils.stored_links", "BA_PROFILE_FOLDERS"),
    "ambassadors.Ambassador.resume": ("utils.stored_links", "BA_PROFILE_FOLDERS"),
    "ambassadors.AmbassadorFile.url": ("ambassadors.types", "BA_PROFILE_FOLDERS"),
    "ambassadors.AmbassadorPhoto.image": ("utils.stored_links", "BA_PROFILE_FOLDERS"),
    "brand_insights.BuyerPitchDeck.snapshot_payload": (
        "brand_insights.pitch_decks", "BRAND_PICTURE_FOLDERS", "RECAP_FILE_FOLDERS",
    ),
    "chats.ChatMessageAttachment.file": ("chats.types", "CHAT_FILE_FOLDERS"),
    "documents.AmbassadorDocument.file": ("documents.types", "DOCUMENT_FOLDERS"),
    "events.Product.image": ("events.types", "CATALOG_PICTURE_FOLDERS"),
    "events.Request.notes": ("events.case_drop_proof", "_PHOTO_FOLDER"),
    "jobs.BriefingTemplateAttachment.url": ("jobs.file_links", "JOB_FILE_FOLDERS"),
    "jobs.CompanyFile.url": ("jobs.file_links", "JOB_FILE_FOLDERS"),
    "jobs.JobBriefingAttachment.url": ("jobs.file_links", "JOB_FILE_FOLDERS"),
    "jobs.JobFile.url": ("jobs.file_links", "JOB_FILE_FOLDERS"),
    "jobs.JobRequirementFile.url": ("jobs.file_links", "JOB_FILE_FOLDERS"),
    "pilot.CostEvidenceLink.proof_url": ("pilot.proof_links", "COST_PROOF_FOLDERS"),
    "pilot.WorkspaceAuditLog.metadata": ("jobboard.config", "BRAND_HELP_FOLDERS"),
    "product_knowledge.KnowledgeSource.url": ("product_knowledge.documents", "JOB_FILE_FOLDERS"),
    "receipts.ConsumerReceipt.image": ("receipts.types", "SHOPPER_RECEIPT_FOLDERS"),
    "receipts.ReceiptCampaign.hero_image": ("receipts.views", "CATALOG_PICTURE_FOLDERS"),
    "receipts.ReceiptCampaign.product_image": ("receipts.views", "CATALOG_PICTURE_FOLDERS"),
    "recaps.CustomFieldValue.value": ("utils.stored_links", "RECAP_FILE_FOLDERS"),
    "recaps.CustomRecapFile.url": ("utils.stored_links", "RECAP_FILE_FOLDERS"),
    "recaps.RecapFile.file": ("utils.stored_links", "RECAP_FILE_FOLDERS"),
    "tenants.BrandKitProposal.proposed_prep_links": ("tenants.brand_kit", "BRAND_HELP_FOLDERS"),
    "tenants.Tenant.checkin_resources": ("tenants.types", "BRAND_HELP_FOLDERS"),
    "tenants.Tenant.checkin_training_url": ("events.event_confirmations", "BRAND_HELP_FOLDERS"),
    "tenants.Tenant.image": ("tenants.types", "CATALOG_PICTURE_FOLDERS"),
    "tenants.TenantCommentInsight.payload": (
        "tenants.brand_kit_studio", "CATALOG_PICTURE_FOLDERS",
    ),
    "tenants.User.image": ("tenants.types", "USER_PICTURE_FOLDERS"),
}
# Read with the folder of one brand, which no list can name.
ONE_BRAND = {"pilot.ProviderImportRow.raw_row"}


def test_each_column_is_searched_in_the_folders_it_is_read_from():
    """A folder that is missing here makes a file look spare, and it is deleted."""
    assert READERS.keys() | ONE_BRAND == saved_link_count.RENEWED_ON_READ.keys()
    for column, (module, *names) in READERS.items():
        read = set()
        for name in names:
            folders = getattr(import_module(module), name)
            read |= {folders} if isinstance(folders, str) else set(folders)
        assert set(saved_link_count.RENEWED_ON_READ[column]) == read, column


@pytest.mark.django_db(transaction=True)
class TestSavedLinkCount(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        turn_on(settings)
        self.tenant = self.create_tenant(name=f"Brand {SECRET}", slug="count-brand")
        self.hub = TrainingHub.objects.create(tenant=self.tenant, title="Guide", code="CNT-1")

    def _resource(self, url):
        return TrainingResource.objects.create(hub=self.hub, title="t", kind="link", url=url)

    def _count(self, column):
        return next(count for count in count_saved_links() if count.column == column)

    def test_each_kind_is_counted_once(self):
        for url in (
            f"{STORE}training-assets/{SECRET}.pdf",
            f"gs://bkt/documents/{SECRET}.pdf",  # not a folder for training pages
            old_link(f"training-assets/{SECRET}.pdf"),
            old_link(f"documents/{SECRET}.pdf"),
            media_url(f"training-assets/{SECRET}.pdf", durable=True),
            f"{API}/api/public/media/o/s0.{SECRET}.bad/a.pdf",
            f"training-assets/{SECRET}.pdf",
            # Not ours, and not counted:
            f"https://storage.googleapis.com/other/{SECRET}.pdf",
            f"https://elsewhere.example/{SECRET}.pdf",
            "/training/page",
            "",
        ):
            self._resource(url)
        count = self._count("academy.TrainingResource.url")
        assert (count.direct, count.expiring, count.lasting) == (2, 2, 1)
        assert (count.unreadable, count.bare) == (1, 1)
        assert count.needs_look == 2
        assert count.error == ""

    def test_addresses_inside_saved_json_are_found(self):
        self.tenant.checkin_resources = [
            {"label": "a", "kind": "pdf", "url": f"{STORE}training-assets/{SECRET}.pdf"},
            {"label": "b", "kind": "pdf", "url": old_link(f"training-assets/{SECRET}.pdf")},
        ]
        self.tenant.save(update_fields=["checkin_resources"])
        count = self._count("tenants.Tenant.checkin_resources")
        assert (count.direct, count.expiring, count.needs_look) == (1, 1, 0)

    def test_a_column_nobody_listed_needs_a_look(self):
        self.tenant.ba_product_notes = f"See {STORE}training-assets/{SECRET}.pdf, and call."
        self.tenant.save(update_fields=["ba_product_notes"])
        count = self._count("tenants.Tenant.ba_product_notes")
        assert (count.direct, count.needs_look) == (1, 1)

    def test_the_report_holds_totals_only_and_changes_nothing(self):
        self._resource(f"{STORE}training-assets/{SECRET}.pdf")
        self.tenant.image = f"{SECRET}/logo.png"
        self.tenant.save(update_fields=["image"])
        before = self._rows()
        out = StringIO()
        call_command("private_media_audit", "--db-only", stdout=out)
        text = out.getvalue()
        assert SECRET not in text
        assert "http" not in text.split("Saved addresses", 1)[1]
        assert "objects listed" not in text
        assert "Tenant.image: (other)=1" in text
        (line,) = [row for row in text.splitlines() if row.startswith("academy.TrainingResource.url")]
        assert line.split()[1:] == ["1", "0", "0", "0", "0", "0"]
        assert "0 could not be counted" in text
        assert self._rows() == before

    def test_an_error_is_named_without_its_text(self, monkeypatch):
        self._resource(f"{STORE}training-assets/{SECRET}.pdf")

        def _broken(*args):
            raise ValueError(f"bad value {SECRET}")

        monkeypatch.setattr(saved_link_count, "_add_address", _broken)
        out = StringIO()
        call_command("private_media_audit", "--db-only", stdout=out)
        text = out.getvalue()
        assert SECRET not in text
        assert "not counted (ValueError)" in text
        assert "1 could not be counted" in text

    def _rows(self):
        return (
            list(TrainingResource.objects.values_list("id", "url")),
            list(apps.get_model("tenants.Tenant").objects.values_list("id", "image")),
        )
