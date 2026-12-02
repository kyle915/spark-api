"""Tests for bounded psycopg[pool] settings and AdminClientDirectoryQueries."""

from __future__ import annotations

import datetime
import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from config.schema_client import schema_clients
from tenants.tests.base import BaseGraphQLTestCase

DIRECTORY_Q = """
query Directory {
  adminClientDirectory {
    totalBrands
    totalStakeholders
    multiBrandCount
    awaitingSignInCount
    brandCounts {
      tenantId
      stakeholderCount
      awaitingSignInCount
      activeCount
    }
    stakeholders {
      userUuid
      email
      firstName
      lastName
      passwordSet
      lastLogin
      brands {
        tenantId
        tenantName
        workspaceRole
      }
    }
  }
}
"""


def test_psycopg_pool_module_available_and_bounded_settings():
    import copy
    import psycopg_pool
    from django.conf import settings
    from django.db.backends.postgresql.base import DatabaseWrapper

    assert hasattr(psycopg_pool, "ConnectionPool")
    assert settings.DATABASES["default"]["CONN_HEALTH_CHECKS"] is True

    pooled_cfg = copy.deepcopy(settings.DATABASES["default"])
    pooled_cfg["CONN_MAX_AGE"] = 0
    pooled_cfg.setdefault("OPTIONS", {})["pool"] = {
        "min_size": 1,
        "max_size": 4,
        "max_lifetime": 300,
        "max_idle": 60,
        "timeout": 10.0,
    }
    wrapper = DatabaseWrapper(pooled_cfg, alias="_test_pool_check")
    try:
        pool = wrapper.pool
        assert pool is not None
        assert pool.min_size == 1
        assert pool.max_size == 4
    finally:
        wrapper.close_pool()


@pytest.mark.django_db(transaction=True)
class TestAdminClientDirectory(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.brand_a = self.create_tenant(name="American Ice")
        self.brand_b = self.create_tenant(name="FAMUS Energy")
        self.brand_c = self.create_tenant(name="Wook Water")

    def _seed_roster(self):
        admin = self.create_user(
            username="kyle@igniteproductions.co",
            email="kyle@igniteproductions.co",
            role=self.roles["spark_admin"],
            password="password123",
        )
        self.create_tenanted_user(user=admin, tenant=self.brand_a)

        # Invited client awaiting sign-in (unusable password, no last_login).
        invited = self.create_user(
            username="andy@americanice.com",
            email="andy@americanice.com",
            first_name="Andy",
            last_name="Dunham",
            role=self.roles["client"],
            password="password123",
        )
        invited.set_unusable_password()
        invited.last_login = None
        invited.save(update_fields=["password", "last_login"])
        self.create_tenanted_user(user=invited, tenant=self.brand_a)

        # Active multi-brand client across FAMUS Energy + Wook Water.
        multi = self.create_user(
            username="lee@livfamus.com",
            email="lee@livfamus.com",
            first_name="Lee",
            last_name="Killingsworth",
            role=self.roles["client"],
            password="password123",
        )
        multi.last_login = timezone.now() - datetime.timedelta(hours=2)
        multi.save(update_fields=["last_login"])
        self.create_tenanted_user(user=multi, tenant=self.brand_b)
        self.create_tenanted_user(user=multi, tenant=self.brand_c)

        # Ambassador on Brand A must NOT appear in client stakeholder directory.
        ba = self.create_user(
            username="ba@example.com",
            email="ba@example.com",
            role=self.roles["ambassador"],
            password="password123",
        )
        self.create_tenanted_user(user=ba, tenant=self.brand_a)
        return admin, invited, multi

    @pytest.mark.asyncio
    async def test_client_cannot_query_admin_client_directory(self):
        _admin, invited, _multi = await sync_to_async(self._seed_roster)()
        denied = await self._execute_mutation(
            DIRECTORY_Q, {}, self.endpoint_path, user=invited
        )
        assert denied.errors is not None
        assert "permission" in denied.errors[0].message.lower()

    @pytest.mark.asyncio
    async def test_spark_admin_gets_cross_brand_stakeholder_directory(self):
        admin, _invited, _multi = await sync_to_async(self._seed_roster)()
        res = await self._execute_mutation(
            DIRECTORY_Q, {}, self.endpoint_path, user=admin
        )
        assert res.errors is None, res.errors
        d = res.data["adminClientDirectory"]
        assert d["totalStakeholders"] == 2
        assert d["multiBrandCount"] == 1
        assert d["awaitingSignInCount"] == 1

        by_email = {s["email"]: s for s in d["stakeholders"]}
        assert set(by_email.keys()) == {
            "lee@livfamus.com",
            "andy@americanice.com",
        }
        assert [b["tenantName"] for b in by_email["lee@livfamus.com"]["brands"]] == [
            "FAMUS Energy",
            "Wook Water",
        ]
        assert by_email["andy@americanice.com"]["passwordSet"] is False
        assert by_email["andy@americanice.com"]["lastLogin"] is None

        counts_by_tid = {
            c["tenantId"]: c for c in d["brandCounts"]
        }
        assert counts_by_tid[str(self.brand_a.id)]["stakeholderCount"] == 1
        assert counts_by_tid[str(self.brand_a.id)]["awaitingSignInCount"] == 1
        assert counts_by_tid[str(self.brand_b.id)]["stakeholderCount"] == 1
        assert counts_by_tid[str(self.brand_b.id)]["activeCount"] == 1
