"""Today's Attention composite queue for the Ignite ops dashboard strip.

Exposed only to Ignite staff via ``todayAttentionQueue`` (not brand clients).

Four buckets, each capped so the strip stays scannable:

* ``receipt_checks`` — open finance exceptions (brand-visible cost proof
  issues) plus unresolved recap staff flags (receipt, clock, photo, and filing
  audits).
* ``missing_recaps`` — events that owe a filed recap (same definition as
  ``/recaps/missing``).
* ``unstaffed`` — events starting within the next 48 hours with nobody
  assigned (skip cancelled requests and co-activation host copies).
* ``rebooks`` — open high-velocity store rebook actions → ``/buyer-report``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Literal
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone

from events.missing_recaps_gate import missing_recaps_disabled_for_tenant
from pilot.models import FinanceException, StoreRecommendationAction
from pilot.permissions import ResolvedWorkspaceAccess, is_ignite_staff_user

Severity = Literal["high", "medium", "low"]
Bucket = Literal["receipt_checks", "missing_recaps", "unstaffed", "rebooks"]

RECEIPT_CAP = 5
OTHER_CAP = 5
UNSTAFFED_HOURS = 48


def _parse_uuids(refs: set[str]) -> list[UUID]:
    out: list[UUID] = []
    for raw in refs:
        try:
            out.append(UUID(str(raw)))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _exclude_dismissed_uuids(qs: QuerySet, dismissed: set[str], *, field: str = "uuid"):
    uuids = _parse_uuids(dismissed)
    if not uuids:
        return qs
    return qs.exclude(**{f"{field}__in": uuids})


@dataclass(frozen=True)
class AttentionItem:
    bucket: Bucket
    title: str
    subtitle: str
    severity: Severity
    action_url: str
    action_label: str
    ref_id: str


@dataclass(frozen=True)
class AttentionBucket:
    key: Bucket
    label: str
    count: int
    items: list[AttentionItem]


@dataclass(frozen=True)
class AttentionQueue:
    buckets: list[AttentionBucket]
    total_count: int


_FLAG_ACTION_LABELS: dict[str, str] = {
    "short_clock": "Review check-in",
    "late_staff_filing": "Review filing",
    "duplicate_photo": "Review photo",
}


def _short_date_label(value) -> str:
    if value is None:
        return ""
    try:
        dt = timezone.localtime(value) if hasattr(value, "hour") else value
        return dt.strftime("%b %-d")
    except Exception:  # noqa: BLE001
        return ""


def _short_ba_label(recap) -> str:
    if recap is None:
        return ""
    amb = getattr(recap, "ambassador", None)
    user = getattr(amb, "user", None) if amb is not None else None
    if user is not None:
        first = (getattr(user, "first_name", "") or "").strip()
        last = (getattr(user, "last_name", "") or "").strip()
        if first and last:
            return f"{first} {last[0]}."
        if first:
            return first
    ext = (getattr(recap, "external_ba_name", "") or "").strip()
    if ext:
        parts = ext.split()
        if len(parts) >= 2:
            return f"{parts[0]} {parts[-1][0]}."
        return parts[0]
    return ""


def _compact_store_label(recap) -> str:
    if recap is None:
        return ""
    event = getattr(recap, "event", None)
    retailer = getattr(recap, "retailer", None) or (
        getattr(event, "retailer", None) if event is not None else None
    )
    name = (getattr(retailer, "name", "") or "").strip()
    store_num = (getattr(recap, "store_number", "") or "").strip()
    if name and store_num and f"#{store_num}" not in name:
        return f"{name} #{store_num}"
    if name:
        return name
    typed = (getattr(recap, "typed_store_name", "") or "").strip()
    if typed:
        return typed
    return (getattr(event, "name", "") or "").strip()


def _receipt_flag_subtitle(flag) -> str:
    recap = getattr(flag, "custom_recap", None)
    event = getattr(recap, "event", None) if recap is not None else None
    store = _compact_store_label(recap)
    when = _short_date_label(
        getattr(event, "date", None)
        or getattr(event, "start_time", None)
        if event is not None
        else None
    )
    ba = _short_ba_label(recap)
    parts = [p for p in (store, when, ba) if p]
    if parts:
        return " · ".join(parts)
    explanation = " ".join(str(getattr(flag, "explanation", "") or "").split())
    return explanation


def _receipt_flag_title(flag, fallback_label: str) -> str:
    kind = str(getattr(flag, "kind", "") or "")
    if kind == "short_clock":
        explanation = str(getattr(flag, "explanation", "") or "")
        for token in ("seconds", "second", "minutes", "minute"):
            marker = f" {token}"
            if marker in explanation.lower():
                import re

                match = re.search(r"(\d+\s+(?:second|minute)s?)", explanation, re.I)
                if match:
                    return f"{fallback_label} ({match.group(1)})"
                break
    return fallback_label


def _receipt_items(
    access: ResolvedWorkspaceAccess,
    *,
    is_staff: bool,
    dismissed: set[str] | None = None,
) -> tuple[int, list[AttentionItem]]:
    dismissed = dismissed or set()
    items: list[AttentionItem] = []

    fin_qs = FinanceException.objects.filter(
        tenant=access.tenant,
        status__in={
            FinanceException.STATUS_OPEN,
            FinanceException.STATUS_CLARIFICATION,
        },
    ).select_related("canonical_visit").order_by("-severity", "-updated_at", "-id")

    if access.is_provider_scoped and access.provider_id:
        fin_qs = fin_qs.filter(
            Q(canonical_visit__primary_provider_id=access.provider_id)
            | Q(provider_id=access.provider_id)
        )
    fin_qs = _exclude_dismissed_uuids(fin_qs, dismissed)

    total = fin_qs.count()
    for ex in fin_qs[:RECEIPT_CAP]:
        visit_parts: list[str] = []
        if ex.canonical_visit_id:
            store_label = (
                ex.canonical_visit.store_label
                or ex.canonical_visit.store_key
                or ""
            ).strip()
            if store_label:
                visit_parts.append(store_label)
            visit_date = _short_date_label(
                getattr(ex.canonical_visit, "visit_date", None)
            )
            if visit_date:
                visit_parts.append(visit_date)
        subtitle = " · ".join(visit_parts) or " ".join((ex.explanation or "").split())
        sev: Severity = "high" if ex.severity == FinanceException.SEV_HIGH else (
            "medium" if ex.severity == FinanceException.SEV_MEDIUM else "low"
        )
        items.append(
            AttentionItem(
                bucket="receipt_checks",
                title=ex.get_exception_type_display(),
                subtitle=subtitle,
                severity=sev,
                action_url="/finance-queue",
                action_label="Open finance queue",
                ref_id=str(ex.uuid),
            )
        )

    if is_staff:
        flag_total = 0
        flag_rows: list = []
        kind_labels: dict[str, str] = {}
        try:
            from recaps.models import RecapFlag
            from recaps.receipt_flags import KIND_LABELS

            kind_labels = KIND_LABELS
            flag_qs = RecapFlag.objects.filter(
                tenant_id=access.tenant.id,
                resolved_at__isnull=True,
            )
            # Exclude UUID dismissals (RecapStaffFlag.id is row.uuid) and any
            # legacy numeric IDs so total count matches visible items.
            flag_qs = _exclude_dismissed_uuids(flag_qs, dismissed)
            numeric_dismissed = {
                int(r) for r in dismissed if str(r).isdigit()
            }
            if numeric_dismissed:
                flag_qs = flag_qs.exclude(id__in=numeric_dismissed)
            flag_total = flag_qs.count()
            if len(items) < RECEIPT_CAP:
                remaining = RECEIPT_CAP - len(items)
                flag_rows = list(
                    flag_qs.select_related(
                        "custom_recap",
                        "custom_recap__event",
                        "custom_recap__event__retailer",
                        "custom_recap__retailer",
                        "custom_recap__ambassador__user",
                    ).order_by("-created_at", "-id")[:remaining]
                )
        except Exception:  # noqa: BLE001
            flag_total = 0
            flag_rows = []
        for flag in flag_rows:
            kind = str(getattr(flag, "kind", "") or "")
            base_label = str(kind_labels.get(kind, kind) or "Receipt flag")
            title = _receipt_flag_title(flag, base_label)
            action_label = _FLAG_ACTION_LABELS.get(kind, "Review receipt")
            ref = str(getattr(flag, "uuid", "") or getattr(flag, "id", "") or "")
            items.append(
                AttentionItem(
                    bucket="receipt_checks",
                    title=title,
                    subtitle=_receipt_flag_subtitle(flag),
                    severity="high"
                    if str(getattr(flag, "severity", "")).lower() == "high"
                    else "medium",
                    action_url="/receipt-checks",
                    action_label=action_label,
                    ref_id=ref or f"flag-{len(items)}",
                )
            )
        # Finance exceptions + unresolved recap flags are additive.
        total = total + flag_total

    return total, items[:RECEIPT_CAP]


def _missing_recap_items(
    access: ResolvedWorkspaceAccess,
    *,
    dismissed: set[str] | None = None,
) -> tuple[int, list[AttentionItem]]:
    if missing_recaps_disabled_for_tenant(access.tenant):
        return 0, []

    from recaps.filed import missing_recap_events_queryset

    qs = missing_recap_events_queryset(tenant_id=access.tenant.id)
    qs = qs.filter(access.allowed_events_q()).select_related(
        "tenant", "request", "retailer"
    ).order_by("-end_time", "-id")
    qs = _exclude_dismissed_uuids(qs, dismissed or set())
    total = qs.count()
    items: list[AttentionItem] = []
    for event in qs[:OTHER_CAP]:
        name = event.name or (event.retailer.name if event.retailer_id else "Event")
        when = ""
        if event.end_time:
            when = timezone.localtime(event.end_time).strftime("%b %-d")
        items.append(
            AttentionItem(
                bucket="missing_recaps",
                title=f"Recap due · {name}",
                subtitle=when or "Wrapped — still needs a filed recap",
                severity="high",
                action_url="/recaps/missing",
                action_label="File recap",
                ref_id=str(event.uuid),
            )
        )
    return total, items


def _unstaffed_items(
    access: ResolvedWorkspaceAccess,
    *,
    dismissed: set[str] | None = None,
) -> tuple[int, list[AttentionItem]]:
    from ambassadors.models import AmbassadorEvent
    from events.models import Event

    now = timezone.now()
    until = now + timedelta(hours=UNSTAFFED_HOURS)

    # Only an approved assignment counts as staffed (pending join requests
    # should still surface as needing attention).
    staffed = Exists(
        AmbassadorEvent.objects.filter(
            event_id=OuterRef("pk"), is_approved=True
        )
    )
    qs = (
        Event.objects.filter(access.allowed_events_q())
        .filter(
            start_time__gte=now,
            start_time__lte=until,
        )
        .exclude(request__deleted_at__isnull=False)
        .filter(
            Q(request__isnull=True)
            | Q(request__deleted_at__isnull=True)
        )
        # Skip co-activation host copies (staff the guest/lead event).
        .filter(co_activation_host__isnull=True)
        .filter(~staffed)
        .select_related("retailer", "request", "tenant")
        .order_by("start_time", "id")
    )

    # Also exclude cancelled request statuses when the status slug is known.
    qs = qs.exclude(
        request__status__slug__in={"cancelled", "canceled", "rejected", "declined"}
    )
    qs = _exclude_dismissed_uuids(qs, dismissed or set())

    total = qs.count()
    items: list[AttentionItem] = []
    for event in qs[:OTHER_CAP]:
        name = event.name or (event.retailer.name if event.retailer_id else "Shift")
        when = (
            timezone.localtime(event.start_time).strftime("%b %-d · %-I:%M %p")
            if event.start_time
            else "Soon"
        )
        items.append(
            AttentionItem(
                bucket="unstaffed",
                title=f"Unstaffed · {name}",
                subtitle=when,
                severity="high",
                action_url="/schedule",
                action_label="Staff shift",
                ref_id=str(event.uuid),
            )
        )
    return total, items


def _rebook_items(
    access: ResolvedWorkspaceAccess,
    *,
    dismissed: set[str] | None = None,
) -> tuple[int, list[AttentionItem]]:
    qs = StoreRecommendationAction.objects.filter(
        tenant=access.tenant,
        action_type=StoreRecommendationAction.ACTION_REBOOK,
    ).exclude(
        status__in={
            StoreRecommendationAction.STATUS_COMPLETED,
            StoreRecommendationAction.STATUS_CANCELLED,
            StoreRecommendationAction.STATUS_DECLINED,
        }
    ).order_by("-created_at", "-id")
    if access.is_provider_scoped and access.provider_id:
        qs = qs.filter(provider_id=access.provider_id)
    qs = _exclude_dismissed_uuids(qs, dismissed or set())

    total = qs.count()
    items: list[AttentionItem] = []
    for action in qs[:OTHER_CAP]:
        items.append(
            AttentionItem(
                bucket="rebooks",
                title=f"Rebook · {action.store_label or action.store_key}",
                subtitle=(
                    f"Due {action.due_date.isoformat()}"
                    if action.due_date
                    else (action.finding_code or "High-velocity store")
                ),
                severity="medium",
                action_url="/buyer-report",
                action_label="Open buyer report",
                ref_id=str(action.uuid),
            )
        )
    return total, items


def build_today_attention_queue(
    access: ResolvedWorkspaceAccess,
) -> AttentionQueue:
    from brand_insights.attention_dismissals import dismissed_refs_by_bucket

    is_staff = is_ignite_staff_user(access.user)
    dismissed = dismissed_refs_by_bucket(access.tenant.id)

    # Brand members who cannot see consolidated costs still get ops buckets.
    receipt_total, receipt_items = (0, [])
    if access.can_view_brand_consolidated or is_staff or access.can_edit_finance:
        receipt_total, receipt_items = _receipt_items(
            access,
            is_staff=is_staff,
            dismissed=dismissed.get("receipt_checks", set()),
        )

    missing_total, missing_items = _missing_recap_items(
        access, dismissed=dismissed.get("missing_recaps", set())
    )
    unstaffed_total, unstaffed_items = _unstaffed_items(
        access, dismissed=dismissed.get("unstaffed", set())
    )
    rebook_total, rebook_items = _rebook_items(
        access, dismissed=dismissed.get("rebooks", set())
    )

    buckets = [
        AttentionBucket(
            key="receipt_checks",
            label="Receipt & clock checks",
            count=receipt_total,
            items=receipt_items,
        ),
        AttentionBucket(
            key="missing_recaps",
            label="Missing recaps",
            count=missing_total,
            items=missing_items,
        ),
        AttentionBucket(
            key="unstaffed",
            label="Unstaffed (48h)",
            count=unstaffed_total,
            items=unstaffed_items,
        ),
        AttentionBucket(
            key="rebooks",
            label="Rebook stores",
            count=rebook_total,
            items=rebook_items,
        ),
    ]
    return AttentionQueue(
        buckets=buckets,
        total_count=sum(b.count for b in buckets),
    )
