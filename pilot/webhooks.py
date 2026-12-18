"""Outbound HTTPS Webhooks (recap.approved, request.created, shelf.oos_detected).

Security & reliability invariants:
- Strictly tenant-scoped management (brand admins / Ignite staff).
- Strict HTTPS-only + SSRF protection rejecting localhost, private RFC1918,
  loopback, link-local, and cloud metadata endpoints.
- HMAC-SHA256 signing via ``X-Spark-Signature: t=<unix_ts>,v1=<hex_sig>``.
- Buyer-safe payloads only: never includes BA pay, internal staff notes, or PII.
- Production event dispatch runs asynchronously on a daemon thread with short
  timeouts so a slow or failing webhook never delays or breaks Spark mutations.
"""

from __future__ import annotations

import hashlib
import hmac
import html as html_lib
import ipaddress
import logging
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from django.db.models import Case, F, Value, When
from django.utils import timezone

from pilot.models import WebhookDelivery, WebhookEndpoint
from pilot.permissions import ResolvedWorkspaceAccess, log_workspace_audit

logger = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_SECONDS = 5.0
MAX_RESPONSE_EXCERPT = 280
MAX_ENDPOINTS_PER_TENANT = 15
AUTO_PAUSE_FAILURE_THRESHOLD = 10
WEBHOOK_RETRY_DELAYS_SECONDS: tuple[int, ...] = (30, 120, 600)

SUPPORTED_WEBHOOK_EVENTS: tuple[dict[str, str], ...] = (
    {
        "event": WebhookEndpoint.EVENT_RECAP_APPROVED,
        "label": "Recap Approved",
        "description": "Fires whenever a field activation recap is approved for client reporting.",
    },
    {
        "event": WebhookEndpoint.EVENT_REQUEST_CREATED,
        "label": "Request Created",
        "description": "Fires when a new activation request is created via Spark or an express form.",
    },
    {
        "event": WebhookEndpoint.EVENT_SHELF_OOS_DETECTED,
        "label": "Shelf Out-of-Stock Detected",
        "description": "Fires when a shelf photo audit or correction flags product not found or an OOS gap.",
    },
    {
        "event": WebhookEndpoint.EVENT_EVENT_COMPLETED,
        "label": "Activation Completed",
        "description": "Fires when a store demo or field activation finishes and its approved recap lands.",
    },
    {
        "event": WebhookEndpoint.EVENT_SHIFT_NOSHOW,
        "label": "Shift No-Show Alert",
        "description": "Fires when an upcoming shift triggers a no-show or unconfirmed backup cascade.",
    },
    {
        "event": WebhookEndpoint.EVENT_INVOICE_SENT,
        "label": "Invoice Sent",
        "description": "Fires when a client invoice is marked sent and issued for payment.",
    },
    {
        "event": WebhookEndpoint.EVENT_CASE_DROP_DELIVERED,
        "label": "Case Drop Delivered",
        "description": "Fires when a QR delivery proof is submitted for a sample case drop.",
    },
    {
        "event": WebhookEndpoint.EVENT_POS_IMPORT_COMPLETED,
        "label": "POS Import Completed",
        "description": "Fires after a manual or automated retailer POS CSV import finishes processing.",
    },
    {
        "event": "buyer.inquiry_received",
        "label": "Buyer Inquiry Received",
        "description": "Fires when a retail buyer submits an inquiry from a shared Buyer Proof Pack or Live Program link.",
    },
    {
        "event": "inventory.low_stock_72h",
        "label": "72-Hour Pre-Shift Low-Stock Alert",
        "description": "Fires when an upcoming activation within 72 hours faces a low-stock or out-of-stock risk.",
    },
    {
        "event": "staffing.request_created",
        "label": "Ignite Staffing Request Submitted",
        "description": "Fires when a brand workspace submits an Ignite staffing overflow request.",
    },
    {
        "event": "rebate.budget_threshold",
        "label": "Rebate Campaign Budget Alert",
        "description": "Fires when a consumer rebate campaign crosses a configured budget threshold.",
    },
    {
        "event": "recap.client_feedback",
        "label": "Client Recap Feedback Posted",
        "description": "Fires when a client posts feedback or sign-off notes on an activation recap.",
    },
    {
        "event": "brand_kit.proposal_submitted",
        "label": "Brand Kit Update Proposal",
        "description": "Fires when a workspace submits a Brand Kit update proposal for review.",
    },
)
SUPPORTED_EVENT_SET = {item["event"] for item in SUPPORTED_WEBHOOK_EVENTS}

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "169.254.169.254",
    }
)


def generate_webhook_secret() -> str:
    return f"whsec_{secrets.token_hex(24)}"


def mask_webhook_secret(secret: str) -> str:
    raw = secret or ""
    if len(raw) <= 12:
        return "whsec_••••••••"
    return f"{raw[:10]}••••••••{raw[-4:]}"


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return not (mapped.is_global and not mapped.is_multicast)
    return not (ip.is_global and not ip.is_multicast)


def validate_webhook_url(raw_url: str, *, resolve_dns: bool = False) -> str:
    """Validate that a webhook target is a public HTTPS endpoint (SSRF-safe)."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("Webhook URL is required.")
    if len(url) > 500:
        raise ValueError("Webhook URL must be 500 characters or fewer.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Webhook URL must use HTTPS (https://...).")
    if parsed.username or parsed.password:
        raise ValueError("Webhook URL cannot contain embedded credentials.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        raise ValueError("Webhook URL must point to a valid public hostname.")
    if host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Private, loopback, or metadata hosts are not allowed.")

    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
        if _is_disallowed_ip(host):
            raise ValueError("Private or reserved IP addresses are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Could not resolve webhook host {host!r}: {exc}") from exc
        for info in infos:
            addr = info[4][0]
            if _is_disallowed_ip(addr):
                raise ValueError(
                    "Webhook destination resolves to a private or reserved network address."
                )
    return url


def normalize_webhook_events(events: list[str] | tuple[str, ...]) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for raw in events or []:
        ev = str(raw or "").strip()
        if ev not in SUPPORTED_EVENT_SET:
            raise ValueError(f"Unsupported webhook event: {ev!r}")
        if ev not in seen:
            seen.add(ev)
            clean.append(ev)
    if not clean:
        raise ValueError("Select at least one webhook event to subscribe to.")
    return clean


def sign_webhook_payload(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Compute Stripe-style ``t=<ts>,v1=<hmac_sha256>`` signature header."""
    signed_input = f"{int(timestamp)}.".encode("utf-8") + raw_body
    digest = hmac.new(
        secret.encode("utf-8"),
        signed_input,
        hashlib.sha256,
    ).hexdigest()
    return f"t={int(timestamp)},v1={digest}"


def verify_webhook_signature(
    secret: str,
    signature_header: str,
    raw_body: bytes,
    *,
    tolerance_seconds: int = 300,
    now_ts: int | None = None,
) -> bool:
    """Verify an ``X-Spark-Signature`` header (used in docs and unit tests)."""
    parts = dict(
        kv.split("=", 1) for kv in (signature_header or "").split(",") if "=" in kv
    )
    try:
        ts = int(parts["t"])
        sig = parts["v1"]
    except (KeyError, ValueError):
        return False
    ref = int(now_ts if now_ts is not None else time.time())
    if abs(ref - ts) > tolerance_seconds:
        return False
    expected = sign_webhook_payload(secret, ts, raw_body).split("v1=", 1)[1]
    return hmac.compare_digest(expected, sig)


def list_webhook_endpoints(access: ResolvedWorkspaceAccess) -> list[WebhookEndpoint]:
    return list(
        WebhookEndpoint.objects.filter(tenant=access.tenant)
        .prefetch_related("deliveries")
        .order_by("-created_at", "-id")
    )


def _require_webhook_admin(access: ResolvedWorkspaceAccess) -> None:
    if not (access.is_brand_admin or access.can_manage_pos):
        raise PermissionError(
            "Only brand administrators can manage outbound webhooks."
        )


def create_webhook_endpoint(
    access: ResolvedWorkspaceAccess,
    *,
    name: str,
    url: str,
    events: list[str],
    description: str = "",
) -> tuple[WebhookEndpoint, str]:
    _require_webhook_admin(access)
    if WebhookEndpoint.objects.filter(tenant=access.tenant).count() >= MAX_ENDPOINTS_PER_TENANT:
        raise ValueError(
            f"Maximum of {MAX_ENDPOINTS_PER_TENANT} webhook endpoints per workspace reached."
        )
    clean_name = (name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Webhook name is required.")
    clean_url = validate_webhook_url(url)
    clean_events = normalize_webhook_events(events)
    secret = generate_webhook_secret()

    endpoint = WebhookEndpoint.objects.create(
        tenant=access.tenant,
        name=clean_name,
        url=clean_url,
        description=(description or "").strip()[:240],
        events=clean_events,
        signing_secret=secret,
        is_active=True,
        created_by=access.user if getattr(access.user, "pk", None) else None,
    )
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="integrations",
        action="webhook.created",
        summary=f"Created webhook endpoint '{endpoint.name}' ({', '.join(clean_events)}).",
        metadata={"endpoint_uuid": str(endpoint.uuid), "url": clean_url},
    )
    return endpoint, secret


def update_webhook_endpoint(
    access: ResolvedWorkspaceAccess,
    *,
    endpoint_uuid: str,
    name: str | None = None,
    url: str | None = None,
    events: list[str] | None = None,
    description: str | None = None,
    is_active: bool | None = None,
) -> WebhookEndpoint:
    _require_webhook_admin(access)
    endpoint = WebhookEndpoint.objects.filter(
        tenant=access.tenant, uuid=endpoint_uuid
    ).first()
    if endpoint is None:
        raise ValueError("Webhook endpoint not found.")

    if name is not None:
        clean_name = name.strip()[:120]
        if not clean_name:
            raise ValueError("Webhook name cannot be empty.")
        endpoint.name = clean_name
    if url is not None:
        endpoint.url = validate_webhook_url(url)
    if events is not None:
        endpoint.events = normalize_webhook_events(events)
    if description is not None:
        endpoint.description = description.strip()[:240]
    if is_active is not None:
        endpoint.is_active = bool(is_active)
        if endpoint.is_active:
            endpoint.consecutive_failures = 0
    endpoint.save()
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="integrations",
        action="webhook.updated",
        summary=f"Updated webhook endpoint '{endpoint.name}'.",
        metadata={"endpoint_uuid": str(endpoint.uuid), "is_active": endpoint.is_active},
    )
    return endpoint


def rotate_webhook_secret(
    access: ResolvedWorkspaceAccess,
    *,
    endpoint_uuid: str,
) -> tuple[WebhookEndpoint, str]:
    _require_webhook_admin(access)
    endpoint = WebhookEndpoint.objects.filter(
        tenant=access.tenant, uuid=endpoint_uuid
    ).first()
    if endpoint is None:
        raise ValueError("Webhook endpoint not found.")
    new_secret = generate_webhook_secret()
    endpoint.signing_secret = new_secret
    endpoint.save(update_fields=["signing_secret", "updated_at"])
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="integrations",
        action="webhook.secret_rotated",
        summary=f"Rotated signing secret for webhook '{endpoint.name}'.",
        metadata={"endpoint_uuid": str(endpoint.uuid)},
    )
    return endpoint, new_secret


def delete_webhook_endpoint(
    access: ResolvedWorkspaceAccess,
    *,
    endpoint_uuid: str,
) -> bool:
    _require_webhook_admin(access)
    endpoint = WebhookEndpoint.objects.filter(
        tenant=access.tenant, uuid=endpoint_uuid
    ).first()
    if endpoint is None:
        return False
    name = endpoint.name
    endpoint.delete()
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="integrations",
        action="webhook.deleted",
        summary=f"Deleted webhook endpoint '{name}'.",
        metadata={"endpoint_uuid": str(endpoint_uuid)},
    )
    return True


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 3xx redirects to prevent SSRF redirect bypasses."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Redirects are not permitted for webhook deliveries",
            headers,
            fp,
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler)


def _is_retryable_failure(http_status: int | None, error_message: str) -> bool:
    """Retry transient network/5xx/429 errors; never retry permanent 4xx or SSRF blocks."""
    if http_status is None:
        lower = (error_message or "").lower()
        if any(
            tok in lower
            for tok in ("private", "loopback", "metadata", "https", "blocked", "redirect")
        ):
            return False
        return True
    return http_status == 429 or http_status >= 500


def _notify_webhook_auto_paused(endpoint: WebhookEndpoint) -> None:
    """Best-effort alert email to endpoint creator / ops when an endpoint auto-pauses."""
    try:
        from django.conf import settings
        from utils.mailer import Envelope, Mailer

        recipients: list[str] = []
        creator_email = (
            getattr(getattr(endpoint, "created_by", None), "email", "") or ""
        ).strip()
        if creator_email and "@" in creator_email:
            recipients.append(creator_email)
        for addr in getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", []) or []:
            clean = (addr or "").strip()
            if clean and "@" in clean and clean.lower() not in {r.lower() for r in recipients}:
                recipients.append(clean)
        if not recipients:
            return

        brand = str(getattr(endpoint.tenant, "name", None) or "Spark")
        safe_subject_name = (
            str(endpoint.name or "").replace("\r", " ").replace("\n", " ").strip()
        )
        subject = (
            f"[Spark Webhooks] Endpoint auto-paused after "
            f"{endpoint.consecutive_failures} failures: {safe_subject_name}"
        )
        html_body = (
            "<p><strong>Webhook endpoint paused automatically</strong></p>"
            f"<p><strong>Brand:</strong> {html_lib.escape(brand)}<br/>"
            f"<strong>Endpoint:</strong> {html_lib.escape(str(endpoint.name or ''))}<br/>"
            f"<strong>URL:</strong> {html_lib.escape(str(endpoint.url or ''))}<br/>"
            f"<strong>Consecutive failures:</strong> {html_lib.escape(str(endpoint.consecutive_failures))}<br/>"
            f"<strong>Last HTTP status:</strong> {html_lib.escape(str(endpoint.last_status_code or 'Network / timeout'))}</p>"
            "<p>Check your receiver logs, fix the destination, and re-enable the endpoint in Spark AI Connector &amp; Webhooks (you can replay failed deliveries directly from the delivery log).</p>"
        )

        class _WebhookPauseMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(subject=subject, html=html_body, to_emails=recipients)

        _WebhookPauseMailer().send()
    except Exception:  # noqa: BLE001
        logger.warning("webhook auto-pause email skipped endpoint=%s", endpoint.uuid, exc_info=True)


def _deliver_once(
    endpoint: WebhookEndpoint,
    *,
    event_type: str,
    data: dict[str, Any],
    attempt: int = 1,
    event_id: str | None = None,
    schedule_retries: bool = False,
) -> WebhookDelivery:
    event_id = (event_id or "").strip() or f"evt_{secrets.token_hex(12)}"
    ts = int(time.time())
    envelope = {
        "id": event_id,
        "event": event_type,
        "createdAt": timezone.now().isoformat(),
        "tenantUuid": str(endpoint.tenant.uuid),
        "tenantName": endpoint.tenant.name or "",
        "attempt": int(attempt),
        "data": data,
    }
    from pilot.webhook_cards import format_wire_payload

    raw_body = format_wire_payload(endpoint.url, envelope)
    signature = sign_webhook_payload(endpoint.signing_secret, ts, raw_body)

    status = WebhookDelivery.STATUS_FAILED
    http_status: int | None = None
    response_excerpt = ""
    error_message = ""
    t0 = time.monotonic()

    try:
        # Re-validate destination with live DNS resolution to defeat DNS rebinding SSRF.
        validate_webhook_url(endpoint.url, resolve_dns=True)
        req = urllib.request.Request(
            endpoint.url,
            data=raw_body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Spark-Webhooks/1.0",
                "X-Spark-Event": event_type,
                "X-Spark-Delivery": event_id,
                "X-Spark-Attempt": str(int(attempt)),
                "X-Spark-Timestamp": str(ts),
                "X-Spark-Signature": signature,
            },
        )
        with _NO_REDIRECT_OPENER.open(req, timeout=WEBHOOK_TIMEOUT_SECONDS) as resp:
            http_status = int(getattr(resp, "status", 200) or 200)
            body_preview = resp.read(MAX_RESPONSE_EXCERPT).decode("utf-8", errors="replace")
            response_excerpt = body_preview.strip()[:MAX_RESPONSE_EXCERPT]
            if 200 <= http_status < 300:
                status = WebhookDelivery.STATUS_DELIVERED
            else:
                error_message = f"HTTP {http_status}"
    except urllib.error.HTTPError as exc:
        http_status = int(exc.code)
        try:
            response_excerpt = (
                exc.read(MAX_RESPONSE_EXCERPT).decode("utf-8", errors="replace").strip()
            )
        except Exception:  # noqa: BLE001
            response_excerpt = ""
        error_message = f"HTTP {http_status}: {exc.reason}"[:300]
    except Exception as exc:  # noqa: BLE001
        error_message = str(exc)[:300]

    duration_ms = max(1, int((time.monotonic() - t0) * 1000))
    delivery = WebhookDelivery.objects.create(
        endpoint=endpoint,
        tenant=endpoint.tenant,
        event_type=event_type,
        event_id=event_id,
        payload=envelope,
        status=status,
        http_status=http_status,
        duration_ms=duration_ms,
        response_excerpt=response_excerpt[:300],
        error_message=error_message[:300],
    )

    now = timezone.now()
    auto_paused = False
    if status == WebhookDelivery.STATUS_DELIVERED:
        WebhookEndpoint.objects.filter(pk=endpoint.pk).update(
            last_delivery_at=now,
            last_status_code=http_status,
            consecutive_failures=0,
            updated_at=now,
        )
        endpoint.last_delivery_at = now
        endpoint.last_status_code = http_status
        endpoint.consecutive_failures = 0
        endpoint.updated_at = now
    else:
        # Atomic SQL increment capped at 999 prevents lost updates across
        # concurrent retry deliveries.
        WebhookEndpoint.objects.filter(pk=endpoint.pk).update(
            last_delivery_at=now,
            last_status_code=http_status,
            consecutive_failures=Case(
                When(consecutive_failures__gte=999, then=Value(999)),
                default=F("consecutive_failures") + 1,
            ),
            updated_at=now,
        )
        endpoint.refresh_from_db(
            fields=[
                "last_delivery_at",
                "last_status_code",
                "consecutive_failures",
                "is_active",
                "updated_at",
            ]
        )
        if (
            endpoint.is_active
            and event_type != "webhook.test"
            and endpoint.consecutive_failures >= AUTO_PAUSE_FAILURE_THRESHOLD
        ):
            paused_rows = WebhookEndpoint.objects.filter(
                pk=endpoint.pk,
                is_active=True,
                consecutive_failures__gte=AUTO_PAUSE_FAILURE_THRESHOLD,
            ).update(is_active=False, updated_at=now)
            if paused_rows:
                endpoint.is_active = False
                auto_paused = True

    if auto_paused:
        log_workspace_audit(
            tenant=endpoint.tenant,
            actor=None,
            category="webhooks",
            action="webhook_endpoint_auto_paused",
            target_type="WebhookEndpoint",
            target_id=str(endpoint.uuid),
            summary=(
                f"Auto-paused webhook endpoint '{endpoint.name}' after "
                f"{endpoint.consecutive_failures} consecutive delivery failures."
            ),
            metadata={
                "endpoint_uuid": str(endpoint.uuid),
                "consecutive_failures": endpoint.consecutive_failures,
                "last_status_code": http_status,
            },
        )
        _notify_webhook_auto_paused(endpoint)
    elif (
        schedule_retries
        and status == WebhookDelivery.STATUS_FAILED
        and endpoint.is_active
        and event_type != "webhook.test"
        and _is_retryable_failure(http_status, error_message)
        and attempt <= len(WEBHOOK_RETRY_DELAYS_SECONDS)
    ):
        delay = WEBHOOK_RETRY_DELAYS_SECONDS[attempt - 1]
        try:
            from utils import cloud_tasks

            cloud_tasks.enqueue(
                "/api/tasks/webhook-deliver",
                {
                    "endpoint_uuid": str(endpoint.uuid),
                    "event_type": event_type,
                    "data": data,
                    "event_id": event_id,
                    "attempt": int(attempt) + 1,
                },
                schedule_delay_seconds=delay,
            )
        except Exception:  # noqa: BLE001
            logger.debug("webhook retry schedule skipped endpoint=%s", endpoint.uuid)
    return delivery


def deliver_webhook_task_payload(
    *,
    endpoint_uuid: str,
    event_type: str,
    data: dict[str, Any],
    attempt: int = 1,
    event_id: str | None = None,
) -> WebhookDelivery | None:
    """Execute one Cloud Tasks webhook delivery with exponential backoff retries."""
    endpoint = (
        WebhookEndpoint.objects.select_related("tenant", "created_by")
        .filter(uuid=endpoint_uuid, is_active=True)
        .first()
    )
    if endpoint is None:
        return None
    if event_type != "webhook.test" and event_type not in (endpoint.events or []):
        return None
    return _deliver_once(
        endpoint,
        event_type=event_type,
        data=data if isinstance(data, dict) else {},
        attempt=max(1, int(attempt or 1)),
        event_id=event_id,
        schedule_retries=True,
    )


def replay_webhook_delivery(
    access: ResolvedWorkspaceAccess,
    *,
    delivery_uuid: str,
) -> WebhookDelivery:
    """Re-send a previously logged webhook delivery synchronously and log the new attempt."""
    _require_webhook_admin(access)
    prior = (
        WebhookDelivery.objects.select_related("endpoint", "endpoint__tenant", "endpoint__created_by")
        .filter(tenant=access.tenant, uuid=delivery_uuid)
        .first()
    )
    if prior is None:
        raise ValueError("Webhook delivery not found.")
    endpoint = prior.endpoint
    stored_payload = prior.payload if isinstance(prior.payload, dict) else {}
    stored_data = stored_payload.get("data")
    if not isinstance(stored_data, dict):
        stored_data = {}
    replayed = _deliver_once(
        endpoint,
        event_type=prior.event_type,
        data=stored_data,
        attempt=1,
        event_id=f"evt_{secrets.token_hex(12)}",
        schedule_retries=False,
    )
    log_workspace_audit(
        tenant=access.tenant,
        actor=access.user,
        category="webhooks",
        action="webhook_delivery_replayed",
        target_type="WebhookDelivery",
        target_id=str(replayed.uuid),
        summary=f"Replayed {prior.event_type} webhook to '{endpoint.name}' ({replayed.status}).",
        metadata={
            "source_delivery_uuid": str(prior.uuid),
            "replayed_delivery_uuid": str(replayed.uuid),
            "http_status": replayed.http_status,
        },
    )
    return replayed


def send_test_webhook(
    access: ResolvedWorkspaceAccess,
    *,
    endpoint_uuid: str,
) -> WebhookDelivery:
    """Send a synchronous ``webhook.test`` ping and return the logged delivery."""
    _require_webhook_admin(access)
    endpoint = (
        WebhookEndpoint.objects.select_related("tenant")
        .filter(tenant=access.tenant, uuid=endpoint_uuid)
        .first()
    )
    if endpoint is None:
        raise ValueError("Webhook endpoint not found.")
    sample_event = (endpoint.events or [WebhookEndpoint.EVENT_RECAP_APPROVED])[0]
    return _deliver_once(
        endpoint,
        event_type="webhook.test",
        data={
            "message": "Test delivery from Spark Webhooks.",
            "sampleSubscribedEvent": sample_event,
            "endpointName": endpoint.name,
        },
    )


def dispatch_webhook_event(
    *,
    tenant_id: int | None,
    event_type: str,
    data: dict[str, Any],
    sync: bool = False,
) -> int:
    """Fire an outbound webhook event to every active subscribed endpoint for ``tenant_id``.

    Uses Cloud Tasks (``/api/tasks/webhook-deliver``) when configured so Cloud Run
    ``min-instances=0`` CPU throttling never cuts off deliveries; falls back to a
    daemon thread in local dev or when Cloud Tasks is disabled.
    """
    if not tenant_id or event_type not in SUPPORTED_EVENT_SET:
        return 0
    try:
        endpoints = list(
            WebhookEndpoint.objects.select_related("tenant", "created_by").filter(
                tenant_id=tenant_id, is_active=True
            )
        )
    except Exception:  # noqa: BLE001
        logger.debug("webhook lookup skipped tenant=%s event=%s", tenant_id, event_type)
        return 0

    matching = [ep for ep in endpoints if event_type in (ep.events or [])]
    if not matching:
        return 0

    if sync:
        for ep in matching:
            try:
                _deliver_once(ep, event_type=event_type, data=data)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "webhook delivery failed endpoint=%s event=%s", ep.uuid, event_type
                )
        return len(matching)

    fallback_eps: list[WebhookEndpoint] = []
    try:
        from utils import cloud_tasks

        for ep in matching:
            ev_id = f"evt_{secrets.token_hex(12)}"
            enqueued = cloud_tasks.enqueue(
                "/api/tasks/webhook-deliver",
                {
                    "endpoint_uuid": str(ep.uuid),
                    "event_type": event_type,
                    "data": data,
                    "event_id": ev_id,
                    "attempt": 1,
                },
            )
            if not enqueued:
                fallback_eps.append(ep)
    except Exception:  # noqa: BLE001
        fallback_eps = list(matching)

    if fallback_eps:
        def _run_fallback() -> None:
            from utils.db import close_thread_connections

            close_thread_connections()
            try:
                for ep in fallback_eps:
                    try:
                        _deliver_once(
                            ep,
                            event_type=event_type,
                            data=data,
                            schedule_retries=False,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "webhook delivery failed endpoint=%s event=%s",
                            ep.uuid,
                            event_type,
                        )
            finally:
                close_thread_connections()

        threading.Thread(
            target=_run_fallback,
            name=f"spark-webhook-{event_type}",
            daemon=True,
        ).start()
    return len(matching)
