from django.urls import path

from .ai_telemetry_views import (
    admin_ai_ping_view,
    admin_ai_telemetry_view,
    admin_requeue_receipts_view,
)

urlpatterns = [
    path("", admin_ai_telemetry_view, name="admin-ai-telemetry"),
    path("ping", admin_ai_ping_view, name="admin-ai-telemetry-ping"),
    path("ping/", admin_ai_ping_view, name="admin-ai-telemetry-ping-slash"),
    path(
        "requeue-receipts",
        admin_requeue_receipts_view,
        name="admin-ai-telemetry-requeue-receipts",
    ),
]
