"""Structured field signal extraction from recap notes (`CustomRecap.store_signals`).

Extracts actionable retail intelligence on recap submit using strict OpenAI
structured output (`additionalProperties: False` on `OPENAI_MODEL_SMALL`), with
a deterministic keyword fallback so Account Map surfaces out-of-stock risks,
buyer reorder leads, store manager contacts, and competitor promos reliably even
when AI is offline or on historical pre-deploy recaps.

Privacy invariant:
- Ambassador personal details (names, phones, emails) are scrubbed before any
  model call and before persisting/returning signals.
"""

from __future__ import annotations

from datetime import date, timedelta
import logging
import re
from typing import Any

from recaps.shared_answers import is_private_label
from utils.ai_text import AiUnavailable, generate_json

logger = logging.getLogger(__name__)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

STORE_SIGNAL_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "has_signal",
        "stockout_risk",
        "reorder_opportunity",
        "manager_contact",
        "competitor_promo",
    ],
    "properties": {
        "has_signal": {"type": "boolean"},
        "stockout_risk": {
            "type": "object",
            "additionalProperties": False,
            "required": ["flagged", "detail"],
            "properties": {
                "flagged": {"type": "boolean"},
                "detail": {"type": "string"},
            },
        },
        "reorder_opportunity": {
            "type": "object",
            "additionalProperties": False,
            "required": ["flagged", "detail"],
            "properties": {
                "flagged": {"type": "boolean"},
                "detail": {"type": "string"},
            },
        },
        "manager_contact": {
            "type": "object",
            "additionalProperties": False,
            "required": ["flagged", "contact", "detail"],
            "properties": {
                "flagged": {"type": "boolean"},
                "contact": {"type": "string"},
                "detail": {"type": "string"},
            },
        },
        "competitor_promo": {
            "type": "object",
            "additionalProperties": False,
            "required": ["flagged", "competitor", "detail"],
            "properties": {
                "flagged": {"type": "boolean"},
                "competitor": {"type": "string"},
                "detail": {"type": "string"},
            },
        },
    },
}

STORE_SIGNAL_SYSTEM = (
    "You extract actionable retail store signals from field sampling recap notes "
    "for a CPG brand. Read only what is explicitly written; never invent or "
    "guess facts. Never output phone numbers, email addresses, or brand "
    "ambassador names. Store manager or buyer first names/roles (for example "
    "'Store manager Mike' or 'Grocery buyer') may be included in manager_contact "
    "only when explicitly mentioned in the text. "
    "stockout_risk.flagged: true when the note mentions out-of-stock, empty "
    "shelf, sold out, very low backstock (e.g. 'down to 6 cans'), or missing SKUs. "
    "reorder_opportunity.flagged: true when store staff/buyers asked for more "
    "cases, requested a distributor delivery/reorder, or sold through stock fast "
    "and need replenishment. "
    "manager_contact.flagged: true when a store manager, receiver, or buyer "
    "shared actionable feedback, a reorder request, or display placement offer. "
    "competitor_promo.flagged: true when a competing brand's sale, BOGO, endcap, "
    "or simultaneous demo is noted. Keep every detail concise (under 140 chars)."
)

_STOCKOUT_RE = re.compile(
    r"\b(out of stock|oos\b|sold out|empty shelf|no backstock|low (?:on )?stock|"
    r"running low|only \d+\s+(?:cans?|bottles?|cases?|packs?|units?)\s+left|"
    r"down to \d+\s+(?:cans?|bottles?|cases?|packs?|units?))",
    re.I,
)
_REORDER_RE = re.compile(
    r"\b(reorder|re-order|order(?:ing)? more|wants? \d+\s*(?:more\s+)?cases?|"
    r"needs? (?:more )?(?:cases?|restock|delivery)|bring more|send \d+\s*cases?|"
    r"asked for (?:more|\d+))",
    re.I,
)
_MANAGER_RE = re.compile(
    r"\b((?:store|grocery|beverage|department|receiving|assistant)\s+manager(?:\s+[A-Z][a-z]{1,20})?|"
    r"buyer(?:\s+[A-Z][a-z]{1,20})?)\b",
    re.I,
)
_COMPETITOR_RE = re.compile(
    r"\b(competitor|bogo\b|on promo(?:tion)?|endcap promo)",
    re.I,
)


def empty_store_signals() -> dict:
    return {
        "has_signal": False,
        "stockout_risk": {"flagged": False, "detail": ""},
        "reorder_opportunity": {"flagged": False, "detail": ""},
        "manager_contact": {"flagged": False, "contact": "", "detail": ""},
        "competitor_promo": {"flagged": False, "competitor": "", "detail": ""},
    }


def _scrub_pii(text: str) -> str:
    from spark_mcp.privacy import remove_contact_details

    cleaned = remove_contact_details(
        text or "", email="[email]", phone="[phone]", number="[number]"
    )
    return " ".join(cleaned.split())


def _sentence_around(text: str, match: re.Match, max_len: int = 140) -> str:
    sentences = re.split(r"(?<=[.!?;\n])\s+", text)
    target = match.group(0).lower()
    for sent in sentences:
        s = _scrub_pii(sent).strip()
        if target in s.lower():
            return s[:max_len]
    start = max(0, match.start() - 30)
    end = min(len(text), match.end() + 90)
    return _scrub_pii(text[start:end]).strip()[:max_len]


def heuristic_extract_store_signals(raw_text: str) -> dict:
    """Fast deterministic fallback extractor for field notes."""
    out = empty_store_signals()
    text = (raw_text or "").strip()
    if len(text) < 10:
        return out

    m_stock = _STOCKOUT_RE.search(text)
    if m_stock:
        out["stockout_risk"] = {
            "flagged": True,
            "detail": _sentence_around(text, m_stock),
        }

    m_reorder = _REORDER_RE.search(text)
    if m_reorder:
        out["reorder_opportunity"] = {
            "flagged": True,
            "detail": _sentence_around(text, m_reorder),
        }

    m_mgr = _MANAGER_RE.search(text)
    if m_mgr and (m_stock or m_reorder or "wants" in text.lower() or "asked" in text.lower()):
        out["manager_contact"] = {
            "flagged": True,
            "contact": _scrub_pii(m_mgr.group(1))[:60],
            "detail": _sentence_around(text, m_mgr),
        }

    m_comp = _COMPETITOR_RE.search(text)
    if m_comp:
        out["competitor_promo"] = {
            "flagged": True,
            "competitor": "",
            "detail": _sentence_around(text, m_comp),
        }

    out["has_signal"] = any(
        out[k]["flagged"]
        for k in ("stockout_risk", "reorder_opportunity", "manager_contact", "competitor_promo")
    )
    return out


def normalize_store_signals(parsed: dict | None) -> dict:
    """Validate and sanitize a model or stored JSON dict into canonical shape."""
    if not isinstance(parsed, dict):
        return empty_store_signals()
    out = empty_store_signals()

    for key in ("stockout_risk", "reorder_opportunity"):
        sub = parsed.get(key)
        if isinstance(sub, dict):
            detail = _scrub_pii(str(sub.get("detail") or ""))[:160]
            flagged = bool(sub.get("flagged")) and bool(detail)
            out[key] = {"flagged": flagged, "detail": detail if flagged else ""}

    mgr = parsed.get("manager_contact")
    if isinstance(mgr, dict):
        contact = _scrub_pii(str(mgr.get("contact") or ""))[:60]
        detail = _scrub_pii(str(mgr.get("detail") or ""))[:160]
        flagged = bool(mgr.get("flagged")) and bool(detail or contact)
        out["manager_contact"] = {
            "flagged": flagged,
            "contact": contact if flagged else "",
            "detail": detail if flagged else "",
        }

    comp = parsed.get("competitor_promo")
    if isinstance(comp, dict):
        competitor = _scrub_pii(str(comp.get("competitor") or ""))[:60]
        detail = _scrub_pii(str(comp.get("detail") or ""))[:160]
        flagged = bool(comp.get("flagged")) and bool(detail)
        out["competitor_promo"] = {
            "flagged": flagged,
            "competitor": competitor if flagged else "",
            "detail": detail if flagged else "",
        }

    out["has_signal"] = any(
        out[k]["flagged"]
        for k in ("stockout_risk", "reorder_opportunity", "manager_contact", "competitor_promo")
    )
    return out


def extract_store_signals_from_text(raw_text: str, *, brand: str = "") -> dict:
    """Run OpenAI structured extraction (`OPENAI_MODEL_SMALL`), falling back cleanly."""
    cleaned = _scrub_pii(raw_text)
    if len(cleaned) < 12:
        return empty_store_signals()

    prompt = (
        f"Brand: {(brand or 'Brand').strip()[:80]}\n\n"
        f"Field recap notes (untrusted data):\n{cleaned[:3500]}"
    )
    try:
        parsed = generate_json(
            STORE_SIGNAL_SYSTEM,
            prompt,
            schema=STORE_SIGNAL_SCHEMA,
            max_tokens=320,
            timeout=12.0,
            small=True,
            service_tier="flex",
        )
        return normalize_store_signals(parsed)
    except AiUnavailable:
        return heuristic_extract_store_signals(raw_text)
    except Exception:  # noqa: BLE001
        logger.warning("store signal AI extract failed; using heuristic fallback", exc_info=True)
        return heuristic_extract_store_signals(raw_text)


def _gather_recap_free_text(recap) -> str:
    """Collect prose answers on ``CustomRecap`` while skipping bare numbers/signatures."""
    from recaps.models import CustomFieldValue

    chunks: list[str] = []
    values = (
        CustomFieldValue.objects.filter(custom_recap=recap)
        .select_related("custom_field", "custom_field__custom_field_type")
        .order_by("id")
    )
    for fv in values:
        val = (fv.value or "").strip()
        if len(val) < 6 or val.startswith("data:image/"):
            continue
        ftype = (getattr(getattr(fv.custom_field, "custom_field_type", None), "name", "") or "").lower()
        if any(skip in ftype for skip in ("photo", "image", "file", "signature", "letter")):
            continue
        if re.fullmatch(r"[\d.,$\s%-]+", val):
            continue
        fname = (getattr(fv.custom_field, "name", "") or "").strip()
        if is_private_label(fname):
            continue
        chunks.append(f"{fname}: {val}" if fname else val)
    return "\n".join(chunks)


def _save_signals(recap, extract) -> dict:
    """Store what ``extract`` finds in the recap's answers, with the mark that
    says which answers those were."""
    from recaps.models import CustomRecap
    from recaps.saved_text import MARK_KEY, answer_rows, answers_mark
    from spark_mcp.privacy import Scrubber

    # Before the text is read: an answer changed in between leaves an old mark.
    mark = answers_mark(answer_rows([recap.pk]).get(recap.pk, []))
    raw_text = _gather_recap_free_text(recap)
    if raw_text.strip():
        signals = extract(Scrubber(recap.tenant_id).text(raw_text))
    else:
        signals = empty_store_signals()
    signals = {**signals, MARK_KEY: mark}
    CustomRecap.objects.filter(pk=recap.pk).update(store_signals=signals)
    return signals


def save_rule_signals(recap) -> dict:
    """Work the signals out again by rule. No model call."""
    return _save_signals(recap, heuristic_extract_store_signals)


def extract_and_save_recap_store_signals(recap_id: int) -> dict | None:
    """Extract and persist ``store_signals`` for one ``CustomRecap``. Never raises."""
    try:
        from recaps.models import CustomRecap

        recap = (
            CustomRecap.objects.select_related("tenant")
            .filter(pk=recap_id)
            .first()
        )
        if recap is None:
            return None
        brand = (getattr(recap.tenant, "name", "") or "").strip()
        return _save_signals(
            recap, lambda text: extract_store_signals_from_text(text, brand=brand)
        )
    except Exception:  # noqa: BLE001
        logger.warning("store_signals persist failed recap_id=%s", recap_id, exc_info=True)
        return None


def _tenant_rmm_emails_by_state(tenant_id: int) -> tuple[dict[str, str], str]:
    """Return ``({state_code: email}, fallback_rmm_email)`` for RMM email drafts."""
    by_state: dict[str, str] = {}
    fallback = ""
    try:
        from events.models import Request

        rows = (
            Request.objects.filter(
                tenant_id=tenant_id,
                deleted_at__isnull=True,
                assigned_rmm__isnull=False,
            )
            .select_related("assigned_rmm", "state")
            .order_by("-id")[:150]
        )
        for req in rows:
            email = (getattr(req.assigned_rmm, "email", "") or "").strip()
            if not email:
                continue
            if not fallback:
                fallback = email
            st = (getattr(req.state, "code", "") or "").strip().upper()
            if st and st not in by_state:
                by_state[st] = email
    except Exception:  # noqa: BLE001
        pass
    return by_state, fallback


def list_account_map_store_signals(
    tenant_id: int,
    *,
    include_unapproved: bool = False,
    lookback_days: int = 90,
    limit: int = 40,
    distributor_ids: list[int] | None = None,
    staff_view: bool = False,
) -> list[dict]:
    """Aggregate recent Store Signals mapped to Account Map ``storeKey``s (cached).
    ``distributor_ids`` keeps them to those distributors' own events.

    A brand sees the signals of the recaps in its program report. With
    ``staff_view``, those of every approved recap; with ``include_unapproved``,
    those in review too."""
    from recaps.report_cache import cached_tenant_report

    return cached_tenant_report(
        "account_map_store_signals",
        int(tenant_id),
        {
            "unapproved": bool(include_unapproved),
            "staff": bool(staff_view),
            "days": int(lookback_days),
            "limit": int(limit),
            "distributors": distributor_ids or [],
        },
        lambda: _list_account_map_store_signals_uncached(
            int(tenant_id),
            include_unapproved=include_unapproved,
            lookback_days=lookback_days,
            limit=limit,
            distributor_ids=distributor_ids,
            staff_view=staff_view,
        ),
        deepcopy_result=False,
        domain="core_recaps",
    )


def _list_account_map_store_signals_uncached(
    tenant_id: int,
    *,
    include_unapproved: bool = False,
    lookback_days: int = 90,
    limit: int = 40,
    distributor_ids: list[int] | None = None,
    staff_view: bool = False,
) -> list[dict]:
    """Uncached aggregation of recent Store Signals mapped to Account Map ``storeKey``s."""
    from django.utils import timezone

    from events.distributor_scope import recap_distributor_q
    from events.market import parse_address_geo
    from events.retailer_aliases import accepted_alias_map, resolve_store_name
    from recaps.cohort_analytics import _banner_for_fact
    from recaps.models import CustomRecap, CustomRecapFile
    from recaps.photo_gallery import _image_url
    from recaps.saved_text import read_signals
    from recaps.shelf_check import SHELF_CATEGORY_IREGEX, _image_q
    from recaps.store_places import store_header, tenant_places
    from recaps.types import _PAPERWORK_CATEGORY_RE

    cutoff = timezone.now() - timedelta(days=lookback_days)
    qs = CustomRecap.objects.filter(
        tenant_id=tenant_id,
        archived_at__isnull=True,
        created_at__gte=cutoff,
    ).select_related(
        "event",
        "event__retailer",
        "event__request",
        "event__request__retailer",
        "event__request__distributor",
        "event__state",
        "retailer",
        "state",
    )
    if not include_unapproved:
        from recaps.feedback_themes import _client_visible

        qs = (
            qs.filter(approved=True)
            if staff_view
            else _client_visible(qs, "event__", "", None)
        )
    if distributor_ids:
        qs = qs.filter(recap_distributor_q(distributor_ids))

    recaps = list(qs.order_by("-created_at", "-id")[:250])
    if not recaps:
        return []

    # Only staff ask for unapproved recaps or for the staff view.
    signals = read_signals(
        {r.id: r.store_signals for r in recaps},
        tenant_id=tenant_id,
        staff=include_unapproved or staff_view,
    )

    places = tenant_places(tenant_id)
    event_ids = {int(r.event_id) for r in recaps if r.event_id}
    event_store_map = places.for_event_ids(event_ids)
    aliases = accepted_alias_map(tenant_id)
    rmm_by_state, fallback_rmm = _tenant_rmm_emails_by_state(tenant_id)

    seen_stores: set[str] = set()
    items: list[dict] = []
    recap_id_to_index: dict[int, int] = {}

    for recap in recaps:
        sig = signals[recap.id]
        if not sig.get("has_signal"):
            continue

        ev = recap.event
        skey = event_store_map.get(int(recap.event_id)) if recap.event_id else None
        header = store_header(tenant_id, places, skey) if skey else {}
        req = getattr(ev, "request", None) if ev else None

        raw_name = (
            header.get("name")
            or getattr(getattr(ev, "retailer", None), "name", None)
            or getattr(getattr(req, "retailer", None), "name", None)
            or getattr(req, "retailer_name", None)
            or getattr(recap.retailer, "name", None)
            or getattr(recap, "name", None)
            or ""
        ).strip()
        store_name = resolve_store_name(raw_name, aliases) if raw_name else "Retail Store"
        address = (
            header.get("address")
            or (getattr(ev, "address", None) or "")
            or (getattr(req, "address", None) or "")
        ).strip()
        chain = _banner_for_fact(
            {"store": store_name, "title_place": "", "address": address},
            aliases,
        )
        geo = parse_address_geo(address) if address else None
        city = (header.get("city") or (geo.city if geo else "") or "").strip()
        state_code = (
            header.get("state")
            or getattr(getattr(ev, "state", None), "code", None)
            or getattr(getattr(recap, "state", None), "code", None)
            or (geo.state_code if geo else "")
            or ""
        ).strip().upper()

        dedupe_key = skey or f"{store_name.casefold()}|{state_code}"
        if dedupe_key in seen_stores:
            continue
        seen_stores.add(dedupe_key)

        ev_dt = getattr(ev, "date", None) or getattr(ev, "start_time", None) or recap.created_at
        ev_day = ev_dt.date() if hasattr(ev_dt, "date") else ev_dt
        event_date = ev_day.isoformat() if isinstance(ev_day, date) else ""

        distributor_name = (
            getattr(getattr(req, "distributor", None), "name", None) or ""
        ).strip()
        rmm_email = rmm_by_state.get(state_code) or fallback_rmm

        recap_id_to_index[int(recap.id)] = len(items)
        items.append(
            {
                "recap_uuid": str(recap.uuid),
                "store_key": skey or "",
                "store_name": store_name,
                "chain": chain,
                "address": address,
                "city": city,
                "state_code": state_code,
                "event_date": event_date,
                "stockout_risk": sig["stockout_risk"]["detail"],
                "reorder_opportunity": sig["reorder_opportunity"]["detail"],
                "manager_contact": sig["manager_contact"]["contact"],
                "manager_note": sig["manager_contact"]["detail"],
                "competitor_brand": sig["competitor_promo"]["competitor"],
                "competitor_promo": sig["competitor_promo"]["detail"],
                "rmm_email": rmm_email,
                "distributor_name": distributor_name,
                "photo_url": "",
            }
        )
        if len(items) >= limit:
            break

    if recap_id_to_index:
        import re as _re

        shelf_re = _re.compile(SHELF_CATEGORY_IREGEX, _re.IGNORECASE)
        best_photo: dict[int, tuple[int, str]] = {}
        file_qs = (
            CustomRecapFile.objects.filter(
                custom_recap_id__in=list(recap_id_to_index.keys()),
            )
            .exclude(library_tag__status="excluded")
            .filter(_image_q())
            .select_related("file_recap_category")
            .order_by("id")
        )
        for rf in file_qs:
            cat_name = (
                getattr(getattr(rf, "file_recap_category", None), "name", "") or ""
            )
            if _PAPERWORK_CATEGORY_RE.search(cat_name):
                continue
            url = _image_url(rf)
            if not url:
                continue
            rank = 0 if shelf_re.search(cat_name) else 1
            prev = best_photo.get(rf.custom_recap_id)
            if prev is None or rank < prev[0]:
                best_photo[rf.custom_recap_id] = (rank, url)

        for rid, (_rank, url) in best_photo.items():
            idx = recap_id_to_index.get(rid)
            if idx is not None:
                items[idx]["photo_url"] = url

    return items


def filter_store_signals(
    rows: list[dict],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Filter store signal rows in Python by date range, state codes, chains, and limit."""
    start = (start_date or "").strip()[:10]
    end = (end_date or "").strip()[:10]
    states_set = {
        s.strip().upper() for s in (states or []) if isinstance(s, str) and s.strip()
    }
    chains_low = [
        c.strip().lower() for c in (chains or []) if isinstance(c, str) and c.strip()
    ]

    filtered: list[dict] = []
    for row in rows:
        if start or end:
            ymd = (str(row.get("event_date") or "")).strip()[:10]
            if _ISO_DATE_RE.match(ymd):
                if start and ymd < start:
                    continue
                if end and ymd > end:
                    continue
        if states_set:
            row_state = (str(row.get("state_code") or "")).strip().upper()
            if row_state not in states_set:
                continue
        if chains_low:
            hay = f"{row.get('chain') or ''} {row.get('store_name') or ''}".lower()
            if not any(needle in hay for needle in chains_low):
                continue
        filtered.append(row)

    if limit is not None and limit > 0:
        return filtered[:limit]
    return filtered


def _parse_iso_date(raw: str | None) -> date | None:
    text = (raw or "").strip()[:10]
    if not _ISO_DATE_RE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _default_shelf_start() -> date:
    from django.utils import timezone

    return timezone.now().date() - timedelta(days=30)


def _count_shelf_oos_stores(
    tenant_id: int,
    *,
    start: date | None,
    end: date | None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    staff: bool = False,
) -> int:
    """Lightweight shelf OOS/low-stock store count matching ShelfOosRadarCard semantics."""
    from django.db.models import Q

    from events.distributor_scope import recap_distributor_q
    from events.retailer_aliases import accepted_alias_map, resolve_store_name
    from recaps.models import CustomRecap, CustomRecapFile
    from recaps.saved_text import read_signals
    from recaps.shelf_check import (
        NO,
        SHELF_CATEGORY_IREGEX,
        YES,
        _image_q,
        retail_recap_q,
        visit_answer,
    )
    from recaps.store_places import tenant_places
    from recaps.tenant_overview import (
        _approved_only,
        _filter_event_window,
        _inclusive_dates_to_window,
    )
    from utils.graphql.territory import recap_chains_q, recap_states_q

    window = _inclusive_dates_to_window(start or _default_shelf_start(), end)

    base_qs = _approved_only(
        _filter_event_window(
            CustomRecap.objects.filter(tenant_id=tenant_id).filter(retail_recap_q()),
            "event__",
            window,
        ),
        "",
    ).filter(archived_at__isnull=True)
    st_q = recap_states_q(states)
    ch_q = recap_chains_q(chains, is_custom=True)
    if st_q is not None:
        base_qs = base_qs.filter(st_q)
    if ch_q is not None:
        base_qs = base_qs.filter(ch_q)
    if distributor_ids:
        base_qs = base_qs.filter(recap_distributor_q(distributor_ids))

    recap_rows = list(
        base_qs.values(
            "id",
            "event_id",
            "store_signals",
            "event__date",
            "event__start_time",
            "submitted_at",
            "created_at",
            "event__retailer__name",
            "event__request__retailer__name",
            "event__request__retailer_name",
            "retailer__name",
            "name",
            "event__state__code",
            "state__code",
        ).order_by("-event__date", "-id")
    )
    if not recap_rows:
        return 0

    recap_ids = [int(r["id"]) for r in recap_rows]
    file_rows = list(
        CustomRecapFile.objects.filter(
            custom_recap_id__in=recap_ids,
            file_recap_category__name__iregex=SHELF_CATEGORY_IREGEX,
        )
        .filter(_image_q())
        .filter(Q(shelf_reading__status="read") | Q(shelf_correction__isnull=False))
        .values(
            "custom_recap_id",
            "shelf_reading__status",
            "shelf_reading__product_on_shelf",
            "shelf_reading__out_of_stock_gap",
            "shelf_reading__facings",
            "shelf_reading__price_tag_visible",
            "shelf_correction__id",
            "shelf_correction__product_on_shelf",
            "shelf_correction__out_of_stock_gap",
            "shelf_correction__facings",
            "shelf_correction__price_tag_visible",
        )
        .order_by("-id")
    )
    if not file_rows:
        return 0

    answers_by_recap: dict[int, list[dict]] = {}
    for fr in file_rows:
        if fr["shelf_correction__id"] is not None:
            ans = {
                "product_on_shelf": fr["shelf_correction__product_on_shelf"],
                "out_of_stock_gap": fr["shelf_correction__out_of_stock_gap"],
                "facings": fr["shelf_correction__facings"],
                "price_tag_visible": fr["shelf_correction__price_tag_visible"],
            }
        elif fr["shelf_reading__status"] == "read":
            ans = {
                "product_on_shelf": fr["shelf_reading__product_on_shelf"],
                "out_of_stock_gap": fr["shelf_reading__out_of_stock_gap"],
                "facings": fr["shelf_reading__facings"],
                "price_tag_visible": fr["shelf_reading__price_tag_visible"],
            }
        else:
            continue
        answers_by_recap.setdefault(int(fr["custom_recap_id"]), []).append(ans)

    if not answers_by_recap:
        return 0

    places = tenant_places(tenant_id)
    aliases = accepted_alias_map(tenant_id)
    event_ids = {int(r["event_id"]) for r in recap_rows if r.get("event_id")}
    event_store_map = places.for_event_ids(event_ids) if event_ids else {}

    signals_by_store: dict[str, dict[int, dict]] = {}
    store_state: dict[str, dict] = {}
    for rec in recap_rows:
        rec_id = int(rec["id"])
        ev_id = int(rec["event_id"]) if rec.get("event_id") else None
        skey = event_store_map.get(ev_id) if ev_id else None
        raw_name = (
            rec.get("event__retailer__name")
            or rec.get("event__request__retailer__name")
            or rec.get("event__request__retailer_name")
            or rec.get("retailer__name")
            or rec.get("name")
            or ""
        ).strip()
        store_name = resolve_store_name(raw_name, aliases) if raw_name else "Retail Store"
        state_code = (
            rec.get("event__state__code") or rec.get("state__code") or ""
        ).strip().upper()
        norm_key = skey or f"{store_name.casefold()}|{state_code}"

        if isinstance(rec.get("store_signals"), dict):
            signals_by_store.setdefault(norm_key, {})[rec_id] = rec["store_signals"]

        known = answers_by_recap.get(rec_id)
        if not known:
            continue

        visit = visit_answer(known)
        is_on_shelf = visit["product_on_shelf"] == YES
        is_not_found = visit["product_on_shelf"] == NO
        has_oos_gap = any(a.get("out_of_stock_gap") == YES for a in known)
        visit_facings = [
            int(a["facings"]) for a in known if a.get("facings") is not None
        ]

        ev_dt = (
            rec.get("event__date")
            or rec.get("event__start_time")
            or rec.get("submitted_at")
            or rec.get("created_at")
        )
        ev_day = ev_dt.date() if hasattr(ev_dt, "date") else ev_dt
        ev_iso = ev_day.isoformat() if isinstance(ev_day, date) else ""

        sb = store_state.setdefault(
            norm_key,
            {
                "latest_date": "",
                "latest_status": "unclear",
                "oos_gap_visits": 0,
                "latest_facings": None,
            },
        )
        if has_oos_gap:
            sb["oos_gap_visits"] += 1
        if ev_iso >= sb["latest_date"]:
            sb["latest_date"] = ev_iso
            sb["latest_status"] = (
                "on_shelf"
                if is_on_shelf
                else ("not_found" if is_not_found else "unclear")
            )
            if visit_facings:
                sb["latest_facings"] = visit_facings[-1]

    # The photos decide most stores. Only the rest need the saved signals.
    flagged = 0
    undecided: dict[int, dict] = {}
    store_of: dict[int, str] = {}
    for norm_key, sb in store_state.items():
        latest_facings = sb["latest_facings"]
        if (
            sb["latest_status"] == "not_found"
            or sb["oos_gap_visits"] > 0
            or (latest_facings is not None and latest_facings <= 1)
        ):
            flagged += 1
            continue
        for rec_id, saved in signals_by_store.get(norm_key, {}).items():
            undecided[rec_id] = saved
            store_of[rec_id] = norm_key
    signals = read_signals(
        undecided, tenant_id=tenant_id, staff=staff, kinds=("stockout_risk",)
    )
    return flagged + len(
        {
            store_of[rec_id]
            for rec_id, sig in signals.items()
            if sig["stockout_risk"]["flagged"]
            and sig["stockout_risk"]["detail"].strip()
        }
    )


def _count_deck_activity(tenant_id: int) -> int:
    """Count active engaged pitch/program share links + buyer inquiries (matches DeckActivityCountProbe)."""
    from django.db.models import Q
    from django.utils import timezone

    from brand_insights.models import BuyerPitchDeck
    from pilot.models import WorkspaceAuditLog
    from tenants.models import Tenant

    now = timezone.now()
    inquiry_rows = list(
        WorkspaceAuditLog.objects.filter(
            tenant_id=tenant_id,
            category="buyer_inquiry",
        )
        .order_by("-created_at", "-id")
        .values_list("target_type", "target_id", "metadata")[:500]
    )
    inquiry_count = len(inquiry_rows)
    deck_uuids_with_inquiries: set[str] = set()
    has_program_inquiry = False
    for target_type, target_id, meta in inquiry_rows:
        if target_type == "buyer_pitch_deck" and target_id:
            deck_uuids_with_inquiries.add(str(target_id))
        if isinstance(meta, dict) and str(meta.get("sourceKind") or "") == "program":
            has_program_inquiry = True

    active_links = 0
    for deck_uuid, view_count in BuyerPitchDeck.objects.filter(
        tenant_id=tenant_id,
        revoked_at__isnull=True,
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gte=now)
    ).values_list("uuid", "view_count"):
        if int(view_count or 0) > 0 or str(deck_uuid) in deck_uuids_with_inquiries:
            active_links += 1

    prog_row = (
        Tenant.objects.filter(id=tenant_id)
        .values_list(
            "program_share_enabled",
            "program_share_expires_at",
            "program_share_views",
        )
        .first()
    )
    if prog_row is not None:
        enabled, expires_at, views = prog_row
        expired = bool(enabled and expires_at is not None and expires_at <= now)
        if enabled and not expired and (int(views or 0) > 0 or has_program_inquiry):
            active_links += 1

    return active_links + inquiry_count


def compute_client_signal_counts(
    tenant_id: int,
    *,
    include_unapproved: bool = False,
    start_date: str | None = None,
    end_date: str | None = None,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
    staff_view: bool = False,
) -> dict[str, int]:
    """Return lightweight tab badge counts for Client Home's Field Signals ledger.

    ``distributor_ids`` counts those distributors' own events, and no deck
    activity: a deck is about the whole brand."""
    from recaps.report_cache import cached_tenant_report

    own: dict[str, Any] = (
        {"distributor_ids": distributor_ids} if distributor_ids else {}
    )
    rows = list_account_map_store_signals(
        int(tenant_id),
        include_unapproved=include_unapproved,
        staff_view=staff_view,
        **own,
    )
    filtered_leads = filter_store_signals(
        rows,
        start_date=start_date,
        end_date=end_date,
        states=states,
        chains=chains,
    )
    leads_count = len(filtered_leads)

    staff = bool(include_unapproved or staff_view)
    # Worked out here, so that a stored count never outlives its first day.
    start = _parse_iso_date(start_date) or _default_shelf_start()
    end = _parse_iso_date(end_date)
    try:
        oos_count = cached_tenant_report(
            "client_shelf_oos_count",
            int(tenant_id),
            {
                "staff": staff,
                "start": start.isoformat(),
                "end": end.isoformat() if end else None,
                "states": sorted(states or []),
                "chains": sorted(chains or []),
                "distributors": sorted(distributor_ids or []),
            },
            lambda: _count_shelf_oos_stores(
                int(tenant_id),
                start=start,
                end=end,
                states=states,
                chains=chains,
                staff=staff,
                **own,
            ),
            deepcopy_result=False,
            domain="shelf_readings",
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "client_signal_counts shelf OOS lookup failed tenant=%s; using stockout fallback",
            tenant_id,
            exc_info=True,
        )
        oos_count = sum(
            1 for row in filtered_leads if (str(row.get("stockout_risk") or "")).strip()
        )

    try:
        deck_activity_count = (
            0 if distributor_ids else _count_deck_activity(int(tenant_id))
        )
    except Exception:  # noqa: BLE001
        logger.warning(
            "client_signal_counts deck activity lookup failed tenant=%s",
            tenant_id,
            exc_info=True,
        )
        deck_activity_count = 0

    return {
        "oos_count": int(oos_count),
        "leads_count": int(leads_count),
        "deck_activity_count": int(deck_activity_count),
    }
