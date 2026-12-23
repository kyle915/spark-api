from django.urls import path, include
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
from utils.abuse.graphql_view import SparkGraphQLView as AsyncGraphQLView

from .schema_ambassador import schema_ambassador
from .schema_client import schema_clients
from .schema_spark import schema_spark
from .schema_mobile import schema_mobile
from billing import views as billing_views
from events.sheet_event_confirmation_views import (
    BrandGroupSheetEventConfirmationView,
    LiquidDeathSheetEventConfirmationView,
    LongDrinkSheetEventConfirmationView,
    TorchSheetEventConfirmationView,
)
from pilot import views as pilot_views
from utils.admin_ops_views import admin_ba_reliability_view
from utils.mobile_app import mobile_app_view

urlpatterns = [
    path(
        "api/v483927/graphql/spark",
        csrf_exempt(
            AsyncGraphQLView.as_view(
                schema=schema_spark,
                graphql_ide="graphiql" if settings.DEBUG else None,
            )
        ),
    ),
    path(
        "api/v615204/graphql/clients",
        csrf_exempt(
            AsyncGraphQLView.as_view(
                schema=schema_clients,
                graphql_ide="graphiql" if settings.DEBUG else None,
            )
        ),
    ),
    path(
        "api/v839471/graphql/ambassadors",
        csrf_exempt(
            AsyncGraphQLView.as_view(
                schema=schema_ambassador,
                graphql_ide="graphiql" if settings.DEBUG else None,
            )
        ),
    ),
    path(
        "api/v270986/graphql/mobile",
        mobile_app_view(
            AsyncGraphQLView.as_view(
                schema=schema_mobile,
                graphql_ide="graphiql" if settings.DEBUG else None,
            )
        ),
    ),
    path(
        "api/v348263/graphql/mobile",
        mobile_app_view(
            AsyncGraphQLView.as_view(
                schema=schema_mobile,
                graphql_ide="graphiql" if settings.DEBUG else None,
            )
        ),
    ),
    # Internal cron endpoints — `X-Cron-Secret` header guards each.
    # The path is intentionally not under /api/ so casual scanners
    # looking for GraphQL surface don't trip on it. See
    # `digest/cron_views.py` for the secret-validation flow.
    # Official Spark MCP server for brands' AI apps (Claude, ChatGPT):
    # /mcp, /oauth/*, and the /.well-known OAuth metadata. These paths are
    # public and stable on purpose — brands paste <api>/mcp into their AI app.
    # See spark_mcp/ and docs/spark-mcp.md.
    path("", include("spark_mcp.urls")),
    path("internal/cron/", include("digest.urls")),
    path("internal/cron/", include("timeclock.cron_urls")),
    path("internal/cron/", include("product_knowledge.cron_urls")),
    path("internal/cron/", include("consumer_mentions.cron_urls")),
    path("internal/cron/", include("photo_library.cron_urls")),
    path("internal/cron/", include("utils.abuse.urls")),
    path("internal/cron/", include("sales_assist.cron_urls")),
    path("internal/cron/", include("staffing.cron_urls")),
    # Authenticated Ask Spark SSE streaming endpoint (same JWT auth + tenant
    # isolation as /api/v615204/graphql/clients). See brand_chat/views.py.
    path("api/brand-chat/", include("brand_chat.urls")),
    # Authenticated Brand Kit Visual Studio endpoints (1-click SKU studio
    # packshots, undo revert, Ideal Tasting Table Setup & Buyer Pitch Cover).
    # Zero DB migrations.
    path("api/brand-kit/studio/", include("tenants.brand_kit_studio_urls")),
    # Ignite admin-only AI spend & telemetry rollups (24h / 7d / 30d).
    path("api/admin/ai-telemetry/", include("utils.ai_telemetry_urls")),
    path("api/admin/ai-telemetry", include("utils.ai_telemetry_urls")),
    # Ignite admin-only cross-tenant morning ops triage counts across brands.
    path("api/admin/ops-triage", include("utils.ops_triage_urls")),
    # Ignite admin-only workspace preview, regional market rosters & system ops summary.
    path("api/admin/ops/", include("utils.admin_ops_urls")),
    # Ignite admin-only unified BA reliability scorecard (show-up, on-time, recap, rating).
    path("api/admin/ba-reliability", admin_ba_reliability_view, name="admin-ba-reliability"),
    path("api/admin/ba-reliability/", admin_ba_reliability_view, name="admin-ba-reliability-slash"),
    # Ignite admin-only batch draft invoice generation (zero schema churn).
    path("api/billing/invoices/batch-draft", billing_views.batch_draft_invoices_view, name="billing-batch-draft-invoices"),
    path("api/billing/invoices/batch-draft/", billing_views.batch_draft_invoices_view, name="billing-batch-draft-invoices-slash"),
    # Authenticated BrandWorkspace shared links list & revoke (tokens masked).
    path("api/pilot/workspace-share-links/<str:link_id>/revoke", pilot_views.revoke_workspace_share_link_view, name="pilot-workspace-share-links-revoke"),
    path("api/pilot/workspace-share-links/<str:link_id>/revoke/", pilot_views.revoke_workspace_share_link_view, name="pilot-workspace-share-links-revoke-slash"),
    path("api/pilot/workspace-share-links", pilot_views.workspace_share_links_view, name="pilot-workspace-share-links"),
    path("api/pilot/workspace-share-links/", pilot_views.workspace_share_links_view, name="pilot-workspace-share-links-slash"),
    # Authenticated read-only BI CSV feeds (/api/exports/v1/<dataset>.csv)
    path("api/exports/v1/", include("recaps.bi_export_urls")),
    # Public, token-authenticated endpoints (no JWT). These power the
    # one-click "Review & approve" email flow — clients click a signed
    # link and land on a page they can actually act on, even if they're
    # not logged into Spark. See `events/views.py` for the contract.
    path("api/public/", include("events.urls")),
    # Public, token-authenticated consumer receipt upload (no JWT). Shoppers
    # scan a per-event QR / open a link and upload a purchase receipt; the
    # token resolves to the event + tenant. See `receipts/views.py`.
    path("api/public/", include("receipts.urls")),
    # Public, token-authenticated Client Campaign Report (no JWT). A signed
    # share token resolves to a request's aggregate report (JSON) and the
    # branded report PDF. See `recaps/report_views.py`.
    path("api/public/", include("recaps.report_urls")),
    # Public, token-authenticated client invoice (no JWT). A signed share
    # token resolves to one invoice (camelCase JSON) and the branded invoice
    # PDF. See `billing/views.py`.
    path("api/public/", include("billing.urls")),
    path("api/public/", include("pilot.urls")),
    # Public, token-authenticated Buyer Pitch Deck leave-behind (no JWT).
    # Optional passcode unlock. See brand_insights/pitch_views.py.
    path("api/public/", include("brand_insights.urls")),
    # Public, token-authenticated one-click shift-extension approval (no JWT).
    # The admin "Extension requested" email links here. See `ambassadors/views.py`.
    path("api/public/", include("ambassadors.urls")),
    # Public, code-gated BA training hub (no JWT). A brand's BAs frequently
    # aren't Spark users at the moment training matters — they're hired for
    # one campaign and get a link by text — so `/training/<code>` is
    # read-only and needs no login. See `academy/training_views.py`.
    path("api/public/", include("academy.urls")),
    # Public, token-authenticated iCal (.ics) calendar feeds & single-shift downloads.
    # See `tenants/calendar/ical.py`.
    path("api/public/", include("tenants.calendar.urls")),
    # Public BA job board: `/jobs/<token>` lists a brand's open plan gigs
    # and books BAs onto them. See `jobboard/views.py`.
    path("api/public/", include("jobboard.urls")),
    # Public 1-tap No-Show Rescue claim (`/api/public/rescue/<token>`).
    path("api/public/", include("staffing.urls")),
    # Generic public clock in/out: `/clock/<token>` (name, email, market,
    # address + one GPS fix per punch, mirrored to a Google Sheet). See
    # `timeclock/views.py`.
    path("api/public/", include("timeclock.urls")),
    # On-demand recap photo thumbnails (utils/thumb_views.py).
    path("api/public/img/", include("utils.thumb_urls")),
    # Inline recap video playback. .mov is redirected with Content-Type
    # video/mp4 and Content-Disposition inline so Chrome plays H.264
    # clips instead of downloading them. See utils/media_views.py.
    path("api/public/media/", include("utils.media_urls")),
    # Cloud Tasks handler endpoints (no JWT, `X-Tasks-Secret` shared-secret
    # gated). The feature-flagged async path for recap approval enqueues a
    # task that POSTs here to run the client/RMM email + PDF in the
    # background. Fails closed (403) when the secret is unset. See
    # `tasks/views.py`.
    path("api/tasks/", include("tasks.urls")),
    # Resend bounce/complaint webhook (Svix HMAC-SHA256 verified, fails closed).
    path("api/webhooks/", include("utils.resend_urls")),
    # Retail-schedule Sheet → Event Confirmation / cancel (Apps Script).
    # Gated by each sheet's own key (events/sheet_keys.py); sheet id allowlisted
    # (Torch, Liquid Death, Famus / Alcohol Armor / Wook / Pivot, and Long Drink
    # on EVENT CALENDAR).
    # See events/sheet_event_confirmation_views.py.
    path(
        "internal/torch-sheet-event-confirmation",
        csrf_exempt(TorchSheetEventConfirmationView.as_view()),
    ),
    path(
        "internal/liquid-death-sheet-event-confirmation",
        csrf_exempt(LiquidDeathSheetEventConfirmationView.as_view()),
    ),
    path(
        "internal/brand-group-sheet-event-confirmation",
        csrf_exempt(BrandGroupSheetEventConfirmationView.as_view()),
    ),
    path(
        "internal/long-drink-sheet-event-confirmation",
        csrf_exempt(LongDrinkSheetEventConfirmationView.as_view()),
    ),
]

# Add RQ dashboard in DEBUG mode
if settings.DEBUG:
    urlpatterns += [
        path("django-rq/", include("django_rq.urls")),
    ]
