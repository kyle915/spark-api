"""An invented Google Sheets behind the real client library.

``FakeSheets`` answers the HTTP requests ``googleapiclient`` makes, so a test
checks the request that would really be sent (ranges, fields, direction) and
gets back only what that request asked for.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from urllib.parse import parse_qs, unquote, urlsplit

import httplib2
from googleapiclient.discovery import build_from_document

from utils.sheets_mirror import _light_document


def cell(text="", *, strike=False, bg=None, note=""):
    """A cell with formatting. A plain string is a cell without any."""
    return {"text": text, "strike": strike, "bg": bg, "note": note}


def _text(value) -> str:
    return value["text"] if isinstance(value, dict) else value


def _column(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


class TooManyRequests(Exception):
    """Raise from ``before_answer`` to refuse a request the way Google does."""


class FakeSheets:
    """``tabs`` maps (spreadsheet id, tab title) to rows of cells."""

    def __init__(self, tabs, *, hidden=None):
        self.tabs = {key: [list(row) for row in rows] for key, rows in tabs.items()}
        self.hidden = hidden or {}  # same key -> set of hidden row numbers
        self.broken: set = set()
        self.requests: list[dict] = []
        # Called with each request before it is answered, to edit mid-run.
        self.before_answer: Callable[[dict], None] | None = None

    def service(self):
        return build_from_document(_light_document(), http=self)

    # What googleapiclient expects of an httplib2.Http.
    redirect_codes = frozenset()

    def close(self):
        pass

    def request(self, uri, method="GET", body=None, headers=None, **_kwargs):
        url = urlsplit(uri)
        query = parse_qs((body or "") if method == "POST" else url.query)
        sheet_id, _, tail = unquote(url.path).partition("/spreadsheets/")[2].partition("/")
        ranges = query.get("ranges", [])
        asked = {"sheet_id": sheet_id, "formatting": not tail, "ranges": ranges}
        try:
            if self.before_answer:
                self.before_answer(asked)
            if tail == "values:batchGet":
                columns = query.get("majorDimension") == ["COLUMNS"]
                answer = {
                    "valueRanges": [self._values(sheet_id, a1, columns) for a1 in ranges]
                }
            elif not tail:
                answer = {
                    "sheets": [{"data": [self._grid(sheet_id, a1) for a1 in ranges]}]
                }
            else:
                raise AssertionError(f"unexpected request: {tail}")
            status, content = 200, json.dumps(answer).encode()
        except KeyError as exc:
            status, content = 400, json.dumps({"error": {"message": str(exc)}}).encode()
        except TooManyRequests:
            status, content = 429, b'{"error": {"message": "Quota exceeded"}}'
        self.requests.append({**asked, "bytes": len(content)})
        return (
            httplib2.Response({"status": status, "content-type": "application/json"}),
            content,
        )

    def _area(self, sheet_id, a1):
        parts = re.fullmatch(r"'(.*)'!([A-Z]+)(\d+):([A-Z]+)(\d*)", a1)
        assert parts, a1
        title, first_col, first_row, last_col, last_row = parts.groups()
        key = (sheet_id, title)
        if key in self.broken or key not in self.tabs:
            raise KeyError(a1)
        rows = self.tabs[key]
        numbers = range(int(first_row), min(int(last_row or len(rows)), len(rows)) + 1)
        left, right = _column(first_col) - 1, _column(last_col)
        return key, left, [(n, rows[n - 1][left:right]) for n in numbers]

    def _values(self, sheet_id, a1, columns):
        _key, _left, rows = self._area(sheet_id, a1)
        table = [[_text(value) for value in row] for _number, row in rows]
        if columns:
            width = max((len(row) for row in table), default=0)
            table = [
                [row[i] if i < len(row) else "" for row in table] for i in range(width)
            ]
        for line in table:
            while line and line[-1] == "":
                line.pop()
        while table and not table[-1]:
            table.pop()
        return {"range": a1, **({"values": table} if table else {})}

    def _grid(self, sheet_id, a1):
        key, left, rows = self._area(sheet_id, a1)
        hidden = self.hidden.get(key, set())
        return {
            "startRow": rows[0][0] - 1 if rows else 0,
            "startColumn": left,
            "rowMetadata": [
                {"hiddenByUser": True} if number in hidden else {} for number, _ in rows
            ],
            "rowData": self._row_data([row for _, row in rows]),
        }

    def _row_data(self, rows):
        """Rows without any cell are left out at the end of a range."""
        while rows and not any(isinstance(v, dict) or v for v in rows[-1]):
            rows = rows[:-1]
        return [{"values": [self._grid_cell(v) for v in row]} for row in rows]

    @staticmethod
    def _grid_cell(value):
        styled = value if isinstance(value, dict) else cell(value)
        out: dict = {
            "effectiveFormat": {
                "backgroundColor": styled["bg"] or {"red": 1, "green": 1, "blue": 1},
                "textFormat": {"strikethrough": styled["strike"]},
            }
        }
        if styled["text"]:
            out["formattedValue"] = styled["text"]
        if styled["note"]:
            out["note"] = styled["note"]
        return out
