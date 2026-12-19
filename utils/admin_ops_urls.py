from django.urls import path

from .admin_ops_views import (
    admin_field_markets_view,
    admin_system_ops_summary_view,
    admin_workspace_preview_view,
)

urlpatterns = [
    path("workspace-preview", admin_workspace_preview_view, name="admin-ops-workspace-preview"),
    path("workspace-preview/", admin_workspace_preview_view, name="admin-ops-workspace-preview-slash"),
    path("field-markets", admin_field_markets_view, name="admin-ops-field-markets"),
    path("field-markets/", admin_field_markets_view, name="admin-ops-field-markets-slash"),
    path("system-ops-summary", admin_system_ops_summary_view, name="admin-ops-system-summary"),
    path("system-ops-summary/", admin_system_ops_summary_view, name="admin-ops-system-summary-slash"),
]
