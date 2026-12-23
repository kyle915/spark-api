"""Auto-surfaced Store Playbook Cheat Sheet for BA mobile check-in.

Mines prior approved recaps at the *exact same physical store* (within the same
tenant) to produce a compact, deterministic, zero-latency Store Playbook:

* ``priorVisits`` & ``lastVisitDate`` at that door
* ``topSkuSummary`` & ``topSkus`` (fastest-moving / highest-sampled SKUs there)
* ``avgConsumers``, ``avgUnitsSold``, ``conversionPct`` store benchmarks
* ``tips``: 1–4 concise, PII-scrubbed operational field tips (check-in desk,
  table setup spot, store contact, peak traffic / ice / restock notes)

No database migration and no LLM call on the check-in hot path. Strictly
tenant-scoped and physical-address/coordinate matched so multi-store retail
chains never bleed tips across different locations.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable, Literal, Sequence

from django.db.models import Exists, OuterRef, Q, Sum
from django.db.models.functions import Coalesce

from recaps.saved_text import client_signals
from recaps.shared_answers import is_private_label
from recaps.store_signals import normalize_store_signals

logger = logging.getLogger(__name__)

# Who reads a store's prep kit: an ambassador at check-in, or on the website
# Ignite staff or a login of the brand.
Viewer = Literal["ambassador", "staff", "client"]

_MAX_CANDIDATE_EVENTS = 200
_MAX_CUSTOM_RECAPS = 40
_MAX_LEGACY_RECAPS = 30
_MAX_TIP_CHARS = 135
_MAX_TIPS = 4

_TRAILING_COUNTRY_RE = re.compile(
    r",?\s*(?:usa|united\s+states(?:\s+of\s+america)?|u\.s\.a?\.?)\s*$",
    re.IGNORECASE,
)
_TRAILING_ZIP_RE = re.compile(r"\s+\d{5}(?:-\d{4})?\s*$")

_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_NUM_ONLY_RE = re.compile(r"^[\d.,$\s%#\-/:]+$")

_PLACEMENT_FIELD_RE = re.compile(
    r"\b(?:table\s*placement|setup\s*location|set\s*up\s*location|"
    r"where\s*did\s*you\s*set\s*up|location\s*in\s*store|"
    r"demo\s*(?:area|location|spot)|display\s*location|aisle)\b",
    re.IGNORECASE,
)
_CHECKIN_FIELD_RE = re.compile(
    r"\b(?:check[\s-]*in\s*(?:instructions?|notes?|process|location)?|"
    r"point\s*of\s*contact|parking|load[\s-]*in|store\s*logistics)\b",
    re.IGNORECASE,
)
_SKIP_FIELD_RE = re.compile(
    r"\b(?:photo|image|receipt|signature|sign[\s-]*off|email|phone|"
    r"ambassador\s*name|ba\s*name|your\s*name|full\s*name|"
    r"first\s*name|last\s*name|address|zip\s*code|mileage|hours|clock)\b",
    re.IGNORECASE,
)

_CHECKIN_STAFF_SIGNAL_RE = re.compile(
    r"\b(?:check[\s-]*in|sign[\s-]*in|customer\s*service|front\s*desk|"
    r"receiver|receiving|security|vendor\s*badge|badge|ask\s*for|"
    r"(?:store|grocery|beverage|department|assistant)\s*manager|"
    r"beer\s*buyer|wine\s*buyer|buyer|demo\s*coordinator|"
    r"parking|park\s+(?:in|at|near|by|on)|load[\s-]*in|"
    r"back\s*room|backroom|back\s*stock|backstock)\b",
    re.IGNORECASE,
)
_PLACEMENT_SIGNAL_RE = re.compile(
    r"\b(?:set\s*up|setup|table|cold\s*box|cooler|end\s*cap|endcap|"
    r"aisle\s*#?\w*|produce|checkout|register|entrance|lobby|deli|"
    r"bakery|beer\s*cave|freezer|fridge|refrigerat\w*|"
    r"near\s+the|next\s+to|by\s+the|front\s+of)\b",
    re.IGNORECASE,
)
_EXECUTION_SIGNAL_RE = re.compile(
    r"\b(?:moves?\s*fastest|best\s*sell\w*|sold\s*out|flew\s*off|"
    r"chilled|bring\s*ice|on\s*ice|cold\s*cans?|rush|peak|"
    r"foot\s*traffic|heavy\s*traffic|busiest|busy\s+(?:between|after|around|from)|"
    r"afternoon|lunch\s*rush|after\s*work|restock|pull\s*from)\b",
    re.IGNORECASE,
)

_BOILERPLATE_EXACT = frozenset(
    {
        "n/a",
        "na",
        "none",
        "no",
        "nope",
        "yes",
        "nothing",
        "nothing to report",
        "no issues",
        "no comments",
        "no comment",
        "none at this time",
        "good",
        "great",
        "great event",
        "good event",
        "great shift",
        "good shift",
        "great store",
        "everything went well",
        "everything went smoothly",
        "went smoothly",
        "went well",
        "all good",
        "tbd",
    }
)
_GENERIC_PRAISE_RE = re.compile(
    r"^(?:great|good|awesome|fun|nice|slow|steady)\s+"
    r"(?:event|shift|demo|day|store|crowd|turnout|people|shoppers?)\.?$",
    re.IGNORECASE,
)

_TOKEN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "they",
        "were",
        "have",
        "was",
        "are",
        "you",
        "your",
        "our",
        "out",
        "very",
        "here",
        "there",
        "store",
        "near",
        "next",
        "right",
        "set",
        "setup",
    }
)


def _street_signature(raw: str | None) -> str:
    """Fold a street address to a comparable physical-store signature."""
    from events.map_points import is_lookup_worthy, normalise_address

    text = (raw or "").strip()
    if not text or not is_lookup_worthy(text):
        return ""
    stripped = _TRAILING_COUNTRY_RE.sub("", text).strip().rstrip(",").strip()
    stripped = _TRAILING_ZIP_RE.sub("", stripped).strip().rstrip(",").strip()
    return normalise_address(stripped) or normalise_address(text)


def addresses_match_physical_store(addr_a: str | None, addr_b: str | None) -> bool:
    """Return True when two lookup-worthy addresses resolve to the same door."""
    sig_a = _street_signature(addr_a)
    sig_b = _street_signature(addr_b)
    if not sig_a or not sig_b:
        return False
    return sig_a == sig_b


def _coords_match(
    pt_a: tuple[float, float] | None, pt_b: tuple[float, float] | None
) -> bool:
    if pt_a is None or pt_b is None:
        return False
    return abs(pt_a[0] - pt_b[0]) <= 0.001 and abs(pt_a[1] - pt_b[1]) <= 0.001


def _event_address_of(event) -> str:
    req = getattr(event, "request", None)
    ret = getattr(event, "retailer", None)
    for candidate in (
        getattr(event, "address", None),
        getattr(req, "address", None) if req is not None else None,
        getattr(ret, "address", None) if ret is not None else None,
    ):
        cleaned = (candidate or "").strip()
        if cleaned:
            return cleaned
    return ""


def _scrub_pii(text: str, known_ba_names: Iterable[str] = ()) -> str:
    from spark_mcp.privacy import remove_contact_details

    cleaned = remove_contact_details(text or "", email="", phone="", number="")
    cleaned = _URL_RE.sub("", cleaned)
    for name in known_ba_names or ():
        nm = " ".join((name or "").split()).strip()
        if len(nm) < 3:
            continue
        cleaned = re.sub(
            rf"(?<!\w){re.escape(nm)}(?!\w)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n-•*·:;,")
    return cleaned


def _clip_tip(text: str, max_chars: int = _MAX_TIP_CHARS) -> str:
    s = " ".join((text or "").split()).strip()
    if len(s) <= max_chars:
        return s
    cut = s[: max_chars - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}…" if cut else s[: max_chars - 1] + "…"


def _token_set(text: str) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9]+", (text or "").lower())
        if (len(tok) >= 3 or tok.isdigit()) and tok not in _TOKEN_STOPWORDS
    }


def _too_similar(tokens: set[str], seen_sets: Sequence[set[str]]) -> bool:
    if not tokens:
        return True
    for other in seen_sets:
        if not other:
            continue
        inter = len(tokens & other)
        union = len(tokens | other)
        if union > 0 and (inter / union) > 0.58:
            return True
        smaller = min(len(tokens), len(other))
        if smaller >= 2 and (inter / smaller) >= 0.7:
            return True
    return False


def _format_tip_sentence(text: str) -> str:
    s = _clip_tip(text)
    if not s:
        return ""
    if s[0].islower():
        s = s[0].upper() + s[1:]
    return s


def _score_clause(clause: str) -> int:
    score = 0
    if _CHECKIN_STAFF_SIGNAL_RE.search(clause):
        score += 4
    if _PLACEMENT_SIGNAL_RE.search(clause):
        score += 4
    if _EXECUTION_SIGNAL_RE.search(clause):
        score += 3
    return score


def _split_clauses(text: str) -> list[str]:
    raw_lines = re.split(r"[\r\n]+", text or "")
    clauses: list[str] = []
    for line in raw_lines:
        clean_line = line.strip().lstrip("-•*·").strip()
        if not clean_line:
            continue
        parts = re.split(r"(?<=[.!?])\s+", clean_line)
        for part in parts:
            p = part.strip()
            if not p:
                continue
            if len(p) > 125 and ";" in p:
                for sub in p.split(";"):
                    sub_clean = sub.strip()
                    if sub_clean:
                        clauses.append(sub_clean)
            else:
                clauses.append(p)
    return clauses


def extract_playbook_tips(
    entries: Sequence[tuple[str, str, int]],
    *,
    known_ba_names: Iterable[str] = (),
    exclude_text: str = "",
    max_tips: int = _MAX_TIPS,
) -> list[str]:
    """Extract up to `max_tips` crisp, PII-scrubbed operational store tips.

    Each entry is ``(field_name, raw_value, recency_rank)`` where smaller
    ``recency_rank`` means newer recap.
    """
    from recaps.scoped_ai import _BA_NAME_FIELD_RE

    seen_token_sets: list[set[str]] = []
    if exclude_text and exclude_text.strip():
        for existing_clause in _split_clauses(exclude_text):
            tset = _token_set(existing_clause)
            if tset:
                seen_token_sets.append(tset)

    candidates: list[tuple[int, int, str]] = []
    ba_names = [n for n in known_ba_names if (n or "").strip()]

    for field_name, raw_value, recency_rank in entries:
        fname = (field_name or "").strip()
        val_raw = (raw_value or "").strip()
        if not val_raw or val_raw.startswith("data:image/"):
            continue
        if _NUM_ONLY_RE.match(val_raw):
            continue
        if fname and (
            _BA_NAME_FIELD_RE.search(fname)
            or _SKIP_FIELD_RE.search(fname)
            or is_private_label(fname)
        ):
            continue

        is_placement_field = bool(fname and _PLACEMENT_FIELD_RE.search(fname))
        is_checkin_field = bool(fname and _CHECKIN_FIELD_RE.search(fname))

        if is_placement_field or is_checkin_field:
            cleaned = _scrub_pii(val_raw, ba_names)
            lowered = cleaned.lower().rstrip(".")
            if (
                len(cleaned) >= 3
                and lowered not in _BOILERPLATE_EXACT
                and not _GENERIC_PRAISE_RE.match(cleaned)
                and not _NUM_ONLY_RE.match(cleaned)
            ):
                if (
                    is_placement_field
                    and len(cleaned) <= 95
                    and not re.search(r"\bset\s*up\b|\bsetup\b", cleaned, re.I)
                ):
                    tip_text = f"Set up: {cleaned}"
                else:
                    tip_text = cleaned
                candidates.append((6 + _score_clause(cleaned), recency_rank, tip_text))
                continue

        for clause in _split_clauses(val_raw):
            cleaned = _scrub_pii(clause, ba_names)
            if len(cleaned) < 10:
                continue
            lowered = cleaned.lower().rstrip(".")
            if lowered in _BOILERPLATE_EXACT or _GENERIC_PRAISE_RE.match(cleaned):
                continue
            if _NUM_ONLY_RE.match(cleaned):
                continue
            score = _score_clause(cleaned)
            if score >= 3:
                candidates.append((score, recency_rank, cleaned))

    candidates.sort(key=lambda item: (-item[0], item[1], len(item[2])))

    picked: list[str] = []
    for _score, _rank, text in candidates:
        formatted = _format_tip_sentence(text)
        if not formatted:
            continue
        tset = _token_set(formatted)
        if _too_similar(tset, seen_token_sets):
            continue
        seen_token_sets.append(tset)
        picked.append(formatted)
        if len(picked) >= max_tips:
            break

    return picked


def _candidate_prior_events_queryset(
    tenant_id: int, exclude_event_id: int | None = None
):
    from events.models import Event
    from recaps.models import CustomRecap, Recap

    has_approved_custom = CustomRecap.objects.filter(
        event_id=OuterRef("pk"),
        tenant_id=tenant_id,
        approved=True,
        archived_at__isnull=True,
    )
    has_approved_legacy = Recap.objects.filter(
        event_id=OuterRef("pk"),
        approved=True,
        archived_at__isnull=True,
    )
    qs = (
        Event.objects.filter(tenant_id=tenant_id)
        .filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
        .filter(Exists(has_approved_custom) | Exists(has_approved_legacy))
        .order_by("-date", "-id")
    )
    if exclude_event_id is not None:
        qs = qs.exclude(id=exclude_event_id)
    return qs.values_list(
        "id",
        "address",
        "coordinates",
        "request__address",
        "request__coordinates",
        "retailer__address",
    )


def _matching_prior_event_ids(event) -> list[int]:
    """Find prior Event IDs at the exact same physical store within the tenant."""
    from events.account_stores import _point
    from recaps.models import CustomRecap

    tenant_id = getattr(event, "tenant_id", None)
    event_id = getattr(event, "id", None)
    if not tenant_id:
        return []

    target_addr = _event_address_of(event)
    target_sig = _street_signature(target_addr)
    req = getattr(event, "request", None)
    target_pt = _point(
        getattr(event, "coordinates", None)
        or (getattr(req, "coordinates", None) if req is not None else None)
    )

    if not target_sig and target_pt is None:
        return []

    rows = list(
        _candidate_prior_events_queryset(
            int(tenant_id), int(event_id) if event_id is not None else None
        )[:_MAX_CANDIDATE_EVENTS]
    )
    if not rows:
        return []

    need_typed_ids = [
        int(eid)
        for eid, ev_addr, _c, req_addr, _rc, ret_addr in rows
        if not (ev_addr or "").strip()
        and not (req_addr or "").strip()
        and not (ret_addr or "").strip()
    ]
    typed_addr_by_event: dict[int, str] = {}
    if need_typed_ids:
        for ev_id, typed_addr in (
            CustomRecap.objects.filter(
                tenant_id=tenant_id,
                event_id__in=need_typed_ids,
                approved=True,
                archived_at__isnull=True,
            )
            .exclude(typed_store_address="")
            .values_list("event_id", "typed_store_address")
            .order_by("event_id", "-id")
        ):
            typed_addr_by_event.setdefault(int(ev_id), (typed_addr or "").strip())

    matched_ids: list[int] = []
    for eid, ev_addr, ev_coords, req_addr, req_coords, ret_addr in rows:
        cand_addr = (
            (ev_addr or "").strip()
            or (req_addr or "").strip()
            or (ret_addr or "").strip()
            or typed_addr_by_event.get(int(eid), "")
        )
        cand_pt = _point(ev_coords or req_coords)
        if (target_sig and addresses_match_physical_store(target_addr, cand_addr)) or (
            target_pt is not None and _coords_match(target_pt, cand_pt)
        ):
            matched_ids.append(int(eid))

    return matched_ids


def _top_skus_summary(top_skus: list[dict[str, Any]]) -> str:
    if not top_skus:
        return ""
    lead = top_skus[0]
    name = lead["name"]
    sold = lead.get("sold")
    samples = int(lead.get("samples") or 0)
    if sold is not None and sold > 0:
        if samples > 0:
            return f"{name} moves fastest ({sold} sold · {samples} sampled)"
        return f"{name} moves fastest ({sold} sold)"
    if samples > 0:
        return f"{name} leads sampling here ({samples} sampled)"
    return ""


def recaps_for_viewer(queryset, viewer: Viewer, distributor_ids: list[int] | None = None):
    """The approved recaps of ``queryset`` this reader gets. A brand's login gets
    those in the brand's program report, a distributor's only its own events."""
    if viewer != "client":
        return queryset.filter(approved=True, archived_at__isnull=True)
    from events.distributor_scope import recap_distributor_q
    from recaps.feedback_themes import _client_visible

    rows = _client_visible(queryset, "event__", "", None)
    return rows.filter(recap_distributor_q(distributor_ids)) if distributor_ids else rows


def build_store_playbook_for_event(
    event,
    *,
    logistics_notes: str = "",
    viewer: Viewer = "ambassador",
    distributor_ids: list[int] | None = None,
) -> dict[str, Any] | None:
    """Build a compact Store Playbook Cheat Sheet from prior recaps at this store."""
    if event is None or not getattr(event, "tenant_id", None):
        return None

    from recaps.models import (
        AccountFeedback,
        ConsumerEngagements,
        CustomFieldValue,
        CustomRecap,
        CustomRecapProductSample,
        ProductSamples,
        Recap,
    )
    from recaps.shared_names import RecapLines, SharedNames, held_product
    from recaps.tenant_overview import _sku_pulse_label
    from recaps.types import (
        _SOLD_SKU_LINE_RE,
        _consumers_sampled_from_fields,
        _parse_recap_int,
        _sold_units_from_fields,
    )

    matched_event_ids = _matching_prior_event_ids(event)
    if not matched_event_ids:
        return None

    tenant_id = int(event.tenant_id)
    custom_recaps = list(
        recaps_for_viewer(
            CustomRecap.objects.filter(
                tenant_id=tenant_id, event_id__in=matched_event_ids
            ),
            viewer,
            distributor_ids,
        )
        .select_related("event", "ambassador__user")
        .order_by("-event__date", "-id")[:_MAX_CUSTOM_RECAPS]
    )
    legacy_recaps = list(
        recaps_for_viewer(
            Recap.objects.filter(
                event__tenant_id=tenant_id, event_id__in=matched_event_ids
            ),
            viewer,
            distributor_ids,
        )
        .select_related("event", "ambassador__user")
        .order_by("-event__date", "-id")[:_MAX_LEGACY_RECAPS]
    )

    if not custom_recaps and not legacy_recaps:
        return None

    custom_ids = [int(r.id) for r in custom_recaps]
    legacy_ids = [int(r.id) for r in legacy_recaps]

    visit_event_ids = {int(r.event_id) for r in custom_recaps} | {
        int(r.event_id) for r in legacy_recaps
    }
    prior_visits = len(visit_event_ids)

    visit_dates = []
    for r in custom_recaps:
        d = getattr(getattr(r, "event", None), "date", None)
        if d is not None:
            visit_dates.append(d.date() if hasattr(d, "date") else d)
    for r in legacy_recaps:
        d = getattr(getattr(r, "event", None), "date", None)
        if d is not None:
            visit_dates.append(d.date() if hasattr(d, "date") else d)
    last_visit_date = max(visit_dates).isoformat() if visit_dates else ""

    # Known BA names on these prior recaps so PII scrubbing strips them.
    known_ba_names: list[str] = []
    for r in (*custom_recaps, *legacy_recaps):
        amb = getattr(r, "ambassador", None)
        user = getattr(amb, "user", None) if amb is not None else None
        if user is not None:
            first = (getattr(user, "first_name", "") or "").strip()
            last = (getattr(user, "last_name", "") or "").strip()
            full = " ".join(p for p in (first, last) if p)
            if full:
                known_ba_names.append(full)
            if first and last:
                known_ba_names.append(f"{first} {last[0]}.")
        ext = (getattr(r, "external_ba_name", "") or "").strip()
        if ext:
            known_ba_names.append(ext)

    # Batch-load CustomFieldValue rows once for metrics, SKU sold lines, & tips.
    cfv_by_recap: dict[int, list[tuple[str, str, str]]] = {}
    if custom_ids:
        for rid, fname, ftype, val in (
            CustomFieldValue.objects.filter(custom_recap_id__in=custom_ids)
            .select_related("custom_field", "custom_field__custom_field_type")
            .values_list(
                "custom_recap_id",
                "custom_field__name",
                "custom_field__custom_field_type__name",
                "value",
            )
            .order_by("id")
        ):
            cfv_by_recap.setdefault(int(rid), []).append(
                (
                    (fname or "").strip(),
                    (ftype or "").strip().lower(),
                    (val or "").strip(),
                )
            )

    # 1) Top / fastest-moving SKUs at this store.
    products: dict[int, dict[str, Any]] = {}
    for qs in (
        CustomRecapProductSample.objects.filter(custom_recap_id__in=custom_ids)
        if custom_ids
        else None,
        ProductSamples.objects.filter(recap_id__in=legacy_ids) if legacy_ids else None,
    ):
        if qs is None:
            continue
        grouped = qs.values(
            "product_id", "product__name", "product__product_type__name"
        ).annotate(total=Coalesce(Sum("quantity"), 0))
        for row in grouped:
            qty = int(row["total"] or 0)
            label = _sku_pulse_label(
                row["product__name"], row["product__product_type__name"]
            )
            if qty <= 0 or not label:
                continue
            held = products.setdefault(
                int(row["product_id"]),
                {
                    "name": label,
                    "raw_name": (row["product__name"] or "").strip(),
                    "samples": 0,
                    "sold": None,
                },
            )
            held["samples"] += qty

    by_raw_name = {
        p["raw_name"].casefold(): p for p in products.values() if p["raw_name"]
    }
    if by_raw_name:
        recap_lines = RecapLines(SharedNames.for_tenant(tenant_id), custom_ids)
        for recap_id, rows in cfv_by_recap.items():
            for fname, _ftype, val in rows:
                if not fname or not _SOLD_SKU_LINE_RE.search(fname):
                    continue
                label = _SOLD_SKU_LINE_RE.split(fname, maxsplit=1)[-1]
                meant = recap_lines.products(label, f"C{recap_id}")
                if meant is None:
                    prod = by_raw_name.get(" ".join(label.split()).casefold())
                    if prod is None:
                        prod = held_product(products, recap_lines.names.labelled(label))
                else:
                    prod = held_product(products, meant)
                parsed = _parse_recap_int(val)
                if prod is None or parsed is None:
                    continue
                prod["sold"] = (prod["sold"] or 0) + max(0, parsed)

    has_any_sku_sold = any((p["sold"] or 0) > 0 for p in products.values())
    ranked_products = sorted(
        products.values(),
        key=lambda p: (
            -(p["sold"] or 0) if has_any_sku_sold else 0,
            -int(p["samples"] or 0),
            p["name"].casefold(),
        ),
    )
    top_skus = [
        {
            "name": p["name"],
            "samples": int(p["samples"]),
            "sold": p["sold"],
        }
        for p in ranked_products[:3]
    ]
    top_sku_summary = _top_skus_summary(top_skus)

    # 2) Store benchmarks (average consumers sampled, units sold, conversion %).
    sampled_counts: list[int] = []
    sold_counts: list[int] = []
    conv_sampled = 0
    conv_sold = 0

    for r in custom_recaps:
        pairs = [(fname, val) for fname, _ftype, val in cfv_by_recap.get(int(r.id), ())]
        consumers = _consumers_sampled_from_fields(pairs)
        if consumers is None and getattr(r, "total_engagements", None):
            consumers = int(r.total_engagements)
        sold = _sold_units_from_fields(pairs)
        if consumers is not None and consumers > 0:
            sampled_counts.append(consumers)
        if sold is not None and sold >= 0:
            sold_counts.append(sold)
        if consumers is not None and consumers > 0 and sold is not None and sold >= 0:
            conv_sampled += consumers
            conv_sold += sold

    legacy_eng_by_id: dict[int, int] = {}
    if legacy_ids:
        for rid, total_c in (
            ConsumerEngagements.objects.filter(recap_id__in=legacy_ids)
            .values_list("recap_id", "total_consumer")
            .order_by("id")
        ):
            if total_c is not None and total_c > 0:
                legacy_eng_by_id.setdefault(int(rid), int(total_c))

    for r in legacy_recaps:
        consumers = legacy_eng_by_id.get(int(r.id))
        if consumers is None and getattr(r, "total_engagements", None):
            consumers = int(r.total_engagements)
        sold = getattr(r, "products_sold", None)
        if sold is None:
            sold = getattr(r, "total_cans_sold", None)
        if consumers is not None and consumers > 0:
            sampled_counts.append(consumers)
        if sold is not None and sold >= 0:
            sold_counts.append(int(sold))
        if consumers is not None and consumers > 0 and sold is not None and sold >= 0:
            conv_sampled += consumers
            conv_sold += int(sold)

    avg_consumers = (
        round(sum(sampled_counts) / len(sampled_counts)) if sampled_counts else None
    )
    avg_units_sold = (
        round(sum(sold_counts) / len(sold_counts)) if sold_counts else None
    )
    conversion_pct = (
        round((conv_sold / conv_sampled) * 100, 1) if conv_sampled > 0 else None
    )

    # 3) Operational Playbook Tips extracted from recent recaps at this store.
    tip_entries: list[tuple[str, str, int]] = []
    for idx, r in enumerate(custom_recaps[:15]):
        for fname, ftype, val in cfv_by_recap.get(int(r.id), ()):
            if any(skip in ftype for skip in ("photo", "image", "file", "signature")):
                continue
            tip_entries.append((fname, val, idx))
        saved = getattr(r, "store_signals", None)
        if idx < 3 and isinstance(saved, dict):
            # Ambassadors are held to the same answers as a brand.
            sig = (
                normalize_store_signals(saved)
                if viewer == "staff"
                else client_signals(
                    saved,
                    [
                        (fname, val)
                        for fname, _ftype, val in cfv_by_recap.get(int(r.id), ())
                        if val
                        and not val.startswith("data:image/")
                        and not is_private_label(fname)
                    ],
                )
            )
            for label, key in (
                ("store contact", "manager_contact"),
                ("store notes", "reorder_opportunity"),
            ):
                if sig[key]["flagged"] and sig[key]["detail"]:
                    tip_entries.append((label, sig[key]["detail"], idx))

    if legacy_ids:
        fb_by_recap: dict[int, list[tuple[str, str]]] = {}
        for rid, do_diff, feedback in AccountFeedback.objects.filter(
            recap_id__in=legacy_ids[:10]
        ).values_list("recap_id", "do_differently_feedback", "feedback"):
            bucket = fb_by_recap.setdefault(int(rid), [])
            if do_diff:
                bucket.append(("do differently", do_diff))
            if feedback:
                bucket.append(("store notes", feedback))
        offset = len(custom_recaps[:15])
        for idx, r in enumerate(legacy_recaps[:10]):
            rank = offset + idx
            for fname, text in fb_by_recap.get(int(r.id), ()):
                tip_entries.append((fname, text, rank))
            traffic = (getattr(r, "traffic_description", None) or "").strip()
            if len(traffic) >= 10:
                tip_entries.append(("traffic", traffic, rank))

    tips = extract_playbook_tips(
        tip_entries,
        known_ba_names=known_ba_names,
        exclude_text=logistics_notes,
        max_tips=_MAX_TIPS,
    )

    return {
        "priorVisits": prior_visits,
        "lastVisitDate": last_visit_date,
        "avgConsumers": avg_consumers,
        "avgUnitsSold": avg_units_sold,
        "conversionPct": conversion_pct,
        "topSkuSummary": top_sku_summary,
        "topSkus": top_skus,
        "tips": tips,
    }
