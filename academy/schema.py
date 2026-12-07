import strawberry

from . import queries
from .mutations import AcademyMutations
from .readiness_schema import (
    BrandTrainingStudioMutations,
    BrandTrainingStudioQueries,
)


@strawberry.type
class AcademyQuerySpark(
    queries.AcademyQueries,
    queries.AcademyMobileQueries,
    BrandTrainingStudioQueries,
):
    pass


@strawberry.type
class AcademyQueryClient(
    queries.AcademyQueries,
    BrandTrainingStudioQueries,
):
    pass


@strawberry.type
class AcademyQueryMobile(queries.AcademyMobileQueries):
    pass


@strawberry.type
class AcademyMutationsSpark(
    AcademyMutations,
    BrandTrainingStudioMutations,
):
    pass


@strawberry.type
class AcademyMutationsClient(
    AcademyMutations,
    BrandTrainingStudioMutations,
):
    pass
