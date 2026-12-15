"""Take down public walk-up check-in link(s) for one or more brands/codes.

Dry-run by default; pass ``--apply`` to write. All nullable unique columns
(``Tenant.checkin_code``, ``Tenant.checkin_recap_code``,
``Tenant.checkin_team_code``, ``Event.walkup_code``) are cleared to ``NULL``
(never ``""``) so PostgreSQL uniqueness constraints never collide. Historical
events, attendance punches, photos, recaps, and clock sessions remain intact.

Usage::

    python manage.py takedown_tenant_checkin --revoke-code KA-FE8ZXR --target kalshi --target anvara
    python manage.py takedown_tenant_checkin --revoke-code KA-FE8ZXR --target kalshi --target anvara --before 2026-12-15T18:00:00Z --apply
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_tz

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime


def _parse_before(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    dt = parse_datetime(text)
    if dt is None:
        raise CommandError(
            f"Invalid --before timestamp {raw!r}; expected ISO-8601 (e.g. 2026-12-15T18:00:00Z)."
        )
    if timezone.is_naive(dt):
        dt = dt.replace(tzinfo=dt_tz.utc)
    return dt


class Command(BaseCommand):
    help = (
        "Take down public walk-up check-in links (standing codes, event codes, "
        "provider submission codes, and matching clock links) without deleting data. "
        "Dry-run by default; pass --apply to write."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant-id",
            dest="tenant_ids",
            type=int,
            action="append",
            default=[],
            help="Exact Tenant id(s) to take down (repeatable).",
        )
        parser.add_argument(
            "--target",
            dest="targets",
            action="append",
            default=[],
            help=(
                "Case-insensitive brand/agency needle matched against Tenant "
                "(slug, request_url_name, name), ProviderOrganization (slug, name), "
                "and ClockLink (label). Repeatable."
            ),
        )
        parser.add_argument(
            "--revoke-code",
            dest="revoke_codes",
            action="append",
            default=[],
            help=(
                "Exact case-insensitive code to revoke wherever present "
                "(Tenant checkin/recap/team codes, Event.walkup_code, "
                "ProviderAssignment.submission_code). Ignores --before."
            ),
        )
        parser.add_argument(
            "--before",
            dest="before",
            default="",
            help=(
                "Optional ISO-8601 UTC cutoff for --target / --tenant-id matches. "
                "Rows updated at or after this timestamp are skipped so future "
                "re-issued links are never clobbered by deploy hooks."
            ),
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually write changes. Without this, only prints an inventory.",
        )

    def handle(self, *args, **opts):
        from events.models import Event
        from pilot.models import ProviderAssignment, ProviderOrganization
        from tenants.models import Tenant
        from timeclock.models import ClockLink

        tenant_ids = [int(tid) for tid in (opts.get("tenant_ids") or []) if tid]
        targets = [t.strip() for t in (opts.get("targets") or []) if (t or "").strip()]
        revoke_codes = [
            c.strip() for c in (opts.get("revoke_codes") or []) if (c or "").strip()
        ]
        cutoff = _parse_before(opts.get("before") or "")
        apply = bool(opts.get("apply"))

        if not tenant_ids and not targets and not revoke_codes:
            raise CommandError(
                "Pass at least one --tenant-id, --target, or --revoke-code."
            )

        mode = "APPLY" if apply else "DRY-RUN"
        self.stdout.write("=" * 72)
        self.stdout.write(
            f"TAKEDOWN WALK-UP LINKS ({mode})"
            + (f"  [cutoff < {cutoff.isoformat()}]" if cutoff else "")
        )
        self.stdout.write("=" * 72)

        # 1. Exact --revoke-code matches (always acted on regardless of --before)
        revoked_exact = 0
        for code in revoke_codes:
            t_matches = list(
                Tenant.objects.filter(
                    Q(checkin_code__iexact=code)
                    | Q(checkin_recap_code__iexact=code)
                    | Q(checkin_team_code__iexact=code)
                ).order_by("id")
            )
            for t in t_matches:
                fields: list[str] = []
                if (t.checkin_code or "").strip().lower() == code.lower():
                    fields.append("checkin_code")
                if (t.checkin_recap_code or "").strip().lower() == code.lower():
                    fields.append("checkin_recap_code")
                if (t.checkin_team_code or "").strip().lower() == code.lower():
                    fields.append("checkin_team_code")
                self.stdout.write(
                    f"  [exact code {code}] Tenant [{t.id}] {t.name!r} "
                    f"fields={fields}"
                )
                revoked_exact += len(fields)
                if apply and fields:
                    with transaction.atomic():
                        locked = Tenant.objects.select_for_update().get(pk=t.pk)
                        for f in fields:
                            setattr(locked, f, None)
                        save_fields = list(fields)
                        if hasattr(locked, "updated_at"):
                            save_fields.append("updated_at")
                        locked.save(update_fields=save_fields)

            ev_qs = Event.objects.filter(walkup_code__iexact=code)
            ev_count = ev_qs.count()
            if ev_count:
                self.stdout.write(
                    f"  [exact code {code}] Event.walkup_code rows={ev_count}"
                )
                revoked_exact += ev_count
                if apply:
                    ev_qs.update(walkup_code=None, walkup_code_expires_at=None)

            pa_qs = ProviderAssignment.objects.filter(
                submission_code__iexact=code
            ).exclude(
                status__in=[
                    ProviderAssignment.STATUS_REVOKED,
                    ProviderAssignment.STATUS_DECLINED,
                ]
            )
            pa_count = pa_qs.count()
            if pa_count:
                self.stdout.write(
                    f"  [exact code {code}] ProviderAssignment rows={pa_count}"
                )
                revoked_exact += pa_count
                if apply:
                    pa_qs.update(
                        status=ProviderAssignment.STATUS_REVOKED,
                        updated_at=timezone.now(),
                    )

        # 2. Target / tenant-id matched tenants
        tenant_q = Q()
        if tenant_ids:
            tenant_q |= Q(id__in=tenant_ids)
        for needle in targets:
            tenant_q |= (
                Q(slug__iexact=needle)
                | Q(request_url_name__iexact=needle)
                | Q(name__icontains=needle)
            )
        matched_tenants = (
            list(Tenant.objects.filter(tenant_q).order_by("id"))
            if (tenant_ids or targets)
            else []
        )
        matched_tenant_ids = [t.id for t in matched_tenants]

        self.stdout.write(f"\nMatched tenants: {len(matched_tenants)}")
        cleared_tenant_codes = 0
        cleared_event_codes = 0

        for t in matched_tenants:
            t.refresh_from_db()
            active_fields: list[tuple[str, str]] = []
            for attr in ("checkin_code", "checkin_recap_code", "checkin_team_code"):
                val = (getattr(t, attr, None) or "").strip()
                if val:
                    active_fields.append((attr, val))
                elif getattr(t, attr, None) == "":
                    active_fields.append((attr, ""))

            if active_fields:
                skipped_by_cutoff = bool(
                    cutoff
                    and getattr(t, "updated_at", None) is not None
                    and t.updated_at >= cutoff
                )
                if skipped_by_cutoff:
                    self.stdout.write(
                        f"  [{t.id}] {t.name!r} ({t.slug}): SKIPPED by --before cutoff "
                        f"(updated_at={t.updated_at.isoformat()}, codes={active_fields})"
                    )
                else:
                    self.stdout.write(
                        f"  [{t.id}] {t.name!r} ({t.slug}): clearing {active_fields}"
                    )
                    cleared_tenant_codes += len(active_fields)
                    if apply:
                        with transaction.atomic():
                            locked = Tenant.objects.select_for_update().get(pk=t.pk)
                            upd = [attr for attr, _ in active_fields]
                            for attr in upd:
                                setattr(locked, attr, None)
                            if hasattr(locked, "updated_at"):
                                upd.append("updated_at")
                            locked.save(update_fields=upd)
            else:
                self.stdout.write(
                    f"  [{t.id}] {t.name!r} ({t.slug}): no standing walk-up codes active"
                )

            ev_qs = Event.objects.filter(tenant_id=t.id).exclude(
                walkup_code__isnull=True
            )
            if cutoff is not None:
                ev_qs = ev_qs.filter(created_at__lt=cutoff)
            ev_count = ev_qs.count()
            if ev_count:
                self.stdout.write(
                    f"    Event.walkup_code rows to clear: {ev_count}"
                )
                cleared_event_codes += ev_count
                if apply:
                    ev_qs.update(walkup_code=None, walkup_code_expires_at=None)

        # 3. Matched ProviderOrganization / ProviderAssignment (PA-*)
        provider_ids: list[int] = []
        if targets:
            prov_q = Q()
            for needle in targets:
                prov_q |= Q(slug__iexact=needle) | Q(name__icontains=needle)
            provider_ids = list(
                ProviderOrganization.objects.filter(prov_q).values_list("id", flat=True)
            )

        revoked_assignments = 0
        if matched_tenant_ids or provider_ids:
            pa_filter = Q()
            if matched_tenant_ids:
                pa_filter |= Q(tenant_id__in=matched_tenant_ids)
            if provider_ids:
                pa_filter |= Q(provider_id__in=provider_ids)
            pa_qs = ProviderAssignment.objects.filter(pa_filter).exclude(
                status__in=[
                    ProviderAssignment.STATUS_REVOKED,
                    ProviderAssignment.STATUS_DECLINED,
                ]
            )
            if cutoff is not None:
                pa_qs = pa_qs.filter(updated_at__lt=cutoff)
            pa_codes = list(pa_qs.values_list("submission_code", flat=True))
            revoked_assignments = len(pa_codes)
            if pa_codes:
                self.stdout.write(
                    f"\nProviderAssignment codes to revoke ({revoked_assignments}): {pa_codes}"
                )
                if apply:
                    pa_qs.update(
                        status=ProviderAssignment.STATUS_REVOKED,
                        updated_at=timezone.now(),
                    )

        # 4. Matched ClockLink (/clock/<token>)
        deactivated_clocks = 0
        cl_filter = Q()
        if matched_tenant_ids:
            cl_filter |= Q(tenant_id__in=matched_tenant_ids)
        for needle in targets:
            cl_filter |= Q(label__icontains=needle)
        if matched_tenant_ids or targets:
            cl_qs = ClockLink.objects.filter(cl_filter, is_active=True)
            if cutoff is not None:
                cl_qs = cl_qs.filter(updated_at__lt=cutoff)
            cl_rows = list(cl_qs.values_list("id", "label", "token"))
            deactivated_clocks = len(cl_rows)
            if cl_rows:
                self.stdout.write(
                    f"\nClockLink(s) to deactivate ({deactivated_clocks}): "
                    + ", ".join(f"[{cid}] {lbl!r} ({tok})" for cid, lbl, tok in cl_rows)
                )
                if apply:
                    cl_qs.update(is_active=False, updated_at=timezone.now())

        self.stdout.write("")
        self.stdout.write(
            f"Summary ({mode}): exact_codes={revoked_exact}, "
            f"tenant_codes={cleared_tenant_codes}, "
            f"event_walkup_codes={cleared_event_codes}, "
            f"provider_assignments={revoked_assignments}, "
            f"clock_links={deactivated_clocks}"
        )
        if not apply:
            self.stdout.write("DRY-RUN — nothing modified. Re-run with --apply to write.")
        else:
            self.stdout.write("APPLIED — public walk-up link(s) taken down; historical data preserved.")
        self.stdout.write("=" * 72)
