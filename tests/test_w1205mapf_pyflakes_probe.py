from __future__ import annotations

import importlib.metadata
import io
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

BASE_SHA = "73a835cd2c12af316155b5378d2ef5bc7575bf65"
TOUCHED_PYTHON = (
    "simulator/battery/fo2_ladder.py",
    "simulator/battery/generators/bench.py",
    "simulator/battery/score.py",
    "tests/battery/test_fo2_ladder.py",
    "tests/battery/test_melt_activity_requirements.py",
    "tests/battery/test_phase_composition_rows.py",
    "tests/battery/test_score.py",
)


def _ensure_pyflakes_410(tmp_path: Path) -> None:
    try:
        version = importlib.metadata.version("pyflakes")
    except importlib.metadata.PackageNotFoundError:
        version = ""
    if version != "4.1.0":
        target = tmp_path / "pyflakes-4.1.0"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-deps",
                "--target",
                str(target),
                "pyflakes==4.1.0",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        sys.path.insert(0, str(target))
        importlib.invalidate_caches()


def _count(source: str, filename: str) -> int:
    from pyflakes.api import check
    from pyflakes.reporter import Reporter

    stdout = io.StringIO()
    stderr = io.StringIO()
    return check(source, filename, Reporter(stdout, stderr))


def test_pyflakes_410_touched_file_counts_do_not_rise(tmp_path) -> None:
    _ensure_pyflakes_410(tmp_path)
    version = importlib.metadata.version("pyflakes")
    assert version == "4.1.0"

    base_counts = {}
    tip_counts = {}
    for path in TOUCHED_PYTHON:
        base_source = subprocess.run(
            ["git", "show", f"{BASE_SHA}:{path}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        tip_source = Path(path).read_text()
        base_counts[path] = _count(base_source, path)
        tip_counts[path] = _count(tip_source, path)

    base_total = sum(base_counts.values())
    tip_total = sum(tip_counts.values())
    warnings.warn(
        f"pyflakes {version}; base {BASE_SHA}: {base_total} {base_counts}; "
        f"tip: {tip_total} {tip_counts}",
        UserWarning,
        stacklevel=1,
    )
    assert tip_total <= base_total
