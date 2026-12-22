"""What Spark sends about a brand, and who gets it when some of the brand's
logins belong to one distributor."""

from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from asgiref.sync import sync_to_async
from strawberry.relay import to_base64

from ambassadors.models import PushNotification
from events import models as em
from pilot.models import WorkspaceMembership, WorkspaceProfile
from tenants.models import ClientReportSubscription, Tenant
from utils.tests.client_access_base import ClientAccessCase

BELL = """query { myNotifications { title } myUnreadNotificationCount }"""
SUBSCRIBE = """mutation S($input: SetMyReportSubscriptionInput!) {
  setMyReportSubscription(input: $input) { success subscribed message } }"""


def stand_in(**fields) -> Any:
    return SimpleNamespace(**fields)


@pytest.mark.django_db(transaction=True)
class TestDistributorMail(ClientAccessCase):
    @pytest.fixture(autouse=True)
    def _people(self, _brands):
        # A distributor login on brand A, a full login on brand B.
        self.mixed = self._login("mixed", "client", self.brand_a)
        self.create_tenanted_user(self.mixed, self.brand_b)
        # Ignite staff are never held to a distributor.
        self.ops = self._login("ops", "client", self.brand_a, is_staff=True)
        # A login of the distributor that runs the second demo.
        self.dist_2 = self._login("dist_2", "client", self.brand_a)
        for user, distributor in (
            (self.mixed, self.distributor_1),
            (self.ops, self.distributor_1),
            (self.dist_2, self.event_2.distributor),
        ):
            em.UserDistributor.objects.create(
                name="Rep", distributor=distributor, user=user, created_by=self.staff
            )
        self.held = {self.distributor_user, self.dist_2, self.mixed}

    def _seat(self, role, *users, tenant=None):
        for user in users:
            WorkspaceMembership.objects.create(
                tenant=tenant or self.brand_a, user=user, workspace_role=role,
                status=WorkspaceMembership.STATUS_ACTIVE,
            )

    def _event(self, event):
        return em.Event.objects.select_related("request", "tenant").get(pk=event.pk)

    def check(self, got, *people):
        """``got`` (emails or user ids) is exactly these people, among ours."""
        ours = [
            self.client_a, self.client_b, self.distributor_user, self.dist_2,
            self.mixed, self.ops,
        ]
        got = {str(item).lower() for item in got}
        assert {
            u.email for u in ours if u.email.lower() in got or str(u.pk) in got
        } == {u.email for u in people}

    # one event or recap

    def test_an_approved_recap_goes_to_the_brand_and_its_own_distributor(self):
        from recaps.mutation_parts.notify import _collect_recap_approved_recipients

        def sent(event):
            recap = stand_in(event=self._event(event), tenant=event.tenant)
            return [email for email, _ in _collect_recap_approved_recipients(recap)[0]]

        self.check(
            sent(self.event_1),
            self.client_a, self.ops, self.distributor_user, self.mixed,
        )
        self.check(sent(self.event_2), self.client_a, self.ops, self.dist_2)
        self.check(sent(self.event_b), self.client_b, self.mixed)

        # The distributor can sit on the request instead of on the event.
        em.Event.objects.filter(pk=self.event_1.pk).update(distributor=None)
        self.check(
            sent(self.event_1),
            self.client_a, self.ops, self.distributor_user, self.mixed,
        )

        # Whoever asked for the demo gets its recap, unless it is not theirs.
        em.Request.objects.filter(pk=self.request_2.pk).update(
            created_by=self.distributor_user
        )
        self.check(sent(self.event_2), self.client_a, self.ops, self.dist_2)

        # An address staff typed into the brand's own list stays.
        Tenant.objects.filter(pk=self.brand_a.pk).update(
            recap_recipient_emails=self.distributor_user.email
        )
        self.check(
            sent(self.event_2),
            self.client_a, self.ops, self.dist_2, self.distributor_user,
        )

    def test_a_new_application_goes_to_the_events_own_distributor(self):
        from ambassadors.envelopes import NotifyApplicationToClientMailer

        self.check(
            NotifyApplicationToClientMailer(self.application).envelope().to_emails,
            self.client_a, self.ops, self.distributor_user, self.mixed,
        )
        other = self._book(self.other_ba, self.event_2, approved=False)
        self.check(
            NotifyApplicationToClientMailer(other).envelope().to_emails,
            self.client_a, self.ops, self.dist_2,
        )

    @pytest.mark.asyncio
    async def test_a_booked_ambassador_is_told_to_the_events_own_distributor(self):
        from jobs import mutations

        with mock.patch.object(
            mutations, "AmbassadorJobApprovedNotificationMailer"
        ) as mailer:
            await mutations._notify_approval_to_rmm_or_clients(
                stand_in(
                    tenant_id=self.brand_a.pk,
                    job=stand_in(
                        event=await em.Event.objects.select_related(
                            "rmm_asigned"
                        ).aget(pk=self.event_2.pk)
                    ),
                )
            )
        self.check(
            [call.kwargs["to_emails"][0] for call in mailer.call_args_list],
            self.client_a, self.ops, self.dist_2,
        )

    def _group(self, location):
        group = em.NotificationGroup.objects.create(
            name="Chicago", created_by=self.staff
        )
        em.NotificationGroupLocation.objects.create(
            notification_group=group, location=location,
            state=em.State.objects.create(
                name="Illinois", code="IL", created_by=self.staff
            ),
            created_by=self.staff,
        )
        for user in (
            self.client_a, self.distributor_user, self.dist_2, self.mixed, self.ops
        ):
            em.NotificationGroupUser.objects.create(
                notification_group=group, user=user, created_by=self.staff
            )

    @pytest.mark.asyncio
    async def test_area_groups_follow_the_events_distributor(self):
        from events import mutations

        event: Any = await em.Event.objects.select_related(
            "tenant", "request__tenant", "retailer__location"
        ).aget(pk=self.event_2.pk)
        location = event.retailer.location
        await sync_to_async(self._group)(location)
        for name, notify, row in (
            (
                "EventApprovedNotificationMailer",
                mutations._notify_notification_group_users_for_event, event,
            ),
            (
                "RequestorRequestApprovedMailer",
                mutations._notify_notification_group_users_for_request, event.request,
            ),
            (
                "RequestCreatedNotificationMailer",
                mutations._notify_notification_group_users_for_request_created,
                event.request,
            ),
        ):
            with mock.patch.object(mutations, name) as mailer:
                await notify(row, location)
            self.check(
                [
                    email
                    for call in mailer.call_args_list
                    for email in call.kwargs["to_emails"]
                ],
                self.client_a, self.ops, self.dist_2,
            )

    def test_calendars_follow_the_events_distributor(self):
        from events.jobs.google_calendar_jobs import EventGoogleCalendarJob

        self._group(self._event(self.event_2).retailer.location)
        job = EventGoogleCalendarJob(self.event_2.pk)
        with mock.patch.object(job, "send_to_user") as send:
            job.send_to_clients()
        self.check(
            [call.args[0].pk for call in send.call_args_list],
            self.client_a, self.ops, self.dist_2,
        )

    # the whole brand

    def test_whole_brand_emails_leave_distributor_logins_out(self):
        from billing.email_service import resolve_invoice_recipient_emails
        from digest.services import admin_recipients_for_tenant
        from recaps.weekly_digest import client_digest_recipients
        from recaps.weekly_summary import _suggested_recipients_for_tenants
        from tenants.models import monthly_report_subscriber_emails

        for user, brand in (
            (self.client_a, self.brand_a), (self.distributor_user, self.brand_a),
            (self.mixed, self.brand_a), (self.mixed, self.brand_b),
        ):
            ClientReportSubscription.objects.create(user=user, tenant=brand)
        a, b = self.brand_a, self.brand_b
        self.check(client_digest_recipients(a), self.client_a, self.ops)
        self.check(client_digest_recipients(b), self.client_b, self.mixed)
        self.check(monthly_report_subscriber_emails(a), self.client_a)
        self.check(monthly_report_subscriber_emails(b), self.mixed)
        self.check(resolve_invoice_recipient_emails(a), self.client_a, self.ops)
        self.check(resolve_invoice_recipient_emails(b), self.client_b, self.mixed)
        suggested = _suggested_recipients_for_tenants([a, b])
        self.check(suggested[a.pk], self.client_a, self.ops)
        self.check(suggested[b.pk], self.client_b, self.mixed)

        # A distributor login whose role is called "admin".
        self.roles["client"].name = "Admin"
        self.roles["client"].save()
        self.check(admin_recipients_for_tenant(a), self.client_a, self.ops)
        self.check(admin_recipients_for_tenant(b), self.client_b, self.mixed)

        Tenant.objects.filter(pk=a.pk).update(
            recap_recipient_emails=self.distributor_user.email
        )
        a.refresh_from_db()
        self.check(
            client_digest_recipients(a),
            self.client_a, self.ops, self.distributor_user,
        )

    def test_workspace_seats_follow_the_same_rule(self):
        from billing.email_service import resolve_invoice_recipient_emails
        from inventory.service import _send_low_stock_alert
        from pilot.buyer_digest import buyer_digest_recipients
        from pilot.pos_inbound_email import _brand_admin_user_ids
        from tenants.faq_proposals import _brand_owner_user_ids

        a, b = self.brand_a, self.brand_b
        config = stand_in(
            tenant_id=a.pk, created_by_id=self.distributor_user.pk
        )
        # No seats yet: the brand's own logins stand in.
        self.check(_brand_owner_user_ids(a.pk), self.client_a, self.ops)
        self.check(_brand_admin_user_ids(config), self.client_a, self.ops)

        self._seat(WorkspaceMembership.ROLE_BRAND_ADMIN, self.client_a, *self.held)
        self._seat(WorkspaceMembership.ROLE_BRAND_ADMIN, self.mixed, tenant=b)
        profile, _ = WorkspaceProfile.objects.get_or_create(tenant=a)
        self.check(buyer_digest_recipients(profile), self.client_a)
        self.check(resolve_invoice_recipient_emails(a), self.client_a)
        self.check(resolve_invoice_recipient_emails(b), self.mixed)
        self.check(_brand_owner_user_ids(a.pk), self.client_a)
        self.check(_brand_owner_user_ids(b.pk), self.mixed)
        self.check(_brand_admin_user_ids(config), self.client_a)

        with mock.patch("utils.mailer.Mailer.send", autospec=True) as send:
            _send_low_stock_alert(
                stand_in(
                    pk=1, id=1, tenant=a, tenant_id=a.pk, market="Chicago",
                    sku_label="Can", quantity_on_hand=1, unit_type="case",
                    low_stock_threshold=5, storage_address="",
                    last_low_stock_alert_at=None,
                )
            )
        self.check(send.call_args.args[0].envelope().to_emails, self.client_a)

    def test_in_app_notices_about_the_brand_leave_distributor_logins_out(self):
        from brand_insights.pitch_decks import (
            _notify_pitch_deck_opened,
            record_public_buyer_inquiry,
        )
        from staffing.schema import _notify_brand_staffing_request_updated
        from tenants.brand_kit import _notify_brand_kit_proposal_submitted
        import uuid

        def told(kind):
            ids = list(
                PushNotification.objects.filter(kind=kind).values_list(
                    "user_id", flat=True
                )
            )
            PushNotification.objects.all().delete()
            return ids

        a = self.brand_a
        deck = stand_in(
            pk=987654, tenant_id=a.pk, created_by_id=self.distributor_user.pk,
            buyer_name="", retailer_filter="", title="Pack", uuid=uuid.uuid4(),
        )
        _notify_pitch_deck_opened(deck, new_view_count=1)
        self.check(told("buyer_deck_opened"), self.client_a, self.ops)

        record_public_buyer_inquiry(
            tenant=a, source_kind="program", token="t", deck=None,
            name="Bo", email="bo@shop.com", company="Shop", stores_count="3",
            note="", intent="",
        )
        self.check(told("buyer_inquiry"), self.client_a, self.ops)

        row = stand_in(
            tenant=a, tenant_id=a.pk, uuid=uuid.uuid4(), status="accepted",
            title="Crew", ops_notes="", requested_by_id=self.distributor_user.pk,
        )
        with mock.patch("staffing.schema._send_staffing_email_fail_open") as send:
            _notify_brand_staffing_request_updated(row)
        self.check(told("staffing_request_update"), self.client_a, self.ops)
        self.check(send.call_args.kwargs["recipients"], self.client_a, self.ops)

        self._seat(WorkspaceMembership.ROLE_BRAND_ADMIN, self.client_a, *self.held)
        _notify_brand_kit_proposal_submitted(
            stand_in(
                id=1, uuid=uuid.uuid4(), status="PENDING", summary_note="",
                proposed_talking_points="x", proposed_shopper_faqs=None,
                clear_target_msrp=False, proposed_target_msrp=None,
                proposed_prep_links=None,
            ),
            a, self.staff,
        )
        self.check(told("brand_kit_proposal"), self.client_a, self.ops)

    @pytest.mark.asyncio
    async def test_a_chat_message_is_not_pushed_to_a_distributor_login(self):
        from chats.models import ChatThread
        from chats.push import notify_chat_recipient

        thread = await ChatThread.objects.acreate(
            tenant=self.brand_a, ambassador=self.ba, created_by=self.staff
        )
        with mock.patch("ambassadors.push.send_push_to_user") as push:
            await notify_chat_recipient(
                thread_id=thread.pk, msg_uuid="m", body="Hi", sender_is_ambassador=True
            )
        self.check([c.args[0] for c in push.call_args_list], self.client_a, self.ops)
        # The bell reads the brand of a notice from its data.
        assert push.call_args.kwargs["data"]["tenantId"] == str(self.brand_a.pk)

    # the bell

    @pytest.mark.asyncio
    async def test_the_bell_holds_nothing_about_the_rest_of_the_brand(self):
        def _notices(user):
            for title, kind, data in (
                ("deck", "buyer_deck_opened", {"deckUuid": "x"}),
                ("A", "recap_deck_ready", {"tenantId": str(self.brand_a.pk)}),
                ("B", "recap_deck_ready", {"tenantId": str(self.brand_b.pk)}),
                ("faq B", "brand_kit_faq_draft", {"tenant_id": self.brand_b.pk}),
                ("note", "announcement", None),
            ):
                PushNotification.objects.create(
                    user=user, title=title, body="", kind=kind, data=data
                )

        full = {"deck", "A", "B", "faq B", "note"}
        for user, titles in (
            (self.client_a, full),
            (self.ops, full),
            (self.staff, full),
            (self.mixed, {"B", "faq B", "note"}),
            (self.distributor_user, {"note"}),
        ):
            await sync_to_async(_notices)(user)
            data = await self.ask(user, BELL)
            assert {n["title"] for n in data["myNotifications"]} == titles, user.email
            assert data["myUnreadNotificationCount"] == len(titles), user.email

    # the monthly report switch

    @pytest.mark.asyncio
    async def test_a_distributor_login_can_only_turn_the_monthly_report_off(self):
        async def turn(user, brand, on):
            data = await self.ask(
                user, SUBSCRIBE,
                input={"tenantId": to_base64("TenantType", brand.pk), "subscribed": on},
            )
            return data["setMyReportSubscription"]["success"]

        rows = ClientReportSubscription.objects
        a = self.brand_a
        assert await turn(self.client_a, a, True) is True
        assert await turn(self.ops, a, True) is True
        assert await turn(self.distributor_user, a, True) is False
        assert not await rows.filter(user=self.distributor_user).aexists()

        await rows.acreate(user=self.distributor_user, tenant=a)
        assert await turn(self.distributor_user, a, False) is True
        assert not await rows.filter(
            user=self.distributor_user, monthly_report=True
        ).aexists()
        assert await turn(self.distributor_user, a, True) is False
        assert not await rows.filter(
            user=self.distributor_user, monthly_report=True
        ).aexists()
