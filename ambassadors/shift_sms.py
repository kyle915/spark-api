"""Shift texts to ambassadors, sent from Ignite's Quo number.

Three texts, each sent at most once per ambassador per event:

* ``pre_shift``     — the shift starts within two hours. Carries the brand's
  check-in link, which is where they clock in, clock out and file the recap.
* ``recap_due``     — 30 minutes after they clocked out (or after the event
  ended, when they never clocked out) with no recap filed.
* ``recap_morning`` — the recap is still missing the next morning.

Neither recap text goes out for a walk-in shift (no request, no approved
booking) that was clocked in and out in under ``SHIFT_SMS_MIN_SHIFT_MINUTES``
— see ``_is_short_walk_in``.

Who is on a shift comes from Spark's own data: an approved booking for the
pre-shift text, a real clock-in for the recap texts — so a walk-up who
clocked in from a link gets the recap reminders even though nobody booked
them. The brand, and therefore the link, comes from the event.

A shift that moves to a later time gets a new pre-shift text.

Nothing is sent unless ``SHIFT_SMS_ENABLED`` is on and Quo is configured;
``dry_run`` reports who would be texted, and what, without sending or
recording anything. Every send is reserved in ``ShiftSms`` first, so
overlapping cron runs cannot double-text.

A send that fails for a reason that looks temporary (Quo unreachable, a 5xx
or a 429) is tried again on a later run, up to ``MAX_SEND_ATTEMPTS`` in all,
and only while the text is still due. After a 5xx the person may have the text
all the same, so a later run first looks for it in Quo. Anything else — a 4xx
such as a rejected number or no credits, or a timeout where Quo may already
have taken the message — is final, and staff are told.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import json
import logging
import operator
import re
import urllib.error
import urllib.parse
import urllib.request
from functools import reduce
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError
from django.db.models import F, Q
from django.utils import timezone

# Shared with the reminder emails and the no-show nudge so every BA message
# agrees on what a cancelled or deleted demo is.
from events.cancelled import live_event_q as _live_event_q
from events.cancelled import not_cancelled_q as _not_cancelled_q

logger = logging.getLogger(__name__)

PRE_SHIFT_LEAD = timedelta(hours=2)
RECAP_GRACE = timedelta(minutes=30)
# Past this, the 30-minute text would no longer be "just after the shift";
# the next-morning text covers it instead.
RECAP_DUE_MAX_AGE = timedelta(hours=12)
RECAP_MORNING_MAX_AGE = timedelta(hours=48)
MORNING_HOURS = range(9, 18)
# With TEXT_QUIET_HOURS_ENABLED: 8 AM to 9 PM where the shift is.
TEXT_HOURS = range(8, 21)
# Only used to decide "is it morning there" when an event has neither a time
# zone nor a state.
_FALLBACK_TZ = "America/Chicago"

_OPT_OUT = "Reply STOP to opt out."

_USER_AGENT = "shift-texts/1.0"

# First try plus retries, for one (kind, ambassador, event).
MAX_SEND_ATTEMPTS = 3
# How long after the first try the second and third may go, so that a short
# outage does not use them all up. A run can start a little early or late.
RETRY_AFTER = (timedelta(minutes=9), timedelta(minutes=39))


class QuoSendError(RuntimeError):
    """Quo answered with an HTTP error. ``status`` is the HTTP status code."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


def is_transient_send_error(exc: BaseException) -> bool:
    """Worth trying again later? Only when the provider did not take the
    message: it could not be reached at all, it was overloaded (5xx), or it
    asked us to slow down (429).

    Any other 4xx is Quo saying no to this message. A timeout, or a
    connection that dropped while we waited for the answer, is NOT retried:
    Quo may already have accepted the text, and sending it again would text
    the same person twice. An error we do not recognise is final too —
    never re-text on a guess."""
    if isinstance(exc, QuoSendError):
        return exc.status == 429 or (exc.status is not None and 500 <= exc.status < 600)
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    if isinstance(exc, urllib.error.URLError):
        # urllib wraps failures to CONNECT (refused, DNS, unreachable) in
        # URLError — nothing was sent. A connect timeout is the exception.
        return not isinstance(exc.reason, TimeoutError)
    return False


def text_may_have_gone_out(exc: BaseException) -> bool:
    """True when Quo was given the text and never answered, or answered with a
    server error, so the person may have it. False when Quo said no, or was
    never reached.

    Shift texts are tried again after a server error all the same
    (``is_transient_send_error``), once ``quo_has_text`` says it is not there."""
    if isinstance(exc, (QuoSendError, urllib.error.HTTPError)):
        status = exc.status if isinstance(exc, QuoSendError) else exc.code
        return status is not None and status >= 500
    return not is_transient_send_error(exc)


def normalize_us_phone(raw: str | None) -> str | None:
    """E.164 for a US/Canada number, or None when it is not one."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10 or digits[0] in "01":
        return None
    return f"+1{digits}"


def sms_configured() -> bool:
    return bool(
        getattr(settings, "SHIFT_SMS_ENABLED", False)
        and (getattr(settings, "QUO_API_KEY", "") or "").strip()
        and (getattr(settings, "QUO_FROM_NUMBER", "") or "").strip()
    )


def send_quo_sms(*, to: str, body: str) -> str:
    """Send one text through Quo. Returns Quo's message id.

    ``setInboxStatus: done`` files the conversation under Done, so automated
    texts do not pile up as open threads in the team's shared inbox. A reply
    reopens it like any other conversation.
    """
    base = (getattr(settings, "QUO_API_BASE_URL", "") or "https://api.quo.com").rstrip("/")
    payload = json.dumps(
        {
            "content": body,
            "from": settings.QUO_FROM_NUMBER.strip(),
            "to": [to],
            "setInboxStatus": "done",
        }
    ).encode()
    request = urllib.request.Request(
        f"{base}/v1/messages",
        data=payload,
        method="POST",
        headers={
            "Authorization": settings.QUO_API_KEY.strip(),
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Quo's firewall rejects Python's default client name with
            # "403 error code: 1010" before the request reaches the API.
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise QuoSendError(f"Quo returned {exc.code}: {detail}", status=exc.code) from exc
    return str((data.get("data") or {}).get("id") or "")


# ─── Opt-out (STOP) ─────────────────────────────────────────────────
#
# Every text says "Reply STOP to opt out", so a STOP reply must stop the
# texts. Before texting a number we read that conversation in Quo: the most
# recent opt-out or opt-in keyword the person sent wins. Quo also rejects a
# send to someone it has recorded as opted out ("User Opted Out", 400); that
# answer is recorded too. If the conversation can't be read, the text is not
# sent this run (it is tried again on the next one) — never sent on a guess.

_STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout"}
_START_WORDS = {"start", "unstop", "subscribe"}
_from_number_id_cache: dict[str, str] = {}
# Of one conversation, 100 messages each. A text a day for more than five years.
MAX_PAGES = 20


def _quo_get(path: str, query: list[tuple[str, str]]) -> dict:
    base = (getattr(settings, "QUO_API_BASE_URL", "") or "https://api.quo.com").rstrip("/")
    qs = urllib.parse.urlencode(query)
    request = urllib.request.Request(
        f"{base}{path}{'?' + qs if qs else ''}",
        method="GET",
        headers={
            "Authorization": settings.QUO_API_KEY.strip(),
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise QuoSendError(f"Quo returned {exc.code}: {detail}", status=exc.code) from exc


def _from_number_id() -> str:
    """Quo's id (PN…) for QUO_FROM_NUMBER, looked up once per process."""
    number = settings.QUO_FROM_NUMBER.strip()
    if number not in _from_number_id_cache:
        rows = (_quo_get("/v1/phone-numbers", []).get("data")) or []
        match = next((r for r in rows if r.get("number") == number), None)
        if not match or not match.get("id"):
            raise QuoSendError(f"QUO_FROM_NUMBER {number} is not a number in this Quo workspace")
        _from_number_id_cache[number] = str(match["id"])
    return _from_number_id_cache[number]


def keyword_of(text: str | None) -> str | None:
    """"stop" / "start" when a reply is an opt-out / opt-in keyword. The
    whole reply must be the keyword ("Cancel" — but not "cancel my shift"),
    except STOP / UNSUBSCRIBE, which also count at the start of a reply
    ("stop texting me")."""
    words = re.sub(r"[^a-z ]", "", (text or "").lower()).split()
    if not words:
        return None
    whole = "".join(words)
    if whole in _STOP_WORDS or words[0] in {"stop", "stopall", "unsubscribe"}:
        return "stop"
    if whole in _START_WORDS:
        return "start"
    return None


def opted_out_in_replies(messages: list[dict]) -> bool:
    """True when the person's latest keyword reply is an opt-out."""
    incoming = [m for m in messages if m.get("direction") == "incoming"]
    incoming.sort(key=lambda m: m.get("createdAt") or "", reverse=True)
    for m in incoming:
        kw = keyword_of(m.get("text"))
        if kw:
            return kw == "stop"
    return False


def _conversation(to: str, since: datetime | None = None) -> list[dict]:
    """Every message between us and ``to`` (from ``since`` on). Quo gives 100 at
    a time and does not say whether the newest come first, so all are read. The
    end is a page without a token, or one with nothing new on it.
    Raises when Quo can't be read to the end."""
    query = [("phoneNumberId", _from_number_id()), ("participants", to), ("maxResults", "100")]
    if since is not None:
        query.append(("createdAfter", since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")))
    messages: list[dict] = []
    seen: set[str] = set()
    page: list[tuple[str, str]] = []
    for _ in range(MAX_PAGES):
        data = _quo_get("/v1/messages", query + page)
        named = {str(m.get("id") or m): m for m in data.get("data") or []}
        new = [m for name, m in named.items() if name not in seen]
        messages += new
        seen.update(named)
        if not new or not data.get("nextPageToken"):
            return messages
        page = [("pageToken", str(data["nextPageToken"]))]
    # In the log for staff: the text is held, and will be on every later run.
    logger.error("A Quo conversation has no end after %s pages, so a text is held.", MAX_PAGES)
    raise QuoSendError(f"More than {MAX_PAGES} pages of messages in one Quo conversation")


def quo_says_opted_out(to: str) -> bool:
    """Read the conversation with ``to`` in Quo and look for STOP. Raises
    when Quo can't be read (the caller then holds the text)."""
    return opted_out_in_replies(_conversation(to))


def quo_has_text(to: str, body: str, since) -> bool:
    """Did we already send ``to`` this exact text? Quo sometimes takes a text and
    still answers with a server error. Raises when Quo can't be read."""
    from django.utils.dateparse import parse_datetime

    # Their clock and ours differ a little.
    since = since - timedelta(minutes=2)
    for message in _conversation(to, since):
        sent = parse_datetime(str(message.get("createdAt") or ""))
        if (
            message.get("direction") == "outgoing"
            and (message.get("text") or "").strip() == body.strip()
            and sent is not None
            and sent >= since
        ):
            return True
    return False


def is_opt_out_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, QuoSendError) and ("opted out" in text or "0201400" in text)


def _record_opt_out(ambassador) -> None:
    """Remember a STOP so no later run texts this person."""
    from ambassadors.models import Ambassador

    Ambassador.objects.filter(id=ambassador.id).update(sms_opt_out=True)
    ambassador.sms_opt_out = True


def _venue(event) -> str:
    """The place, without the date prefix and type suffix of generated names
    ("10/30/2026 - Hollywood Bowl · Event Activation" → "Hollywood Bowl")."""
    name = (getattr(event, "name", None) or "").strip()
    name = re.sub(r"^\d{1,2}/\d{1,2}(/\d{2,4})?\s*-\s*", "", name)
    name = name.split(" · ")[0].strip()
    return _shorten(name or "your shift", 60)


def _shorten(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters at a word, never mid-word, and
    never leaving a bracket open ("… 80027 (King So" → "… 80027")."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    opened = cut.rfind("(")
    if opened != -1 and ")" not in cut[opened:]:
        cut = cut[:opened]
    return cut.rstrip(" ,;:-–·(") or text[:limit]


def _first_name(ambassador) -> str:
    user = getattr(ambassador, "user", None)
    return ((getattr(user, "first_name", "") or "").strip().split(" ")[0]) or "there"


def _event_zone(event) -> ZoneInfo | None:
    from utils.tz import resolve_zoneinfo

    return resolve_zoneinfo(getattr(event, "timezone", None))


def _day_or_night_zone(event) -> ZoneInfo | None:
    """The zone that says whether it is day or night at the event, if known.

    A walk-in shift has a state and no time zone. Its state's main zone is
    close enough to keep a text out of the night, but not to print an hour:
    ``message_for`` asks ``_event_zone``.
    """
    from utils.tz import iana_for_us_state

    if zone := _event_zone(event):
        return zone
    state = (getattr(getattr(event, "state", None), "code", None) or "").strip().upper()
    # Most of Kentucky is on Eastern time; the shared table has it as Central.
    name = "America/New_York" if state == "KY" else iana_for_us_state(state)
    return ZoneInfo(name) if name else None


def quiet_now(event, now) -> bool:
    """9 PM to 8 AM where the event is: a message that can wait should.
    When nothing says where that is, it has to be day on both coasts.
    Never, unless TEXT_QUIET_HOURS_ENABLED."""
    if not getattr(settings, "TEXT_QUIET_HOURS_ENABLED", False):
        return False
    zone = _day_or_night_zone(event)
    zones = [zone] if zone else [ZoneInfo("America/New_York"), ZoneInfo("America/Los_Angeles")]
    return any(now.astimezone(each).hour not in TEXT_HOURS for each in zones)


def _clock(dt, zone: ZoneInfo) -> str:
    local = dt.astimezone(zone)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour} {suffix}" if local.minute == 0 else f"{hour}:{local.minute:02d} {suffix}"


def _clock_state_from_fact(fact: dict | None) -> dict:
    """Convert one ``clock_facts`` entry to the ``clock_state`` dict shape."""
    if not fact:
        return {"state": "not_started", "clockInAt": None, "clockOutAt": None}
    latest_kind = fact.get("latest_kind") or ""
    if latest_kind == "clock_in":
        state = "clocked_in"
    elif latest_kind == "clock_out":
        state = "clocked_out"
    else:
        state = "not_started"
    first_in = fact.get("first_in")
    last_out = fact.get("last_out")
    return {
        "state": state,
        "clockInAt": first_in.isoformat() if first_in is not None else None,
        "clockOutAt": last_out.isoformat() if last_out is not None else None,
    }


def _filed_recap_pairs(
    event_ids: set[int], ambassador_ids: set[int]
) -> set[tuple[int, int]]:
    """Batch-preload ``(ambassador_id, event_id)`` pairs with a filed recap (2 queries)."""
    if not event_ids or not ambassador_ids:
        return set()
    from recaps.filed import custom_filed_q, legacy_filed_q
    from recaps.models import CustomRecap, Recap

    filed: set[tuple[int, int]] = set(
        CustomRecap.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=ambassador_ids,
        )
        .filter(custom_filed_q())
        .values_list("ambassador_id", "event_id")
    )
    filed |= set(
        Recap.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=ambassador_ids,
        )
        .filter(legacy_filed_q())
        .values_list("ambassador_id", "event_id")
    )
    return filed


def _dismissed_recap_sets(
    event_ids: set[int], events_by_id: dict[int, object]
) -> tuple[set[int], set[tuple[int, int]]]:
    """Batch-preload dismissed event IDs + ``(ambassador_id, event_id)`` pairs (1 query)."""
    from recaps.dismissals import active_dismissals

    dismissed_events: set[int] = {
        eid
        for eid, ev in events_by_id.items()
        if getattr(getattr(ev, "tenant", None), "checkin_timesheet_only", False)
    }
    dismissed_pairs: set[tuple[int, int]] = set()
    if not event_ids:
        return dismissed_events, dismissed_pairs
    for d_event_id, d_amb_id in (
        active_dismissals()
        .filter(event_id__in=event_ids)
        .values_list("event_id", "ambassador_id")
    ):
        if d_amb_id is None:
            dismissed_events.add(d_event_id)
        else:
            dismissed_pairs.add((d_amb_id, d_event_id))
    return dismissed_events, dismissed_pairs


def _preload_training_urls_for_pre_shift(
    candidates: list[tuple[str, object, object]], *, now=None
) -> dict[tuple[int, int], str]:
    """Batch-preload ``(tenant_id, ambassador_id) -> training_url`` for pre-shift SMS.

    Returns ``""`` when no brand quiz check link is needed (no hub, no active quiz,
    or BA is already validly certified) and the public training URL otherwise.
    Runs in at most 3 queries regardless of candidate count.
    """
    from ambassadors.checkin_web import is_unbranded_photos_only_checkin
    from ambassadors.models import ShiftSms

    targets: list[tuple[int, object]] = []
    seen_keys: set[tuple[int, int]] = set()
    for kind, ambassador, event in candidates:
        if kind != ShiftSms.KIND_PRE_SHIFT:
            continue
        tenant = getattr(event, "tenant", None)
        tenant_id = getattr(event, "tenant_id", None)
        amb_id = getattr(ambassador, "id", None)
        if not tenant_id or not amb_id or is_unbranded_photos_only_checkin(tenant):
            continue
        key = (int(tenant_id), int(amb_id))
        if key not in seen_keys:
            seen_keys.add(key)
            targets.append((int(tenant_id), ambassador))

    result: dict[tuple[int, int], str] = {key: "" for key in seen_keys}
    if not targets:
        return result

    try:
        from academy.models import (
            BrandCertification,
            TrainingHub,
            TrainingQuizQuestion,
        )
        from academy.readiness import (
            _cert_is_valid_for_hub,
            normalize_email,
            normalize_phone_digits,
            public_training_url_for_code,
        )

        ref_now = now or timezone.now()
        tenant_ids = {tid for tid, _ in targets}
        hub_by_tenant: dict[int, TrainingHub] = {}
        for hub in TrainingHub.objects.filter(
            tenant_id__in=tenant_ids, is_active=True
        ).order_by("tenant_id", "id"):
            hub_by_tenant.setdefault(int(hub.tenant_id), hub)
        if not hub_by_tenant:
            return result

        quiz_hub_ids = set(
            TrainingQuizQuestion.objects.filter(
                hub_id__in=[h.id for h in hub_by_tenant.values()],
                is_active=True,
            ).values_list("hub_id", flat=True)
        )
        quiz_tenants = {
            tid: hub for tid, hub in hub_by_tenant.items() if hub.id in quiz_hub_ids
        }
        if not quiz_tenants:
            return result

        scoped_targets = [
            (tid, amb) for tid, amb in targets if tid in quiz_tenants
        ]
        amb_ids: set[int] = set()
        emails: set[str] = set()
        phones: set[str] = set()
        target_identities: list[tuple[int, int, str, str]] = []
        for tid, amb in scoped_targets:
            aid = int(amb.id)
            clean_email = normalize_email(
                getattr(getattr(amb, "user", None), "email", "")
            )
            digits = normalize_phone_digits(getattr(amb, "phone", ""))
            amb_ids.add(aid)
            if clean_email:
                emails.add(clean_email)
            if digits:
                phones.add(digits)
            target_identities.append((tid, aid, clean_email, digits))

        identity_parts: list[Q] = []
        if amb_ids:
            identity_parts.append(Q(ambassador_id__in=amb_ids))
        for em in sorted(emails):
            identity_parts.append(Q(ba_email__iexact=em))
        if phones:
            identity_parts.append(Q(ba_phone__in=phones))

        by_amb_id: dict[tuple[int, int], tuple[int, BrandCertification]] = {}
        by_email: dict[tuple[int, str], tuple[int, BrandCertification]] = {}
        by_phone: dict[tuple[int, str], tuple[int, BrandCertification]] = {}
        if identity_parts:
            identity_q = reduce(operator.or_, identity_parts)
            certs = (
                BrandCertification.objects.filter(
                    tenant_id__in=list(quiz_tenants.keys()),
                    revoked_at__isnull=True,
                )
                .filter(identity_q)
                .order_by("-quiz_version", "-certified_at", "-id")
                .only(
                    "id",
                    "tenant_id",
                    "ambassador_id",
                    "ba_email",
                    "ba_phone",
                    "quiz_version",
                    "certified_at",
                    "expires_at",
                    "revoked_at",
                )
            )
            for rank, cert in enumerate(certs):
                ctid = int(cert.tenant_id)
                if cert.ambassador_id:
                    by_amb_id.setdefault((ctid, int(cert.ambassador_id)), (rank, cert))
                c_email = normalize_email(getattr(cert, "ba_email", ""))
                if c_email:
                    by_email.setdefault((ctid, c_email), (rank, cert))
                c_phone = normalize_phone_digits(getattr(cert, "ba_phone", ""))
                if c_phone:
                    by_phone.setdefault((ctid, c_phone), (rank, cert))

        url_by_tenant = {
            tid: public_training_url_for_code(hub.code)
            for tid, hub in quiz_tenants.items()
        }
        for tid, aid, clean_email, digits in target_identities:
            matched: list[tuple[int, BrandCertification]] = []
            hit = by_amb_id.get((tid, aid))
            if hit is not None:
                matched.append(hit)
            if clean_email:
                hit = by_email.get((tid, clean_email))
                if hit is not None:
                    matched.append(hit)
            if digits:
                hit = by_phone.get((tid, digits))
                if hit is not None:
                    matched.append(hit)
            best_cert = min(matched, key=lambda item: item[0])[1] if matched else None
            certified, _needs_recert = _cert_is_valid_for_hub(
                best_cert, quiz_tenants[tid], ref_now
            )
            if not certified and url_by_tenant.get(tid):
                result[(tid, aid)] = url_by_tenant[tid]
    except Exception:  # noqa: BLE001 — SMS still goes out without check link
        logger.debug("shift sms: batched training url preload skipped", exc_info=True)
    return result


def message_for(
    *,
    kind: str,
    ambassador,
    event,
    url: str,
    training_url: str | None = None,
) -> str:
    from ambassadors.checkin_web import (
        is_unbranded_photos_only_checkin,
        scrub_unbranded_checkin_text,
    )
    from ambassadors.models import ShiftSms

    first = _first_name(ambassador)
    tenant = getattr(event, "tenant", None)
    unbranded_photos = is_unbranded_photos_only_checkin(tenant)
    brand = "" if unbranded_photos else (getattr(tenant, "name", "") or "your").strip()
    venue = _venue(event)
    if unbranded_photos:
        venue = scrub_unbranded_checkin_text(venue) or "your location"
    if kind == ShiftSms.KIND_PRE_SHIFT:
        zone = _event_zone(event)
        start = getattr(event, "start_time", None)
        # Without a time zone the hour would be a guess, so don't print one.
        when = f"starts at {_clock(start, zone)}" if zone and start else "starts soon"
        if unbranded_photos:
            return (
                f"Ignite: Hi {first}, your shift at {venue} {when}. "
                f"Clock in, clock out, and add your photos here: {url} {_OPT_OUT}"
            )
        training_bit = ""
        if training_url is not None:
            if training_url:
                training_bit = f" Brand check: {training_url}"
        else:
            try:
                tenant_id = getattr(event, "tenant_id", None)
                if tenant_id:
                    from academy.readiness import cert_status_for_ba

                    st = cert_status_for_ba(tenant_id, ambassador=ambassador)
                    if (
                        st.get("hasQuiz")
                        and not st.get("certified")
                        and st.get("trainingUrl")
                    ):
                        training_bit = f" Brand check: {st['trainingUrl']}"
            except Exception:  # noqa: BLE001 — SMS still goes out without check link
                training_bit = ""
        return (
            f"Ignite: Hi {first}, your {brand} shift at {venue} {when}. "
            f"Clock in and out and file your recap here: {url}{training_bit} {_OPT_OUT}"
        )
    if unbranded_photos:
        return (
            f"Ignite: Hi {first}, thanks for working at {venue}. "
            f"Add your shift photos here: {url} {_OPT_OUT}"
        )
    if kind == ShiftSms.KIND_RECAP_DUE:
        return (
            f"Ignite: Hi {first}, thanks for working {brand} at {venue}. "
            f"Your recap isn't in yet. File it here: {url} {_OPT_OUT}"
        )
    return (
        f"Ignite: Hi {first}, your {brand} recap for {venue} is still "
        f"missing. Please file it today: {url} {_OPT_OUT}"
    )


def events_from():
    """Events starting before this are never texted about (None = no floor)."""
    from django.utils.dateparse import parse_datetime

    raw = (getattr(settings, "SHIFT_SMS_EVENTS_FROM", "") or "").strip()
    floor = parse_datetime(raw) if raw else None
    if floor is not None and timezone.is_naive(floor):
        floor = timezone.make_aware(floor)
    return floor


def _pre_shift_candidates(now):
    from ambassadors.attendance_hours import clock_facts
    from ambassadors.models import AmbassadorEvent, ShiftSms

    rosters = list(
        AmbassadorEvent.objects.select_related(
            "event", "event__tenant", "event__timezone", "ambassador", "ambassador__user"
        )
        .filter(
            _live_event_q(),
            _not_cancelled_q(),
            is_approved=True,
            event__start_time__gt=now,
            event__start_time__lte=now + PRE_SHIFT_LEAD,
        )
        .order_by("event__start_time")
    )
    if not rosters:
        return
    event_ids = {r.event_id for r in rosters if r.event_id is not None}
    facts = clock_facts(event_ids)
    floor = events_from()
    for roster in rosters:
        if floor is not None and roster.event.start_time < floor:
            continue
        state = _clock_state_from_fact(
            facts.get((roster.event_id, roster.ambassador_id))
        )
        if state.get("state") != "not_started":
            continue  # already there
        yield ShiftSms.KIND_PRE_SHIFT, roster.ambassador, roster.event


def _min_shift() -> timedelta | None:
    minutes = int(getattr(settings, "SHIFT_SMS_MIN_SHIFT_MINUTES", 0) or 0)
    return timedelta(minutes=minutes) if minutes > 0 else None


def _is_short_walk_in(
    state: dict,
    *,
    event,
    ambassador_id,
    approved_pairs: set[tuple[int, int]] | None = None,
) -> bool:
    """A walk-in shift clocked in and out in under SHIFT_SMS_MIN_SHIFT_MINUTES.

    Walk-in means the event has no request behind it and this ambassador has
    no approved booking on it, so nobody planned the shift: it exists only
    because someone opened the check-in link. A few minutes on the clock
    there is almost always a mistake (the wrong day, a test), and a recap
    text for it is noise. Booked or requested shifts are real however short
    they were, so they still get the texts. A shift still on the clock is
    never "short" — it hasn't ended.
    """
    minimum = _min_shift()
    if minimum is None or getattr(event, "request_id", None) is not None:
        return False
    if state.get("state") != "clocked_out":
        return False
    from django.utils.dateparse import parse_datetime

    started = parse_datetime(state["clockInAt"]) if state.get("clockInAt") else None
    ended = parse_datetime(state["clockOutAt"]) if state.get("clockOutAt") else None
    if started is None or ended is None or ended - started >= minimum:
        return False
    if approved_pairs is not None:
        return (ambassador_id, event.id) not in approved_pairs
    from ambassadors.models import AmbassadorEvent

    booked = AmbassadorEvent.objects.filter(
        ambassador_id=ambassador_id, event_id=event.id, is_approved=True
    ).exists()
    return not booked


def _recap_candidates(now):
    """(kind, ambassador, event) for everyone who clocked in, has finished,
    and has no recap on file."""
    from django.utils.dateparse import parse_datetime

    from ambassadors.attendance_hours import clock_facts
    from ambassadors.checkin_web import is_unbranded_photos_only_checkin
    from ambassadors.models import Ambassador, AmbassadorEvent, Attendance, ShiftSms
    from events.models import Event

    pairs = list(
        Attendance.objects.filter(
            _live_event_q(),
            _not_cancelled_q(),
            source__name="clock_in",
            clock_time__gte=now - RECAP_MORNING_MAX_AGE - timedelta(hours=12),
            ambassador__isnull=False,
            event__isnull=False,
        )
        .values_list("ambassador_id", "event_id")
        .distinct()
    )
    if not pairs:
        return
    event_ids = {event_id for _, event_id in pairs}
    ambassador_ids = {ambassador_id for ambassador_id, _ in pairs}
    events = {
        e.id: e
        for e in Event.objects.select_related("tenant", "timezone", "state").filter(
            id__in=event_ids
        )
    }
    ambassadors = {
        a.id: a
        for a in Ambassador.objects.select_related("user").filter(
            id__in=ambassador_ids
        )
    }

    # O(1) batched preloads across all candidate pairs (zero per-shift queries).
    facts = clock_facts(event_ids)
    approved_pairs: set[tuple[int, int]] = set(
        AmbassadorEvent.objects.filter(
            event_id__in=event_ids,
            ambassador_id__in=ambassador_ids,
            is_approved=True,
        ).values_list("ambassador_id", "event_id")
    )
    filed_pairs = _filed_recap_pairs(event_ids, ambassador_ids)
    dismissed_events, dismissed_pairs = _dismissed_recap_sets(event_ids, events)

    floor = events_from()
    for ambassador_id, event_id in pairs:
        event = events.get(event_id)
        ambassador = ambassadors.get(ambassador_id)
        if event is None or ambassador is None:
            continue
        if is_unbranded_photos_only_checkin(getattr(event, "tenant", None)):
            continue
        state = _clock_state_from_fact(facts.get((event_id, ambassador_id)))
        if floor is not None:
            # A walk-up event may carry no start time: its first clock-in is
            # when it began.
            began = getattr(event, "start_time", None) or (
                parse_datetime(state["clockInAt"]) if state.get("clockInAt") else None
            )
            if began is None or began < floor:
                continue
        if state.get("state") == "clocked_out" and state.get("clockOutAt"):
            finished = parse_datetime(state["clockOutAt"])
        else:
            # Still on the clock: only "finished" once the event itself ended.
            finished = getattr(event, "end_time", None)
            if finished is None or finished > now:
                continue
        if finished is None or finished > now - RECAP_GRACE:
            continue
        if _is_short_walk_in(
            state,
            event=event,
            ambassador_id=ambassador_id,
            approved_pairs=approved_pairs,
        ):
            continue
        age = now - finished
        zone = _day_or_night_zone(event) or ZoneInfo(_FALLBACK_TZ)
        local_now = now.astimezone(zone)
        next_day = local_now.date() > finished.astimezone(zone).date()
        # With quiet hours, a shift that ended late gets the morning text only.
        quiet = quiet_now(event, now)
        too_late = quiet or (
            next_day and getattr(settings, "TEXT_QUIET_HOURS_ENABLED", False)
        )
        if age <= RECAP_DUE_MAX_AGE and not too_late:
            kind = ShiftSms.KIND_RECAP_DUE
        elif age <= RECAP_MORNING_MAX_AGE:
            if local_now.hour not in MORNING_HOURS or not next_day or quiet:
                continue
            kind = ShiftSms.KIND_RECAP_MORNING
        else:
            continue
        if (ambassador_id, event_id) in filed_pairs:
            continue
        # Staff said no recap is owed for this shift: no text, either kind.
        if event_id in dismissed_events or (ambassador_id, event_id) in dismissed_pairs:
            continue
        yield kind, ambassador, event


def unchanged(row, *fields: str):
    """The row as this run read it: empty once another run has changed it."""
    from ambassadors.models import ShiftSms

    return ShiftSms.objects.filter(id=row.id, **{name: getattr(row, name) for name in fields})


def send_shift_sms(
    *,
    now=None,
    dry_run: bool = False,
    send=None,
    opted_out=None,
    has_text=None,
) -> dict:
    """Send every shift text that is due. Returns counts and, for a dry run,
    one line per text that would go out (first name and last four digits
    only — the log is read by people)."""
    from ambassadors.draft_reminders import standing_checkin_url
    from ambassadors.models import ShiftSms
    from digest.cron_views import cron_advisory_lock

    now = now or timezone.now()
    send = send or send_quo_sms
    opted_out = opted_out or quo_says_opted_out
    has_text = has_text or quo_has_text
    counts = {
        "sent": 0,
        "would_send": 0,
        "already_sent": 0,
        "skipped_opt_out": 0,
        "skipped_no_phone": 0,
        "skipped_no_link": 0,
        # Quo's conversation couldn't be read, so STOP couldn't be ruled out.
        "held_opt_out_unknown": 0,
        "failed": 0,
        # Of ``failed``: temporary failures a later run will try again.
        "will_retry": 0,
        # Failed a few minutes ago, so not tried again yet.
        "waiting_to_retry": 0,
    }
    preview: list[str] = []
    live = sms_configured()
    if not dry_run and not live:
        return {**counts, "enabled": False, "preview": preview}

    lock_ctx = (
        nullcontext(True)
        if dry_run
        else cron_advisory_lock("shift_sms_dispatch")
    )
    with lock_ctx as acquired:
        if not acquired:
            return {
                **counts,
                "enabled": live,
                "preview": preview,
                "locked": True,
                "skipped_reason": "locked",
            }

        candidates = [*_pre_shift_candidates(now), *_recap_candidates(now)]

        # Batch-preload existing ShiftSms rows + pre-shift BA training URLs.
        existing_by_key: dict[tuple[str, int, int], ShiftSms] = {}
        if candidates:
            cand_kinds = {kind for kind, _, _ in candidates}
            cand_amb_ids = {amb.id for _, amb, _ in candidates}
            cand_event_ids = {ev.id for _, _, ev in candidates}
            for row in ShiftSms.objects.filter(
                kind__in=cand_kinds,
                ambassador_id__in=cand_amb_ids,
                event_id__in=cand_event_ids,
            ).order_by("id"):
                existing_by_key.setdefault(
                    (row.kind, row.ambassador_id, row.event_id), row
                )

        training_urls = _preload_training_urls_for_pre_shift(candidates, now=now)
        # Per-run memoization of Quo opt-out lookups keyed by normalized E.164 phone.
        opt_out_cache: dict[str, bool] = {}
        opt_out_failed_phones: set[str] = set()
        recorded_opt_out_ids: set[int] = set()
        given_up = 0

        for kind, ambassador, event in candidates:
            key = (kind, ambassador.id, event.id)
            existing = existing_by_key.get(key)
            # Only a send that failed for a temporary reason, with attempts left,
            # is picked up again. Sent, pending and finally-failed rows are done.
            retry_row = (
                existing
                if existing is not None
                and existing.status == ShiftSms.STATUS_RETRY
                and existing.attempts < MAX_SEND_ATTEMPTS
                else None
            )
            # A shift that moved later gets a new reminder: the text we sent was
            # for the old time. One row holds both, so it starts over.
            moved_row = (
                existing
                if existing is not None
                and kind == ShiftSms.KIND_PRE_SHIFT
                and existing.created_at < event.start_time - PRE_SHIFT_LEAD
                else None
            )
            if moved_row is not None:
                retry_row = None
            elif existing is not None and retry_row is None:
                counts["already_sent"] += 1
                continue
            if (
                retry_row is not None
                and now - retry_row.created_at < RETRY_AFTER[retry_row.attempts - 1]
            ):
                counts["waiting_to_retry"] += 1
                continue
            if (
                getattr(ambassador, "sms_opt_out", False)
                or ambassador.id in recorded_opt_out_ids
            ):
                counts["skipped_opt_out"] += 1
                continue
            to = normalize_us_phone(getattr(ambassador, "phone", None))
            if not to:
                counts["skipped_no_phone"] += 1
                continue
            url = standing_checkin_url(event)
            if not url:
                counts["skipped_no_link"] += 1
                continue
            preloaded_training_url = (
                training_urls.get((int(event.tenant_id), int(ambassador.id)), "")
                if kind == ShiftSms.KIND_PRE_SHIFT and getattr(event, "tenant_id", None)
                else ""
            )
            body = message_for(
                kind=kind,
                ambassador=ambassador,
                event=event,
                url=url,
                training_url=preloaded_training_url,
            )

            if dry_run:
                counts["would_send"] += 1
                preview.append(
                    f"{kind} → {_first_name(ambassador)} (…{to[-4:]}): {body}"
                )
                continue

            if to in opt_out_failed_phones:
                counts["held_opt_out_unknown"] += 1
                continue
            if to in opt_out_cache:
                stopped = opt_out_cache[to]
            else:
                try:
                    stopped = bool(opted_out(to))
                except Exception:  # noqa: BLE001 — hold the text, try next run
                    logger.warning(
                        "shift sms: could not read Quo replies for event=%s",
                        event.id,
                        exc_info=True,
                    )
                    opt_out_failed_phones.add(to)
                    counts["held_opt_out_unknown"] += 1
                    continue
                opt_out_cache[to] = stopped
            if stopped:
                if ambassador.id not in recorded_opt_out_ids:
                    _record_opt_out(ambassador)
                    recorded_opt_out_ids.add(ambassador.id)
                counts["skipped_opt_out"] += 1
                continue

            if retry_row is not None:
                # The first try may have arrived although Quo said it failed.
                try:
                    arrived = has_text(to, retry_row.body, retry_row.created_at)
                except Exception:  # noqa: BLE001 — hold the text, try next run
                    logger.warning(
                        "shift sms: could not look for an earlier text for event=%s",
                        event.id,
                        exc_info=True,
                    )
                    counts["held_opt_out_unknown"] += 1
                    continue
                if arrived:
                    unchanged(retry_row, "status").update(
                        status=ShiftSms.STATUS_SENT, error="", sent_at=retry_row.created_at
                    )
                    counts["already_sent"] += 1
                    continue

            if retry_row is not None:
                # Claim the retry atomically: the row goes back to pending with
                # one more attempt counted, and only if no other run got there
                # first — so an overlapping run cannot send it a second time.
                claimed = unchanged(retry_row, "status", "attempts").update(
                    status=ShiftSms.STATUS_PENDING,
                    attempts=F("attempts") + 1,
                    to_number=to,
                    body=body,
                )
                if not claimed:
                    counts["already_sent"] += 1
                    continue
                row = retry_row
                attempts = retry_row.attempts + 1
                row.status = ShiftSms.STATUS_PENDING
                row.attempts = attempts
            elif moved_row is not None:
                claimed = unchanged(moved_row, "created_at").update(
                    status=ShiftSms.STATUS_PENDING,
                    attempts=1,
                    created_at=now,
                    sent_at=None,
                    provider_id="",
                    error="",
                    to_number=to,
                    body=body,
                )
                if not claimed:
                    counts["already_sent"] += 1
                    continue
                row = moved_row
                attempts = row.attempts = 1
                row.created_at = now
            else:
                try:
                    row = ShiftSms.objects.create(
                        kind=kind,
                        ambassador=ambassador,
                        event=event,
                        tenant_id=event.tenant_id,
                        to_number=to,
                        body=body,
                    )
                except IntegrityError:
                    counts["already_sent"] += 1  # another run reserved it first
                    continue
                attempts = 1
            existing_by_key[key] = row
            try:
                provider_id = send(to=to, body=body)
            except Exception as exc:  # noqa: BLE001 — one number must not stop the run
                if is_opt_out_error(exc):
                    opt_out_cache[to] = True
                    if ambassador.id not in recorded_opt_out_ids:
                        _record_opt_out(ambassador)
                        recorded_opt_out_ids.add(ambassador.id)
                will_retry = (
                    is_transient_send_error(exc) and attempts < MAX_SEND_ATTEMPTS
                )
                logger.warning(
                    "shift sms failed kind=%s event=%s attempt=%s will_retry=%s",
                    kind,
                    event.id,
                    attempts,
                    will_retry,
                    exc_info=True,
                )
                new_status = (
                    ShiftSms.STATUS_RETRY if will_retry else ShiftSms.STATUS_FAILED
                )
                ShiftSms.objects.filter(id=row.id).update(
                    status=new_status,
                    error=str(exc)[:500],
                )
                row.status = new_status
                counts["failed"] += 1
                if will_retry:
                    counts["will_retry"] += 1
                elif not is_opt_out_error(exc):
                    given_up += 1
                continue
            ShiftSms.objects.filter(id=row.id).update(
                status=ShiftSms.STATUS_SENT,
                provider_id=provider_id or "",
                error="",
                sent_at=timezone.now(),
            )
            row.status = ShiftSms.STATUS_SENT
            counts["sent"] += 1

        if given_up:
            # Staff get this one by email (utils.error_monitor).
            logger.error(
                "%s shift text(s) could not be sent and will not be tried again.",
                given_up,
            )
    return {**counts, "enabled": live, "preview": preview}
