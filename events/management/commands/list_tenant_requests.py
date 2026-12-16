"""List a tenant's requests in a date window — read-only, for identifying rows.

Written for "which Torch requests came in via the public form today?", which
matters because the Torch Sheet backfill takes explicit ids and will happily
append an admin-created or bulk-imported row if you hand it one. The sheet is
only supposed to carry public spark-form submissions, so picking the ids has to
be done with eyes open.

There is NO stored flag saying "this came from the public form" — the guard in
`utils.torch_public_form_sheet` keys off the slug passed at call time, which is
gone by the time you're looking at the row afterwards. So this prints the three
signals that actually distinguish them, and lets a human decide:

  created_by    public-form submissions have no authenticated creator
  requestor_email  the form collects it; admin creates usually don't
  created_at    when it was submitted, in the tenant's own local time

Scoped by SUBMISSION time (created_at), not event date — "submitted today" is
the question being asked.

Read-only. Nothing is written.

Usage::

    python manage.py list_tenant_requests --tenant-id 17 --days 1
    python manage.py list_tenant_requests --tenant-id 17 --since 2026-08-24
"""

from __future__ import annotations

import datetime as _dt

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


class Command(BaseCommand):
    help = "List a tenant's requests by submission date (read-only)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant-id", dest="tenant_id", type=int, required=True,
            help="Tenant to list. Id only — names are ambiguous.",
        )
        parser.add_argument(
            "--days", type=int, default=None,
            help="Look back this many days from now (1 = today so far).",
        )
        parser.add_argument("--since", default="", help="YYYY-MM-DD (inclusive).")
        parser.add_argument("--until", default="", help="YYYY-MM-DD (inclusive).")
        parser.add_argument(
            "--public-only", dest="public_only", action="store_true",
            help="Only rows that look like public-form submissions "
                 "(no created_by, requestor_email present).",
        )

    # ------------------------------------------------------------------

    def handle(self, *args, **opts):
        from django.db.models import Exists, OuterRef

        from ambassadors.models import AmbassadorEvent, Attendance
        from events.models import Event, Request
        from recaps.models import CustomRecap, Recap
        from tenants.models import Tenant
        from utils.geocoding import has_valid_coordinates

        tenant = Tenant.objects.filter(id=opts["tenant_id"]).first()
        if tenant is None:
            raise CommandError(f"No tenant with id={opts['tenant_id']}.")

        now = timezone.now()
        if opts["days"]:
            start = now - _dt.timedelta(days=opts["days"])
            end = None
        else:
            if not opts["since"]:
                raise CommandError("Pass --days or --since.")
            try:
                start = timezone.make_aware(
                    _dt.datetime.combine(
                        _dt.date.fromisoformat(opts["since"]), _dt.time.min
                    )
                )
                end = (
                    timezone.make_aware(
                        _dt.datetime.combine(
                            _dt.date.fromisoformat(opts["until"]), _dt.time.max
                        )
                    )
                    if opts["until"]
                    else None
                )
            except ValueError as exc:
                raise CommandError(f"Dates must be YYYY-MM-DD: {exc}") from exc

        qs = (
            Request.objects.filter(tenant_id=tenant.id, created_at__gte=start)
            .select_related("request_type", "created_by")
            .order_by("created_at")
        )
        if end:
            qs = qs.filter(created_at__lte=end)

        rows = list(qs)
        all_events = list(
            Event.objects.filter(tenant_id=tenant.id)
            .annotate(
                has_punches=Exists(Attendance.objects.filter(event_id=OuterRef("pk"))),
                has_custom_recap=Exists(CustomRecap.objects.filter(event_id=OuterRef("pk"))),
                has_legacy_recap=Exists(Recap.objects.filter(event_id=OuterRef("pk"))),
                has_bookings=Exists(AmbassadorEvent.objects.filter(event_id=OuterRef("pk"))),
            )
            .only("id", "request_id", "name", "date", "address", "coordinates")
            .order_by("date", "id")
        )
        events_by_request: dict[int, list] = {}
        orphan_events: list = []
        for ev in all_events:
            if ev.request_id is None:
                orphan_events.append(ev)
            else:
                events_by_request.setdefault(ev.request_id, []).append(ev)

        self.stdout.write("=" * 78)
        self.stdout.write(
            f"TENANT : [{tenant.id}] {tenant.name}\n"
            f"WINDOW : created_at >= {start:%Y-%m-%d %H:%M} UTC"
            + (f"  ..  {end:%Y-%m-%d %H:%M} UTC" if end else "  (to now)")
        )
        self.stdout.write("=" * 78)

        shown = 0
        for r in rows:
            creator = getattr(r.created_by, "email", None)
            looks_public = not creator and bool(r.requestor_email)
            if opts["public_only"] and not looks_public:
                continue
            shown += 1
            tag = "PUBLIC-FORM?" if looks_public else "admin/bulk"
            self.stdout.write("")
            self.stdout.write(
                f"  id={r.id}  {tag}  deleted={'YES' if r.deleted_at else 'no'}\n"
                f"     uuid          : {r.uuid}\n"
                f"     submitted_at  : {r.created_at:%Y-%m-%d %H:%M} UTC\n"
                f"     type          : {getattr(r.request_type, 'name', '-')}\n"
                f"     created_by    : {creator or '(none — unauthenticated)'}\n"
                f"     requestor     : {r.requestor_email or '-'}\n"
                f"     event date    : {r.date or '-'}\n"
                f"     address       : {(r.address or '')[:58]}"
            )
            for ev in events_by_request.get(r.id, []):
                has_recap = bool(ev.has_custom_recap or ev.has_legacy_recap)
                has_coords = has_valid_coordinates(ev.coordinates)
                self.stdout.write(
                    f"     event id={ev.id} date={ev.date or '-'} "
                    f"coords={has_coords} bookings={bool(ev.has_bookings)} "
                    f"punches={bool(ev.has_punches)} recap={has_recap} "
                    f"addr={(ev.address or '')[:58]}"
                )

        if orphan_events:
            self.stdout.write("")
            self.stdout.write(f"ORPHAN / WALK-IN EVENTS (request_id IS NULL): {len(orphan_events)}")
            for ev in orphan_events:
                has_recap = bool(ev.has_custom_recap or ev.has_legacy_recap)
                has_coords = has_valid_coordinates(ev.coordinates)
                self.stdout.write(
                    f"  orphan event id={ev.id} date={ev.date or '-'} "
                    f"coords={has_coords} bookings={bool(ev.has_bookings)} "
                    f"punches={bool(ev.has_punches)} recap={has_recap} "
                    f"name={(ev.name or '')[:45]} addr={(ev.address or '')[:58]}"
                )

        self.stdout.write("")
        self.stdout.write("=" * 78)
        self.stdout.write(
            f"{shown} request(s) shown of {len(rows)} in window.\n"
            "PUBLIC-FORM? is a heuristic (no created_by + requestor_email set), "
            "not a stored flag — confirm before feeding ids to a Sheet backfill."
        )
        self.stdout.write("IDS: " + ",".join(
            str(r.id) for r in rows
            if (not getattr(r.created_by, "email", None) and r.requestor_email)
        ))
        self.stdout.write("=" * 78)
