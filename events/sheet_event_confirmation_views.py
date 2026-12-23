"""HTTP entry for retail-schedule Sheet → confirmation / cancel.

POST ``/internal/torch-sheet-event-confirmation``,
``/internal/liquid-death-sheet-event-confirmation``,
``/internal/brand-group-sheet-event-confirmation``, or
``/internal/long-drink-sheet-event-confirmation`` with the sheet's own key in
``X-Sheet-Key`` (``events/sheet_keys.py``). That key works on its own sheet and
endpoint and nowhere else. ``X-Cron-Secret`` still works here while
``SHEET_MASTER_KEY_ACCEPTED`` is on. Mounted outside ``/internal/cron/`` so the
Apps Script URL stays short.

401 is only ever answered by the key check, before the body is read. The sheet
scripts rely on that: they repeat a request once with the old key after a 401,
so a 401 after an email left would send it twice.

Sheet id is allowlisted (Torch, Liquid Death, the Famus / Alcohol Armor /
Wook Water workbook, the Pivot Energy workbook, and the Long Drink tab on
the EVENT CALENDAR workbook). Passing an unknown id returns 400 even if
the path is one of those endpoints. The brand-group endpoint accepts both
the Famus workbook and the Pivot workbook; ``sheetId`` selects which one.
Omitting ``sheetId`` on that endpoint stays the Famus workbook.
"""

from __future__ import annotations

import hmac
import json
import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from events.brand_group_sheet import (
    BRAND_GROUP_SHEET_ID,
    retail_sheet_id_for_tenant,
)
from events.sheet_event_confirmations import (
    LIQUID_DEATH_SHEET_ID,
    LONG_DRINK_SHEET_ID,
    TORCH_PUBLIC_FORM_SHEET_ID,
    handle_action,
    validate_sheet_id,
)
from events.sheet_keys import (
    FAMUS_GROUP,
    LIQUID_DEATH,
    LONG_DRINK,
    TORCH,
    SheetAccess,
    access_for_key,
)
from utils.abuse.limiter import hit


def default_brand_group_sheet_id() -> str:
    """Prefer a seeded Tenant.retail_sheet_id; fall back to the constant.

    The brand-group confirmation endpoint covers Famus / Alcohol Armor /
    Wook Water on one shared workbook. Any of those tenants with a DB sheet
    id wins; otherwise the standing constant.
    """
    try:
        from tenants.models import Tenant

        for slug in ("famus-energy", "alcohol-armor", "wook-water"):
            tenant = (
                Tenant.objects.filter(slug=slug)
                .only("id", "slug", "retail_sheet_id")
                .first()
            )
            if tenant is None:
                continue
            sid = retail_sheet_id_for_tenant(tenant)
            if sid:
                return sid
    except Exception:
        logger.warning(
            "Failed resolving brand-group retail sheet id from tenant rows",
            exc_info=True,
        )
    return BRAND_GROUP_SHEET_ID

logger = logging.getLogger(__name__)


def _check_secret(request: HttpRequest) -> JsonResponse | None:
    if not settings.SHEET_MASTER_KEY_ACCEPTED:
        return JsonResponse({"ok": False, "error": "unauthorized"}, status=401)
    expected = getattr(settings, "INTERNAL_CRON_SECRET", None)
    if not expected:
        logger.error(
            "INTERNAL_CRON_SECRET is not configured — refusing sheet confirmation."
        )
        return JsonResponse(
            {"ok": False, "error": "secret-not-configured"}, status=503
        )
    provided = request.headers.get("X-Cron-Secret", "")
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        return JsonResponse({"ok": False, "error": "unauthorized"}, status=401)
    return None


def _not_this_sheet() -> JsonResponse:
    return JsonResponse(
        {
            "ok": False,
            "error": "wrong-sheet",
            "message": "This key belongs to another sheet. Nothing was sent.",
        },
        status=403,
    )


def _body_flag(body: dict, *keys: str) -> bool:
    """True for JSON booleans and common checkbox strings. False stays false."""
    for key in keys:
        if key not in body:
            continue
        raw = body.get(key)
        if isinstance(raw, bool):
            if raw:
                return True
            continue
        if str(raw or "").strip().lower() in {"1", "true", "yes", "on"}:
            return True
    return False


def _parse_body(request: HttpRequest) -> dict:
    if request.body:
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    return {k: request.POST.get(k) for k in request.POST.keys()}


@method_decorator(csrf_exempt, name="dispatch")
class SheetEventConfirmationView(View):
    """POST body::

        {
          "action": "send" | "cancel",
          "rowNumber": 42,
          "sheetId": "<allowlisted spreadsheet id>",
          "dryRun": false,
          "resend": false,
          "values": { "Date": "...", "BA Name": "...", ... }
        }

    ``resend: true`` force-sends this request once (BA did not get mail).
    It does not read the Resend Confirmation column. Force Resend in
    ``values`` remains the sticky compatibility flag.

    ``values`` may also be flattened onto the top-level body.
    """

    default_sheet_id: str = TORCH_PUBLIC_FORM_SHEET_ID
    endpoint: str = TORCH.endpoint

    def post(self, request: HttpRequest) -> HttpResponse:
        access: SheetAccess | None = None
        sheet_key = request.headers.get("X-Sheet-Key")
        if sheet_key is None:
            deny = _check_secret(request)
            if deny is not None:
                return deny
        else:
            access = access_for_key(sheet_key)
            if access is None:
                return JsonResponse(
                    {"ok": False, "error": "unauthorized"}, status=401
                )
            if access.endpoint != self.endpoint:
                return _not_this_sheet()

        body = _parse_body(request)
        action = (body.get("action") or "send").strip().lower()
        try:
            row_number = int(body.get("rowNumber") or body.get("row_number") or 0)
        except (TypeError, ValueError):
            row_number = 0
        if row_number < 2:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "rowNumber-required",
                    "message": "rowNumber must be >= 2 (data rows)",
                },
                status=400,
            )

        sheet_id = (
            body.get("sheetId") or body.get("sheet_id") or self.default_sheet_id
        )
        try:
            sheet_id = validate_sheet_id(str(sheet_id))
        except ValueError as exc:
            return JsonResponse(
                {"ok": False, "error": "invalid-sheet", "message": str(exc)},
                status=400,
            )

        if access is not None:
            # After the default is filled in, so a body with no sheetId cannot
            # land on another workbook.
            if sheet_id != access.sheet_id:
                return _not_this_sheet()
            limit = settings.SHEET_KEY_DAILY_LIMIT
            if not hit(f"sheet-key:{sheet_id}", limit, 86400).allowed:
                logger.warning("sheet key daily limit reached sheet=%s", sheet_id)
                return JsonResponse(
                    {
                        "ok": False,
                        "error": "daily-limit",
                        "message": (
                            f"This sheet has made {limit} requests today, which "
                            "is its limit. Nothing was sent. Ask Ignite to raise it."
                        ),
                    },
                    status=429,
                )
        # Shows which sheets still send the master key, before it is refused.
        logger.info(
            "sheet confirmation request sheet=%s key=%s",
            sheet_id,
            "master" if access is None else "sheet",
        )

        dry_run = _body_flag(body, "dryRun", "dry_run")
        # One-shot. Do not fall back to the Resend Confirmation cell — Apps
        # Script clears that checkbox before the next edit can see it.
        resend = _body_flag(body, "resend")
        values = body.get("values") if isinstance(body.get("values"), dict) else None
        if values is None:
            skip = {
                "action",
                "rowNumber",
                "row_number",
                "sheetId",
                "sheet_id",
                "dryRun",
                "dry_run",
                "resend",
                "values",
            }
            values = {k: v for k, v in body.items() if k not in skip}

        try:
            result = handle_action(
                action,
                values,
                row_number=row_number,
                sheet_id=sheet_id,
                dry_run=dry_run,
                resend=resend,
            )
        except ValueError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-request", "message": str(exc)},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("sheet-event-confirmation failed")
            return JsonResponse(
                {"ok": False, "error": "server-error", "message": str(exc)},
                status=500,
            )

        status_code = 200 if result.ok else 409
        details = result.details or {}
        already_sent = bool(details.get("already_sent"))
        return JsonResponse(
            {
                "ok": result.ok,
                "action": result.action,
                "status": result.status,
                "message": result.message,
                "confirmationUuid": result.confirmation_uuid,
                "timezone": result.timezone_name,
                "timezoneNote": result.timezone_note,
                "dryRun": result.dry_run,
                "alreadySent": already_sent,
                "details": details,
            },
            status=status_code,
        )


class TorchSheetEventConfirmationView(SheetEventConfirmationView):
    default_sheet_id = TORCH_PUBLIC_FORM_SHEET_ID


class LiquidDeathSheetEventConfirmationView(SheetEventConfirmationView):
    default_sheet_id = LIQUID_DEATH_SHEET_ID
    endpoint = LIQUID_DEATH.endpoint


class BrandGroupSheetEventConfirmationView(SheetEventConfirmationView):
    # The Pivot workbook's key names this endpoint too.
    endpoint = FAMUS_GROUP.endpoint

    @property
    def default_sheet_id(self) -> str:
        return default_brand_group_sheet_id()


class LongDrinkSheetEventConfirmationView(SheetEventConfirmationView):
    default_sheet_id = LONG_DRINK_SHEET_ID
    endpoint = LONG_DRINK.endpoint
