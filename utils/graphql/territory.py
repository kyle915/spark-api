"""Shared normalization and ORM filter helpers for R10 My Territory."""

from __future__ import annotations

from django.db.models import Q


def normalize_states(states: list[str] | None) -> list[str]:
    """Normalize a list of 2-letter US state codes (uppercase, deduped)."""
    if not states:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in states:
        if not isinstance(raw, str):
            continue
        code = raw.strip().upper()
        if len(code) != 2 or not code.isalpha() or code in seen:
            continue
        seen.add(code)
        out.append(code)
    return out


def normalize_chains(chains: list[str] | None) -> list[str]:
    """Normalize retailer chain names: trimmed, each chain once ("HEB" and
    "H-E-B" are one), in the spelling it was first chosen in."""
    from recaps.chain_names import known_chain

    if not chains:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in chains:
        if not isinstance(raw, str):
            continue
        cleaned = " ".join(raw.split()).strip()
        if not cleaned:
            continue
        known = known_chain(cleaned)
        key = known.chain if known else cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return out


def request_states_q(states: list[str] | None, *, prefix: str = "") -> Q | None:
    """State-code filter for ``Request`` querysets."""
    codes = normalize_states(states)
    if not codes:
        return None
    q = Q()
    for code in codes:
        no_state = Q(**{f"{prefix}state__isnull": True})
        q |= (
            Q(**{f"{prefix}state__code__iexact": code})
            | (no_state & Q(**{f"{prefix}location__state__code__iexact": code}))
            | (
                no_state
                & Q(**{f"{prefix}location__isnull": True})
                & (
                    Q(**{f"{prefix}address__icontains": f", {code}"})
                    | Q(**{f"{prefix}address__icontains": f" {code} "})
                )
            )
        )
    return q


def event_states_q(states: list[str] | None, *, prefix: str = "") -> Q | None:
    """State-code filter for ``Event`` (or ``event__``-prefixed) querysets."""
    codes = normalize_states(states)
    if not codes:
        return None
    q = Q()
    for code in codes:
        no_explicit_state = Q(
            **{
                f"{prefix}state__isnull": True,
                f"{prefix}location__isnull": True,
            }
        )
        q |= (
            Q(**{f"{prefix}state__code__iexact": code})
            | Q(**{f"{prefix}location__state__code__iexact": code})
            | Q(**{f"{prefix}retailer__location__state__code__iexact": code})
            | Q(**{f"{prefix}request__state__code__iexact": code})
            | Q(**{f"{prefix}request__location__state__code__iexact": code})
            | (
                no_explicit_state
                & (
                    Q(**{f"{prefix}address__icontains": f", {code}"})
                    | Q(**{f"{prefix}address__icontains": f" {code} "})
                )
            )
        )
    return q


def recap_states_q(
    states: list[str] | None,
    *,
    recap_prefix: str = "",
    event_prefix: str = "event__",
) -> Q | None:
    """State-code filter for ``Recap`` / ``CustomRecap`` querysets."""
    codes = normalize_states(states)
    if not codes:
        return None
    ev_q = event_states_q(codes, prefix=event_prefix)
    q = ev_q if ev_q is not None else Q()
    for code in codes:
        q |= Q(**{f"{recap_prefix}state__code__iexact": code})
    return q


def request_chains_q(chains: list[str] | None, *, prefix: str = "") -> Q | None:
    """Retailer chain filter for ``Request`` querysets.

    The chain filters return the stores the chain's own row in a report
    counts (:mod:`recaps.chain_names`), not every name that contains the text:
    "Target" is not "Target Liquor".
    """
    from recaps.chain_names import chains_q

    names = normalize_chains(chains)
    if not names:
        return None
    return chains_q(
        names,
        names=[f"{prefix}retailer__name", f"{prefix}retailer_name"],
        address=f"{prefix}address",
        tenant=f"{prefix}tenant_id",
    )


def _event_paths(prefix: str) -> dict:
    return {
        "address": f"{prefix}address",
        "tenant": f"{prefix}tenant_id",
        "title": f"{prefix}name",
    }


def _event_names(prefix: str) -> list[str]:
    return [
        f"{prefix}retailer__name",
        f"{prefix}request__retailer__name",
        f"{prefix}request__retailer_name",
    ]


def event_chains_q(chains: list[str] | None, *, prefix: str = "") -> Q | None:
    """Retailer chain filter for ``Event`` (or ``event__``-prefixed) querysets."""
    from recaps.chain_names import chains_q

    names = normalize_chains(chains)
    if not names:
        return None
    return chains_q(names, names=_event_names(prefix), **_event_paths(prefix))


def recap_chains_q(
    chains: list[str] | None,
    *,
    is_custom: bool = False,
    recap_prefix: str = "",
    event_prefix: str = "event__",
) -> Q | None:
    """Retailer chain filter for ``Recap`` / ``CustomRecap`` querysets. The
    recap's own retailer wins over its event's, as in the store reports."""
    from recaps.chain_names import chains_q

    names = normalize_chains(chains)
    if not names:
        return None
    return chains_q(
        names,
        names=[f"{recap_prefix}retailer__name", *_event_names(event_prefix)],
        uncounted=f"{recap_prefix}exclude_from_aggregates" if is_custom else "",
        typed=f"{recap_prefix}typed_store_name" if is_custom else "",
        **_event_paths(event_prefix),
    )
