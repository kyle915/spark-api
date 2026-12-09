import strawberry

from datetime import date as _date

from events.payroll import (
    WingspanReconcileMatch,
    WingspanReconcileResult,
    reconcile_wingspan_payroll_approvals as _reconcile_wingspan,
)
from utils.graphql.permissions import IsSparkAdminAccess

from . import queries


@strawberry.type
class WingspanQuerySpark(queries.WingspanQueries):
    pass


@strawberry.type
class WingspanQueryClient(queries.WingspanQueries):
    pass


@strawberry.type
class WingspanMutations:
    @strawberry.mutation(permission_classes=[IsSparkAdminAccess])
    async def reconcile_wingspan_payroll_approvals(
        self,
        info: strawberry.Info,
        start_date: str,
        end_date: str,
        dry_run: bool = False,
    ) -> WingspanReconcileResult:
        """Reconcile paid Wingspan disbursements against approved-but-unpaid
        ``PayrollApproval`` rows over ``[startDate, endDate]``. Staff only."""
        try:
            start = _date.fromisoformat(str(start_date))
            end = _date.fromisoformat(str(end_date))
        except (TypeError, ValueError):
            return WingspanReconcileResult(
                success=False,
                connected=False,
                dry_run=bool(dry_run),
                message="Invalid startDate or endDate (expected YYYY-MM-DD).",
            )
        if end < start:
            return WingspanReconcileResult(
                success=False,
                connected=False,
                dry_run=bool(dry_run),
                message="endDate must be on or after startDate.",
            )

        res = await _reconcile_wingspan(start, end, dry_run=bool(dry_run))
        return WingspanReconcileResult(
            success=res["success"],
            connected=res["connected"],
            dry_run=res["dry_run"],
            checked_approvals=res["checked_approvals"],
            checked_payments=res["checked_payments"],
            matched_count=res["matched_count"],
            updated_count=res["updated_count"],
            unmatched_approvals=res["unmatched_approvals"],
            matches=[WingspanReconcileMatch(**m) for m in res["matches"]],
            message=res["message"],
        )


@strawberry.type
class WingspanMutationsSpark(WingspanMutations):
    pass


@strawberry.type
class WingspanMutationsClient(WingspanMutations):
    pass
