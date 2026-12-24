"""Event confirmation emails — the "here are your event details" send.

Replicates the confirmation Ignite had been sending Liquid Death BAs by hand,
and puts it on three moments instead of one: when the BA is booked, 24 hours
before, and 3 hours before. All three are the SAME email with a different
opening line, so the BA reads one consistent set of details.

Three things the rest of the stack has taught us, encoded here:

* **The links are read, never hardcoded.** Clock-in/out and recap share the
  tenant's standing ``/checkin/<code>`` page (built from ``Tenant.checkin_code``);
  the training URL is ``Tenant.checkin_training_url`` (falling back to the
  tenant's active ``TrainingHub`` code). Those are live columns other work is
  actively changing, so a literal URL in this module would be correct only
  until the next deploy. Spark and admin hosts are rewritten to
  client.igniteproductions.co before they land in the email — field phones
  have failed to resolve admin. Never mint ``checkin_recap_code`` here: that
  URL is for 3rd-party / agency filers and refuses the clock.

* **Time is instant arithmetic, never a local date.** ``settings.TIME_ZONE`` is
  UTC, so ``timezone.localdate()`` is the UTC date and every naive "now"
  comparison rolls over a day early at 5pm Pacific. ``starts_at`` is an aware
  datetime; "24 hours before" is ``starts_at - 24h`` and is correct in every
  venue timezone without special-casing. The venue timezone is used ONLY to
  render that instant back into the wall-clock the BA reads.

* **The send is at-most-once per (confirmation, stage).** See
  :func:`send_confirmation_stage` — the ledger row is claimed before the email
  goes out, so a sweep running every 15 minutes (or two overlapping runs)
  cannot double-send.

The SKU picker is tenant-specific (Liquid Death keeps the spark-form list;
everyone else reads the live Product catalog, with Torch's onboard list as
a fallback). Everything else here is tenant-generic.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote_plus, urlparse, urlunparse

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from events.models import EventConfirmation, EventConfirmationSend
from tenants.capabilities import (
    matches_liquid_death,
    matches_mark_anthony,
    tenant_confirmation_product_fallback,
    tenant_extra_confirmation_training_resources,
    tenant_prefers_legacy_confirmation_products,
)
from tenants.models import Tenant
from utils.mailer import Envelope, Mailer, may_have_gone_out
from utils.send_once import until_answered
from utils.stored_links import BRAND_HELP_FOLDERS, healed_link

logger = logging.getLogger(__name__)

# This email is the staffing team's, not the product's — it's the one BAs reply
# to about a shift. Set per-envelope ONLY; `settings.DEFAULT_FROM_EMAIL` stays
# the app-wide no-reply@ so nothing else starts sending as staffing@.
CONFIRMATION_FROM_EMAIL = "Ignite Productions <staffing@igniteproductions.co>"
# Where a BA's reply lands. Same mailbox the hand-sent version used.
CONFIRMATION_REPLY_TO = "staffing@igniteproductions.co"

SUPPORT_PHONE = "775.406.0435"
SUPPORT_PHONE_HREF = "+17754060435"

DEFAULT_CHECKIN_BASE_URL = "https://client.igniteproductions.co"
# Field phones have failed to resolve admin. (ERR_NAME_NOT_RESOLVED).
# spark. 301s to client. Never mint either in BA-facing emails.
_RETIRED_FRONTEND_HOSTS = (
    "spark.igniteproductions.co",
    "spark-admin.web.app",
    "spark-new-admin.web.app",
    "admin.igniteproductions.co",
)
_FIELD_HOST = "client.igniteproductions.co"

# The picker prefixes every SKU with its category so a long list stays
# scannable on a phone ("Iced Tea 10mg — Raspberry 10mg 12oz"). The email is
# prose, where the prefix is noise, so it's stripped back to the bare SKU
# for display only.
PRODUCT_CATEGORY_SEPARATOR = " — "


def is_liquid_death_tenant(tenant) -> bool:
    """True for the Liquid Death brand (delegates to ``tenants.capabilities``)."""
    return matches_liquid_death(tenant)


def is_mab_tenant(tenant) -> bool:
    """True for Mark Anthony Brands (delegates to ``tenants.capabilities``)."""
    return matches_mark_anthony(tenant)


def catalog_product_options(tenant) -> list[str]:
    """Live Product rows as ``Type — Name``, matching the LD picker format."""
    from events.models import Product

    pk = getattr(tenant, "pk", None) or getattr(tenant, "id", None)
    if not pk:
        return []
    out: list[str] = []
    seen: set[str] = set()
    rows = (
        Product.objects.filter(tenant_id=pk, is_archived=False)
        .select_related("product_type")
        .order_by("product_type__name", "name")
    )
    for product in rows:
        name = (product.name or "").strip()
        if not name:
            continue
        cat = (getattr(product.product_type, "name", "") or "").strip()
        label = f"{cat}{PRODUCT_CATEGORY_SEPARATOR}{name}" if cat else name
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
    return out


def confirmation_product_options(tenant) -> list[str]:
    """SKU picker values for the Event Confirmation tab.

    Brands that opt into ``tenant_prefers_legacy_confirmation_products`` keep
    their spark-form SKU list authoritative so the picker and public request
    form cannot drift. Every other tenant reads live Product rows first and
    falls back through ``tenant_confirmation_product_fallback`` when unseeded.
    """
    if tenant_prefers_legacy_confirmation_products(tenant):
        from recaps.management.commands.setup_ld_retail_checkin import (
            product_options as ld_product_options,
        )

        return ld_product_options()

    live = catalog_product_options(tenant)
    if live:
        return live

    fallback = tenant_confirmation_product_fallback(tenant)
    if fallback == "torch":
        from tenants.management.commands.onboard_torch_products import (
            torch_product_options,
        )

        return torch_product_options()

    if fallback == "mab":
        from recaps.management.commands.mab_products import mab_product_options

        return mab_product_options()
    return []


# ---------------------------------------------------------------------------
# Formatting — matches the reference email exactly
# ---------------------------------------------------------------------------

def format_event_date(value: datetime | None) -> str:
    """``08/01/2026``. Expects an already-localized datetime."""
    return value.strftime("%m/%d/%Y") if value else ""


def format_event_time(value: datetime | None) -> str:
    """Ignite's clock style: ``1p``, ``10a``, ``5:30p`` — minutes omitted on the
    hour. Same rule as the LD master-tracker mirror (utils.sheets_mirror
    ``_fmt_time_ld``) so the email and the client's sheet read identically."""
    if not value:
        return ""
    suffix = "a" if value.hour < 12 else "p"
    hour12 = value.strftime("%-I")
    if value.minute == 0:
        return f"{hour12}{suffix}"
    return f"{hour12}:{value.strftime('%M')}{suffix}"


def format_time_range(start: datetime | None, end: datetime | None) -> str:
    """``1p - 4p``, or just ``1p`` when there's no end time."""
    left, right = format_event_time(start), format_event_time(end)
    if left and right:
        return f"{left} - {right}"
    return left or right


def display_products(products) -> list[str]:
    """Strip the picker's category prefix for prose display."""
    out: list[str] = []
    for raw in products or []:
        name = str(raw).strip()
        if not name:
            continue
        if PRODUCT_CATEGORY_SEPARATOR in name:
            name = name.split(PRODUCT_CATEGORY_SEPARATOR, 1)[1].strip()
        out.append(name)
    return out


# ---------------------------------------------------------------------------
# Tenant-derived links
# ---------------------------------------------------------------------------

def public_page_base() -> str:
    """Absolute https origin for BA-facing public pages (check-in, training).

    Always client.igniteproductions.co in production. spark. 301s there
    and admin. has failed to resolve on field phones, so neither is minted
    in emails. ``PUBLIC_CHECKIN_BASE_URL`` wins when set to a real public
    host that is not a retired/admin alias.
    """
    raw = (getattr(settings, "PUBLIC_CHECKIN_BASE_URL", "") or "").strip()
    if raw:
        canon = absolute_public_url(raw, allow_relative=False)
        if canon:
            return canon.rstrip("/")
    return DEFAULT_CHECKIN_BASE_URL


def absolute_public_url(raw: str, *, allow_relative: bool = True) -> str:
    """Turn a stored training/check-in value into an email-safe https URL.

    Empty, ``#``, and javascript voids become ``""`` so the template can
    hide the button instead of rendering an unclickable ``<a href="">``.
    Relative paths get the public origin. Retired spark hosts and admin.
    are rewritten onto client.igniteproductions.co.
    """
    value = (raw or "").strip()
    if not value or value in {"#", "javascript:void(0)", "javascript:void(0);"}:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    if value.startswith("/"):
        if not allow_relative:
            return ""
        return public_page_base().rstrip("/") + value
    if not value.startswith(("http://", "https://")):
        value = "https://" + value.lstrip("/")

    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if host in _RETIRED_FRONTEND_HOSTS:
        parsed = parsed._replace(
            scheme="https",
            netloc=_FIELD_HOST,
        )
        value = urlunparse(parsed)
    elif value.startswith("http://") and "igniteproductions.co" in host:
        value = "https://" + value[len("http://"):]
    return value


def checkin_url_for(tenant) -> str:
    """The tenant's standing BA check-in page (clock in/out + recap), or "".

    Built from ``Tenant.checkin_code`` rather than stored on the confirmation:
    the code is a single column an admin can re-mint, and a snapshot taken at
    send time would keep pointing a 24h reminder at a dead link.

    Deliberately ignores ``checkin_recap_code`` — that twin skips the clock and
    is for agency filers, not the BA this confirmation email addresses.
    """
    code = (getattr(tenant, "checkin_code", "") or "").strip()
    if not code:
        return ""
    return f"{public_page_base()}/checkin/{code}"


def recap_url_for(tenant) -> str:
    """Alias of :func:`checkin_url_for` — same standing page files the recap.

    Kept as a named helper so job/assign emails and the Event Confirmation
    GraphQL options keep reading one shared builder.
    """
    return checkin_url_for(tenant)


def recap_preview_url_for(tenant, event_type=None) -> str:
    """No-login, read-only preview of the recap for the tenant's standing link.

    ``/checkin/<code>/preview`` shows every recap question, the photos to take
    and a "before your shift" checklist without identifying the BA or clocking
    anything in (spark-api ``ambassadors/recap_preview.py``). On a brand that
    runs several programs off one link, ``?program=<eventTypeId>`` opens the
    right form; it is added only when it resolves to one of THIS link's
    programs. Empty for a time-sheet-only brand (no recap) or a tenant with no
    check-in code.
    """
    from ambassadors.checkin_web import is_timesheet_only, selectable_event_types

    code = (getattr(tenant, "checkin_code", "") or "").strip()
    if not code or is_timesheet_only(tenant):
        return ""
    url = f"{public_page_base()}/checkin/{code}/preview"
    et_id = getattr(event_type, "id", None)
    if et_id is not None and getattr(event_type, "tenant_id", None) == tenant.id:
        offered = selectable_event_types(tenant)
        if len(offered) > 1 and any(et.id == et_id for et in offered):
            url += f"?program={et_id}"
    return url


def _program_match_key(value) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def confirmation_event_type(confirmation: EventConfirmation, tenant):
    """The program this confirmation is for on ``tenant``'s link, or None.

    The shift's own event type when the admin picked an existing shift;
    otherwise the free-text ``event_type_label`` matched against the brand's
    check-in programs (by event type name or the picker's BA-facing label).
    """
    event = getattr(confirmation, "event", None)
    if (
        event is not None
        and getattr(event, "tenant_id", None) == tenant.id
        and getattr(event, "event_type", None) is not None
    ):
        return event.event_type
    wanted = _program_match_key(confirmation.event_type_label)
    if not wanted:
        return None
    from ambassadors.checkin_web import checkin_program_picker, selectable_event_types

    offered = selectable_event_types(tenant)
    for et in offered:
        if _program_match_key(et.name) == wanted:
            return et
    try:
        options, _ = checkin_program_picker(tenant)
    except Exception:  # noqa: BLE001 — copy config never blocks an email
        options = []
    for opt in options:
        if opt.get("label") and _program_match_key(opt["label"]) == wanted:
            return next((et for et in offered if str(et.id) == opt["id"]), None)
    return None


def public_help_url(raw: str) -> str:
    """``absolute_public_url`` for a training, check-in or prep link.

    One of our own file addresses also becomes a link that does not expire, so
    it opens on public pages and stays good inside an email.
    """
    return healed_link(absolute_public_url(raw), BRAND_HELP_FOLDERS)


def training_url_for(tenant) -> str:
    """The tenant's primary BA reference/training URL as absolute https.

    Prefers ``Tenant.checkin_training_url`` (canonicalized so a relative
    path or a spark host still becomes a tappable email link). Falls back
    to the first pdf/link in ``checkin_resources``, then the tenant's active
    ``TrainingHub`` code — ``setup_ld_training`` mints the hub but does not
    always copy the URL onto the tenant, and an empty variable would render
    an unclickable button.
    """
    stored = public_help_url(getattr(tenant, "checkin_training_url", "") or "")
    if stored:
        return stored
    resources = email_training_resources(tenant, include_legacy=False)
    if resources:
        return resources[0]["url"]
    code = _training_hub_code(tenant)
    if code:
        return f"{public_page_base()}/training/{code}"
    return ""


def email_training_resources(
    tenant, *, include_legacy: bool = True
) -> list[dict]:
    """Ordered pdf/link resources for confirmation-email CTAs.

    Reads ``Tenant.checkin_resources`` (same list the walk-up page shows),
    rewrites hosts onto client., and skips image/QR kinds that do not belong
    in an email button. When the list is empty and ``include_legacy`` is
    True, falls back to a single "Review Training Site" row from
    ``checkin_training_url`` / TrainingHub so tenants without the JSON list
    still get one button.

    Pivot Energy Drink keeps every pdf already on the walk-up (including BA
    Guide) and always gets Retail Sampling FAQ and Product Comparison. Those
    two are the live training PDFs. Famus, Wook, and Alcohol Armor are left
    alone.
    """
    from tenants.models import normalize_checkin_resources

    out: list[dict] = []
    seen: set[str] = set()
    for row in normalize_checkin_resources(
        getattr(tenant, "checkin_resources", None)
    ):
        if row.get("kind") not in ("pdf", "link"):
            continue
        url = public_help_url(row.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        out.append(
            {
                "label": (row.get("label") or "Open guide").strip() or "Open guide",
                "url": url,
                "note": (row.get("note") or "").strip(),
            }
        )
    if out or not include_legacy:
        return _with_sheet_training_extras(tenant, out)

    # Avoid recursion through training_url_for → this helper.
    stored = public_help_url(getattr(tenant, "checkin_training_url", "") or "")
    if stored:
        return _with_sheet_training_extras(
            tenant, [{"label": "Review Training Site", "url": stored, "note": ""}]
        )
    code = _training_hub_code(tenant)
    if code:
        return _with_sheet_training_extras(
            tenant,
            [
                {
                    "label": "Review Training Site",
                    "url": f"{public_page_base()}/training/{code}",
                    "note": "",
                }
            ],
        )
    return _with_sheet_training_extras(tenant, [])


def _with_sheet_training_extras(tenant, resources: list[dict]) -> list[dict]:
    """Append policy-configured confirmation PDFs when the walk-up lacks them.

    Brand-specific extra training buttons are centralized in
    ``tenants.capabilities.tenant_extra_confirmation_training_resources``.
    """
    extras = tenant_extra_confirmation_training_resources(tenant)
    if not extras:
        return resources
    have = {(row.get("url") or "") for row in resources}
    extra_rows: list[dict] = []
    for label, path, note in extras:
        url = absolute_public_url(path)
        if not url or url in have:
            continue
        have.add(url)
        extra_rows.append({"label": label, "url": url, "note": note})
    if not extra_rows:
        return resources
    return [*resources, *extra_rows]


def _with_pivot_training(tenant, resources: list[dict]) -> list[dict]:
    """Back-compat alias — callers should use ``_with_sheet_training_extras``."""
    return _with_sheet_training_extras(tenant, resources)


def _training_hub_code(tenant) -> str:
    pk = getattr(tenant, "pk", None)
    if not pk:
        return ""
    try:
        from academy.models import TrainingHub

        hub = (
            TrainingHub.objects.filter(tenant_id=pk, is_active=True)
            .exclude(code="")
            .order_by("-updated_at")
            .first()
        )
    except Exception:  # noqa: BLE001 — email send must not die on academy
        return ""
    return (getattr(hub, "code", "") or "").strip()


# ---------------------------------------------------------------------------
# Email body
# ---------------------------------------------------------------------------

# The opening line is the ONLY thing that differs between the three sends.
# "tomorrow" / "in a few hours" reuse the wording of the reference email and of
# the existing job reminders, so a BA who gets both doesn't see two voices.
_STAGE_INTRO = {
    EventConfirmation.STAGE_BOOKED: (
        "You're booked for a <strong>{what}</strong> — here are your event "
        "details. Please review them and keep this email handy; we'll send you "
        "a reminder the day before and again a few hours out."
    ),
    EventConfirmation.STAGE_T24: (
        "Just a friendly reminder that you're scheduled for a "
        "<strong>{what}</strong> tomorrow. We're looking forward to seeing you "
        "in action!"
    ),
    EventConfirmation.STAGE_T3: (
        "Just a friendly reminder that you're scheduled for a "
        "<strong>{what}</strong> in a few hours. We're looking forward to "
        "seeing you in action!"
    ),
}


def confirmation_tenants(confirmation: EventConfirmation) -> list:
    """Brands this email may mention.

    ``brand_slugs`` empty means the confirmation's own tenant (Torch, Liquid
    Death, admin-tab sends). A non-empty list is the sheet Brand cell, in
    order, and nothing else is loaded.
    """
    raw = getattr(confirmation, "brand_slugs", None) or []
    if not isinstance(raw, (list, tuple)):
        raw = []
    slugs = [str(slug).strip() for slug in raw if str(slug).strip()]
    if not slugs:
        return [confirmation.tenant]

    found: dict[str, Tenant] = {}
    for tenant in Tenant.objects.filter(slug__in=slugs).order_by("id"):
        found.setdefault(tenant.slug, tenant)
    ordered = []
    missing = []
    for slug in slugs:
        tenant = found.get(slug)
        if tenant is None:
            missing.append(slug)
        else:
            ordered.append(tenant)
    if missing or not ordered:
        raise ValueError(
            "Confirmation brands not found: " + ", ".join(missing or slugs)
        )
    return ordered


def brand_names(tenants) -> list[str]:
    names: list[str] = []
    for tenant in tenants:
        name = (getattr(tenant, "name", "") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def joined_brand_names(names: list[str]) -> str:
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} and {names[1]}"
    return ", ".join(names[:-1]) + ", and " + names[-1]


def _eyebrow_from_names(names: list[str], program: str) -> str:
    parts = [name.upper() for name in names if name]
    if program:
        parts.append(program.upper())
    return " • ".join(parts)


def _what_label(confirmation: EventConfirmation) -> str:
    """``Liquid Death retail sampling`` — brand kept in title case, program
    lowercased so it reads as prose mid-sentence.

    A multi-brand sheet row joins only the brands stored on the confirmation
    (``FAMUS Energy and Wook Water retail sampling``).
    """
    phrase = joined_brand_names(brand_names(confirmation_tenants(confirmation)))
    program = (confirmation.event_type_label or "").strip().lower()
    return " ".join(p for p in (phrase, program) if p) or "shift"


def _subject_lead(confirmation: EventConfirmation) -> str:
    phrase = joined_brand_names(brand_names(confirmation_tenants(confirmation)))
    program = (confirmation.event_type_label or "").strip()
    return " ".join(p for p in (phrase, program) if p) or "Shift"


def _event_title(confirmation: EventConfirmation, date_label, time_label) -> str:
    """``Jewel Osco | 08/01/2026 | 1p - 4p`` — the reference email's one-line
    event identity. Falls back through whatever parts exist."""
    parts = [
        (confirmation.store_name or "").strip(),
        date_label,
        time_label,
    ]
    return " | ".join(p for p in parts if p)


def build_context(confirmation: EventConfirmation, stage: str) -> dict:
    """Template context for one stage of one confirmation."""
    local_start = confirmation.local_start()
    local_end = confirmation.local_end()

    date_label = format_event_date(local_start)
    time_label = format_time_range(local_start, local_end)
    tenants = confirmation_tenants(confirmation)
    names = brand_names(tenants)
    program = (confirmation.event_type_label or "").strip()
    phrase = joined_brand_names(names)
    what = " ".join(p for p in (phrase, program.lower()) if p) or "shift"
    eyebrow = _eyebrow_from_names(names, program)

    address = (confirmation.address or "").strip()
    products = display_products(confirmation.products)

    intro = _STAGE_INTRO.get(stage, _STAGE_INTRO[EventConfirmation.STAGE_BOOKED])
    # One brand uses the original single CTA block (Torch look, unchanged).
    # Several brands repeat that same block once per brand named on the row.
    if len(tenants) > 1:
        brand_blocks = []
        for tenant in tenants:
            url = checkin_url_for(tenant)
            brand_blocks.append(
                {
                    "name": (getattr(tenant, "name", "") or "").strip(),
                    "checkin_url": url,
                    "recap_url": url,
                    "preview_url": recap_preview_url_for(
                        tenant, confirmation_event_type(confirmation, tenant)
                    ),
                    "training_resources": email_training_resources(tenant),
                }
            )
        training_resources: list[dict] = []
        checkin_url = ""
        recap_url = ""
        preview_url = ""
    else:
        tenant = tenants[0]
        brand_blocks = []
        training_resources = email_training_resources(tenant)
        try:
            from academy.readiness import cert_status_for_ba

            st = cert_status_for_ba(
                tenant.id,
                email=(confirmation.ba_email or "").strip(),
            )
            if st.get("hasQuiz") and not st.get("certified") and st.get("trainingUrl"):
                hub_url = st["trainingUrl"]
                if not any(r.get("url") == hub_url for r in training_resources):
                    training_resources = [
                        {
                            "label": "Complete 3-Min Brand Check",
                            "url": hub_url,
                            "note": "Review FAQs & pass the quick brand readiness check before your shift",
                        },
                        *training_resources,
                    ]
        except Exception:  # noqa: BLE001 — confirmation email still sends
            pass
        checkin_url = checkin_url_for(tenant)
        recap_url = checkin_url
        preview_url = recap_preview_url_for(
            tenant, confirmation_event_type(confirmation, tenant)
        )

    store_brief = ""
    try:
        from store_logistics.service import get_store_logistics_note

        for t in tenants:
            tid = getattr(t, "id", None)
            if not tid:
                continue
            notes, _ = get_store_logistics_note(
                int(tid),
                store_name=(confirmation.store_name or "").strip(),
                address=address,
            )
            if (notes or "").strip():
                store_brief = f"Store logistics: {notes.strip()}"
                break
    except Exception:
        store_brief = ""

    return {
        "eyebrow": eyebrow,
        "ba_first_name": (confirmation.ba_name or "").strip().split(" ")[0],
        "intro_html": intro.format(what=what),
        "event_title": _event_title(confirmation, date_label, time_label),
        "date_label": date_label,
        "store_name": (confirmation.store_name or "").strip(),
        "address": address,
        "time_label": time_label,
        "products_label": ", ".join(products),
        "brief": store_brief,
        "map_url": (
            "https://www.google.com/maps/search/?api=1&query="
            + quote_plus(address)
        ) if address else "",
        # Same standing /checkin/<code> URL for both CTAs — that page is how
        # BAs clock in/out and file the recap (Torch: TH-2HRV3D). Multi-brand
        # rows leave these blank and use brand_blocks so only column H's
        # brands render, each through the same button partial.
        "checkin_url": checkin_url,
        "recap_url": recap_url,
        # No-login, read-only recap preview (questions + photos + checklist)
        # so the BA knows what to collect BEFORE clocking in. "" for a
        # time-sheet-only brand, which hides the recap block entirely.
        "preview_url": preview_url,
        "training_resources": training_resources,
        "brand_blocks": brand_blocks,
        # First pdf/link — GraphQL form options + older single-button callers.
        "training_url": (
            training_resources[0]["url"] if training_resources else ""
        ),
        "support_phone": SUPPORT_PHONE,
        "support_phone_href": SUPPORT_PHONE_HREF,
        "from_address": CONFIRMATION_REPLY_TO,
        "release_url": _release_url_for_confirmation(confirmation),
    }


def _release_url_for_confirmation(confirmation: EventConfirmation) -> str:
    """Signed self-serve shift release URL on client.igniteproductions.co."""
    if not getattr(confirmation, "pk", None):
        return ""
    try:
        from jobboard.release import shift_release_url_for

        return shift_release_url_for(confirmation=confirmation)
    except Exception:  # noqa: BLE001 — email rendering must never fail on release link
        logger.warning("shift_release_url_for failed confirmation=%s", confirmation.pk, exc_info=True)
        return ""


def build_subject(confirmation: EventConfirmation) -> str:
    """``Your Liquid Death Retail Sampling – Jewel Osco | 08/01/2026 | 1p - 4p``

    Deliberately IDENTICAL across all three stages so the booked email and both
    reminders thread together in the BA's inbox instead of arriving as three
    unrelated messages about the same shift.
    """
    local_start = confirmation.local_start()
    title = _event_title(
        confirmation,
        format_event_date(local_start),
        format_time_range(local_start, confirmation.local_end()),
    )
    lead = _subject_lead(confirmation)
    return f"Your {lead} – {title}" if title else f"Your {lead}"


class EventConfirmationMailer(Mailer):
    """Sends one stage of one confirmation from the staffing mailbox."""

    def __init__(self, confirmation: EventConfirmation, stage: str) -> None:
        self.confirmation = confirmation
        self.stage = stage

    def envelope(self) -> Envelope:
        return Envelope(
            subject=build_subject(self.confirmation),
            template="events.templates.emails.event_confirmation",
            to_emails=[self.confirmation.ba_email],
            headers={"Reply-To": CONFIRMATION_REPLY_TO},
            from_email=CONFIRMATION_FROM_EMAIL,
            context=build_context(self.confirmation, self.stage),
        )


# ---------------------------------------------------------------------------
# Sending — at-most-once per (confirmation, stage)
# ---------------------------------------------------------------------------

# For staff, when nobody knows whether a booked email arrived.
NO_ANSWER_NOTE = (
    "The mail service did not answer, so the email may not have arrived. Please check."
)


@dataclass
class SendResult:
    stage: str
    sent: bool
    reason: str = ""
    # Handed over, but the mail service did not answer.
    unsure: bool = False

    def __bool__(self) -> bool:  # truthy only when an email actually left
        return self.sent


def send_confirmation_stage(
    confirmation: EventConfirmation,
    stage: str,
    *,
    dry_run: bool = False,
    mailer_class: type[EventConfirmationMailer] = EventConfirmationMailer,
) -> SendResult:
    """Send one stage, exactly once.

    The ledger row is CLAIMED (inserted, attempts incremented) inside a
    transaction before the email is handed to the driver. Two sweeps racing the
    same row therefore can't both send: the unique constraint on
    (confirmation, stage) means one INSERT wins and the loser re-reads a row
    whose attempt is already taken. This ordering trades a vanishingly rare
    lost email (process dies between claim and send) for never double-emailing
    a BA, which is the right way round for a job that runs every 15 minutes.

    A send that fails leaves ``sent_at`` NULL with the error recorded, so a
    later sweep retries it until ``MAX_ATTEMPTS`` rather than dropping it. That
    includes a reminder that may have gone out all the same: the mail service
    knows the same words for the same email, so it arrives once, and a shift that
    was corrected in between is a new email. No sweep retries the booked
    email, so there it counts as sent, with a note in ``last_error``, and staff
    are told to check.
    """
    if dry_run:
        return SendResult(stage=stage, sent=False, reason="dry-run")

    if not (confirmation.ba_email or "").strip():
        return SendResult(stage=stage, sent=False, reason="no-email")

    with transaction.atomic():
        row, created = (
            EventConfirmationSend.objects.select_for_update().get_or_create(
                confirmation=confirmation,
                stage=stage,
                defaults={"to_email": confirmation.ba_email},
            )
        )
        if row.sent_at:
            return SendResult(stage=stage, sent=False, reason="already-sent")
        if not created and row.attempts >= EventConfirmationSend.MAX_ATTEMPTS:
            return SendResult(stage=stage, sent=False, reason="attempts-exhausted")
        if not created and row.attempts > 0 and not row.last_error:
            # Claimed by another run that has not finished (a failure always
            # records last_error). Sending now could email the BA twice.
            return SendResult(stage=stage, sent=False, reason="in-flight")
        row.attempts += 1
        row.to_email = confirmation.ba_email
        # Cleared while this try is in flight so a racing sweep sees it as
        # claimed; a failure below writes it back.
        row.last_error = ""
        row.save(update_fields=["attempts", "to_email", "last_error", "updated_at"])

    try:
        # send_now, not send(): there is no Redis/RQ on Cloud Run, so the queue
        # path would fall back to inline anyway — this just says so plainly.
        with until_answered("event_confirmation_email", str(row.pk)):
            accepted = mailer_class(confirmation, stage).send_now()
    except Exception as exc:  # noqa: BLE001 — recorded, retried on a later sweep
        # An error in the log is what staff are emailed about (utils.error_monitor).
        if may_have_gone_out(exc) and stage == EventConfirmation.STAGE_BOOKED:
            logger.exception(
                "Nobody knows whether the booked email arrived: event "
                "confirmation=%s. Please check.",
                confirmation.id,
            )
            now = timezone.now()
            EventConfirmationSend.objects.filter(pk=row.pk).update(
                sent_at=now,
                last_error=f"{NO_ANSWER_NOTE} {exc}"[:2000],
                updated_at=now,
            )
            return SendResult(stage=stage, sent=True, unsure=True)
        logger.exception(
            "event confirmation send failed confirmation=%s stage=%s",
            confirmation.id, stage,
        )
        EventConfirmationSend.objects.filter(pk=row.pk).update(
            last_error=str(exc)[:2000], updated_at=timezone.now()
        )
        return SendResult(stage=stage, sent=False, reason=f"error: {exc}")

    if accepted is False:
        # The provider answered but did not take the email (Resend returns no
        # id on a bad key or unverified sender instead of raising). Not sent:
        # leave sent_at empty so the next sweep tries again.
        error = "email provider did not accept the message"
        EventConfirmationSend.objects.filter(pk=row.pk).update(
            last_error=error, updated_at=timezone.now()
        )
        if row.attempts >= EventConfirmationSend.MAX_ATTEMPTS:
            # Staff get this one by email (utils.error_monitor).
            logger.error(
                "Giving up on event confirmation=%s stage=%s", confirmation.id, stage
            )
        return SendResult(stage=stage, sent=False, reason=f"error: {error}")

    EventConfirmationSend.objects.filter(pk=row.pk).update(
        sent_at=timezone.now(), last_error="", updated_at=timezone.now()
    )
    logger.info(
        "event confirmation sent confirmation=%s stage=%s",
        confirmation.id, stage,
    )
    return SendResult(stage=stage, sent=True)


def booked_email_unsure(confirmation: EventConfirmation) -> bool:
    """Nobody knows whether the booked email arrived (``NO_ANSWER_NOTE``)."""
    return (
        EventConfirmationSend.objects.filter(
            confirmation_id=confirmation.pk,
            stage=EventConfirmation.STAGE_BOOKED,
            sent_at__isnull=False,
        )
        .exclude(last_error="")
        .exists()
    )


def build_cancellation_context(confirmation: EventConfirmation) -> dict:
    """Template context for a sampling-cancelled email to the BA."""
    local_start = confirmation.local_start()
    local_end = confirmation.local_end()
    date_label = format_event_date(local_start)
    time_label = format_time_range(local_start, local_end)
    what = _what_label(confirmation)
    names = brand_names(confirmation_tenants(confirmation))
    program = (confirmation.event_type_label or "").strip()
    eyebrow = _eyebrow_from_names(names, program)
    address = (confirmation.address or "").strip()
    return {
        "eyebrow": eyebrow,
        "ba_first_name": (confirmation.ba_name or "").strip().split(" ")[0],
        "intro_html": (
            f"Your <strong>{what}</strong> has been cancelled. You no longer "
            f"need to show up for this sampling — sorry for the short notice."
        ),
        "event_title": _event_title(confirmation, date_label, time_label),
        "date_label": date_label,
        "store_name": (confirmation.store_name or "").strip(),
        "address": address,
        "time_label": time_label,
        "support_phone": SUPPORT_PHONE,
        "support_phone_href": SUPPORT_PHONE_HREF,
        "from_address": CONFIRMATION_REPLY_TO,
    }


def build_cancellation_subject(confirmation: EventConfirmation) -> str:
    local_start = confirmation.local_start()
    title = _event_title(
        confirmation,
        format_event_date(local_start),
        format_time_range(local_start, confirmation.local_end()),
    )
    lead = _subject_lead(confirmation)
    return (
        f"Cancelled: Your {lead} – {title}"
        if title
        else f"Cancelled: Your {lead}"
    )


class EventConfirmationCancellationMailer(Mailer):
    """Thin cancel notice to the BA from staffing@ — mirrors confirmation tone."""

    def __init__(self, confirmation: EventConfirmation) -> None:
        self.confirmation = confirmation

    def envelope(self) -> Envelope:
        return Envelope(
            subject=build_cancellation_subject(self.confirmation),
            template="events.templates.emails.event_confirmation_cancelled",
            to_emails=[self.confirmation.ba_email],
            headers={"Reply-To": CONFIRMATION_REPLY_TO},
            from_email=CONFIRMATION_FROM_EMAIL,
            context=build_cancellation_context(self.confirmation),
        )


def send_cancellation_email(confirmation: EventConfirmation) -> None:
    """Email the BA that this sampling is cancelled. Caller owns idempotency."""
    if not (confirmation.ba_email or "").strip():
        raise ValueError("no-email")
    EventConfirmationCancellationMailer(confirmation).send_now()


# ---------------------------------------------------------------------------
# The sweep's queryset
# ---------------------------------------------------------------------------

# How long to wait after the first and the second failed try, so that a short
# outage does not use up all the tries. A run can start a little early.
RETRY_AFTER = {1: timedelta(minutes=9), 2: timedelta(minutes=29)}


def due_reminders(now: datetime | None = None, *, grace_hours: int = 6):
    """(confirmation, stage) pairs whose reminder is due but unsent.

    A stage is due once ``now`` has passed ``starts_at - lead``. The window is
    right-bounded by ``grace_hours`` so a sweep that was down for a while
    doesn't fire a 24h reminder five minutes before the shift — past that the
    reminder is stale and the later stage (or nothing) is the honest outcome.

    A stage whose moment had ALREADY PASSED when the confirmation was created
    never fires. Book a BA three hours before their shift and the booked email
    is the only sensible message: without this guard the sweep would notice
    that ``starts_at - 3h`` is in the past-but-recent window and fire the
    "in a few hours" reminder minutes behind it, and a same-week booking would
    get the "tomorrow" one too.

    Excluded: shifts already started, cancelled rows, rows tied to a cancelled
    or deleted demo, rows whose sender opted out of reminders, and any
    (confirmation, stage) already sent or out of tries. A stage whose send
    failed is due again after ``RETRY_AFTER``, inside the same grace window.
    """
    now = now or timezone.now()

    # A stage is due when now >= starts_at - lead, i.e. starts_at <= now + lead,
    # so nothing beyond the LONGEST lead can possibly be due yet. Bounding the
    # query there keeps a run reading ~a day of rows instead of every future
    # confirmation ever written — this runs every 15 minutes forever.
    horizon = now + timedelta(hours=max(EventConfirmation.STAGE_LEAD_HOURS.values()))

    from events.cancelled import active_event_q

    confirmations = (
        EventConfirmation.objects.select_related("tenant", "timezone")
        .filter(
            # Cancelling the demo itself (events/demo_cancel.py) does not
            # touch the confirmation row, so a confirmation tied to a
            # cancelled or deleted event has to be dropped here too.
            Q(event__isnull=True) | active_event_q("event__"),
            send_reminders=True,
            cancelled_at__isnull=True,
            # Never remind about a shift that has already begun.
            starts_at__gt=now,
            starts_at__lte=horizon,
        )
    )

    # One query for every stage already spoken for, so the per-row check below
    # is a set lookup rather than N queries. The one exception is a try that
    # FAILED (unsent, error recorded) with tries left: that is due again after
    # a wait, instead of the BA never getting the email.
    # send_confirmation_stage enforces the cap again under its row lock.
    waited = Q()
    for tries, wait in RETRY_AFTER.items():
        waited |= Q(attempts=tries, updated_at__lte=now - wait)
    retryable = (
        waited
        & Q(sent_at__isnull=True)
        & Q(attempts__lt=EventConfirmationSend.MAX_ATTEMPTS)
        & ~Q(last_error="")
    )
    claimed = set(
        EventConfirmationSend.objects.filter(confirmation__in=confirmations)
        .exclude(retryable)
        .values_list("confirmation_id", "stage")
    )

    due: list[tuple[EventConfirmation, str]] = []
    for confirmation in confirmations:
        for stage in EventConfirmation.REMINDER_STAGES:
            if (confirmation.id, stage) in claimed:
                continue
            lead = timedelta(
                hours=EventConfirmation.STAGE_LEAD_HOURS[stage]
            )
            fire_at = confirmation.starts_at - lead
            # The booking has to predate the reminder moment for it to mean
            # anything — see the docstring on late bookings.
            if confirmation.created_at and fire_at < confirmation.created_at:
                continue
            if fire_at <= now <= fire_at + timedelta(hours=grace_hours):
                due.append((confirmation, stage))
    return due
