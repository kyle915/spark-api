"""One-tap No-Show Rescue Claim + 24h Shift Confirmation endpoints (zero DB migrations).

1. No-show Rescue Claim (`/rescue/<token>` on client origin):
   - `GET  /api/public/rescue/<token>`       — shift summary + claim eligibility
   - `POST /api/public/rescue/<token>/claim` — atomic select_for_update claim
     books the backup BA (`AmbassadorEvent` + `AmbassadorJob` with proper hourly
     rate + `EventConfirmation`), unapproves the replaced no-show `AmbassadorEvent`,
     flips `NoShowCascadeAlert` to `status="covered"`, emails ops, and texts other
     backup BAs that the shift is covered.

2. 24h Shift Confirmation (`/api/public/confirm-shift/<token>`):
   - `GET  /api/public/confirm-shift/<token>` — shift summary (HTML 1-tap page or JSON)
   - `POST /api/public/confirm-shift/<token>` — idempotently stamps `confirmed_at`
     (or escalates an urgent release request to Ignite ops).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from html import escape
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

RESCUE_TOKEN_SALT = "staffing.noshow_rescue.v1"
RESCUE_TOKEN_MAX_AGE_SECONDS = 48 * 60 * 60

SHIFT_CONFIRM_TOKEN_SALT = "staffing.shift_confirm.v1"
SHIFT_CONFIRM_TOKEN_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def mint_shift_confirm_token(
    ambassador_event_id: int, ambassador_id: int, *, at: datetime | None = None
) -> str:
    """The link is good for seven days after ``at`` (now). The same ``at`` gives
    the same link, so a message that is sent again keeps its words."""
    signer = signing.TimestampSigner(salt=SHIFT_CONFIRM_TOKEN_SALT)
    value = f"{int(ambassador_event_id)}:{int(ambassador_id)}"
    if at is None:
        return signer.sign(value)
    stamp = signing.b62_encode(int(at.timestamp()))
    return signing.Signer(salt=SHIFT_CONFIRM_TOKEN_SALT).sign(f"{value}:{stamp}")


def verify_shift_confirm_token(token: str) -> tuple[int, int] | None:
    if not token or not str(token).strip():
        return None
    signer = signing.TimestampSigner(salt=SHIFT_CONFIRM_TOKEN_SALT)
    try:
        raw = signer.unsign(
            str(token).strip(), max_age=SHIFT_CONFIRM_TOKEN_MAX_AGE_SECONDS
        )
    except (signing.SignatureExpired, signing.BadSignature):
        return None
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        return None


def shift_confirm_url(token: str) -> str:
    """This server draws the page. The client site answers every address with its
    own app, which asks an ambassador to sign in."""
    base = str(settings.PUBLIC_API_BASE_URL).rstrip("/")
    return f"{base}/api/public/confirm-shift/{token}"


def _resolve_release_url_for_ae(ae) -> str:
    """Resolve a signed JobBoard/EventConfirmation release link if one exists."""
    try:
        from events.models import EventConfirmation
        from jobboard.models import JobBoardBooking
        from jobboard.release import shift_release_url_for

        booking = (
            JobBoardBooking.objects.select_related("tenant", "confirmation")
            .filter(ambassador_event_id=ae.id, cancelled_at__isnull=True)
            .first()
        )
        confirmation = getattr(booking, "confirmation", None) if booking else None
        if confirmation is None:
            confirmation = (
                EventConfirmation.objects.select_related("tenant")
                .filter(ambassador_event_id=ae.id, cancelled_at__isnull=True)
                .order_by("-id")
                .first()
            )
        if booking is not None or confirmation is not None:
            return shift_release_url_for(booking=booking, confirmation=confirmation)
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("shift_release_url_for lookup failed ae=%s", getattr(ae, "id", None))
    return ""


def _wants_json(request: HttpRequest) -> bool:
    fmt = (request.GET.get("format") or "").strip().lower()
    if fmt == "json":
        return True
    accept = (request.META.get("HTTP_ACCEPT") or "").lower()
    content_type = (request.META.get("CONTENT_TYPE") or "").lower()
    if "application/json" in content_type:
        return True
    if "application/json" in accept and "text/html" not in accept:
        return True
    return False


def _confirm_html_page(title: str, inner: str, *, status: int = 200) -> HttpResponse:
    html = f"""<!doctype html><html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>{escape(title)} · Spark</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin:0; background:#0a0d09; color:#f2f3ee;
    font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
    display:flex; min-height:100vh; align-items:center; justify-content:center; }}
  .card {{ width:100%; max-width:440px; margin:24px; padding:28px;
    background:#11140e; border:1px solid #1f2418; border-radius:18px; }}
  .brand {{ font-size:11px; letter-spacing:.22em; color:#c5f546; text-transform:uppercase; }}
  h1 {{ font-size:22px; margin:10px 0 16px; letter-spacing:-.02em; }}
  .row {{ font-size:15px; color:#cfd3c6; margin:6px 0; }}
  .row b {{ color:#f2f3ee; }}
  .label {{ font-size:11px; letter-spacing:.16em; color:#8b9180; text-transform:uppercase; }}
  .actions {{ display:flex; gap:10px; margin-top:22px; flex-wrap:wrap; }}
  button, a.btn {{ flex:1; min-width:140px; padding:14px 16px; border-radius:12px;
    font-size:15px; font-weight:700; border:none; cursor:pointer; text-align:center;
    text-decoration:none; display:inline-block; box-sizing:border-box; }}
  .confirm {{ background:#c5f546; color:#0a0d09; }}
  .release {{ background:transparent; color:#ef5a2a; border:1px solid #3a2218; }}
  .ok {{ color:#c5f546; }}
  .muted {{ color:#8b9180; font-size:13px; margin-top:18px; }}
</style></head><body><div class="card">
<div class="brand">Spark · Shift confirmation</div>
{inner}
</div></body></html>"""
    resp = HttpResponse(html, status=status, content_type="text/html; charset=utf-8")
    resp["Cache-Control"] = "private, no-store"
    return resp


def _format_confirm_payload(ae, *, release_url: str = "") -> dict[str, Any]:
    from ambassadors.draft_reminders import standing_checkin_url
    from ambassadors.queries import _shift_time_labels

    event = ae.event
    tenant = getattr(event, "tenant", None) or getattr(ae, "tenant", None)
    ba = ae.ambassador
    user = getattr(ba, "user", None)
    ba_name = (
        f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}"
    ).strip() or (getattr(user, "email", "") or "Ambassador")
    date_label, start_label, end_label = _shift_time_labels(event)
    checkin_link = standing_checkin_url(event) or ""
    return {
        "ok": True,
        "ambassadorEventUuid": str(ae.uuid),
        "eventUuid": str(getattr(event, "uuid", "")),
        "isApproved": bool(ae.is_approved),
        "confirmed": ae.confirmed_at is not None,
        "confirmedAt": ae.confirmed_at.isoformat() if ae.confirmed_at else None,
        "brandName": getattr(tenant, "name", "") or "Spark",
        "venue": (getattr(event, "name", "") or "Activation Shift").strip(),
        "address": (getattr(event, "address", "") or "").strip(),
        "shiftDate": date_label or "",
        "startTime": start_label or "",
        "endTime": end_label or "",
        "baName": ba_name,
        "checkinUrl": checkin_link,
        "releaseUrl": release_url,
    }


def _resolve_rescue_job_and_rate(alert, actor):
    """Find/create the Job, Status, and proper non-zero hourly Rate for a rescue claim.

    Mirrors ``jobboard.services._job_for`` while preferring the replaced BA's
    existing booked rate (or any positive rate on the event/tenant) so a rescue
    BA never lands at $0 on payroll.
    """
    from jobboard.services import _job_for
    from jobs.models import AmbassadorJob, Rate

    job, status, default_rate = _job_for(alert.event, alert.tenant, actor)

    replaced_amb_id = (
        getattr(alert, "missing_ambassador_id", None)
        or (
            getattr(alert.ambassador_event, "ambassador_id", None)
            if getattr(alert, "ambassador_event", None) is not None
            else None
        )
    )
    resolved_rate = None
    if replaced_amb_id:
        replaced_aj = (
            AmbassadorJob.objects.select_related("job", "rate")
            .filter(
                job__event_id=alert.event_id,
                ambassador_id=replaced_amb_id,
            )
            .exclude(rate__isnull=True)
            .order_by("-created_at", "-id")
            .first()
        )
        if replaced_aj is not None and replaced_aj.rate is not None:
            if getattr(replaced_aj.rate, "amount", 0) and float(replaced_aj.rate.amount) > 0:
                job = replaced_aj.job or job
                resolved_rate = replaced_aj.rate

    if resolved_rate is None and job is not None and getattr(job, "rate", None) is not None:
        if getattr(job.rate, "amount", 0) and float(job.rate.amount) > 0:
            resolved_rate = job.rate

    if resolved_rate is None:
        event_aj = (
            AmbassadorJob.objects.select_related("rate")
            .filter(job__event_id=alert.event_id, rate__amount__gt=0)
            .order_by("-created_at", "-id")
            .first()
        )
        if event_aj is not None and event_aj.rate is not None:
            resolved_rate = event_aj.rate

    if resolved_rate is None:
        resolved_rate = (
            Rate.objects.filter(tenant=alert.tenant, amount__gt=0)
            .order_by("id")
            .first()
        )

    return job, status, resolved_rate or default_rate


@method_decorator(csrf_exempt, name="dispatch")
class PublicConfirmShiftView(View):
    """GET/POST `/api/public/confirm-shift/<token>` — 1-tap BA shift confirmation."""

    def _load(self, token: str):
        parsed = verify_shift_confirm_token(token)
        if parsed is None:
            return None
        ae_id, amb_id = parsed
        from ambassadors.models import AmbassadorEvent

        return (
            AmbassadorEvent.objects.select_related(
                "event",
                "event__tenant",
                "event__timezone",
                "tenant",
                "ambassador",
                "ambassador__user",
            )
            .filter(id=ae_id, ambassador_id=amb_id)
            .first()
        )

    def get(self, request: HttpRequest, token: str) -> HttpResponse:
        ae = self._load(token)
        if ae is None or ae.event is None:
            if _wants_json(request):
                return JsonResponse(
                    {"ok": False, "error": "This shift confirmation link has expired or is invalid."},
                    status=404,
                )
            return _confirm_html_page(
                "Link expired",
                "<h1>Link expired</h1><p class='row'>This confirmation link is no longer valid. "
                "Contact Ignite staffing if you need help with your shift.</p>",
                status=404,
            )

        release_url = _resolve_release_url_for_ae(ae)
        payload = _format_confirm_payload(ae, release_url=release_url)
        if _wants_json(request):
            resp = JsonResponse(payload)
            resp["Cache-Control"] = "private, no-store"
            return resp

        from events.event_confirmations import SUPPORT_PHONE, SUPPORT_PHONE_HREF

        when = " · ".join(
            p
            for p in (
                payload["shiftDate"],
                f"{payload['startTime']}–{payload['endTime']}"
                if payload["startTime"] and payload["endTime"]
                else payload["startTime"],
            )
            if p
        )
        details_html = (
            f"<p class='row'><span class='label'>Brand</span><br><b>{escape(payload['brandName'])}</b></p>"
            f"<p class='row'><span class='label'>Location</span><br><b>{escape(payload['venue'])}</b></p>"
            + (f"<p class='row'><span class='label'>When</span><br><b>{escape(when)}</b></p>" if when else "")
            + (
                f"<p class='row'><span class='label'>Address</span><br>{escape(payload['address'])}</p>"
                if payload["address"]
                else ""
            )
        )

        if not ae.is_approved:
            return _confirm_html_page(
                "Shift updated",
                "<h1>This shift is no longer active</h1>"
                + details_html
                + f"<p class='muted'>Questions? Text or call staffing at "
                f"<a href='tel:{SUPPORT_PHONE_HREF}' style='color:#c5f546'>{escape(SUPPORT_PHONE)}</a>.</p>",
            )

        if ae.confirmed_at is not None:
            checkin_btn = (
                f"<div class='actions'><a class='btn confirm' href='{escape(payload['checkinUrl'])}'>"
                "Open Check-In Link</a></div>"
                if payload["checkinUrl"]
                else ""
            )
            return _confirm_html_page(
                "Shift confirmed",
                "<h1 class='ok'>You're confirmed!</h1>"
                + details_html
                + checkin_btn
                + f"<p class='muted'>Need to make a change? Text or call staffing at "
                f"<a href='tel:{SUPPORT_PHONE_HREF}' style='color:#c5f546'>{escape(SUPPORT_PHONE)}</a>.</p>",
            )

        if (request.GET.get("action") or "").strip().lower() == "release":
            release_block = (
                f"<div class='actions'><a class='btn release' href='{escape(release_url)}'>"
                "Continue to Shift Release</a></div>"
                if release_url
                else (
                    "<form method='post'><div class='actions'>"
                    "<button class='release' type='submit' name='action' value='release'>"
                    "Notify Staffing I Can't Make It</button>"
                    "</div></form>"
                )
            )
            return _confirm_html_page(
                "Need to release shift",
                "<h1>Need to release this shift?</h1>"
                + details_html
                + "<p class='row'>Shifts starting within 36 hours require staffing coverage "
                "confirmation before you're removed.</p>"
                + release_block
                + f"<p class='muted'>Please also text or call staffing right away at "
                f"<a href='tel:{SUPPORT_PHONE_HREF}' style='color:#c5f546'>{escape(SUPPORT_PHONE)}</a>.</p>",
            )

        release_action_html = (
            f"<a class='btn release' href='{escape(release_url)}'>Need to Release</a>"
            if release_url
            else "<button class='release' type='submit' name='action' value='release'>Need to Release</button>"
        )
        return _confirm_html_page(
            "Confirm your shift",
            f"<h1>Hi {escape(payload['baName'].split(' ')[0])}, confirm you're in</h1>"
            + details_html
            + "<form method='post'><div class='actions'>"
            "<button class='confirm' type='submit' name='action' value='confirm'>Confirm Shift</button>"
            + release_action_html
            + "</div></form>"
            + f"<p class='muted'>Questions? Text or call staffing at "
            f"<a href='tel:{SUPPORT_PHONE_HREF}' style='color:#c5f546'>{escape(SUPPORT_PHONE)}</a>.</p>",
        )

    def post(self, request: HttpRequest, token: str) -> HttpResponse:
        parsed = verify_shift_confirm_token(token)
        if parsed is None:
            if _wants_json(request):
                return JsonResponse(
                    {"ok": False, "error": "This shift confirmation link has expired or is invalid."},
                    status=404,
                )
            return _confirm_html_page(
                "Link expired",
                "<h1>Link expired</h1><p class='row'>This confirmation link is no longer valid.</p>",
                status=404,
            )

        ae_id, amb_id = parsed
        action = (request.POST.get("action") or "").strip().lower()
        if not action and request.body:
            try:
                body_data = json.loads(request.body.decode("utf-8"))
                if isinstance(body_data, dict):
                    action = str(body_data.get("action") or "").strip().lower()
            except (ValueError, UnicodeDecodeError):
                pass
        if action not in {"confirm", "release"}:
            action = "confirm"

        from ambassadors.models import AmbassadorEvent

        now = timezone.now()
        with transaction.atomic():
            ae = (
                AmbassadorEvent.objects.select_for_update(of=("self",))
                .select_related(
                    "event",
                    "event__tenant",
                    "event__timezone",
                    "tenant",
                    "ambassador",
                    "ambassador__user",
                )
                .filter(id=ae_id, ambassador_id=amb_id)
                .first()
            )
            if ae is None or ae.event is None:
                if _wants_json(request):
                    return JsonResponse(
                        {"ok": False, "error": "Shift assignment not found."},
                        status=404,
                    )
                return _confirm_html_page(
                    "Shift not found",
                    "<h1>Shift not found</h1><p class='row'>We couldn't find this shift.</p>",
                    status=404,
                )
            if not ae.is_approved:
                if _wants_json(request):
                    return JsonResponse(
                        {"ok": False, "error": "This shift assignment is no longer active."},
                        status=409,
                    )
                return _confirm_html_page(
                    "Shift no longer active",
                    "<h1>Shift no longer active</h1><p class='row'>This shift assignment was already changed or cancelled.</p>",
                    status=409,
                )

            if action == "confirm":
                if ae.confirmed_at is None:
                    ae.confirmed_at = now
                    ae.save(update_fields=["confirmed_at", "updated_at"])

        release_url = _resolve_release_url_for_ae(ae)
        payload = _format_confirm_payload(ae, release_url=release_url)

        if action == "release":
            # Alert Ignite ops fail-open (never silently drop <36h shifts).
            from events.event_confirmations import SUPPORT_PHONE, SUPPORT_PHONE_HREF
            from staffing.cascade import _ops_alert_emails, _send_email_fail_open

            now_iso = now.isoformat()
            for ops_email in _ops_alert_emails(ae.event):
                _send_email_fail_open(
                    to_email=ops_email,
                    subject=(
                        f"[URGENT Shift Release Request] {payload['brandName']} — "
                        f"{payload['venue']} ({payload['baName']})"
                    ),
                    body=(
                        f"{payload['baName']} clicked 'Need to Release' from the 24h shift "
                        f"confirmation link for {payload['venue']} ({payload['brandName']}).\n"
                        f"Date/Time: {payload['shiftDate']} {payload['startTime']}–{payload['endTime']}\n"
                        "Please follow up immediately to confirm backup coverage.\n"
                    ),
                    role="ops",
                    now_iso=now_iso,
                    dry_run=False,
                )
            payload["status"] = "release_escalated"
            payload["message"] = (
                f"We notified Ignite staffing that you can't make this shift. "
                f"Please also text or call {SUPPORT_PHONE} right away."
            )
            if _wants_json(request):
                resp = JsonResponse(payload)
                resp["Cache-Control"] = "private, no-store"
                return resp
            release_link_html = (
                f"<div class='actions'><a class='btn release' href='{escape(release_url)}'>"
                "Open Full Release Form</a></div>"
                if release_url
                else ""
            )
            return _confirm_html_page(
                "Staffing notified",
                "<h1>Ignite staffing has been notified</h1>"
                f"<p class='row'>We alerted our staffing team that you can't make "
                f"<b>{escape(payload['venue'])}</b>.</p>"
                + release_link_html
                + f"<p class='muted'>Please also text or call staffing right away at "
                f"<a href='tel:{SUPPORT_PHONE_HREF}' style='color:#c5f546'>{escape(SUPPORT_PHONE)}</a> "
                "until coverage is confirmed.</p>",
            )

        payload["message"] = f"You're confirmed for {payload['venue']}!"
        if _wants_json(request):
            resp = JsonResponse(payload)
            resp["Cache-Control"] = "private, no-store"
            return resp

        checkin_btn = (
            f"<div class='actions'><a class='btn confirm' href='{escape(payload['checkinUrl'])}'>"
            "Open Check-In Link</a></div>"
            if payload["checkinUrl"]
            else ""
        )
        return _confirm_html_page(
            "Shift confirmed",
            "<h1 class='ok'>You're confirmed!</h1>"
            f"<p class='row'>Thanks {escape(payload['baName'].split(' ')[0])} — we have you locked in for "
            f"<b>{escape(payload['venue'])}</b> ({escape(payload['brandName'])}).</p>"
            + checkin_btn,
        )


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
        from events.event_confirmations import send_confirmation_stage
        from events.models import Event, EventConfirmation
        from events.venue_day import venue_zone
        from jobs.models import AmbassadorJob
        from staffing.cascade import (
            _ops_alert_emails,
            _send_email_fail_open,
            _send_sms_fail_open,
        )
        from staffing.models import NoShowCascadeAlert

        now = timezone.now()
        now_iso = now.isoformat()
        confirmation = None

        with transaction.atomic():
            alert = (
                NoShowCascadeAlert.objects.select_for_update(of=("self",))
                .select_related(
                    "event",
                    "event__timezone",
                    "event__event_type",
                    "tenant",
                    "ambassador_event",
                )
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
            ba_email = (getattr(user, "email", "") or "").strip()

            # 1) Create/attach an AmbassadorJob with the proper job & hourly rate
            # so the rescuing BA never lands at $0 on payroll.
            job_actor = getattr(alert.event, "created_by", None) or ba.user
            job, job_status, job_rate = _resolve_rescue_job_and_rate(alert, job_actor)
            aj, aj_created = AmbassadorJob.objects.get_or_create(
                ambassador=ba,
                job=job,
                defaults={
                    "tenant": alert.tenant,
                    "status": job_status,
                    "rate": job_rate,
                    "created_by": ba.user,
                    "updated_by": ba.user,
                },
            )
            if not aj_created and (
                aj.rate_id is None
                or (
                    job_rate is not None
                    and getattr(job_rate, "amount", 0)
                    and float(job_rate.amount) > 0
                    and (not getattr(aj.rate, "amount", 0) or float(aj.rate.amount) <= 0)
                )
            ):
                aj.rate = job_rate
                aj.status = job_status
                aj.updated_by = ba.user
                aj.save(update_fields=["rate", "status", "updated_by"])

            # 2) Create an EventConfirmation so the rescuing BA gets check-in &
            # recap reminders (email dispatched post-commit, fail-open).
            confirmation = (
                EventConfirmation.objects.filter(
                    event=alert.event,
                    ambassador_event=ae,
                    cancelled_at__isnull=True,
                )
                .order_by("-id")
                .first()
            )
            if confirmation is None and ba_email:
                ev = alert.event
                starts_at = (
                    getattr(ev, "start_time", None)
                    or getattr(ev, "date", None)
                    or now
                )
                ends_at = getattr(ev, "end_time", None)
                zone = venue_zone(ev)
                ev_type = getattr(getattr(ev, "event_type", None), "name", "") or "Activation"
                confirmation = EventConfirmation.objects.create(
                    tenant=alert.tenant,
                    event=ev,
                    ambassador_event=ae,
                    ba_name=ba_name[:255],
                    ba_email=ba_email[:320],
                    store_name=(getattr(ev, "name", "") or "").strip()[:255],
                    address=(getattr(ev, "address", "") or "").strip(),
                    event_type_label=str(ev_type).strip()[:120],
                    starts_at=starts_at,
                    ends_at=ends_at,
                    timezone_name=zone.key[:64],
                    timezone=getattr(ev, "timezone", None),
                    send_reminders=True,
                    created_by=ba.user,
                )

            # 3) Unapprove & stamp no_show_alerted_at on the replaced no-show
            # AmbassadorEvent (and cancel its active reminders) so the replaced
            # BA is never double-booked or paid via scheduled-hours fallback.
            if alert.ambassador_event_id and alert.ambassador_event_id != ae.id:
                orig_ae = (
                    AmbassadorEvent.objects.select_for_update()
                    .filter(id=alert.ambassador_event_id)
                    .first()
                )
                if orig_ae is not None:
                    orig_ae.is_approved = False
                    if orig_ae.no_show_alerted_at is None:
                        orig_ae.no_show_alerted_at = now
                    orig_ae.updated_by = ba.user
                    orig_ae.save(
                        update_fields=[
                            "is_approved",
                            "no_show_alerted_at",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                    EventConfirmation.objects.filter(
                        ambassador_event_id=orig_ae.id,
                        cancelled_at__isnull=True,
                    ).update(
                        cancelled_at=now,
                        send_reminders=False,
                        updated_at=now,
                    )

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

        # Post-commit fail-open booked confirmation email + ops/BA notifications.
        if confirmation is not None:
            try:
                send_confirmation_stage(confirmation, EventConfirmation.STAGE_BOOKED)
            except Exception:  # noqa: BLE001 — fail open
                logger.warning(
                    "rescue claim confirmation email failed confirmation=%s",
                    getattr(confirmation, "id", None),
                    exc_info=True,
                )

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
