"""Walk-up draft-stuck reminder: one email, only for unsubmitted drafts.

A BA who clocked out (or whose shift day passed) with answers still in
`WalkupRecapDraft` gets one email linking the standing check-in. Filed
recaps, empty drafts, and drafts from a shift still in progress get
nothing, and the stamp stops a second send.
"""

from __future__ import annotations

import io
from datetime import datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from ambassadors.draft_reminders import send_walkup_draft_reminders
from ambassadors.models import WalkupRecapDraft
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import State, TimeZone
from utils.tests.mail_service import mail_service, no_answer

CRON_URL = "/internal/cron/walkup-draft-reminders"
VALID_SECRET = "test-cron-secret-value-only-for-tests"
NO_ANSWER = no_answer()
setattr(NO_ANSWER, "may_have_gone_out", True)


@pytest.mark.django_db(transaction=True)
class TestWalkupDraftReminders(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Reminder Tenant")
        self.tenant.checkin_code = "RM-TEST1"
        self.tenant.save(update_fields=["checkin_code"])
        self.actor = self.create_user(
            username="actor-reminder@test.com",
            email="actor-reminder@test.com",
            role=self.roles["spark_admin"],
        )
        ba_user = self.create_user(
            username="ba-reminder@test.com",
            email="ba-reminder@test.com",
            role=self.roles["ambassador"],
        )
        self.user = ba_user
        self.ba = self.create_ambassador(ba_user)
        etype = self.create_event_type("Retail Sampling", self.tenant)
        self.event = self.create_event(
            name="Reminder shift",
            tenant=self.tenant,
            address="1 Market St",
            event_type=etype,
            date=timezone.now() - timedelta(days=1),
        )
        self.sent: list[dict] = []

    def _send(self, **kwargs):
        self.sent.append(kwargs)

    def _draft(self, *, hours_ago=5, payload=None, scope="shift"):
        draft = WalkupRecapDraft.objects.create(
            event=self.event,
            ambassador=self.ba,
            scope=scope,
            payload=payload
            if payload is not None
            else {"v": 1, "values": {"notes": "Busy aisle"}},
        )
        WalkupRecapDraft.objects.filter(id=draft.id).update(
            updated_at=timezone.now() - timedelta(hours=hours_ago)
        )
        draft.refresh_from_db()
        return draft

    def _run(self, **kwargs):
        kwargs.setdefault("send_email", self._send)
        return send_walkup_draft_reminders(**kwargs)

    def test_a_dismissed_shift_gets_no_draft_reminder_until_restored(self):
        from ambassadors.models import AmbassadorEvent
        from recaps.dismissals import dismiss_missing_recaps, restore_missing_recaps

        roster = AmbassadorEvent.objects.create(
            ambassador=self.ba, event=self.event, tenant=self.tenant,
            is_approved=True, created_by=self.actor,
        )
        draft = self._draft()
        rows = dismiss_missing_recaps(
            user=self.actor, ambassador_event_uuids=[roster.uuid],
            reason="filed_elsewhere",
        )
        counts = self._run()
        assert counts["sent"] == 0 and counts["skipped_dismissed"] == 1
        assert self.sent == []
        draft.refresh_from_db()
        assert draft.reminder_sent_at is None

        restore_missing_recaps(user=self.actor, dismissal_uuids=[r.uuid for r in rows])
        counts = self._run()
        assert counts["sent"] == 1 and counts["skipped_dismissed"] == 0
        assert len(self.sent) == 1

    def test_clocked_out_or_past_shift_draft_gets_one_email_with_standing_link(self):
        draft = self._draft()
        counts = self._run()
        assert counts["sent"] == 1
        assert len(self.sent) == 1
        assert self.sent[0]["to_email"] == "ba-reminder@test.com"
        assert "https://client.igniteproductions.co/checkin/RM-TEST1" in self.sent[0]["body_html"]
        draft.refresh_from_db()
        assert draft.reminder_sent_at is not None

        counts = self._run()
        assert counts["sent"] == 0
        assert len(self.sent) == 1

    @pytest.mark.parametrize(
        "on, hour, sent",
        [(True, 20, 1), (True, 21, 0), (True, 2, 0), (True, 7, 0), (True, 8, 1), (False, 2, 1)],
    )
    def test_quiet_hours_hold_the_reminder(self, settings, on, hour, sent):
        """9 PM to 8 AM where the shift was; the next hourly run sends it."""
        settings.TEXT_QUIET_HOURS_ENABLED = on
        central = ZoneInfo("America/Chicago")
        self.event.timezone = TimeZone.objects.create(
            name="America/Chicago", code="", offset=-360
        )
        self.event.save(update_fields=["timezone"])
        draft = self._draft()
        now = datetime.combine(
            (timezone.now() + timedelta(days=1)).astimezone(central).date(), time(hour, 30), central
        )
        counts = self._run(now=now)
        assert (counts["sent"], counts["held"], len(self.sent)) == (sent, 1 - sent, sent)
        draft.refresh_from_db()
        assert (draft.reminder_sent_at is not None) == bool(sent)
        if on and not sent:
            morning = now.replace(hour=9) + timedelta(days=hour > 12)
            assert self._run(now=morning)["sent"] == 1

    def test_quiet_hours_go_by_the_state_of_a_walk_in_without_a_time_zone(self, settings):
        """8:30 PM in Chicago is 9:30 PM in New York."""
        settings.TEXT_QUIET_HOURS_ENABLED = True
        self.event.state = State.objects.create(
            name="New York", code="NY", created_by=self.actor
        )
        self.event.save(update_fields=["state"])
        self._draft()
        tomorrow = (timezone.now() + timedelta(days=1)).date()
        now = datetime.combine(tomorrow, time(20, 30), ZoneInfo("America/Chicago"))
        assert self._run(now=now)["held"] == 1

    def _tries(self, answer, runs):
        """How often the mail service was asked, and whether it stays stamped."""
        draft = self._draft()
        asked = 0
        for _ in range(runs):
            with patch("utils.mailer.Mailer.send_now", side_effect=[answer]) as send:
                self._run(send_email=None)
            asked += send.call_count
        draft.refresh_from_db()
        return asked, draft.reminder_sent_at is not None

    @pytest.mark.parametrize("took_it", [True, False])
    def test_a_reminder_without_an_answer_is_sent_again_and_arrives_once(self, took_it):
        self.user.email = "ba-reminder@shopper-test.co"
        self.user.save(update_fields=["email"])
        draft = self._draft()
        with mail_service() as mail:
            mail.down, mail.takes_it = True, took_it
            assert self._run(send_email=None)["failed"] == 1
            draft.refresh_from_db()
            assert draft.reminder_sent_at is None
            mail.down = False
            assert self._run(send_email=None)["sent"] == 1
            self._run(send_email=None)
            assert mail.to() == [self.user.email]
        draft.refresh_from_db()
        assert draft.reminder_sent_at is not None

    @pytest.mark.parametrize("answer", [False, ConnectionRefusedError(), NO_ANSWER])
    def test_a_refused_reminder_is_tried_three_times(self, answer, caplog):
        assert self._tries(answer, runs=2) == (2, False)
        assert not [r for r in caplog.records if r.levelname == "ERROR"]
        WalkupRecapDraft.objects.all().delete()
        self.sent = []
        assert self._tries(answer, runs=5) == (3, True)
        [told] = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert told.startswith("Gave up on the reminder")

    def test_recent_draft_inside_grace_is_not_reminded(self):
        self._draft(hours_ago=1)
        assert self._run()["sent"] == 0
        assert self.sent == []

    def test_empty_draft_is_not_reminded(self):
        self._draft(payload={"v": 1, "values": {}})
        counts = self._run()
        assert counts["sent"] == 0
        assert counts["skipped_empty"] == 1

    def test_filed_recap_is_not_reminded(self):
        from recaps.models import CustomRecap, CustomRecapTemplate

        etype = self.create_event_type("Retail Sampling 2", self.tenant)
        template = CustomRecapTemplate.objects.create(
            tenant=self.tenant, name="T", event_type=etype, created_by=self.actor
        )
        CustomRecap.objects.create(
            name="Filed",
            event=self.event,
            ambassador=self.ba,
            tenant=self.tenant,
            custom_recap_template=template,
            created_by=self.actor,
            updated_by=self.actor,
            submitted_at=timezone.now(),
        )
        draft = self._draft()
        counts = self._run()
        assert counts["sent"] == 0
        assert counts["skipped_filed"] == 1
        draft.refresh_from_db()
        assert draft.reminder_sent_at is None

    def test_web_checkin_stub_is_never_emailed_and_is_counted(self):
        """A web check-in BA is a phone-keyed stub whose email is a
        placeholder that cannot receive mail. Nothing is sent to it, the
        draft is not stamped as reminded, and the run says how many BAs it
        could not reach."""
        from ambassadors import checkin_web

        stub, _ = checkin_web.get_or_create_checkin_ambassador(
            first_name="Walk", last_name="Up", phone="305-555-0100", email=None
        )
        assert stub.user.email.endswith("@walkup.spark")
        draft = WalkupRecapDraft.objects.create(
            event=self.event,
            ambassador=stub,
            scope="shift",
            payload={"v": 1, "values": {"notes": "Busy aisle"}},
        )
        WalkupRecapDraft.objects.filter(id=draft.id).update(
            updated_at=timezone.now() - timedelta(hours=5)
        )

        counts = self._run()

        assert self.sent == []
        assert counts["sent"] == 0
        assert counts["skipped_no_email"] == 1
        assert counts["skipped_no_contact"] == 1
        draft.refresh_from_db()
        assert draft.reminder_sent_at is None

        out = io.StringIO()
        call_command("send_walkup_draft_reminders", "--dry-run", stdout=out)
        assert "(1 no reachable email)" in out.getvalue()

    def test_dry_run_sends_and_stamps_nothing(self):
        draft = self._draft()
        out = io.StringIO()
        call_command(
            "send_walkup_draft_reminders", "--dry-run", stdout=out
        )
        draft.refresh_from_db()
        assert draft.reminder_sent_at is None
        assert "sent 1" in out.getvalue()


@pytest.mark.django_db
class TestWalkupDraftRemindersCronView:
    @pytest.fixture(autouse=True)
    def setup(self):
        self.client = Client()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_valid_secret_fires_command(self, mock_call):
        resp = self.client.post(CRON_URL, HTTP_X_CRON_SECRET=VALID_SECRET)
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        args, _ = mock_call.call_args
        assert args[0] == "send_walkup_draft_reminders"

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    @patch("digest.cron_views.call_command")
    def test_bad_secret_returns_401(self, mock_call):
        resp = self.client.post(CRON_URL, HTTP_X_CRON_SECRET="nope")
        assert resp.status_code == 401
        mock_call.assert_not_called()
