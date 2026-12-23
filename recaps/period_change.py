"""One rule for "how much did this change since last period?".

Every report, export and email prints a change through this module, so a
figure is either worth comparing everywhere or nowhere.

- A side with fewer than ``SPARSE_BASE_MIN_RECAPS`` approved recaps is too
  thin: no change is shown and ``note`` says why.
- "New" is only for a prior period with no approved recaps at all.
- Past ``MAX_PERCENT`` the percentage stops meaning anything, so the label
  names the earlier number instead ("Up from 80").
- A change in a rate is in points, and needs ``POINTS_MIN_BASE`` behind it
  on both sides.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

MAX_PERCENT = 500
POINTS_MIN_BASE = 100

# ``previous_window`` in words, for whoever reads a figure next to its earlier one.
PREVIOUS_PERIOD = (
    "a whole calendar month, quarter or year is compared with the whole one before "
    "it, any other dates with the same number of days just before them"
)


@dataclass(frozen=True)
class Change:
    """``kind``: change, flat, new, large, hidden or none."""

    kind: str
    label: str = ""
    direction: str = ""
    value: float | None = None
    note: str = ""

    @property
    def shown_value(self) -> float | None:
        """The number to print, or None when no percentage/points may show."""
        return self.value if self.kind in ("change", "flat") else None


NONE = Change("none")


def whole_period(start: date, end: date) -> str:
    """"month", "quarter" or "year" when the dates are exactly one calendar
    month, quarter or year; "" for any other dates."""
    if start.day != 1 or (end + timedelta(days=1)).day != 1 or end < start:
        return ""
    months = (end.year - start.year) * 12 + end.month - start.month + 1
    if months == 1:
        return "month"
    if months == 3 and start.month in (1, 4, 7, 10):
        return "quarter"
    if months == 12 and start.month == 1:
        return "year"
    return ""


def previous_window(start: date, end: date) -> tuple[date, date]:
    """The dates a period is compared with.

    A whole calendar month, quarter or year is compared with the whole month,
    quarter or year before it. Any other period is compared with the same
    number of days ending the day before it starts.
    """
    prev_end = start - timedelta(days=1)
    whole = whole_period(start, end)
    if whole == "month":
        return prev_end.replace(day=1), prev_end
    if whole == "quarter":
        return date(prev_end.year, prev_end.month - 2, 1), prev_end
    if whole == "year":
        return date(prev_end.year, 1, 1), prev_end
    return prev_end - (end - start), prev_end


def min_recaps() -> int:
    from recaps import tenant_overview

    return tenant_overview.SPARSE_BASE_MIN_RECAPS


def _recaps(count: int) -> str:
    return f"{count:,} approved recap{'' if count == 1 else 's'}"


def _thin(current_count: int, previous_count: int, prior_label: str) -> Change | None:
    need = min_recaps()
    if previous_count < need:
        side, count = prior_label, previous_count
    elif current_count < need:
        side, count = "this period", current_count
    else:
        return None
    return Change(
        "hidden",
        note=(
            f"No change shown: {side} had {_recaps(count)}. "
            f"A comparison needs at least {need}."
        ),
    )


def percent_change(
    current: float | None,
    previous: float | None,
    *,
    current_count: int,
    previous_count: int,
    prior_label: str = "the prior period",
) -> Change:
    """Change in a total. Counts are approved recaps on each side."""
    if current is None or previous is None or (not current and not previous):
        return NONE
    if not previous_count:
        return Change(
            "new",
            label="New",
            note=f"No approved recaps in {prior_label}, so there is nothing to compare.",
        )
    thin = _thin(current_count, previous_count, prior_label)
    if thin:
        return thin
    if not previous:
        return Change("hidden", note=f"No change shown: 0 in {prior_label}.")
    pct = (current - previous) / previous * 100
    if abs(pct) < 0.5:
        return Change("flat", label="No change", value=0.0)
    direction = "up" if pct > 0 else "down"
    if abs(pct) > MAX_PERCENT:
        return Change("large", label=f"Up from {previous:,.0f}", direction=direction)
    return Change(
        "change", label=f"{pct:+.0f}%", direction=direction, value=round(pct, 1)
    )


def point_change(
    current: float | None,
    previous: float | None,
    *,
    current_count: int,
    previous_count: int,
    current_base: int | None = None,
    previous_base: int | None = None,
    prior_label: str = "the prior period",
) -> Change:
    """Change in a rate, in percentage points. Never "New", never a percent."""
    if current is None or previous is None:
        return NONE
    thin = _thin(current_count, previous_count, prior_label)
    if thin:
        return thin
    for side, base in ((prior_label, previous_base), ("this period", current_base)):
        if base is not None and base < POINTS_MIN_BASE:
            return Change(
                "hidden",
                note=(
                    f"No change shown: the rate for {side} rests on {base:,} people "
                    f"or samples. A comparison needs at least {POINTS_MIN_BASE}."
                ),
            )
    points = round(current - previous, 1)
    if abs(points) < 0.2:
        return Change("flat", label="No change", value=0.0)
    return Change(
        "change",
        label=f"{points:+.1f} pts",
        direction="up" if points > 0 else "down",
        value=points,
    )
