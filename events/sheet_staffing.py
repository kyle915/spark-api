"""Read who the staffing sheets say is working, and show it beside Spark.

Ignite's team staffs from Google Sheets: each row is a shift, with the
confirmed ambassador's name typed in. Spark's own bookings can lag behind
that. This module reads those rows and keeps a mirror (``SheetShift``) so the
dashboard can say "the sheet has Kayla Buis on this" and point out where the
sheet and Spark disagree.

It is strictly read-only on both sides: nothing is written to a sheet, and
nothing in Spark is booked, changed or created from what a sheet says. The
mirror is a cache of the sheet — rows that leave the sheet leave the mirror.

Sources are the schedule sheets Spark already knows (``SHEET_CONFIGS``) plus
any tab of the EVENT CALENDAR workbook whose name is exactly one brand's
name. Columns are found by header name, never by position.

The sheets are large (one tab is over 7,000 rows by 70 columns) and the
server that runs this also answers everyone's requests, so a tab is never
read whole. Per tab: the text of the columns used here, then the formatting
(struck through, hidden, filled red) of only the rows somebody is staffed on
inside the reading window. One tab is finished and let go before the next.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from itertools import zip_longest
from typing import Any

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

# The Ignite EVENT CALENDAR workbook: one tab per client.
EVENT_CALENDAR_SHEET_ID = "1eNIuGiOqkLIwgF7al5LkGvwYtmNHrKoct4qu1UnYHMc"
HEADER_RANGE = "A1:CZ1"
# Every column ``parse_rows`` and the cancellation checks look at, by header.
# Nothing else is read from a tab: a new header used there belongs here too.
NEEDED_HEADERS = frozenset(
    {
        "date", "start time", "time", "time scheduled", "end time", "hours",
        "store name", "account name", "city", "event", "account",
        "address", "account address", "brand",
        "ba name", "confirmed ba name", "ba rate", "rate",
        "email", "cell phone #", "phone",
    }
)
# A formatted cell takes about a kilobyte while it is being read.
FLAG_CELLS_PER_READ = 5000
# An extra person's line sits right under its event. For a name further down
# than this, most likely a stray one, the empty rows in between are not read:
# one name typed in the wrong place could otherwise take 100 requests.
MAX_GAP_ROWS = 200
# People edit these sheets all day. A tab that changed between its two reads
# is read again.
READ_ATTEMPTS = 2
# Yesterday (open punches are still being chased) through two weeks out.
DAYS_BACK = 1
DAYS_AHEAD = 14

MATCH_MATCHED = "matched"
MATCH_NO_EVENT = "no_event"
MATCH_AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class Source:
    """One tab to read."""

    key: str
    label: str
    sheet_id: str
    tab_title: str
    tab_gid: int
    # Fixed brand for every row; None when a Brand column routes each row.
    tenant_id: int | None


@dataclass
class ParsedRow:
    row_number: int
    day: date
    start_text: str
    end_text: str
    store_name: str
    address: str
    ba_name: str
    ba_email: str
    ba_phone: str
    rate: str
    tenant_ids: list[int]
    # Where the event starts: this row, or the event line above it that an
    # extra ambassador's line belongs to.
    first_row: int = 0


def _key(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def name_key(name: str | None) -> str:
    """Compare people's names without case, spacing or punctuation."""
    return _key(name)


def _parse_day(raw: str, today: date) -> date | None:
    """A Date cell as a date. Yearless cells ("Oct 21", "11/13") take the
    year that puts them nearest to today."""
    from events.sheet_event_confirmations import parse_sheet_date_iso

    text = (raw or "").strip()
    if not text:
        return None
    # "Sept 26" is how people write it; the parser knows "Sep".
    text = re.sub(r"^sept\b\.?", "Sep", text, flags=re.IGNORECASE)
    try:
        return parse_sheet_date_iso(text)
    except ValueError:
        pass
    match = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})", text)
    if not match:
        return None
    month, day = int(match.group(1)), int(match.group(2))
    best: date | None = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((candidate - today).days) < abs((best - today).days):
            best = candidate
    return best


def parse_rows(
    values: list[list[Any]],
    *,
    sheet_id: str,
    today: date,
    fixed_tenant_id: int | None,
    brand_tenant_ids,
    grid_rows_by_number: dict[int, Any] | None = None,
) -> list[ParsedRow]:
    """Turn a tab's raw values into shifts inside the reading window.

    ``brand_tenant_ids(brand_cell) -> list[int]`` resolves a Brand column
    when the tab has no fixed brand. Rows with no ambassador name, no
    readable date, or a date outside the window are skipped: an unstaffed
    row says nothing about who is working.
    """
    from events.sheet_event_confirmations import _cell, payload_from_mapping
    from events.sheet_grid import (
        build_header_index_map,
        is_ba_struck_through,
        row_cancellation_reason,
    )

    if not values:
        return []
    header = [str(h or "").strip() for h in values[0]]
    header_index = build_header_index_map(header)
    earliest = today - timedelta(days=DAYS_BACK)
    latest = today + timedelta(days=DAYS_AHEAD)
    out: list[ParsedRow] = []
    # An event with several ambassadors is written once, then one line per
    # extra person with only their own columns filled. Those lines belong to
    # the event above them.
    carried: dict[str, str] | None = None
    carried_row = 0
    for offset, raw in enumerate(values[1:], start=2):
        grid_row = (grid_rows_by_number or {}).get(offset)
        if grid_row is not None and row_cancellation_reason(grid_row, header_index):
            carried = None
            continue
        cells = list(raw) + [""] * (len(header) - len(raw))
        mapping = {h: cells[i] for i, h in enumerate(header) if h}
        payload = payload_from_mapping(mapping, row_number=offset, sheet_id=sheet_id)
        if grid_row is not None and is_ba_struck_through(grid_row, header_index):
            payload.ba_name = ""
        own_store = (payload.store_name or _cell(mapping, "EVENT", "Account")).strip()
        own_address = (payload.address or _cell(mapping, "Account Address")).strip()
        own_start = (payload.start_time or _cell(mapping, "Time Scheduled")).strip()
        first_row = offset
        if payload.date.strip() or own_store or own_address:
            carried_row = offset
            carried = {
                "date": payload.date,
                "start": own_start,
                "end": payload.end_time,
                "store": own_store,
                "address": own_address,
                "brand": payload.brand,
            }
        elif carried is not None and payload.ba_name.strip():
            payload.date = carried["date"]
            own_start = own_start or carried["start"]
            payload.end_time = payload.end_time or carried["end"]
            payload.brand = payload.brand or carried["brand"]
            own_store, own_address = carried["store"], carried["address"]
            first_row = carried_row
        ba_name = payload.ba_name.strip()
        if not ba_name:
            continue
        day = _parse_day(payload.date, today)
        if day is None or not (earliest <= day <= latest):
            continue
        if fixed_tenant_id is not None:
            tenant_ids = [fixed_tenant_id]
        else:
            try:
                tenant_ids = list(brand_tenant_ids(payload.brand))
            except ValueError:
                tenant_ids = []
        if not tenant_ids:
            continue
        out.append(
            ParsedRow(
                row_number=offset,
                day=day,
                start_text=own_start,
                end_text=payload.end_time.strip(),
                store_name=own_store,
                address=own_address,
                ba_name=ba_name,
                ba_email=payload.ba_email.strip(),
                ba_phone=_cell(mapping, "Cell Phone #", "Phone"),
                rate=_cell(mapping, "BA Rate", "Rate"),
                tenant_ids=tenant_ids,
                first_row=first_row,
            )
        )
    return out


def _street_number(address: str | None) -> str:
    """The first house number in an address, wherever it sits: "Hard Rock
    Stadium / 347 Don Shula Dr" is 347. A number is a house number when a
    street word follows it, which rules out suite numbers and ZIP codes."""
    match = re.search(r"(?<![\w#])(\d{2,6})\s+(?:[NSEW]\.?\s+)?[A-Za-z]{2,}", address or "")
    return match.group(1) if match else ""


_UNIT_WORDS = {"suite", "ste", "unit", "apt", "bldg", "building", "fl", "floor"}


def _street_name_tokens(address: str | None) -> set[str]:
    """The words of the street that follows the house number, spelled one
    way: "347 N. Don Shula Drive Suite 102, Miami" is {"don", "shula"}.

    Street types (Rd/Road, St/Street) and directions (N/North) are dropped,
    because they are what two different streets have in common. A street that
    is nothing but those ("100 North St") keeps them, folded to one spelling,
    so it can still be told apart from "100 South St".
    """
    from ambassadors.checkin_web import (
        _DIRECTIONAL_ABBREVS,
        _DIRECTIONALS,
        _SUFFIX_CANON,
    )

    match = re.search(
        r"(?<![\w#])\d{2,6}\s+((?:[NSEW]\.?\s+)?[A-Za-z][^,/]*)", address or ""
    )
    if not match:
        return set()
    names: set[str] = set()
    generic: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", match.group(1).lower()):
        if token in _UNIT_WORDS:
            break
        if token in _DIRECTIONALS:
            generic.add(_DIRECTIONALS[token])
        elif token in _DIRECTIONAL_ABBREVS:
            generic.add(token)
        elif token in _SUFFIX_CANON:
            generic.add(_SUFFIX_CANON[token])
        else:
            names.add(token)
    if names:
        return names
    # One combined token, so "North St" and "South St" do not meet on "st".
    return {" ".join(sorted(generic))} if generic else set()


def _same_street_address(a: str | None, b: str | None) -> bool:
    """Same house number AND at least one street-name word in common.

    The number alone is not a place: "347 Don Shula Dr" and "347 Main St"
    are different buildings that happen to share a number.
    """
    number = _street_number(a)
    if not number or number != _street_number(b):
        return False
    return bool(_street_name_tokens(a) & _street_name_tokens(b))


def match_event(row: ParsedRow, events: list) -> tuple[Any | None, str]:
    """The Spark event this sheet row is about, among same-brand same-day
    events. A match needs the place to agree — the same street address
    (house number and street name), or one store name contained in the
    other — not just the day, and not just the house number."""
    store = _key(row.store_name)
    # "Total Wine, 7400 Carson Blvd" / "Hard Rock Stadium / 347 Don Shula Dr":
    # the place name people put in front of the street address.
    lead = re.split(r"[,/]", row.address or "", maxsplit=1)[0].strip()
    venue = _key(lead) if lead and not lead[0].isdigit() else ""
    street_hits = []
    name_hits = []
    for event in events:
        haystack = _key(f"{getattr(event, 'name', '')} {getattr(event, 'address', '')}")
        if _same_street_address(row.address, getattr(event, "address", "")):
            street_hits.append(event)
        elif store and len(store) >= 4 and store in haystack:
            name_hits.append(event)
        elif venue and len(venue) >= 5 and venue in haystack:
            name_hits.append(event)
    # A street-address match is specific to one physical store; never let a
    # generic chain banner substring ("Circle K") on a sibling store make it ambiguous.
    hits = street_hits if street_hits else name_hits
    if len(hits) == 1:
        return hits[0], MATCH_MATCHED
    if len(hits) > 1:
        return None, MATCH_AMBIGUOUS
    return None, MATCH_NO_EVENT


def _sources(svc) -> list[Source]:
    from events.sheet_event_confirmations import (
        SHEET_AUTOMATION_LABELS,
        SHEET_CONFIGS,
        _resolve_tab_title,
        _tenant_for,
    )
    from tenants.models import Tenant

    sources: list[Source] = []
    calendar_tabs_taken: set[int] = set()
    for config in SHEET_CONFIGS:
        try:
            title = _resolve_tab_title(config, svc)
            tenant_id = None if config.routes_by_brand else _tenant_for(config).id
        except Exception:  # noqa: BLE001 — one unreadable sheet must not stop the rest
            logger.warning("sheet staffing: skipping %s", config.key, exc_info=True)
            continue
        if config.sheet_id == EVENT_CALENDAR_SHEET_ID:
            calendar_tabs_taken.add(config.tab_gid)
        sources.append(
            Source(
                key=config.key,
                label=SHEET_AUTOMATION_LABELS.get(config.key, config.key),
                sheet_id=config.sheet_id,
                tab_title=title,
                tab_gid=config.tab_gid,
                tenant_id=tenant_id,
            )
        )

    # EVENT CALENDAR: a tab is read only when its name is exactly one brand.
    by_name: dict[str, list[int]] = {}
    for tenant_id, name in Tenant.objects.values_list("id", "name"):
        by_name.setdefault(_key(name), []).append(tenant_id)
    try:
        meta = (
            svc.spreadsheets()
            .get(
                spreadsheetId=EVENT_CALENDAR_SHEET_ID,
                fields="sheets.properties(sheetId,title)",
            )
            .execute()
        )
    except Exception:  # noqa: BLE001
        logger.warning("sheet staffing: EVENT CALENDAR unreadable", exc_info=True)
        meta = {}
    for sheet in meta.get("sheets") or []:
        props = sheet.get("properties") or {}
        gid, title = props.get("sheetId"), props.get("title") or ""
        if gid in calendar_tabs_taken:
            continue
        tenant_ids = by_name.get(_key(title)) or []
        if len(tenant_ids) != 1:
            continue
        sources.append(
            Source(
                key=f"calendar:{gid}",
                label=f"EVENT CALENDAR · {title.strip()}",
                sheet_id=EVENT_CALENDAR_SHEET_ID,
                tab_title=title,
                tab_gid=int(gid),
                tenant_id=tenant_ids[0],
            )
        )
    return sources


def _brand_tenant_ids(brand_cell: str) -> list[int]:
    from events.brand_group_sheet import parse_brand_slugs, tenants_for_slugs

    return [t.id for t in tenants_for_slugs(parse_brand_slugs(brand_cell))]


def _batch_get(svc, sheet_id: str, ranges: list[str], **options) -> list[dict]:
    """Plain cell text for several ranges of one workbook, in their order."""
    answer = (
        svc.spreadsheets()
        .values()
        .batchGet(
            spreadsheetId=sheet_id,
            ranges=ranges,
            fields="valueRanges(range,values)",
            prettyPrint=False,
            **options,
        )
        .execute(num_retries=2)
    )
    found = answer.get("valueRanges") or []
    if len(found) != len(ranges):
        raise ValueError(f"asked for {len(ranges)} ranges, got {len(found)}")
    return found


def _read_headers(svc, sheet_id: str, tab_titles: list[str]) -> list[list[str]]:
    """Row 1 of several tabs of one workbook: one small request."""
    from utils.torch_public_form_sheet import _qualify

    found = _batch_get(
        svc, sheet_id, [_qualify(title, HEADER_RANGE) for title in tab_titles]
    )
    return [[str(h or "") for h in (f.get("values") or [[]])[0]] for f in found]


def _headers_by_source(svc, sources: list[Source]) -> dict[str, list[str]]:
    """Header row per source key, one request per workbook. A workbook that
    cannot be read this way is left out: each of its tabs then reads its own,
    so one bad tab fails alone."""
    by_sheet: dict[str, list[Source]] = {}
    for source in sources:
        by_sheet.setdefault(source.sheet_id, []).append(source)
    headers: dict[str, list[str]] = {}
    for sheet_id, tabs in by_sheet.items():
        try:
            found = _read_headers(svc, sheet_id, [tab.tab_title for tab in tabs])
        except Exception:  # noqa: BLE001
            logger.info("sheet staffing: reading headers tab by tab", exc_info=True)
            continue
        headers.update({tab.key: header for tab, header in zip(tabs, found)})
    return headers


def _needed_columns(header: list[str]) -> list[int]:
    """Positions of the columns to read. None when no column names an
    ambassador: such a tab has no staffed rows."""
    names = [name.strip().lower() for name in header]
    if not {"ba name", "confirmed ba name"}.intersection(names):
        return []
    return [i for i, name in enumerate(names) if name in NEEDED_HEADERS]


def _read_columns(svc, source: Source, columns: list[int]) -> list[list[str]]:
    """The text of these columns, as rows from row 1 down."""
    from utils.torch_public_form_sheet import _col_letter, _qualify

    letters = [_col_letter(column + 1) for column in columns]
    found = _batch_get(
        svc,
        source.sheet_id,
        [_qualify(source.tab_title, f"{letter}1:{letter}") for letter in letters],
        majorDimension="COLUMNS",
    )
    cells = [(f.get("values") or [[]])[0] for f in found]
    return [list(row) for row in zip_longest(*cells, fillvalue="")]


def _row_batches(
    rows: list[ParsedRow], per_read: int
) -> Iterator[list[tuple[int, int]]]:
    """The stretches of rows whose formatting decides ``rows``, grouped so
    that one request covers at most ``per_read`` rows."""
    stretches: list[list[int]] = []
    wanted: set[tuple[int, int]] = set()
    for row in rows:
        if row.row_number - row.first_row > MAX_GAP_ROWS:
            wanted.add((row.first_row, row.first_row))
            wanted.add((row.row_number, row.row_number))
        else:
            wanted.add((row.first_row, row.row_number))
    for first, last in sorted(wanted):
        if stretches and first <= stretches[-1][1] + 5:
            stretches[-1][1] = max(stretches[-1][1], last)
        else:
            stretches.append([first, last])
    batch: list[tuple[int, int]] = []
    room = per_read
    for first, last in stretches:
        while first <= last:
            end = min(last, first + room - 1)
            batch.append((first, end))
            room -= end - first + 1
            first = end + 1
            if room == 0:
                yield batch
                batch, room = [], per_read
    if batch:
        yield batch


def _read_flags(
    svc, source: Source, columns: list[int], rows: list[ParsedRow]
) -> dict[int, Any]:
    """Row number -> ``GridRow`` (columns counted as in ``columns``) for the
    rows that decide whether ``rows`` still stand."""
    from events.sheet_grid import narrow_row, read_row_flags
    from utils.torch_public_form_sheet import _col_letter

    left, right = columns[0], columns[-1]
    positions = [column - left for column in columns]
    per_read = max(1, FLAG_CELLS_PER_READ // (right - left + 1))
    flags: dict[int, Any] = {}
    for row_ranges in _row_batches(rows, per_read):
        for grid_row in read_row_flags(
            svc,
            sheet_id=source.sheet_id,
            tab_title=source.tab_title,
            row_ranges=row_ranges,
            first_col=_col_letter(left + 1),
            last_col=_col_letter(right + 1),
        ):
            flags[grid_row.row_number] = narrow_row(grid_row, positions)
    return flags


def _too_many_requests(exc: Exception) -> bool:
    from googleapiclient.errors import HttpError

    return isinstance(exc, HttpError) and exc.resp.status == 429


def _read_rows(
    svc, source: Source, *, today: date, header: list[str] | None = None
) -> list[ParsedRow]:
    """The staffed rows of one tab inside the reading window.

    The first pass goes by text alone. Formatting can only take rows away
    from that (a cancelled event, a struck-through name), so only those rows
    are read again, with their formatting, for the second pass.
    """
    parse = partial(
        parse_rows,
        sheet_id=source.sheet_id,
        today=today,
        fixed_tenant_id=source.tenant_id,
        brand_tenant_ids=_brand_tenant_ids,
    )
    rows: list[ParsedRow] | None = None
    for _attempt in range(READ_ATTEMPTS):
        if header is None:
            header = _read_headers(svc, source.sheet_id, [source.tab_title])[0]
        columns = _needed_columns(header)
        if not columns:
            return []
        values = _read_columns(svc, source, columns)
        expected = [header[column] for column in columns]
        header = None
        if not values or values[0] != expected:
            continue  # a column was added, moved or renamed just now
        rows = parse(values)
        if not rows:
            return rows
        try:
            flags = _read_flags(svc, source, columns, rows)
        except Exception as exc:  # noqa: BLE001 — the text alone is still worth showing
            if _too_many_requests(exc):
                # Every tab would fall back to text at once, and a cancelled
                # shift would look active. Keep the stored rows instead.
                raise
            logger.warning(
                "sheet staffing: no formatting for %s", source.key, exc_info=True
            )
            return rows
        moved = False
        for number, grid_row in flags.items():
            moved = moved or values[number - 1] != grid_row.values
            # Text and formatting of a row always come from the same read.
            values[number - 1] = grid_row.values
        rows = parse(values, grid_rows_by_number=flags)
        if not moved:
            return rows
        logger.info("sheet staffing: %s was edited between reads", source.key)
    if rows is None:
        raise RuntimeError("the tab's columns changed while it was being read")
    return rows


@transaction.atomic
def _mirror_rows(
    source: Source, rows: list[ParsedRow], *, today: date, dry_run: bool
) -> dict[str, int]:
    """Match one tab's rows to Spark events and make the mirror say the same.

    All of a tab or none of it: a run that is cut off leaves the tab as it
    was, and the next run does it again. Returns how many rows matched.
    """
    from events.models import Event, SheetShift

    tenant_ids = {tid for row in rows for tid in row.tenant_ids}
    events_by_day: dict[tuple[int, date], list] = {}
    if rows:
        for event in (
            Event.objects.filter(
                tenant_id__in=tenant_ids,
                date__date__gte=today - timedelta(days=DAYS_BACK),
                date__date__lte=today + timedelta(days=DAYS_AHEAD),
            )
            .exclude(request__deleted_at__isnull=False)
            .only("id", "name", "address", "date", "tenant_id")
        ):
            events_by_day.setdefault((event.tenant_id, event.date.date()), []).append(
                event
            )

    seen: set[tuple[int, int]] = set()
    counts = {MATCH_MATCHED: 0, MATCH_NO_EVENT: 0, MATCH_AMBIGUOUS: 0}
    for row in rows:
        for tenant_id in row.tenant_ids:
            event, match = match_event(
                row, events_by_day.get((tenant_id, row.day), [])
            )
            counts[match] += 1
            seen.add((row.row_number, tenant_id))
            if dry_run:
                continue
            SheetShift.objects.update_or_create(
                sheet_id=source.sheet_id,
                tab_gid=source.tab_gid,
                row_number=row.row_number,
                tenant_id=tenant_id,
                defaults={
                    "source_label": source.label,
                    "day": row.day,
                    "start_text": row.start_text[:40],
                    "end_text": row.end_text[:40],
                    "store_name": row.store_name[:255],
                    "address": row.address[:500],
                    "ba_name": row.ba_name[:255],
                    "ba_email": row.ba_email[:254],
                    "ba_phone": row.ba_phone[:40],
                    "rate": row.rate[:40],
                    "event": event,
                    "match": match,
                },
            )
    if not dry_run:
        # The mirror follows the sheet: a row cleared or moved out of the
        # window is no longer something the sheet says.
        stale = SheetShift.objects.filter(
            sheet_id=source.sheet_id, tab_gid=source.tab_gid
        )
        gone = [
            pk
            for pk, row_number, tenant_id in stale.values_list(
                "id", "row_number", "tenant_id"
            )
            if (row_number, tenant_id) not in seen
        ]
        SheetShift.objects.filter(id__in=gone).delete()
    return counts


def sync_sheet_staffing(*, dry_run: bool = False, svc=None, today: date | None = None) -> dict:
    """Refresh the mirror from every source. Returns counts and one line per
    source; ``dry_run`` reads and matches but stores nothing. A source that
    cannot be read or stored is reported and the others still run."""
    from events.live_board import _ops_today
    from utils.torch_public_form_sheet import _service

    svc = svc or _service(light=True)
    today = today or _ops_today()
    totals = {
        "sources": 0, "rows": 0, "matched": 0, "no_event": 0, "ambiguous": 0,
        "failed": 0, "not_stored": 0,
    }
    lines: list[str] = []

    sources = _sources(svc)
    headers = _headers_by_source(svc, sources)
    for source in sources:
        try:
            rows = _read_rows(svc, source, today=today, header=headers.get(source.key))
        except Exception as exc:  # noqa: BLE001
            logger.warning("sheet staffing: %s failed", source.key, exc_info=True)
            totals["failed"] += 1
            lines.append(f"{source.label}: could not be read ({type(exc).__name__})")
            continue
        totals["sources"] += 1
        try:
            counts = _mirror_rows(source, rows, today=today, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001
            logger.exception("sheet staffing: %s not stored", source.key)
            totals["not_stored"] += 1
            lines.append(f"{source.label}: could not be stored ({type(exc).__name__})")
            continue

        totals["rows"] += sum(counts.values())
        totals["matched"] += counts[MATCH_MATCHED]
        totals["no_event"] += counts[MATCH_NO_EVENT]
        totals["ambiguous"] += counts[MATCH_AMBIGUOUS]
        lines.append(
            f"{source.label}: {sum(counts.values())} staffed rows in window — "
            f"{counts[MATCH_MATCHED]} matched to a Spark event, "
            f"{counts[MATCH_NO_EVENT]} with no Spark event, "
            f"{counts[MATCH_AMBIGUOUS]} matching more than one"
        )

    return {**totals, "lines": lines, "dry_run": dry_run, "synced_at": timezone.now().isoformat()}


def waiting_for_checkin(shifts, *, now=None) -> set[int]:
    """Ids of the rows that have no Spark event yet because none is due.

    Long Drink runs from its own tab: the ambassador is emailed one standing
    check-in link, and the event is made when they check in. Until the shift
    starts, such a row is on track. It counts only when the booked email went
    to the person the sheet names now, for that store, day and start time, and
    was not cancelled. A row whose time cannot be read stays a question, and
    from the start time on every row without an event is one again.
    """
    from events.models import EventConfirmation
    from events.sheet_event_confirmations import LONG_DRINK_CONFIG, parse_sheet_clock

    def shift_key(tenant_id, email, name, store, day, clock):
        return (
            tenant_id, email.strip().lower(), name_key(name), name_key(store),
            day, clock.hour, clock.minute,
        )

    now = now or timezone.now()
    open_rows = [
        shift
        for shift in shifts
        if shift.match == MATCH_NO_EVENT
        and shift.sheet_id == LONG_DRINK_CONFIG.sheet_id
        and shift.tab_gid == LONG_DRINK_CONFIG.tab_gid
        and shift.ba_email.strip()
    ]
    if not open_rows:
        return set()
    # Row numbers move when someone sorts the tab, so the email is found by
    # who, where and when, not by the row it was sent from.
    emailed = {
        shift_key(
            conf.tenant.pk, conf.ba_email, conf.ba_name, conf.store_name,
            start.date(), start,
        )
        for conf in EventConfirmation.objects.filter(
            sheet_key=LONG_DRINK_CONFIG.key,
            tenant_id__in={shift.tenant_id for shift in open_rows},
            starts_at__gt=now,
            cancelled_at__isnull=True,
            sends__stage=EventConfirmation.STAGE_BOOKED,
            sends__sent_at__isnull=False,
        ).select_related("tenant", "timezone")
        if (start := conf.local_start())
    }
    waiting = set()
    for shift in open_rows:
        try:
            clock = parse_sheet_clock(shift.start_text)
        except ValueError:
            continue
        key = shift_key(
            shift.tenant_id, shift.ba_email, shift.ba_name, shift.store_name,
            shift.day, clock,
        )
        if key in emailed:
            waiting.add(shift.pk)
    return waiting
