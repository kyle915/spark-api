"""Per-person email preferences: opt-out, caller-only, role-tailored (clients
see only client-facing categories; Ignite staff keep internal ops categories
and can preview client categories), and account/shift mail is never filtered."""

from __future__ import annotations

import pytest
from asgiref.sync import sync_to_async

from config.schema_client import schema_clients
from tenants.models import NotificationPreference
from tenants.tests.base import BaseGraphQLTestCase
from utils.mailer import Envelope
from utils.notification_prefs import (
    CATEGORIES,
    CLIENT_CATEGORIES,
    STAFF_CATEGORIES,
    category_for_template,
    drop_muted_recipients,
)

SET_M = """
mutation Set($input: SetMyNotificationPreferenceInput!) {
  setMyNotificationPreference(input: $input) {
    success message category emailEnabled
  }
}
"""
GET_Q = """
query Mine($audience: String) {
  myNotificationPreferences(audience: $audience) {
    category label description emailEnabled
  }
}
"""
MENTION = "events.templates.emails.note_mention"
APPROVED_RECAP = "recaps.templates.emails.custom_recap_approved_notification"


@pytest.mark.django_db(transaction=True)
class TestNotificationPreferences(BaseGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.schema = schema_clients
        self.endpoint_path = "/api/v1/graphql/clients"
        self.tenant = self.create_tenant(name="Prefs Brand")

    def _user(self, email):
        user = self.create_user(
            username=email,
            email=email,
            role=self.roles["client"],
            password="password123",
        )
        self.create_tenanted_user(user=user, tenant=self.tenant)
        return user

    def _staff_user(self, email="ops@igniteproductions.co"):
        return self.create_user(
            username=email,
            email=email,
            role=self.roles["spark_admin"],
            password="password123",
        )

    def test_templates_map_to_one_category_each(self):
        seen = [t for c in CATEGORIES for t in c.templates]
        assert len(seen) == len(set(seen))
        assert category_for_template(MENTION) == "mentions"
        assert category_for_template(APPROVED_RECAP) == "approved_recaps"
        assert (
            category_for_template(
                "events.templates.emails.request_approved_requestor_v2"
            )
            == "request_updates"
        )
        assert (
            category_for_template("recaps.templates.emails.weekly_client_summary")
            == "digests"
        )

    def test_account_and_shift_mail_is_never_a_category(self):
        for template in (
            "tenants.templates.emails.email_verification",
            "tenants.templates.emails.password_reset",
            "tenants.templates.emails.magic_link",
            "tenants.templates.emails.client_invite",
            "events.templates.emails.event_confirmation",
            "jobs.templates.emails.ambassador_assigned_to_job_default",
            "",
            None,
        ):
            assert category_for_template(template) is None

    def test_no_row_means_the_email_still_goes(self):
        self._user("a@brand.com")
        env = Envelope(template=MENTION, to_emails=["a@brand.com"])
        drop_muted_recipients(env)
        assert env.to_emails == ["a@brand.com"]

    def test_muting_drops_only_that_person_and_category(self):
        a = self._user("a@brand.com")
        self._user("b@brand.com")
        NotificationPreference.objects.create(
            user=a, category="approved_recaps", email_enabled=False
        )
        env = Envelope(
            template=APPROVED_RECAP,
            to_emails=["A@Brand.com", "b@brand.com"],
            cc_emails=["outside@other.com"],
        )
        drop_muted_recipients(env)
        assert env.to_emails == ["b@brand.com"]
        assert env.cc_emails == ["outside@other.com"]

        other = Envelope(
            template="events.templates.emails.request_approved_notification",
            to_emails=["a@brand.com"],
        )
        drop_muted_recipients(other)
        assert other.to_emails == ["a@brand.com"]

        account = Envelope(
            template="tenants.templates.emails.password_reset",
            to_emails=["a@brand.com"],
        )
        drop_muted_recipients(account)
        assert account.to_emails == ["a@brand.com"]

    def test_muted_to_promotes_remaining_cc(self):
        a = self._user("a@brand.com")
        NotificationPreference.objects.create(
            user=a, category="mentions", email_enabled=False
        )
        env = Envelope(
            template=MENTION, to_emails=["a@brand.com"], cc_emails=["b@brand.com"]
        )
        drop_muted_recipients(env)
        assert env.to_emails == ["b@brand.com"]
        assert env.cc_emails == []

    def test_re_enabling_restores_delivery(self):
        a = self._user("a@brand.com")
        NotificationPreference.objects.create(
            user=a, category="mentions", email_enabled=True
        )
        env = Envelope(template=MENTION, to_emails=["a@brand.com"])
        drop_muted_recipients(env)
        assert env.to_emails == ["a@brand.com"]

    @pytest.mark.asyncio
    async def test_lookup_works_inside_an_event_loop(self):
        a = await sync_to_async(self._user)("a@brand.com")
        await sync_to_async(NotificationPreference.objects.create)(
            user=a, category="mentions", email_enabled=False
        )
        env = Envelope(template=MENTION, to_emails=["a@brand.com", "x@y.com"])
        drop_muted_recipients(env)
        assert env.to_emails == ["x@y.com"]

    @pytest.mark.asyncio
    async def test_client_only_sees_and_toggles_client_facing_categories(self):
        me = await sync_to_async(self._user)("me@brand.com")
        other = await sync_to_async(self._user)("other@brand.com")

        got = await self._execute_mutation(GET_Q, {}, self.endpoint_path, user=me)
        assert got.errors is None, got.errors
        items = got.data["myNotificationPreferences"]
        assert [i["category"] for i in items] == [c.key for c in CLIENT_CATEGORIES]
        assert [i["category"] for i in items] == [
            "request_updates",
            "approved_recaps",
            "low_stock_alerts",
            "digests",
        ]
        assert all(i["emailEnabled"] for i in items)
        # Client copy never leaks internal ambassador / daily retail roll-up terms.
        by_cat = {i["category"]: i for i in items}
        assert by_cat["approved_recaps"]["label"] == "Approved recaps"
        assert by_cat["digests"]["label"] == "Weekly digests and reports"
        assert "daily retail roll-up" not in by_cat["digests"]["description"].lower()
        assert "ambassador" not in " ".join(i["description"].lower() for i in items)

        # Even if a client explicitly passes audience="staff", server clamps to client.
        forced = await self._execute_mutation(
            GET_Q, {"audience": "staff"}, self.endpoint_path, user=me
        )
        assert [i["category"] for i in forced.data["myNotificationPreferences"]] == [
            "request_updates",
            "approved_recaps",
            "low_stock_alerts",
            "digests",
        ]

        # Client can mute client categories (including approved_recaps & digests).
        res = await self._execute_mutation(
            SET_M,
            {"input": {"category": "digests", "emailEnabled": False}},
            self.endpoint_path,
            user=me,
        )
        assert res.errors is None, res.errors
        assert res.data["setMyNotificationPreference"]["success"] is True
        assert res.data["setMyNotificationPreference"]["emailEnabled"] is False
        assert (
            res.data["setMyNotificationPreference"]["message"]
            == "Weekly digests and reports: emails off."
        )

        # Client cannot toggle internal staff-only categories.
        blocked = await self._execute_mutation(
            SET_M,
            {"input": {"category": "staffing", "emailEnabled": False}},
            self.endpoint_path,
            user=me,
        )
        assert blocked.errors is None, blocked.errors
        assert blocked.data["setMyNotificationPreference"]["success"] is False

        rows = await sync_to_async(
            lambda: list(
                NotificationPreference.objects.values_list(
                    "user__email", "category", "email_enabled"
                )
            )
        )()
        assert rows == [("me@brand.com", "digests", False)]

        mine = await self._execute_mutation(GET_Q, {}, self.endpoint_path, user=me)
        state = {
            i["category"]: i["emailEnabled"]
            for i in mine.data["myNotificationPreferences"]
        }
        assert state["digests"] is False and state["approved_recaps"] is True

        theirs = await self._execute_mutation(
            GET_Q, {}, self.endpoint_path, user=other
        )
        assert all(
            i["emailEnabled"] for i in theirs.data["myNotificationPreferences"]
        )

    @pytest.mark.asyncio
    async def test_staff_sees_internal_ops_categories_and_can_preview_client_view(self):
        staff = await sync_to_async(self._staff_user)("ops@igniteproductions.co")

        got = await self._execute_mutation(GET_Q, {}, self.endpoint_path, user=staff)
        assert got.errors is None, got.errors
        items = got.data["myNotificationPreferences"]
        assert [i["category"] for i in items] == [c.key for c in STAFF_CATEGORIES]
        assert [i["category"] for i in items] == [
            "request_updates",
            "low_stock_alerts",
            "recap_review",
            "digests",
            "mentions",
            "staffing",
        ]

        # Staff can toggle internal ops categories.
        res = await self._execute_mutation(
            SET_M,
            {"input": {"category": "staffing", "emailEnabled": False}},
            self.endpoint_path,
            user=staff,
        )
        assert res.errors is None, res.errors
        assert res.data["setMyNotificationPreference"]["success"] is True
        assert (
            res.data["setMyNotificationPreference"]["message"]
            == "Ambassador applications: emails off."
        )

        # When previewing Client view (audience="client"), staff see client options.
        preview = await self._execute_mutation(
            GET_Q, {"audience": "client"}, self.endpoint_path, user=staff
        )
        assert preview.errors is None, preview.errors
        assert [i["category"] for i in preview.data["myNotificationPreferences"]] == [
            "request_updates",
            "approved_recaps",
            "low_stock_alerts",
            "digests",
        ]

    @pytest.mark.asyncio
    async def test_unknown_category_is_rejected_without_a_row(self):
        me = await sync_to_async(self._user)("me@brand.com")
        res = await self._execute_mutation(
            SET_M,
            {"input": {"category": "password_reset", "emailEnabled": False}},
            self.endpoint_path,
            user=me,
        )
        assert res.errors is None, res.errors
        assert res.data["setMyNotificationPreference"]["success"] is False
        count = await sync_to_async(NotificationPreference.objects.count)()
        assert count == 0
