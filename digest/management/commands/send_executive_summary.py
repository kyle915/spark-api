"""
Cron entrypoint for the weekly executive summary email.

Run from the GHA cron at `daily-admin-digest.yml`'s sibling
`weekly-executive-summary.yml`. Walks every active tenant, builds
its ExecutiveSummary, sends to that tenant's admin recipients.

Ignite staff get every filed recap and the ambassador list. Any other
recipient gets a separate summary: approved recaps only, by event date, with
no ambassador names (``build_executive_summary(approved_only=True)``).

One brand's error does not stop the others: the run goes on, then fails with
the list, so the scheduler tries again. Every copy that went out is written to
the audit log, and a brand that already has this week's copy is left out of
the next try. ``--to`` always sends.

Usage:
    python manage.py send_executive_summary                # last 7 days
    python manage.py send_executive_summary --days 14      # custom window
    python manage.py send_executive_summary --tenant-id 12 # one tenant
    python manage.py send_executive_summary --skip-empty   # don't email
                                                           # tenants with 0 recaps
    python manage.py send_executive_summary --dry-run      # log only
    python manage.py send_executive_summary --to me@x.com  # override
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.db.models.functions import Lower

from digest.envelopes import ExecutiveSummaryMailer
from digest.exec_services import build_executive_summary
from digest.services import active_tenants, admin_recipients_for_tenant
from events.distributor_scope import without_distributor_emails
from events.live_board import OPS_TZ
from tenants.models import Tenant, User
from utils.abuse.models import AuditLogEntry
from utils.graphql.permissions import _is_admin_access

logger = logging.getLogger(__name__)

SENT_KIND = "executive_summary"


def _sent_key(group: str, days: int) -> str:
    """One group's copy for this week (Monday to Sunday, where we run)."""
    today = datetime.now(timezone.utc).astimezone(ZoneInfo(OPS_TZ)).date()
    monday: date = today - timedelta(days=today.weekday())
    return f"{group}:{monday.isoformat()}:{days}d"


def _already_sent(tenant: Tenant, key: str) -> bool:
    return AuditLogEntry.objects.filter(
        kind=SENT_KIND, tenant_id=tenant.pk, operation=key, success=True
    ).exists()


def split_staff_recipients(emails: list[str]) -> tuple[list[str], list[str]]:
    """Split recipients into (Ignite staff, everyone else).

    Staff = the platform-admin test the schema uses (``_is_admin_access``:
    is_staff / superuser / spark-admin role / Ignite domain, minus
    IGNITE_ADMIN_EXCLUDE). An address with no user row is judged on its
    domain alone, so an unknown ``--to`` address lands in "everyone else".
    Only the staff list may see ambassador names.
    """
    users = {
        (u.email or "").lower(): u
        for u in User.objects.annotate(email_lower=Lower("email"))
        .filter(email_lower__in=[e.lower() for e in emails])
        .select_related("role")
    }
    staff: list[str] = []
    others: list[str] = []
    for email in emails:
        u = users.get(email.lower())
        is_staff = _is_admin_access(
            getattr(getattr(u, "role", None), "slug", None) if u else None,
            bool(u and u.is_staff),
            bool(u and u.is_superuser),
            email,
        )
        (staff if is_staff else others).append(email)
    return staff, others


class Command(BaseCommand):
    help = (
        "Send the weekly executive summary email to admins of every "
        "active tenant."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=7,
            help="Window size in days. Default 7 (rolling Monday-to-Monday).",
        )
        parser.add_argument(
            "--tenant-id",
            type=int,
            default=None,
            help="Only build/send the summary for this tenant.",
        )
        parser.add_argument(
            "--skip-empty",
            action="store_true",
            help="Don't send when the tenant filed 0 recaps in the window.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Build the summary + log the headline but skip the send.",
        )
        parser.add_argument(
            "--to",
            type=str,
            default=None,
            help=(
                "Override recipients. Comma-separated emails. Useful for "
                "testing — fires to this address regardless of tenant admins."
            ),
        )

    def handle(self, *args, **opts):
        days = max(1, min(int(opts["days"] or 7), 365))
        tenant_id = opts.get("tenant_id")
        skip_empty = opts.get("skip_empty", False)
        dry_run = opts.get("dry_run", False)
        to_override = opts.get("to")

        if tenant_id:
            # Explicit single-tenant run targets any tenant, even archived.
            tenants_qs = Tenant.objects.filter(id=tenant_id)
        else:
            # Scheduled run: never email tenants archived by rename.
            tenants_qs = active_tenants()

        self.sent = 0
        self.skipped = 0
        failed: list[str] = []
        for tenant in tenants_qs:
            try:
                errors = self._one_brand(
                    tenant,
                    days=days,
                    skip_empty=skip_empty,
                    dry_run=dry_run,
                    to_override=to_override,
                )
            except Exception as exc:  # noqa: BLE001 - the other brands still get theirs
                errors = [self._error(tenant, "brand", exc)]
            if errors:
                failed.append(f"{tenant.name} ({'; '.join(errors)})")

        done = f"Done. Sent: {self.sent} · Skipped: {self.skipped}"
        if failed:
            # The scheduler tries again on an error. Copies already sent are
            # in the audit log, so only what failed goes out.
            raise CommandError(f"{done} · Failed: {', '.join(failed)}")
        self.stdout.write(self.style.SUCCESS(done))

    def _error(self, tenant: Tenant, what: str, exc: Exception) -> str:
        logger.exception("Executive summary: %s failed for tenant %s", what, tenant.pk)
        close_old_connections()
        error = f"{what}: {str(exc) or type(exc).__name__}"
        self.stdout.write(f"    ↳ FAILED {error}")
        return error

    def _one_brand(
        self,
        tenant: Tenant,
        *,
        days: int,
        skip_empty: bool,
        dry_run: bool,
        to_override: str | None,
    ) -> list[str]:
        """Send one brand's copies. Returns what went wrong, if anything. A
        failed staff copy does not hold up the brand's, or the other way."""
        self.stdout.write(f"  · tenant {tenant.pk} ({tenant.name})")
        recipients = (
            [r.strip() for r in to_override.split(",") if r.strip()]
            if to_override
            else admin_recipients_for_tenant(tenant)
        )
        if not recipients:
            self.stdout.write("    ↳ skip (no admin recipients)")
            self.skipped += 1
            return []

        # A client admin or an unknown --to address is not staff.
        staff, others = split_staff_recipients(recipients)
        # The email covers the whole brand, so not for one distributor's login.
        others = without_distributor_emails(others, tenant.pk)
        # ``--to`` is a person asking for a copy, so it is always sent.
        once_a_week = not to_override
        if once_a_week and staff and _already_sent(tenant, _sent_key("staff", days)):
            self.stdout.write("    ↳ skip staff copy (already sent this week)")
            staff = []
        if once_a_week and others and _already_sent(tenant, _sent_key("brand", days)):
            self.stdout.write("    ↳ skip brand copy (already sent this week)")
            others = []

        errors: list[str] = []
        summary = brand_summary = None
        if staff:
            try:
                summary = build_executive_summary(tenant, window_days=days)
            except Exception as exc:  # noqa: BLE001
                errors.append(self._error(tenant, "staff copy", exc))
                staff = []
        if staff and summary is not None:
            self.stdout.write(
                f"    ↳ staff copy, {summary.period_label} — "
                f"{summary.recap_count} recaps, "
                f"{summary.consumer_reach:,} consumers, "
                f"{summary.samples_distributed} samples"
            )
            if skip_empty and summary.is_empty:
                self.stdout.write("    ↳ skip (empty window)")
                staff = []

        if others:
            try:
                brand_summary = build_executive_summary(
                    tenant, window_days=days, approved_only=True
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(self._error(tenant, "brand copy", exc))
                others = []
        if others and brand_summary is not None:
            self.stdout.write(
                f"    ↳ brand copy, {brand_summary.period_label} — "
                f"{brand_summary.recap_count} approved recaps, "
                f"{brand_summary.consumer_reach:,} consumers, "
                f"{brand_summary.samples_distributed} samples"
            )
            if skip_empty and brand_summary.is_empty:
                self.stdout.write(
                    f"    ↳ skip brand copy for {len(others)} "
                    "(no approved recaps in the window)"
                )
                others = []

        if not staff and not others:
            if not errors:
                self.skipped += 1
            return errors

        if dry_run:
            self.stdout.write(
                f"    ↳ would email {len(staff)} staff (with BA names) + "
                f"{len(others)} other (no BA names) recipients (dry-run)"
            )
            return errors

        for name, group, group_summary in (
            ("staff", staff, summary),
            ("brand", others, brand_summary),
        ):
            if not group or group_summary is None:
                continue
            try:
                self._send(
                    ExecutiveSummaryMailer(
                        summary=group_summary,
                        to_emails=group,
                        include_ba_names=name == "staff",
                    ),
                    tenant,
                    _sent_key(name, days) if once_a_week else None,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(self._error(tenant, f"{name} copy", exc))
            else:
                self.sent += 1
        return errors

    def _send(self, mailer: ExecutiveSummaryMailer, tenant: Tenant, key: str | None) -> None:
        """Send one copy. It is written down first and taken back if it did
        not go out, so a run cut off half way cannot email a brand twice."""
        entry = (
            AuditLogEntry.objects.create(kind=SENT_KIND, tenant_id=tenant.pk, operation=key)
            if key
            else None
        )
        try:
            if mailer.send_now() is False:
                raise CommandError("the mail service did not accept the email")
        except Exception:
            if entry is not None:
                AuditLogEntry.objects.filter(pk=entry.pk).update(success=False)
            raise
