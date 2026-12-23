"""Run overnight OpenAI Batch API jobs for Wave 47 bulk AI helpers.

Coordinates the four reusable ``utils.batch_jobs`` integrations in one
dry-run-by-default management command:

* ``receipts``  -> ``recaps.receipt_reader`` (job ``"receipt_reader"``)
* ``mentions``  -> ``consumer_mentions.tagging`` (job ``"consumer_mentions"``)
* ``comments``  -> ``recaps.comment_insights`` (job ``"comment_insights"``)
* ``feedback``  -> ``recaps.feedback_themes`` (job ``"feedback_themes"``)

By default (and whenever ``--dry-run`` is passed), this command makes zero
OpenAI API calls, uploads no JSONL files, downloads no GCS images, and writes
nothing to the database or cache. Pass ``--apply`` (without ``--dry-run``) to
submit or collect live 24h 50%-discounted batches.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError

logger = logging.getLogger(__name__)

SUPPORTED_JOB_KEYS = ("receipts", "mentions", "comments", "feedback")
JOB_CHOICES = ("all", *SUPPORTED_JOB_KEYS)
MODE_CHOICES = ("submit", "collect")
MAX_BATCH_LIMIT = 500


def _discover_tenant_ids(tenant_id: int | None, since_days: int) -> list[int]:
    """Return the target tenant list: explicit ID or tenants with recent approved recaps."""
    if tenant_id is not None:
        return [int(tenant_id)]
    from events.live_board import _ops_today
    from recaps.models import CustomRecap, Recap

    since = _ops_today() - timedelta(days=max(1, int(since_days)))
    ids = set(
        Recap.objects.filter(approved=True, created_at__date__gte=since).values_list(
            "event__tenant_id", flat=True
        )
    ) | set(
        CustomRecap.objects.filter(
            approved=True, created_at__date__gte=since
        ).values_list("event__tenant_id", flat=True)
    )
    return sorted(int(i) for i in ids if i)


def _dry_run_collect_summary(job_name: str, *, tenant_id: int | None) -> dict[str, Any]:
    from utils.batch_jobs import get_active_batch_id

    active_id = get_active_batch_id(job_name, tenant_id=tenant_id)
    return {
        "job": job_name,
        "mode": "collect",
        "dry_run": True,
        "batch_id": active_id,
        "status": "dry_run" if active_id else "no_active_batch",
    }


def _run_receipts_job(
    *,
    mode: str,
    apply: bool,
    limit: int,
    tenant_id: int | None,
    since_days: int,
) -> dict[str, Any]:
    from recaps import receipt_reader
    from utils.batch_jobs import (
        collect_overnight_json_batch,
        submit_overnight_json_batch,
    )

    job_name = "receipt_reader"
    if mode == "collect":
        if not apply:
            return _dry_run_collect_summary(job_name, tenant_id=tenant_id)
        collected = collect_overnight_json_batch(
            job_name, tenant_id=tenant_id, apply=True
        )
        summary: dict[str, Any] = {
            "job": job_name,
            "mode": "collect",
            "dry_run": False,
            "batch_id": collected.get("batch_id", ""),
            "status": collected.get("status", ""),
            "record_count": len(collected.get("records") or ()),
        }
        if collected.get("status") == "completed" and collected.get("records"):
            applied = receipt_reader.apply_receipt_batch_results(
                collected["records"], apply=True
            )
            summary["applied"] = {
                k: applied[k]
                for k in ("read", "unreadable", "not_a_receipt", "failed", "skipped", "persisted")
            }
        return summary

    pending_qs = receipt_reader.pending_receipt_files(
        tenant_id=tenant_id, since_days=since_days
    )
    if not apply:
        waiting = pending_qs.count()
        report = submit_overnight_json_batch(
            job_name, [], tenant_id=tenant_id, apply=False
        )
        return {
            **report,
            "mode": "submit",
            "waiting": waiting,
            "queued": min(waiting, limit),
            "status": "dry_run",
        }

    from recaps.heic_conversion import display_blob_name, is_heic_blob
    from recaps.pdf import MAX_DECODE_IMAGE_BYTES, downscale_image_bytes
    from utils.gcs import download_blob_bytes, extract_blob_name_from_url

    hints: dict[int | None, str] = {}
    items: list[dict[str, Any]] = []
    skipped = 0
    for rf in pending_qs[:limit]:
        blob = extract_blob_name_from_url(str(rf.url)) or ""
        if not blob or not receipt_reader._IMAGE_RE.search(blob):
            skipped += 1
            continue
        source = (display_blob_name(blob) if is_heic_blob(blob) else blob) or blob
        try:
            try:
                data = download_blob_bytes(source, max_bytes=MAX_DECODE_IMAGE_BYTES)
            except TypeError:
                data = download_blob_bytes(source)
            if not data or len(data) > MAX_DECODE_IMAGE_BYTES:
                skipped += 1
                continue
            try:
                data = downscale_image_bytes(
                    data, max_dim=receipt_reader.READ_MAX_DIM, strict_limits=True
                )
            except TypeError:
                data = (
                    downscale_image_bytes(data, max_dim=receipt_reader.READ_MAX_DIM)
                    or data
                )
        except Exception:  # noqa: BLE001 — skip unreadable blobs without aborting batch
            logger.warning("run_ai_batch_jobs: failed downloading receipt file %s", rf.id)
            skipped += 1
            continue
        tid = getattr(getattr(rf, "custom_recap", None), "tenant_id", None)
        if tid not in hints:
            try:
                hint, _tokens = receipt_reader.brand_hint_for_tenant(tid)
            except Exception:  # noqa: BLE001
                hint = ""
            hints[tid] = hint
        items.append(
            {
                "file_id": rf.id,
                "image_bytes": data,
                "content_type": "image/jpeg",
                "brand_hint": hints[tid],
            }
        )
    reqs = receipt_reader.build_receipt_batch_requests(items)
    report = submit_overnight_json_batch(
        job_name, reqs, tenant_id=tenant_id, apply=True
    )
    return {**report, "mode": "submit", "skipped": skipped}


def _mentions_items(
    tid: int, groups: list[list[str]], comments: dict[str, list], themes: list[dict]
) -> list[dict[str, Any]]:
    """A brand's batch items: one per group of recaps, with the comments given."""
    from consumer_mentions import tagging as cm_tagging

    brand, products = cm_tagging.tenant_names(tid)
    product_names = [name for _pid, name in products]
    return [
        {
            "tenant_id": tid,
            "recap_keys": group,
            "comments": [c for key in group for c in comments.get(key, ())][
                : cm_tagging.BATCH_MAX_COMMENTS * 2
            ],
            "comments_by_key": {key: comments.get(key, []) for key in group},
            "themes": themes,
            "brand": brand,
            "product_names": product_names,
        }
        for group in groups
    ]


def _gather_mentions_items(
    tenant_ids: list[int],
    *,
    limit: int,
    save_themes: bool,
) -> list[dict[str, Any]]:
    """What the nightly comment job would read, as batch items."""
    from consumer_mentions import tagging as cm_tagging
    from consumer_mentions.vocabulary import ensure_themes

    items: list[dict[str, Any]] = []
    for tid in tenant_ids:
        if len(items) >= limit:
            break
        comments = cm_tagging.recap_comments(tid)
        todo = cm_tagging.pending(tid, comments)
        older = cm_tagging.left_for_later(tid, todo)
        todo = [key for key in todo if key not in older]
        if not todo:
            continue
        themes = ensure_themes(tid, save=save_themes)
        groups = cm_tagging.batches(todo, comments)[: limit - len(items)]
        items.extend(_mentions_items(tid, groups, comments, themes))
    return items


def _sent_recaps_key(batch_id: str) -> str:
    return f"spark:batch_job:mention_recaps:{batch_id}"


def _note_sent_recaps(batch_id: str, items: list[dict[str, Any]]) -> None:
    """Remember which recaps each item of a sent batch holds, by item name."""
    from django.core.cache import cache

    from consumer_mentions.tagging import batch_item_id
    from utils.batch_jobs import DEFAULT_ACTIVE_BATCH_TTL_SECONDS

    sent: dict[int, dict[str, list[str]]] = {}
    for item in items:
        name = batch_item_id(item["tenant_id"], item["comments"])
        sent.setdefault(item["tenant_id"], {})[name] = item["recap_keys"]
    cache.set(_sent_recaps_key(batch_id), sent, DEFAULT_ACTIVE_BATCH_TTL_SECONDS)


def _sent_mentions_items(batch_id: str) -> dict[str, dict[str, Any]]:
    """A sent batch's items by name, with their recaps' comments as they are
    now. Empty when nothing was noted about the batch: its answers are not used."""
    from django.core.cache import cache

    from consumer_mentions import tagging as cm_tagging
    from consumer_mentions.vocabulary import ensure_themes

    out: dict[str, dict[str, Any]] = {}
    for tid, groups in (cache.get(_sent_recaps_key(batch_id)) or {}).items():
        comments = cm_tagging.recap_comments(tid, [k for keys in groups.values() for k in keys])
        items = _mentions_items(
            tid, list(groups.values()), comments, ensure_themes(tid, save=False)
        )
        out.update(zip(groups, items, strict=True))
    return out


def _run_mentions_job(
    *,
    mode: str,
    apply: bool,
    limit: int,
    tenant_id: int | None,
    since_days: int,
) -> dict[str, Any]:
    from consumer_mentions import tagging as cm_tagging
    from utils.batch_jobs import (
        collect_overnight_json_batch,
        submit_overnight_json_batch,
    )

    job_name = "consumer_mentions"
    if mode == "collect":
        if not apply:
            return _dry_run_collect_summary(job_name, tenant_id=tenant_id)
        collected = collect_overnight_json_batch(
            job_name, tenant_id=tenant_id, apply=True
        )
        summary: dict[str, Any] = {
            "job": job_name,
            "mode": "collect",
            "dry_run": False,
            "batch_id": collected.get("batch_id", ""),
            "status": collected.get("status", ""),
            "record_count": len(collected.get("records") or ()),
        }
        if collected.get("status") == "completed" and collected.get("records"):
            applied = cm_tagging.apply_consumer_mentions_batch_results(
                collected["records"],
                context_by_custom_id=_sent_mentions_items(collected["batch_id"]),
                apply=True,
            )
            summary["applied"] = {
                k: applied[k] for k in ("tagged", "failed", "skipped")
            }
        return summary

    tenant_ids = _discover_tenant_ids(tenant_id, since_days)
    items = _gather_mentions_items(tenant_ids, limit=limit, save_themes=apply)
    reqs = cm_tagging.build_consumer_mentions_batch_requests(items)
    report = submit_overnight_json_batch(
        job_name, reqs, tenant_id=tenant_id, apply=apply
    )
    if report.get("batch_id"):
        _note_sent_recaps(report["batch_id"], items)
    return {**report, "mode": "submit", "tenants_scanned": len(tenant_ids)}


def _gather_comment_insights_items(
    tenant_ids: list[int],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    from events.live_board import _ops_today
    from recaps import comment_insights
    from recaps.feedback_themes import MIN_COMMENTS, gather_comments
    from recaps.management.commands.prebuild_feedback_themes import ranges_for

    today = _ops_today()
    items: list[dict[str, Any]] = []
    ctx_map: dict[str, dict[str, Any]] = {}
    seen_digests: set[tuple[int, str, str]] = set()
    for tid in tenant_ids:
        if len(items) >= limit:
            break
        brand, products = comment_insights.tenant_names(tid)
        product_names = [name for _pid, name in products]
        for start, end in ranges_for(today):
            if len(items) >= limit:
                break
            comments, _cut = gather_comments(tid, start, end)
            if len(comments) < MIN_COMMENTS:
                continue

            comp_digest = comment_insights._digest(
                comment_insights.KIND_COMPETITORS, comments, [brand, product_names]
            )
            comp_key = (tid, comment_insights.KIND_COMPETITORS, comp_digest)
            if (
                comp_key not in seen_digests
                and comment_insights._stored(
                    tid, comment_insights.KIND_COMPETITORS, comp_digest
                )
                is None
            ):
                seen_digests.add(comp_key)
                cid = f"ci:{tid}:{comment_insights.KIND_COMPETITORS}:{comp_digest[:16]}"
                entry = {
                    "tenant_id": tid,
                    "kind": comment_insights.KIND_COMPETITORS,
                    "digest": comp_digest,
                    "custom_id": cid,
                    "comments": comments,
                    "brand": brand,
                    "products": products,
                    "start_date": start,
                    "end_date": end,
                }
                items.append(entry)
                ctx_map[cid] = entry
                if len(items) >= limit:
                    break

            if products:
                naming = [
                    c
                    for c in comments
                    if any(
                        comment_insights.names_product(
                            comment_insights.normalise(c.text), name, brand
                        )
                        for _pid, name in products
                    )
                ]
                if naming:
                    feel_digest = comment_insights._digest(
                        comment_insights.KIND_PRODUCT_FEELING,
                        naming,
                        [brand, product_names],
                    )
                    feel_key = (tid, comment_insights.KIND_PRODUCT_FEELING, feel_digest)
                    if (
                        feel_key not in seen_digests
                        and comment_insights._stored(
                            tid, comment_insights.KIND_PRODUCT_FEELING, feel_digest
                        )
                        is None
                    ):
                        seen_digests.add(feel_key)
                        cid = (
                            f"ci:{tid}:{comment_insights.KIND_PRODUCT_FEELING}:"
                            f"{feel_digest[:16]}"
                        )
                        entry = {
                            "tenant_id": tid,
                            "kind": comment_insights.KIND_PRODUCT_FEELING,
                            "digest": feel_digest,
                            "custom_id": cid,
                            "comments": naming,
                            "brand": brand,
                            "products": products,
                            "start_date": start,
                            "end_date": end,
                        }
                        items.append(entry)
                        ctx_map[cid] = entry
    return items, ctx_map


def _run_comments_job(
    *,
    mode: str,
    apply: bool,
    limit: int,
    tenant_id: int | None,
    since_days: int,
) -> dict[str, Any]:
    from recaps import comment_insights
    from utils.batch_jobs import (
        collect_overnight_json_batch,
        submit_overnight_json_batch,
    )

    job_name = "comment_insights"
    if mode == "collect":
        if not apply:
            return _dry_run_collect_summary(job_name, tenant_id=tenant_id)
        collected = collect_overnight_json_batch(
            job_name, tenant_id=tenant_id, apply=True
        )
        summary: dict[str, Any] = {
            "job": job_name,
            "mode": "collect",
            "dry_run": False,
            "batch_id": collected.get("batch_id", ""),
            "status": collected.get("status", ""),
            "record_count": len(collected.get("records") or ()),
        }
        if collected.get("status") == "completed" and collected.get("records"):
            tenant_ids = _discover_tenant_ids(tenant_id, since_days)
            _items, ctx_map = _gather_comment_insights_items(
                tenant_ids, limit=MAX_BATCH_LIMIT
            )
            applied = comment_insights.apply_comment_insights_batch_results(
                collected["records"], context_by_custom_id=ctx_map, apply=True
            )
            summary["applied"] = {
                k: applied[k] for k in ("stored", "failed", "skipped")
            }
        return summary

    tenant_ids = _discover_tenant_ids(tenant_id, since_days)
    items, _ctx_map = _gather_comment_insights_items(tenant_ids, limit=limit)
    reqs = comment_insights.build_comment_insights_batch_requests(items)
    report = submit_overnight_json_batch(
        job_name, reqs, tenant_id=tenant_id, apply=apply
    )
    return {**report, "mode": "submit", "tenants_scanned": len(tenant_ids)}


def _gather_feedback_items(
    tenant_ids: list[int],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    from events.live_board import _ops_today
    from recaps import feedback_themes
    from recaps.management.commands.prebuild_feedback_themes import ranges_for
    from tenants.models import TenantFeedbackThemes

    today = _ops_today()
    items: list[dict[str, Any]] = []
    ctx_map: dict[str, dict[str, Any]] = {}
    seen_digests: set[tuple[int, str]] = set()
    for tid in tenant_ids:
        if len(items) >= limit:
            break
        for start, end in ranges_for(today):
            if len(items) >= limit:
                break
            comments, _cut = feedback_themes.gather_comments(tid, start, end)
            if len(comments) < feedback_themes.MIN_COMMENTS:
                continue
            digest = feedback_themes.source_hash(comments)
            dedup_key = (tid, digest)
            if dedup_key in seen_digests:
                continue
            if TenantFeedbackThemes.objects.filter(
                tenant_id=tid, source_hash=digest
            ).exists():
                continue
            seen_digests.add(dedup_key)
            cid = f"ft:{tid}:{digest[:16]}"
            entry = {
                "tenant_id": tid,
                "digest": digest,
                "custom_id": cid,
                "comments": comments,
                "start_date": start,
                "end_date": end,
            }
            items.append(entry)
            ctx_map[cid] = entry
    return items, ctx_map


def _run_feedback_job(
    *,
    mode: str,
    apply: bool,
    limit: int,
    tenant_id: int | None,
    since_days: int,
) -> dict[str, Any]:
    from recaps import feedback_themes
    from utils.batch_jobs import (
        collect_overnight_json_batch,
        submit_overnight_json_batch,
    )

    job_name = "feedback_themes"
    if mode == "collect":
        if not apply:
            return _dry_run_collect_summary(job_name, tenant_id=tenant_id)
        collected = collect_overnight_json_batch(
            job_name, tenant_id=tenant_id, apply=True
        )
        summary: dict[str, Any] = {
            "job": job_name,
            "mode": "collect",
            "dry_run": False,
            "batch_id": collected.get("batch_id", ""),
            "status": collected.get("status", ""),
            "record_count": len(collected.get("records") or ()),
        }
        if collected.get("status") == "completed" and collected.get("records"):
            tenant_ids = _discover_tenant_ids(tenant_id, since_days)
            _items, ctx_map = _gather_feedback_items(
                tenant_ids, limit=MAX_BATCH_LIMIT
            )
            applied = feedback_themes.apply_feedback_themes_batch_results(
                collected["records"], context_by_custom_id=ctx_map, apply=True
            )
            summary["applied"] = {
                k: applied[k] for k in ("stored", "failed", "skipped")
            }
        return summary

    tenant_ids = _discover_tenant_ids(tenant_id, since_days)
    items, _ctx_map = _gather_feedback_items(tenant_ids, limit=limit)
    reqs = feedback_themes.build_feedback_themes_batch_requests(items)
    report = submit_overnight_json_batch(
        job_name, reqs, tenant_id=tenant_id, apply=apply
    )
    return {**report, "mode": "submit", "tenants_scanned": len(tenant_ids)}


_JOB_RUNNERS = {
    "receipts": _run_receipts_job,
    "mentions": _run_mentions_job,
    "comments": _run_comments_job,
    "feedback": _run_feedback_job,
}


def run_ai_batch_jobs(
    *,
    job: str = "all",
    mode: str = "submit",
    apply: bool = False,
    limit: int = 100,
    tenant_id: int | None = None,
    since_days: int = 45,
) -> dict[str, Any]:
    """Execute one or all overnight AI Batch jobs with safe dry-run defaults."""
    clean_job = (job or "all").strip().lower()
    if clean_job not in JOB_CHOICES:
        raise ValueError(f"job must be one of {JOB_CHOICES}")
    clean_mode = (mode or "submit").strip().lower()
    if clean_mode not in MODE_CHOICES:
        raise ValueError(f"mode must be one of {MODE_CHOICES}")
    capped_limit = max(1, min(int(limit), MAX_BATCH_LIMIT))
    selected = SUPPORTED_JOB_KEYS if clean_job == "all" else (clean_job,)

    results: dict[str, dict[str, Any]] = {}
    for key in selected:
        results[key] = _JOB_RUNNERS[key](
            mode=clean_mode,
            apply=bool(apply),
            limit=capped_limit,
            tenant_id=tenant_id,
            since_days=since_days,
        )
    return {
        "job": clean_job,
        "mode": clean_mode,
        "dry_run": not apply,
        "limit": capped_limit,
        "tenant_id": tenant_id,
        "results": results,
    }


class Command(BaseCommand):
    help = (
        "Submit or collect overnight OpenAI Batch API jobs for receipts, "
        "consumer mentions, comment insights, and feedback themes (dry-run by default)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--job",
            choices=JOB_CHOICES,
            default="all",
            help="Which overnight batch job to run (default: all).",
        )
        parser.add_argument(
            "--mode",
            choices=MODE_CHOICES,
            default="submit",
            help="Batch lifecycle step: submit or collect (default: submit).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help="Plan batches without uploading or calling OpenAI (default unless --apply is passed).",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            default=False,
            help="Submit or collect live OpenAI Batch API jobs (disabled by default).",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help=f"Maximum batch envelopes per job (1..{MAX_BATCH_LIMIT}, default: 100).",
        )
        parser.add_argument(
            "--tenant",
            type=int,
            default=None,
            help="Limit run to a single tenant ID (default: all recent active tenants).",
        )
        parser.add_argument(
            "--since-days",
            type=int,
            default=45,
            help="Lookback window in days for pending receipts and active tenants (default: 45).",
        )

    def handle(self, *args, **opts):
        apply = bool(opts["apply"]) and not bool(opts["dry_run"])
        try:
            summary = run_ai_batch_jobs(
                job=opts["job"],
                mode=opts["mode"],
                apply=apply,
                limit=opts["limit"],
                tenant_id=opts["tenant"],
                since_days=opts["since_days"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(summary))
