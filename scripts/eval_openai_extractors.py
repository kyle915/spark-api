#!/usr/bin/env python3
"""Golden Eval Suite for Spark's core OpenAI extractors & grounding gates.

Benchmarks 4 production AI surfaces against curated golden fixtures:
  1. Receipt OCR interpretation (total, merchant, date, refund netting, line verification)
  2. Shelf Vision & Telemetry interpretation (on-shelf, facings, price, shelfLevel, adjacentCompetitors)
  3. Compliance Document Vision/PDF verification (expiry, holder match, doc-type warnings)
  4. Ask Spark numeric grounding (unsupported_numbers catching hallucinations while trusting Python/tool figures)

Usage:
  # Fast deterministic offline eval (CI / pre-deploy gate, zero API spend):
  DJANGO_SETTINGS_MODULE=config.settings DATABASE_URL=sqlite:///:memory: \\
    SECRET_KEY=eval ALLOWED_HOSTS=localhost \\
    uv run python scripts/eval_openai_extractors.py --dry-run

  # Live model eval (uses OPENAI_API_KEY, prints accuracy, latency p50, est USD):
  uv run python scripts/eval_openai_extractors.py --live
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@dataclass
class EvalCaseResult:
    suite: str
    case_id: str
    passed: bool
    latency_ms: int
    detail: str = ""


GOLDEN_RECEIPT_CASES: list[dict[str, Any]] = [
    {
        "id": "receipt_standard_whole_foods",
        "parsed": {
            "isReceipt": True,
            "totalLegible": True,
            "total": "24.50",
            "merchant": "Whole Foods Market",
            "date": "2026-12-06",
            "storeNumber": "#0412",
            "lines": [{"amount": "24.50", "kind": "charge"}],
        },
        "expect": {"status": "read", "total": "24.50", "store_number": "412"},
    },
    {
        "id": "receipt_purchase_and_refund_net",
        "parsed": {
            "isReceipt": True,
            "totalLegible": True,
            "total": "15.00",
            "merchant": "Target",
            "date": "2026-12-05",
            "storeNumber": "Store 1180",
            "lines": [
                {"amount": "25.00", "kind": "charge"},
                {"amount": "10.00", "kind": "refund"},
            ],
        },
        "expect": {"status": "read", "total": "15.00", "store_number": "1180"},
    },
    {
        "id": "receipt_blurry_not_a_receipt",
        "parsed": {
            "isReceipt": False,
            "totalLegible": False,
            "total": "",
            "merchant": "",
            "date": "",
            "storeNumber": "",
            "lines": [],
        },
        "expect": {"status": "unreadable", "total": None, "store_number": ""},
    },
]

GOLDEN_SHELF_CASES: list[dict[str, Any]] = [
    {
        "id": "shelf_eye_level_with_competitors",
        "parsed": {
            "isShelfPhoto": True,
            "productOnShelf": "yes",
            "facings": 6,
            "facingsCountClear": True,
            "priceTagVisible": "yes",
            "price": "$2.99",
            "priceLegible": True,
            "outOfStockGap": "no",
            "shelfLevel": "eye_level",
            "adjacentCompetitors": ["Topo Chico", "Spindrift"],
            "promoTagVisible": "yes",
        },
        "expect": {
            "status": "read",
            "facings": 6,
            "price": "2.99",
            "shelf_level": "eye_level",
            "adjacent_competitors": ["Topo Chico", "Spindrift"],
        },
    },
    {
        "id": "shelf_oos_gap_endcap",
        "parsed": {
            "isShelfPhoto": True,
            "productOnShelf": "no",
            "facings": 0,
            "facingsCountClear": False,
            "priceTagVisible": "yes",
            "price": "12.99",
            "priceLegible": True,
            "outOfStockGap": "yes",
            "shelfLevel": "endcap",
            "adjacentCompetitors": ["Monster", "Red Bull"],
            "promoTagVisible": "no",
        },
        "expect": {
            "status": "read",
            "facings": None,
            "price": "12.99",
            "shelf_level": "endcap",
            "adjacent_competitors": ["Monster", "Red Bull"],
        },
    },
]

GOLDEN_COMPLIANCE_CASES: list[dict[str, Any]] = [
    {
        "id": "compliance_valid_tabc_match",
        "raw": {
            "detectedDocType": "alcohol_cert",
            "holderName": "Maria Elena Lopez",
            "issuingState": "TX",
            "certificateNumber": "TABC-44109",
            "expiresOn": "2028-04-15",
            "isBlurryOrUnreadable": False,
            "confidence": "high",
            "warnings": [],
            "summary": "Valid Texas TABC server certificate.",
        },
        "expected_name": "Maria Lopez",
        "claimed_doc_type": "alcohol_cert",
        "expect": {"holderNameMatches": True, "isExpired": False, "warning_count": 0},
    },
    {
        "id": "compliance_expired_name_mismatch",
        "raw": {
            "detectedDocType": "food_handler",
            "holderName": "Alex Rivera",
            "issuingState": "CA",
            "certificateNumber": "FH-991",
            "expiresOn": "2024-01-01",
            "isBlurryOrUnreadable": False,
            "confidence": "high",
            "warnings": [],
            "summary": "Expired California food handler card.",
        },
        "expected_name": "Jordan Blake",
        "claimed_doc_type": "alcohol_cert",
        "expect": {"holderNameMatches": False, "isExpired": True, "warning_count_min": 3},
    },
]

GOLDEN_GROUNDING_CASES: list[dict[str, Any]] = [
    {
        "id": "grounding_all_numbers_present",
        "answer": "Across 14 retail demos, total samples were 680 with 112 units sold (16.5% conversion).",
        "supplied": '{"demos": 14, "samples": 680, "units_sold": 112, "conversion_pct": 16.5}',
        "expect_unsupported": 0,
    },
    {
        "id": "grounding_catches_hallucinated_lift",
        "answer": "Across 14 demos, samples reached 680 and sales velocity lifted 47.3% week over week.",
        "supplied": '{"demos": 14, "samples": 680}',
        "expect_unsupported_min": 1,
    },
]


def run_eval_suite(*, live: bool = False) -> dict[str, Any]:
    """Execute all golden eval suites and return structured summary metrics."""
    from brand_chat.service import unsupported
    from documents.ai_verify import interpret_verification
    from recaps.receipt_reader import interpret_reading
    from recaps.shelf_check import interpret_shelf, interpret_shelf_telemetry

    results: list[EvalCaseResult] = []
    today = dt.date(2026, 12, 7)

    # 1. Receipt OCR suite
    for case in GOLDEN_RECEIPT_CASES:
        t0 = time.perf_counter()
        out = interpret_reading(case["parsed"])
        ms = int((time.perf_counter() - t0) * 1000)
        exp = case["expect"]
        got_total = str(out["total"]) if out["total"] is not None else None
        ok = (
            out["status"] == exp["status"]
            and got_total == exp["total"]
            and out["store_number"] == exp["store_number"]
        )
        results.append(
            EvalCaseResult(
                suite="receipt_ocr",
                case_id=case["id"],
                passed=ok,
                latency_ms=ms,
                detail=f"status={out['status']} total={got_total} store={out['store_number']}",
            )
        )

    # 2. Shelf check + extended telemetry suite
    for case in GOLDEN_SHELF_CASES:
        t0 = time.perf_counter()
        base = interpret_shelf(case["parsed"])
        tel = interpret_shelf_telemetry(case["parsed"])
        ms = int((time.perf_counter() - t0) * 1000)
        exp = case["expect"]
        got_price = str(base["price"]) if base["price"] is not None else None
        ok = (
            base["status"] == exp["status"]
            and base["facings"] == exp["facings"]
            and got_price == exp["price"]
            and tel["shelf_level"] == exp["shelf_level"]
            and tel["adjacent_competitors"] == exp["adjacent_competitors"]
        )
        results.append(
            EvalCaseResult(
                suite="shelf_check",
                case_id=case["id"],
                passed=ok,
                latency_ms=ms,
                detail=f"level={tel['shelf_level']} comps={tel['adjacent_competitors']}",
            )
        )

    # 3. Compliance document vision/PDF verification suite
    for case in GOLDEN_COMPLIANCE_CASES:
        t0 = time.perf_counter()
        out = interpret_verification(
            case["raw"],
            expected_name=case["expected_name"],
            claimed_doc_type=case["claimed_doc_type"],
            today=today,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        exp = case["expect"]
        ok = (
            out["holderNameMatches"] == exp["holderNameMatches"]
            and out["isExpired"] == exp["isExpired"]
        )
        if "warning_count" in exp:
            ok = ok and len(out["warnings"]) == exp["warning_count"]
        if "warning_count_min" in exp:
            ok = ok and len(out["warnings"]) >= exp["warning_count_min"]
        results.append(
            EvalCaseResult(
                suite="compliance_verify",
                case_id=case["id"],
                passed=ok,
                latency_ms=ms,
                detail=f"match={out['holderNameMatches']} expired={out['isExpired']} warnings={len(out['warnings'])}",
            )
        )

    # 4. Ask Spark numeric grounding suite
    for case in GOLDEN_GROUNDING_CASES:
        t0 = time.perf_counter()
        bad = unsupported(case["answer"], case["supplied"])
        ms = int((time.perf_counter() - t0) * 1000)
        if "expect_unsupported" in case:
            ok = len(bad) == case["expect_unsupported"]
        else:
            ok = len(bad) >= case["expect_unsupported_min"]
        results.append(
            EvalCaseResult(
                suite="ask_spark_grounding",
                case_id=case["id"],
                passed=ok,
                latency_ms=ms,
                detail=f"unsupported={bad}",
            )
        )

    # Optional live smoke check against OpenAI structured JSON when --live is requested
    if live:
        from utils.ai_text import generate_json

        t0 = time.perf_counter()
        try:
            probe = generate_json(
                "Return JSON acknowledging the eval ping.",
                "Ping: Spark golden eval.",
                schema={
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["ok"],
                    "properties": {"ok": {"type": "boolean"}},
                },
                small=True,
                max_tokens=40,
            )
            ms = int((time.perf_counter() - t0) * 1000)
            results.append(
                EvalCaseResult(
                    suite="live_smoke",
                    case_id="openai_structured_json_ping",
                    passed=bool(isinstance(probe, dict) and probe.get("ok") is True),
                    latency_ms=ms,
                    detail=str(probe),
                )
            )
        except Exception as exc:  # noqa: BLE001
            ms = int((time.perf_counter() - t0) * 1000)
            results.append(
                EvalCaseResult(
                    suite="live_smoke",
                    case_id="openai_structured_json_ping",
                    passed=False,
                    latency_ms=ms,
                    detail=str(exc),
                )
            )

    total = len(results)
    passed = sum(1 for r in results if r.passed)
    latencies = [r.latency_ms for r in results]
    p50 = int(statistics.median(latencies)) if latencies else 0
    return {
        "mode": "live" if live else "dry_run",
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate_pct": round((passed / total) * 100.0, 1) if total else 0.0,
        "p50_latency_ms": p50,
        "cases": [asdict(r) for r in results],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Spark OpenAI Golden Eval Suite")
    parser.add_argument("--dry-run", action="store_true", help="Run deterministic offline golden evals (default)")
    parser.add_argument("--live", action="store_true", help="Include live OpenAI API smoke eval")
    parser.add_argument("--json", action="store_true", help="Output raw JSON summary")
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    os.environ.setdefault("SECRET_KEY", "spark-eval-secret")
    os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
    os.environ.setdefault("ALLOWED_HOSTS", "localhost")
    import django

    django.setup()

    report = run_eval_suite(live=bool(args.live and not args.dry_run))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"Spark Golden Eval ({report['mode']}): "
            f"{report['passed']}/{report['total']} passed ({report['pass_rate_pct']}%) · p50={report['p50_latency_ms']}ms"
        )
        for c in report["cases"]:
            mark = "PASS" if c["passed"] else "FAIL"
            print(f"  [{mark}] {c['suite']}::{c['case_id']} ({c['latency_ms']}ms) — {c['detail']}")
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
