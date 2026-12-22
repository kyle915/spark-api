"""Dated notes on the weekly chart: a launch, a price change, anything that
explains a jump. Ignite staff write them; anyone who can open the brand reads
them. US holidays are worked out in the web client and are not stored.
"""

from __future__ import annotations

from datetime import date as _date

import strawberry
from asgiref.sync import sync_to_async

from recaps.explain_schema import _scope
from recaps.weekly_summary import _staff_user
from utils.graphql.mixins import resolve_id_to_int
from utils.graphql.permissions import StrictIsAuthenticated

MAX_TEXT = 80
MAX_NOTES = 200
# The web client keys its cache on ``id`` across every type.
_ID_PREFIX = "ChartNote:"


@strawberry.type
class ChartNoteItem:
    id: strawberry.ID
    date: str
    kind: str
    text: str


@strawberry.type
class ChartNoteResult:
    success: bool
    message: str
    note: ChartNoteItem | None = None


def _item(row) -> ChartNoteItem:
    return ChartNoteItem(
        id=strawberry.ID(f"{_ID_PREFIX}{row.pk}"),
        date=row.date.isoformat(),
        kind=row.kind,
        text=row.text,
    )


def _parse(raw: str) -> _date | None:
    try:
        return _date.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None


def notes_between(tenant_id: int, start: _date, end: _date):
    from brand_insights.models import ChartNote

    return ChartNote.objects.filter(
        tenant_id=tenant_id, date__gte=start, date__lte=end
    ).order_by("date", "id")


@strawberry.type
class ChartNoteQueries:
    @strawberry.field(permission_classes=[StrictIsAuthenticated])
    async def chart_notes(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        start_date: str,
        end_date: str,
    ) -> list[ChartNoteItem]:
        """One brand's notes dated from ``start_date`` to ``end_date``, both
        included. Empty for a brand the caller cannot open."""
        target, _staff = await _scope(info, tenant_id)
        start, end = _parse(start_date), _parse(end_date)
        if target is None or start is None or end is None:
            return []
        return await sync_to_async(
            lambda: [_item(n) for n in notes_between(target, start, end)[:MAX_NOTES]],
            thread_sensitive=True,
        )()


@strawberry.type
class ChartNoteMutations:
    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def add_chart_note(
        self,
        info: strawberry.Info,
        tenant_id: strawberry.ID,
        date: str,
        kind: str,
        text: str,
    ) -> ChartNoteResult:
        """Add a note to one brand's weekly chart. Staff only. The brand sees it."""
        from brand_insights.models import ChartNote

        user = await _staff_user(info)
        if user is None:
            return ChartNoteResult(success=False, message="Not available.")
        day, words = _parse(date), " ".join(str(text or "").split())
        if day is None:
            return ChartNoteResult(success=False, message="Pick a date.")
        if kind not in dict(ChartNote.KIND_CHOICES):
            return ChartNoteResult(success=False, message="Pick a type.")
        if not words or len(words) > MAX_TEXT:
            return ChartNoteResult(
                success=False, message=f"Write a note of up to {MAX_TEXT} characters."
            )
        try:
            tid = resolve_id_to_int(str(tenant_id).strip())
        except Exception:  # noqa: BLE001
            return ChartNoteResult(success=False, message="Pick a brand.")

        def _save():
            from tenants.models import Tenant

            if not Tenant.objects.filter(id=tid).exists():
                return None
            # A double click must not leave the same note twice.
            row, _made = ChartNote.objects.get_or_create(
                tenant_id=tid,
                date=day,
                kind=kind,
                text=words,
                defaults={"created_by": user},
            )
            return _item(row)

        note = await sync_to_async(_save, thread_sensitive=True)()
        if note is None:
            return ChartNoteResult(success=False, message="Pick a brand.")
        return ChartNoteResult(success=True, message="Note added.", note=note)

    @strawberry.mutation(permission_classes=[StrictIsAuthenticated])
    async def remove_chart_note(
        self, info: strawberry.Info, id: strawberry.ID
    ) -> ChartNoteResult:
        """Take one note off the chart. Staff only."""
        from brand_insights.models import ChartNote

        if await _staff_user(info) is None:
            return ChartNoteResult(success=False, message="Not available.")
        raw = str(id or "").strip().removeprefix(_ID_PREFIX)
        if not raw.isdigit():
            return ChartNoteResult(success=False, message="Note not found.")
        gone, _ = await sync_to_async(
            ChartNote.objects.filter(pk=int(raw)).delete, thread_sensitive=True
        )()
        return ChartNoteResult(
            success=bool(gone), message="Note removed." if gone else "Note not found."
        )
