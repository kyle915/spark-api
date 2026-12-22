"""Applications and reviews of an ambassador: staff, or the one they are about."""

import pytest
from strawberry.relay import to_base64

from jobs import models
from utils.tests.client_access_base import ClientAccessCase

NODES = "edges { node { id ambassador { id user { firstName lastName email } } } }"

APPLICANTS = "query J($jobId: ID!) { jobApplicants(jobId: $jobId, first: 9) { %s } }" % NODES


@pytest.mark.django_db(transaction=True)
class TestApplicantAccess(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _job(self, _brands):
        self.job = self.create_job(
            name="Demo", code="J1", address="1 St", event=self.event_1,
            job_title=self.create_job_title("BA", self.brand_a), tenant=self.brand_a,
        )
        self.job_application = self.create_ambassador_job(
            ambassador=self.ba,
            job=self.job,
            status=self.create_status("Applied", self.brand_a),
            rate=self.create_rate(
                30, self.create_rate_type("Hourly", self.brand_a), self.brand_a
            ),
            tenant=self.brand_a,
        )
        about = {
            "ambassador": self.ba, "tenant": self.brand_a, "created_by": self.staff,
            "description": "Late twice", "rate": 1,
        }
        self.review = models.CompanyToAmbassadorReview.objects.create(
            job=self.job, **about
        )
        self.peer_review = models.AmbassadorToAmbassadorReview.objects.create(**about)

    @pytest.mark.asyncio
    async def test_lists(self):
        lists = [
            (APPLICANTS, "jobApplicants", {"jobId": to_base64("Job", self.job.id)}),
        ] + [
            ("query { %s(first: 9) { %s } }" % (name, nodes), name, {})
            for name, nodes in (
                ("ambassadorJobs", NODES),
                ("companyToAmbassadorReviews", "edges { node { id } }"),
                ("ambassadorToAmbassadorReviews", "edges { node { id } }"),
            )
        ]
        for query, field, args in lists:
            await self.assert_private(query, field, [], **args)
            own = await self.ask(self.ba_user, query, **args)
            assert len(own[field]["edges"]) == 1, field

    @pytest.mark.asyncio
    async def test_single_records(self):
        for field, record in (
            ("ambassadorJob", self.job_application),
            ("companyToAmbassadorReview", self.review),
            ("ambassadorToAmbassadorReview", self.peer_review),
        ):
            query = "query O($uuid: ID) { %s(uuid: $uuid) { id } }" % field
            await self.assert_private(
                query, field, None, users=[self.client_a, self.distributor_user],
                uuid=str(record.uuid),
            )
            assert (await self.ask(self.ba_user, query, uuid=str(record.uuid)))[field]

    @pytest.mark.asyncio
    async def test_unassign_is_for_the_brand_or_staff(self):
        remove = """mutation U($input: UnassignAmbassadorJobInput!) {
          unassignAmbassadorJob(input: $input) { success message } }"""
        for user, removed in (
            (self.client_b, False), (self.distributor_user, False),
            (self.client_a, True),
        ):
            result = await self._execute_mutation(
                remove, {"input": {"ambassadorJobId": str(self.job_application.id)}},
                self.endpoint_path, user=user,
            )
            data = result.data and result.data["unassignAmbassadorJob"]
            assert bool(data and data["success"]) is removed, user.email
            left = await models.AmbassadorJob.objects.filter(
                pk=self.job_application.pk
            ).aexists()
            assert left is not removed, user.email
