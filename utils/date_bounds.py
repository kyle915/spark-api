"""Index-friendly UTC date-range query helpers.

Django's ``__date``, ``__date__gte``, and ``__date__lte`` lookups wrap the
timestamp column in ``(col AT TIME ZONE 'UTC')::date``, which defeats B-tree
indexes on ``DateTimeField`` columns and forces sequential scans in Postgres.

Because Spark runs with ``TIME_ZONE = "UTC"`` and ``USE_TZ = True``, an
inclusive UTC calendar date range ``[start, end]`` is mathematically
identical to ``col >= YYYY-MM-DD 00:00:00+00:00`` and
``col < (end + 1 day) 00:00:00+00:00``, which scans the column's B-tree index
directly.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.db.models import Q


def _coerce_date(value: date | datetime | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if "T" in raw or " " in raw:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    return date.fromisoformat(raw[:10])


def date_gte_bound(value: date | datetime | str) -> datetime:
    """Inclusive UTC start-of-day bound for ``col >= start``."""
    day = _coerce_date(value)
    return datetime.combine(day, time.min, tzinfo=dt_timezone.utc)


def date_lt_next_bound(value: date | datetime | str) -> datetime:
    """Exclusive UTC start-of-next-day bound for ``col < end + 1 day``."""
    day = _coerce_date(value) + timedelta(days=1)
    return datetime.combine(day, time.min, tzinfo=dt_timezone.utc)


def exact_date_q(field: str, value: date | datetime | str) -> Q:
    """Index-friendly equivalent of ``Q(**{f"{field}__date": value})``."""
    return Q(
        **{
            f"{field}__gte": date_gte_bound(value),
            f"{field}__lt": date_lt_next_bound(value),
        }
    )


def date_range_q(
    field: str,
    *,
    start: date | datetime | str | None = None,
    end: date | datetime | str | None = None,
) -> Q:
    """Index-friendly equivalent of inclusive ``__date__gte`` / ``__date__lte``."""
    kwargs: dict[str, datetime] = {}
    if start is not None:
        kwargs[f"{field}__gte"] = date_gte_bound(start)
    if end is not None:
        kwargs[f"{field}__lt"] = date_lt_next_bound(end)
    return Q(**kwargs)
