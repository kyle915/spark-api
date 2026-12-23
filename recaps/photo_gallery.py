"""A brand's field photos in one place, filterable.

Every image attached to an approved, non-archived custom recap, with enough
about each one to filter and caption it: category, store, state and event
date. All photos run newest event first; the best photos run strongest first
(``recaps/photo_rank.py``). Receipts and other paperwork are left out unless
asked for — this is the gallery a client browses and downloads from.

Photos are returned as public image URLs (the same ones the recap pages
use); HEIC originals resolve to their converted JPG.

READ-ONLY.
"""

from __future__ import annotations

from datetime import date

from django.db.models import F

from events.retailer_aliases import accepted_alias_map
from recaps.catalog_hygiene import clean_store_display_name
from recaps.heic_conversion import display_blob_name, is_heic_blob
from recaps.models import CustomRecapFile
from recaps.tenant_overview import (
    _approved_only,
    _filter_event_window,
    _inclusive_dates_to_window,
)
from recaps.types import _PAPERWORK_CATEGORY_RE, _is_image_url
from utils.gcs import public_url
from utils.stored_links import recap_file_key

MAX_PAGE = 120
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".heif")


def _image_url(recap_file) -> str | None:
    field_file = getattr(recap_file, "url", None)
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


def _base_queryset(tenant_id: int, start: date | None, end: date | None):
    from django.db.models import Q

    qs = CustomRecapFile.objects.filter(
        custom_recap__tenant_id=tenant_id,
        custom_recap__archived_at__isnull=True,
    ).exclude(library_tag__status="excluded")
    qs = _approved_only(qs, "custom_recap__")
    qs = _filter_event_window(
        qs, "custom_recap__event__", _inclusive_dates_to_window(start, end)
    )
    images = Q()
    for suffix in _IMAGE_SUFFIXES:
        images |= Q(url__iendswith=suffix)
    return qs.filter(images)


def tenant_photo_gallery(
    tenant_id: int,
    *,
    start: date | None = None,
    end: date | None = None,
    state: str | None = None,
    store: str | None = None,
    category: str | None = None,
    include_paperwork: bool = False,
    picks_only: bool = False,
    featured: bool = False,
    first: int = 60,
    offset: int = 0,
    states: list[str] | None = None,
    chains: list[str] | None = None,
    distributor_ids: list[int] | None = None,
) -> dict:
    """One page of photos plus the filter choices that exist in the window.

    ``picks_only`` keeps the best photos only: the ones staff pinned, plus
    the scorer's choices staff did not unpin (see ``recaps/photo_picks.py``).
    A receipt is never one of them, whatever ``include_paperwork`` says.

    ``featured`` is for a caller that shows only a few: every photo that may
    stand for the program, strongest first, poor ones at the very end.
    """
    from recaps.photo_picks import _related, effective_pick_q, is_effective_pick
    from recaps.photo_rank import RANK_NEVER, leads_last, with_feature_rank

    base = _base_queryset(tenant_id, start, end)
    if distributor_ids:
        from events.distributor_scope import recap_distributor_q

        base = base.filter(
            recap_distributor_q(distributor_ids, event_prefix="custom_recap__event__")
        )
    if picks_only:
        base = base.filter(effective_pick_q())
    if not include_paperwork or picks_only:
        base = base.exclude(
            file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern
        )

    # Filter choices come from the whole window, before the narrowing
    # filters, so picking one state does not hide the others.
    categories = sorted(
        {
            (n or "").strip()
            for n in base.values_list("file_recap_category__name", flat=True).distinct()
            if (n or "").strip()
        },
        key=str.lower,
    )
    available_states = sorted(
        {
            (c or "").strip().upper()
            for c in base.values_list(
                "custom_recap__event__state__code", flat=True
            ).distinct()
            if (c or "").strip()
        }
    )

    qs = base
    if state and state.strip():
        qs = qs.filter(custom_recap__event__state__code__iexact=state.strip())
    if states or chains:
        from utils.graphql.territory import recap_chains_q, recap_states_q

        st_q = recap_states_q(
            states, recap_prefix="custom_recap__", event_prefix="custom_recap__event__"
        )
        if st_q is not None:
            qs = qs.filter(st_q)
        ch_q = recap_chains_q(
            chains,
            is_custom=True,
            recap_prefix="custom_recap__",
            event_prefix="custom_recap__event__",
        )
        if ch_q is not None:
            qs = qs.filter(ch_q)
    if category and category.strip():
        qs = qs.filter(file_recap_category__name__iexact=category.strip())
    if store and store.strip():
        from django.db.models import Q

        needle = store.strip()
        qs = qs.filter(
            Q(custom_recap__event__retailer__name__icontains=needle)
            | Q(custom_recap__event__name__icontains=needle)
            | Q(custom_recap__event__address__icontains=needle)
            | Q(custom_recap__name__icontains=needle)
        )

    qs = with_feature_rank(qs)
    if featured:
        qs = qs.filter(_feature_rank__lt=RANK_NEVER)
    order: tuple = ("-custom_recap__event__date", "-custom_recap_id", "id")
    if picks_only or featured:
        order = (
            "_feature_rank",
            F("photo_score__score").desc(nulls_last=True),
            F("custom_recap__event__date").desc(nulls_last=True),
            "-custom_recap_id",
            "id",
        )
    total = qs.count()
    first = max(1, min(int(first or 60), MAX_PAGE))
    offset = max(0, int(offset or 0))
    page = qs.select_related(
        "file_recap_category",
        "custom_recap",
        "custom_recap__event",
        "custom_recap__event__retailer",
        "custom_recap__event__state",
        "photo_score",
        "staff_pick",
        "receipt_reading",
    ).order_by(*order)[offset : offset + first]

    aliases = accepted_alias_map(tenant_id) if page else {}
    photos: list[dict] = []
    for f in page:
        url = _image_url(f)
        if not url:
            continue
        recap = f.custom_recap
        event = getattr(recap, "event", None)
        when = getattr(event, "date", None) or getattr(event, "start_time", None)
        store_name = (
            getattr(getattr(event, "retailer", None), "name", None)
            or getattr(event, "name", None)
            or recap.name
            or ""
        )
        photos.append(
            {
                "id": str(f.id),
                "url": url,
                "category": getattr(f.file_recap_category, "name", None) or "",
                "recap_uuid": str(recap.uuid),
                "store": clean_store_display_name(store_name, aliases) or store_name,
                "state": getattr(getattr(event, "state", None), "code", None) or "",
                "event_date": when.date().isoformat() if when else "",
                "is_pick": is_effective_pick(f),
                # The scorer's caption: setup, product and setting only.
                "caption": getattr(_related(f, "photo_score"), "caption", "") or "",
                "lead_last": leads_last(f),
            }
        )
    return {
        "total": total,
        "photos": photos,
        "categories": categories,
        "states": available_states,
    }
