import datetime
import logging
from datetime import timedelta
from typing import Annotated, Any, List, TYPE_CHECKING

import strawberry
from utils.date_bounds import date_range_q, exact_date_q
from utils.db import run_offthread
from utils.graphql.permissions import StrictIsAuthenticated
from graphql import GraphQLError

from django.db.models import (
    Case,
    DateField,
    DateTimeField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    Model,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.utils import timezone
from django.db.models.functions import Cast, Coalesce

from events import types
from events import models
from events import admin_payloads
from events.distributor_scope import (
    caller_distributor_ids,
    own_rows,
    own_side_q,
    recap_distributor_q,
)
from tenants.models import Tenant, TenantedUser, Role

if TYPE_CHECKING:
    from ambassadors.types import LocationPingType
from events.inputs import (
    EventFiltersInput,
    EventTypeFiltersInput,
    EventStatusFiltersInput,
    RequestFiltersInput,
    ClientFiltersInput,
    LocationFiltersInput,
    DistributorFiltersInput,
    RetailerFiltersInput,
    RequestTypeFiltersInput,
    BillingEntityFiltersInput,
    RequestStatusFiltersInput,
    ProductTypeFiltersInput,
    ProductFiltersInput,
    RequestStoreManagerFiltersInput,
    DistanceUnit,
)

from utils import security_log
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.relay import (
    CountableConnection,
    connection_from_queryset_async,
)

logger = logging.getLogger(__name__)


def _is_bounded_event_date_window(
    filters: EventFiltersInput | None, max_days: int = 62
) -> bool:
    """True when ``filters`` restricts events to a single day or a <= ``max_days`` window."""
    if not filters:
        return False
    if getattr(filters, "date", None) or getattr(filters, "event_date", None):
        return True
    raw_start = getattr(filters, "start_date", None)
    raw_end = getattr(filters, "end_date", None)
    if not raw_start or not raw_end:
        return False
    try:
        s = datetime.date.fromisoformat(str(raw_start).strip()[:10])
        e = datetime.date.fromisoformat(str(raw_end).strip()[:10])
    except ValueError:
        return False
    return 0 <= (e - s).days <= max_days


def _resolve_filter_id(value: strawberry.ID | None, label: str) -> int | None:
    """Resolve relay/global IDs used in filters to database IDs."""
    if value in (None, ""):
        return None
    try:
        return resolve_id_to_int(value)
    except (TypeError, ValueError, GraphQLError) as exc:
        raise GraphQLError(f"Invalid {label} ID.") from exc


def booked_event_ids(user_id: int) -> QuerySet:
    """Ids of the events this ambassador is booked on or invited to.

    A booking the ambassador made for themselves by applying does not count
    until someone approves it: anyone can apply to any brand's event."""
    from ambassadors.models import AmbassadorEvent

    return (
        AmbassadorEvent.objects.filter(ambassador__user_id=user_id)
        .exclude(
            ~Q(source=AmbassadorEvent.SOURCE_WALKUP),
            is_approved=False,
            created_by_id=user_id,
        )
        .values("event_id")
    )


def user_on_tenant(user_id: int, tenant_id: int) -> bool:
    """True for an active member of the brand, or an ambassador booked on one
    of its events."""
    return (
        TenantedUser.objects.filter(
            user_id=user_id, tenant_id=tenant_id, is_active=True
        ).exists()
        or models.Event.objects.filter(
            tenant_id=tenant_id, id__in=booked_event_ids(user_id)
        ).exists()
    )


def brand_ambassadors(tenant_ids) -> QuerySet:
    """Ambassadors these brands deal with: their members, and anybody who
    applied for, was offered or was booked on one of their shifts or jobs."""
    from ambassadors.models import Ambassador, AmbassadorEvent
    from jobs.models import AmbassadorJob, JobApplication

    def _linked(rows: QuerySet) -> Q:
        return Q(Exists(rows.filter(tenant_id__in=tenant_ids)))

    return Ambassador.objects.filter(
        _linked(TenantedUser.objects.filter(user_id=OuterRef("user_id"), is_active=True))
        | _linked(AmbassadorEvent.objects.filter(ambassador_id=OuterRef("pk")))
        | _linked(JobApplication.objects.filter(ambassador_id=OuterRef("pk")))
        | _linked(AmbassadorJob.objects.filter(ambassador_id=OuterRef("pk")))
    )


async def _ambassador_event_scope(info: strawberry.Info):
    """For a non-admin ambassador: a Q limiting events to the brands they're
    an active member of plus the shifts they're booked on. None for anyone
    else (their tenant scoping is already done by resolve_tenant_id).

    resolve_tenant_id returns no tenant for an ambassador who names none, so
    the BA apps can open any shift they're on across brands; without this the
    `events` list handed a BA every brand's events. Role read from the DB
    (resolve_request_user_access), not the JWT user."""
    from utils.graphql.permissions import (
        _is_admin_access,
        resolve_request_user_access,
    )

    user = getattr(info.context.request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return None
    access = await resolve_request_user_access(user, request=info.context.request)
    if _is_admin_access(*access) or (access[0] or "") != "ambassador":
        return None
    user_id = user.pk

    def _scope():
        member = list(
            TenantedUser.objects.filter(user_id=user_id, is_active=True)
            .values_list("tenant_id", flat=True)
        )
        return Q(tenant_id__in=member) | Q(id__in=booked_event_ids(user_id))

    return await run_offthread(_scope)


async def caller_event_scope(info: strawberry.Info, tenant_id: int | None = None):
    """A Q for the events this caller may see inside the brand scope: an
    ambassador's own, a distributor login's own distributor. None for anyone
    who sees the whole brand."""
    from events.distributor_scope import event_distributor_q, user_distributor_ids

    scope = await _ambassador_event_scope(info)
    if scope is not None:
        return scope
    user = getattr(getattr(info.context, "request", None), "user", None)
    distributor_ids = await run_offthread(user_distributor_ids, user, tenant_id)
    return event_distributor_q(distributor_ids) if distributor_ids else None


class _StaffOnlyCrossTenantMixin:
    """For a brand's own business data (requests / the Master Tracker,
    store-manager contacts, client contacts, billing entities, distributors,
    request types): only staff and spark-admins read across brands. Ambassadors
    stay unrestricted on events (the BA apps open shifts across brands) but NOT
    here — a BA is scoped to the brands they're a member of, like a client."""

    def has_unrestricted_tenant_access(self, user) -> bool:
        if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
            return True
        return self.get_role_slug(user) == "spark-admin"


class _StaffOrBookedAmbassadorTenantMixin(_StaffOnlyCrossTenantMixin):
    """For catalog lookups shared with the mobile BA app (retailers, product
    types, products): deny unrestricted cross-tenant access for ambassadors,
    while still permitting an ambassador to query a specific tenant they are
    actively booked to work for via an approved or recent ``AmbassadorEvent``.

    A self-registered BA with no ``TenantedUser`` and no shift booking on a
    brand can never dump another brand's retailers, product types, or SKUs.
    """

    async def resolve_tenant_id(
        self,
        info: strawberry.Info,
        *,
        tenant_id: strawberry.ID | None = None,
        tenant_uuid: strawberry.ID | None = None,
    ) -> int | None:
        try:
            return await super().resolve_tenant_id(
                info,
                tenant_id=tenant_id,
                tenant_uuid=tenant_uuid,
            )
        except GraphQLError as exc:
            has_explicit_tenant = tenant_id is not None or tenant_uuid is not None
            if not has_explicit_tenant:
                raise
            user = await self.get_user(info)
            if self.get_role_slug(user) != Role.AMBASSADOR_SLUG:
                raise
            resolved_tenant_id: int | None = None
            if tenant_id is not None:
                try:
                    resolved_tenant_id = resolve_id_to_int(tenant_id)
                except (TypeError, ValueError, GraphQLError):
                    raise exc
            try:
                target_tenant = await self._get_tenant_without_membership(
                    tenant_id=resolved_tenant_id,
                    tenant_uuid=tenant_uuid,
                )
            except GraphQLError:
                raise exc

            def _has_booked_shift() -> bool:
                from ambassadors.models import AmbassadorEvent

                cutoff = timezone.now() - timedelta(days=90)
                return (
                    AmbassadorEvent.objects.filter(
                        ambassador__user_id=user.pk,
                        tenant_id=target_tenant.id,
                        event_id__in=booked_event_ids(user.pk),
                    )
                    .filter(Q(is_approved=True) | Q(event__date__gte=cutoff))
                    .exists()
                )

            if await run_offthread(_has_booked_shift):
                return target_tenant.id
            raise GraphQLError("Tenant access denied.") from exc


class BaseEventQueriesService(SparkGraphQLMixin):
    """Service for event queries."""

    ordering: tuple[str, ...] = ("-created_at",)

    def get_model(self) -> Model:
        """Get the model for the service."""
        raise NotImplementedError("Subclasses must implement this method.")

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service."""
        return self.get_model().objects.all()

    def get_filtered_queryset(
        self, tenant_id: int | None = None, q: str | None = None
    ) -> QuerySet:
        """Get the filtered queryset for the service."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    def get_ordered_queryset(
        self,
        tenant_id: strawberry.ID | None = None,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Return the filtered queryset with ordering applied."""
        queryset = self.get_filtered_queryset(tenant_id, q)
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        tenant_id: strawberry.ID | None = None,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 100,
        max_limit: int = 100,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for the queryset."""
        if queryset is None:
            queryset = self.get_ordered_queryset(tenant_id, q, ordering)
        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=default_limit,
                max_limit=max_limit,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc

    async def get_record(
        self,
        id: strawberry.ID | None = None,
        tenant_id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> Model | None:
        """Get a single record using id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            try:
                filters["id"] = resolve_id_to_int(id)
            except (TypeError, ValueError, GraphQLError) as exc:
                raise GraphQLError("Invalid ID.") from exc
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if tenant_id:
            filters["tenant_id"] = tenant_id
        if "id" not in filters and "uuid" not in filters:
            raise GraphQLError("Record not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Record not found.")

    async def get_record_by_uuid(
        self, uuid: str, tenant_id: strawberry.ID | None = None
    ) -> Model | None:
        """Get a single record by UUID."""
        return await self.get_record(uuid=uuid, tenant_id=tenant_id)

    def has_unrestricted_tenant_access(self, user) -> bool:
        """Return True when role can query any tenant without membership.

        Staff / superuser ALSO bypass — Kyle reported a blank
        /request/view/<uuid> page when the request belonged to a
        tenant he wasn't currently switched to. Same cross-tenant
        deep-link pattern as the staff-bypass we shipped on the
        tenants resolver (PR #531). Without this, a platform owner
        clicking a request URL from email or Slack lands on
        "Request not found" unless they happen to be on the right
        tenant first.
        """
        if getattr(user, "is_staff", False) or getattr(user, "is_superuser", False):
            return True
        return self.get_role_slug(user) in {"spark-admin", "ambassador"}

    async def resolve_tenant_id(
        self,
        info: strawberry.Info,
        *,
        tenant_id: strawberry.ID | None = None,
        tenant_uuid: strawberry.ID | None = None,
    ) -> int | None:
        """Resolve tenant id honoring unrestricted roles and error messaging."""
        user = await self.get_user(info)
        unrestricted = self.has_unrestricted_tenant_access(user)
        has_explicit_tenant = tenant_id is not None or tenant_uuid is not None
        resolved_tenant_id: int | None = None

        if tenant_id is not None:
            try:
                resolved_tenant_id = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError) as exc:
                raise GraphQLError("Invalid tenant ID.") from exc

        should_filter = not unrestricted or has_explicit_tenant
        if not should_filter:
            return None

        if unrestricted and has_explicit_tenant:
            tenant = await self._get_tenant_without_membership(
                tenant_id=resolved_tenant_id,
                tenant_uuid=tenant_uuid,
                request=getattr(getattr(info, "context", None), "request", None),
            )
            if not await self.is_admin_request(
                info, user=user
            ) and not await run_offthread(user_on_tenant, user.pk, tenant.id):
                raise GraphQLError("Tenant access denied.")
            security_log.note(tenant_id=tenant.id)
            return tenant.id

        try:
            tenant = await self.get_user_tenant(
                info,
                tenant_id=resolved_tenant_id,
                tenant_uuid=tenant_uuid,
                user=user,
            )
            return tenant.id
        except GraphQLError as exc:
            membership_error = "not a member of this tenant" in str(exc).lower()
            if membership_error and not self.get_role_slug(user) == "client":
                raise GraphQLError("Tenant access denied.") from exc
            raise

    async def get_detail_record(
        self,
        info: strawberry.Info,
        *,
        id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> Model | None:
        """One record for a detail page, across every brand the caller is in.

        The normal lookup is scoped to the caller's current tenant. A person
        on several brands (FAMUS Energy + FAMUS Social) opening a link to the
        other brand's event got "not found" even though they belong to it.
        When the scoped lookup fails, fetch the record unscoped and return it
        only if its tenant is one of the caller's ACTIVE memberships; the app
        then switches to that brand. Anyone else still gets "not found".
        """
        try:
            tenant_id: Any = await self.resolve_tenant_id(info)
            record = await self.get_record(id=id, uuid=uuid, tenant_id=tenant_id)
        except GraphQLError as scoped_error:
            user = await self.get_user(info)
            try:
                record = await self.get_record(id=id, uuid=uuid)
            except GraphQLError:
                raise scoped_error
            record_tenant_id = getattr(record, "tenant_id", None)
            if record_tenant_id is None:
                raise scoped_error
            security_log.note_brand(record_tenant_id)

            def _is_member() -> bool:
                return TenantedUser.objects.filter(
                    user=user, tenant_id=record_tenant_id, is_active=True
                ).exists()

            if not await run_offthread(_is_member):
                security_log.note_no()
                raise scoped_error
        scope = await self.caller_scope(info, getattr(record, "tenant_id", None))
        if scope is not None:
            pk = getattr(record, "pk", None)
            visible = self.get_model().objects.filter(scope, pk=pk)
            if not await run_offthread(visible.exists):
                security_log.note_brand_of(record)
                security_log.note_no()
                raise GraphQLError("Record not found.")
        return record

    async def caller_scope(self, info: strawberry.Info, tenant_id: int | None):
        """A Q narrowing the brand's records for this caller, or None."""
        return None


class EventQueriesService(BaseEventQueriesService):
    """Service for event queries."""

    async def caller_scope(self, info: strawberry.Info, tenant_id: int | None):
        return await caller_event_scope(info, tenant_id)

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Event

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service.

        Excludes events whose parent Request was soft-deleted (deleted_at set
        by the deleteRequest mutation). Without this, deleting a request hid it
        from the Master Tracker (request-based) but its EVENTS lingered in every
        event-based view — Upcoming, Calendar, Today — because those query Event
        directly. That's the "deleted from the tracker but still in Upcoming,
        and the associated request 404s" bug. Mirrors RequestQueriesService's
        own `deleted_at__isnull=True` base filter. Standalone events (no parent
        request) are kept.
        """
        return (
            self.get_model()
            .objects.filter(
                Q(request__isnull=True) | Q(request__deleted_at__isnull=True)
            )
            .select_related(
                "tenant",
                "timezone",
                "event_type",
                "status",
                "distributor",
                "request",
                "request__timezone",
                "request__request_type",
                "request__status",
                "request__retailer",
                "request__distributor",
                "request__billing_entity",
                "request__client",
                "request__rmm_asigned",
                "request__created_by",
                "request__approved_by",
                "request__location",
                "request__state",
                "custom_recap_template",
                "retailer",
                "location",
                "state",
                "rmm_asigned",
            )
        )


@strawberry.type
class EventPnlRow:
    """One event's cost picture — labor from clock pairs × booked rate
    (scheduled-duration fallback flags `estimated`), spend from expense
    receipts. `missingRates` counts BAs with no booked rate so a low
    number is visibly incomplete rather than silently wrong."""
    event_id: strawberry.ID
    uuid: str
    name: str
    date: str | None
    ba_count: int
    hours: float
    labor_cost: float
    spend: float
    total_cost: float
    estimated: bool
    missing_rates: int
    billable_revenue: float | None = None
    invoiced_revenue: float | None = None
    gross_margin: float | None = None
    gross_margin_pct: float | None = None
    is_billed: bool = False


@strawberry.type
class DuplicateEventEntry:
    """One event inside a duplicate cluster — enough context to pick
    the keeper (the row with the recaps/roster usually wins)."""
    id: strawberry.ID
    uuid: str
    name: str
    date: str | None
    address: str
    recaps_filed: int
    roster_count: int


@strawberry.type
class DuplicateEventCluster:
    key: str
    events: List[DuplicateEventEntry]


@strawberry.type
class EventAttendanceRow:
    """One BA's clock log for an event — arrive / clock-in / clock-out
    (ISO 8601 UTC) plus the coords captured at clock-in/out and the
    on-site hours between them. Any field is null when that punch is
    missing (e.g. clocked in but no clock-out yet).

    ``clock_in_attendance_uuid`` / ``clock_out_attendance_uuid`` power
    the admin edit-punch controls on the Attendance table.
    """
    ambassador_uuid: strawberry.ID
    ambassador_name: str
    arrived_at: str | None
    clock_in_at: str | None
    clock_out_at: str | None
    clock_in_coordinates: List[float] | None
    clock_out_coordinates: List[float] | None
    hours_on_site: float | None
    clock_in_attendance_uuid: strawberry.ID | None = None
    clock_out_attendance_uuid: strawberry.ID | None = None


@strawberry.type
class EventQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_pnl(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
    ) -> List[EventPnlRow]:
        """Per-event labor + spend roll-up for a date range. Admin-only;
        clients get [] (cost data is Ignite-internal)."""
        from datetime import date as _date

        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        user = info.context.request.user
        role_slug, is_staff, is_super, email = (
            await resolve_request_user_access(user)
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return []
        try:
            tid = resolve_id_to_int(str(tenant_id))
            start = _date.fromisoformat(str(start_date))
            end = _date.fromisoformat(str(end_date))
        except Exception:  # noqa: BLE001
            return []

        from events.pnl import event_pnl_rows

        rows = await run_offthread(event_pnl_rows, tid, start, end)
        return [
            EventPnlRow(
                event_id=strawberry.ID(str(r["event_id"])),
                uuid=r["uuid"],
                name=r["name"],
                date=r["date"],
                ba_count=r["ba_count"],
                hours=r["hours"],
                labor_cost=r["labor_cost"],
                spend=r["spend"],
                total_cost=r["total_cost"],
                estimated=r["estimated"],
                missing_rates=r["missing_rates"],
                billable_revenue=r.get("billable_revenue"),
                invoiced_revenue=r.get("invoiced_revenue"),
                gross_margin=r.get("gross_margin"),
                gross_margin_pct=r.get("gross_margin_pct"),
                is_billed=bool(r.get("is_billed", False)),
            )
            for r in rows
        ]

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def duplicate_event_clusters(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> List[DuplicateEventCluster]:
        """Same-name events on the same/adjacent dates for one tenant —
        the bulk-upload double-run signature. Admin-only; clients get []
        (this is an Ignite cleanup tool, not a client surface)."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        user = info.context.request.user
        role_slug, is_staff, is_super, email = (
            await resolve_request_user_access(user)
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return []
        try:
            tid = resolve_id_to_int(str(tenant_id))
        except Exception:  # noqa: BLE001
            return []

        from events.dedupe import find_duplicate_clusters

        clusters = await run_offthread(find_duplicate_clusters, tid)
        return [
            DuplicateEventCluster(
                key=c["key"],
                events=[
                    DuplicateEventEntry(
                        id=strawberry.ID(str(e["id"])),
                        uuid=e["uuid"],
                        name=e["name"],
                        date=e["date"],
                        address=e["address"],
                        recaps_filed=e["recaps_filed"],
                        roster_count=e["roster_count"],
                    )
                    for e in c["events"]
                ],
            )
            for c in clusters
        ]

    @staticmethod
    async def _apply_rmm_asigned_filter(
        queryset: QuerySet, rmm_asigned: strawberry.ID
    ) -> QuerySet:
        """Filter events by rmm assignment or notification-group reach for the given user."""
        user_id = _resolve_filter_id(rmm_asigned, "rmm asigned")
        user_group_ids = await run_offthread(
            list,
            models.NotificationGroupUser.objects.filter(user_id=user_id)
            .values_list("notification_group_id", flat=True)
            .distinct(),
        )

        queryset = queryset.filter(
            tenant__tenanted_users__user_id=user_id,
            tenant__tenanted_users__is_active=True,
            tenant__tenanted_users__user__is_active=True,
        )

        rmm_filter = Q(rmm_asigned_id=user_id) | Q(request__rmm_asigned_id=user_id)
        if not user_group_ids:
            return queryset.filter(rmm_filter).distinct()

        notification_group_filter = (
            Q(
                retailer__location__notification_group_location__notification_group_id__in=user_group_ids,
                retailer__location__notification_group_location__notification_group__state=False,
            )
            | Q(
                distributor__location__notification_group_location__notification_group_id__in=user_group_ids,
                distributor__location__notification_group_location__notification_group__state=False,
            )
            | Q(
                request__retailer__location__notification_group_location__notification_group_id__in=user_group_ids,
                request__retailer__location__notification_group_location__notification_group__state=False,
            )
            | Q(
                request__distributor__location__notification_group_location__notification_group_id__in=user_group_ids,
                request__distributor__location__notification_group_location__notification_group__state=False,
            )
            | Q(
                retailer__location__state__notification_group_location__notification_group_id__in=user_group_ids,
                retailer__location__state__notification_group_location__notification_group__state=True,
            )
            | Q(
                distributor__location__state__notification_group_location__notification_group_id__in=user_group_ids,
                distributor__location__state__notification_group_location__notification_group__state=True,
            )
            | Q(
                request__retailer__location__state__notification_group_location__notification_group_id__in=user_group_ids,
                request__retailer__location__state__notification_group_location__notification_group__state=True,
            )
            | Q(
                request__distributor__location__state__notification_group_location__notification_group_id__in=user_group_ids,
                request__distributor__location__state__notification_group_location__notification_group__state=True,
            )
        )

        return queryset.filter(rmm_filter | notification_group_filter).distinct()

    @staticmethod
    def _filter_events_for_local_today(queryset: QuerySet) -> QuerySet:
        """Filter events whose local date (based on event/request timezone) matches 'today'."""
        offset_value = Coalesce(
            F("timezone__offset"), F("request__timezone__offset"), Value(0)
        )
        offset_minutes = Case(
            When(timezone__offset__lt=-24, then=F("timezone__offset")),
            When(timezone__offset__gt=24, then=F("timezone__offset")),
            When(
                request__timezone__offset__lt=-24, then=F("request__timezone__offset")
            ),
            When(request__timezone__offset__gt=24, then=F("request__timezone__offset")),
            default=ExpressionWrapper(
                offset_value * Value(60), output_field=IntegerField()
            ),
            output_field=IntegerField(),
        )
        offset_interval = Func(
            offset_minutes,
            function="MAKE_INTERVAL",
            template="%(function)s(mins => %(expressions)s)",
            output_field=DurationField(),
        )

        event_dt = Coalesce(
            F("date"),
            F("request__date"),
            output_field=DateTimeField(),
        )
        now = timezone.now()
        return queryset.annotate(
            event_local_date=Cast(
                ExpressionWrapper(
                    event_dt + offset_interval,
                    output_field=DateTimeField(),
                ),
                output_field=DateField(),
            ),
            current_local_date=Cast(
                ExpressionWrapper(
                    Value(now) + offset_interval,
                    output_field=DateTimeField(),
                ),
                output_field=DateField(),
            ),
        ).filter(event_local_date=F("current_local_date"))

    @staticmethod
    def _apply_event_date_filters(
        queryset: QuerySet, filters: EventFiltersInput
    ) -> QuerySet:
        """Apply date filters to events, supporting exact date and date ranges."""
        if filters.date:
            return queryset.filter(exact_date_q("date", filters.date))
        if filters.start_date or filters.end_date:
            queryset = queryset.filter(
                date_range_q("date", start=filters.start_date, end=filters.end_date)
            )
        return queryset

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def events(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: EventFiltersInput | None = None,
    ) -> CountableConnection[types.Event]:
        """Get all events using Relay pagination."""
        service = EventQueriesService()
        filters_tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        filters_tenant_uuid: strawberry.ID | None = (
            filters.tenant_uuid if filters else None
        )
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=filters_tenant_id,
            tenant_uuid=filters_tenant_uuid,
        )

        queryset = service.get_ordered_queryset(tenant_id=resolved_tenant_id, q=q)
        scope = await caller_event_scope(info, resolved_tenant_id)
        if scope is not None:
            queryset = queryset.filter(scope)

        if filters:
            if filters.rmm_asigned:
                queryset = await EventQueries._apply_rmm_asigned_filter(
                    queryset, filters.rmm_asigned
                )
            if filters.event_type_id:
                event_type_id = _resolve_filter_id(filters.event_type_id, "event type")
                queryset = queryset.filter(event_type_id=event_type_id)
            if filters.event_status:
                queryset = queryset.filter(status__slug=filters.event_status.value)
            if filters.request_id:
                request_id = _resolve_filter_id(filters.request_id, "request")
                queryset = queryset.filter(request_id=request_id)
            if filters.custom_recap_template_id:
                custom_recap_template_id = _resolve_filter_id(
                    filters.custom_recap_template_id, "custom recap template"
                )
                queryset = queryset.filter(
                    custom_recap_template_id=custom_recap_template_id
                )
            if filters.retailer_id:
                retailer_id = _resolve_filter_id(filters.retailer_id, "retailer")
                queryset = queryset.filter(
                    Q(retailer_id=retailer_id) | Q(request__retailer_id=retailer_id)
                )
            if filters.distributor_id:
                distributor_id = _resolve_filter_id(
                    filters.distributor_id, "distributor"
                )
                queryset = queryset.filter(
                    Q(distributor_id=distributor_id)
                    | Q(request__distributor_id=distributor_id)
                )
            if filters.location_id:
                location_id = _resolve_filter_id(filters.location_id, "location")
                queryset = queryset.filter(
                    Q(location_id=location_id) | Q(request__location_id=location_id)
                )
            if filters.state_id:
                state_id = _resolve_filter_id(filters.state_id, "state")
                queryset = queryset.filter(
                    Q(state_id=state_id) | Q(request__state_id=state_id)
                )
            if filters.retailer_state_id:
                retailer_state_id = _resolve_filter_id(
                    filters.retailer_state_id, "retailer state"
                )
                queryset = queryset.filter(
                    Q(retailer__location__state_id=retailer_state_id)
                    | Q(request__retailer__location__state_id=retailer_state_id)
                )
            if filters.distributor_state_id:
                distributor_state_id = _resolve_filter_id(
                    filters.distributor_state_id, "distributor state"
                )
                queryset = queryset.filter(
                    Q(distributor__location__state_id=distributor_state_id)
                    | Q(request__distributor__location__state_id=distributor_state_id)
                )
            queryset = EventQueries._apply_event_date_filters(queryset, filters)
            if filters.edited is not None:
                queryset = queryset.filter(updated_by__isnull=not filters.edited)

            if filters.coordinates:
                from django.db.models import F
                from django.db.models.functions import ACos, Cos, Radians, Sin

                lat = filters.coordinates.coordinates[0]
                lon = filters.coordinates.coordinates[1]
                range_val = filters.coordinates.range
                unit = filters.coordinates.unit

                # Earth radius: 6371 km or 3959 miles
                earth_radius = 6371 if unit == DistanceUnit.KILOMETERS else 3959

                distance_expr = earth_radius * ACos(
                    Cos(Radians(lat))
                    * Cos(Radians(F("request__coordinates__0")))
                    * Cos(Radians(F("request__coordinates__1")) - Radians(lon))
                    + Sin(Radians(lat)) * Sin(Radians(F("request__coordinates__0")))
                )

                queryset = queryset.annotate(distance=distance_expr).filter(
                    distance__lte=range_val
                )
                queryset = queryset.order_by("distance", "start_time")
            else:
                queryset = queryset.order_by("-date")
        else:
            queryset = queryset.order_by("-date")

        page_max_limit = 500 if _is_bounded_event_date_window(filters) else 250
        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            max_limit=page_max_limit,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Event | None:
        """Get a single event by id or UUID, limited to the events the caller
        would see in the list. Only Ignite staff can view any tenant."""
        try:
            service = EventQueriesService()
            return await service.get_detail_record(
                info, id=id, uuid=str(uuid) if uuid else None
            )
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def today_events(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: EventFiltersInput | None = None,
    ) -> CountableConnection[types.Event]:
        """Get today's events for the current tenant."""
        service = EventQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_filtered_queryset(resolved_tenant_id, q)
        scope = await caller_event_scope(info, resolved_tenant_id)
        if scope is not None:
            queryset = queryset.filter(scope)

        if filters:
            if filters.rmm_asigned:
                queryset = await EventQueries._apply_rmm_asigned_filter(
                    queryset, filters.rmm_asigned
                )
            if filters.event_type_id:
                event_type_id = _resolve_filter_id(filters.event_type_id, "event type")
                queryset = queryset.filter(event_type_id=event_type_id)
            if filters.event_status:
                queryset = queryset.filter(status__slug=filters.event_status.value)
            if filters.request_id:
                request_id = _resolve_filter_id(filters.request_id, "request")
                queryset = queryset.filter(request_id=request_id)
            if filters.custom_recap_template_id:
                custom_recap_template_id = _resolve_filter_id(
                    filters.custom_recap_template_id, "custom recap template"
                )
                queryset = queryset.filter(
                    custom_recap_template_id=custom_recap_template_id
                )
            if filters.retailer_id:
                retailer_id = _resolve_filter_id(filters.retailer_id, "retailer")
                queryset = queryset.filter(
                    Q(retailer_id=retailer_id) | Q(request__retailer_id=retailer_id)
                )
            if filters.distributor_id:
                distributor_id = _resolve_filter_id(
                    filters.distributor_id, "distributor"
                )
                queryset = queryset.filter(
                    Q(distributor_id=distributor_id)
                    | Q(request__distributor_id=distributor_id)
                )
            if filters.location_id:
                location_id = _resolve_filter_id(filters.location_id, "location")
                queryset = queryset.filter(
                    Q(location_id=location_id) | Q(request__location_id=location_id)
                )
            if filters.state_id:
                state_id = _resolve_filter_id(filters.state_id, "state")
                queryset = queryset.filter(
                    Q(state_id=state_id) | Q(request__state_id=state_id)
                )
            if filters.retailer_state_id:
                retailer_state_id = _resolve_filter_id(
                    filters.retailer_state_id, "retailer state"
                )
                queryset = queryset.filter(
                    Q(retailer__location__state_id=retailer_state_id)
                    | Q(request__retailer__location__state_id=retailer_state_id)
                )
            if filters.distributor_state_id:
                distributor_state_id = _resolve_filter_id(
                    filters.distributor_state_id, "distributor state"
                )
                queryset = queryset.filter(
                    Q(distributor__location__state_id=distributor_state_id)
                    | Q(request__distributor__location__state_id=distributor_state_id)
                )
            queryset = EventQueries._apply_event_date_filters(queryset, filters)
            if filters.edited is not None:
                queryset = queryset.filter(updated_by__isnull=not filters.edited)

        queryset = EventQueries._filter_events_for_local_today(queryset).order_by(
            "start_time"
        )

        page_max_limit = 500 if _is_bounded_event_date_window(filters) else 250
        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            max_limit=page_max_limit,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def today_events_coordinates(
        self,
        info: strawberry.Info,
        coordinates: List[float],
        range: float,
        unit: DistanceUnit = DistanceUnit.KILOMETERS,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: EventFiltersInput | None = None,
    ) -> CountableConnection[types.Event]:
        """Get today's events within a radius of the coordinates.

        Args:
            coordinates: [latitude, longitude]
            range: Search radius
            unit: Distance unit (km or mi), defaults to kilometers
        """
        from django.db.models import F
        from django.db.models.functions import ACos, Cos, Radians, Sin

        service = EventQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_filtered_queryset(resolved_tenant_id, q)
        scope = await caller_event_scope(info, resolved_tenant_id)
        if scope is not None:
            queryset = queryset.filter(scope)

        if filters:
            if filters.rmm_asigned:
                queryset = await EventQueries._apply_rmm_asigned_filter(
                    queryset, filters.rmm_asigned
                )
            if filters.event_type_id:
                event_type_id = _resolve_filter_id(filters.event_type_id, "event type")
                queryset = queryset.filter(event_type_id=event_type_id)
            if filters.event_status:
                queryset = queryset.filter(status__slug=filters.event_status.value)
            if filters.request_id:
                request_id = _resolve_filter_id(filters.request_id, "request")
                queryset = queryset.filter(request_id=request_id)
            if filters.custom_recap_template_id:
                custom_recap_template_id = _resolve_filter_id(
                    filters.custom_recap_template_id, "custom recap template"
                )
                queryset = queryset.filter(
                    custom_recap_template_id=custom_recap_template_id
                )
            if filters.retailer_id:
                retailer_id = _resolve_filter_id(filters.retailer_id, "retailer")
                queryset = queryset.filter(
                    Q(retailer_id=retailer_id) | Q(request__retailer_id=retailer_id)
                )
            if filters.distributor_id:
                distributor_id = _resolve_filter_id(
                    filters.distributor_id, "distributor"
                )
                queryset = queryset.filter(
                    Q(distributor_id=distributor_id)
                    | Q(request__distributor_id=distributor_id)
                )
            if filters.location_id:
                location_id = _resolve_filter_id(filters.location_id, "location")
                queryset = queryset.filter(
                    Q(location_id=location_id) | Q(request__location_id=location_id)
                )
            if filters.state_id:
                state_id = _resolve_filter_id(filters.state_id, "state")
                queryset = queryset.filter(
                    Q(state_id=state_id) | Q(request__state_id=state_id)
                )
            if filters.retailer_state_id:
                retailer_state_id = _resolve_filter_id(
                    filters.retailer_state_id, "retailer state"
                )
                queryset = queryset.filter(
                    Q(retailer__location__state_id=retailer_state_id)
                    | Q(request__retailer__location__state_id=retailer_state_id)
                )
            if filters.distributor_state_id:
                distributor_state_id = _resolve_filter_id(
                    filters.distributor_state_id, "distributor state"
                )
                queryset = queryset.filter(
                    Q(distributor__location__state_id=distributor_state_id)
                    | Q(request__distributor__location__state_id=distributor_state_id)
                )
            queryset = EventQueries._apply_event_date_filters(queryset, filters)
            if filters.edited is not None:
                queryset = queryset.filter(updated_by__isnull=not filters.edited)

        queryset = EventQueries._filter_events_for_local_today(queryset)

        # Calculate distance
        lat = coordinates[0]
        lon = coordinates[1]

        # Earth radius: 6371 km or 3959 miles
        earth_radius = 6371 if unit == DistanceUnit.KILOMETERS else 3959

        distance_expr = earth_radius * ACos(
            Cos(Radians(lat))
            * Cos(Radians(F("request__coordinates__0")))
            * Cos(Radians(F("request__coordinates__1")) - Radians(lon))
            + Sin(Radians(lat)) * Sin(Radians(F("request__coordinates__0")))
        )

        queryset = queryset.annotate(distance=distance_expr).filter(distance__lte=range)
        queryset = queryset.order_by("distance", "start_time")

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_location_trail(
        self,
        info: strawberry.Info,
        event_uuid: strawberry.ID,
    ) -> List[Annotated["LocationPingType", strawberry.lazy("ambassadors.types")]]:
        """All GPS pings for an event, oldest first.

        Powers the "shift replay" panel on /request/view and the
        Event detail page — admins can scrub through the BA's path
        during the activation to audit on-site presence + dispute
        resolution. Returns up to 1000 points; further capping is
        future work (resample at ~50m for very long shifts).
        """
        from ambassadors.models import LocationPing as LocationPingModel
        from ambassadors.types import LocationPingType
        from events.models import Event as EventModel

        # An ambassador's route is for Ignite staff. A brand user, even of
        # the brand that booked the event, gets nothing.
        from events.staffing_board import _accessible_tenants

        is_admin, _allowed = await _accessible_tenants(info.context.request.user)
        if not is_admin:
            return []

        service = EventQueriesService()
        tenant_id = await service.resolve_tenant_id(info)

        def _fetch() -> List:
            event = (
                EventModel.objects.filter(uuid=str(event_uuid))
                .only("id", "tenant_id")
                .first()
            )
            if not event:
                return []
            # Tenant scoping — never leak another tenant's BA path.
            if tenant_id and event.tenant_id != tenant_id:
                # Spark-admin gets cross-tenant access via the
                # standard mixin; if resolve_tenant_id returned a
                # value it means the request is tenant-bound.
                return []
            qs = (
                LocationPingModel.objects.filter(event_id=event.id)
                .select_related("ambassador", "ambassador__user", "event")
                .order_by("recorded_at")[:1000]
            )
            out: List = []
            for p in qs:
                name = (
                    f"{(p.ambassador.user.first_name or '').strip()} "
                    f"{(p.ambassador.user.last_name or '').strip()}"
                ).strip() or (p.ambassador.user.email or "(BA)")
                out.append(
                    LocationPingType(
                        uuid=strawberry.ID(str(p.uuid)),
                        lat=p.lat,
                        lng=p.lng,
                        accuracy_meters=p.accuracy_meters,
                        recorded_at=p.recorded_at.isoformat(),
                        source=p.source,
                        ambassador_uuid=strawberry.ID(str(p.ambassador.uuid)),
                        ambassador_name=name,
                        event_uuid=strawberry.ID(str(p.event.uuid)),
                        event_name=p.event.name or "(event)",
                    )
                )
            return out

        return await run_offthread(_fetch)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_attendance(
        self,
        info: strawberry.Info,
        event_uuid: strawberry.ID,
    ) -> List[EventAttendanceRow]:
        """Per-BA clock log for an event — arrive / clock-in / clock-out
        times (+ coords) collapsed to one row per ambassador. Powers the
        admin Attendance table beside the GPS replay on /request/view.
        Tenant-scoped like event_location_trail."""
        from ambassadors.models import Attendance as AttendanceModel
        from events.models import Event as EventModel

        # Full names, punch times and punch coordinates: Ignite staff only.
        from events.staffing_board import _accessible_tenants

        is_admin, _allowed = await _accessible_tenants(info.context.request.user)
        if not is_admin:
            return []

        service = EventQueriesService()
        tenant_id = await service.resolve_tenant_id(info)

        def _coords(att):
            c = getattr(att, "coordinates", None) or []
            if len(c) >= 2:
                return [float(c[0]), float(c[1])]
            return None

        def _fetch() -> List[EventAttendanceRow]:
            event = (
                EventModel.objects.filter(uuid=str(event_uuid))
                .only("id", "tenant_id")
                .first()
            )
            if not event:
                return []
            if tenant_id and event.tenant_id != tenant_id:
                return []

            rows = list(
                AttendanceModel.objects.filter(event_id=event.id)
                .select_related("ambassador", "ambassador__user", "source")
                .order_by("clock_time")
            )
            by_ba: dict = {}
            for att in rows:
                amb = att.ambassador
                key = amb.id if amb else 0
                slot = by_ba.setdefault(
                    key,
                    {"amb": amb, "arrived": None, "clock_in": None,
                     "clock_out": None},
                )
                kind = (getattr(att.source, "name", "") or "").lower()
                if kind == "arrived" and slot["arrived"] is None:
                    slot["arrived"] = att
                elif kind == "clock_in" and slot["clock_in"] is None:
                    slot["clock_in"] = att
                elif kind == "clock_out":
                    slot["clock_out"] = att  # keep latest

            out: List[EventAttendanceRow] = []
            for slot in by_ba.values():
                amb = slot["amb"]
                user = getattr(amb, "user", None) if amb else None
                name = (
                    f"{(getattr(user, 'first_name', '') or '').strip()} "
                    f"{(getattr(user, 'last_name', '') or '').strip()}"
                ).strip() or (getattr(user, "email", "") or "(BA)")
                ci, co = slot["clock_in"], slot["clock_out"]
                hours = None
                if ci and co and co.clock_time > ci.clock_time:
                    hours = round(
                        (co.clock_time - ci.clock_time).total_seconds()
                        / 3600.0,
                        2,
                    )
                out.append(
                    EventAttendanceRow(
                        ambassador_uuid=strawberry.ID(
                            str(amb.uuid) if amb else "0"
                        ),
                        ambassador_name=name,
                        arrived_at=(
                            slot["arrived"].clock_time.isoformat()
                            if slot["arrived"] else None
                        ),
                        clock_in_at=ci.clock_time.isoformat() if ci else None,
                        clock_out_at=co.clock_time.isoformat() if co else None,
                        clock_in_coordinates=_coords(ci) if ci else None,
                        clock_out_coordinates=_coords(co) if co else None,
                        hours_on_site=hours,
                        clock_in_attendance_uuid=(
                            strawberry.ID(str(ci.uuid)) if ci else None
                        ),
                        clock_out_attendance_uuid=(
                            strawberry.ID(str(co.uuid)) if co else None
                        ),
                    )
                )
            out.sort(key=lambda r: r.ambassador_name.lower())
            return out

        return await run_offthread(_fetch)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recent_location_pings(
        self,
        info: strawberry.Info,
        within_minutes: int = 30,
        tenant_id: strawberry.ID | None = None,
    ) -> List[Annotated["LocationPingType", strawberry.lazy("ambassadors.types")]]:
        """Latest GPS ping per Ambassador within the last N minutes.

        Powers the "Today, on the ground" admin map. Returns one row
        per Ambassador (the freshest ping), filtered to today's events
        in the requested tenant. Older pings get superseded by newer
        ones so the map shows the BA's current location, not a trail.

        within_minutes defaults to 30 (recent enough to be "live" given
        the mobile pinger fires every ~2 min). Bumping to 60+ lets ops
        see slightly-stale pings during connectivity dropouts.

        Admins only (live BA GPS is not client data). An ambassador gets
        only their own latest ping; brand/client users get an empty list
        rather than an error because the shared Today page still issues
        this query for them (it just doesn't render the map).
        """
        from ambassadors.models import LocationPing as LocationPingModel
        from ambassadors.types import LocationPingType
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        caller = info.context.request.user
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            caller
        )
        is_admin = _is_admin_access(role_slug, is_staff, is_super, email)
        only_user = None
        if not is_admin:
            if role_slug != "ambassador":
                return []
            only_user = caller

        if only_user is not None:
            # Own pings only; a BA isn't a tenant member, so no tenant scope.
            resolved_tenant_id = None
        else:
            service = EventQueriesService()
            resolved_tenant_id = await service.resolve_tenant_id(
                info, tenant_id=tenant_id
            )

        cutoff = timezone.now() - timedelta(minutes=within_minutes)

        def _fetch() -> List:
            qs = LocationPingModel.objects.filter(
                recorded_at__gte=cutoff,
            )
            # Admin without an explicit tenant used to filter
            # ``event__tenant_id=None``, which matches nothing — empty map.
            if resolved_tenant_id is not None:
                qs = qs.filter(event__tenant_id=resolved_tenant_id)
            if only_user is not None:
                qs = qs.filter(ambassador__user=only_user)
            qs = (
                qs.select_related(
                    "ambassador",
                    "ambassador__user",
                    "event",
                )
                .order_by("ambassador_id", "-recorded_at")
                .distinct("ambassador_id")
            )
            out: List = []
            for p in qs:
                name = (
                    f"{(p.ambassador.user.first_name or '').strip()} "
                    f"{(p.ambassador.user.last_name or '').strip()}"
                ).strip() or (p.ambassador.user.email or "(BA)")
                out.append(
                    LocationPingType(
                        uuid=strawberry.ID(str(p.uuid)),
                        lat=p.lat,
                        lng=p.lng,
                        accuracy_meters=p.accuracy_meters,
                        recorded_at=p.recorded_at.isoformat(),
                        source=p.source,
                        ambassador_uuid=strawberry.ID(str(p.ambassador.uuid)),
                        ambassador_name=name,
                        event_uuid=strawberry.ID(str(p.event.uuid)),
                        event_name=p.event.name or "(event)",
                    )
                )
            return out

        return await run_offthread(_fetch)


class EventTypeQueriesService(BaseEventQueriesService):
    """Service for event type queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.EventType


@strawberry.type
class EventTypeQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_types(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: EventTypeFiltersInput | None = None,
    ) -> CountableConnection[types.EventType]:
        """Get all event types."""
        service = EventTypeQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_type(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.EventType | None:
        """Get a single event type."""
        try:
            service = EventTypeQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            event_type = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            return event_type
        except GraphQLError:
            return None


class EventStatusQueriesService(BaseEventQueriesService):
    """Service for event status queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.EventStatus


@strawberry.type
class EventStatusQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_statuses(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        filters: EventStatusFiltersInput | None = None,
    ) -> CountableConnection[types.EventStatus]:
        """Get all event statuses."""
        service = EventStatusQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=50,
            max_limit=100,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def event_status(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.EventStatus | None:
        """Get a single event status."""
        try:
            service = EventStatusQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            event_status = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            return event_status
        except GraphQLError:
            return None


_FILED_COLUMNS = ("id", "event_id", "ambassador_id", "approved", "archived_at")


class RequestQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for request queries."""

    # When True, get_queryset() returns the lightweight LIST queryset used by
    # the `requests` connection (Master Tracker): cheap index-backed COUNT /
    # uuid subquery annotations in place of the full event_set__recaps /
    # event_set__custom_recap prefetches. The DETAIL path (`request` /
    # get_record) leaves this False so the /request/view Field Reports panel
    # keeps the full recap prefetch it renders from. Set per-call on the
    # service instance — a fresh RequestQueriesService() is built per resolver.
    list_mode: bool = False

    async def caller_scope(self, info: strawberry.Info, tenant_id: int | None):
        from events.distributor_scope import user_distributor_ids

        user = getattr(getattr(info.context, "request", None), "user", None)
        ids = await run_offthread(user_distributor_ids, user, tenant_id)
        if not ids:
            return None
        return Q(distributor_id__in=ids) | Q(event__distributor_id__in=ids)

    # Cheap FK joins both the list + detail paths want (market / venue /
    # address columns). select_related, so one query, no N+1.
    _SELECT_RELATED = (
        "tenant",
        "timezone",
        "status",
        "request_type",
        "activation_plan",
        "billing_entity__state",
        "distributor__location__state",
        "retailer__location__state",
        "location__state",
        "state",
        "rmm_asigned",
        "created_by",
        "updated_by",
    )

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Request

    def _base_queryset(self) -> QuerySet:
        """Soft-delete-aware base shared by both paths.

        Excludes soft-deleted requests (deleted_at IS NOT NULL) so the
        deleteRequest mutation effectively hides the row from every list,
        detail, single-fetch, and export path that flows through here. The
        row stays in the DB so its activity log + linked events / recaps
        survive intact.
        """
        return (
            self.get_model()
            .objects.filter(deleted_at__isnull=True)
            .select_related(*self._SELECT_RELATED)
        )

    def get_queryset(self) -> QuerySet:
        """Route to the list (lightweight) or detail (full) queryset.

        Both paths share `_base_queryset`; they differ only in how the
        per-event recap rollups are materialized — prefetched rows (detail,
        needs the full recaps) vs. subquery annotations (list, needs only
        counts + which event holds a recap).
        """
        return self._list_queryset() if self.list_mode else self._detail_queryset()

    def _detail_queryset(self) -> QuerySet:
        """Full queryset for /request/view — every prefetch the detail page
        needs, including the per-event recaps + custom recaps the Field
        Reports panel renders. Unchanged from the original behavior."""
        from django.db.models import Prefetch

        return self._base_queryset().prefetch_related(
            "requests_stores_manager",
            "request_product__product",
            Prefetch(
                "co_brands",
                queryset=models.RequestCoBrand.objects.select_related("tenant")
                .prefetch_related(
                    Prefetch(
                        "products",
                        queryset=models.Product.objects.select_related("product_type"),
                    )
                )
                .order_by("tenant__name", "id"),
            ),
            "event_set",
            "event_set__tenant",
            "event_set__timezone",
            # Detail Field Reports panel traverses Request → events → recaps
            # and renders the FULL recap, so it keeps the prefetch (the list
            # path replaces these two with count annotations — see below).
            "event_set__recaps",
            "event_set__custom_recap",
            "event_set__ambassadors_events",
            "event_set__open_shifts",
            "event_set__open_shifts__released_by",
            "event_set__open_shifts__claimed_by",
        )

    def _list_queryset(self) -> QuerySet:
        """Lightweight Master Tracker queryset.

        The list only needs recap COUNTS + which event holds a recap — never the
        recap rows themselves. Two earlier attempts both went too far one way:
        the original loaded the FULL recap rows (huge for a big tenant), and
        #831 swapped them for THREE per-row correlated subqueries — which, over
        ~1,000 rows, turned the Liquid Death list query into a ~35s nested-loop
        nightmare (measured in the Network tab).

        The right shape is a BATCHED prefetch limited to id/event_id: one indexed
        `... WHERE event_id IN (…)` per relation (recaps + custom_recap), not
        1,000 correlated subqueries and not the full recap bodies. The scalar
        resolvers count straight off these prefetch caches in memory (see the
        cache-only path in events/types.py — no per-row query, no thread hop).

        event_set / ambassadors_events / open_shifts stay prefetched for the
        row's primary `event`, the BA-assigned chip, and the open-shift chip.
        """
        from django.db.models import Prefetch
        from ambassadors.models import OpenShift
        from recaps.filed import custom_filed_q, legacy_filed_q
        from recaps.models import Recap, CustomRecap, RecapDismissal

        return self._base_queryset().prefetch_related(
            "request_product__product",
            Prefetch(
                "co_brands",
                queryset=models.RequestCoBrand.objects.select_related("tenant")
                .prefetch_related(
                    Prefetch(
                        "products",
                        queryset=models.Product.objects.select_related("product_type"),
                    )
                )
                .order_by("tenant__name", "id"),
            ),
            Prefetch(
                "event_set",
                queryset=models.Event.objects.select_related("timezone"),
            ),
            # Count-only filed rows: id + event_id is all recapsFiledCount /
            # recapEventUuid need; the rest says whose recap is approved, for
            # the booked count a brand is shown. Empty clock-out stubs are
            # excluded here so the in-memory count matches "filed = submitted
            # content".
            Prefetch(
                "event_set__recaps",
                queryset=Recap.objects.filter(legacy_filed_q()).only(*_FILED_COLUMNS),
            ),
            Prefetch(
                "event_set__custom_recap",
                queryset=CustomRecap.objects.filter(custom_filed_q()).only(*_FILED_COLUMNS),
            ),
            "event_set__ambassadors_events",
            # Dismissals in force (id + keys only) for recapDismissed: one
            # batched `WHERE event_id IN (…)`, almost always empty.
            Prefetch(
                "event_set__recap_dismissals",
                queryset=RecapDismissal.objects.filter(
                    restored_at__isnull=True
                ).only("id", "event_id", "ambassador_id"),
            ),
            Prefetch(
                "event_set__open_shifts",
                queryset=OpenShift.objects.select_related(
                    "released_by", "claimed_by"
                ),
            ),
        )


class RequestStoreManagerQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for request store manager queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.RequestStoreManager


async def _scoped_requests(
    info: strawberry.Info,
    tenant_id: strawberry.ID | None,
):
    """(Request queryset, tenant id, distributor ids) for skinny payloads:
    tenant-scoped, soft-delete-aware, and only their own distributor's requests
    for a distributor login.

    Module-level because Strawberry passes root=None as `self` on query
    resolvers — a `self._scoped_requests(...)` helper would crash.
    """
    service = RequestQueriesService()
    resolved_tenant_id = await service.resolve_tenant_id(
        info,
        tenant_id=tenant_id,
    )
    distributor_ids = await caller_distributor_ids(info, resolved_tenant_id)
    return (
        admin_payloads.scoped_requests(resolved_tenant_id, distributor_ids),
        resolved_tenant_id,
        distributor_ids,
    )


def _apply_request_list_filters(
    queryset: QuerySet,
    filters: RequestFiltersInput | None,
    *,
    skip_status: bool = False,
    skip_state_code: bool = False,
) -> QuerySet:
    """Apply Master Tracker / requests connection filters (sync portion).

    Status chip filters (`status_id` / `status_slug` / `status_slugs`) and
    `state_code` can be skipped so status-count + market-dropdown queries
    stay accurate while rows themselves remain status/market filtered.
    """
    if not filters:
        return queryset

    if not skip_status:
        if filters.status_id:
            status_id = _resolve_filter_id(filters.status_id, "status")
            queryset = queryset.filter(status_id=status_id)
        elif filters.status_slugs:
            slugs = [
                (s or "").strip().lower()
                for s in filters.status_slugs
                if (s or "").strip()
            ]
            if slugs:
                queryset = queryset.filter(status__slug__in=slugs)
        elif filters.status_slug:
            slug = (filters.status_slug or "").strip().lower()
            if slug:
                queryset = queryset.filter(status__slug=slug)

    if filters.scheduling_status:
        scheduling = (filters.scheduling_status or "").strip()
        if scheduling:
            queryset = queryset.filter(scheduling_status=scheduling)

    if not skip_state_code and filters.state_code:
        from django.db.models import Q as _Q

        code = (filters.state_code or "").strip().upper()
        if code:
            # The request's own state FK (kept in line with its address on
            # save) wins; the shared banner retailer's location never counts.
            no_state = _Q(state__isnull=True)
            queryset = queryset.filter(
                _Q(state__code__iexact=code)
                | (no_state & _Q(location__state__code__iexact=code))
                | (
                    no_state
                    & _Q(location__isnull=True)
                    & (
                        _Q(address__icontains=f", {code}")
                        | _Q(address__icontains=f" {code} ")
                    )
                )
            )

    from utils.graphql.territory import request_chains_q, request_states_q

    if not skip_state_code and getattr(filters, "states", None):
        st_q = request_states_q(filters.states)
        if st_q is not None:
            queryset = queryset.filter(st_q)

    if getattr(filters, "chains", None):
        ch_q = request_chains_q(filters.chains)
        if ch_q is not None:
            queryset = queryset.filter(ch_q)

    if filters.client_id:
        client_id = _resolve_filter_id(filters.client_id, "client")
        queryset = queryset.filter(client_id=client_id)
    if filters.billing_entity_id:
        billing_entity_id = _resolve_filter_id(
            filters.billing_entity_id, "billing entity"
        )
        queryset = queryset.filter(billing_entity_id=billing_entity_id)
    if filters.retailer_id:
        retailer_id = _resolve_filter_id(filters.retailer_id, "retailer")
        queryset = queryset.filter(retailer_id=retailer_id)
    if filters.distributor_id:
        distributor_id = _resolve_filter_id(
            filters.distributor_id, "distributor"
        )
        queryset = queryset.filter(distributor_id=distributor_id)
    if filters.location_id:
        location_id = _resolve_filter_id(filters.location_id, "location")
        queryset = queryset.filter(location_id=location_id)
    if filters.state_id:
        state_id = _resolve_filter_id(filters.state_id, "state")
        queryset = queryset.filter(state_id=state_id)
    if filters.request_type_id:
        request_type_id = _resolve_filter_id(
            filters.request_type_id, "request type"
        )
        queryset = queryset.filter(request_type_id=request_type_id)
    if filters.retailer_state_id:
        retailer_state_id = _resolve_filter_id(
            filters.retailer_state_id, "retailer state"
        )
        queryset = queryset.filter(
            retailer__location__state_id=retailer_state_id
        )
    if filters.distributor_state_id:
        distributor_state_id = _resolve_filter_id(
            filters.distributor_state_id, "distributor state"
        )
        queryset = queryset.filter(
            distributor__location__state_id=distributor_state_id
        )
    if filters.store_number:
        queryset = queryset.filter(store_number__icontains=filters.store_number)
    if filters.name:
        from django.db.models import Q as _Q

        queryset = queryset.filter(
            _Q(name__icontains=filters.name)
            | _Q(retailer__name__icontains=filters.name)
        )
    if filters.date:
        queryset = queryset.filter(exact_date_q("date", filters.date))
    elif filters.start_date or filters.end_date:
        queryset = queryset.filter(
            date_range_q("date", start=filters.start_date, end=filters.end_date)
        )
    if filters.created_within_hours is not None:
        if filters.created_within_hours <= 0:
            raise GraphQLError(
                "created_within_hours must be greater than 0."
            )
        created_after = timezone.now() - datetime.timedelta(
            hours=filters.created_within_hours
        )
        queryset = queryset.filter(created_at__gte=created_after)
    if filters.edited is not None:
        queryset = queryset.filter(updated_by__isnull=not filters.edited)
    if filters.reviewed is not None:
        queryset = queryset.filter(reviewed=filters.reviewed)
    if filters.activation_plan_id:
        plan_id = _resolve_filter_id(
            filters.activation_plan_id, "activation plan"
        )
        queryset = queryset.filter(activation_plan_id=plan_id)
    if filters.has_activation_plan is True:
        queryset = queryset.filter(activation_plan_id__isnull=False)
    elif filters.has_activation_plan is False:
        queryset = queryset.filter(activation_plan_id__isnull=True)
    if filters.unstaffed is not None:
        from ambassadors.models import AmbassadorEvent

        staffed = Exists(
            AmbassadorEvent.objects.filter(event__request_id=OuterRef("pk"))
        )
        if filters.unstaffed:
            # "Needs a BA": there is an event to staff and nobody on it.
            has_event = Exists(
                models.Event.objects.filter(request_id=OuterRef("pk"))
            )
            queryset = queryset.filter(has_event).filter(~staffed)
        else:
            queryset = queryset.filter(staffed)

    return queryset


async def _apply_rmm_assigned_filter(
    queryset: QuerySet,
    filters: RequestFiltersInput | None,
) -> QuerySet:
    """RMM-asigned filter needs an async group-membership lookup."""
    if not filters or not filters.rmm_asigned:
        return queryset

    user_id = _resolve_filter_id(filters.rmm_asigned, "rmm asigned")
    user_group_ids = await run_offthread(
        list,
        models.NotificationGroupUser.objects.filter(user_id=user_id)
        .values_list("notification_group_id", flat=True)
        .distinct(),
    )
    if not user_group_ids:
        return queryset.filter(
            tenant__tenanted_users__user_id=user_id,
            tenant__tenanted_users__is_active=True,
            tenant__tenanted_users__user__is_active=True,
            rmm_asigned_id=user_id,
        )
    return queryset.filter(
        tenant__tenanted_users__user_id=user_id,
        tenant__tenanted_users__is_active=True,
        tenant__tenanted_users__user__is_active=True,
    ).filter(
        Q(rmm_asigned_id=user_id)
        | Q(
            retailer__location__notification_group_location__notification_group_id__in=user_group_ids,
            retailer__location__notification_group_location__notification_group__state=False,
        )
        | Q(
            distributor__location__notification_group_location__notification_group_id__in=user_group_ids,
            distributor__location__notification_group_location__notification_group__state=False,
        )
        | Q(
            retailer__location__state__notification_group_location__notification_group_id__in=user_group_ids,
            retailer__location__state__notification_group_location__notification_group__state=True,
        )
        | Q(
            distributor__location__state__notification_group_location__notification_group_id__in=user_group_ids,
            distributor__location__state__notification_group_location__notification_group__state=True,
        )
    )


@strawberry.type
class RequestQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def requests(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RequestFiltersInput | None = None,
    ) -> CountableConnection[types.Request]:
        """Get all requests."""
        service = RequestQueriesService()
        # Master Tracker connection → lightweight queryset: recap rollups come
        # from subquery annotations, not the heavy per-event recaps prefetch.
        service.list_mode = True
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_filtered_queryset(tenant_id=resolved_tenant_id, q=q)
        from events.distributor_scope import user_distributor_ids

        req_user = getattr(getattr(info.context, "request", None), "user", None)
        is_admin = await service.is_admin_request(info, user=req_user)
        dist_scope = (
            None
            if is_admin
            else await run_offthread(
                user_distributor_ids,
                req_user,
                resolved_tenant_id,
                is_admin=False,
            )
        )
        if dist_scope:
            queryset = queryset.filter(distributor_id__in=dist_scope)
        queryset = await _apply_rmm_assigned_filter(queryset, filters)
        queryset = _apply_request_list_filters(queryset, filters)

        # Event-date sort direction for the tracker's clickable Date
        # column. Default stays "-date" (furthest-future first) so the
        # landing view is unchanged; "asc" flips to soonest-first.
        date_sort = (
            (getattr(filters, "date_sort", None) or "desc").lower()
            if filters
            else "desc"
        )
        order_field = "date" if date_sort == "asc" else "-date"
        queryset = queryset.order_by(order_field)
        # .distinct() is only needed when the rmm_asigned filter is active — it
        # adds to-many notification_group joins that can duplicate rows. Every
        # other filter is an equality / to-one join (no row multiplication), so
        # for the default full-tenant load we skip DISTINCT, whose sort over
        # ~1,000 wide rows (10 select_related joins) was itself a measurable
        # slice of the Liquid Death load time.
        if filters and filters.rmm_asigned:
            queryset = queryset.distinct()

        # Master Tracker pages via cursor (`first` + `after`). Page size is
        # typically 100 on the front; lift the shared-service default (100)
        # so a single page can still pull a large window when needed, while
        # infinite-scroll walks past 1,000+ rows without silent truncation.
        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
            default_limit=100,
            max_limit=2000,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tracker_status_counts(
        self,
        info: strawberry.Info,
        filters: RequestFiltersInput | None = None,
        q: str | None = None,
    ) -> types.TrackerStatusCounts:
        """Status chip + market totals for Master Tracker (no row download).

        Ignores status chip filters so every bucket stays accurate while the
        rows connection itself remains status-filtered. Market codes ignore
        `stateCode` so the Market dropdown stays complete.
        """
        service = RequestQueriesService()
        service.list_mode = True
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )
        queryset = service.get_filtered_queryset(tenant_id=resolved_tenant_id, q=q)
        from events.distributor_scope import user_distributor_ids

        req_user = getattr(getattr(info.context, "request", None), "user", None)
        is_admin = await service.is_admin_request(info, user=req_user)
        dist_scope = (
            None
            if is_admin
            else await run_offthread(
                user_distributor_ids,
                req_user,
                resolved_tenant_id,
                is_admin=False,
            )
        )
        if dist_scope:
            queryset = queryset.filter(distributor_id__in=dist_scope)
        queryset = await _apply_rmm_assigned_filter(queryset, filters)
        if filters and filters.rmm_asigned:
            queryset = queryset.distinct()

        counts_qs = _apply_request_list_filters(
            queryset, filters, skip_status=True
        )
        market_qs = _apply_request_list_filters(
            queryset, filters, skip_status=True, skip_state_code=True
        )

        filter_key = (
            tuple(
                sorted(
                    (k, repr(v))
                    for k, v in vars(filters).items()
                    if k not in ("status", "status_slug", "status_slugs")
                )
            )
            if filters is not None
            else ()
        )

        def _go():
            from utils.sidebar_counts_cache import cached_sidebar_value

            def _compute():
                data = admin_payloads.compute_tracker_status_counts(
                    counts_qs, market_qs=market_qs
                )
                return types.TrackerStatusCounts(
                    total=data.total,
                    buckets=[
                        types.TrackerStatusBucket(slug=b.slug, count=b.count)
                        for b in data.buckets
                    ],
                    market_codes=data.market_codes,
                )

            return cached_sidebar_value(
                (
                    "tracker_status_counts",
                    resolved_tenant_id,
                    (q or "").strip(),
                    filter_key,
                    tuple(dist_scope or ()),
                ),
                _compute,
            )

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def sidebar_request_counts(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> types.SidebarRequestCounts:
        """Tracker / approvals / recaps-due badges without downloading requests."""
        # Resolved once and used for both the Request-based badges and the
        # event-based "Recaps due" count, so they share one tenant scope.
        qs, resolved_tenant_id, distributor_ids = await _scoped_requests(
            info, tenant_id
        )

        def _go():
            from events.missing_recaps_gate import (
                missing_recaps_disabled_for_tenant_id,
            )
            from utils.sidebar_counts_cache import cached_sidebar_value

            def _compute():
                recaps_disabled = False
                if resolved_tenant_id is not None:
                    recaps_disabled = missing_recaps_disabled_for_tenant_id(
                        resolved_tenant_id
                    )
                else:
                    tenant_ids = list(
                        qs.order_by()
                        .values_list("tenant_id", flat=True)
                        .distinct()[:2]
                    )
                    if len(tenant_ids) == 1:
                        recaps_disabled = missing_recaps_disabled_for_tenant_id(
                            tenant_ids[0]
                        )
                data = admin_payloads.compute_sidebar_request_counts(
                    qs,
                    tenant_id=resolved_tenant_id,
                    skip_missing_recaps=recaps_disabled,
                    distributor_ids=distributor_ids,
                )
                recaps_due = 0 if recaps_disabled else data.recaps_due
                return types.SidebarRequestCounts(
                    tracker=data.tracker,
                    approvals=data.approvals,
                    approvals_sla_breach=data.approvals_sla_breach,
                    upcoming=data.upcoming,
                    done_30d=data.done_30d,
                    recaps_due=recaps_due,
                )

            return cached_sidebar_value(
                (
                    "sidebar_request_counts",
                    resolved_tenant_id,
                    tuple(distributor_ids or ()),
                ),
                _compute,
            )

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_list_kinds(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> types.RecapListKinds:
        """Whether the scoped tenant has any legacy and/or custom recaps.

        Cheap EXISTS checks so the admin Recaps list can skip empty tabs
        without downloading rows. Legacy scopes through ``event__tenant``;
        CustomRecap uses its direct ``tenant_id`` FK. A distributor login
        counts only the recaps on its own events.
        """
        service = RequestQueriesService()
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
        )
        distributor_ids = await caller_distributor_ids(info, resolved_tenant_id)

        def _go():
            from recaps import models as recap_models

            legacy_qs = recap_models.Recap.objects.all()
            custom_qs = recap_models.CustomRecap.objects.all()
            if resolved_tenant_id is not None:
                legacy_qs = legacy_qs.filter(event__tenant_id=resolved_tenant_id)
                custom_qs = custom_qs.filter(tenant_id=resolved_tenant_id)
            if distributor_ids:
                own = recap_distributor_q(distributor_ids)
                legacy_qs = legacy_qs.filter(own)
                custom_qs = custom_qs.filter(own)
            return types.RecapListKinds(
                has_legacy=legacy_qs.exists(),
                has_custom=custom_qs.exists(),
            )

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def sidebar_alert_candidates(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> List[types.SidebarAlertCandidate]:
        """Last-48h pending/approved/declined rows for the unread-alerts chip."""
        qs, resolved_tenant_id, distributor_ids = await _scoped_requests(
            info, tenant_id
        )

        def _go():
            from utils.sidebar_counts_cache import cached_sidebar_value

            return cached_sidebar_value(
                (
                    "sidebar_alert_candidates",
                    resolved_tenant_id,
                    tuple(distributor_ids or ()),
                ),
                lambda: [
                    types.SidebarAlertCandidate(
                        id=row.id,
                        created_at=row.created_at,
                        updated_at=row.updated_at,
                        status_slug=row.status_slug,
                    )
                    for row in admin_payloads.list_alert_candidates(qs)
                ],
            )

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def account_map_pins(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        first: int | None = None,
        offset: int | None = None,
    ) -> List[types.AccountMapPin]:
        """Account Map pins: lat/lng, retailer, status, name/address.

        Each page is capped at 2,000. Pass ``offset`` to load the next page.
        ``accountMapPinTotal`` is the full count so the map can say
        "Showing 2,000 of N" instead of looking finished.
        """
        # A None tenant id = staff, all brands.
        qs, resolved_tenant_id, distributor_ids = await _scoped_requests(
            info, tenant_id
        )
        limit = admin_payloads.ACCOUNT_MAP_CAP
        if first is not None:
            if first <= 0:
                raise GraphQLError("first must be greater than 0.")
            limit = min(first, admin_payloads.ACCOUNT_MAP_CAP)
        start = 0 if offset is None else offset
        if start < 0:
            raise GraphQLError("offset must be 0 or greater.")

        def _go():
            return [
                types.AccountMapPin(
                    id=pin.id,
                    name=pin.name,
                    address=pin.address,
                    lat=pin.lat,
                    lng=pin.lng,
                    status_slug=pin.status_slug,
                    date=pin.date,
                    retailer_name=pin.retailer_name,
                    location_name=pin.location_name,
                    state_code=pin.state_code,
                    coverage_class=pin.coverage_class,
                    visit_count=pin.visit_count,
                    planned=pin.planned,
                    store_key=pin.store_key,
                    location_source=pin.location_source,
                    last_visit_date=pin.last_visit_date,
                    channel=pin.channel,
                )
                for pin in admin_payloads.list_account_map_pins(
                    qs,
                    limit=limit,
                    offset=start,
                    tenant_id=resolved_tenant_id,
                    distributor_ids=distributor_ids,
                )
            ]

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def account_map_pin_total(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
    ) -> int:
        """Plottable-candidate pin rows for this tenant, before the page cap."""
        qs, resolved_tenant_id, distributor_ids = await _scoped_requests(
            info, tenant_id
        )
        return await run_offthread(
            admin_payloads.count_account_map_pins,
            qs,
            tenant_id=resolved_tenant_id,
            distributor_ids=distributor_ids,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def account_map_coverage(
        self, info: strawberry.Info, tenant_id: strawberry.ID | None = None
    ) -> types.AccountMapCoverage:
        """Roster coverage counts for the selected tenant. Skinny aggregates only."""
        # Reuse request scoping for tenant/permission resolution, then count roster.
        _, resolved, distributor_ids = await _scoped_requests(info, tenant_id)

        def _go():
            data = admin_payloads.compute_account_map_coverage(
                resolved, distributor_ids
            )
            return types.AccountMapCoverage(
                roster_total=data.roster_total,
                sampled=data.sampled,
                repeat=data.repeat,
                never_visited=data.never_visited,
                planned=data.planned,
            )

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Request | None:
        """Get a single request."""
        try:
            service = RequestQueriesService()
            return await service.get_detail_record(
                info, id=id, uuid=str(uuid) if uuid else None
            )
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def activity_logs(
        self,
        info: strawberry.Info,
        first: int | None = 50,
        kind: str | None = None,
    ) -> list[types.RequestActivityLogEntry]:
        """Tenant-wide audit feed.

        Returns the most recent RequestActivityLog rows across every
        request in the current tenant — sorted newest-first. Powers
        the /audit admin page that surfaces "who did what when" for
        support / compliance debugging. Capped at 200 to keep payload
        sane; pagination not built yet (add when needed).

        `kind`, when set, filters to a single KIND_* value (e.g.
        'status_changed', 'recap_filed') for narrowing.

        A brand user gets their own brand's request history without the
        ambassador entries (see ``events.activity_log.visible_activity``).
        """
        from events.activity_log import activity_entry_fields, visible_activity
        from events.models import RequestActivityLog

        visible, is_staff = await visible_activity(
            info, RequestActivityLog.objects.all()
        )
        service = RequestQueriesService()
        tenant_id = await service.resolve_tenant_id(info)
        if not is_staff and not tenant_id:
            return []
        first_capped = max(1, min(first or 50, 200))

        def fetch():
            qs = visible.select_related("actor_user").order_by("-created_at")
            if tenant_id:
                qs = qs.filter(tenant_id=tenant_id)
            if kind:
                qs = qs.filter(kind=kind)
            return [
                types.RequestActivityLogEntry(
                    **activity_entry_fields(row, is_staff=is_staff)
                )
                for row in qs[:first_capped]
            ]

        return await run_offthread(fetch)


@strawberry.type
class RequestStoreManagerQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_store_managers(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RequestStoreManagerFiltersInput | None = None,
    ) -> CountableConnection[types.RequestStoreManager]:
        """Get all request store managers."""
        service = RequestStoreManagerQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_ordered_queryset(tenant_id=resolved_tenant_id, q=q)
        distributor_ids = await caller_distributor_ids(info, resolved_tenant_id)
        if distributor_ids:
            queryset = queryset.filter(request__distributor_id__in=distributor_ids)

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_store_manager(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.RequestStoreManager | None:
        """Get a single request store manager."""
        try:
            service = RequestStoreManagerQueriesService()
            tenant_id = await service.resolve_tenant_id(info)

            manager: Any = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            distributor_ids = await caller_distributor_ids(info, manager.tenant_id)
            if distributor_ids:
                own = models.RequestStoreManager.objects.filter(
                    pk=manager.pk, request__distributor_id__in=distributor_ids
                )
                if not await run_offthread(own.exists):
                    return None
            return manager
        except GraphQLError:
            return None


class ClientQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for client queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Client


@strawberry.type
class ClientQueries:
    @strawberry.field
    async def public_clients(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.Client]:
        """Get public clients filtered by tenant request_url_name."""
        service = ClientQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        conn = await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )
        # Never expose client contact emails on the unauthenticated public booking query.
        for edge in conn.edges:
            if getattr(edge.node, "email", None):
                edge.node.email = ""
        return conn

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def clients(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: ClientFiltersInput | None = None,
    ) -> CountableConnection[types.Client]:
        """Get all clients."""
        service = ClientQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def rmm_clients(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        tenant_uuid: strawberry.ID | None = None,
        q: str | None = None,
    ) -> List[types.SparkUserType]:
        """Get active client users for RMM filter selects. A distributor login
        gets no login of another distributor."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        service = ClientQueriesService()
        user = await service.get_user(info)
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = (
            TenantedUser.objects.filter(
                is_active=True,
                user__is_active=True,
                user__role__slug=Role.CLIENT_SLUG,
            )
            .select_related("user")
            .order_by(
                "user__first_name",
                "user__last_name",
                "user__email",
                "user_id",
            )
        )

        if resolved_tenant_id:
            queryset = queryset.filter(tenant_id=resolved_tenant_id)

        if q:
            query = q.strip()
            if query:
                queryset = queryset.filter(
                    Q(user__first_name__icontains=query)
                    | Q(user__last_name__icontains=query)
                    | Q(user__email__icontains=query)
                    | Q(user__username__icontains=query)
                )

        if not _is_admin_access(*await resolve_request_user_access(user)):
            same_side = await run_offthread(own_side_q, user)
            if same_side is not None:
                queryset = queryset.filter(same_side)

        rows = await run_offthread(list, queryset)
        users_by_id: dict[int, object] = {}
        for row in rows:
            if row.user_id not in users_by_id:
                users_by_id[row.user_id] = row.user

        return list(users_by_id.values())

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def client(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Client | None:
        """Get a single client."""
        try:
            service = ClientQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            client = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            return client
        except GraphQLError:
            return None


class LocationQueriesService(BaseEventQueriesService):
    """Service for location queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Location

    def get_filtered_queryset(
        self, tenant_id: int | None = None, q: str | None = None
    ) -> QuerySet:
        """Return global location queryset."""
        queryset = self.get_queryset().select_related("state")
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    async def get_record(
        self,
        id: strawberry.ID | None = None,
        tenant_id: strawberry.ID | None = None,
        uuid: str | None = None,
    ) -> Model | None:
        """Get a single location using id/uuid (global scope)."""
        queryset = self.get_queryset().select_related("state")

        filters: dict[str, object] = {}
        if id not in (None, ""):
            try:
                filters["id"] = resolve_id_to_int(id)
            except (TypeError, ValueError, GraphQLError) as exc:
                raise GraphQLError("Invalid ID.") from exc
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if "id" not in filters and "uuid" not in filters:
            raise GraphQLError("Record not found.")

        try:
            return await run_offthread(queryset.get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Record not found.")


@strawberry.type
class LocationQueries:
    @strawberry.field
    async def public_locations(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.Location]:
        """Get public locations globally."""
        service = LocationQueriesService()
        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def locations(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: LocationFiltersInput | None = None,
    ) -> CountableConnection[types.Location]:
        """Get all locations."""
        service = LocationQueriesService()
        await service.get_user(info)
        queryset = service.get_ordered_queryset(q=q)
        if filters and filters.state_id:
            state_id = _resolve_filter_id(filters.state_id, "state")
            queryset = queryset.filter(state_id=state_id)

        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=50,
            max_limit=100,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def location(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Location | None:
        """Get a single location."""
        try:
            service = LocationQueriesService()
            await service.get_user(info)
            location = await service.get_record(id=id, uuid=str(uuid) if uuid else None)
            return location
        except GraphQLError:
            return None


class StateQueriesService(BaseEventQueriesService):
    """Service for state queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.State

    def get_filtered_queryset(
        self, tenant_id: int | None = None, q: str | None = None
    ) -> QuerySet:
        """Get the filtered queryset for the service."""
        queryset = self.get_queryset()
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset


@strawberry.type
class StateQueries:
    @strawberry.field
    async def public_states(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.State]:
        """Get all states without authentication."""
        service = StateQueriesService()
        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=100,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def states(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.State]:
        """Get all states."""
        service = StateQueriesService()
        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=100,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def state(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.State | None:
        """Get a single state."""
        try:
            service = StateQueriesService()
            return await service.get_record(id=id, uuid=str(uuid) if uuid else None)
        except GraphQLError:
            return None


class DistributorQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for distributor queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Distributor

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service."""
        return self.get_model().objects.select_related("location", "state")


def _is_one_of(distributor_ids: list[int]) -> Q:
    return Q(pk__in=distributor_ids)


@strawberry.type
class DistributorQueries:
    @strawberry.field
    async def public_distributors(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: DistributorFiltersInput | None = None,
    ) -> CountableConnection[types.Distributor]:
        """Get public distributors filtered by tenant request_url_name."""
        service = DistributorQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        queryset = service.get_ordered_queryset(tenant_id=tenant.id, q=q)
        if filters and filters.location_id:
            location_id = _resolve_filter_id(filters.location_id, "location")
            queryset = queryset.filter(location_id=location_id)
        if filters and filters.state_id:
            state_id = _resolve_filter_id(filters.state_id, "state")
            queryset = queryset.filter(state_id=state_id)

        conn = await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )
        # Never expose distributor contact emails on the unauthenticated public booking query.
        for edge in conn.edges:
            if getattr(edge.node, "email", None):
                edge.node.email = ""
        return conn

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def distributors(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: DistributorFiltersInput | None = None,
    ) -> CountableConnection[types.Distributor]:
        """Get all distributors. A distributor login gets its own."""
        service = DistributorQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_ordered_queryset(tenant_id=resolved_tenant_id, q=q)
        if filters and filters.location_id:
            location_id = _resolve_filter_id(filters.location_id, "location")
            queryset = queryset.filter(location_id=location_id)
        if filters and filters.state_id:
            state_id = _resolve_filter_id(filters.state_id, "state")
            queryset = queryset.filter(state_id=state_id)

        queryset = await own_rows(info, queryset, _is_one_of)
        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def distributor(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Distributor | None:
        """Get a single distributor. A distributor login opens its own."""
        try:
            service = DistributorQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            distributor = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            if distributor is None:
                return None
            shown = await own_rows(
                info, models.Distributor.objects.filter(pk=distributor.pk), _is_one_of
            )
            return distributor if await shown.aexists() else None
        except GraphQLError:
            return None


class RetailerQueriesService(_StaffOrBookedAmbassadorTenantMixin, BaseEventQueriesService):
    """Service for retailer queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Retailer

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service."""
        return self.get_model().objects.select_related("location")

    def get_filtered_queryset(
        self, tenant_id: int | None = None, q: str | None = None
    ) -> QuerySet:
        """Each typed word must hit the trading name or the address.

        A roster has dozens of stores named "Shell", so "Shell Bluffton"
        has to match the name and the city together. One icontains on the
        whole string misses that, because "Shell Bluffton" is not a
        substring of either field.
        """
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        for word in (q or "").split():
            word = word.strip()
            if not word:
                continue
            queryset = queryset.filter(Q(name__icontains=word) | Q(address__icontains=word))
        return queryset


@strawberry.type
class RetailerQueries:
    @strawberry.field
    async def public_retailers(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RetailerFiltersInput | None = None,
    ) -> CountableConnection[types.Retailer]:
        """Get public retailers filtered by tenant request_url_name."""
        service = RetailerQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        queryset = service.get_ordered_queryset(tenant_id=tenant.id, q=q)
        if filters and filters.location_id:
            location_id = _resolve_filter_id(filters.location_id, "location")
            queryset = queryset.filter(location_id=location_id)
        if filters and filters.state_id:
            state_id = _resolve_filter_id(filters.state_id, "state")
            queryset = queryset.filter(location__state_id=state_id)
        if filters and filters.is_national is not None:
            queryset = queryset.filter(is_national=filters.is_national)

        return await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def retailers(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RetailerFiltersInput | None = None,
    ) -> CountableConnection[types.Retailer]:
        """Get all retailers."""
        service = RetailerQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_ordered_queryset(tenant_id=resolved_tenant_id, q=q)
        if filters and filters.location_id:
            location_id = _resolve_filter_id(filters.location_id, "location")
            queryset = queryset.filter(location_id=location_id)
        if filters and filters.state_id:
            state_id = _resolve_filter_id(filters.state_id, "state")
            queryset = queryset.filter(location__state_id=state_id)
        if filters and filters.is_national is not None:
            queryset = queryset.filter(is_national=filters.is_national)

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def retailer(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Retailer | None:
        """Get a single retailer."""
        try:
            service = RetailerQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            retailer = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            return retailer
        except GraphQLError:
            return None


class RequestTypeQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for request type queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.RequestType


@strawberry.type
class RequestTypeQueries:
    @strawberry.field
    async def public_request_type(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.RequestType]:
        """Get public request types filtered by tenant request_url_name."""
        service = RequestTypeQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        return await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_types(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RequestTypeFiltersInput | None = None,
    ) -> CountableConnection[types.RequestType]:
        """Get all request types."""
        service = RequestTypeQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_type(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.RequestType | None:
        """Get a single request type."""
        try:
            service = RequestTypeQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            request_type = await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
            return request_type
        except GraphQLError:
            return None


class BillingEntityQueriesService(_StaffOnlyCrossTenantMixin, BaseEventQueriesService):
    """Service for billing entity queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.BillingEntity

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service."""
        return self.get_model().objects.select_related("state")


@strawberry.type
class BillingEntityQueries:
    @strawberry.field
    async def public_billing_entities(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.BillingEntity]:
        """Get public billing entities filtered by tenant request_url_name."""
        service = BillingEntityQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        return await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def billing_entities(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: BillingEntityFiltersInput | None = None,
    ) -> CountableConnection[types.BillingEntity]:
        """Get all billing entities."""
        service = BillingEntityQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def billing_entity(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.BillingEntity | None:
        """Get a single billing entity."""
        try:
            service = BillingEntityQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            return await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
        except GraphQLError:
            return None


class RequestStatusQueriesService(BaseEventQueriesService):
    """Service for request status queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.RequestStatus


@strawberry.type
class RequestStatusQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_statuses(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        filters: RequestStatusFiltersInput | None = None,
    ) -> CountableConnection[types.RequestStatus]:
        """Get all request statuses."""
        service = RequestStatusQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=50,
            max_limit=100,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def request_status(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.RequestStatus | None:
        """Get a single request status."""
        try:
            service = RequestStatusQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            return await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
        except GraphQLError:
            return None


class ProductTypeQueriesService(_StaffOrBookedAmbassadorTenantMixin, BaseEventQueriesService):
    """Service for product type queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.ProductType


@strawberry.type
class ProductTypeQueries:
    @strawberry.field
    async def public_product_types(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.ProductType]:
        """Get public product types filtered by tenant request_url_name."""
        service = ProductTypeQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        return await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def product_types(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: ProductTypeFiltersInput | None = None,
    ) -> CountableConnection[types.ProductType]:
        """Get all product types."""
        service = ProductTypeQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=50,
            max_limit=100,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def product_type(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.ProductType | None:
        """Get a single product type."""
        try:
            service = ProductTypeQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            return await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
        except GraphQLError:
            return None


class ProductQueriesService(_StaffOrBookedAmbassadorTenantMixin, BaseEventQueriesService):
    """Service for product queries."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Product


@strawberry.type
class ProductQueries:
    @strawberry.field
    async def public_products(
        self,
        info: strawberry.Info,
        request_url_name: str,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: ProductFiltersInput | None = None,
    ) -> CountableConnection[types.Product]:
        """Get public products filtered by tenant request_url_name."""
        service = ProductQueriesService()
        try:
            tenant = await run_offthread(
                Tenant.objects.get,
                request_url_name=request_url_name,
            )
        except Tenant.DoesNotExist:
            return await service.get_connection(
                queryset=service.get_model().objects.none(),
                first=first,
                after=after,
                last=last,
                before=before,
            )

        queryset = service.get_ordered_queryset(tenant_id=tenant.id, q=q).filter(
            is_archived=False
        )
        if filters and filters.product_type_id:
            product_type_id = _resolve_filter_id(
                filters.product_type_id, "product type"
            )
            queryset = queryset.filter(product_type_id=product_type_id)

        return await service.get_connection(
            tenant_id=tenant.id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def products(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: ProductFiltersInput | None = None,
    ) -> CountableConnection[types.Product]:
        """Get all products."""
        service = ProductQueriesService()
        tenant_id: strawberry.ID | None = filters.tenant_id if filters else None
        tenant_uuid: strawberry.ID | None = filters.tenant_uuid if filters else None
        resolved_tenant_id = await service.resolve_tenant_id(
            info,
            tenant_id=tenant_id,
            tenant_uuid=tenant_uuid,
        )

        queryset = service.get_ordered_queryset(
            tenant_id=resolved_tenant_id,
            q=q,
        )

        if filters and filters.is_archived is not None:
            queryset = queryset.filter(is_archived=bool(filters.is_archived))
        elif not (filters and filters.include_archived):
            queryset = queryset.filter(is_archived=False)

        if filters and filters.product_type_id:
            product_type_id = _resolve_filter_id(
                filters.product_type_id, "product type"
            )
            queryset = queryset.filter(product_type_id=product_type_id)

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
            default_limit=100,
            max_limit=1000,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def product(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.Product | None:
        """Get a single product."""
        try:
            service = ProductQueriesService()
            tenant_id = await service.resolve_tenant_id(info)
            return await service.get_record(
                id=id, uuid=str(uuid) if uuid else None, tenant_id=tenant_id
            )
        except GraphQLError:
            return None


class TimeZoneQueriesService(BaseEventQueriesService):
    """Service for timezone queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.TimeZone

    def get_filtered_queryset(
        self, tenant_id: int | None = None, q: str | None = None
    ) -> QuerySet:
        """Get the filtered queryset for the service."""
        queryset = self.get_queryset()
        if q:
            queryset = queryset.filter(name__icontains=q)
        # Defense-in-depth: the unique constraint added in
        # events/migrations/0048_dedupe_timezones prevents duplicate rows, but
        # .distinct() guarantees the timezones / public_timezones resolvers never
        # surface a zone twice even if dupes somehow reappear.
        return queryset.distinct()


@strawberry.type
class TimeZoneQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def timezones(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.TimeZone]:
        """Get all timezones."""
        service = TimeZoneQueriesService()
        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=100,
        )

    @strawberry.field
    async def public_timezones(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.TimeZone]:
        """Get public timezones."""
        service = TimeZoneQueriesService()
        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            default_limit=100,
        )
