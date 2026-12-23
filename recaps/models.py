from uuid6 import uuid7
from django.db import models
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from ambassadors.models import FileType, Ambassador
from events.models import (
    Event,
    EventType,
    FieldMarketingEvent,
    Location,
    Product,
    Retailer,
    State,
    TimeZone,
)
from tenants.models import Tenant
from jobs.models import Job


class FileRecapCategory(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100, null=False)

    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, related_name="file_recap_categories"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="file_recap_categories_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="file_recap_categories_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class Recap(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)
    # Persisted typo — do not rename the column. ``submitted_at`` is the
    # Python / GraphQL alias so callers can use the correct spelling
    # without breaking existing writes to ``submited_at``.
    submited_at = models.DateTimeField(null=True)
    total_engagements = models.IntegerField(null=True)
    products_sold = models.IntegerField(null=True)
    total_earnings = models.DecimalField(max_digits=10, decimal_places=4, null=True)
    total_cans_sold = models.IntegerField(null=True)
    total_packs_sold = models.IntegerField(null=True)
    filling_for_ambassador = models.BooleanField(default=False)
    late = models.BooleanField(default=False)
    incomplete = models.BooleanField(default=False)
    account_spend_amount = models.DecimalField(
        max_digits=10, decimal_places=4, null=True
    )
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recaps_approved_by",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    # Set when ops copies/emails the /r/:token link. Pipeline "Shared"
    # is derived from this — not a new status enum.
    shared_at = models.DateTimeField(null=True, blank=True)
    # Ops parks a submission that should not go to the client (keep
    # proof, leave Needs review). Orthogonal to ``approved`` —
    # client-facing surfaces require approved AND archived_at IS NULL.
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recaps_archived_by",
    )
    archive_reason = models.TextField(blank=True, default="")
    # Client leave-behind sign-off (Looks good / Need more photos).
    client_signoff_status = models.CharField(max_length=32, blank=True, default="")
    client_signoff_comment = models.TextField(blank=True, default="")
    client_signoff_at = models.DateTimeField(null=True, blank=True)
    # Set when client/RMM "recap is ready" mail is sent, or when we
    # internally mark it sent without SMTP (Girl Beer: do not email).
    client_notified_at = models.DateTimeField(null=True, blank=True)
    traffic_description = models.CharField(max_length=255, null=True)
    competitive_presence = models.CharField(max_length=255, null=True)

    timezone = models.ForeignKey(
        TimeZone,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    event = models.ForeignKey(
        Event, on_delete=models.RESTRICT, null=False, related_name="recaps"
    )

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    # Free-text BA name for reconciliation cases where the person who
    # actually worked the shift isn't in Spark yet (sub-contractors,
    # one-off helpers, BAs not yet onboarded). When `ambassador` is null
    # and this is set, the UI surfaces the typed name with an
    # "(external)" badge so credit / reconciliation is visible without
    # polluting the Ambassador table with stub User accounts.
    # Set together with ambassador=null; if both are set the FK wins on
    # display (a real Spark BA takes precedence).
    external_ba_name = models.CharField(max_length=255, null=True, blank=True)

    job = models.ForeignKey(
        Job,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    retailer = models.ForeignKey(
        Retailer,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    location = models.ForeignKey(
        Location,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    state = models.ForeignKey(
        State,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="recaps_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recaps_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # Legacy "Your recaps" list (recaps/queries.py
            # `RecapQueriesService`): rows are scoped by tenant *through* the
            # event (`event__tenant_id=…` — Recap has no direct tenant FK) and
            # always ordered by `-created_at` (the service `ordering`). The
            # tenant scope + date range is served by the Event(tenant, date)
            # index on the joined side; this index on created_at backs the
            # ORDER BY so the final sort is an index scan rather than a
            # filesort over the (capped, up to 2000-row) result set.
            models.Index(fields=["-created_at"], name="rc_recap_created_idx"),
            models.Index(
                fields=["approved", "archived_at", "-created_at"],
                name="rc_recap_app_arch_crt_idx",
            ),
            models.Index(fields=["submited_at"], name="rc_recap_submited_idx"),
            models.Index(fields=["shared_at"], name="rc_recap_shared_idx"),
            models.Index(
                fields=["event", "approved", "archived_at"],
                name="rc_recap_ev_app_arch_idx",
            ),
        ]

    @property
    def submitted_at(self):
        """Correct-spelling alias for the persisted ``submited_at`` column."""
        return self.submited_at

    @submitted_at.setter
    def submitted_at(self, value):
        self.submited_at = value


class RecapFile(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=True)
    file = models.FileField(upload_to="recap_files/", max_length=1024, null=True)
    approved = models.BooleanField(default=False)
    # SHA-256 of the stored bytes, when the uploader sent one. Empty for
    # older files. Used only to flag the same photo on another recap.
    content_sha256 = models.CharField(max_length=64, blank=True, default="", db_index=True)

    recap = models.ForeignKey(
        Recap,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recap_files",
    )

    file_type = models.ForeignKey(
        FileType,
        on_delete=models.RESTRICT,
        null=False,
        related_name="recap_files",
    )

    file_recap_category = models.ForeignKey(
        FileRecapCategory,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recap_files",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="recap_files_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recap_files_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["recap"],
                condition=Q(file__isnull=False) & ~Q(file=""),
                name="rc_rfile_r_nonempty_idx",
            ),
        ]


class ConsumerEngagements(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    total_consumer = models.IntegerField(null=True)
    first_time_consumers = models.IntegerField(null=True)
    brand_aware_consumers = models.IntegerField(null=True)
    willing_to_purchase_consumers = models.IntegerField(null=True)
    not_willing_consumers = models.IntegerField(null=True)

    recap = models.ForeignKey(
        Recap,
        on_delete=models.RESTRICT,
        null=False,
        related_name="consumer_engagements",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="consumer_engagements_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="consumer_engagements_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class ProductSamples(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    product = models.ForeignKey(
        Product, on_delete=models.RESTRICT, null=False, related_name="product_samples"
    )
    recap = models.ForeignKey(
        Recap, on_delete=models.RESTRICT, null=False, related_name="product_samples"
    )
    quantity = models.IntegerField(null=False)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="product_samples_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="product_samples_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class TypeOfGood(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.CharField(max_length=100, null=False)

    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, related_name="type_of_goods"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="type_of_goods_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="type_of_goods_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class SalesPerformance(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    price = models.DecimalField(max_digits=10, decimal_places=4)

    product = models.ForeignKey(
        Product, on_delete=models.RESTRICT, null=False, related_name="sales_performance"
    )
    recap = models.ForeignKey(
        Recap, on_delete=models.RESTRICT, null=False, related_name="sales_performance"
    )
    type_of_good = models.ForeignKey(
        TypeOfGood,
        on_delete=models.RESTRICT,
        null=False,
        related_name="sales_performance",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="sales_performance_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="sales_performance_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class ConsumerFeedback(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    demographics = models.TextField(null=True)
    feedback = models.TextField(null=True)
    quotes = models.TextField(null=True)
    positive_stories = models.TextField(null=True)
    reasons_to_decline = models.TextField(null=True)

    recap = models.ForeignKey(
        Recap, on_delete=models.RESTRICT, null=False, related_name="consumer_feedback"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="consumer_feedback_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="consumer_feedback_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class AccountFeedback(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    do_differently_feedback = models.TextField(null=True)
    feedback = models.TextField(null=True)
    corpo_card = models.TextField(null=True)
    was_corpo_card_used = models.BooleanField(default=False)

    recap = models.ForeignKey(
        Recap, on_delete=models.RESTRICT, null=False, related_name="account_feedback"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="account_feedback_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="account_feedback_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


# Custom Recaps
class CustomRecapTemplate(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)
    product_samples = models.BooleanField(default=False)
    sales_performance = models.BooleanField(default=False)
    layout = models.JSONField(default=dict, blank=True)

    event_type = models.ForeignKey(
        EventType,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_template",
    )

    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_template",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_template_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_template_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CustomRecap(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)
    submitted_at = models.DateTimeField(null=True)
    total_engagements = models.IntegerField(null=True)
    filling_for_ambassador = models.BooleanField(default=False)
    late = models.BooleanField(default=False)
    incomplete = models.BooleanField(default=False)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="custom_recaps_approved_by",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    shared_at = models.DateTimeField(null=True, blank=True)
    # Ops parks a submission that should not go to the client (keep
    # proof, leave Needs review). Orthogonal to ``approved`` —
    # client-facing surfaces require approved AND archived_at IS NULL.
    archived_at = models.DateTimeField(null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="custom_recaps_archived_by",
    )
    archive_reason = models.TextField(blank=True, default="")
    client_signoff_status = models.CharField(max_length=32, blank=True, default="")
    client_signoff_comment = models.TextField(blank=True, default="")
    client_signoff_at = models.DateTimeField(null=True, blank=True)
    # Set when client/RMM "recap is ready" mail is sent, or when we
    # internally mark it sent without SMTP (Girl Beer: do not email).
    client_notified_at = models.DateTimeField(null=True, blank=True)
    used_corpo_card = models.BooleanField(default=False)

    # Submit-time data-quality guard: non-empty when this recap's parsed
    # KPIs are implausible (conversion >100%, absurd consumer/unit counts).
    # Stamped on create by the guard in recaps.mutations (which reuses the
    # sacred report_service matcher + implausibility_reasons), so a
    # fat-fingered number surfaces the moment it's filed instead of a week
    # later in the audit — and stays visible for a human to correct.
    data_quality_flags = models.TextField(blank=True, default="")

    # Check-in finalize (DQ + ready-for-review + crew mail). The recap row
    # commits before finalize runs; these fields make silent post-submit
    # gaps visible and let Cloud Tasks retry failed finalize.
    finalize_status = models.CharField(max_length=16, blank=True, default="")
    finalize_error = models.TextField(blank=True, default="")
    finalize_attempted_at = models.DateTimeField(null=True, blank=True)

    timezone = models.ForeignKey(
        TimeZone,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    event = models.ForeignKey(
        Event, on_delete=models.RESTRICT, null=False, related_name="custom_recap"
    )

    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    # Free-text BA name for reconciliation cases where the person who
    # actually worked the shift isn't in Spark yet (sub-contractors,
    # one-off helpers, BAs not yet onboarded). When `ambassador` is null
    # and this is set, the UI surfaces the typed name with an
    # "(external)" badge so credit / reconciliation is visible without
    # polluting the Ambassador table with stub User accounts.
    # Set together with ambassador=null; if both are set the FK wins on
    # display (a real Spark BA takes precedence). Mirrors Recap.external_ba_name.
    external_ba_name = models.CharField(max_length=255, null=True, blank=True)

    # True only when filed through Tenant.checkin_recap_code (the 3rd-party
    # / external agency link). Distinct from external_ba_name — a write-in
    # BA who isn't in Spark yet. BA walk-up recaps via checkin_code stay
    # False so Spark can badge agency filings without confusing the two.
    is_third_party = models.BooleanField(default=False)
    # Kept out of every cross-recap aggregate (Insights, dashboards, list
    # totals, campaign/summary rollups) while the recap itself stays listed,
    # approvable, and shareable with its own numbers. Stamped on submit when
    # the tenant's 3rd-party link has checkin_recap_excludes_aggregates.
    exclude_from_aggregates = models.BooleanField(default=False, db_index=True)
    # Who filed it, when that isn't a Spark BA on the clock: copied from
    # Tenant.checkin_team_label on submit through checkin_team_code
    # ("Submitted by Torch team"). Display only — never filters a total.
    source_label = models.CharField(max_length=80, blank=True, default="")

    # Typed store from the 3rd-party agency link (free-text, not a picker).
    # store_mapping_status is "" for normal recaps, "unmatched" until an
    # admin confirms a maybe-match / chain, then "mapped".
    typed_store_name = models.CharField(max_length=255, blank=True, default="")
    typed_store_address = models.TextField(blank=True, default="")
    store_mapping_status = models.CharField(max_length=16, blank=True, default="")
    store_suggestions = models.JSONField(blank=True, default=list)

    job = models.ForeignKey(
        Job,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    retailer = models.ForeignKey(
        Retailer,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    location = models.ForeignKey(
        Location,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    state = models.ForeignKey(
        State,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap",
    )

    # Store number of the retailer this recap was filed at ("614" for
    # "H-E-B #614"), when one is known. Filled by the recap location
    # normalizer (recaps.recap_location); blank means unknown.
    store_number = models.CharField(max_length=16, blank=True, default="")
    # What the recap location normalizer wrote on this recap, field by field:
    # value, source, confidence and the value before. A retailer / city /
    # state that is NOT listed here was set by someone else (staff, an
    # import), and the normalizer never overwrites it.
    location_fill = models.JSONField(blank=True, default=dict)
    # What the web check-in's answer check found when this recap was filed
    # (recaps.recap_precheck.record_submit_checks): each contradiction, its
    # severity, and whether the ambassador confirmed it as correct. Empty
    # for recaps filed any other way. Reviewers read it beside Approve.
    # Nullable so a revision that predates the column can still insert
    # recaps while a deploy rolls over.
    submit_checks = models.JSONField(blank=True, null=True, default=dict)
    # Structured field intelligence extracted on submit (stockout_risk,
    # reorder_opportunity, manager_contact, competitor_promo). Nullable so
    # rolling deploys before/during migration remain safe.
    store_signals = models.JSONField(blank=True, null=True, default=None)

    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, null=False, related_name="custom_recap"
    )

    custom_recap_template = models.ForeignKey(
        CustomRecapTemplate,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap",
    )

    # Multi-brand activation. Every recap of one co-activation (the host
    # brand's recap and one slice per co-brand, each on its own tenant and
    # event) shares ``co_activation_key``; slices point at the host recap.
    # Slices are reviewed through the host recap — approving it approves
    # every slice — so they never show in Needs review on their own.
    co_activation_key = models.UUIDField(null=True, blank=True, db_index=True)
    co_activation_parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="co_activation_slices",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            # Custom "Your recaps" list (recaps/queries.py
            # `CustomRecapQueriesService`): unlike legacy Recap, CustomRecap
            # has a *direct* tenant FK and the list filters on it
            # (`tenant_id=…`) then orders by `-created_at`. A composite on
            # (tenant, -created_at) satisfies the tenant equality and the
            # ORDER BY from a single index — the leading tenant column narrows
            # to the client's rows and created_at gives the sort for free.
            models.Index(
                fields=["tenant", "-created_at"],
                name="rc_customrecap_t_created_idx",
            ),
            models.Index(
                fields=["tenant", "approved", "archived_at", "-created_at"],
                name="rc_crecap_t_app_arch_crt_idx",
            ),
            models.Index(
                fields=["tenant", "submitted_at"],
                name="rc_crecap_t_submitted_idx",
            ),
            models.Index(
                fields=["tenant", "shared_at"],
                name="rc_crecap_t_shared_idx",
            ),
        ]


class CustomRecapFieldType(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_field_type_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_field_type_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class RecapSection(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)
    # Display order within a template (ascending). Ties broken by id, so
    # legacy rows (all default 0) keep their historical creation order.
    order = models.IntegerField(default=0)

    tenant = models.ForeignKey(
        Tenant, on_delete=models.RESTRICT, null=False, related_name="recap_section"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="recap_section_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="recap_section_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CustomField(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=False)
    required = models.BooleanField(default=False)
    # Display order within a section (ascending). Ties broken by id, so
    # legacy rows (all default 0) keep their historical creation order.
    order = models.IntegerField(default=0)
    # Allowed choices for "select" / "multiselect" field types — the admin-
    # defined fixed list of options (e.g. ["Detroit", "Grand Rapids"]). Empty
    # for every other field type. The submitted answer lands in
    # CustomFieldValue.value: a single option string for "select", or a JSON
    # array of option strings for "multiselect".
    options = models.JSONField(default=list, blank=True)
    # BA-facing example / quality-bar copy shown as the input placeholder.
    # Labels stay as the question; this never becomes the submitted value.
    placeholder = models.TextField(blank=True, default="")

    custom_recap_template = models.ForeignKey(
        CustomRecapTemplate,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field",
    )

    custom_field_type = models.ForeignKey(
        CustomRecapFieldType,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field",
    )

    recap_section = models.ForeignKey(
        RecapSection,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_field_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CustomRecapSalePerformance(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    price = models.DecimalField(max_digits=10, decimal_places=4)

    product = models.ForeignKey(
        Product,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_sale_performance",
    )
    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_sale_performance",
    )
    type_of_good = models.ForeignKey(
        TypeOfGood,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_sale_performance",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_sale_performance_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_sales_performance_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CustomRecapProductSample(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)

    product = models.ForeignKey(
        Product,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_product_sample",
    )

    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_product_sample",
    )

    quantity = models.IntegerField(null=False)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_product_sample_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_product_sample_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class CustomFieldValue(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    value = models.TextField(null=False)

    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field_value",
    )

    custom_field = models.ForeignKey(
        CustomField,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field_value",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_field_value_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_field_value_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["custom_recap", "custom_field"],
                name="rc_cfv_cr_cf_idx",
            ),
            models.Index(
                fields=["custom_recap"],
                condition=~Q(value=""),
                name="rc_cfv_cr_nonempty_idx",
            ),
        ]


class CustomRecapFile(models.Model):
    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    name = models.TextField(null=True)
    url = models.FileField(upload_to="recap_files/", max_length=1024, null=True)
    approved = models.BooleanField(default=False)
    # SHA-256 of the stored bytes, when the uploader sent one. Empty for
    # older files. Used only to flag the same photo on another recap.
    content_sha256 = models.CharField(max_length=64, blank=True, default="", db_index=True)

    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_files",
    )

    file_type = models.ForeignKey(
        FileType,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_files",
    )

    file_recap_category = models.ForeignKey(
        FileRecapCategory,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_files",
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=False,
        related_name="custom_recap_files_created_by",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.RESTRICT,
        null=True,
        related_name="custom_recap_files_updated_by",
    )

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["custom_recap"],
                condition=Q(url__isnull=False) & ~Q(url=""),
                name="rc_crfile_cr_nonempty_idx",
            ),
        ]


class RecapQualitySnapshot(models.Model):
    """Cached AI feedback-quality verdict for ONE recap (legacy or custom).

    The recap-quality read (:func:`recaps.recap_quality.recap_quality_flags`) is
    deterministic at its core, but it can ALSO ask OpenAI whether the recap's
    free-text feedback is thin / vague / low-effort. Because that costs an AI
    call, the verdict is cached here — the AI-backed sibling of
    :class:`tenants.models.TenantSentimentSnapshot`, but per-recap rather than
    per-tenant, so steady-state spend is ~one call per recap regardless of how
    often the quality flags are read.

    A recap is identified by ``(recap_id, is_custom)`` rather than a ForeignKey
    because the two recap shapes — legacy :class:`Recap` and
    :class:`CustomRecap` — are SEPARATE tables with independent id spaces, so a
    single FK can't reference both. ``is_custom`` is the discriminator (False ->
    legacy ``Recap.id``, True -> ``CustomRecap.id``); the pair is unique.

    ``low_quality`` is the model's verdict (True when the feedback is judged
    thin); ``label`` is the short human reason rebuilt into the flag on a cache
    hit. The NEGATIVE verdict is stored too (``low_quality=False`` with an empty
    label) so a "feedback is fine" recap isn't re-asked on every read.
    """

    id = models.BigAutoField(primary_key=True)
    # The recap's pk in its own table; paired with ``is_custom`` to disambiguate
    # the legacy vs custom id spaces.
    recap_id = models.BigIntegerField()
    is_custom = models.BooleanField(default=False)
    low_quality = models.BooleanField(default=False)
    label = models.TextField(blank=True, default="")
    generated_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["recap_id", "is_custom"],
                name="rc_recap_quality_snapshot_uniq",
            )
        ]

    def __str__(self) -> str:
        shape = "custom" if self.is_custom else "legacy"
        return (
            f"Quality snapshot ({shape}) for recap {self.recap_id} "
            f"@ {self.generated_at}"
        )


class RecapAiReview(models.Model):
    """Per-recap AI notes for ops review. Never replaces the BA's text.

    One row per ``(recap_id, is_custom)`` — the same discriminator as
    :class:`RecapQualitySnapshot`, because legacy :class:`Recap` and
    :class:`CustomRecap` do not share an id space.

    ``feedback_extract`` is structured tags pulled from the verbatim
    consumer-feedback / notes already on the recap (themes, competitor
    products, objections, purchase intent, quotes). It stays null when
    the notes are too short or nothing in them survived a verbatim check.
    The original feedback fields are never rewritten.

    ``summary`` caches the reviewer blurb (what happened + one follow-up
    question) so reopening the recap does not call the model again.
    ``looks_off`` is not stored here — rule checks are read live.
    """

    id = models.BigAutoField(primary_key=True)
    recap_id = models.BigIntegerField()
    is_custom = models.BooleanField(default=False)
    feedback_extract = models.JSONField(null=True, blank=True)
    feedback_source_hash = models.CharField(max_length=64, blank=True, default="")
    extracted_at = models.DateTimeField(null=True, blank=True)
    summary = models.JSONField(null=True, blank=True)
    summarized_at = models.DateTimeField(null=True, blank=True)
    # One-line "why this was flagged, look here first" for the reviewer
    # (:mod:`recaps.flag_explanation`). ``flag_explanation_hash`` is the hash
    # of the flag codes and numbers the line was written from, so the line
    # is rebuilt only when the flags change — never on a plain page load.
    flag_explanation = models.JSONField(null=True, blank=True)
    flag_explanation_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["recap_id", "is_custom"],
                name="rc_recap_ai_review_uniq",
            )
        ]

    def __str__(self) -> str:
        shape = "custom" if self.is_custom else "legacy"
        return f"AI review ({shape}) for recap {self.recap_id}"


class PlanRecapLink(models.Model):
    """A filed recap counted toward one field-marketing plan.

    Stores which of the recap's metrics count (``metric_keys``), never the
    numbers: plan results re-read the recap, so they always match it. A
    recap sits on at most one plan; a plan can hold many recaps (one per BA).
    """

    id = models.BigAutoField(primary_key=True)
    plan = models.ForeignKey(
        FieldMarketingEvent, on_delete=models.CASCADE, related_name="recap_links"
    )
    recap = models.OneToOneField(
        Recap,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="plan_link",
    )
    custom_recap = models.OneToOneField(
        CustomRecap,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="plan_link",
    )
    metric_keys = models.JSONField(default=list, blank=True)
    # True when approval attached it from the plan's booked request.
    auto = models.BooleanField(default=False)
    attached_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="plan_recap_links",
    )
    attached_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(recap__isnull=False, custom_recap__isnull=True)
                    | models.Q(recap__isnull=True, custom_recap__isnull=False)
                ),
                name="rc_plan_link_one_recap",
            ),
        ]


class RecapComment(models.Model):
    """Client comment/question thread on a shared recap (/r/:token).

    Append-only; a comment never edits the recap. Exactly one of
    ``recap`` / ``custom_recap`` is set.
    """

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    recap = models.ForeignKey(
        Recap, on_delete=models.CASCADE, null=True, blank=True, related_name="comments"
    )
    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="comments",
    )
    author_name = models.CharField(max_length=120, blank=True, default="")
    author_email = models.CharField(max_length=254, blank=True, default="")
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(recap__isnull=False, custom_recap__isnull=True)
                    | models.Q(recap__isnull=True, custom_recap__isnull=False)
                ),
                name="recap_comment_one_recap",
            ),
        ]


class RecapMetricEdit(models.Model):
    """One field-level correction Ignite staff made to a submitted recap.

    Rows are append-only. The earliest row per ``field_key`` holds the BA's
    original value in ``old_value``; every Save shares one ``batch``.
    """

    id = models.BigAutoField(primary_key=True)
    custom_recap = models.ForeignKey(
        CustomRecap,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="metric_edits",
    )
    recap = models.ForeignKey(
        Recap,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="metric_edits",
    )
    batch = models.UUIDField(default=uuid7, db_index=True)
    field_key = models.CharField(max_length=255)
    field_label = models.CharField(max_length=255)
    old_value = models.TextField(null=True, blank=True)
    new_value = models.TextField(null=True, blank=True)
    reason = models.TextField(blank=True, default="")
    edited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_metric_edits",
    )
    edited_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-edited_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(recap__isnull=False, custom_recap__isnull=True)
                    | models.Q(recap__isnull=True, custom_recap__isnull=False)
                ),
                name="rc_metric_edit_one_recap",
            ),
        ]


class ReceiptReading(models.Model):
    """What Spark read off one receipt photo (see ``recaps.receipt_reader``).

    One row per receipt image, written once by the background reader. Holds
    only the printed total, merchant, store number, date and money lines —
    never card details. A photo that could not be read confidently is kept
    as ``unreadable`` so it is not retried forever and the review check can
    say so.
    """

    STATUS_READ = "read"
    STATUS_UNREADABLE = "unreadable"
    # Queued: the recap was submitted / approved and this photo is waiting
    # for the background reader.
    STATUS_PENDING = "pending"
    # The download or the model call failed; retried a few times.
    STATUS_FAILED = "failed"
    # The model looked and said this photo is not a receipt.
    STATUS_NOT_A_RECEIPT = "not_a_receipt"

    id = models.BigAutoField(primary_key=True)
    custom_recap_file = models.OneToOneField(
        "CustomRecapFile",
        on_delete=models.CASCADE,
        related_name="receipt_reading",
    )
    status = models.CharField(max_length=16, default=STATUS_UNREADABLE, db_index=True)
    total = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    merchant = models.CharField(max_length=120, blank=True, default="")
    # ISO date printed on the receipt, when legible; free of timezone.
    receipt_date = models.CharField(max_length=10, blank=True, default="")
    # Store number printed on the receipt (digits only), "" when none. Lets a
    # card statement line like "H-E-B #614" be matched to this receipt.
    store_number = models.CharField(max_length=8, blank=True, default="")
    # Each money line as a signed decimal string (refunds negative); sums to
    # ``total``. A card-activity screenshot can carry several charges.
    charges = models.JSONField(default=list, blank=True)
    # Which reader wrote the row; 1 = total/merchant/date only.
    reader_version = models.PositiveSmallIntegerField(default=1)
    read_at = models.DateTimeField(auto_now=True)

    # ── Reader v3: the whole ticket, for spend and fraud checks ──────────
    # Printed store address, when legible.
    address = models.CharField(max_length=200, blank=True, default="")
    city = models.CharField(max_length=80, blank=True, default="")
    state_code = models.CharField(max_length=2, blank=True, default="")
    ticket_number = models.CharField(max_length=32, blank=True, default="")
    register = models.CharField(max_length=16, blank=True, default="")
    # Wall-clock time printed on the receipt ("14:07"), no timezone.
    purchase_time = models.CharField(max_length=5, blank=True, default="")
    # [{"name", "qty", "unitPrice", "amount", "isBrand"}] — purchased items
    # only; fees and tax are kept apart below.
    line_items = models.JSONField(default=list, blank=True)
    subtotal = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    fees = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    tax = models.DecimalField(max_digits=9, decimal_places=2, null=True, blank=True)
    # Last four digits of the card, when printed. NEVER more than four.
    card_last4 = models.CharField(max_length=4, blank=True, default="")
    # 0..1: the model's own confidence, lowered when the arithmetic fails.
    confidence = models.FloatField(null=True, blank=True)
    # Lines + fees + tax == total (within 2 cents). Null when not checkable.
    arithmetic_ok = models.BooleanField(null=True, blank=True)
    arithmetic_note = models.CharField(max_length=200, blank=True, default="")
    # The model's answer as returned (card-number-like digit runs scrubbed).
    raw = models.JSONField(default=dict, blank=True)
    model = models.CharField(max_length=64, blank=True, default="")
    input_tokens = models.PositiveIntegerField(null=True, blank=True)
    output_tokens = models.PositiveIntegerField(null=True, blank=True)
    # When the model was last called for this photo; the daily cost cap
    # counts these.
    model_called_at = models.DateTimeField(null=True, blank=True, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    error = models.CharField(max_length=200, blank=True, default="")
    # Duplicate-receipt keys (sha256 hex). ``fingerprint`` = store number +
    # ticket + date + total; ``ticket_key`` = store number + ticket + date;
    # ``loose_key`` = ticket + date + total (catches an edited store header).
    fingerprint = models.CharField(max_length=64, blank=True, default="", db_index=True)
    ticket_key = models.CharField(max_length=64, blank=True, default="", db_index=True)
    loose_key = models.CharField(max_length=64, blank=True, default="", db_index=True)
    # 64-bit difference hash of the photo, to spot a re-saved copy.
    image_dhash = models.CharField(max_length=16, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"file {self.custom_recap_file_id}: {self.status} {self.total}"


class RecapFlag(models.Model):
    """A fraud / quality flag on one custom recap. STAFF ONLY.

    Written by ``recaps.receipt_flags`` from facts already stored (receipt
    readings, photo hashes, clock punches, who filed the recap and when).
    Never shown to brand users, never in brand emails, the AI connector or
    brand chat. One row per (recap, kind, dedupe_key); a human resolves it
    with a note. A flag whose condition stops holding is closed by the
    checker with ``resolved_by`` empty, and reopened if it comes back.
    Nothing here edits, approves or rejects the recap.
    """

    KIND_DUPLICATE_RECEIPT = "duplicate_receipt"
    KIND_STORE_MISMATCH = "store_mismatch"
    KIND_SHORT_CLOCK = "short_clock"
    KIND_LATE_STAFF_FILING = "late_staff_filing"
    KIND_DUPLICATE_PHOTO = "duplicate_photo"
    KIND_RECEIPT_MATH = "receipt_math"
    KIND_MULTIPLE_RECEIPTS = "multiple_receipts"
    KIND_CHOICES = [
        (KIND_DUPLICATE_RECEIPT, "Duplicate receipt"),
        (KIND_STORE_MISMATCH, "Receipt from another store"),
        (KIND_SHORT_CLOCK, "Very short clock-in"),
        (KIND_LATE_STAFF_FILING, "Filed late by staff"),
        (KIND_DUPLICATE_PHOTO, "Duplicate photo"),
        (KIND_RECEIPT_MATH, "Receipt doesn't add up"),
        (KIND_MULTIPLE_RECEIPTS, "Several receipts in one photo"),
    ]
    SEVERITY_HIGH = "high"
    SEVERITY_MEDIUM = "medium"
    SEVERITY_LOW = "low"
    SEVERITY_CHOICES = [
        (SEVERITY_HIGH, "High"),
        (SEVERITY_MEDIUM, "Medium"),
        (SEVERITY_LOW, "Low"),
    ]
    AUTO_CLEARED_NOTE = "No longer applies (cleared automatically)."

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="recap_flags"
    )
    custom_recap = models.ForeignKey(
        CustomRecap, on_delete=models.CASCADE, related_name="staff_flags"
    )
    kind = models.CharField(max_length=32, choices=KIND_CHOICES)
    severity = models.CharField(max_length=8, choices=SEVERITY_CHOICES)
    explanation = models.TextField()
    # Machine detail: the other recap (id/uuid/name), store numbers, reading
    # and file ids — what the UI links to.
    details = models.JSONField(default=dict, blank=True)
    # Separates two flags of one kind on one recap (e.g. two different
    # duplicated receipts). "" when the kind can only happen once.
    dedupe_key = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_flags_resolved",
    )
    resolution_note = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["custom_recap", "kind", "dedupe_key"],
                name="recap_flag_recap_kind_key_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["tenant", "-created_at"], name="recap_flag_tenant_idx"
            ),
            models.Index(
                fields=["kind", "resolved_at"], name="recap_flag_kind_open_idx"
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"recap {self.custom_recap_id}: {self.kind} ({self.severity})"


class CheckinFieldIssue(models.Model):
    """Something that went wrong for an ambassador on the web check-in,
    reported by their phone (see ``events.checkin_views``).

    The check-in page works around most failures on its own (queues, retries)
    — which also meant staff never heard about them. This is a small,
    append-only record so a lead can see "photo uploads are failing at this
    store today" instead of finding out from a missing recap. No personal
    data: a kind, a short detail and where it happened.
    """

    KINDS = (
        "photo_upload_failed",
        "gps_denied",
        "gps_timeout",
        "request_timeout",
        "punch_not_saved",
        "storage_unavailable",
        "recap_submit_failed",
        # BA hit the >0.5 mi distance confirmation prompt on clock-in (409).
        "geofence_prompt",
        # The check-in page hit an error it could not render past and showed
        # its "your recap is saved on this phone" screen instead of a blank one.
        "page_crashed",
        # Not a failure: the ambassador pressed Clock in / Clock out. Kept so
        # an attempt that never lands still leaves a trace (detail carries
        # "clock in <tapped-at>"). Left out of the issue summary.
        "punch_tapped",
        # Not a failure: the ambassador self-reported hours or flagged a wrong
        # store for ops follow-up.
        "hours_reported",
        "wrong_store_flagged",
    )
    # Kinds that record activity, not a problem.
    NON_ISSUE_KINDS = ("punch_tapped", "hours_reported", "wrong_store_flagged")

    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    kind = models.CharField(max_length=40, db_index=True)
    detail = models.CharField(max_length=200, blank=True, default="")
    code = models.CharField(max_length=64, blank=True, default="")
    tenant = models.ForeignKey(
        "tenants.Tenant",
        on_delete=models.CASCADE,
        null=True,
        related_name="checkin_field_issues",
    )
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.SET_NULL,
        null=True,
        related_name="checkin_field_issues",
    )

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"{self.kind} tenant={self.tenant_id} event={self.event_id}"


class CheckinRecapSubmission(models.Model):
    """One web check-in recap submit, keyed by the phone's idempotency key.

    The check-in page queues a recap and retries it when a response is lost
    (one bar of LTE, Cloud Run 502, the tab killed mid-request). For a recap
    that updates the BA's one recap on the event a retry is harmless, but a
    "file another" / recap-only filing creates a NEW recap every time, so a
    retried submit whose first answer never reached the phone filed it
    twice. This row is the durable record that a key already landed — the
    process cache is per instance and cannot answer that on Cloud Run.

    ``recap`` is null while the first request is still being processed (the
    claim); a stale claim is retaken (see ``events.checkin_views``). A key that
    already filed a recap updates that recap. A "file another" is kept under
    ``new:<key>``, because older pages send it with the first recap's key.
    """

    id = models.BigAutoField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    key = models.CharField(max_length=80)
    ambassador = models.ForeignKey(
        "ambassadors.Ambassador",
        on_delete=models.CASCADE,
        related_name="checkin_recap_submissions",
    )
    event = models.ForeignKey(
        "events.Event",
        on_delete=models.CASCADE,
        related_name="checkin_recap_submissions",
    )
    recap = models.ForeignKey(
        "recaps.CustomRecap",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checkin_submissions",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["ambassador", "key"],
                name="uniq_checkin_recap_submission_key",
            )
        ]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"{self.key} recap={self.recap_id}"


class RetailerProposal(models.Model):
    """A suggested retailer for an event that has none (see
    ``recaps/retailer_proposals.py``). One row per event. ``none`` records
    that Spark looked and found nothing, so the hourly job does not ask the
    AI about the same event again. Only an accepted proposal changes data."""

    STATUS_PENDING = "pending"
    STATUS_ACCEPTED = "accepted"
    STATUS_DISMISSED = "dismissed"
    STATUS_NONE = "none"

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="retailer_proposals"
    )
    event = models.OneToOneField(
        Event, on_delete=models.CASCADE, related_name="retailer_proposal"
    )
    proposed_name = models.CharField(max_length=255, blank=True, default="")
    retailer = models.ForeignKey(
        Retailer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="proposals",
    )
    source = models.CharField(max_length=16, blank=True, default="")
    confidence = models.CharField(max_length=8, blank=True, default="")
    reason = models.CharField(max_length=500, blank=True, default="")
    evidence = models.JSONField(blank=True, default=list)
    status = models.CharField(max_length=12, default=STATUS_NONE, db_index=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retailer_proposals_decided",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)


class RecapDismissal(models.Model):
    """Staff said "no recap is owed here" for one ambassador on one event.

    A row on Missing Recaps that will never get a recap (no-show, test
    shift, duplicate event, filed outside Spark, client said not needed)
    is dismissed rather than left to inflate the badge and be chased
    forever. This row is the whole of it: no recap, booking or attendance
    row is touched, and hours and KPIs do not read it.

    ``ambassador`` is the same identity the Missing Recaps row is keyed by
    (the booking's ambassador — a walk-up is a phone-keyed stub Ambassador,
    so it is covered too). ``ambassador`` NULL dismisses the event itself:
    the only way to dismiss a shift nobody is assigned to.

    Restoring stamps ``restored_at`` instead of deleting, so who dismissed
    what, and who brought it back, stays on record. Only rows with
    ``restored_at`` NULL are in force (see ``recaps/dismissals.py``).
    """

    REASON_DID_NOT_WORK = "did_not_work"
    REASON_FILED_ELSEWHERE = "filed_elsewhere"
    REASON_DUPLICATE_OR_TEST = "duplicate_or_test"
    REASON_NOT_NEEDED = "not_needed"
    REASON_OTHER = "other"
    REASON_CHOICES = [
        (REASON_DID_NOT_WORK, "Did not work the shift"),
        (REASON_FILED_ELSEWHERE, "Recap filed elsewhere"),
        (REASON_DUPLICATE_OR_TEST, "Duplicate or test shift"),
        (REASON_NOT_NEEDED, "Not needed for this event"),
        (REASON_OTHER, "Other"),
    ]
    NOTE_MAX_LENGTH = 280

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="recap_dismissals"
    )
    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="recap_dismissals"
    )
    ambassador = models.ForeignKey(
        Ambassador,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="recap_dismissals",
    )
    reason = models.CharField(max_length=24, choices=REASON_CHOICES)
    note = models.CharField(max_length=NOTE_MAX_LENGTH, blank=True, default="")
    dismissed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_dismissals_made",
    )
    dismissed_at = models.DateTimeField(auto_now_add=True, editable=False)
    restored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_dismissals_restored",
    )
    restored_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # One dismissal in force per (event, ambassador)…
            models.UniqueConstraint(
                fields=["event", "ambassador"],
                condition=models.Q(
                    restored_at__isnull=True, ambassador__isnull=False
                ),
                name="recap_dismissal_active_pair_uniq",
            ),
            # …and one per event for the whole-event kind.
            models.UniqueConstraint(
                fields=["event"],
                condition=models.Q(
                    restored_at__isnull=True, ambassador__isnull=True
                ),
                name="recap_dismissal_active_event_uniq",
            ),
        ]
        indexes = [
            # The Dismissed tab: one brand's rows in force, newest first.
            models.Index(
                fields=["tenant", "-dismissed_at"],
                condition=models.Q(restored_at__isnull=True),
                name="recap_dismissal_tenant_idx",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return (
            f"event={self.event_id} ambassador={self.ambassador_id} "
            f"reason={self.reason}"
        )


class DashboardText(models.Model):
    """A sentence written for a dashboard, kept so the model is not asked on
    every page load.

    One row per (tenant, kind, scope_key). ``inputs_hash`` is a hash of the
    numbers the text was written from: the text is written again only when
    they change. ``source`` says who wrote it ("model", or "template" when
    the model was unavailable or its text failed the number check). Holds
    no personal data.
    """

    id = models.BigAutoField(primary_key=True)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="dashboard_texts"
    )
    kind = models.CharField(max_length=32)
    scope_key = models.CharField(max_length=200)
    inputs_hash = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    source = models.CharField(max_length=16, default="template")
    # Only set for a chart question: who asked, for the hourly limit.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dashboard_texts",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "kind", "scope_key"],
                name="dashboard_text_one_per_scope",
            )
        ]
        indexes = [
            models.Index(
                fields=["created_by", "kind", "updated_at"],
                name="dashboard_text_asker_idx",
            )
        ]


class RecapFieldMetricMapping(models.Model):
    """Which standard Spark number one recap template field feeds.

    Spark's SOLD / sampled / purchase-intent numbers were found by matching a
    field's NAME against a fixed vocabulary (:mod:`recaps.types`). A client
    whose form is worded differently silently read "—". This row is the
    explicit answer for one field, set by Ignite staff:

    * no row, or ``confirmed_at`` null — nobody has decided; the name
      vocabulary still applies to this field, exactly as before;
    * ``metric`` set and ``confirmed_at`` set — staff confirmed it. The
      matchers use this and skip the vocabulary for the field. ``"none"``
      means "confirmed: not one of the standard numbers".

    ``pack_size`` is units per pack, only for ``units_sold_pack``. A model may
    PROPOSE a metric (:mod:`recaps.metric_mapping`), but a proposal is never
    stored: rows are written only when a staff member saves.
    """

    id = models.BigAutoField(primary_key=True)
    custom_field = models.OneToOneField(
        CustomField,
        on_delete=models.CASCADE,
        related_name="metric_mapping",
    )
    metric = models.CharField(max_length=32, null=True, blank=True)
    pack_size = models.PositiveIntegerField(null=True, blank=True)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_metric_mappings_confirmed",
    )
    confirmed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Field {self.custom_field_id} -> {self.metric or 'undecided'}"


class RecapPhotoScore(models.Model):
    """How useful one recap photo is in a client report (see
    ``recaps/photo_picks.py``).

    One row per photo, written once by the background scorer, so a photo is
    never sent to the model twice. Holds a score, a short caption of the
    setup, product and setting, and whether the scorer put it in the recap's
    top few. Nothing about a person is asked for or stored. A photo that was
    set aside without a model call (a receipt, a duplicate, too small) is
    kept as ``skipped`` with the reason.

    ``model_pick`` is the scorer's choice only. What staff decide lives in
    :class:`RecapPhotoStaffPick` and always wins.
    """

    STATUS_SCORED = "scored"
    STATUS_SKIPPED = "skipped"
    STATUS_UNREADABLE = "unreadable"

    id = models.BigAutoField(primary_key=True)
    custom_recap_file = models.OneToOneField(
        "CustomRecapFile",
        on_delete=models.CASCADE,
        related_name="photo_score",
    )
    status = models.CharField(max_length=12, default=STATUS_SKIPPED, db_index=True)
    # Why a photo was set aside without a score ("receipt", "duplicate", …).
    skip_reason = models.CharField(max_length=24, blank=True, default="")
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    kind = models.CharField(max_length=24, blank=True, default="")
    caption = models.CharField(max_length=140, blank=True, default="")
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    # 64-bit difference hash as 16 hex chars, to spot near-identical shots.
    dhash = models.CharField(max_length=16, blank=True, default="")
    model_pick = models.BooleanField(default=False, db_index=True)
    scored_at = models.DateTimeField(auto_now_add=True, editable=False)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"file {self.custom_recap_file_id}: {self.status} {self.score}"


class RecapPhotoStaffPick(models.Model):
    """A staff decision about one recap photo: pinned as a best photo, or
    taken off the list. Kept apart from the scorer's own choice
    (:class:`RecapPhotoScore`) and never overwritten by it. ``choice`` is
    blank when staff handed the decision back to the scorer."""

    CHOICE_PINNED = "pinned"
    CHOICE_UNPINNED = "unpinned"
    CHOICE_NONE = ""

    id = models.BigAutoField(primary_key=True)
    custom_recap_file = models.OneToOneField(
        "CustomRecapFile",
        on_delete=models.CASCADE,
        related_name="staff_pick",
    )
    choice = models.CharField(max_length=10, blank=True, default="", db_index=True)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recap_photo_staff_picks",
    )
    decided_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"file {self.custom_recap_file_id}: {self.choice or 'no decision'}"


class ClientRecapDraft(models.Model):
    """A first draft of a client recap deck for one brand and date range (see
    ``recaps/client_recap_draft.py``).

    Staff only. The numbers are a snapshot of the dashboard roll-ups taken
    when the draft was made; the summary and takeaways are text staff can
    edit; ``photo_ids`` are the ``CustomRecapFile`` ids staff kept, in order.
    A draft is never sent or shared by Spark: staff download the PDF.
    """

    SOURCE_MODEL = "model"
    SOURCE_FALLBACK = "fallback"
    SOURCE_EDITED = "edited"
    # The text is the weekly / monthly client summary for the same dates.
    SOURCE_SUMMARY = "summary"

    id = models.BigAutoField(primary_key=True)
    uuid = models.UUIDField(default=uuid7, unique=True, editable=False)
    tenant = models.ForeignKey(
        Tenant, on_delete=models.CASCADE, related_name="client_recap_drafts"
    )
    start_date = models.DateField()
    end_date = models.DateField()
    title = models.CharField(max_length=160, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    takeaways = models.JSONField(blank=True, default=list)
    text_source = models.CharField(max_length=10, default=SOURCE_FALLBACK)
    facts = models.JSONField(blank=True, default=dict)
    photo_ids = models.JSONField(blank=True, default=list)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_recap_drafts_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="client_recap_drafts_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"Client recap draft {self.uuid} ({self.tenant_id})"


class ShelfReading(models.Model):
    """What Spark read off one on-shelf photo (see ``recaps.shelf_check``).

    One row per photo, written by the background reader. ``unclear`` is a
    full answer, not a failure: the reader is told not to guess. A photo
    that is not a shelf at all is ``unreadable``. A call that failed is
    ``failed`` and is tried again at most ``shelf_check.MAX_ATTEMPTS`` times.
    Nothing here describes a person.
    """

    STATUS_READ = "read"
    STATUS_UNREADABLE = "unreadable"
    STATUS_FAILED = "failed"

    YES, NO, UNCLEAR = "yes", "no", "unclear"

    id = models.BigAutoField(primary_key=True)
    custom_recap_file = models.OneToOneField(
        "CustomRecapFile",
        on_delete=models.CASCADE,
        related_name="shelf_reading",
    )
    status = models.CharField(max_length=16, default=STATUS_UNREADABLE)
    attempts = models.PositiveSmallIntegerField(default=1)
    product_on_shelf = models.CharField(max_length=8, default=UNCLEAR)
    # Approximate count of facings; null when it could not be counted.
    facings = models.PositiveSmallIntegerField(null=True, blank=True)
    price_tag_visible = models.CharField(max_length=8, default=UNCLEAR)
    # The shelf price, only when it was clearly legible.
    price = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    out_of_stock_gap = models.CharField(max_length=8, default=UNCLEAR)
    read_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"file {self.custom_recap_file_id}: {self.status} {self.product_on_shelf}"


class ShelfReadingCorrection(models.Model):
    """A staff member's own answers for one on-shelf photo.

    Kept apart from :class:`ShelfReading` so the reader can never overwrite
    it and what the reader said stays on record. When a correction exists it
    is the answer everywhere. ``note`` is for staff and is never shown to a
    brand user.
    """

    id = models.BigAutoField(primary_key=True)
    custom_recap_file = models.OneToOneField(
        "CustomRecapFile",
        on_delete=models.CASCADE,
        related_name="shelf_correction",
    )
    product_on_shelf = models.CharField(max_length=8, default=ShelfReading.UNCLEAR)
    facings = models.PositiveSmallIntegerField(null=True, blank=True)
    price_tag_visible = models.CharField(max_length=8, default=ShelfReading.UNCLEAR)
    price = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    out_of_stock_gap = models.CharField(max_length=8, default=ShelfReading.UNCLEAR)
    note = models.TextField(blank=True, default="")
    corrected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shelf_corrections",
    )
    corrected_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover - admin/debug only
        return f"file {self.custom_recap_file_id}: corrected {self.product_on_shelf}"
