"""Overnight OpenAI Batch API (/v1/batches) photo tagging for the photo library.

Reuses the existing ``utils.ai_text`` Batch helpers (50% off token pricing with
a 24h completion window and zero Flex capacity retries) and stores nothing new
in the database — dry-run by default.

Flow:
  1. ``submit_photo_tag_batch(..., apply=False)`` builds the JSONL payload from
     ``pending_files()`` (handling rules/hash-copy skips identically to
     ``photo_library.tagging``) and, when ``apply=True``, uploads it and creates
     a 24h ``/v1/chat/completions`` batch job.
  2. ``photo_tag_batch_status(batch_id)`` fetches live job progress.
  3. ``collect_photo_tag_batch(batch_id, apply=False)`` downloads completed
     output JSONL, verifies each photo's content hash has not changed since
     submission, stores tags via ``save_tags``, and logs telemetry at the 50%
     discounted ``service_tier="batch"`` rate.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any

from photo_library.tagging import (
    DEFAULT_RUN_FILES,
    ORIGIN_COPIED,
    ORIGIN_RULES,
    ORIGIN_VISION,
    VISION_MAX_DIM,
    VISION_QUALITY,
    _copy_values,
    _twin_by_hash,
    pending_files,
    save_tags,
    source_of,
)
from photo_library.vision import (
    SYSTEM,
    USER,
    catalog_labels,
    library_tags,
    schema_for,
    stored_reply,
)
from utils.ai_text import (
    AiUnavailable,
    _completion_cap,
    _extract_usage_details,
    _resolve_model_effort,
    _small_model,
    _supports_reasoning_effort,
    build_batch_jsonl,
    create_batch,
    download_file_content,
    get_batch,
    upload_batch_file,
)

logger = logging.getLogger(__name__)

MAX_BATCH_CALLS = 500
DEFAULT_BATCH_CALLS = 200
PHOTO_TAG_BATCH_JOB = "photo_library_tag"
_CUSTOM_ID_RE = re.compile(r"^rpf:(\d+):([0-9a-f]{0,16})$")
_EST_TOKENS_PER_LOW_PHOTO = 450


def get_cached_photo_tag_batch_id(*, tenant_id: int | None = None) -> str:
    """Return the active cached Batch API job ID for photo tagging, if any."""
    from utils.batch_jobs import get_active_batch_id

    return get_active_batch_id(PHOTO_TAG_BATCH_JOB, tenant_id=tenant_id)


def set_cached_photo_tag_batch_id(
    batch_id: str, *, tenant_id: int | None = None
) -> None:
    """Persist (or clear when empty) the active photo-tagging Batch job ID."""
    from utils.batch_jobs import set_active_batch_id

    set_active_batch_id(PHOTO_TAG_BATCH_JOB, batch_id, tenant_id=tenant_id)


def clear_cached_photo_tag_batch_id(*, tenant_id: int | None = None) -> None:
    """Clear the cached photo-tagging Batch job ID."""
    from utils.batch_jobs import clear_active_batch_id

    clear_active_batch_id(PHOTO_TAG_BATCH_JOB, tenant_id=tenant_id)


def make_custom_id(recap_file_id: int, sha: str) -> str:
    """Stable Batch API correlation ID carrying the file PK and SHA prefix."""
    clean_sha = (sha or "").strip().lower()[:16]
    return f"rpf:{int(recap_file_id)}:{clean_sha}"


def parse_custom_id(custom_id: str) -> tuple[int, str] | None:
    """Parse ``rpf:<id>:<sha_prefix>`` back into ``(file_id, sha_prefix)``."""
    match = _CUSTOM_ID_RE.match((custom_id or "").strip())
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def build_photo_batch_request(
    recap_file_id: int,
    sha: str,
    jpeg_bytes: bytes,
    catalog: list[tuple[int, str]],
    *,
    model: str | None = None,
    max_tokens: int = 500,
) -> dict[str, Any]:
    """Build one ``/v1/chat/completions`` Batch API request envelope."""
    chosen_model = (model or _small_model()).strip()
    effort = _resolve_model_effort(chosen_model, explicit_effort=None, small=True)
    data_url = f"data:image/jpeg;base64,{base64.b64encode(jpeg_bytes).decode('ascii')}"
    body: dict[str, Any] = {
        "model": chosen_model,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": USER},
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url, "detail": "low"},
                    },
                ],
            },
        ],
        "max_completion_tokens": _completion_cap(max_tokens, effort=effort),
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "vision_json",
                "strict": True,
                "schema": schema_for(catalog),
            },
        },
        "store": False,
    }
    if effort and _supports_reasoning_effort(chosen_model):
        body["reasoning_effort"] = effort
    return {
        "custom_id": make_custom_id(recap_file_id, sha),
        "method": "POST",
        "url": "/v1/chat/completions",
        "body": body,
    }


def _prepare_jpeg(recap_file) -> tuple[bytes, int, int, str]:
    from recaps.photo_picks import _encode_vision_jpeg, _open, difference_hash

    data, image = _open(recap_file)
    if data is None or image is None:
        return b"", 0, 0, ""
    try:
        width, height = image.size
        dhash = difference_hash(image)
        jpeg = _encode_vision_jpeg(image, max_dim=VISION_MAX_DIM, quality=VISION_QUALITY)
        return jpeg or b"", width, height, dhash or ""
    finally:
        try:
            image.close()
        except Exception:  # noqa: BLE001
            pass


def submit_photo_tag_batch(
    *,
    tenant_id: int | None = None,
    max_calls: int = DEFAULT_BATCH_CALLS,
    max_files: int = DEFAULT_RUN_FILES,
    apply: bool = False,
) -> dict[str, Any]:
    """Build (and optionally submit) a 24h OpenAI Batch photo-tagging job."""
    from recaps.photo_picks import is_receipt

    capped_calls = max(1, min(int(max_calls or DEFAULT_BATCH_CALLS), MAX_BATCH_CALLS))
    capped_files = max(1, min(int(max_files or DEFAULT_RUN_FILES), 2000))
    model = _small_model()

    report: dict[str, Any] = {
        "dry_run": not apply,
        "model": model,
        "looked_at": 0,
        "excluded": 0,
        "copied": 0,
        "unreadable": 0,
        "queued": 0,
        "jsonl_bytes": 0,
        "batch_id": "",
        "input_file_id": "",
        "status": "dry_run" if not apply else "",
        "est_tokens": 0,
    }

    qs = (
        pending_files(tenant_id=tenant_id)
        .select_related("custom_recap", "custom_recap__event", "file_recap_category")[:capped_files]
    )
    catalogs: dict[int, list[tuple[int, str]]] = {}
    requests_list: list[dict[str, Any]] = []

    for recap_file in qs:
        if len(requests_list) >= capped_calls:
            break
        report["looked_at"] += 1
        if is_receipt(recap_file):
            report["excluded"] += 1
            if apply:
                save_tags(
                    recap_file,
                    {"shows": ["receipt"], "excluded": True, "excluded_reason": "receipt"},
                    origin=ORIGIN_RULES,
                )
            continue
        twin = _twin_by_hash(recap_file)
        if twin is not None:
            report["copied"] += 1
            if apply:
                save_tags(
                    recap_file,
                    _copy_values(twin),
                    origin=ORIGIN_COPIED,
                    width=twin.width,
                    height=twin.height,
                    dhash=twin.dhash,
                )
            continue

        report["queued"] += 1
        if not apply:
            continue

        jpeg, _w, _h, _dhash = _prepare_jpeg(recap_file)
        if not jpeg:
            report["unreadable"] += 1
            report["queued"] -= 1
            continue
        tid = recap_file.custom_recap.tenant_id
        if tid not in catalogs:
            catalogs[tid] = catalog_labels(tid)
        _path, sha = source_of(recap_file)
        requests_list.append(
            build_photo_batch_request(
                recap_file.id,
                sha,
                jpeg,
                catalogs[tid],
                model=model,
            )
        )

    report["est_tokens"] = report["queued"] * _EST_TOKENS_PER_LOW_PHOTO
    if not apply:
        return report
    if not requests_list:
        report["status"] = "empty"
        return report

    from utils.ai_telemetry import hold_batch_cost, passes_daily_stop
    from utils.batch_jobs import estimate_batch_usd

    estimate = estimate_batch_usd(requests_list)
    if passes_daily_stop(estimate):
        report["status"] = "over_daily_stop"
        return report
    jsonl = build_batch_jsonl(requests_list)
    report["jsonl_bytes"] = len(jsonl)
    file_id = upload_batch_file(jsonl, filename="spark-photo-tags.jsonl")
    batch = create_batch(
        file_id,
        endpoint="/v1/chat/completions",
        completion_window="24h",
        metadata={
            "job": "photo_library_tag",
            "tenant_id": str(tenant_id or "all"),
            "count": str(len(requests_list)),
        },
    )
    report["input_file_id"] = file_id
    report["batch_id"] = str(batch.get("id") or "")
    hold_batch_cost(report["batch_id"], estimate, tenant_id=tenant_id)
    report["status"] = str(batch.get("status") or "submitted")
    return report


def photo_tag_batch_status(batch_id: str) -> dict[str, Any]:
    """Fetch status and request counts for an existing Batch job."""
    clean_id = (batch_id or "").strip()
    if not clean_id:
        raise AiUnavailable("Batch ID is required.")
    return get_batch(clean_id, bypass_cap=True)


def _extract_batch_content(line_obj: dict[str, Any]) -> tuple[dict[str, Any] | None, str, dict[str, int]]:
    resp = line_obj.get("response") if isinstance(line_obj, dict) else None
    if not isinstance(resp, dict) or int(resp.get("status_code") or 0) >= 400:
        return None, "", _extract_usage_details(None)
    body = resp.get("body")
    if not isinstance(body, dict):
        return None, "", _extract_usage_details(None)
    model_name = str(body.get("model") or _small_model()).strip()
    usage = _extract_usage_details(body)
    choices = body.get("choices") or []
    if not choices or not isinstance(choices[0], dict):
        return None, model_name, usage
    raw_content = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not raw_content:
        return None, model_name, usage
    try:
        parsed = json.loads(raw_content)
    except ValueError:
        return None, model_name, usage
    return (parsed if isinstance(parsed, dict) else None), model_name, usage


def parse_photo_tag_batch_output(jsonl_bytes: bytes) -> list[dict[str, Any]]:
    """Parse completed OpenAI Batch output JSONL lines into structured records."""
    out: list[dict[str, Any]] = []
    for raw_line in (jsonl_bytes or b"").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            out.append({"ok": False, "error": "invalid_json"})
            continue
        parsed_id = parse_custom_id(str(obj.get("custom_id") or ""))
        if parsed_id is None:
            out.append({"ok": False, "error": "bad_custom_id"})
            continue
        file_id, sha_prefix = parsed_id
        payload, model_name, usage = _extract_batch_content(obj)
        if payload is None:
            out.append(
                {
                    "ok": False,
                    "file_id": file_id,
                    "error": "empty_or_failed",
                    "model": model_name,
                    "usage": usage,
                }
            )
            continue
        out.append(
            {
                "ok": True,
                "file_id": file_id,
                "sha_prefix": sha_prefix,
                "parsed": payload,
                "model": model_name,
                "usage": usage,
            }
        )
    return out


def collect_photo_tag_batch(batch_id: str, *, apply: bool = False) -> dict[str, Any]:
    """Download a completed Batch job's output and optionally persist tags."""
    from recaps.models import CustomRecapFile
    from recaps.scoped_ai import _ba_names
    from utils.batch_jobs import TERMINAL_BATCH_STATUSES, _record_batch_cost

    info = photo_tag_batch_status(batch_id)
    status = str(info.get("status") or "")
    report: dict[str, Any] = {
        "dry_run": not apply,
        "batch_id": (batch_id or "").strip(),
        "status": status,
        "results": 0,
        "tagged": 0,
        "stale_skipped": 0,
        "errors": 0,
    }
    if status not in TERMINAL_BATCH_STATUSES:
        return report
    output_file_id = str(info.get("output_file_id") or "").strip()
    records: list[dict[str, Any]] = []
    if output_file_id:
        records = parse_photo_tag_batch_output(
            download_file_content(output_file_id, bypass_cap=True)
        )
    if apply:
        # A batch that ran out of time still charges for what it did.
        _record_batch_cost(PHOTO_TAG_BATCH_JOB, report["batch_id"], records, tenant_id=None)
    if status != "completed":
        return report
    if not output_file_id:
        report["status"] = "missing_output"
        return report

    report["results"] = len(records)
    if not apply:
        report["tagged"] = sum(1 for r in records if r.get("ok"))
        report["errors"] = sum(1 for r in records if not r.get("ok"))
        return report

    ok_records = [r for r in records if r.get("ok")]
    report["errors"] = len(records) - len(ok_records)
    files_by_id = {
        rf.id: rf
        for rf in CustomRecapFile.objects.select_related(
            "custom_recap",
            "custom_recap__event",
            "custom_recap__retailer",
            "custom_recap__location",
            "custom_recap__state",
            "custom_recap__event__state",
            "file_recap_category",
        ).filter(id__in=[r["file_id"] for r in ok_records])
    }
    catalogs: dict[int, list[tuple[int, str]]] = {}
    names_cache: dict[int, list[str]] = {}

    for rec in ok_records:
        rf = files_by_id.get(rec["file_id"])
        recap_id = getattr(rf, "custom_recap_id", None) if rf is not None else None
        if rf is None or recap_id is None:
            report["stale_skipped"] += 1
            continue
        _path, sha = source_of(rf)
        if rec["sha_prefix"] and not sha.startswith(rec["sha_prefix"]):
            report["stale_skipped"] += 1
            continue
        tid = int(rf.custom_recap.tenant_id)
        if tid not in catalogs:
            catalogs[tid] = catalog_labels(tid)
        recap_key = int(recap_id)
        if recap_key not in names_cache:
            names_cache[recap_key] = _ba_names([rf.custom_recap])
        values = library_tags(
            rec["parsed"],
            catalogs[tid],
            names=names_cache[recap_key],
            width=None,
            height=None,
        )
        if values is None:
            report["errors"] += 1
            continue
        save_tags(rf, values, origin=ORIGIN_VISION, vision=stored_reply(rec["parsed"]))
        report["tagged"] += 1
    return report
