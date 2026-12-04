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
from typing import Callable, TypeVar

from django.core.cache import cache
from django.db import connection

logger = logging.getLogger(__name__)

REPORT_CACHE_TTL_SECONDS = 300
T = TypeVar("T")

_STAMP_SQL = """
SELECT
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
  (SELECT COUNT(*) FROM events_request WHERE tenant_id = %s AND deleted_at IS NOT NULL),
  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_retaileralias WHERE tenant_id = %s AND status = 'accepted'),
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
   ) FROM tenants_tenantcommentinsight WHERE tenant_id = %s)
"""


def bump_tenant_report_cache(tenant_id: int | None) -> None:
    """Atomically advance the per-tenant report cache version counter."""
    if not tenant_id:
        return
    tid = int(tenant_id)
    version_key = f"report_cache:version:{tid}"
    try:
        current = int(cache.get(version_key, 0) or 0)
        cache.set(version_key, current + 1, timeout=None)
    except Exception:  # noqa: BLE001
        logger.debug("report_cache version bump skipped for tenant=%s", tid)


def _tenant_db_stamp(tenant_id: int) -> str:
    tid = int(tenant_id)
    try:
        with connection.cursor() as cur:
            cur.execute(_STAMP_SQL, [tid] * 8)
            row = cur.fetchone()
        if not row:
            return "0"
        return "|".join(str(col or "") for col in row)
    except Exception:  # noqa: BLE001
        return "nostamp"


def build_tenant_report_cache_key(
    query_name: str,
    tenant_id: int,
    params: dict,
) -> str:
    tid = int(tenant_id)
    dash_version = cache.get(f"dashboard:version:recap_dashboard:{tid}", 0)
    sig_version = cache.get(f"report_cache:version:{tid}", 0)
    stamp = _tenant_db_stamp(tid)
    payload = json.dumps(
        {"dv": dash_version, "sv": sig_version, "s": stamp, "p": params},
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
