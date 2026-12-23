"""Retryable check-in finalize (DQ guard + admin/crew notify).

The CustomRecap row is already committed before finalize runs. Status is
persisted so silent post-submit gaps are visible and Cloud Tasks can retry.
"""

from __future__ import annotations

import logging

from django.utils import timezone

logger = logging.getLogger(__name__)

FINALIZE_PENDING = "pending"
FINALIZE_OK = "ok"
FINALIZE_FAILED = "failed"

# Structured metric key — greppable in Cloud Logging / Spark alerts.
METRIC_FINALIZE_FAILED = "spark.metric=finalize_recap_failed"
METRIC_FINALIZE_OK = "spark.metric=finalize_recap_ok"


def _set_status(recap_id: int, status: str, error: str = "") -> None:
    from recaps.models import CustomRecap

    CustomRecap.objects.filter(pk=recap_id).update(
        finalize_status=status,
        finalize_error=(error or "")[:2000],
        finalize_attempted_at=timezone.now(),
    )


def _read_comments_and_write_note(recap_id: int) -> None:
    """Shopper comments and the staff review note, after the recap is finalized.

    Extras: a failure is logged and nothing else. It never changes the finalize
    status, so it can't make Cloud Tasks run the job, and its emails, again.
    """
    from recaps.recap_ai import prepare_recap_ai
    from utils.db import close_thread_connections, fresh_db_connection

    try:
        fresh_db_connection(prepare_recap_ai)(int(recap_id), True)
    except Exception:  # noqa: BLE001
        logger.warning(
            "checkin recap: comments and note skipped id=%s", recap_id, exc_info=True
        )
    finally:
        close_thread_connections()


def run_finalize_recap(
    recap_id: int, *, with_ai: bool = True, notify: bool = True
) -> bool:
    """Run DQ + notify steps with fresh DB connections. Returns True on full ok.

    ``with_ai`` then reads the shopper comments and prepares the review note.
    Off when a person is waiting on this call.

    ``notify`` is off when photos were added to a recap already filed: people
    were told when it was filed. Every other step still runs.
    """
    from asgiref.sync import async_to_sync

    from ambassadors.checkin_web import notify_checkin_recap_submitted
    from events.walkin_link import try_link_orphan_event
    from recaps import models as rmodels
    from recaps.mutations import (
        _compute_recap_data_quality_flags,
        _guard_recap_data_quality,
        _notify_recap_ready_for_review_to_admins,
    )
    from utils.db import close_thread_connections, fresh_db_connection
    from utils.outbound import block_if_suppressed

    if block_if_suppressed("recap submitted notifications", recap_id):
        close_thread_connections()
        try:
            fresh_db_connection(_set_status)(recap_id, FINALIZE_OK, "suppressed")
        finally:
            close_thread_connections()
        return True

    errors: list[str] = []

    def _run() -> None:
        _set_status(recap_id, FINALIZE_PENDING)
        recap = rmodels.CustomRecap.objects.select_related(
            "created_by", "event", "tenant"
        ).get(id=recap_id)
        created_by = recap.created_by
        try:
            if notify:
                async_to_sync(_guard_recap_data_quality)(recap)
            else:
                # The same check and stored flags, without the alert email.
                _compute_recap_data_quality_flags(recap)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "checkin recap: data-quality guard failed id=%s", recap_id
            )
            errors.append(f"dq:{exc}")
        try:
            if notify:
                async_to_sync(_notify_recap_ready_for_review_to_admins)(
                    recap, created_by
                )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "checkin recap: notify-admins failed id=%s", recap_id
            )
            errors.append(f"notify:{exc}")
        try:
            if notify:
                notify_checkin_recap_submitted(recap)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "checkin recap: crew notify failed id=%s", recap_id
            )
            errors.append(f"crew:{exc}")
        event_id = getattr(recap, "event_id", None)
        if event_id:
            try:
                try_link_orphan_event(int(event_id))
            except Exception as exc:  # noqa: BLE001
                logger.exception(
                    "checkin recap: walkin auto-link failed id=%s", recap_id
                )
                errors.append(f"link:{exc}")

        try:
            from recaps.store_signals import extract_and_save_recap_store_signals

            extract_and_save_recap_store_signals(int(recap_id))
        except Exception:  # noqa: BLE001 — advisory signal pass never fails finalize
            logger.warning(
                "checkin recap: store signal extract skipped id=%s",
                recap_id,
                exc_info=True,
            )

        if event_id:
            try:
                from events.recap_store_geocoder import resolve_event_store_location

                resolve_event_store_location(int(event_id))
            except Exception:  # noqa: BLE001 — best-effort enrichment never fails finalize
                logger.warning(
                    "checkin recap: store resolution skipped id=%s",
                    recap_id,
                    exc_info=True,
                )

        # Last: linking and store resolution above can add the address it uses.
        from recaps.store_numbers import fill_quietly

        fill_quietly(int(recap_id))

        if errors:
            logger.error(
                "%s recap_id=%s steps=%s",
                METRIC_FINALIZE_FAILED,
                recap_id,
                ";".join(errors)[:500],
            )
            _set_status(recap_id, FINALIZE_FAILED, "; ".join(errors)[:2000])
        else:
            logger.info("%s recap_id=%s", METRIC_FINALIZE_OK, recap_id)
            _set_status(recap_id, FINALIZE_OK)

    close_thread_connections()
    try:
        fresh_db_connection(_run)()
    except Exception as exc:  # noqa: BLE001
        logger.exception(
            "%s checkin recap: finalize body failed id=%s",
            METRIC_FINALIZE_FAILED,
            recap_id,
        )
        close_thread_connections()
        try:
            fresh_db_connection(_set_status)(recap_id, FINALIZE_FAILED, str(exc))
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        close_thread_connections()

    if with_ai:
        _read_comments_and_write_note(recap_id)
    return not errors


def enqueue_finalize_recap(recap_id: int, *, notify: bool = True) -> None:
    """Enqueue finalize via Cloud Tasks, else run on a worker thread.

    ``notify``: see :func:`run_finalize_recap`."""
    import concurrent.futures

    from recaps.recap_ai import start_recap_ai
    from utils.cloud_tasks import enqueue_or_background

    path = "/api/tasks/checkin-recap-finalize"
    payload: dict[str, object] = {"recap_id": int(recap_id)}
    if not notify:
        payload["notify"] = False

    def _fallback() -> None:
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                # This can run inside the filing request, so the AI steps wait
                # for their own thread below.
                ex.submit(
                    run_finalize_recap, recap_id, with_ai=False, notify=notify
                ).result(timeout=90)
        except Exception:  # noqa: BLE001
            logger.exception(
                "%s checkin recap: finalize thread failed id=%s",
                METRIC_FINALIZE_FAILED,
                recap_id,
            )
            try:
                from utils.db import close_thread_connections, fresh_db_connection

                close_thread_connections()
                fresh_db_connection(_set_status)(
                    recap_id, FINALIZE_FAILED, "thread failed"
                )
            except Exception:  # noqa: BLE001
                pass
        start_recap_ai(recap_id, True)

    enqueue_or_background(path, payload, _fallback)
