"""Cloud Tasks handler endpoints (no JWT, shared-secret protected).

These power the feature-flagged async path for the slow part of recap
approval. When Cloud Tasks is configured, `recaps.mutations.approve_recap` /
`approve_custom_recap` enqueue a task instead of running the client/RMM
notification + PDF generation inline; the Cloud Tasks service then POSTs here
and we run the same notify work in the background.

Security posture (mirrors `digest/cron_views.py`):
  - The request must carry `X-Tasks-Secret` matching `settings.CLOUD_TASKS_SECRET`.
  - Compared with `hmac.compare_digest` (constant-time, no timing side channel).
  - FAIL CLOSED: if the secret env var is unset/empty, OR the header is missing
    or doesn't match, we return 403. An unconfigured deployment can never have
    this endpoint do work — only Cloud Tasks holding the secret can.
  - CSRF-exempt: it's a server-to-server call authenticated by the secret, not
    a browser session.

This endpoint sends emails. To avoid Cloud Tasks retrying and re-sending
duplicate emails, we ALWAYS return HTTP 200 once we've *attempted* the notify
(any error is caught + logged here). When somebody's email did not go out, the
endpoint queues the same recap again itself, later and only a few times
(`RECAP_EMAIL_WAITS`): the queue's own retries follow each other within a second,
which does not outlast an outage. A later try leaves out the people who got it.
"""

from __future__ import annotations

import hmac
import json
import logging

from django.conf import settings
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
)
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

logger = logging.getLogger(__name__)

# How long to wait, in seconds, before each new try of a recap email that did not
# go out: 10 minutes, 1, 4 and 12 hours. All within the day
# (`utils.mailer.SAME_MESSAGE_FOR`) in which an email without an answer may be
# tried again.
RECAP_EMAIL_WAITS = (600, 3600, 4 * 3600, 12 * 3600)


def _secret_ok(request: HttpRequest) -> bool:
    """Constant-time check of the X-Tasks-Secret header. Fails closed.

    Returns False when the secret isn't configured (so the endpoint refuses to
    do anything in an environment where the feature is off), or when the
    provided header is missing/empty/mismatched.
    """
    expected = getattr(settings, "CLOUD_TASKS_SECRET", "") or ""
    if not expected:
        # Fail closed: an unconfigured secret means the feature is off and this
        # email-sending endpoint must reject everything.
        logger.error(
            "CLOUD_TASKS_SECRET is not configured — refusing tasks call."
        )
        return False
    provided = request.headers.get("X-Tasks-Secret", "") or ""
    return hmac.compare_digest(str(provided), str(expected))


def _recap_email_tries(body: dict) -> int:
    """How often this recap email was tried before this call."""
    tries = body.get("tries")
    return tries if isinstance(tries, int) and not isinstance(tries, bool) and tries > 0 else 0


def _other_missing_recaps(recap_kind: str, recap_id: int) -> str:
    """The other recaps in the same trouble, for the message to staff.

    Staff get one email an hour about one kind of error, and recaps that were
    approved together also run out of tries together. So the first message names
    them all.
    """
    from recaps.mutation_parts.notify import recaps_whose_email_is_missing

    try:
        others = [
            name
            for name in recaps_whose_email_is_missing()
            if name != f"{recap_kind} recap={recap_id}"
        ]
    except Exception:  # noqa: BLE001 — this recap must be named whatever happens
        logger.warning("Could not list the other recaps without their email", exc_info=True)
        return ""
    if not others:
        return ""
    more = f" and {len(others) - 50} more" if len(others) > 50 else ""
    return (
        " These did not reach everybody so far either (Spark still tries the newer "
        f"ones itself): {', '.join(others[:50])}{more}."
    )


def try_recap_email_later(recap_id: int, recap_kind: str, html_only: bool, tries: int) -> None:
    """Queue this one recap again, or tell staff when it was tried often enough."""
    from utils.cloud_tasks import enqueue

    if tries < len(RECAP_EMAIL_WAITS) and enqueue(
        "/api/tasks/recap-approved-notify",
        {
            "recap_id": recap_id,
            "recap_kind": recap_kind,
            "html_only": html_only,
            "tries": tries + 1,
        },
        schedule_delay_seconds=RECAP_EMAIL_WAITS[tries],
    ):
        logger.warning(
            "Recap email for %s recap=%s goes out again in %s minutes",
            recap_kind,
            recap_id,
            RECAP_EMAIL_WAITS[tries] // 60,
        )
        return
    # Staff get this one by email (utils.error_monitor).
    logger.error(
        "The email that a recap is ready did not go out to everybody, and Spark "
        "will not try it again. Look in Resend who got it, and send the others "
        "the link by hand: %s recap=%s, tries=%s.%s",
        recap_kind,
        recap_id,
        tries + 1,
        _other_missing_recaps(recap_kind, recap_id),
    )


def _cloud_tasks_retry_count(request: HttpRequest) -> int:
    try:
        return int(request.headers.get("X-CloudTasks-TaskRetryCount", "0") or 0)
    except ValueError:
        return 0


@csrf_exempt
@require_http_methods(["POST"])
async def recap_approved_notify_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/recap-approved-notify`.

    Body JSON: {"recap_id": int, "recap_kind": "legacy" | "custom"}, and
    "tries" when an earlier call could not send it.

    Runs `_notify_recap_approved_to_rmm_or_clients` for the recap — the same
    client/RMM email + PDF work the inline approval path runs. Returns 403
    without the correct shared secret; otherwise always 200 after attempting
    the notify (so Cloud Tasks doesn't retry and double-send). When an email
    did not go out, the same recap is queued again for later.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    # Imported lazily so the URLConf/handler stays importable even if recaps'
    # mutation module has heavier import-time costs, and to keep this module
    # dependency-light.
    from utils.db import run_offthread

    from recaps import models
    from recaps.aggregates import put_away
    from recaps.mutations import (
        _ensure_recap_pdf_for_notify,
        _notify_recap_approved_to_rmm_or_clients,
    )
    from recaps.mutation_parts.notify import is_torch_portal_recap

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        # Malformed payloads aren't retryable — 200 so Cloud Tasks drops it.
        logger.warning("recap-approved-notify: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    recap_id = body.get("recap_id")
    recap_kind = body.get("recap_kind")
    html_only = bool(body.get("html_only"))
    # This view always answers 200, so Cloud Tasks only retries when the last
    # attempt never answered — the instance died (PDF render OOM). Retrying the
    # PDF crashes every request on the new instance too, so send link-only.
    retry_count = _cloud_tasks_retry_count(request)
    if retry_count > 0 and not html_only:
        logger.warning(
            "recap-approved-notify: retry %s for %s recap=%s — sending link-only",
            retry_count,
            recap_kind,
            recap_id,
        )
        html_only = True
    if not isinstance(recap_id, int) or recap_kind not in ("legacy", "custom"):
        logger.warning(
            "recap-approved-notify: bad payload recap_id=%r recap_kind=%r",
            recap_id,
            recap_kind,
        )
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    model = models.CustomRecap if recap_kind == "custom" else models.Recap
    tries = _recap_email_tries(body)

    try:
        # Same select_related the approve flow re-fetches with so the notify
        # (and PDF) work hits no extra queries.
        recap = await run_offthread(
            model.objects.select_related(
                "event",
                "event__tenant",
                "event__rmm_asigned",
                "event__timezone",
                "event__request",
                "event__request__created_by",
                "job",
                "retailer",
                "timezone",
                "ambassador",
                "ambassador__user",
            ).get,
            id=recap_id,
        )
        # Staff may have taken the approval back while this waited. Only a portal
        # recap goes to its people before it is approved.
        taken_back = (
            tries > 0
            and not recap.approved
            and not await run_offthread(is_torch_portal_recap, recap)
        )
    except model.DoesNotExist:
        # The recap vanished between enqueue and handling — nothing to do, and
        # retrying won't help. 200 so the task is acked and not re-sent.
        logger.warning(
            "recap-approved-notify: %s id=%s not found.", recap_kind, recap_id
        )
        return JsonResponse({"ok": False, "error": "not-found"}, status=200)
    except Exception:  # noqa: BLE001 — the queue's own retries are over within a second
        logger.exception(
            "recap-approved-notify could not read %s recap=%s", recap_kind, recap_id
        )
        await run_offthread(try_recap_email_later, recap_id, recap_kind, html_only, tries)
        return JsonResponse({"ok": True})
    if taken_back:
        return JsonResponse({"ok": True})

    try:
        # Put away since it was queued, or everybody has it by now: no email, so
        # no PDF either.
        told = getattr(recap, "client_notified_at", None)
        if not html_only and not told and not put_away(recap):
            # A photo may have been taken off since the first try. If the new PDF
            # cannot be made, the email goes without one and not with the old one.
            await _ensure_recap_pdf_for_notify(recap, **({"force": True} if tries else {}))
        outcome = await _notify_recap_approved_to_rmm_or_clients(recap, html_only=html_only)
    except Exception:  # noqa: BLE001 — best-effort; never trigger a Cloud Tasks retry
        logger.exception(
            "recap-approved-notify failed for %s recap=%s",
            recap_kind,
            recap_id,
        )
        outcome = False
    if outcome is False:
        await run_offthread(try_recap_email_later, recap_id, recap_kind, html_only, tries)

    # Always 200 after attempting the (best-effort, deduped) notify so Cloud
    # Tasks acks the task and does not retry / re-send duplicate emails.
    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
async def checkin_recap_finalize_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/checkin-recap-finalize`.

    Body JSON: ``{"recap_id": int}``. Runs DQ + notify + walk-up auto-link.
    ``"notify": false`` (photos added to a filed recap) sends no email.
    Returns 200 after attempt. On failure Cloud Tasks may retry (status
    stays ``failed`` until a later attempt succeeds).
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from ambassadors.finalize_recap import run_finalize_recap
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("checkin-recap-finalize: bad json")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    recap_id = body.get("recap_id") if isinstance(body, dict) else None
    if not isinstance(recap_id, int):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        ok = await run_offthread(
            run_finalize_recap, recap_id, notify=body.get("notify") is not False
        )
    except Exception:
        logger.exception("checkin-recap-finalize failed recap=%s", recap_id)
        # Non-200 so Cloud Tasks retries transient failures.
        return JsonResponse({"ok": False}, status=500)

    if not ok:
        return JsonResponse({"ok": False}, status=500)
    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
async def heic_convert_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/heic-convert`.

    Body JSON: ``{"kind": "blob"|"legacy", "heic_blob_name": "...", ...}``.
    Runs HEIC→JPG after the upload transaction has committed.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from recaps.heic_conversion import run_heic_convert_payload
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("heic-convert: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict) or not body.get("heic_blob_name"):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        await run_offthread(run_heic_convert_payload, body)
    except Exception:
        logger.exception("heic-convert failed payload=%s", body)

    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
async def connecteam_import_recap_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/connecteam-import-recap`.

    Body JSON: job_id, blob_name, event_id, template_id, user_id, name.
    Always 200 after attempting so Cloud Tasks does not retry a half-import.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from recaps.mutation_parts.connecteam import run_connecteam_import_task

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("connecteam-import: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict) or not body.get("job_id"):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        await run_connecteam_import_task(body)
    except Exception:
        logger.exception("connecteam-import failed job=%s", body.get("job_id"))

    return JsonResponse({"ok": True})


@csrf_exempt
@require_http_methods(["POST"])
async def recap_deck_build_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/recap-deck-build`.

    Body JSON: ``{"deck": int}``. Writes the summary, takeaways and next
    steps of a client recap deck left ``building``
    (`recap_decks.builder.finish_build`). Sends nothing. Safe to run twice:
    the build is claimed, and the `build-recap-decks` cron is the fallback.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from recap_decks.builder import finish_build
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)
    deck_id = body.get("deck") if isinstance(body, dict) else None
    if not isinstance(deck_id, int):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)
    try:
        outcome = await run_offthread(finish_build, deck_id)
    except Exception:
        logger.exception("recap-deck-build failed deck=%s", deck_id)
        # 200: the cron picks the deck up again; no retry storm.
        return JsonResponse({"ok": False}, status=200)
    return JsonResponse({"ok": True, "outcome": outcome})


@csrf_exempt
@require_http_methods(["POST"])
async def marketing_close_sync_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/marketing-close-sync`.

    Body JSON matches :func:`sales_assist.marketing_lead.queue_self_serve_close_sync`
    payload. Always 200 after attempting so Cloud Tasks does not retry a
    half-synced lead into duplicate notes.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from sales_assist.marketing_lead import run_self_serve_close_sync_job
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("marketing-close-sync: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict) or not body.get("tenant_id"):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        result = await run_offthread(run_self_serve_close_sync_job, body)
    except Exception:
        logger.exception(
            "marketing-close-sync failed tenant_id=%s", body.get("tenant_id")
        )
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True, "reason": result.get("reason", "")})


@csrf_exempt
@require_http_methods(["POST"])
async def resolve_event_map_point_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/resolve-event-map-point`.

    Body JSON: ``{"event_id": int}``. Best-effort store resolution and
    store numbers via :func:`events.recap_store_geocoder.resolve_after_recap`.
    Always returns 200 after attempting so Cloud Tasks does not retry-storm.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from events.recap_store_geocoder import resolve_after_recap
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("resolve-event-map-point: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    event_id = body.get("event_id") if isinstance(body, dict) else None
    if not isinstance(event_id, int):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        res = await run_offthread(resolve_after_recap, event_id)
    except Exception:  # noqa: BLE001
        logger.exception("resolve-event-map-point failed event_id=%s", event_id)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True, "outcome": res.outcome})


@csrf_exempt
@require_http_methods(["POST"])
async def refresh_weekly_summary_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/refresh-weekly-summary`.

    Body JSON: ``{"event_id": int, "tenant_id"?: int}``. Best-effort weekly
    summary catch-up / auto-refresh for already-finished weeks via
    :func:`recaps.weekly_summary.refresh_finished_week_for_event`.
    Always returns 200 after attempting so Cloud Tasks does not retry-storm.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from recaps.weekly_summary import refresh_finished_week_for_event
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("refresh-weekly-summary: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    event_id = body.get("event_id") if isinstance(body, dict) else None
    raw_tenant_id = body.get("tenant_id") if isinstance(body, dict) else None
    if not isinstance(event_id, int):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)
    tenant_id = raw_tenant_id if isinstance(raw_tenant_id, int) else None

    try:
        res = await run_offthread(
            refresh_finished_week_for_event,
            event_id,
            tenant_id=tenant_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("refresh-weekly-summary failed event_id=%s", event_id)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse(
        {
            "ok": True,
            "written": (res or {}).get("written", 0),
            "refreshed": (res or {}).get("refreshed", 0),
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
async def sheets_mirror_request_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/sheets-mirror-request`.

    Body JSON: ``{"request_id": int}``. Mirrors one Request row to its tenant's
    linked Google Sheet off live Cloud Run request workers. Always returns HTTP
    200 after attempting (``upsert_request_row`` already retries transient 429/5xx
    errors 3x and records sync status on the tenant; misconfigured sheets should
    not trigger Cloud Tasks retry storms).
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from utils.db import run_offthread
    from utils.sheets_mirror import mirror_request_by_id

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("sheets-mirror-request: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    request_id = body.get("request_id") if isinstance(body, dict) else None
    if not isinstance(request_id, int) or isinstance(request_id, bool):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        ok = await run_offthread(mirror_request_by_id, request_id)
    except Exception:  # noqa: BLE001
        logger.exception("sheets-mirror-request failed request_id=%s", request_id)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": bool(ok), "request_id": request_id})


@csrf_exempt
@require_http_methods(["POST"])
async def generate_thumbs_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/generate-thumbs`.

    Body JSON: ``{"blobs": [str, ...], "widths"?: [400, 800], "prefer_webp"?: bool}``.
    Runs Pillow EXIF-aware thumbnail generation off live HTTP workers. Always
    returns HTTP 200 after attempting so a corrupt blob never retry-storms.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from utils.db import run_offthread
    from utils.thumb_views import ALLOWED_WIDTHS, ensure_photo_thumbs

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        logger.warning("generate-thumbs: could not parse request body.")
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    raw_blobs = body.get("blobs")
    if isinstance(raw_blobs, str):
        raw_blobs = [raw_blobs]
    if not isinstance(raw_blobs, list):
        single = body.get("blob")
        raw_blobs = [single] if isinstance(single, str) else []

    blobs = [
        b.strip()
        for b in raw_blobs
        if isinstance(b, str) and b.strip()
    ][:50]
    if not blobs:
        return JsonResponse({"ok": True, "generated": 0})

    raw_widths = body.get("widths")
    if isinstance(raw_widths, list):
        widths = tuple(
            w for w in raw_widths if isinstance(w, int) and w in ALLOWED_WIDTHS
        ) or ALLOWED_WIDTHS
    else:
        widths = ALLOWED_WIDTHS

    prefer_webp = bool(body.get("prefer_webp", True))

    def _run_thumbs() -> int:
        count = 0
        for blob in dict.fromkeys(blobs):
            try:
                written = ensure_photo_thumbs(
                    blob, widths=widths, prefer_webp=prefer_webp
                )
                count += len(written)
            except Exception:  # noqa: BLE001
                logger.warning("generate-thumbs failed for blob=%r", blob, exc_info=True)
        return count

    generated = await run_offthread(_run_thumbs)

    return JsonResponse({"ok": True, "blobs": len(blobs), "generated": generated})


@csrf_exempt
@require_http_methods(["POST"])
async def webhook_deliver_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/webhook-deliver`.

    Delivers one outbound webhook attempt via ``pilot.webhooks.deliver_webhook_task_payload``
    which handles signing, SSRF checks, audit logging, auto-pause, and exponential
    backoff retry scheduling. Always returns 200 so Cloud Tasks does not double-retry
    on top of our explicit schedule_delay_seconds backoff ladder.
    """
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from pilot.webhooks import deliver_webhook_task_payload
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    endpoint_uuid = str(body.get("endpoint_uuid") or "").strip()
    event_type = str(body.get("event_type") or "").strip()
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    attempt = body.get("attempt") or 1
    event_id = str(body.get("event_id") or "").strip() or None
    if not endpoint_uuid or not event_type:
        return JsonResponse({"ok": False, "error": "missing-fields"}, status=200)

    try:
        delivery = await run_offthread(
            deliver_webhook_task_payload,
            endpoint_uuid=endpoint_uuid,
            event_type=event_type,
            data=data,
            attempt=int(attempt),
            event_id=event_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("webhook-deliver failed endpoint=%s event=%s", endpoint_uuid, event_type)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse(
        {
            "ok": bool(delivery and delivery.status == "delivered"),
            "status": delivery.status if delivery else "skipped",
            "httpStatus": delivery.http_status if delivery else None,
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
async def regional_alert_dispatch_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/regional-alert-dispatch`."""
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from pilot.regional_alerts import dispatch_regional_shelf_alerts
    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict) or not body.get("tenant_id"):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        count = await run_offthread(
            dispatch_regional_shelf_alerts,
            tenant_id=int(body["tenant_id"]),
            store_name=str(body.get("store_name") or ""),
            state_code=str(body.get("state_code") or ""),
            event_date=str(body.get("event_date") or ""),
            product_on_shelf=body.get("product_on_shelf"),
            out_of_stock_gap=body.get("out_of_stock_gap"),
            price_tag_visible=body.get("price_tag_visible"),
            observed_price=body.get("observed_price"),
            photo_url=body.get("photo_url"),
            sync=True,
        )
    except Exception:  # noqa: BLE001
        logger.exception("regional-alert-dispatch failed")
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True, "matched": count})


@csrf_exempt
@require_http_methods(["POST"])
async def calendar_sync_ambassador_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/calendar-sync-ambassador`."""
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    event_id = body.get("event_id") if isinstance(body, dict) else None
    if not isinstance(event_id, int) or isinstance(event_id, bool):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        from events.jobs.google_calendar_jobs import EventGoogleCalendarJob

        await run_offthread(lambda: EventGoogleCalendarJob(event_id).send_to_ambassadors())
    except Exception:  # noqa: BLE001
        logger.warning("calendar-sync-ambassador failed event=%s", event_id, exc_info=True)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True, "event_id": event_id})


@csrf_exempt
@require_http_methods(["POST"])
async def notify_nearby_bas_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/notify-nearby-bas`."""
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    job_id = body.get("job_id") if isinstance(body, dict) else None
    if not isinstance(job_id, int) or isinstance(job_id, bool):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        from jobs.notifications import _run_notify_nearby_bas_task

        await run_offthread(_run_notify_nearby_bas_task, job_id)
    except Exception:  # noqa: BLE001
        logger.warning("notify-nearby-bas failed job=%s", job_id, exc_info=True)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True, "job_id": job_id})


@csrf_exempt
@require_http_methods(["POST"])
async def send_push_view(request: HttpRequest) -> HttpResponse:
    """POST `/api/tasks/send-push`."""
    if not _secret_ok(request):
        return HttpResponseForbidden("Forbidden")

    from utils.db import run_offthread

    try:
        body = json.loads((request.body or b"").decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "bad-json"}, status=200)

    if not isinstance(body, dict) or not body.get("user_id"):
        return JsonResponse({"ok": False, "error": "bad-payload"}, status=200)

    try:
        from ambassadors.push import _send_push_to_user_sync

        await run_offthread(
            _send_push_to_user_sync,
            body["user_id"],
            title=str(body.get("title") or ""),
            body=str(body.get("body") or ""),
            data=body.get("data") if isinstance(body.get("data"), dict) else {},
        )
    except Exception:  # noqa: BLE001
        logger.warning("send-push task failed user=%s", body.get("user_id"), exc_info=True)
        return JsonResponse({"ok": False}, status=200)

    return JsonResponse({"ok": True})
