from datetime import date

import pytest

from recaps.period_change import percent_change, point_change, previous_window

OK = {"current_count": 40, "previous_count": 30}


@pytest.mark.parametrize(
    "current,previous,counts,kind,label",
    [
        (1493, 1204, OK, "change", "+24%"),
        (600, 1200, OK, "change", "-50%"),
        (1000, 1001, OK, "flat", "No change"),
        (1100, 80, OK, "large", "Up from 80"),
        (480, 80, OK, "change", "+500%"),
        (120, 0, {"current_count": 12, "previous_count": 0}, "new", "New"),
        (120, 30, {"current_count": 12, "previous_count": 9}, "hidden", ""),
        (120, 30, {"current_count": 9, "previous_count": 12}, "hidden", ""),
        (50, 0, OK, "hidden", ""),
        (0, 0, OK, "none", ""),
        (None, 10, OK, "none", ""),
    ],
)
def test_percent_change(current, previous, counts, kind, label):
    change = percent_change(current, previous, **counts)
    assert (change.kind, change.label) == (kind, label)
    assert (change.shown_value is not None) == (kind in ("change", "flat"))


def test_hidden_change_says_why():
    note = percent_change(
        50, 5, current_count=20, previous_count=1, prior_label="the prior 30 days"
    ).note
    assert note == (
        "No change shown: the prior 30 days had 1 approved recap. "
        "A comparison needs at least 10."
    )


@pytest.mark.parametrize(
    "current,previous,bases,kind,label",
    [
        (22.4, 21.0, (2045, 1500), "change", "+1.4 pts"),
        (20.0, 24.5, (2045, 1500), "change", "-4.5 pts"),
        (20.0, 20.1, (2045, 1500), "flat", "No change"),
        (20.0, 40.0, (2045, 99), "hidden", ""),
        (20.0, 40.0, (99, 2045), "hidden", ""),
        (20.0, 40.0, (None, None), "change", "-20.0 pts"),
        (None, 40.0, (2045, 1500), "none", ""),
    ],
)
def test_point_change(current, previous, bases, kind, label):
    change = point_change(
        current,
        previous,
        current_base=bases[0],
        previous_base=bases[1],
        current_count=OK["current_count"],
        previous_count=OK["previous_count"],
    )
    assert (change.kind, change.label) == (kind, label)


def test_point_change_is_never_new():
    change = point_change(20.0, 0.0, current_count=20, previous_count=0)
    assert change.kind == "hidden"


@pytest.mark.parametrize(
    "start,end,expected",
    [
        # A whole calendar month: the calendar month before, whatever its length.
        ("2026-10-01", "2026-10-31", ("2026-09-01", "2026-09-30")),
        ("2026-03-01", "2026-03-31", ("2026-02-01", "2026-02-28")),
        ("2028-03-01", "2028-03-31", ("2028-02-01", "2028-02-29")),
        ("2026-02-01", "2026-02-28", ("2026-01-01", "2026-01-31")),
        ("2027-01-01", "2027-01-31", ("2026-12-01", "2026-12-31")),
        # A whole calendar quarter: the quarter before, whatever its length.
        ("2026-07-01", "2026-09-30", ("2026-04-01", "2026-06-30")),
        ("2026-04-01", "2026-06-30", ("2026-01-01", "2026-03-31")),
        ("2028-04-01", "2028-06-30", ("2028-01-01", "2028-03-31")),
        ("2027-01-01", "2027-03-31", ("2026-10-01", "2026-12-31")),
        ("2026-10-01", "2026-12-31", ("2026-07-01", "2026-09-30")),
        # A whole calendar year: the year before, leap year or not.
        ("2026-01-01", "2026-12-31", ("2025-01-01", "2025-12-31")),
        ("2028-01-01", "2028-12-31", ("2027-01-01", "2027-12-31")),
        ("2029-01-01", "2029-12-31", ("2028-01-01", "2028-12-31")),
        # Three whole months, or twelve, that are not a calendar quarter or year.
        ("2026-02-01", "2026-04-30", ("2025-11-04", "2026-01-31")),
        ("2026-07-01", "2027-06-30", ("2025-07-01", "2026-06-30")),
        ("2027-07-01", "2028-06-30", ("2026-06-30", "2027-06-30")),
        # A quarter or a year still running, or one day off.
        ("2026-10-01", "2026-12-22", ("2026-07-10", "2026-09-30")),
        ("2026-01-01", "2026-12-30", ("2025-01-02", "2025-12-31")),
        ("2026-01-02", "2026-12-31", ("2025-01-03", "2026-01-01")),
        # Anything else: the same number of days, ending the day before.
        ("2026-10-01", "2026-10-30", ("2026-09-01", "2026-09-30")),
        ("2028-02-01", "2028-02-28", ("2028-01-04", "2028-01-31")),
        ("2026-10-02", "2026-10-31", ("2026-09-02", "2026-10-01")),
        ("2026-09-01", "2026-10-31", ("2026-07-02", "2026-08-31")),
        ("2026-10-05", "2026-10-05", ("2026-10-04", "2026-10-04")),
    ],
)
def test_previous_window(start, end, expected):
    window = previous_window(date.fromisoformat(start), date.fromisoformat(end))
    assert tuple(d.isoformat() for d in window) == expected
