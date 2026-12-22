"""
Admin digest aggregator.

Pulls together what the ops team cares about — pending requests
that need a call, upcoming shifts in the next 7 days, and unfiled
recaps — into a single per-tenant snapshot. The mailer template
renders this dict directly so the shape is the public contract.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from ambassadors.models import AmbassadorEvent
from events.cancelled import active_event_q
from events.missing_recaps_gate import missing_recaps_disabled_for_tenant
from events.models import Event, Request
from events.outbound_policy import apply_outbound_policy
from recaps.models import CustomRecap, Recap
from tenants.models import Tenant, TenantedUser, Role


# Tunables — keep the digest concise. Bigger numbers make the email
# noisy + slow.
MAX_PER_SECTION = 10
PENDING_AGE_HOURS = 24
UNFILED_RECAP_GRACE_HOURS = 4
UPCOMING_WINDOW_DAYS = 7

# Both digest cron entrypoints route through active_tenants() so a retired
# client (archived by renaming the tenant with an "[ARCHIVED]" prefix) never
# gets digest / exec-summary email. The convention lives on the model now —
# see Tenant.active(). An explicit --tenant-id still targets any tenant on
# purpose (e.g. a deliberate one-off resend).
def active_tenants():
    """Tenants that haven't been archived-by-convention. See Tenant.active()."""
    return Tenant.active()


@dataclass
class DigestSection:
    label: str  # "PENDING APPROVALS · >24H"
    tone: str   # "orange" / "gold" / "sky"
    count: int
    rows: list[dict] = field(default_factory=list)


@dataclass
class TenantDigest:
    tenant_id: int
    tenant_name: str
    pending_approvals: DigestSection
    upcoming_shifts: DigestSection
    unfiled_recaps: DigestSection
    generated_at: str
    window_label: str  # "Daily" or "Weekly"

    @property
    def is_empty(self) -> bool:
        return (
            self.pending_approvals.count == 0
            and self.upcoming_shifts.count == 0
            and self.unfiled_recaps.count == 0
        )

    @property
    def total_action_items(self) -> int:
        return (
            self.pending_approvals.count
            + self.unfiled_recaps.count
        )


def _slug(s: str | None) -> str:
    return (s or "").lower()


def _request_label(request: Request) -> str:
    retailer = getattr(request, "retailer", None)
    return (
        getattr(retailer, "name", None)
        or request.name
        or f"Request {request.id}"
    )


def _request_market(request: Request) -> str:
    retailer = getattr(request, "retailer", None)
    loc = getattr(retailer, "location", None) if retailer else None
    state = getattr(loc, "state", None) if loc else None
    parts = []
    if loc and getattr(loc, "name", None):
        parts.append(loc.name)
    if state and getattr(state, "code", None):
        parts.append(state.code)
    return ", ".join(parts) or "—"


def build_pending_approvals(tenant: Tenant) -> DigestSection:
    """Requests still pending past the SLA cutoff (default: 24h)."""
    cutoff = timezone.now() - datetime.timedelta(hours=PENDING_AGE_HOURS)
    qs = (
        Request.objects.filter(
            tenant=tenant,
            status__slug="pending",
            deleted_at__isnull=True,
        )
        .filter(created_at__lte=cutoff)
        .select_related("retailer", "retailer__location", "retailer__location__state", "status")
        .order_by("created_at")
    )
    rows = []
    for r in qs[:MAX_PER_SECTION]:
        rows.append(
            {
                "id": r.id,
                "uuid": str(r.uuid),
                "label": _request_label(r),
                "market": _request_market(r),
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "age_hours": int(
                    (timezone.now() - r.created_at).total_seconds() / 3600
                )
                if r.created_at
                else None,
            }
        )
    return DigestSection(
        label=f"PENDING · OPEN >{PENDING_AGE_HOURS}H",
        tone="orange",
        count=qs.count(),
        rows=rows,
    )


def build_upcoming_shifts(tenant: Tenant, *, days: int = UPCOMING_WINDOW_DAYS) -> DigestSection:
    """Confirmed events (accepted AmbassadorEvent rows) starting in
    the next `days`. Surfaces what the ops team is on the hook for.
    """
    now = timezone.now()
    cutoff = now + datetime.timedelta(days=days)
    qs = (
        AmbassadorEvent.objects.filter(
            active_event_q("event__"),
            tenant=tenant,
            is_approved=True,
            event__start_time__gte=now,
            event__start_time__lte=cutoff,
        )
        .select_related(
            "event",
            "event__retailer",
            "event__retailer__location",
            "event__retailer__location__state",
            "ambassador",
            "ambassador__user",
        )
        .order_by("event__start_time")
    )
    rows = []
    for ae in qs[:MAX_PER_SECTION]:
        ev = ae.event
        retailer = getattr(ev, "retailer", None)
        loc = getattr(retailer, "location", None) if retailer else None
        state = getattr(loc, "state", None) if loc else None
        rows.append(
            {
                "id": ae.id,
                "uuid": str(ae.uuid),
                "event_label": getattr(ev, "name", None) or "(shift)",
                "venue": getattr(retailer, "name", None) or "—",
                "market": ", ".join(
                    p
                    for p in [
                        getattr(loc, "name", None),
                        getattr(state, "code", None),
                    ]
                    if p
                )
                or "—",
                "start_time": ev.start_time.isoformat() if ev.start_time else None,
                "ba_name": " ".join(
                    p
                    for p in [
                        getattr(ae.ambassador.user, "first_name", None),
                        getattr(ae.ambassador.user, "last_name", None),
                    ]
                    if p
                )
                or (getattr(ae.ambassador.user, "email", None) or "—"),
            }
        )
    return DigestSection(
        label=f"UPCOMING · NEXT {days}D",
        tone="lime",
        count=qs.count(),
        rows=rows,
    )


def build_unfiled_recaps(tenant: Tenant) -> DigestSection:
    """Events whose end_time has passed by ≥ grace hours but no
    Recap or CustomRecap has been submitted yet.
    """
    label = f"UNFILED RECAPS · >{UNFILED_RECAP_GRACE_HOURS}H PAST END"
    if missing_recaps_disabled_for_tenant(tenant):
        return DigestSection(label=label, tone="gold", count=0, rows=[])

    cutoff = timezone.now() - datetime.timedelta(hours=UNFILED_RECAP_GRACE_HOURS)
    has_legacy = Exists(
        Recap.objects.filter(
            event_id=OuterRef("pk"),
            submited_at__isnull=False,
        )
    )
    has_custom = Exists(
        CustomRecap.objects.filter(
            event_id=OuterRef("pk"),
            submitted_at__isnull=False,
            archived_at__isnull=True,
        )
    )
    qs = (
        Event.objects.filter(
            active_event_q(""),
            tenant=tenant,
            end_time__lte=cutoff,
            co_activation_host__isnull=True,
        )
        .annotate(_has_legacy_recap=has_legacy, _has_custom_recap=has_custom)
        .filter(_has_legacy_recap=False, _has_custom_recap=False)
        .select_related("retailer", "retailer__location", "retailer__location__state")
        .order_by("-end_time")
    )
    # Shifts staff dismissed as owing no recap are not unfiled.
    from recaps.dismissals import exclude_dismissed_events

    qs = exclude_dismissed_events(qs)
    rows = []
    for ev in qs[:MAX_PER_SECTION]:
        retailer = getattr(ev, "retailer", None)
        loc = getattr(retailer, "location", None) if retailer else None
        state = getattr(loc, "state", None) if loc else None
        rows.append(
            {
                "id": ev.id,
                "uuid": str(ev.uuid),
                "label": getattr(ev, "name", None) or "(event)",
                "venue": getattr(retailer, "name", None) or "—",
                "market": ", ".join(
                    p
                    for p in [
                        getattr(loc, "name", None),
                        getattr(state, "code", None),
                    ]
                    if p
                )
                or "—",
                "ended_at": ev.end_time.isoformat() if ev.end_time else None,
            }
        )
    return DigestSection(
        label=label,
        tone="gold",
        count=qs.count(),
        rows=rows,
    )


def build_tenant_digest(
    tenant: Tenant,
    *,
    window_label: str = "Daily",
    upcoming_days: int = UPCOMING_WINDOW_DAYS,
) -> TenantDigest:
    """Aggregate everything for one tenant. Pure function — no side
    effects, no email send. Caller decides whether to skip empty
    digests, send to which recipients, etc.
    """
    return TenantDigest(
        tenant_id=tenant.id,
        tenant_name=tenant.name,
        pending_approvals=build_pending_approvals(tenant),
        upcoming_shifts=build_upcoming_shifts(tenant, days=upcoming_days),
        unfiled_recaps=build_unfiled_recaps(tenant),
        generated_at=timezone.now().isoformat(),
        window_label=window_label,
    )


# Synthetic bootstrap/service accounts that must never receive digest email.
# Both the create_tenant_and_roles bootstrap command and the test helper
# (get_system_user) create a superuser named "system" with a reserved,
# non-routable ".local" address (admin@spark.local / system@spark.local). It's
# an infrastructure account, not a person, yet it can end up carrying an admin
# role — via role-pk reuse or the new-tenant auto-link (see
# tenants/dashboard/signals.link_admins_to_new_tenant) — and would then be
# mailed. Exclude it by identity. We match on username/email, NOT on is_staff/
# is_superuser, because real Ignite admins are staff/superusers too.
SYSTEM_ACCOUNT_USERNAMES = frozenset({"system"})
SYSTEM_ACCOUNT_EMAILS = frozenset({"system@spark.local", "admin@spark.local"})


def admin_recipients_for_tenant(tenant: Tenant) -> list[str]:
    """Email addresses for the admin + spark-admin users in this
    tenant. Filters out blanks and the synthetic system/service account
    (see SYSTEM_ACCOUNT_*). Returns [] when no real admins are found.

    Also honors ``events.routing.CC_SUPPRESS_EMAILS`` — the same
    suppression list every other admin mail path applies — so a
    no-mail admin (e.g. a view-only creative login) isn't mailed by
    this one path while every CC list drops them.
    """
    from events.distributor_scope import hears_about_brand

    qs = (
        TenantedUser.objects.filter(hears_about_brand(), tenant=tenant, is_active=True)
        .select_related("user", "user__role")
        .filter(
            Q(user__role__slug=Role.SPARK_ADMIN_SLUG)
            | Q(user__role__name__iexact="admin")
        )
        .exclude(user__username__in=SYSTEM_ACCOUNT_USERNAMES)
        .exclude(user__email__in=SYSTEM_ACCOUNT_EMAILS)
    )
    emails = []
    for tu in qs:
        if tu.user and tu.user.email:
            emails.append(tu.user.email)
    return apply_outbound_policy(
        list(dict.fromkeys(emails)),
        tenant=tenant,
        kind="generic",
        merge_internal=False,
    )
