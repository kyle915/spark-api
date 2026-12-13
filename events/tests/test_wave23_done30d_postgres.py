"""Wave 23 PostgreSQL integration tests: walk-up/today done_30d and tenant(id=<uuid>)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from events import models as em
from events.admin_payloads import compute_sidebar_request_counts, scoped_requests
from events.tests.base import EventsGraphQLTestCase
from recaps import models as rm
from tenants.models import Role, Tenant, TenantedUser, User

TENANT_BY_ID_Q = """
query($id: ID!) {
  tenant(id: $id) {
    id
    uuid
    name
    checkinCode
  }
}
"""


class TestWave23Done30dAndTenantUuid(EventsGraphQLTestCase):
    def setUp(self):
        super().setUp()
        self.sys = User.objects.create_user(
            username="w23_sys",
            email="w23_sys@igniteproductions.co",
            password="x",
        )
        self.tenant = Tenant.objects.create(
            name="Wave 23 Walkup Brand",
            slug="wave23-walkup-brand",
            checkin_code="W23WALK",
            created_by=self.sys,
            updated_by=self.sys,
        )
        self.other_tenant = Tenant.objects.create(
            name="Wave 23 Other Brand",
            slug="wave23-other-brand",
            created_by=self.sys,
            updated_by=self.sys,
        )
        self.admin_role, _ = Role.objects.get_or_create(
            slug="spark-admin", defaults={"name": "Spark Admin"}
        )
        self.admin = User.objects.create_user(
            username="w23_admin",
            email="w23_admin@igniteproductions.co",
            password="x",
            role=self.admin_role,
            is_staff=True,
        )
        TenantedUser.objects.create(
            user=self.admin, tenant=self.tenant, is_active=True
        )
        self.rt = em.RequestType.objects.create(
            name="Demo",
            tenant=self.tenant,
            created_by=self.sys,
            updated_by=self.sys,
        )
        self.approved = em.Status.objects.create(
            name="Approved",
            slug="approved",
            tenant=self.tenant,
            created_by=self.sys,
            updated_by=self.sys,
        )
        self.tpl = rm.CustomRecapTemplate.objects.create(
            name="Walkup Recap Template",
            tenant=self.tenant,
            created_by=self.sys,
            updated_by=self.sys,
        )

    def test_done_30d_counts_walkups_and_today_and_excludes_archived_or_deleted(self):
        now = timezone.now()
        yesterday = now - timedelta(days=1)

        walkup_ev = self.create_event(
            name="Walk-up Today Shift",
            tenant=self.tenant,
            request=None,
            date=now,
            address="100 Walkup Way",
        )
        rm.CustomRecap.objects.create(
            name="Walkup Today Custom Recap",
            tenant=self.tenant,
            event=walkup_ev,
            custom_recap_template=self.tpl,
            submitted_at=now,
            created_by=self.sys,
            updated_by=self.sys,
        )

        walkup_legacy_ev = self.create_event(
            name="Walk-up Legacy Shift",
            tenant=self.tenant,
            request=None,
            date=yesterday,
            address="200 Walkup Way",
        )
        rm.Recap.objects.create(
            name="Walkup Legacy Recap",
            event=walkup_legacy_ev,
            products_sold=12,
            created_by=self.sys,
            updated_by=self.sys,
        )

        archived_ev = self.create_event(
            name="Archived Shift",
            tenant=self.tenant,
            request=None,
            date=yesterday,
            address="300 Archive Rd",
        )
        rm.CustomRecap.objects.create(
            name="Archived Custom Recap",
            tenant=self.tenant,
            event=archived_ev,
            custom_recap_template=self.tpl,
            submitted_at=yesterday,
            archived_at=now,
            created_by=self.sys,
            updated_by=self.sys,
        )

        deleted_req = em.Request.objects.create(
            name="Deleted Request",
            address="400 Deleted Ln",
            request_type=self.rt,
            tenant=self.tenant,
            created_by=self.sys,
            status=self.approved,
            date=yesterday,
            deleted_at=now,
        )
        deleted_ev = self.create_event(
            name="Deleted Request Shift",
            tenant=self.tenant,
            request=deleted_req,
            date=yesterday,
            address="400 Deleted Ln",
        )
        rm.Recap.objects.create(
            name="Deleted Request Recap",
            event=deleted_ev,
            products_sold=5,
            created_by=self.sys,
            updated_by=self.sys,
        )

        other_ev = self.create_event(
            name="Other Brand Walkup",
            tenant=self.other_tenant,
            request=None,
            date=now,
            address="500 Other Ave",
        )
        rm.Recap.objects.create(
            name="Other Brand Recap",
            event=other_ev,
            products_sold=9,
            created_by=self.sys,
            updated_by=self.sys,
        )

        counts = compute_sidebar_request_counts(
            scoped_requests(self.tenant.id), now=now, tenant_id=self.tenant.id
        )
        assert counts.done_30d == 2

        unscoped = compute_sidebar_request_counts(
            scoped_requests(None), now=now, tenant_id=None
        )
        assert unscoped.done_30d == 3

    @pytest.mark.asyncio
    async def test_tenant_query_accepts_uuid_in_id_argument(self):
        res_uuid = await self._execute_mutation(
            TENANT_BY_ID_Q,
            {"id": str(self.tenant.uuid)},
            user=self.admin,
        )
        assert res_uuid.errors is None, res_uuid.errors
        assert res_uuid.data["tenant"]["name"] == "Wave 23 Walkup Brand"
        assert res_uuid.data["tenant"]["checkinCode"] == "W23WALK"

        res_pk = await self._execute_mutation(
            TENANT_BY_ID_Q,
            {"id": str(self.tenant.id)},
            user=self.admin,
        )
        assert res_pk.errors is None, res_pk.errors
        assert res_pk.data["tenant"]["uuid"] == str(self.tenant.uuid)
