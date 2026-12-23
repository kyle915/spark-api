"""Staff say which retailer a typed store name is counted under.

:mod:`events.retailer_aliases` finds names that look like one store and waits
for staff. A pair it does not find ("Total Vine" could be another shop) had no
way to be combined. Here a person picks a retailer row of the reports and says
what it is counted under, or what it is called.

* The only thing written is :class:`events.models.RetailerAlias` (``source``
  "staff"). No retailer, event, request or recap changes, so undoing a save
  puts every report back.
* Every typed name is renamed straight to its final name. The database filter
  (``recaps.chain_names.chains_q``) follows one rename and reports follow a
  few, so a name already shown under the one that moves moves along with it.
* A store number or location stays on: "Total Vine #12" becomes "Total Wine &
  More #12". A name takes its numbered stores along, as reports count them.
* Before a save is kept, the names are read again the way reports read them.
  When a name nobody chose would change its row, nothing is saved.
* What a save changed is kept in the brand's change log
  (``pilot.models.WorkspaceAuditLog``), which is what an undo reads.
"""

from __future__ import annotations

import logging
import re
import uuid as uuid_lib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import cast

import strawberry
from asgiref.sync import sync_to_async
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from events.retailer_aliases import (
    _MAX_NAME,
    MAX_GROUP_NAMES,
    AliasError,
    StoreNames,
    _load_spellings,
    _staff_tenant,
    _words,
    accepted_alias_map,
    alias_key,
    chain_key,
    clear_store_names,
    is_junk_name,
    lock_names,
    spelling_key,
    split_store_number,
)
from utils.graphql.permissions import IsClientOrSparkAdmin

logger = logging.getLogger(__name__)

# Brand users never see this category in their own change log.
AUDIT_CATEGORY = "store_names"
_COMBINED = "combine_names"
_UNDONE = "undo_combine_names"

REASON = "Named by staff."
# Staff had said it is another store than the one it is spelled like, so that
# is what it is again once separated.
REASON_WAS_APART = "Named by staff. Kept apart before that."

# Where a name was read, when it is not a plain store name: the place in a
# walk-in event's title that is a venue, or a name typed for a field event.
_TITLE_VENUE = "title"
_FIELD_VENUE = "field"


# ─── The names a brand typed ────────────────────────────────────────


@dataclass
class _Use:
    """What carries a name: events (and requests with no event yet), and the
    approved recaps reports count."""

    events: set[str] = field(default_factory=set)
    recaps: int = 0

    def add(self, other: _Use) -> None:
        self.events |= other.events
        self.recaps += other.recaps


@dataclass
class _Typed:
    """One name as typed, whatever its capitals and spacing."""

    spellings: Counter = field(default_factory=Counter)
    # By (address, kind): "Giant York" is a Giant only in York.
    uses: dict[tuple[str, str], _Use] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return min(self.spellings, key=lambda s: (-self.spellings[s], s))

    @property
    def places(self) -> set[str]:
        return {address for address, _kind in self.uses}


@dataclass
class _Row:
    """One retailer row of the reports."""

    labels: Counter = field(default_factory=Counter)
    names: dict[str, _Use] = field(default_factory=dict)
    total: _Use = field(default_factory=_Use)

    @property
    def label(self) -> str:
        from recaps.consumer_breakdown import store_name

        return store_name(self.labels)


def _typed_names(tenant_id: int) -> dict[str, _Typed]:
    """Every name a brand's live events, requests and recaps carry, by
    ``alias_key``. Which name a record goes by is the reports' own order
    (``recaps.consumer_breakdown``)."""
    from events.models import Event, Request
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.consumer_breakdown import (
        KIND_VENUE,
        _numbered,
        place_from_walkin_title,
    )
    from recaps.models import CustomRecap, Recap
    from recaps.recap_types import FIELD_RECAP_TYPES, classify_recap_type_from_names
    from recaps.tenant_overview import _filter_event_window

    found: dict[str, _Typed] = {}

    def add(
        names, number, title, address, event_type, types, *, event: str, recaps: int = 0
    ) -> None:
        *rows, typed_name = names
        kind = ""
        shown = next((n for n in names if clean_store_display_name(n)), "")
        if not shown:
            shown, place_kind = place_from_walkin_title(title, address, event_type)
            if place_kind == KIND_VENUE:
                kind, number = _TITLE_VENUE, ""
            elif not clean_store_display_name(shown):
                return
        if (
            not kind
            and not any(rows)
            and classify_recap_type_from_names(*types) in FIELD_RECAP_TYPES
        ):
            kind = _FIELD_VENUE
        shown = " ".join(_numbered(shown, number).split())
        if not shown:
            return
        typed = found.setdefault(alias_key(shown), _Typed())
        typed.spellings[shown] += 1
        use = typed.uses.setdefault((address or "", kind), _Use())
        use.events.add(event)
        use.recaps += recaps

    with_request: set[int] = set()
    events = (
        Event.objects.filter(tenant_id=tenant_id)
        .exclude(request__deleted_at__isnull=False)
        .values_list(
            "pk",
            "request_id",
            "retailer__name",
            "request__retailer__name",
            "request__retailer_name",
            "name",
            "address",
            "event_type__name",
            "custom_recap_template__name",
            "request__request_type__name",
        )
    )
    for pk, request_id, *names, title, address, kind, tpl, req_type in events.iterator():
        if request_id:
            with_request.add(request_id)
        add(names, "", title, address, kind, (kind, tpl, req_type), event=f"e{pk}")

    requests = Request.objects.filter(
        tenant_id=tenant_id, deleted_at__isnull=True
    ).values_list(
        "pk", "retailer__name", "retailer_name", "address", "request_type__name"
    )
    for pk, *names, address, req_type in requests.iterator():
        if pk not in with_request:
            add(names, "", "", address, "", (req_type,), event=f"r{pk}")

    where = (
        "event_id",
        "approved",
        "archived_at",
        "retailer__name",
        "event__retailer__name",
        "event__request__retailer__name",
        "event__request__retailer_name",
        "event__name",
        "event__address",
        "event__event_type__name",
        "event__custom_recap_template__name",
        "event__request__request_type__name",
    )
    custom = _filter_event_window(
        CustomRecap.objects.filter(tenant_id=tenant_id), "event__", None
    ).values_list(
        "store_number",
        "custom_recap_template__name",
        "custom_recap_template__event_type__name",
        *where,
    )
    legacy = _filter_event_window(
        Recap.objects.filter(event__tenant_id=tenant_id), "event__", None
    ).values_list(*where)
    for number, own_tpl, own_type, *rest in custom.iterator():
        event, approved, archived, *names, title, address, kind, tpl, req_type = rest
        types = (own_tpl, own_type, kind, tpl, req_type)
        counted = int(bool(approved and archived is None))
        add(names, number, title, address, kind, types, event=f"e{event}", recaps=counted)
    for rest in legacy.iterator():
        event, approved, archived, *names, title, address, kind, tpl, req_type = rest
        counted = int(bool(approved and archived is None))
        add(names, "", title, address, kind, (kind, tpl, req_type), event=f"e{event}", recaps=counted)
    return found


def _row_label(name: str, address: str, kind: str, aliases) -> str:
    """The retailer row a typed name is counted in, "" for none (a venue)."""
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.consumer_breakdown import KIND_VENUE, _chain

    store = name if kind == _TITLE_VENUE else clean_store_display_name(name, aliases)
    where = {"store": store, **({"store_kind": KIND_VENUE} if kind else {})}
    return _chain(where, aliases, address)


def _rows(typed: dict[str, _Typed], aliases) -> dict[str, _Row]:
    """The reports' retailer rows, by their name in lower case."""
    rows: dict[str, _Row] = {}
    for key, name in typed.items():
        for (address, kind), use in name.uses.items():
            label = _row_label(name.name, address, kind, aliases)
            if not label:
                continue
            row = rows.setdefault(label.casefold(), _Row())
            row.labels[label] += 1
            row.names.setdefault(key, _Use()).add(use)
            row.total.add(use)
    return rows


def _find_row(rows: dict[str, _Row], retailer: str | None) -> _Row | None:
    asked = alias_key(retailer)
    if asked in rows:
        return rows[asked]
    key = chain_key(retailer)
    same = [row for label, row in rows.items() if key and chain_key(label) == key]
    return same[0] if len(same) == 1 else None


# ─── What moves with what ───────────────────────────────────────────


def _plain(name: str, names: StoreNames, address: str = "") -> str:
    """A name without its store number and location: "Total Vine #12" and
    "Total Vine (Tampa)" are "Total Vine"."""
    from recaps.chain_names import _chain_base, known_chain

    placed = names.placed(name)
    hit = known_chain(placed, address)
    return hit.spelling if hit else _chain_base(placed, names, address)


def _store_number(name: str) -> str:
    """The store number a name carries, "" when it has none ("Studio 54")."""
    from recaps.chain_names import _NUMBER, _unnumbered, known_chain

    hit = known_chain(name)
    if hit:
        m = re.match(_NUMBER, hit.tail, re.I) or re.search(r"[#\s-]\d{3,6}$", hit.tail)
        return re.sub(r"\D", "", m.group(0)).lstrip("0") if m else ""
    if _unnumbered(name) != name:
        return split_store_number(name)[1]
    m = re.search(r"#\s*0*(\d{1,6})", name)
    return m.group(1) if m else ""


def _renamed(
    text: str,
    target: str,
    names: StoreNames,
    places: Iterable[str] = (),
    taken: frozenset[str] = frozenset(),
) -> str:
    """``text`` under its new name, with the number and location it had.
    ``places`` are the addresses it was typed at; ``taken`` are the names (by
    ``chain_key``) of other retailers, which a location must not spell."""
    from recaps.chain_names import _TRADE_WORDS, chain_label

    row = chain_label(target).casefold()
    plain = min((_plain(text, names, place) for place in ("", *places)), key=len)
    rest = text[len(plain) :].strip() if text.casefold().startswith(plain.casefold()) else ""
    if all(word in _TRADE_WORDS | {"mkt", "finer"} for word in _words(rest).split()):
        rest = ""  # "Mkt", "& Finer Foods": the kind of shop, not which one
    number = _store_number(text)
    options = []
    if rest and not split_store_number(text)[1]:
        # A place: as typed when it still reads as one, else in brackets.
        options.append(f"{target}{'' if rest.startswith(',') else ' '}{rest}")
        options.append(f"{target} ({rest.strip(' ,-–—|()')})")
    if number:
        options.append(f"{target} #{number}")
    for option in options:
        if (
            len(option) <= 80
            and chain_key(option) not in taken
            and chain_label(option).casefold() == row
        ):
            return option
    return target


def _one_name(name: str, names: StoreNames) -> str:
    """What makes typed names one name to staff: a name and its numbered
    stores, and every way to write Total Wine."""
    from recaps.chain_names import TOTAL_WINE, known_chain

    hit = known_chain(name)
    if hit and hit.chain == TOTAL_WINE:
        return TOTAL_WINE
    return spelling_key(_plain(name, names))


def only_rewritten(row) -> bool:
    """Is this only another way to write the same name ("BEVMAX" as "BevMax")?
    Without the row it is written as typed again; there is no other store."""
    return (
        row.source == row.SOURCE_STAFF
        and row.reason != REASON_WAS_APART
        and spelling_key(row.alias_name) == spelling_key(row.canonical_name)
    )


def separated_with(row, rows: Iterable, names: StoreNames) -> list:
    """The accepted aliases that stop with ``row``: a name staff combined and
    the numbered stores that came along. A numbered store, and a name Spark
    proposed, stop alone."""
    name = row.alias_name
    if row.source != row.SOURCE_STAFF or spelling_key(_plain(name, names)) != spelling_key(name):
        return [row]
    same, under = _one_name(name, names), _one_name(row.canonical_name, names)
    return [
        other
        for other in rows
        if other.pk == row.pk
        or (
            other.source == row.SOURCE_STAFF
            and _one_name(other.alias_name, names) == same
            and _one_name(other.canonical_name, names) == under
        )
    ]


@dataclass
class _Heads:
    """The names that move, by spelling. A name moves when it is one of them,
    or one of them with a store number or location."""

    names: StoreNames
    spelled: set[str] = field(default_factory=set)

    def ident(self, name: str) -> str:
        """Names written the same way are one name, unless staff keep the two
        apart."""
        key = alias_key(name)
        return f"={key}" if key in self.names._apart else spelling_key(name)

    def add(self, name: str) -> None:
        self.spelled.add(self.ident(name))

    def take(self, name: str, address: str = "") -> bool:
        from recaps.chain_names import known_chain

        if known_chain(name) is None and known_chain(name, address):
            # A Giant only by its address: "Giant York" is a name of its own in
            # the panel, so it moves when staff choose it.
            address = ""
        return (
            self.ident(name) in self.spelled
            or self.ident(_plain(name, self.names, address)) in self.spelled
        )


def _moving(
    heads: _Heads, typed: dict[str, _Typed], accepted: dict[str, str], own: Iterable[str]
) -> dict[str, str]:
    """``{alias_key: the name it goes by today}`` of every name that moves.
    ``own`` are the names of the retailer they move from."""
    names = {key: t.name for key, t in typed.items() if key not in accepted}
    names.update(accepted)
    moving: dict[str, str] = {}
    grew = True
    while grew:
        grew = False
        for key, name in names.items():
            if key in moving:
                continue
            places = typed[key].places if key in typed and key not in accepted else {""}
            # A name combined here that is written the same way is the same store:
            # "LOL Liquors (Foster)" and "LOL Liquors - Foster" stay together.
            same = key in accepted and key in own and heads.ident(key) in heads.spelled
            if not same and not any(heads.take(name, place) for place in places):
                continue
            moving[key] = name
            if key in accepted:
                # Its own numbered stores follow it too.
                heads.add(typed[key].name if key in typed else key)
                grew = True
    return moving


# ─── Combine, rename, undo ──────────────────────────────────────────


@dataclass
class Saved:
    ok: bool
    message: str
    needs_confirm: bool = False
    retailer: str = ""
    undo_id: str = ""
    changed: int = 0
    events: int = 0
    target_events: int = 0


class _Ask(Exception):
    """The save needs a second yes; nothing is written."""

    def __init__(self, saved: Saved):
        super().__init__(saved.message)
        self.saved = saved


# What an undo puts back, and (the first four) how it knows nobody changed the
# row since.
_SAME = ("status", "canonical_name", "source", "group_key")
_KEPT = (*_SAME, "alias_name", "kind", "store_number", "reason")


def _state(row) -> dict:
    return {
        **{name: getattr(row, name) for name in _KEPT},
        "decided_by": row.decided_by_id,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
    }


def _events(count: int) -> str:
    return f"{count:,} event{'' if count == 1 else 's'}"


def _question(
    source: str, target: str, *, part: bool, chain: str, events: int, under: int | None
) -> str:
    """The plain words of the second question, with both counts. ``chain`` is
    the known chain that would move, ``under`` None for a new name."""
    itself = chain == source
    lead = ""
    if chain:
        lead = f"{source} is a well-known chain. "
        if not itself:
            lead = f"{source} includes {chain}, a well-known chain. "
    who = "It" if itself else source
    if part:
        who = f"What you chose from {'it' if itself else source}"
    theirs = f"covers {_events(under or 0)}"
    if under is None:
        theirs = "is a new name with 0 events"
    ask = "Count {} under {}" if under is not None else "Show {} as {}"
    return (
        f"{lead}{who} covers {_events(events)} and {target} {theirs}. "
        f"{ask.format('it' if part else source, target)} anyway?"
    )


def _picked(
    name: str, own: list[str], source: _Row, typed: dict[str, _Typed], heads: _Heads
) -> str:
    """The typed name staff chose, by its key."""
    key = alias_key(name)
    if key in own:
        return key
    for other in own:
        if heads.ident(typed[other].name) == heads.ident(name):
            return other
    if key in source.names:
        raise AliasError(f"“{name}” is already combined here. Separate it first.")
    raise AliasError(f"“{name}” is not one of the names typed for {source.label}.")


def combine_names(
    tenant_id: int,
    retailer: str,
    canonical_name: str,
    *,
    actor,
    picked: Iterable[str] | None = None,
    confirm: bool = False,
) -> Saved:
    """Count a retailer row (or only the ``picked`` names typed for it) under
    ``canonical_name``: another retailer of the brand, or a new name."""
    try:
        with transaction.atomic():
            saved = _combine(
                tenant_id, retailer, canonical_name, actor, picked, confirm
            )
    except _Ask as ask:
        return ask.saved
    except IntegrityError as exc:
        raise AliasError("Someone else just changed these names. Try again.") from exc
    clear_store_names(tenant_id)
    return saved


def _combine(tenant_id, retailer, canonical_name, actor, picked, confirm) -> Saved:
    from events.models import RetailerAlias
    from pilot.permissions import log_workspace_audit
    from recaps.catalog_hygiene import clean_store_display_name
    from recaps.chain_names import known_chain
    from tenants.models import Tenant

    lock_names(tenant_id)
    held = {
        row.alias_key: row
        for row in RetailerAlias.objects.select_for_update(of=("self",)).filter(
            tenant_id=tenant_id
        )
    }

    def current() -> StoreNames:
        accepted = {
            key: row.canonical_name
            for key, row in held.items()
            if row.status == RetailerAlias.STATUS_ACCEPTED and row.canonical_name
        }
        # Read from the database, not the saved copy other requests share.
        return StoreNames(accepted, _load_spellings([tenant_id])[tenant_id])

    before = current()
    typed = _typed_names(tenant_id)
    rows = _rows(typed, before)
    source = _find_row(rows, retailer)
    if source is None:
        raise AliasError(
            f"{' '.join((retailer or '').split()) or 'That name'} is not a retailer "
            "of its own any more. Open this again to see the latest names."
        )
    label = source.label

    # Which names move.
    heads = _Heads(before)
    own = [key for key in source.names if key not in before.accepted]
    if picked is None:
        chosen = own
    else:
        chosen = [_picked(name, own, source, typed, heads) for name in picked]
        if not chosen:
            raise AliasError("Choose at least one name.")
    for key in chosen:
        heads.add(typed[key].name)
    whole = picked is None or all(heads.take(typed[key].name) for key in own)
    if whole:
        heads.add(label)
    moving = _moving(heads, typed, before.accepted, source.names)
    if whole:
        for key in source.names:
            moving.setdefault(key, before.accepted.get(key) or typed[key].name)
        # The name on the row itself, for the next time somebody types it. Not
        # when staff count that name under another retailer already.
        if _row_label(label, "", "", before).casefold() == label.casefold():
            moving.setdefault(alias_key(label), before.accepted.get(alias_key(label)) or label)

    separate = {
        _one_name(typed[key].name, before)
        for key in moving
        if key in typed and key not in before.accepted
    }
    if len(separate) + 1 > MAX_GROUP_NAMES:
        raise AliasError(
            f"That is {len(separate) + 1} names in one group. Combine at most "
            f"{MAX_GROUP_NAMES} at a time so each one can be checked."
        )

    # What they are counted under.
    wanted = " ".join((canonical_name or "").split())
    if not wanted:
        raise AliasError("Enter the name to use.")
    if len(wanted) > _MAX_NAME:
        raise AliasError(f"That name is too long. Use at most {_MAX_NAME} characters.")
    if is_junk_name(wanted) or not clean_store_display_name(wanted):
        raise AliasError(f"“{wanted}” is not a store name. Enter the retailer's name.")
    clash = before.accepted.get(alias_key(wanted))
    if clash and alias_key(clash) != alias_key(wanted) and alias_key(wanted) not in moving:
        raise AliasError(
            f"“{wanted}” is already shown as “{clash}”. "
            "Use that name, or undo that one first."
        )
    number = _store_number(wanted)
    if number:
        if any(_store_number(name) != number for name in moving.values()):
            raise AliasError(
                f"{wanted} is one store. Enter the retailer without a store number, "
                "and every store keeps its own."
            )
        wanted = _plain(wanted, before)
    # "Bev Max" is the row "BEVMAX": the chain filter reads them as one name.
    under = _find_row(rows, _row_label(wanted, "", "", before))
    if under is source and not whole:
        raise AliasError(f"Those names already count under {label}.")
    if under is source:
        under = None  # its own name, written another way
    new_name = under is None
    target = under.label if under else wanted
    if target == label:
        raise AliasError(f"That retailer is already called {label}.")

    # Write.
    now = timezone.now()
    save_id = f"staff:{uuid_lib.uuid4().hex}"
    was: dict[str, dict | None] = {}
    made: dict[str, dict] = {}
    taken = frozenset(chain_key(r.label) for r in rows.values() if r is not source and r is not under)
    unnamed = StoreNames({}, _load_spellings([tenant_id])[tenant_id])
    for key, name in moving.items():
        places = typed[key].places if key in typed else ()
        final = _renamed(name, target, before, places, taken)
        row = held.get(key)
        own_name = typed[key].name if key in typed else (row.alias_name if row else name)
        itself = alias_key(final) == key
        if itself and final == clean_store_display_name(own_name, unnamed):
            # It is the name to show, so nothing renames it.
            if row is None or row.status != RetailerAlias.STATUS_ACCEPTED:
                continue
            final, status = "", RetailerAlias.STATUS_NONE
        else:
            status = RetailerAlias.STATUS_ACCEPTED
        if row is None:
            row = RetailerAlias(tenant_id=tenant_id, alias_key=key, alias_name=own_name)
            was[key] = None
        else:
            was[key] = _state(row)
        kept_number = _store_number(final) if final else ""
        row.canonical_name = final
        row.kind = RetailerAlias.KIND_STORE if kept_number else RetailerAlias.KIND_CHAIN
        row.store_number = kept_number
        row.group_key = save_id
        row.source = RetailerAlias.SOURCE_STAFF
        if key in before._apart:
            row.reason = REASON_WAS_APART
        elif row.reason != REASON_WAS_APART:
            row.reason = REASON
        row.status = status
        row.decided_by, row.decided_at = actor, now
        row.save()
        held[key] = row
        made[key] = _state(row)
    if not made:
        raise AliasError(f"That retailer is already called {label}.")

    # Read the names again as reports do: what was chosen is in its row, and
    # nothing else moved.
    after = current()
    shown = _row_label(target, "", "", after)
    if shown.casefold() != target.casefold():
        raise AliasError(
            f"Spark counts “{target}” as “{shown}”, so it cannot be the name here."
        )
    if new_name and shown == label:
        raise AliasError(f"That retailer is already called {label}.")
    if alias_key(shown) in after._apart:
        # The chain filter in SQL would look for it under the other spelling.
        twin = held[alias_key(shown)].canonical_name
        raise AliasError(
            f"“{shown}” is kept apart from “{twin}”, so no other name can count "
            f"under it. Choose “{twin}” instead."
        )
    moved = _Use()
    for key, name in typed.items():
        for (address, kind), use in name.uses.items():
            old = _row_label(name.name, address, kind, before)
            new = _row_label(name.name, address, kind, after)
            if key in moving:
                if not old and not new:
                    continue  # a venue
                if old and old.casefold() not in (label.casefold(), new.casefold()):
                    # "Giant York" is a Giant in York and its own row elsewhere.
                    fix = ""
                    if key in before.accepted:
                        fix = " Separate that name first."
                    elif len(own) > 1:
                        fix = " Leave that name out and move the others."
                    raise AliasError(
                        f"“{name.name}” counts under {label} at some stores and under "
                        f"{old} at others, so Spark cannot move only part of it.{fix}"
                    )
                if new.casefold() != shown.casefold():
                    logger.warning(
                        "combine_names tenant=%s: a name did not follow", tenant_id
                    )
                    raise AliasError(
                        f"Spark could not count “{name.name}” under {shown}. "
                        "Nothing was changed."
                    )
                moved.add(use)
            elif old.casefold() != new.casefold() and old.casefold() != label.casefold():
                raise AliasError(
                    f"“{name.name}” counts as another retailer today and would move "
                    "too. Combine that one first, then this one."
                )
            elif old.casefold() != new.casefold():
                raise AliasError(
                    f"“{name.name}” would change too: Spark counts every way of "
                    f"writing {label} as one name. Choose all of its names."
                )

    chain = next(
        (
            hit.chain
            for name in (label, *(typed[key].name for key in moving if key in typed))
            if (hit := known_chain(name))
        ),
        "",
    )
    events = len(moved.events)
    target_events = len(under.total.events) if under else 0
    if not confirm and (chain or (not new_name and events > target_events)):
        raise _Ask(
            Saved(
                ok=False,
                needs_confirm=True,
                message=_question(
                    label,
                    shown,
                    part=not whole,
                    chain=chain,
                    events=events,
                    under=None if new_name else target_events,
                ),
                retailer=label,
                events=events,
                target_events=target_events,
            )
        )

    if new_name:
        message = f"{label} now shows as {shown}."
    else:
        who = label if whole else f"What you chose from {label}"
        message = f"{who} now counts under {shown}."
    log = log_workspace_audit(
        tenant=Tenant.objects.get(pk=tenant_id),
        actor=actor,
        category=AUDIT_CATEGORY,
        action=_COMBINED,
        summary=message[:500],
        target_type="RetailerAlias",
        target_id=save_id,
        metadata={"before": was, "after": made},
    )
    return Saved(
        ok=True,
        message=message,
        retailer=shown,
        undo_id=str(log.uuid),
        changed=len(made),
        events=events,
        target_events=target_events,
    )


def undo_names(tenant_id: int, undo_id: str, *, actor) -> Saved:
    """Put back every name one save changed, exactly as it was before it:
    accepted, waiting for staff, dismissed, or not there at all."""
    from events.models import RetailerAlias
    from pilot.models import WorkspaceAuditLog
    from pilot.permissions import log_workspace_audit
    from tenants.models import Tenant, User

    with transaction.atomic():
        lock_names(tenant_id)
        try:
            log = WorkspaceAuditLog.objects.filter(
                tenant_id=tenant_id,
                uuid=undo_id,
                category=AUDIT_CATEGORY,
                action=_COMBINED,
            ).first()
        except (ValidationError, ValueError):
            log = None
        if log is None:
            raise AliasError("There is nothing to undo.")
        was, made = log.metadata["before"], log.metadata["after"]
        held = {
            row.alias_key: row
            for row in RetailerAlias.objects.select_for_update(of=("self",)).filter(
                tenant_id=tenant_id, alias_key__in=list(made)
            )
        }

        def same(key: str, state: dict | None) -> bool:
            row = held.get(key)
            if row is None or state is None:
                return row is None and state is None
            return all(getattr(row, name) == state[name] for name in _SAME)

        if all(same(key, state) for key, state in was.items()):
            raise AliasError("That was already undone.")
        if not all(same(key, state) for key, state in made.items()):
            raise AliasError(
                "These names were changed again after that. Undo the later change "
                "first, or separate the names one by one."
            )
        people = User.objects.in_bulk(
            {s["decided_by"] for s in was.values() if s and s["decided_by"]}
        )
        for key, state in was.items():
            row = held[key]
            if state is None:
                row.delete()
                continue
            at = state["decided_at"]
            values = {
                **{name: state[name] for name in _KEPT},
                "decided_by": people.get(state["decided_by"]),
                "decided_at": parse_datetime(at) if at else None,
            }
            for name, value in values.items():
                setattr(row, name, value)
            row.save()
        message = "Undone. Reports show the names as they were before."
        log_workspace_audit(
            tenant=Tenant.objects.get(pk=tenant_id),
            actor=actor,
            category=AUDIT_CATEGORY,
            action=_UNDONE,
            summary=f"Undone: {log.summary}"[:500],
            target_type="RetailerAlias",
            target_id=log.target_id,
        )
    clear_store_names(tenant_id)
    return Saved(ok=True, message=message, changed=len(was))


# ─── What the panel shows ───────────────────────────────────────────


@strawberry.type
class RetailerNameChoice:
    name: str
    events: int
    recaps: int


@strawberry.type
class RetailerTypedName:
    """A name typed for the retailer and not combined into it."""

    name: str
    # Every way it was typed, the most used first.
    spellings: list[str]
    events: int
    recaps: int
    # The name in this list it moves with ("Total Vine" for "Total Vine #12"),
    # "" when it moves on its own. It can still be chosen alone.
    moves_with: str


@strawberry.type
class RetailerCombinedName:
    """A name already counted under the retailer. ``undoStoreNameAlias`` with
    this ``uuid`` separates it, its numbered stores included."""

    uuid: strawberry.ID
    name: str
    canonical_name: str
    events: int
    recaps: int


@strawberry.type
class RetailerNames:
    # "" when no retailer was asked for, or it is no row of its own any more.
    retailer: str
    # Everything on record, whatever dates a page shows. Events include
    # requests with no event yet; recaps are the approved ones reports count.
    events: int
    recaps: int
    national_chain: bool
    # Every way of writing this retailer is one name (Total Wine), so its
    # typed names cannot be chosen one by one.
    moves_as_one: bool
    typed_names: list[RetailerTypedName]
    combined: list[RetailerCombinedName]
    # The brand's other retailers: closest spelling first, or most events
    # first when no retailer was asked for.
    retailers: list[RetailerNameChoice]
    # Names that can be chosen for one save.
    max_names: int


@strawberry.type
class RetailerNamesSaved:
    ok: bool
    message: str
    # Ask ``message`` as a question; send the same save with ``confirm: true``.
    needs_confirm: bool = False
    # The name reports show now.
    retailer: str = ""
    # Pass to ``undoRetailerNames``.
    undo_id: str = ""
    changed: int = 0
    events: int = 0
    target_events: int = 0


def _spelled_ways(name: str) -> list[str]:
    from recaps.chain_names import _spellings, known_chain

    hit = known_chain(name)
    return [chain_key(name), *(_spellings(hit.chain) if hit else ())]


def _closeness(name: str, other: str) -> float:
    """How alike two names are written, by the closest spelling of each."""
    return max(
        SequenceMatcher(None, a, b).ratio()
        for a in _spelled_ways(name)
        for b in _spelled_ways(other)
    )


def _combined_into(
    source: _Row, names: StoreNames, tenant_id: int
) -> list[RetailerCombinedName]:
    """The names combined into a row, each with the numbered stores that would
    leave with it."""
    from events.models import RetailerAlias

    label = source.label.casefold()
    inside = [
        row
        for row in RetailerAlias.objects.filter(
            tenant_id=tenant_id, status=RetailerAlias.STATUS_ACCEPTED
        ).exclude(canonical_name="")
        if not only_rewritten(row)
        and (
            row.alias_key in source.names
            or _row_label(row.canonical_name, "", "", names).casefold() == label
        )
    ]
    groups = [(row, separated_with(row, inside, names)) for row in inside]
    # A name before the stores that leave with it, then the most used.
    groups.sort(
        key=lambda g: (
            -len(g[1]),
            -len(source.names.get(g[0].alias_key, _Use()).events),
            g[0].alias_key,
        )
    )
    out: list[RetailerCombinedName] = []
    listed: set[int] = set()
    for row, together in groups:
        if row.pk in listed:
            continue
        listed.update(r.pk for r in together)
        use = _Use()
        for r in together:
            use.add(source.names.get(r.alias_key, _Use()))
        out.append(
            RetailerCombinedName(
                uuid=strawberry.ID(str(row.uuid)),
                name=row.alias_name,
                canonical_name=row.canonical_name,
                events=len(use.events),
                recaps=use.recaps,
            )
        )
    return sorted(out, key=lambda c: (-c.events, c.name.casefold()))


def retailer_names(tenant_id: int, retailer: str | None = None) -> RetailerNames:
    from recaps.chain_names import TOTAL_WINE, known_chain

    names = cast(StoreNames, accepted_alias_map(tenant_id))
    typed = _typed_names(tenant_id)
    rows = _rows(typed, names)
    source = _find_row(rows, retailer) if retailer else None
    others = [
        RetailerNameChoice(name=row.label, events=len(row.total.events), recaps=row.total.recaps)
        for row in rows.values()
        if row is not source
    ]
    others.sort(key=lambda o: (-o.events, o.name.casefold()))
    out = RetailerNames(
        retailer="",
        events=0,
        recaps=0,
        national_chain=False,
        moves_as_one=False,
        typed_names=[],
        combined=[],
        retailers=others,
        max_names=MAX_GROUP_NAMES - 1,
    )
    if source is None:
        return out

    out.retailer = label = source.label
    out.events, out.recaps = len(source.total.events), source.total.recaps
    others.sort(key=lambda o: -_closeness(label, o.name))
    heads = _Heads(names)
    ways: dict[str, tuple[Counter, _Use]] = {}
    for key, use in source.names.items():
        if key not in names.accepted:
            spelled, total = ways.setdefault(heads.ident(typed[key].name), (Counter(), _Use()))
            spelled.update(typed[key].spellings)
            total.add(use)
    shown = {
        ident: min(spelled, key=lambda s: (-spelled[s], s))
        for ident, (spelled, _use) in ways.items()
    }
    for ident, (spelled, use) in ways.items():
        lead = spelling_key(_plain(shown[ident], names))
        out.typed_names.append(
            RetailerTypedName(
                name=shown[ident],
                spellings=sorted(spelled, key=lambda s: (-spelled[s], s)),
                events=len(use.events),
                recaps=use.recaps,
                moves_with=shown.get(lead, "") if lead != ident else "",
            )
        )
    out.typed_names.sort(key=lambda n: (-n.events, n.name.casefold()))
    out.combined = _combined_into(source, names, tenant_id)
    chains = [known_chain(n) for n in (label, *shown.values())]
    out.national_chain = any(chains)
    out.moves_as_one = any(hit and hit.chain == TOTAL_WINE for hit in chains)
    return out


# ─── What a page filters with ───────────────────────────────────────


@strawberry.type
class RetailerRename:
    """A name and the retailer row it counts under, when the two are not
    written alike. The website filters some of its lists itself, by the names
    as typed; this is what it needs to agree with the reports."""

    name: str
    retailer: str
    # ``name`` is a whole national chain, however it was typed.
    whole_chain: bool = False


def retailer_renames(
    tenant_id: int, distributor_ids: list[int] | None = None
) -> list[RetailerRename]:
    """The brand's accepted names, each with its retailer row.
    ``distributor_ids`` leaves out names only another agency typed."""
    from events.models import Request, Retailer
    from recaps.chain_names import CHAINS, staff_chain_name

    names = cast(StoreNames, accepted_alias_map(tenant_id))
    if not names.accepted:
        return []
    out = [
        RetailerRename(name=chain, retailer=shown, whole_chain=True)
        for chain in CHAINS
        if (shown := staff_chain_name(chain, names)) != chain
    ]
    # A name staff keep apart from one spelled like it stays its own row.
    typed = [*names.accepted, *(key for key in names._apart if key not in names.accepted)]
    if distributor_ids:
        theirs = Request.objects.filter(
            tenant_id=tenant_id, deleted_at__isnull=True, distributor_id__in=distributor_ids
        ).values_list("retailer_name", flat=True)
        rows = Retailer.objects.filter(tenant_id=tenant_id).values_list("name", flat=True)
        seen = {alias_key(name) for name in (*theirs, *rows)}
        typed = [key for key in typed if key in seen]
    for key in typed:
        row = _row_label(key, "", "", names)
        if row:
            out.append(RetailerRename(name=key, retailer=row))
    return out


def current_retailers(chains: Iterable[str], names: dict[str, str]) -> list[str]:
    """Chosen retailers by the name their row has now. A link or a filter saved
    before two names were combined still holds the old one. ``names`` is the
    brand's ``accepted_alias_map``."""
    from recaps.chain_names import chain_label

    now: dict[str, str] = {}
    for name in chains:
        row = chain_label(name, names) or name
        key = chain_key(row) or alias_key(row)
        # Nobody renamed it: it stays as it was asked for.
        now.setdefault(key, name if key == chain_key(chain_label(name)) else row)
    return list(now.values())


# ─── GraphQL ────────────────────────────────────────────────────────


@strawberry.type
class RetailerNameQueries:
    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def retailer_names(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        retailer: str | None = None,
    ) -> RetailerNames:
        """The names behind one retailer row of the reports, and the retailers
        it can be counted under. Staff only."""
        resolved = await _staff_tenant(info, tenant_id)
        return await sync_to_async(retailer_names)(resolved, retailer)

    @strawberry.field(permission_classes=[IsClientOrSparkAdmin])
    async def retailer_renames(
        self, info: strawberry.Info, tenant_id: strawberry.ID
    ) -> list[RetailerRename]:
        """Which retailer row each combined name counts under, for a list the
        website filters itself. For everyone who can see the brand's reports."""
        from events.distributor_scope import caller_distributor_ids
        from recaps.explain_schema import _scope

        target, _staff = await _scope(info, tenant_id)
        if target is None:
            return []
        distributor_ids = await caller_distributor_ids(info, target)
        return await sync_to_async(retailer_renames)(target, distributor_ids)


def _saved(saved: Saved) -> RetailerNamesSaved:
    return RetailerNamesSaved(**vars(saved))


@strawberry.type
class RetailerNameMutations:
    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def combine_retailer_names(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        retailer: str,
        canonical_name: str,
        names: list[str] | None = None,
        confirm: bool = False,
    ) -> RetailerNamesSaved:
        """Count a retailer, or only some of the names typed for it, under
        another retailer or a new name. Changes the name in reports only."""
        resolved = await _staff_tenant(info, tenant_id)
        try:
            saved = await sync_to_async(combine_names)(
                resolved,
                retailer,
                canonical_name,
                actor=info.context.request.user,
                picked=names,
                confirm=confirm,
            )
        except AliasError as exc:
            return RetailerNamesSaved(ok=False, message=str(exc))
        return _saved(saved)

    @strawberry.mutation(permission_classes=[IsClientOrSparkAdmin])
    async def undo_retailer_names(
        self, info: strawberry.Info, tenant_id: strawberry.ID, undo_id: strawberry.ID
    ) -> RetailerNamesSaved:
        """Put back what one save changed."""
        resolved = await _staff_tenant(info, tenant_id)
        try:
            saved = await sync_to_async(undo_names)(
                resolved, str(undo_id), actor=info.context.request.user
            )
        except AliasError as exc:
            return RetailerNamesSaved(ok=False, message=str(exc))
        return _saved(saved)
