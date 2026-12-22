"""Staff save a brand's rate card; estimates and invoices read it."""
from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from billing.rate_cards import save_rate_card
from config.schema_client import schema_clients
from pilot.models import ProviderAgreement, WorkspaceAuditLog

SAVE = """mutation($t: ID!, $fee: String!, $h: String, $x: String, $a: String, $b: [String!]) {
  saveIgniteRateCard(tenantId: $t, demoFee: $fee, includedHours: $h, extraHourRate: $x,
    adminFeePercent: $a, adminFeeBases: $b) {
    ok error rateCard { demoFee includedHours extraHourRate mileageRate adminFeePercent adminFeeBases } } }"""
READ = "query($t: ID!) { igniteRateCard(tenantId: $t) { demoFee } }"
BLANK = {
    "included_hours": None, "extra_hour_rate": None, "mileage_rate": None,
    "admin_fee_percent": None, "admin_fee_bases": None,
}


@pytest.mark.django_db(transaction=True)
class TestRateCards(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.sys = self.get_system_user()
        self.tenant = self.create_tenant(name="Rate Brand")

    async def _run(self, role, query, **variables):
        email = f"rate_{role}@t.com"
        user = await sync_to_async(self.create_user)(
            username=email, email=email, role=self.roles[role]
        )
        await sync_to_async(self.create_tenanted_user)(user=user, tenant=self.tenant)
        return await self._execute_query_authenticated(
            query=query, user=user, endpoint_path=self.endpoint_path,
            variables={"t": str(self.tenant.id), **variables},
        )

    @pytest.mark.asyncio
    async def test_staff_save_keeps_blanks_blank(self):
        res = await self._run("spark_admin", SAVE, fee="$1,250.50")
        out = res.data["saveIgniteRateCard"]
        assert out["ok"] is True, out
        card = out["rateCard"]
        assert card["demoFee"] == "1250.50"
        assert card["extraHourRate"] is None and card["mileageRate"] is None
        assert float(card["adminFeePercent"]) == 0 and card["adminFeeBases"] == []

    @pytest.mark.asyncio
    async def test_brand_users_can_neither_read_nor_save(self):
        res = await self._run("client", SAVE, fee="1")
        assert res.errors and not await sync_to_async(ProviderAgreement.objects.exists)()

    @pytest.mark.asyncio
    async def test_brand_users_cannot_read(self):
        await sync_to_async(save_rate_card)(self.tenant.id, self.sys, demo_fee="10", **BLANK)
        res = await self._run("client", READ)
        assert res.errors and not (res.data or {}).get("igniteRateCard")

    def test_second_save_updates_the_same_card_and_is_logged(self):
        first = save_rate_card(self.tenant.id, self.sys, demo_fee="10", **BLANK)
        second = save_rate_card(self.tenant.id, self.sys, demo_fee="12", **BLANK)
        assert first.pk == second.pk and ProviderAgreement.objects.count() == 1
        log = WorkspaceAuditLog.objects.order_by("-id").first()
        assert log is not None
        assert log.metadata["before"]["contracted_demo_fee"] == "10.00"
        assert log.metadata["after"]["contracted_demo_fee"] == "12.00"

    @pytest.mark.parametrize("fee, extra", [
        ("", {}), ("abc", {}), ("-5", {}), ("nan", {}), ("9999999", {}),
        ("10", {"extra_hour_rate": "45"}),
        ("10", {"admin_fee_percent": "10"}),
    ])
    def test_bad_input_saves_nothing(self, fee, extra):
        with pytest.raises(ValueError):
            save_rate_card(self.tenant.id, self.sys, demo_fee=fee, **{**BLANK, **extra})
        assert not ProviderAgreement.objects.exists()
