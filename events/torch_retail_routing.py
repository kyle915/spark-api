"""Torch recap recipients.

Retail-approved recaps go to the sales org keyed by the store's state.
Ryan Heuser and Collin Kerrigan (CEO) are off every per-retail-recap blast.
Event, Guerilla and Seeding recaps go only to the field marketing list
(Ryan + the four market managers), never the state reps. The Monday weekly
digest goes to the full retail list, including the weekly-only people.
"""

from __future__ import annotations

import logging

from events.routing import _state_code_from_request, extract_state_code
from events.outbound_policy import apply_outbound_policy
from recaps.recap_types import (
    RECAP_TYPE_EVENT,
    RECAP_TYPE_GUERILLA,
    RECAP_TYPE_ONPREM,
    RECAP_TYPE_RETAIL,
    RECAP_TYPE_SEEDING,
    recap_type_key,
)

logger = logging.getLogger(__name__)

# Always on every retail recap (and on the weekly rollup).
TORCH_RETAIL_ALL_STATES: tuple[tuple[str, str], ...] = (
    ("John Giarrante", "john@torchdrinks.com"),
    ("Doug Wiegard", "doug@torchdrinks.com"),
    ("Liberty Flynn", "liberty@torchdrinks.com"),
)

# State → additional people for that market (managers + their reps).
TORCH_RETAIL_BY_STATE: dict[str, tuple[tuple[str, str], ...]] = {
    "OH": (("Jason Merkle", "jason@torchdrinks.com"),),
    "MO": (
        ("Emma Jones", "emma@torchdrinks.com"),
        ("Brian Watkins", "brian@torchdrinks.com"),
    ),
    "IL": (("Emma Jones", "emma@torchdrinks.com"),),
    "KS": (("Brian Watkins", "brian@torchdrinks.com"),),
    "GA": (("Cesar Vazquez", "cesar@torchdrinks.com"),),
    "NC": (
        ("Cesar Vazquez", "cesar@torchdrinks.com"),
        ("Lucas Dyer", "lucas@torchdrinks.com"),
    ),
    "SC": (
        ("Cesar Vazquez", "cesar@torchdrinks.com"),
        ("Skylar King", "skylar@torchdrinks.com"),
    ),
    "TN": (("Bobby Houk", "bobby@torchdrinks.com"),),
    "FL": (
        ("James Gilbert", "james@torchdrinks.com"),
        ("LeslyAnn Altet", "leslyann@torchdrinks.com"),
        ("Emily McGuire", "emily@torchdrinks.com"),
    ),
    "TX": (
        ("Brad Cooper", "brad@torchdrinks.com"),
        ("Morgan Moore", "morgan@torchdrinks.com"),
    ),
}

# Weekly rollup only — never per-recap.
TORCH_WEEKLY_ONLY: tuple[tuple[str, str], ...] = (
    ("Ryan Heuser", "ryanheuser@torchdrinks.com"),
    ("Collin Kerrigan", "collin@torchenterprise.com"),
)

# Executive daily retail roll-up (digest.TenantDailyRollup default list).
# Ryan here is ryan@ — not Ryan Heuser, who stays on the lists above/below.
TORCH_DAILY_RETAIL_ROLLUP: tuple[tuple[str, str], ...] = (
    ("Ryan", "ryan@torchdrinks.com"),
    ("Matt", "matt@torchdrinks.com"),
    ("Collin Kerrigan", "collin@torchenterprise.com"),
)

# Every Event / Guerilla / Seeding recap — instead of the state reps.
TORCH_FIELD_MARKETING_RECAP: tuple[tuple[str, str], ...] = (
    ("Ryan Heuser", "ryanheuser@torchdrinks.com"),
    ("Alec Aparicio", "alec@torchdrinks.com"),
    ("Brittany Senglin", "brittany@torchdrinks.com"),
    ("Victoria Quintana", "victoria@torchdrinks.com"),
    ("Octavius Jefferson", "octavius@torchdrinks.com"),
)

EXECUTION_RETAIL = RECAP_TYPE_RETAIL
EXECUTION_EVENT = RECAP_TYPE_EVENT
EXECUTION_GUERILLA = RECAP_TYPE_GUERILLA
EXECUTION_SEEDING = RECAP_TYPE_SEEDING

# Ignite ops still CC'd on portal (request-linked) Torch recap mail.
TORCH_RETAIL_IGNITE_OPS: tuple[str, ...] = (
    "events@igniteproductions.co",
    "nevena@igniteproductions.co",
)


def _dedupe_emails(emails: list[str] | tuple[str, ...]) -> list[str]:
    # Torch retail routing always targets Torch tenants — apply central
    # outbound policy (Baesha suppress) without merging always-include.
    return apply_outbound_policy(
        list(emails),
        tenant=None,
        kind="generic",
        merge_internal=False,
    )


def torch_retail_recap_emails(state_code: str | None) -> list[str]:
    """Per-recap Torch retail recipients for a US state. Excludes Ryan."""
    emails = [email for _name, email in TORCH_RETAIL_ALL_STATES]
    code = (state_code or "").strip().upper()
    if code in TORCH_RETAIL_BY_STATE:
        emails.extend(email for _name, email in TORCH_RETAIL_BY_STATE[code])
    return _dedupe_emails(emails)


def torch_field_marketing_recap_emails() -> list[str]:
    """Per-recap recipients for Event / Guerilla / Seeding. No state reps."""
    return _dedupe_emails([email for _name, email in TORCH_FIELD_MARKETING_RECAP])


def torch_recap_execution_type(recap) -> str:
    """Event / Guerilla / Seeding / Retail for a Recap or CustomRecap.

    Same classification as the Recaps list type filter; On-Premise routes as
    retail.
    """
    kind = recap_type_key(recap)
    return EXECUTION_RETAIL if kind == RECAP_TYPE_ONPREM else kind


def torch_weekly_digest_emails() -> list[str]:
    """Full Torch weekly rollup list — all states, every market, and Ryan."""
    emails = [email for _name, email in TORCH_RETAIL_ALL_STATES]
    for people in TORCH_RETAIL_BY_STATE.values():
        emails.extend(email for _name, email in people)
    emails.extend(email for _name, email in TORCH_WEEKLY_ONLY)
    return _dedupe_emails(emails)


def torch_daily_retail_rollup_emails() -> list[str]:
    """Default recipients of the Torch executive daily retail roll-up."""
    return _dedupe_emails([email for _name, email in TORCH_DAILY_RETAIL_ROLLUP])


def state_code_from_event(event) -> str | None:
    """Best-effort 2-letter state from the recap's event / linked request."""
    if event is None:
        return None
    code = extract_state_code(getattr(event, "address", None))
    if code:
        return code
    try:
        state = getattr(event, "state", None)
        if state is not None and getattr(state, "code", None):
            return str(state.code).strip().upper()
    except Exception:
        logger.warning(
            "Failed reading event.state.code for event=%s",
            getattr(event, "id", None),
            exc_info=True,
        )
    try:
        req = getattr(event, "request", None)
        if req is not None:
            return _state_code_from_request(req)
    except Exception:
        logger.warning(
            "Failed reading state code from event.request for event=%s",
            getattr(event, "id", None),
            exc_info=True,
        )
    return None
