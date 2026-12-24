"""Backend error monitoring: durable ErrorEvent rows + throttled alert emails.

Two feeds, one sink:

1. ``ErrorEventLogHandler`` — attached to every configured logger at ERROR
   level (see settings.LOGGING wiring). Django logs unhandled request
   exceptions at ERROR ("django.request"), and app code already uses
   logger.error/exception at failure sites — so 500s, cron failures, and
   silent-email failures all land here with zero per-site changes.
2. ``MonitoredJwtSchema.process_errors`` (utils.graphql.monitored_schema) —
   GraphQL resolver crashes never reach Django's exception machinery (they
   are masked into the response's ``errors``), so the schema hook logs the
   UNEXPECTED ones (non-GraphQLError originals) at ERROR, which flows into
   feed 1. Expected business denials ("Event not found.") stay INFO.

Sink: get_or_create a ``digest.BackendErrorEvent`` per signature, bump
counts, and email an alert at most once per signature per hour (once a day
for a scheduled job that failed). Alerts are
gated by settings.BACKEND_ERROR_ALERTS_ENABLED (defaults to on only when
DEBUG is off) so tests/CI don't pollute outboxes.

EVERYTHING here is best-effort: the monitor must never raise into the
request that triggered it, and must never recurse (an error while
reporting an error is swallowed).
"""

from __future__ import annotations

import logging
import re
import threading
import traceback as tb_module
from contextvars import ContextVar
from datetime import timedelta

ALERT_MIN_INTERVAL = timedelta(hours=1)

# A scheduled job that fails would fail again on each run, so staff hear once a
# day. Its view logs the exception first and then answers 500: the 500 is the
# one that emails, for every job alike. Any other error logged while the job
# runs shares that one email, and keeps its own row with the details. A little
# less than a day: tomorrow's run may fail some seconds earlier than today's.
JOB_ALERT_INTERVAL = timedelta(hours=23)
_JOB_PATH = "/internal/cron/"
# The job this code runs in, if any. ``digest.urls`` sets it.
current_job: ContextVar[str | None] = ContextVar("current_job", default=None)
_JOB_LOGGER = re.compile(r"digest\.(rollup_)?cron|.+\.cron(_views)?$")

_local = threading.local()
_internal_logger = logging.getLogger("utils.error_monitor.internal")

# Loggers the handler must ignore to avoid feedback loops or known noise.
_EXCLUDED_LOGGER_PREFIXES = (
    "utils.error_monitor",
    # strawberry's default error logging would double-report the expected
    # GraphQL denials; the schema hook feeds us the unexpected ones.
    "strawberry.execution",
    # Untrusted Host headers from internet scanners are rejected cleanly by
    # Django with HTTP 400 and still logged to console, so do not alert on them.
    "django.security.DisallowedHost",
)


def report_backend_error(
    *,
    signature: str,
    message: str,
    location: str = "",
    tb: str = "",
    notice_every: timedelta | None = None,
    email: bool = True,
) -> None:
    """Record an error occurrence + send a throttled alert email.

    ``notice_every`` is for news that isn't a crash, such as the AI spending
    warning: the email reads as plain text, and that long passes between two.
    """
    if getattr(_local, "reporting", False):
        return
    _local.reporting = True
    try:
        from django.conf import settings
        from django.db.models import F
        from django.utils import timezone

        from digest.models import BackendErrorEvent

        row, created = BackendErrorEvent.objects.get_or_create(
            signature=signature[:255],
            defaults={
                "message": message[:5000],
                "location": location[:255],
                "traceback": tb[:20000],
            },
        )
        if not created:
            BackendErrorEvent.objects.filter(pk=row.pk).update(
                count=F("count") + 1,
                message=message[:5000],
                location=location[:255],
                traceback=tb[:20000],
                last_seen=timezone.now(),
            )
            row.refresh_from_db()

        if not email or not getattr(settings, "BACKEND_ERROR_ALERTS_ENABLED", False):
            return
        now = timezone.now()
        previous = row.last_alerted_at
        if previous and now - previous < (notice_every or ALERT_MIN_INTERVAL):
            return
        # Claim the alert slot BEFORE sending so a slow/failing send can't
        # stampede duplicate emails from concurrent requests.
        claimed = BackendErrorEvent.objects.filter(
            pk=row.pk, last_alerted_at=previous
        ).update(last_alerted_at=now)
        if not claimed:
            return
        if notice_every is None:
            _send_alert(row)
        elif _send_notice(row, f"alert {row.signature}, after {previous}") is False:
            # Not accepted: give the slot back, or a day would pass unheard. When
            # nobody knows, the next one is the same email to the mail service.
            BackendErrorEvent.objects.filter(pk=row.pk, last_alerted_at=now).update(
                last_alerted_at=previous
            )
    except Exception:
        _internal_logger.warning("error-monitor reporting failed", exc_info=True)
    finally:
        _local.reporting = False


def _send_alert(row) -> None:
    import html as _html

    body = f"""
    <h2 style="margin:0 0 8px">Backend error: {_html.escape(row.signature)}</h2>
    <p style="margin:0 0 4px"><b>Count:</b> {row.count} ·
       <b>First seen:</b> {row.first_seen:%Y-%m-%d %H:%M UTC} ·
       <b>Location:</b> {_html.escape(row.location or "-")}</p>
    <p style="margin:12px 0 4px"><b>Message</b></p>
    <pre style="white-space:pre-wrap;background:#f5f5f5;padding:8px">{_html.escape(row.message[:2000])}</pre>
    <p style="margin:12px 0 4px"><b>Traceback (tail)</b></p>
    <pre style="white-space:pre-wrap;background:#f5f5f5;padding:8px">{_html.escape(row.traceback[-4000:] or "-")}</pre>
    <p style="color:#888">Throttled: at most one email per signature per hour.
       Full history in digest_backenderrorevent.</p>
    """

    _email_staff(f"[Spark alert] {row.signature} (×{row.count})", body)


def _send_notice(row, message: str) -> bool | None:
    """Email a :func:`report_backend_error` notice. False when not accepted."""
    import html as _html

    return _email_staff(
        f"[Spark alert] {row.signature}",
        f"""
    <h2 style="margin:0 0 8px">{_html.escape(row.signature)}</h2>
    <p style="margin:0 0 12px">{_html.escape(row.message[:2000])}</p>
    <p style="color:#666">Spark sends this at most once a day.</p>
    """,
        message,
    )


def _email_staff(subject: str, body: str, message: str = "") -> bool | None:
    from django.conf import settings

    from utils.mailer import Envelope, Mailer, same_message

    recipients = list(getattr(settings, "BACKEND_ERROR_ALERT_EMAILS", []) or [])
    if not recipients:
        return None

    class _AlertMailer(Mailer):
        def envelope(self) -> Envelope:
            return Envelope(subject=subject, html=body, to_emails=recipients)

    # An error can be reported while another message is being sent. The alert is
    # not that message. ``message`` names an alert that may be sent again.
    with same_message(message):
        return _AlertMailer().send()


class ErrorEventLogHandler(logging.Handler):
    """Funnels every ERROR-level log record into report_backend_error."""

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - thin
        try:
            if record.levelno < logging.ERROR:
                return
            if record.name.startswith(_EXCLUDED_LOGGER_PREFIXES):
                return
            # Prod Cloud Run has no Redis. Connection-refused to the old
            # localhost:6379 default is expected noise, not an incident.
            message = record.getMessage()
            if "localhost:6379" in message or "127.0.0.1:6379" in message:
                return
            signature = f"{record.name}:{record.funcName}"
            tb = path = ""
            if record.name == "django.request" and ": /" in message:
                raw_path = "/" + message.split(": /", 1)[1].strip()
                path = raw_path.split("?", 1)[0].split()[0][:180]
            is_job = path.startswith(_JOB_PATH)
            from_job_view = bool(_JOB_LOGGER.match(record.name))
            if record.exc_info and record.exc_info[0] is not None:
                from django.core.management.base import CommandError

                if (from_job_view or record.name.startswith("digest.")) and issubclass(
                    record.exc_info[0], CommandError
                ):
                    # Caller input errors (unknown tenant slug, invalid date)
                    # are not backend outages — don't page Spark alerts.
                    return
                if not is_job:
                    signature = f"{record.exc_info[0].__name__}:{signature}"
                tb = "".join(tb_module.format_exception(*record.exc_info))
            if is_job or (path and not tb):
                # Scope handled 500s (`Internal Server Error: /path`) per route
                # so unrelated endpoints never lump into one generic counter.
                signature = f"{signature}:{path}"
            location = f"{record.pathname}:{record.lineno}"
            job = current_job.get()
            report_backend_error(
                signature=signature,
                message=message,
                location=location,
                tb=tb,
                notice_every=JOB_ALERT_INTERVAL if is_job else None,
                email=is_job or not (job or from_job_view),
            )
            if job and not is_job and not from_job_view:
                # The signature its 500 has, so that both count as one.
                report_backend_error(
                    signature=f"django.request:log_response:{_JOB_PATH}{job}",
                    message=message,
                    location=location,
                    notice_every=JOB_ALERT_INTERVAL,
                )
        except Exception:
            _internal_logger.warning("error-monitor handler emit failed", exc_info=True)
