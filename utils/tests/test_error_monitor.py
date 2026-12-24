"""Backend error monitor: log records become BackendErrorEvent rows, alerts
throttle per signature, expected GraphQL denials stay quiet, and a Resend
send with no id logs at ERROR (feeding the monitor)."""
import inspect
import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management.base import CommandError
from django.db.models import F
from django.http import JsonResponse
from django.test import Client, override_settings
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from graphql import GraphQLError as CoreGraphQLError

from digest.models import BackendErrorEvent
from digest.urls import _heartbeat
from utils.db import run_offthread
from utils.error_monitor import report_backend_error
from utils.tests.mail_service import mail_service


@pytest.mark.django_db(transaction=True)
class TestErrorMonitor:
    def test_handler_records_error_and_counts(self):
        # The settings LOGGING wiring already routes root ERROR records into
        # ErrorEventLogHandler — log through a plain logger and assert the
        # real production path.
        logger = logging.getLogger("spark.test.monitor")
        logger.error("boom %s", 1)
        logger.error("boom %s", 2)
        row = BackendErrorEvent.objects.get()
        assert row.signature.startswith("spark.test.monitor:")
        assert row.count == 2
        assert "boom 2" in row.message  # latest message wins

    def test_alert_throttles_per_signature(self, settings):
        settings.BACKEND_ERROR_ALERTS_ENABLED = True
        settings.BACKEND_ERROR_ALERT_EMAILS = ["kyle@igniteproductions.co"]
        with patch("utils.error_monitor._send_alert") as send:
            report_backend_error(signature="X:y", message="m1")
            report_backend_error(signature="X:y", message="m2")
        assert send.call_count == 1  # second within the hour is throttled
        assert BackendErrorEvent.objects.get(signature="X:y").count == 2

    @pytest.mark.parametrize("how", ["refuses", "down"])
    def test_an_alert_that_was_not_taken_does_not_silence_the_next_for_an_hour(
        self, settings, how
    ):
        settings.BACKEND_ERROR_ALERTS_ENABLED = True
        settings.BACKEND_ERROR_ALERT_EMAILS = ["ops@shopper-test.co"]

        def happens_after(minutes):
            BackendErrorEvent.objects.update(
                last_alerted_at=F("last_alerted_at") - timedelta(minutes=minutes)
            )
            report_backend_error(signature="X:y", message="m")
            return len(mail.asked), len(mail.inbox)

        with mail_service() as mail:
            setattr(mail, how, True)
            asked, _ = happens_after(0)
            assert asked > 0
            # A mail service in trouble is not asked again for every error.
            assert happens_after(4) == (asked, 0)
            setattr(mail, how, False)
            assert happens_after(2) == (asked + 1, 1)
            # That one arrived, so the hour counts from here.
            assert happens_after(50) == (asked + 1, 1)

    def test_an_alert_without_an_answer_arrives_once_a_day(self, settings):
        settings.BACKEND_ERROR_ALERTS_ENABLED = True
        settings.BACKEND_ERROR_ALERT_EMAILS = ["ops@shopper-test.co"]
        day = timedelta(days=1)

        def happens(times):
            for n in range(times):
                report_backend_error(signature="job:x", message=f"no {n}", notice_every=day)
            return len(mail.inbox)

        with mail_service() as mail:
            mail.down = mail.takes_it = True
            assert happens(5) == 1
            mail.down = False
            assert happens(5) == 1
            BackendErrorEvent.objects.update(last_alerted_at=timezone.now() - day)
            assert happens(5) == 2

    def test_alerts_disabled_still_records(self, settings):
        settings.BACKEND_ERROR_ALERTS_ENABLED = False
        with patch("utils.error_monitor._send_alert") as send:
            report_backend_error(signature="Q:z", message="m")
        send.assert_not_called()
        assert BackendErrorEvent.objects.filter(signature="Q:z").exists()

    def test_schema_hook_splits_expected_from_unexpected(self):
        from utils.graphql.monitored_schema import MonitoredJwtSchema

        expected = CoreGraphQLError("Event not found.")
        expected.original_error = CoreGraphQLError("Event not found.")
        crash = CoreGraphQLError("Unexpected error.")
        try:
            raise ValueError("kaput")
        except ValueError as e:
            crash.original_error = e

        with patch("utils.graphql.monitored_schema.logger.error") as err, \
             patch("utils.graphql.monitored_schema._expected_logger.info") as info:
            MonitoredJwtSchema.process_errors(None, [expected, crash])
        assert err.call_count == 1
        assert info.call_count == 1

    def test_localhost_redis_noise_is_not_recorded(self):
        before = BackendErrorEvent.objects.count()
        logger = logging.getLogger("spark.test.monitor")
        logger.error("Error 111 connecting to localhost:6379. Connection refused.")
        assert BackendErrorEvent.objects.count() == before

    def test_resend_missing_id_logs_error(self):
        from utils.mailer import Envelope, ResendMailDriver

        env_ = Envelope(subject="t", html="<p>x</p>", to_emails=["a@b.co"])
        with patch("utils.mailer.resend.Emails.send", return_value={}), \
             patch("utils.mailer.logger.error") as err:
            ResendMailDriver().send(env_)
        assert err.call_count == 1

    def test_disallowed_host_returns_400_without_recording_error_event(self):
        before = BackendErrorEvent.objects.count()
        with override_settings(ALLOWED_HOSTS=["testserver"]):
            resp = Client().get("/", HTTP_HOST="scanner.invalid")
        assert resp.status_code == 400
        assert BackendErrorEvent.objects.count() == before
        assert not BackendErrorEvent.objects.filter(
            signature__contains="DisallowedHost"
        ).exists()

    def test_django_request_and_other_security_errors_still_recorded(self):
        logging.getLogger("django.request").error("Internal Server Error: /boom")
        logging.getLogger("django.security.SuspiciousFileOperation").error(
            "Attempted access to '/etc/passwd'"
        )
        logging.getLogger("spark.test.monitor").error("genuine app failure")

        assert BackendErrorEvent.objects.filter(
            signature__startswith="django.request:"
        ).exists()
        assert BackendErrorEvent.objects.filter(
            signature__startswith="django.security.SuspiciousFileOperation:"
        ).exists()
        assert BackendErrorEvent.objects.filter(
            signature__startswith="spark.test.monitor:"
        ).exists()

    def test_django_request_500s_scope_by_route_and_cron_command_error_stays_quiet(self):
        from django.http import HttpResponseServerError
        from django.utils.log import log_response

        log_response(
            "Internal Server Error: %s",
            "/internal/cron/route-a?foo=1",
            response=HttpResponseServerError(),
        )
        log_response(
            "Internal Server Error: %s",
            "/internal/cron/route-b",
            response=HttpResponseServerError(),
        )
        assert BackendErrorEvent.objects.filter(
            signature="django.request:log_response:/internal/cron/route-a"
        ).exists()
        assert BackendErrorEvent.objects.filter(
            signature="django.request:log_response:/internal/cron/route-b"
        ).exists()

        before = BackendErrorEvent.objects.count()
        try:
            raise CommandError("Tenant not found: 'typo-slug'")
        except CommandError:
            logging.getLogger("digest.cron_views").exception("audit cron rejected")
        assert BackendErrorEvent.objects.count() == before

    @pytest.mark.parametrize(
        "job,command",
        [
            ("tag-recap-photos", "photo_library.cron.call_command"),
            ("propose-recap-retailers", "digest.cron_views.call_command"),
        ],
    )
    @pytest.mark.parametrize("error", [CommandError("no answer"), RuntimeError("boom")])
    def test_a_failing_job_emails_staff_once_a_day(self, settings, job, command, error):
        settings.INTERNAL_CRON_SECRET = "key"
        settings.BACKEND_ERROR_ALERTS_ENABLED = True
        with (
            patch(command, side_effect=error),
            patch("utils.error_monitor._email_staff", return_value=True) as email,
        ):
            def run():
                answer = Client().post(f"/internal/cron/{job}", headers={"X-Cron-Secret": "key"})
                assert answer.status_code == 500
                return email.call_count

            def hours_pass(hours):
                BackendErrorEvent.objects.update(
                    last_alerted_at=F("last_alerted_at") - timedelta(hours=hours)
                )

            assert run() == 1
            hours_pass(20)
            assert run() == 1
            hours_pass(5)
            assert run() == 2
        assert job in email.call_args.args[0]
        if isinstance(error, RuntimeError):  # the details are kept for staff to look up
            assert "boom" in BackendErrorEvent.objects.exclude(traceback="").get().traceback

    def test_a_job_whose_view_crashes_counts_as_that_job(self, settings):
        settings.INTERNAL_CRON_SECRET = "key"
        settings.BACKEND_ERROR_ALERTS_ENABLED = True
        client = Client(raise_request_exception=False)
        with (
            patch("photo_library.cron.cron_advisory_lock", side_effect=ValueError("boom")),
            patch("utils.error_monitor._email_staff", return_value=True) as email,
        ):
            client.post("/internal/cron/tag-recap-photos", headers={"X-Cron-Secret": "key"})
        assert email.call_count == 1 and "tag-recap-photos" in email.call_args.args[0]
        assert "boom" in BackendErrorEvent.objects.get().traceback

    @pytest.mark.parametrize("job", ["check-cron-health", "shift-ops-tick"])
    @pytest.mark.parametrize("status", [200, 500])
    def test_errors_inside_a_job_share_its_one_email_a_day(self, settings, job, status):
        """The mailer or a receipt reader logs an error, and the job goes on."""
        from digest.urls import urlpatterns

        settings.INTERNAL_CRON_SECRET = "key"
        settings.BACKEND_ERROR_ALERTS_ENABLED = True

        def work():
            logging.getLogger("utils.mailer").error("not accepted")
            logging.getLogger("recaps.receipt_reader").error("cannot read")
            return JsonResponse({"ok": status == 200}, status=status)

        async def work_off_the_loop(request):
            return await run_offthread(work)

        pattern = next(p for p in urlpatterns if p.name == f"digest-cron-{job}")
        is_async = inspect.iscoroutinefunction(pattern.callback)
        assert is_async is (job == "shift-ops-tick")
        view = _heartbeat(job, work_off_the_loop if is_async else lambda request: work())
        with (
            patch.object(pattern, "callback", csrf_exempt(view)),
            patch("utils.error_monitor._email_staff", return_value=True) as email,
        ):
            for _ in range(2):
                assert Client().post(f"/internal/cron/{job}").status_code == status
                BackendErrorEvent.objects.update(
                    last_alerted_at=F("last_alerted_at") - timedelta(hours=5)
                )
            assert email.call_count == 1 and job in email.call_args.args[0]
            # The details are kept, and the next day staff hear again.
            assert BackendErrorEvent.objects.get(signature__startswith="utils.mailer").count == 2
            BackendErrorEvent.objects.update(
                last_alerted_at=F("last_alerted_at") - timedelta(hours=20)
            )
            Client().post(f"/internal/cron/{job}")
            assert email.call_count == 2
            # Outside a job each error still emails for itself.
            logging.getLogger("utils.mailer").error("not accepted")
            assert email.call_count == 3
