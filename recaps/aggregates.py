"""Keep ``CustomRecap.exclude_from_aggregates`` recaps out of rollups.

3rd-party / agency filings (e.g. Torch ``TH-AGENCY``) stay in Recaps —
listed, approvable, shareable, with their own numbers on detail — but must
never add to a cross-recap total: Insights, dashboards, list strips,
campaign / summary exports. Every aggregate queryset passes through
:func:`exclude_non_aggregate_recaps` (``recaps.tenant_overview.
_filter_event_window`` does it for the whole Insights family).
"""

from __future__ import annotations

from django.db.models import Exists, OuterRef, Q

from events.cancelled import live_event_q


def exclude_non_aggregate_recaps(queryset, prefix: str = ""):
    """Drop rows that belong to recaps kept out of aggregates.

    ``prefix`` is the ORM path from the row to its Event (the
    ``_filter_event_window`` convention):

    * ``CustomRecap`` (``"event__"``) — drop flagged recaps.
    * ``custom_recap__event__`` children (field values, product samples,
      files) — drop rows of flagged recaps.
    * ``Event`` (``""``) — drop events whose only recaps are flagged, so an
      agency-only walk-in doesn't count as an activation; an event shared
      with a counted recap stays.
    * Anything else (legacy ``Recap`` and its children) — unchanged; the
      flag only exists on custom recaps.
    """
    from events.models import Event
    from recaps.models import CustomRecap, Recap

    model = queryset.model
    if model is CustomRecap:
        return queryset.filter(exclude_from_aggregates=False)
    if prefix.startswith("custom_recap__"):
        return queryset.filter(custom_recap__exclude_from_aggregates=False)
    if model is Event and prefix == "":
        flagged = CustomRecap.objects.filter(
            event_id=OuterRef("pk"), exclude_from_aggregates=True
        )
        counted = CustomRecap.objects.filter(
            event_id=OuterRef("pk"), exclude_from_aggregates=False
        )
        legacy = Recap.objects.filter(event_id=OuterRef("pk"))
        return queryset.filter(~Exists(flagged) | Exists(counted) | Exists(legacy))
    return queryset


def aggregate_custom_recap_q(prefix: str = "") -> Q:
    """``Q`` keeping custom recaps that count toward aggregates.

    ``prefix`` is the ORM path to the CustomRecap (``""`` on CustomRecap,
    ``"custom_recap__"`` on its children).
    """
    return Q(**{f"{prefix}exclude_from_aggregates": False})



def client_counted_q(prefix: str = "") -> Q:
    """``Q`` keeping recaps that count toward a brand user's totals: approved
    and non-archived.

    ``prefix`` is the ORM path to the Recap / CustomRecap (``""`` on the
    recap itself, ``"recap__"`` / ``"custom_recap__"`` on children,
    ``"recaps__"`` / ``"custom_recap__"`` from an Event). Recaps on a
    soft-deleted Request are dropped separately, at the Event level.

    Shared by every client-facing aggregate (``recaps.tenant_overview._approved_only``,
    the Home dashboard, campaign reports, and goals) so archived recaps never
    inflate brand totals after being archived.
    """
    return Q(
        **{
            f"{prefix}approved": True,
            f"{prefix}archived_at__isnull": True,
        }
    )


def client_open_q(prefix: str = "") -> Q:
    """``Q`` keeping recaps a brand's own people may open: approved, not
    archived, and their request was not deleted. A recap with no request
    behind it stays.

    For lists, pages, files, emails and links, where ``client_counted_q`` is
    for totals. Events kept off the dashboard are left out of totals only, so
    their recaps stay here. ``prefix`` is the ORM path to the recap.
    """
    return client_counted_q(prefix) & live_event_q(f"{prefix}event__")


def put_away(recap) -> bool:
    """Whether a loaded recap was archived or its request was deleted, so its
    brand does not open it or hear about it. Reads ``event.request``, so call
    it from sync code unless both are already loaded."""
    if getattr(recap, "archived_at", None) is not None:
        return True
    request = getattr(getattr(recap, "event", None), "request", None)
    return getattr(request, "deleted_at", None) is not None


def client_can_open(recap) -> bool:
    """``client_open_q`` for one loaded recap. Sync code only, like
    ``put_away``."""
    return bool(getattr(recap, "approved", False)) and not put_away(recap)
