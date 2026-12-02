"""Recap data-health audit — catch implausible numbers BEFORE they reach a
client deck.

Custom-recap KPIs come from free-text CustomFieldValue rows via label
matching (``recaps.report_service._accumulate_custom`` → the shared
``_consumers_sampled_from_fields`` matcher). That matcher is the
single-source-of-truth and is deliberately NOT re-implemented here — but
label matching over free text can still mis-parse (the SHB "2,208
consumers" incident: a descriptive field digit-mashed to 1960 before the
#848 fix). This command runs the REAL matcher over each custom recap and
flags results that can't be right:

  * conversion > 100%  (willing-to-purchase > consumers-sampled — impossible)
  * consumers-sampled  > --max-consumers   (default 1000 / single event)
  * cans or packs sold > --max-units       (default 5000 / single event)

READ-ONLY. Window defaults to the current calendar year (matching the
dashboard); ``--all-time`` / ``--year N`` override. ``--tenant-slug`` scopes
to one client; otherwise every tenant with custom recaps is scanned. With
``--email`` a digest of the flags goes to the Ignite team. Prod:
``/internal/cron/recap-data-health`` + the ``recap-data-health`` workflow.
"""

from __future__ import annotations

import datetime
import re
import time

from django.core.management.base import BaseCommand
from django.utils import timezone

CHUNK_SIZE = 500
DUPLICATE_EMAIL_GUARD_HOURS = 12

FESTIVAL_MAX_CONSUMERS = 10_000
FESTIVAL_MAX_UNITS = 15_000
CLUB_MAX_CONSUMERS = 3_500
CLUB_MAX_UNITS = 10_000

_FESTIVAL_RE = re.compile(
    r"\b("
    r"event\s+activation|festival|concert|music|breakaway|marathon|half\s*marathon|"
    r"5k|10k|run\s+club|race|expo|conference|convention|stadium|arena|tailgate|"
    r"tour|parade|pride|block\s+party|fair|rodeo|f1|grand\s+prix"
    r")\b",
    re.IGNORECASE,
)
_CLUB_RE = re.compile(
    r"\b(costco|sam'?s\s+club|bj'?s\s+wholesale|roadshow)\b",
    re.IGNORECASE,
)


def classify_recap_program(cr) -> str:
    """Classify a custom recap into ``'festival'``, ``'club'``, or ``'retail'``
    using already-joined fields (zero extra SQL queries)."""
    ev = getattr(cr, "event", None)
    etype = getattr(getattr(ev, "event_type", None), "name", "") or ""
    retailer = getattr(getattr(ev, "retailer", None), "name", "") or ""
    tmpl = getattr(getattr(cr, "custom_recap_template", None), "name", "") or ""
    ev_name = getattr(ev, "name", "") or ""
    recap_name = getattr(cr, "name", "") or ""
    haystack = " | ".join((etype, retailer, tmpl, ev_name, recap_name))
    if _FESTIVAL_RE.search(haystack):
        return "festival"
    if _CLUB_RE.search(haystack):
        return "club"
    return "retail"


def thresholds_for_program(
    program: str, *, base_max_consumers: int, base_max_units: int
) -> tuple[int, int]:
    if program == "festival":
        return (
            max(base_max_consumers, FESTIVAL_MAX_CONSUMERS),
            max(base_max_units, FESTIVAL_MAX_UNITS),
        )
    if program == "club":
        return (
            max(base_max_consumers, CLUB_MAX_CONSUMERS),
            max(base_max_units, CLUB_MAX_UNITS),
        )
    return base_max_consumers, base_max_units


class Command(BaseCommand):
    help = (
        "Flag custom recaps whose parsed KPIs are implausible "
        "(conversion >100%, absurd consumer/unit counts). Read-only."
    )

    def add_arguments(self, parser):
        parser.add_argument("--tenant-slug", default="", help="Scope to one tenant.")
        parser.add_argument("--year", type=int, default=None, help="Calendar year to scan.")
        parser.add_argument("--all-time", action="store_true", help="Scan every year.")
        parser.add_argument("--max-consumers", type=int, default=1000)
        parser.add_argument("--max-units", type=int, default=5000)
        parser.add_argument(
            "--unapproved-only",
            action="store_true",
            help="Only flag recaps that have not been approved yet.",
        )
        parser.add_argument(
            "--email", action="store_true",
            help="Email the flag digest to the Ignite team.",
        )
        parser.add_argument(
            "--force-email",
            action="store_true",
            help=(
                "Send the flag digest even if recap-data-health already "
                f"completed within the last {DUPLICATE_EMAIL_GUARD_HOURS}h."
            ),
        )

    def handle(self, *args, **opts):
        from django.db.models import Prefetch, Q

        from recaps import metric_mapping
        from recaps.models import (
            CustomFieldValue,
            CustomRecap,
            CustomRecapProductSample,
        )
        from recaps.report_service import (
            CampaignReportKpis,
            _accumulate_custom,
            implausibility_reasons,
        )
        from tenants.models import Tenant

        t0 = time.monotonic()
        w = self.stdout.write
        max_consumers = opts["max_consumers"]
        max_units = opts["max_units"]

        tenant = None
        if opts["tenant_slug"]:
            tenant = Tenant.objects.filter(slug=opts["tenant_slug"]).first()
            if tenant is None:
                w(f"no tenant with slug {opts['tenant_slug']!r}")
                return

        try:
            confirmed = metric_mapping.confirmed_metrics(
                tenant_id=tenant.id if tenant is not None else None
            )
        except Exception:  # noqa: BLE001
            confirmed = {}

        qs = (
            CustomRecap.objects.filter(archived_at__isnull=True)
            .select_related(
                "event",
                "event__tenant",
                "event__event_type",
                "event__retailer",
                "custom_recap_template",
                "ambassador__user",
            )
            .defer(
                "store_suggestions",
                "location_fill",
                "submit_checks",
                "store_signals",
            )
            .prefetch_related(
                Prefetch(
                    "custom_field_value",
                    queryset=(
                        CustomFieldValue.objects.select_related("custom_field")
                        .only(
                            "id",
                            "custom_recap_id",
                            "custom_field_id",
                            "value",
                            "custom_field__id",
                            "custom_field__name",
                        )
                        .order_by("id")
                    ),
                ),
                Prefetch(
                    "custom_recap_product_sample",
                    queryset=CustomRecapProductSample.objects.only(
                        "id",
                        "custom_recap_id",
                        "quantity",
                    ).order_by("id"),
                ),
            )
            .order_by("id")
        )

        if tenant is not None:
            qs = qs.filter(event__tenant=tenant)
        if opts.get("unapproved_only"):
            qs = qs.filter(approved=False)

        if not opts["all_time"]:
            year = opts["year"] or timezone.localdate().year
            start = timezone.make_aware(datetime.datetime(year, 1, 1))
            end = timezone.make_aware(datetime.datetime(year + 1, 1, 1))
            # Window on the event's date (fallback start_time), matching the
            # dashboard's event-date basis.
            qs = qs.filter(
                Q(event__date__gte=start, event__date__lt=end)
                | Q(event__start_time__gte=start, event__start_time__lt=end)
            )
            scope = f"year {year}"
        else:
            scope = "all-time"

        flags: list[dict] = []
        scanned = 0
        for cr in qs.iterator(chunk_size=CHUNK_SIZE):
            scanned += 1
            program = classify_recap_program(cr)
            eff_consumers, eff_units = thresholds_for_program(
                program,
                base_max_consumers=max_consumers,
                base_max_units=max_units,
            )
            try:
                kpis = CampaignReportKpis()
                _accumulate_custom(cr, kpis, confirmed)
            except Exception as exc:  # noqa: BLE001 — never let one recap abort
                flags.append(self._flag(cr, "parse-error", repr(exc)[:120], program=program))
                continue

            reasons = implausibility_reasons(
                kpis, max_consumers=eff_consumers, max_units=eff_units
            )
            if reasons:
                flags.append(self._flag(cr, "; ".join(reasons), None, program=program))

        # Actionable triage first: unapproved recaps ahead of already-approved historical rows.
        flags.sort(key=lambda item: (bool(item.get("approved")), -int(item["id"])))
        needs_review = [f for f in flags if not f.get("approved")]
        historical = [f for f in flags if f.get("approved")]

        elapsed_s = time.monotonic() - t0
        w("")
        w(f"scope      : {scope}")
        w(f"scanned    : {scanned} custom recap(s)")
        w(f"flagged    : {len(flags)}")
        w(f"needs_review: {len(needs_review)}")
        w(f"historical : {len(historical)}")
        w(f"elapsed    : {elapsed_s:.2f}s")
        for f in flags:
            status_tag = "APPROVED" if f.get("approved") else "NEEDS REVIEW"
            prog_tag = f.get("program") or "retail"
            w(
                f"  ⚑ #{f['id']} [{status_tag} · {prog_tag}] "
                f"{f['tenant']} · {f['event']} · {f['ba']} — {f['reason']}"
            )

        if flags and opts["email"]:
            if (
                not opts.get("force_email")
                and not opts["tenant_slug"]
                and self._recent_successful_cron_run(hours=DUPLICATE_EMAIL_GUARD_HOURS)
            ):
                w(
                    "Flag digest skipped (recap-data-health already succeeded "
                    f"within the last {DUPLICATE_EMAIL_GUARD_HOURS}h; "
                    "pass --force-email to override)."
                )
            else:
                self._send_digest(flags, scope)
                w(self.style.SUCCESS("Flag digest emailed."))

    def _recent_successful_cron_run(self, *, hours: int) -> bool:
        try:
            from digest.models import CronRun

            cutoff = timezone.now() - datetime.timedelta(hours=hours)
            return CronRun.objects.filter(
                name="recap-data-health",
                last_ok=True,
                last_run_at__gte=cutoff,
            ).exists()
        except Exception:  # noqa: BLE001
            return False

    def _flag(
        self, cr, reason: str, extra: str | None, *, program: str = "retail"
    ) -> dict:
        amb = getattr(cr, "ambassador", None)
        user = getattr(amb, "user", None) if amb else None
        who = (f"{user.first_name} {user.last_name}".strip() if user else "") or "?"
        ev = getattr(cr, "event", None)
        return {
            "id": cr.id,
            "uuid": str(cr.uuid),
            "approved": bool(getattr(cr, "approved", False)),
            "program": program,
            "tenant": getattr(getattr(ev, "tenant", None), "name", "") or "",
            "event": getattr(ev, "name", "") or "(no event)",
            "ba": who,
            "reason": reason + (f" [{extra}]" if extra else ""),
        }

    def _send_digest(self, flags: list[dict], scope: str) -> None:
        import html as _html

        from tenants.support import _resolve_ignite_recipients
        from utils.mailer import Envelope, Mailer

        recipients = _resolve_ignite_recipients()
        if not recipients:
            self.stdout.write("  [digest] No Ignite recipients — skipped.")
            return

        needs_review = [f for f in flags if not f.get("approved")]
        historical = [f for f in flags if f.get("approved")]

        def _render_table(items: list[dict]) -> str:
            rows = "".join(
                "<tr>"
                f"<td>#{f['id']}</td>"
                f"<td>{_html.escape((f.get('program') or 'retail').title())}</td>"
                f"<td>{_html.escape(f['tenant'])}</td>"
                f"<td>{_html.escape(f['event'])}</td>"
                f"<td>{_html.escape(f['ba'])}</td>"
                f"<td>{_html.escape(f['reason'])}</td>"
                "</tr>"
                for f in items
            )
            return (
                '<table cellpadding="6" style="border-collapse:collapse;margin-bottom:16px" border="1">'
                "<tr><th>Recap</th><th>Program</th><th>Client</th><th>Event</th><th>BA</th><th>Why flagged</th></tr>"
                f"{rows}</table>"
            )

        sections_html = ""
        if needs_review:
            sections_html += (
                f'<h3 style="margin:14px 0 6px;color:#b45309">'
                f"Needs Review — Unapproved ({len(needs_review)})</h3>"
                f"{_render_table(needs_review)}"
            )
        if historical:
            sections_html += (
                f'<h3 style="margin:14px 0 6px;color:#555">'
                f"Historical — Already Approved ({len(historical)})</h3>"
                f"{_render_table(historical)}"
            )

        if needs_review and historical:
            subject = (
                f"[Spark] {len(needs_review)} unapproved recap(s) need number review "
                f"(+{len(historical)} historical) ({scope})"
            )
        elif needs_review:
            subject = (
                f"[Spark] {len(needs_review)} unapproved recap(s) with suspect numbers ({scope})"
            )
        else:
            subject = (
                f"[Spark] {len(historical)} approved recap(s) with suspect numbers ({scope})"
            )

        body = f"""
        <h2 style="margin:0 0 8px">{len(flags)} recap(s) with suspect numbers ({scope})</h2>
        <p style="margin:0 0 12px;color:#555">Program-aware thresholds applied
          (Retail &le;1,000 consumers, Club/Roadshow &le;3,500, Festival/Event Activation &le;10,000;
          conversion &gt;100% always flagged). Unapproved recaps are listed first so they can be
          fixed before reaching client reports.</p>
        {sections_html}
        <p style="color:#888;margin-top:12px">Recap data-health audit &middot; read-only.
          Fix the recap's field value to clear the flag.</p>
        """

        class _HealthMailer(Mailer):
            def envelope(self) -> Envelope:
                return Envelope(
                    subject=subject,
                    html=body,
                    to_emails=recipients,
                )

        _HealthMailer().send_now()
