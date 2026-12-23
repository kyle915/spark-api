import uuid as uuid_lib
from typing import Any

# Import strawberry_django first to ensure strawberry.django is available
import strawberry_django
import strawberry
from graphql import GraphQLError
from django.contrib.auth import get_user_model
from asgiref.sync import sync_to_async
from gqlauth.core.constants import Messages as GqlAuthMessages
from gqlauth.core.mixins import RelayMixin
from gqlauth.jwt.types_ import (
    ObtainJSONWebTokenInput,
    ObtainJSONWebTokenType,
    TokenType,
    VerifyTokenInput,
    VerifyTokenType,
)
from gqlauth.models import RefreshToken as GqlRefreshToken
from gqlauth.user import relay as mutations
from gqlauth.user.resolvers import (
    ObtainJSONWebTokenMixin,
    RefreshTokenMixin,
    VerifyTokenMixin,
)
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef, Q
from utils import security_log
from utils.ambassador_sign_in import (
    password_sign_in_refused,
    sign_in_off_errors,
    sign_in_refused,
)
from utils.stored_links import USER_PICTURE_FOLDERS, saved_file_url
from utils.graphql.ba_privacy import (
    BA_USER_COLUMNS,
    BaUserPrivate,
    ba_user_first_name,
    ba_user_hidden,
    ba_user_hidden_text,
    ba_user_last_name,
    fits_short_ba_name,
    resolve_ba_viewer,
    short_named_q,
    shown_brand_work,
)
from utils.graphql.permissions import (
    IsSparkAdminAccess,
    StrictIsAuthenticated,
    _is_admin_access,
    email_grants_ignite_admin,
    resolve_request_user_access,
)
from strawberry.relay import Node

from events.models import EventType

from .models import Role, Tenant, TenantTheme, TenantedUser
from .types import RoleType, TenantType, TenantThemeType
# BA self-profile type for the `me { ambassador { ... } }` resolver.
# Safe import: ambassadors.types imports tenants.types (not tenants.schema),
# so there is no import cycle.
from ambassadors.types import BaSelfProfileType
from .inputs import ColorSchemeEnum, TenantFiltersInput, UserFiltersInput
from .mutations import (
    AmbassadorsCustomRegister,
    ClientsCustomRegister,
    SparkCustomRegister,
    SparkTenantMutations,
    TenantThemeMutations,
    SparkUserMutations,
    AmbassadorUserMutations,
)
from .calendar import GoogleCalendarMutations, GoogleCalendarQueries
from .preferences import MyPreferencesQueries, MyPreferencesMutations
from .forms import TenantFormsQueries, TenantFormsMutations
from .launch_graphql import TenantLaunchMutations, TenantLaunchQueries
from .support import SupportTicketMutations, SupportTicketQueries
from .client_directory_schema import AdminClientDirectoryQueries
from utils.graphql.relay import (
    CountableConnection,
    connection_from_queryset_async,
)
from utils.graphql.mixins import resolve_id_to_int

User = get_user_model()

# All a visitor who is not signed in may learn about a brand.
_PUBLIC_TENANT_COLUMNS = (
    "id", "uuid", "name", "slug", "image", "request_url_name",
    "auto_approve_requests", "brand_group",
)


def _public_brand(request_url_name: str) -> Tenant | None:
    """The brand behind a public form, as an unsaved copy that holds only the
    columns above, so a column added later starts out private."""
    row = Tenant.objects.filter(request_url_name=request_url_name).first()
    if row is None:
        return None
    brand = Tenant(**{name: getattr(row, name) for name in _PUBLIC_TENANT_COLUMNS})
    setattr(
        brand, "_prefetched_objects_cache",
        {"checkin_event_types": EventType.objects.none()},
    )
    return brand



# @strawberry.django.type(model=get_user_model(), name="CustomUserType")
@strawberry_django.type(User)
class CustomUserType(Node):
    uuid: strawberry.auto
    # A brand user can list the people on their brand, ambassadors included:
    # those rows get the short name and no contact details.
    username: strawberry.auto = strawberry_django.field(
        only=["username", *BA_USER_COLUMNS], extensions=[ba_user_hidden_text]
    )
    email: strawberry.auto = strawberry_django.field(
        only=["email", *BA_USER_COLUMNS], extensions=[ba_user_hidden_text]
    )
    first_name: strawberry.auto = strawberry_django.field(
        only=BA_USER_COLUMNS, extensions=[ba_user_first_name]
    )
    last_name: strawberry.auto = strawberry_django.field(
        only=BA_USER_COLUMNS, extensions=[ba_user_last_name]
    )
    role: RoleType
    # True iff requires_password_change is set on the User row —
    # admin-created BA whose temp password must be replaced before
    # they reach the app. Mobile routes into ChangePasswordScreen
    # when this is True.
    requires_password_change: strawberry.auto

    @strawberry.field
    def password_set(self) -> bool:
        """True when the user has a usable Django password hash on
        file. SSO-only signups (Apple, Google, magic-link-only) have
        ``has_usable_password() is False`` because ``set_password``
        was never called. Mobile uses this to decide whether to show
        the 'Set a password' option in the account screen — only
        relevant for users without one already.
        """
        try:
            return bool(self.has_usable_password())
        except Exception:
            return False

    @strawberry.field(name="lastLogin")
    async def last_login_iso(self, info: strawberry.Info) -> str | None:
        """ISO-8601 timestamp of the user's most recent sign-in.

        Visible to the user themselves and to Ignite/Spark admins (used on
        Team and Client Detail cards to distinguish pending invites from
        active logins); returns None for everyone else.
        """
        dt = getattr(self, "last_login", None)
        if not dt:
            return None
        try:
            requester = info.context.request.user
            if getattr(requester, "pk", None) == getattr(self, "pk", None):
                return dt.isoformat()
            role_slug, is_staff, is_super, email = await resolve_request_user_access(
                requester
            )
            if _is_admin_access(role_slug, is_staff, is_super, email):
                return dt.isoformat()
        except Exception:
            return None
        return None

    @strawberry.field(name="image", extensions=[ba_user_hidden])
    def image_url(self) -> str | None:
        """Return the public URL for the user image if any. Aliased
        via name= so the resolver doesn't shadow self.image.

        __dict__-first with safe getattr fallback. Bare __dict__-only
        broke avatars on optimizer-deferred queries; bare getattr was
        the original sync-crash hazard.
        """
        field_file = self.__dict__.get("image")
        if field_file is None:
            try:
                field_file = getattr(self, "image", None)
            except Exception:
                return None
        if not field_file:
            return None
        try:
            blob = field_file.name
        except Exception:
            blob = str(field_file)
        return saved_file_url(blob, USER_PICTURE_FOLDERS)

    @strawberry.field(extensions=[BaUserPrivate(everyone=True)])
    async def ambassador(self) -> BaSelfProfileType | None:
        """The authenticated user's own BA TALENT profile, if they have
        one. Backs the mobile `me { ambassador { ... } }` query. Returns
        None for non-BA users (admins/clients have no Ambassador row), and
        for anybody else's row unless the caller is Ignite staff: the profile
        holds the phone, home address, coordinates and files.
        """
        from ambassadors.models import Ambassador as AmbassadorModel
        from ambassadors.models import AmbassadorPhoto

        def _load():
            try:
                amb = AmbassadorModel.objects.select_related(
                    "user", "location", "location__state"
                ).get(user_id=self.pk)
            except AmbassadorModel.DoesNotExist:
                return None
            photos = list(AmbassadorPhoto.objects.filter(ambassador=amb))
            return BaSelfProfileType.from_ambassador(amb, photos)

        return await sync_to_async(_load)()


@strawberry.type
class TenantThemingQuery:
    @strawberry.field
    async def tenant_theme_public(
        self,
        info: strawberry.Info,
        request_url_name: str,
        color_scheme: ColorSchemeEnum = ColorSchemeEnum.DARK,
    ) -> TenantThemeType | None:
        """
        Public query to fetch a tenant theme by request URL name and color scheme.

        This is intentionally unauthenticated so that login and public pages
        can render tenant-specific branding.
        """

        def _theme():
            brand = _public_brand(request_url_name)
            if brand is None:
                return None
            theme = TenantTheme.objects.filter(
                tenant_id=brand.pk, color_scheme=color_scheme.value
            ).first()
            if theme is not None:
                theme.tenant = brand
            return theme

        return await sync_to_async(_theme)()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant_theme(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        color_scheme: ColorSchemeEnum = ColorSchemeEnum.DARK,
    ) -> TenantThemeType | None:
        """
        Authenticated query to fetch a tenant theme by tenant ID and color scheme.
        Ensures the requesting user belongs to the tenant.
        """
        user = info.context.request.user

        # Spark admins can view any tenant theme; others must belong to the tenant.
        role_slug = getattr(user.role, "slug", None)
        is_spark_admin = role_slug == Role.SPARK_ADMIN_SLUG
        try:
            resolved_tenant_id = resolve_id_to_int(tenant_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Invalid tenant ID.")
        if not is_spark_admin:
            has_access = await sync_to_async(
                lambda: TenantedUser.objects.filter(
                    user=user, tenant_id=resolved_tenant_id, is_active=True
                ).exists()
            )()
            if not has_access:
                raise GraphQLError(
                    "You do not have permission to view this tenant theme."
                )

        try:
            tenant = await sync_to_async(Tenant.objects.get)(pk=resolved_tenant_id)
        except Tenant.DoesNotExist:
            return None

        theme = await sync_to_async(
            lambda: TenantTheme.objects.filter(
                tenant=tenant, color_scheme=color_scheme.value
            ).first()
        )()
        return theme


@strawberry.type
class ServerInfoType:
    """Lightweight build/runtime snapshot — what's running right now.

    Used to verify a deploy without tailing Cloud Run logs. Exposed
    unauthenticated (matches `healthcheck`); contains no secrets.
    """

    # ISO-8601 timestamp of the server's now() at request time.
    server_time: str
    # Cloud Build / git SHA of the running revision. Comes from the
    # ``GIT_SHA`` env var if set; falls back to "dev".
    git_sha: str
    # Cloud Run revision tag (e.g. "spark-api-new-00035-nmp"). Falls
    # back to "local" outside Cloud Run.
    revision: str
    # True when the default database connection responds to SELECT 1.
    database_ok: bool


def _check_database_ok_sync() -> bool:
    """Run a SELECT 1 round-trip on the default connection.

    Pulled out so it can be wrapped by ``sync_to_async`` — Django's
    ``connection.cursor()`` does sync I/O, and Strawberry's mobile/spark
    schemas execute resolvers on the asyncio loop. Calling sync I/O
    directly there raises ``SynchronousOnlyOperation``, which the old
    catch-all blanket-converted into ``database_ok=False`` — making the
    probe always lie. Now the sync work runs on a worker thread.
    """
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            return bool(cursor.fetchone())
    except Exception:
        return False


async def _build_server_info() -> ServerInfoType:
    """Snapshot the running container — never raises.

    Async so the DB probe can be awaited via ``sync_to_async``. All
    callers (Spark, Client, Ambassador, Mobile schemas) await this.
    """
    import os
    from datetime import datetime, timezone as _tz

    # fresh_db_connection: the non-thread-sensitive pool thread can reuse a
    # server-closed connection; closing before the probe makes the health
    # check accurate instead of failing on a stale handle.
    from utils.db import fresh_db_connection

    db_ok = await sync_to_async(
        fresh_db_connection(_check_database_ok_sync), thread_sensitive=False
    )()

    return ServerInfoType(
        server_time=datetime.now(_tz.utc).isoformat(),
        git_sha=os.environ.get("GIT_SHA", "dev"),
        revision=os.environ.get("K_REVISION", "local"),
        database_ok=db_ok,
    )


@strawberry.type
class BackendErrorRow:
    """One distinct backend-error signature for the System Health page."""

    signature: str
    message: str
    location: str
    count: int
    first_seen: str
    last_seen: str


@strawberry.type
class CronRunRow:
    """Heartbeat for one internal cron: did it fire, when, and was it OK."""

    name: str
    last_run_at: str | None
    last_ok: bool
    last_status: int
    run_count: int
    hours_since: float | None


@strawberry.type
class SheetSyncErrorRow:
    """Tenant with a failed linked-sheet mirror (admin observability)."""

    slug: str
    request_id: int | None
    error_snippet: str
    last_sync_at: str | None


@strawberry.type
class CheckinFieldIssueSummaryRow:
    kind: str
    label: str
    count_24h: int
    count_72h: int


@strawberry.type
class CheckinFieldIssueRow:
    id: str
    created_at: str
    kind: str
    label: str
    detail: str
    code: str
    tenant_name: str
    tenant_slug: str
    event_uuid: str | None
    event_name: str


@strawberry.type
class AiTelemetryRow:
    key: str
    calls: int = 0
    errors: int = 0
    fallbacks: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    cache_hit_rate_pct: float = 0.0
    spend_usd: float = 0.0


@strawberry.type
class AiTelemetryType:
    window_hours: int = 24
    calls: int = 0
    errors: int = 0
    fallbacks: int = 0
    flex_calls: int = 0
    flex_fallbacks: int = 0
    flex_share_pct: float = 0.0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_rate_pct: float = 0.0
    avg_latency_ms: int = 0
    daily_spend_usd: float = 0.0
    daily_cap_usd: float = 0.0
    cap_exceeded: bool = False
    prompt_cache_retention: str = "24h"
    store_disabled: bool = True
    by_feature: list[AiTelemetryRow] = strawberry.field(default_factory=list)
    by_model: list[AiTelemetryRow] = strawberry.field(default_factory=list)
    by_tenant: list[AiTelemetryRow] = strawberry.field(default_factory=list)


@strawberry.type
class SystemHealthType:
    """Ignite-admin observability snapshot: what's running + what's broken.

    Surfaces the backend error monitor (digest.BackendErrorEvent — which
    also captures silent email/push delivery failures) and recent BA field
    check-in issues (recaps.CheckinFieldIssue) in the admin UI so problems
    are visible in-app, not just in logs or throttled alert emails.
    """

    server_time: str
    git_sha: str
    revision: str
    database_ok: bool
    errors_24h: int
    errors_7d: int
    distinct_signatures: int
    recent_errors: list[BackendErrorRow]
    cron_runs: list[CronRunRow]
    sheet_sync_error_tenant_count: int
    sheet_sync_errors: list[SheetSyncErrorRow]
    walkup_orphan_filed_count: int
    walkup_orphan_filed_famus_count: int
    checkin_issues_24h: int = 0
    checkin_issues_72h: int = 0
    checkin_issue_summary: list[CheckinFieldIssueSummaryRow] = strawberry.field(
        default_factory=list
    )
    recent_checkin_issues: list[CheckinFieldIssueRow] = strawberry.field(
        default_factory=list
    )
    ai_telemetry: AiTelemetryType | None = None


def _build_system_health_sync() -> dict:
    import datetime as _dt

    from django.utils import timezone as _tz

    from digest.models import BackendErrorEvent, CronRun
    from events.missing_recaps_gate import walkup_orphan_filed_count
    from recaps.checkin_issue_schema import KIND_LABELS
    from recaps.models import CheckinFieldIssue
    from tenants.models import Tenant

    now = _tz.now()
    day_ago = now - _dt.timedelta(hours=24)
    three_days_ago = now - _dt.timedelta(hours=72)
    week_ago = now - _dt.timedelta(days=7)
    qs = BackendErrorEvent.objects.all()
    recent = list(qs.order_by("-last_seen")[:25])
    crons = [
        CronRunRow(
            name=c.name,
            last_run_at=c.last_run_at.isoformat() if c.last_run_at else None,
            last_ok=c.last_ok,
            last_status=c.last_status,
            run_count=c.run_count,
            hours_since=(
                round((now - c.last_run_at).total_seconds() / 3600, 1)
                if c.last_run_at
                else None
            ),
        )
        for c in CronRun.objects.all()
    ]
    sheet_err_qs = (
        Tenant.objects.filter(linked_sheet_last_sync_error__isnull=False)
        .exclude(linked_sheet_last_sync_error="")
        .only(
            "slug",
            "linked_sheet_last_sync_error",
            "linked_sheet_last_sync_at",
            "linked_sheet_last_request_id",
        )
        .order_by("-linked_sheet_last_sync_at")[:15]
    )
    sheet_sync_errors = [
        SheetSyncErrorRow(
            slug=t.slug or "",
            request_id=t.linked_sheet_last_request_id,
            error_snippet=(t.linked_sheet_last_sync_error or "")[:200],
            last_sync_at=(
                t.linked_sheet_last_sync_at.isoformat()
                if t.linked_sheet_last_sync_at
                else None
            ),
        )
        for t in sheet_err_qs
    ]
    sheet_sync_error_tenant_count = (
        Tenant.objects.filter(linked_sheet_last_sync_error__isnull=False)
        .exclude(linked_sheet_last_sync_error="")
        .count()
    )
    famus = (
        Tenant.objects.filter(slug="famus-energy").only("id").first()
    )
    famus_id = getattr(famus, "id", None)

    checkin_qs = (
        CheckinFieldIssue.objects.filter(created_at__gte=three_days_ago)
        .exclude(kind__in=CheckinFieldIssue.NON_ISSUE_KINDS)
        .select_related("tenant", "event")
        .order_by("-created_at")
    )
    checkin_rows_all = list(
        checkin_qs.values_list("kind", "created_at")
    )
    checkin_24h = 0
    checkin_72h = len(checkin_rows_all)
    summary_map: dict[str, list[int]] = {}
    for kind_val, created_at in checkin_rows_all:
        bucket = summary_map.setdefault(kind_val, [0, 0])
        bucket[1] += 1
        if created_at and created_at >= day_ago:
            checkin_24h += 1
            bucket[0] += 1
    checkin_issue_summary = [
        CheckinFieldIssueSummaryRow(
            kind=k,
            label=KIND_LABELS.get(k, k.replace("_", " ").capitalize()),
            count_24h=counts[0],
            count_72h=counts[1],
        )
        for k, counts in sorted(
            summary_map.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0])
        )
    ]
    recent_checkin_issues = [
        CheckinFieldIssueRow(
            id=str(row.id),
            created_at=row.created_at.isoformat() if row.created_at else "",
            kind=row.kind,
            label=KIND_LABELS.get(row.kind, row.kind.replace("_", " ").capitalize()),
            detail=(row.detail or "")[:200],
            code=row.code or "",
            tenant_name=getattr(row.tenant, "name", "") or "",
            tenant_slug=getattr(row.tenant, "slug", "") or "",
            event_uuid=(
                str(row.event.uuid)
                if getattr(row, "event", None) and getattr(row.event, "uuid", None)
                else None
            ),
            event_name=(getattr(row.event, "name", "") or "")[:140],
        )
        for row in checkin_qs[:40]
    ]

    from utils.ai_telemetry import get_ai_telemetry_snapshot

    snap = get_ai_telemetry_snapshot(hours=24)

    def _to_ai_rows(items: list[dict]) -> list[AiTelemetryRow]:
        return [
            AiTelemetryRow(
                key=str(r.get("key") or ""),
                calls=int(r.get("calls") or 0),
                errors=int(r.get("errors") or 0),
                fallbacks=int(r.get("fallbacks") or 0),
                input_tokens=int(r.get("inputTokens") or 0),
                cached_tokens=int(r.get("cachedTokens") or 0),
                output_tokens=int(r.get("outputTokens") or 0),
                cache_hit_rate_pct=float(r.get("cacheHitRatePct") or 0.0),
                spend_usd=float(r.get("spendUsd") or 0.0),
            )
            for r in (items or [])
        ]

    ai_telemetry = AiTelemetryType(
        window_hours=int(snap.get("windowHours") or 24),
        calls=int(snap.get("calls") or 0),
        errors=int(snap.get("errors") or 0),
        fallbacks=int(snap.get("fallbacks") or 0),
        flex_calls=int(snap.get("flexCalls") or 0),
        flex_fallbacks=int(snap.get("flexFallbacks") or 0),
        flex_share_pct=float(snap.get("flexSharePct") or 0.0),
        input_tokens=int(snap.get("inputTokens") or 0),
        cached_tokens=int(snap.get("cachedTokens") or 0),
        output_tokens=int(snap.get("outputTokens") or 0),
        reasoning_tokens=int(snap.get("reasoningTokens") or 0),
        cache_hit_rate_pct=float(snap.get("cacheHitRatePct") or 0.0),
        avg_latency_ms=int(snap.get("avgLatencyMs") or 0),
        daily_spend_usd=float(snap.get("dailySpendUsd") or 0.0),
        daily_cap_usd=float(snap.get("dailyCapUsd") or 0.0),
        cap_exceeded=bool(snap.get("capExceeded")),
        prompt_cache_retention=str(snap.get("promptCacheRetention") or "24h"),
        store_disabled=bool(snap.get("storeDisabled", True)),
        by_feature=_to_ai_rows(snap.get("byFeature") or []),
        by_model=_to_ai_rows(snap.get("byModel") or []),
        by_tenant=_to_ai_rows(snap.get("byTenant") or []),
    )

    return {
        "cron_runs": crons,
        "ai_telemetry": ai_telemetry,
        "sheet_sync_errors": sheet_sync_errors,
        "sheet_sync_error_tenant_count": sheet_sync_error_tenant_count,
        "walkup_orphan_filed_count": walkup_orphan_filed_count(),
        "walkup_orphan_filed_famus_count": (
            walkup_orphan_filed_count(famus_id) if famus_id else 0
        ),
        "checkin_issues_24h": checkin_24h,
        "checkin_issues_72h": checkin_72h,
        "checkin_issue_summary": checkin_issue_summary,
        "recent_checkin_issues": recent_checkin_issues,
        "errors_24h": qs.filter(last_seen__gte=day_ago).count(),
        "errors_7d": qs.filter(last_seen__gte=week_ago).count(),
        "distinct_signatures": qs.count(),
        "recent": [
            BackendErrorRow(
                signature=r.signature,
                message=(r.message or "")[:300],
                location=r.location or "",
                count=r.count,
                first_seen=r.first_seen.isoformat() if r.first_seen else "",
                last_seen=r.last_seen.isoformat() if r.last_seen else "",
            )
            for r in recent
        ],
    }


@strawberry.type
class SuppressedEmailType:
    email: str
    event_type: str
    reason: str
    bounce_type: str
    suppressed_at: str
    svix_id: str


@strawberry.type
class UnsuppressEmailResponse:
    success: bool
    message: str
    email: str = ""


@strawberry.type
class EmailDeliveryConfigHealth:
    resend_api_configured: bool
    resend_webhook_configured: bool
    pos_inbound_secret_configured: bool
    suppressed_count: int


async def _require_ignite_admin(info):
    request = getattr(getattr(info, "context", None), "request", None)
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise PermissionDenied("Only Ignite admins have access to this.")
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if not _is_admin_access(role_slug, is_staff, is_super, email):
        raise PermissionDenied("Only Ignite admins have access to this.")
    return user


@strawberry.type
class SystemHealthQueries:
    """``systemHealth`` and email delivery ops on BOTH Spark and Clients schemas.

    The admin web app talks to /graphql/clients, but this field used to live
    only on QuerySpark, so the System Health page got "Cannot query field
    'systemHealth'" on every load.
    """

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def system_health(self, info: strawberry.Info) -> SystemHealthType | None:
        """Ignite-admin only; others get null (the FE hides the page)."""
        user = info.context.request.user
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return None
        info_snap = await _build_server_info()
        data = await sync_to_async(_build_system_health_sync, thread_sensitive=True)()
        return SystemHealthType(
            server_time=info_snap.server_time,
            git_sha=info_snap.git_sha,
            revision=info_snap.revision,
            database_ok=info_snap.database_ok,
            errors_24h=data["errors_24h"],
            errors_7d=data["errors_7d"],
            distinct_signatures=data["distinct_signatures"],
            recent_errors=data["recent"],
            cron_runs=data["cron_runs"],
            sheet_sync_error_tenant_count=data["sheet_sync_error_tenant_count"],
            sheet_sync_errors=data["sheet_sync_errors"],
            walkup_orphan_filed_count=data["walkup_orphan_filed_count"],
            walkup_orphan_filed_famus_count=data["walkup_orphan_filed_famus_count"],
            checkin_issues_24h=data["checkin_issues_24h"],
            checkin_issues_72h=data["checkin_issues_72h"],
            checkin_issue_summary=data["checkin_issue_summary"],
            recent_checkin_issues=data["recent_checkin_issues"],
            ai_telemetry=data["ai_telemetry"],
        )

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def suppressed_emails(
        self, info: strawberry.Info, limit: int = 50
    ) -> list[SuppressedEmailType]:
        """Ignite-admin only: currently bounce/complaint-suppressed email addresses."""
        await _require_ignite_admin(info)
        from utils.email_suppression import list_suppressed_emails

        rows = await sync_to_async(list_suppressed_emails, thread_sensitive=True)(
            limit=limit
        )
        return [
            SuppressedEmailType(
                email=r["email"],
                event_type=r["event_type"],
                reason=r["reason"],
                bounce_type=r["bounce_type"],
                suppressed_at=r["suppressed_at"],
                svix_id=r["svix_id"],
            )
            for r in rows
        ]

    @strawberry.field(permission_classes=[IsSparkAdminAccess])
    async def email_delivery_config_health(
        self, info: strawberry.Info
    ) -> EmailDeliveryConfigHealth:
        """Ignite-admin only: safe booleans for mail/webhook secret configuration."""
        await _require_ignite_admin(info)
        from django.conf import settings as django_settings
        from utils.email_suppression import count_suppressed_emails

        suppressed_count = await sync_to_async(
            count_suppressed_emails, thread_sensitive=True
        )()
        return EmailDeliveryConfigHealth(
            resend_api_configured=bool(
                (getattr(django_settings, "RESEND_API_KEY", "") or "").strip()
            ),
            resend_webhook_configured=bool(
                (getattr(django_settings, "RESEND_WEBHOOK_SECRET", "") or "").strip()
            ),
            pos_inbound_secret_configured=bool(
                (getattr(django_settings, "POS_INBOUND_EMAIL_SECRET", "") or "").strip()
            ),
            suppressed_count=int(suppressed_count),
        )


@strawberry.type
class SystemHealthMutations:
    """Ignite-admin System Health mutations on BOTH Spark and Clients schemas."""

    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def unsuppress_email(
        self, info: strawberry.Info, email: str
    ) -> UnsuppressEmailResponse:
        """Ignite-admin only: clear bounce/complaint suppression for an email address."""
        user = await _require_ignite_admin(info)
        from utils.email_suppression import (
            normalize_email,
            unsuppress_email as _unsuppress_email,
        )

        clean = normalize_email(email)
        if not clean:
            return UnsuppressEmailResponse(
                success=False,
                message="Enter a valid email address.",
                email="",
            )
        ok = await sync_to_async(_unsuppress_email, thread_sensitive=True)(
            clean, actor=user
        )
        return UnsuppressEmailResponse(
            success=bool(ok),
            message=(
                f"Unsuppressed {clean}."
                if ok
                else "Could not unsuppress email address."
            ),
            email=clean,
        )


def _selection_requests_any_field(
    info: strawberry.Info | None, target_names: frozenset[str]
) -> bool:
    """Fail-safe check whether a GraphQL selection requests any field in ``target_names``."""
    if info is None:
        return True
    root = getattr(info, "selected_fields", None)
    if not root:
        return True

    def _walk(selections, depth: int = 0) -> bool:
        if depth > 6:
            return True
        for sel in selections:
            if type(sel).__name__ == "FragmentSpread":
                return True
            name = getattr(sel, "name", None)
            if name in target_names:
                return True
            sub = getattr(sel, "selections", None)
            if sub and _walk(sub, depth + 1):
                return True
            if sub is None and name is None:
                return True
        return False

    return _walk(root)


_CHECKIN_EVENT_TYPES_FIELDS = frozenset(
    {
        "checkinPrograms",
        "checkin_programs",
        "checkinEventTypeNames",
        "checkin_event_type_names",
    }
)


async def _scoped_tenants_queryset(
    user,
    *,
    user_uuid: strawberry.ID | None = None,
    filters: TenantFiltersInput | None = None,
    request=None,
    info: strawberry.Info | None = None,
):
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    caller_uuid = str(getattr(user, "uuid", "") or "").strip().lower()
    requested_uuid = str(user_uuid).strip().lower() if user_uuid else ""
    needs_distinct = False

    if _is_admin_access(role_slug, is_staff, is_super, email):
        queryset = Tenant.active()
        if requested_uuid and requested_uuid != caller_uuid:
            queryset = queryset.filter(
                tenanted_users__is_active=True,
                tenanted_users__user__uuid=user_uuid,
            )
            needs_distinct = True
    else:
        if requested_uuid and requested_uuid != caller_uuid:
            queryset = Tenant.objects.none()
        else:
            queryset = Tenant.active().filter(
                tenanted_users__is_active=True,
                tenanted_users__user=user,
            )
            needs_distinct = True

    if filters:
        if filters.name:
            queryset = queryset.filter(name__icontains=filters.name)
        if filters.request_url_name:
            queryset = queryset.filter(
                request_url_name__icontains=filters.request_url_name
            )

    if needs_distinct:
        queryset = queryset.distinct()
    queryset = queryset.select_related("checkin_event_type", "default_external_rmm")
    if _selection_requests_any_field(info, _CHECKIN_EVENT_TYPES_FIELDS):
        queryset = queryset.prefetch_related("checkin_event_types")
    return queryset


@sync_to_async
def _users_shown_to(user, queryset, tenant_ids):
    """The rows of ``queryset`` a brand login may list on these brands: its own
    team, and the ambassadors with an approved booking or recap there. For a
    distributor login: on its own events, and no other distributor's logins."""
    from events.distributor_scope import (
        distributor_rows_q,
        own_side_q,
        recap_distributor_q,
    )

    team = ~Q(role__slug=Role.AMBASSADOR_SLUG)
    same_side = own_side_q(user)
    if same_side is not None:
        seats = TenantedUser.objects.filter(
            user_id=OuterRef("pk"), is_active=True, tenant_id__in=tenant_ids
        )
        team &= Q(Exists(seats.filter(same_side)))
    shown: Any = team | Q(pk=user.pk)
    for rows in shown_brand_work(
        tenant_ids, lambda field: distributor_rows_q(user, recap_distributor_q, field)
    ):
        shown |= Exists(rows.filter(ambassador__user_id=OuterRef("pk")))
    return queryset.filter(shown)


async def _filter_users_by_text(queryset, filters, info):
    """The name, email and search filters of ``users``. Whoever is shown an
    ambassador or a staff member as "First L." finds them by that, and not by
    email."""
    name = filters.name
    email = filters.email
    search = (getattr(filters, "search", None) or "").strip()
    if not (name or email or search):
        return queryset

    name_q = Q(first_name__icontains=name) | Q(last_name__icontains=name)
    email_q = Q(email__icontains=email)
    search_q = (
        Q(first_name__icontains=search)
        | Q(last_name__icontains=search)
        | Q(email__icontains=search)
    )
    viewer = await resolve_ba_viewer(info)
    if not viewer.sees_all:
        short_named = short_named_q(viewer)
        in_full = ~short_named

        def _by_short_name():
            if not (name or search):
                return []
            found = queryset.filter(short_named)
            return list(found.values_list("pk", "first_name", "last_name"))

        short_rows = await sync_to_async(_by_short_name)()

        def _shown_as(typed):
            return Q(
                pk__in=[
                    pk
                    for pk, first, last in short_rows
                    if fits_short_ba_name(typed, first, last)
                ]
            )

        name_q = (in_full & name_q) | _shown_as(name)
        email_q &= in_full
        search_q = (in_full & search_q) | _shown_as(search)
    if name:
        queryset = queryset.filter(name_q)
    if email:
        queryset = queryset.filter(email_q)
    if search:
        queryset = queryset.filter(search_q)
    return queryset


async def _scoped_single_tenant_queryset(user, *, request=None):
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return Tenant.objects.all()
    return Tenant.objects.filter(
        tenanted_users__is_active=True,
        tenanted_users__user=user,
    )


# Spark Schema
@strawberry.type()
class QuerySpark(
    GoogleCalendarQueries,
    TenantThemingQuery,
    TenantLaunchQueries,
    SystemHealthQueries,
    AdminClientDirectoryQueries,
):
    @strawberry.field
    def healthcheck(self) -> str:
        return "ok"

    @strawberry.field
    async def server_info(self) -> ServerInfoType:
        return await _build_server_info()

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    def me(self, info: strawberry.Info) -> CustomUserType:
        return info.context.request.user

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def user(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> CustomUserType:
        requester = info.context.request.user

        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            requester
        )
        is_client = role_slug == Role.CLIENT_SLUG
        is_platform_admin = bool(
            is_staff or is_super or email_grants_ignite_admin(email)
        )
        is_spark_admin = role_slug == Role.SPARK_ADMIN_SLUG or is_platform_admin

        if not (is_spark_admin or is_client):
            raise GraphQLError("You do not have permission to perform this action.")

        if not id and not uuid:
            raise GraphQLError("Provide id or uuid to fetch a user.")

        try:
            if id:
                resolved_id = resolve_id_to_int(id)
                target_user = await User.objects.select_related("role").aget(
                    pk=resolved_id
                )
            else:
                target_user = await User.objects.select_related("role").aget(uuid=uuid)
        except User.DoesNotExist as exc:
            raise GraphQLError("User not found.") from exc
        except (TypeError, ValueError, GraphQLError) as exc:
            raise GraphQLError("Invalid user ID.") from exc

        if is_client and not is_spark_admin:
            shared = await sync_to_async(list)(
                TenantedUser.objects.filter(
                    user=target_user,
                    is_active=True,
                    tenant__tenanted_users__user=requester,
                    tenant__tenanted_users__is_active=True,
                ).values_list("tenant_id", flat=True)
            )
            shown = await _users_shown_to(
                requester, User.objects.filter(pk=target_user.pk), shared
            )
            if not (shared and await shown.aexists()):
                raise GraphQLError("You do not have permission to view this user.")

        return target_user

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> TenantType:
        if not id and not uuid:
            raise GraphQLError("Provide id or uuid to fetch a tenant.")

        queryset = await _scoped_single_tenant_queryset(
            info.context.request.user,
            request=info.context.request,
        )
        try:
            if id:
                try:
                    resolved_id = resolve_id_to_int(id)
                except (TypeError, ValueError, GraphQLError):
                    uuid_lib.UUID(str(id))
                    tenant = await queryset.aget(uuid=str(id))
                else:
                    tenant = await queryset.aget(pk=resolved_id)
            else:
                tenant = await queryset.aget(uuid=uuid)
        except Tenant.DoesNotExist as exc:
            raise GraphQLError("Tenant not found.") from exc
        except (TypeError, ValueError, GraphQLError) as exc:
            raise GraphQLError("Invalid tenant ID.") from exc

        return tenant

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def users(
        self,
        info: strawberry.Info,
        filters: UserFiltersInput | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[CustomUserType]:
        user = info.context.request.user

        # Authoritative role read (re-queries by PK/email, honors is_staff/
        # superuser, and treats any @igniteproductions.co email as an admin).
        # Reading user.role off the JWT request.user directly was unreliable
        # and denied genuine spark-admins — the tracker / client-view blanks.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        is_client = role_slug == Role.CLIENT_SLUG
        see_all = bool(
            is_staff
            or is_super
            or role_slug == Role.SPARK_ADMIN_SLUG
            or email_grants_ignite_admin(email)
        )

        if not (see_all or is_client):
            raise GraphQLError("You do not have permission to perform this action.")

        queryset = User.objects.filter(is_active=True).select_related("role")
        requester_tenant_ids: list[int] = []

        if not see_all:
            requester_tenant_ids = await sync_to_async(list)(
                user.tenanted_users.filter(is_active=True).values_list(
                    "tenant_id", flat=True
                )
            )
            queryset = queryset.filter(
                tenanted_users__is_active=True,
                tenanted_users__tenant_id__in=requester_tenant_ids,
            )
        brands = requester_tenant_ids

        if filters:
            if filters.tenant_id:
                try:
                    tenant_id = resolve_id_to_int(filters.tenant_id)
                except (TypeError, ValueError, GraphQLError) as exc:
                    raise GraphQLError("Invalid tenantId.") from exc
                if not see_all and tenant_id not in requester_tenant_ids:
                    raise GraphQLError(
                        "You do not have permission to view users for this tenant."
                    )
                brands = [tenant_id]
                queryset = queryset.filter(
                    tenanted_users__is_active=True,
                    tenanted_users__tenant_id=tenant_id,
                )
            queryset = await _filter_users_by_text(queryset, filters, info)
            if filters.role:
                queryset = queryset.filter(role__slug=filters.role.value)

        if not see_all:
            queryset = await _users_shown_to(user, queryset, brands)
        queryset = queryset.distinct()

        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=500,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenants(
        self,
        info: strawberry.Info,
        user_uuid: strawberry.ID | None = None,
        filters: TenantFiltersInput | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[TenantType]:
        queryset = await _scoped_tenants_queryset(
            info.context.request.user,
            user_uuid=user_uuid,
            filters=filters,
            request=info.context.request,
            info=info,
        )

        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=500,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc


# Import dashboard queries (moved to top after imports)


class SparkTokenAuth(ObtainJSONWebTokenMixin, RelayMixin):
    """gqlauth's tokenAuth, which also says so when the password was right but
    ambassador sign-in is off (tenants/auth_backends.py refuses it)."""

    __doc__ = ObtainJSONWebTokenMixin.__doc__

    @classmethod
    def resolve_mutation(
        cls, info, input_: ObtainJSONWebTokenInput
    ) -> ObtainJSONWebTokenType:
        res = super().resolve_mutation(info, input_)
        if not res.success and password_sign_in_refused(info.context.request):
            return ObtainJSONWebTokenType(success=False, errors=sign_in_off_errors())
        return res


class SparkVerifyToken(VerifyTokenMixin, RelayMixin):
    """gqlauth's verifyToken. It reads the token from its input, so the JWT
    middleware never sees it."""

    __doc__ = VerifyTokenMixin.__doc__

    @classmethod
    def resolve_mutation(cls, _, input_: VerifyTokenInput) -> VerifyTokenType:
        res = super().resolve_mutation(_, input_)
        if res.success and sign_in_refused(res.user):
            return VerifyTokenType(success=False, errors=sign_in_off_errors())
        return res


class ActiveUserRefreshToken(RefreshTokenMixin, RelayMixin):
    """Wrap gqlauth's refreshToken mutation to refuse deactivated accounts, and
    ambassador logins while their sign-in is off.

    Preserves the exact ``RefreshTokenInput`` -> ``ObtainJSONWebTokenType``
    GraphQL contract while blocking token refresh/rotation after offboarding.
    """

    __doc__ = RefreshTokenMixin.__doc__

    @classmethod
    def resolve_mutation(
        cls, info, input_: RefreshTokenMixin.RefreshTokenInput
    ) -> ObtainJSONWebTokenType:
        try:
            res = GqlRefreshToken.objects.select_related("user__role").get(
                token=input_.refresh_token
            )
        except GqlRefreshToken.DoesNotExist:
            security_log.sign_in("refresh", False, reason="bad_link")
            return ObtainJSONWebTokenType(
                success=False, errors=GqlAuthMessages.INVALID_TOKEN
            )
        user = res.user
        # The usual sign-in token has run out by now, so say who this is.
        security_log.note(**security_log.person(user))
        if not getattr(user, "is_active", False):
            if not res.revoked:
                res.revoke()
            security_log.sign_in("refresh", False, user=user, reason="turned_off")
            return ObtainJSONWebTokenType(
                success=False, errors=GqlAuthMessages.INVALID_TOKEN
            )
        if res.is_expired_():
            reason = "revoked" if res.revoked else "expired"
            security_log.sign_in("refresh", False, user=user, reason=reason)
            return ObtainJSONWebTokenType(
                success=False, errors=GqlAuthMessages.EXPIRED_TOKEN
            )
        if sign_in_refused(user):
            # Not revoked: it works again when the setting is turned back on.
            security_log.sign_in("refresh", False, user=user, reason="ambassador_off")
            return ObtainJSONWebTokenType(success=False, errors=sign_in_off_errors())
        ret = ObtainJSONWebTokenType(
            success=True,
            token=TokenType.from_user(user),  # type: ignore[arg-type]
            refresh_token=res,  # type: ignore[arg-type]
        )
        if input_.revoke_refresh_token:
            res.revoke()
            ret.refresh_token = GqlRefreshToken.from_user(user)  # type: ignore[assignment]
        security_log.sign_in("refresh", True, user=user)
        return ret


@strawberry.type
class MutationSpark(
    SparkCustomRegister,
    SparkTenantMutations,
    SparkUserMutations,
    GoogleCalendarMutations,
    TenantThemeMutations,
    TenantLaunchMutations,
    SystemHealthMutations,
):
    verify_token = SparkVerifyToken.field
    token_auth = SparkTokenAuth.field
    refresh_token = ActiveUserRefreshToken.field
    verify_account = mutations.VerifyAccount.field


# Ambassadors Schema
# @strawberry.django.type(model=get_user_model())
@strawberry_django.type(User)
class QueryAmbassadors(GoogleCalendarQueries, TenantThemingQuery):
    @strawberry.field
    def healthcheck(self) -> str:
        return "ok"

    @strawberry.field
    async def server_info(self) -> ServerInfoType:
        return await _build_server_info()

    @strawberry.field
    def me(self, info: strawberry.Info) -> CustomUserType:
        return info.context.request.user


@strawberry.type
class MutationAmbassadors(
    AmbassadorsCustomRegister,
    AmbassadorUserMutations,
    GoogleCalendarMutations,
):
    verify_token = SparkVerifyToken.field
    token_auth = SparkTokenAuth.field
    refresh_token = ActiveUserRefreshToken.field
    verify_account = mutations.VerifyAccount.field


# Clients Schemas
# @strawberry.django.type(model=get_user_model())
@strawberry_django.type(User)
class QueryClients(
    GoogleCalendarQueries,
    TenantThemingQuery,
    MyPreferencesQueries,
    TenantFormsQueries,
    # Admin read of captured Help-page support tickets (tenantSupportTickets).
    SupportTicketQueries,
    # Tenant launch wizard donor picker (admin-gated inside the resolver).
    TenantLaunchQueries,
    # Ignite-admin System Health page (admin-gated inside the resolver).
    SystemHealthQueries,
    # Cross-brand Client Stakeholders & Access directory (admin-gated).
    AdminClientDirectoryQueries,
):
    @strawberry.field
    def healthcheck(self) -> str:
        return "ok"

    @strawberry.field
    async def server_info(self) -> ServerInfoType:
        return await _build_server_info()

    @strawberry.field
    async def tenant_public(
        self,
        info: strawberry.Info,
        request_url_name: str,
    ) -> TenantType | None:
        """The brand behind a public booking form. No sign-in, so it answers
        only what that form shows; every other field comes back empty."""

        return await sync_to_async(_public_brand)(request_url_name)

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    def me(self, info: strawberry.Info) -> CustomUserType:
        return info.context.request.user

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def user(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> CustomUserType:
        requester = info.context.request.user

        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            requester
        )
        is_client = role_slug == Role.CLIENT_SLUG
        is_platform_admin = bool(
            is_staff or is_super or email_grants_ignite_admin(email)
        )
        is_spark_admin = role_slug == Role.SPARK_ADMIN_SLUG or is_platform_admin

        if not (is_spark_admin or is_client):
            raise GraphQLError("You do not have permission to perform this action.")

        if not id and not uuid:
            raise GraphQLError("Provide id or uuid to fetch a user.")

        try:
            if id:
                target_user = await User.objects.select_related("role").aget(pk=id)
            else:
                target_user = await User.objects.select_related("role").aget(uuid=uuid)
        except User.DoesNotExist as exc:
            raise GraphQLError("User not found.") from exc

        if is_client and not is_spark_admin:
            shared = await sync_to_async(list)(
                TenantedUser.objects.filter(
                    user=target_user,
                    is_active=True,
                    tenant__tenanted_users__user=requester,
                    tenant__tenanted_users__is_active=True,
                ).values_list("tenant_id", flat=True)
            )
            shown = await _users_shown_to(
                requester, User.objects.filter(pk=target_user.pk), shared
            )
            if not (shared and await shown.aexists()):
                raise GraphQLError("You do not have permission to view this user.")

        return target_user

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenant(
        self,
        info: strawberry.Info,
        id: strawberry.ID | None = None,
        uuid: strawberry.ID | None = None,
    ) -> TenantType:
        if not id and not uuid:
            raise GraphQLError("Provide id or uuid to fetch a tenant.")

        queryset = await _scoped_single_tenant_queryset(
            info.context.request.user,
            request=info.context.request,
        )

        try:
            if id:
                try:
                    resolved_id = resolve_id_to_int(id)
                except (TypeError, ValueError, GraphQLError):
                    uuid_lib.UUID(str(id))
                    queryset = queryset.filter(uuid=str(id))
                else:
                    queryset = queryset.filter(pk=resolved_id)
            else:
                queryset = queryset.filter(uuid=uuid)
            tenant = await queryset.aget()
        except Tenant.DoesNotExist as exc:
            raise GraphQLError("Tenant not found.") from exc
        except (TypeError, ValueError, GraphQLError) as exc:
            raise GraphQLError("Invalid tenant ID.") from exc

        return tenant

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def users(
        self,
        info: strawberry.Info,
        filters: UserFiltersInput | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[CustomUserType]:
        user = info.context.request.user

        # Authoritative role read (re-queries by PK/email, honors is_staff/
        # superuser, and treats any @igniteproductions.co email as an admin).
        # Reading user.role off the JWT request.user directly was unreliable
        # and denied genuine spark-admins — the tracker / client-view blanks.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        is_client = role_slug == Role.CLIENT_SLUG
        see_all = bool(
            is_staff
            or is_super
            or role_slug == Role.SPARK_ADMIN_SLUG
            or email_grants_ignite_admin(email)
        )

        if not (see_all or is_client):
            raise GraphQLError("You do not have permission to perform this action.")

        queryset = User.objects.filter(is_active=True).select_related("role")
        requester_tenant_ids: list[int] = []

        if not see_all:
            requester_tenant_ids = await sync_to_async(list)(
                user.tenanted_users.filter(is_active=True).values_list(
                    "tenant_id", flat=True
                )
            )
            queryset = queryset.filter(
                tenanted_users__is_active=True,
                tenanted_users__tenant_id__in=requester_tenant_ids,
            )
        brands = requester_tenant_ids

        if filters:
            if filters.tenant_id:
                try:
                    tenant_id = resolve_id_to_int(filters.tenant_id)
                except (TypeError, ValueError, GraphQLError) as exc:
                    raise GraphQLError("Invalid tenantId.") from exc
                if not see_all and tenant_id not in requester_tenant_ids:
                    raise GraphQLError(
                        "You do not have permission to view users for this tenant."
                    )
                brands = [tenant_id]
                queryset = queryset.filter(
                    tenanted_users__is_active=True,
                    tenanted_users__tenant_id=tenant_id,
                )
            queryset = await _filter_users_by_text(queryset, filters, info)
            if filters.role:
                queryset = queryset.filter(role__slug=filters.role.value)

        if not see_all:
            queryset = await _users_shown_to(user, queryset, brands)
        queryset = queryset.distinct()

        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=500,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenants(
        self,
        info: strawberry.Info,
        user_uuid: strawberry.ID | None = None,
        filters: TenantFiltersInput | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[TenantType]:
        queryset = await _scoped_tenants_queryset(
            info.context.request.user,
            user_uuid=user_uuid,
            filters=filters,
            request=info.context.request,
            info=info,
        )
        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=500,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc


@strawberry.type
class MutationClients(
    ClientsCustomRegister,
    SparkUserMutations,
    GoogleCalendarMutations,
    TenantThemeMutations,
    # Tenant management for the admin frontend, which talks to the CLIENTS
    # GraphQL endpoint: createTenant (new-client onboarding) + updateTenant +
    # setLinkedSheet. SparkTenantMutations subclasses LinkedSheetMutations, so
    # this is a strict superset (setLinkedSheet still here). create_tenant and
    # update_tenant self-gate to spark-admin internally, so exposing them on
    # the clients schema is safe — a non-admin caller gets a permission-denied
    # response, never a tenant. Fixes "Cannot query field 'createTenant'" when
    # onboarding a new client from the admin app.
    SparkTenantMutations,
    # Per-user Settings prefs (setMyPreferences). The web Settings page
    # talks to the clients GraphQL endpoint, so the upsert lives here.
    MyPreferencesMutations,
    # Form Builder definition persistence (saveForm/updateForm/deleteForm).
    # The web Form Builder talks to the clients GraphQL endpoint, so the
    # tenant-scoped form mutations live here too.
    TenantFormsMutations,
    # Help-page support ticket capture + Ignite-team notify
    # (createSupportTicket). Web Help page talks to the clients endpoint.
    SupportTicketMutations,
    # Tenant launch wizard (previewTenantLaunch / launchTenant). Admin-gated
    # inside the resolvers; the admin frontend talks to this endpoint.
    TenantLaunchMutations,
    # System Health ops mutations (unsuppressEmail). Strictly Ignite-admin only.
    SystemHealthMutations,
):
    verify_token = SparkVerifyToken.field
    token_auth = SparkTokenAuth.field
    refresh_token = ActiveUserRefreshToken.field
    verify_account = mutations.VerifyAccount.field


# Mobile Schemas
# @strawberry.django.type(model=get_user_model())
@strawberry_django.type(User)
class QueryMobile(TenantThemingQuery):
    @strawberry.field
    def healthcheck(self) -> str:
        return "ok"

    @strawberry.field
    async def server_info(self) -> ServerInfoType:
        return await _build_server_info()

    @strawberry.field
    def me(self, info: strawberry.Info) -> CustomUserType:
        return info.context.request.user

    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def tenants(
        self,
        info: strawberry.Info,
        user_uuid: strawberry.ID | None = None,
        filters: TenantFiltersInput | None = None,
        first: int | None = None,
        after: str | None = None,
        last: int | None = None,
        before: str | None = None,
    ) -> CountableConnection[TenantType]:
        queryset = await _scoped_tenants_queryset(
            info.context.request.user,
            user_uuid=user_uuid,
            filters=filters,
            request=info.context.request,
            info=info,
        )
        try:
            return await connection_from_queryset_async(
                queryset,
                first=first,
                after=after,
                last=last,
                before=before,
                default_limit=10,
                max_limit=500,
            )
        except ValueError as exc:
            raise GraphQLError(str(exc)) from exc


class AppointmentSlot:
    pass


class Reservation:
    pass


class Customer:
    pass


@strawberry.type
class MutationMobile(
    AmbassadorsCustomRegister,
    AmbassadorUserMutations,
    SparkUserMutations,
):
    verify_token = SparkVerifyToken.field
    token_auth = SparkTokenAuth.field
    refresh_token = ActiveUserRefreshToken.field
    verify_account = mutations.VerifyAccount.field
