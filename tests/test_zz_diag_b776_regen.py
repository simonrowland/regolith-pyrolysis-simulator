"""Diagnostic-only b-776 golden regeneration. Do not land this file."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

from tests.golden_sections import nodes, partition
from tests.test_golden_sections import _section_content_digest
from tests.test_runner_smoke import (
    FIXTURES_DIR,
    SCENARIO_FLUX_LEDGER_PINS,
    SCENARIOS,
    _flux_ledger_pins,
    _run_scenario,
)


ROOT = Path.cwd()
REGEN_DIR = Path(os.path.expanduser("~/scratch/pyt-out/b776-regen"))
RUNNER_LAYOUT = ROOT / "tests/fixtures/golden_sections/runner-layout.json"


def _write(name: str, raw: bytes) -> Path:
    REGEN_DIR.mkdir(parents=True, exist_ok=True)
    destination = REGEN_DIR / name
    destination.write_bytes(raw)
    print(f"WROTE {destination}", flush=True)
    return destination


def _render(token) -> str:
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


def _print_leaf_diff(before, after) -> None:
    old_nodes = nodes(before)
    new_nodes = nodes(after)
    for path in sorted(set(old_nodes) | set(new_nodes)):
        old = old_nodes.get(path)
        new = new_nodes.get(path)
        if old != new:
            print(
                f"LEAF {path or '/'}: {_render(old)} -> {_render(new)}",
                flush=True,
            )


def _runner_regen():
    from simulator import engine_local_config
    from tests.binding_admission_fixtures import isolate_engine_local_config

    scenario = next(
        item for item in SCENARIOS
        if item["name"] == "lunar_mare_low_ti_C0_24h"
    )
    source_path = engine_local_config.config_path()
    with tempfile.TemporaryDirectory(
        prefix="b776-runner-engine-config-"
    ) as temp:
        with isolate_engine_local_config(
            Path(temp) / "engines",
            source_path=source_path,
        ):
            payload, capture = _run_scenario(scenario, capture=True)

    assert payload.get("status") == "ok", (
        payload.get("status"), payload.get("reason"),
        payload.get("error_message"),
    )
    fixture_path = FIXTURES_DIR / scenario["fixture"]
    fixture_bytes = (
        json.dumps(payload, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    _write(scenario["fixture"], fixture_bytes)
    _print_leaf_diff(
        json.loads(fixture_path.read_text(encoding="utf-8")),
        json.loads(fixture_bytes),
    )

    layout = json.loads(RUNNER_LAYOUT.read_text(encoding="utf-8"))
    old_layout_sha = layout[scenario["name"]]["content_sha256"]
    new_layout_sha = _section_content_digest(partition(payload))
    layout[scenario["name"]]["content_sha256"] = new_layout_sha
    layout_bytes = (
        json.dumps(layout, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    _write("runner-layout.json", layout_bytes)
    print(
        "RUNNER_LAYOUT_CONTENT_SHA256 "
        f"{old_layout_sha} -> {new_layout_sha}",
        flush=True,
    )
    _print_leaf_diff(
        json.loads(RUNNER_LAYOUT.read_text(encoding="utf-8")),
        json.loads(layout_bytes),
    )

    smoke_pins = _flux_ledger_pins(payload, capture)
    old_smoke_pins = SCENARIO_FLUX_LEDGER_PINS[scenario["name"]]
    for name in ("ledger_sha256", "flux_maps_sha256"):
        print(
            f"RUNNER_SMOKE_{name.upper()} "
            f"{old_smoke_pins[name]} -> {smoke_pins[name]}",
            flush=True,
        )
    return scenario["name"], new_layout_sha, smoke_pins


def _fog_ledger_regen():
    from simulator.runner import PyrolysisRun
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )
    from tests.test_condensation_vapour_fog_ledger import (
        _LEDGER_DIGEST,
        ledger_digest,
    )

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=24,
        mass_kg=1000.0,
        backend_name="internal-analytical",
        force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    result = run._run_session(session)
    assert result["status"] == "ok", (
        result.get("status"), result.get("reason"),
        result.get("error_message"),
    )
    deterministic_gate_payload(session.simulator)
    assert session.simulator._condensation_model.vapour_fog_history
    digest = ledger_digest(
        session.simulator.atom_ledger.kg_by_account(),
        session.simulator.product_ledger(),
    )
    old_digest = _LEDGER_DIGEST["lunar_c0_24h"]
    print(f"FOG_LEDGER_lunar_c0_24h {old_digest} -> {digest}", flush=True)
    return digest


def test_diag_regen_b776_lunar_runner_and_fog_goldens():
    """Write candidate bytes and print leaf/hash deltas; make no golden asserts."""

    if not (ROOT / "tests/test_runner_smoke.py").is_file():
        raise RuntimeError("run this diagnostic from the repository root")
    scenario_name, new_layout_sha, smoke_pins = _runner_regen()
    new_fog_digest = _fog_ledger_regen()
    values = {
        "scenario": scenario_name,
        "runner_layout_content_sha256": new_layout_sha,
        "test_runner_smoke": smoke_pins,
        "test_condensation_vapour_fog_ledger_lunar_c0_24h": new_fog_digest,
    }
    _write(
        "b776-pin-values.json",
        (json.dumps(values, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
