"""Walk-up self-serve clock-in — GraphQL surface.

A BA can clock in + file a recap for an event WITHOUT being pre-assigned:
an admin generates a short code (Event.walkup_code) for the event, hands it
out, and the BA enters it (or scans its QR) in the app. The code resolves to
exactly one event + brand, so there's no cross-brand search and recaps land on
the right brand. Possession of the code is the authorization; a brand-new
account's shift stays pending (is_approved=False) until an admin confirms it in
the Walk-ups queue, so its hours never count in KPI/payroll rollups (those
already gate on is_approved=True) until reviewed.

Kept in its own module so the mobile (resolve/start) and admin (generate/
confirm/reject/list) surfaces are easy to reason about; wired into the schemas
via ambassadors/schema.py.
"""
from __future__ import annotations

import logging
import math
import secrets
from datetime import datetime, timedelta

import strawberry
from strawberry import relay
from asgiref.sync import sync_to_async
from django.utils import timezone as dj_tz

from events.models import Event
from utils import security_log
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    IsClientOrSparkAdmin,
)
from utils.ambassador_sign_in import AMBASSADOR_SAVED_MESSAGE, sign_in_refused_async
from utils.graphql.mixins import resolve_id_to_int
from ambassadors import inputs as amb_inputs
from .models import Ambassador, AmbassadorEvent, Attendance

logger = logging.getLogger(__name__)


# Unambiguous alphabet — no I/O/0/1 so a code read off a screen or printout
# can't be mistyped. Codes are minted uppercase; the resolver matches
# case-insensitively so a BA can type lowercase.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _gen_code(length: int = 6) -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))


def _haversine_miles(a_lat, a_lng, b_lat, b_lng) -> float | None:
    try:
        rlat1, rlat2 = math.radians(a_lat), math.radians(b_lat)
        dlat = math.radians(b_lat - a_lat)
        dlng = math.radians(b_lng - a_lng)
        h = (
            math.sin(dlat / 2) ** 2
            + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlng / 2) ** 2
        )
        return round(2 * 3958.8 * math.asin(math.sqrt(h)), 2)
    except (TypeError, ValueError):
        return None


def _code_expiry_for_event(event: Event) -> datetime:
    """Codes stay valid through the end of the event's day plus a one-day
    grace buffer (so a shift that runs late, or a next-morning recap, still
    works). No event date → 2 days from now. Admins can revoke sooner.

    FLOOR: never expire sooner than 48h from generation. Without this, an
    admin clicking Generate on a PAST event (late/backfill recap — or just
    testing) got a code that was expired at birth: event May 1 → "valid
    through" May 2, generated Jul 21 → /checkin link dead on arrival with no
    hint why (Kyle, 2026-07-21). Explicitly generating a code means "I want a
    working code NOW"; future events keep the event-based expiry since it
    already exceeds the floor."""
    base = getattr(event, "start_time", None) or getattr(event, "date", None)
    base = base or dj_tz.now()
    # end of that calendar day + 1 day grace
    end_of_day = base.replace(hour=23, minute=59, second=59, microsecond=0)
    return max(end_of_day + timedelta(days=1), dj_tz.now() + timedelta(days=2))


def _user_in_tenant(user, tenant_id: int) -> bool:
    from tenants.models import TenantedUser

    return TenantedUser.objects.filter(user=user, tenant_id=tenant_id).exists()


# --------------------------------------------------------------------------
# Shared GraphQL types
# --------------------------------------------------------------------------
@strawberry.type
class WalkupEventOption:
    """Minimal event info returned when a code resolves — enough for the BA
    to confirm "yes, this is where I am" without exposing anything sensitive."""

    event_uuid: str
    event_name: str
    brand_name: str
    address: str | None = None
    start_time: str | None = None


@strawberry.type
class WalkupCodeResolveResponse:
    found: bool
    message: str
    event: WalkupEventOption | None = None


@strawberry.input
class StartWalkupShiftInput:
    code: str
    latitude: float | None = None
    longitude: float | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class StartWalkupShiftResponse:
    success: bool
    message: str
    ambassador_event_uuid: str | None = None
    event_uuid: str | None = None
    # True when the shift needs an admin's confirmation before it counts
    # (a brand-new / not-yet-active account). An already-active BA is
    # auto-booked and this is False.
    pending_review: bool = False
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class WalkupSignUpResponse:
    success: bool
    message: str
    # Session tokens so a brand-new walk-up can act immediately (their
    # Ambassador stays unverified/pending — nothing they log counts until an
    # admin confirms it in the Walk-ups queue).
    token: str | None = None
    refresh_token: str | None = None
    client_mutation_id: strawberry.ID | None = None


# --------------------------------------------------------------------------
# Mobile surface
# --------------------------------------------------------------------------
@strawberry.type
class WalkupMobileQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def resolve_walkup_code(
        self, info: strawberry.Info, code: str
    ) -> WalkupCodeResolveResponse:
        """Resolve an event code the BA typed/scanned to its event + brand."""

        def _go():
            clean = (code or "").strip().upper()
            if not clean:
                return "empty", None
            event = (
                Event.objects.select_related("tenant")
                .filter(walkup_code__iexact=clean)
                .first()
            )
            if not event:
                return "notfound", None
            exp = event.walkup_code_expires_at
            if exp and exp < dj_tz.now():
                return "expired", None
            return "ok", event

        status, event = await sync_to_async(_go)()
        if status == "empty":
            return WalkupCodeResolveResponse(found=False, message="Enter a code.")
        if status == "notfound":
            return WalkupCodeResolveResponse(
                found=False,
                message="That code isn't valid. Double-check it with your lead.",
            )
        if status == "expired":
            return WalkupCodeResolveResponse(
                found=False,
                message="That code has expired. Ask your lead for a new one.",
            )
        opt = WalkupEventOption(
            event_uuid=str(event.uuid),
            event_name=event.name,
            brand_name=event.tenant.name if event.tenant_id else "",
            address=getattr(event, "address", None),
            start_time=(
                event.start_time.isoformat()
                if getattr(event, "start_time", None)
                else (event.date.isoformat() if event.date else None)
            ),
        )
        return WalkupCodeResolveResponse(found=True, message="OK", event=opt)


@strawberry.type
class WalkupMobileMutations:
    @relay.mutation
    @security_log.signs_in("signup")
    async def walkup_sign_up(
        self, info: strawberry.Info, input: amb_inputs.CreatePublicAmbassadorInput
    ) -> WalkupSignUpResponse:
        """Create an account AND return a session token immediately so a
        brand-new walk-up can act right away (no email round-trip). The
        Ambassador is created unverified/pending — nothing they log counts
        until an admin confirms it. Public (no auth) — this IS the sign-up."""
        from ambassadors.services import PublicAmbassadorCreationService

        resp = await PublicAmbassadorCreationService.create(
            input, info, ambassador_is_active=True
        )
        if not resp.success or not resp.ambassador:
            return WalkupSignUpResponse(
                success=False,
                message=resp.message or "Couldn't create your account.",
            )
        user = await sync_to_async(lambda: resp.ambassador.user)()
        security_log.attempt(user=user, kind="new_account")
        if await sign_in_refused_async(user):
            return WalkupSignUpResponse(success=True, message=AMBASSADOR_SAVED_MESSAGE)
        try:
            from gqlauth.jwt.types_ import TokenType
            from gqlauth.models import RefreshToken

            token_obj = await sync_to_async(TokenType.from_user)(user)
            token = token_obj.token
            try:
                refresh_obj = await sync_to_async(RefreshToken.from_user)(user)
                refresh = refresh_obj.token
            except Exception:  # noqa: BLE001 — refresh is optional
                refresh = None
        except Exception:  # noqa: BLE001 — account still created; ask to sign in
            return WalkupSignUpResponse(
                success=True,
                message="Account created — sign in to continue.",
            )
        return WalkupSignUpResponse(
            success=True,
            message="Account created.",
            token=token,
            refresh_token=refresh,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def start_walkup_shift(
        self, info: strawberry.Info, input: StartWalkupShiftInput
    ) -> StartWalkupShiftResponse:
        """Create (or reuse) this BA's booking for the coded event so the
        existing clock-in + recap flow can carry the rest. An already-active
        BA is auto-approved; a new account is left pending admin review."""
        user = info.context.request.user

        def _go():
            clean = (input.code or "").strip().upper()
            event = (
                Event.objects.select_related("tenant")
                .filter(walkup_code__iexact=clean)
                .first()
            )
            if not event:
                return None, "That code isn't valid. Double-check it with your lead.", None
            exp = event.walkup_code_expires_at
            if exp and exp < dj_tz.now():
                return None, "That code has expired. Ask your lead for a new one.", None
            try:
                amb = Ambassador.objects.select_related("user").get(user=user)
            except Ambassador.DoesNotExist:
                return None, "Finish setting up your profile first.", None

            amb_event, created = AmbassadorEvent.objects.get_or_create(
                ambassador=amb,
                event=event,
                defaults=dict(
                    tenant=event.tenant,
                    is_approved=True,
                    source=AmbassadorEvent.SOURCE_WALKUP,
                    created_by=user,
                    updated_by=user,
                ),
            )
            if not created and not amb_event.is_approved:
                amb_event.is_approved = True
                amb_event.updated_by = user
                amb_event.save(
                    update_fields=["is_approved", "updated_by", "updated_at"]
                )
            if not getattr(amb, "is_active", False):
                amb.is_active = True
                amb.save(update_fields=["is_active"])
            try:
                from tenants.models import TenantedUser

                if getattr(amb, "user_id", None) and getattr(event, "tenant_id", None):
                    TenantedUser.objects.get_or_create(
                        user=amb.user, tenant=event.tenant
                    )
            except Exception:  # noqa: BLE001
                pass
            return amb_event, "ok", event

        amb_event, msg, event = await sync_to_async(_go)()
        if amb_event is None:
            return StartWalkupShiftResponse(
                success=False, message=msg,
                client_mutation_id=input.client_mutation_id,
            )
        pending = not amb_event.is_approved
        return StartWalkupShiftResponse(
            success=True,
            message=(
                "Checked in — pending your lead's confirmation."
                if pending
                else f"You're set for {event.name}. Clock in when you're ready."
            ),
            ambassador_event_uuid=str(amb_event.uuid),
            event_uuid=str(event.uuid),
            pending_review=pending,
            client_mutation_id=input.client_mutation_id,
        )


# --------------------------------------------------------------------------
# Admin surface (clients schema)
# --------------------------------------------------------------------------
@strawberry.input
class GenerateWalkupCodeInput:
    event_uuid: strawberry.ID
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class WalkupCodeResponse:
    success: bool
    message: str
    code: str | None = None
    expires_at: str | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class WalkupShiftType:
    ambassador_event_uuid: str
    event_uuid: str
    event_name: str
    brand_name: str
    ambassador_name: str
    ambassador_uuid: str | None = None
    ambassador_email: str | None = None
    ambassador_phone: str | None = None
    is_new_account: bool = False
    is_approved: bool = False
    clock_in_at: str | None = None
    clock_out_at: str | None = None
    distance_from_venue_mi: float | None = None
    has_clock_in_gps: bool = False
    has_venue_pin: bool = False
    has_recap: bool = False
    recap_uuid: str | None = None
    recap_kind: str | None = None
    created_at: str | None = None
    # Set when the BA switched their program on the check-in page
    # ("Wrong program? Change it") — the latest switch only.
    program_changed_from: str | None = None
    program_changed_to: str | None = None
    program_changed_at: str | None = None
    # Set when the BA moved their shift to another store on the check-in page
    # ("Wrong store? Fix it") — the latest move only.
    store_changed_from: str | None = None
    store_changed_to: str | None = None
    store_changed_at: str | None = None
    store_change_distance_km: float | None = None
    store_change_far_override: bool = False
    # The move created a store Spark had never seen (unverified).
    store_change_created_store: bool = False
    store_change_retailer_uuid: str | None = None


@strawberry.input
class ConfirmWalkupShiftInput:
    ambassador_event_uuid: strawberry.ID
    # Optional: attach the walk-up to a DIFFERENT event (they entered the
    # wrong code / the admin wants to re-file it against the right shift).
    reassign_event_uuid: strawberry.ID | None = None
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class RejectWalkupShiftInput:
    ambassador_event_uuid: strawberry.ID
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class WalkupActionResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None


@strawberry.input
class BulkWalkupShiftsInput:
    ambassador_event_uuids: list[strawberry.ID]
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class BulkWalkupActionResponse:
    success: bool
    message: str
    count: int = 0
    client_mutation_id: strawberry.ID | None = None


async def _admin_scope(user):
    """(is_admin_access, allowed_tenant_ids_or_None). None = all tenants.

    Walk-ups are an Ignite staff queue: unapproved people, with their full
    name, email, phone and where they stood. Nobody else has any scope here,
    not even over their own brand."""
    from utils.graphql.permissions import (
        _is_admin_access,
        resolve_request_user_access,
    )

    rs, st, su, em = await resolve_request_user_access(user)
    if _is_admin_access(rs, st, su, em):
        return True, None
    return False, set()


def _preload_walkup_rows(amb_events: list) -> dict:
    """Batch-load Attendance, filed recaps, program/store changes, and
    EventMapPoint coordinates across a page of walk-up AmbassadorEvents so
    ``walkup_shifts`` runs O(1) queries instead of N+1."""
    event_ids = {ae.event_id for ae in amb_events if getattr(ae, "event_id", None)}
    amb_ids = {
        ae.ambassador_id for ae in amb_events if getattr(ae, "ambassador_id", None)
    }
    pair_set = {
        (ae.event_id, ae.ambassador_id)
        for ae in amb_events
        if getattr(ae, "event_id", None) and getattr(ae, "ambassador_id", None)
    }
    events_by_id = {
        ae.event_id: ae.event
        for ae in amb_events
        if getattr(ae, "event_id", None) and getattr(ae, "event", None) is not None
    }

    atts_by_pair: dict[tuple[int, int], list] = {}
    if event_ids and amb_ids:
        for att in Attendance.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=amb_ids,
        ).select_related("source"):
            key = (att.event_id, att.ambassador_id)
            if key in pair_set:
                atts_by_pair.setdefault(key, []).append(att)

    recap_by_pair: dict[tuple[int, int], tuple[str | None, str | None]] = {}
    try:
        from recaps.filed import custom_filed_q, legacy_filed_q
        from recaps.models import CustomRecap, Recap

        if event_ids and amb_ids:
            for ev_id, a_id, r_uuid in (
                CustomRecap.objects.filter(
                    event_id__in=event_ids,
                    ambassador_id__in=amb_ids,
                )
                .filter(custom_filed_q())
                .order_by("-id")
                .values_list("event_id", "ambassador_id", "uuid")
            ):
                key = (ev_id, a_id)
                if key in pair_set and key not in recap_by_pair:
                    recap_by_pair[key] = (str(r_uuid), "custom")
            missing_pairs = pair_set - set(recap_by_pair)
            if missing_pairs:
                missing_eids = {k[0] for k in missing_pairs}
                missing_aids = {k[1] for k in missing_pairs}
                for ev_id, a_id, r_uuid in (
                    Recap.objects.filter(
                        event_id__in=missing_eids,
                        ambassador_id__in=missing_aids,
                    )
                    .filter(legacy_filed_q())
                    .order_by("-id")
                    .values_list("event_id", "ambassador_id", "uuid")
                ):
                    key = (ev_id, a_id)
                    if key in missing_pairs and key not in recap_by_pair:
                        recap_by_pair[key] = (str(r_uuid), "legacy")
    except Exception:  # noqa: BLE001 — recap presence is decorative
        recap_by_pair = {}

    program_change_by_pair: dict[tuple[int, int], object] = {}
    try:
        from ambassadors.models import CheckinProgramChange

        if event_ids and amb_ids:
            for ch in CheckinProgramChange.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
            ).order_by("-created_at", "-id"):
                key = (ch.event_id, ch.ambassador_id)
                if key in pair_set and key not in program_change_by_pair:
                    program_change_by_pair[key] = ch
    except Exception:  # noqa: BLE001 — the note is decorative
        program_change_by_pair = {}

    store_change_by_pair: dict[tuple[int, int], object] = {}
    try:
        from ambassadors.models import CheckinStoreChange

        if event_ids and amb_ids:
            for mv in (
                CheckinStoreChange.objects.filter(
                    event_id__in=event_ids,
                    ambassador_id__in=amb_ids,
                )
                .select_related("to_retailer")
                .order_by("-created_at", "-id")
            ):
                key = (mv.event_id, mv.ambassador_id)
                if key in pair_set and key not in store_change_by_pair:
                    store_change_by_pair[key] = mv
    except Exception:  # noqa: BLE001 — the note is decorative
        store_change_by_pair = {}

    map_points_by_event: dict[int, tuple[float, float, str]] = {}
    try:
        from events.map_points import event_map_points

        if events_by_id:
            map_points_by_event = event_map_points(list(events_by_id.values()))
    except Exception:  # noqa: BLE001 — venue fallback is decorative
        map_points_by_event = {}

    return {
        "atts": atts_by_pair,
        "recaps": recap_by_pair,
        "program_changes": program_change_by_pair,
        "store_changes": store_change_by_pair,
        "map_points": map_points_by_event,
    }


def _build_walkup_row(amb_event, *, preloaded: dict | None = None) -> WalkupShiftType:
    from ambassadors.geofence import extract_coords

    event = amb_event.event
    amb = amb_event.ambassador
    pair = (event.id, amb.id)
    user = getattr(amb, "user", None)
    name = ""
    if user:
        name = (
            f"{user.first_name or ''} {user.last_name or ''}".strip()
            or (user.email or "")
        )
    if preloaded is not None:
        atts = list(preloaded.get("atts", {}).get(pair, ()))
    else:
        atts = list(
            Attendance.objects.filter(
                ambassador=amb, event=event
            ).select_related("source")
        )
    clock_in = next(
        (a for a in sorted(atts, key=lambda x: x.clock_time)
         if getattr(a.source, "name", "") == "clock_in"),
        None,
    )
    clock_out = next(
        (a for a in sorted(atts, key=lambda x: x.clock_time, reverse=True)
         if getattr(a.source, "name", "") == "clock_out"),
        None,
    )
    venue_coords = extract_coords(getattr(event, "coordinates", None))
    if venue_coords is None:
        mp = None
        if preloaded is not None:
            mp = preloaded.get("map_points", {}).get(event.id)
        else:
            try:
                from events.map_points import event_map_point

                mp = event_map_point(event)
            except Exception:  # noqa: BLE001
                mp = None
        if mp is not None:
            venue_coords = (mp[0], mp[1])
    has_clock_in_gps = bool(
        clock_in and extract_coords(getattr(clock_in, "coordinates", None)) is not None
    )
    has_venue_pin = venue_coords is not None
    dist = None
    if clock_in and clock_in.coordinates and venue_coords is not None:
        try:
            dist = _haversine_miles(
                clock_in.coordinates[0], clock_in.coordinates[1],
                venue_coords[0], venue_coords[1],
            )
        except (IndexError, TypeError):
            dist = None
    has_recap = False
    recap_uuid: str | None = None
    recap_kind: str | None = None
    if preloaded is not None:
        recap_uuid, recap_kind = preloaded.get("recaps", {}).get(pair, (None, None))
        has_recap = recap_uuid is not None
    else:
        try:
            from recaps.filed import latest_filed_recap_ref

            recap_uuid, recap_kind = latest_filed_recap_ref(
                ambassador_id=amb.id, event_id=event.id
            )
            has_recap = recap_uuid is not None
        except Exception:  # noqa: BLE001 — recap presence is decorative
            has_recap = False
            recap_uuid = None
            recap_kind = None
    change = None
    if preloaded is not None:
        change = preloaded.get("program_changes", {}).get(pair)
    else:
        try:
            from ambassadors.program_change import latest_program_change

            change = latest_program_change(event_id=event.id, ambassador_id=amb.id)
        except Exception:  # noqa: BLE001 — the note is decorative
            change = None
    move = None
    if preloaded is not None:
        move = preloaded.get("store_changes", {}).get(pair)
    else:
        try:
            from ambassadors.store_change import latest_store_change

            move = latest_store_change(event_id=event.id, ambassador_id=amb.id)
        except Exception:  # noqa: BLE001 — the note is decorative
            move = None

    def _place(address: str, store: str) -> str | None:
        address, store = (address or "").strip(), (store or "").strip()
        if store and address:
            return f"{store} · {address}"
        return store or address or None

    return WalkupShiftType(
        store_changed_from=_place(move.from_address, move.from_store_name) if move else None,
        store_changed_to=_place(move.to_address, move.to_store_name) if move else None,
        store_changed_at=move.created_at.isoformat() if move else None,
        store_change_distance_km=move.distance_km if move else None,
        store_change_far_override=bool(move.far_override) if move else False,
        store_change_created_store=bool(move.created_retailer) if move else False,
        store_change_retailer_uuid=(
            str(move.to_retailer.uuid) if move and move.to_retailer_id else None
        ),
        program_changed_from=(change.from_name or None) if change else None,
        program_changed_to=(change.to_name or None) if change else None,
        program_changed_at=change.created_at.isoformat() if change else None,
        ambassador_event_uuid=str(amb_event.uuid),
        event_uuid=str(event.uuid),
        event_name=event.name,
        brand_name=event.tenant.name if event.tenant_id else "",
        ambassador_name=name,
        ambassador_uuid=str(amb.uuid) if getattr(amb, "uuid", None) else None,
        ambassador_email=(user.email if user else None),
        ambassador_phone=getattr(amb, "phone", None)
        or getattr(amb, "phone_number", None)
        or getattr(user, "phone", None),
        is_new_account=not bool(getattr(amb, "is_active", False)),
        is_approved=amb_event.is_approved,
        clock_in_at=clock_in.clock_time.isoformat() if clock_in else None,
        clock_out_at=clock_out.clock_time.isoformat() if clock_out else None,
        distance_from_venue_mi=dist,
        has_clock_in_gps=has_clock_in_gps,
        has_venue_pin=has_venue_pin,
        has_recap=has_recap,
        recap_uuid=recap_uuid,
        recap_kind=recap_kind,
        created_at=amb_event.created_at.isoformat() if amb_event.created_at else None,
    )


@strawberry.type
class WalkupAdminQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def walkup_shifts(
        self,
        info: strawberry.Info,
        status: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> list[WalkupShiftType]:
        """Walk-up bookings for the admin's tenant(s). status="pending" (needs
        review) | "confirmed" | None (all). Newest first; capped at 200."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            qs = (
                AmbassadorEvent.objects.filter(
                    source=AmbassadorEvent.SOURCE_WALKUP
                )
                .select_related(
                    "ambassador__user", "event", "event__tenant"
                )
                .order_by("-created_at")
            )
            if not is_admin:
                qs = qs.filter(tenant_id__in=(allowed or set()))
            elif resolved_tid is not None:
                qs = qs.filter(tenant_id=resolved_tid)
            if status == "pending":
                qs = qs.filter(is_approved=False)
            elif status == "confirmed":
                qs = qs.filter(is_approved=True)
            rows = list(qs[:200])
            preloaded = _preload_walkup_rows(rows)
            return [_build_walkup_row(ae, preloaded=preloaded) for ae in rows]

        return await sync_to_async(_go)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def pending_walkup_count(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> int:
        """Count of walk-ups awaiting review for the caller's tenant(s) — a light
        scalar for the always-mounted sidebar badge (no row payload). Gated only
        on authentication (not admin) so it can safely ride the shared
        SidebarCountsQuery, which is StrictIsAuthenticated: a non-admin caller has
        no accessible tenants via _admin_scope, so this returns 0 for them rather
        than erroring and breaking the sidebar. Never leaks — it only ever counts
        the caller's own accessible pending walk-ups."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            from utils.sidebar_counts_cache import cached_sidebar_value

            scope_key = (
                ("admin", resolved_tid)
                if is_admin
                else ("allowed", tuple(sorted(allowed or set())))
            )

            def _compute():
                qs = AmbassadorEvent.objects.filter(
                    source=AmbassadorEvent.SOURCE_WALKUP, is_approved=False
                )
                if not is_admin:
                    qs = qs.filter(tenant_id__in=(allowed or set()))
                elif resolved_tid is not None:
                    qs = qs.filter(tenant_id=resolved_tid)
                return qs.count()

            return cached_sidebar_value(
                ("pending_walkup_count", scope_key),
                _compute,
            )

        return await sync_to_async(_go)()


@strawberry.type
class WalkupAdminMutations:
    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def generate_walkup_code(
        self, info: strawberry.Info, input: GenerateWalkupCodeInput
    ) -> WalkupCodeResponse:
        """Mint (or refresh) the walk-up code for an event — enabling walk-ups
        for it. Idempotent-ish: regenerating replaces the prior code."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)

        def _go():
            event = (
                Event.objects.select_related("tenant")
                .filter(uuid=str(input.event_uuid))
                .first()
            )
            if not event:
                return "notfound", None
            if not is_admin and event.tenant_id not in (allowed or set()):
                return "denied", None
            code = _gen_code()
            # Avoid the (astronomically unlikely) collision.
            for _ in range(6):
                if not Event.objects.filter(walkup_code__iexact=code).exists():
                    break
                code = _gen_code()
            event.walkup_code = code
            event.walkup_code_expires_at = _code_expiry_for_event(event)
            event.save(
                update_fields=["walkup_code", "walkup_code_expires_at"]
            )
            return "ok", event

        status, event = await sync_to_async(_go)()
        if status == "notfound":
            return WalkupCodeResponse(success=False, message="Event not found.")
        if status == "denied":
            return WalkupCodeResponse(success=False, message="Not authorized.")
        return WalkupCodeResponse(
            success=True,
            message="Walk-up code ready.",
            code=event.walkup_code,
            expires_at=(
                event.walkup_code_expires_at.isoformat()
                if event.walkup_code_expires_at
                else None
            ),
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def revoke_walkup_code(
        self, info: strawberry.Info, input: GenerateWalkupCodeInput
    ) -> WalkupActionResponse:
        """Clear an event's walk-up code — disabling walk-ups for it."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)

        def _go():
            event = Event.objects.filter(uuid=str(input.event_uuid)).first()
            if not event:
                return "notfound"
            if not is_admin and event.tenant_id not in (allowed or set()):
                return "denied"
            event.walkup_code = None
            event.walkup_code_expires_at = None
            event.save(
                update_fields=["walkup_code", "walkup_code_expires_at"]
            )
            return "ok"

        status = await sync_to_async(_go)()
        if status == "notfound":
            return WalkupActionResponse(success=False, message="Event not found.")
        if status == "denied":
            return WalkupActionResponse(success=False, message="Not authorized.")
        return WalkupActionResponse(
            success=True,
            message="Walk-ups turned off for this event.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def confirm_walkup_shift(
        self, info: strawberry.Info, input: ConfirmWalkupShiftInput
    ) -> WalkupActionResponse:
        """Confirm a walk-up: approve the booking (hours now count), activate a
        new BA's account, and add them to the brand's roster. Optionally
        reassign it to a different event first."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)

        def _go():
            amb_event = (
                AmbassadorEvent.objects.select_related(
                    "ambassador__user", "event", "tenant"
                )
                .filter(
                    uuid=str(input.ambassador_event_uuid),
                    source=AmbassadorEvent.SOURCE_WALKUP,
                )
                .first()
            )
            if not amb_event:
                return "notfound"
            if not is_admin and amb_event.tenant_id not in (allowed or set()):
                return "denied"
            if input.reassign_event_uuid:
                new_event = (
                    Event.objects.select_related("tenant")
                    .filter(uuid=str(input.reassign_event_uuid))
                    .first()
                )
                if new_event:
                    if not is_admin and new_event.tenant_id not in (allowed or set()):
                        return "denied"
                    amb_event.event = new_event
                    amb_event.tenant = new_event.tenant
            amb_event.is_approved = True
            amb_event.updated_by = user
            amb_event.save(
                update_fields=["is_approved", "event", "tenant", "updated_by", "updated_at"]
            )
            amb = amb_event.ambassador
            if amb and not getattr(amb, "is_active", False):
                amb.is_active = True
                amb.save(update_fields=["is_active"])
            # Brand-roster membership (best-effort; the confirm stands even if
            # the membership row can't be created).
            try:
                from tenants.models import TenantedUser

                if amb and amb.user_id:
                    TenantedUser.objects.get_or_create(
                        user=amb.user, tenant=amb_event.tenant
                    )
            except Exception:  # noqa: BLE001
                pass
            try:
                from utils.sidebar_counts_cache import invalidate_sidebar_counts

                invalidate_sidebar_counts()
            except Exception:  # noqa: BLE001
                pass
            return "ok"

        status = await sync_to_async(_go)()
        if status == "notfound":
            return WalkupActionResponse(
                success=False, message="Walk-up not found."
            )
        if status == "denied":
            return WalkupActionResponse(success=False, message="Not authorized.")
        return WalkupActionResponse(
            success=True,
            message="Walk-up confirmed — hours now count.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def reject_walkup_shift(
        self, info: strawberry.Info, input: RejectWalkupShiftInput
    ) -> WalkupActionResponse:
        """Reject a walk-up: remove the booking + its attendance punches. Any
        recap the BA filed stays and is handled through the normal recap
        review flow."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)

        def _go():
            amb_event = (
                AmbassadorEvent.objects.select_related("ambassador", "event")
                .filter(
                    uuid=str(input.ambassador_event_uuid),
                    source=AmbassadorEvent.SOURCE_WALKUP,
                )
                .first()
            )
            if not amb_event:
                return "notfound"
            if not is_admin and amb_event.tenant_id not in (allowed or set()):
                return "denied"
            Attendance.objects.filter(
                ambassador=amb_event.ambassador, event=amb_event.event
            ).delete()
            amb_event.delete()
            try:
                from utils.sidebar_counts_cache import invalidate_sidebar_counts

                invalidate_sidebar_counts()
            except Exception:  # noqa: BLE001
                pass
            return "ok"

        status = await sync_to_async(_go)()
        if status == "notfound":
            return WalkupActionResponse(
                success=False, message="Walk-up not found."
            )
        if status == "denied":
            return WalkupActionResponse(success=False, message="Not authorized.")
        return WalkupActionResponse(
            success=True,
            message="Walk-up rejected.",
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def bulk_confirm_walkup_shifts(
        self, info: strawberry.Info, input: BulkWalkupShiftsInput
    ) -> BulkWalkupActionResponse:
        """Confirm many walk-ups at once (approve booking + activate new BAs +
        roster them). Skips any the admin can't access; reports how many landed.
        Same per-item semantics as confirm_walkup_shift."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)
        uuids = [str(u) for u in (input.ambassador_event_uuids or [])]

        def _go():
            from tenants.models import TenantedUser

            confirmed = 0
            rows = (
                AmbassadorEvent.objects.select_related("ambassador__user", "tenant")
                .filter(uuid__in=uuids, source=AmbassadorEvent.SOURCE_WALKUP)
            )
            for amb_event in rows:
                if not is_admin and amb_event.tenant_id not in (allowed or set()):
                    continue
                if amb_event.is_approved:
                    continue
                amb_event.is_approved = True
                amb_event.updated_by = user
                amb_event.save(
                    update_fields=["is_approved", "updated_by", "updated_at"]
                )
                amb = amb_event.ambassador
                if amb and not getattr(amb, "is_active", False):
                    amb.is_active = True
                    amb.save(update_fields=["is_active"])
                try:
                    if amb and amb.user_id:
                        TenantedUser.objects.get_or_create(
                            user=amb.user, tenant=amb_event.tenant
                        )
                except Exception:  # noqa: BLE001
                    pass
                confirmed += 1
            if confirmed:
                try:
                    from utils.sidebar_counts_cache import invalidate_sidebar_counts

                    invalidate_sidebar_counts()
                except Exception:  # noqa: BLE001
                    pass
            return confirmed

        count = await sync_to_async(_go)()
        return BulkWalkupActionResponse(
            success=True,
            message=f"Confirmed {count} walk-up{'s' if count != 1 else ''} — hours now count.",
            count=count,
            client_mutation_id=input.client_mutation_id,
        )

    @relay.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def bulk_reject_walkup_shifts(
        self, info: strawberry.Info, input: BulkWalkupShiftsInput
    ) -> BulkWalkupActionResponse:
        """Reject many walk-ups at once (remove booking + attendance punches).
        Any recap a BA filed stays for the normal recap review flow. Same
        per-item semantics as reject_walkup_shift."""
        user = info.context.request.user
        is_admin, allowed = await _admin_scope(user)
        uuids = [str(u) for u in (input.ambassador_event_uuids or [])]

        def _go():
            rejected = 0
            rows = (
                AmbassadorEvent.objects.select_related("ambassador", "event")
                .filter(uuid__in=uuids, source=AmbassadorEvent.SOURCE_WALKUP)
            )
            for amb_event in rows:
                if not is_admin and amb_event.tenant_id not in (allowed or set()):
                    continue
                Attendance.objects.filter(
                    ambassador=amb_event.ambassador, event=amb_event.event
                ).delete()
                amb_event.delete()
                rejected += 1
            if rejected:
                try:
                    from utils.sidebar_counts_cache import invalidate_sidebar_counts

                    invalidate_sidebar_counts()
                except Exception:  # noqa: BLE001
                    pass
            return rejected

        count = await sync_to_async(_go)()
        return BulkWalkupActionResponse(
            success=True,
            message=f"Rejected {count} walk-up{'s' if count != 1 else ''}.",
            count=count,
            client_mutation_id=input.client_mutation_id,
        )


# ---------------------------------------------------------------------------
# Recap approval as the hours gate
# ---------------------------------------------------------------------------
def approve_booking_for_recap(*, ambassador_id: int, event_id: int, actor=None) -> dict:
    """Approve the booking behind a recap so its hours count.

    Walk-ups (mobile code, web check-in, standing link) land at
    ``is_approved=False`` and are excluded from payroll and KPIs until an admin
    confirms them in the Walk-ups queue. In practice nobody has capacity to
    work that queue in real time — Ignite reviews RECAPS after the fact, so the
    confirm step just silently didn't happen and hours went missing.

    So approving the recap now carries the same weight the Confirm button does:
    the booking is approved, the BA is activated, and they're added to the
    brand's roster. Same end state, one queue instead of two. The Walk-ups
    queue still exists for check-ins that never produce a recap and for
    rejecting bad ones.

    Idempotent and NEVER raises — approving a recap must not fail because a
    booking couldn't be updated. Returns a dict of what changed, for logging.
    """
    from tenants.models import TenantedUser

    out = {"bookings_approved": 0, "ambassador_activated": False, "roster_added": False}
    if not ambassador_id or not event_id:
        return out

    try:
        bookings = list(
            AmbassadorEvent.objects.select_related("ambassador__user", "tenant")
            .filter(ambassador_id=ambassador_id, event_id=event_id, is_approved=False)
        )
        for booking in bookings:
            booking.is_approved = True
            if actor is not None:
                booking.updated_by = actor
            booking.save(
                update_fields=(
                    ["is_approved", "updated_by", "updated_at"]
                    if actor is not None
                    else ["is_approved", "updated_at"]
                )
            )
            out["bookings_approved"] += 1

            amb = booking.ambassador
            if amb and not getattr(amb, "is_active", False):
                amb.is_active = True
                amb.save(update_fields=["is_active"])
                out["ambassador_activated"] = True
            # Roster membership is best-effort — the approval stands without it.
            try:
                if amb and amb.user_id and booking.tenant_id:
                    _, made = TenantedUser.objects.get_or_create(
                        user=amb.user, tenant=booking.tenant
                    )
                    out["roster_added"] = out["roster_added"] or made
            except Exception:  # noqa: BLE001
                logger.exception(
                    "roster add failed ambassador=%s tenant=%s",
                    ambassador_id, booking.tenant_id,
                )
    except Exception:  # noqa: BLE001 — never break a recap approval
        logger.exception(
            "approve_booking_for_recap failed ambassador=%s event=%s",
            ambassador_id, event_id,
        )
    return out
