import strawberry
from strawberry import relay
from graphql import GraphQLError
from asgiref.sync import sync_to_async
from decimal import Decimal
import logging
import re
from typing import Any

from django.contrib.auth import get_user_model
from django.db.models import Prefetch, Q
from django.db import transaction
from django.utils import timezone as django_timezone

from recaps.recap_ai import kick_recap_feedback_extract
from recaps.saved_text import refresh_saved_text
from recaps import co_activation
from recaps import types
from recaps import models
from recaps import inputs
from recaps.signoff import SignoffIncomplete, assert_recap_signoff, stored_signoff_value
from recaps.spend_amount import SpendAmountNeedsCents, guard_spend_amount
from recaps import heic_conversion
from recaps import metric_edits
from recaps.envelopes import (
    RecapApprovedNotificationMailer,  # noqa: F401
    RecapReadyForReviewAdminMailer,  # noqa: F401
    RecapShareDigestMailer,
    RecapShareLinkMailer,
)
from recaps.queries import RecapQueriesService
from ambassadors.models import FileType, Ambassador, Attendance
from events.models import Event, Retailer, Location, State, TimeZone, EventType
from events.distributor_scope import refuse_distributor_write
from events.plan_results import auto_attach_quietly
from jobs.models import Job, AmbassadorJob
from tenants.models import Role, TenantedUser, Tenant
from utils.graphql.inputs import SparkGraphQLInput
from utils.graphql.permissions import (
    IsSparkAdminAccess,
    StrictIsAuthenticated,
    resolve_request_user_access,
    _is_admin_access,
)
from utils.graphql.relay import ensure_relay_mutation
from utils.graphql.mixins import SparkGraphQLMixin, resolve_id_to_int
from utils.mobile_app import NO_APP_NUDGE_MESSAGE, mobile_app_enabled
from utils.utils import ROLE_ID, build_mutation_response
from utils.gcs import (
    public_url,
    extract_blob_name_from_url,
    delete_blob,
    upload_bytes,
    download_blob_bytes,
)
from recaps.pdf import (
    _PAPERWORK_IMAGE_RE,
    build_recap_pdf,
    build_campaign_report_pdf,
    prepare_pdf_photo,
    should_embed_recap_file,
    is_image_bytes,
    IMAGE_EXTENSIONS,
)

ensure_relay_mutation()

from recaps.mutation_parts.file_categories import (  # noqa: F401, E402
    _FILE_CATEGORY_ROLE_ALIASES,
    _FILE_CATEGORY_SENTINEL_KEYWORDS,
    _FILE_CATEGORY_SENTINEL_NAMES,
    _PHOTOS_CATEGORY_NAME,
    _RECEIPTS_CATEGORY_NAME,
    _assert_sentinel_names_match_seeds,
    _resolve_explicit_file_recap_category,
    _resolve_file_recap_category,
    _resolve_role_file_recap_category,
)
from recaps.mutation_parts.pdf_helpers import (  # noqa: F401, E402
    _ensure_recap_pdf_for_notify,
    _find_reusable_pdf_file,
    _render_and_store_recap_pdf_sync,
    _resolve_recap_pdf_attachment,
)
from recaps.mutation_parts.notify import (  # noqa: F401, E402
    _compute_recap_data_quality_flags,
    _guard_recap_data_quality,
    _kick_recap_approved_notify,
    _kick_torch_portal_recap_submit_notify,
    _notify_recap_approved_to_ambassador_by_push,
    _notify_recap_approved_to_rmm_or_clients,
    _notify_recap_ready_for_review_to_admins,
    _send_recap_data_quality_alert,
    _thread_recap_approved_notify,
)
from recaps.mutation_parts.exports import (  # noqa: E402
    EXPORT_SCOPE_ADMIN,
    EXPORT_SCOPE_CLIENT,
    RecapExportMixin,
)


User = get_user_model()
logger = logging.getLogger(__name__)


from recaps.mutation_helpers import (  # noqa: F401, E402
    _assert_ba_recap_has_receipt,
    _assert_ba_recap_no_multiple_receipts,
    _find_custom_recap_file_by_flexible_id,
    _find_tenant_file_category_by_flexible_id,
    _get_event_by_flexible_id,
    _stamp_recap_approval,
    _stamp_recap_archive,
)


def _opens_recap(user, tenant_id: int, recap, *, own_only: bool) -> bool:
    """Whether a login outside Ignite can open this recap, or filed it itself.
    ``own_only`` is an ambassador's login that is not a client of the brand."""
    from recaps.report_types import _recaps_open_to

    own = Q(created_by_id=user.pk) | Q(ambassador__user_id=user.pk)
    if type(recap).objects.filter(own, pk=recap.pk).exists():
        return True
    if own_only:
        return False
    rows = _recaps_open_to(
        user,
        tenant_id,
        is_custom=isinstance(recap, models.CustomRecap),
        own_only=False,
    )
    return rows.filter(pk=recap.pk).exists()


def _is_on_event(user_id: int, event) -> bool:
    """An ambassador booked on that event (walk-ups included; applying for it
    is not enough), or an active member of its brand who is more than an
    ambassador there."""
    from events.distributor_scope import works_shifts_only
    from events.queries import booked_event_ids

    return Event.objects.filter(
        id=event.id, id__in=booked_event_ids(user_id)
    ).exists() or (
        TenantedUser.objects.filter(
            user_id=user_id, tenant_id=event.tenant_id, is_active=True
        ).exists()
        and not works_shifts_only(user_id, event.tenant_id)
    )


class RecapMutationService(RecapExportMixin, SparkGraphQLMixin):
    """Service for recap mutations."""

    input: SparkGraphQLInput | None = None
    info: strawberry.Info | None = None
    user: User | None = None

    @classmethod
    def with_input(cls, input: SparkGraphQLInput) -> "RecapMutationService":
        """Create a new instance of the service with the input."""
        service = cls()
        service.set_input(input)
        return service

    def set_input(self, input: SparkGraphQLInput) -> "RecapMutationService":
        """Set the input for the service."""
        self.input = input
        return self

    async def set_user(self, info: strawberry.Info) -> "RecapMutationService":
        """Set the user for the service."""
        self.info = info
        self.user = await self.get_user(info)
        return self

    @staticmethod
    def _has_complete_consumer_engagements(
        consumer_engagements: inputs.ConsumerEngagementsInput | None,
    ) -> bool:
        if consumer_engagements is None:
            return False
        return all(
            value is not None
            for value in (
                consumer_engagements.total_consumer,
                consumer_engagements.first_time_consumers,
                consumer_engagements.brand_aware_consumers,
                consumer_engagements.willing_to_purchase_consumers,
                consumer_engagements.not_willing_consumers,
            )
        )

    @staticmethod
    def _has_any_consumer_engagements(
        consumer_engagements: inputs.ConsumerEngagementsInput | None,
    ) -> bool:
        if consumer_engagements is None:
            return False
        return any(
            value is not None
            for value in (
                consumer_engagements.total_consumer,
                consumer_engagements.first_time_consumers,
                consumer_engagements.brand_aware_consumers,
                consumer_engagements.willing_to_purchase_consumers,
                consumer_engagements.not_willing_consumers,
            )
        )

    @staticmethod
    def _has_complete_product_sample(
        product_sample: inputs.ProductSampleInput | None,
    ) -> bool:
        if product_sample is None:
            return False
        return (
            product_sample.product_id not in (None, "")
            and product_sample.quantity is not None
        )

    @classmethod
    def _has_complete_product_samples(
        cls,
        product_samples: list[inputs.ProductSampleInput] | None,
    ) -> bool:
        return bool(
            product_samples
            and any(
                cls._has_complete_product_sample(sample) for sample in product_samples
            )
        )

    @staticmethod
    def _has_complete_sales_performance(
        sale: inputs.SalesPerformanceInput | None,
    ) -> bool:
        if sale is None:
            return False
        return (
            sale.product_id not in (None, "")
            and sale.type_of_good_id not in (None, "")
            and sale.price is not None
        )

    @classmethod
    def _has_complete_sales_performance_items(
        cls,
        sales_performance: list[inputs.SalesPerformanceInput] | None,
    ) -> bool:
        return bool(
            sales_performance
            and any(
                cls._has_complete_sales_performance(sale) for sale in sales_performance
            )
        )

    def _is_recap_fully_completed(self) -> bool:
        """Validate that recap input includes all optional sections and files."""
        if not isinstance(self.input, inputs.CreateRecapInput):
            return False
        if self.input.incomplete is True:
            return False

        has_files = bool(self.input.files and len(self.input.files) > 0)
        has_metrics = all(
            value is not None
            for value in (
                self.input.products_sold,
                self.input.total_cans_sold,
                self.input.total_packs_sold,
                self.input.total_earnings,
                self.input.account_spend_amount,
            )
        )
        has_consumer_engagements = self._has_complete_consumer_engagements(
            self.input.consumer_engagements
        )
        has_product_samples = self._has_complete_product_samples(
            self.input.product_samples
        )
        has_sales_performance = self._has_complete_sales_performance_items(
            self.input.sales_performance
        )
        has_consumer_feedback = self.input.consumer_feedback is not None and all(
            bool((value or "").strip())
            for value in (
                self.input.consumer_feedback.demographics,
                self.input.consumer_feedback.feedback,
                self.input.consumer_feedback.quotes,
                self.input.consumer_feedback.positive_stories,
                self.input.consumer_feedback.reasons_to_decline,
            )
        )
        has_account_feedback = self.input.account_feedback is not None and all(
            bool((value or "").strip())
            for value in (
                self.input.account_feedback.do_differently_feedback,
                self.input.account_feedback.feedback,
                self.input.account_feedback.corpo_card,
            )
        )

        return all(
            (
                has_files,
                has_metrics,
                has_consumer_engagements,
                has_product_samples,
                has_sales_performance,
                has_consumer_feedback,
                has_account_feedback,
            )
        )

    @staticmethod
    def _resolve_custom_recap_template_field_input(
        field_input: inputs.CustomRecapTemplateFieldInput,
        *,
        allow_id: bool,
    ) -> tuple[int | None, int, int]:
        custom_field_id = None
        if field_input.id not in (None, ""):
            if not allow_id:
                raise GraphQLError(
                    "Custom field ID cannot be provided when creating a template."
                )
            try:
                custom_field_id = resolve_id_to_int(field_input.id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError(f"Invalid custom field ID: {field_input.id}")

        try:
            custom_field_type_id = resolve_id_to_int(field_input.custom_field_type_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError(
                f"Invalid custom field type ID: {field_input.custom_field_type_id}"
            )

        try:
            recap_section_id = resolve_id_to_int(field_input.recap_section_id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError(
                f"Invalid recap section ID: {field_input.recap_section_id}"
            )

        return custom_field_id, custom_field_type_id, recap_section_id

    def _create_custom_recap_template_fields(
        self,
        custom_recap_template: models.CustomRecapTemplate,
        field_inputs: list[inputs.CustomRecapTemplateFieldInput] | None,
    ) -> None:
        if not field_inputs:
            return

        for idx, field_input in enumerate(field_inputs):
            (
                custom_field_id,
                custom_field_type_id,
                recap_section_id,
            ) = self._resolve_custom_recap_template_field_input(
                field_input,
                allow_id=False,
            )
            if custom_field_id is not None:
                raise GraphQLError(
                    "Custom field ID cannot be provided when creating a template."
                )

            custom_field_type = models.CustomRecapFieldType.objects.filter(
                id=custom_field_type_id
            ).first()
            if not custom_field_type:
                raise GraphQLError("Custom field type not found.")

            recap_section = models.RecapSection.objects.filter(
                id=recap_section_id
            ).first()
            if not recap_section:
                raise GraphQLError("Recap section not found.")

            if recap_section.tenant_id != custom_recap_template.tenant_id:
                raise GraphQLError(
                    "Recap section does not belong to the template tenant."
                )

            models.CustomField.objects.create(
                name=field_input.name,
                custom_recap_template=custom_recap_template,
                custom_field_type=custom_field_type,
                recap_section=recap_section,
                created_by=self.user,
                required=bool(field_input.required),
                options=list(field_input.options or []),
                order=(
                    field_input.order if field_input.order is not None else idx
                ),
            )

    def _sync_custom_recap_template_fields(
        self,
        custom_recap_template: models.CustomRecapTemplate,
        field_inputs: list[inputs.CustomRecapTemplateFieldInput] | None,
    ) -> None:
        if field_inputs is None:
            return

        existing_fields = {
            field.id: field
            for field in models.CustomField.objects.filter(
                custom_recap_template=custom_recap_template
            )
        }
        final_field_ids: set[int] = set()

        for idx, field_input in enumerate(field_inputs):
            (
                custom_field_id,
                custom_field_type_id,
                recap_section_id,
            ) = self._resolve_custom_recap_template_field_input(
                field_input,
                allow_id=True,
            )
            order_val = (
                field_input.order if field_input.order is not None else idx
            )

            custom_field_type = models.CustomRecapFieldType.objects.filter(
                id=custom_field_type_id
            ).first()
            if not custom_field_type:
                raise GraphQLError("Custom field type not found.")

            recap_section = models.RecapSection.objects.filter(
                id=recap_section_id
            ).first()
            if not recap_section:
                raise GraphQLError("Recap section not found.")

            if recap_section.tenant_id != custom_recap_template.tenant_id:
                raise GraphQLError(
                    "Recap section does not belong to the template tenant."
                )

            if custom_field_id is None:
                custom_field = models.CustomField.objects.create(
                    name=field_input.name,
                    custom_recap_template=custom_recap_template,
                    custom_field_type=custom_field_type,
                    recap_section=recap_section,
                    created_by=self.user,
                    required=bool(field_input.required),
                    options=list(field_input.options or []),
                    placeholder=(field_input.placeholder or "")
                    if getattr(field_input, "placeholder", None) is not None
                    else "",
                    order=order_val,
                )
                final_field_ids.add(custom_field.id)
                continue

            if custom_field_id in final_field_ids:
                raise GraphQLError("Duplicate custom field ID in input.")

            custom_field = existing_fields.get(custom_field_id)
            if not custom_field:
                raise GraphQLError("Custom field not found for this template.")

            custom_field.name = field_input.name
            custom_field.custom_field_type = custom_field_type
            custom_field.recap_section = recap_section
            custom_field.updated_by = self.user
            if field_input.required is not None:
                custom_field.required = field_input.required
            if field_input.options is not None:
                custom_field.options = list(field_input.options)
            if getattr(field_input, "placeholder", None) is not None:
                custom_field.placeholder = field_input.placeholder or ""
            custom_field.order = order_val
            custom_field.save()
            final_field_ids.add(custom_field.id)

        custom_field_ids_to_delete = [
            field_id for field_id in existing_fields if field_id not in final_field_ids
        ]
        if not custom_field_ids_to_delete:
            return

        if models.CustomFieldValue.objects.filter(
            custom_field_id__in=custom_field_ids_to_delete
        ).exists():
            raise GraphQLError(
                "Cannot remove custom fields that already have submitted values."
            )

        models.CustomField.objects.filter(id__in=custom_field_ids_to_delete).delete()

    @staticmethod
    def _normalize_attendance_slug(slug: str | None) -> str:
        return (slug or "").strip().lower().replace("-", "_")

    async def _apply_time_based_recap_payment_rule(
        self,
        *,
        event: Event,
        job: Job | None,
        ambassador: Ambassador | None,
    ) -> None:
        """
        Rule:
        - If recap is 100% complete:
          - worked time <= 49% of event duration: set real_amount to 40% of rate.
          - worked time >= 50% of event duration: set real_amount to 65% of rate.
        - If recap is incomplete and worked time is 100% (or more):
          - set real_amount to 85% of rate.
        """
        if not ambassador or not job:
            return

        is_full_recap = self._is_recap_fully_completed()

        if (
            not event.start_time
            or not event.end_time
            or event.end_time <= event.start_time
        ):
            return

        attendance_filters = Q(ambassador=ambassador, event=event)
        if job:
            attendance_filters &= Q(job=job)

        attendances = await sync_to_async(list)(
            Attendance.objects.select_related("attendace_type")
            .filter(attendance_filters)
            .order_by("clock_time")
        )
        if not attendances:
            return

        clock_in_times = [
            record.clock_time
            for record in attendances
            if self._normalize_attendance_slug(
                getattr(record.attendace_type, "slug", None)
            )
            == "clock_in"
        ]
        clock_out_times = [
            record.clock_time
            for record in attendances
            if self._normalize_attendance_slug(
                getattr(record.attendace_type, "slug", None)
            )
            == "clock_out"
        ]

        event_minutes = int((event.end_time - event.start_time).total_seconds() // 60)
        if event_minutes <= 0:
            return

        # Business rule: no clock-in means 0% worked time.
        if not clock_in_times:
            worked_percentage = 0
        elif not clock_out_times:
            worked_percentage = 0
        else:
            worked_minutes = int(
                (max(clock_out_times) - min(clock_in_times)).total_seconds() // 60
            )
            if worked_minutes <= 0:
                worked_percentage = 0
            else:
                worked_ratio = worked_minutes / event_minutes
                worked_percentage = worked_ratio * 100

        ambassador_job = await sync_to_async(
            lambda: AmbassadorJob.objects.select_related("rate")
            .filter(ambassador=ambassador, job=job)
            .order_by("-created_at")
            .first()
        )()
        if (
            not ambassador_job
            or not ambassador_job.rate
            or ambassador_job.rate.amount is None
        ):
            return

        if is_full_recap:
            if worked_percentage >= 100:
                ambassador_job.real_amount = ambassador_job.rate.amount
            elif worked_percentage <= 49:
                ambassador_job.real_amount = ambassador_job.rate.amount * Decimal(
                    "0.40"
                )
            elif worked_percentage >= 50:
                ambassador_job.real_amount = ambassador_job.rate.amount * Decimal(
                    "0.65"
                )
            else:
                return
        elif worked_percentage >= 100:
            ambassador_job.real_amount = ambassador_job.rate.amount * Decimal("0.85")
        else:
            return

        await sync_to_async(ambassador_job.save)(
            update_fields=["real_amount", "updated_at"]
        )

    async def create_recap(self) -> models.Recap:
        """Create a recap with multiple files."""
        if not isinstance(self.input, inputs.CreateRecapInput):
            raise GraphQLError("Invalid input type.")
        # This mutation currently only accepts CreateRecapInput.
        is_mobile_input = False

        # Validate event exists (mobile sends the event uuid; web relay id)
        event = await sync_to_async(_get_event_by_flexible_id)(self.input.event_id)
        await self._assert_may_file_for(event)

        job = None
        if self.input.job_id:
            try:
                job_id = resolve_id_to_int(self.input.job_id)
                job = await sync_to_async(Job.objects.get)(id=job_id)
            except (Job.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Job not found.")

        # Event-derived defaults for retailer/location/state when the caller
        # omits them. The mobile path already inherited these from the event;
        # we now apply the SAME defaulting to the admin/internal create path so
        # an internally-created recap (the "Log event" → recap flow) doesn't
        # persist a null retailer/state — which is what made the recap PDF show
        # "State / Retailer: N/A" for internally-created recaps (the PDF custom
        # branch reads recap.state / recap.retailer directly). Read off the
        # event inside sync_to_async (its FK chain isn't select_related here).
        @sync_to_async
        def _event_defaults():
            ev_retailer = getattr(event, "retailer", None)
            ev_location = getattr(event, "location", None)
            if ev_location is None and ev_retailer is not None:
                ev_location = getattr(ev_retailer, "location", None)
            ev_state = getattr(event, "state", None)
            if ev_state is None and ev_location is not None:
                ev_state = getattr(ev_location, "state", None)
            return ev_retailer, ev_location, ev_state

        event_retailer, event_location, event_state = await _event_defaults()

        retailer = None
        if is_mobile_input:
            retailer = event_retailer
        elif self.input.retailer_id:
            try:
                retailer_id = resolve_id_to_int(self.input.retailer_id)
                retailer = await sync_to_async(Retailer.objects.get)(id=retailer_id)
            except (Retailer.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Retailer not found.")
        else:
            retailer = event_retailer

        ambassador = None
        if self.input.ambassador_id:
            try:
                ambassador_id = resolve_id_to_int(self.input.ambassador_id)
                ambassador = await sync_to_async(Ambassador.objects.get)(
                    id=ambassador_id
                )
            except (Ambassador.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Ambassador not found.")

        location = None
        if is_mobile_input:
            location = event_location
            if location is None:
                location = getattr(retailer, "location", None) if retailer else None
        elif self.input.location_id:
            try:
                location_id = resolve_id_to_int(self.input.location_id)
                location = await sync_to_async(Location.objects.get)(id=location_id)
            except (Location.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Location not found.")
        else:
            location = event_location

        state = None
        if is_mobile_input:
            state = event_state
            if state is None:
                state = getattr(location, "state", None) if location else None
        elif self.input.state_id:
            try:
                state_id = resolve_id_to_int(self.input.state_id)
                state = await sync_to_async(State.objects.get)(id=state_id)
            except (State.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("State not found.")
        else:
            state = event_state

        await self._assert_links_are_the_events_own(
            event, job=job, retailer=retailer, ambassador=ambassador
        )

        if not self.input.files or len(self.input.files) == 0:
            raise GraphQLError("At least one file is required.")

        # Use transaction to ensure atomicity
        @sync_to_async
        def create_recap_with_files():
            with transaction.atomic():
                # Create RecapFile instances for each file
                recap_files = []
                for file_input in self.input.files:
                    file_url = file_input.file
                    # Extract blob name from GCS URL
                    blob_name = extract_blob_name_from_url(file_url)
                    if not blob_name:
                        raise GraphQLError("Invalid recap file path.")

                    file_type = None
                    if file_input.file_type_id not in (None, ""):
                        try:
                            file_type_id = resolve_id_to_int(file_input.file_type_id)
                            file_type = FileType.objects.get(id=file_type_id)
                        except (
                            FileType.DoesNotExist,
                            TypeError,
                            ValueError,
                            GraphQLError,
                        ):
                            raise GraphQLError("File type not found.")

                    # Get default file type (you may want to make this configurable)
                    if not file_type:
                        file_type = FileType.objects.first()
                    if not file_type:
                        raise GraphQLError(
                            "No file type available. Please create a file type first."
                        )

                    # ROLE SENTINEL site: every live caller of createRecap sends
                    # the positional slot marker per file — spark-mobile's
                    # RecapSubmitScreen ("1" photos / "2" receipt) and the admin
                    # SparkRecapCreate form (same two). A real category PK only
                    # reaches this field if the shelved FileUploadItem picker is
                    # revived, and that picker feeds relay global ids, which the
                    # resolver already routes to the explicit path.
                    file_recap_category = _resolve_file_recap_category(
                        file_input.file_recap_category_id,
                        tenant_id=getattr(event, "tenant_id", None),
                    )

                    recap_file = models.RecapFile(
                        name=f"Recap file for {self.input.name}",
                        file=blob_name,
                        file_type=file_type,
                        file_recap_category=file_recap_category,
                        approved=False,
                        created_by=self.user,
                    )
                    recap_file.save()
                    recap_files.append(recap_file)

                # Create the Recap instance
                total_engagements = None
                if self.input.consumer_engagements is not None:
                    total_engagements = self.input.consumer_engagements.total_consumer

                recap = models.Recap(
                    name=self.input.name,
                    event=event,
                    created_by=self.user,
                    total_engagements=total_engagements,
                    products_sold=self.input.products_sold,
                    total_cans_sold=self.input.total_cans_sold,
                    total_packs_sold=self.input.total_packs_sold,
                    total_earnings=self.input.total_earnings,
                    account_spend_amount=self.input.account_spend_amount,
                    traffic_description=self.input.traffic_description,
                    competitive_presence=self.input.competitive_presence,
                    job=job,
                    retailer=retailer,
                    ambassador=ambassador,
                    location=location,
                    state=state,
                )
                if self.input.filling_for_ambassador is not None:
                    recap.filling_for_ambassador = self.input.filling_for_ambassador
                if self.input.late is not None:
                    recap.late = self.input.late
                if self.input.incomplete is not None:
                    recap.incomplete = self.input.incomplete
                recap.save()

                # Link recap to all recap files
                models.RecapFile.objects.filter(
                    id__in=[recap_file.id for recap_file in recap_files]
                ).update(recap=recap)

                # HEIC sibling generation — for each .heic/.heif file the
                # BA uploaded, kick off a server-side conversion to .jpg
                # and store the result as a sibling RecapFile row pointing
                # at the same recap. Browsers can't render HEIC natively
                # so the recap-list hero picker prefers the .jpg variant
                # and shows it without the slow in-browser libheif WASM
                # fallback. Best-effort — a failure on any single file
                # logs + keeps the HEIC alone, never aborts the upload.
                for heic_rf in recap_files:
                    if not heic_conversion.is_heic_blob(str(heic_rf.file)):
                        continue
                    heic_conversion.schedule_jpg_sibling(
                        heic_blob_name=str(heic_rf.file),
                        recap_id=recap.id,
                        file_type=heic_rf.file_type,
                        file_recap_category=heic_rf.file_recap_category,
                        created_by=self.user,
                    )
                from utils.thumb_views import schedule_photo_thumbs

                schedule_photo_thumbs([str(rf.file) for rf in recap_files])

                # Create related objects
                if self._has_any_consumer_engagements(self.input.consumer_engagements):
                    models.ConsumerEngagements.objects.create(
                        recap=recap,
                        created_by=self.user,
                        total_consumer=self.input.consumer_engagements.total_consumer,
                        first_time_consumers=self.input.consumer_engagements.first_time_consumers,
                        brand_aware_consumers=self.input.consumer_engagements.brand_aware_consumers,
                        willing_to_purchase_consumers=self.input.consumer_engagements.willing_to_purchase_consumers,
                        not_willing_consumers=self.input.consumer_engagements.not_willing_consumers,
                    )

                if self.input.product_samples:
                    for sample in self.input.product_samples:
                        if not self._has_complete_product_sample(sample):
                            continue
                        try:
                            product_id = resolve_id_to_int(sample.product_id)
                            models.ProductSamples.objects.create(
                                recap=recap,
                                created_by=self.user,
                                product_id=product_id,
                                quantity=sample.quantity,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError(
                                f"Invalid product ID: {sample.product_id}"
                            )

                if self.input.sales_performance:
                    for sale in self.input.sales_performance:
                        if not self._has_complete_sales_performance(sale):
                            continue
                        try:
                            product_id = resolve_id_to_int(sale.product_id)
                            type_of_good_id = resolve_id_to_int(sale.type_of_good_id)
                            models.SalesPerformance.objects.create(
                                recap=recap,
                                created_by=self.user,
                                product_id=product_id,
                                type_of_good_id=type_of_good_id,
                                price=sale.price,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError("Invalid product or type of good ID")

                if self.input.consumer_feedback:
                    models.ConsumerFeedback.objects.create(
                        recap=recap,
                        created_by=self.user,
                        demographics=self.input.consumer_feedback.demographics,
                        feedback=self.input.consumer_feedback.feedback,
                        quotes=self.input.consumer_feedback.quotes,
                        positive_stories=self.input.consumer_feedback.positive_stories,
                        reasons_to_decline=self.input.consumer_feedback.reasons_to_decline,
                    )

                if self.input.account_feedback:
                    models.AccountFeedback.objects.create(
                        recap=recap,
                        created_by=self.user,
                        do_differently_feedback=self.input.account_feedback.do_differently_feedback,
                        feedback=self.input.account_feedback.feedback,
                        corpo_card=self.input.account_feedback.corpo_card,
                        was_corpo_card_used=bool(
                            self.input.account_feedback.was_corpo_card_used
                        ),
                    )

                return recap

        recap = await create_recap_with_files()
        await self._apply_time_based_recap_payment_rule(
            event=event,
            job=job,
            ambassador=ambassador,
        )
        await _notify_recap_ready_for_review_to_admins(recap, self.user)
        await _kick_torch_portal_recap_submit_notify(recap, "legacy")
        await sync_to_async(kick_recap_feedback_extract, thread_sensitive=True)(
            recap.id, False
        )
        try:
            from events.recap_store_geocoder import schedule_event_store_resolution

            await sync_to_async(schedule_event_store_resolution, thread_sensitive=True)(
                getattr(recap, "event_id", None)
            )
        except Exception:  # noqa: BLE001
            logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 1040", exc_info=True)
        return recap

    async def update_recap(self) -> models.Recap:
        """Update a recap."""
        if not isinstance(self.input, inputs.UpdateRecapInput):
            raise GraphQLError("Invalid input type.")
        # This mutation currently only accepts UpdateRecapInput.
        is_mobile_input = False

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        # Cross-tenant write gate (value-edit). Scope off the recap's CURRENT
        # tenant (via its event) before applying any caller-supplied changes,
        # so a foreign-tenant caller can't edit this recap by guessing its id.
        await self._assert_caller_authorized_for_recap_tenant(
            recap.event.tenant_id if recap.event_id else None,
            action="update",
            recap=recap,
        )
        staff_edit = await self._caller_is_admin()
        if not staff_edit:
            editing_ambassador = await self._caller_editing_ambassador()
            if editing_ambassador is None:
                raise GraphQLError("Only Ignite staff can edit recap values.")
            if recap.ambassador_id != editing_ambassador.id:
                raise GraphQLError("Recap not found.")
            if recap.approved:
                raise GraphQLError(
                    "This recap has been approved and can no longer be edited."
                )
        if staff_edit:
            engagements = self.input.consumer_engagements
            for label, value in (
                ("Products sold", self.input.products_sold),
                ("Total cans sold", self.input.total_cans_sold),
                ("Total packs sold", self.input.total_packs_sold),
                ("Total earnings", self.input.total_earnings),
                ("Account spend amount", self.input.account_spend_amount),
                (
                    "Total engagements",
                    engagements.total_consumer if engagements else None,
                ),
            ):
                if value is not None and value < 0:
                    raise GraphQLError(f"{label} can't be negative.")
        edit_changes: list = []

        # Validate event exists
        event = await sync_to_async(_get_event_by_flexible_id)(self.input.event_id)
        if event.id != recap.event_id:
            await self._assert_may_file_for(event)

        job = None
        if self.input.job_id:
            try:
                job_id = resolve_id_to_int(self.input.job_id)
                job = await sync_to_async(Job.objects.get)(id=job_id)
            except (Job.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Job not found.")

        retailer = None
        if is_mobile_input:
            retailer = getattr(event, "retailer", None)
        elif self.input.retailer_id:
            try:
                retailer_id = resolve_id_to_int(self.input.retailer_id)
                retailer = await sync_to_async(Retailer.objects.get)(id=retailer_id)
            except (Retailer.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Retailer not found.")

        ambassador = None
        if self.input.ambassador_id:
            try:
                ambassador_id = resolve_id_to_int(self.input.ambassador_id)
                ambassador = await sync_to_async(Ambassador.objects.get)(
                    id=ambassador_id
                )
            except (Ambassador.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Ambassador not found.")

        location = None
        if is_mobile_input:
            location = getattr(event, "location", None)
            if location is None:
                location = getattr(retailer, "location", None) if retailer else None
        elif self.input.location_id:
            try:
                location_id = resolve_id_to_int(self.input.location_id)
                location = await sync_to_async(Location.objects.get)(id=location_id)
            except (Location.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Location not found.")

        state = None
        if is_mobile_input:
            state = getattr(event, "state", None)
            if state is None:
                state = getattr(location, "state", None) if location else None
        elif self.input.state_id:
            try:
                state_id = resolve_id_to_int(self.input.state_id)
                state = await sync_to_async(State.objects.get)(id=state_id)
            except (State.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("State not found.")

        await self._assert_links_are_the_events_own(
            event, job=job, retailer=retailer, ambassador=ambassador,
            own_name=not staff_edit,
        )

        if not self.input.files or len(self.input.files) == 0:
            raise GraphQLError("At least one file is required.")

        @sync_to_async
        def update_recap_with_files():
            with transaction.atomic():
                before = metric_edits.snapshot_recap(recap) if staff_edit else None
                existing_files = list(
                    models.RecapFile.objects.filter(recap=recap).distinct()
                )
                blob_to_file = {
                    extract_blob_name_from_url(str(file.file)): file
                    for file in existing_files
                    if extract_blob_name_from_url(str(file.file))
                }

                final_files: list[models.RecapFile] = []
                for file_input in self.input.files:
                    file_url = file_input.file
                    blob_name = extract_blob_name_from_url(file_url)
                    if not blob_name:
                        raise GraphQLError("Invalid recap file path.")

                    if blob_name in blob_to_file:
                        # Reuse existing file; mark as kept by popping
                        existing_file = blob_to_file.pop(blob_name)
                        updated_fields = []
                        if file_input.file_type_id not in (None, ""):
                            try:
                                file_type_id = resolve_id_to_int(
                                    file_input.file_type_id
                                )
                                file_type = FileType.objects.get(id=file_type_id)
                            except (
                                FileType.DoesNotExist,
                                TypeError,
                                ValueError,
                                GraphQLError,
                            ):
                                raise GraphQLError("File type not found.")
                            if existing_file.file_type_id != file_type.id:
                                existing_file.file_type = file_type
                                updated_fields.append("file_type")

                        if file_input.file_recap_category_id not in (None, ""):
                            # EXPLICIT PK, not a role marker: SparkRecapView's
                            # saveNumbers rebuilds files[] from the ids it read
                            # back off the recap, so this is always a real
                            # category the file already sits in. Resolve it
                            # tenant-scoped and WITHOUT sentinel interpretation
                            # — a tenant whose own category is PK 1 or 2 must
                            # keep it, not get re-filed into photos/receipts.
                            file_recap_category = _resolve_explicit_file_recap_category(
                                file_input.file_recap_category_id,
                                tenant_id=getattr(event, "tenant_id", None),
                            )
                            if file_recap_category is None:
                                # Nothing of ours to map it onto — usually a row
                                # still carrying a FOREIGN category from the old
                                # cross-tenant leak, echoed straight back to us.
                                # Leave the file's category alone: the previous
                                # global lookup would have re-written that
                                # foreign row onto it, and raising here would
                                # fail an entire recap save over legacy data.
                                logger.warning(
                                    "update_recap: unresolvable file category %r "
                                    "for tenant %s; leaving file %s as-is",
                                    file_input.file_recap_category_id,
                                    getattr(event, "tenant_id", None),
                                    existing_file.id,
                                )
                            elif (
                                existing_file.file_recap_category_id
                                != file_recap_category.id
                            ):
                                existing_file.file_recap_category = file_recap_category
                                updated_fields.append("file_recap_category")

                        if updated_fields:
                            existing_file.save(update_fields=updated_fields)
                        final_files.append(existing_file)
                        continue

                    file_type = None
                    if file_input.file_type_id not in (None, ""):
                        try:
                            file_type_id = resolve_id_to_int(file_input.file_type_id)
                            file_type = FileType.objects.get(id=file_type_id)
                        except (
                            FileType.DoesNotExist,
                            TypeError,
                            ValueError,
                            GraphQLError,
                        ):
                            raise GraphQLError("File type not found.")
                    if not file_type:
                        file_type = FileType.objects.first()
                    if not file_type:
                        raise GraphQLError("No file type available.")

                    # New file added during an update: resolve through the
                    # shared tenant-aware resolver so positional "1"/"2"
                    # sentinels map to this tenant's photos/receipts by name.
                    file_recap_category = _resolve_file_recap_category(
                        file_input.file_recap_category_id,
                        tenant_id=getattr(event, "tenant_id", None),
                    )

                    recap_file = models.RecapFile(
                        name=f"Recap file for {self.input.name}",
                        file=blob_name,
                        file_type=file_type,
                        file_recap_category=file_recap_category,
                        recap=recap,
                        approved=False,
                        created_by=self.user,
                    )
                    recap_file.save()
                    final_files.append(recap_file)

                removed_files = list(blob_to_file.values())

                # Update the recap
                recap.name = self.input.name
                recap.event = event
                recap.products_sold = self.input.products_sold
                recap.total_cans_sold = self.input.total_cans_sold
                recap.total_packs_sold = self.input.total_packs_sold
                recap.total_earnings = self.input.total_earnings
                recap.account_spend_amount = self.input.account_spend_amount
                recap.traffic_description = self.input.traffic_description
                recap.competitive_presence = self.input.competitive_presence
                if self.input.consumer_engagements is not None:
                    recap.total_engagements = (
                        self.input.consumer_engagements.total_consumer
                    )
                if self.input.job_id is not None:
                    recap.job = job
                if self.input.retailer_id is not None:
                    recap.retailer = retailer
                if self.input.ambassador_id is not None:
                    recap.ambassador = ambassador
                # external_ba_name: only touch when explicitly provided
                # (None means "leave it alone"; pass an empty string to
                # clear). When a real ambassador is picked we also clear
                # any prior external name so the two never disagree.
                if self.input.external_ba_name is not None:
                    val = self.input.external_ba_name.strip()
                    recap.external_ba_name = val or None
                if self.input.ambassador_id is not None and ambassador is not None:
                    recap.external_ba_name = None
                if not staff_edit:
                    # An ambassador's edit leaves it in their own name.
                    recap.ambassador = editing_ambassador
                    recap.external_ba_name = None
                if self.input.location_id is not None:
                    recap.location = location
                if self.input.state_id is not None:
                    recap.state = state
                if self.input.filling_for_ambassador is not None:
                    recap.filling_for_ambassador = self.input.filling_for_ambassador
                if self.input.late is not None:
                    recap.late = self.input.late
                if self.input.incomplete is not None:
                    recap.incomplete = self.input.incomplete
                recap.updated_by = self.user
                recap.save()

                if self.input.consumer_feedback is not None:
                    consumer_feedback = (
                        models.ConsumerFeedback.objects.filter(recap=recap)
                        .order_by("-created_at")
                        .first()
                    )
                    if consumer_feedback:
                        consumer_feedback.demographics = (
                            self.input.consumer_feedback.demographics
                        )
                        consumer_feedback.feedback = (
                            self.input.consumer_feedback.feedback
                        )
                        consumer_feedback.quotes = self.input.consumer_feedback.quotes
                        consumer_feedback.positive_stories = (
                            self.input.consumer_feedback.positive_stories
                        )
                        consumer_feedback.reasons_to_decline = (
                            self.input.consumer_feedback.reasons_to_decline
                        )
                        consumer_feedback.updated_by = self.user
                        consumer_feedback.save(
                            update_fields=[
                                "demographics",
                                "feedback",
                                "quotes",
                                "positive_stories",
                                "reasons_to_decline",
                                "updated_by",
                                "updated_at",
                            ]
                        )
                    else:
                        models.ConsumerFeedback.objects.create(
                            recap=recap,
                            created_by=self.user,
                            demographics=self.input.consumer_feedback.demographics,
                            feedback=self.input.consumer_feedback.feedback,
                            quotes=self.input.consumer_feedback.quotes,
                            positive_stories=self.input.consumer_feedback.positive_stories,
                            reasons_to_decline=self.input.consumer_feedback.reasons_to_decline,
                        )

                if self.input.account_feedback is not None:
                    account_feedback = (
                        models.AccountFeedback.objects.filter(recap=recap)
                        .order_by("-created_at")
                        .first()
                    )
                    if account_feedback:
                        account_feedback.do_differently_feedback = (
                            self.input.account_feedback.do_differently_feedback
                        )
                        account_feedback.feedback = self.input.account_feedback.feedback
                        account_feedback.corpo_card = (
                            self.input.account_feedback.corpo_card
                        )
                        account_feedback.was_corpo_card_used = bool(
                            self.input.account_feedback.was_corpo_card_used
                        )
                        account_feedback.updated_by = self.user
                        account_feedback.save(
                            update_fields=[
                                "do_differently_feedback",
                                "feedback",
                                "corpo_card",
                                "was_corpo_card_used",
                                "updated_by",
                                "updated_at",
                            ]
                        )
                    else:
                        models.AccountFeedback.objects.create(
                            recap=recap,
                            created_by=self.user,
                            do_differently_feedback=self.input.account_feedback.do_differently_feedback,
                            feedback=self.input.account_feedback.feedback,
                            corpo_card=self.input.account_feedback.corpo_card,
                            was_corpo_card_used=bool(
                                self.input.account_feedback.was_corpo_card_used
                            ),
                        )

                if self._has_any_consumer_engagements(self.input.consumer_engagements):
                    consumer_engagement = (
                        models.ConsumerEngagements.objects.filter(recap=recap)
                        .order_by("-created_at")
                        .first()
                    )
                    if consumer_engagement:
                        consumer_engagement.total_consumer = (
                            self.input.consumer_engagements.total_consumer
                        )
                        consumer_engagement.first_time_consumers = (
                            self.input.consumer_engagements.first_time_consumers
                        )
                        consumer_engagement.brand_aware_consumers = (
                            self.input.consumer_engagements.brand_aware_consumers
                        )
                        consumer_engagement.willing_to_purchase_consumers = self.input.consumer_engagements.willing_to_purchase_consumers
                        consumer_engagement.not_willing_consumers = (
                            self.input.consumer_engagements.not_willing_consumers
                        )
                        consumer_engagement.updated_by = self.user
                        consumer_engagement.save(
                            update_fields=[
                                "total_consumer",
                                "first_time_consumers",
                                "brand_aware_consumers",
                                "willing_to_purchase_consumers",
                                "not_willing_consumers",
                                "updated_by",
                                "updated_at",
                            ]
                        )
                    else:
                        models.ConsumerEngagements.objects.create(
                            recap=recap,
                            created_by=self.user,
                            total_consumer=self.input.consumer_engagements.total_consumer,
                            first_time_consumers=self.input.consumer_engagements.first_time_consumers,
                            brand_aware_consumers=self.input.consumer_engagements.brand_aware_consumers,
                            willing_to_purchase_consumers=self.input.consumer_engagements.willing_to_purchase_consumers,
                            not_willing_consumers=self.input.consumer_engagements.not_willing_consumers,
                        )

                if self.input.product_samples is not None:
                    models.ProductSamples.objects.filter(recap=recap).delete()
                    for sample in self.input.product_samples:
                        if not self._has_complete_product_sample(sample):
                            continue
                        try:
                            product_id = resolve_id_to_int(sample.product_id)
                            models.ProductSamples.objects.create(
                                recap=recap,
                                created_by=self.user,
                                product_id=product_id,
                                quantity=sample.quantity,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError(
                                f"Invalid product ID: {sample.product_id}"
                            )

                if self.input.sales_performance is not None:
                    models.SalesPerformance.objects.filter(recap=recap).delete()
                    for sale in self.input.sales_performance:
                        if not self._has_complete_sales_performance(sale):
                            continue
                        try:
                            product_id = resolve_id_to_int(sale.product_id)
                            type_of_good_id = resolve_id_to_int(sale.type_of_good_id)
                            models.SalesPerformance.objects.create(
                                recap=recap,
                                created_by=self.user,
                                product_id=product_id,
                                type_of_good_id=type_of_good_id,
                                price=sale.price,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError("Invalid product or type of good ID")

                for recap_file in final_files:
                    if recap_file.recap_id != recap.id:
                        recap_file.recap = recap
                        recap_file.save(update_fields=["recap"])

                removed_blob_names = [
                    extract_blob_name_from_url(str(file.file)) for file in removed_files
                ]

                if removed_files:
                    models.RecapFile.objects.filter(
                        id__in=[file.id for file in removed_files]
                    ).delete()

                if staff_edit:
                    edit_changes.extend(
                        metric_edits.diff_snapshots(
                            before, metric_edits.snapshot_recap(recap)
                        )
                    )
                    if edit_changes:
                        metric_edits.record_edits(
                            changes=edit_changes,
                            user=self.user,
                            reason=self.input.edit_reason,
                            recap=recap,
                        )

                return recap, removed_blob_names

        recap, removed_blob_names = await update_recap_with_files()

        for blob_name in removed_blob_names:
            if blob_name:
                delete_blob(blob_name)
        if edit_changes:
            await sync_to_async(metric_edits.refresh_after_edit)(recap)
        await sync_to_async(refresh_saved_text)(recap)

        if recap.filling_for_ambassador or recap.late or recap.incomplete:
            await self._apply_time_based_recap_payment_rule(
                event=recap.event,
                job=recap.job,
                ambassador=recap.ambassador,
            )
        try:
            from events.recap_store_geocoder import schedule_event_store_resolution

            await sync_to_async(schedule_event_store_resolution, thread_sensitive=True)(
                getattr(recap, "event_id", None)
            )
        except Exception:  # noqa: BLE001
            logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 1517", exc_info=True)

        return recap

    async def create_custom_recap(self) -> models.CustomRecap:
        """Create a custom recap."""
        if not isinstance(
            self.input,
            (inputs.CreateCustomRecapInput, inputs.CreateCustomRecapMobileInput),
        ):
            raise GraphQLError("Invalid input type.")

        is_mobile_input = isinstance(self.input, inputs.CreateCustomRecapMobileInput)

        job = None
        if is_mobile_input:
            try:
                job_id = resolve_id_to_int(self.input.job_id)
                job = await sync_to_async(
                    Job.objects.select_related(
                        "event",
                        "event__timezone",
                        "event__location",
                        "event__state",
                        "event__retailer",
                        "event__retailer__location",
                        "event__retailer__location__state",
                    ).get
                )(id=job_id)
            except (Job.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Job not found.")

            event = job.event
            if event is None:
                raise GraphQLError("Event not found.")
        else:
            event = await sync_to_async(_get_event_by_flexible_id)(
                self.input.event_id,
                Event.objects.select_related(
                    "timezone",
                    "location",
                    "state",
                    "retailer",
                    "retailer__location",
                    "retailer__location__state",
                ),
            )
        await self._assert_may_file_for(
            event, record_label="Job" if is_mobile_input else "Event"
        )

        try:
            template_id = resolve_id_to_int(self.input.custom_recap_template_id)
            custom_recap_template = await sync_to_async(
                models.CustomRecapTemplate.objects.get
            )(id=template_id)
        except (
            models.CustomRecapTemplate.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap template not found.")

        if custom_recap_template.tenant_id != event.tenant_id:
            raise GraphQLError(
                "Custom recap template does not belong to the event tenant."
            )

        input_timezone_id = getattr(self.input, "timezone_id", None)
        timezone = None
        if is_mobile_input:
            timezone = getattr(event, "timezone", None)
        elif input_timezone_id:
            try:
                timezone_id = resolve_id_to_int(input_timezone_id)
                timezone = await sync_to_async(TimeZone.objects.get)(id=timezone_id)
            except (TimeZone.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Time zone not found.")
        else:
            timezone = getattr(event, "timezone", None)

        input_job_id = getattr(self.input, "job_id", None)
        input_retailer_id = getattr(self.input, "retailer_id", None)
        input_ambassador_id = getattr(self.input, "ambassador_id", None)
        input_location_id = getattr(self.input, "location_id", None)
        input_state_id = getattr(self.input, "state_id", None)
        if input_job_id and not is_mobile_input:
            try:
                job_id = resolve_id_to_int(input_job_id)
                job = await sync_to_async(Job.objects.get)(id=job_id)
            except (Job.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Job not found.")

        retailer = None
        if is_mobile_input:
            retailer = getattr(event, "retailer", None)
        elif input_retailer_id:
            try:
                retailer_id = resolve_id_to_int(input_retailer_id)
                retailer = await sync_to_async(Retailer.objects.get)(id=retailer_id)
            except (Retailer.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Retailer not found.")

        ambassador = None
        if is_mobile_input:
            ambassador = await sync_to_async(
                Ambassador.objects.filter(user=self.user).first
            )()
            if not ambassador:
                raise GraphQLError("Ambassador not found.")
        elif input_ambassador_id:
            try:
                ambassador_id = resolve_id_to_int(input_ambassador_id)
                ambassador = await sync_to_async(Ambassador.objects.get)(
                    id=ambassador_id
                )
            except (Ambassador.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Ambassador not found.")

        location = None
        if is_mobile_input:
            location = getattr(event, "location", None)
            if location is None:
                location = getattr(retailer, "location", None) if retailer else None
        elif input_location_id:
            try:
                location_id = resolve_id_to_int(input_location_id)
                location = await sync_to_async(Location.objects.get)(id=location_id)
            except (Location.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Location not found.")

        state = None
        if is_mobile_input:
            state = getattr(event, "state", None)
            if state is None:
                state = getattr(location, "state", None) if location else None
        elif input_state_id:
            try:
                state_id = resolve_id_to_int(input_state_id)
                state = await sync_to_async(State.objects.get)(id=state_id)
            except (State.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("State not found.")

        await self._assert_links_are_the_events_own(
            event, job=job, retailer=retailer, ambassador=ambassador
        )

        # Attribute BA-filed recaps to the BA. The mobile app files custom
        # recaps via the WEB createCustomRecap (it carries event_id, which
        # createCustomRecapMobile lacks), so is_mobile_input is False and no
        # ambassador_id is sent — the recap would land with NO ambassador
        # (and no retailer/location/state), dropping the BA's name from the
        # report. When the CALLER is the BA and none was resolved from input,
        # link them and backfill retailer/location/state from the event,
        # mirroring the createCustomRecapMobile derivation. Admins/clients are
        # excluded by _caller_editing_ambassador, so on-behalf / external-BA
        # filing on the web is unchanged.
        # The caller's own Ambassador when a BA is filing (None for staff /
        # clients). Drives the BA backfill below and the receipt gate.
        caller_ambassador = await self._caller_editing_ambassador()
        if ambassador is None:
            if caller_ambassador is not None:
                ambassador = caller_ambassador
                if retailer is None:
                    retailer = getattr(event, "retailer", None)
                if location is None:
                    location = getattr(event, "location", None) or (
                        getattr(retailer, "location", None) if retailer else None
                    )
                if state is None:
                    state = getattr(event, "state", None) or (
                        getattr(location, "state", None) if location else None
                    )

        # Approval is NEVER set on create/update submit. All tenants stay
        # Needs review until approveCustomRecap / approveRecap (which also
        # fire client-approved notify). Ignore any `approved` input here.
        if caller_ambassador is not None and self.input.files:
            await sync_to_async(_assert_ba_recap_no_multiple_receipts)(
                event,
                self.input.files,
                user_id=getattr(self.user, "id", None),
            )

        @sync_to_async
        def create_custom_recap_transaction():
            with transaction.atomic():
                custom_recap = models.CustomRecap.objects.create(
                    name=self.input.name,
                    submitted_at=django_timezone.now(),
                    event=event,
                    timezone=timezone,
                    total_engagements=self.input.total_engagements,
                    job=job,
                    retailer=retailer,
                    ambassador=ambassador,
                    location=location,
                    state=state,
                    tenant_id=event.tenant_id,
                    custom_recap_template=custom_recap_template,
                    created_by=self.user,
                )
                if self.input.filling_for_ambassador is not None:
                    custom_recap.filling_for_ambassador = (
                        self.input.filling_for_ambassador
                    )
                if self.input.late is not None:
                    custom_recap.late = self.input.late
                if self.input.incomplete is not None:
                    custom_recap.incomplete = self.input.incomplete
                if self.input.used_corpo_card is not None:
                    custom_recap.used_corpo_card = self.input.used_corpo_card
                # Free-text "external" BA name (web input only; mobile
                # always resolves a real Ambassador from auth.user).
                # Persist when explicitly provided, but a resolved
                # ambassador FK always wins — clear the write-in so a real
                # Spark BA takes precedence on display. Mirrors the legacy
                # Recap external_ba_name handling in update_recap.
                external_ba_name = getattr(self.input, "external_ba_name", None)
                if external_ba_name is not None:
                    val = external_ba_name.strip()
                    custom_recap.external_ba_name = val or None
                if ambassador is not None:
                    custom_recap.external_ba_name = None
                custom_recap.save()

                if self.input.custom_field_values is not None:
                    for custom_field_value_input in self.input.custom_field_values:
                        try:
                            custom_field_id = resolve_id_to_int(
                                custom_field_value_input.custom_field_id
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError(
                                f"Invalid custom field ID: {custom_field_value_input.custom_field_id}"
                            )

                        custom_field = (
                            models.CustomField.objects.select_related(
                                "custom_field_type", "recap_section"
                            )
                            .filter(
                                id=custom_field_id,
                                custom_recap_template_id=custom_recap_template.id,
                            )
                            .first()
                        )
                        if not custom_field:
                            raise GraphQLError(
                                "Custom field not found for the selected template."
                            )

                        try:
                            stored_value = guard_spend_amount(
                                custom_field.name,
                                getattr(
                                    getattr(custom_field, "custom_field_type", None),
                                    "name",
                                    "",
                                )
                                or "",
                                custom_field_value_input.value,
                            )
                            stored_value = stored_signoff_value(
                                custom_field, stored_value, enforce_required=True
                            )
                        except SpendAmountNeedsCents as exc:
                            raise GraphQLError(str(exc)) from exc
                        except SignoffIncomplete as exc:
                            raise GraphQLError(str(exc)) from exc

                        models.CustomFieldValue.objects.create(
                            custom_recap=custom_recap,
                            custom_field=custom_field,
                            value=stored_value,
                            created_by=self.user,
                        )

                    from recaps.types import _consumers_sampled_from_fields

                    # Backfill total_engagements from a matching "consumers
                    # sampled" custom-field count ONLY when the caller did not
                    # explicitly send totalEngagements. Otherwise an admin
                    # Metrics edit (e.g. Brew Dr 7500) is silently overwritten
                    # by a stale custom-field count (4300) on every Save that
                    # also round-trips customFieldValues — soft refresh still
                    # shows the old number because the DB never kept 7500.
                    sampled = _consumers_sampled_from_fields(
                        [
                            (cfv.custom_field.name, cfv.value)
                            for cfv in models.CustomFieldValue.objects.filter(
                                custom_recap=custom_recap
                            ).select_related("custom_field")
                        ]
                    )
                    if (
                        sampled is not None
                        and self.input.total_engagements is None
                    ):
                        custom_recap.total_engagements = sampled
                        custom_recap.save(
                            update_fields=["total_engagements", "updated_at"]
                        )

                try:
                    assert_recap_signoff(custom_recap_template, custom_recap)
                except SignoffIncomplete as exc:
                    raise GraphQLError(str(exc)) from exc

                if self.input.product_samples is not None:
                    for sample in self.input.product_samples:
                        if not self._has_complete_product_sample(sample):
                            continue
                        try:
                            product_id = resolve_id_to_int(sample.product_id)
                            models.CustomRecapProductSample.objects.create(
                                custom_recap=custom_recap,
                                created_by=self.user,
                                product_id=product_id,
                                quantity=sample.quantity,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError(
                                f"Invalid product ID: {sample.product_id}"
                            )

                if self.input.sales_performance is not None:
                    for sale in self.input.sales_performance:
                        if not self._has_complete_sales_performance(sale):
                            continue
                        try:
                            product_id = resolve_id_to_int(sale.product_id)
                            type_of_good_id = resolve_id_to_int(sale.type_of_good_id)
                            models.CustomRecapSalePerformance.objects.create(
                                custom_recap=custom_recap,
                                created_by=self.user,
                                product_id=product_id,
                                type_of_good_id=type_of_good_id,
                                price=sale.price,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError("Invalid product or type of good ID")

                if self.input.files is not None:
                    created_thumb_blobs: list[str] = []
                    for file_input in self.input.files:
                        file_url = file_input.file
                        blob_name = extract_blob_name_from_url(file_url)
                        if not blob_name:
                            raise GraphQLError("Invalid custom recap file path.")

                        file_type = None
                        if file_input.file_type_id not in (None, ""):
                            try:
                                file_type_id = resolve_id_to_int(
                                    file_input.file_type_id
                                )
                                file_type = FileType.objects.get(id=file_type_id)
                            except (
                                FileType.DoesNotExist,
                                TypeError,
                                ValueError,
                                GraphQLError,
                            ):
                                raise GraphQLError("File type not found.")

                        if not file_type:
                            file_type = FileType.objects.first()
                        if not file_type:
                            raise GraphQLError("No file type available.")

                        # ROLE SENTINEL site: the createCustomRecap upload
                        # widgets send the positional slot marker per file
                        # ("1" photos / "2" receipt), same convention as
                        # createRecap above.
                        file_recap_category = _resolve_file_recap_category(
                            file_input.file_recap_category_id,
                            tenant_id=getattr(event, "tenant_id", None),
                        )

                        models.CustomRecapFile.objects.create(
                            name=f"Custom recap file for {self.input.name}",
                            url=blob_name,
                            file_type=file_type,
                            file_recap_category=file_recap_category,
                            custom_recap=custom_recap,
                            approved=False,
                            created_by=self.user,
                        )
                        # HEIC → JPG sibling blob so the gallery serves a
                        # plain <img> (displayUrl rewrites .heic→.jpg).
                        if heic_conversion.is_heic_blob(blob_name):
                            heic_conversion.schedule_jpg_sibling_blob(blob_name)
                        else:
                            created_thumb_blobs.append(blob_name)
                    if created_thumb_blobs:
                        from utils.thumb_views import schedule_photo_thumbs

                        schedule_photo_thumbs(created_thumb_blobs)
                if caller_ambassador is not None:
                    _assert_ba_recap_has_receipt(custom_recap, event)
                return custom_recap

        custom_recap = await create_custom_recap_transaction()
        # Submit-time data guard: flag + alert immediately if the parsed KPIs
        # are implausible (runs after commit — reads the saved field values).
        await _guard_recap_data_quality(custom_recap)
        await _notify_recap_ready_for_review_to_admins(custom_recap, self.user)
        await _kick_torch_portal_recap_submit_notify(custom_recap, "custom")
        await sync_to_async(kick_recap_feedback_extract, thread_sensitive=True)(
            custom_recap.id, True
        )
        try:
            from recaps.store_signals import extract_and_save_recap_store_signals

            await sync_to_async(extract_and_save_recap_store_signals, thread_sensitive=True)(
                custom_recap.id
            )
        except Exception:  # noqa: BLE001
            logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 1930", exc_info=True)
        try:
            from events.recap_store_geocoder import schedule_event_store_resolution

            await sync_to_async(schedule_event_store_resolution, thread_sensitive=True)(
                getattr(custom_recap, "event_id", None)
            )
        except Exception:  # noqa: BLE001
            logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 1938", exc_info=True)
        return custom_recap

    async def update_custom_recap(self) -> models.CustomRecap:
        """Update a custom recap."""
        if not isinstance(
            self.input,
            (inputs.UpdateCustomRecapInput, inputs.UpdateCustomRecapMobileInput),
        ):
            raise GraphQLError("Invalid input type.")
        is_mobile_input = isinstance(self.input, inputs.UpdateCustomRecapMobileInput)

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(
                models.CustomRecap.objects.select_related(
                    "job__event",
                    "job__event__timezone",
                    "job__event__location",
                    "job__event__state",
                    "job__event__retailer",
                    "job__event__retailer__location",
                    "job__event__retailer__location__state",
                    "event",
                    "event__timezone",
                    "event__location",
                    "event__state",
                    "event__retailer",
                    "event__retailer__location",
                    "event__retailer__location__state",
                    "custom_recap_template",
                ).get
            )(id=custom_recap_id)
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        # Cross-tenant write gate (value-edit; covers both the web
        # updateCustomRecap and the BA-driven updateCustomRecapMobile, which
        # share this method). Scope off the recap's CURRENT tenant (direct FK)
        # before applying any caller-supplied changes. BAs edit their own
        # recaps on mobile, so ambassadors are not blocked — only
        # foreign-tenant access is.
        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="update",
            record_label="Custom recap",
            recap=custom_recap,
        )

        # BA edit guard rails — caller-based, so they hold on BOTH the
        # mobile updateCustomRecapMobile AND the web updateCustomRecap
        # (both reachable from the BA app). A Brand Ambassador may edit
        # ONLY their own recap, and ONLY until it's approved. Admins /
        # clients / RMM are unaffected (editing_ambassador is None). The
        # tenant gate above does NOT distinguish BAs within a tenant, so
        # without this a same-tenant BA could edit another BA's recap by
        # id (IDOR). "Not found" posture avoids leaking another BA's recap.
        editing_ambassador = await self._caller_editing_ambassador()
        if editing_ambassador is not None:
            if custom_recap.ambassador_id != editing_ambassador.id:
                raise GraphQLError("Custom recap not found.")
            if custom_recap.approved:
                raise GraphQLError(
                    "This recap has been approved and can no longer be edited."
                )
        elif not await self._caller_is_admin():
            raise GraphQLError("Only Ignite staff can edit recap values.")
        staff_edit = editing_ambassador is None
        edit_changes: list = []

        job = None
        if is_mobile_input:
            job = custom_recap.job
            event = custom_recap.event
            if event is None and job is not None:
                event = getattr(job, "event", None)
            if event is None:
                raise GraphQLError("Event not found.")
        else:
            event = await sync_to_async(_get_event_by_flexible_id)(
                self.input.event_id
            )
            if event.id != custom_recap.event_id:
                await self._assert_may_file_for(event)

        if is_mobile_input:
            custom_recap_template = custom_recap.custom_recap_template
        else:
            try:
                template_id = resolve_id_to_int(self.input.custom_recap_template_id)
                custom_recap_template = await sync_to_async(
                    models.CustomRecapTemplate.objects.get
                )(id=template_id)
            except (
                models.CustomRecapTemplate.DoesNotExist,
                TypeError,
                ValueError,
                GraphQLError,
            ):
                raise GraphQLError("Custom recap template not found.")

        if custom_recap_template.tenant_id != event.tenant_id:
            raise GraphQLError(
                "Custom recap template does not belong to the event tenant."
            )

        timezone = None
        if is_mobile_input:
            timezone = getattr(event, "timezone", None)
        else:
            input_timezone_id = getattr(self.input, "timezone_id", None)
        if not is_mobile_input and input_timezone_id:
            try:
                timezone_id = resolve_id_to_int(input_timezone_id)
                timezone = await sync_to_async(TimeZone.objects.get)(id=timezone_id)
            except (TimeZone.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Time zone not found.")

        input_job_id = getattr(self.input, "job_id", None)
        input_retailer_id = getattr(self.input, "retailer_id", None)
        input_ambassador_id = getattr(self.input, "ambassador_id", None)
        input_location_id = getattr(self.input, "location_id", None)
        input_state_id = getattr(self.input, "state_id", None)
        input_timezone_id = getattr(self.input, "timezone_id", None)

        if input_job_id and not is_mobile_input:
            try:
                job_id = resolve_id_to_int(input_job_id)
                job = await sync_to_async(Job.objects.get)(id=job_id)
            except (Job.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Job not found.")

        retailer = None
        if is_mobile_input:
            retailer = getattr(event, "retailer", None)
        elif input_retailer_id:
            try:
                retailer_id = resolve_id_to_int(input_retailer_id)
                retailer = await sync_to_async(Retailer.objects.get)(id=retailer_id)
            except (Retailer.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Retailer not found.")

        ambassador = None
        if is_mobile_input:
            # Ownership + approved-lock for BA callers is enforced above
            # (caller-based) — here we just resolve the BA so the write can
            # attribute the recap to them.
            ambassador = await sync_to_async(
                Ambassador.objects.filter(user=self.user).first
            )()
            if not ambassador:
                raise GraphQLError("Ambassador not found.")
        elif input_ambassador_id:
            try:
                ambassador_id = resolve_id_to_int(input_ambassador_id)
                ambassador = await sync_to_async(Ambassador.objects.get)(
                    id=ambassador_id
                )
            except (Ambassador.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Ambassador not found.")

        location = None
        if is_mobile_input:
            location = getattr(event, "location", None)
            if location is None:
                location = getattr(retailer, "location", None) if retailer else None
        elif input_location_id:
            try:
                location_id = resolve_id_to_int(input_location_id)
                location = await sync_to_async(Location.objects.get)(id=location_id)
            except (Location.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("Location not found.")

        state = None
        if is_mobile_input:
            state = getattr(event, "state", None)
            if state is None:
                state = getattr(location, "state", None) if location else None
        elif input_state_id:
            try:
                state_id = resolve_id_to_int(input_state_id)
                state = await sync_to_async(State.objects.get)(id=state_id)
            except (State.DoesNotExist, TypeError, ValueError, GraphQLError):
                raise GraphQLError("State not found.")

        await self._assert_links_are_the_events_own(
            event, job=job, retailer=retailer, ambassador=ambassador,
            own_name=not staff_edit,
        )

        # Approval is NEVER set on create/update submit — use
        # approveCustomRecap. Ignore any `approved` input on this path.
        if editing_ambassador is not None and self.input.files is not None:
            pending_update_files = (
                (self.input.files.add or [])
                if is_mobile_input
                else list(self.input.files)
            )
            if pending_update_files:
                await sync_to_async(_assert_ba_recap_no_multiple_receipts)(
                    event,
                    pending_update_files,
                    user_id=getattr(self.user, "id", None),
                )

        @sync_to_async
        def update_custom_recap_transaction():
            with transaction.atomic():
                before = (
                    metric_edits.snapshot_custom_recap(custom_recap)
                    if staff_edit
                    else None
                )
                custom_recap.name = self.input.name
                custom_recap.event = event
                custom_recap.custom_recap_template = custom_recap_template
                # Preserve the saved value when the input omits it. A plain
                # assignment nulled a manually-entered Total Engagements anytime
                # an edit left this field out of the payload (e.g. toggling
                # Corporate Card on the detail view) — the "24 disappeared after
                # I edited/approved" bug. None == "not provided / keep current";
                # the editor sends a number to change it.
                if self.input.total_engagements is not None:
                    custom_recap.total_engagements = self.input.total_engagements
                custom_recap.updated_by = self.user
                custom_recap.tenant_id = event.tenant_id

                if is_mobile_input or input_timezone_id is not None:
                    custom_recap.timezone = timezone
                if is_mobile_input or input_job_id is not None:
                    custom_recap.job = job
                if is_mobile_input or input_retailer_id is not None:
                    custom_recap.retailer = retailer
                if is_mobile_input or input_ambassador_id is not None:
                    custom_recap.ambassador = ambassador
                if is_mobile_input or input_location_id is not None:
                    custom_recap.location = location
                if is_mobile_input or input_state_id is not None:
                    custom_recap.state = state
                if self.input.filling_for_ambassador is not None:
                    custom_recap.filling_for_ambassador = (
                        self.input.filling_for_ambassador
                    )
                if self.input.late is not None:
                    custom_recap.late = self.input.late
                if self.input.incomplete is not None:
                    custom_recap.incomplete = self.input.incomplete
                if self.input.used_corpo_card is not None:
                    custom_recap.used_corpo_card = self.input.used_corpo_card
                # external_ba_name: only touch when explicitly provided.
                # A resolved ambassador FK set in this same update wins —
                # clear the write-in so a real Spark BA takes precedence.
                external_ba_name = getattr(self.input, "external_ba_name", None)
                if external_ba_name is not None:
                    val = external_ba_name.strip()
                    custom_recap.external_ba_name = val or None
                if (
                    input_ambassador_id is not None or is_mobile_input
                ) and ambassador is not None:
                    custom_recap.external_ba_name = None
                if editing_ambassador is not None:
                    # An ambassador's edit leaves it in their own name.
                    custom_recap.ambassador = editing_ambassador
                    custom_recap.external_ba_name = None

                custom_recap.save()

                if self.input.custom_field_values is not None:
                    final_custom_field_value_ids: list[int] = []
                    seen_custom_field_value_ids: set[int] = set()
                    seen_custom_field_ids: set[int] = set()

                    for custom_field_value_input in self.input.custom_field_values:
                        custom_field = None
                        custom_field_value = None

                        if custom_field_value_input.custom_field_value_id not in (
                            None,
                            "",
                        ):
                            try:
                                custom_field_value_id = resolve_id_to_int(
                                    custom_field_value_input.custom_field_value_id
                                )
                            except (TypeError, ValueError, GraphQLError):
                                raise GraphQLError(
                                    "Invalid custom field value ID: "
                                    f"{custom_field_value_input.custom_field_value_id}"
                                )

                            if custom_field_value_id in seen_custom_field_value_ids:
                                raise GraphQLError(
                                    "Duplicate custom field value in the input."
                                )
                            seen_custom_field_value_ids.add(custom_field_value_id)

                            custom_field_value = (
                                models.CustomFieldValue.objects.select_related(
                                    "custom_field"
                                )
                                .filter(
                                    id=custom_field_value_id,
                                    custom_recap=custom_recap,
                                )
                                .first()
                            )
                            if (
                                not custom_field_value
                                or custom_field_value.custom_field.custom_recap_template_id
                                != custom_recap_template.id
                            ):
                                raise GraphQLError(
                                    "Custom field value not found for the selected custom recap."
                                )

                            custom_field = custom_field_value.custom_field
                            if custom_field_value_input.custom_field_id not in (
                                None,
                                "",
                            ):
                                try:
                                    custom_field_id = resolve_id_to_int(
                                        custom_field_value_input.custom_field_id
                                    )
                                except (TypeError, ValueError, GraphQLError):
                                    raise GraphQLError(
                                        "Invalid custom field ID: "
                                        f"{custom_field_value_input.custom_field_id}"
                                    )
                                if custom_field_id != custom_field.id:
                                    raise GraphQLError(
                                        "Custom field ID does not match the custom field value."
                                    )
                        else:
                            if custom_field_value_input.custom_field_id in (None, ""):
                                raise GraphQLError(
                                    "customFieldId is required when "
                                    "customFieldValueId is not provided."
                                )

                            try:
                                custom_field_id = resolve_id_to_int(
                                    custom_field_value_input.custom_field_id
                                )
                            except (TypeError, ValueError, GraphQLError):
                                raise GraphQLError(
                                    "Invalid custom field ID: "
                                    f"{custom_field_value_input.custom_field_id}"
                                )

                            custom_field = (
                                models.CustomField.objects.select_related(
                                    "custom_field_type", "recap_section"
                                )
                                .filter(
                                    id=custom_field_id,
                                    custom_recap_template_id=custom_recap_template.id,
                                )
                                .first()
                            )
                            if not custom_field:
                                raise GraphQLError(
                                    "Custom field not found for the selected template."
                                )

                            existing_values = list(
                                models.CustomFieldValue.objects.filter(
                                    custom_recap=custom_recap,
                                    custom_field=custom_field,
                                )[:2]
                            )
                            if len(existing_values) > 1:
                                raise GraphQLError(
                                    "Multiple custom field values found for the "
                                    "selected custom field."
                                )
                            if existing_values:
                                custom_field_value = existing_values[0]

                        if custom_field.id in seen_custom_field_ids:
                            raise GraphQLError("Duplicate custom field in the input.")
                        seen_custom_field_ids.add(custom_field.id)

                        field_type_name = (
                            getattr(
                                getattr(custom_field, "custom_field_type", None),
                                "name",
                                "",
                            )
                            or ""
                        )
                        previous_value = (
                            custom_field_value.value if custom_field_value else None
                        )
                        # Only validate values staff actually changed — legacy
                        # BA free text in untouched fields must not block a save.
                        if staff_edit and (custom_field_value_input.value or "").strip() != (
                            previous_value or ""
                        ).strip():
                            metric_edits.validate_number_field(
                                custom_field.name,
                                field_type_name,
                                custom_field_value_input.value,
                            )

                        try:
                            stored_value = guard_spend_amount(
                                custom_field.name,
                                field_type_name,
                                custom_field_value_input.value,
                                previous=previous_value,
                            )
                            # Edits of recaps filed before the sign-off existed
                            # may leave it blank. A drawn signature still has
                            # to be a real stroke.
                            stored_value = stored_signoff_value(
                                custom_field,
                                stored_value,
                                enforce_required=False,
                            )
                        except SpendAmountNeedsCents as exc:
                            raise GraphQLError(str(exc)) from exc
                        except SignoffIncomplete as exc:
                            raise GraphQLError(str(exc)) from exc

                        if custom_field_value:
                            custom_field_value.value = stored_value
                            custom_field_value.updated_by = self.user
                            custom_field_value.save(
                                update_fields=["value", "updated_by", "updated_at"]
                            )
                        else:
                            custom_field_value = models.CustomFieldValue.objects.create(
                                custom_recap=custom_recap,
                                custom_field=custom_field,
                                value=stored_value,
                                created_by=self.user,
                            )
                        final_custom_field_value_ids.append(custom_field_value.id)

                    custom_field_values_to_delete = (
                        models.CustomFieldValue.objects.filter(
                            custom_recap=custom_recap
                        )
                    )
                    if final_custom_field_value_ids:
                        custom_field_values_to_delete = (
                            custom_field_values_to_delete.exclude(
                                id__in=final_custom_field_value_ids
                            )
                        )
                    custom_field_values_to_delete.delete()

                    from recaps.types import _consumers_sampled_from_fields

                    # Same rule as create: never clobber an explicit
                    # totalEngagements the admin just typed in Metrics.
                    # RecapCustomView always round-trips customFieldValues on
                    # Save, so without this gate a consumers-interacted custom
                    # field (e.g. Brew Dr 4300) silently wins over 7500.
                    sampled = _consumers_sampled_from_fields(
                        [
                            (cfv.custom_field.name, cfv.value)
                            for cfv in models.CustomFieldValue.objects.filter(
                                custom_recap=custom_recap
                            ).select_related("custom_field")
                        ]
                    )
                    if (
                        sampled is not None
                        and self.input.total_engagements is None
                    ):
                        custom_recap.total_engagements = sampled
                        custom_recap.save(
                            update_fields=["total_engagements", "updated_at"]
                        )

                if self.input.product_samples is not None:
                    models.CustomRecapProductSample.objects.filter(
                        custom_recap=custom_recap
                    ).delete()
                    for sample in self.input.product_samples:
                        if not self._has_complete_product_sample(sample):
                            continue
                        try:
                            product_id = resolve_id_to_int(sample.product_id)
                            models.CustomRecapProductSample.objects.create(
                                custom_recap=custom_recap,
                                created_by=self.user,
                                product_id=product_id,
                                quantity=sample.quantity,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError(
                                f"Invalid product ID: {sample.product_id}"
                            )

                if self.input.sales_performance is not None:
                    models.CustomRecapSalePerformance.objects.filter(
                        custom_recap=custom_recap
                    ).delete()
                    for sale in self.input.sales_performance:
                        if not self._has_complete_sales_performance(sale):
                            continue
                        try:
                            product_id = resolve_id_to_int(sale.product_id)
                            type_of_good_id = resolve_id_to_int(sale.type_of_good_id)
                            models.CustomRecapSalePerformance.objects.create(
                                custom_recap=custom_recap,
                                created_by=self.user,
                                product_id=product_id,
                                type_of_good_id=type_of_good_id,
                                price=sale.price,
                            )
                        except (TypeError, ValueError, GraphQLError):
                            raise GraphQLError("Invalid product or type of good ID")

                removed_blob_names: list[str] = []
                if self.input.files is not None:
                    existing_files = list(
                        models.CustomRecapFile.objects.filter(custom_recap=custom_recap)
                    )
                    if is_mobile_input:
                        files_to_add = self.input.files.add or []
                        file_ids_to_remove = self.input.files.remove or []

                        files_to_delete: list[models.CustomRecapFile] = []
                        for file_id in file_ids_to_remove:
                            try:
                                file_int_id = resolve_id_to_int(file_id)
                            except (TypeError, ValueError, GraphQLError):
                                raise GraphQLError(f"Invalid file ID: {file_id}")
                            file_to_delete = next(
                                (
                                    file
                                    for file in existing_files
                                    if file.id == file_int_id
                                ),
                                None,
                            )
                            if not file_to_delete:
                                raise GraphQLError(
                                    f"Custom recap file not found for ID: {file_id}"
                                )
                            files_to_delete.append(file_to_delete)

                        if files_to_delete:
                            removed_blob_names = [
                                extract_blob_name_from_url(str(file.url))
                                for file in files_to_delete
                            ]
                            models.CustomRecapFile.objects.filter(
                                id__in=[file.id for file in files_to_delete]
                            ).delete()

                        mobile_thumb_blobs: list[str] = []
                        for file_input in files_to_add:
                            file_url = file_input.file
                            blob_name = extract_blob_name_from_url(file_url)
                            if not blob_name:
                                raise GraphQLError("Invalid custom recap file path.")

                            file_type = None
                            if file_input.file_type_id not in (None, ""):
                                try:
                                    file_type_id = resolve_id_to_int(
                                        file_input.file_type_id
                                    )
                                    file_type = FileType.objects.get(id=file_type_id)
                                except (
                                    FileType.DoesNotExist,
                                    TypeError,
                                    ValueError,
                                    GraphQLError,
                                ):
                                    raise GraphQLError("File type not found.")
                            if not file_type:
                                file_type = FileType.objects.first()
                            if not file_type:
                                raise GraphQLError("No file type available.")

                            # Mobile-added new file: resolve through the shared
                            # tenant-aware resolver so positional "1"/"2"
                            # sentinels map to this tenant's photos/receipts by
                            # name (CustomRecap carries a direct tenant FK).
                            file_recap_category = _resolve_file_recap_category(
                                file_input.file_recap_category_id,
                                tenant_id=getattr(custom_recap, "tenant_id", None),
                            )

                            models.CustomRecapFile.objects.create(
                                name=f"Custom recap file for {self.input.name}",
                                url=blob_name,
                                file_type=file_type,
                                file_recap_category=file_recap_category,
                                custom_recap=custom_recap,
                                approved=False,
                                created_by=self.user,
                            )
                            if heic_conversion.is_heic_blob(blob_name):
                                heic_conversion.schedule_jpg_sibling_blob(blob_name)
                            else:
                                mobile_thumb_blobs.append(blob_name)
                        if mobile_thumb_blobs:
                            from utils.thumb_views import schedule_photo_thumbs

                            schedule_photo_thumbs(mobile_thumb_blobs)
                    else:
                        blob_to_file = {
                            extract_blob_name_from_url(str(file.url)): file
                            for file in existing_files
                            if extract_blob_name_from_url(str(file.url))
                        }

                        final_files: list[models.CustomRecapFile] = []
                        updated_thumb_blobs: list[str] = []
                        for file_input in self.input.files:
                            file_url = file_input.file
                            blob_name = extract_blob_name_from_url(file_url)
                            if not blob_name:
                                raise GraphQLError("Invalid custom recap file path.")

                            if blob_name in blob_to_file:
                                existing_file = blob_to_file.pop(blob_name)
                                updated_fields = []

                                if file_input.file_type_id not in (None, ""):
                                    try:
                                        file_type_id = resolve_id_to_int(
                                            file_input.file_type_id
                                        )
                                        file_type = FileType.objects.get(
                                            id=file_type_id
                                        )
                                    except (
                                        FileType.DoesNotExist,
                                        TypeError,
                                        ValueError,
                                        GraphQLError,
                                    ):
                                        raise GraphQLError("File type not found.")
                                    if existing_file.file_type_id != file_type.id:
                                        existing_file.file_type = file_type
                                        updated_fields.append("file_type")

                                if file_input.file_recap_category_id not in (None, ""):
                                    # EXPLICIT PK, not a role marker — the id
                                    # was read back off the file it belongs to.
                                    # Tenant-scoped, no sentinel interpretation,
                                    # so a tenant category that happens to be
                                    # PK 1 or 2 survives the round trip.
                                    file_recap_category = (
                                        _resolve_explicit_file_recap_category(
                                            file_input.file_recap_category_id,
                                            tenant_id=getattr(
                                                custom_recap, "tenant_id", None
                                            ),
                                        )
                                    )
                                    if file_recap_category is None:
                                        # Foreign/legacy id echoed back at us —
                                        # leave the file's category alone rather
                                        # than re-writing another tenant's row
                                        # onto it (the old global lookup) or
                                        # failing the whole save.
                                        logger.warning(
                                            "update_custom_recap: unresolvable "
                                            "file category %r for tenant %s; "
                                            "leaving file %s as-is",
                                            file_input.file_recap_category_id,
                                            getattr(custom_recap, "tenant_id", None),
                                            existing_file.id,
                                        )
                                    elif (
                                        existing_file.file_recap_category_id
                                        != file_recap_category.id
                                    ):
                                        existing_file.file_recap_category = (
                                            file_recap_category
                                        )
                                        updated_fields.append("file_recap_category")

                                if updated_fields:
                                    existing_file.save(update_fields=updated_fields)
                                final_files.append(existing_file)
                                continue

                            file_type = None
                            if file_input.file_type_id not in (None, ""):
                                try:
                                    file_type_id = resolve_id_to_int(
                                        file_input.file_type_id
                                    )
                                    file_type = FileType.objects.get(id=file_type_id)
                                except (
                                    FileType.DoesNotExist,
                                    TypeError,
                                    ValueError,
                                    GraphQLError,
                                ):
                                    raise GraphQLError("File type not found.")
                            if not file_type:
                                file_type = FileType.objects.first()
                            if not file_type:
                                raise GraphQLError("No file type available.")

                            # New file added during a (non-mobile) update:
                            # resolve through the shared tenant-aware resolver so
                            # positional "1"/"2" sentinels map to this tenant's
                            # photos/receipts by name.
                            file_recap_category = _resolve_file_recap_category(
                                file_input.file_recap_category_id,
                                tenant_id=getattr(custom_recap, "tenant_id", None),
                            )

                            custom_recap_file = models.CustomRecapFile.objects.create(
                                name=f"Custom recap file for {self.input.name}",
                                url=blob_name,
                                file_type=file_type,
                                file_recap_category=file_recap_category,
                                custom_recap=custom_recap,
                                approved=False,
                                created_by=self.user,
                            )
                            if heic_conversion.is_heic_blob(blob_name):
                                heic_conversion.schedule_jpg_sibling_blob(blob_name)
                            else:
                                updated_thumb_blobs.append(blob_name)
                            final_files.append(custom_recap_file)
                        if updated_thumb_blobs:
                            from utils.thumb_views import schedule_photo_thumbs

                            schedule_photo_thumbs(updated_thumb_blobs)

                        removed_files = list(blob_to_file.values())
                        if removed_files:
                            removed_blob_names = [
                                extract_blob_name_from_url(str(file.url))
                                for file in removed_files
                            ]
                            models.CustomRecapFile.objects.filter(
                                id__in=[file.id for file in removed_files]
                            ).delete()

                if staff_edit:
                    edit_changes.extend(
                        metric_edits.diff_snapshots(
                            before, metric_edits.snapshot_custom_recap(custom_recap)
                        )
                    )
                    if edit_changes:
                        metric_edits.record_edits(
                            changes=edit_changes,
                            user=self.user,
                            reason=getattr(self.input, "edit_reason", None),
                            custom_recap=custom_recap,
                        )

                if editing_ambassador is not None:
                    _assert_ba_recap_has_receipt(custom_recap, event)

                return custom_recap, removed_blob_names

        custom_recap, removed_blob_names = await update_custom_recap_transaction()
        for blob_name in removed_blob_names:
            if blob_name:
                delete_blob(blob_name)
        if edit_changes:
            await sync_to_async(metric_edits.refresh_after_edit)(custom_recap)
        await sync_to_async(refresh_saved_text)(custom_recap)
        try:
            from events.recap_store_geocoder import schedule_event_store_resolution

            await sync_to_async(schedule_event_store_resolution, thread_sensitive=True)(
                getattr(custom_recap, "event_id", None)
            )
        except Exception:  # noqa: BLE001
            logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 2702", exc_info=True)
        return custom_recap

    async def create_custom_field(self) -> models.CustomField:
        """Create a custom field."""
        if not isinstance(self.input, inputs.CreateCustomFieldInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_template_id = resolve_id_to_int(
                self.input.custom_recap_template_id
            )
            custom_recap_template = await sync_to_async(
                models.CustomRecapTemplate.objects.get
            )(id=custom_recap_template_id)
        except (
            models.CustomRecapTemplate.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap template not found.")

        try:
            custom_field_type_id = resolve_id_to_int(self.input.custom_field_type_id)
            custom_field_type = await sync_to_async(
                models.CustomRecapFieldType.objects.get
            )(id=custom_field_type_id)
        except (
            models.CustomRecapFieldType.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom field type not found.")

        try:
            recap_section_id = resolve_id_to_int(self.input.recap_section_id)
            recap_section = await sync_to_async(models.RecapSection.objects.get)(
                id=recap_section_id
            )
        except (models.RecapSection.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap section not found.")

        if recap_section.tenant_id != custom_recap_template.tenant_id:
            raise GraphQLError("Recap section does not belong to the template tenant.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap_template.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Custom recap template",
        )

        @sync_to_async
        def create_custom_field_transaction():
            with transaction.atomic():
                custom_field = models.CustomField.objects.create(
                    name=self.input.name,
                    custom_recap_template=custom_recap_template,
                    custom_field_type=custom_field_type,
                    recap_section=recap_section,
                    created_by=self.user,
                    required=bool(self.input.required),
                    options=list(self.input.options or []),
                    placeholder=(self.input.placeholder or "")
                    if self.input.placeholder is not None
                    else "",
                    order=self.input.order if self.input.order is not None else 0,
                )
                return custom_field

        return await create_custom_field_transaction()

    async def update_custom_field(self) -> models.CustomField:
        """Update a custom field."""
        if not isinstance(self.input, inputs.UpdateCustomFieldInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_field_id = resolve_id_to_int(self.input.id)
            custom_field = await sync_to_async(
                models.CustomField.objects.select_related(
                    "custom_recap_template"
                ).get
            )(id=custom_field_id)
        except (models.CustomField.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom field not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_field.custom_recap_template.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Custom field",
        )

        try:
            custom_recap_template_id = resolve_id_to_int(
                self.input.custom_recap_template_id
            )
            custom_recap_template = await sync_to_async(
                models.CustomRecapTemplate.objects.get
            )(id=custom_recap_template_id)
        except (
            models.CustomRecapTemplate.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap template not found.")

        try:
            custom_field_type_id = resolve_id_to_int(self.input.custom_field_type_id)
            custom_field_type = await sync_to_async(
                models.CustomRecapFieldType.objects.get
            )(id=custom_field_type_id)
        except (
            models.CustomRecapFieldType.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom field type not found.")

        try:
            recap_section_id = resolve_id_to_int(self.input.recap_section_id)
            recap_section = await sync_to_async(models.RecapSection.objects.get)(
                id=recap_section_id
            )
        except (models.RecapSection.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap section not found.")

        if recap_section.tenant_id != custom_recap_template.tenant_id:
            raise GraphQLError("Recap section does not belong to the template tenant.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap_template.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Custom recap template",
        )

        @sync_to_async
        def update_custom_field_transaction():
            with transaction.atomic():
                custom_field.name = self.input.name
                custom_field.custom_recap_template = custom_recap_template
                custom_field.custom_field_type = custom_field_type
                custom_field.recap_section = recap_section
                custom_field.updated_by = self.user
                if self.input.required is not None:
                    custom_field.required = self.input.required
                if self.input.options is not None:
                    custom_field.options = list(self.input.options)
                if self.input.placeholder is not None:
                    custom_field.placeholder = self.input.placeholder
                if self.input.order is not None:
                    custom_field.order = self.input.order
                custom_field.save()
                return custom_field

        return await update_custom_field_transaction()

    async def create_custom_recap_template(self) -> models.CustomRecapTemplate:
        """Create a custom recap template."""
        if not isinstance(self.input, inputs.CreateCustomRecapTemplateInput):
            raise GraphQLError("Invalid input type.")

        try:
            event_type_id = resolve_id_to_int(self.input.event_type_id)
            event_type = await sync_to_async(EventType.objects.get)(id=event_type_id)
        except (EventType.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Event type not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            event_type.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Event type",
        )

        @sync_to_async
        def create_custom_recap_template_transaction():
            with transaction.atomic():
                custom_recap_template = models.CustomRecapTemplate.objects.create(
                    name=self.input.name,
                    event_type=event_type,
                    tenant_id=event_type.tenant_id,
                    product_samples=bool(self.input.product_samples),
                    sales_performance=bool(self.input.sales_performance),
                    layout=self.input.layout or {},
                    created_by=self.user,
                )
                self._create_custom_recap_template_fields(
                    custom_recap_template,
                    self.input.custom_fields,
                )
                return custom_recap_template

        return await create_custom_recap_template_transaction()

    async def remove_custom_field(self) -> models.CustomField:
        """Force-delete a CustomField from a template, optionally
        cascading its submitted values.

        Counterpart to the strict "Cannot remove custom fields that
        already have submitted values" guard in
        ``_sync_custom_recap_template_fields``. Used when an admin
        needs to retroactively prune a template (e.g. a duplicate
        metric that's distorting reports — Nevena's Austin Psych
        Festival report).
        """
        if not isinstance(self.input, inputs.RemoveCustomFieldInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_field_id = resolve_id_to_int(self.input.id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError(f"Invalid custom field ID: {self.input.id}")

        try:
            custom_field = await sync_to_async(
                models.CustomField.objects.select_related(
                    "custom_recap_template"
                ).get
            )(id=custom_field_id)
        except models.CustomField.DoesNotExist:
            raise GraphQLError("Custom field not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_field.custom_recap_template.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Custom field",
        )

        @sync_to_async
        def _delete():
            value_qs = models.CustomFieldValue.objects.filter(
                custom_field=custom_field
            )
            value_count = value_qs.count()
            if value_count and not self.input.delete_values:
                raise GraphQLError(
                    f"Field has {value_count} submitted value(s). "
                    "Pass deleteValues=true to remove the field and "
                    "cascade its values."
                )
            with transaction.atomic():
                if value_count:
                    value_qs.delete()
                custom_field.delete()
            return custom_field

        return await _delete()

    async def update_custom_recap_template(self) -> models.CustomRecapTemplate:
        """Update a custom recap template."""
        if not isinstance(self.input, inputs.UpdateCustomRecapTemplateInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_template_id = resolve_id_to_int(self.input.id)
            custom_recap_template = await sync_to_async(
                models.CustomRecapTemplate.objects.get
            )(id=custom_recap_template_id)
        except (
            models.CustomRecapTemplate.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap template not found.")

        try:
            event_type_id = resolve_id_to_int(self.input.event_type_id)
            event_type = await sync_to_async(EventType.objects.get)(id=event_type_id)
        except (EventType.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Event type not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap_template.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Custom recap template",
        )
        await self._assert_caller_authorized_for_recap_tenant(
            event_type.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Event type",
        )

        @sync_to_async
        def update_custom_recap_template_transaction():
            with transaction.atomic():
                custom_recap_template.name = self.input.name
                custom_recap_template.event_type = event_type
                custom_recap_template.tenant_id = event_type.tenant_id
                custom_recap_template.updated_by = self.user
                if self.input.product_samples is not None:
                    custom_recap_template.product_samples = self.input.product_samples
                if self.input.sales_performance is not None:
                    custom_recap_template.sales_performance = (
                        self.input.sales_performance
                    )
                if self.input.layout is not None:
                    custom_recap_template.layout = self.input.layout
                custom_recap_template.save()
                self._sync_custom_recap_template_fields(
                    custom_recap_template,
                    self.input.custom_fields,
                )
                return custom_recap_template

        return await update_custom_recap_template_transaction()

    async def create_custom_recap_field_type(self) -> models.CustomRecapFieldType:
        """Create a custom recap field type."""
        if not isinstance(self.input, inputs.CreateCustomRecapFieldTypeInput):
            raise GraphQLError("Invalid input type.")

        # Field types are a global catalog shared by every tenant.
        if not await self._caller_is_admin():
            raise GraphQLError("Only Spark admins can manage recap field types.")

        @sync_to_async
        def create_custom_recap_field_type_transaction():
            with transaction.atomic():
                custom_recap_field_type = models.CustomRecapFieldType.objects.create(
                    name=self.input.name,
                    created_by=self.user,
                )
                return custom_recap_field_type

        return await create_custom_recap_field_type_transaction()

    async def update_custom_recap_field_type(self) -> models.CustomRecapFieldType:
        """Update a custom recap field type."""
        if not isinstance(self.input, inputs.UpdateCustomRecapFieldTypeInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_field_type_id = resolve_id_to_int(self.input.id)
            custom_recap_field_type = await sync_to_async(
                models.CustomRecapFieldType.objects.get
            )(id=custom_recap_field_type_id)
        except (
            models.CustomRecapFieldType.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap field type not found.")

        # Field types are a global catalog shared by every tenant.
        if not await self._caller_is_admin():
            raise GraphQLError("Only Spark admins can manage recap field types.")

        @sync_to_async
        def update_custom_recap_field_type_transaction():
            with transaction.atomic():
                custom_recap_field_type.name = self.input.name
                custom_recap_field_type.updated_by = self.user
                custom_recap_field_type.save()
                return custom_recap_field_type

        return await update_custom_recap_field_type_transaction()

    async def create_recap_section(self) -> models.RecapSection:
        """Create a recap section."""
        if not isinstance(self.input, inputs.CreateRecapSectionInput):
            raise GraphQLError("Invalid input type.")

        try:
            tenant_id = resolve_id_to_int(self.input.tenant_id)
            tenant = await sync_to_async(Tenant.objects.get)(id=tenant_id)
        except (Tenant.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Tenant not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            tenant.id,
            action="modify",
            block_ambassadors=True,
            record_label="Tenant",
        )

        @sync_to_async
        def create_recap_section_transaction():
            with transaction.atomic():
                recap_section = models.RecapSection.objects.create(
                    name=self.input.name,
                    tenant=tenant,
                    created_by=self.user,
                    order=self.input.order if self.input.order is not None else 0,
                )
                return recap_section

        return await create_recap_section_transaction()

    async def update_recap_section(self) -> models.RecapSection:
        """Update a recap section."""
        if not isinstance(self.input, inputs.UpdateRecapSectionInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_section_id = resolve_id_to_int(self.input.id)
            recap_section = await sync_to_async(models.RecapSection.objects.get)(
                id=recap_section_id
            )
        except (models.RecapSection.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap section not found.")

        try:
            tenant_id = resolve_id_to_int(self.input.tenant_id)
            tenant = await sync_to_async(Tenant.objects.get)(id=tenant_id)
        except (Tenant.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Tenant not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            recap_section.tenant_id,
            action="modify",
            block_ambassadors=True,
            record_label="Recap section",
        )
        await self._assert_caller_authorized_for_recap_tenant(
            tenant.id,
            action="modify",
            block_ambassadors=True,
            record_label="Tenant",
        )

        @sync_to_async
        def update_recap_section_transaction():
            with transaction.atomic():
                recap_section.name = self.input.name
                recap_section.tenant = tenant
                recap_section.updated_by = self.user
                if self.input.order is not None:
                    recap_section.order = self.input.order
                recap_section.save()
                return recap_section

        return await update_recap_section_transaction()

    async def move_custom_field_to_section(self) -> models.CustomField:
        """Move a CustomField into a different RecapSection of the SAME
        template (template-structure edit).

        Reassigns ``CustomField.recap_section`` only — the field row and
        all ``CustomFieldValue`` rows captured for it are preserved (a
        pointer change, never delete+recreate, so no submitted answer is
        orphaned). The destination section must belong to the field's
        own template/tenant; cross-template / cross-tenant moves are
        rejected (a section reused by a *different* template is not a
        valid target). Tenant-scoped via the shared recap write gate.
        """
        if not isinstance(self.input, inputs.MoveCustomFieldToSectionInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_field_id = resolve_id_to_int(self.input.field_id)
            custom_field = await sync_to_async(
                models.CustomField.objects.select_related(
                    "custom_recap_template"
                ).get
            )(id=custom_field_id)
        except (models.CustomField.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom field not found.")

        try:
            recap_section_id = resolve_id_to_int(self.input.section_id)
            recap_section = await sync_to_async(models.RecapSection.objects.get)(
                id=recap_section_id
            )
        except (models.RecapSection.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap section not found.")

        # Tenant write gate — only an admin or a member of the field's
        # template tenant may restructure it. `custom_recap_template` is
        # select_related above so reading tenant_id here doesn't trip a
        # sync DB fetch inside the async resolver.
        await self._assert_caller_authorized_for_recap_tenant(
            custom_field.custom_recap_template.tenant_id,
            action="modify",
            record_label="Custom field",
        )

        # The destination section must belong to the SAME template as the
        # field. We anchor on the template (not just the tenant) because a
        # section is template-scoped via its fields; a section that only
        # other templates use — even in the same tenant — is not a valid
        # target. Checked by: does any CustomField of this template
        # already live in the target section? (Sections are created per
        # template in the builder, so every in-use section has >=1 field.)
        same_template = await sync_to_async(
            models.CustomField.objects.filter(
                custom_recap_template_id=custom_field.custom_recap_template_id,
                recap_section_id=recap_section.id,
            ).exists
        )()
        # A no-op move (field already in the target section) is allowed and
        # trivially same-template — short-circuit so it isn't rejected.
        if (
            recap_section.id != custom_field.recap_section_id
            and not same_template
        ):
            raise GraphQLError(
                "Target section does not belong to the same template as "
                "the field."
            )

        @sync_to_async
        def move_custom_field_transaction():
            with transaction.atomic():
                custom_field.recap_section = recap_section
                custom_field.updated_by = self.user
                # Pointer-only update: name / type / template / values
                # untouched, so captured CustomFieldValue rows are intact.
                custom_field.save(update_fields=["recap_section", "updated_by", "updated_at"])
                return custom_field

        return await move_custom_field_transaction()

    async def delete_recap_section(self) -> models.RecapSection:
        """Delete an EMPTY RecapSection (template-structure edit).

        Returns the deleted section instance (detached) so the caller can
        surface its uuid for a Relay store prune. Refuses if the section
        still has CustomField rows — the FE must move/remove those fields
        first (via moveCustomFieldToSection / removeCustomField) so
        deleting a section can never cascade away fields and their
        captured CustomFieldValue data. Tenant-scoped via the shared
        recap write gate against the section's own tenant.
        """
        if not isinstance(self.input, inputs.DeleteRecapSectionInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_section_id = resolve_id_to_int(self.input.section_id)
            recap_section = await sync_to_async(models.RecapSection.objects.get)(
                id=recap_section_id
            )
        except (models.RecapSection.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap section not found.")

        # Tenant write gate — RecapSection carries its own tenant FK
        # (it has no template FK), so authorize against that directly.
        await self._assert_caller_authorized_for_recap_tenant(
            recap_section.tenant_id,
            action="delete",
            record_label="Recap section",
        )

        @sync_to_async
        def delete_recap_section_transaction():
            with transaction.atomic():
                # Guard: refuse if any field still points at this section.
                # Re-checked inside the transaction so a concurrent
                # create_custom_field can't slip a field in after the read.
                field_count = models.CustomField.objects.filter(
                    recap_section=recap_section
                ).count()
                if field_count:
                    raise GraphQLError(
                        "Move or remove this section's fields before "
                        "deleting it."
                    )
                recap_section.delete()
                return recap_section

        return await delete_recap_section_transaction()

    async def _assert_caller_authorized_for_recap_tenant(
        self,
        tenant_id: int | None,
        *,
        action: str = "modify",
        block_ambassadors: bool = False,
        record_label: str = "Recap",
        recap: Any = None,
    ) -> None:
        """Authorize the current user to act on a recap owned by `tenant_id`.

        With `recap`, a login outside Ignite acts only on a recap it can open
        or filed itself, by the same rule as the recap pages.

        This is the cross-tenant write gate for the recap mutation cluster.
        The READ resolvers (recaps/customRecaps queries) are already tenant
        scoped; the *mutation* write path historically loaded a recap by raw
        PK gated only by StrictIsAuthenticated, so any authenticated user
        could approve / decline / edit / add-file-to another tenant's recap
        by guessing its global id (IDOR / cross-tenant write).

        Authorization mirrors the hardened `approve_request` / `decline_request`
        precedent (events.mutations) and the recaps-queries isolation sweep:
          - Admins (spark-admin / is_staff / is_superuser / any
            @igniteproductions.co email) may act in ANY tenant. We resolve
            this authoritatively via `resolve_request_user_access`, because
            the JWT request.user often does not hydrate its role FK / flags
            inside async resolvers (reading `user.role` directly returns
            empty and would deny genuine admins).
          - Optionally (approve/decline only) ambassadors are blocked
            outright — approval is an admin/client action, never a BA one
            (matches the `delete_request` / `approve_request` precedent).
          - Any other role (client, and BA on the mobile edit path) may act
            ONLY inside a tenant they belong to. `get_tenant` raises for a
            non-member, which we convert into a denial.

        Denial message posture (non-existence-leaking): a cross-tenant caller
        (or a recap whose tenant can't be resolved) is told the record was
        "not found" — never "you're not authorized for this tenant", which
        would confirm the record exists in some other brand. `record_label`
        picks the noun ("Recap" / "Custom recap") so the message matches the
        surface the caller hit. The ambassador-block path keeps its explicit
        "not authorized to {action} recaps" wording: that's a role limit, not
        a record-existence signal (a same-tenant BA legitimately sees it), so
        it leaks nothing about a specific recap.

        Raises GraphQLError when not allowed (the resolver converts that into
        a success=False response; nothing is mutated and we never 500).
        """
        user = self.user
        if user is None:
            raise GraphQLError("Authentication required.")

        # Admins (staff / superuser / spark-admin / @igniteproductions.co)
        # bypass the per-tenant check. Resolved from the DB row, not the
        # (often unhydrated) JWT user, so real admins aren't wrongly denied.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        if _is_admin_access(role_slug, is_staff, is_super, email):
            return

        if block_ambassadors and (
            role_slug == Role.AMBASSADOR_SLUG
            or getattr(user, "role_id", None) == ROLE_ID.Ambassadors
        ):
            raise GraphQLError(f"You are not authorized to {action} recaps.")

        # A recap with no resolvable tenant can't be ownership-checked; deny
        # rather than fall open (defensive — every recap has a tenant). Read
        # as "not found" so we don't hint that an unscopeable record exists.
        if tenant_id is None:
            raise GraphQLError(f"{record_label} not found.")

        # Non-admins may only act inside a tenant they belong to. get_tenant
        # raises Tenant.DoesNotExist for a non-member -> deny. Read as "not
        # found" (not "...for this tenant") so a cross-tenant probe can't
        # confirm the record exists under another brand.
        try:
            await sync_to_async(user.get_tenant)(tenant_id=tenant_id)
        except Exception:
            raise GraphQLError(f"{record_label} not found.")

        if recap is not None:
            from events.distributor_scope import works_shifts_only

            own_only = await sync_to_async(works_shifts_only)(user.pk, tenant_id)
            if not await sync_to_async(_opens_recap)(
                user, tenant_id, recap, own_only=own_only
            ):
                raise GraphQLError(f"{record_label} not found.")
            # By the brand of the recap, whatever brand the call names.
            await refuse_distributor_write(user, tenant_id, action)

    async def _assert_may_file_for(self, event, *, record_label: str = "Event"):
        """A recap is filed by Ignite staff, by one of the brand's own people,
        or by an ambassador booked on that event (walk-ups included)."""
        if await self._caller_is_admin():
            return
        user_id = getattr(self.user, "pk", None)
        if user_id is None or not await sync_to_async(_is_on_event)(user_id, event):
            raise GraphQLError(f"{record_label} not found.")

    async def _assert_links_are_the_events_own(
        self, event, *, job=None, retailer=None, ambassador=None, own_name=False
    ) -> None:
        """Outside Ignite, a recap names only its own brand's job, store and
        people: the reply reads every linked record back. An ambassador who is
        not also a client of the brand names only that shift's own job and
        themselves; ``own_name`` holds everyone else to their own name too."""
        if await self._caller_is_admin():
            return
        from events.distributor_scope import works_shifts_only
        from events.queries import user_on_tenant

        shifts_only = await sync_to_async(works_shifts_only)(
            self.user.pk, event.tenant_id
        )
        if job is not None and (
            job.tenant_id != event.tenant_id
            or (shifts_only and job.event_id != event.id)
        ):
            raise GraphQLError("Job not found.")
        if (
            retailer is not None
            and retailer.tenant_id != event.tenant_id
            and retailer.id != event.retailer_id
        ):
            raise GraphQLError("Retailer not found.")
        if (
            ambassador is not None
            and ambassador.user_id != self.user.pk
            and (
                own_name
                or shifts_only
                or not await sync_to_async(user_on_tenant)(
                    ambassador.user_id, event.tenant_id
                )
            )
        ):
            raise GraphQLError("Ambassador not found.")

    async def _caller_is_admin(self) -> bool:
        """True for Ignite staff (spark-admin / is_staff / @igniteproductions.co)."""
        if self.user is None:
            return False
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            self.user
        )
        return _is_admin_access(role_slug, is_staff, is_super, email)

    async def _caller_member_tenant_ids(self) -> set[int]:
        """Ids of every tenant the caller is an ACTIVE member of.

        Same membership rule `user.get_tenant(tenant_id=...)` applies
        (TenantedUser, is_active=True), resolved in one query so a bulk
        selection doesn't cost a query per recap.
        """
        user = self.user
        if user is None or getattr(user, "pk", None) is None:
            return set()

        @sync_to_async
        def _ids():
            return set(
                TenantedUser.objects.filter(
                    user_id=user.pk, is_active=True
                ).values_list("tenant_id", flat=True)
            )

        return await _ids()

    @staticmethod
    def _recap_within_tenants(recap, tenant_ids: set[int]) -> bool:
        """True when every tenant the recap resolves to is in `tenant_ids`.

        A recap's tenant is its event's tenant; CustomRecap also carries a
        direct tenant FK. Both must be allowed when both are set, and a
        recap with no resolvable tenant is denied rather than falling open.
        `event` must be select_related by the caller (async-safe read).
        """
        resolved = set()
        event = getattr(recap, "event", None)
        if event is not None and getattr(event, "tenant_id", None):
            resolved.add(event.tenant_id)
        own = getattr(recap, "tenant_id", None)
        if own:
            resolved.add(own)
        return bool(resolved) and resolved <= tenant_ids

    async def _caller_editing_ambassador(self):
        """The caller's Ambassador record IFF they're editing as a BA.

        Returns the `Ambassador` when the caller is a (non-admin) Brand
        Ambassador — used to enforce owner-only + approved-lock on recap
        edits regardless of which mutation/input variant they use. Returns
        None for admins / clients / RMM (unrestricted beyond the tenant
        gate) and for a BA with no Ambassador row. Resolved role is
        DB-authoritative (JWT user often unhydrated in async resolvers).
        """
        user = self.user
        if user is None:
            return None
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        if _is_admin_access(role_slug, is_staff, is_super, email):
            return None
        is_ambassador = (
            role_slug == Role.AMBASSADOR_SLUG
            or getattr(user, "role_id", None) == ROLE_ID.Ambassadors
        )
        if not is_ambassador:
            return None
        return await sync_to_async(Ambassador.objects.filter(user=user).first)()

    async def _assert_own_recap_if_ambassador(
        self, recap, tenant_id: int | None, *, message: str
    ) -> None:
        """An ambassador changes the files on their own recaps, nobody else's.

        Theirs is one that names them, or one they filed that names nobody.
        Everyone else, and an ambassador who is also a client of this brand,
        is held to the brand check alone.
        """
        from events.distributor_scope import brand_memberships

        user = self.user
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user
        )
        if role_slug != Role.AMBASSADOR_SLUG or _is_admin_access(
            role_slug, is_staff, is_super, email
        ):
            return

        def allowed():
            if recap.ambassador_id is None:
                own = recap.created_by_id == user.pk
            else:
                own = Ambassador.objects.filter(
                    id=recap.ambassador_id, user_id=user.pk
                ).exists()
            return own or brand_memberships(user).filter(tenant_id=tenant_id).exists()

        if not await sync_to_async(allowed)():
            raise GraphQLError(message)

    async def _assert_can_delete_recap(
        self, tenant_id: int, recap: Any, *, record_label: str = "Recap"
    ) -> None:
        """Authorize the current user to delete a recap in `tenant_id`.

        Mirrors the `delete_request` precedent (events.mutations):
          - Ambassadors are blocked outright.
          - admins (spark-admin / staff / superuser / @igniteproductions.co)
            may delete in any tenant.
          - any other role (client / RMM) may only delete inside a
            tenant they belong to.
        Raises GraphQLError when not allowed. `record_label` flows through to
        the shared gate's non-existence-leaking denial message.
        """
        await self._assert_caller_authorized_for_recap_tenant(
            tenant_id,
            action="delete",
            block_ambassadors=True,
            record_label=record_label,
            recap=recap,
        )

    async def delete_recap(self) -> models.Recap:
        """Delete a legacy Recap (tenant-scoped, admin-only).

        Returns the deleted recap instance (detached from the DB) so the
        caller can surface its uuid for a Relay store prune. Auth follows
        the `delete_request` precedent: ambassadors blocked, spark-admin
        anywhere, other roles only inside their own tenant.

        A real delete (not soft) — Recap has no archived_at column, and
        the user explicitly wants bad test recaps gone AND the event
        freed for a fresh recap. Child rows that FK to the recap with
        on_delete=RESTRICT (ConsumerEngagements, ProductSamples,
        SalesPerformance, ConsumerFeedback, AccountFeedback) are removed
        first so the parent delete doesn't trip the RESTRICT guard;
        RecapFile rows are detached (recap=None) to preserve the blobs.
        """
        if not isinstance(self.input, inputs.DeleteRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        # `event` is select_related above so reading event.tenant_id here
        # doesn't trigger a synchronous DB fetch in the async context.
        await self._assert_can_delete_recap(recap.event.tenant_id, recap)

        @sync_to_async
        def delete_recap_with_files():
            with transaction.atomic():
                # Drop child rows whose FK to Recap is on_delete=RESTRICT;
                # a bare recap.delete() would otherwise raise.
                models.ConsumerEngagements.objects.filter(recap=recap).delete()
                models.ProductSamples.objects.filter(recap=recap).delete()
                models.SalesPerformance.objects.filter(recap=recap).delete()
                models.ConsumerFeedback.objects.filter(recap=recap).delete()
                models.AccountFeedback.objects.filter(recap=recap).delete()
                # Detach recap files before deleting recap (keep the blobs).
                models.RecapFile.objects.filter(recap=recap).update(recap=None)
                # Delete the recap
                recap.delete()
            return recap

        return await delete_recap_with_files()

    async def delete_custom_recap(self) -> models.CustomRecap:
        """Delete a CustomRecap (tenant-scoped, admin-only).

        Custom-template counterpart to delete_recap. Returns the deleted
        instance so the caller can surface its uuid. Auth is identical
        (delete_request precedent). All child rows that FK to CustomRecap
        with on_delete=RESTRICT (CustomFieldValue, CustomRecapProductSample,
        CustomRecapSalePerformance) are removed first; CustomRecapFile rows
        are detached (custom_recap=None) so the GCS blobs survive.
        """
        if not isinstance(self.input, inputs.DeleteCustomRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=recap_id
            )
        except (
            models.CustomRecap.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Recap not found.")

        # CustomRecap carries its own tenant_id column (denormalized at
        # create time), so scope off that directly.
        await self._assert_can_delete_recap(
            recap.tenant_id, recap, record_label="Custom recap"
        )

        @sync_to_async
        def delete_custom_recap_with_children():
            with transaction.atomic():
                models.CustomFieldValue.objects.filter(
                    custom_recap=recap
                ).delete()
                models.CustomRecapProductSample.objects.filter(
                    custom_recap=recap
                ).delete()
                models.CustomRecapSalePerformance.objects.filter(
                    custom_recap=recap
                ).delete()
                # Detach files (keep the blobs in GCS for audit).
                models.CustomRecapFile.objects.filter(
                    custom_recap=recap
                ).update(custom_recap=None)
                recap.delete()
            return recap

        return await delete_custom_recap_with_children()

    async def add_recap_file(self) -> models.Recap:
        """Attach one already-uploaded blob to an existing recap.

        Safe, minimal counterpart to update_recap: creates a single
        RecapFile row pointing at `file`, linked to the recap. Does not
        touch products_sold / engagements / feedback / other files —
        so calling it to add a photo can't wipe recap data the way a
        partial update_recap would.
        """
        if not isinstance(self.input, inputs.AddRecapFileInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.recap_id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        # Cross-tenant write gate (Recap scopes tenant via its event). BAs
        # legitimately attach files to their own recaps (mobile), so
        # ambassadors are held to those rather than blocked.
        tenant_id = recap.event.tenant_id if recap.event_id else None
        await self._assert_caller_authorized_for_recap_tenant(
            tenant_id,
            action="attach files to",
            recap=recap,
        )
        await self._assert_own_recap_if_ambassador(
            recap, tenant_id, message="Recap not found."
        )

        blob_name = extract_blob_name_from_url(self.input.file)
        if not blob_name:
            raise GraphQLError("Invalid recap file path.")

        @sync_to_async
        def create_file():
            with transaction.atomic():
                file_type = None
                if self.input.file_type_id not in (None, ""):
                    try:
                        file_type = FileType.objects.get(
                            id=resolve_id_to_int(self.input.file_type_id)
                        )
                    except (
                        FileType.DoesNotExist,
                        TypeError,
                        ValueError,
                        GraphQLError,
                    ):
                        raise GraphQLError("File type not found.")
                # Default to the first FileType — mirrors create_recap's
                # behavior so a caller that omits the id still works.
                if not file_type:
                    file_type = FileType.objects.first()
                if not file_type:
                    raise GraphQLError(
                        "No file type available. Please create a file type first."
                    )

                # Resolve through the shared tenant-aware resolver so the
                # positional "1"/"2" sentinels the upload widget sends map to
                # this recap's tenant's own photos/receipts categories by name
                # (Recap has no direct tenant FK — it scopes through the event).
                file_recap_category = _resolve_file_recap_category(
                    self.input.file_recap_category_id,
                    tenant_id=getattr(recap.event, "tenant_id", None),
                )

                recap_file = models.RecapFile(
                    name=f"Recap file for {recap.name}",
                    file=blob_name,
                    file_type=file_type,
                    file_recap_category=file_recap_category,
                    recap=recap,
                    approved=False,
                    created_by=self.user,
                )
                recap_file.save()

                # HEIC sibling generation (mirrors create_recap): if the
                # attached blob is .heic/.heif, server-convert it to a
                # .jpg sibling RecapFile row so the recap-list hero picker
                # and Files grid render it without the in-browser libheif
                # fallback. Best-effort — failures log + keep the HEIC.
                if heic_conversion.is_heic_blob(blob_name):
                    heic_conversion.schedule_jpg_sibling(
                        heic_blob_name=blob_name,
                        recap_id=recap.id,
                        file_type=file_type,
                        file_recap_category=file_recap_category,
                        created_by=self.user,
                    )
                else:
                    from utils.thumb_views import schedule_photo_thumbs

                    schedule_photo_thumbs([blob_name])
                return recap

        return await create_file()

    async def add_custom_recap_file(self) -> models.CustomRecap:
        """Attach one already-uploaded blob to an existing custom recap.

        Custom-template counterpart to add_recap_file. Creates a single
        CustomRecapFile row (url=blob) linked to the custom recap; does
        not touch field values or the rest of the file set, so adding a
        photo can't wipe recap data the way a partial update_custom_recap
        would.
        """
        if not isinstance(self.input, inputs.AddCustomRecapFileInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.custom_recap_id)
            custom_recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=custom_recap_id
            )
        except (
            models.CustomRecap.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Custom recap not found.")

        # Cross-tenant write gate. CustomRecap carries a direct tenant FK.
        # BAs legitimately attach files to their own recaps (mobile), so
        # ambassadors are held to those rather than blocked.
        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="attach files to",
            record_label="Custom recap",
            recap=custom_recap,
        )
        await self._assert_own_recap_if_ambassador(
            custom_recap,
            custom_recap.tenant_id,
            message="Custom recap not found.",
        )

        blob_name = extract_blob_name_from_url(self.input.file)
        if not blob_name:
            raise GraphQLError("Invalid recap file path.")

        @sync_to_async
        def create_file():
            with transaction.atomic():
                file_type = None
                if self.input.file_type_id not in (None, ""):
                    try:
                        file_type = FileType.objects.get(
                            id=resolve_id_to_int(self.input.file_type_id)
                        )
                    except (
                        FileType.DoesNotExist,
                        TypeError,
                        ValueError,
                        GraphQLError,
                    ):
                        raise GraphQLError("File type not found.")
                # Default to the first FileType — mirrors create_custom_recap
                # so a caller that omits the id still works.
                if not file_type:
                    file_type = FileType.objects.first()
                if not file_type:
                    raise GraphQLError(
                        "No file type available. Please create a file type first."
                    )

                # Resolve through the shared tenant-aware resolver so the
                # positional "1"/"2" sentinels map to this custom recap's
                # tenant's own photos/receipts categories by name (CustomRecap
                # carries a direct tenant FK).
                file_recap_category = _resolve_file_recap_category(
                    self.input.file_recap_category_id,
                    tenant_id=getattr(custom_recap, "tenant_id", None),
                )

                models.CustomRecapFile.objects.create(
                    name=f"Custom recap file for {custom_recap.name}",
                    url=blob_name,
                    file_type=file_type,
                    file_recap_category=file_recap_category,
                    custom_recap=custom_recap,
                    approved=False,
                    created_by=self.user,
                )
                # HEIC → JPG sibling blob so the gallery renders a plain
                # <img> (displayUrl rewrites .heic→.jpg when present).
                if heic_conversion.is_heic_blob(blob_name):
                    heic_conversion.schedule_jpg_sibling_blob(blob_name)
                else:
                    from utils.thumb_views import schedule_photo_thumbs

                    schedule_photo_thumbs([blob_name])
                return custom_recap

        return await create_file()

    async def remove_recap_file(self) -> models.Recap:
        """Detach + delete one file from a recap, return the parent recap.

        The explicit "remove this photo from the recap" action. Unlike
        delete_recap_file (which guards against deleting recap-linked
        files), this deletes the linked RecapFile row and its GCS blob,
        then returns the parent recap so the client can re-render the
        file grid from the mutation response (no refetch needed).
        """
        if not isinstance(self.input, inputs.RemoveRecapFileInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_file_id = resolve_id_to_int(self.input.id)
            recap_file = await sync_to_async(
                models.RecapFile.objects.select_related("recap__event").get
            )(id=recap_file_id)
        except (models.RecapFile.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap file not found.")

        recap_id = recap_file.recap_id
        if not recap_id:
            raise GraphQLError("This file isn't attached to a recap.")

        # Cross-tenant write gate (delete of a recap-linked file + its blob).
        # Tenant scopes through recap.event; recap__event is select_related
        # above. BAs may remove files from their own recaps (mobile), so
        # ambassadors are held to those rather than blocked.
        tenant_id = (
            recap_file.recap.event.tenant_id
            if recap_file.recap and recap_file.recap.event_id
            else None
        )
        await self._assert_caller_authorized_for_recap_tenant(
            tenant_id,
            action="remove files from",
            recap=recap_file.recap,
        )
        await self._assert_own_recap_if_ambassador(
            recap_file.recap, tenant_id, message="Recap not found."
        )

        @sync_to_async
        def remove():
            with transaction.atomic():
                blob_name = extract_blob_name_from_url(str(recap_file.file))
                recap_file.delete()
                recap = models.Recap.objects.get(id=recap_id)
                return recap, blob_name

        recap, blob_name = await remove()
        # Delete the GCS object outside the transaction — if it fails the
        # DB row is already gone, which is the user-visible outcome they
        # asked for; an orphaned blob is harmless and swept later.
        if blob_name:
            try:
                delete_blob(blob_name)
            except Exception:
                logger.exception(
                    "remove_recap_file: blob delete failed for %s", blob_name
                )
        return recap

    async def delete_custom_recap_file(self) -> models.CustomRecap:
        """Remove one file from a CustomRecap's Evidences gallery.

        Custom-template counterpart to remove_recap_file. Hard-deletes the
        CustomRecapFile row so a misfiled image (e.g. a receipt that landed
        under "Table setup") can be removed, then returns the parent custom
        recap so the client re-renders the gallery from the response.

        Unlike remove_recap_file, the GCS blob is LEFT in place (audit /
        recoverability) — only the DB row is removed. Auth mirrors
        delete_custom_recap: ambassadors blocked, spark-admin anywhere,
        other roles only inside their own tenant.
        """
        if not isinstance(self.input, inputs.DeleteCustomRecapFileInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_file_id = resolve_id_to_int(self.input.id)
            recap_file = await sync_to_async(
                models.CustomRecapFile.objects.select_related("custom_recap").get
            )(id=recap_file_id)
        except (
            models.CustomRecapFile.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Recap file not found.")

        custom_recap = recap_file.custom_recap
        if custom_recap is None:
            raise GraphQLError("This file isn't attached to a custom recap.")

        # CustomRecap carries its own denormalized tenant_id — scope off it.
        await self._assert_can_delete_recap(custom_recap.tenant_id, custom_recap)

        @sync_to_async
        def remove():
            with transaction.atomic():
                recap_file.delete()
            return models.CustomRecap.objects.get(id=custom_recap.id)

        return await remove()

    async def recategorize_custom_recap_file(self) -> models.CustomRecap:
        """Move one CustomRecapFile into a target FileRecapCategory bucket.

        Ignite staff/admin-only and strictly tenant-scoped:
          - Ambassadors are rejected outright.
          - Brand clients are rejected (cross-tenant probes receive the
            non-existence-leaking "Custom recap not found." denial, and
            same-tenant brand clients receive "Only Ignite staff can
            recategorize recap files.").
          - When ``category_id`` is provided, it MUST belong to the custom
            recap's tenant (cross-tenant or missing category IDs are rejected).
          - Otherwise ``category_name`` must be non-empty (<= 100 chars) and
            resolves case-insensitively on the recap's tenant, creating a
            tenant-scoped ``FileRecapCategory`` when none matches yet.
          - Runs DB work off-thread via ``run_offthread`` inside
            ``transaction.atomic()`` and returns the parent ``CustomRecap``.
        """
        if not isinstance(self.input, inputs.RecategorizeCustomRecapFileInput):
            raise GraphQLError("Invalid input type.")

        from utils.db import run_offthread

        recap_file = await run_offthread(
            _find_custom_recap_file_by_flexible_id, self.input.id
        )
        if recap_file is None:
            raise GraphQLError("Recap file not found.")

        custom_recap = recap_file.custom_recap
        if custom_recap is None:
            raise GraphQLError("This file isn't attached to a custom recap.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="recategorize files on",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )
        if not await self._caller_is_admin():
            raise GraphQLError("Only Ignite staff can recategorize recap files.")

        tenant_id = custom_recap.tenant_id
        if tenant_id is None:
            raise GraphQLError("Custom recap not found.")

        raw_cat_id = self.input.category_id
        has_cat_id = raw_cat_id is not None and str(raw_cat_id).strip() != ""
        clean_name = (self.input.category_name or "").strip()

        if not has_cat_id:
            if not clean_name:
                raise GraphQLError("Category name is required.")
            if len(clean_name) > 100:
                raise GraphQLError(
                    "Category name must be 100 characters or fewer."
                )

        old_cat_name = getattr(recap_file.file_recap_category, "name", None)
        actor = self.user if getattr(self.user, "pk", None) else None

        def _apply() -> tuple[models.CustomRecap, str]:
            with transaction.atomic():
                if has_cat_id:
                    category = _find_tenant_file_category_by_flexible_id(
                        raw_cat_id, tenant_id=tenant_id
                    )
                    if category is None:
                        raise GraphQLError("File category not found.")
                else:
                    category = (
                        models.FileRecapCategory.objects.filter(
                            tenant_id=tenant_id, name__iexact=clean_name
                        )
                        .order_by("id")
                        .first()
                    )
                    if category is None:
                        category = models.FileRecapCategory.objects.create(
                            tenant_id=tenant_id,
                            name=clean_name,
                            created_by=actor,
                            updated_by=actor,
                        )

                file_row = models.CustomRecapFile.objects.select_for_update().get(
                    id=recap_file.id
                )
                file_row.file_recap_category = category
                file_row.updated_by = actor
                file_row.save(
                    update_fields=[
                        "file_recap_category",
                        "updated_by",
                        "updated_at",
                    ]
                )
                parent = models.CustomRecap.objects.get(id=custom_recap.id)
                return parent, category.name

        updated_recap, new_cat_name = await run_offthread(_apply)
        logger.info(
            "recategorize_custom_recap_file: actor=%s file_id=%s custom_recap_id=%s tenant_id=%s old_category=%r new_category=%r",
            getattr(actor, "id", None),
            recap_file.id,
            custom_recap.id,
            tenant_id,
            old_cat_name,
            new_cat_name,
        )
        return updated_recap

    async def set_custom_recap_file_category(self) -> models.CustomRecap:
        """Move one CustomRecapFile into a different section.

        Re-files a clumped/miscategorized image — e.g. a receipt the
        Connecteam import left uncategorized — into the tenant's Receipts
        (or any) section without re-uploading. The recap view groups files
        by category, so the file re-groups immediately. Returns the parent
        custom recap.

        `file_recap_category_id` resolves through the shared tenant-aware
        resolver (real id, "1"/"2" sentinels, or null → uncategorized).
        Auth mirrors add_custom_recap_file — foreign-tenant access blocked.

        ROLE SENTINEL + NAME site. RecapCustomView's upload / "Move to…"
        dropdowns now list the tenant's real FileRecapCategory names (including
        Torch "Product Spend"). Values arrive as category NAMES (or legacy
        "1"/"2" role markers); `_resolve_file_recap_category` resolves both.
        """
        if not isinstance(self.input, inputs.SetCustomRecapFileCategoryInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_file_id = resolve_id_to_int(self.input.id)
            recap_file = await sync_to_async(
                models.CustomRecapFile.objects.select_related("custom_recap").get
            )(id=recap_file_id)
        except (
            models.CustomRecapFile.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            raise GraphQLError("Recap file not found.")

        custom_recap = recap_file.custom_recap
        if custom_recap is None:
            raise GraphQLError("This file isn't attached to a custom recap.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="recategorize files on",
            record_label="Custom recap",
            recap=custom_recap,
        )
        await self._assert_own_recap_if_ambassador(
            custom_recap,
            custom_recap.tenant_id,
            message="Custom recap not found.",
        )

        @sync_to_async
        def apply():
            with transaction.atomic():
                category = _resolve_file_recap_category(
                    self.input.file_recap_category_id,
                    tenant_id=getattr(custom_recap, "tenant_id", None),
                )
                recap_file.file_recap_category = category
                recap_file.save(update_fields=["file_recap_category"])
            return models.CustomRecap.objects.get(id=custom_recap.id)

        return await apply()

    async def delete_recap_file(self) -> bool:
        """Delete a recap file and its blob from GCS."""
        if not isinstance(self.input, inputs.DeleteRecapFileInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_file_id = resolve_id_to_int(self.input.id)
            recap_file = await sync_to_async(models.RecapFile.objects.get)(
                id=recap_file_id
            )
        except (models.RecapFile.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap file not found.")

        if recap_file.created_by_id != self.user.pk and not (
            await self._caller_is_admin()
        ):
            raise GraphQLError("Recap file not found.")

        @sync_to_async
        def delete_file_with_references():
            with transaction.atomic():
                if recap_file.recap_id:
                    raise GraphQLError(
                        "Recap file is linked to a recap. Update the recap before deleting this file."
                    )

                blob_name = extract_blob_name_from_url(str(recap_file.file))
                recap_file.delete()
                return blob_name

        blob_name = await delete_file_with_references()
        if blob_name:
            delete_blob(blob_name)
        return True

    async def _accept_retailer_proposal_for_event(self, event_id: int | None) -> None:
        """Apply the pending retailer suggestion for an event, if there is one.
        Best-effort: it can never fail the approval it rides along with."""
        if not event_id:
            return
        # Naming the store is Ignite's call, the same rule as deciding a
        # suggestion directly: a brand user approving a recap cannot apply one.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(self.user)
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return
        from recaps.retailer_proposals import apply_proposal, pending_proposal_for_event

        def _apply():
            proposal = pending_proposal_for_event(event_id)
            if proposal is not None:
                apply_proposal(proposal, actor=self.user)

        try:
            await sync_to_async(_apply)()
        except Exception:
            logger.exception("accepting retailer proposal failed: event=%s", event_id)

    async def decide_retailer_proposal(self) -> str | None:
        """Accept (optionally renamed) or dismiss a retailer suggestion."""
        if not isinstance(self.input, inputs.DecideRetailerProposalInput):
            raise GraphQLError("Invalid input type.")
        from recaps.retailer_proposals import apply_proposal, dismiss_proposal

        try:
            proposal = await sync_to_async(
                models.RetailerProposal.objects.select_related("retailer").get
            )(uuid=str(self.input.proposal_id).strip())
        except Exception:
            raise GraphQLError("Suggestion not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            proposal.tenant_id,
            action="update",
            block_ambassadors=True,
            record_label="Retailer suggestion",
        )
        # Naming the store is Ignite's call; a brand user never sees the
        # suggestion and cannot decide one.
        role_slug, is_staff, is_super, email = await resolve_request_user_access(self.user)
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            raise GraphQLError("Only Ignite staff can decide a retailer suggestion.")
        if proposal.status != models.RetailerProposal.STATUS_PENDING:
            raise GraphQLError("This suggestion was already decided.")

        if not self.input.accept:
            await sync_to_async(dismiss_proposal)(proposal, actor=self.user)
            return None
        name = (self.input.retailer_name or "").strip()
        if len(name) > 255:
            raise GraphQLError("That retailer name is too long.")
        retailer = await sync_to_async(apply_proposal)(
            proposal, actor=self.user, name_override=name or None
        )
        return retailer.name

    async def approve_recap(self) -> models.Recap:
        """Approve or decline a recap (Ignite Ops/Spark admin only).

        Brand clients use ``submitRecapClientSignoff`` for client-side sign-off
        and feedback rather than toggling Ops approval status.
        """
        if not isinstance(self.input, inputs.ApproveRecapInput):
            raise GraphQLError("Invalid input type.")

        if not await self._caller_is_admin():
            raise GraphQLError("You are not authorized to approve recaps.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        @sync_to_async
        def approve_recap_transaction():
            with transaction.atomic():
                _stamp_recap_approval(recap, approved=self.input.approved, actor=self.user)
                recap.save()
                return recap

        recap = await approve_recap_transaction()
        await sync_to_async(refresh_saved_text)(recap)

        # After the approval save (which writes the whole in-memory row) and
        # before the notify below re-reads it, so the client's email names
        # the store.
        if self.input.approved and self.input.accept_retailer_proposal:
            await self._accept_retailer_proposal_for_event(recap.event_id)

        # Same rule as the custom-recap path: approving the recap is what logs
        # the hours, so ops works one queue instead of two. See
        # approve_booking_for_recap.
        if self.input.approved:
            from ambassadors.walkup import approve_booking_for_recap

            changed = await sync_to_async(approve_booking_for_recap)(
                ambassador_id=recap.ambassador_id,
                event_id=recap.event_id,
                actor=self.user,
            )
            if changed.get("bookings_approved"):
                logger.info(
                    "recap approval logged hours: recap=%s %s", recap.id, changed
                )
            await sync_to_async(auto_attach_quietly)(
                kind="legacy", recap_id=recap.id, actor=self.user
            )

        if self.input.approved:
            recap = await sync_to_async(
                models.Recap.objects.select_related(
                    "event",
                    "event__tenant",
                    "event__rmm_asigned",
                    "event__timezone",
                    "job",
                    "retailer",
                    "timezone",
                    "ambassador",
                    "ambassador__user",
                ).get
            )(id=recap.id)
            try:
                await _kick_recap_approved_notify(recap, "legacy")
            except Exception:
                logger.exception(
                    "recap-approved notification failed for recap=%s", recap.id
                )
            await _notify_recap_approved_to_ambassador_by_push(recap)
            try:
                from pilot.webhooks import dispatch_webhook_event

                ev = getattr(recap, "event", None)
                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=getattr(ev, "tenant_id", None),
                    event_type="recap.approved",
                    data={
                        "recapUuid": str(recap.uuid),
                        "kind": "legacy",
                        "storeName": (
                            getattr(getattr(recap, "retailer", None), "name", None)
                            or getattr(ev, "name", None)
                            or recap.name
                            or ""
                        ),
                        "eventDate": (
                            ev.date.date().isoformat()
                            if getattr(ev, "date", None)
                            else ""
                        ),
                        "approvedAt": (
                            recap.approved_at.isoformat() if recap.approved_at else ""
                        ),
                    },
                )
                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=getattr(ev, "tenant_id", None),
                    event_type="event.completed",
                    data={
                        "eventUuid": str(ev.uuid) if ev is not None else "",
                        "recapUuid": str(recap.uuid),
                        "storeName": (
                            getattr(getattr(recap, "retailer", None), "name", None)
                            or getattr(ev, "name", None)
                            or recap.name
                            or ""
                        ),
                        "eventDate": (
                            ev.date.date().isoformat()
                            if getattr(ev, "date", None)
                            else ""
                        ),
                        "completedAt": (
                            recap.approved_at.isoformat() if recap.approved_at else ""
                        ),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.debug("recap.approved webhook skipped recap=%s", recap.id)
            try:
                from events.recap_store_geocoder import schedule_event_store_resolution

                await sync_to_async(schedule_event_store_resolution, thread_sensitive=True)(
                    getattr(recap, "event_id", None)
                )
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4232", exc_info=True)
            try:
                from recaps.weekly_summary import schedule_weekly_summary_catchup

                await sync_to_async(schedule_weekly_summary_catchup, thread_sensitive=True)(
                    getattr(recap, "event_id", None),
                    tenant_id=getattr(getattr(recap, "event", None), "tenant_id", None),
                )
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4241", exc_info=True)
            try:
                from inventory.service import decrement_stock_for_approved_recap

                await sync_to_async(
                    decrement_stock_for_approved_recap, thread_sensitive=True
                )(recap, is_custom=False)
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4249", exc_info=True)

        return recap

    async def approve_custom_recap(self) -> models.CustomRecap:
        """Approve or decline a custom recap (Ignite Ops/Spark admin only).

        Brand clients use ``submitRecapClientSignoff`` for client-side sign-off
        and feedback rather than toggling Ops approval status.
        """
        if not isinstance(self.input, inputs.ApproveCustomRecapInput):
            raise GraphQLError("Invalid input type.")

        if not await self._caller_is_admin():
            raise GraphQLError("You are not authorized to approve recaps.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=custom_recap_id
            )
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        # A multi-brand activation is reviewed once: every brand slice moves
        # with the host recap, whichever of them was clicked.
        siblings = await sync_to_async(co_activation.activation_recaps)(custom_recap)

        @sync_to_async
        def approve_custom_recap_transaction():
            with transaction.atomic():
                for row in siblings:
                    _stamp_recap_approval(
                        row, approved=self.input.approved, actor=self.user
                    )
                    row.save()
                return next(r for r in siblings if r.id == custom_recap.id)

        custom_recap = await approve_custom_recap_transaction()
        await sync_to_async(refresh_saved_text)(*siblings)

        # After the approval save (which writes the whole in-memory row) and
        # before the notify below re-reads it, so the client's email names
        # the store.
        if self.input.approved and self.input.accept_retailer_proposal:
            await self._accept_retailer_proposal_for_event(custom_recap.event_id)
        slice_ids = [r.id for r in siblings if r.id != custom_recap.id]

        # Approving the recap is what LOGS THE HOURS. Walk-ups (mobile code,
        # web check-in, standing link) sit at is_approved=False and stay out of
        # payroll until someone works the Walk-ups queue — which nobody has
        # capacity to do in real time, so hours were quietly going missing.
        # Ignite reviews recaps after the fact, so that review is now the one
        # gate. Best-effort by design: it can never fail an approval.
        if self.input.approved:
            from ambassadors.walkup import approve_booking_for_recap

            # Hours live on the host brand's event, never a co-brand copy.
            changed = await sync_to_async(approve_booking_for_recap)(
                ambassador_id=siblings[0].ambassador_id,
                event_id=siblings[0].event_id,
                actor=self.user,
            )
            if changed.get("bookings_approved"):
                logger.info(
                    "recap approval logged hours: custom_recap=%s %s",
                    custom_recap.id,
                    changed,
                )
            await sync_to_async(auto_attach_quietly)(
                kind="custom", recap_id=custom_recap.id, actor=self.user
            )
            # Queue the receipt photos for the background reader and run the
            # staff-only checks that need no reading. Never fails approval.
            try:
                from recaps.receipt_flags import check_recap_quietly

                await sync_to_async(check_recap_quietly, thread_sensitive=True)(
                    custom_recap.id
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "receipt checks failed for custom_recap=%s", custom_recap.id
                )

        if self.input.approved:
            custom_recap = await sync_to_async(
                models.CustomRecap.objects.select_related(
                    "event",
                    "event__tenant",
                    "event__rmm_asigned",
                    "event__timezone",
                    "job",
                    "retailer",
                    "timezone",
                    "ambassador",
                    "ambassador__user",
                ).get
            )(id=custom_recap.id)
            try:
                await _kick_recap_approved_notify(custom_recap, "custom")
            except Exception:
                logger.exception(
                    "recap-approved notification failed for custom_recap=%s",
                    custom_recap.id,
                )
            try:
                from pilot.webhooks import dispatch_webhook_event

                ev = getattr(custom_recap, "event", None)
                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=custom_recap.tenant_id,
                    event_type="recap.approved",
                    data={
                        "recapUuid": str(custom_recap.uuid),
                        "kind": "custom",
                        "storeName": (
                            getattr(getattr(custom_recap, "retailer", None), "name", None)
                            or getattr(ev, "name", None)
                            or custom_recap.name
                            or ""
                        ),
                        "eventDate": (
                            ev.date.date().isoformat()
                            if getattr(ev, "date", None)
                            else ""
                        ),
                        "approvedAt": (
                            custom_recap.approved_at.isoformat()
                            if custom_recap.approved_at
                            else ""
                        ),
                    },
                )
                await sync_to_async(dispatch_webhook_event, thread_sensitive=True)(
                    tenant_id=custom_recap.tenant_id,
                    event_type="event.completed",
                    data={
                        "eventUuid": str(ev.uuid) if ev is not None else "",
                        "recapUuid": str(custom_recap.uuid),
                        "storeName": (
                            getattr(getattr(custom_recap, "retailer", None), "name", None)
                            or getattr(ev, "name", None)
                            or custom_recap.name
                            or ""
                        ),
                        "eventDate": (
                            ev.date.date().isoformat()
                            if getattr(ev, "date", None)
                            else ""
                        ),
                        "completedAt": (
                            custom_recap.approved_at.isoformat()
                            if custom_recap.approved_at
                            else ""
                        ),
                    },
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "recap.approved webhook skipped custom_recap=%s", custom_recap.id
                )
            try:
                from inventory.service import decrement_stock_for_approved_recap

                await sync_to_async(
                    decrement_stock_for_approved_recap, thread_sensitive=True
                )(custom_recap, is_custom=True)
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4417", exc_info=True)
            # Each brand slice mails its OWN brand's recipients (its event
            # and tenant), never the host brand's.
            for slice_id in slice_ids:
                slice_recap = await sync_to_async(
                    models.CustomRecap.objects.select_related(
                        "event",
                        "event__tenant",
                        "event__rmm_asigned",
                        "event__timezone",
                        "job",
                        "retailer",
                        "timezone",
                        "ambassador",
                        "ambassador__user",
                    ).get
                )(id=slice_id)
                try:
                    await _kick_recap_approved_notify(slice_recap, "custom")
                except Exception:
                    logger.exception(
                        "recap-approved notification failed for custom_recap=%s",
                        slice_id,
                    )
                try:
                    from events.recap_store_geocoder import schedule_event_store_resolution

                    await sync_to_async(
                        schedule_event_store_resolution, thread_sensitive=True
                    )(getattr(slice_recap, "event_id", None))
                except Exception:  # noqa: BLE001
                    logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4448", exc_info=True)
                try:
                    from recaps.weekly_summary import schedule_weekly_summary_catchup

                    await sync_to_async(
                        schedule_weekly_summary_catchup, thread_sensitive=True
                    )(
                        getattr(slice_recap, "event_id", None),
                        tenant_id=getattr(slice_recap, "tenant_id", None),
                    )
                except Exception:  # noqa: BLE001
                    logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4459", exc_info=True)
            try:
                from events.recap_store_geocoder import schedule_event_store_resolution

                await sync_to_async(
                    schedule_event_store_resolution, thread_sensitive=True
                )(getattr(custom_recap, "event_id", None))
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4467", exc_info=True)
            try:
                from recaps.weekly_summary import schedule_weekly_summary_catchup

                await sync_to_async(
                    schedule_weekly_summary_catchup, thread_sensitive=True
                )(
                    getattr(custom_recap, "event_id", None),
                    tenant_id=getattr(custom_recap, "tenant_id", None),
                )
            except Exception:  # noqa: BLE001
                logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 4478", exc_info=True)

        return custom_recap

    async def archive_recap(self) -> models.Recap:
        """Park a legacy recap (no client email, keep the row)."""
        if not isinstance(self.input, inputs.ArchiveRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            recap.event.tenant_id if recap.event_id else None,
            action="archive",
            block_ambassadors=True,
            recap=recap,
        )

        @sync_to_async
        def archive_recap_transaction():
            with transaction.atomic():
                _stamp_recap_archive(
                    recap,
                    archived=True,
                    actor=self.user,
                    reason=self.input.reason,
                )
                recap.save(
                    update_fields=[
                        "archived_at",
                        "archived_by",
                        "archive_reason",
                        "updated_by",
                        "updated_at",
                    ]
                )
                return recap

        return await archive_recap_transaction()

    async def unarchive_recap(self) -> models.Recap:
        """Restore a legacy recap to the active queues."""
        if not isinstance(self.input, inputs.UnarchiveRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
            recap = await sync_to_async(
                models.Recap.objects.select_related("event").get
            )(id=recap_id)
        except (models.Recap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            recap.event.tenant_id if recap.event_id else None,
            action="unarchive",
            block_ambassadors=True,
            recap=recap,
        )

        @sync_to_async
        def unarchive_recap_transaction():
            with transaction.atomic():
                _stamp_recap_archive(recap, archived=False, actor=self.user)
                recap.save(
                    update_fields=[
                        "archived_at",
                        "archived_by",
                        "archive_reason",
                        "updated_by",
                        "updated_at",
                    ]
                )
                return recap

        return await unarchive_recap_transaction()

    async def archive_custom_recap(self) -> models.CustomRecap:
        """Park a custom recap (no client email, keep the row)."""
        if not isinstance(self.input, inputs.ArchiveCustomRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=custom_recap_id
            )
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="archive",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )

        siblings = await sync_to_async(co_activation.activation_recaps)(custom_recap)
        for sibling in siblings:
            await self._assert_caller_authorized_for_recap_tenant(
                sibling.tenant_id,
                action="archive",
                block_ambassadors=True,
                record_label="Custom recap",
                recap=sibling,
            )

        @sync_to_async
        def archive_custom_recap_transaction():
            with transaction.atomic():
                for row in siblings:
                    _stamp_recap_archive(
                        row,
                        archived=True,
                        actor=self.user,
                        reason=self.input.reason,
                    )
                    row.save(
                        update_fields=[
                            "archived_at",
                            "archived_by",
                            "archive_reason",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                return next(r for r in siblings if r.id == custom_recap.id)

        return await archive_custom_recap_transaction()

    async def unarchive_custom_recap(self) -> models.CustomRecap:
        """Restore a custom recap to the active queues."""
        if not isinstance(self.input, inputs.UnarchiveCustomRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=custom_recap_id
            )
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="unarchive",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )

        siblings = await sync_to_async(co_activation.activation_recaps)(custom_recap)
        for sibling in siblings:
            await self._assert_caller_authorized_for_recap_tenant(
                sibling.tenant_id,
                action="unarchive",
                block_ambassadors=True,
                record_label="Custom recap",
                recap=sibling,
            )

        @sync_to_async
        def unarchive_custom_recap_transaction():
            with transaction.atomic():
                for row in siblings:
                    _stamp_recap_archive(row, archived=False, actor=self.user)
                    row.save(
                        update_fields=[
                            "archived_at",
                            "archived_by",
                            "archive_reason",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                return next(r for r in siblings if r.id == custom_recap.id)

        return await unarchive_custom_recap_transaction()

    async def map_custom_recap_store(self) -> models.CustomRecap:
        """Admin confirms a maybe-match / chain for a 3rd-party typed store."""
        if not isinstance(self.input, inputs.MapCustomRecapStoreInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(
                models.CustomRecap.objects.select_related("event").get
            )(id=custom_recap_id)
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="update",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )

        from events.models import Retailer

        raw = self.input.retailer_id

        def _load_retailer():
            try:
                pk = resolve_id_to_int(raw)
            except (TypeError, ValueError, GraphQLError):
                pk = None
            qs = Retailer.objects.filter(tenant_id=custom_recap.tenant_id)
            if pk is not None:
                found = qs.filter(id=pk).first()
                if found is not None:
                    return found
            return qs.filter(uuid=str(raw).strip()).first()

        retailer = await sync_to_async(_load_retailer)()
        if retailer is None:
            raise GraphQLError("Retailer not found.")

        @sync_to_async
        def map_store():
            with transaction.atomic():
                custom_recap.retailer = retailer
                custom_recap.store_mapping_status = "mapped"
                custom_recap.updated_by = self.user
                custom_recap.save(
                    update_fields=[
                        "retailer",
                        "store_mapping_status",
                        "updated_by",
                        "updated_at",
                    ]
                )
                event = custom_recap.event
                if event is not None and event.retailer_id is None:
                    event.retailer = retailer
                    event.updated_by = self.user
                    event.save(update_fields=["retailer", "updated_by", "updated_at"])
                return custom_recap

        return await map_store()

    async def suggest_custom_recap_store(self) -> models.CustomRecap:
        """Staff-only Places + OpenAI refresh of maybe-matches for a typed store.

        Persists onto ``store_suggestions`` but never sets ``retailer`` or
        ``store_mapping_status`` — admin confirms via map_custom_recap_store.
        """
        if not isinstance(self.input, inputs.SuggestCustomRecapStoreInput):
            raise GraphQLError("Invalid input type.")

        if not await self._caller_is_admin():
            raise GraphQLError("Only Ignite staff can suggest store matches.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(
                models.CustomRecap.objects.select_related("tenant", "event").get
            )(id=custom_recap_id)
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="update",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )

        if not custom_recap.is_third_party:
            raise GraphQLError("Store suggestions are only for 3rd-party typed stores.")
        if custom_recap.store_mapping_status == "mapped":
            return custom_recap

        from recaps.store_automap import refresh_custom_recap_suggestions

        @sync_to_async
        def refresh():
            refresh_custom_recap_suggestions(custom_recap, use_network=True)
            custom_recap.refresh_from_db()
            return custom_recap

        return await refresh()

    async def bulk_approve_recaps(self) -> tuple[int, list[str]]:
        """Approve/decline many recaps. Reuses the single-row path so
        hours-logging + notify stay identical.

        Returns ``(updated, errors)``. One recap that can't be approved no
        longer stops the rest (or hides the ones already done behind a
        bare failure): each is tried, and the reasons for the ones that
        failed come back so the caller can say exactly how many moved."""
        if not isinstance(self.input, inputs.BulkApproveRecapsInput):
            raise GraphQLError("Invalid input type.")
        if not await self._caller_is_admin():
            raise GraphQLError("You are not authorized to approve recaps.")
        approved = bool(self.input.approved)
        only_clean = bool(getattr(self.input, "only_clean", False))
        count = 0
        skipped = 0
        errors: list[str] = []
        targets = [
            (inputs.ApproveRecapInput, "approve_recap", rid, False)
            for rid in self.input.recap_ids or []
        ] + [
            (inputs.ApproveCustomRecapInput, "approve_custom_recap", rid, True)
            for rid in self.input.custom_recap_ids or []
        ]
        for input_cls, method, rid, is_custom in targets:
            if approved and only_clean:
                from recaps.review_triage import LABEL_CLEAN, recap_review_triage

                try:
                    pk = resolve_id_to_int(rid)
                    triage = await sync_to_async(
                        recap_review_triage, thread_sensitive=True
                    )(pk, is_custom=is_custom)
                    if triage.get("label") != LABEL_CLEAN:
                        skipped += 1
                        continue
                except Exception:  # noqa: BLE001
                    skipped += 1
                    continue
            svc = RecapMutationService.with_input(input_cls(id=rid, approved=approved))
            svc.user = self.user
            try:
                await getattr(svc, method)()
            except GraphQLError as exc:
                errors.append(str(exc) or "Could not be approved.")
                continue
            count += 1
        self._last_bulk_skipped = skipped
        return count, errors

    async def bulk_approve_clean_recaps(self) -> tuple[int, int, list[str]]:
        """Ops-only confidence-gated bulk approval: approves ONLY pending
        unarchived recaps for a tenant whose triage label is strictly `clean`
        (zero open RecapFlags, zero review checks, zero quality/photo/shelf flags)."""
        if not isinstance(self.input, inputs.BulkApproveCleanRecapsInput):
            raise GraphQLError("Invalid input type.")
        if not await self._caller_is_admin():
            raise GraphQLError("You are not authorized to approve recaps.")

        tenant_id = resolve_id_to_int(self.input.tenant_id)
        await self._assert_caller_authorized_for_recap_tenant(
            tenant_id,
            action="approve",
            block_ambassadors=True,
            record_label="Recap",
        )
        cap = max(1, min(int(self.input.limit or 50), 100))

        def _select_candidates():
            from recaps.review_triage import LABEL_CLEAN, recap_review_triage_for_ids

            custom_pks = list(
                models.CustomRecap.objects.filter(
                    tenant_id=tenant_id,
                    approved=False,
                    archived_at__isnull=True,
                )
                .order_by("created_at")
                .values_list("id", flat=True)[:cap]
            )
            legacy_pks = list(
                models.Recap.objects.filter(
                    event__tenant_id=tenant_id,
                    approved=False,
                    archived_at__isnull=True,
                )
                .order_by("created_at")
                .values_list("id", flat=True)[:cap]
            )
            clean_custom: list[int] = []
            clean_legacy: list[int] = []
            skipped_n = 0
            custom_triage = (
                recap_review_triage_for_ids(
                    custom_pks, is_custom=True, max_batch=100
                )
                if custom_pks
                else {}
            )
            for pk in custom_pks:
                if (custom_triage.get(int(pk)) or {}).get("label") == LABEL_CLEAN:
                    clean_custom.append(pk)
                else:
                    skipped_n += 1
            legacy_triage = (
                recap_review_triage_for_ids(
                    legacy_pks, is_custom=False, max_batch=100
                )
                if legacy_pks
                else {}
            )
            for pk in legacy_pks:
                if (legacy_triage.get(int(pk)) or {}).get("label") == LABEL_CLEAN:
                    clean_legacy.append(pk)
                else:
                    skipped_n += 1
            return clean_custom, clean_legacy, skipped_n

        from utils.db import run_offthread

        clean_custom, clean_legacy, skipped_count = await run_offthread(
            _select_candidates
        )

        approved_count = 0
        errors: list[str] = []
        for pk in clean_custom:
            svc = RecapMutationService.with_input(
                inputs.ApproveCustomRecapInput(id=strawberry.ID(str(pk)), approved=True)
            )
            svc.user = self.user
            try:
                await svc.approve_custom_recap()
            except GraphQLError as exc:
                errors.append(str(exc) or "Could not approve recap.")
                continue
            approved_count += 1

        for pk in clean_legacy:
            svc = RecapMutationService.with_input(
                inputs.ApproveRecapInput(id=strawberry.ID(str(pk)), approved=True)
            )
            svc.user = self.user
            try:
                await svc.approve_recap()
            except GraphQLError as exc:
                errors.append(str(exc) or "Could not approve recap.")
                continue
            approved_count += 1

        return approved_count, skipped_count, errors

    async def mark_recaps_shared(self) -> int:
        """Stamp shared_at so the pipeline can show Shared."""
        if not isinstance(self.input, inputs.MarkRecapsSharedInput):
            raise GraphQLError("Invalid input type.")
        now = django_timezone.now()
        recap_ids = list(self.input.recap_ids or [])
        custom_ids = list(self.input.custom_recap_ids or [])
        for rid in recap_ids:
            try:
                pk = resolve_id_to_int(rid)
                recap = await sync_to_async(
                    models.Recap.objects.select_related("event").get
                )(id=pk)
            except Exception:
                raise GraphQLError("Recap not found.")
            await self._assert_caller_authorized_for_recap_tenant(
                recap.event.tenant_id if recap.event_id else None,
                action="share",
                block_ambassadors=True,
                recap=recap,
            )
        for rid in custom_ids:
            try:
                pk = resolve_id_to_int(rid)
                recap = await sync_to_async(models.CustomRecap.objects.get)(id=pk)
            except Exception:
                raise GraphQLError("Custom recap not found.")
            await self._assert_caller_authorized_for_recap_tenant(
                recap.tenant_id,
                action="share",
                block_ambassadors=True,
                record_label="Custom recap",
                recap=recap,
            )

        @sync_to_async
        def _mark():
            n = 0
            for rid in recap_ids:
                pk = resolve_id_to_int(rid)
                recap = models.Recap.objects.get(id=pk)
                if recap.shared_at is None:
                    recap.shared_at = now
                    recap.updated_by = self.user
                    recap.save(update_fields=["shared_at", "updated_by", "updated_at"])
                n += 1
            for rid in custom_ids:
                pk = resolve_id_to_int(rid)
                recap = models.CustomRecap.objects.get(id=pk)
                if recap.shared_at is None:
                    recap.shared_at = now
                    recap.updated_by = self.user
                    recap.save(update_fields=["shared_at", "updated_by", "updated_at"])
                n += 1
            return n

        return await _mark()

    async def share_recap_by_email(self) -> tuple[str, int]:
        """Email the public /r/:token recap link to hand-picked recipients.

        Backs the on-platform Share modal (the replacement for the native
        OS share sheet). Returns (share_url, sent_count). Authorization
        mirrors mark_recaps_shared — admins any tenant, clients only their
        own, ambassadors blocked — plus the read-side client gate: a
        client-only caller can't share an unapproved recap (they can't
        even see one), so drafts never leak via a guessed id.
        """
        if not isinstance(self.input, inputs.ShareRecapByEmailInput):
            raise GraphQLError("Invalid input type.")

        if bool(self.input.recap_id) == bool(self.input.custom_recap_id):
            raise GraphQLError("Provide exactly one of recapId / customRecapId.")

        # Validate recipients before any sends — a typo'd address should
        # come back as input feedback, not a partial send.
        clean: list[str] = []
        seen: set[str] = set()
        for raw in list(self.input.recipients or []):
            email = (raw or "").strip()
            if not email:
                continue
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                raise GraphQLError(f"Invalid email address: {email}")
            key = email.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(email)
        if not clean:
            raise GraphQLError("Add at least one recipient email.")
        if len(clean) > 10:
            raise GraphQLError("Share with up to 10 recipients at a time.")

        kind = "custom" if self.input.custom_recap_id else "legacy"
        if kind == "custom":
            try:
                pk = resolve_id_to_int(self.input.custom_recap_id)
                recap = await sync_to_async(
                    models.CustomRecap.objects.select_related(
                        "event", "event__tenant", "tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Custom recap not found.")
            tenant_id = recap.tenant_id or (
                recap.event.tenant_id if recap.event_id else None
            )
            record_label = "Custom recap"
        else:
            try:
                pk = resolve_id_to_int(self.input.recap_id)
                recap = await sync_to_async(
                    models.Recap.objects.select_related(
                        "event", "event__tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Recap not found.")
            tenant_id = recap.event.tenant_id if recap.event_id else None
            record_label = "Recap"

        await self._assert_caller_authorized_for_recap_tenant(
            tenant_id,
            action="share",
            block_ambassadors=True,
            record_label=record_label,
            recap=recap,
        )

        # Client-only callers never share unapproved recaps — same posture
        # as the read resolvers (drafts return None for them). Admins keep
        # today's behavior: every recap is shareable.
        if not getattr(recap, "approved", False):
            role_slug, is_staff, is_super, email = (
                await resolve_request_user_access(self.user)
            )
            if not _is_admin_access(role_slug, is_staff, is_super, email):
                raise GraphQLError(f"{record_label} not found.")

        from recaps.recap_tokens import make_recap_token
        from events.event_confirmations import public_page_base

        token = make_recap_token(kind, int(recap.id))
        share_url = f"{public_page_base()}/r/{token}"

        sender = self.user
        sender_name = (
            (sender.get_full_name() or "").strip()
            if hasattr(sender, "get_full_name")
            else ""
        ) or getattr(sender, "email", "")

        sent = 0
        for recipient in clean:
            mailer = RecapShareLinkMailer(
                recap=recap,
                recipients=[recipient],
                share_url=share_url,
                sender_name=sender_name,
                message=self.input.message,
            )
            try:
                await sync_to_async(mailer.send)()
                sent += 1
            except Exception:
                logger.exception(
                    "share_recap_by_email: send failed to %s recap=%s",
                    recipient,
                    getattr(recap, "id", None),
                )
        if sent == 0:
            raise GraphQLError("Could not send the share email. Try again.")

        # Emailing the link IS sharing — stamp shared_at (same fields as
        # mark_recaps_shared) so the pipeline shows Shared.
        @sync_to_async
        def _stamp():
            type(recap).objects.filter(pk=recap.pk, shared_at__isnull=True).update(
                shared_at=django_timezone.now(), updated_by=self.user
            )

        await _stamp()
        return share_url, sent

    async def share_recaps_by_email(self) -> tuple[int, int]:
        """Bulk sibling of share_recap_by_email — ONE digest email per
        recipient listing every selected recap's public /r/:token link.

        Backs the Recaps list multi-select Share / Email action. Returns
        (sent_count, shared_count). Per-recap authorization mirrors the
        single-share path exactly — tenant gate + ambassador block via
        _assert_caller_authorized_for_recap_tenant, plus the read-side
        client gate (client-only callers can't share unapproved recaps).
        Like mark_recaps_shared / bulk_approve_recaps, any gated or
        missing id fails the whole batch: the front only sends ids of
        recaps already on screen, so a failure means a tampered request,
        not a partial-selection UX problem.
        """
        if not isinstance(self.input, inputs.ShareRecapsByEmailInput):
            raise GraphQLError("Invalid input type.")

        recap_ids = list(self.input.recap_ids or [])
        custom_ids = list(self.input.custom_recap_ids or [])
        if not recap_ids and not custom_ids:
            raise GraphQLError("Select at least one recap to share.")
        if len(recap_ids) + len(custom_ids) > 25:
            raise GraphQLError("Share up to 25 recaps at a time.")

        # Validate recipients before any sends — a typo'd address should
        # come back as input feedback, not a partial send.
        clean: list[str] = []
        seen: set[str] = set()
        for raw in list(self.input.recipients or []):
            email = (raw or "").strip()
            if not email:
                continue
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                raise GraphQLError(f"Invalid email address: {email}")
            key = email.lower()
            if key in seen:
                continue
            seen.add(key)
            clean.append(email)
        if not clean:
            raise GraphQLError("Add at least one recipient email.")
        if len(clean) > 10:
            raise GraphQLError("Share with up to 10 recipients at a time.")

        # Resolve the caller's access tier once — the unapproved gate
        # below only applies to non-admins (clients never see drafts).
        role_slug, is_staff, is_super, email = (
            await resolve_request_user_access(self.user)
        )
        caller_is_admin = _is_admin_access(role_slug, is_staff, is_super, email)

        from recaps.recap_tokens import make_recap_token
        from events.event_confirmations import public_page_base

        base = public_page_base()
        items: list[tuple[models.Recap | models.CustomRecap, str]] = []

        for rid in recap_ids:
            try:
                pk = resolve_id_to_int(rid)
                recap = await sync_to_async(
                    models.Recap.objects.select_related(
                        "event", "event__tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Recap not found.")
            await self._assert_caller_authorized_for_recap_tenant(
                recap.event.tenant_id if recap.event_id else None,
                action="share",
                block_ambassadors=True,
                recap=recap,
            )
            if not recap.approved and not caller_is_admin:
                raise GraphQLError("Recap not found.")
            token = make_recap_token("legacy", int(recap.id))
            items.append((recap, f"{base}/r/{token}"))

        for rid in custom_ids:
            try:
                pk = resolve_id_to_int(rid)
                custom_recap = await sync_to_async(
                    models.CustomRecap.objects.select_related(
                        "event", "event__tenant", "tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Custom recap not found.")
            tenant_id = custom_recap.tenant_id or (
                custom_recap.event.tenant_id if custom_recap.event_id else None
            )
            await self._assert_caller_authorized_for_recap_tenant(
                tenant_id,
                action="share",
                block_ambassadors=True,
                record_label="Custom recap",
                recap=custom_recap,
            )
            if not custom_recap.approved and not caller_is_admin:
                raise GraphQLError("Custom recap not found.")
            token = make_recap_token("custom", int(custom_recap.id))
            items.append((custom_recap, f"{base}/r/{token}"))

        sender = self.user
        sender_name = (
            (sender.get_full_name() or "").strip()
            if hasattr(sender, "get_full_name")
            else ""
        ) or getattr(sender, "email", "")

        sent = 0
        for recipient in clean:
            mailer = RecapShareDigestMailer(
                items=items,
                recipients=[recipient],
                sender_name=sender_name,
                message=self.input.message,
            )
            try:
                await sync_to_async(mailer.send)()
                sent += 1
            except Exception:
                logger.exception(
                    "share_recaps_by_email: send failed to %s (%d recaps)",
                    recipient,
                    len(items),
                )
        if sent == 0:
            raise GraphQLError("Could not send the share email. Try again.")

        # Emailing the links IS sharing — stamp shared_at on every
        # included recap so the pipeline shows Shared.
        now = django_timezone.now()
        legacy_pks = [r.pk for r, _ in items if isinstance(r, models.Recap)]
        custom_pks = [
            r.pk for r, _ in items if isinstance(r, models.CustomRecap)
        ]

        @sync_to_async
        def _stamp():
            if legacy_pks:
                models.Recap.objects.filter(
                    pk__in=legacy_pks, shared_at__isnull=True
                ).update(shared_at=now, updated_by=self.user)
            if custom_pks:
                models.CustomRecap.objects.filter(
                    pk__in=custom_pks, shared_at__isnull=True
                ).update(shared_at=now, updated_by=self.user)

        await _stamp()
        return sent, len(items)

    async def submit_recap_client_signoff(self):
        if not isinstance(self.input, inputs.RecapClientSignoffInput):
            raise GraphQLError("Invalid input type.")
        from recaps.client_signoff import apply_signoff, notify_ops_signoff

        if self.input.recap_id:
            try:
                pk = resolve_id_to_int(self.input.recap_id)
                recap = await sync_to_async(
                    models.Recap.objects.select_related(
                        "event", "event__tenant", "event__rmm_asigned"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Recap not found.")
            await self._assert_caller_authorized_for_recap_tenant(
                recap.event.tenant_id if recap.event_id else None,
                action="sign off",
                block_ambassadors=True,
                recap=recap,
            )
            try:
                recap = await sync_to_async(apply_signoff)(
                    recap,
                    status=self.input.status,
                    comment=self.input.comment,
                    require_approved=True,
                )
            except ValueError as e:
                raise GraphQLError(str(e))
            await sync_to_async(notify_ops_signoff)(
                recap, kind="legacy", actor=self.user
            )
            return "legacy", recap
        if self.input.custom_recap_id:
            try:
                pk = resolve_id_to_int(self.input.custom_recap_id)
                recap = await sync_to_async(
                    models.CustomRecap.objects.select_related(
                        "event", "event__tenant", "event__rmm_asigned", "tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Custom recap not found.")
            await self._assert_caller_authorized_for_recap_tenant(
                recap.tenant_id,
                action="sign off",
                block_ambassadors=True,
                record_label="Custom recap",
                recap=recap,
            )
            try:
                recap = await sync_to_async(apply_signoff)(
                    recap,
                    status=self.input.status,
                    comment=self.input.comment,
                    require_approved=True,
                )
            except ValueError as e:
                raise GraphQLError(str(e))
            await sync_to_async(notify_ops_signoff)(
                recap, kind="custom", actor=self.user
            )
            return "custom", recap
        raise GraphQLError("Provide recapId or customRecapId.")

    async def resolve_recap_client_feedback(self):
        if not isinstance(self.input, inputs.ResolveRecapClientFeedbackInput):
            raise GraphQLError("Invalid input type.")
        if not await self._caller_is_admin():
            raise GraphQLError(
                "Only Ignite operations admins can resolve client recap feedback."
            )
        from recaps.client_signoff import resolve_client_signoff

        if self.input.recap_id:
            try:
                pk = resolve_id_to_int(self.input.recap_id)
                recap = await sync_to_async(
                    models.Recap.objects.select_related(
                        "event", "event__tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Recap not found.")
            try:
                recap = await sync_to_async(resolve_client_signoff)(
                    recap,
                    kind="legacy",
                    note=self.input.resolution_note,
                    actor=self.user,
                    reopen=bool(self.input.reopen),
                )
            except ValueError as e:
                raise GraphQLError(str(e))
            return "legacy", recap

        if self.input.custom_recap_id:
            try:
                pk = resolve_id_to_int(self.input.custom_recap_id)
                recap = await sync_to_async(
                    models.CustomRecap.objects.select_related(
                        "event", "event__tenant", "tenant"
                    ).get
                )(id=pk)
            except Exception:
                raise GraphQLError("Custom recap not found.")
            try:
                recap = await sync_to_async(resolve_client_signoff)(
                    recap,
                    kind="custom",
                    note=self.input.resolution_note,
                    actor=self.user,
                    reopen=bool(self.input.reopen),
                )
            except ValueError as e:
                raise GraphQLError(str(e))
            return "custom", recap

        raise GraphQLError("Provide recapId or customRecapId.")

    async def decline_custom_recap(self) -> models.CustomRecap:
        """Decline a custom recap."""
        if not isinstance(self.input, inputs.DeclineCustomRecapInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
            custom_recap = await sync_to_async(models.CustomRecap.objects.get)(
                id=custom_recap_id
            )
        except (models.CustomRecap.DoesNotExist, TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        # Cross-tenant write gate. CustomRecap carries a direct tenant FK.
        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="decline",
            block_ambassadors=True,
            record_label="Custom recap",
            recap=custom_recap,
        )

        siblings = await sync_to_async(co_activation.activation_recaps)(custom_recap)
        for sibling in siblings:
            if sibling.id != custom_recap.id:
                await self._assert_caller_authorized_for_recap_tenant(
                    sibling.tenant_id,
                    action="decline",
                    block_ambassadors=True,
                    record_label="Custom recap",
                    recap=sibling,
                )

        @sync_to_async
        def decline_custom_recap_transaction():
            with transaction.atomic():
                for row in siblings:
                    _stamp_recap_approval(row, approved=False, actor=self.user)
                    row.save()
                return next(r for r in siblings if r.id == custom_recap.id)

        declined = await decline_custom_recap_transaction()

        reason_clean = (getattr(self.input, "reason", None) or "").strip()
        notify_ba = bool(getattr(self.input, "notify_ba", False))
        request_retake = bool(getattr(self.input, "request_retake", False))

        if notify_ba or request_retake:
            def _notify_declined_ba():
                from ambassadors.draft_reminders import standing_checkin_url
                from ambassadors.shift_sms import (
                    QuoSendError,
                    normalize_us_phone,
                    quo_says_opted_out,
                    send_quo_sms,
                    sms_configured,
                )
                from tenants.launch import checkin_url
                from utils.mailer import Envelope, Mailer, is_placeholder_recipient_email
                from utils.outbound import block_if_suppressed

                rec = (
                    models.CustomRecap.objects.select_related(
                        "tenant", "event", "ambassador", "ambassador__user"
                    )
                    .filter(id=declined.id)
                    .first()
                )
                if rec is None:
                    return
                amb = getattr(rec, "ambassador", None)
                amb_user = getattr(amb, "user", None) if amb is not None else None
                email = (
                    (getattr(amb_user, "email", "") if amb_user else "")
                    or (getattr(rec, "external_ba_email", "") or "")
                ).strip()
                phone = (
                    (getattr(amb, "phone", "") if amb else "")
                    or (getattr(rec, "external_ba_phone", "") or "")
                ).strip()
                ba_name = (
                    f"{getattr(amb_user, 'first_name', '') or ''} {getattr(amb_user, 'last_name', '') or ''}"
                ).strip() or "there"
                brand_name = getattr(getattr(rec, "tenant", None), "name", "Spark")
                venue = (
                    getattr(getattr(rec, "event", None), "name", None)
                    or getattr(rec, "store_name", None)
                    or "your recent shift"
                )
                link = ""
                if getattr(rec, "event", None) is not None:
                    link = standing_checkin_url(rec.event) or ""
                if not link and getattr(rec, "tenant", None) is not None:
                    code = (getattr(rec.tenant, "checkin_code", None) or "").strip()
                    if code:
                        link = checkin_url(code)
                if link and request_retake:
                    sep = "&" if "?" in link else "?"
                    link = f"{link}{sep}retake=1"

                action_phrase = (
                    "needs a quick photo retake or recap update"
                    if request_retake
                    else "needs a quick update before approval"
                )
                note_line = f"\nReviewer note: {reason_clean}" if reason_clean else ""
                link_line = f"\nOpen your shift check-in link: {link}" if link else ""

                if email and not is_placeholder_recipient_email(email):
                    try:
                        if not block_if_suppressed("email", email, context="recap_decline_retake"):
                            Mailer().send_now(
                                Envelope(
                                    to_emails=[email],
                                    subject=f"[Spark] Action needed on your {brand_name} recap — {venue}",
                                    text_body=(
                                        f"Hi {ba_name},\n\n"
                                        f"Your {brand_name} recap for {venue} {action_phrase}."
                                        f"{note_line}{link_line}\n\n"
                                        "Thanks for getting this updated quickly!\n"
                                    ),
                                    template="recaps.declined_retake",
                                )
                            )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "decline_custom_recap email failed recap=%s",
                            rec.id,
                            exc_info=True,
                        )
                if phone and sms_configured() and not getattr(amb, "sms_opt_out", False):
                    e164 = normalize_us_phone(phone)
                    if e164:
                        try:
                            if not block_if_suppressed(
                                "sms", e164, context="recap_decline_retake"
                            ):
                                sms_parts = [
                                    f"Spark ({brand_name}): Your recap for {venue} {action_phrase}."
                                ]
                                if reason_clean:
                                    sms_parts.append(f"Note: {reason_clean[:120]}")
                                if link:
                                    sms_parts.append(f"Update here: {link}")
                                send_quo_sms(to=e164, body=" ".join(sms_parts))
                        except QuoSendError as exc:
                            if quo_says_opted_out(str(exc)):
                                if amb is not None and not amb.sms_opt_out:
                                    amb.sms_opt_out = True
                                    amb.save(update_fields=["sms_opt_out"])
                            else:
                                logger.warning(
                                    "decline_custom_recap sms failed recap=%s",
                                    rec.id,
                                    exc_info=True,
                                )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "decline_custom_recap sms failed recap=%s",
                                rec.id,
                                exc_info=True,
                            )

            await sync_to_async(_notify_declined_ba, thread_sensitive=True)()

        return declined

    async def generate_recap_pdf(self) -> models.RecapFile:
        """Generate a PDF with recap details and images, upload it, and return the file."""
        if not isinstance(self.input, inputs.GenerateRecapPdfInput):
            raise GraphQLError("Invalid input type.")

        try:
            recap_id = resolve_id_to_int(self.input.id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Recap not found.")

        @sync_to_async
        def fetch_recap():
            return (
                models.Recap.objects.select_related(
                    "event",
                    "event__tenant",
                    "event__event_type",
                    # event_date PDF fallback walks to the parent request when
                    # Event.date is null (pre-#718 events); prefetch it so the
                    # render stays a single query.
                    "event__request",
                    "job",
                    "retailer",
                    "ambassador",
                    "ambassador__user",
                )
                .prefetch_related(
                    Prefetch(
                        "recap_files",
                        queryset=models.RecapFile.objects.select_related(
                            "file_type",
                            "file_recap_category",
                        ),
                    ),
                    "consumer_engagements",
                    Prefetch(
                        "product_samples",
                        queryset=models.ProductSamples.objects.select_related(
                            "product"
                        ),
                    ),
                    Prefetch(
                        "sales_performance",
                        queryset=models.SalesPerformance.objects.select_related(
                            "product",
                            "type_of_good",
                        ),
                    ),
                    "consumer_feedback",
                    "account_feedback",
                )
                .get(id=recap_id)
            )

        try:
            recap = await fetch_recap()
        except models.Recap.DoesNotExist:
            raise GraphQLError("Recap not found.")

        # Cross-tenant READ gate (follow-up to #708). This accessor loaded a
        # Recap by raw PK gated only by StrictIsAuthenticated, so any
        # authenticated user could render + persist another tenant's recap as
        # a PDF — and read its embedded image content — by guessing the id.
        # `event` is select_related above, so reading event.tenant_id here is
        # async-safe. Deny => GraphQLError => the field returns success=False.
        await self._assert_caller_authorized_for_recap_tenant(
            recap.event.tenant_id, action="export"
        )
        await self._assert_recap_pdf_access(
            recap, tenant_id=recap.event.tenant_id, record_label="Recap"
        )

        # Reuse only when the stored Spark PDF already reflects the
        # current approval badge AND the GCS object still exists. A
        # Generate-PDF click before approve used to leave a DRAFT
        # snapshot that never refreshed; a deleted blob used to mint a
        # NoSuchKey download URL.
        from utils.db import run_offthread

        def existing_current_pdf():
            return _find_reusable_pdf_file(recap)

        existing_pdf = await run_offthread(existing_current_pdf)
        if existing_pdf:
            return existing_pdf

        def _render_and_upload_pdf():
            # Pre-filter to image-typed files BEFORE downloading — we used
            # to download every blob (including PDFs / docs / videos) then
            # drop non-images, paying a full GCS round-trip per skipped
            # file. `should_embed_recap_file` looks at extension + file_type
            # without I/O so we can cull early.
            candidates: list[tuple[models.RecapFile, str]] = []
            for recap_file in recap.recap_files.all():
                if not should_embed_recap_file(recap_file):
                    continue
                blob_name = extract_blob_name_from_url(str(recap_file.file))
                if not blob_name:
                    continue
                candidates.append((recap_file, blob_name))

            # Parallel blob fetch — biggest single perf win. Sequential
            # downloads on a 60-image recap were ~18–30s of pure I/O wait;
            # 16 workers brings that under 3s for the same recap.
            import concurrent.futures as _cf

            def _fetch_one(item):
                recap_file, blob_name = item
                try:
                    data = download_blob_bytes(blob_name)
                except Exception:
                    return None
                if not data or not is_image_bytes(data):
                    return None
                cat_name = (
                    recap_file.file_recap_category.name
                    if recap_file.file_recap_category
                    else "Uncategorized"
                )
                prepared = prepare_pdf_photo(data, crop_for_gallery=False)
                if not prepared:
                    return None
                return {
                    **prepared,
                    "name": recap_file.name,
                    "category": cat_name,
                }

            image_entries = []
            if candidates:
                # 16 ~ sweet spot for GCS HTTP/2 keep-alive in the Cloud
                # Run container. More than this and we just queue inside
                # urllib's connection pool.
                with _cf.ThreadPoolExecutor(max_workers=16) as pool:
                    for entry in pool.map(_fetch_one, candidates):
                        if entry is not None:
                            image_entries.append(entry)

            pdf_bytes = build_recap_pdf(recap, image_entries)
            timestamp = django_timezone.now().strftime("%Y%m%d%H%M%S")
            pdf_blob_name = f"recaps/pdfs/{recap.uuid}-{timestamp}.pdf"
            upload_bytes(pdf_blob_name, pdf_bytes, content_type="application/pdf")
            return pdf_blob_name

        blob_name = await run_offthread(_render_and_upload_pdf)

        def create_recap_pdf_file():
            file_type = FileType.objects.filter(
                Q(extension__iexact=".pdf") | Q(extension__iexact="pdf")
            ).first()
            if not file_type:
                raise GraphQLError("No PDF file type available.")
            existing_files = list(
                models.RecapFile.objects.filter(recap=recap, file_type=file_type)
            )
            existing_blob_names = [
                extract_blob_name_from_url(str(item.file)) for item in existing_files
            ]
            if existing_files:
                models.RecapFile.objects.filter(
                    id__in=[item.id for item in existing_files]
                ).delete()
            recap_file = models.RecapFile.objects.create(
                name=f"Recap PDF - {recap.name}",
                file=blob_name,
                file_type=file_type,
                recap=recap,
                approved=False,
                created_by=self.user,
            )
            return recap_file, existing_blob_names

        try:
            recap_file, existing_blob_names = await run_offthread(create_recap_pdf_file)
        except Exception:
            await run_offthread(delete_blob, blob_name)
            raise
        if any(existing_blob_names):
            def _cleanup_old_blobs():
                for existing_blob_name in existing_blob_names:
                    if existing_blob_name:
                        delete_blob(existing_blob_name)

            await run_offthread(_cleanup_old_blobs)
        return recap_file

    async def build_campaign_report_pdf_with_meta(
        self,
        *,
        recap_ids: list,
        title: str | None,
        subtitle: str | None,
        include_internal_notes: bool = False,
    ) -> tuple:
        """Shared core for both `generate_campaign_report_pdf` (which
        uploads to GCS and returns a URL) and `email_campaign_report`
        (which attaches the bytes to an email).

        Returns a 6-tuple:
          (pdf_bytes, recap_count, total_consumers, title, subtitle, tenant_name)

        Side-effects: none — pure compute + GCS reads. Caller decides
        whether to upload + return a URL or hand the bytes to an email.
        """
        raw_ids = list(recap_ids or [])
        if not raw_ids:
            raise GraphQLError("At least one recap is required.")
        if len(raw_ids) > 50:
            raise GraphQLError(
                "Campaign report is limited to 50 recaps per export."
            )

        # Recaps can be legacy (Recap) OR custom (CustomRecap) — two tables
        # whose PKs collide, so we decode the Relay global-id TYPE (never the
        # bare int) to route each id to the right table. Selecting a custom
        # recap used to resolve to nothing here → "None of the supplied
        # recap ids were found".
        import base64 as _b64

        decoded: list[tuple[str, int]] = []
        for raw in raw_ids:
            kind = "Recap"
            pk: int | None = None
            if isinstance(raw, int):
                pk = raw
            elif isinstance(raw, str) and raw.isdigit():
                pk = int(raw)
            else:
                try:
                    tname, sid = (
                        _b64.b64decode(str(raw).encode()).decode().split(":", 1)
                    )
                    if "customrecap" in tname.lower():
                        kind = "CustomRecap"
                    pk = int(sid)
                except Exception:
                    raise GraphQLError(f"Invalid recap id: {raw!r}")
            decoded.append((kind, pk))

        @sync_to_async
        def fetch_recaps():
            legacy_pks = [pk for (k, pk) in decoded if k == "Recap"]
            custom_pks = [pk for (k, pk) in decoded if k == "CustomRecap"]

            legacy_by_id: dict[int, object] = {}
            if legacy_pks:
                legacy_by_id = {
                    r.id: r
                    for r in models.Recap.objects.select_related(
                        "event",
                        "event__tenant",
                        "event__event_type",
                        "event__request",
                        "event__request__retailer",
                        "event__location__state",
                        "event__retailer",
                        "event__retailer__location__state",
                        "event__state",
                        "job",
                        "retailer",
                        "retailer__location__state",
                        "ambassador",
                        "ambassador__user",
                    )
                    .prefetch_related(
                        "event__tenant__themes",
                        Prefetch(
                            "recap_files",
                            queryset=models.RecapFile.objects.select_related(
                                "file_type",
                                "file_recap_category",
                            ),
                        ),
                        "consumer_engagements",
                        Prefetch(
                            "product_samples",
                            queryset=models.ProductSamples.objects.select_related(
                                "product"
                            ),
                        ),
                        Prefetch(
                            "sales_performance",
                            queryset=models.SalesPerformance.objects.select_related(
                                "product",
                                "type_of_good",
                            ),
                        ),
                        "consumer_feedback",
                        "account_feedback",
                    )
                    .filter(id__in=legacy_pks)
                }

            custom_by_id: dict[int, object] = {}
            if custom_pks:
                custom_rows = list(
                    models.CustomRecap.objects.select_related(
                        "event",
                        "event__tenant",
                        "event__event_type",
                        "event__request",
                        "event__request__retailer",
                        "event__location__state",
                        "event__retailer",
                        "event__retailer__location__state",
                        "event__state",
                        "job",
                        "retailer",
                        "retailer__location__state",
                        "location",
                        "state",
                        "tenant",
                        "ambassador",
                        "ambassador__user",
                        "custom_recap_template",
                        "co_activation_parent",
                        "co_activation_parent__retailer",
                        "co_activation_parent__location",
                    )
                    .prefetch_related(
                        "event__tenant__themes",
                        "custom_recap_template__custom_field",
                        Prefetch(
                            "custom_recap_files",
                            queryset=models.CustomRecapFile.objects.select_related(
                                "file_type",
                                "file_recap_category",
                            ),
                        ),
                        Prefetch(
                            "custom_recap_product_sample",
                            queryset=models.CustomRecapProductSample.objects.select_related(
                                "product"
                            ),
                        ),
                        Prefetch(
                            "custom_recap_sale_performance",
                            queryset=models.CustomRecapSalePerformance.objects.select_related(
                                "product",
                                "type_of_good",
                            ),
                        ),
                        Prefetch(
                            "custom_field_value",
                            queryset=models.CustomFieldValue.objects.select_related(
                                "custom_field",
                                "custom_field__recap_section",
                            ),
                        ),
                    )
                    .filter(id__in=custom_pks)
                )
                # Batch-preload confirmed metric mappings across all custom recaps
                # in a single SQL query (eliminates 1 query per recap in _metric_pairs).
                from recaps import metric_mapping

                all_field_ids = {
                    cfv.custom_field_id
                    for r in custom_rows
                    for cfv in r.custom_field_value.all()
                    if getattr(cfv, "custom_field_id", None) is not None
                }
                confirmed_map = (
                    metric_mapping.confirmed_metrics(field_ids=all_field_ids)
                    if all_field_ids
                    else {}
                )
                for r in custom_rows:
                    vals = list(r.custom_field_value.all())
                    r._spark_metric_pairs = (
                        metric_mapping.tagged_pairs(vals, confirmed_map) if vals else []
                    )
                custom_by_id = {r.id: r for r in custom_rows}

            ordered: list[tuple[str, object]] = []
            for (k, pk) in decoded:
                obj = (custom_by_id if k == "CustomRecap" else legacy_by_id).get(pk)
                if obj is not None:
                    ordered.append((k, obj))
            return ordered

        ordered = await fetch_recaps()

        # Cross-tenant READ gate. This core loaded Recap / CustomRecap rows
        # by raw PK behind only StrictIsAuthenticated, so any authenticated
        # user (a client of another brand, or a BA) could pass guessed ids
        # and receive another tenant's photos, metrics and ambassador names
        # as one PDF — via download AND via the email path, which shares
        # this method.
        #   - Ignite admins (DB-backed `_is_admin_access`, never the
        #     unhydrated JWT role) may bundle any recaps.
        #   - Clients keep only APPROVED, un-archived recaps in a tenant they
        #     are an active member of (what their recap list shows them).
        #   - Everyone else (brand ambassadors, a removed admin) gets
        #     nothing.
        # An out-of-scope id is dropped exactly like an id that doesn't
        # exist, so the response can't confirm the recap (or a draft)
        # exists under another brand (#247 posture).
        scope = await self._export_scope()
        if scope == EXPORT_SCOPE_CLIENT:
            member_tenant_ids = await self._caller_member_tenant_ids()
            ordered = [
                (k, obj)
                for (k, obj) in ordered
                if self._recap_within_tenants(obj, member_tenant_ids)
                and self._client_visible_recap(obj)
            ]
            own_events = await self._own_distributor_event_ids(
                [getattr(obj, "event_id", None) for _k, obj in ordered]
            )
            if own_events is not None:
                ordered = [
                    (k, obj)
                    for (k, obj) in ordered
                    if getattr(obj, "event_id", None) in own_events
                ]
        elif scope != EXPORT_SCOPE_ADMIN:
            ordered = []

        if not ordered:
            raise GraphQLError("None of the supplied recap ids were found.")

        effective_include_internal = (
            bool(include_internal_notes) if scope == EXPORT_SCOPE_ADMIN else False
        )

        # Everything below reads recap relations (files, file_type,
        # consumer_engagements, event__tenant) and renders the PDF. ALL of
        # it must run in a sync thread: a single missed prefetch (e.g.
        # should_embed_recap_file reading file_type) on the async event loop
        # raises SynchronousOnlyOperation — which is exactly what broke
        # download + email for selections containing custom recaps. Mirrors
        # the single-recap generate_custom_recap_pdf pattern.
        @sync_to_async
        def render_campaign_pdf():
            recaps = [obj for (_k, obj) in ordered]

            # Campaign reports bundle N recaps × M files each. Deduplicate
            # unique (blob_name, crop_mode) downloads so identical GCS objects
            # shared across recaps are fetched & JPEG-encoded once, in parallel.
            import concurrent.futures as _cf

            refs: list[tuple[int, str | None, str, tuple[str, bool]]] = []
            unique_jobs: list[tuple[str, bool]] = []
            seen_jobs: set[tuple[str, bool]] = set()
            for idx, (kind, recap) in enumerate(ordered):
                files = (
                    recap.custom_recap_files.all()
                    if kind == "CustomRecap"
                    else recap.recap_files.all()
                )
                for rf in files:
                    if not should_embed_recap_file(rf):
                        continue
                    raw_url = rf.url if kind == "CustomRecap" else rf.file
                    blob_name = extract_blob_name_from_url(str(raw_url))
                    if not blob_name:
                        continue
                    cat = getattr(rf, "file_recap_category", None)
                    cat_name = cat.name if cat else "Uncategorized"
                    is_paperwork = bool(_PAPERWORK_IMAGE_RE.search(cat_name))
                    if not effective_include_internal and is_paperwork:
                        continue
                    crop_mode = bool(kind == "CustomRecap" and not is_paperwork)
                    job_key = (blob_name, crop_mode)
                    refs.append((idx, getattr(rf, "name", None), cat_name, job_key))
                    if job_key not in seen_jobs:
                        seen_jobs.add(job_key)
                        unique_jobs.append(job_key)

            def _fetch_job(job_key: tuple[str, bool]):
                blob_name, crop_mode = job_key
                try:
                    data = download_blob_bytes(blob_name)
                except Exception:
                    return (job_key, None)
                if not data or not is_image_bytes(data):
                    return (job_key, None)
                return (
                    job_key,
                    prepare_pdf_photo(data, crop_for_gallery=crop_mode),
                )

            prepared_by_job: dict[tuple[str, bool], dict] = {}
            if unique_jobs:
                with _cf.ThreadPoolExecutor(max_workers=16) as pool:
                    for job_key, prep in pool.map(_fetch_job, unique_jobs):
                        if prep is not None:
                            prepared_by_job[job_key] = prep

            per_recap: dict[int, list[dict]] = {
                i: [] for i in range(len(ordered))
            }
            for idx, rf_name, cat_name, job_key in refs:
                prep = prepared_by_job.get(job_key)
                if prep is not None:
                    per_recap[idx].append(
                        {
                            **prep,
                            "name": rf_name,
                            "category": cat_name,
                        }
                    )

            recaps_with_images: list = []
            total_consumers = 0
            any_consumer_data = False
            for idx, (kind, recap) in enumerate(ordered):
                recaps_with_images.append((recap, per_recap[idx]))
                if kind == "CustomRecap":
                    te = getattr(recap, "total_engagements", None)
                    if isinstance(te, (int, float)) and te:
                        total_consumers += int(te)
                        any_consumer_data = True
                else:
                    for eng in recap.consumer_engagements.all():
                        tc = getattr(eng, "total_consumer", None)
                        if isinstance(tc, (int, float)):
                            total_consumers += int(tc)
                            any_consumer_data = True
                        break  # only the first row

            # Title / subtitle defaults — compute after event_meta if caller left
            # title blank so single-brand reports read "<Brand> — Campaign Report"
            # instead of a generic "Campaign Report" h1.
            first_event = getattr(recaps[0], "event", None)
            tenant = (
                getattr(first_event, "tenant", None)
                if first_event
                else getattr(recaps[0], "tenant", None)
            )
            tenant_name = (getattr(tenant, "name", None) or "").strip()
            caller_title = (title or "").strip()
            caller_subtitle = (subtitle or "").strip()
            resolved_title = caller_title or (
                f"{tenant_name} — Campaign Report" if tenant_name else "Campaign Report"
            )
            resolved_subtitle = caller_subtitle or (
                f"{tenant_name} · Field Activation Report"
                if tenant_name and not caller_title
                else (tenant_name or "Campaign Report")
            )

            # ─── Event metadata block for the email body ─────────────────
            # We surface the event name(s), date(s), state(s), and store
            # name(s) above the KPI panel so the recipient sees campaign
            # context without opening the PDF. All collapsing logic is
            # defensive — events with no date/state/retailer just drop out
            # of the label instead of rendering "None".

            def _fmt_date(dt):
                if not dt:
                    return None
                try:
                    return dt.strftime("%b %-d, %Y")
                except Exception:
                    return None

            events_seen = []
            event_names: list[str] = []
            event_dates: list = []
            state_codes: list[str] = []
            retailer_names: list[str] = []
            store_addresses: list[str] = []
            for recap in recaps:
                ev = getattr(recap, "event", None)
                if ev is None or ev.id in {e.id for e in events_seen}:
                    continue
                events_seen.append(ev)
                if ev.name:
                    event_names.append(ev.name)
                d = getattr(ev, "date", None) or getattr(ev, "start_time", None)
                if d:
                    event_dates.append(d)
                st = getattr(ev, "state", None)
                if st and getattr(st, "code", None):
                    state_codes.append(st.code)
                ret = getattr(ev, "retailer", None)
                if ret and getattr(ret, "name", None):
                    retailer_names.append(ret.name)
                addr = (getattr(ev, "address", None) or "").strip()
                if addr:
                    store_addresses.append(addr)

            event_count = len(events_seen)

            # Event name: single name, or "<first> + N more"
            if not event_names:
                event_label = None
            elif len(event_names) == 1:
                event_label = event_names[0]
            else:
                event_label = (
                    f"{event_names[0]} + {len(event_names) - 1} more"
                )

            # Date / date range: single date, identical dates, or range.
            date_label = None
            if event_dates:
                days = sorted({d.date() for d in event_dates if d})
                if len(days) == 1:
                    date_label = days[0].strftime("%b %-d, %Y")
                elif days:
                    same_year = days[0].year == days[-1].year
                    start_fmt = "%b %-d" if same_year else "%b %-d, %Y"
                    date_label = (
                        f"{days[0].strftime(start_fmt)} – "
                        f"{days[-1].strftime('%b %-d, %Y')}"
                    )

            # State: unique codes, comma-joined; cap at 3.
            unique_states = sorted(set(state_codes))
            if not unique_states:
                state_label = None
            elif len(unique_states) <= 3:
                state_label = ", ".join(unique_states)
            else:
                state_label = (
                    f"{', '.join(unique_states[:3])} + "
                    f"{len(unique_states) - 3} more"
                )

            # Location: single retailer name + address if both present;
            # otherwise dedup retailer names or store count.
            location_label = None
            unique_retailers = []
            seen_r = set()
            for n in retailer_names:
                if n.lower() not in seen_r:
                    seen_r.add(n.lower())
                    unique_retailers.append(n)
            if len(events_seen) == 1:
                # Single-event: combine retailer + address on one line.
                bits: list[str] = []
                if unique_retailers:
                    bits.append(unique_retailers[0])
                if store_addresses:
                    bits.append(store_addresses[0])
                if bits:
                    location_label = " · ".join(bits)
            elif unique_retailers:
                if len(unique_retailers) == 1:
                    location_label = (
                        f"{unique_retailers[0]} ({event_count} stores)"
                    )
                elif len(unique_retailers) <= 3:
                    location_label = ", ".join(unique_retailers)
                else:
                    location_label = (
                        f"{', '.join(unique_retailers[:3])} + "
                        f"{len(unique_retailers) - 3} more"
                    )

            request_ids = [
                ev.request_id
                for ev in events_seen
                if getattr(ev, "request_id", None)
            ]
            event_meta = {
                "event_count": event_count,
                "event_label": event_label,
                "date_label": date_label,
                "state_label": state_label,
                "location_label": location_label,
                "client_name": tenant_name or None,
                "request_id": request_ids[0] if request_ids else None,
            }

            pdf_bytes = build_campaign_report_pdf(
                title=resolved_title,
                subtitle=resolved_subtitle,
                recaps_with_images=recaps_with_images,
                include_internal_notes=effective_include_internal,
            )

            return (
                pdf_bytes,
                len(recaps),
                total_consumers if any_consumer_data else None,
                resolved_title,
                resolved_subtitle,
                tenant_name,
                event_meta,
            )

        return await render_campaign_pdf()

    async def generate_campaign_report_pdf(self) -> str:
        """Combine N recaps into one client-deliverable PDF.

        Returns the public GCS URL of the rendered file. We don't tie
        this to a single RecapFile row because the deliverable spans
        many recaps; it lives at `campaign-reports/<uuid>-<ts>.pdf` and
        is purely a one-shot artifact callers can re-generate any time.

        Permission posture: requires authenticated user (set at the
        resolver layer). Cross-tenant isolation is enforced inside
        `build_campaign_report_pdf_with_meta`, which drops every recap
        outside the caller's member tenants (admins excepted).
        """
        if not isinstance(self.input, inputs.GenerateCampaignReportPdfInput):
            raise GraphQLError("Invalid input type.")

        # Delegate to the shared builder (handles legacy + custom recaps),
        # then upload the bytes and return the public URL. This used to
        # duplicate a legacy-only fetch, so selecting a custom recap failed
        # with "None of the supplied recap ids were found".
        (
            pdf_bytes,
            recap_count,
            *_rest,
        ) = await self.build_campaign_report_pdf_with_meta(
            recap_ids=self.input.recap_ids or [],
            title=self.input.title,
            subtitle=self.input.subtitle,
            include_internal_notes=bool(
                getattr(self.input, "include_internal_notes", False)
            ),
        )

        # The object is served from a public URL, so the name must not be
        # guessable: timestamp-to-the-second + recap count alone let anyone
        # enumerate other tenants' reports (and two exports in the same
        # second overwrote each other).
        import uuid as _uuid

        timestamp = django_timezone.now().strftime("%Y%m%d%H%M%S")
        blob_name = (
            f"campaign-reports/{timestamp}-{recap_count}-recaps-"
            f"{_uuid.uuid4().hex}.pdf"
        )
        upload_bytes(blob_name, pdf_bytes, content_type="application/pdf")
        return public_url(blob_name)

    async def generate_custom_recap_pdf(self) -> models.CustomRecapFile:
        """Generate a PDF with custom recap details and images."""
        if not isinstance(self.input, inputs.GenerateCustomRecapPdfInput):
            raise GraphQLError("Invalid input type.")

        try:
            custom_recap_id = resolve_id_to_int(self.input.id)
        except (TypeError, ValueError, GraphQLError):
            raise GraphQLError("Custom recap not found.")

        @sync_to_async
        def fetch_custom_recap():
            return (
                models.CustomRecap.objects.select_related(
                    "event",
                    "event__tenant",
                    "event__event_type",
                    # Event Date / State / Retailer fallbacks (mirror the
                    # event_date / event_state / event_retailer resolvers):
                    # the PDF helpers walk these chains when the recap's own
                    # FKs are null, so prefetch them to keep the render a
                    # single query and resolve the "Event Date / State /
                    # Retailer shows N/A" symptom on pre-#718 events.
                    "event__request",
                    "event__request__retailer",
                    "event__location__state",
                    "event__state",
                    "event__retailer__location__state",
                    "job",
                    "retailer",
                    "location",
                    "state",
                    "tenant",
                    "timezone",
                    "ambassador",
                    "ambassador__user",
                    "custom_recap_template",
                    "created_by",
                    "updated_by",
                )
                .prefetch_related(
                    Prefetch(
                        "custom_recap_files",
                        queryset=models.CustomRecapFile.objects.select_related(
                            "file_type",
                            "file_recap_category",
                        ),
                    ),
                    Prefetch(
                        "custom_recap_product_sample",
                        queryset=models.CustomRecapProductSample.objects.select_related(
                            "product"
                        ),
                    ),
                    Prefetch(
                        "custom_recap_sale_performance",
                        queryset=models.CustomRecapSalePerformance.objects.select_related(
                            "product",
                            "type_of_good",
                        ),
                    ),
                    Prefetch(
                        "custom_field_value",
                        queryset=models.CustomFieldValue.objects.select_related(
                            "custom_field",
                            "custom_field__recap_section",
                        ),
                    ),
                )
                .get(id=custom_recap_id)
            )

        try:
            custom_recap = await fetch_custom_recap()
        except models.CustomRecap.DoesNotExist:
            raise GraphQLError("Custom recap not found.")

        # Cross-tenant READ gate (follow-up to #708). Same leak as the legacy
        # generate_recap_pdf path: loaded by raw PK gated only by
        # StrictIsAuthenticated. CustomRecap carries a direct tenant FK.
        await self._assert_caller_authorized_for_recap_tenant(
            custom_recap.tenant_id,
            action="export",
            record_label="Custom recap",
        )
        await self._assert_recap_pdf_access(
            custom_recap,
            tenant_id=custom_recap.tenant_id,
            record_label="Custom recap",
        )

        # Reuse only when the stored Spark PDF already reflects the
        # current approval badge AND the GCS object still exists
        # (see generate_recap_pdf / _find_reusable_pdf_file).
        from utils.db import run_offthread

        def existing_current_custom_pdf():
            return _find_reusable_pdf_file(custom_recap)

        existing_pdf = await run_offthread(existing_current_custom_pdf)
        if existing_pdf:
            return existing_pdf

        def build_and_upload_custom_recap_pdf():
            # Parallel blob fetch — same approach as the standard recap
            # path. Big custom recaps (Liquid Death has 60+ images per
            # event) used to take 20s+ sequentially.
            import concurrent.futures as _cf

            candidates: list[tuple[object, str]] = []
            for crf in custom_recap.custom_recap_files.all():
                if not should_embed_recap_file(crf):
                    continue
                blob_name = extract_blob_name_from_url(str(crf.url))
                if not blob_name:
                    continue
                candidates.append((crf, blob_name))

            def _fetch(item):
                crf, blob_name = item
                try:
                    data = download_blob_bytes(blob_name)
                except Exception:
                    return None
                if not data or not is_image_bytes(data):
                    return None
                cat_name = (
                    crf.file_recap_category.name
                    if crf.file_recap_category
                    else "Uncategorized"
                )
                is_paperwork = bool(_PAPERWORK_IMAGE_RE.search(cat_name))
                prepared = prepare_pdf_photo(
                    data, crop_for_gallery=not is_paperwork
                )
                if not prepared:
                    return None
                return {
                    **prepared,
                    "name": crf.name,
                    "category": cat_name,
                }

            image_entries: list[dict] = []
            if candidates:
                with _cf.ThreadPoolExecutor(max_workers=16) as pool:
                    for entry in pool.map(_fetch, candidates):
                        if entry is not None:
                            image_entries.append(entry)

            # Image-type custom FIELDS (e.g. "Product Purchase Receipt
            # (Image)") store the GCS blob path as their CustomFieldValue
            # .value. Those aren't custom_recap_files, so the loop above
            # never fetched them — they rendered as raw path text in the
            # PDF. Collect any field value that looks like an image blob
            # (non-empty string whose path ends in a known image
            # extension) and fetch it through the SAME parallel pool. We
            # store raw bytes keyed by the original blob path; the HTML
            # builder calls bytes_to_data_uri, which performs the same
            # HEIC→JPG conversion the attachments path relies on (so a
            # .heic receipt still renders — WeasyPrint can't decode HEIC).
            field_candidates: list[tuple[str, str]] = []
            seen_field_blobs: set[str] = set()
            for cfv in custom_recap.custom_field_value.all():
                raw_value = cfv.value
                if not isinstance(raw_value, str) or not raw_value.strip():
                    continue
                path = raw_value.split("?", 1)[0].split("#", 1)[0]
                _, _, ext = path.rpartition(".")
                if not ext or f".{ext.lower()}" not in IMAGE_EXTENSIONS:
                    continue
                if raw_value in seen_field_blobs:
                    continue
                blob_name = extract_blob_name_from_url(raw_value)
                if not blob_name:
                    continue
                seen_field_blobs.add(raw_value)
                # Carry the original value as the key so the renderer can
                # match it against CustomFieldValue.value.
                field_candidates.append((raw_value, blob_name))

            def _fetch_field(item):
                value_key, blob_name = item
                try:
                    data = download_blob_bytes(blob_name)
                except Exception:
                    return None
                if not data or not is_image_bytes(data):
                    return None
                return (value_key, data)

            custom_field_images: dict[str, bytes] = {}
            if field_candidates:
                with _cf.ThreadPoolExecutor(max_workers=16) as pool:
                    for result in pool.map(_fetch_field, field_candidates):
                        if result is not None:
                            value_key, data = result
                            custom_field_images[value_key] = data

            pdf_bytes = build_recap_pdf(
                custom_recap,
                image_entries,
                custom_field_images=custom_field_images,
            )
            timestamp = django_timezone.now().strftime("%Y%m%d%H%M%S")
            pdf_blob_name = f"recaps/pdfs/custom-{custom_recap.uuid}-{timestamp}.pdf"
            upload_bytes(pdf_blob_name, pdf_bytes, content_type="application/pdf")
            return pdf_blob_name

        blob_name = await run_offthread(build_and_upload_custom_recap_pdf)

        def create_custom_recap_pdf_file():
            file_type = FileType.objects.filter(
                Q(extension__iexact=".pdf") | Q(extension__iexact="pdf")
            ).first()
            if not file_type:
                raise GraphQLError("No PDF file type available.")
            existing_files = list(
                models.CustomRecapFile.objects.filter(
                    custom_recap=custom_recap,
                    file_type=file_type,
                )
            )
            existing_blob_names = [
                extract_blob_name_from_url(str(item.url)) for item in existing_files
            ]
            if existing_files:
                models.CustomRecapFile.objects.filter(
                    id__in=[item.id for item in existing_files]
                ).delete()
            custom_recap_file = models.CustomRecapFile.objects.create(
                name=f"Custom Recap PDF - {custom_recap.name}",
                url=blob_name,
                file_type=file_type,
                custom_recap=custom_recap,
                approved=False,
                created_by=self.user,
            )
            return custom_recap_file, existing_blob_names

        try:
            (
                custom_recap_file,
                existing_blob_names,
            ) = await run_offthread(create_custom_recap_pdf_file)
        except Exception:
            await run_offthread(delete_blob, blob_name)
            raise
        if any(existing_blob_names):
            def _cleanup_old_custom_blobs():
                for existing_blob_name in existing_blob_names:
                    if existing_blob_name:
                        delete_blob(existing_blob_name)

            await run_offthread(_cleanup_old_custom_blobs)
        return custom_recap_file


@strawberry.type
class RecapMutations:
    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_recap(
        self,
        info: strawberry.Info,
        input: inputs.CreateRecapInput,
    ) -> types.RecapDetailResponse:
        """Create a new recap with multiple files."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.create_recap()
            # Reload with the same related-object strategy used by recap queries
            # so mutation responses can include nested recap data consistently.
            recap = await sync_to_async(RecapQueriesService().get_queryset().get)(
                id=recap.id
            )
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="Recap created successfully.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_recap(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRecapInput,
    ) -> types.RecapDetailResponse:
        """Update an existing recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.update_recap()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="Recap updated successfully.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.CreateCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Create a new custom recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.create_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap created successfully.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def import_connecteam_recap_pdf(
        self,
        info: strawberry.Info,
        input: inputs.ImportConnecteamRecapPdfInput,
    ) -> types.ImportConnecteamRecapPdfResponse:
        """Draft a CustomRecap from a Connecteam PDF.

        Preferred path: client PUTs the PDF to GCS via getUploadUrl, then
        sends pdfGcsPath. We enqueue the parse so a 100MB file never
        travels through GraphQL. pdfBase64 remains for tests / old clients.
        """
        import base64
        import uuid as _uuid

        from recaps.mutation_parts.connecteam import (
            enqueue_connecteam_import,
            execute_connecteam_import_from_bytes,
            is_valid_connecteam_gcs_path,
            write_connecteam_job,
        )

        user = info.context.request.user

        try:
            event_id = resolve_id_to_int(input.event_id)
            event = await sync_to_async(
                Event.objects.select_related("tenant").get
            )(id=event_id)
        except (Event.DoesNotExist, TypeError, ValueError, GraphQLError):
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="Event not found.",
                input_obj=input,
            )

        try:
            template_id = resolve_id_to_int(input.custom_recap_template_id)
            template = await sync_to_async(
                models.CustomRecapTemplate.objects.get
            )(id=template_id)
        except (
            models.CustomRecapTemplate.DoesNotExist,
            TypeError,
            ValueError,
            GraphQLError,
        ):
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="Custom recap template not found.",
                input_obj=input,
            )

        if template.tenant_id != event.tenant_id:
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="Template does not belong to the event tenant.",
                input_obj=input,
            )

        # Tenant write gate: admins anywhere, never ambassadors, everyone
        # else only inside the event's own tenant.
        try:
            gate = RecapMutationService()
            await gate.set_user(info)
            await gate._assert_caller_authorized_for_recap_tenant(
                event.tenant_id,
                action="import",
                block_ambassadors=True,
                record_label="Event",
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

        gcs_path = (getattr(input, "pdf_gcs_path", None) or "").strip()
        # Only PDFs uploaded through getUploadUrl's import prefix may be
        # read back here — never an arbitrary object in the bucket.
        if gcs_path and not is_valid_connecteam_gcs_path(gcs_path):
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="Invalid PDF upload path.",
                input_obj=input,
            )
        if gcs_path:
            job_id = str(_uuid.uuid4())
            await sync_to_async(write_connecteam_job)(
                job_id, {"status": "pending", "message": "Importing…"}
            )
            await sync_to_async(enqueue_connecteam_import)(
                {
                    "job_id": job_id,
                    "blob_name": gcs_path,
                    "event_id": event.id,
                    "template_id": template.id,
                    "user_id": user.id,
                    "name": (input.name or "").strip() or None,
                }
            )
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=True,
                message="Importing…",
                input_obj=input,
                queued=True,
                job_id=job_id,
            )

        if not input.pdf_base64:
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="Upload the PDF to storage first (pdfGcsPath), or send pdfBase64.",
                input_obj=input,
            )

        try:
            pdf_bytes = base64.b64decode(input.pdf_base64, validate=True)
        except Exception:
            return build_mutation_response(
                types.ImportConnecteamRecapPdfResponse,
                success=False,
                message="pdf_base64 is not valid base64.",
                input_obj=input,
            )
        return await execute_connecteam_import_from_bytes(
            user=user,
            event=event,
            template=template,
            pdf_bytes=pdf_bytes,
            name=input.name,
            input_obj=input,
        )


    @relay.mutation(permission_classes=[IsSparkAdminAccess])
    async def parse_connecteam_recap_pdf(
        self,
        info: strawberry.Info,
        input: inputs.ParseConnecteamRecapPdfInput,
    ) -> types.ParseConnecteamRecapPdfResponse:
        """Parse a Connecteam recap PDF and return its values mapped onto
        the STANDARD recap form's fields — WITHOUT creating anything.

        Powers the "Import from Connecteam PDF" pre-fill on the admin
        recap-build form (SparkRecapCreate): the admin drops a PDF, we
        scrape the numbers, the form fills in, and they review + edit
        before submitting via createRecap. Read-only: no DB writes, no
        event/template needed. (The CustomRecap import flow lives in
        import_connecteam_recap_pdf.)
        """
        import base64

        from recaps.connecteam import parse_pdf_bytes, map_legacy_fields
        from recaps.mutation_parts.connecteam import is_valid_connecteam_gcs_path
        from utils.gcs import download_blob_bytes

        request = getattr(info.context, "request", None)
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return build_mutation_response(
                types.ParseConnecteamRecapPdfResponse,
                success=False,
                message="Authentication required.",
                input_obj=input,
            )
        role_slug, is_staff, is_super, email = await resolve_request_user_access(
            user, request=request
        )
        if not _is_admin_access(role_slug, is_staff, is_super, email):
            return build_mutation_response(
                types.ParseConnecteamRecapPdfResponse,
                success=False,
                message="Only Spark admins can parse Connecteam PDFs.",
                input_obj=input,
            )

        gcs_path = (getattr(input, "pdf_gcs_path", None) or "").strip()
        if gcs_path:
            if not is_valid_connecteam_gcs_path(gcs_path):
                return build_mutation_response(
                    types.ParseConnecteamRecapPdfResponse,
                    success=False,
                    message="Invalid PDF upload path.",
                    input_obj=input,
                )
            try:
                pdf_bytes = await sync_to_async(download_blob_bytes)(gcs_path)
            except Exception as e:
                logging.getLogger(__name__).exception(
                    "connecteam-parse: GCS download failed path=%s",
                    gcs_path,
                )
                return build_mutation_response(
                    types.ParseConnecteamRecapPdfResponse,
                    success=False,
                    message=f"Couldn't read uploaded PDF from storage: {e}",
                    input_obj=input,
                )
            if not pdf_bytes:
                return build_mutation_response(
                    types.ParseConnecteamRecapPdfResponse,
                    success=False,
                    message="Uploaded PDF is empty or missing from storage.",
                    input_obj=input,
                )
        elif input.pdf_base64:
            try:
                pdf_bytes = base64.b64decode(input.pdf_base64, validate=True)
            except Exception:
                return build_mutation_response(
                    types.ParseConnecteamRecapPdfResponse,
                    success=False,
                    message="pdf_base64 is not valid base64.",
                    input_obj=input,
                )
        else:
            return build_mutation_response(
                types.ParseConnecteamRecapPdfResponse,
                success=False,
                message="Upload the PDF to storage first (pdfGcsPath), or send pdfBase64.",
                input_obj=input,
            )

        try:
            parsed = await sync_to_async(parse_pdf_bytes)(pdf_bytes)
        except Exception as e:
            logging.getLogger(__name__).exception(
                "connecteam-parse: PDF parse failed",
            )
            return build_mutation_response(
                types.ParseConnecteamRecapPdfResponse,
                success=False,
                message=f"Couldn't read PDF: {e}",
                input_obj=input,
            )

        if not parsed.raw_pairs:
            total_text = "\n".join(parsed.page_texts)
            preview = total_text[:200].replace("\n", " ⏎ ").strip()
            return build_mutation_response(
                types.ParseConnecteamRecapPdfResponse,
                success=False,
                message=(
                    f"No labeled fields found in PDF "
                    f"(pages={len(parsed.page_texts)}, "
                    f"text={len(total_text)}c). The parser looks for "
                    f"'Label::' or 'Label:' pairs. Extracted text "
                    f"started with: {preview!r}"
                ),
                input_obj=input,
            )

        fields, matched = map_legacy_fields(parsed)
        raw_pairs = [
            types.ConnecteamRawPair(label=label, value=str(value))
            for label, value in parsed.raw_pairs.items()
        ]

        return build_mutation_response(
            types.ParseConnecteamRecapPdfResponse,
            success=True,
            message=(
                f"Parsed PDF: {matched} field(s) recognized "
                f"out of {len(parsed.raw_pairs)} found. Review the "
                f"pre-filled values before submitting."
            ),
            input_obj=input,
            matched_count=matched,
            raw_pairs=raw_pairs,
            total_consumer=fields.get("total_consumer"),
            first_time=fields.get("first_time"),
            brand_aware=fields.get("brand_aware"),
            willing=fields.get("willing"),
            not_willing=fields.get("not_willing"),
            products_sold=fields.get("products_sold"),
            total_cans_sold=fields.get("total_cans_sold"),
            total_packs_sold=fields.get("total_packs_sold"),
            account_spend=fields.get("account_spend"),
            traffic_description=fields.get("traffic_description"),
            competitive_presence=fields.get("competitive_presence"),
            quotes=fields.get("quotes"),
            feedback=fields.get("feedback"),
            demographics=fields.get("demographics"),
            positive_stories=fields.get("positive_stories"),
            reasons_to_decline=fields.get("reasons_to_decline"),
            do_differently=fields.get("do_differently"),
            account_notes=fields.get("account_notes"),
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_custom_recap_mobile(
        self,
        info: strawberry.Info,
        input: inputs.CreateCustomRecapMobileInput,
    ) -> types.CustomRecapDetailResponse:
        """Create a new custom recap scoped to the logged ambassador (mobile)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.create_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap created successfully.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.UpdateCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Update an existing custom recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.update_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap updated successfully.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_custom_recap_mobile(
        self,
        info: strawberry.Info,
        input: inputs.UpdateCustomRecapMobileInput,
    ) -> types.CustomRecapDetailResponse:
        """Update a custom recap scoped to the logged ambassador (mobile)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.update_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap updated successfully.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_custom_field(
        self,
        info: strawberry.Info,
        input: inputs.CreateCustomFieldInput,
    ) -> types.CustomFieldDetailResponse:
        """Create a new custom field."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_field = await service.create_custom_field()
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=True,
                message="Custom field created successfully.",
                input_obj=input,
                custom_field=custom_field,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_custom_field(
        self,
        info: strawberry.Info,
        input: inputs.UpdateCustomFieldInput,
    ) -> types.CustomFieldDetailResponse:
        """Update an existing custom field."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_field = await service.update_custom_field()
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=True,
                message="Custom field updated successfully.",
                input_obj=input,
                custom_field=custom_field,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_custom_recap_template(
        self,
        info: strawberry.Info,
        input: inputs.CreateCustomRecapTemplateInput,
    ) -> types.CustomRecapTemplateDetailResponse:
        """Create a new custom recap template."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap_template = await service.create_custom_recap_template()
            return build_mutation_response(
                types.CustomRecapTemplateDetailResponse,
                success=True,
                message="Custom recap template created successfully.",
                input_obj=input,
                custom_recap_template=custom_recap_template,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapTemplateDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_custom_recap_template(
        self,
        info: strawberry.Info,
        input: inputs.UpdateCustomRecapTemplateInput,
    ) -> types.CustomRecapTemplateDetailResponse:
        """Update an existing custom recap template."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap_template = await service.update_custom_recap_template()
            return build_mutation_response(
                types.CustomRecapTemplateDetailResponse,
                success=True,
                message="Custom recap template updated successfully.",
                input_obj=input,
                custom_recap_template=custom_recap_template,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapTemplateDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def remove_custom_field(
        self,
        info: strawberry.Info,
        input: inputs.RemoveCustomFieldInput,
    ) -> types.CustomFieldDetailResponse:
        """Force-delete a custom field from a template (admin-only
        cleanup path). Default: errors if the field has submitted
        values. Pass deleteValues=true to cascade those rows."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_field = await service.remove_custom_field()
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=True,
                message="Custom field removed.",
                input_obj=input,
                custom_field=custom_field,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_custom_recap_field_type(
        self,
        info: strawberry.Info,
        input: inputs.CreateCustomRecapFieldTypeInput,
    ) -> types.CustomRecapFieldTypeDetailResponse:
        """Create a new custom recap field type."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap_field_type = await service.create_custom_recap_field_type()
            return build_mutation_response(
                types.CustomRecapFieldTypeDetailResponse,
                success=True,
                message="Custom recap field type created successfully.",
                input_obj=input,
                custom_recap_field_type=custom_recap_field_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapFieldTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_custom_recap_field_type(
        self,
        info: strawberry.Info,
        input: inputs.UpdateCustomRecapFieldTypeInput,
    ) -> types.CustomRecapFieldTypeDetailResponse:
        """Update an existing custom recap field type."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap_field_type = await service.update_custom_recap_field_type()
            return build_mutation_response(
                types.CustomRecapFieldTypeDetailResponse,
                success=True,
                message="Custom recap field type updated successfully.",
                input_obj=input,
                custom_recap_field_type=custom_recap_field_type,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapFieldTypeDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def create_recap_section(
        self,
        info: strawberry.Info,
        input: inputs.CreateRecapSectionInput,
    ) -> types.RecapSectionDetailResponse:
        """Create a new recap section."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap_section = await service.create_recap_section()
            return build_mutation_response(
                types.RecapSectionDetailResponse,
                success=True,
                message="Recap section created successfully.",
                input_obj=input,
                recap_section=recap_section,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapSectionDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def update_recap_section(
        self,
        info: strawberry.Info,
        input: inputs.UpdateRecapSectionInput,
    ) -> types.RecapSectionDetailResponse:
        """Update an existing recap section."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap_section = await service.update_recap_section()
            return build_mutation_response(
                types.RecapSectionDetailResponse,
                success=True,
                message="Recap section updated successfully.",
                input_obj=input,
                recap_section=recap_section,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapSectionDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def move_custom_field_to_section(
        self,
        info: strawberry.Info,
        input: inputs.MoveCustomFieldToSectionInput,
    ) -> types.CustomFieldDetailResponse:
        """Move a custom field into a different section of the same
        template (structure edit). Preserves the field + its captured
        values; rejects cross-template / cross-tenant moves. Tenant-scoped."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_field = await service.move_custom_field_to_section()
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=True,
                message="Custom field moved successfully.",
                input_obj=input,
                custom_field=custom_field,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomFieldDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_recap_section(
        self,
        info: strawberry.Info,
        input: inputs.DeleteRecapSectionInput,
    ) -> types.DeleteRecapSectionResponse:
        """Delete an EMPTY recap section (structure edit). Refuses if the
        section still has fields ("Move or remove this section's fields
        before deleting it."). Tenant-scoped."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap_section = await service.delete_recap_section()
            return build_mutation_response(
                types.DeleteRecapSectionResponse,
                success=True,
                message="Recap section deleted successfully.",
                input_obj=input,
                deleted_recap_section_uuid=str(recap_section.uuid),
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DeleteRecapSectionResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_recap(
        self,
        info: strawberry.Info,
        input: inputs.DeleteRecapInput,
    ) -> types.DeleteRecapResponse:
        """Delete a legacy Recap (tenant-scoped, admin-only).

        Frees the event for a fresh recap and removes the row from every
        list. Returns the deleted uuid so the web client can prune the
        Relay store without a refetch.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.delete_recap()
            return build_mutation_response(
                types.DeleteRecapResponse,
                success=True,
                message="Recap deleted successfully.",
                input_obj=input,
                deleted_recap_uuid=str(recap.uuid),
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DeleteRecapResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.DeleteCustomRecapInput,
    ) -> types.DeleteCustomRecapResponse:
        """Delete a CustomRecap (tenant-scoped, admin-only).

        Custom-template counterpart to deleteRecap. Frees the event for a
        new recap and drops the row from the recaps list. Returns the
        deleted uuid for a Relay store prune.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.delete_custom_recap()
            return build_mutation_response(
                types.DeleteCustomRecapResponse,
                success=True,
                message="Recap deleted successfully.",
                input_obj=input,
                deleted_custom_recap_uuid=str(recap.uuid),
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.DeleteCustomRecapResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def add_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.AddRecapFileInput,
    ) -> types.RecapDetailResponse:
        """Attach an already-uploaded blob to an existing recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.add_recap_file()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="File attached to recap.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def add_custom_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.AddCustomRecapFileInput,
    ) -> types.CustomRecapDetailResponse:
        """Attach an already-uploaded blob to an existing custom recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.add_custom_recap_file()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="File attached to recap.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def remove_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.RemoveRecapFileInput,
    ) -> types.RecapDetailResponse:
        """Remove a photo/receipt from a recap (deletes file + blob)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.remove_recap_file()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="File removed from recap.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_custom_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.DeleteCustomRecapFileInput,
    ) -> types.CustomRecapDetailResponse:
        """Remove a file from a custom recap's Evidences gallery.

        Hard-deletes the CustomRecapFile row (leaves the GCS blob) and
        returns the parent custom recap so the gallery re-renders from the
        refreshed file list. Tenant-scoped + admin-only.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.delete_custom_recap_file()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="File removed from recap.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def recategorize_custom_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.RecategorizeCustomRecapFileInput,
    ) -> types.CustomRecapDetailResponse:
        """Move a custom-recap file into a target FileRecapCategory bucket.

        Ignite staff/admin-only and tenant-scoped. Resolves ``categoryId`` first
        within the recap's tenant or matches/creates ``categoryName``
        case-insensitively on the recap's tenant, then returns the parent custom
        recap so Relay updates the Evidences gallery cleanly.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.recategorize_custom_recap_file()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="File recategorized.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def set_custom_recap_file_category(
        self,
        info: strawberry.Info,
        input: inputs.SetCustomRecapFileCategoryInput,
    ) -> types.CustomRecapDetailResponse:
        """Move a custom-recap file into a different section (e.g. Receipts).

        Re-files a clumped image into the tenant's chosen FileRecapCategory
        and returns the parent custom recap so the gallery re-groups from the
        refreshed file list. Tenant-scoped.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.set_custom_recap_file_category()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="File moved.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def delete_recap_file(
        self,
        info: strawberry.Info,
        input: inputs.DeleteRecapFileInput,
    ) -> types.RecapFileDetailResponse:
        """Delete a recap file and its blob."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            await service.delete_recap_file()
            return build_mutation_response(
                types.RecapFileDetailResponse,
                success=True,
                message="Recap file deleted successfully.",
                input_obj=input,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapFileDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_recap(
        self,
        info: strawberry.Info,
        input: inputs.ApproveRecapInput,
    ) -> types.RecapDetailResponse:
        """Approve or decline a recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.approve_recap()
            message = (
                "Recap approved successfully."
                if input.approved
                else "Recap declined successfully."
            )
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message=message,
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def approve_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.ApproveCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Approve or decline a custom recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.approve_custom_recap()
            message = (
                "Custom recap approved successfully."
                if input.approved
                else "Custom recap declined successfully."
            )
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message=message,
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def archive_recap(
        self,
        info: strawberry.Info,
        input: inputs.ArchiveRecapInput,
    ) -> types.RecapDetailResponse:
        """Park a legacy recap without deleting it or emailing the client."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.archive_recap()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="Recap archived.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def unarchive_recap(
        self,
        info: strawberry.Info,
        input: inputs.UnarchiveRecapInput,
    ) -> types.RecapDetailResponse:
        """Restore a legacy recap to Needs review (if still unapproved)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap = await service.unarchive_recap()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="Recap restored.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def archive_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.ArchiveCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Park a custom recap without deleting it or emailing the client."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.archive_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap archived.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def unarchive_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.UnarchiveCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Restore a custom recap to Needs review (if still unapproved)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.unarchive_custom_recap()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Custom recap restored.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def decide_retailer_proposal(
        self,
        info: strawberry.Info,
        input: inputs.DecideRetailerProposalInput,
    ) -> types.RetailerProposalResponse:
        """Accept or dismiss Spark's suggested retailer for an event."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            name = await service.decide_retailer_proposal()
            return build_mutation_response(
                types.RetailerProposalResponse,
                success=True,
                message=f"Retailer set to {name}." if name else "Suggestion dismissed.",
                input_obj=input,
                retailer_name=name,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RetailerProposalResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def map_custom_recap_store(
        self,
        info: strawberry.Info,
        input: inputs.MapCustomRecapStoreInput,
    ) -> types.CustomRecapDetailResponse:
        """Map a 3rd-party typed store to a retailer or chain."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.map_custom_recap_store()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Store mapped.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def suggest_custom_recap_store(
        self,
        info: strawberry.Info,
        input: inputs.SuggestCustomRecapStoreInput,
    ) -> types.CustomRecapDetailResponse:
        """Ignite staff: refresh Places + OpenAI maybe-matches for a typed store."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.suggest_custom_recap_store()
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message="Store suggestions updated.",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_approve_recaps(
        self,
        info: strawberry.Info,
        input: inputs.BulkApproveRecapsInput,
    ) -> types.BulkRecapsResponse:
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            updated, errors = await service.bulk_approve_recaps()
            skipped = int(getattr(service, "_last_bulk_skipped", 0) or 0)
            if errors:
                # updated_count is what actually moved; the message is the
                # first reason (the web app says "Approved X of Y" itself).
                reason = errors[0]
                if len(errors) > 1:
                    reason += f" (and {len(errors) - 1} more)"
                return build_mutation_response(
                    types.BulkRecapsResponse,
                    success=False,
                    message=reason,
                    input_obj=input,
                    updated_count=updated,
                    skipped_count=skipped,
                )
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=True,
                message=(
                    f"Updated {updated} recap(s) ({skipped} flagged skipped)."
                    if skipped
                    else f"Updated {updated} recap(s)."
                ),
                input_obj=input,
                updated_count=updated,
                skipped_count=skipped,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=False,
                message=str(e),
                input_obj=input,
                updated_count=0,
                skipped_count=0,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def bulk_approve_clean_recaps(
        self,
        info: strawberry.Info,
        input: inputs.BulkApproveCleanRecapsInput,
    ) -> types.BulkRecapsResponse:
        """Confidence-gated ops bulk approve: approves ONLY recaps whose
        deterministic triage label is strictly `clean` (zero open flags)."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            approved_count, skipped_count, errors = (
                await service.bulk_approve_clean_recaps()
            )
            if errors and approved_count == 0:
                return build_mutation_response(
                    types.BulkRecapsResponse,
                    success=False,
                    message=errors[0],
                    input_obj=input,
                    updated_count=0,
                    skipped_count=skipped_count,
                )
            msg = (
                f"Approved {approved_count} clean recap"
                f"{'' if approved_count == 1 else 's'}"
                + (
                    f" ({skipped_count} needing review skipped)."
                    if skipped_count
                    else "."
                )
            )
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=True,
                message=msg,
                input_obj=input,
                updated_count=approved_count,
                skipped_count=skipped_count,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=False,
                message=str(e),
                input_obj=input,
                updated_count=0,
                skipped_count=0,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def mark_recaps_shared(
        self,
        info: strawberry.Info,
        input: inputs.MarkRecapsSharedInput,
    ) -> types.BulkRecapsResponse:
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            updated = await service.mark_recaps_shared()
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=True,
                message=f"Marked {updated} recap(s) shared.",
                input_obj=input,
                updated_count=updated,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.BulkRecapsResponse,
                success=False,
                message=str(e),
                input_obj=input,
                updated_count=0,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def share_recap_by_email(
        self,
        info: strawberry.Info,
        input: inputs.ShareRecapByEmailInput,
    ) -> types.ShareRecapByEmailResponse:
        """Email the public /r/:token recap link from the Share modal."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            share_url, sent = await service.share_recap_by_email()
            return build_mutation_response(
                types.ShareRecapByEmailResponse,
                success=True,
                message=f"Recap link emailed to {sent} recipient(s).",
                input_obj=input,
                share_url=share_url,
                sent_count=sent,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ShareRecapByEmailResponse,
                success=False,
                message=str(e),
                input_obj=input,
                sent_count=0,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def share_recaps_by_email(
        self,
        info: strawberry.Info,
        input: inputs.ShareRecapsByEmailInput,
    ) -> types.ShareRecapsByEmailResponse:
        """Bulk Share / Email from the Recaps list multi-select — one
        digest email per recipient listing every selected recap link."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            sent, shared = await service.share_recaps_by_email()
            return build_mutation_response(
                types.ShareRecapsByEmailResponse,
                success=True,
                message=(
                    f"Emailed {shared} recap link(s) to {sent} recipient(s)."
                ),
                input_obj=input,
                sent_count=sent,
                shared_count=shared,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.ShareRecapsByEmailResponse,
                success=False,
                message=str(e),
                input_obj=input,
                sent_count=0,
                shared_count=0,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def submit_recap_client_signoff(
        self,
        info: strawberry.Info,
        input: inputs.RecapClientSignoffInput,
    ) -> types.RecapClientSignoffResponse:
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            kind, recap = await service.submit_recap_client_signoff()
            kwargs = {"recap": recap} if kind == "legacy" else {"custom_recap": recap}
            return build_mutation_response(
                types.RecapClientSignoffResponse,
                success=True,
                message="Sign-off saved.",
                input_obj=input,
                **kwargs,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapClientSignoffResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def resolve_recap_client_feedback(
        self,
        info: strawberry.Info,
        input: inputs.ResolveRecapClientFeedbackInput,
    ) -> types.RecapClientSignoffResponse:
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            kind, recap = await service.resolve_recap_client_feedback()
            kwargs = {"recap": recap} if kind == "legacy" else {"custom_recap": recap}
            return build_mutation_response(
                types.RecapClientSignoffResponse,
                success=True,
                message=(
                    "Feedback reopened."
                    if input.reopen
                    else "Client feedback resolved."
                ),
                input_obj=input,
                **kwargs,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapClientSignoffResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def decline_custom_recap(
        self,
        info: strawberry.Info,
        input: inputs.DeclineCustomRecapInput,
    ) -> types.CustomRecapDetailResponse:
        """Decline a custom recap."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap = await service.decline_custom_recap()
            notified_suffix = (
                " and notified the ambassador."
                if (
                    getattr(input, "notify_ba", False)
                    or getattr(input, "request_retake", False)
                )
                else "."
            )
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=True,
                message=f"Custom recap sent back for revision{notified_suffix}",
                input_obj=input,
                custom_recap=custom_recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_recap_pdf(
        self,
        info: strawberry.Info,
        input: inputs.GenerateRecapPdfInput,
    ) -> types.RecapFileDetailResponse:
        """Generate a recap PDF and return the resulting file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            recap_file = await service.generate_recap_pdf()
            return build_mutation_response(
                types.RecapFileDetailResponse,
                success=True,
                message="Recap PDF generated successfully.",
                input_obj=input,
                recap_file=recap_file,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapFileDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def email_campaign_report(
        self,
        info: strawberry.Info,
        input: inputs.EmailCampaignReportInput,
    ) -> types.RecapExportResponse:
        """Generate the campaign-report PDF + email it as an
        attachment to the supplied recipients.

        Same recap selection + caps as `generateCampaignReportPdf`.
        Cover-letter `message` is optional. Returns success/error
        message; the response file_url field is left null (the PDF
        lives in the recipient's inbox, not GCS).
        """
        import re
        from recaps.envelopes import CampaignReportMailer

        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)

            raw_recipients = list(input.recipients or [])
            if not raw_recipients:
                raise GraphQLError("At least one recipient is required.")
            # Light email-format check — Resend will reject bad
            # addresses anyway but a structured error here is friendlier
            # than waiting for the API to bounce.
            email_re = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
            for r in raw_recipients:
                if not email_re.match((r or "").strip()):
                    raise GraphQLError(
                        f"Recipient {r!r} doesn't look like a valid email."
                    )

            # Build the PDF first — if there are no recaps or the
            # render fails we bail before composing the email.
            (
                pdf_bytes,
                recap_count,
                total_consumers,
                title,
                subtitle,
                tenant_name,
                event_meta,
            ) = await service.build_campaign_report_pdf_with_meta(
                recap_ids=input.recap_ids,
                title=input.title,
                subtitle=input.subtitle,
                include_internal_notes=bool(
                    getattr(input, "include_internal_notes", False)
                ),
            )

            from django.utils import timezone as django_timezone
            timestamp = django_timezone.now().strftime("%Y%m%d-%H%M")
            # Filename uses a sanitized title slug so the inbox preview
            # is readable. Falls back to a generic name if the title
            # only has non-alphanum characters.
            safe_title = re.sub(r"[^a-zA-Z0-9]+", "-", title).strip("-").lower()
            if not safe_title:
                safe_title = "campaign-report"
            pdf_filename = f"{safe_title}-{timestamp}.pdf"

            mailer = CampaignReportMailer(
                recipients=raw_recipients,
                campaign_title=title,
                campaign_subtitle=subtitle,
                cover_message=input.message,
                recap_count=recap_count,
                total_consumers=total_consumers,
                sender_tenant_name=tenant_name,
                event_meta=event_meta,
                pdf_bytes=pdf_bytes,
                pdf_filename=pdf_filename,
            )
            # send_async_now: don't wait for the RQ worker (no Redis
            # on Cloud Run) but also don't fire-and-forget — the
            # caller wants to know if the send actually queued.
            await mailer.send_async_now()

            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message=(
                    f"Sent {recap_count}-recap report to "
                    f"{len(raw_recipients)} recipient"
                    f"{'s' if len(raw_recipients) != 1 else ''}."
                ),
                input_obj=input,
                file_url=None,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_campaign_report_pdf(
        self,
        info: strawberry.Info,
        input: inputs.GenerateCampaignReportPdfInput,
    ) -> types.RecapExportResponse:
        """Bundle N recaps into one PDF deliverable for a client.

        Returns the public GCS URL on success — front-end opens it in
        a new tab (same pattern as the per-recap PDF). Single PDF, no
        attached RecapFile row, no auto-emailing.
        """
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.generate_campaign_report_pdf()
            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message="Campaign report generated.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def generate_custom_recap_pdf(
        self,
        info: strawberry.Info,
        input: inputs.GenerateCustomRecapPdfInput,
    ) -> types.CustomRecapFileDetailResponse:
        """Generate a custom recap PDF and return the resulting file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            custom_recap_file = await service.generate_custom_recap_pdf()
            return build_mutation_response(
                types.CustomRecapFileDetailResponse,
                success=True,
                message="Custom recap PDF generated successfully.",
                input_obj=input,
                custom_recap_file=custom_recap_file,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.CustomRecapFileDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def reassign_recap_event(
        self,
        info: strawberry.Info,
        input: inputs.ReassignRecapEventInput,
    ) -> types.RecapDetailResponse:
        """Move a recap from one Event to another within the same
        tenant. Fixes wrong-event mis-links (BA picked the wrong shift
        when filing) without forcing a re-file.

        Both events must belong to the same tenant — this avoids the
        cross-tenant leak surface and lines up with the implicit
        invariant elsewhere in the schema (recap.event.tenant matches
        the caller's tenant).

        Returns the updated recap so the UI can re-render with the
        new event link in place.
        """
        from events import models as e_models

        try:
            try:
                recap_pk = resolve_id_to_int(input.recap_id)
                new_event_pk = resolve_id_to_int(input.event_id)
            except (TypeError, ValueError, GraphQLError):
                raise GraphQLError("Invalid recap_id or event_id.")

            service = RecapMutationService.with_input(input)
            await service.set_user(info)

            # Cross-tenant write gate: verify the CALLER owns the recap's
            # CURRENT tenant before moving it. The inner _reassign already
            # forbids moving across tenants, but without this a foreign-tenant
            # caller could still re-link another tenant's recap to a different
            # event WITHIN that tenant by guessing its id. Scope off the
            # recap's current event tenant. BAs aren't blocked (this can be a
            # same-tenant fix-up); only foreign-tenant access is denied.
            current = await sync_to_async(
                models.Recap.objects.select_related("event").filter(pk=recap_pk).first
            )()
            if current is None or current.event is None:
                raise GraphQLError("Recap not found.")
            await service._assert_caller_authorized_for_recap_tenant(
                current.event.tenant_id,
                action="reassign",
                recap=current,
            )

            @sync_to_async
            def _reassign() -> models.Recap:
                recap = (
                    models.Recap.objects.select_related("event").filter(pk=recap_pk).first()
                )
                if not recap:
                    raise GraphQLError("Recap not found.")
                new_event = (
                    e_models.Event.objects.select_related("tenant")
                    .filter(pk=new_event_pk)
                    .first()
                )
                if not new_event:
                    raise GraphQLError("Target event not found.")
                # Cross-tenant guard: the new event must live in the
                # same tenant as the recap's current event. We compare
                # tenant_id rather than tenant objects to avoid an
                # extra fetch.
                current_tenant_id = (
                    recap.event.tenant_id if recap.event_id else None
                )
                if (
                    current_tenant_id is not None
                    and new_event.tenant_id is not None
                    and current_tenant_id != new_event.tenant_id
                ):
                    raise GraphQLError(
                        "Cannot move a recap across tenants."
                    )
                recap.event = new_event
                recap.save(update_fields=["event"])
                return recap

            recap = await _reassign()
            return build_mutation_response(
                types.RecapDetailResponse,
                success=True,
                message="Recap moved to the selected event.",
                input_obj=input,
                recap=recap,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapDetailResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def dismiss_missing_recaps(
        self,
        info: strawberry.Info,
        input: inputs.DismissMissingRecapsInput,
    ) -> types.DismissMissingRecapsResponse:
        """Mark Missing Recaps rows as owing no recap, with a reason.

        Ignite staff only. Writes dismissal records and nothing else: no
        recap, booking or attendance row changes, so hours, payroll and
        KPIs are untouched. The rows leave the Missing Recaps list, the
        "Recaps due" counts and every recap reminder until restored.
        """
        from events.staffing_board import _accessible_tenants
        from recaps.dismissals import DismissalError, dismiss_missing_recaps

        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return build_mutation_response(
                types.DismissMissingRecapsResponse,
                success=False,
                message="Only Ignite staff can dismiss a missing recap.",
                input_obj=input,
            )
        try:
            rows = await sync_to_async(dismiss_missing_recaps)(
                user=user,
                ambassador_event_uuids=input.ambassador_event_uuids,
                event_uuids=input.event_uuids,
                reason=input.reason,
                note=input.note,
            )
        except DismissalError as e:
            return build_mutation_response(
                types.DismissMissingRecapsResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        n = len(rows)
        return build_mutation_response(
            types.DismissMissingRecapsResponse,
            success=True,
            message=f"Dismissed {n} missing recap{'' if n == 1 else 's'}.",
            input_obj=input,
            dismissed_count=n,
            dismissal_uuids=[strawberry.ID(str(r.uuid)) for r in rows],
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def restore_missing_recaps(
        self,
        info: strawberry.Info,
        input: inputs.RestoreMissingRecapsInput,
    ) -> types.RestoreMissingRecapsResponse:
        """Undo a dismissal: the rows are owed a recap again everywhere.
        Ignite staff only. The dismissal record is kept, marked restored."""
        from events.staffing_board import _accessible_tenants
        from recaps.dismissals import DismissalError, restore_missing_recaps

        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return build_mutation_response(
                types.RestoreMissingRecapsResponse,
                success=False,
                message="Only Ignite staff can restore a missing recap.",
                input_obj=input,
            )
        try:
            n = await sync_to_async(restore_missing_recaps)(
                user=user, dismissal_uuids=input.dismissal_uuids
            )
        except DismissalError as e:
            return build_mutation_response(
                types.RestoreMissingRecapsResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        return build_mutation_response(
            types.RestoreMissingRecapsResponse,
            success=True,
            message=(
                f"Restored {n} missing recap{'' if n == 1 else 's'}."
                if n
                else "Already restored."
            ),
            input_obj=input,
            restored_count=n,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def attach_walkup_orphan(
        self,
        info: strawberry.Info,
        input: inputs.AttachWalkupOrphanInput,
    ) -> types.AttachWalkupOrphanResponse:
        """1-click attach a filed walk-up Event onto a Tracker request.

        Ignite staff only. Reuses ``events.walkin_link.attach_orphan_to_request``
        — unique same-day place match only (same rules as the nightly
        ``link_walkin_recaps_to_requests`` job). Powers the chip on
        /recaps/missing so ops can clear ghost RECAP DUE rows without CLI.
        """
        from events.models import Event as EventModel
        from events.models import Request as RequestModel
        from events.staffing_board import _accessible_tenants
        from events.walkin_link import WalkinAttachError, attach_orphan_to_request

        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message="Only Ignite staff can attach walk-up recaps.",
                input_obj=input,
            )

        orphan_uuid = str(input.orphan_event_uuid or "").strip()
        request_uuid = str(input.request_uuid or "").strip()
        if not orphan_uuid or not request_uuid:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message="orphan_event_uuid and request_uuid are required.",
                input_obj=input,
            )
        days = max(1, min(int(input.lookback_days or 45), 365))

        def _resolve_and_attach():
            orphan = (
                EventModel.objects.filter(uuid=orphan_uuid)
                .only("id", "uuid")
                .first()
            )
            req = (
                RequestModel.objects.filter(uuid=request_uuid)
                .only("id", "uuid")
                .first()
            )
            if orphan is None:
                raise WalkinAttachError("Walk-up event not found.")
            if req is None:
                raise WalkinAttachError("Request not found.")
            return attach_orphan_to_request(
                orphan.id, req.id, days_back=days
            )

        try:
            suggestion = await sync_to_async(_resolve_and_attach)()
        except WalkinAttachError as e:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:  # noqa: BLE001
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message=f"Attach failed: {e}",
                input_obj=input,
            )

        return build_mutation_response(
            types.AttachWalkupOrphanResponse,
            success=True,
            message="Walk-up recap attached to the Tracker request.",
            input_obj=input,
            linked_count=1,
            orphan_event_uuid=strawberry.ID(suggestion.orphan_event_uuid),
            request_uuid=strawberry.ID(suggestion.request_uuid),
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def attach_safe_walkup_orphans(
        self,
        info: strawberry.Info,
        input: inputs.AttachSafeWalkupOrphansInput,
    ) -> types.AttachWalkupOrphanResponse:
        """Bulk-apply every high-confidence walk-up → DUE request link.

        Ignite staff only. Same apply path as
        ``link_walkin_recaps_to_requests --apply`` for one tenant.
        """
        from events.staffing_board import _accessible_tenants
        from events.walkin_link import attach_all_safe_orphans
        from tenants.models import Tenant as TenantModel

        user = info.context.request.user
        is_admin, _allowed = await _accessible_tenants(user)
        if not is_admin:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message="Only Ignite staff can attach walk-up recaps.",
                input_obj=input,
            )

        resolved_tenant_id: int | None = None
        if input.tenant_id not in (None, ""):
            try:
                resolved_tenant_id = resolve_id_to_int(input.tenant_id)
            except (TypeError, ValueError, GraphQLError):
                return build_mutation_response(
                    types.AttachWalkupOrphanResponse,
                    success=False,
                    message="Invalid tenant id.",
                    input_obj=input,
                )
        if resolved_tenant_id is None:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message="tenant_id is required.",
                input_obj=input,
            )

        days = max(1, min(int(input.lookback_days or 45), 365))

        def _apply():
            tenant = TenantModel.objects.filter(pk=resolved_tenant_id).first()
            if tenant is None:
                raise GraphQLError("Tenant not found.")
            return attach_all_safe_orphans(tenant, days_back=days)

        try:
            result = await sync_to_async(_apply)()
        except GraphQLError as e:
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )
        except Exception as e:  # noqa: BLE001
            return build_mutation_response(
                types.AttachWalkupOrphanResponse,
                success=False,
                message=f"Attach failed: {e}",
                input_obj=input,
            )

        n = int(result.linked or 0)
        return build_mutation_response(
            types.AttachWalkupOrphanResponse,
            success=True,
            message=(
                f"Attached {n} walk-up recap{'' if n == 1 else 's'}."
                if n
                else "No safe walk-up matches to attach."
            ),
            input_obj=input,
            linked_count=n,
        )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def nudge_ambassador_for_recap(
        self,
        info: strawberry.Info,
        input: inputs.NudgeAmbassadorForRecapInput,
    ) -> types.NudgeRecapResponse:
        """Push "you still owe a recap" notification to a specific BA
        on a specific event. Powers the per-row "Nudge" button on the
        /recaps/missing admin drill-down.

        Sends to every active device on the BA's account. Returns the
        device count so the UI can show "Nudged on 2 devices" vs
        "Nudged but BA has no registered devices" (encourages admin to
        DM them instead).

        No-op (success=False) for AmbassadorEvents that already have
        a recap — avoids embarrassing nudges to a BA who already
        filed. Same idempotency guard the recap-nudge cron uses.
        """
        from ambassadors.push import send_push_to_user
        from ambassadors import models as a_models
        from events import models as e_models

        try:
            # Staff only: this pushes caller-written text to a BA's phone.
            role_slug, is_staff, is_super, email = (
                await resolve_request_user_access(info.context.request.user)
            )
            if not _is_admin_access(role_slug, is_staff, is_super, email):
                raise GraphQLError("Only Spark admins can nudge ambassadors.")

            ae_uuid = str(input.ambassador_event_uuid)
            if not ae_uuid:
                raise GraphQLError("ambassador_event_uuid is required.")

            @sync_to_async
            def _fetch():
                ae = (
                    a_models.AmbassadorEvent.objects.select_related(
                        "ambassador__user",
                        "event",
                        "event__retailer",
                    )
                    .filter(uuid=ae_uuid)
                    .first()
                )
                if not ae:
                    return (None, None, False)
                # Idempotency: if a recap already exists for this
                # event, don't push. The Inbox/Tracker UI will refresh
                # off the existing recap.
                already_filed = e_models.Event.objects.filter(
                    pk=ae.event_id, recaps__isnull=False
                ).exists()
                from recaps.dismissals import is_recap_dismissed

                ae._recap_dismissed = is_recap_dismissed(
                    ambassador_id=ae.ambassador_id, event_id=ae.event_id
                )
                return (ae, ae.ambassador.user if ae.ambassador else None,
                        already_filed)

            ae, user, already_filed = await _fetch()
            if not ae:
                raise GraphQLError("Shift assignment not found.")
            if getattr(ae, "_recap_dismissed", False):
                # Staff said no recap is owed here — never chase it.
                return build_mutation_response(
                    types.NudgeRecapResponse,
                    success=False,
                    message="This recap was dismissed — no nudge sent.",
                    input_obj=input,
                    devices_notified=0,
                )
            if not user:
                raise GraphQLError("Ambassador has no user account.")
            if already_filed:
                return build_mutation_response(
                    types.NudgeRecapResponse,
                    success=False,
                    message="Recap already filed — no nudge sent.",
                    input_obj=input,
                    devices_notified=0,
                )

            if not mobile_app_enabled():
                # The nudge is a phone push, so it would reach nobody. Say so,
                # and leave the row unmarked.
                return build_mutation_response(
                    types.NudgeRecapResponse,
                    success=False,
                    message=NO_APP_NUDGE_MESSAGE,
                    input_obj=input,
                    devices_notified=0,
                )

            event = ae.event
            event_name = (
                getattr(event, "name", None)
                or getattr(getattr(event, "retailer", None), "name", None)
                or "your shift"
            )
            title = (input.title or "").strip() or "Don't forget your recap"
            body = (
                (input.body or "").strip()
                or f"Submit your recap for {event_name}"
            )

            # Preflight: Expo returns 0 for both "no devices" and
            # "relay/ticket failure". We need the distinction so a
            # temporary Expo outage does not stamp recap_nudge_sent_at
            # and suppress the hourly cron / bulk overdue retry.
            from ambassadors.models import PushDevice

            @sync_to_async
            def _has_active_devices() -> bool:
                return PushDevice.objects.filter(
                    user_id=user.pk, is_active=True
                ).exists()

            had_devices = await _has_active_devices()

            devices_notified = await send_push_to_user(
                user,
                title=title,
                body=body,
                data={
                    "screen": "recap",
                    "eventUuid": str(getattr(event, "uuid", "")),
                },
            )

            push_delivered = devices_notified > 0
            intentional_no_device = not had_devices and devices_notified == 0
            # Stamp only when something was delivered, or when there
            # truly were no registered devices (ops already "tried" —
            # DM them). Relay / ticket failures stay unstamped so the
            # next admin click or cron can retry.
            should_stamp = push_delivered or intentional_no_device

            last_nudged_iso: str | None = None
            last_nudge_channel: str | None = None
            if should_stamp:
                from django.utils import timezone as dj_tz

                nudged_at = dj_tz.now()

                @sync_to_async
                def _stamp_nudge():
                    a_models.AmbassadorEvent.objects.filter(pk=ae.pk).update(
                        recap_nudge_sent_at=nudged_at
                    )

                await _stamp_nudge()
                last_nudged_iso = nudged_at.isoformat()
                last_nudge_channel = "push"

            if had_devices and not push_delivered:
                # Devices existed but Expo returned 0 — relay hiccup or
                # every ticket failed. Do not pretend the nudge landed.
                return build_mutation_response(
                    types.NudgeRecapResponse,
                    success=False,
                    message=(
                        "Push failed — Expo did not deliver to any device. "
                        "Try again in a moment."
                    ),
                    input_obj=input,
                    devices_notified=0,
                    last_nudged_at=None,
                    last_nudge_channel=None,
                )

            # Audit log: write a nudge_sent entry on the request that
            # spawned this event so the timeline panel picks it up.
            # Best-effort; the nudge itself is the important action.
            # Only log when we stamped (delivered or intentional no-device).
            if should_stamp:
                try:
                    req = None
                    if getattr(event, "request_id", None):
                        req = await sync_to_async(
                            lambda: e_models.Request.objects.filter(
                                id=event.request_id
                            ).first()
                        )()
                    if req is not None:
                        ambassador_obj = ae.ambassador
                        ba_name = (
                            " ".join(
                                filter(
                                    None,
                                    [
                                        getattr(ambassador_obj, "first_name", None),
                                        getattr(ambassador_obj, "last_name", None),
                                    ],
                                )
                            )
                            or getattr(ambassador_obj, "email", "")
                            or "BA"
                        )
                        # The user calling this mutation is the admin, not
                        # the ambassador receiving the nudge. Pull from info.
                        actor = None
                        try:
                            actor = info.context.request.user
                        except Exception:
                            actor = None
                        await sync_to_async(
                            e_models.RequestActivityLog.objects.create
                        )(
                            tenant=req.tenant,
                            request=req,
                            kind=e_models.RequestActivityLog.KIND_NUDGE_SENT,
                            actor_user=(
                                actor if getattr(actor, "id", None) else None
                            ),
                            summary=f"Nudged {ba_name} for recap",
                            metadata={
                                "ba_name": ba_name,
                                "devices_notified": devices_notified,
                                "event_uuid": str(getattr(event, "uuid", "")),
                                "channel": "push",
                                "no_device": intentional_no_device,
                            },
                        )
                except Exception:  # noqa: BLE001
                    logger.warning("recaps/mutations.py: non-fatal side-effect failed near line 8765", exc_info=True)

            return build_mutation_response(
                types.NudgeRecapResponse,
                success=True,
                message=(
                    f"Nudged on {devices_notified} device"
                    f"{'s' if devices_notified != 1 else ''}."
                    if push_delivered
                    else "Nudge attempted, but the BA has no registered devices."
                ),
                input_obj=input,
                devices_notified=devices_notified,
                last_nudged_at=last_nudged_iso,
                last_nudge_channel=last_nudge_channel,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.NudgeRecapResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_recaps_xlsx(
        self,
        info: strawberry.Info,
        input: inputs.ExportRecapsXlsxInput,
    ) -> types.RecapExportResponse:
        """Export all recaps for a tenant to an Excel file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.export_recaps_xlsx()
            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message="Recaps exported successfully.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_recap_xlsx(
        self,
        info: strawberry.Info,
        input: inputs.ExportRecapXlsxInput,
    ) -> types.RecapExportResponse:
        """Export a single recap to an Excel file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.export_recap_xlsx()
            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message="Recap exported successfully.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_custom_recaps_xlsx(
        self,
        info: strawberry.Info,
        input: inputs.ExportCustomRecapsXlsxInput,
    ) -> types.RecapExportResponse:
        """Export all custom recaps for a tenant to an Excel file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.export_custom_recaps_xlsx()
            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message="Custom recaps exported successfully.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def export_custom_recap_xlsx(
        self,
        info: strawberry.Info,
        input: inputs.ExportCustomRecapXlsxInput,
    ) -> types.RecapExportResponse:
        """Export a single custom recap to an Excel file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.export_custom_recap_xlsx()
            return build_mutation_response(
                types.RecapExportResponse,
                success=True,
                message="Custom recap exported successfully.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapExportResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def recap_file_download_url(
        self,
        info: strawberry.Info,
        input: inputs.RecapFileDownloadUrlInput,
    ) -> types.RecapFileUrlResponse:
        """Return a signed download URL for a recap file."""
        try:
            service = RecapMutationService.with_input(input)
            await service.set_user(info)
            file_url = await service.get_recap_file_download_url()
            return build_mutation_response(
                types.RecapFileUrlResponse,
                success=True,
                message="Recap file URL generated successfully.",
                input_obj=input,
                file_url=file_url,
            )
        except GraphQLError as e:
            return build_mutation_response(
                types.RecapFileUrlResponse,
                success=False,
                message=str(e),
                input_obj=input,
            )

    @relay.mutation(permission_classes=[StrictIsAuthenticated])
    async def read_receipt_photo(
        self,
        info: strawberry.Info,
        input: inputs.ReadReceiptPhotoInput,
    ) -> types.ReadReceiptPhotoResponse:
        """Pre-submit OCR + advisory scan for a receipt image uploaded on the
        logged-in recap form (SparkRecapCreate). Read-only and fail-open on
        transient/unconfigured OCR errors."""
        import base64

        from ambassadors.checkin_receipt_ocr import (
            MAX_IMAGE_BYTES,
            RECEIPT_UNREADABLE,
            read_checkin_receipt,
        )
        from ambassadors.models import Ambassador
        from events.models import Event
        from utils.abuse.limiter import ahit

        user = info.context.request.user
        user_id = getattr(user, "id", None)

        def _unavailable(message: str = RECEIPT_UNREADABLE) -> types.ReadReceiptPhotoResponse:
            return build_mutation_response(
                types.ReadReceiptPhotoResponse,
                success=True,
                available=False,
                message=message,
                input_obj=input,
                advisories=[],
            )

        if user_id:
            rl = await ahit(f"receipt-read-user:{user_id}", limit=60, window_seconds=600)
            if not rl.allowed:
                return _unavailable("Too many receipt scans — wait a moment and try again.")

        raw_b64 = (input.image_base64 or "").strip()
        if not raw_b64:
            return _unavailable()
        if raw_b64.startswith("data:") and "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        if len(raw_b64) > (MAX_IMAGE_BYTES * 4 // 3) + 64:
            return _unavailable()
        try:
            image_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            return _unavailable()
        if not image_bytes or len(image_bytes) > MAX_IMAGE_BYTES:
            return _unavailable()

        event = None
        ambassador = None
        if input.event_id:
            try:
                event_pk = resolve_id_to_int(input.event_id)
            except Exception:
                event_pk = None
            if event_pk:
                role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
                is_admin = _is_admin_access(role_slug, is_staff, is_super, email)

                @sync_to_async
                def _load_authorized_event():
                    ev = (
                        Event.objects.select_related(
                            "tenant",
                            "request",
                            "request__retailer",
                            "retailer",
                            "event_type",
                        )
                        .filter(id=event_pk)
                        .first()
                    )
                    if ev is None:
                        return None, None
                    amb = (
                        Ambassador.objects.filter(user_id=user_id).first()
                        if user_id
                        else None
                    )
                    if is_admin:
                        return ev, amb
                    if user_id and _is_on_event(user_id, ev):
                        return ev, amb
                    # Unauthorized event_id: silently drop event context so we
                    # never leak cross-tenant store metadata.
                    return None, amb

                event, ambassador = await _load_authorized_event()

        content_type = (input.content_type or "image/jpeg").strip() or "image/jpeg"
        try:
            result = await sync_to_async(read_checkin_receipt)(
                image_bytes,
                content_type=content_type,
                event=event,
                ambassador=ambassador,
                client_sha256=(input.sha256 or "").strip(),
                blob_name=(input.blob_name or "").strip(),
                allow_any_recap_blob=True,
                user_id=user_id,
            )
        except Exception:  # noqa: BLE001
            return _unavailable()

        advisories = [
            types.ReceiptPhotoAdvisoryType(
                kind=str(adv.get("kind") or ""),
                message=str(adv.get("message") or ""),
                receipt_count=(
                    int(adv["receiptCount"])
                    if isinstance(adv.get("receiptCount"), int)
                    else None
                ),
            )
            for adv in (result.get("advisories") or [])
            if isinstance(adv, dict) and adv.get("kind") and adv.get("message")
        ]
        return build_mutation_response(
            types.ReadReceiptPhotoResponse,
            success=True,
            available=bool(result.get("available")),
            message=str(result.get("message") or ""),
            input_obj=input,
            proposed_spend=result.get("proposedSpend"),
            receipt_total=result.get("receiptTotal"),
            brand_product_subtotal=result.get("brandProductSubtotal"),
            excluded_non_brand_total=result.get("excludedNonBrandTotal"),
            excluded_non_brand_count=int(result.get("excludedNonBrandCount") or 0),
            merchant=str(result.get("merchant") or ""),
            store_number=str(result.get("storeNumber") or ""),
            receipt_date=result.get("receiptDate") or None,
            dedupe_key=str(result.get("dedupeKey") or ""),
            advisories=advisories,
        )
