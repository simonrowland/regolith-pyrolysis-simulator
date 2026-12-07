"""Diagnostic regen for the b-1338 runner and coating goldens.

Writes new fixture bytes under ~/scratch and prints every differing JSON
path. It does not assert golden equality. Do not land.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.golden_sections import nodes
from tests.test_runner_smoke import SCENARIOS


def _regen_dir() -> Path:
    directory = Path(os.path.expanduser("~/scratch/pyt-out/b1338-regen-green"))
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _render(token):
    if token is None:
        return "<absent>"
    kind = token["kind"]
    if kind == "null":
        return "null"
    if kind == "f64":
        return json.dumps(float.fromhex(token["hex"]), allow_nan=False)
    if kind in {"boolean", "integer", "string"}:
        return json.dumps(token["value"], allow_nan=False)
    return json.dumps(token, separators=(",", ":"), sort_keys=True)


def _print_leaf_diff(old, new) -> None:
    """One LEAF line per JSON path whose ``nodes`` token changed."""

    before = nodes(old)
    after = nodes(new)
    for path in sorted(set(before) | set(after)):
        left = before.get(path)
        right = after.get(path)
        if left == right:
            continue
        shown = path or "/"
        print(f"LEAF {shown}: {_render(left)} -> {_render(right)}", flush=True)


def _write(filename: str, payload: bytes) -> None:
    destination = _regen_dir() / filename
    destination.write_bytes(payload)
    print(f"WROTE {destination}", flush=True)
    assert destination.read_bytes() == payload


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario["name"])
def test_diag_regen_runner_golden(scenario, runner_golden_loader):
    """Loader and encoding of ``test_runner_golden_fixture_matches``.

    The failing assert compares ``deterministic_gate_payload`` of both
    documents. The committed fixture, and ``scripts/regenerate_runner_goldens.py``,
    store the raw payload in this encoding. The leaf diff is those two documents.
    """

    actual, _capture, expected_text = runner_golden_loader(scenario)
    text = json.dumps(actual, indent=2, allow_nan=False) + "\n"
    _write(scenario["fixture"], text.encode("utf-8"))
    print(f"FIXTURE {scenario['fixture']}", flush=True)
    _print_leaf_diff(json.loads(expected_text), json.loads(text))


def test_diag_regen_coating_default_output():
    """Producer and bytes of the coating default-output golden.

    ``produce_coating_golden`` already returns the pinned serialisation.
    The committed pin is a sha256 in the coating test. The tree has no JSON
    body for that pin, so there is no old document to walk.
    """

    from scripts.regenerate_coating_diagnostic_golden import PIN_RE, TEST_PATH
    from tests.coating_golden import produce_coating_golden

    actual_bytes, engagement = produce_coating_golden()
    filename = "coating_diagnostic_default_output.json"
    _write(filename, actual_bytes)
    match = PIN_RE.search(TEST_PATH.read_text(encoding="utf-8"))
    committed = match.group(2) if match is not None else "<pin missing>"
    produced = hashlib.sha256(actual_bytes).hexdigest()
    print(f"FIXTURE {filename}", flush=True)
    print(f"COMMITTED_SHA256 {committed}", flush=True)
    print(f"NEW_SHA256 {produced}", flush=True)
    print(
        "NO-JSON-FIXTURE the coating default output is a sha256 pin in "
        "tests/test_coating_rate.py; the tree has no JSON body to leaf-diff",
        flush=True,
    )
    print(
        "ENGAGEMENT " + json.dumps(engagement, sort_keys=True, allow_nan=False),
        flush=True,
    )
