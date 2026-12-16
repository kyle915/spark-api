"""Unit, SQL-compilation, and Postgres DB tests for EVENT CALENDAR schedule sync."""

from __future__ import annotations

from datetime import date, datetime, time, timezone as dt_timezone

import pytest

from events.management.commands.sync_event_calendar_schedule import (
    _annotated_tenant_events,
    build_activation_name,
    normalize_schedule_address,
    parse_calendar_grid_rows,
    parse_time_range,
    reconcile_schedule_activations,
)
from events.sheet_grid import (
    GridRow,
    build_header_index_map,
    format_grid_flags,
    is_ba_struck_through,
    is_red_cancelled_bg,
    parse_grid_response,
    row_cancellation_reason,
)
from events.sheet_staffing import parse_rows


HEADER = [
    "BRAND",
    "Date",
    "Account Name",
    "Time Scheduled",
    "Account Address",
    "IPAD Info",
    "BA Name",
    "BA Rate",
    "Email",
    "Cell Phone #",
    "Shirt Size",
    "BA Address",
    "RECAP",
    "PAID",
    "PAY AMOUNT",
    "Notes",
]


def _cell_json(val="", *, strike=False, bg=None, fg=None, note=""):
    out = {"formattedValue": val}
    if note:
        out["note"] = note
    eff = {}
    if bg is not None:
        eff["backgroundColor"] = bg
    tf = {}
    if strike:
        tf["strikethrough"] = True
    if fg is not None:
        tf["foregroundColor"] = fg
    if tf:
        eff["textFormat"] = tf
    if eff:
        out["effectiveFormat"] = eff
    return out


# ── Pure unit tests (run locally on SQLite via --noconftest) ────────


def test_parse_grid_response_and_cancellation_predicates():
    red_bg = {"red": 0.918, "green": 0.6, "blue": 0.6}  # #ea9999
    yellow_bg = {"red": 1.0, "green": 0.949, "blue": 0.8}  # #fff2cc
    orange_bg = {"red": 0.988, "green": 0.898, "blue": 0.804}  # #fce5cd
    green_bg = {"red": 0.851, "green": 0.918, "blue": 0.827}  # #d9ead3
    white_bg = {"red": 1.0, "green": 1.0, "blue": 1.0}

    assert is_red_cancelled_bg(red_bg) is True
    assert is_red_cancelled_bg({"red": 0.957, "green": 0.8, "blue": 0.8}) is True
    assert is_red_cancelled_bg(yellow_bg) is False
    assert is_red_cancelled_bg(orange_bg) is False
    assert is_red_cancelled_bg(green_bg) is False
    assert is_red_cancelled_bg(white_bg) is False

    resp = {
        "sheets": [
            {
                "data": [
                    {
                        "startRow": 0,
                        "rowMetadata": [
                            {},
                            {"hiddenByUser": True},
                            {},
                            {},
                            {},
                            {},
                        ],
                        "rowData": [
                            {"values": [_cell_json(h) for h in HEADER]},
                            {
                                "values": [
                                    _cell_json("American Ice"),
                                    _cell_json("11/18/26"),
                                    _cell_json("Circle K"),
                                    _cell_json("3–6 PM"),
                                    _cell_json("40900 N. Ironwood Dr., Queen Creek, AZ 85140"),
                                ]
                            },
                            {
                                "values": [
                                    _cell_json("American Ice"),
                                    _cell_json("12/23/26", strike=True),
                                    _cell_json("Circle K"),
                                    _cell_json("3–6 PM"),
                                    _cell_json("1501 W. Warner, Tempe, AZ 85284"),
                                ]
                            },
                            {
                                "values": [
                                    _cell_json("American Ice"),
                                    _cell_json("12/18/26", bg=red_bg),
                                    _cell_json("Circle K"),
                                    _cell_json("3–6 PM"),
                                    _cell_json("15535 W. McDowell Rd, Goodyear, AZ 85395", bg=red_bg),
                                ]
                            },
                            {
                                "values": [
                                    _cell_json("American Ice"),
                                    _cell_json("12/17/26", bg=yellow_bg),
                                    _cell_json("Circle K"),
                                    _cell_json("3–6 PM"),
                                    _cell_json("315 N. Litchfield Rd., Goodyear"),
                                    _cell_json(""),
                                    _cell_json("Dropped BA", strike=True),
                                ]
                            },
                            {
                                "values": [
                                    _cell_json("American Ice"),
                                    _cell_json("12/23/26", note="Cancelled by store"),
                                    _cell_json("Circle K"),
                                    _cell_json("3–6 PM"),
                                    _cell_json("1776 E. McCartney Rd., Casa Grande, AZ 85122"),
                                ]
                            },
                        ],
                    }
                ]
            }
        ]
    }
    rows = parse_grid_response(resp)
    assert len(rows) == 6
    hdr = build_header_index_map(rows[0].values)

    assert row_cancellation_reason(rows[1], hdr) == "hidden_by_user"
    assert row_cancellation_reason(rows[2], hdr) == "strikethrough"
    assert row_cancellation_reason(rows[3], hdr) == "red_fill"
    assert row_cancellation_reason(rows[3], hdr, check_red_bg=False) is None
    # BA struck through alone does NOT cancel the store event
    assert row_cancellation_reason(rows[4], hdr) is None
    assert is_ba_struck_through(rows[4], hdr) is True
    assert row_cancellation_reason(rows[5], hdr) == "cancelled_text"
    assert "hiddenByUser=True" in format_grid_flags(rows[1])
    assert "strike=[1]" in format_grid_flags(rows[2])
    assert "notes={1: 'Cancelled by store'}" in format_grid_flags(rows[5])


def test_time_range_address_normalization_and_naming():
    assert parse_time_range("3–6 PM") == (time(15, 0), time(18, 0))
    assert parse_time_range("12–3 PM") == (time(12, 0), time(15, 0))
    assert parse_time_range("11–2 PM") == (time(11, 0), time(14, 0))
    assert parse_time_range("10a-1p") == (time(10, 0), time(13, 0))
    assert parse_time_range("3:00 PM", end_raw="6:00 PM") == (time(15, 0), time(18, 0))

    assert (
        normalize_schedule_address("315 N. Litchfield Rd., Goodyear", default_state="AZ")
        == "315 N. Litchfield Rd., Goodyear, AZ"
    )
    assert (
        normalize_schedule_address("755 W Warner Rd, Gilbert, AZ 85233, USA", default_state="AZ")
        == "755 W Warner Rd, Gilbert, AZ 85233"
    )
    assert (
        normalize_schedule_address("1501 W. Warner , Tempe, AZ 85284", default_state="AZ")
        == "1501 W. Warner, Tempe, AZ 85284"
    )
    assert (
        normalize_schedule_address("5202 E. BaselineRd., Gilbert, AZ 85234", default_state="AZ")
        == "5202 E. Baseline Rd., Gilbert, AZ 85234"
    )
    from events.management.commands.sync_event_calendar_schedule import _places_match

    assert _places_match(
        normalize_schedule_address("5202 E. BaselineRd., Gilbert, AZ 85234", default_state="AZ"),
        "5202 E. Baseline Rd., Gilbert, AZ 85234",
    )

    assert (
        build_activation_name(
            tenant_name="American Ice",
            account_name="Circle K",
            address="315 N. Litchfield Rd., Goodyear, AZ",
        )
        == "American Ice - Circle K Goodyear (315 N. Litchfield Rd.)"
    )


def test_parse_calendar_grid_rows_skips_cancelled_and_groups_multi_ba():
    grid_rows = [
        GridRow(row_number=1, values=HEADER),
        GridRow(
            row_number=2,
            hidden_by_user=True,
            values=["American Ice", "11/18/26", "Circle K", "3–6 PM", "40900 N. Ironwood Dr., Queen Creek, AZ 85140"],
        ),
        GridRow(
            row_number=3,
            values=["American Ice", "12/17/26", "Circle K", "3–6 PM", "315 N. Litchfield Rd., Goodyear", "", "Devon Lopez", "$28", "", "", "", "", "", "", "", "flat $35 travel"],
        ),
        # Multi-BA continuation row belongs to row 3
        GridRow(
            row_number=4,
            values=["", "", "", "", "", "", "Second BA"],
        ),
        GridRow(
            row_number=5,
            values=["American Ice", "12/17/26", "Circle K", "3–6 PM", "2174 E. University, Tempe", "", "Marcella Puente"],
        ),
    ]
    acts, skipped = parse_calendar_grid_rows(
        grid_rows,
        tenant_name="American Ice",
        default_state="AZ",
        today=date(2026, 12, 15),
    )
    assert len(skipped) == 1 and "row 2" in skipped[0]
    assert len(acts) == 2
    assert acts[0].address == "315 N. Litchfield Rd., Goodyear, AZ"
    assert acts[0].name == "American Ice - Circle K Goodyear (315 N. Litchfield Rd.)"
    assert acts[0].ba_names == ["Devon Lopez", "Second BA"]
    assert acts[0].ba_count == 2
    assert acts[1].address == "2174 E. University, Tempe, AZ"


def test_sheet_staffing_parse_rows_skips_cancelled_and_struck_through_ba():
    from types import SimpleNamespace

    from events.sheet_staffing import MATCH_MATCHED, match_event

    values = [
        HEADER,
        ["American Ice", "12/17/26", "Circle K", "3–6 PM", "315 N. Litchfield Rd., Goodyear", "", "Devon Lopez"],
        ["American Ice", "12/23/26", "Circle K", "3–6 PM", "1501 W. Warner, Tempe, AZ 85284", "", "Brittini Albertsman"],
        ["American Ice", "12/23/26", "Circle K", "3–6 PM", "904 W. Broadway, Tempe", "", "Brittini Albertsman"],
        ["American Ice", "12/18/26", "Circle K", "3–6 PM", "755 W Warner Rd, Gilbert, AZ 85233", "", "Dropped BA"],
    ]
    grid_by_row = {
        2: GridRow(row_number=2, values=values[1]),
        3: GridRow(row_number=3, values=values[2], strikethrough_cols={1, 4}),
        4: GridRow(row_number=4, values=values[3]),
        5: GridRow(row_number=5, values=values[4], strikethrough_cols={6}),
    }
    parsed = parse_rows(
        values,
        sheet_id="1eNIuGiOqkLIwgF7al5LkGvwYtmNHrKoct4qu1UnYHMc",
        today=date(2026, 12, 15),
        fixed_tenant_id=39,
        brand_tenant_ids=lambda _: [],
        grid_rows_by_number=grid_by_row,
    )
    assert [(r.row_number, r.store_name, r.ba_name) for r in parsed] == [
        (2, "", "Devon Lopez"),
        (4, "", "Brittini Albertsman"),
    ]

    # Even if store_name carries a shared chain banner ("Circle K"), a street
    # match must stay unique rather than colliding with another same-day store.
    row_goodyear = parsed[0]
    row_goodyear.store_name = "Circle K"
    ev_mesa = SimpleNamespace(
        name="American Ice - Circle K Mesa (9230 E University Dr)",
        address="9230 E University Dr, Mesa, AZ 85207",
    )
    ev_goodyear = SimpleNamespace(
        name="American Ice - Circle K Goodyear (315 N. Litchfield Rd.)",
        address="315 N. Litchfield Rd., Goodyear, AZ",
    )
    assert match_event(row_goodyear, [ev_mesa, ev_goodyear]) == (
        ev_goodyear,
        MATCH_MATCHED,
    )


def test_orm_queries_compile_to_sql_cleanly():
    from events.models import Event

    sql, _ = _annotated_tenant_events(39).query.get_compiler("default").as_sql()
    low = sql.lower()
    assert "deleted_at" in low
    assert "attendance" in low
    assert "customrecap" in low or "custom_recap" in low

    staffing_qs = (
        Event.objects.filter(tenant_id=39)
        .exclude(request__deleted_at__isnull=False)
        .only("id", "name", "address", "date", "tenant_id")
    )
    staffing_sql, _ = staffing_qs.query.get_compiler("default").as_sql()
    assert "deleted_at" in staffing_sql.lower()


# ── Postgres DB integration tests (10-shard CI suite) ───────────────


@pytest.mark.django_db(transaction=True)
class TestReconcileEventCalendarSchedule:
    @pytest.fixture(autouse=True)
    def setup(self, db):
        from ambassadors.tests.base import AmbassadorsGraphQLTestCase
        from events.models import (
            EventStatus,
            EventType,
            Location,
            RequestStatus,
            RequestType,
            State,
            TimeZone,
        )

        self.h = AmbassadorsGraphQLTestCase()
        self.h.system_user = self.h.get_system_user()
        self.roles = self.h.setup_default_roles()
        self.owner = self.h.system_user
        self.tenant = self.h.create_tenant(name="American Ice")
        self.tz, _ = TimeZone.objects.get_or_create(
            code="MST", defaults={"name": "Mountain Standard Time", "offset": -420}
        )
        self.az, _ = State.objects.get_or_create(
            code="AZ", defaults={"name": "Arizona", "created_by": self.owner}
        )
        self.loc_surprise, _ = Location.objects.get_or_create(
            name="Surprise",
            state=self.az,
            defaults={"code": "SUR", "zip": "85374", "created_by": self.owner},
        )
        self.loc_goodyear, _ = Location.objects.get_or_create(
            name="Goodyear",
            state=self.az,
            defaults={"code": "GDY", "zip": "85395", "created_by": self.owner},
        )
        self.et, _ = EventType.objects.get_or_create(
            tenant=self.tenant,
            name="Retail Sampling",
            defaults={"slug": "retail-sampling", "created_by": self.owner},
        )
        self.rt, _ = RequestType.objects.get_or_create(
            tenant=self.tenant,
            name="Retail Sampling",
            defaults={"created_by": self.owner},
        )
        self.es, _ = EventStatus.objects.get_or_create(
            tenant=self.tenant,
            slug="approved",
            defaults={"name": "Approved", "created_by": self.owner},
        )
        self.rs, _ = RequestStatus.objects.get_or_create(
            tenant=self.tenant,
            slug="approved",
            defaults={"name": "Approved", "created_by": self.owner},
        )

    def _mk_slot(self, day: date, address: str, *, name: str = "Old Store", coords=None):
        from events.models import Event, EventMapPoint, Request, RequestMapPoint

        dt_day = datetime(day.year, day.month, day.day, 7, 0, tzinfo=dt_timezone.utc)
        st = datetime(day.year, day.month, day.day, 22, 0, tzinfo=dt_timezone.utc)
        et = datetime(day.year, day.month, day.day + 1, 1, 0, tzinfo=dt_timezone.utc)
        req = Request.objects.create(
            tenant=self.tenant,
            created_by=self.owner,
            status=self.rs,
            request_type=self.rt,
            timezone=self.tz,
            name=name,
            date=dt_day,
            start_time=st,
            end_time=et,
            address=address,
            retailer_name="Circle K",
            notes="Circle K Interception Station: ask 21+ and scan ID first.",
            coordinates=coords or [33.6, -112.4],
        )
        ev = Event.objects.create(
            tenant=self.tenant,
            request=req,
            event_type=self.et,
            status=self.es,
            timezone=self.tz,
            name=name,
            date=dt_day,
            start_time=st,
            end_time=et,
            address=address,
            coordinates=coords or [33.6, -112.4],
            created_by=self.owner,
        )
        EventMapPoint.objects.create(event=ev, lat=33.6, lng=-112.4, address_hash="old-ev")
        RequestMapPoint.objects.create(request=req, lat=33.6, lng=-112.4, address_hash="old-req")
        return req, ev

    def test_four_pass_reconciliation_updates_in_place_creates_and_protects_worked(self):
        from ambassadors.models import Attendance, Source
        from events.models import Event, EventMapPoint, Request, RequestMapPoint
        from jobs.models import Job, JobTitle

        # Day 1 (12/17): keep Mesa, swap Surprise -> Goodyear in place, add Tempe as net-new.
        req_keep, ev_keep = self._mk_slot(
            date(2026, 12, 17), "9230 E University Dr, Mesa, AZ 85207", name="Mesa Store"
        )
        req_swap, ev_swap = self._mk_slot(
            date(2026, 12, 17), "13908 W Bell Rd, Surprise, AZ 85374", name="Surprise Store"
        )
        jt = JobTitle.objects.create(tenant=self.tenant, name="BA", created_by=self.owner)
        job_swap = Job.objects.create(
            tenant=self.tenant,
            event=ev_swap,
            job_title=jt,
            name="Surprise Store",
            address="13908 W Bell Rd, Surprise, AZ 85374",
            coordinates=[33.6, -112.4],
            created_by=self.owner,
        )

        # Day 2 (12/18): one unworked removed store (soft-deleted) + one worked store (protected).
        req_remove, _ev_remove = self._mk_slot(
            date(2026, 12, 18), "15535 W. McDowell Rd, Goodyear, AZ 85395", name="Removed Store"
        )
        req_worked, ev_worked = self._mk_slot(
            date(2026, 12, 18), "41433 W. Honeycutt Rd., Maricopa, AZ 85138", name="Worked Store"
        )
        src, _ = Source.objects.get_or_create(
            name="clock_in", defaults={"created_by": self.owner}
        )
        ba_user = self.h.create_user(
            username="ba-ai@test.com",
            email="ba-ai@test.com",
            role=self.roles["ambassador"],
        )
        ba = self.h.create_ambassador(ba_user)
        Attendance.objects.create(
            ambassador=ba,
            event=ev_worked,
            source=src,
            clock_time=datetime(2026, 12, 18, 22, 0, tzinfo=dt_timezone.utc),
            created_by=self.owner,
        )

        grid_rows = [
            GridRow(row_number=1, values=HEADER),
            GridRow(
                row_number=2,
                values=["American Ice", "12/17/26", "Circle K", "3–6 PM", "9230 E University Dr, Mesa, AZ 85207"],
            ),
            GridRow(
                row_number=3,
                values=["American Ice", "12/17/26", "Circle K", "3–6 PM", "315 N. Litchfield Rd., Goodyear", "", "", "", "", "", "", "", "", "", "", "internal payroll note"],
            ),
            GridRow(
                row_number=4,
                values=["American Ice", "12/17/26", "Circle K", "3–6 PM", "2174 E. University, Tempe"],
            ),
        ]
        acts, _ = parse_calendar_grid_rows(
            grid_rows,
            tenant_name="American Ice",
            default_state="AZ",
            today=date(2026, 12, 15),
        )

        counts = reconcile_schedule_activations(
            tenant=self.tenant,
            activations=acts,
            owner=self.owner,
            tz=self.tz,
            event_type=self.et,
            request_type=self.rt,
            approved_event_status=self.es,
            approved_request_status=self.rs,
            default_notes="Circle K Interception Station: ask 21+ and scan ID first.",
            apply=True,
            log=lambda _msg: None,
        )
        assert counts == {
            "kept": 1,
            "updated": 1,
            "adopted": 0,
            "created": 1,
            "soft_deleted": 1,
            "protected": 1,
        }

        # Pass 1 kept Mesa and its pins intact.
        assert EventMapPoint.objects.filter(event_id=ev_keep.id).exists()

        # Pass 2 updated Surprise -> Goodyear in place, reset pins/coords, updated Job & Location.
        req_swap.refresh_from_db()
        ev_swap.refresh_from_db()
        job_swap.refresh_from_db()
        assert req_swap.address == "315 N. Litchfield Rd., Goodyear, AZ"
        assert req_swap.name == "American Ice - Circle K Goodyear (315 N. Litchfield Rd.)"
        assert req_swap.coordinates == []
        assert req_swap.location_id == self.loc_goodyear.id
        assert ev_swap.address == "315 N. Litchfield Rd., Goodyear, AZ"
        assert ev_swap.coordinates is None
        assert not EventMapPoint.objects.filter(event_id=ev_swap.id).exists()
        assert not RequestMapPoint.objects.filter(request_id=req_swap.id).exists()
        assert job_swap.address == "315 N. Litchfield Rd., Goodyear, AZ"
        assert job_swap.coordinates is None

        # Pass 3 created Tempe with clean standing notes (never payroll notes).
        created_req = Request.objects.get(
            tenant=self.tenant, address="2174 E. University, Tempe, AZ"
        )
        assert "payroll" not in (created_req.notes or "").lower()
        assert "Interception Station" in (created_req.notes or "")
        assert Event.objects.filter(request=created_req).exists()

        # Pass 4 soft-deleted unworked removed store and protected worked store.
        req_remove.refresh_from_db()
        req_worked.refresh_from_db()
        assert req_remove.deleted_at is not None
        assert req_worked.deleted_at is None

    def test_pass1_multi_event_request_repair_and_orphan_walkin_link(self):
        from ambassadors.models import Attendance, Source
        from events.models import Event, RequestMapPoint

        # Multi-event request (12/04 pattern): req has stale Scottsdale address,
        # evs[0] is unworked Scottsdale, evs[1] is worked Fountain Hills.
        req_fh, _ev_stale = self._mk_slot(
            date(2026, 12, 4), "8001 E. McDowell, Scottsdale, AZ 85257", name="Old Scottsdale"
        )
        ev_worked_fh = Event.objects.create(
            tenant=self.tenant,
            request=req_fh,
            event_type=self.et,
            status=self.es,
            timezone=self.tz,
            name="12/4 Fountain Hills",
            date=datetime(2026, 12, 4, 12, 0, tzinfo=dt_timezone.utc),
            address="17125 East Shea Boulevard, Fountain Hills, AZ 85268",
            created_by=self.owner,
        )
        src, _ = Source.objects.get_or_create(
            name="clock_in", defaults={"created_by": self.owner}
        )
        ba_user = self.h.create_user(
            username="ba-fh@test.com",
            email="ba-fh@test.com",
            role=self.roles["ambassador"],
        )
        ba = self.h.create_ambassador(ba_user)
        Attendance.objects.create(
            ambassador=ba,
            event=ev_worked_fh,
            source=src,
            clock_time=datetime(2026, 12, 4, 22, 0, tzinfo=dt_timezone.utc),
            created_by=self.owner,
        )

        # Matching request with an unlinked orphan walk-in event (12/10 pattern).
        req_dobson, _ev_dobson = self._mk_slot(
            date(2026, 12, 10), "3033 N. Dobson Rd., Chandler, AZ 85224", name="Dobson"
        )
        orphan_dobson = Event.objects.create(
            tenant=self.tenant,
            request=None,
            event_type=self.et,
            status=self.es,
            timezone=self.tz,
            name="12/10/2026 - 3033 N. Dobson Rd., Chandler, AZ 85224",
            date=datetime(2026, 12, 10, 12, 0, tzinfo=dt_timezone.utc),
            address="3033 N. Dobson Rd., Chandler, AZ 85224",
            created_by=self.owner,
        )

        grid_rows = [
            GridRow(row_number=1, values=HEADER),
            GridRow(
                row_number=2,
                values=["American Ice", "12/4/26", "Circle K", "3–6 PM", "17125 E. Shea Blvd., Fountain Hills"],
            ),
            GridRow(
                row_number=3,
                values=["American Ice", "12/10/26", "Circle K", "3–6 PM", "3033 N. Dobson Rd., Chandler, AZ 85224"],
            ),
        ]
        acts, _ = parse_calendar_grid_rows(
            grid_rows,
            tenant_name="American Ice",
            default_state="AZ",
            today=date(2026, 12, 15),
        )
        counts = reconcile_schedule_activations(
            tenant=self.tenant,
            activations=acts,
            owner=self.owner,
            tz=self.tz,
            event_type=self.et,
            request_type=self.rt,
            approved_event_status=self.es,
            approved_request_status=self.rs,
            apply=True,
            log=lambda _msg: None,
        )
        assert counts["kept"] == 2
        assert counts["created"] == 0

        req_fh.refresh_from_db()
        ev_worked_fh.refresh_from_db()
        assert req_fh.address == "17125 E. Shea Blvd., Fountain Hills, AZ"
        assert req_fh.name == "American Ice - Circle K Fountain Hills (17125 E. Shea Blvd.)"
        assert not RequestMapPoint.objects.filter(request_id=req_fh.id).exists()
        assert ev_worked_fh.address == "17125 East Shea Boulevard, Fountain Hills, AZ 85268"

        orphan_dobson.refresh_from_db()
        assert orphan_dobson.request_id == req_dobson.id

    def test_pass2_adopt_soft_deletes_evented_stale_request_without_restricted_error(self):
        from events.models import Event, EventMapPoint, Request, RequestMapPoint

        # 12/10 pattern: unworked evented Request at Phoenix + worked orphan walk-in
        # Event at Tempe. Adopting must soft-delete the stale Request and attach the
        # orphan onto a clean approved Request — never calling ev.delete() (which
        # would hit RestrictedError from auto-created Job.event).
        req_stale, ev_stale = self._mk_slot(
            date(2026, 12, 10), "18442 N. Tatum, Phoenix, AZ 85032", name="Old Phoenix"
        )
        orphan_tempe = Event.objects.create(
            tenant=self.tenant,
            request=None,
            event_type=self.et,
            status=self.es,
            timezone=self.tz,
            name="12/10/2026 - 1350 W. University Dr., Tempe, AZ 85281",
            date=datetime(2026, 12, 10, 12, 0, tzinfo=dt_timezone.utc),
            address="1350 W. University Dr., Tempe, AZ 85281",
            created_by=self.owner,
        )

        grid_rows = [
            GridRow(row_number=1, values=HEADER),
            GridRow(
                row_number=2,
                values=["American Ice", "12/10/26", "Circle K", "3–6 PM", "1350 W. University Dr., Tempe"],
            ),
        ]
        acts, _ = parse_calendar_grid_rows(
            grid_rows,
            tenant_name="American Ice",
            default_state="AZ",
            today=date(2026, 12, 15),
        )
        counts = reconcile_schedule_activations(
            tenant=self.tenant,
            activations=acts,
            owner=self.owner,
            tz=self.tz,
            event_type=self.et,
            request_type=self.rt,
            approved_event_status=self.es,
            approved_request_status=self.rs,
            apply=True,
            log=lambda _msg: None,
        )
        assert counts["adopted"] == 1
        assert counts["created"] == 0

        req_stale.refresh_from_db()
        assert req_stale.deleted_at is not None
        assert not RequestMapPoint.objects.filter(request_id=req_stale.id).exists()
        assert not EventMapPoint.objects.filter(event_id=ev_stale.id).exists()

        orphan_tempe.refresh_from_db()
        assert orphan_tempe.request_id is not None
        assert orphan_tempe.request_id != req_stale.id
        adopted_req = Request.objects.get(id=orphan_tempe.request_id)
        assert adopted_req.deleted_at is None
        assert adopted_req.address == "1350 W. University Dr., Tempe, AZ"
        assert adopted_req.name == "American Ice - Circle K Tempe (1350 W. University Dr.)"
