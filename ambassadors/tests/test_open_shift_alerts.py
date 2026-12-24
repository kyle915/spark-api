"""Tests for the send_open_shift_alerts cron command — pushes eligible BAs
when a shift is dropped (an OpenShift opens), once per OpenShift.

Push delivery is mocked (patch ambassadors.push._send_push_to_user_sync) so
no Expo call is made; we assert WHO would be alerted + the notified_at dedup.
"""

from contextlib import nullcontext
from datetime import datetime, timedelta
from io import StringIO
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from unittest.mock import patch
from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone

from ambassadors.models import Ambassador, AmbassadorEvent, OpenShift, PushDevice
from ambassadors.shift_sms import QuoSendError
from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from digest.cron_views import messages_sent
from events.models import Event, State, TimeZone
from utils.abuse.models import AuditLogEntry
from utils.tests.mail_service import mail_service

User = get_user_model()


def test_the_query_for_open_shifts_compiles():
    from ambassadors.management.commands.send_open_shift_alerts import open_shifts

    sql, _ = open_shifts(timezone.now()).query.get_compiler("default").as_sql()
    assert "deleted_at" in sql and "slug" in sql


def test_the_query_for_people_to_offer_a_shift_to_compiles():
    from ambassadors.management.commands.send_open_shift_alerts import profiles_for

    shift = OpenShift(event=Event(pk=7, tenant_id=3), released_by_id=5)
    sql = str(profiles_for(shift, {9}).query)
    assert "IN (SELECT" in sql and "DISTINCT" not in sql


@pytest.mark.django_db
class TestOpenShiftAlerts(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="Alert Tenant")

        self.dropper_user = self.create_user(
            username="ba-drop-a", email="da@t.com", role=self.roles["ambassador"]
        )
        self.dropper = self.create_ambassador(self.dropper_user)
        self.eligible_user = self.create_user(
            username="ba-elig", email="e@t.com", role=self.roles["ambassador"]
        )
        self.eligible = self.create_ambassador(self.eligible_user)
        self.stranger_user = self.create_user(
            username="ba-strange", email="st@t.com", role=self.roles["ambassador"]
        )
        self.stranger = self.create_ambassador(self.stranger_user)

        self.event = self.create_event(name="Open Alert Shift", tenant=self.tenant)
        self.history_event = self.create_event(name="Past", tenant=self.tenant)

        # Both eligible BA + stranger have reachable devices.
        PushDevice.objects.create(
            user=self.eligible_user, token="ExponentPushToken[e]", platform="ios"
        )
        PushDevice.objects.create(
            user=self.stranger_user, token="ExponentPushToken[s]", platform="ios"
        )

    def _seed(self):
        # eligible BA has brand history; stranger has none.
        AmbassadorEvent.objects.create(
            ambassador=self.eligible,
            event=self.history_event,
            tenant=self.tenant,
            is_approved=True,
            created_by=self.eligible_user,
        )
        self.event.start_time = timezone.now() + timezone.timedelta(days=2)
        self.event.save(update_fields=["start_time"])
        return OpenShift.objects.create(
            event=self.event, released_by=self.dropper_user
        )

    def test_alerts_eligible_only_and_stamps_notified(self):
        row = self._seed()
        with patch(
            "ambassadors.push._send_push_to_user_sync", return_value=1
        ) as mock_push:
            call_command("send_open_shift_alerts")

        pushed_user_ids = {c.args[0] for c in mock_push.call_args_list}
        assert self.eligible_user.id in pushed_user_ids
        assert self.stranger_user.id not in pushed_user_ids  # no brand history
        assert self.dropper_user.id not in pushed_user_ids  # dropped it
        row.refresh_from_db()
        assert row.notified_at is not None

    def test_dry_run_sends_nothing_and_does_not_stamp(self):
        row = self._seed()
        with patch(
            "ambassadors.push._send_push_to_user_sync", return_value=1
        ) as mock_push:
            call_command("send_open_shift_alerts", "--dry-run")
        mock_push.assert_not_called()
        row.refresh_from_db()
        assert row.notified_at is None

    def test_already_notified_is_skipped(self):
        row = self._seed()
        row.notified_at = timezone.now()
        row.save(update_fields=["notified_at"])
        with patch(
            "ambassadors.push._send_push_to_user_sync", return_value=1
        ) as mock_push:
            call_command("send_open_shift_alerts")
        mock_push.assert_not_called()

    def test_claimed_shift_is_skipped(self):
        row = self._seed()
        row.claimed_at = timezone.now()
        row.claimed_by = self.eligible_user
        row.save(update_fields=["claimed_at", "claimed_by"])
        with patch(
            "ambassadors.push._send_push_to_user_sync", return_value=1
        ) as mock_push:
            call_command("send_open_shift_alerts")
        mock_push.assert_not_called()


TEXT = "staffing.cascade.send_quo_sms"
EMAIL = "utils.mailer.Mailer.send_now"
CENTRAL = ZoneInfo("America/Chicago")


@pytest.mark.django_db(transaction=True)
class TestOpenShiftTextsOnce(AmbassadorsGraphQLTestCase):
    """By text, with an email for anyone the text cannot reach."""

    @pytest.fixture(autouse=True)
    def setup(self, db, settings, monkeypatch):
        settings.SHIFT_SMS_ENABLED = True
        settings.QUO_API_KEY = "test"
        settings.QUO_FROM_NUMBER = "+15125550100"
        monkeypatch.setattr("staffing.cascade.quo_says_opted_out", lambda number: False)
        monkeypatch.setattr("staffing.cascade.quo_has_text", lambda *args: False)
        monkeypatch.setattr("staffing.cascade._email_configured", lambda: True)
        self.settings = settings
        self.role = role = self.setup_default_roles()["ambassador"]
        self.tenant = self.create_tenant(name="Open Brand")
        self.past = past = self.create_event(name="Past", tenant=self.tenant)
        for number in range(3):
            user = self.create_user(f"open-{number}", f"open-{number}@shopper-test.co", role)
            AmbassadorEvent.objects.create(
                ambassador=self.create_ambassador(user, phone=f"512555010{number + 1}"),
                event=past,
                tenant=self.tenant,
                is_approved=True,
                created_by=user,
            )

    def _open(self, starts_in=timedelta(days=2), now=None, **event):
        """In Chicago, unless ``event`` says otherwise."""
        shift = self.create_event(name="Open Shift", tenant=self.tenant)
        if "timezone" not in event:
            event["timezone"], _ = TimeZone.objects.get_or_create(
                name="America/Chicago", defaults={"code": "", "offset": -360}
            )
        type(shift).objects.filter(pk=shift.pk).update(
            start_time=(now or timezone.now()) + starts_in, **event
        )
        return OpenShift.objects.create(event_id=shift.pk)

    def _run(self, *args, text="id", email=True, now=None):
        """Run the job; return who was texted and emailed, and the texts."""
        texts, emails = [], []

        def answer(value, count):
            value = value(count) if callable(value) else value
            if isinstance(value, BaseException):
                raise value
            return value

        def send_text(*, to, body):
            texts.append((to, body))
            return answer(text, len(texts))

        def send_email(mailer):
            emails.append(mailer.envelope().to_emails[0])
            return answer(email, len(emails))

        clock = patch(
            "ambassadors.management.commands.send_open_shift_alerts.timezone.now",
            return_value=now or timezone.now(),
        )
        with (
            patch(TEXT, side_effect=send_text),
            patch(EMAIL, autospec=True, side_effect=send_email),
            nullcontext() if now == "as patched" else clock,
        ):
            self.log = StringIO()
            call_command("send_open_shift_alerts", *args, stdout=self.log)
        return texts, emails

    def test_a_run_that_stops_halfway_is_finished_by_the_next_one(self):
        row = self._open()
        with pytest.raises(KeyboardInterrupt):
            self._run(text=lambda count: "id" if count == 1 else KeyboardInterrupt())
        # The second text may have arrived when the run stopped: left alone.
        assert len(self._run()[0]) == 1
        row.refresh_from_db()
        assert row.notified_at is not None

    def test_people_already_told_are_not_told_again(self):
        row = self._open()
        assert len(self._run()[0]) == 3
        assert messages_sent("send-open-shift-alerts", {"log": self.log.getvalue()}) == 3
        OpenShift.objects.filter(pk=row.pk).update(notified_at=None)
        assert self._run() == ([], [])

    def test_when_nobody_could_be_reached_the_next_run_tries_again(self):
        row = self._open()
        texts, emails = self._run(text=QuoSendError("slow down", status=429), email=False)
        assert (len(texts), len(emails)) == (3, 3)
        row.refresh_from_db()
        assert row.notified_at is None
        assert self._run(now=self._after(5)) == ([], [])  # too soon
        row.refresh_from_db()
        assert row.notified_at is None
        texts, emails = self._run(now=self._after(10))
        assert (len(texts), len(emails)) == (3, 0)
        row.refresh_from_db()
        assert row.notified_at is not None

    @staticmethod
    def _after(minutes):
        return timezone.now() + timedelta(minutes=minutes)

    def test_only_the_people_who_were_refused_are_tried_again(self):
        row = self._open()
        slow_down = QuoSendError("slow down", status=429)
        texts, emails = self._run(
            text=lambda count: "id" if count == 1 else slow_down, email=False
        )
        assert (len(texts), len(emails)) == (3, 2)
        row.refresh_from_db()
        assert row.notified_at is None

        again, _ = self._run(now=self._after(10))

        assert {to for to, _ in again} == {to for to, _ in texts[1:]}
        row.refresh_from_db()
        assert row.notified_at is not None

    @pytest.mark.parametrize("status", [402, 503])
    def test_the_tries_are_spread_over_two_hours(self, status, caplog):
        """A half-hour outage must not use them up. Staff hear about the end."""
        row = self._open()
        blocked = {"text": QuoSendError("no", status=status), "email": False}
        tried = {}
        for minute in range(0, 150, 10):
            row.refresh_from_db()
            assert (row.notified_at is None) == (minute <= 120)
            assert not [r for r in caplog.records if r.levelname == "ERROR"] == (minute <= 120)
            if texts := self._run(now=self._after(minute), **blocked)[0]:
                tried[minute] = len(texts)
        assert tried == {0: 3, 10: 3, 30: 3, 60: 3, 120: 3}
        assert AuditLogEntry.objects.filter(kind="open_shift_alert").count() == 3
        [told] = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert told.startswith(f"Open shift {row.pk}: 3 people")

    def test_people_who_were_refused_count_toward_the_limit(self):
        self._open()
        blocked = {"text": QuoSendError("no", status=402), "email": False}
        assert len(self._run("--max-per-shift=2", **blocked)[0]) == 2
        assert len(self._run("--max-per-shift=2", now=self._after(10))[0]) == 2

    @pytest.mark.parametrize("email", [True, False])
    def test_after_a_server_error_there_is_one_email_and_no_second_text(self, email):
        self._open()
        texts, emails = self._run(text=QuoSendError("down", status=504), email=email)
        assert (len(texts), len(emails)) == (3, 3)
        # Nobody was reached when the email was refused too: once more, later.
        assert len(self._run(now=self._after(10))[0]) == (0 if email else 3)

    @pytest.mark.parametrize("arrived", [True, False, None])
    def test_a_text_without_an_answer_is_looked_up_before_it_goes_again(
        self, monkeypatch, arrived
    ):
        """It is not followed by an email at once, since it may still arrive.
        Ten minutes later Quo knows. ``None``: Quo cannot be read."""
        row = self._open()
        texts, emails = self._run(text=TimeoutError())
        assert (len(texts), len(emails)) == (3, 0)
        row.refresh_from_db()
        assert row.notified_at is None

        looked_for = []

        def look(to, body, since):
            looked_for.append((to, body))
            if arrived is None:
                raise OSError("Quo cannot be read")
            return arrived

        monkeypatch.setattr("staffing.cascade.quo_has_text", look)
        again = self._run(now=self._after(10))
        assert looked_for == texts
        # Never a second text on a guess. An email cannot be a second text.
        expected = {True: (0, 0), False: (3, 0), None: (0, 3)}[arrived]
        assert (len(again[0]), len(again[1])) == expected
        row.refresh_from_db()
        assert row.notified_at is not None

    @pytest.mark.parametrize("took_it", [True, False])
    def test_an_email_without_an_answer_is_sent_again_and_arrives_once(self, took_it):
        self._open()
        no_text = QuoSendError("no", status=402)
        with patch(TEXT, side_effect=no_text), mail_service() as mail:
            for minutes, down in ((0, True), (10, False), (30, False)):
                mail.down, mail.takes_it = down, took_it
                with patch(
                    "ambassadors.management.commands.send_open_shift_alerts.timezone.now",
                    return_value=self._after(minutes),
                ):
                    call_command("send_open_shift_alerts", stdout=StringIO())
        assert sorted(mail.to()) == [f"open-{n}@shopper-test.co" for n in range(3)]

    def test_a_text_that_quo_took_despite_a_server_error_is_not_followed_by_an_email(
        self, monkeypatch
    ):
        looked_for = []
        monkeypatch.setattr(
            "staffing.cascade.quo_has_text",
            lambda to, body, since: looked_for.append((to, body)) or True,
        )
        self._open()
        texts, emails = self._run(text=QuoSendError("down", status=502))
        assert (len(texts), emails) == (3, [])
        assert looked_for == texts
        assert self._run() == ([], [])

    def test_the_text_says_when_the_shift_is_and_how_to_get_it(self):
        """The event's own page only clocks people in; nobody gets a shift there."""
        now = datetime(2026, 12, 28, 10, 0, tzinfo=CENTRAL)
        zone = TimeZone.objects.create(name="America/New_York", code="", offset=-300)
        cases: list[tuple[dict[str, Any], str]] = [
            ({"timezone": zone}, "Tue, Dec 29 at 11:00 AM"),
            ({"timezone": None}, "Tue, Dec 29"),  # no zone, so no hour
        ]
        for event, when in cases:
            self._open(starts_in=timedelta(hours=24), now=now, **event)
            [(_, body), *_] = self._run(now=now)[0]
            assert body.endswith(
                f"Open Shift, {when}. Text 775-406-0435 if you want it."
            )
            assert "http" not in body

    def _person(self, phone, *, active=True, on=None):
        """One more profile that has worked for the brand."""
        name = f"more-{User.objects.count()}"
        user = self.create_user(name, f"{name}@shopper-test.co", self.role)
        User.objects.filter(pk=user.pk).update(is_active=active)
        ambassador = self.create_ambassador(user, phone=phone)
        for event_id in [self.past.pk, *([on] if on else [])]:
            AmbassadorEvent.objects.create(
                ambassador=ambassador,
                event_id=event_id,
                tenant=self.tenant,
                is_approved=True,
                created_by=user,
            )
        return ambassador

    def test_a_person_with_two_profiles_is_told_once(self):
        row = self._open()
        self._person("(512) 555-0101")
        assert len(self._run()[0]) == 3
        # Also when the other profile comes first the next time.
        OpenShift.objects.filter(pk=row.pk).update(notified_at=None)
        self._person("+1 512 555 0102")
        assert self._run() == ([], [])

    @pytest.mark.parametrize("why", ["the text fails", "they replied STOP"])
    def test_the_email_goes_to_the_real_address_of_any_of_their_profiles(self, why):
        """Web check-in made the first profile, with a placeholder address."""
        first = Ambassador.objects.get(phone="5125550101")
        User.objects.filter(pk=first.user.pk).update(email="p5125550101@walkup.spark")
        real = self._person("(512) 555-0101")
        if why == "they replied STOP":
            Ambassador.objects.filter(pk=real.pk).update(sms_opt_out=True)
        self._open()
        refused = QuoSendError("no", status=402)
        texts, emails = self._run(
            text="id" if why == "they replied STOP" else refused, email=True
        )
        numbers = [to for to, _ in texts]
        assert real.user.email in emails
        assert not [address for address in emails if "walkup" in address]
        assert numbers.count("+15125550101") == (0 if why == "they replied STOP" else 1)

    def test_the_dropper_and_the_booked_are_not_offered_it_on_another_profile(self):
        row = self._open()
        dropper = self._person("512-555-0101")
        OpenShift.objects.filter(pk=row.pk).update(released_by=dropper.user)
        self._person("512-555-0102", on=row.event.pk)
        assert [to for to, _ in self._run()[0]] == ["+15125550103"]

    def test_a_person_whose_login_was_removed_is_not_offered_it(self):
        self._open()
        self._person("512-555-0109", active=False)
        assert "+15125550109" not in [to for to, _ in self._run()[0]]

    def test_two_people_without_a_phone_each_get_the_email(self):
        self._open()
        self._person("")
        self._person("")
        texts, emails = self._run()
        assert (len(texts), len(emails)) == (3, 2)

    @pytest.mark.parametrize("change", ["taken", "called off", "night"])
    def test_offers_stop_when_the_shift_is_gone_or_night_begins(self, change):
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        clock = [datetime(2026, 12, 28, 20, 59, tzinfo=CENTRAL)]
        row = self._open(starts_in=timedelta(hours=14), now=clock[0])
        cancelled = self.create_event_status(
            name="Cancelled", tenant=self.tenant, slug="cancelled"
        )

        def first_text(count):
            if change == "taken":
                OpenShift.objects.filter(pk=row.pk).update(claimed_at=clock[0])
            elif change == "called off":
                Event.objects.filter(pk=row.event.pk).update(status=cancelled)
            else:
                clock[0] += timedelta(minutes=2)
            return "id"

        with patch(
            "ambassadors.management.commands.send_open_shift_alerts.timezone.now",
            side_effect=lambda: clock[0],
        ):
            texts, _ = self._run(text=first_text, now="as patched")
        assert len(texts) == 1
        row.refresh_from_db()
        assert row.notified_at is None
        if change == "night":
            morning = clock[0] + timedelta(hours=11)
            assert len(self._run(now=morning)[0]) == 2

    def test_a_run_that_takes_too_long_leaves_the_rest_for_the_next(self):
        row = self._open()
        clock = [0]

        def slow(count):
            clock[0] += 150
            return "id"

        with patch(
            "ambassadors.management.commands.send_open_shift_alerts.time.monotonic",
            side_effect=lambda: clock[0],
        ):
            assert len(self._run(text=slow)[0]) == 2
        assert "Out of time" in self.log.getvalue()
        row.refresh_from_db()
        assert row.notified_at is None
        assert len(self._run()[0]) == 1

    def test_a_called_off_shift_is_offered_to_nobody(self):
        status = self.create_event_status(
            name="Cancelled", tenant=self.tenant, slug="cancelled"
        )
        row = self._open(status=status)
        assert self._run() == ([], [])
        row.refresh_from_db()
        assert row.notified_at is None
        # Put back on the schedule: offered after all.
        Event.objects.filter(pk=row.event_id).update(status=None)
        assert len(self._run()[0]) == 3

    @pytest.mark.parametrize(
        "quiet, hour, starts_in, texts",
        [
            (True, 23, 12, 0),  # late evening: wait
            (True, 7, 12, 0),
            (True, 8, 12, 3),
            (True, 20, 12, 3),
            (True, 21, 14, 0),
            (True, 23, 2, 3),  # starts in two hours: send now
            (True, 23, 3, 3),  # exactly three hours: still now
            (True, 22, 9, 0),  # 7:30 AM shift: from 4:30 AM
            (True, 5, 5, 0),  # 10:30 AM shift: from 7:30 AM
            (True, 7, 3, 3),
            (False, 23, 12, 3),  # the setting is off
        ],
    )
    def test_quiet_hours(self, quiet, hour, starts_in, texts):
        self.settings.TEXT_QUIET_HOURS_ENABLED = quiet
        now = datetime(2026, 12, 28, hour, 30, tzinfo=CENTRAL)
        row = self._open(starts_in=timedelta(hours=starts_in), now=now)
        assert len(self._run(now=now)[0]) == texts
        row.refresh_from_db()
        assert (row.notified_at is not None) == bool(texts)

    def test_an_alert_held_overnight_goes_out_in_the_morning(self):
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        night = datetime(2026, 12, 28, 23, 0, tzinfo=CENTRAL)
        self._open(starts_in=timedelta(hours=18), now=night)
        assert self._run(now=night) == ([], [])
        assert len(self._run(now=night + timedelta(hours=9))[0]) == 3
        assert self._run(now=night + timedelta(hours=9, minutes=10)) == ([], [])

    def test_an_early_shift_is_offered_three_hours_before_it_starts(self):
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        night = datetime(2026, 12, 28, 22, 0, tzinfo=CENTRAL)
        self._open(starts_in=timedelta(hours=9), now=night)  # 7 AM
        assert self._run(now=night) == ([], [])
        assert self._run(now=night + timedelta(hours=5, minutes=50)) == ([], [])
        assert len(self._run(now=night + timedelta(hours=6))[0]) == 3

    def test_quiet_hours_go_by_the_clock_where_the_shift_is(self):
        """9:30 PM in Chicago is 7:30 PM in Los Angeles."""
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        now = datetime(2026, 12, 28, 21, 30, tzinfo=CENTRAL)
        self._open(starts_in=timedelta(hours=14), now=now)
        assert self._run(now=now) == ([], [])
        zone = TimeZone.objects.create(name="America/Los_Angeles", code="", offset=-480)
        self._open(starts_in=timedelta(hours=14), now=now, timezone=zone)
        assert len(self._run(now=now)[0]) == 3

    def test_quiet_hours_go_by_the_state_when_there_is_no_time_zone(self):
        """A walk-in event has a state only."""
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        now = datetime(2026, 12, 28, 20, 30, tzinfo=CENTRAL)  # 9:30 PM in New York
        for code, texts in (("NY", 0), ("IL", 3)):
            state = State.objects.create(
                name=code, code=code, created_by=self.get_system_user()
            )
            self._open(starts_in=timedelta(hours=14), now=now, state=state, timezone=None)
            assert len(self._run(now=now)[0]) == texts, code

    @pytest.mark.parametrize(("hour", "texts"), [(9, 0), (10, 3), (19, 3), (20, 0)])
    def test_an_offer_from_nowhere_known_waits_until_it_is_day_on_both_coasts(self, hour, texts):
        self.settings.TEXT_QUIET_HOURS_ENABLED = True
        now = datetime(2026, 12, 28, hour, 30, tzinfo=CENTRAL)
        self._open(starts_in=timedelta(hours=14), now=now, timezone=None)
        assert len(self._run(now=now)[0]) == texts

    def test_quiet_hours_are_off_by_default_and_on_for_the_live_server(self):
        from django.conf import settings as real

        assert real.TEXT_QUIET_HOURS_ENABLED is False
        deploy = real.BASE_DIR / ".github" / "workflows" / "deploy-cloud-run.yml"
        assert '"TEXT_QUIET_HOURS_ENABLED": "true",' in deploy.read_text()
