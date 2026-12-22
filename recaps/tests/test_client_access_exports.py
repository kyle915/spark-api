"""Ambassador names in what a brand downloads or reads in its Google Sheet."""

import io
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from strawberry.relay import to_base64

from recaps import models
from recaps.girlbeer_summary_export import build_grid, compute_girlbeer_summary
from recaps.ld_recaps_export import build_ld_recaps_grid
from recaps.ld_summary_export import (
    ProgramKpis,
    build_summary_grid,
    compute_ld_program_breakdowns,
    compute_ld_summary,
)
from recaps.recap_sheet_export import build_export_grid, rows_for_header
from tenants.models import User
from utils.tests.client_access_base import PRIVATE, ClientAccessCase

CUSTOM_XLSX = """mutation X($tenantId: ID) {
  exportCustomRecapsXlsx(input: { tenantId: $tenantId }) { success message }
}"""
XLSX = """mutation X($tenantId: ID) {
  exportRecapsXlsx(input: { tenantId: $tenantId }) { success message }
}"""
CAMPAIGN = """mutation P($ids: [ID!]!) {
  generateCampaignReportPdf(input: { recapIds: $ids }) { success message fileUrl }
}"""


@pytest.mark.django_db(transaction=True)
class TestExportedNames(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _recaps(self, _brands):
        # The whole name typed into the first-name box, and no name at all.
        User.objects.filter(pk=self.other_ba_user.pk).update(
            first_name="Omar Vandermeer", last_name=""
        )
        blank = self.create_ambassador(
            self._login("quinn.private2", "ambassador", first_name="", last_name="")
        )
        form = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        field = models.CustomField.objects.create(
            name="BA Name", custom_recap_template=form, created_by=self.staff,
            custom_field_type=models.CustomRecapFieldType.objects.create(
                name="text", created_by=self.staff
            ),
            recap_section=models.RecapSection.objects.create(
                name="Visit", tenant=self.brand_a, created_by=self.staff
            ),
        )
        self.recaps = []
        people: list[dict] = [
            {"ambassador": self.ba}, {"ambassador": self.other_ba},
            {"ambassador": blank}, {"external_ba_name": "Quentin Zimmerman"},
            {"external_ba_name": "Quinn Zane"},
            {"external_ba_name": "omar.private@test.com"},
        ]
        for person in people:
            shared = {
                "name": "Recap", "event": self.event_1, "approved": True,
                "created_by": self.staff, "updated_by": self.staff, **person,
            }
            legacy = models.Recap.objects.create(**shared)
            custom = models.CustomRecap.objects.create(
                tenant=self.brand_a, custom_recap_template=form,
                submitted_at=self.now, **shared,
            )
            models.CustomFieldValue.objects.create(
                value="Quinn Zimmerman", custom_recap=custom, custom_field=field,
                created_by=self.staff,
            )
            self.recaps += [
                to_base64("Recap", legacy.id), to_base64("CustomRecap", custom.id)
            ]

    @staticmethod
    def _check(text):
        for word in PRIVATE:
            assert word not in text, word
        assert "Quinn Z." in text and "Omar V." in text and "Quentin Z." in text

    def test_google_sheets(self):
        header = ["Brand Ambassador", "BA Name", "Date"]
        self._check(str(rows_for_header(self.brand_a, header)))
        self._check(str(build_export_grid(self.brand_a)))
        self._check(str(build_ld_recaps_grid(self.brand_a)[0]))
        summary = compute_ld_summary(self.brand_a)
        self._check(str(build_summary_grid(summary)[0]))
        self._check(str(build_summary_grid(
            summary, program_all=ProgramKpis(), program_years={},
            breakdowns=compute_ld_program_breakdowns(self.brand_a),
        )[0]))

    def test_two_people_with_one_short_name_stay_two_rows(self):
        summary = compute_girlbeer_summary(self.brand_a)
        self._check(str(build_grid(summary)))
        rows = [row for row in summary.by_ambassador if row["label"] == "Quinn Z."]
        assert [row["demos"] for row in rows] == [1, 1]

    async def _workbook(self, user, query):
        with patch("recaps.mutation_parts.exports.upload_bytes") as put, \
                patch("recaps.mutation_parts.exports.public_url", return_value="u"):
            await self.ask(
                user, query, tenantId=to_base64("TenantType", self.brand_a.id)
            )
        with zipfile.ZipFile(io.BytesIO(put.call_args.args[1])) as book:
            return "".join(book.read(name).decode() for name in book.namelist())

    @pytest.mark.asyncio
    async def test_excel(self):
        for query in (XLSX, CUSTOM_XLSX):
            self._check(await self._workbook(self.client_a, query))
            assert "Zimmerman" in await self._workbook(self.staff, query)

    @pytest.mark.asyncio
    async def test_campaign_pdf(self):
        page = {}

        def _html(_cls, html):
            page["html"] = html
            return SimpleNamespace(write_pdf=lambda **_kw: b"%PDF")

        with patch("utils.pdf_security.build_weasyprint_html", side_effect=_html), \
                patch("recaps.mutations.upload_bytes"), \
                patch("recaps.mutations.public_url", return_value="u"):
            data = await self.ask(self.client_a, CAMPAIGN, ids=self.recaps)
        assert data["generateCampaignReportPdf"]["success"], data
        self._check(page["html"])
