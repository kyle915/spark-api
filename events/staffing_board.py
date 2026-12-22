"""Staffing Board — a week-at-a-glance grid of shifts and who's assigned.

`staffingBoard(startDate, endDate, tenantId?)` returns every event in the date
range for the admin's tenant(s), each with its assigned BAs and a staffed flag.
The web grid lays these out (rows = shifts/stores, columns = dates); an empty
cell opens the existing assign flow (inviteAmbassadorToShift, approved=true).

Self-contained (own module) like ambassadors/walkup.py so the query is easy to
reason about; wired into the clients + spark event query classes.
"""
from __future__ import annotations

from datetime import date as _date

import strawberry
from strawberry.relay import to_base64

from events.distributor_scope import distributor_rows_q, event_distributor_q
from events.models import Event
from utils.db import run_offthread
from utils.graphql.permissions import (
    IsClientOrSparkAdmin,
    _is_admin_access,
    resolve_request_user_access,
)
from utils.graphql.mixins import resolve_id_to_int


@strawberry.type
class StaffingBoardBA:
    ambassador_uuid: str
    # Relay global id for the invite/assign mutation's ambassadorId.
    ambassador_id: str
    name: str
    is_approved: bool
    brand_certified: bool = False
    cert_status: str = "not_required"


@strawberry.type
class StaffingBoardShift:
    event_uuid: str
    # Relay global id the web passes to inviteAmbassadorToShift.eventId.
    event_id: str
    event_name: str
    brand_name: str
    date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    # The same instants as wall-clock time at the venue ("2026-11-14T16:00:00",
    # no zone), so a board shows 4 PM for a 4 PM shift whoever is looking.
    # Null when the event has no time zone to convert with.
    start_local: str | None = None
    end_local: str | None = None
    address: str | None = None
    store: str | None = None
    request_uuid: str | None = None
    tenant_id: str | None = None
    assigned: list[StaffingBoardBA] = strawberry.field(default_factory=list)
    # True once at least one BA is firmly booked (approved) on the shift.
    is_staffed: bool = False
    # Where the event is, for a map: its own coordinates ("event") or a
    # position looked up from the address ("geocoded"). Null when neither.
    lat: float | None = None
    lng: float | None = None
    location_source: str | None = None


async def _accessible_tenants(user):
    """(is_admin_access, allowed_tenant_ids_or_None). None = all tenants.

    Only an active membership counts: a person switched off for a brand must
    lose it everywhere this is used."""
    rs, st, su, em = await resolve_request_user_access(user)
    if _is_admin_access(rs, st, su, em):
        return True, None
    from tenants.models import TenantedUser

    tids = await run_offthread(
        lambda: set(
            TenantedUser.objects.filter(user=user, is_active=True).values_list(
                "tenant_id", flat=True
            )
        )
    )
    return False, tids


def _iso(dt) -> str | None:
    try:
        return dt.isoformat() if dt else None
    except Exception:  # noqa: BLE001
        return None


def _venue_local(event, dt) -> str | None:
    """`dt` as naive wall-clock ISO in the event's own time zone, or None
    when there is no instant or no zone to convert it with."""
    from utils.tz import naive_local_iso, resolve_zoneinfo

    tz_row = getattr(event, "timezone", None) if getattr(event, "timezone_id", None) else None
    if not dt or tz_row is None or resolve_zoneinfo(tz_row) is None:
        return None
    try:
        return naive_local_iso(dt, tz_row)
    except Exception:  # noqa: BLE001
        return None


@strawberry.type
class StaffingBoardQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def staffing_board(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        tenant_id: strawberry.ID | None = None,
    ) -> list[StaffingBoardShift]:
        """Shifts in [start_date, end_date] (inclusive, by event date) with
        their assigned BAs. Tenant-scoped; capped at 600 shifts.

        A brand user gets approved bookings only, names as "First L.", and a
        distributor user only their own distributor's events."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            try:
                start = _date.fromisoformat(str(start_date))
                end = _date.fromisoformat(str(end_date))
            except (TypeError, ValueError):
                return []

            qs = (
                Event.objects.filter(
                    date__date__gte=start, date__date__lte=end
                )
                .select_related("tenant", "request", "retailer", "timezone")
                .prefetch_related(
                    "ambassadors_events__ambassador__user"
                )
                .order_by("date", "start_time", "name")
            )
            if not is_admin:
                qs = qs.filter(tenant_id__in=(allowed or set()))
                own = distributor_rows_q(user, event_distributor_q)
                if own is not None:
                    qs = qs.filter(own)
            elif resolved_tid is not None:
                qs = qs.filter(tenant_id=resolved_tid)

            from academy.readiness import certified_ambassador_ids_for_tenant
            from events.map_points import event_map_points
            from recaps.pdf import client_safe_ba_name

            events = list(qs[:600])
            points = event_map_points(events)  # one query for the board

            # Batch-resolve BrandCertification status per tenant on the board.
            amb_ids_by_tenant: dict[int, set[int]] = {}
            for ev in events:
                if not ev.tenant_id:
                    continue
                bucket = amb_ids_by_tenant.setdefault(ev.tenant_id, set())
                for ae in ev.ambassadors_events.all():
                    if ae.ambassador_id:
                        bucket.add(ae.ambassador_id)
            cert_by_tenant: dict[int, tuple[set[int], set[int], bool]] = {
                tid: certified_ambassador_ids_for_tenant(tid, aids)
                for tid, aids in amb_ids_by_tenant.items()
            }

            shifts: list[StaffingBoardShift] = []
            for ev in events:
                point = points.get(ev.id)
                cert_ids, recert_ids, has_quiz = cert_by_tenant.get(
                    ev.tenant_id, (set(), set(), False)
                )
                assigned: list[StaffingBoardBA] = []
                approved_count = 0
                for ae in ev.ambassadors_events.all():
                    if not is_admin and not ae.is_approved:
                        continue
                    amb = ae.ambassador
                    user_ = getattr(amb, "user", None)
                    nm = ""
                    if user_ and not is_admin:
                        nm = client_safe_ba_name(user_.first_name, user_.last_name)
                    elif user_:
                        nm = (
                            f"{user_.first_name or ''} {user_.last_name or ''}".strip()
                            or (user_.email or "")
                        )
                    is_cert = amb.id in cert_ids
                    c_status = (
                        "certified"
                        if is_cert
                        else (
                            "needs_recert"
                            if amb.id in recert_ids
                            else ("uncertified" if has_quiz else "not_required")
                        )
                    )
                    assigned.append(
                        StaffingBoardBA(
                            ambassador_uuid=str(amb.uuid),
                            ambassador_id=to_base64("AmbassadorType", amb.id),
                            name=nm or "(unnamed)",
                            is_approved=ae.is_approved,
                            brand_certified=is_cert,
                            cert_status=c_status,
                        )
                    )
                    if ae.is_approved:
                        approved_count += 1

                store = None
                if ev.retailer_id and getattr(ev, "retailer", None):
                    store = ev.retailer.name
                elif ev.request_id and getattr(ev, "request", None):
                    store = getattr(ev.request, "retailer_name", None)

                shifts.append(
                    StaffingBoardShift(
                        event_uuid=str(ev.uuid),
                        event_id=to_base64("EventType", ev.id),
                        event_name=ev.name,
                        brand_name=ev.tenant.name if ev.tenant_id else "",
                        date=_iso(getattr(ev, "date", None)),
                        start_time=_iso(getattr(ev, "start_time", None)),
                        end_time=_iso(getattr(ev, "end_time", None)),
                        start_local=_venue_local(ev, getattr(ev, "start_time", None)),
                        end_local=_venue_local(ev, getattr(ev, "end_time", None)),
                        address=getattr(ev, "address", None),
                        store=store,
                        request_uuid=(
                            str(ev.request.uuid)
                            if ev.request_id and getattr(ev, "request", None)
                            else None
                        ),
                        tenant_id=(
                            to_base64("TenantType", ev.tenant_id)
                            if ev.tenant_id
                            else None
                        ),
                        assigned=assigned,
                        is_staffed=approved_count > 0,
                        lat=point[0] if point else None,
                        lng=point[1] if point else None,
                        location_source=point[2] if point else None,
                    )
                )
            return shifts

        return await run_offthread(_go)
