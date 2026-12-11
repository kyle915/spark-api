"""URL patterns for the events app.

Right now this file only carries the public approval endpoint —
everything else in events is exposed via GraphQL (`schema_spark` /
`schema_clients`). The /api/public/ prefix (set in `config/urls.py`) is
deliberately distinct from the JWT-protected /api/v<digits>/ endpoints so
ops can grep "public" in nginx / Cloud Run access logs and tell
token-authenticated traffic apart from cookie-authenticated traffic at a
glance.
"""

from django.urls import path

from events import views
from events import client_live_views
from events import checkin_views
from events import case_drop_proof

urlpatterns = [
    # GET + POST. See events/views.py for the contract.
    path(
        "approval/<str:token>",
        views.public_approval_view,
        name="events.public_approval",
    ),
    # GET — public branded client-live page JSON (signed token = auth).
    path(
        "client-live/<str:token>",
        client_live_views.public_client_live_view,
        name="events.public_client_live",
    ),
    # Public web check-in (no login) — the event's walk-up code IS the link.
    # See events/checkin_views.py; the session token minted by /identify
    # authorizes the follow-up clock / upload-url / recap calls.
    path(
        "checkin/<str:code>",
        checkin_views.public_checkin_context,
        name="events.public_checkin_context",
    ),
    path(
        "checkin/<str:code>/preview",
        checkin_views.public_checkin_recap_preview,
        name="events.public_checkin_recap_preview",
    ),
    path(
        "checkin/<str:code>/identify",
        checkin_views.public_checkin_identify,
        name="events.public_checkin_identify",
    ),
    path(
        "checkin/<str:code>/unfiled-recaps",
        checkin_views.public_checkin_unfiled_recaps,
        name="events.public_checkin_unfiled_recaps",
    ),
    path(
        "checkin/<str:code>/plan-gigs",
        checkin_views.public_checkin_plan_gigs,
        name="events.public_checkin_plan_gigs",
    ),
    path(
        "checkin/<str:code>/clock",
        checkin_views.public_checkin_clock,
        name="events.public_checkin_clock",
    ),
    path(
        "checkin/<str:code>/clear-clock",
        checkin_views.public_checkin_clear_clock,
        name="events.public_checkin_clear_clock",
    ),
    path(
        "checkin/<str:code>/report-hours",
        checkin_views.public_checkin_report_hours,
        name="events.public_checkin_report_hours",
    ),
    path(
        "checkin/<str:code>/my-shifts",
        checkin_views.public_checkin_my_shifts,
        name="events.public_checkin_my_shifts",
    ),
    path(
        "checkin/<str:code>/upload-url",
        checkin_views.public_checkin_upload_url,
        name="events.public_checkin_upload_url",
    ),
    path(
        "checkin/<str:code>/upload-photo",
        checkin_views.public_checkin_upload_photo,
        name="events.public_checkin_upload_photo",
    ),
    path(
        "checkin/<str:code>/photo-check",
        checkin_views.public_checkin_photo_check,
        name="events.public_checkin_photo_check",
    ),
    path(
        "checkin/<str:code>/shelf-coach",
        checkin_views.public_checkin_shelf_coach,
        name="events.public_checkin_shelf_coach",
    ),
    path(
        "checkin/<str:code>/voice-draft",
        checkin_views.public_checkin_voice_draft,
        name="events.public_checkin_voice_draft",
    ),
    path(
        "checkin/<str:code>/voice-transcribe",
        checkin_views.public_checkin_voice_transcribe,
        name="events.public_checkin_voice_transcribe",
    ),
    path(
        "checkin/<str:code>/recap-check",
        checkin_views.public_checkin_recap_check,
        name="events.public_checkin_recap_check",
    ),
    # Proposes numbers from a tally photo. Saves nothing.
    path(
        "checkin/<str:code>/tally-read",
        checkin_views.public_checkin_tally_read,
        name="events.public_checkin_tally_read",
    ),
    # Proposes brand spend + mismatch/duplicate advisories from a receipt photo. Saves nothing.
    path(
        "checkin/<str:code>/receipt-read",
        checkin_views.public_checkin_receipt_read,
        name="events.public_checkin_receipt_read",
    ),
    # Product questions, answered from the brand's own notes only.
    path(
        "checkin/<str:code>/product-question",
        checkin_views.public_checkin_product_question,
        name="events.public_checkin_product_question",
    ),
    path(
        "checkin/<str:code>/credentials/upload",
        checkin_views.public_checkin_credential_upload,
        name="events.public_checkin_credential_upload",
    ),
    path(
        "checkin/<str:code>/change-program",
        checkin_views.public_checkin_change_program,
        name="events.public_checkin_change_program",
    ),
    path(
        "checkin/<str:code>/store-lookup",
        checkin_views.public_checkin_store_lookup,
        name="events.public_checkin_store_lookup",
    ),
    path(
        "checkin/<str:code>/change-store",
        checkin_views.public_checkin_change_store,
        name="events.public_checkin_change_store",
    ),
    path(
        "checkin/<str:code>/where",
        checkin_views.public_checkin_where,
        name="events.public_checkin_where",
    ),
    path(
        "checkin/<str:code>/ping",
        checkin_views.public_checkin_ping,
        name="events.public_checkin_ping",
    ),
    path(
        "checkin/<str:code>/mileage/start",
        checkin_views.public_checkin_mileage_start,
        name="events.public_checkin_mileage_start",
    ),
    path(
        "checkin/<str:code>/mileage/stop",
        checkin_views.public_checkin_mileage_stop,
        name="events.public_checkin_mileage_stop",
    ),
    path(
        "checkin/<str:code>/sampling-stop",
        checkin_views.public_checkin_sampling_stop,
        name="events.public_checkin_sampling_stop",
    ),
    path(
        "checkin/<str:code>/payable-mileage",
        checkin_views.public_checkin_payable_mileage,
        name="events.public_checkin_payable_mileage",
    ),
    path(
        "checkin/<str:code>/client-event",
        checkin_views.public_checkin_client_event,
        name="events.public_checkin_client_event",
    ),
    path(
        "checkin/<str:code>/shift-status",
        checkin_views.public_checkin_shift_status,
        name="events.public_checkin_shift_status",
    ),
    path(
        "checkin/<str:code>/realtime-token",
        checkin_views.public_checkin_realtime_token,
        name="events.public_checkin_realtime_token",
    ),
    path(
        "checkin/<str:code>/prep-audio",
        checkin_views.public_checkin_prep_audio,
        name="events.public_checkin_prep_audio",
    ),
    path(
        "checkin/<str:code>/recap",
        checkin_views.public_checkin_recap,
        name="events.public_checkin_recap",
    ),
    # Draft only. Does not file, approve, or email.
    path(
        "checkin/<str:code>/recap-draft",
        checkin_views.public_checkin_recap_draft,
        name="events.public_checkin_recap_draft",
    ),
    # Public no-login 1-tap QR delivery proof ("Box Received + Photo") for
    # Product Seeding / Case Drop stops. See events/case_drop_proof.py.
    path(
        "case-drop/<str:token>",
        case_drop_proof.public_case_drop_view,
        name="events.public_case_drop",
    ),
    path(
        "case-drop/<str:token>/confirm",
        case_drop_proof.public_case_drop_confirm_view,
        name="events.public_case_drop_confirm",
    ),
]
