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
    """Normalize retailer chain names (trimmed, case-insensitively deduped)."""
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
        key = cleaned.casefold()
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
    """Retailer chain filter for ``Request`` querysets."""
    names = normalize_chains(chains)
    if not names:
        return None
    q = Q()
    for name in names:
        q |= Q(**{f"{prefix}retailer__name__icontains": name}) | Q(
            **{f"{prefix}retailer_name__icontains": name}
        )
    return q


def event_chains_q(chains: list[str] | None, *, prefix: str = "") -> Q | None:
    """Retailer chain filter for ``Event`` (or ``event__``-prefixed) querysets."""
    names = normalize_chains(chains)
    if not names:
        return None
    q = Q()
    for name in names:
        q |= (
            Q(**{f"{prefix}retailer__name__icontains": name})
            | Q(**{f"{prefix}request__retailer__name__icontains": name})
            | Q(**{f"{prefix}request__retailer_name__icontains": name})
        )
    return q


def recap_chains_q(
    chains: list[str] | None,
    *,
    is_custom: bool = False,
    recap_prefix: str = "",
    event_prefix: str = "event__",
) -> Q | None:
    """Retailer chain filter for ``Recap`` / ``CustomRecap`` querysets."""
    names = normalize_chains(chains)
    if not names:
        return None
    ev_q = event_chains_q(names, prefix=event_prefix)
    q = ev_q if ev_q is not None else Q()
    for name in names:
        q |= Q(**{f"{recap_prefix}retailer__name__icontains": name})
        if is_custom:
            q |= Q(**{f"{recap_prefix}typed_store_name__icontains": name})
    return q
