"""What a brand, a distributor login or another ambassador can read about an
ambassador or an Ignite staff member, asked through the real GraphQL schemas
with the web app's fields.

The rule: short name only ("Ana A."). Never a full name, email, phone, home
address, coordinates, pay or an unapproved booking. Ignite staff and the
person themselves see what they always saw.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date, timedelta

import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone
from strawberry.relay import to_base64
from strawberry.types import get_object_definition

from ambassadors.models import (
    AmbassadorEvent,
    AmbassadorGroup,
    AmbassadorGroupJob,
    Attendance,
    GroupType,
    OpenShift,
    UserGroup,
)
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events import models as event_models
from jobs import models as job_models
from recaps import models as recap_models

# Every one of these is private. A result a client gets must hold none of them.
SECRETS = (
    "Alphason", "Betason", "Gammason", "Typedson",
    "ana.private", "bob.private", "cal.private", "typed.private",
    "555-0101", "555-0202", "12 Home Street", "34 Other Street",
    "-97.743", "about ana", "bio of ana", "college of ana",
    "headshot-ana", "resume-ana", "avatar-ana", "141.75", "142.75", "143.75",
    # The staff member who approved the recaps and is assigned to the event,
    # and a manager known only by an address on Ignite's own domain.
    "Stafferson", "sam.staff", "Managerson", "igniteproductions.co",
)

USER = "user { id uuid username firstName lastName email image { url name } }"
AMBASSADOR = f"""
  id uuid rating address phone aboutMe bio college inCollege coordinates
  isActive location {{ id name }} tShirtSize createdAt updatedAt
  lastWorkedMarket lastWorkedTenant headshotUrl resumeUrl isFavorited {USER}
"""

CUSTOM_RECAPS = f"""
query CustomRecaps($filters: CustomRecapFiltersInput) {{
  customRecaps(first: 50, filters: $filters) {{
    totalCount
    edges {{ cursor node {{
      id uuid name createdAt totalEngagements approved approvedAt
      approvedBy {{ firstName lastName email }}
      isThirdParty sourceLabel storeMappingStatus shareToken sharedAt archivedAt
      eventId eventDate eventAddress eventRetailer eventState
      ambassador {{ {AMBASSADOR} }}
      customRecapTemplate {{ id name }}
      recapType soldUnits consumersSampled heroImageUrl customRecapFilesCount
      accountSpend externalBaName baDisplayName
      customField {{ name value }}
    }} }}
  }}
}}
"""

CUSTOM_RECAP = f"""
query CustomRecap($uuid: ID) {{
  customRecap(uuid: $uuid) {{
    uuid externalBaName baDisplayName
    ambassador {{ {AMBASSADOR} }}
    customField {{ name value }}
    job {{
      hourlyRate extensionRate rate {{ amount }}
      ambassadorJobs {{ realAmount rate {{ amount }} ambassador {{ {AMBASSADOR} }} }}
      attendances {{ clockTime coordinates geofenceMismatchMiles
        ambassador {{ {AMBASSADOR} }} }}
    }}
  }}
}}
"""

LEGACY_RECAPS = f"""
query Recaps($filters: RecapFiltersInput) {{
  recaps(first: 50, filters: $filters) {{
    totalCount
    edges {{ node {{
      id uuid name approved externalBaName
      approvedBy {{ firstName lastName email }}
      ambassador {{ {AMBASSADOR} }}
      ambassadors {{ {AMBASSADOR} }}
    }} }}
  }}
}}
"""

EVENT = f"""
query Event($uuid: ID!) {{
  event(uuid: $uuid) {{
    uuid name
    rmmAsigned {{ id uuid firstName lastName email }}
    ambassadors {{ uuid name email isApproved confirmationRequestedAt confirmedAt }}
    recaps {{ uuid externalBaName ambassador {{ {AMBASSADOR} }} }}
    customRecaps {{ uuid externalBaName ambassador {{ {AMBASSADOR} }} }}
    request {{
      uuid
      createdBy {{ firstName lastName email }}
      openShifts {{ releasedByName claimedByName status }}
      openShiftsTooltip
    }}
  }}
}}
"""

USERS = """
query Users {
  users(first: 50) {
    edges { node {
      uuid username email firstName lastName image role { name }
      ambassador { id phone address }
    } }
  }
}
"""

ONE_USER = """
query OneUser($uuid: ID) {
  user(uuid: $uuid) {
    uuid email firstName lastName image ambassador { id phone address }
  }
}
"""

ME = """
query Me {
  me { uuid username email firstName lastName ambassador { id phone address } }
}
"""

OWN_BOOKINGS = f"""
query Bookings {{
  ambassadorEvents(first: 50) {{ edges {{ node {{
    uuid ambassador {{ {AMBASSADOR} }}
    event {{ ambassadors {{ name email isApproved }} }}
  }} }} }}
}}
"""

GIG_TEMPLATES = """
query GigTemplates($tenantId: ID) {
  gigTemplates(tenantId: $tenantId, includeArchived: false) {
    uuid name hourlyRate totalHours uniformNotes defaultOpenToAll isArchived
  }
}
"""

REPORTS = """
query Reports($tenantId: ID!) {
  tenantBaLeaderboard(tenantId: $tenantId) { baId name recapsFiled }
  brandReadinessRoster(tenantId: $tenantId) { rows { name email phone } }
  favoriteAmbassadors(tenantId: $tenantId) {
    uuid ambassadorUuid ambassadorId firstName lastName email
  }
}
"""

CAMPAIGN = """
query Campaign($requestId: ID!) {
  campaignReport(requestId: $requestId) {
    ambassadors { name isExternal eventCount }
  }
}
"""

AMBASSADOR_JOBS = f"""
query Jobs {{
  ambassadorJobs(first: 50) {{ edges {{ node {{
    uuid realAmount rate {{ amount }} job {{ hourlyRate rate {{ amount }} }}
    ambassador {{ {AMBASSADOR} }}
  }} }} }}
}}
"""


# Other ways in to the same people: a job, a group, an application.
JOBS = f"""
query Jobs($job: ID!, $jobUuid: ID!, $application: ID!, $group: ID!) {{
  job(uuid: $jobUuid) {{ ...JobPeople }}
  jobs(first: 50) {{ edges {{ node {{ ...JobPeople }} }} }}
  ambassadorJob(uuid: $application) {{ realAmount ambassador {{ {AMBASSADOR} }} }}
  jobApplicants(jobId: $job, first: 50) {{ edges {{ node {{
    realAmount ambassador {{ {AMBASSADOR} }}
  }} }} }}
  ambassadorGroup(groupId: $group) {{ ...GroupPeople }}
  ambassadorGroups(first: 50) {{ edges {{ node {{ ...GroupPeople }} }} }}
  invitedGroupsByJob(first: 50, filters: {{ jobId: $job }}) {{
    edges {{ node {{ ...GroupPeople }} }}
  }}
}}
fragment JobPeople on Job {{
  uuid hourlyRate extensionRate rate {{ amount }}
  ambassadorJobs {{ realAmount rate {{ amount }} ambassador {{ {AMBASSADOR} }} }}
  attendances {{ coordinates ambassador {{ {AMBASSADOR} }} }}
  event {{ ambassadors {{ name email isApproved }} }}
}}
fragment GroupPeople on AmbassadorGroup {{
  name members {{ {USER} ambassador {{ {AMBASSADOR} }} }}
}}
"""

# The job page's own fields, and the agreed rate.
JOB_APPLICATIONS = """
query Applications($jobId: ID!) {
  jobApplications(jobId: $jobId) {
    uuid status note appliedAt decidedAt rateConfirmedAmount ambassadorId
    ambassadorFirstName ambassadorLastName ambassadorEmail ambassadorPhone
    ambassadorImage ambassadorUuid
  }
}
"""

# On the staff schema, which a brand login can call too.
CONFIRMATIONS = """
query Confirmations($tenantId: ID!) {
  eventConfirmations(tenantId: $tenantId) {
    uuid baName baEmail storeName sends { stage lastError }
  }
  upcomingShiftsForConfirmation(tenantId: $tenantId) {
    eventName baName baEmail
  }
}
"""

OPEN_CHAT = """
mutation OpenChat($ambassador: String, $job: String) {
  openChatThread(input: { ambassadorUuid: $ambassador, jobUuid: $job }) {
    uuid kind jobUuid jobName ambassadorUuid ambassadorName
  }
}
"""


PERSON = "{ firstName lastName email }"
REQUEST_PEOPLE = f"""
  uuid name requestorEmail clientEmail distributorEmail
  client {{ name email }} distributor {{ name email }}
  createdBy {PERSON} updatedBy {PERSON} approvedBy {PERSON} rmmAsigned {PERSON}
"""
REQUEST = f"query R($uuid: ID) {{ request(uuid: $uuid) {{ {REQUEST_PEOPLE} }} }}"
REQUESTS = f"""
query Rs {{ requests(first: 5) {{ edges {{ node {{ {REQUEST_PEOPLE} }} }} }} }}
"""
SAVE_REQUEST = """
mutation Save($input: UpdateRequestInput!) {
  updateRequest(input: $input) { success message }
}
"""
FIND_USERS = """
query Find($filters: UserFiltersInput) {
  users(first: 50, filters: $filters) {
    edges { node { uuid firstName lastName email username } }
  }
}
"""
FILTER_OPTIONS = """
query Options {
  eventDashboardFilterOptions { rmms { id name } }
  recapDashboardFilterOptions { rmms { id name } }
}
"""
MANAGER_TOTALS = """
query Totals($filters: EventDashboardFiltersInput) {
  eventDashboard(filters: $filters) { globalKpis { byRmm { rmmId rmmName } } }
}
"""
STAFF_ON_REPORTS = f"""
query Reports($tenantId: ID!, $custom: ID, $legacy: ID!) {{
  customRecap(uuid: $custom) {{ clientSignoffResolvedBy approvedBy {PERSON} }}
  recap(uuid: $legacy) {{ clientSignoffResolvedBy approvedBy {PERSON} }}
  activationPlans(tenantId: $tenantId) {{ ownerName ownerEmail }}
}}
"""


def nodes(connection) -> list[dict]:
    return [edge["node"] for edge in connection["edges"]]


def leaked(data) -> list[str]:
    text = json.dumps(data)
    return [secret for secret in SECRETS if secret in text]


@pytest.mark.django_db(transaction=True)
class TestBaPrivacy(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        settings.GS_BUCKET_NAME = "spark-test-bucket"
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.roles = self.setup_default_roles()
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Privacy Brand")
        self.other_tenant = self.create_tenant(name="Privacy Other Brand")

        self.staff = self._user("sam.staff", "Sam", "Stafferson", "spark_admin")
        self.client_user = self._user("cora.client", "Cora", "Clientson", "client")
        self.teammate = self._user("tim.client", "Tim", "Teammateson", "client")
        self.rival = self._user("rita.rival", "Rita", "Rivalson", "client")
        self.dist_user = self._user("dan.dist", "Dan", "Distson", "client")
        for user in (self.client_user, self.teammate, self.dist_user):
            self.create_tenanted_user(user, self.tenant)
        self.create_tenanted_user(self.rival, self.other_tenant)

        self.location = event_models.Location.objects.create(
            name="Austin", code="AUS", zip="78701", created_by=self.sys
        )
        self.ana = self._ba(
            "ana.private", "Ana", "Alphason", phone="555-0101",
            address="12 Home Street", coordinates=[30.267, -97.743],
            about_me="about ana", bio="bio of ana", college="college of ana",
            in_college=True, t_shirt_size="M", location=self.location,
            headshot="ba/headshot-ana.jpg", resume="ba/resume-ana.pdf",
        )
        self.bob = self._ba(
            "bob.private", "Bob", "Betason", phone="555-0202",
            address="34 Other Street",
        )
        self.cal = self._ba("cal.private", "Cal", "Gammason")

        self.distributor = self.create_distributor(
            name="Dist One", email="one@dist.test", location=self.location,
            tenant=self.tenant,
        )
        event_models.UserDistributor.objects.create(
            name="Dist One login", distributor=self.distributor,
            user=self.dist_user, created_by=self.sys,
        )
        self._events_and_recaps()
        # Staff name the brand they are looking at, as the web app does.
        self.in_brand = {"filters": {"tenantId": str(self.tenant.id)}}

    # ── fixtures ─────────────────────────────────────────────────────

    def _ignite_manager(self):
        """Staff by address alone: a client role and no staff flag."""
        return self.create_user(
            username="mia@igniteproductions.co", email="mia@igniteproductions.co",
            role=self.roles["client"], first_name="Mia", last_name="Managerson",
        )

    def _user(self, key, first, last, role):
        return self.create_user(
            username=f"{key}@test.com", email=f"{key}@test.com",
            role=self.roles[role], first_name=first, last_name=last,
        )

    def _ba(self, key, first, last, **kwargs):
        user = self._user(key, first, last, "ambassador")
        user.image = f"avatar-{first.lower()}.jpg"
        user.save()
        self.create_tenanted_user(user, self.tenant)
        return self.create_ambassador(user, **kwargs)

    def _events_and_recaps(self):
        when = timezone.now() + timedelta(days=2)
        self.request_type = self.create_request_type("Sampling", self.tenant)
        self.retailer = self.create_retailer(
            name="Costco", address="1 Main St", store_contact="",
            location=self.location, tenant=self.tenant,
        )
        self.request = self.create_request(
            name="Fall push", date=when, address="1 Main St",
            client=self.create_client("Client", "c@brand.test", self.tenant),
            distributor=self.distributor, retailer=self.retailer,
            request_type=self.request_type, tenant=self.tenant,
        )
        event_type = event_models.EventType.objects.create(
            name="Retail", slug="privacy-retail", tenant=self.tenant,
            created_by=self.sys,
        )
        self.event = event_models.Event.objects.create(
            name="Costco demo", tenant=self.tenant, date=when, address="1 Main St",
            request=self.request, distributor=self.distributor,
            retailer=self.retailer, event_type=event_type,
            rmm_asigned=self.staff, coordinates=[30.5, -97.1],
            created_by=self.sys,
        )
        self.bookings = {
            ba: AmbassadorEvent.objects.create(
                ambassador=ba, event=self.event, tenant=self.tenant,
                is_approved=approved, created_by=self.sys,
            )
            for ba, approved in ((self.ana, True), (self.bob, True), (self.cal, False))
        }

        rate_type = job_models.RateType.objects.create(
            name="Hourly", tenant=self.tenant, created_by=self.sys
        )
        rate = job_models.Rate.objects.create(
            amount=141.75, rate_type=rate_type, tenant=self.tenant, created_by=self.sys
        )
        self.job = job_models.Job.objects.create(
            name="Costco gig", event=self.event, tenant=self.tenant, rate=rate,
            hourly_rate=142.75, extension_rate=142.75,
            job_title=job_models.JobTitle.objects.create(
                name="BA", tenant=self.tenant, created_by=self.sys
            ),
            created_by=self.sys,
        )
        status = job_models.Status.objects.create(
            name="Applied", slug="applied", tenant=self.tenant, created_by=self.sys
        )
        for ba in (self.ana, self.cal):
            job_models.AmbassadorJob.objects.create(
                ambassador=ba, job=self.job, status=status, rate=rate,
                real_amount=143.75, tenant=self.tenant, created_by=self.sys,
            )
        Attendance.objects.create(
            ambassador=self.ana, event=self.event, job=self.job, clock_time=when,
            coordinates=[30.267, -97.743],
        )

        template = recap_models.CustomRecapTemplate.objects.create(
            name="Retail", event_type=event_type, tenant=self.tenant,
            created_by=self.sys,
        )
        kind = recap_models.CustomRecapFieldType.objects.create(
            name="Text", created_by=self.sys
        )
        section = recap_models.RecapSection.objects.create(
            name="Shift", tenant=self.tenant, created_by=self.sys
        )
        fields = {
            name: recap_models.CustomField.objects.create(
                name=name, custom_recap_template=template, custom_field_type=kind,
                recap_section=section, created_by=self.sys,
            )
            for name in (
                "BA Name", "Brand Ambassador", "BA Last Name", "BA Email",
                "BA Cell Phone", "Brand Ambassador feedback",
            )
        }

        def custom(**kwargs):
            recap = recap_models.CustomRecap.objects.create(
                name="Costco recap", approved=True, submitted_at=when,
                approved_by=self.staff, event=self.event, tenant=self.tenant,
                custom_recap_template=template, job=self.job, created_by=self.sys,
                **kwargs,
            )
            for name, value in (
                ("BA Name", "Ana Alphason"),
                ("Brand Ambassador", "Alphason, Ana"),
                ("BA Last Name", "Alphason"),
                ("BA Email", "ana.private@test.com"),
                ("BA Cell Phone", "555-0101"),
                ("Brand Ambassador feedback", "Store ran out of cups"),
            ):
                recap_models.CustomFieldValue.objects.create(
                    custom_recap=recap, custom_field=fields[name], value=value,
                    created_by=self.sys,
                )
            return recap

        self.linked = custom(ambassador=self.ana)
        self.typed = custom(external_ba_name="Tess Typedson")
        self.typed_email = custom(external_ba_name="typed.private@test.com")
        self.unlinked = custom()
        self.legacy = recap_models.Recap.objects.create(
            name="Legacy recap", approved=True, approved_by=self.staff,
            event=self.event, ambassador=self.ana, external_ba_name="Ana Alphason",
            created_by=self.sys,
        )

    async def _ask(self, query, who, variables=None, schema=None):
        held = self.schema
        self.schema = schema or held
        try:
            result = await self._execute_mutation(
                query, variables or {}, self.endpoint_path, user=who
            )
        finally:
            self.schema = held
        assert not result.errors, result.errors
        return result.data

    # ── recaps ───────────────────────────────────────────────────────

    @pytest.mark.asyncio
    @pytest.mark.parametrize("who", ["client_user", "dist_user"])
    async def test_brand_reads_short_names_on_recap_lists(self, who):
        viewer = getattr(self, who)
        custom = await self._ask(CUSTOM_RECAPS, viewer)
        legacy = await self._ask(LEGACY_RECAPS, viewer)
        assert not leaked(custom)
        assert not leaked(legacy)

        rows = {n["uuid"]: n for n in nodes(custom["customRecaps"])}
        linked = rows[str(self.linked.uuid)]
        assert linked["ambassador"]["uuid"] == str(self.ana.uuid)
        assert linked["ambassador"]["user"]["firstName"] == "Ana"
        assert linked["ambassador"]["user"]["lastName"] == "A."
        assert linked["ambassador"]["user"]["email"] == ""
        assert linked["ambassador"]["coordinates"] == []
        assert rows[str(self.typed.uuid)]["externalBaName"] == "Tess T."
        assert rows[str(self.typed.uuid)]["baDisplayName"] == "Tess T."
        assert rows[str(self.typed_email.uuid)]["externalBaName"] is None
        assert rows[str(self.unlinked.uuid)]["baDisplayName"] == "Ana A."
        answers = {f["name"]: f["value"] for f in linked["customField"]}
        assert answers == {
            "BA Name": "Ana A.",
            "Brand Ambassador": "Ana A.",
            "BA Last Name": "A.",
            "BA Email": None,
            "BA Cell Phone": None,
            "Brand Ambassador feedback": "Store ran out of cups",
        }
        # The person who approved it is Ignite staff: the same short name.
        approver = {"firstName": "Sam", "lastName": "S.", "email": ""}
        assert linked["approvedBy"] == approver

        row = nodes(legacy["recaps"])[0]
        assert row["approvedBy"] == approver
        assert row["externalBaName"] == "Ana A."
        assert row["ambassadors"][0]["user"]["lastName"] == "A."

    @pytest.mark.asyncio
    async def test_other_brand_gets_no_recaps_and_no_event(self):
        custom = await self._ask(CUSTOM_RECAPS, self.rival)
        legacy = await self._ask(LEGACY_RECAPS, self.rival)
        assert nodes(custom["customRecaps"]) == nodes(legacy["recaps"]) == []
        result = await self._execute_mutation(
            EVENT, {"uuid": str(self.event.uuid)}, self.endpoint_path, user=self.rival
        )
        assert not leaked(result.data)
        assert not (result.data or {}).get("event")

    @pytest.mark.asyncio
    async def test_staff_recap_lists_are_unchanged(self):
        custom = await self._ask(CUSTOM_RECAPS, self.staff, self.in_brand)
        rows = {n["uuid"]: n for n in nodes(custom["customRecaps"])}
        ba = rows[str(self.linked.uuid)]["ambassador"]
        assert ba["user"]["firstName"] == "Ana"
        assert ba["user"]["lastName"] == "Alphason"
        assert ba["user"]["email"] == ba["user"]["username"] == "ana.private@test.com"
        assert ba["user"]["image"]["name"] == "avatar-ana.jpg"
        assert ba["phone"] == "555-0101"
        assert ba["address"] == "12 Home Street"
        assert ba["coordinates"] == [30.267, -97.743]
        assert ba["location"]["name"] == "Austin"
        assert (ba["aboutMe"], ba["bio"], ba["college"], ba["inCollege"]) == (
            "about ana", "bio of ana", "college of ana", True,
        )
        assert ba["headshotUrl"].endswith("headshot-ana.jpg")
        assert ba["resumeUrl"].endswith("resume-ana.pdf")
        assert rows[str(self.typed.uuid)]["externalBaName"] == "Tess Typedson"
        assert rows[str(self.typed.uuid)]["baDisplayName"] == "Tess Typedson"
        answers = {
            f["name"]: f["value"] for f in rows[str(self.linked.uuid)]["customField"]
        }
        assert answers["BA Name"] == "Ana Alphason"
        assert answers["BA Cell Phone"] == "555-0101"
        legacy = await self._ask(LEGACY_RECAPS, self.staff, self.in_brand)
        row = nodes(legacy["recaps"])[0]
        assert row["externalBaName"] == "Ana Alphason"
        assert row["approvedBy"] == rows[str(self.linked.uuid)]["approvedBy"] == {
            "firstName": "Sam", "lastName": "Stafferson", "email": "sam.staff@test.com",
        }

    @pytest.mark.asyncio
    async def test_recap_job_holds_no_pay_or_applicants_for_a_brand(self):
        ask = {"uuid": str(self.linked.uuid)}
        data = await self._ask(CUSTOM_RECAP, self.client_user, ask)
        assert not leaked(data)
        assert data["customRecap"]["job"] == {
            "hourlyRate": None, "extensionRate": None, "rate": {"amount": 0.0},
            "ambassadorJobs": [], "attendances": [],
        }
        listed = await self._ask(AMBASSADOR_JOBS, self.client_user)
        assert not leaked(listed)

        job = (await self._ask(CUSTOM_RECAP, self.staff, ask))["customRecap"]["job"]
        assert (job["hourlyRate"], job["rate"]["amount"]) == (142.75, 141.75)
        assert len(job["ambassadorJobs"]) == 2
        assert job["ambassadorJobs"][0]["realAmount"] == 143.75
        assert job["attendances"][0]["coordinates"] == [30.267, -97.743]

    @pytest.mark.asyncio
    async def test_gig_template_pay(self):
        await sync_to_async(job_models.GigTemplate.objects.create)(
            tenant=self.tenant, name="Weekend", hourly_rate=142.75, created_by=self.sys
        )
        ask = {"tenantId": str(self.tenant.id)}
        for viewer, rate in ((self.client_user, None), (self.staff, 142.75)):
            rows = (await self._ask(GIG_TEMPLATES, viewer, ask))["gigTemplates"]
            assert [(r["name"], r["hourlyRate"]) for r in rows] == [("Weekend", rate)]

    # ── events and people ────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_event_roster(self):
        await sync_to_async(OpenShift.objects.create)(
            event=self.event, released_by=self.bob.user
        )
        ask = {"uuid": str(self.event.uuid)}
        for viewer in (self.client_user, self.dist_user):
            event = (await self._ask(EVENT, viewer, ask))["event"]
            assert not leaked(event)
            assert sorted(a["name"] for a in event["ambassadors"]) == ["Ana A.", "Bob B."]
            assert {a["email"] for a in event["ambassadors"]} == {""}
            assert event["request"]["openShifts"][0]["releasedByName"] == "Bob B."
            assert event["request"]["openShiftsTooltip"].startswith("Bob B. dropped")
            assert event["rmmAsigned"]["firstName"] == "Sam"
            assert event["rmmAsigned"]["lastName"] == "S."
            assert event["rmmAsigned"]["email"] == ""

        event = (await self._ask(EVENT, self.staff, ask))["event"]
        assert sorted(a["name"] for a in event["ambassadors"]) == [
            "Ana Alphason", "Bob Betason", "Cal Gammason",
        ]
        assert "cal.private@test.com" in {a["email"] for a in event["ambassadors"]}
        assert event["rmmAsigned"]["lastName"] == "Stafferson"
        assert event["rmmAsigned"]["email"] == "sam.staff@test.com"
        assert event["request"]["openShifts"][0]["releasedByName"] == "Bob Betason"

    @pytest.mark.asyncio
    async def test_people_list(self):
        data = await self._ask(USERS, self.client_user)
        assert not leaked(data)
        rows = {n["uuid"]: n for n in nodes(data["users"])}
        ana = rows[str(self.ana.user.uuid)]
        assert (ana["firstName"], ana["lastName"], ana["email"]) == ("Ana", "A.", "")
        assert ana["ambassador"] is None and ana["image"] is None
        mate = rows[str(self.teammate.uuid)]
        assert mate["lastName"] == "Teammateson"
        assert mate["email"] == "tim.client@test.com"

        one = await self._ask(
            ONE_USER, self.client_user, {"uuid": str(self.ana.user.uuid)}
        )
        assert not leaked(one)

        staff = await self._ask(
            ONE_USER, self.staff, {"uuid": str(self.ana.user.uuid)}
        )
        assert staff["user"]["lastName"] == "Alphason"
        assert staff["user"]["ambassador"]["phone"] == "555-0101"

    # ── Ignite staff ─────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_request_page_people(self):
        """Who asked for, assigned and approved a request, and the contact
        addresses kept on it. A blank address keeps the short name, so the
        page still says who."""

        def _setup():
            manager = self._ignite_manager()
            event_models.Request.objects.filter(pk=self.request.pk).update(
                requestor_email="mia@igniteproductions.co",
                client_email="Mia@IgniteProductions.co",
                distributor_email="mia@igniteproductions.co",
                created_by=manager, updated_by=self.staff, approved_by=self.staff,
                rmm_asigned=manager,
            )
            event_models.Client.objects.filter(requests=self.request).update(
                email="mia@igniteproductions.co"
            )

        await sync_to_async(_setup)()
        ask = {"uuid": str(self.request.uuid)}
        sam = {"firstName": "Sam", "lastName": "S.", "email": ""}
        mia = {"firstName": "Mia", "lastName": "M.", "email": ""}
        for viewer in (self.client_user, self.dist_user, self.ana.user):
            data = await self._ask(REQUEST, viewer, ask)
            assert not leaked(data)
            if data["request"] is None:
                assert viewer is self.ana.user
                continue
            listed = nodes((await self._ask(REQUESTS, viewer))["requests"])
            for row in (data["request"], listed[0]):
                assert row["createdBy"] == row["rmmAsigned"] == mia
                assert row["updatedBy"] == row["approvedBy"] == sam
                assert row["requestorEmail"] is None
                assert row["clientEmail"] is None and row["distributorEmail"] is None
                assert row["client"] == {"name": "Client", "email": ""}
                assert row["distributor"]["email"] == "one@dist.test"

        row = (await self._ask(REQUEST, self.staff, ask))["request"]
        assert row["createdBy"]["lastName"] == "Managerson"
        assert row["approvedBy"]["email"] == "sam.staff@test.com"
        assert row["requestorEmail"] == "mia@igniteproductions.co"
        assert row["client"]["email"] == "mia@igniteproductions.co"

    @pytest.mark.asyncio
    async def test_a_brand_edit_keeps_the_address_it_is_not_shown(self):
        """The edit form sends back what it read, which is now blank."""
        zone = await sync_to_async(event_models.TimeZone.objects.create)(
            name="Central", code="CST", offset=-360, created_by=self.sys
        )
        request = await sync_to_async(self.create_request)(
            name="Winter push", date=self.request.date, address="1 Main St",
            client=self.request.client, distributor=self.distributor,
            retailer=self.retailer, request_type=self.request_type,
            tenant=self.tenant,
        )
        await sync_to_async(
            event_models.Request.objects.filter(pk=request.pk).update
        )(requestor_email="mia@igniteproductions.co")
        day = request.date.date().isoformat()
        form = {
            "id": to_base64("Request", request.pk), "name": "Winter push two",
            "date": day, "startTime": f"{day}T17:00:00Z", "endTime": f"{day}T20:00:00Z",
            "address": "1 Main St", "coordinates": [], "requestorEmail": None,
            "requestTypeId": to_base64("RequestType", self.request_type.pk),
            "timezoneId": to_base64("TimeZone", zone.pk), "details": [], "products": [],
        }
        saved = await self._ask(SAVE_REQUEST, self.client_user, {"input": form})
        assert saved["updateRequest"]["success"], saved
        await sync_to_async(request.refresh_from_db)()
        assert request.name == "Winter push two"
        assert request.requestor_email == "mia@igniteproductions.co"

    @pytest.mark.asyncio
    async def test_brand_people_search_finds_staff_by_short_name_only(self):
        manager = await sync_to_async(self._ignite_manager)()
        await sync_to_async(self.create_tenanted_user)(manager, self.tenant)

        async def found(viewer, **filters):
            data = await self._ask(FIND_USERS, viewer, {"filters": filters})
            return data, {n["uuid"] for n in nodes(data["users"])}

        mia = str(manager.uuid)
        for typed in ("Mia", "Mia M."):
            data, uuids = await found(self.client_user, search=typed)
            assert mia in uuids and not leaked(data)
        for filters in (
            {"search": "nagerson"}, {"name": "nagerson"},
            {"search": "mia@ignite"}, {"email": "igniteproductions"},
        ):
            _, uuids = await found(self.client_user, **filters)
            assert mia not in uuids, filters
        # A teammate is still found by either.
        _, uuids = await found(self.client_user, email="tim.client")
        assert uuids == {str(self.teammate.uuid)}
        _, uuids = await found(self.staff, search="Managerson")
        assert uuids == {mia}

    @pytest.mark.asyncio
    async def test_dashboard_manager_names(self):
        from django.core.cache import cache

        day = self.event.date.date().isoformat()
        filters = {"tenantId": str(self.tenant.id), "startDate": day, "endDate": day}
        for viewer, shown in (
            (self.client_user, "Sam S."), (self.staff, "Sam Stafferson"),
        ):
            await sync_to_async(cache.clear)()
            data = await self._ask(FILTER_OPTIONS, viewer)
            assert [
                r["name"] for r in data["eventDashboardFilterOptions"]["rmms"]
            ] == [shown]
            assert [
                r["name"] for r in data["recapDashboardFilterOptions"]["rmms"]
            ] == [shown]
            data = await self._ask(MANAGER_TOTALS, viewer, {"filters": filters})
            rows = data["eventDashboard"]["globalKpis"]["byRmm"]
            assert [r["rmmName"] for r in rows] == [shown]

    @pytest.mark.asyncio
    async def test_report_names_of_staff(self):
        """The program brief, client feedback on a recap, and a plan."""
        from recaps import client_signoff
        from recaps.program_brief import _brief_type
        from recaps.recap_comments import comments_payload
        from recaps.share_render import _signoff_payload
        from tenants.models import TenantProgramBrief

        def _setup():
            event_models.ActivationPlan.objects.create(
                tenant=self.tenant, name="Spring", owner=self.staff
            )
            for recap, kind in ((self.linked, "custom"), (self.legacy, "legacy")):
                type(recap).objects.filter(pk=recap.pk).update(
                    client_signoff_status="needs_changes"
                )
                recap.client_signoff_status = "needs_changes"
                client_signoff.resolve_client_signoff(
                    recap, kind=kind, note="Fixed", actor=self.staff
                )
                recap_models.RecapComment.objects.create(
                    author_name="Mia Managerson",
                    author_email="mia@igniteproductions.co",
                    body="Thanks",
                    **{"custom_recap" if kind == "custom" else "recap": recap},
                )
            brief = TenantProgramBrief.objects.create(
                tenant=self.tenant, start_date=date(2026, 9, 1),
                end_date=date(2026, 9, 30),
                paragraph="A good month.", status="reviewed", reviewed_by=self.staff,
                generated_at=timezone.now(), reviewed_at=timezone.now(),
            )
            return {
                staff: _brief_type(brief, 1, staff=staff).reviewed_by_name
                for staff in (True, False)
            }, [
                _signoff_payload(self.linked), _signoff_payload(self.legacy),
            ], [
                *comments_payload("custom", self.linked),
                *comments_payload("legacy", self.legacy),
            ]

        briefs, signoffs, comments = await sync_to_async(_setup)()
        assert briefs == {True: "Sam Stafferson", False: "Sam S."}
        # The page a brand opens from a link, with no login.
        assert not leaked([signoffs, comments])
        assert [s and s["resolvedBy"] for s in signoffs] == ["Sam S.", "Sam S."]
        assert [c["authorName"] for c in comments] == ["Mia M."] * 2

        ask = {
            "tenantId": str(self.tenant.id),
            "custom": str(self.linked.uuid),
            "legacy": str(self.legacy.uuid),
        }
        data = await self._ask(STAFF_ON_REPORTS, self.client_user, ask)
        assert not leaked(data)
        assert data["customRecap"]["clientSignoffResolvedBy"] == "Sam S."
        assert data["recap"]["clientSignoffResolvedBy"] == "Sam S."
        short = {"firstName": "Sam", "lastName": "S.", "email": ""}
        assert data["customRecap"]["approvedBy"] == data["recap"]["approvedBy"] == short
        assert data["activationPlans"] == [{"ownerName": "Sam S.", "ownerEmail": None}]

        data = await self._ask(STAFF_ON_REPORTS, self.staff, ask)
        assert data["customRecap"]["clientSignoffResolvedBy"] == "Sam Stafferson"
        assert data["recap"]["approvedBy"]["email"] == "sam.staff@test.com"
        assert data["activationPlans"] == [
            {"ownerName": "Sam Stafferson", "ownerEmail": "sam.staff@test.com"}
        ]

    def test_the_approve_page_opened_from_an_email(self):
        from events.views import _serialize_request_for_public

        self.request.requestor_email = "mia@igniteproductions.co"
        assert _serialize_request_for_public(self.request)["requestorEmail"] == ""
        self.request.client_email = "buyer@brand.test"
        page = _serialize_request_for_public(self.request)
        assert page["requestorEmail"] == "buyer@brand.test"

    def test_feedback_resolved_by_the_team_keeps_its_name(self):
        from recaps.client_signoff import shown_resolved_by

        assert shown_resolved_by("Ignite Ops") == "Ignite Ops"
        assert shown_resolved_by("sam.staff@test.com") == "Ignite Ops"
        assert shown_resolved_by("") == ""

    # ── the ambassador's own view ────────────────────────────────────

    @pytest.mark.asyncio
    async def test_ambassador_reads_their_own_record_in_full(self):
        from config.schema_ambassador import schema_ambassador
        from config.schema_mobile import schema_mobile

        for schema in (schema_ambassador, schema_mobile):
            me = (await self._ask(ME, self.ana.user, schema=schema))["me"]
            assert me["lastName"] == "Alphason"
            assert me["email"] == me["username"] == "ana.private@test.com"
            assert me["ambassador"]["phone"] == "555-0101"
            assert me["ambassador"]["address"] == "12 Home Street"

        rows = nodes(
            (await self._ask(OWN_BOOKINGS, self.ana.user))["ambassadorEvents"]
        )
        assert len(rows) == 1
        own = rows[0]["ambassador"]
        assert own["user"]["email"] == "ana.private@test.com"
        assert own["user"]["lastName"] == "Alphason"
        assert own["phone"] == "555-0101"
        assert own["coordinates"] == [30.267, -97.743]
        assert own["resumeUrl"].endswith("resume-ana.pdf")
        # On the shared roster: their own booking in full, a colleague short.
        roster = sorted(rows[0]["event"]["ambassadors"], key=lambda a: a["name"])
        assert roster == [
            {"name": "Ana Alphason", "email": "ana.private@test.com", "isApproved": True},
            {"name": "Bob B.", "email": "", "isApproved": True},
        ]
        jobs = nodes((await self._ask(AMBASSADOR_JOBS, self.ana.user))["ambassadorJobs"])
        assert [j["realAmount"] for j in jobs] == [143.75]
        assert jobs[0]["rate"]["amount"] == 141.75
        assert jobs[0]["job"]["hourlyRate"] == 142.75

    @pytest.mark.asyncio
    async def test_unapproved_ambassador_still_sees_their_own_booking(self):
        rows = nodes(
            (await self._ask(OWN_BOOKINGS, self.cal.user))["ambassadorEvents"]
        )
        roster = {a["name"]: a for a in rows[0]["event"]["ambassadors"]}
        assert roster["Cal Gammason"]["isApproved"] is False
        assert set(roster) == {"Cal Gammason", "Ana A.", "Bob B."}

    # ── jobs, groups, applications, confirmations, chat ──────────────

    @pytest.mark.asyncio
    async def test_job_and_group_queries(self):
        def _group():
            group = AmbassadorGroup.objects.create(
                name="Austin crew", tenant=self.tenant, created_by=self.sys,
                group_type=GroupType.objects.create(name="Crew"),
            )
            for ba in (self.ana, self.cal):
                UserGroup.objects.create(group=group, user=ba.user, ambassador=ba)
            AmbassadorGroupJob.objects.create(
                job=self.job, group=group, tenant=self.tenant, created_by=self.sys
            )
            return group, job_models.AmbassadorJob.objects.get(
                job=self.job, ambassador=self.ana
            )

        group, application = await sync_to_async(_group)()
        ask = {
            "job": to_base64("Job", self.job.id), "jobUuid": str(self.job.uuid),
            "application": str(application.uuid),
            "group": to_base64("AmbassadorGroup", group.id),
        }
        for viewer in (self.client_user, self.dist_user, self.rival):
            result = await self._execute_mutation(
                JOBS, ask, self.endpoint_path, user=viewer
            )
            assert not leaked(result.data), viewer.email
            if viewer is self.client_user:
                assert result.data["job"]["uuid"] == str(self.job.uuid)
        full = await self._ask(JOBS, self.staff, ask)
        assert full["ambassadorJob"]["realAmount"] == 143.75
        assert full["ambassadorJob"]["ambassador"]["phone"] == "555-0101"
        assert {
            m["user"]["lastName"] for m in full["ambassadorGroup"]["members"]
        } == {"Alphason", "Gammason"}

    @pytest.mark.asyncio
    async def test_job_applications(self):
        """A brand sees who got the job, by short name. Never who applied."""
        def _applied():
            for ba, status in ((self.ana, "accepted"), (self.cal, "applied")):
                job_models.JobApplication.objects.create(
                    tenant=self.tenant, job=self.job, ambassador=ba, status=status,
                    note=f"Call me on 555-0101, {ba.user.last_name}",
                    rate_confirmed_amount=141.75,
                )

        await sync_to_async(_applied)()
        ask = {"jobId": to_base64("Job", self.job.id)}
        for viewer in (self.client_user, self.dist_user):
            data = await self._ask(JOB_APPLICATIONS, viewer, ask)
            assert not leaked(data), viewer.email
            (row,) = data["jobApplications"]
            assert row["status"] == "accepted"
            assert row["ambassadorUuid"] == str(self.ana.uuid)
            assert row["ambassadorFirstName"] == "Ana"
            assert row["ambassadorLastName"] == "A."
            assert row["ambassadorEmail"] == row["ambassadorPhone"] == row["note"] == ""
            assert row["ambassadorImage"] is row["rateConfirmedAmount"] is None
        assert (await self._ask(JOB_APPLICATIONS, self.rival, ask))[
            "jobApplications"
        ] == []
        # An ambassador on this brand reads their own application and no other.
        (own,) = (await self._ask(JOB_APPLICATIONS, self.ana.user, ask))[
            "jobApplications"
        ]
        assert own["ambassadorUuid"] == str(self.ana.uuid)
        assert own["note"].startswith("Call me")
        assert (await self._ask(JOB_APPLICATIONS, self.bob.user, ask))[
            "jobApplications"
        ] == []

        rows = (await self._ask(JOB_APPLICATIONS, self.staff, ask))["jobApplications"]
        by_name = {r["ambassadorLastName"]: r for r in rows}
        assert set(by_name) == {"Alphason", "Gammason"}
        ana = by_name["Alphason"]
        assert ana["ambassadorEmail"] == "ana.private@test.com"
        assert ana["ambassadorPhone"] == "555-0101"
        assert ana["ambassadorImage"].endswith("headshot-ana.jpg")
        assert ana["rateConfirmedAmount"] == 141.75
        assert ana["note"].startswith("Call me")

        # Another distributor's job is not theirs to look at.
        def _reassign():
            other = self.create_distributor(
                name="Dist Two", email="two@dist.test", location=self.location,
                tenant=self.tenant,
            )
            event_models.UserDistributor.objects.update(distributor=other)

        await sync_to_async(_reassign)()
        data = await self._ask(JOB_APPLICATIONS, self.dist_user, ask)
        assert data["jobApplications"] == []

    @pytest.mark.asyncio
    async def test_own_job_applications_are_in_full(self):
        await sync_to_async(job_models.JobApplication.objects.create)(
            tenant=self.tenant, job=self.job, ambassador=self.ana,
            note="I know this store", rate_confirmed_amount=141.75,
        )
        data = await self._ask(
            "{ myApplications { status note rateConfirmedAmount } }", self.ana.user
        )
        assert data["myApplications"] == [
            {"status": "applied", "note": "I know this store",
             "rateConfirmedAmount": 141.75},
        ]

    @pytest.mark.asyncio
    async def test_event_confirmations(self):
        from config.schema_spark import schema_spark

        def _sent():
            when = timezone.now() + timedelta(days=2)
            event_models.Event.objects.filter(pk=self.event.pk).update(start_time=when)
            confirmation = event_models.EventConfirmation.objects.create(
                tenant=self.tenant, ba_name="Ana Alphason",
                ba_email="ana.private@test.com", store_name="Costco", starts_at=when,
            )
            event_models.EventConfirmationSend.objects.create(
                confirmation=confirmation, stage="booked", attempts=1,
                last_error="ana.private@test.com: mailbox full",
            )

        await sync_to_async(_sent)()
        ask = {"tenantId": str(self.tenant.id)}
        for viewer in (self.client_user, self.dist_user, self.rival):
            held, self.schema = self.schema, schema_spark
            try:
                result = await self._execute_mutation(
                    CONFIRMATIONS, ask, self.endpoint_path, user=viewer
                )
            finally:
                self.schema = held
            assert not leaked(result.data), viewer.email
        full = await self._ask(CONFIRMATIONS, self.staff, ask, schema=schema_spark)
        (sent,) = full["eventConfirmations"]
        assert (sent["baName"], sent["baEmail"]) == (
            "Ana Alphason", "ana.private@test.com",
        )
        assert sent["sends"][0]["lastError"].endswith("mailbox full")
        assert "Bob Betason" in {
            s["baName"] for s in full["upcomingShiftsForConfirmation"]
        }

    @pytest.mark.asyncio
    async def test_open_chat_thread(self):
        from chats.models import ChatThread
        from config.schema_mobile import schema_mobile

        def _rival_job():
            event = event_models.Event.objects.create(
                name="Secret launch", tenant=self.other_tenant, created_by=self.sys,
                address="9 Rival St",
            )
            return job_models.Job.objects.create(
                name="Secret launch gig", event=event, tenant=self.other_tenant,
                rate=self.job.rate, job_title=self.job.job_title, created_by=self.sys,
            )

        async def refused(viewer, ask, schema=None):
            held = self.schema
            self.schema = schema or held
            try:
                result = await self._execute_mutation(
                    OPEN_CHAT, ask, self.endpoint_path, user=viewer
                )
            finally:
                self.schema = held
            assert result.errors, viewer.email
            assert not result.data
            assert "Secret" not in str(result.errors)
            assert not await ChatThread.objects.aexists(), viewer.email

        rival_job = await sync_to_async(_rival_job)()
        ours = {"ambassador": str(self.ana.uuid), "job": str(self.job.uuid)}
        theirs = {"ambassador": str(self.ana.uuid), "job": str(rival_job.uuid)}
        # A brand is not a side of the chat, on its own jobs or another's.
        for viewer in (self.client_user, self.dist_user, self.rival):
            for ask in (ours, theirs, {"ambassador": str(self.ana.uuid)}):
                await refused(viewer, ask)
        # An ambassador only opens one about a job they are on.
        for schema in (self.schema, schema_mobile):
            await refused(self.ana.user, theirs, schema)

        for ba in (self.ana, self.bob):  # one applied, one only booked
            data = await self._ask(OPEN_CHAT, ba.user, ours)
            assert data["openChatThread"]["ambassadorUuid"] == str(ba.uuid)
            assert data["openChatThread"]["jobName"] == "Costco gig"
        staff = await self._ask(OPEN_CHAT, self.staff, ours)
        assert staff["openChatThread"]["ambassadorName"] == "Ana Alphason"
        assert (await self._ask(OPEN_CHAT, self.staff, theirs))["openChatThread"]
        assert await ChatThread.objects.acount() == 3

    # ── reports ──────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_leaderboard_roster_and_favorites(self):
        await sync_to_async(job_models.TenantFavoriteAmbassador.objects.create)(
            tenant=self.tenant, ambassador=self.ana, added_by=self.sys
        )
        ask = {"tenantId": str(self.tenant.id)}
        # Staff first: a cached staff answer must not reach the brand.
        full = await self._ask(REPORTS, self.staff, ask)
        assert "Ana Alphason" in {r["name"] for r in full["tenantBaLeaderboard"]}
        roster = {r["name"]: r for r in full["brandReadinessRoster"]["rows"]}
        assert roster["Ana Alphason"]["phone"] == "555-0101"
        assert full["favoriteAmbassadors"][0]["lastName"] == "Alphason"
        assert full["favoriteAmbassadors"][0]["email"] == "ana.private@test.com"

        data = await self._ask(REPORTS, self.client_user, ask)
        assert not leaked(data)
        assert "Ana A." in {r["name"] for r in data["tenantBaLeaderboard"]}
        assert {r["name"] for r in data["brandReadinessRoster"]["rows"]} == {
            "Ana A.", "Bob B.",
        }
        favorite = data["favoriteAmbassadors"][0]
        assert favorite["ambassadorUuid"] == str(self.ana.uuid)
        assert (favorite["firstName"], favorite["lastName"], favorite["email"]) == (
            "Ana", "A.", "",
        )

    @pytest.mark.asyncio
    async def test_campaign_report_and_its_share_link(self):
        from django.test import RequestFactory

        from recaps.report_tokens import make_report_token
        from recaps.report_views import public_report_view

        ask = {"requestId": str(self.request.uuid)}
        full = (await self._ask(CAMPAIGN, self.staff, ask))["campaignReport"]
        assert {a["name"] for a in full["ambassadors"]} == {
            "Ana Alphason", "Tess Typedson", "typed.private@test.com",
        }

        data = (await self._ask(CAMPAIGN, self.client_user, ask))["campaignReport"]
        assert not leaked(data)
        assert {a["name"] for a in data["ambassadors"]} == {
            "Ana A.", "Tess T.", "(ambassador)",
        }

        token = make_report_token(self.request.id)
        response = await public_report_view(RequestFactory().get("/"), token)
        assert response.status_code == 200
        public = json.loads(response.content)
        assert not leaked(public)
        assert "Ana A." in {a["name"] for a in public["report"]["ambassadors"]}

    # ── cost ─────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_the_role_is_checked_once_however_many_rows(self, monkeypatch):
        """One lookup per request, and no query per recap."""
        from django.db.backends.utils import CursorWrapper

        from utils.graphql import ba_privacy

        looked_up: list[int] = []
        build = ba_privacy._build_viewer

        async def counting(user, request):
            looked_up.append(user.pk)
            await asyncio.sleep(0)
            return await build(user, request)

        monkeypatch.setattr(ba_privacy, "_build_viewer", counting)
        statements: list[str] = []
        execute = CursorWrapper.execute

        def recording(cursor, sql, params=None):
            statements.append(str(sql))
            return execute(cursor, sql, params)

        monkeypatch.setattr(CursorWrapper, "execute", recording)

        async def cost(viewer) -> int:
            statements.clear()
            looked_up.clear()
            await self._ask(LIST_AS_WEB_APP, viewer, self.in_brand)
            assert looked_up == [viewer.pk]
            return len(statements)

        viewers = (self.client_user, self.staff)
        for viewer in viewers:
            await cost(viewer)  # fill the per-process caches
        before = {v.pk: await cost(v) for v in viewers}

        def _more():
            for _ in range(5):
                recap_models.CustomRecap.objects.create(
                    name="Costco recap", approved=True, approved_by=self.staff,
                    submitted_at=self.linked.submitted_at, event=self.event,
                    tenant=self.tenant, job=self.job, ambassador=self.ana,
                    custom_recap_template=self.linked.custom_recap_template,
                    created_by=self.sys,
                )

        await sync_to_async(_more)()
        for viewer in viewers:
            assert await cost(viewer) == before[viewer.pk]


# CustomRecapsListQuery as the live web app sends it.
LIST_AS_WEB_APP = """
query CustomRecapsListQuery($filters: CustomRecapFiltersInput) {
  customRecaps(first: 50, filters: $filters) {
    totalCount
    edges { cursor node {
      id uuid name createdAt totalEngagements approved approvedAt
      approvedBy { firstName lastName email }
      isThirdParty excludeFromAggregates sourceLabel storeMappingStatus
      shareToken sharedAt archivedAt eventId eventDate eventAddress
      eventRetailer eventState
      ambassador { id user { firstName lastName } }
      customRecapTemplate { id name }
      recapType soldUnits consumersSampled isDryDemo peopleEngaged heroImageUrl
      customRecapFilesCount customRecapPhotosCount accountSpend baDisplayName
    } }
  }
}
"""


# ── no schema or database needed ─────────────────────────────────────────

# Fields of the two record types that anybody who may open the record can read.
# Everything else must be guarded. A new field fails the test until somebody
# decides which it is.
OPEN_FIELDS = {
    "Ambassador": {
        "id", "uuid", "rating", "is_active", "created_at", "updated_at",
        "is_favorited",
        # A brand caller's query only looks at that brand's own shifts.
        "last_worked_market", "last_worked_tenant",
        "user",  # its own fields are guarded
    },
    "SparkUserType": {"id", "uuid"},
    "CustomUserType": {
        "id", "uuid", "role", "requires_password_change", "password_set",
        "last_login_iso",  # checks the caller itself
    },
}


def test_every_ambassador_and_user_field_is_open_or_guarded():
    from ambassadors.types import Ambassador
    from tenants.schema import CustomUserType
    from tenants.types import SparkUserType
    from utils.graphql.ba_privacy import BaPrivate

    for cls in (Ambassador, SparkUserType, CustomUserType):
        fields = get_object_definition(cls, strict=True).fields
        unguarded = {
            f.python_name
            for f in fields
            if not any(isinstance(e, BaPrivate) for e in f.extensions)
        }
        assert unguarded - {"_id"} == OPEN_FIELDS[cls.__name__] - (
            {"id"} - {f.python_name for f in fields}
        ), cls.__name__


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("Ana Alphason", "Ana A."),
        ("  ana   maria alphason ", "ana A."),
        ("Alphason, Ana", "Ana A."),
        ("Alphason,Ana", "Ana A."),
        ("Ana", "Ana"),
        ("Ana A.", "Ana A."),
        ("ana@test.com", ""),
        ("Ana Alphason ana@test.com", "Ana A."),
        ("Ana Alphason (555) 010-1234", "Ana A."),
        ("555-010-1234", ""),
        ("5550101234", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_short_name(typed, shown):
    from utils.graphql.ba_privacy import short_ba_name

    assert short_ba_name(typed) == shown


@pytest.mark.parametrize(
    ("first", "last", "shown"),
    [
        ("Ana", "Alphason", ("Ana", "A.")),
        ("Mary Ann", "Alphason", ("Mary Ann", "A.")),
        ("Ana Alphason", "", ("Ana", "A.")),
        ("Ana Alphason", "Alphason", ("Ana", "A.")),
        ("", "Alphason", ("", "A.")),
        ("ana@test.com", "", ("", "")),
        ("checkin-5550101234", "", ("", "")),
        (None, None, ("", "")),
    ],
)
def test_short_name_parts(first, last, shown):
    from utils.graphql.ba_privacy import short_ba_name_parts

    assert short_ba_name_parts(first, last) == shown


def test_plan_results_name_is_short_for_the_brand():
    from events.plan_results import _results_type

    payload = {
        "plan_id": "p", "plan_name": "Plan", "counted": 1, "pending": 0, "rows": [],
        "recaps": [{
            "id": "1", "kind": "custom", "uuid": "u", "name": "Recap",
            "date": "2026-12-01", "ba_name": "Ana Alphason", "status": "approved",
            "auto": False, "href": "/x", "metrics": [],
        }],
    }
    assert _results_type(payload, is_admin=False).recaps[0].ba_name == "Ana A."
    assert _results_type(payload, is_admin=True).recaps[0].ba_name == "Ana Alphason"
