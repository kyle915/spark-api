"""Pilot & Self-Service Onboarding Lifecycle Monitor (zero DB migrations).

Evaluates three operational lifecycle signals across active workspaces:
1. ``BrandOnboardingProgress`` stalled >= 48h or >= 7d with zero requests,
   zero POS imports, and no Brand Kit configured.
2. ``BrandSubscription`` pilots whose ``pilot_ends_at`` falls within 14d, 7d,
   or 1d windows.
3. ``BrandSubscription`` records with ``last_payment_status == "failed"``.

Safe dry-run by default. When ``dry_run=False``, emits cache-throttled in-app
brand owner reminders (``PushNotification``) and a single ops summary email via
the house Resend ``Mailer`` (never raw SMTP).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import html as _html
import logging
from typing import Any

from django.db.models import Count
from django.utils import timezone

logger = logging.getLogger(__name__)

LIFECYCLE_AUDIT_CATEGORY = "pilot_lifecycle"

STALL_48H_HOURS = 48.0
STALL_7D_HOURS = 168.0
PILOT_1D_MAX_DAYS = 1.5
PILOT_7D_MAX_DAYS = 7.5
PILOT_14D_MAX_DAYS = 14.5

_THROTTLE_TTL_SECONDS: dict[str, int] = {
    "stalled_48h": 6 * 86400,
    "stalled_7d": 6 * 86400,
    "pilot_14d": 6 * 86400,
    "pilot_7d": 5 * 86400,
    "pilot_1d": 20 * 3600,
    "payment_failed": 20 * 3600,
}


def classify_onboarding_stall(
    created_at: datetime | None,
    now: datetime,
    *,
    requests_count: int,
    pos_imports_count: int,
    has_brand_kit: bool,
) -> str | None:
    """Return ``'stalled_7d'``, ``'stalled_48h'``, or ``None``."""
    if created_at is None:
        return None
    if requests_count > 0 or pos_imports_count > 0 or has_brand_kit:
        return None
    elapsed_hours = (now - created_at).total_seconds() / 3600.0
    if elapsed_hours >= STALL_7D_HOURS:
        return "stalled_7d"
    if elapsed_hours >= STALL_48H_HOURS:
        return "stalled_48h"
    return None


def classify_pilot_expiry(
    pilot_ends_at: datetime | None,
    now: datetime,
) -> str | None:
    """Return ``'pilot_1d'``, ``'pilot_7d'``, ``'pilot_14d'``, or ``None``."""
    if pilot_ends_at is None or pilot_ends_at <= now:
        return None
    days_left = (pilot_ends_at - now).total_seconds() / 86400.0
    if days_left <= PILOT_1D_MAX_DAYS:
        return "pilot_1d"
    if days_left <= PILOT_7D_MAX_DAYS:
        return "pilot_7d"
    if days_left <= PILOT_14D_MAX_DAYS:
        return "pilot_14d"
    return None


def _tenant_has_brand_kit(tenant) -> bool:
    if tenant is None:
        return False
    if (getattr(tenant, "ba_product_notes", "") or "").strip():
        return True
    if getattr(tenant, "shopper_faqs", None):
        return True
    if getattr(tenant, "target_msrp", None) is not None:
        return True
    return False


def _throttle_audit_action(category: str, bucket: str) -> str:
    return f"reminder_{category}_{bucket}"[:64]


def _try_acquire_throttle(
    category: str,
    tenant_id: int,
    bucket: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if this reminder has not been emitted recently.

    Uses DB-backed dedupe via ``WorkspaceAuditLog`` (surviving Cloud Run
    scale-to-zero restarts and multi-instance deployments, matching
    ``billing.email_service``), with a fast Django cache layer and fail-open
    fallback to cache if DB is unavailable in unit tests.
    """
    from django.core.cache import cache

    ttl = int(_THROTTLE_TTL_SECONDS.get(bucket, 86400))
    key = f"pilot:lifecycle:v1:{category}:{int(tenant_id)}:{bucket}"

    try:
        if cache.get(key):
            return False
    except Exception:  # noqa: BLE001
        pass

    ts = now or timezone.now()
    cutoff = ts - timedelta(seconds=ttl)
    action = _throttle_audit_action(category, bucket)

    try:
        from pilot.models import WorkspaceAuditLog

        already_emitted = WorkspaceAuditLog.objects.filter(
            tenant_id=int(tenant_id),
            category=LIFECYCLE_AUDIT_CATEGORY,
            action=action,
            target_type="Tenant",
            target_id=str(int(tenant_id)),
            created_at__gte=cutoff,
        ).exists()
        if already_emitted:
            try:
                cache.set(key, 1, timeout=ttl)
            except Exception:  # noqa: BLE001
                pass
            return False

        WorkspaceAuditLog.objects.create(
            tenant_id=int(tenant_id),
            category=LIFECYCLE_AUDIT_CATEGORY,
            action=action,
            target_type="Tenant",
            target_id=str(int(tenant_id)),
            summary=f"Pilot lifecycle reminder ({category}/{bucket}) for tenant #{int(tenant_id)}"[:500],
            metadata={
                "category": category,
                "bucket": bucket,
                "tenant_id": int(tenant_id),
                "ttl_seconds": ttl,
            },
        )
        try:
            cache.set(key, 1, timeout=ttl)
        except Exception:  # noqa: BLE001
            pass
        return True
    except Exception:  # noqa: BLE001 — fail open to cache fallback
        try:
            return bool(cache.add(key, 1, timeout=ttl))
        except Exception:  # noqa: BLE001
            return True


def _emit_brand_push(
    *,
    user_id: int | None,
    tenant_id: int,
    title: str,
    body: str,
    bucket: str,
    route: str,
) -> bool:
    if not user_id:
        return False
    try:
        from ambassadors.models import PushNotification

        PushNotification.objects.create(
            user_id=int(user_id),
            title=title[:255],
            body=body,
            kind="pilot_lifecycle_reminder",
            data={
                "kind": "pilot_lifecycle_reminder",
                "bucket": bucket,
                "tenant_id": tenant_id,
                "route": route,
            },
        )
        return True
    except Exception:  # noqa: BLE001
        logger.warning(
            "pilot lifecycle push failed tenant=%s user=%s bucket=%s",
            tenant_id,
            user_id,
            bucket,
            exc_info=True,
        )
        return False


def _send_ops_summary_email(lines: list[str]) -> bool:
    if not lines:
        return False
    try:
        from tenants.support import _resolve_ignite_recipients
        from utils.mailer import Envelope, Mailer

        recipients = _resolve_ignite_recipients()
        if not recipients:
            return False
        subject = f"[Spark] Pilot & onboarding lifecycle alerts ({len(lines)} item(s))"
        text_body = (
            "Daily pilot & onboarding lifecycle check flagged the following items:\n\n"
            + "\n".join(f"- {line}" for line in lines)
        )
        html_body = (
            '<pre style="font-family:inherit;white-space:pre-wrap;margin:0">'
            f"{_html.escape(text_body)}</pre>"
        )

        class _PilotLifecycleAlertMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=subject,
                    html=html_body,
                    to_emails=recipients,
                )

        _PilotLifecycleAlertMailer().send_now()
        return True
    except Exception:  # noqa: BLE001
        logger.warning("Pilot lifecycle ops alert email failed", exc_info=True)
        return False


def check_pilot_and_onboarding_lifecycle(
    *,
    dry_run: bool = True,
    tenant_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect stalled onboarding, expiring pilots, and failed subscription payments."""
    from events.models import Request
    from pilot.models import (
        BrandOnboardingProgress,
        BrandSubscription,
        RetailerSalesImport,
    )
    from tenants.models import ARCHIVED_NAME_PREFIX

    ts = now or timezone.now()

    # ── 1) Stalled BrandOnboardingProgress (48h / 7d) ──
    onb_qs = BrandOnboardingProgress.objects.select_related(
        "tenant", "owner"
    ).filter(completed_at__isnull=True)
    if tenant_id is not None:
        onb_qs = onb_qs.filter(tenant_id=int(tenant_id))
    else:
        onb_qs = onb_qs.exclude(tenant__name__istartswith=ARCHIVED_NAME_PREFIX)
    onb_rows = list(onb_qs.order_by("created_at")[:500])

    onb_tenant_ids = [r.tenant_id for r in onb_rows]
    req_counts: dict[int, int] = {}
    pos_counts: dict[int, int] = {}
    if onb_tenant_ids:
        for row in (
            Request.objects.filter(
                tenant_id__in=onb_tenant_ids, deleted_at__isnull=True
            )
            .values("tenant_id")
            .annotate(cnt=Count("id"))
        ):
            req_counts[int(row["tenant_id"])] = int(row["cnt"] or 0)
        for row in (
            RetailerSalesImport.objects.filter(tenant_id__in=onb_tenant_ids)
            .values("tenant_id")
            .annotate(cnt=Count("id"))
        ):
            pos_counts[int(row["tenant_id"])] = int(row["cnt"] or 0)

    stalled_onboarding: list[dict[str, Any]] = []
    for prog in onb_rows:
        tid = int(prog.tenant_id)
        bucket = classify_onboarding_stall(
            prog.created_at,
            ts,
            requests_count=req_counts.get(tid, 0),
            pos_imports_count=pos_counts.get(tid, 0),
            has_brand_kit=_tenant_has_brand_kit(prog.tenant),
        )
        if bucket is None:
            continue
        elapsed_hours = round((ts - prog.created_at).total_seconds() / 3600.0, 1)
        stalled_onboarding.append(
            {
                "tenant_id": tid,
                "tenant_name": prog.tenant.name if prog.tenant else "",
                "bucket": bucket,
                "elapsed_hours": elapsed_hours,
                "owner_user_id": prog.owner_id,
                "owner_email": getattr(prog.owner, "email", "") or "",
                "action": "Nudge brand owner to create first activation, upload POS, or complete Brand Kit.",
            }
        )

    # ── 2) Expiring pilots (14d / 7d / 1d) & 3) Failed payments ──
    sub_qs = BrandSubscription.objects.select_related("tenant", "billing_owner")
    if tenant_id is not None:
        sub_qs = sub_qs.filter(tenant_id=int(tenant_id))
    else:
        sub_qs = sub_qs.exclude(tenant__name__istartswith=ARCHIVED_NAME_PREFIX)
    sub_rows = list(sub_qs.order_by("tenant_id")[:500])

    expiring_pilots: list[dict[str, Any]] = []
    failed_payments: list[dict[str, Any]] = []

    for sub in sub_rows:
        tid = int(sub.tenant_id)
        t_name = sub.tenant.name if sub.tenant else ""
        owner_uid = sub.billing_owner_id
        owner_email = getattr(sub.billing_owner, "email", "") or ""

        if sub.status not in (
            BrandSubscription.STATUS_CANCELED,
            BrandSubscription.STATUS_PILOT_EXPIRED,
        ):
            p_bucket = classify_pilot_expiry(sub.pilot_ends_at, ts)
            if p_bucket is not None and sub.pilot_ends_at is not None:
                days_left = round(
                    (sub.pilot_ends_at - ts).total_seconds() / 86400.0, 1
                )
                expiring_pilots.append(
                    {
                        "tenant_id": tid,
                        "tenant_name": t_name,
                        "bucket": p_bucket,
                        "days_remaining": days_left,
                        "pilot_ends_at": sub.pilot_ends_at.isoformat(),
                        "plan_code": sub.plan_code,
                        "billing_owner_user_id": owner_uid,
                        "billing_owner_email": owner_email,
                        "action": "Schedule pilot conversion review before pilot end date.",
                    }
                )

        if (
            sub.last_payment_status == BrandSubscription.PAY_FAILED
            and sub.status != BrandSubscription.STATUS_CANCELED
        ):
            failed_payments.append(
                {
                    "tenant_id": tid,
                    "tenant_name": t_name,
                    "bucket": "payment_failed",
                    "status": sub.status,
                    "plan_code": sub.plan_code,
                    "last_payment_error": (sub.last_payment_error or "")[:240],
                    "billing_owner_user_id": owner_uid,
                    "billing_owner_email": owner_email,
                    "action": "Prompt billing owner to update payment method in Billing settings.",
                }
            )

    reminders_emitted = 0
    reminders_throttled = 0
    ops_email_sent = False
    ops_lines: list[str] = []

    if not dry_run:
        for item in stalled_onboarding:
            if not _try_acquire_throttle(
                "onboarding", item["tenant_id"], item["bucket"], now=ts
            ):
                reminders_throttled += 1
                continue
            label = "7 days" if item["bucket"] == "stalled_7d" else "48 hours"
            _emit_brand_push(
                user_id=item["owner_user_id"],
                tenant_id=item["tenant_id"],
                title=f"Finish setting up {item['tenant_name']} on Spark",
                body=(
                    "Create your first activation request, connect a POS feed, or add "
                    "your Brand Kit so ambassadors have talking points ready."
                ),
                bucket=item["bucket"],
                route="/onboarding",
            )
            ops_lines.append(
                f"Onboarding stalled ({label}): {item['tenant_name']} "
                f"(tenant #{item['tenant_id']}, {item['elapsed_hours']}h, 0 requests/POS/Brand Kit)"
            )
            reminders_emitted += 1

        for item in expiring_pilots:
            if not _try_acquire_throttle(
                "pilot_expiry", item["tenant_id"], item["bucket"], now=ts
            ):
                reminders_throttled += 1
                continue
            _emit_brand_push(
                user_id=item["billing_owner_user_id"],
                tenant_id=item["tenant_id"],
                title=f"Your Spark pilot ends in {item['days_remaining']} days",
                body=(
                    f"Pilot access for {item['tenant_name']} ends on "
                    f"{item['pilot_ends_at'][:10]}. Review your plan in Billing to avoid interruption."
                ),
                bucket=item["bucket"],
                route="/settings/billing",
            )
            ops_lines.append(
                f"Pilot ending ({item['bucket']}): {item['tenant_name']} "
                f"(tenant #{item['tenant_id']}, {item['days_remaining']}d left, ends {item['pilot_ends_at'][:10]})"
            )
            reminders_emitted += 1

        for item in failed_payments:
            if not _try_acquire_throttle(
                "payment_failed", item["tenant_id"], "payment_failed", now=ts
            ):
                reminders_throttled += 1
                continue
            _emit_brand_push(
                user_id=item["billing_owner_user_id"],
                tenant_id=item["tenant_id"],
                title=f"Payment failed for {item['tenant_name']}",
                body=(
                    "Your latest Spark subscription charge failed. Update your payment "
                    "method in Billing settings to keep your workspace active."
                ),
                bucket="payment_failed",
                route="/settings/billing",
            )
            ops_lines.append(
                f"Payment failed: {item['tenant_name']} "
                f"(tenant #{item['tenant_id']}, status={item['status']}, error={item['last_payment_error'] or 'n/a'})"
            )
            reminders_emitted += 1

        if ops_lines:
            ops_email_sent = _send_ops_summary_email(ops_lines)

    counts = {
        "stalled_48h": sum(1 for x in stalled_onboarding if x["bucket"] == "stalled_48h"),
        "stalled_7d": sum(1 for x in stalled_onboarding if x["bucket"] == "stalled_7d"),
        "pilot_14d": sum(1 for x in expiring_pilots if x["bucket"] == "pilot_14d"),
        "pilot_7d": sum(1 for x in expiring_pilots if x["bucket"] == "pilot_7d"),
        "pilot_1d": sum(1 for x in expiring_pilots if x["bucket"] == "pilot_1d"),
        "failed_payments": len(failed_payments),
    }

    return {
        "dry_run": dry_run,
        "checked_at": ts.isoformat(),
        "counts": counts,
        "stalled_onboarding": stalled_onboarding,
        "expiring_pilots": expiring_pilots,
        "failed_payments": failed_payments,
        "reminders_emitted": reminders_emitted,
        "reminders_throttled": reminders_throttled,
        "ops_email_sent": ops_email_sent,
    }
