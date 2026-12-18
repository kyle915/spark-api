"""Spreadsheet CSV formula-injection neutralization helpers.

Any cell value starting with ``=``, ``+``, ``-``, ``@``, ``\\t``, or ``\\r`` can
be interpreted as an executable formula by Excel or Google Sheets. Numeric
values (including formatted negative numbers/currencies/percentages like
``-12.4%`` or ``-$45.00``) are left untouched so spreadsheet math still works;
every other dangerous leading character is prefixed with a single quote ``'``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import Any

_SAFE_NEGATIVE_NUM_RE = re.compile(r"^-\$?\d[\d,]*(?:\.\d+)?%?$")
_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula injection on string cells."""
    if value is None or isinstance(value, (int, float, Decimal, bool)):
        return value
    if not isinstance(value, str):
        value = str(value)
    if not value:
        return value
    if value[0] in _DANGEROUS_PREFIXES:
        if value[0] == "-" and _SAFE_NEGATIVE_NUM_RE.fullmatch(value.strip()):
            return value
        return f"'{value}"
    return value


def safe_csv_row(row: Iterable[Any]) -> list[Any]:
    """Apply :func:`safe_csv_cell` to every cell in a CSV row."""
    return [safe_csv_cell(cell) for cell in row]
