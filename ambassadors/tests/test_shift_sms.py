"""Shift texts: who gets one, when, and never twice.

Pre-shift goes to an approved booking two hours ahead. The recap texts go to
whoever actually clocked in — booked or walk-up — once they have finished
with no recap filed: one 30 minutes later, one the next morning.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from ambassadors.models import AmbassadorEvent, Attendance, ShiftSms, Source
from ambassadors.shift_sms import normalize_us_phone, send_shift_sms
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.cron_views import messages_sent
from events.models import TimeZone

CRON_URL = "/internal/cron/shift-sms"
VALID_SECRET = "test-cron-secret-value-only-for-tests"
LIVE = dict(
    SHIFT_SMS_ENABLED=True,
    QUO_API_KEY="test-key",
    QUO_FROM_NUMBER="+17755550100",
    SHIFT_SMS_EVENTS_FROM="",
)
CHICAGO = ZoneInfo("America/Chicago")


def test_latest_keyword_reply_decides_opt_out():
    from ambassadors.shift_sms import keyword_of, opted_out_in_replies

    assert keyword_of("STOP") == "stop"
    assert keyword_of(" Stop. ") == "stop"
    assert keyword_of("unsubscribe please") == "stop"
    assert keyword_of("I'll stop by later") is None
    assert keyword_of("Cancel") == "stop"
    assert keyword_of("cancel my shift tomorrow?") is None
    assert keyword_of("stop texting me") == "stop"
    assert keyword_of("START") == "start"
    msgs = [
        {"direction": "incoming", "text": "STOP", "createdAt": "2026-11-01T10:00:00Z"},
        {"direction": "outgoing", "text": "Reply STOP to opt out.", "createdAt": "2026-11-02T10:00:00Z"},
    ]
    assert opted_out_in_replies(msgs) is True
    msgs.append({"direction": "incoming", "text": "start", "createdAt": "2026-11-03T10:00:00Z"})
    assert opted_out_in_replies(msgs) is False
    assert opted_out_in_replies([{"direction": "incoming", "text": "ok thanks"}]) is False
    # Our own outgoing "Reply STOP" line never counts.
    assert opted_out_in_replies([{"direction": "outgoing", "text": "STOP"}]) is False


def test_normalize_us_phone():
    assert normalize_us_phone("(606) 448-9015") == "+16064489015"
    assert normalize_us_phone("16064489015") == "+16064489015"
    assert normalize_us_phone("+1 606 448 9015") == "+16064489015"
    assert normalize_us_phone("448-9015") is None
    assert normalize_us_phone("0064489015") is None
    assert normalize_us_phone(None) is None


@pytest.mark.django_db(transaction=True)
class TestShiftSms(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Famus Energy")
        self.tenant.checkin_code = "FM-TEST1"
        self.tenant.save(update_fields=["checkin_code"])
        self.zone = TimeZone.objects.create(
            name="America/Chicago", code="", offset=-360
        )
        user = self.create_user(
            username="ba-sms@test.com",
            email="ba-sms@test.com",
            role=self.roles["ambassador"],
            first_name="Dana",
            last_name="Reyes",
        )
        self.ba = self.create_ambassador(user)
        self.ba.phone = "(606) 448-9015"
        self.ba.save(update_fields=["phone"])
        self.etype = self.create_event_type("Retail Sampling", self.tenant)
        # A fixed afternoon in Chicago, so "next morning" is unambiguous.
        self.now = datetime(2026, 11, 10, 15, 0, tzinfo=CHICAGO)
        self.sent: list[dict] = []

    def _send(self, **kwargs):
        self.sent.append(kwargs)
        return "AC-test"

    def _event(self, *, start, end, name="11/10/2026 - Plano Country Store · Retail Sampling"):
        event = self.create_event(
            name=name,
            tenant=self.tenant,
            address="3205 Plano Rd",
            event_type=self.etype,
            date=start,
        )
        type(event).objects.filter(id=event.id).update(
            start_time=start, end_time=end, timezone=self.zone
        )
        event.refresh_from_db()
        return event

    def _book(self, event, approved=True):
        return AmbassadorEvent.objects.create(
            ambassador=self.ba,
            event=event,
            tenant=self.tenant,
            is_approved=approved,
            created_by=self.get_system_user(),
        )

    def _punch(self, event, kind, when):
        source, _ = Source.objects.get_or_create(name=kind)
        return Attendance.objects.create(
            ambassador=self.ba, event=event, source=source, clock_time=when
        )

    def _run(self, **kwargs):
        kwargs.setdefault("now", self.now)
        kwargs.setdefault("send", self._send)
        kwargs.setdefault("opted_out", lambda to: False)
        kwargs.setdefault("has_text", lambda *args: False)
        before = set(ShiftSms.objects.values_list("id", flat=True))
        try:
            return send_shift_sms(**kwargs)
        finally:
            # The database stamps the real time; these runs have their own clock.
            ShiftSms.objects.exclude(id__in=before).update(created_at=kwargs["now"])

    # --- pre-shift -------------------------------------------------------

    @override_settings(**LIVE)
    def test_pre_shift_text_names_brand_venue_local_time_and_link_once(self):
        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)
        result = self._run()
        assert result["sent"] == 1
        assert self.sent[0]["to"] == "+16064489015"
        body = self.sent[0]["body"]
        assert "Hi Dana" in body
        assert "Famus Energy shift at Plano Country Store starts at 4:30 PM" in body
        assert "https://client.igniteproductions.co/checkin/FM-TEST1" in body
        assert "Reply STOP" in body
        row = ShiftSms.objects.get()
        assert (row.kind, row.status, row.provider_id) == ("pre_shift", "sent", "AC-test")

        again = self._run()
        assert again["sent"] == 0 and again["already_sent"] == 1
        assert len(self.sent) == 1

        out = StringIO()
        with patch("ambassadors.shift_sms.send_shift_sms", return_value=result):
            call_command("send_shift_sms", stdout=out)
        assert messages_sent("shift-sms", {"log": out.getvalue()}) == 1

    @override_settings(**LIVE)
    def test_pre_shift_skips_unapproved_too_far_out_and_already_clocked_in(self):
        soon = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(soon, approved=False)
        later = self._event(
            start=self.now + timedelta(hours=3), end=self.now + timedelta(hours=6)
        )
        self._book(later)
        assert self._run()["sent"] == 0

        AmbassadorEvent.objects.filter(event=soon).update(is_approved=True)
        self._punch(soon, "clock_in", self.now - timedelta(minutes=5))
        assert self._run()["sent"] == 0
        assert self.sent == []

    def _cancel(self, event):
        """Cancel the demo the way the product does (events/demo_cancel.py)."""
        from unittest.mock import AsyncMock, patch

        from events import models as event_models
        from events.demo_cancel import request_demo_cancellation

        self.create_request_status(name="Declined", tenant=self.tenant, slug="declined")
        self.create_event_status(name="Suspended", tenant=self.tenant, slug="suspended")
        request = event_models.Request.objects.create(
            name="Plano Country Store demo",
            address="3205 Plano Rd",
            tenant=self.tenant,
            status=self.create_request_status(
                name="Approved", tenant=self.tenant, slug="approved"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
            created_by=None,
        )
        event_models.Event.objects.filter(id=event.id).update(request=request)
        with (
            patch("events.demo_cancel._cancel_recipients", return_value=["ops@test.com"]),
            patch("events.demo_cancel.DemoCancelRequestedMailer.send"),
            patch(
                "events.mutations._notify_assigned_ambassadors_for_suspended_event",
                new_callable=AsyncMock,
            ),
        ):
            request_demo_cancellation(
                request_id=request.id,
                lookup=None,
                reason="Store pulled the demo",
                tenant_id=None,
                actor=self.get_system_user(),
            )
        event.refresh_from_db()
        request.refresh_from_db()
        assert event.status.slug == "suspended"
        assert request.status.slug == "declined"
        return request

    @override_settings(**LIVE)
    def test_a_cancelled_demo_gets_no_pre_shift_text(self):
        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)
        still_on = self._event(
            start=self.now + timedelta(minutes=100),
            end=self.now + timedelta(hours=5),
            name="11/10/2026 - Garland Market · Retail Sampling",
        )
        self._book(still_on)
        self._cancel(event)

        result = self._run()
        assert result["sent"] == 1
        assert "Garland Market" in self.sent[0]["body"]
        assert ShiftSms.objects.get().event_id == still_on.id

    @override_settings(**LIVE)
    def test_cancelled_by_event_status_or_by_request_status_alone(self):
        from events import models as event_models

        # Only the event carries the cancelled status.
        by_event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(by_event)
        event_models.Event.objects.filter(id=by_event.id).update(
            status=self.create_event_status(
                name="Cancelled", tenant=self.tenant, slug="cancelled"
            )
        )
        # Only the request does.
        by_request = self._event(
            start=self.now + timedelta(minutes=70), end=self.now + timedelta(hours=4)
        )
        self._book(by_request)
        request = event_models.Request.objects.create(
            name="Declined demo",
            address="3205 Plano Rd",
            tenant=self.tenant,
            status=self.create_request_status(
                name="Canceled", tenant=self.tenant, slug="canceled"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
            created_by=None,
        )
        event_models.Event.objects.filter(id=by_request.id).update(request=request)
        assert self._run()["sent"] == 0 and self.sent == []

    @override_settings(**LIVE)
    def test_a_cancelled_demo_gets_no_recap_text(self):
        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        self._punch(event, "clock_out", self.now - timedelta(hours=1))
        self._cancel(event)
        assert self._run()["sent"] == 0 and self.sent == []

    # --- recap due -------------------------------------------------------

    @override_settings(**LIVE)
    def test_recap_text_goes_30_minutes_after_clock_out_to_a_walk_up(self):
        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        # No booking at all: a walk-up who clocked in from the link.
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        self._punch(event, "clock_out", self.now - timedelta(minutes=20))
        assert self._run()["sent"] == 0  # only 20 minutes ago

        result = self._run(now=self.now + timedelta(minutes=15))
        assert result["sent"] == 1
        assert ShiftSms.objects.get().kind == "recap_due"
        assert "Your recap isn't in yet" in self.sent[0]["body"]
        assert "/checkin/FM-TEST1" in self.sent[0]["body"]

    @override_settings(**LIVE)
    def test_no_recap_text_while_on_the_clock_or_once_filed(self):
        from recaps.models import CustomRecap, CustomRecapTemplate

        open_event = self._event(
            start=self.now - timedelta(hours=1), end=self.now + timedelta(hours=2)
        )
        self._punch(open_event, "clock_in", self.now - timedelta(hours=1))

        done = self._event(
            start=self.now - timedelta(hours=6), end=self.now - timedelta(hours=2)
        )
        self._punch(done, "clock_in", self.now - timedelta(hours=6))
        self._punch(done, "clock_out", self.now - timedelta(hours=2))
        actor = self.get_system_user()
        template = CustomRecapTemplate.objects.create(
            tenant=self.tenant, name="T", event_type=self.etype, created_by=actor
        )
        CustomRecap.objects.create(
            tenant=self.tenant,
            event=done,
            ambassador=self.ba,
            custom_recap_template=template,
            name="Filed",
            submitted_at=self.now - timedelta(hours=1),
            created_by=actor,
        )
        result = self._run()
        assert result["sent"] == 0 and self.sent == []

    @override_settings(**LIVE)
    def test_never_clocked_out_counts_from_the_event_end(self):
        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(minutes=45)
        )
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        assert self._run()["sent"] == 1
        assert ShiftSms.objects.get().kind == "recap_due"

    # --- short walk-in shifts -------------------------------------------

    def _walk_in(self, *, minutes):
        """A walk-in like the one the check-in link mints: no request, no
        start or end time, clocked in and out ``minutes`` apart, finishing
        an hour before ``self.now``."""
        event = self._event(
            start=None, end=None, name="11/10/2026 - 100 Test Rd (Shells) · Retail Sampling"
        )
        out = self.now - timedelta(hours=1)
        self._punch(event, "clock_in", out - timedelta(minutes=minutes))
        self._punch(event, "clock_out", out)
        return event

    @override_settings(**LIVE)
    def test_a_short_walk_in_gets_neither_recap_text(self):
        """Opened the link on the wrong day, clocked in and straight back out:
        no "recap isn't in yet" text, and no morning follow-up."""
        self._walk_in(minutes=10)
        assert self._run()["sent"] == 0
        assert self._run(now=self.now + timedelta(hours=18, minutes=30))["sent"] == 0
        assert self._run(dry_run=True)["would_send"] == 0
        assert self.sent == [] and ShiftSms.objects.count() == 0

    @override_settings(**LIVE)
    def test_a_walk_in_of_the_minimum_length_or_longer_is_still_texted(self):
        self._walk_in(minutes=20)
        result = self._run()
        assert result["sent"] == 1
        assert ShiftSms.objects.get().kind == "recap_due"
        assert self._run(now=self.now + timedelta(hours=18, minutes=30))["sent"] == 1

    @override_settings(**{**LIVE, "SHIFT_SMS_MIN_SHIFT_MINUTES": 0})
    def test_minimum_zero_turns_the_short_shift_check_off(self):
        self._walk_in(minutes=5)
        assert self._run()["sent"] == 1

    @override_settings(**LIVE)
    def test_a_short_booked_shift_is_still_texted(self):
        """An approved booking is a real shift however short it was."""
        event = self._event(
            start=self.now - timedelta(hours=2), end=self.now - timedelta(hours=1)
        )
        self._book(event)
        self._punch(event, "clock_in", self.now - timedelta(hours=1, minutes=10))
        self._punch(event, "clock_out", self.now - timedelta(hours=1))
        assert self._run()["sent"] == 1

    @override_settings(**LIVE)
    def test_a_short_shift_on_a_requested_event_is_still_texted(self):
        """An event with a request behind it was planned, even if this BA
        walked up to it without a booking."""
        from events import models as event_models

        event = self._walk_in(minutes=10)
        request = event_models.Request.objects.create(
            name="Plano demo",
            address="3205 Plano Rd",
            tenant=self.tenant,
            status=self.create_request_status(
                name="Approved", tenant=self.tenant, slug="approved"
            ),
            request_type=self.create_request_type(name="Retail", tenant=self.tenant),
            created_by=None,
        )
        event_models.Event.objects.filter(id=event.id).update(request=request)
        assert self._run()["sent"] == 1

    @override_settings(**LIVE)
    def test_a_walk_in_still_on_the_clock_is_unaffected(self):
        """Only a finished shift can be short. One still clocked in on an
        event that has ended is texted as before."""
        event = self._event(
            start=self.now - timedelta(hours=2), end=self.now - timedelta(minutes=45)
        )
        self._punch(event, "clock_in", self.now - timedelta(minutes=50))
        assert self._run()["sent"] == 1

    # --- next morning ----------------------------------------------------

    @override_settings(**LIVE)
    def test_follow_up_goes_once_the_next_morning_local_time(self):
        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        self._punch(event, "clock_out", self.now - timedelta(hours=1))
        self._run()  # recap_due, 3 PM
        assert [r.kind for r in ShiftSms.objects.all()] == ["recap_due"]

        # 5 AM next day in Chicago: more than 12h on, but not morning yet.
        assert self._run(now=self.now + timedelta(hours=14))["sent"] == 0
        # 9:30 AM next day.
        result = self._run(now=self.now + timedelta(hours=18, minutes=30))
        assert result["sent"] == 1
        assert sorted(r.kind for r in ShiftSms.objects.all()) == [
            "recap_due",
            "recap_morning",
        ]
        assert "still missing" in self.sent[-1]["body"]
        # And never again.
        assert self._run(now=self.now + timedelta(hours=20))["sent"] == 0

    # --- quiet hours ------------------------------------------------------

    def _kinds_after(self, finished, *hours_later):
        """The shift ended at ``finished``; run at each time; what was sent."""
        event = self._event(start=finished - timedelta(hours=4), end=finished)
        self._punch(event, "clock_in", finished - timedelta(hours=4))
        self._punch(event, "clock_out", finished)
        kinds = []
        for hours in hours_later:
            before = set(ShiftSms.objects.values_list("id", flat=True))
            self._run(now=finished + timedelta(hours=hours))
            kinds.append([r.kind for r in ShiftSms.objects.exclude(id__in=before)])
        return kinds

    @override_settings(**LIVE)
    def test_a_late_shift_is_texted_that_night_while_quiet_hours_are_off(self):
        # 11 PM: at 11:45 PM, 8:30, 9:30 and 11:30 the next morning.
        late = datetime(2026, 11, 10, 23, 0, tzinfo=CHICAGO)
        assert self._kinds_after(late, 0.75, 9.5, 10.5, 12.5) == [
            ["recap_due"], [], [], ["recap_morning"],
        ]

    @override_settings(**LIVE, TEXT_QUIET_HOURS_ENABLED=True)
    def test_quiet_hours_leave_a_late_shift_to_the_morning_text(self):
        late = datetime(2026, 11, 10, 23, 0, tzinfo=CHICAGO)
        assert self._kinds_after(late, 0.75, 9.5, 10.5, 12.5) == [
            [], [], ["recap_morning"], [],
        ]

    @override_settings(**LIVE, TEXT_QUIET_HOURS_ENABLED=True)
    def test_quiet_hours_do_not_touch_a_shift_that_ends_in_the_day(self):
        assert self._kinds_after(self.now, 0.75, 14, 18.5) == [
            ["recap_due"], [], ["recap_morning"],
        ]

    @override_settings(**LIVE, TEXT_QUIET_HOURS_ENABLED=True)
    def test_a_shift_that_ends_after_midnight_is_texted_from_8_that_morning(self):
        after_midnight = datetime(2026, 11, 11, 1, 0, tzinfo=CHICAGO)
        assert self._kinds_after(after_midnight, 0.75, 6.75, 7.5) == [
            [], [], ["recap_due"],
        ]

    @override_settings(**LIVE, TEXT_QUIET_HOURS_ENABLED=True)
    @pytest.mark.parametrize("state, texts", [("NY", 0), ("KY", 0), ("CA", 1), (None, 0)])
    def test_a_walk_in_goes_by_the_clock_of_its_state(self, state, texts):
        """A walk-in has a state and no time zone. 8:30 PM in Chicago is
        9:30 PM in New York and most of Kentucky, and 6:30 PM in Los Angeles.
        Without a state it could be anywhere."""
        from events.models import State

        event = self._event(start=None, end=None)
        type(event).objects.filter(id=event.id).update(
            timezone=None,
            state=state
            and State.objects.create(
                name=state, code=state, created_by=self.get_system_user()
            ),
        )
        evening = datetime(2026, 11, 10, 20, 30, tzinfo=CHICAGO)
        self._punch(event, "clock_in", evening - timedelta(hours=5))
        self._punch(event, "clock_out", evening - timedelta(hours=1))
        assert self._run(now=evening)["sent"] == texts

    @override_settings(**LIVE, TEXT_QUIET_HOURS_ENABLED=True)
    def test_a_shift_from_nowhere_known_is_texted_when_it_is_day_on_both_coasts(self):
        """9:30 AM in Chicago is 7:30 AM in Los Angeles."""
        late = datetime(2026, 11, 10, 20, 0, tzinfo=CHICAGO)
        event = self._event(start=None, end=None)
        type(event).objects.filter(id=event.id).update(timezone=None)
        self._punch(event, "clock_in", late - timedelta(hours=4))
        self._punch(event, "clock_out", late)
        hours = (0.75, 13.5, 14.5)
        assert [self._run(now=late + timedelta(hours=h))["sent"] for h in hours] == [0, 0, 1]

    # --- dismissed -------------------------------------------------------

    @override_settings(**LIVE)
    def test_a_dismissed_shift_gets_neither_recap_text_until_restored(self):
        """Staff said no recap is owed: no "recap due" text, no morning
        follow-up. Restoring it puts the shift back in line for one."""
        from recaps.dismissals import dismiss_missing_recaps, restore_missing_recaps

        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        roster = self._book(event)
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        self._punch(event, "clock_out", self.now - timedelta(hours=1))
        staff = self.get_system_user()
        rows = dismiss_missing_recaps(
            user=staff, ambassador_event_uuids=[roster.uuid], reason="did_not_work"
        )

        # 3 PM: the recap_due window. Nothing sent, nothing recorded.
        assert self._run()["sent"] == 0
        # 9:30 AM next day: the recap_morning window. Still nothing.
        assert self._run(now=self.now + timedelta(hours=18, minutes=30))["sent"] == 0
        assert self.sent == [] and ShiftSms.objects.count() == 0
        # A dry run would not preview one either.
        assert self._run(dry_run=True)["would_send"] == 0

        restore_missing_recaps(user=staff, dismissal_uuids=[r.uuid for r in rows])
        assert self._run()["sent"] == 1
        assert ShiftSms.objects.get().kind == "recap_due"
        assert self._run(now=self.now + timedelta(hours=18, minutes=30))["sent"] == 1
        assert sorted(r.kind for r in ShiftSms.objects.all()) == [
            "recap_due",
            "recap_morning",
        ]

    @override_settings(**LIVE)
    def test_a_dismissed_walk_up_or_whole_event_gets_no_recap_text(self):
        """A walk-up has no booking to dismiss; the event is dismissed as a
        whole, which covers whoever clocked in on it."""
        from recaps.dismissals import dismiss_missing_recaps

        event = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        self._punch(event, "clock_in", self.now - timedelta(hours=5))
        self._punch(event, "clock_out", self.now - timedelta(hours=1))
        dismiss_missing_recaps(
            user=self.get_system_user(), event_uuids=[event.uuid],
            reason="duplicate_or_test",
        )
        assert self._run()["sent"] == 0
        assert self._run(now=self.now + timedelta(hours=18, minutes=30))["sent"] == 0
        assert self.sent == []

        # The pre-shift text is about turning up, not about a recap: a
        # dismissal does not touch it.
        upcoming = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(upcoming)
        dismiss_missing_recaps(
            user=self.get_system_user(), event_uuids=[upcoming.uuid],
            reason="not_needed",
        )
        assert self._run()["sent"] == 1
        assert ShiftSms.objects.get().kind == "pre_shift"

    # --- guards ----------------------------------------------------------

    @override_settings(**LIVE)
    def test_opt_out_bad_phone_and_missing_link_send_nothing(self):
        event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(event)

        self.ba.sms_opt_out = True
        self.ba.save(update_fields=["sms_opt_out"])
        assert self._run()["skipped_opt_out"] == 1

        self.ba.sms_opt_out = False
        self.ba.phone = "448-9015"
        self.ba.save(update_fields=["sms_opt_out", "phone"])
        assert self._run()["skipped_no_phone"] == 1

        self.ba.phone = "6064489015"
        self.ba.save(update_fields=["phone"])
        self.tenant.checkin_code = ""
        self.tenant.save(update_fields=["checkin_code"])
        assert self._run()["skipped_no_link"] == 1
        assert self.sent == [] and not ShiftSms.objects.exists()

    @override_settings(**LIVE)
    def test_a_failed_send_is_recorded_and_not_retried(self):
        event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(event)

        def boom(**kwargs):
            raise RuntimeError("Quo returned 402: no credits")

        assert self._run(send=boom)["failed"] == 1
        row = ShiftSms.objects.get()
        assert row.status == "failed" and "402" in row.error
        assert self._run()["sent"] == 0 and self.sent == []

    @override_settings(**LIVE)
    def test_a_temporary_failure_is_retried_on_a_later_run_and_sends_once(self):
        """Quo was down for one cron tick. The BA still gets the text on the
        next run — once — instead of never."""
        from ambassadors.shift_sms import QuoSendError

        event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(event)

        def down(**kwargs):
            raise QuoSendError("Quo returned 503: unavailable", status=503)

        first = self._run(send=down)
        assert first["failed"] == 1 and first["will_retry"] == 1
        row = ShiftSms.objects.get()
        assert (row.status, row.attempts) == ("retry", 1)

        second = self._run(now=self.now + timedelta(minutes=10))
        assert second["sent"] == 1
        assert len(self.sent) == 1
        row.refresh_from_db()
        assert (row.status, row.attempts, row.error) == ("sent", 2, "")
        assert ShiftSms.objects.count() == 1

        third = self._run(now=self.now + timedelta(minutes=20))
        assert third["sent"] == 0 and third["already_sent"] == 1
        assert len(self.sent) == 1

    @override_settings(**LIVE)
    def test_retries_stop_after_three_attempts(self):
        import urllib.error

        event = self._event(
            start=self.now + timedelta(minutes=100), end=self.now + timedelta(hours=4)
        )
        self._book(event)
        calls = []

        def unreachable(**kwargs):
            calls.append(kwargs)
            raise urllib.error.URLError("connection reset")

        for minutes in (0, 10, 20, 30, 40):
            self._run(send=unreachable, now=self.now + timedelta(minutes=minutes))

        assert len(calls) == 3
        row = ShiftSms.objects.get()
        assert (row.status, row.attempts) == ("failed", 3)

    @override_settings(**LIVE)
    def test_an_hour_without_quo_does_not_use_up_the_tries_at_once(self):
        """Tried at 0, 10 and 40 minutes, not at 0, 10 and 20."""
        from ambassadors.shift_sms import QuoSendError

        self._book(
            self._event(
                start=self.now + timedelta(minutes=110), end=self.now + timedelta(hours=4)
            )
        )

        def busy(**kwargs):
            raise QuoSendError("Quo returned 429: slow down", status=429)

        failed = [
            self._run(send=busy, now=self.now + timedelta(minutes=minutes))["failed"]
            for minutes in (0, 10, 20, 30)
        ]
        assert failed == [1, 1, 0, 0]
        assert self._run(now=self.now + timedelta(minutes=40))["sent"] == 1

    @override_settings(**LIVE)
    def test_a_text_that_arrived_despite_a_server_error_is_not_sent_again(self):
        from ambassadors.shift_sms import QuoSendError

        self._book(
            self._event(
                start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=4)
            )
        )

        def broken(**kwargs):
            raise QuoSendError("Quo returned 502: bad gateway", status=502)

        self._run(send=broken)
        row = ShiftSms.objects.get()
        asked = []

        def unreadable(*args):
            raise OSError("quo down")

        ten, twenty = (self.now + timedelta(minutes=m) for m in (10, 20))
        assert self._run(now=ten, has_text=unreadable)["held_opt_out_unknown"] == 1
        again = self._run(now=twenty, has_text=lambda *args: asked.append(args) or True)
        assert again["sent"] == 0 and self.sent == []
        assert asked == [("+16064489015", row.body, self.now)]
        row.refresh_from_db()
        assert (row.status, row.attempts) == ("sent", 1)
        assert self._run(now=self.now + timedelta(minutes=50))["already_sent"] == 1

    def test_an_earlier_text_is_found_by_its_words_and_time(self):
        from ambassadors.shift_sms import quo_has_text

        def answer(**changed):
            message = {
                "direction": "outgoing",
                "text": "Shift at 4",
                "createdAt": "2026-11-10T21:00:05.000Z",
                **changed,
            }
            return {"data": [{"direction": "incoming", "text": "ok"}, message]}

        cases: list[tuple[dict[str, Any], bool]] = [
            ({}, True),
            ({"text": "Shift at 5"}, False),
            ({"direction": "incoming"}, False),
            ({"createdAt": "2026-11-03T21:00:05.000Z"}, False),  # last week's
            ({"createdAt": None}, False),
        ]
        for changed, found in cases:
            with (
                patch("ambassadors.shift_sms._from_number_id", return_value="PN1"),
                patch("ambassadors.shift_sms._quo_get", return_value=answer(**changed)),
            ):
                assert quo_has_text("+16064489015", "Shift at 4", self.now) is found, changed

    def test_a_long_conversation_is_read_to_the_end(self):
        """Quo gives 100 messages at a time and may start with the oldest."""
        from ambassadors import shift_sms

        old = {"direction": "outgoing", "text": "Hi", "createdAt": "2026-11-01T10:00:00Z"}
        ours = {
            "direction": "outgoing", "text": "Shift at 4", "createdAt": "2026-11-10T21:00:05Z"
        }
        stop = {"direction": "incoming", "text": "STOP", "createdAt": "2026-11-10T22:00:00Z"}
        pages = {None: ([old] * 100, "two"), "two": ([ours, stop], None)}
        asked = []

        def quo(path, query):
            asked.append(dict(query))
            messages, more = pages[asked[-1].get("pageToken")]
            return {"data": messages, "nextPageToken": more}

        with (
            patch("ambassadors.shift_sms._from_number_id", return_value="PN1"),
            patch("ambassadors.shift_sms._quo_get", side_effect=quo),
        ):
            assert shift_sms.quo_has_text("+17755550101", "Shift at 4", self.now)
            # Only what is new enough to be that text.
            assert {q["createdAfter"] for q in asked} == {
                f"{self.now.astimezone(UTC) - timedelta(minutes=2):%Y-%m-%dT%H:%M:%SZ}"
            }
            assert shift_sms.quo_says_opted_out("+17755550101")

    @pytest.mark.parametrize("last", ["the same page again", "an empty page"])
    def test_a_conversation_ends_when_quo_has_nothing_new(self, last):
        """Quo does not say that the last page comes without a token. If it always
        gave one, nobody would get a text any more."""
        from ambassadors import shift_sms

        stop = {"id": "m1", "direction": "incoming", "text": "STOP", "createdAt": "2026-11-10"}
        after = [stop] if last == "the same page again" else []
        answers = [{"data": [stop], "nextPageToken": "x"}, {"data": after, "nextPageToken": "x"}]
        with (
            patch("ambassadors.shift_sms._from_number_id", return_value="PN1"),
            patch("ambassadors.shift_sms._quo_get", side_effect=answers) as asked,
        ):
            assert shift_sms.quo_says_opted_out("+17755550101")
        assert asked.call_count == 2

    def test_a_conversation_without_an_end_holds_the_text_and_tells_staff(self, caplog):
        """Never "no STOP" when it was not read to the end."""
        from ambassadors import shift_sms

        pages = (
            {"data": [{"id": f"m{n}", "direction": "outgoing"}], "nextPageToken": f"p{n}"}
            for n in range(1000)
        )
        with (
            patch("ambassadors.shift_sms._from_number_id", return_value="PN1"),
            patch("ambassadors.shift_sms._quo_get", side_effect=pages) as asked,
            pytest.raises(shift_sms.QuoSendError),
        ):
            shift_sms.quo_says_opted_out("+17755550101")
        assert asked.call_count == shift_sms.MAX_PAGES
        told = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(told) == 1
        assert "7755550101" not in told[0]

    @override_settings(**LIVE)
    def test_staff_hear_when_a_text_is_given_up_on(self, caplog):
        from ambassadors.shift_sms import QuoSendError

        self._book(
            self._event(
                start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=4)
            )
        )

        def told():
            found = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
            caplog.clear()
            return found

        def refuse(status, text=""):
            def send(**kwargs):
                raise QuoSendError(f"Quo returned {status}: {text}", status=status)

            return send

        self._run(send=refuse(429))
        assert told() == []  # it will be tried again
        self._run(send=refuse(402), now=self.now + timedelta(minutes=10))
        assert told() == ["1 shift text(s) could not be sent and will not be tried again."]
        ShiftSms.objects.all().delete()
        self._run(send=refuse(400, "User Opted Out"))
        assert told() == []  # they asked for no texts

    @override_settings(**LIVE)
    def test_a_shift_that_moves_later_gets_a_new_reminder(self):
        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)
        assert self._run()["sent"] == 1
        type(event).objects.filter(id=event.id).update(
            start_time=self.now + timedelta(hours=4)
        )
        assert self._run(now=self.now + timedelta(minutes=30))["sent"] == 0
        due = self.now + timedelta(hours=2, minutes=5)
        assert self._run(now=due)["sent"] == 1
        assert self._run(now=due + timedelta(minutes=10))["already_sent"] == 1
        assert "starts at 4:30 PM" in self.sent[0]["body"]
        assert "starts at 7 PM" in self.sent[1]["body"]
        row = ShiftSms.objects.get()
        assert (row.status, row.attempts) == ("sent", 1)

    def test_a_server_error_does_not_say_whether_the_text_was_taken(self):
        import urllib.error

        from ambassadors.shift_sms import QuoSendError, text_may_have_gone_out

        for status in (500, 502, 504):
            assert text_may_have_gone_out(QuoSendError("x", status=status))
        for status in (400, 402, 404, 429, None):
            assert not text_may_have_gone_out(QuoSendError("x", status=status))
        assert text_may_have_gone_out(TimeoutError())
        assert not text_may_have_gone_out(urllib.error.URLError("connection refused"))

    @override_settings(**LIVE)
    def test_a_4xx_is_final_but_a_429_is_retried(self):
        from ambassadors.shift_sms import QuoSendError, is_transient_send_error

        assert is_transient_send_error(QuoSendError("x", status=429))
        assert is_transient_send_error(QuoSendError("x", status=502))
        assert not is_transient_send_error(QuoSendError("x", status=400))
        assert not is_transient_send_error(QuoSendError("x", status=402))
        assert not is_transient_send_error(QuoSendError("x", status=404))
        assert not is_transient_send_error(ValueError("something else"))
        # Quo may already have taken a text whose answer timed out: sending
        # it again could text the same person twice.
        import urllib.error

        assert is_transient_send_error(urllib.error.URLError("connection refused"))
        assert not is_transient_send_error(TimeoutError("read timed out"))
        assert not is_transient_send_error(urllib.error.URLError(TimeoutError()))
        assert not is_transient_send_error(ConnectionResetError())

        event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(event)

        def rejected(**kwargs):
            raise QuoSendError("Quo returned 400: invalid number", status=400)

        result = self._run(send=rejected)
        assert result["failed"] == 1 and result["will_retry"] == 0
        row = ShiftSms.objects.get()
        assert (row.status, row.attempts) == ("failed", 1)
        assert self._run()["sent"] == 0 and self.sent == []

    @override_settings(**LIVE)
    def test_a_stop_reply_stops_the_text_and_is_remembered(self):
        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)
        result = self._run(opted_out=lambda to: True)
        assert result["skipped_opt_out"] == 1 and result["sent"] == 0
        assert self.sent == [] and not ShiftSms.objects.exists()
        self.ba.refresh_from_db()
        assert self.ba.sms_opt_out is True

    @override_settings(**LIVE)
    def test_text_is_held_when_replies_cannot_be_read(self):
        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)

        def unreadable(to):
            raise OSError("quo down")

        held = self._run(opted_out=unreadable)
        assert held["held_opt_out_unknown"] == 1 and held["sent"] == 0
        assert not ShiftSms.objects.exists()  # nothing reserved: next run tries again
        assert self._run()["sent"] == 1

    @override_settings(**LIVE)
    def test_quo_opted_out_answer_is_remembered(self):
        from ambassadors.shift_sms import QuoSendError

        event = self._event(
            start=self.now + timedelta(minutes=90), end=self.now + timedelta(hours=5)
        )
        self._book(event)

        def opted(**kwargs):
            raise QuoSendError('Quo returned 400: {"title": "User Opted Out", "code": "0201400"}', status=400)

        assert self._run(send=opted)["failed"] == 1
        self.ba.refresh_from_db()
        assert self.ba.sms_opt_out is True

    @override_settings(**LIVE)
    def test_a_retry_is_only_sent_while_the_text_is_still_due(self):
        """A pre-shift text that failed is not sent after the shift started."""
        from ambassadors.shift_sms import QuoSendError

        event = self._event(
            start=self.now + timedelta(minutes=30), end=self.now + timedelta(hours=4)
        )
        self._book(event)

        def down(**kwargs):
            raise QuoSendError("Quo returned 500", status=500)

        self._run(send=down)
        later = self._run(now=self.now + timedelta(minutes=45))
        assert later["sent"] == 0 and self.sent == []

    @override_settings(**{**LIVE, "SHIFT_SMS_EVENTS_FROM": "2026-11-10T14:00:00-06:00"})
    def test_events_that_started_before_the_go_live_instant_are_left_alone(self):
        # Started 10 AM Chicago, before the 2 PM floor: no recap text.
        early = self._event(
            start=self.now - timedelta(hours=5), end=self.now - timedelta(hours=1)
        )
        self._punch(early, "clock_in", self.now - timedelta(hours=5))
        self._punch(early, "clock_out", self.now - timedelta(hours=1))
        # Starts 4 PM, after the floor: pre-shift text goes.
        later = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(later)
        result = self._run()
        assert result["sent"] == 1
        assert ShiftSms.objects.get().kind == "pre_shift"

    @override_settings(SHIFT_SMS_EVENTS_FROM="")
    def test_off_by_default_but_dry_run_still_previews(self):
        event = self._event(
            start=self.now + timedelta(minutes=60), end=self.now + timedelta(hours=4)
        )
        self._book(event)
        result = self._run()
        assert result["enabled"] is False and result["sent"] == 0
        assert self.sent == [] and not ShiftSms.objects.exists()

        preview = self._run(dry_run=True)
        assert preview["would_send"] == 1
        assert preview["preview"][0].startswith("pre_shift → Dana (…9015): Ignite: Hi Dana")
        assert self.sent == [] and not ShiftSms.objects.exists()

    @override_settings(INTERNAL_CRON_SECRET=VALID_SECRET)
    def test_cron_endpoint_needs_the_secret_and_runs_dry(self):
        http = Client()
        assert http.post(CRON_URL).status_code in (401, 403)
        res = http.post(f"{CRON_URL}?dry_run=1", HTTP_X_CRON_SECRET=VALID_SECRET)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True and body["dry_run"] is True
        assert "would send 0" in body["log"]


class TestShorten:
    """Long place names are cut at a word, never mid-word or mid-bracket."""

    def test_short_names_are_untouched(self):
        from ambassadors.shift_sms import _shorten

        assert _shorten("Hollywood Bowl", 60) == "Hollywood Bowl"

    def test_cuts_at_a_word_and_drops_an_open_bracket(self):
        from ambassadors.shift_sms import _shorten

        name = "East South Boulder Road, Louisville, Colorado 80027 (King Soopers #121)"
        assert _shorten(name, 60) == "East South Boulder Road, Louisville, Colorado 80027"

    def test_keeps_a_closed_bracket(self):
        from ambassadors.shift_sms import _shorten

        name = "Total Wine (Reno) on South Virginia Street near the Summit Mall entrance"
        out = _shorten(name, 60)
        assert out == "Total Wine (Reno) on South Virginia Street near the Summit"

    def test_one_long_word_is_still_cut(self):
        from ambassadors.shift_sms import _shorten

        assert _shorten("x" * 80, 60) == "x" * 60


class TestQuoRequest:
    """What actually goes over the wire to Quo."""

    def test_names_a_client_quo_will_accept(self, settings):
        from unittest.mock import MagicMock, patch

        from ambassadors import shift_sms

        settings.QUO_API_KEY = "test-key"
        settings.QUO_FROM_NUMBER = "+17755550100"
        response = MagicMock()
        response.read.return_value = b'{"data": {"id": "AC123"}}'
        response.__enter__.return_value = response
        with patch.object(shift_sms.urllib.request, "urlopen", return_value=response) as opened:
            assert shift_sms.send_quo_sms(to="+17755550101", body="hello") == "AC123"
        request = opened.call_args.args[0]
        # Python's default ("Python-urllib/3.x") is refused with 403 / 1010.
        assert request.get_header("User-agent") == "shift-texts/1.0"
        assert request.get_header("Authorization") == "test-key"
