from strawberry.tools import merge_types
from strawberry_django.optimizer import DjangoOptimizerExtension
# Monitored subclass: unexpected resolver crashes feed the backend
# error monitor (utils.error_monitor) instead of vanishing into a
# masked GraphQL 200.
from utils.graphql.monitored_schema import MonitoredJwtSchema as JwtSchema
from events.schema import EventQueryClient, EventMutationsClient
from events.distributor_scope import (
    DistributorReadOnly,
    DistributorScopeMutations,
    DistributorScopeQueries,
)
from recaps.schema import RecapQueryClient, RecapMutationsClient
from recaps.recap_ai import RecapAiMutations, RecapAiQueries
from recaps.feedback_themes import FeedbackThemeMutations, FeedbackThemeQueries
from recaps.comment_insights import CommentInsightQueries
from consumer_mentions.trends import MentionTrendQueries
from photo_library.schema import PhotoLibraryQueries
from recaps.weekly_summary import WeeklySummaryMutations, WeeklySummaryQueries
from recaps.program_brief import ProgramBriefMutations, ProgramBriefQueries
from brand_insights.chart_notes import ChartNoteMutations, ChartNoteQueries
from brand_insights.schema import (
    BrandInsightMutations,
    BrandInsightPacingMutations,
    BrandInsightPacingQueries,
    BrandInsightQueries,
)
from brand_insights.pitch_schema import PitchDeckMutations, PitchDeckQueries
from brand_chat.schema import BrandChatMutations, BrandChatQueries
from recaps.flag_explanation import RecapFlagExplanationQueries
from recaps.receipt_audit_schema import ReceiptAuditMutations, ReceiptAuditQueries
from recaps.store_number_schema import StoreNumberMutations, StoreNumberQueries
from recaps.metric_mapping_schema import (
    RecapMetricMappingMutations,
    RecapMetricMappingQueries,
)
from recaps.report_types import (
    CampaignReportQueries,
    ReportSubscriptionQueries,
    FieldSamplingReportMutations,
    ScheduledReportMutations,
    TenantGoalsMutations,
)
from recaps.explain_schema import DashboardExplainQueries
from recaps.list_search import ListSearchQueries
from recaps.month_highlight import MonthHighlightQueries
from recaps.store_profile import StoreProfileQueries
from recaps.sku_scorecard import SkuScorecardQueries
from recaps.cohort_analytics import CohortAnalyticsQueries
from recaps.program_dashboard_insights import ProgramDashboardInsightsQueries
from recaps.voice_intelligence import VoiceIntelligenceQueries
from recaps.data_portability import DataPortabilityMutations, DataPortabilityQueries
from receipts.schema import ReceiptQueryClient, ReceiptMutationsClient
from billing.schema import BillingQueryClient, BillingMutationsClient
from ambassadors.schema import AmbassadorQueryClient, AmbassadorMutationsClient
from tenants.schema import QueryClients, MutationClients
from tenants.standing_checkin_graphql import StandingCheckinMutations
from tenants.brand_kit import BrandKitMutations, BrandKitQueries
from tenants.brand_groups import BrandGroupMutations, BrandGroupQueries
from tenants.dashboard.schema import DashboardQueries
from tenants.dashboard.mutations import DashboardMutations
from jobs.schema import ClientJobMutations, ClientJobQueries
from academy.schema import AcademyQueryClient, AcademyMutationsClient
from documents.client_schema import DocumentMutationsClient, DocumentQueryClient
from availability.client_schema import (
    AvailabilityMutationsClient,
    AvailabilityQueryClient,
)
from wingspan.schema import WingspanQueryClient
from chats.schema import ChatQueryClient, ChatMutationsClient
from announcements.schema import AnnouncementQueryClient, AnnouncementMutationsClient
from jobboard.schema import JobBoardMutations, JobBoardQueries
from timeclock.schema import ClockLinkMutations, ClockLinkQueries
from recaps.checkin_issue_schema import CheckinIssueQueries
from ambassadors.product_qa_schema import BaProductQaMutations, BaProductQaQueries
from recaps.shelf_schema import ShelfCheckMutations, ShelfCheckQueries
from recaps.store_signals_schema import StoreSignalQueries
from recaps.client_deck_schema import (
    BestPhotoMutations,
    BestPhotoQueries,
    ClientRecapDraftMutations,
    ClientRecapDraftQueries,
)
from recap_decks.schema import ClientRecapDeckMutations, ClientRecapDeckQueries
from tenants.notification_pref_schema import (
    NotificationPreferenceMutations,
    NotificationPreferenceQueries,
)
from tenants.calendar.ical_schema import (
    CalendarFeedMutations,
    CalendarFeedQueries,
)
from spark_mcp.schema import AiConnectionMutations, AiConnectionQueries
from sales_assist.schema import SalesAssistMutations, SalesAssistQueries
from staffing.schema import IgniteStaffingMutations, IgniteStaffingQueries
from utils.utils import BlockIntrospectionForAnonymous
from legal.graphql_extension import LegalAcceptanceGate
from legal.schema import LegalMutations, LegalQueries
from pilot.schema import PilotMutations, PilotQueries
from inventory.schema import InventoryMutations, InventoryQueries
from utils.graphql.gcs_schema import GCSQuery
from utils.abuse.graphql_extension import guardrail_extensions
from utils.abuse.persisted_queries import PersistedQueryExtension

# Clients Schemas
QueryClients = merge_types(
    "Query",
    (
        EventQueryClient,
        DistributorScopeQueries,
        RecapQueryClient,
        CampaignReportQueries,
        ReportSubscriptionQueries,
        CheckinIssueQueries,
        BaProductQaQueries,
        ShelfCheckQueries,
        StoreSignalQueries,
        DashboardExplainQueries,
        BestPhotoQueries,
        ClientRecapDraftQueries,
        ClientRecapDeckQueries,
        ListSearchQueries,
        StoreProfileQueries,
        SkuScorecardQueries,
        CohortAnalyticsQueries,
        ProgramDashboardInsightsQueries,
        VoiceIntelligenceQueries,
        DataPortabilityQueries,
        MonthHighlightQueries,
        NotificationPreferenceQueries,
        CalendarFeedQueries,
        RecapAiQueries,
        FeedbackThemeQueries,
        CommentInsightQueries,
        MentionTrendQueries,
        PhotoLibraryQueries,
        WeeklySummaryQueries,
        ProgramBriefQueries,
        BrandInsightQueries,
        ChartNoteQueries,
        BrandInsightPacingQueries,
        PitchDeckQueries,
        BrandChatQueries,
        RecapFlagExplanationQueries,
        ReceiptAuditQueries,
        StoreNumberQueries,
        RecapMetricMappingQueries,
        AmbassadorQueryClient,
        QueryClients,
        BrandKitQueries,
        ClientJobQueries,
        DashboardQueries,
        BrandGroupQueries,
        GCSQuery,
        AcademyQueryClient,
        DocumentQueryClient,
        AvailabilityQueryClient,
        WingspanQueryClient,
        ChatQueryClient,
        AnnouncementQueryClient,
        ReceiptQueryClient,
        BillingQueryClient,
        JobBoardQueries,
        ClockLinkQueries,
        AiConnectionQueries,
        SalesAssistQueries,
        IgniteStaffingQueries,
        LegalQueries,
        PilotQueries,
        InventoryQueries,
    ),
)
MutationClients = merge_types(
    "Mutation",
    (
        EventMutationsClient,
        DistributorScopeMutations,
        RecapMutationsClient,
        RecapAiMutations,
        FeedbackThemeMutations,
        ShelfCheckMutations,
        WeeklySummaryMutations,
        ProgramBriefMutations,
        BrandInsightMutations,
        ChartNoteMutations,
        BrandInsightPacingMutations,
        PitchDeckMutations,
        BrandChatMutations,
        RecapMetricMappingMutations,
        ReceiptAuditMutations,
        StoreNumberMutations,
        TenantGoalsMutations,
        ScheduledReportMutations,
        StandingCheckinMutations,
        NotificationPreferenceMutations,
        CalendarFeedMutations,
        FieldSamplingReportMutations,
        BestPhotoMutations,
        ClientRecapDraftMutations,
        ClientRecapDeckMutations,
        DataPortabilityMutations,
        MutationClients,
        BrandKitMutations,
        ClientJobMutations,
        AmbassadorMutationsClient,
        DashboardMutations,
        BrandGroupMutations,
        AcademyMutationsClient,
        DocumentMutationsClient,
        AvailabilityMutationsClient,
        ChatMutationsClient,
        AnnouncementMutationsClient,
        ReceiptMutationsClient,
        BillingMutationsClient,
        JobBoardMutations,
        ClockLinkMutations,
        BaProductQaMutations,
        AiConnectionMutations,
        SalesAssistMutations,
        IgniteStaffingMutations,
        LegalMutations,
        PilotMutations,
        InventoryMutations,
    ),
)

schema_clients = JwtSchema(
    query=QueryClients,
    mutation=MutationClients,
    extensions=[
        PersistedQueryExtension,
        DjangoOptimizerExtension,
        BlockIntrospectionForAnonymous,
        DistributorReadOnly,
        LegalAcceptanceGate,
        # Anti-scraping guardrails: token/depth/alias limits, per-user rate
        # limits, brand page-size cap, export/bulk caps + audit, usage log.
        *guardrail_extensions(),
    ],
)
