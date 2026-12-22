"""Writes: lists every brand shares are staff's, and a brand's rows are its own."""

import pytest
from asgiref.sync import sync_to_async

from ambassadors.models import GroupType, Skill
from events.models import TimeZone
from jobs import models
from utils.tests.client_access_base import ClientAccessCase


@pytest.mark.django_db(transaction=True)
class TestBrandWrites(ClientAccessCase):
    async def _write(self, user, field, **values):
        """True when the write went through."""
        kind = field[0].upper() + field[1:].replace("Timezone", "TimeZone") + "Input"
        result = await self._execute_mutation(
            "mutation W($input: %s!) { %s(input: $input) { success message } }"
            % (kind, field),
            {"input": values}, self.endpoint_path, user=user,
        )
        return bool(result.data and result.data[field]["success"])

    @pytest.mark.asyncio
    async def test_shared_lists_are_staff_only(self):
        # updateGroupType asks even staff to belong to some brand.
        await sync_to_async(self.create_tenanted_user)(self.staff, self.brand_a)
        by = {"created_by": self.staff}
        zone = await TimeZone.objects.acreate(name="Zone", code="ZZ", offset=-6, **by)
        skill = await Skill.objects.acreate(name="Skill", **by)
        spare = await Skill.objects.acreate(name="Spare", **by)
        group = await GroupType.objects.acreate(name="Group", **by)
        town = self.event_1.retailer.location
        for field, row, extra in (
            ("updateTimezone", zone, {"code": "ZZ", "offset": 5}),
            ("updateSkill", skill, {}),
            ("updateGroupType", group, {}),
            ("updateLocation", town, {"code": "CHI", "zip": "60601"}),
            ("deleteSkill", spare, None),
        ):
            values = {"id": str(row.pk)}
            if extra is not None:
                values |= {"name": "Changed", **extra}
            for user in (*self.clients(), self.ba_user):
                assert not await self._write(user, field, **values), (field, user.email)
                old = await type(row).objects.aget(pk=row.pk)
                assert old.name == row.name, (field, user.email)
            assert await self._write(self.staff, field, **values), field

    @pytest.mark.asyncio
    async def test_files_and_reviews_belong_to_one_brand(self):
        by = {"created_by": self.staff}
        title = await models.JobTitle.objects.acreate(
            name="BA", tenant=self.brand_a, **by
        )
        job = await models.Job.objects.acreate(
            name="Demo", code="J1", address="1 St", event=self.event_1,
            job_title=title, tenant=self.brand_a, **by,
        )
        kind = await models.FileType.objects.acreate(name="PDF", **by)
        logo = await models.CompanyFile.objects.acreate(
            name="Logo", file_type=kind, **by
        )
        company = await models.Company.objects.acreate(
            name="Co", email="c@test.com", phone="1", tenant=self.brand_a, cover=logo,
            **by,
        )
        review = await models.CompanyReview.objects.acreate(
            company=company, ambassador=self.ba, global_score=1, review="Ok",
            min_pay_timing=1, max_pay_timing=2, pay_timing_range=1, **by,
        )
        score = await models.ReviewScore.objects.acreate(
            name="Pay", score=1, company_review=review, **by
        )
        file = await models.JobFile.objects.acreate(
            name="Brief", url="u", job=job, file_type=kind, **by
        )
        job_file = {
            "name": "Mine", "url": "u", "jobId": str(job.pk), "fileTypeId": str(kind.pk)
        }
        for field, values in (
            ("updateJobFile", {"id": str(file.pk), **job_file}),
            ("createJobFile", job_file),
            ("updateCompanyFile", {
                "id": str(logo.pk), "name": "Mine", "fileTypeId": str(kind.pk)}),
            ("updateReviewScore", {
                "id": str(score.pk), "name": "Mine", "score": 5,
                "companyReviewId": str(review.pk)}),
            ("createReviewScore", {
                "name": "Mine", "score": 5, "companyReviewId": str(review.pk)}),
        ):
            for user in (self.client_b, self.distributor_user):
                assert not await self._write(user, field, **values), (field, user.email)
            values["tenantId"] = str(self.brand_a.pk)
            for user in (self.client_a, self.staff):
                assert await self._write(user, field, **values), (field, user.email)
