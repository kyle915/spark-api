import datetime
import logging
import re

import strawberry
from strawberry import relay
from graphql import GraphQLError
from asgiref.sync import sync_to_async
from typing import Any, Union

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.conf import settings
from django.db.models import Model
from django.db import transaction
from django.db.models.deletion import RestrictedError

from events import types
from events import models
from events import inputs
from events.ba_count import BaCountError, normalize_ba_count
from events.distributor_scope import (
    _is_ignite_admin,
    hears_about_brand,
    is_distributor_scoped_user,
    refuse_distributor_write,
)
from pilot.entitlements import PlanEntitlementError, require_new_visit_capacity
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.permissions import IsSparkAdminAccess, StrictIsAuthenticated
from utils.graphql.relay import ensure_relay_mutation
from utils.graphql.mixins import (
    SparkGraphQLMixin,
    foreign_parent,
    resolve_id_to_int,
)
from utils.utils import ROLE_ID, build_mutation_response
from .envelopes import (
    ClientRequestCreatedNotificationMailer,
    EventApprovedNotificationMailer,
    RequestorRequestApprovedMailer,
    RequestorRequestDeclinedMailer,
    RequestCreatedNotificationMailer,
    RequestorRequestCreatedMailer,
    RmmAssignedRequestMailer,
    NoteMentionMailer,
    brand_accent,
)
from .routing import (
    assign_rmm_for_request,
    extract_state_code,
    ignite_review_cc,
    ROUTED_TENANT_SLUGS,
    suppress_cc,
)
from .co_brands import replace_request_co_brands
from .public_request_form import (
    check_pace,
    form_answer,
    refuse_closed_brand,
    refuse_unlisted_rows,
    typed_address,
)
from .demo_cancel import DemoCancelError, request_demo_cancellation
from .plan_event_types import event_type_for_request
from .request_auto_approve import (
    auto_approved_request_lists,
    omit_famus_event_submission_skips,
    request_form_url,
    tenant_auto_approves_requests,
    tenant_request_cc_emails,
)
from .request_soft_delete import soft_delete_request
from .outbound_policy import apply_outbound_policy
from .torch_portal import (
    is_torch_tenant,
    should_auto_approve_public_request,
    torch_request_approved_lists,
)
from utils.torch_public_form_sheet import (
    append_torch_public_form_row,
    append_torch_request_row,
)
from utils.gcs import delete_blob, download_blob_bytes, upload_bytes
from utils.stored_links import CATALOG_PICTURE_FOLDERS
from utils.uploaded_files import file_sender, spare_file_key
from tenants.models import Tenant
from events.batch_requests import (
    build_request_batch_template_xlsx,
    import_requests_from_excel_bytes,
)
from jobs.envelopes import (
    AmbassadorAppliedJobUpdatedMailer,
    AmbassadorEventSuspendedMailer,
    AmbassadorInvitedJobUpdatedMailer,
    AmbassadorJobUpdatedMailer,
)
from jobs import models as job_models
from jobs.notification_rules import should_send_ambassador_event_email

ensure_relay_mutation()

logger = logging.getLogger(__name__)

User = get_user_model()

# MutationResponseType = TypeVar("MutationResponseType")


# def build_mutation_response(
#     response_cls: Type[MutationResponseType],
#     *,
#     success: bool,
#     message: str,
#     input_obj: SparkGraphQLInput | None = None,
#     **extra_fields: Any,
# ) -> MutationResponseType:
#     """Helper to keep relay clientMutationId propagation consistent."""
#     client_mutation_id = getattr(input_obj, "client_mutation_id", None)
#     return response_cls(
#         success=success,
#         message=message,
#         client_mutation_id=client_mutation_id,
#         **extra_fields,
#     )


class BaseMutationService(SparkGraphQLMixin):
    """Base class for mutation services."""

    input: SparkGraphQLInput | None = None
    info: strawberry.Info | None = None
    user: User | None = None
    tenant_id: int | None = None
    is_public: bool = False
    is_spark_schema: bool = False

    @classmethod
    def with_input(cls, input: SparkGraphQLInput) -> "BaseMutationService":
        """Create a new instance of the service with the input."""
        service = cls()
        service.set_input(input)
        return service

    @classmethod
    async def process_create_or_update(
        cls, input: SparkGraphQLInput, info: strawberry.Info
    ) -> Model:
        """Process the create or update operation."""
        service = cls.with_input(input)
        await service.set_user_and_tenant(info)
        return await service.save()

    def set_input(self, input: SparkGraphQLInput) -> "BaseMutationService":
        """Set the input for the service."""
        self.input = input
        return self

    async def set_user_and_tenant(self, info: strawberry.Info) -> "BaseMutationService":
        """Set the user and tenant for the service."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        self.info = info
        self.user = await self.get_user(info)
        # Admin = any Ignite admin (staff / superuser / spark-admin role /
        # @igniteproductions.co email), decided ONLY from the DB
        # (_is_admin_access over resolve_request_user_access), the same
        # check utils/graphql/mixins.py uses. Admins manage catalog entities
        # (Locations/Retailers/Distributors/types) for ANY tenant without
        # being a TenantUser member, and skip the row-tenant gate below.
        # Never is_spark_schema_request here: it reads user.role
        # synchronously (doesn't hydrate in async resolvers) and ignores
        # IGNITE_ADMIN_EXCLUDE, so OR-ing it in let a removed admin whose
        # request user still carried the spark-admin role past the gate.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            self.user
        )
        self.is_spark_schema = _is_admin_access(role_slug, is_staff, is_super, email)
        tenant_id = getattr(self.input, "tenant_id", None)
        is_update = hasattr(self.input, "id") and self.input.id is not None
        if is_update:
            self.input.id = resolve_id_to_int(self.input.id)

        if is_update and not self.is_spark_schema:
            # Non-admin UPDATE: the row's own tenant decides access, never
            # the tenant the caller names (or defaults to). Without this a
            # client/BA could pass another brand's row id, have it loaded by
            # raw id, edited, and re-homed into their own tenant on save.
            # The row keeps its tenant; a row outside the caller's tenants
            # reads as "not found" so a probe can't confirm it exists.
            # Existing membership check (explicit tenant, else default).
            tenant = await self.get_tenant(self.user, tenant_id)
            self.tenant_id = tenant.id
            self.tenant_id = await self._existing_row_tenant_for_member()
            return self

        if self.is_spark_schema and tenant_id:
            # Spark admin with explicit tenant_id. On update this is the
            # admin's deliberate, validated move of the row to that tenant
            # (pre-existing behaviour, admins only).
            self.tenant_id = await self._resolve_tenant_without_membership(tenant_id)
        elif self.is_spark_schema and is_update:
            # Spark user updating without tenant_id - use existing object's tenant
            model_class = self.get_model()
            existing_obj = await sync_to_async(model_class.objects.get)(
                id=self.input.id
            )
            self.tenant_id = getattr(existing_obj, "tenant_id", None)
        elif self.is_spark_schema:
            # Admin CREATING without an explicit tenant_id — e.g. a global,
            # tenant-less catalog entity like Location (towns), which the FE
            # submits with no tenant. Skip the membership lookup (admins aren't
            # TenantUser members of client tenants). tenant_id stays None and
            # is only applied in save() to models that actually have a
            # tenant_id column, so tenant-scoped models still effectively
            # require one (a NOT NULL save fails loudly rather than orphaning).
            self.tenant_id = None
        else:
            # Non-spark user creating/updating without tenant_id.
            tenant = await self.get_tenant(self.user, tenant_id)
            self.tenant_id = tenant.id
        return self

    async def _existing_row_tenant_for_member(self) -> int | None:
        """Tenant of the row being updated, if the (non-admin) caller is an
        active member of it. Raises "<Model> not found." otherwise.

        Models without a tenant column keep the previous behaviour (no
        tenant to check or reassign)."""
        model_class = self.get_model()
        label = getattr(model_class._meta, "verbose_name", None) or model_class.__name__
        label = str(label)[:1].upper() + str(label)[1:]
        not_found = GraphQLError(f"{label} not found.")
        has_tenant = any(
            f.attname == "tenant_id" for f in model_class._meta.concrete_fields
        )
        row_id = self.input.id
        user = self.user

        @sync_to_async
        def _load():
            qs = model_class.objects.filter(id=row_id)
            if not has_tenant:
                return qs.exists(), None, False
            rows = list(qs.values_list("tenant_id", flat=True)[:1])
            if not rows:
                return False, None, False
            row_tenant = rows[0]
            if row_tenant is None:
                return True, None, False
            from tenants.models import TenantedUser

            member = TenantedUser.objects.filter(
                user=user, tenant_id=row_tenant, is_active=True
            ).exists()
            return True, row_tenant, member

        exists, row_tenant, member = await _load()
        if not exists:
            raise not_found
        if not has_tenant:
            return self.tenant_id
        if row_tenant is None or not member:
            raise not_found
        return row_tenant

    def set_is_public(self, is_public: bool) -> "BaseMutationService":
        """Set the is public for the service."""
        self.is_public = is_public
        return self

    async def set_tenant_from_request_url_name(
        self, request_url_name: str | None = None
    ) -> "BaseMutationService":
        """Resolve tenant_id using a provided request_url_name value."""
        request_url_name = request_url_name or getattr(
            self.input, "request_url_name", None
        )
        if not request_url_name:
            raise GraphQLError("Tenant request url name is required.")

        try:
            tenant: Tenant = await sync_to_async(Tenant.objects.get)(
                request_url_name=request_url_name
            )
        except Tenant.DoesNotExist:
            raise GraphQLError("Tenant not found for the provided request url name.")

        self.tenant_id = tenant.id
        setattr(self.input, "tenant_id", tenant.id)
        return self

    def get_model(self) -> Model:
        """Get the model for the service."""
        raise NotImplementedError("Subclasses must implement this method.")

    async def validations(self):
        """Before save validations."""
        tenant_id = getattr(self.input, "tenant_id", None)
        if self.is_public and not tenant_id:
            raise GraphQLError("Tenant ID is required.")

        # Allow anonymous/public flows to skip role-based tenant restrictions
        if not self.user or isinstance(self.user, AnonymousUser):
            return

        role = getattr(self.user, "role", None)
        is_client = await role.is_client if role else False
        if (
            not self.is_public
            and not self.is_spark_schema
            and getattr(self.user, "role_id", None) != ROLE_ID.SparkAdmin
            and not is_client
            and tenant_id
        ):
            raise GraphQLError("Tenant ID should not be provided.")

    async def _resolve_tenant_without_membership(
        self, tenant_id: Union[str, int]
    ) -> int:
        """Resolve tenant ID for Spark schema requests without membership restrictions."""
        try:
            tenant_pk = resolve_id_to_int(tenant_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid tenant ID.")

        try:
            await sync_to_async(Tenant.objects.get)(id=tenant_pk)
        except Tenant.DoesNotExist:
            raise GraphQLError("Tenant not found.")

        return tenant_pk

    def _refuse_other_brands_rows(self, model: Model, params: dict[str, Any]) -> None:
        """A non-admin links rows of brands they are on. A link the saved row,
        or the request a new event is made from, already has may stay."""
        if self.is_public:
            picks = getattr(self.input, "products", None) or []
            refuse_unlisted_rows(
                type(model),
                resolve_id_to_int(self.tenant_id),
                params,
                [item.product_id for item in picks],
            )
            return
        user = self.user
        if self.is_spark_schema or not user or isinstance(user, AnonymousUser):
            return
        saved = [model]
        if request_id := params.get("request_id"):
            saved += models.Request.objects.filter(pk=request_id)
        links = {
            key: value
            for key, value in params.items()
            if key.endswith("_id")
            and all(getattr(row, key, None) != value for row in saved)
        }
        name = foreign_parent(type(model), links, user)
        mine = user.tenanted_users.filter(is_active=True).values("tenant_id")

        person_id = links.get("rmm_asigned_id")
        if not name and person_id and person_id != user.pk:
            person = User.objects.filter(pk=person_id).first()
            if not person or not (
                person.tenanted_users.filter(tenant_id__in=mine).exists()
                or _is_ignite_admin(person)
            ):
                name = "User"

        picked = {
            resolve_id_to_int(item.product_id)
            for item in getattr(self.input, "products", None) or []
        }
        if not name and picked:
            strangers = models.Product.objects.filter(pk__in=picked).exclude(
                tenant_id__in=mine
            )
            if model.pk:
                strangers = strangers.exclude(request_product__request_id=model.pk)
            if strangers.exists():
                name = "Product"
        if name and not _is_ignite_admin(user):
            raise GraphQLError(f"{name} not found.")

    async def save(self) -> Model:
        """Save the model."""
        # validate the input
        await self.validations()

        # get the model
        model_class = self.get_model()
        is_update: bool = hasattr(self.input, "id") and self.input.id is not None
        if is_update:
            model = await sync_to_async(model_class.objects.get)(id=self.input.id)
            if self.user:
                setattr(model, "updated_by", self.user)
        else:
            model = model_class()
            if self.user:
                setattr(model, "created_by", self.user)
            if self.is_public and self.input.tenant_id:
                self.tenant_id = self.input.tenant_id

        # set the parameters
        params: dict[str, Any] = self.input.to_dict(["tenant_id", "id"])
        params = self._normalize_id_fields(params)
        await sync_to_async(self._refuse_other_brands_rows)(model, params)
        for key, value in params.items():
            if not hasattr(model, key):
                continue
            if key == "store_number" and isinstance(value, str):
                value = value.strip() or None
            setattr(model, key, value)

        # set the tenant id
        if hasattr(model, "tenant_id"):
            setattr(model, "tenant_id", self.tenant_id)
        # Localize naive wall-clock times to the model's OWN timezone (no-op for
        # models without a timezone FK). See _localize_model_times_to_own_tz.
        _localize_model_times_to_own_tz(model)
        await sync_to_async(model.save)()
        return model

    @staticmethod
    def _normalize_id_fields(params: dict[str, Any]) -> dict[str, Any]:
        """Convert relay/global IDs into database IDs for *_id fields."""
        normalized: dict[str, Any] = {}
        for key, value in params.items():
            if value is None:
                continue
            if isinstance(value, str) and value.strip() == "":
                continue
            if key == "id" or key.endswith("_id"):
                normalized[key] = resolve_id_to_int(value)
            else:
                normalized[key] = value
        return normalized


async def _bulk_clone_refusal(user, source_pk: int) -> str | None:
    """Why ``user`` may not clone request ``source_pk``, or None if allowed."""
    from tenants.models import Role, TenantedUser
    from utils.graphql.permissions import (
        _is_admin_access,
        resolve_request_user_access,
    )

    if user is None:
        return "Authentication required."
    role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return None
    if role_slug == Role.AMBASSADOR_SLUG:
        return "You are not authorized to clone requests."

    @sync_to_async
    def _member_of_source_tenant() -> bool:
        source_tenant = (
            models.Request.objects.filter(pk=source_pk)
            .values_list("tenant_id", flat=True)
            .first()
        )
        if source_tenant is None:
            return False
        return TenantedUser.objects.filter(
            user=user, tenant_id=source_tenant, is_active=True
        ).exists()

    if not await _member_of_source_tenant():
        return "Source request not found."
    source_tenant_id = await sync_to_async(
        models.Request.objects.filter(pk=source_pk)
        .values_list("tenant_id", flat=True)
        .first
    )()
    if await sync_to_async(is_distributor_scoped_user)(user, source_tenant_id):
        return "Distributor accounts have read-only access and cannot copy requests."
    return None


class DistributorReadOnlyMixin:
    """Request and event services refuse read-only distributor logins."""

    distributor_action = "change requests"

    async def set_user_and_tenant(self, info: strawberry.Info):
        await super().set_user_and_tenant(info)  # type: ignore[misc]
        await refuse_distributor_write(
            self.user, self.tenant_id, self.distributor_action  # type: ignore[attr-defined]
        )
        return self


class EventMutationService(DistributorReadOnlyMixin, BaseMutationService):
    """Service for event mutations."""

    distributor_action = "change events"

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Event

    async def prepare_create(self, info: strawberry.Info) -> "EventMutationService":
        """Resolve tenant and default approved status for event creation."""
        user: User = await self.get_user(info)
        self.info = info
        self.user = user
        # DB-backed admin check (never the JWT user's role, which doesn't
        # hydrate in async resolvers and ignores IGNITE_ADMIN_EXCLUDE).
        self.is_spark_schema = await self.is_admin_request(info, user=user)

        request_id = getattr(self.input, "request_id", None)
        tenant_id: int | None = None

        if request_id:
            try:
                request_id = resolve_id_to_int(request_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            self.input.request_id = request_id
            request: models.Request = await sync_to_async(models.Request.objects.get)(
                id=request_id
            )
            tenant_id = request.tenant_id

            if not self.is_spark_schema:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to create events for this tenant."
                    )
        else:
            input_tenant_id = getattr(self.input, "tenant_id", None)
            if self.is_spark_schema and input_tenant_id:
                tenant_id = await self._resolve_tenant_without_membership(input_tenant_id)
                setattr(self.input, "tenant_id", tenant_id)
            else:
                resolved_tenant_id = input_tenant_id
                if input_tenant_id is not None:
                    try:
                        resolved_tenant_id = resolve_id_to_int(input_tenant_id)
                    except (TypeError, ValueError, GraphQLError):
                        raise GraphQLError("Invalid tenant ID.")
                tenant = await self.get_tenant(user, resolved_tenant_id)
                tenant_id = tenant.id

        if tenant_id is None:
            raise GraphQLError(
                "Tenant ID is required when creating an event without a request."
            )

        try:
            approved_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="approved", tenant_id=tenant_id
            )
        except models.EventStatus.DoesNotExist:
            raise GraphQLError(
                "Approved event status not found. Please ensure you have a status with slug 'approved' for this tenant."
            )

        self.input.status_id = approved_status.id
        self.tenant_id = tenant_id
        await refuse_distributor_write(user, tenant_id, "create events")
        return self

    def save_sync(self) -> models.Event:
        """Save an event synchronously so it can be composed inside transactions."""
        model_class = self.get_model()
        is_update: bool = hasattr(self.input, "id") and self.input.id is not None

        if is_update:
            model = model_class.objects.get(id=self.input.id)
            if self.user:
                setattr(model, "updated_by", self.user)
        else:
            model = model_class()
            if self.user:
                setattr(model, "created_by", self.user)
            if self.is_public and self.input.tenant_id:
                self.tenant_id = self.input.tenant_id

        params: dict[str, Any] = self.input.to_dict(["tenant_id", "id"])
        params = self._normalize_id_fields(params)
        self._refuse_other_brands_rows(model, params)
        for key, value in params.items():
            if not hasattr(model, key):
                continue
            setattr(model, key, value)

        if hasattr(model, "tenant_id"):
            setattr(model, "tenant_id", self.tenant_id)

        _localize_model_times_to_own_tz(model)
        model.save()
        return model

    async def save(self) -> models.Event:
        """Save event using the synchronous helper."""
        await self.validations()
        return await sync_to_async(self.save_sync)()


async def _resolve_event_location(
    event: models.Event,
) -> models.Location | None:
    if not event.request_id:
        return None

    try:
        request: models.Request = await sync_to_async(
            models.Request.objects.select_related(
                "location", "retailer__location", "distributor__location"
            ).get
        )(id=event.request_id)
    except models.Request.DoesNotExist:
        return None

    if request.location_id:
        return request.location
    if request.retailer and request.retailer.location_id:
        return request.retailer.location
    if request.distributor and request.distributor.location_id:
        return request.distributor.location
    return None


async def _resolve_notification_group_ids(
    location: models.Location,
    tenant_id: int | None,
) -> list[int]:
    if not location:
        return []

    location_groups = models.NotificationGroupLocation.objects.filter(
        location_id=location.id,
        notification_group__state=False,
    ).values_list("notification_group_id", flat=True)

    if location.state_id:
        state_groups = models.NotificationGroupLocation.objects.filter(
            state_id=location.state_id,
            notification_group__state=True,
        ).values_list("notification_group_id", flat=True)
        state_group_ids = await sync_to_async(list)(state_groups.distinct())
    else:
        state_group_ids = []

    location_group_ids = await sync_to_async(list)(location_groups.distinct())
    if not state_group_ids:
        return location_group_ids

    return list(set(location_group_ids + state_group_ids))


async def _notify_notification_group_users_for_event(
    event: models.Event,
    location: models.Location | None,
) -> None:
    if not location:
        return

    group_ids = await _resolve_notification_group_ids(
        location=location,
        tenant_id=event.tenant_id,
    )
    if not group_ids:
        return

    to_emails = await sync_to_async(list)(
        models.NotificationGroupUser.objects.filter(
            hears_about_brand(event),
            notification_group_id__in=group_ids,
            user__is_active=True,
            user__tenanted_users__tenant_id=event.tenant_id,
            user__tenanted_users__is_active=True,
        )
        .exclude(user__email__isnull=True)
        .exclude(user__email="")
        .values_list("user__email", flat=True)
        .distinct()
    )
    if not to_emails:
        return

    from events.outbound_policy import apply_outbound_policy

    to_emails = apply_outbound_policy(
        to_emails,
        tenant=getattr(event, "tenant", None),
        kind="generic",
        merge_internal=False,
    )
    if not to_emails:
        return

    mailer = EventApprovedNotificationMailer(
        event=event,
        location=location,
        to_emails=to_emails,
    )
    await sync_to_async(mailer.send)()


async def _notify_assigned_ambassadors_for_event_update(event_id: int) -> None:
    ambassador_jobs = await sync_to_async(list)(
        job_models.AmbassadorJob.objects.filter(job__event_id=event_id)
        .select_related(
            "ambassador",
            "ambassador__user",
            "job",
            "job__event",
            "job__event__timezone",
            "job__event__retailer",
            "job__event__retailer__location",
            "job__event__retailer__location__state",
            "tenant",
            "status",
            "rate",
        )
        .distinct()
    )

    for ambassador_job in ambassador_jobs:
        if not should_send_ambassador_event_email(ambassador_job):
            continue

        user = getattr(getattr(ambassador_job, "ambassador", None), "user", None)
        email = (getattr(user, "email", None) or "").strip()
        if not email:
            continue

        status_slug = (
            (getattr(getattr(ambassador_job, "status", None), "slug", None) or "")
            .strip()
            .lower()
        )
        if status_slug in {"pending", "apply"}:
            mailer_class = AmbassadorAppliedJobUpdatedMailer
        elif status_slug == "invited":
            mailer_class = AmbassadorInvitedJobUpdatedMailer
        else:
            mailer_class = AmbassadorJobUpdatedMailer

        mailer = mailer_class(
            ambassador_job=ambassador_job,
            to_emails=[email],
            recipient_first_name=(getattr(user, "first_name", None) or "").strip() or None,
        )
        await sync_to_async(mailer.send)()


async def _notify_assigned_ambassadors_for_suspended_event(event_id: int) -> None:
    ambassador_jobs = await sync_to_async(list)(
        job_models.AmbassadorJob.objects.filter(job__event_id=event_id)
        .select_related(
            "ambassador",
            "ambassador__user",
            "job",
            "job__event",
            "job__event__timezone",
            "job__event__retailer",
            "job__event__retailer__location",
            "job__event__retailer__location__state",
            "tenant",
            "status",
            "rate",
        )
        .distinct()
    )

    for ambassador_job in ambassador_jobs:
        if not should_send_ambassador_event_email(ambassador_job):
            continue

        user = getattr(getattr(ambassador_job, "ambassador", None), "user", None)
        email = (getattr(user, "email", None) or "").strip()
        if not email:
            continue

        mailer = AmbassadorEventSuspendedMailer(
            ambassador_job=ambassador_job,
            to_emails=[email],
            recipient_first_name=(getattr(user, "first_name", None) or "").strip() or None,
        )
        await sync_to_async(mailer.send)()


@strawberry.input
class MergeEventsInput:
    """Fold duplicate events into a keeper. All ids must belong to
    ``tenant_id``; the keeper survives, the rest repoint + delete."""
    tenant_id: strawberry.ID
    keep_event_id: strawberry.ID
    merge_event_ids: list[strawberry.ID]
    client_mutation_id: strawberry.ID | None = None


@strawberry.type
class MergeEventsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    deleted_events: int = 0
    deleted_requests: int = 0
    moved_summary: str = ""
    warnings: list[str] = strawberry.field(default_factory=list)


@strawberry.type
class EventMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def merge_events(
        self, info: strawberry.Info, input: MergeEventsInput
    ) -> MergeEventsResponse:
        """Merge duplicate events (admin-only). Repoints every relation
        that targets Event (roster de-duped: a BA on both keeps the
        keeper's row), deletes the duplicates, and cleans up orphaned
        same-shape requests so the repair cron can't resurrect them.
        Transactional — any conflict rolls the whole merge back."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        fail = lambda msg: MergeEventsResponse(  # noqa: E731
            success=False,
            message=msg,
            client_mutation_id=input.client_mutation_id,
        )

        user = info.context.request.user
        role_slug, is_staff, is_super, email = (
            await resolve_request_user_access(user)
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return fail("Admins only.")

        try:
            tid = resolve_id_to_int(str(input.tenant_id))
            keep_id = resolve_id_to_int(str(input.keep_event_id))
            merge_ids = [
                resolve_id_to_int(str(i)) for i in input.merge_event_ids
            ]
        except Exception:  # noqa: BLE001
            return fail("Bad ids.")

        from events.dedupe import merge_events as _merge

        try:
            report = await sync_to_async(_merge)(
                tenant_id=tid,
                keep_event_id=keep_id,
                merge_event_ids=merge_ids,
            )
        except ValueError as exc:
            return fail(str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("mergeEvents failed tenant=%s keep=%s", tid, keep_id)
            return fail(
                "Merge failed and was rolled back — nothing was changed."
            )

        moved = report["moved"]
        summary = (
            ", ".join(f"{k}: {v}" for k, v in sorted(moved.items()))
            or "nothing to move"
        )
        return MergeEventsResponse(
            success=True,
            message=(
                f"Merged {report['deleted_events']} duplicate(s) into the "
                f"keeper — {summary}."
            ),
            client_mutation_id=input.client_mutation_id,
            deleted_events=report["deleted_events"],
            deleted_requests=report["deleted_requests"],
            moved_summary=summary,
            warnings=report["warnings"],
        )

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_event_mileage_tracking(
        self,
        info: strawberry.Info,
        event_id: strawberry.ID,
        track_mileage: bool,
        mileage_rate: float | None = None,
    ) -> types.EventDetailResponse:
        """Admin: turn the GPS mileage tracker on/off for a single gig and set
        the reimbursement rate ($/mile). When enabled, assigned BAs get a
        Start/Stop "Track mileage" control on the mobile shift screen; miles
        and reimbursement roll up on the admin event viewer. Toggling off
        keeps the last rate so re-enabling restores it."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )
        from decimal import Decimal, InvalidOperation

        fail = lambda msg: build_mutation_response(  # noqa: E731
            types.EventDetailResponse, success=False, message=msg
        )

        user = info.context.request.user
        role_slug, is_staff, is_super, email = (
            await resolve_request_user_access(user)
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return fail("Admins only.")

        # event_id may be the event UUID (the admin panel passes
        # event.uuid) or an int relay id — resolve either.
        ref = str(event_id or "")

        rate_value = None
        if track_mileage:
            if mileage_rate is None:
                return fail(
                    "A reimbursement rate ($/mile) is required when enabling "
                    "mileage tracking."
                )
            try:
                # 3 decimals so rates like $0.725/mile persist exactly.
                rate_value = Decimal(str(mileage_rate)).quantize(Decimal("0.001"))
            except (InvalidOperation, ValueError):
                return fail("Invalid reimbursement rate.")
            if rate_value < 0:
                return fail("Reimbursement rate can't be negative.")

        def _apply():
            event = None
            try:
                int_id = resolve_id_to_int(ref)
            except Exception:  # noqa: BLE001
                int_id = None
            if int_id is not None:
                event = models.Event.objects.filter(id=int_id).first()
            if event is None:
                event = models.Event.objects.filter(uuid=ref).first()
            if event is None:
                return None
            event.track_mileage = bool(track_mileage)
            if track_mileage:
                event.mileage_rate = rate_value
                event.save(update_fields=["track_mileage", "mileage_rate"])
            else:
                event.save(update_fields=["track_mileage"])
            return event

        event = await sync_to_async(_apply, thread_sensitive=True)()
        if event is None:
            return fail("Event not found.")

        state = "enabled" if track_mileage else "disabled"
        rate_note = (
            f" at ${rate_value}/mile"
            if (track_mileage and rate_value is not None)
            else ""
        )
        return build_mutation_response(
            types.EventDetailResponse,
            success=True,
            message=f"Mileage tracking {state}{rate_note}.",
            event=event,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_event(
        self,
        info: strawberry.Info,
        input: inputs.CreateEventInput,
    ) -> types.EventDetailResponse:
        try:
            service = EventMutationService.with_input(input)
            await service.prepare_create(info)
            event: models.Event = await service.save()
            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event created successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.Request.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Request not found.",
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_event_with_request(
        self,
        info: strawberry.Info,
        input: inputs.CreateEventWithRequestInput,
    ) -> types.EventWithRequestDetailResponse:
        try:
            request_input = input.request
            event_input = input.event

            if getattr(event_input, "request_id", None):
                raise GraphQLError(
                    "request_id should not be provided when creating an event with a nested request."
                )

            request_service = RequestWithDependenciesMutationService.with_input(
                request_input
            )
            await request_service.set_user_and_tenant(info)
            await request_service.validations()
            request_service.auto_approve = True

            request_params: dict[str, Any] = request_input.to_dict(
                ["tenant_id", "id", "details", "products", "notify_requestor", "co_brands"]
            )
            request_params = request_service._normalize_id_fields(request_params)

            event_service = EventMutationService.with_input(event_input)
            event_service.info = info
            event_service.user = request_service.user
            event_service.is_spark_schema = request_service.is_spark_schema

            event_tenant_id = getattr(event_input, "tenant_id", None)
            if event_tenant_id is not None:
                try:
                    event_tenant_id = resolve_id_to_int(event_tenant_id)
                except (TypeError, ValueError, GraphQLError):
                    raise GraphQLError("Invalid tenant ID.")

                if event_tenant_id != request_service.tenant_id:
                    raise GraphQLError(
                        "Event tenant must match the tenant resolved for the nested request."
                    )

                event_input.tenant_id = None

            approved_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="approved", tenant_id=request_service.tenant_id
            )

            event_input.status_id = approved_status.id

            await event_service.validations()

            def _create_request_and_event() -> tuple[models.Request, models.Event]:
                with transaction.atomic():
                    request = request_service._save_sync(request_params)
                    event_service.tenant_id = request.tenant_id
                    event_service.input.request_id = request.id
                    event = event_service.save_sync()
                    return request, event

            request, event = await sync_to_async(_create_request_and_event)()

            request = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant",
                    "timezone",
                    "request_type",
                    "retailer__location__state",
                    "distributor__location__state",
                ).get
            )(id=request.id)
            event = await sync_to_async(
                models.Event.objects.select_related(
                    "request",
                    "tenant",
                    "event_type",
                    "status",
                    "timezone",
                    "retailer",
                    "distributor",
                    "location",
                    "state",
                    "rmm_asigned",
                ).get
            )(id=event.id)

            # Parity with the public-form path: stamp the state from the
            # address + assign the territory RMM for INTERNALLY-created
            # events too (the "SCHEDULED" rows), so they show a Market in
            # the Tracker and land in the right RMM's linked-sheet view.
            # Assignment only — no territory email (an admin created this).
            # Best-effort: a routing miss must never fail event creation.
            try:
                from events.routing import route_request_sync
                from utils.sheets_mirror import schedule_request_sheet_mirror

                _assigned, _state_code, _routed = await sync_to_async(
                    route_request_sync
                )(request)
                # route_request_sync persists via .update() (no post_save), so
                # re-sync the sheet with the final state + RMM. Unconditional:
                # _routed=False (nothing stamped) is when the row is most
                # likely missing.
                request = await sync_to_async(
                    models.Request.objects.select_related(
                        "tenant",
                        "timezone",
                        "request_type",
                        "retailer__location__state",
                        "distributor__location__state",
                        "state",
                        "rmm_asigned",
                    ).get
                )(id=request.id)
                await sync_to_async(schedule_request_sheet_mirror)(request)
            except Exception:
                logger.warning(
                    "internal RMM routing failed for request=%s",
                    getattr(request, "id", None),
                    exc_info=True,
                )

            return build_mutation_response(
                types.EventWithRequestDetailResponse,
                success=True,
                message="Event and request created successfully.",
                input_obj=input,
                request=request,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventWithRequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.EventStatus.DoesNotExist:
            return build_mutation_response(
                types.EventWithRequestDetailResponse,
                success=False,
                message="Approved event status not found. Please ensure you have a status with slug 'approved' for this tenant.",
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_event_with_request(
        self,
        info: strawberry.Info,
        input: inputs.UpdateEventWithRequestInput,
    ) -> types.EventWithRequestDetailResponse:
        try:
            request_input = input.request
            event_input = input.event

            request_service = RequestMutationService.with_input(request_input)
            await request_service.set_user_and_tenant(info)
            await request_service.validations()

            event_tenant_id = getattr(event_input, "tenant_id", None)
            if event_tenant_id is not None:
                try:
                    event_tenant_id = resolve_id_to_int(event_tenant_id)
                except (TypeError, ValueError, GraphQLError):
                    raise GraphQLError("Invalid tenant ID.")

                if event_tenant_id != request_service.tenant_id:
                    raise GraphQLError(
                        "Event tenant must match the tenant resolved for the nested request."
                    )

                event_input.tenant_id = None

            event_service = EventMutationService.with_input(event_input)
            await event_service.set_user_and_tenant(info)
            await event_service.validations()

            if request_service.tenant_id != event_service.tenant_id:
                raise GraphQLError("Event and request must belong to the same tenant.")

            event_request_id = getattr(event_input, "request_id", None)
            if event_request_id is not None:
                try:
                    event_request_id = resolve_id_to_int(event_request_id)
                except (TypeError, ValueError, GraphQLError):
                    raise GraphQLError("Invalid request ID.")

                if event_request_id != request_input.id:
                    raise GraphQLError(
                        "Event request_id must match the nested request being updated."
                    )

            event_input.request_id = request_input.id

            # Snapshot notes before the dual save so client edits can notify ops.
            try:
                request_id_int = resolve_id_to_int(request_input.id)
            except (TypeError, ValueError, GraphQLError):
                request_id_int = None
            try:
                event_id_int = resolve_id_to_int(event_input.id)
            except (TypeError, ValueError, GraphQLError):
                event_id_int = None

            notes_before_request = None
            notes_before_event = None
            if request_id_int is not None:
                notes_before_request = await sync_to_async(
                    lambda: models.Request.objects.filter(id=request_id_int)
                    .values_list("notes", flat=True)
                    .first()
                )()
            if event_id_int is not None:
                notes_before_event = await sync_to_async(
                    lambda: models.Event.objects.filter(id=event_id_int)
                    .values_list("notes", flat=True)
                    .first()
                )()

            def _update_request_and_event() -> tuple[models.Request, models.Event]:
                with transaction.atomic():
                    request = request_service.save_sync()
                    event_service.tenant_id = request.tenant_id
                    event_service.input.request_id = request.id
                    event = event_service.save_sync()
                    return request, event

            request, event = await sync_to_async(_update_request_and_event)()

            request = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant",
                    "timezone",
                    "request_type",
                    "retailer__location__state",
                    "distributor__location__state",
                ).get
            )(id=request.id)
            event = await sync_to_async(
                models.Event.objects.select_related(
                    "request",
                    "tenant",
                    "event_type",
                    "status",
                    "timezone",
                    "retailer",
                    "distributor",
                    "location",
                    "state",
                    "rmm_asigned",
                ).get
            )(id=event.id)

            actor = request_service.user or event_service.user
            tenant = request.tenant or event.tenant
            from events.client_notes_notify import maybe_notify_and_log_client_notes_edit

            await maybe_notify_and_log_client_notes_edit(
                user=actor,
                tenant=tenant,
                notes_before=notes_before_event,
                notes_after=event.notes,
                event=event,
                request=request,
                source="event",
            )
            await maybe_notify_and_log_client_notes_edit(
                user=actor,
                tenant=tenant,
                notes_before=notes_before_request,
                notes_after=request.notes,
                event=event,
                request=request,
                source="request",
            )

            return build_mutation_response(
                types.EventWithRequestDetailResponse,
                success=True,
                message="Event and request updated successfully.",
                input_obj=input,
                request=request,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventWithRequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_event(
        self,
        info: strawberry.Info,
        input: inputs.UpdateEventInput,
    ) -> types.EventDetailResponse:
        try:
            event_id = resolve_id_to_int(input.id)
            original_event = await sync_to_async(models.Event.objects.get)(id=event_id)
            notes_before = original_event.notes
            relevant_fields_before = {
                "date": original_event.date,
                "start_time": original_event.start_time,
                "end_time": original_event.end_time,
                "new_end_time": original_event.new_end_time,
                "address": original_event.address,
                "retailer_id": original_event.retailer_id,
            }
            event_service = EventMutationService()
            actor = await event_service.get_user(info)
            event: models.Event = await EventMutationService.process_create_or_update(
                input=input, info=info
            )
            event = await sync_to_async(
                models.Event.objects.select_related(
                    "rmm_asigned", "tenant", "retailer", "request"
                ).get
            )(id=event.id)
            relevant_fields_after = {
                "date": event.date,
                "start_time": event.start_time,
                "end_time": event.end_time,
                "new_end_time": event.new_end_time,
                "address": event.address,
                "retailer_id": event.retailer_id,
            }
            if relevant_fields_before != relevant_fields_after:
                await _notify_assigned_ambassadors_for_event_update(event.id)
            # Keep Request.date aligned with the activation date so Master
            # Tracker Past-7 / DATE / DUE stay honest after reschedule.
            if (
                event.request_id
                and relevant_fields_before.get("date")
                != relevant_fields_after.get("date")
                and event.date is not None
            ):

                def _sync_request_date():
                    req = models.Request.objects.filter(id=event.request_id).first()
                    if req is None:
                        return
                    if req.date != event.date:
                        req.date = event.date
                        req.save(update_fields=["date", "updated_at"])

                await sync_to_async(_sync_request_date)()

            from events.client_notes_notify import maybe_notify_and_log_client_notes_edit

            await maybe_notify_and_log_client_notes_edit(
                user=actor,
                tenant=event.tenant,
                notes_before=notes_before,
                notes_after=event.notes,
                event=event,
                request=event.request,
                source="event",
            )
            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event updated successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def reschedule_event(
        self,
        info: strawberry.Info,
        input: inputs.RescheduleEventInput,
    ) -> types.RescheduleEventResponse:
        """Change an event's date and start/end times (and its request's).

        Admins, or active members of the event's brand (not ambassadors).
        Refused when the event is cancelled, has a clock-in or a recap, or
        the new time is in the past. A non-admin move emails the Ignite
        request CC list; nobody else is messaged.
        """
        from events.client_reschedule import (
            RescheduleError,
            notify_admins_of_client_reschedule,
            reschedule_event_sync,
        )
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        try:
            actor = await EventMutationService().get_user(info)
            is_admin = _is_admin_access(*await resolve_request_user_access(actor))
            outcome = await sync_to_async(reschedule_event_sync)(
                event_id=input.event_id,
                actor=actor,
                is_admin=is_admin,
                date=input.date,
                start_time=input.start_time,
                end_time=input.end_time,
            )
            if not is_admin and not outcome.notified:
                outcome.notified = await sync_to_async(
                    notify_admins_of_client_reschedule
                )(
                    actor=actor,
                    tenant=outcome.event.tenant,
                    zone=outcome.zone,
                    old_start=outcome.old_start,
                    old_end=outcome.old_end,
                    new_start=outcome.new_start,
                    new_end=outcome.new_end,
                    event=outcome.event,
                    request=outcome.request,
                    booked_count=outcome.booked_count,
                    source="event",
                    unmoved_events=len(outcome.other_event_ids),
                )
            event = await sync_to_async(
                models.Event.objects.select_related(
                    "tenant", "retailer", "request", "timezone"
                ).get
            )(id=outcome.event.id)
            message = "Date changed."
            if not is_admin:
                message = "Date changed. Ignite has been notified."
            return build_mutation_response(
                types.RescheduleEventResponse,
                success=True,
                message=message,
                input_obj=input,
                event=event,
                request_moved=outcome.request_moved,
            )
        except (RescheduleError, GraphQLError) as e:
            return build_mutation_response(
                types.RescheduleEventResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def reschedule_request(
        self,
        info: strawberry.Info,
        input: inputs.RescheduleRequestInput,
    ) -> types.RescheduleRequestResponse:
        """Move an unmaterialized request (or its single event) to a new day."""
        from events.client_reschedule import (
            RescheduleError,
            notify_admins_of_client_reschedule,
            reschedule_request_sync,
        )
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        try:
            actor = await EventMutationService().get_user(info)
            is_admin = _is_admin_access(*await resolve_request_user_access(actor))
            req, zone, old_start, old_end, new_start, new_end = await sync_to_async(
                reschedule_request_sync
            )(
                request_id=input.request_id,
                actor=actor,
                is_admin=is_admin,
                date=input.date,
                start_time=input.start_time,
                end_time=input.end_time,
            )
            if not is_admin:
                await sync_to_async(notify_admins_of_client_reschedule)(
                    actor=actor,
                    tenant=req.tenant,
                    zone=zone,
                    old_start=old_start,
                    old_end=old_end,
                    new_start=new_start,
                    new_end=new_end,
                    event=None,
                    request=req,
                    booked_count=0,
                    source="request",
                    unmoved_events=0,
                )
            fresh = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant", "retailer", "status", "timezone"
                ).get
            )(id=req.id)
            return build_mutation_response(
                types.RescheduleRequestResponse,
                success=True,
                message="Date changed."
                if is_admin
                else "Date changed. Ignite has been notified.",
                input_obj=input,
                request=fresh,
            )
        except (RescheduleError, GraphQLError) as e:
            return build_mutation_response(
                types.RescheduleRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_reschedule_events(
        self,
        info: strawberry.Info,
        input: inputs.BulkRescheduleEventsInput,
    ) -> types.BulkRescheduleEventsResponse:
        """Move up to 50 events by deltaDays or onto targetDate, preserving venue wall-clock times."""
        from events.client_reschedule import (
            RescheduleError,
            bulk_reschedule_events_sync,
        )
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        try:
            actor = await EventMutationService().get_user(info)
            is_admin = _is_admin_access(*await resolve_request_user_access(actor))
            result = await sync_to_async(bulk_reschedule_events_sync)(
                [str(eid) for eid in (input.event_ids or [])],
                delta_days=input.delta_days,
                target_date=input.target_date,
                reason=input.reason or "",
                user=actor,
                is_admin=is_admin,
            )
            moved = result.moved_count
            skipped = result.skipped_count
            if moved == 0:
                msg = (
                    f"No events were rescheduled ({skipped} skipped)."
                    if skipped
                    else "No events were rescheduled."
                )
            else:
                noun = "event" if moved == 1 else "events"
                msg = f"Rescheduled {moved} {noun}."
                if skipped:
                    msg += f" {skipped} skipped."
                if not is_admin and result.notified_tenants > 0:
                    msg += " Ignite has been notified."
            return build_mutation_response(
                types.BulkRescheduleEventsResponse,
                success=moved > 0,
                message=msg,
                input_obj=input,
                moved_count=moved,
                skipped_count=skipped,
                moved_event_ids=[strawberry.ID(eid) for eid in result.moved_event_ids],
                skipped_reasons=list(result.skipped_reasons),
            )
        except (RescheduleError, GraphQLError) as e:
            return build_mutation_response(
                types.BulkRescheduleEventsResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def suspend_event(
        self,
        info: strawberry.Info,
        input: inputs.SuspendEventInput,
    ) -> types.EventDetailResponse:
        """Suspend an event."""
        try:
            service = EventMutationService()
            user: User = await service.get_user(info)

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid event ID.")

            event: models.Event = await sync_to_async(models.Event.objects.get)(
                id=input.id
            )

            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=event.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to suspend events for this tenant."
                    )
                await refuse_distributor_write(
                    user, event.tenant_id, "suspend events"
                )

            suspended_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="suspended", tenant_id=event.tenant_id
            )
            event.status = suspended_status
            event.updated_by = user
            await sync_to_async(event.save)()
            await _notify_assigned_ambassadors_for_suspended_event(event.id)

            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event suspended successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.Event.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Event not found.",
                input_obj=input,
            )
        except models.EventStatus.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Suspended event status not found. Please ensure you have a status with slug 'suspended' for this tenant.",
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def archive_event(
        self,
        info: strawberry.Info,
        input: inputs.ArchiveEventInput,
    ) -> types.EventDetailResponse:
        """Archive an event."""
        try:
            service = EventMutationService()
            user: User = await service.get_user(info)

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid event ID.")

            event: models.Event = await sync_to_async(models.Event.objects.get)(
                id=input.id
            )

            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=event.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to archive events for this tenant."
                    )
                await refuse_distributor_write(
                    user, event.tenant_id, "archive events"
                )

            archived_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="archived", tenant_id=event.tenant_id
            )
            event.status = archived_status
            event.updated_by = user
            await sync_to_async(event.save)()

            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event archived successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.Event.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Event not found.",
                input_obj=input,
            )
        except models.EventStatus.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Archived event status not found. Please ensure you have a status with slug 'archived' for this tenant.",
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_event(
        self,
        info: strawberry.Info,
        input: inputs.ApproveEventInput,
    ) -> types.EventDetailResponse:
        """Approve an event."""
        try:
            service = EventMutationService()
            user: User = await service.get_user(info)

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid event ID.")

            event: models.Event = await sync_to_async(models.Event.objects.get)(
                id=input.id
            )

            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=event.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to approve events for this tenant."
                    )
                await refuse_distributor_write(
                    user, event.tenant_id, "approve events"
                )

            approved_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="approved", tenant_id=event.tenant_id
            )
            event.status = approved_status
            event.updated_by = user
            await sync_to_async(event.save)()

            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event approved successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.Event.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Event not found.",
                input_obj=input,
            )
        except models.EventStatus.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Approved event status not found. Please ensure you have a status with slug 'approved' for this tenant.",
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def decline_event(
        self,
        info: strawberry.Info,
        input: inputs.DeclineEventInput,
    ) -> types.EventDetailResponse:
        """Decline an event."""
        try:
            service = EventMutationService()
            user: User = await service.get_user(info)

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid event ID.")

            event: models.Event = await sync_to_async(models.Event.objects.get)(
                id=input.id
            )

            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=event.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to decline events for this tenant."
                    )
                await refuse_distributor_write(
                    user, event.tenant_id, "decline events"
                )

            declined_status = await sync_to_async(models.EventStatus.objects.get)(
                slug="declined", tenant_id=event.tenant_id
            )
            event.status = declined_status
            event.updated_by = user
            await sync_to_async(event.save)()

            return build_mutation_response(
                types.EventDetailResponse,
                success=True,
                message="Event declined successfully.",
                input_obj=input,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except models.Event.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Event not found.",
                input_obj=input,
            )
        except models.EventStatus.DoesNotExist:
            return build_mutation_response(
                types.EventDetailResponse,
                success=False,
                message="Declined event status not found. Please ensure you have a status with slug 'declined' for this tenant.",
                input_obj=input,
            )


class EventTypeMutationService(BaseMutationService):
    """Service for event type mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.EventType


@strawberry.type
class EventTypeMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_event_type(
        self,
        info: strawberry.Info,
        input: inputs.CreateEventTypeInput,
    ) -> types.EventTypeDetailResponse:
        """Create a new event type."""
        try:
            event_type: models.EventType = (
                await EventTypeMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.EventTypeDetailResponse,
                success=True,
                message="Event type created successfully.",
                input_obj=input,
                event_type=event_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_event_type(
        self,
        info: strawberry.Info,
        input: inputs.UpdateEventTypeInput,
    ) -> types.EventTypeDetailResponse:
        """Update an existing event type."""
        try:
            event_type: models.EventType = (
                await EventTypeMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.EventTypeDetailResponse,
                success=True,
                message="Event type updated successfully.",
                input_obj=input,
                event_type=event_type,
            )

        except GraphQLError as e:
            return build_mutation_response(
                types.EventTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class EventStatusMutationService(BaseMutationService):
    """Service for event status mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.EventStatus


@strawberry.type
class EventStatusMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_event_status(
        self,
        info: strawberry.Info,
        input: inputs.CreateEventStatusInput,
    ) -> types.EventStatusDetailResponse:
        """Create a new event status."""
        try:
            event_status: models.EventStatus = (
                await EventStatusMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.EventStatusDetailResponse,
                success=True,
                message="Event status created successfully.",
                input_obj=input,
                event_status=event_status,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventStatusDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_event_status(
        self,
        info: strawberry.Info,
        input: inputs.UpdateEventStatusInput,
    ) -> types.EventStatusDetailResponse:
        """Update an existing event status."""
        try:
            event_status: models.EventStatus = (
                await EventStatusMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.EventStatusDetailResponse,
                success=True,
                message="Event status updated successfully.",
                input_obj=input,
                event_status=event_status,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.EventStatusDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class LocationMutationService(BaseMutationService):
    """Service for location mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Location


@strawberry.type
class LocationMutations:
    @relay.mutation(permission_classes=[IsSparkAdminAccess])  # Ignite staff only — shared by every brand
    async def create_location(
        self,
        info: strawberry.Info,
        input: inputs.CreateLocationInput,
    ) -> types.LocationDetailResponse:
        """Create a new location."""
        try:
            location: models.Location = (
                await LocationMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.LocationDetailResponse,
                success=True,
                message="Location created successfully.",
                input_obj=input,
                location=location,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.LocationDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[IsSparkAdminAccess])  # Ignite staff only — shared by every brand
    async def update_location(
        self,
        info: strawberry.Info,
        input: inputs.UpdateLocationInput,
    ) -> types.LocationDetailResponse:
        """Update an existing location."""
        try:
            location: models.Location = (
                await LocationMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.LocationDetailResponse,
                success=True,
                message="Location updated successfully.",
                input_obj=input,
                location=location,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.LocationDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class ClientMutationService(BaseMutationService):
    """Service for client mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Client


@strawberry.type
class ClientMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_client(
        self,
        info: strawberry.Info,
        input: inputs.CreateClientInput,
    ) -> types.ClientDetailResponse:
        """Create a new client."""
        try:
            client: models.Client = (
                await ClientMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.ClientDetailResponse,
                success=True,
                message="Client created successfully.",
                input_obj=input,
                client=client,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ClientDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_client(
        self,
        info: strawberry.Info,
        input: inputs.UpdateClientInput,
    ) -> types.ClientDetailResponse:
        """Update an existing client."""
        try:
            client: models.Client = (
                await ClientMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.ClientDetailResponse,
                success=True,
                message="Client updated successfully.",
                input_obj=input,
                client=client,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ClientDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class DistributorMutationService(BaseMutationService):
    """Service for distributor mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Distributor


@strawberry.type
class DistributorMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_distributor(
        self,
        info: strawberry.Info,
        input: inputs.CreateDistributorInput,
    ) -> types.DistributorDetailResponse:
        try:
            """Create a new distributor."""
            distributor: models.Distributor = (
                await DistributorMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.DistributorDetailResponse,
                success=True,
                message="Distributor created successfully.",
                input_obj=input,
                distributor=distributor,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DistributorDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_distributor(
        self,
        info: strawberry.Info,
        input: inputs.UpdateDistributorInput,
    ) -> types.DistributorDetailResponse:
        """Update an existing distributor."""
        try:
            distributor: models.Distributor = (
                await DistributorMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.DistributorDetailResponse,
                success=True,
                message="Distributor updated successfully.",
                input_obj=input,
                distributor=distributor,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DistributorDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class RetailerMutationService(BaseMutationService):
    """Service for retailer mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Retailer


@strawberry.type
class RetailerMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_retailer(
        self,
        info: strawberry.Info,
        input: inputs.CreateRetailerInput,
    ) -> types.RetailerDetailResponse:
        """Create a new retailer."""
        try:
            retailer: models.Retailer = (
                await RetailerMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.RetailerDetailResponse,
                success=True,
                message="Retailer created successfully.",
                input_obj=input,
                retailer=retailer,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RetailerDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_retailer(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRetailerInput,
    ) -> types.RetailerDetailResponse:
        """Update an existing retailer."""
        try:
            retailer: models.Retailer = (
                await RetailerMutationService.process_create_or_update(
                    input=input,
                    info=info,
                )
            )
            return build_mutation_response(
                types.RetailerDetailResponse,
                success=True,
                message="Retailer updated successfully.",
                input_obj=input,
                retailer=retailer,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RetailerDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class ProductTypeMutationService(BaseMutationService):
    """Service for product type mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.ProductType


@strawberry.type
class ProductTypeMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_product_type(
        self,
        info: strawberry.Info,
        input: inputs.CreateProductTypeInput,
    ) -> types.ProductTypeDetailResponse:
        """Create a new product type."""
        try:
            product_type: models.ProductType = (
                await ProductTypeMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.ProductTypeDetailResponse,
                success=True,
                message="Product type created successfully.",
                input_obj=input,
                product_type=product_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_product_type(
        self,
        info: strawberry.Info,
        input: inputs.UpdateProductTypeInput,
    ) -> types.ProductTypeDetailResponse:
        """Update an existing product type."""
        try:
            product_type: models.ProductType = (
                await ProductTypeMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.ProductTypeDetailResponse,
                success=True,
                message="Product type updated successfully.",
                input_obj=input,
                product_type=product_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class ProductMutationService(BaseMutationService):
    """Service for product mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Product


async def _resolve_default_product_type_id(
    input: inputs.CreateProductInput, info: strawberry.Info
) -> int:
    """Get-or-create the per-tenant default "General" product type, returning
    its id. This lets a product be added with just a name — used by the
    simplified add-a-product flow and inline-add while building a recap. The
    tenant is resolved exactly the way the create path resolves it.
    """
    service = ProductMutationService.with_input(input)
    await service.set_user_and_tenant(info)

    @sync_to_async
    def _get_or_create() -> int:
        product_type, _ = models.ProductType.objects.get_or_create(
            tenant_id=service.tenant_id,
            name="General",
            defaults={"created_by": service.user},
        )
        return product_type.id

    return await _get_or_create()


@strawberry.type
class ProductMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_product(
        self,
        info: strawberry.Info,
        input: inputs.CreateProductInput,
    ) -> types.ProductDetailResponse:
        """Create a new product."""
        try:
            if input.image:
                input.image = (await file_sender(info)).file(
                    input.image, CATALOG_PICTURE_FOLDERS
                )
            # Product type is optional — fall back to the tenant's default.
            if not input.product_type_id:
                input.product_type_id = await _resolve_default_product_type_id(
                    input, info
                )
            product: models.Product = (
                await ProductMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.ProductDetailResponse,
                success=True,
                message="Product created successfully.",
                input_obj=input,
                product=product,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_product(
        self,
        info: strawberry.Info,
        input: inputs.UpdateProductInput,
    ) -> types.ProductDetailResponse:
        """Update an existing product."""
        old_image_path: str | None = None
        try:
            input.id = resolve_id_to_int(input.id)
        except (TypeError, ValueError, GraphQLError):
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message="Invalid product ID.",
                input_obj=input,
            )

        if input.image is not None:
            try:
                existing_product: models.Product = await sync_to_async(
                    models.Product.objects.get
                )(id=input.id)
                old_image_path = (
                    existing_product.image.name if existing_product.image else None
                )
                if input.image:
                    input.image = (await file_sender(info)).file(
                        input.image, CATALOG_PICTURE_FOLDERS, saved=[old_image_path]
                    )
            except models.Product.DoesNotExist:
                return build_mutation_response(
                    types.ProductDetailResponse,
                    success=False,
                    message="Product not found.",
                    input_obj=input,
                )
            except GraphQLError as e:
                return build_mutation_response(
                    types.ProductDetailResponse,
                    success=False,
                    message=str(e),
                    input_obj=input,
                )

        # product_type_id is optional on the shared input; on update, preserve
        # the product's current type when the caller omits it (don't null the
        # required FK). Falls back to the tenant default only if somehow unset.
        if not input.product_type_id:

            @sync_to_async
            def _existing_product_type_id() -> int | None:
                return (
                    models.Product.objects.filter(id=input.id)
                    .values_list("product_type_id", flat=True)
                    .first()
                )

            input.product_type_id = (
                await _existing_product_type_id()
            ) or await _resolve_default_product_type_id(input, info)

        try:
            product: models.Product = (
                await ProductMutationService.process_create_or_update(
                    input=input, info=info
                )
            )

            new_image_path = product.image.name if product.image else None
            if new_image_path and old_image_path and new_image_path != old_image_path:
                old_blob = await sync_to_async(spare_file_key)(
                    old_image_path, CATALOG_PICTURE_FOLDERS
                )
                if old_blob:
                    delete_blob(old_blob)

            return build_mutation_response(
                types.ProductDetailResponse,
                success=True,
                message="Product updated successfully.",
                input_obj=input,
                product=product,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def rename_catalog_label(
        self,
        info: strawberry.Info,
        input: inputs.RenameCatalogLabelInput,
    ) -> types.RenameCatalogLabelResponse:
        """Rename a product or product type and rewrite Products Sampled labels."""
        from recaps.rename_catalog_labels import rename_catalog_label

        user = info.context.request.user

        def _run() -> int:
            product_id = None
            product_type_id = None
            if input.product_id:
                product_id = resolve_id_to_int(input.product_id)
            if input.product_type_id:
                product_type_id = resolve_id_to_int(input.product_type_id)
            return rename_catalog_label(
                user=user,
                product_id=product_id,
                product_type_id=product_type_id,
                name=input.name,
            )

        try:
            recaps_updated = await sync_to_async(_run)()
        except (TypeError, ValueError, GraphQLError) as exc:
            return types.RenameCatalogLabelResponse(
                success=False,
                message=str(exc) or "Couldn't rename.",
                recaps_updated=0,
                client_mutation_id=getattr(input, "client_mutation_id", None),
            )
        noun = "recap" if recaps_updated == 1 else "recaps"
        return types.RenameCatalogLabelResponse(
            success=True,
            message=f"Renamed. {recaps_updated} {noun} updated.",
            recaps_updated=recaps_updated,
            client_mutation_id=getattr(input, "client_mutation_id", None),
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_product_archived(
        self,
        info: strawberry.Info,
        input: inputs.SetProductArchivedInput,
    ) -> types.ProductDetailResponse:
        """Archive or restore a SKU without breaking historical recap attribution."""
        from django.utils import timezone
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        service = ProductMutationService()
        try:
            user: User = await service.get_user(info)
            role_slug, is_staff, is_super, email = await resolve_request_user_access(
                user
            )
            is_admin = _is_admin_access(role_slug, is_staff, is_super, email)
            try:
                product_id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid product ID.")

            @sync_to_async
            def _toggle() -> models.Product:
                try:
                    product = models.Product.objects.select_related(
                        "product_type"
                    ).get(id=product_id)
                except models.Product.DoesNotExist:
                    raise GraphQLError("Product not found.")

                if not is_admin:
                    try:
                        user.get_tenant(tenant_id=product.tenant_id)
                    except Exception:
                        raise GraphQLError("Product not found.")

                target = bool(input.archived)
                now = timezone.now()
                product.is_archived = target
                product.archived_at = now if target else None
                product.updated_by = user
                product.save(
                    update_fields=[
                        "is_archived",
                        "archived_at",
                        "updated_by",
                        "updated_at",
                    ]
                )
                try:
                    from recaps.report_cache import bump_tenant_report_cache

                    bump_tenant_report_cache(product.tenant_id)
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 2476", exc_info=True)
                return product

            product = await _toggle()
            msg = (
                "SKU archived — hidden from new request and check-in pickers."
                if product.is_archived
                else "SKU restored to active request and check-in pickers."
            )
            return build_mutation_response(
                types.ProductDetailResponse,
                success=True,
                message=msg,
                input_obj=input,
                product=product,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_product(
        self,
        info: strawberry.Info,
        input: inputs.DeleteProductInput,
    ) -> types.ProductDetailResponse:
        """Delete a product and its associated image in GCS."""
        service = ProductMutationService()
        try:
            user: User = await service.get_user(info)
            is_spark_request = await service.is_admin_request(info, user=user)

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid product ID.")

            try:
                product: models.Product = await sync_to_async(
                    models.Product.objects.get
                )(id=input.id)
            except models.Product.DoesNotExist:
                raise GraphQLError("Product not found.")

            if not is_spark_request:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=product.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to delete products for this tenant."
                    )

            image_path = product.image.name if product.image else None
            await sync_to_async(product.delete)()
            old_blob = await sync_to_async(spare_file_key)(
                image_path, CATALOG_PICTURE_FOLDERS
            )
            if old_blob:
                delete_blob(old_blob)

            return build_mutation_response(
                types.ProductDetailResponse,
                success=True,
                message="Product deleted successfully.",
                input_obj=input,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except RestrictedError:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message="Cannot delete this SKU because historical requests or recaps reference it — archive it instead to hide it from new pickers.",
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.ProductDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class RequestTypeMutationService(BaseMutationService):
    """Service for request type mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.RequestType


@strawberry.type
class RequestTypeMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_request_type(
        self,
        info: strawberry.Info,
        input: inputs.CreateRequestTypeInput,
    ) -> types.RequestTypeDetailResponse:
        """Create a new request type."""
        try:
            request_type: models.RequestType = (
                await RequestTypeMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.RequestTypeDetailResponse,
                success=True,
                message="Request type created successfully.",
                input_obj=input,
                request_type=request_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_request_type(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRequestTypeInput,
    ) -> types.RequestTypeDetailResponse:
        """Update an existing request type."""
        try:
            request_type: models.RequestType = (
                await RequestTypeMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.RequestTypeDetailResponse,
                success=True,
                message="Request type updated successfully.",
                input_obj=input,
                request_type=request_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class BillingEntityMutationService(BaseMutationService):
    """Service for billing entity mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.BillingEntity


@strawberry.type
class BillingEntityMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_billing_entity(
        self,
        info: strawberry.Info,
        input: inputs.CreateBillingEntityInput,
    ) -> types.BillingEntityDetailResponse:
        """Create a new billing entity."""
        try:
            billing_entity: models.BillingEntity = (
                await BillingEntityMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.BillingEntityDetailResponse,
                success=True,
                message="Billing entity created successfully.",
                input_obj=input,
                billing_entity=billing_entity,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.BillingEntityDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_billing_entity(
        self,
        info: strawberry.Info,
        input: inputs.UpdateBillingEntityInput,
    ) -> types.BillingEntityDetailResponse:
        """Update an existing billing entity."""
        try:
            billing_entity: models.BillingEntity = (
                await BillingEntityMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.BillingEntityDetailResponse,
                success=True,
                message="Billing entity updated successfully.",
                input_obj=input,
                billing_entity=billing_entity,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.BillingEntityDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


@strawberry.type
class RequestStatusMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_request_status(
        self,
        info: strawberry.Info,
        input: inputs.CreateRequestStatusInput,
    ) -> types.RequestStatusDetailResponse:
        """Create a new request status."""
        try:
            request_status: models.RequestStatus = (
                await RequestStatusMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.RequestStatusDetailResponse,
                success=True,
                message="Request status created successfully.",
                input_obj=input,
                request_status=request_status,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestStatusDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_request_status(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRequestStatusInput,
    ) -> types.RequestStatusDetailResponse:
        """Update an existing request status."""
        try:
            request_status: models.RequestStatus = (
                await RequestStatusMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            return build_mutation_response(
                types.RequestStatusDetailResponse,
                success=True,
                message="Request status updated successfully.",
                input_obj=input,
                request_status=request_status,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestStatusDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


class RequestStatusMutationService(BaseMutationService):
    """Service for request status mutations"""

    def get_model(self) -> Model:
        """Get the model for the service"""
        return models.RequestStatus


class RequestMutationService(DistributorReadOnlyMixin, BaseMutationService):
    """Service for request mutations."""

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Request

    def _replace_request_products_sync(self, request: models.Request) -> None:
        """Replace request products synchronously when input provides a list."""
        products = getattr(self.input, "products", None)
        if products is None:
            return

        product_ids: list[int] = []
        for product_input in products:
            product_params = self._normalize_id_fields(product_input.to_dict())
            product_id = product_params.get("product_id")
            if product_id:
                product_ids.append(product_id)

        with transaction.atomic():
            models.RequestProduct.objects.filter(request_id=request.id).delete()
            for product_id in product_ids:
                request_product = models.RequestProduct(
                    request_id=request.id,
                    product_id=product_id,
                    tenant_id=request.tenant_id,
                )
                if self.user:
                    request_product.created_by = self.user
                    request_product.updated_by = self.user
                request_product.save()

    def _sync_request_store_manager(self, request: models.Request) -> None:
        """Reassign the selected store manager to the request when provided."""
        store_manager_id = getattr(self.input, "store_manager_id", None)
        if store_manager_id is None:
            return

        try:
            manager_id = resolve_id_to_int(store_manager_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid request store manager ID.")

        try:
            manager = models.RequestStoreManager.objects.get(id=manager_id)
        except models.RequestStoreManager.DoesNotExist:
            raise GraphQLError("Request store manager not found.")

        if manager.tenant_id and manager.tenant_id != request.tenant_id:
            raise GraphQLError("Request store manager belongs to a different tenant.")

        other_managers = models.RequestStoreManager.objects.filter(request_id=request.id)
        other_managers = other_managers.exclude(id=manager.id)
        if self.user:
            other_managers.update(request=None, updated_by=self.user)
        else:
            other_managers.update(request=None)

        manager.request = request
        if not manager.tenant_id:
            manager.tenant_id = request.tenant_id
        if self.user:
            manager.updated_by = self.user
        manager.save()

    async def _replace_request_products(self, request: models.Request) -> None:
        """Replace request products when input provides a list."""
        await sync_to_async(self._replace_request_products_sync)(request)

    def save_sync(self) -> models.Request:
        """Save a request synchronously so it can be composed inside transactions."""
        model_class = self.get_model()
        is_update: bool = hasattr(self.input, "id") and self.input.id is not None

        if is_update:
            model = model_class.objects.get(id=self.input.id)
            if self.user:
                setattr(model, "updated_by", self.user)
        else:
            model = model_class()
            if self.user:
                setattr(model, "created_by", self.user)
            if self.is_public and self.input.tenant_id:
                self.tenant_id = self.input.tenant_id

        params: dict[str, Any] = self.input.to_dict(
            ["tenant_id", "id", "store_manager_id", "co_brands"]
        )
        params = self._normalize_id_fields(params)
        self._refuse_other_brands_rows(model, params)
        for key, value in params.items():
            if not hasattr(model, key):
                continue
            if key == "store_number" and isinstance(value, str):
                value = value.strip() or None
            setattr(model, key, value)

        if hasattr(model, "tenant_id"):
            setattr(model, "tenant_id", self.tenant_id)

        _localize_model_times_to_own_tz(model)
        model.save()
        self._replace_request_products_sync(model)
        replace_request_co_brands(model, getattr(self.input, "co_brands", None))
        self._sync_request_store_manager(model)
        return model

    async def save(self) -> Model:
        """Save request and update related products if provided."""
        await self.validations()
        return await sync_to_async(self.save_sync)()


class RequestStoreManagerMutationService(BaseMutationService):
    """Service for request store manager mutations."""

    _request: models.Request | None = None
    _manager: models.RequestStoreManager | None = None

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.RequestStoreManager

    async def _get_manager(self) -> models.RequestStoreManager | None:
        """Fetch the store manager if an id was provided."""
        if self._manager:
            return self._manager
        manager_id = getattr(self.input, "id", None)
        if not manager_id:
            return None
        try:
            manager_id = resolve_id_to_int(manager_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid store manager ID.")
        try:
            self._manager = await sync_to_async(
                models.RequestStoreManager.objects.select_related("request").get
            )(id=manager_id)
            return self._manager
        except models.RequestStoreManager.DoesNotExist:
            raise GraphQLError("Request store manager not found.")

    async def _get_request(self) -> models.Request:
        """Resolve the request linked to the manager."""
        if self._request:
            return self._request

        request_id = getattr(self.input, "request_id", None)
        if request_id:
            try:
                request_id = resolve_id_to_int(request_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")
            try:
                request = await sync_to_async(models.Request.objects.get)(id=request_id)
            except models.Request.DoesNotExist:
                raise GraphQLError("Request not found.")
        else:
            manager = await self._get_manager()
            if manager and manager.request_id:
                request = manager.request
                setattr(self.input, "request_id", manager.request_id)
            else:
                request = None

        self._request = request
        return request

    async def set_user_and_tenant(self, info: strawberry.Info) -> "BaseMutationService":
        """Set user/tenant using the related request instead of tenant_id input."""
        self.info = info
        self.user = await self.get_user(info)
        self.is_spark_schema = await self.is_admin_request(info, user=self.user)
        request = await self._get_request()

        if request:
            self.tenant_id = request.tenant_id
        else:
            tenant_id = getattr(self.input, "tenant_id", None)
            if self.is_spark_schema and tenant_id:
                tenant_id = await self._resolve_tenant_without_membership(tenant_id)
                setattr(self.input, "tenant_id", tenant_id)
            else:
                tenant = await self.get_tenant(self.user, tenant_id)
                tenant_id = tenant.id

            if tenant_id is None:
                raise GraphQLError(
                    "Tenant ID is required when creating/updating a store manager without a request."
                )

            self.tenant_id = tenant_id

        await refuse_distributor_write(
            self.user, self.tenant_id, "change store managers"
        )
        return self

    async def _ensure_tenant_access(self, tenant_id: int) -> bool:
        """Validate that the user can operate on the request's tenant.

        ``is_spark_schema`` is the DB-backed admin check set in
        set_user_and_tenant. The old extra ``user.role.is_spark_admin``
        read is gone: it ignored IGNITE_ADMIN_EXCLUDE."""
        if self.is_spark_schema:
            return True

        try:
            await sync_to_async(self.user.get_tenant)(tenant_id=tenant_id)
        except Exception:
            raise GraphQLError(
                "You are not authorized to manage store managers for this tenant."
            )
        return False

    async def validations(self):
        """Validate request existence and tenant membership."""
        await super().validations()
        await self._get_manager()
        request = await self._get_request()
        tenant_id = request.tenant_id if request else self.tenant_id
        if tenant_id is None:
            raise GraphQLError("Tenant could not be resolved for store manager.")
        is_admin = await self._ensure_tenant_access(tenant_id)
        self.tenant_id = tenant_id

        manager = await self._get_manager()
        if (
            manager
            and manager.tenant_id
            and tenant_id
            and manager.tenant_id != tenant_id
            and not is_admin
        ):
            raise GraphQLError("You cannot move store managers to a different tenant.")


@strawberry.type
class PublicRequestMutations:
    @relay.mutation
    async def create_request_by_url(
        self,
        info: strawberry.Info,
        input: inputs.CreateRequestWithDependenciesInput,
        request_url_name: str,
    ) -> types.RequestDetailResponse:
        """Create a new request with dependencies by URL."""
        try:
            service: RequestWithDependenciesMutationService = (
                RequestWithDependenciesMutationService.with_input(input=input)
            )
            service.set_is_public(True)
            await check_pace(info)
            # The form's web name decides the brand, whatever the input says.
            await service.set_tenant_from_request_url_name(
                request_url_name=request_url_name
            )
            tenant_for_gate = await sync_to_async(
                lambda: Tenant.objects.filter(id=service.tenant_id).first()
            )()
            refuse_closed_brand(tenant_for_gate)
            # Torch's public spark-form, plus brands with auto_approve_requests
            # on. Everyone else stays pending until a human approves.
            if should_auto_approve_public_request(
                request_url_name, tenant_for_gate
            ) or tenant_auto_approves_requests(tenant_for_gate):
                service.auto_approve = True
            request: models.Request = await service.save()
            request_with_relations: models.Request = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant",
                    "timezone",
                    "request_type",
                    "retailer__location__state",
                    "distributor__location__state",
                    "state",
                )
                .prefetch_related("request_product__product")
                .get
            )(id=request.id)
            location = await _resolve_request_location(request_with_relations)
            # Torch public spark-form only. Binny bulk / admin creates skip
            # this path. Sheets miss must never 500 the form.
            try:
                await sync_to_async(append_torch_public_form_row)(
                    request_with_relations, request_url_name
                )
            except Exception:
                logger.warning(
                    "torch public-form sheet append failed for request=%s",
                    getattr(request_with_relations, "id", None),
                    exc_info=True,
                )
            if should_auto_approve_public_request(
                request_url_name, getattr(request_with_relations, "tenant", None)
            ):
                await _materialize_approved_event_for_request(
                    request_with_relations, None
                )
                try:
                    await sync_to_async(models.RequestActivityLog.objects.create)(
                        tenant=request_with_relations.tenant,
                        request=request_with_relations,
                        kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                        actor_user=None,
                        summary="Public Torch form · auto-approved",
                        metadata={"from": "pending", "to": "approved"},
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 3078", exc_info=True)
                await _notify_torch_portal_request_approved(
                    request_with_relations, location, delay_seconds=1, public_form=True
                )
                return build_mutation_response(
                    types.RequestDetailResponse,
                    success=True,
                    message="Request created successfully.",
                    input_obj=input,
                    request=await sync_to_async(form_answer)(request_with_relations),
                )
            if tenant_auto_approves_requests(request_with_relations.tenant):
                # Same side effects as an Approvals click; no client approver
                # / RMM routing mail since there's nothing left to approve.
                await _materialize_approved_event_for_request(
                    request_with_relations, None
                )
                await _log_request_auto_approved(
                    request_with_relations, "Public form · auto-approved"
                )
                request_with_relations = await _stamp_external_request_state(
                    request_with_relations
                )
                await _notify_requestor_for_request_auto_approved(
                    request_with_relations, location, delay_seconds=1, public_form=True
                )
                return build_mutation_response(
                    types.RequestDetailResponse,
                    success=True,
                    message="Request created successfully.",
                    input_obj=input,
                    request=await sync_to_async(form_answer)(request_with_relations),
                )
            await _notify_notification_group_users_for_request_created(
                request_with_relations, location, delay_seconds=0
            )
            # NB: the dedicated client-submission alert
            # (`_notify_spark_admins_for_client_request`) is intentionally NOT
            # fired on this public request-by-URL path — the Ignite team is
            # already looped in via the RMM routing email below (or the
            # Ignite-only unroutable fallback). The alert is reserved for the
            # authenticated client-portal path, where it's the belt-and-
            # suspenders companion to the auto-approval email.
            # Per-tenant state-based RMM routing (LD only today). The
            # helper sets request.rmm_asigned_id + returns the TO email
            # list (the RMMs whose territory matches the request state).
            # When no state can be resolved, returns (None, []) — we
            # then send an Ignite-only email so the team can re-route
            # manually instead of fanning the request out to every LD
            # reviewer (the old behavior, which caused REQ-925 to go to
            # Lauren when the address didn't parse a state).
            assigned_rmm, rmm_emails = await assign_rmm_for_request(
                request_with_relations, request_url_name
            )
            if rmm_emails:
                await _notify_rmm_for_request_created(
                    request_with_relations,
                    location,
                    rmm_emails,
                    assigned_rmm,
                )
                # Refresh the in-memory model so the requestor email
                # below picks up the freshly-set rmm_asigned (used in
                # the 'routed to {name}' line).
                request_with_relations = await sync_to_async(
                    models.Request.objects.select_related(
                        "tenant", "timezone", "request_type",
                        "retailer__location__state",
                        "distributor__location__state",
                        "rmm_asigned",
                    ).get
                )(id=request_with_relations.id)
            elif request_url_name in ROUTED_TENANT_SLUGS:
                # Tenant uses RMM routing but we couldn't determine a
                # state — surface this to the Ignite team only, with a
                # subject hint that it needs manual triage. No
                # client-side RMMs get spammed; whoever picks it up
                # forwards manually.
                await _notify_ignite_for_unroutable_request(
                    request_with_relations, location
                )
            request_with_relations = await _stamp_external_request_state(
                request_with_relations
            )
            await _notify_requestor_for_request_created(
                request_with_relations, location, delay_seconds=2, public_form=True
            )
            try:
                from pilot.webhooks import dispatch_webhook_event

                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=request_with_relations.tenant_id,
                    event_type="request.created",
                    data={
                        "requestUuid": str(request_with_relations.uuid),
                        "storeName": (
                            getattr(
                                getattr(request_with_relations, "retailer", None),
                                "name",
                                None,
                            )
                            or getattr(request_with_relations, "retailer_name", None)
                            or request_with_relations.name
                            or ""
                        ),
                        "address": request_with_relations.address or "",
                        "date": (
                            request_with_relations.date.date().isoformat()
                            if hasattr(request_with_relations.date, "date")
                            else (
                                request_with_relations.date.isoformat()
                                if request_with_relations.date
                                else ""
                            )
                        ),
                        "status": (
                            getattr(
                                getattr(request_with_relations, "status", None),
                                "name",
                                "",
                            )
                            or ""
                        ),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.warning("events.mutations: non-fatal side-effect failed near line 3204", exc_info=True)

            return build_mutation_response(
                types.RequestDetailResponse,
                success=True,
                message="Request created successfully.",
                input_obj=input,
                request=await sync_to_async(form_answer)(request_with_relations),
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


async def _stamp_external_request_state(
    request: models.Request,
) -> models.Request:
    """Stamp state from the address (+ RMM when unassigned), re-sync the sheet.

    assign_rmm_for_request sets the RMM but NOT request.state — and the RMMs
    filter their sheet by the Market/State column, so external-form requests
    (a shortened form with no state field) showed a blank Market and fell out
    of their view. Also assigns the RMM if assign_rmm couldn't (e.g. a tenant
    routing via default_external_rmm). Best-effort: never fails the create.
    Returns the refreshed request.
    """
    try:
        from events.routing import route_request_sync

        await sync_to_async(route_request_sync)(request)
        # Re-sync unconditionally: nothing stamped (state never resolved) is
        # when the row is most likely missing.
        request = await sync_to_async(
            models.Request.objects.select_related(
                "tenant", "timezone", "request_type",
                "retailer__location__state",
                "distributor__location__state",
                "state", "rmm_asigned",
            ).get
        )(id=request.id)
        from utils.sheets_mirror import schedule_request_sheet_mirror

        await sync_to_async(schedule_request_sheet_mirror)(request)
    except Exception:
        logger.warning(
            "external-form state stamp failed for request=%s",
            getattr(request, "id", None),
            exc_info=True,
        )
    return request


async def _log_request_auto_approved(request: models.Request, summary: str) -> None:
    try:
        await sync_to_async(models.RequestActivityLog.objects.create)(
            tenant=request.tenant,
            request=request,
            kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
            actor_user=None,
            summary=summary,
            metadata={"from": "pending", "to": "approved"},
        )
    except Exception:  # noqa: BLE001
        logger.warning("events.mutations: non-fatal side-effect failed near line 3271", exc_info=True)


def _localize_naive_to_offset(value, offset_minutes):
    """Interpret a NAIVE datetime in a fixed UTC offset (minutes); pass
    aware datetimes and ``None`` through unchanged.

    The FE is supposed to bake the venue's DST-aware UTC offset into each
    request timestamp before posting. When a form path can't resolve the
    offset it posts a naive ``...T09:00:00`` — Strawberry keeps it naive and
    Django then stores it as UTC, so it reads back shifted by the offset (a
    9 AM Central demo surfaced as 4 AM — REQ-1514). Localizing a naive value
    in the request's own (already-DST-resolved) TimeZone offset reproduces
    what the client should have sent; an aware value from a correct client is
    left untouched, so this only ever repairs the broken path.
    """
    if value in (None, "") or offset_minutes is None:
        return value

    fixed = datetime.timezone(datetime.timedelta(minutes=offset_minutes))

    # Datetime path (a Strawberry-parsed / future-proof caller).
    if isinstance(value, datetime.datetime):
        return value if value.utcoffset() is not None else value.replace(tzinfo=fixed)

    # String path: the request inputs are declared `str`, so ISO strings reach
    # us un-parsed (Django coerces on save). Parse it; if it carries no UTC
    # offset, stamp the request tz's offset so Django stores the intended
    # wall-clock instant. Anything that isn't an ISO datetime (a bare date, a
    # malformed value) is left for Django to handle unchanged.
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return value
        if parsed.utcoffset() is not None:
            return value
        return parsed.replace(tzinfo=fixed).isoformat()

    return value


# Wall-clock time fields that the FE bakes the venue's UTC offset into before
# posting. Event carries an extra ``new_end_time``; the others are shared by
# Request and Event.
_LOCALIZABLE_TIME_ATTRS = ("date", "start_time", "end_time", "new_end_time")


def _localize_model_times_to_own_tz(model) -> None:
    """Localize a model's NAIVE wall-clock time fields to its OWN timezone.

    Backend safety net for every request/event write path. The FE is supposed
    to bake the venue's DST-aware UTC offset into each time before posting; a
    form path that can't resolve the offset posts a naive ``...T09:00:00`` that
    Django then stores as UTC, so it reads back shifted (a 9 AM Central demo
    surfaced as 4 AM — REQ-1514). We resolve the model's own ``TimeZone`` offset
    and re-stamp only the naive fields; aware values from a correct client pass
    through untouched, so this only ever repairs the broken path. Models without
    a ``timezone_id`` (Client, Distributor, ...) are left alone.

    Assumes the FE convention that a naive time is LOCAL wall-clock, never
    naive-UTC — which holds across every request/event form (all go through
    ``buildRequestDateTimes``). Mutates ``model`` in place; call it immediately
    before ``.save()``.
    """
    tz_id = getattr(model, "timezone_id", None)
    if not tz_id:
        return
    tz_row = models.TimeZone.objects.filter(id=tz_id).first()
    offset = getattr(tz_row, "offset", None)
    if offset is None:
        return
    for attr in _LOCALIZABLE_TIME_ATTRS:
        if hasattr(model, attr):
            setattr(
                model, attr, _localize_naive_to_offset(getattr(model, attr), offset)
            )


class RequestWithDependenciesMutationService(DistributorReadOnlyMixin, BaseMutationService):
    """Service for request with dependencies mutations."""

    auto_approve: bool = False

    def get_model(self) -> Model:
        """Get the model for the service."""
        return models.Request

    def _save_sync(self, params: dict[str, Any]) -> models.Request:
        """Synchronous save method to handle transaction."""
        if "ba_count" in params:
            try:
                normalized = normalize_ba_count(params.get("ba_count"))
            except BaCountError as exc:
                raise GraphQLError(str(exc)) from exc
            if normalized is None:
                params.pop("ba_count", None)
            else:
                params["ba_count"] = normalized
        with transaction.atomic():
            store_manager_id = params.pop("store_manager_id", None)
            self._refuse_other_brands_rows(models.Request(), params)
            # Create the request
            request = models.Request(**params)
            if self.user:
                request.created_by = self.user

            if self.is_public and self.input.tenant_id:
                request.tenant_id = self.input.tenant_id
            elif self.tenant_id:
                request.tenant_id = self.tenant_id

            # auto_approve wins over is_public so the Torch public form can
            # land approved. Other public spark-forms never set auto_approve.
            if self.auto_approve:
                approval_status = models.RequestStatus.objects.get_by_slug(
                    slug="approved", tenant=request.tenant_id
                )
                if not approval_status:
                    raise GraphQLError(
                        "Approval status not found. Please ensure you have a status with slug 'approved'."
                    )
                request.status = approval_status
                if self.user:
                    request.approved_by = self.user
            elif self.is_public:
                pending_status = models.RequestStatus.objects.get_by_slug(
                    slug="pending", tenant=request.tenant_id
                )
                if not pending_status:
                    raise GraphQLError(
                        "Pending status not found. Please ensure you have a status with slug 'pending'."
                    )
                request.status = pending_status
            else:
                pending_status = models.RequestStatus.objects.get_by_slug(
                    slug="pending", tenant=request.tenant_id
                )
                if not pending_status:
                    raise GraphQLError(
                        "Pending status not found. Please ensure you have a status with slug 'pending'."
                    )
                request.status = pending_status

            # Localize naive wall-clock times to the request's OWN timezone
            # before persisting (repairs a form path that couldn't resolve the
            # venue's UTC offset; aware values pass through untouched).
            _localize_model_times_to_own_tz(request)

            if not (getattr(request, "retailer_name", None) or "").strip():
                fallback_retailer_name = ""
                if getattr(request, "retailer_id", None):
                    fallback_retailer_name = (
                        models.Retailer.objects.filter(id=request.retailer_id)
                        .values_list("name", flat=True)
                        .first()
                        or ""
                    ).strip()
                if not fallback_retailer_name and getattr(request, "name", None):
                    fallback_retailer_name = re.sub(
                        r"\s*·\s*\d{4}-\d{2}-\d{2}(?:\s*\(\d+/\d+\))?\s*$",
                        "",
                        str(request.name),
                    ).strip()
                if fallback_retailer_name:
                    request.retailer_name = fallback_retailer_name[:50]
            elif getattr(request, "retailer_name", None):
                request.retailer_name = str(request.retailer_name).strip()[:50]

            if not (getattr(request, "retailer_address", None) or "").strip() and (
                getattr(request, "address", None) or ""
            ).strip():
                request.retailer_address = str(request.address).strip()

            request.save()

            if store_manager_id:
                try:
                    manager = models.RequestStoreManager.objects.get(
                        id=store_manager_id
                    )
                except models.RequestStoreManager.DoesNotExist:
                    raise GraphQLError("Request store manager not found.")

                if manager.tenant_id != request.tenant_id and (
                    manager.tenant_id or self.is_public
                ):
                    raise GraphQLError(
                        "Request store manager belongs to a different tenant."
                    )

                manager.request = request
                if not manager.tenant_id:
                    manager.tenant_id = request.tenant_id
                if self.user:
                    manager.updated_by = self.user
                manager.save()

            # Create details
            if self.input.details:
                for detail_input in self.input.details:
                    detail_params = detail_input.to_dict()
                    detail = models.RequestDetail(**detail_params)
                    detail.request = request
                    detail.tenant_id = request.tenant_id
                    if self.user:
                        detail.created_by = self.user
                    detail.save()

            # Create products
            if self.input.products:
                for product_input in self.input.products:
                    product_params = self._normalize_id_fields(product_input.to_dict())
                    product = models.RequestProduct(**product_params)
                    product.request = request
                    product.tenant_id = request.tenant_id
                    if self.user:
                        product.created_by = self.user
                    product.save()

            replace_request_co_brands(request, getattr(self.input, "co_brands", None))
            return request

    async def save(self) -> models.Request:
        """Save the request with dependencies."""
        # validate the input
        await self.validations()

        if self.user:
            role = getattr(self.user, "role", None)
            self.auto_approve = await role.is_client if role else False

        # set the parameters
        params: dict[str, Any] = self.input.to_dict(
            # notify_requestor is a create-time option, not a Request field.
            ["tenant_id", "id", "details", "products", "notify_requestor", "co_brands"]
        )
        params = self._normalize_id_fields(params)

        return await sync_to_async(self._save_sync)(params)


async def _resolve_request_location(
    request: models.Request,
) -> models.Location | None:
    def _get_location() -> models.Location | None:
        req = models.Request.objects.select_related(
            "location",
            "retailer__location",
            "distributor__location",
        ).get(id=request.id)
        if req.location_id:
            return req.location
        if req.retailer and req.retailer.location_id:
            return req.retailer.location
        if req.distributor and req.distributor.location_id:
            return req.distributor.location
        return None

    return await sync_to_async(_get_location)()


async def _notify_notification_group_users_for_request(
    request: models.Request,
    location: models.Location | None,
) -> None:
    if not location:
        return

    group_ids = await _resolve_notification_group_ids(
        location=location,
        tenant_id=request.tenant_id,
    )
    if not group_ids:
        return

    to_emails = await sync_to_async(list)(
        models.NotificationGroupUser.objects.filter(
            hears_about_brand(request),
            notification_group_id__in=group_ids,
            user__is_active=True,
            user__tenanted_users__tenant_id=request.tenant_id,
            user__tenanted_users__is_active=True,
        )
        .exclude(user__email__isnull=True)
        .exclude(user__email="")
        .values_list("user__email", flat=True)
        .distinct()
    )
    tenant = await sync_to_async(lambda: request.tenant)()
    to_emails = apply_outbound_policy(
        list(to_emails),
        tenant=tenant,
        kind="generic",
        merge_internal=False,
    )
    if not to_emails:
        return

    mailer = RequestorRequestApprovedMailer(
        request=request,
        location=location,
        to_emails=to_emails,
    )
    await sync_to_async(mailer.send)()


async def _notify_notification_group_users_for_request_created(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
) -> None:
    if not location:
        return

    group_ids = await _resolve_notification_group_ids(
        location=location,
        tenant_id=request.tenant_id,
    )
    if not group_ids:
        return

    recipients = await sync_to_async(list)(
        models.NotificationGroupUser.objects.filter(
            hears_about_brand(request),
            notification_group_id__in=group_ids,
            user__is_active=True,
            user__tenanted_users__tenant_id=request.tenant_id,
            user__tenanted_users__is_active=True,
        )
        .exclude(user__email__isnull=True)
        .exclude(user__email="")
        .values("user__email", "user__first_name", "user__last_name")
        .distinct()
    )
    if not recipients:
        return

    tenant = await sync_to_async(lambda: request.tenant)()
    for recipient in recipients:
        recipient_email = (recipient.get("user__email") or "").strip()
        if not recipient_email:
            continue
        kept = apply_outbound_policy(
            [recipient_email],
            tenant=tenant,
            kind="generic",
            merge_internal=False,
        )
        if not kept:
            continue
        first_name = (recipient.get("user__first_name") or "").strip()
        last_name = (recipient.get("user__last_name") or "").strip()
        recipient_name = " ".join([part for part in [first_name, last_name] if part])
        if not recipient_name:
            recipient_name = recipient_email

        mailer = RequestCreatedNotificationMailer(
            request=request,
            location=location,
            to_emails=[recipient_email],
            recipient_name=recipient_name,
        )
        await sync_to_async(mailer.send)(delay_seconds=delay_seconds)


async def _notify_spark_admins_for_client_request(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
) -> None:
    """Independent heads-up to the Ignite team the moment a client files a
    request from their own portal login.

    Deliberately separate from the auto-approval email
    (`_notify_requestor_for_request_auto_approved`, which also CCs the Ignite
    team): the two paths are belt-and-suspenders for each other, so if one
    ever fails to build or send, the team still gets notified a client
    submitted. Best-effort — a mail failure here must NEVER break the create.
    """
    try:
        tenant = await sync_to_async(lambda: request.tenant)()
        ignite_team = await _get_request_cc_emails_async(tenant=tenant)
        # A brand's auto-approval CC list already gets the approval email.
        already_copied = {
            e.lower()
            for e in await sync_to_async(
                lambda: tenant_request_cc_emails(tenant)
            )()
        }
        ignite_team = [e for e in ignite_team if e.lower() not in already_copied]
        ignite_team = omit_famus_event_submission_skips(ignite_team, tenant)
        if not ignite_team:
            return
        status_slug = await sync_to_async(
            lambda: (getattr(getattr(request, "status", None), "slug", "") or "")
        )()
        mailer = ClientRequestCreatedNotificationMailer(
            request=request,
            location=location,
            to_emails=ignite_team,
            auto_approved=(status_slug == "approved"),
        )
        await sync_to_async(mailer.send)(delay_seconds=delay_seconds)
    except Exception:
        logger.exception(
            "Client-submission alert failed for request %s",
            getattr(request, "id", None),
        )


async def _notify_rmm_for_request_created(
    request: models.Request,
    location: models.Location | None,
    to_emails: list[str],
    assigned_rmm,
) -> None:
    """Send the routing email to the territory's RMM(s) and CC the
    Ignite team."""
    rmm_first = (
        (getattr(assigned_rmm, "first_name", None) or "").strip()
        or (assigned_rmm.email.split("@")[0] if assigned_rmm else "team")
    )
    state_code = extract_state_code(getattr(request, "address", None))
    # CC the whole Ignite team (ops CC + every spark-admin + every active
    # @igniteproductions.co user) on the incoming-request routing email, minus
    # anyone already on the To: line so they aren't doubled up.
    to_lower = {(t or "").strip().lower() for t in to_emails}
    tenant = await sync_to_async(lambda: request.tenant)()
    cc_emails = [
        e for e in await _get_request_cc_emails_async(tenant=tenant) if e.lower() not in to_lower
    ]
    mailer = RmmAssignedRequestMailer(
        request=request,
        location=location,
        to_emails=to_emails,
        cc_emails=cc_emails or ignite_review_cc(),
        rmm_first_name=rmm_first,
        state_code=state_code,
    )
    await sync_to_async(mailer.send)()


async def _notify_ignite_for_unroutable_request(
    request: models.Request,
    location: models.Location | None,
) -> None:
    """Send an Ignite-only email when state-based routing falls through.

    Used when a tenant has territory routing configured (LD today) but
    we can't resolve a state from the request — typically an incomplete
    address. We send the same `RmmAssignedRequestMailer` envelope but
    to Ignite only, with a hint up top about manual triage. The email
    template renders the existing fields fine; the
    `unroutable_reason` context flag is read by the template to show
    a yellow callout above the buttons.
    """
    tenant = await sync_to_async(lambda: request.tenant)()
    ignite_team = await _get_request_cc_emails_async(tenant=tenant)
    mailer = RmmAssignedRequestMailer(
        request=request,
        location=location,
        to_emails=ignite_team or ignite_review_cc(),
        cc_emails=[],
        rmm_first_name="team",
        state_code=None,
    )
    # The mailer's envelope() context includes the request — we just
    # pull the subject through and let the template render normally.
    # Subject is prefixed by `RmmAssignedRequestMailer.envelope()` so
    # we don't need to override it here; the missing state_code line
    # in the email body already signals the issue clearly enough.
    await sync_to_async(mailer.send)()


async def _notify_requestor_for_request_created(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
    public_form: bool = False,
) -> None:
    requestor_email = await _resolve_requestor_email(request)
    if public_form:
        requestor_email = typed_address(requestor_email)
    if not requestor_email:
        return

    request.requestor_email = requestor_email
    mailer = RequestorRequestCreatedMailer(
        request=request,
        location=location,
        to_emails=[requestor_email],
        listed_only=public_form,
    )
    await sync_to_async(mailer.send)(delay_seconds=delay_seconds)


def _get_request_review_copy_emails(exclude_email: str | None = None) -> list[str]:
    configured_emails = getattr(settings, "REQUEST_REVIEW_COPY_EMAILS", []) or []
    normalized_exclude = (exclude_email or "").strip().lower()
    unique_emails: list[str] = []
    seen_emails: set[str] = set()

    for email in configured_emails:
        normalized_email = (email or "").strip()
        if not normalized_email:
            continue
        key = normalized_email.lower()
        if key == normalized_exclude or key in seen_emails:
            continue
        seen_emails.add(key)
        unique_emails.append(normalized_email)

    return unique_emails


def _get_spark_admin_emails() -> list[str]:
    """Every active Spark admin's email. Used so any new admin we add
    is automatically copied on every request approval — no settings
    file edit, no code change. `IGNITE_REVIEW_CC` (env) still fronts
    the list; this folds in anyone else with role=spark-admin.

    The result is run through ``suppress_cc`` so a removed team member on
    CC_SUPPRESS_EMAILS is dropped even if their DB row still carries the
    spark-admin role (every consumer of this roll-up inherits the suppression)."""
    from tenants.models import Role
    from django.contrib.auth import get_user_model

    User = get_user_model()
    try:
        emails = list(
            User.objects.filter(
                role__slug=Role.SPARK_ADMIN_SLUG,
                is_active=True,
            )
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )
    except Exception:
        return []
    return suppress_cc([e.strip() for e in emails if (e or "").strip()])


async def _get_spark_admin_emails_async() -> list[str]:
    return await sync_to_async(_get_spark_admin_emails)()


def _get_ignite_domain_emails() -> list[str]:
    """Every active user whose email is @igniteproductions.co — the broad
    "Ignite team" set. A superset of the role=spark-admin roll-up: a teammate
    who is an Ignite admin by DOMAIN (the admin-access model treats any
    @igniteproductions.co address as an admin) but doesn't carry the
    spark-admin role slug is still copied. So adding a new Ignite person needs
    no settings edit or code change — an @igniteproductions.co login is enough."""
    from utils.graphql.permissions import trusted_ignite_domain_users

    # Only TRUSTED Ignite-domain accounts (active, verified, client/spark-admin
    # role): a self-registered lookalike must never be CC'd brand requests.
    try:
        emails = list(
            trusted_ignite_domain_users()
            .exclude(email__isnull=True)
            .exclude(email__exact="")
            .values_list("email", flat=True)
        )
    except Exception:
        return []
    return [e.strip() for e in emails if (e or "").strip()]


def _get_request_cc_emails(
    exclude_email: str | None = None,
    tenant=None,
) -> list[str]:
    """The full CC set copied on EVERY request + approval/decline email: the
    configured review-copy list, the hardcoded Ignite ops CC, every active
    role=spark-admin, AND every active @igniteproductions.co user. Deduped
    (case-insensitive), suppression-filtered, and with ``exclude_email``
    (usually the To: recipient) dropped so no one CC's themselves.

    Single source of truth so the whole Ignite team is looped in on every
    request that comes in and every approval/decline that goes out — instead
    of each flow assembling its own narrower list. Standing internal addresses
    (``merge_always_include_internal``) are appended last so a tenant or an
    env list cannot drop them."""
    normalized_exclude = (exclude_email or "").strip().lower()
    combined = (
        list(_get_request_review_copy_emails(exclude_email=exclude_email))
        + ignite_review_cc()
        + _get_spark_admin_emails()
        + _get_ignite_domain_emails()
    )
    deduped: list[str] = []
    seen: set[str] = set()
    for email in combined:
        normalized = (email or "").strip()
        if not normalized:
            continue
        key = normalized.lower()
        if key == normalized_exclude or key in seen:
            continue
        seen.add(key)
        deduped.append(normalized)
    from events.outbound_policy import apply_outbound_policy

    return apply_outbound_policy(
        deduped,
        tenant=tenant,
        kind="generic",
        exclude_email=exclude_email,
    )


async def _get_request_cc_emails_async(
    exclude_email: str | None = None,
    tenant=None,
) -> list[str]:
    return await sync_to_async(_get_request_cc_emails)(exclude_email, tenant=tenant)


async def _notify_requestor_for_request_approved(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
    approver_email_fallback: str | None = None,
) -> None:
    requestor_email = await _resolve_requestor_email(request)
    if not requestor_email:
        return

    request.requestor_email = requestor_email
    # CC the whole Ignite team on every approval — configured review CC, the
    # ops CC, every active spark-admin, AND every active @igniteproductions.co
    # user — deduped against the requestor so no one CC's themselves. New
    # Ignite teammates are picked up automatically (no settings/code change).
    tenant = await sync_to_async(lambda: request.tenant)()
    copy_emails = await _get_request_cc_emails_async(
        exclude_email=requestor_email, tenant=tenant
    )
    mailer = RequestorRequestApprovedMailer(
        request=request,
        location=location,
        to_emails=[requestor_email],
        cc_emails=copy_emails,
        approver_email_fallback=approver_email_fallback,
    )
    await sync_to_async(mailer.send)(delay_seconds=delay_seconds)


async def _notify_requestor_for_request_declined(
    request: models.Request,
    location: models.Location | None,
    reviewed_by_name: str | None = None,
    reviewed_by_email: str | None = None,
    delay_seconds: int | float | None = None,
) -> None:
    requestor_email = await _resolve_requestor_email(request)
    if not requestor_email:
        return

    request.requestor_email = requestor_email
    # Loop the whole Ignite team in on declines too (was: review-copy only) so
    # the same recipients see the request come in, get approved, or declined.
    tenant = await sync_to_async(lambda: request.tenant)()
    copy_emails = await _get_request_cc_emails_async(
        exclude_email=requestor_email, tenant=tenant
    )
    mailer = RequestorRequestDeclinedMailer(
        request=request,
        location=location,
        to_emails=[requestor_email],
        cc_emails=copy_emails,
        reviewed_by_name=reviewed_by_name,
        reviewed_by_email=reviewed_by_email,
    )
    await sync_to_async(mailer.send)(delay_seconds=delay_seconds)


async def _push_requestor_for_request_verdict(
    request: models.Request,
    *,
    approved: bool,
    decline_reason: str | None = None,
) -> None:
    """Push the approve / decline outcome to the requestor's mobile.

    Best-effort. Finds the User by the request's `requestor_email`
    (falls back to created_by) and fires the existing send-push helper
    via the django-rq queue. Email delivery is handled separately by
    `_notify_requestor_for_request_approved` / _declined; this is
    additive — mobile users who'd otherwise have to refresh the app
    get a real-time ping.

    Swallows every exception so a push hiccup doesn't roll back the
    approve/decline (the email + status change still ship).
    """
    try:
        from ambassadors.push import enqueue_push

        recipient_email = (
            getattr(request, "requestor_email", None)
            or ""
        ).strip().lower()
        recipient_user_id: int | None = None
        if recipient_email:
            recipient_user_id = await sync_to_async(
                lambda: User.objects.filter(email__iexact=recipient_email)
                .values_list("id", flat=True)
                .first()
            )()
        if not recipient_user_id:
            recipient_user_id = getattr(request, "created_by_id", None)
        if not recipient_user_id:
            return

        venue = (getattr(request, "retailer_name", None) or "").strip()
        name = (
            getattr(request, "name", None)
            or venue
            or f"Request R-{str(getattr(request, 'uuid', ''))[-4:].upper()}"
        )[:80]

        if approved:
            title = "Request approved"
            body = f"{name} is approved. Ignite ops will staff it."
        else:
            reason = (decline_reason or "").strip()
            title = "Request declined"
            body = (
                f"{name} was declined."
                + (f" Reason: {reason}" if reason else "")
            )[:200]

        enqueue_push(
            recipient_user_id,
            title=title,
            body=body,
            data={
                "screen": "request",
                "requestUuid": str(getattr(request, "uuid", "")),
                "verdict": "approved" if approved else "declined",
            },
        )
    except Exception:
        logger.exception(
            "push requestor verdict notify failed for request_id=%s",
            getattr(request, "id", None),
        )


async def _send_auto_approved_mail(
    request: models.Request,
    location: models.Location | None,
    requestor_email: str,
    lists: tuple[list[str], list[str]],
    delay_seconds: int | float | None,
    public_form: bool,
    **look: Any,
) -> None:
    """The approval mail to ``lists`` (to, cc). After a public form the
    requestor gets a copy of their own, without the text that was typed, and
    the brand's list gets the full details."""
    if requestor_email:
        request.requestor_email = requestor_email
    to_emails, cc_emails = lists
    mails = [(to_emails, cc_emails, False)]
    if public_form and requestor_email:
        mails = [(cc_emails[:1], cc_emails[1:], False), (to_emails, [], True)]
    for to, cc, listed_only in mails:
        if not to:
            continue
        mailer = RequestorRequestApprovedMailer(
            request=request,
            location=location,
            to_emails=to,
            cc_emails=cc,
            approver_email_fallback="Spark (auto-approved)",
            auto_approved=True,
            listed_only=listed_only,
            **look,
        )
        await sync_to_async(mailer.send)(delay_seconds=delay_seconds)


async def _notify_requestor_for_request_auto_approved(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
    public_form: bool = False,
) -> None:
    requestor_email = await _resolve_requestor_email(request)
    if public_form:
        requestor_email = typed_address(requestor_email)
    tenant = await sync_to_async(lambda: request.tenant)()
    if is_torch_tenant(tenant):
        await _notify_torch_portal_request_approved(
            request, location, delay_seconds=delay_seconds, public_form=public_form
        )
        return
    if tenant_auto_approves_requests(tenant):
        await _send_auto_approved_mail(
            request,
            location,
            requestor_email,
            auto_approved_request_lists(tenant, requestor_email),
            delay_seconds,
            public_form,
            brand_color=await sync_to_async(brand_accent)(tenant),
            request_again_url=request_form_url(tenant),
        )
        return

    if not requestor_email:
        return
    request.requestor_email = requestor_email

    # Auto-approved requests should notify with the same approval email flow.
    await _notify_requestor_for_request_approved(
        request=request,
        location=location,
        delay_seconds=delay_seconds,
    )


async def _notify_torch_portal_request_approved(
    request: models.Request,
    location: models.Location | None,
    delay_seconds: int | float | None = None,
    public_form: bool = False,
) -> None:
    """Approved-request mail for the Torch public spark-form only.

    Recipients are the requestor plus the Torch-specific list (Liberty +
    Ignite). Does not use the global Ignite CC roll-up.
    """
    requestor_email = await _resolve_requestor_email(request)
    if public_form:
        requestor_email = typed_address(requestor_email)
    await _send_auto_approved_mail(
        request,
        location,
        requestor_email,
        torch_request_approved_lists(requestor_email),
        delay_seconds,
        public_form,
    )


async def _resolve_requestor_email(request: models.Request) -> str:
    requestor_email = (
        getattr(request, "requestor_email", None)
        or getattr(request, "client_email", None)
        or ""
    ).strip()
    if requestor_email:
        return requestor_email

    if getattr(request, "client_id", None):
        client_email = await sync_to_async(
            lambda: (
                models.Client.objects.filter(id=request.client_id)
                .values_list("email", flat=True)
                .first()
                or ""
            )
        )()
        if client_email.strip():
            return client_email.strip()

    if not request.created_by_id:
        return ""

    requestor_email = await sync_to_async(
        lambda: (
            User.objects.filter(id=request.created_by_id)
            .values_list("email", flat=True)
            .first()
            or ""
        )
    )()
    return requestor_email.strip()


async def _materialize_approved_event_for_request(
    request: models.Request,
    user: User | None,
) -> models.Event | None:
    """Materialize the approved Event (and its pending Job) for a request
    that has just been auto-approved.

    This is the shared escape hatch used by EVERY auto-approve path so an
    approved Request never ends up eventless — which would make it invisible
    to the Missing Recaps query and the recap event picker (both iterate
    Event rows), so no recap could ever be filed against it.

    Mirrors exactly what ``approve_request`` does after flipping the status:
      1. Idempotent guard — if an Event already exists for this request, do
         nothing and return it (so re-entry / a later approve_request is a
         no-op).
      2. Resolve the tenant's APPROVED EventStatus (slug="approved") null-
         safely — the same lookup ``approve_request`` /
         ``create_event_with_request`` use — so the Event lands as approved
         (NOT the tenant default "pending") and the Event detail page agrees
         with the Master Tracker. A tenant missing the row falls through to
         ``from_request``'s default handling rather than hard-failing.
      3. Create the Event via ``Event.objects.from_request(...)``.
      4. Create the Pending Job(s) via ``create_pending_jobs_for_request``.
         The Request post_save signal fired before the Event existed (it was
         a no-op then), so we do it explicitly here. Idempotent.

    Best-effort: every step is wrapped so a failure is logged but never
    blocks the create/approve mutation. Returns the Event (existing, newly
    created, or None on failure).
    """
    # 1. Idempotent: skip if an Event already exists for this request.
    event = await sync_to_async(
        lambda: models.Event.objects.filter(request_id=request.id)
        .order_by("-id")
        .first()
    )()
    if event is not None:
        return event

    # 2 + 3. Resolve the approved EventStatus and create the Event.
    try:
        event_approved_status = await sync_to_async(
            lambda: models.EventStatus.objects.filter(
                slug="approved", tenant_id=request.tenant_id
            )
            .order_by("id")
            .first()
        )()
        event = await models.Event.objects.from_request(
            request=request,
            created_by=user,
            event_type=await sync_to_async(event_type_for_request)(request),
            status=event_approved_status,
        )
    except Exception as exc:
        # Loud + non-swallowing: log the request id AND the exception repr so
        # the real cause is visible in the run log (this used to be a quiet
        # best-effort catch). logger.exception also attaches the full
        # traceback. We still return None rather than re-raising so an
        # auto-approve / approve mutation isn't blocked by event
        # materialization — the surfaced log is enough to act on.
        logger.exception(
            "auto-approve: failed to materialize Event for request_id=%s: %r",
            request.id,
            exc,
        )
        event = None

    # 4. Create the Pending Job(s) now that the Event exists. Idempotent +
    # best-effort; runs even if event creation above raised so a partially
    # set-up request still gets retried on the next pass.
    try:
        from .signals import create_pending_jobs_for_request

        await sync_to_async(create_pending_jobs_for_request)(request)
    except Exception:
        logger.exception(
            "auto-approve: failed to create pending job for request_id=%s",
            request.id,
        )

    return event


@strawberry.type
class RequestMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def request_batch_template_download_url(
        self,
        info: strawberry.Info,
        input: inputs.RequestBatchTemplateInput,
    ) -> types.RequestBatchTemplateResponse:
        """Generate and return a signed download URL for the batch request template."""
        try:
            service = RequestMutationService()
            user: User = await service.get_user(info)
            is_spark_request = await service.is_admin_request(info, user=user)

            input_tenant_id = getattr(input, "tenant_id", None)
            tenant_id: int

            if is_spark_request and input_tenant_id:
                tenant_id = await service._resolve_tenant_without_membership(
                    input_tenant_id
                )
            else:
                resolved_tenant_id: int | None = None
                if input_tenant_id not in (None, ""):
                    resolved_tenant_id = resolve_id_to_int(input_tenant_id)
                tenant = await service.get_tenant(user, resolved_tenant_id)
                tenant_id = tenant.id

            template_bytes = await sync_to_async(build_request_batch_template_xlsx)(
                tenant_id=tenant_id
            )
            timestamp = datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S")
            file_name = f"spark-bulk-template-{timestamp}.xlsx"

            # Inline path — no GCS dependency. Front-end decodes the
            # base64 into a Blob and triggers a browser download.
            # Much faster (one round-trip instead of two) and works
            # even when the service account doesn't have
            # storage.objects.create on the bucket.
            import base64

            file_base64 = base64.b64encode(template_bytes).decode("ascii")

            # Best-effort GCS mirror — keeps the legacy `file_url`
            # path alive for any caller still reading it, but
            # failure is non-fatal now.
            file_url: str | None = None
            try:
                blob_name = (
                    f"requests/import-templates/tenant-{tenant_id}/"
                    f"requests-import-template-{timestamp}.xlsx"
                )
                await sync_to_async(upload_bytes)(
                    blob_name,
                    template_bytes,
                    content_type=(
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.sheet"
                    ),
                )
                from utils.gcs import public_url

                file_url = public_url(blob_name) or None
            except Exception as exc:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).info(
                    "skipping GCS mirror for request batch template "
                    "(falling back to inline base64): %s",
                    exc,
                )

            return build_mutation_response(
                types.RequestBatchTemplateResponse,
                success=True,
                message="Template ready.",
                input_obj=input,
                file_url=file_url,
                file_base64=file_base64,
                file_name=file_name,
            )
        except (GraphQLError, ValueError) as e:
            return build_mutation_response(
                types.RequestBatchTemplateResponse,
                success=False,
                message=str(e),
                input_obj=input,
                file_url=None,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def import_requests_batch(
        self,
        info: strawberry.Info,
        input: inputs.ImportRequestsBatchInput,
    ) -> types.RequestBatchImportResponse:
        """Import requests from an Excel file stored in GCS."""
        try:
            service = RequestMutationService()
            user: User = await service.get_user(info)
            is_spark_request = await service.is_admin_request(info, user=user)

            input_tenant_id = getattr(input, "tenant_id", None)
            tenant_id: int

            if is_spark_request and input_tenant_id:
                tenant_id = await service._resolve_tenant_without_membership(
                    input_tenant_id
                )
            else:
                resolved_tenant_id: int | None = None
                if input_tenant_id not in (None, ""):
                    resolved_tenant_id = resolve_id_to_int(input_tenant_id)
                tenant = await service.get_tenant(user, resolved_tenant_id)
                tenant_id = tenant.id
                await refuse_distributor_write(user, tenant_id, "import requests")

            default_timezone_id = (
                resolve_id_to_int(input.default_timezone_id)
                if input.default_timezone_id not in (None, "")
                else None
            )
            default_request_type_id = (
                resolve_id_to_int(input.default_request_type_id)
                if input.default_request_type_id not in (None, "")
                else None
            )

            blob_name = (await file_sender(info)).file(
                input.file, ("uploads/", "requests/batch-uploads/")
            )
            file_bytes = await sync_to_async(download_blob_bytes)(blob_name)
            if not file_bytes:
                raise GraphQLError("Batch file not found.")

            sheet_name: str | int = input.sheet_name
            if isinstance(sheet_name, str) and sheet_name.isdigit():
                sheet_name = int(sheet_name)

            result = await sync_to_async(import_requests_from_excel_bytes)(
                file_bytes=file_bytes,
                tenant_id=tenant_id,
                created_by_id=user.id,
                default_timezone_id=default_timezone_id,
                default_request_type_id=default_request_type_id,
                sheet_name=sheet_name,
                dry_run=input.dry_run,
                rollback_on_error=input.rollback_on_error,
                max_rows=(
                    None
                    if is_spark_request
                    else int(getattr(settings, "ABUSE_IMPORT_MAX_ROWS", 500))
                ),
            )

            rows = [
                types.RequestBatchRowResult(
                    row_number=row.row_number,
                    success=row.success,
                    message=row.message,
                    request_id=str(row.request_id) if row.request_id else None,
                    request_uuid=row.request_uuid,
                    skipped=row.skipped,
                )
                for row in result.rows
            ]
            errors = [
                f"row {row.row_number}: {error_part.strip()}"
                for row in result.rows
                if (not row.success)
                and not row.skipped
                and row.message != "Rolled back because another row failed."
                for error_part in str(row.message).split("|")
                if error_part.strip()
            ]
            if not errors and result.failed_count > 0:
                errors = [
                    f"row {row.row_number}: {row.message}"
                    for row in result.rows
                    if not row.success and not row.skipped
                ]

            return build_mutation_response(
                types.RequestBatchImportResponse,
                success=result.failed_count == 0,
                message=(
                    "Batch validated successfully."
                    if input.dry_run and result.failed_count == 0
                    else "Batch validation finished with errors."
                    if input.dry_run
                    else "Batch failed and was rolled back."
                    if result.rolled_back
                    else "Batch imported successfully."
                    if result.failed_count == 0
                    else "Batch imported with row errors."
                ),
                input_obj=input,
                total_rows=result.total_rows,
                success_count=result.success_count,
                failed_count=result.failed_count,
                rolled_back=result.rolled_back,
                errors=errors,
                rows=rows,
                skipped_count=result.skipped_count,
            )
        except (GraphQLError, ValueError) as e:
            return build_mutation_response(
                types.RequestBatchImportResponse,
                success=False,
                message=str(e),
                input_obj=input,
                total_rows=0,
                success_count=0,
                failed_count=0,
                rolled_back=False,
                errors=[str(e)],
                rows=[],
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_request(
        self,
        info: strawberry.Info,
        input: inputs.CreateRequestInput,
    ) -> types.RequestDetailResponse:
        """Create a new request as an authenticated user."""
        try:
            service = RequestWithDependenciesMutationService.with_input(input)
            await service.set_user_and_tenant(info)
            if getattr(service, "tenant_id", None) is not None:

                def _enforce_visit_cap(tid: int, is_admin_caller: bool) -> None:
                    tenant_obj = Tenant.objects.filter(id=tid).first()
                    if tenant_obj is not None:
                        require_new_visit_capacity(
                            tenant_obj, is_ignite_admin=is_admin_caller
                        )

                try:
                    await sync_to_async(_enforce_visit_cap)(
                        int(service.tenant_id),
                        bool(getattr(service, "is_spark_schema", False)),
                    )
                except PlanEntitlementError as exc:
                    raise GraphQLError(
                        str(exc),
                        extensions={
                            "code": exc.code,
                            "requiredPlan": exc.required_plan,
                        },
                    ) from exc
            request: models.Request = await service.save()
            request_with_relations: models.Request = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant",
                    "timezone",
                    "request_type",
                    "retailer__location__state",
                    "distributor__location__state",
                ).get
            )(id=request.id)

            # Torch: mirror signed-in in-app requests onto the retail-schedule
            # Sheet, same as the public spark-form does. Tenant-gated inside.
            # The bulk importer is a different code path and stays out on
            # purpose -- Binny / Total Wine loads arrive in the hundreds and
            # would flood the client's workbook.
            try:
                await sync_to_async(append_torch_request_row)(
                    request_with_relations
                )
            except Exception:
                logger.warning(
                    "torch sheet append failed for request=%s",
                    getattr(request_with_relations, "id", None),
                    exc_info=True,
                )

            # Audit log: first entry in the request's timeline.
            try:
                await sync_to_async(models.RequestActivityLog.objects.create)(
                    tenant=request_with_relations.tenant,
                    request=request_with_relations,
                    kind=models.RequestActivityLog.KIND_CREATED,
                    actor_user=service.user if getattr(service.user, "id", None) else None,
                    summary=(
                        "Request created"
                        + (
                            f" for {request_with_relations.retailer_name}"
                            if request_with_relations.retailer_name
                            else ""
                        )
                    ),
                    metadata={},
                )
            except Exception:  # noqa: BLE001
                logger.warning("events.mutations: non-fatal side-effect failed near line 4497", exc_info=True)

            is_client = service.user is not None and await service.user.role.is_client
            if is_client:
                # The client self-serve path auto-approves the request (see
                # RequestWithDependenciesMutationService.save → auto_approve),
                # so it MUST also materialize the approved Event + Pending Job
                # — exactly like the admin branch below and approve_request do.
                # Without this the request is approved-but-eventless and is
                # invisible to the Missing Recaps query and the recap event
                # picker (both iterate Event rows), so no recap can ever be
                # filed. Best-effort: never blocks the client-facing emails.
                await _materialize_approved_event_for_request(
                    request_with_relations, service.user
                )

                location = await _resolve_request_location(request_with_relations)
                await _notify_spark_admins_for_client_request(
                    request_with_relations, location
                )
                await _notify_requestor_for_request_auto_approved(
                    request_with_relations, location, delay_seconds=1
                )
            else:
                # Admin log-event flow: skip the RMM approval cycle and
                # land the request straight on the Master Tracker as
                # approved. Mirrors the moves approve_request does —
                # status flip + materialize an Event row — but without
                # the requestor email (admin is creating on someone
                # else's behalf, no point sending self a notification).
                try:
                    approved_status = await sync_to_async(
                        models.RequestStatus.objects.get_by_slug
                    )(slug="approved", tenant=request_with_relations.tenant_id)
                    if approved_status:
                        request_with_relations.status = approved_status
                        request_with_relations.approved_by = service.user
                        await sync_to_async(request_with_relations.save)()
                        try:
                            await sync_to_async(
                                models.RequestActivityLog.objects.create
                            )(
                                tenant=request_with_relations.tenant,
                                request=request_with_relations,
                                kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                                actor_user=(
                                    service.user
                                    if getattr(service.user, "id", None)
                                    else None
                                ),
                                summary="Logged by admin · auto-approved",
                                metadata={"from": "pending", "to": "approved"},
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning("events.mutations: non-fatal side-effect failed near line 4551", exc_info=True)
                        # Materialize the approved Event + Pending Job so the
                        # activation lands on the Master Tracker as approved
                        # and shows Assign-BA / Post-to-board. Shared with the
                        # client self-serve branch above and approve_request —
                        # idempotent + best-effort, never blocks the create.
                        await _materialize_approved_event_for_request(
                            request_with_relations, service.user
                        )
                except Exception:
                    # Don't fail the whole create if approval steps
                    # blow up — admin can still approve manually.
                    pass

            # Always send the auto-approved confirmation email on create_request
            # (unless a caller explicitly passed notify_requestor=False).
            if not is_client and getattr(input, "notify_requestor", None) is not False:
                try:
                    location = await _resolve_request_location(
                        request_with_relations
                    )
                    await _notify_requestor_for_request_auto_approved(
                        request_with_relations, location, delay_seconds=1
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 4576", exc_info=True)

            try:
                from pilot.webhooks import dispatch_webhook_event

                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=request_with_relations.tenant_id,
                    event_type="request.created",
                    data={
                        "requestUuid": str(request_with_relations.uuid),
                        "storeName": (
                            getattr(
                                getattr(request_with_relations, "retailer", None),
                                "name",
                                None,
                            )
                            or getattr(request_with_relations, "retailer_name", None)
                            or request_with_relations.name
                            or ""
                        ),
                        "address": request_with_relations.address or "",
                        "date": (
                            request_with_relations.date.date().isoformat()
                            if hasattr(request_with_relations.date, "date")
                            else (
                                request_with_relations.date.isoformat()
                                if request_with_relations.date
                                else ""
                            )
                        ),
                        "status": (
                            getattr(
                                getattr(request_with_relations, "status", None),
                                "name",
                                "",
                            )
                            or ""
                        ),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.warning("events.mutations: non-fatal side-effect failed near line 4617", exc_info=True)

            return build_mutation_response(
                types.RequestDetailResponse,
                success=True,
                message="Request created successfully.",
                input_obj=input,
                request=request_with_relations,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_clone_request(
        self,
        info: strawberry.Info,
        input: inputs.BulkCloneRequestInput,
    ) -> types.BulkCloneRequestResponse:
        """Clone an existing request N times with per-copy date (and
        optional venue) overrides.

        What gets copied from source per clone:
          - name, address, request_type, distributor, retailer,
            timezone, notes, store_number, billing_entity, client,
            rmm_asigned, coordinates, retailer_*/distributor_*/
            client_*/store_manager_* denormalized fields, location,
            state, tenant
        What's per-copy:
          - date (required), start_time, end_time (default to source's)
          - retailer / store_number / address (default to source's)
        What's NOT copied (intentional):
          - id, uuid (autogenerated)
          - status (resets to default per-tenant via save())
          - reviewed, approved_by (fresh approvals lifecycle)
          - created_at, updated_at (autogenerated)
          - RequestProduct + RequestDetail rows (admin re-adds as
            needed; common case is product picker survives via
            duplication of the source's notes/instructions)

        Cross-tenant guard: caller must have access to the source's
        tenant. Tenant inferred from source — clones land in the
        same tenant.
        """
        from datetime import datetime as _datetime, timezone as _tz
        from events import models as _evm

        if not input.copies:
            return build_mutation_response(
                types.BulkCloneRequestResponse,
                success=False,
                message="At least one copy is required.",
                input_obj=input,
            )
        if len(input.copies) > 50:
            return build_mutation_response(
                types.BulkCloneRequestResponse,
                success=False,
                message=(
                    "Bulk clone is limited to 50 copies per call. "
                    "Split larger campaigns across multiple submissions."
                ),
                input_obj=input,
            )

        try:
            source_pk = resolve_id_to_int(input.source_request_id)
        except (TypeError, ValueError, GraphQLError):
            return build_mutation_response(
                types.BulkCloneRequestResponse,
                success=False,
                message="Invalid source_request_id.",
                input_obj=input,
            )

        # Pull the acting user once outside the sync block so we can
        # attribute each clone's audit-log entry to them.
        try:
            _service = EventMutationService()
            actor_user = await _service.get_user(info)
        except Exception:
            actor_user = None

        # Cross-tenant guard (DB-backed): admins clone anywhere; ambassadors
        # never; anyone else only from a tenant they're an active member of.
        # A source outside the caller's tenants reads as "not found".
        refusal = await _bulk_clone_refusal(actor_user, source_pk)
        if refusal:
            return build_mutation_response(
                types.BulkCloneRequestResponse,
                success=False,
                message=refusal,
                input_obj=input,
            )

        # ISO parser shared across all copies. Accepts date-only
        # (YYYY-MM-DD) and full ISO datetime. Date-only gets midnight
        # UTC to match the source's typical pattern.
        def _parse_iso(raw: str | None) -> _datetime | None:
            if not raw:
                return None
            s = raw.strip()
            if not s:
                return None
            try:
                dt = _datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                try:
                    dt = _datetime.strptime(s[:10], "%Y-%m-%d")
                except ValueError as exc:
                    raise GraphQLError(
                        f"Could not parse date {raw!r} — expected ISO format."
                    ) from exc
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz.utc)
            return dt

        @sync_to_async
        def _do_clone():
            try:
                source = _evm.Request.objects.select_related(
                    "request_type",
                    "distributor",
                    "retailer",
                    "timezone",
                    "tenant",
                    "client",
                    "billing_entity",
                    "rmm_asigned",
                    "location",
                    "state",
                ).get(pk=source_pk)
            except _evm.Request.DoesNotExist:
                raise GraphQLError("Source request not found.")

            created_uuids: list[str] = []
            for idx, copy in enumerate(input.copies):
                date_dt = _parse_iso(copy.date_iso)
                if not date_dt:
                    raise GraphQLError(
                        f"Copy {idx + 1}: dateIso is required."
                    )
                start_dt = (
                    _parse_iso(copy.start_time_iso) or source.start_time
                )
                end_dt = _parse_iso(copy.end_time_iso) or source.end_time

                retailer = source.retailer
                if copy.retailer_id not in (None, ""):
                    try:
                        retailer_pk = resolve_id_to_int(copy.retailer_id)
                        retailer = _evm.Retailer.objects.filter(
                            pk=retailer_pk
                        ).first()
                    except (TypeError, ValueError, GraphQLError):
                        raise GraphQLError(
                            f"Copy {idx + 1}: invalid retailerId."
                        )
                    if not retailer:
                        raise GraphQLError(
                            f"Copy {idx + 1}: retailer not found."
                        )
                    # Cross-tenant guard: retailers are tenant-scoped;
                    # the cloned request can't pull a retailer from
                    # another tenant.
                    if (
                        getattr(retailer, "tenant_id", None) is not None
                        and retailer.tenant_id != source.tenant_id
                    ):
                        raise GraphQLError(
                            f"Copy {idx + 1}: retailer belongs to a "
                            f"different tenant."
                        )

                clone = _evm.Request(
                    name=source.name,
                    date=date_dt,
                    start_time=start_dt,
                    end_time=end_dt,
                    address=(copy.address or source.address),
                    notes=source.notes,
                    store_number=(copy.store_number or source.store_number),
                    ba_count=source.ba_count,
                    coordinates=list(source.coordinates or []),
                    client_name=source.client_name,
                    client_email=source.client_email,
                    distributor_name=source.distributor_name,
                    distributor_email=source.distributor_email,
                    retailer_name=source.retailer_name,
                    retailer_address=source.retailer_address,
                    retailer_store_contact=source.retailer_store_contact,
                    store_manager_name=source.store_manager_name,
                    store_manager_phone=source.store_manager_phone,
                    timezone=source.timezone,
                    client=source.client,
                    distributor=source.distributor,
                    retailer=retailer,
                    request_type=source.request_type,
                    tenant=source.tenant,
                    billing_entity=source.billing_entity,
                    rmm_asigned=source.rmm_asigned,
                    location=source.location,
                    state=source.state,
                    created_by=source.created_by,
                    requestor_email=source.requestor_email,
                )
                clone.save()
                created_uuids.append(str(clone.uuid))
                # Audit log: each clone gets a "cloned_from" entry
                # pointing at the source. Best-effort; never raises.
                try:
                    _evm.RequestActivityLog.objects.create(
                        tenant=clone.tenant,
                        request=clone,
                        kind=_evm.RequestActivityLog.KIND_CLONED_FROM,
                        actor_user=actor_user
                        if getattr(actor_user, "id", None)
                        else None,
                        summary=f"Cloned from {str(source.uuid)[:8]}",
                        metadata={"source_request_uuid": str(source.uuid)},
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 4843", exc_info=True)
            return created_uuids

        try:
            created_uuids = await _do_clone()
        except GraphQLError as e:
            return build_mutation_response(
                types.BulkCloneRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

        return build_mutation_response(
            types.BulkCloneRequestResponse,
            success=True,
            message=(
                f"Cloned {len(created_uuids)} request"
                f"{'s' if len(created_uuids) != 1 else ''} from the source."
            ),
            input_obj=input,
            created_count=len(created_uuids),
            created_uuids=created_uuids,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_recurring_request_series(
        self,
        info: strawberry.Info,
        input: inputs.CreateRecurringRequestSeriesInput,
    ) -> types.CreateRecurringRequestSeriesResponse:
        """Generate a weekly (+7d) or biweekly (+14d) recurring series from a source request.

        Reuses ``bulk_clone_request`` permission checks, tenant scoping, and
        DST-safe venue wall-clock arithmetic so each occurrence creates its
        linked Request + Event cleanly.
        """
        from datetime import datetime as _dt, time as _time, timedelta as _td
        from events import models as _evm
        from events.client_reschedule import _aware, load_request, zone_for

        cadence_steps = {"weekly": 7, "biweekly": 14}
        cadence_norm = (input.cadence or "").strip().lower()
        step_days = cadence_steps.get(cadence_norm)
        if step_days is None:
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message="Cadence must be 'weekly' or 'biweekly'.",
                input_obj=input,
            )

        try:
            occurrences = int(input.occurrences)
        except (TypeError, ValueError):
            occurrences = 0
        if occurrences < 2 or occurrences > 12:
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message="Occurrences must be between 2 and 12.",
                input_obj=input,
            )

        try:
            _service = EventMutationService()
            actor_user = await _service.get_user(info)
        except Exception:
            actor_user = None

        source_ref = await sync_to_async(load_request)(input.source_request_id)
        if source_ref is None or getattr(source_ref, "deleted_at", None) is not None:
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message="Source request not found.",
                input_obj=input,
            )

        refusal = await _bulk_clone_refusal(actor_user, source_ref.pk)
        if refusal:
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message=refusal,
                input_obj=input,
            )

        if await sync_to_async(is_distributor_scoped_user)(
            actor_user, source_ref.tenant_id
        ):
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message=(
                    "Distributor accounts have read-only access and cannot "
                    "create recurring series."
                ),
                input_obj=input,
            )

        @sync_to_async
        def _create_series_requests():
            source = (
                _evm.Request.objects.select_related(
                    "request_type",
                    "distributor",
                    "retailer",
                    "timezone",
                    "tenant",
                    "client",
                    "billing_entity",
                    "rmm_asigned",
                    "location",
                    "state",
                    "status",
                )
                .filter(pk=source_ref.pk, deleted_at__isnull=True)
                .first()
            )
            if source is None:
                raise GraphQLError("Source request not found.")

            base_dt = source.start_time or source.date
            if base_dt is None:
                raise GraphQLError("Source request has no scheduled date.")

            zone = zone_for(source)
            base_day = _aware(base_dt).astimezone(zone).date()
            start_clock = (
                _aware(source.start_time).astimezone(zone).time()
                if source.start_time is not None
                else None
            )
            end_clock = (
                _aware(source.end_time).astimezone(zone).time()
                if source.end_time is not None
                else None
            )
            end_day_offset = 0
            if source.start_time is not None and source.end_time is not None:
                end_day_offset = max(
                    0,
                    (
                        _aware(source.end_time).astimezone(zone).date()
                        - _aware(source.start_time).astimezone(zone).date()
                    ).days,
                )

            status_slug = (
                getattr(getattr(source, "status", None), "slug", None) or ""
            ).strip().lower()
            source_is_approved = status_slug in ("approved", "scheduled")

            clones: list[_evm.Request] = []
            created_dates: list[str] = []

            with transaction.atomic():
                for i in range(1, occurrences):
                    occ_day = base_day + _td(days=i * step_days)
                    occ_date = _dt.combine(occ_day, _time(0, 0), tzinfo=zone)
                    occ_start = (
                        _dt.combine(occ_day, start_clock, tzinfo=zone)
                        if start_clock is not None
                        else None
                    )
                    occ_end = (
                        _dt.combine(
                            occ_day + _td(days=end_day_offset),
                            end_clock,
                            tzinfo=zone,
                        )
                        if end_clock is not None
                        else None
                    )

                    clone = _evm.Request(
                        name=source.name,
                        date=occ_date,
                        start_time=occ_start,
                        end_time=occ_end,
                        address=source.address,
                        notes=source.notes,
                        store_number=source.store_number,
                        ba_count=source.ba_count,
                        coordinates=list(source.coordinates or []),
                        client_name=source.client_name,
                        client_email=source.client_email,
                        distributor_name=source.distributor_name,
                        distributor_email=source.distributor_email,
                        retailer_name=source.retailer_name,
                        retailer_address=source.retailer_address,
                        retailer_store_contact=source.retailer_store_contact,
                        store_manager_name=source.store_manager_name,
                        store_manager_phone=source.store_manager_phone,
                        timezone=source.timezone,
                        client=source.client,
                        distributor=source.distributor,
                        retailer=source.retailer,
                        request_type=source.request_type,
                        tenant=source.tenant,
                        billing_entity=source.billing_entity,
                        rmm_asigned=source.rmm_asigned,
                        location=source.location,
                        state=source.state,
                        created_by=actor_user
                        if getattr(actor_user, "id", None)
                        else source.created_by,
                        requestor_email=source.requestor_email,
                    )
                    if source_is_approved:
                        clone.status = source.status
                        clone.approved_by = (
                            actor_user
                            if getattr(actor_user, "id", None)
                            else source.approved_by
                        )
                    _localize_model_times_to_own_tz(clone)
                    clone.save()
                    clones.append(clone)
                    created_dates.append(occ_day.isoformat())
                    try:
                        _evm.RequestActivityLog.objects.create(
                            tenant=clone.tenant,
                            request=clone,
                            kind=_evm.RequestActivityLog.KIND_CLONED_FROM,
                            actor_user=actor_user
                            if getattr(actor_user, "id", None)
                            else None,
                            summary=(
                                f"Recurring ({cadence_norm} #{i + 1}/{occurrences}) "
                                f"from {str(source.uuid)[:8]}"
                            ),
                            metadata={
                                "source_request_uuid": str(source.uuid),
                                "cadence": cadence_norm,
                                "occurrence_index": i + 1,
                                "total_occurrences": occurrences,
                            },
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning("events.mutations: non-fatal side-effect failed near line 5085", exc_info=True)

            return clones, created_dates, source_is_approved, source.created_by

        try:
            clones, created_dates, source_is_approved, source_creator = (
                await _create_series_requests()
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CreateRecurringRequestSeriesResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

        # Materialize each occurrence's linked Event cleanly.
        event_creator = (
            actor_user if getattr(actor_user, "id", None) else source_creator
        )
        for clone in clones:
            if source_is_approved:
                await _materialize_approved_event_for_request(clone, event_creator)
            else:
                try:
                    await models.Event.objects.from_request(
                        request=clone,
                        created_by=event_creator,
                        event_type=await sync_to_async(event_type_for_request)(clone),
                    )
                except Exception:  # noqa: BLE001 — fail open if tenant lacks EventStatus
                    logger.warning(
                        "create_recurring_request_series: event materialization skipped for request_id=%s",
                        clone.id,
                        exc_info=True,
                    )

        created_uuids = [str(c.uuid) for c in clones]
        noun = "occurrence" if len(created_uuids) == 1 else "occurrences"
        return build_mutation_response(
            types.CreateRecurringRequestSeriesResponse,
            success=True,
            message=(
                f"Created {len(created_uuids)} {cadence_norm} {noun}."
            ),
            input_obj=input,
            created_count=len(created_uuids),
            created_request_uuids=created_uuids,
            created_dates=created_dates,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_request(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRequestInput,
    ) -> types.RequestDetailResponse:
        """Update an existing request."""
        try:
            request_id = resolve_id_to_int(input.id)
            notes_before = await sync_to_async(
                lambda: models.Request.objects.filter(id=request_id)
                .values_list("notes", flat=True)
                .first()
            )()
            request_service = RequestMutationService()
            actor = await request_service.get_user(info)

            # A brand (non-admin) changing the date/times: refuse when the
            # request already has live events (those move via rescheduleEvent
            # so event + request stay in sync), else email Ignite after save.
            from events.client_reschedule import (
                RescheduleError,
                check_client_request_date_change,
                notify_after_client_request_update,
            )
            from utils.graphql.permissions import (
                _is_admin_access,
                resolve_request_user_access,
            )

            actor_is_admin = _is_admin_access(
                *await resolve_request_user_access(actor)
            )
            date_snapshot = None
            if not actor_is_admin:
                try:
                    date_snapshot = await sync_to_async(
                        check_client_request_date_change
                    )(request_id=request_id, actor=actor, input_obj=input)
                except RescheduleError as exc:
                    raise GraphQLError(str(exc)) from exc

            request: models.Request = (
                await RequestMutationService.process_create_or_update(
                    input=input, info=info
                )
            )
            if date_snapshot is not None and date_snapshot.changed:
                await sync_to_async(notify_after_client_request_update)(
                    snapshot=date_snapshot, request_id=request.id, actor=actor
                )
            request = await sync_to_async(
                models.Request.objects.select_related(
                    "timezone", "rmm_asigned", "tenant", "retailer"
                ).get
            )(id=request.id)

            from events.client_notes_notify import maybe_notify_and_log_client_notes_edit

            # Linked event (if any) so the email can deep-link to /event/view.
            linked_event = await sync_to_async(
                lambda: models.Event.objects.select_related("retailer")
                .filter(request_id=request.id)
                .order_by("-id")
                .first()
            )()
            await maybe_notify_and_log_client_notes_edit(
                user=actor,
                tenant=request.tenant,
                notes_before=notes_before,
                notes_after=request.notes,
                event=linked_event,
                request=request,
                source="request",
            )
            return build_mutation_response(
                types.RequestDetailResponse,
                success=True,
                message="Request updated successfully.",
                input_obj=input,
                request=request,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_request(
        self,
        info: strawberry.Info,
        input: inputs.ApproveRequestInput,
    ) -> types.ApproveRequestResponse:
        """Approve a request."""
        try:
            service: RequestMutationService = RequestMutationService()
            user: User = await service.get_user(info)
            if user.role_id == ROLE_ID.Ambassadors:
                raise GraphQLError("You are not authorized to approve requests.")

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            # Get the request first to access its tenant
            request: models.Request = await sync_to_async(
                models.Request.objects.select_related(
                    "timezone",
                    "retailer__location__state",
                    "distributor__location__state",
                ).get
            )(id=input.id)
            # Get tenant using tenant_id to avoid async context issues with foreign key access
            tenant: Tenant = await sync_to_async(Tenant.objects.get)(
                id=request.tenant_id
            )

            # Verify user is a member of the request's tenant (unless user is SparkAdmin)
            is_spark_admin = await user.role.is_spark_admin
            silent = bool(getattr(input, "silent", False))
            if silent and not is_spark_admin:
                raise GraphQLError("Quiet mode is restricted to Spark admins.")
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=tenant.id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to approve requests for this tenant."
                    )
                await refuse_distributor_write(
                    user, tenant.id, "approve requests"
                )

            # Get the approved status for this tenant
            approval_status = await sync_to_async(
                models.RequestStatus.objects.get_by_slug
            )(slug="approved", tenant=tenant.id)
            if not approval_status:
                raise GraphQLError(
                    "Approval status not found. Please ensure you have a status with slug 'approved'."
                )
            prev_status_slug = ""
            try:
                if request.status_id:
                    prev_status_obj = await sync_to_async(
                        lambda: models.RequestStatus.objects.filter(
                            id=request.status_id
                        ).first()
                    )()
                    prev_status_slug = (
                        getattr(prev_status_obj, "slug", "") or ""
                    )
            except Exception:
                prev_status_slug = ""

            if silent:
                from tenants.dashboard.signals import _invalidate_dashboard_cache
                from utils.outbound import suppress_outbound
                from utils.sidebar_counts_cache import invalidate_sidebar_counts

                def _silent_approve():
                    with suppress_outbound():
                        models.Request.objects.filter(pk=request.pk).update(
                            status_id=approval_status.pk,
                            approved_by_id=user.id,
                        )
                    invalidate_sidebar_counts()
                    _invalidate_dashboard_cache(
                        tenant.id, ["request_stats", "request_time_series"]
                    )

                await sync_to_async(_silent_approve)()
                request.status = approval_status
                request.approved_by = user

                try:
                    await sync_to_async(models.RequestActivityLog.objects.create)(
                        tenant=tenant,
                        request=request,
                        kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                        actor_user=user if getattr(user, "id", None) else None,
                        summary=f"Status: {prev_status_slug or '—'} → approved (quiet)",
                        metadata={
                            "from": prev_status_slug,
                            "to": "approved",
                            "silent": True,
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 5326", exc_info=True)

                return build_mutation_response(
                    types.ApproveRequestResponse,
                    success=True,
                    message="Request approved quietly (no emails sent).",
                    input_obj=input,
                    request=request,
                    event=None,
                )

            request.status = approval_status
            request.approved_by = user
            await sync_to_async(request.save)()

            # Audit log: capture the status transition for the timeline.
            try:
                await sync_to_async(models.RequestActivityLog.objects.create)(
                    tenant=tenant,
                    request=request,
                    kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                    actor_user=user if getattr(user, "id", None) else None,
                    summary=f"Status: {prev_status_slug or '—'} → approved",
                    metadata={"from": prev_status_slug, "to": "approved"},
                )
            except Exception:  # noqa: BLE001
                logger.warning("events.mutations: non-fatal side-effect failed near line 5352", exc_info=True)

            # Materialize a real Event row (+ its Pending Job) so Ignite ops
            # can staff against it. The approved email promises "Ignite staffs
            # a BA + calendar invite", which requires an Event in the
            # operational pipeline. Shared with the createRequest auto-approve
            # paths (client self-serve + admin log-event) — idempotent (skips
            # if an Event already exists) + best-effort (never blocks approval).
            event = await _materialize_approved_event_for_request(request, user)

            location = await _resolve_request_location(request)
            await _notify_notification_group_users_for_request(request, location)
            await _notify_requestor_for_request_approved(request, location)
            await _push_requestor_for_request_verdict(request, approved=True)

            return build_mutation_response(
                types.ApproveRequestResponse,
                success=True,
                message="Request approved successfully.",
                input_obj=input,
                request=request,
                event=event,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ApproveRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.ApproveRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def decline_request(
        self,
        info: strawberry.Info,
        input: inputs.DeclineRequestInput,
    ) -> types.DeclineRequestResponse:
        """Decline a request."""
        try:
            service: RequestMutationService = RequestMutationService()
            user: User = await service.get_user(info)
            if user.role_id == ROLE_ID.Ambassadors:
                raise GraphQLError("You are not authorized to decline requests.")

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            # Get the request first to access its tenant
            request: models.Request = await sync_to_async(
                models.Request.objects.select_related("timezone").get
            )(id=input.id)
            # Get tenant using tenant_id to avoid async context issues with foreign key access
            tenant: Tenant = await sync_to_async(Tenant.objects.get)(
                id=request.tenant_id
            )

            # Verify user is a member of the request's tenant (unless user is SparkAdmin)
            is_spark_admin = await user.role.is_spark_admin
            silent = bool(getattr(input, "silent", False))
            if silent and not is_spark_admin:
                raise GraphQLError("Quiet mode is restricted to Spark admins.")
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=tenant.id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to decline requests for this tenant."
                    )
                await refuse_distributor_write(
                    user, tenant.id, "decline requests"
                )

            # Get the decline status for this tenant
            decline_status = await sync_to_async(
                models.RequestStatus.objects.get_by_slug
            )(slug="declined", tenant=tenant.id)
            if not decline_status:
                raise GraphQLError(
                    "Decline status not found. Please ensure you have a status with slug 'decline'."
                )
            prev_status_slug = ""
            try:
                if request.status_id:
                    prev_status_obj = await sync_to_async(
                        lambda: models.RequestStatus.objects.filter(
                            id=request.status_id
                        ).first()
                    )()
                    prev_status_slug = (
                        getattr(prev_status_obj, "slug", "") or ""
                    )
            except Exception:
                prev_status_slug = ""

            if silent:
                from tenants.dashboard.signals import _invalidate_dashboard_cache
                from utils.outbound import suppress_outbound
                from utils.sidebar_counts_cache import invalidate_sidebar_counts

                def _silent_decline():
                    with suppress_outbound():
                        models.Request.objects.filter(pk=request.pk).update(
                            status_id=decline_status.pk,
                            decline_reason=input.decline_reason,
                        )
                    invalidate_sidebar_counts()
                    _invalidate_dashboard_cache(
                        tenant.id, ["request_stats", "request_time_series"]
                    )

                await sync_to_async(_silent_decline)()
                request.status = decline_status
                request.decline_reason = input.decline_reason

                try:
                    await sync_to_async(models.RequestActivityLog.objects.create)(
                        tenant=tenant,
                        request=request,
                        kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                        actor_user=user if getattr(user, "id", None) else None,
                        summary=f"Status: {prev_status_slug or '—'} → declined (quiet)",
                        metadata={
                            "from": prev_status_slug,
                            "to": "declined",
                            "decline_reason": (input.decline_reason or "")[:500],
                            "silent": True,
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("events.mutations: non-fatal side-effect failed near line 5487", exc_info=True)

                return build_mutation_response(
                    types.DeclineRequestResponse,
                    success=True,
                    message="Request declined quietly (no emails sent).",
                    input_obj=input,
                    request=request,
                )

            request.status = decline_status
            request.decline_reason = input.decline_reason
            await sync_to_async(request.save)()

            # Audit log: capture the decline transition + reason.
            try:
                await sync_to_async(models.RequestActivityLog.objects.create)(
                    tenant=tenant,
                    request=request,
                    kind=models.RequestActivityLog.KIND_STATUS_CHANGED,
                    actor_user=user if getattr(user, "id", None) else None,
                    summary=f"Status: {prev_status_slug or '—'} → declined",
                    metadata={
                        "from": prev_status_slug,
                        "to": "declined",
                        "decline_reason": (input.decline_reason or "")[:500],
                    },
                )
            except Exception:  # noqa: BLE001
                logger.warning("events.mutations: non-fatal side-effect failed near line 5516", exc_info=True)
            location = await _resolve_request_location(request)
            reviewed_by_name = (user.get_full_name() or user.email or "").strip() or "-"
            reviewed_by_email = (user.email or "").strip() or "-"
            await _notify_requestor_for_request_declined(
                request=request,
                location=location,
                reviewed_by_name=reviewed_by_name,
                reviewed_by_email=reviewed_by_email,
            )
            await _push_requestor_for_request_verdict(
                request,
                approved=False,
                decline_reason=input.decline_reason,
            )

            return build_mutation_response(
                types.DeclineRequestResponse,
                success=True,
                message="Request declined successfully.",
                input_obj=input,
                request=request,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DeclineRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.DeclineRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def cancel_demo(
        self,
        info: strawberry.Info,
        input: inputs.CancelDemoInput,
    ) -> types.CancelDemoResponse:
        """Cancel a scheduled demo, update request/event status, and email Ignite + brand."""
        try:
            service: RequestMutationService = RequestMutationService()
            user: User = await service.get_user(info)
            if user.role_id == ROLE_ID.Ambassadors:
                raise GraphQLError("You are not authorized to cancel demos.")

            is_spark_admin = await user.role.is_spark_admin
            tenant_scope: int | list[int] | None = None
            if not is_spark_admin:
                from tenants.models import TenantedUser

                active_tids = await sync_to_async(
                    lambda: list(
                        TenantedUser.objects.filter(
                            user=user, is_active=True
                        ).values_list("tenant_id", flat=True)
                    )
                )()
                if not active_tids:
                    raise GraphQLError("You are not authorized to cancel demos.")
                read_only = await sync_to_async(
                    lambda: {
                        t for t in active_tids if is_distributor_scoped_user(user, t)
                    }
                )()
                active_tids = [t for t in active_tids if t not in read_only]
                if not active_tids:
                    raise GraphQLError(
                        "Distributor accounts have read-only access and cannot "
                        "cancel demos."
                    )
                tenant_scope = active_tids[0] if len(active_tids) == 1 else active_tids

            result = await sync_to_async(request_demo_cancellation)(
                request_id=getattr(input, "request_id", None),
                lookup=getattr(input, "lookup", None),
                reason=input.reason,
                tenant_id=tenant_scope,
                actor=user,
            )
            return build_mutation_response(
                types.CancelDemoResponse,
                success=True,
                message=result.message,
                input_obj=input,
                request_code=result.request_code,
            )
        except (DemoCancelError, GraphQLError) as e:
            return build_mutation_response(
                types.CancelDemoResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.CancelDemoResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_request(
        self,
        info: strawberry.Info,
        input: inputs.DeleteRequestInput,
    ) -> types.DeleteRequestResponse:
        """Soft-delete a request.

        Sets `deleted_at` so the request disappears from lists, detail
        pages, and exports. The row stays in the DB — its activity log
        and any FK-linked events / recaps survive. To restore, an admin
        can NULL out deleted_at directly in the DB (no UI for that yet).

        Auth: spark-admin or client role that owns the tenant.
        Ambassadors are blocked.
        """
        try:
            service: RequestMutationService = RequestMutationService()
            user: User = await service.get_user(info)
            if user.role_id == ROLE_ID.Ambassadors:
                raise GraphQLError("You are not authorized to delete requests.")

            try:
                request_pk = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            request: models.Request = await sync_to_async(
                models.Request.objects.select_related("tenant").get
            )(id=request_pk)

            # Client-role users can only delete in their own tenant.
            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=request.tenant_id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to delete requests for this tenant."
                    )
                await refuse_distributor_write(
                    user, request.tenant_id, "delete requests"
                )

            if request.deleted_at is not None:
                return build_mutation_response(
                    types.DeleteRequestResponse,
                    success=False,
                    message="This request is already deleted.",
                    input_obj=input,
                    deleted_request_uuid=str(request.uuid),
                )

            await sync_to_async(soft_delete_request)(request, user)

            return build_mutation_response(
                types.DeleteRequestResponse,
                success=True,
                message="Request deleted.",
                input_obj=input,
                deleted_request_uuid=str(request.uuid),
            )
        except models.Request.DoesNotExist:
            return build_mutation_response(
                types.DeleteRequestResponse,
                success=False,
                message="Request not found.",
                input_obj=input,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DeleteRequestResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def upsert_request_reviewed(
        self,
        info: strawberry.Info,
        input: inputs.UpsertRequestReviewedInput,
    ) -> types.RequestDetailResponse:
        """Update request reviewed flag."""
        try:
            service: RequestMutationService = RequestMutationService()
            user: User = await service.get_user(info)
            if user.role_id == ROLE_ID.Ambassadors:
                raise GraphQLError(
                    "You are not authorized to update request review status."
                )

            try:
                input.id = resolve_id_to_int(input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            request: models.Request = await sync_to_async(
                models.Request.objects.select_related("timezone").get
            )(id=input.id)

            tenant: Tenant = await sync_to_async(Tenant.objects.get)(
                id=request.tenant_id
            )

            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=tenant.id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to update requests for this tenant."
                    )
                await refuse_distributor_write(user, tenant.id, "change requests")

            request.reviewed = input.reviewed
            request.updated_by = user
            await sync_to_async(request.save)()

            return build_mutation_response(
                types.RequestDetailResponse,
                success=True,
                message="Request review status updated successfully.",
                input_obj=input,
                request=request,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:
            return build_mutation_response(
                types.RequestDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def notify_note_mention(
        self,
        info: strawberry.Info,
        input: inputs.NotifyNoteMentionInput,
    ) -> types.NotifyNoteMentionResponse:
        """
        Send a branded email to each recipient telling them they were
        @-mentioned in an internal note on a request. Notes themselves
        aren't persisted server-side yet (localStorage only); this
        mutation is purely the notification fanout.

        Anti-spam:
          - Recipient emails are deduped.
          - Caller must be authenticated (StrictIsAuthenticated).
          - Each recipient is sent inline (no queue/Redis); a failure
            on one email is logged and skipped, others continue.
        """
        try:
            service = RequestMutationService()
            user: User = await service.get_user(info)

            # Resolve the request — tenant membership check piggy-backs
            # off the existing get_tenant guard.
            try:
                request_id = resolve_id_to_int(input.request_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid request ID.")

            request_obj: models.Request = await sync_to_async(
                models.Request.objects.select_related(
                    "tenant", "retailer"
                ).get
            )(id=request_id)

            tenant: Tenant = await sync_to_async(Tenant.objects.get)(
                id=request_obj.tenant_id
            )
            is_spark_admin = await user.role.is_spark_admin
            if not is_spark_admin:
                try:
                    await sync_to_async(user.get_tenant)(tenant_id=tenant.id)
                except Exception:
                    raise GraphQLError(
                        "You are not authorized to send notes on this tenant."
                    )

            body = (input.note_body or "").strip()
            if not body:
                raise GraphQLError("Note body is empty.")

            # Dedupe + lowercase normalize recipient list.
            seen: set[str] = set()
            recipients: list[str] = []
            for raw in input.recipient_emails or []:
                email = (raw or "").strip().lower()
                if email and email not in seen:
                    seen.add(email)
                    recipients.append(email)
            if not recipients:
                raise GraphQLError("No recipients to notify.")

            author_name = (
                user.get_full_name() or user.email or "A teammate"
            ).strip()
            author_email = (user.email or "").strip() or None

            base = getattr(
                settings,
                "ADMIN_FRONTEND_URL",
                "https://admin.igniteproductions.co",
            ).rstrip("/")
            default_request_url = (
                (input.request_url or "").strip()
                or f"{base}/request/view/{request_obj.uuid}"
            )
            from utils.deep_links import client_frontend_base_url, with_tenant

            client_request_url = with_tenant(
                f"{client_frontend_base_url()}/request/view/{request_obj.uuid}",
                getattr(request_obj, "tenant", None),
            )

            # Best-effort: per-recipient mailer so one bad address
            # doesn't drop the whole batch.
            sent = 0
            failed: list[str] = []
            for to_email in recipients:
                # Try to look up the recipient user for a friendlier
                # greeting. Not having a user row isn't fatal — we'll
                # fall back to "there".
                target_user = await sync_to_async(
                    lambda: User.objects.filter(email__iexact=to_email).first()
                )()
                mentioned_name = (
                    (target_user.get_full_name() if target_user else None)
                    or (target_user.email if target_user else None)
                    or None
                )
                recipient_url = (
                    client_request_url
                    if target_user is not None
                    and getattr(target_user, "role_id", None) == ROLE_ID.Client
                    else default_request_url
                )
                mailer = NoteMentionMailer(
                    request=request_obj,
                    mentioned_email=to_email,
                    mentioned_name=mentioned_name,
                    note_body=body,
                    author_name=author_name,
                    author_email=author_email,
                    request_url=recipient_url,
                )
                try:
                    await sync_to_async(mailer.send)()
                    sent += 1
                except Exception as exc:
                    import logging
                    logging.getLogger(__name__).exception(
                        "note-mention email failed for %s on request_id=%s: %s",
                        to_email,
                        request_obj.id,
                        exc,
                    )
                    failed.append(to_email)

            return build_mutation_response(
                types.NotifyNoteMentionResponse,
                success=len(failed) == 0,
                message=(
                    f"Notified {sent} teammate{'s' if sent != 1 else ''}."
                    if not failed
                    else f"Notified {sent}, failed {len(failed)}."
                ),
                input_obj=input,
                sent_count=sent,
                failed_emails=failed or None,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.NotifyNoteMentionResponse,
                success=False,
                message=str(e),
                input_obj=input,
                sent_count=0,
                failed_emails=None,
            )
        except models.Request.DoesNotExist:
            return build_mutation_response(
                types.NotifyNoteMentionResponse,
                success=False,
                message="Request not found.",
                input_obj=input,
                sent_count=0,
                failed_emails=None,
            )
        except Exception as e:
            return build_mutation_response(
                types.NotifyNoteMentionResponse,
                success=False,
                message=str(e),
                input_obj=input,
                sent_count=0,
                failed_emails=None,
            )


@strawberry.type
class RequestStoreManagerMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_request_store_manager(
        self,
        info: strawberry.Info,
        input: inputs.CreateRequestStoreManagerInput,
    ) -> types.RequestStoreManagerDetailResponse:
        """Create a new request store manager."""
        service = RequestStoreManagerMutationService.with_input(input)
        try:
            await service.set_user_and_tenant(info)
            manager: models.RequestStoreManager = await service.save()
            return build_mutation_response(
                types.RequestStoreManagerDetailResponse,
                success=True,
                message="Request store manager created successfully.",
                input_obj=input,
                request_store_manager=manager,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestStoreManagerDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_request_store_manager(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRequestStoreManagerInput,
    ) -> types.RequestStoreManagerDetailResponse:
        """Update an existing request store manager."""
        service = RequestStoreManagerMutationService.with_input(input)
        try:
            await service.set_user_and_tenant(info)
            manager: models.RequestStoreManager = await service.save()
            return build_mutation_response(
                types.RequestStoreManagerDetailResponse,
                success=True,
                message="Request store manager updated successfully.",
                input_obj=input,
                request_store_manager=manager,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RequestStoreManagerDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )


@strawberry.type
class TimeZoneMutations:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])  # Ignite staff only — shared by every brand
    async def create_timezone(
        self, info: strawberry.Info, input: inputs.CreateTimeZoneInput
    ) -> types.TimeZoneResponse:
        """Create a new timezone."""
        service = EventMutationService()
        user = await service.get_user(info)

        try:
            timezone = await sync_to_async(models.TimeZone.objects.create)(
                name=input.name,
                code=input.code,
                offset=input.offset,
                created_by=user,
            )
            return types.TimeZoneResponse(
                success=True,
                message="Timezone created successfully.",
                timezone=timezone,
            )
        except Exception as e:
            return types.TimeZoneResponse(
                success=False,
                message=f"Error creating timezone: {str(e)}",
            )

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])  # Ignite staff only — shared by every brand
    async def update_timezone(
        self, info: strawberry.Info, input: inputs.UpdateTimeZoneInput
    ) -> types.TimeZoneResponse:
        """Update an existing timezone."""
        service = EventMutationService()
        user = await service.get_user(info)

        try:
            timezone = await sync_to_async(models.TimeZone.objects.get)(id=input.id)

            timezone.name = input.name
            timezone.code = input.code
            timezone.offset = input.offset
            timezone.updated_by = user

            await sync_to_async(timezone.save)()

            return types.TimeZoneResponse(
                success=True,
                message="Timezone updated successfully.",
                timezone=timezone,
            )
        except models.TimeZone.DoesNotExist:
            return types.TimeZoneResponse(
                success=False,
                message="Timezone not found.",
            )
        except Exception as e:
            return types.TimeZoneResponse(
                success=False,
                message=f"Error updating timezone: {str(e)}",
            )
