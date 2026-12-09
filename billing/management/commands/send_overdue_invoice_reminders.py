"""Send throttled AR reminder emails for overdue client invoices.

Usage:
    # Dry-run (default — prints what would be emailed without sending)
    python manage.py send_overdue_invoice_reminders

    # Actually send overdue reminders (throttled once per 7 days per invoice)
    python manage.py send_overdue_invoice_reminders --apply

    # Scope to one tenant and emit JSON summary
    python manage.py send_overdue_invoice_reminders --apply --tenant-id 42 --json
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand

from billing.email_service import (
    DEFAULT_OVERDUE_THROTTLE_DAYS,
    send_overdue_invoice_reminders,
)


class Command(BaseCommand):
    help = (
        "Scan unpaid sent invoices past due_date and send throttled overdue AR "
        "reminder emails (dry-run by default; pass --apply to send)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Send emails and record throttle entries (default is dry-run).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Force dry-run mode (overrides --apply).",
        )
        parser.add_argument(
            "--tenant-id",
            type=int,
            default=None,
            help="Optional numeric tenant ID to scope reminders to one brand.",
        )
        parser.add_argument(
            "--throttle-days",
            type=int,
            default=DEFAULT_OVERDUE_THROTTLE_DAYS,
            help=f"Minimum days between reminders per invoice (default {DEFAULT_OVERDUE_THROTTLE_DAYS}).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            default=False,
            help="Output the structured result dictionary as JSON.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"]) or not bool(options["apply"])
        result = send_overdue_invoice_reminders(
            dry_run=dry_run,
            tenant_id=options["tenant_id"],
            throttle_days=options["throttle_days"],
        )

        if options["json"]:
            self.stdout.write(json.dumps(result, indent=2, sort_keys=True))
            return

        mode = "DRY-RUN" if result["dry_run"] else "APPLIED"
        self.stdout.write(
            f"[{mode}] Overdue invoice reminders as of {result['as_of']}: "
            f"checked={result['checked']} eligible={result['eligible']} "
            f"sent={result['sent']} throttled={result['skipped_throttled']} "
            f"no_recipients={result['skipped_no_recipients']} failed={result['failed']}"
        )
        for item in result["invoices"]:
            self.stdout.write(
                f"  - {item['invoice_number']} ({item['tenant_name']}): "
                f"${item['total']} · {item['days_overdue']}d overdue · "
                f"status={item['status']} · recipients={len(item['recipients'])}"
            )
