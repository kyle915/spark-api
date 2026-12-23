"""Reusable overnight OpenAI Batch API (/v1/batches) helpers.

Provides one cache-backed interface so bulk jobs (``photo_library_tag``,
``receipt_reader``, ``consumer_mentions``, ``comment_insights``,
``feedback_themes``, ``photo_picks``, ``shelf_check``) can submit 24h
50%-discounted JSONL batches, track active ``batch_id`` in Django cache, and
collect completed outputs cleanly with dry-run-by-default semantics.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Sequence
from typing import Any

from django.core.cache import cache

from utils.ai_text import (
    _extract_usage_details,
    _log_usage,
    build_batch_jsonl,
    create_batch,
    download_file_content,
    get_batch,
    upload_batch_file,
)

logger = logging.getLogger(__name__)

DEFAULT_ACTIVE_BATCH_TTL_SECONDS = 48 * 3600
TERMINAL_BATCH_STATUSES = frozenset(
    {"completed", "failed", "expired", "cancelled", "missing_output"}
)
SUPPORTED_BATCH_JOBS = frozenset(
    {
        "photo_library_tag",
        "receipt_reader",
        "consumer_mentions",
        "comment_insights",
        "feedback_themes",
        "photo_picks",
        "shelf_check",
    }
)


# The same names the daytime jobs save their cost under.
_FEATURE_OF_JOB = {
    "consumer_mentions": "shopper_comment_tags",
    "photo_library_tag": "photo_tags",
    "receipt_reader": "receipt_reading",
    "shelf_check": "shelf_photos",
}


_PHOTO_RE = re.compile(r"data:image/[^\"]+")
# What one photo may count as. OpenAI only says once it has read it, so this
# is a guess on the high side.
_TOKENS_PER_PHOTO = 3_000


def estimate_batch_usd(items: Sequence[dict[str, Any]]) -> float:
    """What a batch can cost, at the batch price: about four characters a token
    going in, and the longest answer each item allows."""
    from utils.ai_telemetry import estimate_cost_usd

    total = 0.0
    for item in items:
        body = item.get("body") or {}
        text, photos = _PHOTO_RE.subn("", json.dumps(body, ensure_ascii=False))
        total += estimate_cost_usd(
            str(body.get("model") or ""),
            input_tokens=len(text) // 4 + photos * _TOKENS_PER_PHOTO,
            output_tokens=int(body.get("max_completion_tokens") or 0),
            service_tier="batch",
        )
    return round(total, 6)


def active_batch_cache_key(job_name: str, *, tenant_id: int | None = None) -> str:
    clean_job = (job_name or "batch").strip().lower().replace(" ", "_")[:48]
    scope = str(int(tenant_id)) if tenant_id is not None else "all"
    return f"spark:batch_job:active:{clean_job}:{scope}"


def get_active_batch_id(job_name: str, *, tenant_id: int | None = None) -> str:
    try:
        val = cache.get(active_batch_cache_key(job_name, tenant_id=tenant_id))
        return str(val or "").strip()
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("batch cache get failed for job=%s", job_name, exc_info=True)
        return ""


def set_active_batch_id(
    job_name: str,
    batch_id: str,
    *,
    tenant_id: int | None = None,
    ttl_seconds: int = DEFAULT_ACTIVE_BATCH_TTL_SECONDS,
) -> None:
    key = active_batch_cache_key(job_name, tenant_id=tenant_id)
    clean_id = (batch_id or "").strip()
    try:
        if clean_id:
            cache.set(key, clean_id, timeout=max(60, int(ttl_seconds)))
        else:
            cache.delete(key)
    except Exception:  # noqa: BLE001 — fail open
        logger.debug("batch cache set failed for job=%s", job_name, exc_info=True)


def clear_active_batch_id(job_name: str, *, tenant_id: int | None = None) -> None:
    set_active_batch_id(job_name, "", tenant_id=tenant_id)


def submit_overnight_json_batch(
    job_name: str,
    requests_list: Sequence[dict[str, Any]],
    *,
    tenant_id: int | None = None,
    apply: bool = False,
    endpoint: str = "/v1/chat/completions",
    completion_window: str = "24h",
    filename: str | None = None,
    metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Serialize, optionally upload, create, and cache a 24h OpenAI Batch job."""
    clean_job = (job_name or "batch").strip()
    items = list(requests_list or ())
    jsonl = build_batch_jsonl(items)
    report: dict[str, Any] = {
        "job": clean_job,
        "dry_run": not apply,
        "queued": len(items),
        "jsonl_bytes": len(jsonl),
        "input_file_id": "",
        "batch_id": "",
        "status": "dry_run" if not apply else ("empty" if not items else ""),
    }
    if not apply or not items:
        return report

    from utils.ai_telemetry import hold_batch_cost, passes_daily_stop

    estimate = estimate_batch_usd(items)
    report["estimated_usd"] = round(estimate, 2)
    if passes_daily_stop(estimate):
        logger.warning("batch %s not sent: $%.2f would pass the daily stop", clean_job, estimate)
        report["status"] = "over_daily_stop"
        return report

    safe_name = filename or f"spark-{clean_job.replace('_', '-')}.jsonl"
    file_id = upload_batch_file(jsonl, filename=safe_name)
    merged_meta: dict[str, str] = {
        "job": clean_job,
        "tenant_id": str(tenant_id if tenant_id is not None else "all"),
        "count": str(len(items)),
    }
    if metadata:
        for k, v in metadata.items():
            merged_meta[str(k)[:64]] = str(v)[:512]
    batch = create_batch(
        file_id,
        endpoint=endpoint,
        completion_window=completion_window,
        metadata=merged_meta,
    )
    batch_id = str(batch.get("id") or "").strip()
    status = str(batch.get("status") or "submitted")
    report["input_file_id"] = file_id
    report["batch_id"] = batch_id
    report["status"] = status
    if batch_id:
        hold_batch_cost(batch_id, estimate, tenant_id=tenant_id)
        set_active_batch_id(clean_job, batch_id, tenant_id=tenant_id)
    return report


def parse_overnight_json_batch_output(jsonl_bytes: bytes) -> list[dict[str, Any]]:
    """Parse completed ``/v1/chat/completions`` Batch JSONL into result records."""
    records: list[dict[str, Any]] = []
    for raw_line in (jsonl_bytes or b"").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            records.append({"ok": False, "custom_id": "", "error": "invalid_json"})
            continue
        custom_id = str(obj.get("custom_id") or "").strip()
        resp = obj.get("response") if isinstance(obj, dict) else None
        if not isinstance(resp, dict) or int(resp.get("status_code") or 0) >= 400:
            records.append({"ok": False, "custom_id": custom_id, "error": "http_error"})
            continue
        body = resp.get("body")
        if not isinstance(body, dict):
            records.append({"ok": False, "custom_id": custom_id, "error": "missing_body"})
            continue
        model_name = str(body.get("model") or "").strip()
        usage = _extract_usage_details(body)
        choices = body.get("choices") or []
        raw_content = (
            ((choices[0].get("message") or {}).get("content") or "").strip()
            if choices and isinstance(choices[0], dict)
            else ""
        )
        if not raw_content:
            records.append(
                {
                    "ok": False,
                    "custom_id": custom_id,
                    "model": model_name,
                    "usage": usage,
                    "error": "empty_content",
                }
            )
            continue
        try:
            parsed = json.loads(raw_content)
        except ValueError:
            records.append(
                {
                    "ok": False,
                    "custom_id": custom_id,
                    "model": model_name,
                    "usage": usage,
                    "error": "invalid_content_json",
                }
            )
            continue
        if not isinstance(parsed, dict):
            records.append(
                {
                    "ok": False,
                    "custom_id": custom_id,
                    "model": model_name,
                    "usage": usage,
                    "error": "non_object_json",
                }
            )
            continue
        records.append(
            {
                "ok": True,
                "custom_id": custom_id,
                "parsed": parsed,
                "model": model_name,
                "usage": usage,
            }
        )
    return records


def _record_batch_cost(
    job_name: str,
    batch_id: str,
    records: Sequence[dict[str, Any]],
    *,
    tenant_id: int | None,
) -> None:
    """Save what a finished batch cost, at the batch price, in place of the
    estimate held since it was sent. Counted once per batch, so collecting the
    same one again adds nothing. Answers that could not be used are counted
    too: OpenAI charges for them."""
    from utils.ai_telemetry import ai_telemetry_context, settle_batch_cost

    if not settle_batch_cost(batch_id):
        return
    feature = _FEATURE_OF_JOB.get(job_name, job_name)
    with ai_telemetry_context(feature=feature, tenant_id=tenant_id):
        for record in records:
            usage = record.get("usage")
            if usage and (usage["prompt_tokens"] or usage["completion_tokens"]):
                _log_usage("batch", record.get("model") or "", usage, service_tier="batch")


def collect_overnight_json_batch(
    job_name: str,
    *,
    batch_id: str = "",
    tenant_id: int | None = None,
    apply: bool = False,
    clear_on_terminal: bool = True,
) -> dict[str, Any]:
    """Check status and (when completed) parse output JSONL for a cached Batch job.

    Works at the daily stop too: the batch is already paid for."""
    clean_job = (job_name or "batch").strip()
    resolved_id = (batch_id or "").strip() or get_active_batch_id(
        clean_job, tenant_id=tenant_id
    )
    if not resolved_id:
        return {
            "job": clean_job,
            "dry_run": not apply,
            "batch_id": "",
            "status": "no_active_batch",
            "records": [],
        }
    info = get_batch(resolved_id, bypass_cap=True)
    status = str(info.get("status") or "").strip()
    result: dict[str, Any] = {
        "job": clean_job,
        "dry_run": not apply,
        "batch_id": resolved_id,
        "status": status,
        "records": [],
    }
    if status in TERMINAL_BATCH_STATUSES:
        # A batch that ran out of time still has, and charges for, what it did.
        output_file_id = str(info.get("output_file_id") or "").strip()
        records: list[dict[str, Any]] = []
        if output_file_id:
            records = parse_overnight_json_batch_output(
                download_file_content(output_file_id, bypass_cap=True)
            )
        if status == "completed":
            result["records"] = records
            if not output_file_id:
                result["status"] = "missing_output"
        if apply:
            _record_batch_cost(clean_job, resolved_id, records, tenant_id=tenant_id)
    if apply and clear_on_terminal and result["status"] in TERMINAL_BATCH_STATUSES:
        clear_active_batch_id(clean_job, tenant_id=tenant_id)
    return result
