#!/usr/bin/env python3
"""Fail when mypy errors increase above the checked-in baseline."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT_DIR / "mypy_baseline"


def main() -> int:
    baseline = int(BASELINE_PATH.read_text(encoding="utf-8").strip() or "0")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "bot/",
            "core/",
            "main.py",
            "--ignore-missing-imports",
            "--no-error-summary",
        ],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if result.returncode not in (0, 1):
        print(f"mypy failed to execute properly (exit code {result.returncode})")
        print(result.stdout)
        print(result.stderr)
        return result.returncode or 2
    errors = len(re.findall(r"(?m)^.+:\d+: error:", result.stdout + result.stderr))
    print(f"mypy errors: {errors}; baseline: {baseline}")
    if errors > baseline:
        print(result.stdout)
        print(result.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
