"""Recap signals — keep the recap-data sheet export fresh on every save.

When a tenant opts in (Tenant.recap_export_on_submit), a recap save mirrors the
tenant's recap data into its export sheet immediately, instead of waiting for
the nightly cron. Pushed via the queue when one exists; falls back to inline
(Cloud Run has no Redis worker — see project notes). A Sheets failure never
breaks the recap save.
"""
from __future__ import annotations

import logging

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from events.models import Product, RetailerAlias
from recaps.models import (
    ConsumerEngagements,
    ConsumerFeedback,
    CustomFieldValue,
    CustomRecap,
    CustomRecapProductSample,
    ProductSamples,
    Recap,
    RecapFieldMetricMapping,
)
from recaps.report_cache import bump_tenant_report_cache
from utils.outbound import block_if_suppressed
from utils.queues import Queues

logger = logging.getLogger(__name__)

queues: Queues = Queues()


@receiver(post_save, sender=CustomRecap)
def mirror_recap_export_on_save(sender, instance: CustomRecap, **kwargs):
    tenant = getattr(instance, "tenant", None)
    if tenant is None or not getattr(tenant, "recap_export_on_submit", False):
        return
    if block_if_suppressed("recap sheet export", instance.id):
        return
    try:
        from recaps.recap_sheet_export import refresh_recap_export

        try:
            queues.default.add(refresh_recap_export, tenant)
        except Exception:
            try:
                refresh_recap_export(tenant)
            except Exception as exc:
                logger.warning(
                    "recap export inline failed for tenant=%s: %s",
                    getattr(tenant, "id", None),
                    exc,
                )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(
            "recap export signal failed for tenant=%s: %s",
            getattr(tenant, "id", None),
            exc,
        )


def _resolve_signal_tenant_id(instance) -> int | None:
    tid = getattr(instance, "tenant_id", None)
    if tid:
        return int(tid)
    fields_cache = getattr(getattr(instance, "_state", None), "fields_cache", {}) or {}
    custom_recap = fields_cache.get("custom_recap")
    if custom_recap is not None and getattr(custom_recap, "tenant_id", None):
        return int(custom_recap.tenant_id)
    custom_recap_id = getattr(instance, "custom_recap_id", None)
    if custom_recap_id:
        found = CustomRecap.objects.filter(id=custom_recap_id).values_list("tenant_id", flat=True).first()
        return int(found) if found else None

    recap = fields_cache.get("recap")
    if recap is not None:
        recap_cache = getattr(getattr(recap, "_state", None), "fields_cache", {}) or {}
        ev = recap_cache.get("event")
        if ev is not None and getattr(ev, "tenant_id", None):
            return int(ev.tenant_id)
    recap_id = getattr(instance, "recap_id", None)
    if recap_id:
        found = Recap.objects.filter(id=recap_id).values_list("event__tenant_id", flat=True).first()
        return int(found) if found else None

    ev = fields_cache.get("event")
    if ev is not None and getattr(ev, "tenant_id", None):
        return int(ev.tenant_id)
    event_id = getattr(instance, "event_id", None)
    if event_id:
        from events.models import Event

        found = Event.objects.filter(id=event_id).values_list("tenant_id", flat=True).first()
        return int(found) if found else None

    cf = fields_cache.get("custom_field")
    if cf is not None:
        cf_cache = getattr(getattr(cf, "_state", None), "fields_cache", {}) or {}
        tpl = cf_cache.get("custom_recap_template")
        if tpl is not None and getattr(tpl, "tenant_id", None):
            return int(tpl.tenant_id)
    cf_id = getattr(instance, "custom_field_id", None)
    if cf_id:
        from recaps.models import CustomField

        found = CustomField.objects.filter(id=cf_id).values_list("custom_recap_template__tenant_id", flat=True).first()
        return int(found) if found else None
    return None


@receiver(
    [post_save, post_delete],
    sender=CustomRecap,
)
@receiver(
    [post_save, post_delete],
    sender=Recap,
)
@receiver(
    [post_save, post_delete],
    sender=CustomFieldValue,
)
@receiver(
    [post_save, post_delete],
    sender=CustomRecapProductSample,
)
@receiver(
    [post_save, post_delete],
    sender=ProductSamples,
)
@receiver(
    [post_save, post_delete],
    sender=ConsumerEngagements,
)
@receiver(
    [post_save, post_delete],
    sender=ConsumerFeedback,
)
@receiver(
    [post_save, post_delete],
    sender=RecapFieldMetricMapping,
)
@receiver(
    [post_save, post_delete],
    sender=Product,
)
@receiver(
    [post_save, post_delete],
    sender=RetailerAlias,
)
def invalidate_report_cache_on_change(sender, instance, **kwargs):
    tid = _resolve_signal_tenant_id(instance)
    if tid:
        bump_tenant_report_cache(tid)
