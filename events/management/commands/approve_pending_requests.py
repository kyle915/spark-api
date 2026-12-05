"""Silently mark all pending/queued activation requests Approved for a tenant.

Clears a tenant's pending request-approval backlog without triggering outbound
emails, push notifications, Google Calendar sync, Sheets mirror writes, BA job
board auto-posts, or 48-hour unread-inbox spikes:

  * Uses the exact ``scoped_requests(tenant.id).filter(_status_q(*APPROVAL_SLUGS))``
    queryset that powers ``sidebar_request_counts.approvals`` and Client Home.
  * Runs under ``suppress_outbound()`` and updates ``status_id`` via
    ``QuerySet.update(status_id=approved_status.pk)`` so ``updated_at`` is
    preserved (preventing ``list_alert_candidates`` from turning historical rows
    into 48h unread inbox notifications) and ``post_save`` side effects do not
    fire.
  * Records a ``RequestActivityLog`` audit entry for every moved request and
    invalidates both in-process sidebar count caches and dashboard caches.
  * Dry-run by default; pass ``--apply`` to write.

Usage::

    python manage.py approve_pending_requests --tenant liquid-death
    python manage.py approve_pending_requests --tenant liquid-death --apply
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from events.admin_payloads import (
    APPROVAL_SLUGS,
    _status_q,
    compute_sidebar_request_counts,
    scoped_requests,
)
from events.demo_cancel import request_display_code
from events.models import Request, RequestActivityLog, RequestStatus
from tenants.dashboard.signals import _invalidate_dashboard_cache
from tenants.models import Tenant
from utils.outbound import suppress_outbound
from utils.sidebar_counts_cache import invalidate_sidebar_counts


def resolve_tenant(raw: str) -> Tenant:
    key = (raw or "").strip()
    if not key:
        raise CommandError("--tenant is required.")
    if key.isdigit():
        tenant = Tenant.objects.filter(pk=int(key)).first()
        if tenant is not None:
            return tenant
    for lookup in ("slug__iexact", "request_url_name__iexact", "name__iexact"):
        matches = list(Tenant.objects.filter(**{lookup: key}).order_by("id")[:2])
        if len(matches) > 1:
            raise CommandError(f"{lookup}={key!r} matched multiple tenants.")
        if matches:
            return matches[0]
    raise CommandError(f"Tenant not found: {key!r}")


class Command(BaseCommand):
    help = (
        "Silently mark all pending/queued activation requests Approved for a "
        "single tenant (dry-run by default; --apply to write; zero emails)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant",
            required=True,
            help="Tenant slug, request_url_name, name, or numeric ID.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Write changes (default: dry-run only).",
        )

    def handle(self, *args, **opts):
        tenant = resolve_tenant(opts["tenant"])
        apply = bool(opts["apply"])

        approved_status = RequestStatus.objects.get_by_slug(
            "approved", tenant=tenant.id
        )
        if approved_status is None:
            raise CommandError(
                f"Tenant [{tenant.id}] {tenant.slug} has no 'approved' RequestStatus."
            )

        pending_qs = (
            scoped_requests(tenant.id)
            .filter(_status_q(*APPROVAL_SLUGS))
            .select_related("status", "created_by", "request_type")
            .order_by("-created_at", "-id")
        )
        rows = list(pending_qs)
        before_counts = compute_sidebar_request_counts(
            scoped_requests(tenant.id), tenant_id=tenant.id
        )

        w = self.stdout.write
        w("=" * 76)
        w(
            f"approve_pending_requests · {'APPLY (writing)' if apply else 'DRY-RUN (no writes)'} · "
            f"tenant=[{tenant.id}] {tenant.name} ({tenant.slug}) · zero outbound emails"
        )
        w(
            f"before sidebar approvals={before_counts.approvals} · "
            f"matched pending/queue rows={len(rows)} · "
            f"target status={approved_status.slug} (#{approved_status.pk})"
        )
        w("=" * 76)

        for r in rows[:250]:
            created_day = (
                timezone.localdate(r.created_at).isoformat()
                if r.created_at
                else "-"
            )
            ev_day = r.date.date().isoformat() if r.date else "-"
            who = (
                r.requestor_email
                or getattr(r.created_by, "email", None)
                or "-"
            )
            cur_slug = getattr(r.status, "slug", None) or getattr(
                r.status, "name", "-"
            )
            w(
                f"  {request_display_code(r.id)} (#{r.id}) · status={cur_slug} · "
                f"created={created_day} · event_date={ev_day} · "
                f"who={who} · {(r.name or '')[:60]!r}"
            )
        if len(rows) > 250:
            w(f"  … and {len(rows) - 250} older row(s)")

        if not apply:
            w("\nDRY-RUN complete — re-run with --apply to mark these Approved silently.")
            return

        moved = 0
        with suppress_outbound() as blocked, transaction.atomic():
            for r in rows:
                prev_slug = (
                    getattr(r.status, "slug", None)
                    or getattr(r.status, "name", None)
                    or "pending"
                )
                updated = (
                    Request.objects.filter(pk=r.pk, deleted_at__isnull=True)
                    .exclude(status_id=approved_status.pk)
                    .update(status_id=approved_status.pk)
                )
                if updated:
                    moved += updated
                    RequestActivityLog.objects.create(
                        tenant_id=tenant.id,
                        request_id=r.pk,
                        kind=RequestActivityLog.KIND_STATUS_CHANGED,
                        actor_user=None,
                        summary=(
                            f"Status: {prev_slug} → approved "
                            "(silent backlog clear)"
                        ),
                        metadata={
                            "from": prev_slug,
                            "to": "approved",
                            "by": "approve_pending_requests",
                            "silent": True,
                        },
                    )

        invalidate_sidebar_counts()
        _invalidate_dashboard_cache(
            tenant.id, ["request_stats", "request_time_series"]
        )
        after_counts = compute_sidebar_request_counts(
            scoped_requests(tenant.id), tenant_id=tenant.id
        )
        w("")
        w(
            f"APPLIED: moved {moved} request(s) to '{approved_status.slug}' · "
            f"outbound_blocked={len(blocked)} · "
            f"after sidebar approvals={after_counts.approvals}"
        )
