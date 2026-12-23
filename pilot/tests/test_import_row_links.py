"""Files named in an agency's import rows, as the brand reviews them."""

from __future__ import annotations

import json

import pytest

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from pilot.models import ProviderImportJob, ProviderImportRow, WorkspaceMembership
from pilot.permissions import resolve_workspace_access
from pilot.workspaces import create_or_update_provider, upsert_workspace_membership
from utils.tests.media_links import STORE, old_link, opens_now, turn_on

QUEUE = "{ providerImportWorkspace { reviewQueue { rawRowJson } } }"


@pytest.mark.django_db(transaction=True)
class TestImportRowLinks(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, settings):
        from config.schema_client import schema_clients

        turn_on(settings)
        self.schema = schema_clients
        roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Row Brand", slug="row-brand")
        staff = self.create_user(
            username="staff@rows.test", email="staff@rows.test",
            role=roles["spark_admin"], is_staff=True, is_superuser=True,
        )
        self.member = self.create_user(
            username="member@rows.test", email="member@rows.test", role=roles["client"]
        )
        self.create_tenanted_user(self.member, self.tenant)
        access = resolve_workspace_access(staff, tenant=self.tenant)
        upsert_workspace_membership(
            access,
            target_user=self.member,
            workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        )
        provider = create_or_update_provider(access, name="Agency")
        own = f"provider-submissions/tenant-{self.tenant.id}/CODE/photos/a.jpg"
        other = f"provider-submissions/tenant-{self.tenant.id}9/CODE/photos/a.jpg"
        self.own = own
        self.row = {
            "Store": "FreshMart #1",
            "Photo": STORE + own,
            "Receipt": old_link(own),
            "Website": "https://agency.example/a.jpg",
            "Other brand": STORE + other,
            "Recap": STORE + "recap_files/a.jpg",
            "Typed key": own,
            "Count": 3,
        }
        ProviderImportRow.objects.create(
            job=ProviderImportJob.objects.create(
                tenant=self.tenant, provider=provider, filename="a.csv"
            ),
            tenant=self.tenant, provider=provider, row_number=1,
            status=ProviderImportRow.STATUS_NEEDS_REVIEW, raw_row=self.row,
        )

    @pytest.mark.asyncio
    async def test_only_this_brands_agency_files_open(self):
        result = await self._execute_mutation(
            QUEUE, {}, "/api/v1/graphql/clients", user=self.member
        )
        assert not result.errors, result.errors
        (row,) = result.data["providerImportWorkspace"]["reviewQueue"]
        shown = json.loads(row["rawRowJson"])
        assert set(shown) == set(self.row)
        for name in ("Photo", "Receipt"):
            assert opens_now(shown.pop(name)) == self.own
        assert shown == {name: self.row[name] for name in shown}
