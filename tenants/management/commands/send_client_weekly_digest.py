"""Email each opted-in tenant a weekly digest of its field-marketing activity.

Once a week this command builds a per-tenant rollup
(:func:`recaps.weekly_digest.build_weekly_digest`) and emails it to that
tenant's client contacts (:class:`recaps.envelopes.ClientWeeklyDigestMailer`):

  1. **This week at a glance** — activations run, recaps filed, and the headline
     KPIs over the trailing 7 days.
  2. **Coming up (next 7 days)** — upcoming activations.

SAFE DEFAULT — OPT-IN OFF. The digest has its OWN per-tenant flag,
``client_weekly_digest_enabled`` (split from ``scheduled_report_enabled`` in
migration 0025, which copied the old shared value so nobody silently lost the
digest), so the weekly digest and the monthly report roll out independently.
The command only ever touches tenants with BOTH the flag ON AND a non-empty
recipient list (``Tenant.scheduled_report_recipients()`` — the same client
contacts the recap-approval emails reach).

Quiet weeks are skipped. A tenant whose week has nothing worth reporting
(nothing ran, nothing coming up — see
``WeeklyDigest.has_content``) is skipped rather than mailed a barren report.
Use ``--force`` to send anyway (handy with ``--tenant`` for a test run).

Resilience. Each tenant is wrapped in its own ``try / except`` +
``logger.exception`` so one tenant's failure never aborts the run for others.
The run then fails with the list, so it can be started again.

Once. A tenant gets one digest a week (Monday to Sunday, where we work),
however often the command runs (``utils/send_once.py``). ``--only-email`` is a
person asking for one copy: it always sends, and is not counted.

Flags:
    --dry-run        Build the digest + log recipients, but send NOTHING.
    --tenant <id>    Only this tenant (for testing a single brand).
    --force          Send even if the week is quiet (skips the has_content gate).
    --only-email <e> Catch-up resend to ONE address. Requires --tenant, and the
                     address must already be on that tenant's digest list.
    --as-of <iso>    Build the digest as of this datetime (reproduce a past
                     Monday's window for a catch-up resend).

Usage:
    python manage.py send_client_weekly_digest
    python manage.py send_client_weekly_digest --dry-run
    python manage.py send_client_weekly_digest --tenant 12 --force

Scheduling (infra — mirror the existing crons). Like the other scheduled jobs,
this runs via a GitHub Actions workflow that POSTs ``/internal/cron/<name>`` on
Cloud Run (secret-gated by ``X-Cron-Secret`` → ``settings.INTERNAL_CRON_SECRET``),
which calls this command through ``call_command``. See ``digest/cron_views.py``
(``SendClientWeeklyDigestView``, registered in ``_registered_views``) and
``.github/workflows/client-weekly-digest.yml`` (weekly, Monday AM). The cron
workflow must live on BOTH ``develop`` and ``main`` — GitHub only fires schedules
from the default branch (``main``), but the endpoint deploys from ``develop``.
"""

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from recaps.envelopes import ClientWeeklyDigestMailer
from recaps.weekly_digest import build_weekly_digest, client_digest_recipients
from events.live_board import OPS_TZ
from events.torch_portal import is_torch_tenant
from events.torch_retail_routing import torch_weekly_digest_emails
from tenants.models import Tenant
from utils.send_once import (
    ALREADY_SENT,
    HOW_TO_FINISH,
    NOBODY,
    NotAccepted,
    already_sent,
    ops_week,
    send_once,
)

logger = logging.getLogger(__name__)

SENT_KIND = "client_weekly_digest"


class Command(BaseCommand):
    help = (
        "Build + email the weekly digest to each tenant that has opted in "
        "(client_weekly_digest_enabled=True) and has recipients. Quiet weeks "
        "are skipped unless --force. Opt-in OFF by default."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Build the digest + log recipients, but send NO email.",
        )
        parser.add_argument(
            "--tenant",
            type=int,
            default=None,
            help="Restrict to a single tenant id (for testing one brand).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Send even if the week is quiet (skip the has_content gate).",
        )
        parser.add_argument(
            "--only-email",
            default="",
            help="Send to this one address only. Requires --tenant; must be on the tenant's digest list.",
        )
        parser.add_argument(
            "--as-of",
            default="",
            help="ISO date or datetime to build the digest as of (default: now). "
            "Pacific time unless it says otherwise.",
        )

    def handle(self, *args, **opts):
        dry_run = bool(opts["dry_run"])
        force = bool(opts["force"])
        only_tenant = opts.get("tenant")
        only_email = (opts.get("only_email") or "").strip()
        if only_email and only_tenant is None:
            raise CommandError("--only-email requires --tenant")
        now = timezone.now()
        if opts.get("as_of"):
            as_of = parse_datetime(opts["as_of"].strip())
            if as_of is None:
                raise CommandError(f"--as-of is not an ISO datetime: {opts['as_of']}")
            if timezone.is_naive(as_of):
                # Midnight UTC on a Monday is still Sunday here: last week.
                as_of = timezone.make_aware(as_of, ZoneInfo(OPS_TZ))
            now = as_of
        sent_key = ops_week(now).isoformat()

        # Candidate tenants: opted-in + active only. --tenant narrows to one id
        # WITHOUT bypassing the opt-in gate, so testing still can't email a
        # brand that hasn't opted in. The digest has its OWN flag (split from
        # scheduled_report_enabled in migration 0025 so the weekly digest and
        # the monthly report roll out independently per tenant).
        tenants = Tenant.active().filter(client_weekly_digest_enabled=True)
        if only_tenant is not None:
            tenants = tenants.filter(id=only_tenant)

        mode = "DRY-RUN (no email will be sent)" if dry_run else "live"
        self.stdout.write(
            f"Client weekly digest — as of {now:%Y-%m-%d}, mode {mode}"
            f"{' (forced)' if force else ''}"
            f"{f' (window ends {now.isoformat()})' if opts.get('as_of') else ''}"
            f"{f' (only {only_email})' if only_email else ''}."
        )

        enabled = 0
        sent = 0
        skipped_no_recipients = 0
        skipped_quiet = 0
        skipped_already_sent = 0
        failed: list[int] = []

        for tenant in tenants.iterator():
            enabled += 1
            try:
                recipients = client_digest_recipients(tenant)
                if is_torch_tenant(tenant):
                    # Torch weekly rollup goes to the full sales org + Ryan.
                    # Per-recap mail uses the by-state list without Ryan.
                    recipients = torch_weekly_digest_emails()
                if only_email:
                    matched = [r for r in recipients if r.strip().lower() == only_email.lower()]
                    if not matched:
                        skipped_no_recipients += 1
                        self.stdout.write(
                            f"  - {tenant.name} (id={tenant.id}): SKIP — {only_email} "
                            f"is not on this tenant's digest list."
                        )
                        continue
                    recipients = matched[:1]
                if not recipients:
                    skipped_no_recipients += 1
                    self.stdout.write(
                        f"  - {tenant.name} (id={tenant.id}): SKIP — no recipients."
                    )
                    continue

                if (
                    not dry_run
                    and not only_email
                    and already_sent(SENT_KIND, sent_key, tenant_id=tenant.id)
                ):
                    skipped_already_sent += 1
                    self.stdout.write(
                        f"  - {tenant.name} (id={tenant.id}): SKIP — already sent this week."
                    )
                    continue

                digest = build_weekly_digest(tenant.id, now)

                if not digest.has_content and not force:
                    skipped_quiet += 1
                    self.stdout.write(
                        f"  - {tenant.name} (id={tenant.id}): SKIP — quiet week "
                        f"(use --force to send anyway)."
                    )
                    continue

                if dry_run:
                    self.stdout.write(
                        f"  - {tenant.name} (id={tenant.id}): would email "
                        f"{len(recipients)} recipient(s) {recipients} — "
                        f"{digest.completed_activations} ran, "
                        f"{digest.upcoming_total} coming up — NOT sent (dry-run)."
                    )
                    continue

                mailer = ClientWeeklyDigestMailer(
                    recipients=recipients,
                    tenant_name=tenant.name or "",
                    digest=digest,
                )
                if only_email:
                    if mailer.send_now() is False:
                        raise NotAccepted("the mail service did not accept the email")
                else:
                    outcome = send_once(
                        SENT_KIND, sent_key, mailer.send_now, tenant_id=tenant.id
                    )
                    if outcome == ALREADY_SENT:
                        skipped_already_sent += 1
                        continue
                    if outcome == NOBODY:
                        skipped_no_recipients += 1
                        continue
                sent += 1
                self.stdout.write(
                    f"  - {tenant.name} (id={tenant.id}): sent to "
                    f"{len(recipients)} recipient(s)."
                )
            except Exception:
                # One tenant's failure (data / mail / anything) must not abort
                # the whole run — log it and move on.
                failed.append(tenant.id)
                logger.exception(
                    "Weekly digest: unexpected failure for tenant=%s (%s).",
                    tenant.id,
                    getattr(tenant, "name", None),
                )
                self.stdout.write(
                    f"  - {getattr(tenant, 'name', '?')} (id={getattr(tenant, 'id', '?')}): "
                    f"FAILED — see logs."
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done. enabled={enabled} sent={sent} "
                f"skipped_no_recipients={skipped_no_recipients} "
                f"skipped_quiet={skipped_quiet} "
                f"skipped_already_sent={skipped_already_sent} failed={len(failed)}."
            )
        )
        if failed:
            raise CommandError(
                f"{len(failed)} weekly digest(s) failed "
                f"(tenant ids {', '.join(map(str, failed))}). Each error is in the "
                f"log. {HOW_TO_FINISH} with --tenant and --only-email."
            )
