"""A free self-started workspace mails its reports to so many addresses a day."""

from unittest.mock import patch

import pytest

from pilot.envelopes import (
    ExecutiveSnapshotMailer,
    RegionalShelfAlertMailer,
    SavedViewDigestMailer,
)
from pilot.models import (
    ExecutiveSnapshotConfig,
    RegionalAlertSubscription,
    SavedReportView,
    WorkspaceProfile,
)
from pilot.saved_views import send_due_saved_view_digests
from utils.tests.client_access_base import ClientAccessCase

SEND_VIEW = """mutation S($id: String!, $to: String) {
  done: sendSavedReportViewNow(viewUuid: $id, testEmail: $to) {
    ok status recipients error } }"""
SEND_SNAPSHOT = """mutation S($to: String) {
  done: sendExecutiveSnapshotNow(testEmail: $to) { ok status recipients error } }"""
SEND_ALERT = """mutation S($id: String!) {
  done: sendTestRegionalAlert(subscriptionUuid: $id) { ok sentCount error } }"""


@pytest.mark.django_db(transaction=True)
class TestReportMailLimit(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _workspace(self, _brands, settings):
        settings.ABUSE_FREE_WORKSPACE_MAIL_PER_DAY = 5
        self.sent = []
        self.profile = self._mode(self.brand_a, "self_serve", "free")
        self.view = self._view(self.brand_a, "one@shop.test, two@shop.test")
        self.alert = RegionalAlertSubscription.objects.create(
            tenant=self.brand_a, name="Shelf", recipient_emails="one@shop.test",
        )

        def keep(mailer):
            self.sent.extend(mailer.recipients)
            return True

        with patch.object(SavedViewDigestMailer, "send_now", keep), patch.object(
            ExecutiveSnapshotMailer, "send_now", keep
        ), patch.object(RegionalShelfAlertMailer, "send_now", keep), patch(
            "pilot.executive_snapshot.render_executive_snapshot_pdf", return_value=b"%PDF"
        ):
            yield

    @staticmethod
    def _mode(brand, mode, plan):
        profile, _made = WorkspaceProfile.objects.update_or_create(
            tenant=brand, defaults={"mode": mode, "plan_tier": plan}
        )
        return profile

    @staticmethod
    def _view(brand, to, **fields):
        return SavedReportView.objects.create(
            tenant=brand, name="My stores", recipient_emails=to, **fields
        )

    async def _send_view(self, to=None, user=None):
        data = await self.ask(
            user or self.client_a, SEND_VIEW, id=str(self.view.uuid), to=to
        )
        return data["done"]

    @pytest.mark.asyncio
    async def test_every_address_counts(self):
        assert (await self._send_view())["ok"] is True
        assert (await self._send_view("a@shop.test, b@shop.test, c@shop.test"))["ok"]
        refused = await self._send_view("d@shop.test")
        assert (refused["ok"], refused["status"]) == (False, "skipped_limit")
        assert "5 addresses a day" in refused["error"]
        assert len(self.sent) == 5
        await self.view.arefresh_from_db()
        assert self.view.last_send_status == "failed"
        assert "5 addresses a day" in self.view.last_send_error

    @pytest.mark.asyncio
    async def test_the_reports_share_one_count(self):
        assert (await self._send_view("a@shop.test, b@shop.test, c@shop.test"))["ok"]
        for _again in range(2):
            snapshot = (
                await self.ask(self.client_a, SEND_SNAPSHOT, to="d@shop.test")
            )["done"]
            assert snapshot["ok"] is True, snapshot
        for query, args in (
            (SEND_SNAPSHOT, {"to": "e@shop.test"}),
            (SEND_ALERT, {"id": str(self.alert.uuid)}),
        ):
            refused = (await self.ask(self.client_a, query, **args))["done"]
            assert refused["ok"] is False
            assert "5 addresses a day" in refused["error"]
        assert len(self.sent) == 5
        # A test send never writes on the monthly schedule.
        config = await ExecutiveSnapshotConfig.objects.aget(tenant=self.brand_a)
        assert config.last_send_status == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("mode", "plan"),
        [("managed", "managed_sow"), ("pilot", "pilot_pro"), ("self_serve", "pro")],
    )
    async def test_other_workspaces_have_no_such_count(self, mode, plan):
        self.profile.mode, self.profile.plan_tier = mode, plan
        await self.profile.asave()
        for _again in range(4):
            assert (await self._send_view())["ok"] is True
        assert len(self.sent) == 8

    def test_scheduled_reports_of_other_brands_still_go(self):
        self._mode(self.brand_b, "managed", "managed_sow")
        SavedReportView.objects.filter(pk=self.view.pk).update(schedule_enabled=True)
        for _again in range(2):
            self._view(self.brand_a, "x@shop.test, y@shop.test", schedule_enabled=True)
        self._view(self.brand_b, "team@bee.test", schedule_enabled=True)
        summary = send_due_saved_view_digests(force=True)
        assert (summary["checked"], summary["sent"], summary["skipped"]) == (4, 3, 1)
        assert len(self.sent) == 5
        assert "team@bee.test" in self.sent

    def test_a_second_workspace_shares_the_count(self):
        from pilot.report_mail import over_daily_limit

        self._mode(self.brand_b, "self_serve", "free")
        for brand in (self.brand_a, self.brand_b):
            brand.created_by = self.client_a
            brand.save(update_fields=["created_by"])
        assert over_daily_limit(self.brand_a, ["a@shop.test"] * 5) == ""
        assert over_daily_limit(self.brand_b, ["a@shop.test"]) != ""

    def test_the_stock_limit_fits_a_weekly_report(self, settings):
        from utils.abuse.policy import limits

        del settings.ABUSE_FREE_WORKSPACE_MAIL_PER_DAY
        assert limits().free_workspace_mail_per_day >= 50
