"""GraphQL queries for the Consumer Receipt Validation feature (clients schema).

Two read surfaces, both admin-only + tenant-scoped:

* `receipts` — the review queue. Relay-paginated, filterable by `status` and
  `eventId`, scoped to the caller's tenant. Mirrors the recaps list: client
  -role users are forced to their own tenant, and an unrestricted role with
  no tenant in scope gets an EMPTY page (never every tenant's receipts).
* `eventReceiptUploadLink` — returns the public upload URL + per-event token
  so the admin UI can render the shareable link and a QR.
"""

from __future__ import annotations

import strawberry
from graphql import GraphQLError

from django.conf import settings
from django.db.models import Count, Model, Prefetch, Q, QuerySet, Sum

from events.distributor_scope import (
    caller_distributor_ids,
    distributor_has_event,
    recap_distributor_q,
)
from events.models import Event, Product
from receipts import models, types
from receipts.inputs import (
    ConsumerReceiptFiltersInput,
    ReceiptCampaignFiltersInput,
)
from receipts.tokens import make_event_receipt_token
from utils import security_log
from utils.db import run_offthread
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    email_grants_ignite_admin,
    resolve_request_user_access,
)
from utils.graphql.relay import (
    CountableConnection,
    connection_from_queryset_async,
)

# Page ceiling for the receipts admin queue. Lowered to 500 to bound memory
# and serialization cost per request while supporting Relay cursor pagination.
RECEIPTS_LIST_MAX_LIMIT = 500


# ---------------------------------------------------------------------------
# Tenant-scoping helper. Identical posture to recaps `_enforce_client_tenant`:
# a client-role user is pinned to their own tenant regardless of what
# filters.tenant_id carried, closing the cross-tenant read footgun. Admins
# (spark-admin / staff / superuser / @igniteproductions.co) keep the
# pass-through behavior.
# ---------------------------------------------------------------------------
async def _enforce_client_tenant(
    service: SparkGraphQLMixin,
    info: strawberry.Info,
    filters_tenant_id: int | None,
) -> int | None:
    user = await service.get_user(info)
    role_slug = await run_offthread(service.get_role_slug, user)
    if role_slug == "client":
        tenant = await service.get_user_tenant(info, tenant_id=filters_tenant_id)
        return tenant.id
    return filters_tenant_id


async def _require_admin_or_client(info: strawberry.Info) -> None:
    """Authorize a tenant-side user (client) or any admin.

    `receipts` / `eventReceiptUploadLink` are admin/console surfaces. We
    resolve the role authoritatively (the JWT user.role FK is often
    unhydrated inside async resolvers) and allow clients + admins; anyone
    else is rejected. `StrictIsAuthenticated` already gated authentication.
    """
    request = getattr(info.context, "request", None)
    user = getattr(request, "user", None) if request else None
    if user is None or not getattr(user, "is_authenticated", False):
        raise GraphQLError("Authentication required.")
    role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
    if (
        is_staff
        or is_super
        or role_slug in {"spark-admin", "client"}
        or email_grants_ignite_admin(email)
    ):
        return
    raise GraphQLError("You do not have permission to view receipts.")


class ConsumerReceiptQueriesService(SparkGraphQLMixin):
    """Service encapsulating the receipts queryset + tenant scoping."""

    def get_model(self) -> Model:
        return models.ConsumerReceipt

    def get_queryset(self) -> QuerySet:
        """Base queryset with the relations the type's resolvers read.

        `select_related` on event / tenant / reviewed_by means the
        `publicUrl` / `eventName` / `reviewedBy` field resolvers all read
        prefetched objects synchronously — no per-row `sync_to_async`.
        """
        return (
            models.ConsumerReceipt.objects.select_related(
                "event",
                "campaign",
                "tenant",
                "reviewed_by",
            )
            .prefetch_related(
                Prefetch(
                    "tenant__products",
                    queryset=Product.objects.filter(is_archived=False).only(
                        "id", "tenant_id", "name"
                    ),
                    to_attr="_active_products",
                )
            )
        )

    def get_ordered_queryset(
        self,
        *,
        tenant_id: int,
        event_id: int | None = None,
        campaign_id: int | None = None,
        status: str | None = None,
        paid: bool | None = None,
    ) -> QuerySet:
        queryset = self.get_queryset().filter(tenant_id=tenant_id)
        if event_id is not None:
            queryset = queryset.filter(event_id=event_id)
        if campaign_id is not None:
            queryset = queryset.filter(campaign_id=campaign_id)
        if status:
            queryset = queryset.filter(status=status)
        if paid is True:
            queryset = queryset.filter(paid_at__isnull=False)
        elif paid is False:
            queryset = queryset.filter(paid_at__isnull=True)
        # Newest submissions first — matches the model Meta ordering and the
        # composite (tenant, status, -submitted_at) index.
        return queryset.order_by("-submitted_at")


@strawberry.type
class ReceiptQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def receipts(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        filters: ConsumerReceiptFiltersInput | None = None,
    ) -> CountableConnection[types.ConsumerReceiptType]:
        """Tenant-scoped consumer-receipt review queue (Relay pagination)."""
        await _require_admin_or_client(info)
        service = ConsumerReceiptQueriesService()
        await service.get_user(info)

        filters_tenant_id_raw: int | None = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        tenant_id = await _enforce_client_tenant(
            service, info, filters_tenant_id_raw
        )

        # No tenant in scope (unrestricted role, no tenant passed) → EMPTY
        # page, never every tenant's receipts. Same hard scope as recaps.
        if not tenant_id:
            empty = service.get_model().objects.none()
            return await connection_from_queryset_async(
                empty,
                first=first,
                after=after,
                last=last,
                before=before,
                max_limit=RECEIPTS_LIST_MAX_LIMIT,
            )

        event_id: int | None = (
            resolve_id_to_int(filters.event_id)
            if filters and filters.event_id not in (None, "")
            else None
        )
        campaign_id: int | None = (
            resolve_id_to_int(filters.campaign_id)
            if filters and filters.campaign_id not in (None, "")
            else None
        )
        status: str | None = (
            filters.status if filters and filters.status else None
        )
        paid: bool | None = filters.paid if filters else None

        queryset = service.get_ordered_queryset(
            tenant_id=tenant_id,
            event_id=event_id,
            campaign_id=campaign_id,
            status=status,
            paid=paid,
        )
        distributor_ids = await caller_distributor_ids(info, tenant_id)
        if distributor_ids:
            queryset = queryset.filter(recap_distributor_q(distributor_ids))
        return await connection_from_queryset_async(
            queryset,
            first=first,
            after=after,
            last=last,
            before=before,
            max_limit=RECEIPTS_LIST_MAX_LIMIT,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def receipt_campaigns(
        self,
        info: strawberry.Info,
        filters: ReceiptCampaignFiltersInput | None = None,
    ) -> list[types.ReceiptCampaignType]:
        """Tenant-scoped list of consumer rebate campaigns + their counts.

        Counts (receipts / pending / validated-awaiting-payout / paid) are
        annotated in a single query so the dashboard cards render with no
        N+1. Same tenant scoping as `receipts`: clients pinned to their own
        tenant; an unrestricted role with no tenant in scope gets []. A
        distributor login gets the campaigns with receipts from its own
        events, counted over those, and no brand budget.
        """
        await _require_admin_or_client(info)
        service = ConsumerReceiptQueriesService()
        await service.get_user(info)

        filters_tenant_id_raw: int | None = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        tenant_id = await _enforce_client_tenant(
            service, info, filters_tenant_id_raw
        )
        if not tenant_id:
            return []

        is_active = filters.is_active if filters else None
        distributor_ids = await caller_distributor_ids(info, tenant_id)
        own = (
            recap_distributor_q(distributor_ids, "receipts__event__")
            if distributor_ids
            else Q()
        )

        def _load() -> list[models.ReceiptCampaign]:
            # Soft-deleted (archived) campaigns are hidden from the dashboard.
            qs = models.ReceiptCampaign.objects.filter(
                tenant_id=tenant_id, deleted_at__isnull=True
            )
            if is_active is not None:
                qs = qs.filter(is_active=is_active)
            qs = qs.annotate(
                receipts_count=Count("receipts", filter=own, distinct=True),
                pending_count=Count(
                    "receipts",
                    filter=Q(own, receipts__status="pending"),
                    distinct=True,
                ),
                validated_count=Count(
                    "receipts",
                    filter=Q(
                        own,
                        receipts__status="validated",
                        receipts__paid_at__isnull=True,
                    ),
                    distinct=True,
                ),
                paid_count=Count(
                    "receipts",
                    filter=Q(own, receipts__paid_at__isnull=False),
                    distinct=True,
                ),
                # Payout totals for the budget-cap display (NULL rewards are
                # ignored by Sum; a single join to `receipts` keeps this exact).
                total_paid=Sum(
                    "receipts__reward_amount",
                    filter=Q(own, receipts__paid_at__isnull=False),
                ),
                total_committed=Sum(
                    "receipts__reward_amount",
                    filter=Q(
                        own,
                        receipts__status="validated",
                        receipts__paid_at__isnull=True,
                    ),
                ),
            ).order_by("-created_at")
            if not distributor_ids:
                return list(qs)
            campaigns = list(qs.filter(receipts_count__gt=0))
            for campaign in campaigns:
                setattr(campaign, "budget_cap", None)
            return campaigns

        return await run_offthread(_load)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_receipt_upload_link(
        self,
        info: strawberry.Info,
        event_id: strawberry.ID,
    ) -> types.EventReceiptUploadLinkType:
        """Return the public upload URL + per-event token for an event.

        Tenant-scoped: client-role users can only mint a link for an event
        in their own tenant. The token is the same `TimestampSigner` token
        the public endpoints verify. The returned `url` is the absolute
        GET-resolve endpoint (`/api/public/receipts/<token>`); the admin UI
        can render that as a QR or wrap the token in its own upload-page
        URL.
        """
        await _require_admin_or_client(info)
        service = ConsumerReceiptQueriesService()
        user = await service.get_user(info)

        try:
            resolved_event_id = resolve_id_to_int(event_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid event ID.")

        try:
            event = await run_offthread(
                Event.objects.select_related("tenant").get,
                id=resolved_event_id,
            )
        except Event.DoesNotExist:
            raise GraphQLError("Event not found.")
        security_log.note_brand_of(event)

        # Tenant gate: client-role users may only address their own tenant's
        # events. Admins pass through.
        if await run_offthread(service.get_role_slug, user) == "client":
            user_tenant = await service.get_user_tenant(info)
            if event.tenant_id != user_tenant.id:
                raise GraphQLError("Event not found.")
            distributor_ids = await caller_distributor_ids(info, user_tenant.id)
            if not await run_offthread(
                distributor_has_event, distributor_ids, event.id
            ):
                raise GraphQLError("Event not found.")

        token = make_event_receipt_token(event.id)
        url = _build_public_receipt_url(info, token)
        return types.EventReceiptUploadLinkType(
            event_id=strawberry.ID(str(event.id)),
            token=token,
            url=url,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def receipt_campaign_analytics(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        campaign_id: strawberry.ID | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> types.ReceiptCampaignAnalytics:
        """Client-safe anonymized Consumer Rebates & Trial analytics dashboard.

        Aggregates redemption funnel, verified retail purchase dollars, cost per
        verified buyer, budget burn, top stores/SKUs, and weekly trend with
        ZERO shopper PII.
        """
        from datetime import date, timedelta
        from statistics import median
        from django.db.models.functions import Coalesce

        await _require_admin_or_client(info)
        service = ConsumerReceiptQueriesService()
        await service.get_user(info)

        raw_tid = resolve_id_to_int(tenant_id) if tenant_id not in (None, "") else None
        resolved_tid = await _enforce_client_tenant(service, info, raw_tid)
        if not resolved_tid:
            return types.ReceiptCampaignAnalytics(
                start_date=start_date,
                end_date=end_date,
                sampled_consumers=0,
                submitted=0,
                pending=0,
                validated=0,
                paid=0,
                rejected=0,
                rebate_paid=0.0,
                rebate_committed=0.0,
                receipt_purchase_total=0.0,
                cost_per_verified_buyer=None,
                redemption_rate_pct=None,
                approval_rate_pct=None,
                median_days_to_redeem=None,
                campaigns=[],
                top_stores=[],
                top_products=[],
                weekly_trend=[],
            )

        resolved_cid = (
            resolve_id_to_int(campaign_id)
            if campaign_id not in (None, "")
            else None
        )
        start_d: date | None = None
        end_d: date | None = None
        try:
            if start_date and start_date.strip():
                start_d = date.fromisoformat(start_date.strip()[:10])
            if end_date and end_date.strip():
                end_d = date.fromisoformat(end_date.strip()[:10])
        except ValueError:
            start_d, end_d = None, None

        distributor_ids = await caller_distributor_ids(info, resolved_tid)
        own = (
            recap_distributor_q(distributor_ids, "receipts__event__")
            if distributor_ids
            else Q()
        )

        def _build() -> types.ReceiptCampaignAnalytics:
            from recaps.explain_facts import recap_facts
            from recaps.report_cache import cached_tenant_report

            def _compute() -> types.ReceiptCampaignAnalytics:
                qs = models.ConsumerReceipt.objects.filter(tenant_id=resolved_tid)
                if resolved_cid is not None:
                    qs = qs.filter(campaign_id=resolved_cid)
                if start_d is not None:
                    qs = qs.filter(submitted_at__date__gte=start_d)
                if end_d is not None:
                    qs = qs.filter(submitted_at__date__lte=end_d)
                if distributor_ids:
                    qs = qs.filter(recap_distributor_q(distributor_ids))

                agg = qs.aggregate(
                    submitted=Count("id"),
                    pending=Count("id", filter=Q(status=models.ConsumerReceipt.STATUS_PENDING)),
                    validated=Count("id", filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED)),
                    paid=Count(
                        "id",
                        filter=Q(
                            status=models.ConsumerReceipt.STATUS_VALIDATED,
                            paid_at__isnull=False,
                        ),
                    ),
                    rejected=Count("id", filter=Q(status=models.ConsumerReceipt.STATUS_REJECTED)),
                    rebate_paid=Sum(
                        "reward_amount",
                        filter=Q(
                            status=models.ConsumerReceipt.STATUS_VALIDATED,
                            paid_at__isnull=False,
                        ),
                    ),
                    rebate_committed=Sum(
                        "reward_amount",
                        filter=Q(
                            status=models.ConsumerReceipt.STATUS_VALIDATED,
                            paid_at__isnull=True,
                        ),
                    ),
                    purchase_total=Sum(
                        Coalesce("ocr_amount", "amount"),
                        filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED),
                    ),
                )

                submitted = int(agg.get("submitted") or 0)
                pending = int(agg.get("pending") or 0)
                validated = int(agg.get("validated") or 0)
                paid = int(agg.get("paid") or 0)
                rejected = int(agg.get("rejected") or 0)
                rebate_paid = round(float(agg.get("rebate_paid") or 0.0), 2)
                rebate_committed = round(float(agg.get("rebate_committed") or 0.0), 2)
                purchase_total = round(float(agg.get("purchase_total") or 0.0), 2)

                # Sampled consumers in the same window for funnel rate
                sampled_consumers = sum(
                    int(f["consumers"] or 0)
                    for f in recap_facts(resolved_tid, start_d, end_d, distributor_ids=distributor_ids)
                    if f.get("consumers") is not None
                )

                total_rebate_spend = rebate_paid + rebate_committed
                cost_per_buyer = (
                    round(total_rebate_spend / validated, 2) if validated > 0 else None
                )
                redemption_rate = (
                    round((validated / sampled_consumers) * 100.0, 1)
                    if sampled_consumers > 0 and validated > 0
                    else None
                )
                reviewed_total = validated + rejected
                approval_rate = (
                    round((validated / reviewed_total) * 100.0, 1)
                    if reviewed_total > 0
                    else None
                )

                # Median days from purchase/event date to receipt submission + weekly trend
                days_list: list[float] = []
                weekly_map: dict[str, dict[str, float | int]] = {}
                for sub_at, p_date, ev_date, st_val, p_at, r_amt in qs.values_list(
                    "submitted_at",
                    "purchase_date",
                    "event__date",
                    "status",
                    "paid_at",
                    "reward_amount",
                ).iterator():
                    if sub_at is None:
                        continue
                    sub_day = sub_at.date()
                    wk_iso = (sub_day - timedelta(days=sub_day.weekday())).isoformat()
                    wb = weekly_map.setdefault(
                        wk_iso, {"submitted": 0, "validated": 0, "paid": 0, "rebate_paid": 0.0}
                    )
                    wb["submitted"] = int(wb["submitted"]) + 1
                    if st_val == models.ConsumerReceipt.STATUS_VALIDATED:
                        wb["validated"] = int(wb["validated"]) + 1
                        if p_at is not None:
                            wb["paid"] = int(wb["paid"]) + 1
                            wb["rebate_paid"] = float(wb["rebate_paid"]) + float(r_amt or 0.0)
                    ref_day = p_date or (ev_date.date() if hasattr(ev_date, "date") else ev_date)
                    if ref_day is not None and isinstance(ref_day, date):
                        delta_d = (sub_day - ref_day).days
                        if 0 <= delta_d <= 90:
                            days_list.append(float(delta_d))

                median_days = round(median(days_list), 1) if days_list else None
                weekly_trend = [
                    types.RebateTrendPoint(
                        week_start=wk,
                        submitted=int(wb["submitted"]),
                        validated=int(wb["validated"]),
                        paid=int(wb["paid"]),
                        rebate_paid=round(float(wb["rebate_paid"]), 2),
                    )
                    for wk, wb in sorted(weekly_map.items())[-16:]
                ]

                # Top stores & top products (anonymized aggregate only)
                store_rows = (
                    qs.exclude(store_name__isnull=True)
                    .exclude(store_name="")
                    .values("store_name")
                    .annotate(
                        submitted=Count("id"),
                        validated=Count("id", filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED)),
                        paid=Count(
                            "id",
                            filter=Q(
                                status=models.ConsumerReceipt.STATUS_VALIDATED,
                                paid_at__isnull=False,
                            ),
                        ),
                        rebate_paid=Sum(
                            "reward_amount",
                            filter=Q(
                                status=models.ConsumerReceipt.STATUS_VALIDATED,
                                paid_at__isnull=False,
                            ),
                        ),
                        purchase_total=Sum(
                            Coalesce("ocr_amount", "amount"),
                            filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED),
                        ),
                    )
                    .order_by("-validated", "-submitted")[:15]
                )
                top_stores = [
                    types.RebateStoreBreakdown(
                        store_name=str(r["store_name"]),
                        submitted=int(r["submitted"] or 0),
                        validated=int(r["validated"] or 0),
                        paid=int(r["paid"] or 0),
                        rebate_paid=round(float(r["rebate_paid"] or 0.0), 2),
                        receipt_purchase_total=round(float(r["purchase_total"] or 0.0), 2),
                    )
                    for r in store_rows
                ]

                prod_rows = (
                    qs.exclude(product__isnull=True)
                    .exclude(product="")
                    .values("product")
                    .annotate(
                        submitted=Count("id"),
                        validated=Count("id", filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED)),
                        paid=Count(
                            "id",
                            filter=Q(
                                status=models.ConsumerReceipt.STATUS_VALIDATED,
                                paid_at__isnull=False,
                            ),
                        ),
                        rebate_paid=Sum(
                            "reward_amount",
                            filter=Q(
                                status=models.ConsumerReceipt.STATUS_VALIDATED,
                                paid_at__isnull=False,
                            ),
                        ),
                        purchase_total=Sum(
                            Coalesce("ocr_amount", "amount"),
                            filter=Q(status=models.ConsumerReceipt.STATUS_VALIDATED),
                        ),
                    )
                    .order_by("-validated", "-submitted")[:15]
                )
                top_products = [
                    types.RebateProductBreakdown(
                        product_name=str(r["product"]),
                        submitted=int(r["submitted"] or 0),
                        validated=int(r["validated"] or 0),
                        paid=int(r["paid"] or 0),
                        rebate_paid=round(float(r["rebate_paid"] or 0.0), 2),
                        receipt_purchase_total=round(float(r["purchase_total"] or 0.0), 2),
                    )
                    for r in prod_rows
                ]

                # Active + historical campaigns with share URLs & budget burn
                frontend_base = (
                    getattr(settings, "CLIENT_FRONTEND_URL", "")
                    or "https://client.igniteproductions.co"
                ).rstrip("/")
                camp_qs = (
                    models.ReceiptCampaign.objects.filter(
                        tenant_id=resolved_tid, deleted_at__isnull=True
                    )
                    .annotate(
                        c_submitted=Count("receipts", filter=own, distinct=True),
                        c_validated=Count(
                            "receipts",
                            filter=Q(own, receipts__status=models.ConsumerReceipt.STATUS_VALIDATED),
                            distinct=True,
                        ),
                        c_paid=Count(
                            "receipts",
                            filter=Q(own, receipts__paid_at__isnull=False),
                            distinct=True,
                        ),
                        c_rejected=Count(
                            "receipts",
                            filter=Q(own, receipts__status=models.ConsumerReceipt.STATUS_REJECTED),
                            distinct=True,
                        ),
                        c_total_paid=Sum(
                            "receipts__reward_amount",
                            filter=Q(own, receipts__paid_at__isnull=False),
                        ),
                        c_total_committed=Sum(
                            "receipts__reward_amount",
                            filter=Q(
                                own,
                                receipts__status=models.ConsumerReceipt.STATUS_VALIDATED,
                                receipts__paid_at__isnull=True,
                            ),
                        ),
                    )
                    .order_by("-is_active", "-created_at")
                )
                if distributor_ids:
                    camp_qs = camp_qs.filter(c_submitted__gt=0)
                campaigns_out: list[types.RebateCampaignSummary] = []
                for c in camp_qs:
                    c_paid_amt = round(float(getattr(c, "c_total_paid", 0) or 0.0), 2)
                    c_comm_amt = round(float(getattr(c, "c_total_committed", 0) or 0.0), 2)
                    # The budget is the brand's, over every distributor.
                    cap_f = (
                        float(c.budget_cap)
                        if c.budget_cap is not None and not distributor_ids
                        else None
                    )
                    rem_f = round(max(0.0, cap_f - c_paid_amt), 2) if cap_f is not None else None
                    campaigns_out.append(
                        types.RebateCampaignSummary(
                            id=strawberry.ID(str(c.id)),
                            uuid=str(c.uuid),
                            name=c.name,
                            slug=c.slug,
                            public_url=f"{frontend_base}/c/{c.slug}",
                            is_active=bool(c.is_active),
                            reward_amount=round(float(c.reward_amount or 0.0), 2),
                            budget_cap=round(cap_f, 2) if cap_f is not None else None,
                            total_paid=c_paid_amt,
                            total_committed=c_comm_amt,
                            budget_remaining=rem_f,
                            submitted=int(getattr(c, "c_submitted", 0) or 0),
                            validated=int(getattr(c, "c_validated", 0) or 0),
                            paid=int(getattr(c, "c_paid", 0) or 0),
                            rejected=int(getattr(c, "c_rejected", 0) or 0),
                        )
                    )

                return types.ReceiptCampaignAnalytics(
                    start_date=start_d.isoformat() if start_d else None,
                    end_date=end_d.isoformat() if end_d else None,
                    sampled_consumers=sampled_consumers,
                    submitted=submitted,
                    pending=pending,
                    validated=validated,
                    paid=paid,
                    rejected=rejected,
                    rebate_paid=rebate_paid,
                    rebate_committed=rebate_committed,
                    receipt_purchase_total=purchase_total,
                    cost_per_verified_buyer=cost_per_buyer,
                    redemption_rate_pct=redemption_rate,
                    approval_rate_pct=approval_rate,
                    median_days_to_redeem=median_days,
                    campaigns=campaigns_out,
                    top_stores=top_stores,
                    top_products=top_products,
                    weekly_trend=weekly_trend,
                )

            return cached_tenant_report(
                "receipt_campaign_analytics",
                int(resolved_tid),
                {
                    "campaign_id": resolved_cid,
                    "start_date": start_d.isoformat() if start_d else None,
                    "end_date": end_d.isoformat() if end_d else None,
                    "distributors": distributor_ids or [],
                },
                _compute,
                ttl=300,
                deepcopy_result=False,
                domain="pilot_pos",
            )

        return await run_offthread(_build)


def _build_public_receipt_url(info: strawberry.Info, token: str) -> str:
    """Build the absolute `/api/public/receipts/<token>` URL.

    Prefer the incoming request's scheme + host so the link is correct per
    environment (local / staging / prod) without extra config. Falls back
    to a relative path if the host can't be determined.
    """
    path = f"/api/public/receipts/{token}"
    request = getattr(info.context, "request", None)
    host = ""
    scheme = "https"
    try:
        # Strawberry's ASGI request wraps Django's; META lives on the inner
        # wsgi_request in tests and on the ASGI request's headers in prod.
        wsgi = getattr(request, "wsgi_request", None)
        if wsgi is not None:
            host = wsgi.get_host()
            scheme = "https" if wsgi.is_secure() else "http"
        else:
            headers = getattr(request, "headers", None)
            if headers:
                host = headers.get("host", "") or ""
    except Exception:
        host = ""
    if host:
        return f"{scheme}://{host}{path}"
    # Last resort: a configured public base, else the relative path.
    base = (getattr(settings, "CLIENT_FRONTEND_URL", "") or "").rstrip("/")
    return f"{base}{path}" if base else path
