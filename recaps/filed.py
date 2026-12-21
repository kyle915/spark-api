"""Shared definition of a "filed" recap.

A Recap / CustomRecap row is NOT filed just because it exists. Clock-out
inserts an empty stub so the BA can keep typing. Filed means submitted
content: a timestamp, photos, or metrics — the same bar quality /
completeness uses for a real recap, not a blank draft.
"""

from __future__ import annotations

from django.db.models import Exists, OuterRef, Q, QuerySet


def legacy_filed_q() -> Q:
    from recaps.models import RecapFile

    return (
        Q(submited_at__isnull=False)
        | Q(total_engagements__isnull=False)
        | Q(products_sold__isnull=False)
        | Q(total_cans_sold__isnull=False)
        | Q(total_packs_sold__isnull=False)
        | Exists(
            RecapFile.objects.filter(recap_id=OuterRef("pk"))
            .exclude(file__isnull=True)
            .exclude(file="")
        )
    )


def custom_filed_q() -> Q:
    from recaps.models import CustomFieldValue, CustomRecapFile

    return (
        Q(submitted_at__isnull=False)
        | Q(total_engagements__isnull=False)
        | Exists(
            CustomRecapFile.objects.filter(custom_recap_id=OuterRef("pk"))
            .exclude(url__isnull=True)
            .exclude(url="")
        )
        | Exists(
            CustomFieldValue.objects.filter(custom_recap_id=OuterRef("pk")).exclude(
                value=""
            )
        )
    )


def has_filed_recap(*, ambassador_id: int, event_id: int) -> bool:
    uuid_str, _kind = latest_filed_recap_ref(
        ambassador_id=ambassador_id, event_id=event_id
    )
    return uuid_str is not None


def latest_filed_recap_ref(
    *, ambassador_id: int, event_id: int
) -> tuple[str | None, str | None]:
    """Return ``(recap_uuid, kind)`` for the newest filed recap, or ``(None, None)``.

    Checks CustomRecap first (current check-in flow) then legacy Recap, matching
    ``has_filed_recap`` semantics while allowing walk-up queues to deep-link
    directly to the filed recap.
    """
    from recaps.models import CustomRecap, Recap

    custom_uuid = (
        CustomRecap.objects.filter(
            event_id=event_id, ambassador_id=ambassador_id
        )
        .filter(custom_filed_q())
        .order_by("-id")
        .values_list("uuid", flat=True)
        .first()
    )
    if custom_uuid is not None:
        return str(custom_uuid), "custom"

    legacy_uuid = (
        Recap.objects.filter(event_id=event_id, ambassador_id=ambassador_id)
        .filter(legacy_filed_q())
        .order_by("-id")
        .values_list("uuid", flat=True)
        .first()
    )
    if legacy_uuid is not None:
        return str(legacy_uuid), "legacy"
    return None, None


def events_missing_filed_recap(qs: QuerySet) -> QuerySet:
    """Keep events that have no filed legacy or custom recap.

    An empty clock-out stub does not count as filed, so those events
    stay on /recaps/missing.

    Also drop empty schedule shells whose Request already has a sibling
    Event with a filed recap (walk-up filed on an orphan that was later
    linked, or a twin Event on the same request). Tracker already shows
    ``1 RECAP`` for that request — nagging the empty twin is a false due.
    """
    from events.models import Event
    from recaps.models import CustomRecap, Recap

    sibling_filed = Exists(
        Event.objects.filter(request_id=OuterRef("request_id"))
        .exclude(pk=OuterRef("pk"))
        .filter(
            Exists(
                Recap.objects.filter(event_id=OuterRef("pk")).filter(legacy_filed_q())
            )
            | Exists(
                CustomRecap.objects.filter(event_id=OuterRef("pk")).filter(
                    custom_filed_q()
                )
            )
        )
    )

    return (
        qs.filter(
            ~Exists(
                Recap.objects.filter(event_id=OuterRef("pk")).filter(legacy_filed_q())
            ),
            ~Exists(
                CustomRecap.objects.filter(event_id=OuterRef("pk")).filter(
                    custom_filed_q()
                )
            ),
        )
        .filter(Q(request_id__isnull=True) | ~sibling_filed)
    )


# How long after a walk-in BA's LAST clock punch we consider the shift
# wrapped and the recap genuinely overdue. Long enough that a BA taking a
# break, or one whose clock-out failed, isn't chased while still on site.
WALKIN_WRAP_GRACE_HOURS = 4

MISSING_RECAPS_MAX_LOOKBACK_DAYS = 365


def missing_recap_events_queryset(
    *,
    now=None,
    lookback_days: int = 30,
    tenant_id: int | None = None,
) -> QuerySet:
    """Events that wrapped inside the lookback window and owe a recap.

    THE definition of "recap due" — the /recaps/missing list and the sidebar
    "Recaps due" badge that links to it both read this queryset, so the
    number on the badge is the number of rows on the page.

    "Wrapped" has two shapes. A scheduled event wraps at ``end_time``. A
    walk-in event — one a BA conjured through the check-in link or a walk-up
    code — has NO ``end_time``; it counts as wrapped once its LAST clock
    punch is ``WALKIN_WRAP_GRACE_HOURS`` back, so nobody is chased mid-shift.

    Still-upcoming schedules are never due. ``end_time`` alone is not enough:
    a reschedule / import can leave a stale past ``end_time`` on a row whose
    ``start_time`` / ``date`` is still in the future (Famus "65 recaps due"
    on upcoming demos). Drop those so the badge, /recaps/missing, and the
    client Needs-you strip stay aligned with the frontend ``isRecapDue``
    rule (upcoming must not light up as due).

    Left out: events with a filed recap in either family (an empty clock-out
    stub is not one, see ``events_missing_filed_recap``), events whose
    request was soft-deleted — a deleted gig owes nothing — and events staff
    dismissed as owing no recap (``recaps.dismissals``). Events with no
    request (walk-ins, bulk imports) stay in.

    Annotates ``last_punch``. ``tenant_id`` None means every tenant.
    """
    from datetime import timedelta

    from django.db.models import Max, Subquery
    from django.utils import timezone

    from ambassadors.models import Attendance
    from events.models import Event

    now = now or timezone.now()
    days = max(1, min(int(lookback_days or 30), MISSING_RECAPS_MAX_LOOKBACK_DAYS))
    cutoff = now - timedelta(days=days)
    still_upcoming = Q(start_time__gt=now) | Q(date__gt=now)
    last_punch_sq = (
        Attendance.objects.filter(event_id=OuterRef("pk"))
        .order_by()
        .values("event_id")
        .annotate(_max_clock=Max("clock_time"))
        .values("_max_clock")[:1]
    )
    qs = (
        Event.objects.exclude(request__deleted_at__isnull=False)
        .annotate(last_punch=Subquery(last_punch_sq))
        .filter(
            Q(end_time__lt=now, end_time__gte=cutoff)
            | Q(
                end_time__isnull=True,
                last_punch__lt=now - timedelta(hours=WALKIN_WRAP_GRACE_HOURS),
                last_punch__gte=cutoff,
            )
        )
        # Future start/date wins over a stale past end_time.
        .exclude(still_upcoming)
    )
    qs = events_missing_filed_recap(qs)
    if tenant_id is not None:
        qs = qs.filter(tenant_id=tenant_id)
    # Last, so the dismissal subqueries only run for the few events that
    # are otherwise due.
    from recaps.dismissals import exclude_dismissed_events

    return exclude_dismissed_events(qs)


def recap_instance_is_filed(obj, *, is_custom: bool = False) -> bool:
    """In-memory check for a loaded Recap / CustomRecap.

    Never hits the DB — list/detail scalar counts must stay off the
    prefetch cache. Photos are only consulted when ``recap_files`` /
    ``custom_recap_files`` were already prefetched.
    """
    if is_custom:
        if getattr(obj, "submitted_at", None):
            return True
    elif getattr(obj, "submited_at", None) or getattr(obj, "submitted_at", None):
        return True
    if getattr(obj, "total_engagements", None) is not None:
        return True
    if not is_custom:
        if getattr(obj, "products_sold", None) is not None:
            return True
        if getattr(obj, "total_cans_sold", None) is not None:
            return True
        if getattr(obj, "total_packs_sold", None) is not None:
            return True
    cache = getattr(obj, "_prefetched_objects_cache", {}) or {}
    if is_custom:
        files = cache.get("custom_recap_files")
        if files and any(getattr(f, "url", None) for f in files):
            return True
        values = cache.get("custom_field_value")
        if values and any((getattr(v, "value", "") or "").strip() for v in values):
            return True
        return False
    files = cache.get("recap_files")
    return bool(files and any(getattr(f, "file", None) for f in files))


def count_filed_from_cache(rows, *, is_custom: bool) -> int:
    """Count filed recaps off a prefetch cache without extra list queries.

    List prefetch is already filtered to filed rows and only loads
    id/event_id — ``len`` is the count. Detail prefetch loads full
    rows (including empty stubs), so those are filtered in memory.
    """
    if not rows:
        return 0
    sample = rows[0]
    deferred = sample.get_deferred_fields()
    if "submited_at" in deferred or "submitted_at" in deferred:
        return len(rows)
    return sum(1 for r in rows if recap_instance_is_filed(r, is_custom=is_custom))
