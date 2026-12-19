"""Brand setup, onboarding, template seeding, and preview cron endpoints.

Extracted from ``digest.cron_views`` (incrementally decomposing the 13.7k-line
monolith). Every view class is re-exported from ``digest.cron_views`` so all
existing imports and ``digest.urls`` routes remain unchanged.
"""

from __future__ import annotations

import io
import json
import logging

from django.core.management.base import CommandError
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from digest.cron_core import _check_secret, _concise_exc

logger = logging.getLogger(__name__)


def _call_command(*args, **kwargs):
    """Dispatch through ``digest.cron_views.call_command`` so existing test patches keep intercepting."""
    from digest import cron_views

    return cron_views.call_command(*args, **kwargs)


@method_decorator(csrf_exempt, name="dispatch")
class SeedWorkspacePreviewView(View):
    """GET/POST `/internal/cron/seed-workspace-preview`.

    Reusable outbound-suppressed preview seeder & purger for ANY tenant.
    Defaults to dry-run; pass ``apply=true`` to write and ``purge=true`` to
    remove preview rows cleanly.
    """

    def _param(self, request: HttpRequest, name: str, default: str = "") -> str:
        val = request.GET.get(name)
        if val is None and request.content_type == "application/json":
            try:
                body = json.loads(request.body.decode("utf-8") or "{}")
                if isinstance(body, dict) and name in body:
                    val = str(body[name])
            except (ValueError, UnicodeDecodeError):
                pass
        if val is None:
            val = request.POST.get(name)
        return (val if val is not None else default).strip()

    def _run(self, request: HttpRequest) -> HttpResponse:
        denied = _check_secret(request)
        if denied is not None:
            return denied
        tenant_slug = self._param(request, "tenant")
        if not tenant_slug:
            return JsonResponse({"ok": False, "error": "missing tenant"}, status=400)
        apply = self._param(request, "apply").lower() in ("1", "true", "yes")
        purge = self._param(request, "purge").lower() in ("1", "true", "yes")
        args = ["--tenant", tenant_slug]
        if purge:
            args.append("--purge")
        if apply:
            args.append("--apply")
        out = io.StringIO()
        try:
            _call_command("seed_workspace_preview", *args, stdout=out)
        except CommandError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:  # noqa: BLE001
            logger.exception("seed-workspace-preview failed")
            return JsonResponse({"ok": False, "error": _concise_exc(exc)}, status=500)
        return JsonResponse(
            {"ok": True, "tenant": tenant_slug, "apply": apply, "purge": purge, "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedBrewDrRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-brew-dr-recap-template`.

    Builds/reconciles Brew Dr. Kombucha's LD-mirrored **Retail Sampling** and
    **Event Activation** recap templates (brand-swapped LD questions; Products
    Sampled from the Product catalog; feedback placeholders). Archives a
    franken retail form when needed. Fires ``seed_brew_dr_recap_template``.
    DRY-RUN unless apply=true; the response ``report`` is the command's full
    stdout.

    Params (query or POST, all optional):
      - tenant: exact slug preferred (default "brew-dr-kombucha";
        never rely on loose "brew" — it also matches drekker-brewing)
      - template_name: only seed programs whose template name matches
      - event_type: only seed programs whose event type matches
      - apply: "1"/"true"/"yes" — actually write (omit for dry-run)
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "brew-dr-kombucha",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            _call_command("seed_brew_dr_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_brew_dr_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupBrewDrCheckinView(View):
    """GET/POST `/internal/cron/setup-brew-dr-checkin`.

    Makes Brew Dr. Kombucha's standing ``BD-`` link serve **Retail Sampling**
    and **Event Activation** (same picker as Liquid Death): selectable event
    types + per-program photo buckets. Recap templates are seeded separately
    by ``seed-brew-dr-recap-template``. Retail is the pinned default. Mints a
    ``BD-`` code only when the tenant has none yet.

    Idempotent: an existing checkin_code is left alone (rotating it breaks
    every copy already shared, e.g. BD-AQRACD).

    Params: tenant (default "brew"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            _call_command("setup_brew_dr_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-brew-dr-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedDrekkerRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-drekker-recap-template`.

    Builds/reconciles Drekker Brewing's LD-mirrored **Retail Sampling** recap
    template (Drekker brand copy; Products Sampled from the live Product
    catalog). Fires ``seed_drekker_recap_template``. DRY-RUN unless apply=true.

    Params: tenant (default "drekker"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "drekker",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            _call_command("seed_drekker_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_drekker_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDrekkerCheckinView(View):
    """GET/POST `/internal/cron/setup-drekker-checkin`.

    Makes Drekker Brewing's standing ``DR-`` link serve **Retail Sampling**
    (LD retail photo buckets). Recap template is seeded separately by
    ``seed-drekker-recap-template``. Mints a ``DR-`` code only when the tenant
    has none yet (never remints).

    Params: tenant (default "drekker"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            _call_command("setup_drekker_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-drekker-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardDrekkerProductsView(View):
    """GET/POST `/internal/cron/onboard-drekker-products`.

    Seeds Drekker Brewing's Product catalog (Beer / Seltzer + 8 SKUs).
    Idempotent. DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            _call_command("onboard_drekker_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-drekker-products cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardBrewDrProductsView(View):
    """GET/POST `/internal/cron/onboard-brew-dr-products`.

    Seeds Brew Dr. Kombucha's Product catalog (Brew Dr Kombucha Iced Tea +
    6 SKUs), renames a leftover Kombucha type, retires the old can names,
    refreshes Products Sampled options, and relabels stored SKU prefixes.
    DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, apply, skip_migrate.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        skip_raw = (_param("skip_migrate") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
            "skip_migrate": skip_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            _call_command("onboard_brew_dr_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-brew-dr-products cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedDaouRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-daou-recap-template`.

    Builds/reconciles Treasury Wine Estates / DAOU **Event Activation** recap
    template (LD Event Activation questions with DAOU brand copy; Products
    Sampled from the live Product catalog). Fires ``seed_daou_recap_template``.
    DRY-RUN unless apply=true.

    Params: tenant (default "treasury"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "treasury",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            _call_command("seed_daou_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_daou_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupDaouCheckinView(View):
    """GET/POST `/internal/cron/setup-daou-checkin`.

    Makes Treasury Wine Estates / DAOU standing ``DAOU-`` link serve **Event
    Activation** (LD activation photo buckets). Recap template is seeded
    separately by ``seed-daou-recap-template``. Mints a ``DAOU-`` code only
    when the tenant has none yet (never remints).

    Params: tenant (default "treasury"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            _call_command("setup_daou_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-daou-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardDaouProductsView(View):
    """GET/POST `/internal/cron/onboard-daou-products`.

    Seeds Treasury Wine Estates / DAOU Discovery Product catalog (4 SKUs).
    Optionally creates the tenant when create_tenant=true. Idempotent.
    DRY-RUN unless apply=true.

    Params: owner_email (required), tenant, create_tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        owner = (_param("owner_email") or _param("owner-email") or "").strip()
        if not owner:
            return JsonResponse(
                {
                    "ok": False,
                    "error": "missing-owner-email",
                    "detail": "Pass owner_email=kyle@igniteproductions.co",
                },
                status=400,
            )
        apply_raw = (_param("apply") or "").lower()
        create_raw = (_param("create_tenant") or _param("create-tenant") or "").lower()
        kwargs: dict = {
            "owner_email": owner,
            "apply": apply_raw in ("1", "true", "yes", "on"),
            "create_tenant": create_raw in ("1", "true", "yes", "on"),
        }
        if _param("tenant"):
            kwargs["tenant"] = str(_param("tenant"))

        out = io.StringIO()
        try:
            _call_command("onboard_daou_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-daou-products cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedNeutonicRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-neutonic-recap-template`.

    Builds/reconciles Neutonic's **Event Activation** recap template (MAB/LD
    Event Activation questions with Neutonic brand copy; Products Sampled from
    the live Neutonic Product catalog). Does NOT touch Retail / Event /
    On-Premise forms. Fires ``seed_neutonic_recap_template``. DRY-RUN unless
    apply=true.

    Params: tenant (default "neutonic"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "neutonic",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            _call_command("seed_neutonic_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_neutonic_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupNeutonicCheckinView(View):
    """GET/POST `/internal/cron/setup-neutonic-checkin`.

    Sets Neutonic's standing check-in to **Retail Sampling** + **Event
    Activation** only (drops Event / On-Premise Sampling from the picker;
    does not delete those EventType rows). Keeps the existing code +
    LD-style activation photo buckets. Recap template is seeded separately by
    ``seed-neutonic-recap-template``.

    Idempotent: an existing checkin_code is left alone.

    Params: tenant (default "neutonic"), prefix, code, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            _call_command("setup_neutonic_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-neutonic-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedMabRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-mab-recap-template`.

    Builds/reconciles Mark Anthony Brands' **Retail Sampling**, **Event
    Activation**, and **On-Premise** recap templates (LD-mirrored retail/event
    plus White Claw bar On-Premise fields; full MAB SKU catalog on Products
    Sampled). Fires ``seed_mab_recap_template``. DRY-RUN unless apply=true.

    Params: tenant (default "mark anthony"), template_name, event_type, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "mark anthony",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }
        if _param("template_name"):
            kwargs["template_name"] = str(_param("template_name"))
        if _param("event_type"):
            kwargs["event_type"] = str(_param("event_type"))

        out = io.StringIO()
        try:
            _call_command("seed_mab_recap_template", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_mab_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupMabLongDrinkCheckinView(View):
    """GET/POST `/internal/cron/setup-mab-long-drink-checkin`.

    Total Wine Long Drink retail on Mark Anthony Brands: Torch-style recap
    wording, Long Drink SKUs + can art, standing ``MAB-V696HM`` (never reminted).

    Params: tenant, owner_email, code, skip_images, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "owner_email", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        for flag in ("apply", "skip_images"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            _call_command("setup_mab_long_drink_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-mab-long-drink-checkin cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        apply_it = bool(kwargs.get("apply"))
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardLongDrinkProductsView(View):
    """GET/POST `/internal/cron/onboard-long-drink-products`.

    Seeds The Finnish Long Drink ProductType + SKUs (+ can artwork) on
    Mark Anthony Brands. DRY-RUN unless apply is truthy.

    Params: owner_email (required), tenant, skip_images, force_images, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            kwargs["tenant"] = str(tenant)
        for flag in ("apply", "skip_images", "force_images"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            _call_command("onboard_long_drink_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-long-drink-products cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupMabCheckinView(View):
    """GET/POST `/internal/cron/setup-mab-checkin`.

    Makes Mark Anthony Brands' standing ``MAB-`` link serve **Retail Sampling**,
    **On-Premise**, and **Event Activation**: selectable event types +
    per-program photo buckets (LD-style for Retail/Event; White Claw bar
    buckets for On-Premise). Recap templates are seeded separately by
    ``seed-mab-recap-template``. Retail is the pinned default.

    Params: tenant (default "mark anthony"), prefix, code, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "prefix", "code"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = raw in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True

        out = io.StringIO()
        try:
            _call_command("setup_mab_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-mab-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "apply": apply_it, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class OnboardMabProductsView(View):
    """GET/POST `/internal/cron/onboard-mab-products`.

    Seeds Mark Anthony Brands ProductTypes + Products from the shared SKU
    list (no artwork downloads). DRY-RUN unless apply is truthy.

    Params: owner_email (required), tenant, create_tenant, apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        tenant = request.GET.get("tenant") or request.POST.get("tenant")
        if tenant:
            kwargs["tenant"] = str(tenant)
        for flag in ("apply", "create_tenant"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            _call_command("onboard_mab_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-mab-products cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)




@method_decorator(csrf_exempt, name="dispatch")
class OnboardTorchProductsView(View):
    """GET/POST `/internal/cron/onboard-torch-products`.

    Seeds the Torch THC catalog (product lines + SKUs), pulling each can's
    artwork from torchdrinks.com at run time when a URL is configured, and
    refreshes every template's Products Sampled multiselect options from that
    same catalog list (bottom pills stay frozen otherwise).

    Idempotent, and DRY-RUN unless `apply` is truthy — so hitting this by
    accident inventories the work instead of doing it. Artwork downloads run
    inline; drink SKUs are small images and finish well inside the request
    timeout, but `skip_images` exists if the brand site is ever down.

    Params: owner_email (required), apply, skip_images, force_images.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        owner_email = (
            request.GET.get("owner_email")
            or request.POST.get("owner_email")
            or ""
        ).strip()
        if not owner_email:
            return JsonResponse(
                {"ok": False, "error": "owner-email-required"}, status=400
            )

        kwargs: dict = {"owner_email": owner_email}
        for flag in ("apply", "skip_images", "force_images", "report"):
            raw = (
                request.GET.get(flag) or request.POST.get(flag) or ""
            ).lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            _call_command("onboard_torch_products", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("onboard-torch-products cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class MigrateTorchProductSpendView(View):
    """GET/POST `/internal/cron/migrate-torch-product-spend`.

    Torch THC: ensure Product Spend category, reassign files off Receipts,
    scrub checkin_photo_buckets, delete empty Receipts row.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            _call_command("migrate_torch_product_spend", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("migrate-torch-product-spend cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class RenameTorchOnshelfBucketView(View):
    """GET/POST `/internal/cron/rename-torch-onshelf-bucket`.

    Torch THC: rename FileRecapCategory + checkin_photo_buckets from
    "On-Shelf Product" to "Before & After Shelf / Stock" in place so
    historical recaps stay mapped. Does not remint TH-2HRV3D.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            _call_command("rename_torch_onshelf_bucket", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("rename-torch-onshelf-bucket cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTorchExecutionTypesView(View):
    """GET/POST `/internal/cron/setup-torch-execution-types`.

    Torch THC: Retail / Event / Guerilla / Seeding on the TH-2HRV3D walk-up
    (never reminted), the Guerilla + Product Seeding recap templates, and
    Sample format + Email Data Collection on the sampling forms.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            _call_command("setup_torch_execution_types", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-execution-types cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTorchEventActivationView(View):
    """GET/POST `/internal/cron/setup-torch-event-activation`.

    Torch THC: add Event Activation to the TH-2HRV3D walk-up (never
    reminted) and seed the sampling-only ``Torch THC-Event Activation``
    recap template. Retail Sampling and TH-AGENCY are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            _call_command("setup_torch_event_activation", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-event-activation cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupTorchG7GuerillaSamplingView(View):
    """GET/POST `/internal/cron/setup-torch-g7-guerilla-sampling`.

    Torch THC: add G7 Guerilla Sampling to the TH-2HRV3D walk-up (never
    reminted) and seed the recap of the same name. Other programs and
    TH-AGENCY are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            _call_command("setup_torch_g7_guerilla_sampling", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-torch-g7-guerilla-sampling cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupFeelFreeEventActivationView(View):
    """GET/POST `/internal/cron/setup-feel-free-event-activation`.

    Feel Free: add Event Activation to the FF-YMMK3Q walk-up (never
    reminted) and seed the sampling-only ``Feel Free · Event Activation
    Recap`` template. The field-sampling program and its form are left alone.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (exact slug / request_url_name, default feel-free).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _str(name: str) -> str:
            return (request.GET.get(name) or request.POST.get(name) or "").strip()

        kwargs: dict = {}
        if _str("apply").lower() in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        if _str("tenant"):
            kwargs["tenant"] = _str("tenant")

        out = io.StringIO()
        try:
            _call_command("setup_feel_free_event_activation", stdout=out, **kwargs)
        except CommandError as exc:
            return JsonResponse(
                {"ok": False, "error": "bad-input", "detail": str(exc), "log": out.getvalue()},
                status=400,
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-feel-free-event-activation cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class AddTorchCompetitorFeedbackView(View):
    """GET/POST `/internal/cron/add-torch-competitor-feedback`.

    Torch THC: ensure the competitor-products Feedback & Account Notes
    question on live CustomRecapTemplate(s). Does not remint TH-2HRV3D.

    Idempotent. DRY-RUN unless `apply` is truthy.
    Params: apply, tenant (slug, default torch-thc).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        raw = (
            request.GET.get("apply") or request.POST.get("apply") or ""
        ).lower()
        if raw in ("1", "true", "yes", "on"):
            kwargs["apply"] = True
        tenant = (
            request.GET.get("tenant") or request.POST.get("tenant") or ""
        ).strip()
        if tenant:
            kwargs["tenant"] = tenant

        out = io.StringIO()
        try:
            _call_command("add_torch_competitor_feedback", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("add-torch-competitor-feedback cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "log": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse({"ok": True, "log": out.getvalue()})

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


def _run_dry_run_command(
    request: HttpRequest, command: str, params: tuple[str, ...]
) -> HttpResponse:
    deny = _check_secret(request)
    if deny is not None:
        return deny

    kwargs: dict = {}
    raw = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
    if raw in ("1", "true", "yes", "on"):
        kwargs["apply"] = True
    for name in params:
        value = (request.GET.get(name) or request.POST.get(name) or "").strip()
        if value:
            kwargs[name] = value

    out = io.StringIO()
    try:
        _call_command(command, stdout=out, **kwargs)
    except CommandError as exc:
        return JsonResponse(
            {"ok": False, "error": "bad-request", "detail": str(exc), "log": out.getvalue()},
            status=400,
        )
    except Exception as exc:  # noqa: BLE001 — surface to caller
        logger.exception("%s cron failed", command)
        return JsonResponse(
            {"ok": False, "error": "command-failed", "detail": str(exc), "log": out.getvalue()},
            status=500,
        )
    return JsonResponse({"ok": True, "log": out.getvalue()})


@method_decorator(csrf_exempt, name="dispatch")
class AddTorchDryDemoFieldsView(View):
    """GET/POST `/internal/cron/add-torch-dry-demo-fields`.

    Torch THC: ensure "Dry demo?" + "People engaged" on the retail recap
    template. Does not remint TH-2HRV3D / TH-AGENCY.

    Idempotent. DRY-RUN unless `apply` is truthy. Params: apply, tenant.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "add_torch_dry_demo_fields", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ResendRecentSendsView(View):
    """GET/POST `/internal/cron/resend-recent-sends`.

    READ-ONLY: recent Resend emails to one recipient with their last delivery
    event (delivered / bounced / suppressed ...). Params: recipient (required),
    pages (100 emails each, default 3).
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "resend_recent_sends", ("recipient", "pages"))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class TagTorchDryDemosView(View):
    """GET/POST `/internal/cron/tag-torch-dry-demos`.

    Torch THC: tag reviewed recap ids as dry demos (Dry demo? = Yes, People
    engaged = consumers sampled) when each recap's own notes say no product
    was tasted. Logs before/after per recap.

    DRY-RUN unless `apply` is truthy. Params: ids (required), apply, tenant.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "tag_torch_dry_demos", ("ids", "tenant"))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ExcludeThirdPartyFromAggregatesView(View):
    """GET/POST `/internal/cron/exclude-third-party-from-aggregates`.

    Turns on the tenant's checkin_recap_excludes_aggregates and stamps its
    existing 3rd-party (agency link) recaps exclude_from_aggregates, so they
    stay in Recaps but never roll into Insights / dashboards / totals.
    Logs before/after per recap.

    DRY-RUN unless `apply` is truthy. Params: tenant, apply.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "exclude_third_party_from_aggregates", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class ReclassifyOnpremiseToRetailView(View):
    """GET/POST `/internal/cron/reclassify-onpremise-to-retail`.

    Moves one tenant's On-Premise requests / events / templates onto its own
    Retail Sampling RequestType / EventType and retires the tenant's
    now-unreferenced on-prem types so they leave its pickers. Never touches
    recap metrics, approval, or other tenants. Logs before/after per row.

    DRY-RUN unless `apply` is truthy. Params: tenant, apply.
    """

    def post(self, request: HttpRequest) -> HttpResponse:
        return _run_dry_run_command(request, "reclassify_onpremise_to_retail", ("tenant",))

    def get(self, request: HttpRequest) -> HttpResponse:
        return self.post(request)


@method_decorator(csrf_exempt, name="dispatch")
class DeleteTenantView(View):
    """GET/POST `/internal/cron/delete-tenant`.

    DESTRUCTIVE. Removes an EMPTY duplicate tenant row and its scaffolding.

    Takes `tenant_id` only — never a name. The failure this cleans up is that a
    name can match two rows, so a name-resolved delete could hit the one with
    the client's recaps on it.

    Refuses if the tenant holds client work, and refuses if any user's only
    membership is this tenant. Dry-run unless `apply` is truthy.

    Params: tenant_id (required), apply, allow_orphan_users.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        raw_id = (
            request.GET.get("tenant_id") or request.POST.get("tenant_id") or ""
        ).strip()
        if not raw_id.isdigit():
            return JsonResponse(
                {"ok": False, "error": "tenant-id-required",
                 "detail": "tenant_id must be an integer id, not a name."},
                status=400,
            )

        kwargs: dict = {"tenant_id": int(raw_id)}
        ap = (request.GET.get("apply") or request.POST.get("apply") or "").lower()
        apply_it = ap in ("1", "true", "yes", "on")
        if apply_it:
            kwargs["apply"] = True
        ao = (
            request.GET.get("allow_orphan_users")
            or request.POST.get("allow_orphan_users")
            or ""
        ).lower()
        if ao in ("1", "true", "yes", "on"):
            kwargs["allow_orphan_users"] = True

        out = io.StringIO()
        try:
            _call_command("delete_tenant", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("delete-tenant cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": apply_it, "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SeedLdProductSeedingRecapTemplateView(View):
    """GET/POST `/internal/cron/seed-ld-product-seeding-recap-template`.

    Builds/reconciles Liquid Death's **Product Seeding** event type +
    ``Liquid Death-Product Seeding`` recap template (Drop-off Locations JSON
    repeater + Total mileage). Fires
    ``seed_ld_product_seeding_recap_template``. DRY-RUN unless apply=true.

    After apply, re-run ``setup-ld-retail-checkin`` so the standing LD- link
    photo buckets are Drop-off Placement only.

    Params: tenant (default "liquid death"), apply.
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        def _param(name: str) -> str | None:
            return request.GET.get(name) or request.POST.get(name)

        apply_raw = (_param("apply") or "").lower()
        kwargs: dict = {
            "tenant": _param("tenant") or "liquid death",
            "apply": apply_raw in ("1", "true", "yes", "on"),
        }

        out = io.StringIO()
        try:
            _call_command(
                "seed_ld_product_seeding_recap_template", stdout=out, **kwargs
            )
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("seed_ld_product_seeding_recap_template cron failed")
            return JsonResponse(
                {
                    "ok": False,
                    "error": "command-failed",
                    "detail": str(exc),
                    "report": out.getvalue(),
                },
                status=500,
            )
        return JsonResponse(
            {"ok": True, "applied": kwargs["apply"], "report": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


@method_decorator(csrf_exempt, name="dispatch")
class SetupLdRetailCheckinView(View):
    """GET/POST `/internal/cron/setup-ld-retail-checkin`.

    Makes Liquid Death's ONE standing check-in link serve Retail Sampling,
    Event Activation, and Product Seeding: mints/keeps the code, makes those
    event types selectable (keeping the retail pin as the fallback for a
    request that names no program), adds Products Sampled to sampling
    templates, refreshes Cases-by-SKU options on Product Seeding, and seeds
    each program's own photo buckets.

    Creates no template — Retail/Event already exist; Product Seeding is
    seeded by ``seed-ld-product-seeding-recap-template``. Idempotent.

    Params: tenant, code, training_url, skip_products, apply (default DRY RUN).
    """

    def _run(self, request: HttpRequest) -> HttpResponse:
        deny = _check_secret(request)
        if deny is not None:
            return deny

        kwargs: dict = {}
        for key in ("tenant", "code", "training_url"):
            val = request.GET.get(key) or request.POST.get(key)
            if val:
                kwargs[key] = str(val)
        for flag in ("apply", "skip_products"):
            raw = (request.GET.get(flag) or request.POST.get(flag) or "").lower()
            if raw in ("1", "true", "yes", "on"):
                kwargs[flag] = True

        out = io.StringIO()
        try:
            _call_command("setup_ld_retail_checkin", stdout=out, **kwargs)
        except Exception as exc:  # noqa: BLE001 — surface to caller
            logger.exception("setup-ld-retail-checkin cron failed")
            return JsonResponse(
                {"ok": False, "error": "command-failed", "detail": str(exc),
                 "log": out.getvalue()},
                status=500,
            )
        return JsonResponse(
            {"ok": True, "apply": bool(kwargs.get("apply")), "log": out.getvalue()}
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)

    def get(self, request: HttpRequest) -> HttpResponse:
        return self._run(request)


