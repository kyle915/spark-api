"""Public (no-JWT) URL patterns for campaign reports and shared recaps.

Mounted under the ``/api/public/`` prefix in ``config/urls.py`` — the same
token-authenticated, cookie-free surface as the events approval flow and
the receipts upload flow.

Campaign report (``reports.campaign.v1`` token):

* GET /api/public/report/<token>        → report JSON
* GET /api/public/report/<token>/pdf    → branded report PDF

Shared recap (``recaps.share.v1`` token) — both paths must hit
``share_views``, not the campaign-report placeholders:

* GET /api/public/recap/<token>         → recap JSON
* GET /api/public/recap/<token>/pdf     → branded recap PDF
"""

from django.urls import path

from recaps import program_views, public_share_extras, report_views, share_views

urlpatterns = [
    path(
        "store-dossier/<str:token>/inquiry",
        public_share_extras.public_store_dossier_inquiry_view,
        name="recaps.public_store_dossier_inquiry",
    ),
    path(
        "store-dossier/<str:token>",
        public_share_extras.public_store_dossier_view,
        name="recaps.public_store_dossier",
    ),
    path(
        "photo-album/<str:token>",
        public_share_extras.public_photo_album_view,
        name="recaps.public_photo_album",
    ),
    path(
        "program/<str:token>/inquiry",
        program_views.public_program_inquiry_view,
        name="recaps.public_program_inquiry",
    ),
    path(
        "program/<str:token>",
        program_views.public_program_view,
        name="recaps.public_program",
    ),
    # NOTE: subpath routes (`/pdf`, `/inquiry`, `/view`, `/signoff`, `/comments`)
    # are registered FIRST so they win the match — a bare `<str:token>` would
    # otherwise greedily swallow them.
    path(
        "report/<str:token>/inquiry",
        report_views.public_report_inquiry_view,
        name="recaps.public_report_inquiry",
    ),
    path(
        "report/<str:token>/pdf",
        report_views.public_report_pdf_view,
        name="recaps.public_report_pdf",
    ),
    path(
        "report/<str:token>",
        report_views.public_report_view,
        name="recaps.public_report",
    ),
    path(
        "recap/<str:token>/inquiry",
        share_views.public_recap_inquiry_view,
        name="recaps.public_recap_inquiry",
    ),
    path(
        "recap/<str:token>/view",
        share_views.public_recap_view_beacon,
        name="recaps.public_recap_view",
    ),
    path(
        "recap/<str:token>/pdf",
        share_views.public_recap_pdf_view,
        name="recaps.public_recap_pdf",
    ),
    path(
        "recap/<str:token>/signoff",
        share_views.public_recap_signoff_view,
        name="recaps.public_recap_signoff",
    ),
    path(
        "recap/<str:token>/comments",
        share_views.public_recap_comment_view,
        name="recaps.public_recap_comment",
    ),
    path(
        "recap/<str:token>",
        share_views.public_recap_view,
        name="recaps.public_recap",
    ),
]
