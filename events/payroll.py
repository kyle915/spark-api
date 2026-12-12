"""Payroll timesheet — per-BA worked hours + estimated pay for a pay period.

`payrollTimesheet(startDate, endDate, tenantId?)` rolls the clock data up by
ambassador across every shift in the window: total worked hours (real
clock-in→out, scheduled fallback flagged), total estimated pay (hours × booked
rate), and shift count. The web page renders it and offers a CSV the admin
hands to Wingspan/Gusto. Same clock+rate join as pnl.py / the BA earnings
screen, aggregated the other way (by BA, not by event).

Honest: `estimated_pay` only counts shifts that had a booked rate; hours with no
rate still show (as hours), they just don't contribute dollars, and the row
flags how many shifts were rate-less so the admin sees the gap.
"""
from __future__ import annotations

import logging
import math
import uuid as _uuid
from collections import defaultdict
from datetime import date as _date
from datetime import datetime, timedelta
from datetime import timezone as _dt_tz
from decimal import Decimal

import strawberry
from graphql import GraphQLError
from strawberry import relay
from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import transaction
from django.db.models import Sum

from events.models import Event
from utils.graphql.permissions import (
    IsSparkAdminAccess,
    _is_admin_access,
    resolve_request_user_access,
)
from utils.graphql.mixins import resolve_id_to_int
from events.staffing_board import _accessible_tenants

logger = logging.getLogger(__name__)

# Default bonus payout per qualified BA referral (overridable via settings).
DEFAULT_REFERRAL_BONUS_AMOUNT = 50.0
# Wingspan payout statuses treated as settled/paid during reconciliation.
_WINGSPAN_PAID_STATUSES = frozenset({"paid", "sent", "completed", "settled", "disbursed"})
# Default dollar tolerance & post-period disbursement slack for Wingspan matching.
WINGSPAN_RECONCILE_AMOUNT_TOLERANCE = 1.00
WINGSPAN_RECONCILE_PAY_DATE_SLACK_DAYS = 14


@strawberry.type
class PayrollTimesheetRow:
    ambassador_uuid: str
    name: str
    email: str | None = None
    # The BA's mobile number. Staff only: this whole query is
    # IsSparkAdminAccess (brand users never see the timesheet). For a web
    # check-in BA it is the phone they typed, which is also their identity.
    phone: str | None = None
    shifts: int = 0
    hours: float = 0.0
    # How many of `shifts` fell back to scheduled length (no clock pair).
    estimated_shifts: int = 0
    # Sum of hours×rate over shifts that HAD a booked rate.
    estimated_pay: float | None = None
    # Shifts with no booked rate (contribute hours but no pay).
    shifts_missing_rate: int = 0
    # Payroll-prep flags a human should check before paying this row:
    #   no_rate          — ≥1 shift has no booked rate (pay is incomplete)
    #   unverified_hours — ≥1 shift used scheduled length (no clock pair) —
    #                      confirm the BA actually worked it
    flags: list[str] = strawberry.field(default_factory=list)
    # True when `flags` is non-empty — the FE surfaces a "Review" chip.
    needs_review: bool = False
    # Close-out state (PayrollApproval for this BA + period). approved = an admin
    # signed the hours off; paid_at = the disbursement was recorded (in Wingspan —
    # Spark never moves money).
    approved: bool = False
    approved_at: str | None = None
    paid_at: str | None = None
    # Enriched close-out extras (mileage, approved extensions, out-of-pocket
    # product spend reimbursements, qualified unpaid referral bonuses, and
    # unresolved HIGH hours_check warnings).
    mileage_miles: float = 0.0
    mileage_reimbursement: float = 0.0
    extension_minutes: int = 0
    extension_pay: float = 0.0
    expense_reimbursement: float = 0.0
    qualified_referrals_count: int = 0
    referral_bonus: float = 0.0
    high_hours_check_warnings: int = 0
    geofence_mismatch_miles: float | None = None
    total_payout: float | None = None


@strawberry.type
class PayrollTimesheet:
    start_date: str
    end_date: str
    rows: list[PayrollTimesheetRow] = strawberry.field(default_factory=list)
    total_hours: float = 0.0
    total_estimated_pay: float | None = None
    # How many rows carry at least one flag.
    flagged_rows: int = 0
    total_mileage_reimbursement: float = 0.0
    total_extension_pay: float = 0.0
    total_expense_reimbursement: float = 0.0
    total_referral_bonus: float = 0.0
    total_payout: float | None = None
    total_high_hours_check_warnings: int = 0


@strawberry.type
class PayrollShiftRow:
    """One (event, ambassador) shift behind a timesheet row — what the admin
    opens to see WHY a BA's total is what it is, and to fix a bad punch."""

    event_uuid: str
    event_name: str
    date: str | None = None
    tenant_name: str | None = None
    address: str | None = None
    clock_in_at: str | None = None
    clock_out_at: str | None = None
    # The venue's IANA zone ("America/New_York"). Punch times are shown and
    # edited in it, so a Pacific admin fixing an East Coast clock-out types
    # the time the BA actually left. Pacific when the event has no zone.
    time_zone: str | None = None
    # Attendance uuids so the admin punch editor can target the exact rows.
    clock_in_attendance_uuid: str | None = None
    clock_out_attendance_uuid: str | None = None
    on_the_clock: bool = False
    scheduled_hours: float | None = None
    hours: float | None = None
    # True when `hours` fell back to the scheduled length (no clock pair).
    estimated: bool = False
    rate: float | None = None
    pay: float | None = None
    # Who worked it. Filled on the period-wide export
    # (`payrollTimesheetExport`); the per-BA drill-down already knows.
    ambassador_uuid: str | None = None
    ambassador_name: str | None = None
    ambassador_phone: str | None = None
    extension_minutes: int = 0
    extension_pay: float = 0.0
    mileage_miles: float = 0.0
    mileage_reimbursement: float = 0.0
    geofence_mismatch_miles: float | None = None


def _ambassador_label(amb) -> tuple[str, str | None, str | None]:
    """(name, email, phone) for a timesheet row."""
    u = getattr(amb, "user", None)
    name = (
        (f"{u.first_name or ''} {u.last_name or ''}".strip() or (u.email or ""))
        if u
        else ""
    ) or "(unnamed)"
    email = getattr(u, "email", None) if u else None
    phone = (getattr(amb, "phone", None) or "").strip() or None
    return name, email, phone


def compute_payroll_extras(
    *,
    events: list,
    amb_ids: set[int],
    user_to_amb: dict[int, int],
    rates: dict[tuple[int, int], float],
    shift_hours_meta: dict[tuple[int, int], tuple[float | None, float | None, bool]],
    start: _date,
    end: _date,
    tenant_ids: set[int],
) -> dict[int, dict]:
    """Compute per-ambassador payroll close-out extras for a pay period:

      * mileage_miles / mileage_reimbursement (``PayableMileageClaim`` / ``MileageSession``)
      * extension_minutes / extension_pay / incremental_extension_pay (``ShiftExtensionRequest``)
      * expense_reimbursement (BA out-of-pocket recap spend where ``used_corpo_card=False``)
      * qualified_referrals_count / referral_bonus (qualified unpaid ``AmbassadorReferral``)
      * high_hours_check_warnings (unresolved HIGH severity ``hours_check`` flags)
    """
    from ambassadors.models import (
        AmbassadorReferral,
        MileageSession,
        PayableMileageClaim,
        ShiftExtensionRequest,
    )
    from events.models import PayrollApproval
    from recaps.models import CustomFieldValue, CustomRecap, Recap
    from recaps.receipts_export import _AMOUNT_FIELD_RE, _parse_money

    out: dict[int, dict] = {
        aid: {
            "mileage_miles": 0.0,
            "mileage_reimbursement": 0.0,
            "extension_minutes": 0,
            "extension_pay": 0.0,
            "incremental_extension_pay": 0.0,
            "expense_reimbursement": 0.0,
            "qualified_referrals_count": 0,
            "referral_bonus": 0.0,
            "high_hours_check_warnings": 0,
        }
        for aid in amb_ids
    }
    if not amb_ids:
        return out

    event_ids = [ev.id for ev in events]

    # 1) Approved/payable mileage reimbursement
    if event_ids:
        event_mileage_rate: dict[int, float] = {}
        for ev in events:
            raw_rate = getattr(ev, "mileage_rate", None)
            if raw_rate is None:
                tenant = getattr(ev, "tenant", None)
                raw_rate = getattr(tenant, "default_mileage_rate", None) if tenant else None
            if raw_rate is not None:
                try:
                    event_mileage_rate[ev.id] = float(raw_rate)
                except (TypeError, ValueError):
                    pass

        claim_by_pair: dict[tuple[int, int], float] = {}
        for row in (
            PayableMileageClaim.objects.filter(
                event_id__in=event_ids, ambassador_id__in=amb_ids
            )
            .values("event_id", "ambassador_id")
            .annotate(m=Sum("payable_miles"))
        ):
            if row["m"] is not None:
                claim_by_pair[(row["event_id"], row["ambassador_id"])] = float(row["m"])

        session_by_pair: dict[tuple[int, int], tuple[float, float]] = {}
        for row in (
            MileageSession.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                status=MileageSession.STATUS_COMPLETED,
            )
            .values("event_id", "ambassador_id")
            .annotate(m=Sum("total_miles"), r=Sum("reimbursement_amount"))
        ):
            session_by_pair[(row["event_id"], row["ambassador_id"])] = (
                float(row["m"] or 0.0),
                float(row["r"] or 0.0),
            )

        for key in set(claim_by_pair) | set(session_by_pair):
            ev_id, amb_id = key
            if amb_id not in out:
                continue
            rate_pm = event_mileage_rate.get(ev_id)
            claim_m = claim_by_pair.get(key, 0.0)
            sess_m, sess_r = session_by_pair.get(key, (0.0, 0.0))
            if claim_m > 0.0:
                miles = claim_m
                reimb = (miles * rate_pm) if rate_pm is not None else sess_r
            else:
                miles = sess_m
                if sess_r > 0.0:
                    reimb = sess_r
                elif miles > 0.0 and rate_pm is not None:
                    reimb = miles * rate_pm
                else:
                    reimb = 0.0
            out[amb_id]["mileage_miles"] += miles
            out[amb_id]["mileage_reimbursement"] += reimb

        # 2) Approved shift extension pay
        for row in (
            ShiftExtensionRequest.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                status=ShiftExtensionRequest.STATUS_APPROVED,
            )
            .values("event_id", "ambassador_id")
            .annotate(mins=Sum("approved_minutes"))
        ):
            ev_id, amb_id = row["event_id"], row["ambassador_id"]
            mins = int(row["mins"] or 0)
            if amb_id not in out or mins <= 0:
                continue
            out[amb_id]["extension_minutes"] += mins
            rate = rates.get((ev_id, amb_id))
            if rate is not None:
                ext_h = mins / 60.0
                ext_dollars = ext_h * rate
                out[amb_id]["extension_pay"] += ext_dollars
                wh, sched, est = shift_hours_meta.get((ev_id, amb_id), (None, None, True))
                if est or wh is None:
                    inc_dollars = ext_dollars
                elif sched is not None:
                    already_over = max(0.0, wh - sched)
                    inc_dollars = max(0.0, ext_h - already_over) * rate
                else:
                    inc_dollars = 0.0
                out[amb_id]["incremental_extension_pay"] += inc_dollars

        # 3) BA out-of-pocket product spend reimbursements (used_corpo_card=False)
        oop_custom = list(
            CustomRecap.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                archived_at__isnull=True,
                used_corpo_card=False,
            ).values_list("id", "ambassador_id")
        )
        if oop_custom:
            recap_to_amb = {rid: aid for rid, aid in oop_custom}
            seen_recaps: set[int] = set()
            for recap_id, raw_val in (
                CustomFieldValue.objects.filter(
                    custom_recap_id__in=list(recap_to_amb.keys()),
                    custom_field__name__iregex=_AMOUNT_FIELD_RE.pattern,
                )
                .order_by("id")
                .values_list("custom_recap_id", "value")
            ):
                if recap_id in seen_recaps:
                    continue
                parsed = _parse_money(raw_val)
                if parsed is not None and parsed > 0:
                    seen_recaps.add(recap_id)
                    aid = recap_to_amb[recap_id]
                    if aid in out:
                        out[aid]["expense_reimbursement"] += float(parsed)

        for amb_id, amt in Recap.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=amb_ids,
            archived_at__isnull=True,
            account_spend_amount__gt=0,
        ).values_list("ambassador_id", "account_spend_amount"):
            if amb_id in out and amt is not None:
                out[amb_id]["expense_reimbursement"] += float(amt)

    # 4) Qualified unpaid AmbassadorReferral bonuses
    if user_to_amb:
        bonus_per_ref = float(
            getattr(
                settings,
                "AMBASSADOR_REFERRAL_BONUS_AMOUNT",
                DEFAULT_REFERRAL_BONUS_AMOUNT,
            )
        )
        paid_windows_by_amb: dict[int, list[tuple]] = defaultdict(list)
        for amb_id, p_end, p_at in PayrollApproval.objects.filter(
            ambassador_id__in=amb_ids, paid_at__isnull=False
        ).values_list("ambassador_id", "period_end", "paid_at"):
            paid_windows_by_amb[amb_id].append((p_end, p_at))

        for referrer_uid, completed_at in AmbassadorReferral.objects.filter(
            referrer_id__in=list(user_to_amb.keys()),
            first_shift_completed_at__isnull=False,
            first_shift_completed_at__date__lte=end,
        ).values_list("referrer_id", "first_shift_completed_at"):
            amb_id = user_to_amb.get(referrer_uid)
            if amb_id is None or amb_id not in out or completed_at is None:
                continue
            comp_date = completed_at.date()
            already_paid = any(
                (p_at is not None and p_at >= completed_at)
                or (p_end is not None and p_end >= comp_date)
                for p_end, p_at in paid_windows_by_amb.get(amb_id, ())
            )
            if not already_paid:
                out[amb_id]["qualified_referrals_count"] += 1
                out[amb_id]["referral_bonus"] += bonus_per_ref

    # 5) Unresolved HIGH hours_check warnings (batched across all tenants, fail-open)
    if tenant_ids and event_ids:
        try:
            from hours_check.rules import HIGH as HC_HIGH
            from hours_check.service import run_check_many

            reports = run_check_many(sorted(tenant_ids), start, end)
            for report in reports.values():
                for checked_shift in report.shifts:
                    aid = checked_shift.facts.ambassador_id
                    if aid not in out:
                        continue
                    hi_unresolved = sum(
                        1
                        for cf in checked_shift.flags
                        if cf.flag.severity == HC_HIGH and not cf.reviewed
                    )
                    if hi_unresolved > 0:
                        out[aid]["high_hours_check_warnings"] += hi_unresolved
        except Exception:  # noqa: BLE001 — never fail payroll over hours_check
            logger.exception(
                "compute_payroll_extras: hours_check batch failed tenants=%s start=%s end=%s",
                sorted(tenant_ids),
                start,
                end,
            )

    return out


def _shift_rows_for_bookings(bookings, *, with_ambassador: bool = False) -> list:
    """One PayrollShiftRow per (event, ambassador) booking, oldest first.

    Shared by the per-BA drill-down and the period-wide export so the two can
    never disagree about a shift's hours, times or location.
    """
    from ambassadors.attendance_hours import (
        clock_facts,
        pay_for,
        rate_map,
        scheduled_hours,
        worked_hours,
    )
    from ambassadors.models import (
        Attendance,
        MileageSession,
        PayableMileageClaim,
        ShiftExtensionRequest,
    )
    from events.venue_day import venue_local_date, venue_zone

    if not bookings:
        return []
    event_ids = list({b.event_id for b in bookings})
    amb_ids = list({b.ambassador_id for b in bookings})
    facts = clock_facts(event_ids)
    rates = rate_map(event_ids)

    ext_mins_by_pair: dict[tuple[int, int], int] = {
        (row["event_id"], row["ambassador_id"]): int(row["mins"] or 0)
        for row in (
            ShiftExtensionRequest.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                status=ShiftExtensionRequest.STATUS_APPROVED,
            )
            .values("event_id", "ambassador_id")
            .annotate(mins=Sum("approved_minutes"))
        )
    }
    claim_miles_by_pair: dict[tuple[int, int], float] = {
        (row["event_id"], row["ambassador_id"]): float(row["m"] or 0.0)
        for row in (
            PayableMileageClaim.objects.filter(
                event_id__in=event_ids, ambassador_id__in=amb_ids
            )
            .values("event_id", "ambassador_id")
            .annotate(m=Sum("payable_miles"))
        )
    }
    sess_mileage_by_pair: dict[tuple[int, int], tuple[float, float]] = {
        (row["event_id"], row["ambassador_id"]): (
            float(row["m"] or 0.0),
            float(row["r"] or 0.0),
        )
        for row in (
            MileageSession.objects.filter(
                event_id__in=event_ids,
                ambassador_id__in=amb_ids,
                status=MileageSession.STATUS_COMPLETED,
            )
            .values("event_id", "ambassador_id")
            .annotate(m=Sum("total_miles"), r=Sum("reimbursement_amount"))
        )
    }

    # First clock-in / last clock-out attendance uuid + first clock-in GPS per (event, BA).
    from ambassadors.geofence import geofence_mismatch_miles as _calc_geofence_mismatch

    in_uuid: dict[tuple[int, int], str] = {}
    out_uuid: dict[tuple[int, int], str] = {}
    in_coords: dict[tuple[int, int], list[float]] = {}
    for ev_id, a_id, src, att_uuid, coords in (
        Attendance.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=amb_ids,
            source__name__in=["clock_in", "clock_out"],
        )
        .order_by("clock_time", "id")
        .values_list("event_id", "ambassador_id", "source__name", "uuid", "coordinates")
    ):
        if src == "clock_in":
            in_uuid.setdefault((ev_id, a_id), str(att_uuid))
            if coords and (ev_id, a_id) not in in_coords:
                in_coords[(ev_id, a_id)] = list(coords)
        else:
            out_uuid[(ev_id, a_id)] = str(att_uuid)

    rows: list[PayrollShiftRow] = []
    seen: set[tuple[int, int]] = set()
    for b in bookings:
        ev = b.event
        if ev is None:
            continue
        key = (ev.id, b.ambassador_id)
        if key in seen:
            continue
        seen.add(key)
        f = facts.get(key) or {}
        sched = scheduled_hours(
            getattr(ev, "start_time", None), getattr(ev, "end_time", None)
        )
        wh, est = worked_hours(f or None, sched)
        rate = rates.get(key)
        on_clock = f.get("latest_kind") == "clock_in"
        t_in, t_out = f.get("first_in"), f.get("last_out")
        ext_mins = ext_mins_by_pair.get(key, 0)
        ext_pay = (
            round((ext_mins / 60.0) * rate, 2)
            if (ext_mins > 0 and rate is not None)
            else 0.0
        )
        raw_mrate = getattr(ev, "mileage_rate", None)
        if raw_mrate is None and getattr(ev, "tenant", None) is not None:
            raw_mrate = getattr(ev.tenant, "default_mileage_rate", None)
        mrate = float(raw_mrate) if raw_mrate is not None else None
        claim_m = claim_miles_by_pair.get(key, 0.0)
        sess_m, sess_r = sess_mileage_by_pair.get(key, (0.0, 0.0))
        if claim_m > 0.0:
            shift_miles = claim_m
            shift_mreimb = (claim_m * mrate) if mrate is not None else sess_r
        else:
            shift_miles = sess_m
            shift_mreimb = (
                sess_r
                if sess_r > 0.0
                else ((sess_m * mrate) if (sess_m > 0.0 and mrate is not None) else 0.0)
            )

        row = PayrollShiftRow(
            event_uuid=str(ev.uuid),
            event_name=ev.name or "",
            date=(d.isoformat() if (d := venue_local_date(ev)) else None),
            tenant_name=getattr(ev.tenant, "name", None),
            address=ev.address or None,
            time_zone=venue_zone(ev).key,
            clock_in_at=t_in.isoformat() if t_in else None,
            clock_out_at=(t_out.isoformat() if t_out and not on_clock else None),
            clock_in_attendance_uuid=in_uuid.get(key),
            clock_out_attendance_uuid=(None if on_clock else out_uuid.get(key)),
            on_the_clock=on_clock,
            scheduled_hours=sched,
            hours=wh,
            estimated=bool(est),
            rate=rate,
            pay=(
                round(pay_for(wh, rate), 2)
                if wh is not None and rate is not None
                else None
            ),
            extension_minutes=ext_mins,
            extension_pay=ext_pay,
            mileage_miles=round(shift_miles, 2),
            mileage_reimbursement=round(shift_mreimb, 2),
            geofence_mismatch_miles=_calc_geofence_mismatch(in_coords.get(key), ev),
        )
        if with_ambassador and b.ambassador is not None:
            name, _email, phone = _ambassador_label(b.ambassador)
            row.ambassador_uuid = str(b.ambassador.uuid)
            row.ambassador_name = name
            row.ambassador_phone = phone
        rows.append(row)
    return rows


@strawberry.type
class PayrollQueries:
    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def payroll_timesheet(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        tenant_id: strawberry.ID | None = None,
    ) -> PayrollTimesheet:
        """Per-BA worked hours + estimated pay over [start_date, end_date]
        (inclusive, by event date). Tenant-scoped.

        Admins only: BA pay, hours and emails are not brand/client data
        (the web Timesheet page is admin-only; BAs see their own pay via
        myEarningsStats)."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go():
            from ambassadors.attendance_hours import (
                clock_facts,
                rate_map,
                scheduled_hours,
                worked_hours,
            )

            try:
                start = _date.fromisoformat(str(start_date))
                end = _date.fromisoformat(str(end_date))
            except (TypeError, ValueError):
                return PayrollTimesheet(
                    start_date=str(start_date), end_date=str(end_date), rows=[]
                )

            qs = (
                Event.objects.filter(
                    date__date__gte=start, date__date__lte=end
                )
                .select_related("tenant", "request")
                .prefetch_related("ambassadors_events__ambassador__user")
                .order_by("date")
            )
            if not is_admin:
                qs = qs.filter(tenant_id__in=(allowed or set()))
            elif resolved_tid is not None:
                qs = qs.filter(tenant_id=resolved_tid)

            events = list(qs[:5000])
            event_ids = [ev.id for ev in events]
            facts = clock_facts(event_ids)
            rates = rate_map(event_ids)

            from ambassadors.geofence import geofence_mismatch_miles as _calc_geofence_mismatch
            from ambassadors.models import Attendance

            in_coords: dict[tuple[int, int], list[float]] = {}
            if event_ids:
                for ev_id, a_id, coords in (
                    Attendance.objects.filter(
                        event_id__in=event_ids,
                        source__name="clock_in",
                        coordinates__isnull=False,
                    )
                    .order_by("clock_time", "id")
                    .values_list("event_id", "ambassador_id", "coordinates")
                ):
                    if ev_id is not None and a_id is not None and coords:
                        in_coords.setdefault((int(ev_id), int(a_id)), list(coords))

            # ambassador_id -> aggregate dict
            agg: dict[int, dict] = defaultdict(
                lambda: {
                    "uuid": None, "name": "", "email": None, "phone": None,
                    "shifts": 0, "hours": 0.0, "estimated_shifts": 0,
                    "pay": 0.0, "any_pay": False, "missing_rate": 0,
                    "geofence_mismatch_miles": None,
                }
            )
            user_to_amb: dict[int, int] = {}
            shift_hours_meta: dict[tuple[int, int], tuple[float | None, float | None, bool]] = {}
            event_tenant_ids: set[int] = set()
            for ev in events:
                if ev.tenant_id:
                    event_tenant_ids.add(ev.tenant_id)
                sched = scheduled_hours(
                    getattr(ev, "start_time", None),
                    getattr(ev, "end_time", None),
                )
                for ae in ev.ambassadors_events.all():
                    if not ae.is_approved:
                        continue
                    amb = ae.ambassador
                    if amb is None:
                        continue
                    key = (ev.id, amb.id)
                    wh, est = worked_hours(facts.get(key), sched)
                    shift_hours_meta[key] = (wh, sched, bool(est))
                    rate = rates.get(key)
                    a = agg[amb.id]
                    if a["uuid"] is None:
                        a["uuid"] = str(amb.uuid)
                        a["name"], a["email"], a["phone"] = _ambassador_label(amb)
                    if getattr(amb, "user_id", None):
                        user_to_amb[int(amb.user_id)] = amb.id
                    a["shifts"] += 1
                    if wh is not None:
                        a["hours"] += wh
                    if est:
                        a["estimated_shifts"] += 1
                    if rate is not None and wh is not None:
                        a["pay"] += wh * rate
                        a["any_pay"] = True
                    else:
                        a["missing_rate"] += 1
                    shift_mismatch = _calc_geofence_mismatch(in_coords.get(key), ev)
                    if shift_mismatch is not None and (
                        a["geofence_mismatch_miles"] is None
                        or shift_mismatch > a["geofence_mismatch_miles"]
                    ):
                        a["geofence_mismatch_miles"] = shift_mismatch

            extras_by_amb = compute_payroll_extras(
                events=events,
                amb_ids=set(agg.keys()),
                user_to_amb=user_to_amb,
                rates=rates,
                shift_hours_meta=shift_hours_meta,
                start=start,
                end=end,
                tenant_ids=event_tenant_ids,
            )

            # Close-out state: approvals for this exact period within the same
            # tenant scope, keyed by ambassador.
            from events.models import PayrollApproval

            appr_qs = PayrollApproval.objects.filter(
                period_start=start, period_end=end
            )
            if not is_admin:
                appr_qs = appr_qs.filter(tenant_id__in=(allowed or set()))
            elif resolved_tid is not None:
                appr_qs = appr_qs.filter(tenant_id=resolved_tid)
            approvals_by_amb = {}
            for ap in appr_qs:
                # Latest wins if somehow >1 across tenants in an all-tenant view.
                approvals_by_amb[ap.ambassador_id] = ap

            rows: list[PayrollTimesheetRow] = []
            total_hours = 0.0
            total_pay = 0.0
            any_pay_total = False
            total_mileage_reimb = 0.0
            total_ext_pay = 0.0
            total_expense_reimb = 0.0
            total_ref_bonus = 0.0
            total_payout_sum = 0.0
            any_payout_total = False
            total_hi_warnings = 0
            flagged = 0
            for amb_id, a in agg.items():
                ap = approvals_by_amb.get(amb_id)
                ex = extras_by_amb.get(amb_id) or {}
                mileage_miles = round(float(ex.get("mileage_miles") or 0.0), 2)
                mileage_reimb = round(float(ex.get("mileage_reimbursement") or 0.0), 2)
                ext_mins = int(ex.get("extension_minutes") or 0)
                ext_pay = round(float(ex.get("extension_pay") or 0.0), 2)
                inc_ext_pay = round(float(ex.get("incremental_extension_pay") or 0.0), 2)
                expense_reimb = round(float(ex.get("expense_reimbursement") or 0.0), 2)
                ref_count = int(ex.get("qualified_referrals_count") or 0)
                ref_bonus = round(float(ex.get("referral_bonus") or 0.0), 2)
                hi_warnings = int(ex.get("high_hours_check_warnings") or 0)

                total_hours += a["hours"]
                if a["any_pay"]:
                    total_pay += a["pay"]
                    any_pay_total = True
                total_mileage_reimb += mileage_reimb
                total_ext_pay += ext_pay
                total_expense_reimb += expense_reimb
                total_ref_bonus += ref_bonus
                total_hi_warnings += hi_warnings

                extras_cash = inc_ext_pay + mileage_reimb + expense_reimb + ref_bonus
                if a["any_pay"] or extras_cash > 0.0:
                    row_payout = round(
                        (a["pay"] if a["any_pay"] else 0.0) + extras_cash, 2
                    )
                    total_payout_sum += row_payout
                    any_payout_total = True
                else:
                    row_payout = None

                flags: list[str] = []
                if a["missing_rate"] > 0:
                    flags.append("no_rate")
                if a["estimated_shifts"] > 0:
                    flags.append("unverified_hours")
                if hi_warnings > 0:
                    flags.append("high_hours_check")
                if a["geofence_mismatch_miles"] is not None:
                    flags.append("geofence_mismatch")
                if flags:
                    flagged += 1
                rows.append(
                    PayrollTimesheetRow(
                        ambassador_uuid=a["uuid"] or "",
                        name=a["name"],
                        email=a["email"],
                        phone=a["phone"],
                        shifts=a["shifts"],
                        hours=round(a["hours"], 2),
                        estimated_shifts=a["estimated_shifts"],
                        estimated_pay=round(a["pay"], 2) if a["any_pay"] else None,
                        shifts_missing_rate=a["missing_rate"],
                        flags=flags,
                        needs_review=bool(flags),
                        approved=ap is not None,
                        approved_at=ap.approved_at.isoformat() if ap else None,
                        paid_at=(
                            ap.paid_at.isoformat() if ap and ap.paid_at else None
                        ),
                        mileage_miles=mileage_miles,
                        mileage_reimbursement=mileage_reimb,
                        extension_minutes=ext_mins,
                        extension_pay=ext_pay,
                        expense_reimbursement=expense_reimb,
                        qualified_referrals_count=ref_count,
                        referral_bonus=ref_bonus,
                        high_hours_check_warnings=hi_warnings,
                        geofence_mismatch_miles=a["geofence_mismatch_miles"],
                        total_payout=row_payout,
                    )
                )
            # Flagged rows first (they need attention), then alphabetical.
            rows.sort(key=lambda r: (not r.needs_review, r.name.lower()))
            return PayrollTimesheet(
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                rows=rows,
                total_hours=round(total_hours, 2),
                total_estimated_pay=round(total_pay, 2) if any_pay_total else None,
                flagged_rows=flagged,
                total_mileage_reimbursement=round(total_mileage_reimb, 2),
                total_extension_pay=round(total_ext_pay, 2),
                total_expense_reimbursement=round(total_expense_reimb, 2),
                total_referral_bonus=round(total_ref_bonus, 2),
                total_payout=round(total_payout_sum, 2) if any_payout_total else None,
                total_high_hours_check_warnings=total_hi_warnings,
            )

        return await sync_to_async(_go)()


    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def payroll_timesheet_shifts(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        ambassador_uuid: str,
        tenant_id: strawberry.ID | None = None,
    ) -> list[PayrollShiftRow]:
        """The shifts behind one BA's timesheet row over [start_date, end_date]
        (inclusive, by event date) — same scope, clock join and rate join as
        `payroll_timesheet`, un-aggregated. Oldest first. Admins only, same
        as `payroll_timesheet` (it is that row's drill-down)."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go() -> list[PayrollShiftRow]:
            from ambassadors.models import AmbassadorEvent

            try:
                start = _date.fromisoformat(str(start_date))
                end = _date.fromisoformat(str(end_date))
            except (TypeError, ValueError):
                return []

            qs = AmbassadorEvent.objects.filter(
                ambassador__uuid=str(ambassador_uuid),
                is_approved=True,
                event__date__date__gte=start,
                event__date__date__lte=end,
            ).select_related("event", "event__tenant", "event__timezone", "event__request")
            if not is_admin:
                qs = qs.filter(event__tenant_id__in=(allowed or set()))
            elif resolved_tid is not None:
                qs = qs.filter(event__tenant_id=resolved_tid)
            bookings = list(qs.order_by("event__date", "id")[:500])
            return _shift_rows_for_bookings(bookings)

        return await sync_to_async(_go)()

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def payroll_timesheet_export(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        tenant_id: strawberry.ID | None = None,
    ) -> list[PayrollShiftRow]:
        """Every confirmed shift in [start_date, end_date] (inclusive, by
        event date), one row per BA per shift, with who worked it — the
        time-sheet CSV (name, phone, date, location, clock in/out, hours).

        Same scope, clock join and rate join as `payroll_timesheet`; a
        walk-up still pending in the Walk-ups queue is not on it, exactly as
        it isn't in the timesheet totals. Admins only (carries phones)."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        resolved_tid = None
        if tenant_id is not None:
            try:
                resolved_tid = resolve_id_to_int(tenant_id)
            except Exception:  # noqa: BLE001
                resolved_tid = None

        def _go() -> list[PayrollShiftRow]:
            from ambassadors.models import AmbassadorEvent

            try:
                start = _date.fromisoformat(str(start_date))
                end = _date.fromisoformat(str(end_date))
            except (TypeError, ValueError):
                return []

            qs = AmbassadorEvent.objects.filter(
                is_approved=True,
                ambassador__isnull=False,
                event__date__date__gte=start,
                event__date__date__lte=end,
            ).select_related(
                "event", "event__tenant", "event__timezone", "event__request", "ambassador__user"
            )
            if not is_admin:
                qs = qs.filter(event__tenant_id__in=(allowed or set()))
            elif resolved_tid is not None:
                qs = qs.filter(event__tenant_id=resolved_tid)
            bookings = list(qs.order_by("event__date", "id")[:5000])
            rows = _shift_rows_for_bookings(bookings, with_ambassador=True)
            rows.sort(
                key=lambda r: (r.date or "", (r.ambassador_name or "").lower(), r.clock_in_at or "")
            )
            return rows

        return await sync_to_async(_go)()


# --------------------------------------------------------------------------
# Close-out: approve hours → (record) pay
# --------------------------------------------------------------------------
def _compute_period_hours(tenant_id: int, start, end, amb_ids: set[int]) -> dict:
    """{ambassador_id: {"hours": float, "pay": float, "any": bool}} for a tenant
    over [start, end], restricted to `amb_ids`. Same clock+rate join as the
    timesheet — the authoritative snapshot stored at approval time."""
    from ambassadors.attendance_hours import (
        clock_facts,
        rate_map,
        scheduled_hours,
        worked_hours,
    )

    events = list(
        Event.objects.filter(
            tenant_id=tenant_id, date__date__gte=start, date__date__lte=end
        ).prefetch_related("ambassadors_events")[:5000]
    )
    event_ids = [e.id for e in events]
    facts = clock_facts(event_ids)
    rates = rate_map(event_ids)
    out = {aid: {"hours": 0.0, "pay": 0.0, "any": False} for aid in amb_ids}
    for ev in events:
        sched = scheduled_hours(
            getattr(ev, "start_time", None), getattr(ev, "end_time", None)
        )
        for ae in ev.ambassadors_events.all():
            if not ae.is_approved or ae.ambassador_id not in amb_ids:
                continue
            wh, _est = worked_hours(facts.get((ev.id, ae.ambassador_id)), sched)
            if wh is None:
                continue
            o = out[ae.ambassador_id]
            o["hours"] += wh
            rate = rates.get((ev.id, ae.ambassador_id))
            if rate is not None:
                o["pay"] += wh * rate
                o["any"] = True
    return out


@strawberry.input
class ApprovePayrollInput:
    start_date: str
    end_date: str
    tenant_id: strawberry.ID
    ambassador_uuids: list[strawberry.ID]
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class PayrollActionResponse:
    success: bool
    message: str
    count: int = 0
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class WingspanReconcileMatch:
    approval_uuid: str
    ambassador_uuid: str
    ambassador_email: str
    tenant_name: str
    payment_id: str
    amount: float
    expected_amount: float | None = None
    paid_at: str | None = None


@strawberry.type
class WingspanReconcileResult:
    success: bool
    connected: bool
    dry_run: bool
    checked_approvals: int = 0
    checked_payments: int = 0
    matched_count: int = 0
    updated_count: int = 0
    unmatched_approvals: int = 0
    matches: list[WingspanReconcileMatch] = strawberry.field(default_factory=list)
    message: str = ""


MAX_SHIFT_HOURLY_RATE = 500.0


@strawberry.type
class SetShiftPayrollRatePayload:
    """Result of setting or overriding a single shift's hourly payroll rate."""

    ok: bool
    event_uuid: str
    ambassador_uuid: str
    hourly_rate: float
    message: str = ""


def _validate_shift_hourly_rate(hourly_rate: float) -> Decimal:
    """Validate and normalize a shift hourly rate into a 2-decimal ``Decimal``.

    Rejects booleans, non-finite values (NaN / Inf), non-positive rates, and
    values above ``$500.00/hr`` (sanity cap against accidental typos).
    """
    if (
        isinstance(hourly_rate, bool)
        or not isinstance(hourly_rate, (int, float))
        or not math.isfinite(hourly_rate)
    ):
        raise GraphQLError("Hourly rate must be a finite number.")
    if hourly_rate <= 0:
        raise GraphQLError("Hourly rate must be greater than $0.")
    if hourly_rate > MAX_SHIFT_HOURLY_RATE:
        raise GraphQLError(
            f"Hourly rate cannot exceed ${MAX_SHIFT_HOURLY_RATE:.2f}."
        )
    rate_decimal = Decimal(f"{float(hourly_rate):.2f}")
    if rate_decimal <= Decimal("0"):
        raise GraphQLError("Hourly rate must be at least $0.01.")
    if rate_decimal > Decimal(f"{MAX_SHIFT_HOURLY_RATE:.2f}"):
        raise GraphQLError(
            f"Hourly rate cannot exceed ${MAX_SHIFT_HOURLY_RATE:.2f}."
        )
    return rate_decimal


def _parse_shift_uuid(raw_uuid: str, *, label: str) -> str:
    text = str(raw_uuid or "").strip()
    if not text:
        raise GraphQLError(f"{label} UUID is required.")
    try:
        return str(_uuid.UUID(text))
    except (TypeError, ValueError) as exc:
        raise GraphQLError(f"Invalid {label.lower()} UUID.") from exc


def _set_shift_payroll_rate_sync(
    *,
    event_uuid: str,
    ambassador_uuid: str,
    rate_decimal: Decimal,
    actor_user=None,
) -> dict:
    """Persist an hourly rate for ``(event, ambassador)`` with zero migrations.

    ``ambassadors.attendance_hours.rate_map`` and ``events.pnl.event_pnl_rows``
    read the booked hourly rate from ``AmbassadorJob.rate.amount`` (latest
    ``AmbassadorJob`` by ``created_at`` wins). This helper:
      1. Finds or creates a tenant-scoped ``Hourly`` ``RateType`` and a
         ``Rate`` matching ``rate_decimal`` (never mutates a shared ``Rate``
         row in-place, so other shifts are unaffected).
      2. If one or more ``AmbassadorJob`` rows already exist for
         ``(event, ambassador)``, re-points every matching row to ``rate_obj``.
      3. Otherwise (e.g., walk-up shift with an ``AmbassadorEvent`` but no
         ``Job``/``AmbassadorJob``), finds an existing non-deleted ``Job`` on
         the event or creates a minimal linked ``Job`` with all ``NOT NULL``
         columns satisfied, then creates an ``Accepted`` ``AmbassadorJob``
         pointing to ``rate_obj``.
    """
    from django.contrib.auth import get_user_model

    from ambassadors.models import Ambassador
    from jobs.models import AmbassadorJob, Job, JobTitle, Rate, RateType, Status

    UserModel = get_user_model()

    with transaction.atomic():
        event = (
            Event.objects.select_for_update(of=("self",))
            .select_related("tenant", "created_by")
            .filter(uuid=event_uuid)
            .first()
        )
        if event is None:
            raise GraphQLError("Event not found.")
        tenant = event.tenant
        if tenant is None:
            raise GraphQLError("Event has no tenant.")

        ambassador = (
            Ambassador.objects.select_related("user", "created_by")
            .filter(uuid=ambassador_uuid)
            .first()
        )
        if ambassador is None:
            raise GraphQLError("Ambassador not found.")

        actor = None
        actor_pk = getattr(actor_user, "pk", None)
        if actor_pk is not None:
            actor = UserModel.objects.filter(pk=actor_pk).first()
        if actor is None:
            actor_email = (getattr(actor_user, "email", "") or "").strip()
            if actor_email:
                actor = UserModel.objects.filter(email__iexact=actor_email).first()
        if actor is None and getattr(event, "created_by_id", None):
            actor = event.created_by
        if actor is None and getattr(ambassador, "user_id", None):
            actor = ambassador.user
        if actor is None and getattr(ambassador, "created_by_id", None):
            actor = ambassador.created_by
        if actor is None:
            raise GraphQLError(
                "Unable to resolve actor user for shift rate update."
            )

        rate_type = (
            RateType.objects.filter(tenant=tenant, name__iexact="hourly")
            .order_by("id")
            .first()
            or RateType.objects.create(
                name="Hourly",
                tenant=tenant,
                created_by=actor,
                updated_by=actor,
            )
        )
        rate_obj = (
            Rate.objects.filter(
                tenant=tenant,
                rate_type=rate_type,
                amount=rate_decimal,
            )
            .order_by("id")
            .first()
        )
        if rate_obj is None:
            rate_obj = Rate.objects.create(
                tenant=tenant,
                rate_type=rate_type,
                amount=rate_decimal,
                created_by=actor,
                updated_by=actor,
            )

        existing_ajs = list(
            AmbassadorJob.objects.select_related("job", "rate")
            .filter(job__event_id=event.id, ambassador_id=ambassador.id)
            .order_by("created_at", "id")
        )
        if existing_ajs:
            for aj in existing_ajs:
                aj.rate = rate_obj
                aj.updated_by = actor
                aj.save(update_fields=["rate", "updated_by", "updated_at"])
                if aj.job is not None and aj.job.rate_id is None:
                    aj.job.rate = rate_obj
                    aj.job.updated_by = actor
                    aj.job.save(update_fields=["rate", "updated_by", "updated_at"])
            action = "updated"
        else:
            job = (
                Job.objects.filter(event=event, deleted_at__isnull=True)
                .order_by("id")
                .first()
            )
            if job is None:
                job_title = (
                    JobTitle.objects.filter(tenant=tenant)
                    .order_by("id")
                    .first()
                    or JobTitle.objects.create(
                        name="Brand Ambassador",
                        tenant=tenant,
                        created_by=actor,
                        updated_by=actor,
                    )
                )
                job = Job.objects.create(
                    event=event,
                    tenant=tenant,
                    job_title=job_title,
                    rate=rate_obj,
                    name=event.name or "Activation Shift",
                    description=(getattr(event, "notes", None) or ""),
                    address=(getattr(event, "address", None) or "")[:255],
                    start_date=(
                        getattr(event, "start_time", None)
                        or getattr(event, "date", None)
                    ),
                    end_date=getattr(event, "end_time", None),
                    hourly_rate=rate_decimal,
                    lifecycle_status=Job.STATUS_FILLED,
                    public=False,
                    favorites_only=True,
                    created_by=actor,
                    updated_by=actor,
                )
            elif job.rate_id is None:
                job.rate = rate_obj
                job.updated_by = actor
                job.save(update_fields=["rate", "updated_by", "updated_at"])

            status = (
                Status.objects.filter(
                    tenant=tenant, slug__in=("accepted", "approved")
                )
                .order_by("slug")
                .first()
                or Status.objects.filter(
                    tenant=tenant, name__iexact="accepted"
                )
                .order_by("id")
                .first()
                or Status.objects.create(
                    tenant=tenant,
                    name="Accepted",
                    slug="accepted",
                    created_by=actor,
                    updated_by=actor,
                )
            )
            AmbassadorJob.objects.create(
                tenant=tenant,
                ambassador=ambassador,
                job=job,
                status=status,
                rate=rate_obj,
                appear_as_rfp=False,
                created_by=actor,
                updated_by=actor,
            )
            action = "created"

    logger.info(
        "set_shift_payroll_rate: actor=%s event_id=%s ambassador_id=%s rate=%s action=%s",
        getattr(actor, "id", None),
        event.id,
        ambassador.id,
        rate_decimal,
        action,
    )
    return {
        "ok": True,
        "event_uuid": str(event.uuid),
        "ambassador_uuid": str(ambassador.uuid),
        "hourly_rate": float(rate_decimal),
        "message": f"Shift hourly rate {action}: ${rate_decimal:.2f}/hr.",
    }


def _parse_wingspan_pay_date(raw: str | None) -> tuple[_date | None, datetime | None]:
    """Parse a Wingspan ``payDate`` / ``createdAt`` string into (date, aware UTC datetime)."""
    if not raw or not str(raw).strip():
        return None, None
    text = str(raw).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt_tz.utc)
        return dt.date(), dt
    except ValueError:
        pass
    try:
        d = _date.fromisoformat(text[:10])
        return d, datetime(d.year, d.month, d.day, tzinfo=_dt_tz.utc)
    except ValueError:
        return None, None


async def reconcile_wingspan_payroll_approvals(
    start: _date,
    end: _date,
    dry_run: bool = False,
    *,
    amount_tolerance: float = WINGSPAN_RECONCILE_AMOUNT_TOLERANCE,
    pay_date_slack_days: int = WINGSPAN_RECONCILE_PAY_DATE_SLACK_DAYS,
) -> dict:
    """Reconcile paid Wingspan disbursements against approved-but-unpaid
    ``PayrollApproval`` rows over ``[start, end]``.

    Reads Wingspan payments via ``wingspan.client`` (read-only), matches by
    normalized BA email + payout date window + amount tolerance, and stamps
    ``PayrollApproval.paid_at`` inside ``transaction.atomic()`` unless
    ``dry_run=True``.
    """
    from wingspan import client as ws_client

    if not ws_client.is_connected():
        return {
            "success": True,
            "connected": False,
            "dry_run": dry_run,
            "checked_approvals": 0,
            "checked_payments": 0,
            "matched_count": 0,
            "updated_count": 0,
            "unmatched_approvals": 0,
            "matches": [],
            "message": "Wingspan is not connected — set WINGSPAN_API_KEY to reconcile payouts.",
        }

    try:
        payments = await ws_client.list_payments(limit=200)
    except ws_client.WingspanAPIError as exc:
        logger.warning("Wingspan reconciliation fetch failed: %s", exc)
        return {
            "success": False,
            "connected": True,
            "dry_run": dry_run,
            "checked_approvals": 0,
            "checked_payments": 0,
            "matched_count": 0,
            "updated_count": 0,
            "unmatched_approvals": 0,
            "matches": [],
            "message": f"Wingspan API error: {exc}",
        }

    paid_payments: list[tuple[object, str, float, _date, datetime]] = []
    for p in payments:
        status = (getattr(p, "status", None) or "").strip().lower()
        if status not in _WINGSPAN_PAID_STATUSES:
            continue
        email = (getattr(p, "contractor_email", None) or "").strip().lower()
        amount = getattr(p, "amount", None)
        if not email or amount is None:
            continue
        pay_d, pay_dt = _parse_wingspan_pay_date(getattr(p, "pay_date", None))
        if pay_d is None or pay_dt is None:
            continue
        paid_payments.append((p, email, float(amount), pay_d, pay_dt))

    slack = timedelta(days=max(0, int(pay_date_slack_days)))
    tol = max(0.0, float(amount_tolerance))

    def _match_and_stamp() -> dict:
        from events.models import PayrollApproval

        approvals = list(
            PayrollApproval.objects.select_related(
                "ambassador", "ambassador__user", "tenant"
            )
            .filter(
                paid_at__isnull=True,
                period_start__lte=end,
                period_end__gte=start,
            )
            .order_by("period_start", "id")
        )

        # Group candidate paid Wingspan payouts by normalized email.
        payments_by_email: dict[str, list[tuple[int, object, float, _date, datetime]]] = (
            defaultdict(list)
        )
        for idx, (p, email, amt, pay_d, pay_dt) in enumerate(paid_payments):
            payments_by_email[email].append((idx, p, amt, pay_d, pay_dt))

        used_payment_indices: set[int] = set()
        matched_approval_ids: set[int] = set()
        matched_updates: list[tuple[int, datetime]] = []
        match_rows: list[dict] = []

        # Pass 1: 1-to-1 match per approval row (closest amount within tolerance).
        for ap in approvals:
            user = getattr(getattr(ap, "ambassador", None), "user", None)
            email = (getattr(user, "email", None) or "").strip().lower()
            if not email or email not in payments_by_email:
                continue
            expected = (
                float(ap.estimated_pay) if ap.estimated_pay is not None else None
            )
            if expected is None:
                continue
            win_start = ap.period_start
            win_end = ap.period_end + slack

            best_choice = None
            best_diff = tol + 1.0
            for idx, p, amt, pay_d, pay_dt in payments_by_email[email]:
                if idx in used_payment_indices:
                    continue
                if not (win_start <= pay_d <= win_end):
                    continue
                diff = abs(amt - expected)
                if diff <= tol and diff < best_diff:
                    best_diff = diff
                    best_choice = (idx, p, amt, pay_d, pay_dt)

            if best_choice is not None:
                idx, p, amt, _pay_d, pay_dt = best_choice
                used_payment_indices.add(idx)
                matched_approval_ids.add(ap.id)
                matched_updates.append((ap.id, pay_dt))
                match_rows.append(
                    {
                        "approval_uuid": str(ap.uuid),
                        "ambassador_uuid": str(getattr(ap.ambassador, "uuid", "")),
                        "ambassador_email": email,
                        "tenant_name": getattr(ap.tenant, "name", "") or "",
                        "payment_id": str(p.id),
                        "amount": round(amt, 2),
                        "expected_amount": round(expected, 2),
                        "paid_at": pay_dt.isoformat(),
                    }
                )

        # Pass 2: combined multi-tenant payout for same BA email + pay period.
        unmatched_groups: dict[tuple[str, _date, _date], list] = defaultdict(list)
        for ap in approvals:
            if ap.id in matched_approval_ids or ap.estimated_pay is None:
                continue
            user = getattr(getattr(ap, "ambassador", None), "user", None)
            email = (getattr(user, "email", None) or "").strip().lower()
            if email and email in payments_by_email:
                unmatched_groups[(email, ap.period_start, ap.period_end)].append(ap)

        for (email, p_start, p_end), group in unmatched_groups.items():
            if len(group) < 2:
                continue
            combined_expected = sum(float(ap.estimated_pay) for ap in group)
            win_start = p_start
            win_end = p_end + slack
            best_choice = None
            best_diff = tol + 1.0
            for idx, p, amt, pay_d, pay_dt in payments_by_email[email]:
                if idx in used_payment_indices:
                    continue
                if not (win_start <= pay_d <= win_end):
                    continue
                diff = abs(amt - combined_expected)
                if diff <= tol and diff < best_diff:
                    best_diff = diff
                    best_choice = (idx, p, amt, pay_d, pay_dt)

            if best_choice is not None:
                idx, p, amt, _pay_d, pay_dt = best_choice
                used_payment_indices.add(idx)
                for ap in group:
                    matched_approval_ids.add(ap.id)
                    matched_updates.append((ap.id, pay_dt))
                    match_rows.append(
                        {
                            "approval_uuid": str(ap.uuid),
                            "ambassador_uuid": str(getattr(ap.ambassador, "uuid", "")),
                            "ambassador_email": email,
                            "tenant_name": getattr(ap.tenant, "name", "") or "",
                            "payment_id": str(p.id),
                            "amount": round(amt, 2),
                            "expected_amount": round(float(ap.estimated_pay), 2),
                            "paid_at": pay_dt.isoformat(),
                        }
                    )

        updated_count = 0
        if not dry_run and matched_updates:
            with transaction.atomic():
                for ap_id, pay_dt in matched_updates:
                    updated_count += PayrollApproval.objects.filter(
                        id=ap_id, paid_at__isnull=True
                    ).update(paid_at=pay_dt)

        verb = "Would mark" if dry_run else "Marked"
        count_display = len(matched_updates) if dry_run else updated_count
        return {
            "success": True,
            "connected": True,
            "dry_run": dry_run,
            "checked_approvals": len(approvals),
            "checked_payments": len(paid_payments),
            "matched_count": len(matched_updates),
            "updated_count": updated_count,
            "unmatched_approvals": len(approvals) - len(matched_updates),
            "matches": match_rows,
            "message": (
                f"{verb} {count_display} payroll approval(s) paid from "
                f"{len(paid_payments)} Wingspan payout(s)."
            ),
        }

    return await sync_to_async(_match_and_stamp)()


@strawberry.type
class PayrollMutations:
    # Spark admins only (IsSparkAdminAccess, DB-backed). These sign off and
    # record pay for BA hours; the only screen that calls them is the
    # admin-only /timesheet page, and the timesheet read is already
    # admin-only (#1426). A client used to be able to approve, un-approve
    # or mark paid any BA's hours in their tenant.
    @relay.mutation(permission_classes=[IsSparkAdminAccess])
    async def approve_payroll_hours(
        self, info: strawberry.Info, input: ApprovePayrollInput
    ) -> PayrollActionResponse:
        """Sign off a set of BAs' worked hours for a pay period (snapshots the
        hours + estimated pay). Idempotent per (tenant, BA, period)."""
        return await _payroll_action(info, input, kind="approve")

    @relay.mutation(permission_classes=[IsSparkAdminAccess])
    async def mark_payroll_paid(
        self, info: strawberry.Info, input: ApprovePayrollInput
    ) -> PayrollActionResponse:
        """Record that an already-approved payroll set was PAID (in Wingspan —
        Spark never moves money). Stamps ``paid_at``; only affects approved rows."""
        return await _payroll_action(info, input, kind="paid")

    @relay.mutation(permission_classes=[IsSparkAdminAccess])
    async def unapprove_payroll_hours(
        self, info: strawberry.Info, input: ApprovePayrollInput
    ) -> PayrollActionResponse:
        """Undo a sign-off (removes the approval rows for the period)."""
        return await _payroll_action(info, input, kind="unapprove")

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def reconcile_wingspan_payroll_approvals(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        dry_run: bool = False,
    ) -> WingspanReconcileResult:
        """Reconcile paid Wingspan disbursements against approved-but-unpaid
        ``PayrollApproval`` rows over ``[startDate, endDate]``. Staff only."""
        try:
            start = _date.fromisoformat(str(start_date))
            end = _date.fromisoformat(str(end_date))
        except (TypeError, ValueError):
            return WingspanReconcileResult(
                success=False,
                connected=False,
                dry_run=bool(dry_run),
                message="Invalid startDate or endDate (expected YYYY-MM-DD).",
            )
        if end < start:
            return WingspanReconcileResult(
                success=False,
                connected=False,
                dry_run=bool(dry_run),
                message="endDate must be on or after startDate.",
            )

        res = await reconcile_wingspan_payroll_approvals(
            start, end, dry_run=bool(dry_run)
        )
        return WingspanReconcileResult(
            success=res["success"],
            connected=res["connected"],
            dry_run=res["dry_run"],
            checked_approvals=res["checked_approvals"],
            checked_payments=res["checked_payments"],
            matched_count=res["matched_count"],
            updated_count=res["updated_count"],
            unmatched_approvals=res["unmatched_approvals"],
            matches=[WingspanReconcileMatch(**m) for m in res["matches"]],
            message=res["message"],
        )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def set_shift_payroll_rate(
        self,
        info: strawberry.Info,
        event_uuid: str,
        ambassador_uuid: str,
        hourly_rate: float,
    ) -> SetShiftPayrollRatePayload:
        """Set or override the booked hourly payroll rate for one
        ``(event, ambassador)`` shift. Ignite staff/admin only.

        Updates any existing ``AmbassadorJob`` rows for the pair (or creates a
        minimal linked ``Job`` + ``AmbassadorJob`` for walk-up shifts) so
        subsequent ``payrollTimesheet`` / ``payrollTimesheetShifts`` reads pick
        up the rate immediately and clear ``no_rate`` warnings.
        """
        from utils.db import run_offthread

        request = getattr(getattr(info, "context", None), "request", None)
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            raise GraphQLError("Only Ignite admins have access to this.")
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            raise GraphQLError("Only Ignite admins have access to this.")

        rate_decimal = _validate_shift_hourly_rate(hourly_rate)
        clean_event_uuid = _parse_shift_uuid(event_uuid, label="Event")
        clean_amb_uuid = _parse_shift_uuid(ambassador_uuid, label="Ambassador")

        res = await run_offthread(
            _set_shift_payroll_rate_sync,
            event_uuid=clean_event_uuid,
            ambassador_uuid=clean_amb_uuid,
            rate_decimal=rate_decimal,
            actor_user=user,
        )
        return SetShiftPayrollRatePayload(
            ok=res["ok"],
            event_uuid=res["event_uuid"],
            ambassador_uuid=res["ambassador_uuid"],
            hourly_rate=res["hourly_rate"],
            message=res["message"],
        )


async def _payroll_action(
    info: strawberry.Info, input: "ApprovePayrollInput", *, kind: str
) -> PayrollActionResponse:
    from decimal import Decimal

    user = info.context.request.user
    is_admin, allowed = await _accessible_tenants(user)

    def _go():
        from ambassadors.models import Ambassador
        from events.models import PayrollApproval

        try:
            start = _date.fromisoformat(str(input.start_date))
            end = _date.fromisoformat(str(input.end_date))
            tid = resolve_id_to_int(input.tenant_id)
        except (TypeError, ValueError, Exception):  # noqa: BLE001
            return False, "Bad period or tenant.", 0
        if not is_admin and tid not in (allowed or set()):
            return False, "Not authorized for this client.", 0

        amb_pairs = list(
            Ambassador.objects.filter(
                uuid__in=[str(u) for u in (input.ambassador_uuids or [])]
            ).values_list("id", "uuid")
        )
        amb_ids = {aid for aid, _ in amb_pairs}
        if not amb_ids:
            return False, "No ambassadors selected.", 0

        if kind == "unapprove":
            n, _ = PayrollApproval.objects.filter(
                tenant_id=tid, period_start=start, period_end=end,
                ambassador_id__in=amb_ids,
            ).delete()
            return True, f"Removed sign-off for {n} BA(s).", n

        if kind == "paid":
            n = PayrollApproval.objects.filter(
                tenant_id=tid, period_start=start, period_end=end,
                ambassador_id__in=amb_ids, paid_at__isnull=True,
            ).update(paid_at=datetime.now(_dt_tz.utc))
            return True, f"Marked {n} BA(s) paid.", n

        # approve — snapshot hours + pay, atomic batch upsert.
        snap = _compute_period_hours(tid, start, end, amb_ids)
        count = 0
        with transaction.atomic():
            for aid in amb_ids:
                s = snap.get(aid, {"hours": 0.0, "pay": 0.0, "any": False})
                PayrollApproval.objects.update_or_create(
                    tenant_id=tid, ambassador_id=aid,
                    period_start=start, period_end=end,
                    defaults=dict(
                        hours=Decimal(str(round(s["hours"], 2))),
                        estimated_pay=(
                            Decimal(str(round(s["pay"], 2))) if s["any"] else None
                        ),
                        approved_by=user if getattr(user, "id", None) else None,
                    ),
                )
                count += 1
        return True, f"Approved {count} BA(s).", count

    ok, msg, count = await sync_to_async(_go)()
    return PayrollActionResponse(
        success=ok, message=msg, count=count,
        client_mutation_id=input.client_mutation_id,
    )
