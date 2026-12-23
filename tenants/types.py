import django.contrib.sites.requests
import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from strawberry.relay import Node
from strawberry.scalars import JSON
from strawberry_django import DjangoImageType

from utils.graphql.ba_privacy import (
    BA_USER_COLUMNS,
    ba_user_first_name,
    ba_user_hidden,
    ba_user_hidden_text,
    ba_user_last_name,
)
from utils.stored_links import (
    BRAND_HELP_FOLDERS,
    CATALOG_PICTURE_FOLDERS,
    USER_PICTURE_FOLDERS,
    healed_rows,
    saved_file_url,
)

from .models import ARCHIVED_NAME_PREFIX, Role, SupportTicket, Tenant, TenantTheme, User


def _checkin_bucket_labels(raw) -> list[str]:
    """Unique bucket names from a list or a program-keyed map."""
    names: list[str] = []

    def add_list(items) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if isinstance(item, str):
                label = item.strip()
            elif isinstance(item, dict):
                label = str(item.get("name") or "").strip()
            else:
                continue
            if label and label not in names:
                names.append(label)

    if isinstance(raw, list):
        add_list(raw)
    elif isinstance(raw, dict):
        for items in raw.values():
            add_list(items)
    return names


def _checkin_event_type_names(tenant) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    default = getattr(tenant, "checkin_event_type", None)
    default_name = (getattr(default, "name", None) or "").strip() if default else ""
    if default_name:
        names.append(default_name)
        seen.add(default_name.lower())
    rows = list(tenant.checkin_event_types.all())
    rows.sort(key=lambda row: (row.name or "").lower())
    for row in rows:
        label = (row.name or "").strip()
        key = label.lower()
        if not label or key in seen:
            continue
        seen.add(key)
        names.append(label)
    return names


def _tenant_image_url(tenant) -> str | None:
    field_file = getattr(tenant, "image", None)
    if not field_file:
        return None
    blob = getattr(field_file, "name", None) or str(field_file)
    return saved_file_url(blob, CATALOG_PICTURE_FOLDERS)


def _tenant_primary_color(tenant) -> str | None:
    for theme in tenant.themes.all():
        value = (theme.css_variables or {}).get("--color-primary")
        if value:
            return str(value)
    return None


@strawberry.type
class BrandGroupBrandType:
    pk: int
    name: str
    slug: str
    request_url_name: str | None
    image: str | None
    primary_color: str | None
    is_self: bool


@strawberry.type
class BrandGroupType:
    pk: int
    name: str
    slug: str
    brands: list[BrandGroupBrandType]


def _brand_group_for(tenant) -> BrandGroupType | None:
    group = tenant.brand_group
    if group is None:
        return None
    members = list(
        group.tenants.exclude(name__istartswith=ARCHIVED_NAME_PREFIX)
        .prefetch_related("themes")
        .order_by("name")
    )
    return BrandGroupType(
        pk=group.id,
        name=group.name,
        slug=group.slug,
        brands=[
            BrandGroupBrandType(
                pk=member.id,
                name=member.name,
                slug=member.slug,
                request_url_name=member.request_url_name,
                image=_tenant_image_url(member),
                primary_color=_tenant_primary_color(member),
                is_self=member.id == tenant.id,
            )
            for member in members
        ],
    )


@strawberry_django.type(Role)
class RoleType(Node):
    uuid: strawberry.auto
    name: strawberry.auto


@strawberry.type
class StandingCheckinResourceGql:
    """One BA resource button on the standing check-in page."""

    label: str
    kind: str
    url: str
    note: str | None = None
    hide_on_recap_only: bool = False


@strawberry.type
class StandingCheckinProgramGql:
    """One program offered on the standing check-in link."""

    id: strawberry.ID
    name: str
    is_default: bool


@strawberry_django.type(Tenant)
class TenantType(Node):
    uuid: strawberry.auto
    name: strawberry.auto
    slug: strawberry.auto
    request_url_name: strawberry.auto
    linked_sheet_url: strawberry.auto
    linked_sheet_last_sync_at: strawberry.auto
    linked_sheet_last_sync_error: strawberry.auto
    linked_sheet_last_request_id: strawberry.auto
    # Read side of the scheduled monthly-report opt-in (toggled via
    # setScheduledReportEnabled). Lets the admin UI show the current
    # ON/OFF state. Default False (opt-in only).
    scheduled_report_enabled: strawberry.auto
    # Read side of the WEEKLY client-digest opt-in (toggled via
    # setClientWeeklyDigestEnabled) — its own flag so the weekly digest and
    # the monthly report roll out independently. Default False (opt-in only).
    client_weekly_digest_enabled: strawberry.auto
    # The tenant's STANDING check-in code, e.g. "TW-KZ4ATS". One durable
    # link (/checkin/<code>) the whole field team can use all season, as
    # opposed to Event.walkup_code which is minted per event. Null until
    # a code is issued. Read-only here — codes are minted by the tenant
    # setup command, never by the UI. Safe to expose: the `tenants` query
    # is already membership-scoped, and the code is meant to be shared
    # with BAs anyway.
    checkin_code: strawberry.auto
    # Client-team recap link (no clock, counts in totals) + its admin name
    # for the Walk-ups Standing codes list. Same read-only/minted-by-command
    # rules as checkin_code.
    checkin_team_code: strawberry.auto
    checkin_team_title: strawberry.auto
    # Brand-submitted requests land approved (spark-form confirmation copy).
    auto_approve_requests: strawberry.auto

    @strawberry.field(name="checkinPhotoBuckets")
    def checkin_photo_bucket_names(self) -> list[str]:
        """Photo dropzone labels on this brand's standing check-in.

        A list of bucket objects, or a map of program name → buckets.
        Names only — helpers and minimums stay on the check-in page.
        """
        return _checkin_bucket_labels(getattr(self, "checkin_photo_buckets", None))

    @strawberry.field(name="checkinLocationMode")
    def checkin_location_mode_value(self) -> str:
        """How the standing link asks where the BA is working: address | market."""
        return getattr(self, "checkin_location_mode", None) or "address"

    @strawberry.field(name="checkinPhotoBucketsConfig")
    def checkin_photo_buckets_config(self) -> JSON | None:
        """Full photo-bucket config (list or program map) for Check-In Studio."""
        return getattr(self, "checkin_photo_buckets", None)

    @strawberry.field(name="checkinResources")
    def checkin_resources_list(self) -> list[StandingCheckinResourceGql]:
        """BA resource buttons (PDFs / links / images) on the standing link."""
        from tenants.models import normalize_checkin_resources

        rows = healed_rows(
            normalize_checkin_resources(getattr(self, "checkin_resources", None)),
            BRAND_HELP_FOLDERS,
        )
        return [
            StandingCheckinResourceGql(
                label=row["label"],
                kind=row["kind"],
                url=row["url"],
                note=row.get("note"),
                hide_on_recap_only=bool(row.get("hideOnRecapOnly")),
            )
            for row in rows
        ]

    @strawberry.field(name="checkinPrograms")
    async def checkin_programs(self) -> list[StandingCheckinProgramGql]:
        """Programs on the standing link (default first) with ids for Studio."""

        def _rows():
            default_id = getattr(self, "checkin_event_type_id", None)
            rows = list(self.checkin_event_types.all())
            rows.sort(
                key=lambda row: (
                    0 if row.id == default_id else 1,
                    (row.name or "").lower(),
                )
            )
            if not rows and getattr(self, "checkin_event_type", None) is not None:
                rows = [self.checkin_event_type]
            out: list[StandingCheckinProgramGql] = []
            seen: set[int] = set()
            for row in rows:
                if row.id in seen:
                    continue
                seen.add(row.id)
                out.append(
                    StandingCheckinProgramGql(
                        id=strawberry.ID(str(row.id)),
                        name=row.name or "",
                        is_default=row.id == default_id,
                    )
                )
            return out

        return await sync_to_async(_rows)()

    @strawberry.field(
        description="Brand group this tenant belongs to (multi-brand activations)."
    )
    async def brand_group(self) -> BrandGroupType | None:
        return await sync_to_async(_brand_group_for)(self)

    @strawberry.field(name="checkinEventTypeNames")
    async def checkin_program_names(self) -> list[str]:
        """Programs a BA can pick on the standing link, default first."""
        return await sync_to_async(_checkin_event_type_names)(self)

    @strawberry.field
    def recap_recipient_emails(self) -> str:
        """Raw stored list of extra recap-approval recipient emails for
        this brand (comma/newline/semicolon-separated as the admin entered
        it). "" when none are configured. Parsed at send time alongside the
        RMM, client-role users, and requestor."""
        return self.recap_recipient_emails or ""

    @strawberry.field
    def recap_skip_emails(self) -> str:
        """Raw stored list of addresses that never receive this brand's
        approved-recap email (comma/newline/semicolon-separated). "" when
        nobody is skipped."""
        return self.recap_skip_emails or ""

    @strawberry.field
    async def default_external_rmm(self) -> "SparkUserType | None":
        """The user all external (public-form) requests route to, if set
        on the Team page. None = fall back to territory/Ignite routing."""
        return await sync_to_async(lambda obj: obj.default_external_rmm)(self)

    @strawberry.field(name="image")
    def image_url(self) -> str | None:
        """Return the public URL for the tenant image if one exists.

        Aliased to GraphQL field `image` via name= so we can keep the
        Python method off the shadow path. Avoids an extra ORM round
        trip per row.
        """
        # __dict__-first; safe getattr fallback for queries where the
        # optimizer defers the column.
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
        return saved_file_url(blob, CATALOG_PICTURE_FOLDERS)


class UserPicture:
    """A stored profile picture whose ``url`` is a protected link.

    Only a file in the folders that pictures are uploaded to gets one. Any other
    value has an empty ``url``.
    """

    def __init__(self, stored) -> None:
        self._stored = stored

    def __getattr__(self, name):
        return getattr(self._stored, name)

    @property
    def url(self) -> str:
        return saved_file_url(self._stored.name, USER_PICTURE_FOLDERS) or ""


@strawberry_django.type(User)
class SparkUserType(Node):
    """A person on a record. When that person is an ambassador, only staff and
    the ambassador get the full name and contact details."""

    uuid: strawberry.auto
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

    @strawberry_django.field(
        name="image", only=["image", *BA_USER_COLUMNS], extensions=[ba_user_hidden]
    )
    def picture(self) -> DjangoImageType | None:
        """The profile picture, with a protected link in ``url``."""
        saved = getattr(self, "image", None)
        return UserPicture(saved) if saved else None


@strawberry_django.type(TenantTheme)
class TenantThemeType(Node):
    name: strawberry.auto
    color_scheme: strawberry.auto
    css_variables: strawberry.auto
    tenant: strawberry.auto


@strawberry_django.type(SupportTicket)
class SupportTicketType(Node):
    """A captured Help-page support request. Returned by createSupportTicket
    (so the FE can confirm the row was saved) and the admin
    tenantSupportTickets query."""

    uuid: strawberry.auto
    subject: strawberry.auto
    body: strawberry.auto
    category: strawberry.auto
    status: strawberry.auto
    created_at: strawberry.auto
    created_by: "SparkUserType | None"
    tenant: "TenantType | None"
