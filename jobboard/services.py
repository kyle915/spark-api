"""Booking BAs onto job board gigs, and the admin side of it.

Booking runs per gig under a row lock on the Event, so two BAs racing for
the last shift can't both get it. Each booking writes the normal staffing
records (approved AmbassadorEvent, AmbassadorJob, EventConfirmation) so the
shift shows up on the tracker, reminders fire, and walk-up clock-in finds it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial

from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ambassadors.checkin_web import get_or_create_checkin_ambassador
from ambassadors.models import Ambassador, AmbassadorEvent, Attendance, OpenShift
from events.cancelled import active_event_q
from events.event_confirmations import training_url_for
from events.models import (
    Event,
    EventConfirmation,
    EventStatus,
    FieldMarketingEvent,
    RequestActivityLog,
    RequestStatus,
)
from events.plan_event_types import event_type_for_request
from events.signals import create_pending_jobs_for_request
from jobboard.config import JobBoardConfig
from jobboard.gigs import (
    WAITLIST_CATEGORY,
    Gig,
    date_label,
    list_gigs,
    time_label,
    waitlist_entries_for_events,
    waiting_reason,
)
from jobboard.mail import send_booking_emails, send_cancellation
from jobboard.models import JobBoard, JobBoardBooking, JobBoardGig
from jobboard.release import make_shift_release_token, shift_release_url_for
from jobs.models import AmbassadorJob, Job, JobTitle, Rate, RateType, Status

logger = logging.getLogger(__name__)

MAX_GIGS_PER_APPLY = 10
# Shifts without an end time block this long when checking for overlaps.
ASSUMED_SHIFT = timedelta(hours=4)


class ApplyError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Applicant:
    first_name: str
    last_name: str
    phone: str
    email: str
    note: str

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p)

    @property
    def phone_label(self) -> str:
        p = self.phone
        return f"({p[:3]}) {p[3:6]}-{p[6:]}"


def us_phone_digits(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01" or digits[3] in "01":
        return None
    return digits


def clean_applicant(data: dict) -> Applicant:
    name = " ".join(str(data.get("name") or "").split())[:120]
    if len(name) < 2:
        raise ApplyError("name_required", "Enter your full name.")
    phone = us_phone_digits(str(data.get("phone") or ""))
    if phone is None:
        raise ApplyError("phone_invalid", "Enter a 10-digit US cell number.")
    email = str(data.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ApplyError(
            "email_invalid",
            "Enter a valid email. Your booking details are sent there.",
        ) from None
    note = str(data.get("note") or "").strip()
    if len(note) > 500:
        raise ApplyError("note_too_long", "Keep the note under 500 characters.")
    first, _, last = name.partition(" ")
    return Applicant(first_name=first, last_name=last, phone=phone, email=email, note=note)


def _window(start: datetime, end: datetime | None) -> tuple[datetime, datetime]:
    return start, (end if end and end > start else start + ASSUMED_SHIFT)


def event_ics_download_url(event_or_id, *, request=None) -> str:
    """Build a signed public .ics download URL for one shift.

    Uses ``tenants.calendar.ical.build_event_ics_url`` (taking numeric ``event.id``)
    when available, falling back to ``make_event_ics_url`` / ``make_event_ics_token``
    or a local ``Signer(salt="spark.ical.event.v1")``.
    """
    from urllib.parse import quote

    raw_pk = getattr(event_or_id, "id", None)
    event_pk: int | None = None
    for candidate in (raw_pk, event_or_id):
        if candidate is None or isinstance(candidate, bool):
            continue
        try:
            parsed = int(candidate)
            if parsed > 0:
                event_pk = parsed
                break
        except (TypeError, ValueError):
            continue

    if event_pk is not None:
        try:
            from tenants.calendar.ical import build_event_ics_url

            return str(build_event_ics_url(event_pk, request=request))
        except Exception:  # noqa: BLE001
            pass
        try:
            from tenants.calendar.ical import make_event_ics_url

            return str(make_event_ics_url(event_pk))
        except Exception:  # noqa: BLE001
            pass
        try:
            from tenants.calendar.ical import make_event_ics_token

            token = str(make_event_ics_token(event_pk))
            return f"/api/public/calendar/event/{quote(token, safe=':.-_~')}.ics"
        except Exception:  # noqa: BLE001
            pass

    raw_id = str(
        event_pk
        if event_pk is not None
        else (getattr(event_or_id, "uuid", None) or event_or_id)
    )
    from django.core.signing import Signer

    token = Signer(salt="spark.ical.event.v1").sign(raw_id)
    return f"/api/public/calendar/event/{quote(token, safe=':.-_~')}.ics"


def _conflicting_booking(
    applicant: Applicant, gig: Gig
) -> JobBoardBooking | AmbassadorEvent | None:
    start, end = _window(gig.starts_at, gig.ends_at)
    others = (
        JobBoardBooking.objects.filter(active_event_q(), cancelled_at__isnull=True)
        .filter(Q(phone=applicant.phone) | Q(email__iexact=applicant.email))
        .exclude(event_id=gig.event.id)
        .select_related("event")
    )
    for other in others:
        o_start = other.event.start_time or other.event.date
        if o_start is None:
            continue
        o_start, o_end = _window(o_start, other.event.end_time)
        if o_start < end and start < o_end:
            return other

    # Cross-tenant check across ALL active AmbassadorEvent rows for any
    # Ambassador matching the applicant's normalized phone or email.
    amb_ids: set[int] = set()
    if applicant.email:
        amb_ids.update(
            int(aid)
            for aid in Ambassador.objects.filter(
                user__email__iexact=applicant.email
            ).values_list("id", flat=True)
        )
    if applicant.phone:
        last4 = applicant.phone[-4:]
        for aid, raw_phone in Ambassador.objects.filter(
            Q(phone=applicant.phone) | Q(phone__icontains=last4)
        ).values_list("id", "phone"):
            if us_phone_digits(raw_phone or "") == applicant.phone:
                amb_ids.add(int(aid))

    if amb_ids:
        from staffing.conflicts import find_ba_shift_conflicts

        conflicts = find_ba_shift_conflicts(
            list(amb_ids),
            start,
            end,
            exclude_event_id=int(gig.event.id),
        )
        for conflict in conflicts.values():
            if conflict.has_time_conflict and conflict.conflicting_event_id is not None:
                ae = (
                    AmbassadorEvent.objects.select_related("event")
                    .filter(
                        ambassador_id__in=list(amb_ids),
                        event_id=conflict.conflicting_event_id,
                        is_approved=True,
                    )
                    .first()
                )
                if ae is not None:
                    return ae
    return None


def _job_refs(tenant, actor) -> tuple[Status, Rate, JobTitle]:
    status = (
        Status.objects.filter(tenant=tenant, slug__in=("accepted", "approved"))
        .order_by("slug")
        .first()
        or Status.objects.filter(tenant=tenant, name__iexact="accepted").first()
        or Status.objects.create(
            tenant=tenant,
            name="Accepted",
            slug="accepted",
            created_by=actor,
            updated_by=actor,
        )
    )
    rate = Rate.objects.filter(tenant=tenant).order_by("id").first()
    if rate is None:
        rate_type = RateType.objects.filter(
            tenant=tenant, name__iexact="hourly"
        ).first() or RateType.objects.create(
            name="Hourly", tenant=tenant, created_by=actor, updated_by=actor
        )
        rate = Rate.objects.create(
            amount=0, tenant=tenant, rate_type=rate_type, created_by=actor, updated_by=actor
        )
    title = (
        JobTitle.objects.filter(tenant=tenant).order_by("id").first()
        or JobTitle.objects.create(
            name="Brand Ambassador", tenant=tenant, created_by=actor, updated_by=actor
        )
    )
    return status, rate, title


def _job_for(event: Event, tenant, actor) -> tuple[Job, Status, Rate]:
    status, rate, title = _job_refs(tenant, actor)
    job = Job.objects.filter(event=event, deleted_at__isnull=True).order_by("id").first()
    if job is None:
        job = Job.objects.create(
            event=event,
            tenant=tenant,
            name=event.name,
            address=(event.address or "")[:255],
            start_date=event.start_time or event.date,
            end_date=event.end_time,
            job_title=title,
            rate=rate,
            created_by=actor,
            updated_by=actor,
        )
    return job, status, job.rate or rate


def _booked_shift_payload(
    *,
    board: JobBoard,
    tenant,
    config: JobBoardConfig,
    gig: Gig,
    booking: JobBoardBooking,
) -> dict:
    start, end = _window(gig.starts_at, gig.ends_at)
    release_token = make_shift_release_token(
        booking=booking, confirmation=booking.confirmation
    )
    release_url = shift_release_url_for(
        booking=booking,
        confirmation=booking.confirmation,
        board_token=board.token,
    )
    from academy.readiness import cert_status_for_ba

    readiness = None
    try:
        readiness = cert_status_for_ba(
            tenant.id,
            ambassador=getattr(booking, "ambassador", None),
            email=getattr(booking, "email", "") or "",
            phone=getattr(booking, "phone", "") or "",
        )
    except Exception:  # noqa: BLE001
        readiness = None

    resolved_training_url = (
        (readiness or {}).get("trainingUrl")
        if (readiness and readiness.get("hasQuiz") and readiness.get("trainingUrl"))
        else training_url_for(tenant)
    )
    rate = gig.hourly_rate
    payout = gig.estimated_payout
    payload = {
        "title": f"{config.brand_label} · {gig.type_label} — {gig.venue}",
        "brandLabel": config.brand_label,
        "typeLabel": gig.type_label,
        "shiftKind": gig.shift_kind,
        "venue": gig.venue,
        "address": (gig.event.address or "").strip(),
        "startsAt": start.isoformat(),
        "endsAt": end.isoformat(),
        "timezone": gig.zone.key,
        "dateLabel": date_label(gig),
        "timeLabel": time_label(gig),
        "brief": gig.public_notes,
        "checkinCode": (getattr(tenant, "checkin_code", "") or "").strip(),
        "trainingUrl": resolved_training_url,
        "releaseToken": release_token,
        "releaseUrl": release_url,
        "icsDownloadUrl": event_ics_download_url(gig.event),
        "skus": list(gig.skus or []),
        "brandReadiness": readiness,
        "hourlyRate": float(rate) if rate is not None else None,
        "estimatedPayout": float(payout) if payout is not None else None,
    }
    try:
        from recaps.store_prep_kit import build_store_prep_kit, prep_kit_is_empty

        kit = build_store_prep_kit(gig.event)
        if not prep_kit_is_empty(kit):
            payload["storePrepKit"] = kit
            if not payload["skus"] and kit.get("skus"):
                payload["skus"] = list(kit["skus"])
    except Exception:  # noqa: BLE001 — booked card still works without prep kit
        pass
    return payload


def _book_one(
    board: JobBoard,
    tenant,
    config: JobBoardConfig,
    event_uuid: str,
    applicant: Applicant,
    ambassador,
    *,
    now,
) -> dict:
    result = {"id": event_uuid}
    with transaction.atomic():
        locked = (
            Event.objects.select_for_update()
            .filter(tenant=tenant, uuid=event_uuid)
            .values_list("id", flat=True)
            .first()
        )
        gigs = list_gigs(tenant, now=now, event_ids=[locked]) if locked else []
        if not gigs or not gigs[0].on_board:
            return {**result, "status": "unavailable", "message": "This gig is no longer open."}
        gig = gigs[0]
        result["label"] = f"{gig.venue} · {date_label(gig)}"

        live = JobBoardBooking.objects.filter(event=gig.event, cancelled_at__isnull=True)
        exact_own = live.filter(
            phone=applicant.phone, email__iexact=applicant.email
        ).select_related("confirmation").first()
        if (
            live.filter(Q(phone=applicant.phone) | Q(email__iexact=applicant.email)).exists()
            or AmbassadorEvent.objects.filter(
                event=gig.event, ambassador=ambassador, is_approved=True
            ).exists()
        ):
            payload = {**result, "status": "already", "message": "You're already booked on this gig."}
            if exact_own is not None:
                payload["shift"] = _booked_shift_payload(
                    board=board,
                    tenant=tenant,
                    config=config,
                    gig=gig,
                    booking=exact_own,
                )
            return payload
        if gig.spots_left <= 0:
            return {**result, "status": "full", "message": "All shifts were just taken."}

        # Optional per-brand readiness / credential gate before shift claim.
        from academy.models import TrainingHub
        from academy.readiness import cert_status_for_ba, credential_label

        readiness = cert_status_for_ba(
            tenant.id,
            ambassador=ambassador,
            email=applicant.email,
            phone=applicant.phone,
        )
        if readiness.get("enforcementMode") == TrainingHub.ENFORCEMENT_REQUIRED_CLAIM:
            if readiness.get("hasQuiz") and not readiness.get("certified"):
                return {
                    **result,
                    "status": "training_required",
                    "message": (
                        "Complete the quick brand readiness check before claiming this shift."
                    ),
                    "trainingUrl": readiness.get("trainingUrl") or training_url_for(tenant),
                }
            missing_creds = readiness.get("missingCredentials") or []
            if missing_creds:
                labels = [credential_label(c) for c in missing_creds]
                return {
                    **result,
                    "status": "credential_required",
                    "message": (
                        f"Upload your {', '.join(labels)} in the Brand Hub before claiming this shift."
                    ),
                    "trainingUrl": readiness.get("trainingUrl") or training_url_for(tenant),
                    "missingCredentials": missing_creds,
                }

        clash = _conflicting_booking(applicant, gig)
        if clash is not None:
            return {
                **result,
                "status": "conflict",
                "message": f"Overlaps your booking at {clash.event.name}.",
            }

        actor = ambassador.user
        ae, _ = AmbassadorEvent.objects.get_or_create(
            ambassador=ambassador,
            event=gig.event,
            defaults={
                "tenant": tenant,
                "is_approved": True,
                "source": AmbassadorEvent.SOURCE_CLAIM,
                "created_by": actor,
                "updated_by": actor,
            },
        )
        if not ae.is_approved:
            ae.is_approved = True
            ae.updated_by = actor
            ae.save(update_fields=["is_approved", "updated_by", "updated_at"])

        # Consume one unclaimed OpenShift vacancy for this event (if any) under the
        # Event select_for_update lock so the mobile Open Shifts board cannot fill
        # the same reopened slot a second time.
        open_slot = (
            OpenShift.objects.select_for_update()
            .filter(event=gig.event, claimed_at__isnull=True)
            .order_by("id")
            .first()
        )
        if open_slot is not None:
            open_slot.claimed_by = actor
            open_slot.claimed_at = now
            open_slot.save(update_fields=["claimed_by", "claimed_at"])

        job, status, rate = _job_for(gig.event, tenant, gig.event.created_by)
        aj = (
            AmbassadorJob.objects.filter(ambassador=ambassador, job=job).first()
            or AmbassadorJob.objects.create(
                tenant=tenant,
                ambassador=ambassador,
                job=job,
                status=status,
                rate=rate,
                created_by=actor,
                updated_by=actor,
            )
        )
        confirmation = EventConfirmation.objects.create(
            tenant=tenant,
            event=gig.event,
            ambassador_event=ae,
            ba_name=applicant.full_name,
            ba_email=applicant.email,
            store_name=gig.venue,
            address=(gig.event.address or "").strip(),
            event_type_label=gig.type_label,
            starts_at=gig.starts_at,
            ends_at=gig.ends_at,
            timezone_name=gig.zone.key,
            timezone=gig.event.timezone,
            products=gig.skus,
            send_reminders=True,
        )
        booking = JobBoardBooking.objects.create(
            tenant=tenant,
            event=gig.event,
            ambassador=ambassador,
            ambassador_event=ae,
            ambassador_job=aj,
            confirmation=confirmation,
            name=applicant.full_name,
            phone=applicant.phone,
            email=applicant.email,
            note=applicant.note,
        )
        transaction.on_commit(partial(send_booking_emails, booking.id))
        return {
            **result,
            "status": "booked",
            "message": "You're booked.",
            "shift": _booked_shift_payload(
                board=board,
                tenant=tenant,
                config=config,
                gig=gig,
                booking=booking,
            ),
        }


def _attribute_referral_safe(referral_code: str | None, user) -> bool:
    """Fail-open referral attribution when a BA books or waitlists via `?ref=CODE`."""
    code = (referral_code or "").strip()
    if not code or user is None:
        return False
    try:
        from ambassadors.referrals import attribute_signup

        return bool(attribute_signup(code, user))
    except Exception:  # noqa: BLE001 — never break gig booking or waitlist
        logger.warning("job board referral attribution failed", exc_info=True)
        return False


def apply_to_gigs(
    board: JobBoard,
    config: JobBoardConfig,
    applicant: Applicant,
    gig_ids,
    *,
    now=None,
    referral_code: str | None = None,
) -> list[dict]:
    ids = []
    for raw in gig_ids or []:
        value = str(raw or "").strip()
        if value and value not in ids:
            ids.append(value)
    if not ids:
        raise ApplyError("no_gigs", "Pick at least one gig.")
    if len(ids) > MAX_GIGS_PER_APPLY:
        raise ApplyError("too_many_gigs", f"Pick up to {MAX_GIGS_PER_APPLY} gigs at a time.")
    now = now or timezone.now()
    ambassador, _ = get_or_create_checkin_ambassador(
        first_name=applicant.first_name,
        last_name=applicant.last_name,
        phone=applicant.phone,
        email=applicant.email,
    )
    results = []
    for event_uuid in ids:
        try:
            results.append(
                _book_one(board, board.tenant, config, event_uuid, applicant, ambassador, now=now)
            )
        except (ValueError, ValidationError):
            results.append({"id": event_uuid, "status": "unavailable", "message": "This gig is no longer open."})
    if referral_code and any(r.get("status") == "booked" for r in results):
        _attribute_referral_safe(referral_code, getattr(ambassador, "user", None))
    return results


def join_gig_waitlist(
    board: JobBoard,
    config: JobBoardConfig,
    applicant: Applicant,
    gig_uuid: str,
    *,
    now=None,
    referral_code: str | None = None,
) -> dict:
    """Join the zero-migration backup waitlist for a full gig (deduped by gig_uuid + phone)."""
    from pilot.models import WorkspaceAuditLog

    clean_uuid = str(gig_uuid or "").strip()
    if not clean_uuid:
        raise ApplyError("no_gigs", "Pick a gig to join its backup waitlist.")
    now = now or timezone.now()

    with transaction.atomic():
        try:
            locked = (
                Event.objects.select_for_update()
                .filter(tenant=board.tenant, uuid=clean_uuid)
                .values_list("id", flat=True)
                .first()
            )
        except (ValueError, ValidationError):
            locked = None
        gigs = list_gigs(board.tenant, now=now, event_ids=[locked]) if locked else []
        if not gigs or not gigs[0].on_board:
            raise ApplyError("unavailable", "This gig is no longer open.")
        gig = gigs[0]

        live = JobBoardBooking.objects.filter(event=gig.event, cancelled_at__isnull=True)
        if live.filter(
            Q(phone=applicant.phone) | Q(email__iexact=applicant.email)
        ).exists():
            raise ApplyError("already_booked", "You're already booked on this gig.")

        if gig.spots_left > 0:
            raise ApplyError(
                "not_full",
                "This gig still has open shifts — book it directly instead.",
            )

        ambassador, _ = get_or_create_checkin_ambassador(
            first_name=applicant.first_name,
            last_name=applicant.last_name,
            phone=applicant.phone,
            email=applicant.email,
        )
        if AmbassadorEvent.objects.filter(
            event=gig.event, ambassador=ambassador, is_approved=True
        ).exists():
            raise ApplyError("already_booked", "You're already booked on this gig.")

        if referral_code:
            _attribute_referral_safe(referral_code, getattr(ambassador, "user", None))

        event_uuid_str = str(gig.event.uuid)
        existing = waitlist_entries_for_events(
            board.tenant_id, event_uuids=[event_uuid_str]
        ).get(event_uuid_str, [])
        for idx, entry in enumerate(existing):
            if entry.get("phone") == applicant.phone or (
                applicant.email and entry.get("email", "").lower() == applicant.email.lower()
            ):
                return {
                    "ok": True,
                    "status": "already_waitlisted",
                    "gigId": event_uuid_str,
                    "label": f"{gig.venue} · {date_label(gig)}",
                    "waitlistCount": len(existing),
                    "position": idx + 1,
                    "message": "You're already on the backup waitlist for this gig.",
                }

        WorkspaceAuditLog.objects.create(
            tenant=board.tenant,
            actor=ambassador.user if getattr(ambassador, "user_id", None) else None,
            category=WAITLIST_CATEGORY,
            action="joined",
            target_type="jobboard_gig",
            target_id=event_uuid_str,
            summary=f"Waitlist: {applicant.full_name} for {gig.venue} ({date_label(gig)})"[:500],
            metadata={
                "gig_uuid": event_uuid_str,
                "event_id": int(gig.event.id),
                "ambassador_id": int(ambassador.id) if getattr(ambassador, "id", None) else None,
                "name": applicant.full_name,
                "phone": applicant.phone,
                "email": applicant.email,
                "note": applicant.note,
                "joined_at": now.isoformat(),
                "referral_code": (referral_code or "").strip().upper()[:32],
                "brand_label": config.brand_label,
            },
        )
        new_count = len(existing) + 1
        return {
            "ok": True,
            "status": "waitlisted",
            "gigId": event_uuid_str,
            "label": f"{gig.venue} · {date_label(gig)}",
            "waitlistCount": new_count,
            "position": new_count,
            "message": "You're on the backup waitlist. We'll reach out first if a spot opens.",
        }


# ── Admin ─────────────────────────────────────────────────────────────


class CancelError(Exception):
    pass


def cancel_booking(booking: JobBoardBooking, actor) -> JobBoardBooking:
    """Release the shift and email the BA. Only for an explicit admin cancel."""
    with transaction.atomic():
        booking = JobBoardBooking.objects.select_for_update().get(pk=booking.pk)
        if booking.cancelled_at is not None:
            return booking
        if booking.ambassador_id and Attendance.objects.filter(
            event_id=booking.event_id, ambassador_id=booking.ambassador_id
        ).exists():
            raise CancelError("This BA already clocked in on this gig.")
        if booking.ambassador_job_id:
            AmbassadorJob.objects.filter(pk=booking.ambassador_job_id).delete()
        if booking.ambassador_event_id:
            AmbassadorEvent.objects.filter(pk=booking.ambassador_event_id).delete()
        now = timezone.now()
        if booking.confirmation_id:
            EventConfirmation.objects.filter(pk=booking.confirmation_id).update(
                cancelled_at=now, send_reminders=False
            )
        booking.cancelled_at = now
        booking.cancelled_by = actor
        booking.save(update_fields=["cancelled_at", "cancelled_by"])
        transaction.on_commit(partial(send_cancellation, booking.id))
    return booking


class PostPlanError(Exception):
    pass


@dataclass(frozen=True)
class PostedPlan:
    event: Event
    approved: bool


def post_waiting_plan(plan: FieldMarketingEvent, actor, *, post_spark_job: bool) -> PostedPlan:
    """Approve a waiting plan's request if needed and create its event.

    This is the step that puts a plan gig on the board. It sends nothing;
    callers that want the usual approval emails send them after commit.
    ``post_spark_job`` also posts the BA-app job like ``approveRequest`` does.
    """
    reason = waiting_reason(plan)
    if reason.action is None:
        raise PostPlanError(f"{plan.name}: {reason.label}. Change it on the request first.")
    request = plan.request
    approved = False
    if reason.code != "no_event":
        status = RequestStatus.objects.get_by_slug(slug="approved", tenant=request.tenant_id)
        if status is None:
            raise PostPlanError("This brand has no Approved request status.")
        previous = getattr(request.status, "slug", None) or "none"
        request.status = status
        request.approved_by = actor
        request.save()
        RequestActivityLog.objects.create(
            tenant_id=request.tenant_id,
            request=request,
            kind=RequestActivityLog.KIND_STATUS_CHANGED,
            actor_user=actor,
            summary=f"Status: {previous} → approved (job board)",
            metadata={"from": previous, "to": "approved", "via": "job_board"},
        )
        approved = True
    event = Event.objects.filter(request_id=request.id).order_by("-id").first()
    if event is None:
        event = async_to_sync(Event.objects.from_request)(
            request=request,
            created_by=actor,
            event_type=event_type_for_request(request),
            status=EventStatus.objects.filter(slug="approved", tenant_id=request.tenant_id)
            .order_by("id")
            .first(),
        )
    if post_spark_job:
        create_pending_jobs_for_request(request)
    return PostedPlan(event=event, approved=approved)


def set_gig(
    gig: Gig,
    *,
    open_shifts: int | None,
    listed: bool | None,
    actor,
    public_notes: str | None = None,
) -> JobBoardGig:
    override = gig.override or JobBoardGig(
        tenant_id=gig.event.tenant_id,
        event=gig.event,
        open_shifts=gig.open_shifts,
        listed=gig.listed,
    )
    if open_shifts is not None:
        override.open_shifts = max(0, min(int(open_shifts), 50))
    if listed is not None:
        override.listed = bool(listed)
    if public_notes is not None:
        override.public_notes = public_notes.strip()[:2000]
    override.updated_by = actor
    override.save()
    gig.override = override
    return override
