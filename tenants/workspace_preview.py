"""Reusable, outbound-suppressed client-review preview seeder & purger.

Replaces one-off per-brand setup scripts for sales demos and client onboarding
reviews. Every seeded record belongs to ``preview+<slug>@preview.walkup.spark``
and carries ``[spark-preview]`` markers so the UI displays a quiet
"Preview data" badge and ``purge_workspace_preview`` removes preview rows
cleanly without risking ``RestrictedError`` (via ``utils.fk_reassign``).

Zero Django DB migrations. Zero outbound email/SMS/push/Sheets/task side effects
when executed inside ``suppress_outbound()``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from brand_insights.models import BrandInsight
from events.models import (
    ActivationPlan,
    Event,
    EventType,
    FieldMarketingEvent,
    Request,
    RequestProduct,
    RequestStatus,
    RequestType,
    Retailer,
    SchedulingStatus,
)
from recaps.report_cache import invalidate_tenant_reports
from tenants.models import (
    Role,
    Tenant,
    TenantGoal,
    TenantWeeklyNarration,
    TenantWeeklySummary,
)
from utils.fk_reassign import reassign_user_references
from utils.outbound import suppress_outbound
from utils.utils import ROLE_ID

User = get_user_model()

PREVIEW_DOMAIN = "preview.walkup.spark"
PREVIEW_TAG = "spark-preview"
PREVIEW_NOTE_PREFIX = f"[{PREVIEW_TAG}]"


def preview_seeder_email(tenant_slug: str) -> str:
    safe = "".join(ch if ch.isalnum() else "-" for ch in (tenant_slug or "brand").lower()).strip("-")
    return f"seeder+{safe or 'brand'}@{PREVIEW_DOMAIN}"


def resolve_preview_tenant(slug: str) -> Tenant:
    clean = (slug or "").strip()
    if not clean:
        raise ValueError("Provide a tenant slug.")
    tenant = (
        Tenant.objects.filter(Q(slug__iexact=clean) | Q(request_url_name__iexact=clean))
        .order_by("id")
        .first()
    )
    if tenant is None:
        raise LookupError(f"Tenant not found for exact slug: {clean!r}")
    return tenant


def ensure_preview_seeder(tenant: Tenant):
    email = preview_seeder_email(tenant.slug)
    user = User.objects.filter(email__iexact=email).first()
    if user is not None:
        return user
    role = (
        Role.objects.filter(id=ROLE_ID.Ambassadors).first()
        or Role.objects.order_by("id").first()
    )
    user = User(
        username=email,
        email=email,
        first_name="Spark",
        last_name="Preview",
        role=role,
        is_active=False,
    )
    user.set_unusable_password()
    user.save()
    return user


def _preview_counts(tenant: Tenant) -> dict[str, int]:
    email = preview_seeder_email(tenant.slug)
    demo_users = User.objects.filter(email__iexact=email)
    return {
        "field_plans": FieldMarketingEvent.objects.filter(
            tenant=tenant, created_by__in=demo_users
        ).count(),
        "events": Event.objects.filter(tenant=tenant, created_by__in=demo_users).count(),
        "requests": Request.objects.filter(tenant=tenant, created_by__in=demo_users).count(),
        "retailers": Retailer.objects.filter(tenant=tenant, created_by__in=demo_users).count(),
        "activation_plans": ActivationPlan.objects.filter(
            tenant=tenant, created_by__in=demo_users
        ).count(),
        "summaries": TenantWeeklySummary.objects.filter(
            tenant=tenant, reviewed_by__in=demo_users
        ).count(),
        "narrations": TenantWeeklyNarration.objects.filter(
            tenant=tenant, facts__seeded_by=PREVIEW_TAG
        ).count(),
        "insights": BrandInsight.objects.filter(
            tenant=tenant, scope_key__contains=PREVIEW_TAG
        ).count(),
        "demo_users": demo_users.count(),
    }


def purge_workspace_preview(tenant: Tenant, *, creator, apply: bool = False) -> dict[str, int]:
    """Safely delete preview rows for ``tenant`` and reassign surviving RESTRICT FKs."""
    counts = _preview_counts(tenant)
    if not apply:
        return counts

    email = preview_seeder_email(tenant.slug)
    demo_users = User.objects.filter(email__iexact=email)
    if not demo_users.exists():
        return counts

    with transaction.atomic():
        FieldMarketingEvent.objects.filter(
            tenant=tenant, created_by__in=demo_users
        ).delete()
        Event.objects.filter(tenant=tenant, created_by__in=demo_users).delete()
        req_ids = list(
            Request.objects.filter(tenant=tenant, created_by__in=demo_users).values_list(
                "id", flat=True
            )
        )
        if req_ids:
            RequestProduct.objects.filter(request_id__in=req_ids).delete()
            Request.objects.filter(id__in=req_ids).delete()
        Retailer.objects.filter(tenant=tenant, created_by__in=demo_users).delete()
        ActivationPlan.objects.filter(tenant=tenant, created_by__in=demo_users).delete()
        TenantWeeklySummary.objects.filter(
            tenant=tenant, reviewed_by__in=demo_users
        ).delete()
        TenantWeeklyNarration.objects.filter(
            tenant=tenant, facts__seeded_by=PREVIEW_TAG
        ).delete()
        BrandInsight.objects.filter(
            tenant=tenant, scope_key__contains=PREVIEW_TAG
        ).delete()
        reassign_user_references(
            demo_users,
            creator,
            include_nullable_audit_fields=True,
        )
        demo_users.delete()

    invalidate_tenant_reports(tenant.id)
    return counts


def seed_workspace_preview(
    tenant: Tenant,
    *,
    creator,
    apply: bool = False,
    today: date | None = None,
) -> dict[str, Any]:
    """Idempotently seed a lightweight, outbound-suppressed client preview dataset."""
    anchor = today or timezone.localdate()
    plan_summary: dict[str, Any] = {
        "tenant": tenant.slug,
        "apply": apply,
        "marker": PREVIEW_NOTE_PREFIX,
        "seederEmail": preview_seeder_email(tenant.slug),
        "wouldCreate": {
            "activation_plan": 1,
            "upcoming_request": 1,
            "annual_goal": 1,
            "weekly_summary": 1,
            "weekly_narration": 1,
            "insight_recommendation": 1,
        },
        "suppressedOutbound": {},
    }
    if not apply:
        return plan_summary

    with suppress_outbound() as blocked:
        with transaction.atomic():
            seeder = ensure_preview_seeder(tenant)
            now = timezone.now()
            this_monday = anchor - timedelta(days=anchor.weekday())
            prev_monday = this_monday - timedelta(days=7)
            prev_sunday = this_monday - timedelta(days=1)

            act_plan, _ = ActivationPlan.objects.get_or_create(
                tenant=tenant,
                name=f"{tenant.name} Preview Wave",
                created_by=seeder,
                defaults={
                    "concept_brief": (
                        f"{PREVIEW_NOTE_PREFIX} Sample campaign plan for workspace review."
                    ),
                    "start_date": anchor - timedelta(days=14),
                    "end_date": anchor + timedelta(days=30),
                    "markets": ["Core Market"],
                    "activation_types": ["retail"],
                    "stage": "active",
                    "target_count": 8,
                    "target_samples": 800,
                    "target_units_sold": 240,
                    "budget_dollars": Decimal("6500.00"),
                    "updated_by": seeder,
                },
            )

            req_type = RequestType.objects.filter(tenant=tenant).order_by("id").first()
            event_type = EventType.objects.filter(tenant=tenant).order_by("id").first()
            status = RequestStatus.objects.get_by_slug("approved", tenant=tenant.id)
            if req_type and status:
                exists = Request.objects.filter(
                    tenant=tenant,
                    created_by=seeder,
                    deleted_at__isnull=True,
                ).exists()
                if not exists:
                    day = anchor + timedelta(days=7)
                    zone = ZoneInfo("America/New_York")
                    start = datetime.combine(day, time(13, 0), tzinfo=zone)
                    end = datetime.combine(day, time(17, 0), tzinfo=zone)
                    retailer = Retailer.objects.create(
                        name=f"{tenant.name} Preview Store",
                        address="100 Main St, Columbus, OH 43215",
                        store_contact="",
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                    )
                    req = Request.objects.create(
                        name=f"{tenant.name} Preview Store",
                        date=start,
                        start_time=start,
                        end_time=end,
                        address="100 Main St, Columbus, OH 43215",
                        notes=f"{PREVIEW_NOTE_PREFIX} Sample upcoming activation for workspace review.",
                        reviewed=True,
                        scheduling_status=SchedulingStatus.ALREADY_SCHEDULED,
                        retailer=retailer,
                        request_type=req_type,
                        status=status,
                        activation_plan=act_plan,
                        tenant=tenant,
                        created_by=seeder,
                        updated_by=seeder,
                        approved_by=creator,
                    )
                    if event_type:
                        Event.objects.create(
                            name=req.name,
                            date=start,
                            start_time=start,
                            end_time=end,
                            address=req.address,
                            event_type=event_type,
                            request=req,
                            tenant=tenant,
                            created_by=seeder,
                            updated_by=seeder,
                        )

            if not TenantGoal.objects.filter(tenant=tenant, year=anchor.year).exists():
                TenantGoal.objects.create(
                    tenant=tenant,
                    year=anchor.year,
                    target_consumers_reached=2500,
                    target_samples_distributed=2000,
                    target_products_sold=600,
                    target_total_engagements=3200,
                )

            TenantWeeklySummary.objects.update_or_create(
                tenant=tenant,
                period=TenantWeeklySummary.PERIOD_WEEK,
                week_start=prev_monday,
                defaults={
                    "week_end": prev_sunday,
                    "body": (
                        f"{PREVIEW_NOTE_PREFIX} Sample weekly executive summary for {tenant.name}. "
                        "Use this preview to review layout, pacing, and recommendations before live launch."
                    ),
                    "edited_body": "",
                    "status": TenantWeeklySummary.STATUS_REVIEWED,
                    "facts": {"seeded_by": PREVIEW_TAG},
                    "generated_at": now - timedelta(hours=4),
                    "reviewed_by": seeder,
                    "reviewed_at": now - timedelta(hours=2),
                },
            )
            TenantWeeklyNarration.objects.update_or_create(
                tenant=tenant,
                week_start=prev_monday,
                defaults={
                    "week_end": prev_sunday,
                    "body": (
                        f"{PREVIEW_NOTE_PREFIX} Preview workspace ready for {tenant.name} review."
                    ),
                    "facts": {"seeded_by": PREVIEW_TAG, "filed_recaps": 0},
                    "filed_recaps": 0,
                    "source": "fallback",
                },
            )
            BrandInsight.objects.update_or_create(
                tenant=tenant,
                kind=BrandInsight.KIND_RECOMMENDATION,
                code="preview_ready",
                scope_key=f"brand:{PREVIEW_TAG}-{tenant.slug}",
                period_start=this_monday,
                defaults={
                    "period_end": anchor,
                    "rank": 1,
                    "subject": f"{tenant.name} workspace preview",
                    "template": f"{PREVIEW_NOTE_PREFIX} Sample recommendation card.",
                    "body": (
                        f"{PREVIEW_NOTE_PREFIX} Sample recommendation: once live recaps are approved, "
                        "Spark automatically surfaces top-converting stores and restock alerts here."
                    ),
                    "source": BrandInsight.SOURCE_TEMPLATE,
                    "facts_text": "Preview workspace ready",
                    "facts": {"seeded_by": PREVIEW_TAG},
                    "status": BrandInsight.STATUS_PUBLISHED,
                    "generated_at": now - timedelta(hours=2),
                    "reviewed_by": seeder,
                    "reviewed_at": now - timedelta(hours=1),
                },
            )
        invalidate_tenant_reports(tenant.id)

    kinds: dict[str, int] = {}
    for entry in blocked:
        kind = entry.split(":", 1)[0]
        kinds[kind] = kinds.get(kind, 0) + 1
    plan_summary["suppressedOutbound"] = kinds
    return plan_summary
