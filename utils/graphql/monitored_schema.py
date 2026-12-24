"""JwtSchema subclass that feeds UNEXPECTED resolver crashes to the error
monitor.

GraphQL resolver exceptions never reach Django's exception machinery — they
are masked into the response's ``errors`` list, so a crashing mutation looks
like a 200 to every log line we had. strawberry's default ``process_errors``
logs every error (including expected business denials like "Event not
found."), which would flood the monitor with noise. This override splits
them:

- expected: the resolver deliberately raised GraphQLError, or said no in
  another way → INFO log only.
- unexpected: any other exception type escaped a resolver → ERROR log with
  exc_info, which the ErrorEventLogHandler turns into a BackendErrorEvent +
  throttled alert email. When it says what was wrong with the request, there is
  no email: anybody can send a wrong id.
"""

from __future__ import annotations

from dataclasses import replace
import logging
import re
import traceback

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DataError
from graphql import GraphQLError
from gqlauth.core.middlewares import JwtSchema
import strawberry
from strawberry.extensions import SchemaExtension
from strawberry.schema.config import StrawberryConfig
from strawberry.types.graphql import OperationType

from tenants.inputs import CssVariablesDict
from utils import security_log, security_log_graphql
from utils.ambassador_sign_in import ExplainAmbassadorSignInOff
from utils.log_cleanup import shorter
from utils.sidebar_counts_cache import invalidate_sidebar_counts

logger = logging.getLogger("spark.graphql")
_expected_logger = logging.getLogger("spark.graphql.expected")

_CSS_VARIABLES_DICT_SCALAR = strawberry.scalar(name="dict")

# How the GraphQL library words a problem with what was sent. It repeats the
# whole input, so only the part before that is written.
_LIBRARY_WORDS = re.compile(
    r"^Syntax Error|has invalid value|invalid value|cannot represent|does not exist in '"
    r"|^Expected (?:a )?value|\bfound: ",
    re.I,
)
_REPEATS_INPUT = re.compile(
    r"[,.;:] *(?:found\b|did you mean\b)|(?<=invalid value)[ :]*[{\[\"']", re.I
)
_NOT_IN_ENUM = re.compile(r"Value .* does not exist in '(\w+)' enum.*", re.S)
_CANNOT_REPRESENT = re.compile(r"cannot represent[\w \-]*")
_NAME_IN_QUOTES = re.compile(r"(['\"])([$@]{0,2}[A-Za-z_][\w.!\[\]():]{0,79})\1")
_WRONG_ID = re.compile(r"\b(Invalid [\w ]{1,40}?: ?)(?!\d{1,18}\b)\S.*", re.S)
# How Python, Django and the database say that a value cannot be used.
_UNUSABLE = re.compile(
    r"invalid literal for|expected a number but got|could not convert string|isoformat string"
    r"|badly formed|out of range|must be in|cannot contain NUL",
    re.I,
)
# Strawberry's words when an extension looks at a query that could not be read.
_NO_QUERY = "No GraphQL document available"
_WORDS = 300
# How much of an error's own text is written. It can repeat all that was sent, and
# would leave no room in the line for the traceback.
_MESSAGE = 2000


def _library_words(message: str) -> str:
    """What was wrong, with the names of fields and types and none of the values."""
    text = _NOT_IN_ENUM.sub(r"Value is not in the \1 enum.", message)
    text = _REPEATS_INPUT.split(text, maxsplit=1)[0]
    if text.startswith("Syntax Error"):
        return re.split(r"['\"]", text, maxsplit=1)[0].strip()
    represent = _CANNOT_REPRESENT.search(text)
    if represent is not None:
        text = text[: represent.end()]
    text = _NAME_IN_QUOTES.sub(r"\2", text)
    return re.split(r"['\"{]", text, maxsplit=1)[0].strip()


def _refused(error, original) -> bool:
    """The resolver said no, by the activity log's rule. A permission error of the
    system itself, such as a file that cannot be opened, has a number."""
    return isinstance(original, GraphQLError) or (
        getattr(original, "errno", None) is None
        and security_log_graphql._refusal(error) is not None
    )


def _about_the_request(original) -> bool:
    """Whether the error is about a value that was sent, not a fault in Spark."""
    if isinstance(original, (ValidationError, UnicodeError)):
        return True
    if str(original) == _NO_QUERY:
        return True
    if not isinstance(original, (ValueError, DataError)):
        return False
    if _UNUSABLE.search(str(original)):
        return True
    # Our own ``raise ValueError("Tenant not found.")``.
    last = traceback.extract_tb(original.__traceback__)[-1:]
    return any(
        one.filename.startswith(str(settings.BASE_DIR))
        and "site-packages" not in one.filename
        and (one.line or "").startswith("raise ")
        for one in last
    )


def _field(error) -> str:
    """The schema's name for the field that failed."""
    name = getattr(next(iter(getattr(error, "nodes", None) or ()), None), "name", None)
    return getattr(name, "value", "")


def expected_words(error) -> str:
    """One line for an error that is normal traffic. ``str(error)`` would add a
    copy of the request, so this never uses it."""
    message = str(getattr(error, "message", "") or "")[:_MESSAGE]
    if getattr(error, "original_error", None) is None or _LIBRARY_WORDS.search(message):
        message = _library_words(message)
    text = _WRONG_ID.sub(r"\1[hidden]", message)
    where = [".".join(str(part) for part in getattr(error, "path", None) or ())[:120]]
    where += [f"{at.line}:{at.column}" for at in (getattr(error, "locations", None) or [])[:1]]
    found = ", ".join(part for part in where if part)
    return f"{text[:_WORDS]} ({found})" if found else text[:_WORDS]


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
        if ExplainAmbassadorSignInOff not in exts:
            exts.append(ExplainAmbassadorSignInOff)
        kwargs["extensions"] = exts
        self._log_label = next(
            (one.schema_label for one in exts if hasattr(one, "schema_label")), None
        )
        base_config = kwargs.get("config") or StrawberryConfig()
        merged_scalar_map = {
            CssVariablesDict: _CSS_VARIABLES_DICT_SCALAR,
            **(base_config.scalar_map or {}),
        }
        kwargs["config"] = replace(base_config, scalar_map=merged_scalar_map)
        super().__init__(*args, **kwargs)
        security_log_graphql.watch_roots(self._schema)

    async def execute(self, *args, **kwargs):
        """An extension that turns a request away before the others have started
        leaves nobody to write its activity log line, so that is done here."""
        result = await super().execute(*args, **kwargs)
        context = security_log.current()
        errors = getattr(result, "errors", None)
        if errors and context is not None and not context.get("graphql"):
            security_log_graphql.refused(
                self._log_label, kwargs.get("operation_name"), errors[0]
            )
        return result

    def process_errors(self, errors, execution_context=None) -> None:
        for error in errors or []:
            original = getattr(error, "original_error", None)
            if original is None or _refused(error, original):
                # Query validation problems / deliberate business denials —
                # normal traffic, not incidents.
                _expected_logger.info("GraphQL error: %s", expected_words(error))
                continue
            logger.error(
                "Unhandled resolver exception at %s: %s",
                getattr(error, "path", None),
                shorter(str(error.message), _MESSAGE),
                exc_info=(type(original), original, original.__traceback__),
                extra={
                    "graphql_field": _field(error),
                    "about_the_request": _about_the_request(original),
                },
            )
