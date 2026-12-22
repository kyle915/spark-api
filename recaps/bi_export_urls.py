"""URL patterns for authenticated read-only BI CSV feeds (``/api/exports/v1/``)."""

from django.urls import path

from recaps import bi_export_views

urlpatterns = [
    path(
        "recaps.xlsx",
        bi_export_views.bi_recaps_xlsx_export_view,
        name="recaps.bi_recaps_xlsx_export",
    ),
    path(
        "<str:dataset>.csv",
        bi_export_views.bi_csv_export_view,
        name="recaps.bi_csv_export",
    ),
]
