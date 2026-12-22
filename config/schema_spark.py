from strawberry.tools import merge_types
from strawberry_django.optimizer import DjangoOptimizerExtension
# Monitored subclass: unexpected resolver crashes feed the backend
# error monitor (utils.error_monitor) instead of vanishing into a
# masked GraphQL 200.
from utils.graphql.monitored_schema import MonitoredJwtSchema as JwtSchema
from events.schema import EventQuerySpark, EventMutationsSpark
from recaps.schema import RecapQuerySpark, RecapMutationsSpark
from ambassadors.schema import AmbassadorQuerySpark, AmbassadorMutationsSpark
from tenants.schema import MutationSpark, QuerySpark
from tenants.dashboard.schema import DashboardQueries
from tenants.dashboard.mutations import DashboardMutations
from jobs.schema import SparkJobMutations, SparkJobQueries
from academy.schema import AcademyQuerySpark, AcademyMutationsSpark
from wingspan.schema import WingspanQuerySpark
from chats.schema import ChatQuerySpark, ChatMutationsSpark
from announcements.schema import AnnouncementQuerySpark, AnnouncementMutationsSpark
from utils.utils import BlockIntrospectionForAnonymous
from legal.graphql_extension import LegalAcceptanceGate
from legal.schema import LegalMutations, LegalQueries
from events.distributor_scope import DistributorReadOnly
from utils.abuse.graphql_extension import SparkGuardrails, guardrail_extensions
from utils.abuse.persisted_queries import PersistedQueryExtension
from utils.graphql.gcs_schema import GCSQuery

# Spark Schemas
QuerySpark = merge_types(
    "Query", (EventQuerySpark, RecapQuerySpark, AmbassadorQuerySpark, QuerySpark, SparkJobQueries, DashboardQueries, GCSQuery, AcademyQuerySpark, WingspanQuerySpark, ChatQuerySpark, AnnouncementQuerySpark, LegalQueries))
MutationSpark = merge_types(
    "Mutation", (EventMutationsSpark, RecapMutationsSpark, MutationSpark, SparkJobMutations, AmbassadorMutationsSpark, DashboardMutations, AcademyMutationsSpark, ChatMutationsSpark, AnnouncementMutationsSpark, LegalMutations))

schema_spark = JwtSchema(
    query=QuerySpark,
    mutation=MutationSpark,
    extensions=[
        PersistedQueryExtension,
        DjangoOptimizerExtension,
        BlockIntrospectionForAnonymous,
        DistributorReadOnly,
        LegalAcceptanceGate,
        *guardrail_extensions(SparkGuardrails),
    ],
)
