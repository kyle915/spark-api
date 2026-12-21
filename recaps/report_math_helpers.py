"""Pure goal-pace and forecast math helpers for recap reports.

Extracted from :mod:`recaps.report_types` with zero behavior change; every
symbol is re-exported identically from ``recaps.report_types``.
"""

from __future__ import annotations

import math
from datetime import date, timedelta


def _pace_pct(current: int, target: int) -> float:
    """``current / target * 100`` to 1 dp, or ``0.0`` when target ``<= 0``.

    Uncapped on purpose: a client that beat its goal should read above
    100% rather than be clamped.
    """
    if target <= 0:
        return 0.0
    return round(current / target * 100, 1)


_GOAL_CANCELLED_STATUS_SLUGS = frozenset(
    {"cancelled", "canceled", "rejected", "declined"}
)


def _compute_goal_forecast(
    *,
    year: int,
    today: date,
    target: int,
    current: int,
    recent_30: int,
    completed_demos: int,
    scheduled_demos_remaining: int,
    fallback_val_90: int = 0,
    fallback_demos_90: int = 0,
) -> dict:
    """Pure annual goal forecast calculator (pace gap, ETA, required run-rate, demos needed)."""
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    days_in_year = (year_end - year_start).days + 1
    pace = _pace_pct(current, target)

    if year < today.year:
        expected_pace_pct = 100.0
        remaining_days = 0
        daily_rate = 0.0
        projected_year_end = current
    elif year > today.year:
        expected_pace_pct = 0.0
        remaining_days = days_in_year
        daily_rate = 0.0
        projected_year_end = current
    else:
        elapsed_days = max(1, (today - year_start).days + 1)
        remaining_days = max(0, (year_end - today).days)
        expected_pace_pct = round((elapsed_days / days_in_year) * 100.0, 1)
        ytd_rate = current / elapsed_days
        trail_start = max(year_start, today - timedelta(days=29))
        trail_days = max(1, (today - trail_start).days + 1)
        trail_rate = recent_30 / trail_days
        daily_rate = (
            ytd_rate if elapsed_days <= 30 else (0.5 * ytd_rate + 0.5 * trail_rate)
        )
        projected_year_end = int(round(current + daily_rate * remaining_days))

    remaining_needed = max(0, target - current) if target > 0 else 0
    pace_gap_pts = round(pace - expected_pace_pct, 1) if target > 0 else 0.0

    if target <= 0:
        pace_status = "on_track"
    elif pace >= 100.0:
        pace_status = "met"
    elif pace_gap_pts >= 5.0:
        pace_status = "ahead"
    elif pace_gap_pts >= -5.0:
        pace_status = "on_track"
    elif pace_gap_pts >= -15.0:
        pace_status = "at_risk"
    else:
        pace_status = "behind"

    projected_hit_date: str | None = None
    if target > 0 and current < target and daily_rate > 0:
        days_to_hit = math.ceil(remaining_needed / daily_rate)
        if days_to_hit <= 3650:
            projected_hit_date = (today + timedelta(days=days_to_hit)).isoformat()

    if remaining_needed <= 0 or year < today.year:
        required_monthly_rate = 0
    elif year > today.year:
        required_monthly_rate = int(round(remaining_needed / 12.0))
    elif remaining_days <= 0:
        required_monthly_rate = remaining_needed
    else:
        required_monthly_rate = int(
            round(remaining_needed / max(1.0, remaining_days / 30.4375))
        )

    avg_per_demo: float | None = None
    if completed_demos > 0 and current > 0:
        avg_per_demo = round(current / completed_demos, 1)
    elif fallback_demos_90 > 0 and fallback_val_90 > 0:
        avg_per_demo = round(fallback_val_90 / fallback_demos_90, 1)

    estimated_demos_needed: int | None = None
    if target > 0 and avg_per_demo is not None and avg_per_demo > 0:
        estimated_demos_needed = math.ceil(remaining_needed / avg_per_demo)

    return {
        "pace_pct": pace,
        "expected_pace_pct": expected_pace_pct,
        "pace_gap_pts": pace_gap_pts,
        "pace_status": pace_status,
        "projected_year_end": projected_year_end,
        "projected_hit_date": projected_hit_date,
        "remaining_needed": remaining_needed,
        "required_monthly_rate": required_monthly_rate,
        "avg_per_demo": avg_per_demo,
        "estimated_demos_needed": estimated_demos_needed,
        "scheduled_demos_remaining": int(scheduled_demos_remaining),
    }
