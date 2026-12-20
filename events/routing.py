"""
Per-tenant state-based RMM routing.

When an external request comes in via /spark-form/:slug we look at the
activation address, pick the state, and route the request to the RMM
responsible for that territory. Falls back to "every RMM in the table"
when the state is outside the configured coverage so nothing slips
through.

Prefer env (`LD_RMM_TERRITORY_JSON`, `IGNITE_REVIEW_CC`). When unset,
a legacy in-repo map keeps production routing working. Move to a
per-tenant `RmmTerritory` table when there's a second client that needs
different rules.
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from events.market import parse_address_geo
from tenants.capabilities import ROUTED_TENANT_SLUGS, is_routed_public_form_slug

logger = logging.getLogger(__name__)

# Legacy fallback map (used when LD_RMM_TERRITORY_JSON is unset).
_LEGACY_LIQUID_DEATH_TERRITORY: dict[str, list[str]] = {
    "l.giaccio@liquiddeath.com": [
        "NY", "VT", "MA", "ME", "NH", "RI", "CT", "NJ",
    ],
    "k.williams@liquiddeath.com": [
        "CA", "NV", "AZ", "UT", "CO", "ID", "WY", "OR", "MT", "NM", "HI",
    ],
    "m.cristancho@liquiddeath.com": [
        "FL", "GA", "NC", "VA", "DE", "TN", "KY", "SC", "WV",
    ],
    "ross@liquiddeath.com": [
        "TX", "OK", "AR", "LA", "AL", "MS",
    ],
    "pat@liquiddeath.com": [
        "PA", "MD", "DE", "WA", "AK",
    ],
    # WI (and Midwest) RMM: Timothy Reed. Recap-approved "ready" mail
    # goes to this assigned RMM plus every Liquid Death client-role user.
    "t.reed@liquiddeath.com": [
        "WI", "IL", "IN", "OH", "IA", "MN", "KS", "NE", "MO", "MI", "ND", "SD",
    ],
}

# Laid off (Oct 2026). Kept in the territory map so the LD summary still
# credits their past demos, but never routed to.
LIQUID_DEATH_DEPARTED_RMMS: set[str] = {
    "k.williams@liquiddeath.com",
    "m.cristancho@liquiddeath.com",
    "t.reed@liquiddeath.com",
}

# The remaining RMMs, all together: every public-form Retail Sampling request
# (regions are in flux), and any request in a departed RMM's states. The
# first address becomes the assigned RMM.
LIQUID_DEATH_RETAIL_RMMS: list[str] = [
    "l.giaccio@liquiddeath.com",
    "ross@liquiddeath.com",
    "pat@liquiddeath.com",
]

# Legacy Ignite CC fallback when IGNITE_REVIEW_CC env is unset.
_LEGACY_IGNITE_REVIEW_CC: list[str] = [
    "events@igniteproductions.co",
    "myriant@igniteproductions.co",
    "kyle@igniteproductions.co",
    "nevena@igniteproductions.co",
]

# Addresses to strip from EVERY composed CC list, no matter where they
# came from (IGNITE_REVIEW_CC / legacy CC, settings REQUEST_REVIEW_COPY_EMAILS,
# or the dynamic active-Spark-admin roll-up). nevina@ (note the "i") is a
# stray/typo account that was getting CC'd via the active-Spark-admin
# roll-up; Kyle asked to drop it. nevena@ (the real ops account) stays
# CC'd on every Spark email. madison@ was removed from the Ignite team
# (2026-06-26) — dropped from all Spark email here. taylor@monument-design.co
# is Kyle's creative (2026-08-21): spark-admin so he can look around the admin
# UI, but he must receive NO Spark email — the active-spark-admin roll-up
# would otherwise CC him on every request/approval/shift-status mail.
# Lower-cased for case-insensitive matching.
CC_SUPPRESS_EMAILS: set[str] = {
    "nevina@igniteproductions.co",
    "madison@igniteproductions.co",
    "taylor@monument-design.co",
}


def suppress_cc(emails: list[str]) -> list[str]:
    """Drop any suppressed address from a composed CC list (case-insensitive),
    preserving order and the original casing of the kept entries."""
    return [
        e
        for e in emails
        if (e or "").strip().lower() not in CC_SUPPRESS_EMAILS
    ]


# Standing internal copies on request mail (retail and activation, every
# tenant) and the check-in "Recap submitted" mailer. Merged in code so a
# per-tenant CC column or a Cloud Run env override cannot drop them, and a
# new client picks them up without a data backfill. Not part of the client
# recap-approved recipient set.
ALWAYS_INCLUDE_INTERNAL_EMAILS: tuple[str, ...] = (
    "amiel@igniteproductions.co",
    "julie@igniteproductions.co",
    "agatha@igniteproductions.co",
)


def merge_always_include_internal(
    emails: list[str] | tuple[str, ...],
    *,
    exclude_email: str | None = None,
) -> list[str]:
    """Append ``ALWAYS_INCLUDE_INTERNAL_EMAILS``, preserving earlier order.

    ``exclude_email`` (usually the To: recipient) is left off so someone
    who already receives the message is not copied a second time.
    Case-insensitive. Existing addresses are not removed or reordered.
    """
    skip = (exclude_email or "").strip().lower()
    out: list[str] = []
    seen: set[str] = set()
    for raw in (*emails, *ALWAYS_INCLUDE_INTERNAL_EMAILS):
        email = (raw or "").strip()
        if not email:
            continue
        key = email.lower()
        if key in seen or key == skip:
            continue
        seen.add(key)
        out.append(email)
    return out

# Tenants where we apply the territory map live in `tenants.capabilities`.
_ = ROUTED_TENANT_SLUGS

def _parse_territory_json(raw: str) -> dict[str, list[str]]:
    """Parse `{ "email@brand.com": ["NY", "NJ"], ... }` from env."""
    if not (raw or "").strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.error("LD_RMM_TERRITORY_JSON is not valid JSON — ignoring")
        return {}
    if not isinstance(data, dict):
        logger.error("LD_RMM_TERRITORY_JSON must be a JSON object — ignoring")
        return {}
    out: dict[str, list[str]] = {}
    for email, states in data.items():
        if not isinstance(email, str) or not email.strip():
            continue
        if not isinstance(states, list):
            continue
        cleaned = [str(s).strip().upper() for s in states if str(s).strip()]
        out[email.strip().lower()] = cleaned
    return out


@lru_cache(maxsize=1)
def liquid_death_territory() -> dict[str, list[str]]:
    """Lower-cased email → list of state abbreviations the RMM owns."""
    if "LD_RMM_TERRITORY_JSON" in os.environ:
        territory = _parse_territory_json(os.environ.get("LD_RMM_TERRITORY_JSON", ""))
        if territory:
            return territory
        logger.warning(
            "LD_RMM_TERRITORY_JSON is set but empty/invalid — using legacy map"
        )
    else:
        logger.warning(
            "LD_RMM_TERRITORY_JSON unset — using legacy in-repo territory map; "
            "stamp Cloud Run via Set LD RMM routing env workflow"
        )
    return {k: list(v) for k, v in _LEGACY_LIQUID_DEATH_TERRITORY.items()}


def ignite_review_cc() -> list[str]:
    """Ignite admins that always get CC'd on routing / approval mail."""
    if "IGNITE_REVIEW_CC" in os.environ:
        configured = getattr(settings, "IGNITE_REVIEW_CC", None)
        if configured:
            return [e.strip() for e in configured if (e or "").strip()]
        return ["events@igniteproductions.co"]
    return list(_LEGACY_IGNITE_REVIEW_CC)


def extract_state_code(address: str | None) -> str | None:
    """2-letter US state code for an address, or None.

    Same parser as the Master Tracker market (``events.market``): only a
    state at the end of the address counts — the last comma segment that is
    just a state ("Columbia, Missouri", "EDMOND, OK, 73034", "BROOKHAVEN,
    GA30319") or a code / name at the very end ("Tempe AZ 85282", "WOLFEBORO
    NH 3894"). A street name never reads as a state ("13657 Washington St",
    "Peachtree Rd NE").

    None means "route manually" (see `_state_code_from_request`).
    """
    return parse_address_geo(address).state_code


def _state_code_from_request(request) -> str | None:
    """Try every signal we have to determine a 2-letter state code.

    REQ-925 surfaced the failure mode that motivated this: the public
    form was submitted with an incomplete address ("1608 Broadway St",
    no city/state/zip), so `extract_state_code` returned None and the
    territory fanout sent the email to every LD reviewer with Lauren
    (first key in the dict) as the nominal owner. The fix is to try
    progressively-broader sources of state info before giving up:

        1. address regex   (fastest, exact)
        2. request.state   (set explicitly by some import paths)
        3. request.location.state                 (manual venue picker)
        4. request.retailer.location.state        (chain store HQ)

    Each step is wrapped in a broad try/except — we never want a stale
    relation or a missing FK to crash request creation. Returns None
    when no signal yields a state, which `territory_emails_for_state`
    then handles by routing to Ignite-only for manual triage.
    """
    code = extract_state_code(getattr(request, "address", None))
    if code:
        return code
    try:
        if request.state and request.state.code:
            return request.state.code.upper()
    except Exception:
        logger.warning(
            "routing: failed reading request.state for request=%s",
            getattr(request, "id", None),
            exc_info=True,
        )
    try:
        if request.location and request.location.state and request.location.state.code:
            return request.location.state.code.upper()
    except Exception:
        logger.warning(
            "routing: failed reading request.location.state for request=%s",
            getattr(request, "id", None),
            exc_info=True,
        )
    try:
        if (
            request.retailer
            and request.retailer.location
            and request.retailer.location.state
            and request.retailer.location.state.code
        ):
            return request.retailer.location.state.code.upper()
    except Exception:
        logger.warning(
            "routing: failed reading request.retailer.location.state for request=%s",
            getattr(request, "id", None),
            exc_info=True,
        )
    return None


def territory_emails_for_state(tenant_slug: str, state_code: str | None) -> list[str]:
    """Return the list of LD-side reviewer emails for a given state.

    If `state_code` is None or not covered by any reviewer, returns an
    empty list — `assign_rmm_for_request` then sets rmm_asigned to None
    and the mailer routes to Ignite-only for manual re-routing. We used
    to fan out to every reviewer here, which produced false positives
    like "Lauren got REQ-925 even though the address didn't parse a
    state" (she's first in dict-insertion order so she became the
    nominal owner). Routing to Ignite-only instead surfaces the
    problem to the team that can actually fix it, rather than spamming
    every LD RMM with a request they don't own."""
    if not is_routed_public_form_slug(tenant_slug):
        return []
    state_code = (state_code or "").upper()
    owners = [
        email
        for email, states in liquid_death_territory().items()
        if state_code in states
    ]
    matched = [e for e in owners if e not in LIQUID_DEATH_DEPARTED_RMMS]
    if matched:
        return matched
    if owners:
        return list(LIQUID_DEATH_RETAIL_RMMS)
    logger.info(
        "No RMM territory match for tenant=%s state=%s — routing to Ignite only",
        tenant_slug,
        state_code or "<unknown>",
    )
    return []


def _is_retail_sampling(request) -> bool:
    request_type = getattr(request, "request_type", None)
    return "retail" in (getattr(request_type, "name", "") or "").lower()


def public_form_rmm_emails(tenant_slug: str, request) -> list[str]:
    """TO list for a public-form request on a routed tenant ([] = Ignite-only triage)."""
    if not is_routed_public_form_slug(tenant_slug):
        return []
    if _is_retail_sampling(request):
        return list(LIQUID_DEATH_RETAIL_RMMS)
    return territory_emails_for_state(tenant_slug, _state_code_from_request(request))


@sync_to_async
def assign_rmm_for_request(request, tenant_slug: str) -> tuple[object | None, list[str]]:
    """Pick the RMM for this request and assign it. Returns (user, all_to_emails).

    1. Try every state signal on the request (address, request.state,
       location.state, retailer.location.state).
    2. Map to one or more reviewer emails per the territory table.
    3. Look up the user row for the first match, set rmm_asigned.
    4. Return that user plus the full list of TO addresses so the
       mailer can address everyone in the territory.

    When no state can be determined, returns (None, []) — the caller is
    responsible for falling back to Ignite-only with a note in the
    email subject so the team knows to re-route manually.

    Persists via a queryset ``.update()`` (no post_save signal) — same
    reasoning as ``route_request_sync``: the external-form create mutation
    that calls this always runs ``route_request_sync`` + one explicit
    ``upsert_request_row`` right after, and that final call is what should
    reach the sheet. Firing the sheet-mirror signal here too meant every
    external request wrote the sheet row twice in quick succession (once
    with rmm set but state still blank, once fully populated) — harmless
    on its own, but on a routed tenant with real traffic it burns 2x the
    Sheets API calls per request and occasionally cost the final, correct
    write its turn under the per-minute quota, so the request silently
    never got a row at all.
    """
    from tenants.models import User, Tenant
    from events import models as event_models

    # Tenant-level override: when an admin has set a "default recipient for
    # external requests" on the Team page, route EVERY public-form request
    # to that user regardless of territory. `tenant_slug` is the
    # request_url_name from the public form URL (fall back to slug).
    tenant = (
        Tenant.objects.filter(
            Q(request_url_name=tenant_slug) | Q(slug=tenant_slug)
        )
        .select_related("default_external_rmm")
        .first()
    )
    if tenant and tenant.default_external_rmm_id and tenant.default_external_rmm:
        rmm = tenant.default_external_rmm
        request.rmm_asigned_id = rmm.id
        event_models.Request.objects.filter(pk=request.pk).update(
            rmm_asigned_id=rmm.id, updated_at=timezone.now()
        )
        return rmm, ([rmm.email] if rmm.email else [])

    emails = public_form_rmm_emails(tenant_slug, request)
    if not emails:
        return None, []
    primary_email = emails[0]
    user = (
        User.objects.filter(email__iexact=primary_email, is_active=True).first()
        or User.objects.filter(email__iexact=primary_email).first()
    )
    if user:
        request.rmm_asigned_id = user.id
        event_models.Request.objects.filter(pk=request.pk).update(
            rmm_asigned_id=user.id, updated_at=timezone.now()
        )
    return user, emails


def _state_for_code(code: str | None):
    """Look up the State row for a 2-letter code (case-insensitive).

    Returns None when the code is empty or unknown to the State table."""
    if not code:
        return None
    from events import models as event_models

    return (
        event_models.State.objects.filter(code__iexact=code).order_by("id").first()
    )


def compute_request_routing(request):
    """READ-ONLY: determine the state + territory RMM this request *should*
    have, without persisting anything.

    This is the shared brain behind both the create-time hook and the
    backfill's dry-run. It mirrors `assign_rmm_for_request`'s logic — the
    tenant-level ``default_external_rmm`` override wins, otherwise the
    per-state territory map (LD only today) — but writes nothing and sends
    no email.

    Returns ``(assigned_user_or_None, state_code_or_None, state_obj_or_None)``.
    """
    from tenants.models import Tenant, User

    state_code = _state_code_from_request(request)
    state_obj = _state_for_code(state_code) if state_code else None

    assigned = None
    if request.tenant_id:
        tenant = (
            Tenant.objects.filter(id=request.tenant_id)
            .select_related("default_external_rmm")
            .first()
        )
        if tenant:
            if tenant.default_external_rmm_id and tenant.default_external_rmm:
                # Tenant-wide override — every unrouted request goes here.
                assigned = tenant.default_external_rmm
            else:
                slug = tenant.request_url_name or tenant.slug
                emails = territory_emails_for_state(slug, state_code)
                if emails:
                    assigned = (
                        User.objects.filter(
                            email__iexact=emails[0], is_active=True
                        ).first()
                        or User.objects.filter(email__iexact=emails[0]).first()
                    )
    return assigned, state_code, state_obj


def route_request_sync(request) -> tuple[object | None, str | None, bool]:
    """Synchronous, signal-free RMM routing + state stamping for ONE request.

    Parity with the public-form `assign_rmm_for_request`, but for
    INTERNALLY-created requests and the backfill: it stamps ``request.state``
    from the address (so the Tracker "Market" column and the linked-sheet
    "State" column populate) and assigns the territory RMM (so the row lands
    in that RMM's filtered sheet view) — WITHOUT sending any territory email.

    Only fills BLANKS — an already-set ``state``/``rmm_asigned`` is left
    untouched, so it's idempotent and safe to re-run. Persists via a queryset
    ``.update()`` so it does NOT fire the Request post_save signal; the caller
    must re-sync the sheet exactly once (``upsert_request_row``) afterward.

    Returns ``(assigned_user_or_None, resolved_state_code_or_None, changed)``
    where ``changed`` is True iff a field was actually written (lets callers
    skip a redundant sheet re-sync when nothing changed).
    """
    from django.utils import timezone
    from events import models as event_models

    assigned, state_code, state_obj = compute_request_routing(request)

    updates: dict = {}
    if not request.state_id and state_obj is not None:
        # Set the relation (not just the id) so an in-memory caller — e.g. the
        # post_save sheet mirror — reads request.state.code without a re-fetch.
        request.state = state_obj
        updates["state_id"] = state_obj.id
    if not request.rmm_asigned_id and assigned is not None:
        request.rmm_asigned = assigned
        updates["rmm_asigned_id"] = assigned.id

    if updates:
        updates["updated_at"] = timezone.now()
        event_models.Request.objects.filter(pk=request.pk).update(**updates)

    return assigned, state_code, bool(updates)


def __getattr__(name: str):
    """Lazy exports for code that still does ``from events.routing import X``.

    Returns env-backed values when configured, else the legacy in-repo map.
    """
    if name == "LIQUID_DEATH_TERRITORY":
        return liquid_death_territory()
    if name == "IGNITE_REVIEW_CC":
        return ignite_review_cc()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
