"""Seed or purge outbound-suppressed client-review preview data for ANY tenant.

Usage:
  python manage.py seed_workspace_preview --tenant <slug>          # dry-run
  python manage.py seed_workspace_preview --tenant <slug> --apply  # seed
  python manage.py seed_workspace_preview --tenant <slug> --purge  # dry-run purge
  python manage.py seed_workspace_preview --tenant <slug> --purge --apply
"""

from __future__ import annotations

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from tenants.workspace_preview import (
    purge_workspace_preview,
    resolve_preview_tenant,
    seed_workspace_preview,
)

User = get_user_model()


class Command(BaseCommand):
    help = "Seed or purge reversible, outbound-suppressed preview data for any Spark tenant."

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True, help="Exact tenant slug or request_url_name.")
        parser.add_argument("--apply", action="store_true", help="Write changes (default: dry-run).")
        parser.add_argument("--purge", action="store_true", help="Remove preview data for this tenant.")

    def handle(self, *args, **opts):
        apply = bool(opts["apply"])
        purge = bool(opts["purge"])
        try:
            tenant = resolve_preview_tenant(opts["tenant"])
        except (ValueError, LookupError) as exc:
            raise CommandError(str(exc)) from exc

        creator = (
            User.objects.filter(is_superuser=True).order_by("id").first()
            or User.objects.order_by("id").first()
        )
        if creator is None:
            raise CommandError("No user found to assign surviving audit foreign keys.")

        if purge:
            counts = purge_workspace_preview(tenant, creator=creator, apply=apply)
            self.stdout.write(json.dumps({"mode": "purge", "apply": apply, "counts": counts}))
            return

        result = seed_workspace_preview(tenant, creator=creator, apply=apply)
        self.stdout.write(json.dumps({"mode": "seed", **result}))
