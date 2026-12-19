#!/usr/bin/env python3
"""Check `.github/workflows/*.yml` parity between `develop` and `main`.

Because GitHub's default branch for `spark-api` is `main` while Cloud Run
deploys from `develop`, any new `workflow_dispatch` YAML added only to
`develop` returns HTTP 404 from `gh workflow run` until synced to `main`.

Run after adding or updating manual workflow files:
    python3 scripts/check_workflow_sync.py
"""

from __future__ import annotations

import subprocess
import sys


def _list_workflows(ref: str) -> dict[str, str]:
    out = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", ref, "--", ".github/workflows"],
        text=True,
    )
    paths = [p.strip() for p in out.splitlines() if p.strip().endswith((".yml", ".yaml"))]
    hashes: dict[str, str] = {}
    for path in paths:
        sha = subprocess.check_output(
            ["git", "rev-parse", f"{ref}:{path}"],
            text=True,
        ).strip()
        hashes[path] = sha
    return hashes


# CI/deploy workflows whose branch triggers target `develop` only. They still
# live on `main` (so `workflow_dispatch` on the default branch does not 404),
# but their `paths-ignore` and action-version edits are intentionally allowed
# to evolve on `develop` without failing parity checks on shared ops workflows.
DEVELOP_ONLY_CI_WORKFLOWS = frozenset(
    {
        ".github/workflows/deploy-cloud-run.yml",
        ".github/workflows/tests.yml",
    }
)


def main() -> int:
    try:
        dev = _list_workflows("develop")
        main_wfs = _list_workflows("main")
    except subprocess.CalledProcessError as exc:
        print(f"Could not inspect git refs: {exc}", file=sys.stderr)
        return 2

    missing_on_main = sorted(set(dev) - set(main_wfs))
    checked_shared = sorted((set(dev) & set(main_wfs)) - DEVELOP_ONLY_CI_WORKFLOWS)
    drifted = sorted(p for p in checked_shared if dev[p] != main_wfs[p])

    if not missing_on_main and not drifted:
        skipped = len((set(dev) & set(main_wfs)) & DEVELOP_ONLY_CI_WORKFLOWS)
        print(
            f"OK: {len(checked_shared)} shared workflow files match between develop "
            f"and main ({skipped} develop-only CI files allowlisted)."
        )
        return 0

    if missing_on_main:
        print("Missing on main (will 404 on gh workflow run):")
        for path in missing_on_main:
            print(f"  - {path}")
    if drifted:
        print("Drifted between develop and main:")
        for path in drifted:
            print(f"  - {path}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
