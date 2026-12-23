"""What a non-staff viewer may read about an ambassador or Ignite staff.

Ignite staff see everything. Everybody sees their own record in full.
Everybody else (a brand client, a distributor login, another ambassador) gets
a short name ("Ana A.") for an ambassador and for the staff member who
approved, assigned or reviewed something, and no email, phone, address,
coordinates or files. A brand's own teammates are shown as they are.

The check sits on the GraphQL types themselves, so any query that returns an
ambassador, or the user behind one, is covered without its own code:

    address: str | None = strawberry_django.field(extensions=[BaPrivate()])

Hidden values are null, empty or short, never an error: Relay drops a whole
page when one field raises.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from inspect import isawaitable
from typing import Any

from asgiref.sync import async_to_sync, sync_to_async
from django.db.models import Q, QuerySet
from django.db.models.functions import Lower
from strawberry.extensions import FieldExtension

from utils.graphql.permissions import (
    IGNITE_EMAIL_REGEX,
    _is_admin_access,
    is_ignite_domain_email,
    resolve_request_user_access,
)

_VIEWER_ATTR = "_spark_ba_viewer"
_BA_RECORD_ATTR = "_spark_ba_record"

# Shown for a staff member who has no name on file, where a blank would read
# as nobody.
STAFF_TEAM_NAME = "Ignite team"


# ---------------------------------------------------------------------------
# Who is looking
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BaViewer:
    """The caller, resolved once per request."""

    sees_all: bool = False
    user_id: int | None = None
    ambassador_ids: frozenset[int] = frozenset()
    # Role rows of the people shown by short name: ambassadors and staff.
    short_role_ids: frozenset[int] = frozenset()
    is_ambassador: bool = False
    # The login's own role, not a member who has an ambassador record too.
    ambassador_login: bool = False

    def is_own(self, ambassador_id: Any) -> bool:
        return ambassador_id is not None and ambassador_id in self.ambassador_ids


_NOBODY = BaViewer()


def _request_of(info: Any) -> Any:
    context = getattr(info, "context", None)
    if isinstance(context, dict):
        return context.get("request")
    return getattr(context, "request", None)


def _short_role_ids() -> frozenset[int]:
    from tenants.models import Role

    return frozenset(
        Role.objects.filter(
            slug__in=(Role.AMBASSADOR_SLUG, Role.SPARK_ADMIN_SLUG)
        ).values_list("id", flat=True)
    )


def viewer_for(*, staff: bool) -> BaViewer:
    """A viewer for sync code that has already checked whether the caller is
    Ignite staff, or that builds one answer for everybody who is not."""
    return BaViewer(sees_all=True) if staff else BaViewer(short_role_ids=_short_role_ids())


async def _build_viewer(user: Any, request: Any) -> BaViewer:
    role_slug, is_staff, is_super, email = await resolve_request_user_access(
        user, request=request
    )
    if _is_admin_access(role_slug, is_staff, is_super, email):
        return BaViewer(sees_all=True, user_id=user.pk)

    @sync_to_async
    def _own() -> tuple[frozenset[int], frozenset[int]]:
        from ambassadors.models import Ambassador

        return (
            frozenset(
                Ambassador.objects.filter(user_id=user.pk).values_list("id", flat=True)
            ),
            _short_role_ids(),
        )

    ambassador_ids, short_role_ids = await _own()
    return BaViewer(
        user_id=user.pk,
        ambassador_ids=ambassador_ids,
        short_role_ids=short_role_ids,
        is_ambassador=bool(ambassador_ids) or role_slug == "ambassador",
        ambassador_login=role_slug == "ambassador",
    )


def ba_viewer(info: Any) -> BaViewer | Awaitable[BaViewer]:
    """The caller for this request, or an awaitable of it on first use.

    Sibling fields resolve at the same time, so the first one stores its task
    on the request and the rest wait for it: one role check per request, not
    one per row. No request or no login means "sees nothing private".
    """
    request = _request_of(info)
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return _NOBODY

    # Keyed by user: a request that signs in half way must not keep the answer
    # it got before.
    cached = getattr(request, _VIEWER_ATTR, None)
    if isinstance(cached, tuple) and cached[0] == user.pk:
        held = cached[1]
        if isinstance(held, asyncio.Future) and held.done() and not held.cancelled():
            return held.result()
        return held

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        viewer = async_to_sync(_build_viewer)(user, request)
        setattr(request, _VIEWER_ATTR, (user.pk, viewer))
        return viewer
    task = loop.create_task(_build_viewer(user, request))
    setattr(request, _VIEWER_ATTR, (user.pk, task))
    return task


async def resolve_ba_viewer(info: Any) -> BaViewer:
    """:func:`ba_viewer` for async resolvers."""
    viewer = ba_viewer(info)
    return viewer if isinstance(viewer, BaViewer) else await viewer


# ---------------------------------------------------------------------------
# Who is shown by short name
# ---------------------------------------------------------------------------
def is_short_named(viewer: BaViewer, user: Any) -> bool:
    """Whether ``viewer`` is shown this user row as "First L.": an ambassador
    or a member of Ignite staff, unless it is the viewer's own row."""
    if viewer.sees_all or (viewer.user_id is not None and user.pk == viewer.user_id):
        return False
    return bool(
        getattr(user, _BA_RECORD_ATTR, False)
        or getattr(user, "role_id", None) in viewer.short_role_ids
        or getattr(user, "is_staff", False)
        or getattr(user, "is_superuser", False)
        or is_ignite_domain_email(getattr(user, "email", None))
    )


def short_named_q(viewer: BaViewer) -> Q:
    """:func:`is_short_named` as a filter on the user table."""
    if viewer.sees_all:
        return Q(pk__in=[])
    return (
        Q(role_id__in=viewer.short_role_ids)
        | Q(is_staff=True)
        | Q(is_superuser=True)
        | Q(email__iregex=IGNITE_EMAIL_REGEX)
    ) & ~Q(pk=viewer.user_id)


def shown_user_name(viewer: BaViewer, user: Any) -> str:
    """A person's name in one string as ``viewer`` may read it, or their email
    when they have no name. "" when there is nothing ``viewer`` may read."""
    if user is None:
        return ""
    if is_short_named(viewer, user):
        return short_ba_user_name(user)
    name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    return name or (user.email or "")


def shown_user_contact(viewer: BaViewer, user: Any) -> str:
    """The email that says who a task is with, or their short name where
    ``viewer`` may not read the address."""
    if is_short_named(viewer, user):
        return short_ba_user_name(user) or STAFF_TEAM_NAME
    return user.email or ""


_ADDRESS_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


def shown_contacts(viewer: BaViewer, texts: Iterable[Any]) -> Callable[[Any], Any]:
    """:func:`shown_user_contact` for addresses saved inside text, such as a
    log line. Returns a function that writes one of ``texts`` for ``viewer``.
    One query for all of them, none for staff."""
    if viewer.sees_all:
        return lambda text: text
    from tenants.models import User

    found = {
        address.lower()
        for text in texts
        if isinstance(text, str)
        for address in _ADDRESS_RE.findall(text)
    }
    shown = {a: STAFF_TEAM_NAME for a in found if is_ignite_domain_email(a)}
    if found:
        for user in User.objects.annotate(address=Lower("email")).filter(
            address__in=found
        ):
            if is_short_named(viewer, user):
                shown[user.email.lower()] = shown_user_contact(viewer, user)

    def _write(text: Any) -> Any:
        if not isinstance(text, str):
            return text
        return _ADDRESS_RE.sub(lambda m: shown.get(m[0].lower(), m[0]), text)

    return _write


# ---------------------------------------------------------------------------
# Which ambassadors a brand is shown at all
# ---------------------------------------------------------------------------
def shown_brand_work(
    tenant_ids: Any, narrow: Callable[[str], Q | None] = lambda tenant_field: None
) -> tuple[QuerySet, ...]:
    """The approved bookings, recaps and custom recaps of these brands. An
    ambassador is on a brand's lists once one of these rows is theirs; staff
    lists hold everybody.

    ``narrow`` takes the name of the brand column and returns a filter for one
    distributor's events, or None."""
    from ambassadors.models import AmbassadorEvent
    from recaps.models import CustomRecap, Recap

    recap = {"approved": True, "archived_at__isnull": True}
    out = []
    for rows, tenant_field in (
        (AmbassadorEvent.objects.filter(is_approved=True), "tenant_id"),
        (Recap.objects.filter(**recap), "event__tenant_id"),
        (CustomRecap.objects.filter(**recap), "tenant_id"),
    ):
        rows = rows.filter(**{f"{tenant_field}__in": tenant_ids})
        own = narrow(tenant_field)
        out.append(rows if own is None else rows.filter(own))
    return tuple(out)


# ---------------------------------------------------------------------------
# Short names
# ---------------------------------------------------------------------------
# An email address, or a piece of a phone number, typed where a name goes.
_NOT_A_NAME_RE = re.compile(r"@|\d{3}")


def _name_words(raw: Any) -> list[str]:
    text = str(raw or "").replace(",", ", ")
    words = [w for w in text.split() if not _NOT_A_NAME_RE.search(w)]
    # "Alpha, Ana" is written surname first.
    if len(words) > 1 and words[0].endswith(","):
        words = [*words[1:], words[0]]
    return [w for w in (word.strip(",") for word in words) if w]


def short_ba_name(raw: Any) -> str:
    """A name held in one string as "First L.". Never an email or a phone."""
    words = _name_words(raw)
    if not words:
        return ""
    last = words[-1] if len(words) > 1 else ""
    return " ".join(short_ba_name_parts(words[0], last)).strip()


def short_ba_name_parts(first: Any, last: Any) -> tuple[str, str]:
    """First and last name as ("Ana", "A.").

    The full name is sometimes typed into the first-name box, with the last
    name blank or repeated, so the surname is taken out of the first name too.
    """
    first_words, last_words = _name_words(first), _name_words(last)
    if not last_words and len(first_words) > 1:
        first_words, last_words = first_words[:1], first_words[-1:]
    surname = {w.casefold() for w in last_words}
    first_words = [w for w in first_words if w.casefold() not in surname]
    initial = f"{last_words[0][0].upper()}." if last_words else ""
    return " ".join(first_words), initial


def short_ba_user_name(user: Any) -> str:
    """The user behind an ambassador as "First L.", or "" with no name."""
    first, last = short_ba_name_parts(
        getattr(user, "first_name", ""), getattr(user, "last_name", "")
    )
    return f"{first} {last}".strip()


def fits_short_ba_name(typed: Any, first: Any, last: Any = "") -> bool:
    """Whether a search finds this ambassador for a viewer who is shown the
    short name. A full name is read as "First L.", so the answer is the same
    for every last name with that initial."""
    typed = " ".join(str(typed or "").split())
    shown = " ".join(short_ba_name_parts(first, last)).strip().casefold()
    return any(
        text and text.casefold() in shown for text in (typed, short_ba_name(typed))
    )


# ---------------------------------------------------------------------------
# Field guards
# ---------------------------------------------------------------------------
def _unloaded(source: Any, columns: tuple[str, ...]) -> bool:
    """True when the query optimizer left one of ``columns`` out of the row."""
    loaded = getattr(source, "__dict__", {})
    return hasattr(source, "_state") and any(c not in loaded for c in columns)


class BaPrivate(FieldExtension):
    """Hide one ambassador field from everybody but staff and its owner.

    ``hidden`` is what the others get: a value, or a function of the row.
    ``owner`` names the column that holds the ambassador id (the row's own id
    by default). ``columns`` are the other columns ``hidden`` reads.
    """

    def __init__(
        self,
        hidden: Any = None,
        *,
        owner: str = "pk",
        columns: tuple[str, ...] = (),
    ) -> None:
        self.hidden = hidden
        self.owner = owner
        self.columns = columns

    def hides(self, viewer: BaViewer, source: Any) -> bool:
        return not viewer.is_own(getattr(source, self.owner, None))

    def needed(self, viewer: BaViewer) -> tuple[str, ...]:
        """Columns that must be loaded before this row can be judged."""
        # Only a caller who is an ambassador can own a row.
        if self.owner != "pk" and viewer.ambassador_ids:
            return (*self.columns, self.owner)
        return self.columns

    def _hidden_value(self, source: Any) -> Any:
        return self.hidden(source) if callable(self.hidden) else self.hidden

    def _decide(self, viewer: BaViewer, source: Any) -> tuple[bool, Any]:
        if not self.hides(viewer, source):
            return False, None
        return True, self._hidden_value(source)

    def resolve(
        self, next_: Callable[..., Any], source: Any, info: Any, **kwargs: Any
    ) -> Any:
        viewer = ba_viewer(info)
        if isinstance(viewer, BaViewer):
            if viewer.sees_all:
                return next_(source, info, **kwargs)
            if not _unloaded(source, self.needed(viewer)):
                hide, value = self._decide(viewer, source)
                return value if hide else next_(source, info, **kwargs)
        return self.resolve_async(next_, source, info, **kwargs)

    async def resolve_async(
        self, next_: Callable[..., Any], source: Any, info: Any, **kwargs: Any
    ) -> Any:
        viewer = await resolve_ba_viewer(info)
        if not viewer.sees_all:
            if _unloaded(source, self.needed(viewer)):
                # Reads the missing columns in a thread, never on the loop.
                hide, value = await sync_to_async(self._decide)(viewer, source)
            else:
                hide, value = self._decide(viewer, source)
            if hide:
                return value
        result = next_(source, info, **kwargs)
        return await result if isawaitable(result) else result


class BaPayPrivate(BaPrivate):
    """Pay on a job or a rate card: hidden from everybody who is neither staff
    nor an ambassador. Ambassadors need it to choose and accept a job."""

    def hides(self, viewer: BaViewer, source: Any) -> bool:
        return not viewer.is_ambassador


class BaUserPrivate(BaPrivate):
    """The same guard for a field on the user row behind an ambassador.

    A user is an ambassador when the row came through :class:`MarksBaUser`, or
    by role. Ignite staff (approvedBy, rmmAsigned) are guarded the same way;
    see :func:`is_short_named`. A brand's own teammates stay as they are.
    ``everyone`` hides the field on those rows as well.
    """

    def __init__(
        self,
        hidden: Any = None,
        *,
        columns: tuple[str, ...] = (),
        everyone: bool = False,
    ) -> None:
        super().__init__(hidden, columns=columns)
        self.everyone = everyone

    @staticmethod
    def _is_caller(source: Any, info: Any) -> bool:
        # ``me`` is the busiest query there is: no lookup for your own row.
        user = getattr(_request_of(info), "user", None)
        return user is not None and user.pk is not None and user.pk == source.pk

    def needed(self, viewer: BaViewer) -> tuple[str, ...]:
        return (*self.columns, *_WHO_COLUMNS)

    def hides(self, viewer: BaViewer, source: Any) -> bool:
        if viewer.user_id is not None and source.pk == viewer.user_id:
            return False
        return self.everyone or is_short_named(viewer, source)

    def resolve(
        self, next_: Callable[..., Any], source: Any, info: Any, **kwargs: Any
    ) -> Any:
        if self._is_caller(source, info):
            return next_(source, info, **kwargs)
        return super().resolve(next_, source, info, **kwargs)

    async def resolve_async(
        self, next_: Callable[..., Any], source: Any, info: Any, **kwargs: Any
    ) -> Any:
        if self._is_caller(source, info):
            result = next_(source, info, **kwargs)
            return await result if isawaitable(result) else result
        return await super().resolve_async(next_, source, info, **kwargs)


class PersonPrivate(BaPrivate):
    """The same guard for a name or email copied from a user onto another type,
    which keeps that user in its ``person`` attribute."""

    def __init__(self, hidden: Any = None, *, person: str) -> None:
        super().__init__(hidden)
        self.person = person

    def hides(self, viewer: BaViewer, source: Any) -> bool:
        user = getattr(source, self.person, None)
        return user is not None and is_short_named(viewer, user)


class StaffEmailPrivate(BaPrivate):
    """An email address stored as text on a record (who asked for a demo, the
    contact on file): hidden when it is one of Ignite's own."""

    def __init__(self, column: str, hidden: Any = None) -> None:
        super().__init__(hidden, columns=(column,))
        self.column = column

    def hides(self, viewer: BaViewer, source: Any) -> bool:
        return is_ignite_domain_email(getattr(source, self.column, None))


class MarksBaUser(FieldExtension):
    """On a field that returns an ambassador's user: remember what it is."""

    def resolve(
        self, next_: Callable[..., Any], source: Any, info: Any, **kwargs: Any
    ) -> Any:
        result = next_(source, info, **kwargs)
        if isawaitable(result):
            return self._later(result)
        return self._mark(result)

    async def _later(self, result: Awaitable[Any]) -> Any:
        return self._mark(await result)

    @staticmethod
    def _mark(user: Any) -> Any:
        if user is not None:
            setattr(user, _BA_RECORD_ATTR, True)
        return user


def _user_part(index: int) -> Callable[[Any], str]:
    return lambda user: short_ba_name_parts(user.first_name, user.last_name)[index]


_NAME_COLUMNS = ("first_name", "last_name")
# What says who the person is.
_WHO_COLUMNS = ("role_id", "is_staff", "is_superuser", "email")
# What the guards below read. Named in ``only=`` so the query optimizer loads
# them with the row instead of one row at a time.
BA_USER_COLUMNS = [*_NAME_COLUMNS, *_WHO_COLUMNS]

ba_user_hidden = BaUserPrivate()
ba_user_hidden_text = BaUserPrivate("")
ba_user_first_name = BaUserPrivate(_user_part(0), columns=_NAME_COLUMNS)
ba_user_last_name = BaUserPrivate(_user_part(1), columns=_NAME_COLUMNS)
