"""Account Map intelligence & Google Maps Platform / OpenAI enrichments.

Powers six Account Map capabilities on ``/graphql/clients``:
  1. ``repairAccountMapPins`` — self-healing background geocode batch for
     requests with missing or cross-state mismatched coordinates (writes
     ``RequestMapPoint``, never touches ``Request.coordinates``).
  2. ``accountMapPlaceIntel`` — storefront Street View availability + compass
     heading (free Metadata API), Google Places API (New) live hours / rating /
     closed-store status, and a 2-sentence AI store brief synthesized strictly
     from Spark's own filed recaps & store signals.
  3. ``accountMapOptimizeRoute`` — multi-stop wave / market-blitz route planner
     using Google Routes API (``computeRoutes`` with ``optimizeWaypointOrder``)
     and encoded polyline decoding (with OSRM fallback when keyless).
  4. ``accountMapNearbyProspects`` — "Unpitched Doors Nearby" white-space
     discovery via Google Places API (New) ``places:searchNearby``, filtering
     out stores already on the brand's roster or request history.
  5. ``accountMapParseQuery`` — Ask-the-Map natural-language filter & wave
     co-pilot powered by OpenAI Structured Outputs (``OPENAI_MODEL_SMALL``)
     with a deterministic parser fallback.
  6. ``cleanAccountListUpload`` — smart distributor CSV / roster normalization
     (banner extraction, store-# preservation, mashed-address splitting, title
     casing, and deduplication) via deterministic rules + ``gpt-5-mini``.

Compliance & privacy posture:
  - Google Maps Platform content is NEVER passed into OpenAI prompts and NEVER
    used to train, fine-tune, or evaluate any ML/AI model.
  - Short in-memory process caches (15–30 minutes, capped size) avoid repeat
    billable lookups during interactive map browsing while staying well inside
    Google Maps Platform's <30-day caching window.
  - Every tenant-scoped resolver enforces ``IsClientOrSparkAdmin`` +
    ``_accessible_tenants`` isolation.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from datetime import datetime

import requests
import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from events import geocoding
from events.account_list import AccountListEntryInput
from events.map_points import event_map_point_details, normalise_address
from events.market import parse_address_geo
from events.staffing_board import _accessible_tenants
from events.us_state_bounds import point_matches_expected_state, trusted_account_map_point
from events.us_states import US_STATE_CODES, US_STATE_NAME_TO_CODE
from utils.ai_telemetry import ai_telemetry_context
from utils.ai_text import (
    AiUnavailable,
    _auth_headers,
    generate_json,
    generate_summary,
)
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import IsClientOrSparkAdmin
from utils.map_matching import _google_maps_api_key, osrm_route_waypoints

logger = logging.getLogger(__name__)

PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_NEARBY_URL = "https://places.googleapis.com/v1/places:searchNearby"
ROUTES_COMPUTE_URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
STREETVIEW_META_URL = "https://maps.googleapis.com/maps/api/streetview/metadata"

_METERS_PER_MILE = 1609.344
_HTTP_TIMEOUT = 8.0
_REPAIR_BATCH_MAX = 30
_REPAIR_BUDGET_SECONDS = 7.5

# Shared Django cache (Redis when configured, LocMemCache fallback locally/tests)
# with a 20-minute TTL so clicking back and forth across pins or toggling prospects
# costs zero repeat API calls across workers.
_CACHE_PREFIX = "account_map_intel:v1:"
_CACHE_GEN_KEY = f"{_CACHE_PREFIX}gen"
_CACHE_GEN_LOCAL = 0
_CACHE_GEN_LOCK = threading.Lock()
_CACHE_TTL_SECONDS = 20 * 60


def _cache_gen() -> tuple[int, int]:
    from django.core.cache import cache

    try:
        shared_gen = int(cache.get(_CACHE_GEN_KEY, 0) or 0)
    except Exception:  # noqa: BLE001
        shared_gen = 0
    with _CACHE_GEN_LOCK:
        return (_CACHE_GEN_LOCAL, shared_gen)


def clear_intel_cache() -> None:
    """Invalidate the Account Map intel cache (used by tests)."""
    from django.core.cache import cache

    global _CACHE_GEN_LOCAL
    with _CACHE_GEN_LOCK:
        _CACHE_GEN_LOCAL += 1
    try:
        cache.add(_CACHE_GEN_KEY, 0, timeout=None)
        cache.incr(_CACHE_GEN_KEY)
    except ValueError:
        try:
            cache.set(
                _CACHE_GEN_KEY,
                int(cache.get(_CACHE_GEN_KEY, 0) or 0) + 1,
                timeout=None,
            )
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass


def _shared_cache_key(key: str) -> str:
    import hashlib

    local_gen, shared_gen = _cache_gen()
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return f"{_CACHE_PREFIX}{local_gen}:{shared_gen}:{digest}"


def _cache_get(key: str):
    from django.core.cache import cache

    try:
        return cache.get(_shared_cache_key(key))
    except Exception:  # noqa: BLE001
        return None


def _cache_set(key: str, val: object, ttl: float = _CACHE_TTL_SECONDS) -> None:
    from django.core.cache import cache

    if ttl <= 0:
        return
    try:
        cache.set(_shared_cache_key(key), val, timeout=int(ttl))
    except Exception:  # noqa: BLE001
        pass


async def _resolve_optional_tenant(
    info: strawberry.Info, tenant_id: strawberry.ID | None
) -> int | None:
    user = info.context.request.user
    is_admin, allowed = await _accessible_tenants(user)
    if tenant_id is None or str(tenant_id).strip() == "":
        if is_admin:
            return None
        allowed_list = sorted(allowed or ())
        if len(allowed_list) == 1:
            return allowed_list[0]
        raise GraphQLError("Choose a brand first.")
    try:
        resolved = resolve_id_to_int(tenant_id)
    except Exception as exc:  # noqa: BLE001
        raise GraphQLError("Invalid tenant id.") from exc
    if not is_admin and resolved not in (allowed or set()):
        raise GraphQLError("Not allowed for this tenant.")
    return resolved


# ── Geometry helpers ─────────────────────────────────────────────────────────


def _compass_heading(from_lat: float, from_lng: float, to_lat: float, to_lng: float) -> int:
    """Bearing in degrees [0, 360) from Street View camera toward the store."""
    phi1 = math.radians(from_lat)
    phi2 = math.radians(to_lat)
    d_lam = math.radians(to_lng - from_lng)
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    deg = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return int(round(deg)) % 360


def _meters_between(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    rad = math.pi / 180.0
    d_lat = (lat1 - lat2) * rad
    d_lng = (lng1 - lng2) * rad * math.cos(((lat1 + lat2) / 2.0) * rad)
    return math.sqrt(d_lat * d_lat + d_lng * d_lng) * 6_371_000.0


def decode_encoded_polyline(encoded: str) -> list[tuple[float, float]]:
    """Decode a Google Maps encoded polyline string into ``[(lat, lng), ...]``."""
    points: list[tuple[float, float]] = []
    index = 0
    lat = 0
    lng = 0
    length = len(encoded or "")

    while index < length:
        shift = 0
        result = 0
        while True:
            if index >= length:
                return points
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlat = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += dlat

        shift = 0
        result = 0
        while True:
            if index >= length:
                return points
            b = ord(encoded[index]) - 63
            index += 1
            result |= (b & 0x1F) << shift
            shift += 5
            if b < 0x20:
                break
        dlng = ~(result >> 1) if (result & 1) else (result >> 1)
        lng += dlng

        points.append((lat / 1e5, lng / 1e5))
    return points


# ── 1. Self-healing pin coordinate repair ────────────────────────────────────


@strawberry.type
class AccountMapRepairResult:
    repaired: int
    not_found: int
    remaining: int
    lookup_available: bool


def repair_account_map_pins_sync(
    tenant_id: int | None, limit: int = _REPAIR_BATCH_MAX
) -> AccountMapRepairResult:
    """Geocode up to ``limit`` unplaced or cross-state mismatched requests and
    request-less filed-recap events."""
    from django.db.models import Exists, OuterRef

    from events.models import Event, EventMapPoint, Request, RequestMapPoint
    from events.recap_store_geocoder import (
        gather_event_store_contexts,
        gather_request_store_context,
        load_known_store_answers,
        resolve_store_context,
        save_event_map_point,
        save_request_map_point,
    )
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    limit = max(1, min(int(limit or _REPAIR_BATCH_MAX), _REPAIR_BATCH_MAX))
    qs = (
        Request.objects.filter(deleted_at__isnull=True)
        .select_related(
            "retailer",
            "retailer__location",
            "retailer__location__state",
            "location",
            "location__state",
            "state",
        )
        .only(
            "id",
            "tenant_id",
            "name",
            "address",
            "coordinates",
            "retailer_id",
            "retailer_name",
            "retailer_address",
            "retailer__name",
            "retailer__location__name",
            "retailer__location__state__code",
            "retailer__location__state__name",
            "location__name",
            "location__state__code",
            "location__state__name",
            "state__code",
            "state__name",
        )
        .order_by("-date", "-id")
    )
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    def _obj_state_code(obj) -> str:
        loc = getattr(obj, "location", None)
        ret_loc = getattr(getattr(obj, "retailer", None), "location", None)
        st = (
            getattr(obj, "state", None)
            or getattr(loc, "state", None)
            or getattr(ret_loc, "state", None)
        )
        return (getattr(st, "code", None) or "").strip().upper()

    requests_list = list(qs[:2500])
    unplaced_reqs = [
        r
        for r in requests_list
        if trusted_account_map_point(r, state_code=_obj_state_code(r)) is None
    ]

    todo: list[tuple[str, object, object]] = []
    if unplaced_reqs:
        req_states = {r.pk: _obj_state_code(r) for r in unplaced_reqs}
        req_events = list(
            Event.objects.filter(request_id__in=[r.pk for r in unplaced_reqs])
            .select_related("state", "location__state")
            .only(
                "id",
                "request_id",
                "coordinates",
                "address",
                "state__code",
                "location__state__code",
            )
        )
        ev_details = event_map_point_details(req_events)
        placed_by_event = {
            ev.request_id
            for ev in req_events
            if ev.id in ev_details
            and point_matches_expected_state(
                ev_details[ev.id].lat,
                ev_details[ev.id].lng,
                expected_state=(
                    getattr(getattr(ev, "state", None), "code", None)
                    or getattr(
                        getattr(getattr(ev, "location", None), "state", None),
                        "code",
                        None,
                    )
                    or req_states.get(ev.request_id, "")
                ),
                raw_address=ev.address,
                resolved_address=ev_details[ev.id].resolved_address,
            )
        }
        stored_req = {
            row.request_id: row
            for row in RequestMapPoint.objects.filter(
                request_id__in=[r.pk for r in unplaced_reqs]
            )
        }
        for req in unplaced_reqs:
            if req.pk in placed_by_event:
                continue
            ctx = gather_request_store_context(req)
            if not ctx.has_place_signal:
                continue
            row = stored_req.get(req.pk)
            if (
                row is not None
                and row.address_hash == ctx.digest
                and (
                    row.status != RequestMapPoint.STATUS_OK
                    or point_matches_expected_state(
                        row.lat,
                        row.lng,
                        expected_state=ctx.state_code,
                        raw_address=ctx.raw_address,
                        resolved_address=row.resolved_address,
                    )
                )
            ):
                continue
            todo.append(("req", req, ctx))

    has_filed = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(legacy_filed_q())
    ) | Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"), archived_at__isnull=True
        ).filter(custom_filed_q())
    )
    ev_qs = (
        Event.objects.filter(request_id__isnull=True)
        .exclude(co_activation_host__request__deleted_at__isnull=False)
        .filter(has_filed)
        .select_related(
            "retailer",
            "retailer__location",
            "retailer__location__state",
            "location",
            "location__state",
            "state",
        )
        .only(
            "id",
            "tenant_id",
            "name",
            "address",
            "coordinates",
            "date",
            "retailer_id",
            "retailer__name",
            "retailer__location__name",
            "retailer__location__state__code",
            "retailer__location__state__name",
            "location__name",
            "location__state__code",
            "location__state__name",
            "state__code",
            "state__name",
        )
        .order_by("-date", "-id")
    )
    if tenant_id is not None:
        ev_qs = ev_qs.filter(tenant_id=tenant_id)
    unplaced_evs = [
        ev
        for ev in ev_qs[:1000]
        if trusted_account_map_point(ev, state_code=_obj_state_code(ev)) is None
    ]
    if unplaced_evs:
        stored_ev = {
            row.event_id: row
            for row in EventMapPoint.objects.filter(
                event_id__in=[ev.pk for ev in unplaced_evs]
            )
        }
        ev_contexts = gather_event_store_contexts(unplaced_evs)
        for ev in unplaced_evs:
            ctx = ev_contexts[int(ev.pk)]
            if not ctx.has_place_signal:
                continue
            row = stored_ev.get(ev.pk)
            if (
                row is not None
                and row.address_hash == ctx.digest
                and (
                    row.status != EventMapPoint.STATUS_OK
                    or point_matches_expected_state(
                        row.lat,
                        row.lng,
                        expected_state=ctx.state_code,
                        raw_address=ctx.raw_address,
                        resolved_address=row.resolved_address,
                    )
                )
            ):
                continue
            todo.append(("ev", ev, ctx))

    if not todo:
        return AccountMapRepairResult(
            repaired=0, not_found=0, remaining=0, lookup_available=True
        )

    known = load_known_store_answers(ctx.digest for _kind, _obj, ctx in todo)

    repaired = not_found = failures = lookups = processed = 0
    lookup_available = True
    started = time.monotonic()

    for kind, obj, ctx in todo:
        if time.monotonic() - started > _REPAIR_BUDGET_SECONDS:
            break
        in_known = ctx.digest in known
        if not in_known and lookups >= limit:
            continue
        res = resolve_store_context(
            ctx, known=known, lookup_fn=geocoding.lookup_address
        )
        if not res.used_cache:
            lookups += 1
        if res.outcome == geocoding.OK and res.point is not None:
            failures = 0
            if kind == "req":
                save_request_map_point(int(obj.pk), ctx.digest, res)
            else:
                save_event_map_point(int(obj.pk), ctx.digest, res)
            known[ctx.digest] = (
                "ok",
                res.point[0],
                res.point[1],
                res.resolved_name,
                res.resolved_address,
            )
            repaired += 1
            processed += 1
        elif res.outcome == geocoding.NOT_FOUND:
            failures = 0
            if kind == "req":
                save_request_map_point(int(obj.pk), ctx.digest, res)
            else:
                save_event_map_point(int(obj.pk), ctx.digest, res)
            known[ctx.digest] = ("not_found", None, None, "", "")
            not_found += 1
            processed += 1
        else:
            failures += 1
            if res.outcome == geocoding.NO_KEY or failures >= 3:
                lookup_available = False
                break

    remaining = max(0, len(todo) - processed)
    return AccountMapRepairResult(
        repaired=repaired,
        not_found=not_found,
        remaining=remaining,
        lookup_available=lookup_available,
    )


# ── 2. Storefront Preview + Places API (New) + OpenAI 2-Sentence Store Brief ─


@strawberry.type
class AccountMapPlaceIntelType:
    store_key: str
    place_id: str | None
    business_status: str
    open_now: bool | None
    hours_summary: str
    weekday_hours: list[str]
    rating: float | None
    user_rating_count: int | None
    google_maps_uri: str | None
    has_street_view: bool
    street_view_pano_id: str | None
    street_view_heading: int | None
    ai_brief: str


def _fetch_google_place_details(
    name: str, address: str, lat: float, lng: float, key: str
) -> dict:
    """Query Google Places API (New) Text Search for live hours, status & rating."""
    if not key:
        return {}
    query = " ".join(p for p in (name.strip(), address.strip()) if p).strip()
    if not query:
        return {}
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": (
            "places.id,places.displayName,places.formattedAddress,"
            "places.businessStatus,places.rating,places.userRatingCount,"
            "places.regularOpeningHours.weekdayDescriptions,"
            "places.currentOpeningHours.openNow,places.googleMapsUri"
        ),
    }
    body: dict = {"textQuery": query, "maxResultCount": 1}
    if geocoding.valid_lat_lng(lat, lng):
        body["locationBias"] = {
            "circle": {
                "center": {"latitude": float(lat), "longitude": float(lng)},
                "radius": 800.0,
            }
        }
    try:
        resp = requests.post(
            PLACES_TEXT_URL, json=body, headers=headers, timeout=_HTTP_TIMEOUT
        )
        if resp.status_code != 200:
            return {}
        places = (resp.json() or {}).get("places") or []
        return places[0] if places and isinstance(places[0], dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("Places searchText failed (%s)", type(exc).__name__)
        return {}


def _fetch_street_view_meta(lat: float, lng: float, key: str) -> tuple[bool, str | None, int | None]:
    """Check free Street View Metadata API and compute camera heading to store."""
    if not key or not geocoding.valid_lat_lng(lat, lng):
        return False, None, None
    try:
        resp = requests.get(
            STREETVIEW_META_URL,
            params={
                "location": f"{float(lat):.6f},{float(lng):.6f}",
                "radius": 85,
                "source": "outdoor",
                "key": key,
            },
            timeout=5.0,
        )
        if resp.status_code != 200:
            return False, None, None
        data = resp.json() or {}
        if str(data.get("status") or "").upper() != "OK":
            return False, None, None
        pano_id = str(data.get("pano_id") or "").strip() or None
        loc = data.get("location") or {}
        p_lat = loc.get("lat")
        p_lng = loc.get("lng")
        heading = (
            _compass_heading(float(p_lat), float(p_lng), float(lat), float(lng))
            if p_lat is not None and p_lng is not None
            else None
        )
        return True, pano_id, heading
    except Exception:  # noqa: BLE001
        return False, None, None


def _today_hours_line(weekday_descriptions: list[str]) -> str:
    if not weekday_descriptions:
        return ""
    today_name = datetime.now().strftime("%A").lower()
    for line in weekday_descriptions:
        if str(line).strip().lower().startswith(today_name):
            return str(line).strip()
    return str(weekday_descriptions[0]).strip()


def _build_first_party_store_brief(
    tenant_id: int | None, store_key: str, store_name: str
) -> str:
    """Build a crisp 2-sentence store brief strictly from Spark's own recap &
    store-signal records (zero Google Maps data enters OpenAI)."""
    if not store_key or store_key.startswith("list:"):
        return "Roster account with no filed demos yet — prime candidate for an introductory sampling visit."

    from events.account_stores import build_store_index
    from recaps.models import CustomRecap, Recap
    from recaps.store_signals import list_account_map_store_signals

    try:
        idx = build_store_index(tenant_id)
        event_ids = sorted(idx.visits.get(store_key) or ())
    except Exception:  # noqa: BLE001
        event_ids = []

    signals_here = []
    if tenant_id is not None:
        try:
            for sig in list_account_map_store_signals(
                tenant_id=tenant_id, lookback_days=90, limit=60
            ):
                sig_store_key = (
                    sig.get("store_key", "")
                    if isinstance(sig, dict)
                    else getattr(sig, "store_key", "")
                )
                if sig_store_key == store_key:
                    signals_here.append(sig)
        except Exception:  # noqa: BLE001
            signals_here = []

    if not event_ids and not signals_here:
        return "No filed visits yet — schedule a first activation to baseline shopper velocity and buyer appetite."

    total_units = 0
    total_engagements = 0
    notes_snippets: list[str] = []
    latest_date = ""

    if event_ids:
        for r in Recap.objects.filter(event_id__in=event_ids, archived_at__isnull=True).select_related("event")[:10]:
            units = (
                int(r.products_sold or 0)
                + int(getattr(r, "total_cans_sold", 0) or 0)
                + int(getattr(r, "total_packs_sold", 0) or 0)
            )
            total_units += units
            total_engagements += int(r.total_engagements or 0)
            if r.event and r.event.date:
                d_str = r.event.date.strftime("%b %d, %Y")
                if not latest_date or r.event.date.isoformat() > latest_date:
                    latest_date = d_str
            txt = " ".join(str(getattr(r, "comments", "") or getattr(r, "notes", "") or "").split())
            if txt:
                notes_snippets.append(txt[:160])

        for cr in CustomRecap.objects.filter(event_id__in=event_ids, archived_at__isnull=True).select_related("event")[:10]:
            units = (
                int(getattr(cr, "products_sold", 0) or 0)
                + int(getattr(cr, "total_cans_sold", 0) or 0)
                + int(getattr(cr, "total_packs_sold", 0) or 0)
            )
            total_units += units
            total_engagements += int(cr.total_engagements or 0)
            if cr.event and cr.event.date:
                d_str = cr.event.date.strftime("%b %d, %Y")
                if not latest_date:
                    latest_date = d_str

    sig_bits: list[str] = []
    for sig in signals_here[:3]:
        def _sig_get(field: str, _sig=sig) -> str:
            return str(
                (_sig.get(field, "") if isinstance(_sig, dict) else getattr(_sig, field, ""))
                or ""
            )

        stockout_risk = _sig_get("stockout_risk")
        reorder_opportunity = _sig_get("reorder_opportunity")
        competitor_promo = _sig_get("competitor_promo")
        if stockout_risk:
            sig_bits.append(f"OOS risk: {stockout_risk}")
        if reorder_opportunity:
            sig_bits.append(f"Reorder lead: {reorder_opportunity}")
        if competitor_promo:
            sig_bits.append(f"Competitor promo: {competitor_promo}")

    visit_n = len(event_ids)
    avg_units = round(total_units / visit_n, 1) if visit_n > 0 and total_units > 0 else 0
    avg_eng = round(total_engagements / visit_n) if visit_n > 0 and total_engagements > 0 else 0

    fallback_parts = []
    if visit_n > 0:
        stat = f"{visit_n} filed {'visit' if visit_n == 1 else 'visits'}"
        if avg_units > 0:
            stat += f" averaging {avg_units:g} units sold"
        if avg_eng > 0:
            stat += f" and {avg_eng} shopper engagements"
        if latest_date:
            stat += f" (last demo {latest_date})"
        fallback_parts.append(stat + ".")
    if sig_bits:
        fallback_parts.append(sig_bits[0] + ".")
    elif visit_n >= 2 and avg_units >= 15:
        fallback_parts.append("Strong repeat velocity — keep on regular rotation.")
    elif visit_n == 1:
        fallback_parts.append("Book a second visit to convert initial trial into repeat velocity.")
    deterministic = " ".join(fallback_parts).strip()

    if not notes_snippets and not sig_bits:
        return deterministic

    facts = (
        f"Store: {store_name}\n"
        f"Filed visits: {visit_n}\n"
        f"Avg units sold per visit: {avg_units}\n"
        f"Avg shopper engagements per visit: {avg_eng}\n"
        f"Latest demo: {latest_date or 'unknown'}\n"
        f"Field signals: {'; '.join(sig_bits) or 'none'}\n"
        f"Recap notes: {' | '.join(notes_snippets[:3]) or 'none'}"
    )
    try:
        summary = generate_summary(
            system=(
                "Write a crisp, factual 2-sentence field marketing store brief for a brand manager "
                "using ONLY the provided Spark recap facts. Sentence 1: velocity/visit performance. "
                "Sentence 2: actionable takeaway (OOS/reorder/rebook timing). Max 38 words, plain text, no bullets."
            ),
            user=facts,
            max_tokens=160,
            small=True,
        )
        return summary.strip() or deterministic
    except Exception:  # noqa: BLE001
        return deterministic


def fetch_account_map_place_intel_sync(
    tenant_id: int | None,
    store_key: str,
    name: str,
    address: str,
    lat: float,
    lng: float,
) -> AccountMapPlaceIntelType:
    cache_key = f"intel|{tenant_id}|{store_key}|{normalise_address(name)}|{normalise_address(address)}|{lat:.4f}|{lng:.4f}"
    cached = _cache_get(cache_key)
    if isinstance(cached, AccountMapPlaceIntelType):
        return cached

    maps_key = _google_maps_api_key()
    place = _fetch_google_place_details(name, address, lat, lng, maps_key)
    has_sv, pano_id, heading = _fetch_street_view_meta(lat, lng, maps_key)
    ai_brief = _build_first_party_store_brief(tenant_id, store_key, name)

    reg_hours = (place.get("regularOpeningHours") or {}).get("weekdayDescriptions") or []
    weekday_hours = [str(h) for h in reg_hours if h]
    cur_hours = place.get("currentOpeningHours") or {}
    open_now = cur_hours.get("openNow") if isinstance(cur_hours.get("openNow"), bool) else None
    rating_raw = place.get("rating")
    count_raw = place.get("userRatingCount")

    result = AccountMapPlaceIntelType(
        store_key=store_key,
        place_id=str(place.get("id") or "").strip() or None,
        business_status=str(place.get("businessStatus") or "").strip(),
        open_now=open_now,
        hours_summary=_today_hours_line(weekday_hours),
        weekday_hours=weekday_hours,
        rating=round(float(rating_raw), 1) if rating_raw is not None else None,
        user_rating_count=int(count_raw) if count_raw is not None else None,
        google_maps_uri=str(place.get("googleMapsUri") or "").strip() or None,
        has_street_view=has_sv,
        street_view_pano_id=pano_id,
        street_view_heading=heading,
        ai_brief=ai_brief,
    )
    _cache_set(cache_key, result)
    return result


# ── 3. Multi-Stop Wave / Blitz Route Optimizer (Google Routes API) ───────────


@strawberry.input
class AccountMapRouteStopInput:
    key: str
    name: str
    lat: float
    lng: float


@strawberry.type
class AccountMapRoutePointType:
    lat: float
    lng: float


@strawberry.type
class AccountMapRouteLegType:
    from_key: str
    to_key: str
    miles: float
    minutes: int


@strawberry.type
class AccountMapRouteResult:
    ok: bool
    source: str
    total_miles: float
    total_minutes: int
    ordered_keys: list[str]
    legs: list[AccountMapRouteLegType]
    path: list[AccountMapRoutePointType]
    error: str | None = None


def _parse_duration_seconds(raw: str | None) -> float:
    text = str(raw or "").strip()
    if text.endswith("s"):
        try:
            return float(text[:-1])
        except ValueError:
            return 0.0
    return 0.0


def _pick_open_path_endpoints(stops: list[AccountMapRouteStopInput]) -> list[AccountMapRouteStopInput]:
    """Order ``[origin, ...intermediates..., destination]`` so open-ended blitz
    routes span between the two farthest stores instead of looping awkwardly."""
    if len(stops) <= 2:
        return list(stops)
    best_pair = (0, len(stops) - 1)
    best_dist = -1.0
    for i in range(len(stops)):
        for j in range(i + 1, len(stops)):
            d = _meters_between(stops[i].lat, stops[i].lng, stops[j].lat, stops[j].lng)
            if d > best_dist:
                best_dist = d
                best_pair = (i, j)
    a, b = best_pair
    # Start at the westernmost/northernmost endpoint for natural reading order.
    if (stops[b].lng, -stops[b].lat) < (stops[a].lng, -stops[a].lat):
        a, b = b, a
    mids = [s for idx, s in enumerate(stops) if idx not in (a, b)]
    return [stops[a], *mids, stops[b]]


def _greedy_order(stops: list[AccountMapRouteStopInput]) -> list[AccountMapRouteStopInput]:
    if len(stops) <= 2:
        return list(stops)
    seeded = _pick_open_path_endpoints(stops)
    ordered = [seeded[0]]
    remaining = list(seeded[1:])
    while remaining:
        cur = ordered[-1]
        nearest_idx = min(
            range(len(remaining)),
            key=lambda idx: _meters_between(
                cur.lat, cur.lng, remaining[idx].lat, remaining[idx].lng
            ),
        )
        ordered.append(remaining.pop(nearest_idx))
    return ordered


def compute_wave_route_sync(
    stops: list[AccountMapRouteStopInput], optimize_order: bool = True
) -> AccountMapRouteResult:
    valid = [
        s
        for s in (stops or [])
        if geocoding.valid_lat_lng(s.lat, s.lng) and str(s.key or "").strip()
    ][:25]
    if len(valid) < 2:
        return AccountMapRouteResult(
            ok=False,
            source="none",
            total_miles=0.0,
            total_minutes=0,
            ordered_keys=[s.key for s in valid],
            legs=[],
            path=[],
            error="Select at least 2 stores on the map to build a route.",
        )

    arranged = _pick_open_path_endpoints(valid) if optimize_order else list(valid)
    sig = "|".join(f"{s.key}:{s.lat:.5f},{s.lng:.5f}" for s in arranged) + f"|opt={optimize_order}"
    cached = _cache_get(f"route|{sig}")
    if isinstance(cached, AccountMapRouteResult):
        return cached

    key = _google_maps_api_key()
    if key:
        origin = arranged[0]
        dest = arranged[-1]
        mids = arranged[1:-1]
        do_opt = bool(optimize_order and len(mids) >= 2)
        payload: dict = {
            "origin": {
                "location": {
                    "latLng": {"latitude": float(origin.lat), "longitude": float(origin.lng)}
                }
            },
            "destination": {
                "location": {
                    "latLng": {"latitude": float(dest.lat), "longitude": float(dest.lng)}
                }
            },
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_UNAWARE",
            "optimizeWaypointOrder": do_opt,
        }
        if mids:
            payload["intermediates"] = [
                {
                    "location": {
                        "latLng": {"latitude": float(m.lat), "longitude": float(m.lng)}
                    }
                }
                for m in mids
            ]
        field_mask = (
            "routes.distanceMeters,routes.duration,"
            "routes.polyline.encodedPolyline,"
            "routes.legs.distanceMeters,routes.legs.duration"
        )
        if do_opt:
            field_mask += ",routes.optimizedIntermediateWaypointIndex"
        try:
            resp = requests.post(
                ROUTES_COMPUTE_URL,
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Goog-Api-Key": key,
                    "X-Goog-FieldMask": field_mask,
                },
                timeout=10.0,
            )
            if resp.status_code == 200:
                routes = (resp.json() or {}).get("routes") or []
                if routes:
                    best = routes[0]
                    opt_idx = best.get("optimizedIntermediateWaypointIndex") or []
                    if do_opt and len(opt_idx) == len(mids):
                        ordered_mids = [mids[int(i)] for i in opt_idx if 0 <= int(i) < len(mids)]
                        if len(ordered_mids) == len(mids):
                            mids = ordered_mids
                    final_stops = [origin, *mids, dest]
                    raw_legs = best.get("legs") or []
                    legs_out: list[AccountMapRouteLegType] = []
                    for idx, leg in enumerate(raw_legs):
                        if idx + 1 >= len(final_stops):
                            break
                        l_m = float(leg.get("distanceMeters") or 0.0) / _METERS_PER_MILE
                        l_s = _parse_duration_seconds(leg.get("duration"))
                        legs_out.append(
                            AccountMapRouteLegType(
                                from_key=final_stops[idx].key,
                                to_key=final_stops[idx + 1].key,
                                miles=round(l_m, 1),
                                minutes=max(1, int(round(l_s / 60.0))) if l_s > 0 else 1,
                            )
                        )
                    encoded = ((best.get("polyline") or {}).get("encodedPolyline")) or ""
                    decoded = decode_encoded_polyline(encoded) if encoded else []
                    path_pts = (
                        [AccountMapRoutePointType(lat=p[0], lng=p[1]) for p in decoded]
                        if decoded
                        else [AccountMapRoutePointType(lat=s.lat, lng=s.lng) for s in final_stops]
                    )
                    tot_m = float(best.get("distanceMeters") or 0.0) / _METERS_PER_MILE
                    tot_s = _parse_duration_seconds(best.get("duration"))
                    res = AccountMapRouteResult(
                        ok=True,
                        source="google_routes",
                        total_miles=round(tot_m, 1),
                        total_minutes=max(1, int(round(tot_s / 60.0))),
                        ordered_keys=[s.key for s in final_stops],
                        legs=legs_out,
                        path=path_pts,
                    )
                    _cache_set(f"route|{sig}", res)
                    return res
        except Exception as exc:  # noqa: BLE001
            logger.warning("Google Routes computeRoutes failed: %s", type(exc).__name__)

    # Fallback: greedy nearest-neighbor + OSRM road geometry / haversine
    ordered_fb = _greedy_order(valid) if optimize_order else list(valid)
    osrm = osrm_route_waypoints([(s.lat, s.lng) for s in ordered_fb])
    legs_fb: list[AccountMapRouteLegType] = []
    tot_miles = 0.0
    for idx in range(len(ordered_fb) - 1):
        a, b = ordered_fb[idx], ordered_fb[idx + 1]
        leg_mi = (_meters_between(a.lat, a.lng, b.lat, b.lng) / _METERS_PER_MILE) * 1.25
        tot_miles += leg_mi
        legs_fb.append(
            AccountMapRouteLegType(
                from_key=a.key,
                to_key=b.key,
                miles=round(leg_mi, 1),
                minutes=max(2, int(round((leg_mi / 32.0) * 60.0))),
            )
        )
    if osrm and osrm.get("miles"):
        tot_miles = float(osrm["miles"])
        path_fb = [
            AccountMapRoutePointType(lat=float(p[0]), lng=float(p[1]))
            for p in (osrm.get("route") or [])
        ]
    else:
        path_fb = [AccountMapRoutePointType(lat=s.lat, lng=s.lng) for s in ordered_fb]
    res = AccountMapRouteResult(
        ok=True,
        source="osrm_fallback",
        total_miles=round(tot_miles, 1),
        total_minutes=max(2, int(round((tot_miles / 32.0) * 60.0))),
        ordered_keys=[s.key for s in ordered_fb],
        legs=legs_fb,
        path=path_fb,
    )
    _cache_set(f"route|{sig}", res)
    return res


# ── 4. "Unpitched Doors Nearby" Expansion Layer (Google Places API New) ──────


@strawberry.type
class AccountMapProspectType:
    place_id: str
    name: str
    address: str
    city: str
    state_code: str
    zip_code: str
    lat: float
    lng: float
    rating: float | None
    user_rating_count: int | None
    primary_type: str
    google_maps_uri: str | None


_PROSPECT_TYPES: dict[str, list[str]] = {
    "liquor": ["liquor_store"],
    "grocery": ["supermarket", "grocery_store"],
    "convenience": ["convenience_store"],
    "bar": ["bar", "wine_bar"],
    "all": ["liquor_store", "supermarket", "grocery_store", "convenience_store"],
}


def discover_nearby_prospects_sync(
    tenant_id: int | None,
    lat: float,
    lng: float,
    radius_miles: float = 8.0,
    category: str = "all",
) -> list[AccountMapProspectType]:
    key = _google_maps_api_key()
    if not key or not geocoding.valid_lat_lng(lat, lng):
        return []

    cat_key = (category or "all").strip().lower()
    included_types = _PROSPECT_TYPES.get(cat_key, _PROSPECT_TYPES["all"])
    radius_m = min(max(float(radius_miles or 8.0), 1.0), 25.0) * _METERS_PER_MILE

    cache_key = f"prospects|{tenant_id}|{lat:.3f}|{lng:.3f}|{radius_m:.0f}|{cat_key}"
    cached = _cache_get(cache_key)
    if isinstance(cached, list):
        return cached

    # Gather existing store addresses & coordinates for this tenant to exclude
    from events.models import AccountListEntry, Request

    known_addrs: set[str] = set()
    known_pts: list[tuple[float, float]] = []

    req_qs = Request.objects.filter(deleted_at__isnull=True)
    if tenant_id is not None:
        req_qs = req_qs.filter(tenant_id=tenant_id)
    for addr, coords in req_qs.values_list("address", "coordinates")[:3000]:
        if addr:
            known_addrs.add(normalise_address(addr))
        if coords and len(coords) >= 2 and geocoding.valid_lat_lng(coords[0], coords[1]):
            known_pts.append((float(coords[0]), float(coords[1])))

    if tenant_id is not None:
        for e_addr, e_city, e_state, e_zip, e_lat, e_lng in AccountListEntry.objects.filter(
            tenant_id=tenant_id
        ).values_list("address", "city", "state", "zip", "lat", "lng")[:5000]:
            joined = ", ".join(p for p in (e_addr, e_city, f"{e_state} {e_zip}".strip()) if p)
            if joined:
                known_addrs.add(normalise_address(joined))
            if e_addr:
                known_addrs.add(normalise_address(e_addr))
            if geocoding.valid_lat_lng(e_lat, e_lng):
                known_pts.append((float(e_lat), float(e_lng)))

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": (
            "places.id,places.displayName,places.formattedAddress,"
            "places.location,places.rating,places.userRatingCount,"
            "places.primaryTypeDisplayName,places.businessStatus,"
            "places.googleMapsUri,places.addressComponents"
        ),
    }
    body = {
        "includedTypes": included_types,
        "maxResultCount": 20,
        "locationRestriction": {
            "circle": {
                "center": {"latitude": float(lat), "longitude": float(lng)},
                "radius": min(radius_m, 50_000.0),
            }
        },
    }

    try:
        resp = requests.post(
            PLACES_NEARBY_URL, json=body, headers=headers, timeout=_HTTP_TIMEOUT
        )
        if resp.status_code != 200:
            return []
        raw_places = (resp.json() or {}).get("places") or []
    except Exception as exc:  # noqa: BLE001
        logger.debug("Places searchNearby failed (%s)", type(exc).__name__)
        return []

    out: list[AccountMapProspectType] = []
    for p in raw_places:
        if not isinstance(p, dict):
            continue
        b_status = str(p.get("businessStatus") or "").upper()
        if b_status == "CLOSED_PERMANENTLY":
            continue
        loc = p.get("location") or {}
        p_lat = loc.get("latitude")
        p_lng = loc.get("longitude")
        if not geocoding.valid_lat_lng(p_lat, p_lng):
            continue
        p_lat_f, p_lng_f = float(p_lat), float(p_lng)
        fa = str(p.get("formattedAddress") or "").strip()
        norm_fa = normalise_address(fa)
        norm_street = normalise_address(fa.split(",")[0]) if fa else ""
        if (norm_fa and norm_fa in known_addrs) or (
            norm_street and any(norm_street and k.startswith(norm_street) for k in known_addrs)
        ):
            continue
        if any(_meters_between(p_lat_f, p_lng_f, k_lat, k_lng) <= 95.0 for k_lat, k_lng in known_pts):
            continue

        disp = (p.get("displayName") or {}).get("text") or ""
        name = str(disp).strip()
        if not name:
            continue

        city = state_code = zip_code = ""
        for comp in p.get("addressComponents") or []:
            if not isinstance(comp, dict):
                continue
            types = set(comp.get("types") or [])
            if "locality" in types and not city:
                city = str(comp.get("longText") or comp.get("shortText") or "").strip()
            elif "administrative_area_level_1" in types and not state_code:
                state_code = str(comp.get("shortText") or "").strip().upper()
            elif "postal_code" in types and not zip_code:
                zip_code = str(comp.get("longText") or comp.get("shortText") or "").strip()

        if not state_code and fa:
            geo = parse_address_geo(fa)
            city = city or (geo.city or "")
            state_code = state_code or (geo.state_code or "")
            zip_code = zip_code or (geo.zip or "")

        type_label = str(((p.get("primaryTypeDisplayName") or {}).get("text")) or "Retailer").strip()
        rating_val = p.get("rating")
        count_val = p.get("userRatingCount")
        out.append(
            AccountMapProspectType(
                place_id=str(p.get("id") or ""),
                name=name,
                address=fa,
                city=city,
                state_code=state_code,
                zip_code=zip_code,
                lat=p_lat_f,
                lng=p_lng_f,
                rating=round(float(rating_val), 1) if rating_val is not None else None,
                user_rating_count=int(count_val) if count_val is not None else None,
                primary_type=type_label,
                google_maps_uri=str(p.get("googleMapsUri") or "").strip() or None,
            )
        )

    _cache_set(cache_key, out)
    return out


# ── 5. OpenAI Ask-the-Map Natural Language Filter & Wave Co-Pilot ────────────


@strawberry.type
class AccountMapAiFilterType:
    coverage: str
    states: list[str]
    search_text: str
    overdue_days: int | None
    signals_only: bool
    auto_select_wave: bool
    explanation: str


_NL_FILTER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "coverage",
        "states",
        "search_text",
        "overdue_days",
        "signals_only",
        "auto_select_wave",
        "explanation",
    ],
    "properties": {
        "coverage": {
            "type": "string",
            "enum": ["all", "never_visited", "sampled", "repeat", "planned"],
        },
        "states": {"type": "array", "items": {"type": "string"}},
        "search_text": {"type": "string"},
        "overdue_days": {"type": ["integer", "null"]},
        "signals_only": {"type": "boolean"},
        "auto_select_wave": {"type": "boolean"},
        "explanation": {"type": "string"},
    },
}


def _deterministic_nl_parse(raw: str) -> AccountMapAiFilterType:
    text = " ".join(str(raw or "").split())
    low = text.lower()
    coverage = "all"
    if any(w in low for w in ("never visited", "unvisited", "no visit", "not visited", "0 visits", "new accounts")):
        coverage = "never_visited"
    elif any(w in low for w in ("repeat", "2+", "multiple visits", "top converting", "proven")):
        coverage = "repeat"
    elif any(w in low for w in ("planned", "upcoming", "scheduled")):
        coverage = "planned"
    elif "sampled" in low or "1 visit" in low:
        coverage = "sampled"

    states: list[str] = []
    for name, code in sorted(US_STATE_NAME_TO_CODE.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(name)}\b", low) and code not in states:
            states.append(code)
    for tok in re.findall(r"\b([A-Z]{2})\b", text):
        if tok in US_STATE_CODES and tok not in ("IN", "OR", "ME", "OK", "HI", "AL", "NO", "ON", "AT", "BY") and tok not in states:
            states.append(tok)

    overdue_days: int | None = None
    m_days = re.search(r"(\d{2,3})\s*(?:\+?\s*)?days?", low)
    if m_days and any(w in low for w in ("overdue", "haven't", "havent", "not visited", "since", "ago", "stale", "dormant")):
        overdue_days = int(m_days.group(1))
    elif "overdue" in low or "dormant" in low or "stale" in low:
        overdue_days = 60

    signals_only = any(
        w in low for w in ("oos", "out of stock", "out-of-stock", "reorder", "buyer lead", "competitor", "signal")
    )
    auto_select_wave = any(
        w in low for w in ("book", "wave", "blitz", "schedule", "select")
    )

    # Residual retailer/city keyword if user named a banner like "Total Wine" or "Liquor"
    cleaned = low
    for name in US_STATE_NAME_TO_CODE:
        cleaned = re.sub(rf"\b{re.escape(name)}\b", " ", cleaned)
    noise = (
        r"\b(show|me|all|stores|accounts|doors|in|and|or|with|without|we|haven't|havent|"
        r"visited|never|unvisited|repeat|sampled|planned|overdue|days|ago|for|a|the|"
        r"book|wave|schedule|blitz|select|oos|out|of|stock|reorder|leads?|signals?|that|are|have|no)\b"
    )
    cleaned = re.sub(noise, " ", cleaned)
    cleaned = re.sub(r"\b\d+\+?\b", " ", cleaned)
    for st in states:
        cleaned = re.sub(rf"\b{st.lower()}\b", " ", cleaned)
    search_text = " ".join(cleaned.split()).strip(" ,.-")

    parts = []
    if coverage != "all":
        parts.append(coverage.replace("_", " ").title())
    if states:
        parts.append(", ".join(states))
    if overdue_days:
        parts.append(f"Overdue {overdue_days}d+")
    if signals_only:
        parts.append("OOS & Reorder signals")
    if search_text:
        parts.append(f"matching “{search_text}”")
    explanation = " · ".join(parts) if parts else f"Searching “{text}”"

    return AccountMapAiFilterType(
        coverage=coverage,
        states=states,
        search_text=search_text if parts else text,
        overdue_days=overdue_days,
        signals_only=signals_only,
        auto_select_wave=auto_select_wave,
        explanation=explanation,
    )


def parse_account_map_query_sync(query: str) -> AccountMapAiFilterType:
    text = " ".join(str(query or "").split()).strip()
    if not text:
        return AccountMapAiFilterType(
            coverage="all",
            states=[],
            search_text="",
            overdue_days=None,
            signals_only=False,
            auto_select_wave=False,
            explanation="Showing all stores",
        )

    cache_key = f"nlq|{text.lower()}"
    cached = _cache_get(cache_key)
    if isinstance(cached, AccountMapAiFilterType):
        return cached

    try:
        _auth_headers()
        with ai_telemetry_context(feature="account_map_query"):
            parsed = generate_json(
                (
                    "Convert a user's natural-language Account Map search into structured filters.\n"
                    "- coverage: 'never_visited' (unvisited/0 demos), 'sampled' (1 demo), 'repeat' (2+ demos), 'planned' (future visit booked), or 'all'.\n"
                    "- states: 2-letter uppercase US state codes mentioned (e.g. ['WI', 'MN']). Empty if none.\n"
                    "- search_text: ONLY a specific retailer banner, store type keyword (e.g. 'liquor', 'Total Wine'), or city name to match. MUST be '' when the user only asked for states/coverage/overdue/signals!\n"
                    "- overdue_days: integer days when asking for dormant/overdue/not visited in X days (default 60 if 'overdue' with no number), else null.\n"
                    "- signals_only: true if asking for OOS, out-of-stock, reorder leads, buyer requests, or competitor promos.\n"
                    "- auto_select_wave: true ONLY if the user explicitly asks to book, schedule, select, or build a wave/blitz.\n"
                    "- explanation: concise 1-line summary of the applied filters (max 12 words)."
                ),
                text,
                schema=_NL_FILTER_SCHEMA,
                schema_name="account_map_filter",
                max_tokens=300,
                small=True,
                timeout=12.0,
            )
        if not isinstance(parsed, dict):
            raise AiUnavailable("Empty account map filter parse.")
        states = [
            str(s).strip().upper()
            for s in (parsed.get("states") or [])
            if str(s).strip().upper() in US_STATE_CODES
        ]
        cov = str(parsed.get("coverage") or "all").strip().lower()
        if cov not in ("all", "never_visited", "sampled", "repeat", "planned"):
            cov = "all"
        od = parsed.get("overdue_days")
        overdue_val = int(od) if isinstance(od, int) and od > 0 else None
        res = AccountMapAiFilterType(
            coverage=cov,
            states=states,
            search_text=str(parsed.get("search_text") or "").strip(),
            overdue_days=overdue_val,
            signals_only=bool(parsed.get("signals_only")),
            auto_select_wave=bool(parsed.get("auto_select_wave")),
            explanation=str(parsed.get("explanation") or "").strip() or "AI filters applied",
        )
        _cache_set(cache_key, res)
        return res
    except (AiUnavailable, Exception):  # noqa: BLE001
        res = _deterministic_nl_parse(text)
        _cache_set(cache_key, res)
        return res


# ── 6. Smart Distributor CSV / Account Roster Cleanup on Upload ──────────────


@strawberry.type
class CleanedAccountListRowType:
    name: str
    address: str
    city: str
    state: str
    zip: str
    chain: str
    notes: str
    lat: float | None
    lng: float | None


@strawberry.type
class CleanAccountListResultType:
    rows: list[CleanedAccountListRowType]
    cleaned_names: int
    extracted_chains: int
    split_addresses: int
    deduped_in_file: int
    used_ai: bool


_ACRONYMS = frozenset(
    {
        "HEB",
        "H-E-B",
        "ABC",
        "THC",
        "CBD",
        "NYC",
        "LA",
        "USA",
        "BP",
        "ARCO",
        "CVS",
        "IGA",
        "NE",
        "NW",
        "SE",
        "SW",
    }
)
_STORE_NUM_RE = re.compile(
    r"(?:\s*[-–—]?\s*(?:\bstore\b|\bloc(?:ation)?\b|\bunit\b|#)\s*#?\s*([A-Za-z0-9-]+))\b",
    re.IGNORECASE,
)
_COMMON_ABBREVS = (
    (re.compile(r"\bMKTPLC\b", re.IGNORECASE), "Marketplace"),
    (re.compile(r"\bMKT\b", re.IGNORECASE), "Market"),
    (re.compile(r"\bLIQ\b\.?", re.IGNORECASE), "Liquors"),
    (re.compile(r"\bPKG\b\.?", re.IGNORECASE), "Package"),
    (re.compile(r"\bBEV\b\.?", re.IGNORECASE), "Beverage"),
    (re.compile(r"\bSUPERMKT\b", re.IGNORECASE), "Supermarket"),
    (re.compile(r"\bBROS\b\.?", re.IGNORECASE), "Brothers"),
)


def _smart_title(text: str) -> str:
    s = " ".join(str(text or "").split()).strip()
    if not s:
        return ""
    whole_all_case = s.isupper() or s.islower()
    words = []
    for tok in s.split(" "):
        bare = tok.strip(".,()#")
        if bare.upper() in _ACRONYMS:
            words.append(tok.upper())
        elif re.match(r"^\d+(?:st|nd|rd|th)$", bare, re.IGNORECASE):
            words.append(tok.lower())
        elif whole_all_case or (len(bare) > 1 and bare.isupper()):
            words.append(re.sub(r"'S\b", "'s", tok.capitalize()))
        else:
            words.append(tok)
    return " ".join(words)


def _deterministic_clean_row(row) -> tuple[CleanedAccountListRowType, bool, bool, bool]:
    raw_name = " ".join(str(getattr(row, "name", "") or "").split()).strip()
    raw_addr = " ".join(str(getattr(row, "address", "") or "").split()).strip()
    raw_city = " ".join(str(getattr(row, "city", "") or "").split()).strip()
    raw_state = " ".join(str(getattr(row, "state", "") or "").split()).strip()
    raw_zip = " ".join(str(getattr(row, "zip", "") or "").split()).strip()
    raw_chain = " ".join(str(getattr(row, "chain", "") or "").split()).strip()
    raw_notes = " ".join(str(getattr(row, "notes", "") or "").split()).strip()

    name_changed = False
    chain_added = False
    addr_split = False

    # Split mashed address FIRST so `city` is available to strip trailing "- <CITY>"
    # suffixes on distributor store names even when the CSV had no separate City column.
    city = _smart_title(raw_city)
    state = (
        raw_state.upper()
        if len(raw_state) == 2
        else US_STATE_NAME_TO_CODE.get(raw_state.lower(), raw_state)
    )
    zip_code = raw_zip
    address = raw_addr

    if address and (not city or not state or not zip_code):
        geo = parse_address_geo(address)
        if geo.state_code and not state:
            state = geo.state_code
            addr_split = True
        if geo.zip and not zip_code:
            zip_code = geo.zip
            addr_split = True
        if geo.city and not city:
            city = _smart_title(geo.city)
            addr_split = True
        if "," in address and city and state:
            street_only = address.split(",")[0].strip()
            if street_only and any(ch.isdigit() for ch in street_only):
                address = _smart_title(street_only)
    else:
        address = _smart_title(address)

    expanded = raw_name
    for pat, repl in _COMMON_ABBREVS:
        expanded = pat.sub(repl, expanded)

    store_num = ""
    m_num = _STORE_NUM_RE.search(expanded)
    if m_num:
        store_num = m_num.group(1)
        expanded = (expanded[: m_num.start()] + " " + expanded[m_num.end() :]).strip()

    # Strip trailing "- CITY" suffix when city is known ("Marketplace Foods - Menomonie")
    if " - " in expanded:
        head, tail = expanded.split(" - ", 1)
        if city and tail.strip().lower() == city.lower():
            expanded = head.strip()
        elif parse_address_geo(tail).state_code:
            expanded = head.strip()

    clean_name = _smart_title(expanded)
    if clean_name != raw_name:
        name_changed = True

    chain = _smart_title(raw_chain)
    if not chain and clean_name:
        chain = re.sub(r"\s+#\d+.*$", "", clean_name).split(" - ")[0].strip()
        chain_added = True

    notes = raw_notes
    if store_num and f"#{store_num}".lower() not in notes.lower():
        tag = f"Store #{store_num}"
        notes = f"{tag} · {notes}" if notes else tag

    return (
        CleanedAccountListRowType(
            name=clean_name or raw_name,
            address=address,
            city=city,
            state=state,
            zip=zip_code,
            chain=chain,
            notes=notes,
            lat=getattr(row, "lat", None),
            lng=getattr(row, "lng", None),
        ),
        name_changed,
        chain_added,
        addr_split,
    )


_AI_BANNER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["idx", "name", "chain"],
                "properties": {
                    "idx": {"type": "integer"},
                    "name": {"type": "string"},
                    "chain": {"type": "string"},
                },
            },
        }
    },
}


def clean_account_list_upload_sync(rows: list) -> CleanAccountListResultType:
    """Normalize & deduplicate uploaded distributor CSV rows before saving."""
    from events.account_list import dedupe_key

    cleaned_rows: list[CleanedAccountListRowType] = []
    seen_keys: set[str] = set()
    cleaned_names = extracted_chains = split_addresses = deduped = 0

    for raw in (rows or [])[:2000]:
        if not str(getattr(raw, "name", "") or "").strip():
            continue
        item, n_chg, c_add, a_spl = _deterministic_clean_row(raw)
        key = dedupe_key(item.name, item.address, item.city, item.state, item.zip)
        if key in seen_keys:
            deduped += 1
            continue
        seen_keys.add(key)
        if n_chg:
            cleaned_names += 1
        if c_add:
            extracted_chains += 1
        if a_spl:
            split_addresses += 1
        cleaned_rows.append(item)

    # Optional OpenAI pass on up to 60 ambiguous/abbreviated store names so
    # cryptic distributor codes ("TW&M 412", "SPECS #08", "BINNYS BEV DEPOT")
    # unify onto canonical retail banners without slowing huge uploads.
    used_ai = False
    ambiguous = [
        (idx, r.name, r.city, r.state)
        for idx, r in enumerate(cleaned_rows)
        if len(r.name) >= 3
        and (
            any(ch.isdigit() for ch in r.name)
            or "&" in r.name
            or len(r.name.split()) >= 4
            or any(tok in r.name.upper() for tok in ("TW", "SPEC", "BINNY", " Bev", "LIQ", "INC", "LLC", "CORP", "DBA"))
        )
    ][:60]

    if ambiguous:
        try:
            _auth_headers()
            lines = "\n".join(
                f"{idx}\t{nm}\t{ct}, {st}" for idx, nm, ct, st in ambiguous
            )
            with ai_telemetry_context(feature="account_list_clean"):
                parsed = generate_json(
                    (
                        "Normalize messy distributor retail account names into clean display "
                        "`name` and canonical retail `chain` banner (strip LLC/Inc/DBA/store numbers/city suffixes; "
                        "keep real brand punctuation like H-E-B, 7-Eleven, Total Wine & More, Spec's, Binny's). "
                        "Never invent addresses or change independent store names unpredictably."
                    ),
                    lines,
                    schema=_AI_BANNER_SCHEMA,
                    schema_name="cleaned_banners",
                    max_tokens=1200,
                    small=True,
                    service_tier="flex",
                    timeout=14.0,
                )
            ai_items = (parsed or {}).get("items") or [] if isinstance(parsed, dict) else []
            if ai_items:
                used_ai = True
                for entry in ai_items:
                    idx = int(entry.get("idx", -1))
                    if 0 <= idx < len(cleaned_rows):
                        new_name = str(entry.get("name") or "").strip()
                        new_chain = str(entry.get("chain") or "").strip()
                        cur = cleaned_rows[idx]
                        if new_name and new_name != cur.name:
                            cleaned_names += 1
                            cur.name = new_name
                        if new_chain:
                            cur.chain = new_chain
        except Exception:  # noqa: BLE001
            used_ai = False

    return CleanAccountListResultType(
        rows=cleaned_rows,
        cleaned_names=cleaned_names,
        extracted_chains=extracted_chains,
        split_addresses=split_addresses,
        deduped_in_file=deduped,
        used_ai=used_ai,
    )


# ── Strawberry GraphQL Queries & Mutations ───────────────────────────────────


@strawberry.type
class AccountMapIntelQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def account_map_place_intel(
        self,
        info: strawberry.Info,
        store_key: str,
        name: str,
        address: str,
        lat: float,
        lng: float,
        tenant_id: strawberry.ID | None = None,
    ) -> AccountMapPlaceIntelType:
        resolved = await _resolve_optional_tenant(info, tenant_id)
        return await sync_to_async(fetch_account_map_place_intel_sync)(
            resolved, store_key, name, address, lat, lng
        )

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def account_map_nearby_prospects(
        self,
        info: strawberry.Info,
        lat: float,
        lng: float,
        radius_miles: float = 8.0,
        category: str = "all",
        tenant_id: strawberry.ID | None = None,
    ) -> list[AccountMapProspectType]:
        resolved = await _resolve_optional_tenant(info, tenant_id)
        return await sync_to_async(discover_nearby_prospects_sync)(
            resolved, lat, lng, radius_miles, category
        )


@strawberry.type
class AccountMapIntelMutations:
    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def repair_account_map_pins(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        limit: int | None = None,
    ) -> AccountMapRepairResult:
        resolved = await _resolve_optional_tenant(info, tenant_id)
        return await sync_to_async(repair_account_map_pins_sync)(
            resolved, limit or _REPAIR_BATCH_MAX
        )

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def account_map_optimize_route(
        self,
        info: strawberry.Info,
        stops: list[AccountMapRouteStopInput],
        optimize_order: bool = True,
    ) -> AccountMapRouteResult:
        return await sync_to_async(compute_wave_route_sync)(stops, optimize_order)

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def account_map_parse_query(
        self,
        info: strawberry.Info,
        query: str,
        tenant_id: strawberry.ID | None = None,
    ) -> AccountMapAiFilterType:
        await _resolve_optional_tenant(info, tenant_id)
        return await sync_to_async(parse_account_map_query_sync)(query)

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def clean_account_list_upload(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        accounts: list[AccountListEntryInput],
    ) -> CleanAccountListResultType:
        resolved = await _resolve_optional_tenant(info, tenant_id)
        if resolved is None:
            raise GraphQLError("Choose a brand first.")
        return await sync_to_async(clean_account_list_upload_sync)(accounts)
