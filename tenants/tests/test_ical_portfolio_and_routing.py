"""Tests for the 3 client backend features:
1. Live .ics / webcal:// calendar feeds & single-event .ics downloads (`tenants/calendar/ical.py`, `urls.py`, `ical_schema.py`).
2. Multi-Brand & Distributor Executive Portfolio Portal (`tenants/brand_groups.py` -> `brandGroupPortfolio`).
3. Territory-scoped digest/recap preferences & Client Slack/Teams channel routing (`utils/notification_prefs.py`, `tenants/notification_pref_schema.py`).

Includes:
- Fast SQL-compilation checks (`as_sql()`) for every new ORM query (runs locally on SQLite in <1s).
- Fast unit + GraphQL resolver + HTTP view tests runnable locally with `DATABASE_URL=sqlite:///:memory:`.
- Full `@pytest.mark.django_db(transaction=True)` integration tests for the PostgreSQL CI suite.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import uuid as uuid_lib

from django.conf import settings as django_settings
from django.db.models import Count, Q
from django.test import RequestFactory, override_settings
from django.urls import URLResolver
from django.urls.resolvers import RoutePattern
import pytest
import strawberry
from strawberry.tools import merge_types

from ambassadors.models import Ambassador, AmbassadorEvent
from billing.models import Invoice
from events.cancelled import active_event_q
from events.distributor_scope import event_distributor_q
from events.models import (
    Distributor,
    Event,
    EventStatus,
    Request,
    RequestStatus,
    RequestType,
    State,
    UserDistributor,
)
from pilot.models import WebhookDelivery, WebhookEndpoint, WorkspaceMembership
from pilot.permissions import ResolvedWorkspaceAccess
from pilot.webhook_cards import format_wire_payload
from tenants.brand_groups import (
    BrandGroupMutations,
    BrandGroupQueries,
    _build_qbr_highlights,
    _dollars_to_cents,
    _event_lat_lng,
    _portfolio_custom_recaps_qs,
    _portfolio_invoices_qs,
    _portfolio_legacy_recaps_qs,
    _portfolio_open_requests_qs,
    _portfolio_photos_qs,
    _portfolio_upcoming_events_qs,
    _thumb_url_for,
    build_brand_group_portfolio,
)
from tenants.calendar import urls as calendar_urls
from tenants.calendar.ical import (
    build_ba_feed_queryset,
    build_calendar_feed_urls,
    build_event_ics_url,
    build_ics_calendar,
    calendar_feed_view,
    event_ics_view,
    make_calendar_feed_token,
    make_event_ics_token,
    verify_calendar_feed_token,
    verify_event_ics_token,
)
from tenants.calendar.ical_schema import CalendarFeedMutations, CalendarFeedQueries
from tenants.models import (
    BrandGroup,
    BrandGroupAccess,
    Role,
    Tenant,
    TenantedUser,
    User,
    UserPreference,
)
from tenants.notification_pref_schema import (
    DEFAULT_CLIENT_CHANNEL_EVENTS,
    NotificationPreferenceMutations,
    NotificationPreferenceQueries,
    _channel_provider,
    _mask_webhook_url,
    _validate_client_channel_events,
)
from tenants.tests.base import ensure_role
from utils.mailer import Envelope
from utils.notification_prefs import (
    _scope_matches,
    drop_muted_recipients,
    normalize_digest_territory_scope,
    recipient_matches_territory_scope,
)

_IS_SQLITE = "sqlite3" in str(
    (django_settings.DATABASES.get("default") or {}).get("ENGINE", "")
)
_REQUIRES_POSTGRES = pytest.mark.skipif(
    _IS_SQLITE,
    reason="Full migration DB tests require PostgreSQL (ArrayField default=list).",
)


@pytest.fixture(autouse=True)
def enable_db_access_for_all_tests(request):
    """Avoid forcing full migrations on SQLite for fast unit & SQL-compilation tests."""
    if not _IS_SQLITE and request.node.get_closest_marker("django_db"):
        request.getfixturevalue("db")


@pytest.fixture(scope="session", autouse=True)
def _apply_migrations_for_reused_db(request):
    if _IS_SQLITE:
        return
    request.getfixturevalue("django_db_setup")
    blocker = request.getfixturevalue("django_db_blocker")
    from django.core.management import call_command

    with blocker.unblock():
        call_command("migrate", interactive=False, verbosity=0)


def _graphql_context(user, path="/api/v615204/graphql/clients"):
    rf = RequestFactory()
    req = rf.post(path)
    req.user = user
    return SimpleNamespace(request=req)


def _test_schema():
    Query = merge_types(
        "TestClientFeaturesQuery",
        (CalendarFeedQueries, BrandGroupQueries, NotificationPreferenceQueries),
    )
    Mutation = merge_types(
        "TestClientFeaturesMutation",
        (CalendarFeedMutations, BrandGroupMutations, NotificationPreferenceMutations),
    )
    return strawberry.Schema(query=Query, mutation=Mutation)


# ---------------------------------------------------------------------------
# 1. Fast SQL compilation checks for ALL new ORM queries
# ---------------------------------------------------------------------------


def test_all_new_orm_queries_compile():
    today = date(2026, 12, 9)
    member_ids = [1, 2, 3]
    window = (
        datetime(2026, 11, 1, tzinfo=dt_tz.utc),
        datetime(2026, 12, 10, tzinfo=dt_tz.utc),
    )

    querysets = [
        # Feature 1: iCal tenant feed (base + distributor scoped) & BA feed
        Event.objects.filter(active_event_q(""), tenant_id=1).filter(
            event_distributor_q([10, 20])
        ),
        build_ba_feed_queryset(ambassador_id=42, today=today),
        Event.objects.select_related(
            "tenant",
            "retailer",
            "event_type",
            "status",
            "location",
            "location__state",
            "state",
            "request",
            "request__status",
            "request__retailer",
        ).filter(
            Q(request__isnull=True) | Q(request__deleted_at__isnull=True),
            pk=99,
        ),
        UserPreference.objects.filter(user_id=1).values_list("prefs", flat=True),
        # Feature 2: Brand group portfolio queries
        _portfolio_open_requests_qs(member_ids)
        .values("tenant_id")
        .annotate(cnt=Count("id")),
        _portfolio_upcoming_events_qs(member_ids, today)
        .values("tenant_id")
        .annotate(cnt=Count("id")),
        _portfolio_upcoming_events_qs(member_ids, today).select_related(
            "tenant",
            "status",
            "location",
            "location__state",
            "state",
            "map_point",
            "request",
            "request__map_point",
        ),
        _portfolio_invoices_qs(member_ids).values(
            "tenant_id", "status", "total", "issue_date", "due_date", "created_at"
        ),
        _portfolio_custom_recaps_qs(member_ids, window, False).select_related(
            "tenant",
            "retailer",
            "location",
            "location__state",
            "state",
            "event",
            "event__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "event__map_point",
            "event__request",
            "event__request__retailer",
            "event__request__map_point",
        ),
        _portfolio_custom_recaps_qs(member_ids, window, True),
        _portfolio_legacy_recaps_qs(member_ids, window).select_related(
            "retailer",
            "location",
            "location__state",
            "state",
            "event",
            "event__tenant",
            "event__retailer",
            "event__location",
            "event__location__state",
            "event__state",
            "event__map_point",
            "event__request",
            "event__request__retailer",
            "event__request__map_point",
        ),
        _portfolio_photos_qs(member_ids, window, False).select_related(
            "file_recap_category",
            "custom_recap",
            "custom_recap__tenant",
            "custom_recap__retailer",
            "custom_recap__event",
            "custom_recap__event__retailer",
            "custom_recap__event__request",
            "custom_recap__event__request__retailer",
            "library_tag",
            "photo_score",
        ),
        _portfolio_photos_qs(member_ids, window, True),
        # Feature 3: Territory digest scope & Client channel webhooks
        UserPreference.objects.filter(
            Q(user__email__iexact="a@brand.com") | Q(user__email__iexact="b@brand.com")
        ).values_list("user__email", "prefs"),
        WebhookEndpoint.objects.select_related("tenant").filter(
            tenant_id=1, uuid=str(uuid_lib.uuid4())
        ),
    ]

    for qs in querysets:
        sql, params = qs.query.get_compiler("default").as_sql()
        assert isinstance(sql, str) and "SELECT" in sql.upper()
        assert isinstance(params, tuple)


# ---------------------------------------------------------------------------
# 2. Feature 1: Live .ics / webcal:// feeds & single-event .ics downloads
# ---------------------------------------------------------------------------


def test_ical_tokens_sign_verify_and_isolate_salts():
    feed_tok = make_calendar_feed_token(user_id=7, scope="tenant", tenant_id=12, version=3)
    parsed = verify_calendar_feed_token(feed_tok)
    assert parsed == {"user_id": 7, "scope": "tenant", "tenant_id": 12, "version": 3}

    ba_tok = make_calendar_feed_token(user_id=9, scope="ba", version=1)
    assert verify_calendar_feed_token(ba_tok) == {
        "user_id": 9,
        "scope": "ba",
        "tenant_id": None,
        "version": 1,
    }

    ev_tok = make_event_ics_token(555)
    assert verify_event_ics_token(ev_tok) == 555

    # Cross-salt replay must fail
    assert verify_event_ics_token(feed_tok) is None
    assert verify_calendar_feed_token(ev_tok) is None
    assert verify_calendar_feed_token(feed_tok + "x") is None
    assert verify_event_ics_token("bad-token") is None

    with pytest.raises(ValueError):
        make_calendar_feed_token(user_id=7, scope="tenant", tenant_id=None)
    with pytest.raises(ValueError):
        make_calendar_feed_token(user_id=7, scope="admin")


def test_ical_url_routing_matches_signed_tokens():
    resolver = URLResolver(RoutePattern("api/public/"), calendar_urls.urlpatterns)
    feed_tok = make_calendar_feed_token(user_id=5, scope="tenant", tenant_id=3, version=1)
    ev_tok = make_event_ics_token(99)

    feed_match = resolver.resolve(f"api/public/calendar/feed/{feed_tok}.ics")
    assert feed_match.url_name == "public-calendar-feed-ics"
    assert feed_match.func is calendar_feed_view
    assert feed_match.kwargs["token"] == feed_tok

    ev_match = resolver.resolve(f"api/public/calendar/event/{ev_tok}.ics")
    assert ev_match.url_name == "public-calendar-event-ics"
    assert ev_match.func is event_ics_view
    assert ev_match.kwargs["token"] == ev_tok


def test_build_calendar_feed_urls_and_event_url():
    tok = make_calendar_feed_token(user_id=4, scope="tenant", tenant_id=8, version=2)
    with override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co"):
        ics_url, webcal_url, gcal_url = build_calendar_feed_urls(tok)
        assert ics_url == f"https://api.igniteproductions.co/api/public/calendar/feed/{tok}.ics"
        assert webcal_url == f"webcal://api.igniteproductions.co/api/public/calendar/feed/{tok}.ics"
        assert gcal_url.startswith("https://calendar.google.com/calendar/r?cid=webcal%3A%2F%2F")

        ev_url = build_event_ics_url(42)
        assert ev_url.startswith("https://api.igniteproductions.co/api/public/calendar/event/")
        assert ev_url.endswith(".ics")

    # Request host fallback when settings URLs are blank
    rf = RequestFactory()
    req = rf.get("/", HTTP_HOST="staging.igniteproductions.co", secure=True)
    with override_settings(
        PUBLIC_API_BASE_URL="",
        ALLOWED_HOSTS=["staging.igniteproductions.co", "localhost"],
    ):
        ics_url, webcal_url, _ = build_calendar_feed_urls(tok, request=req)
        assert ics_url.startswith("https://staging.igniteproductions.co/api/public/calendar/feed/")
        assert webcal_url.startswith("webcal://staging.igniteproductions.co/api/public/calendar/feed/")


def test_build_ics_calendar_rfc5545_escaping_crlf_and_status():
    ev_uuid = uuid_lib.uuid4()
    cancelled_uuid = uuid_lib.uuid4()
    active_ev = SimpleNamespace(
        id=101,
        uuid=ev_uuid,
        name="Total Wine, Austin; Tasting\\Demo",
        address="1001 N Lamar Blvd, Austin, TX 78703",
        start_time=datetime(2026, 12, 15, 18, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 15, 21, 0, tzinfo=dt_tz.utc),
        new_end_time=None,
        date=None,
        request_id=None,
        request=None,
        tenant=SimpleNamespace(name="FAMUS Energy"),
        retailer=SimpleNamespace(name="Total Wine & More"),
        event_type=SimpleNamespace(name="Retail Sampling"),
        status=SimpleNamespace(slug="approved"),
        location=None,
        state=None,
    )
    cancelled_ev = SimpleNamespace(
        id=102,
        uuid=cancelled_uuid,
        name="Cancelled Shift",
        address="500 Oak St, Dallas, TX 75201",
        start_time=datetime(2026, 12, 16, 17, 0, tzinfo=dt_tz.utc),
        end_time=None,
        new_end_time=None,
        date=None,
        request_id=None,
        request=None,
        tenant=SimpleNamespace(name="FAMUS Energy"),
        retailer=None,
        event_type=None,
        status=SimpleNamespace(slug="cancelled"),
        location=None,
        state=None,
    )

    ics = build_ics_calendar(
        "FAMUS Energy — Schedule",
        [active_ev, cancelled_ev],
        dtstamp=datetime(2026, 12, 9, 12, 0, tzinfo=dt_tz.utc),
    )

    # Strict CRLF line endings
    assert "\r\n" in ics
    assert "\n" not in ics.replace("\r\n", "")
    # Unfold folded lines to assert logical RFC 5545 properties
    unfolded = ics.replace("\r\n ", "")
    assert "BEGIN:VCALENDAR\r\n" in unfolded
    assert "END:VCALENDAR\r\n" in unfolded
    assert f"UID:spark-event-{ev_uuid}@igniteproductions.co" in unfolded
    assert "DTSTART:20261215T180000Z" in unfolded
    assert "DTEND:20261215T210000Z" in unfolded
    assert r"SUMMARY:FAMUS Energy — Total Wine\, Austin\; Tasting\\Demo" in unfolded
    assert r"LOCATION:1001 N Lamar Blvd\, Austin\, TX 78703" in unfolded
    assert "DESCRIPTION:Brand: FAMUS Energy\\nStore: Total Wine & More\\nProgram: Retail Sampling" in unfolded
    assert "STATUS:CONFIRMED" in unfolded

    # Cancelled event defaults to +3h duration when end_time is None and emits CANCELLED
    assert f"UID:spark-event-{cancelled_uuid}@igniteproductions.co" in unfolded
    assert "DTSTART:20261216T170000Z" in unfolded
    assert "DTEND:20261216T200000Z" in unfolded
    assert "STATUS:CANCELLED" in unfolded


def test_calendar_feed_view_enforces_revocation_and_headers():
    rf = RequestFactory()
    tok = make_calendar_feed_token(user_id=7, scope="tenant", tenant_id=12, version=1)

    # Bad token -> 404
    bad_resp = calendar_feed_view(rf.get("/api/public/calendar/feed/bad.ics"), "bad")
    assert bad_resp.status_code == 404

    fake_user = SimpleNamespace(pk=7, id=7, is_active=True, is_authenticated=True)
    fake_tenant = SimpleNamespace(pk=12, id=12, name="FAMUS Energy")
    fake_ev = SimpleNamespace(
        id=1,
        uuid=uuid_lib.uuid4(),
        name="H-E-B Demo",
        address="123 Main St, Austin, TX 78701",
        start_time=datetime(2026, 12, 20, 17, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 20, 20, 0, tzinfo=dt_tz.utc),
        new_end_time=None,
        date=None,
        request_id=None,
        request=None,
        tenant=fake_tenant,
        retailer=None,
        event_type=None,
        status=SimpleNamespace(slug="approved"),
        location=None,
        state=None,
    )

    # Revoked version (DB version=2 vs token version=1) -> 404
    with (
        patch("tenants.calendar.ical.User.objects.select_related") as user_qs,
        patch("tenants.calendar.ical.get_user_ical_token_version", return_value=2),
    ):
        user_qs.return_value.filter.return_value.first.return_value = fake_user
        revoked = calendar_feed_view(rf.get(f"/api/public/calendar/feed/{tok}.ics"), tok)
        assert revoked.status_code == 404

    # Active version + authorized tenant -> 200 with calendar headers
    with (
        patch("tenants.calendar.ical.User.objects.select_related") as user_qs,
        patch("tenants.calendar.ical.get_user_ical_token_version", return_value=1),
        patch("tenants.calendar.ical.Tenant.active") as active_tenants,
        patch("tenants.calendar.ical.user_authorized_for_tenant_feed", return_value=True),
        patch("tenants.calendar.ical.build_tenant_feed_queryset", return_value=[fake_ev]),
    ):
        user_qs.return_value.filter.return_value.first.return_value = fake_user
        active_tenants.return_value.filter.return_value.first.return_value = fake_tenant
        ok_resp = calendar_feed_view(rf.get(f"/api/public/calendar/feed/{tok}.ics"), tok)
        assert ok_resp.status_code == 200
        assert ok_resp["Content-Type"] == "text/calendar; charset=utf-8"
        assert ok_resp["Content-Disposition"] == 'inline; filename="spark-schedule.ics"'
        assert ok_resp["Cache-Control"] == "private, max-age=300"
        body = ok_resp.content.decode("utf-8")
        assert "BEGIN:VCALENDAR" in body
        assert "H-E-B Demo" in body


def test_event_ics_view_returns_attachment_and_404_on_invalid():
    rf = RequestFactory()
    assert event_ics_view(rf.get("/"), "bad").status_code == 404

    ev_tok = make_event_ics_token(77)
    fake_ev = SimpleNamespace(
        id=77,
        uuid=uuid_lib.uuid4(),
        name="Kroger Sampling",
        address="42 Peachtree St, Atlanta, GA 30303",
        start_time=datetime(2026, 12, 22, 16, 0, tzinfo=dt_tz.utc),
        end_time=datetime(2026, 12, 22, 19, 0, tzinfo=dt_tz.utc),
        new_end_time=None,
        date=None,
        request_id=None,
        request=None,
        tenant=SimpleNamespace(name="Wook Water"),
        retailer=SimpleNamespace(name="Kroger"),
        event_type=None,
        status=SimpleNamespace(slug="approved"),
        location=None,
        state=None,
    )
    with patch("tenants.calendar.ical.Event.objects.select_related") as ev_qs:
        ev_qs.return_value.filter.return_value.first.return_value = fake_ev
        resp = event_ics_view(rf.get(f"/api/public/calendar/event/{ev_tok}.ics"), ev_tok)
        assert resp.status_code == 200
        assert resp["Content-Type"] == "text/calendar; charset=utf-8"
        assert resp["Content-Disposition"] == 'attachment; filename="spark-shift-77.ics"'
        assert "Kroger Sampling" in resp.content.decode("utf-8")


def test_event_ics_link_stops_working_after_a_week():
    """The link is a bare signed event id, so a leaked one must not open for ever."""
    from django.core.signing import Signer

    from tenants.calendar.ical import EVENT_TOKEN_SALT

    def _made(days_ago: float) -> str:
        with patch(
            "django.core.signing.time.time",
            return_value=(datetime.now(dt_tz.utc) - timedelta(days=days_ago)).timestamp(),
        ):
            return make_event_ics_token(77)

    assert verify_event_ics_token(_made(6)) == 77
    assert verify_event_ics_token(_made(8)) is None
    # Links from before they carried a date.
    undated = Signer(salt=EVENT_TOKEN_SALT).sign("77")
    assert verify_event_ics_token(undated) is None
    for token in (_made(8), undated):
        assert event_ics_view(RequestFactory().get("/"), token).status_code == 404


@pytest.mark.asyncio
async def test_calendar_feed_graphql_queries_and_rotate():
    schema = _test_schema()
    user = SimpleNamespace(pk=15, id=15, is_authenticated=True, is_active=True)

    with (
        patch("tenants.calendar.ical_schema._resolve_tenant_id_for_user", return_value=21),
        patch("tenants.calendar.ical_schema.get_user_ical_token_version", return_value=1),
        patch("tenants.calendar.ical_schema.rotate_user_ical_token_version", return_value=2),
        override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co"),
    ):
        q = """
        query Feed($tenantId: ID) {
          calendarFeedInfo(tenantId: $tenantId, scope: "tenant") {
            icsUrl webcalUrl googleCalendarUrl scope tokenVersion
          }
        }
        """
        res = await schema.execute(
            q, variable_values={"tenantId": "21"}, context_value=_graphql_context(user)
        )
        assert res.errors is None, res.errors
        info = res.data["calendarFeedInfo"]
        assert info["scope"] == "tenant"
        assert info["tokenVersion"] == 1
        assert info["icsUrl"].startswith("https://api.igniteproductions.co/api/public/calendar/feed/")
        assert info["webcalUrl"].startswith("webcal://")
        assert "calendar.google.com/calendar/r?cid=" in info["googleCalendarUrl"]

        rot_m = """
        mutation Rotate($tenantId: ID) {
          rotateCalendarFeedToken(tenantId: $tenantId, scope: "tenant") {
            icsUrl webcalUrl tokenVersion
          }
        }
        """
        rot = await schema.execute(
            rot_m, variable_values={"tenantId": "21"}, context_value=_graphql_context(user)
        )
        assert rot.errors is None, rot.errors
        assert rot.data["rotateCalendarFeedToken"]["tokenVersion"] == 2
        assert rot.data["rotateCalendarFeedToken"]["icsUrl"] != info["icsUrl"]

    # eventIcsUrl returns signed URL when accessible, null when unauthorized
    ev_q = 'query($id: ID!) { eventIcsUrl(eventId: $id) }'
    fake_ev = SimpleNamespace(pk=33, id=33, tenant_id=21)
    with (
        patch("tenants.calendar.ical_schema._resolve_event", return_value=fake_ev),
        patch("tenants.calendar.ical_schema.user_can_access_event_ics", return_value=True),
        override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co"),
    ):
        ev_ok = await schema.execute(
            ev_q, variable_values={"id": "33"}, context_value=_graphql_context(user)
        )
        assert ev_ok.errors is None
        assert ev_ok.data["eventIcsUrl"].startswith(
            "https://api.igniteproductions.co/api/public/calendar/event/"
        )
        assert ev_ok.data["eventIcsUrl"].endswith(".ics")

    with (
        patch("tenants.calendar.ical_schema._resolve_event", return_value=fake_ev),
        patch("tenants.calendar.ical_schema.user_can_access_event_ics", return_value=False),
    ):
        ev_denied = await schema.execute(
            ev_q, variable_values={"id": "33"}, context_value=_graphql_context(user)
        )
        assert ev_denied.errors is None
        assert ev_denied.data["eventIcsUrl"] is None


# ---------------------------------------------------------------------------
# 3. Feature 2: Multi-Brand & Distributor Executive Portfolio Portal
# ---------------------------------------------------------------------------


def test_brand_group_portfolio_helpers_and_highlights():
    assert _dollars_to_cents(Decimal("125.45")) == 12545
    assert _dollars_to_cents(None) == 0
    assert _dollars_to_cents("19.995") == 2000

    # Lat/lng validation ignores [0, 0] and falls back to map_point
    ev_zero = SimpleNamespace(
        coordinates=[0.0, 0.0],
        map_point=SimpleNamespace(status="ok", lat=30.2672, lng=-97.7431),
        request_id=None,
    )
    assert _event_lat_lng(ev_zero) == (30.2672, -97.7431)

    with override_settings(PUBLIC_API_BASE_URL="https://api.igniteproductions.co"):
        assert (
            _thumb_url_for("https://api.igniteproductions.co/api/public/media/o/tok/a.jpg")
            == "https://api.igniteproductions.co/api/public/media/o/tok/a.jpg?w=400"
        )
        gcs_thumb = _thumb_url_for("https://storage.googleapis.com/spark/recaps/a.jpg")
        assert gcs_thumb.startswith("https://api.igniteproductions.co/api/public/img/thumb?path=")
        assert gcs_thumb.endswith("&w=400")

    highlights = _build_qbr_highlights(
        compare={
            "activations": 12,
            "co_activations": 3,
            "brands": [
                {
                    "name": "FAMUS Energy",
                    "recaps": 6,
                    "consumers_sampled": 300,
                    "units_sold": 75,
                    "conversion_pct": 25.0,
                },
                {
                    "name": "Wook Water",
                    "recaps": 6,
                    "consumers_sampled": 200,
                    "units_sold": 30,
                    "conversion_pct": 15.0,
                },
            ],
        },
        brand_financials=[
            {
                "open_requests": 2,
                "upcoming_events": 5,
                "invoiced_cents": 500000,
                "outstanding_cents": 120000,
                "overdue_cents": 25000,
            }
        ],
        upcoming_events=[],
        map_stores=[{"state": "TX"}, {"state": "GA"}],
    )
    assert 3 <= len(highlights) <= 6
    joined = " ".join(highlights)
    assert "12 total activations (3 co-activations)" in joined
    assert "FAMUS Energy at 25.0%" in joined
    assert "$5,000.00 invoiced" in joined
    assert "$250.00 overdue" in joined


@pytest.mark.asyncio
async def test_brand_group_portfolio_graphql_enforces_user_can_compare():
    schema = _test_schema()
    user = SimpleNamespace(pk=5, id=5, is_authenticated=True, is_active=True)
    fake_group = SimpleNamespace(id=3, name="Beverage Holdings")

    query = """
    query Portfolio($tenantId: ID!) {
      brandGroupPortfolio(tenantId: $tenantId) {
        groupPk
        groupName
        compare { activations coActivations brands { name unitsSold } }
        brandFinancials { tenantPk name invoicedCents outstandingCents overdueCents openRequests upcomingEvents }
        upcomingEvents { eventUuid brandName city state latitude longitude }
        mapStores { storeName brandNames eventsCount unitsSold consumersSampled conversionPct }
        recentPhotos { url thumbUrl brandName storeName eventDate caption }
        qbrHighlights
      }
    }
    """

    # Unauthorized caller -> null (same auth gate as brandGroupCompare)
    with (
        patch("tenants.brand_groups._Scope.caller", return_value=(user, False)),
        patch("tenants.brand_groups._group_for_tenant", return_value=fake_group),
        patch("tenants.brand_groups.user_can_compare", return_value=False),
    ):
        denied = await schema.execute(
            query, variable_values={"tenantId": "10"}, context_value=_graphql_context(user)
        )
        assert denied.errors is None, denied.errors
        assert denied.data["brandGroupPortfolio"] is None

    # Authorized caller -> full portfolio payload
    fake_payload = {
        "group_pk": 3,
        "group_name": "Beverage Holdings",
        "start_date": None,
        "end_date": None,
        "compare": {
            "group_pk": 3,
            "group_name": "Beverage Holdings",
            "start_date": None,
            "end_date": None,
            "co_activations_only": False,
            "brands": [
                {
                    "tenant_pk": 10,
                    "name": "FAMUS Energy",
                    "recaps": 4,
                    "retail_recaps": 4,
                    "other_recaps": 0,
                    "co_activation_recaps": 1,
                    "consumers_sampled": 120,
                    "units_sold": 30,
                    "conversion_pct": 25.0,
                }
            ],
            "activations": 4,
            "co_activations": 1,
            "notes": [],
        },
        "brand_financials": [
            {
                "tenant_pk": 10,
                "name": "FAMUS Energy",
                "open_requests": 2,
                "upcoming_events": 3,
                "invoiced_cents": 250000,
                "outstanding_cents": 50000,
                "overdue_cents": 10000,
            }
        ],
        "upcoming_events": [
            {
                "event_uuid": str(uuid_lib.uuid4()),
                "tenant_pk": 10,
                "brand_name": "FAMUS Energy",
                "name": "Whole Foods Austin",
                "address": "525 N Lamar Blvd, Austin, TX 78703",
                "city": "Austin",
                "state": "TX",
                "starts_at": "2026-12-20T18:00:00+00:00",
                "ends_at": "2026-12-20T21:00:00+00:00",
                "status": "Approved",
                "latitude": 30.2704,
                "longitude": -97.7534,
            }
        ],
        "map_stores": [
            {
                "store_name": "Whole Foods Market",
                "address": "525 N Lamar Blvd, Austin, TX 78703",
                "city": "Austin",
                "state": "TX",
                "latitude": 30.2704,
                "longitude": -97.7534,
                "brand_names": ["FAMUS Energy", "Wook Water"],
                "events_count": 2,
                "units_sold": 30,
                "consumers_sampled": 120,
                "conversion_pct": 25.0,
            }
        ],
        "recent_photos": [
            {
                "url": "https://storage.googleapis.com/spark/recaps/p1.jpg",
                "thumb_url": "https://api.igniteproductions.co/api/public/img/thumb?path=p1.jpg&w=400",
                "brand_name": "FAMUS Energy",
                "store_name": "Whole Foods Market",
                "event_date": "2026-12-01",
                "caption": "Table setup",
            }
        ],
        "qbr_highlights": ["Bullet 1", "Bullet 2", "Bullet 3"],
    }
    with (
        patch("tenants.brand_groups._Scope.caller", return_value=(user, False)),
        patch("tenants.brand_groups._group_for_tenant", return_value=fake_group),
        patch("tenants.brand_groups.user_can_compare", return_value=True),
        patch("tenants.brand_groups.build_brand_group_portfolio", return_value=fake_payload),
    ):
        ok = await schema.execute(
            query, variable_values={"tenantId": "10"}, context_value=_graphql_context(user)
        )
        assert ok.errors is None, ok.errors
        p = ok.data["brandGroupPortfolio"]
        assert p["groupName"] == "Beverage Holdings"
        assert p["brandFinancials"][0]["invoicedCents"] == 250000
        assert p["mapStores"][0]["brandNames"] == ["FAMUS Energy", "Wook Water"]
        assert len(p["recentPhotos"]) == 1
        assert len(p["qbrHighlights"]) == 3


# ---------------------------------------------------------------------------
# 4. Feature 3: Territory-scoped digests & Client Slack/Teams channel routing
# ---------------------------------------------------------------------------


def test_digest_territory_scope_normalization_and_matching():
    norm = normalize_digest_territory_scope(
        ["tx", "CA", "tx", "invalid", "12"],
        [" Whole Foods ", "whole foods", "H-E-B", ""],
    )
    assert norm == {"states": ["TX", "CA"], "retailers": ["Whole Foods", "H-E-B"]}

    # Empty / unset fails open
    assert _scope_matches({"states": [], "retailers": []}, state="NY", retailer="Kroger") is True
    # No territory context fails open
    assert _scope_matches(norm, state=None, retailer=None) is True
    # Matches either state OR retailer substring
    assert _scope_matches(norm, state="tx", retailer="Kroger") is True
    assert _scope_matches(norm, state="NY", retailer="Whole Foods Market #42") is True
    # Neither matches -> False
    assert _scope_matches(norm, state="NY", retailer="Kroger #11") is False

    # DB failure fails open
    with patch("utils.notification_prefs.get_user_digest_territory_scope", side_effect=RuntimeError("db down")):
        assert recipient_matches_territory_scope(99, state="NY", retailer="Kroger") is True


def test_drop_muted_recipients_honors_optional_territory_scope():
    env = Envelope(
        template="recaps.templates.emails.custom_recap_approved_notification",
        to_emails=["tx-only@brand.com", "national@brand.com"],
        cc_emails=["outside@partner.com"],
        context={"state_code": "NY", "retailer_name": "Wegmans"},
    )
    with (
        patch("utils.notification_prefs._muted_lower_any_context", return_value=set()),
        patch(
            "utils.notification_prefs._territory_excluded_lower_any_context",
            return_value={"tx-only@brand.com"},
        ),
    ):
        drop_muted_recipients(env)
    assert env.to_emails == ["national@brand.com"]
    assert env.cc_emails == ["outside@partner.com"]


def test_channel_provider_masking_and_event_validation():
    assert _channel_provider("https://hooks.slack.com/services/T00/B00/XXXX") == "slack"
    assert (
        _channel_provider("https://contoso.webhook.office.com/webhookb2/abc/IncomingWebhook/def")
        == "teams"
    )
    assert _channel_provider("https://api.brand.com/hooks/spark") == "webhook"

    masked = _mask_webhook_url("https://hooks.slack.com/services/T01234567/B01234567/SecretToken9876")
    assert "SecretToken" not in masked
    assert masked.endswith("9876")

    assert _validate_client_channel_events(None, default_if_empty=True) == list(
        DEFAULT_CLIENT_CHANNEL_EVENTS
    )
    assert _validate_client_channel_events(
        ["recap.approved", "invoice.sent"], default_if_empty=False
    ) == ["recap.approved", "invoice.sent"]
    with pytest.raises(ValueError, match="Unsupported channel event"):
        _validate_client_channel_events(["not.a.real.event"], default_if_empty=False)


@pytest.mark.asyncio
async def test_territory_scope_and_channel_webhooks_graphql_flows():
    schema = _test_schema()
    user = SimpleNamespace(pk=20, id=20, is_authenticated=True, is_active=True)

    # Territory scope read & write
    with (
        patch(
            "tenants.notification_pref_schema.get_user_digest_territory_scope",
            return_value={"states": ["TX"], "retailers": ["H-E-B"]},
        ),
        patch(
            "tenants.notification_pref_schema.set_user_digest_territory_scope",
            return_value={"states": ["CA", "TX"], "retailers": ["Whole Foods"]},
        ),
    ):
        got = await schema.execute(
            "query { myDigestTerritoryScope { states retailers } }",
            context_value=_graphql_context(user),
        )
        assert got.errors is None, got.errors
        assert got.data["myDigestTerritoryScope"] == {
            "states": ["TX"],
            "retailers": ["H-E-B"],
        }

        saved = await schema.execute(
            """
            mutation SetScope($input: SetMyDigestTerritoryScopeInput!) {
              setMyDigestTerritoryScope(input: $input) {
                success message scope { states retailers }
              }
            }
            """,
            variable_values={"input": {"states": ["ca", "tx"], "retailers": ["Whole Foods"]}},
            context_value=_graphql_context(user),
        )
        assert saved.errors is None, saved.errors
        assert saved.data["setMyDigestTerritoryScope"]["success"] is True
        assert saved.data["setMyDigestTerritoryScope"]["scope"] == {
            "states": ["CA", "TX"],
            "retailers": ["Whole Foods"],
        }

    # Client channel webhooks: SSRF URL rejected cleanly
    fake_tenant = SimpleNamespace(id=1, pk=1, uuid=uuid_lib.uuid4(), name="FAMUS Energy")
    admin_access = ResolvedWorkspaceAccess(
        user=user,
        tenant=fake_tenant,
        membership=None,
        workspace_role=WorkspaceMembership.ROLE_BRAND_ADMIN,
        provider=None,
        is_ignite_admin=False,
        is_legacy_managed_member=False,
        can_approve_recaps=True,
        can_approve_finance=True,
        can_approve_spend=True,
    )
    upsert_m = """
    mutation Upsert($input: UpsertClientChannelWebhookInput!) {
      upsertClientChannelWebhook(input: $input) {
        success message webhook { uuid name provider urlPreview events isActive }
      }
    }
    """
    with patch(
        "tenants.notification_pref_schema._resolve_channel_webhook_access",
        return_value=admin_access,
    ):
        for bad_url in (
            "http://hooks.slack.com/services/T1/B1/XXX",
            "https://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://metadata.google.internal/hook",
        ):
            bad = await schema.execute(
                upsert_m,
                variable_values={
                    "input": {"tenantId": "1", "name": "Bad", "url": bad_url}
                },
                context_value=_graphql_context(user),
            )
            assert bad.errors is None, bad.errors
            assert bad.data["upsertClientChannelWebhook"]["success"] is False

    # Viewer / unauthorized role denied
    with patch(
        "tenants.notification_pref_schema._resolve_channel_webhook_access",
        side_effect=PermissionError("Only brand administrators or Ignite staff can manage channel webhooks."),
    ):
        denied_list = await schema.execute(
            'query { clientChannelWebhooks(tenantId: "1") { uuid name } }',
            context_value=_graphql_context(user),
        )
        assert denied_list.errors is None
        assert denied_list.data["clientChannelWebhooks"] == []

        denied_upsert = await schema.execute(
            upsert_m,
            variable_values={
                "input": {
                    "tenantId": "1",
                    "name": "#field-wins",
                    "url": "https://hooks.slack.com/services/T1/B1/Secret9999",
                }
            },
            context_value=_graphql_context(user),
        )
        assert denied_upsert.errors is None
        assert denied_upsert.data["upsertClientChannelWebhook"]["success"] is False

    # Test card wire format verification for Slack Block Kit & Teams Adaptive Card
    sample_env = {
        "id": "evt_test",
        "event": "webhook.test",
        "tenantName": "FAMUS Energy",
        "data": {
            "storeName": "Whole Foods Market #104",
            "stateCode": "TX",
            "consumersSampled": 84,
            "unitsSold": 22,
        },
    }
    slack_wire = json.loads(
        format_wire_payload("https://hooks.slack.com/services/T1/B1/Secret", sample_env)
    )
    assert "blocks" in slack_wire
    teams_wire = json.loads(
        format_wire_payload(
            "https://brand.webhook.office.com/webhookb2/a/IncomingWebhook/b", sample_env
        )
    )
    assert teams_wire["attachments"][0]["content"]["type"] == "AdaptiveCard"

    # Happy-path create, update, list, test, delete channel webhook via GraphQL
    ep_uuid = str(uuid_lib.uuid4())
    fake_ep = SimpleNamespace(
        uuid=ep_uuid,
        name="#field-recaps",
        url="https://hooks.slack.com/services/T123/B456/SecretToken9999",
        events=list(DEFAULT_CLIENT_CHANNEL_EVENTS),
        is_active=True,
        last_delivery_at=datetime(2026, 12, 9, 10, 0, tzinfo=dt_tz.utc),
        last_status_code=200,
        consecutive_failures=0,
    )
    fake_delivery = SimpleNamespace(
        status=WebhookDelivery.STATUS_DELIVERED,
        http_status=200,
        error_message="",
    )
    with (
        patch(
            "tenants.notification_pref_schema._resolve_channel_webhook_access",
            return_value=admin_access,
        ),
        patch(
            "pilot.webhooks.create_webhook_endpoint",
            return_value=(fake_ep, "whsec_secret"),
        ),
        patch("pilot.webhooks.update_webhook_endpoint", return_value=fake_ep),
        patch("pilot.webhooks.list_webhook_endpoints", return_value=[fake_ep]),
        patch("pilot.webhooks.delete_webhook_endpoint", return_value=True),
        patch("pilot.webhooks._deliver_once", return_value=fake_delivery),
        patch("pilot.models.WebhookEndpoint.objects.select_related") as ep_qs,
    ):
        ep_qs.return_value.filter.return_value.first.return_value = fake_ep

        created = await schema.execute(
            upsert_m,
            variable_values={
                "input": {
                    "tenantId": "1",
                    "name": "#field-recaps",
                    "url": "https://hooks.slack.com/services/T123/B456/SecretToken9999",
                }
            },
            context_value=_graphql_context(user),
        )
        assert created.errors is None, created.errors
        assert created.data["upsertClientChannelWebhook"]["success"] is True
        wh = created.data["upsertClientChannelWebhook"]["webhook"]
        assert wh["provider"] == "slack"
        assert wh["events"] == list(DEFAULT_CLIENT_CHANNEL_EVENTS)
        assert "SecretToken" not in wh["urlPreview"]

        listed = await schema.execute(
            'query { clientChannelWebhooks(tenantId: "1") { uuid name provider urlPreview events isActive lastStatusCode consecutiveFailures } }',
            context_value=_graphql_context(user),
        )
        assert listed.errors is None, listed.errors
        assert len(listed.data["clientChannelWebhooks"]) == 1
        assert listed.data["clientChannelWebhooks"][0]["provider"] == "slack"

        tested = await schema.execute(
            """
            mutation TestWh($tenantId: ID!, $uuid: String!) {
              testClientChannelWebhook(tenantId: $tenantId, webhookUuid: $uuid) {
                success message httpStatus webhook { uuid lastStatusCode }
              }
            }
            """,
            variable_values={"tenantId": "1", "uuid": ep_uuid},
            context_value=_graphql_context(user),
        )
        assert tested.errors is None, tested.errors
        assert tested.data["testClientChannelWebhook"]["success"] is True
        assert tested.data["testClientChannelWebhook"]["httpStatus"] == 200
        assert "Slack" in tested.data["testClientChannelWebhook"]["message"]

        deleted = await schema.execute(
            """
            mutation DelWh($tenantId: ID!, $uuid: String!) {
              deleteClientChannelWebhook(tenantId: $tenantId, webhookUuid: $uuid) {
                success message
              }
            }
            """,
            variable_values={"tenantId": "1", "uuid": ep_uuid},
            context_value=_graphql_context(user),
        )
        assert deleted.errors is None, deleted.errors
        assert deleted.data["deleteClientChannelWebhook"]["success"] is True


# ---------------------------------------------------------------------------
# 5. Full PostgreSQL Integration Tests (10-shard CI suite)
# ---------------------------------------------------------------------------


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_postgres_e2e_ical_distributor_scope_and_rotation():
    admin_role = ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG)
    client_role = ensure_role("Client", slug=Role.CLIENT_SLUG)
    ba_role = ensure_role("Ambassador", slug=Role.AMBASSADOR_SLUG)

    sys_user = User.objects.create_user(
        username="ical-sys@igniteproductions.co",
        email="ical-sys@igniteproductions.co",
        password="pw",
        role=admin_role,
        is_staff=True,
    )
    tenant = Tenant.objects.create(name="iCal Brand", created_by=sys_user)
    dist_user = User.objects.create_user(
        username="dist-ical@broker.com",
        email="dist-ical@broker.com",
        password="pw",
        role=client_role,
    )
    TenantedUser.objects.create(user=dist_user, tenant=tenant, created_by=sys_user)
    d_unfi = Distributor.objects.create(name="UNFI", tenant=tenant, created_by=sys_user)
    d_kehe = Distributor.objects.create(name="KeHE", tenant=tenant, created_by=sys_user)
    UserDistributor.objects.create(
        name="UNFI scope", user=dist_user, distributor=d_unfi, created_by=sys_user
    )

    now = datetime.now(dt_tz.utc) + timedelta(days=5)
    approved_status = EventStatus.objects.create(
        name="Approved", slug="approved", tenant=tenant, created_by=sys_user
    )
    cancelled_status = EventStatus.objects.create(
        name="Cancelled", slug="cancelled", tenant=tenant, created_by=sys_user
    )
    ev_unfi = Event.objects.create(
        name="UNFI Store Demo",
        address="100 Main St, Austin, TX 78701",
        tenant=tenant,
        distributor=d_unfi,
        status=approved_status,
        start_time=now,
        end_time=now + timedelta(hours=3),
        created_by=sys_user,
    )
    Event.objects.create(
        name="KeHE Store Demo",
        address="200 Elm St, Dallas, TX 75201",
        tenant=tenant,
        distributor=d_kehe,
        status=approved_status,
        start_time=now,
        end_time=now + timedelta(hours=3),
        created_by=sys_user,
    )
    Event.objects.create(
        name="Cancelled UNFI Demo",
        address="300 Oak St, Austin, TX 78702",
        tenant=tenant,
        distributor=d_unfi,
        status=cancelled_status,
        start_time=now,
        end_time=now + timedelta(hours=3),
        created_by=sys_user,
    )

    rf = RequestFactory()
    tok = make_calendar_feed_token(dist_user.pk, "tenant", tenant_id=tenant.pk, version=1)
    resp = calendar_feed_view(rf.get(f"/api/public/calendar/feed/{tok}.ics"), tok)
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "UNFI Store Demo" in body
    assert "KeHE Store Demo" not in body
    assert "Cancelled UNFI Demo" not in body

    # BA feed includes only approved shifts
    ba_user = User.objects.create_user(
        username="ba-ical@test.com", email="ba-ical@test.com", password="pw", role=ba_role
    )
    amb = Ambassador.objects.create(user=ba_user, is_active=True, created_by=sys_user)
    AmbassadorEvent.objects.create(
        ambassador=amb, tenant=tenant, event=ev_unfi, is_approved=True, created_by=sys_user
    )
    ba_tok = make_calendar_feed_token(ba_user.pk, "ba", version=1)
    ba_resp = calendar_feed_view(rf.get(f"/api/public/calendar/feed/{ba_tok}.ics"), ba_tok)
    assert ba_resp.status_code == 200
    assert "UNFI Store Demo" in ba_resp.content.decode("utf-8")


@_REQUIRES_POSTGRES
@pytest.mark.django_db(transaction=True)
def test_postgres_e2e_brand_group_portfolio_and_webhooks():
    admin_role = ensure_role("Spark Admin", slug=Role.SPARK_ADMIN_SLUG)
    client_role = ensure_role("Client", slug=Role.CLIENT_SLUG)
    sys_user = User.objects.create_user(
        username="pg-sys@igniteproductions.co",
        email="pg-sys@igniteproductions.co",
        password="pw",
        role=admin_role,
        is_staff=True,
    )
    group = BrandGroup.objects.create(name="Summit Bev Group", slug="summit-bev-group")
    t1 = Tenant.objects.create(name="Brand Alpha", brand_group=group, created_by=sys_user)
    t2 = Tenant.objects.create(name="Brand Beta", brand_group=group, created_by=sys_user)

    exec_user = User.objects.create_user(
        username="exec@summit.com", email="exec@summit.com", password="pw", role=client_role
    )
    TenantedUser.objects.create(user=exec_user, tenant=t1, created_by=sys_user)
    BrandGroupAccess.objects.create(brand_group=group, user=exec_user, granted_by=sys_user)

    st_tx = State.objects.create(name="Texas", code="TX", created_by=sys_user)
    req_type = RequestType.objects.create(name="Retail Sampling", tenant=t1, created_by=sys_user)
    pending_status = RequestStatus.objects.create(
        name="Pending", slug="pending", tenant=t1, is_default=True, created_by=sys_user
    )
    Request.objects.create(
        name="Pending Austin Demo",
        address="525 N Lamar Blvd, Austin, TX 78703",
        request_type=req_type,
        status=pending_status,
        tenant=t1,
        state=st_tx,
        created_by=sys_user,
    )
    Invoice.objects.create(
        tenant=t1,
        status=Invoice.STATUS_SENT,
        total=Decimal("1500.00"),
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 15),
        created_by=sys_user,
    )
    Invoice.objects.create(
        tenant=t2,
        status=Invoice.STATUS_PAID,
        total=Decimal("2200.50"),
        issue_date=date(2026, 11, 5),
        created_by=sys_user,
    )

    upcoming_dt = datetime.now(dt_tz.utc) + timedelta(days=7)
    Event.objects.create(
        name="Whole Foods Austin",
        address="525 N Lamar Blvd, Austin, TX 78703",
        coordinates=[30.2704, -97.7534],
        tenant=t1,
        state=st_tx,
        start_time=upcoming_dt,
        end_time=upcoming_dt + timedelta(hours=3),
        created_by=sys_user,
    )

    portfolio = build_brand_group_portfolio(group, None, None, today=date(2026, 12, 9))
    fin_by_name = {r["name"]: r for r in portfolio["brand_financials"]}
    assert fin_by_name["Brand Alpha"]["open_requests"] == 1
    assert fin_by_name["Brand Alpha"]["invoiced_cents"] == 150000
    assert fin_by_name["Brand Alpha"]["outstanding_cents"] == 150000
    assert fin_by_name["Brand Alpha"]["overdue_cents"] == 150000
    assert fin_by_name["Brand Beta"]["invoiced_cents"] == 220050
    assert fin_by_name["Brand Beta"]["outstanding_cents"] == 0
    assert len(portfolio["upcoming_events"]) == 1
    assert len(portfolio["map_stores"]) == 1
    assert 3 <= len(portfolio["qbr_highlights"]) <= 6

    # Territory scope round-trip via real UserPreference row
    from utils.notification_prefs import set_user_digest_territory_scope

    set_user_digest_territory_scope(exec_user.pk, states=["tx"], retailers=["Whole Foods"])
    assert recipient_matches_territory_scope(exec_user.pk, state="TX", retailer="Kroger") is True
    assert recipient_matches_territory_scope(exec_user.pk, state="NY", retailer="Whole Foods #1") is True
    assert recipient_matches_territory_scope(exec_user.pk, state="NY", retailer="Kroger") is False

    # Client channel webhook CRUD + test delivery
    ep = WebhookEndpoint.objects.create(
        tenant=t1,
        name="#brand-alpha-recaps",
        url="https://hooks.slack.com/services/T111/B222/Secret9999",
        events=list(DEFAULT_CLIENT_CHANNEL_EVENTS),
        signing_secret="whsec_test",
        created_by=exec_user,
    )
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = b"ok"
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False
    with (
        patch("pilot.webhooks.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("54.230.1.1", 443))]),
        patch("pilot.webhooks._NO_REDIRECT_OPENER.open", return_value=mock_resp),
    ):
        from pilot.webhooks import _deliver_once

        delivery = _deliver_once(ep, event_type="webhook.test", data={"storeName": "Whole Foods"})
        assert delivery.status == WebhookDelivery.STATUS_DELIVERED
        assert delivery.http_status == 200
