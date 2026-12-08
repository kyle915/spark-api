"""One-tap No-Show Rescue Claim endpoint (zero DB migrations).

When a no-show backup cascade alerts top backup BAs via SMS/email, each BA
receives a signed 1-tap link (`/rescue/<token>` on client origin) backed by:
  - `GET  /api/public/rescue/<token>`       — shift summary + claim eligibility
  - `POST /api/public/rescue/<token>/claim` — atomic select_for_update claim

The first responder to tap Claim is automatically booked (`AmbassadorEvent`),
`NoShowCascadeAlert` flips to `status="covered"`, ops is emailed, and other
texted backup BAs get a short "shift covered — thank you!" update.
"""

from __future__ import annotations

import logging
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

RESCUE_TOKEN_SALT = "staffing.noshow_rescue.v1"
RESCUE_TOKEN_MAX_AGE_SECONDS = 48 * 60 * 60


def mint_rescue_token(alert_id: int, ba_id: int) -> str:
    signer = signing.TimestampSigner(salt=RESCUE_TOKEN_SALT)
    return signer.sign(f"{int(alert_id)}:{int(ba_id)}")


def verify_rescue_token(token: str) -> tuple[int, int] | None:
    if not token or not str(token).strip():
        return None
    signer = signing.TimestampSigner(salt=RESCUE_TOKEN_SALT)
    try:
        raw = signer.unsign(str(token).strip(), max_age=RESCUE_TOKEN_MAX_AGE_SECONDS)
    except (signing.SignatureExpired, signing.BadSignature):
        return None
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def rescue_claim_url(token: str) -> str:
    base = (
        getattr(settings, "PUBLIC_CHECKIN_BASE_URL", None)
        or "https://client.igniteproductions.co"
    ).rstrip("/")
    return f"{base}/rescue/{token}"


def _format_shift_payload(alert, ba) -> dict[str, Any]:
    event = alert.event
    tenant = alert.tenant
    user = getattr(ba, "user", None)
    ba_name = (
        f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
    ).strip() or (getattr(user, "email", "") or "Ambassador")

    start_dt = getattr(event, "start_time", None) or getattr(event, "date", None)
    end_dt = getattr(event, "end_time", None)
    shift_date = start_dt.date().isoformat() if start_dt else ""
    start_str = start_dt.strftime("%I:%M %p").lstrip("0") if start_dt else ""
    end_str = end_dt.strftime("%I:%M %p").lstrip("0") if end_dt else ""

    from ambassadors.models import AmbassadorEvent

    already_assigned = AmbassadorEvent.objects.filter(
        event_id=event.id,
        ambassador_id=ba.id,
        is_approved=True,
    ).exists()

    claimed_by_name = ""
    for entry in alert.delivery_audit or []:
        if isinstance(entry, dict) and entry.get("channel") == "rescue_claim":
            claimed_by_name = str(entry.get("recipient") or "")
            break

    is_open = alert.status in {alert.STATUS_OPEN, alert.STATUS_DISPATCHED}
    can_claim = bool(is_open and not already_assigned)

    from ambassadors.draft_reminders import standing_checkin_url

    checkin_link = standing_checkin_url(event) or ""

    return {
        "ok": True,
        "alertUuid": str(alert.uuid),
        "status": alert.status,
        "canClaim": can_claim,
        "alreadyAssignedToYou": already_assigned,
        "claimedByName": claimed_by_name,
        "brandName": getattr(tenant, "name", "") or "Spark",
        "venue": (getattr(event, "name", "") or "Activation Shift").strip(),
        "address": (getattr(event, "address", "") or "").strip(),
        "shiftDate": shift_date,
        "startTime": start_str,
        "endTime": end_str,
        "baName": ba_name,
        "checkinUrl": checkin_link if already_assigned else "",
    }


@method_decorator(csrf_exempt, name="dispatch")
class PublicRescueDetailView(View):
    """GET `/api/public/rescue/<token>` — read shift details for 1-tap claim."""

    def get(self, request: HttpRequest, token: str) -> JsonResponse:
        parsed = verify_rescue_token(token)
        if parsed is None:
            return JsonResponse(
                {"ok": False, "error": "This backup shift link has expired or is invalid."},
                status=404,
            )
        alert_id, ba_id = parsed
        from ambassadors.models import Ambassador
        from staffing.models import NoShowCascadeAlert

        alert = (
            NoShowCascadeAlert.objects.select_related("event", "tenant")
            .filter(id=alert_id)
            .first()
        )
        ba = Ambassador.objects.select_related("user").filter(id=ba_id).first()
        if alert is None or ba is None:
            return JsonResponse(
                {"ok": False, "error": "Backup shift alert not found."},
                status=404,
            )
        resp = JsonResponse(_format_shift_payload(alert, ba))
        resp["Cache-Control"] = "private, no-store"
        return resp


@method_decorator(csrf_exempt, name="dispatch")
class PublicRescueClaimView(View):
    """POST `/api/public/rescue/<token>/claim` — atomic 1-tap backup booking."""

    def post(self, request: HttpRequest, token: str) -> JsonResponse:
        parsed = verify_rescue_token(token)
        if parsed is None:
            return JsonResponse(
                {"ok": False, "error": "This backup shift link has expired or is invalid."},
                status=404,
            )
        alert_id, ba_id = parsed
        from ambassadors.draft_reminders import standing_checkin_url
        from ambassadors.models import Ambassador, AmbassadorEvent
        from events.models import Event
        from staffing.cascade import (
            _ops_alert_emails,
            _send_email_fail_open,
            _send_sms_fail_open,
        )
        from staffing.models import NoShowCascadeAlert

        now = timezone.now()
        now_iso = now.isoformat()

        with transaction.atomic():
            alert = (
                NoShowCascadeAlert.objects.select_for_update()
                .select_related("event", "tenant")
                .filter(id=alert_id)
                .first()
            )
            if alert is None:
                return JsonResponse(
                    {"ok": False, "error": "Backup shift alert not found."},
                    status=404,
                )
            Event.objects.select_for_update().filter(id=alert.event_id).first()
            ba = Ambassador.objects.select_related("user").filter(id=ba_id).first()
            if ba is None or ba.user_id is None:
                return JsonResponse(
                    {"ok": False, "error": "Ambassador profile not found."},
                    status=404,
                )

            existing_for_ba = AmbassadorEvent.objects.filter(
                event_id=alert.event_id,
                ambassador_id=ba.id,
                is_approved=True,
            ).exists()
            if existing_for_ba and alert.status == NoShowCascadeAlert.STATUS_COVERED:
                payload = _format_shift_payload(alert, ba)
                payload["message"] = "You're already confirmed for this shift!"
                return JsonResponse(payload)

            if alert.status not in {
                NoShowCascadeAlert.STATUS_OPEN,
                NoShowCascadeAlert.STATUS_DISPATCHED,
            }:
                payload = _format_shift_payload(alert, ba)
                payload["ok"] = False
                payload["alreadyCovered"] = True
                payload["error"] = (
                    "Another ambassador already claimed this shift — thank you for checking!"
                )
                return JsonResponse(payload, status=409)

            ae, created = AmbassadorEvent.objects.get_or_create(
                ambassador=ba,
                event=alert.event,
                defaults={
                    "tenant": alert.tenant,
                    "is_approved": True,
                    "source": AmbassadorEvent.SOURCE_CLAIM,
                    "confirmed_at": now,
                    "created_by": ba.user,
                    "updated_by": ba.user,
                },
            )
            if not created:
                ae.is_approved = True
                ae.confirmed_at = now
                ae.updated_by = ba.user
                ae.save(update_fields=["is_approved", "confirmed_at", "updated_by"])

            user = ba.user
            ba_name = (
                f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
            ).strip() or (getattr(user, "email", "") or f"BA #{ba.id}")

            audit = list(alert.delivery_audit or [])
            audit.append(
                {
                    "channel": "rescue_claim",
                    "role": "backup_ba",
                    "recipient": ba_name,
                    "baId": str(ba.id),
                    "baUuid": str(ba.uuid),
                    "status": "claimed",
                    "detail": "1-tap rescue link claim",
                    "at": now_iso,
                }
            )
            alert.status = NoShowCascadeAlert.STATUS_COVERED
            alert.resolved_at = now
            alert.delivery_audit = audit
            note_line = f"Covered via 1-tap rescue claim by {ba_name} at {now_iso}."
            alert.notes = f"{alert.notes}\n{note_line}".strip() if alert.notes else note_line
            alert.save(update_fields=["status", "resolved_at", "delivery_audit", "notes", "updated_at"])

        # Post-commit fail-open notifications to ops, claiming BA, and other backup BAs.
        brand_name = getattr(alert.tenant, "name", "Spark")
        venue = (getattr(alert.event, "name", "") or "Activation Shift").strip()
        checkin_link = standing_checkin_url(alert.event) or ""

        for ops_email in _ops_alert_emails(alert.event):
            _send_email_fail_open(
                to_email=ops_email,
                subject=f"[Spark Shift Covered] {brand_name} — {venue} ({ba_name})",
                body=(
                    f"Good news — {ba_name} claimed the no-show backup shift at "
                    f"{venue} ({brand_name}) via the 1-tap rescue link and is now booked.\n"
                ),
                role="ops",
                now_iso=now_iso,
                dry_run=False,
            )

        if getattr(ba, "phone", None):
            _send_sms_fail_open(
                phone=ba.phone,
                recipient_label=ba_name,
                body=(
                    f"Spark Confirmed: You're booked for {brand_name} at {venue}!"
                    + (f" Check in here: {checkin_link}" if checkin_link else "")
                ),
                role="backup_ba",
                now_iso=now_iso,
                dry_run=False,
                ambassador=ba,
            )

        # Let other texted backup BAs know the shift has been covered.
        for other in alert.notified_backup_bas or []:
            if not isinstance(other, dict):
                continue
            if str(other.get("baUuid") or "") == str(ba.uuid):
                continue
            other_phone = (other.get("phone") or "").strip()
            if other_phone:
                _send_sms_fail_open(
                    phone=other_phone,
                    recipient_label=str(other.get("name") or "BA"),
                    body=(
                        f"Spark Update: The backup shift for {brand_name} at {venue} "
                        "has been covered — thank you!"
                    ),
                    role="backup_ba",
                    now_iso=now_iso,
                    dry_run=False,
                )

        payload = _format_shift_payload(alert, ba)
        payload["message"] = f"You're booked for {venue}! Confirmation sent."
        payload["checkinUrl"] = checkin_link
        return JsonResponse(payload)
