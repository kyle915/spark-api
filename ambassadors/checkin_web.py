"""Public web check-in — the service layer behind ``/api/public/checkin/*``.

A BA opens a shareable per-event link (``/checkin/<walkup_code>``), identifies
themselves (name + phone, email optional), clocks in, works, clocks out, and
files the event's full custom-template recap — all in the browser, no login and
no app. It's the web twin of the mobile walk-up flow (``ambassadors/walkup.py``
+ ``spark-mobile`` ``WalkupCodeScreen``/``RecapSubmitScreen``) and reuses the
same primitives:

* the event's ``walkup_code`` is the link (an admin generates it — walk-ups must
  be enabled for the event);
* a self-identified BA becomes an inactive Ambassador + a ``source=walkup``
  ``AmbassadorEvent`` that stays ``is_approved=False`` until an admin confirms it
  in the Walk-ups queue, so nothing counts in KPI/payroll until reviewed;
* clock in/out are plain ``Attendance`` rows;
* the recap is a normal ``CustomRecap`` (created_by = the BA's own user), so it
  lands in the recap list / dashboards exactly like an app-filed one.

Everything here is pure-sync so the public sync views (``events/checkin_views``)
can call it directly. The only post-submit work — the data-quality guard and the
admin/crew "recap ready" notification — is offloaded to a fresh thread (never
``asyncio.run()`` on the caller's thread) with ``fresh_db_connection`` hygiene so
a nested thread-sensitive DB write can't deadlock the ASGI worker or reuse a
Cloud SQL connection the request-boundary signals never recycle.
"""
from __future__ import annotations

import hashlib
import logging
import re
import secrets

from datetime import date as date_cls, datetime, timedelta, timezone as dt_timezone

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone as dj_tz
from django.utils.dateparse import parse_datetime

from events.torch_portal import is_torch_tenant
from tenants.capabilities import (
    matches_feel_free,
    tenant_auto_labels_multi_shift_recap,
)
from tenants.models import normalize_checkin_resources
from recaps import co_activation
from recaps.field_conditions import apply_conditions
from recaps.photo_reuse import normalize_content_sha256
from recaps.saved_text import clear_saved_text
from recaps.fresh_vintage import inject_roadshow_calcs
from utils.deep_links import with_tenant

logger = logging.getLogger(__name__)
User = get_user_model()


# --------------------------------------------------------------------------
# Event + code resolution
# --------------------------------------------------------------------------
def _log_refused(what: str, refused: list) -> None:
    """One line for all of them: a request can send thousands."""
    if refused:
        logger.warning(
            "checkin recap: rejected %d out-of-scope %s, the first is %.80s",
            len(refused), what, refused[0],
        )


def resolve_event_by_code(code: str):
    """Resolve a walk-up code to its Event (or ``None``). Enforces the code's
    expiry, matching the mobile ``resolve_walkup_code`` contract."""
    from events.models import Event

    clean = (code or "").strip().upper()
    if not clean:
        return None
    event = (
        Event.objects.select_related("tenant", "request", "retailer", "location", "state", "timezone", "event_type")
        .filter(walkup_code__iexact=clean)
        .first()
    )
    if not event:
        return None
    exp = getattr(event, "walkup_code_expires_at", None)
    if exp and exp < dj_tz.now():
        return None
    return event


# --------------------------------------------------------------------------
# Template resolution + serialization
# --------------------------------------------------------------------------
def resolve_template_for_event(event):
    """The recap template for an event — mirrors the resolution order in
    ``events/types.py::custom_recap_template`` (direct FK → template of a recap
    already filed for this event → tenant+event_type match → tenant's sole
    (non-activation) template) so the web check-in renders the SAME template
    as app + desktop."""
    from recaps.models import CustomRecap, CustomRecapTemplate

    tenant = getattr(event, "tenant", None)
    if tenant is None and getattr(event, "tenant_id", None):
        from tenants.models import Tenant

        tenant = Tenant.objects.filter(id=event.tenant_id).first()
    if is_unbranded_photos_only_checkin(tenant) and getattr(event, "tenant_id", None):
        tenant_qs = CustomRecapTemplate.objects.filter(tenant_id=event.tenant_id)
        if getattr(event, "event_type_id", None):
            photo_tpl = (
                tenant_qs.filter(event_type_id=event.event_type_id)
                .order_by("-id")
                .first()
            )
            if photo_tpl is not None:
                return photo_tpl
        latest_tpl = tenant_qs.order_by("-id").first()
        if latest_tpl is not None:
            return latest_tpl

    if getattr(event, "custom_recap_template_id", None):
        return CustomRecapTemplate.objects.filter(
            id=event.custom_recap_template_id
        ).first()
    if not event.tenant_id:
        return None
    existing_tpl_id = (
        CustomRecap.objects.filter(event_id=event.id)
        .order_by("-id")
        .values_list("custom_recap_template_id", flat=True)
        .first()
    )
    if existing_tpl_id:
        tpl = CustomRecapTemplate.objects.filter(id=existing_tpl_id).first()
        if tpl:
            return tpl
    tenant_qs = CustomRecapTemplate.objects.filter(tenant_id=event.tenant_id)
    if getattr(event, "event_type_id", None):
        match = tenant_qs.filter(event_type_id=event.event_type_id).order_by("id").first()
        if match:
            return match
    from recaps.template_fallback import fallback_template

    return fallback_template(tenant_qs)


def _product_payload(product) -> dict | None:
    """Serialize one Product for the public check-in template payload."""
    from utils.stored_links import CATALOG_PICTURE_FOLDERS, saved_file_url

    name = getattr(product, "name", None)
    if not name:
        return None
    image_url = None
    field_file = getattr(product, "image", None)
    if field_file:
        try:
            blob = field_file.name
        except Exception:  # noqa: BLE001
            blob = str(field_file)
        try:
            image_url = saved_file_url(blob, CATALOG_PICTURE_FOLDERS)
        except Exception:  # noqa: BLE001
            image_url = None
    product_type = getattr(product, "product_type", None)
    category = getattr(product_type, "name", None) if product_type else None
    return {
        "id": str(product.id),
        "name": name,
        "imageUrl": image_url,
        "category": category,
    }


def _template_product_types(tpl) -> list[str] | None:
    """Return ``layout.productsSampledProductTypes`` from ``tpl`` if configured."""
    layout = getattr(tpl, "layout", None) if tpl is not None else None
    if not isinstance(layout, dict):
        return None
    from recaps.products_sampled import PRODUCTS_SAMPLED_TYPES_KEY

    raw = layout.get(PRODUCTS_SAMPLED_TYPES_KEY)
    if not isinstance(raw, list) or not raw:
        return None
    cleaned = [str(t).strip() for t in raw if str(t).strip()]
    return cleaned or None


def _event_products(event, product_types: list[str] | None = None):
    """Per-SKU sampling list for the event.

    Prefer the Request's products (same source as ``shiftContext``). Standing
    walk-ups often have no RequestProduct rows — fall back to the tenant's
    Product catalog (scoped to ``product_types`` when the template declares
    ``layout.productsSampledProductTypes``) so BA can counts still land on
    CustomRecapProductSample (Liquid Death Products Sampled pills → Spark
    Product Samples grid).
    """
    from events.models import Product, RequestProduct

    out = []
    request = getattr(event, "request", None)
    if request is not None:
        rp_qs = (
            RequestProduct.objects.select_related("product", "product__product_type")
            .filter(request=request, product__is_archived=False)
            .order_by("id")
        )
        for rp in rp_qs:
            product = getattr(rp, "product", None)
            if product is None:
                continue
            row = _product_payload(product)
            if row is not None:
                out.append(row)
        if out:
            return out

    tenant = getattr(event, "tenant", None)
    if tenant is None:
        return []
    for product in (
        Product.objects.select_related("product_type")
        .filter(tenant_id=tenant.id, is_archived=False)
        .order_by("product_type__name", "name", "id")
    ):
        row = _product_payload(product)
        if row is not None:
            out.append(row)
    if product_types and out:
        wanted = {str(t).strip().lower() for t in product_types if str(t).strip()}
        if wanted:
            scoped = [
                row
                for row in out
                if (row.get("category") or "").strip().lower() in wanted
            ]
            if scoped:
                return scoped
    return out


# Sections a 3rd-party recap-only link (Torch TH-AGENCY) never shows: the
# agency's sign-ups aren't first-party data, and its recaps stay out of totals.
RECAP_ONLY_HIDDEN_SECTIONS = frozenset({"Email Data Collection"})


def strip_recap_only_sections(template: dict | None) -> dict | None:
    """``template`` (a :func:`serialize_template` payload) minus the sections
    a recap-only link hides. Returns a new dict; the input is left alone."""
    if not isinstance(template, dict):
        return template
    sections = template.get("sections") or []
    return {
        **template,
        "sections": [
            s for s in sections if (s.get("name") or "") not in RECAP_ONLY_HIDDEN_SECTIONS
        ],
    }


def _line_labelled_sold_names(tenant_id: int, sections: list[dict]) -> set[str]:
    """The form's "Units sold: <line> — <product>" fields, lower-case. Check-in
    writes those for a name that two product lines share."""
    from events.event_confirmations import PRODUCT_CATEGORY_SEPARATOR
    from recaps.shared_names import SharedNames

    prefix = "units sold: "
    found = {
        (f.get("name") or "").strip().lower() for sec in sections for f in sec.get("fields") or []
    }
    found = {n for n in found if n.startswith(prefix) and PRODUCT_CATEGORY_SEPARATOR in n}
    if not found:
        return set()
    names = SharedNames.for_tenant(tenant_id)
    read = {n: names.read(n.removeprefix(prefix)) for n in found}
    return {
        n for n, written in read.items()
        if written is not None and written.line is not None and written.name in names
    }


def serialize_template(event) -> dict | None:
    """Shape the event's custom recap template for the public page: sections in
    order, each with its fields (type / options / required) in order. Field ids
    are plain integers (not Relay global ids) — the submit endpoint looks them
    up by id scoped to the template. ``None`` when the event has no template."""
    tpl = resolve_template_for_event(event)
    if tpl is None:
        return None

    sections, include_products = _template_sections(tpl)
    from recaps.sample_qty import sample_qty_labels

    layout = tpl.layout if isinstance(getattr(tpl, "layout", None), dict) else {}
    product_sales_enabled = bool(layout.get("productSales"))
    tpl_product_types = _template_product_types(tpl)
    products = (
        _event_products(event, product_types=tpl_product_types)
        if (include_products or product_sales_enabled)
        else []
    )
    if product_sales_enabled and products:
        # Auto-managed per-SKU sold fields ("Units sold: <SKU>") are filled via
        # the dynamic per-SKU sales grid on check-in rather than as duplicate
        # raw inputs in template sections.
        auto_sold_names = {
            f"units sold: {(p.get('name') or '').strip().lower()}"
            for p in products
            if (p.get("name") or "").strip()
        } | _line_labelled_sold_names(event.tenant_id, sections)
        filtered_sections: list[dict] = []
        for sec in sections:
            kept_fields = [
                f
                for f in (sec.get("fields") or [])
                if (f.get("name") or "").strip().lower() not in auto_sold_names
            ]
            if kept_fields:
                filtered_sections.append({**sec, "fields": kept_fields})
        sections = filtered_sections

    qty_label, qty_total_label = sample_qty_labels(tpl)
    return {
        "id": str(tpl.id),
        "name": tpl.name,
        "productSamples": bool(tpl.product_samples),
        "productSales": product_sales_enabled,
        "sampleQtyLabel": qty_label,
        "sampleQtyTotalLabel": qty_total_label,
        "sections": sections,
        "products": products,
        # Section names asked once PER BRAND on a multi-brand activation.
        "coBrandSections": [
            s["name"]
            for s in sections
            if s["name"].strip().lower() in co_activation.co_brand_section_names(tpl)
        ],
    }


def _template_sections(tpl) -> tuple[list[dict], bool]:
    """``(sections, wants_product_counts)`` for one template, in form order."""
    from events.models import Product
    from recaps.models import CustomField
    from recaps.product_choice_fields import (
        catalog_keys_for_products,
        is_product_choice_field,
        option_in_catalog,
    )
    from recaps.products_sampled import (
        is_products_sampled_field,
        resolve_products_sampled_options,
    )
    from tenants.models import Tenant

    fields = list(
        CustomField.objects.filter(custom_recap_template_id=tpl.id)
        .select_related("custom_field_type", "recap_section")
        .order_by("recap_section__order", "recap_section__id", "order", "id")
    )
    tpl_product_types = _template_product_types(tpl)
    tpl_tenant = None
    if getattr(tpl, "tenant_id", None):
        cached_tenant = tpl.__dict__.get("tenant")
        if cached_tenant is not None:
            tpl_tenant = cached_tenant
        else:
            tpl_tenant = (
                Tenant.objects.filter(pk=tpl.tenant_id)
                .only("id", "name", "slug")
                .first()
            )
    archived_keys: set[str] = set()
    all_catalog_keys: set[str] = set()
    if getattr(tpl, "tenant_id", None):
        all_prods = list(
            Product.objects.filter(tenant_id=tpl.tenant_id).select_related(
                "product_type"
            )
        )
        archived_prods = [p for p in all_prods if getattr(p, "is_archived", False)]
        if archived_prods:
            archived_keys = catalog_keys_for_products(archived_prods)
            all_catalog_keys = catalog_keys_for_products(all_prods)

    # Group into sections preserving the queryset's (section-ordered) order.
    sections: list[dict] = []
    by_section: dict[int, dict] = {}
    for f in fields:
        sec = f.recap_section
        sec_id = sec.id if sec else 0
        if sec_id not in by_section:
            entry = {
                "id": str(sec_id),
                "name": (sec.name if sec else "Details"),
                "fields": [],
            }
            by_section[sec_id] = entry
            sections.append(entry)
        ftype = (getattr(f.custom_field_type, "name", "") or "text").lower()
        raw_opts = list(f.options or [])
        if is_products_sampled_field(f.name) and (
            tpl_product_types or not raw_opts
        ):
            resolved_opts = resolve_products_sampled_options(
                field_name=f.name,
                tenant=tpl_tenant,
                stored=raw_opts,
                product_types=tpl_product_types,
            )
        elif archived_keys and is_product_choice_field(
            name=f.name,
            type_name=ftype,
            options=raw_opts,
            catalog_keys=all_catalog_keys,
        ):
            resolved_opts = [
                o for o in raw_opts if not option_in_catalog(o, archived_keys)
            ]
        else:
            resolved_opts = raw_opts
        by_section[sec_id]["fields"].append(
            {
                "id": str(f.id),
                "name": f.name,
                "required": bool(f.required),
                "type": ftype,
                "options": resolved_opts,
                "placeholder": (getattr(f, "placeholder", None) or "") or "",
            }
        )

    apply_conditions(tpl, [f for section in sections for f in section["fields"]])

    has_products_sampled_pills = any(
        is_products_sampled_field(f.name)
        and "multi" in (getattr(f.custom_field_type, "name", "") or "").lower()
        for f in fields
    )
    return sections, bool(tpl.product_samples) or has_products_sampled_pills


def serialize_co_brand_options(event) -> dict | None:
    """Sibling brands a BA can add to this activation's recap, or None.

    Each brand carries ONLY its per-brand sections (its own field ids) and
    its own Product catalog; shared sections are answered once on the host
    form. ``requestedTenantIds`` pre-selects co-brands named on the request.
    """
    tenant = getattr(event, "tenant", None)
    template = resolve_template_for_event(event)
    if tenant is None or not co_activation.offers_co_brands(event, template):
        return None
    from events.models import Product

    program = co_activation.program_name_for(event, template)
    brands = []
    for sibling in co_activation.group_siblings(tenant):
        tpl = co_activation.sibling_template(sibling, program)
        if tpl is None:
            continue
        per_brand = co_activation.co_brand_section_names(tpl)
        sections, _ = _template_sections(tpl)
        products = [
            row
            for row in (
                _product_payload(p)
                for p in Product.objects.select_related("product_type")
                .filter(tenant_id=sibling.id, is_archived=False)
                .order_by("product_type__name", "name", "id")
            )
            if row is not None
        ]
        brands.append(
            {
                "tenantId": str(sibling.id),
                **_brand_payload(sibling),
                "templateId": str(tpl.id),
                "sections": [
                    s for s in sections if s["name"].strip().lower() in per_brand
                ],
                "products": products,
                "requestedProductIds": [
                    str(pid)
                    for pid in co_activation.request_co_brand_product_ids(
                        event, sibling.id
                    )
                ],
            }
        )
    if not brands:
        return None
    offered = {b["tenantId"] for b in brands}
    return {
        "groupName": getattr(tenant.brand_group, "name", "") or "",
        "brands": brands,
        "requestedTenantIds": [
            str(tid)
            for tid in co_activation.requested_co_brand_ids(event)
            if str(tid) in offered
        ],
    }


def photo_bucket_specs(tenant, event_type) -> list:
    """The configured bucket list for one PROGRAM, straight off the tenant.

    ``Tenant.checkin_photo_buckets`` holds either a flat list — one set of
    buckets for the whole brand — or a mapping keyed by event type name, for a
    brand whose programs want different shots. Liquid Death is the second kind:
    a retail demo has a table and a shelf to photograph, an activation has
    neither and does have parking to expense, so a single per-brand list can
    only ever be right for one of them.

    An unknown program falls back to an explicit ``"default"`` list if the brand
    set one, otherwise to nothing. Nothing is the right answer over "some other
    program's list" — a retail BA offered an "Expense Receipts (Parking)"
    dropzone is worse off than one offered the plain grid.
    """
    configured = getattr(tenant, "checkin_photo_buckets", None)
    if isinstance(configured, list):
        return configured
    if not isinstance(configured, dict):
        return []
    wanted = _normalize_category_name(getattr(event_type, "name", "") or "")
    if wanted:
        for key, value in configured.items():
            if _normalize_category_name(str(key)) == wanted and isinstance(value, list):
                return value
    shared = configured.get("default")
    return shared if isinstance(shared, list) else []


def serialize_photo_buckets(event) -> list[dict]:
    """The labelled photo buckets for THIS event's program, in order.

    One entry per dropzone the page should render: ``{id, name, helper, min}``,
    where ``id`` is the tenant's OWN ``FileRecapCategory`` PK — the value the
    page sends back per file so each photo is filed under the bucket the BA put
    it in, instead of everything landing in one category.

    WHICH buckets comes from the event's own event type (see
    ``photo_bucket_specs``), because that is what the BA chose on the standing
    link and what decides their recap form. The category ROWS stay tenant-wide:
    a recap belongs to one event and therefore one program, so two programs
    sharing a "Consumer Sampling Pictures" row is never ambiguous in the PDF,
    and splitting it per program would fragment the brand's photo history for
    no reader's benefit.

    Empty for every tenant that hasn't opted in (``Tenant.checkin_photo_buckets``
    unset), which is what keeps the page on its single generic grid and the
    submit path on the "photos" sentinel. A configured bucket whose category
    row is missing is SKIPPED rather than invented: a bucket the submit path
    would refuse to accept must not be offered, or the BA fills a dropzone
    whose photos quietly fall back to the generic pile.
    """
    tenant = getattr(event, "tenant", None)
    configured = photo_bucket_specs(tenant, getattr(event, "event_type", None))
    if not configured:
        return []

    from recaps.models import FileRecapCategory

    # One query, then match by name — case/spacing-insensitive so a category
    # renamed "Table setup" -> "Table Set Up" (or back) keeps its bucket.
    by_name: dict[str, object] = {}
    for cat in FileRecapCategory.objects.filter(tenant_id=tenant.id).order_by("id"):
        by_name.setdefault(_normalize_category_name(cat.name), cat)

    buckets: list[dict] = []
    for entry in configured:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        cat = by_name.get(_normalize_category_name(name))
        if cat is None:
            logger.warning(
                "checkin photo buckets: tenant %s has no category %r; skipping",
                getattr(tenant, "slug", None),
                name,
            )
            continue
        try:
            minimum = int(entry.get("min") or 0)
        except (TypeError, ValueError):
            minimum = 0
        buckets.append(
            {
                "id": str(cat.id),
                "name": name,
                "helper": str(entry.get("helper") or "").strip(),
                "min": max(0, minimum),
                # Optional MIME accept string for the walk-up file inputs
                # (e.g. "image/*,video/*"). Empty keeps the page on photos-only.
                "accept": str(entry.get("accept") or "").strip(),
            }
        )
    return buckets


def _normalize_category_name(name: str | None) -> str:
    """Fold a category label to a comparison key: case and non-alphanumerics
    dropped, so "Table Set Up", "Table setup" and "table-setup" are one bucket."""
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


# --------------------------------------------------------------------------
# Identity — get-or-create a lightweight (pending) walk-up BA
# --------------------------------------------------------------------------
def _normalize_phone(phone: str | None) -> str:
    """Digits only, with a US country code folded away.

    "+1 (305) 555-0100" and "305-555-0100" are the same BA. Keyed on raw
    digits they minted two stubs, and the second one could not see the open
    shift the first one clocked in on.
    """
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def _synth_email(phone_digits: str) -> str:
    """A stable pseudo-email so a returning BA (same phone) reuses their account
    instead of spawning a duplicate. Never used to send mail — the account has
    an unusable password and stays pending until an admin confirms it."""
    token = phone_digits or secrets.token_hex(5)
    return f"checkin-{token}@walkup.spark"


def _stub_emails(phone_digits: str) -> list[str]:
    """Stub emails this phone may be keyed on, canonical first.

    Stubs minted before ``_normalize_phone`` folded the US country code are
    keyed on the 11-digit spelling; a returning BA must still land on them.
    """
    if not phone_digits:
        return []
    emails = [_synth_email(phone_digits)]
    if len(phone_digits) == 10:
        emails.append(_synth_email("1" + phone_digits))
    return emails


US_PHONE_DIGITS = 10


def is_us_phone(phone: str | None) -> bool:
    """Ten digits once a leading US country code is folded away.

    A walk-up identity is keyed on the phone, so a number with a digit missing
    is not a typo the system can shrug off: it mints a brand-new pending
    account with none of the BA's open shift, clock-in or recap draft.
    """
    return len(_normalize_phone(phone)) == US_PHONE_DIGITS


def same_name_other_phone_hint(
    *, tenant, first_name: str, last_name: str, phone: str
) -> str | None:
    """Last two digits of the number an earlier BA with this exact name used on
    this brand, when the typed number is a DIFFERENT one with no account yet.

    Used to ask "Is this you? Your number ends in ..29" instead of silently
    minting a second account for someone who just mistyped their cell.
    Two digits only: enough for the BA to recognise, nothing anyone could
    dial. None when the typed phone already has an account, when nobody
    with this name has worked this brand, or for a blank name.
    """
    from ambassadors.models import Ambassador

    first = (first_name or "").strip()
    last = (last_name or "").strip()
    typed = _normalize_phone(phone)
    if tenant is None or not first or not last or not typed:
        return None
    if _stub_users(typed):
        return None
    rows = (
        Ambassador.objects.filter(
            ambassadors_events__tenant=tenant,
            user__first_name__iexact=first,
            user__last_name__iexact=last,
        )
        .select_related("user")
        .distinct()[:5]
    )
    for amb in rows:
        theirs = _normalize_phone(getattr(amb, "phone", "") or "")
        if not theirs:
            email = (getattr(amb.user, "email", "") or "").lower()
            m = re.match(r"^checkin-(\d+)@walkup\.spark$", email)
            theirs = _normalize_phone(m.group(1)) if m else ""
        if len(theirs) >= 2 and theirs != typed:
            return theirs[-2:]
    return None


def _stub_users(phone_digits: str) -> list:
    emails = _stub_emails(phone_digits)
    if not emails:
        return []
    by_email = {
        (u.email or "").lower(): u
        for u in User.objects.filter(email__in=emails)
    }
    return [by_email[e] for e in emails if e in by_email]


def get_or_create_checkin_ambassador(
    *, first_name: str, last_name: str, phone: str, email: str | None
):
    """Get-or-create the (inactive/pending) Ambassador for a self-identified
    walk-up BA. Returns ``(ambassador, created)``. Pure-sync.

    SECURITY: identity is keyed ONLY on a phone-derived pseudo-email in an
    isolated ``@walkup.spark`` namespace — never on the typed email and never a
    lookup against real Spark accounts. This is a PUBLIC link: matching a typed
    email/phone to an existing real user would let anyone attribute a walk-up
    (and a recap) to, say, an admin's account by typing their address. The stub
    dedups a *returning* walk-up (same phone → same stub) and stays pending
    until an admin confirms it in the Walk-ups queue, exactly like the mobile
    walk-up sign-up (which likewise never reuses an existing account). The typed
    email is accepted for future contact but is deliberately not used for
    identity. An already-onboarded BA's walk-up is reconciled at confirm time."""
    from ambassadors.models import Ambassador
    from tenants.models import Role

    phone_digits = _normalize_phone(phone)
    # Always the isolated stub namespace — never the typed email, never a real
    # account. _synth_email falls back to a random token if the phone is blank
    # (the view already requires a phone, so that's just belt-and-suspenders).
    lookup_email = _synth_email(phone_digits)

    from django.db import IntegrityError

    with transaction.atomic():
        existing = _stub_users(phone_digits)
        user = existing[0] if existing else None
        created = False
        if user is None:
            try:
                role = Role.objects.get(slug=Role.AMBASSADOR_SLUG)
            except Role.DoesNotExist:
                role = None
            try:
                with transaction.atomic():
                    user = User.objects.create(
                        first_name=(first_name or "").strip(),
                        last_name=(last_name or "").strip(),
                        username=lookup_email,
                        email=lookup_email,
                        role=role,
                        is_active=True,
                    )
                    user.set_unusable_password()
                    user.save()
                created = True
            except IntegrityError:
                # Two first-time check-ins for the same phone raced; the other
                # won. Reuse the row it created (savepoint rollback keeps the
                # outer transaction usable).
                user = User.objects.filter(email__iexact=lookup_email).first()
                if user is None:
                    raise
        else:
            # Keep the name fresh if they typed a fuller one this time.
            dirty = []
            if first_name and not (user.first_name or "").strip():
                user.first_name = first_name.strip()
                dirty.append("first_name")
            if last_name and not (user.last_name or "").strip():
                user.last_name = last_name.strip()
                dirty.append("last_name")
            if dirty:
                user.save(update_fields=dirty)

        ambassador = Ambassador.objects.filter(user=user).first()
        if ambassador is None:
            ambassador = Ambassador.objects.create(
                user=user,
                phone=(phone or "").strip() or None,
                is_active=True,
                coordinates=[],
                created_by=user,
                updated_by=user,
            )
        else:
            amb_dirty: list[str] = []
            if phone and not (getattr(ambassador, "phone", None) or "").strip():
                ambassador.phone = phone.strip()
                amb_dirty.append("phone")
            if not getattr(ambassador, "is_active", False):
                ambassador.is_active = True
                amb_dirty.append("is_active")
            if amb_dirty:
                ambassador.save(update_fields=amb_dirty)

    return ambassador, created


def find_checkin_ambassador(*, phone: str):
    """The existing walk-up stub for this phone, or None.

    Lookup only — the unfiled-recaps list must not mint a stub just because
    someone opened the standing link. Identity is the same phone-derived
    ``@walkup.spark`` email ``get_or_create_checkin_ambassador`` uses.
    """
    found = find_checkin_ambassadors(phone=phone)
    return found[0] if found else None


def find_checkin_ambassadors(*, phone: str) -> list:
    """Every walk-up stub this phone maps to (canonical spelling first).

    Usually one. Two when the same BA checked in once as "+1 305…" and once
    as "305…" before the country code was folded — both must be searched for
    an open shift or the second spelling strands the first one's hours.
    """
    from ambassadors.models import Ambassador

    users = _stub_users(_normalize_phone(phone))
    if not users:
        return []
    by_user = {
        a.user_id: a
        for a in Ambassador.objects.select_related("user").filter(user__in=users)
    }
    return [by_user[u.id] for u in users if u.id in by_user]


def open_shift_for_phone(*, phone: str, tenant, on_date=None):
    """``(ambassador, event)`` for the shift this phone is clocked in on, or None.

    Lookup only — never mints a stub. This is what lets a BA who reopened the
    standing link in another browser (texting app vs Safari, private tab, new
    phone) get back to the shift they started by typing their number, instead
    of a blank clock-in form that reads as "you never clocked in".
    """
    for ambassador in find_checkin_ambassadors(phone=phone):
        event = open_shift_event_for(
            ambassador=ambassador, tenant=tenant, on_date=on_date
        )
        if event is not None:
            return ambassador, event
    return None


def open_shift_summary(*, ambassador, event) -> dict:
    """What the identify step shows before the BA taps Continue my shift."""
    clock = clock_state(ambassador_id=ambassador.id, event_id=event.id)
    cal = event_calendar_date(event)
    raw_name = event.name or ""
    if is_unbranded_photos_only_checkin(getattr(event, "tenant", None)):
        raw_name = (
            scrub_unbranded_checkin_text(raw_name)
            or scrub_unbranded_checkin_text(event.address)
            or "Shift"
        )
    return {
        "eventDate": cal.isoformat() if cal else None,
        "name": raw_name,
        "address": event.address or "",
        "clockInAt": clock.get("clockInAt"),
    }


# --------------------------------------------------------------------------
# Booking + attendance
# --------------------------------------------------------------------------
def ensure_walkup_booking(event, ambassador, actor):
    """Get-or-create this BA's ``source=walkup`` booking for the event.

    Auto-approved (``is_approved=True``) so walk-up shift hours count right
    away on Timesheets, Payroll, and the Live Board without waiting on manual
    Walk-ups queue confirmation. Recaps filed for the shift remain separately
    reviewed in ``/recaps`` before client visibility/send, and ops can still
    reject a mistaken walk-up punch from ``/walkups``."""
    from ambassadors.models import AmbassadorEvent

    amb_event, created = AmbassadorEvent.objects.get_or_create(
        ambassador=ambassador,
        event=event,
        defaults=dict(
            tenant=event.tenant,
            is_approved=True,
            source=AmbassadorEvent.SOURCE_WALKUP,
            created_by=actor,
            updated_by=actor,
        ),
    )
    if not created and not amb_event.is_approved:
        amb_event.is_approved = True
        amb_event.save(update_fields=["is_approved", "updated_at"])
        try:
            from utils.sidebar_counts_cache import invalidate_sidebar_counts

            invalidate_sidebar_counts()
        except Exception:  # noqa: BLE001
            logger.warning("ambassadors/checkin_web.py: non-fatal side-effect failed near line 866", exc_info=True)

    if ambassador and not getattr(ambassador, "is_active", False):
        ambassador.is_active = True
        ambassador.save(update_fields=["is_active"])

    # Brand-roster membership (best-effort; never blocks check-in).
    try:
        from tenants.models import TenantedUser

        if (
            ambassador
            and getattr(ambassador, "user_id", None)
            and getattr(event, "tenant_id", None)
        ):
            TenantedUser.objects.get_or_create(
                user=ambassador.user, tenant=event.tenant
            )
    except Exception:  # noqa: BLE001
        logger.warning("ambassadors/checkin_web.py: non-fatal side-effect failed near line 885", exc_info=True)

    return amb_event, created


def _ensure_source(name: str):
    from ambassadors.models import Source

    source, _ = Source.objects.get_or_create(name=name)
    return source


# A BA who tapped Clock in at 3pm with no bars will flush at 5pm — or the
# next morning, when they reopen the page. Accept the client timestamp so
# payroll matches the tap. Three days covers a weekend without signal; older
# than that is not "I lost service", it is a rewritten shift.
CLOCKED_IN_MAX_AGE = timedelta(hours=72)
CLOCKED_IN_FUTURE_SKEW = timedelta(minutes=2)


class ClientClockTimeError(ValueError):
    """``clockedInAt`` was present but not usable. ``reason`` is the JSON error code."""

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def parse_client_clock_time(raw, *, now=None):
    """Parse optional client ``clockedInAt`` (ISO).

    ``None`` / blank → ``None`` (caller uses server now). Invalid / future /
    older than 24h → ``ClientClockTimeError``.
    """
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = parse_datetime(raw.strip())
    if parsed is None:
        # JS ``toISOString()`` is fine; some phones send ``+00:00`` already.
        try:
            parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ClientClockTimeError(
                "invalid", "clockedInAt must be an ISO timestamp."
            ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    now = now or dj_tz.now()
    if parsed > now + CLOCKED_IN_FUTURE_SKEW:
        # The phone's clock is fast. Refusing here left the ambassador unable
        # to clock in or out at all, with nothing they could do about it.
        # Nobody can have tapped in the future, so the tap happened now.
        logger.warning(
            "checkin clock time %s is ahead of server now %s — using server time",
            parsed.isoformat(),
            now.isoformat(),
        )
        return now
    if parsed < now - CLOCKED_IN_MAX_AGE:
        raise ClientClockTimeError(
            "too_old", "That clock-in time is too old to use."
        )
    return parsed


def complete_referral_on_clock_out(ambassador, *, actor=None):
    """Stamp a referred BA's first completed shift on web check-in clock-out.

    Mirrors ``ambassadors.mutations._do_attendance`` so referrals convert to
    qualified on web check-in clock-outs too, not just mobile app clock-outs.
    Fail-open: referral or push errors never affect clock-out.
    """
    try:
        from ambassadors.referrals import complete_first_shift_if_referred

        target_user = getattr(ambassador, "user", None) or actor or ambassador
        if target_user is None or not getattr(target_user, "id", None):
            return None
        referral = complete_first_shift_if_referred(target_user)
        if referral is not None:
            try:
                from ambassadors.push import enqueue_push

                friend = (
                    (getattr(target_user, "first_name", "") or "").strip()
                    or "Your friend"
                )
                enqueue_push(
                    referral.referrer_id,
                    title="Referral complete 🎉",
                    body=(
                        f"{friend} just completed their first shift — "
                        "your referral bonus is unlocked."
                    ),
                    data={"type": "referral_first_shift"},
                )
            except Exception:  # noqa: BLE001 — push errors never break clock-out
                logger.debug(
                    "Web clock-out referral push failed for referral=%s",
                    getattr(referral, "id", None),
                    exc_info=True,
                )
        return referral
    except Exception:  # noqa: BLE001 — never break clock-out
        logger.exception(
            "Web check-in referral first-shift hook failed (clock-out unaffected)."
        )
        return None


def record_attendance(
    *,
    amb_event,
    kind: str,
    coordinates,
    actor,
    clock_time=None,
    complete_referral: bool = True,
):
    """Insert one clock ``Attendance`` row (kind = ``"clock_in"``/``"clock_out"``).
    Mirrors ``ambassadors/mutations._record_attendance``.

    ``clock_time`` is the moment the BA meant — tap time on an offline queue
    flush — and falls back to server now when the client didn't send one.
    On ``clock_out``, stamps ``AmbassadorReferral.first_shift_completed_at``
    (best-effort, fail-open) unless ``complete_referral=False`` (stale-punch
    abandon clear).
    """
    from ambassadors.models import Attendance

    att = Attendance.objects.create(
        clock_time=clock_time or dj_tz.now(),
        coordinates=coordinates,
        ambassador=amb_event.ambassador,
        job=None,
        event=amb_event.event,
        source=_ensure_source(kind),
    )
    if kind == "clock_out" and complete_referral:
        complete_referral_on_clock_out(amb_event.ambassador, actor=actor)
    return att


def check_clock_in_geofence(
    event,
    coordinates,
    *,
    confirm_far: bool = False,
) -> tuple[float | None, dict | None]:
    """Validate web check-in clock-in GPS against ``event`` venue coordinates.

    Returns ``(mismatch_miles, error_payload_or_none)``. When ``mismatch_miles``
    exceeds the geofence threshold and ``confirm_far`` is False, callers should
    respond HTTP 409 with ``error_payload`` so the BA gets a 1-tap confirmation.
    """
    if coordinates is None or event is None:
        return None, None
    from ambassadors.geofence import (
        GEOFENCE_THRESHOLD_MILES,
        event_venue_coords,
        geofence_mismatch_miles,
        haversine_miles,
    )

    mismatch = geofence_mismatch_miles(coordinates, event)
    if mismatch is None and event_venue_coords(event) is None:
        try:
            from events.map_points import event_map_point
            from events.models import Event
            from tenants.models import Tenant

            if isinstance(event, Event) and getattr(event, "pk", None):
                mp = event_map_point(event)
                fallback = [mp[0], mp[1]] if mp is not None else None
                if (
                    fallback is None
                    and getattr(event, "tenant_id", None)
                    and (getattr(event, "address", "") or "").strip()
                    and not (getattr(event, "address", "") or "").startswith(
                        "Product Seeding · BA "
                    )
                    and tenant_location_mode(getattr(event, "tenant", None))
                    != Tenant.CHECKIN_LOCATION_MARKET
                ):
                    fallback = resolve_known_venue_coordinates(
                        event.tenant,
                        event.address or "",
                        exclude_event_id=event.id,
                    )
                if fallback is not None:
                    dist = haversine_miles(coordinates, fallback)
                    if dist is not None and dist > GEOFENCE_THRESHOLD_MILES:
                        mismatch = dist
        except Exception:  # noqa: BLE001 — best-effort lookup never blocks clock-in
            logger.debug(
                "checkin: venue map-point geofence fallback failed event=%s",
                getattr(event, "pk", None),
                exc_info=True,
            )
    if mismatch is not None and not confirm_far:
        venue_name = (getattr(event, "name", None) or "the venue").strip() or "the venue"
        return mismatch, {
            "error": "geofence_mismatch",
            "code": "geofence_mismatch",
            "geofenceMismatchMiles": mismatch,
            "message": (
                f"You appear to be {mismatch:.1f} mi from {venue_name}. "
                "Confirm you are at the venue to clock in."
            ),
        }
    return mismatch, None


def walkin_event_name(
    *, store_name: str, address: str, on_date, program: str = ""
) -> str:
    """Name a walk-in event "M/D/YYYY - <address>".

    This string is the title on the recap, in pickers and in exports, so it has
    to say WHICH activation at a glance. The old behaviour used whatever the BA
    typed in the optional store-name box, which in practice was the brand —
    every Total Wireless recap came through titled "Total wireless", telling
    you nothing about which one. Date + address is the pair that actually
    identifies a stop, and both are already required at check-in.

    A store name, when given and not just the brand echoed back, is appended in
    parentheses rather than dropped — "8/1/2026 - 123 Main St (Kiosk 4)".

    ``program`` is the event type's name, passed only for a brand that runs more
    than one off the same link. Since the BA now chooses their program, one
    address on one date can legitimately hold two events; without the program in
    the title they'd be two identically-named rows in the recap list and nobody
    could tell the retail demo from the activation. Appended as
    "· Event Activation".

    Note this is display only. Find-or-create keys on
    (tenant, normalized address, date, event type), NOT on the name, so changing
    the format can never fork or merge events.
    """
    addr = (address or "").strip()
    store = (store_name or "").strip()
    try:
        stamp = f"{on_date.month}/{on_date.day}/{on_date.year}"
    except AttributeError:
        stamp = ""

    base = " - ".join(p for p in (stamp, addr) if p) or store or "Walk-in event"
    # Skip a store name that adds nothing. Two shapes:
    #
    #  * it's already inside the title (blank, or the address echoed back);
    #  * it CONTAINS the address — which means it isn't a store name at all but a
    #    previous event's whole title. `recent_checkin_locations` hands the page
    #    {name: event.name, address: event.address}, and the store autocomplete
    #    copies that `name` into the store-name box; event names are titles
    #    ("8/2/2026 - 1155 E State St"), never store names. That produced
    #    "8/2/2026 - 1155 E State St (8/2/2026 - 1155 E State St · Retail
    #    Sampling)" the moment a second program made the two strings differ.
    #    The page no longer copies such a name, and this refuses it regardless of
    #    caller.
    if (
        store
        and normalize_place(store) not in normalize_place(base)
        and not (addr and normalize_place(addr) in normalize_place(store))
    ):
        base = f"{base} ({store})"
    label = (program or "").strip()
    if label and normalize_place(label) not in normalize_place(base):
        base = f"{base} · {label}"
    return base[:255]


def record_location_ping(*, ambassador, event, coordinates, source: str):
    """Write one ``LocationPing`` for a web check-in, best-effort.

    Clock coordinates were already stored on ``Attendance.coordinates``, but
    the admin surfaces that actually PLOT a BA — the "Today, on the ground"
    map and the per-event GPS trail — read ``LocationPing``. Web check-ins
    were therefore invisible on both while the mobile app showed up fine.
    This closes that gap: browser BAs land on the same map with no new admin
    UI.

    Returns the ping or ``None``. NEVER raises — a BA has to be able to clock
    in from a stockroom with one bar even if we can't record where they are.
    """
    from ambassadors.models import LocationPing

    if not coordinates or len(coordinates) < 2:
        return None
    try:
        lat = float(coordinates[0])
        lng = float(coordinates[1])
    except (TypeError, ValueError):
        return None
    # Null island means "no fix", not "off the coast of Ghana".
    if lat == 0.0 and lng == 0.0:
        return None
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        return None

    valid = {c[0] for c in LocationPing.SOURCE_CHOICES}
    try:
        return LocationPing.objects.create(
            ambassador=ambassador,
            event=event,
            lat=lat,
            lng=lng,
            recorded_at=dj_tz.now(),
            source=source if source in valid else "foreground",
        )
    except Exception:  # noqa: BLE001 — presence data is never worth a 500
        logger.exception(
            "location ping failed ambassador=%s event=%s",
            getattr(ambassador, "id", None),
            getattr(event, "id", None),
        )
        return None


def clock_state(*, ambassador_id: int, event_id: int) -> dict:
    """Current clock state for (BA, event): ``state`` is one of ``not_started``
    / ``clocked_in`` / ``clocked_out`` (the latest punch wins), plus first-in /
    last-out timestamps."""
    from ambassadors.models import Attendance

    atts = list(
        Attendance.objects.filter(ambassador_id=ambassador_id, event_id=event_id)
        .select_related("source")
        .order_by("clock_time")
    )
    first_in = next(
        (a for a in atts if getattr(a.source, "name", "") == "clock_in"), None
    )
    last_out = next(
        (a for a in reversed(atts) if getattr(a.source, "name", "") == "clock_out"),
        None,
    )
    latest = atts[-1] if atts else None
    latest_kind = getattr(latest.source, "name", "") if latest else ""
    if latest_kind == "clock_in":
        state = "clocked_in"
    elif latest_kind == "clock_out":
        state = "clocked_out"
    else:
        state = "not_started"
    return {
        "state": state,
        "clockInAt": first_in.clock_time.isoformat() if first_in else None,
        "clockOutAt": last_out.clock_time.isoformat() if last_out else None,
    }


def abandon_open_clock(*, ambassador, event) -> dict:
    """Clock out a leftover open punch without filing or deleting a recap.

    Standing-link localStorage keeps a 90-day session keyed only by the
    walk-up code. Reopening FF-* on Wednesday restores Saturday's event,
    and Clock in punches that leftover day. Closing the punch (not the
    recap) lets identify mint today's market/store event.

    Already-closed shifts are a no-op. Empty clock-out Recap stubs are
    not filed — we never delete a recap here.
    """
    empty = {
        "state": "not_started",
        "clockInAt": None,
        "clockOutAt": None,
    }
    if ambassador is None or event is None:
        return {"cleared": False, "clockedOut": False, "clock": empty}
    state = clock_state(ambassador_id=ambassador.id, event_id=event.id)
    if state.get("state") != "clocked_in":
        return {"cleared": True, "clockedOut": False, "clock": state}

    amb_event, _created = ensure_walkup_booking(
        event, ambassador, actor=ambassador.user
    )
    record_attendance(
        amb_event=amb_event,
        kind="clock_out",
        coordinates=None,
        actor=ambassador.user,
        complete_referral=False,
    )
    try:
        from ambassadors.models import MileageSession

        session = active_mileage_session(ambassador=ambassador, event=event)
        if session is not None:
            session.status = MileageSession.STATUS_CANCELED
            session.ended_at = dj_tz.now()
            session.save(update_fields=["status", "ended_at", "updated_at"])
    except Exception:  # noqa: BLE001 — mileage must never block a clear
        logger.exception(
            "clear-clock mileage close failed ambassador=%s event=%s",
            getattr(ambassador, "id", None),
            getattr(event, "id", None),
        )
    state = clock_state(ambassador_id=ambassador.id, event_id=event.id)
    return {"cleared": True, "clockedOut": True, "clock": state}


def has_recap(*, ambassador_id: int, event_id: int) -> bool:
    """True when this BA has *filed* a recap for the event.

    Clock-out inserts an empty Recap/CustomRecap stub. Existence-only
    was wrong — the check-in page said "you're all set" on a blank draft.
    Filed means submitted content (photos, metrics, or submitted_at).
    """
    from recaps.filed import has_filed_recap

    return has_filed_recap(ambassador_id=ambassador_id, event_id=event_id)


def existing_shift_event_for(*, ambassador, tenant, on_date, address: str = ""):
    """Event this BA already clocked on for ``tenant`` on ``on_date``.

    Standing-check-in recaps belong to a real shift. A BA filing Friday's
    recap on Sunday must land on Friday's event — not a new one invented
    from today's form defaults. Prefer an address/market match when they
    typed one; otherwise the newest clock-in that day.
    """
    from django.db.models import Q

    from ambassadors.models import Attendance

    if ambassador is None or tenant is None or on_date is None:
        return None

    day_start = _event_date_utc(on_date)
    lo = day_start.replace(hour=0, minute=0, second=0, microsecond=0)
    hi = day_start.replace(hour=23, minute=59, second=59, microsecond=999999)
    # clock_time is stored in UTC; a US evening punch can sit on either
    # side of the noon-UTC event.date. A 14-hour pad covers every US zone.
    clock_lo = day_start - timedelta(hours=14)
    clock_hi = day_start + timedelta(hours=14)

    rows = (
        Attendance.objects.filter(
            ambassador=ambassador,
            event__tenant=tenant,
            source__name="clock_in",
        )
        .filter(
            Q(event__date__gte=lo, event__date__lte=hi)
            | Q(clock_time__gte=clock_lo, clock_time__lte=clock_hi)
        )
        .select_related(
            "event",
            "event__tenant",
            "event__request",
            "event__retailer",
            "event__location",
            "event__state",
            "event__timezone",
            "event__event_type",
        )
        .order_by("-clock_time")
    )

    events = []
    seen: set[int] = set()
    for att in rows:
        ev = att.event
        if ev is None or ev.id in seen:
            continue
        seen.add(ev.id)
        events.append(ev)
    # clock_time's 14-hour pad can surface a leftover punch on a DIFFERENT
    # calendar day's event (Alicia clocked into Sunday Miami on Wednesday
    # morning via a persisted session). Never attach today's identify to
    # that event — find-or-create should mint the day they picked.
    events = [ev for ev in events if event_calendar_date(ev) == on_date]
    if not events:
        return None

    if address:
        key = normalize_place(address)
        for ev in events:
            ev_addr = ev.address or ""
            if key and normalize_place(ev_addr) == key:
                return ev
            if addresses_fuzzy_match(address, ev_addr):
                return ev
        # Typed a different store on the same day — mint/join that activation,
        # don't hijack the first clock-in (LD: Walmart then 7-Eleven).
        return None
    return events[0]


def unfiled_shifts_for(*, ambassador, tenant, limit: int = 8) -> list[dict]:
    """Recent clocked shifts that still need a filed recap.

    The standing identify step lists these so a BA who forgot Friday can
    tap that shift instead of re-typing today's date and getting stuck.
    """
    from ambassadors.models import Attendance
    from recaps.dismissals import is_recap_dismissed
    from recaps.filed import has_filed_recap

    if ambassador is None or tenant is None:
        return []
    if is_unbranded_photos_only_checkin(tenant):
        return []

    cutoff = dj_tz.now() - timedelta(days=90)
    rows = (
        Attendance.objects.filter(
            ambassador=ambassador,
            event__tenant=tenant,
            source__name="clock_in",
            clock_time__gte=cutoff,
        )
        .select_related("event")
        .order_by("-clock_time")
    )

    out: list[dict] = []
    seen: set[int] = set()
    for att in rows:
        ev = att.event
        if ev is None or ev.id in seen:
            continue
        seen.add(ev.id)
        if has_filed_recap(ambassador_id=ambassador.id, event_id=ev.id):
            continue
        # Staff dismissed it as owing no recap: don't list it as one to
        # file. (Filing is still open to them the ordinary way.)
        if is_recap_dismissed(ambassador_id=ambassador.id, event_id=ev.id):
            continue
        clock = clock_state(ambassador_id=ambassador.id, event_id=ev.id)
        cal = event_calendar_date(ev)
        out.append(
            {
                "eventDate": cal.isoformat() if cal else None,
                "name": ev.name or "",
                "address": ev.address or "",
                "clockInAt": clock.get("clockInAt"),
                "clockOutAt": clock.get("clockOutAt"),
                "clockState": clock.get("state"),
            }
        )
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# Admin alert — "a web check-in just landed"
# --------------------------------------------------------------------------
def notify_checkin_landed_if_first(event, ambassador) -> None:
    """Email the Ignite admins the FIRST time a web check-in BA clocks in for an
    event, so a pending walk-up never sits unseen in the queue. Fires once per
    (BA, event) — gated on it being the first ``clock_in``. Best-effort: email
    is reliable inline (see project_push_email_delivery) and a failure here
    never blocks the clock."""
    from ambassadors.models import Attendance

    try:
        n = Attendance.objects.filter(
            ambassador=ambassador, event=event, source__name="clock_in"
        ).count()
        if n != 1:
            return
        _email_admins_checkin_landed(event, ambassador)
    except Exception:  # noqa: BLE001
        logger.exception(
            "checkin: landed-alert failed event=%s", getattr(event, "id", None)
        )


def _email_admins_checkin_landed(event, ambassador) -> None:
    from django.conf import settings
    from django.utils.html import escape

    from events.outbound_policy import apply_outbound_policy
    from utils.mailer import Envelope, Mailer

    # The shared events@ inbox, NOT every Spark admin. This used to fan out via
    # _get_spark_admin_emails(), so one BA clocking in pinged seven people
    # individually — the fastest way to train a team to ignore an alert. Clock
    # traffic rides the HOURS list with the nightly digest; the recap alert is
    # a separate, people-facing list.
    admins = [
        e.strip()
        for e in getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", [])
        if (e or "").strip()
    ]
    tenant = getattr(event, "tenant", None) if event is not None else None
    admins = apply_outbound_policy(admins, tenant=tenant, kind="generic", merge_internal=False)
    if not admins:
        return
    user = getattr(ambassador, "user", None)
    name = ""
    if user:
        name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    name = name or "A field rep"
    phone = getattr(ambassador, "phone", None) or ""
    brand = event.tenant.name if getattr(event, "tenant_id", None) else ""
    venue = event.name or "an event"
    base = (getattr(settings, "ADMIN_FRONTEND_URL", "") or "").rstrip("/")
    # /walkups is a per-client queue: carry the event's tenant so the button
    # opens THIS brand's queue, not the reader's last-selected client.
    walkups_url = escape(with_tenant(f"{base}/walkups", tenant))
    link_html = (
        f"<div style='margin:16px 0 4px'><a href='{walkups_url}' "
        "style='display:inline-block;background:#c5f546;color:#0a0d09;"
        "padding:10px 18px;border-radius:10px;text-decoration:none;"
        "font-weight:700'>View Walk-ups</a></div>"
        if base and base != "http://localhost:3000"
        else ""
    )
    phone_html = (
        f"<p style='color:#555;margin:4px 0 0'>Phone: {escape(phone)}</p>"
        if phone
        else ""
    )
    html = (
        "<div style='font-family:system-ui,sans-serif;color:#14181a'>"
        f"<p style='font-size:15px;margin:0'><strong>{escape(name)}</strong> just "
        f"checked in via the web link for <strong>{escape(venue)}</strong>"
        f"{(' — ' + escape(brand)) if brand else ''}.</p>"
        f"{phone_html}"
        "<p style='color:#555'>They're clocked in, auto-approved for hours, and "
        "can file a recap.</p>"
        f"{link_html}</div>"
    )

    class _CheckinMailer(Mailer):
        def envelope(self) -> "Envelope":
            return Envelope(
                subject=f"New web check-in — {name} @ {venue}",
                html=html,
                to_emails=admins,
            )

    _CheckinMailer().send_now()


def shift_moved_to_other_brand(*, event, ambassador_id, link_tenant):
    """The ambassador, when their shift on ``event`` was started on
    ``link_tenant``'s link but the event now belongs to another brand.

    A session token for an event outside the link's brand is normally just a
    bad token. It is a *moved shift* only when this ambassador really worked
    that event under this brand: their booking on it is still recorded
    against the link's brand. Returns None otherwise.
    """
    from ambassadors.models import Ambassador, AmbassadorEvent

    if event is None or link_tenant is None or not ambassador_id:
        return None
    if getattr(event, "tenant_id", None) == link_tenant.id:
        return None
    booked_here = AmbassadorEvent.objects.filter(
        ambassador_id=ambassador_id, event_id=event.id, tenant_id=link_tenant.id
    ).exists()
    if not booked_here:
        return None
    return Ambassador.objects.select_related("user").filter(id=ambassador_id).first()


def notify_shift_moved_brand(*, event, ambassador, link_tenant) -> None:
    """Tell the hours inbox, once per shift per day, that an ambassador is
    stuck because their event changed brand after they clocked in.
    Best-effort: a failure here never changes what the ambassador sees."""
    from django.core.cache import cache

    try:
        key = f"checkin.moved_brand.{event.id}.{ambassador.id}"
        if not cache.add(key, 1, 24 * 60 * 60):
            return
        _email_admins_shift_moved_brand(event, ambassador, link_tenant)
    except Exception:  # noqa: BLE001
        logger.exception(
            "checkin: moved-brand alert failed event=%s", getattr(event, "id", None)
        )


def _email_admins_shift_moved_brand(event, ambassador, link_tenant) -> None:
    from django.conf import settings
    from django.utils.html import escape

    from events.outbound_policy import apply_outbound_policy
    from utils.mailer import Envelope, Mailer

    # Same shared inbox as the clock-in alert, not every admin.
    admins = [
        e.strip()
        for e in getattr(settings, "CHECKIN_HOURS_NOTIFY_EMAILS", [])
        if (e or "").strip()
    ]
    admins = apply_outbound_policy(
        admins, tenant=link_tenant, kind="generic", merge_internal=False
    )
    if not admins:
        return
    user = getattr(ambassador, "user", None)
    name = ""
    if user:
        name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    name = name or "A field rep"
    phone = getattr(ambassador, "phone", None) or ""
    was = getattr(link_tenant, "name", "") or "their brand"
    now_brand = getattr(getattr(event, "tenant", None), "name", "") or "another brand"
    venue = event.name or "an event"
    base = (getattr(settings, "ADMIN_FRONTEND_URL", "") or "").rstrip("/")
    # The walk-up sits in the queue of the brand it LANDED on (the event's
    # tenant), so that is the client the button has to open.
    walkups_url = escape(
        with_tenant(f"{base}/walkups", getattr(event, "tenant", None))
    )
    link_html = (
        f"<div style='margin:16px 0 4px'><a href='{walkups_url}' "
        "style='display:inline-block;background:#c5f546;color:#0a0d09;"
        "padding:10px 18px;border-radius:10px;text-decoration:none;"
        "font-weight:700'>Open Walk-ups</a></div>"
        if base and base != "http://localhost:3000"
        else ""
    )
    phone_html = (
        f"<p style='color:#555;margin:4px 0 0'>Phone: {escape(phone)}</p>"
        if phone
        else ""
    )
    html = (
        "<div style='font-family:system-ui,sans-serif;color:#14181a'>"
        f"<p style='font-size:15px;margin:0'><strong>{escape(name)}</strong> can't "
        f"file their recap for <strong>{escape(venue)}</strong>.</p>"
        f"{phone_html}"
        f"<p style='color:#555'>They clocked in on the {escape(was)} link, but the "
        f"event is now under <strong>{escape(now_brand)}</strong>. Their answers "
        "are saved on their phone.</p>"
        f"<p style='color:#555'>If the visit was {escape(was)}, move the event "
        f"back and they can submit straight away. If it really was "
        f"{escape(now_brand)}, send them the {escape(now_brand)} check-in link "
        "and have them enter the same phone number.</p>"
        f"{link_html}</div>"
    )

    class _MovedBrandMailer(Mailer):
        def envelope(self) -> "Envelope":
            return Envelope(
                subject=f"Recap blocked — {name}'s shift moved to {now_brand}",
                html=html,
                to_emails=admins,
            )

    _MovedBrandMailer().send_now()


# --------------------------------------------------------------------------
# Recap submission
# --------------------------------------------------------------------------
# Multi-shift standing filings (e.g., Feel Free, or any BA who opts in via the
# walk-up "second shift" control) file more than one recap on the same
# market/day event. This label is the durable title fragment admins see in the
# recap list — keep it short and stable; do not localize or paraphrase.
SECOND_SHIFT_LABEL = "Second shift"

_SHIFT_ORDINAL_LABELS = {
    2: SECOND_SHIFT_LABEL,
    3: "Third shift",
}


def is_feel_free_tenant(tenant) -> bool:
    """True for the Feel Free brand only (delegates to ``tenants.capabilities``)."""
    return matches_feel_free(tenant)


def standing_multi_shift_label(*, filed_count: int) -> str:
    """Label for the NEXT recap when this BA already has ``filed_count`` filed.

    ``filed_count`` is how many filed recaps exist before this write. The first
    shift stays the plain event title; the second becomes "Second shift".
    """
    shift_number = int(filed_count) + 1
    if shift_number <= 1:
        return ""
    return _SHIFT_ORDINAL_LABELS.get(shift_number, f"Shift {shift_number}")


def compose_shift_recap_name(event_name: str, shift_label: str) -> str:
    """Append a shift label to the event title without duplicating it."""
    base = (event_name or "Recap").strip() or "Recap"
    label = (shift_label or "").strip()
    if not label:
        return base[:255]
    if normalize_place(label) in normalize_place(base):
        return base[:255]
    return f"{base} · {label}"[:255]


def is_event_activation_type(event_type) -> bool:
    """True for a venue program (event activation or guerilla), not a store.

    Guerilla shifts key on a typed or GPS address the same way an activation
    does: no store name, no store number, and not a roaming market.
    """
    name = (getattr(event_type, "name", None) or "").strip()
    return bool(re.search(r"\bactivation\b|\bguerr?ill?a\b", name, re.I))


def is_retail_sampling_type(event_type) -> bool:
    """True for an in-store program ("Retail Sampling"): the BA is standing
    in a store, so the store's name is part of where the work happened.
    Event activations, guerilla shifts and product seeding are not."""
    name = (getattr(event_type, "name", None) or "").strip()
    if not name or is_event_activation_type(event_type) or is_product_seeding_event_type(event_type):
        return False
    return bool(re.search(r"\bretail\b", name, re.I))


def store_name_required(tenant, event_type=None) -> bool:
    """Must a walk-up check-in name the store? Only for retail sampling (the
    BA's pick, else the link's default program). Without it the recap lands
    under "No store recorded" on the brand's dashboards."""
    if is_timesheet_only(tenant):
        # A time clock asks where you are, never what the store is called.
        return False
    chosen = event_type if event_type is not None else _default_event_type(tenant)
    return is_retail_sampling_type(chosen)


STORE_NAME_REQUIRED_ERROR = "Enter the store name so your work counts for the right store."

# "Is your shift today?" — see settings.CHECKIN_REQUIRE_SHIFT_TODAY.
SHIFT_TODAY_CONFIRM_CODE = "confirm_shift_today"
# Read by BAs on the old page too (it shows the message as-is), so it says
# what to do either way.
SHIFT_TODAY_CONFIRM_ERROR = (
    "Is your shift today? Only start a check-in on the day you're working. "
    "If your shift is another day, open this link again when it starts. "
    "If it is today, refresh this page and try again."
)
# The latest-running US time zone the field works in. A date before today
# HERE is before today for every BA, so it is a past-day recap, not a shift.
_SHIFT_DAY_TZ = "America/Los_Angeles"


class ShiftDayNotConfirmed(ValueError):
    """A new walk-in event would be opened without the BA confirming the
    shift is today. Nothing was created."""


def is_past_shift_day(on_date) -> bool:
    """True when ``on_date`` is before today for every US BA: a past-day
    recap, which never asks "Is your shift today?"."""
    from zoneinfo import ZoneInfo

    if on_date is None:
        return False
    return on_date < dj_tz.now().astimezone(ZoneInfo(_SHIFT_DAY_TZ)).date()


def shift_today_confirmed(data: dict) -> bool:
    """The identify body says the BA answered "Yes, I'm working now"."""
    raw = (data or {}).get("shiftIsToday")
    return raw is True or (isinstance(raw, str) and raw.strip().lower() == "true")


def requires_store_identity(tenant, event=None) -> bool:
    """Brands whose recap title must be "Store Name #1234" (client ask).

    Torch store demos only — an Event Activation happens at a festival or
    venue with no store number, so it keeps the event title.
    """
    if not is_torch_tenant(tenant):
        return False
    return not is_event_activation_type(getattr(event, "event_type", None))


def compose_store_recap_name(store_name: str, store_number: str = "") -> str:
    """ "Total Wine & More (Sarasota)" + "1234" → "Total Wine & More (Sarasota) #1234"."""
    name = re.sub(r"\s+", " ", store_name or "").strip()
    number = (store_number or "").strip().lstrip("#").strip()
    if not number or re.search(rf"#\s*{re.escape(number)}\b", name):
        return name[:255]
    return f"{name} #{number}"[:255]


def store_identity_prefill(event) -> dict:
    """What the recap form's Store name / Store # boxes start with.

    Walk-in titles are "M/D/YYYY - <address> (<store>)"; scheduled ones are
    the request's store label. Never prefill the street address as a name.
    """
    address = (getattr(event, "address", "") or "").strip()
    name = _store_display_name(getattr(event, "name", "") or "", address)
    if address and normalize_place(name) == normalize_place(address):
        name = ""
    req = getattr(event, "request", None)
    if not name and req is not None:
        name = (getattr(req, "retailer_name", None) or "").strip()
    number = real_store_number(getattr(req, "store_number", None)) if req is not None else ""
    if not number:
        number = known_store_number(getattr(event, "tenant_id", None), address)
    return {"name": name, "number": number}


_PLACEHOLDER_STORE_NUMBER = re.compile(r"^[A-Za-z]+-\d{5}$")


def real_store_number(value) -> str:
    """The store # a client would recognize; "" for import placeholders like BINNY-60202 (chain + zip)."""
    number = (value or "").strip().lstrip("#").strip()
    return "" if _PLACEHOLDER_STORE_NUMBER.match(number) else number


def _typed_store_number_fields(event, recap, typed: str | None, shown: str) -> dict:
    """The store number the BA left on the form, as recap fields to save."""
    from recaps.store_numbers import ba_number_fields, clean_number, event_store

    if typed is None:
        return {}
    return ba_number_fields(
        typed,
        known=clean_number(shown),
        number=recap.store_number if recap is not None else "",
        fill=recap.location_fill if recap is not None else None,
        **event_store(event),
    )


def known_store_name(tenant_id, address: str) -> str:
    """A store name another request or event of the brand already uses for this address."""
    from events.models import Event, Request

    address = (address or "").strip()
    if not tenant_id or not address:
        return ""

    def _find_name(rows) -> str:
        for retailer_name, name, other_address in rows:
            if not addresses_fuzzy_match(address, other_address):
                continue
            for candidate in (retailer_name.strip(), _store_display_name(name, other_address)):
                if (
                    candidate
                    and normalize_place(candidate) != normalize_place(other_address)
                    and not _looks_like_address(candidate)
                ):
                    return candidate
        return ""

    req_base = Request.objects.filter(
        tenant_id=tenant_id, deleted_at__isnull=True
    ).exclude(address="")
    ev_base = Event.objects.filter(tenant_id=tenant_id).exclude(address="")

    num = _street_number(address)
    if num:
        prefix = f"{num} "
        hit = _find_name(
            (r or "", n or "", a or "")
            for r, n, a in req_base.filter(address__istartswith=prefix)
            .order_by("-id")
            .values_list("retailer_name", "name", "address")[:300]
        )
        if hit:
            return hit
        hit = _find_name(
            ("", n or "", a or "")
            for n, a in ev_base.filter(address__istartswith=prefix)
            .order_by("-id")
            .values_list("name", "address")[:300]
        )
        if hit:
            return hit

    hit = _find_name(
        (r or "", n or "", a or "")
        for r, n, a in req_base.order_by("-id").values_list(
            "retailer_name", "name", "address"
        )[:300]
    )
    if hit:
        return hit
    return _find_name(
        ("", n or "", a or "")
        for n, a in ev_base.order_by("-id").values_list("name", "address")[:300]
    )


def known_store_number(tenant_id, address: str) -> str:
    """Store # already on file for this address on any live request of the brand."""
    from events.models import Request

    address = (address or "").strip()
    if not tenant_id or not address:
        return ""

    base = (
        Request.objects.filter(tenant_id=tenant_id, deleted_at__isnull=True)
        .exclude(address="")
        .exclude(store_number__isnull=True)
        .exclude(store_number="")
    )

    def _find_number(rows) -> str:
        for req_address, number in rows:
            cleaned = real_store_number(number)
            if cleaned and addresses_fuzzy_match(address, req_address or ""):
                return cleaned
        return ""

    num = _street_number(address)
    if num:
        hit = _find_number(
            base.filter(address__istartswith=f"{num} ")
            .order_by("-id")
            .values_list("address", "store_number")[:300]
        )
        if hit:
            return hit

    return _find_number(
        base.order_by("-id").values_list("address", "store_number")[:300]
    )


def resolve_force_new_shift_label(
    *,
    tenant,
    event,
    ambassador,
    force_new: bool,
    shift_label: str | None,
    resent_recap=None,
) -> str:
    """Pick the durable shift label for a force_new standing filing.

    Explicit ``shift_label`` from the walk-up page wins. ``shift_label="auto"``
    (or Feel Free standing links) auto-fills "Second shift" (or Third / Shift N)
    so a BA filing a second same-day recap lands a distinguishable admin title.
    Other standing brands without an explicit label stay unlabeled — legacy
    one-per-store paths must not suddenly grow "Second shift" titles.
    ``resent_recap``: the recap being sent again, so it keeps its own number.
    """
    explicit = (shift_label or "").strip()
    auto_requested = explicit.lower() == "auto"
    if explicit and not auto_requested:
        return explicit[:80]
    if not force_new:
        return ""
    if not auto_requested and not tenant_auto_labels_multi_shift_recap(tenant):
        return ""
    from recaps import models as rmodels
    from recaps.filed import custom_filed_q

    filed = rmodels.CustomRecap.objects.filter(
        event=event, ambassador=ambassador
    ).filter(custom_filed_q())
    if resent_recap is not None:
        filed = filed.filter(id__lt=resent_recap.id)
    return standing_multi_shift_label(filed_count=filed.count())


def parse_used_corpo_card(raw) -> bool | None:
    """Yes/No from the walk-up form. None means the client didn't send it."""
    if raw is True or raw is False:
        return raw
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in {"yes", "true", "1"}:
            return True
        if text in {"no", "false", "0"}:
            return False
    return None


class RecapNeedsAPhoto(ValueError):
    """A submission would leave a recap with no photo on it at all.

    Distinct from the generic failure the view reports as a 500, because this
    one is the BA's to fix and the page can say so. Raised inside the write
    transaction, so a refused submission rolls all of itself back — including a
    refused EDIT, whose field values are deleted and rewritten in that same
    block and must not be left half-replaced.
    """


class RecapAlreadyApproved(ValueError):
    """A resubmission would overwrite a recap staff have already approved.

    An approved recap is what the client sees and what hours were approved
    against; the public link must not be able to change it afterwards. Raised
    inside the write transaction, before anything is modified.
    """


RECAP_ALREADY_APPROVED_MESSAGE = (
    "This recap was already approved. Contact Ignite to change it."
)


def _recap_filed_by(submission, own_recaps):
    """The recap this submit key already filed, or None. ``own_recaps`` is this
    person's recaps on this event: a key never reaches a recap outside it."""
    if submission is None or submission.recap_id is None:
        return None
    return own_recaps.filter(id=submission.recap_id).first()


def _only_late_photos(files, co_brands, late_photo_blobs) -> tuple[list, list]:
    """``files`` and ``co_brands`` with only the photos in ``late_photo_blobs``.

    Both as sent when the page gave no such list, or one that names a photo it
    did not send: a photo too many can be removed, one left out is lost."""
    from utils.gcs import extract_blob_name_from_url

    def blob(f):
        if not isinstance(f, dict):
            return None
        return extract_blob_name_from_url(
            f.get("blobName") or f.get("blob_name") or f.get("file")
        )

    files = files or []
    entries = [entry for entry in co_brands or [] if isinstance(entry, dict)]
    late = set()
    if isinstance(late_photo_blobs, list):
        late = {extract_blob_name_from_url(b) for b in late_photo_blobs if isinstance(b, str)}
    sent = {blob(f) for f in files}
    sent.update(blob(f) for entry in entries for f in entry.get("files") or [])
    if not late or not late <= sent:
        return files, entries
    return (
        [f for f in files if blob(f) in late],
        [
            {**entry, "files": [f for f in entry.get("files") or [] if blob(f) in late]}
            for entry in entries
        ],
    )


def submit_checkin_recap(
    *,
    event,
    ambassador,
    template,
    field_values: list[dict],
    files: list[dict],
    total_engagements: int | None,
    product_samples: list[dict] | None = None,
    product_sales: list[dict] | None = None,
    force_new: bool = False,
    third_party: bool = False,
    shift_label: str | None = None,
    used_corpo_card: bool | None = None,
    store_name: str = "",
    store_number: str | None = None,
    store_number_shown: str = "",
    source_label: str = "",
    co_brands: list[dict] | None = None,
    submission=None,
    late_photos: bool = False,
    late_photo_blobs: list | None = None,
):
    """Create a ``CustomRecap`` (+ field values, photos, product samples) for a
    walk-up BA, attributed to their own user. Replicates the write path in
    ``recaps/mutations.create_custom_recap`` (retailer/location/state/timezone
    derived from the event) so the recap is indistinguishable from an app-filed
    one, then runs the data-quality guard + admin notification off-thread.
    ``store_number``: what the BA left in the store number box (None: the form
    had no such box); ``store_number_shown``: what it was filled in with.
    ``product_sales``: None when the page sent none at all.
    ``submission``: the ``CheckinRecapSubmission`` of the page's submit key. When
    that key already filed a recap, that recap is updated, ``force_new`` or not.
    ``late_photos``: the photos follow a recap that key already filed. Only they
    are added, so a correction made since then stays, and nobody is told again.
    ``late_photo_blobs``: the photos that were still missing when it was filed.
    With it, a filed photo that was removed since is not added back.
    Returns the created recap."""
    from recaps import heic_conversion
    from recaps import models as rmodels
    from recaps.store_automap import enrich_store_suggestions
    from recaps.mutations import (
        _resolve_explicit_file_recap_category,
        _resolve_file_recap_category,
    )
    from recaps.signoff import assert_recap_signoff, stored_signoff_value
    from recaps.spend_amount import guard_spend_amount
    from utils.gcs import extract_blob_name_from_url
    from utils.stored_links import answer_file_key

    actor = ambassador.user
    own_recaps = rmodels.CustomRecap.objects.filter(event=event, ambassador=ambassador)
    tenant_for_mode = getattr(event, "tenant", None)
    if is_unbranded_photos_only_checkin(tenant_for_mode):
        field_values = []
        product_samples = []
        product_sales = []
        total_engagements = None
        used_corpo_card = False
        co_brands = None
    name = (event.name or "Recap").strip() or "Recap"
    if (store_name or "").strip():
        name = compose_store_recap_name(store_name, store_number or "")

    # Feel Free payable mileage: require the itinerary claim, then write the
    # computed miles into the template's Mileage field so the BA never re-types.
    from ambassadors.payable_mileage import (
        NeedsPayableMileage,
        get_claim_for_submit,
        inject_mileage_into_field_values,
        payable_mileage_enabled,
    )

    resolved_shift_for_miles = ""
    if force_new:
        resolved_shift_for_miles = resolve_force_new_shift_label(
            tenant=getattr(event, "tenant", None),
            event=event,
            ambassador=ambassador,
            force_new=True,
            shift_label=shift_label,
            resent_recap=_recap_filed_by(submission, own_recaps),
        ) or ""
    if payable_mileage_enabled(getattr(event, "tenant", None)):
        claim = get_claim_for_submit(
            ambassador=ambassador,
            event=event,
            shift_label=resolved_shift_for_miles or (shift_label or ""),
        )
        if claim is None:
            raise NeedsPayableMileage(
                "Tell us whether you started at storage and add your sampling stops before filing."
            )
        field_values = inject_mileage_into_field_values(
            template=template,
            field_values=field_values or [],
            payable_miles=claim.payable_miles,
        )

    field_values = inject_roadshow_calcs(
        template=template,
        field_values=field_values or [],
    )

    retailer = getattr(event, "retailer", None)
    location = getattr(event, "location", None) or (
        getattr(retailer, "location", None) if retailer else None
    )
    state = getattr(event, "state", None) or (
        getattr(location, "state", None) if location else None
    )
    timezone = getattr(event, "timezone", None)

    # Security scoping for caller-supplied ids:
    #  - photos must live under THIS session's own check-in prefix (never an
    #    arbitrary/foreign bucket path);
    #  - product samples must reference one of the event's own SKUs.
    expected_blob_prefix = f"recap_files/checkin/{event.uuid}/"
    allowed_product_ids = {
        str(p["id"])
        for p in _event_products(event, product_types=_template_product_types(template))
    }
    #  - a per-file category must be one of the buckets THIS EVENT'S PROGRAM
    #    actually offers. Anything else (absent, stale, forged) falls back to the
    #    "photos" sentinel below, so a tenant with no buckets configured —
    #    Total Wireless, Feel Free — behaves exactly as it did before buckets
    #    existed, and a forged id can at worst pick a different bucket of the
    #    brand's own rather than reach another tenant's category.
    offered_buckets = serialize_photo_buckets(event)
    allowed_category_ids = {b["id"] for b in offered_buckets}
    # Spend with no receipt is refused only when this page actually offered a
    # receipt bucket to put the photo in. Without one every photo lands in the
    # generic pile and the BA could never satisfy the rule.
    from ambassadors.checkin_receipt_ocr import find_multiple_receipt_blobs
    from recaps.receipt_gate import RecapMultipleReceipts, is_receipt_category

    bucket_names_by_id = {
        str(b["id"]): str(b.get("name") or "") for b in offered_buckets
    }
    offers_receipt_bucket = any(
        is_receipt_category(name) for name in bucket_names_by_id.values()
    )
    # Also resolve tenant FileRecapCategory names for any numeric category IDs
    # sent on attached files (e.g. tenants without explicit checkin_photo_buckets
    # or legacy receipt categories like "Product Spend").
    extra_cat_ids: set[int] = set()
    for file_input in files or []:
        if not isinstance(file_input, dict):
            continue
        rc = str(
            file_input.get("category") or file_input.get("categoryId") or ""
        ).strip()
        if rc.isdigit() and rc not in bucket_names_by_id:
            extra_cat_ids.add(int(rc))
    if isinstance(co_brands, list):
        for cb in co_brands:
            if not isinstance(cb, dict):
                continue
            for cb_file in cb.get("files") or []:
                if not isinstance(cb_file, dict):
                    continue
                rc = str(
                    cb_file.get("category") or cb_file.get("categoryId") or ""
                ).strip()
                if rc.isdigit() and rc not in bucket_names_by_id:
                    extra_cat_ids.add(int(rc))
    receipt_cat_names_by_id = dict(bucket_names_by_id)
    if extra_cat_ids and getattr(event, "tenant_id", None):
        from recaps.models import FileRecapCategory

        for cid, cname in FileRecapCategory.objects.filter(
            tenant_id=event.tenant_id, id__in=extra_cat_ids
        ).values_list("id", "name"):
            receipt_cat_names_by_id[str(cid)] = str(cname or "")

    # Server-side one-receipt-per-photo gate (runs BEFORE opening the DB
    # transaction so any fallback GCS/vision check never holds a DB lock).
    # Pass 1 checks the 24h verdict cache for every attached blob/SHA; Pass 2
    # runs a fast bounded check on uncached receipt-bucket photos (fail-open on
    # GCS/AI outages).
    submit_check_entries: list[dict] = []
    for file_input in files or []:
        if not isinstance(file_input, dict):
            continue
        raw = (
            file_input.get("blobName")
            or file_input.get("blob_name")
            or file_input.get("file")
        )
        blob_name = extract_blob_name_from_url(raw)
        if not blob_name or not blob_name.startswith(expected_blob_prefix):
            continue
        raw_cat = str(
            file_input.get("category") or file_input.get("categoryId") or ""
        ).strip()
        is_receipt = bool(
            raw_cat
            and is_receipt_category(
                receipt_cat_names_by_id.get(raw_cat, raw_cat)
            )
        )
        submit_check_entries.append(
            {
                "blob_name": blob_name,
                "sha256": str(
                    file_input.get("sha256") or file_input.get("contentSha256") or ""
                ),
                "is_receipt": is_receipt,
            }
        )
    if isinstance(co_brands, list):
        for cb in co_brands:
            if not isinstance(cb, dict):
                continue
            for cb_file in cb.get("files") or []:
                if not isinstance(cb_file, dict):
                    continue
                raw = (
                    cb_file.get("blobName")
                    or cb_file.get("blob_name")
                    or cb_file.get("file")
                )
                blob_name = extract_blob_name_from_url(raw)
                if not blob_name or not blob_name.startswith(expected_blob_prefix):
                    continue
                raw_cat = str(
                    cb_file.get("category") or cb_file.get("categoryId") or ""
                ).strip()
                submit_check_entries.append(
                    {
                        "blob_name": blob_name,
                        "sha256": str(
                            cb_file.get("sha256") or cb_file.get("contentSha256") or ""
                        ),
                        "is_receipt": is_receipt_category(
                            receipt_cat_names_by_id.get(raw_cat, raw_cat)
                        ),
                    }
                )
    if submit_check_entries:
        blocked_receipt_blobs = find_multiple_receipt_blobs(
            event=event,
            file_entries=submit_check_entries,
        )
        if blocked_receipt_blobs:
            raise RecapMultipleReceipts(blocked_receipt_blobs)

    with transaction.atomic():
        # Default is idempotent: a returning/edited check-in updates its
        # existing recap for this (event, BA) rather than filing a duplicate
        # (the page offers "Edit recap"; a flaky-network double-submit hits
        # this too). Field values + product samples are replaced; photos are
        # additive.
        #
        # Standing tenant links (Feel Free) are the exception: a BA can work
        # more than one shift in the same market on the same calendar day, and
        # those share ONE event. `force_new` files another recap instead of
        # overwriting the first. An empty clock-out stub is still reused so
        # we don't leave a blank row next to a real one. Per-event codes
        # never pass force_new — Liquid Death activations stay one-per-event.
        #
        # A submit key that already filed a recap updates THAT recap, never the
        # newest one. The lock makes two copies of one submit take turns, so the
        # second finds the recap the first just filed.
        if submission is not None:
            submission = (
                rmodels.CheckinRecapSubmission.objects.select_for_update()
                .filter(pk=submission.pk)
                .first()
            )
        resent_recap = _recap_filed_by(submission, own_recaps)
        # Late photos never go to another recap: when theirs is gone, it is filed
        # again.
        recap = resent_recap or (
            None if late_photos else own_recaps.order_by("-id").first()
        )
        photos_follow = late_photos and resent_recap is not None
        if photos_follow:
            field_values = product_samples = product_sales = []
            files, co_brands = _only_late_photos(files, co_brands, late_photo_blobs)
        if recap is not None and force_new and resent_recap is None:
            from recaps.filed import custom_filed_q

            if (
                rmodels.CustomRecap.objects.filter(id=recap.id)
                .filter(custom_filed_q())
                .exists()
            ):
                recap = None
        resolved_shift_label = ""
        if force_new:
            resolved_shift_label = resolve_force_new_shift_label(
                tenant=getattr(event, "tenant", None),
                event=event,
                ambassador=ambassador,
                force_new=True,
                shift_label=shift_label,
                resent_recap=resent_recap,
            )
            if resolved_shift_label:
                name = compose_shift_recap_name(name, resolved_shift_label)
        typed_name = _store_display_name(
            getattr(event, "name", "") or "", getattr(event, "address", "") or ""
        )
        typed_addr = (getattr(event, "address", "") or "").strip()
        number_fields = _typed_store_number_fields(
            event, recap, store_number, store_number_shown
        )
        exclude_aggregates = bool(third_party) and bool(
            getattr(getattr(event, "tenant", None), "checkin_recap_excludes_aggregates", False)
        )
        # All tenants: walk-up filings stay Needs review (approved=False)
        # until approveCustomRecap. Client Recaps / approved notify only
        # fire on that explicit approve path (Girl Beer still skips client
        # approved mail).
        if recap is None:
            recap = rmodels.CustomRecap.objects.create(
                name=name,
                submitted_at=dj_tz.now(),
                event=event,
                timezone=timezone,
                total_engagements=total_engagements,
                job=None,
                retailer=retailer,
                ambassador=ambassador,
                location=location,
                state=state,
                tenant_id=event.tenant_id,
                custom_recap_template=template,
                created_by=actor,
                is_third_party=third_party,
                exclude_from_aggregates=exclude_aggregates,
                source_label=source_label,
                typed_store_name=typed_name[:255] if third_party else "",
                typed_store_address=typed_addr if third_party else "",
                store_mapping_status="unmatched" if third_party else "",
                store_suggestions=(
                    # Offline heuristics only at filing — staff Map-this-store
                    # refreshes with Places + OpenAI via suggestCustomRecapStore.
                    enrich_store_suggestions(
                        getattr(event, "tenant", None),
                        typed_name,
                        typed_addr,
                        use_network=False,
                    )
                    if third_party
                    else []
                ),
                used_corpo_card=bool(used_corpo_card),
                **number_fields,
            )
        elif photos_follow:
            if recap.approved:
                raise RecapAlreadyApproved(RECAP_ALREADY_APPROVED_MESSAGE)
        else:
            # Staff approved this recap: the public link can no longer rewrite
            # it. (A standing link's force_new only lands here for a filed
            # recap when its own key filed it; otherwise it files a new row.)
            if recap.approved:
                raise RecapAlreadyApproved(RECAP_ALREADY_APPROVED_MESSAGE)
            recap.submitted_at = dj_tz.now()
            recap.total_engagements = total_engagements
            recap.custom_recap_template = template
            recap.updated_by = actor
            if third_party:
                recap.is_third_party = True
            if exclude_aggregates:
                recap.exclude_from_aggregates = True
            if source_label:
                recap.source_label = source_label
            update_fields = [
                "submitted_at",
                "total_engagements",
                "custom_recap_template",
                "updated_by",
                "updated_at",
                *(["is_third_party"] if third_party else []),
                *(["exclude_from_aggregates"] if exclude_aggregates else []),
                *(["source_label"] if source_label else []),
            ]
            # force_new reusing an empty stub still needs the second-shift
            # title — otherwise admin sees two rows both named the market.
            # A re-filed store recap takes the corrected store name/number.
            if (resolved_shift_label or (store_name or "").strip()) and recap.name != name:
                recap.name = name
                update_fields.append("name")
            if used_corpo_card is not None:
                recap.used_corpo_card = used_corpo_card
                update_fields.append("used_corpo_card")
            for field_name, value in number_fields.items():
                setattr(recap, field_name, value)
                update_fields.append(field_name)
            recap.save(update_fields=update_fields)
            old_answers = rmodels.CustomFieldValue.objects.filter(custom_recap=recap)
            if resent_recap is not None and product_sales is None:
                # The page leaves units sold out when it has none to send, and
                # an older page leaves them out of a copy that had to wait. On
                # a re-send that means "not sent", so the filed ones stay.
                sent_ids = {
                    str(fv.get("customFieldId") or fv.get("custom_field_id"))
                    for fv in field_values or []
                }
                kept = [
                    pk
                    for pk, field_id in old_answers.filter(
                        custom_field__custom_recap_template=template,
                        custom_field__name__istartswith="Units sold: ",
                    ).values_list("id", "custom_field_id")
                    if str(field_id) not in sent_ids
                ]
                old_answers = old_answers.exclude(id__in=kept)
            old_answers.delete()
            clear_saved_text(recap)
            rmodels.CustomRecapProductSample.objects.filter(
                custom_recap=recap
            ).delete()

        # Preload all template fields once (1 query instead of 1 per submitted field).
        template_fields_by_id = {
            cf.id: cf
            for cf in rmodels.CustomField.objects.select_related(
                "custom_field_type", "recap_section"
            ).filter(custom_recap_template_id=template.id)
        }
        cfv_to_create: list[rmodels.CustomFieldValue] = []
        refused_answers = 0
        for fv in field_values or []:
            raw_id = fv.get("customFieldId") or fv.get("custom_field_id")
            try:
                field_id = int(str(raw_id))
            except (TypeError, ValueError):
                continue
            custom_field = template_fields_by_id.get(field_id)
            if not custom_field:
                continue
            value = fv.get("value")
            if value is None:
                continue
            # The same rule as for the photos below: only one sent in here.
            named_file = answer_file_key(value)
            if named_file and not named_file.startswith(expected_blob_prefix):
                refused_answers += 1
                continue
            value = stored_signoff_value(
                custom_field,
                guard_spend_amount(
                    custom_field.name,
                    getattr(
                        getattr(custom_field, "custom_field_type", None), "name", ""
                    )
                    or "",
                    value,
                ),
                enforce_required=True,
            )
            cfv_to_create.append(
                rmodels.CustomFieldValue(
                    custom_recap=recap,
                    custom_field=custom_field,
                    value=str(value),
                    created_by=actor,
                )
            )
        if refused_answers:
            logger.warning(
                "checkin recap: rejected an out-of-scope file in %d answers", refused_answers
            )
        if cfv_to_create:
            rmodels.CustomFieldValue.objects.bulk_create(cfv_to_create)

        # Famus clerk sign-off, when the template asks for it. Other brands
        # have no such fields, so this returns without changing them. Clock-out
        # does not come through here. Photos that follow a filed recap bring no
        # answers, so what staff changed there since then does not stop them.
        if not photos_follow:
            assert_recap_signoff(template, recap)

        # Torch (and most retail templates) already ask "total number of
        # consumers sampled". That IS Spark's engagements metric — copy it
        # onto CustomRecap.total_engagements so the BA isn't asked twice
        # and the recap PDF / KPI still get a number.
        from recaps.types import _consumers_sampled_from_fields

        sampled = _consumers_sampled_from_fields(
            [(cfv.custom_field.name, cfv.value) for cfv in cfv_to_create]
        )
        if sampled is not None:
            recap.total_engagements = sampled
            recap.save(update_fields=["total_engagements", "updated_at"])

        samples_to_create: list[rmodels.CustomRecapProductSample] = []
        refused_products: list[int] = []
        for sample in product_samples or []:
            raw_pid = sample.get("productId") or sample.get("product_id")
            qty = sample.get("quantity")
            try:
                product_id = int(str(raw_pid))
                qty_int = int(qty)
            except (TypeError, ValueError):
                continue
            if qty_int <= 0:
                continue
            # Never reference a product outside this event's own SKU list — the
            # FE only offers these; a forged id would pull in another tenant's
            # product. (Empty allow-set ⇒ event has no products ⇒ skip all.)
            if str(product_id) not in allowed_product_ids:
                refused_products.append(product_id)
                continue
            samples_to_create.append(
                rmodels.CustomRecapProductSample(
                    custom_recap=recap,
                    created_by=actor,
                    product_id=product_id,
                    quantity=qty_int,
                )
            )
        _log_refused("product", refused_products)
        if samples_to_create:
            rmodels.CustomRecapProductSample.objects.bulk_create(samples_to_create)

        # Dynamic per-SKU sales capture (zero-migration): persist positive
        # per-product sold counts as standard "Units sold: <Product.name>"
        # CustomFieldValue rows so SKU Scorecard, Program Performance, PDF,
        # and exports attribute 100% of those units automatically.
        sales_cfv_to_create: list[rmodels.CustomFieldValue] = []
        if product_sales:
            from events.models import Product as EventProduct
            from recaps.shared_names import RecapLines, SharedNames

            dedup_sales: dict[int, int] = {}
            refused_sales: list[int] = []
            for sale in product_sales:
                if not isinstance(sale, dict):
                    continue
                raw_pid = sale.get("productId") or sale.get("product_id")
                qty = sale.get("quantity")
                try:
                    product_id = int(str(raw_pid))
                    qty_int = int(qty)
                except (TypeError, ValueError):
                    continue
                if qty_int <= 0:
                    continue
                if str(product_id) not in allowed_product_ids:
                    refused_sales.append(product_id)
                    continue
                dedup_sales[product_id] = qty_int
            _log_refused("product sale", refused_sales)

            if dedup_sales:
                prods_by_id = {
                    p.id: p
                    for p in EventProduct.objects.filter(
                        id__in=list(dedup_sales.keys())
                    ).only("id", "name")
                }
                num_type, _ = rmodels.CustomRecapFieldType.objects.get_or_create(
                    name="number", defaults={"created_by": actor}
                )
                fields_with_section = [
                    cf
                    for cf in template_fields_by_id.values()
                    if getattr(cf, "recap_section_id", None) is not None
                    and getattr(cf, "recap_section", None) is not None
                ]
                fields_with_section.sort(
                    key=lambda cf: (
                        getattr(cf.recap_section, "order", 0) or 0,
                        cf.recap_section.id,
                    )
                )
                target_section = (
                    fields_with_section[0].recap_section if fields_with_section else None
                )
                if target_section is None:
                    target_section, _ = rmodels.RecapSection.objects.get_or_create(
                        name="Sales by Product",
                        tenant=event.tenant,
                        defaults={"created_by": actor},
                    )
                existing_cf_by_lower = {
                    (cf.name or "").strip().lower(): cf
                    for cf in template_fields_by_id.values()
                }
                names = SharedNames.for_tenant(event.tenant_id)
                recap_lines = RecapLines(names, [recap.id])
                sales_cf_ids_to_replace: list[int] = []
                for product_id, qty_int in dedup_sales.items():
                    prod = prods_by_id.get(product_id)
                    if not prod or not (prod.name or "").strip():
                        continue
                    sold_name = prod.name.strip()
                    meant = recap_lines.products(sold_name, f"C{recap.id}")
                    if meant is not None and product_id not in meant:
                        # Two product lines share the name and this recap does
                        # not lead back to the right one: write the line too.
                        sold_name = names.label(product_id, sold_name)
                    field_name = f"Units sold: {sold_name}"
                    cf = existing_cf_by_lower.get(field_name.lower())
                    if cf is None:
                        cf = rmodels.CustomField.objects.create(
                            name=field_name,
                            required=False,
                            custom_recap_template=template,
                            custom_field_type=num_type,
                            recap_section=target_section,
                            created_by=actor,
                        )
                        existing_cf_by_lower[field_name.lower()] = cf
                        template_fields_by_id[cf.id] = cf
                    sales_cf_ids_to_replace.append(cf.id)
                    sales_cfv_to_create.append(
                        rmodels.CustomFieldValue(
                            custom_recap=recap,
                            custom_field=cf,
                            value=str(qty_int),
                            created_by=actor,
                        )
                    )
                if sales_cf_ids_to_replace:
                    rmodels.CustomFieldValue.objects.filter(
                        custom_recap=recap,
                        custom_field_id__in=sales_cf_ids_to_replace,
                    ).delete()
                if sales_cfv_to_create:
                    rmodels.CustomFieldValue.objects.bulk_create(sales_cfv_to_create)

        existing_blobs = set(
            rmodels.CustomRecapFile.objects.filter(custom_recap=recap).values_list(
                "url", flat=True
            )
        )
        existing_bucket_shas: set[tuple[int | None, str]] = {
            (cat_id, normalize_content_sha256(sha))
            for cat_id, sha in rmodels.CustomRecapFile.objects.filter(
                custom_recap=recap
            )
            .exclude(content_sha256="")
            .values_list("file_recap_category_id", "content_sha256")
            if normalize_content_sha256(sha)
        }
        default_file_type = None
        # Resolve each distinct category once, not once per photo — a BA files
        # 20 shots across 4 buckets and the resolver hits the DB every call.
        category_cache: dict[str, object] = {}
        thumb_blobs_to_prewarm: list[str] = []
        files_to_create: list[rmodels.CustomRecapFile] = []
        refused_blobs: list[str] = []
        sent_twice = 0
        for file_input in files or []:
            raw = file_input.get("blobName") or file_input.get("blob_name") or file_input.get("file")
            blob_name = extract_blob_name_from_url(raw)
            if not blob_name:
                continue
            # Only accept a blob this session actually uploaded (its own
            # check-in prefix) — reject any arbitrary/foreign bucket path a
            # forged request might supply, and skip re-submitted duplicates.
            if not blob_name.startswith(expected_blob_prefix):
                refused_blobs.append(blob_name)
                continue
            if blob_name in existing_blobs:
                continue
            existing_blobs.add(blob_name)
            if default_file_type is None:
                default_file_type = rmodels.FileType.objects.first()
            if default_file_type is None:
                # No file types configured at all — skip photos rather than 500.
                logger.warning("checkin recap: no FileType available; skipping photo")
                break
            # Which bucket the BA dropped this photo into.
            #
            # A validated bucket id is a REAL PK and must NOT go through
            # _resolve_file_recap_category: that helper reads "1"/"2" as
            # positional SENTINELS (photos / receipts) before it ever looks at
            # PKs, and a tenant's own category can legitimately have PK 1 or 2.
            # LD's "Table Set Up" is PK 2, so routing it through the resolver
            # filed every table shot under "Receipts" — the same mis-file this
            # feature exists to end. `_resolve_explicit_file_recap_category` is
            # the PK-only counterpart: tenant-scoped, no sentinel reading.
            #
            # Everything else — no category (every brand without buckets), a
            # stale id from a page loaded before the buckets changed, a forged
            # one — falls back to the "1" sentinel and lands in the tenant's
            # "photos" category, the same bucket the app/web recap forms use.
            #
            # A stale id also covers a BA who switched PROGRAMS on a page they
            # left open: the other program's bucket isn't in this event's
            # allow-set, so the photo lands in the generic pile rather than in a
            # bucket this program never offered.
            raw_category = (
                file_input.get("category") or file_input.get("categoryId") or ""
            )
            raw_category = str(raw_category).strip()
            if raw_category not in allowed_category_ids:
                raw_category = ""
            if raw_category not in category_cache:
                resolved = None
                if raw_category:
                    # Always tenant-scoped, so this can never reach another
                    # brand's category even if the id were somehow forged past
                    # the allow-set above.
                    resolved = _resolve_explicit_file_recap_category(
                        raw_category, tenant_id=event.tenant_id
                    )
                if resolved is None:
                    resolved = _resolve_file_recap_category(
                        "1", tenant_id=getattr(event, "tenant_id", None)
                    )
                category_cache[raw_category] = resolved
            file_recap_category = category_cache[raw_category]
            content_sha = normalize_content_sha256(
                file_input.get("sha256") or file_input.get("contentSha256") or ""
            )
            bucket_sha_key = (
                getattr(file_recap_category, "id", None),
                content_sha,
            )
            if content_sha and bucket_sha_key in existing_bucket_shas:
                sent_twice += 1
                continue
            if content_sha:
                existing_bucket_shas.add(bucket_sha_key)
            files_to_create.append(
                rmodels.CustomRecapFile(
                    name=f"Web check-in photo for {name}",
                    url=blob_name,
                    file_type=default_file_type,
                    file_recap_category=file_recap_category,
                    custom_recap=recap,
                    approved=False,
                    content_sha256=content_sha,
                    created_by=actor,
                )
            )
            if heic_conversion.is_heic_blob(blob_name):
                # After commit, via Cloud Tasks (same path as other recap
                # uploads). Never convert inline — 8 iPhone HEICs on LTE
                # would block File recap for the whole request.
                heic_conversion.schedule_jpg_sibling_blob(blob_name)
            else:
                thumb_blobs_to_prewarm.append(blob_name)

        _log_refused("blob", refused_blobs)
        if sent_twice > 0:
            logger.info(
                "checkin recap: skipped %d duplicate photos on recap %s", sent_twice, recap.id
            )
        if files_to_create:
            rmodels.CustomRecapFile.objects.bulk_create(files_to_create)

        if cfv_to_create or samples_to_create or sales_cfv_to_create or files_to_create:
            from recaps.report_cache import bump_tenant_report_cache

            _tid = event.tenant_id
            transaction.on_commit(lambda: bump_tenant_report_cache(_tid))

        if thumb_blobs_to_prewarm:
            from utils.thumb_views import schedule_photo_thumbs

            schedule_photo_thumbs(thumb_blobs_to_prewarm)

        # A recap with no photo on it is not a filed shift, it's an empty row in
        # the client's report. The page has always refused to submit one; this
        # closes the same door on the API, which until now would accept a
        # hand-made request with `files: []` and file exactly that.
        #
        # Deliberately a check on what the recap ENDS UP with, not on what this
        # request carried:
        #  - a request whose blobs were ALL rejected above (out-of-scope prefix,
        #    forged path) leaves no photo behind, and is the adversarial case
        #    this is for — counting the request's `files` would wave it through;
        #  - an EDIT of a recap that already has photos is a shift WITH photos,
        #    so re-submitting it carrying none is legitimate. The page happens to
        #    block that today (`photos` state starts empty, so a BA must re-add
        #    one to edit), but that is a page-side quirk worth fixing, and this
        #    must not be the thing standing in the way when it is;
        #  - photos that follow a filed recap may all be another brand's, with
        #    none left on this one because staff removed them.
        if (
            not photos_follow
            and not rmodels.CustomRecapFile.objects.filter(custom_recap=recap).exists()
        ):
            raise RecapNeedsAPhoto(
                f"recap for event {event.uuid} would have no photo; refusing"
            )

        # Spend entered → a receipt photo must be on the recap. Same posture as
        # the photo floor above: judged on what the recap ENDS UP with (an edit
        # of a recap that already has its receipt needs none re-sent), raised
        # inside the transaction so a refused edit rolls all of itself back.
        # Photos are uploaded to GCS before this request and arrive as blob
        # refs, so this never blocks an upload, only the filing.
        from recaps.receipt_gate import assert_custom_recap_has_receipt

        # Photos that follow a filed recap only add to it: a receipt staff took
        # off since then is not a reason to turn them away.
        if not photos_follow:
            assert_custom_recap_has_receipt(
                recap, offers_receipt_bucket=offers_receipt_bucket
            )

        if photos_follow:
            # The other brands' recaps get the photos too. Their answers stay.
            co_activation.add_late_photos(
                host_recap=recap,
                new_host_files=files_to_create,
                co_brands=co_brands,
                actor=actor,
                allowed_blob_prefix=expected_blob_prefix,
            )
        elif co_brands is not None:
            # None = a page that predates multi-brand recaps: leave any slices.
            co_activation.write_co_brand_slices(
                host_recap=recap,
                host_event=event,
                ambassador=ambassador,
                actor=actor,
                co_brands=co_brands,
                allowed_blob_prefix=expected_blob_prefix,
            )

        # Saved together with the recap, so a request that dies right after
        # this still leaves the key pointing at what it filed.
        if submission is not None and getattr(submission, "recap_id", None) != recap.id:
            submission.recap = recap
            submission.save(update_fields=["recap"])

    if recap.approved:
        from ambassadors.walkup import approve_booking_for_recap

        try:
            approve_booking_for_recap(
                ambassador_id=ambassador.id,
                event_id=event.id,
                actor=actor,
            )
        except Exception:  # noqa: BLE001 — never fail a filed recap on hours
            logger.exception(
                "checkin recap: approved booking hours failed recap=%s", recap.id
            )

    # Retryable finalize (DQ + notify + walk-up auto-link). Never fails the
    # already-committed CustomRecap — status lives on finalize_* columns.
    from ambassadors.finalize_recap import enqueue_finalize_recap

    # Photos that follow a filed recap: people were told when it was filed, and a
    # saved draft is by now one of another recap or of an edit not sent yet.
    enqueue_finalize_recap(recap.id, notify=not photos_follow)
    if photos_follow:
        return recap
    try:
        from ambassadors.walkup_draft import clear_walkup_recap_draft

        clear_walkup_recap_draft(
            event=event, ambassador=ambassador, force_new=force_new
        )
    except Exception:  # noqa: BLE001 — a filed recap must not fail on draft cleanup
        logger.exception("walkup draft clear failed recap=%s", recap.id)
    return recap


def _finalize_recap_offthread(recap_id: int) -> None:
    """Compat wrapper — prefer :func:`ambassadors.finalize_recap.run_finalize_recap`.

    Kept so existing tests and callers keep working. Runs inline (not
    enqueued) with the same fresh-connection + status persistence path.
    """
    from ambassadors.finalize_recap import run_finalize_recap

    try:
        run_finalize_recap(recap_id)
    except Exception:  # noqa: BLE001 — never fail the recap on finalize trouble
        logger.exception("checkin recap: finalize thread failed id=%s", recap_id)


# --------------------------------------------------------------------------
# Public context payload
# --------------------------------------------------------------------------
def _brand_primary_color(tenant) -> str | None:
    from utils.brand_color import tenant_brand_hex

    return tenant_brand_hex(
        tenant,
        keys=("--p", "primary", "--color-primary", "--recap-brand"),
    )


def _brand_image_url(tenant) -> str | None:
    """Same public URL tenantPublic.image returns, so /checkin and
    /spark-form feed TenantLogo the same mark."""
    if tenant is None:
        return None
    field_file = getattr(tenant, "image", None)
    if not field_file:
        return None
    try:
        blob = field_file.name
    except Exception:
        blob = str(field_file)
    if not blob:
        return None
    from utils.stored_links import CATALOG_PICTURE_FOLDERS, saved_file_url

    return saved_file_url(blob, CATALOG_PICTURE_FOLDERS)


def _brand_payload(tenant) -> dict:
    if is_unbranded_photos_only_checkin(tenant):
        return {
            "name": "",
            "primaryColor": None,
            "image": None,
            "logoUrl": None,
            "requestUrlName": None,
        }
    image = _brand_image_url(tenant)
    slug = ""
    if tenant is not None:
        slug = (
            getattr(tenant, "request_url_name", None)
            or getattr(tenant, "slug", None)
            or ""
        )
    return {
        "name": (getattr(tenant, "name", None) or "") if tenant else "",
        "primaryColor": _brand_primary_color(tenant) if tenant else None,
        "image": image,
        "logoUrl": image,
        "requestUrlName": slug or None,
    }


def build_checkin_resources(tenant, *, recap_only: bool = False) -> list[dict]:
    """The BA-facing resource buttons for this tenant's check-in page.

    Prefers the `checkin_resources` list and falls back to synthesising one
    entry from the legacy single `checkin_training_url`. The fallback is what
    makes this safe to deploy ahead of any seeding: a tenant whose only config
    is the old field still gets its card, whether or not migration 0036's data
    step has run against this database.

    ``recap_only`` is the 3rd-party / agency twin (Torch TH-AGENCY): drop
    entries marked ``hideOnRecapOnly`` (BA Sampling Guide) while leaving
    Product Sales Sheets and every other button alone. The BA clock link
    and confirmation emails still see the full list.
    """
    if tenant is None:
        return []

    resources = normalize_checkin_resources(getattr(tenant, "checkin_resources", None))
    if resources:
        return _public_resource_urls(resources, recap_only=recap_only)

    legacy = (getattr(tenant, "checkin_training_url", "") or "").strip()
    if not legacy:
        return []
    return _public_resource_urls(
        normalize_checkin_resources(
            [
                {
                    "label": "BA reference & training",
                    "kind": "link",
                    "url": legacy,
                    "note": "Field guide, video, product sheets",
                }
            ]
        ),
        recap_only=recap_only,
    )


def _public_resource_urls(
    resources: list[dict], *, recap_only: bool = False
) -> list[dict]:
    """Rewrite stored admin/spark hosts onto the BA-facing client origin.

    Feel Free PDFs were seeded with admin.igniteproductions.co; field
    phones have failed DNS on that host. ``public_help_url`` is the same
    rewrite event-confirmation emails already use, and it also swaps one of
    our own file addresses for a link that does not expire.

    Strips the internal ``hideOnRecapOnly`` flag from the public payload
    (and drops those rows entirely when ``recap_only``). Also drops the
    Torch BA Sampling Guide by label/URL when the stored JSON has not yet
    been re-seeded with the flag (deploy-before-apply safe).
    """
    from events.event_confirmations import public_help_url

    out: list[dict] = []
    for row in resources:
        if recap_only and _hidden_on_recap_only(row):
            continue
        url = public_help_url(row.get("url") or "")
        if not url:
            continue
        public = {
            "label": row["label"],
            "kind": row["kind"],
            "url": url,
        }
        if row.get("note"):
            public["note"] = row["note"]
        out.append(public)
    return out


def _hidden_on_recap_only(row: dict) -> bool:
    """True when this resource must not show on an agency / recap-only link."""
    if row.get("hideOnRecapOnly") is True:
        return True
    label = (row.get("label") or "").strip().lower()
    url = (row.get("url") or "").lower()
    # Torch (and same-named decks elsewhere): BA Sampling Guide stays on the
    # clock walk-up + confirmation emails, not the 3rd-party twin.
    if label == "ba sampling guide":
        return True
    if "ba-sampling-guide.pdf" in url:
        return True
    return False


def _public_training_url(tenant) -> str:
    if tenant is None:
        return ""
    from events.event_confirmations import public_help_url

    return public_help_url(getattr(tenant, "checkin_training_url", "") or "")


def _training_url_from_resources(resources: list[dict]) -> str:
    """First pdf/link URL from a public resources list (legacy trainingUrl)."""
    for kind in ("pdf", "link"):
        for row in resources:
            if row.get("kind") == kind and (row.get("url") or "").strip():
                return row["url"].strip()
    return ""


def build_public_context(event, ambassador=None) -> dict:
    """The JSON the public page renders: event + brand + template, and — when a
    session already exists (ambassador given) — that BA's current clock/recap
    state so a returning link resumes where they left off."""
    tenant = getattr(event, "tenant", None)
    # Keep the SCHEDULED START and the CALENDAR DATE apart. They used to be
    # coalesced into one `startTime`, which was fine for a pre-booked event but
    # wrong for a walk-in: those have no start_time, so the page fell back to
    # `date` — stored at noon UTC — and rendered it as a clock time. A BA in
    # Nevada checking in for Aug 1 saw "Sat, Aug 1 · 5 AM" for a shift that has
    # no start time at all. Sending them separately lets the page show a time
    # only when there genuinely is one.
    start = getattr(event, "start_time", None)
    end = getattr(event, "end_time", None)
    day = getattr(event, "date", None)
    req = getattr(event, "request", None)
    payload = {
        "event": {
            "uuid": str(event.uuid),
            "name": event.name,
            "address": getattr(event, "address", None),
            "startTime": start.isoformat() if start else None,
            "endTime": end.isoformat() if end else None,
            "date": day.isoformat() if day else None,
            "storeManagerName": (
                (getattr(req, "store_manager_name", None) or "").strip() or None
            ),
            "storeManagerPhone": (
                (getattr(req, "store_manager_phone", None) or "").strip() or None
            ),
        },
        "brand": _brand_payload(tenant),
        # Same BA-facing references the tenant landing screen shows, repeated
        # here so they stay reachable mid-shift once the BA is clocked in.
        "resources": build_checkin_resources(tenant),
        # Legacy single-URL twin of `resources`. Still sent because the API
        # deploys BEFORE the front-end: dropping it would blank Liquid Death's
        # card on the live page for however long that gap lasts.
        "trainingUrl": _public_training_url(tenant),
        "template": serialize_template(event),
        # Labelled photo dropzones for the recap step, for THIS event's program.
        # Empty for every brand that hasn't opted in, which is the page's signal
        # to keep its single generic "Photos" grid.
        "photoBuckets": serialize_photo_buckets(event),
        # Multi-brand activation options (null for standalone brands).
        "coBrands": serialize_co_brand_options(event),
        # Same key the standing-link landing payload sends. Without it the
        # clocked-in page cannot tell market (Feel Free) from store (Torch)
        # and hides Log this stop.
        "locationMode": tenant_location_mode(tenant),
        # Time-sheet-only brand: the page is a clock and nothing else.
        "timesheetOnly": is_timesheet_only(tenant),
        # Unbranded clock + photos-only link (e.g. KA-FE8ZXR): clock in/out + pictures only.
        "photosOnly": is_unbranded_photos_only_checkin(tenant),
    }
    # Store Prep Kit: logistics + last shelf + SKUs + training for BA shift cards.
    # Soft-fail so an older front or a logistics miss never blanks the check-in.
    if not payload["timesheetOnly"] and not payload["photosOnly"]:
        try:
            from recaps.store_prep_kit import build_store_prep_kit, prep_kit_is_empty

            kit = build_store_prep_kit(event)
            if not prep_kit_is_empty(kit):
                payload["storePrepKit"] = kit
        except Exception:  # noqa: BLE001
            logger.exception("storePrepKit failed event=%s", getattr(event, "id", None))
    if payload["timesheetOnly"]:
        strip_for_timesheet_only(payload)
    if ambassador is not None and not payload["timesheetOnly"] and not payload["photosOnly"]:
        # The product-questions box only shows once the BA has identified.
        from ambassadors.product_qa import public_state

        payload["productQa"] = public_state(tenant)
        try:
            from academy.readiness import cert_status_for_ba

            payload["brandReadiness"] = cert_status_for_ba(
                tenant.id, ambassador=ambassador
            )
        except Exception:  # noqa: BLE001 — readiness badge must never block check-in
            logger.exception("brandReadiness failed event=%s", getattr(event, "id", None))
    if requires_store_identity(tenant, event) and not payload["timesheetOnly"] and not payload["photosOnly"]:
        payload["storeIdentity"] = store_identity_prefill(event)
    elif (
        ambassador is not None
        and not is_torch_tenant(tenant)
        and not payload["timesheetOnly"]
        and not payload["photosOnly"]
    ):
        try:
            from recaps.store_numbers import store_number_ask

            ask = store_number_ask(event)
            if ask is not None:
                payload["storeNumberAsk"] = ask
        except Exception:  # noqa: BLE001 — an optional box must never block check-in
            logger.exception("storeNumberAsk failed event=%s", getattr(event, "id", None))
    # Which program this event is — so a BA who picked one can see the page
    # agreed with them before they start filling in a 15-field form.
    etype = getattr(event, "event_type", None)
    if etype is not None and not payload["photosOnly"]:
        payload["event"]["eventType"] = {
            "id": str(etype.id),
            "name": etype.name or "",
        }
    # The link's programs, so a BA who picked the wrong one can switch
    # ("Wrong program? Change it"). Only on a brand that runs more than one.
    if ambassador is not None and not payload["timesheetOnly"] and not payload["photosOnly"]:
        programs, program_title = checkin_program_picker(tenant)
        if len(programs) > 1:
            payload["eventTypes"] = programs
            payload["programPickerTitle"] = program_title
    if ambassador is not None:
        payload["session"] = {
            "ambassadorName": (
                f"{ambassador.user.first_name or ''}".strip() or "You"
                if getattr(ambassador, "user", None)
                else "You"
            ),
            "clock": clock_state(ambassador_id=ambassador.id, event_id=event.id),
            "hasRecap": has_recap(ambassador_id=ambassador.id, event_id=event.id),
            "pendingReview": not bool(getattr(ambassador, "is_active", False)),
            # Only present when the gig has track_mileage on, so the control
            # never appears for brands that don't reimburse driving.
            "mileage": mileage_state(ambassador=ambassador, event=event),
            "stops": sampling_stops(ambassador=ambassador, event=event),
            # Feel Free storage→stops payable mileage (distinct from GPS
            # odometer above). Present when Tenant.checkin_storage_units is set.
            "payableMileage": _payable_mileage_session(ambassador=ambassador, event=event),
        }
        if payload.get("eventTypes"):
            from ambassadors.program_change import program_change_state

            payload["session"]["programChange"] = program_change_state(
                event=event, ambassador=ambassador
            )
        # "Wrong store? Fix it" (or "Wrong location?" on a time clock).
        try:
            from ambassadors.store_change import store_change_state

            payload["session"]["storeChange"] = store_change_state(
                event=event, ambassador=ambassador
            )
        except Exception:  # noqa: BLE001 — the fix control is optional
            logger.exception("store change state failed event=%s", event.id)
        from ambassadors.walkup_draft import drafts_for_session

        drafts = drafts_for_session(event=event, ambassador=ambassador)
        if drafts.get("shift"):
            payload["session"]["recapDraft"] = drafts["shift"]
        if drafts.get("additional"):
            payload["session"]["additionalRecapDraft"] = drafts["additional"]
    if payload.get("photosOnly"):
        strip_for_photos_only(payload)
    return payload


def _payable_mileage_session(*, ambassador, event) -> dict:
    from ambassadors.payable_mileage import payable_mileage_state

    return payable_mileage_state(ambassador=ambassador, event=event)


# ---------------------------------------------------------------------------
# Tenant-wide standing check-in
# ---------------------------------------------------------------------------
#
# The per-event link above needs an activation to exist first. A tenant's
# `checkin_code` is the standing twin: ONE durable link, pinned on the client's
# page, that any BA can open. They supply the store + date and Spark
# finds-or-creates the event, so nobody has to pre-build the activation.
#
# The find-or-create key is (tenant, normalized address, calendar date). That is
# deliberately the "same place, same day" identity rather than one-event-per-BA,
# because several BAs commonly work a single location together: the first to
# check in creates the event, everyone after joins it, and each gets their own
# booking, their own hours and their own recap on that shared event.


def resolve_checkin_target(code: str):
    """Resolve a check-in code to what it points at.

    Returns ``("event", event)``, ``("tenant", tenant)`` or ``(None, None)``.
    Event codes are tried FIRST so every link already in circulation keeps its
    exact current behaviour; the tenant code is a fallback, never an override.
    """
    event = resolve_event_by_code(code)
    if event is not None:
        return "event", event

    from tenants.models import Tenant

    clean = (code or "").strip()
    if not clean:
        return None, None
    if clean.upper().startswith("PA-"):
        from pilot.workspaces import resolve_checkin_target_for_assignment

        return resolve_checkin_target_for_assignment(clean)
    tenant = Tenant.objects.filter(checkin_code__iexact=clean).first()
    if tenant is not None:
        return "tenant", tenant
    tenant = Tenant.objects.filter(checkin_recap_code__iexact=clean).first()
    if tenant is not None:
        return "tenant", tenant
    tenant = Tenant.objects.filter(checkin_team_code__iexact=clean).first()
    if tenant is not None:
        return "tenant", tenant
    return None, None


def _code_matches(code: str, stored) -> bool:
    stored = (stored or "").strip()
    return bool(stored) and stored.lower() == (code or "").strip().lower()


def is_third_party_code(code: str, tenant) -> bool:
    """True when ``code`` is this tenant's 3rd-party agency URL (TH-AGENCY):
    no clock, no program picker, typed store, optionally out of totals."""
    clean = (code or "").strip()
    if clean.upper().startswith("PA-"):
        from pilot.workspaces import resolve_assignment_by_submission_code

        assignment = resolve_assignment_by_submission_code(clean)
        return bool(assignment and assignment.tenant_id == getattr(tenant, "id", None))
    return _code_matches(code, getattr(tenant, "checkin_recap_code", None))


def is_team_recap_code(code: str, tenant) -> bool:
    """True when ``code`` is this tenant's client-team recap URL: no clock,
    but the program picker stays and recaps count in totals."""
    return _code_matches(code, getattr(tenant, "checkin_team_code", None))


def is_recap_only_code(code: str, tenant) -> bool:
    """True when ``code`` files recaps with no time clock — the agency link
    or the client-team link.

    The BA clock link (`checkin_code`) is tried first in resolve, so a
    mistaken duplicate of the codes would still clock. This helper is
    the page/API switch for skipping punch.
    """
    return is_third_party_code(code, tenant) or is_team_recap_code(code, tenant)


def team_recap_source_label(code: str, tenant) -> str:
    """The "Submitted by …" stamp for recaps filed through ``code`` ("" when
    ``code`` isn't the tenant's client-team link)."""
    clean = (code or "").strip()
    if clean.upper().startswith("PA-"):
        from pilot.workspaces import resolve_assignment_by_submission_code

        assignment = resolve_assignment_by_submission_code(clean)
        if assignment is not None:
            return f"Submitted by {assignment.provider.name}"[:80]
    if not is_team_recap_code(code, tenant):
        return ""
    return (getattr(tenant, "checkin_team_label", "") or "").strip()[:80]


def recap_only_identity_phone(
    *, first_name: str, last_name: str, email: str | None
) -> str:
    """Stable fake phone so a 3rd-party filer without a number reuses one stub.

    Walk-up identity is phone-keyed (``checkin-{digits}@walkup.spark``). Agency
    recaps only require a name; hashing name+email keeps the same person on
    the same ambassador without colliding with a real NANP number.
    """
    raw = (
        f"{(first_name or '').strip().lower()}|"
        f"{(last_name or '').strip().lower()}|"
        f"{(email or '').strip().lower()}"
    )
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    n = int(digest[:12], 16) % (10**10)
    return f"000{n:010d}"


def normalize_place(value: str) -> str:
    """The 'is this the same store?' key: case-, punctuation- and
    spacing-insensitive, so `1155 E. State St.` and `1155 e state st` are one
    place and two BAs there don't fork into two events."""
    v = (value or "").strip().lower()
    v = re.sub(r"[^\w\s]", " ", v)
    return re.sub(r"\s+", " ", v).strip()


# Street-type suffix words we drop from the *core* key (number + name +
# city/state) so ZIP/USA noise and geocoder spelling don't fork a walk-in.
# A scheduled event carries an admin-TYPED address ("1201 Avocado Ave"); a
# walk-in's address is REVERSE-GEOCODED from the BA's phone GPS ("1201 Avocado
# Boulevard, El Cajon, CA 92020"). Those name one place, but normalize_place()
# keeps them distinct (ave≠boulevard, and one carries a ZIP), so the walk-in
# forks a duplicate event and the scheduled row is left reading DUE.
#
# Dropping EVERY suffix from the key is too loose: "100 Oak St" and
# "100 Oak Ave" in the same city collapse to the same core and a walk-in
# attaches recap/hours/photos to the wrong event. Matching therefore also
# compares a canonical suffix *family* (Ave↔Boulevard for the Vons
# geocoder pair; St stays St). See :func:`addresses_fuzzy_match`.
_STREET_SUFFIXES = {
    "ave", "avenue", "blvd", "boulevard", "st", "street", "rd", "road",
    "dr", "drive", "ln", "lane", "ct", "court", "cir", "circle", "pl",
    "place", "way", "ter", "terrace", "hwy", "highway", "pkwy", "parkway",
    "sq", "square", "trl", "trail", "pike", "plaza", "row", "run", "path",
    "loop", "aly", "alley", "expy", "expressway", "fwy", "freeway", "byp",
    "bypass", "xing", "crossing", "commons", "center", "ctr", "mall",
}

# Geocoder / USPS spellings of the SAME road type. Ave+Blvd share a family
# because reverse-geocode of the Vons at 1201 Avocado returns "Boulevard"
# while ops types "Ave". Hwy joins that family too: "Dixie Highway" and
# "Dixie Blvd" are the same road under admin vs geocoder spelling. St/Street
# is a different family — Oak St ≠ Oak Ave.
_SUFFIX_CANON = {
    "ave": "ave",
    "avenue": "ave",
    "blvd": "ave",
    "boulevard": "ave",
    "st": "st",
    "street": "st",
    "rd": "rd",
    "road": "rd",
    "dr": "dr",
    "drive": "dr",
    "ln": "ln",
    "lane": "ln",
    "ct": "ct",
    "court": "ct",
    "cir": "cir",
    "circle": "cir",
    "pl": "pl",
    "place": "pl",
    "ter": "ter",
    "terrace": "ter",
    "hwy": "ave",
    "highway": "ave",
    "pkwy": "pkwy",
    "parkway": "pkwy",
    "sq": "sq",
    "square": "sq",
    "trl": "trl",
    "trail": "trl",
    "aly": "aly",
    "alley": "aly",
    "expy": "expy",
    "expressway": "expy",
    "fwy": "fwy",
    "freeway": "fwy",
    "byp": "byp",
    "bypass": "byp",
    "xing": "xing",
    "crossing": "xing",
    "ctr": "ctr",
    "center": "ctr",
}
for _suffix in _STREET_SUFFIXES:
    _SUFFIX_CANON.setdefault(_suffix, _suffix)

# Country tokens that a reverse-geocoder tacks on (", USA") but an admin
# rarely types — dropped so "…El Cajon, CA 92020, USA" and "…El Cajon, CA
# 92020" collapse to the same place.
_ADDR_COUNTRY_TOKENS = {"usa", "us", "united", "states"}

# Directional words → a single canonical form. A reverse-geocoder spells them
# out ("North Clybourn Avenue") while an admin abbreviates ("N Clybourn Ave"),
# so we fold both to the abbreviation before comparing. Trailing forms
# ("Dixie Highway South") are collected into the same slot as leading ones
# ("S Dixie Blvd") so token order does not fork a match.
_DIRECTIONALS = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
# Single-letter leading abbrevs only. Two-letter NE/NW/SE/SW stay as place
# tokens so state "NE" (Nebraska) is not mistaken for a quadrant — full words
# like "Northeast" still fold via _DIRECTIONALS into dirs.
_DIRECTIONAL_ABBREVS = {"n", "s", "e", "w"}

# Full single-token state name → USPS abbreviation. Walk-in GPS reverse-geocode
# often spells "Kentucky" while Tracker rows store "KY". Two-word states
# (New York, …) stay as separate tokens — rare on these Famus rows.
_US_STATE_FOLD = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct",
    "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi",
    "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia",
    "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me",
    "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo",
    "montana": "mt", "nebraska": "ne", "nevada": "nv", "ohio": "oh",
    "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt",
    "virginia": "va", "washington": "wa", "wisconsin": "wi",
    "wyoming": "wy",
}


def _address_parse(
    value: str,
) -> tuple[str | None, list[str], list[str], str]:
    """Parse an address into ``(number|None, dirs, place_tokens, suffix)``.

    Directionals (leading or trailing) are collected into ``dirs``; street-type
    suffix / ZIP / USA are dropped; full state names fold to USPS abbreviations.
    ``number`` is None when the string does not begin with a street number.
    """
    base = normalize_place(value)
    if not base:
        return None, [], [], ""
    toks = base.split()
    number: str | None = None
    start = 0
    if toks[0].isdigit():
        number = toks[0]
        start = 1
    dirs: list[str] = []
    place: list[str] = []
    suffix = ""
    for t in toks[start:]:
        if t in _SUFFIX_CANON:
            if not suffix:
                suffix = _SUFFIX_CANON[t]
            continue
        if t in _ADDR_COUNTRY_TOKENS:
            continue
        if re.fullmatch(r"\d{5}", t):
            continue
        if t in _DIRECTIONALS:
            dirs.append(_DIRECTIONALS[t])
            continue
        if t in _DIRECTIONAL_ABBREVS:
            dirs.append(t)
            continue
        place.append(_US_STATE_FOLD.get(t, t))
    return number, dirs, place, suffix


def address_core_parts(value: str) -> tuple[str, str]:
    """Split an address into ``(core_key, canonical_suffix)``.

    ``core_key`` is number + directionals + street name + city/state (suffix/
    ZIP/USA dropped, directionals and state names folded). ``canonical_suffix``
    is the street-type family ("ave", "st", …) or "" when the address has no
    suffix token. Returns ``("", "")`` when there's no leading street number —
    that key isn't safe and callers fall back to :func:`normalize_place` or the
    soft path in :func:`addresses_fuzzy_match`.
    """
    number, dirs, place, suffix = _address_parse(value)
    if number is None:
        return "", ""
    core = " ".join([number, *dirs, *place]).strip()
    return core, suffix


def address_core_key(value: str) -> str:
    """A looser "same store?" key than :func:`normalize_place`: on top of the
    case/punctuation/space flattening it drops street-type suffix words
    (ave/avenue/blvd/…), country tokens (usa) and any trailing 5-digit ZIP, and
    folds directionals (north→n) and single-token state names (kentucky→ky).

    Only trusted when the address begins with a STREET NUMBER. The stripped
    key alone is not enough to decide "same place" — Oak St and Oak Ave share
    a core key. Callers must use :func:`addresses_fuzzy_match`, which also
    compares suffix families. Returns "" when there's no leading number.
    """
    return address_core_parts(value)[0]


def _suffixes_compatible(suffix_a: str, suffix_b: str) -> bool:
    if not suffix_a or not suffix_b:
        return True
    return suffix_a == suffix_b


def _soft_place_key(dirs: list[str], place: list[str]) -> str:
    return " ".join([*dirs, *place]).strip()


def _addresses_soft_match(a: str, b: str) -> bool:
    """Match when one side lacks a street number but names the same street.

    BA GPS sometimes reverse-geocodes "Tamarack Road, Owensboro, Kentucky"
    while the Tracker row has "1035 Tamarack Rd, Owensboro, KY". Require a
    street-type suffix on the unnumbered side, a substantial street token, and
    exact equality of (dirs + place) after folds — city-only strings do not
    match.
    """
    num_a, dirs_a, place_a, suf_a = _address_parse(a)
    num_b, dirs_b, place_b, suf_b = _address_parse(b)
    if (num_a is None) == (num_b is None):
        return False
    if not _suffixes_compatible(suf_a, suf_b):
        return False
    if num_a is None:
        un_dirs, un_place, un_suf = dirs_a, place_a, suf_a
        num_dirs, num_place = dirs_b, place_b
    else:
        un_dirs, un_place, un_suf = dirs_b, place_b, suf_b
        num_dirs, num_place = dirs_a, place_a
    if not un_suf:
        return False
    if not any(len(t) >= 4 for t in un_place):
        return False
    return _soft_place_key(un_dirs, un_place) == _soft_place_key(
        num_dirs, num_place
    )


def addresses_fuzzy_match(a: str, b: str) -> bool:
    """True when two addresses name the same place under geocoder noise.

    Requires the same number + street name + city/state (ZIP/USA ignored,
    directionals and state names folded, dirs re-homed after the number).
    Street-type suffixes must be in the same family (Ave↔Boulevard↔Highway)
    or missing on one side. Different families — Oak St vs Oak Ave — do not
    match, even in the same city. When exactly one side lacks a street number,
    falls back to a tight soft street-name match.
    """
    key_a, suffix_a = address_core_parts(a)
    key_b, suffix_b = address_core_parts(b)
    if key_a and key_b:
        if key_a != key_b:
            return False
        return _suffixes_compatible(suffix_a, suffix_b)
    return _addresses_soft_match(a, b)


def _prefer_roster_name(current: str, roster_name: str) -> str:
    """Show the roster trading name when a walk-in title is all we have.

    Events are stored first, so a later Retailer at the same address used to
    be dropped. The picker then only knew "8/2/2026 - 7117 Vine St" and a
    search for "Valley Beer Drive In" missed the account.
    """
    roster = (roster_name or "").strip()
    cur = (current or "").strip()
    if not roster:
        return cur
    if roster.lower() in cur.lower():
        return cur
    return roster


def _street_number(address: str | None) -> str:
    """Leading house number for an address, including numbered streets like
    ``13802 N. 40th Street`` where the street name begins with a digit."""
    hit = _house_number(address)
    if hit:
        return hit
    num, _dirs, place, _suf = _address_parse(address or "")
    return num if (num and place) else ""


def _format_account_list_address(row: dict) -> str:
    """Format an AccountListEntry row into a single-line address without duplicating
    city/state/zip when ``address`` already carries them."""
    street = (row.get("address") or "").strip()
    if not street:
        return ""
    city = (row.get("city") or "").strip()
    state = (row.get("state") or "").strip()
    zip_code = (row.get("zip") or "").strip()
    if zip_code and zip_code in street:
        return street
    lower = street.lower()
    parts = [street]
    if city and city.lower() not in lower:
        parts.append(city)
    tail_parts = []
    if state and not re.search(rf"\b{re.escape(state.lower())}\b", lower):
        tail_parts.append(state)
    if zip_code and zip_code not in street:
        tail_parts.append(zip_code)
    if tail_parts:
        parts.append(" ".join(tail_parts))
    return ", ".join(parts)


def recent_checkin_locations(tenant, limit: int = 250, account_limit: int = 500) -> list:
    """Distinct recent store names + addresses for this tenant, newest first,
    then the brand's Retailer accounts (preloaded store rosters) by name,
    followed by additional AccountListEntry and Request doors not yet listed.

    Feeds the autocomplete on the store step. Its real job is data hygiene: a BA
    picking a known store re-uses its exact spelling, so the normalized key
    matches and they join the existing event instead of creating a near-dupe.
    When an event and a roster account share an address, the label becomes the
    trading name so typing that name finds the row.
    """
    from ambassadors.geofence import extract_coords
    from events.map_points import address_hash, is_lookup_worthy
    from events.models import (
        AccountListEntry,
        Event,
        EventMapPoint,
        Request,
        RequestMapPoint,
        Retailer,
    )

    if is_unbranded_photos_only_checkin(tenant):
        return []

    rows = list(
        Event.objects.filter(tenant=tenant)
        .exclude(address="")
        .order_by("-id")
        .values("id", "name", "address", "coordinates")[: limit * 4]
    )
    row_addr_by_id = {r["id"]: r.get("address") or "" for r in rows}
    # event_id -> (coords_or_none, numbered_hash_matched_resolved_addr, resolved_name)
    event_mp_by_id: dict[int, tuple[tuple[float, float] | None, str, str]] = {}
    if row_addr_by_id:
        for (
            ev_id,
            mp_lat,
            mp_lng,
            emp_hash,
            emp_resolved_addr,
            emp_resolved_name,
        ) in EventMapPoint.objects.filter(
            event_id__in=list(row_addr_by_id),
            status=EventMapPoint.STATUS_OK,
        ).values_list(
            "event_id",
            "lat",
            "lng",
            "address_hash",
            "resolved_address",
            "resolved_name",
        ):
            ev_addr = row_addr_by_id.get(ev_id, "")
            hash_ok = bool(emp_hash) and emp_hash == address_hash(ev_addr)
            if is_lookup_worthy(ev_addr) and not hash_ok:
                continue
            coords = extract_coords([mp_lat, mp_lng])
            clean_resolved = (emp_resolved_addr or "").strip()
            resolved_addr = (
                clean_resolved
                if (hash_ok and clean_resolved and _street_number(clean_resolved))
                else ""
            )
            resolved_name = (emp_resolved_name or "").strip() if hash_ok else ""
            if coords is not None or resolved_addr:
                event_mp_by_id[ev_id] = (coords, resolved_addr, resolved_name)

    coords_by_key: dict[str, tuple[float, float]] = {}
    req_rows = list(
        Request.objects.filter(tenant=tenant, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values("id", "name", "retailer_name", "retailer__name", "address", "coordinates")[
            : account_limit * 2
        ]
    )
    req_addr_by_id: dict[int, str] = {}
    for req_row in req_rows:
        r_addr = req_row.get("address") or ""
        req_addr_by_id[req_row["id"]] = r_addr
        rkey = normalize_place(r_addr)
        if not rkey or rkey in coords_by_key:
            continue
        coords = extract_coords(req_row.get("coordinates"))
        if coords is not None:
            coords_by_key[rkey] = coords
    if req_addr_by_id:
        for req_id, mp_lat, mp_lng, rmp_hash in RequestMapPoint.objects.filter(
            request_id__in=list(req_addr_by_id),
            status=RequestMapPoint.STATUS_OK,
        ).values_list("request_id", "lat", "lng", "address_hash"):
            r_addr = req_addr_by_id.get(req_id, "")
            if is_lookup_worthy(r_addr) and rmp_hash != address_hash(r_addr):
                continue
            rkey = normalize_place(r_addr)
            if not rkey or rkey in coords_by_key:
                continue
            coords = extract_coords([mp_lat, mp_lng])
            if coords is not None:
                coords_by_key[rkey] = coords

    ale_rows = list(
        AccountListEntry.objects.filter(tenant=tenant)
        .exclude(address="")
        .order_by("name", "id")
        .values(
            "name",
            "address",
            "city",
            "state",
            "zip",
            "lat",
            "lng",
            "position_status",
        )[:1000]
    )
    ale_doors: list[tuple[str, str, tuple[float, float] | None]] = []
    valid_ale_statuses = (
        AccountListEntry.POSITION_OK,
        AccountListEntry.POSITION_PROVIDED,
    )
    for ale_row in ale_rows:
        raw_ale_addr = (ale_row.get("address") or "").strip()
        ale_addr = _format_account_list_address(ale_row)
        if not ale_addr:
            continue
        ale_coords = (
            extract_coords([ale_row.get("lat"), ale_row.get("lng")])
            if ale_row.get("position_status") in valid_ale_statuses
            else None
        )
        if ale_coords is not None:
            akey = normalize_place(ale_addr)
            if akey and akey not in coords_by_key:
                coords_by_key[akey] = ale_coords
            raw_akey = normalize_place(raw_ale_addr)
            if raw_akey and raw_akey not in coords_by_key:
                coords_by_key[raw_akey] = ale_coords
        ale_doors.append(((ale_row.get("name") or "").strip(), ale_addr, ale_coords))

    retailer_rows = list(
        Retailer.objects.filter(tenant=tenant)
        .exclude(address__isnull=True)
        .exclude(address="")
        .order_by("name", "id")
        .values("name", "address")[: account_limit * 2]
    )

    # Secondary soft-key lookup from numbered Request, AccountListEntry, and
    # Retailer doors so unnumbered street-only walk-in Event rows upgrade to
    # the matching numbered door's address + coordinates.
    soft_doors: dict[str, list[tuple[str, str, tuple[float, float] | None, str]]] = {}

    def _register_soft_door(
        addr: str, name: str, coords: tuple[float, float] | None
    ) -> None:
        addr = (addr or "").strip()
        if not addr or not _street_number(addr):
            return
        _num, dirs, place, suffix = _address_parse(addr)
        if not any(len(t) >= 4 for t in place):
            return
        soft = _soft_place_key(dirs, place)
        if not soft:
            return
        bucket = soft_doors.setdefault(soft, [])
        for idx, (d_addr, d_name, d_coords, d_suf) in enumerate(bucket):
            if d_suf == suffix:
                if d_coords is None and coords is not None:
                    bucket[idx] = (d_addr, d_name, coords, d_suf)
                return
        bucket.append((addr, (name or "").strip(), coords, suffix))

    for req_row in req_rows:
        r_addr = (req_row.get("address") or "").strip()
        r_name = (
            req_row.get("retailer_name")
            or req_row.get("retailer__name")
            or req_row.get("name")
            or ""
        ).strip()
        r_coords = extract_coords(req_row.get("coordinates")) or coords_by_key.get(
            normalize_place(r_addr)
        )
        _register_soft_door(r_addr, r_name, r_coords)
    for ale_name, ale_addr, ale_coords in ale_doors:
        _register_soft_door(
            ale_addr,
            ale_name,
            ale_coords or coords_by_key.get(normalize_place(ale_addr)),
        )
    for ret_row in retailer_rows:
        ret_addr = (ret_row.get("address") or "").strip()
        _register_soft_door(
            ret_addr,
            ret_row.get("name") or "",
            coords_by_key.get(normalize_place(ret_addr)),
        )

    def _lookup_soft_door(
        addr: str,
    ) -> tuple[str, str, tuple[float, float] | None] | None:
        _num, dirs, place, suffix = _address_parse(addr)
        if not suffix or not any(len(t) >= 4 for t in place):
            return None
        soft = _soft_place_key(dirs, place)
        if not soft:
            return None
        for d_addr, d_name, d_coords, d_suf in soft_doors.get(soft) or ():
            if _suffixes_compatible(suffix, d_suf):
                return d_addr, d_name, d_coords
        return None

    seen: set = set()
    out: list = []
    # (a) Recent Events newest-first
    for row in rows:
        raw_addr = (row.get("address") or "").strip()
        if not raw_addr or raw_addr.startswith("Product Seeding · BA "):
            continue
        ev_addr = raw_addr
        emp_info = event_mp_by_id.get(row["id"])
        ev_coords = extract_coords(row.get("coordinates")) or (
            emp_info[0] if emp_info else None
        )
        if not _street_number(ev_addr):
            soft_hit = _lookup_soft_door(ev_addr)
            if soft_hit is not None:
                ev_addr = soft_hit[0]
                if ev_coords is None and soft_hit[2] is not None:
                    ev_coords = soft_hit[2]
            elif emp_info and emp_info[1]:
                ev_addr = emp_info[1]

        key = normalize_place(ev_addr)
        if not key or key in seen:
            continue
        seen.add(key)
        item: dict = {"name": row.get("name") or "", "address": ev_addr}
        coords = (
            ev_coords
            or coords_by_key.get(key)
            or coords_by_key.get(normalize_place(raw_addr))
        )
        if coords is not None:
            item["lat"] = coords[0]
            item["lng"] = coords[1]
            coords_by_key.setdefault(key, coords)
        out.append(item)
        if len(out) >= limit:
            break

    # (b) Retailer accounts ordered by ("name", "id")
    added = 0
    for row in retailer_rows:
        key = normalize_place(row["address"])
        if not key:
            continue
        roster_name = row["name"] or ""
        if key in seen:
            for item in out:
                if normalize_place(item["address"]) == key:
                    item["name"] = _prefer_roster_name(item["name"], roster_name)
                    if "lat" not in item:
                        coords = coords_by_key.get(key)
                        if coords is not None:
                            item["lat"] = coords[0]
                            item["lng"] = coords[1]
                    break
            continue
        if added >= account_limit:
            continue
        seen.add(key)
        item = {"name": roster_name, "address": row["address"]}
        coords = coords_by_key.get(key)
        if coords is not None:
            item["lat"] = coords[0]
            item["lng"] = coords[1]
        out.append(item)
        added += 1

    # (c) Additional AccountListEntry doors (ordered by name, id) and Request
    # doors (newest-first) not yet in seen, up to account_limit.
    if added < account_limit:
        for ale_name, ale_addr, ale_coords in ale_doors:
            key = normalize_place(ale_addr)
            if not key or key in seen:
                continue
            seen.add(key)
            item = {"name": ale_name, "address": ale_addr}
            coords = ale_coords or coords_by_key.get(key)
            if coords is not None:
                item["lat"] = coords[0]
                item["lng"] = coords[1]
            out.append(item)
            added += 1
            if added >= account_limit:
                break

    if added < account_limit:
        for req_row in req_rows:
            r_addr = (req_row.get("address") or "").strip()
            if not r_addr or r_addr.startswith("Product Seeding · BA "):
                continue
            key = normalize_place(r_addr)
            if not key or key in seen:
                continue
            seen.add(key)
            r_name = (
                req_row.get("retailer_name")
                or req_row.get("retailer__name")
                or req_row.get("name")
                or ""
            ).strip()
            item = {"name": r_name, "address": r_addr}
            coords = extract_coords(req_row.get("coordinates")) or coords_by_key.get(key)
            if coords is not None:
                item["lat"] = coords[0]
                item["lng"] = coords[1]
            out.append(item)
            added += 1
            if added >= account_limit:
                break

    return out


def _trailing_parenthetical(text: str) -> str:
    """Inner text of the balanced "(...)" that ends ``text``, else "".

    Store names nest: "… (Total Wine & More (Sarasota))" must yield
    "Total Wine & More (Sarasota)", not "Sarasota)".
    """
    if not text.endswith(")"):
        return ""
    depth = 0
    for i in range(len(text) - 1, -1, -1):
        if text[i] == ")":
            depth += 1
        elif text[i] == "(":
            depth -= 1
            if depth == 0:
                return text[i + 1 : -1].strip()
    return ""


_STREET_WORD = re.compile(
    r"\b(road|rd|street|st|avenue|ave|boulevard|blvd|drive|dr|lane|ln|way|highway|hwy|"
    r"parkway|pkwy|court|ct|trail|pike|plaza|suite|fm|route)\b",
    re.I,
)


def _looks_like_address(text: str) -> bool:
    return bool(
        re.search(r"\b\d{5}\b", text) or re.match(r"^\d", text) or _STREET_WORD.search(text)
    )


def _store_display_name(name: str, address: str) -> str:
    """A picker label that names the STORE, not the walk-in event title.

    Walk-in events are titled "8/17/2026 - 1648 NW Chipman Road… (Torch
    Sampling - Total Wine & More (Lee's Summit))" — dumping that into a
    <select> is unreadable. Prefer a parenthetical store, then strip a
    "Torch Sampling - " prefix, then the address itself.
    """
    n = (name or "").strip()
    a = (address or "").strip()
    if not n:
        return a
    addr_key = normalize_place(a)[:24] if a else ""
    if (addr_key and addr_key in normalize_place(n)) or re.match(
        r"^\d{1,2}/\d{1,2}/\d{4}", n
    ):
        inner = _trailing_parenthetical(n)
        if not inner:
            rest = re.sub(r"^\d{1,2}/\d{1,2}/\d{4}\s*-\s*", "", n).strip()
            if (
                not rest
                or rest == n
                or (addr_key and addr_key in normalize_place(rest))
                or _looks_like_address(rest)
            ):
                return a
            inner = rest
        n = inner
    stripped = re.sub(r"^(torch sampling\s*-\s*)", "", n, flags=re.I).strip()
    return stripped or n


def checkin_store_options(tenant, limit: int = 200) -> list:
    """Unique store name + address for the recap-only picker.

    Account Map / Master Tracker venues (Request rows) first, then Retailer
    rows, then recent events. Deduped by normalize_place(address) so 202
    Total Wine tracker rows collapse to the ~32 unique stores. Sorted by
    name so a 3rd-party filer can find a location instead of free-typing.
    """
    from events.models import Event, Request, Retailer

    seen: set = set()
    out: list = []

    def _add(name: str, address: str) -> None:
        addr = (address or "").strip()
        key = normalize_place(addr)
        if not key or key in seen:
            return
        if len(out) >= limit:
            return
        seen.add(key)
        label = _store_display_name(name, addr)
        out.append({"name": label, "address": addr})

    scan_limit = max(1, min(int(limit or 200), 200))

    req_rows = (
        Request.objects.filter(tenant=tenant, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values("address", "retailer_address", "retailer_name", "retailer__name", "name")
        [:scan_limit]
    )
    for row in req_rows:
        addr = (row.get("address") or row.get("retailer_address") or "").strip()
        name = (
            (row.get("retailer_name") or "").strip()
            or (row.get("retailer__name") or "").strip()
            or (row.get("name") or "").strip()
        )
        _add(name, addr)

    if len(out) < limit:
        for row in (
            Retailer.objects.filter(tenant=tenant)
            .exclude(address__isnull=True)
            .exclude(address="")
            .order_by("-id")
            .values("name", "address")[:scan_limit]
        ):
            _add(row.get("name") or "", row.get("address") or "")

    if len(out) < limit:
        for row in (
            Event.objects.filter(tenant=tenant)
            .exclude(address="")
            .order_by("-id")
            .values("name", "address")[:scan_limit]
        ):
            _add(row.get("name") or "", row.get("address") or "")

    out.sort(key=lambda x: ((x.get("name") or x.get("address") or "").lower()))
    return out


def suggest_store_matches(tenant, name: str, address: str, limit: int = 8) -> list:
    """Maybe-matches for a typed 3rd-party store (never auto-applied).

    Scores tenant Retailer rows (national chain vs regional store) and
    Account Map / Master Tracker Request venues. Admin confirms one.
    """
    from django.db.models import Q
    from events.models import Request, Retailer

    if tenant is None:
        return []

    name_n = normalize_place(name)
    addr_n = normalize_place(address)
    addr_core = address_core_key(address)
    name_tokens = set(name_n.split()) if name_n else set()
    if not name_n and not addr_n:
        return []

    # Push search filtering into SQL and bound both scans to <=200 lightweight
    # `.values(...)` dicts instead of hydrating all-time ORM rows into Python.
    name_search_tokens = [
        t for t in sorted(name_tokens, key=len, reverse=True) if len(t) >= 2
    ][:6] or sorted(name_tokens)[:4]
    addr_search_tokens: list[str] = []
    if addr_core:
        core_parts = addr_core.split()
        if core_parts:
            addr_search_tokens.append(core_parts[0])
        alpha_core = [p for p in core_parts[1:] if len(p) >= 3 and not p.isdigit()]
        if alpha_core:
            addr_search_tokens.append(max(alpha_core, key=len))
    for tok in sorted(set(addr_n.split()), key=len, reverse=True):
        if len(tok) >= 3 and tok not in addr_search_tokens:
            addr_search_tokens.append(tok)
        if len(addr_search_tokens) >= 4:
            break

    scored: dict = {}

    def _add(
        retailer_uuid,
        retailer_name: str,
        retailer_address: str,
        is_national: bool,
        score: int,
        reason: str,
        kind: str,
    ) -> None:
        if retailer_uuid is None or score < 35:
            return
        key = str(retailer_uuid)
        prev = scored.get(key)
        if prev and prev["score"] >= score:
            return
        scored[key] = {
            "uuid": key,
            "name": retailer_name or "",
            "address": retailer_address or "",
            "kind": kind,
            "isNational": bool(is_national),
            "score": int(score),
            "reason": reason,
        }

    retailer_q = Q()
    for tok in name_search_tokens:
        retailer_q |= Q(name__icontains=tok)
    for tok in addr_search_tokens:
        retailer_q |= Q(address__icontains=tok)

    if retailer_q:
        retailer_rows = (
            Retailer.objects.filter(tenant=tenant)
            .filter(retailer_q)
            .order_by("-is_national", "-id")
            .values("uuid", "name", "address", "is_national")[:200]
        )
        for row in retailer_rows:
            r_uuid = row.get("uuid")
            r_name_raw = row.get("name") or ""
            r_addr_raw = row.get("address") or ""
            r_is_national = bool(row.get("is_national"))
            rname = normalize_place(r_name_raw)
            raddr = normalize_place(r_addr_raw)
            if addr_n and raddr and addr_n == raddr:
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    95,
                    "Maybe this store — same address",
                    "store",
                )
                continue
            if addr_core and addresses_fuzzy_match(address, r_addr_raw):
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    82,
                    "Maybe this store — same street",
                    "store",
                )
            overlap = name_tokens & set(rname.split()) if rname else set()
            if len(overlap) >= 2:
                score = 50 + 10 * min(len(overlap), 4)
                if r_is_national:
                    _add(
                        r_uuid,
                        r_name_raw,
                        r_addr_raw,
                        r_is_national,
                        min(score, 70),
                        "Maybe the national account",
                        "chain",
                    )
                elif addr_n and raddr and (set(addr_n.split()) & set(raddr.split())):
                    _add(
                        r_uuid,
                        r_name_raw,
                        r_addr_raw,
                        r_is_national,
                        min(score + 15, 88),
                        "Maybe this regional store",
                        "store",
                    )
                else:
                    _add(
                        r_uuid,
                        r_name_raw,
                        r_addr_raw,
                        r_is_national,
                        min(score, 65),
                        "Maybe this regional chain",
                        "chain",
                    )
            elif overlap and r_is_national:
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    48,
                    "Maybe the national account",
                    "chain",
                )

    req_q = Q()
    for tok in addr_search_tokens:
        req_q |= Q(address__icontains=tok) | Q(retailer_address__icontains=tok)
    for tok in name_search_tokens:
        req_q |= Q(retailer_name__icontains=tok) | Q(retailer__name__icontains=tok)

    if req_q:
        req_rows = (
            Request.objects.filter(
                tenant=tenant, deleted_at__isnull=True, retailer_id__isnull=False
            )
            .filter(req_q)
            .order_by("-id")
            .values(
                "address",
                "retailer_address",
                "retailer_name",
                "retailer__uuid",
                "retailer__name",
                "retailer__address",
                "retailer__is_national",
            )[:200]
        )
        for row in req_rows:
            r_uuid = row.get("retailer__uuid")
            if r_uuid is None:
                continue
            r_name_raw = row.get("retailer__name") or ""
            r_addr_raw = row.get("retailer__address") or ""
            r_is_national = bool(row.get("retailer__is_national"))
            req_addr = row.get("address") or row.get("retailer_address") or ""
            req_name = row.get("retailer_name") or r_name_raw
            if addr_n and normalize_place(req_addr) == addr_n:
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    92,
                    "On the Account Map at this address",
                    "store",
                )
            elif addr_core and addresses_fuzzy_match(address, req_addr):
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    80,
                    "On the Account Map — same street",
                    "store",
                )
            elif (
                name_tokens
                and len(name_tokens & set(normalize_place(req_name).split())) >= 2
            ):
                _add(
                    r_uuid,
                    r_name_raw,
                    r_addr_raw,
                    r_is_national,
                    60,
                    "On the Account Map / Master Tracker",
                    "store",
                )

    return sorted(scored.values(), key=lambda x: -x["score"])[:limit]


def _event_date_utc(on_date):
    """A calendar date stored as NOON UTC.

    Midnight would be the obvious choice and is wrong here: read back in any US
    zone (UTC-4 … UTC-10) midnight UTC lands on the PREVIOUS evening, so the
    event would report a day early everywhere the work actually happened. Noon
    UTC reads as 2am–8am on the intended date across every US zone.
    """
    from datetime import time

    return datetime.combine(on_date, time(12, 0), tzinfo=dt_timezone.utc)


def event_calendar_date(event) -> date_cls | None:
    """The civil date ``Event.date`` was stored to represent.

    Walk-in events are stamped noon UTC, so the UTC date *is* the intended
    calendar day in every US zone. Do not convert the instant into a US
    timezone first — midnight UTC would then read as the previous evening.
    """
    day = getattr(event, "date", None)
    if day is None:
        return None
    if isinstance(day, datetime):
        if day.tzinfo is not None:
            return day.astimezone(dt_timezone.utc).date()
        return day.date()
    if isinstance(day, date_cls):
        return day
    raw = str(day)
    try:
        return date_cls.fromisoformat(raw[:10])
    except ValueError:
        return None


def selectable_event_types(tenant) -> list:
    """The programs this brand's standing link offers, in id order.

    See ``Tenant.checkin_event_types``. Empty or single-entry means there is
    nothing to choose, so the page asks nothing — the caller is expected to
    hide the selector rather than render a one-option dropdown.
    """
    if tenant is None:
        return []
    try:
        return list(
            tenant.checkin_event_types.filter(tenant_id=tenant.id).order_by("id")
        )
    except Exception:  # noqa: BLE001 — a broken config must never close the link
        logger.exception(
            "selectable event types failed tenant=%s", getattr(tenant, "id", None)
        )
        return []


def _program_key(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def checkin_program_picker(tenant) -> tuple[list[dict], str]:
    """``(options, title)`` for the walk-up program picker.

    Each option keeps the real event type ``name`` (the page keys location
    and venue copy off it) plus the BA-facing ``label`` / ``description``
    from ``Tenant.checkin_program_picker``. Configured programs come first in
    config order; the rest follow in id order. A malformed config falls back
    to plain names so the link never closes over copy.
    """
    offered = selectable_event_types(tenant)
    cfg = getattr(tenant, "checkin_program_picker", None)
    cfg = cfg if isinstance(cfg, dict) else {}
    rows = cfg.get("options") if isinstance(cfg.get("options"), list) else []
    by_key: dict[str, tuple[int, dict]] = {}
    for idx, row in enumerate(rows):
        if isinstance(row, dict) and row.get("eventType"):
            by_key.setdefault(_program_key(str(row["eventType"])), (idx, row))

    ranked = []
    for pos, et in enumerate(offered):
        idx, row = by_key.get(_program_key(et.name), (len(rows) + pos, {}))
        ranked.append(
            (
                idx,
                {
                    "id": str(et.id),
                    "name": et.name or "",
                    "label": str(row.get("label") or "").strip(),
                    "description": str(row.get("description") or "").strip(),
                    "storeNameRequired": (
                        is_retail_sampling_type(et) and not is_timesheet_only(tenant)
                    ),
                },
            )
        )
    ranked.sort(key=lambda pair: pair[0])
    title = str(cfg.get("title") or "").strip()
    return [opt for _, opt in ranked], title


def resolve_checkin_event_type(tenant, raw_id):
    """The EventType a BA picked, or ``None``.

    Tenant-scoped on purpose: this arrives from a PUBLIC endpoint, and an
    unscoped lookup would let anyone stamp another brand's event type onto this
    brand's event — which is also how they'd pull another brand's recap
    template through ``resolve_template_for_event``. Anything we can't match
    inside the tenant is treated as "not answered" and falls back to
    ``_default_event_type``, so a forged or stale id can never block a
    check-in.
    """
    if tenant is None or raw_id in (None, ""):
        return None
    from events.models import EventType

    try:
        wanted = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return None
    return EventType.objects.filter(tenant_id=tenant.id, id=wanted).first()


def is_product_seeding_event_type(event_type) -> bool:
    """True when the BA picked Product Seeding (location lives on the recap)."""
    name = (getattr(event_type, "name", None) or "").strip()
    return bool(re.search(r"product\s*seeding", name, re.I))


def deferred_product_seeding_address(*, ambassador_id, on_date) -> str:
    """Stable walk-in key when identify skips the store-address step.

    Product Seeding asks for drop-off location (and mileage) on the recap
    form, not on identify. Find-or-create still needs a non-empty address, so
    mint one per BA + calendar day — unique across crew, stable across
    lost-session resume for the same shift.
    """
    day = on_date.isoformat() if hasattr(on_date, "isoformat") else str(on_date)
    return f"Product Seeding · BA {ambassador_id} · {day}"


def _default_event_type(tenant):
    """The event type the standing link stamps when the BA didn't choose one.

    This decides WHICH RECAP FORM the BA gets: `resolve_template_for_event`
    matches the tenant's templates on `event_type_id` before anything else.
    Prefer the tenant's explicit `checkin_event_type`, then the first of its
    selectable programs; the lowest-id fallback at the end is arbitrary and
    actively wrong for a brand running more than one program. Liquid Death has
    both an "Event Activation" and a "Retail Sampling" template — picking by id
    would hand a retail BA the activation form, and the resulting recap
    wouldn't look broken enough to notice.
    """
    from events.models import EventType

    try:
        pinned = getattr(tenant, "checkin_event_type", None)
        if pinned is not None:
            return pinned
        offered = selectable_event_types(tenant)
        if offered:
            return offered[0]
        return (
            EventType.objects.filter(tenant=tenant)
            .order_by("id")
            .first()
        )
    except Exception:  # noqa: BLE001 — event type is optional on Event
        return None


def _house_number(address: str | None) -> str:
    match = re.search(r"(?<![\w#])(\d{1,6})\s+(?:[NSEW]\.?\s+)?[A-Za-z]{2,}", address or "")
    return match.group(1) if match else ""


def store_name_match_allowed(typed_address: str | None, event_address: str | None) -> bool:
    """May a check-in join a scheduled event on the store's NAME alone?

    The name-only tier exists for a schedule row that carries just a venue
    ("Kroger") or a slightly different street. It must not override an
    address that plainly says somewhere else: a person standing at 9703
    Barker Cypress Rd who also types "Kroger" is not at the Kroger at 1440
    Studemont St. When both addresses have a house number and the numbers
    differ, the name is not enough.
    """
    typed, scheduled = _house_number(typed_address), _house_number(event_address)
    return not (typed and scheduled and typed != scheduled)


def find_or_create_walkin_event(
    *, tenant, store_name: str, address: str, on_date, actor, event_type=None,
    require_store: bool = False, require_shift_today: bool = False,
    gps_coords: tuple[float, float] | None = None, gps_trusted: bool = False,
):
    """The event for (tenant, address, date, event type) — found, else created.

    Returns ``(event, created)``. Wrapped in a transaction with a re-check so two
    BAs tapping "start" at the same second still land on one event.

    THE EVENT TYPE IS PART OF THE KEY. It didn't used to be, because a brand's
    standing link ran one program and every walk-in event it opened carried the
    same type. Now that the BA picks their program, "same place, same day" is no
    longer the same activation: a retail demo and an event activation at one
    address on one date are two different jobs with two different recap forms.
    Keying only on (tenant, address, date) would collapse them into a single
    event carrying a single type, and the second BA would silently be handed the
    first BA's form — a recap that submits cleanly against the wrong template,
    which is the failure mode nobody notices.

    Several BAs working the SAME program at the same place on the same day still
    share one event, which is the behaviour this key exists to protect.

    ``actor`` is REQUIRED and must be a real user: ``Event.created_by`` is NOT
    NULL, and there is no system-user fallback in app code, so a default of
    ``None`` here would raise IntegrityError on the very first check-in. The
    caller identifies the BA first and passes their user, which also gives the
    Walk-ups queue honest attribution for who opened the event.

    ``require_shift_today``: refuse to CREATE (joining is always fine) with
    ``ShiftDayNotConfirmed`` — the caller asks the BA "Is your shift today?"
    and comes back with the answer.
    """
    if actor is None:
        raise ValueError("find_or_create_walkin_event requires an actor.")
    from django.db import transaction

    from events.models import Event

    key = normalize_place(address)
    if not key:
        raise ValueError("A store address is required to start a check-in.")

    day_start = _event_date_utc(on_date)
    lo = day_start.replace(hour=0, minute=0)
    hi = day_start.replace(hour=23, minute=59)

    timesheet = is_timesheet_only(tenant)
    if timesheet:
        # A time clock records an event LOCATION, never a store: no store
        # name in the title, no retailer matching, and the event runs an
        # event-type program so nothing reads it as retail.
        store_name = ""
        require_store = False
    chosen_type = event_type or _default_event_type(tenant)
    if timesheet:
        chosen_type = timesheet_event_type(tenant, chosen_type)
    type_id = getattr(chosen_type, "id", None)
    # Only NAME the program when the brand actually runs more than one. A
    # single-program brand's event titles stay exactly as they read today.
    offered = selectable_event_types(tenant)
    program = (
        (getattr(chosen_type, "name", "") or "").strip()
        if chosen_type is not None and len(offered) > 1
        else ""
    )
    if timesheet:
        program = ""  # time sheet titles are date + address, nothing else

    core_key = address_core_key(address)

    def _match():
        # Small set (one tenant, one day), so normalize in Python rather than
        # trying to express the same collapsing in SQL. Two tiers:
        #   1. EXACT  — normalize_place equality (the original behaviour).
        #   2. FUZZY  — addresses_fuzzy_match (ZIP/USA-insensitive, suffix
        #              families like Ave↔Blvd), so a reverse-geocoded walk-in
        #              connects to the scheduled event instead of forking a
        #              duplicate. Different street types (St vs Ave) do not
        #              match even when the stripped core key is identical.
        # Within each tier prefer a SCHEDULED event (one born from a request) so
        # its "DUE" clears rather than the walk-in landing on a sibling event.
        exact: list = []
        fuzzy: list = []
        for ev in Event.objects.filter(
            tenant=tenant,
            date__gte=lo,
            date__lte=hi,
            co_activation_host__isnull=True,
        ):
            # An untyped check-in (brand has no event types at all) keeps the
            # old address+date behaviour and joins whatever is there.
            if type_id is not None and getattr(ev, "event_type_id", None) != type_id:
                continue
            ev_addr = getattr(ev, "address", "")
            if normalize_place(ev_addr) == key:
                exact.append(ev)
            elif core_key and addresses_fuzzy_match(address, ev_addr):
                fuzzy.append(ev)
        for bucket in (exact, fuzzy):
            if not bucket:
                continue
            scheduled = [e for e in bucket if getattr(e, "request_id", None)]
            return (scheduled or bucket)[0]

        # Tier 3 — unique scheduled store-name match. Address fuzzy fails when
        # the BA types/GPS a different street than the Tracker row (or the
        # schedule only carried a venue name). Require exactly one scheduled
        # Event that day whose name/retailer normalizes to the typed store
        # name (≥4 chars) so chains like "Shell" on a multi-stop day stay
        # ambiguous and fork a walk-in instead of attaching to the wrong row.
        name_key = normalize_place(store_name or "")
        name_key = re.sub(r"[•·].*$", "", name_key).strip()
        name_key = re.sub(r"\d{4}-\d{2}-\d{2}", "", name_key).strip()
        name_key = re.sub(r"\s+", " ", name_key).strip()
        if name_key and len(name_key) >= 4:
            name_hits: list = []
            for ev in Event.objects.filter(
                tenant=tenant,
                date__gte=lo,
                date__lte=hi,
                request__isnull=False,
                co_activation_host__isnull=True,
            ).select_related("retailer"):
                if type_id is not None and getattr(ev, "event_type_id", None) != type_id:
                    continue
                if not store_name_match_allowed(address, getattr(ev, "address", "")):
                    continue
                labels = [
                    getattr(ev, "name", "") or "",
                    getattr(getattr(ev, "retailer", None), "name", "") or "",
                ]
                for label in labels:
                    lk = normalize_place(label)
                    lk = re.sub(r"[•·].*$", "", lk).strip()
                    lk = re.sub(r"\d{4}-\d{2}-\d{2}", "", lk).strip()
                    lk = re.sub(r"\s+", " ", lk).strip()
                    if lk == name_key or (name_key in lk and len(name_key) >= 6):
                        name_hits.append(ev)
                        break
            # Deduplicate while preserving order.
            seen: set[int] = set()
            unique = []
            for ev in name_hits:
                if ev.id in seen:
                    continue
                seen.add(ev.id)
                unique.append(ev)
            if len(unique) == 1:
                return unique[0]
        return None

    with transaction.atomic():
        existing = _match()
        if existing is not None:
            if getattr(existing, "request_id", None) is None:
                # A walk-in event opened earlier without a store (or state):
                # this BA's store name can fill the blank. Never overwrites.
                try:
                    stamp_walkin_location(existing, store_name=store_name, actor=actor)
                except Exception:  # noqa: BLE001
                    logger.warning("checkin: location stamp failed for event=%s", existing.id)
                try:
                    stamp_walkin_coordinates(
                        existing, gps_coords=gps_coords, gps_trusted=gps_trusted
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("checkin: coordinate stamp failed for event=%s", existing.id)
            return existing, False

        # Joining an existing event never asks for the store; opening a new
        # retail one does, or its recaps land under "No store recorded".
        if require_store and not _usable_store_name(store_name, address):
            raise ValueError(STORE_NAME_REQUIRED_ERROR)
        # Opening the link on the wrong day used to mint an event for today
        # and clock the BA in on it. Ask first; create nothing until they say
        # the shift is today.
        if require_shift_today:
            raise ShiftDayNotConfirmed(SHIFT_TODAY_CONFIRM_ERROR)

        name = walkin_event_name(
            store_name=store_name,
            address=address,
            on_date=on_date,
            program=program,
        )
        # Carry the brand's mileage answer onto the event as it's born — a
        # walk-in event has no admin to tick the per-gig box, so without this
        # the drive control never appears on the standing link.
        event = Event.objects.create(
            tenant=tenant,
            track_mileage=bool(getattr(tenant, "default_track_mileage", False)),
            mileage_rate=getattr(tenant, "default_mileage_rate", None),
            name=name[:255],
            address=(address or "").strip(),
            date=day_start,
            event_type=chosen_type,
            created_by=actor,
            updated_by=actor,
        )

    # Stamp the store and the state so the row shows a Market in the tracker
    # and its recaps count under a store and a state on the brand dashboards
    # (the recap copies both off the event at submit). Best-effort: a miss
    # must never block a BA from checking in.
    try:
        stamp_walkin_location(event, store_name=store_name, actor=actor)
    except Exception:  # noqa: BLE001
        logger.warning("checkin: location stamp failed for event=%s", event.id)
    try:
        stamp_walkin_coordinates(
            event, gps_coords=gps_coords, gps_trusted=gps_trusted
        )
    except Exception:  # noqa: BLE001
        logger.warning("checkin: coordinate stamp failed for event=%s", event.id)

    return event, True


def _usable_store_name(store_name: str | None, address: str | None) -> str:
    """The typed store name, or "" when it is blank or is really the address
    (or an old walk-in title) pasted into the store box."""
    store = re.sub(r"\s+", " ", store_name or "").strip()
    if not store:
        return ""
    addr = normalize_place(address or "")
    key = normalize_place(store)
    # The address (or the start of it) pasted into the store box.
    if addr and (key == addr or addr in key or (key[:1].isdigit() and key in addr)):
        return ""
    if re.match(r"^\d{1,2}/\d{1,2}/\d{4}", store):
        return ""
    return store


def resolve_walkin_location(tenant, *, store_name: str, address: str, exclude_event_id=None) -> dict:
    """Where a walk-in event is, as the brand's records already know it.

    ``retailer_id`` / ``retailer_name``: the typed store resolved to the
    tenant's own Retailer (case- and accepted-alias-insensitive), else to a
    known chain (``recaps.recap_location.CHAINS``; ``retailer_id`` None means
    the tenant has no row for it yet). With no store typed, the store another
    event of the brand names at the same street address, when exactly one
    does. ``state_code``: from the address, else from other places at the
    same address when they agree. Sources say which rule answered.
    """
    from events.market import parse_address_geo
    from events.models import Retailer
    from events.retailer_aliases import resolve_store_name
    from events.routing import extract_state_code
    from recaps.recap_location import AddressBook, ChainIndex, chain_in_text, street_key

    out = {
        "retailer_id": None, "retailer_name": "", "retailer_source": "",
        "state_code": "", "state_source": "",
    }
    retailers = list(
        Retailer.objects.filter(tenant_id=tenant.id).exclude(name="").order_by("id").values_list("id", "name")
    )
    index = ChainIndex.for_tenant(tenant.id, retailers)
    typed = _usable_store_name(store_name, address)
    if typed:
        resolved = re.sub(r"\s+", " ", resolve_store_name(typed, index.aliases)).strip()
        exact = next((rid for rid, name in retailers if name.strip().casefold() == resolved.casefold()), None)
        if exact is not None:
            out.update(retailer_id=exact, retailer_name=dict(retailers)[exact], retailer_source="tenant_retailer")
        else:
            chain = index.canonical(typed)
            number = ""
            if not chain:
                chain, number = chain_in_text(resolved, index)
            if chain:
                rid, name = index.target(chain, number)
                out.update(retailer_id=rid, retailer_name=name, retailer_source="typed_store")

    code = (parse_address_geo(address or "").state_code or extract_state_code(address or "") or "").upper()
    if code:
        out.update(state_code=code, state_source="address")

    key = street_key(address)
    if key is not None and ((not typed and not out["retailer_name"]) or not code):
        book = AddressBook.for_tenant(tenant.id, index, house_number=key.number)
        exclude = (exclude_event_id,) if exclude_event_id else ()
        if not typed and not out["retailer_name"]:
            place, _stores = book.store_at([address], exclude_event_ids=exclude)
            if place is not None:
                rid, name = (
                    (place.retailer_id, place.chain) if place.retailer_id else index.target(place.chain)
                )
                out.update(retailer_id=rid, retailer_name=name, retailer_source="same_address")
        if not code:
            same, _codes, _place = book.state_at([address], exclude_event_ids=exclude)
            if same:
                out.update(state_code=same, state_source="same_address")
    return out


def stamp_walkin_location(event, *, store_name: str, actor=None) -> dict:
    """Fill a walk-in event's blank retailer and state (never overwrites).

    Returns the fields written. A chain the tenant has no Retailer row for
    yet gets one, found-or-created by name the way the request importer
    links accounts (``events.batch_requests._ensure_retailer_account``)."""
    from events.batch_requests import _ensure_retailer_account
    from events.models import Event, Retailer, State

    if event.retailer_id and event.state_id:
        return {}
    if is_timesheet_only(getattr(event, "tenant", None)):
        # Locations, not stores: never resolve or link a retailer.
        store_name = ""
    found = resolve_walkin_location(
        event.tenant, store_name=store_name, address=event.address or "", exclude_event_id=event.id
    )
    updates: dict = {}
    if is_timesheet_only(getattr(event, "tenant", None)):
        found["retailer_name"] = ""
    if not event.retailer_id and found["retailer_name"]:
        rid = found["retailer_id"]
        if rid is None and actor is not None:
            rid = _ensure_retailer_account(event.tenant_id, found["retailer_name"], None, actor)
        if rid:
            updates["retailer"] = Retailer.objects.get(pk=rid)
    if not event.state_id and found["state_code"]:
        st = State.objects.filter(code__iexact=found["state_code"]).order_by("id").first()
        if st is not None:
            updates["state"] = st
    if updates:
        # update(), not save(): the address-geo mixin would re-derive the
        # state from an address that names none and undo the fill.
        Event.objects.filter(pk=event.pk).update(**{f"{k}_id": v.pk for k, v in updates.items()})
        for k, v in updates.items():
            setattr(event, k, v)
        logger.info(
            "checkin: walk-in event=%s location %s (retailer=%s state=%s)",
            event.id, sorted(updates), found["retailer_source"], found["state_source"],
        )
    return {k: getattr(v, "name", None) or getattr(v, "code", "") for k, v in updates.items()}


def resolve_known_venue_coordinates(
    tenant, address: str, *, exclude_event_id: int | None = None
) -> list[float] | None:
    """Return ``[lat, lng]`` from a tenant Request, Event, MapPoint, or
    AccountListEntry at ``address``, else None.

    DB-only (zero external network calls) so identify and clock-in stay instant
    on 1-bar store LTE while immediately giving newly created walk-in events
    accurate venue pins for geofence verification.
    """
    from ambassadors.geofence import extract_coords
    from events.map_points import address_hash, is_lookup_worthy
    from events.models import (
        AccountListEntry,
        Event,
        EventMapPoint,
        Request,
        RequestMapPoint,
    )

    addr = (address or "").strip()
    if tenant is None or not addr or addr.startswith("Product Seeding · BA "):
        return None
    key = normalize_place(addr)
    if not key:
        return None

    req_rows = list(
        Request.objects.filter(tenant_id=tenant.id, deleted_at__isnull=True)
        .exclude(address="")
        .order_by("-id")
        .values_list("address", "retailer_address", "coordinates")[:300]
    )
    ev_qs = Event.objects.filter(tenant_id=tenant.id).exclude(address="")
    if exclude_event_id is not None:
        ev_qs = ev_qs.exclude(pk=exclude_event_id)
    ev_rows = list(ev_qs.order_by("-id").values_list("address", "coordinates")[:300])

    rmp_rows = list(
        RequestMapPoint.objects.filter(
            request__tenant_id=tenant.id,
            request__deleted_at__isnull=True,
            status=RequestMapPoint.STATUS_OK,
        )
        .order_by("-request_id")
        .values_list(
            "request__address",
            "request__retailer_address",
            "lat",
            "lng",
            "address_hash",
        )[:300]
    )
    emp_qs = EventMapPoint.objects.filter(
        event__tenant_id=tenant.id,
        status=EventMapPoint.STATUS_OK,
    )
    if exclude_event_id is not None:
        emp_qs = emp_qs.exclude(event_id=exclude_event_id)
    emp_rows = list(
        emp_qs.order_by("-event_id").values_list(
            "event__address", "lat", "lng", "address_hash"
        )[:300]
    )
    ale_rows = list(
        AccountListEntry.objects.filter(
            tenant_id=tenant.id,
            position_status__in=(
                AccountListEntry.POSITION_OK,
                AccountListEntry.POSITION_PROVIDED,
            ),
        )
        .exclude(address="")
        .order_by("-id")
        .values_list("address", "lat", "lng")[:300]
    )

    candidates: list[tuple[str, tuple[float, float]]] = []
    for r_addr, r_ret_addr, raw_coords in req_rows:
        coords = extract_coords(raw_coords)
        if coords is None:
            continue
        text = (r_addr or r_ret_addr or "").strip()
        if text:
            candidates.append((text, coords))
    for e_addr, raw_coords in ev_rows:
        coords = extract_coords(raw_coords)
        if coords is None:
            continue
        text = (e_addr or "").strip()
        if text:
            candidates.append((text, coords))
    for r_addr, r_ret_addr, mp_lat, mp_lng, r_hash in rmp_rows:
        text = (r_addr or r_ret_addr or "").strip()
        if not text:
            continue
        if is_lookup_worthy(text) and r_hash != address_hash(text):
            continue
        coords = extract_coords([mp_lat, mp_lng])
        if coords is not None:
            candidates.append((text, coords))
    for e_addr, mp_lat, mp_lng, e_hash in emp_rows:
        text = (e_addr or "").strip()
        if not text:
            continue
        if is_lookup_worthy(text) and e_hash != address_hash(text):
            continue
        coords = extract_coords([mp_lat, mp_lng])
        if coords is not None:
            candidates.append((text, coords))
    for ale_addr, ale_lat, ale_lng in ale_rows:
        text = (ale_addr or "").strip()
        if not text:
            continue
        coords = extract_coords([ale_lat, ale_lng])
        if coords is not None:
            candidates.append((text, coords))

    for other_addr, coords in candidates:
        if normalize_place(other_addr) == key:
            return [coords[0], coords[1]]
    for other_addr, coords in candidates:
        if addresses_fuzzy_match(addr, other_addr):
            return [coords[0], coords[1]]
    return None


def stamp_walkin_coordinates(
    event,
    *,
    gps_coords: tuple[float, float] | None = None,
    gps_trusted: bool = False,
) -> list[float] | None:
    """Fill a self-created walk-in event's blank ``coordinates`` without
    overwriting valid ones or touching scheduled ``Request``-backed events.

    Priority:
      1. Live GPS coordinates when the BA used "Use my current location"
         (``gps_trusted=True``), so the venue pin follows where they stood.
      2. Known tenant ``Request``/``Event``/``MapPoint`` coordinates at the
         exact or fuzzy address, so picking an existing store in another city
         triggers an immediate geofence check at clock-in instead of waiting
         for cron.
    """
    from ambassadors.geofence import extract_coords
    from events.models import Event

    if event is None:
        return None
    if getattr(event, "request_id", None) is not None:
        return None
    existing = extract_coords(getattr(event, "coordinates", None))
    if existing is not None:
        return [existing[0], existing[1]]

    chosen: list[float] | None = None
    if gps_trusted and gps_coords is not None:
        valid_gps = extract_coords(gps_coords)
        if valid_gps is not None:
            chosen = [valid_gps[0], valid_gps[1]]
    if chosen is None:
        chosen = resolve_known_venue_coordinates(
            getattr(event, "tenant", None),
            getattr(event, "address", "") or "",
            exclude_event_id=getattr(event, "id", None),
        )
    if chosen is not None and getattr(event, "pk", None):
        Event.objects.filter(pk=event.pk).update(coordinates=chosen)
        event.coordinates = chosen
    return chosen


def build_tenant_context(
    tenant, *, recap_only: bool = False, team: bool = False
) -> dict:
    """Payload for a standing tenant link before any event exists.

    ``needsEventDetails`` tells the page to ask for store + date first; the rest
    of the flow is identical to the per-event link once identify resolves one.
    ``recap_only`` is the 3rd-party twin: no clock, typed store name +
    address (admin maps maybe-matches later), same recap questions.
    ``team`` (with ``recap_only``) is the client-team link: no clock either,
    but it keeps the program picker and the BA link's full resource list.
    """
    agency = recap_only and not team
    timesheet = is_timesheet_only(tenant) and not recap_only
    stores = [] if recap_only else recent_checkin_locations(tenant)
    resources = build_checkin_resources(tenant, recap_only=agency)
    programs, program_title = ([], "") if agency else checkin_program_picker(tenant)
    payload = {
        "mode": "tenant",
        "needsEventDetails": True,
        "recapOnly": bool(recap_only),
        "brand": _brand_payload(tenant),
        "recentLocations": stores,
        # Roaming brands pick a market instead of typing a store address.
        "locationMode": tenant_location_mode(tenant),
        "markets": tenant_markets(tenant),
        # The programs on offer. Fewer than two and the page must ask nothing —
        # a one-option dropdown is a worse version of no dropdown, and brands
        # with a single program (Total Wireless, Feel Free) have to look exactly
        # as they do today. The 3rd-party agency twin stays on the tenant
        # default program (Torch TH-AGENCY = store demos only).
        "eventTypes": programs,
        "programPickerTitle": program_title,
        # The link's default program asks for the store name (retail
        # sampling). A picked program carries its own storeNameRequired.
        "storeNameRequired": (not agency) and store_name_required(tenant),
        # BA-facing resources (training deck, photo-release QR, the brand's
        # /training/<code> hub) as ordered buttons. See build_checkin_resources.
        # Agency twin drops hideOnRecapOnly rows (Torch Sampling Guide).
        "resources": resources,
        # Legacy single-URL twin — see the note in build_public_context.
        # On recap-only, point at the first remaining resource so a frontend
        # that falls back to trainingUrl does not resurrect a hidden guide.
        "trainingUrl": (
            _training_url_from_resources(resources)
            if agency
            else _public_training_url(tenant)
        ),
        "sourceLabel": (getattr(tenant, "checkin_team_label", "") or "").strip()
        if team
        else "",
        "timesheetOnly": timesheet,
        "photosOnly": is_unbranded_photos_only_checkin(tenant) and not recap_only,
    }
    if timesheet:
        strip_for_timesheet_only(payload)
    elif payload["photosOnly"]:
        strip_for_photos_only(payload)
    return payload


def checkin_recap_open_url(recap) -> str:
    """Client-host permalink for the recap-submitted ops mailer CTA.

    Walk-up filings are CustomRecap rows; the document lives at
    ``/recap/view-custom/:uuid``. Legacy Recap uses ``/recap/view/:uuid``.
    Always mint ``client.igniteproductions.co`` (never admin or spark.) so
    the click lands on that brand's recap, not a tenant-less /recaps list.
    """
    from events.event_confirmations import public_page_base
    from recaps import models as rmodels

    base = public_page_base().rstrip("/")
    uuid = getattr(recap, "uuid", None)
    if uuid:
        path = (
            f"/recap/view-custom/{uuid}"
            if isinstance(recap, rmodels.CustomRecap)
            else f"/recap/view/{uuid}"
        )
        return f"{base}{path}"
    # No permalink to mint: a bare /recaps/list would open whichever client
    # the reader last selected, so say which client's list this is.
    event = getattr(recap, "event", None)
    tenant = getattr(recap, "tenant", None) or getattr(event, "tenant", None)
    return with_tenant(f"{base}/recaps/list", tenant)


def notify_checkin_recap_submitted(recap) -> None:
    """Email the field-ops crew the moment a recap lands from the check-in link.

    Separate from the existing "ready for review" alert, which goes to
    RECAP_REVIEW_COPY_EMAILS — a different list for a different job. This one
    is scoped to the standing/web check-in flow, where nobody is watching a
    queue and the whole point is that the submission reaches a person.

    Best-effort: runs on the finalize thread and never fails the recap.
    """
    from django.conf import settings
    from django.utils.html import escape

    from events.outbound_policy import apply_outbound_policy
    from utils.mailer import Envelope, Mailer

    event = getattr(recap, "event", None)
    tenant = getattr(recap, "tenant", None) or getattr(event, "tenant", None)

    # People, by name — a recap is something a human reviews, unlike the clock
    # punches that go to the shared events@ inbox. The shared list is not
    # edited per brand; Torch recap mail drops its own skips below.
    to = [
        e.strip()
        for e in getattr(settings, "CHECKIN_RECAP_NOTIFY_EMAILS", [])
        if (e or "").strip()
    ]
    to = apply_outbound_policy(to, tenant=tenant, kind="recap")
    if not to:
        return

    brand = getattr(tenant, "name", "") or ""
    where = getattr(event, "name", "") or "an event"
    address = getattr(event, "address", "") or ""

    amb = getattr(recap, "ambassador", None)
    user = getattr(amb, "user", None) or getattr(recap, "created_by", None)
    who = ""
    if user:
        who = f"{getattr(user, 'first_name', '') or ''} {getattr(user, 'last_name', '') or ''}".strip()
    who = who or "A field rep"
    phone = getattr(amb, "phone", None) or ""

    open_url = checkin_recap_open_url(recap)
    link = (
        f"<div style='margin:16px 0 4px'><a href='{escape(open_url)}' "
        "style='display:inline-block;background:#c5f546;color:#0a0d09;"
        "padding:10px 18px;border-radius:10px;text-decoration:none;"
        "font-weight:700'>Open recaps</a></div>"
    )
    rows = "".join(
        f"<p style='color:#555;margin:2px 0'>{escape(label)}: {escape(str(value))}</p>"
        for label, value in (
            ("Brand", brand),
            ("Where", address or where),
            ("Phone", phone),
        )
        if value
    )
    clock_note = ""
    amb_id = getattr(recap, "ambassador_id", None)
    ev_id = getattr(recap, "event_id", None)
    if (
        amb_id
        and ev_id
        and not getattr(recap, "is_third_party", False)
        and not (getattr(recap, "source_label", "") or "").strip()
    ):
        try:
            from ambassadors.models import AmbassadorEvent

            if AmbassadorEvent.objects.filter(
                ambassador_id=amb_id, event_id=ev_id
            ).exists():
                clock = clock_state(ambassador_id=amb_id, event_id=ev_id)
                submit_checks = getattr(recap, "submit_checks", None)
                clock_meta = (
                    submit_checks.get("clockAtSubmit")
                    if isinstance(submit_checks, dict)
                    else None
                )
                state = clock.get("state")
                if state == "not_started":
                    reported = ""
                    if isinstance(clock_meta, dict):
                        r_start = (clock_meta.get("reportedStart") or "").strip()
                        r_end = (clock_meta.get("reportedEnd") or "").strip()
                        r_note = (clock_meta.get("note") or "").strip()
                        if r_start and r_end:
                            reported = f" (BA reported {r_start}–{r_end}"
                            if r_note:
                                reported += f": {r_note}"
                            reported += ")"
                        elif r_start or r_end:
                            reported = f" (BA reported {r_start or r_end}"
                            if r_note:
                                reported += f": {r_note}"
                            reported += ")"
                        elif r_note:
                            reported = f" (BA note: {r_note})"
                    clock_note = (
                        "<p style='color:#92400e;margin-top:8px;font-weight:600'>"
                        f"Note: No clock-in punch was recorded for this shift{escape(reported)}."
                        "</p>"
                    )
                elif state == "clocked_in":
                    clock_note = (
                        "<p style='color:#92400e;margin-top:8px;font-weight:600'>"
                        "Note: Ambassador is still clocked in (no clock-out punch yet)."
                        "</p>"
                    )
        except Exception:  # noqa: BLE001 — best-effort clock note
            logger.exception(
                "notify_checkin_recap_submitted clock check failed event=%s amb=%s",
                ev_id,
                amb_id,
            )

    html = (
        "<div style='font-family:system-ui,sans-serif;color:#14181a'>"
        f"<p style='font-size:15px;margin:0'><strong>{escape(who)}</strong> just "
        f"submitted a recap for <a href='{escape(open_url)}' "
        f"style='color:#14181a'><strong>{escape(where)}</strong></a>.</p>"
        f"{rows}"
        "<p style='color:#555;margin-top:12px'>Approving it logs their hours.</p>"
        f"{clock_note}"
        f"{link}</div>"
    )

    class _RecapSubmittedMailer(Mailer):
        def envelope(self) -> "Envelope":
            return Envelope(
                subject=f"Recap submitted — {who} @ {where}",
                html=html,
                to_emails=to,
            )

    _RecapSubmittedMailer().send_now()


# Longest a shift can stay open and still be resumable. Beyond this an open
# punch is almost certainly a missed clock-out from a previous day, and
# resuming it would attach today's work to yesterday's event.
OPEN_SHIFT_RESUME_HOURS = 18

# The latest US calendar day. An event dated before today HERE is over for
# every BA we staff, whatever their market timezone.
_LATEST_US_TZ = "Pacific/Honolulu"


def clock_in_is_for_a_past_day(event, *, when=None) -> bool:
    """True when a clock-in at ``when`` would land on a day that already ended.

    From the field (Torch, Weni, Oct 2026): she picked Oct 1 on the standing
    link to file that shift's recap, the page only offered File recap after
    Clock in, so she clocked in on Saturday morning onto Thursday's event and
    the punch ran open all day — live hours on a day that was long over.

    A shift that crosses midnight is still fine: a scheduled start within
    OPEN_SHIFT_RESUME_HOURS of the punch keeps yesterday's event clockable.
    """
    from zoneinfo import ZoneInfo

    cal = event_calendar_date(event)
    if cal is None:
        return False
    when = when or dj_tz.now()
    if cal >= when.astimezone(ZoneInfo(_LATEST_US_TZ)).date():
        return False
    start = getattr(event, "start_time", None)
    if start is not None and abs(when - start) <= timedelta(hours=OPEN_SHIFT_RESUME_HOURS):
        return False
    return True


def open_shift_event_for(*, ambassador, tenant, on_date=None):
    """The event this BA is currently CLOCKED IN on for ``tenant``, or None.

    Reported from the field: a BA clocked in at 3:55, lost her session (a
    cleared browser, a different tab, a tapped "start over"), re-identified,
    and the standing link put her on a NEW event because she typed the store
    address slightly differently the second time. Her words: "it's not letting
    me go to where I clocked in before." She was stuck on the clock with no
    way out, and her hours were sitting on an event she couldn't reach.

    Find-or-create keys on the address the BA types, which is the right key for
    "which activation is this" but the WRONG one for "where am I already
    working". Someone with an open punch is, by definition, at the place they
    clocked in — so an open shift wins over anything they type **on the same
    calendar day**.

    ``on_date`` is the date the BA picked. A leftover Sunday clock-in must
    not steal Wednesday's identify onto Sunday's market event (Feel Free:
    Alicia, Aug 2026). Same-day resume still ignores a retyped address.

    Newest first, and only within OPEN_SHIFT_RESUME_HOURS so a stale missed
    clock-out from days ago can't hijack today's check-in.
    """
    from ambassadors.models import Attendance
    from events.models import Event

    if ambassador is None or tenant is None:
        return None
    try:
        cutoff = dj_tz.now() - timedelta(hours=OPEN_SHIFT_RESUME_HOURS)
        recent_ins = (
            Attendance.objects.filter(
                ambassador=ambassador,
                event__tenant=tenant,
                source__name="clock_in",
                clock_time__gte=cutoff,
            )
            .order_by("-clock_time")
            .values_list("event_id", "clock_time")[:20]
        )
        for event_id, punched_in in recent_ins:
            closed = Attendance.objects.filter(
                ambassador=ambassador,
                event_id=event_id,
                source__name="clock_out",
                clock_time__gte=punched_in,
            ).exists()
            if not closed:
                event = (
                    Event.objects.select_related(
                        "tenant", "request", "retailer", "location", "state", "timezone", "event_type"
                    )
                    .filter(id=event_id)
                    .first()
                )
                if event is None:
                    continue
                if on_date is not None and event_calendar_date(event) != on_date:
                    continue
                return event
    except Exception:  # noqa: BLE001 — never block a check-in over this
        logger.exception(
            "open-shift lookup failed ambassador=%s tenant=%s",
            getattr(ambassador, "id", None), getattr(tenant, "id", None),
        )
    return None


# ── Web mileage: an ODOMETER, not a breadcrumb trail ────────────────────────
#
# The mobile app records a dense GPS trail and map-matches it. A browser
# CANNOT: mobile Safari suspends JavaScript and geolocation the moment the
# screen locks or the tab backgrounds, which is most of any drive. A
# breadcrumb loop in a browser produces a trail full of holes and a mileage
# number that is badly under-reported while looking authoritative — worse than
# no number at all.
#
# So the web flow takes ONE fix at Start and ONE at Stop and asks OSRM to route
# between them over real streets. That is honest about what it knows: the road
# distance between where they started and where they stopped. Sessions are
# stamped ``route_source="osrm_route"`` so a reader can always tell an odometer
# leg from the app's matched trail.

# Anything longer than this is a forgotten Stop, not a drive. Auto-closed with
# no distance rather than left active forever blocking a new leg.
MILEAGE_MAX_OPEN_HOURS = 12
WEB_MILEAGE_SOURCE = "osrm_route"


def _mileage_enabled(event) -> bool:
    """Per-gig toggle — same `Event.track_mileage` flag the app respects."""
    return bool(getattr(event, "track_mileage", False))


def active_mileage_session(*, ambassador, event):
    """This BA's open leg on this event, or None. Auto-closes a stale one."""
    from ambassadors.models import MileageSession

    if ambassador is None or event is None:
        return None
    session = (
        MileageSession.objects.filter(
            ambassador=ambassador, event=event, status=MileageSession.STATUS_ACTIVE
        )
        .order_by("-started_at")
        .first()
    )
    if session is None:
        return None
    if session.started_at and session.started_at < dj_tz.now() - timedelta(
        hours=MILEAGE_MAX_OPEN_HOURS
    ):
        session.status = MileageSession.STATUS_CANCELED
        session.ended_at = dj_tz.now()
        session.save(update_fields=["status", "ended_at", "updated_at"])
        return None
    return session


def _leg_payload(session) -> dict:
    return {
        "uuid": str(session.uuid),
        "status": session.status,
        "startedAt": session.started_at.isoformat() if session.started_at else None,
        "endedAt": session.ended_at.isoformat() if session.ended_at else None,
        "miles": float(session.total_miles) if session.total_miles is not None else None,
        "amount": (
            float(session.reimbursement_amount)
            if session.reimbursement_amount is not None
            else None
        ),
    }


def mileage_state(*, ambassador, event) -> dict:
    """What the check-in page needs to render the mileage control."""
    from ambassadors.models import MileageSession

    if not _mileage_enabled(event) or ambassador is None:
        return {"enabled": False, "active": None, "legs": [], "totalMiles": 0.0,
                "totalAmount": 0.0}

    active = active_mileage_session(ambassador=ambassador, event=event)
    done = list(
        MileageSession.objects.filter(
            ambassador=ambassador, event=event,
            status=MileageSession.STATUS_COMPLETED,
        ).order_by("started_at")
    )
    total_miles = sum(float(s.total_miles or 0) for s in done)
    total_amount = sum(float(s.reimbursement_amount or 0) for s in done)
    return {
        "enabled": True,
        "active": _leg_payload(active) if active else None,
        "legs": [_leg_payload(s) for s in done],
        "totalMiles": round(total_miles, 2),
        "totalAmount": round(total_amount, 2),
    }


def start_mileage_leg(*, ambassador, event, coordinates) -> tuple[dict | None, str | None]:
    """Open a leg from a single GPS fix. Returns (state, error_message)."""
    from ambassadors.models import MileageBreadcrumb, MileageSession

    if not _mileage_enabled(event):
        return None, "Mileage isn't being tracked for this event."
    if not coordinates or len(coordinates) < 2:
        return None, "We couldn't get your location. Turn on location and try again."
    try:
        lat, lng = float(coordinates[0]), float(coordinates[1])
    except (TypeError, ValueError):
        return None, "We couldn't read your location."
    if lat == 0.0 and lng == 0.0:
        return None, "We couldn't get a location fix. Try again outside."

    if active_mileage_session(ambassador=ambassador, event=event) is not None:
        # Not an error worth blocking on — just hand back the current state so
        # a double-tap doesn't open two legs.
        return mileage_state(ambassador=ambassador, event=event), None

    session = MileageSession.objects.create(
        tenant=getattr(event, "tenant", None),
        ambassador=ambassador,
        event=event,
        status=MileageSession.STATUS_ACTIVE,
    )
    # The start fix is stored as a breadcrumb so the pair (first, last) is
    # readable by the same admin surfaces that render the app's trail.
    MileageBreadcrumb.objects.create(
        session=session, lat=lat, lng=lng, recorded_at=dj_tz.now()
    )
    return mileage_state(ambassador=ambassador, event=event), None


def stop_mileage_leg(*, ambassador, event, coordinates) -> tuple[dict | None, str | None]:
    """Close the open leg, routing start->end over real roads for distance."""
    from decimal import Decimal

    from ambassadors.models import MileageBreadcrumb, MileageSession
    from utils.map_matching import osrm_route

    if not _mileage_enabled(event):
        return None, "Mileage isn't being tracked for this event."
    session = active_mileage_session(ambassador=ambassador, event=event)
    if session is None:
        return None, "No drive is running. Tap Start drive first."

    end = None
    if coordinates and len(coordinates) >= 2:
        try:
            lat, lng = float(coordinates[0]), float(coordinates[1])
            if not (lat == 0.0 and lng == 0.0):
                end = (lat, lng)
        except (TypeError, ValueError):
            end = None

    start_crumb = session.breadcrumbs.order_by("recorded_at", "id").first()
    if end is not None:
        MileageBreadcrumb.objects.create(
            session=session, lat=end[0], lng=end[1], recorded_at=dj_tz.now()
        )

    miles = None
    route = None
    if start_crumb is not None and end is not None:
        routed = osrm_route((start_crumb.lat, start_crumb.lng), end)
        if routed:
            miles = routed.get("miles")
            route = routed.get("route")

    session.status = MileageSession.STATUS_COMPLETED
    session.ended_at = dj_tz.now()
    session.route_source = WEB_MILEAGE_SOURCE if miles is not None else ""
    if route:
        session.route = route
    if miles is not None:
        session.total_miles = Decimal(str(miles))
        rate = getattr(event, "mileage_rate", None)
        if rate:
            session.rate_per_mile = rate
            session.reimbursement_amount = (
                Decimal(str(miles)) * Decimal(str(rate))
            ).quantize(Decimal("0.01"))
    session.save(
        update_fields=[
            "status", "ended_at", "total_miles", "rate_per_mile",
            "reimbursement_amount", "route", "route_source", "updated_at",
        ]
    )

    state = mileage_state(ambassador=ambassador, event=event)
    if miles is None:
        # Leg is closed either way — never leave a BA with a stuck timer — but
        # say plainly that no distance was recorded rather than showing 0 mi as
        # if they drove nowhere.
        return state, "Drive stopped, but we couldn't work out the distance."
    return state, None


# ── Roaming crews: markets instead of store addresses ───────────────────────
#
# See Tenant.checkin_location_mode. A static activation keys its event on the
# store address the BA types; a roaming crew keys it on the MARKET they picked,
# and the individual spots become SamplingStops.

UNBRANDED_PHOTOS_ONLY_SLUGS = frozenset({"kalshi", "rjhq-kalshi"})
UNBRANDED_PHOTOS_ONLY_CODES = frozenset({"KA-FE8ZXR"})
_UNBRANDED_KALSHI_PAREN_RE = re.compile(r"\(\s*[^()]*kalshi[^()]*\)", re.IGNORECASE)
_UNBRANDED_KALSHI_TOKEN_RE = re.compile(
    r"[A-Za-z0-9_.-]*kalshi[A-Za-z0-9_.-]*", re.IGNORECASE
)
_UNBRANDED_SEP_TRIM_RE = re.compile(r"^[\s·\-–—:|,]+|[\s·\-–—:|,]+$")
_UNBRANDED_MULTI_SEP_RE = re.compile(r"(?:\s*[·\-–—:|]\s*){2,}")


def is_unbranded_photos_only_checkin(tenant) -> bool:
    """True when this tenant's public check-in link must show zero brand
    identity/logo and capture only clock in/out + photos (nothing else)."""
    if tenant is None:
        return False
    slug = (getattr(tenant, "slug", None) or "").strip().lower()
    req_slug = (getattr(tenant, "request_url_name", None) or "").strip().lower()
    name = (getattr(tenant, "name", None) or "").strip().lower()
    code = (getattr(tenant, "checkin_code", None) or "").strip().upper()
    return (
        slug in UNBRANDED_PHOTOS_ONLY_SLUGS
        or req_slug in UNBRANDED_PHOTOS_ONLY_SLUGS
        or name in UNBRANDED_PHOTOS_ONLY_SLUGS
        or code in UNBRANDED_PHOTOS_ONLY_CODES
    )


def scrub_unbranded_checkin_text(text: str | None) -> str:
    """Strip any mention of Kalshi (including parentheticals or slugs) from a
    public check-in display string."""
    raw = (text or "").strip()
    if not raw:
        return ""
    cleaned = _UNBRANDED_KALSHI_PAREN_RE.sub("", raw)
    cleaned = _UNBRANDED_KALSHI_TOKEN_RE.sub("", cleaned)
    cleaned = _UNBRANDED_MULTI_SEP_RE.sub(" - ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = _UNBRANDED_SEP_TRIM_RE.sub("", cleaned).strip()
    return cleaned


def strip_for_photos_only(payload: dict) -> dict:
    """Scrub brand identity and recap-question chrome from a photos-only
    check-in payload, keeping only clock in/out + photo upload metadata."""
    payload["photosOnly"] = True
    payload["timesheetOnly"] = False
    payload["storeNameRequired"] = False
    payload["brand"] = {
        "name": "",
        "primaryColor": None,
        "image": None,
        "logoUrl": None,
        "requestUrlName": None,
    }
    payload["resources"] = []
    payload["trainingUrl"] = ""
    payload["coBrands"] = None
    payload["locationMode"] = "address"
    if "recentLocations" in payload:
        payload["recentLocations"] = []
    if "markets" in payload:
        payload["markets"] = []
    if "eventTypes" in payload:
        payload["eventTypes"] = []
    if "programPickerTitle" in payload:
        payload["programPickerTitle"] = ""
    if "unfiledShifts" in payload:
        payload["unfiledShifts"] = []
    if "sourceLabel" in payload:
        payload["sourceLabel"] = ""
    payload.pop("productQa", None)
    payload.pop("storeIdentity", None)
    payload.pop("storeNumberAsk", None)
    payload.pop("storePrepKit", None)
    payload.pop("brandReadiness", None)

    ev = payload.get("event")
    if isinstance(ev, dict):
        cleaned_name = scrub_unbranded_checkin_text(ev.get("name"))
        fallback_name = scrub_unbranded_checkin_text(ev.get("address")) or "Shift"
        ev["name"] = cleaned_name or fallback_name
        ev["storeManagerName"] = None
        ev["storeManagerPhone"] = None
        ev.pop("eventType", None)

    tpl = payload.get("template")
    if isinstance(tpl, dict):
        payload["template"] = {
            "id": str(tpl.get("id") or ""),
            "name": "Photos",
            "productSamples": False,
            "productSales": False,
            "sampleQtyLabel": "",
            "sampleQtyTotalLabel": "",
            "sections": [],
            "products": [],
            "coBrandSections": [],
        }

    buckets = payload.get("photoBuckets")
    if isinstance(buckets, list) and buckets:
        first = buckets[0] if isinstance(buckets[0], dict) else {}
        payload["photoBuckets"] = [
            {
                "id": str(first.get("id") or ""),
                "name": "Photos",
                "helper": "Take a photo or choose from your library",
                "min": 0,
                "accept": str(first.get("accept") or "image/*,video/*"),
            }
        ]
    return payload


def is_timesheet_only(tenant) -> bool:
    """True when this brand's check-in is a plain time clock (no recap).

    See ``Tenant.checkin_timesheet_only``. Never raises: a missing tenant or
    a column that isn't there yet reads as the normal recap flow.
    """
    return bool(getattr(tenant, "checkin_timesheet_only", False))


def timesheet_event_type(tenant, chosen=None):
    """The program a time-sheet-only walk-in event runs: an EVENT-type one.

    These shifts happen at event locations, not stores, so anything that
    keys off the program (recap type, store vs venue charts) must read them
    as events. Keeps ``chosen`` when it already classifies as an event;
    otherwise the tenant's event-type program (an "Activation" name first);
    falls back to ``chosen`` only when the tenant has none.
    """
    from events.models import EventType
    from recaps.recap_types import RECAP_TYPE_EVENT, recap_type_for_name

    if chosen is not None and recap_type_for_name(chosen.name) == RECAP_TYPE_EVENT:
        return chosen
    candidates = [
        et
        for et in EventType.objects.filter(tenant_id=getattr(tenant, "id", None)).order_by("id")
        if recap_type_for_name(et.name) == RECAP_TYPE_EVENT
    ]
    candidates.sort(key=lambda et: 0 if is_event_activation_type(et) else 1)
    return candidates[0] if candidates else chosen


def strip_for_timesheet_only(payload: dict) -> dict:
    """Drop everything recap-shaped from a check-in payload, in place.

    The page renders a time clock when ``timesheetOnly`` is set; this is the
    server half, so a stale page can't offer a form, photo dropzones, product
    questions or training buttons the brand never asked for.
    """
    payload["timesheetOnly"] = True
    payload["storeNameRequired"] = False
    payload["resources"] = []
    payload["trainingUrl"] = ""
    for key in ("template", "photoBuckets", "coBrands"):
        if key in payload:
            payload[key] = [] if key == "photoBuckets" else None
    payload.pop("productQa", None)
    payload.pop("storeIdentity", None)
    payload.pop("storeNumberAsk", None)
    payload.pop("storePrepKit", None)
    # A time clock keys the event on where the phone is (GPS → address), so
    # it never asks for a roaming market.
    payload["locationMode"] = "address"
    if "markets" in payload:
        payload["markets"] = []
    if "unfiledShifts" in payload:
        payload["unfiledShifts"] = []
    return payload


def tenant_location_mode(tenant) -> str:
    from tenants.models import Tenant

    if is_timesheet_only(tenant):
        # GPS → address. A time clock never asks for a roaming market.
        return Tenant.CHECKIN_LOCATION_ADDRESS
    mode = (getattr(tenant, "checkin_location_mode", "") or "").strip()
    return mode if mode == Tenant.CHECKIN_LOCATION_MARKET else Tenant.CHECKIN_LOCATION_ADDRESS


# A choice field named like this on the brand's recap template IS their market
# list. Reading it means the check-in page and the recap can't drift apart.
_MARKET_FIELD_RE = re.compile(r"market|event\s*location|city", re.IGNORECASE)


def tenant_markets(tenant) -> list:
    """The brand's market list, in order.

    Explicit ``Tenant.checkin_markets`` wins; otherwise read the options off
    the brand's own recap template choice field (Feel Free's "Event Location:"
    already holds Miami / Ft. Lauderdale / Tampa / Austin / San Antonio). ONE
    list, so a market added to the recap form shows up on the link too.
    """
    explicit = getattr(tenant, "checkin_markets", None)
    if isinstance(explicit, list) and explicit:
        return [str(m).strip() for m in explicit if str(m).strip()]

    from recaps.models import CustomField

    try:
        rows = (
            CustomField.objects.filter(
                custom_recap_template__tenant_id=getattr(tenant, "id", None)
            )
            .select_related("custom_field_type")
            .order_by("id")
        )
        for cf in rows:
            kind = (getattr(cf.custom_field_type, "name", "") or "").lower()
            if "select" not in kind and "dropdown" not in kind:
                continue
            if not _MARKET_FIELD_RE.search(cf.name or ""):
                continue
            opts = [str(o).strip() for o in (cf.options or []) if str(o).strip()]
            if opts:
                return opts
    except Exception:  # noqa: BLE001 — never break a check-in over this
        logger.exception("market lookup failed tenant=%s", getattr(tenant, "id", None))
    return []


def log_sampling_stop(
    *, ambassador, event, coordinates, name: str = ""
) -> tuple[dict | None, str | None]:
    """Record one place the BA sampled. Returns (stop_payload, error)."""
    from ambassadors.models import SamplingStop

    lat = lng = None
    if coordinates and len(coordinates) >= 2:
        try:
            lat, lng = float(coordinates[0]), float(coordinates[1])
        except (TypeError, ValueError):
            lat = lng = None
        if lat == 0.0 and lng == 0.0:
            lat = lng = None

    label = (name or "").strip()[:255]
    if lat is None and not label:
        return None, "Turn on location, or type where you are, so we can log the stop."

    # Reverse-geocode best-effort — a stop is still worth recording without a
    # street address, and the coordinates are the part we actually trust.
    address = ""
    if lat is not None:
        try:
            from utils.geocoding import photon_reverse

            address = (photon_reverse(lat, lng) or "")[:512]
        except Exception:  # noqa: BLE001
            address = ""

    stop = SamplingStop.objects.create(
        ambassador=ambassador,
        event=event,
        lat=lat,
        lng=lng,
        address=address,
        name=label,
        recorded_at=dj_tz.now(),
    )
    # Mirror onto the ping trail so the stop plots on the admin map and the
    # per-event GPS trail without any new admin UI.
    if lat is not None:
        record_location_ping(
            ambassador=ambassador, event=event, coordinates=[lat, lng], source="foreground"
        )
    return _stop_payload(stop), None


def _stop_payload(stop) -> dict:
    return {
        "uuid": str(stop.uuid),
        "name": stop.name or "",
        "address": stop.address or "",
        "lat": stop.lat,
        "lng": stop.lng,
        "recordedAt": stop.recorded_at.isoformat() if stop.recorded_at else None,
    }


def sampling_stops(*, ambassador, event) -> list:
    """This BA's stops on this event, oldest first."""
    from ambassadors.models import SamplingStop

    if ambassador is None or event is None:
        return []
    return [
        _stop_payload(s)
        for s in SamplingStop.objects.filter(
            ambassador=ambassador, event=event
        ).order_by("recorded_at", "id")
    ]
