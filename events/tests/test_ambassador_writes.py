"""An ambassador login writes its own work and nothing of the brand's.

Every call goes through the real schema. The same calls as a client, a
distributor and Ignite staff answer the way they always have.
"""

from __future__ import annotations

import secrets
from datetime import time, timedelta
from io import StringIO
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from asgiref.sync import sync_to_async
from django.core.management import call_command
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from graphql import parse
from strawberry.relay import to_base64

from ambassadors.models import (
    Ambassador,
    AmbassadorEvent,
    Attendance,
    ShiftExtensionRequest,
)
from availability.models import AmbassadorAvailability
from brand_insights.models import BuyerPitchDeck
from config.schema_ambassador import schema_ambassador
from config.schema_client import schema_clients
from config.schema_mobile import schema_mobile
from config.schema_spark import schema_spark
from documents.models import AmbassadorDocument
from events.distributor_scope import (
    AMBASSADOR_MUTATIONS,
    DISTRIBUTOR_MUTATIONS,
    DistributorReadOnly,
)
from events.models import (
    ActivationPlan,
    Event,
    Product,
    ProductType,
    UserDistributor,
)
from jobs.models import AmbassadorJob, Job, JobApplication
from legal import versions as legal_versions
from pilot.models import WorkspaceMembership, WorkspaceProfile
from utils.uploaded_files import upload_name
from pilot.permissions import resolve_workspace_access
from recaps.models import (
    CustomRecap,
    CustomRecapFile,
    CustomRecapTemplate,
    FileType,
    Recap,
    RecapFile,
)
from tenants.models import CustomForm, Role, Tenant, TenantedUser, TenantGoal
from utils.tests.client_access_base import ClientAccessCase

SCHEMAS = {
    "clients": schema_clients,
    "spark": schema_spark,
    "ambassador": schema_ambassador,
    "mobile": schema_mobile,
}
REFUSED = "Ambassador accounts can't make this change."
READ_ONLY = "Distributor accounts have read-only access."
MOBILE = (schema_mobile, "/api/v1/graphql/mobile")

GOALS = """mutation G($tenant: ID!) {
  setTenantGoals(tenantId: $tenant, year: 2027, targetProductsSold: 77) { year }
}"""


def owners(model: Any) -> list[int]:
    return list(model.objects.values_list("ambassador_id", flat=True))


def call(name: str, input_type: str, fields: str = "success message") -> str:
    return (
        f"mutation M($input: {input_type}!) "
        f"{{ {name}(input: $input) {{ {fields} }} }}"
    )


class AmbassadorWritesCase(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _records(self, _brands):
        FileType.objects.create(name="Image", created_by=self.staff)
        self.jobs = [self._job(self.brand_a, self.event_2, n) for n in range(4)]
        self.job_b = self._job(self.brand_b, self.event_b, 9)
        self.job = self.jobs[0]
        self.plan = self._plan(self.brand_a)
        self.form = CustomForm.objects.create(
            tenant=self.brand_a, name="Old form", created_by=self.staff
        )
        self.kind = ProductType.objects.create(
            tenant=self.brand_a, name="Tea", created_by=self.staff
        )
        self.product = Product.objects.create(
            tenant=self.brand_a, product_type=self.kind, name="Old product",
            created_by=self.staff,
        )
        self.template = CustomRecapTemplate.objects.create(
            name="Form", tenant=self.brand_a, created_by=self.staff,
            event_type=self.create_event_type("Retail", self.brand_a),
        )

    def _plan(self, brand):
        return ActivationPlan.objects.create(
            tenant=brand, name="Old plan", created_by=self.staff
        )

    def _job(self, brand, event, n):
        rate = self.create_rate(30, self.create_rate_type(f"Hourly {n}", brand), brand)
        return self.create_job(
            name="Old job", code=f"J{n}", address="1 St", event=event, rate=rate,
            tenant=brand, job_title=self.create_job_title(f"BA {n}", brand),
            lifecycle_status=Job.STATUS_POSTED, favorites_only=False,
        )

    async def _member(self, brand, role, **extra):
        return await WorkspaceMembership.objects.acreate(
            tenant=brand, user=self.ba_user, membership_scope="brand",
            workspace_role=role, **extra,
        )

    async def run_as(self, user, query, variables, *, app=None, picked=None):
        """The raw result for this login, reloaded the way a request loads it.
        ``picked`` is the brand chosen on screen, sent as a header."""
        user = await sync_to_async(type(user).objects.get)(pk=user.pk)
        before: Any = (self.schema, self.endpoint_path)
        schema, path = app or before

        async def execute(*args, context_value, **kwargs):
            context_value.request.headers = (
                {"X-Spark-Tenant": str(picked.uuid)} if picked else {}
            )
            if picked:
                context_value.request.META = {"HTTP_X_SPARK_TENANT": str(picked.uuid)}
            return await schema.execute(*args, context_value=context_value, **kwargs)

        stand_in: Any = SimpleNamespace(execute=execute)
        self.schema = stand_in
        try:
            return await self._execute_mutation(query, variables, path, user=user)
        finally:
            self.schema, self.endpoint_path = before

    async def refused(self, user, query, variables, message=REFUSED, **kwargs):
        result = await self.run_as(user, query, variables, **kwargs)
        assert result.data is None, (query, result.data)
        assert [e.message for e in result.errors] == [message], query

    async def works(self, user, query, variables, **kwargs) -> dict:
        result = await self.run_as(user, query, variables, **kwargs)
        assert result.errors is None, (user.email, query, result.errors)
        (answer,) = result.data.values()
        assert answer.get("success", True) is True, (user.email, query, answer)
        return answer


@pytest.mark.django_db(transaction=True)
class TestBrandRecordsAreRefused(AmbassadorWritesCase):
    def _brand_writes(self) -> dict[str, tuple[str, dict]]:
        """One change per kind of brand record, good for any number of runs."""
        job: Any = self.job
        return {
            "job": (call("updateJob", "UpdateJobInput"), {"input": {
                "id": str(job.id), "tenantId": str(self.brand_a.id),
                "name": "New job", "code": job.code, "address": "2 St",
                "description": "New", "jobTitleId": str(job.job_title_id),
                "eventId": str(job.event_id), "rateId": str(job.rate_id),
            }}),
            "plan": (call("updateActivationPlan", "UpdateActivationPlanInput"), {
                "input": {"id": str(self.plan.id), "name": "New plan"},
            }),
            "form": (call("updateForm", "UpdateFormInput"), {
                "input": {"id": str(self.form.id), "name": "New form"},
            }),
            "product": (call("updateProduct", "UpdateProductInput"), {"input": {
                "id": str(self.product.id), "name": "New product",
                "tenantId": str(self.brand_a.id),
                "productTypeId": str(self.kind.id),
            }}),
            "event": (call("updateEvent", "UpdateEventInput"), {"input": {
                "id": str(self.event_2.id), "tenantId": str(self.brand_a.id),
                "notes": "New notes",
            }}),
            "goals": (GOALS, {"tenant": str(self.brand_a.id)}),
        }

    def _values(self) -> dict[str, Any]:
        return {
            "job": Job.objects.get(pk=self.job.pk).name,
            "plan": ActivationPlan.objects.get(pk=self.plan.pk).name,
            "form": CustomForm.objects.get(pk=self.form.pk).name,
            "product": Product.objects.get(pk=self.product.pk).name,
            "event": Event.objects.get(pk=self.event_2.pk).notes,
            "goals": list(TenantGoal.objects.values_list(
                "tenant_id", "target_products_sold")),
        }

    @pytest.mark.asyncio
    async def test_changes_are_refused_for_an_ambassador_only(self):
        writes = self._brand_writes()
        before = await sync_to_async(self._values)()
        for query, variables in writes.values():
            # Booked on the brand, and only an applicant to it.
            await self.refused(self.ba_user, query, variables)
            await self.refused(self.other_ba_user, query, variables)
            await self.refused(
                self.distributor_user, query, variables, message=READ_ONLY
            )
        assert await sync_to_async(self._values)() == before

        for kind, (query, variables) in writes.items():
            await self.works(self.client_a, query, variables)
            after = await sync_to_async(self._values)()
            assert after[kind] != before[kind], kind
            await self.works(self.staff, query, variables)

    @pytest.mark.asyncio
    async def test_removals_are_refused_for_an_ambassador_only(self):
        plan_2 = await sync_to_async(self._plan)(self.brand_a)
        form_2 = await CustomForm.objects.acreate(
            tenant=self.brand_a, name="Two", created_by=self.staff
        )
        product_2 = await Product.objects.acreate(
            tenant=self.brand_a, product_type=self.kind, name="Two",
            created_by=self.staff,
        )
        for name, model, rows in (
            ("deleteJob", Job, self.jobs[:2]),
            ("deleteActivationPlan", ActivationPlan, [self.plan, plan_2]),
            ("deleteForm", CustomForm, [self.form, form_2]),
            ("deleteProduct", Product, [self.product, product_2]),
        ):
            query = call(name, name[0].upper() + name[1:] + "Input")
            live = (
                model.objects.filter(deleted_at=None)
                if model is Job else model.objects.all()
            ).filter(pk__in=[r.pk for r in rows])
            first, second = ({"input": {"id": str(r.pk)}} for r in rows)
            await self.refused(self.ba_user, query, first)
            await self.refused(
                self.distributor_user, query, first, message=READ_ONLY
            )
            assert await live.acount() == 2, name
            await self.works(self.client_a, query, first)
            assert await live.acount() == 1, name
            await self.works(self.staff, query, second)
            assert await live.acount() == 0, name

    @pytest.mark.asyncio
    async def test_the_team_is_refused_for_an_ambassador_only(self):
        mate = await sync_to_async(self._login)("mate", "client", self.brand_a)
        query = call("updateUser", "UpdateUserInput")
        variables = {"input": {
            "id": str(mate.id), "firstName": "Changed",
            "tenantId": str(self.brand_a.id),
        }}
        await self.refused(self.ba_user, query, variables)
        await self.refused(self.distributor_user, query, variables, message=READ_ONLY)
        await mate.arefresh_from_db()
        assert mate.first_name != "Changed"
        await self.works(self.client_a, query, variables)
        await mate.arefresh_from_db()
        assert mate.first_name == "Changed"
        await self.works(self.staff, query, variables)

        invite = """mutation I($email: String!) {
          inviteWorkspaceMember(email: $email, workspaceRole: "viewer") { ok error }
        }"""
        await self.refused(self.ba_user, invite, {"email": "new@test.com"})

    @pytest.mark.asyncio
    async def test_the_other_schemas_refuse_the_same_way(self):
        recap = await Recap.objects.acreate(
            name="Theirs", event=self.event_1, created_by=self.client_a
        )
        for name, query, given in (
            ("spark", call("deleteJob", "DeleteJobInput"), {"id": str(self.job.id)}),
            ("mobile", call("deleteRecap", "DeleteRecapInput"), {"id": str(recap.id)}),
            ("ambassador", call("createSkill", "CreateSkillInput"), {"name": "New"}),
        ):
            app = (SCHEMAS[name], f"/api/v1/graphql/{name}")
            await self.refused(self.ba_user, query, {"input": given}, app=app)
        assert await Job.objects.filter(pk=self.job.pk, deleted_at=None).aexists()
        assert await Recap.objects.filter(pk=recap.pk).aexists()

    @pytest.mark.asyncio
    async def test_starting_a_brand_leaves_the_booked_brands_plan_alone(self):
        profile = await WorkspaceProfile.objects.acreate(
            tenant=self.brand_a, mode=WorkspaceProfile.MODE_SELF_SERVE,
            plan_tier=WorkspaceProfile.PLAN_PRO,
        )
        query = """mutation {
          startSelfServeOnboarding(brandName: "Mine") { ok }
        }"""
        for user in (self.ba_user, self.client_a):
            data = await self.ask(user, query)
            assert data["startSelfServeOnboarding"]["ok"]
            await profile.arefresh_from_db()
            assert profile.mode == WorkspaceProfile.MODE_SELF_SERVE, user.email
            assert profile.plan_tier == WorkspaceProfile.PLAN_PRO, user.email

        # A brand set up by Ignite has no such profile yet, and gets a managed one.
        await profile.adelete()
        data = await self.ask(self.client_a, query)
        assert data["startSelfServeOnboarding"]["ok"]
        profile = await WorkspaceProfile.objects.aget(tenant=self.brand_a)
        assert profile.plan_tier == WorkspaceProfile.PLAN_MANAGED_SOW


@pytest.mark.django_db(transaction=True)
class TestOwnRecaps(AmbassadorWritesCase):
    ADD = call("addRecapFile", "AddRecapFileInput")
    ADD_CUSTOM = call("addCustomRecapFile", "AddCustomRecapFileInput")
    REMOVE = call("removeRecapFile", "RemoveRecapFileInput")
    REFILE = call("setCustomRecapFileCategory", "SetCustomRecapFileCategoryInput")

    @pytest.fixture(autouse=True)
    def _filed(self, _records):
        image = FileType.objects.first()
        self.recaps, self.customs, self.files, self.custom_files = {}, {}, {}, {}
        for who, ambassador, filer in (
            ("own", self.ba, self.ba_user),
            # The app files without naming anybody, so the filer is the owner.
            ("unnamed", None, self.ba_user),
            ("other", self.other_ba, self.other_ba_user),
            ("brand", None, self.client_a),
        ):
            recap = Recap.objects.create(
                name=who, event=self.event_1, ambassador=ambassador, created_by=filer
            )
            custom = CustomRecap.objects.create(
                name=who, event=self.event_1, tenant=self.brand_a,
                custom_recap_template=self.template, ambassador=ambassador,
                created_by=filer,
            )
            self.recaps[who], self.customs[who] = recap, custom
            self.files[who] = RecapFile.objects.create(
                name=who, file=f"recaps/photos/{who}.jpg", file_type=image,
                recap=recap, created_by=filer,
            )
            self.custom_files[who] = CustomRecapFile.objects.create(
                name=who, url=f"recaps/photos/{who}.jpg", file_type=image,
                custom_recap=custom, created_by=filer,
            )

    def _calls(self, user, who):
        photo = {"file": upload_name(user.pk, "recaps/photos", ".jpg")}
        return (
            (self.ADD, {"recapId": str(self.recaps[who].id), **photo}),
            (self.ADD_CUSTOM, {"customRecapId": str(self.customs[who].id), **photo}),
            (self.REFILE, {"id": str(self.custom_files[who].id)}),
            (self.REMOVE, {"id": str(self.files[who].id)}),
        )

    @staticmethod
    async def _approve_all():
        for model in (Recap, CustomRecap):
            await model.objects.aupdate(approved=True)

    async def _answers(self, user, who):
        """The answer to each file change, with storage switched off."""
        out = []
        with (
            patch("recaps.mutations.delete_blob"),
            patch("utils.thumb_views.schedule_photo_thumbs"),
        ):
            for query, given in self._calls(user, who):
                data = await self.ask(user, query, input=given)
                (answer,) = data.values()
                out.append((answer["success"], answer["message"]))
        return out

    @staticmethod
    def _files():
        return (
            sorted(RecapFile.objects.values_list("id", "recap_id")),
            sorted(CustomRecapFile.objects.values_list("id", "custom_recap_id")),
        )

    @pytest.mark.asyncio
    async def test_files_on_somebody_elses_recap_are_refused(self):
        before = await sync_to_async(self._files)()
        for who in ("other", "brand"):
            answers = await self._answers(self.ba_user, who)
            assert answers == [
                (False, "Recap not found."),
                (False, "Custom recap not found."),
                (False, "Custom recap not found."),
                (False, "Recap not found."),
            ], who
        assert await sync_to_async(self._files)() == before

    @pytest.mark.asyncio
    async def test_files_on_their_own_recap_still_work(self):
        for who in ("own", "unnamed"):
            answers = await self._answers(self.ba_user, who)
            assert [ok for ok, _ in answers] == [True] * 4, (who, answers)

    @pytest.mark.asyncio
    async def test_the_brand_and_staff_change_files_as_before(self):
        await self._approve_all()
        for user, who in ((self.client_a, "other"), (self.staff, "own")):
            answers = await self._answers(user, who)
            assert [ok for ok, _ in answers] == [True] * 4, (user.email, answers)
        assert all(not ok for ok, _ in await self._answers(self.client_b, "brand"))

    @pytest.mark.asyncio
    async def test_a_member_of_the_brand_team_changes_its_files(self):
        await WorkspaceMembership.objects.acreate(
            tenant=self.brand_a, user=self.ba_user, membership_scope="brand",
            workspace_role=WorkspaceMembership.ROLE_BRAND_REVIEWER,
        )
        # Like the rest of the brand's team, they open approved recaps.
        assert not any(ok for ok, _ in await self._answers(self.ba_user, "other"))
        await self._approve_all()
        answers = await self._answers(self.ba_user, "other")
        assert [ok for ok, _ in answers] == [True] * 4, answers

    @pytest.mark.asyncio
    async def test_somebody_elses_recap_cannot_be_edited_or_decided(self):
        other, custom = str(self.recaps["other"].id), str(self.customs["other"].id)
        event = {"name": "Mine now", "eventId": str(self.event_1.uuid)}
        for query, given in (
            (call("updateRecap", "UpdateRecapInput"),
             {"id": other, **event, "files": [{"file": "recaps/photos/a.jpg"}]}),
            (call("updateCustomRecap", "UpdateCustomRecapInput"),
             {"id": custom, **event, "customRecapTemplateId": to_base64(
                 "CustomRecapTemplate", self.template.id)}),
        ):
            data = await self.ask(self.ba_user, query, input=given)
            (answer,) = data.values()
            assert answer["success"] is False
            assert answer["message"].endswith("ecap not found.")
        for name in ("approveRecap", "deleteRecap", "approveCustomRecap",
                     "deleteCustomRecap"):
            pk = custom if "Custom" in name else other
            kind = name[0].upper() + name[1:] + "Input"
            given = {"id": pk, **({"approved": True} if "approve" in name else {})}
            await self.refused(self.ba_user, call(name, kind), {"input": given})
        assert not await Recap.objects.filter(name="Mine now").aexists()
        assert not await CustomRecap.objects.filter(name="Mine now").aexists()


@pytest.mark.django_db(transaction=True)
class TestWhoseRecapItIs(AmbassadorWritesCase):
    """A recap is for a shift they are booked on, in their own name, and closed
    to them once it is approved."""

    @pytest.fixture(autouse=True)
    def _filed(self, _records):
        # A link to the brand is all they have to the second demo.
        self._book(self.other_ba, self.event_2, approved=True)
        self.recap = Recap.objects.create(
            name="Old", event=self.event_1, ambassador=self.ba,
            products_sold=5, created_by=self.ba_user,
        )
        self.photo = RecapFile.objects.create(
            name="Old", file="recaps/photos/old.jpg", recap=self.recap,
            file_type=FileType.objects.first(), created_by=self.ba_user,
        )
        self.custom = CustomRecap.objects.create(
            name="Old", event=self.event_1, tenant=self.brand_a,
            custom_recap_template=self.template, ambassador=self.ba,
            created_by=self.ba_user,
        )

    def _calls(self, event, *, only=None, **extra):
        """Filing and editing each kind of recap for this shift."""
        shift = {"name": "New", "eventId": str(event.uuid), **extra}
        photo = {"files": [{"file": "a new upload"}]}
        form = {"customRecapTemplateId": to_base64(
            "CustomRecapTemplate", self.template.id)}
        given = {
            "createRecap": {**shift, **photo},
            "updateRecap": {"id": str(self.recap.id), **shift, **photo},
            "createCustomRecap": {**shift, **form},
            "updateCustomRecap": {"id": str(self.custom.id), **shift, **form},
        }
        return {name: given[name] for name in only or given}

    async def _answer(self, user, name, given, **kwargs):
        if given.get("files"):
            photo = upload_name(user.pk, "recaps/photos", ".jpg")
            given = {**given, "files": [{"file": photo}]}
        with (
            patch("recaps.mutations.delete_blob"),
            patch("utils.thumb_views.schedule_photo_thumbs"),
        ):
            result = await self.run_as(
                user, call(name, name[0].upper() + name[1:] + "Input"),
                {"input": given}, **kwargs,
            )
        assert result.errors is None, (name, result.errors)
        (answer,) = result.data.values()
        return answer["success"], answer["message"]

    @staticmethod
    def _rows():
        fields = ("name", "event_id", "ambassador_id", "external_ba_name")
        return (
            sorted(Recap.objects.values_list("id", "products_sold", *fields)),
            sorted(CustomRecap.objects.values_list("id", *fields)),
            sorted(RecapFile.objects.values_list("id", "file", "recap_id")),
        )

    @pytest.mark.asyncio
    async def test_a_shift_they_are_not_booked_on_is_refused(self):
        before = await sync_to_async(self._rows)()
        for names in ({}, {"ambassadorId": str(self.other_ba.id)}):
            for name, given in self._calls(self.event_2, **names).items():
                answer = await self._answer(self.ba_user, name, given)
                assert answer == (False, "Event not found."), name
        answer = await self._answer(
            self.ba_user, "createCustomRecapMobile",
            {"name": "New", "jobId": str(self.job.id), "customRecapTemplateId":
                to_base64("CustomRecapTemplate", self.template.id)},
            app=MOBILE,
        )
        assert answer == (False, "Job not found.")
        assert await sync_to_async(self._rows)() == before

    @pytest.mark.asyncio
    async def test_somebody_elses_name_is_refused(self):
        before = await sync_to_async(self._rows)()
        named = {"ambassadorId": str(self.other_ba.id)}
        for name, given in self._calls(self.event_1, **named).items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer == (False, "Ambassador not found."), name
        assert await sync_to_async(self._rows)() == before

    @pytest.mark.asyncio
    async def test_another_shifts_job_is_refused(self):
        # self.job belongs to the second demo.
        before = await sync_to_async(self._rows)()
        calls = self._calls(self.event_1, jobId=str(self.job.id))
        for name, given in calls.items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer == (False, "Job not found."), name
        assert await sync_to_async(self._rows)() == before

    @pytest.mark.asyncio
    async def test_an_edit_leaves_their_own_name_on_it(self):
        edits = ("updateRecap", "updateCustomRecap")
        for named in ({"externalBaName": "Somebody Else"}, {"ambassadorId": ""}):
            for name, given in self._calls(self.event_1, only=edits, **named).items():
                answer = await self._answer(self.ba_user, name, given)
                assert answer[0] is True, (name, answer)
            for rows in (Recap.objects, CustomRecap.objects):
                saved = await rows.values_list(
                    "name", "ambassador_id", "external_ba_name"
                ).aget()
                assert saved == ("New", self.ba.id, None)

    @pytest.mark.asyncio
    async def test_their_own_shift_in_their_own_name_works(self):
        named = {"ambassadorId": str(self.ba.id)}
        for name, given in self._calls(self.event_1, **named).items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer[0] is True, (name, answer)
        job = await sync_to_async(self._job)(self.brand_a, self.event_1, 7)
        answer = await self._answer(
            self.ba_user, "createCustomRecapMobile",
            {"name": "New", "jobId": str(job.id), "customRecapTemplateId":
                to_base64("CustomRecapTemplate", self.template.id)},
            app=MOBILE,
        )
        assert answer[0] is True, answer

    @pytest.mark.asyncio
    async def test_a_walk_up_shift_counts_before_it_is_approved(self):
        await AmbassadorEvent.objects.acreate(
            ambassador=self.ba, event=self.event_2, tenant=self.brand_a,
            is_approved=False, source=AmbassadorEvent.SOURCE_WALKUP,
            created_by=self.ba_user,
        )
        for name, given in self._calls(self.event_2).items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer[0] is True, (name, answer)

    @pytest.mark.asyncio
    async def test_a_filed_recap_stays_editable_when_the_booking_is_gone(self):
        await AmbassadorEvent.objects.filter(ambassador=self.ba).adelete()
        edits = self._calls(self.event_1, only=("updateRecap", "updateCustomRecap"))
        for name, given in edits.items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer[0] is True, (name, answer)

    @pytest.mark.asyncio
    async def test_an_approved_recap_is_closed_to_them(self):
        for row in (self.recap, self.custom):
            row.approved = True
            await row.asave()
        before = await sync_to_async(self._rows)()
        edits = self._calls(self.event_1, only=("updateRecap", "updateCustomRecap"))
        for name, given in edits.items():
            answer = await self._answer(self.ba_user, name, given)
            assert answer == (
                False, "This recap has been approved and can no longer be edited."
            ), name
        assert await sync_to_async(self._rows)() == before
        for name, given in edits.items():
            answer = await self._answer(self.staff, name, given)
            assert answer[0] is True, (name, answer)

    @pytest.mark.asyncio
    async def test_the_brands_own_people_file_for_anybody(self):
        await WorkspaceMembership.objects.acreate(
            tenant=self.brand_a, user=self.ba_user, membership_scope="brand",
            workspace_role=WorkspaceMembership.ROLE_BRAND_REVIEWER,
        )
        named = {"ambassadorId": str(self.other_ba.id)}
        filing = ("createRecap", "createCustomRecap")
        for user in (self.ba_user, self.client_a, self.staff):
            calls = self._calls(self.event_2, only=filing, **named)
            for name, given in calls.items():
                answer = await self._answer(user, name, given)
                assert answer[0] is True, (user.email, name, answer)


@pytest.mark.django_db(transaction=True)
class TestTheirOwnWorkStillWorks(AmbassadorWritesCase):
    @pytest.mark.asyncio
    async def test_applying_and_withdrawing(self):
        applied = await self.works(
            self.ba_user, call("applyToJob", "ApplyToJobInput"),
            {"input": {"jobId": str(self.jobs[1].id)}}, app=MOBILE,
        )
        assert applied["success"]
        application = await JobApplication.objects.aget(ambassador=self.ba)
        await self.works(
            self.ba_user,
            call("withdrawJobApplication", "WithdrawJobApplicationInput"),
            {"input": {"applicationId": str(application.uuid)}}, app=MOBILE,
        )
        await application.arefresh_from_db()
        assert application.status == JobApplication.STATUS_WITHDRAWN
        await self.works(
            self.ba_user, call("updateJobPreferences", "UpdateJobPreferencesInput"),
            {"input": {"notifyNewGigs": True}}, app=MOBILE,
        )

    @pytest.mark.asyncio
    async def test_a_shift_from_offer_to_clock_out(self):
        soon = self.now + timedelta(minutes=10)
        await Event.objects.filter(pk=self.event_1.pk).aupdate(
            date=soon, start_time=soon, end_time=soon + timedelta(hours=3),
            track_mileage=True,
        )
        shift = {"eventUuid": str(self.event_1.uuid)}
        offer = await AmbassadorEvent.objects.acreate(
            ambassador=self.ba, event=self.event_2, tenant=self.brand_a,
            is_approved=False, created_by=self.staff,
        )
        for name, given in (
            ("respondToShiftOffer",
             {"ambassadorEventUuid": str(offer.uuid), "accepted": True}),
            ("confirmShift", shift),
            ("reportShiftStatus", {**shift, "status": "running_late"}),
            ("arriveAtShift", shift),
            ("startMileageSession", shift),
            ("clockInToShift", {**shift, "confirmFar": True}),
            ("clockOutOfShift", shift),
        ):
            kind = name[0].upper() + name[1:] + "Input"
            await self.works(
                self.ba_user, call(name, kind), {"input": given}, app=MOBILE
            )
        await offer.arefresh_from_db()
        assert offer.is_approved is True
        assert await Attendance.objects.filter(ambassador_id=self.ba.id).aexists()

    @pytest.mark.asyncio
    async def test_filing_a_recap_on_the_website(self):
        with patch("utils.thumb_views.schedule_photo_thumbs"):
            await self.works(
                self.ba_user, call("createRecap", "CreateRecapInput"),
                {"input": {
                    "name": "Mine", "eventId": str(self.event_1.uuid),
                    "files": [{"file": upload_name(self.ba_user.pk, "recaps", ".jpg")}],
                }},
            )
        await self.works(
            self.ba_user, call("createCustomRecap", "CreateCustomRecapInput"),
            {"input": {
                "name": "Mine", "eventId": str(self.event_1.uuid),
                "customRecapTemplateId": to_base64(
                    "CustomRecapTemplate", self.template.id
                ),
            }},
        )
        assert await CustomRecap.objects.filter(
            name="Mine", ambassador=self.ba
        ).acount() == 1

    @pytest.mark.asyncio
    async def test_editing_their_own_recap_on_the_website(self):
        recap = await Recap.objects.acreate(
            name="Old", event=self.event_1, ambassador=self.ba,
            created_by=self.ba_user,
        )
        custom = await CustomRecap.objects.acreate(
            name="Old", event=self.event_1, tenant=self.brand_a,
            custom_recap_template=self.template, ambassador=self.ba,
            created_by=self.ba_user,
        )
        event = {"name": "New", "eventId": str(self.event_1.uuid)}
        await self.works(
            self.ba_user, call("updateRecap", "UpdateRecapInput"),
            {"input": {
                "id": str(recap.id), **event,
                "files": [{"file": upload_name(self.ba_user.pk, "recaps", ".jpg")}],
            }},
        )
        await self.works(
            self.ba_user, call("updateCustomRecap", "UpdateCustomRecapInput"),
            {"input": {
                "id": str(custom.id), **event,
                "customRecapTemplateId": to_base64(
                    "CustomRecapTemplate", self.template.id
                ),
            }},
        )
        for row in (recap, custom):
            await row.arefresh_from_db()
            assert row.name == "New"

    @pytest.mark.asyncio
    async def test_their_account_notifications_and_workspace(self):
        password = secrets.token_urlsafe(16)
        await self.works(
            self.ba_user, call("changeUserPassword", "ChangeUserPasswordInput"),
            {"input": {
                "id": str(self.ba_user.id),
                "password1": password, "password2": password,
            }},
        )
        await self.works(
            self.ba_user,
            "mutation A($v: String!) { acceptLegalTerms(version: $v) { success } }",
            {"v": legal_versions.current_version()},
        )
        for name in ("markNotificationsRead", "dismissNotifications"):
            assert await self.ask(self.ba_user, "mutation { %s }" % name) == {name: 0}
        switched = await self.ask(
            self.ba_user,
            """mutation S($brand: String!) {
              switchWorkspaceContext(tenantUuid: $brand) { ok error }
            }""",
            brand=str(self.brand_a.uuid),
        )
        assert switched["switchWorkspaceContext"] == {"ok": True, "error": None}

    @pytest.mark.asyncio
    async def test_profile_availability_and_paperwork(self):
        for name, given in (
            ("updateBaProfile", {"bio": "Ten years of demos"}),
            ("setAvailability", {"slots": [
                {"weekday": 1, "startTime": "09:00", "endTime": "17:00"}]}),
            ("addDocument", {
                "docType": "other",
                "file": upload_name(self.ba_user.pk, "documents", ".pdf"),
            }),
            ("registerPushToken", {"token": "ExponentPushToken[x]", "platform": "ios"}),
        ):
            kind = name[0].upper() + name[1:] + "Input"
            await self.works(
                self.ba_user, call(name, kind), {"input": given}, app=MOBILE
            )

    @pytest.mark.asyncio
    async def test_clearing_availability_and_paperwork_touches_only_their_own(self):
        other = await Ambassador.objects.aget(user=self.other_ba_user)
        for ba in (self.ba, other):
            await AmbassadorAvailability.objects.acreate(
                ambassador=ba, weekday=1, start_time=time(9), end_time=time(17),
                is_recurring=True,
            )
        mine, theirs = [
            await AmbassadorDocument.objects.acreate(
                ambassador=ba, doc_type="other", file="docs/a.pdf"
            )
            for ba in (self.ba, other)
        ]
        await self.works(
            self.ba_user, "mutation { clearAvailability { success message } }", {},
            app=MOBILE,
        )
        remove = call("deleteDocument", "DeleteDocumentInput")
        with patch("documents.mutations.delete_blob"):
            await self.works(
                self.ba_user, remove, {"input": {"uuid": str(mine.uuid)}}, app=MOBILE
            )
        answer = await self.run_as(
            self.ba_user, remove, {"input": {"uuid": str(theirs.uuid)}}, app=MOBILE
        )
        assert answer.data["deleteDocument"]["success"] is False
        for model in (AmbassadorAvailability, AmbassadorDocument):
            assert await sync_to_async(owners)(model) == [other.id], model

    @pytest.mark.asyncio
    async def test_asking_for_more_time_on_their_own_shift(self):
        ask = call("requestExtension", "RequestExtensionInput")
        given = {"input": {"eventUuid": str(self.event_1.uuid), "minutesRequested": 30}}
        await self.works(self.ba_user, ask, given, app=MOBILE)
        booking: Any = self.booking
        given = {"input": {
            "ambassadorEventUuid": str(booking.uuid), "minutesRequested": 30,
        }}
        answer = await self.run_as(self.other_ba_user, ask, given, app=MOBILE)
        assert answer.data["requestExtension"]["message"] == "Not your shift."
        assert await sync_to_async(owners)(ShiftExtensionRequest) == [self.ba.id]

    @pytest.mark.asyncio
    async def test_editing_a_recap_never_approves_it(self):
        custom = await CustomRecap.objects.acreate(
            name="Old", event=self.event_1, tenant=self.brand_a,
            custom_recap_template=self.template, ambassador=self.ba,
            created_by=self.ba_user,
        )
        edit = call("updateCustomRecapMobile", "UpdateCustomRecapMobileInput")
        given = {"input": {"id": str(custom.id), "name": "New", "approved": True}}
        await self.works(self.ba_user, edit, given, app=MOBILE)
        await custom.arefresh_from_db()
        assert (custom.name, custom.approved) == ("New", False)
        given["input"]["name"] = "Taken"
        answer = await self.run_as(self.other_ba_user, edit, given, app=MOBILE)
        assert answer.data["updateCustomRecapMobile"]["success"] is False
        await custom.arefresh_from_db()
        assert custom.name == "New"

    @pytest.mark.asyncio
    async def test_chat_settings_help_and_reads(self):
        opened = await self.works(
            self.ba_user, call("openChatThread", "OpenChatThreadInput", "uuid"),
            {"input": {}},
        )
        thread = {"threadUuid": opened["uuid"]}
        await self.works(
            self.ba_user, call("sendChatMessage", "SendChatMessageInput", "uuid"),
            {"input": {**thread, "body": "Running late"}},
        )
        read = await self.ask(
            self.ba_user,
            """mutation R($input: MarkChatThreadReadInput!) {
              markChatThreadRead(input: $input)
            }""",
            input=thread,
        )
        assert read == {"markChatThreadRead": 0}
        for name, given in (
            ("setMyPreferences", {"prefs": {"timezone": "America/Denver"}}),
            ("createSupportTicket", {"subject": "Help", "body": "Where is my pay?"}),
        ):
            kind = name[0].upper() + name[1:] + "Input"
            await self.works(self.ba_user, call(name, kind), {"input": given})
        await self.works(
            self.ba_user, "mutation { rotateCalendarFeedToken { __typename } }", {}
        )

    @pytest.mark.asyncio
    async def test_signing_in_again_and_resetting_while_signed_in(self):
        """These answer for themselves; the point is that they are not refused."""
        for query, variables in (
            (call("requestPasswordReset", "RequestPasswordResetInput"),
             {"input": {"email": self.ba_user.email}}),
            (call("requestMagicLink", "RequestMagicLinkInput"),
             {"input": {"email": self.ba_user.email}}),
            (call("refreshToken", "RefreshTokenInput", "success"),
             {"input": {"refreshToken": "not-a-token"}}),
        ):
            result = await self.run_as(self.ba_user, query, variables)
            assert REFUSED not in str(result.errors), query
            assert result.data is not None, (query, result.errors)


@pytest.mark.django_db(transaction=True)
class TestWhoIsAnAmbassador(AmbassadorWritesCase):
    def _goals(self, brand):
        return GOALS, {"tenant": str(brand.id)}

    async def _sold_goals(self):
        return [t async for t in TenantGoal.objects.values_list("tenant_id", flat=True)]

    @pytest.mark.asyncio
    async def test_a_client_of_another_brand_keeps_every_right_there(self):
        await sync_to_async(self.create_tenanted_user)(self.ba_user, self.brand_b)
        # A plain membership is what a booking leaves behind too.
        await self.refused(self.ba_user, *self._goals(self.brand_b))
        member = await self._member(self.brand_b, WorkspaceMembership.ROLE_BRAND_ADMIN)
        await self.works(self.ba_user, *self._goals(self.brand_b))
        await self.refused(self.ba_user, *self._goals(self.brand_a))
        assert await self._sold_goals() == [self.brand_b.id]

        # A call that names only the record goes by the brand picked on screen.
        query = call("deleteJob", "DeleteJobInput")
        job = {"input": {"id": str(self.job_b.id)}}
        for brand in (None, self.brand_a):
            await self.refused(self.ba_user, query, job, picked=brand)
        await self.works(self.ba_user, query, job, picked=self.brand_b)

        member.status = WorkspaceMembership.STATUS_REVOKED
        await member.asave()
        await self.refused(self.ba_user, *self._goals(self.brand_b))

    @pytest.mark.asyncio
    async def test_a_brand_of_their_own_opens_no_other(self):
        """Anyone signed in may start a brand. Naming it does not carry a
        record of the brand they are booked on."""
        started = await self.ask(self.ba_user, """mutation {
          startSelfServeOnboarding(brandName: "Mine", forceNewWorkspace: true) { ok }
        }""")
        assert started["startSelfServeOnboarding"]["ok"]
        mine = await Tenant.objects.aget(name="Mine")
        for name, record in (
            ("deleteJob", self.job),
            ("deleteActivationPlan", self.plan),
            ("deleteForm", self.form),
            ("deleteProduct", self.product),
        ):
            query = call(name, name[0].upper() + name[1:] + "Input")
            result = await self.run_as(
                self.ba_user, query, {"input": {"id": str(record.pk)}}, picked=mine
            )
            answer = (result.data or {}).get(name) or {"success": False}
            assert answer["success"] is False, (name, answer)
        assert await Job.objects.filter(pk=self.job.pk, deleted_at=None).aexists()
        for record in (self.plan, self.form, self.product):
            await record.arefresh_from_db()

        # Nor does it send a new record to the brand picked on screen.
        await self.works(
            self.ba_user, call("saveForm", "SaveFormInput"),
            {"input": {"name": "Mine too", "tenantId": str(mine.id)}},
            picked=self.brand_a,
        )
        assert await CustomForm.objects.filter(name="Mine too", tenant=mine).aexists()
        # Their work on the other brand is as it was once the call is over.
        await self.works(
            self.ba_user, call("confirmShift", "ConfirmShiftInput"),
            {"input": {"eventUuid": str(self.event_1.uuid)}}, app=MOBILE,
        )
        assert await TenantedUser.objects.filter(user=self.ba_user).acount() == 2

    @pytest.mark.asyncio
    async def test_a_distributor_login_carries_no_record_across_brands(self):
        """A distributor on one brand and a full client of another: naming the
        second does not reach a record of the first."""
        await sync_to_async(self.create_tenanted_user)(
            self.distributor_user, self.brand_b
        )
        assigned = await AmbassadorJob.objects.acreate(
            tenant=self.brand_a, job=self.job, ambassador=self.ba,
            rate=self.job.rate,
            status=await sync_to_async(self.create_status)("Assigned", self.brand_a),
            created_by=self.staff,
        )
        for name, input_type, field, record in (
            ("deleteJob", "DeleteJobInput", "id", self.job),
            ("deleteActivationPlan", "DeleteActivationPlanInput", "id", self.plan),
            ("deleteForm", "DeleteFormInput", "id", self.form),
            ("deleteProduct", "DeleteProductInput", "id", self.product),
            (
                "unassignAmbassadorJob", "UnassignAmbassadorJobInput",
                "ambassadorJobId", assigned,
            ),
        ):
            result = await self.run_as(
                self.distributor_user, call(name, input_type),
                {"input": {field: str(record.pk)}}, picked=self.brand_b,
            )
            answer = (result.data or {}).get(name) or {"success": False}
            assert answer["success"] is False, (name, answer)
        for record in (self.plan, self.form, self.product, assigned):
            await record.arefresh_from_db()
        assert await Job.objects.filter(pk=self.job.pk, deleted_at=None).aexists()

        await self.works(
            self.distributor_user, call("deleteJob", "DeleteJobInput"),
            {"input": {"id": str(self.job_b.id)}}, picked=self.brand_b,
        )

    @pytest.mark.asyncio
    async def test_a_field_agency_role_is_not_a_client(self):
        await sync_to_async(self.create_tenanted_user)(self.ba_user, self.brand_b)
        await self._member(self.brand_b, WorkspaceMembership.ROLE_PROVIDER_MANAGER)
        await self.refused(self.ba_user, *self._goals(self.brand_b))

    @pytest.mark.asyncio
    async def test_a_distributor_there_stays_read_only(self):
        await self._member(self.brand_a, WorkspaceMembership.ROLE_BRAND_ADMIN)
        await self.works(self.ba_user, *self._goals(self.brand_a))
        await UserDistributor.objects.acreate(
            name="Rep", distributor=self.distributor_1, user=self.ba_user,
            created_by=self.staff,
        )
        await self.refused(self.ba_user, *self._goals(self.brand_a))

    @pytest.mark.asyncio
    async def test_ignite_staff_are_never_limited(self):
        """Staff who also work shifts. As everywhere else, an Ignite address
        alone does not make an ambassador login staff."""
        for flags in ({"is_staff": True}, {"is_superuser": True}):
            staff = await sync_to_async(self._login)(
                next(iter(flags)), "ambassador", **flags
            )
            await self.works(staff, *self._goals(self.brand_a))
        await type(self.ba_user).objects.filter(pk=self.ba_user.pk).aupdate(
            email=f"ba.{self.uid}@igniteproductions.co"
        )
        await self.refused(self.ba_user, *self._goals(self.brand_a))

    @pytest.mark.asyncio
    async def test_a_client_login_with_an_ambassador_profile_is_a_client(self):
        await sync_to_async(self.create_ambassador)(self.client_a)
        await self.works(self.client_a, *self._goals(self.brand_a))


@pytest.mark.django_db(transaction=True)
class TestInvitedAsAClient(AmbassadorWritesCase):
    """Ignite staff invite somebody who already works shifts as a brand's
    client. The login keeps its role, so the brand has to know them."""

    ONE = call("inviteUser", "InviteUserInput")
    MANY = call("inviteClientUsers", "InviteClientUsersInput")
    PLAN = call("createActivationPlan", "CreateActivationPlanInput")
    FORM = call("saveForm", "SaveFormInput")

    async def _invite(self, user, brand, *, many=False, role="client"):
        given: dict[str, Any] = {"tenantId": str(brand.id)}
        if many:
            given["rows"] = [{"email": user.email}]
        else:
            given |= {"email": user.email, "role": role}
        with patch("tenants.mutations.MagicLinkMailer") as mailer:
            mailer.return_value.send_async_now = AsyncMock()
            await self.works(
                self.staff, self.MANY if many else self.ONE, {"input": given}
            )

    async def _may_write(self, user, brand):
        for query in (self.PLAN, self.FORM):
            await self.works(
                user, query, {"input": {"name": "New", "tenantId": str(brand.id)}}
            )

    async def _may_not_write(self, user, brand):
        for query in (self.PLAN, self.FORM):
            await self.refused(
                user, query, {"input": {"name": "New", "tenantId": str(brand.id)}}
            )

    @pytest.mark.asyncio
    async def test_they_write_for_that_brand_and_no_other(self):
        for user, many in ((self.ba_user, False), (self.other_ba_user, True)):
            await self._may_not_write(user, self.brand_b)
            await self._invite(user, self.brand_b, many=many)
            await self._may_write(user, self.brand_b)
            await self._may_not_write(user, self.brand_a)
            await user.arefresh_from_db()
            assert user.role_id == self.roles["ambassador"].id

    @pytest.mark.asyncio
    async def test_they_get_what_any_client_of_the_brand_has(self):
        await self._invite(self.ba_user, self.brand_b)
        invited, client = [
            await sync_to_async(resolve_workspace_access)(user, tenant=self.brand_b)
            for user in (self.ba_user, self.client_b)
        ]
        for name in ("workspace_role", "can_approve_recaps", "can_approve_finance",
                     "can_approve_spend", "can_edit_brand_ops", "is_brand_admin"):
            assert getattr(invited, name) == getattr(client, name), name

    @pytest.mark.asyncio
    async def test_the_command_does_the_same(self):
        await sync_to_async(call_command)(
            "add_tenant_user", "--tenant-id", str(self.brand_b.id),
            "--email", self.ba_user.email, "--role", "client", "--apply",
            stdout=StringIO(),
        )
        await self._may_write(self.ba_user, self.brand_b)

    @pytest.mark.asyncio
    async def test_an_invite_to_work_shifts_makes_no_client(self):
        await self._invite(self.ba_user, self.brand_b, role="ambassador")
        await self._may_not_write(self.ba_user, self.brand_b)
        # Nor does a client's own login need one: its role says it.
        await self._invite(self.client_a, self.brand_b, many=True)
        assert not await WorkspaceMembership.objects.aexists()

    @pytest.mark.asyncio
    async def test_a_second_invite_restores_but_never_lowers(self):
        member = await WorkspaceMembership.objects.acreate(
            tenant=self.brand_b, user=self.ba_user, membership_scope="brand",
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        )
        await self._invite(self.ba_user, self.brand_b)
        await member.arefresh_from_db()
        assert member.workspace_role == WorkspaceMembership.ROLE_BRAND_ADMIN

        member.status = WorkspaceMembership.STATUS_REVOKED
        member.revoked_at = self.now
        await member.asave()
        await self._may_not_write(self.ba_user, self.brand_b)
        await self._invite(self.ba_user, self.brand_b, many=True)
        await member.arefresh_from_db()
        assert member.workspace_role == WorkspaceMembership.ROLE_BRAND_REVIEWER
        assert member.revoked_at is None
        await self._may_write(self.ba_user, self.brand_b)

    @pytest.mark.asyncio
    async def test_removing_the_person_ends_it(self):
        await self._invite(self.ba_user, self.brand_b)
        await self.works(
            self.staff, call("deleteUser", "DeleteUserInput"),
            {"input": {"userId": str(self.ba_user.id)}},
        )
        await self._invite(self.ba_user, self.brand_b, role="ambassador")
        await self._may_not_write(self.ba_user, self.brand_b)


@pytest.mark.django_db(transaction=True)
class TestEveryMutation(AmbassadorWritesCase):
    async def _refusal(self, query, user, **headers):
        gate: Any = DistributorReadOnly(execution_context=None)
        gate.execution_context = SimpleNamespace(
            context=SimpleNamespace(
                request=SimpleNamespace(user=user, headers=headers)
            ),
            graphql_document=parse(query), operation_name=None, variables={},
            result=None,
        )
        async for _ in gate.on_execute():
            pass
        result = gate.execution_context.result
        return result and result.errors[0].message

    @staticmethod
    def _mutations(schema):
        return set(schema._schema.mutation_type.fields)

    @pytest.mark.asyncio
    async def test_a_mutation_not_on_the_list_is_refused_on_every_schema(self):
        for name, schema in SCHEMAS.items():
            for field in self._mutations(schema):
                query = "mutation { %s }" % field
                expected = None if field in AMBASSADOR_MUTATIONS else REFUSED
                assert await self._refusal(query, self.ba_user) == expected, (
                    name, field,
                )
        assert await self._refusal("mutation { addedLater }", self.ba_user) == REFUSED

    @pytest.mark.asyncio
    async def test_a_refused_change_cannot_ride_along(self):
        for query in (
            "mutation { __typename a: deleteJob }",
            "mutation { applyToJob b: deleteJob }",
            "mutation { ...F } fragment F on Mutation { deleteJob }",
            "mutation { ... on Mutation { deleteJob } }",
        ):
            assert await self._refusal(query, self.ba_user) == REFUSED, query
            assert await self._refusal(query, self.client_a) is None, query
            assert await self._refusal(query, self.staff) is None, query
            assert await self._refusal(query, self.distributor_user) == READ_ONLY

    @pytest.mark.asyncio
    async def test_reads_are_never_checked(self):
        assert await self._refusal("query { jobs }", self.ba_user) is None

    def test_the_lists_name_real_mutations(self):
        real = set().union(*(self._mutations(s) for s in SCHEMAS.values()))
        assert AMBASSADOR_MUTATIONS - DISTRIBUTOR_MUTATIONS <= real
        assert DISTRIBUTOR_MUTATIONS <= AMBASSADOR_MUTATIONS

    @pytest.mark.asyncio
    async def test_the_check_costs_the_same_however_much_is_sent(self):
        async def cost(query, user):
            seen = CaptureQueriesContext(connection)
            await sync_to_async(seen.__enter__)()
            await self._refusal(query, user)
            await sync_to_async(seen.__exit__)(None, None, None)
            return len(seen)

        one = "mutation { deleteJob }"
        ten = "mutation { %s }" % " ".join(f"a{n}: deleteJob" for n in range(10))
        for user in (self.ba_user, self.client_a, self.distributor_user):
            assert await cost(one, user) == await cost(ten, user)
        assert await cost("mutation { setMyPreferences }", self.ba_user) == 0

    def test_the_role_is_the_logins_own(self):
        assert self.ba_user.role.slug == Role.AMBASSADOR_SLUG


@pytest.mark.django_db(transaction=True)
class TestBrandImages(AmbassadorWritesCase):
    """The brand kit studio replaces product photos and covers without GraphQL."""

    CALLS = ("sku-packshot", "sku-packshot/revert", "pitch-cover", "ideal-setup",
             "shelf-concept")

    def _post(self, user, name):
        client = Client()
        client.force_login(user)
        with (
            override_settings(OPENAI_API_KEY=""),
            patch("tenants.brand_kit_studio.httpx.Client.post") as sent,
        ):
            response = client.post(
                f"/api/brand-kit/studio/{name}",
                data={"tenantId": str(self.brand_a.id),
                      "productId": str(self.product.id)},
                content_type="application/json",
            )
        assert not sent.called
        return response

    def test_an_ambassador_cannot_replace_them(self):
        for name in self.CALLS:
            answer = self._post(self.ba_user, name)
            assert answer.status_code == 403, name
            assert answer.json()["message"] == REFUSED
            for user in (self.client_a, self.staff):
                assert self._post(user, name).status_code != 403, (name, user.email)

    def test_a_member_of_the_brand_team_can(self):
        WorkspaceMembership.objects.create(
            tenant=self.brand_a, user=self.ba_user, membership_scope="brand",
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        )
        for name in self.CALLS:
            assert self._post(self.ba_user, name).status_code != 403, name

    def test_looking_at_the_page_is_unchanged(self):
        client = Client()
        client.force_login(self.ba_user)
        status = client.get(
            f"/api/brand-kit/studio/status?tenantId={self.brand_a.id}"
        )
        assert status.status_code == 200


@pytest.mark.django_db(transaction=True)
class TestBrandDownloads(AmbassadorWritesCase):
    """A brand's whole data goes to its clients and Ignite, not to the
    ambassadors who work its shifts."""

    @pytest.fixture(autouse=True)
    def _open_to_the_brand(self, _records):
        Tenant.objects.filter(pk=self.brand_a.pk).update(
            program_share_enabled=True,
            recap_export_sheet_url="https://docs.google.com/spreadsheets/d/abc/edit",
        )
        BuyerPitchDeck.objects.create(
            tenant=self.brand_a, title="Deck", created_by=self.staff,
            token="deck", period_start="2027-01-01", period_end="2027-01-31",
        )

    def _files(self) -> dict[str, tuple[str, dict]]:
        brand = {"t": str(self.brand_a.id)}
        return {
            "exportFullBrandDataPack": (
                "mutation D($t: ID!) "
                "{ exportFullBrandDataPack(tenantId: $t) { ok message } }", brand),
            "exportExecutiveSnapshotPdf": (
                "mutation D($t: ID!) "
                "{ exportExecutiveSnapshotPdf(tenantId: $t) { ok error } }", brand),
            "mintBiFeedToken": (
                "mutation D($t: ID!) "
                "{ mintBiFeedToken(tenantId: $t) { ok message } }", brand),
        }

    async def _links(self, user) -> list:
        """What each query that hands out a file or a link answers."""
        found = []
        for field, rest in (
            ("clientSheetSyncConfig", "(tenantId: $t) { sheetUrl }"),
            ("programShareLink", "(tenantId: $t) { token }"),
            ("buyerPitchDecks", "(tenantId: $t) { uuid }"),
        ):
            result = await self.run_as(
                user, f"query L($t: ID!) {{ {field}{rest} }}",
                {"t": str(self.brand_a.id)},
            )
            answer = result.data and result.data[field]
            if field == "programShareLink":  # always answers, with no token when off
                answer = answer["token"]
            found.append(bool(answer))
        return found

    async def _buyer_report(self, user):
        report = {"period_start": "2027-01-04"}
        with (
            patch("pilot.schema.build_weekly_buyer_store_report", return_value=report),
            patch("pilot.schema.export_weekly_buyer_report_csv", return_value="a,b"),
            patch("pilot.schema.require_plan_feature"),
        ):
            return await self.run_as(
                user, "query B { exportWeeklyBuyerReport { content } }", {},
                picked=self.brand_a,
            )

    @pytest.mark.asyncio
    async def test_an_ambassador_gets_no_brand_file_or_link(self):
        assert await TenantedUser.objects.filter(
            user=self.ba_user, tenant=self.brand_a, is_active=True
        ).aexists()
        for query, variables in self._files().values():
            await self.refused(self.ba_user, query, variables)
        for kind in ("ExportRecapsXlsx", "ExportCustomRecapsXlsx"):
            name = kind[0].lower() + kind[1:]
            data = await self.ask(
                self.ba_user, call(name, f"{kind}Input"),
                input={"tenantId": str(self.brand_a.id)},
            )
            assert data[name]["success"] is False
        assert await self._links(self.ba_user) == [False] * 3
        result = await self._buyer_report(self.ba_user)
        assert result.data is None and result.errors

    @pytest.mark.asyncio
    async def test_the_brand_and_staff_download_as_before(self):
        await self._member(self.brand_a, WorkspaceMembership.ROLE_BRAND_ADMIN)
        # The last is an ambassador who is a client of this brand too.
        for user in (self.client_a, self.staff, self.ba_user):
            for name, (query, variables) in self._files().items():
                with patch(
                    "pilot.executive_snapshot.export_executive_snapshot_pdf_b64",
                    return_value={
                        "filename": "a.pdf", "month_label": "May", "pdf_base64": "YQ==",
                    },
                ):
                    result = await self.run_as(user, query, variables)
                assert result.errors is None, (user.email, name, result.errors)
                assert result.data[name]["ok"], (user.email, result.data)
            assert await self._links(user) == [True] * 3, user.email
            result = await self._buyer_report(user)
            assert result.errors is None, (user.email, result.errors)
            assert result.data["exportWeeklyBuyerReport"]["content"] == "a,b"
