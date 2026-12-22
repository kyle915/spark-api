"""One rule for every copy of a recap: which answers show outside Ignite staff."""

import ast
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import Client
from strawberry.relay import to_base64

from recap_decks.no_product import _is_note
from recaps import models
from recaps.feedback_themes import gather_comments
from recaps.field_sampling_report import field_callouts
from recaps.ld_recaps_export import build_ld_recaps_grid
from recaps.pdf import build_recap_pdf_html
from recaps.raw_excel_export import build_raw_recaps_xlsx
from recaps.recap_sheet_export import build_export_grid, rows_for_header
from recaps.recap_tokens import make_recap_token
from recaps.report_service import _collect_highlights
from recaps.scoped_ai import _custom_block
from recaps.shared_answers import is_private_label, shared_answer
from recaps.store_playbook import extract_playbook_tips
from recaps.store_signals import _gather_recap_free_text
from recaps.tenant_sentiment import gather_consumer_feedback
from recaps.types import _shared_answer
from utils.tests.client_access_base import ClientAccessCase

NAME, PHONE = "Quinn Zimmerman", "312-555-0142"
EMAIL, HOME = "quinn.private@test.com", "12 Vandermeer Street"

# (label, answer, what everyone outside Ignite staff reads)
ABOUT_THE_BA = [
    ("Your Name", NAME, "Quinn Z."),
    ("What is your full name?", NAME, "Quinn Z."),
    ("First and Last Name", NAME, "Quinn Z."),
    ("Name (First and Last)", NAME, "Quinn Z."),
    ("Full Name", NAME, "Quinn Z."),
    ("BA Name", NAME, "Quinn Z."),
    ("BA #2 full name", NAME, "Quinn Z."),
    ("Ambassador First and Last Name", NAME, "Quinn Z."),
    ("Ambassador Last Name, First Name", "Zimmerman, Quinn", "Quinn Z."),
    ("Brand Ambassador", NAME, "Quinn Z."),
    ("Brand Ambassador\u2019s Name:", NAME, "Quinn Z."),
    ("Name of BA", NAME, "Quinn Z."),
    ("Field Rep Name", NAME, "Quinn Z."),
    ("Promoter name", NAME, "Quinn Z."),
    ("BA Name / Phone", f"{NAME} {PHONE}", "Quinn Z."),
    ("BA Name", EMAIL, None),
    ("BA Last Name", "Zimmerman", "Z."),
    ("Your last name", "Zimmerman", "Z."),
    ("Ambassador cell", PHONE, None),
    ("BA Phone", PHONE, None),
    ("BA's cell #", PHONE, None),
    ("Phone number (BA)", PHONE, None),
    ("Your phone number", PHONE, None),
    ("Rep phone", PHONE, None),
    ("BA Email", EMAIL, None),
    ("Your e-mail", EMAIL, None),
    ("Brand Ambassador email address", EMAIL, None),
    ("Ambassador home address", HOME, None),
    ("BA contact info", PHONE, None),
]
INTERNAL = [
    ("Internal notes", "Zimmerman was late", None),
    ("Notes (internal)", "Zimmerman was late", None),
    ("Internal use only - feedback", "Zimmerman was late", None),
    ("Ops feedback", "Zimmerman was late", None),
]
# Somebody or something else: always as typed.
AS_TYPED = [
    ("Store manager name", "Mona Vickers"),
    ("Manager phone", "214-555-0199"),
    ("Your contact name", "Mona Vickers"),
    ("Your contact at the store", "Mona Vickers"),
    ("Store rep name", "Mona Vickers"),
    ("Distributor rep email", "mona@distributor.example"),
    ("Shopper name", "Harriet Ellsworth"),
    ("Customer email", "harriet@shopper.example"),
    ("Name", "Mona Vickers"),
    ("Last name", "Vickers"),
    ("Product name", "Blueberry Lavender Fizz"),
    ("Brand Name", "Fresh Vintage Farms"),
    ("Your brand", "Fresh Vintage Farms"),
    ("Store address", "500 Main Street"),
    ("Number of BAs", "2 people"),
    ("Brand Ambassador feedback", "Shoppers loved it"),
    ("Consumer feedback", "Shoppers loved it with lime"),
    ("International shoppers?", "A few people"),
    # The owner decides these two; each copy keeps what it does today.
    ("Anything you'd change or do differently?", "Move the table"),
    ("Was corpo card used?", "Yes it was"),
]
_COMMANDS = Path(__file__).parents[2]
FORM_LABELS = (Path(__file__).parent / "form_labels.txt").read_text().splitlines()


class TestLabels:
    @pytest.mark.parametrize("label, typed, shown", ABOUT_THE_BA + INTERNAL)
    def test_about_the_ambassador(self, label, typed, shown):
        assert shared_answer(label, typed) == shown
        assert is_private_label(label)
        # Google Sheet headers are matched in lower case, without the "?".
        assert shared_answer(label.lower().rstrip("?: "), typed) == shown

    @pytest.mark.parametrize("label, typed", AS_TYPED)
    def test_somebody_else(self, label, typed):
        assert shared_answer(label, typed) == typed

    @pytest.mark.parametrize("label", FORM_LABELS)
    def test_labels_on_our_forms(self, label):
        """Every question the form scripts create, other than "Your Name"."""
        assert shared_answer(label, "Mona Vickers") == "Mona Vickers"

    def test_a_new_form_script_is_read_too(self):
        """A label in any form script is either on the list above or a name."""
        found = set()
        for prefix in ("setup_", "seed_", "onboard_", "add_"):
            for path in _COMMANDS.glob(f"*/management/commands/{prefix}*.py"):
                for node in ast.walk(ast.parse(path.read_text())):
                    text = getattr(node, "value", None)
                    if not isinstance(node, ast.Constant) or not isinstance(text, str):
                        continue
                    if text[:1].isupper() and "\n" not in text and is_private_label(text):
                        found.add(text)
        assert found == {"Your Name"}

    def test_one_rule(self):
        assert _shared_answer is shared_answer

    def test_staff_can_keep_internal_notes_but_not_contact_details(self):
        assert shared_answer("Internal notes", "late", include_internal=True) == "late"
        assert shared_answer("BA Phone", PHONE, include_internal=True) is None
        assert shared_answer("BA Name", NAME, include_internal=True) == "Quinn Z."

    @pytest.mark.parametrize("value", [None, "", 0])
    def test_no_answer(self, value):
        assert shared_answer("BA Name", value) == value


# Text no copy may hold outside Ignite staff.
HIDDEN = ("Zimmerman", "555-0142", "quinn.private", "Vandermeer")
SCREEN = """query R($uuid: ID) {
  customRecap(uuid: $uuid) { customField { name value } }
}"""
XLSX = """mutation X($tenantId: ID) {
  exportCustomRecapsXlsx(input: { tenantId: $tenantId }) { success message }
}"""
CAMPAIGN = """mutation P($ids: [ID!]!, $internal: Boolean!) {
  generateCampaignReportPdf(
    input: { recapIds: $ids, includeInternalNotes: $internal }
  ) { success message }
}"""
KEPT = [(label, typed) for label, typed in AS_TYPED if label not in (
    "Anything you'd change or do differently?", "Was corpo card used?",
    "Brand Name",  # the PDF leaves out a brand name it already prints
)]


@pytest.mark.django_db(transaction=True)
class TestEveryCopy(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _recap(self, _brands):
        self.form = models.CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )
        self.text = models.CustomRecapFieldType.objects.create(
            name="text", created_by=self.staff
        )
        self.section = models.RecapSection.objects.create(
            name="Visit", tenant=self.brand_a, created_by=self.staff
        )
        self.recap = models.CustomRecap.objects.create(
            name="Recap", event=self.event_1, approved=True, tenant=self.brand_a,
            custom_recap_template=self.form, submitted_at=self.now,
            external_ba_name="Omar Vandermeer",
            created_by=self.staff, updated_by=self.staff,
        )
        self.rows = [
            *ABOUT_THE_BA, *INTERNAL,
            *((label, typed, typed) for label, typed in AS_TYPED),
        ]
        self.labels = []
        for label, typed, _shown in self.rows:
            if label in self.labels:
                continue
            self.labels.append(label)
            models.CustomFieldValue.objects.create(
                value=typed, custom_recap=self.recap, created_by=self.staff,
                custom_field=models.CustomField.objects.create(
                    name=label, custom_recap_template=self.form,
                    custom_field_type=self.text, recap_section=self.section,
                    created_by=self.staff,
                ),
            )
        self.recap = models.CustomRecap.objects.get(pk=self.recap.pk)

    @staticmethod
    def _check(text, *, names=True, kept=KEPT):
        text = text.replace("&#x27;", "'").replace("&#39;", "'").replace("&amp;", "&")
        for word in HIDDEN:
            assert word not in text, word
        assert ("Quinn Z." in text) is names
        for label, typed in kept:
            assert typed in text, label

    @pytest.mark.asyncio
    async def test_recap_screen(self):
        ask = {"uuid": str(self.recap.uuid)}
        for user in (self.client_a, self.distributor_user):
            data = await self.ask(user, SCREEN, **ask)
            answers = {f["name"]: f["value"] for f in data["customRecap"]["customField"]}
            first = {}
            for label, _typed, shown in self.rows:
                first.setdefault(label, shown)
            assert answers == first
        staff = await self.ask(self.staff, SCREEN, **ask)
        typed = {}
        for label, value, _shown in self.rows:
            typed.setdefault(label, value)
        assert {
            f["name"]: f["value"] for f in staff["customRecap"]["customField"]
        } == typed

    def test_recap_pdf(self):
        html = build_recap_pdf_html(self.recap, [])
        self._check(html)
        assert "Move the table" in html and "Yes it was" in html

    def test_share_link_signed_out(self):
        token = make_recap_token("custom", self.recap.id)
        response = Client().get(f"/api/public/recap/{token}")
        assert response.status_code == 200
        fields = response.json()["recap"]["fields"]
        self._check(json.dumps(fields))
        names = {f["name"] for f in fields}
        assert "Move the table" in {f["value"] for f in fields}
        assert not names & {"BA Email", "BA Phone", "Ambassador cell", "Internal notes"}

        html = build_recap_pdf_html(self.recap, [], public_share=True)
        self._check(html)
        assert "Move the table" not in html and "Yes it was" not in html

    @pytest.mark.asyncio
    async def test_campaign_pdf(self):
        page = {}

        def _html(_cls, html):
            page["html"] = html
            return SimpleNamespace(write_pdf=lambda **_kw: b"%PDF")

        async def _pdf(user, internal):
            with patch("utils.pdf_security.build_weasyprint_html", side_effect=_html), \
                    patch("recaps.mutations.upload_bytes"), \
                    patch("recaps.mutations.public_url", return_value="u"):
                data = await self.ask(
                    user, CAMPAIGN, internal=internal,
                    ids=[to_base64("CustomRecap", self.recap.id)],
                )
            assert data["generateCampaignReportPdf"]["success"], data
            return page["html"]

        for user in (self.client_a, self.distributor_user):
            html = await _pdf(user, True)
            self._check(html)
            assert "Move the table" not in html
        # The file goes to the client, whoever makes it.
        self._check(await _pdf(self.staff, False))
        # Staff can ask for internal notes; contact details still stay out.
        html = await _pdf(self.staff, True)
        assert "Zimmerman was late" in html
        self._check(html.replace("Zimmerman was late", ""))

    @pytest.mark.asyncio
    async def test_excel(self):
        async def _book(user):
            with patch("recaps.mutation_parts.exports.upload_bytes") as put, \
                    patch("recaps.mutation_parts.exports.public_url", return_value="u"):
                await self.ask(
                    user, XLSX, tenantId=to_base64("TenantType", self.brand_a.id)
                )
            return _cells(put.call_args.args[1])

        for user in (self.client_a, self.distributor_user):
            text = await _book(user)
            self._check(text)
            assert "Internal notes" not in text and "BA Phone" not in text
            assert "Move the table" not in text
        text = await _book(self.staff)
        assert NAME in text and PHONE in text and "Zimmerman was late" in text

    def test_data_feed(self):
        text = _cells(build_raw_recaps_xlsx(self.brand_a))
        # The feed names no ambassador at all, so those columns are not in it.
        self._check(text, names=False)
        for label in ("Your Name", "Ambassador cell", "Internal notes"):
            assert label not in text
        assert "Move the table" not in text

    def test_google_sheets(self):
        header = ["Date", *self.labels]
        for grid in (
            rows_for_header(self.brand_a, header),
            build_export_grid(self.brand_a)[1],
            build_ld_recaps_grid(self.brand_a)[0],
        ):
            assert not any(cell is None for row in grid for cell in row)
            self._check(str(grid))
            assert "Move the table" in str(grid)

    def test_field_report_callouts(self):
        window = (self.now.replace(year=self.now.year - 1), self.now)
        client = str(field_callouts(self.brand_a.id, *window, approved_only=True))
        staff = str(field_callouts(self.brand_a.id, *window))
        assert "Shoppers loved it" in client and "was late" not in client
        assert "Shoppers loved it" in staff and "Zimmerman was late" in staff

    def test_decks_and_ask_spark(self):
        for label, typed, _shown in ABOUT_THE_BA + INTERNAL:
            assert not _is_note(label, typed), label
        assert _is_note("Consumer feedback", "Shoppers loved it")
        self._check(_custom_block(self.recap, client_safe=True).text, names=False)
        assert "Zimmerman was late" in _custom_block(self.recap).text

    def test_quotes_and_store_notes(self):
        """What the themes, the sentiment card, the campaign report's quotes
        and the store pages are written from."""
        tips = extract_playbook_tips(
            [("Internal notes", "Ask for the dairy manager before setting up", 1)]
        )
        assert tips == []
        for text in (
            str(gather_comments(self.brand_a.id, None, None)[0]),
            str(gather_consumer_feedback(self.brand_a.id)),
            str(_collect_highlights([], [self.recap])),
            _gather_recap_free_text(self.recap),
        ):
            assert "with lime" in text, text
            assert "was late" not in text and "Zimmerman" not in text


def _cells(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        text = "".join(book.read(name).decode() for name in book.namelist())
    return text.replace("&quot;", '"')
