"""Files on jobs, companies and briefings that were saved as an address."""

from __future__ import annotations

from typing import Any

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from jobs import models
from jobs.tests.base import JobsGraphQLTestCase
from utils.tests.media_links import (
    STORE,
    old_link,
    opens_for_good,
    opens_now,
    turn_on,
)
from utils.uploaded_files import FILE_REFUSED, upload_name

KEY = "briefings/7/run-of-show.pdf"
EDGES = "{ edges { node { name url } } }"
FILES = f"""
query Files($job: ID!, $tenant: ID) {{
  companyFiles(first: 20) {EDGES}
  jobFiles(first: 20) {EDGES}
  jobRequirementFiles(first: 20) {EDGES}
  briefingTemplates(tenantId: $tenant) {{ attachments {{ name url }} }}
  jobBriefing(jobId: $job) {{ attachments {{ name url }} }}
}}
"""

SAVED = {
    "address": STORE + KEY,
    "old link": old_link,
    "upload": STORE + "uploads/abc.pdf",
    "website": "https://example.com/guide.pdf",
    "bare key": KEY,
    "resume": STORE + "ba/resume/cv.pdf",
    "recap": STORE + "recap_files/a.jpg",
    "other store": "https://storage.googleapis.com/other/briefings/a.pdf",
}


@pytest.mark.django_db(transaction=True)
class TestFileLinks(JobsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_spark import schema_spark

        turn_on(settings)
        self.schema = schema_spark
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="File Brand", slug="file-brand")
        self.staff = self.create_user(
            username="staff@files.test", email="staff@files.test",
            role=roles["spark_admin"], is_staff=True, is_superuser=True,
        )
        self.create_tenanted_user(user=self.staff, tenant=self.tenant)
        file_type = self.create_file_type("PDF")
        self.job = self.create_job(
            name="Gig", code="GIG-1", address="1 Main St", tenant=self.tenant,
            event=self.create_event(name="Event", tenant=self.tenant),
            job_title=self.create_job_title("BA", self.tenant),
        )
        requirement = self.create_job_requirement(
            "Outfit", self.job, self.create_job_requirement_type("Kit", self.tenant)
        )
        template = models.BriefingTemplate.objects.create(
            name="T", title="T", body="", tenant=self.tenant,
            created_by=self.staff, updated_by=self.staff,
        )
        self.job.briefing_template = template
        self.job.save()
        self.saved = {
            name: value(KEY) if callable(value) else value
            for name, value in SAVED.items()
        }
        for name, url in self.saved.items():
            file: dict[str, Any] = {
                "name": name, "url": url, "file_type": file_type,
                "created_by": self.staff,
            }
            models.CompanyFile.objects.create(**file)
            models.JobFile.objects.create(job=self.job, **file)
            if len(url) <= 255:
                models.JobRequirementFile.objects.create(
                    job_requirement=requirement, **file
                )
            file = {"name": name, "url": url, "content_type": "application/pdf"}
            models.BriefingTemplateAttachment.objects.create(template=template, **file)
            models.JobBriefingAttachment.objects.create(job=self.job, **file)

    @pytest.mark.asyncio
    async def test_every_file_list(self):
        result = await self._execute_mutation(
            FILES,
            {"job": to_base64("Job", self.job.id), "tenant": str(self.tenant.id)},
            "/api/v1/graphql/spark",
            user=self.staff,
        )
        assert not result.errors, result.errors
        data = result.data
        lists = [
            [edge["node"] for edge in data[name]["edges"]]
            for name in ("companyFiles", "jobFiles", "jobRequirementFiles")
        ] + [
            data["briefingTemplates"][0]["attachments"],
            data["jobBriefing"]["attachments"],
        ]
        for rows in lists:
            shown = {row["name"]: row["url"] for row in rows}
            assert len(shown) >= len(self.saved) - 1
            for name, url in shown.items():
                if name in ("address", "old link"):
                    assert opens_now(url) == KEY
                elif name == "upload":
                    assert opens_now(url) == "uploads/abc.pdf"
                else:
                    assert url == self.saved[name], name

    @pytest.mark.asyncio
    async def test_a_copied_briefing_gets_lasting_links(self):
        """Copies carry a link that does not run out."""
        result = await self._execute_mutation(
            """mutation Save($input: SaveJobBriefingAsTemplateInput!) {
              saveJobBriefingAsTemplate(input: $input) {
                success briefingTemplate { uuid }
              }
            }""",
            {"input": {"jobId": to_base64("Job", self.job.id), "name": "Copy"}},
            "/api/v1/graphql/spark",
            user=self.staff,
        )
        assert not result.errors, result.errors
        copies = await sync_to_async(
            lambda: dict(
                models.BriefingTemplateAttachment.objects.filter(
                    template__name="Copy"
                ).values_list("name", "url")
            )
        )()
        for name, key in (("address", KEY), ("old link", KEY), ("upload", "uploads/abc.pdf")):
            assert opens_for_good(copies.pop(name)) == key
        assert copies == {name: self.saved[name] for name in copies}
        assert len(copies) == len(self.saved) - 3



LISTS = f"""
query Files($job: ID!) {{
  companyFiles(first: 20) {EDGES}
  jobFiles(first: 20) {EDGES}
  jobRequirementFiles(first: 20) {EDGES}
  briefingTemplates {{ attachments {{ name url }} }}
  jobBriefing(jobId: $job) {{ attachments {{ name url }} }}
}}
"""
OTHER = "briefings/9/other-brand.pdf"


@pytest.mark.django_db(transaction=True)
class TestClientFileLinks(JobsGraphQLTestCase):
    """A client login puts only its own uploads on its jobs, and reads only its
    own brand's files."""

    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        turn_on(settings)
        self.schema = schema_clients
        roles = self.setup_default_roles()
        self.file_type = self.create_file_type("PDF")
        self.sides = {}
        for name in ("mine", "theirs"):
            tenant = self.create_tenant(name=name, slug=name)
            client = self.create_user(
                username=f"{name}@files.test", email=f"{name}@files.test",
                role=roles["client"],
            )
            self.create_tenanted_user(user=client, tenant=tenant)
            job = self.create_job(
                name=name, code=name, address="1 Main St", tenant=tenant,
                event=self.create_event(name=name, tenant=tenant),
                job_title=self.create_job_title("BA", tenant),
            )
            need = self.create_job_requirement(
                "Outfit", job, self.create_job_requirement_type("Kit", tenant)
            )
            self.sides[name] = (tenant, client, job, need)

    async def _run(self, query, variables, side="mine"):
        return await self._execute_mutation(
            query, variables, "/api/v1/graphql/clients", user=self.sides[side][1]
        )

    async def _save_everywhere(self, url):
        """What each action that takes a job file said about ``url``."""
        _, _, job, need = self.sides["mine"]
        kind = str(self.file_type.id)
        job_id = to_base64("Job", job.id)
        files = [{"name": "f", "url": url}]
        file = {"name": "f", "url": url, "fileTypeId": kind}
        told = []
        for name, value in (
            ("createCompanyFile", file),
            ("createJobFile", {**file, "jobId": str(job.id)}),
            ("createJobRequirementFile", {**file, "jobRequirementId": str(need.id)}),
            ("createBriefingTemplate", {"name": "t", "attachments": files}),
            ("setJobBriefing", {"jobId": job_id, "attachments": files}),
        ):
            result = await self._run(
                f"mutation Save($input: {name[0].upper()}{name[1:]}Input!) "
                f"{{ {name}(input: $input) {{ success message }} }}",
                {"input": value},
            )
            told.append(
                result.errors[0].message if result.errors
                else result.data[name]["success"] or result.data[name]["message"]
            )
        return told

    async def _lists(self):
        job_id = to_base64("Job", self.sides["mine"][2].id)
        result = await self._run(LISTS, {"job": job_id})
        assert not result.errors, result.errors
        data = result.data
        rows = [
            edge["node"]
            for name in ("companyFiles", "jobFiles", "jobRequirementFiles")
            for edge in data[name]["edges"]
        ]
        for briefing in (*data["briefingTemplates"], data["jobBriefing"]):
            rows += briefing["attachments"]
        return rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize("typed", ["address", "ended link"])
    async def test_a_typed_file_is_refused(self, typed):
        url = STORE + OTHER if typed == "address" else old_link(OTHER)
        assert await self._save_everywhere(url) == [FILE_REFUSED] * 5
        assert await self._lists() == []

    @pytest.mark.asyncio
    async def test_a_file_typed_before_the_check_gets_no_link(self):
        tenant, client, job, need = self.sides["mine"]
        url = old_link(OTHER)
        short = STORE + OTHER

        def _rows():
            by = {"created_by": client, "updated_by": client}
            file = {"name": "f", "file_type": self.file_type, **by}
            cover = models.CompanyFile.objects.create(url=url, **file)
            self.create_company("Co", "co@files.test", "1", tenant, cover=cover)
            models.JobFile.objects.create(url=url, job=job, **file)
            models.JobRequirementFile.objects.create(
                url=short, job_requirement=need, **file
            )
            template = models.BriefingTemplate.objects.create(
                name="t", tenant=tenant, **by
            )
            models.BriefingTemplateAttachment.objects.create(
                template=template, name="f", url=url
            )
            job.briefing_template = template
            job.save()
            job.briefing_attachments.create(name="f", url=url)

        await sync_to_async(_rows)()
        rows = await self._lists()
        assert [row["url"] for row in rows] == [url, url, short, url, url]

    @pytest.mark.asyncio
    async def test_own_upload_opens_and_stays_with_the_brand(self):
        client = self.sides["mine"][1]
        key = upload_name(client.id, "uploads", ".pdf")
        assert await self._save_everywhere(STORE + key) == [True] * 5
        rows = await self._lists()
        # A company file is listed once a company of the brand uses it.
        assert [opens_now(row["url"]) for row in rows] == [key] * 4

        other = await self._run(
            f"{{ companyFiles(first: 5) {EDGES} jobFiles(first: 5) {EDGES} "
            f"jobRequirementFiles(first: 5) {EDGES} }}", {}, side="theirs",
        )
        assert not other.errors, other.errors
        assert all(found["edges"] == [] for found in other.data.values())
        uuid = await sync_to_async(lambda: str(models.JobFile.objects.get().uuid))()
        one = "query One($uuid: ID!) { jobFile(uuid: $uuid) { url } }"
        mine = await self._run(one, {"uuid": uuid})
        assert opens_now(mine.data["jobFile"]["url"]) == key
        theirs = await self._run(one, {"uuid": uuid}, side="theirs")
        assert theirs.data["jobFile"] is None

    @pytest.mark.asyncio
    async def test_a_company_takes_only_its_own_brands_files(self):
        """A file that no company uses yet belongs to the person who saved it."""
        files = {}
        for side in ("mine", "theirs"):
            key = upload_name(self.sides[side][1].id, "uploads", ".pdf")
            file = {"name": "f", "url": STORE + key, "fileTypeId": str(self.file_type.id)}
            saved = await self._run(
                "mutation F($input: CreateCompanyFileInput!) "
                "{ createCompanyFile(input: $input) { success companyFile { id } } }",
                {"input": file}, side,
            )
            files[side] = key, saved.data["createCompanyFile"]["companyFile"]["id"]

        async def save(name, side, **values):
            fields = {"name": "Co", "email": "co@files.test", "phone": "1", **values}
            fields["tenantId"] = str(self.sides[side][0].id)
            result = await self._run(
                f"mutation Co($input: {name[0].upper()}{name[1:]}Input!) "
                f"{{ {name}(input: $input) {{ success message "
                "company { id cover { url } profileImage { url } } } }",
                {"input": fields}, side,
            )
            assert not result.errors, result.errors
            return result.data[name]

        key, file_id = files["mine"]
        for column in ("coverId", "profileImageId"):
            refused = await save("createCompany", "theirs", **{column: file_id})
            assert (refused["success"], refused["company"]) == (False, None)
        both = {"coverId": file_id, "profileImageId": file_id}
        company = (await save("createCompany", "mine", **both))["company"]
        assert opens_now(company["cover"]["url"]) == key
        assert opens_now(company["profileImage"]["url"]) == key

        assert (await save("updateCompany", "mine", id=company["id"], **both))["success"]
        for side, other in (("theirs", file_id), ("mine", files["theirs"][1])):
            assert not (await save("createCompany", side, coverId=other))["success"]
