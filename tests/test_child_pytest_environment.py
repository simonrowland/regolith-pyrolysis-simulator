from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import pytest_child_environment


REPO_ROOT = Path(__file__).resolve().parents[1]


def _assert_child_does_not_write_outer_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = tmp_path / "x.xml"
    test_file = tmp_path / "test_child.py"
    test_file.write_text("def test_child_passes():\n    pass\n", encoding="utf-8")
    report_option = f"--junitxml={report}"
    monkeypatch.setenv("PYTEST_ADDOPTS", report_option)
    parent_addopts = os.environ["PYTEST_ADDOPTS"]

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n0",
            "-p",
            "no:cacheprovider",
            str(test_file),
        ],
        cwd=REPO_ROOT,
        env=pytest_child_environment.child_pytest_environment(),
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert not report.exists(), "child pytest wrote the outer report file"
    assert os.environ["PYTEST_ADDOPTS"] == parent_addopts


def test_child_pytest_does_not_overwrite_outer_report(tmp_path, monkeypatch) -> None:
    _assert_child_does_not_write_outer_report(tmp_path, monkeypatch)


def test_report_isolation_check_detects_an_unsanitized_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_PLUGINS", raising=False)
    monkeypatch.setattr(
        pytest_child_environment,
        "child_pytest_environment",
        lambda parent=None: dict(os.environ if parent is None else parent),
    )

    with pytest.raises(AssertionError, match="child pytest wrote the outer report file"):
        _assert_child_does_not_write_outer_report(tmp_path, monkeypatch)


def test_child_environment_drops_plugin_overrides(monkeypatch) -> None:
    monkeypatch.setenv("PYTEST_PLUGINS", "report_plugin")

    child_environment = pytest_child_environment.child_pytest_environment()

    assert "PYTEST_PLUGINS" not in child_environment
    assert os.environ["PYTEST_PLUGINS"] == "report_plugin"
