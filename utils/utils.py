import re
from typing import Any, Type, TypeVar

from graphql import BREAK, GraphQLError, Visitor, parse, visit
from strawberry.extensions import SchemaExtension

from utils.graphql.inputs import SparkGraphQLInput

_INTROSPECTION_FIELD_RE = re.compile(r"\b(?:__schema|__type)\b", re.IGNORECASE)


def _has_introspection_field(query_str: str) -> bool:
    """Return True if ``query_str`` contains a ``__schema`` or ``__type`` field."""
    if not query_str or not _INTROSPECTION_FIELD_RE.search(query_str):
        return False
    try:
        doc = parse(query_str, max_tokens=5000)
    except GraphQLError:
        # Unparseable / oversized query containing a word-boundary introspection
        # token should fail closed for anonymous callers.
        return True

    found = False

    class _Visitor(Visitor):
        def enter_field(self, node, *_args):
            nonlocal found
            if node.name.value in ("__schema", "__type"):
                found = True
                return BREAK

    visit(doc, _Visitor())
    return found


class BlockIntrospectionForAnonymous(SchemaExtension):
    allowed_mutations = [
        "SocialAuthGoogle",
        "SocialAuthApple",
        "CreateRequest",
        "UpdateRequest",
        "CreatePublicAmbassador",
        "AcceptAmbassadorInvitation",
    ]

    def on_operation(self):
        ctx = self.execution_context.context
        request = ctx.get("request") if isinstance(ctx, dict) else getattr(ctx, "request", None)
        user = getattr(request, "user", None)
        raw_query = self.execution_context.query or ""

        if not (user and user.is_authenticated):
            # Inspect actual AST fields rather than short-circuiting on
            # operation_name (which allowed spoofed operationName="SocialAuthGoogle"
            # to run __schema) and rather than substring-matching "__type" (which
            # blocked legitimate __typename selections).
            if _has_introspection_field(raw_query):
                raise GraphQLError(
                    "Introspection is disabled for unauthenticated users.")
        yield


class ROLE_ID:
    Ambassadors = 1
    SparkAdmin = 2
    Client = 3


MutationResponseType = TypeVar("MutationResponseType")


def build_mutation_response(
    response_cls: Type[MutationResponseType],
    *,
    success: bool,
    message: str,
    input_obj: SparkGraphQLInput | None = None,
    **extra_fields: Any,
) -> MutationResponseType:
    """Helper to keep relay clientMutationId propagation consistent."""
    client_mutation_id = getattr(input_obj, "client_mutation_id", None)
    return response_cls(
        success=success,
        message=message,
        client_mutation_id=client_mutation_id,
        **extra_fields,
    )


def default_tenant_theme():
    """
    Default DaisyUI-compatible theme variables for a tenant.

    Stored as a flat mapping of CSS custom property names to string values so
    the frontend can apply them directly.
    """
    return {
        "color-scheme": "dark",
        "--color-base-100": "oklch(14% 0 0)",
        "--color-base-200": "oklch(20% 0 0)",
        "--color-base-300": "oklch(26% 0 0)",
        "--color-base-content": "oklch(97% 0 0)",
        "--color-primary": "oklch(88.7% 0.182 95.352)",
        "--color-primary-content": "oklch(24.3% 0.049 266.472)",
        "--color-secondary": "oklch(100% 0 0)",
        "--color-secondary-content": "oklch(76.7% 0.140 91.177)",
        "--color-accent": "hsl(358, 96%, 42%)",
        "--color-accent-content": "hsl(358, 93%, 94%)",
        "--color-neutral": "oklch(24.3% 0.049 266.472)",
        "--color-neutral-content": "oklch(76.7% 0.140 91.177)",
        "--color-info": "hsl(246, 60%, 42%)",
        "--color-info-content": "hsl(247, 61% , 80%)",
        "--color-success": "oklch(59% 0.145 163.225)",
        "--color-success-content": "oklch(97% 0.021 166.113)",
        "--color-warning": "hsl(35, 96% , 50%)",
        "--color-warning-content": "hsl(36, 96%, 20%)",
        "--color-error": "oklch(41.2% 0.154 9.509)",
        "--color-error-content": "hsl(358, 100%, 80%)",
        "--radius-selector": "0.25rem",
        "--radius-field": "1rem",
        "--radius-box": "1rem",
        "--size-selector": "0.25rem",
        "--size-field": "0.25rem",
        "--border": "1px",
        "--depth": "1",
        "--noise": "0",
    }
