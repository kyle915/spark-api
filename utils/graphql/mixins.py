import base64
import logging
import strawberry
from typing import Any, Union, Type
from graphql import GraphQLError
from asgiref.sync import sync_to_async


from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db.models import Model

from tenants.models import Tenant, TenantedUser
from utils import security_log
from utils.graphql.inputs import SparkGraphQLInput

User = get_user_model()
logger = logging.getLogger(__name__)

# The brand the person has selected in the app (tenant uuid). Only a hint:
# get_user_tenant still requires an active membership of that tenant.
SELECTED_TENANT_HEADER = "X-Spark-Tenant"


def selected_tenant_uuid(info) -> str | None:
    """The selected-tenant uuid the app sent, or None if absent/malformed."""
    import uuid as _uuid

    request = getattr(getattr(info, "context", None), "request", None)
    headers = getattr(request, "headers", None)
    if not headers:
        return None
    raw = (headers.get(SELECTED_TENANT_HEADER) or "").strip()
    if not raw:
        return None
    try:
        return str(_uuid.UUID(raw))
    except (ValueError, TypeError):
        return None


def decode_global_id(global_id: str) -> int:
    """
    Decode a strawberry-relay globalId to extract the database ID.

    GlobalIds are base64 encoded strings in the format "TypeName:ID".
    This function decodes the base64 and extracts the numeric ID.

    Args:
        global_id: The globalId string (e.g., "VGVuYW50VHlwZTox")

    Returns:
        The numeric database ID

    Raises:
        GraphQLError: If the globalId cannot be decoded or is invalid
    """
    try:
        # Decode base64
        decoded = base64.b64decode(global_id.encode("utf-8")).decode("utf-8")
        # Extract ID after the colon (format: "TypeName:ID")
        if ":" not in decoded:
            raise ValueError("Invalid globalId format")
        _, db_id = decoded.split(":", 1)
        return int(db_id)
    except (ValueError, TypeError, UnicodeDecodeError) as e:
        raise GraphQLError(f"Invalid globalId: {global_id}") from e


def resolve_id_to_int(id_value: str | int) -> int:
    """
    Resolve an ID value that could be either a globalId or a direct integer.

    Args:
        id_value: Either a globalId string or an integer/string integer

    Returns:
        The numeric database ID
    """
    if isinstance(id_value, int):
        return id_value

    if isinstance(id_value, str):
        # If it's a pure digit string, convert directly
        if id_value.isdigit():
            return int(id_value)
        # Otherwise, try to decode as globalId
        return decode_global_id(id_value)

    raise GraphQLError(f"Invalid ID format: {id_value}")


class SparkGraphQLMixin:
    """Mixin for Spark GraphQL operations."""

    @staticmethod
    def get_role_slug(user: User | None) -> str:
        """Return normalized role slug for a user.

        A user on IGNITE_ADMIN_EXCLUDE (a removed Ignite admin) is reported as
        "client" rather than their stored "spark-admin" role: this is the
        inverted-gate-safe value — every ``role == "spark-admin"`` admin check
        sees a non-admin, and the ``role == "client"`` gates restrict them to
        their own tenant (they have none) instead of falling through to the
        admin "see everything" branch. The authoritative resolver
        (resolve_request_user_access) already denies them on the query side;
        this keeps the direct-read mutation paths safe too. Reversible: drop the
        entry from IGNITE_ADMIN_EXCLUDE."""
        from utils.graphql.permissions import IGNITE_ADMIN_EXCLUDE
        if (getattr(user, "email", "") or "").lower() in IGNITE_ADMIN_EXCLUDE:
            return "client"
        role = getattr(user, "role", None)
        return (getattr(role, "slug", None) or "").lower()

    async def is_admin_request(
        self,
        info: strawberry.Info,
        user: User | None = None,
    ) -> bool:
        """True when the caller is an Ignite admin, decided from the DB.

        Uses ``_is_admin_access(*resolve_request_user_access(user))``: staff,
        superuser, the spark-admin role, or an @igniteproductions.co email,
        with IGNITE_ADMIN_EXCLUDE denying outright. This replaces the old
        ``is_spark_schema_request``, which read ``user.role`` synchronously.
        That read doesn't hydrate inside async resolvers, so real admins were
        refused ("not a member of this tenant"), and it ignored the exclude
        list, so a removed admin with a stale spark-admin role still passed.
        """
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        request = getattr(info.context, "request", None) if info else None
        if not user:
            user = getattr(request, "user", None) if request else None

        if not user or not getattr(user, "is_authenticated", False):
            return False

        return _is_admin_access(
            *await resolve_request_user_access(user, request=request)
        )

    async def get_user_tenant(
        self,
        info: strawberry.Info,
        tenant_id: int | str | None = None,
        tenant_uuid: str | None = None,
        user: User | None = None,
    ) -> Tenant:
        """Get the tenant for the user.

        Args:
            info (strawberry.Info): The GraphQL resolve info.
            tenant_id (int | None, optional): The tenant id. Defaults to None.
            tenant_uuid (str | None, optional): The tenant uuid. Defaults to None.
        Returns:
            Tenant: The tenant for the user.
        """
        user = user or await self.get_user(info)
        request = getattr(getattr(info, "context", None), "request", None)
        is_spark_request = await self.is_admin_request(info, user=user)
        has_explicit_tenant = tenant_id is not None or tenant_uuid is not None
        resolved_tenant_id: int | None = None
        if tenant_id is not None:
            try:
                resolved_tenant_id = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid tenant ID.")

        selected = selected_tenant_uuid(info) if not has_explicit_tenant else None
        cache_key = (
            getattr(user, "pk", None),
            bool(is_spark_request),
            resolved_tenant_id,
            tenant_uuid,
            selected,
        )
        req_cache = (
            getattr(request, "_spark_resolved_tenant_cache", None)
            if request is not None
            else None
        )
        if isinstance(req_cache, dict) and cache_key in req_cache:
            security_log.note(tenant_id=getattr(req_cache[cache_key], "pk", None))
            return req_cache[cache_key]

        tenant: Tenant | None = None
        if not has_explicit_tenant and selected:
            # A user on several brands has no single "own" tenant, so every
            # lookup that doesn't name one failed with "not a member of this
            # tenant". The app sends the brand the person has selected; use
            # it when they are an active member of it, else fall through to
            # the old single-membership lookup.
            try:
                tenant = await self.get_tenant(user, tenant_uuid=selected)
            except GraphQLError:
                tenant = None

        if tenant is None:
            if is_spark_request and has_explicit_tenant:
                tenant = await self._get_tenant_without_membership(
                    tenant_id=resolved_tenant_id,
                    tenant_uuid=tenant_uuid,
                    request=request,
                )
            else:
                tenant = await self.get_tenant(
                    user,
                    tenant_id=resolved_tenant_id,
                    tenant_uuid=tenant_uuid,
                )

        if request is not None and tenant is not None:
            if not isinstance(req_cache, dict):
                req_cache = {}
                try:
                    setattr(request, "_spark_resolved_tenant_cache", req_cache)
                except Exception:
                    req_cache = None
            if isinstance(req_cache, dict):
                req_cache[cache_key] = tenant

        return tenant

    async def get_user(self, info: strawberry.Info) -> User:
        """Get the user for the request.

        Args:
            info (strawberry.Info): The info object.

        Returns:
            User: The user for the request.
        """
        user = info.context.request.user
        if not user or not user.is_authenticated or isinstance(user, AnonymousUser):
            raise GraphQLError(
                "Authentication required. Please provide a valid Auth token."
            )
        return user

    async def get_tenant(
        self,
        user: User,
        tenant_id: int | str | None = None,
        tenant_uuid: str | None = None,
    ) -> Tenant:
        """Get the tenant for the user.

        Args:
            user (User): The authenticated user.
            tenant_id (int | None, optional): The tenant id. Defaults to None.
            tenant_uuid (str | None, optional): The tenant uuid. Defaults to None.

        Returns:
            Tenant: The tenant for the user.
        """
        resolved_tenant_id: int | None = None
        if tenant_id is not None:
            try:
                resolved_tenant_id = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid tenant ID.")

        person: Any = user
        try:
            tenant: Any = await sync_to_async(person.get_tenant)(
                resolved_tenant_id,
                tenant_uuid,
            )
        except Exception:
            raise GraphQLError("It looks like you are not a member of this tenant.")
        security_log.note(tenant_id=getattr(tenant, "pk", None))
        return tenant

    async def _get_tenant_without_membership(
        self,
        tenant_id: int | str | None = None,
        tenant_uuid: str | None = None,
        *,
        request: Any = None,
    ) -> Tenant:
        """Fetch a tenant directly without checking user membership."""
        filters: dict[str, Any] = {}

        if tenant_id is not None:
            try:
                filters["id"] = resolve_id_to_int(tenant_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid tenant ID.")
        elif tenant_uuid:
            filters["uuid"] = tenant_uuid
        else:
            raise GraphQLError("Tenant identifier is required.")

        cache_key = ("id", filters["id"]) if "id" in filters else ("uuid", str(filters["uuid"]))
        req_cache = (
            getattr(request, "_spark_tenant_lookup_cache", None)
            if request is not None
            else None
        )
        if isinstance(req_cache, dict) and cache_key in req_cache:
            security_log.note(tenant_id=getattr(req_cache[cache_key], "pk", None))
            return req_cache[cache_key]

        try:
            tenant = await sync_to_async(Tenant.objects.get)(**filters)
        except Tenant.DoesNotExist:
            raise GraphQLError("Tenant not found.")
        security_log.note(tenant_id=getattr(tenant, "pk", None))

        if request is not None:
            if not isinstance(req_cache, dict):
                req_cache = {}
                try:
                    setattr(request, "_spark_tenant_lookup_cache", req_cache)
                except Exception:
                    req_cache = None
            if isinstance(req_cache, dict):
                req_cache[cache_key] = tenant
        return tenant

    async def resolve_tenant_id(
        self,
        info: strawberry.Info,
        filters: SparkGraphQLInput | None = None,
    ) -> int | str | None:
        """Resolve tenant id for queries. Only Ignite staff may name any brand;
        everyone else gets one they are an active member of, or an error."""
        filters_tenant_id = getattr(filters, "tenant_id", None)
        user = await self.get_user(info)
        role_slug = self.get_role_slug(user)
        resolved_tenant_id: int | None = None

        if filters_tenant_id is not None:
            try:
                resolved_tenant_id = resolve_id_to_int(filters_tenant_id)
            except (TypeError, ValueError, GraphQLError) as exc:
                raise GraphQLError("Invalid tenant ID.") from exc

        if role_slug == "client" or (
            resolved_tenant_id is not None
            and not await self.is_admin_request(info, user=user)
        ):
            tenant = await self.get_user_tenant(
                info,
                tenant_id=resolved_tenant_id,
            )
            security_log.note(tenant_id=tenant.id)
            return tenant.id

        return resolved_tenant_id


# Tables with no tenant column of their own, and how to reach their brand.
_TENANT_PATHS = {
    "CompanyFile": ("companies_cover__tenant_id", "companies_profile_image__tenant_id"),
    "CompanyReview": ("company__tenant_id",),
    "JobFile": ("job__tenant_id",),
    "JobRequirementFile": ("job_requirement__tenant_id",),
    "PayTiming": ("company_review__company__tenant_id",),
    "ReviewScore": ("company_review__company__tenant_id",),
}


def _row_tenants(model_class, row_id) -> set[int]:
    """The brand(s) a row belongs to; empty when it is shared or unknown."""
    if any(f.attname == "tenant_id" for f in model_class._meta.concrete_fields):
        paths = ("tenant_id",)
    else:
        paths = _TENANT_PATHS.get(model_class.__name__, ())
    if not paths:
        return set()
    rows = model_class.objects.filter(id=row_id).values_list(*paths)
    return {tenant for row in rows for tenant in row if tenant is not None}


def foreign_parent(model_class, values: dict, user) -> str | None:
    """Name of the first link in ``values`` ({"job_id": ...}) to a row of a
    brand ``user`` is not on, or None. An ambassador belongs to no brand, so
    theirs is any brand that deals with them, and always their own."""
    from events.queries import brand_ambassadors

    mine: set | None = None
    for field in model_class._meta.concrete_fields:
        raw = values.get(field.attname)
        if not field.is_relation or raw is None or field.name == "tenant":
            continue
        try:
            row_id = resolve_id_to_int(raw)
        except (TypeError, ValueError, GraphQLError):
            continue  # save() reports a bad id
        if mine is None:
            mine = set(
                TenantedUser.objects.filter(user=user, is_active=True).values_list(
                    "tenant_id", flat=True
                )
            )
        parent = field.related_model
        if parent.__name__ == "Ambassador":
            known = (
                parent.objects.filter(pk=row_id, user=user).exists()
                or brand_ambassadors(mine).filter(pk=row_id).exists()
            )
        else:
            tenants = _row_tenants(parent, row_id)
            known = tenants <= mine
            if not tenants and parent.__name__ in _TENANT_PATHS:
                # A file that nothing points at yet is its uploader's.
                known = parent.objects.filter(pk=row_id, created_by=user).exists()
        if not known:
            name = str(field.verbose_name)
            return f"{name[:1].upper()}{name[1:]}"
    return None


class BaseMutationService(SparkGraphQLMixin):
    """Base class for mutation services."""

    input: SparkGraphQLInput | None = None
    info: strawberry.Info | None = None
    user: User | None = None
    tenant_id: int | None = None
    is_public: bool = False
    is_spark_schema: bool = False

    # Response configuration - can be overridden by subclasses
    response_class: Type | None = None
    model_field_name: str = "model"
    create_message: str | None = None
    update_message: str | None = None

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

    @classmethod
    def _get_default_message(cls, model_field_name: str, action: str) -> str:
        """Generate a default success message based on model_field_name and action."""
        if not model_field_name:
            return f"{action.capitalize()}d successfully."

        model_name = model_field_name.replace("_", " ").title()

        if action == "create":
            return f"{model_name} created successfully."
        elif action == "update":
            return f"{model_name} updated successfully."
        else:
            return f"{model_name} {action}d successfully."

    @classmethod
    def _build_mutation_response(
        cls,
        *,
        response_class: Type,
        success: bool,
        message: str,
        input_obj: SparkGraphQLInput | None = None,
        **extra_fields: Any,
    ) -> Any:
        """Build a mutation response (success or error)."""
        from utils.utils import build_mutation_response as _build_mutation_response

        return _build_mutation_response(
            response_class,
            success=success,
            message=message,
            input_obj=input_obj,
            **extra_fields,
        )

    @classmethod
    async def create(
        cls,
        input: SparkGraphQLInput,
        info: strawberry.Info,
        *,
        response_class: Type | None = None,
        model_field_name: str | None = None,
        create_message: str | None = None,
    ) -> Any:
        """
        Create mutation handler.

        Args:
            input: The input for the mutation
            info: Strawberry GraphQL info
            response_class: Response class type (uses cls.response_class if not provided)
            model_field_name: Field name in response (uses cls.model_field_name if not provided)
            create_message: Success message (uses cls.create_message if not provided)

        Returns:
            Response object with success/message and model instance
        """
        response_cls = response_class or cls.response_class
        field_name = model_field_name or cls.model_field_name
        message = create_message or cls.create_message

        if not response_cls:
            raise ValueError(
                "response_class must be provided either as class attribute or parameter"
            )

        try:
            model_instance: Model = await cls.process_create_or_update(
                input=input, info=info
            )

            # Generate message if not provided
            if not message:
                message = cls._get_default_message(field_name, "create")

            return cls._build_mutation_response(
                response_class=response_cls,
                success=True,
                message=message,
                input_obj=input,
                **{field_name: model_instance},
            )
        except GraphQLError as e:
            return cls._build_mutation_response(
                response_class=response_cls,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @classmethod
    async def update(
        cls,
        input: SparkGraphQLInput,
        info: strawberry.Info,
        *,
        response_class: Type | None = None,
        model_field_name: str | None = None,
        update_message: str | None = None,
    ) -> Any:
        """
        Update mutation handler.

        Args:
            input: The input for the mutation
            info: Strawberry GraphQL info
            response_class: Response class type (uses cls.response_class if not provided)
            model_field_name: Field name in response (uses cls.model_field_name if not provided)
            update_message: Success message (uses cls.update_message if not provided)

        Returns:
            Response object with success/message and model instance
        """
        response_cls: Type | None = response_class or cls.response_class
        field_name: str | None = model_field_name or cls.model_field_name
        message: str | None = update_message or cls.update_message

        if not response_cls:
            raise ValueError(
                "response_class must be provided either as class attribute or parameter"
            )

        try:
            model_instance: Model = await cls.process_create_or_update(
                input=input, info=info
            )

            # Generate message if not provided
            if not message:
                message = cls._get_default_message(field_name, "update")

            return cls._build_mutation_response(
                response_class=response_cls,
                success=True,
                message=message,
                input_obj=input,
                **{field_name: model_instance},
            )
        except GraphQLError as e:
            return cls._build_mutation_response(
                response_class=response_cls,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @classmethod
    async def delete(
        cls,
        input: SparkGraphQLInput,
        info: strawberry.Info,
        *,
        response_class: Type | None = None,
        model_field_name: str | None = None,
        delete_message: str | None = None,
    ) -> Any:
        """
        Delete mutation handler.

        Args:
            input: The input for the mutation (must have an 'id' field)
            info: Strawberry GraphQL info
            response_class: Response class type (uses cls.response_class if not provided)
            model_field_name: Field name in response (uses cls.model_field_name if not provided)
            delete_message: Success message (uses cls.delete_message if not provided)

        Returns:
            Response object with success/message
        """
        response_cls: Type | None = response_class or cls.response_class
        field_name: str | None = model_field_name or cls.model_field_name
        message: str | None = delete_message or getattr(cls, "delete_message", None)

        if not response_cls:
            raise ValueError(
                "response_class must be provided either as class attribute or parameter"
            )

        try:
            service = cls.with_input(input)
            await service.set_user_and_tenant(info)

            # Get the model instance to delete
            model_class = service.get_model()
            model_id = getattr(input, "id", None)
            if not model_id:
                raise GraphQLError("ID is required for delete operation.")

            # Resolve the ID (handles both integer IDs and Relay global IDs)
            try:
                resolved_id = resolve_id_to_int(model_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {model_id}")

            try:
                model = await sync_to_async(model_class.objects.get)(id=resolved_id)
            except model_class.DoesNotExist:
                raise GraphQLError(f"{model_class.__name__} not found.")

            # Delete the model
            await sync_to_async(model.delete)()

            # Generate message if not provided
            if not message:
                message = cls._get_default_message(field_name, "delete")

            return cls._build_mutation_response(
                response_class=response_cls,
                success=True,
                message=message,
                input_obj=input,
            )
        except GraphQLError as e:
            return cls._build_mutation_response(
                response_class=response_cls,
                success=False,
                message=str(e),
                input_obj=input,
            )

    def set_input(self, input: SparkGraphQLInput) -> "BaseMutationService":
        """Set the input for the service."""
        self.input = input
        return self

    async def set_user_and_tenant(self, info: strawberry.Info) -> "BaseMutationService":
        """Set the user and tenant for the service."""
        self.info = info
        self.user = await self.get_user(info)
        self.is_spark_schema = await self._caller_is_admin()
        tenant_id = getattr(self.input, "tenant_id", None)
        row_id = getattr(self.input, "id", None)
        is_admin = row_id is not None and self.is_spark_schema

        if row_id is not None and is_admin and not tenant_id:
            # Admin update without an explicit tenant: keep the row's own
            # tenant (events/mutations.py does the same). Falling through
            # to get_tenant() would re-home the row into the admin's
            # default tenant on save.
            existing = await self._existing_row_tenant(row_id)
            if existing is not None:
                self.tenant_id = existing
                return self

        if row_id is not None and not is_admin:
            # Non-admin UPDATE/DELETE (same rule as events/mutations.py,
            # #1424): the row's own tenant decides access, never the tenant
            # the caller names or defaults to. save() loads the row by raw
            # id and writes self.tenant_id onto it, so without this a client
            # could edit another brand's row and re-home it into their own
            # tenant. The row keeps its tenant; a row outside the caller's
            # tenants reads as "not found" so a probe can't confirm it.
            tenant = await self.get_tenant(self.user, tenant_id)
            self.tenant_id = tenant.id
            self.tenant_id = await self._existing_row_tenant_for_member(row_id)
            await self._assert_parents_are_own_brand()
            return self

        if self.is_spark_schema and tenant_id:
            self.tenant_id = await self._resolve_tenant_without_membership(tenant_id)
        else:
            tenant = await self.get_tenant(self.user, tenant_id)
            self.tenant_id = tenant.id
        if not self.is_spark_schema:
            await self._assert_parents_are_own_brand()
        return self

    async def _assert_parents_are_own_brand(self) -> None:
        """A non-admin may not hang a row off another brand's job, event,
        company and so on: the answer would read that record back."""
        name = await sync_to_async(foreign_parent)(
            self.get_model(), vars(self.input), self.user
        )
        if name:
            raise GraphQLError(f"{name} not found.")

    async def _caller_is_admin(self) -> bool:
        """DB-backed admin check (``_is_admin_access``). Never the JWT
        user's role, which does not hydrate inside async resolvers."""
        from utils.graphql.permissions import (
            _is_admin_access,
            resolve_request_user_access,
        )

        if not self.user or not getattr(self.user, "is_authenticated", False):
            return False
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            self.user
        )
        return _is_admin_access(role_slug, is_staff, is_super, email)

    async def _existing_row_tenant(self, row_id) -> int | None:
        """The row's tenant_id, or None when the model has no tenant
        column, the row has none, or it doesn't exist (save() reports
        that)."""
        model_class = self.get_model()
        if not any(
            f.attname == "tenant_id" for f in model_class._meta.concrete_fields
        ):
            return None
        try:
            resolved_id = resolve_id_to_int(row_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError(f"Invalid ID: {row_id}")
        return await sync_to_async(
            lambda: model_class.objects.filter(id=resolved_id)
            .values_list("tenant_id", flat=True)
            .first()
        )()

    async def _existing_row_tenant_for_member(self, row_id) -> int | None:
        """Tenant of the row being updated/deleted, if the (non-admin)
        caller is an active member of it. Raises "<Model> not found."
        otherwise.

        A model without a tenant column is checked through its parent
        (_TENANT_PATHS); a file nothing points at yet is its uploader's."""
        model_class = self.get_model()
        label = getattr(model_class._meta, "verbose_name", None) or model_class.__name__
        label = str(label)[:1].upper() + str(label)[1:]
        not_found = GraphQLError(f"{label} not found.")
        has_tenant = any(
            f.attname == "tenant_id" for f in model_class._meta.concrete_fields
        )
        try:
            resolved_id = resolve_id_to_int(row_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError(f"Invalid ID: {row_id}")
        user = self.user

        @sync_to_async
        def _load():
            qs = model_class.objects.filter(id=resolved_id)
            if not has_tenant:
                tenants = _row_tenants(model_class, resolved_id)
                if not tenants:
                    return qs.filter(created_by=user).exists(), None, False
                return (
                    TenantedUser.objects.filter(
                        user=user, tenant_id__in=tenants, is_active=True
                    ).exists(),
                    None,
                    False,
                )
            rows = list(qs.values_list("tenant_id", flat=True)[:1])
            if not rows:
                return False, None, False
            row_tenant = rows[0]
            if row_tenant is None:
                return True, None, False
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

    def get_model(self) -> Model:
        """Get the model for the service."""
        raise NotImplementedError("Subclasses must implement this method.")

    async def validations(self):
        """Before save validations."""
        tenant_id = getattr(self.input, "tenant_id", None)
        if self.is_public and not tenant_id:
            raise GraphQLError("Tenant ID is required.")
        from utils.graphql.permissions import IGNITE_ADMIN_EXCLUDE
        _excluded = (
            getattr(self.user, "email", "") or ""
        ).lower() in IGNITE_ADMIN_EXCLUDE
        is_spark_admin = (
            await self.user.role.is_spark_admin
            if self.user and self.user.role and not _excluded
            else False
        )
        if (
            not self.is_public
            and not self.is_spark_schema
            and is_spark_admin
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

        security_log.note(tenant_id=tenant_pk)
        return tenant_pk

    async def save(self) -> Model:
        """Save the model."""
        # validate the input
        await self.validations()

        # get the model
        model_class = self.get_model()
        is_update: bool = hasattr(self.input, "id") and self.input.id is not None
        if is_update:
            model_id = getattr(self.input, "id", None)
            try:
                resolved_id = resolve_id_to_int(model_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid ID: {model_id}")
            try:
                model = await sync_to_async(model_class.objects.get)(id=resolved_id)
            except model_class.DoesNotExist:
                raise GraphQLError(f"{model_class.__name__} not found.")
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
        for key, value in list(params.items()):
            if key.endswith("_id") and value is not None:
                try:
                    params[key] = resolve_id_to_int(value)
                except (TypeError, ValueError, GraphQLError):
                    raise GraphQLError(f"Invalid {key}: {value}")
        for key, value in params.items():
            setattr(model, key, value)

        # set the tenant id
        setattr(model, "tenant_id", self.tenant_id)
        await sync_to_async(model.save)()
        return model
