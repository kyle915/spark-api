"""Resend command + thread notify must send when Cloud Tasks is unset."""

import io
import threading
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from jobs.tests.base import JobsGraphQLTestCase
from recaps import models as recap_models
from recaps.management.commands.resend_recap_approved_since import (
    approved_recaps_since,
    parse_since,
)
from recaps.mutation_parts.notify import (
    _kick_recap_approved_notify,
    _notify_recap_approved_to_rmm_or_clients,
    _thread_recap_approved_notify,
)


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
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send"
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
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send"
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
                        "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send"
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
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send"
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
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send",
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

    def test_one_send_succeeding_stamps_so_nobody_is_mailed_twice(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Partial"
        )
        outcomes = iter([RuntimeError("bounced"), True])

        def flaky():
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        mock_send = self._notify(
            recap,
            recipients=[("a@client.com", "A"), ("b@client.com", "B")],
            send=flaky,
        )
        assert mock_send.call_count == 2
        assert recap.client_notified_at is not None

    def test_no_recipients_is_still_stamped_without_sending(self):
        recap = self._make_recap(
            approved=True, updated_at=timezone.now(), name="Nobody"
        )
        mock_send = self._notify(recap, recipients=[], send=None)
        mock_send.assert_not_called()
        assert recap.client_notified_at is not None

    # --- an email the provider does not take --------------------------------
    #
    # Outside a queue, ``send`` does not raise when the provider refuses the
    # message: it answers False.

    @pytest.mark.parametrize(
        "answers, stamped, outcome",
        [
            ([False, False], False, False),
            ([False, None], False, False),
            ([False, True], True, True),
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
                return_value=([("a@client.com", "A"), ("b@client.com", "B")], None),
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send",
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

    @override_settings(MAIL_DRIVER="resend")
    def test_a_later_try_is_the_same_email_and_another_copy_is_not(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Same")
        people = [("a@client.com", "A"), ("b@client.com", "B")]
        keys: list[str] = []

        def provider(answer):
            def send(params, options):
                keys.append(options["idempotency_key"])
                return answer

            return patch("utils.mailer.resend.Emails.send", side_effect=send)

        def notify(**asked):
            with patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=(people, None),
            ):
                return async_to_sync(_notify_recap_approved_to_rmm_or_clients)(
                    recap, html_only=True, **asked
                )

        with provider({}):
            assert notify() is False
        with provider({"id": "sent-1"}):
            assert notify() is True
        first, later = keys[:2], keys[2:]
        assert first == later and len(set(first)) == 2

        type(recap).objects.filter(pk=recap.pk).update(client_notified_at=None)
        recap.refresh_from_db()
        with provider({"id": "sent-2"}):
            assert notify(again=True) is True
        assert not set(keys[4:]) & set(first)

    def test_the_command_does_not_count_a_refused_recap_as_sent(self):
        recap = self._make_recap(approved=True, updated_at=timezone.now(), name="Refused")
        out = io.StringIO()
        with (
            patch(
                "recaps.mutation_parts.notify._collect_recap_approved_recipients",
                return_value=([("a@client.com", "A")], None),
            ),
            patch(
                "recaps.mutation_parts.notify.RecapApprovedNotificationMailer.send",
                return_value=False,
            ),
        ):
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
