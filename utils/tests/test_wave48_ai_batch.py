"""Wave 48 Track 2 tests: overnight AI batch command, workflow, re-exports, and fallbacks."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from datetime import date
from pathlib import Path
from unittest import mock

import pytest
from django.core.management import call_command
from django.http import JsonResponse
from django.test import RequestFactory, override_settings

from consumer_mentions import tagging as cm_tagging
from consumer_mentions import vocabulary as cm_vocab
from digest.cron_views import AiBatchOvernightView, _registered_views
from recaps import (
    comment_insights,
    feedback_themes,
    mutation_helpers,
    mutations,
    receipt_reader,
    report_math_helpers,
    report_types,
)
from recaps.management.commands import run_ai_batch_jobs as batch_cmd
from tenants.models import TenantFeedbackThemes

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ai-batch-overnight.yml"


def _forbid_paid_call(*_args, **_kwargs):
    raise AssertionError("Paid API or blob download must not run in dry-run mode")


class _FakeQuerySet:
    def __init__(self, rows: list):
        self._rows = rows

    def count(self) -> int:
        return len(self._rows)

    def exists(self) -> bool:
        return bool(self._rows)

    def __getitem__(self, item):
        return self._rows[item]


def _setup_dry_run_stubs(monkeypatch):
    """Stub DB reads with synthetic pending items so every job builds envelopes offline."""
    monkeypatch.setattr(batch_cmd, "_discover_tenant_ids", lambda _tid, _days: [7])

    # Receipts: pending queryset count=2, never downloads GCS blobs in dry-run.
    monkeypatch.setattr(
        receipt_reader,
        "pending_receipt_files",
        lambda **_kw: _FakeQuerySet([object(), object()]),
    )

    # Consumer mentions: 1 pending recap comment.
    cm_comment = cm_tagging.Comment(
        recap="C1", kind=cm_tagging.KIND_GENERAL, text="Crisp taste, better than Red Bull!"
    )
    monkeypatch.setattr(cm_tagging, "recap_comments", lambda _tid: {"C1": [cm_comment]})
    monkeypatch.setattr(cm_tagging, "pending", lambda _tid, _c: ["C1"])
    monkeypatch.setattr(cm_tagging, "left_for_later", lambda _tid, _keys: set())
    monkeypatch.setattr(
        cm_tagging, "tenant_names", lambda _tid: ("Spark Soda", [(1, "Citrus Burst")])
    )
    ensure_calls: list[bool] = []

    def _fake_ensure(_tid, *, save=True):
        ensure_calls.append(save)
        return [{"key": "taste", "label": "Taste", "polarity": "praise"}]

    monkeypatch.setattr(cm_vocab, "ensure_themes", _fake_ensure)

    # Comment insights + feedback themes: 3 comments mentioning product.
    fb_comments = [
        feedback_themes.Comment(recap="C1", kind="general", text="Loved Citrus Burst!"),
        feedback_themes.Comment(recap="C2", kind="general", text="Citrus Burst was super crisp."),
        feedback_themes.Comment(recap="C3", kind="decline", text="Price felt high on Citrus Burst."),
    ]
    monkeypatch.setattr(
        feedback_themes, "gather_comments", lambda *_a, **_kw: (fb_comments, False)
    )
    monkeypatch.setattr(
        comment_insights,
        "tenant_names",
        lambda _tid: ("Spark Soda", [(1, "Citrus Burst")]),
    )
    monkeypatch.setattr(comment_insights, "_stored", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        TenantFeedbackThemes.objects,
        "filter",
        lambda **_kw: _FakeQuerySet([]),
    )

    # Guard all paid OpenAI + GCS endpoints.
    for target in (
        "utils.ai_text._post_json",
        "utils.ai_text.upload_batch_file",
        "utils.ai_text.create_batch",
        "utils.ai_text.get_batch",
        "utils.ai_text.download_file_content",
        "utils.gcs.download_blob_bytes",
    ):
        monkeypatch.setattr(target, _forbid_paid_call)

    return ensure_calls


@pytest.mark.parametrize("job_key", ["all", "receipts", "mentions", "comments", "feedback"])
def test_run_ai_batch_jobs_dry_run_makes_zero_paid_calls(monkeypatch, job_key):
    ensure_calls = _setup_dry_run_stubs(monkeypatch)

    out = io.StringIO()
    call_command(
        "run_ai_batch_jobs",
        "--dry-run",
        "--job",
        job_key,
        "--limit",
        "10",
        "--tenant",
        "7",
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert payload["job"] == job_key
    assert payload["tenant_id"] == 7

    expected_keys = (
        ("receipts", "mentions", "comments", "feedback")
        if job_key == "all"
        else (job_key,)
    )
    assert tuple(payload["results"].keys()) == expected_keys
    for key in expected_keys:
        res = payload["results"][key]
        assert res["dry_run"] is True
        assert res["status"] == "dry_run"
        assert res["queued"] >= 1
    if "mentions" in expected_keys:
        assert ensure_calls == [False]


def test_run_ai_batch_jobs_defaults_to_dry_run_without_flag(monkeypatch):
    ensure_calls = _setup_dry_run_stubs(monkeypatch)

    out = io.StringIO()
    call_command("run_ai_batch_jobs", "--job", "all", stdout=out)
    payload = json.loads(out.getvalue())
    assert payload["dry_run"] is True
    assert ensure_calls == [False]


def test_run_ai_batch_jobs_collect_dry_run_makes_zero_http_calls(monkeypatch):
    monkeypatch.setattr("utils.ai_text.get_batch", _forbid_paid_call)
    monkeypatch.setattr(
        "utils.batch_jobs.get_active_batch_id",
        lambda job_name, tenant_id=None: "batch_abc123" if job_name == "receipt_reader" else "",
    )

    summary = batch_cmd.run_ai_batch_jobs(job="all", mode="collect", apply=False)
    assert summary["dry_run"] is True
    assert summary["results"]["receipts"]["status"] == "dry_run"
    assert summary["results"]["receipts"]["batch_id"] == "batch_abc123"
    assert summary["results"]["mentions"]["status"] == "no_active_batch"
    assert summary["results"]["comments"]["status"] == "no_active_batch"
    assert summary["results"]["feedback"]["status"] == "no_active_batch"


def test_run_ai_batch_jobs_live_submit_delegates_to_batch_jobs(monkeypatch):
    _setup_dry_run_stubs(monkeypatch)
    submitted: list[tuple[str, int, bool]] = []

    def _fake_submit(job_name, reqs, *, tenant_id=None, apply=False, **_kw):
        submitted.append((job_name, len(reqs), apply))
        return {
            "job": job_name,
            "dry_run": not apply,
            "queued": len(reqs),
            "jsonl_bytes": 128,
            "input_file_id": "file_123",
            "batch_id": f"batch_{job_name}",
            "status": "in_progress",
        }

    monkeypatch.setattr("utils.batch_jobs.submit_overnight_json_batch", _fake_submit)
    monkeypatch.setattr(
        "utils.gcs.download_blob_bytes", lambda *_a, **_kw: b"fake-jpeg"
    )
    monkeypatch.setattr(
        "recaps.pdf.downscale_image_bytes", lambda data, **_kw: data
    )

    class _FakeReceiptFile:
        def __init__(self, file_id: int):
            self.id = file_id
            self.url = f"https://storage.googleapis.com/bucket/receipt_{file_id}.jpg"
            self.custom_recap = type("CR", (), {"tenant_id": 7})()

    monkeypatch.setattr(
        receipt_reader,
        "pending_receipt_files",
        lambda **_kw: _FakeQuerySet([_FakeReceiptFile(11)]),
    )
    monkeypatch.setattr(
        receipt_reader, "brand_hint_for_tenant", lambda _tid: ("Spark Soda", set())
    )

    summary = batch_cmd.run_ai_batch_jobs(
        job="all", mode="submit", apply=True, limit=10, tenant_id=7
    )
    assert summary["dry_run"] is False
    assert [name for name, _n, _apply in submitted] == [
        "receipt_reader",
        "consumer_mentions",
        "comment_insights",
        "feedback_themes",
    ]
    assert all(count >= 1 and apply is True for _name, count, apply in submitted)


@override_settings(INTERNAL_CRON_SECRET="cron-secret-wave48")
def test_ai_batch_overnight_cron_view_guards_and_defaults_dry_run(monkeypatch):
    assert _registered_views()["ai-batch-overnight"] is AiBatchOvernightView
    view = AiBatchOvernightView.as_view()
    rf = RequestFactory()

    deny = view(rf.post("/internal/cron/ai-batch-overnight"))
    assert deny.status_code in (401, 403)

    bad_job = view(
        rf.post(
            "/internal/cron/ai-batch-overnight?job=bogus",
            HTTP_X_CRON_SECRET="cron-secret-wave48",
        )
    )
    assert bad_job.status_code == 400

    bad_mode = view(
        rf.post(
            "/internal/cron/ai-batch-overnight?mode=bogus",
            HTTP_X_CRON_SECRET="cron-secret-wave48",
        )
    )
    assert bad_mode.status_code == 400

    _setup_dry_run_stubs(monkeypatch)
    with mock.patch("digest.cron_views.cron_advisory_lock") as lock_mock:
        lock_mock.return_value.__enter__.return_value = True
        lock_mock.return_value.__exit__.return_value = False
        resp = view(
            rf.post(
                "/internal/cron/ai-batch-overnight?job=all&limit=5&tenant=7",
                HTTP_X_CRON_SECRET="cron-secret-wave48",
            )
        )
    assert resp.status_code == 200
    assert isinstance(resp, JsonResponse)
    body = json.loads(resp.content)
    assert body["ok"] is True
    assert body["dry_run"] is True
    assert set(body["results"].keys()) == {"receipts", "mentions", "comments", "feedback"}


def _load_yaml(path: Path) -> dict | None:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-untyped]

        return yaml.safe_load(text)
    except ModuleNotFoundError:
        pass
    ruby = shutil.which("ruby")
    if ruby:
        proc = subprocess.run(
            [ruby, "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), aliases: true))", str(path)],
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(proc.stdout)
    return None


def test_ai_batch_overnight_workflow_yaml_is_valid_and_dry_run_safe():
    wf_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "schedule:" in wf_text
    assert "workflow_dispatch:" in wf_text
    assert "INTERNAL_CRON_SECRET" in wf_text
    assert "X-Cron-Secret" in wf_text
    assert "/internal/cron/ai-batch-overnight" in wf_text
    assert "|| 'true'" in wf_text
    assert 'default: "true"' in wf_text

    doc = _load_yaml(WORKFLOW_PATH)
    if doc is not None:
        # YAML 1.1 parsers convert bare `on` into boolean True (JSON string "true").
        triggers = doc.get("on") or doc.get(True) or doc.get("true")
        assert isinstance(triggers, dict)
        assert "schedule" in triggers and triggers["schedule"]
        inputs = triggers["workflow_dispatch"]["inputs"]
        assert inputs["dry_run"]["default"] == "true"
        assert inputs["job"]["options"] == [
            "all",
            "receipts",
            "mentions",
            "comments",
            "feedback",
        ]
        step_env = doc["jobs"]["ai-batch-overnight"]["steps"][0]["env"]
        assert step_env["CRON_URL"].endswith("/internal/cron/ai-batch-overnight")
        assert "|| 'true'" in step_env["DRY_RUN"]
        assert "INTERNAL_CRON_SECRET" in step_env["CRON_SECRET"]


def test_extracted_mega_file_helpers_are_reexported_identically():
    for name in (
        "_find_custom_recap_file_by_flexible_id",
        "_find_tenant_file_category_by_flexible_id",
        "_get_event_by_flexible_id",
        "_assert_ba_recap_has_receipt",
        "_assert_ba_recap_no_multiple_receipts",
        "_stamp_recap_approval",
        "_stamp_recap_archive",
    ):
        assert getattr(mutations, name) is getattr(mutation_helpers, name)

    for name in (
        "_pace_pct",
        "_GOAL_CANCELLED_STATUS_SLUGS",
        "_compute_goal_forecast",
    ):
        assert getattr(report_types, name) is getattr(report_math_helpers, name)

    assert report_types._pace_pct(15, 10) == 150.0
    assert report_types._pace_pct(10, 0) == 0.0
    forecast = report_types._compute_goal_forecast(
        year=2026,
        today=date(2026, 7, 2),
        target=100,
        current=60,
        recent_30=10,
        completed_demos=12,
        scheduled_demos_remaining=5,
    )
    assert forecast["pace_status"] == "ahead"
    assert forecast["remaining_needed"] == 40
    assert forecast["avg_per_demo"] == 5.0
    assert forecast["estimated_demos_needed"] == 8


def test_legacy_model_fallbacks_remain_behind_current_models():
    from events import recap_store_geocoder as geocoder
    from tenants import brand_kit_studio as studio
    from utils import ai_text

    assert geocoder._FLAGSHIP_FALLBACK_MODELS == ("gpt-6.2-sol", "gpt-5.4")
    with override_settings(
        OPENAI_MODEL="gpt-6.1-terra",
        OPENAI_MODEL_SMALL="gpt-6.1-terra",
        OPENAI_MODEL_REASONING="gpt-6.2-sol",
        OPENAI_IMAGE_MODEL="gpt-image-2.6-sunburst",
        OPENAI_IMAGE_FALLBACK_MODEL="gpt-image-2.6-flare",
    ):
        assert studio._candidate_models() == [
            "gpt-image-2.6-sunburst",
            "gpt-image-2.6-flare",
        ]
        assert ai_text._model_candidates()[0] == "gpt-6.1-terra"
        assert ai_text._model_candidates(small=True)[0] == "gpt-6.1-terra"
        assert ai_text._model_candidates(reasoning=True)[:2] == [
            "gpt-6.2-sol",
            "gpt-6.1-terra",
        ]
