"""JwtSchema subclass that feeds UNEXPECTED resolver crashes to the error
monitor.

GraphQL resolver exceptions never reach Django's exception machinery — they
are masked into the response's ``errors`` list, so a crashing mutation looks
like a 200 to every log line we had. strawberry's default ``process_errors``
logs every error (including expected business denials like "Event not
found."), which would flood the monitor with noise. This override splits
them:

- expected: the resolver deliberately raised GraphQLError → INFO log only.
- unexpected: any other exception type escaped a resolver → ERROR log with
  exc_info, which the ErrorEventLogHandler turns into a BackendErrorEvent +
  throttled alert email.
"""

from __future__ import annotations

from dataclasses import replace
import logging

from graphql import GraphQLError
from gqlauth.core.middlewares import JwtSchema
import strawberry
from strawberry.extensions import SchemaExtension
from strawberry.schema.config import StrawberryConfig
from strawberry.types.graphql import OperationType

from tenants.inputs import CssVariablesDict
from utils.sidebar_counts_cache import invalidate_sidebar_counts

logger = logging.getLogger("spark.graphql")
_expected_logger = logging.getLogger("spark.graphql.expected")

_CSS_VARIABLES_DICT_SCALAR = strawberry.scalar(name="dict")


class _InvalidateSidebarCountsOnMutation(SchemaExtension):
    """Invalidate short-TTL sidebar badge cache after any GraphQL mutation
    (including bulk ``QuerySet.update`` / ``bulk_create`` paths that bypass
    Django ``post_save`` / ``post_delete`` signals)."""

    def on_operation(self):
        yield
        if self.execution_context.operation_type == OperationType.MUTATION:
            invalidate_sidebar_counts()


class MonitoredJwtSchema(JwtSchema):
    def __init__(self, *args, **kwargs):
        exts = list(kwargs.get("extensions") or [])
        if _InvalidateSidebarCountsOnMutation not in exts:
            exts.append(_InvalidateSidebarCountsOnMutation)
        kwargs["extensions"] = exts
        base_config = kwargs.get("config") or StrawberryConfig()
        merged_scalar_map = {
            CssVariablesDict: _CSS_VARIABLES_DICT_SCALAR,
            **(base_config.scalar_map or {}),
        }
        kwargs["config"] = replace(base_config, scalar_map=merged_scalar_map)
        super().__init__(*args, **kwargs)

    def process_errors(self, errors, execution_context=None) -> None:
        for error in errors or []:
            original = getattr(error, "original_error", None)
            if original is None or isinstance(original, GraphQLError):
                # Query validation problems / deliberate business denials —
                # normal traffic, not incidents.
                _expected_logger.info("GraphQL error: %s", error)
                continue
            logger.error(
                "Unhandled resolver exception at %s: %s",
                getattr(error, "path", None),
                error.message,
                exc_info=(type(original), original, original.__traceback__),
            )
