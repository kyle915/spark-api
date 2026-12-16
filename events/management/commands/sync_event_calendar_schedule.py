"""Reconcile a brand's Spark schedule from its tab on Ignite's EVENT CALENDAR sheet.

Reads the target tab via Google Sheets grid data (so hidden rows, struck-through
rows, red cancelled fills, and cell notes are respected), normalizes addresses
and naming to Spark conventions, and runs a 4-pass per-date reconciliation
against the tenant's live ``Request`` / ``Event`` rows:

  Pass 1 — Keep existing same-day same-street activations (updating times only
           if unworked and re-timed on the sheet).
  Pass 2 — Update unworked same-day store swaps IN PLACE (preserving request/
           event IDs and any BA booking on that slot, resetting stale
           ``coordinates`` + ``EventMapPoint`` / ``RequestMapPoint``, and
           syncing any live ``Job`` address/times). Adopts matching orphan
           walk-in ``Event`` rows when present.
  Pass 3 — Create net-new approved ``Request`` + ``Event`` rows added on the
           sheet (never copying internal BA payroll/shipping notes from sheet
           column ``Notes`` into client-visible ``Request.notes``).
  Pass 4 — Soft-delete removed unworked, unbooked ``Request`` rows via
           ``events.request_soft_delete.soft_delete_request`` while strictly
           protecting every ``Event`` with ``Attendance`` punches,
           ``CustomRecap`` / ``Recap`` rows, or ``AmbassadorEvent`` bookings.

SAFE: DRY-RUN IS THE DEFAULT. Pass ``--apply`` to write.
"""

from __future__ import annotations

import datetime
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from ambassadors.checkin_web import (
    addresses_fuzzy_match,
    event_calendar_date,
)
from events.batch_requests import (
    _ensure_retailer_account,
    _local_datetime_to_utc,
)
from events.market import parse_address_geo
from events.models import (
    Event,
    EventMapPoint,
    EventStatus,
    EventType,
    Request,
    RequestDetail,
    RequestMapPoint,
    RequestStatus,
    RequestType,
    SchedulingStatus,
    TimeZone,
)
from events.request_soft_delete import soft_delete_request
from events.sheet_event_confirmations import _cell, parse_sheet_clock
from events.sheet_grid import (
    GridRow,
    build_header_index_map,
    is_ba_struck_through,
    read_sheet_grid,
    row_cancellation_reason,
)
from events.sheet_staffing import (
    EVENT_CALENDAR_SHEET_ID,
    _parse_day,
    _same_street_address,
    _street_name_tokens,
    _street_number,
)
from tenants.models import Tenant
from utils.sheets_mirror import suppress_sheet_mirror

User = get_user_model()

_TRAILING_COUNTRY_RE = re.compile(
    r"[\s,]+(?:united states(?: of america)?|u\.?\s*s\.?\s*a?\.?)\.?$",
    re.IGNORECASE,
)
_TIME_RANGE_SPLIT_RE = re.compile(r"\s*(?:-|–|—|\bto\b)\s*", re.IGNORECASE)
_HAS_AMPM_RE = re.compile(r"[ap]\.?m?\.?\s*$", re.IGNORECASE)


@dataclass
class SheetActivation:
    """One deduplicated activation parsed from the EVENT CALENDAR tab."""

    day: datetime.date
    start_clock: datetime.time
    end_clock: datetime.time
    account_name: str
    address: str
    name: str
    row_numbers: list[int] = field(default_factory=list)
    ba_names: list[str] = field(default_factory=list)

    @property
    def ba_count(self) -> int:
        return max(1, len(self.ba_names))


def _slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-") or "default"


def normalize_schedule_address(raw: str | None, *, default_state: str = "") -> str:
    """Tidy punctuation/country suffix and stamp ``default_state`` when state is omitted."""
    text = re.sub(r"\s+", " ", (raw or "").strip())
    if not text:
        return ""
    text = re.sub(
        r"([a-z])(Rd|St|Ave|Blvd|Dr|Hwy|Pkwy|Ln|Way|Ct|Cir)\b",
        r"\1 \2",
        text,
    )
    text = _TRAILING_COUNTRY_RE.sub("", text).strip(" ,")
    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r",\s*,+", ",", text)
    text = re.sub(r",\s*", ", ", text).strip(" ,")
    geo = parse_address_geo(text)
    if not geo.state_code and default_state.strip():
        text = f"{text}, {default_state.strip().upper()}"
    return text


def build_activation_name(
    *,
    tenant_name: str,
    account_name: str,
    address: str,
) -> str:
    """Format name like ``American Ice - Circle K Goodyear (315 N. Litchfield Rd.)``."""
    tenant_clean = (tenant_name or "").strip()
    account_clean = (account_name or "").strip()
    geo = parse_address_geo(address)
    city = (geo.city or "").strip()
    street = (address.split(",")[0] if address else "").strip()

    where_parts = [p for p in (account_clean, city) if p]
    where = " ".join(where_parts)
    if street and where:
        label = f"{where} ({street})"
    elif where:
        label = where
    else:
        label = street or "Activation"
    return f"{tenant_clean} - {label}" if tenant_clean else label


def parse_time_range(
    raw: str | None,
    *,
    end_raw: str | None = None,
    default_duration_hours: float = 3.0,
) -> tuple[datetime.time, datetime.time]:
    """Parse ``3–6 PM``, ``11–2 PM``, ``12–3 PM``, ``10a-1p``, or separate start/end clocks."""
    start_text = re.sub(r"\s+", " ", (raw or "").strip())
    end_text = re.sub(r"\s+", " ", (end_raw or "").strip())

    if start_text and not end_text:
        parts = _TIME_RANGE_SPLIT_RE.split(start_text, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            start_text, end_text = parts[0].strip(), parts[1].strip()

    if not start_text:
        return datetime.time(15, 0), datetime.time(18, 0)

    if end_text:
        end_clock = parse_sheet_clock(end_text)
        if not _HAS_AMPM_RE.search(start_text):
            end_ampm_match = _HAS_AMPM_RE.search(end_text)
            if end_ampm_match:
                end_meridiem = end_ampm_match.group(0).strip().lower()[0]
                hour_match = re.match(r"^(\d{1,2})", start_text)
                if hour_match:
                    raw_start_hour = int(hour_match.group(1))
                    if 1 <= raw_start_hour <= 12:
                        end_hour_12 = end_clock.hour % 12 or 12
                        if end_meridiem == "p":
                            # "12–3 PM" -> 12p..3p; "3–6 PM" -> 3p..6p; "11–2 PM" -> 11a..2p
                            if raw_start_hour == 12 or raw_start_hour < end_hour_12:
                                start_meridiem = "p"
                            else:
                                start_meridiem = "a"
                        else:
                            start_meridiem = "a"
                        start_text = f"{start_text}{start_meridiem}"
        start_clock = parse_sheet_clock(start_text)
        return start_clock, end_clock

    start_clock = parse_sheet_clock(start_text)
    end_dt = datetime.datetime.combine(
        datetime.date(2000, 1, 1), start_clock
    ) + datetime.timedelta(hours=max(0.5, float(default_duration_hours or 3.0)))
    return start_clock, end_dt.time()


def _dedup_place_key(address: str, account_name: str) -> str:
    num = _street_number(address)
    tokens = sorted(_street_name_tokens(address))
    if num and tokens:
        return f"{num}:{' '.join(tokens)}"
    return re.sub(r"[^a-z0-9]+", "", f"{account_name} {address}".lower())


def parse_calendar_grid_rows(
    grid_rows: list[GridRow],
    *,
    tenant_name: str,
    default_state: str = "",
    default_duration_hours: float = 3.0,
    today: datetime.date | None = None,
    exclude_rows: set[int] | None = None,
    check_red_bg: bool = True,
) -> tuple[list[SheetActivation], list[str]]:
    """Parse active activations from grid rows, skipping visually cancelled rows."""
    if not grid_rows:
        return [], []
    today = today or timezone.localdate()
    excluded = exclude_rows or set()

    header = [str(h or "").strip() for h in grid_rows[0].values]
    header_index = build_header_index_map(header)
    activations: list[SheetActivation] = []
    by_key: dict[tuple[datetime.date, datetime.time, str], SheetActivation] = {}
    skipped_logs: list[str] = []

    carried_activation: SheetActivation | None = None
    for gr in grid_rows[1:]:
        if not any(str(v or "").strip() for v in gr.values):
            carried_activation = None
            continue

        if gr.row_number in excluded:
            skipped_logs.append(f"SKIP row {gr.row_number}: excluded via --exclude-rows")
            carried_activation = None
            continue

        cancel_reason = row_cancellation_reason(
            gr, header_index, check_red_bg=check_red_bg
        )
        if cancel_reason:
            skipped_logs.append(
                f"SKIP row {gr.row_number}: cancelled on sheet ({cancel_reason})"
            )
            carried_activation = None
            continue

        cells = list(gr.values) + [""] * max(0, len(header) - len(gr.values))
        mapping = {h: cells[i] for i, h in enumerate(header) if h}

        date_raw = _cell(mapping, "Date")
        account_raw = _cell(mapping, "Account Name", "Store Name", "EVENT", "Account")
        addr_raw = _cell(mapping, "Account Address", "Address")
        time_raw = _cell(mapping, "Time Scheduled", "Start Time", "Time")
        end_raw = _cell(mapping, "End Time")
        ba_name = (
            ""
            if is_ba_struck_through(gr, header_index)
            else _cell(mapping, "BA Name", "Confirmed BA Name")
        )

        # Multi-BA continuation row under the same activation.
        if not date_raw and not addr_raw and ba_name and carried_activation is not None:
            carried_activation.row_numbers.append(gr.row_number)
            if ba_name not in carried_activation.ba_names:
                carried_activation.ba_names.append(ba_name)
            continue

        day = _parse_day(date_raw, today)
        if day is None:
            skipped_logs.append(
                f"SKIP row {gr.row_number}: unreadable date {date_raw!r}"
            )
            carried_activation = None
            continue

        address = normalize_schedule_address(addr_raw, default_state=default_state)
        if not address:
            skipped_logs.append(f"SKIP row {gr.row_number}: missing address")
            carried_activation = None
            continue

        try:
            start_clock, end_clock = parse_time_range(
                time_raw,
                end_raw=end_raw,
                default_duration_hours=default_duration_hours,
            )
        except ValueError as exc:
            skipped_logs.append(f"SKIP row {gr.row_number}: {exc}")
            carried_activation = None
            continue

        key = (day, start_clock, _dedup_place_key(address, account_raw))
        existing = by_key.get(key)
        if existing is not None:
            existing.row_numbers.append(gr.row_number)
            if ba_name and ba_name not in existing.ba_names:
                existing.ba_names.append(ba_name)
            carried_activation = existing
            continue

        name = build_activation_name(
            tenant_name=tenant_name,
            account_name=account_raw,
            address=address,
        )
        act = SheetActivation(
            day=day,
            start_clock=start_clock,
            end_clock=end_clock,
            account_name=account_raw,
            address=address,
            name=name,
            row_numbers=[gr.row_number],
            ba_names=[ba_name] if ba_name else [],
        )
        by_key[key] = act
        activations.append(act)
        carried_activation = act

    return activations, skipped_logs


def _places_match(addr_a: str | None, addr_b: str | None) -> bool:
    if _same_street_address(addr_a, addr_b):
        return True
    try:
        return bool(addresses_fuzzy_match(addr_a or "", addr_b or ""))
    except Exception:  # noqa: BLE001
        return False


def _to_utc_slot(
    day: datetime.date,
    start_clock: datetime.time,
    end_clock: datetime.time,
    tz: TimeZone,
) -> tuple[datetime.datetime, datetime.datetime, datetime.datetime]:
    local_date = datetime.datetime.combine(day, datetime.time.min)
    local_start = datetime.datetime.combine(day, start_clock)
    end_day = day + datetime.timedelta(days=1) if end_clock <= start_clock else day
    local_end = datetime.datetime.combine(end_day, end_clock)
    return (
        _local_datetime_to_utc(local_date, tz.offset, timezone_obj=tz),
        _local_datetime_to_utc(local_start, tz.offset, timezone_obj=tz),
        _local_datetime_to_utc(local_end, tz.offset, timezone_obj=tz),
    )


def _annotated_tenant_events(tenant_id: int):
    """Live events for ``tenant_id`` with worked/booked flags compiled via Exists."""
    from ambassadors.models import AmbassadorEvent, Attendance
    from recaps.models import CustomRecap, Recap

    return (
        Event.objects.filter(tenant_id=tenant_id)
        .exclude(request__deleted_at__isnull=False)
        .annotate(
            has_punches=Exists(Attendance.objects.filter(event_id=OuterRef("pk"))),
            has_custom_recap=Exists(CustomRecap.objects.filter(event_id=OuterRef("pk"))),
            has_legacy_recap=Exists(Recap.objects.filter(event_id=OuterRef("pk"))),
            has_bookings=Exists(AmbassadorEvent.objects.filter(event_id=OuterRef("pk"))),
        )
        .order_by("date", "id")
    )


def _is_event_worked(ev: Any) -> bool:
    return bool(
        getattr(ev, "has_punches", False)
        or getattr(ev, "has_custom_recap", False)
        or getattr(ev, "has_legacy_recap", False)
    )


def _default_notes_for_tenant(tenant_id: int) -> str:
    notes_list = [
        (n or "").strip()
        for n in Request.objects.filter(
            tenant_id=tenant_id, deleted_at__isnull=True
        ).values_list("notes", flat=True)
        if (n or "").strip()
    ]
    if not notes_list:
        return ""
    return Counter(notes_list).most_common(1)[0][0]


def reconcile_schedule_activations(
    *,
    tenant: Tenant,
    activations: list[SheetActivation],
    owner,
    tz: TimeZone,
    event_type: EventType,
    request_type: RequestType,
    approved_event_status: EventStatus,
    approved_request_status: RequestStatus,
    default_notes: str = "",
    from_date: datetime.date | None = None,
    apply: bool = False,
    log=print,
) -> dict[str, int]:
    """Run the 4-pass per-date reconciliation against Spark's DB."""
    from jobs.models import Job

    live_requests = list(
        Request.objects.filter(tenant_id=tenant.id, deleted_at__isnull=True).order_by(
            "date", "id"
        )
    )
    all_events = list(_annotated_tenant_events(tenant.id))

    events_by_request: dict[int, list[Event]] = {}
    orphans_by_day: dict[datetime.date, list[Event]] = {}
    for ev in all_events:
        if ev.request_id is None:
            ev_day = event_calendar_date(ev)
            if ev_day is not None:
                orphans_by_day.setdefault(ev_day, []).append(ev)
        else:
            events_by_request.setdefault(ev.request_id, []).append(ev)

    # Group live (Request, list[Event]) slots by calendar day.
    slots_by_day: dict[datetime.date, list[tuple[Request, list[Event]]]] = {}
    for req in live_requests:
        r_day = event_calendar_date(req)
        if r_day is None:
            continue
        slots_by_day.setdefault(r_day, []).append((req, events_by_request.get(req.id, [])))

    sheet_by_day: dict[datetime.date, list[SheetActivation]] = {}
    for act in activations:
        sheet_by_day.setdefault(act.day, []).append(act)

    all_days = sorted(set(slots_by_day.keys()) | set(sheet_by_day.keys()))
    if from_date is not None:
        all_days = [d for d in all_days if d >= from_date]

    counts = {
        "kept": 0,
        "updated": 0,
        "adopted": 0,
        "created": 0,
        "soft_deleted": 0,
        "protected": 0,
    }
    retailer_cache: dict[str, int | None] = {}

    def _retailer_id(name: str) -> int | None:
        clean = (name or "").strip()
        if not clean:
            return None
        key = clean.lower()
        if key not in retailer_cache:
            if apply:
                retailer_cache[key] = _ensure_retailer_account(
                    tenant.id, clean, None, owner
                )
            else:
                from events.models import Retailer

                retailer_cache[key] = (
                    Retailer.objects.filter(tenant_id=tenant.id, name__iexact=clean)
                    .order_by("id")
                    .values_list("id", flat=True)
                    .first()
                )
        return retailer_cache[key]

    def _sync_jobs(ev_id: int, new_name: str, new_address: str, st, et) -> None:
        Job.objects.filter(event_id=ev_id, deleted_at__isnull=True).update(
            name=new_name,
            address=new_address[:255],
            start_date=st,
            end_date=et,
            coordinates=None,
        )

    def _run_passes() -> None:
        for day in all_days:
            day_sheet = list(sheet_by_day.get(day, []))
            day_slots = list(slots_by_day.get(day, []))
            day_orphans = list(orphans_by_day.get(day, []))

            claimed_slot_idxs: set[int] = set()
            claimed_orphan_ids: set[int] = set()
            unmatched_sheet: list[SheetActivation] = []

            # ---- Pass 1: Keep matching store on same date ----
            for act in day_sheet:
                matched_idx = None
                for idx, (req, evs) in enumerate(day_slots):
                    if idx in claimed_slot_idxs:
                        continue
                    if _places_match(act.address, req.address) or any(
                        _places_match(act.address, ev.address) for ev in evs
                    ):
                        matched_idx = idx
                        break

                if matched_idx is None:
                    unmatched_sheet.append(act)
                    continue

                claimed_slot_idxs.add(matched_idx)
                req, evs = day_slots[matched_idx]
                slot_worked = any(_is_event_worked(ev) for ev in evs)
                utc_date, utc_start, utc_end = _to_utc_slot(
                    act.day, act.start_clock, act.end_clock, tz
                )
                req_addr_stale = not _places_match(act.address, req.address)
                time_changed = (
                    not slot_worked
                    and (req.start_time != utc_start or req.end_time != utc_end)
                )
                matching_orphan = next(
                    (
                        o
                        for o in day_orphans
                        if o.id not in claimed_orphan_ids
                        and _places_match(act.address, o.address)
                    ),
                    None,
                )
                if matching_orphan is not None:
                    claimed_orphan_ids.add(matching_orphan.id)
                    log(
                        f"  KEEP+LINK   {day.isoformat()} req={req.id} "
                        f"adopting orphan event={matching_orphan.id} ({act.address})"
                    )
                    if apply:
                        Event.objects.filter(
                            id=matching_orphan.id, request__isnull=True
                        ).update(request=req)

                if req_addr_stale:
                    log(
                        f"  KEEP+FIXREQ {day.isoformat()} req={req.id} "
                        f"({req.address!r} -> {act.address!r}, worked event kept intact)"
                    )
                    if apply:
                        ret_id = _retailer_id(act.account_name)
                        req.name = act.name
                        req.address = act.address
                        req.retailer_name = act.account_name or req.retailer_name
                        if ret_id:
                            req.retailer_id = ret_id
                        req.coordinates = []
                        req.updated_by = owner
                        req.save()
                        RequestMapPoint.objects.filter(request_id=req.id).delete()
                elif time_changed:
                    log(
                        f"  KEEP+RETIME {day.isoformat()} req={req.id} "
                        f"({req.address}) -> {act.start_clock:%H:%M}-{act.end_clock:%H:%M}"
                    )
                    if apply:
                        req.date = utc_date
                        req.start_time = utc_start
                        req.end_time = utc_end
                        req.updated_by = owner
                        req.save(update_fields=["date", "start_time", "end_time", "updated_by", "updated_at"])
                        for ev in evs:
                            ev.date = utc_date
                            ev.start_time = utc_start
                            ev.end_time = utc_end
                            ev.updated_by = owner
                            ev.save(update_fields=["date", "start_time", "end_time", "updated_by", "updated_at"])
                            _sync_jobs(ev.id, ev.name, ev.address, utc_start, utc_end)
                elif matching_orphan is None:
                    log(f"  KEEP        {day.isoformat()} req={req.id} ({req.address})")
                counts["kept"] += 1

            # ---- Pass 2: Same-day in-place store replacement (or walk-in adoption) ----
            still_unmatched: list[SheetActivation] = []
            for act in unmatched_sheet:
                utc_date, utc_start, utc_end = _to_utc_slot(
                    act.day, act.start_clock, act.end_clock, tz
                )
                ret_id = _retailer_id(act.account_name)

                # Check for a matching orphan walk-in Event on this day first.
                matching_orphan = next(
                    (
                        o
                        for o in day_orphans
                        if o.id not in claimed_orphan_ids
                        and _places_match(act.address, o.address)
                    ),
                    None,
                )

                # Find an unclaimed unworked live (Request, Event) slot on this day.
                target_idx = None
                for idx, (req, evs) in enumerate(day_slots):
                    if idx in claimed_slot_idxs:
                        continue
                    if any(_is_event_worked(ev) for ev in evs):
                        continue
                    if matching_orphan is not None and any(
                        getattr(ev, "has_bookings", False) for ev in evs
                    ):
                        continue
                    target_idx = idx
                    break

                if matching_orphan is not None and target_idx is not None:
                    claimed_slot_idxs.add(target_idx)
                    claimed_orphan_ids.add(matching_orphan.id)
                    req, evs = day_slots[target_idx]
                    log(
                        f"  ADOPT       {day.isoformat()} orphan event={matching_orphan.id} "
                        f"replacing req={req.id} ({req.address!r} -> {act.address!r})"
                    )
                    if apply:
                        if evs:
                            # Never hard-delete an Event (Job.event and sibling FKs use
                            # on_delete=RESTRICT, and Request.save() can auto-create a Job).
                            # Soft-delete the stale Request and create a clean approved Request
                            # that adopts the worked walk-in Event.
                            soft_delete_request(
                                req,
                                owner,
                                summary=f"Replaced per updated {tenant.name} schedule sheet",
                            )
                            RequestMapPoint.objects.filter(request_id=req.id).delete()
                            EventMapPoint.objects.filter(
                                event_id__in=[ev.id for ev in evs]
                            ).delete()
                            new_req = Request.objects.create(
                                tenant=tenant,
                                created_by=owner,
                                status=approved_request_status,
                                request_type=request_type,
                                timezone=tz,
                                name=act.name,
                                date=utc_date,
                                start_time=utc_start,
                                end_time=utc_end,
                                address=act.address,
                                retailer_name=act.account_name or None,
                                retailer_id=ret_id,
                                scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                                notes=default_notes or None,
                                coordinates=[],
                            )
                            RequestDetail.objects.create(
                                request=new_req,
                                tenant=tenant,
                                created_by=owner,
                                is_table_needed=False,
                            )
                            Event.objects.filter(
                                id=matching_orphan.id, request__isnull=True
                            ).update(request=new_req)
                        else:
                            req.name = act.name
                            req.address = act.address
                            req.retailer_name = act.account_name or req.retailer_name
                            if ret_id:
                                req.retailer_id = ret_id
                            req.date = utc_date
                            req.start_time = utc_start
                            req.end_time = utc_end
                            req.coordinates = []
                            req.updated_by = owner
                            req.save()
                            RequestMapPoint.objects.filter(request_id=req.id).delete()
                            Event.objects.filter(
                                id=matching_orphan.id, request__isnull=True
                            ).update(request=req)
                    counts["adopted"] += 1
                    continue

                if target_idx is not None:
                    claimed_slot_idxs.add(target_idx)
                    req, evs = day_slots[target_idx]
                    log(
                        f"  UPDATE      {day.isoformat()} req={req.id} "
                        f"({req.address!r} -> {act.address!r})"
                    )
                    if apply:
                        if evs:
                            # Update Event(s) BEFORE Request.save() so Request post_save
                            # (auto_create_pending_job_on_request_approval) sees the new store.
                            for ev in evs:
                                ev.name = act.name
                                ev.address = act.address
                                if ret_id:
                                    ev.retailer_id = ret_id
                                ev.date = utc_date
                                ev.start_time = utc_start
                                ev.end_time = utc_end
                                ev.coordinates = None
                                ev.updated_by = owner
                                ev.save()
                                EventMapPoint.objects.filter(event_id=ev.id).delete()
                        req.name = act.name
                        req.address = act.address
                        req.retailer_name = act.account_name or req.retailer_name
                        if ret_id:
                            req.retailer_id = ret_id
                        req.date = utc_date
                        req.start_time = utc_start
                        req.end_time = utc_end
                        req.coordinates = []
                        req.updated_by = owner
                        req.save()
                        RequestMapPoint.objects.filter(request_id=req.id).delete()
                        if evs:
                            for ev in evs:
                                _sync_jobs(ev.id, act.name, act.address, utc_start, utc_end)
                        else:
                            Event.objects.create(
                                tenant=tenant,
                                request=req,
                                event_type=event_type,
                                status=approved_event_status,
                                timezone=tz,
                                name=act.name,
                                date=utc_date,
                                start_time=utc_start,
                                end_time=utc_end,
                                address=act.address,
                                notes=default_notes or None,
                                coordinates=None,
                                retailer_id=req.retailer_id,
                                location_id=req.location_id,
                                state_id=req.state_id,
                                created_by=owner,
                            )
                    counts["updated"] += 1
                    continue

                still_unmatched.append(act)

            # ---- Pass 3: Create net-new shifts added on the sheet ----
            for act in still_unmatched:
                utc_date, utc_start, utc_end = _to_utc_slot(
                    act.day, act.start_clock, act.end_clock, tz
                )
                ret_id = _retailer_id(act.account_name)
                matching_orphan = next(
                    (
                        o
                        for o in day_orphans
                        if o.id not in claimed_orphan_ids
                        and _places_match(act.address, o.address)
                    ),
                    None,
                )
                if matching_orphan is not None:
                    claimed_orphan_ids.add(matching_orphan.id)
                    log(
                        f"  CREATE+ADOPT {day.isoformat()} {act.name!r} "
                        f"({act.address!r}, orphan event={matching_orphan.id})"
                    )
                else:
                    log(f"  CREATE      {day.isoformat()} {act.name!r} ({act.address!r})")
                if apply:
                    new_req = Request.objects.create(
                        tenant=tenant,
                        created_by=owner,
                        status=approved_request_status,
                        request_type=request_type,
                        timezone=tz,
                        name=act.name,
                        date=utc_date,
                        start_time=utc_start,
                        end_time=utc_end,
                        address=act.address,
                        retailer_name=act.account_name or None,
                        retailer_id=ret_id,
                        scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                        notes=default_notes or None,
                        ba_count=act.ba_count if act.ba_count > 1 else None,
                        coordinates=[],
                    )
                    RequestDetail.objects.create(
                        request=new_req,
                        tenant=tenant,
                        created_by=owner,
                        is_table_needed=False,
                    )
                    if matching_orphan is not None:
                        Event.objects.filter(
                            id=matching_orphan.id, request__isnull=True
                        ).update(request=new_req)
                    else:
                        Event.objects.create(
                            tenant=tenant,
                            request=new_req,
                            event_type=event_type,
                            status=approved_event_status,
                            timezone=tz,
                            name=act.name,
                            date=utc_date,
                            start_time=utc_start,
                            end_time=utc_end,
                            address=act.address,
                            notes=default_notes or None,
                            coordinates=None,
                            retailer_id=new_req.retailer_id,
                            location_id=new_req.location_id,
                            state_id=new_req.state_id,
                            created_by=owner,
                        )
                counts["created"] += 1

            # ---- Pass 4: Soft-delete removed unworked/unbooked shifts ----
            for idx, (req, evs) in enumerate(day_slots):
                if idx in claimed_slot_idxs:
                    continue
                is_protected = any(
                    _is_event_worked(ev) or getattr(ev, "has_bookings", False)
                    for ev in evs
                )
                if is_protected:
                    log(
                        f"  PROTECTED   {day.isoformat()} req={req.id} "
                        f"({req.address!r}) — worked or booked, left untouched"
                    )
                    counts["protected"] += 1
                    continue
                log(
                    f"  SOFT_DELETE {day.isoformat()} req={req.id} "
                    f"({req.address!r}) — removed/cancelled on sheet"
                )
                if apply:
                    soft_delete_request(
                        req,
                        owner,
                        summary=f"Removed per updated {tenant.name} schedule sheet",
                    )
                    RequestMapPoint.objects.filter(request_id=req.id).delete()
                    if evs:
                        EventMapPoint.objects.filter(
                            event_id__in=[ev.id for ev in evs]
                        ).delete()
                counts["soft_deleted"] += 1

    if apply:
        with suppress_sheet_mirror(), transaction.atomic():
            _run_passes()
    else:
        _run_passes()

    return counts


class Command(BaseCommand):
    help = (
        "Reconcile a brand's Spark schedule from its EVENT CALENDAR Google Sheet "
        "tab. Dry-run by default; pass --apply to write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant-slug",
            required=True,
            help="Tenant slug (e.g. american-ice).",
        )
        parser.add_argument(
            "--sheet-id",
            default=EVENT_CALENDAR_SHEET_ID,
            help="Google Spreadsheet ID (default: Ignite EVENT CALENDAR).",
        )
        parser.add_argument(
            "--tab-gid",
            type=int,
            required=True,
            help="Worksheet numeric gid inside the spreadsheet.",
        )
        parser.add_argument(
            "--default-state",
            default="AZ",
            help="2-letter US state appended to addresses lacking a state code.",
        )
        parser.add_argument(
            "--timezone-code",
            default="MST",
            help="TimeZone code in Spark's TimeZones table (default: MST).",
        )
        parser.add_argument(
            "--default-duration-hours",
            type=float,
            default=3.0,
            help="Fallback shift length when a row has only a start time.",
        )
        parser.add_argument(
            "--owner-email",
            default="kyle@igniteproductions.co",
            help="Actor user email for created_by / updated_by / audit log.",
        )
        parser.add_argument(
            "--from-date",
            default="",
            help="Optional YYYY-MM-DD lower bound; defaults to reconciling all dates (protecting worked events).",
        )
        parser.add_argument(
            "--exclude-rows",
            default="",
            help="Optional comma-separated 1-based sheet row numbers to skip.",
        )
        parser.add_argument(
            "--no-red-bg-skip",
            action="store_true",
            help="Do not treat red-filled cells as cancelled rows.",
        )
        parser.add_argument(
            "--before",
            default="",
            help="Optional ISO-8601 UTC cutoff timestamp; skip cleanly once past it.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply DB updates. Without --apply this command is read-only.",
        )

    def handle(self, *args, **opts):
        from utils.torch_public_form_sheet import _service

        before_raw = (opts.get("before") or "").strip()
        if before_raw:
            cutoff = datetime.datetime.fromisoformat(
                before_raw.replace("Z", "+00:00")
            )
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=datetime.timezone.utc)
            if timezone.now() >= cutoff:
                self.stdout.write(
                    f"Skipping sync_event_calendar_schedule: past --before cutoff {before_raw}."
                )
                return

        apply = bool(opts.get("apply"))
        slug = (opts["tenant_slug"] or "").strip()
        sheet_id = (opts["sheet_id"] or EVENT_CALENDAR_SHEET_ID).strip()
        tab_gid = int(opts["tab_gid"])
        default_state = (opts.get("default_state") or "").strip().upper()
        tz_code = (opts.get("timezone_code") or "MST").strip()
        duration = float(opts.get("default_duration_hours") or 3.0)
        check_red_bg = not bool(opts.get("no_red_bg_skip"))

        from_date: datetime.date | None = None
        if (opts.get("from_date") or "").strip():
            try:
                from_date = datetime.date.fromisoformat(opts["from_date"].strip())
            except ValueError as exc:
                raise CommandError(f"Invalid --from-date: {exc}") from exc

        exclude_rows: set[int] = set()
        raw_excl = (opts.get("exclude_rows") or "").strip()
        if raw_excl:
            for part in raw_excl.split(","):
                tok = part.strip()
                if not tok:
                    continue
                if not tok.isdigit():
                    raise CommandError(f"Invalid row number in --exclude-rows: {tok!r}")
                exclude_rows.add(int(tok))

        tenant = (
            Tenant.objects.filter(slug=slug).order_by("id").first()
            or Tenant.objects.filter(request_url_name=slug).order_by("id").first()
        )
        if tenant is None:
            raise CommandError(f"Tenant not found for slug {slug!r}.")

        owner = (
            User.objects.filter(email__iexact=opts["owner_email"]).order_by("id").first()
        )
        if owner is None:
            raise CommandError(f"Owner user not found: {opts['owner_email']!r}")

        tz = TimeZone.objects.filter(code__iexact=tz_code).order_by("id").first()
        if tz is None:
            raise CommandError(f"TimeZone not found for code {tz_code!r}.")

        event_type = (
            EventType.objects.filter(tenant=tenant, name__iexact="Retail Sampling")
            .order_by("id")
            .first()
        )
        request_type = (
            RequestType.objects.filter(tenant=tenant, name__iexact="Retail Sampling")
            .order_by("id")
            .first()
        )
        approved_event_status = (
            EventStatus.objects.filter(tenant=tenant, slug="approved")
            .order_by("id")
            .first()
        )
        approved_request_status = (
            RequestStatus.objects.filter(tenant=tenant, slug="approved")
            .order_by("id")
            .first()
        )
        if not (event_type and request_type and approved_event_status and approved_request_status):
            if not apply:
                raise CommandError(
                    f"Tenant {tenant.slug} is missing Retail Sampling / approved setup rows."
                )
            event_type = event_type or EventType.objects.create(
                tenant=tenant,
                name="Retail Sampling",
                slug=_slugify("Retail Sampling"),
                is_default=not EventType.objects.filter(tenant=tenant).exists(),
                created_by=owner,
            )
            request_type = request_type or RequestType.objects.create(
                tenant=tenant,
                name="Retail Sampling",
                created_by=owner,
            )
            approved_event_status = approved_event_status or EventStatus.objects.create(
                tenant=tenant,
                slug="approved",
                name="Approved",
                created_by=owner,
            )
            approved_request_status = approved_request_status or RequestStatus.objects.create(
                tenant=tenant,
                slug="approved",
                name="Approved",
                created_by=owner,
            )

        svc = _service()
        if svc is None:
            raise CommandError("No Google Sheets credentials (ADC).")

        meta = (
            svc.spreadsheets()
            .get(spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)")
            .execute()
        )
        tab_title = None
        for sheet in meta.get("sheets") or []:
            props = sheet.get("properties") or {}
            if props.get("sheetId") == tab_gid:
                tab_title = props.get("title")
                break
        if not tab_title:
            raise CommandError(
                f"Tab gid={tab_gid} not found in spreadsheet {sheet_id}."
            )

        grid_rows = read_sheet_grid(
            svc, sheet_id=sheet_id, tab_title=tab_title, cell_range="A1:Z250"
        )
        activations, skipped_logs = parse_calendar_grid_rows(
            grid_rows,
            tenant_name=tenant.name,
            default_state=default_state,
            default_duration_hours=duration,
            exclude_rows=exclude_rows,
            check_red_bg=check_red_bg,
        )

        default_notes = _default_notes_for_tenant(tenant.id)
        w = self.stdout.write
        w(
            f"Sync EVENT CALENDAR · {tab_title} (gid={tab_gid}) -> "
            f"[{tenant.id}] {tenant.name} | mode={'APPLY' if apply else 'DRY-RUN'}"
        )
        w(f"  parsed active activations : {len(activations)}")
        for line in skipped_logs:
            w(f"  {line}")

        counts = reconcile_schedule_activations(
            tenant=tenant,
            activations=activations,
            owner=owner,
            tz=tz,
            event_type=event_type,
            request_type=request_type,
            approved_event_status=approved_event_status,
            approved_request_status=approved_request_status,
            default_notes=default_notes,
            from_date=from_date,
            apply=apply,
            log=w,
        )
        w(
            "SUMMARY "
            + " ".join(f"{k}={v}" for k, v in counts.items())
            + f" mode={'apply' if apply else 'dry_run'}"
        )
