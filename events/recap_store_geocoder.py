"""Resolve store name, address, and map coordinates for filed-recap Events and Requests.

Strict Google Maps Platform ToS & privacy posture:
  - Flow is strictly 1-way:
    Spark internal DB strings -> OpenAI query normalization (flagship model tier:
    ``OPENAI_STORE_GEOCODE_MODEL`` / ``OPENAI_MODEL`` -> ``gpt-6.2-sol`` -> ``gpt-5.4``
    with deterministic fallback) -> Google Places API (New) ``places:searchText``
    -> deterministic Python US-state guardrail -> ``EventMapPoint`` / ``RequestMapPoint``.
  - NEVER pass any Google Maps / Places response (``displayName``,
    ``formattedAddress``, ``location``, etc.) into OpenAI prompts.
  - NEVER mutate ``Event.coordinates`` or ``Request.coordinates`` (those feed
    BA clock-in geofences).
  - PII (emails, phone numbers, ambassador names, contact/manager fields) is
    stripped via ``recaps.recap_location.scrub`` before leaving Spark.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import requests
from django.conf import settings
from django.db import connection, transaction

from events import geocoding
from events.map_points import (
    address_hash,
    is_lookup_worthy,
    own_point,
    store_context_hash,
)
from events.market import parse_address_geo
from events.store_labels import clean_store_label, is_date_only
from events.us_state_bounds import (
    point_matches_expected_state,
    trusted_account_map_point,
)
from events.us_states import US_STATE_CODES, US_STATE_NAME_TO_CODE
from recaps.recap_location import (
    _ADDRESS_FIELD_RE,
    _CITY_FIELD_RE,
    _NOT_STORE_FIELD_RE,
    _PII_FIELD_RE,
    _STATE_FIELD_RE,
    _STORE_FIELD_RE,
    _STORE_NUMBER_FIELD_RE,
    scrub,
    state_code_of,
)
from utils.ai_text import AiUnavailable, generate_json
from utils.map_matching import _google_maps_api_key
from utils.outbound import block_if_suppressed

logger = logging.getLogger(__name__)

PLACES_TEXT_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_TIMEOUT_SECONDS = 6.0
OPENAI_TIMEOUT_SECONDS = 20.0
_FLAGSHIP_FALLBACK_MODELS = ("gpt-6.2-sol", "gpt-5.4")

_MARKET_FIELD_RE = re.compile(r"\bmarket\b", re.I)

_NON_PLACE_EXACT = frozenset(
    {
        "",
        "tbd",
        "tba",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "pending",
        "product seeding",
        "seeding",
        "online",
        "virtual",
        "remote",
    }
)
_GENERIC_EVENT_TOKENS = frozenset(
    {
        "shift",
        "demo",
        "sampling",
        "retail sampling",
        "walk-up",
        "walk up",
        "walkup",
        "visit",
        "event",
        "activation",
        "store",
        "recap",
    }
)

_STORE_QUERY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["is_physical_store", "store_name", "city", "state", "places_query"],
    "properties": {
        "is_physical_store": {"type": "boolean"},
        "store_name": {"type": "string"},
        "city": {"type": "string"},
        "state": {"type": "string"},
        "places_query": {"type": "string"},
    },
}

_SYSTEM_PROMPT = (
    "You normalize Spark field-marketing event and recap metadata into a Google Places "
    "Text Search query for a single physical retail store, bar, restaurant, or venue in North America.\n"
    "Rules:\n"
    "- Use ONLY the internal fields provided in the user JSON.\n"
    "- If the metadata represents a non-physical activation (e.g., product seeding, online/virtual, "
    "TBD, N/A, date-only, or contains no store/venue name or address), set is_physical_store=false "
    "and places_query=''.\n"
    "- Strip event dates, shift times, and internal notes from store_name and places_query.\n"
    "- Return state as a 2-letter US state code (e.g. 'OR', 'TX') when known, else ''.\n"
    "- Build places_query combining the clean store name, store number if present, street/city, and state."
)


@dataclass(frozen=True)
class StoreContext:
    raw_address: str
    street_candidate: str
    retailer_name: str
    event_name: str
    recap_name: str
    request_name: str
    city_or_location: str
    state_code: str
    state_name: str
    custom_location_fields: tuple[tuple[str, str], ...]
    digest: str
    has_place_signal: bool


@dataclass(frozen=True)
class StoreResolutionResult:
    outcome: str
    point: tuple[float, float] | None
    resolved_name: str = ""
    resolved_address: str = ""
    detail: str = ""
    used_cache: bool = False


def _clean_text(value: object) -> str:
    return " ".join(str(value or "").split())


def _scrub_text(value: object, names: list[str] | None = None) -> str:
    cleaned = _clean_text(value)
    if not cleaned:
        return ""
    return _clean_text(scrub(cleaned, names))


def _is_meaningful_place_text(text: str) -> bool:
    cleaned = clean_store_label(text).strip()
    if not cleaned or is_date_only(cleaned):
        return False
    low = cleaned.casefold()
    if low in _NON_PLACE_EXACT or low in _GENERIC_EVENT_TOKENS:
        return False
    # Reject bare US state names/codes alone without any store or street signal.
    if state_code_of(cleaned):
        return False
    return bool(re.search(r"[A-Za-z]{2,}", cleaned))


def _normalize_state_code(*candidates: str | None) -> str:
    for cand in candidates:
        code = state_code_of(cand)
        if code:
            return code
    return ""


def _custom_field_snippets(
    cfvs: Iterable[tuple[str, str]],
    *,
    people_names: list[str] | None = None,
) -> tuple[tuple[tuple[str, str], ...], str, str, str]:
    """Return ``(custom_location_fields, street_addr, city, state_code)``."""
    fields: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    street_addr = ""
    city = ""
    state_code = ""

    for raw_label, raw_val in cfvs:
        label = _clean_text(raw_label)
        val = _scrub_text(raw_val, people_names)
        if not label or not val or val[0] in "[{" or len(val) > 160:
            continue
        if _PII_FIELD_RE.search(label):
            continue
        is_store_num = bool(_STORE_NUMBER_FIELD_RE.search(label))
        is_addr = bool(_ADDRESS_FIELD_RE.search(label))
        is_city = bool(_CITY_FIELD_RE.search(label))
        is_state = bool(
            _STATE_FIELD_RE.search(label)
            and not re.search(r"statement|status", label, re.I)
        )
        is_store = bool(
            (_STORE_FIELD_RE.search(label) or _MARKET_FIELD_RE.search(label))
            and not _NOT_STORE_FIELD_RE.search(label)
        )
        if not (is_store_num or is_addr or is_city or is_state or is_store):
            continue
        pair = (label, val)
        if pair not in seen:
            seen.add(pair)
            fields.append(pair)
        if is_addr and not street_addr and is_lookup_worthy(val):
            street_addr = val
        elif is_city and not city and not is_date_only(val):
            city = val
        elif is_state and not state_code:
            state_code = state_code_of(val)
    return tuple(fields), street_addr, city, state_code


def _extract_ba_names_from_recap(recap) -> list[str]:
    names: list[str] = []
    ext = getattr(recap, "external_ba_name", None)
    if ext:
        names.append(str(ext))
    amb = getattr(recap, "ambassador", None)
    if amb is not None:
        user = getattr(amb, "user", None)
        if user is not None:
            names.extend(
                [
                    getattr(user, "first_name", "") or "",
                    getattr(user, "last_name", "") or "",
                    getattr(user, "username", "") or "",
                ]
            )
        amb_name = getattr(amb, "name", "") or ""
        if amb_name:
            names.append(amb_name)
    return [n for n in names if n]


def _pick_latest_filed_recap(event_id: int):
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    custom = (
        CustomRecap.objects.filter(custom_filed_q(), event_id=event_id, archived_at__isnull=True)
        .select_related("retailer", "location", "location__state", "state", "ambassador__user")
        .prefetch_related("custom_field_value__custom_field")
        .order_by("-approved", "-submitted_at", "-id")
        .first()
    )
    if custom is not None:
        return custom, True
    legacy = (
        Recap.objects.filter(legacy_filed_q(), event_id=event_id, archived_at__isnull=True)
        .select_related("retailer", "location", "location__state", "state", "ambassador__user")
        .order_by("-approved", "-submited_at", "-id")
        .first()
    )
    if legacy is not None:
        return legacy, False
    return None, False


def _build_context(
    *,
    raw_address: str,
    typed_address: str = "",
    retailer_name: str = "",
    event_name: str = "",
    recap_name: str = "",
    request_name: str = "",
    city_or_location: str = "",
    state_code: str = "",
    state_name: str = "",
    cfv_pairs: Iterable[tuple[str, str]] = (),
    people_names: list[str] | None = None,
) -> StoreContext:
    raw_addr = _scrub_text(raw_address, people_names)
    typed_addr = _scrub_text(typed_address, people_names)
    ret_name = _scrub_text(retailer_name, people_names)
    ev_name = _scrub_text(event_name, people_names)
    rc_name = _scrub_text(recap_name, people_names)
    rq_name = _scrub_text(request_name, people_names)

    custom_fields, cfv_street, cfv_city, cfv_state = _custom_field_snippets(
        cfv_pairs, people_names=people_names
    )

    geo_raw = parse_address_geo(raw_addr) if raw_addr else None
    geo_typed = parse_address_geo(typed_addr) if typed_addr else None
    geo_cfv = parse_address_geo(cfv_street) if cfv_street else None

    city = _clean_text(
        city_or_location
        or cfv_city
        or (geo_raw.city if geo_raw else "")
        or (geo_typed.city if geo_typed else "")
        or (geo_cfv.city if geo_cfv else "")
    )
    resolved_state = _normalize_state_code(
        state_code,
        state_name,
        geo_raw.state_code if geo_raw else "",
        geo_typed.state_code if geo_typed else "",
        cfv_state,
        geo_cfv.state_code if geo_cfv else "",
    )
    resolved_state_name = _clean_text(state_name)

    street_candidate = ""
    for candidate in (raw_addr, typed_addr, cfv_street):
        if is_lookup_worthy(candidate):
            street_candidate = candidate
            break

    if is_lookup_worthy(raw_addr):
        digest = address_hash(raw_addr)
    else:
        ctx_fields = list(custom_fields)
        if typed_addr:
            ctx_fields.append(("typed_store_address", typed_addr))
        if rq_name:
            ctx_fields.append(("request_name", rq_name))
        digest = store_context_hash(
            raw_address=raw_addr,
            retailer_name=ret_name,
            event_name=ev_name,
            recap_name=rc_name,
            city_or_location=city,
            state_code=resolved_state,
            custom_location_fields=ctx_fields,
        )

    place_texts = [
        raw_addr,
        typed_addr,
        ret_name,
        ev_name,
        rc_name,
        rq_name,
        *(val for _lbl, val in custom_fields),
    ]
    has_place_signal = bool(street_candidate) or any(
        _is_meaningful_place_text(t) for t in place_texts
    )

    return StoreContext(
        raw_address=raw_addr,
        street_candidate=street_candidate,
        retailer_name=ret_name,
        event_name=ev_name,
        recap_name=rc_name,
        request_name=rq_name,
        city_or_location=city,
        state_code=resolved_state,
        state_name=resolved_state_name,
        custom_location_fields=custom_fields,
        digest=digest,
        has_place_signal=has_place_signal,
    )


def gather_event_store_context(
    event,
    *,
    recap=None,
    is_custom: bool | None = None,
    cfv_pairs: Iterable[tuple[str, str]] | None = None,
) -> StoreContext:
    """Gather ONLY Spark's internal DB strings for an ``Event``."""
    if recap is None and getattr(event, "pk", None):
        recap, is_custom = _pick_latest_filed_recap(int(event.pk))

    people_names = _extract_ba_names_from_recap(recap) if recap is not None else []
    ev_req = getattr(event, "request", None) if getattr(event, "request_id", None) else None

    recap_retailer = getattr(recap, "retailer", None) if recap is not None else None
    ev_retailer = getattr(event, "retailer", None)
    req_retailer = getattr(ev_req, "retailer", None) if ev_req is not None else None

    retailer_name = (
        getattr(recap_retailer, "name", None)
        or getattr(recap, "typed_store_name", None)
        or getattr(ev_retailer, "name", None)
        or getattr(req_retailer, "name", None)
        or getattr(ev_req, "retailer_name", None)
        or ""
    )

    recap_loc = getattr(recap, "location", None) if recap is not None else None
    ev_loc = getattr(event, "location", None)
    ret_loc = getattr(recap_retailer or ev_retailer, "location", None)
    city_or_location = (
        getattr(recap_loc, "name", None)
        or getattr(ev_loc, "name", None)
        or getattr(ret_loc, "name", None)
        or ""
    )

    recap_state = getattr(recap, "state", None) if recap is not None else None
    ev_state = getattr(event, "state", None)
    loc_state = getattr(recap_loc or ev_loc or ret_loc, "state", None)
    state_obj = recap_state or ev_state or loc_state

    if cfv_pairs is None and recap is not None and (is_custom or hasattr(recap, "custom_field_value")):
        cfv_pairs = [
            (
                getattr(getattr(cfv, "custom_field", None), "name", "") or "",
                getattr(cfv, "value", "") or "",
            )
            for cfv in sorted(recap.custom_field_value.all(), key=lambda c: c.id or 0)
        ]

    return _build_context(
        raw_address=getattr(event, "address", "") or "",
        typed_address=getattr(recap, "typed_store_address", "") if recap is not None else "",
        retailer_name=retailer_name,
        event_name=getattr(event, "name", "") or "",
        recap_name=getattr(recap, "name", "") if recap is not None else "",
        request_name=getattr(ev_req, "name", "") if ev_req is not None else "",
        city_or_location=city_or_location,
        state_code=getattr(state_obj, "code", "") or "",
        state_name=getattr(state_obj, "name", "") or "",
        cfv_pairs=cfv_pairs or (),
        people_names=people_names,
    )


def gather_request_store_context(req) -> StoreContext:
    """Gather ONLY Spark's internal DB strings for a ``Request``."""
    retailer = getattr(req, "retailer", None)
    req_loc = getattr(req, "location", None)
    ret_loc = getattr(retailer, "location", None)
    loc = req_loc or ret_loc
    req_state = getattr(req, "state", None)
    loc_state = getattr(loc, "state", None)
    state_obj = req_state or loc_state

    retailer_name = (
        getattr(retailer, "name", None)
        or getattr(req, "retailer_name", None)
        or ""
    )
    return _build_context(
        raw_address=getattr(req, "address", "") or "",
        typed_address=getattr(req, "retailer_address", "") or "",
        retailer_name=retailer_name,
        request_name=getattr(req, "name", "") or "",
        city_or_location=getattr(loc, "name", "") or "",
        state_code=getattr(state_obj, "code", "") or "",
        state_name=getattr(state_obj, "name", "") or "",
    )


def gather_event_store_contexts(events) -> dict[int, StoreContext]:
    """Batch-gather ``StoreContext`` for many ``Event`` instances cleanly."""
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomFieldValue, CustomRecap, Recap

    ev_list = list(events)
    if not ev_list:
        return {}
    ev_ids = [int(e.pk) for e in ev_list if getattr(e, "pk", None)]

    best_recap: dict[int, tuple[object, bool]] = {}
    for cr in (
        CustomRecap.objects.filter(
            custom_filed_q(), event_id__in=ev_ids, archived_at__isnull=True
        )
        .select_related("retailer", "location", "location__state", "state", "ambassador__user")
        .order_by("event_id", "-approved", "-submitted_at", "-id")
    ):
        if cr.event_id not in best_recap:
            best_recap[int(cr.event_id)] = (cr, True)

    missing_ids = [eid for eid in ev_ids if eid not in best_recap]
    if missing_ids:
        for lr in (
            Recap.objects.filter(
                legacy_filed_q(), event_id__in=missing_ids, archived_at__isnull=True
            )
            .select_related("retailer", "location", "location__state", "state", "ambassador__user")
            .order_by("event_id", "-approved", "-submited_at", "-id")
        ):
            if lr.event_id not in best_recap:
                best_recap[int(lr.event_id)] = (lr, False)

    custom_recap_ids = [
        int(rec.pk) for rec, is_cust in best_recap.values() if is_cust
    ]
    cfv_by_recap: dict[int, list[tuple[str, str]]] = {}
    if custom_recap_ids:
        for recap_id, fname, val in (
            CustomFieldValue.objects.filter(custom_recap_id__in=custom_recap_ids)
            .order_by("id")
            .values_list("custom_recap_id", "custom_field__name", "value")
        ):
            cfv_by_recap.setdefault(int(recap_id), []).append(
                (fname or "", val or "")
            )

    out: dict[int, StoreContext] = {}
    for ev in ev_list:
        eid = int(ev.pk)
        recap, is_cust = best_recap.get(eid, (None, False))
        cfvs = cfv_by_recap.get(int(recap.pk), ()) if (recap is not None and is_cust) else ()
        out[eid] = gather_event_store_context(
            ev, recap=recap, is_custom=is_cust, cfv_pairs=cfvs
        )
    return out


def _deterministic_normalize(ctx: StoreContext) -> dict:
    """Fallback normalizer when OpenAI is unavailable or unconfigured."""
    store_candidates: list[str] = []
    if ctx.retailer_name and _is_meaningful_place_text(ctx.retailer_name):
        store_candidates.append(clean_store_label(ctx.retailer_name))

    for label, val in ctx.custom_location_fields:
        if _STORE_FIELD_RE.search(label) and _is_meaningful_place_text(val):
            store_candidates.append(clean_store_label(val))

    for raw in (ctx.recap_name, ctx.event_name, ctx.request_name):
        cleaned = clean_store_label(raw)
        if cleaned and _is_meaningful_place_text(cleaned):
            store_candidates.append(cleaned)

    store_name = store_candidates[0] if store_candidates else ""
    if (
        not store_name
        and ctx.raw_address
        and not is_lookup_worthy(ctx.raw_address)
        and _is_meaningful_place_text(ctx.raw_address)
    ):
        store_name = clean_store_label(ctx.raw_address)

    store_num = ""
    for label, val in ctx.custom_location_fields:
        if _STORE_NUMBER_FIELD_RE.search(label):
            cleaned_num = _clean_text(val)
            if cleaned_num and cleaned_num not in store_name:
                store_num = cleaned_num
                break

    parts: list[str] = []
    if store_name:
        parts.append(f"{store_name} {store_num}".strip() if store_num else store_name)
    addr_text = ctx.raw_address or ctx.street_candidate
    if addr_text and (
        is_lookup_worthy(addr_text) or _is_meaningful_place_text(addr_text)
    ):
        if not store_name or addr_text.casefold() not in store_name.casefold():
            parts.append(addr_text)
    if ctx.city_or_location:
        if not any(ctx.city_or_location.casefold() in p.casefold() for p in parts):
            parts.append(ctx.city_or_location)
    if ctx.state_code:
        if not any(
            re.search(rf"\b{re.escape(ctx.state_code)}\b", p, re.I) for p in parts
        ):
            parts.append(ctx.state_code)

    places_query = ", ".join(p for p in parts if p).strip()
    is_physical = bool(
        places_query
        and (
            store_name
            or ctx.street_candidate
            or _is_meaningful_place_text(ctx.raw_address)
        )
    )
    return {
        "is_physical_store": is_physical,
        "store_name": store_name,
        "city": ctx.city_or_location,
        "state": ctx.state_code,
        "places_query": places_query,
    }


def _flagship_store_models() -> tuple[str, ...]:
    """Deduplicated flagship OpenAI model candidate chain for store normalization."""
    candidates: list[str] = []
    seen: set[str] = set()
    raw_order = (
        getattr(settings, "OPENAI_STORE_GEOCODE_MODEL", "") or "",
        getattr(settings, "OPENAI_MODEL", "") or "",
        *_FLAGSHIP_FALLBACK_MODELS,
    )
    for item in raw_order:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append(clean)
    return tuple(candidates)


def _normalize_query_with_openai(ctx: StoreContext) -> dict:
    """Normalize Spark's own internal strings into a clean Places query.

    Strictly receives ONLY Spark internal strings (never Google Places output).
    Uses the flagship OpenAI model tier and falls back deterministically when
    ``OPENAI_API_KEY`` is unset or all OpenAI candidates fail.
    """
    payload = {
        "retailer_name": ctx.retailer_name,
        "event_name": ctx.event_name,
        "recap_name": ctx.recap_name,
        "request_name": ctx.request_name,
        "raw_address": ctx.raw_address,
        "city_or_location": ctx.city_or_location,
        "state": ctx.state_code or ctx.state_name,
        "custom_fields": [
            {"field": k, "value": v} for k, v in ctx.custom_location_fields
        ],
    }
    try:
        import inspect

        call_kwargs: dict[str, object] = {
            "schema": _STORE_QUERY_SCHEMA,
            "max_tokens": 500,
            "timeout": OPENAI_TIMEOUT_SECONDS,
            "models": _flagship_store_models(),
        }
        target_fn = getattr(generate_json, "side_effect", None)
        inspect_target = target_fn if callable(target_fn) else generate_json
        try:
            sig = inspect.signature(inspect_target)
            accepts_tier = "service_tier" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_tier = True
        if accepts_tier:
            call_kwargs["service_tier"] = "flex"
        raw = generate_json(
            _SYSTEM_PROMPT,
            json.dumps(payload, ensure_ascii=False),
            **call_kwargs,
        )
    except AiUnavailable:
        raw = None
    except Exception as exc:  # noqa: BLE001
        logger.debug("recap_store_geocoder: OpenAI normalize failed (%s)", type(exc).__name__)
        raw = None

    if not isinstance(raw, dict):
        return _deterministic_normalize(ctx)

    is_physical = bool(raw.get("is_physical_store"))
    store_name = _clean_text(raw.get("store_name"))
    city = _clean_text(raw.get("city"))
    state = _normalize_state_code(str(raw.get("state") or ""))
    places_query = _clean_text(raw.get("places_query"))
    if is_physical and not places_query:
        return _deterministic_normalize(ctx)
    return {
        "is_physical_store": is_physical,
        "store_name": store_name,
        "city": city,
        "state": state,
        "places_query": places_query,
    }


def _places_text_search(
    places_query: str,
    *,
    expected_state: str = "",
) -> tuple[str, tuple[float, float] | None, str, str, str]:
    """Call Google Places API (New) ``places:searchText`` with strict FieldMask
    and deterministic US-state guardrail.

    Returns ``(outcome, point, resolved_name, resolved_address, detail)``.
    """
    key = _google_maps_api_key()
    if not key:
        return geocoding.NO_KEY, None, "", "", "no GOOGLE_MAPS_API_KEY set"

    query = _clean_text(places_query)
    if not query:
        return geocoding.NOT_FOUND, None, "", "", "empty places query"

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.location",
    }
    body = {
        "textQuery": query,
        "maxResultCount": 3,
        "regionCode": "US",
    }
    try:
        resp = requests.post(
            PLACES_TEXT_URL, json=body, headers=headers, timeout=PLACES_TIMEOUT_SECONDS
        )
    except Exception as exc:  # noqa: BLE001
        return (
            geocoding.ERROR,
            None,
            "",
            "",
            geocoding._redact(f"request failed: {type(exc).__name__}", key),
        )

    if resp.status_code != 200:
        return geocoding.ERROR, None, "", "", f"HTTP {resp.status_code}"

    try:
        data = resp.json() or {}
    except Exception:  # noqa: BLE001
        return geocoding.ERROR, None, "", "", "unreadable JSON reply"

    places = data.get("places") or []
    if not isinstance(places, list):
        places = []

    exp_state = (expected_state or "").strip().upper()
    if exp_state not in US_STATE_CODES:
        exp_state = US_STATE_NAME_TO_CODE.get(exp_state.lower(), "")

    for place in places[:3]:
        if not isinstance(place, dict):
            continue
        loc = place.get("location") or {}
        if not isinstance(loc, dict):
            continue
        lat, lng = loc.get("latitude"), loc.get("longitude")
        if not geocoding.in_service_area(lat, lng):
            continue
        lat_f, lng_f = float(lat), float(lng)
        display_name = _clean_text((place.get("displayName") or {}).get("text"))
        formatted_addr = _clean_text(place.get("formattedAddress"))

        if not point_matches_expected_state(
            lat_f,
            lng_f,
            expected_state=exp_state,
            resolved_address=formatted_addr,
            require_resolved_state=bool(exp_state),
        ):
            continue

        return (
            geocoding.OK,
            (lat_f, lng_f),
            display_name[:255],
            formatted_addr[:500],
            "found via places",
        )

    return geocoding.NOT_FOUND, None, "", "", "no matching place"


def load_known_store_answers(
    digests: Iterable[str],
) -> dict[str, tuple[str, float | None, float | None, str, str]]:
    """Reuse previously persisted answers across MapPoint & AccountList tables.

    Returns ``{digest: (status, lat, lng, resolved_name, resolved_address)}``.
    """
    from events.models import AccountListEntry, EventMapPoint, RequestMapPoint

    clean_digests = {str(d) for d in digests if d}
    known: dict[str, tuple[str, float | None, float | None, str, str]] = {}
    if not clean_digests:
        return known

    for model in (EventMapPoint, RequestMapPoint):
        for row in model.objects.filter(address_hash__in=clean_digests).order_by("updated_at"):
            if row.status == model.STATUS_OK and geocoding.valid_lat_lng(row.lat, row.lng):
                known[row.address_hash] = (
                    model.STATUS_OK,
                    float(row.lat),
                    float(row.lng),
                    (getattr(row, "resolved_name", "") or "").strip(),
                    (getattr(row, "resolved_address", "") or "").strip(),
                )
            elif row.status == model.STATUS_NOT_FOUND:
                known.setdefault(
                    row.address_hash, (model.STATUS_NOT_FOUND, None, None, "", "")
                )

    for h, name, addr, lat, lng in AccountListEntry.objects.filter(
        address_hash__in=clean_digests,
        position_status__in=(
            AccountListEntry.POSITION_OK,
            AccountListEntry.POSITION_PROVIDED,
        ),
    ).values_list("address_hash", "name", "address", "lat", "lng"):
        if geocoding.valid_lat_lng(lat, lng):
            known[h] = (
                "ok",
                float(lat),
                float(lng),
                (name or "").strip()[:255],
                (addr or "").strip()[:500],
            )
    return known


def resolve_store_context(
    ctx: StoreContext,
    *,
    known: dict[str, tuple[str, float | None, float | None, str, str]] | None = None,
    lookup_fn: Callable[[str], tuple[str, tuple[float, float] | None, str]] | None = None,
) -> StoreResolutionResult:
    """Resolve one :class:`StoreContext` via cache -> street fast-path -> OpenAI -> Places."""
    if not ctx.has_place_signal:
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND,
            point=None,
            detail="no physical store signal",
        )

    if known and ctx.digest in known:
        st, k_lat, k_lng, k_name, k_addr = known[ctx.digest]
        if st == "ok" and k_lat is not None and k_lng is not None:
            if point_matches_expected_state(
                k_lat,
                k_lng,
                expected_state=ctx.state_code,
                raw_address=ctx.raw_address,
                resolved_address=k_addr,
            ):
                return StoreResolutionResult(
                    outcome=geocoding.OK,
                    point=(float(k_lat), float(k_lng)),
                    resolved_name=k_name[:255],
                    resolved_address=k_addr[:500],
                    detail="reused",
                    used_cache=True,
                )
        elif st == "not_found":
            return StoreResolutionResult(
                outcome=geocoding.NOT_FOUND,
                point=None,
                detail="cached not_found",
                used_cache=True,
            )

    street_lookup = lookup_fn or geocoding.lookup_address
    street_not_found = False
    if ctx.street_candidate:
        outcome, point, detail = street_lookup(ctx.street_candidate)
        if outcome == geocoding.OK and point is not None:
            if point_matches_expected_state(
                point[0],
                point[1],
                expected_state=ctx.state_code,
                raw_address=ctx.raw_address or ctx.street_candidate,
                resolved_address=(
                    ctx.street_candidate
                    if ctx.street_candidate != ctx.raw_address
                    else ""
                ),
            ):
                resolved_addr = (
                    ctx.street_candidate[:500]
                    if ctx.street_candidate != ctx.raw_address
                    else ""
                )
                return StoreResolutionResult(
                    outcome=geocoding.OK,
                    point=(float(point[0]), float(point[1])),
                    resolved_name="",
                    resolved_address=resolved_addr,
                    detail=detail,
                )
        elif outcome in (geocoding.NO_KEY, geocoding.ERROR):
            return StoreResolutionResult(outcome=outcome, point=None, detail=detail)
        elif outcome == geocoding.NOT_FOUND:
            street_not_found = True

    if street_not_found and not any(
        _is_meaningful_place_text(t)
        for t in (
            ctx.retailer_name,
            ctx.recap_name,
            ctx.event_name,
            ctx.request_name,
            *(val for _lbl, val in ctx.custom_location_fields),
        )
    ):
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND,
            point=None,
            detail="street address not found",
        )

    norm = _normalize_query_with_openai(ctx)
    if not norm.get("is_physical_store") or not norm.get("places_query"):
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND,
            point=None,
            detail="not a physical store",
        )

    expected_state = ctx.state_code or _normalize_state_code(norm.get("state"))
    outcome, point, resolved_name, resolved_address, detail = _places_text_search(
        norm["places_query"],
        expected_state=expected_state,
    )
    if outcome == geocoding.NO_KEY and street_not_found:
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND,
            point=None,
            detail="street address not found",
        )
    if outcome == geocoding.OK and point is not None and not resolved_name:
        resolved_name = clean_store_label(norm.get("store_name") or "")[:255]
    return StoreResolutionResult(
        outcome=outcome,
        point=point,
        resolved_name=resolved_name,
        resolved_address=resolved_address,
        detail=detail,
    )


def save_event_map_point(
    event_id: int, digest: str, res: StoreResolutionResult
) -> None:
    """Persist ``EventMapPoint`` without ever modifying ``Event.coordinates``."""
    from events.models import EventMapPoint

    if res.outcome == geocoding.OK and res.point is not None:
        EventMapPoint.objects.update_or_create(
            event_id=event_id,
            defaults={
                "lat": res.point[0],
                "lng": res.point[1],
                "source": EventMapPoint.SOURCE_GEOCODED,
                "address_hash": digest,
                "status": EventMapPoint.STATUS_OK,
                "resolved_name": (res.resolved_name or "")[:255],
                "resolved_address": (res.resolved_address or "")[:500],
            },
        )
    elif res.outcome == geocoding.NOT_FOUND:
        EventMapPoint.objects.update_or_create(
            event_id=event_id,
            defaults={
                "lat": None,
                "lng": None,
                "source": EventMapPoint.SOURCE_GEOCODED,
                "address_hash": digest,
                "status": EventMapPoint.STATUS_NOT_FOUND,
                "resolved_name": "",
                "resolved_address": "",
            },
        )


def save_request_map_point(
    request_id: int, digest: str, res: StoreResolutionResult
) -> None:
    """Persist ``RequestMapPoint`` without ever modifying ``Request.coordinates``."""
    from events.models import RequestMapPoint

    if res.outcome == geocoding.OK and res.point is not None:
        RequestMapPoint.objects.update_or_create(
            request_id=request_id,
            defaults={
                "lat": res.point[0],
                "lng": res.point[1],
                "source": RequestMapPoint.SOURCE_GEOCODED,
                "address_hash": digest,
                "status": RequestMapPoint.STATUS_OK,
                "resolved_name": (res.resolved_name or "")[:255],
                "resolved_address": (res.resolved_address or "")[:500],
            },
        )
    elif res.outcome == geocoding.NOT_FOUND:
        RequestMapPoint.objects.update_or_create(
            request_id=request_id,
            defaults={
                "lat": None,
                "lng": None,
                "source": RequestMapPoint.SOURCE_GEOCODED,
                "address_hash": digest,
                "status": RequestMapPoint.STATUS_NOT_FOUND,
                "resolved_name": "",
                "resolved_address": "",
            },
        )


def resolve_event_store_location(
    event_or_id,
    *,
    ctx: StoreContext | None = None,
    known: dict[str, tuple[str, float | None, float | None, str, str]] | None = None,
    lookup_fn: Callable[[str], tuple[str, tuple[float, float] | None, str]] | None = None,
) -> StoreResolutionResult:
    """Resolve and persist ``EventMapPoint`` for an unplaced ``Event``."""
    from events.models import Event, EventMapPoint

    if isinstance(event_or_id, int):
        ev = (
            Event.objects.select_related(
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
                "request",
                "request__retailer",
            )
            .filter(pk=event_or_id)
            .first()
        )
        if ev is None:
            return StoreResolutionResult(outcome=geocoding.NOT_FOUND, point=None, detail="missing event")
    else:
        ev = event_or_id

    ev_loc = getattr(ev, "location", None)
    ev_ret_loc = getattr(getattr(ev, "retailer", None), "location", None)
    ev_state_obj = (
        getattr(ev, "state", None)
        or getattr(ev_loc, "state", None)
        or getattr(ev_ret_loc, "state", None)
    )
    ev_state_code = getattr(ev_state_obj, "code", None) or ""
    if own_point(ev) is not None and point_matches_expected_state(
        ev.coordinates[0],
        ev.coordinates[1],
        expected_state=ev_state_code,
        raw_address=getattr(ev, "address", None),
    ):
        return StoreResolutionResult(
            outcome=geocoding.OK,
            point=(float(ev.coordinates[0]), float(ev.coordinates[1])),
            detail="event has own coordinates",
        )

    if ctx is None:
        ctx = gather_event_store_context(ev)

    existing = EventMapPoint.objects.filter(event_id=ev.pk).first()
    if (
        existing is not None
        and existing.address_hash == ctx.digest
        and (
            existing.status != EventMapPoint.STATUS_OK
            or (
                geocoding.in_service_area(existing.lat, existing.lng)
                and point_matches_expected_state(
                    existing.lat,
                    existing.lng,
                    expected_state=ctx.state_code,
                    raw_address=ctx.raw_address,
                    resolved_address=existing.resolved_address,
                )
            )
        )
    ):
        pt = (float(existing.lat), float(existing.lng)) if existing.status == EventMapPoint.STATUS_OK else None
        return StoreResolutionResult(
            outcome=existing.status,
            point=pt,
            resolved_name=existing.resolved_name or "",
            resolved_address=existing.resolved_address or "",
            detail="already resolved",
            used_cache=True,
        )

    if not ctx.has_place_signal:
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND, point=None, detail="no physical store signal"
        )

    if known is None:
        known = load_known_store_answers([ctx.digest])

    res = resolve_store_context(ctx, known=known, lookup_fn=lookup_fn)
    save_event_map_point(int(ev.pk), ctx.digest, res)
    return res


def resolve_request_store_location(
    req_or_id,
    *,
    ctx: StoreContext | None = None,
    known: dict[str, tuple[str, float | None, float | None, str, str]] | None = None,
    lookup_fn: Callable[[str], tuple[str, tuple[float, float] | None, str]] | None = None,
) -> StoreResolutionResult:
    """Resolve and persist ``RequestMapPoint`` for an unplaced ``Request``."""
    from events.models import Request, RequestMapPoint

    if isinstance(req_or_id, int):
        req = (
            Request.objects.select_related(
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
            )
            .filter(pk=req_or_id, deleted_at__isnull=True)
            .first()
        )
        if req is None:
            return StoreResolutionResult(outcome=geocoding.NOT_FOUND, point=None, detail="missing request")
    else:
        req = req_or_id

    req_loc = getattr(req, "location", None)
    req_ret_loc = getattr(getattr(req, "retailer", None), "location", None)
    req_state_obj = (
        getattr(req, "state", None)
        or getattr(req_loc, "state", None)
        or getattr(req_ret_loc, "state", None)
    )
    req_state_code = getattr(req_state_obj, "code", None) or ""
    if trusted_account_map_point(req, state_code=req_state_code) is not None:
        return StoreResolutionResult(
            outcome=geocoding.OK,
            point=(float(req.coordinates[0]), float(req.coordinates[1])),
            detail="request has own coordinates",
        )

    if ctx is None:
        ctx = gather_request_store_context(req)

    existing = RequestMapPoint.objects.filter(request_id=req.pk).first()
    if (
        existing is not None
        and existing.address_hash == ctx.digest
        and (
            existing.status != RequestMapPoint.STATUS_OK
            or (
                geocoding.in_service_area(existing.lat, existing.lng)
                and point_matches_expected_state(
                    existing.lat,
                    existing.lng,
                    expected_state=ctx.state_code,
                    raw_address=ctx.raw_address,
                    resolved_address=existing.resolved_address,
                )
            )
        )
    ):
        pt = (float(existing.lat), float(existing.lng)) if existing.status == RequestMapPoint.STATUS_OK else None
        return StoreResolutionResult(
            outcome=existing.status,
            point=pt,
            resolved_name=existing.resolved_name or "",
            resolved_address=existing.resolved_address or "",
            detail="already resolved",
            used_cache=True,
        )

    if not ctx.has_place_signal:
        return StoreResolutionResult(
            outcome=geocoding.NOT_FOUND, point=None, detail="no physical store signal"
        )

    if known is None:
        known = load_known_store_answers([ctx.digest])

    res = resolve_store_context(ctx, known=known, lookup_fn=lookup_fn)
    save_request_map_point(int(req.pk), ctx.digest, res)
    return res


def resolve_after_recap(event_id: int) -> StoreResolutionResult:
    """The background step after a recap is saved: the event's store, then the
    store number of its recaps that have none (the address may be new)."""
    from recaps.store_numbers import fill_event_store_numbers

    result = resolve_event_store_location(event_id)
    fill_event_store_numbers(event_id)
    return result


def schedule_event_store_resolution(event_id: int | None) -> None:
    """Best-effort, non-blocking store resolution after a recap is saved/approved."""
    if not event_id:
        return
    eid = int(event_id)
    if block_if_suppressed("resolve event map point", eid):
        return

    def _run_bg() -> None:
        from utils.db import close_thread_connections, fresh_db_connection

        close_thread_connections()
        try:
            fresh_db_connection(resolve_after_recap)(eid)
        except Exception:  # noqa: BLE001 — non-blocking enrichment
            logger.debug(
                "recap_store_geocoder: async resolution skipped event_id=%s",
                eid,
                exc_info=True,
            )
        finally:
            close_thread_connections()

    def _kick() -> None:
        from utils.cloud_tasks import enqueue

        if enqueue("/api/tasks/resolve-event-map-point", {"event_id": eid}):
            return
        if "pytest" in sys.modules:
            try:
                resolve_after_recap(eid)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "recap_store_geocoder: inline pytest resolution skipped event_id=%s",
                    eid,
                    exc_info=True,
                )
            return
        threading.Thread(target=_run_bg, daemon=True).start()

    if connection.in_atomic_block:
        transaction.on_commit(_kick)
    else:
        _kick()
