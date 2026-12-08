"""URL patterns for authenticated read-only BI CSV feeds (``/api/exports/v1/``)."""

from django.urls import path

from recaps import bi_export_views

urlpatterns = [
    path(
        "<str:dataset>.csv",
        bi_export_views.bi_csv_export_view,
        name="recaps.bi_csv_export",
    ),
]
