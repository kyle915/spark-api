"""What a client's tab holds when Google Sheets fails while it is refreshed.

The tab is the client's, so a failed run must leave yesterday's rows in it and
a good one must leave nothing of them behind.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest import mock

import pytest
from googleapiclient.errors import HttpError

from ambassadors.tests.base import AmbassadorsGraphQLTestCase
from recaps import girlbeer_summary_export, ld_recaps_export, ld_summary_export, recap_sheet_export

URL = "https://docs.google.com/spreadsheets/d/abc123/edit"


class _Call:
    def __init__(self, work):
        self.work = work

    def execute(self, num_retries=0):
        for attempt in range(num_retries + 1):
            try:
                return self.work()
            except HttpError:
                if attempt == num_retries:
                    raise


class FakeSheet:
    """One tab, with the parts of the Sheets API the exporters use."""

    def __init__(self, tab, cells, *, failed_writes=0):
        self.tab, self.cells, self.failed_writes = tab, cells, failed_writes

    def spreadsheets(self):
        return self

    def values(self):
        return SimpleNamespace(get=self._read, clear=self._clear, update=self._write)

    def get(self, **_kwargs):
        return _Call(lambda: {"sheets": [{"properties": {"title": self.tab, "sheetId": 7}}]})

    def batchUpdate(self, **_kwargs):
        return _Call(dict)

    def _area(self, range):
        """Row and column slices of ``'Tab'!A2:C``, ``!1:1`` or ``!A1``."""
        start, _, end = range.split("!")[1].partition(":")
        numbers = [int(n) for n in re.findall(r"\d+", f"{start}:{end}")]
        width = 0
        for letter in re.sub(r"\d", "", end):
            width = width * 26 + ord(letter) - 64
        rows = slice(numbers[0] - 1 if numbers else 0, numbers[1] if len(numbers) > 1 else None)
        return rows, slice(0, width or None)

    def _read(self, *, range, **_kwargs):
        rows, cols = self._area(range)
        return _Call(lambda: {"values": [r[cols] for r in self.cells[rows]]})

    def _clear(self, *, range, **_kwargs):
        rows, cols = self._area(range)

        def work():
            for row in self.cells[rows]:
                row[cols] = [""] * len(row[cols])

        return _Call(work)

    def _write(self, *, range, body, **_kwargs):
        first = self._area(range)[0].start

        def work():
            if self.failed_writes:
                self.failed_writes -= 1
                raise HttpError(SimpleNamespace(status=503, reason="backend error"), b"{}")
            for r, row in enumerate(body["values"], start=first):
                while len(self.cells) <= r:
                    self.cells.append([])
                have = self.cells[r]
                have += [""] * (len(row) - len(have))
                for c, value in enumerate(row):
                    if value is not None:  # Google leaves the cell as it was
                        have[c] = value

        return _Call(work)

    def text(self):
        return [[str(v) for v in row] for row in self.cells]


@pytest.mark.django_db
class TestATabBeingRefreshed(AmbassadorsGraphQLTestCase):
    @pytest.fixture(autouse=True)
    def brand(self, db):
        self.tenant = self.create_tenant(name="Sheet Brand")

    def _run(self, which, *, failed_writes):
        header = ["Date", "Store", "Notes"]
        old = [header] + [[f"old {r}.{c}" for c in range(60)] for r in range(200)]
        module, write, tab = {
            "ld recaps": (ld_recaps_export, ld_recaps_export.write_ld_recaps, "Spark Recaps"),
            "ld summary": (ld_summary_export, ld_summary_export.write_ld_summary, "Spark Summary"),
            "summary": (girlbeer_summary_export, girlbeer_summary_export.write_girlbeer_summary, "Summary"),
            "demo recaps": (
                recap_sheet_export, recap_sheet_export.export_tenant_recaps_to_sheet, "Demo Recaps",
            ),
        }[which]
        if which == "demo recaps":
            old = [row[:3] for row in old]
            old[1].append("the client's own note")
        sheet = FakeSheet(tab, old, failed_writes=failed_writes)
        with (
            mock.patch.object(module, "_service", return_value=sheet),
            mock.patch.object(
                recap_sheet_export, "rows_for_header", return_value=[["12/01/2026", None, "new"]]
            ),
        ):
            return write(self.tenant, tab=tab, sheet_url=URL), sheet

    @pytest.mark.parametrize("which", ["ld recaps", "ld summary", "summary", "demo recaps"])
    def test_keeps_its_old_rows_when_the_write_fails(self, which):
        result, sheet = self._run(which, failed_writes=99)
        assert (result["ok"], result["status"]) == (False, 503)
        assert sheet.text()[1][0] == "old 0.0" and sheet.text()[200][2] == "old 199.2"

    @pytest.mark.parametrize("which", ["ld recaps", "ld summary", "summary", "demo recaps"])
    def test_gets_only_new_rows_after_a_short_outage(self, which):
        result, sheet = self._run(which, failed_writes=1)
        assert result["ok"] is True
        assert not any(value.startswith("old ") for row in sheet.text() for value in row)

    def test_only_the_columns_under_the_heading_change(self):
        _result, sheet = self._run("demo recaps", failed_writes=0)
        assert sheet.text()[:3] == [
            ["Date", "Store", "Notes"],
            ["12/01/2026", "", "new", "the client's own note"],
            ["", "", ""],
        ]
