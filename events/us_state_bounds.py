"""Geographic state + postal-code sanity checks for Account Map coordinates.

Why this exists:
Chain-level venue autocomplete (e.g. picking "Marketplace Foods" before typing
the local street address) can stamp a request with the coordinates of another
branch hundreds of miles away in a different US state — e.g. saving
``207 Pine Ave E, Menomonie, WI 54751`` with ``[48.23, -101.30]`` (Minot, ND).
``in_service_area`` only checks North America as a whole, so North Dakota
passed and the Wisconsin store was drawn near the Canadian border.

Here we verify that when an address names a US state (or carries a 5-digit US
ZIP code), its ``(lat, lng)`` actually sits inside that state's padded bounding
box. Border metros (KC, St. Louis, NYC/NJ, DC/MD/VA, Duluth/Superior, etc.) get
a generous ~0.30 degree (~20 mi) pad so legitimate cross-river rooftops never
trip false positives, while wrong-state chain collisions are caught every time.
"""

from __future__ import annotations

import re

from events.geocoding import in_service_area
from events.market import parse_address_geo
from events.us_states import US_STATE_NAME_TO_CODE

_NON_US_ADDR_RE = re.compile(
    r"(?:,\s*(?:canada|mexico|uk|united kingdom|england)\s*$"
    r"|\b[ABCEGHJ-NPRSTVXY]\d[ABCEGHJ-NPRSTV-Z]\s*\d[ABCEGHJ-NPRSTV-Z]\d\b)",
    re.IGNORECASE,
)

# ~0.30 deg (~20 miles) pad around each state's geographic extremes so border
# suburbs / street-side geocodes right across a state line never false-fail.
_BORDER_PAD_DEG = 0.30

# Exact geographic extremes (min_lat, max_lat, min_lng, max_lng) per US state /
# territory, unpadded (pad is applied in `in_state_bounds`).
US_STATE_BBOX: dict[str, tuple[float, float, float, float]] = {
    "AL": (30.14, 35.01, -88.47, -84.89),
    "AK": (51.21, 71.39, -179.15, -129.98),
    "AZ": (31.33, 37.00, -114.82, -109.04),
    "AR": (33.00, 36.50, -94.62, -89.64),
    "CA": (32.53, 42.01, -124.48, -114.13),
    "CO": (36.99, 41.00, -109.06, -102.04),
    "CT": (40.95, 42.05, -73.73, -71.79),
    "DE": (38.45, 39.84, -75.79, -75.05),
    "DC": (38.79, 39.00, -77.12, -76.91),
    "FL": (24.40, 31.00, -87.63, -80.03),
    "GA": (30.36, 35.00, -85.61, -80.84),
    "HI": (18.91, 22.24, -160.25, -154.81),
    "ID": (41.99, 49.00, -117.24, -111.04),
    "IL": (36.97, 42.51, -91.51, -87.02),
    "IN": (37.77, 41.76, -88.10, -84.78),
    "IA": (40.38, 43.50, -96.64, -90.14),
    "KS": (36.99, 40.00, -102.05, -94.59),
    "KY": (36.50, 39.15, -89.57, -81.96),
    "LA": (28.93, 33.02, -94.04, -88.82),
    "ME": (43.06, 47.46, -71.08, -66.95),
    "MD": (37.91, 39.72, -79.49, -75.05),
    "MA": (41.24, 42.89, -73.51, -69.93),
    "MI": (41.70, 48.31, -90.42, -82.12),
    "MN": (43.50, 49.38, -97.24, -89.49),
    "MS": (30.17, 35.00, -91.66, -88.10),
    "MO": (35.99, 40.61, -95.77, -89.10),
    "MT": (44.36, 49.00, -116.05, -104.04),
    "NE": (40.00, 43.00, -104.05, -95.31),
    "NV": (35.00, 42.00, -120.01, -114.04),
    "NH": (42.70, 45.31, -72.56, -70.61),
    "NJ": (38.93, 41.36, -75.56, -73.89),
    "NM": (31.33, 37.00, -109.05, -103.00),
    "NY": (40.50, 45.02, -79.76, -71.86),
    "NC": (33.84, 36.59, -84.32, -75.46),
    "ND": (45.94, 49.00, -104.05, -96.55),
    "OH": (38.40, 42.32, -84.82, -80.52),
    "OK": (33.62, 37.00, -103.00, -94.43),
    "OR": (41.99, 46.29, -124.57, -116.46),
    "PA": (39.72, 42.27, -80.52, -74.69),
    "PR": (17.88, 18.52, -67.95, -65.22),
    "RI": (41.15, 42.02, -71.86, -71.12),
    "SC": (32.03, 35.22, -83.35, -78.54),
    "SD": (42.48, 45.95, -104.06, -96.44),
    "TN": (34.98, 36.68, -90.31, -81.65),
    "TX": (25.84, 36.50, -106.65, -93.51),
    "UT": (37.00, 42.00, -114.05, -109.04),
    "VT": (42.73, 45.02, -73.44, -71.46),
    "VA": (36.54, 39.47, -83.68, -75.24),
    "VI": (17.67, 18.42, -65.09, -64.56),
    "WA": (45.54, 49.00, -124.85, -116.92),
    "WV": (37.20, 40.64, -82.64, -77.72),
    "WI": (42.49, 47.08, -92.89, -86.76),
    "WY": (40.99, 45.01, -111.06, -104.05),
}


def _normalize_us_state(state_code: str | None) -> str:
    raw = (state_code or "").strip()
    if not raw:
        return ""
    up = raw.upper()
    if up in US_STATE_BBOX:
        return up
    return US_STATE_NAME_TO_CODE.get(raw.lower(), "")


def in_state_bounds(lat: float, lng: float, state_code: str | None) -> bool:
    """True when ``(lat, lng)`` sits inside ``state_code``'s padded box.

    Unknown / empty state codes return True so international or unparsed test
    addresses ("2 Done St") are not rejected.
    """
    code = _normalize_us_state(state_code) or (state_code or "").strip().upper()
    if not code:
        return True
    bbox = US_STATE_BBOX.get(code)
    if bbox is None:
        return True
    try:
        lat_f, lng_f = float(lat), float(lng)
    except (TypeError, ValueError):
        return False
    min_lat, max_lat, min_lng, max_lng = bbox
    return (
        (min_lat - _BORDER_PAD_DEG) <= lat_f <= (max_lat + _BORDER_PAD_DEG)
        and (min_lng - _BORDER_PAD_DEG) <= lng_f <= (max_lng + _BORDER_PAD_DEG)
    )


def point_matches_address_state(
    lat,
    lng,
    address: str | None,
    *,
    state_code: str | None = None,
) -> bool:
    """True when ``(lat, lng)`` is in North America AND matches the state in
    ``address`` (when a US state can be parsed from ``address`` or ``state_code``).
    """
    if not in_service_area(lat, lng):
        return False
    parsed = parse_address_geo(address).state_code if address else None
    code = (parsed or state_code or "").strip().upper()
    if not code:
        return True
    return in_state_bounds(float(lat), float(lng), code)


def point_matches_expected_state(
    lat,
    lng,
    *,
    expected_state: str | None = None,
    raw_address: str | None = None,
    resolved_address: str | None = None,
    require_resolved_state: bool = False,
) -> bool:
    """True when ``(lat, lng)`` is in North America AND agrees with Spark's
    expected US state (``expected_state`` or state parsed from ``raw_address``).

    Unlike :func:`point_matches_address_state`, ``resolved_address`` can NEVER
    override ``expected_state`` or ``raw_address``. When Spark has an expected
    state:
    - ``(lat, lng)`` must fall inside that state's padded bounding box;
    - if ``resolved_address`` parses to a US state, it must equal Spark's state;
    - if ``resolved_address`` lacks a parsed US state, it is rejected when
      ``require_resolved_state=True`` (e.g. Google Places ``formattedAddress``
      for ``Vancouver, BC, Canada`` or ``Tijuana, Mexico``) or when it
      contains non-US country/postal markers.
    """
    if not in_service_area(lat, lng):
        return False
    exp = _normalize_us_state(expected_state)
    raw_parsed = parse_address_geo(raw_address).state_code if raw_address else None
    spark_state = exp or raw_parsed or ""
    res_clean = " ".join(str(resolved_address or "").split())
    res_parsed = parse_address_geo(res_clean).state_code if res_clean else None

    if spark_state:
        if not in_state_bounds(float(lat), float(lng), spark_state):
            return False
        if res_clean:
            if res_parsed:
                if res_parsed != spark_state:
                    return False
            elif require_resolved_state or _NON_US_ADDR_RE.search(res_clean):
                return False
        return True

    if res_parsed:
        return in_state_bounds(float(lat), float(lng), res_parsed)
    return True


def trusted_account_map_point(
    obj, *, state_code: str | None = None
) -> tuple[float, float] | None:
    """``(lat, lng)`` from ``obj.coordinates`` ONLY when it lies in North
    America AND matches ``state_code`` / ``obj.address``'s US state (if known).

    Used exclusively by the Account Map so poisoned cross-state coordinates
    (e.g. a Wisconsin store stamped with Minot, ND coordinates from venue
    autocomplete) fall through to ``RequestMapPoint`` / Google Geocoding
    without altering BA check-in geofence behavior on ``Event.coordinates``.
    """
    coords = getattr(obj, "coordinates", None)
    if not coords or not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None
    address = getattr(obj, "address", None)
    if not point_matches_expected_state(
        coords[0],
        coords[1],
        expected_state=state_code,
        raw_address=address,
    ):
        return None
    return float(coords[0]), float(coords[1])
