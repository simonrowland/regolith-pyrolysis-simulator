"""Tests for the non-interactive SimSession CLI harness."""

from __future__ import annotations

import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile

import io

import pytest

from simulator.session_cli import SessionScriptRunner, run_script
from simulator.backend_names import ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload


ROOT = Path(__file__).resolve().parent.parent
_MPLCONFIG_TMP = tempfile.TemporaryDirectory(prefix="regolith-session-cli-mpl-")
_MPLCONFIG_READY = False
PER_HOUR_KEYS = {
    "hour",
    "campaign",
    "T_C",
    "P_total_bar",
    "pO2_bar",
    "mass_balance_pct",
    "O2_yield_kg_cumulative",
    "O2_source_side_potential_kg_cumulative",
    "O2_metric_label",
    "metal_yields_kg",
    "product_ledger_kg_at_hour",
    "condensation_train_kg",
    "condensation_train_kg_cumulative",
    "recycled_to_reagent_kg_cumulative",
    "vapor_species_kg_hr",
    "wall_deposit_delta_kg",
    "wall_deposit_cumulative_kg",
    "Kn",
    "regime",
    "transport_formula_id",
    "surface_backpressure_flags",
    "crown_wall_pO2_zero_limit",
    "crown_saturation_unavailable",
    "sink_stage_differs_from_designated",
    "crown_uncaptured_vented",
    "sink_peq_unavailable",
    "sink_wall_pO2_unavailable",
    # Hourly energy split (electrical tracker + known evaporation enthalpy).
    "energy_electrical_plus_evaporation_kWh",
    "energy_electrical_kWh",
    "energy_evaporation_thermal_kWh",
    "energy_scope",
    "furnace_heat_status",
    "energy_latent_kWh",
    "energy_dissociation_kWh",
    "energy_electrical_plus_evaporation_cumulative_kWh",
    "energy_cumulative_breakdown_kWh",
    "energy_evaporation_breakdown_kWh",
    "shuttle_phase",
    "shuttle_injected_kg_hr",
    "shuttle_reduced_kg_hr",
    "shuttle_metal_produced_kg_hr",
    "shuttle_K_inventory_kg",
    "shuttle_Na_inventory_kg",
    "shuttle_cycle",
    "mre_voltage_V",
    "mre_current_A",
    "oxygen_reservoir",
}
PER_HOUR_DIAGNOSTIC_KEYS = {
    "fe_redox_split",
    "redox_source_breakdown",
    "stage_3_capture",
    # VR-11 exposes the selected vapour batch and its flux overlay on advanced
    # steps; the pre-advance snapshot remains the compact per-hour surface.
    "vapour_batch_summary",
    "vapour_batch_flux_overlay",
    # Emitted only when a refusal actually fired (runner/__init__.py:2582
    # guards it with `if refusals:`). It began appearing on this recipe at
    # 1742cbb8, which routed admission-refusal and flux_dormant through the
    # typed refused status instead of letting the debit reader evaporate them
    # silently -- so the key showing up is the fix working, not a leak.
    "condensation_refusals_by_species",
    "wall_pO2_stock_unpriced",
    # Optional on an advanced step after a law executed. Same contract as
    # the runner per-hour row. The hourly simulation_tick omits it.
    "law_disclosures",
}


def _run_session(script: str, *, strict: bool = False) -> subprocess.CompletedProcess:
    global _MPLCONFIG_READY
    cmd = [
        sys.executable,
        "-m",
        "simulator",
        "session",
        "--script=-",
    ]
    if strict:
        cmd.append("--strict")
    env = os.environ.copy()
    env["MPLCONFIGDIR"] = _MPLCONFIG_TMP.name
    if not _MPLCONFIG_READY:
        subprocess.run(
            [sys.executable, "-c", "import matplotlib.font_manager"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=ROOT,
            env=env,
            check=False,
        )
        _MPLCONFIG_READY = True
    return subprocess.run(
        cmd,
        input=script,
        text=True,
        capture_output=True,
        cwd=ROOT,
        env=env,
        check=False,
    )


class _InProcessResult:
    """Shape-compatible stand-in for subprocess.CompletedProcess."""

    def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _run_session_inprocess(script: str, *, strict: bool = False) -> _InProcessResult:
    """Drive ``run_script`` in-process — no CLI subprocess.

    CI-audit 2026-07-24 finding 4: state/parser contract tests each paid
    ~13 s of subprocess startup to assert behavior that lives entirely in
    ``session_cli.run_script`` (same frame, returncode, and stderr
    semantics as the CLI loop). The OS transport boundary — real
    stdin/stdout plumbing, exit status, alias parity, byte determinism —
    stays covered by the retained subprocess tests
    (``test_session_script_exercises_every_verb_as_ndjson``,
    ``test_session_strict_exits_nonzero_on_first_error``,
    ``test_session_script_is_byte_deterministic``,
    ``test_run_subcommand_matches_runner_byte_for_byte``).
    """
    out, err = io.StringIO(), io.StringIO()
    rc = run_script(
        script.strip().splitlines(), strict=strict, stdout=out, stderr=err
    )
    return _InProcessResult(rc, out.getvalue(), err.getvalue())


def _frames(stdout: str) -> list[dict]:
    return [json.loads(line) for line in stdout.splitlines() if line]


def _unexpected_stderr_lines(stderr: str) -> list[str]:
    allowed = (
        "VapoRock not available; vapor-melt backend disabled",
        "module = self._import_vaporock()",
    )
    return [
        line for line in stderr.splitlines()
        if not any(marker in line for marker in allowed)
    ]


def test_session_start_carries_c5_mre_fields_into_session():
    command = (
        "start feedstock=lunar_mare_low_ti backend=stub "
        "c5_enabled=true mre_target_species=SiO2 mre_max_voltage_V=1.45"
    )
    runner = SessionScriptRunner()

    frame = runner.execute(shlex.split(command), command)

    sim = runner.session.simulator
    assert frame["frame_type"] == "start"
    assert sim.melt.c5_enabled is True
    assert sim.campaign_mgr.c5_enabled is True
    assert sim.melt.mre_target_species == "SiO2"
    assert sim.melt.mre_max_voltage_V == 1.45


def test_session_start_accepts_internal_analytical_backend_alias():
    for alias in ("internal-analytical", "INTERNAL-ANALYTICAL", "internal_analytical"):
        command = f"start feedstock=lunar_mare_low_ti backend={alias}"
        runner = SessionScriptRunner()

        frame = runner.execute(shlex.split(command), command)

        assert frame["frame_type"] == "start", alias
        assert frame["backend"] == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN, alias
        assert frame["backend_active"] == "InternalAnalyticalBackend", alias


def test_session_start_sanitizes_mre_fields_when_c5_disabled():
    command = (
        "start feedstock=lunar_mare_low_ti backend=stub "
        "c5_enabled=false mre_target_species=SiO2 mre_max_voltage_V=1.45"
    )
    runner = SessionScriptRunner()

    runner.execute(shlex.split(command), command)

    sim = runner.session.simulator
    assert sim.melt.c5_enabled is False
    assert sim.campaign_mgr.c5_enabled is False
    assert sim.melt.mre_target_species == ""
    assert sim.melt.mre_max_voltage_V == 0.0


@pytest.mark.serial  # red under -n auto trains 11-12, green -n0 serial rerun 2026-08-02, timeout/subprocess-timing class
@pytest.mark.xdist_group("serial")
def test_session_script_exercises_every_verb_as_ndjson():
    result = _run_session(
        """
        # Comments and blank lines do not emit frames.

        start --feedstock=lunar_mare_low_ti --campaign=C0 --backend=stub --setpoint=C0.max_hours=1 --setpoint=C0B.max_hours=1
        snapshot
        advance 10
        decide A
        adjust pO2_mbar 1.0
        adjust campaign_override C2A stir_factor 1.5
        pause
        resume
        quit
        """
    )

    assert result.returncode == 0, result.stderr
    frames = _frames(result.stdout)
    assert [frame["seq"] for frame in frames] == list(range(1, 10))
    assert [frame["frame_type"] for frame in frames] == [
        "start",
        "snapshot",
        "decision_required",
        "decide",
        "adjust",
        "adjust",
        "pause",
        "resume",
        "quit",
    ]
    assert all(frame["ok"] for frame in frames)
    assert frames[0]["backend"] == ANALYTICAL_BACKEND_SERIALIZATION_TOKEN
    assert frames[0]["backend_active"] == "InternalAnalyticalBackend"
    assert set(frames[1]["snapshot"]) == PER_HOUR_KEYS
    assert frames[1]["snapshot"]["energy_scope"] == (
        "electrical_plus_known_evaporation_enthalpy"
    )
    assert frames[1]["snapshot"]["furnace_heat_status"] == "partial"
    assert "energy_kWh" not in frames[1]["snapshot"]
    assert "energy_solar_thermal_kWh" not in frames[1]["snapshot"]
    assert "energy_thermal_breakdown_kWh" not in frames[1]["snapshot"]
    assert frames[2]["decision"]["recommendation"] == "A_staged"
    assert frames[2]["steps"]
    # Two-sided rather than exact-equality: the per-hour keys are REQUIRED, and
    # nothing undeclared may appear, but several diagnostics are conditional on
    # their signal having fired. Demanding exact equality made a run that
    # legitimately produced no refusals indistinguishable from a run that
    # dropped a key.
    step_keys = set(frames[2]["steps"][0])
    assert PER_HOUR_KEYS <= step_keys, PER_HOUR_KEYS - step_keys
    assert step_keys <= PER_HOUR_KEYS | PER_HOUR_DIAGNOSTIC_KEYS, (
        step_keys - (PER_HOUR_KEYS | PER_HOUR_DIAGNOSTIC_KEYS)
    )
    assert frames[2]["steps"][0]["furnace_heat_status"] == "partial"
    assert frames[2]["steps"][0]["fe_redox_split"]
    assert set(frames[2]["steps"][0]["stage_3_capture"]) == {
        "Fe_kg",
        "total_kg",
        "Fe_wt_pct",
    }
    assert frames[3]["choice"] == "A"
    assert frames[5]["campaign"] == "C2A"
    assert frames[5]["field"] == "stir_factor"
    assert _unexpected_stderr_lines(result.stderr) == []


def test_invalid_path_ab_choice_is_typed_refusal_and_stays_pending():
    result = _run_session_inprocess(
        """
        start --feedstock=lunar_mare_low_ti --campaign=C0 --backend=stub --setpoint=C0.max_hours=1 --setpoint=C0B.max_hours=1
        advance 10
        decide bogus
        advance 1
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0
    assert frames[1]["frame_type"] == "decision_required"
    assert frames[1]["decision"]["type"] == "PATH_AB"
    assert frames[2]["ok"] is False
    assert frames[2]["error_type"] == "InvalidDecisionChoiceError"
    assert frames[3]["frame_type"] == "decision_required"
    assert frames[3]["decision"] == frames[1]["decision"]


def test_session_cli_reports_redox_breakdown_when_respeciation_attempts_exist():
    result = _run_session(
        """
        start --feedstock=lunar_mare_low_ti --campaign=C0 --backend=stub --setpoint=C0.max_hours=1 --setpoint=C0B.max_hours=1
        advance 10
        quit
        """
    )

    assert result.returncode == 0, result.stderr
    frames = _frames(result.stdout)
    steps = frames[1]["steps"]
    attempted = [
        step["redox_source_breakdown"]
        for step in steps
        if step.get("redox_source_breakdown", {}).get(
            "fe_redox_respeciation_attempts"
        )
    ]

    assert attempted
    assert all("ferric_divergence" in breakdown for breakdown in attempted)


def _session_text(frames: list[dict]) -> str:
    return "".join(
        json.dumps(frame, sort_keys=True, separators=(",", ":")) + "\n"
        for frame in frames
    )


def _runner_text(document: dict) -> str:
    return json.dumps(document, indent=2, allow_nan=False) + "\n"


def _assert_same_output(first: str, second: str, read, write) -> None:
    """Byte equality; only a repeated gate request may differ.

    The freeze gate repeats a request that hit its time limit and leaves a
    record of that. Differing outputs must each be exactly what the CLI writes,
    and equal as text once the helper has dropped such records. The helper
    raises if a timeout changed the curve.
    """
    if first == second:
        return
    documents = [read(first), read(second)]
    assert [write(document) for document in documents] == [first, second]
    kept = [write(deterministic_gate_payload(document)) for document in documents]
    assert kept[0] == kept[1]


def test_same_output_accepts_only_a_retry_record():
    clean = _runner_text({"T_C": 25.0, "ok": False, "gate": {"source": "gate"}})
    retried = _runner_text({
        "T_C": 25.0,
        "ok": False,
        "gate": {"source": "gate", "environment_retries": {"hour": 0}},
    })
    reordered = _runner_text({
        "ok": False,
        "T_C": 25.0,
        "gate": {"source": "gate", "environment_retries": {"hour": 0}},
    })
    _assert_same_output(clean, clean, json.loads, _runner_text)
    _assert_same_output(clean, retried, json.loads, _runner_text)
    for first, second in (
        (clean, retried.replace("25.0", "26.0")),
        (clean, retried.replace("false", "0")),
        (clean, clean + "\n"),
        (retried, retried + "\n"),
        (clean, retried.replace("  ", " ")),
        (retried, reordered),
    ):
        with pytest.raises(AssertionError):
            _assert_same_output(first, second, json.loads, _runner_text)

    frame = {"hour": 1, "gate": {"source": "gate"}}
    retried_frame = {"hour": 1, "gate": {"source": "gate", "environment_retries": {}}}
    _assert_same_output(
        _session_text([frame]), _session_text([retried_frame]), _frames, _session_text
    )
    with pytest.raises(AssertionError):
        _assert_same_output(
            _session_text([frame]),
            _session_text([retried_frame, frame]),
            _frames,
            _session_text,
        )


def test_session_script_is_byte_deterministic():
    script = """
    start --feedstock=lunar_mare_low_ti --campaign=C0 --backend=stub
    advance 2
    snapshot
    quit
    """

    first = _run_session(script)
    second = _run_session(script)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    _assert_same_output(first.stdout, second.stdout, _frames, _session_text)


def test_session_bad_out_of_state_verb_emits_error_and_continues():
    result = _run_session_inprocess(
        """
        decide A
        start --feedstock=lunar_mare_low_ti --backend=stub
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0
    assert frames[0]["ok"] is False
    assert frames[0]["frame_type"] == "error"
    assert frames[0]["cmd"] == "decide A"
    assert frames[1]["ok"] is True
    assert "session: decide A:" in result.stderr


def test_session_strict_exits_nonzero_on_first_error():
    result = _run_session(
        """
        decide A
        start --feedstock=lunar_mare_low_ti --backend=stub
        """,
        strict=True,
    )

    frames = _frames(result.stdout)
    assert result.returncode == 1
    assert len(frames) == 1
    assert frames[0]["ok"] is False
    assert "session: decide A:" in result.stderr


def test_advance_n_stops_on_first_control_frame():
    result = _run_session_inprocess(
        """
        start --feedstock=lunar_mare_low_ti --backend=stub --setpoint=C0.max_hours=1 --setpoint=C0B.max_hours=1
        advance 10
        snapshot
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0, result.stderr
    assert frames[1]["frame_type"] == "decision_required"
    # Hard caps include the hour that just completed before endpoint dispatch.
    # With both C0 and C0B capped at 1h, the decision frame contains each
    # finishing campaign's completed hour.
    assert len(frames[1]["steps"]) == 2
    assert frames[1]["steps"][-1]["hour"] == 2
    assert frames[2]["frame_type"] == "snapshot"


def test_adjust_variadic_campaign_override_and_scalar_forms_parse():
    result = _run_session_inprocess(
        """
        start feedstock=lunar_mare_low_ti campaign=C2A backend=stub
        adjust campaign_override C2A stir_factor 1.5
        adjust pO2_mbar 1.0
        snapshot
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0, result.stderr
    assert frames[1] == {
        "campaign": "C2A",
        "cmd": "adjust campaign_override C2A stir_factor 1.5",
        "field": "stir_factor",
        "frame_type": "adjust",
        "ok": True,
        "param": "campaign_override",
        "seq": 2,
        "value": 1.5,
    }
    assert frames[2]["param"] == "pO2_mbar"
    # pO2_bar is honestly overhead-derived (0.5.3 Phase C P1 fix in
    # build_per_hour_summary): it reads snapshot.overhead.composition['O2'], NOT
    # the commanded melt.pO2_mbar intent. A freshly-started C2A session has not
    # advanced, so no O2 sits in the overhead yet -> pO2_bar == 0.0 regardless of
    # the `adjust pO2_mbar 1.0` operator intent. Asserting 0.0 (not the legacy
    # 0.001) guards against regressing to the old melt.pO2_mbar-painted-onto-a-
    # vacuum-floor behavior that the Phase C fix deliberately removed.
    assert frames[3]["snapshot"]["pO2_bar"] == 0.0


@pytest.mark.parametrize(
    "carrier_argument",
    [
        '--runtime-campaign-overrides=\'{"C2A":{"carrier_gas":"pKr"}}\'',
        "--setpoint=C2A.carrier_gas=pKr",
    ],
)
def test_cli_start_carrier_paths_reach_hourly_kr_state(carrier_argument):
    result = _run_session_inprocess(
        f"""
        start --feedstock=lunar_mare_low_ti --campaign=C2A --backend=stub {carrier_argument}
        advance 1
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0, result.stderr
    assert frames[0]["frame_type"] == "start"
    assert frames[0]["carrier_gas_overrides"] == {"C2A": "Kr"}
    assert frames[1]["frame_type"] == "step"
    assert frames[1]["step"]["carrier_identity"] == "Kr"
    assert frames[1]["step"]["p_carrier_bar"] > 0.0


def test_cli_adjust_carrier_path_reaches_hourly_kr_state():
    result = _run_session_inprocess(
        """
        start --feedstock=lunar_mare_low_ti --campaign=C2A --backend=stub
        adjust campaign_override C2A carrier_gas pKr
        advance 1
        quit
        """
    )

    frames = _frames(result.stdout)
    assert result.returncode == 0, result.stderr
    assert frames[1]["value"] == "Kr"
    assert frames[2]["frame_type"] == "step"
    assert frames[2]["step"]["carrier_identity"] == "Kr"
    assert frames[2]["step"]["p_carrier_bar"] > 0.0


@pytest.mark.parametrize(
    "carrier_argument",
    [
        '--runtime-campaign-overrides=\'{"C2A":{"carrier_gas":"pXenon"}}\'',
        "--setpoint=C2A.carrier_gas=pXenon",
    ],
)
def test_cli_start_unknown_carrier_fails_before_start(carrier_argument):
    result = _run_session_inprocess(
        f"""
        start --feedstock=lunar_mare_low_ti --campaign=C2A --backend=stub {carrier_argument}
        advance 1
        quit
        """,
        strict=True,
    )

    assert result.returncode != 0
    assert "supported carrier gases:" in result.stderr
    assert not any(
        frame.get("frame_type") == "start"
        for frame in _frames(result.stdout)
    )


def test_run_subcommand_matches_runner_byte_for_byte(tmp_path: Path):
    simulator_output = tmp_path / "simulator-run.json"
    runner_output = tmp_path / "runner.json"
    common = [
        "--feedstock=lunar_mare_low_ti",
        "--campaign=C0",
        "--hours=2",
        "--started-at-utc=2026-05-20T00:00:00Z",
        "--kernel-commit-sha=test-sha",
    ]

    simulator_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator",
            "run",
            *common,
            f"--output={simulator_output}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    runner_result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            *common,
            f"--output={runner_output}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert simulator_result.returncode == 0, simulator_result.stderr
    assert runner_result.returncode == 0, runner_result.stderr
    _assert_same_output(
        simulator_output.read_bytes().decode(),
        runner_output.read_bytes().decode(),
        json.loads,
        _runner_text,
    )
