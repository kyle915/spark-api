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
for a scheduled job that failed, and for an error in a page request). Alerts are
gated by settings.BACKEND_ERROR_ALERTS_ENABLED (defaults to on only when
DEBUG is off) so tests/CI don't pollute outboxes.

Page requests run on the event loop, where Django refuses to use the database
(``SynchronousOnlyOperation``). Their errors go to a thread that saves them. So
do errors inside a transaction, which would be lost with it, and errors that came
while the database was away: that thread tries again.

EVERYTHING here is best-effort: the monitor must never raise into the
request that triggered it, and must never recurse (an error while
reporting an error is swallowed).
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import queue
import re
import signal
import threading
import time
import traceback as tb_module
from contextvars import ContextVar
from datetime import timedelta

ALERT_MIN_INTERVAL = timedelta(hours=1)
# For the errors that the thread saves. A fault in a page comes back each time
# somebody opens that page, so staff hear once a day. One bad hour can break every
# page: after about this many emails in an hour, the other faults are only saved.
PAGE_ALERT_INTERVAL = timedelta(hours=23)
# An alert that the mail service did not take has told nobody. The next error of
# that kind is emailed after this short while, not after an hour of silence.
ALERT_AFTER_REFUSAL = timedelta(minutes=5)
PAGE_ALERTS_AN_HOUR = 5
_LAST_ALERT = " Spark sends no more of these for the next hour: look there for other errors."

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

# Errors on their way to the thread that saves them. When it is full, an error is
# left out: the page that failed must not wait, and the log still has the line.
_waiting: queue.Queue = queue.Queue(maxsize=50)
_saver: threading.Thread | None = None
_saver_lock = threading.Lock()
# Seconds between tries while the database is away: ten minutes in all. Short, so
# that what waits is saved soon after the database is back.
_TRY_AGAIN_AFTER = (10,) + (30,) * 20
_EXIT_SECONDS = 5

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
    error = {
        "signature": signature,
        "message": message,
        "location": location,
        "tb": tb,
        "notice_every": notice_every,
        "email": email,
    }
    if _on_the_event_loop():
        _save_later(error)
    elif not (_in_a_transaction() and _save_later(error)) and not _save(error):
        _save_later(error)


def _on_the_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _in_a_transaction() -> bool:
    from django.db import connection

    return connection.in_atomic_block


def _save_later(error: dict) -> bool:
    """Leave an error to the thread. False when there is no such thread."""
    global _saver
    try:
        from django.conf import settings

        from utils.outbound import outbound_suppressed

        if not getattr(settings, "BACKEND_ERRORS_SAVED_LATER", False):
            return False
        # The thread does not know what the request it came from holds back.
        email = error["email"] and not outbound_suppressed()
        page = error["notice_every"] is None
        _waiting.put_nowait({**error, "email": email, "page": page})
        with _saver_lock:
            if _saver is None or not _saver.is_alive():
                _saver = threading.Thread(target=_save_waiting, name="spark-errors", daemon=True)
                _saver.start()
    except queue.Full:
        _internal_logger.warning("error-monitor: too many errors at once, one left out")
    except Exception:
        _internal_logger.warning("error-monitor reporting failed", exc_info=True)
    return True


def _save_waiting() -> None:
    from utils.db import fresh_db_connection

    save = fresh_db_connection(_save)
    while True:
        error = _waiting.get()
        try:
            for seconds in (0, *_TRY_AGAIN_AFTER):
                time.sleep(seconds)
                if save(error):
                    break
        except Exception:
            _internal_logger.warning("error-monitor reporting failed", exc_info=True)
        finally:
            _waiting.task_done()


@atexit.register
def _finish_saving() -> None:
    """A command that ends right after an error gives it a few seconds."""
    if not _waiting.unfinished_tasks:
        return
    try:
        # The server stops its other worker with this signal meanwhile.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    except ValueError:  # not the main thread
        pass
    end = time.monotonic() + _EXIT_SECONDS
    while _waiting.unfinished_tasks and time.monotonic() < end:
        time.sleep(0.05)


def _alerts_since(moment):
    from digest.models import BackendErrorEvent

    return BackendErrorEvent.objects.filter(last_alerted_at__gte=moment)


def _save(error: dict) -> bool:
    """Save one error and email staff. False when the database did not answer:
    ``error`` then remembers whether it was counted, for the next try."""
    from django.db import InterfaceError, OperationalError

    signature, location = error["signature"][:255], error["location"][:255]
    notice_every, page = error["notice_every"], error.get("page", False)
    _local.reporting = True
    try:
        from django.conf import settings
        from django.db.models import F
        from django.utils import timezone

        from digest.models import BackendErrorEvent
        from utils.log_cleanup import clean

        # Postgres takes neither a NUL nor half of a character pair.
        message, tb = (
            error[k].replace("\x00", "").encode("utf-8", "replace").decode()
            for k in ("message", "tb")
        )
        if "page" in error:
            # What the thread saves can repeat what somebody typed on a page.
            message, tb = clean(message), clean(tb)
        row, created = BackendErrorEvent.objects.get_or_create(
            signature=signature,
            defaults={
                "message": message[:5000],
                "location": location,
                "traceback": tb[:20000],
            },
        )
        if not created:
            if not error.get("counted"):
                BackendErrorEvent.objects.filter(pk=row.pk).update(
                    count=F("count") + 1,
                    message=message[:5000],
                    location=location,
                    traceback=tb[:20000],
                    last_seen=timezone.now(),
                )
                error["counted"] = True
            row.refresh_from_db()
        error["counted"] = True

        if not error["email"] or not getattr(settings, "BACKEND_ERROR_ALERTS_ENABLED", False):
            return True
        now = timezone.now()
        previous = row.last_alerted_at
        every = notice_every or (PAGE_ALERT_INTERVAL if page else ALERT_MIN_INTERVAL)
        if previous and now - previous < every:
            return True
        sent = _alerts_since(now - timedelta(hours=1)).count() if page else 0
        if sent >= PAGE_ALERTS_AN_HOUR:
            return True
        # Claim the alert slot BEFORE sending so a slow/failing send can't
        # stampede duplicate emails from concurrent requests.
        claimed = BackendErrorEvent.objects.filter(
            pk=row.pk, last_alerted_at=previous
        ).update(last_alerted_at=now)
        if not claimed:
            return True
        if notice_every is None:
            more = "" if sent + 1 < PAGE_ALERTS_AN_HOUR else _LAST_ALERT
            if _send_alert(row, more) is False:
                # Not accepted. A page can fail for many people at once, so it
                # waits an hour and not a day.
                wait = ALERT_MIN_INTERVAL if page else ALERT_AFTER_REFUSAL
                BackendErrorEvent.objects.filter(pk=row.pk, last_alerted_at=now).update(
                    last_alerted_at=now - every + wait
                )
        elif _send_notice(row, f"alert {row.signature}, after {previous}") is False:
            # Not accepted: give the slot back, or a day would pass unheard. When
            # nobody knows, the next one is the same email to the mail service.
            BackendErrorEvent.objects.filter(pk=row.pk, last_alerted_at=now).update(
                last_alerted_at=previous
            )
    except (InterfaceError, OperationalError) as away:
        _internal_logger.warning("error-monitor reporting failed: %s", type(away).__name__)
        return False
    except Exception:
        _internal_logger.warning("error-monitor reporting failed", exc_info=True)
    finally:
        _local.reporting = False
    return True


def _send_alert(row, more: str = "") -> bool | None:
    """Email one error. False when not accepted."""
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
    <p style="color:#888">The same error is emailed at most once an hour, or once
       a day when it comes from a page. System health lists them all.{more}</p>
    """

    return _email_staff(f"[Spark alert] {row.signature} (×{row.count})", body)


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

    def handle(self, record: logging.LogRecord) -> bool:
        """As in ``logging.Handler``, without its lock. ``emit`` shares nothing
        between threads, and it can wait for the database or the mail service:
        with the lock, every other thread that logs an error would wait too."""
        kept = self.filter(record)
        if kept:
            self.emit(kept if isinstance(kept, logging.LogRecord) else record)
        return bool(kept)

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
            # Which part of the page failed, by its own name in the schema. The
            # name a page gives it is anybody's to choose.
            if field := getattr(record, "graphql_field", ""):
                signature = f"{signature}:{field}"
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
                email=(is_job or not (job or from_job_view))
                and not getattr(record, "about_the_request", False),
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
