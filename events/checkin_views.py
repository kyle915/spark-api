"""Public (no-JWT) endpoints for the web check-in flow.

The shareable link ``/checkin/<code>`` carries an event's ``walkup_code``.
Possession of the code lets a BA start a check-in; once they identify
themselves the ``identify`` endpoint mints a signed session token that
authorizes the follow-up calls (clock, photo upload URL, recap submit) for that
one (event, BA) pair — same signed-token, cookie-free pattern as the client-live
page and campaign report. All logic lives in ``ambassadors/checkin_web.py``;
these views are thin HTTP wrappers (parse → authorize → delegate → JSON).

Routes (mounted under ``/api/public/`` in ``events/urls.py``):

    GET  checkin/<code>                → event + brand + template (+ session state)
    GET  checkin/<code>/preview        → read-only recap form structure (no session)
    POST checkin/<code>/identify       → {sessionToken, session}
    POST checkin/<code>/clock          → {clock}
    POST checkin/<code>/clear-clock    → {cleared, clockedOut, clock}
    POST checkin/<code>/upload-url     → {uploadUrl, blobName}
    POST checkin/<code>/photo-check    → advisory bucket classification
    POST checkin/<code>/shelf-coach    → aisle nudges; optional ShelfReading persist
    POST checkin/<code>/voice-draft    → proposals for every recap field
    POST checkin/<code>/voice-transcribe → audio → transcript + proposals
    POST checkin/<code>/tally-read     → numbers proposed from a tally photo
    POST checkin/<code>/receipt-read   → brand spend + advisories from a receipt photo
    POST checkin/<code>/product-question → short answer from brand notes only
    POST checkin/<code>/recap          → {success}
    POST checkin/<code>/recap-draft    → {saved, filed: false}  (not a submit)
    POST checkin/<code>/change-program → switch this BA's walk-in event program
    POST checkin/<code>/store-lookup   → GPS/typed address → place + known store
    POST checkin/<code>/change-store   → move this BA's walk-in event to the right store
"""
from __future__ import annotations

import base64
from functools import wraps
import json
import logging
import re
import secrets

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone as dj_tz
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from ambassadors import checkin_web
from ambassadors.checkin_receipt_ocr import RECEIPT_UNREADABLE, read_checkin_receipt
from ambassadors.payable_mileage import NeedsPayableMileage
from jobboard.checkin import (
    _event_coords,
    _haversine_miles,
    booked_event_for,
    join_plan_gig,
    plan_gig_for_place,
    plan_gigs_on,
    public_gig,
)
from recaps.photo_check import classify_photo
from recaps.receipt_gate import (
    MULTIPLE_RECEIPTS_CODE,
    NEEDS_RECEIPT_CODE,
    RecapMultipleReceipts,
    RecapNeedsAReceipt,
)
from recaps.recap_precheck import precheck_recap, public_items, record_submit_checks
from recaps.shelf_coach import (
    coach_shelf_photo,
    pack_response as pack_shelf_coach_response,
    persist_shelf_reading,
)
from recaps.signoff import SignoffIncomplete
from recaps.spend_amount import SpendAmountNeedsCents
from recaps.voice_draft import structure_transcript
from utils import security_log
from utils.log_cleanup import link_ref
from events.checkin_tokens import (
    BadSignature,
    CHECKIN_SESSION_MAX_AGE_SECONDS,
    CHECKIN_TENANT_SESSION_MAX_AGE_SECONDS,
    SignatureExpired,
    make_checkin_session_token,
    read_checkin_session_token,
)

logger = logging.getLogger(__name__)


def _offthread_view(fn):
    """Run a sync Django view handler off Hypercorn's event-loop thread."""
    from utils.db import run_offthread

    @wraps(fn)
    async def _wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        return await run_offthread(fn, request, *args, **kwargs)

    return _wrapped

# How far the public check-in link lets a BA date their own shift.
# Backdating is the normal case; forward-dating is almost always a typo.
CHECKIN_MAX_PAST_DAYS = 90
CHECKIN_MAX_FUTURE_DAYS = 14

# Photo / video uploads for check-in recap media.
#
# Android Chrome's file picker (SelectFileDialog.ensureMimeType) reports
# `application/octet-stream` when MimeTypeMap doesn't know the extension —
# common for HEIC and for gallery items with no extension. The walk-up
# client PUTs that exact Content-Type. Rewriting it here would 403 the
# signed URL (signature is case-sensitive on the header value), so unknown
# phone types are accepted and signed as sent. The client normalizes to a
# real image type on refresh; this keeps an already-open page able to retry.
_ALLOWED_UPLOAD_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/png",
    "image/x-png",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/heic",
    "image/heif",
    "image/heic-sequence",
    "image/heif-sequence",
    "application/octet-stream",
    "binary/octet-stream",
    "video/mp4",
    "video/quicktime",
    "video/webm",
    "video/x-m4v",
    "video/mpeg",
    "video/3gpp",
    "video/3gpp2",
}

# "Fill from photo" reads a tally sheet with the vision model. Each read is a
# paid call, so it is held to a few per network and per ambassador shift.
TALLY_READ_IP_LIMIT = 20
TALLY_READ_SESSION_LIMIT = 6

# Receipt OCR + brand spend proposal when a receipt photo lands in an expense
# bucket. One shift may have a handful of receipts (multi-pack or Costco runs).
RECEIPT_READ_IP_LIMIT = 30
RECEIPT_READ_SESSION_LIMIT = 15

# Signed-URL mints per IP. Feel Free-style batches can be ~100 shots; each may
# retry 2–3 times on LTE. Keep headroom above PHOTO_CAP × PHOTO_PUT_ATTEMPTS.
CHECKIN_UPLOAD_URL_RATE_LIMIT = 500
CHECKIN_UPLOAD_URL_RATE_WINDOW_S = 300
# Direct-to-API photo relay fallback cap (compressed field photos are ~150–400 KB).
CHECKIN_PHOTO_RELAY_MAX_BYTES = 12 * 1024 * 1024


def checkin_upload_content_type(content_type: str) -> str | None:
    """Return the type to sign, or None if this endpoint should reject it.

    The returned string is what the browser must send on the PUT. Callers
    must not remap it — GCS v4 signatures include the Content-Type value.
    """
    ct = (content_type or "").strip().lower()
    if ct in _ALLOWED_UPLOAD_TYPES:
        return ct
    return None


def _err(message: str, status: int = 400, code: str = "invalid") -> JsonResponse:
    return JsonResponse({"error": code, "message": message}, status=status)


def _session_error_code(err_response: HttpResponse) -> str:
    """Pull the ``error`` code off a ``_load_session`` failure response.

    Standing-link GET used to fall through to a bare tenant payload when the
    bearer failed, with no signal. The page then wiped localStorage and the BA
    looked "not clocked in" even when Attendance still had their punch
    (Michelle Chin / Feel Free, Aug 2026 — left for the photo-release QR and
    came back to identify). Same failure mode hits every standing code
    (LD / Torch / Brew Dr / …). Surface the reason so the page only drops a
    truly dead token and can resume an open shift from identity.
    """
    try:
        data = json.loads(err_response.content.decode("utf-8") or "{}")
        code = (data.get("error") or "").strip() if isinstance(data, dict) else ""
        return code or "bad_session"
    except (ValueError, UnicodeDecodeError, AttributeError):
        return "bad_session"


def _body(request: HttpRequest) -> dict:
    try:
        raw = request.body.decode("utf-8") or "{}"
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {}


def _client_ip(request: HttpRequest) -> str:
    """Real client IP for the check-in throttles.

    Delegates to the shared helper (utils.abuse.identity.client_ip): the
    right-most ``ABUSE_TRUSTED_PROXY_COUNT`` X-Forwarded-For hop, i.e. the
    address Google's front end appended. The left-most entry used before is
    client-controlled, so a bot could rotate it to dodge every limit below.
    Same approach as the MCP throttle (MCP_TRUSTED_PROXY_HOPS)."""
    from utils.abuse.identity import client_ip

    ip = client_ip(request)
    return ip if ip and ip != "unknown" else "?"


def _over_limit(scope: str, ident: str, *, limit: int, window: int) -> bool:
    """True if (scope, ident) has exceeded `limit` hits in the last `window`s.

    Backed by Postgres ``utils.abuse.limiter.hit`` so limits hold evenly across
    every Cloud Run instance (shared by check-in, job board, and timeclock
    public views). Fails open on DB errors so an infrastructure hiccup never
    blocks a legitimate BA check-in."""
    from utils.abuse.limiter import hit

    key = f"checkin:rl:{scope}:{ident}"
    try:
        res = hit(key, limit, window)
    except Exception:  # noqa: BLE001 — never block on limiter failure
        return False
    return not res.allowed


def reset_checkin_rate_limits() -> None:
    """Reset public check-in / jobboard / timeclock rate-limit state in tests."""
    cache.clear()
    try:
        from utils.abuse.models import RateLimitCounter

        RateLimitCounter.objects.filter(key__startswith="checkin:rl:").delete()
    except Exception:  # noqa: BLE001 — non-DB unit test or rolled-back tx
        pass


def _rate_limited() -> JsonResponse:
    return _err(
        "Too many attempts from this network. Wait a few minutes and try again.",
        status=429,
        code="rate_limited",
    )


def _is_recap_only(code: str) -> bool:
    if (code or "").strip().upper().startswith("PA-"):
        return True
    kind, target = checkin_web.resolve_checkin_target(code)
    return kind == "tenant" and checkin_web.is_recap_only_code(code, target)


def _public_context(event, ambassador) -> dict:
    """The check-in page's context. The prep kit also says whether a spoken
    brief can still be made, so the page can hide the button when it can't."""
    from utils.ai_text import speech_audio_available

    payload = checkin_web.build_public_context(event, ambassador)
    kit = payload.get("storePrepKit")
    if isinstance(kit, dict):
        payload["storePrepKit"] = {**kit, "audioAvailable": speech_audio_available()}
    return payload


def _stamp_recap_only(payload: dict, code: str, tenant) -> dict:
    """Mark a standing-link payload as recap-only and drop clock leftovers."""
    recap_only = checkin_web.is_recap_only_code(code, tenant)
    payload["recapOnly"] = recap_only
    payload["sourceLabel"] = checkin_web.team_recap_source_label(code, tenant)
    if recap_only:
        payload["unfiledShifts"] = []
    # The client-team link keeps the BA link's full resources and every recap
    # section (Email Data Collection included); only the agency link trims.
    if checkin_web.is_third_party_code(code, tenant):
        # Mid-session payloads come from build_public_context (full BA list).
        # Re-filter so TH-AGENCY never resurfaces hideOnRecapOnly guides.
        resources = checkin_web.build_checkin_resources(tenant, recap_only=True)
        payload["resources"] = resources
        payload["trainingUrl"] = checkin_web._training_url_from_resources(resources)
        if "template" in payload:
            payload["template"] = checkin_web.strip_recap_only_sections(payload["template"])
        # The agency link stays on the brand's default program.
        payload.pop("eventTypes", None)
        payload.pop("programPickerTitle", None)
        if isinstance(payload.get("session"), dict):
            payload["session"].pop("programChange", None)
            payload["session"].pop("storeChange", None)
    return payload


def _reject_clock_on_recap_link(code: str):
    if _is_recap_only(code):
        return _err(
            "This link is for filing a recap only — it has no time clock.",
            status=403,
            code="recap_only",
        )
    return None


def _parse_iso_date(value: str):
    """Parse a YYYY-MM-DD string from the store step, or None."""
    from datetime import date as _date

    try:
        y, m, d = (value or "").split("-")
        return _date(int(y), int(m), int(d))
    except Exception:  # noqa: BLE001 — any malformed input is just "no date"
        return None


def _in_checkin_window(on_date) -> bool:
    delta = (on_date - dj_tz.localdate()).days
    return -CHECKIN_MAX_PAST_DAYS <= delta <= CHECKIN_MAX_FUTURE_DAYS


def _plan_gig_event(tenant, data: dict, on_date, ambassador):
    """``(event, error)`` for a standing-link BA working a plan gig.

    ``planEventId`` is the BA's answer to "Is this one of today's scheduled
    events?": a gig id joins that gig, ``"none"`` skips plan matching. With
    no answer (older page) the typed / GPS place joins a gig only when it
    clearly names one, and never over a shift the BA already clocked today.
    """
    raw = str(data.get("planEventId") or "").strip()
    if raw.lower() == "none" or on_date is None or not _in_checkin_window(on_date):
        return None, None
    chosen_type = checkin_web.resolve_checkin_event_type(
        tenant, data.get("eventTypeId") or data.get("event_type_id")
    )
    gigs = plan_gigs_on(tenant=tenant, on_date=on_date, chosen_type=chosen_type)
    if raw:
        gig = next((g for g in gigs if str(g.event.id) == raw), None)
        if gig is None:
            return None, _err(
                "That scheduled event isn't on for this day and event type. "
                "Pick it again, or choose “No, a different event”.",
                code="plan_gig_unavailable",
            )
        return join_plan_gig(gig, chosen_type), None
    address = _str_field(data, "address") or _str_field(data, "storeAddress")
    gig = plan_gig_for_place(gigs, address)
    if gig is None:
        return None, None
    if checkin_web.existing_shift_event_for(
        ambassador=ambassador, tenant=tenant, on_date=on_date, address=address
    ) is not None:
        return None, None
    return join_plan_gig(gig, chosen_type), None


def _str_field(data: dict, key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def _load_event(code: str):
    """Resolve the code to a live event, or ``None``."""
    from asgiref.sync import async_to_sync  # noqa: F401 — not needed; kept sync

    return checkin_web.resolve_event_by_code(code)


def _load_session(code: str, token: str):
    """Return ``(event, ambassador)`` for a valid session token; otherwise
    ``(None, error_response)``.

    Two link shapes land here. An EVENT code names one event, so the token's
    event must equal it. A TENANT code names no event — the session token minted
    at identify carries whichever event identify found-or-created — so the check
    becomes "does that event belong to this tenant?". Both are equally strict:
    a token can never reach an event outside the link's own scope.
    """
    from ambassadors.models import Ambassador
    from events.models import Event

    kind, target = checkin_web.resolve_checkin_target(code)
    if kind is None:
        return None, _err("This link is no longer active.", status=404, code="not_found")
    if not token:
        return None, _err("Your check-in session is missing. Reload the link.", status=401, code="no_session")
    # Standing links keep a session long enough to file a late recap
    # (Friday's shift, Sunday night). Per-event codes stay at 2 days.
    max_age = (
        CHECKIN_TENANT_SESSION_MAX_AGE_SECONDS
        if kind == "tenant"
        else CHECKIN_SESSION_MAX_AGE_SECONDS
    )
    try:
        event_id, amb_id = read_checkin_session_token(token, max_age=max_age)
    except SignatureExpired:
        expired = (
            "Your check-in session expired. Start over and pick the date you worked."
            if kind == "tenant"
            else "Your check-in session expired. Reload the link."
        )
        return None, _err(expired, status=401, code="expired")
    except (BadSignature, ValueError):
        return None, _err("Invalid check-in session.", status=401, code="bad_session")

    if kind == "event":
        event = target
        if event_id != event.id:
            return None, _err("This session doesn't match the event.", status=401, code="mismatch")
    else:
        event = (
            Event.objects.select_related("tenant", "request", "retailer", "location", "state", "timezone", "event_type")
            .filter(id=event_id)
            .first()
        )
        if event is None:
            return None, _err("Couldn't find your check-in.", status=404, code="not_found")
        if getattr(event, "tenant_id", None) != target.id:
            # The shift this phone is on now sits under another brand — an
            # event edited after clock-in. The ambassador can't fix that, so
            # say what happened, keep their saved answers (``moved_brand`` is
            # not a dead-session code, the page keeps the session and draft)
            # and tell staff once.
            moved_amb = checkin_web.shift_moved_to_other_brand(
                event=event, ambassador_id=amb_id, link_tenant=target
            )
            if moved_amb is not None:
                checkin_web.notify_shift_moved_brand(
                    event=event, ambassador=moved_amb, link_tenant=target
                )
                brand = getattr(event.tenant, "name", "") or "another brand"
                return None, _err(
                    f"Your shift was moved to {brand} after you clocked in, so "
                    "this link can't file it. Your answers are saved on this "
                    "phone — message your lead and they'll sort it out.",
                    status=409,
                    code="moved_brand",
                )
            return None, _err("This session doesn't match the link.", status=401, code="mismatch")

    ambassador = (
        Ambassador.objects.select_related("user").filter(id=amb_id).first()
    )
    if ambassador is None:
        return None, _err("Couldn't find your check-in profile.", status=404, code="no_profile")
    security_log.note_person(ambassador.user, source="checkin")
    security_log.note_record(event)
    return (event, ambassador), None


# --------------------------------------------------------------------------
# GET context
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["GET"])
@_offthread_view
def public_checkin_context(request: HttpRequest, code: str) -> HttpResponse:
    kind, target = checkin_web.resolve_checkin_target(code)
    if kind is None:
        return _err(
            "This check-in link isn't active. Ask your lead for a current one.",
            status=404,
            code="not_found",
        )

    # Standing tenant link: there is no event yet. Hand back the brand + the
    # store autocomplete and let the page ask for store + date first; identify
    # is what resolves an actual event.
    if kind == "tenant":
        token = request.headers.get("X-Checkin-Session") or ""
        session_error = None
        if token:
            loaded, err = _load_session(code, token)
            if err is None:
                event, ambassador = loaded
                payload = _public_context(event, ambassador)
                payload["mode"] = "tenant"
                payload["unfiledShifts"] = checkin_web.unfiled_shifts_for(
                    ambassador=ambassador, tenant=target
                )
                return JsonResponse(_stamp_recap_only(payload, code, target))
            session_error = _session_error_code(err)
        try:
            recap_only = checkin_web.is_recap_only_code(code, target)
            payload = checkin_web.build_tenant_context(
                target,
                recap_only=recap_only,
                team=checkin_web.is_team_recap_code(code, target),
            )
            if session_error:
                payload["sessionError"] = session_error
            return JsonResponse(payload)
        except Exception:  # noqa: BLE001
            logger.exception("checkin tenant context failed code=%s", code)
            return _err("Couldn't load this check-in.", status=500, code="server")

    event = target
    ambassador = None
    # Read the session token from a header, NOT the query string — a bearer
    # token in a URL leaks into access logs, browser history, and Referer
    # headers. The POST endpoints already carry it in the body.
    token = request.headers.get("X-Checkin-Session") or ""
    if token:
        try:
            event_id, amb_id = read_checkin_session_token(token)
            if event_id == event.id:
                from ambassadors.models import Ambassador

                ambassador = (
                    Ambassador.objects.select_related("user").filter(id=amb_id).first()
                )
        except (SignatureExpired, BadSignature, ValueError):
            ambassador = None
    try:
        payload = _public_context(event, ambassador)
    except Exception:  # noqa: BLE001
        logger.exception("checkin context build failed code=%s", code)
        return _err("Couldn't load this check-in.", status=500, code="server")
    if (code or "").strip().upper().startswith("PA-"):
        payload = _stamp_recap_only(payload, code, event.tenant)
    return JsonResponse(payload)


# --------------------------------------------------------------------------
# GET recap preview (read-only, no session)
# --------------------------------------------------------------------------
# Generous: a BA flipping programs in the preview sheet is a handful of calls,
# and a crew sharing one store Wi-Fi shares one IP.
PREVIEW_IP_LIMIT = 60
PREVIEW_IP_WINDOW_S = 300


@csrf_exempt
@require_http_methods(["GET"])
@_offthread_view
def public_checkin_recap_preview(request: HttpRequest, code: str) -> HttpResponse:
    """What the recap will ask, before the BA clocks in.

    Form structure only (questions, options, required flags, photo buckets).
    Never identifies anyone, never clocks, never creates an event or booking —
    see ``ambassadors/recap_preview.py``. ``?program=<eventTypeId>`` picks the
    program on a multi-program standing link; anything outside the link's own
    programs is ignored.
    """
    from ambassadors.recap_preview import PreviewUnavailable, build_recap_preview

    if _over_limit("preview-ip", _client_ip(request), limit=PREVIEW_IP_LIMIT, window=PREVIEW_IP_WINDOW_S):
        return _rate_limited()
    try:
        payload = build_recap_preview(code, request.GET.get("program"))
    except PreviewUnavailable as exc:
        return _err(exc.message, status=exc.status, code=exc.code)
    except Exception:  # noqa: BLE001
        logger.exception("checkin recap preview failed code=%s", code)
        return _err("Couldn't load the recap preview.", status=500, code="server")
    response = JsonResponse(payload)
    # Short shared cache: the form changes rarely, and the check-in service
    # worker keeps its own offline copy.
    response["Cache-Control"] = "public, max-age=300"
    return response


# --------------------------------------------------------------------------
# POST identify
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
@security_log.signs_in("checkin")
def public_checkin_identify(request: HttpRequest, code: str) -> HttpResponse:
    ip = _client_ip(request)
    security_log.attempt(link_ref=link_ref(code), reason="too_many")
    # Per-IP burst guard first — it's the real flood defence and costs nothing.
    # A crew on one store's Wi-Fi shares an address, and resuming a session
    # on page load spends identify calls too: 10 per 5 minutes locked out
    # the 3rd or 4th ambassador at a busy store. 60 still stops a flood.
    if _over_limit("identify-ip", ip, limit=60, window=300):
        logger.warning("checkin identify rate-limited code=%s", code)
        return _rate_limited()

    kind, target = checkin_web.resolve_checkin_target(code)
    if kind is None:
        security_log.attempt(reason="bad_link")
        return _err("This check-in link isn't active.", status=404, code="not_found")
    brand = getattr(target, "id" if kind == "tenant" else "tenant_id", None)
    security_log.attempt(tenant_id=brand)
    security_log.note(tenant_id=brand)

    # Then a per-code cap on how many stub accounts one link can spawn (the
    # account-creating endpoint is the worst vector). The ceiling has to depend
    # on what the code IS: an EVENT code serves one activation, so 50/hour is
    # generous. A TENANT code is a standing link the whole field shares across
    # hundreds of events — 50/hour would throttle real BAs on a busy morning,
    # which is a self-inflicted outage, not security. 500/hour still bounds
    # abuse (~8 sign-ups a minute, sustained) without ever touching real use.
    code_cap = 500 if kind == "tenant" else 50
    if _over_limit("identify-code", code, limit=code_cap, window=3600):
        return _rate_limited()
    security_log.attempt(reason="not_complete")

    data = _body(request)
    first_name = (data.get("firstName") or data.get("first_name") or "").strip()
    last_name = (data.get("lastName") or data.get("last_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    email = (data.get("email") or "").strip() or None

    # If they typed a single "full name", split it.
    if not last_name and " " in first_name:
        first_name, _, last_name = first_name.partition(" ")
        first_name = first_name.strip()
        last_name = last_name.strip()

    recap_only = kind == "tenant" and checkin_web.is_recap_only_code(code, target)
    # The client-team link is recap-only too, but still asks which program.
    agency = recap_only and not checkin_web.is_team_recap_code(code, target)
    # "Continue my shift": find the shift this phone is already clocked in on
    # and hand back its session — never mint a stub or an event. The name is
    # optional here because the stub already carries it.
    resume_only = bool(data.get("resumeOnly")) and kind == "tenant" and not recap_only

    if not first_name and not resume_only:
        return _err("Enter your name so we can credit your work.")
    if not phone:
        if recap_only:
            phone = checkin_web.recap_only_identity_phone(
                first_name=first_name, last_name=last_name, email=email
            )
        else:
            return _err("Enter a phone number so your lead can confirm you.")
    elif not checkin_web.is_us_phone(phone):
        # Identity is keyed on the phone: a digit short is a different person
        # to the server — a fresh pending account with no open shift and no
        # recap draft (FAMUS, Nov 2026). Refuse it instead.
        return _err(
            "Enter your full 10-digit cell number.",
            status=400,
            code="bad_phone",
        )

    # A standing tenant link carries no event, so the BA supplies the store and
    # the date and we find-or-create it. Several BAs at the same store on the
    # same day resolve to the SAME event (see find_or_create_walkin_event).
    force_new_store = bool(data.get("forceNewStore"))
    different_store_confirmed = bool(data.get("differentStoreConfirmed"))
    typed_address = (data.get("address") or data.get("storeAddress") or "").strip()
    gps_coords = _gps_from(data)
    ambassador = None
    event = target if kind == "event" else None
    on_date = None
    if kind == "tenant":
        date_raw = (data.get("eventDate") or data.get("date") or "").strip()
        on_date = _parse_iso_date(date_raw)
        if date_raw and on_date is None:
            return _err("Pick the date you worked (YYYY-MM-DD).")
        # Same-day open punch: resume even if they retyped the store
        # (lost session used to fork a second event). A leftover punch
        # from another calendar day must NOT win — Feel Free Alicia
        # picked Wednesday and landed on Sunday's still-open market.
        resumed = (
            None
            if (recap_only or (force_new_store and not resume_only))
            else checkin_web.open_shift_for_phone(
                phone=phone, tenant=target, on_date=on_date
            )
        )
        if resumed is not None:
            open_ambassador, open_event = resumed
            open_addr = (getattr(open_event, "address", None) or "").strip()
            conflicts_address = bool(
                not resume_only
                and typed_address
                and open_addr
                and checkin_web.normalize_place(typed_address)
                != checkin_web.normalize_place(open_addr)
                and not checkin_web.addresses_fuzzy_match(typed_address, open_addr)
            )
            open_coords = (
                _event_coords(open_event)
                if conflicts_address and gps_coords is not None
                else None
            )
            dist = (
                _haversine_miles(gps_coords, open_coords)
                if gps_coords is not None and open_coords is not None
                else None
            )
            far_from_open = dist is not None and dist > 0.75
            if conflicts_address and (
                different_store_confirmed or force_new_store or far_from_open
            ):
                ambassador = open_ambassador
                logger.info(
                    "checkin identify bypassed open shift resume for different store "
                    "ambassador=%s open_event=%s on_date=%s dist=%s confirmed=%s force=%s",
                    ambassador.id,
                    open_event.id,
                    on_date,
                    round(dist, 2) if dist is not None else None,
                    different_store_confirmed,
                    force_new_store,
                )
            else:
                ambassador, event = open_ambassador, open_event
                logger.info(
                    "checkin identify resumed open shift ambassador=%s event=%s on_date=%s",
                    ambassador.id, event.id, on_date,
                )
        elif resume_only:
            return _err(
                "You're not clocked in on this link today.",
                status=404,
                code="no_open_shift",
            )

    # Identify the BA before creating anything. On a standing tenant link the
    # event may not exist yet and Event.created_by is NOT NULL, so we need a
    # real user in hand before creating one — and attributing it to the BA who
    # opened it is what the Walk-ups queue wants to show anyway.
    if ambassador is None and not recap_only and not data.get("newIdentityConfirmed"):
        # Same name as a BA who has worked this brand, but a number with no
        # account: almost always a mistyped cell. Ask before minting a second
        # identity. Only the last two digits are ever returned.
        hint_tenant = target if kind == "tenant" else getattr(target, "tenant", None)
        hint = checkin_web.same_name_other_phone_hint(
            tenant=hint_tenant,
            first_name=first_name,
            last_name=last_name,
            phone=phone,
        )
        if hint:
            security_log.attempt(reason="asked_to_confirm")
            logger.info("checkin identify asked to confirm identity code=%s", code)
            return JsonResponse(
                {
                    "error": "confirm_identity",
                    "message": (
                        f"Is this you? You've checked in before with a number "
                        f"ending in {hint}."
                    ),
                    "phoneHint": hint,
                },
                status=400,
            )

    if ambassador is None:
        try:
            ambassador, _ = checkin_web.get_or_create_checkin_ambassador(
                first_name=first_name, last_name=last_name, phone=phone, email=email
            )
        except Exception:  # noqa: BLE001
            logger.exception("checkin identify failed code=%s", code)
            return _err("Couldn't start your check-in. Try again.", status=500, code="server")

    security_log.attempt(user=ambassador.user)
    if kind == "tenant" and event is None and not recap_only:
        event = booked_event_for(
            ambassador=ambassador,
            tenant=target,
            on_date=on_date,
            address=typed_address,
            chosen_type=checkin_web.resolve_checkin_event_type(
                target, data.get("eventTypeId") or data.get("event_type_id")
            ),
            gps_coords=gps_coords,
        )

    if kind == "tenant" and event is None and not agency:
        event, err = _plan_gig_event(target, data, on_date, ambassador)
        if err is not None:
            return err

    if kind == "tenant" and event is None:
        address = (data.get("address") or data.get("storeAddress") or "").strip()
        store_name = (data.get("storeName") or data.get("eventName") or "").strip()

        # WHICH PROGRAM — resolved before the store gate so Product Seeding can
        # skip pre-recap location (drop-off address + mileage live on the form).
        # Tenant-scoped: a forged id can't reach another brand's type / template.
        # Unresolvable → unanswered → tenant pinned default (pre-selector behaviour).
        chosen_type = (
            None
            if agency
            else checkin_web.resolve_checkin_event_type(
                target, data.get("eventTypeId") or data.get("event_type_id")
            )
        )
        if (
            chosen_type is None
            and not agency
            and len(checkin_web.selectable_event_types(target)) > 1
        ):
            logger.info(
                "checkin identify: no valid event type on a multi-program link "
                "code=%s raw=%.80r — using the tenant default",
                code, data.get("eventTypeId"),
            )

        # ROAMING brands pick a market; the market becomes the event's location
        # key, so everyone working Austin today shares one event instead of
        # forking one per typed address. Where they actually sampled is
        # captured as SamplingStops during the shift.
        from tenants.models import Tenant

        market_mode = (
            checkin_web.tenant_location_mode(target) == Tenant.CHECKIN_LOCATION_MARKET
        )
        if market_mode and not recap_only:
            # An Event Activation is one venue, not a roaming market: the BA
            # types or GPS-picks the venue and the event keys on that address.
            # A "Still need a recap" tap on such a shift sends its venue back
            # as the market with no program, so a venue the BA already clocked
            # that day counts too.
            picked = (data.get("market") or "").strip()
            known_market = any(
                m.strip().lower() == picked.lower()
                for m in checkin_web.tenant_markets(target)
            )
            venue = address or ("" if known_market else picked)
            if venue and (
                checkin_web.is_event_activation_type(chosen_type)
                or (
                    on_date is not None
                    and checkin_web.existing_shift_event_for(
                        ambassador=ambassador, tenant=target, on_date=on_date, address=venue
                    )
                    is not None
                )
            ):
                address = venue
                market_mode = False
        if market_mode:
            market = (data.get("market") or "").strip()
            allowed = checkin_web.tenant_markets(target)
            if not market:
                return _err("Pick your market so your work is logged to the right place.")
            # Match case-insensitively but STORE the canonical spelling — the
            # event key is the normalized market, and two spellings would fork
            # the very event this mode exists to keep single.
            canon = next(
                (m for m in allowed if m.strip().lower() == market.lower()), None
            )
            if allowed and canon is None:
                return _err("Pick your market from the list.")
            address = canon or market
            store_name = ""
        elif checkin_web.is_product_seeding_event_type(chosen_type):
            # Location lives on the recap (Drop-off Locations) — do not
            # force "Where are you working?" on identify. Still need a find-or-
            # create key; mint a stable per-BA deferred address when omitted.
            if not address:
                if on_date is None:
                    return _err("Pick the date you worked (YYYY-MM-DD).")
                address = checkin_web.deferred_product_seeding_address(
                    ambassador_id=ambassador.id, on_date=on_date
                )
                if not store_name:
                    store_name = "Product Seeding"
        elif recap_only:
            # Client-team Event / Guerilla recaps are at a venue, not a store:
            # the address is the key and the name is optional.
            venue = not agency and checkin_web.is_event_activation_type(chosen_type)
            if not store_name and not venue:
                return _err("Enter the store name.")
            if not address:
                return _err(
                    "Enter the event or venue address." if venue else "Enter the store address."
                )
        elif not address:
            return _err("Enter the store address so your work is logged to the right place.")
        if on_date is None:
            return _err("Pick the date you worked (YYYY-MM-DD).")
        # Asymmetric on purpose. Backdating is ordinary — a BA writes the recap
        # up on the drive home, or the brand closes out last month's paperwork
        # a few weeks late — so the past side is a full quarter. Forward-dating
        # is not: you cannot recap work you have not done yet, and the only
        # legitimate reason to be a day or two ahead is a shift that crosses
        # midnight or a phone in a different timezone from the server.
        #
        # It stays bounded rather than open because a mistyped year (2025 for
        # 2026) would otherwise create an event a year deep in the tracker,
        # where it silently lands in the wrong KPI period and nobody looks.
        delta = (on_date - dj_tz.localdate()).days
        if delta > CHECKIN_MAX_FUTURE_DAYS:
            return _err(
                "That date is in the future. Pick the day you actually worked."
            )
        if -delta > CHECKIN_MAX_PAST_DAYS:
            return _err(
                f"That date is more than {CHECKIN_MAX_PAST_DAYS} days ago. "
                "Ask your lead to log it."
            )
        # Prefer a shift this BA already clocked that day. Feel Free shares
        # one event per market per day; landing on that event is what lets
        # Rocio file Friday's recap on Sunday instead of inventing a new one.
        #
        # No punch is not a refusal. Standing walk-up links (KKC, Torch BA,
        # Feel Free, TH-AGENCY) are self-serve: typed/GPS location + date
        # mint or join the walk-in event. The old "must have clocked in"
        # gate 400'd KKC Start check-in on a Boston address the BA had
        # never punched — including "today" when the phone date is still
        # yesterday in UTC.
        existing = checkin_web.existing_shift_event_for(
            ambassador=ambassador,
            tenant=target,
            on_date=on_date,
            address=address,
        )
        if existing is not None:
            event = existing
        else:
            gps_trusted = bool(data.get("gpsTrusted"))
            try:
                event, _new = checkin_web.find_or_create_walkin_event(
                    tenant=target, store_name=store_name, address=address,
                    on_date=on_date, actor=ambassador.user, event_type=chosen_type,
                    # Retail sampling at a store: a new walk-in event needs
                    # the store's name. Roaming markets, product seeding and
                    # the recap-only links (own rules above) never ask here.
                    require_store=(
                        not market_mode
                        and not recap_only
                        and not checkin_web.is_product_seeding_event_type(chosen_type)
                        and checkin_web.store_name_required(target, chosen_type)
                    ),
                    # "Is your shift today?" — only when this would open a
                    # NEW event for today or later on a clock-in link.
                    require_shift_today=(
                        bool(getattr(settings, "CHECKIN_REQUIRE_SHIFT_TODAY", False))
                        and not recap_only
                        and not checkin_web.is_past_shift_day(on_date)
                        and not checkin_web.shift_today_confirmed(data)
                    ),
                    gps_coords=gps_coords,
                    gps_trusted=gps_trusted,
                )
            except checkin_web.ShiftDayNotConfirmed as exc:
                return JsonResponse(
                    {
                        "error": checkin_web.SHIFT_TODAY_CONFIRM_CODE,
                        "message": str(exc),
                        "shiftDate": on_date.isoformat(),
                    },
                    status=400,
                )
            except ValueError as exc:
                return _err(str(exc))
            except Exception:  # noqa: BLE001
                logger.exception("checkin tenant event resolve failed code=%s", code)
                return _err("Couldn't set up your event. Try again.", status=500, code="server")

    try:
        amb_event, _created = checkin_web.ensure_walkup_booking(
            event, ambassador, actor=ambassador.user
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin booking failed code=%s", code)
        return _err("Couldn't start your check-in. Try again.", status=500, code="server")

    token = make_checkin_session_token(event.id, ambassador.id)
    security_log.attempt(ok=True, target_type="events.Event", target_id=getattr(event, "pk", None))
    payload = _public_context(event, ambassador)
    if kind == "tenant":
        payload["mode"] = "tenant"
        payload["unfiledShifts"] = checkin_web.unfiled_shifts_for(
            ambassador=ambassador, tenant=target
        )
        _stamp_recap_only(payload, code, target)
    payload["sessionToken"] = token
    payload["ambassadorEventUuid"] = str(amb_event.uuid)
    return JsonResponse(payload)


# --------------------------------------------------------------------------
# POST unfiled recaps (standing link — list shifts still missing a recap)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_unfiled_recaps(request: HttpRequest, code: str) -> HttpResponse:
    """Shifts this BA already clocked that still need a recap.

    Used by the standing identify step so a BA who forgot Friday can tap
    that day instead of defaulting to today and getting stuck. Identity
    is the same phone-keyed stub identify uses — no session required.
    """
    if _over_limit("unfiled-ip", _client_ip(request), limit=20, window=300):
        return _rate_limited()

    kind, target = checkin_web.resolve_checkin_target(code)
    if kind != "tenant" or checkin_web.is_recap_only_code(code, target):
        return JsonResponse({"shifts": [], "openShift": None})

    data = _body(request)
    phone = (data.get("phone") or "").strip()
    if not phone:
        return JsonResponse({"shifts": [], "openShift": None})

    ambassador = checkin_web.find_checkin_ambassador(phone=phone)
    if ambassador is None:
        return JsonResponse({"shifts": [], "openShift": None})

    # Already on the clock today? The page leads with "Continue my shift"
    # instead of a fresh clock-in form.
    on_date = _parse_iso_date((data.get("eventDate") or "").strip())
    open_hit = checkin_web.open_shift_for_phone(
        phone=phone, tenant=target, on_date=on_date
    )
    return JsonResponse(
        {
            "shifts": checkin_web.unfiled_shifts_for(
                ambassador=ambassador, tenant=target
            ),
            "openShift": (
                checkin_web.open_shift_summary(
                    ambassador=open_hit[0], event=open_hit[1]
                )
                if open_hit
                else None
            ),
        }
    )


# --------------------------------------------------------------------------
# POST plan gigs (standing link — "Is this one of today's scheduled events?")
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_plan_gigs(request: HttpRequest, code: str) -> HttpResponse:
    """The brand's plan gigs on the picked date for the picked program.

    Public fields only (the same ones the job board shows). Empty for event
    codes, the 3rd-party agency link and dates outside the check-in window.
    """
    if _over_limit("plan-gigs-ip", _client_ip(request), limit=60, window=300):
        return _rate_limited()
    kind, target = checkin_web.resolve_checkin_target(code)
    if (
        kind != "tenant"
        or checkin_web.is_third_party_code(code, target)
        or checkin_web.is_unbranded_photos_only_checkin(target)
    ):
        return JsonResponse({"gigs": []})
    data = _body(request)
    on_date = _parse_iso_date(_str_field(data, "eventDate"))
    if on_date is None or not _in_checkin_window(on_date):
        return JsonResponse({"gigs": []})
    chosen_type = checkin_web.resolve_checkin_event_type(target, data.get("eventTypeId"))
    gigs = plan_gigs_on(tenant=target, on_date=on_date, chosen_type=chosen_type)
    return JsonResponse({"gigs": [public_gig(g) for g in gigs]})


# --------------------------------------------------------------------------
# POST clock in / out
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_clock(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("clock-ip", _client_ip(request), limit=40, window=300):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    kind_raw = (data.get("kind") or "").strip().lower()
    if kind_raw in ("in", "clock_in", "clockin"):
        source_name = "clock_in"
    elif kind_raw in ("out", "clock_out", "clockout"):
        source_name = "clock_out"
    else:
        return _err("Tell us whether you're clocking in or out.")

    coordinates = None
    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is not None and lng is not None:
        try:
            coordinates = [float(lat), float(lng)]
        except (TypeError, ValueError):
            coordinates = None

    clock_time = None
    if source_name == "clock_in":
        raw_when = (
            data.get("clockedInAt")
            or data.get("clocked_in_at")
            or data.get("occurredAt")
        )
    else:
        raw_when = (
            data.get("clockedOutAt")
            or data.get("clocked_out_at")
            or data.get("occurredAt")
        )
    try:
        clock_time = checkin_web.parse_client_clock_time(raw_when)
    except checkin_web.ClientClockTimeError as exc:
        return _err(str(exc), status=400, code=exc.reason)
    # 409 (not 400) so a queued offline clock-in is dropped instead of
    # retried forever and shown as "on the clock". Clock-out still records
    # on a past day — that punch is how the leftover shift closes.
    if source_name == "clock_in" and checkin_web.clock_in_is_for_a_past_day(
        event, when=clock_time
    ):
        return _err(
            "That day is over, so there's no clock to start. File that "
            "day's recap, or start today's shift to clock in for today.",
            status=409,
            code="past_day",
        )

    # Already on the clock: a queued flush (or a double-tap) must not insert
    # a second clock_in. Same for an idempotency key the client retries.
    state = checkin_web.clock_state(
        ambassador_id=ambassador.id, event_id=event.id
    )
    idem = (data.get("idempotencyKey") or data.get("idempotency_key") or "")
    idem = str(idem).strip()[:80]
    idem_key = (
        f"checkin-clock-idemp:{event.id}:{ambassador.id}:{idem}" if idem else ""
    )
    if source_name == "clock_in" and state.get("state") == "clocked_in":
        return JsonResponse({"clock": state, "alreadyIn": True})
    # A queued clock-out whose first POST actually landed must not insert
    # a second punch when the phone retries.
    if source_name == "clock_out" and state.get("state") == "clocked_out":
        return JsonResponse({"clock": state, "alreadyOut": True})
    # Idempotency only short-circuits a *retry of the same open shift*.
    # After clock-out (Feel Free second shift), the first shift's key can
    # still sit in cache for 24h — replaying it must NOT block a new punch.
    if (
        source_name == "clock_in"
        and idem_key
        and cache.get(idem_key)
        and state.get("state") == "clocked_in"
    ):
        return JsonResponse({"clock": state, "alreadyIn": True, "replayed": True})

    geofence_mismatch = None
    if source_name == "clock_in" and coordinates is not None:
        confirm_far = bool(data.get("confirmFar") or data.get("confirm_far"))
        geofence_mismatch, geofence_err = checkin_web.check_clock_in_geofence(
            event, coordinates, confirm_far=confirm_far
        )
        if geofence_err is not None:
            try:
                from recaps.models import CheckinFieldIssue

                CheckinFieldIssue.objects.create(
                    kind="geofence_prompt",
                    detail=f"{geofence_mismatch:.1f} mi from venue"[:200],
                    code=code[:64],
                    tenant_id=getattr(event, "tenant_id", None),
                    event_id=getattr(event, "id", None),
                )
            except Exception:  # noqa: BLE001 — telemetry never blocks clock-in response
                logger.debug(
                    "checkin: failed to record geofence_prompt code=%s event=%s",
                    code,
                    getattr(event, "id", None),
                    exc_info=True,
                )
            return JsonResponse(geofence_err, status=409)

    try:
        amb_event, _created = checkin_web.ensure_walkup_booking(
            event, ambassador, actor=ambassador.user
        )
        checkin_web.record_attendance(
            amb_event=amb_event,
            kind=source_name,
            coordinates=coordinates,
            actor=ambassador.user,
            clock_time=clock_time,
        )
        # Same coordinates, but PLOTTED: Attendance records the punch,
        # LocationPing is what the admin map and GPS trail actually read.
        checkin_web.record_location_ping(
            ambassador=ambassador,
            event=event,
            coordinates=coordinates,
            source=source_name,
        )
        # First clock-IN → email admins so the pending walk-up gets seen.
        if source_name == "clock_in":
            checkin_web.notify_checkin_landed_if_first(event, ambassador)
            if idem_key:
                cache.set(idem_key, 1, timeout=24 * 3600)
        state = checkin_web.clock_state(
            ambassador_id=ambassador.id, event_id=event.id
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin clock failed code=%s kind=%s", code, source_name)
        return _err("Couldn't record that. Try again.", status=500, code="server")
    resp_payload: dict = {"clock": state}
    if geofence_mismatch is not None:
        resp_payload["geofenceMismatchMiles"] = geofence_mismatch
    return JsonResponse(resp_payload)


# --------------------------------------------------------------------------
# POST clear leftover clock-in (standing link — start a new day)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_clear_clock(request: HttpRequest, code: str) -> HttpResponse:
    """Close a leftover open punch so the BA can start today's check-in.

    Does not delete recaps. Recap-only agency links have no clock — still
    200 so the page can drop the restored session and pick a new date.
    """
    if _over_limit("clear-clock-ip", _client_ip(request), limit=40, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    if _is_recap_only(code):
        state = checkin_web.clock_state(
            ambassador_id=ambassador.id, event_id=event.id
        )
        return JsonResponse(
            {"cleared": True, "clockedOut": False, "clock": state}
        )
    try:
        result = checkin_web.abandon_open_clock(
            ambassador=ambassador, event=event
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin clear-clock failed code=%s", code)
        return _err("Couldn't clear that clock-in. Try again.", status=500, code="server")
    logger.info(
        "checkin clear-clock ambassador=%s event=%s clocked_out=%s",
        ambassador.id,
        event.id,
        result.get("clockedOut"),
    )
    return JsonResponse(result)


# --------------------------------------------------------------------------
# POST my-shifts (recent worked shifts + upcoming shifts + personal BA feed)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_my_shifts(request: HttpRequest, code: str) -> HttpResponse:
    """Recent shifts, upcoming approved shifts (with 1-tap ``.ics`` links), and
    personal live BA calendar feed URLs for the signed-in check-in session.
    Session-token gated like every other post-identify endpoint, and scoped to
    the link's tenant. Returns no rates or dollar amounts: the identity behind
    a check-in session is a phone number, not a login."""
    from ambassadors import checkin_history

    if _over_limit("my-shifts-ip", _client_ip(request), limit=40, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    try:
        payload = checkin_history.shift_history_for(
            ambassador=ambassador,
            tenant=event.tenant,
            request=request,
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin my-shifts failed code=%s", code)
        return _err("Couldn't load your shifts. Try again.", status=500, code="server")
    return JsonResponse(payload)


# --------------------------------------------------------------------------
# POST upload-url (signed GCS PUT for one photo)
# --------------------------------------------------------------------------
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_upload_url(request: HttpRequest, code: str) -> HttpResponse:
    # BAs file up to ~100 photos; each shot may mint a signed URL 2–3 times on
    # flaky LTE. 250/5min was tight once the walk-up photo cap moved past 50.
    if _over_limit(
        "upload-ip",
        _client_ip(request),
        limit=CHECKIN_UPLOAD_URL_RATE_LIMIT,
        window=CHECKIN_UPLOAD_URL_RATE_WINDOW_S,
    ):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    content_type = checkin_upload_content_type(
        data.get("contentType") or data.get("content_type") or ""
    )
    if content_type is None:
        return _err("Only photo and video uploads are allowed here.")
    filename = (data.get("filename") or "photo.jpg").strip()
    safe = _SAFE_NAME.sub("-", filename)[-80:] or "photo.jpg"
    blob_name = (
        f"recap_files/checkin/{event.uuid}/"
        f"{secrets.token_hex(8)}-{safe}"
    )

    try:
        from utils.gcs import generate_upload_url

        upload_url = generate_upload_url(blob_name, content_type=content_type)
    except Exception:  # noqa: BLE001
        logger.exception("checkin upload-url failed code=%s", code)
        return _err("Couldn't prepare the photo upload. Try again.", status=500, code="server")
    security_log.note(event="file.upload_link")
    security_log.note_file(blob_name)
    return JsonResponse({"uploadUrl": upload_url, "blobName": blob_name})


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_upload_photo(request: HttpRequest, code: str) -> HttpResponse:
    """API-relay fallback when direct browser PUT to GCS fails (e.g. Android
    Chrome ERR_UPLOAD_FILE_CHANGED, QUIC reset, or hostile store Wi-Fi blocking
    storage.googleapis.com while api.igniteproductions.co stays reachable).

    Multipart: ``session``, ``file``, optional ``filename``, ``contentType``.
    Stores directly in GCS via ``utils.gcs.upload_bytes`` under the same
    ``recap_files/checkin/<event_uuid>/...`` namespace and returns ``{blobName}``.
    """
    if _over_limit(
        "upload-ip",
        _client_ip(request),
        limit=CHECKIN_UPLOAD_URL_RATE_LIMIT,
        window=CHECKIN_UPLOAD_URL_RATE_WINDOW_S,
    ):
        return _rate_limited()
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        declared = 0
    if declared > CHECKIN_PHOTO_RELAY_MAX_BYTES + 128 * 1024:
        return _err(
            "Photo is too large to relay — try taking a smaller photo.",
            status=413,
            code="too_large",
        )
    try:
        session = request.POST.get("session") or ""
        upload = request.FILES.get("file")
        raw_filename = request.POST.get("filename") or getattr(upload, "name", "") or "photo.jpg"
        raw_content_type = (
            request.POST.get("contentType")
            or request.POST.get("content_type")
            or getattr(upload, "content_type", "")
            or ""
        )
    except Exception:  # noqa: BLE001 — malformed multipart payload
        return _err("Couldn't read that photo upload. Try again.", code="bad_upload")

    loaded, err = _load_session(code, session)
    if err is not None:
        return err
    event, _ambassador = loaded

    if upload is None or upload.size <= 0:
        return _err("That photo was empty — please pick or take it again.", code="bad_upload")
    if upload.size > CHECKIN_PHOTO_RELAY_MAX_BYTES:
        return _err(
            "Photo is too large to relay — try taking a smaller photo.",
            status=413,
            code="too_large",
        )

    content_type = checkin_upload_content_type(raw_content_type)
    if content_type is None:
        return _err("Only photo and video uploads are allowed here.")

    safe = _SAFE_NAME.sub("-", raw_filename.strip())[-80:] or "photo.jpg"
    blob_name = f"recap_files/checkin/{event.uuid}/{secrets.token_hex(8)}-{safe}"
    moderation_warning = False
    moderation_categories: list[str] = []
    try:
        from utils.gcs import upload_bytes

        data = upload.read()
        if not data:
            return _err("That photo was empty — please pick or take it again.", code="bad_upload")
        if content_type.startswith("image/") and getattr(settings, "OPENAI_MODERATION_ENABLED", True):
            try:
                from recaps.pdf import downscale_image_bytes
                from utils.ai_text import moderate_content

                is_heic = "heic" in content_type.lower() or "heif" in content_type.lower()
                mod_bytes = downscale_image_bytes(
                    data, max_dim=512, quality=75, force_jpeg=is_heic
                )
                mod_ct = "image/jpeg" if mod_bytes is not data else content_type
                mod = moderate_content(
                    image_bytes=mod_bytes,
                    content_type=mod_ct,
                    timeout=6.0,
                )
                if mod.get("flagged"):
                    moderation_categories = list(mod.get("categories") or [])
                    hard_block = {"sexual/minors", "violence/graphic", "self-harm/intent", "self-harm/instructions"}
                    if hard_block.intersection(moderation_categories):
                        logger.warning(
                            "checkin upload-photo blocked by moderation code=%s event=%s cats=%s",
                            code,
                            event.id,
                            moderation_categories,
                        )
                        return _err(
                            "That photo could not be uploaded because it failed our safety check.",
                            status=400,
                            code="moderation_blocked",
                        )
                    moderation_warning = True
                    logger.warning(
                        "checkin upload-photo soft-flagged by moderation code=%s event=%s cats=%s",
                        code,
                        event.id,
                        moderation_categories,
                    )
            except Exception:  # noqa: BLE001 — moderation is fail-open
                pass
        upload_bytes(blob_name, data, content_type=content_type)
    except Exception:  # noqa: BLE001
        logger.exception("checkin upload-photo relay failed code=%s event=%s", code, event.id)
        return _err("Couldn't save that photo right now. Try again.", status=500, code="server")

    logger.info(
        "checkin upload-photo relay ok code=%s event=%s bytes=%s content_type=%s",
        code,
        event.id,
        len(data),
        content_type,
    )
    payload: dict[str, object] = {"blobName": blob_name, "relay": True}
    if moderation_warning:
        payload["moderationWarning"] = True
        payload["moderationCategories"] = moderation_categories
    return JsonResponse(payload)


def _image_bytes(raw: object) -> bytes:
    if not isinstance(raw, str):
        return b""
    text = raw.strip()
    if text.startswith("data:") and "," in text:
        text = text.split(",", 1)[1]
    if not text or len(text) > 6_000_000:
        return b""
    try:
        return base64.b64decode(text, validate=False)
    except Exception:  # noqa: BLE001 — bad payload degrades to "unavailable"
        return b""


# --------------------------------------------------------------------------
# POST photo-check  (advisory classification; never rejects the upload)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_photo_check(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("photo-check-ip", _client_ip(request), limit=120, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, _ambassador = loaded
    content_type = str(data.get("contentType") or data.get("content_type") or "image/jpeg")
    image = _image_bytes(data.get("imageBase64") or data.get("image") or "")
    if len(image) > 4_000_000:
        image = b""
    buckets = checkin_web.serialize_photo_buckets(event) or []
    chosen_id = str(data.get("category") or data.get("bucketId") or "").strip()
    chosen_name = ""
    names: list[str] = []
    for bucket in buckets:
        name = str(bucket.get("name") or "")
        if name:
            names.append(name)
        if str(bucket.get("id") or "") == chosen_id:
            chosen_name = name
    return JsonResponse(
        classify_photo(
            image,
            content_type=content_type,
            bucket_names=names,
            chosen_bucket_name=chosen_name,
        )
    )


# --------------------------------------------------------------------------
# POST shelf-coach  (aisle nudges from shelf vision; optional ShelfReading)
# --------------------------------------------------------------------------
SHELF_COACH_IP_LIMIT = 60  # per 5 minutes
SHELF_COACH_SESSION_LIMIT = 24  # per hour, one BA on one shift


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_shelf_coach(request: HttpRequest, code: str) -> HttpResponse:
    """Advisory shelf read for a walk-up photo. Never rejects the upload.

    Optional ``fileId`` (CustomRecapFile id already filed on this event's
    recap) upserts a ``ShelfReading`` so cron / staff review share one truth.
    """
    if _over_limit("shelf-coach-ip", _client_ip(request), limit=SHELF_COACH_IP_LIMIT, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    session_key = f"{getattr(event, 'id', '?')}:{getattr(ambassador, 'id', '?')}"
    if _over_limit(
        "shelf-coach-session",
        session_key,
        limit=SHELF_COACH_SESSION_LIMIT,
        window=3600,
    ):
        return _rate_limited()

    content_type = str(data.get("contentType") or data.get("content_type") or "image/jpeg")
    if not content_type.startswith("image/"):
        content_type = "image/jpeg"
    image = _image_bytes(data.get("imageBase64") or data.get("image") or "")
    if len(image) > 4_000_000:
        image = b""

    from ambassadors.checkin_web import _event_products
    from recaps.shelf_coach import MODE_SHELF, detect_coach_mode

    brand = (getattr(getattr(event, "tenant", None), "name", None) or "").strip()
    product_names = [
        (p.get("name") or "").strip()
        for p in (_event_products(event) or [])
        if (p.get("name") or "").strip()
    ]
    coach_mode = detect_coach_mode(
        data.get("mode"),
        data.get("bucketName") or data.get("bucket_name"),
    )
    result = coach_shelf_photo(
        image,
        brand=brand,
        product_names=product_names,
        content_type=content_type,
        mode=coach_mode,
    )
    answer = result.pop("_answer", None) if isinstance(result, dict) else None

    persisted = False
    file_raw = data.get("fileId") or data.get("file_id") or data.get("customRecapFileId")
    # Only persist real read/unreadable answers for THIS BA's shelf photo —
    # never another ambassador's file on the same event, and never burn cron
    # attempts on a transient vision failure (available=false / no _answer).
    if (
        coach_mode == MODE_SHELF
        and result.get("available")
        and answer is not None
        and file_raw not in (None, "")
    ):
        try:
            file_id = int(str(file_raw).strip())
        except (TypeError, ValueError):
            file_id = None
        if file_id is not None and getattr(ambassador, "id", None) is not None:
            from recaps.shelf_check import SHELF_CATEGORY_IREGEX, _image_q
            from recaps.models import CustomRecapFile

            recap_file = (
                CustomRecapFile.objects.select_related("custom_recap")
                .filter(
                    id=file_id,
                    custom_recap__event_id=event.id,
                    custom_recap__tenant_id=event.tenant_id,
                    custom_recap__ambassador_id=ambassador.id,
                    file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
                )
                .filter(_image_q())
                .first()
            )
            if recap_file is not None:
                try:
                    persisted = persist_shelf_reading(recap_file, answer)
                except Exception:  # noqa: BLE001 — coaching still returns
                    logger.exception("shelf coach persist failed file=%s", file_id)

    return JsonResponse(pack_shelf_coach_response(result, persisted=persisted))


# --------------------------------------------------------------------------
# POST voice-draft  (proposals for the whole form; does not file or approve)
# POST voice-transcribe  (audio → text → the same proposals; audio not kept)
# --------------------------------------------------------------------------
# Each draft is a paid model call; each transcription is two. A BA records
# once or twice a shift.
VOICE_DRAFT_IP_LIMIT = 30  # per 5 minutes
VOICE_DRAFT_SESSION_LIMIT = 12  # per hour, one BA on one shift
VOICE_AUDIO_IP_LIMIT = 12  # per 5 minutes
VOICE_AUDIO_SESSION_LIMIT = 8  # per hour, one BA on one shift
VOICE_AUDIO_MAX_BYTES = 10 * 1024 * 1024
VOICE_AUDIO_MAX_SECONDS = 180
# The page stops recording at 3:00; allow a little for the stop to land.
_VOICE_AUDIO_DURATION_GRACE_MS = 5_000
_VOICE_TRANSCRIBE_TIMEOUT = 45.0
VOICE_TRANSCRIBE_UNAVAILABLE = "Couldn't hear that recording. Type what happened instead."


def _voice_template(event) -> tuple[list[dict], list[dict]]:
    """The host template's fields (form order) and its product list."""
    template = checkin_web.serialize_template(event) or {}
    fields = [
        field
        for section in template.get("sections") or []
        for field in section.get("fields") or []
        if isinstance(field, dict)
    ]
    if not fields:
        fields = [f for f in template.get("fields") or [] if isinstance(f, dict)]
    products = [p for p in template.get("products") or [] if isinstance(p, dict)]
    return fields, products


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_voice_draft(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("voice-draft-ip", _client_ip(request), limit=VOICE_DRAFT_IP_LIMIT, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("voice-draft-session", who, limit=VOICE_DRAFT_SESSION_LIMIT, window=3600):
        return _rate_limited()
    fields, products = _voice_template(event)
    transcript = data.get("transcript") or ""
    if not isinstance(transcript, str):
        transcript = ""
    return JsonResponse(structure_transcript(transcript, fields, products))


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_voice_transcribe(request: HttpRequest, code: str) -> HttpResponse:
    """A short recording of the BA talking about the shift → the transcript
    plus proposals for the form (the same shape as voice-draft).

    Multipart: ``session``, ``audio`` (webm / mp4 / m4a / mp3 / ogg / wav),
    optional ``durationMs``. The audio is held in memory for this request,
    sent to speech-to-text once, and dropped. It is never written to storage
    and never logged; only its size, type and length are.
    """
    from recaps.voice_draft import transcription_hint
    from utils.ai_text import AiUnavailable, transcribe_audio, transcription_extension

    ip = _client_ip(request)
    if _over_limit("voice-audio-ip", ip, limit=VOICE_AUDIO_IP_LIMIT, window=300):
        return _rate_limited()
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except (TypeError, ValueError):
        declared = 0
    # Refuse an oversized body before reading it.
    if declared > VOICE_AUDIO_MAX_BYTES + 64 * 1024:
        return _err("That recording is too long. Keep it under 3 minutes.", status=413, code="too_large")
    try:
        session = request.POST.get("session") or ""
        upload = request.FILES.get("audio")
    except Exception:  # noqa: BLE001 — a malformed multipart body
        return _err("Send the recording again.", code="bad_audio")
    loaded, err = _load_session(code, session)
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if upload is None:
        return _err("Send the recording again.", code="bad_audio")
    content_type = (getattr(upload, "content_type", "") or "").lower()
    if transcription_extension(content_type) is None:
        return _err("That recording format can't be read.", code="bad_audio")
    if upload.size <= 0:
        return _err("That recording was empty.", code="bad_audio")
    if upload.size > VOICE_AUDIO_MAX_BYTES:
        return _err("That recording is too long. Keep it under 3 minutes.", status=413, code="too_large")
    try:
        duration_ms = int(request.POST.get("durationMs") or 0)
    except (TypeError, ValueError):
        duration_ms = 0
    if duration_ms > VOICE_AUDIO_MAX_SECONDS * 1000 + _VOICE_AUDIO_DURATION_GRACE_MS:
        return _err("That recording is too long. Keep it under 3 minutes.", status=413, code="too_large")
    if _over_limit("voice-audio-session", who, limit=VOICE_AUDIO_SESSION_LIMIT, window=3600):
        return _rate_limited()

    fields, products = _voice_template(event)
    req_lang = str(request.POST.get("lang") or "en").strip().lower()[:2]
    voice_lang = req_lang if req_lang in {"en", "es"} else "en"
    audio = upload.read()
    ok = False
    transcript = ""
    try:
        transcript = transcribe_audio(
            audio,
            content_type=content_type,
            prompt=transcription_hint(fields, products),
            language=voice_lang,
            timeout=_VOICE_TRANSCRIBE_TIMEOUT,
        )
        ok = True
    except AiUnavailable:
        transcript = ""
    except Exception:  # noqa: BLE001 — the BA can still type
        logger.exception("checkin voice transcribe failed code=%s", code)
        transcript = ""
    finally:
        size = len(audio)
        del audio
        logger.info(
            "checkin voice transcribe code=%s bytes=%d type=%s duration_ms=%d ok=%s chars=%d",
            code,
            size,
            content_type.split(";", 1)[0],
            duration_ms,
            ok,
            len(transcript),
        )
    if not ok:
        return JsonResponse(
            {
                "transcribed": False,
                "transcript": "",
                "message": VOICE_TRANSCRIBE_UNAVAILABLE,
                "draft": None,
            }
        )
    if not transcript:
        return JsonResponse(
            {
                "transcribed": True,
                "transcript": "",
                "message": "Didn't catch any words. Try again a little closer to the phone.",
                "draft": None,
            }
        )
    return JsonResponse(
        {
            "transcribed": True,
            "transcript": transcript,
            "message": "",
            "draft": structure_transcript(transcript, fields, products),
        }
    )


# --------------------------------------------------------------------------
# POST product-question  (answers from the brand's own material only)
# --------------------------------------------------------------------------
# Each answer is a paid model call. A BA asks a handful per shift; a whole
# brand's crew asks a few hundred a day at most.
PRODUCT_QA_IP_LIMIT = 30  # per 5 minutes
PRODUCT_QA_SESSION_LIMIT = 20  # per hour, one BA on one shift
PRODUCT_QA_TENANT_LIMIT = 300  # per hour, the whole brand


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_product_question(request: HttpRequest, code: str) -> HttpResponse:
    """A short answer to a product question, from this brand's notes, catalog
    and training material only. Refusals and "not configured" come back as a
    200 with ``answered: false`` and a plain line the page shows as-is."""
    from ambassadors import product_qa

    if _over_limit("product-qa-ip", _client_ip(request), limit=PRODUCT_QA_IP_LIMIT, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    tenant = getattr(event, "tenant", None)
    if tenant is None:
        return _err("Couldn't find this brand.", status=404, code="not_found")
    question = data.get("question")
    question = " ".join(question.split()) if isinstance(question, str) else ""
    if len(question) < 3:
        return _err("Type a question first.", code="empty_question")
    if len(question) > product_qa.QUESTION_MAX_CHARS:
        return _err(
            f"Keep it under {product_qa.QUESTION_MAX_CHARS} characters.",
            code="question_too_long",
        )
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("product-qa-session", who, limit=PRODUCT_QA_SESSION_LIMIT, window=3600):
        return _err(
            "That's a lot of questions this shift. Check with your lead.",
            status=429,
            code="rate_limited",
        )
    if _over_limit("product-qa-tenant", str(tenant.id), limit=PRODUCT_QA_TENANT_LIMIT, window=3600):
        return _rate_limited()
    req_lang = str(data.get("lang") or "en").strip().lower()[:2]
    qa_lang = req_lang if req_lang in {"en", "es"} else "en"
    try:
        result = product_qa.answer_question(tenant=tenant, question=question, lang=qa_lang)
    except Exception:  # noqa: BLE001 — the BA keeps working without it
        logger.exception("checkin product question failed code=%s", code)
        from tenants.models import BaProductQuestion

        result = {
            "answer": product_qa.AI_UNAVAILABLE,
            "outcome": BaProductQuestion.OUTCOME_AI_UNAVAILABLE,
            "answered": False,
            "source": "",
        }
    product_qa.log_question(
        tenant=tenant, event=event, ambassador=ambassador, question=question, result=result
    )
    return JsonResponse(
        {
            "answer": result["answer"],
            "answered": bool(result["answered"]),
            "outcome": result["outcome"],
            "source": result["source"],
        }
    )


# --------------------------------------------------------------------------
# POST credentials/upload  (web BA compliance credential upload on check-in)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_credential_upload(request: HttpRequest, code: str) -> HttpResponse:
    """Allow an identified BA on /checkin/:code to upload a compliance doc
    (TABC/alcohol cert, food handler, ID) directly into their vault."""
    from academy.readiness import upload_public_credential_document

    if _over_limit("checkin-cred-ip", _client_ip(request), limit=15, window=600):
        return _rate_limited()
    session_token = (
        request.POST.get("session")
        or request.META.get("HTTP_X_CHECKIN_SESSION")
        or ""
    )
    loaded, err = _load_session(code, session_token)
    if err is not None:
        return err
    _event, ambassador = loaded
    res = upload_public_credential_document(
        uploaded_file=request.FILES.get("file"),
        doc_type=request.POST.get("docType") or request.POST.get("doc_type") or "",
        title=request.POST.get("title") or "",
        expires_on_raw=request.POST.get("expiresOn") or request.POST.get("expires_on") or "",
        ambassador=ambassador,
    )
    if not res.get("ok"):
        return _err(res.get("error") or "Upload failed.", code="upload_failed")
    return JsonResponse(res)


# --------------------------------------------------------------------------
# POST tally-read  (proposes numbers from a tally photo; saves nothing)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_tally_read(request: HttpRequest, code: str) -> HttpResponse:
    """Numbers read off a photo of a tally sheet, for the form's number
    fields. The ambassador accepts each one on the page; nothing is saved
    here and the photo is not kept. Any failure is the same plain "could not
    read" answer, and the form carries on without it.
    """
    from recaps.tally_reader import TALLY_UNREADABLE, read_tally_photo

    unreadable = {
        "available": False,
        "values": [],
        "productSamples": [],
        "message": TALLY_UNREADABLE,
    }
    ip = _client_ip(request)
    if _over_limit("tally-read-ip", ip, limit=TALLY_READ_IP_LIMIT, window=300):
        return _rate_limited()
    data = _body(request)
    token = data.get("session") or ""
    loaded, err = _load_session(code, token)
    if err is not None:
        return err
    event, ambassador = loaded
    # One ambassador on one shift: a tally sheet is read once or twice.
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("tally-read-session", who, limit=TALLY_READ_SESSION_LIMIT, window=600):
        return _rate_limited()
    try:
        image = _image_bytes(data.get("imageBase64") or data.get("image") or "")
        content_type = str(data.get("contentType") or data.get("content_type") or "image/jpeg")
        template = checkin_web.serialize_template(event) or {}
        result = read_tally_photo(
            image,
            content_type=content_type,
            template=template,
            include_products=bool(data.get("includeProducts")),
        )
    except Exception:  # noqa: BLE001 — advisory: the form works without it
        logger.exception("checkin tally read failed code=%s", code)
        result = unreadable
    return JsonResponse(result)


# --------------------------------------------------------------------------
# POST receipt-read  (proposes brand spend + mismatch/duplicate advisories)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_receipt_read(request: HttpRequest, code: str) -> HttpResponse:
    """Brand spend proposal and pre-submit store/date/duplicate advisories
    from a receipt photo dropped into an expense bucket.

    Nothing is saved here and no failure ever blocks recap submission.
    """
    unreadable = {
        "available": False,
        "proposedSpend": None,
        "receiptTotal": None,
        "brandProductSubtotal": None,
        "excludedNonBrandTotal": None,
        "excludedNonBrandCount": 0,
        "merchant": "",
        "storeNumber": "",
        "receiptDate": "",
        "dedupeKey": "",
        "advisories": [],
        "message": RECEIPT_UNREADABLE,
    }
    ip = _client_ip(request)
    if _over_limit("receipt-read-ip", ip, limit=RECEIPT_READ_IP_LIMIT, window=300):
        return _rate_limited()
    data = _body(request)
    token = data.get("session") or ""
    loaded, err = _load_session(code, token)
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("receipt-read-session", who, limit=RECEIPT_READ_SESSION_LIMIT, window=600):
        return _rate_limited()
    try:
        image = _image_bytes(data.get("imageBase64") or data.get("image") or "")
        content_type = str(
            data.get("contentType") or data.get("content_type") or "image/jpeg"
        )
        result = read_checkin_receipt(
            image,
            content_type=content_type,
            event=event,
            ambassador=ambassador,
            client_sha256=str(data.get("sha256") or ""),
            blob_name=str(data.get("blobName") or data.get("blob_name") or ""),
            store_name=_str_field(data, "storeName"),
            store_number=_str_field(data, "storeNumber"),
        )
    except Exception:  # noqa: BLE001 — advisory: never block submission
        logger.exception("checkin receipt read failed code=%s", code)
        result = unreadable
    return JsonResponse(result)


# --------------------------------------------------------------------------
# POST recap-check  (advisory; never files, never refuses a recap)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_recap_check(request: HttpRequest, code: str) -> HttpResponse:
    """Things to fix or confirm in the answers, before the BA submits.

    Reads only. The page submits whatever this returns, including an error:
    a 429, a 500 or a timeout all mean "nothing to mention".
    """
    ip = _client_ip(request)
    if _over_limit("recap-check-ip", ip, limit=40, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    field_values = data.get("fieldValues") or data.get("field_values") or []
    if not isinstance(field_values, list):
        field_values = []
    total_engagements = data.get("totalEngagements")
    try:
        total_engagements = (
            int(total_engagements) if total_engagements is not None else None
        )
    except (TypeError, ValueError):
        total_engagements = None
    try:
        photo_count = int(data.get("photoCount") or 0)
    except (TypeError, ValueError):
        photo_count = 0

    try:
        fields = _template_fields_for_check(event)
        # The model step has its own, lower budget per network. Past it the
        # rule checks still run.
        use_model = not _over_limit("recap-check-model-ip", ip, limit=15, window=300)
        result = precheck_recap(
            template_fields=fields,
            field_values=field_values,
            total_engagements=total_engagements,
            photo_count=photo_count,
            event=event,
            ambassador=ambassador,
            use_model=use_model,
            receipt_spend=_receipt_spend(data),
        )
        result = {**result, "items": public_items(result.get("items") or [])}
    except Exception:  # noqa: BLE001 — advisory: a fault here means "no notes"
        logger.exception("checkin recap check failed code=%s", code)
        result = {"items": [], "modelChecked": False}
    return JsonResponse(result)


def _template_fields_for_check(event) -> list[dict]:
    template = checkin_web.serialize_template(event) or {}
    return [
        field
        for section in template.get("sections") or []
        for field in section.get("fields") or []
        if isinstance(field, dict)
    ]


def _receipt_spend(data: dict) -> dict | None:
    """The brand total the page read off this recap's receipt photos
    (``receipt-read``), sent back with the answers. Advisory input only: it
    can add a "receipts don't match" note, nothing else."""
    raw = data.get("receiptSpend")
    if not isinstance(raw, dict):
        return None
    total = raw.get("total")
    if not isinstance(total, (str, int, float)) or isinstance(total, bool):
        return None
    return {"total": str(total)[:16]}


# --------------------------------------------------------------------------
# POST recap
# --------------------------------------------------------------------------
# A claim younger than this is a first request still being processed; an
# older one with no recap is a request that died mid-flight (instance killed).
RECAP_CLAIM_STALE_SECONDS = 120


def _recap_already_holds(recap_id: int, field_values: list, files: list) -> bool:
    """True when recap ``recap_id`` has these answers and one of these photos."""
    from recaps.models import CustomFieldValue, CustomRecapFile
    from utils.gcs import extract_blob_name_from_url

    raw_names = [
        f.get("blobName") or f.get("blob_name") or f.get("file")
        for f in files
        if isinstance(f, dict)
    ]
    blobs = [extract_blob_name_from_url(raw) for raw in raw_names if isinstance(raw, str)]
    if not CustomRecapFile.objects.filter(
        custom_recap_id=recap_id, url__in=[b for b in blobs if b]
    ).exists():
        return False
    saved = {
        str(field_id): value
        for field_id, value in CustomFieldValue.objects.filter(
            custom_recap_id=recap_id
        ).values_list("custom_field_id", "value")
    }
    return all(
        saved.get(str(fv.get("customFieldId") or fv.get("custom_field_id")))
        == str(fv.get("value"))
        for fv in field_values
        if isinstance(fv, dict) and fv.get("value") is not None
    )


def _claim_recap_submission(
    *, key: str, ambassador, event, file_another: bool, field_values: list, files: list,
    own_key: bool = False,
):
    """Record that recap submit ``key`` is being processed.

    Returns ``(claim, early_response)``. A key that already filed a recap runs
    again: ``submit_checkin_recap`` updates ``claim.recap``, which is how a
    re-send, a late photo or a reopened "File another" joins the recap it
    belongs to. ``early_response`` is set when the first request with this key
    is still in flight (503, so the phone keeps the recap queued and asks again).

    ``file_another``: what the PAGE asked for, not what the link forces.
    ``own_key``: the page says that no other recap ever had this key, so the one
    it filed is this recap, whatever its answers are by now.
    """
    from datetime import timedelta

    from django.db import IntegrityError, transaction

    from recaps.models import CheckinRecapSubmission

    another_key = f"new:{key}"[:80]
    mine = CheckinRecapSubmission.objects.filter(ambassador=ambassador)
    earlier = mine.filter(key=key).first()
    another = mine.filter(key=another_key).first() if own_key or file_another else None
    found = earlier or another
    if own_key and found is not None and (earlier is None or another is None):
        key = found.key
    elif file_another:
        # A page saved before Dec 2026 sends "File another" with the key of the
        # recap still waiting on the phone. That is a second recap, so it gets
        # its own claim: neither can overwrite the other, and each re-send finds
        # its own. The row has no column for this, hence the prefix. A row from
        # before the prefix is the same recap only if it holds the same content.
        filed_id = getattr(earlier, "recap_id", None)
        if earlier is None or (
            filed_id and not _recap_already_holds(filed_id, field_values, files)
        ):
            key = another_key

    try:
        with transaction.atomic():
            claim = CheckinRecapSubmission.objects.create(
                key=key, ambassador=ambassador, event=event
            )
        return claim, None
    except IntegrityError:
        pass
    prior = CheckinRecapSubmission.objects.filter(
        ambassador=ambassador, key=key
    ).first()
    if prior is None:
        return None, None
    if prior.recap_id:
        return prior, None
    if prior.created_at < dj_tz.now() - timedelta(seconds=RECAP_CLAIM_STALE_SECONDS):
        CheckinRecapSubmission.objects.filter(pk=prior.pk).update(created_at=dj_tz.now())
        return prior, None
    return None, _err(
        "Still sending your recap. It's saved on your phone and will finish.",
        status=503,
        code="in_progress",
    )


def _stale_template_error(data: dict, template) -> JsonResponse | None:
    """409 when the page filled a different form than the event has now.

    The BA switched program ("Wrong program? Change it") from another tab, or
    a recap queued offline before the switch is replaying. Its field ids
    belong to the old form, so filing it would save a recap with no answers
    and lock the shift. Pages that predate the switch send no ``templateId``
    and are not checked."""
    sent = str(data.get("templateId") or data.get("template_id") or "").strip()
    if not sent or template is None or sent == str(template.id):
        return None
    logger.warning(
        "checkin recap refused, stale form sent=%.80s current=%s", sent, template.id
    )
    return _err(
        "Your program was changed, so this page has the old questions. "
        "Reload to see the new form. Your answers are still on this phone.",
        # Not 409: the page's offline queue reads 409 as "already filed" and
        # would drop the answers. 422 keeps them on the phone as refused.
        status=422,
        code="program_changed",
    )


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_recap(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("recap-ip", _client_ip(request), limit=20, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    # A time-sheet-only brand never takes a recap through the link — the page
    # never offers one, and a stale page or a replayed offline queue must not
    # file one against the brand's blank template either.
    if checkin_web.is_timesheet_only(getattr(event, "tenant", None)):
        return _err(
            "This link is a time clock only — there's no recap to file.",
            status=409,
            code="timesheet_only",
        )

    template = checkin_web.resolve_template_for_event(event)
    if template is None:
        return _err(
            "This event has no recap form set up. Ask your lead.",
            status=409,
            code="no_template",
        )
    stale = _stale_template_error(data, template)
    if stale is not None:
        return stale

    field_values = data.get("fieldValues") or data.get("field_values") or []
    files = data.get("files") or []
    product_samples = data.get("productSamples") or data.get("product_samples") or []
    # None: the page sent no units sold at all, which a re-send must not read
    # as "sold none".
    product_sales = data.get("productSales", data.get("product_sales"))
    total_engagements = data.get("totalEngagements")
    if total_engagements is not None:
        try:
            total_engagements = int(total_engagements)
        except (TypeError, ValueError):
            total_engagements = None

    if not isinstance(field_values, list) or not isinstance(files, list):
        return _err("Malformed recap.")

    # Standing tenant links may file more than one recap on the same event
    # (same market, same day). Per-event codes stay one-per-activation.
    kind, _target = checkin_web.resolve_checkin_target(code)
    force_new = bool(data.get("forceNew") or data.get("asNew"))
    if kind != "tenant":
        force_new = False
    file_another = force_new
    if kind == "tenant" and checkin_web.is_recap_only_code(code, _target):
        # Agency filers submit many recaps on the same store/day without a
        # clock; never overwrite the previous filing.
        force_new = True

    shift_label = (
        data.get("shiftLabel") or data.get("shift_label") or ""
    )
    if isinstance(shift_label, str):
        shift_label = shift_label.strip() or None
    else:
        shift_label = None
    if force_new and (
        data.get("secondShift") or data.get("asSecondShift") or data.get("second_shift")
    ):
        shift_label = shift_label or checkin_web.SECOND_SHIFT_LABEL

    idem = str(data.get("idempotencyKey") or data.get("idempotency_key") or "")
    idem = idem.strip()[:80]
    claim = None
    if idem:
        claim, early = _claim_recap_submission(
            key=idem, ambassador=ambassador, event=event, file_another=file_another,
            field_values=field_values, files=files, own_key=data.get("ownKey") is True,
        )
        if early is not None:
            return early

    response = _submit_recap_and_respond(
        request, code, data, event, ambassador, template, kind, _target,
        field_values=field_values, files=files, product_samples=product_samples,
        product_sales=product_sales,
        total_engagements=total_engagements, force_new=force_new,
        shift_label=shift_label, claim=claim,
    )
    if claim is not None and response.status_code != 200:
        # Nothing was filed: free the key so the phone's retry is not
        # answered "in progress" for the next two minutes.
        from recaps.models import CheckinRecapSubmission

        CheckinRecapSubmission.objects.filter(pk=claim.pk, recap__isnull=True).delete()
    return response


def _submit_recap_and_respond(
    request, code, data, event, ambassador, template, kind, _target, *,
    field_values, files, product_samples, product_sales, total_engagements, force_new,
    shift_label, claim,
) -> HttpResponse:
    try:
        recap = checkin_web.submit_checkin_recap(
            event=event,
            ambassador=ambassador,
            template=template,
            field_values=field_values,
            files=files,
            total_engagements=total_engagements,
            product_samples=product_samples if isinstance(product_samples, list) else [],
            product_sales=product_sales if isinstance(product_sales, list) else None,
            force_new=force_new,
            third_party=kind == "tenant" and checkin_web.is_third_party_code(code, _target),
            source_label=(
                checkin_web.team_recap_source_label(code, _target) if kind == "tenant" else ""
            ),
            shift_label=shift_label,
            used_corpo_card=checkin_web.parse_used_corpo_card(
                data.get("usedCorpoCard", data.get("used_corpo_card"))
            ),
            # Not required here: queued offline recaps and cached pages predate
            # the Store boxes; the page enforces them for store-identity brands.
            store_name=(
                _str_field(data, "storeName")
                if checkin_web.requires_store_identity(event.tenant, event)
                else ""
            ),
            # Absent when the form had no store number box (older pages too).
            store_number=_str_field(data, "storeNumber") if "storeNumber" in data else None,
            store_number_shown=_str_field(data, "storeNumberShown"),
            co_brands=(
                data.get("coBrands")
                if isinstance(data.get("coBrands"), list)
                else None
            ),
            submission=claim,
            late_photos=data.get("latePhotos") is True,
            late_photo_blobs=data.get("latePhotoBlobs"),
        )
    except checkin_web.RecapNeedsAPhoto as exc:
        # The BA's to fix, not a server fault — so a 400 carrying the SAME
        # sentence the page uses for its own check, and whichever layer refuses,
        # the BA reads one message. `warning`, not `exception`: a refused
        # request is not a bug and shouldn't page anyone.
        logger.warning("checkin recap refused, no photo, code=%s: %s", code, exc)
        return _err(
            "Add at least one photo of your event.",
            status=400,
            code="needs_photo",
        )
    except RecapNeedsAReceipt as exc:
        # Spend entered, no receipt photo. The BA's to fix while they still
        # have the receipt in hand; same sentence the page shows.
        logger.warning(
            "checkin recap refused, spend without receipt, code=%s: $%.2f",
            code,
            exc.amount,
        )
        return _err(exc.message, status=400, code=NEEDS_RECEIPT_CODE)
    except RecapMultipleReceipts as exc:
        # One or more attached receipt photos show multiple paper receipts.
        # Returned as 400 carrying blockedBlobs so the page highlights those
        # exact tiles and asks the BA to upload one photo per receipt.
        logger.warning(
            "checkin recap refused, multiple receipts in one photo, code=%s: %d blob(s)",
            code,
            exc.count,
        )
        return JsonResponse(
            {
                "error": MULTIPLE_RECEIPTS_CODE,
                "message": exc.message,
                "blockedBlobs": exc.blob_names,
            },
            status=400,
        )
    except checkin_web.RecapAlreadyApproved:
        # Not a fault and not retryable: staff approved this recap, so the
        # public link may no longer change it.
        logger.warning("checkin recap refused, already approved, code=%s", code)
        return _err(
            checkin_web.RECAP_ALREADY_APPROVED_MESSAGE,
            status=400,
            code="recap_approved",
        )
    except NeedsPayableMileage as exc:
        logger.warning("checkin recap refused, mileage, code=%s: %s", code, exc)
        return _err(
            str(exc) or "Complete your mileage stops before filing the recap.",
            status=400,
            code="needs_payable_mileage",
        )
    except SpendAmountNeedsCents as exc:
        logger.warning("checkin recap refused, spend cents, code=%s: %s", code, exc)
        return _err(str(exc), status=400, code="spend_needs_cents")
    except SignoffIncomplete as exc:
        # The clerk sign-off is part of filing the recap. Clock-out is a
        # different endpoint and does not hit this.
        logger.warning("checkin recap refused, sign-off, code=%s: %s", code, exc)
        return _err(str(exc), status=400, code="needs_signoff")
    except Exception:  # noqa: BLE001
        logger.exception("checkin recap submit failed code=%s", code)
        return _err("Couldn't submit your recap. Try again.", status=500, code="server")
    recap_only = kind == "tenant" and checkin_web.is_recap_only_code(code, _target)
    _record_submit_checks(
        recap, data, event, ambassador,
        field_values=field_values, files=files,
        total_engagements=total_engagements,
        recap_only=recap_only,
        keep_hours=data.get("latePhotos") is True,
    )
    photos_only = checkin_web.is_unbranded_photos_only_checkin(
        getattr(event, "tenant", None)
    )
    return JsonResponse(
        {
            "success": True,
            "message": "Photos saved. Thanks!" if photos_only else "Recap submitted. Thanks!",
            "pendingReview": not bool(getattr(ambassador, "is_active", False)),
            # "File another" sent again: this updated the recap it filed before.
            # ``updated`` tells the page so: a server that only remembers the
            # key also says "replayed", and has saved nothing.
            **(
                {"already": True, "replayed": True, "updated": True}
                if force_new and claim is not None and claim.recap_id == recap.pk
                else {}
            ),
        }
    )


def _clean_reported_hours(data: dict) -> tuple[str, str, str]:
    start = " ".join(
        str(
            data.get("reportedStartTime")
            or data.get("reported_start_time")
            or data.get("startTime")
            or data.get("start_time")
            or ""
        ).split()
    )[:64]
    end = " ".join(
        str(
            data.get("reportedEndTime")
            or data.get("reported_end_time")
            or data.get("endTime")
            or data.get("end_time")
            or ""
        ).split()
    )[:64]
    note = " ".join(
        str(
            data.get("reportedHoursNote")
            or data.get("reported_hours_note")
            or data.get("note")
            or ""
        ).split()
    )[:300]
    return start, end, note


def _record_submit_checks(
    recap,
    data,
    event,
    ambassador,
    *,
    field_values,
    files,
    total_engagements,
    recap_only: bool = False,
    keep_hours: bool = False,
) -> None:
    """Keep what the answer check finds on the filed recap, with the codes
    the ambassador confirmed ("This is correct") and the ones on screen when
    they submitted. A note for the reviewer: never changes the response.

    ``keep_hours``: photos that follow a filed recap leave the hours the
    ambassador reported since then as they are."""
    try:
        before = getattr(recap, "submit_checks", None)
        kept = (
            before.get("clockAtSubmit") if keep_hours and isinstance(before, dict) else None
        )
        payload = record_submit_checks(
            recap,
            template_fields=_template_fields_for_check(event),
            field_values=field_values,
            total_engagements=total_engagements,
            photo_count=len(files) if isinstance(files, list) else 0,
            event=event,
            ambassador=ambassador,
            receipt_spend=_receipt_spend(data),
            confirmed_codes=data.get("checkConfirmed"),
            shown_codes=data.get("checkShown"),
        )
        from recaps.models import CustomRecap

        if (
            not recap_only
            and isinstance(recap, CustomRecap)
            and getattr(recap, "pk", None)
            and isinstance(payload, dict)
            and payload
        ):
            r_start = " ".join(
                str(
                    data.get("reportedStartTime")
                    or data.get("reported_start_time")
                    or ""
                ).split()
            )[:64]
            r_end = " ".join(
                str(
                    data.get("reportedEndTime")
                    or data.get("reported_end_time")
                    or ""
                ).split()
            )[:64]
            r_note = " ".join(
                str(
                    data.get("reportedHoursNote")
                    or data.get("reported_hours_note")
                    or ""
                ).split()
            )[:300]
            clock = checkin_web.clock_state(
                ambassador_id=ambassador.id, event_id=event.id
            )
            if kept or clock.get("state") == "not_started" or r_start or r_end or r_note:
                merged = {
                    **payload,
                    "clockAtSubmit": kept or {
                        "state": clock.get("state") or "not_started",
                        "reportedStart": r_start,
                        "reportedEnd": r_end,
                        "note": r_note,
                    },
                }
                CustomRecap.objects.filter(pk=recap.pk).update(submit_checks=merged)
                recap.submit_checks = merged
    except Exception:  # noqa: BLE001
        logger.exception("checkin submit checks failed")


# --------------------------------------------------------------------------
# POST report-hours  (self-reported hours when a shift had no clock punch)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_report_hours(request: HttpRequest, code: str) -> HttpResponse:
    """Allow an identified BA to report their actual shift hours (start/end/note)
    after submitting a recap without a clock punch, storing ``clockAtSubmit`` on
    their latest CustomRecap and logging a non-issue field event for ops."""
    from recaps.models import CheckinFieldIssue, CustomRecap

    if _over_limit("report-hours-ip", _client_ip(request), limit=30, window=600):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("report-hours-session", who, limit=12, window=3600):
        return _rate_limited()

    start, end, note = _clean_reported_hours(data)
    if not start and not end and not note:
        return _err(
            "Enter your start and end time (or a short note about your hours).",
            status=400,
            code="hours_required",
        )

    clock = checkin_web.clock_state(ambassador_id=ambassador.id, event_id=event.id)
    clock_at_submit = {
        "state": clock.get("state") or "not_started",
        "reportedStart": start,
        "reportedEnd": end,
        "note": note,
    }

    recap = (
        CustomRecap.objects.filter(event_id=event.id, ambassador_id=ambassador.id)
        .order_by("-id")
        .first()
    )
    if recap is not None:
        existing = (
            dict(recap.submit_checks)
            if isinstance(recap.submit_checks, dict)
            else {}
        )
        existing["clockAtSubmit"] = clock_at_submit
        CustomRecap.objects.filter(pk=recap.pk).update(submit_checks=existing)

    detail_parts = []
    if start or end:
        detail_parts.append(f"{start or '?'} - {end or '?'}")
    if note:
        detail_parts.append(note)
    detail = " | ".join(detail_parts)[:200]
    try:
        CheckinFieldIssue.objects.create(
            kind="hours_reported",
            detail=detail,
            code=str(code)[:64],
            tenant_id=getattr(event, "tenant_id", None),
            event_id=event.id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin report-hours field issue log failed event=%s", event.id)

    return JsonResponse(
        {
            "ok": True,
            "reportedStart": start,
            "reportedEnd": end,
            "note": note,
        }
    )


# --------------------------------------------------------------------------
# POST recap draft  (autosave — not a submit)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_recap_draft(request: HttpRequest, code: str) -> HttpResponse:
    """Store unsubmitted answers for this shift.

    Never files the recap, never sets approved, never sends mail. A missing
    recap row is fine: the draft lives on its own table. When an empty
    clock-out stub exists it is linked and left unfiled.
    """
    if _over_limit("recap-draft-ip", _client_ip(request), limit=300, window=600):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    draft = data.get("draft")
    if not isinstance(draft, dict):
        return _err("Malformed draft.")
    if data.get("templateId") not in (None, ""):
        stale = _stale_template_error(
            data, checkin_web.resolve_template_for_event(event)
        )
        if stale is not None:
            return stale
    scope = data.get("scope") or "shift"
    if not isinstance(scope, str):
        scope = "shift"
    try:
        from ambassadors.walkup_draft import save_walkup_recap_draft

        result = save_walkup_recap_draft(
            event=event,
            ambassador=ambassador,
            scope=scope,
            draft=draft,
        )
    except ValueError:
        return _err("That draft is too large to save.", status=413, code="too_large")
    except Exception:  # noqa: BLE001
        logger.exception("checkin recap draft failed code=%s", code)
        return _err("Couldn't save your draft. Try again.", status=500, code="server")
    return JsonResponse(result)


# --------------------------------------------------------------------------
# POST change-program  ("Wrong program? Change it")
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_change_program(request: HttpRequest, code: str) -> HttpResponse:
    """Switch this BA's own walk-in event to another program on the link.

    Body: ``{session, eventTypeId, storeName?, draft?}``. Allowed only on an
    event this BA's check-in opened that nobody else is on, before their
    recap is filed (see ``ambassadors.program_change``). The clock-in,
    booking and GPS stay where they are. Returns the refreshed check-in
    context, with ``session.recapDraft`` re-keyed for the new form, plus
    ``programChange`` (what carried over)."""
    if _over_limit("program-change-ip", _client_ip(request), limit=30, window=600):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    kind, target = checkin_web.resolve_checkin_target(code)
    if kind == "tenant" and checkin_web.is_third_party_code(code, target):
        return _err(
            "This link files recaps for one program only.",
            status=409,
            code="no_programs",
        )
    if _over_limit("program-change-shift", f"{event.id}:{ambassador.id}", limit=8, window=3600):
        return _rate_limited()

    from ambassadors.program_change import ProgramChangeRefused, change_checkin_program

    draft = data.get("draft")
    try:
        result = change_checkin_program(
            event=event,
            ambassador=ambassador,
            event_type_id=data.get("eventTypeId") or data.get("event_type_id"),
            store_name=_str_field(data, "storeName"),
            client_draft=draft if isinstance(draft, dict) else None,
        )
    except ProgramChangeRefused as exc:
        return _err(str(exc), status=exc.status, code=exc.code)
    except Exception:  # noqa: BLE001
        logger.exception("checkin program change failed code=%s", code)
        return _err("Couldn't change your program. Try again.", status=500, code="server")

    event = result["event"]
    payload = _public_context(event, ambassador)
    if kind == "tenant":
        payload["mode"] = "tenant"
        payload["unfiledShifts"] = checkin_web.unfiled_shifts_for(
            ambassador=ambassador, tenant=target
        )
        _stamp_recap_only(payload, code, target)
    change = result["change"]
    summary = result["summary"]
    payload["programChange"] = {
        "from": change.from_name,
        "to": change.to_name,
        "carried": summary["carried"],
        "dropped": summary["dropped"],
        "photos": summary["photos"],
        "photosMoved": summary["photosMoved"],
    }
    return JsonResponse(payload)


# --------------------------------------------------------------------------
# POST store-lookup / change-store  ("Wrong store? Fix it")
# --------------------------------------------------------------------------
def _gps_from(data: dict):
    from ambassadors.store_change import parse_point

    return parse_point(data.get("latitude"), data.get("longitude"))


def _store_change_gate(request: HttpRequest, code: str, data: dict, scope: str):
    """``((event, ambassador), None)`` or ``(None, error)`` for the two
    store-fix calls: a valid session on a link with a time clock."""
    if _over_limit(f"{scope}-ip", _client_ip(request), limit=60, window=600):
        return None, _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return None, blocked
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return None, err
    return loaded, None


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_store_lookup(request: HttpRequest, code: str) -> HttpResponse:
    """Where the BA is, before they confirm a store fix. Writes nothing.

    Body: ``{session, latitude?, longitude?, address?, includeStores?}``.
    With no ``address`` the GPS fix is reverse-geocoded; with one, the
    address is geocoded and measured against the fix. Returns the address,
    ``distanceKm`` / ``far`` against ``maxDistanceKm``, the store Spark
    already knows there (``store``), and with ``includeStores`` the brand's
    known stores for the search box."""
    data = _body(request)
    loaded, err = _store_change_gate(request, code, data, "store-lookup")
    if err is not None:
        return err
    event, ambassador = loaded
    if _over_limit("store-lookup-shift", f"{event.id}:{ambassador.id}", limit=40, window=3600):
        return _rate_limited()

    from ambassadors.store_change import lookup_place, store_change_state

    state = store_change_state(event=event, ambassador=ambassador)
    if not state["allowed"]:
        return _err(state["message"], status=409, code=state["code"])
    try:
        result = lookup_place(
            event=event, gps=_gps_from(data), address=_str_field(data, "address")
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin store lookup failed code=%s", code)
        result = {"address": "", "store": None}
    if data.get("includeStores") and not state["addressOnly"]:
        result["stores"] = checkin_web.recent_checkin_locations(event.tenant)
    result["storeChange"] = state
    return JsonResponse(result)


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_change_store(request: HttpRequest, code: str) -> HttpResponse:
    """Move this BA's own walk-in shift to the store they're really at.

    Body: ``{session, address, storeName?, storeNumber?, latitude?,
    longitude?, accuracy?, placeLatitude?, placeLongitude?, state?,
    addressSource?, confirmFar?, requestKey?}``. Same ownership rules as
    change-program (see ``ambassadors.store_change``). Refused with 409
    ``far_from_gps`` (and ``distanceKm``) when the address is more than
    ``CHECKIN_STORE_FIX_MAX_KM`` from the phone until the BA sends
    ``confirmFar``. Returns the refreshed check-in context plus
    ``storeChange``."""
    data = _body(request)
    loaded, err = _store_change_gate(request, code, data, "store-change")
    if err is not None:
        return err
    event, ambassador = loaded
    if _over_limit("store-change-shift", f"{event.id}:{ambassador.id}", limit=10, window=3600):
        return _rate_limited()

    from ambassadors.store_change import (
        StoreChangeRefused,
        change_checkin_store,
        parse_point,
        store_change_payload,
    )

    confirm = data.get("confirmFar")
    try:
        result = change_checkin_store(
            event=event,
            ambassador=ambassador,
            address=_str_field(data, "address"),
            store_name=_str_field(data, "storeName"),
            store_number=_str_field(data, "storeNumber"),
            gps=_gps_from(data),
            gps_accuracy_m=data.get("accuracy"),
            place=parse_point(data.get("placeLatitude"), data.get("placeLongitude")),
            geocoded_state=_str_field(data, "state"),
            address_source=_str_field(data, "addressSource"),
            confirm_far=confirm is True or (isinstance(confirm, str) and confirm.lower() == "true"),
            request_key=_str_field(data, "requestKey"),
        )
    except StoreChangeRefused as exc:
        res = _err(str(exc), status=exc.status, code=exc.code)
        if exc.extra:
            body = json.loads(res.content)
            body.update(exc.extra)
            return JsonResponse(body, status=exc.status)
        return res
    except Exception:  # noqa: BLE001
        logger.exception("checkin store change failed code=%s", code)
        return _err("Couldn't move your shift. Try again.", status=500, code="server")

    event = result["event"]
    kind, target = checkin_web.resolve_checkin_target(code)
    payload = _public_context(event, ambassador)
    if kind == "tenant":
        payload["mode"] = "tenant"
        payload["unfiledShifts"] = checkin_web.unfiled_shifts_for(
            ambassador=ambassador, tenant=target
        )
        _stamp_recap_only(payload, code, target)
    payload["storeChange"] = {
        **store_change_payload(result["change"]),
        "repeated": bool(result["repeated"]),
    }
    return JsonResponse(payload)


# --------------------------------------------------------------------------
# POST where  (reverse-geocode the BA's phone GPS -> a street address)
# --------------------------------------------------------------------------
#
# Used by the standing tenant link's "Use my current location" button, which
# fires BEFORE identify — there is no session yet, so this cannot require one.
# That is safe because it reveals nothing: the caller supplies the coordinates
# and gets back the address of the coordinates they already had. It is still
# rate-limited per IP so it can't be used as a free bulk geocoder.
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_where(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("where-ip", _client_ip(request), limit=30, window=300):
        return _rate_limited()
    # Still require the code to name a real link, so this isn't an open
    # endpoint hanging off the API for anyone who finds the path.
    kind, _target = checkin_web.resolve_checkin_target(code)
    if kind is None:
        return _err(
            "This check-in link isn't active. Ask your lead for a current one.",
            status=404,
            code="not_found",
        )

    data = _body(request)
    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is None or lng is None:
        return _err("We didn't get a location from your phone.")

    point = _gps_from(data)

    from utils.geocoding import photon_reverse

    try:
        hit = photon_reverse(lat, lng)
    except Exception:  # noqa: BLE001 — belt and braces; photon_reverse
        logger.exception("reverse geocode did not finish")
        hit = None

    if (
        kind == "tenant"
        and point is not None
        and not checkin_web.is_timesheet_only(_target)
        and not checkin_web.is_unbranded_photos_only_checkin(_target)
    ):
        try:
            from ambassadors.store_change import known_store_near

            near = known_store_near(
                _target,
                point=point,
                address=(hit or {}).get("address") or "",
            )
        except Exception:  # noqa: BLE001 — never block GPS lookup
            logger.exception("checkin where nearby store lookup failed code=%s", code)
            near = None
        if near:
            hit = dict(
                hit
                or {
                    "address": "",
                    "city": "",
                    "state": "",
                    "postcode": "",
                }
            )
            near_addr = (near.get("address") or "").strip()
            if near.get("distanceM") is not None and near_addr:
                cur_addr = (hit.get("address") or "").strip()
                if not cur_addr or (
                    not checkin_web._house_number(cur_addr)
                    and checkin_web._house_number(near_addr)
                ):
                    hit["address"] = near_addr
            near_name = (near.get("name") or "").strip()
            if near_name:
                hit["storeName"] = near_name

    if not hit or not (hit.get("address") or "").strip():
        # Not an error the BA should be blocked by — they can type it.
        return JsonResponse({"address": None, "message": "Couldn't name that spot."})
    return JsonResponse(hit)


# --------------------------------------------------------------------------
# POST ping  (periodic location while the BA is on the clock)
# --------------------------------------------------------------------------
#
# The page posts here on a timer while it is OPEN and the BA is clocked in.
# IMPORTANT and deliberately limited: a mobile browser suspends timers when
# the tab is backgrounded or the screen locks, so this yields an on-site trail
# while the BA is actually looking at the page, NOT continuous background
# tracking. Only the native app can do the latter (see spark-mobile's
# locationTracker). Do not describe this to clients as full-shift tracking.
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_ping(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("ping-ip", _client_ip(request), limit=240, window=3600):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is None or lng is None:
        return _err("No location supplied.")
    try:
        coordinates = [float(lat), float(lng)]
    except (TypeError, ValueError):
        return _err("No location supplied.")

    # Only record while genuinely on the clock. Otherwise a page left open in
    # a pocket after clock-out would keep reporting the BA's whereabouts,
    # which is both useless to ops and not something we should collect.
    state = checkin_web.clock_state(ambassador_id=ambassador.id, event_id=event.id)
    if state.get("state") != "clocked_in":
        return JsonResponse({"recorded": False, "reason": "not_clocked_in"})

    ping = checkin_web.record_location_ping(
        ambassador=ambassador,
        event=event,
        coordinates=coordinates,
        source="foreground",
    )
    return JsonResponse({"recorded": bool(ping)})


def _mileage_coords(data) -> list | None:
    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is None or lng is None:
        return None
    try:
        return [float(lat), float(lng)]
    except (TypeError, ValueError):
        return None


# ── Web mileage: start / stop an odometer leg ───────────────────────────────
#
# ONE fix at start, ONE at stop, routed over real roads by OSRM. Deliberately
# NOT a breadcrumb loop: mobile Safari suspends JS and geolocation while the
# screen is off, which is most of a drive, so a browser trail would be full of
# holes and would UNDER-report mileage while looking precise. See
# ambassadors/checkin_web's mileage section. The app remains the only thing
# that records a true GPS trail.
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_mileage_start(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("mileage-ip", _client_ip(request), limit=60, window=3600):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    state, message = checkin_web.start_mileage_leg(
        ambassador=ambassador, event=event, coordinates=_mileage_coords(data)
    )
    if state is None:
        return _err(message or "Couldn't start the drive.")
    return JsonResponse({"mileage": state})


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_mileage_stop(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("mileage-ip", _client_ip(request), limit=60, window=3600):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    state, message = checkin_web.stop_mileage_leg(
        ambassador=ambassador, event=event, coordinates=_mileage_coords(data)
    )
    if state is None:
        return _err(message or "Couldn't stop the drive.")
    # `message` here is a WARNING on an otherwise-successful stop (the leg
    # closed but OSRM couldn't produce a distance) — 200, with the note.
    payload: dict = {"mileage": state}
    if message:
        payload["warning"] = message
    return JsonResponse(payload)


# ── Sampling stops — where a roaming BA actually worked ─────────────────────
#
# A market-mode event says "Austin today". This is the finer grain: an
# explicit, timestamped "I sampled here", tapped in the moment rather than
# recalled into the recap at the end. Each stop also mirrors to LocationPing,
# so it lands on the admin map and the per-event trail with no new admin UI.
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_sampling_stop(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("stop-ip", _client_ip(request), limit=120, window=3600):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    coordinates = None
    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is not None and lng is not None:
        try:
            coordinates = [float(lat), float(lng)]
        except (TypeError, ValueError):
            coordinates = None

    stop, message = checkin_web.log_sampling_stop(
        ambassador=ambassador,
        event=event,
        coordinates=coordinates,
        name=str(data.get("name") or ""),
    )
    if stop is None:
        return _err(message or "Couldn't log that stop.")
    return JsonResponse(
        {"stop": stop, "stops": checkin_web.sampling_stops(ambassador=ambassador, event=event)}
    )


# ── Feel Free payable mileage (storage → sampling stops) ────────────────────
#
# Distinct from the GPS odometer (mileage/start|stop). The BA answers whether
# they started at the market storage unit, enters ordered Places stops, and we
# compute driving miles. Those miles are written into the recap Mileage field
# on submit — the BA never re-types them.
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_payable_mileage(request: HttpRequest, code: str) -> HttpResponse:
    if _over_limit("paymile-ip", _client_ip(request), limit=60, window=3600):
        return _rate_limited()
    blocked = _reject_clock_on_recap_link(code)
    if blocked is not None:
        return blocked
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded

    no_mileage_raw = data.get("noMileage")
    if no_mileage_raw is None:
        no_mileage_raw = data.get("no_mileage")
    no_mileage = bool(no_mileage_raw) if not isinstance(
        no_mileage_raw, str
    ) else no_mileage_raw.strip().lower() in ("1", "true", "yes", "y")

    force_new_raw = data.get("forceNew")
    if force_new_raw is None:
        force_new_raw = data.get("force_new")
    force_new = bool(force_new_raw) if not isinstance(
        force_new_raw, str
    ) else force_new_raw.strip().lower() in ("1", "true", "yes", "y")

    started_raw = data.get("startedFromStorage")
    if started_raw is None:
        started_raw = data.get("started_from_storage")
    if started_raw is None and not no_mileage:
        return _err("Tell us whether you started at the storage unit (yes or no).")
    started = False
    if started_raw is not None:
        started = (
            bool(started_raw)
            if not isinstance(started_raw, str)
            else started_raw.strip().lower() in ("1", "true", "yes", "y")
        )

    stops = data.get("stops") or []
    if not isinstance(stops, list):
        return _err("Stops must be a list of places.")

    shift_label = data.get("shiftLabel") or data.get("shift_label") or ""
    if not isinstance(shift_label, str):
        shift_label = ""
    storage_market = data.get("storageMarket") or data.get("storage_market") or ""

    from ambassadors.payable_mileage import (
        payable_mileage_state,
        save_payable_mileage_claim,
    )

    try:
        payload, message = save_payable_mileage_claim(
            ambassador=ambassador,
            event=event,
            started_from_storage=started,
            stops=stops,
            shift_label=shift_label.strip(),
            storage_market=str(storage_market or "").strip() or None,
            force_new=force_new,
            no_mileage=no_mileage,
        )
    except Exception:  # noqa: BLE001 — never 500 the BA mid-shift
        logger.exception("payable-mileage save failed code=%s", code)
        return _err("Couldn't calculate mileage right now. Try again in a moment.")
    if payload is None:
        return _err(message or "Couldn't save mileage.")
    return JsonResponse(
        {
            "payableMileage": payable_mileage_state(
                ambassador=ambassador,
                event=event,
                shift_label=(payload.get("shiftLabel") or shift_label).strip(),
            ),
            "claim": payload,
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_client_event(request: HttpRequest, code: str) -> HttpResponse:
    """A phone reporting that something failed on the check-in page.

    Fire-and-forget from the browser: always answers 204 so a reporting
    failure can never become a second problem for the ambassador. Unknown
    kinds and unknown links are dropped. Stores no personal data.
    """
    ok = HttpResponse(status=204)
    if _over_limit("client-event-ip", _client_ip(request), limit=120, window=300):
        return ok
    try:
        from recaps.models import CheckinFieldIssue

        data = _body(request)
        kind = str(data.get("kind") or "").strip()
        if kind not in CheckinFieldIssue.KINDS:
            return ok
        target_kind, target = checkin_web.resolve_checkin_target(code)
        if target_kind is None:
            return ok
        tenant_id = None
        event_id = None
        token = str(data.get("session") or "")
        if token:
            loaded, err = _load_session(code, token)
            if err is None and loaded:
                event = loaded[0]
                event_id = event.id
                tenant_id = event.tenant_id
        if tenant_id is None:
            tenant_id = getattr(target, "tenant_id", None) or (
                target.id if target_kind == "tenant" else None
            )
        detail = " ".join(str(data.get("detail") or "").split())[:200]
        CheckinFieldIssue.objects.create(
            kind=kind,
            detail=detail,
            code=str(code)[:64],
            tenant_id=tenant_id,
            event_id=event_id,
        )
        # A recorded button press is routine; only real failures warn.
        log = (
            logger.info
            if kind in CheckinFieldIssue.NON_ISSUE_KINDS
            else logger.warning
        )
        log(
            "checkin field issue kind=%s code=%s tenant=%s event=%s detail=%s",
            kind,
            code,
            tenant_id,
            event_id,
            detail,
        )
    except Exception:  # noqa: BLE001 - reporting must never fail loudly
        logger.exception("checkin client-event failed")
    return ok


# --------------------------------------------------------------------------
# POST shift-status  (in-shift "Running late / Need backup" -> rescue cascade)
# --------------------------------------------------------------------------
SHIFT_STATUS_ALLOWED = {"running_late", "need_backup", "cant_make_it"}


@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_shift_status(request: HttpRequest, code: str) -> HttpResponse:
    """Allow a web check-in BA to report running late or request backup mid-shift.

    Always alerts Ignite ops via email + in-app Notification, and wires
    ``need_backup`` / ``cant_make_it`` (or ``requestBackup=True``) directly into
    ``staffing.cascade.trigger_noshow_cascade_for_event`` so nearby backup BAs
    receive 1-tap rescue claim links immediately (ZERO DB migrations).
    """
    from ambassadors.models import AmbassadorEvent, PushNotification
    from django.contrib.auth import get_user_model
    from staffing.cascade import _send_email_fail_open, trigger_noshow_cascade_for_event

    ip = _client_ip(request)
    if _over_limit("shift-status-ip", ip, limit=20, window=300):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("shift-status-session", who, limit=6, window=3600):
        return _rate_limited()

    status = str(data.get("status") or "").strip().lower()
    if status not in SHIFT_STATUS_ALLOWED:
        return _err(
            "Choose running_late, need_backup, or cant_make_it.",
            code="invalid_status",
        )
    eta_raw = data.get("etaMinutes")
    eta_minutes: int | None = None
    if eta_raw not in (None, ""):
        try:
            eta_minutes = max(5, min(180, int(eta_raw)))
        except (TypeError, ValueError):
            eta_minutes = None
    note = " ".join(str(data.get("note") or "").split())[:400]
    request_backup = bool(data.get("requestBackup")) or status in {
        "need_backup",
        "cant_make_it",
    }

    ba_user = getattr(ambassador, "user", None)
    ba_name = (
        f"{getattr(ba_user, 'first_name', '')} {getattr(ba_user, 'last_name', '')}".strip()
        or getattr(ba_user, "email", None)
        or f"Ambassador #{ambassador.id}"
    )
    venue = (getattr(event, "name", None) or "Shift").strip()
    ae = AmbassadorEvent.objects.filter(event=event, ambassador=ambassador).first()

    headline = (
        f"{ba_name} requested backup for {venue}"
        if status in {"need_backup", "cant_make_it"}
        else f"{ba_name} is running late for {venue}"
        + (f" (~{eta_minutes} min)" if eta_minutes else "")
    )
    detail_parts = [headline]
    if note:
        detail_parts.append(f"Note: {note}")
    detail_body = "\n".join(detail_parts)

    # 1. Admin in-app notification rows (non-fatal)
    try:
        User = get_user_model()
        staff_ids = list(
            User.objects.filter(is_active=True, is_staff=True).values_list("id", flat=True)[:25]
        )
        notif_kind = (
            "cant_make_it"
            if status in {"need_backup", "cant_make_it"}
            else "running_late"
        )
        PushNotification.objects.bulk_create(
            [
                PushNotification(
                    user_id=uid,
                    title=headline[:180],
                    body=detail_body[:500],
                    kind=notif_kind,
                    data={
                        "screen": "tracker",
                        "eventUuid": str(getattr(event, "uuid", "")),
                        "kind": "shift_status",
                        "shiftStatus": status,
                    },
                )
                for uid in staff_ids
            ]
        )
    except Exception:  # noqa: BLE001
        logger.exception("shift-status admin notification failed event=%s", event.id)

    # 2. Ops email alert (fail-open)
    ops_emails = list(getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", None) or [])
    now_iso = dj_tz.now().isoformat()
    for email_addr in ops_emails[:5]:
        _send_email_fail_open(
            to_email=email_addr,
            subject=f"[Spark Ops] {headline}",
            body=detail_body,
            role="ops_shift_status",
            now_iso=now_iso,
            dry_run=False,
        )

    # 3. Trigger No-Show Rescue Cascade when backup is needed
    cascade_dispatched = False
    backups_alerted = 0
    if request_backup:
        try:
            alert, created, _msg = trigger_noshow_cascade_for_event(
                event=event,
                trigger_reason="manual",
                ambassador_event=ae,
                notes=detail_body[:500],
                force=False,
            )
            if alert is not None:
                cascade_dispatched = True
                backups_alerted = len(getattr(alert, "notified_backup_bas", None) or [])
        except Exception:  # noqa: BLE001
            logger.exception("shift-status rescue cascade failed event=%s", event.id)

    return JsonResponse(
        {
            "ok": True,
            "status": status,
            "cascadeDispatched": cascade_dispatched,
            "backupsAlerted": backups_alerted,
            "message": (
                "Ignite ops has been notified and backup rescue alerts are going out."
                if cascade_dispatched
                else "Ignite ops has been notified right away."
            ),
        }
    )


# --------------------------------------------------------------------------
# POST realtime-token  (OpenAI Realtime WebRTC hands-free spoken debrief)
# --------------------------------------------------------------------------
@csrf_exempt
@require_http_methods(["POST"])
@_offthread_view
def public_checkin_realtime_token(request: HttpRequest, code: str) -> HttpResponse:
    """Mint an ephemeral OpenAI Realtime WebRTC client secret for a hands-free
    post-shift spoken recap debrief. Auth via check-in session token."""
    from utils.ai_telemetry import ai_telemetry_context
    from utils.ai_text import AiUnavailable, create_realtime_client_secret

    ip = _client_ip(request)
    if _over_limit("realtime-ip", ip, limit=12, window=600):
        return _rate_limited()
    data = _body(request)
    loaded, err = _load_session(code, data.get("session") or "")
    if err is not None:
        return err
    event, ambassador = loaded
    who = f"{event.id}:{getattr(ambassador, 'id', '')}"
    if _over_limit("realtime-session", who, limit=6, window=600):
        return _rate_limited()

    lang = str(data.get("lang") or "en").strip().lower()[:2]
    if lang not in {"en", "es"}:
        lang = "en"

    tenant = getattr(event, "tenant", None)
    brand_name = (getattr(tenant, "name", None) or "the brand").strip()
    store_name = (getattr(event, "name", None) or "this store").strip()
    fields, products = _voice_template(event)
    field_labels: list[str] = []
    for f in fields:
        lbl = str(f.get("label") or f.get("name") or "").strip()
        if lbl and lbl not in field_labels:
            field_labels.append(lbl)
            if len(field_labels) >= 18:
                break

    product_names: list[str] = []
    for p in products:
        pname = str(p.get("name") or p.get("label") or "").strip()
        if pname and pname not in product_names:
            product_names.append(pname)
            if len(product_names) >= 12:
                break

    lang_line = (
        "Respond naturally and concisely in Spanish (Español). Keep every turn under 2 short sentences."
        if lang == "es"
        else "Respond naturally and concisely in English. Keep every turn under 2 short sentences."
    )
    products_line = (
        "Featured products for this event: " + ", ".join(product_names) + ". "
        if product_names
        else ""
    )
    fields_line = (
        "Ask about these recap fields one quick group at a time: " + ", ".join(field_labels[:12]) + "."
        if field_labels
        else "Ask for total samples given, shopper engagements, units sold, top shopper feedback, and any shelf or stock notes."
    )
    instructions = (
        f"You are Spark, a friendly, concise field debrief assistant helping a Brand Ambassador wrap up their shift "
        f"for {brand_name} at {store_name}. {lang_line} "
        f"{products_line}"
        f"{fields_line} "
        "Wait for the BA to answer, confirm numbers clearly out loud, and do NOT invent any figures. "
        "Never ask for or mention store manager contact info or demo kit tracking. "
        "Once you have the key numbers and shopper feedback, summarize them briefly and tell the BA to tap Apply to Form."
    )

    voice = "coral" if lang == "en" else "sage"
    try:
        with ai_telemetry_context(
            feature="checkin_realtime_debrief",
            tenant_id=getattr(tenant, "id", None),
            tenant_name=brand_name,
        ):
            token_info = create_realtime_client_secret(
                instructions=instructions,
                voice=voice,
                language=lang,
            )
    except AiUnavailable as exc:
        # The page shows this message, so the technical reason stays in the log.
        logger.warning("checkin realtime-token unavailable kind=%s: %s", exc.kind, exc)
        return JsonResponse(
            {"available": False, "message": "Live voice debrief is unavailable right now."},
            status=503,
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin realtime-token failed code=%s", code)
        return JsonResponse(
            {"available": False, "message": "Live voice debrief is unavailable right now."},
            status=503,
        )

    return JsonResponse(
        {
            "available": True,
            **token_info,
            "lang": lang,
            "brandName": brand_name,
            "storeName": store_name,
            "templateFields": field_labels[:12],
        }
    )


# --------------------------------------------------------------------------
# GET / POST prep-audio  (OpenAI TTS EN/ES spoken Store Prep Brief, GCS cached)
# --------------------------------------------------------------------------
_PREP_AUDIO_SCRUB_RE = re.compile(
    r"(?:store\s+manager|manager\s+(?:name|phone|contact)|demo\s+kit|"
    r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b|"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)


def _build_prep_audio_script(event, kit: dict, *, lang: str = "en") -> str:
    """Compose a concise ~45-second manager-free, demo-kit-free spoken store prep brief."""
    tenant = getattr(event, "tenant", None)
    brand = (getattr(tenant, "name", None) or "this brand").strip()
    store = (getattr(event, "name", None) or "your store").strip()
    parts: list[str] = []

    if lang == "es":
        parts.append(f"Resumen rápido de preparación para {brand} en {store}.")
    else:
        parts.append(f"Quick pre-shift prep brief for {brand} at {store}.")

    skus = [str(s).strip() for s in (kit.get("skus") or []) if str(s).strip()][:5]
    if skus:
        joined = ", ".join(skus)
        parts.append(
            f"Productos destacados hoy: {joined}."
            if lang == "es"
            else f"Featured SKUs for today: {joined}."
        )

    msrp = str(kit.get("targetMsrp") or "").strip()
    if msrp:
        parts.append(
            f"Precio de referencia sugerido: {msrp}."
            if lang == "es"
            else f"Target retail price is {msrp}."
        )

    talking = " ".join(str(kit.get("talkingPoints") or "").split())[:420]
    if talking and not _PREP_AUDIO_SCRUB_RE.search(talking):
        parts.append(
            f"Puntos clave de venta: {talking}"
            if lang == "es"
            else f"Key talking points: {talking}"
        )

    risk = kit.get("stockRisk") if isinstance(kit.get("stockRisk"), dict) else None
    if risk and risk.get("level") in ("high", "watch") and risk.get("reason"):
        reason = " ".join(str(risk.get("reason") or "").split())[:200]
        parts.append(
            f"Alerta de inventario: {reason}"
            if lang == "es"
            else f"Shelf watch: {reason}"
        )

    raw_notes = str(kit.get("logisticsNotes") or "")
    safe_lines = [
        line.strip()
        for line in raw_notes.splitlines()
        if line.strip() and not _PREP_AUDIO_SCRUB_RE.search(line)
    ]
    if safe_lines:
        notes_text = " ".join(safe_lines)[:260]
        parts.append(
            f"Notas de la tienda: {notes_text}"
            if lang == "es"
            else f"Store logistics: {notes_text}"
        )

    faqs = kit.get("shopperFaqs") if isinstance(kit.get("shopperFaqs"), list) else []
    if faqs and isinstance(faqs[0], dict):
        q = str(faqs[0].get("question") or "").strip()
        a = str(faqs[0].get("answer") or "").strip()
        if q and a:
            parts.append(
                f"Pregunta frecuente de clientes: {q} Respuesta: {a[:160]}"
                if lang == "es"
                else f"Top shopper question: {q} Answer: {a[:160]}"
            )

    parts.append(
        "¡Mucho éxito en tu turno!"
        if lang == "es"
        else "Have a great shift!"
    )
    return " ".join(parts)[:1800]


@csrf_exempt
@require_http_methods(["GET", "POST"])
@_offthread_view
def public_checkin_prep_audio(request: HttpRequest, code: str) -> HttpResponse:
    """Return a cached EN/ES MP3 spoken Store Prep Brief (OpenAI TTS)."""
    import hashlib
    from recaps.store_prep_kit import build_store_prep_kit
    from utils.ai_telemetry import ai_telemetry_context
    from utils.ai_text import AiUnavailable, generate_speech_audio
    from utils.gcs import blob_exists, generate_download_url, upload_bytes

    ip = _client_ip(request)
    if _over_limit("prep-audio-ip", ip, limit=25, window=600):
        return _rate_limited()

    data = _body(request) if request.method == "POST" else {}
    session = (
        data.get("session")
        or request.GET.get("session")
        or request.META.get("HTTP_X_CHECKIN_SESSION")
        or ""
    )
    loaded, err = _load_session(code, session)
    if err is not None:
        return err
    event, _ambassador = loaded

    lang = str(data.get("lang") or request.GET.get("lang") or "en").strip().lower()[:2]
    if lang not in {"en", "es"}:
        lang = "en"
    voice = "sage" if lang == "es" else "coral"

    kit = build_store_prep_kit(event)
    script = _build_prep_audio_script(event, kit, lang=lang)
    digest = hashlib.sha256(f"{lang}:{voice}:{script}".encode("utf-8")).hexdigest()[:24]
    tenant_id = getattr(event, "tenant_id", None) or 0
    blob_name = f"tts-cache/prep/{tenant_id}/{digest}.mp3"

    # 1. Check GCS cache first (zero OpenAI cost on repeat plays)
    try:
        if getattr(settings, "GS_BUCKET_NAME", "") and blob_exists(blob_name):
            url = generate_download_url(
                blob_name,
                expiration_minutes=120,
                response_type="audio/mpeg",
                response_disposition="inline",
            )
            return JsonResponse(
                {
                    "available": True,
                    "audioUrl": url,
                    "audioBase64": None,
                    "script": script,
                    "lang": lang,
                    "voice": voice,
                    "cached": True,
                }
            )
    except Exception:  # noqa: BLE001
        logger.debug("prep-audio GCS cache check skipped", exc_info=True)

    # 2. Generate MP3 via OpenAI TTS
    tts_instructions = (
        "Speak clearly, warmly, and energetically in natural Spanish like a field coach briefing an ambassador before a store demo."
        if lang == "es"
        else "Speak clearly, warmly, and energetically like a field coach giving a 45-second pre-shift store brief."
    )
    try:
        with ai_telemetry_context(
            feature="checkin_prep_audio_tts",
            tenant_id=tenant_id or None,
            tenant_name=getattr(getattr(event, "tenant", None), "name", "") or "",
        ):
            mp3_bytes = generate_speech_audio(
                script,
                voice=voice,
                instructions=tts_instructions,
            )
    except AiUnavailable as exc:
        logger.warning("checkin prep-audio unavailable kind=%s: %s", exc.kind, exc)
        return JsonResponse(
            {"available": False, "message": "Audio prep brief is unavailable right now."},
            status=503,
        )
    except Exception:  # noqa: BLE001
        logger.exception("checkin prep-audio failed code=%s", code)
        return JsonResponse(
            {"available": False, "message": "Audio prep brief is unavailable right now."},
            status=503,
        )

    # 3. Persist to GCS cache (fail-open to inline base64 data URI if GCS unavailable)
    try:
        if getattr(settings, "GS_BUCKET_NAME", ""):
            upload_bytes(blob_name, mp3_bytes, content_type="audio/mpeg")
            url = generate_download_url(
                blob_name,
                expiration_minutes=120,
                response_type="audio/mpeg",
                response_disposition="inline",
            )
            return JsonResponse(
                {
                    "available": True,
                    "audioUrl": url,
                    "audioBase64": None,
                    "script": script,
                    "lang": lang,
                    "voice": voice,
                    "cached": False,
                }
            )
    except Exception:  # noqa: BLE001
        logger.debug("prep-audio GCS cache write skipped", exc_info=True)

    b64 = base64.b64encode(mp3_bytes).decode("ascii")
    return JsonResponse(
        {
            "available": True,
            "audioUrl": None,
            "audioBase64": f"data:audio/mpeg;base64,{b64}",
            "script": script,
            "lang": lang,
            "voice": voice,
            "cached": False,
        }
    )
