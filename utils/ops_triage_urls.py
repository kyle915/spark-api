from django.urls import path

from .ops_triage_views import admin_ops_triage_view

urlpatterns = [
    path("", admin_ops_triage_view, name="admin-ops-triage"),
]
