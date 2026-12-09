import strawberry

from recaps.mutations import RecapMutations
from recaps.ops_clean_queue import OpsCleanQueueQueries
from recaps import queries


@strawberry.type
class RecapQuerySpark(
    queries.RecapQueries,
    queries.RecapMobileQueries,
    OpsCleanQueueQueries,
):
    pass


@strawberry.type
class RecapQueryClient(
    queries.RecapQueries,
    OpsCleanQueueQueries,
):
    pass


@strawberry.type
class RecapQueryMobile(
    queries.RecapMobileQueries,
):
    pass


@strawberry.type
class RecapMutationsSpark(
    RecapMutations,
):
    pass


@strawberry.type
class RecapMutationsClient(
    RecapMutations,
):
    pass


@strawberry.type
class RecapMutationsMobile(
    RecapMutations,
):
    pass
