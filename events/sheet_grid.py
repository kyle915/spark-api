"""Read Google Sheets grid data with visual formatting metadata.

``values().get`` returns raw cell text only, stripping row visibility
(``hiddenByUser``), strikethrough formatting, background colors, and cell
notes. On Ignite's ``EVENT CALENDAR`` workbook, coordinators frequently mark
cancelled or replaced store rows using strikethrough, hidden rows, or red
fill rather than deleting the row.

This module uses ``spreadsheets().get(..., includeGridData=True)`` to surface
both cell values and visual flags so schedule syncs, staffing syncs, and
read-only sheet inspection can distinguish active shifts from cancelled ones.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from utils.sheets_mirror import _qualify

# Columns whose strikethrough or cancelled text/note indicates the activation
# row itself was cancelled (as opposed to only a BA dropping off an active slot).
_CORE_EVENT_HEADERS = frozenset(
    {
        "date",
        "account name",
        "store name",
        "city",
        "account address",
        "address",
        "event",
        "account",
    }
)
_DATE_OR_ADDRESS_HEADERS = frozenset(
    {
        "date",
        "account address",
        "address",
    }
)
_BA_NAME_HEADERS = frozenset(
    {
        "ba name",
        "confirmed ba name",
    }
)

_CANCELLED_TEXT_RE = re.compile(
    r"\b(?:cancel(?:led|ed)?|postponed)\b",
    re.IGNORECASE,
)

GRID_FIELDS = (
    "sheets(properties(sheetId,title),"
    "data(startRow,rowMetadata(hiddenByUser,hiddenByFilter),"
    "rowData(values(formattedValue,note,"
    "effectiveFormat(backgroundColor,textFormat(strikethrough,foregroundColor))))))"
)
# Only what decides whether a row is cancelled. Every formatted cell costs the
# reader about a kilobyte, so nothing is asked for that is not used.
ROW_FLAG_FIELDS = (
    "sheets(data(startRow,rowMetadata(hiddenByUser),"
    "rowData(values(formattedValue,note,"
    "effectiveFormat(backgroundColor,textFormat(strikethrough))))))"
)


@dataclass
class GridRow:
    """One row returned from Google Sheets ``includeGridData=True``."""

    row_number: int
    hidden_by_user: bool = False
    hidden_by_filter: bool = False
    values: list[str] = field(default_factory=list)
    strikethrough_cols: set[int] = field(default_factory=set)
    bg_rgb_by_col: dict[int, dict[str, float]] = field(default_factory=dict)
    bg_hex_by_col: dict[int, str] = field(default_factory=dict)
    fg_hex_by_col: dict[int, str] = field(default_factory=dict)
    notes_by_col: dict[int, str] = field(default_factory=dict)


def _norm_channel(val: Any) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, num))


def rgb_to_hex(color: dict[str, Any] | None, *, ignore_white: bool = True) -> str:
    """Convert a Sheets API color dict (0..1 floats) to ``#rrggbb``.

    Returns ``""`` when empty or when ``ignore_white=True`` and the color is
    pure white (Sheets' default cell background).
    """
    if not isinstance(color, dict) or not color:
        return ""
    r = _norm_channel(color.get("red", 0.0))
    g = _norm_channel(color.get("green", 0.0))
    b = _norm_channel(color.get("blue", 0.0))
    hex_code = f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}"
    if ignore_white and hex_code == "#ffffff":
        return ""
    return hex_code


def is_red_cancelled_bg(color: dict[str, Any] | None) -> bool:
    """True for saturated red/salmon/berry cancelled fills, False for white/yellow/orange/green."""
    if not isinstance(color, dict) or not color:
        return False
    r = _norm_channel(color.get("red", 0.0))
    g = _norm_channel(color.get("green", 0.0))
    b = _norm_channel(color.get("blue", 0.0))
    if r < 0.60:
        return False
    if (r - g) < 0.14 or (r - b) < 0.14:
        return False
    # Exclude warm yellows / soft oranges (e.g. #ffe599, #fce5cd, #f9cb9c)
    # where green is noticeably above blue.
    if g >= 0.72 and (g - b) >= 0.12:
        return False
    return True


def build_header_index_map(header_values: list[str]) -> dict[str, int]:
    """Lowercase header name -> first 0-based column index."""
    out: dict[str, int] = {}
    for idx, raw in enumerate(header_values):
        key = str(raw or "").strip().lower()
        if key and key not in out:
            out[key] = idx
    return out


def parse_grid_response(response: dict[str, Any]) -> list[GridRow]:
    """Parse the JSON response of ``spreadsheets().get(..., includeGridData=True)``."""
    sheets = response.get("sheets") or []
    if not sheets:
        return []
    data_blocks = (sheets[0].get("data") or [])
    if not data_blocks:
        return []
    return _parse_grid_block(data_blocks[0] or {})


def _parse_grid_block(
    block: dict[str, Any], *, empty_rows: bool = False
) -> list[GridRow]:
    """One requested range of a grid response, as rows. ``empty_rows`` also
    returns rows at the end that have no cells: one of them can be hidden."""
    start_row = int(block.get("startRow") or 0)
    row_meta = block.get("rowMetadata") or []
    row_data = list(block.get("rowData") or [])
    if empty_rows:
        row_data += [{}] * (len(row_meta) - len(row_data))

    rows: list[GridRow] = []
    for idx, rd in enumerate(row_data):
        meta = row_meta[idx] if idx < len(row_meta) and isinstance(row_meta[idx], dict) else {}
        cells = (rd or {}).get("values") or []
        values: list[str] = []
        strike_cols: set[int] = set()
        bg_rgb: dict[int, dict[str, float]] = {}
        bg_hex: dict[int, str] = {}
        fg_hex: dict[int, str] = {}
        notes: dict[int, str] = {}

        for col_idx, cell in enumerate(cells):
            cell = cell or {}
            formatted = cell.get("formattedValue")
            values.append("" if formatted is None else str(formatted))

            note = (cell.get("note") or "").strip()
            if note:
                notes[col_idx] = note

            eff = cell.get("effectiveFormat") or {}
            bg = eff.get("backgroundColor")
            if isinstance(bg, dict) and bg:
                hx = rgb_to_hex(bg, ignore_white=True)
                if hx:
                    bg_rgb[col_idx] = {
                        "red": _norm_channel(bg.get("red", 0.0)),
                        "green": _norm_channel(bg.get("green", 0.0)),
                        "blue": _norm_channel(bg.get("blue", 0.0)),
                    }
                    bg_hex[col_idx] = hx

            tf = eff.get("textFormat") or {}
            if tf.get("strikethrough") is True:
                strike_cols.add(col_idx)
            fg = tf.get("foregroundColor")
            if isinstance(fg, dict) and fg:
                fg_hx = rgb_to_hex(fg, ignore_white=False)
                # Ignore standard black text so only colored text stands out.
                if fg_hx and fg_hx != "#000000":
                    fg_hex[col_idx] = fg_hx

        # Trim trailing empty strings from values to match values().get shape.
        while values and values[-1] == "":
            values.pop()

        rows.append(
            GridRow(
                row_number=start_row + idx + 1,
                hidden_by_user=bool(meta.get("hiddenByUser")),
                hidden_by_filter=bool(meta.get("hiddenByFilter")),
                values=values,
                strikethrough_cols=strike_cols,
                bg_rgb_by_col=bg_rgb,
                bg_hex_by_col=bg_hex,
                fg_hex_by_col=fg_hex,
                notes_by_col=notes,
            )
        )
    return rows


def read_sheet_grid(
    svc,
    *,
    sheet_id: str,
    tab_title: str,
    cell_range: str = "A1:Z250",
) -> list[GridRow]:
    """Fetch values + row visibility + cell formatting + notes for one range."""
    resp = (
        svc.spreadsheets()
        .get(
            spreadsheetId=sheet_id,
            ranges=[_qualify(tab_title, cell_range)],
            includeGridData=True,
            fields=GRID_FIELDS,
        )
        .execute()
    )
    return parse_grid_response(resp or {})


def read_row_flags(
    svc,
    *,
    sheet_id: str,
    tab_title: str,
    row_ranges: list[tuple[int, int]],
    first_col: str,
    last_col: str,
) -> list[GridRow]:
    """Values, visibility and cancellation marks for a few stretches of rows.

    ``row_ranges`` are 1-based and inclusive. Column indexes in the result
    count from ``first_col``. Use this when only some rows matter: asking for
    the formatting of a whole large tab takes more than a gigabyte.
    """
    resp = (
        svc.spreadsheets()
        .get(
            spreadsheetId=sheet_id,
            ranges=[
                _qualify(tab_title, f"{first_col}{first}:{last_col}{last}")
                for first, last in row_ranges
            ],
            includeGridData=True,
            fields=ROW_FLAG_FIELDS,
            prettyPrint=False,
        )
        .execute(num_retries=2)
    )
    return [
        row
        for sheet in (resp or {}).get("sheets") or []
        for block in sheet.get("data") or []
        for row in _parse_grid_block(block or {}, empty_rows=True)
    ]


def narrow_row(row: GridRow, columns: list[int]) -> GridRow:
    """The same row holding only ``columns``, renumbered from 0."""
    return GridRow(
        row_number=row.row_number,
        hidden_by_user=row.hidden_by_user,
        values=[row.values[c] if c < len(row.values) else "" for c in columns],
        strikethrough_cols={
            i for i, c in enumerate(columns) if c in row.strikethrough_cols
        },
        bg_rgb_by_col={
            i: row.bg_rgb_by_col[c]
            for i, c in enumerate(columns)
            if c in row.bg_rgb_by_col
        },
        notes_by_col={
            i: row.notes_by_col[c]
            for i, c in enumerate(columns)
            if c in row.notes_by_col
        },
    )


def row_cancellation_reason(
    grid_row: GridRow,
    header_index_map: dict[str, int],
    *,
    check_red_bg: bool = True,
) -> str | None:
    """Return a short reason string if this sheet row represents a cancelled shift."""
    if grid_row.hidden_by_user:
        return "hidden_by_user"

    core_cols = [
        idx
        for name, idx in header_index_map.items()
        if name in _CORE_EVENT_HEADERS
    ]
    for idx in core_cols:
        if idx in grid_row.strikethrough_cols:
            val = grid_row.values[idx].strip() if idx < len(grid_row.values) else ""
            if val:
                return "strikethrough"

    date_or_addr_cols = [
        idx
        for name, idx in header_index_map.items()
        if name in _DATE_OR_ADDRESS_HEADERS
    ]
    if check_red_bg:
        for idx in date_or_addr_cols:
            if is_red_cancelled_bg(grid_row.bg_rgb_by_col.get(idx)):
                return "red_fill"

    for idx in date_or_addr_cols:
        val = grid_row.values[idx] if idx < len(grid_row.values) else ""
        note = grid_row.notes_by_col.get(idx, "")
        if _CANCELLED_TEXT_RE.search(val) or _CANCELLED_TEXT_RE.search(note):
            return "cancelled_text"

    return None


def is_ba_struck_through(
    grid_row: GridRow,
    header_index_map: dict[str, int],
) -> bool:
    """True when the BA Name cell itself is struck through (BA dropped, store still active)."""
    for name, idx in header_index_map.items():
        if name in _BA_NAME_HEADERS and idx in grid_row.strikethrough_cols:
            val = grid_row.values[idx].strip() if idx < len(grid_row.values) else ""
            if val:
                return True
    return False


def format_grid_flags(grid_row: GridRow, *, max_col: int = 16) -> str:
    """Compact human-readable formatting summary for read-only sheet peeks."""
    parts: list[str] = []
    if grid_row.hidden_by_user:
        parts.append("hiddenByUser=True")
    if grid_row.hidden_by_filter:
        parts.append("hiddenByFilter=True")
    strike = sorted(c for c in grid_row.strikethrough_cols if c < max_col)
    if strike:
        parts.append(f"strike={strike}")
    bg = {c: hx for c, hx in sorted(grid_row.bg_hex_by_col.items()) if c < max_col}
    if bg:
        parts.append(f"bg={bg}")
    fg = {c: hx for c, hx in sorted(grid_row.fg_hex_by_col.items()) if c < max_col}
    if fg:
        parts.append(f"fg={fg}")
    notes = {c: txt for c, txt in sorted(grid_row.notes_by_col.items()) if c < max_col}
    if notes:
        parts.append(f"notes={notes}")
    return " ".join(parts)
