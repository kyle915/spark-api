"""Admin-only REST endpoints for Spark AI spend rollups & live provider diagnostics.

Mounted at:
* ``GET  /api/admin/ai-telemetry?hours=24|168|720`` — rolling spend/cache telemetry.
* ``POST /api/admin/ai-telemetry/ping`` — live 1-token smoke test against OpenAI
  (frontier reasoning + fast tiers) and Anthropic Claude (when configured) so
  Ignite admins can verify live credentials, model access, and billing from
  ``/settings`` without SSH or Cloud Run log diving.

Strictly gated to Ignite platform admins (:func:`user_grants_ignite_admin`).
"""

from __future__ import annotations

import concurrent.futures
import time
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from tenants.brand_kit_studio import _authenticated_user
from utils import ai_text, anthropic_text
from utils.ai_telemetry import get_ai_telemetry_snapshot, record_ai_usage
from utils.graphql.permissions import user_grants_ignite_admin

_PING_TIMEOUT_SECONDS = 15.0


def _mask_key(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if len(clean) <= 10:
        return "••••"
    return f"{clean[:6]}…{clean[-4:]}"


def _probe_openai_model(
    requested_model: str,
    *,
    tier_label: str,
    small: bool,
    fallback_model: str | None = None,
) -> dict[str, Any]:
    api_key = (getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    key_hint = _mask_key(api_key)
    if not api_key:
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": False,
            "ok": False,
            "status": "unconfigured",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": "",
            "error": "OPENAI_API_KEY is not set.",
        }

    def _attempt(model_name: str) -> dict[str, Any]:
        effort = ai_text._resolve_model_effort(
            model_name, explicit_effort="none" if small else "low", small=small
        )
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_completion_tokens": 64 if effort == "none" else 512,
            "store": False,
        }
        if effort and ai_text._supports_reasoning_effort(model_name):
            payload["reasoning_effort"] = effort
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        t0 = time.perf_counter()
        body = ai_text._post_json(
            ai_text.OPENAI_CHAT_COMPLETIONS_URL,
            payload,
            headers,
            timeout=_PING_TIMEOUT_SECONDS,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = ai_text._extract_usage_details(body)
        resolved = str(body.get("model") or model_name)
        record_ai_usage(
            kind="diagnostic_ping",
            model=model_name,
            input_tokens=usage["prompt_tokens"],
            cached_tokens=usage["cached_tokens"],
            output_tokens=usage["completion_tokens"],
            reasoning_tokens=usage["reasoning_tokens"],
            latency_ms=latency_ms,
        )
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": True,
            "ok": True,
            "status": "ok",
            "requestedModel": requested_model,
            "resolvedModel": resolved,
            "latencyMs": latency_ms,
            "promptTokens": usage["prompt_tokens"],
            "completionTokens": usage["completion_tokens"],
            "keyHint": key_hint,
            "error": None,
        }

    try:
        return _attempt(requested_model)
    except ai_text.AiUnavailable as primary_exc:
        primary_err = str(primary_exc)
        if (
            fallback_model
            and fallback_model != requested_model
            and getattr(primary_exc, "allow_fallback", True)
        ):
            try:
                fb_res = _attempt(fallback_model)
                fb_res["status"] = "fallback"
                fb_res["error"] = f"{requested_model} unavailable ({primary_err}); fell back to {fallback_model}."
                return fb_res
            except ai_text.AiUnavailable:
                pass
        return {
            "provider": "openai",
            "tier": tier_label,
            "configured": True,
            "ok": False,
            "status": "error",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": key_hint,
            "error": primary_err,
        }


def _probe_anthropic_model(requested_model: str) -> dict[str, Any]:
    api_key = anthropic_text.anthropic_api_key()
    key_hint = _mask_key(api_key)
    if not api_key:
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": False,
            "ok": False,
            "status": "standby",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": 0,
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": "",
            "error": None,
        }

    headers = {
        "x-api-key": api_key,
        "anthropic-version": (
            getattr(settings, "ANTHROPIC_API_VERSION", anthropic_text.DEFAULT_ANTHROPIC_VERSION)
            or anthropic_text.DEFAULT_ANTHROPIC_VERSION
        ).strip(),
        "Content-Type": "application/json",
    }
    payload = {
        "model": requested_model,
        "max_tokens": 16,
        "messages": [{"role": "user", "content": "Reply with OK."}],
    }
    t0 = time.perf_counter()
    try:
        body = ai_text._post_json(
            anthropic_text.anthropic_messages_url(),
            payload,
            headers,
            timeout=_PING_TIMEOUT_SECONDS,
        )
        latency_ms = int((time.perf_counter() - t0) * 1000)
        usage = anthropic_text.extract_anthropic_usage(body)
        resolved = str(body.get("model") or requested_model)
        record_ai_usage(
            kind="diagnostic_ping",
            model=requested_model,
            input_tokens=usage["prompt_tokens"],
            cached_tokens=usage["cached_tokens"],
            output_tokens=usage["completion_tokens"],
            latency_ms=latency_ms,
        )
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": True,
            "ok": True,
            "status": "ok",
            "requestedModel": requested_model,
            "resolvedModel": resolved,
            "latencyMs": latency_ms,
            "promptTokens": usage["prompt_tokens"],
            "completionTokens": usage["completion_tokens"],
            "keyHint": key_hint,
            "error": None,
        }
    except ai_text.AiUnavailable as exc:
        return {
            "provider": "anthropic",
            "tier": "prose_and_chat",
            "configured": True,
            "ok": False,
            "status": "error",
            "requestedModel": requested_model,
            "resolvedModel": None,
            "latencyMs": int((time.perf_counter() - t0) * 1000),
            "promptTokens": 0,
            "completionTokens": 0,
            "keyHint": key_hint,
            "error": str(exc),
        }


def run_live_ai_diagnostics() -> dict[str, Any]:
    """Run lightweight parallel live probes against OpenAI (frontier + fast) & Claude."""
    reasoning_model = ai_text._reasoning_model()
    fast_model = ai_text._configured_model()
    claude_model = (
        getattr(settings, "ANTHROPIC_MODEL", anthropic_text.DEFAULT_ANTHROPIC_MODEL)
        or anthropic_text.DEFAULT_ANTHROPIC_MODEL
    ).strip()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_reasoning = pool.submit(
            _probe_openai_model,
            reasoning_model,
            tier_label="frontier_reasoning",
            small=False,
            fallback_model="gpt-6.2-sol",
        )
        f_fast = pool.submit(
            _probe_openai_model,
            fast_model,
            tier_label="fast_extraction",
            small=True,
            fallback_model="gpt-4o-mini",
        )
        f_claude = pool.submit(_probe_anthropic_model, claude_model)
        probes = [f_reasoning.result(), f_fast.result(), f_claude.result()]

    return {
        "probes": probes,
        "providers": anthropic_text.provider_routing_summary(),
        "allConfiguredHealthy": all(
            p["ok"] for p in probes if p.get("configured")
        )
        and any(p.get("configured") for p in probes),
    }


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


@csrf_exempt
@require_POST
async def admin_ai_ping_view(request: HttpRequest) -> JsonResponse:
    """Run live OpenAI & Claude 1-token connectivity diagnostics (Ignite admin only)."""
    user = await sync_to_async(_authenticated_user, thread_sensitive=False)(request)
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

    is_admin = await sync_to_async(user_grants_ignite_admin, thread_sensitive=False)(user)
    if not is_admin:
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

    diagnostic = await sync_to_async(run_live_ai_diagnostics, thread_sensitive=False)()
    resp = JsonResponse({"ok": True, "diagnostic": diagnostic})
    resp["Cache-Control"] = "private, no-store"
    return resp
