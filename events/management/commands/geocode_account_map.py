"""Give Account Map requests a position when nothing else does.

    python manage.py geocode_account_map [--tenant ID] [--limit 300]
        [--sleep 0.1] [--apply]

SAFE: DRY RUN BY DEFAULT. Without ``--apply`` it only counts and lists what
it would look up, and makes no Google calls at all.

Why: the Account Map draws a request from the request's own coordinates, else
from one of its events (the event's coordinates, or the ``EventMapPoint``
that ``geocode_events`` looks up for events dated a couple of days back to two
weeks ahead). A request with a street address but no coordinates and no
placed event — an older request whose events predate the event cron, or a
future one with no event yet — is never drawn.

What it does with ``--apply``: for each such request (soft-deleted ones are
skipped), asks Google once where its address is and stores the answer in
``RequestMapPoint``. It never writes ``Request.coordinates``.

  * an answer already held for the same address — from another request, an
    event's ``EventMapPoint`` or a brand's uploaded account list — is reused
    and costs no lookup;
  * an address Google cannot place is remembered (``not_found``) and not asked
    again until its text changes;
  * ``--sleep`` seconds pass between Google calls (rate limit);
  * no key / quota / network failures store nothing and are retried next run;
    three in a row end the run early.

Prints request and tenant ids only, never addresses.
"""

from __future__ import annotations

import time
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from events import geocoding
from events.map_points import event_map_point_details
from events.us_state_bounds import point_matches_expected_state, trusted_account_map_point

MAX_CONSECUTIVE_FAILURES = 3


class Command(BaseCommand):
    help = (
        "Look up Account Map positions (RequestMapPoint) for requests with an "
        "address and no position. Dry run unless --apply."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant", type=int, default=None, help="Only this tenant id.")
        parser.add_argument(
            "--limit", type=int, default=300, help="Most requests to look up in one run."
        )
        parser.add_argument(
            "--max-seconds",
            type=int,
            default=300,
            help="Start no other lookup after this long. 0 = no limit.",
        )
        parser.add_argument(
            "--sleep",
            type=float,
            default=0.1,
            help="Seconds to wait between Google lookups.",
        )
        parser.add_argument(
            "--apply", action="store_true", help="Look up and store. Without it: dry run."
        )
        parser.add_argument(
            "--verbose-ids",
            action="store_true",
            help="List each request id and what would happen to it.",
        )

    # ── finding the work ─────────────────────────────────────────────

    @staticmethod
    def _obj_state_code(obj) -> str:
        loc = getattr(obj, "location", None)
        ret_loc = getattr(getattr(obj, "retailer", None), "location", None)
        st = (
            getattr(obj, "state", None)
            or getattr(loc, "state", None)
            or getattr(ret_loc, "state", None)
        )
        return (getattr(st, "code", None) or "").strip().upper()

    def _candidates(self, tenant_id):
        """Requests the map cannot draw today, plus why the rest are skipped."""
        from events.models import Event, Request, RequestMapPoint
        from events.recap_store_geocoder import gather_request_store_context

        qs = (
            Request.objects.filter(deleted_at__isnull=True)
            .select_related(
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
            )
            .only(
                "id",
                "tenant_id",
                "name",
                "address",
                "coordinates",
                "retailer_id",
                "retailer_name",
                "retailer_address",
                "retailer__name",
                "retailer__location__name",
                "retailer__location__state__code",
                "retailer__location__state__name",
                "location__name",
                "location__state__code",
                "location__state__name",
                "state__code",
                "state__name",
            )
            .order_by("id")
        )
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        requests = list(qs)

        unplaced = [
            r
            for r in requests
            if trusted_account_map_point(r, state_code=self._obj_state_code(r)) is None
        ]
        req_states = {r.pk: self._obj_state_code(r) for r in unplaced}
        events = list(
            Event.objects.filter(request_id__in=[r.pk for r in unplaced])
            .select_related("state", "location__state")
            .only(
                "id",
                "request_id",
                "coordinates",
                "address",
                "state__code",
                "location__state__code",
            )
        )
        ev_details = event_map_point_details(events)
        placed_by_event = {
            ev.request_id
            for ev in events
            if ev.id in ev_details
            and point_matches_expected_state(
                ev_details[ev.id].lat,
                ev_details[ev.id].lng,
                expected_state=(
                    getattr(getattr(ev, "state", None), "code", None)
                    or getattr(
                        getattr(getattr(ev, "location", None), "state", None),
                        "code",
                        None,
                    )
                    or req_states.get(ev.request_id, "")
                ),
                raw_address=ev.address,
                resolved_address=ev_details[ev.id].resolved_address,
            )
        }
        stored = {
            row.request_id: row
            for row in RequestMapPoint.objects.filter(
                request_id__in=[r.pk for r in unplaced]
            )
        }

        tally = Counter(total=len(requests))
        todo = []  # (request, digest, ctx)
        for req in requests:
            if trusted_account_map_point(req, state_code=self._obj_state_code(req)) is not None:
                tally["has_own_position"] += 1
                continue
            if req.pk in placed_by_event:
                tally["placed_by_event"] += 1
                continue
            ctx = gather_request_store_context(req)
            row = stored.get(req.pk)
            if (
                row is not None
                and row.address_hash == ctx.digest
                and (
                    row.status != RequestMapPoint.STATUS_OK
                    or point_matches_expected_state(
                        row.lat,
                        row.lng,
                        expected_state=ctx.state_code,
                        raw_address=ctx.raw_address,
                        resolved_address=row.resolved_address,
                    )
                )
            ):
                tally["already_looked_up"] += 1
                continue
            if not ctx.has_place_signal:
                tally["no_street_address"] += 1
                continue
            todo.append((req, ctx.digest, ctx))
        return todo, tally

    def _event_candidates(self, tenant_id):
        """Request-less filed-recap Events the map cannot draw today."""
        from django.db.models import Exists, OuterRef

        from events.models import Event, EventMapPoint
        from events.recap_store_geocoder import gather_event_store_contexts
        from recaps.filed import custom_filed_q, legacy_filed_q
        from recaps.models import CustomRecap, Recap

        has_filed = Exists(
            Recap.objects.filter(
                event_id=OuterRef("pk"), archived_at__isnull=True
            ).filter(legacy_filed_q())
        ) | Exists(
            CustomRecap.objects.filter(
                event_id=OuterRef("pk"), archived_at__isnull=True
            ).filter(custom_filed_q())
        )
        qs = (
            Event.objects.filter(request_id__isnull=True)
            .exclude(co_activation_host__request__deleted_at__isnull=False)
            .filter(has_filed)
            .select_related(
                "retailer",
                "retailer__location",
                "retailer__location__state",
                "location",
                "location__state",
                "state",
            )
            .only(
                "id",
                "tenant_id",
                "name",
                "address",
                "coordinates",
                "retailer_id",
                "retailer__name",
                "retailer__location__name",
                "retailer__location__state__code",
                "retailer__location__state__name",
                "location__name",
                "location__state__code",
                "location__state__name",
                "state__code",
                "state__name",
            )
            .order_by("id")
        )
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        events = list(qs)
        tally = Counter(total=len(events))
        if not events:
            return [], tally

        unplaced = [
            ev
            for ev in events
            if trusted_account_map_point(ev, state_code=self._obj_state_code(ev)) is None
        ]
        tally["has_own_position"] = len(events) - len(unplaced)
        if not unplaced:
            return [], tally

        stored = {
            row.event_id: row
            for row in EventMapPoint.objects.filter(
                event_id__in=[ev.pk for ev in unplaced]
            )
        }
        contexts = gather_event_store_contexts(unplaced)
        todo = []
        for ev in unplaced:
            ctx = contexts[int(ev.pk)]
            row = stored.get(ev.pk)
            if (
                row is not None
                and row.address_hash == ctx.digest
                and (
                    row.status != EventMapPoint.STATUS_OK
                    or point_matches_expected_state(
                        row.lat,
                        row.lng,
                        expected_state=ctx.state_code,
                        raw_address=ctx.raw_address,
                        resolved_address=row.resolved_address,
                    )
                )
            ):
                tally["already_looked_up"] += 1
                continue
            if not ctx.has_place_signal:
                tally["no_place_signal"] += 1
                continue
            todo.append((ev, ctx.digest, ctx))
        return todo, tally

    @staticmethod
    def _known_answers(digests):
        """Answers already held for these address/context hashes, from any table."""
        from events.recap_store_geocoder import load_known_store_answers

        return load_known_store_answers(digests)

    # ── running ──────────────────────────────────────────────────────

    def handle(self, *args, **opts):
        from events.models import EventMapPoint, RequestMapPoint
        from events.recap_store_geocoder import (
            resolve_store_context,
            save_event_map_point,
            save_request_map_point,
        )

        apply = bool(opts.get("apply"))
        tenant_id = opts.get("tenant")
        limit = max(0, int(opts.get("limit") or 0))
        pause = max(0.0, float(opts.get("sleep") or 0.0))
        verbose = bool(opts.get("verbose_ids"))
        budget = max(0, int(opts.get("max_seconds") or 0))
        started = time.monotonic()

        self.stdout.write(
            ("APPLY" if apply else "DRY RUN — nothing is looked up or stored")
            + (f", tenant {tenant_id}" if tenant_id else ", all tenants")
        )

        req_todo, req_tally = self._candidates(tenant_id)
        ev_todo, ev_tally = self._event_candidates(tenant_id)
        all_digests = {d for _r, d, _c in req_todo} | {d for _e, d, _c in ev_todo}
        known = self._known_answers(all_digests)

        reusable_req = [(r, d, c) for r, d, c in req_todo if d in known]
        lookup_req = [(r, d, c) for r, d, c in req_todo if d not in known]
        distinct_addresses = len({d for _r, d, _c in lookup_req})
        by_tenant = Counter(r.tenant_id for r, _d, _c in req_todo)

        self.stdout.write(
            f"Requests: {req_tally['total']} live. "
            f"{req_tally['has_own_position']} have their own position, "
            f"{req_tally['placed_by_event']} are placed by an event, "
            f"{req_tally['already_looked_up']} were already looked up, "
            f"{req_tally['no_street_address']} have no street address."
        )
        self.stdout.write(
            f"Without a position: {len(req_todo)} request(s) — "
            f"{len(reusable_req)} can reuse a stored answer, "
            f"{len(lookup_req)} need a lookup "
            f"({distinct_addresses} distinct address(es))."
        )
        for tid, n in sorted(by_tenant.items(), key=lambda kv: (-kv[1], kv[0])):
            self.stdout.write(f"  tenant {tid}: {n}")

        reusable_ev = [(e, d, c) for e, d, c in ev_todo if d in known]
        lookup_ev = [(e, d, c) for e, d, c in ev_todo if d not in known]
        if lookup_req or lookup_ev:  # the check is itself a paid lookup
            self.stdout.write(geocoding.geocoding_status())
        if ev_tally["total"]:
            ev_distinct = len({d for _e, d, _c in lookup_ev})
            self.stdout.write(
                f"Filed-recap events (no request): {ev_tally['total']} live. "
                f"{ev_tally['has_own_position']} have their own position, "
                f"{ev_tally['already_looked_up']} were already looked up, "
                f"{ev_tally['no_place_signal']} have no store signal."
            )
            self.stdout.write(
                f"Without a position (events): {len(ev_todo)} event(s) — "
                f"{len(reusable_ev)} can reuse a stored answer, "
                f"{len(lookup_ev)} need a lookup "
                f"({ev_distinct} distinct context(s))."
            )

        if not apply:
            if verbose:
                for req, digest, _ctx in req_todo:
                    what = "reuse" if digest in known else "look up"
                    self.stdout.write(f"request {req.pk} tenant {req.tenant_id}: would {what}")
                for ev, digest, _ctx in ev_todo:
                    what = "reuse" if digest in known else "look up"
                    self.stdout.write(f"event {ev.pk} tenant {ev.tenant_id}: would {what}")
            total_distinct = len({d for _o, d, _c in lookup_req + lookup_ev})
            self.stdout.write(
                f"Dry run: {len(reusable_req) + len(reusable_ev)} would reuse, "
                f"{min(total_distinct, limit)} Google lookup(s) within --limit {limit}."
            )
            return

        stored_ok = stored_not_found = reused = failed = 0
        lookups = streak = 0
        stopped = ""
        work_items = (
            [("req", r, d, c) for r, d, c in reusable_req]
            + [("ev", e, d, c) for e, d, c in reusable_ev]
            + [("req", r, d, c) for r, d, c in lookup_req]
            + [("ev", e, d, c) for e, d, c in lookup_ev]
        )
        for kind, obj, digest, ctx in work_items:
            label = (
                f"request {obj.pk} tenant {obj.tenant_id}"
                if kind == "req"
                else f"event {obj.pk} tenant {obj.tenant_id}"
            )
            in_known = digest in known
            out_of_time = budget and time.monotonic() - started > budget
            if not in_known and (stopped or out_of_time or lookups >= limit):
                failed += 1 if stopped else 0
                continue
            if not in_known and lookups and pause:
                time.sleep(pause)
            res = resolve_store_context(
                ctx, known=known, lookup_fn=geocoding.lookup_address
            )
            if not res.used_cache:
                lookups += 1
            if res.outcome == geocoding.OK and res.point is not None:
                if kind == "req":
                    save_request_map_point(int(obj.pk), digest, res)
                else:
                    save_event_map_point(int(obj.pk), digest, res)
                if res.used_cache:
                    reused += 1
                else:
                    known[digest] = (
                        RequestMapPoint.STATUS_OK,
                        res.point[0],
                        res.point[1],
                        res.resolved_name,
                        res.resolved_address,
                    )
                    stored_ok += 1
                    streak = 0
            elif res.outcome == geocoding.NOT_FOUND:
                if kind == "req":
                    save_request_map_point(int(obj.pk), digest, res)
                else:
                    save_event_map_point(int(obj.pk), digest, res)
                if res.used_cache:
                    reused += 1
                else:
                    known[digest] = (
                        EventMapPoint.STATUS_NOT_FOUND,
                        None,
                        None,
                        "",
                        "",
                    )
                    stored_not_found += 1
                    streak = 0
                    self.stdout.write(f"{label}: not found ({res.detail})")
            else:
                failed += 1
                streak += 1
                self.stdout.write(f"{label}: lookup failed, retried next run ({res.detail})")
                if res.outcome == geocoding.NO_KEY:
                    stopped = "no Google key"
                elif streak >= MAX_CONSECUTIVE_FAILURES:
                    stopped = "Google lookups are failing"
        left = sum(1 for _o, d, _c in lookup_req + lookup_ev if d not in known)
        self.stdout.write(
            f"Done: {stored_ok} found, {stored_not_found} not found, {reused} reused, "
            f"{failed} failed, {lookups} Google lookup(s), {left} left for the next run"
            + (f" (stopped: {stopped})" if stopped else "")
            + "."
        )
        if stopped:
            raise CommandError(stopped)

    @staticmethod
    def _store(request, digest, status, lat, lng) -> None:
        from events.models import RequestMapPoint

        RequestMapPoint.objects.update_or_create(
            request_id=request.pk,
            defaults={
                "lat": lat,
                "lng": lng,
                "source": RequestMapPoint.SOURCE_GEOCODED,
                "address_hash": digest,
                "status": status,
            },
        )
