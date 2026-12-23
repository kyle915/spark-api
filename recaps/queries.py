from typing import Any, List

import strawberry
from asgiref.sync import sync_to_async
from graphql import GraphQLError

from django.db.models import (
    CharField,
    Count,
    IntegerField,
    Model,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.functions import Coalesce, Concat

from recaps import types
from recaps import models
from recaps.aggregates import client_can_open, client_open_q
from events import types as event_types
from events.distributor_scope import (
    caller_distributor_ids,
    distributor_has_event,
    user_distributor_ids,
)
from events.models import EventType
from ambassadors import models as ambassador_models
from recaps.photo_rank import with_feature_rank
from recaps.recap_types import (
    RECAP_TYPE_RETAIL,
    RECAP_TYPES,
    recap_type_counts,
    recap_type_for_name,
    with_recap_type,
)
from recaps.inputs import (
    CustomRecapFiltersInput,
    CustomRecapTemplateFiltersInput,
    FileRecapCategoryFiltersInput,
    RecapFiltersInput,
    TypeOfGoodFiltersInput,
)
from utils import security_log
from utils.db import run_offthread
from utils.graphql.ba_privacy import fits_short_ba_name, resolve_ba_viewer
from utils.graphql.permissions import (
    StrictIsAuthenticated,
    resolve_request_user_access,
    _is_admin_access,
    IGNITE_ADMIN_EXCLUDE,
)
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.graphql.relay import (
    CountableConnection,
    connection_from_queryset_async,
)


# Page ceiling for the web "Your recaps" LIST resolvers (`recaps` +
# `customRecaps` on the clients schema). Filters (status / retailer /
# state / RMM / ambassador / date / search) run SERVER-SIDE, so a
# 50-row page is enough — the old 2000 pull existed only because the
# web list filtered in the browser (Liquid Death blew a 50-row cap).
RECAPS_LIST_MAX_LIMIT = 50


_CFV_DEPENDENT_FIELDS = frozenset(
    {
        "customField",
        "custom_field",
        "customFieldValue",
        "custom_field_value",
        "customFieldValues",
        "custom_field_values",
        "soldUnits",
        "sold_units",
        "consumersSampled",
        "consumers_sampled",
        "isDryDemo",
        "is_dry_demo",
        "peopleEngaged",
        "people_engaged",
        "accountSpend",
        "account_spend",
        "baDisplayName",
        "ba_display_name",
    }
)


async def _callers_brands_only(info: strawberry.Info, queryset: QuerySet) -> QuerySet:
    """``queryset`` for Ignite staff; for anyone else its rows of the brands
    they are an active member of or, for an ambassador, are booked with."""
    from ambassadors.queries import _ba_data_access
    from events.models import Event
    from events.queries import booked_event_ids
    from tenants.models import TenantedUser

    is_admin, _is_ambassador, user = await _ba_data_access(info)
    if is_admin:
        return queryset
    if user is None:
        return queryset.none()
    return queryset.filter(
        Q(
            tenant_id__in=TenantedUser.objects.filter(
                user_id=user.pk, is_active=True
            ).values("tenant_id")
        )
        | Q(
            tenant_id__in=Event.objects.filter(
                id__in=booked_event_ids(user.pk)
            ).values("tenant_id")
        )
    )


async def _if_callers_brand(info: strawberry.Info, record: Any) -> Any:
    """``record``, or None when it belongs to a brand that is not the caller's."""
    rows = await _callers_brands_only(info, type(record).objects.filter(pk=record.pk))
    return record if await rows.aexists() else None


def _selection_requests_custom_field_values(info: strawberry.Info | None) -> bool:
    """Return True if the GraphQL selection may read ``custom_field_value`` rows.

    Recursively walks ``info.selected_fields`` (including inline fragments,
    ``edges``, and ``node``). Fail-safe: returns ``True`` when ``info`` is
    ``None``, ``selected_fields`` is missing/empty, an unexpanded fragment
    spread is encountered, or recursion exceeds depth 8. Returns ``False``
    only when the selection explicitly omits every ``custom_field_value``-backed
    field (e.g. ``ReportsFieldPhotosQuery``).
    """
    if info is None:
        return True
    root = getattr(info, "selected_fields", None)
    if not root:
        return True

    def _walk(selections, depth: int = 0) -> bool:
        if depth > 8:
            return True
        for sel in selections:
            cls_name = type(sel).__name__
            if cls_name == "FragmentSpread":
                return True
            name = getattr(sel, "name", None)
            if name in _CFV_DEPENDENT_FIELDS:
                return True
            sub = getattr(sel, "selections", None)
            if sub:
                if _walk(sub, depth + 1):
                    return True
            elif name is None:
                return True
        return False

    return _walk(root)


def _selection_requests_node_field(info: strawberry.Info, target_name: str) -> bool:
    """Return True when the GraphQL selection on a Relay connection asks for ``target_name`` on ``edges.node``."""
    def _walk(selections, depth: int = 0) -> bool:
        if not selections or depth > 5:
            return False
        for sel in selections:
            name = getattr(sel, "name", "")
            if name == target_name:
                return True
            sub = getattr(sel, "selections", None)
            if sub and _walk(sub, depth + 1):
                return True
        return False

    return _walk(getattr(info, "selected_fields", None))


def _selection_might_request_node_field(
    info: strawberry.Info | None, target_name: str
) -> bool:
    """Fail-safe variant of ``_selection_requests_node_field`` (True on FragmentSpread/missing info)."""
    if info is None:
        return True
    root = getattr(info, "selected_fields", None)
    if not root:
        return True

    def _walk(selections, depth: int = 0) -> bool:
        if depth > 8:
            return True
        for sel in selections:
            if type(sel).__name__ == "FragmentSpread":
                return True
            name = getattr(sel, "name", None)
            if name == target_name:
                return True
            sub = getattr(sel, "selections", None)
            if sub and _walk(sub, depth + 1):
                return True
            if sub is None and name is None:
                return True
        return False

    return _walk(root)


def _activation_bucket_name_q(field: str, bucket: str) -> Q | None:
    """Build a Q that matches request-type / template names for ``bucket``.

    Mirrors ``tenant_overview._activation_bucket_for_type_name`` order
    (Seeding → Retail → On-premise → Events). List UI folds On-premise
    into Retail, so ``bucket="retail"`` includes both retail and onprem
    classifications. ``bucket="event"`` requires the event patterns and
    excludes names that would have classified as retail/onprem/seeding
    first. ``bucket="seeding"`` matches Product Seeding (and similar).
    """
    key = (bucket or "").strip().lower()
    retail_q = Q(**{f"{field}__icontains": "retail"})
    onprem_q = (
        Q(**{f"{field}__iregex": r"on[-\s]?prem"})
        | Q(**{f"{field}__icontains": "bar"})
        | Q(**{f"{field}__icontains": "venue"})
    )
    seeding_q = Q(**{f"{field}__iregex": r"product\s*seeding|\bseeding\b"})
    event_q = (
        Q(**{f"{field}__icontains": "event"})
        | Q(**{f"{field}__icontains": "activation"})
        | Q(**{f"{field}__icontains": "festival"})
        | Q(**{f"{field}__iregex": r"pop[-\s]?up"})
    )
    if key == "retail":
        return retail_q | onprem_q
    if key == "event":
        return event_q & ~retail_q & ~onprem_q & ~seeding_q
    if key == "seeding":
        return seeding_q
    return None


def _apply_activation_bucket_filter(
    queryset: QuerySet,
    *,
    activation_bucket: str | None,
    name_field: str,
) -> QuerySet:
    """Narrow the list queryset by activation program bucket."""
    bucket_q = _activation_bucket_name_q(name_field, activation_bucket or "")
    if bucket_q is None:
        return queryset
    return queryset.filter(bucket_q)


def _apply_name_code_filters(
    queryset: QuerySet,
    *,
    retailer_name: str | None = None,
    state_code: str | None = None,
    ambassador_name: str | None = None,
) -> QuerySet:
    """Apply the web-list retailer-name / state-code / BA-name filters.

    The Spark recaps list dropdowns are labeled by retailer NAME and
    2-letter state CODE (not Relay ids). Match the same sources the
    cards display: recap FK, event retailer, request retailer, event
    state, and a ``, TX``-style address fallback for address-only events.

    BA name is a contains-match on the linked Ambassador's first/last/
    full name and on ``external_ba_name`` (write-in / 3rd-party BAs).
    The ambassadors list resolver hard-caps at 50, so the Recaps filter
    cannot rely on picking an ``ambassador_id`` from that dropdown.
    """
    name = (retailer_name or "").strip()
    if name:
        queryset = queryset.filter(
            Q(retailer__name__iexact=name)
            | Q(event__retailer__name__iexact=name)
            | Q(event__request__retailer__name__iexact=name)
        )
    code = (state_code or "").strip()
    if code:
        queryset = queryset.filter(
            Q(state__code__iexact=code)
            | Q(event__state__code__iexact=code)
            | Q(event__retailer__location__state__code__iexact=code)
            | Q(event__address__icontains=f", {code}")
            | Q(event__address__icontains=f" {code} ")
        )
    ba = (ambassador_name or "").strip()
    if ba:
        full_name = Concat(
            Coalesce("ambassador__user__first_name", Value("")),
            Value(" "),
            Coalesce("ambassador__user__last_name", Value("")),
            output_field=CharField(),
        )
        queryset = queryset.annotate(_ba_full_name=full_name).filter(
            Q(_ba_full_name__icontains=ba)
            | Q(ambassador__user__first_name__icontains=ba)
            | Q(ambassador__user__last_name__icontains=ba)
            | Q(external_ba_name__icontains=ba)
        )
    return queryset


async def _apply_ba_name_filter(
    queryset: QuerySet, info: strawberry.Info, ambassador_name: str | None
) -> QuerySet:
    """BA-name filter for this caller: staff search the full name, everyone
    else the "First L." their list shows."""
    name = (ambassador_name or "").strip()
    if not name:
        return queryset
    if (await resolve_ba_viewer(info)).sees_all:
        return _apply_name_code_filters(queryset, ambassador_name=name)

    def _by_shown_name() -> QuerySet:
        linked, typed_in = set(), set()
        people = queryset.order_by().values_list(
            "ambassador_id",
            "ambassador__user__first_name",
            "ambassador__user__last_name",
            "external_ba_name",
        )
        for ba_id, first, last, external in people.distinct():
            if ba_id and fits_short_ba_name(name, first, last):
                linked.add(ba_id)
            if external and fits_short_ba_name(name, external):
                typed_in.add(external)
        return queryset.filter(
            Q(ambassador_id__in=linked) | Q(external_ba_name__in=typed_in)
        )

    return await run_offthread(_by_shown_name)


class BaseRecapQueriesService(SparkGraphQLMixin):
    """Service for recap queries."""

    ordering: tuple[str, ...] = ("-created_at",)

    def get_model(self) -> Model:
        """Get the model for the service."""
        raise NotImplementedError("Subclasses must implement this method.")

    def get_queryset(self) -> QuerySet:
        """Get the queryset for the service."""
        return (
            self.get_model()
            .objects.select_related(
                "event",
                "event__event_type",
                "event__timezone",
                "ambassador",
                "ambassador__user",
                "job",
                "retailer",
                "location",
                "state",
            )
            .prefetch_related(
                Prefetch(
                    "recap_files",
                    queryset=models.RecapFile.objects.select_related(
                        "file_recap_category",
                        "file_type",
                    ),
                ),
                "consumer_engagements",
                Prefetch(
                    "product_samples",
                    queryset=models.ProductSamples.objects.select_related("product"),
                ),
                Prefetch(
                    "sales_performance",
                    queryset=models.SalesPerformance.objects.select_related("product"),
                ),
                "consumer_feedback",
                "account_feedback",
                Prefetch(
                    "event__ambassadors_events",
                    queryset=ambassador_models.AmbassadorEvent.objects.select_related(
                        "ambassador",
                        "ambassador__user",
                    ),
                ),
                Prefetch("event__request__requests_stores_manager"),
            )
            .all()
        )

    def get_filtered_queryset(
        self,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        q: str | None = None,
    ) -> QuerySet:
        """Get the filtered queryset for the service."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(event__tenant_id=tenant_id)
        if event_id:
            queryset = queryset.filter(event_id=event_id)
        if event_type_id:
            queryset = queryset.filter(event__event_type_id=event_type_id)
        if rmm_asigned_id:
            queryset = queryset.filter(event__rmm_asigned_id=rmm_asigned_id)
        if ambassador_id:
            queryset = queryset.filter(ambassador_id=ambassador_id)
        if retailer_id:
            queryset = queryset.filter(retailer_id=retailer_id)
        if location_id:
            queryset = queryset.filter(location_id=location_id)
        if state_id:
            queryset = queryset.filter(
                Q(state_id=state_id)
                | Q(job__event__retailer__location__state_id=state_id)
            )
        if event_date:
            from utils.date_bounds import exact_date_q

            queryset = queryset.filter(exact_date_q("event__date", event_date))
        if start_date or end_date:
            from utils.date_bounds import date_range_q

            queryset = queryset.filter(
                date_range_q("event__date", start=start_date, end=end_date)
            )
        if event_address:
            queryset = queryset.filter(event__address__icontains=event_address)
        if approved is not None:
            queryset = queryset.filter(approved=approved)
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(event__name__icontains=q)
                | Q(event__address__icontains=q)
                | Q(retailer__name__icontains=q)
                | Q(event__retailer__name__icontains=q)
                | Q(event__request__retailer__name__icontains=q)
            )
        return queryset

    def get_ordered_queryset(
        self,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Return the filtered queryset with ordering applied."""
        queryset = self.get_filtered_queryset(
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            q=q,
        )
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for the queryset."""
        if queryset is None:
            queryset = self.get_ordered_queryset(
                tenant_id=tenant_id,
                event_id=event_id,
                event_type_id=event_type_id,
                rmm_asigned_id=rmm_asigned_id,
                ambassador_id=ambassador_id,
                retailer_id=retailer_id,
                location_id=location_id,
                state_id=state_id,
                event_date=event_date,
                start_date=start_date,
                end_date=end_date,
                event_address=event_address,
                approved=approved,
                q=q,
                ordering=ordering,
            )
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

    async def get_record(self, id: strawberry.ID) -> Model | None:
        """Get a single record."""
        try:
            return await run_offthread(self.get_queryset().get, id=id)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Record not found.")

    async def get_record_by_uuid(self, uuid: str) -> Model | None:
        """Get a single record by UUID."""
        try:
            return await run_offthread(self.get_queryset().get, uuid=uuid)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Record not found.")


class RecapQueriesService(BaseRecapQueriesService):
    """Service for recap queries."""

    def get_model(self) -> type[models.Recap]:
        """Get the model for the service."""
        return models.Recap

    def get_ambassador_queryset(
        self,
        *,
        user,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Return recaps linked to events assigned to the ambassador user."""
        queryset = self.get_ordered_queryset(
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            q=q,
            ordering=ordering,
        )
        return queryset.filter(
            event__ambassadors_events__ambassador__user=user,
            ambassador__user=user,
        ).distinct()

    async def get_ambassador_record_by_uuid(self, *, user, uuid: str) -> Model:
        """Return a single recap linked to the ambassador user by UUID."""
        try:
            queryset = self.get_ambassador_queryset(user=user)
            return await run_offthread(queryset.get, uuid=uuid)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Record not found.")


class TypeOfGoodQueriesService(SparkGraphQLMixin):
    """Service for TypeOfGood queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> type[models.TypeOfGood]:
        """Return the model for the service."""
        return models.TypeOfGood

    def get_queryset(self) -> QuerySet:
        """Base queryset."""
        return self.get_model().objects.all()

    def get_filtered_queryset(
        self, q: str | None = None, tenant_id: int | None = None
    ) -> QuerySet:
        """Filter by name substring."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    def get_ordered_queryset(
        self,
        q: str | None = None,
        tenant_id: int | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered queryset."""
        queryset = self.get_filtered_queryset(q=q, tenant_id=tenant_id)
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for TypeOfGood."""
        if queryset is None:
            queryset = self.get_ordered_queryset(q=q, ordering=ordering)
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
        self, id: strawberry.ID | None = None, uuid: str | None = None
    ) -> Model:
        """Return a single TypeOfGood by id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if not filters:
            raise GraphQLError("Type of good not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Type of good not found.")


class FileRecapCategoryQueriesService(SparkGraphQLMixin):
    """Service for FileRecapCategory queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> type[models.FileRecapCategory]:
        """Return the model for the service."""
        return models.FileRecapCategory

    def get_queryset(self) -> QuerySet:
        """Base queryset."""
        return self.get_model().objects.all()

    def get_filtered_queryset(
        self, q: str | None = None, tenant_id: int | None = None
    ) -> QuerySet:
        """Filter by name substring."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    def get_ordered_queryset(
        self,
        q: str | None = None,
        tenant_id: int | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered queryset."""
        queryset = self.get_filtered_queryset(q=q, tenant_id=tenant_id)
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        q: str | None = None,
        tenant_id: int | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for FileRecapCategory."""
        if queryset is None:
            queryset = self.get_ordered_queryset(
                q=q, tenant_id=tenant_id, ordering=ordering
            )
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
        self, id: strawberry.ID | None = None, uuid: str | None = None
    ) -> Model:
        """Return a single FileRecapCategory by id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if not filters:
            raise GraphQLError("File recap category not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("File recap category not found.")


class CustomRecapTemplateQueriesService(SparkGraphQLMixin):
    """Service for CustomRecapTemplate queries."""

    ordering: tuple[str, ...] = ("name", "id")

    def get_model(self) -> type[models.CustomRecapTemplate]:
        """Return the model for the service."""
        return models.CustomRecapTemplate

    def get_queryset(self) -> QuerySet:
        """Base queryset with custom fields preloaded."""
        return (
            self.get_model()
            .objects.select_related(
                "event_type",
                "tenant",
            )
            .prefetch_related(
                Prefetch(
                    "custom_field",
                    queryset=models.CustomField.objects.select_related(
                        "custom_field_type",
                        "recap_section",
                    ).order_by("recap_section__order", "recap_section_id", "order", "id"),
                )
            )
            .all()
        )

    def get_filtered_queryset(
        self,
        tenant_id: int | None = None,
        event_type_id: int | None = None,
    ) -> QuerySet:
        """Return CustomRecapTemplate queryset filtered by tenant or event type."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if event_type_id:
            queryset = queryset.filter(event_type_id=event_type_id)
        return queryset.distinct()

    def get_ordered_queryset(
        self,
        tenant_id: int | None = None,
        event_type_id: int | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered CustomRecapTemplate queryset."""
        queryset = self.get_filtered_queryset(
            tenant_id=tenant_id,
            event_type_id=event_type_id,
        )
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        tenant_id: int | None = None,
        event_type_id: int | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for CustomRecapTemplate."""
        if queryset is None:
            queryset = self.get_ordered_queryset(
                tenant_id=tenant_id,
                event_type_id=event_type_id,
                ordering=ordering,
            )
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
        uuid: str | None = None,
        tenant_id: int | None = None,
        event_type_id: int | None = None,
    ) -> Model:
        """Return a single CustomRecapTemplate by id, uuid, tenant, or event type."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if tenant_id:
            filters["tenant_id"] = tenant_id
        if event_type_id:
            filters["event_type_id"] = event_type_id
        if not filters:
            raise GraphQLError("Custom recap template not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Custom recap template not found.")


class CustomRecapFieldTypeQueriesService(SparkGraphQLMixin):
    """Service for CustomRecapFieldType queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> type[models.CustomRecapFieldType]:
        """Return the model for the service."""
        return models.CustomRecapFieldType

    def get_queryset(self) -> QuerySet:
        """Base queryset."""
        return self.get_model().objects.all()

    def get_filtered_queryset(self, q: str | None = None) -> QuerySet:
        """Filter by name substring."""
        queryset = self.get_queryset()
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    def get_ordered_queryset(
        self,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered queryset."""
        queryset = self.get_filtered_queryset(q=q)
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for CustomRecapFieldType."""
        if queryset is None:
            queryset = self.get_ordered_queryset(q=q, ordering=ordering)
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
        self, id: strawberry.ID | None = None, uuid: str | None = None
    ) -> Model:
        """Return a single CustomRecapFieldType by id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if not filters:
            raise GraphQLError("Custom recap field type not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Custom recap field type not found.")


class RecapSectionQueriesService(SparkGraphQLMixin):
    """Service for RecapSection queries."""

    ordering: tuple[str, ...] = ("name",)

    def get_model(self) -> type[models.RecapSection]:
        """Return the model for the service."""
        return models.RecapSection

    def get_queryset(self) -> QuerySet:
        """Base queryset."""
        return self.get_model().objects.select_related("tenant").all()

    def get_filtered_queryset(
        self, q: str | None = None, tenant_id: int | None = None
    ) -> QuerySet:
        """Filter by name substring and tenant."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if q:
            queryset = queryset.filter(name__icontains=q)
        return queryset

    def get_ordered_queryset(
        self,
        q: str | None = None,
        tenant_id: int | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered queryset."""
        queryset = self.get_filtered_queryset(q=q, tenant_id=tenant_id)
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        q: str | None = None,
        tenant_id: int | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for RecapSection."""
        if queryset is None:
            queryset = self.get_ordered_queryset(
                q=q,
                tenant_id=tenant_id,
                ordering=ordering,
            )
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
        self, id: strawberry.ID | None = None, uuid: str | None = None
    ) -> Model:
        """Return a single RecapSection by id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if not filters:
            raise GraphQLError("Recap section not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Recap section not found.")


class CustomRecapQueriesService(SparkGraphQLMixin):
    """Service for CustomRecap queries."""

    ordering: tuple[str, ...] = ("-created_at",)

    def get_model(self) -> type[models.CustomRecap]:
        """Return the model for the service."""
        return models.CustomRecap

    def get_queryset(self, *, prefetch_custom_field_values: bool = True) -> QuerySet:
        """Base queryset with related template and optional custom field values preloaded."""
        prefetches: list[object] = [
            Prefetch(
                "custom_recap_template__custom_field",
                queryset=models.CustomField.objects.select_related(
                    "custom_field_type",
                    "recap_section",
                ).order_by("recap_section__order", "recap_section_id", "order", "id"),
            ),
            Prefetch(
                "custom_recap_product_sample",
                queryset=models.CustomRecapProductSample.objects.select_related(
                    "product"
                ),
            ),
            Prefetch(
                "custom_recap_sale_performance",
                queryset=models.CustomRecapSalePerformance.objects.select_related(
                    "product",
                    "type_of_good",
                ),
            ),
            Prefetch(
                "custom_recap_files",
                queryset=with_feature_rank(
                    models.CustomRecapFile.objects.select_related(
                        "file_type",
                        "file_recap_category",
                    )
                ).order_by("id"),
            ),
        ]
        if prefetch_custom_field_values:
            prefetches.insert(
                1,
                Prefetch(
                    "custom_field_value",
                    queryset=models.CustomFieldValue.objects.select_related(
                        "custom_field",
                        "custom_field__custom_field_type",
                        "custom_field__recap_section",
                    ),
                ),
            )
        return (
            self.get_model()
            .objects.select_related(
                "event",
                "event__event_type",
                "event__timezone",
                "event__retailer",
                "event__retailer__location",
                "event__retailer__location__state",
                "event__location",
                "event__location__state",
                "event__state",
                "event__request",
                "event__request__retailer",
                "ambassador",
                "ambassador__user",
                "job",
                "retailer",
                "location",
                "state",
                "custom_recap_template",
                "custom_recap_template__event_type",
            )
            .prefetch_related(*prefetches)
            .all()
        )

    def get_filtered_queryset(
        self,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        custom_recap_template_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        edited: bool | None = None,
        q: str | None = None,
    ) -> QuerySet:
        """Get filtered custom recaps queryset."""
        queryset = self.get_queryset()
        if tenant_id:
            queryset = queryset.filter(tenant_id=tenant_id)
        if event_id:
            queryset = queryset.filter(event_id=event_id)
        if event_type_id:
            queryset = queryset.filter(event__event_type_id=event_type_id)
        if rmm_asigned_id:
            queryset = queryset.filter(event__rmm_asigned_id=rmm_asigned_id)
        if custom_recap_template_id:
            queryset = queryset.filter(custom_recap_template_id=custom_recap_template_id)
        if ambassador_id:
            queryset = queryset.filter(ambassador_id=ambassador_id)
        if retailer_id:
            queryset = queryset.filter(
                Q(retailer_id=retailer_id) | Q(event__retailer_id=retailer_id)
            )
        if location_id:
            queryset = queryset.filter(location_id=location_id)
        if state_id:
            queryset = queryset.filter(
                Q(state_id=state_id)
                | Q(event__state_id=state_id)
                | Q(job__event__retailer__location__state_id=state_id)
            )
        if event_date:
            from utils.date_bounds import exact_date_q

            queryset = queryset.filter(exact_date_q("event__date", event_date))
        if start_date or end_date:
            from utils.date_bounds import date_range_q

            queryset = queryset.filter(
                date_range_q("event__date", start=start_date, end=end_date)
            )
        if event_address:
            queryset = queryset.filter(event__address__icontains=event_address)
        if approved is not None:
            queryset = queryset.filter(approved=approved)
        if approved is False:
            # Brand slices are reviewed through their host recap.
            queryset = queryset.filter(co_activation_parent__isnull=True)
        if edited is not None:
            queryset = queryset.filter(updated_by__isnull=not edited)
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(event__name__icontains=q)
                | Q(event__address__icontains=q)
                | Q(retailer__name__icontains=q)
                | Q(event__retailer__name__icontains=q)
            )
        return queryset

    def get_ordered_queryset(
        self,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        custom_recap_template_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        edited: bool | None = None,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Apply ordering to filtered custom recaps queryset."""
        queryset = self.get_filtered_queryset(
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            custom_recap_template_id=custom_recap_template_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            edited=edited,
            q=q,
        )
        ordering = ordering or self.ordering
        if ordering:
            queryset = queryset.order_by(*ordering)
        return queryset

    async def get_connection(
        self,
        *,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        custom_recap_template_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        edited: bool | None = None,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        default_limit: int = 10,
        max_limit: int = 50,
        ordering: tuple[str, ...] | None = None,
        queryset: QuerySet | None = None,
    ) -> CountableConnection[Model]:
        """Return a Relay compliant connection for CustomRecap."""
        if queryset is None:
            queryset = self.get_ordered_queryset(
                tenant_id=tenant_id,
                event_id=event_id,
                event_type_id=event_type_id,
                rmm_asigned_id=rmm_asigned_id,
                custom_recap_template_id=custom_recap_template_id,
                ambassador_id=ambassador_id,
                retailer_id=retailer_id,
                location_id=location_id,
                state_id=state_id,
                event_date=event_date,
                start_date=start_date,
                end_date=end_date,
                event_address=event_address,
                approved=approved,
                edited=edited,
                q=q,
                ordering=ordering,
            )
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
        self, id: strawberry.ID | None = None, uuid: str | None = None
    ) -> Model:
        """Return a single CustomRecap by id or uuid."""
        filters: dict[str, object] = {}
        if id not in (None, ""):
            filters["id"] = id
        if uuid not in (None, ""):
            filters["uuid"] = uuid
        if not filters:
            raise GraphQLError("Custom recap not found.")

        try:
            return await run_offthread(self.get_queryset().get, **filters)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Custom recap not found.")

    def get_ambassador_queryset(
        self,
        *,
        user,
        tenant_id: int | None = None,
        event_id: int | None = None,
        event_type_id: int | None = None,
        rmm_asigned_id: int | None = None,
        custom_recap_template_id: int | None = None,
        ambassador_id: int | None = None,
        retailer_id: int | None = None,
        location_id: int | None = None,
        state_id: int | None = None,
        event_date: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        event_address: str | None = None,
        approved: bool | None = None,
        edited: bool | None = None,
        q: str | None = None,
        ordering: tuple[str, ...] | None = None,
    ) -> QuerySet:
        """Return custom recaps linked to authenticated ambassador user."""
        queryset = self.get_ordered_queryset(
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            custom_recap_template_id=custom_recap_template_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            edited=edited,
            q=q,
            ordering=ordering,
        )
        return queryset.filter(
            event__ambassadors_events__ambassador__user=user,
            ambassador__user=user,
        ).distinct()

    async def get_ambassador_record_by_uuid(self, *, user, uuid: str) -> Model:
        """Return a single custom recap linked to ambassador user by UUID."""
        try:
            queryset = self.get_ambassador_queryset(user=user)
            return await run_offthread(queryset.get, uuid=uuid)
        except self.get_model().DoesNotExist:
            raise GraphQLError("Custom recap not found.")


# ---------------------------------------------------------------------------
# Tenant scoping helper — used to enforce per-client data isolation on the
# recap-side resolvers. The events/requests resolvers already do this via
# `resolve_tenant_id` on their service; recap resolvers historically bypassed
# the same pattern, which let a client user with the right token pass a
# different tenant_id (or omit it) and read cross-tenant recaps. This helper
# closes that gap by forcing the tenant_id for client-role users to their own
# tenant, regardless of what came in via filters.tenant_id.
# ---------------------------------------------------------------------------
async def _enforce_client_tenant(
    service: SparkGraphQLMixin,
    info: strawberry.Info,
    filters_tenant_id: int | None,
) -> int | None:
    user = await service.get_user(info)
    request = getattr(getattr(info, "context", None), "request", None)
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return filters_tenant_id
    # Excluded former admins or genuine client users are pinned strictly to a
    # tenant they hold an active membership in. Non-client non-admin roles
    # (e.g. ambassadors) cannot enumerate tenant recap lists at all.
    if role_slug == "client" or (email or "").lower() in IGNITE_ADMIN_EXCLUDE:
        tenant = await service.get_user_tenant(info, tenant_id=filters_tenant_id)
        return tenant.id
    return None


# ---------------------------------------------------------------------------
# Client visibility gate for unapproved recaps.
#
# Clients (the tenant-side users — Liquid Death, Girl Beer, Borjomi, etc.)
# should not see recaps until an Ignite admin has approved them. This avoids
# the client seeing half-filled drafts, BA typos, or in-flight reconciliation
# work. Admins (spark-admin / is_staff / is_super / any @igniteproductions.co
# email) always see everything.
#
# We resolve role authoritatively via resolve_request_user_access — the JWT
# user.role FK is often unhydrated inside async resolvers, so a naive
# `get_role_slug(user) == "client"` check returns "" for real clients and the
# gate would silently no-op. Re-reading the user row from the DB closes that
# gap (same fix pattern used by IsClientOrSparkAdmin and the tenants/users
# resolvers).
# ---------------------------------------------------------------------------
async def _is_client_only_user(info: strawberry.Info) -> bool:
    """True for tenant-role users with no admin escalation.

    A user counts as "client-only" iff:
      - role_slug is "client", AND
      - is_staff is False, AND
      - is_superuser is False, AND
      - email does NOT end in @igniteproductions.co

    Anything that grants admin access (per _is_admin_access in
    utils/graphql/permissions.py) flips this to False so admins get the
    unrestricted view. Unauthenticated requests bottom out as False —
    StrictIsAuthenticated rejects them upstream.
    """
    request = getattr(info.context, "request", None)
    user = getattr(request, "user", None) if request else None
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    # A removed Ignite admin (on IGNITE_ADMIN_EXCLUDE) is no longer privileged:
    # treat them as a restricted user here so they get the approved-only view,
    # never the admin "see drafts" path below. Checked first since this is an
    # inverted gate (False = unrestricted/admin).
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return False
    # Any authenticated non-admin (clients, excluded former admins, or BAs)
    # gets the approved-only view rather than the admin draft path.
    return True


# ---------------------------------------------------------------------------
# Cross-tenant READ gate for the single-recap detail-by-id/uuid resolvers
# (`recap`, `customRecap`). Follow-up to the recap WRITE IDOR sweep (#708),
# which gated the mutation cluster via
# RecapMutationService._assert_caller_authorized_for_recap_tenant but flagged
# the read side as still leaky.
#
# The single-recap query resolvers loaded a recap by raw id/uuid from an
# UNSCOPED queryset and only verified tenant ownership when
# `get_role_slug(user) == "client"`. That check is doubly unsafe:
#   * it never fires for a non-client role (e.g. a Brand Ambassador), so a BA
#     could read ANY tenant's recap by guessing its id/uuid; and
#   * `get_role_slug` reads the JWT user.role FK directly, which is often
#     unhydrated inside async resolvers — so it returns "" even for a genuine
#     client, silently skipping the tenant check.
#
# This helper mirrors the #708 admin-bypass + `user.get_tenant` membership
# pattern, resolving role/flags authoritatively from the DB row (same as
# `_is_client_only_user` above):
#   * admins (spark-admin / is_staff / is_superuser / @igniteproductions.co)
#     may read any tenant;
#   * every other role may read ONLY inside a tenant they belong to;
#   * a recap with no resolvable tenant is denied.
# Raises GraphQLError on denial — the resolvers catch GraphQLError and return
# None, so a cross-tenant lookup is indistinguishable from "not found" and
# never leaks the existence of another tenant's record.
# ---------------------------------------------------------------------------
async def _assert_caller_authorized_to_read_recap_tenant(
    user,
    tenant_id: int | None,
    *,
    event_id: int | None = None,
    request=None,
) -> None:
    """Raise unless the caller may open a recap of this tenant. A distributor
    login also has to have the recap's event."""
    if user is None:
        raise GraphQLError("Authentication required.")
    security_log.note_brand(tenant_id)

    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return

    if tenant_id is None:
        raise GraphQLError("Recap not found.")

    try:
        await run_offthread(user.get_tenant, tenant_id=tenant_id)
    except Exception:
        security_log.note_no()
        raise GraphQLError("Recap not found.")

    def _own_event() -> bool:
        distributor_ids = user_distributor_ids(user, tenant_id, is_admin=False)
        return distributor_has_event(distributor_ids, event_id)

    if not await run_offthread(_own_event):
        security_log.note_no()
        raise GraphQLError("Recap not found.")


# Defined beside the shared "recap due" queryset; re-exported here because
# callers and tests import it from this module.
from recaps.filed import (  # noqa: E402,F401
    WALKIN_WRAP_GRACE_HOURS,
    custom_filed_q,
    legacy_filed_q,
)


def _missing_recap_ba_name(user, *, unnamed: str = "(unnamed)") -> str:
    """Display name for a person on a Missing Recaps row."""
    return (
        " ".join(
            filter(
                None,
                [
                    getattr(user, "first_name", "") or "",
                    getattr(user, "last_name", "") or "",
                ],
            )
        ).strip()
        or getattr(user, "email", None)
        or unnamed
    )


def _id_or_none(raw) -> int | None:
    return resolve_id_to_int(raw) if raw not in (None, "") else None


def _is_needs_review(filters, client_only: bool) -> bool:
    """Staff asking for the recaps that wait for review. The list, its total and
    the count beside it then leave out check-out stubs nobody has filed."""
    return (
        not client_only
        and filters is not None
        and filters.approved is False
        and filters.archived is False
    )


async def _legacy_recaps_list_queryset(
    service: RecapQueriesService,
    info: strawberry.Info,
    filters: RecapFiltersInput | None,
    q: str | None,
) -> QuerySet | None:
    """Filtered, ordered legacy rows for the Recaps list (no type filter).

    Shared by ``recaps`` and ``recapTypeCounts`` so chip counts match the
    list. None means no tenant is in scope: an unrestricted role that sent no
    tenant gets an EMPTY page, never every tenant's recaps (the Girl Beer
    leak). Clients are pinned to their own tenant by _enforce_client_tenant.
    """
    tenant_id = await _enforce_client_tenant(
        service, info, _id_or_none(filters.tenant_id) if filters else None
    )
    if not tenant_id:
        return None
    # Force approved=True for client users — they never see drafts, and
    # `shared` is an admin publish step, not their visibility gate (Feel
    # Free: 118 approved, 0 shared). Archived is never client-visible.
    approved = filters.approved if filters else None
    client_only = await _is_client_only_user(info)
    if client_only:
        approved = True
    queryset = service.get_ordered_queryset(
        tenant_id=tenant_id,
        event_id=_id_or_none(filters.event_id) if filters else None,
        event_type_id=_id_or_none(filters.event_type) if filters else None,
        rmm_asigned_id=_id_or_none(filters.rmm_asigned_id) if filters else None,
        ambassador_id=_id_or_none(filters.ambassador_id) if filters else None,
        retailer_id=_id_or_none(filters.retailer_id) if filters else None,
        location_id=_id_or_none(filters.location_id) if filters else None,
        state_id=_id_or_none(filters.state_id) if filters else None,
        event_date=filters.event_date if filters else None,
        start_date=filters.start_date if filters else None,
        end_date=filters.end_date if filters else None,
        event_address=filters.event_address if filters else None,
        approved=approved,
        q=q,
    )
    if filters and filters.edited is not None:
        queryset = queryset.filter(updated_by__isnull=not filters.edited)
    if filters and filters.shared is not None and not client_only:
        queryset = queryset.filter(shared_at__isnull=not filters.shared)
    if client_only:
        queryset = queryset.filter(client_open_q())
    elif filters and filters.archived is not None:
        queryset = queryset.filter(archived_at__isnull=not filters.archived)
    if _is_needs_review(filters, client_only):
        queryset = queryset.filter(legacy_filed_q())
    if filters and filters.has_client_feedback is not None:
        if filters.has_client_feedback:
            queryset = queryset.exclude(client_signoff_status="").order_by(
                "-client_signoff_at", "-created_at"
            )
        else:
            queryset = queryset.filter(client_signoff_status="")
    queryset = _apply_name_code_filters(
        queryset,
        retailer_name=filters.retailer_name if filters else None,
        state_code=filters.state_code if filters else None,
    )
    queryset = await _apply_ba_name_filter(
        queryset, info, filters.ambassador_name if filters else None
    )
    if filters:
        from utils.graphql.territory import recap_chains_q, recap_states_q

        st_q = recap_states_q(getattr(filters, "states", None))
        if st_q is not None:
            queryset = queryset.filter(st_q)
        ch_q = recap_chains_q(getattr(filters, "chains", None), is_custom=False)
        if ch_q is not None:
            queryset = queryset.filter(ch_q)
    from events.distributor_scope import recap_distributor_q, user_distributor_ids

    is_admin = await service.is_admin_request(info)
    dist_scope = (
        None
        if is_admin
        else await run_offthread(
            user_distributor_ids,
            getattr(getattr(info.context, "request", None), "user", None),
            tenant_id,
            is_admin=False,
        )
    )
    if dist_scope:
        queryset = queryset.filter(recap_distributor_q(dist_scope))
    return _apply_activation_bucket_filter(
        queryset,
        activation_bucket=filters.activation_bucket if filters else None,
        name_field="event__request__request_type__name",
    )


async def _custom_recaps_list_queryset(
    service: CustomRecapQueriesService,
    info: strawberry.Info,
    filters: CustomRecapFiltersInput | None,
    q: str | None,
) -> QuerySet | None:
    """Custom-recap twin of ``_legacy_recaps_list_queryset``."""
    tenant_id = await _enforce_client_tenant(
        service, info, _id_or_none(filters.tenant_id) if filters else None
    )
    if not tenant_id:
        return None
    approved = filters.approved if filters else None
    client_only = await _is_client_only_user(info)
    if client_only:
        approved = True
    queryset = service.get_ordered_queryset(
        tenant_id=tenant_id,
        event_id=_id_or_none(filters.event_id) if filters else None,
        event_type_id=_id_or_none(filters.event_type) if filters else None,
        rmm_asigned_id=_id_or_none(filters.rmm_asigned_id) if filters else None,
        custom_recap_template_id=(
            _id_or_none(filters.custom_recap_template_id) if filters else None
        ),
        ambassador_id=_id_or_none(filters.ambassador_id) if filters else None,
        retailer_id=_id_or_none(filters.retailer_id) if filters else None,
        location_id=_id_or_none(filters.location_id) if filters else None,
        state_id=_id_or_none(filters.state_id) if filters else None,
        event_date=filters.event_date if filters else None,
        start_date=filters.start_date if filters else None,
        end_date=filters.end_date if filters else None,
        event_address=filters.event_address if filters else None,
        approved=approved,
        edited=filters.edited if filters else None,
        q=q,
    )
    queryset = _apply_name_code_filters(
        queryset,
        retailer_name=filters.retailer_name if filters else None,
        state_code=filters.state_code if filters else None,
    )
    queryset = await _apply_ba_name_filter(
        queryset, info, filters.ambassador_name if filters else None
    )
    if filters:
        from utils.graphql.territory import recap_chains_q, recap_states_q

        st_q = recap_states_q(getattr(filters, "states", None))
        if st_q is not None:
            queryset = queryset.filter(st_q)
        ch_q = recap_chains_q(getattr(filters, "chains", None), is_custom=True)
        if ch_q is not None:
            queryset = queryset.filter(ch_q)
    from events.distributor_scope import recap_distributor_q, user_distributor_ids

    is_admin = await service.is_admin_request(info)
    dist_scope = (
        None
        if is_admin
        else await run_offthread(
            user_distributor_ids,
            getattr(getattr(info.context, "request", None), "user", None),
            tenant_id,
            is_admin=False,
        )
    )
    if dist_scope:
        queryset = queryset.filter(recap_distributor_q(dist_scope))
    # Custom list cards label by template name (same as FE
    # activationBucketForTypeName on customRecapTemplate.name).
    queryset = _apply_activation_bucket_filter(
        queryset,
        activation_bucket=filters.activation_bucket if filters else None,
        name_field="custom_recap_template__name",
    )
    if filters and filters.shared is not None and not client_only:
        queryset = queryset.filter(shared_at__isnull=not filters.shared)
    if client_only:
        queryset = queryset.filter(client_open_q())
    elif filters and filters.archived is not None:
        queryset = queryset.filter(archived_at__isnull=not filters.archived)
    if _is_needs_review(filters, client_only):
        queryset = queryset.filter(custom_filed_q())
    if filters and filters.needs_store_map and not client_only:
        queryset = queryset.filter(
            is_third_party=True, store_mapping_status="unmatched"
        )
    if filters and filters.has_client_feedback is not None:
        if filters.has_client_feedback:
            queryset = queryset.exclude(client_signoff_status="").order_by(
                "-client_signoff_at", "-created_at"
            )
        else:
            queryset = queryset.filter(client_signoff_status="")
    return queryset


def _recap_photos_count_annotation(*, exclude_paperwork: bool):
    """Correlated scalar Subquery counting visible image RecapFiles per Recap."""
    recap_photos_count_sq = (
        models.RecapFile.objects.filter(
            types.visible_photo_file_q("file", exclude_paperwork=exclude_paperwork),
            recap_id=OuterRef("pk"),
        )
        .order_by()
        .values("recap_id")
        .annotate(_cnt=Count("id"))
        .values("_cnt")[:1]
    )
    return Coalesce(
        Subquery(recap_photos_count_sq, output_field=IntegerField()),
        Value(0),
    )


def _custom_recap_photos_count_annotation(*, exclude_paperwork: bool):
    """Correlated scalar Subquery counting visible image CustomRecapFiles per CustomRecap."""
    custom_photos_count_sq = (
        models.CustomRecapFile.objects.filter(
            types.visible_photo_file_q("url", exclude_paperwork=exclude_paperwork),
            custom_recap_id=OuterRef("pk"),
        )
        .order_by()
        .values("custom_recap_id")
        .annotate(_cnt=Count("id"))
        .values("_cnt")[:1]
    )
    return Coalesce(
        Subquery(custom_photos_count_sq, output_field=IntegerField()),
        Value(0),
    )


@strawberry.type
class RecapQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recaps(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RecapFiltersInput | None = None,
    ) -> CountableConnection[types.Recap]:
        """Get all recaps using Relay pagination."""
        service = RecapQueriesService()
        await service.get_user(info)
        queryset = await _legacy_recaps_list_queryset(service, info, filters, q)
        if queryset is None:
            # Match the populated branch's ceiling so the empty page
            # validates `first` the same way.
            return await service.get_connection(
                first=first,
                after=after,
                last=last,
                before=before,
                max_limit=RECAPS_LIST_MAX_LIMIT,
                queryset=service.get_model().objects.none(),
            )
        recap_type_filter = getattr(filters, "recap_type", None) if filters else None
        from recaps.recap_types import normalize_recap_type

        filters_by_recap_type = normalize_recap_type(recap_type_filter) is not None
        needs_recap_type = filters_by_recap_type or _selection_might_request_node_field(
            info, "recapType"
        )
        # Keep totalCount free of the 7-table _recap_type CASE/iregex joins and
        # correlated file-count subqueries when recap_type isn't filtering.
        count_queryset = (
            None
            if filters_by_recap_type
            else queryset.select_related(None).prefetch_related(None)
        )
        if needs_recap_type:
            queryset = with_recap_type(queryset, recap_type_filter)
        client_only = await _is_client_only_user(info)
        # List cards only need hero + count + flat event labels.
        # Use a correlated scalar Subquery for `_recap_files_count` and
        # `_recap_photos_count` instead of a full-table `LEFT OUTER JOIN +
        # GROUP BY` so `queryset.count()` stays an index scan and file counts
        # only run on the <= 50 returned page rows.
        recap_files_count_sq = (
            models.RecapFile.objects.filter(recap_id=OuterRef("pk"))
            .order_by()
            .values("recap_id")
            .annotate(_cnt=Count("id"))
            .values("_cnt")[:1]
        )
        queryset = (
            queryset.prefetch_related(None)
            .select_related(
                "approved_by",
                "event",
                "event__timezone",
                "event__retailer",
                "event__retailer__location",
                "event__retailer__location__state",
                "event__location",
                "event__location__state",
                "event__state",
                "event__request",
                "event__request__retailer",
                "event__request__request_type",
                "ambassador",
                "ambassador__user",
                "retailer",
                "state",
            )
            .annotate(
                _recap_files_count=Coalesce(
                    Subquery(recap_files_count_sq, output_field=IntegerField()),
                    Value(0),
                ),
                _recap_photos_count=_recap_photos_count_annotation(
                    exclude_paperwork=client_only
                ),
            )
            .prefetch_related(
                Prefetch(
                    "recap_files",
                    queryset=models.RecapFile.objects.filter(
                        types.visible_photo_file_q("file")
                    )
                    .select_related("file_recap_category", "file_type")
                    .order_by("id"),
                ),
            )
        )
        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=RECAPS_LIST_MAX_LIMIT,
                count_queryset=count_queryset,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_type_counts(
        self,
        info: strawberry.Info,
        q: str | None = None,
        filters: CustomRecapFiltersInput | None = None,
    ) -> types.RecapTypeCounts:
        """Recap types for the Recaps list chips, with counts.

        Same filters as ``recaps`` + ``customRecaps`` (minus the type filter
        itself), so each chip's count is what the list shows when picked.
        Types the tenant's standing walk-up offers are listed even at 0.
        """
        legacy_service = RecapQueriesService()
        custom_service = CustomRecapQueriesService()
        await legacy_service.get_user(info)
        tenant_id = await _enforce_client_tenant(
            custom_service, info, _id_or_none(filters.tenant_id) if filters else None
        )
        if not tenant_id:
            return types.RecapTypeCounts(total=0, types=[])
        custom_qs = await _custom_recaps_list_queryset(
            custom_service, info, filters, q
        )
        # The list hides legacy rows under the "Map store" queue.
        legacy_qs = (
            None
            if filters and filters.needs_store_map
            else await _legacy_recaps_list_queryset(
                legacy_service, info, filters, q
            )
        )

        client_only = await _is_client_only_user(info)
        distributor_ids = await caller_distributor_ids(info, tenant_id)
        is_sidebar_badge_query = (
            not q
            and filters is not None
            and filters.approved is False
            and filters.archived is False
            and filters.needs_store_map is None
            and getattr(filters, "event_id", None) is None
            and getattr(filters, "retailer_id", None) is None
            and getattr(filters, "ambassador_id", None) is None
            and getattr(filters, "start_date", None) is None
            and getattr(filters, "end_date", None) is None
            and getattr(filters, "recap_type", None) is None
            and getattr(filters, "status", None) is None
            and getattr(filters, "event_type", None) is None
            and getattr(filters, "rmm_asigned_id", None) is None
            and getattr(filters, "custom_recap_template_id", None) is None
            and getattr(filters, "location_id", None) is None
            and getattr(filters, "state_id", None) is None
            and getattr(filters, "event_date", None) is None
            and getattr(filters, "event_address", None) is None
            and getattr(filters, "edited", None) is None
            and getattr(filters, "shared", None) is None
            and getattr(filters, "has_client_feedback", None) is None
            and getattr(filters, "retailer_name", None) is None
            and getattr(filters, "state_code", None) is None
            and getattr(filters, "ambassador_name", None) is None
            and getattr(filters, "activation_bucket", None) is None
            and not getattr(filters, "states", None)
            and not getattr(filters, "chains", None)
        )

        def _go() -> types.RecapTypeCounts:
            from utils.sidebar_counts_cache import cached_sidebar_value

            def _compute() -> types.RecapTypeCounts:
                counts = recap_type_counts(custom_qs)
                if legacy_qs is not None:
                    for key, n in recap_type_counts(legacy_qs).items():
                        counts[key] = counts.get(key, 0) + n
                offered = {
                    recap_type_for_name(name) or RECAP_TYPE_RETAIL
                    for name in EventType.objects.filter(
                        tenant_id=tenant_id,
                        checkin_selectable_for_tenants__id=tenant_id,
                    ).values_list("name", flat=True)
                }
                return types.RecapTypeCounts(
                    total=sum(counts.values()),
                    types=[
                        types.RecapTypeCount(key=key, label=label, count=counts.get(key, 0))
                        for key, label in RECAP_TYPES
                        if counts.get(key) or key in offered
                    ],
                )

            if is_sidebar_badge_query:
                return cached_sidebar_value(
                    (
                        "recaps_needs_review",
                        tenant_id,
                        "client" if client_only else "admin",
                        tuple(distributor_ids or ()),
                    ),
                    _compute,
                )
            return _compute()

        return await run_offthread(_go)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap(
        self, info: strawberry.Info, uuid: strawberry.ID
    ) -> types.Recap | None:
        """Get a single recap by UUID.

        We look up the recap and then verify the caller is authorized for the
        recap's tenant. Cross-tenant uuids return None instead of raising —
        keeps the resolver indistinguishable from a "not found" lookup so we
        don't leak the existence of cross-tenant records.
        """
        try:
            service = RecapQueriesService()
            user = await service.get_user(info)
            recap = await service.get_record_by_uuid(str(uuid))
            if recap is None:
                return None
            # Cross-tenant READ gate (follow-up to #708). The previous check
            # only fired for the "client" role-slug — which never matched a BA
            # and was unreliable for clients (unhydrated role FK in async
            # context) — so any authenticated user could read another tenant's
            # recap by uuid. Authorize authoritatively (admins any tenant,
            # everyone else only their own). The legacy Recap has NO direct
            # tenant FK — its tenant is reached via the event, which the
            # service queryset select_related's, so this read is async-safe.
            recap_event = getattr(recap, "event", None)
            await _assert_caller_authorized_to_read_recap_tenant(
                user,
                getattr(recap_event, "tenant_id", None),
                event_id=getattr(recap, "event_id", None),
                request=getattr(getattr(info, "context", None), "request", None),
            )
            # Client-only users never see unapproved drafts. Return None
            # rather than raising — same posture as the tenant mismatch
            # above, so we don't leak the existence of in-flight work.
            # Archived, or on a deleted request, is the same gate.
            if await _is_client_only_user(info) and not await run_offthread(
                client_can_open, recap
            ):
                return None
            return recap
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recaps(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: CustomRecapFiltersInput | None = None,
    ) -> CountableConnection[types.CustomRecap]:
        """Get custom recaps using Relay pagination.

        Client-role users are forced to their own tenant — same scoping
        pattern as the recaps resolver above.
        """
        service = CustomRecapQueriesService()
        await service.get_user(info)
        queryset = await _custom_recaps_list_queryset(service, info, filters, q)
        if queryset is None:
            return await service.get_connection(
                first=first,
                after=after,
                last=last,
                before=before,
                max_limit=RECAPS_LIST_MAX_LIMIT,
                queryset=service.get_model().objects.none(),
            )
        recap_type_filter = getattr(filters, "recap_type", None) if filters else None
        from recaps.recap_types import normalize_recap_type

        filters_by_recap_type = normalize_recap_type(recap_type_filter) is not None
        needs_recap_type = filters_by_recap_type or _selection_might_request_node_field(
            info, "recapType"
        )
        # Keep totalCount free of the 7-table _recap_type CASE/iregex joins and
        # correlated file-count subqueries when recap_type isn't filtering.
        count_queryset = (
            None
            if filters_by_recap_type
            else queryset.select_related(None).prefetch_related(None)
        )
        if needs_recap_type:
            queryset = with_recap_type(queryset, recap_type_filter)
        client_only = await _is_client_only_user(info)
        needs_cfv = _selection_requests_custom_field_values(info)
        needs_full_fields = needs_cfv and _selection_requests_node_field(
            info, "customField"
        )
        needs_samples = _selection_requests_node_field(
            info, "customRecapProductSample"
        )
        needs_sales = _selection_requests_node_field(
            info, "customRecapSalePerformance"
        )
        custom_files_count_sq = (
            models.CustomRecapFile.objects.filter(custom_recap_id=OuterRef("pk"))
            .order_by()
            .values("custom_recap_id")
            .annotate(_cnt=Count("id"))
            .values("_cnt")[:1]
        )
        photo_files = (
            models.CustomRecapFile.objects.filter(types.visible_photo_file_q("url"))
            .select_related("file_type", "file_recap_category")
            .order_by("id")
        )
        if _selection_might_request_node_field(
            info, "leadLast"
        ) or _selection_might_request_node_field(info, "heroImageUrl"):
            photo_files = with_feature_rank(photo_files)
        list_prefetches: list[object] = [
            Prefetch("custom_recap_files", queryset=photo_files),
        ]
        if needs_cfv:
            cfv_qs = (
                models.CustomFieldValue.objects.select_related(
                    "custom_field",
                    "custom_field__custom_field_type",
                    "custom_field__recap_section",
                )
                if needs_full_fields
                else models.CustomFieldValue.objects.select_related(
                    "custom_field"
                ).only(
                    "id",
                    "custom_recap_id",
                    "custom_field_id",
                    "value",
                    "custom_field__id",
                    "custom_field__name",
                )
            )
            list_prefetches.insert(0, Prefetch("custom_field_value", queryset=cfv_qs))
        if needs_full_fields:
            list_prefetches.append(
                Prefetch(
                    "custom_recap_template__custom_field",
                    queryset=models.CustomField.objects.select_related(
                        "custom_field_type",
                        "recap_section",
                    ).order_by(
                        "recap_section__order", "recap_section_id", "order", "id"
                    ),
                )
            )
        if needs_samples:
            list_prefetches.append(
                Prefetch(
                    "custom_recap_product_sample",
                    queryset=models.CustomRecapProductSample.objects.select_related(
                        "product"
                    ),
                )
            )
        if needs_sales:
            list_prefetches.append(
                Prefetch(
                    "custom_recap_sale_performance",
                    queryset=models.CustomRecapSalePerformance.objects.select_related(
                        "product",
                        "type_of_good",
                    ),
                )
            )

        queryset = (
            queryset.prefetch_related(None)
            .select_related(
                "approved_by",
                "event",
                "event__event_type",
                "event__timezone",
                "event__retailer",
                "event__retailer__location",
                "event__retailer__location__state",
                "event__location",
                "event__location__state",
                "event__state",
                "event__request",
                "event__request__retailer",
                "ambassador",
                "ambassador__user",
                "retailer",
                "state",
                "custom_recap_template",
                "custom_recap_template__event_type",
            )
            .annotate(
                _custom_recap_files_count=Coalesce(
                    Subquery(custom_files_count_sq, output_field=IntegerField()),
                    Value(0),
                ),
                _custom_recap_photos_count=_custom_recap_photos_count_annotation(
                    exclude_paperwork=client_only
                ),
            )
            .prefetch_related(*list_prefetches)
        )
        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=RECAPS_LIST_MAX_LIMIT,
                count_queryset=count_queryset,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.CustomRecap | None:
        """Get a single custom recap by id or UUID.

        The caller only gets the record back if they're authorized for its
        tenant. Cross-tenant lookups silently return None (matches "not found"
        so we don't leak the existence of other-tenant records).
        """
        try:
            service = CustomRecapQueriesService()
            user = await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            if record is None:
                return None
            # Cross-tenant READ gate (follow-up to #708) — same fix as the
            # legacy `recap` resolver above. The old "client" role-slug check
            # never matched a BA and was unreliable for clients, leaving this
            # by-id/uuid accessor open cross-tenant. CustomRecap carries a
            # direct tenant FK.
            await _assert_caller_authorized_to_read_recap_tenant(
                user,
                getattr(record, "tenant_id", None),
                event_id=getattr(record, "event_id", None),
                request=getattr(getattr(info, "context", None), "request", None),
            )
            # Hide unapproved drafts from client-only users — same
            # posture as the legacy Recap resolver above. Archived, or
            # on a deleted request, is the same gate.
            if await _is_client_only_user(info) and not await run_offthread(
                client_can_open, record
            ):
                return None
            return record
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def type_of_goods(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: TypeOfGoodFiltersInput | None = None,
    ) -> CountableConnection[types.TypeOfGood]:
        """List TypeOfGood records."""
        service = TypeOfGoodQueriesService()
        await service.get_user(info)
        resolved_tenant_id = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=resolved_tenant_id)
        )

        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def type_of_good(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.TypeOfGood | None:
        """Return a single TypeOfGood."""
        try:
            service = TypeOfGoodQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def file_recap_categories(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: FileRecapCategoryFiltersInput | None = None,
    ) -> CountableConnection[types.FileRecapCategory]:
        """List FileRecapCategory records."""
        service = FileRecapCategoryQueriesService()
        await service.get_user(info)
        tenant_id: int | None = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id
            else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=tenant_id)
        )

        return await service.get_connection(
            q=q,
            tenant_id=tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def file_recap_category(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.FileRecapCategory | None:
        """Return a single FileRecapCategory."""
        try:
            service = FileRecapCategoryQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_template(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
        tenant_id: strawberry.ID | None = None,
        event_type_id: strawberry.ID | None = None,
    ) -> types.CustomRecapTemplate | None:
        """Return a single CustomRecapTemplate — tenant-scoped.

        Same leak surface as `customRecapTemplates`: the recap form can
        load a single template by event_type/tenant, and without scoping a
        cross-tenant lookup would hand back another client's template
        (wrong fields rendered). We resolve the active tenant the same way
        as the list resolver and verify the returned record belongs to it,
        returning None on a tenant mismatch — same "indistinguishable from
        not-found" posture as the single `recap`/`customRecap` resolvers,
        so we never leak the existence of another tenant's template.
        """
        from events.queries import EventQueriesService, user_on_tenant

        try:
            service = CustomRecapTemplateQueriesService()
            await service.get_user(info)
            explicit_tenant_id = (
                tenant_id if tenant_id not in (None, "") else None
            )
            resolved_event_type_id = (
                resolve_id_to_int(event_type_id)
                if event_type_id not in (None, "")
                else None
            )

            resolved_tenant_id: int | None = None
            try:
                resolved_tenant_id = (
                    await EventQueriesService().resolve_tenant_id(
                        info,
                        tenant_id=explicit_tenant_id,
                    )
                )
            except GraphQLError:
                resolved_tenant_id = None

            record: Any = await service.get_record(
                id=resolve_id_to_int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
                tenant_id=resolved_tenant_id,
                event_type_id=resolved_event_type_id,
            )
            if record is None:
                return None
            # Defence in depth: when a tenant is in scope, a record from a
            # different tenant (e.g. fetched by raw id/uuid) is treated as
            # not found. With no tenant in scope only Ignite staff may read
            # any brand's; everyone else needs a tie to the template's brand.
            if resolved_tenant_id:
                return record if record.tenant_id == resolved_tenant_id else None
            user = await service.get_user(info)
            if await service.is_admin_request(info, user=user) or (
                await sync_to_async(user_on_tenant)(user.pk, record.tenant_id)
            ):
                return record
            return None
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_templates(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        filters: CustomRecapTemplateFiltersInput | None = None,
    ) -> CountableConnection[types.CustomRecapTemplate]:
        """Return CustomRecapTemplate records — STRICTLY tenant-scoped.

        This is what the recap-build form reads to pick the ACTIVE custom
        recap template for the tenant (the "NEW RECAP" form / Connecteam
        importer auto-populate from it). The template DEFINES which fields
        the form renders, so a cross-tenant leak here means the form draws
        the WRONG client's template — e.g. Girl Beer's form rendering
        Liquid Death's fields (the live bug Kyle hit).

        The old resolver passed `filters.tenant_id` straight through and
        applied NO tenant scoping when it was absent, so for an
        unrestricted role (staff / superuser / spark-admin) an empty
        tenant filter returned EVERY tenant's templates — and the frontend
        was the only thing keeping the picker on the active tenant, a
        guard that re-broke (same class as the #343 events leak).

        Fix mirrors `recapEventOptions`: resolve the active tenant on the
        SERVER (staff pass their selected dashboard tenant via
        `filters.tenant_id`; a client/tenant user resolves to their own
        membership tenant even with no filter) and return an EMPTY page
        when NO tenant is in scope, rather than every tenant's templates.
        The picker can no longer load another client's template no matter
        what the client sends.
        """
        from events.queries import EventQueriesService

        service = CustomRecapTemplateQueriesService()
        await service.get_user(info)

        explicit_tenant_id = (
            filters.tenant_id
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        resolved_event_type_id = (
            resolve_id_to_int(filters.event_type_id)
            if filters and filters.event_type_id not in (None, "")
            else None
        )

        # Resolve the active tenant exactly like the recap event picker:
        # staff/spark-admin acting inside a tenant pass it explicitly and
        # bypass the membership check; tenant users resolve to their own
        # membership; unrestricted roles with NO explicit tenant resolve
        # to None (the hard stop below).
        resolved_tenant_id: int | None = None
        try:
            resolved_tenant_id = await EventQueriesService().resolve_tenant_id(
                info,
                tenant_id=explicit_tenant_id,
            )
        except GraphQLError:
            resolved_tenant_id = None

        # Hard stop: a template picker without a tenant in scope returns
        # nothing — never every tenant's templates. This is the line that
        # stops the recap form from ever loading another client's
        # template fields.
        if not resolved_tenant_id:
            empty = service.get_model().objects.none()
            return await service.get_connection(
                tenant_id=None,
                event_type_id=resolved_event_type_id,
                first=first,
                after=after,
                last=last,
                before=before,
                queryset=empty,
            )

        queryset = service.get_ordered_queryset(
            tenant_id=resolved_tenant_id,
            event_type_id=resolved_event_type_id,
        )
        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            event_type_id=resolved_event_type_id,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_field_types(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.CustomRecapFieldType]:
        """List CustomRecapFieldType records."""
        service = CustomRecapFieldTypeQueriesService()
        await service.get_user(info)
        queryset = service.get_ordered_queryset(q=q)

        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_field_type(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.CustomRecapFieldType | None:
        """Return a single CustomRecapFieldType."""
        try:
            service = CustomRecapFieldTypeQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return record
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def connecteam_import_job(
        self,
        info: strawberry.Info,
        job_id: str,
    ) -> types.ConnecteamImportJob | None:
        """Poll an async Connecteam PDF import."""
        from recaps.mutation_parts.connecteam import read_connecteam_job

        payload = await run_offthread(read_connecteam_job, (job_id or "").strip())
        if not payload:
            return None
        recap = None
        recap_id = payload.get("custom_recap_id")
        if recap_id:
            recap = await run_offthread(
                lambda: models.CustomRecap.objects.filter(id=recap_id).first()
            )
        if recap is not None and await _if_callers_brand(info, recap) is None:
            return None
        return types.ConnecteamImportJob(
            job_id=job_id,
            status=str(payload.get("status") or "pending"),
            message=payload.get("message"),
            custom_recap=recap,
            matched_count=int(payload.get("matched_count") or 0),
            unmatched_count=int(payload.get("unmatched_count") or 0),
            images_attached=int(payload.get("images_attached") or 0),
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_sections(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> CountableConnection[types.RecapSection]:
        """List RecapSection records."""
        service = RecapSectionQueriesService()
        await service.get_user(info)
        resolved_tenant_id = (
            resolve_id_to_int(tenant_id) if tenant_id not in (None, "") else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=resolved_tenant_id)
        )

        return await service.get_connection(
            q=q,
            tenant_id=resolved_tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_section(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.RecapSection | None:
        """Return a single RecapSection."""
        try:
            service = RecapSectionQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def executive_summary(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        window_days: int = 7,
    ) -> types.ExecutiveSummaryType | None:
        """Top-line tenant rollup for the dashboard "Pace" widget.

        Ignite staff get every filed recap. Anyone else gets approved recaps
        that count toward totals, by event date, and no ambassador list; a
        distributor login only its own events, and an ambassador nothing.

        Same aggregator the weekly executive-summary email uses
        (`digest.exec_services.build_executive_summary`). Live query
        means kyle can refresh mid-week and see the delta without
        waiting for Monday's email.

        Returns null when no tenant is in scope — the caller should
        either pass `tenantId` explicitly or rely on the implicit
        tenant from their session (TODO: wire tenant context once
        we have it on `info.context`).
        """
        from tenants.models import Tenant
        from digest.exec_services import build_executive_summary

        if tenant_id in (None, ""):
            return None
        try:
            resolved_id = resolve_id_to_int(tenant_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid tenant id.")

        # A brand's numbers go only to Ignite staff and that brand's own
        # users. Being logged in is not enough.
        from events.staffing_board import _accessible_tenants

        is_admin, allowed = await _accessible_tenants(info.context.request.user)
        if not is_admin and resolved_id not in (allowed or set()):
            raise GraphQLError("Not allowed for this tenant.")

        from events.distributor_scope import user_distributor_ids
        from recaps.report_types import _CampaignReportService

        if not is_admin and await _CampaignReportService().is_ambassador_caller(info):
            return None
        user = info.context.request.user
        days = max(1, min(int(window_days or 7), 365))

        def _build() -> types.ExecutiveSummaryType | None:
            try:
                tenant = Tenant.objects.get(pk=resolved_id)
            except Tenant.DoesNotExist:
                return None
            summary = build_executive_summary(
                tenant,
                window_days=days,
                approved_only=not is_admin,
                distributor_ids=user_distributor_ids(user, resolved_id, is_admin=is_admin),
            )
            return types.ExecutiveSummaryType(
                tenant_id=strawberry.ID(str(summary.tenant_id)),
                tenant_name=summary.tenant_name,
                period_label=summary.period_label,
                recap_count=summary.recap_count,
                consumer_reach=summary.consumer_reach,
                samples_distributed=summary.samples_distributed,
                top_stores=[
                    types.ExecutiveSummaryRow(
                        label=r.label,
                        primary_metric=r.primary_metric,
                        secondary_metric=r.secondary_metric,
                    )
                    for r in summary.top_stores
                ],
                top_bas=[
                    types.ExecutiveSummaryRow(
                        label=r.label,
                        primary_metric=r.primary_metric,
                        secondary_metric=r.secondary_metric,
                    )
                    for r in summary.top_bas
                ],
                recap_count_delta=summary.recap_count_delta,
                consumer_reach_delta=summary.consumer_reach_delta,
                recap_count_delta_chip=summary.delta_chip("recaps"),
                consumer_reach_delta_chip=summary.delta_chip("reach"),
                note=summary.note,
            )

        return await run_offthread(_build)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def missing_recap_events(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        lookback_days: int = 30,
    ) -> List[types.MissingRecapEventType]:
        """Events that already wrapped (end_time < now) but have no
        *filed* recap. An empty clock-out stub does not count — those
        events still belong on /recaps/missing. Drives the admin page
        for "what does my team still owe me?"

        `lookback_days` caps how far back we go so the query stays
        cheap on long-running tenants. Default 30 days; bump for
        quarterly audits. Hard ceiling of 365 days to keep the
        select sane.

        Returns one row per Event, with all assigned BAs in
        `assigned_ambassadors` so the UI can offer a per-row
        "Nudge BA" / "File for them" action without an N+1 round
        trip per ambassador.
        """
        from django.utils import timezone

        days = max(1, min(int(lookback_days or 30), 365))
        now = timezone.now()

        resolved_tenant_id: int | None = None
        if tenant_id not in (None, ""):
            try:
                resolved_tenant_id = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid tenant id.")

        # Only Ignite staff may read across brands. Anyone else is held to
        # the brands they belong to: no tenant id means "my brands", never
        # "every brand", and another brand's id is refused.
        from events.staffing_board import _accessible_tenants

        is_admin, allowed = await _accessible_tenants(info.context.request.user)
        allowed_ids = None if is_admin else (allowed or set())
        if (
            allowed_ids is not None
            and resolved_tenant_id is not None
            and resolved_tenant_id not in allowed_ids
        ):
            raise GraphQLError("Not allowed for this tenant.")
        if not is_admin:
            # Which ambassadors still owe a recap is an internal queue.
            return []

        def _fetch() -> List[types.MissingRecapEventType]:
            from events.missing_recaps_gate import (
                missing_recaps_disabled_for_tenant_id,
            )
            from recaps.filed import missing_recap_events_queryset

            if missing_recaps_disabled_for_tenant_id(resolved_tenant_id):
                return []

            # One definition of "recap due", shared with the sidebar badge
            # that links here (events.admin_payloads): wrapped scheduled
            # events and walk-ins, neither recap family filed (an empty
            # clock-out stub does not count), soft-deleted requests out.
            qs = (
                missing_recap_events_queryset(
                    now=now,
                    lookback_days=days,
                    tenant_id=resolved_tenant_id,
                )
                .select_related(
                    "retailer",
                    "state",
                    "tenant",
                    "request",
                )
                .annotate(wrapped_at=Coalesce("end_time", "last_punch"))
                .order_by("-wrapped_at")
            )
            if resolved_tenant_id is not None:
                qs = qs.filter(tenant_id=resolved_tenant_id)

            # Prefetch ambassador assignments so the per-event loop
            # below doesn't do N+1. Event → AmbassadorEvent reverse
            # accessor is `ambassadors_events` (note: plural at the
            # start) — `ambassador_events` was a typo that crashed
            # the /recaps/missing page with a prefetch_related error.
            qs = qs.prefetch_related(
                "ambassadors_events__ambassador__user",
            )

            events = list(qs[:200])  # safety cap — UI paginates client-side
            # Ambassadors staff dismissed on an event that still owes a
            # recap from somebody else are left off its row. One query.
            from recaps.dismissals import DismissedLookup

            dismissed = DismissedLookup(ev.id for ev in events)

            # Walk-up attach chips are staff-only (mutations refuse non-
            # staff). Bound matching to request ids already on this page
            # and batch-precompute filed ids inside walkin_link — never
            # run the full CLI matcher for every report read.
            suggest_by_request_uuid: dict[str, types.SuggestedWalkupAttachType] = {}
            if is_admin and events:
                from events.walkin_link import safe_attach_suggestions_for_tenant
                from tenants.models import Tenant as TenantModel

                by_tenant: dict[int, set[int]] = {}
                for ev in events:
                    tid = getattr(ev, "tenant_id", None)
                    rid = getattr(ev, "request_id", None)
                    if tid is None or rid is None:
                        continue
                    by_tenant.setdefault(int(tid), set()).add(int(rid))
                for tid, request_ids in by_tenant.items():
                    tenant_obj = (
                        TenantModel.objects.filter(pk=tid)
                        .only("id", "slug", "request_url_name")
                        .first()
                    )
                    if tenant_obj is None:
                        continue
                    for sug in safe_attach_suggestions_for_tenant(
                        tenant_obj,
                        days_back=days,
                        only_request_ids=request_ids,
                    ):
                        suggest_by_request_uuid[sug.request_uuid] = (
                            types.SuggestedWalkupAttachType(
                                orphan_event_uuid=strawberry.ID(
                                    sug.orphan_event_uuid
                                ),
                                orphan_event_name=sug.orphan_event_name,
                                orphan_address=sug.orphan_address,
                                request_uuid=strawberry.ID(sug.request_uuid),
                                confidence="safe",
                            )
                        )

            from datetime import date as _date, datetime as _datetime, timezone as _dt_tz

            rows: List[types.MissingRecapEventType] = []
            for ev in events:
                hours_overdue: int | None = None
                end = (
                    getattr(ev, "end_time", None)
                    or getattr(ev, "start_time", None)
                    or getattr(ev, "last_punch", None)
                    or getattr(ev, "date", None)
                )
                if end:
                    if isinstance(end, _datetime):
                        if timezone.is_naive(end):
                            end = timezone.make_aware(end, _dt_tz.utc)
                        if (
                            not getattr(ev, "end_time", None)
                            and not getattr(ev, "start_time", None)
                            and not getattr(ev, "last_punch", None)
                            and end.hour == 0
                            and end.minute == 0
                            and end.second == 0
                        ):
                            end = end.replace(hour=23, minute=59, second=59)
                    elif isinstance(end, _date):
                        end = _datetime(
                            end.year,
                            end.month,
                            end.day,
                            23,
                            59,
                            59,
                            tzinfo=_dt_tz.utc,
                        )
                    else:
                        end = None
                if end:
                    delta = now - end
                    hours_overdue = max(0, int(delta.total_seconds() // 3600))

                ambassadors: List[types.MissingRecapAmbassadorInfo] = []
                for ae in ev.ambassadors_events.all():
                    if dismissed.covers(ev.id, ae.ambassador_id):
                        continue
                    amb = getattr(ae, "ambassador", None)
                    user = getattr(amb, "user", None) if amb else None
                    name = _missing_recap_ba_name(user)
                    nudged_at = getattr(ae, "recap_nudge_sent_at", None)
                    ambassadors.append(
                        types.MissingRecapAmbassadorInfo(
                            ambassador_event_uuid=strawberry.ID(str(ae.uuid)),
                            ambassador_uuid=strawberry.ID(
                                str(getattr(amb, "uuid", "")) if amb else ""
                            ),
                            name=name,
                            email=getattr(user, "email", None) if user else None,
                            is_approved=bool(getattr(ae, "is_approved", False)),
                            last_nudged_at=(
                                nudged_at.isoformat() if nudged_at else None
                            ),
                            # Cron + admin nudge mutation both push via Expo.
                            last_nudge_channel="push" if nudged_at else None,
                        )
                    )

                venue = (
                    getattr(ev, "name", None)
                    or getattr(getattr(ev, "retailer", None), "name", None)
                )
                state_code = getattr(getattr(ev, "state", None), "code", None)
                req_uuid = getattr(getattr(ev, "request", None), "uuid", None)
                suggested = (
                    suggest_by_request_uuid.get(str(req_uuid))
                    if req_uuid
                    else None
                )

                rows.append(
                    types.MissingRecapEventType(
                        event_uuid=strawberry.ID(str(ev.uuid)),
                        event_name=venue or "(shift)",
                        venue=venue,
                        address=getattr(ev, "address", None),
                        state_code=state_code,
                        date=(
                            ev.date.isoformat() if getattr(ev, "date", None) else None
                        ),
                        start_time=(
                            ev.start_time.isoformat()
                            if getattr(ev, "start_time", None)
                            else None
                        ),
                        end_time=(
                            ev.end_time.isoformat()
                            if getattr(ev, "end_time", None)
                            else None
                        ),
                        hours_overdue=hours_overdue,
                        request_uuid=(
                            strawberry.ID(str(req_uuid)) if req_uuid else None
                        ),
                        assigned_ambassadors=ambassadors,
                        suggested_walkup_attach=suggested,
                    )
                )
            return rows

        return await run_offthread(_fetch)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def dismissed_missing_recaps(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        lookback_days: int = 30,
    ) -> List[types.DismissedMissingRecapType]:
        """Missing Recaps rows staff dismissed as owing no recap, newest
        first — the "Dismissed" tab, where a row can be restored.

        Ignite staff only: a brand user or an ambassador is refused. The
        window matches the Missing Recaps one (shifts that wrapped in the
        last ``lookback_days``; a walk-in with no end time is placed by
        when it was dismissed).
        """
        from datetime import timedelta

        from django.utils import timezone

        from events.staffing_board import _accessible_tenants

        is_admin, _allowed = await _accessible_tenants(info.context.request.user)
        if not is_admin:
            raise GraphQLError("Only Ignite staff can see dismissed recaps.")

        resolved_tenant_id: int | None = None
        if tenant_id not in (None, ""):
            try:
                resolved_tenant_id = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid tenant id.")

        days = max(1, min(int(lookback_days or 30), 365))
        cutoff = timezone.now() - timedelta(days=days)

        def _fetch() -> List[types.DismissedMissingRecapType]:
            from django.db.models import Exists, OuterRef

            from recaps.dismissals import active_dismissals, reason_label

            qs = (
                active_dismissals()
                .select_related(
                    "event",
                    "event__retailer",
                    "event__state",
                    "ambassador__user",
                    "dismissed_by",
                )
                .filter(
                    Q(event__end_time__gte=cutoff)
                    | Q(event__end_time__isnull=True, dismissed_at__gte=cutoff)
                )
                .annotate(
                    _filed=Exists(
                        models.Recap.objects.filter(
                            event_id=OuterRef("event_id")
                        ).filter(legacy_filed_q())
                    )
                    | Exists(
                        models.CustomRecap.objects.filter(
                            event_id=OuterRef("event_id")
                        ).filter(custom_filed_q())
                    )
                )
                .order_by("-dismissed_at")
            )
            if resolved_tenant_id is not None:
                qs = qs.filter(tenant_id=resolved_tenant_id)

            rows: List[types.DismissedMissingRecapType] = []
            for d in qs[:300]:
                ev = d.event
                amb = d.ambassador
                user = getattr(amb, "user", None) if amb else None
                venue = getattr(ev, "name", None) or getattr(
                    getattr(ev, "retailer", None), "name", None
                )
                rows.append(
                    types.DismissedMissingRecapType(
                        dismissal_uuid=strawberry.ID(str(d.uuid)),
                        event_uuid=strawberry.ID(str(ev.uuid)),
                        event_name=venue or "(shift)",
                        address=getattr(ev, "address", None),
                        state_code=getattr(
                            getattr(ev, "state", None), "code", None
                        ),
                        date=(
                            ev.date.isoformat() if getattr(ev, "date", None) else None
                        ),
                        end_time=(
                            ev.end_time.isoformat()
                            if getattr(ev, "end_time", None)
                            else None
                        ),
                        ambassador_uuid=(
                            strawberry.ID(str(amb.uuid)) if amb else None
                        ),
                        ambassador_name=(
                            _missing_recap_ba_name(user) if amb else None
                        ),
                        ambassador_email=(
                            getattr(user, "email", None) if user else None
                        ),
                        reason=d.reason,
                        reason_label=reason_label(d.reason),
                        note=d.note or "",
                        dismissed_by_name=_missing_recap_ba_name(
                            d.dismissed_by, unnamed="(removed user)"
                        ),
                        dismissed_at=d.dismissed_at.isoformat(),
                        recap_filed=bool(getattr(d, "_filed", False)),
                    )
                )
            return rows

        return await run_offthread(_fetch)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_event_options(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID | None = None,
        tenant_uuid: strawberry.ID | None = None,
        q: str | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[event_types.Event]:
        """Events selectable when FILING A RECAP — STRICTLY tenant-scoped.

        This is the picker behind "NEW RECAP → Tell us how it went →
        search events". Unlike the general `events` query (which is an
        all-tenants admin surface and intentionally returns every
        tenant's events for Ignite staff), this resolver is dedicated to
        the recap-build form and MUST NEVER surface another client's
        events: you can only file a recap against an event in the tenant
        you're currently acting in.

        The general `events` resolver leaks cross-tenant rows for
        unrestricted roles (staff / superuser / spark-admin) whenever the
        caller omits a tenant filter — the old picker relied on the
        client always passing `filters.tenantId`, a frontend-only guard
        (#343) that re-broke here. This resolver closes that hole on the
        server: it resolves the active tenant and refuses to return
        anything unless one is in scope, so no client mistake can ever
        leak another brand's events into the recap picker.

        Tenant resolution mirrors the other *Client resolvers:
          - staff/spark-admin acting inside a tenant pass `tenantId`
            (their currently-selected dashboard tenant) → scoped to it,
            no membership check (same staff-bypass as PR #531);
          - a client/tenant user resolves to their own membership tenant
            even if they pass nothing;
          - if NO tenant can be resolved we return an EMPTY page rather
            than every tenant's events.
        """
        from events.queries import EventQueriesService, caller_event_scope

        service = EventQueriesService()
        resolved_tenant_id: int | None = None
        try:
            resolved_tenant_id = await service.resolve_tenant_id(
                info,
                tenant_id=tenant_id,
                tenant_uuid=tenant_uuid,
            )
        except GraphQLError:
            resolved_tenant_id = None

        # Hard stop: a recap picker without a tenant in scope returns
        # nothing. This is the line that makes cross-tenant leakage
        # impossible regardless of what the client passes.
        if not resolved_tenant_id:
            empty = service.get_model().objects.none()
            return await connection_from_queryset_async(
                empty,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=30,
                max_limit=500,
            )

        queryset = service.get_ordered_queryset(
            tenant_id=resolved_tenant_id, q=q
        ).order_by("-date").distinct()
        scope = await caller_event_scope(info, resolved_tenant_id)
        if scope is not None:
            queryset = queryset.filter(scope)

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
            default_limit=30,
            max_limit=500,
        )


@strawberry.type
class RecapMobileQueries:
    @strawberry.field(
        permission_classes=[StrictIsAuthenticated],
        description="Recaps scoped to the authenticated ambassador (mobile).",
    )
    async def recaps_mobile(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: RecapFiltersInput | None = None,
    ) -> CountableConnection[types.Recap]:
        """Get recaps for the logged ambassador using Relay pagination."""
        service = RecapQueriesService()
        user = await service.get_user(info)

        tenant_id: int | None = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        event_id: int | None = (
            resolve_id_to_int(filters.event_id)
            if filters and filters.event_id
            else None
        )
        event_type_id: int | None = (
            resolve_id_to_int(filters.event_type)
            if filters and filters.event_type
            else None
        )
        rmm_asigned_id: int | None = (
            resolve_id_to_int(filters.rmm_asigned_id)
            if filters and filters.rmm_asigned_id
            else None
        )
        ambassador_id: int | None = (
            resolve_id_to_int(filters.ambassador_id)
            if filters and filters.ambassador_id
            else None
        )
        retailer_id: int | None = (
            resolve_id_to_int(filters.retailer_id)
            if filters and filters.retailer_id
            else None
        )
        location_id: int | None = (
            resolve_id_to_int(filters.location_id)
            if filters and filters.location_id
            else None
        )
        state_id: int | None = (
            resolve_id_to_int(filters.state_id)
            if filters and filters.state_id
            else None
        )
        event_date = filters.event_date if filters else None
        start_date = filters.start_date if filters else None
        end_date = filters.end_date if filters else None
        event_address = filters.event_address if filters else None
        approved = filters.approved if filters else None
        queryset = service.get_ambassador_queryset(
            user=user,
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            q=q,
        )
        if filters and filters.edited is not None:
            queryset = queryset.filter(updated_by__isnull=not filters.edited)

        return await service.get_connection(
            tenant_id=tenant_id,
            event_id=event_id,
            event_type_id=event_type_id,
            rmm_asigned_id=rmm_asigned_id,
            ambassador_id=ambassador_id,
            retailer_id=retailer_id,
            location_id=location_id,
            state_id=state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(
        permission_classes=[StrictIsAuthenticated],
        description="Single recap scoped to the authenticated ambassador (mobile).",
    )
    async def recap_mobile(
        self,
        info: strawberry.Info,
        uuid: strawberry.ID,
    ) -> types.Recap | None:
        """Get a single recap for the logged ambassador by UUID."""
        try:
            service = RecapQueriesService()
            user = await service.get_user(info)
            recap = await service.get_ambassador_record_by_uuid(
                user=user, uuid=str(uuid)
            )
            return recap
        except GraphQLError:
            return None

    @strawberry.field(
        permission_classes=[StrictIsAuthenticated],
        description="Custom recaps scoped to the authenticated ambassador (mobile).",
    )
    async def custom_recaps_mobile(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: CustomRecapFiltersInput | None = None,
    ) -> CountableConnection[types.CustomRecap]:
        """Get custom recaps for logged ambassador using Relay pagination."""
        service = CustomRecapQueriesService()
        user = await service.get_user(info)

        resolved_tenant_id = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        resolved_event_id = (
            resolve_id_to_int(filters.event_id)
            if filters and filters.event_id not in (None, "")
            else None
        )
        resolved_event_type_id = (
            resolve_id_to_int(filters.event_type)
            if filters and filters.event_type not in (None, "")
            else None
        )
        resolved_rmm_asigned_id = (
            resolve_id_to_int(filters.rmm_asigned_id)
            if filters and filters.rmm_asigned_id not in (None, "")
            else None
        )
        resolved_custom_recap_template_id = (
            resolve_id_to_int(filters.custom_recap_template_id)
            if filters and filters.custom_recap_template_id not in (None, "")
            else None
        )
        # Mobile endpoint is always scoped to authenticated ambassador user.
        resolved_ambassador_id = None
        resolved_retailer_id = (
            resolve_id_to_int(filters.retailer_id)
            if filters and filters.retailer_id not in (None, "")
            else None
        )
        resolved_location_id = (
            resolve_id_to_int(filters.location_id)
            if filters and filters.location_id not in (None, "")
            else None
        )
        resolved_state_id = (
            resolve_id_to_int(filters.state_id)
            if filters and filters.state_id not in (None, "")
            else None
        )
        event_date = filters.event_date if filters else None
        start_date = filters.start_date if filters else None
        end_date = filters.end_date if filters else None
        event_address = filters.event_address if filters else None
        approved = filters.approved if filters else None
        edited = filters.edited if filters else None

        queryset = service.get_ambassador_queryset(
            user=user,
            tenant_id=resolved_tenant_id,
            event_id=resolved_event_id,
            event_type_id=resolved_event_type_id,
            rmm_asigned_id=resolved_rmm_asigned_id,
            custom_recap_template_id=resolved_custom_recap_template_id,
            ambassador_id=resolved_ambassador_id,
            retailer_id=resolved_retailer_id,
            location_id=resolved_location_id,
            state_id=resolved_state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            edited=edited,
            q=q,
        )

        return await service.get_connection(
            tenant_id=resolved_tenant_id,
            event_id=resolved_event_id,
            event_type_id=resolved_event_type_id,
            rmm_asigned_id=resolved_rmm_asigned_id,
            custom_recap_template_id=resolved_custom_recap_template_id,
            ambassador_id=resolved_ambassador_id,
            retailer_id=resolved_retailer_id,
            location_id=resolved_location_id,
            state_id=resolved_state_id,
            event_date=event_date,
            start_date=start_date,
            end_date=end_date,
            event_address=event_address,
            approved=approved,
            edited=edited,
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(
        permission_classes=[StrictIsAuthenticated],
        description="Single custom recap scoped to the authenticated ambassador (mobile).",
    )
    async def custom_recap_mobile(
        self,
        info: strawberry.Info,
        uuid: strawberry.ID,
    ) -> types.CustomRecap | None:
        """Get a single custom recap for logged ambassador by UUID."""
        try:
            service = CustomRecapQueriesService()
            user = await service.get_user(info)
            recap = await service.get_ambassador_record_by_uuid(
                user=user, uuid=str(uuid)
            )
            return recap
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def type_of_goods(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: TypeOfGoodFiltersInput | None = None,
    ) -> CountableConnection[types.TypeOfGood]:
        """List TypeOfGood records (mobile)."""
        service = TypeOfGoodQueriesService()
        await service.get_user(info)
        resolved_tenant_id = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id not in (None, "")
            else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=resolved_tenant_id)
        )

        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def type_of_good(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.TypeOfGood | None:
        """Return a single TypeOfGood (mobile)."""
        try:
            service = TypeOfGoodQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def file_recap_categories(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        filters: FileRecapCategoryFiltersInput | None = None,
    ) -> CountableConnection[types.FileRecapCategory]:
        """List FileRecapCategory records (mobile)."""
        service = FileRecapCategoryQueriesService()
        await service.get_user(info)
        tenant_id: int | None = (
            resolve_id_to_int(filters.tenant_id)
            if filters and filters.tenant_id
            else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=tenant_id)
        )

        return await service.get_connection(
            q=q,
            tenant_id=tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def file_recap_category(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.FileRecapCategory | None:
        """Return a single FileRecapCategory (mobile)."""
        try:
            service = FileRecapCategoryQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_field_types(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
    ) -> CountableConnection[types.CustomRecapFieldType]:
        """List CustomRecapFieldType records (mobile)."""
        service = CustomRecapFieldTypeQueriesService()
        await service.get_user(info)
        queryset = service.get_ordered_queryset(q=q)

        return await service.get_connection(
            q=q,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def custom_recap_field_type(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.CustomRecapFieldType | None:
        """Return a single CustomRecapFieldType (mobile)."""
        try:
            service = CustomRecapFieldTypeQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return record
        except GraphQLError:
            return None

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_sections(
        self,
        info: strawberry.Info,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
        q: str | None = None,
        tenant_id: strawberry.ID | None = None,
    ) -> CountableConnection[types.RecapSection]:
        """List RecapSection records (mobile)."""
        service = RecapSectionQueriesService()
        await service.get_user(info)
        resolved_tenant_id = (
            resolve_id_to_int(tenant_id) if tenant_id not in (None, "") else None
        )
        queryset = await _callers_brands_only(
            info, service.get_ordered_queryset(q=q, tenant_id=resolved_tenant_id)
        )

        return await service.get_connection(
            q=q,
            tenant_id=resolved_tenant_id,
            first=first,
            after=after,
            last=last,
            before=before,
            queryset=queryset,
        )

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_section(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> types.RecapSection | None:
        """Return a single RecapSection (mobile)."""
        try:
            service = RecapSectionQueriesService()
            await service.get_user(info)
            record = await service.get_record(
                id=int(id) if id not in (None, "") else None,
                uuid=str(uuid) if uuid not in (None, "") else None,
            )
            return await _if_callers_brand(info, record)
        except GraphQLError:
            return None
