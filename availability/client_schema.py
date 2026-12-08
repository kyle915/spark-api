"""Admin/Web GraphQL surface for BA Availability (recurring weekly slots +
one-off date overrides / blackout dates). Zero DB migrations.

Blackout convention (zero migrations):
  A one-off row (`is_recurring=False`, `date=YYYY-MM-DD`) with
  `start_time == end_time == 00:00:00` (and optional `note`) marks the BA as
  explicitly unavailable for that calendar date, overriding recurring weekday
  slots in `staffing/matching.py`.
"""

from __future__ import annotations

from datetime import date, time
import logging

import strawberry
from asgiref.sync import sync_to_async
from django.db import transaction

from availability.models import AmbassadorAvailability
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsSparkAdminAccess, resolve_request_user_access

logger = logging.getLogger(__name__)

WEEKDAY_LABELS = {
    0: "Monday",
    1: "Tuesday",
    2: "Wednesday",
    3: "Thursday",
    4: "Friday",
    5: "Saturday",
    6: "Sunday",
}


def is_blackout_slot(slot: AmbassadorAvailability) -> bool:
    if slot.is_recurring:
        return False
    return slot.start_time == slot.end_time


def _parse_hhmm(raw: str | None) -> time | None:
    s = (raw or "").strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        second = int(parts[2]) if len(parts) > 2 else 0
        return time(hour=hour, minute=minute, second=second)
    except (ValueError, IndexError):
        return None


@strawberry.type
class AmbassadorAvailabilitySlotDto:
    id: strawberry.ID
    uuid: str
    is_recurring: bool
    weekday: int | None
    weekday_label: str
    date: str | None
    start_time: str
    end_time: str
    is_blackout: bool
    note: str


@strawberry.input
class WeeklyAvailabilitySlotInput:
    weekday: int
    start_time: str
    end_time: str
    note: str | None = None


@strawberry.type
class AvailabilityMutationResponse:
    success: bool
    message: str
    slots: list[AmbassadorAvailabilitySlotDto] = strawberry.field(default_factory=list)


def _serialize_slot(slot: AmbassadorAvailability) -> AmbassadorAvailabilitySlotDto:
    return AmbassadorAvailabilitySlotDto(
        id=strawberry.ID(str(slot.id)),
        uuid=str(slot.uuid),
        is_recurring=bool(slot.is_recurring),
        weekday=slot.weekday,
        weekday_label=WEEKDAY_LABELS.get(slot.weekday, "") if slot.weekday is not None else "",
        date=slot.date.isoformat() if slot.date else None,
        start_time=slot.start_time.strftime("%H:%M"),
        end_time=slot.end_time.strftime("%H:%M"),
        is_blackout=is_blackout_slot(slot),
        note=(slot.note or "").strip(),
    )


async def _require_admin_user(info: strawberry.Info):
    request = getattr(info.context, "request", None)
    user = getattr(request, "user", None) if request else None
    if user is None or not getattr(user, "is_authenticated", False):
        raise ValueError("Authentication required.")
    role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
    from utils.graphql.permissions import email_grants_ignite_admin

    if not (is_staff or is_super or role_slug == "spark-admin" or email_grants_ignite_admin(email)):
        raise ValueError("Ignite staff access required.")
    return user


def _load_slots_for_ambassador(ambassador_id: int) -> list[AmbassadorAvailabilitySlotDto]:
    rows = list(
        AmbassadorAvailability.objects.filter(ambassador_id=ambassador_id).order_by(
            "-is_recurring", "weekday", "date", "start_time"
        )
    )
    return [_serialize_slot(r) for r in rows]


@strawberry.type
class AvailabilityQueryClient:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def ambassador_availability(
        self,
        info: strawberry.Info,
        ambassador_id: strawberry.ID,
    ) -> list[AmbassadorAvailabilitySlotDto]:
        """List recurring weekly windows and one-off date overrides/blackouts for a BA."""
        await _require_admin_user(info)
        try:
            amb_pk = resolve_id_to_int(ambassador_id)
        except Exception:  # noqa: BLE001
            return []
        return await sync_to_async(_load_slots_for_ambassador, thread_sensitive=True)(amb_pk)


@strawberry.type
class AvailabilityMutationsClient:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def set_ambassador_weekly_availability(
        self,
        info: strawberry.Info,
        ambassador_id: strawberry.ID,
        slots: list[WeeklyAvailabilitySlotInput],
    ) -> AvailabilityMutationResponse:
        """Replace a BA's recurring weekly availability windows atomically."""
        try:
            actor = await _require_admin_user(info)
            amb_pk = resolve_id_to_int(ambassador_id)
        except Exception as exc:  # noqa: BLE001
            return AvailabilityMutationResponse(success=False, message=str(exc))

        parsed: list[tuple[int, time, time, str]] = []
        for s in slots or []:
            if s.weekday < 0 or s.weekday > 6:
                return AvailabilityMutationResponse(
                    success=False, message="Weekday must be between 0 (Mon) and 6 (Sun)."
                )
            st = _parse_hhmm(s.start_time)
            et = _parse_hhmm(s.end_time)
            if st is None or et is None or et <= st:
                return AvailabilityMutationResponse(
                    success=False,
                    message="Each weekly slot needs valid startTime < endTime (HH:MM).",
                )
            parsed.append((int(s.weekday), st, et, (s.note or "").strip()[:250]))

        def _save() -> AvailabilityMutationResponse:
            from ambassadors.models import Ambassador

            amb = Ambassador.objects.filter(id=amb_pk).first()
            if amb is None:
                return AvailabilityMutationResponse(success=False, message="Ambassador not found.")
            with transaction.atomic():
                AmbassadorAvailability.objects.filter(
                    ambassador_id=amb.id, is_recurring=True
                ).delete()
                for wd, st, et, note in parsed:
                    AmbassadorAvailability.objects.create(
                        ambassador=amb,
                        is_recurring=True,
                        weekday=wd,
                        date=None,
                        start_time=st,
                        end_time=et,
                        note=note or None,
                        created_by=actor,
                        updated_by=actor,
                    )
            return AvailabilityMutationResponse(
                success=True,
                message=f"Saved {len(parsed)} weekly availability slot{'' if len(parsed) == 1 else 's'}.",
                slots=_load_slots_for_ambassador(amb.id),
            )

        return await sync_to_async(_save, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def upsert_ambassador_date_override(
        self,
        info: strawberry.Info,
        ambassador_id: strawberry.ID,
        date_str: str,
        start_time: str | None = None,
        end_time: str | None = None,
        is_blackout: bool = False,
        note: str | None = None,
    ) -> AvailabilityMutationResponse:
        """Add or replace a one-off calendar date override (or full-day blackout)."""
        try:
            actor = await _require_admin_user(info)
            amb_pk = resolve_id_to_int(ambassador_id)
            target_date = date.fromisoformat((date_str or "").strip()[:10])
        except Exception as exc:  # noqa: BLE001
            return AvailabilityMutationResponse(
                success=False, message=f"Invalid request or date (YYYY-MM-DD): {exc}"
            )

        if is_blackout:
            st, et = time(0, 0), time(0, 0)
        else:
            st = _parse_hhmm(start_time)
            et = _parse_hhmm(end_time)
            if st is None or et is None or et <= st:
                return AvailabilityMutationResponse(
                    success=False,
                    message="Specify startTime < endTime (HH:MM), or set isBlackout=true.",
                )

        clean_note = (note or "").strip()[:250]

        def _save() -> AvailabilityMutationResponse:
            from ambassadors.models import Ambassador

            amb = Ambassador.objects.filter(id=amb_pk).first()
            if amb is None:
                return AvailabilityMutationResponse(success=False, message="Ambassador not found.")
            with transaction.atomic():
                AmbassadorAvailability.objects.filter(
                    ambassador_id=amb.id, is_recurring=False, date=target_date
                ).delete()
                AmbassadorAvailability.objects.create(
                    ambassador=amb,
                    is_recurring=False,
                    weekday=None,
                    date=target_date,
                    start_time=st,
                    end_time=et,
                    note=clean_note or ("Blackout / unavailable" if is_blackout else None),
                    created_by=actor,
                    updated_by=actor,
                )
            return AvailabilityMutationResponse(
                success=True,
                message=(
                    f"Marked {target_date.isoformat()} unavailable."
                    if is_blackout
                    else f"Saved date override for {target_date.isoformat()}."
                ),
                slots=_load_slots_for_ambassador(amb.id),
            )

        return await sync_to_async(_save, thread_sensitive=True)()

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def delete_ambassador_availability_slot(
        self,
        info: strawberry.Info,
        slot_id: strawberry.ID,
    ) -> AvailabilityMutationResponse:
        """Delete one weekly slot or date override."""
        try:
            await _require_admin_user(info)
            slot_pk = resolve_id_to_int(slot_id)
        except Exception as exc:  # noqa: BLE001
            return AvailabilityMutationResponse(success=False, message=str(exc))

        def _delete() -> AvailabilityMutationResponse:
            row = AmbassadorAvailability.objects.filter(id=slot_pk).first()
            if row is None:
                return AvailabilityMutationResponse(success=False, message="Availability slot not found.")
            amb_id = row.ambassador_id
            row.delete()
            return AvailabilityMutationResponse(
                success=True,
                message="Availability entry removed.",
                slots=_load_slots_for_ambassador(amb_id),
            )

        return await sync_to_async(_delete, thread_sensitive=True)()
