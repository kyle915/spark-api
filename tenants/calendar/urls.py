"""Public token-authenticated iCal (.ics / webcal://) URLs.

Mounted under ``/api/public/`` in ``config/urls.py``:

* ``GET /api/public/calendar/feed/<token>.ics``  — live revocable calendar feed
* ``GET /api/public/calendar/event/<token>.ics`` — single-event .ics download
"""

from django.urls import path

from .ical import calendar_feed_view, event_ics_view

urlpatterns = [
    path(
        "calendar/feed/<str:token>.ics",
        calendar_feed_view,
        name="public-calendar-feed-ics",
    ),
    path(
        "calendar/event/<str:token>.ics",
        event_ics_view,
        name="public-calendar-event-ics",
    ),
]
