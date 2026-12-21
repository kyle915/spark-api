"""Module-level lookup, receipt-gate, and audit-stamping helpers for recap mutations.

Extracted from :mod:`recaps.mutations` with zero behavior change; every symbol
is re-exported identically from ``recaps.mutations``.
"""

from __future__ import annotations

from typing import Any

from django.utils import timezone as django_timezone
from graphql import GraphQLError

from events.models import Event
from recaps import models
from recaps.mutation_parts.file_categories import _resolve_file_recap_category
from utils.gcs import extract_blob_name_from_url
from utils.graphql.mixins import resolve_id_to_int


def _find_custom_recap_file_by_flexible_id(raw_id) -> models.CustomRecapFile | None:
    """Resolve a CustomRecapFile by Relay global ID, numeric ID, or UUID."""
    from django.core.exceptions import ValidationError as _DjangoValidationError

    qs = models.CustomRecapFile.objects.select_related(
        "custom_recap", "file_recap_category"
    )
    try:
        file_pk = resolve_id_to_int(raw_id)
    except (TypeError, ValueError, GraphQLError):
        file_pk = None
    if file_pk is not None:
        return qs.filter(id=file_pk).first()
    raw_text = str(raw_id or "").strip()
    if not raw_text:
        return None
    try:
        return qs.filter(uuid=raw_text).first()
    except (TypeError, ValueError, _DjangoValidationError):
        return None


def _find_tenant_file_category_by_flexible_id(
    raw_id, *, tenant_id: int
) -> models.FileRecapCategory | None:
    """Resolve a FileRecapCategory strictly within ``tenant_id`` by ID or UUID."""
    from django.core.exceptions import ValidationError as _DjangoValidationError

    qs = models.FileRecapCategory.objects.filter(tenant_id=tenant_id)
    try:
        cat_pk = resolve_id_to_int(raw_id)
    except (TypeError, ValueError, GraphQLError):
        cat_pk = None
    if cat_pk is not None:
        return qs.filter(id=cat_pk).first()
    raw_text = str(raw_id or "").strip()
    if not raw_text:
        return None
    try:
        return qs.filter(uuid=raw_text).first()
    except (TypeError, ValueError, _DjangoValidationError):
        return None


def _get_event_by_flexible_id(raw_id, qs=None):
    """Resolve an Event by relay global id / plain int / UUID string.

    The mobile RecapSubmitScreen sends the event's *uuid* as eventId
    (the web sends relay ids). resolve_id_to_int alone rejects uuids,
    which surfaced as "Event not found." on every mobile submit for a
    tenant without a custom template (legacy form). Raises GraphQLError
    ("Event not found.") when nothing matches.
    """
    from django.core.exceptions import ValidationError as _DjangoValidationError

    qs = qs if qs is not None else Event.objects.all()
    try:
        return qs.get(id=resolve_id_to_int(raw_id))
    except (Event.DoesNotExist, TypeError, ValueError, GraphQLError):
        pass
    try:
        return qs.get(uuid=str(raw_id))
    except (Event.DoesNotExist, TypeError, ValueError, _DjangoValidationError):
        raise GraphQLError("Event not found.")


def _assert_ba_recap_has_receipt(custom_recap, event) -> None:
    """BA filing (create or edit) with spend entered and no receipt photo:
    refuse with the BA-facing sentence. Runs inside the write transaction, so
    the refusal rolls the whole write back. Staff callers never reach this —
    they may legitimately enter spend after the fact."""
    from recaps.receipt_gate import (
        RecapNeedsAReceipt,
        assert_custom_recap_has_receipt,
        tenant_has_receipt_bucket,
    )

    try:
        assert_custom_recap_has_receipt(
            custom_recap,
            offers_receipt_bucket=lambda: tenant_has_receipt_bucket(
                getattr(event, "tenant", None), getattr(event, "event_type", None)
            ),
        )
    except RecapNeedsAReceipt as exc:
        raise GraphQLError(exc.message) from exc


def _assert_ba_recap_no_multiple_receipts(
    event,
    file_inputs,
    *,
    user_id: int | None = None,
) -> None:
    """Logged-in BA parity with walk-up ``public_checkin_recap``: refuse any
    receipt photo flagged in the 24h verdict cache (or detected by the fast
    low-detail fallback check on GCS bytes) as showing 2+ paper receipts.

    Runs BEFORE entering ``transaction.atomic()`` so any fallback GCS/vision
    call never holds a DB lock. Staff callers never reach this.
    """
    if not file_inputs:
        return
    from ambassadors.checkin_receipt_ocr import find_multiple_receipt_blobs
    from recaps.receipt_gate import RecapMultipleReceipts, is_receipt_category

    tenant_id = getattr(event, "tenant_id", None)
    entries: list[dict] = []
    for file_input in file_inputs:
        raw_url = getattr(file_input, "file", None)
        blob_name = extract_blob_name_from_url(raw_url)
        if not blob_name:
            continue
        raw_cat = getattr(file_input, "file_recap_category_id", None)
        cat_str = str(raw_cat or "").strip()
        is_receipt = cat_str == "2" or is_receipt_category(cat_str)
        if not is_receipt and cat_str and cat_str != "1":
            try:
                resolved_cat = _resolve_file_recap_category(
                    raw_cat, tenant_id=tenant_id
                )
                is_receipt = is_receipt_category(
                    getattr(resolved_cat, "name", None)
                )
            except Exception:  # noqa: BLE001
                is_receipt = False
        entries.append(
            {
                "blob_name": blob_name,
                "sha256": str(getattr(file_input, "sha256", "") or ""),
                "is_receipt": is_receipt,
            }
        )
    if not entries:
        return
    blocked = find_multiple_receipt_blobs(
        event=event,
        file_entries=entries,
        user_id=user_id,
    )
    if blocked:
        raise GraphQLError(RecapMultipleReceipts(blocked).message)


def _stamp_recap_approval(recap: Any, *, approved: bool, actor) -> None:
    """Set approved flag and durable approval audit fields."""
    recap.approved = approved
    recap.updated_by = actor
    if approved:
        recap.approved_by = actor
        recap.approved_at = django_timezone.now()
        # Approving means the recap is going to the client — clear any
        # archive park so it is not stuck in Archived while approved.
        recap.archived_at = None
        recap.archived_by = None
        recap.archive_reason = ""
    else:
        recap.approved_by = None
        recap.approved_at = None


def _stamp_recap_archive(
    recap: Any,
    *,
    archived: bool,
    actor,
    reason: str | None = None,
) -> None:
    """Park or restore a recap without deleting it. No client emails."""
    recap.updated_by = actor
    if archived:
        recap.archived_at = django_timezone.now()
        recap.archived_by = actor
        recap.archive_reason = (reason or "").strip()
    else:
        recap.archived_at = None
        recap.archived_by = None
        recap.archive_reason = ""
