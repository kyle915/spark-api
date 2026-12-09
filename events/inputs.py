import strawberry
from typing import List
from enum import Enum

from utils.graphql.inputs import SparkGraphQLInput


@strawberry.input
class BaseTenantInput(SparkGraphQLInput):
    tenant_id: strawberry.ID | None = None


@strawberry.input
class EventTypeFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class EventStatusFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.enum
class DistanceUnit(str, Enum):
    """Distance unit for coordinate-based queries."""

    KILOMETERS = "km"
    MILES = "mi"


@strawberry.input
class CoordinatesFilterInput:
    coordinates: List[float]
    range: float
    unit: DistanceUnit = DistanceUnit.KILOMETERS


@strawberry.enum
class EventStatusFilterEnum(str, Enum):
    APPROVED = "approved"
    DECLINED = "declined"
    SUSPENDED = "suspended"
    ARCHIVED = "archived"
    PENDING = "pending"


@strawberry.input
class EventFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None
    rmm_asigned: strawberry.ID | None = None
    event_type_id: strawberry.ID | None = None
    event_status: EventStatusFilterEnum | None = None
    request_id: strawberry.ID | None = None
    custom_recap_template_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    distributor_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    retailer_state_id: strawberry.ID | None = None
    distributor_state_id: strawberry.ID | None = None
    date: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    coordinates: CoordinatesFilterInput | None = None
    edited: bool | None = None


@strawberry.input
class AmbassadorEventFiltersInput:
    start_date: str | None = None
    end_date: str | None = None


@strawberry.input
class RequestFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None
    rmm_asigned: strawberry.ID | None = None
    status_id: strawberry.ID | None = None
    client_id: strawberry.ID | None = None
    billing_entity_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    distributor_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    request_type_id: strawberry.ID | None = None
    retailer_state_id: strawberry.ID | None = None
    distributor_state_id: strawberry.ID | None = None
    store_number: str | None = None
    # Free-text search for the command palette / tracker: matches the
    # request NAME or its RETAILER name, case-insensitive.
    name: str | None = None
    date: str | None = None
    # Inclusive event-date range (YYYY-MM-DD). Powers the Master Tracker
    # quick-filter chips (This week / Upcoming / Past). `date` (exact)
    # still wins if both are sent.
    start_date: str | None = None
    end_date: str | None = None
    # Event-date sort direction for the tracker's clickable Date column.
    # "asc" = soonest first, "desc" (default) = furthest-future first.
    date_sort: str | None = None
    # Master Tracker status chips — slug-based (status_id still supported).
    status_slug: str | None = None
    status_slugs: list[str] | None = None
    # Two-value scheduling metadata on Request.scheduling_status.
    scheduling_status: str | None = None
    # Staffing: True = has an event but NO ambassador assigned to it yet
    # (invited or confirmed); False = at least one ambassador assigned;
    # None = either. Powers the Master Tracker "Unstaffed" filter.
    unstaffed: bool | None = None
    # Activation Plan grouping (FMM forward slate).
    activation_plan_id: strawberry.ID | None = None
    # True = only requests on a plan; False = only unplanned; None = either.
    has_activation_plan: bool | None = None
    # 2-letter US state code (retailer / location / address fallback).
    state_code: str | None = None
    # R10 "My Territory" multi-value filters (2-letter state codes & chains).
    states: list[str] | None = None
    chains: list[str] | None = None
    created_within_hours: int | None = None
    edited: bool | None = None
    reviewed: bool | None = None


@strawberry.input
class RequestStoreManagerFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class ClientFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class LocationFiltersInput(SparkGraphQLInput):
    state_id: strawberry.ID | None = None


@strawberry.input
class DistributorFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None


@strawberry.input
class RetailerFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    is_national: bool | None = None


@strawberry.input
class RequestTypeFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class BillingEntityFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class RequestStatusFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class ProductTypeFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None


@strawberry.input
class ProductFiltersInput(BaseTenantInput):
    tenant_uuid: strawberry.ID | None = None
    product_type_id: strawberry.ID | None = None
    is_archived: bool | None = None
    include_archived: bool = False


@strawberry.input
class BaseNameableInput(BaseTenantInput):
    name: str


@strawberry.input
class BaseNameOnlyInput(SparkGraphQLInput):
    name: str


@strawberry.input
class CreateEventInput(BaseNameableInput):
    event_type_id: strawberry.ID
    custom_recap_template_id: strawberry.ID | None = None
    request_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    distributor_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    rmm_asigned_id: strawberry.ID | None = None
    timezone_id: strawberry.ID | None = None
    date: str
    address: str
    notes: str
    is_national: bool = False
    coordinates: List[float] | None = None
    start_time: str
    end_time: str
    new_end_time: str | None = None


@strawberry.input
class UpdateEventInput(BaseTenantInput):
    id: strawberry.ID
    name: str | None = None
    event_type_id: strawberry.ID | None = None
    custom_recap_template_id: strawberry.ID | None = None
    request_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    distributor_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    rmm_asigned_id: strawberry.ID | None = None
    timezone_id: strawberry.ID | None = None
    date: str | None = None
    address: str | None = None
    notes: str | None = None
    is_national: bool | None = None
    coordinates: List[float] | None = None
    start_time: str | None = None
    end_time: str | None = None
    new_end_time: str | None = None


@strawberry.input
class SuspendEventInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class RescheduleEventInput(SparkGraphQLInput):
    """Move an event to a new day and optional start/end times (clients: their own brand only).

    ``event_id`` is the event's uuid, Relay id or numeric id. ``date`` is
    ``YYYY-MM-DD``; optional ``start_time`` / ``end_time`` are ``HH:MM`` wall clock
    at the venue (existing hours are preserved when omitted for calendar drag-and-drop).
    """

    event_id: strawberry.ID
    date: str
    start_time: str | None = None
    end_time: str | None = None


@strawberry.input
class RescheduleRequestInput(SparkGraphQLInput):
    """Move an unmaterialized request (or single-shift request) to a new day."""

    request_id: strawberry.ID
    date: str
    start_time: str | None = None
    end_time: str | None = None


@strawberry.input
class BulkRescheduleEventsInput(SparkGraphQLInput):
    """Move up to 50 events by ``delta_days`` or onto a single ``target_date``."""

    event_ids: list[strawberry.ID]
    delta_days: int | None = None
    target_date: str | None = None
    reason: str | None = None


@strawberry.input
class ArchiveEventInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class ApproveEventInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class DeclineEventInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class CreateEventTypeInput(BaseNameableInput):
    is_default: bool = False


@strawberry.input
class UpdateEventTypeInput(CreateEventTypeInput):
    id: strawberry.ID


@strawberry.input
class CreateEventStatusInput(BaseNameableInput):
    is_default: bool = False


@strawberry.input
class UpdateEventStatusInput(CreateEventStatusInput):
    id: strawberry.ID


@strawberry.input
class CreateLocationInput(BaseNameOnlyInput):
    code: str
    zip: str
    state_id: strawberry.ID | None = None


@strawberry.input
class UpdateLocationInput(CreateLocationInput):
    id: strawberry.ID


@strawberry.input
class CreateClientInput(BaseNameableInput):
    email: str


@strawberry.input
class UpdateClientInput(CreateClientInput):
    id: strawberry.ID


@strawberry.input
class CreateDistributorInput(BaseNameableInput):
    email: str
    location_id: strawberry.ID


@strawberry.input
class UpdateDistributorInput(CreateDistributorInput):
    id: strawberry.ID


@strawberry.input
class CreateRetailerInput(BaseNameableInput):
    address: str
    store_contact: str
    location_id: strawberry.ID
    is_national: bool = False


@strawberry.input
class UpdateRetailerInput(CreateRetailerInput):
    id: strawberry.ID


@strawberry.input
class CreateProductTypeInput(BaseNameableInput):
    pass


@strawberry.input
class UpdateProductTypeInput(CreateProductTypeInput):
    id: strawberry.ID


@strawberry.input
class CreateProductInput(BaseNameableInput):
    # Optional: when omitted, the product is filed under a per-tenant default
    # "General" product type (resolved in the create_product mutation). Lets a
    # product be added with just a name — no product-type setup required.
    product_type_id: strawberry.ID | None = None
    description: str | None = None
    image: str | None = None


@strawberry.input
class UpdateProductInput(CreateProductInput):
    id: strawberry.ID


@strawberry.input
class DeleteProductInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class SetProductArchivedInput(SparkGraphQLInput):
    id: strawberry.ID
    archived: bool


@strawberry.input
class RenameCatalogLabelInput(SparkGraphQLInput):
    """Rename a product or a product type and relabel filed answers."""

    name: str
    product_id: strawberry.ID | None = None
    product_type_id: strawberry.ID | None = None


@strawberry.input
class CreateRequestStatusInput(BaseNameableInput):
    create_event: bool = False
    is_default: bool = False


@strawberry.input
class UpdateRequestStatusInput(CreateRequestStatusInput):
    id: strawberry.ID


@strawberry.input
class CreateRequestTypeInput(BaseNameableInput):
    pass


@strawberry.input
class UpdateRequestTypeInput(CreateRequestTypeInput):
    id: strawberry.ID


@strawberry.input
class CreateBillingEntityInput(BaseNameableInput):
    state_id: strawberry.ID | None = None


@strawberry.input
class UpdateBillingEntityInput(CreateBillingEntityInput):
    id: strawberry.ID


@strawberry.input
class ApproveRequestInput(SparkGraphQLInput):
    id: strawberry.ID
    silent: bool = False


@strawberry.input
class DeclineRequestInput(SparkGraphQLInput):
    id: strawberry.ID
    decline_reason: str | None = None
    silent: bool = False


@strawberry.input
class CancelDemoInput(SparkGraphQLInput):
    """Ask Ignite to cancel a scheduled demo.

    ``request_id`` is the Relay id from a search result. ``lookup`` is a
    pasted REQ code, numeric id, uuid, or Relay id. ``request_id`` wins
    when both are set. ``reason`` is required and goes in the email.
    """

    request_id: strawberry.ID | None = None
    lookup: str | None = None
    reason: str


@strawberry.input
class DeleteRequestInput(SparkGraphQLInput):
    id: strawberry.ID


@strawberry.input
class UpsertRequestReviewedInput(SparkGraphQLInput):
    id: strawberry.ID
    reviewed: bool


@strawberry.input
class BulkCloneRequestCopyInput(SparkGraphQLInput):
    """One copy spec for `bulkCloneRequest`. Each copy creates a new
    Request row inheriting the source's activation type / distributor
    / ba_count / notes etc., with the supplied date (and optionally a
    different venue) overlaid.
    """

    # ISO-8601 date string (YYYY-MM-DD or full datetime). Required —
    # the whole point of a clone is a different date.
    date_iso: str
    # Optional venue override. When absent the clone reuses the
    # source's retailer + address + store_number + coordinates.
    retailer_id: strawberry.ID | None = None
    store_number: str | None = None
    address: str | None = None
    # Optional time overrides; default to source's start/end times.
    start_time_iso: str | None = None
    end_time_iso: str | None = None


@strawberry.input
class BulkCloneRequestInput(SparkGraphQLInput):
    """Clone an existing request N times — same activation type, BA
    count, distributor, notes, RMM routing, etc., with a new date
    (and optionally a different venue) per copy.

    Caps at 50 copies per call to keep the resolver under Cloud Run's
    request-timeout budget. For larger campaigns split the call.
    """

    source_request_id: strawberry.ID
    copies: list[BulkCloneRequestCopyInput]


@strawberry.input
class CreateRecurringRequestSeriesInput(SparkGraphQLInput):
    """Generate a weekly (+7d) or biweekly (+14d) recurring shift series from a source request."""

    source_request_id: strawberry.ID
    cadence: str  # "weekly" | "biweekly"
    occurrences: int  # 2..12 total occurrences (creates occurrences - 1 additional requests)


@strawberry.input
class NotifyNoteMentionInput(SparkGraphQLInput):
    """Notify a teammate that they were @-mentioned in an internal note on
    a request. Sends a branded email to each recipient email."""

    request_id: strawberry.ID
    note_body: str
    recipient_emails: List[str]
    # Front-end origin so the email link points back at the right
    # admin app (defaults to ADMIN_FRONTEND_URL when omitted).
    request_url: str | None = None


@strawberry.input
class CreateRequestDetailInput(SparkGraphQLInput):
    is_table_needed: bool = False
    table_size: int | None = None


@strawberry.input
class CreateRequestProductInput(SparkGraphQLInput):
    product_id: strawberry.ID


@strawberry.input
class CoBrandInput(SparkGraphQLInput):
    """One sibling brand on a multi-brand activation, with its SKUs."""

    tenant_id: strawberry.ID
    product_ids: List[strawberry.ID]


@strawberry.input
class CreateRequestInput(BaseNameableInput):
    date: str
    start_time: str
    end_time: str
    address: str
    notes: str | None = None
    coordinates: List[float]
    timezone_id: strawberry.ID
    request_type_id: strawberry.ID
    distributor_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    billing_entity_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    store_manager_id: strawberry.ID | None = None
    rmm_asigned_id: strawberry.ID | None = None
    requestor_email: str | None = None
    # When an admin creates a request on a client's behalf, optionally email
    # the requestor an auto-approved confirmation. Default off (silent create).
    # Not a Request model field — excluded from the params dict in the service.
    notify_requestor: bool | None = None
    reviewed: bool | None = None
    # "already_scheduled" | "needs_scheduling" — required in the UI; the
    # service maps it straight onto Request.scheduling_status.
    scheduling_status: str | None = None
    # Torch form: "Is Non-Active Product Required?" Yes/No.
    # Auto-mapped onto Request.is_non_active_product_required.
    is_non_active_product_required: bool | None = None
    # Torch On-Premise / Event Activation extras. Auto-mapped onto Request.
    account_spend_amount: str | None = None
    event_assets_needed: str | None = None
    load_in_time: str | None = None
    onsite_poc: str | None = None
    additional_team_details: str | None = None
    # Torch spark-form: "How many cases to be shipped?" Auto-mapped onto Request.
    cases_to_be_shipped: str | None = None
    store_number: str | None = None
    # Onsite BA headcount (1–20). Not required; brand-group Event
    # Activation sends it. Auto-mapped onto Request.ba_count.
    ba_count: int | None = None
    # Optional Activation Plan to attach this request to on create.
    activation_plan_id: strawberry.ID | None = None
    client_name: str | None = None
    client_email: str | None = None
    distributor_name: str | None = None
    distributor_email: str | None = None
    retailer_name: str | None = None
    retailer_address: str | None = None
    retailer_store_contact: str | None = None
    store_manager_name: str | None = None
    store_manager_phone: str | None = None
    details: List[CreateRequestDetailInput]
    products: List[CreateRequestProductInput]
    # Multi-brand activation. Not a Request field — saved as RequestCoBrand.
    co_brands: List[CoBrandInput] | None = None


@strawberry.input
class CreateEventWithRequestInput(SparkGraphQLInput):
    event: CreateEventInput
    request: CreateRequestInput


@strawberry.input
class UpdateRequestInput(BaseNameableInput):
    id: strawberry.ID
    date: str
    start_time: str
    end_time: str
    address: str
    notes: str | None = None
    coordinates: List[float]
    timezone_id: strawberry.ID
    request_type_id: strawberry.ID
    distributor_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    billing_entity_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    store_manager_id: strawberry.ID | None = None
    rmm_asigned_id: strawberry.ID | None = None
    requestor_email: str | None = None
    reviewed: bool | None = None
    store_number: str | None = None
    store_manager_name: str | None = None
    store_manager_phone: str | None = None
    details: List[CreateRequestDetailInput]
    products: List[CreateRequestProductInput]
    # Multi-brand activation. Not a Request field — saved as RequestCoBrand.
    co_brands: List[CoBrandInput] | None = None


@strawberry.input
class UpdateEventWithRequestInput(SparkGraphQLInput):
    event: UpdateEventInput
    request: UpdateRequestInput


@strawberry.input
class CreateRequestWithDependenciesInput(BaseNameableInput):
    date: str
    start_time: str
    end_time: str
    address: str
    notes: str | None = None
    coordinates: List[float]
    timezone_id: strawberry.ID
    request_type_id: strawberry.ID
    distributor_id: strawberry.ID | None = None
    retailer_id: strawberry.ID | None = None
    billing_entity_id: strawberry.ID | None = None
    location_id: strawberry.ID | None = None
    state_id: strawberry.ID | None = None
    requestor_email: str | None = None
    # "already_scheduled" | "needs_scheduling" — required in the public
    # form; auto-mapped onto Request.scheduling_status by the service.
    scheduling_status: str | None = None
    # Torch public form: "Is Non-Active Product Required?" Yes/No.
    # Auto-mapped onto Request.is_non_active_product_required.
    is_non_active_product_required: bool | None = None
    # Torch On-Premise / Event Activation extras. Auto-mapped onto Request.
    account_spend_amount: str | None = None
    event_assets_needed: str | None = None
    load_in_time: str | None = None
    onsite_poc: str | None = None
    additional_team_details: str | None = None
    # Torch spark-form: "How many cases to be shipped?" Auto-mapped onto Request.
    cases_to_be_shipped: str | None = None
    store_number: str | None = None
    # Onsite BA headcount (1–20). Auto-mapped onto Request.ba_count.
    ba_count: int | None = None
    client_name: str
    client_email: str
    distributor_name: str
    distributor_email: str
    retailer_name: str
    retailer_address: str
    retailer_store_contact: str
    store_manager_name: str
    store_manager_phone: str
    details: List[CreateRequestDetailInput]
    products: List[CreateRequestProductInput]
    # Multi-brand activation. Not a Request field — saved as RequestCoBrand.
    co_brands: List[CoBrandInput] | None = None


@strawberry.input
class ImportRequestsBatchInput(BaseTenantInput):
    file: str
    default_timezone_id: strawberry.ID | None = None
    default_request_type_id: strawberry.ID | None = None
    sheet_name: str = "0"
    dry_run: bool = False
    rollback_on_error: bool = True


@strawberry.input
class RequestBatchTemplateInput(BaseTenantInput):
    pass


@strawberry.input
class CreateRequestStoreManagerInput(BaseTenantInput):
    name: str
    phone: str
    request_id: strawberry.ID | None = None


@strawberry.input
class UpdateRequestStoreManagerInput(CreateRequestStoreManagerInput):
    id: strawberry.ID


@strawberry.input
class CreateTimeZoneInput(BaseNameableInput):
    code: str
    offset: int


@strawberry.input
class UpdateTimeZoneInput(CreateTimeZoneInput):
    id: strawberry.ID
