"""Where an event goes on a map.

One answer for every map: the event's own ``coordinates`` when it has a real
pair (``source="event"``), otherwise the position looked up from its address
and stored in :class:`events.models.EventMapPoint` (``source="geocoded"``).

Nothing here writes to ``Event.coordinates`` — see ``EventMapPoint`` for why.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from events.geocoding import in_service_area

SOURCE_EVENT = "event"
SOURCE_GEOCODED = "geocoded"

_PUNCT = re.compile(r"[^\w\s#]+")


@dataclass(frozen=True)
class MapPointDetail:
    lat: float
    lng: float
    source: str
    resolved_name: str = ""
    resolved_address: str = ""


def normalise_address(address) -> str:
    """Case, punctuation and spacing folded away, so "123 Main St., Austin"
    and "123 main st austin" are the same address."""
    text = _PUNCT.sub(" ", str(address or "").lower())
    return " ".join(text.split())


def address_hash(address) -> str:
    return hashlib.sha256(normalise_address(address).encode("utf-8")).hexdigest()


def store_context_hash(
    *,
    raw_address: str = "",
    retailer_name: str = "",
    event_name: str = "",
    recap_name: str = "",
    city_or_location: str = "",
    state_code: str = "",
    custom_location_fields: Iterable[tuple[str, str] | str] = (),
) -> str:
    """Canonical SHA-256 over store context when no street address exists.

    Prefixed with ``ctx|v1|`` so it never collides with :func:`address_hash`.
    """
    norm_custom: list[str] = []
    for item in custom_location_fields or ():
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            k = normalise_address(item[0])
            v = normalise_address(item[1])
            if v:
                norm_custom.append(f"{k}={v}")
        else:
            v = normalise_address(item)
            if v:
                norm_custom.append(v)
    norm_custom.sort()
    parts = [
        "ctx",
        "v1",
        normalise_address(raw_address),
        normalise_address(retailer_name),
        normalise_address(event_name),
        normalise_address(recap_name),
        normalise_address(city_or_location),
        normalise_address(state_code),
        ";".join(norm_custom),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def is_lookup_worthy(address) -> bool:
    """A street address, not "TBD" or a bare city: has a digit, length ≥ 8."""
    text = " ".join(str(address or "").split())
    return len(text) >= 8 and any(ch.isdigit() for ch in text)


def own_point(event) -> tuple[float, float] | None:
    """The event's own ``coordinates`` as ``(lat, lng)`` when they are a
    valid pair; None for null / ``[]`` / ``[0, 0]`` / out-of-range, and for
    a point outside North America (a wrong address match, see
    :func:`events.geocoding.in_service_area`)."""
    coords = getattr(event, "coordinates", None)
    if not coords or not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None
    if not in_service_area(coords[0], coords[1]):
        return None
    return float(coords[0]), float(coords[1])


def _stored_point(
    event, row, *, context_hash: str | None = None
) -> tuple[float, float] | None:
    """The looked-up position in ``row`` if it is still about this event's
    current address / store context (an edited address makes the old point stale)."""
    if row is None or row.status != "ok":
        return None
    raw_addr = getattr(event, "address", None)
    if is_lookup_worthy(raw_addr):
        if row.address_hash != address_hash(raw_addr):
            return None
    elif context_hash is not None:
        if row.address_hash not in (context_hash, address_hash(raw_addr)):
            return None
    else:
        has_resolved = bool(
            (getattr(row, "resolved_name", "") or "").strip()
            or (getattr(row, "resolved_address", "") or "").strip()
        )
        if row.address_hash != address_hash(raw_addr) and not has_resolved:
            return None
    if not in_service_area(row.lat, row.lng):
        return None
    return float(row.lat), float(row.lng)


def event_map_point_details(
    events, *, context_hashes: dict[int, str] | None = None
) -> dict[int, MapPointDetail]:
    """``{event_id: MapPointDetail}`` for events that have a position.

    One query for the whole list (zero when every event has its own coordinates).
    """
    from events.models import EventMapPoint

    out: dict[int, MapPointDetail] = {}
    missing = {}
    for event in events:
        point = own_point(event)
        if point is not None:
            out[event.id] = MapPointDetail(
                lat=point[0], lng=point[1], source=SOURCE_EVENT
            )
        else:
            missing[event.id] = event
    if missing:
        rows = EventMapPoint.objects.filter(
            event_id__in=list(missing), status=EventMapPoint.STATUS_OK
        )
        for row in rows:
            ctx_h = context_hashes.get(row.event_id) if context_hashes else None
            point = _stored_point(missing[row.event_id], row, context_hash=ctx_h)
            if point is not None:
                out[row.event_id] = MapPointDetail(
                    lat=point[0],
                    lng=point[1],
                    source=SOURCE_GEOCODED,
                    resolved_name=(getattr(row, "resolved_name", "") or "").strip(),
                    resolved_address=(getattr(row, "resolved_address", "") or "").strip(),
                )
    return out


def event_map_points(events) -> dict[int, tuple[float, float, str]]:
    """``{event_id: (lat, lng, source)}`` for the events that have a position.

    One query for the whole list, however long (none at all when every event
    has its own coordinates). Events with no position are absent.
    """
    return {
        eid: (detail.lat, detail.lng, detail.source)
        for eid, detail in event_map_point_details(events).items()
    }


def event_map_point(event) -> tuple[float, float, str] | None:
    """``(lat, lng, source)`` for one event, or None when it has no position.
    For a list of events use :func:`event_map_points` (one query, not N)."""
    return event_map_points([event]).get(event.id)


def request_map_point_details(
    requests, *, context_hashes: dict[int, str] | None = None
) -> dict[int, MapPointDetail]:
    """``{request_id: MapPointDetail}`` from ``RequestMapPoint``. One query."""
    from events.models import RequestMapPoint

    by_id = {req.pk: req for req in requests}
    if not by_id:
        return {}
    out: dict[int, MapPointDetail] = {}
    rows = RequestMapPoint.objects.filter(
        request_id__in=list(by_id), status=RequestMapPoint.STATUS_OK
    )
    for row in rows:
        ctx_h = context_hashes.get(row.request_id) if context_hashes else None
        point = _stored_point(by_id[row.request_id], row, context_hash=ctx_h)
        if point is not None:
            out[row.request_id] = MapPointDetail(
                lat=point[0],
                lng=point[1],
                source=SOURCE_GEOCODED,
                resolved_name=(getattr(row, "resolved_name", "") or "").strip(),
                resolved_address=(getattr(row, "resolved_address", "") or "").strip(),
            )
    return out


def request_map_points(requests) -> dict[int, tuple[float, float]]:
    """``{request_id: (lat, lng)}`` looked up from each request's own address
    (``RequestMapPoint``), for requests whose stored answer still matches the
    address text. One query for the whole list."""
    return {
        rid: (detail.lat, detail.lng)
        for rid, detail in request_map_point_details(requests).items()
    }
