"""What a brand's PUBLIC program page shows.

Anyone with the link can read this, so it is deliberately narrow: program
totals, the states activated in, and field photos from approved recaps. It
never includes ambassador names, receipts, spend, store-level rows, notes
or free-text answers.
"""

from __future__ import annotations

from django.db.models import Exists, Max, Min, OuterRef
from django.utils import timezone

from recaps.aggregates import exclude_non_aggregate_recaps
from recaps.heic_conversion import display_blob_name, is_heic_blob
from recaps.models import CustomRecap, CustomRecapFile, Recap, RecapFile
from recaps.public_share_extras import _brand_header
from recaps.tenant_overview import (
    tenant_event_recap_counts,
    tenant_kpi_totals,
    tenant_market_performance,
)
from recaps.types import _is_image_url, _is_paperwork_file
from utils.gcs import public_url
from utils.stored_links import recap_file_key

MAX_PHOTOS = 12
# Look at more files than we show: receipts, PDFs and videos are skipped.
_PHOTO_SCAN_LIMIT = 150


def _photo_url(recap_file) -> str | None:
    field_file = getattr(recap_file, "url", None) or getattr(recap_file, "file", None)
    blob = getattr(field_file, "name", None) or (str(field_file) if field_file else "")
    blob_name = recap_file_key(blob)
    if not blob_name:
        return None
    url = public_url(blob_name)
    if _is_image_url(url):
        return url
    if is_heic_blob(blob_name):
        return public_url(display_blob_name(blob_name))
    return None


def _build_program_photo_item(recap_file, recap, url: str) -> dict:
    event = getattr(recap, "event", None) if recap is not None else None
    req = getattr(event, "request", None) if event is not None else None
    store_name = (
        getattr(getattr(event, "retailer", None), "name", None)
        or getattr(getattr(recap, "retailer", None), "name", None)
        or getattr(recap, "typed_store_name", None)
        or getattr(req, "retailer_name", None)
        or getattr(event, "name", None)
        or getattr(recap, "name", None)
        or ""
    ).strip()
    city = (
        getattr(getattr(event, "location", None), "name", None)
        or getattr(getattr(recap, "location", None), "name", None)
        or ""
    ).strip()
    state_code = (
        getattr(getattr(event, "state", None), "code", None)
        or getattr(getattr(recap, "state", None), "code", None)
        or ""
    ).strip().upper()
    if not state_code:
        raw_addr = (
            getattr(event, "address", None)
            or getattr(recap, "typed_store_address", None)
            or ""
        )
        if raw_addr:
            from events.routing import extract_state_code

            state_code = (extract_state_code(str(raw_addr)) or "").strip().upper()
    category = (
        getattr(getattr(recap_file, "file_recap_category", None), "name", None) or ""
    ).strip()

    location_part = (
        f"{city}, {state_code}" if (city and state_code) else (city or state_code)
    )
    parts = [p for p in (store_name, location_part, category) if p]
    caption = " · ".join(parts)
    return {
        "url": url,
        "caption": caption,
        "state": state_code,
        "storeName": store_name,
    }


def _custom_program_photos_queryset(tenant_id: int):
    return (
        CustomRecapFile.objects.filter(
            custom_recap__tenant_id=tenant_id,
            custom_recap__approved=True,
            custom_recap__archived_at__isnull=True,
        )
        .select_related(
            "file_recap_category",
            "custom_recap",
            "custom_recap__retailer",
            "custom_recap__location",
            "custom_recap__state",
            "custom_recap__event",
            "custom_recap__event__retailer",
            "custom_recap__event__location",
            "custom_recap__event__state",
            "custom_recap__event__request",
        )
        .order_by("-custom_recap_id", "id")
    )


def _legacy_program_photos_queryset(tenant_id: int):
    return (
        RecapFile.objects.filter(
            recap__event__tenant_id=tenant_id,
            recap__approved=True,
            recap__archived_at__isnull=True,
        )
        .select_related(
            "file_recap_category",
            "recap",
            "recap__retailer",
            "recap__location",
            "recap__state",
            "recap__event",
            "recap__event__retailer",
            "recap__event__location",
            "recap__event__state",
            "recap__event__request",
        )
        .order_by("-recap_id", "id")
    )


def program_photos(tenant_id: int, limit: int = MAX_PHOTOS) -> list[dict]:
    """Recent field photos from approved, non-archived recaps — at most one
    per recap first, so one photo-heavy activation cannot fill the page.

    Falls back to legacy ``RecapFile`` photos when ``CustomRecapFile`` photos
    are fewer than ``limit``.
    """
    files = _custom_program_photos_queryset(tenant_id)[:_PHOTO_SCAN_LIMIT]
    firsts: list[dict] = []
    extras: list[dict] = []
    seen_custom_recaps: set[int] = set()
    seen_urls: set[str] = set()
    for f in files:
        if _is_paperwork_file(f):
            continue
        url = _photo_url(f)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        item = _build_program_photo_item(f, getattr(f, "custom_recap", None), url)
        if f.custom_recap_id in seen_custom_recaps:
            extras.append(item)
        else:
            seen_custom_recaps.add(f.custom_recap_id)
            firsts.append(item)

    if len(firsts) + len(extras) < limit:
        legacy_files = _legacy_program_photos_queryset(tenant_id)[:_PHOTO_SCAN_LIMIT]
        seen_legacy_recaps: set[int] = set()
        for f in legacy_files:
            if _is_paperwork_file(f):
                continue
            url = _photo_url(f)
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            item = _build_program_photo_item(f, getattr(f, "recap", None), url)
            if f.recap_id in seen_legacy_recaps:
                extras.append(item)
            else:
                seen_legacy_recaps.add(f.recap_id)
                firsts.append(item)

    return (firsts + extras)[:limit]


def _program_period_events_queryset(tenant_id: int):
    from events.models import Event

    custom_exists = Exists(
        exclude_non_aggregate_recaps(
            CustomRecap.objects.filter(
                event_id=OuterRef("pk"),
                tenant_id=tenant_id,
                approved=True,
                archived_at__isnull=True,
            )
        )
    )
    legacy_exists = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"),
            approved=True,
            archived_at__isnull=True,
        )
    )
    return Event.objects.filter(tenant_id=tenant_id, date__isnull=False).filter(
        custom_exists | legacy_exists
    )


def _program_period_bounds(tenant_id: int) -> tuple[str | None, str | None]:
    """Earliest and latest ISO date (YYYY-MM-DD) across approved activations."""
    agg = _program_period_events_queryset(tenant_id).aggregate(
        first=Min("date"),
        last=Max("date"),
    )

    def _to_iso_date(val) -> str | None:
        if val is None:
            return None
        if hasattr(val, "date") and callable(val.date):
            return val.date().isoformat()
        if hasattr(val, "isoformat"):
            return val.isoformat()[:10]
        return str(val)[:10]

    return _to_iso_date(agg.get("first")), _to_iso_date(agg.get("last"))


def build_program_share(tenant) -> dict:
    """camelCase payload for ``GET /api/public/program/<token>``."""
    totals = tenant_kpi_totals(tenant.id)
    event_count, recap_count = tenant_event_recap_counts(tenant.id)
    sold = int(totals.products_sold or 0)
    markets = [
        {"state": row["state"], "activations": int(row.get("recap_count") or 0)}
        for row in tenant_market_performance(tenant.id)
        if row.get("state") and int(row.get("recap_count") or 0) > 0
    ]
    markets.sort(key=lambda m: (-m["activations"], m["state"]))
    brand_meta = _brand_header(tenant)
    period_start, period_end = _program_period_bounds(tenant.id)
    return {
        "brand": tenant.name,
        "brandMeta": brand_meta,
        "brandLogoUrl": brand_meta.get("logoUrl"),
        "periodStart": period_start,
        "periodEnd": period_end,
        "generatedAt": timezone.now().isoformat(),
        "totals": {
            "activations": int(recap_count or 0),
            "events": int(event_count or 0),
            "consumersReached": int(totals.consumers_reached or 0),
            "samplesDistributed": int(totals.samples_distributed or 0),
            "productsSold": sold,
            "states": len(markets),
        },
        "markets": markets,
        "photos": program_photos(tenant.id),
    }
