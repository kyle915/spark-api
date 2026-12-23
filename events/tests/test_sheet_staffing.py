"""The staffing-sheet reader: what it takes from a tab, how a row finds its
Spark event, and that it only ever mirrors.
"""

from __future__ import annotations

import io
import random
from datetime import date, datetime, timedelta, timezone as dt_timezone
from uuid import uuid4

import pytest
from django.core.management import CommandError, call_command
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from events import sheet_event_confirmations, sheet_staffing
from events.models import EventConfirmation, EventConfirmationSend, SheetShift
from events.sheet_grid import read_sheet_grid
from events.sheet_staffing import (
    MATCH_AMBIGUOUS,
    MATCH_MATCHED,
    MATCH_NO_EVENT,
    NEEDED_HEADERS,
    ParsedRow,
    Source,
    _read_rows,
    match_event,
    name_key,
    parse_rows,
    sync_sheet_staffing,
    waiting_for_checkin,
)
from events.tests.base import EventsGraphQLTestCase
from events.tests.fake_sheets import FakeSheets, TooManyRequests, cell

TODAY = date(2026, 11, 14)
SHEET = "sheet-under-test"

HEADER = [
    "State", "Day of Week", "Date", "Store Name", "Start Time", "End Time",
    "Address", "Brand", "Notes", "SKUs", "Confirmed BA Name ", "BA Rate",
    "Email", "Cell Phone #",
]


def _row(day="Nov 14", store="Plano Country Store", ba="Lashanda Beckwith",
         address="3205 Plano Rd, Bowling Green, KY 42104, USA"):
    return ["KY", "Saturday", day, store, "11a", "2p", address, "Famus Energy",
            "", "OG Luxe", ba, "$30", "ba@example.com", "12563358371"]


def _parse(values, fixed=7):
    return parse_rows(
        values, sheet_id=SHEET, today=TODAY, fixed_tenant_id=fixed,
        brand_tenant_ids=lambda brand: [],
    )


def test_reads_columns_by_header_name_and_keeps_only_staffed_rows_in_window():
    rows = _parse([
        HEADER,
        _row(),
        _row(ba=""),                       # nobody on it
        _row(day="Oct 2"),                 # weeks ago
        _row(day="not a date"),
        _row(day="11/20", store="Marathon", ba="Kayla Buis"),
    ])
    assert [(r.row_number, r.ba_name, r.day) for r in rows] == [
        (2, "Lashanda Beckwith", date(2026, 11, 14)),
        (6, "Kayla Buis", date(2026, 11, 20)),
    ]
    first = rows[0]
    assert (first.store_name, first.start_text, first.end_text) == (
        "Plano Country Store", "11a", "2p",
    )
    assert (first.rate, first.ba_phone, first.tenant_ids) == ("$30", "12563358371", [7])


def test_a_brand_column_routes_the_row_and_an_unknown_brand_drops_it():
    def brands(cell):
        if cell == "Famus Energy":
            return [3, 4]
        raise ValueError("unknown brand")

    values = [HEADER, _row(), _row()]
    values[2][7] = "Mystery Co"
    rows = parse_rows(values, sheet_id=SHEET, today=TODAY, fixed_tenant_id=None,
                      brand_tenant_ids=brands)
    assert [r.tenant_ids for r in rows] == [[3, 4]]


CALENDAR_HEADER = [
    "BRAND", "EVENT", "Date", "Time Scheduled", "Account Address",
    "Parking info / Notes from Store Manager", "Confirmed BA Name ", "BA Rate",
    "Email", "Cell Phone #",
]


def test_calendar_tabs_extra_ambassador_lines_belong_to_the_event_above():
    rows = _parse([
        CALENDAR_HEADER,
        ["Pivot", "Tailgate sampling", "11/14", "1p - 7:30p",
         "Hard Rock Stadium / 347 Don Shula Dr Suite 102, Miami Gardens, FL 33056",
         "", "Yoselin Gutierrez", "28/HR", "", "9545169300"],
        ["", "", "", "", "", "", "Paola Iturbide", "$150", "", "7244691476"],
        # A new event starts a new group: this line must not inherit above.
        ["Pivot", "Campus drop", "Sept 26", "9a - 11a", "1 Old St", "", "Old Timer", "", "", ""],
        ["", "", "", "", "", "", "", "", "", ""],
    ])
    assert [(r.ba_name, r.day, r.store_name, r.start_text) for r in rows] == [
        ("Yoselin Gutierrez", date(2026, 11, 14), "Tailgate sampling", "1p - 7:30p"),
        ("Paola Iturbide", date(2026, 11, 14), "Tailgate sampling", "1p - 7:30p"),
    ]
    assert rows[1].address.startswith("Hard Rock Stadium")


def test_a_house_number_is_found_wherever_it_sits_in_the_address():
    from events.sheet_staffing import _street_number

    assert _street_number("Hard Rock Stadium / 347 Don Shula Dr Suite 102, Miami Gardens, FL 33056") == "347"
    assert _street_number("Total Wine, 7400 Carson Blvd, Long Beach, CA 90808") == "7400"
    assert _street_number("3205 Plano Rd, Bowling Green, KY 42104") == "3205"
    assert _street_number("1315 N Elkhorn Rd") == "1315"
    assert _street_number("Golden Gate Golf Course") == ""
    assert _street_number("Suite #200, Miami FL 33056") == ""
    row = _parsed("Tailgate sampling", "Hard Rock Stadium / 347 Don Shula Dr Suite 102")
    stadium = _Event("Hard Rock Stadium", "347 Don Shula Drive, Miami Gardens, FL")
    assert match_event(row, [stadium]) == (stadium, MATCH_MATCHED)

    # Spark has only the venue's name; the sheet has "Venue, street address".
    row = _parsed("Francesca1993 Dry Sampling", "Total Wine, 7400 Carson Blvd, Long Beach, CA 90808")
    carson = _Event("11/13/2026 - Total Wine (Carson Blvd)", "Total Wine")
    other = _Event("11/13/2026 - Bevmo (Main St)", "Bevmo")
    assert match_event(row, [carson, other]) == (carson, MATCH_MATCHED)
    # Two Total Wine events that day: say so, don't pick one.
    second = _Event("11/13/2026 - Total Wine (Bellflower)", "Total Wine")
    assert match_event(row, [carson, second]) == (None, MATCH_AMBIGUOUS)


class _Event:
    def __init__(self, name, address):
        self.name, self.address = name, address


def _parsed(store, address):
    return ParsedRow(2, TODAY, "11a", "2p", store, address, "A B", "", "", "", [1])


def test_a_row_matches_on_the_place_not_just_the_day():
    plano = _Event("Plano Country Store · Retail Sampling", "3205 Plano Rd, Bowling Green")
    other = _Event("Marathon", "1315 Elkhorn Rd, Campbellsville")
    row = _parsed("Plano Country Store", "3205 Plano Rd, Bowling Green, KY")
    assert match_event(row, [plano, other]) == (plano, MATCH_MATCHED)
    # Same street number is enough when the names differ.
    renamed = _Event("Bowling Green demo", "3205 Plano Road")
    assert match_event(row, [renamed, other]) == (renamed, MATCH_MATCHED)
    assert match_event(row, [other]) == (None, MATCH_NO_EVENT)
    assert match_event(row, [plano, renamed]) == (None, MATCH_AMBIGUOUS)


def test_a_shared_house_number_on_a_different_street_is_not_a_match():
    """347 Don Shula Dr and 347 Main St are two buildings. The mirror used to
    pair them on the number alone and show the wrong event's staffing."""
    row = _parsed("Tailgate sampling", "347 Don Shula Dr, Miami Gardens, FL 33056")
    wrong_street = _Event("Corner Market", "347 Main St, Miami, FL 33101")
    assert match_event(row, [wrong_street]) == (None, MATCH_NO_EVENT)
    # The right street still matches however it is abbreviated, and the
    # same-number stranger no longer makes it ambiguous.
    right = _Event("Stadium demo", "347 North Don Shula Drive, Miami Gardens")
    assert match_event(row, [right, wrong_street]) == (right, MATCH_MATCHED)
    # A shared street TYPE or direction is not a shared street.
    row = _parsed("Demo", "1200 N Oak St, Dallas, TX")
    assert match_event(row, [_Event("Other", "1200 N Elm St, Dallas, TX")]) == (
        None, MATCH_NO_EVENT,
    )
    assert match_event(row, [_Event("Other", "1200 North Oak Street")])[1] == MATCH_MATCHED
    # A store name that agrees still matches when the street does not.
    row = _parsed("Plano Country Store", "3205 Plano Rd, Bowling Green, KY")
    moved = _Event("Plano Country Store", "3205 Scottsville Rd")
    assert match_event(row, [moved]) == (moved, MATCH_MATCHED)


def test_street_names_fold_abbreviations_and_ignore_units():
    from events.sheet_staffing import _street_name_tokens

    assert _street_name_tokens("Hard Rock Stadium / 347 Don Shula Dr Suite 102, Miami") == {"don", "shula"}
    assert _street_name_tokens("347 N. Don Shula Drive") == {"don", "shula"}
    assert _street_name_tokens("100 North St, Austin") == _street_name_tokens("100 N Street")
    assert not (_street_name_tokens("100 North St") & _street_name_tokens("100 South St"))
    assert _street_name_tokens("Golden Gate Golf Course") == set()


def test_names_compare_without_case_or_punctuation():
    assert name_key("Viri  Ortega") == name_key("viri ortega")
    assert name_key("O'Neil, Sam") != name_key("Sam O'Neil")


def _source(key="test", tenant_id=7, gid=0):
    return Source(key=key, label=f"{key} label", sheet_id=SHEET, tab_title=key,
                  tab_gid=gid, tenant_id=tenant_id)


RED = {"red": 0.918, "green": 0.6, "blue": 0.6}
YELLOW = {"red": 1.0, "green": 0.949, "blue": 0.8}


def _random_tab(rng):
    """A messy tab: columns in any order, some twice, extra ambassador lines,
    and every way people cross a shift out."""
    names = [
        "Date", "Store Name", "City", "Account Name", "EVENT", "Account",
        "Address", "Account Address", "Start Time", "Time", "Time Scheduled",
        "End Time", "Hours", "Brand", "BA Name", "Confirmed BA Name ", "BA Rate",
        "Rate", "Email", "Cell Phone #", "Phone",
    ]
    header = rng.sample(names, rng.randint(8, len(names)))
    header += rng.sample(["Date", "date", "BA NAME", "address"], rng.randint(0, 2))
    header += ["Notes", "SKUs", "State", "", "Paid", "Shirt Size"]
    rng.shuffle(header)
    if not rng.randrange(4):
        header += ["Store Name"]

    def value(name, extra_line):
        key = name.strip().lower()
        if "ba name" in key:
            return rng.choice(["Ana Ruiz", "Bo Lee", "Cy Young", "Di Oh", "", " "])
        if extra_line and key not in ("email", "phone", "ba rate"):
            return ""
        if key == "date":
            day = TODAY + timedelta(days=rng.choice([-30, -2, -1, 0, 1, 3, 7, 14, 15]))
            return rng.choice([*[day.strftime("%m/%d/%Y")] * 4, day.strftime("%m/%d"), "", "tbd"])
        if "address" in key:
            return rng.choice(["12 Oak St, Dallas", "9 Elm Rd CANCELLED", "", "7 Fir Ave"])
        if key == "hours":
            return rng.choice(["3", ""])
        if "time" in key:
            return rng.choice(["11a", "2p", ""])
        return rng.choice([f"{key} {rng.randint(1, 9)}", ""])

    rows, hidden = [header], set()
    for number in range(2, rng.randint(10, 60)):
        kind = rng.random()
        blank, extra_line = kind < 0.1, kind < 0.4
        row = [
            cell(
                "" if blank else value(name, extra_line),
                strike=rng.random() < 0.04,
                bg=rng.choice([None] * 20 + [RED, YELLOW]),
                note=rng.choice([""] * 30 + ["Cancelled by store", "park at back"]),
            )
            for name in header
        ]
        rows.append(row[: rng.randint(len(row) // 2, len(row))])
        if rng.random() < 0.06:
            hidden.add(number)
    return rows, hidden


def test_reading_part_of_a_tab_gives_what_the_whole_tab_would(monkeypatch):
    """The rows come out exactly as if every cell and all its formatting had
    been read, which is how the whole tab used to be loaded."""
    monkeypatch.setattr(sheet_staffing, "_brand_tenant_ids", lambda brand: [3, 4] if brand else [])
    monkeypatch.setattr(sheet_staffing, "FLAG_CELLS_PER_READ", 60)
    staffed = crossed_out = 0
    for seed in range(300):
        rng = random.Random(seed)
        rows, hidden = _random_tab(rng)
        source = _source(tenant_id=rng.choice([7, None]))
        sheets = FakeSheets({(SHEET, "test"): rows}, hidden={(SHEET, "test"): hidden})
        svc = sheets.service()
        whole = read_sheet_grid(svc, sheet_id=SHEET, tab_title="test", cell_range="A1:CZ")
        options: dict = dict(
            sheet_id=SHEET, today=TODAY, fixed_tenant_id=source.tenant_id,
            brand_tenant_ids=sheet_staffing._brand_tenant_ids,
        )
        values = [row.values for row in whole]
        expected = parse_rows(
            values, grid_rows_by_number={row.row_number: row for row in whole}, **options
        )
        assert _read_rows(svc, source, today=TODAY) == expected, f"seed {seed}"
        staffed += len(expected)
        crossed_out += len(parse_rows(values, **options)) - len(expected)
    # The comparison means something only if both kinds of row came up.
    assert staffed > 200 and crossed_out > 100


def test_every_column_the_parser_asks_for_is_read(monkeypatch):
    asked = set()
    real = sheet_event_confirmations._cell

    def record(values, *names):
        asked.update(name.strip().lower() for name in names)
        return real(values, *names)

    monkeypatch.setattr(sheet_event_confirmations, "_cell", record)
    _parse([HEADER, _row()])
    # Asked for by the shared row reader; nothing here uses them.
    unused = {
        "state", "skus", "skus to sample", "spark request uuid",
        "spark confirmation uuid", "confirmation status", "event confirmation sent?",
    }
    assert asked - unused <= NEEDED_HEADERS


def _big_tab(rows=3000, extra_columns=56, staffed=()):
    header = HEADER + [f"Column {i}" for i in range(extra_columns)]
    empty = [""] * extra_columns
    old = [_row(day="Oct 2") + empty for _ in range(rows - 1 - len(staffed))]
    return [header, *old, *(row + empty for row in staffed)]


def test_a_large_tab_costs_a_small_answer():
    """Formatting is asked for only on rows somebody is staffed on, and only
    across the columns in use, however long the tab is."""
    staffed = [_row(ba="Person One"), _row(ba="Person Two")]
    sheets = FakeSheets({(SHEET, "test"): _big_tab(staffed=staffed)})
    rows = _read_rows(sheets.service(), _source(), today=TODAY)
    assert [row.row_number for row in rows] == [2999, 3000]
    formatting = [r for r in sheets.requests if r["formatting"]]
    assert [r["ranges"] for r in formatting] == [["'test'!C2999:N3000"]]
    assert sum(r["bytes"] for r in sheets.requests) < 1_000_000

    nobody = FakeSheets({(SHEET, "test"): _big_tab()})
    assert _read_rows(nobody.service(), _source(), today=TODAY) == []
    assert not [r for r in nobody.requests if r["formatting"]]


def test_a_sheet_edited_between_the_two_reads_is_read_again():
    sheets = FakeSheets({(SHEET, "test"): [HEADER, _row(ba="Person One"), _row(ba="Person Two")]})
    edits = []

    def insert_a_row_once(asked):
        if asked["formatting"] and not edits:
            edits.append(1)
            sheets.tabs[(SHEET, "test")].insert(1, _row(ba="New Person"))

    sheets.before_answer = insert_a_row_once
    rows = _read_rows(sheets.service(), _source(), today=TODAY)
    assert [(r.row_number, r.ba_name) for r in rows] == [
        (2, "New Person"), (3, "Person One"), (4, "Person Two"),
    ]


def test_without_formatting_the_text_is_still_shown():
    sheets = FakeSheets({(SHEET, "test"): [HEADER, _row(ba="Person One")]})

    def no_formatting(asked):
        if asked["formatting"]:
            raise KeyError("no formatting today")

    sheets.before_answer = no_formatting
    assert [r.ba_name for r in _read_rows(sheets.service(), _source(), today=TODAY)] == [
        "Person One"
    ]


def _person_line(ba):
    """An extra ambassador's line: nothing filled but their own name."""
    line = [""] * len(HEADER)
    line[HEADER.index("Confirmed BA Name ")] = ba
    return line


def test_a_hidden_empty_row_at_the_end_of_a_request_still_ends_the_event(monkeypatch):
    monkeypatch.setattr("events.sheet_staffing.FLAG_CELLS_PER_READ", 3 * len(HEADER))
    tab = [HEADER, _row(ba="Person One"), [], [], _person_line("Person Two")]
    key = (SHEET, "test")
    names = {}
    for hidden in (set(), {4}):
        sheets = FakeSheets({key: tab}, hidden={key: hidden})
        rows = _read_rows(sheets.service(), _source(), today=TODAY)
        names[bool(hidden)] = [row.ba_name for row in rows]
    assert names == {False: ["Person One", "Person Two"], True: ["Person One"]}


def test_a_stray_name_far_below_an_event_costs_one_request():
    tab = [HEADER, _row(ba="Person One"), *[[""]] * 5000, _person_line("Stray")]
    sheets = FakeSheets({(SHEET, "test"): tab})
    rows = _read_rows(sheets.service(), _source(), today=TODAY)
    assert [row.ba_name for row in rows] == ["Person One", "Stray"]
    asked = [r["ranges"] for r in sheets.requests if r["formatting"]]
    assert len(asked) == 1 and len(asked[0]) == 2


def test_the_light_client_sends_the_same_requests(monkeypatch):
    from googleapiclient.discovery import build

    from utils import sheets_mirror

    monkeypatch.setattr(sheets_mirror, "_credentials", lambda scopes=None: object())
    light = sheets_mirror._service(light=True)
    assert light is not None
    full = build("sheets", "v4", http=light._http, static_discovery=True)

    def requests(svc):
        book, values = svc.spreadsheets(), svc.spreadsheets().values()
        return [
            book.get(spreadsheetId="x", ranges=["'A'!A1:B2"], includeGridData=True, fields="sheets"),
            book.batchUpdate(spreadsheetId="x", body={"requests": []}),
            values.get(spreadsheetId="x", range="'A'!A1:CZ"),
            values.batchGet(spreadsheetId="x", ranges=["'A'!A1:A", "'A'!C1:C"], majorDimension="COLUMNS"),
            values.update(spreadsheetId="x", range="A1", valueInputOption="RAW", body={"values": [["a"]]}),
        ]

    def sent(request):
        return request.method, request.uri, request.body, request.headers

    assert [sent(r) for r in requests(light)] == [sent(r) for r in requests(full)]
    # What makes it light: the full client writes over 300,000 characters here.
    assert len(light.spreadsheets().get.__doc__) < 10_000 < len(full.spreadsheets().get.__doc__)


@pytest.mark.django_db(transaction=True)
class TestSheetStaffingSync(EventsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def setup(self, db, monkeypatch):
        self.tenant = self.create_tenant(name="Famus Energy")
        etype = self.create_event_type("Retail Sampling", self.tenant)
        self.event = self.create_event(
            name="Plano Country Store",
            tenant=self.tenant,
            address="3205 Plano Rd, Bowling Green, KY 42104",
            event_type=etype,
            date=datetime(2026, 11, 14, 17, 0, tzinfo=dt_timezone.utc),
        )
        self.sources = [_source(tenant_id=self.tenant.id)]
        monkeypatch.setattr("events.sheet_staffing._sources", lambda svc: self.sources)

    def _sync(self, values, **kwargs):
        sheets = FakeSheets({(SHEET, "test"): values})
        return sync_sheet_staffing(svc=sheets.service(), today=TODAY, **kwargs)

    def test_mirrors_rows_follows_edits_and_drops_rows_the_sheet_dropped(self):
        result = self._sync([HEADER, _row(), _row(store="Marathon", address="1315 Elkhorn Rd")])
        assert (result["rows"], result["matched"], result["no_event"]) == (2, 1, 1)
        matched = SheetShift.objects.get(row_number=2)
        assert (matched.event_id, matched.match, matched.ba_name) == (
            self.event.id, "matched", "Lashanda Beckwith",
        )
        assert SheetShift.objects.get(row_number=3).event_id is None

        # The sheet swaps the ambassador and clears the second row.
        self._sync([HEADER, _row(ba="Kayla Buis"), _row(ba="")])
        assert list(SheetShift.objects.values_list("row_number", "ba_name")) == [
            (2, "Kayla Buis")
        ]

    def test_dry_run_stores_nothing_and_never_touches_bookings(self):
        from ambassadors.models import AmbassadorEvent

        result = self._sync([HEADER, _row()], dry_run=True)
        assert result["matched"] == 1 and result["dry_run"] is True
        assert not SheetShift.objects.exists()
        self._sync([HEADER, _row()])
        assert not AmbassadorEvent.objects.exists()

    def _three_tabs(self):
        self.sources = [
            _source(key, self.tenant.id, gid) for gid, key in enumerate(["a", "b", "c"])
        ]
        return FakeSheets({(SHEET, key): [HEADER, _row(ba=f"Person {key}")] for key in "abc"})

    def test_a_tab_that_cannot_be_read_leaves_the_others_and_its_own_rows_alone(self):
        sheets = self._three_tabs()
        sync_sheet_staffing(svc=sheets.service(), today=TODAY)
        sheets.broken.add((SHEET, "b"))
        for key in "abc":
            sheets.tabs[(SHEET, key)][1] = _row(ba=f"New {key}")
        result = sync_sheet_staffing(svc=sheets.service(), today=TODAY)
        assert (result["sources"], result["failed"], result["not_stored"]) == (2, 1, 0)
        assert "could not be read" in result["lines"][1]
        assert list(
            SheetShift.objects.order_by("tab_gid").values_list("ba_name", flat=True)
        ) == ["New a", "Person b", "New c"]

    def test_a_refused_formatting_read_keeps_the_stored_rows(self, monkeypatch):
        """Without its formatting a crossed-out shift looks active. When Google
        says there were too many requests, what is stored stays."""
        monkeypatch.setattr("googleapiclient.http.time.sleep", lambda _seconds: None)
        crossed_out = [cell(text, bg=RED) for text in _row(ba="Person Two")]
        sheets = FakeSheets({(SHEET, "test"): [HEADER, _row(ba="Person One"), crossed_out]})
        sync_sheet_staffing(svc=sheets.service(), today=TODAY)

        def refuse(asked):
            if asked["formatting"]:
                raise TooManyRequests

        sheets.before_answer = refuse
        result = sync_sheet_staffing(svc=sheets.service(), today=TODAY)
        assert (result["sources"], result["failed"]) == (0, 1)
        assert list(SheetShift.objects.values_list("ba_name", flat=True)) == ["Person One"]

    def test_a_tab_that_cannot_be_stored_leaves_the_others_and_is_reported(self, monkeypatch):
        sheets = self._three_tabs()
        real = SheetShift.objects.update_or_create

        def refuse_b(**kwargs):
            if kwargs["tab_gid"] == 1:
                raise DatabaseError("refused")
            return real(**kwargs)

        monkeypatch.setattr(SheetShift.objects, "update_or_create", refuse_b)
        monkeypatch.setattr(
            "utils.torch_public_form_sheet._service", lambda light=False: sheets.service()
        )
        monkeypatch.setattr("events.live_board._ops_today", lambda: TODAY)
        out = io.StringIO()
        with pytest.raises(CommandError, match="1 tabs could not be stored"):
            call_command("sync_sheet_staffing", stdout=out)
        assert "2 matched" in out.getvalue() and "could not be stored" in out.getvalue()
        assert sorted(SheetShift.objects.values_list("tab_gid", flat=True)) == [0, 2]

    def test_a_run_cut_off_half_way_changes_nothing_and_can_be_repeated(self, monkeypatch):
        before, after = [HEADER, _row(), _row(ba="Second")], [HEADER, _row(ba="X"), _row(ba="Y")]
        self._sync(before)
        stored = list(SheetShift.objects.order_by("id").values())
        real, calls = SheetShift.objects.update_or_create, []

        def killed(**kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(**kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(SheetShift.objects, "update_or_create", killed)
            with pytest.raises(KeyboardInterrupt):
                self._sync(after)
        assert list(SheetShift.objects.order_by("id").values()) == stored
        for _ in range(2):
            self._sync(after)
            assert list(
                SheetShift.objects.order_by("row_number").values_list("row_number", "ba_name")
            ) == [(2, "X"), (3, "Y")]

    @pytest.mark.asyncio
    async def test_a_second_run_is_skipped_while_one_is_going(self, monkeypatch, settings):
        import psycopg
        from asgiref.sync import sync_to_async
        from django.test import RequestFactory

        from digest.cron_views import SyncSheetStaffingView

        if connection.vendor != "postgresql":
            pytest.skip("advisory locks are Postgres only")
        settings.INTERNAL_CRON_SECRET = "secret"
        ran: list = []
        monkeypatch.setattr("digest.cron_views.call_command", lambda *a, **k: ran.append(a))
        params = await sync_to_async(connection.get_connection_params)()
        params = {k: params[k] for k in ("host", "port", "user", "password", "dbname") if params.get(k)}

        def post():
            return SyncSheetStaffingView().post(
                RequestFactory().post("/x", HTTP_X_CRON_SECRET="secret")
            )

        with psycopg.connect(**params, autocommit=True) as other_run:
            other_run.execute(
                "SELECT pg_advisory_lock(hashtext('spark:cron:sync-sheet-staffing'))"
            )
            assert b'"skipped": "locked"' in (await post()).content
            assert ran == []
        assert b'"skipped"' not in (await post()).content
        assert len(ran) == 1


SHEET_QUERY = """
    query SheetShifts($date: String, $tenantId: ID) {
      sheetShifts(date: $date, tenantId: $tenantId) {
        day storeName baName brandName sourceLabel sheetUrl match
        eventUuid bookedNames agrees startText endText awaitingCheckin
      }
    }
"""


@pytest.mark.django_db(transaction=True)
class TestSheetShiftsQuery:
    """Through the real schema: staff see the sheet beside Spark's booking;
    a brand user sees nothing."""

    @pytest.fixture(autouse=True)
    def setup(self, db):
        from ambassadors.models import AmbassadorEvent
        from ambassadors.tests.base import AmbassadorsGraphQLTestCase

        from config.schema_client import schema_clients

        self.h = AmbassadorsGraphQLTestCase()
        self.h.schema = schema_clients
        self.h.endpoint_path = "/api/v1/graphql/clients"
        self.h.system_user = self.h.get_system_user()
        roles = self.h.setup_default_roles()
        self.tenant = self.h.create_tenant(name="Famus Energy")
        self.admin = self.h.create_user(
            username="admin-sheet@test.com", email="admin-sheet@test.com",
            role=roles["spark_admin"],
        )
        self.client_user = self.h.create_user(
            username="client-sheet@test.com", email="client-sheet@test.com",
            role=roles["client"],
        )
        ba_user = self.h.create_user(
            username="ba-sheet@test.com", email="ba-sheet@test.com",
            role=roles["ambassador"], first_name="Kayla", last_name="Buis",
        )
        ba = self.h.create_ambassador(ba_user)
        self.event = self.h.create_event(
            name="Plano Country Store", tenant=self.tenant,
            date=datetime(2026, 11, 14, 17, 0, tzinfo=dt_timezone.utc),
            start_time=None, end_time=None,
        )
        AmbassadorEvent.objects.create(
            ambassador=ba, event=self.event, tenant=self.tenant,
            is_approved=True, created_by=self.admin,
        )
        common = dict(tenant=self.tenant, sheet_id=SHEET, tab_gid=0, day=TODAY,
                      source_label="Test Schedule", store_name="Plano Country Store")
        SheetShift.objects.create(row_number=2, ba_name="kayla  buis", event=self.event,
                                  match="matched", **common)
        SheetShift.objects.create(row_number=3, ba_name="Someone Else", event=self.event,
                                  match="matched", **common)
        SheetShift.objects.create(row_number=4, ba_name="No Event", match="no_event",
                                  **common)

    async def _rows(self, user, day="2026-11-14"):
        result = await self.h._execute_query_authenticated(
            SHEET_QUERY, {"date": day, "tenantId": None}, user,
            self.h.endpoint_path,
        )
        assert result.errors is None, result.errors
        return result.data["sheetShifts"]

    @pytest.mark.asyncio
    async def test_staff_see_agreement_per_row(self):
        rows = {r["baName"]: r for r in await self._rows(self.admin)}
        assert rows["kayla  buis"]["agrees"] is True
        assert rows["kayla  buis"]["bookedNames"] == ["Kayla Buis"]
        assert rows["kayla  buis"]["eventUuid"] == str(self.event.uuid)
        assert rows["Someone Else"]["agrees"] is False
        assert rows["No Event"]["agrees"] is None
        assert rows["No Event"]["eventUuid"] is None
        assert rows["No Event"]["sheetUrl"].endswith("#gid=0&range=A4")
        assert not any(r["awaitingCheckin"] for r in rows.values())

    @pytest.mark.asyncio
    async def test_a_confirmed_long_drink_shift_says_it_is_waiting(self):
        from asgiref.sync import sync_to_async

        config = sheet_event_confirmations.LONG_DRINK_CONFIG
        start = timezone.now().replace(microsecond=0) + timedelta(hours=30)

        @sync_to_async
        def _add():
            conf = EventConfirmation.objects.create(
                tenant=self.tenant, ba_name="Sam Lee", ba_email="sam@example.com",
                store_name="Boca", starts_at=start, timezone_name="UTC",
                sheet_key=config.key,
            )
            EventConfirmationSend.objects.create(
                confirmation=conf, stage="booked", sent_at=timezone.now()
            )
            SheetShift.objects.create(
                tenant=self.tenant, sheet_id=config.sheet_id,
                tab_gid=config.tab_gid, row_number=9, day=start.date(),
                store_name="Boca", ba_name="Sam Lee", ba_email="sam@example.com",
                start_text=f"{start:%H:%M}", match="no_event",
            )

        await _add()
        rows = await self._rows(self.admin, start.date().isoformat())
        assert [r["awaitingCheckin"] for r in rows] == [True]

    @pytest.mark.asyncio
    async def test_brand_users_get_nothing(self):
        assert await self._rows(self.client_user) == []


@pytest.mark.django_db(transaction=True)
class TestWaitingForCheckin(EventsGraphQLTestCase):
    """A Long Drink shift has no Spark event until the ambassador checks in.
    That is on track only while it is really confirmed and has not started."""

    START = datetime(2026, 12, 23, 22, 0, tzinfo=dt_timezone.utc)

    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.system_user = self.get_system_user()
        self.tenant = self.create_tenant(name="Mark Anthony Brands")
        config = sheet_event_confirmations.LONG_DRINK_CONFIG
        self.row = SheetShift.objects.create(
            tenant=self.tenant, sheet_id=config.sheet_id, tab_gid=config.tab_gid,
            row_number=90, day=date(2026, 12, 23), start_text="5p", store_name="Boca",
            ba_name="Sam Lee", ba_email="Sam@Example.com ", match=MATCH_NO_EVENT,
        )
        self.conf = EventConfirmation.objects.create(
            tenant=self.tenant, ba_name="Sam Lee", ba_email="sam@example.com",
            store_name="BOCA", starts_at=self.START,
            timezone_name="America/New_York", source="sheet",
            sheet_key=config.key, sheet_id=config.sheet_id, sheet_row=12,
        )
        self.send = EventConfirmationSend.objects.create(
            confirmation=self.conf, stage=EventConfirmation.STAGE_BOOKED,
            sent_at=self.START - timedelta(days=5),
        )

    def _waiting(self, *, before=timedelta(hours=3)):
        rows = list(SheetShift.objects.all())
        return waiting_for_checkin(rows, now=self.START - before) == {self.row.pk}

    def test_a_confirmed_shift_waits_even_after_the_tab_is_sorted(self):
        assert self._waiting()

    def test_from_the_start_time_on_it_is_a_question_again(self):
        assert self._waiting(before=timedelta(minutes=1))
        assert not self._waiting(before=timedelta(0))

    @pytest.mark.parametrize(
        "model, change",
        [
            ("send", {"sent_at": None}),
            ("send", {"stage": EventConfirmation.STAGE_T24}),
            ("conf", {"cancelled_at": START}),
            ("conf", {"ba_email": "someone-else@example.com"}),
            ("conf", {"store_name": "Tampa"}),
            ("conf", {"starts_at": START + timedelta(days=1)}),
            ("conf", {"starts_at": START + timedelta(hours=2)}),
            ("conf", {"starts_at": START + timedelta(minutes=30)}),
            ("conf", {"ba_name": "Alex Kim"}),
            ("conf", {"sheet_key": "torch"}),
            ("row", {"start_text": "10a"}),
            ("row", {"start_text": "8p"}),
            ("row", {"start_text": ""}),
            ("row", {"start_text": "TBD"}),
            ("row", {"ba_name": "Alex Kim"}),
            ("row", {"ba_email": ""}),
            ("row", {"match": MATCH_AMBIGUOUS}),
            ("row", {"match": MATCH_MATCHED}),
            ("row", {"tab_gid": 0}),
            ("row", {"sheet_id": SHEET}),
        ],
    )
    def test_anything_less_than_confirmed_is_not_waiting(self, model, change):
        obj = getattr(self, model)
        type(obj).objects.filter(pk=obj.pk).update(**change)
        assert not self._waiting()

    @pytest.mark.parametrize("typed", ["5p", "5:00 PM", "17:00", "5pm"])
    def test_the_time_may_be_typed_any_way(self, typed):
        SheetShift.objects.filter(pk=self.row.pk).update(
            start_text=typed, ba_name="sam  lee"
        )
        assert self._waiting()

    def _another_row(self, number, **change):
        row = SheetShift.objects.get(pk=self.row.pk)
        row.pk, row.uuid, row.row_number = None, uuid4(), number
        for field, value in change.items():
            setattr(row, field, value)
        row.save(force_insert=True)
        return row

    def test_two_shifts_in_one_store_on_one_day_are_told_apart(self):
        # 11 AM was missed or never emailed; only the 5 PM one is confirmed.
        self._another_row(91, start_text="11a")
        assert self._waiting(before=timedelta(hours=8))
        assert self._waiting(before=timedelta(hours=3))

    def test_many_rows_take_one_query(self):
        rows = [self.row, *(self._another_row(100 + i) for i in range(20))]
        with CaptureQueriesContext(connection) as asked:
            found = waiting_for_checkin(rows, now=self.START - timedelta(hours=3))
        assert found == {row.pk for row in rows}
        assert len(asked) == 1

    def test_another_brands_confirmation_does_not_count(self):
        other = self.create_tenant(name="Torch")
        EventConfirmation.objects.filter(pk=self.conf.pk).update(tenant=other)
        assert not self._waiting()
