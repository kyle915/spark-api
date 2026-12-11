"""Set up Strength of Nature (Motions Xpress): tenant, catalog, Event recap & check-in.

Creates the Strength of Nature client tenant (slug ``strength-of-nature``) if
missing with full ``createTenant``-style default seeds, links active Spark
admin users so every Ignite admin sees the workspace immediately, seeds the
Motions Xpress product catalog (``ProductType="Motions"``,
``Product="Motions Xpress"``), builds the generic non-beverage Event Recap
template (``Strength of Nature · Event Recap``) with catalog-backed
``Products Sampled`` (per-SKU ``Samples distributed`` count — never "cans"),
labels multi-upload photo buckets, pins ``Event``, and mints a durable
``SON-XXXXXX`` standing walk-up check-in code.

Invariants:
- Tenant lookup is exact slug / exact request_url_name / exact name — never a
  loose substring match.
- An existing standing ``checkin_code`` is never rotated or reminted.
- Existing extra products, extra custom fields, and extra programs added later
  by staff are preserved untouched.
- Recaps stay human-reviewed (``approved=False`` until admin approval) and
  requests stay Pending (``auto_approve_requests=False``).

DRY-RUN by default; pass ``--apply`` to write. Also exposed via
``/internal/cron/setup-strength-of-nature-checkin`` and invoked idempotently
during Cloud Run deploy jobs (``scripts/entrypoint.sh migrate-only``).
"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils.text import slugify

from recaps.management.commands.setup_total_wireless_checkin import (
    _match_field_type,
)
from recaps.products_sampled import (
    PRODUCTS_SAMPLED_FIELD,
    products_sampled_options_for_tenant,
)
from tenants.launch import (
    checkin_url,
    clean_code_prefix,
    create_tenant_with_defaults,
    ensure_checkin_code,
    import_products,
    mint_checkin_code,
    spark_form_url,
)

TENANT_NAME = "Strength of Nature"
TENANT_SLUG = "strength-of-nature"
TEMPLATE_NAME = "Strength of Nature · Event Recap"
CODE_PREFIX = "SON-"
PROGRAM_NAME = "Event"
PRODUCT_TYPE_NAME = "Motions"
ROLE_ID_ADMIN = 2
TEAM_RECAP_LABEL = "Submitted by Strength of Nature team"
TEAM_RECAP_TITLE = "Strength of Nature · Client team recaps (no clock)"

ALIAS_SLUGS = frozenset({TENANT_SLUG})
ALIAS_NAMES = frozenset({"strength of nature"})

PRODUCTS: list[dict] = [
    {
        "name": "Motions Xpress",
        "product_type": PRODUCT_TYPE_NAME,
        "sku": "",
    },
]

# Non-beverage per-SKU sample count labels so walk-up, recap detail, and PDF
# render "Samples distributed" / "qty" rather than beverage "cans".
SAMPLE_QTY_LAYOUT: dict[str, str] = {
    "sampleQtyLabel": "Samples distributed",
    "sampleQtyTotalLabel": "Total samples distributed",
}

EVENT_KIND_OPTS: list[str] = [
    "Beauty / Hair Show & Expo",
    "Festival / Concert",
    "Community / Cultural Event",
    "College / Campus Event",
    "Retail / Pop-Up Activation",
    "Private / Influencer Event",
    "Other",
]

TRAFFIC_OPTS: list[str] = ["High", "Medium", "Low"]
SENTIMENT_OPTS: list[str] = ["Positive", "Neutral", "Negative"]

# (name, kind, required, options, placeholder)
FieldSpec = tuple[str, str, bool, list[str], str]

EVENT_SPEC_FIELDS: list[tuple[str, list[FieldSpec]]] = [
    (
        "Event Details",
        [
            (
                "Event Name",
                "text",
                True,
                [],
                "e.g. Essence Festival, Beauty Expo, Community Pop-Up",
            ),
            (
                "What kind of event was it?",
                "select",
                True,
                list(EVENT_KIND_OPTS),
                "",
            ),
            (
                "Estimated foot traffic / impressions",
                "number",
                True,
                [],
                "Best estimate for the activation area, e.g. 1500",
            ),
            (
                "Describe the traffic at your booth",
                "select",
                True,
                list(TRAFFIC_OPTS),
                "",
            ),
        ],
    ),
    (
        "Consumer Engagement",
        [
            (
                "How many TOTAL consumers did you sample?",
                "number",
                True,
                [],
                "Consumers who received a Motions Xpress sample (enter 0 if education-only)",
            ),
            (
                "Total samples distributed",
                "number",
                True,
                [],
                "Total Motions Xpress units or sample packs handed out",
            ),
            (
                "People engaged",
                "number",
                True,
                [],
                "Total people you spoke with about Motions Xpress",
            ),
            (
                "First Time consumers?",
                "number",
                True,
                [],
                "Consumers new to Motions Xpress",
            ),
            (
                "How many consumers that were engaged with knew about Motions Xpress?",
                "number",
                True,
                [],
                "Consumers already familiar with Motions or Motions Xpress",
            ),
            (
                "How many consumers would be willing to purchase Motions Xpress "
                "after learning about / trying it?",
                "number",
                True,
                [],
                "Consumers who expressed purchase intent",
            ),
        ],
    ),
    (
        "Feedback & Account Notes",
        [
            (
                "Key highlight (1–2 sentences) / What worked well & What didn't?",
                "longtext",
                True,
                [],
                "e.g. 5-minute no-bowl gray coverage messaging drew strong booth traffic",
            ),
            (
                "Demographics (general age, sex, ethnicities of consumers)",
                "longtext",
                True,
                [],
                "e.g. Primarily women 25–55 looking for quick, ammonia-free gray touch-ups",
            ),
            (
                "Consumer Feedback",
                "longtext",
                True,
                [],
                "What consumers liked most (5-minute speed, shampoo-in application, "
                "aloe vera / ammonia-free formula, shade range)",
            ),
            (
                "Quotes from Consumers",
                "longtext",
                True,
                [],
                '"No bowl or brush and 5-minute gray coverage? I need to try this!" — female, ~35',
            ),
            (
                "What were the top 5 frequently asked questions you received "
                "from consumers?",
                "longtext",
                True,
                [],
                "e.g. Where is Motions Xpress sold? Which shades are available? Is it ammonia-free?",
            ),
            (
                "Consumer sentiment",
                "select",
                True,
                list(SENTIMENT_OPTS),
                "",
            ),
            (
                "Event notes / Anything you'd change or do differently?",
                "longtext",
                False,
                [],
                "Organizer feedback, setup notes, or anything to adjust next time",
            ),
        ],
    ),
]

SECTION_ORDER: dict[str, int] = {
    "Event Details": 0,
    "Consumer Engagement": 1,
    "Feedback & Account Notes": 2,
    PRODUCTS_SAMPLED_FIELD: 3,
}

PHOTO_BUCKETS: list[dict] = [
    {
        "name": "Activation Set Up",
        "helper": "Booth / table, signage, product display, and full footprint",
    },
    {
        "name": "Consumer Sampling Pictures",
        "helper": "Consumers engaging with Motions Xpress at the activation (aim for 5+)",
    },
    {
        "name": "Expense Receipts",
        "helper": "Parking, supplies, or any approved event receipts (if applicable)",
    },
]

PHOTO_BUCKETS_BY_PROGRAM: dict[str, list[dict]] = {
    PROGRAM_NAME: [dict(b) for b in PHOTO_BUCKETS],
}


def build_spec(
    product_opts: list[str],
) -> list[tuple[str, list[FieldSpec]]]:
    """Assemble the generic event spec with live catalog-backed Products Sampled."""
    sections = [(section_name, list(fields)) for section_name, fields in EVENT_SPEC_FIELDS]
    sections.append(
        (
            PRODUCTS_SAMPLED_FIELD,
            [
                (
                    PRODUCTS_SAMPLED_FIELD,
                    "multiselect",
                    True,
                    list(product_opts),
                    "Select every product featured or sampled, then enter samples distributed for each",
                )
            ],
        )
    )
    return sections


SPEC: list[tuple[str, list[FieldSpec]]] = build_spec([])


def _needle_is_son(needle: str) -> bool:
    raw = (needle or "").strip().lower()
    if not raw:
        return True
    if raw in ALIAS_SLUGS or raw in ALIAS_NAMES:
        return True
    return slugify(raw) in ALIAS_SLUGS


class Command(BaseCommand):
    help = (
        "Set up Strength of Nature (Motions Xpress): tenant, product catalog, "
        "generic Event recap template, photo buckets, admin links, and standing "
        "SON- check-in link (dry-run by default; --apply to write)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--tenant",
            default=TENANT_SLUG,
            help=(
                "Exact tenant slug or name. "
                f"Default: {TENANT_SLUG!r}."
            ),
        )
        parser.add_argument(
            "--template-name",
            dest="template_name",
            default=TEMPLATE_NAME,
            help=f"Template name. Default: {TEMPLATE_NAME!r}.",
        )
        parser.add_argument(
            "--event-type",
            dest="event_type",
            default=None,
            help=f"Event type name. Default: {PROGRAM_NAME!r}.",
        )
        parser.add_argument(
            "--prefix",
            dest="prefix",
            default="",
            help=(
                "Brand prefix for a NEWLY minted check-in code, e.g. 'SON' -> "
                f"SON-XXXXXX. Blank keeps {CODE_PREFIX!r}."
            ),
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually write (omit for a dry-run that changes nothing).",
        )

    def handle(self, *args, **opts):
        apply = bool(opts["apply"])
        creator = self._resolve_creator()
        tenant, created_now = self._resolve_or_create_tenant(
            opts["tenant"], creator, apply
        )
        template_name = (opts["template_name"] or TEMPLATE_NAME).strip()

        self.stdout.write("=" * 68)
        if tenant is None:
            self.stdout.write(
                f"Tenant     : (would create {TENANT_NAME!r} / {TENANT_SLUG!r})"
            )
        else:
            self.stdout.write(
                f"Tenant     : [{tenant.id}] {tenant.name!r} (slug {tenant.slug!r})"
            )
        self.stdout.write(f"Template   : {template_name!r}")
        self.stdout.write(f"Created by : {getattr(creator, 'email', creator)!r}")
        self.stdout.write(
            f"Mode       : {'APPLY (writing)' if apply else 'DRY-RUN (no writes)'}"
        )
        self.stdout.write("=" * 68)
        self._print_catalog()

        if tenant is None:
            self._print_spec(build_spec([f"{PRODUCT_TYPE_NAME} — Motions Xpress"]))
            self.stdout.write("\n" + "=" * 68)
            self.stdout.write(
                self.style.WARNING(
                    f"DRY-RUN — would create tenant {TENANT_NAME!r}, "
                    f"{len(PRODUCTS)} catalog product(s), "
                    f"{len(SPEC)} sections + {sum(len(f) for _, f in SPEC)} fields "
                    f"on {template_name!r}, photo buckets, admin links, and a "
                    f"{CODE_PREFIX} standing link. Re-run with --apply to write."
                )
            )
            return

        if apply:
            with transaction.atomic():
                if not created_now:
                    self._backfill_missing_defaults(tenant, creator)
                self._ensure_admin_links(tenant, apply=True)
                self._seed_catalog(tenant, creator, apply=True)
                product_opts = products_sampled_options_for_tenant(tenant)
                spec = build_spec(product_opts)
                self._seed_recap_and_checkin(
                    tenant=tenant,
                    template_name=template_name,
                    event_type_hint=opts.get("event_type"),
                    prefix=opts.get("prefix") or "",
                    spec=spec,
                    creator=creator,
                    apply=True,
                )
        else:
            self._ensure_admin_links(tenant, apply=False)
            self._seed_catalog(tenant, creator, apply=False)
            product_opts = products_sampled_options_for_tenant(tenant) or [
                f"{PRODUCT_TYPE_NAME} — Motions Xpress"
            ]
            spec = build_spec(product_opts)
            self._seed_recap_and_checkin(
                tenant=tenant,
                template_name=template_name,
                event_type_hint=opts.get("event_type"),
                prefix=opts.get("prefix") or "",
                spec=spec,
                creator=creator,
                apply=False,
            )

    def _print_catalog(self) -> None:
        self.stdout.write("\nCatalog:")
        for row in PRODUCTS:
            self.stdout.write(f"    - {row['product_type']} — {row['name']}")

    def _print_spec(self, spec: list[tuple[str, list[FieldSpec]]]) -> None:
        for section_name, fields in spec:
            s_idx = SECTION_ORDER[section_name]
            self.stdout.write(f"\n[{s_idx}] SECTION {section_name!r}")
            for fname, kind, required, options, _placeholder in fields:
                req = "REQUIRED" if required else "optional"
                extra = f" options={options!r}" if options else ""
                self.stdout.write(f"    - {fname!r}  [{kind}] {req}{extra}")
        self.stdout.write("\nPhoto buckets:")
        for bucket in PHOTO_BUCKETS:
            self.stdout.write(f"    - {bucket['name']!r}")
        self.stdout.write("\nLocation mode: 'address'")

    def _resolve_creator(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        creator = (
            User.objects.filter(is_superuser=True).order_by("id").first()
            or User.objects.order_by("id").first()
        )
        if creator is None:
            raise CommandError("No user available to own the created rows.")
        return creator

    def _find_existing_tenant(self):
        """Exact slug, exact request_url_name, or exact name — never a substring."""
        from tenants.models import Tenant

        by_id: dict[int, Tenant] = {}

        def _add(qs):
            for tenant in qs:
                by_id[tenant.id] = tenant

        _add(Tenant.objects.filter(slug__iexact=TENANT_SLUG).order_by("id"))
        if not by_id:
            _add(
                Tenant.objects.filter(request_url_name__iexact=TENANT_SLUG).order_by(
                    "id"
                )
            )
        if not by_id:
            _add(Tenant.objects.filter(name__iexact=TENANT_NAME).order_by("id"))

        if not by_id:
            return None
        rows = list(by_id.values())
        if len(rows) > 1:
            for tenant in rows:
                self.stdout.write(
                    f"  [{tenant.id}] name={tenant.name!r} "
                    f"slug={tenant.slug!r} "
                    f"request_url_name={tenant.request_url_name!r}"
                )
            raise CommandError(
                f"{len(rows)} tenants match {TENANT_NAME!r} / {TENANT_SLUG!r}. "
                "Resolve the duplicate before setup."
            )
        return rows[0]

    def _resolve_or_create_tenant(self, needle: str, creator, apply: bool):
        if not _needle_is_son(needle):
            raise CommandError(
                f"--tenant {needle!r} is not the Strength of Nature tenant. "
                f"Pass exact slug {TENANT_SLUG!r}."
            )
        found = self._find_existing_tenant()
        if found is not None:
            if apply and not (found.request_url_name or "").strip():
                found.request_url_name = TENANT_SLUG
                found.save(update_fields=["request_url_name", "updated_at"])
            return found, False

        self.stdout.write(
            self.style.WARNING(
                f"No tenant matches {TENANT_SLUG!r} — "
                f"{'creating' if apply else 'would create'} "
                f"{TENANT_NAME!r} (slug {TENANT_SLUG!r})."
            )
        )
        if not apply:
            return None, False

        tenant = create_tenant_with_defaults(
            name=TENANT_NAME, slug=TENANT_SLUG, creator=creator
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"  Created tenant [{tenant.id}] {tenant.name!r} "
                f"with createTenant-style default seeds."
            )
        )
        return tenant, True

    def _backfill_missing_defaults(self, tenant, creator) -> None:
        """Additively fill any 0-count onboarding seed types on an existing tenant."""
        from ambassadors.models import AttendanceStatus, Skill
        from events.models import EventStatus, EventType, RequestStatus, RequestType
        from jobs.models import RateType
        from jobs.models import Status as JobStatus
        from recaps.models import FileRecapCategory, TypeOfGood
        from tenants.mutations import (
            DEFAULT_ATTENDANCE_STATUS_TEMPLATES,
            DEFAULT_EVENT_TYPES,
            DEFAULT_FILE_RECAP_CATEGORIES,
            DEFAULT_JOB_STATUS_TEMPLATES,
            DEFAULT_RATE_TYPES,
            DEFAULT_REQUEST_TYPES,
            DEFAULT_SKILLS,
            DEFAULT_STATUS_TEMPLATES,
            DEFAULT_TYPES_OF_GOOD,
        )

        def _seed_statuses(model_cls, templates, include_default: bool):
            if model_cls.objects.filter(tenant_id=tenant.id).exists():
                return
            for status in templates:
                payload = {
                    "name": status["name"],
                    "slug": status.get("slug") or slugify(status["name"]),
                    "tenant": tenant,
                    "created_by": creator,
                }
                if include_default:
                    payload["is_default"] = status["is_default"]
                model_cls.objects.create(**payload)

        _seed_statuses(RequestStatus, DEFAULT_STATUS_TEMPLATES, True)
        _seed_statuses(EventStatus, DEFAULT_STATUS_TEMPLATES, True)
        _seed_statuses(JobStatus, DEFAULT_JOB_STATUS_TEMPLATES, False)
        _seed_statuses(AttendanceStatus, DEFAULT_ATTENDANCE_STATUS_TEMPLATES, False)

        if not EventType.objects.filter(tenant_id=tenant.id).exists():
            for event_type in DEFAULT_EVENT_TYPES:
                EventType.objects.create(
                    name=event_type["name"],
                    slug=event_type.get("slug") or slugify(event_type["name"]),
                    tenant=tenant,
                    created_by=creator,
                    is_default=event_type["is_default"],
                )
        if not RequestType.objects.filter(tenant_id=tenant.id).exists():
            for request_type in DEFAULT_REQUEST_TYPES:
                RequestType.objects.create(
                    name=request_type, tenant=tenant, created_by=creator
                )
        if not RateType.objects.filter(tenant_id=tenant.id).exists():
            for rate_type in DEFAULT_RATE_TYPES:
                RateType.objects.create(
                    name=rate_type, tenant=tenant, created_by=creator
                )
        if not FileRecapCategory.objects.filter(tenant_id=tenant.id).exists():
            for category in DEFAULT_FILE_RECAP_CATEGORIES:
                FileRecapCategory.objects.create(
                    name=category, tenant_id=tenant.id, created_by=creator
                )
        if not TypeOfGood.objects.filter(tenant_id=tenant.id).exists():
            for type_of_good in DEFAULT_TYPES_OF_GOOD:
                TypeOfGood.objects.create(
                    name=type_of_good, tenant=tenant, created_by=creator
                )
        for skill in DEFAULT_SKILLS:
            if not Skill.objects.filter(name__iexact=skill).exists():
                Skill.objects.create(name=skill, created_by=creator)

    def _ensure_admin_links(self, tenant, *, apply: bool) -> None:
        """Duplicate-safely link active Spark admin users to the tenant."""
        from django.contrib.auth import get_user_model

        from tenants.models import TenantedUser

        User = get_user_model()
        admins = list(
            User.objects.filter(
                Q(role_id=ROLE_ID_ADMIN) | Q(is_superuser=True) | Q(is_staff=True),
                is_active=True,
            )
            .distinct()
            .order_by("id")
        )
        created = reactivated = already = 0
        for admin_user in admins:
            rows = list(
                TenantedUser.objects.filter(user=admin_user, tenant=tenant).order_by(
                    "id"
                )
            )
            if any(r.is_active for r in rows):
                already += 1
                continue
            if rows:
                reactivated += 1
                if apply:
                    rows[0].is_active = True
                    rows[0].save(update_fields=["is_active"])
            else:
                created += 1
                if apply:
                    TenantedUser.objects.create(
                        user=admin_user, tenant=tenant, is_active=True
                    )
        verb = "linked" if apply else "would link"
        self.stdout.write(
            f"\nAdmin links: {already} active, {verb} +{created} / reactivate {reactivated}"
        )

    def _seed_catalog(self, tenant, creator, *, apply: bool) -> None:
        from events.models import Product

        if not apply:
            existing = {
                (name or "").strip().lower()
                for name in Product.objects.filter(tenant_id=tenant.id).values_list(
                    "name", flat=True
                )
            }
            missing = [
                row["name"]
                for row in PRODUCTS
                if row["name"].strip().lower() not in existing
            ]
            self.stdout.write(
                f"Products   : {len(existing)} existing; would add {len(missing)}"
            )
            return
        res = import_products(
            tenant=tenant,
            creator=creator,
            rows=PRODUCTS,
            download_images=False,
        )
        self.stdout.write(
            f"Products   : +{res['created']} created, {res['reused']} reused, "
            f"{res['total']} total in catalog"
        )

    def _resolve_event_type(self, tenant, hint: str | None, creator, apply: bool):
        from events.models import EventType

        wanted = (hint or PROGRAM_NAME).strip()
        qs = EventType.objects.filter(tenant_id=tenant.id).order_by("id")
        match = qs.filter(name__iexact=wanted).first()
        if match:
            return match
        if not apply:
            self.stdout.write(f"  would create event type {wanted!r}")
            return EventType(name=wanted, tenant=tenant, id=0)
        et = EventType.objects.create(
            name=wanted,
            slug=slugify(wanted),
            tenant=tenant,
            created_by=creator,
            is_default=False,
        )
        self.stdout.write(f"  + event type {wanted!r} [{et.id}]")
        return et

    def _resolve_field_type(self, kind: str, creator, apply: bool, cache: dict):
        if kind in cache:
            return cache[kind]
        from recaps.models import CustomRecapFieldType

        existing = None
        for ft in CustomRecapFieldType.objects.order_by("id"):
            if _match_field_type(kind, (ft.name or "").lower()):
                existing = ft
                break
        if existing is None:
            if apply:
                existing = CustomRecapFieldType.objects.create(
                    name=kind, created_by=creator
                )
            else:
                existing = f"<would-create '{kind}'>"
        cache[kind] = existing
        return existing

    def _template_section(self, tenant, template, name: str, creator, apply: bool):
        """Dedicated RecapSection for this template so ordering stays isolated."""
        from recaps.models import CustomField, RecapSection

        order = SECTION_ORDER.get(name, 99)
        if template is not None:
            sec_id = (
                CustomField.objects.filter(
                    custom_recap_template=template, recap_section__name=name
                )
                .values_list("recap_section_id", flat=True)
                .first()
            )
            if sec_id:
                section = RecapSection.objects.get(id=sec_id)
                if apply and section.order != order:
                    section.order = order
                    section.save(update_fields=["order", "updated_at"])
                return section
        if not apply:
            return None
        return RecapSection.objects.create(
            tenant_id=tenant.id, name=name, order=order, created_by=creator
        )

    def _seed_recap_and_checkin(
        self,
        *,
        tenant,
        template_name: str,
        event_type_hint: str | None,
        prefix: str,
        spec: list[tuple[str, list[FieldSpec]]],
        creator,
        apply: bool,
    ) -> None:
        event_type = self._resolve_event_type(tenant, event_type_hint, creator, apply)
        self.stdout.write(
            f"Event type : {getattr(event_type, 'name', None)!r} "
            f"(id {getattr(event_type, 'id', None)})"
        )
        if event_type is None:
            raise CommandError(
                f"Tenant {tenant.slug!r} has no event types — seed failed."
            )

        ft_cache: dict = {}
        for _, fields in spec:
            for _, kind, _, _, _ in fields:
                self._resolve_field_type(kind, creator, apply, ft_cache)

        self._upsert_template(
            tenant=tenant,
            template_name=template_name,
            event_type=event_type,
            spec=spec,
            creator=creator,
            apply=apply,
            ft_cache=ft_cache,
        )
        self._fold_empty_leftovers(tenant, event_type, template_name, apply)
        self._photo_buckets(tenant, event_type.name, creator, apply)
        self._pin_event_type(tenant, event_type, apply)
        self._location_mode(tenant, apply)
        self._checkin_code(tenant, apply, prefix)
        self._team_recap_code(tenant, apply, prefix)

    def _upsert_template(
        self,
        *,
        tenant,
        template_name: str,
        event_type,
        spec: list[tuple[str, list[FieldSpec]]],
        creator,
        apply: bool,
        ft_cache: dict,
    ) -> None:
        from recaps.models import CustomField, CustomRecapTemplate

        created = {"fields": 0}
        updated = {"fields": 0}
        template = CustomRecapTemplate.objects.filter(
            tenant_id=tenant.id, name=template_name
        ).first()

        if apply:
            if template is None:
                template = CustomRecapTemplate.objects.create(
                    tenant_id=tenant.id,
                    name=template_name,
                    event_type=event_type,
                    product_samples=True,
                    sales_performance=False,
                    layout=dict(SAMPLE_QTY_LAYOUT),
                    created_by=creator,
                )
                self.stdout.write(
                    f"\nTemplate CREATED {template_name!r} "
                    f"(id {template.id}, uuid {template.uuid}, "
                    f"event_type={event_type.name!r})"
                )
            else:
                changed = []
                if template.event_type_id != event_type.id:
                    template.event_type = event_type
                    changed.append("event_type")
                if not template.product_samples:
                    template.product_samples = True
                    changed.append("product_samples")
                if template.sales_performance:
                    template.sales_performance = False
                    changed.append("sales_performance")
                layout = (
                    dict(template.layout) if isinstance(template.layout, dict) else {}
                )
                if any(layout.get(k) != v for k, v in SAMPLE_QTY_LAYOUT.items()):
                    template.layout = {**layout, **SAMPLE_QTY_LAYOUT}
                    changed.append("layout")
                if changed:
                    template.save(update_fields=[*changed, "updated_at"])
                self.stdout.write(
                    f"\nTemplate exists {template_name!r} "
                    f"(id {template.id}, uuid {template.uuid}, "
                    f"event_type={event_type.name!r})"
                )
        else:
            self.stdout.write(f"\nTemplate {template_name!r} ({event_type.name})")

        for section_name, fields in spec:
            s_idx = SECTION_ORDER[section_name]
            self.stdout.write(f"\n[{s_idx}] SECTION {section_name!r}")
            section = self._template_section(
                tenant, template, section_name, creator, apply
            )
            for f_idx, (fname, kind, required, options, placeholder) in enumerate(
                fields
            ):
                ft = ft_cache[kind]
                req = "REQUIRED" if required else "optional"
                extra = f" options={options!r}" if options else ""
                self.stdout.write(f"    - {fname!r}  [{kind}] {req}{extra}")
                if not apply:
                    continue
                field = CustomField.objects.filter(
                    custom_recap_template=template, name=fname
                ).first()
                if field is None:
                    CustomField.objects.create(
                        custom_recap_template=template,
                        recap_section=section,
                        name=fname,
                        custom_field_type=ft,
                        required=required,
                        options=list(options),
                        placeholder=placeholder,
                        order=f_idx,
                        created_by=creator,
                    )
                    created["fields"] += 1
                    continue
                want = {
                    "recap_section_id": section.id,
                    "custom_field_type_id": ft.id,
                    "required": required,
                    "options": list(options),
                    "placeholder": placeholder,
                    "order": f_idx,
                }
                changed = [k for k, v in want.items() if getattr(field, k) != v]
                if changed:
                    for k in changed:
                        setattr(field, k, want[k])
                    field.save(update_fields=[*changed, "updated_at"])
                    updated["fields"] += 1

        self.stdout.write("\n" + "=" * 68)
        if apply:
            self.stdout.write(
                self.style.SUCCESS(
                    f"APPLIED — {template_name!r} {template.uuid} · "
                    f"fields +{created['fields']}/~{updated['fields']}."
                )
            )
        else:
            total_fields = sum(len(f) for _, f in spec)
            self.stdout.write(
                self.style.WARNING(
                    f"DRY-RUN — would create/reconcile {len(spec)} sections + "
                    f"{total_fields} fields on {template_name!r}."
                )
            )

    def _fold_empty_leftovers(
        self, tenant, event_type, keep_name: str, apply: bool
    ) -> None:
        """Delete 0-recap leftover templates on the same event type so walk-up hits ours."""
        if not getattr(event_type, "id", None):
            return
        from recaps.models import CustomField, CustomRecap, CustomRecapTemplate

        extras = list(
            CustomRecapTemplate.objects.filter(
                tenant_id=tenant.id, event_type=event_type
            )
            .exclude(name=keep_name)
            .order_by("id")
        )
        for extra in extras:
            n = CustomRecap.objects.filter(custom_recap_template=extra).count()
            if n == 0:
                if apply:
                    CustomField.objects.filter(custom_recap_template=extra).delete()
                    extra.delete()
                    self.stdout.write(
                        f"  Removed empty leftover template {extra.name!r} [{extra.id}]"
                    )
                else:
                    self.stdout.write(
                        f"  Would remove empty leftover template {extra.name!r} [{extra.id}]"
                    )

    def _photo_buckets(
        self, tenant, program_name: str, creator, apply: bool
    ) -> None:
        from recaps.models import FileRecapCategory

        self.stdout.write("\nPhoto buckets:")
        for spec in PHOTO_BUCKETS:
            name = spec["name"]
            existing = FileRecapCategory.objects.filter(
                tenant_id=tenant.id, name__iexact=name
            ).first()
            if existing:
                self.stdout.write(f"    = {name!r} — [{existing.id}] already present")
            elif apply:
                cat = FileRecapCategory.objects.create(
                    name=name, tenant_id=tenant.id, created_by=creator
                )
                self.stdout.write(f"    + {name!r} — created [{cat.id}]")
            else:
                self.stdout.write(f"    + {name!r} — would be created")

        current = getattr(tenant, "checkin_photo_buckets", None)
        merged: dict = (
            {k: list(v) for k, v in current.items()}
            if isinstance(current, dict)
            else {}
        )
        desired = [dict(b) for b in PHOTO_BUCKETS]
        if merged.get(program_name) == desired:
            self.stdout.write("  checkin_photo_buckets already set — left as-is.")
            return
        merged[program_name] = desired
        if not apply:
            self.stdout.write(
                self.style.WARNING("  DRY-RUN — would set checkin_photo_buckets")
            )
            return
        tenant.checkin_photo_buckets = merged
        tenant.save(update_fields=["checkin_photo_buckets", "updated_at"])
        self.stdout.write(self.style.SUCCESS("  checkin_photo_buckets set."))

    def _pin_event_type(self, tenant, event_type, apply: bool) -> None:
        if event_type is None or not getattr(event_type, "id", None):
            return
        from events.models import EventType

        current_pin_id = getattr(tenant, "checkin_event_type_id", None)
        if current_pin_id is None:
            if apply:
                tenant.checkin_event_type = event_type
                tenant.save(update_fields=["checkin_event_type", "updated_at"])
                if not event_type.is_default:
                    EventType.objects.filter(
                        tenant_id=tenant.id, is_default=True
                    ).exclude(pk=event_type.pk).update(is_default=False)
                    event_type.is_default = True
                    event_type.save(update_fields=["is_default"])
                self.stdout.write(
                    self.style.SUCCESS(
                        f"\nPinned checkin_event_type={event_type.name!r} "
                        f"(id {event_type.id})"
                    )
                )
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f"\nDRY-RUN — would pin checkin_event_type="
                        f"{event_type.name!r} (id {event_type.id})"
                    )
                )
        else:
            self.stdout.write(
                f"\ncheckin_event_type already set (id {current_pin_id}) — kept."
            )

        if apply:
            existing_ids = list(
                tenant.checkin_event_types.filter(tenant_id=tenant.id).values_list(
                    "id", flat=True
                )
            )
            if event_type.id not in existing_ids:
                tenant.checkin_event_types.add(event_type)

    def _location_mode(self, tenant, apply: bool) -> None:
        from tenants.models import Tenant

        wanted = Tenant.CHECKIN_LOCATION_ADDRESS
        current = (getattr(tenant, "checkin_location_mode", "") or "").strip()
        self.stdout.write(f"\nLocation mode: {current!r}")
        if current == wanted:
            return
        if not apply:
            self.stdout.write(
                self.style.WARNING(f"DRY-RUN — would set location mode to {wanted!r}")
            )
            return
        tenant.checkin_location_mode = wanted
        tenant.save(update_fields=["checkin_location_mode", "updated_at"])
        self.stdout.write(self.style.SUCCESS(f"Location mode set to {wanted!r}"))

    def _checkin_code(self, tenant, apply: bool, prefix: str = "") -> None:
        base = (
            getattr(settings, "PUBLIC_CHECKIN_BASE_URL", "")
            or "https://client.igniteproductions.co"
        ).rstrip("/")
        slug = (tenant.request_url_name or tenant.slug or TENANT_SLUG).strip()

        self.stdout.write("\n" + "=" * 68)
        existing = (getattr(tenant, "checkin_code", "") or "").strip()
        if existing:
            self.stdout.write(
                f"Check-in code already set: {existing}\n"
                f"  Check-in: {base}/checkin/{existing}\n"
                f"  Requests: {spark_form_url(slug)}\n"
                "  (left as-is — rotating it would break every copy already shared)"
            )
            return

        cleaned_prefix = (prefix or CODE_PREFIX.rstrip("-")).strip().rstrip("-")
        if not apply:
            self.stdout.write(
                self.style.WARNING(
                    f"DRY-RUN — would mint {cleaned_prefix.upper()}-XXXXXX\n"
                    f"  Check-in: {base}/checkin/{cleaned_prefix.upper()}-XXXXXX\n"
                    f"  Requests: {spark_form_url(slug)}"
                )
            )
            return

        code, _minted = ensure_checkin_code(
            tenant, prefix=cleaned_prefix, name=TENANT_NAME, slug=TENANT_SLUG
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Check-in code set: {code}\n"
                f"  Check-in: {checkin_url(code)}\n"
                f"  Requests: {spark_form_url(slug)}"
            )
        )

    def _team_recap_code(self, tenant, apply: bool, prefix: str = "") -> None:
        base = (
            getattr(settings, "PUBLIC_CHECKIN_BASE_URL", "")
            or "https://client.igniteproductions.co"
        ).rstrip("/")
        existing = (getattr(tenant, "checkin_team_code", "") or "").strip()
        if existing:
            changed = []
            if apply and not (getattr(tenant, "checkin_team_label", "") or "").strip():
                tenant.checkin_team_label = TEAM_RECAP_LABEL
                changed.append("checkin_team_label")
            if apply and not (getattr(tenant, "checkin_team_title", "") or "").strip():
                tenant.checkin_team_title = TEAM_RECAP_TITLE
                changed.append("checkin_team_title")
            if changed:
                tenant.save(update_fields=[*changed, "updated_at"])
            self.stdout.write(
                f"Recap-only code already set: {existing}\n"
                f"  Link: {base}/checkin/{existing}\n"
                "  (no clock, counts in totals — left as-is)"
            )
            return

        cleaned = clean_code_prefix(
            prefix or CODE_PREFIX.rstrip("-"), name=TENANT_NAME, slug=TENANT_SLUG
        )
        if not apply:
            self.stdout.write(
                self.style.WARNING(
                    f"DRY-RUN — would mint recap-only code {cleaned}-XXXXXX "
                    "(no clock, counts in totals)\n"
                    f"  Recap walk-up: {base}/checkin/{cleaned}-XXXXXX"
                )
            )
            return

        code = mint_checkin_code(cleaned)
        tenant.checkin_team_code = code
        if not (getattr(tenant, "checkin_team_label", "") or "").strip():
            tenant.checkin_team_label = TEAM_RECAP_LABEL
        if not (getattr(tenant, "checkin_team_title", "") or "").strip():
            tenant.checkin_team_title = TEAM_RECAP_TITLE
        tenant.save(
            update_fields=[
                "checkin_team_code",
                "checkin_team_label",
                "checkin_team_title",
                "updated_at",
            ]
        )
        self.stdout.write(
            self.style.SUCCESS(
                f"Recap-only code set: {code}\n"
                f"  Recap walk-up (no clock): {checkin_url(code)}"
            )
        )
