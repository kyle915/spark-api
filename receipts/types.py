"""GraphQL types for the Consumer Receipt Validation feature (clients schema).

`ConsumerReceiptType` is a `strawberry_django.type` whose nodes are loaded
`ConsumerReceipt` model instances — exactly like `recaps.types.Recap`. The
related objects (`event`, `campaign`, `reviewed_by`) are declared as *typed
auto fields* so the active `DjangoOptimizerExtension` select_relateds them
when queried (no N+1, no per-row `sync_to_async` over a list — the discipline
the recaps resolvers adopted after a 71s prod incident).

The derived scalars (`publicUrl`, `amount`, `rewardAmount`, `eventName`,
`campaignName`, `payoutLink`) use the async-safe `__dict__`-first read with a
`sync_to_async` fallback — the same shape as `RecapFile.file_url` — so a
column the optimizer deferred degrades to a single safe reload rather than
raising SynchronousOnlyOperation.

`payoutLink` is a PayPal.Me web link pre-filled with the consumer's handle and
the reward amount. Spark never moves money — the link just opens PayPal for
the admin to send (and then mark paid).
"""

from __future__ import annotations

import logging
from decimal import Decimal

import strawberry
import strawberry_django
from asgiref.sync import sync_to_async
from strawberry.relay import Node

from events import types as event_types
from events.models import Product
from tenants import types as tenant_types
from utils.gcs import extract_blob_name_from_url, public_url

from . import models, precheck

logger = logging.getLogger(__name__)


def _anno_int(instance, key: str) -> int:
    """Read an aggregate annotation off a model instance (0 when absent)."""
    value = instance.__dict__.get(key, None)
    return int(value) if value is not None else 0


def _anno_decimal(instance, key: str) -> Decimal:
    """Read a Decimal aggregate annotation off an instance (0 when absent)."""
    value = instance.__dict__.get(key, None)
    return value if value is not None else Decimal("0")


def _resolve_blob_url(instance, key: str) -> str | None:
    """Resolve a GCS blob-path field to a public URL (None if unset).

    Same async-safe __dict__-first read as ConsumerReceiptType.publicUrl —
    the blob path is a plain column, not a relation, so no reload needed.
    """
    blob = instance.__dict__.get(key, None)
    if blob is None:
        blob = getattr(instance, key, None)
    if not blob:
        return None
    return public_url(extract_blob_name_from_url(blob))


async def _viewer_is_staff_for_receipts(info: strawberry.Info | None) -> bool:
    """True only for Ignite staff outside the client portal host."""
    if info is None:
        return False
    from recaps.explain_schema import _is_client_portal_request
    from utils.graphql.permissions import (
        email_grants_ignite_admin,
        resolve_request_user_access,
    )

    if _is_client_portal_request(info):
        return False
    request = getattr(info.context, "request", None) if info.context else None
    user = getattr(request, "user", None) if request else None
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    role_slug, is_staff, is_super, email = await resolve_request_user_access(user)
    return bool(
        is_staff
        or is_super
        or role_slug == "spark-admin"
        or email_grants_ignite_admin(email)
    )


def _read_receipt_str(instance, key: str) -> str | None:
    val = instance.__dict__.get(key, None)
    if val is None:
        val = getattr(instance, key, None)
    return str(val) if val is not None else None


@strawberry_django.type(models.ReceiptCampaign)
class ReceiptCampaignType(Node):
    """A per-tenant consumer rebate campaign (GoToAisle-style)."""

    uuid: str
    name: str
    slug: str
    headline: str | None
    description: str | None
    product: str | None
    payout_note: str | None
    is_active: bool
    created_at: str
    updated_at: str

    @strawberry.field
    def reward_amount(self) -> str:
        """Fixed reward per validated receipt, as a string (e.g. "5.00")."""
        value = self.__dict__.get("reward_amount", None)
        if value is None:
            value = getattr(self, "reward_amount", None)
        return str(value) if value is not None else "0"

    @strawberry.field(name="heroImage")
    def hero_image_field(self) -> str | None:
        """Public URL for the campaign's hero banner image, or null."""
        return _resolve_blob_url(self, "hero_image")

    @strawberry.field(name="productImage")
    def product_image_field(self) -> str | None:
        """Public URL for the campaign's product/can photo, or null."""
        return _resolve_blob_url(self, "product_image")

    # Aggregate counts for the dashboard cards. Populated by the
    # `receiptCampaigns` resolver's `.annotate()`; default to 0 when the
    # campaign is loaded as a relation (e.g. ConsumerReceipt.campaign) without
    # them.
    @strawberry.field
    def receipts_count(self) -> int:
        return _anno_int(self, "receipts_count")

    @strawberry.field
    def pending_count(self) -> int:
        return _anno_int(self, "pending_count")

    @strawberry.field
    def validated_count(self) -> int:
        return _anno_int(self, "validated_count")

    @strawberry.field
    def paid_count(self) -> int:
        return _anno_int(self, "paid_count")

    @strawberry.field
    def budget_cap(self) -> str | None:
        """Total payout ceiling as a string, or null when uncapped."""
        value = self.__dict__.get("budget_cap", None)
        if value is None:
            value = getattr(self, "budget_cap", None)
        return f"{value:.2f}" if value is not None else None

    @strawberry.field
    def total_paid(self) -> str:
        """Sum of rewards already paid out (annotated by receiptCampaigns)."""
        return f"{_anno_decimal(self, 'total_paid'):.2f}"

    @strawberry.field
    def total_committed(self) -> str:
        """Sum of validated-but-unpaid rewards (annotated)."""
        return f"{_anno_decimal(self, 'total_committed'):.2f}"

    @strawberry.field
    def budget_remaining(self) -> str | None:
        """Cap minus paid, as a string; null when uncapped."""
        cap = self.__dict__.get("budget_cap", None)
        if cap is None:
            cap = getattr(self, "budget_cap", None)
        if cap is None:
            return None
        return f"{(cap - _anno_decimal(self, 'total_paid')):.2f}"


@strawberry_django.type(models.ConsumerReceipt)
class ConsumerReceiptType(Node):
    """A shopper-submitted purchase receipt in the admin review queue."""

    uuid: str
    status: str
    submitted_at: str
    created_at: str
    updated_at: str

    event_id: strawberry.ID | None

    # Optional self-reported fields (shopper PII masked for non-staff callers).
    store_name: str | None
    purchase_date: str | None
    product: str | None

    # Consumer payout timestamp (method/handle/link masked for non-staff callers).
    paid_at: str | None

    # Fraud / duplicate flag + OCR auto-read. Declared nullable to match the
    # SDL contract even though the underlying columns are non-null-with-default.
    is_flagged: bool
    ocr_store: str | None
    ocr_date: str | None
    ocr_text: str | None
    ocr_ran_at: str | None

    # Review audit.
    reviewed_at: str | None

    # Typed relations — the optimizer select_relateds these when queried, so
    # `event { name }`, `campaign { name }`, and `reviewedBy { email }` resolve
    # with no N+1.
    event: event_types.Event | None
    campaign: ReceiptCampaignType | None
    reviewed_by: tenant_types.SparkUserType | None

    @strawberry.field
    async def consumer_name(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "consumer_name")

    @strawberry.field
    async def consumer_email(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "consumer_email")

    @strawberry.field
    async def consumer_phone(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "consumer_phone")

    # Why Ignite flagged or turned down a receipt: staff notes, not the brand's.
    @strawberry_django.field(only=["flag_reason"])
    async def flag_reason(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "flag_reason")

    @strawberry_django.field(only=["review_note"])
    async def review_note(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "review_note")

    @strawberry.field
    async def payout_method(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "payout_method")

    @strawberry.field
    async def payout_handle(self, info: strawberry.Info) -> str | None:
        if not await _viewer_is_staff_for_receipts(info):
            return None
        return _read_receipt_str(self, "payout_handle")

    @strawberry.field
    async def event_name(self) -> str | None:
        """Name of the event this receipt was submitted against.

        Convenience scalar so the queue can render the event label without
        selecting the whole `event` node. async-safe: read the loaded
        relation from __dict__; if the optimizer didn't preload it, fall
        back to a single guarded reload.
        """
        if not getattr(self, "event_id", None):
            return None
        event = self.__dict__.get("event")
        if event is None:
            def _reload():
                try:
                    return self.event
                except Exception:
                    return None
            event = await sync_to_async(_reload, thread_sensitive=True)()
        return getattr(event, "name", None) if event is not None else None

    @strawberry.field
    async def campaign_name(self) -> str | None:
        """Name of the campaign this receipt was submitted against."""
        if not getattr(self, "campaign_id", None):
            return None
        campaign = self.__dict__.get("campaign")
        if campaign is None:
            def _reload():
                try:
                    return self.campaign
                except Exception:
                    return None
            campaign = await sync_to_async(_reload, thread_sensitive=True)()
        return getattr(campaign, "name", None) if campaign is not None else None

    @strawberry.field
    def amount(self) -> str | None:
        """Purchase amount as a string (Decimal serialized losslessly)."""
        value = self.__dict__.get("amount", None)
        if value is None:
            value = getattr(self, "amount", None)
        return str(value) if value is not None else None

    @strawberry.field
    def reward_amount(self) -> str | None:
        """Reward locked onto this receipt at validation/payout (string)."""
        value = self.__dict__.get("reward_amount", None)
        if value is None:
            value = getattr(self, "reward_amount", None)
        return str(value) if value is not None else None

    @strawberry.field
    def ocr_amount(self) -> str | None:
        """OCR-extracted purchase amount as a string."""
        value = self.__dict__.get("ocr_amount", None)
        if value is None:
            value = getattr(self, "ocr_amount", None)
        return str(value) if value is not None else None

    @strawberry.field(name="publicUrl")
    def public_url_field(self) -> str | None:
        """Public (unsigned) URL for the stored receipt image.

        `image` holds the GCS blob path; resolve it to a public URL the
        same way recap files / tenant logos do (signing fails on Cloud Run
        service accounts, so we serve the unsigned public-bucket URL).
        """
        blob = self.__dict__.get("image", None)
        if blob is None:
            blob = getattr(self, "image", None)
        if not blob:
            return None
        return public_url(extract_blob_name_from_url(blob))

    @strawberry.field
    async def payout_link(self, info: strawberry.Info) -> str | None:
        """A PayPal.Me link pre-filled to pay this consumer.

        Staff-only: brand client users never receive shopper payout handles or
        PayPal links. Spark never moves money — the link just opens PayPal for
        the admin to send (and then mark paid).
        """
        if not await _viewer_is_staff_for_receipts(info):
            return None
        handle = str(
            self.__dict__.get("payout_handle")
            or getattr(self, "payout_handle", "")
            or ""
        ).strip().lstrip("@")
        if not handle:
            return None

        amt = self.__dict__.get("reward_amount", None)
        if amt is None:
            amt = getattr(self, "reward_amount", None)

        if amt is None and getattr(self, "campaign_id", None):
            campaign = self.__dict__.get("campaign")
            if campaign is None:
                def _reload():
                    try:
                        return self.campaign
                    except Exception:
                        return None
                campaign = await sync_to_async(_reload, thread_sensitive=True)()
            if campaign is not None:
                amt = getattr(campaign, "reward_amount", None)

        if amt is None:
            return f"https://paypal.me/{handle}"
        try:
            amt_str = f"{amt:.2f}"
        except (TypeError, ValueError):
            amt_str = str(amt)
        return f"https://paypal.me/{handle}/{amt_str}"

    async def _get_precheck(self) -> precheck.PrecheckVerdict:
        """Compute and cache pre-check verdict using prefetched relations."""
        cached = self.__dict__.get("_precheck_cache")
        if cached is not None:
            return cached

        tenant_loaded = "tenant" in self.__dict__
        tenant_obj = self.__dict__.get("tenant")
        products_loaded = (
            tenant_loaded
            and tenant_obj is not None
            and hasattr(tenant_obj, "_active_products")
        )
        campaign_ready = (
            not getattr(self, "campaign_id", None)
            or "campaign" in self.__dict__
        )
        event_ready = (
            not getattr(self, "event_id", None) or "event" in self.__dict__
        )

        if tenant_loaded and products_loaded and campaign_ready and event_ready:
            active_names = [
                p.name
                for p in (getattr(tenant_obj, "_active_products", None) or ())
                if getattr(p, "name", None)
            ]
            verdict = precheck.evaluate_receipt_precheck(
                self, active_product_names=active_names
            )
            self.__dict__["_precheck_cache"] = verdict
            return verdict

        def _load_and_eval() -> precheck.PrecheckVerdict:
            if getattr(self, "campaign_id", None) and "campaign" not in self.__dict__:
                try:
                    _ = self.campaign
                except Exception:
                    logger.warning(
                        "Failed loading receipt campaign for receipt=%s",
                        getattr(self, "id", None),
                        exc_info=True,
                    )
            if getattr(self, "event_id", None) and "event" not in self.__dict__:
                try:
                    _ = self.event
                except Exception:
                    logger.warning(
                        "Failed loading receipt event for receipt=%s",
                        getattr(self, "id", None),
                        exc_info=True,
                    )
            t = self.__dict__.get("tenant")
            if t is None and getattr(self, "tenant_id", None):
                try:
                    t = self.tenant
                except Exception:
                    t = None
            active_names: list[str] = []
            if t is not None and hasattr(t, "_active_products"):
                active_names = [
                    p.name
                    for p in (getattr(t, "_active_products", None) or ())
                    if getattr(p, "name", None)
                ]
            elif getattr(self, "tenant_id", None):
                try:
                    active_names = list(
                        Product.objects.filter(
                            tenant_id=self.tenant_id, is_archived=False
                        ).values_list("name", flat=True)
                    )
                except Exception:
                    active_names = []
            return precheck.evaluate_receipt_precheck(
                self, active_product_names=active_names
            )

        verdict = await sync_to_async(_load_and_eval, thread_sensitive=True)()
        self.__dict__["_precheck_cache"] = verdict
        return verdict

    @strawberry.field
    async def precheck_status(self) -> str:
        """Auto-OCR pre-check status: matched | duplicate | wrong_item | needs_review | pending_ocr."""
        return (await self._get_precheck()).status

    @strawberry.field
    async def precheck_summary(self, info: strawberry.Info) -> str:
        """One-line human-readable pre-check explanation for the review queue."""
        verdict = await self._get_precheck()
        # A flagged receipt's line is its flag_reason.
        if verdict.status == "duplicate" and not await _viewer_is_staff_for_receipts(
            info
        ):
            return "Possible duplicate submission."
        return verdict.summary

    @strawberry.field
    async def matched_product(self) -> str | None:
        """Matched SKU or brand name found in OCR text, if any."""
        return (await self._get_precheck()).matched_product


@strawberry.type
class EventReceiptUploadLinkType:
    """The public upload link + token for an event's receipts QR.

    Legacy per-event surface — superseded by per-campaign public pages
    (`/c/<slug>`). Kept so existing minted links keep resolving.
    """

    event_id: strawberry.ID
    token: str
    url: str


@strawberry.type
class ReviewReceiptResponse:
    """Mutation response for `reviewReceipt` and `markReceiptPaid`."""

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    receipt: ConsumerReceiptType | None = None


@strawberry.type
class ReceiptCampaignResponse:
    """Mutation response for `createReceiptCampaign` / `updateReceiptCampaign`."""

    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    campaign: ReceiptCampaignType | None = None


@strawberry.type
class BulkApproveCleanReceiptsResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    approved_count: int = 0
    skipped_count: int = 0


@strawberry.type
class BulkMarkReceiptsPaidResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    paid_count: int = 0
    total_amount: float = 0.0


@strawberry.type
class PayPalMassPayCsvResponse:
    success: bool
    message: str
    client_mutation_id: strawberry.ID | None = None
    filename: str = ""
    csv_text: str = ""
    row_count: int = 0
    skipped_count: int = 0
    total_amount: float = 0.0


@strawberry.type
class RebateStoreBreakdown:
    store_name: str
    submitted: int
    validated: int
    paid: int
    rebate_paid: float
    receipt_purchase_total: float


@strawberry.type
class RebateProductBreakdown:
    product_name: str
    submitted: int
    validated: int
    paid: int
    rebate_paid: float
    receipt_purchase_total: float


@strawberry.type
class RebateTrendPoint:
    week_start: str
    submitted: int
    validated: int
    paid: int
    rebate_paid: float


@strawberry.type
class RebateCampaignSummary:
    id: strawberry.ID
    uuid: str
    name: str
    slug: str
    public_url: str
    is_active: bool
    reward_amount: float
    budget_cap: float | None
    total_paid: float
    total_committed: float
    budget_remaining: float | None
    submitted: int
    validated: int
    paid: int
    rejected: int


@strawberry.type
class ReceiptCampaignAnalytics:
    start_date: str | None
    end_date: str | None
    sampled_consumers: int
    submitted: int
    pending: int
    validated: int
    paid: int
    rejected: int
    rebate_paid: float
    rebate_committed: float
    receipt_purchase_total: float
    cost_per_verified_buyer: float | None
    redemption_rate_pct: float | None
    approval_rate_pct: float | None
    median_days_to_redeem: float | None
    campaigns: list[RebateCampaignSummary]
    top_stores: list[RebateStoreBreakdown]
    top_products: list[RebateProductBreakdown]
    weekly_trend: list[RebateTrendPoint]
