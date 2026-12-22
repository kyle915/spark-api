"""What a signed-out visitor and a removed member can still read of a brand."""

import re

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.envelopes import NotifyApplicationToClientMailer
from tenants.models import BrandGroup, TenantedUser, TenantTheme
from utils.tests.client_access_base import ClientAccessCase

# Every TenantType field. A new one must be added here, and lands on the
# private side unless the public booking form needs it.
FORM = """
  id uuid name slug image requestUrlName autoApproveRequests
  brandGroup { name brands { pk name requestUrlName image primaryColor isSelf } }
"""
PRIVATE = """
  linkedSheetUrl linkedSheetLastSyncAt linkedSheetLastSyncError
  linkedSheetLastRequestId scheduledReportEnabled clientWeeklyDigestEnabled
  checkinCode checkinTeamCode checkinTeamTitle checkinPhotoBuckets checkinLocationMode
  checkinPhotoBucketsConfig checkinResources { label url }
  checkinPrograms { id name } checkinEventTypeNames
  recapRecipientEmails recapSkipEmails defaultExternalRmm { email }
"""
PRIVATE_FIELDS = re.sub(r"{[^}]*}", "", PRIVATE).split()
PUBLIC = "query P($u: String!) { tenantPublic(requestUrlName: $u) { %s %s } }" % (
    FORM, PRIVATE,
)
THEME = """query T($u: String!) {
  tenantThemePublic(requestUrlName: $u) {
    name tenant { id ... on TenantType { name %s } }
  }
}""" % PRIVATE
STAFF = "query S($id: ID!) { tenant(id: $id) { %s %s } }" % (FORM, PRIVATE)


@pytest.mark.django_db(transaction=True)
class TestPublicBrand(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _filled_in(self, _brands):
        brand = self.brand_a
        group = BrandGroup.objects.create(name=f"Group {self.uid}", slug=self.uid)
        self.brand_b.brand_group = group
        self.brand_b.save()
        brand.brand_group = group
        brand.request_url_name = f"brand-a-{self.uid}"
        brand.linked_sheet_url = "https://docs.google.com/spreadsheets/d/private"
        brand.linked_sheet_last_sync_at = self.now
        brand.linked_sheet_last_sync_error = "robot@private.test has no access"
        brand.linked_sheet_last_request_id = 77
        brand.scheduled_report_enabled = True
        brand.client_weekly_digest_enabled = True
        brand.checkin_code = f"CI-{self.uid}"
        brand.checkin_team_code = f"TM-{self.uid}"
        brand.checkin_team_title = "Private team"
        brand.checkin_location_mode = "market"
        brand.checkin_photo_buckets = ["Private bucket"]
        brand.checkin_resources = [
            {"label": "Private file", "kind": "link", "url": "https://private.test/a"}
        ]
        brand.recap_recipient_emails = "boss@private.test"
        brand.recap_skip_emails = "quiet@private.test"
        brand.default_external_rmm = self.staff
        brand.checkin_event_type = self.create_event_type("Secret program", brand)
        brand.save()
        brand.checkin_event_types.add(brand.checkin_event_type)
        TenantTheme.objects.create(
            name="Dark", tenant=brand, color_scheme="dark", css_variables={},
            created_by=self.staff,
        )

    async def _signed_out(self, query):
        result = await self._execute_mutation(
            query, {"u": self.brand_a.request_url_name}, self.endpoint_path
        )
        assert result.errors is None, result.errors
        return result.data

    def _assert_nothing_private(self, brand):
        shown = {name: brand[name] for name in PRIVATE_FIELDS if brand[name]}
        assert shown.pop("checkinLocationMode") == "address"  # the default
        assert shown == {}

    @pytest.mark.asyncio
    async def test_the_public_form_shows_only_what_it_needs(self):
        brand = (await self._signed_out(PUBLIC))["tenantPublic"]
        assert brand["name"] == self.brand_a.name
        assert brand["uuid"] == str(self.brand_a.uuid)
        assert brand["id"] == to_base64("TenantType", self.brand_a.id)
        assert {b["name"]: b["isSelf"] for b in brand["brandGroup"]["brands"]} == {
            self.brand_a.name: True, self.brand_b.name: False,
        }
        self._assert_nothing_private(brand)

    @pytest.mark.asyncio
    async def test_the_public_theme_is_not_a_way_around(self):
        theme = (await self._signed_out(THEME))["tenantThemePublic"]
        assert theme["name"] == "Dark"
        assert theme["tenant"]["name"] == self.brand_a.name
        self._assert_nothing_private(theme["tenant"])

    @pytest.mark.asyncio
    async def test_every_brand_field_is_listed_above(self):
        fields = getattr(self.schema._schema.get_type("TenantType"), "fields")
        listed = f"{FORM} {PRIVATE}".split()
        assert set(fields) <= set(listed), set(fields) - set(listed)

    @pytest.mark.asyncio
    async def test_staff_still_see_the_settings(self):
        data = await self.ask(
            self.staff, STAFF, id=to_base64("TenantType", self.brand_a.id)
        )
        assert data["tenant"]["linkedSheetUrl"].endswith("private")
        assert data["tenant"]["checkinEventTypeNames"] == ["Secret program"]


BY_BRAND = {
    "accountListEntries": "query Q($id: ID!) { accountListEntries(tenantId: $id) { name } }",
    "clientSheetSyncConfig": "query Q($id: ID!) { clientSheetSyncConfig(tenantId: $id) { sheetUrl } }",
    "eventConfirmations": "query Q($id: ID!) { eventConfirmations(tenantId: $id) { uuid } }",
    "eventConfirmationFormOptions": """query Q($id: ID!) {
        eventConfirmationFormOptions(tenantId: $id) { brandName }
    }""",
    "programPacing": "query Q($id: ID!) { programPacing(tenantId: $id) { completed } }",
    "tenant": "query Q($id: ID!) { tenant(id: $id) { name linkedSheetUrl } }",
}
TENANTS = "query { tenants(first: 50) { edges { node { name } } } }"
PREP = "query P($id: ID!) { storePrepKit(eventId: $id) { allowed kit { skus } } }"


@pytest.mark.django_db(transaction=True)
class TestRemovedMember(ClientAccessCase):
    """Switching a person off for a brand takes the brand's screens away."""

    async def _answers(self, user, brand):
        """The queries that gave this login something."""
        user = await type(user).objects.aget(pk=user.pk)
        got = set()
        for field, query in BY_BRAND.items():
            result = await self._execute_mutation(
                query, {"id": to_base64("TenantType", brand.id)},
                self.endpoint_path, user=user,
            )
            answer = (result.data or {}).get(field)
            # A client naming another brand here gets their own brand's sheet.
            if answer is not None and answer != {"sheetUrl": ""}:
                got.add(field)
        listed = await self.ask(user, TENANTS)
        if listed["tenants"]["edges"]:
            got.add("tenants")
        return got

    @pytest.mark.asyncio
    async def test_a_removed_member_reads_nothing(self):
        self.brand_a.recap_export_sheet_url = "https://docs.google.com/a"
        await sync_to_async(self.brand_a.save)()
        everything = {*BY_BRAND, "tenants"}
        assert await self._answers(self.client_a, self.brand_a) == everything
        assert await self._answers(self.client_b, self.brand_a) == {"tenants"}
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert await self._answers(self.client_a, self.brand_a) == set()
        assert await self._answers(self.staff, self.brand_a) == everything

    @pytest.mark.asyncio
    async def test_the_prep_kit_opens_only_for_the_events_own_people(self):
        async def opens(user, event):
            data = await self.ask(user, PREP, id=to_base64("Event", event.id))
            return data["storePrepKit"]["allowed"]

        assert await opens(self.client_a, self.event_2)
        assert await opens(self.distributor_user, self.event_1)
        assert not await opens(self.distributor_user, self.event_2)
        assert not await opens(self.client_b, self.event_1)
        assert await opens(self.staff, self.event_b)
        assert await opens(self.ba_user, self.event_1)
        assert not await opens(self.ba_user, self.event_b)
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert not await opens(self.client_a, self.event_2)

    @pytest.mark.asyncio
    async def test_a_removed_member_is_not_emailed_about_applicants(self):
        def emailed():
            mail = NotifyApplicationToClientMailer(self.application)
            return set(mail.envelope().to_emails)

        assert self.client_a.email in await sync_to_async(emailed)()
        await TenantedUser.objects.filter(user=self.client_a).aupdate(is_active=False)
        assert self.client_a.email not in await sync_to_async(emailed)()
