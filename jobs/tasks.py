"""
RQ jobs for ambassador event reminders.
"""
import datetime
import logging
from typing import Any

import django_rq
from asgiref.sync import async_to_sync
from django.db.models import F, Q
from django.utils import timezone
from django_rq import job
from rq import Retry

from ambassadors.push import _send_push_to_user_sync
from jobs.envelopes import (
    AmbassadorEventReminder3HoursMailer,
    AmbassadorEventReminderMailer,
)
from jobs.models import AmbassadorJob
from jobs.notification_rules import (
    _event_end_datetime,
    _event_start_datetime,
    _to_utc_aware,
)
from utils.db import write_through_a_drop
from utils.mailer import same_message
from utils.onesignal import (
    OneSignalError,
    one_signal_client,
    onesignal_delivered,
)

logger = logging.getLogger(__name__)

LEGACY_REMINDER_24H_SCHEDULE_DESCRIPTION = "jobs.hourly.ambassador_event_reminders.24h"
LEGACY_REMINDER_3H_SCHEDULE_DESCRIPTION = "jobs.hourly.ambassador_event_reminders.3h"
REMINDER_24H_EXACT_SCHEDULE_PREFIX = "jobs.ambassador_event_reminders.24h"
REMINDER_3H_EXACT_SCHEDULE_PREFIX = "jobs.ambassador_event_reminders.3h"
REMINDER_15M_EXACT_SCHEDULE_PREFIX = "jobs.ambassador_event_reminders.15m"
END_REMINDER_15M_EXACT_SCHEDULE_PREFIX = "jobs.ambassador_event_end_reminders.15m"
REMINDER_ALLOWED_STATUS_SLUGS = {"approved", "accepted"}
# A 24h/3h reminder email that fails is retried until it goes out or this many
# tries have failed.
REMINDER_EMAIL_MAX_ATTEMPTS = 5
# How long to wait after the first, second, ... failed try, so that a short
# outage does not use up all the tries. The last one still comes before a shift
# that is three hours away. A run can start a little early.
REMINDER_EMAIL_RETRY_AFTER = {
    tries: datetime.timedelta(minutes=minutes)
    for tries, minutes in ((1, 9), (2, 19), (3, 39), (4, 59))
}
_REMINDER_ATTEMPTS_FIELD = {
    "reminder_sent_at": "reminder_24h_attempts",
    "reminder_3h_sent_at": "reminder_3h_attempts",
}


def _ambassador_job_schedule_description(
    reminder_prefix: str,
    ambassador_job_id: int,
) -> str:
    return f"{reminder_prefix}.{ambassador_job_id}"


def _matches_ambassador_job_schedule(
    scheduled_job: Any,
    *,
    reminder_prefix: str,
    func_name_suffix: str,
    ambassador_job_id: int,
) -> bool:
    description = getattr(scheduled_job, "description", "") or ""
    if description == _ambassador_job_schedule_description(
        reminder_prefix,
        ambassador_job_id,
    ):
        return True

    args = list(getattr(scheduled_job, "args", []) or [])
    kwargs = dict(getattr(scheduled_job, "kwargs", {}) or {})
    return (
        getattr(scheduled_job, "func_name", "") or ""
    ).endswith(func_name_suffix) and (
        (args and args[0] == ambassador_job_id)
        or kwargs.get("ambassador_job_id") == ambassador_job_id
    )


def _get_ambassador_job_for_reminder(ambassador_job_id: int) -> AmbassadorJob | None:
    return (
        AmbassadorJob.objects.filter(id=ambassador_job_id)
        .exclude(
            Q(ambassador__user__email__isnull=True)
            | Q(ambassador__user__email="")
        )
        .select_related(
            "status",
            "ambassador__user",
            "job__event",
            "job__event__timezone",
            "job__event__status",
            "job__event__request",
            "job__event__request__status",
        )
        .first()
    )


def _shift_called_off(ambassador_job: AmbassadorJob, label: str) -> bool:
    """True (and logged) when the job's event was cancelled or deleted.

    Cancelling a demo leaves the bookings approved, so the booking status alone
    does not stop a reminder for a demo that is not happening.
    """
    from events.cancelled import event_is_called_off

    event = getattr(getattr(ambassador_job, "job", None), "event", None)
    if not event_is_called_off(event):
        return False
    logger.info(
        "Skipping %s reminder for ambassador_job=%s: event %s was cancelled or deleted",
        label,
        ambassador_job.id,
        getattr(event, "id", None),
    )
    return True


def _event_trigger_at_hours_before_utc(
    ambassador_job: AmbassadorJob,
    *,
    hours_before: int,
) -> datetime.datetime | None:
    event_start_utc = _to_utc_aware(_event_start_datetime(ambassador_job))
    if event_start_utc is None:
        return None
    return event_start_utc - datetime.timedelta(hours=hours_before)


def _is_redis_conn_error(exc: Exception) -> bool:
    """True when `exc` is (or reads as) a Redis connectivity failure.

    Prod (Cloud Run) has NO Redis — ambassador-job reminders are delivered by
    the cron endpoints (send_activation_reminders et al.), not RQ — so a
    missing Redis here is EXPECTED, not a bug. We log those at DEBUG so the
    backend error monitor never pages on them (they were flooding it: the
    schedule/cancel calls fire on every job save/status change).
    """
    try:
        import redis.exceptions as _rexc

        if isinstance(exc, (_rexc.ConnectionError, _rexc.TimeoutError)):
            return True
    except Exception:  # noqa: BLE001 — redis import should never break this
        pass
    name = type(exc).__name__.lower()
    return "connection" in name or "timeout" in name


def _reminder_scheduler_or_none():
    """The RQ scheduler if Redis is reachable, else None (DEBUG-logged).

    Pings Redis up front so callers bail HERE quietly rather than deep inside a
    .schedule()/.cancel() where the failure would hit an ERROR-level log path
    and the backend error monitor.
    """
    from django.conf import settings

    if not getattr(settings, "RQ_ENABLED", False):
        return None
    try:
        scheduler = django_rq.get_scheduler("default")
        scheduler.connection.ping()
        return scheduler
    except Exception as exc:  # noqa: BLE001
        logger.debug("RQ scheduler unavailable — skipping reminder op: %s", exc)
        return None


def _log_scheduler_issue(exc: Exception, msg: str, *args) -> None:
    """DEBUG for expected Redis-down; exception (ERROR, paged) otherwise."""
    if _is_redis_conn_error(exc):
        logger.debug("Redis unavailable — " + msg, *args)
    else:
        logger.exception(msg, *args)


def _cancel_ambassador_job_reminder_schedule(
    ambassador_job_id: int,
    *,
    reminder_prefix: str,
    func_name_suffix: str,
    reminder_label: str,
) -> int:
    scheduler = _reminder_scheduler_or_none()
    if scheduler is None:
        return 0
    get_jobs = getattr(scheduler, "get_jobs", None)
    if not callable(get_jobs):
        return 0

    canceled = 0
    try:
        scheduled_jobs = list(get_jobs())
    except Exception as exc:
        _log_scheduler_issue(
            exc,
            "Failed to list scheduled jobs while canceling %s reminder for ambassador_job=%s",
            reminder_label,
            ambassador_job_id,
        )
        return 0

    for scheduled_job in scheduled_jobs:
        if not _matches_ambassador_job_schedule(
            scheduled_job,
            reminder_prefix=reminder_prefix,
            func_name_suffix=func_name_suffix,
            ambassador_job_id=ambassador_job_id,
        ):
            continue
        try:
            scheduler.cancel(scheduled_job)
            canceled += 1
        except Exception as exc:
            _log_scheduler_issue(
                exc,
                "Failed to cancel %s reminder for ambassador_job=%s",
                reminder_label,
                ambassador_job_id,
            )
    return canceled


def cancel_legacy_ambassador_event_reminder_schedules() -> int:
    scheduler = _reminder_scheduler_or_none()
    if scheduler is None:
        return 0
    get_jobs = getattr(scheduler, "get_jobs", None)
    if not callable(get_jobs):
        return 0

    canceled = 0
    try:
        scheduled_jobs = list(get_jobs())
    except Exception as exc:
        _log_scheduler_issue(
            exc, "Failed to list scheduled jobs while canceling legacy reminder schedules"
        )
        return 0

    for scheduled_job in scheduled_jobs:
        description = getattr(scheduled_job, "description", "") or ""
        func_name = getattr(scheduled_job, "func_name", "") or ""
        if description not in {
            LEGACY_REMINDER_24H_SCHEDULE_DESCRIPTION,
            LEGACY_REMINDER_3H_SCHEDULE_DESCRIPTION,
        } and not func_name.endswith(
            (
                ".send_upcoming_ambassador_event_reminders",
                ".send_upcoming_ambassador_event_3h_reminders",
            )
        ):
            continue
        try:
            scheduler.cancel(scheduled_job)
            canceled += 1
        except Exception as exc:
            _log_scheduler_issue(
                exc,
                "Failed to cancel legacy reminder schedule job=%s",
                getattr(scheduled_job, "id", None),
            )
    return canceled


def cancel_ambassador_job_24h_reminder_schedule(ambassador_job_id: int) -> int:
    return _cancel_ambassador_job_reminder_schedule(
        ambassador_job_id,
        reminder_prefix=REMINDER_24H_EXACT_SCHEDULE_PREFIX,
        func_name_suffix=".send_ambassador_job_24h_reminder",
        reminder_label="24h",
    )


def cancel_ambassador_job_3h_reminder_schedule(ambassador_job_id: int) -> int:
    return _cancel_ambassador_job_reminder_schedule(
        ambassador_job_id,
        reminder_prefix=REMINDER_3H_EXACT_SCHEDULE_PREFIX,
        func_name_suffix=".send_ambassador_job_3h_reminder",
        reminder_label="3h",
    )


def cancel_ambassador_job_15m_reminder_schedule(ambassador_job_id: int) -> int:
    return _cancel_ambassador_job_reminder_schedule(
        ambassador_job_id,
        reminder_prefix=REMINDER_15M_EXACT_SCHEDULE_PREFIX,
        func_name_suffix=".send_ambassador_job_15m_reminder_push",
        reminder_label="15m",
    )


def cancel_ambassador_job_end_15m_reminder_schedule(ambassador_job_id: int) -> int:
    return _cancel_ambassador_job_reminder_schedule(
        ambassador_job_id,
        reminder_prefix=END_REMINDER_15M_EXACT_SCHEDULE_PREFIX,
        func_name_suffix=".send_ambassador_job_end_15m_reminder_push",
        reminder_label="end-15m",
    )


def _schedule_ambassador_job_exact_reminder(
    ambassador_job_id: int,
    *,
    reminder_prefix: str,
    hours_before: int,
    reminder_field: str,
    job_func,
    cancel_func,
    reminder_label: str,
) -> str | None:
    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    cancel_func(ambassador_job_id)

    if ambassador_job is None:
        return None

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return None
    if getattr(ambassador_job, reminder_field) is not None:
        return None

    trigger_at_utc = _event_trigger_at_hours_before_utc(
        ambassador_job,
        hours_before=hours_before,
    )
    now_utc = _to_utc_aware(timezone.now())
    if trigger_at_utc is None or trigger_at_utc <= now_utc:
        return None

    scheduler = _reminder_scheduler_or_none()
    if scheduler is None:
        return None
    try:
        scheduled_job = scheduler.schedule(
            scheduled_time=trigger_at_utc.astimezone(datetime.timezone.utc).replace(
                tzinfo=None
            ),
            func=job_func,
            args=[ambassador_job_id, trigger_at_utc.isoformat()],
            interval=None,
            repeat=None,
            description=_ambassador_job_schedule_description(
                reminder_prefix,
                ambassador_job_id,
            ),
        )
    except Exception as exc:
        _log_scheduler_issue(
            exc,
            "Failed to schedule exact %s reminder for ambassador_job=%s",
            reminder_label,
            ambassador_job_id,
        )
        return None
    return scheduled_job.id


def schedule_ambassador_job_24h_reminder(ambassador_job_id: int) -> str | None:
    return _schedule_ambassador_job_exact_reminder(
        ambassador_job_id,
        reminder_prefix=REMINDER_24H_EXACT_SCHEDULE_PREFIX,
        hours_before=24,
        reminder_field="reminder_sent_at",
        job_func=send_ambassador_job_24h_reminder,
        cancel_func=cancel_ambassador_job_24h_reminder_schedule,
        reminder_label="24h",
    )


def schedule_ambassador_job_3h_reminder(ambassador_job_id: int) -> str | None:
    return _schedule_ambassador_job_exact_reminder(
        ambassador_job_id,
        reminder_prefix=REMINDER_3H_EXACT_SCHEDULE_PREFIX,
        hours_before=3,
        reminder_field="reminder_3h_sent_at",
        job_func=send_ambassador_job_3h_reminder,
        cancel_func=cancel_ambassador_job_3h_reminder_schedule,
        reminder_label="3h",
    )


def schedule_ambassador_job_15m_reminder(ambassador_job_id: int) -> str | None:
    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    cancel_ambassador_job_15m_reminder_schedule(ambassador_job_id)

    if ambassador_job is None:
        return None

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return None
    if getattr(ambassador_job, "reminder_15m_sent_at", None) is not None:
        return None

    event_start_utc = _to_utc_aware(_event_start_datetime(ambassador_job))
    now_utc = _to_utc_aware(timezone.now())
    if event_start_utc is None or now_utc is None:
        return None
    trigger_at_utc = event_start_utc - datetime.timedelta(minutes=15)
    if trigger_at_utc <= now_utc:
        return None

    scheduler = _reminder_scheduler_or_none()
    if scheduler is None:
        return None
    try:
        scheduled_job = scheduler.schedule(
            scheduled_time=trigger_at_utc.astimezone(datetime.timezone.utc).replace(
                tzinfo=None
            ),
            func=send_ambassador_job_15m_reminder_push,
            args=[ambassador_job_id, trigger_at_utc.isoformat()],
            interval=None,
            repeat=None,
            description=_ambassador_job_schedule_description(
                REMINDER_15M_EXACT_SCHEDULE_PREFIX,
                ambassador_job_id,
            ),
        )
    except Exception as exc:
        _log_scheduler_issue(
            exc,
            "Failed to schedule exact 15m reminder for ambassador_job=%s",
            ambassador_job_id,
        )
        return None
    return scheduled_job.id


def schedule_ambassador_job_end_15m_reminder(ambassador_job_id: int) -> str | None:
    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    cancel_ambassador_job_end_15m_reminder_schedule(ambassador_job_id)

    if ambassador_job is None:
        return None

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return None
    if getattr(ambassador_job, "reminder_end_15m_sent_at", None) is not None:
        return None

    event_end_utc = _to_utc_aware(_event_end_datetime(ambassador_job))
    now_utc = _to_utc_aware(timezone.now())
    if event_end_utc is None or now_utc is None:
        return None
    trigger_at_utc = event_end_utc + datetime.timedelta(minutes=15)
    if trigger_at_utc <= now_utc:
        return None

    scheduler = _reminder_scheduler_or_none()
    if scheduler is None:
        return None
    try:
        scheduled_job = scheduler.schedule(
            scheduled_time=trigger_at_utc.astimezone(datetime.timezone.utc).replace(
                tzinfo=None
            ),
            func=send_ambassador_job_end_15m_reminder_push,
            args=[ambassador_job_id, trigger_at_utc.isoformat()],
            interval=None,
            repeat=None,
            description=_ambassador_job_schedule_description(
                END_REMINDER_15M_EXACT_SCHEDULE_PREFIX,
                ambassador_job_id,
            ),
        )
    except Exception as exc:
        _log_scheduler_issue(
            exc,
            "Failed to schedule exact end+15m reminder for ambassador_job=%s",
            ambassador_job_id,
        )
        return None
    return scheduled_job.id


def _reschedule_event_exact_reminders(
    event_id: int,
    *,
    reminder_field: str,
    schedule_func,
    reset_sent_at: bool = False,
) -> int:
    ambassador_jobs = list(
        AmbassadorJob.objects.filter(job__event_id=event_id).only("id", reminder_field)
    )
    if reset_sent_at:
        AmbassadorJob.objects.filter(
            id__in=[ambassador_job.id for ambassador_job in ambassador_jobs],
            **{f"{reminder_field}__isnull": False},
        ).update(**{reminder_field: None})

    scheduled_count = 0
    for ambassador_job in ambassador_jobs:
        if schedule_func(ambassador_job.id):
            scheduled_count += 1
    return scheduled_count


def reschedule_event_24h_reminders(
    event_id: int,
    *,
    reset_sent_at: bool = False,
) -> int:
    return _reschedule_event_exact_reminders(
        event_id,
        reminder_field="reminder_sent_at",
        schedule_func=schedule_ambassador_job_24h_reminder,
        reset_sent_at=reset_sent_at,
    )


def reschedule_event_3h_reminders(
    event_id: int,
    *,
    reset_sent_at: bool = False,
) -> int:
    return _reschedule_event_exact_reminders(
        event_id,
        reminder_field="reminder_3h_sent_at",
        schedule_func=schedule_ambassador_job_3h_reminder,
        reset_sent_at=reset_sent_at,
    )


def reschedule_event_15m_reminders(
    event_id: int,
    *,
    reset_sent_at: bool = False,
) -> int:
    return _reschedule_event_exact_reminders(
        event_id,
        reminder_field="reminder_15m_sent_at",
        schedule_func=schedule_ambassador_job_15m_reminder,
        reset_sent_at=reset_sent_at,
    )


def reschedule_event_end_15m_reminders(
    event_id: int,
    *,
    reset_sent_at: bool = False,
) -> int:
    return _reschedule_event_exact_reminders(
        event_id,
        reminder_field="reminder_end_15m_sent_at",
        schedule_func=schedule_ambassador_job_end_15m_reminder,
        reset_sent_at=reset_sent_at,
    )


def backfill_ambassador_job_reminders() -> dict[str, int]:
    now_utc = _to_utc_aware(timezone.now())
    if now_utc is None:
        return {
            "eligible": 0,
            "scheduled_24h": 0,
            "scheduled_3h": 0,
            "scheduled_15m": 0,
            "scheduled_end_15m": 0,
        }

    candidate_ids = list(
        AmbassadorJob.objects.filter(
            status__slug__in=REMINDER_ALLOWED_STATUS_SLUGS,
            job__event__start_time__gt=now_utc,
        )
        .exclude(
            Q(ambassador__user__email__isnull=True)
            | Q(ambassador__user__email="")
        )
        .values_list("id", flat=True)
    )

    scheduled_24h = 0
    scheduled_3h = 0
    scheduled_15m = 0
    scheduled_end_15m = 0
    for ambassador_job_id in candidate_ids:
        if schedule_ambassador_job_24h_reminder(ambassador_job_id):
            scheduled_24h += 1
        if schedule_ambassador_job_3h_reminder(ambassador_job_id):
            scheduled_3h += 1
        if schedule_ambassador_job_15m_reminder(ambassador_job_id):
            scheduled_15m += 1

    candidate_end_ids = list(
        AmbassadorJob.objects.filter(
            status__slug__in=REMINDER_ALLOWED_STATUS_SLUGS,
        )
        .filter(Q(job__event__end_time__gt=now_utc) | Q(job__end_date__gt=now_utc))
        .exclude(
            Q(ambassador__user__email__isnull=True)
            | Q(ambassador__user__email="")
        )
        .values_list("id", flat=True)
    )
    for ambassador_job_id in candidate_end_ids:
        if schedule_ambassador_job_end_15m_reminder(ambassador_job_id):
            scheduled_end_15m += 1

    return {
        "eligible": len(candidate_ids),
        "scheduled_24h": scheduled_24h,
        "scheduled_3h": scheduled_3h,
        "scheduled_15m": scheduled_15m,
        "scheduled_end_15m": scheduled_end_15m,
    }


def reminder_email_due_q(attempts_field: str, now: datetime.datetime) -> Q:
    """Not tried yet, or tried, with tries left, long enough ago."""
    due = Q(**{attempts_field: 0})
    for tries, wait in REMINDER_EMAIL_RETRY_AFTER.items():
        due |= Q(**{attempts_field: tries}, updated_at__lte=now - wait)
    return due


def _claim_reminder(ambassador_job: AmbassadorJob, reminder_field: str) -> bool:
    """Stamp a reminder before it is sent, so two runs cannot both send it."""
    return bool(
        AmbassadorJob.objects.filter(
            pk=ambassador_job.pk, **{f"{reminder_field}__isnull": True}
        ).update(**{reminder_field: _to_utc_aware(timezone.now())})
    )


def _release_reminder(ambassador_job: AmbassadorJob, reminder_field: str) -> None:
    """It did not go out: take the stamp back so the next pass tries again."""
    write_through_a_drop(
        AmbassadorJob.objects.filter(pk=ambassador_job.pk).update,
        **{reminder_field: None},
    )


def _send_ambassador_job_exact_reminder(
    ambassador_job_id: int,
    *,
    expected_trigger_at_iso: str | None,
    hours_before: int,
    reminder_field: str,
    mailer_class,
    reminder_label: str,
) -> int:
    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    if ambassador_job is None or getattr(ambassador_job, reminder_field) is not None:
        return 0

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return 0

    if _shift_called_off(ambassador_job, reminder_label):
        return 0

    attempts_field = _REMINDER_ATTEMPTS_FIELD.get(reminder_field)
    if attempts_field and (
        getattr(ambassador_job, attempts_field, 0) or 0
    ) >= REMINDER_EMAIL_MAX_ATTEMPTS:
        return 0

    current_trigger_at_utc = _event_trigger_at_hours_before_utc(
        ambassador_job,
        hours_before=hours_before,
    )
    if current_trigger_at_utc is None:
        return 0

    if expected_trigger_at_iso:
        expected_trigger_at_utc = datetime.datetime.fromisoformat(expected_trigger_at_iso)
        if current_trigger_at_utc != expected_trigger_at_utc:
            logger.info(
                "Skipping stale %s reminder for ambassador_job=%s: expected=%s current=%s",
                reminder_label,
                ambassador_job_id,
                expected_trigger_at_utc.isoformat(),
                current_trigger_at_utc.isoformat(),
            )
            return 0

    # Tenants whose shift reminders come from the "Send Event Confirmation" tab
    # opt out here, so a BA doesn't get this email AND the confirmation email
    # for the same shift. Checked in the SENDER rather than only in the cron's
    # queryset so no caller can route around it. Push reminders are unaffected —
    # this guard is only on the shared 24h/3h email path.
    if getattr(
        getattr(ambassador_job, "tenant", None), "suppress_job_reminder_emails", False
    ):
        logger.info(
            "Skipping %s reminder email for ambassador_job=%s: tenant=%s uses "
            "event confirmations for shift reminders.",
            reminder_label,
            ambassador_job_id,
            ambassador_job.tenant_id,
        )
        return 0

    ambassador_user = ambassador_job.ambassador.user
    recipient_email = (ambassador_user.email or "").strip()
    if not recipient_email:
        return 0

    mailer = mailer_class(
        ambassador_job=ambassador_job,
        to_emails=[recipient_email],
        recipient_first_name=(ambassador_user.first_name or "").strip() or None,
    )
    if not _claim_reminder(ambassador_job, reminder_field):
        return 0
    try:
        # A try without an answer may have arrived. The next one is the same
        # message to the mail service, so nobody gets it twice.
        with same_message(
            f"job-reminder:{ambassador_job.pk}:{reminder_field}:"
            f"{current_trigger_at_utc.isoformat()}"
        ):
            delivered = mailer.send_now()
    except Exception:  # noqa: BLE001 — a failed try is retried, not fatal
        logger.warning(
            "%s reminder email raised for ambassador_job=%s",
            reminder_label,
            ambassador_job_id,
            exc_info=True,
        )
        delivered = False

    if delivered is False:
        # Not sent: count the try, so a permanently failing address stops
        # after REMINDER_EMAIL_MAX_ATTEMPTS.
        _release_reminder(ambassador_job, reminder_field)
        if attempts_field:
            # updated_at says when the last try was (reminder_email_due_q).
            AmbassadorJob.objects.filter(pk=ambassador_job.pk).update(
                **{attempts_field: F(attempts_field) + 1}, updated_at=timezone.now()
            )
            tried = (getattr(ambassador_job, attempts_field, 0) or 0) + 1
            if tried >= REMINDER_EMAIL_MAX_ATTEMPTS:
                # Staff get this one by email (utils.error_monitor).
                logger.error(
                    "Giving up on %s reminder email for ambassador_job=%s after %s tries",
                    reminder_label,
                    ambassador_job_id,
                    tried,
                )
        return 0

    # None: nobody to send it to. Trying again would not change that.
    return 0 if delivered is None else 1


@job("default", retry=Retry(max=3, interval=[60, 120, 240]))
def send_ambassador_job_24h_reminder(
    ambassador_job_id: int,
    expected_trigger_at_iso: str | None = None,
) -> int:
    return _send_ambassador_job_exact_reminder(
        ambassador_job_id,
        expected_trigger_at_iso=expected_trigger_at_iso,
        hours_before=24,
        reminder_field="reminder_sent_at",
        mailer_class=AmbassadorEventReminderMailer,
        reminder_label="24h",
    )


@job("default", retry=Retry(max=3, interval=[60, 120, 240]))
def send_ambassador_job_3h_reminder(
    ambassador_job_id: int,
    expected_trigger_at_iso: str | None = None,
) -> int:
    return _send_ambassador_job_exact_reminder(
        ambassador_job_id,
        expected_trigger_at_iso=expected_trigger_at_iso,
        hours_before=3,
        reminder_field="reminder_3h_sent_at",
        mailer_class=AmbassadorEventReminder3HoursMailer,
        reminder_label="3h",
    )


def _deliver_ambassador_job_push(
    ambassador_job: AmbassadorJob,
    *,
    title: str,
    message: str,
    url: str,
    data: dict[str, str],
) -> int:
    """Send a shift reminder via OneSignal, then Expo if needed.

    Returns 1 if a device was reached, 0 if the BA has no push subscription
    (attempt complete — the stamp stays so the cron does not retry), or
    -1 on an unexpected OneSignal/Expo failure (caller takes the stamp back).

    Missing/unsubscribed OneSignal players are expected: spark-mobile
    registers Expo tokens, not OneSignal.login. Those must not logger.exception
    (ERROR → Spark alert email).
    """
    user = ambassador_job.ambassador.user
    user_uuid = getattr(user, "uuid", None)
    delivered = False
    unexpected = False

    if user_uuid:
        try:
            body = async_to_sync(one_signal_client.send_push)(
                external_ids=[str(user_uuid)],
                title=title,
                message=message,
                url=url,
                data=data,
            )
            delivered = onesignal_delivered(body)
        except OneSignalError as exc:
            unexpected = True
            logger.warning(
                "OneSignal reminder push failed for ambassador_job=%s: %s",
                ambassador_job.id,
                exc,
            )

    if not delivered:
        try:
            expo_ok = _send_push_to_user_sync(
                user.pk,
                title=title,
                body=message,
                data=data,
            )
            delivered = expo_ok > 0
        except Exception:
            unexpected = True
            logger.warning(
                "Expo reminder push failed for ambassador_job=%s",
                ambassador_job.id,
                exc_info=True,
            )

    if delivered:
        return 1
    if unexpected:
        return -1
    logger.info(
        "No push subscription for ambassador_job=%s user_id=%s",
        ambassador_job.id,
        getattr(user, "id", None),
    )
    return 0


@job("default", retry=Retry(max=3, interval=[60, 120, 240]))
def send_ambassador_job_15m_reminder_push(
    ambassador_job_id: int,
    expected_trigger_at_iso: str | None = None,
) -> int:
    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    if ambassador_job is None or ambassador_job.reminder_15m_sent_at is not None:
        return 0

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return 0

    if _shift_called_off(ambassador_job, "15m"):
        return 0

    current_trigger_at_utc = _event_trigger_at_hours_before_utc(
        ambassador_job,
        hours_before=0,
    )
    if current_trigger_at_utc is None:
        return 0
    current_trigger_at_utc = current_trigger_at_utc - datetime.timedelta(minutes=15)

    if expected_trigger_at_iso:
        expected_trigger_at_utc = datetime.datetime.fromisoformat(expected_trigger_at_iso)
        if current_trigger_at_utc != expected_trigger_at_utc:
            logger.info(
                "Skipping stale %s reminder for ambassador_job=%s: expected=%s current=%s",
                "15m",
                ambassador_job_id,
                expected_trigger_at_utc.isoformat(),
                current_trigger_at_utc.isoformat(),
            )
            return 0

    ambassador_user = ambassador_job.ambassador.user
    user_uuid = getattr(ambassador_user, "uuid", None)
    if not user_uuid:
        return 0

    deep_link = f"spark://my-gigs/{ambassador_job.id}"
    title = "Your event starts in 15 minutes"
    message = f"{ambassador_job.job.name} starts soon. Please head to your location."
    data = {
        "type": "event_starting_soon_15m",
        "job_id": str(ambassador_job.job.id),
        "ambassador_job_id": str(ambassador_job.id),
        "deep_link": deep_link,
    }
    if not _claim_reminder(ambassador_job, "reminder_15m_sent_at"):
        return 0
    result = _deliver_ambassador_job_push(
        ambassador_job,
        title=title,
        message=message,
        url=deep_link,
        data=data,
    )
    if result < 0:
        _release_reminder(ambassador_job, "reminder_15m_sent_at")
        return 0
    return result


@job("default", retry=Retry(max=3, interval=[60, 120, 240]))
def send_ambassador_job_end_15m_reminder_push(
    ambassador_job_id: int,
    expected_trigger_at_iso: str | None = None,
) -> int:
    from ambassadors.models import Attendance

    ambassador_job = _get_ambassador_job_for_reminder(ambassador_job_id)
    if ambassador_job is None or ambassador_job.reminder_end_15m_sent_at is not None:
        return 0

    status_slug = (getattr(ambassador_job.status, "slug", None) or "").strip().lower()
    if status_slug not in REMINDER_ALLOWED_STATUS_SLUGS:
        return 0

    if _shift_called_off(ambassador_job, "end-15m"):
        return 0

    current_event_end_utc = _to_utc_aware(_event_end_datetime(ambassador_job))
    if current_event_end_utc is None:
        return 0
    current_trigger_at_utc = current_event_end_utc + datetime.timedelta(minutes=15)

    if expected_trigger_at_iso:
        expected_trigger_at_utc = datetime.datetime.fromisoformat(expected_trigger_at_iso)
        if current_trigger_at_utc != expected_trigger_at_utc:
            logger.info(
                "Skipping stale %s reminder for ambassador_job=%s: expected=%s current=%s",
                "end-15m",
                ambassador_job_id,
                expected_trigger_at_utc.isoformat(),
                current_trigger_at_utc.isoformat(),
            )
            return 0

    ambassador_user = ambassador_job.ambassador.user
    user_uuid = getattr(ambassador_user, "uuid", None)
    if not user_uuid:
        return 0

    deep_link = f"spark://my-gigs/{ambassador_job.id}"
    has_clock_out = Attendance.objects.filter(
        ambassador_id=ambassador_job.ambassador_id,
        job_id=ambassador_job.job_id,
        attendace_type__slug="clock_out",
    ).exists()
    if has_clock_out:
        title = "Please upload your recap"
        message = (
            f"{ambassador_job.job.name} ended 15 minutes ago. "
            "Please create your recap."
        )
        push_type = "event_ended_recap_15m"
    else:
        title = "Please clock out and upload recap"
        message = (
            f"{ambassador_job.job.name} ended 15 minutes ago. "
            "Clock out now and create your recap."
        )
        push_type = "event_ended_clock_out_recap_15m"

    if not _claim_reminder(ambassador_job, "reminder_end_15m_sent_at"):
        return 0
    result = _deliver_ambassador_job_push(
        ambassador_job,
        title=title,
        message=message,
        url=deep_link,
        data={
            "type": push_type,
            "job_id": str(ambassador_job.job.id),
            "ambassador_job_id": str(ambassador_job.id),
            "deep_link": deep_link,
        },
    )
    if result < 0:
        _release_reminder(ambassador_job, "reminder_end_15m_sent_at")
        return 0
    return result


@job("default", retry=Retry(max=1, interval=[60]))
def send_upcoming_ambassador_event_reminders() -> int:
    logger.warning(
        "Legacy hourly 24h reminder job executed after exact reminder migration. "
        "Canceling legacy schedules and skipping execution."
    )
    cancel_legacy_ambassador_event_reminder_schedules()
    return 0


@job("default", retry=Retry(max=1, interval=[60]))
def send_upcoming_ambassador_event_3h_reminders() -> int:
    logger.warning(
        "Legacy hourly 3h reminder job executed after exact reminder migration. "
        "Canceling legacy schedules and skipping execution."
    )
    cancel_legacy_ambassador_event_reminder_schedules()
    return 0
