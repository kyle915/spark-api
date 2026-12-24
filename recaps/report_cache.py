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
# How long a request waits, once, for another one that is already working out the
# same answer. After that it does its own.
CALCULATION_WAIT_SECONDS = 2.5
# Whoever waits holds one of the few threads that every request on this server
# shares, so only this many wait for the same answer. The rest do their own.
MOST_WAITING = 2
_STAMP_MEMO_MAX_ENTRIES = 256
T = TypeVar("T")

_LOCK = threading.Lock()


class _Calculation:
    """An answer that is being worked out while others may wait for it."""

    __slots__ = ("at_work", "done", "waiting")

    def __init__(self) -> None:
        self.at_work: set[int] = set()  # the threads working it out
        self.done = threading.Event()
        self.waiting = 0


_CALCULATIONS: dict[str, _Calculation] = {}
_CALCULATIONS_LOCK = threading.Lock()
_REPORT_MUTATION_EPOCH = 0
_TENANT_MUTATION_EPOCH: dict[int, int] = {}
_SIGNALS_CONNECTED = False
# Maps (tenant_id, domain) -> (expires_at_monotonic, (global_epoch, tenant_epoch), stamp_str)
_STAMP_MEMO: dict[tuple[int, str], tuple[float, tuple[int, int], str]] = {}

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

# Explicit allowlist of models whose writes can change tenant reports, KPIs,
# Account Map, SKU Scorecard, Shelf Voice, POS/Finance, or Brand Insights.
# High-churn / unrelated models (User.last_login, RefreshToken, Session,
# PushNotification, AuditLogEntry, AbuseAuditEvent, etc.) are completely
# ignored and never touch report caches or stamp memos.
_REPORT_RELEVANT_MODELS = frozenset(
    {
        # Tenant & goals / snapshots
        "Tenant",
        "TenantGoal",
        "TenantCommentInsight",
        "TenantInsightSnapshot",
        "TenantSentimentSnapshot",
        "TenantWeeklyNarration",
        "TenantWeeklySummary",
        "TenantProgramBrief",
        "TenantFeedbackThemes",
        "BrandGroup",
        "BrandGroupAccess",
        "Goal",
        # Events, requests, retailers, products, plans
        "Event",
        "EventType",
        "EventStatus",
        "EventMapPoint",
        "Request",
        "RequestType",
        "RequestStatus",
        "RequestDetail",
        "RequestProduct",
        "RequestCoBrand",
        "RequestMapPoint",
        "Retailer",
        "RetailerAlias",
        "Product",
        "ProductType",
        "ActivationPlan",
        "AccountListEntry",
        "FieldMarketingEvent",
        "State",
        "Location",
        # Recaps & custom recaps & readings / tags
        "Recap",
        "RecapFile",
        "ConsumerEngagements",
        "ProductSamples",
        "SalesPerformance",
        "ConsumerFeedback",
        "AccountFeedback",
        "CustomRecapTemplate",
        "CustomRecap",
        "CustomField",
        "CustomRecapSalePerformance",
        "CustomRecapProductSample",
        "CustomFieldValue",
        "CustomRecapFile",
        "RecapQualitySnapshot",
        "RecapAiReview",
        "PlanRecapLink",
        "RecapMetricEdit",
        "ReceiptReading",
        "RecapFlag",
        "RecapFieldMetricMapping",
        "RecapPhotoScore",
        "RecapPhotoStaffPick",
        "ShelfReading",
        "ShelfReadingCorrection",
        "RecapPhotoTag",
        "PhotoTag",
        "RecapMentionTag",
        "MentionThemeVocabulary",
        # Store logistics
        "StoreLogisticsNote",
        # Pilot / POS / finance
        "WorkspaceProfile",
        "CanonicalVisit",
        "ProviderAssignment",
        "ProductAlias",
        "ProviderSourceInclusionRule",
        "VisitSubmissionSource",
        "ProviderAgreement",
        "SharedCostSource",
        "BrandCostLine",
        "CostEvidenceLink",
        "FinanceException",
        "RetailerSalesImport",
        "RetailerSalesRow",
        "CrewPurchaseAdjustment",
        "StoreRecommendationAction",
        "ExecutiveSnapshotConfig",
        # Brand insights, receipts, billing, BA activity
        "BrandInsight",
        "DemoBudgetTarget",
        "PhotoWallPin",
        "AttentionDismissal",
        "ConsumerReceipt",
        "ReceiptCampaign",
        "Invoice",
        "InvoiceLineItem",
        "AmbassadorEvent",
        "AmbassadorJob",
        "Rate",
        "AmbassadorRating",
        "Attendance",
        "SamplingStop",
        "ClockSession",
        # Sample inventory & demo kit custody
        "StorageStockItem",
        "InventoryMovement",
        "DemoKitCustody",
        "AmbassadorSampleKit",
    }
)

_STAMP_EXPR_TENANT = """  (SELECT CONCAT_WS(':',
      insights_trend_series,
      activation_mix_includes_walkups,
      count_one_recap_per_booth_day,
      checkin_recap_excludes_aggregates,
      COALESCE(target_msrp::text, ''),
      COALESCE(brand_group_id, 0),
      name,
      COALESCE((EXTRACT(EPOCH FROM updated_at) * 1000000)::bigint, 0)
   ) FROM tenants_tenant WHERE id = %s)"""

_STAMP_EXPR_PRODUCT = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE(SUM(CASE WHEN is_archived THEN 1 ELSE 0 END), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_product WHERE tenant_id = %s)"""

_STAMP_EXPR_METRIC_MAPPING = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(COALESCE(m.pack_size, 0)), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(m.confirmed_at)) * 1000000)::bigint, 0)
   ) FROM recaps_recapfieldmetricmapping m
     INNER JOIN recaps_customfield cf ON cf.id = m.custom_field_id
     INNER JOIN recaps_customrecaptemplate crt ON crt.id = cf.custom_recap_template_id
     WHERE crt.tenant_id = %s)"""

_STAMP_EXPR_CUSTOM_RECAP = """  (SELECT CONCAT_WS(':',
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
   ) FROM recaps_customrecap WHERE tenant_id = %s)"""

_STAMP_EXPR_RECAP = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN r.approved THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(CASE WHEN r.archived_at IS NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(COALESCE(r.retailer_id, 0)), 0),
      COALESCE(SUM(COALESCE(r.state_id, 0)), 0),
      COALESCE(MAX(r.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(r.updated_at)) * 1000000)::bigint, 0)
   ) FROM recaps_recap r
     INNER JOIN events_event e ON e.id = r.event_id
     WHERE e.tenant_id = %s)"""

_STAMP_EXPR_EVENT = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN exclude_from_dashboard THEN 1 ELSE 0 END), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(date)) * 1000000)::bigint, 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_event WHERE tenant_id = %s)"""

_STAMP_EXPR_REQUEST = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0),
      COALESCE(SUM(COALESCE(status_id, 0)), 0),
      COALESCE(SUM(COALESCE(retailer_id, 0)), 0),
      COALESCE(SUM(COALESCE(request_type_id, 0)), 0),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_request WHERE tenant_id = %s)"""

_STAMP_EXPR_RETAILER = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_retailer WHERE tenant_id = %s)"""

_STAMP_EXPR_RETAILER_ALIAS = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM events_retaileralias WHERE tenant_id = %s AND status = 'accepted')"""

_STAMP_EXPR_REQUEST_MAP_POINT = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(rmp.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(rmp.updated_at)) * 1000000)::bigint, 0)
   ) FROM events_requestmappoint rmp
     INNER JOIN events_request req ON req.id = rmp.request_id
     WHERE req.tenant_id = %s)"""

_STAMP_EXPR_EVENT_MAP_POINT = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(emp.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(emp.updated_at)) * 1000000)::bigint, 0)
   ) FROM events_eventmappoint emp
     INNER JOIN events_event ev ON ev.id = emp.event_id
     WHERE ev.tenant_id = %s)"""

_STAMP_EXPR_SHELF_READING = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(sr.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(sr.read_at)) * 1000000)::bigint, 0)
   ) FROM recaps_shelfreading sr
     INNER JOIN recaps_customrecapfile cf ON cf.id = sr.custom_recap_file_id
     INNER JOIN recaps_customrecap cr ON cr.id = cf.custom_recap_id
     WHERE cr.tenant_id = %s)"""

_STAMP_EXPR_SHELF_CORRECTION = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(sc.id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(sc.corrected_at)) * 1000000)::bigint, 0)
   ) FROM recaps_shelfreadingcorrection sc
     INNER JOIN recaps_customrecapfile cf ON cf.id = sc.custom_recap_file_id
     INNER JOIN recaps_customrecap cr ON cr.id = cf.custom_recap_id
     WHERE cr.tenant_id = %s)"""

_STAMP_EXPR_COMMENT_INSIGHT = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(generated_at)) * 1000000)::bigint, 0)
   ) FROM tenants_tenantcommentinsight WHERE tenant_id = %s)"""

_STAMP_EXPR_LOGISTICS_NOTE = """  (SELECT CONCAT_WS(':',
      COUNT(*),
      COALESCE(MAX(id), 0),
      COALESCE((EXTRACT(EPOCH FROM MAX(updated_at)) * 1000000)::bigint, 0)
   ) FROM store_logistics_storelogisticsnote WHERE tenant_id = %s)"""

_STAMP_EXPR_PILOT_AND_RECEIPTS = """  (SELECT CONCAT_WS(':',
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
   ))"""

_EVENTS_REQUESTS_STAMP_EXPRS = (
    _STAMP_EXPR_TENANT,
    _STAMP_EXPR_EVENT,
    _STAMP_EXPR_REQUEST,
    _STAMP_EXPR_RETAILER,
    _STAMP_EXPR_RETAILER_ALIAS,
    _STAMP_EXPR_REQUEST_MAP_POINT,
    _STAMP_EXPR_EVENT_MAP_POINT,
)

_PILOT_POS_STAMP_EXPRS = (
    _STAMP_EXPR_TENANT,
    _STAMP_EXPR_PRODUCT,
    _STAMP_EXPR_EVENT,
    _STAMP_EXPR_CUSTOM_RECAP,
    _STAMP_EXPR_RECAP,
    _STAMP_EXPR_REQUEST,
    _STAMP_EXPR_RETAILER,
    _STAMP_EXPR_RETAILER_ALIAS,
    _STAMP_EXPR_PILOT_AND_RECEIPTS,
)

_CORE_RECAP_STAMP_EXPRS = (
    _STAMP_EXPR_TENANT,
    _STAMP_EXPR_PRODUCT,
    _STAMP_EXPR_METRIC_MAPPING,
    _STAMP_EXPR_CUSTOM_RECAP,
    _STAMP_EXPR_RECAP,
    _STAMP_EXPR_EVENT,
    _STAMP_EXPR_REQUEST,
    _STAMP_EXPR_RETAILER,
    _STAMP_EXPR_RETAILER_ALIAS,
    _STAMP_EXPR_COMMENT_INSIGHT,
)

_SHELF_READINGS_STAMP_EXPRS = (
    *_CORE_RECAP_STAMP_EXPRS,
    _STAMP_EXPR_SHELF_READING,
    _STAMP_EXPR_SHELF_CORRECTION,
    _STAMP_EXPR_LOGISTICS_NOTE,
)

_ALL_STAMP_EXPRS = (
    _STAMP_EXPR_TENANT,
    _STAMP_EXPR_PRODUCT,
    _STAMP_EXPR_METRIC_MAPPING,
    _STAMP_EXPR_CUSTOM_RECAP,
    _STAMP_EXPR_RECAP,
    _STAMP_EXPR_EVENT,
    _STAMP_EXPR_REQUEST,
    _STAMP_EXPR_RETAILER,
    _STAMP_EXPR_RETAILER_ALIAS,
    _STAMP_EXPR_REQUEST_MAP_POINT,
    _STAMP_EXPR_EVENT_MAP_POINT,
    _STAMP_EXPR_SHELF_READING,
    _STAMP_EXPR_SHELF_CORRECTION,
    _STAMP_EXPR_COMMENT_INSIGHT,
    _STAMP_EXPR_LOGISTICS_NOTE,
    _STAMP_EXPR_PILOT_AND_RECEIPTS,
)

_STAMP_SQL_BY_DOMAIN: dict[str, str] = {
    "events_requests": "SELECT\n" + ",\n".join(_EVENTS_REQUESTS_STAMP_EXPRS) + "\n",
    "pilot_pos": "SELECT\n" + ",\n".join(_PILOT_POS_STAMP_EXPRS) + "\n",
    "core_recaps": "SELECT\n" + ",\n".join(_CORE_RECAP_STAMP_EXPRS) + "\n",
    "shelf_readings": "SELECT\n" + ",\n".join(_SHELF_READINGS_STAMP_EXPRS) + "\n",
    "all": "SELECT\n" + ",\n".join(_ALL_STAMP_EXPRS) + "\n",
}

_STAMP_PARAM_COUNT_BY_DOMAIN: dict[str, int] = {
    dom: sql.count("%s") for dom, sql in _STAMP_SQL_BY_DOMAIN.items()
}

_STAMP_SQL = _STAMP_SQL_BY_DOMAIN["all"]
_STAMP_PARAM_COUNT = _STAMP_PARAM_COUNT_BY_DOMAIN["all"]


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


def _cached_rel(obj: Any, attr: str) -> Any:
    """Return an already-loaded FK object without issuing a DB query."""
    if obj is None:
        return None
    state = getattr(obj, "_state", None)
    if state is not None:
        fields_cache = getattr(state, "fields_cache", None)
        return fields_cache.get(attr) if fields_cache else None
    return getattr(obj, attr, None)


def _resolve_instance_tenant_id(sender: Any, instance: Any) -> int | None:
    """Best-effort zero-query ``tenant_id`` extraction from a model instance."""
    if instance is None:
        return None
    sender_name = (
        getattr(sender, "__name__", "")
        if sender is not None
        else type(instance).__name__
    )
    if sender_name == "Tenant":
        pk = getattr(instance, "pk", None) or getattr(instance, "id", None)
        return int(pk) if pk else None

    tid = getattr(instance, "tenant_id", None)
    if tid:
        return int(tid)

    tenant = _cached_rel(instance, "tenant")
    if tenant is not None:
        pk = getattr(tenant, "pk", None) or getattr(tenant, "id", None)
        if pk:
            return int(pk)

    for rel_name in (
        "custom_recap",
        "event",
        "request",
        "custom_recap_template",
        "retailer",
        "product",
        "invoice",
        "campaign",
        "sales_import",
        "cost_line",
        "exception",
        "stock_item",
        "kit",
        "plan",
    ):
        parent = _cached_rel(instance, rel_name)
        if parent is not None:
            parent_tid = getattr(parent, "tenant_id", None)
            if parent_tid:
                try:
                    return int(parent_tid)
                except (TypeError, ValueError):
                    pass
            parent_tenant = _cached_rel(parent, "tenant")
            if parent_tenant is not None:
                pk = getattr(parent_tenant, "pk", None) or getattr(
                    parent_tenant, "id", None
                )
                if pk:
                    try:
                        return int(pk)
                    except (TypeError, ValueError):
                        pass

    # 2-hop cached relations (zero DB queries — only inspects loaded fields_cache).
    recap = _cached_rel(instance, "recap")
    if recap is not None:
        ev = _cached_rel(recap, "event")
        if ev is not None and getattr(ev, "tenant_id", None):
            return int(ev.tenant_id)

    recap_file = _cached_rel(instance, "custom_recap_file")
    if recap_file is not None:
        cr = _cached_rel(recap_file, "custom_recap")
        if cr is not None and getattr(cr, "tenant_id", None):
            return int(cr.tenant_id)

    custom_field = _cached_rel(instance, "custom_field")
    if custom_field is not None:
        tpl = _cached_rel(custom_field, "custom_recap_template")
        if tpl is not None and getattr(tpl, "tenant_id", None):
            return int(tpl.tenant_id)

    return None


def _bump_tenant_cache_version(tid: int) -> None:
    version_key = f"report_cache:version:{tid}"
    try:
        current = int(cache.get(version_key, 0) or 0)
        cache.set(version_key, current + 1, timeout=None)
    except Exception:  # noqa: BLE001
        logger.debug("report_cache version bump skipped for tenant=%s", tid)


def _pop_tenant_stamp_memo_locked(tid: int) -> None:
    """Drop all domain memo entries for ``tid`` while holding ``_LOCK``."""
    to_remove = [
        key
        for key in _STAMP_MEMO
        if (key[0] if isinstance(key, tuple) else key) == tid
    ]
    for key in to_remove:
        _STAMP_MEMO.pop(key, None)


def _on_any_model_mutation(*_args: Any, **kwargs: Any) -> None:
    sender = kwargs.get("sender")
    if sender is not None:
        sender_name = getattr(sender, "__name__", "")
        if (
            sender_name in _IGNORED_SIGNAL_MODELS
            or sender_name not in _REPORT_RELEVANT_MODELS
        ):
            return

    tid = _resolve_instance_tenant_id(sender, kwargs.get("instance"))
    global _REPORT_MUTATION_EPOCH
    if tid is not None:
        with _LOCK:
            _TENANT_MUTATION_EPOCH[tid] = _TENANT_MUTATION_EPOCH.get(tid, 0) + 1
            _pop_tenant_stamp_memo_locked(tid)
        _bump_tenant_cache_version(tid)
    else:
        with _LOCK:
            _REPORT_MUTATION_EPOCH += 1
            _STAMP_MEMO.clear()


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

        invalidate_sidebar_counts(tenant_id=tenant_id)
    except Exception:  # noqa: BLE001
        pass
    global _REPORT_MUTATION_EPOCH
    with _LOCK:
        if tenant_id:
            tid_int = int(tenant_id)
            _TENANT_MUTATION_EPOCH[tid_int] = (
                _TENANT_MUTATION_EPOCH.get(tid_int, 0) + 1
            )
            _pop_tenant_stamp_memo_locked(tid_int)
        else:
            _REPORT_MUTATION_EPOCH += 1
            _STAMP_MEMO.clear()
    if not tenant_id:
        return
    _bump_tenant_cache_version(int(tenant_id))


invalidate_tenant_reports = bump_tenant_report_cache


def _tenant_db_stamp(tenant_id: int, domain: str = "all") -> str:
    tid = int(tenant_id)
    dom = domain if domain in _STAMP_SQL_BY_DOMAIN else "all"
    memo_key = (tid, dom)
    ttl = _stamp_memo_ttl_seconds()
    with _LOCK:
        epoch = (_REPORT_MUTATION_EPOCH, _TENANT_MUTATION_EPOCH.get(tid, 0))
        if ttl > 0:
            now = time.monotonic()
            hit = _STAMP_MEMO.get(memo_key)
            if hit is not None and hit[1] == epoch and now < hit[0]:
                return hit[2]
    stamp_sql = _STAMP_SQL_BY_DOMAIN[dom]
    param_count = _STAMP_PARAM_COUNT_BY_DOMAIN[dom]
    try:
        with connection.cursor() as cur:
            cur.execute(stamp_sql, [tid] * param_count)
            row = cur.fetchone()
        stamp = "|".join(str(col or "") for col in row) if row else "0"
    except Exception:  # noqa: BLE001
        return "nostamp"
    if ttl > 0:
        now_after = time.monotonic()
        with _LOCK:
            current_epoch = (
                _REPORT_MUTATION_EPOCH,
                _TENANT_MUTATION_EPOCH.get(tid, 0),
            )
            if current_epoch == epoch:
                if len(_STAMP_MEMO) >= _STAMP_MEMO_MAX_ENTRIES:
                    _STAMP_MEMO.clear()
                _STAMP_MEMO[memo_key] = (now_after + ttl, epoch, stamp)
    return stamp


def tenant_data_stamp(tenant_id: int, *, domain: str = "all") -> str:
    """Return a version + DB mutation stamp for ``tenant_id`` scoped to ``domain``.

    Combines the tenant's signal/dashboard cache versions with
    :func:`_tenant_db_stamp` (falling back to in-process mutation epochs when
    DB stamp SQL is unavailable, e.g. SQLite unit tests).
    """
    _ensure_signals_connected()
    tid = int(tenant_id)
    dom = domain if domain in _STAMP_SQL_BY_DOMAIN else "all"
    dash_version = cache.get(f"dashboard:version:recap_dashboard:{tid}", 0)
    sig_version = cache.get(f"report_cache:version:{tid}", 0)
    db_stamp = _tenant_db_stamp(tid, domain=dom)
    if db_stamp == "nostamp":
        te = _TENANT_MUTATION_EPOCH.get(tid, 0)
        ge = _REPORT_MUTATION_EPOCH
        return f"{dom}:{dash_version}:{sig_version}:nostamp:{te}:{ge}"
    return f"{dom}:{dash_version}:{sig_version}:{db_stamp}"


def build_tenant_report_cache_key(
    query_name: str,
    tenant_id: int,
    params: dict,
    *,
    domain: str = "all",
) -> str:
    _ensure_signals_connected()
    tid = int(tenant_id)
    dom = domain if domain in _STAMP_SQL_BY_DOMAIN else "all"
    dash_version = cache.get(f"dashboard:version:recap_dashboard:{tid}", 0)
    sig_version = cache.get(f"report_cache:version:{tid}", 0)
    stamp = _tenant_db_stamp(tid, domain=dom)
    payload_dict: dict[str, Any] = {
        "dv": dash_version,
        "sv": sig_version,
        "s": stamp,
        "p": params,
    }
    if dom != "all":
        payload_dict["d"] = dom
    if stamp == "nostamp":
        # Fallback only when DB stamp SQL is unavailable (e.g., SQLite tests):
        # scoped to this tenant's epoch + global fallback epoch, never shared
        # across unrelated tenants.
        payload_dict["te"] = _TENANT_MUTATION_EPOCH.get(tid, 0)
        payload_dict["ge"] = _REPORT_MUTATION_EPOCH
    payload = json.dumps(
        payload_dict,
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
    domain: str = "all",
    share: bool = True,
) -> T:
    """Fetch a computed tenant report payload from cache or compute and store it.

    Requests that ask for the same answer at the same moment wait for the one
    that is already working it out. The key holds the brand, the parameters
    and the stamp of the stored data, so what they are given is what they
    would have worked out themselves. ``share=False`` is for reports that wait
    on the AI service: those take longer than anyone would wait.
    """
    key = build_tenant_report_cache_key(query_name, tenant_id, params, domain=domain)

    def held() -> T | None:
        try:
            hit = cache.get(key)
        except Exception:  # noqa: BLE001
            return None
        return copy.deepcopy(hit) if deepcopy_result and hit is not None else hit

    hit = held()
    if hit is not None:
        return hit

    me = threading.get_ident()
    mine: _Calculation | None = None
    for waited in (False, True) if share else ():
        with _CALCULATIONS_LOCK:
            running = _CALCULATIONS.setdefault(key, _Calculation())
            at_work = running.at_work
            if me in at_work:
                break
            if waited or not at_work or running.waiting >= MOST_WAITING:
                at_work.add(me)
                mine = running
                break
            running.waiting += 1
        finished = running.done.wait(CALCULATION_WAIT_SECONDS)
        with _CALCULATIONS_LOCK:
            running.waiting -= 1
        hit = held()
        if hit is not None:
            return hit
        if finished:
            # That calculation failed, or gave an answer that may not be kept:
            # everyone does their own.
            break

    kept = False
    try:
        if mine is not None:
            # The last calculation may have ended between the look and the lock.
            hit = held()
            if hit is not None:
                kept = True
                return hit
        result = compute_fn()
        if should_cache is None or should_cache(result):
            resolved_ttl = int(ttl(result) if callable(ttl) else ttl)
            if resolved_ttl > 0:
                try:
                    stored = copy.deepcopy(result) if deepcopy_result else result
                    cache.set(key, stored, resolved_ttl)
                    kept = True
                except Exception:  # noqa: BLE001
                    logger.debug("report_cache write skipped key=%s", key)
        return result
    finally:
        with _CALCULATIONS_LOCK:
            if mine is not None:
                mine.at_work.discard(me)
            # Once the answer is stored, or nobody works on it any more, tell
            # everyone who waits, whichever calculation they came for.
            current = _CALCULATIONS.get(key)
            if current is not None and (kept or not current.at_work):
                del _CALCULATIONS[key]
                current.done.set()
