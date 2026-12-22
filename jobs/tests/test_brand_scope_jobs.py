"""Jobs: a brand fills them with people it works with, on its own terms."""

import pytest

from ambassadors.models import AmbassadorEvent
from config.schema_mobile import schema_mobile
from jobs import models
from tenants.models import TenantedUser
from utils.tests.client_access_base import ClientAccessCase

ASSIGN = """mutation A($input: AssignAmbassadorToJobInput!) {
  assignAmbassadorToJob(input: $input) { success message } }"""
INVITE = """mutation I($input: InviteAmbassadorsToJobInput!) {
  inviteAmbassadorsToJob(input: $input) {
    success message ambassadorJobs { ambassadorId } } }"""
FAVORITE = """mutation F($input: AddFavoriteAmbassadorInput!) {
  addFavoriteAmbassador(input: $input) { success message } }"""
REVIEW = """mutation R($input: CreateAmbassadorToAmbassadorReviewInput!) {
  createAmbassadorToAmbassadorReview(input: $input) { success message } }"""
AGREEMENT = """query G($id: ID) {
  activeContractorAgreement(tenantId: $id) { version body } }"""


class _Case(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _jobs(self, _brands):
        self.bree_user = self._login(
            "bree", "ambassador", self.brand_b, first_name="Bree", last_name="Halloran"
        )
        self.bree = self.create_ambassador(self.bree_user)

    async def _job(self, event, **values):
        by = {"created_by": self.staff}
        title, _ = await models.JobTitle.objects.aget_or_create(
            name="BA", tenant=event.tenant, defaults=by
        )
        return await models.Job.objects.acreate(
            name="Demo", code="J1", address="1 St", event=event, job_title=title,
            tenant=event.tenant, lifecycle_status=models.Job.STATUS_POSTED,
            **values, **by,
        )


@pytest.mark.django_db(transaction=True)
class TestStaffing(_Case):
    async def _assign(self, user, job, ambassador):
        data = await self.ask(user, ASSIGN, input={
            "jobId": str(job.pk), "ambassadorId": str(ambassador.pk),
        })
        return data["assignAmbassadorToJob"]

    @pytest.mark.asyncio
    async def test_a_brand_assigns_people_it_works_with(self):
        job = await self._job(self.event_2)
        assert await self._assign(self.client_a, job, self.bree) == {
            "success": False, "message": "Job or ambassador not found.",
        }
        await job.arefresh_from_db()
        assert job.lifecycle_status == models.Job.STATUS_POSTED
        assert not await models.JobApplication.objects.aexists()
        assert not await AmbassadorEvent.objects.filter(ambassador=self.bree).aexists()

        # Applying for the job is enough.
        await models.JobApplication.objects.acreate(
            job=job, ambassador=self.bree, tenant=self.brand_a
        )
        assert await self._assign(self.client_a, job, self.bree) == {
            "success": True, "message": "Bree H. assigned to the job.",
        }

    @pytest.mark.asyncio
    async def test_the_answer_names_the_ambassador_the_way_the_login_sees_them(self):
        job = await self._job(self.event_2)
        answer = await self._assign(self.client_a, job, self.ba)
        assert answer == {"success": True, "message": "Quinn Z. assigned to the job."}

        self.other_ba_user.first_name = self.other_ba_user.last_name = ""
        await self.other_ba_user.asave()
        job = await self._job(self.event_2)
        answer = await self._assign(self.client_a, job, self.other_ba)
        assert answer == {"success": True, "message": "BA assigned to the job."}

        job = await self._job(self.event_2)
        answer = await self._assign(self.staff, job, self.bree)
        assert answer["message"] == "Bree Halloran assigned to the job."

    @pytest.mark.asyncio
    async def test_invites_favorites_and_reviews_follow_the_same_rule(self):
        by = {"created_by": self.staff}
        kind = await models.RateType.objects.acreate(
            name="Hourly", tenant=self.brand_a, **by
        )
        rate = await models.Rate.objects.acreate(
            amount=25, rate_type=kind, tenant=self.brand_a, **by
        )
        await models.Status.objects.acreate(
            name="Invited", slug="invited", tenant=self.brand_a, **by
        )
        job = await self._job(self.event_2, rate=rate)

        def _calls(ambassador):
            pk = str(ambassador.pk)
            return (
                (INVITE, "inviteAmbassadorsToJob",
                 {"jobId": str(job.pk), "ambassadorIds": [pk]}),
                (FAVORITE, "addFavoriteAmbassador", {"ambassadorId": pk}),
                (REVIEW, "createAmbassadorToAmbassadorReview",
                 {"ambassadorId": pk, "description": "Ok", "rate": 3}),
            )

        for query, field, values in _calls(self.bree):
            data = await self.ask(self.client_a, query, input=values)
            assert not data[field].get("ambassadorJobs"), field
            # An invitation skips who it cannot find, as it always has.
            assert data[field]["success"] is (query == INVITE), (field, data[field])
        for table in (
            models.AmbassadorJob, models.TenantFavoriteAmbassador,
            models.AmbassadorToAmbassadorReview,
        ):
            assert not await table.objects.filter(ambassador=self.bree).aexists()
        for query, field, values in _calls(self.ba):
            data = await self.ask(self.client_a, query, input=values)
            assert data[field]["success"] is True, (field, data[field])


@pytest.mark.django_db(transaction=True)
class TestAgreement(_Case):
    @pytest.mark.asyncio
    async def test_a_brands_terms_are_for_people_who_deal_with_it(self):
        by = {"created_by": self.staff}
        await models.ContractorAgreement.objects.acreate(
            version="all", body="Standard terms", is_active=True
        )
        await models.ContractorAgreement.objects.acreate(
            version="bee", body="Brand B terms", is_active=True, tenant=self.brand_b
        )
        await TenantedUser.objects.acreate(
            user=self.client_a, tenant=self.brand_b, is_active=False, **by
        )

        async def _version(user):
            data = await self.ask(user, AGREEMENT, id=str(self.brand_b.pk))
            return data["activeContractorAgreement"]["version"]

        for user in (self.staff, self.client_b, self.bree_user):
            assert await _version(user) == "bee", user.email
        for user in (self.client_a, self.distributor_user, self.ba_user):
            assert await _version(user) == "all", user.email

        # Any ambassador may apply for a posted job, and reads its terms first.
        await self._job(self.event_b)
        self.schema = schema_mobile
        assert await _version(self.ba_user) == "bee"
        assert await _version(self.client_a) == "all"
