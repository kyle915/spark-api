"""URL config for Cloud Tasks handler endpoints.

Mounted at `/api/tasks/` from `config/urls.py`. Each endpoint guards itself
with the `X-Tasks-Secret` shared secret; see `tasks/views.py` for the check.
"""

from django.urls import path

from tasks import views
from timeclock.views import clock_sheet_sync_task

urlpatterns = [
    path(
        "recap-approved-notify",
        views.recap_approved_notify_view,
        name="tasks.recap_approved_notify",
    ),
    path(
        "checkin-recap-finalize",
        views.checkin_recap_finalize_view,
        name="tasks.checkin_recap_finalize",
    ),
    path(
        "heic-convert",
        views.heic_convert_view,
        name="tasks.heic_convert",
    ),
    path(
        "clock-sheet-sync",
        clock_sheet_sync_task,
        name="tasks.clock_sheet_sync",
    ),
    path(
        "recap-deck-build",
        views.recap_deck_build_view,
        name="tasks.recap_deck_build",
    ),
    path(
        "connecteam-import-recap",
        views.connecteam_import_recap_view,
        name="tasks.connecteam_import_recap",
    ),
    path(
        "marketing-close-sync",
        views.marketing_close_sync_view,
        name="tasks.marketing_close_sync",
    ),
    path(
        "resolve-event-map-point",
        views.resolve_event_map_point_view,
        name="tasks.resolve_event_map_point",
    ),
    path(
        "refresh-weekly-summary",
        views.refresh_weekly_summary_view,
        name="tasks.refresh_weekly_summary",
    ),
    path(
        "sheets-mirror-request",
        views.sheets_mirror_request_view,
        name="tasks.sheets_mirror_request",
    ),
    path(
        "generate-thumbs",
        views.generate_thumbs_view,
        name="tasks.generate_thumbs",
    ),
    path(
        "webhook-deliver",
        views.webhook_deliver_view,
        name="tasks.webhook_deliver",
    ),
    path(
        "regional-alert-dispatch",
        views.regional_alert_dispatch_view,
        name="tasks.regional_alert_dispatch",
    ),
    path(
        "calendar-sync-ambassador",
        views.calendar_sync_ambassador_view,
        name="tasks.calendar_sync_ambassador",
    ),
    path(
        "notify-nearby-bas",
        views.notify_nearby_bas_view,
        name="tasks.notify_nearby_bas",
    ),
    path(
        "send-push",
        views.send_push_view,
        name="tasks.send_push",
    ),
]
