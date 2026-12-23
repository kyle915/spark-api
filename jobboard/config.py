"""Which brands run a public BA job board, and who hears about bookings.

Torch has a bespoke config in ``JOB_BOARD_BY_SLUG``. Any other brand can be
enabled without migrations via ``set_tenant_job_board_enabled`` (GraphQL
``enableJobBoard`` or ``setup_job_board``), storing its opt-in state and
optional overrides in ``WorkspaceAuditLog(category="jobboard_config")``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from utils.stored_links import BRAND_HELP_FOLDERS, healed_link

logger = logging.getLogger(__name__)

JOB_BOARD_CONFIG_CATEGORY = "jobboard_config"
DEFAULT_INTERNAL_EMAILS: tuple[str, ...] = (
    "events@igniteproductions.co",
    "staffing@igniteproductions.co",
)


@dataclass(frozen=True)
class JobBoardConfig:
    brand_label: str
    internal_emails: tuple[str, ...]
    slug: str = ""
    checkin_code: str = ""
    training_url: str = ""
    tagline: str = ""
    default_hourly_rate: Decimal | None = None


TORCH_JOB_BOARD = JobBoardConfig(
    brand_label="Torch THC",
    internal_emails=(
        "events@igniteproductions.co",
        "nevena@igniteproductions.co",
        "kyle@igniteproductions.co",
    ),
    slug="torch-thc",
)

JOB_BOARD_BY_SLUG: dict[str, JobBoardConfig] = {
    "torch": TORCH_JOB_BOARD,
    "torch-thc": TORCH_JOB_BOARD,
    "keee-torch-thc": TORCH_JOB_BOARD,
}


def _parse_optional_rate(raw: Any) -> Decimal | None:
    if raw is None or raw == "":
        return None
    try:
        dec = Decimal(str(raw).strip().replace("$", ""))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return dec.quantize(Decimal("0.01"))


def _clean_emails(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        items = [part.strip() for part in raw.replace(";", ",").split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw]
    else:
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for addr in items:
        low = addr.lower()
        if addr and "@" in addr and low not in seen:
            seen.add(low)
            out.append(addr)
    return tuple(out)


def _resolve_training_url(tenant) -> str:
    if tenant is None:
        return ""
    try:
        from events.event_confirmations import training_url_for

        return (training_url_for(tenant) or "").strip()
    except Exception:  # noqa: BLE001 — fail open in lightweight/mock contexts
        return (getattr(tenant, "checkin_training_url", None) or "").strip()


def build_generic_job_board_config(
    tenant, *, metadata: dict[str, Any] | None = None
) -> JobBoardConfig:
    """Dynamically construct a JobBoardConfig from any Tenant + BrandKit."""
    meta = metadata if isinstance(metadata, dict) else {}
    slug = (
        getattr(tenant, "slug", None)
        or getattr(tenant, "request_url_name", None)
        or ""
    ).strip()
    brand_label = (
        str(meta.get("brand_label") or meta.get("brandLabel") or "").strip()
        or (getattr(tenant, "name", None) or "").strip()
        or slug
        or "Brand"
    )
    internal_emails = (
        _clean_emails(meta.get("internal_emails") or meta.get("internalEmails"))
        or DEFAULT_INTERNAL_EMAILS
    )
    checkin_code = (getattr(tenant, "checkin_code", None) or "").strip()
    training_url = (
        healed_link(
            str(meta.get("training_url") or meta.get("trainingUrl") or "").strip(),
            BRAND_HELP_FOLDERS,
        )
        or _resolve_training_url(tenant)
    )
    tagline = (
        str(meta.get("tagline") or "").strip()
        or f"Pick up upcoming {brand_label} brand ambassador shifts with Ignite."
    )
    default_hourly_rate = _parse_optional_rate(
        meta.get("default_hourly_rate")
        if meta.get("default_hourly_rate") is not None
        else meta.get("defaultHourlyRate")
    )
    if default_hourly_rate is None:
        default_hourly_rate = _parse_optional_rate(
            getattr(tenant, "default_hourly_rate", None)
        )
    return JobBoardConfig(
        brand_label=brand_label,
        internal_emails=internal_emails,
        slug=slug,
        checkin_code=checkin_code,
        training_url=training_url,
        tagline=tagline,
        default_hourly_rate=default_hourly_rate,
    )


def tenant_job_board_opt_in_queryset(tenant_id: int):
    from pilot.models import WorkspaceAuditLog

    return WorkspaceAuditLog.objects.filter(
        tenant_id=tenant_id,
        category=JOB_BOARD_CONFIG_CATEGORY,
    ).order_by("-created_at", "-id")


def tenant_job_board_opt_in(tenant) -> dict[str, Any] | None:
    """Return opt-in metadata dict when a non-hardcoded brand enabled its board."""
    tenant_id = getattr(tenant, "id", None) or getattr(tenant, "pk", None)
    if not isinstance(tenant_id, int) or tenant_id <= 0:
        return None
    try:
        row = (
            tenant_job_board_opt_in_queryset(tenant_id)
            .values_list("action", "metadata")
            .first()
        )
    except Exception:  # noqa: BLE001 — fail closed if audit table unavailable
        return None
    if row is None:
        return None
    action, metadata = row
    if str(action or "").lower() != "enabled":
        return None
    return dict(metadata) if isinstance(metadata, dict) else {}


def set_tenant_job_board_enabled(
    tenant,
    *,
    enabled: bool = True,
    actor=None,
    brand_label: str | None = None,
    internal_emails: list[str] | tuple[str, ...] | None = None,
    tagline: str | None = None,
    default_hourly_rate: Decimal | float | str | None = None,
) -> JobBoardConfig | None:
    """Enable or disable a brand's public BA job board without DB migrations."""
    from pilot.models import WorkspaceAuditLog

    existing = tenant_job_board_opt_in(tenant) or {}
    meta: dict[str, Any] = dict(existing)
    if brand_label is not None:
        clean_label = str(brand_label).strip()[:120]
        if clean_label:
            meta["brand_label"] = clean_label
        else:
            meta.pop("brand_label", None)
    if internal_emails is not None:
        cleaned = list(_clean_emails(internal_emails))
        if cleaned:
            meta["internal_emails"] = cleaned
        else:
            meta.pop("internal_emails", None)
    if tagline is not None:
        clean_tagline = str(tagline).strip()[:240]
        if clean_tagline:
            meta["tagline"] = clean_tagline
        else:
            meta.pop("tagline", None)
    if default_hourly_rate is not None:
        parsed_rate = _parse_optional_rate(default_hourly_rate)
        if parsed_rate is not None:
            meta["default_hourly_rate"] = str(parsed_rate)
        else:
            meta.pop("default_hourly_rate", None)

    action = "enabled" if enabled else "disabled"
    WorkspaceAuditLog.objects.create(
        tenant=tenant,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        category=JOB_BOARD_CONFIG_CATEGORY,
        action=action,
        target_type="JobBoard",
        target_id=str(tenant.id),
        summary=(
            f"{'Enabled' if enabled else 'Disabled'} public BA job board for "
            f"{getattr(tenant, 'name', None) or tenant.id}"
        )[:500],
        metadata=meta,
    )
    if not enabled:
        return None
    return job_board_config_for(tenant)


def job_board_config_for(
    tenant, *, allow_generic: bool = False
) -> JobBoardConfig | None:
    if tenant is None:
        return None
    slug = (getattr(tenant, "slug", None) or "").strip().lower()
    if slug in JOB_BOARD_BY_SLUG:
        return JOB_BOARD_BY_SLUG[slug]
    url_name = (getattr(tenant, "request_url_name", None) or "").strip().lower()
    if url_name in JOB_BOARD_BY_SLUG:
        return JOB_BOARD_BY_SLUG[url_name]
    if allow_generic:
        return build_generic_job_board_config(tenant)
    opt_in = tenant_job_board_opt_in(tenant)
    if opt_in is not None:
        return build_generic_job_board_config(tenant, metadata=opt_in)
    return None
