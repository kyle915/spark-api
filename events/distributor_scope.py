"""Distributor-scoped read access built on the existing ``UserDistributor`` model.

Zero DB migrations. When an Ignite admin assigns one or more ``Distributor``
records (e.g. UNFI, KeHE, regional broker) to a brand/broker user via
``UserDistributor``, that user is treated as a read-only distributor stakeholder
within those tenants:
- Reads (Events, Requests, Recaps, Custom Recaps, Dashboard metrics, Voice
  Intelligence) are automatically narrowed to their assigned distributor IDs.
- Consolidated brand-wide write/export/cost surfaces (reschedule, BI exports,
  data packs, consolidated Demo Costs) are denied for distributor-scoped users.
- Ignite staff/admins are never restricted by ``UserDistributor``.
"""

from __future__ import annotations

from typing import Any, List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.db.models import Q
from graphql import GraphQLError

from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated


def _is_ignite_admin(user: Any) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_superuser", False) or getattr(user, "is_staff", False):
        return True
    try:
        from brand_chat.help_knowledge import is_ignite_admin_user

        return bool(is_ignite_admin_user(user))
    except Exception:  # noqa: BLE001
        return False


def _resolve_int(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        return int(resolve_id_to_int(str(raw)))
    except Exception:  # noqa: BLE001
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None


def user_distributor_ids(
    user: Any,
    tenant_id: int | None = None,
    *,
    is_admin: bool | None = None,
) -> list[int] | None:
    """Return assigned Distributor PKs for a scoped non-admin user, else ``None``.

    ``None`` means unrestricted (admin, or regular brand user with no
    ``UserDistributor`` assignments). A non-empty ``list[int]`` means the caller
    is a distributor/broker stakeholder whose reads must be restricted to those
    distributor IDs. When callers have already resolved admin status on the
    request, passing ``is_admin`` skips a duplicate DB user/status lookup.
    """
    if not user or not getattr(user, "is_authenticated", False):
        return None
    if is_admin is True:
        return None
    if is_admin is None and _is_ignite_admin(user):
        return None

    from events.models import UserDistributor

    qs = UserDistributor.objects.filter(user_id=user.pk)
    if tenant_id is not None:
        qs = qs.filter(distributor__tenant_id=tenant_id)
    ids = sorted({int(did) for did in qs.values_list("distributor_id", flat=True) if did})
    return ids if ids else None


def is_distributor_scoped_user(user: Any, tenant_id: int | None = None) -> bool:
    return bool(user_distributor_ids(user, tenant_id))


async def refuse_distributor_write(
    user: Any, tenant_id: Any, action: str
) -> None:
    """Raise when ``user`` is a read-only distributor login on this brand."""
    if tenant_id is not None and await sync_to_async(is_distributor_scoped_user)(
        user, tenant_id
    ):
        raise GraphQLError(
            f"Distributor accounts have read-only access and cannot {action}."
        )


def distributor_names_for_user(user: Any, tenant_id: int | None = None) -> list[str]:
    ids = user_distributor_ids(user, tenant_id)
    if not ids:
        return []
    from events.models import Distributor

    return list(
        Distributor.objects.filter(id__in=ids)
        .order_by("name")
        .values_list("name", flat=True)
    )


def event_distributor_q(distributor_ids: list[int]) -> Q:
    return Q(distributor_id__in=distributor_ids) | Q(request__distributor_id__in=distributor_ids)


def recap_distributor_q(
    distributor_ids: list[int], event_prefix: str = "event__"
) -> Q:
    return Q(**{f"{event_prefix}distributor_id__in": distributor_ids}) | Q(
        **{f"{event_prefix}request__distributor_id__in": distributor_ids}
    )


def _global_id(type_name: str, pk: int) -> str:
    from strawberry.relay import to_base64

    return to_base64(type_name, str(pk))


@strawberry.type
class DistributorScopeSummary:
    is_distributor_scoped: bool
    distributor_ids: List[str]
    distributor_names: List[str]


@strawberry.type
class UserDistributorAssignment:
    id: str
    user_id: str
    user_email: str
    user_name: str
    distributor_id: str
    distributor_name: str


@strawberry.type
class UserDistributorMutationResponse:
    success: bool
    message: str
    assignment: Optional[UserDistributorAssignment] = None


def _serialize_assignment(row) -> UserDistributorAssignment:
    u = row.user
    full = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
    return UserDistributorAssignment(
        id=str(row.uuid),
        user_id=_global_id("User", row.user_id),
        user_email=str(getattr(u, "email", "") or ""),
        user_name=full or str(getattr(u, "username", "") or getattr(u, "email", "") or ""),
        distributor_id=_global_id("Distributor", row.distributor_id),
        distributor_name=str(getattr(row.distributor, "name", "") or ""),
    )


@strawberry.type
class DistributorScopeQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def my_distributor_scope(
        self,
        info: strawberry.Info,
        tenant_id: Optional[strawberry.ID] = None,
    ) -> DistributorScopeSummary:
        request = getattr(info.context, "request", None)
        user = getattr(request, "user", None)
        tid = _resolve_int(tenant_id)

        def _load():
            ids = user_distributor_ids(user, tid)
            if not ids:
                return DistributorScopeSummary(
                    is_distributor_scoped=False,
                    distributor_ids=[],
                    distributor_names=[],
                )
            from events.models import Distributor

            dists = list(
                Distributor.objects.filter(id__in=ids)
                .order_by("name")
                .only("id", "name")
            )
            return DistributorScopeSummary(
                is_distributor_scoped=True,
                distributor_ids=[_global_id("Distributor", d.id) for d in dists],
                distributor_names=[d.name for d in dists],
            )

        return await sync_to_async(_load)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def user_distributors(
        self,
        info: strawberry.Info,
        tenant_id: Optional[strawberry.ID] = None,
        user_id: Optional[strawberry.ID] = None,
    ) -> List[UserDistributorAssignment]:
        request = getattr(info.context, "request", None)
        actor = getattr(request, "user", None)
        if not _is_ignite_admin(actor):
            return []
        tid = _resolve_int(tenant_id)
        uid = _resolve_int(user_id)

        def _load():
            from events.models import UserDistributor

            qs = UserDistributor.objects.select_related("user", "distributor").order_by(
                "distributor__name", "user__email", "id"
            )
            if tid is not None:
                qs = qs.filter(distributor__tenant_id=tid)
            if uid is not None:
                qs = qs.filter(user_id=uid)
            seen: set[tuple[int, int]] = set()
            out: list[UserDistributorAssignment] = []
            for row in qs[:500]:
                key = (row.user_id, row.distributor_id)
                if key in seen:
                    continue
                seen.add(key)
                out.append(_serialize_assignment(row))
            return out

        return await sync_to_async(_load)()


@strawberry.type
class DistributorScopeMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def assign_user_distributor(
        self,
        info: strawberry.Info,
        user_id: strawberry.ID,
        distributor_id: strawberry.ID,
    ) -> UserDistributorMutationResponse:
        request = getattr(info.context, "request", None)
        actor = getattr(request, "user", None)
        if not _is_ignite_admin(actor):
            return UserDistributorMutationResponse(
                success=False,
                message="Only Ignite staff can assign distributor access.",
            )
        uid = _resolve_int(user_id)
        did = _resolve_int(distributor_id)
        if not uid or not did:
            return UserDistributorMutationResponse(
                success=False,
                message="Valid user and distributor IDs are required.",
            )

        def _save():
            from django.contrib.auth import get_user_model
            from events.models import Distributor, UserDistributor

            User = get_user_model()
            target_user = User.objects.filter(id=uid).first()
            dist = Distributor.objects.filter(id=did).first()
            if not target_user or not dist:
                return UserDistributorMutationResponse(
                    success=False,
                    message="User or distributor not found.",
                )
            existing = (
                UserDistributor.objects.select_related("user", "distributor")
                .filter(user_id=uid, distributor_id=did)
                .order_by("id")
                .first()
            )
            if existing is not None:
                return UserDistributorMutationResponse(
                    success=True,
                    message="Distributor access already assigned.",
                    assignment=_serialize_assignment(existing),
                )
            label = f"{(target_user.email or target_user.username or 'user')} · {dist.name}"[:100]
            created = UserDistributor.objects.create(
                name=label,
                user=target_user,
                distributor=dist,
                created_by=actor,
                updated_by=actor,
            )
            created.user = target_user
            created.distributor = dist
            return UserDistributorMutationResponse(
                success=True,
                message=f"Assigned {dist.name} distributor view.",
                assignment=_serialize_assignment(created),
            )

        return await sync_to_async(_save)()

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def remove_user_distributor(
        self,
        info: strawberry.Info,
        user_id: strawberry.ID,
        distributor_id: strawberry.ID,
    ) -> UserDistributorMutationResponse:
        request = getattr(info.context, "request", None)
        actor = getattr(request, "user", None)
        if not _is_ignite_admin(actor):
            return UserDistributorMutationResponse(
                success=False,
                message="Only Ignite staff can manage distributor access.",
            )
        uid = _resolve_int(user_id)
        did = _resolve_int(distributor_id)
        if not uid or not did:
            return UserDistributorMutationResponse(
                success=False,
                message="Valid user and distributor IDs are required.",
            )

        def _delete():
            from events.models import UserDistributor

            deleted, _ = UserDistributor.objects.filter(
                user_id=uid, distributor_id=did
            ).delete()
            if deleted == 0:
                return UserDistributorMutationResponse(
                    success=False,
                    message="Distributor assignment not found.",
                )
            return UserDistributorMutationResponse(
                success=True,
                message="Removed distributor access.",
            )

        return await sync_to_async(_delete)()
