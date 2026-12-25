"""Resend command + thread notify must send when Cloud Tasks is unset."""

import io
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone

from jobs.tests.base import JobsGraphQLTestCase
from recaps import models as recap_models
from recaps.management.commands.resend_recap_approved_since import (
    approved_recaps_since,
    parse_since,
)
from recaps.mutation_parts.notify import (
    RECAP_READY,
    _kick_recap_approved_notify,
    _notify_recap_approved_to_rmm_or_clients,
    _send_recap_ready,
    _thread_recap_approved_notify,
    recaps_whose_email_is_missing,
)
from utils.abuse.models import AuditLogEntry
from utils.mailer import SAME_MESSAGE_FOR
from utils.send_once import not_sure
from utils.tests.db_drop import end_this_connection
from utils.tests.mail_service import mail_service, no_answer


@pytest.mark.django_db(transaction=True)
class TestResendRecapApprovedSince(JobsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.roles = self.setup_default_roles()
        self.tenant = self.create_tenant(name="LD Resend Tenant")
        self.spark_user = self.create_user(
            username="spark_resend@test.com",
            email="spark_resend@test.com",
            role=self.roles["spark_admin"],
            password="testpass123",
        )
        self.create_tenanted_user(user=self.spark_user, tenant=self.tenant)
        self.rmm_user = self.create_user(
            username="t.reed@test.com",
            email="t.reed@test.com",
            first_name="Timothy",
            role=self.roles["client"],
            password="testpass123",
        )
        self.create_tenanted_user(user=self.rmm_user, tenant=self.tenant)
        self.event = self.create_event(
            name="WI State Fair",
            tenant=self.tenant,
            address="West Allis, WI",
            rmm_asigned=self.rmm_user,
        )
        self.job_title = self.create_job_title(name="BA", tenant=self.tenant)
        self.job = self.create_job(
            name="Fair Job",
            code="RESEND-JOB-001",
            address="WI State Fair",
            event=self.event,
            job_title=self.job_title,
            tenant=self.tenant,
        )
        self.ambassador_user = self.create_user(
            username="kelsey@test.com",
            email="kelsey@test.com",
            role=self.roles["ambassador"],
            password="testpass123",
        )
        self.ambassador = self.create_ambassador(user=self.ambassador_user)
        self.create_tenanted_user(user=self.ambassador_user, tenant=self.tenant)

    def _make_recap(self, *, approved: bool, updated_at: datetime, name="Recap"):
        recap = recap_models.Recap.objects.create(
            name=name,
            approved=approved,
            event=self.event,
            job=self.job,
            ambassador=self.ambassador,
            created_by=self.spark_user,
            updated_by=self.spark_user,
        )
        recap_models.Recap.objects.filter(id=recap.id).update(updated_at=updated_at)
        recap.refresh_from_db()
        return recap

    def _make_custom(
        self, *, approved: bool, updated_at: datetime, name="Custom", tenant=None, event=None
    ):
        from events.models import EventType

        tenant = tenant or self.tenant
        event = event or self.event
        system_user = self.get_system_user()
        event_type = EventType.objects.create(
            name=f"Type {name}",
            slug=f"type-{name.lower().replace(' ', '-')}-{tenant.id}",
            tenant=tenant,
            created_by=system_user,
        )
        template = recap_models.CustomRecapTemplate.objects.create(
            name=f"Template {name}",
            event_type=event_type,
            tenant=tenant,
            created_by=system_user,
        )
        recap = recap_models.CustomRecap.objects.create(
            name=name,
            approved=approved,
            event=event,
            tenant=tenant,
            custom_recap_template=template,
            created_by=self.spark_user,
        )
        recap_models.CustomRecap.objects.filter(id=recap.id).update(
            updated_at=updated_at
        )
        recap.refresh_from_db()
        return recap

    def test_parse_since_is_midnight_pacific(self):
        since = parse_since("2026-08-15")
        assert since.tzinfo == ZoneInfo("America/Los_Angeles")
        assert since.isoformat().startswith("2026-08-15T00:00:00")

    def test_window_includes_approved_updated_since(self):
        since = parse_since("2026-08-15")
        in_window = since + timedelta(hours=18)
        too_old = since - timedelta(days=2)
        kept = self._make_recap(approved=True, updated_at=in_window, name="In")
        self._make_recap(approved=True, updated_at=too_old, name="Old")
        self._make_recap(approved=False, updated_at=in_window, name="Draft")
        rows = list(approved_recaps_since(since, kind="legacy"))
        assert [r.id for _k, r in rows] == [kept.id]

    def test_dry_run_counts_and_does_not_send(self):
        since = parse_since("2026-08-15")
        self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="Legacy"
        )
        self._make_custom(
            approved=True, updated_at=since + timedelta(hours=2), name="Custom"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--dry-run",
                stdout=out,
            )
        send.assert_not_called()
        text = out.getvalue()
        assert "recaps=2" in text
        assert "unique_to=" in text
        assert "dry_run=True" in text

    def test_send_uses_thread_notify_once_per_recap(self):
        since = parse_since("2026-08-15")
        recap = self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="Send me"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                stdout=out,
            )
        send.assert_called_once_with(recap.id, "legacy", html_only=False)
        assert "sent=1" in out.getvalue()

    def test_html_only_skips_pdf_path(self):
        since = parse_since("2026-08-15")
        recap = self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="HTML"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--html-only",
                stdout=out,
            )
        send.assert_called_once_with(recap.id, "legacy", html_only=True)
        assert "html_only=True" in out.getvalue()

    def test_girl_beer_is_classified_not_sent_on_dry_run(self):
        since = parse_since("2026-08-15")
        gb_tenant = self.create_tenant(name="Girl Beer", slug="girl-beer")
        gb_event = self.create_event(
            name="GB Demo", tenant=gb_tenant, address="Austin, TX"
        )
        gb = self._make_custom(
            approved=True,
            updated_at=since + timedelta(hours=1),
            name="GB Custom",
            tenant=gb_tenant,
            event=gb_event,
        )
        ld = self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="LD"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--dry-run",
                stdout=out,
            )
        send.assert_not_called()
        text = out.getvalue()
        assert f"custom #{gb.id}" in text
        assert "action=mark-girl-beer" in text
        assert f"legacy #{ld.id}" in text
        assert "action=send" in text
        assert "girl_beer=1" in text
        gb.refresh_from_db()
        assert gb.client_notified_at is None

    def test_mark_girl_beer_stamps_without_smtp(self):
        since = parse_since("2026-08-15")
        gb_tenant = self.create_tenant(name="Girl Beer", slug="girl-beer")
        gb_event = self.create_event(
            name="GB Demo 2", tenant=gb_tenant, address="Austin, TX"
        )
        gb = self._make_custom(
            approved=True,
            updated_at=since + timedelta(hours=1),
            name="GB Stamp",
            tenant=gb_tenant,
            event=gb_event,
        )
        ld = self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="LD keep"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--mark-girl-beer",
                stdout=out,
            )
        send.assert_not_called()
        gb.refresh_from_db()
        ld.refresh_from_db()
        assert gb.client_notified_at is not None
        assert ld.client_notified_at is None
        assert "marked_gb=1" in out.getvalue()
        assert "sent=0" in out.getvalue()

    def test_after_id_and_exclude_id_resume(self):
        since = parse_since("2026-08-15")
        first = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=1), name="First"
        )
        second = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=2), name="Second"
        )
        third = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=3), name="Third"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--kind=custom",
                f"--after-id={first.id}",
                f"--exclude-id={third.id}",
                stdout=out,
            )
        send.assert_called_once_with(second.id, "custom", html_only=False)
        text = out.getvalue()
        assert f"custom #{first.id} " not in text
        assert f"after_id={first.id}" in text

    def test_force_requires_recap_id(self):
        out = io.StringIO()
        with pytest.raises(CommandError, match="--force requires --recap-id"):
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--force",
                stdout=out,
            )

    def test_force_resends_already_notified(self):
        since = parse_since("2026-08-15")
        recap = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=1), name="StalePDF"
        )
        recap_models.CustomRecap.objects.filter(id=recap.id).update(
            client_notified_at=since + timedelta(hours=2)
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                f"--recap-id={recap.id}",
                "--kind=custom",
                "--force",
                stdout=out,
            )
        send.assert_called_once_with(recap.id, "custom", html_only=False, again=True)
        text = out.getvalue()
        assert "force-resend" in text
        assert "force_cleared=1" in text
        assert "sent=1" in text

    def test_already_notified_is_skipped(self):
        since = parse_since("2026-08-15")
        recap = self._make_recap(
            approved=True, updated_at=since + timedelta(hours=1), name="Done"
        )
        recap_models.Recap.objects.filter(id=recap.id).update(
            client_notified_at=since + timedelta(hours=2)
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                stdout=out,
            )
        send.assert_not_called()
        assert "skip-notified" in out.getvalue()
        assert "sent=0" in out.getvalue()

    def test_mark_notified_stamps_without_smtp(self):
        since = parse_since("2026-08-15")
        recap = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=1), name="Prior"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--kind=custom",
                f"--through-id={recap.id}",
                "--mark-notified",
                stdout=out,
            )
        send.assert_not_called()
        recap.refresh_from_db()
        assert recap.client_notified_at is not None
        assert "marked_sent=1" in out.getvalue()

    def test_limit_sends_a_chunk(self):
        since = parse_since("2026-08-15")
        a = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=1), name="A"
        )
        b = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=2), name="B"
        )
        out = io.StringIO()
        with patch(
            "recaps.mutation_parts.notify._thread_recap_approved_notify"
        ) as send:
            call_command(
                "resend_recap_approved_since",
                "--since=2026-08-15",
                "--kind=custom",
                "--limit=1",
                stdout=out,
            )
        send.assert_called_once_with(a.id, "custom", html_only=False)
        assert "send_batch=1" in out.getvalue()
        assert b.id != a.id

    def test_thread_notify_girl_beer_skips_smtp(self):
        gb_tenant = self.create_tenant(name="Girl Beer", slug="girl-beer")
        gb_event = self.create_event(
            name="GB Event", tenant=gb_tenant, address="Austin, TX"
        )
        recap = recap_models.Recap.objects.create(
            name="GB Recap",
            approved=True,
            event=gb_event,
            created_by=self.spark_user,
            updated_by=self.spark_user,
        )
        with (
            patch(
                "recaps.mutation_parts.notify._ensure_recap_pdf_for_notify",
                new_callable=AsyncMock,
            ) as ensure_pdf,
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now"
            ) as mock_send,
        ):
            _thread_recap_approved_notify(recap.id, "legacy")
        mock_send.assert_not_called()
        ensure_pdf.assert_not_called()
        recap.refresh_from_db()
        assert recap.client_notified_at is not None

    def test_thread_notify_sends_and_does_not_crash(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Thread recap"
        )
        with (
            patch(
                "recaps.mutation_parts.notify._ensure_recap_pdf_for_notify",
                new_callable=AsyncMock,
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now"
            ) as mock_send,
        ):
            _thread_recap_approved_notify(recap.id, "legacy")
        assert mock_send.called
        recap.refresh_from_db()
        assert recap.client_notified_at is not None

    def test_thread_notify_from_worker_thread_does_not_raise(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Worker recap"
        )
        errors: list[BaseException] = []
        done = threading.Event()

        def _run():
            try:
                with (
                    patch(
                        "recaps.mutation_parts.notify._ensure_recap_pdf_for_notify",
                        new_callable=AsyncMock,
                    ),
                    patch(
                        "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now"
                    ),
                ):
                    _thread_recap_approved_notify(recap.id, "legacy")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                done.set()

        threading.Thread(target=_run).start()
        assert done.wait(timeout=10)
        assert errors == []

    def test_kick_from_async_does_not_hit_sync_orm(self):
        since = parse_since("2026-08-15")
        recap = self._make_custom(
            approved=True, updated_at=since + timedelta(hours=1), name="Async kick"
        )
        recap = recap_models.CustomRecap.objects.get(pk=recap.pk)
        with (
            patch(
                "recaps.mutation_parts.notify.enqueue",
                return_value=False,
            ),
            patch(
                "recaps.mutation_parts.notify._ensure_recap_pdf_for_notify",
                new_callable=AsyncMock,
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now"
            ) as mock_send,
        ):
            async_to_sync(_kick_recap_approved_notify)(recap, "custom")
        assert mock_send.called

    # --- client_notified_at means "someone actually got the email" --------

    def _notify(self, recap, *, recipients, send):
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(recipients, None),
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now",
                side_effect=send,
            ) as mock_send,
        ):
            async_to_sync(_notify_recap_approved_to_rmm_or_clients)(
                recap, html_only=True
            )
        recap.refresh_from_db()
        return mock_send

    def test_every_send_failing_leaves_the_recap_unstamped_for_a_retry(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Outage"
        )
        recipients = [("a@client.com", "A"), ("b@client.com", "B")]

        def outage():
            raise RuntimeError("mail provider is down")

        with patch("recaps.mutation_parts.notify.logger") as log:
            mock_send = self._notify(recap, recipients=recipients, send=outage)
        assert mock_send.call_count == 2
        assert recap.client_notified_at is None
        assert log.error.called

        # The provider is back: the same recap now goes out and is stamped.
        mock_send = self._notify(recap, recipients=recipients, send=None)
        assert mock_send.call_count == 2
        assert recap.client_notified_at is not None

    def test_a_person_who_was_missed_is_the_only_one_emailed_the_next_time(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Partial"
        )
        people = [("a@client.com", "A"), ("b@client.com", "B")]
        outcomes = iter([RuntimeError("bounced"), True])

        def flaky():
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        assert self._notify(recap, recipients=people, send=flaky).call_count == 2
        assert recap.client_notified_at is None

        assert self._notify(recap, recipients=people, send=None).call_count == 1
        assert recap.client_notified_at is not None

    def test_no_recipients_is_still_stamped_without_sending(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Nobody"
        )
        mock_send = self._notify(recap, recipients=[], send=None)
        mock_send.assert_not_called()
        assert recap.client_notified_at is not None

    # --- an email the provider does not take --------------------------------

    @pytest.mark.parametrize(
        "answers, stamped, outcome",
        [
            ([False, False], False, False),
            ([False, None], False, False),
            ([False, True], False, False),
            ([True, None], True, True),
            # Everyone muted this email or is suppressed: nothing to try again.
            ([None, None], True, None),
        ],
    )
    def test_what_the_provider_answered_decides_whether_it_was_sent(
        self, answers, stamped, outcome
    ):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Answers")
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(self.PEOPLE, None),
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now",
                side_effect=answers,
            ),
            patch("recaps.mutation_parts.notify.logger") as log,
        ):
            result = async_to_sync(_notify_recap_approved_to_rmm_or_clients)(
                recap, html_only=True
            )
        recap.refresh_from_db()
        assert result is outcome
        assert (recap.client_notified_at is not None) is stamped
        # Staff hear of every refusal, and the line names nobody.
        assert log.error.called is (False in answers)
        assert "client.com" not in str(log.error.call_args_list)

    PEOPLE = [("a@client.com", "A"), ("b@client.com", "B")]

    def _hand_over(self, recap, **asked):
        """One run, through the real mail code. The link in the email is signed
        with the time, so no two runs write the same words."""
        recap = type(recap).objects.get(pk=recap.pk)
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(self.PEOPLE, None),
            ),
            patch(
                "recaps.recap_tokens.make_recap_token",
                return_value=uuid4().hex,
            ),
        ):
            return async_to_sync(_notify_recap_approved_to_rmm_or_clients)(
                recap, html_only=True, **asked
            )

    def test_a_refused_email_is_a_new_one_the_next_time(self):
        """The mail service may keep its no under the old key: then a second try
        under that key would never arrive."""
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="No")
        with mail_service() as mail:
            mail.refuses = True
            assert self._hand_over(recap) is False
            refused = set(mail.asked)
            mail.refuses = False
            assert self._hand_over(recap) is True
            assert not refused & set(mail.asked[2:])
            assert sorted(mail.to()) == ["a@client.com", "b@client.com"]
            # It is stamped now, and a third run sends nothing.
            assert self._hand_over(recap) is None
            assert len(mail.inbox) == 2

    @pytest.mark.parametrize("takes_it", [True, False])
    def test_an_email_without_an_answer_arrives_once(self, takes_it):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Lost")
        with mail_service() as mail:
            mail.down, mail.takes_it = True, takes_it
            assert self._hand_over(recap) is False
            mail.down = False
            assert self._hand_over(recap) is True
            assert sorted(mail.to()) == ["a@client.com", "b@client.com"]

    def test_a_refusal_after_a_lost_answer_still_cannot_send_a_second_copy(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Both")
        with mail_service() as mail:
            mail.down = mail.takes_it = True
            assert self._hand_over(recap) is False
            mail.down, mail.refuses = False, True
            assert self._hand_over(recap) is False
            mail.refuses = False
            assert self._hand_over(recap) is True
            assert sorted(mail.to()) == ["a@client.com", "b@client.com"]

    def test_a_run_that_is_cut_off_leaves_nobody_out_and_mails_nobody_twice(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Cut")
        for sent_first in (False, True):
            type(recap).objects.filter(pk=recap.pk).update(client_notified_at=None)
            AuditLogEntry.objects.filter(kind=RECAP_READY).delete()
            with mail_service() as mail:
                real = mail.send

                def cut_off(params, options, sent_first=sent_first, real=real):
                    if sent_first:
                        real(params, options)
                    raise SystemExit

                with (
                    patch("utils.mailer.resend.Emails.send", side_effect=cut_off),
                    pytest.raises(SystemExit),
                ):
                    self._hand_over(recap)
                assert self._hand_over(recap) is True
                assert sorted(mail.to()) == ["a@client.com", "b@client.com"]

    def test_staff_can_send_another_copy_and_a_lost_answer_does_not_add_a_third(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Copy")

        def cleared():
            type(recap).objects.filter(pk=recap.pk).update(client_notified_at=None)

        with mail_service() as mail:
            assert self._hand_over(recap) is True
            cleared()
            # Not asked for: they have it already.
            assert self._hand_over(recap) is True
            assert len(mail.inbox) == 2

            cleared()
            mail.down = mail.takes_it = True
            assert self._hand_over(recap, again=True) is False
            mail.down = False
            assert self._hand_over(recap) is True
            assert len(mail.inbox) == 4

    def test_an_email_nobody_knows_about_is_left_to_staff_after_a_day(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Day")
        with mail_service() as mail:
            mail.down = mail.takes_it = True
            assert self._hand_over(recap) is False
            mail.down = False
            later = timezone.now() + SAME_MESSAGE_FOR + timedelta(minutes=5)
            with (
                patch("utils.send_once.timezone.now", return_value=later),
                patch("utils.send_once.logger") as log,
            ):
                # Not sent as far as anybody knows, so it must not pass for sent.
                assert self._hand_over(recap) is False
                assert self._hand_over(recap) is False
            assert len(mail.inbox) == 2
            assert log.error.call_count == 2
            assert "client.com" not in str(log.error.call_args_list)
        recap.refresh_from_db()
        assert recap.client_notified_at is None
        assert recaps_whose_email_is_missing() == [f"legacy recap={recap.pk}"]

    def test_the_command_names_every_recap_nobody_knows_about(self):
        recaps = [
            self._make_recap(approved=True, updated_at=timezone.now(), name=f"Unknown {n}")
            for n in range(3)
        ]
        with mail_service() as mail:
            mail.down = True
            for recap in recaps:
                assert self._hand_over(recap) is False
            mail.down = False
            out = io.StringIO()
            later = timezone.now() + SAME_MESSAGE_FOR + timedelta(hours=1)
            with (
                patch("utils.send_once.timezone.now", return_value=later),
                patch(
                    "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                    return_value=(self.PEOPLE, None),
                ),
                pytest.raises(CommandError, match="send the others the link by hand") as failed,
            ):
                call_command(
                    "resend_recap_approved_since",
                    since=(timezone.now() - timedelta(days=2)).date().isoformat(),
                    html_only=True,
                    stdout=out,
                )
            assert mail.inbox == []
        listed = out.getvalue().split("Did not go out to everybody: ")[1]
        for recap in recaps:
            assert f"legacy #{recap.id}" in str(failed.value)
            assert f"legacy #{recap.id}" in listed

    def test_the_command_does_not_count_a_refused_recap_as_sent(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Refused")
        out = io.StringIO()
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(self.PEOPLE, None),
            ),
            mail_service() as mail,
            pytest.raises(CommandError, match=f"without --force.*legacy #{recap.id}$"),
        ):
            mail.refuses = True
            call_command(
                "resend_recap_approved_since",
                since=(timezone.now() - timedelta(days=2)).date().isoformat(),
                recap_id=recap.id,
                html_only=True,
                stdout=out,
            )
        recap.refresh_from_db()
        assert " sent=0 failed=1 " in out.getvalue()
        assert recap.client_notified_at is None

    def test_a_forced_copy_asks_which_recap_when_two_have_the_number(self):
        custom = self._make_recap(approved=True, updated_at=timezone.now(), name="Custom")
        other = {recap_models.Recap: recap_models.CustomRecap}.get(
            type(custom), recap_models.Recap
        )
        twin = other(name="Twin", approved=True, event=custom.event)
        twin.pk = custom.pk
        with (
            patch(
                "recaps.management.commands.resend_recap_approved_since.approved_recaps_since",
                return_value=[("legacy", custom), ("custom", twin)],
            ),
            patch(
                "recaps.mutation_parts.notify._thread_recap_approved_notify"
            ) as send,
            pytest.raises(CommandError, match="--kind"),
        ):
            call_command(
                "resend_recap_approved_since",
                since="2026-12-01",
                recap_id=custom.pk,
                force=True,
            )
        send.assert_not_called()

    def test_every_recap_and_every_copy_is_an_email_of_its_own(self):
        """The mail service takes a known key for an email that it already has:
        whoever shares one with somebody else's recap would get nothing."""
        now = timezone.now()
        legacy = self._make_recap(approved=True, updated_at=now, name="One")
        recaps: list[recap_models.Recap | recap_models.CustomRecap] = [
            legacy,
            self._make_recap(approved=True, updated_at=now, name="Two"),
        ]
        twin = self._make_custom(approved=True, updated_at=now, name="Same number")
        recap_models.CustomRecap.objects.filter(pk=twin.pk).update(id=legacy.pk)
        recaps.append(recap_models.CustomRecap.objects.get(pk=legacy.pk))
        with mail_service() as mail:
            for recap in recaps:
                assert self._hand_over(recap) is True
            assert len(mail.inbox) == len(set(mail.asked)) == 6
            for _copy in range(2):
                recap_models.Recap.objects.filter(pk=legacy.pk).update(client_notified_at=None)
                assert self._hand_over(legacy, again=True) is True
            assert len(mail.inbox) == len(set(mail.asked)) == 10

    def test_the_command_sends_another_copy_when_staff_ask_for_one(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Again")
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(self.PEOPLE, None),
            ),
            mail_service() as mail,
        ):
            for asked, emails in (({}, 2), ({}, 2), ({"force": True}, 4)):
                call_command(
                    "resend_recap_approved_since",
                    since=(timezone.now() - timedelta(days=2)).date().isoformat(),
                    recap_id=recap.id,
                    html_only=True,
                    stdout=io.StringIO(),
                    **asked,
                )
                assert len(mail.inbox) == emails

    def test_a_silent_mail_service_does_not_use_up_the_time_of_the_queue(self):
        """The queue hangs up after ten minutes, and then nothing is tried later."""
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Slow")
        people = [(f"p{n}@client.com", "P") for n in range(9)]
        clock = [0.0]

        def slow(answer):
            def send():
                clock[0] += 94
                if answer is None:
                    raise TimeoutError
                return answer

            return send

        with patch(
            "recaps.mutation_parts.notify.time.monotonic", side_effect=lambda: clock[0]
        ):
            first = self._notify(recap, recipients=people, send=slow(None))
            assert first.call_count == 4
            assert recap.client_notified_at is None
            clock[0] = 0
            # Slow, but it answers: whoever is left is emailed by the next run.
            assert self._notify(recap, recipients=people, send=slow(True)).call_count == 4
            assert recap.client_notified_at is None
            clock[0] = 0
            assert self._notify(recap, recipients=people, send=slow(True)).call_count == 4
            assert recap.client_notified_at is None
            clock[0] = 0
            assert self._notify(recap, recipients=people, send=slow(True)).call_count == 1
            assert recap.client_notified_at is not None

    @pytest.mark.parametrize("pdf_breaks", [True, False])
    def test_without_the_queue_a_missed_email_is_still_tried_later(self, pdf_breaks):
        recap = self._make_custom(approved=True, updated_at=timezone.now(), name="No queue")
        recap = recap_models.CustomRecap.objects.get(pk=recap.pk)
        with (
            patch("recaps.mutation_parts.notify.enqueue", return_value=False),
            patch("utils.cloud_tasks.enqueue", return_value=True) as later,
            patch(
                "recaps.mutation_parts.notify._ensure_recap_pdf_for_notify",
                AsyncMock(side_effect=RuntimeError("no memory") if pdf_breaks else None),
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send_now",
                return_value=False,
            ),
        ):
            async_to_sync(_kick_recap_approved_notify)(recap, "custom")
        path, body = later.call_args.args
        assert path == "/api/tasks/recap-approved-notify"
        assert body == {
            "recap_id": recap.pk, "recap_kind": "custom", "html_only": False, "tries": 1,
        }
        assert later.call_args.kwargs == {"schedule_delay_seconds": 600}

    def test_the_list_of_recaps_whose_email_is_missing(self):
        now = timezone.now()
        make = {"legacy": self._make_recap, "custom": self._make_custom}
        recaps = {
            name: make[kind](approved=True, updated_at=now, name=name)
            for name, kind in [
                ("refused", "legacy"), ("refused too", "custom"), ("taken back", "legacy"),
                ("sent later", "custom"), ("long ago", "legacy"),
            ]
        }
        with mail_service() as mail:
            mail.refuses = True
            for recap in recaps.values():
                assert self._hand_over(recap) is False
            mail.refuses = False
            assert self._hand_over(recaps["sent later"]) is True
        recap_models.Recap.objects.filter(pk=recaps["taken back"].pk).update(approved=False)
        AuditLogEntry.objects.filter(
            operation__startswith=f"Recap:{recaps['long ago'].pk}:"
        ).update(created_at=now - timedelta(days=3))
        assert recaps_whose_email_is_missing() == [
            f"legacy recap={recaps['refused'].pk}",
            f"custom recap={recaps['refused too'].pk}",
        ]

    def test_a_run_that_is_cut_off_before_it_sends_leaves_nobody_out(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Early")
        with mail_service() as mail:
            with (
                patch("utils.send_once.not_sure", side_effect=SystemExit),
                pytest.raises(SystemExit),
            ):
                self._hand_over(recap)
            assert mail.asked == []
            assert self._hand_over(recap) is True
            assert sorted(mail.to()) == ["a@client.com", "b@client.com"]

    def _send_to(self, recap, send, email="a@client.com"):
        return _send_recap_ready(MagicMock(send_now=send), recap, email)

    def _not_sent_again(self, recap, email="a@client.com"):
        again = MagicMock()
        assert self._send_to(recap, again, email) is True
        again.assert_not_called()

    def test_a_refusal_does_not_hide_that_another_run_sent_it(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Two runs")

        def another_run_is_faster():
            assert self._send_to(recap, lambda: True) is True
            return False

        assert self._send_to(recap, another_run_is_faster) is False
        self._not_sent_again(recap)

    def test_a_refusal_does_not_hide_that_another_run_got_no_answer(self):
        """That other email may have arrived, so the next try must be the same
        one. As a new email it would be a second copy."""
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Overlap")
        waiting, answered = threading.Event(), threading.Event()
        outcomes = {}

        def refused_late():
            waiting.set()
            assert answered.wait(20)
            return False

        def first_run():
            try:
                outcomes["first"] = self._send_to(recap, refused_late)
            finally:
                connection.close()

        def second_run():
            try:
                assert waiting.wait(20)
                outcomes["second"] = self._send_to(recap, MagicMock(side_effect=no_answer()))
            finally:
                connection.close()
                answered.set()

        runs = [threading.Thread(target=run) for run in (first_run, second_run)]
        for run in runs:
            run.start()
        for run in runs:
            run.join(30)
        assert outcomes == {"first": False, "second": False}
        entry = AuditLogEntry.objects.get(kind=RECAP_READY)
        message = entry.params["message"]
        assert (entry.success, "unsure_since" in entry.params) == (False, True)
        assert self._send_to(recap, lambda: True) is True
        entry.refresh_from_db()
        assert (entry.success, entry.params["message"]) == (True, message)

    def test_a_second_run_waits_until_the_first_has_written_both(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Both")
        between, outcomes = threading.Event(), {}

        def slow_not_sure(entry):
            if threading.current_thread().name == "first":
                between.set()
                time.sleep(0.5)
            not_sure(entry)

        def run(accepted):
            def go():
                try:
                    if threading.current_thread().name == "second":
                        assert between.wait(20)
                    outcomes[threading.current_thread().name] = self._send_to(
                        recap, lambda: accepted
                    )
                finally:
                    connection.close()

            return go

        with patch("utils.send_once.not_sure", side_effect=slow_not_sure):
            runs = [
                threading.Thread(target=run(False), name="first"),
                threading.Thread(target=run(True), name="second"),
            ]
            for thread in runs:
                thread.start()
            for thread in runs:
                thread.join(30)
        # Without waiting, the second run reads "sent" and nobody is emailed.
        assert outcomes == {"first": False, "second": True}

    def test_the_same_address_in_other_letters_is_the_same_person(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Letters")
        assert self._send_to(recap, lambda: True, "A@Client.com") is True
        self._not_sent_again(recap, " a@client.com ")

    def test_what_happened_is_written_down_when_the_database_drops_meanwhile(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Drop")

        def answers(accepted):
            end_this_connection()
            return accepted

        assert self._send_to(recap, lambda: answers(False)) is False
        refused = AuditLogEntry.objects.get(kind=RECAP_READY)
        assert (refused.success, refused.detail) == (False, "Not accepted.")
        assert self._send_to(recap, lambda: answers(True)) is True
        self._not_sent_again(recap)

    def test_a_placeholder_address_is_not_tried_again_but_leaves_a_line(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Example")
        with patch("recaps.mutation_parts.notify.logger") as log:
            outcome = self._send_to(
                recap, MagicMock(side_effect=ValueError("use another domain than example.com"))
            )
        assert outcome is None
        assert "placeholder" in log.warning.call_args.args[0]
        assert "client.com" not in str(log.warning.call_args)
