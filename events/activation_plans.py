"""Activation Plans — FMM forward slates that group Requests.

Read-heavy leadership surface + attach/detach mutations. Execution still
flows Request → approve → staff → Today → Recap; a plan is only the
named grouping + pipeline counts leadership reviews before/while ops runs.
"""

from __future__ import annotations

import datetime
from typing import List

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Exists, OuterRef, Q
from graphql import GraphQLError
from strawberry import relay

from events import models
from events.inputs import BaseTenantInput
from events.staffing_board import _accessible_tenants
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.mixins import (
    SparkGraphQLMixin,
    resolve_id_to_int,
)
from utils.graphql.permissions import IsClientOrSparkAdmin, StrictIsAuthenticated
from utils.graphql.territory import (
    event_chains_q,
    event_states_q,
    request_chains_q,
    request_states_q,
)
from utils.utils import build_mutation_response


def _parse_date(value: str | None) -> datetime.date | None:
    if not value:
        return None
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.date.fromisoformat(raw[:10])
    except ValueError as exc:
        raise GraphQLError(f"Invalid date {value!r}; use YYYY-MM-DD.") from exc


def _clean_markets(markets: list[str] | None) -> list[str]:
    if not markets:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for m in markets:
        label = (m or "").strip()
        if not label:
            continue
        key = label.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


@strawberry.type
class ActivationPlanPipeline:
    """PINATA-style Planned → Approved → Staffed → Executed → Verified."""

    planned: int
    approved: int
    staffed: int
    executed: int
    verified: int


@strawberry.type
class ActivationPlanType:
    id: strawberry.ID
    uuid: str
    name: str
    concept_brief: str
    start_date: str | None
    end_date: str | None
    markets: List[str]
    request_count: int
    pipeline: ActivationPlanPipeline
    target_count: int | None = None
    owner_id: strawberry.ID | None = None
    owner_name: str | None = None
    owner_email: str | None = None


@strawberry.type
class ProgramPacingType:
    """Tenant-scoped activation pacing against a plan/contract target."""

    completed: int
    scheduled: int
    target: int | None
    remaining: int | None
    pace_pct: float | None
    plan_name: str | None = None
    start_date: str | None = None
    end_date: str | None = None


@strawberry.type
class ActivationPlanDetailResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    activation_plan: ActivationPlanType | None = None


@strawberry.type
class AttachRequestsToPlanResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    updated_count: int = 0
    activation_plan: ActivationPlanType | None = None


@strawberry.input
class CreateActivationPlanInput(BaseTenantInput):
    name: str
    concept_brief: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    markets: list[str] | None = None
    target_count: int | None = None
    owner_id: strawberry.ID | None = None


@strawberry.input
class UpdateActivationPlanInput(SparkGraphQLInput):
    id: strawberry.ID
    name: str | None = None
    concept_brief: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    markets: list[str] | None = None
    target_count: int | None = None
    clear_target_count: bool | None = None
    owner_id: strawberry.ID | None = None
    clear_owner: bool | None = None


@strawberry.input
class DeleteActivationPlanInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class AttachRequestsToPlanInput(SparkGraphQLInput):
    activation_plan_id: strawberry.ID
    request_ids: list[strawberry.ID]


@strawberry.input
class DetachRequestsFromPlanInput(SparkGraphQLInput):
    request_ids: list[strawberry.ID]


def _pipeline_for_plan(plan_id: int) -> ActivationPlanPipeline:
    """Aggregate pipeline counts for live (non-deleted) requests on a plan."""
    from recaps import models as rm
    from recaps.filed import custom_filed_q, legacy_filed_q

    qs = models.Request.objects.filter(
        activation_plan_id=plan_id, deleted_at__isnull=True
    )
    planned = qs.count()
    approved = qs.filter(
        status__slug__in=["approved", "scheduled", "done"]
    ).count()
    staffed = qs.filter(status__slug__in=["scheduled", "done"]).count()

    filed_legacy = rm.Recap.objects.filter(
        legacy_filed_q(),
        event__request_id=OuterRef("pk"),
        archived_at__isnull=True,
    )
    filed_custom = rm.CustomRecap.objects.filter(
        custom_filed_q(),
        event__request_id=OuterRef("pk"),
        archived_at__isnull=True,
    )
    executed = (
        qs.annotate(has_filed=Exists(filed_legacy) | Exists(filed_custom))
        .filter(has_filed=True)
        .count()
    )

    verified_legacy = rm.Recap.objects.filter(
        legacy_filed_q(),
        event__request_id=OuterRef("pk"),
        approved=True,
        archived_at__isnull=True,
    )
    verified_custom = rm.CustomRecap.objects.filter(
        custom_filed_q(),
        event__request_id=OuterRef("pk"),
        approved=True,
        archived_at__isnull=True,
    )
    verified = (
        qs.annotate(
            has_verified=Exists(verified_legacy) | Exists(verified_custom)
        )
        .filter(has_verified=True)
        .count()
    )

    return ActivationPlanPipeline(
        planned=planned,
        approved=approved,
        staffed=staffed,
        executed=executed,
        verified=verified,
    )


def _serialize_plan(plan: models.ActivationPlan) -> ActivationPlanType:
    pipe = _pipeline_for_plan(plan.id)
    owner = getattr(plan, "owner", None)
    owner_name = None
    owner_email = None
    owner_id = None
    if owner is not None:
        owner_id = strawberry.ID(str(owner.id))
        first = (getattr(owner, "first_name", None) or "").strip()
        last = (getattr(owner, "last_name", None) or "").strip()
        owner_name = f"{first} {last}".strip() or None
        owner_email = getattr(owner, "email", None) or None
    return ActivationPlanType(
        id=strawberry.ID(str(plan.id)),
        uuid=str(plan.uuid),
        name=plan.name or "",
        concept_brief=plan.concept_brief or "",
        start_date=plan.start_date.isoformat() if plan.start_date else None,
        end_date=plan.end_date.isoformat() if plan.end_date else None,
        markets=list(plan.markets or []),
        target_count=plan.target_count,
        request_count=pipe.planned,
        pipeline=pipe,
        owner_id=owner_id,
        owner_name=owner_name,
        owner_email=owner_email,
    )


def _member_tenant_ids(user_id) -> set[int]:
    from tenants.models import TenantedUser

    return set(
        TenantedUser.objects.filter(user_id=user_id, is_active=True).values_list(
            "tenant_id", flat=True
        )
    )


def _writable_plan(plan_id: int, user_id, is_admin: bool) -> models.ActivationPlan:
    """The plan, if the caller may change it: admins any brand, everyone
    else only a brand they're an active member of. A plan in another brand
    answers "not found", so a probe can't confirm it exists."""
    plan = models.ActivationPlan.objects.filter(id=plan_id).first()
    if plan is None or (
        not is_admin and plan.tenant_id not in _member_tenant_ids(user_id)
    ):
        raise GraphQLError("Plan not found.")
    return plan


def _check_owner(owner_id: int | None, tenant_id: int, is_admin: bool) -> None:
    """A non-admin may only name an owner from the plan's own brand (the
    owner's name and email are echoed back, so an arbitrary user id would
    read out any account's contact details)."""
    if owner_id is None or is_admin:
        return
    from tenants.models import TenantedUser

    if not TenantedUser.objects.filter(
        user_id=owner_id, tenant_id=tenant_id, is_active=True
    ).exists():
        raise GraphQLError("Owner must be a member of this brand.")


class ActivationPlanService(SparkGraphQLMixin):
    async def resolve_tenant_for_user(self, info, tenant_id: strawberry.ID | None):
        user = await self.get_user(info)
        is_spark = await self.is_admin_request(info, user=user)
        if is_spark and tenant_id:
            return await self._get_tenant_without_membership(tenant_id)
        resolved = None
        if tenant_id not in (None, ""):
            resolved = resolve_id_to_int(tenant_id)
        return await self.get_tenant(user, resolved)


@strawberry.type
class ActivationPlanQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activation_plans(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        first: int | None = 50,
    ) -> List[ActivationPlanType]:
        service = ActivationPlanService()
        tenant = await service.resolve_tenant_for_user(info, tenant_id)

        def _list() -> list[ActivationPlanType]:
            rows = list(
                models.ActivationPlan.objects.filter(tenant_id=tenant.id)
                .select_related("owner")
                .order_by("-start_date", "-created_at")[: max(1, min(first or 50, 200))]
            )
            return [_serialize_plan(p) for p in rows]

        return await sync_to_async(_list)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activation_plan(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> ActivationPlanType | None:
        service = ActivationPlanService()
        user = await service.get_user(info)
        # DB-backed admin check, resolved before the sync block: the JWT
        # user's role doesn't hydrate in async resolvers and the old sync
        # read ignored IGNITE_ADMIN_EXCLUDE.
        is_admin = await service.is_admin_request(info, user=user)

        def _get() -> ActivationPlanType | None:
            qs = models.ActivationPlan.objects.select_related("owner")
            if id:
                pk = resolve_id_to_int(id)
                plan = qs.filter(id=pk).first()
            elif uuid:
                plan = qs.filter(uuid=uuid).first()
            else:
                raise GraphQLError("Provide id or uuid.")
            if plan is None:
                return None
            if not is_admin:
                from tenants.models import TenantedUser

                ok = TenantedUser.objects.filter(
                    user_id=user.id, tenant_id=plan.tenant_id, is_active=True
                ).exists()
                if not ok:
                    # Same answer as a missing plan, so a probe can't
                    # confirm another brand's plan exists.
                    return None
            return _serialize_plan(plan)

        return await sync_to_async(_get)()

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def program_pacing(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str | None = None,
        end_date: str | None = None,
        activation_plan_id: strawberry.ID | None = None,
        states: list[str] | None = None,
        chains: list[str] | None = None,
    ) -> ProgramPacingType:
        """Tenant-scoped completed / scheduled / target activation pacing."""
        user = info.context.request.user
        is_admin, allowed = await _accessible_tenants(user)
        tid = resolve_id_to_int(tenant_id)
        if not is_admin and tid not in (allowed or set()):
            raise GraphQLError("Not allowed for this tenant.")

        start_d = _parse_date(start_date)
        end_d = _parse_date(end_date)
        plan_pk = resolve_id_to_int(activation_plan_id) if activation_plan_id else None

        def _compute() -> ProgramPacingType:
            from django.db.models import Sum
            from django.db.models.functions import Coalesce
            from recaps import models as rm
            from recaps.filed import custom_filed_q, legacy_filed_q
            from recaps.tenant_overview import (
                _ACTIVATION_STATUS_Q,
                _inclusive_dates_to_window,
            )

            eff_start = start_d
            eff_end = end_d
            plan = None
            if plan_pk is not None:
                plan = models.ActivationPlan.objects.filter(
                    id=plan_pk, tenant_id=tid
                ).first()
                if plan is None:
                    raise GraphQLError("Plan not found.")
                if eff_start is None and plan.start_date is not None:
                    eff_start = plan.start_date
                if eff_end is None and plan.end_date is not None:
                    eff_end = plan.end_date
                target = plan.target_count
                plan_name = plan.name
            else:
                plan_name = None
                plan_qs = models.ActivationPlan.objects.filter(
                    tenant_id=tid, target_count__isnull=False
                )
                if eff_start is not None:
                    plan_qs = plan_qs.filter(
                        Q(end_date__isnull=True) | Q(end_date__gte=eff_start)
                    )
                if eff_end is not None:
                    plan_qs = plan_qs.filter(
                        Q(start_date__isnull=True) | Q(start_date__lte=eff_end)
                    )
                agg = plan_qs.aggregate(total=Sum("target_count"))
                target = agg["total"]

            approved_legacy = rm.Recap.objects.filter(
                legacy_filed_q(),
                event_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
            )
            approved_custom = rm.CustomRecap.objects.filter(
                custom_filed_q(),
                event_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            )
            ev_qs = models.Event.objects.filter(
                tenant_id=tid, exclude_from_dashboard=False
            ).filter(Q(request__isnull=True) | Q(request__deleted_at__isnull=True))
            if plan is not None:
                ev_qs = ev_qs.filter(request__activation_plan_id=plan.id)
            window = _inclusive_dates_to_window(eff_start, eff_end)
            if window is not None:
                win_start, win_end = window
                ev_qs = ev_qs.annotate(
                    _evtdate=Coalesce("date", "start_time", "request__date")
                ).filter(_evtdate__gte=win_start)
                if win_end is not None:
                    ev_qs = ev_qs.filter(_evtdate__lt=win_end)
            st_ev_q = event_states_q(states)
            if st_ev_q is not None:
                ev_qs = ev_qs.filter(st_ev_q)
            ch_ev_q = event_chains_q(chains)
            if ch_ev_q is not None:
                ev_qs = ev_qs.filter(ch_ev_q)
            completed = (
                ev_qs.annotate(
                    _has_approved=Exists(approved_legacy) | Exists(approved_custom)
                )
                .filter(_has_approved=True)
                .count()
            )

            req_approved_legacy = rm.Recap.objects.filter(
                legacy_filed_q(),
                event__request_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
            )
            req_approved_custom = rm.CustomRecap.objects.filter(
                custom_filed_q(),
                event__request_id=OuterRef("pk"),
                approved=True,
                archived_at__isnull=True,
                exclude_from_aggregates=False,
            )
            req_qs = models.Request.objects.filter(
                tenant_id=tid, deleted_at__isnull=True
            ).filter(_ACTIVATION_STATUS_Q)
            if plan is not None:
                req_qs = req_qs.filter(activation_plan_id=plan.id)
            if eff_start is not None:
                req_qs = req_qs.filter(date__date__gte=eff_start)
            if eff_end is not None:
                req_qs = req_qs.filter(date__date__lte=eff_end)
            st_req_q = request_states_q(states)
            if st_req_q is not None:
                req_qs = req_qs.filter(st_req_q)
            ch_req_q = request_chains_q(chains)
            if ch_req_q is not None:
                req_qs = req_qs.filter(ch_req_q)
            scheduled = (
                req_qs.annotate(
                    _has_approved=Exists(req_approved_legacy)
                    | Exists(req_approved_custom)
                )
                .filter(_has_approved=False)
                .count()
            )

            if target is not None:
                target_int = int(target)
                remaining = max(0, target_int - completed - scheduled)
                pace_pct = (
                    round((completed / target_int) * 100, 1)
                    if target_int > 0
                    else None
                )
            else:
                target_int = None
                remaining = None
                pace_pct = None

            return ProgramPacingType(
                completed=completed,
                scheduled=scheduled,
                target=target_int,
                remaining=remaining,
                pace_pct=pace_pct,
                plan_name=plan_name,
                start_date=eff_start.isoformat() if eff_start else None,
                end_date=eff_end.isoformat() if eff_end else None,
            )

        return await sync_to_async(_compute, thread_sensitive=True)()


@strawberry.type
class ActivationPlanMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_activation_plan(
        self,
        info: strawberry.Info,
        input: CreateActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            tenant = await service.resolve_tenant_for_user(info, input.tenant_id)
            name = (input.name or "").strip()
            if not name:
                raise GraphQLError("Plan name is required.")

            owner_id = None
            if input.owner_id:
                owner_id = resolve_id_to_int(input.owner_id)
            is_admin = await service.is_admin_request(info, user=user)

            def _create() -> models.ActivationPlan:
                _check_owner(owner_id, tenant.id, is_admin)
                if input.target_count is not None and input.target_count < 0:
                    raise GraphQLError("targetCount must be non-negative.")
                return models.ActivationPlan.objects.create(
                    name=name,
                    concept_brief=(input.concept_brief or "").strip(),
                    start_date=_parse_date(input.start_date),
                    end_date=_parse_date(input.end_date),
                    markets=_clean_markets(input.markets),
                    target_count=input.target_count,
                    tenant=tenant,
                    owner_id=owner_id or user.id,
                    created_by=user,
                    updated_by=user,
                )

            plan = await sync_to_async(_create)()
            serialized = await sync_to_async(_serialize_plan)(plan)
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan created.",
                input_obj=input,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_activation_plan(
        self,
        info: strawberry.Info,
        input: UpdateActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            pk = resolve_id_to_int(input.id)
            is_admin = await service.is_admin_request(info, user=user)

            def _update() -> models.ActivationPlan:
                plan = _writable_plan(pk, user.id, is_admin)
                if input.name is not None:
                    name = input.name.strip()
                    if not name:
                        raise GraphQLError("Plan name cannot be empty.")
                    plan.name = name
                if input.concept_brief is not None:
                    plan.concept_brief = input.concept_brief.strip()
                if input.start_date is not None:
                    plan.start_date = (
                        _parse_date(input.start_date) if input.start_date else None
                    )
                if input.end_date is not None:
                    plan.end_date = (
                        _parse_date(input.end_date) if input.end_date else None
                    )
                if input.markets is not None:
                    plan.markets = _clean_markets(input.markets)
                if input.clear_target_count:
                    plan.target_count = None
                elif input.target_count is not None:
                    if input.target_count < 0:
                        raise GraphQLError("targetCount must be non-negative.")
                    plan.target_count = input.target_count
                if input.clear_owner:
                    plan.owner_id = None
                elif input.owner_id:
                    owner_id = resolve_id_to_int(input.owner_id)
                    _check_owner(owner_id, plan.tenant_id, is_admin)
                    plan.owner_id = owner_id
                plan.updated_by = user
                plan.save()
                return plan

            plan = await sync_to_async(_update)()
            serialized = await sync_to_async(_serialize_plan)(plan)
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan updated.",
                input_obj=input,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_activation_plan(
        self,
        info: strawberry.Info,
        input: DeleteActivationPlanInput,
    ) -> ActivationPlanDetailResponse:
        """Detach requests then delete the plan row (requests stay live)."""
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            pk = resolve_id_to_int(input.id)
            is_admin = await service.is_admin_request(info, user=user)

            def _delete() -> None:
                plan = _writable_plan(pk, user.id, is_admin)
                models.Request.objects.filter(activation_plan_id=pk).update(
                    activation_plan_id=None
                )
                plan.delete()

            await sync_to_async(_delete)()
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=True,
                message="Plan deleted. Requests were detached, not deleted.",
                input_obj=input,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                ActivationPlanDetailResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def attach_requests_to_plan(
        self,
        info: strawberry.Info,
        input: AttachRequestsToPlanInput,
    ) -> AttachRequestsToPlanResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            plan_id = resolve_id_to_int(input.activation_plan_id)
            req_ids = [resolve_id_to_int(rid) for rid in (input.request_ids or [])]
            if not req_ids:
                raise GraphQLError("Provide at least one request id.")

            is_admin = await service.is_admin_request(info, user=user)

            def _attach() -> tuple[models.ActivationPlan, int]:
                plan = _writable_plan(plan_id, user.id, is_admin)
                updated = models.Request.objects.filter(
                    id__in=req_ids,
                    tenant_id=plan.tenant_id,
                    deleted_at__isnull=True,
                ).update(activation_plan_id=plan.id)
                plan.updated_by = user
                plan.save(update_fields=["updated_by", "updated_at"])
                return plan, updated

            plan, updated = await sync_to_async(_attach)()
            serialized = await sync_to_async(_serialize_plan)(plan)
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=True,
                message=f"Attached {updated} request(s) to plan.",
                input_obj=input,
                updated_count=updated,
                activation_plan=serialized,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def detach_requests_from_plan(
        self,
        info: strawberry.Info,
        input: DetachRequestsFromPlanInput,
    ) -> AttachRequestsToPlanResponse:
        service = ActivationPlanService()
        try:
            user = await service.get_user(info)
            req_ids = [resolve_id_to_int(rid) for rid in (input.request_ids or [])]
            if not req_ids:
                raise GraphQLError("Provide at least one request id.")
            is_admin = await service.is_admin_request(info, user=user)

            def _detach() -> int:
                qs = models.Request.objects.filter(
                    id__in=req_ids, deleted_at__isnull=True
                )
                if not is_admin:
                    # Only requests in the caller's own brands.
                    qs = qs.filter(tenant_id__in=_member_tenant_ids(user.id))
                return qs.update(activation_plan_id=None)

            updated = await sync_to_async(_detach)()
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=True,
                message=f"Detached {updated} request(s) from plan.",
                input_obj=input,
                updated_count=updated,
            )
        except GraphQLError as exc:
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
        except Exception as exc:  # noqa: BLE001
            return build_mutation_response(
                AttachRequestsToPlanResponse,
                success=False,
                message=str(exc),
                input_obj=input,
            )
