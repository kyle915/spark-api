"""
Keyless geocoding via the Photon API (https://photon.komoot.io).

Spark has NO server-side Google geocoder and NO server Google API key. The web
public-request form already geocodes addresses with Photon (Komoot's open,
keyless geocoder built on OpenStreetMap), so the backfill commands reuse the
same free service for parity — no key, no billing, no new dependency.

The single function here, :func:`photon_geocode`, is the ONLY place that talks
to the network, which keeps the management commands testable (tests stub this
one call and never hit the wire).

Returned coordinates are ``[lat, lng]`` to match the order stored in the
``Event.coordinates`` / ``Ambassador.coordinates`` / ``Request.coordinates``
ArrayFields (lat first), NOT Photon/GeoJSON's native ``[lng, lat]``.
"""

from __future__ import annotations

import logging
import math

import httpx

logger = logging.getLogger(__name__)

PHOTON_URL = "https://photon.komoot.io/api/"
DEFAULT_TIMEOUT_SECONDS = 10.0


def has_valid_coordinates(coords) -> bool:
    """True when ``coords`` is a usable ``[lat, lng]`` pair.

    Treats the three "needs backfill" shapes as INVALID: ``None`` /
    empty (``[]``), and the ``[0, 0]`` null-island sentinel that some legacy
    rows carry. Used both to pick candidate rows and as the idempotency guard
    so a re-run skips rows that already have real coordinates.
    """
    if not coords or not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return False
    try:
        lat = float(coords[0])
        lng = float(coords[1])
    except (TypeError, ValueError):
        return False
    # [0, 0] is the null-island sentinel — treat as "not geocoded".
    if lat == 0.0 and lng == 0.0:
        return False
    return True


def photon_geocode_feature(
    address: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict | None:
    """Geocode ``address`` to coords + Photon properties, best-effort.

    Returns ``{"lat": float, "lng": float, "state": str, "properties": dict}``
    or ``None``. NEVER raises.
    """
    address = (address or "").strip()
    if not address:
        return None

    try:
        resp = httpx.get(
            PHOTON_URL,
            params={"q": address, "limit": 1},
            timeout=timeout,
            headers={"User-Agent": "spark-api/geocode-backfill"},
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        # httpx.HTTPError covers transport + status errors; ValueError covers
        # a non-JSON body. Best-effort: log and signal "skip". The error's own
        # text repeats the address that was looked up.
        logger.warning("Photon geocode failed: %s", type(exc).__name__)
        return None

    features = (data or {}).get("features") or []
    if not features:
        return None

    feature = features[0] or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    # GeoJSON Point: [lng, lat]. Need two finite numbers.
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None
    try:
        lng = float(coords[0])
        lat = float(coords[1])
    except (TypeError, ValueError):
        return None

    props = feature.get("properties") or {}
    return {
        "lat": lat,
        "lng": lng,
        "state": (props.get("state") or "").strip(),
        "properties": props,
    }


def photon_geocode(
    address: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[float] | None:
    """Geocode ``address`` to ``[lat, lng]`` via Photon, best-effort.

    Returns ``[lat, lng]`` (floats) on success, or ``None`` when the address
    is empty, the request fails/times out, or Photon returns no usable
    feature. NEVER raises — callers (backfill commands) treat ``None`` as
    "skip this row" so one bad address can't abort a run.

    Photon's GeoJSON returns coordinates as ``[lng, lat]``; we swap to
    ``[lat, lng]`` to match how Spark stores them.
    """
    feature = photon_geocode_feature(address, timeout=timeout)
    if not feature:
        return None
    return [feature["lat"], feature["lng"]]


def photon_state_for_address(
    address: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> str | None:
    """Return the US state NAME (e.g. ``"California"``) for ``address`` via
    Photon, or ``None``.

    Lets the RMM-routing backfill resolve a territory for addresses whose
    2-letter state code the regex can't parse but Photon CAN derive (Photon
    already geocoded these for the coordinate backfill). The caller maps the
    returned name to a ``State`` row (and only US states exist there, so an
    international result simply won't match — no bad routing). NEVER raises.
    """
    address = (address or "").strip()
    if not address:
        return None

    try:
        resp = httpx.get(
            PHOTON_URL,
            params={"q": address, "limit": 1},
            timeout=timeout,
            headers={"User-Agent": "spark-api/rmm-routing-backfill"},
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Photon state lookup failed: %s", type(exc).__name__)
        return None

    features = (data or {}).get("features") or []
    if not features:
        return None
    props = (features[0] or {}).get("properties") or {}
    state = (props.get("state") or "").strip()
    return state or None


PHOTON_REVERSE_URL = "https://photon.komoot.io/reverse"


def _format_photon_address(props: dict) -> str:
    """Build a US-style one-line address from Photon feature properties.

    Photon returns the pieces separately (housenumber / street / city / state /
    postcode). We assemble "123 Main St, Springfield, IL 62704", dropping any
    piece Photon didn't supply rather than leaving holes or stray punctuation.

    When there is no street at all (a park, a lake, open country) we fall back
    to the feature's own ``name`` so the BA still sees something recognisable
    instead of a blank field.
    """
    housenumber = (props.get("housenumber") or "").strip()
    street = (props.get("street") or props.get("name") or "").strip()
    city = (
        props.get("city")
        or props.get("town")
        or props.get("village")
        or props.get("locality")
        or props.get("district")
        or ""
    ).strip()
    state = (props.get("state") or "").strip()
    postcode = (props.get("postcode") or "").strip()

    line1 = " ".join(p for p in (housenumber, street) if p).strip()
    # "IL 62704" — state and zip belong together on the last line.
    tail = " ".join(p for p in (state, postcode) if p).strip()
    return ", ".join(p for p in (line1, city, tail) if p)


_REVERSE_MAX_HOUSENUMBER_METERS = 150.0


def _haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    h = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlng / 2.0) ** 2
    )
    h = min(1.0, max(0.0, h))
    return 2.0 * 6_371_000.0 * math.atan2(math.sqrt(h), math.sqrt(1.0 - h))


def _feature_within_meters(
    feature: dict, lat_f: float, lng_f: float, max_meters: float = _REVERSE_MAX_HOUSENUMBER_METERS
) -> bool:
    """True when the GeoJSON feature has no geometry or sits within ``max_meters``."""
    geom = feature.get("geometry")
    if not isinstance(geom, dict):
        return True
    coords = geom.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return True
    try:
        lon = float(coords[0])
        lat = float(coords[1])
    except (TypeError, ValueError):
        return True
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return True
    return _haversine_meters(lat_f, lng_f, lat, lon) <= max_meters


def photon_reverse(
    lat: float,
    lng: float,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict | None:
    """Reverse-geocode ``lat``/``lng`` to a street address, best-effort.

    Returns ``{"address": str, "city": str, "state": str, "postcode": str}``
    or ``None`` when the coordinates are unusable, the request fails/times
    out, or Photon has no feature there. NEVER raises — the web check-in
    treats ``None`` as "couldn't name this spot, let the BA type it", which
    must never be a hard failure: a BA standing in a store with a weak signal
    still has to be able to clock in.

    Note the query parameter is ``lon``, not ``lng`` — Photon's reverse
    endpoint rejects ``lng``.
    """
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return None
    # Reject out-of-range and the null-island sentinel, same as forward.
    if not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lng_f <= 180.0):
        return None
    if lat_f == 0.0 and lng_f == 0.0:
        return None

    try:
        resp = httpx.get(
            PHOTON_REVERSE_URL,
            params={"lat": lat_f, "lon": lng_f, "limit": 5},
            timeout=timeout,
            headers={"User-Agent": "spark-api/checkin-reverse-geocode"},
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Photon reverse failed: %s", type(exc).__name__)
        return None

    features = (data or {}).get("features") or []
    if not features:
        return None

    with_housenumber: tuple[dict, str] | None = None
    with_street: tuple[dict, str] | None = None
    fallback: tuple[dict, str] | None = None

    for feature in features:
        if not isinstance(feature, dict):
            continue
        props = feature.get("properties") or {}
        if not isinstance(props, dict):
            continue
        address = _format_photon_address(props)
        if not address:
            continue
        housenumber = (props.get("housenumber") or "").strip()
        street = (props.get("street") or "").strip()
        if (
            with_housenumber is None
            and housenumber
            and _feature_within_meters(feature, lat_f, lng_f)
        ):
            with_housenumber = (props, address)
            break
        if with_street is None and street:
            with_street = (props, address)
        if fallback is None:
            fallback = (props, address)

    chosen = with_housenumber or with_street or fallback
    if chosen is None:
        return None
    props, address = chosen
    return {
        "address": address,
        "city": (props.get("city") or props.get("town") or "").strip(),
        "state": (props.get("state") or "").strip(),
        "postcode": (props.get("postcode") or "").strip(),
    }
