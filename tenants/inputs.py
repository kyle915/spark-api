from enum import Enum
from typing import Any, NewType

import strawberry
from utils.graphql.inputs import SparkGraphQLInput

# Mapped in ``MonitoredJwtSchema`` via ``StrawberryConfig.scalar_map`` to the
# ``dict`` GraphQL scalar (preserving the exact ``cssVariables: dict`` SDL
# without using the deprecated ``strawberry.scalar(dict)`` inline syntax).
CssVariablesDict = NewType("CssVariablesDict", dict[str, Any])


@strawberry.enum
class RoleFilterEnum(Enum):
    AMBASSADOR = "ambassador"
    CLIENT = "client"
    SPARK = "spark-admin"


@strawberry.enum
class ColorSchemeEnum(str, Enum):
    DARK = "dark"
    LIGHT = "light"


@strawberry.input
class TenantFiltersInput:
    name: str | None = None
    request_url_name: str | None = None


@strawberry.input
class TenantThemeFiltersInput:
    tenant_id: strawberry.ID | None = None
    color_scheme: ColorSchemeEnum | None = None


@strawberry.input
class CreateOrUpdateTenantThemeInput(SparkGraphQLInput):
    tenant_id: strawberry.ID
    color_scheme: ColorSchemeEnum
    name: str | None = None
    # Arbitrary JSON-like mapping of CSS variable names to values
    css_variables: CssVariablesDict | None = None


@strawberry.input
class UserFiltersInput:
    tenant_id: strawberry.ID | None = None
    name: str | None = None
    email: str | None = None
    # Free-text search across first/last name and email (People page).
    search: str | None = None
    role: RoleFilterEnum | None = None
