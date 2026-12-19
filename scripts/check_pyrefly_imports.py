#!/usr/bin/env python3
"""Blocking Pyrefly gate for real import/name bugs (missing-import, missing-module-attribute).

Runs Pyrefly over the given paths (or all changed `.py` files against a base ref)
and fails CI on import/module-attribute errors that crash at runtime (like
importing a nonexistent helper from a sibling module), while letting advisory
Django-stub typing noise remain non-blocking in the full summary step.
"""

from __future__ import annotations

import re
import subprocess
import sys

BLOCKING_KINDS = (
    "missing-import",
    "missing-module-attribute",
    "bad-import",
)
ERROR_LINE_RE = re.compile(r"^ERROR .* \[([a-z0-9-]+)\]\s*$")


def _changed_py_files(base_ref: str) -> list[str]:
    try:
        out = subprocess.check_output(
            ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref, "HEAD", "--", "*.py"],
            text=True,
        )
    except subprocess.CalledProcessError:
        return []
    return [p.strip() for p in out.splitlines() if p.strip() and "/migrations/" not in f"/{p}"]


def main(argv: list[str]) -> int:
    paths = list(argv)
    if len(paths) == 2 and paths[0] == "--diff-base":
        paths = _changed_py_files(paths[1])
        if not paths:
            print("No changed Python files to check for import errors.")
            return 0

    cmd = ["uv", "run", "pyrefly", "check", "--output-format", "full-text", *paths]
    proc = subprocess.run(cmd, text=True, capture_output=True)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    lines = combined.splitlines()

    hits: list[str] = []
    for idx, line in enumerate(lines):
        match = ERROR_LINE_RE.match(line.strip())
        if match and match.group(1) in BLOCKING_KINDS:
            ctx = lines[idx : min(len(lines), idx + 2)]
            hits.append("\n".join(ctx))

    if hits:
        print(f"Found {len(hits)} blocking Pyrefly import error(s):", file=sys.stderr)
        for hit in hits:
            print(hit, file=sys.stderr)
        return 1

    print(f"OK: zero blocking Pyrefly import errors across {len(paths) or 'all'} target(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
