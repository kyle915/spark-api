"""A recap's store number, for the staff row on the recap page.

Ignite staff only: every field is null for anyone else, brand users included.
A suggested number is not a fact, so it never reaches a client field.
"""

from __future__ import annotations

import logging

import strawberry
from asgiref.sync import sync_to_async

from recaps.receipt_audit_schema import _is_staff
from recaps.store_numbers import StoreNumberError, StaffView, staff_decide, staff_view
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated

logger = logging.getLogger(__name__)


@strawberry.type
class RecapStoreNumberSuggestion:
    number: str
    reason: str
    source_url: str


@strawberry.type
class RecapStoreNumber:
    recap_id: strawberry.ID
    chain: str
    # "" when the recap has none.
    number: str
    # Where the number came from, in words ("Typed by the BA").
    source_label: str
    source_url: str
    # Why Spark left it blank, or what does not match the number shown.
    note: str
    suggestion: RecapStoreNumberSuggestion | None
    # The brand's other recaps at this store with no number.
    other_blank_recaps: int


@strawberry.input
class DecideRecapStoreNumberInput:
    recap_id: strawberry.ID
    # "accept" | "dismiss" the suggestion, or "set" the number typed
    # ("" removes it).
    action: str
    number: str = ""


@strawberry.type
class DecideRecapStoreNumberPayload:
    success: bool
    message: str
    updated_recaps: int
    store_number: RecapStoreNumber | None


def _view_type(view: StaffView | None) -> RecapStoreNumber | None:
    if view is None:
        return None
    suggestion = view.suggestion
    return RecapStoreNumber(
        recap_id=strawberry.ID(str(view.recap_id)),
        chain=view.chain,
        number=view.number,
        source_label=view.source_label,
        source_url=view.source_url,
        note=view.note,
        suggestion=(
            RecapStoreNumberSuggestion(
                number=str(suggestion.get("number") or ""),
                reason=str(suggestion.get("why") or ""),
                source_url=str(suggestion.get("url") or ""),
            )
            if suggestion
            else None
        ),
        other_blank_recaps=view.other_blank,
    )


@strawberry.type
class StoreNumberQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def recap_store_number(
        self, info: strawberry.Info, recap_id: strawberry.ID
    ) -> RecapStoreNumber | None:
        """The store number on one recap, where it came from, and any number
        Spark suggests. Ignite staff only; null for everyone else."""
        if not await _is_staff(info):
            return None
        try:
            rid = resolve_id_to_int(str(recap_id).strip())
            return _view_type(
                await sync_to_async(staff_view, thread_sensitive=True)(rid)
            )
        except Exception:  # noqa: BLE001
            logger.exception("recapStoreNumber failed recap=%s", recap_id)
            return None


@strawberry.type
class StoreNumberMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def decide_recap_store_number(
        self, info: strawberry.Info, input: DecideRecapStoreNumberInput
    ) -> DecideRecapStoreNumberPayload:
        """Accept or dismiss a suggested store number, or type one. Also fills
        the brand's other recaps at the same store that have none. Ignite
        staff only."""

        def refused(message: str) -> DecideRecapStoreNumberPayload:
            return DecideRecapStoreNumberPayload(
                success=False, message=message, updated_recaps=0, store_number=None
            )

        if not await _is_staff(info):
            return refused("Not allowed.")
        user = info.context.request.user
        try:
            rid = resolve_id_to_int(str(input.recap_id).strip())
            message, changed = await sync_to_async(staff_decide, thread_sensitive=True)(
                rid, input.action, input.number, getattr(user, "pk", None)
            )
            view = await sync_to_async(staff_view, thread_sensitive=True)(rid)
        except StoreNumberError as exc:
            return refused(str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("decideRecapStoreNumber failed recap=%s", input.recap_id)
            return refused("Could not save the store number. Try again.")
        return DecideRecapStoreNumberPayload(
            success=True,
            message=message,
            updated_recaps=changed,
            store_number=_view_type(view),
        )
