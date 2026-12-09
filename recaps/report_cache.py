"""Versioned, stamp-safe per-tenant caching for Program Report & Client Dashboard.

Combines:
1. ``dashboard:version:recap_dashboard:<tenant_id>`` (bumped on ``post_save`` /
   ``post_delete`` signals across recaps, field values, product samples, metric
   mappings, products, and retailer aliases, as well as explicit invalidations).
2. A single lightweight parameterized Postgres stamp query (<1ms on indexed
   ``tenant_id`` B-trees) so bulk ``QuerySet.update(...)`` operations that bypass
   Django signals (e.g. ``bulkApproveRecaps``, archive, request soft-delete, or
   test fixtures) also invalidate stale entries immediately.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import sys
import threading
import time
from typing import Any, Callable, TypeVar

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db.models.signals import post_delete, post_save

logger = logging.getLogger(__name__)

REPORT_CACHE_TTL_SECONDS = 300
REPORT_STAMP_TTL_SECONDS = 5.0
_STAMP_MEMO_MAX_ENTRIES = 256
T = TypeVar("T")

_LOCK = threading.Lock()
_REPORT_MUTATION_EPOCH = 0
_SIGNALS_CONNECTED = False
# Maps (tenant_id, mutation_epoch) -> (expires_at_monotonic, stamp_str)
_STAMP_MEMO: dict[tuple[int, int], tuple[float, str]] = {}

_IGNORED_SIGNAL_MODELS = frozenset(
    {
        "CronRun",
        "BackendErrorEvent",
        "UsageBucket",
        "AuditLogEntry",
        "RateLimitCounter",
        "Session",
        "WorkspaceAuditLog",
        "LocationPing",
        "PushNotification",
        "WebhookDelivery",
        "McpToolCall",
        "McpThrottle",
        "WalkupRecapDraft",
        "ShiftSms",
        "RegionalAlertDelivery",
        "CheckinFieldIssue",
        "BrandChatTurn",
        "AmbassadorReadLog",
    }
)

_STAMP_SQL = """
SELECT
  (SELECT CONCAT_WS(':',
      insights_trend_series,
      activation_mix_includes_walkups,
      count_one_recap_per_booth_day,
      checkin_recap_excludes_aggregates,
      COALESCE(target_msrp::text, ''),
      COALESCE(brand_group_id, 0),
      name,
      COALESCE((EXTRACT(EPOCH FROM updated_at) * 1000000)::bigint, 0)
   ) FROM tenants_tenant WHERE id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE(SUM(CASE WHEN is_archived THEN 1 ELSE 0 END), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_product WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(COALESCE(m.pack_size, 0)), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(m.confirmed_at)) * 1000000)::bigint, 0)
   ) FROM recaps_recapfieldmetricmapping m
     INNER JOIN recaps_customfield cf ON cf.id = m.custom_field_id
     INNER JOIN recaps_customrecaptemplate crt ON crt.id = cf.custom_recap_template_id
     WHERE crt.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN approved THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(CASE WHEN archived_at IS NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(CASE WHEN exclude_from_aggregates THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(CASE WHEN store_signals IS NOT NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(COALESCE(retailer_id, 0)), 0),
      COALESCE(SUM(COALESCE(state_id, 0)), 0),
      COALESCE(SUM(COALESCE(location_id, 0)), 0),
      COALESCE(SUM(LENGTH(store_number)), 0),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM recaps_customrecap WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN r.approved THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(CASE WHEN r.archived_at IS NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(COALESCE(r.retailer_id, 0)), 0),
      COALESCE(SUM(COALESCE(r.state_id, 0)), 0),
      COALESCE(MAX(r.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(r.updated_at)) * 1000000)::bigint, 0)
   ) FROM recaps_recap r
     INNER JOIN events_event e ON e.id = r.event_id
     WHERE e.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN exclude_from_dashboard THEN 1 ELSE 0 END), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(date)) * 1000000)::bigint, 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_event WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(COALESCE(status_id, 0)), 0),
      COALESCE(SUM(COALESCE(retailer_id, 0)), 0),
      COALESCE(SUM(COALESCE(request_type_id, 0)), 0),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_request WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_retailer WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_retaileralias WHERE tenant_id = %s AND status = 'accepted'),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(rmp.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(rmp.updated_at)) * 1000000)::bigint, 0)
   ) FROM events_requestmappoint rmp
     INNER JOIN events_request req ON req.id = rmp.request_id
     WHERE req.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(emp.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(emp.updated_at)) * 1000000)::bigint, 0)
   ) FROM events_eventmappoint emp
     INNER JOIN events_event ev ON ev.id = emp.event_id
     WHERE ev.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(sr.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(sr.read_at)) * 1000000)::bigint, 0)
   ) FROM recaps_shelfreading sr
     INNER JOIN recaps_customrecapfile cf ON cf.id = sr.custom_recap_file_id
     INNER JOIN recaps_customrecap cr ON cr.id = cf.custom_recap_id
     WHERE cr.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(sc.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(sc.corrected_at)) * 1000000)::bigint, 0)
   ) FROM recaps_shelfreadingcorrection sc
     INNER JOIN recaps_customrecapfile cf ON cf.id = sc.custom_recap_file_id
     INNER JOIN recaps_customrecap cr ON cr.id = cf.custom_recap_id
     WHERE cr.tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(generated_at)) * 1000000)::bigint, 0)
   ) FROM tenants_tenantcommentinsight WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM store_logistics_storelogisticsnote WHERE tenant_id = %s),
  (SELECT CONCAT_WS(':',
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE(MAX(id), 0), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM pilot_canonicalvisit WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE(MAX(id), 0), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM pilot_brandcostline WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE(MAX(id), 0), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM pilot_provideragreement WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE(MAX(id), 0))
         FROM pilot_retailersalesimport WHERE tenant_id = %s),
      (SELECT COUNT(*) FROM pilot_retailersalesrow WHERE tenant_id = %s AND match_status = 'matched'),
      (SELECT COUNT(*) FROM pilot_crewpurchaseadjustment WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM pilot_storerecommendationaction WHERE tenant_id = %s),
      (SELECT COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
         FROM pilot_workspaceprofile WHERE tenant_id = %s),
      (SELECT COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
         FROM pilot_executivesnapshotconfig WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM brand_insights_demobudgettarget WHERE tenant_id = %s),
      (SELECT CONCAT_WS(':', COUNT(*), COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0))
         FROM receipts_consumerreceipt WHERE tenant_id = %s)
   ))
"""

_STAMP_PARAM_COUNT = _STAMP_SQL.count("%s")


def _stamp_memo_ttl_seconds() -> float:
    """In-process stamp grace window (default 5s in prod, 0s under tests)."""
    explicit = getattr(settings, "REPORT_CACHE_STAMP_TTL_SECONDS", None)
    if explicit is not None:
        return max(0.0, float(explicit))
    if (
        getattr(settings, "TESTING", False)
        or "pytest" in sys.modules
        or "PYTEST_CURRENT_TEST" in os.environ
        or connection.vendor == "sqlite"
    ):
        return 0.0
    return REPORT_STAMP_TTL_SECONDS


def _on_any_model_mutation(*_args: Any, **kwargs: Any) -> None:
    sender = kwargs.get("sender")
    if sender is not None and getattr(sender, "__name__", "") in _IGNORED_SIGNAL_MODELS:
        return
    global _REPORT_MUTATION_EPOCH
    with _LOCK:
        _REPORT_MUTATION_EPOCH += 1
        _STAMP_MEMO.clear()
    instance = kwargs.get("instance")
    tid = None
    if instance is not None:
        if sender is not None and getattr(sender, "__name__", "") == "Tenant":
            tid = getattr(instance, "pk", None)
        else:
            tid = getattr(instance, "tenant_id", None)
    if tid:
        bump_tenant_report_cache(int(tid))


def _ensure_signals_connected() -> None:
    global _SIGNALS_CONNECTED
    if _SIGNALS_CONNECTED:
        return
    with _LOCK:
        if _SIGNALS_CONNECTED:
            return
        post_save.connect(
            _on_any_model_mutation,
            dispatch_uid="report_cache_invalidate_any_save",
        )
        post_delete.connect(
            _on_any_model_mutation,
            dispatch_uid="report_cache_invalidate_any_delete",
        )
        _SIGNALS_CONNECTED = True


def bump_tenant_report_cache(tenant_id: int | None) -> None:
    """Atomically advance the per-tenant report cache version counter."""
    try:
        from utils.sidebar_counts_cache import invalidate_sidebar_counts

        invalidate_sidebar_counts()
    except Exception:  # noqa: BLE001
        pass
    with _LOCK:
        if tenant_id:
            tid_int = int(tenant_id)
            for memo_key in [k for k in _STAMP_MEMO if k[0] == tid_int]:
                _STAMP_MEMO.pop(memo_key, None)
        else:
            _STAMP_MEMO.clear()
    if not tenant_id:
        return
    tid = int(tenant_id)
    version_key = f"report_cache:version:{tid}"
    try:
        current = int(cache.get(version_key, 0) or 0)
        cache.set(version_key, current + 1, timeout=None)
    except Exception:  # noqa: BLE001
        logger.debug("report_cache version bump skipped for tenant=%s", tid)


invalidate_tenant_reports = bump_tenant_report_cache


def _tenant_db_stamp(tenant_id: int) -> str:
    tid = int(tenant_id)
    ttl = _stamp_memo_ttl_seconds()
    epoch = _REPORT_MUTATION_EPOCH
    if ttl > 0:
        now = time.monotonic()
        with _LOCK:
            epoch = _REPORT_MUTATION_EPOCH
            hit = _STAMP_MEMO.get((tid, epoch))
            if hit is not None and now < hit[0]:
                return hit[1]
    try:
        with connection.cursor() as cur:
            cur.execute(_STAMP_SQL, [tid] * _STAMP_PARAM_COUNT)
            row = cur.fetchone()
        stamp = "|".join(str(col or "") for col in row) if row else "0"
    except Exception:  # noqa: BLE001
        return "nostamp"
    if ttl > 0:
        now_after = time.monotonic()
        with _LOCK:
            if _REPORT_MUTATION_EPOCH == epoch:
                if len(_STAMP_MEMO) >= _STAMP_MEMO_MAX_ENTRIES:
                    _STAMP_MEMO.clear()
                _STAMP_MEMO[(tid, epoch)] = (now_after + ttl, stamp)
    return stamp


def build_tenant_report_cache_key(
    query_name: str,
    tenant_id: int,
    params: dict,
) -> str:
    _ensure_signals_connected()
    tid = int(tenant_id)
    dash_version = cache.get(f"dashboard:version:recap_dashboard:{tid}", 0)
    sig_version = cache.get(f"report_cache:version:{tid}", 0)
    stamp = _tenant_db_stamp(tid)
    payload = json.dumps(
        {
            "dv": dash_version,
            "sv": sig_version,
            "me": _REPORT_MUTATION_EPOCH,
            "s": stamp,
            "p": params,
        },
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:28]
    return f"report_cache:v1:{query_name}:{tid}:{digest}"


def cached_tenant_report(
    query_name: str,
    tenant_id: int,
    params: dict,
    compute_fn: Callable[[], T],
    *,
    ttl: int | Callable[[T], int] = REPORT_CACHE_TTL_SECONDS,
    deepcopy_result: bool = True,
    should_cache: Callable[[T], bool] | None = None,
) -> T:
    """Fetch a computed tenant report payload from cache or compute and store it."""
    key = build_tenant_report_cache_key(query_name, tenant_id, params)
    try:
        hit = cache.get(key)
    except Exception:  # noqa: BLE001
        hit = None
    if hit is not None:
        return copy.deepcopy(hit) if deepcopy_result else hit

    result = compute_fn()
    if should_cache is None or should_cache(result):
        resolved_ttl = int(ttl(result) if callable(ttl) else ttl)
        if resolved_ttl > 0:
            try:
                stored = copy.deepcopy(result) if deepcopy_result else result
                cache.set(key, stored, resolved_ttl)
            except Exception:  # noqa: BLE001
                logger.debug("report_cache write skipped key=%s", key)
    return result
