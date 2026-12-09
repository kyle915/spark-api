"""Clock-in GPS geofence verification & out-of-bounds distance helpers.

Zero DB migrations: distances are computed live from ``Attendance.coordinates``
against ``Event.coordinates`` (falling back to ``Event.request.coordinates``).
"""

from __future__ import annotations

import math
from typing import Any

GEOFENCE_THRESHOLD_MILES = 0.5
_EARTH_RADIUS_MILES = 3958.7613


def extract_coords(raw: Any) -> tuple[float, float] | None:
    """Parse ``(lat, lng)`` floats from common coordinate shapes, or ``None``.

    Supports:
      * ``[lat, lng]`` / ``(lat, lng)``
      * ``{"lat": ..., "lng": ...}`` (or ``"latitude"`` / ``"longitude"``)
      * ``"lat,lng"``

    Rejects non-finite values, out-of-range coordinates, and ``(0, 0)``.
    """
    if raw is None:
        return None

    lat_raw: Any = None
    lng_raw: Any = None

    if isinstance(raw, dict):
        lat_raw = raw.get("lat") if "lat" in raw else raw.get("latitude")
        lng_raw = raw.get("lng") if "lng" in raw else raw.get("longitude")
    elif isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return None
        lat_raw, lng_raw = parts[0], parts[1]
    elif isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            return None
        lat_raw, lng_raw = raw[0], raw[1]
    else:
        return None

    if lat_raw is None or lng_raw is None or isinstance(lat_raw, bool) or isinstance(lng_raw, bool):
        return None

    try:
        lat = float(lat_raw)
        lng = float(lng_raw)
    except (TypeError, ValueError):
        return None

    if math.isnan(lat) or math.isnan(lng) or math.isinf(lat) or math.isinf(lng):
        return None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    return (lat, lng)


def event_venue_coords(event: Any) -> tuple[float, float] | None:
    """Resolve ``(lat, lng)`` for an ``Event`` (own coordinates, then parent request)."""
    if event is None:
        return None

    coords = extract_coords(getattr(event, "coordinates", None))
    if coords is not None:
        return coords

    has_req_id = hasattr(event, "request_id")
    if not has_req_id or getattr(event, "request_id", None) is not None:
        req = getattr(event, "request", None)
        if req is not None:
            return extract_coords(getattr(req, "coordinates", None))
    return None


def haversine_miles(a_raw: Any, b_raw: Any) -> float | None:
    """Great-circle distance in miles between two coordinates, rounded to 2dp."""
    a = extract_coords(a_raw)
    b = extract_coords(b_raw)
    if a is None or b is None:
        return None

    lat1, lng1 = a
    lat2, lng2 = b
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    h = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lambda / 2.0) ** 2
    )
    h = min(1.0, max(0.0, h))
    c = 2.0 * math.atan2(math.sqrt(h), math.sqrt(1.0 - h))
    return round(_EARTH_RADIUS_MILES * c, 2)


def geofence_distance_miles(clock_coords: Any, event: Any) -> float | None:
    """Great-circle distance in miles (2dp) between clock-in GPS and venue coords."""
    venue = event_venue_coords(event)
    if venue is None:
        return None
    return haversine_miles(clock_coords, venue)


def geofence_mismatch_miles(
    clock_coords: Any,
    event: Any,
    *,
    threshold_miles: float = GEOFENCE_THRESHOLD_MILES,
) -> float | None:
    """Return distance in miles if ``clock_coords`` exceeds ``threshold_miles`` from venue."""
    dist = geofence_distance_miles(clock_coords, event)
    if dist is not None and dist > threshold_miles:
        return dist
    return None
