"""Live RFC 5545 (.ics / webcal://) calendar feeds & single-event .ics downloads.

Zero DB migrations: per-user revocable feed token version lives in
``UserPreference.prefs["ical_token_version"]`` (default 1; bumped on rotate).

Security & scoping:
- Stateless HMAC-signed tokens via ``django.core.signing.Signer`` with
  distinct salts for live feeds (``spark.ical.feed.v1``) and single-event
  downloads (``spark.ical.event.v1``) so tokens cannot be replayed across
  surfaces.
- Live feed requests verify on every GET that the user is still active, the
  token version still matches ``UserPreference.prefs["ical_token_version"]``,
  and (for ``scope="tenant"``) the user is still authorized for ``tenant_id``
  while honoring ``events.distributor_scope`` (``UserDistributor``) and
  workspace provider isolation.
- Buyer/client/BA-safe fields only: never exposes BA pay rates, internal
  staff notes, or other people's PII.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_tz
import logging
from urllib.parse import quote

from django.conf import settings
from django.core.signing import BadSignature, Signer, TimestampSigner
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from ambassadors.models import Ambassador, AmbassadorEvent
from events.cancelled import active_event_q, event_is_called_off
from events.distributor_scope import event_distributor_q, user_distributor_ids
from events.market import market_for
from events.models import Event
from tenants.models import Tenant, TenantedUser, User, UserPreference
from utils import security_log
from utils.ambassador_sign_in import sign_in_refused
from utils.graphql.permissions import user_grants_ignite_admin

logger = logging.getLogger(__name__)

FEED_TOKEN_SALT = "spark.ical.feed.v1"
EVENT_TOKEN_SALT = "spark.ical.event.v1"

SCOPE_TENANT = "tenant"
SCOPE_BA = "ba"
VALID_SCOPES = frozenset({SCOPE_TENANT, SCOPE_BA})

ICAL_TOKEN_VERSION_KEY = "ical_token_version"
FEED_PAST_DAYS = 30
# A single-event link is made when a page loads or the button is pressed, then
# used at once. It names a brand, a store and a time, so it must not open for ever.
EVENT_LINK_MAX_AGE = timedelta(days=7)
FEED_FUTURE_DAYS = 180
MAX_FEED_EVENTS = 500
DEFAULT_EVENT_DURATION_HOURS = 3
DEFAULT_PUBLIC_API_BASE = "https://api.igniteproductions.co"


def _feed_signer() -> Signer:
    return Signer(salt=FEED_TOKEN_SALT)


def _event_signer() -> TimestampSigner:
    return TimestampSigner(salt=EVENT_TOKEN_SALT)


def get_user_ical_token_version(user_id: int) -> int:
    """Return the user's current revocable iCal feed token version (default 1)."""
    prefs = (
        UserPreference.objects.filter(user_id=user_id)
        .values_list("prefs", flat=True)
        .first()
    )
    if isinstance(prefs, dict):
        raw = prefs.get(ICAL_TOKEN_VERSION_KEY)
        try:
            ver = int(raw)
            if ver >= 1:
                return ver
        except (TypeError, ValueError):
            pass
    return 1


def rotate_user_ical_token_version(user_id: int) -> int:
    """Increment ``UserPreference.prefs["ical_token_version"]`` and return it."""
    pref, _ = UserPreference.objects.get_or_create(user_id=user_id)
    current = dict(pref.prefs) if isinstance(pref.prefs, dict) else {}
    try:
        prev = int(current.get(ICAL_TOKEN_VERSION_KEY) or 1)
    except (TypeError, ValueError):
        prev = 1
    new_version = max(1, prev) + 1
    current[ICAL_TOKEN_VERSION_KEY] = new_version
    pref.prefs = current
    pref.save(update_fields=["prefs", "updated_at"])
    return new_version


def make_calendar_feed_token(
    user_id: int,
    scope: str,
    tenant_id: int | None = None,
    version: int = 1,
) -> str:
    """Mint a stateless HMAC-signed token for a live ``.ics`` calendar feed."""
    clean_scope = (scope or "").strip().lower()
    if clean_scope not in VALID_SCOPES:
        raise ValueError(f"Unsupported calendar feed scope: {scope!r}")
    if clean_scope == SCOPE_TENANT and tenant_id is None:
        raise ValueError("tenant_id is required for tenant calendar feeds.")
    payload: dict[str, int | str | None] = {
        "u": int(user_id),
        "s": clean_scope,
        "t": int(tenant_id) if (clean_scope == SCOPE_TENANT and tenant_id is not None) else None,
        "v": max(1, int(version)),
    }
    return _feed_signer().sign_object(payload)


def verify_calendar_feed_token(token: str) -> dict[str, int | str | None] | None:
    """Verify a live feed token and return ``{user_id, scope, tenant_id, version}`` or None."""
    if not token or not isinstance(token, str):
        return None
    try:
        data = _feed_signer().unsign_object(token.strip())
    except (BadSignature, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    scope = str(data.get("s") or "").strip().lower()
    if scope not in VALID_SCOPES:
        return None
    try:
        user_id = int(data["u"])
        version = int(data["v"])
    except (KeyError, TypeError, ValueError):
        return None
    if user_id <= 0 or version < 1:
        return None
    tenant_id: int | None = None
    if scope == SCOPE_TENANT:
        try:
            tenant_id = int(data["t"])
        except (KeyError, TypeError, ValueError):
            return None
        if tenant_id <= 0:
            return None
    return {
        "user_id": user_id,
        "scope": scope,
        "tenant_id": tenant_id,
        "version": version,
    }


def make_event_ics_token(event_id: int) -> str:
    """Mint a dated, signed token for a single-event ``.ics`` download."""
    eid = int(event_id)
    if eid <= 0:
        raise ValueError("event_id must be a positive integer.")
    return _event_signer().sign(str(eid))


def verify_event_ics_token(token: str) -> int | None:
    """Return the event PK, or None when the token is bad, undated or too old."""
    if not token or not isinstance(token, str):
        return None
    try:
        eid = int(_event_signer().unsign(token.strip(), max_age=EVENT_LINK_MAX_AGE))
    except (BadSignature, ValueError, TypeError):
        return None
    return eid if eid > 0 else None


def public_api_base_url(request=None) -> str:
    """Resolve the absolute public API origin for calendar & single-event URLs."""
    for attr in ("API_URL", "PUBLIC_API_BASE_URL"):
        raw = str(getattr(settings, attr, "") or "").strip().rstrip("/")
        if raw.startswith(("http://", "https://")):
            return raw
    if request is not None:
        try:
            if hasattr(request, "build_absolute_uri"):
                base = request.build_absolute_uri("/").rstrip("/")
                if base.startswith(("http://", "https://")):
                    return base
            else:
                meta = getattr(request, "META", {}) or {}
                host = (meta.get("HTTP_HOST") or "").strip()
                if host:
                    is_sec = bool(
                        getattr(request, "is_secure", lambda: False)()
                        or meta.get("HTTP_X_FORWARDED_PROTO") == "https"
                    )
                    return f"{'https' if is_sec else 'http'}://{host}".rstrip("/")
        except Exception:  # noqa: BLE001
            pass
    return DEFAULT_PUBLIC_API_BASE


def build_calendar_feed_urls(token: str, *, request=None) -> tuple[str, str, str]:
    """Return ``(ics_url, webcal_url, google_calendar_url)`` for ``token``."""
    base = public_api_base_url(request)
    safe_token = quote(token, safe=":.-_~")
    ics_url = f"{base}/api/public/calendar/feed/{safe_token}.ics"
    if ics_url.startswith("https://"):
        webcal_url = "webcal://" + ics_url[len("https://") :]
    elif ics_url.startswith("http://"):
        webcal_url = "webcal://" + ics_url[len("http://") :]
    else:
        webcal_url = f"webcal://{ics_url.lstrip('/')}"
    google_calendar_url = (
        f"https://calendar.google.com/calendar/r?cid={quote(webcal_url, safe='')}"
    )
    return ics_url, webcal_url, google_calendar_url


def build_event_ics_url(event_id: int, *, request=None) -> str:
    """Return the signed single-event ``.ics`` download URL for ``event_id``."""
    base = public_api_base_url(request)
    token = make_event_ics_token(event_id)
    safe_token = quote(token, safe=":.-_~")
    return f"{base}/api/public/calendar/event/{safe_token}.ics"


def _escape_ics_text(value: str | None) -> str:
    """RFC 5545 §3.3.11 TEXT escaping for backslash, semicolon, comma, and newlines."""
    if not value:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\", "\\\\")
    text = text.replace(";", "\\;")
    text = text.replace(",", "\\,")
    text = text.replace("\n", "\\n")
    return text


def _fold_ics_line(line: str, max_octets: int = 75) -> str:
    """Fold a single RFC 5545 content line at ``max_octets`` UTF-8 bytes."""
    raw = line.encode("utf-8")
    if len(raw) <= max_octets:
        return line
    parts: list[str] = []
    cur_chars: list[str] = []
    cur_bytes = 0
    limit = max_octets
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if cur_chars and cur_bytes + ch_bytes > limit:
            parts.append("".join(cur_chars))
            cur_chars = [ch]
            cur_bytes = ch_bytes
            # Continuation lines carry a leading space (1 octet).
            limit = max_octets - 1
        else:
            cur_chars.append(ch)
            cur_bytes += ch_bytes
    if cur_chars:
        parts.append("".join(cur_chars))
    return "\r\n ".join(parts)


def _to_utc_datetime(val) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if timezone.is_aware(val):
            return val.astimezone(dt_tz.utc)
        return val.replace(tzinfo=dt_tz.utc)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, 12, 0, tzinfo=dt_tz.utc)
    return None


def _event_utc_bounds(event: Event) -> tuple[datetime | None, datetime | None]:
    req = getattr(event, "request", None) if getattr(event, "request_id", None) else None
    start_raw = (
        getattr(event, "start_time", None)
        or getattr(event, "date", None)
        or getattr(req, "start_time", None)
        or getattr(req, "date", None)
    )
    start_dt = _to_utc_datetime(start_raw)
    if start_dt is None:
        return None, None
    end_raw = (
        getattr(event, "new_end_time", None)
        or getattr(event, "end_time", None)
        or getattr(req, "end_time", None)
    )
    end_dt = _to_utc_datetime(end_raw)
    if end_dt is None or end_dt <= start_dt:
        end_dt = start_dt + timedelta(hours=DEFAULT_EVENT_DURATION_HOURS)
    return start_dt, end_dt


def _format_ics_utc(dt: datetime) -> str:
    return dt.astimezone(dt_tz.utc).strftime("%Y%m%dT%H%M%SZ")


def _event_summary(event: Event) -> str:
    tenant_name = (getattr(getattr(event, "tenant", None), "name", None) or "").strip()
    name = (getattr(event, "name", None) or "").strip()
    retailer_name = (
        getattr(getattr(event, "retailer", None), "name", None) or ""
    ).strip()
    base = name or retailer_name or "Spark Activation"
    if tenant_name and tenant_name.lower() not in base.lower():
        return f"{tenant_name} — {base}"
    return base


def _event_location(event: Event) -> str:
    address = " ".join(str(getattr(event, "address", None) or "").split()).strip()
    if address:
        return address
    mkt = market_for(event)
    return mkt.label or ""


def _event_description(event: Event) -> str:
    parts: list[str] = []
    tenant_name = (getattr(getattr(event, "tenant", None), "name", None) or "").strip()
    if tenant_name:
        parts.append(f"Brand: {tenant_name}")
    req = getattr(event, "request", None) if getattr(event, "request_id", None) else None
    retailer = (
        getattr(getattr(event, "retailer", None), "name", None)
        or getattr(getattr(req, "retailer", None), "name", None)
        or getattr(req, "retailer_name", None)
        or ""
    ).strip()
    if retailer:
        parts.append(f"Store: {retailer}")
    ev_type = (getattr(getattr(event, "event_type", None), "name", None) or "").strip()
    if ev_type:
        parts.append(f"Program: {ev_type}")
    loc = _event_location(event)
    if loc:
        parts.append(f"Location: {loc}")
    return "\n".join(parts)


def build_ics_calendar(
    cal_name: str,
    events: list[Event],
    *,
    dtstamp: datetime | None = None,
) -> str:
    """Generate an RFC 5545 ``VCALENDAR`` string with CRLF line endings."""
    stamp_str = _format_ics_utc(dtstamp or timezone.now())
    clean_cal_name = (cal_name or "Spark Schedule").strip() or "Spark Schedule"

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Ignite Productions//Spark Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_escape_ics_text(clean_cal_name)}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]

    for event in events or []:
        start_dt, end_dt = _event_utc_bounds(event)
        if start_dt is None or end_dt is None:
            continue
        uid_part = getattr(event, "uuid", None) or getattr(event, "id", None) or "unknown"
        status_str = "CANCELLED" if event_is_called_off(event) else "CONFIRMED"
        summary = _event_summary(event)
        location = _event_location(event)
        description = _event_description(event)

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:spark-event-{uid_part}@igniteproductions.co",
                f"DTSTAMP:{stamp_str}",
                f"DTSTART:{_format_ics_utc(start_dt)}",
                f"DTEND:{_format_ics_utc(end_dt)}",
                f"SUMMARY:{_escape_ics_text(summary)}",
            ]
        )
        if location:
            lines.append(f"LOCATION:{_escape_ics_text(location)}")
        if description:
            lines.append(f"DESCRIPTION:{_escape_ics_text(description)}")
        lines.append(f"STATUS:{status_str}")
        lines.append("END:VEVENT")

    lines.append("END:VCALENDAR")
    folded = [_fold_ics_line(line) for line in lines]
    return "\r\n".join(folded) + "\r\n"


def user_authorized_for_tenant_feed(user: User, tenant_id: int) -> bool:
    """True when ``user`` is active and authorized to read ``tenant_id``'s schedule."""
    if not user or not getattr(user, "is_active", False):
        return False
    if user_grants_ignite_admin(user):
        return True

    from pilot.models import WorkspaceMembership

    has_active_ws = WorkspaceMembership.objects.filter(
        user_id=user.pk,
        tenant_id=tenant_id,
        status=WorkspaceMembership.STATUS_ACTIVE,
    ).exists()
    if has_active_ws:
        return True
    if WorkspaceMembership.objects.filter(
        user_id=user.pk,
        tenant_id=tenant_id,
        status=WorkspaceMembership.STATUS_REVOKED,
    ).exists():
        return False
    # A saved feed address keeps working after someone signs out. An
    # ambassador's own shift feed does not come through here.
    if sign_in_refused(user):
        return False
    return TenantedUser.objects.filter(
        user_id=user.pk,
        tenant_id=tenant_id,
        is_active=True,
    ).exists()


def _feed_window_bounds(today: date | None = None) -> tuple[datetime, datetime]:
    ref = today or timezone.localdate()
    start_day = ref - timedelta(days=FEED_PAST_DAYS)
    end_day = ref + timedelta(days=FEED_FUTURE_DAYS + 1)
    start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=dt_tz.utc)
    end_dt = datetime(end_day.year, end_day.month, end_day.day, tzinfo=dt_tz.utc)
    return start_dt, end_dt


def build_tenant_feed_queryset(user: User, tenant_id: int, *, today: date | None = None):
    """Build the scoped ``Event`` queryset for a tenant calendar feed.

    Honors non-cancelled filtering (``active_event_q``), the ``[-30d, +180d]``
    window, ``events.distributor_scope`` (``UserDistributor``), and workspace
    provider scoping for external agency memberships.
    """
    start_dt, end_dt = _feed_window_bounds(today)
    qs = (
        Event.objects.filter(active_event_q(""), tenant_id=tenant_id)
        .annotate(
            _evtdate=Coalesce(
                "start_time", "date", "request__start_time", "request__date"
            )
        )
        .filter(_evtdate__gte=start_dt, _evtdate__lt=end_dt)
        .select_related(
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
        )
        .order_by("_evtdate", "id")
    )

    dist_ids = user_distributor_ids(user, tenant_id)
    if dist_ids:
        return qs.filter(event_distributor_q(dist_ids))

    if not user_grants_ignite_admin(user):
        from pilot.permissions import resolve_workspace_access

        tenant_obj = Tenant.objects.filter(pk=tenant_id).first()
        if tenant_obj is not None:
            try:
                access = resolve_workspace_access(user, tenant=tenant_obj)
            except PermissionError:
                return qs.none()
            if not access.can_view_brand_consolidated:
                qs = qs.filter(access.allowed_events_q())
    return qs


def build_ba_feed_queryset(ambassador_id: int, *, today: date | None = None):
    """Build the ``Event`` queryset for an ambassador's approved shifts feed."""
    start_dt, end_dt = _feed_window_bounds(today)
    approved_event_ids = AmbassadorEvent.objects.filter(
        ambassador_id=ambassador_id,
        is_approved=True,
    ).values_list("event_id", flat=True)
    return (
        Event.objects.filter(active_event_q(""), id__in=approved_event_ids)
        .annotate(
            _evtdate=Coalesce(
                "start_time", "date", "request__start_time", "request__date"
            )
        )
        .filter(_evtdate__gte=start_dt, _evtdate__lt=end_dt)
        .select_related(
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
        )
        .order_by("_evtdate", "id")
    )


def user_can_access_event_ics(user: User, event: Event) -> bool:
    """True when ``user`` may download a single-event ``.ics`` link for ``event``."""
    if not user or not getattr(user, "is_active", False):
        return False
    if event.request_id and event.request and event.request.deleted_at is not None:
        return False
    if user_grants_ignite_admin(user):
        return True
    if user_authorized_for_tenant_feed(user, event.tenant_id):
        dist_ids = user_distributor_ids(user, event.tenant_id)
        if dist_ids:
            ev_dist = getattr(event, "distributor_id", None)
            req_dist = (
                getattr(event.request, "distributor_id", None)
                if getattr(event, "request_id", None) and event.request
                else None
            )
            return (ev_dist in dist_ids) or (req_dist in dist_ids)
        from pilot.permissions import resolve_workspace_access

        tenant_obj = Tenant.objects.filter(pk=event.tenant_id).first()
        if tenant_obj is not None:
            try:
                access = resolve_workspace_access(user, tenant=tenant_obj)
            except PermissionError:
                return False
            if not access.can_view_brand_consolidated:
                return Event.objects.filter(
                    access.allowed_events_q(), pk=event.pk
                ).exists()
        return True
    return AmbassadorEvent.objects.filter(
        ambassador__user_id=user.pk,
        event_id=event.pk,
        is_approved=True,
    ).exists()


@require_GET
def calendar_feed_view(request: HttpRequest, token: str) -> HttpResponse:
    """GET ``/api/public/calendar/feed/<token>.ics`` — live revocable iCal feed."""
    parsed = verify_calendar_feed_token(token)
    if parsed is None:
        return HttpResponse(status=404)

    user_id = int(parsed["user_id"])  # type: ignore[arg-type]
    scope = str(parsed["scope"])
    tenant_id = parsed["tenant_id"]
    token_version = int(parsed["version"])  # type: ignore[arg-type]

    user = User.objects.select_related("role").filter(pk=user_id, is_active=True).first()
    if user is None:
        return HttpResponse(status=404)

    security_log.note_person(user, tenant_id=tenant_id)
    if get_user_ical_token_version(user.pk) != token_version:
        return HttpResponse(status=404)

    if scope == SCOPE_TENANT:
        assert isinstance(tenant_id, int)
        tenant = Tenant.active().filter(pk=tenant_id).first()
        if tenant is None or not user_authorized_for_tenant_feed(user, tenant.pk):
            return HttpResponse(status=404)
        events = list(build_tenant_feed_queryset(user, tenant.pk)[:MAX_FEED_EVENTS])
        cal_name = f"{tenant.name} — Spark Schedule"
    else:
        ambassador = Ambassador.objects.filter(user_id=user.pk).first()
        if ambassador is None:
            events = []
        else:
            events = list(build_ba_feed_queryset(ambassador.pk)[:MAX_FEED_EVENTS])
        cal_name = "My Spark Shifts"

    security_log.note(rows=len(events))
    ics_text = build_ics_calendar(cal_name, events)
    resp = HttpResponse(ics_text, content_type="text/calendar; charset=utf-8")
    resp["Content-Disposition"] = 'inline; filename="spark-schedule.ics"'
    resp["Cache-Control"] = "private, max-age=300"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@require_GET
def event_ics_view(request: HttpRequest, token: str) -> HttpResponse:
    """GET ``/api/public/calendar/event/<token>.ics`` — single-event ``.ics`` download."""
    event_id = verify_event_ics_token(token)
    if event_id is None:
        return HttpResponse(status=404)

    event = (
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
        )
        .filter(
            Q(request__isnull=True) | Q(request__deleted_at__isnull=True),
            pk=event_id,
        )
        .first()
    )
    if event is None:
        return HttpResponse(status=404)

    tenant_name = (getattr(getattr(event, "tenant", None), "name", None) or "").strip()
    cal_name = f"{tenant_name} — Spark Shift" if tenant_name else "Spark Shift"
    ics_text = build_ics_calendar(cal_name, [event])
    resp = HttpResponse(ics_text, content_type="text/calendar; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="spark-shift-{event.id}.ics"'
    resp["Cache-Control"] = "private, max-age=300"
    resp["X-Robots-Tag"] = "noindex, nofollow"
    return resp


__all__ = [
    "EVENT_TOKEN_SALT",
    "FEED_TOKEN_SALT",
    "ICAL_TOKEN_VERSION_KEY",
    "SCOPE_BA",
    "SCOPE_TENANT",
    "build_ba_feed_queryset",
    "build_calendar_feed_urls",
    "build_event_ics_url",
    "build_ics_calendar",
    "build_tenant_feed_queryset",
    "calendar_feed_view",
    "event_ics_view",
    "get_user_ical_token_version",
    "make_calendar_feed_token",
    "make_event_ics_token",
    "public_api_base_url",
    "rotate_user_ical_token_version",
    "user_authorized_for_tenant_feed",
    "user_can_access_event_ics",
    "verify_calendar_feed_token",
    "verify_event_ics_token",
]
