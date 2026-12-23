"""Which recap photo leads. One rule for every page, email and deck.

It reads what the photo jobs already stored (``library_tag``,
``photo_score``) and what staff decided (``staff_pick``); it looks at no
image. :func:`with_feature_rank` puts the rank on a ``CustomRecapFile``
queryset and :func:`rank_of` reads it back without a query.

    0  pinned by staff
    1  a best photo the scorer chose
    2  checked and clear
    3  no strong signal: not checked yet, or checked with a middling score
    4  last resort: blurry, dark, washed out or too small. Leads only when
       there is nothing better
    5  never feature: a receipt, a screenshot, a photo held back or one that
       could not be opened

A photo with no stored signal is 3, so it keeps the order it always had.
A photo staff unpinned is never 0, 1 or 2, and is not called poor for it.
The rank stays on the server: 0 and 3 can give away a staff decision, so the
API carries only :func:`leads_last`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from django.db.models import Case, Q, SmallIntegerField, Value, When

from photo_library.vocabulary import POOR_ISSUES
from recaps.photo_picks import (
    MIN_PICK_SCORE,
    SKIP_LOW_RESOLUTION,
    SKIP_MISSING_FILE,
    SKIP_NOT_AN_IMAGE,
    SKIP_RECEIPT,
    SKIP_SCREENSHOT,
    STATUS_SCORED,
    STATUS_UNREADABLE,
)

RANK_PINNED = 0
RANK_PICK = 1
RANK_CLEAR = 2
RANK_NEUTRAL = 3
RANK_LAST_RESORT = 4
RANK_NEVER = 5

# The ceiling the scorer puts on a photo that is not sharp
# (``photo_picks.interpret_score``). It is the only blur signal on a photo
# that was scored but not tagged.
POOR_SCORE_MAX = 30

_NEVER_SKIPS = (SKIP_RECEIPT, SKIP_SCREENSHOT, SKIP_NOT_AN_IMAGE, SKIP_MISSING_FILE)


def _never_q() -> Q:
    from recaps.types import _PAPERWORK_CATEGORY_RE

    return (
        Q(file_recap_category__name__iregex=_PAPERWORK_CATEGORY_RE.pattern)
        | Q(receipt_reading__status="read")
        | Q(photo_score__kind__in=["receipt", "screenshot"])
        | Q(photo_score__status=STATUS_UNREADABLE)
        | Q(photo_score__skip_reason__in=_NEVER_SKIPS)
        | Q(library_tag__status__in=["excluded", "unreadable"])
    )


def _last_resort_q() -> Q:
    return (
        Q(library_tag__issues__overlap=list(POOR_ISSUES))
        | Q(library_tag__quality_score__lte=POOR_SCORE_MAX)
        | Q(photo_score__status=STATUS_SCORED, photo_score__score__lte=POOR_SCORE_MAX)
        | Q(photo_score__skip_reason=SKIP_LOW_RESOLUTION)
    )


def feature_rank_case() -> Case:
    """The rank as SQL. Every condition is a positive one, so a photo with no
    tag, score or staff row matches none of them and falls to the default."""
    return Case(
        When(_never_q(), then=Value(RANK_NEVER)),
        When(staff_pick__choice="pinned", then=Value(RANK_PINNED)),
        When(_last_resort_q(), then=Value(RANK_LAST_RESORT)),
        When(staff_pick__choice="unpinned", then=Value(RANK_NEUTRAL)),
        When(photo_score__model_pick=True, then=Value(RANK_PICK)),
        When(
            Q(library_tag__quality_score__gte=MIN_PICK_SCORE)
            | Q(
                photo_score__status=STATUS_SCORED,
                photo_score__score__gte=MIN_PICK_SCORE,
            ),
            then=Value(RANK_CLEAR),
        ),
        default=Value(RANK_NEUTRAL),
        output_field=SmallIntegerField(),
    )


def with_feature_rank(queryset):
    """``queryset`` of ``CustomRecapFile`` with ``_feature_rank`` on each row."""
    return queryset.annotate(_feature_rank=feature_rank_case())


def rank_of(recap_file) -> int:
    """The rank loaded with the file. Never queries: a legacy ``RecapFile``,
    or a file loaded without :func:`with_feature_rank`, has no strong signal."""
    return getattr(recap_file, "__dict__", {}).get("_feature_rank", RANK_NEUTRAL)


def leads_last(recap_file) -> bool:
    """True when the photo belongs after the others."""
    return rank_of(recap_file) >= RANK_LAST_RESORT


def featured(files: Iterable) -> list:
    """The files fit to stand for the program, best rank first and otherwise
    in the order given. Last-resort files only when there is nothing else;
    never a receipt, a screenshot or a photo that was held back."""
    usable = sorted((f for f in files if rank_of(f) < RANK_NEVER), key=rank_of)
    return [f for f in usable if rank_of(f) < RANK_LAST_RESORT] or usable


def poor_last(files: Iterable) -> list:
    """Every file, in the order given, with last-resort ones moved to the end
    and never-feature ones after those."""
    return sorted(files, key=lambda f: max(rank_of(f), RANK_NEUTRAL))


def lead_photo_urls(files: Iterable, image_url: Callable) -> dict[int, str]:
    """``{custom_recap_id: url}``: one photo to stand for each recap. The first
    in the order given, a last-resort one only when the recap has no other. A
    recap with only never-feature files is left out."""
    urls: dict[int, str] = {}
    for f in poor_last(files):
        if rank_of(f) < RANK_NEVER and f.custom_recap_id not in urls:
            url = image_url(f)
            if url:
                urls[f.custom_recap_id] = url
    return urls
