"""List tenants with the facts that explain why one might be invisible in the UI.

"I created a client but I don't see it" has two very different causes and the
UI can't tell you which:

  * the tenant was never created (the mutation failed, or the form didn't
    submit) — nothing to find; or
  * it exists but the viewer can't see it, which is a membership / access
    question, not a data question.

Printing the row alongside its member count and creator separates those in one
look. Read-only; safe to run against prod any time.

Usage:
    python manage.py list_tenants
    python manage.py list_tenants --search dude
    python manage.py list_tenants --search "dude wipes" --verbose
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db.models import Count, Q


class Command(BaseCommand):
    help = "List tenants (name, slug, created, members) — read-only diagnostic."

    def add_arguments(self, parser):
        parser.add_argument(
            "--search", type=str, default="",
            help="Case-insensitive substring match on name or slug.",
        )
        parser.add_argument(
            "--verbose", action="store_true",
            help="Also show creator, request URL name and check-in code.",
        )

    def handle(self, *args, **opts):
        from tenants.models import Tenant

        qs = Tenant.objects.all()
        term = (opts["search"] or "").strip()
        if term:
            qs = qs.filter(Q(name__icontains=term) | Q(slug__icontains=term))
        qs = qs.annotate(members=Count("tenanted_users", distinct=True)).order_by("id")

        rows = list(qs)
        total = Tenant.objects.count()
        if term:
            self.stdout.write(f"{len(rows)} of {total} tenant(s) match {term!r}\n")
        else:
            self.stdout.write(f"{total} tenant(s)\n")

        if not rows:
            self.stdout.write(self.style.WARNING(
                "No match. The tenant does not exist — this is a CREATE "
                "problem, not a visibility one."
            ))
            self.stdout.write('JSON_RESULT:{"matched": 0}')
            return

        self.stdout.write(
            f"{'id':>4}  {'name':<28} {'slug':<26} {'created':<10} members"
        )
        for t in rows:
            created = getattr(t, "created_at", None)
            self.stdout.write(
                f"{t.id:>4}  {(t.name or '')[:28]:<28} "
                f"{(t.slug or '—')[:26]:<26} "
                f"{created.date().isoformat() if created else '—':<10} "
                f"{t.members}"
            )
            if opts["verbose"]:
                who = getattr(t, "created_by", None)
                self.stdout.write(
                    f"        created_by : {getattr(who, 'email', None) or '—'}\n"
                    f"        requestUrl : {getattr(t, 'request_url_name', None) or '—'}\n"
                    f"        checkinCode: {getattr(t, 'checkin_code', None) or '—'}"
                )
            # A tenant with no members is the classic "created it, can't see
            # it" shape: the row exists but nobody is attached to it.
            if t.members == 0:
                self.stdout.write(self.style.WARNING(
                    "        ^ NO MEMBERS — exists, but no user is attached."
                ))

        if opts["verbose"]:
            self._write_multi_brand_clients()

        self.stdout.write(f'\nJSON_RESULT:{{"matched": {len(rows)}, "total": {total}}}')

    def _write_multi_brand_clients(self) -> None:
        from collections import defaultdict

        from pilot.models import WorkspaceMembership
        from tenants.models import Role, Tenant, TenantedUser
        from utils.graphql.permissions import email_grants_ignite_admin

        active_tenant_ids = set(Tenant.active().values_list("id", flat=True))
        brand_names = dict(Tenant.objects.values_list("id", "name"))

        # Map lowercased email -> {user_meta, active_brands: set[int], archived_brands: set[int]}
        by_email: dict[str, dict] = {}

        def _record(user, tenant_id: int, source: str) -> None:
            if not user or not getattr(user, "is_active", False):
                return
            email_raw = (getattr(user, "email", None) or "").strip()
            email_key = email_raw.lower()
            if not email_key:
                return
            role_slug = (getattr(getattr(user, "role", None), "slug", "") or "").lower()
            if (
                getattr(user, "is_staff", False)
                or getattr(user, "is_superuser", False)
                or role_slug == Role.SPARK_ADMIN_SLUG
                or email_grants_ignite_admin(email_raw)
            ):
                return
            if role_slug == Role.AMBASSADOR_SLUG and source == "TenantedUser":
                return
            entry = by_email.setdefault(
                email_key,
                {
                    "email": email_raw,
                    "name": f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip(),
                    "role": role_slug or "unknown",
                    "last_login": (
                        user.last_login.date().isoformat()
                        if getattr(user, "last_login", None)
                        else "never"
                    ),
                    "active_brands": set(),
                    "archived_brands": set(),
                    "sources": set(),
                },
            )
            entry["sources"].add(source)
            if tenant_id in active_tenant_ids:
                entry["active_brands"].add(tenant_id)
            else:
                entry["archived_brands"].add(tenant_id)

        for tu in TenantedUser.objects.filter(is_active=True).select_related(
            "user", "user__role"
        ):
            _record(tu.user, tu.tenant_id, "TenantedUser")

        for wm in WorkspaceMembership.objects.filter(
            status=WorkspaceMembership.STATUS_ACTIVE
        ).select_related("user", "user__role", "provider"):
            if wm.provider_id and not wm.provider.is_active:
                continue
            _record(wm.user, wm.tenant_id, f"WorkspaceMembership:{wm.workspace_role}")

        active_clients = [e for e in by_email.values() if e["active_brands"]]
        multi_active = sorted(
            [e for e in active_clients if len(e["active_brands"]) > 1],
            key=lambda e: (-len(e["active_brands"]), e["email"]),
        )
        self.stdout.write(
            f"\n=== EXTERNAL CLIENT ACCOUNTS ({len(active_clients)} total across {len(active_tenant_ids)} active brands; "
            f"{len(multi_active)} with >1 active brand) ==="
        )
        if not multi_active:
            self.stdout.write("  (None — every external client account is scoped to a single active brand.)")
            return
        for e in multi_active:
            brands_str = ", ".join(
                f"[{tid}] {brand_names.get(tid, '?')}"
                for tid in sorted(e["active_brands"], key=lambda i: (brand_names.get(i) or "").lower())
            )
            self.stdout.write(
                f"  - {e['email']} ({e['name'] or 'unnamed'}, role={e['role']}, "
                f"last_login={e['last_login']}, via={'+'.join(sorted(e['sources']))}): "
                f"{len(e['active_brands'])} brands -> {brands_str}"
            )
