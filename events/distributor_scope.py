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

import asyncio
from typing import Any, Callable, List, Optional

import strawberry
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.db.models.functions import Lower
from graphql import ExecutionResult, GraphQLError, OperationType
from strawberry.extensions import SchemaExtension

from utils.db import run_offthread
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    _is_admin_access,
    resolve_request_user_access,
    trusted_ignite_domain_users,
)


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


async def caller_distributor_ids(
    info: strawberry.Info, tenant_id: int | None
) -> list[int] | None:
    """The distributors this caller is held to on one brand; None for Ignite
    staff and for anyone who reads the whole brand. Looked up once per request,
    also when the rows of a list ask side by side."""
    request = getattr(info.context, "request", None)
    user: Any = getattr(request, "user", None)
    if not getattr(user, "is_authenticated", False):
        return None

    async def _load() -> list[int] | None:
        access = await resolve_request_user_access(user, request=request)
        if _is_admin_access(*access):
            return None
        return await run_offthread(
            user_distributor_ids, user, tenant_id, is_admin=False
        )

    lookups = getattr(request, "_spark_distributor_lookups", None)
    if not isinstance(lookups, dict):
        lookups = {}
        setattr(request, "_spark_distributor_lookups", lookups)
    key = (user.pk, tenant_id)
    if key not in lookups:
        lookups[key] = asyncio.ensure_future(_load())
    return await asyncio.shield(lookups[key])


def distributor_rows_q(
    user: Any, own: Callable[[list[int]], Q], tenant_field: str = "tenant_id"
) -> Q | None:
    """Filter for a list that can hold several brands: ``own`` on the brands
    where ``user`` is a distributor login, every row on their other brands.
    None when there is nothing to narrow. Not for Ignite staff."""
    from events.models import UserDistributor

    pairs = list(
        UserDistributor.objects.filter(user_id=user.pk).values_list(
            "distributor_id", "distributor__tenant_id"
        )
    )
    if not pairs:
        return None
    return own(sorted({pk for pk, _ in pairs})) | ~Q(
        **{f"{tenant_field}__in": {brand for _, brand in pairs}}
    )


def own_side_q(user) -> Q | None:
    """The brand seats (``TenantedUser`` rows) a distributor login may list: all
    but the logins of the brand's other distributors. None when ``user`` is a
    distributor on no brand."""
    from events.models import UserDistributor

    logins = UserDistributor.objects.filter(
        user_id=OuterRef("user_id"), distributor__tenant_id=OuterRef("tenant_id")
    )
    return distributor_rows_q(
        user, lambda ids: Q(~Exists(logins.exclude(distributor_id__in=ids)))
    )


async def own_rows(
    info: strawberry.Info,
    rows: QuerySet,
    own: Callable[[list[int]], Q],
    tenant_field: str = "tenant_id",
) -> QuerySet:
    """``rows`` this caller may read: a distributor login keeps the ones that
    match ``own``; every other login, and its other brands, keep them all."""
    request = info.context.request
    access = await resolve_request_user_access(request.user, request=request)
    if _is_admin_access(*access):
        return rows
    mine = await run_offthread(distributor_rows_q, request.user, own, tenant_field)
    return rows if mine is None else rows.filter(mine)


async def own_event_rows(
    info: strawberry.Info,
    rows: QuerySet,
    event_prefix: str = "event__",
    tenant_field: str = "tenant_id",
) -> QuerySet:
    """:func:`own_rows` for rows that hang off an event: a distributor login
    keeps the ones on its own events."""
    return await own_rows(
        info, rows, lambda ids: recap_distributor_q(ids, event_prefix), tenant_field
    )


def distributor_logins(tenant_id: Any = None, about: Any = None) -> QuerySet:
    """The ``UserDistributor`` rows of a brand's distributor logins, or of every
    brand's. Never Ignite staff. When ``about`` is an event or a request, the
    logins of its own distributor are left out."""
    from events.models import Event, Request, UserDistributor
    from tenants.models import Role

    rows = UserDistributor.objects.exclude(
        Q(user__is_staff=True)
        | Q(user__is_superuser=True)
        | Q(user__role__slug=Role.SPARK_ADMIN_SLUG)
        | Q(user__in=trusted_ignite_domain_users())
    )
    if tenant_id is not None:
        rows = rows.filter(distributor__tenant_id=tenant_id)
    if isinstance(about, (Event, Request)):
        this = type(about).objects.filter(pk=about.pk)
        own = Q(distributor__in=this.values("distributor_id"))
        if isinstance(about, Event):
            own |= Q(distributor__in=this.values("request__distributor_id"))
        rows = rows.exclude(
            user_id__in=UserDistributor.objects.filter(own).values("user_id")
        )
    return rows


def hears_about_brand(about: Any = None, *, user: str = "user_id") -> Any:
    """Filter for a list of a brand's logins: who to tell about the brand.

    For anything sent to people picked from a brand's logins (emails, in-app
    notices, calendar copies). It leaves the brand's distributor logins out.
    ``about`` is the thing at hand, for rows with no ``tenant_id`` of their own
    and for one event or request, which its own distributor hears about too.
    ``user`` is the column with the login. An address staff typed into a
    brand's own recipient list does not come through here, so it stays."""
    tenant_id = OuterRef("tenant_id") if about is None else about.tenant_id
    return ~Exists(distributor_logins(tenant_id, about).filter(user_id=OuterRef(user)))


def without_distributor_emails(emails: list[str], tenant_id: int) -> list[str]:
    """``hears_about_brand`` for a list that is only addresses."""
    held = set(
        distributor_logins(tenant_id)
        .annotate(email_lower=Lower("user__email"))
        .values_list("email_lower", flat=True)
    )
    return [email for email in emails if email.lower() not in held]


# In-app notices about a brand as a whole. None of them is about one event.
WHOLE_BRAND_NOTICES = (
    "brand_kit_faq_draft", "brand_kit_proposal", "brand_kit_proposal_reviewed",
    "buyer_deck_opened", "buyer_inquiry", "chat", "pilot_lifecycle_reminder",
    "pos_alias_review", "recap_deck_ready", "staffing_request_update",
)


def own_notices(notices: QuerySet, user: Any) -> QuerySet:
    """The in-app notices this login may read. A distributor login keeps the
    whole-brand ones only for the brands it is a full member of. An ambassador
    reads everything sent to them."""
    from tenants.models import Role, TenantedUser

    held = list(
        distributor_logins()
        .filter(user_id=user.pk)
        .exclude(user__role__slug=Role.AMBASSADOR_SLUG)
        .values_list("distributor__tenant_id", flat=True)
    )
    if not held:
        return notices
    full = list(
        TenantedUser.objects.filter(user_id=user.pk, is_active=True)
        .exclude(tenant_id__in=held)
        .values_list("tenant_id", flat=True)
    )
    named = [*full, *(str(pk) for pk in full)]
    return notices.filter(
        ~Q(kind__in=WHOLE_BRAND_NOTICES)
        | Q(data__tenantId__in=named)
        | Q(data__tenant_id__in=named)
    )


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


# What a read-only distributor login may still run: signing in, their own
# account and email settings, asking for help, and downloads, which are
# narrowed to their own events where they are built. Everything else refuses.
DISTRIBUTOR_MUTATIONS = frozenset(
    {
        "__typename",
        # sign-in
        "tokenAuth", "refreshToken", "verifyToken", "verifyAccount",
        "revokeToken", "requestMagicLink", "loginWithMagicToken",
        "socialAuthGoogle", "socialAuthApple", "googleSignIn", "appleSignIn",
        "forgotPassword", "requestPasswordReset", "confirmPasswordReset",
        "resetPasswordWithCode", "changeUserPassword", "acceptLegalTerms",
        "acceptWorkspaceInvitation", "approveAiSignIn", "revokeAiConnection",
        "switchWorkspaceContext",
        # their own settings
        "setMyPreferences", "setMyNotificationPreference", "setPushPreferences",
        "setMyDigestTerritoryScope",
        # turning the monthly report off; the mutation refuses turning it on
        "setMyReportSubscription",
        "rotateCalendarFeedToken", "connectGoogleCalendar",
        "disconnectGoogleCalendar", "googleCalendarCallback",
        "markNotificationsRead", "dismissNotifications", "registerPushToken",
        # help
        "createSupportTicket", "askSparkHelp", "askBrandChat", "clearBrandChat",
        "reportBrandChatUnhelpful",
        # reads that happen to be mutations
        "recapFileDownloadUrl", "generateRecapPdf", "generateCustomRecapPdf",
        "generateCampaignReportPdf", "exportRecapXlsx", "exportRecapsXlsx",
        "exportCustomRecapXlsx", "exportCustomRecapsXlsx",
        "exportExpenseReceipts",
        "accountMapParseQuery", "accountMapOptimizeRoute",
        "generateFieldSamplingCalloutSummary",
    }
)


# Writes that check the brand of the record itself, so the call need not say it.
RECORD_BRAND_MUTATIONS = frozenset({"approveRequest", "declineRequest"})


def _named_tenants(value: Any) -> set[str]:
    """Every ``tenantId`` / ``tenantUuid`` anywhere in the arguments."""
    if isinstance(value, list):
        return {name for item in value for name in _named_tenants(item)}
    if not isinstance(value, dict):
        return set()
    found = set()
    for key, item in value.items():
        if key in ("tenantId", "tenantUuid"):
            found |= {str(item)} if item else set()
        else:
            found |= _named_tenants(item)
    return found


def _refuses_write(
    request: Any, user: Any, arguments: list[dict], writes: set[str]
) -> bool:
    """True when this caller is a distributor login on the brand the write is
    for. Somebody who is a full client of another brand as well may write
    there, when the call says so or when every one of ``writes`` checks the
    brand of its own record."""
    from events.models import UserDistributor
    from tenants.models import Role, Tenant, TenantedUser
    from utils.graphql.mixins import SELECTED_TENANT_HEADER

    if _is_ignite_admin(user):
        return False
    scoped = set(
        UserDistributor.objects.filter(user_id=user.pk).values_list(
            "distributor__tenant_id", flat=True
        )
    )
    # An ambassador only ever writes their own shifts and recaps.
    if (
        not scoped
        or type(user).objects.filter(pk=user.pk, role__slug=Role.AMBASSADOR_SLUG).exists()
    ):
        return False
    full = set(
        TenantedUser.objects.filter(user_id=user.pk, is_active=True)
        .exclude(tenant_id__in=scoped)
        .values_list("tenant_id", flat=True)
    )
    if not full:
        return True
    named = {name for args in arguments for name in _named_tenants(args)}
    if not named:
        header = (getattr(request, "headers", None) or {}).get(SELECTED_TENANT_HEADER)
        named = {header} if header else set()
    if not named:
        return not writes <= RECORD_BRAND_MUTATIONS
    ids = set()
    for name in named:
        pk = _resolve_int(name)
        if pk is None:
            try:
                pk = Tenant.objects.filter(uuid=name).values_list("id", flat=True).first()
            except (ValueError, ValidationError):
                pass
        ids.add(pk)
    return not ids <= full


class DistributorReadOnly(SchemaExtension):
    """One gate for every write, so a new mutation is refused by default."""

    async def on_execute(self):
        from utils.abuse.graphql_extension import (
            _args,
            _fragments,
            _operation,
            _root_fields,
        )

        ctx = self.execution_context
        request = getattr(ctx.context, "request", None)
        user = getattr(request, "user", None)
        document = ctx.graphql_document
        op = _operation(document, ctx.operation_name) if document is not None else None
        if (
            op is not None
            and op.operation == OperationType.MUTATION
            and getattr(user, "is_authenticated", False)
        ):
            roots = _root_fields(op, _fragments(document))
            writes = {f.name.value for f in roots} - DISTRIBUTOR_MUTATIONS
            if writes:
                arguments = [_args(f, ctx.variables) for f in roots]
                if await sync_to_async(_refuses_write)(
                    request, user, arguments, writes
                ):
                    # A result set here makes strawberry skip execution.
                    ctx.result = ExecutionResult(
                        data=None,
                        errors=[
                            GraphQLError(
                                "Distributor accounts have read-only access."
                            )
                        ],
                    )
        yield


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


def distributor_has_event(distributor_ids: list[int] | None, event_id: Any) -> bool:
    """True when a caller held to ``distributor_ids`` (None = the whole brand)
    may open this event and what hangs off it."""
    if not distributor_ids:
        return True
    from events.models import Event

    return Event.objects.filter(
        event_distributor_q(distributor_ids), pk=event_id
    ).exists()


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
