"""The no-show watchdog (one staff email) and the backup alert (by hand)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as _tz
from unittest.mock import patch

import pytest
from django.test import Client, override_settings

from ambassadors.checkin_web import get_or_create_checkin_ambassador
from ambassadors.models import AmbassadorEvent, Attendance, Source
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from events.models import Request, TimeZone
from recaps.tenant_ba_leaderboard import tenant_ba_leaderboard
from staffing import late_shifts
from staffing.cascade import (
    _send_sms_fail_open,
    evaluate_noshow_cascades,
    trigger_noshow_cascade_for_event,
)
from staffing.matching import _checkin_reliability_by_ambassador
from staffing.models import NoShowCascadeAlert
from tenants.models import Tenant
from utils.tests.db_drop import end_this_connection
from utils.tests.mail_service import mail_service

STAFF_LIST = [
    "events@igniteproductions.co",
    " Events@IgniteProductions.co ",
    "ops@mail.igniteproductions.co",
    "someone@a-client.example",
    "someone@notigniteproductions.co",
]


@pytest.mark.django_db(transaction=True)
class TestNoShowCascade(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Cascade Brand")
        self.now = datetime.now(_tz.utc)
        self.event = self.create_event(
            name="Sprouts Cascade Demo",
            tenant=self.tenant,
            date=self.now - timedelta(minutes=20),
            start_time=self.now - timedelta(minutes=20),
            end_time=self.now + timedelta(hours=3),
        )
        ba_user = self.create_user(
            username="cascade-ba",
            email="cascade-ba@example.com",
            role=self.roles["ambassador"],
        )
        self.ba = self.create_ambassador(user=ba_user, phone="5555550100")
        self.create_tenanted_user(ba_user, self.tenant)
        self.ae = AmbassadorEvent.objects.create(
            ambassador=self.ba,
            event=self.event,
            tenant=self.tenant,
            is_approved=True,
            created_by=self.system_user,
            updated_by=self.system_user,
        )

    def test_trigger_is_idempotent(self):
        with patch("staffing.cascade.compute_smart_ba_matches", return_value=[]):
            first, created1, _ = trigger_noshow_cascade_for_event(
                event=self.event,
                ambassador_event=self.ae,
                trigger_reason=NoShowCascadeAlert.REASON_MISSING_CHECKIN_15M,
                now=self.now,
            )
            second, created2, msg = trigger_noshow_cascade_for_event(
                event=self.event,
                ambassador_event=self.ae,
                trigger_reason=NoShowCascadeAlert.REASON_MISSING_CHECKIN_15M,
                now=self.now,
            )
        assert created1 is True
        assert first is not None
        assert created2 is False
        assert second.id == first.id
        assert "already" in msg.lower()
        assert NoShowCascadeAlert.objects.filter(event=self.event).count() == 1

    def test_dry_run_and_fail_open_audit(self):
        fake_match = {
            "ba_id": "Ambassador:1",
            "ba_uuid": "00000000-0000-0000-0000-000000000099",
            "ba_numeric_id": 999999,
            "name": "Backup BA",
            "score": 88,
            "reasons": ["12.0 units/hr", "97% reliable"],
            "summary_reason": "12.0 units/hr · 97% reliable",
            "email": "backup@example.com",
            "phone": "5555550199",
        }
        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[fake_match]),
            patch("staffing.cascade._email_configured", return_value=False),
            patch("staffing.cascade.sms_configured", return_value=False),
        ):
            alert, created, message = trigger_noshow_cascade_for_event(
                event=self.event,
                ambassador_event=self.ae,
                trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
                dry_run=True,
                now=self.now,
            )
        assert alert is None
        assert created is False
        assert "Dry run" in message
        assert NoShowCascadeAlert.objects.count() == 0

        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[fake_match]),
            patch("staffing.cascade._email_configured", return_value=False),
            patch("staffing.cascade.sms_configured", return_value=False),
            patch(
                "staffing.cascade._ops_alert_emails",
                return_value=["ops@igniteproductions.co"],
            ),
        ):
            alert, created, _ = trigger_noshow_cascade_for_event(
                event=self.event,
                ambassador_event=self.ae,
                trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
                dry_run=False,
                now=self.now,
            )
        assert created is True
        assert alert is not None
        assert alert.status == NoShowCascadeAlert.STATUS_DISPATCHED
        statuses = {entry["status"] for entry in alert.delivery_audit}
        assert "skipped_not_configured" in statuses

    def test_sms_respects_opt_out_without_sending(self):
        self.ba.sms_opt_out = True
        self.ba.save(update_fields=["sms_opt_out"])
        fake_match = {
            "ba_id": f"Ambassador:{self.ba.id}",
            "ba_uuid": str(self.ba.uuid),
            "ba_numeric_id": int(self.ba.id),
            "name": "Opted Out BA",
            "score": 90,
            "reasons": ["Brand certified"],
            "summary_reason": "Brand certified",
            "email": "",
            "phone": "5555550100",
        }
        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[fake_match]),
            patch("staffing.cascade.sms_configured", return_value=True),
            patch("staffing.cascade.send_quo_sms") as send_sms,
            patch("staffing.cascade._ops_alert_emails", return_value=[]),
            patch("staffing.cascade._email_configured", return_value=False),
        ):
            alert, created, _ = trigger_noshow_cascade_for_event(
                event=self.event,
                ambassador_event=self.ae,
                trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
                now=self.now,
            )
        assert created is True
        assert alert is not None
        assert send_sms.call_count == 0
        assert any(
            e["channel"] == "sms" and e["status"] == "skipped_opt_out"
            for e in alert.delivery_audit
        )

    # ---------- The scheduled check: one email, to staff only ----------

    def _check(self, send=None, dry_run=False, every_brand=False):
        """Run the scheduled check. Returns its answer and the emails it sent.

        ``send`` is what the mail service does: raise, or answer.
        """
        mails = []

        def send_now(mailer):
            mails.append(mailer.envelope())
            if isinstance(send, BaseException):
                raise send
            return send() if send else True

        with (
            override_settings(
                CHECKIN_HOURS_NOTIFY_EMAILS=STAFF_LIST,
                ADMIN_FRONTEND_URL="https://admin.example.test",
            ),
            patch("utils.mailer.Mailer.send_now", autospec=True, side_effect=send_now),
            patch("utils.send_once.timezone.now", return_value=self.now),
            patch("staffing.cascade.compute_smart_ba_matches") as backups,
            patch("staffing.cascade.send_quo_sms") as text,
            patch("pilot.webhooks.dispatch_webhook_event") as client_system,
        ):
            summary = evaluate_noshow_cascades(
                now=self.now,
                tenant_id=None if every_brand else self.tenant.id,
                dry_run=dry_run,
            )
        assert not (backups.called or text.called or client_system.called)
        return summary, mails

    def _book(self, first_name, **fields):
        user = self.create_user(
            username=f"{first_name}-ba",
            email=f"{first_name}-ba@example.com",
            role=self.roles["ambassador"],
            first_name=first_name,
            last_name="Sample",
        )
        fields = {"ambassador": self.create_ambassador(user=user), **fields}
        return self._book_again(**fields)

    def _book_again(self, **fields):
        return AmbassadorEvent.objects.create(
            **{
                "ambassador": self.ba,
                "event": self.event,
                "tenant": self.tenant,
                "is_approved": True,
                "created_by": self.system_user,
                **fields,
            }
        )

    def _another_event(self, tenant=None, start_time=None):
        return self.create_event(
            name="Sprouts on Main",
            tenant=tenant or self.tenant,
            date=self.now,
            start_time=start_time,
        )

    def _check_in(self, person, event=None, at=None, source=None):
        Attendance.objects.create(
            ambassador=person,
            source=source and Source.objects.get_or_create(name=source)[0],
            event=event or self.event,
            clock_time=at or self.now,
            coordinates=[],
            created_by=self.system_user,
        )

    def _on_the_web(self, typed):
        person, _ = get_or_create_checkin_ambassador(
            first_name="Casey", last_name="B", phone=typed, email=None
        )
        assert person.id != self.ba.id
        return person

    def test_a_late_ambassador_means_one_email_to_staff_and_nothing_else(self):
        user = self.ba.user
        user.first_name, user.last_name = "Casey", "Sample"
        user.save()
        start = datetime(2026, 12, 9, 20, 0, tzinfo=_tz.utc)
        self.now = start + timedelta(minutes=80)
        self.event.start_time, self.event.end_time = start, start + timedelta(hours=3)
        self.event.name = "12/09/2026 - Sprouts <Main> · Retail"
        self.event.address = "1 Sample Street"
        self.event.timezone = TimeZone.objects.create(name="Pacific", code="PST", offset=-480)
        self.event.save()

        summary, [mail] = self._check()

        assert mail.to_emails == ["events@igniteproductions.co", "ops@mail.igniteproductions.co"]
        assert not mail.cc_emails
        assert mail.subject == "[Spark] Late: Cascade Brand, Sprouts <Main>, 12:00 PM"
        for text in (
            "Casey Sample has not checked in.",
            "The shift started 1 hour 20 minutes ago.",
            "Brand: Cascade Brand",
            "Store: Sprouts &lt;Main&gt;",
            "Address: 1 Sample Street",
            "When: Wed, Dec 9, 12:00 PM to 3:00 PM (store time)",
            "Call or text the ambassador.",
            f"https://admin.example.test/live-board?t={self.tenant.uuid}",
            f"https://admin.example.test/event/view/{self.event.uuid}?t={self.tenant.uuid}",
        ):
            assert text in mail.html
        assert "5555550100" not in mail.html and "@" not in mail.html
        assert (summary["triggered"], summary["messages_sent"], summary["not_sent"]) == (1, 1, 0)
        # Nothing for the live board: an open alert there hides "Backup alert".
        assert not NoShowCascadeAlert.objects.exists()

    def test_the_same_shift_is_not_emailed_again(self):
        assert len(self._check()[1]) == 1
        self.now += timedelta(minutes=10)
        summary, mails = self._check()
        assert mails == []
        assert (summary["flagged"], summary["already_alerted"]) == (1, 1)

    def _not_confirmed(self):
        """Before the shift: asked to confirm, and no answer."""
        self.event.start_time = self.now + timedelta(minutes=90)
        self.event.save()
        self.ae.confirmation_requested_at = self.now - timedelta(hours=20)
        self.ae.save()

    def test_not_confirmed_and_then_not_there_is_still_one_email(self):
        self._not_confirmed()
        _, [mail] = self._check()
        assert mail.subject.startswith("[Spark] Not confirmed: ")
        assert "has not confirmed the shift." in mail.html
        assert "The shift starts in 1 hour 30 minutes." in mail.html

        self.now += timedelta(minutes=110)
        summary, mails = self._check()

        assert (summary["checked_missing_checkin"], mails) == (1, [])

    def test_confirmed_after_that_email_and_then_not_there_is_news(self):
        self._not_confirmed()
        assert len(self._check()[1]) == 1
        self.ae.confirmed_at = self.now + timedelta(minutes=30)
        self.ae.save()

        self.now += timedelta(minutes=110)
        _, [mail] = self._check()
        assert "has not checked in." in mail.html
        assert self._check()[1] == []

    def test_confirming_late_is_not_news(self):
        assert len(self._check()[1]) == 1
        self.ae.confirmed_at = self.now
        self.ae.save()
        assert self._check()[1] == []

    def test_a_shift_moved_to_another_day_is_a_new_shift(self):
        assert len(self._check()[1]) == 1
        self.now += timedelta(days=7)
        self.event.start_time += timedelta(days=7)
        self.event.end_time += timedelta(days=7)
        self.event.save()
        assert len(self._check()[1]) == 1

    def test_everybody_late_on_one_shift_is_in_one_email(self):
        self._book("Jordan")
        self._book_again()  # the same person, booked twice
        self._book("Robin", is_approved=False)
        summary, [mail] = self._check()
        assert mail.html.count("has not checked in.") == 2
        assert "Jordan Sample has" in mail.html and "Robin" not in mail.html
        assert (summary["triggered"], summary["messages_sent"]) == (2, 1)

    @pytest.mark.parametrize("why", ["cancelled", "declined", "deleted", "old brand", "over"])
    def test_a_shift_that_is_not_on_is_left_alone(self, why):
        if why == "cancelled":
            self.event.status = self.create_event_status("Suspended", self.tenant)
        elif why == "old brand":
            Tenant.objects.filter(pk=self.tenant.pk).update(name="[ARCHIVED] Cascade")
        elif why == "over":
            self.event.end_time = self.now - timedelta(minutes=1)
        else:
            self.event.request = Request.objects.create(
                name="Demo",
                tenant=self.tenant,
                date=self.now,
                address="1 Sample Street",
                created_by=self.system_user,
                request_type=self.create_request_type("Retail", self.tenant),
                status=self.create_request_status("Declined", self.tenant)
                if why == "declined"
                else None,
                deleted_at=self.now if why == "deleted" else None,
            )
        self.event.save()
        assert self._check()[1] == []

    @pytest.mark.parametrize(
        ("typed", "here"), [("(555) 555-0100", True), ("555 555 0177", False)]
    )
    def test_a_web_check_in_counts_for_the_person_booked(self, typed, here):
        self._check_in(self._on_the_web(typed))

        summary, mails = self._check()

        assert summary["checked_missing_checkin"] == 1
        assert len(mails) == (0 if here else 1)

    @pytest.mark.parametrize(
        ("minutes_ago", "case", "here"),
        [
            (10, "", True),
            (75, "", True),  # 55 minutes before the start
            (120, "", False),  # some other visit
            (10, "another shift of theirs", False),
            (10, "leaving", False),
        ],
    )
    def test_a_web_check_in_on_an_event_of_its_own_counts_too(self, minutes_ago, case, here):
        """The standing link opens a new event when the store does not match."""
        event = self._another_event()
        self._book_again(
            event=event, source="admin" if case == "another shift of theirs" else "walkup"
        )
        self._check_in(
            self._on_the_web("(555) 555-0100"), event, self.now - timedelta(minutes=minutes_ago)
        )
        if case == "leaving":
            Attendance.objects.update(source=Source.objects.create(name="clock_out"))
        assert len(self._check()[1]) == (0 if here else 1)

    def test_a_check_in_for_one_brand_does_not_count_for_another(self):
        brand = self.create_tenant(name="Other Brand")
        late_too = self._another_event(tenant=brand, start_time=self.event.start_time)
        self._book("Jordan", event=late_too, tenant=brand)
        self._check_in(self.ba, self._another_event(tenant=brand))
        assert len(self._check(every_brand=True)[1]) == 2

    def test_a_shift_somebody_asked_backups_for_is_not_emailed_as_well(self):
        NoShowCascadeAlert.objects.create(
            tenant=self.tenant,
            event=self.event,
            ambassador_event=self.ae,
            trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
            status=NoShowCascadeAlert.STATUS_DISMISSED,
        )
        summary, mails = self._check()
        assert (summary["already_alerted"], mails) == (1, [])

    def test_staff_can_still_call_in_backups_after_the_email(self):
        assert len(self._check()[1]) == 1
        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[]) as backups,
            patch("staffing.cascade._ops_alert_emails", return_value=[]),
        ):
            alert, created, _ = trigger_noshow_cascade_for_event(event=self.event, now=self.now)
        assert created and backups.called
        assert alert.status == NoShowCascadeAlert.STATUS_DISPATCHED

    def test_a_dry_run_only_counts(self):
        summary, mails = self._check(dry_run=True)
        assert (summary["would_trigger"], summary["already_alerted"], mails) == (1, 0, [])
        self._check()
        summary, _ = self._check(dry_run=True)
        assert (summary["would_trigger"], summary["already_alerted"]) == (0, 1)

    def test_somebody_who_never_came_counts_as_a_missed_shift(self):
        """Backups are ranked on this. It used to be read from the alert rows."""
        assert _checkin_reliability_by_ambassador([self.ba], self.now)[self.ba.id][0] == 85.0
        self._check()
        assert _checkin_reliability_by_ambassador([self.ba], self.now)[self.ba.id][0] == 0.0

    def test_staff_can_ask_again_after_dismissing(self):
        NoShowCascadeAlert.objects.create(
            tenant=self.tenant,
            event=self.event,
            ambassador_event=self.ae,
            trigger_reason=NoShowCascadeAlert.REASON_MANUAL,
            status=NoShowCascadeAlert.STATUS_DISMISSED,
        )
        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[]),
            patch("staffing.cascade._ops_alert_emails", return_value=[]),
        ):
            _, created, _ = trigger_noshow_cascade_for_event(
                event=self.event, ambassador_event=self.ae, now=self.now
            )
        assert created is True

    def test_an_email_that_was_refused_is_sent_again(self):
        summary, mails = self._check(send=OSError("could not connect"))
        assert (summary["triggered"], summary["not_sent"], len(mails)) == (0, 1, 1)
        assert self._later(10) == 1
        assert self._later(10) == 0

    def _later(self, minutes, **kwargs):
        """The check this much later; how many emails it handed over."""
        self.now += timedelta(minutes=minutes)
        return len(self._check(**kwargs)[1])

    @pytest.mark.parametrize("took_it", [True, False])
    def test_an_email_without_an_answer_is_sent_again_and_arrives_once(self, took_it):
        with (
            override_settings(CHECKIN_HOURS_NOTIFY_EMAILS=STAFF_LIST[:1]),
            mail_service() as mail,
        ):
            for minutes, down in ((0, True), (10, False), (20, False)):
                mail.down, mail.takes_it = down, took_it
                now = self.now + timedelta(minutes=minutes)
                with patch("utils.send_once.timezone.now", return_value=now):
                    evaluate_noshow_cascades(now=now, tenant_id=self.tenant.id)
            assert mail.to() == STAFF_LIST[:1]

    def _two_tries(self, between=None):
        """The first gets no answer, though the mail service took it. What staff
        have after the second, ten minutes later."""
        with (
            override_settings(CHECKIN_HOURS_NOTIFY_EMAILS=STAFF_LIST[:1]),
            mail_service() as mail,
        ):
            mail.down = mail.takes_it = True
            evaluate_noshow_cascades(now=self.now, tenant_id=self.tenant.id)
            mail.down = False
            if between:
                between()
            later = self.now + timedelta(minutes=10)
            with patch("utils.send_once.timezone.now", return_value=later):
                evaluate_noshow_cascades(now=later, tenant_id=self.tenant.id)
        return [m["html"] for m in mail.inbox]

    def test_the_second_try_says_the_same_so_nobody_has_to_check(self, caplog):
        [html] = self._two_tries()
        assert "The shift started 20 minutes ago." in html
        assert not [r for r in caplog.records if r.levelname == "ERROR"]

    def test_staff_hear_about_a_store_corrected_between_two_tries(self):
        def correct():
            self.event.address = "22 Corrected Street"
            self.event.save()

        first, second = self._two_tries(correct)
        assert "22 Corrected Street" not in first
        assert "22 Corrected Street" in second

    @pytest.mark.parametrize("unsure", [False, True])
    def test_the_tries_are_spread_over_two_hours(self, unsure, caplog):
        """A half-hour outage must not use them up."""
        error = OSError("no")
        setattr(error, "may_have_gone_out", unsure)
        errors = []
        tried = []
        for minute in range(0, 170, 10):
            if self._later(10 if minute else 0, send=error):
                tried.append(minute)
            errors.append(
                len([r for r in caplog.records if "Staff were not told" in r.getMessage()])
            )
        assert tried == [0, 10, 30, 60, 120]
        assert errors == [0] * 12 + [1] * 5

    def test_the_tries_stop_when_the_person_checks_in(self):
        assert len(self._check(send=OSError("could not connect"))[1]) == 1
        self._check_in(self._on_the_web("(555) 555-0100"))
        assert [self._later(minutes) for minutes in (10, 20, 30)] == [0, 0, 0]

    def test_one_refused_email_does_not_stop_the_next_shift(self):
        self._book("Jordan", event=self._another_event(start_time=self.now - timedelta(hours=1)))
        summary, mails = self._check(send=OSError("could not connect"))
        assert (len(mails), summary["not_sent"]) == (2, 2)

    def test_staff_can_always_try_a_refused_alert_again(self):
        with (
            patch("staffing.cascade.compute_smart_ba_matches", return_value=[]),
            patch("staffing.cascade._ops_alert_emails", return_value=["ops@example.com"]),
            patch("utils.mailer.Mailer.send_now", return_value=False) as mail,
        ):
            for _ in range(5):
                trigger_noshow_cascade_for_event(event=self.event, now=self.now)
        assert mail.call_count == 5

    def test_a_second_try_that_stops_halfway_is_not_repeated(self):
        self._check(send=OSError("could not connect"))
        with pytest.raises(KeyboardInterrupt):
            self._later(10, send=KeyboardInterrupt())
        assert self._later(60) == 0

    def test_a_refused_email_is_not_lost_when_the_database_drops(self):
        def refuse():
            end_this_connection()
            return False

        assert len(self._check(send=refuse)[1]) == 1
        assert self._later(10) == 1

    @pytest.mark.parametrize("addresses", [["ops@igniteproductions.co"], ["ops@example.com"]])
    def test_an_email_nobody_got_is_a_failed_run(self, settings, addresses, caplog):
        settings.INTERNAL_CRON_SECRET = "key"
        settings.CHECKIN_HOURS_NOTIFY_EMAILS = addresses
        AmbassadorEvent.objects.exclude(pk=self.ae.pk).delete()
        with patch("utils.mailer.MailDrivers.send", return_value=False) as send:
            answer = Client().post(
                "/internal/cron/noshow-cascade", headers={"X-Cron-Secret": "key"}
            )
        assert answer.status_code == 500
        # An address outside the company is never used, and the log says so.
        outside = addresses == ["ops@example.com"]
        assert send.called is not outside
        assert ("no company address" in caplog.text) is outside

    def test_the_ten_minute_job_emails_staff_once_and_texts_nobody(self, settings):
        """Every step for real, started twice, as Google does it."""
        settings.INTERNAL_CRON_SECRET = "key"
        settings.CHECKIN_HOURS_NOTIFY_EMAILS = STAFF_LIST
        settings.SHIFT_SMS_ENABLED = True
        settings.QUO_API_KEY = "test"
        settings.QUO_FROM_NUMBER = "+15555550199"
        self._book_again(  # somebody who could step in
            ambassador=self.create_ambassador(
                user=self.create_user("backup-ba", "backup-ba@example.com", self.roles["ambassador"]),
                phone="5555550111",
            ),
            event=self._another_event(start_time=self.now - timedelta(days=9)),
        )
        with (
            patch("utils.mailer.MailDrivers.send", autospec=True, return_value=True) as send,
            patch("ambassadors.shift_sms.send_quo_sms") as shift_text,
            patch("staffing.cascade.send_quo_sms") as backup_text,
        ):
            answers = [
                Client().post(
                    "/internal/cron/shift-ops-tick?dry_run=false",
                    headers={"X-Cron-Secret": "key"},
                )
                for _ in range(2)
            ]
        assert [a.status_code for a in answers] == [200, 200]
        assert [a.json()["sent"]["noshow_cascade"] for a in answers] == [1, 0]
        assert send.call_count == 1
        assert not (shift_text.called or backup_text.called)
        assert not NoShowCascadeAlert.objects.exists()

    def test_a_missed_shift_gives_no_hours_on_the_leaderboard(self, settings):
        """The ten-minute job finds the late ones; the leaderboard is read after
        the shift. One person came, on the profile that web check-in made."""
        settings.INTERNAL_CRON_SECRET = "key"
        settings.CHECKIN_HOURS_NOTIFY_EMAILS = STAFF_LIST
        type(self.event).objects.filter(pk=self.event.pk).update(
            end_time=self.event.start_time + timedelta(hours=4)
        )
        came = self._book(
            "Jordan",
            ambassador=self.create_ambassador(
                user=self.create_user("jordan", "jordan@example.com", self.roles["ambassador"]),
                phone="5555550122",
            ),
        ).ambassador
        with patch("utils.mailer.MailDrivers.send", autospec=True, return_value=True) as send:
            answer = Client().post(
                "/internal/cron/shift-ops-tick?dry_run=false",
                headers={"X-Cron-Secret": "key"},
            )
        assert (answer.status_code, send.call_count) == (200, 1)
        self._check_in(self._on_the_web("(555) 555-0122"))

        with patch(
            "recaps.tenant_ba_leaderboard.timezone.now",
            return_value=self.now + timedelta(hours=6),
        ):
            hours = {
                row["ba_id"]: row["hours_worked"] for row in tenant_ba_leaderboard(self.tenant.id)
            }

        assert (hours[self.ba.id], hours[came.id]) == (0.0, 4.0)

    def _hours_after_the_shift(self):
        with patch(
            "recaps.tenant_ba_leaderboard.timezone.now",
            return_value=self.now + timedelta(hours=6),
        ):
            return {
                row["ba_id"]: row["hours_worked"]
                for row in tenant_ba_leaderboard(self.tenant.id)
                if row["hours_worked"]
            }

    def _ten_minute_job(self, minutes_after_the_start):
        start = datetime.now(_tz.utc) - timedelta(minutes=minutes_after_the_start)
        type(self.event).objects.filter(pk=self.event.pk).update(
            start_time=start, end_time=start + timedelta(hours=4)
        )
        with patch("utils.mailer.MailDrivers.send", autospec=True, return_value=True):
            answer = Client().post(
                "/internal/cron/shift-ops-tick?dry_run=false",
                headers={"X-Cron-Secret": "key"},
            )
        assert answer.status_code == 200

    @pytest.mark.parametrize("own_event", [False, True])
    def test_a_person_with_two_profiles_gets_their_hours_once(self, settings, own_event):
        """Booked on one profile, checked in on the web with another, on the
        shift itself or on an event of its own."""
        settings.INTERNAL_CRON_SECRET = "key"
        person = self._on_the_web("(555) 555-0100")
        event = self._another_event(start_time=self.now) if own_event else self.event
        came = self.now - timedelta(minutes=60)
        self._book_again(
            ambassador=person, event=event, source=AmbassadorEvent.SOURCE_WALKUP
        )
        self._check_in(person, event=event, at=came, source="clock_in")
        self._ten_minute_job(60)
        self._check_in(person, event=event, at=came + timedelta(hours=4), source="clock_out")
        assert self._hours_after_the_shift() == {person.id: 4.0}

    def test_a_person_who_said_they_cannot_come_gets_no_hours(self, settings):
        settings.INTERNAL_CRON_SECRET = "key"
        with patch("staffing.cascade.compute_smart_ba_matches", return_value=[]):
            # What the check-in page does with "I cannot make it".
            trigger_noshow_cascade_for_event(
                event=self.event, ambassador_event=self.ae, trigger_reason="manual"
            )
        self._ten_minute_job(60)
        assert self._hours_after_the_shift() == {}

    def test_the_log_names_nobody_when_replies_cannot_be_read(self, caplog):
        with (
            patch("staffing.cascade.sms_configured", return_value=True),
            patch("staffing.cascade.quo_says_opted_out", side_effect=OSError("down")),
        ):
            _send_sms_fail_open(
                phone="5125550100",
                recipient_label="Casey Example",
                body="Hello",
                role="backup_ba",
                now_iso=self.now.isoformat(),
                dry_run=False,
                ambassador=self.ba,
            )
        assert "Casey" not in caplog.text
        assert f"ambassador={self.ba.pk}" in caplog.text


def test_the_late_shift_queries_compile():
    now = datetime(2026, 12, 9, 20, 0, tzinfo=_tz.utc)
    for query in (
        late_shifts.recent_check_ins({1}, now, now),
        late_shifts.booked_shifts({1}, {2}),
        late_shifts.told_since(now),
        late_shifts.check_ins_on({2}),
    ):
        sql, _ = query.query.get_compiler("default").as_sql()
        assert "SELECT" in sql
