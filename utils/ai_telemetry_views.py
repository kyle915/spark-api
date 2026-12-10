"""Admin-only REST endpoint for Spark AI spend & telemetry rollups (24h / 7d / 30d).

Mounted at ``GET /api/admin/ai-telemetry?hours=24|168|720``.
Strictly gated to Ignite platform admins (:func:`user_grants_ignite_admin`).
"""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from tenants.brand_kit_studio import _authenticated_user
from utils.ai_telemetry import get_ai_telemetry_snapshot
from utils.graphql.permissions import user_grants_ignite_admin


@csrf_exempt
@require_GET
def admin_ai_telemetry_view(request: HttpRequest) -> JsonResponse:
    """Return rolling 24h / 7d / 30d AI spend, cache, and per-feature/model/brand rows."""
    user = _authenticated_user(request)
    if user is None:
        resp = JsonResponse(
            {
                "ok": False,
                "error": "authentication_required",
                "message": "Sign in required.",
            },
            status=401,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    if not user_grants_ignite_admin(user):
        resp = JsonResponse(
            {
                "ok": False,
                "error": "forbidden",
                "message": "Ignite admin access required.",
            },
            status=403,
        )
        resp["Cache-Control"] = "no-store"
        return resp

    raw_hours = (request.GET.get("hours") or "24").strip()
    try:
        hours = int(raw_hours)
    except (TypeError, ValueError):
        hours = 24
    hours = max(1, min(720, hours))

    snapshot = get_ai_telemetry_snapshot(hours=hours)
    resp = JsonResponse({"ok": True, "telemetry": snapshot})
    resp["Cache-Control"] = "private, no-store"
    return resp
