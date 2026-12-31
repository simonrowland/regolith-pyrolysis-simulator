"""Smoke tests for the JSON runner harness (Goal #18).

These tests guard four contracts:

* **Schema shape.**  Every fixture must have the exact top-level keys
  and per-section sub-keys spec'd in ``docs/runner-output-schema.md``.
  This is asserted independent of the golden bytes -- a future shape
  drift is louder than a content drift.
* **Golden parity.**  Three representative scenarios produce JSON that
  matches the committed fixtures byte-for-byte (modulo wall-clock
  fields that are pinned via the metadata-override hooks).
* **Determinism.**  Running the same scenario twice in the same process
  yields identical JSON.
* **Mass-balance bound.**  The mass-balance error in every golden
  fixture stays under ``5e-12 %`` -- the existing simulator invariant.

The CLI scenarios are produced via :func:`simulator.runner.PyrolysisRun.run`
directly rather than ``subprocess`` so a failing test can drop into pdb
without spinning up a child process.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import replace
import json
import math
import subprocess
import sys
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import patch

import pytest

import simulator.diagnostics as diagnostics_module
import simulator.runner as runner_module
from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
from simulator.accounting import AccountingQueries, AtomLedger
from simulator.accounting.ledger_api import LedgerAPI
from simulator.accounting.yield_disposition import OriginUnresolvedError
from simulator.accounting.run_artifact import build_run_artifact
from simulator.chemistry.kernel import ChemistryIntent, ProviderUnavailableError
from simulator.campaigns import CampaignManager
from simulator.core import PoisonedHourError
from simulator.condensation import CondensationModel
from simulator.core import CondensationTrain, EvaporationFlux, MeltState
from simulator.diagnostics import _plain_value
from simulator.optimize.recipe import (
    C3_ALKALI_DOSING_K_KG_PATH,
    C3_ALKALI_DOSING_NA_KG_PATH,
    C3_ALKALI_DOSING_ZERO_LEVEL_KG_BY_PATH,
    RecipePatch,
    RecipeSchema,
)
from simulator.run_executor import RunExecutor, _json_safe
from simulator.state import (
    CampaignPhase,
    HourSnapshot,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX,
)
from simulator.runner import (
    EngineBugAbort,
    NOT_APPLICABLE_UNTIL_P0,
    PyrolysisRun,
    RUNNER_SCHEMA_VERSION,
    RunnerError,
    ZERO_INPUT_BASIS_BREACH,
    build_per_hour_summary,
    _c3_alkali_dosing_kg_by_species,
    _degraded_path_engagement,
    _melt_redox_gate_floor_fallback_engagement,
    _runner_failure_result,
    _status_with_mass_balance_invariant,
    build_sio_yield_report,
    _vapor_pressure_source_report,
)
from tests.chemistry.test_condensation_green_pins import deterministic_gate_payload
from tests.golden_sections import nodes
from simulator.condensation import (
    STAGE_PURITY_NO_CAPTURED_MASS,
    STAGE_PURITY_VERDICT_INDETERMINATE,
    STAGE_PURITY_VERDICTS,
)
from simulator.three_product_report import classify_products
from simulator.three_product_report_markdown import (
    format_three_product_markdown,
)


FIXTURES_DIR = Path(__file__).parent / "fixtures" / "runner"


# Mass-balance tolerance for every snapshot in the golden fixtures.
# Mirrors the existing simulator-wide tolerance enforced by
# ``tests/test_mass_balance.py``; surfacing the same number here means a
# runner change that opens a balance gap fails fast against the goldens.
MASS_BALANCE_MAX_PCT = 5e-12

# Golden pins for all evaporation flux maps emitted during each shipped runner
# scenario and the ledger-facing product outputs. These are captured separately
# from the runner JSON because its public envelope does not include raw flux maps.
SCENARIO_FLUX_LEDGER_PINS = {
    "lunar_mare_low_ti_C0_24h": {
        # car1: studio-3 production regen after Na2O/JANAF, silica, MRE, and
        # diverted-route condensation changes.
        # d-252 / physics seq 923: computed C0 exit advances the 24 h run.
        # b-858: atomic-Si evaporation through the sourced Si Lennard-Jones row
        # (trace Si flux; largest product move 6.3e-7 relative). Same values on
        # studio-2 and studio-3 (gate config).
        # d-137 condenser (t-1217 law, Stage-1 plate, Stage-4 Na / 4b K split) +
        # t-1579 hot-face schedule: regenerated on studio-3, two passes identical.
        # d-137 fix rounds (single product-accounting owner, band-integrated
        # Stage-3 capture, typed saturation refusal): flux unchanged; the
        # ledger digest moves with the additive unrecovered_metal_phase /
        # source-account fields. Regenerated on studio-3 at b0b70903d.
        # d137p: both digests are the studio-3 actuals (pins2 log, tree
        # 9666fc129 plus the de32c69ca runner regen). The runner regen script
        # does not update these pins. Lunar full runs diverge between the
        # laptop and studio-3, so these digests are not a laptop re-run.
        # b-776: regenerated on Mac-Studio-256-3 at db85dfc36a over green
        # 8dcfaf14dd; moves start at hour 18 (C3_NA), with unrecovered Fe
        # 0.058 → 0 kg (ferric-first).
        # regenerated again on Mac-Studio-256-3 at ff8e137536 over green 8d957d27e2.
        "flux_maps_sha256": "0ae947b343c3cabce8efc4f7eaf5567f8b71f6a058bf54ccc10fe353660cce05",
        "ledger_sha256": "38d2915e2897609c6116d584e83b11d310eb627777b5f8e2c25d173bfeef6e34",
    },
    "mars_basalt_C2A_12h": {
        # d137p: ledger_sha256 is the studio-3 actual (pins2 log, tree
        # 9666fc129 plus the de32c69ca runner regen). flux_maps_sha256 did
        # not move. Mars full runs diverge between the laptop and studio-3,
        # so this digest is not a laptop re-run.
        "flux_maps_sha256": "ee736357bbbb900b35fdf3839f2b31042a6c10de7d382a7132f9eb92b763f2a7",
        "ledger_sha256": "12d2bd219387ab9e6df5d1016845f1f926319f7913693f9202385db65e771337",
    },
    "ci_carbonaceous_chondrite_C2B_12h": {
        "flux_maps_sha256": "d827049039f82a8b65a9b0f52e637cf3bc5d1e0dec7d6198edf901a5e3dcae7d",
        "ledger_sha256": "e57eb891d3804521d05deadc1b0a3db56a484667d3d94f5364bcc0854548bec7",
    },
}


def test_json_safe_nonfinite_numbers_export_null():
    assert _json_safe(
        {"nan": float("nan"), "inf": [float("inf"), -float("inf")]}
    ) == {"nan": None, "inf": [None, None]}


def test_json_safe_mapping_proxy_keeps_serialized_order_and_shape():
    safe = _json_safe(
        MappingProxyType({"first": "ok", "second": (1, float("inf"))})
    )

    assert safe == {"first": "ok", "second": [1, None]}
    assert json.dumps(safe, separators=(",", ":")) == (
        '{"first":"ok","second":[1,null]}'
    )


def test_plain_diagnostic_values_keep_serialized_payload_bytes():
    payload = {
        "message": "ok",
        "enabled": True,
        "missing": None,
        "count": 12,
        "nested": ({"items": {"b", "a"}},),
        "nonfinite": float("inf"),
    }

    plain = _plain_value(payload)

    assert plain == {
        "message": "ok",
        "enabled": True,
        "missing": None,
        "count": 12,
        "nested": [{"items": ["a", "b"]}],
        "nonfinite": "inf",
    }
    assert json.dumps(plain, separators=(",", ":")) == (
        '{"message":"ok","enabled":true,"missing":null,"count":12,'
        '"nested":[{"items":["a","b"]}],"nonfinite":"inf"}'
    )


def test_plain_value_scalar_fast_path_skips_only_small_scalar_probes(monkeypatch):
    original_dumps = diagnostics_module.json.dumps
    probed = []

    def count_json_probe(value, *args, **kwargs):
        probed.append(value)
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(diagnostics_module.json, "dumps", count_json_probe)

    assert _plain_value(42) == 42
    assert probed == []

    large_integer = 1 << 2048
    assert _plain_value(large_integer) == large_integer
    assert probed == [large_integer]


def test_per_hour_and_p_o2_projections_keep_bytes_and_ownership():
    from simulator.runner import (
        _execution_pO2_enforcement_by_hour,
        _execution_per_hour_summary,
    )

    execution = SimpleNamespace(per_hour=[{
        "hour": 1,
        "pO2_enforcement": MappingProxyType({
            "status": "ok",
            "details": ({"limit": None},),
        }),
        "extra": (1, 2),
    }])
    per_hour = _execution_per_hour_summary(execution)
    p_o2_by_hour = _execution_pO2_enforcement_by_hour(
        execution,
        per_hour_summary=per_hour,
    )

    assert json.dumps(per_hour, separators=(",", ":")) == (
        '[{"hour":1,"pO2_enforcement":{"status":"ok",'
        '"details":[{"limit":null}]},"extra":[1,2]}]'
    )
    assert json.dumps(p_o2_by_hour, separators=(",", ":")) == (
        '[{"status":"ok","details":[{"limit":null}]}]'
    )
    per_hour[0]["pO2_enforcement"]["details"][0]["limit"] = 3
    assert p_o2_by_hour[0]["details"][0]["limit"] is None


def test_completed_run_wires_product_classification_and_markdown() -> None:
    """Wiring-only: runner attaches the shared classifier and formatter output."""

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    payload = run._run_session(session)
    expected = classify_products(session.simulator)
    report = payload["product_classification"]

    assert report["classification"] == expected
    assert report["markdown"] == format_three_product_markdown(
        expected,
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
    )
    assert "Metals + O₂ potential" in report["markdown"]
    assert "Silica glass" in report["markdown"]
    assert "Industrial mixed glass" in report["markdown"]
    assert "Refractory ceramic rump" in report["markdown"]


def test_success_payload_builds_per_hour_projection_once(monkeypatch):
    sim = SimpleNamespace(
        record=SimpleNamespace(
            liquid_fraction_provider="probe",
            snapshots=[],
            cost_rollup={},
        ),
        melt=SimpleNamespace(hour=1),
        _c3_alkali_credit_drawn_kg_by_species={},
        _c3_alkali_credit_outstanding_kg_by_species=lambda: {},
        species_formula_registry={},
        train=SimpleNamespace(),
    )
    row = {
        "hour": 1,
        "mass_balance_pct": 0.0,
        "pO2_enforcement": {"status": "ok"},
    }
    execution = SimpleNamespace(
        simulator=sim,
        session=SimpleNamespace(
            _config=SimpleNamespace(additives_kg={}, setpoints={}),
        ),
        snapshots=(),
        trace=SimpleNamespace(),
        per_hour=(row,),
        shadow_trace=(),
        reduced_real_cache={},
        campaigns_elapsed=1.0,
        campaigns_elapsed_start=0.0,
        backend_status="ok",
        backend_authoritative=False,
        status="ok",
        reason="",
        error_message="",
        refusal_diagnostic={},
        envelope_detail_unavailable=None,
    )
    per_hour_conversion_calls = []
    json_safe = runner_module._json_safe

    def count_per_hour_conversion(value):
        if (
            type(value) is list
            and len(value) == len(execution.per_hour)
            and all(
                converted is original
                for converted, original in zip(value, execution.per_hour)
            )
        ):
            per_hour_conversion_calls.append(value)
        return json_safe(value)

    monkeypatch.setattr(
        runner_module,
        "_json_safe",
        count_per_hour_conversion,
    )
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )

    payload = run._build_output(execution)

    assert payload["per_hour_summary"] == [row]
    assert payload["pO2_enforcement_by_hour"] == [{"status": "ok"}]
    # A reverted success builder converts the original rows again for summary.
    assert len(per_hour_conversion_calls) == 1


def test_output_projection_preserves_green_execution_shape_in_both_envelopes(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    success_expected = {
        "status": "ok",
        "run_metadata": {"marker": "success"},
    }
    failure_expected = {
        "status": "failed",
        "run_metadata": {"marker": "failure"},
    }
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: deepcopy(success_expected),
    )
    monkeypatch.setattr(
        run,
        "_minimal_failure_output",
        lambda _execution, **_kwargs: deepcopy(failure_expected),
    )

    success_execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
    )
    failure_execution = SimpleNamespace(
        envelope_detail_unavailable="detail unavailable",
        status="failed",
        error_message="primary failure",
        reason="primary_failure",
    )

    assert run._build_output(success_execution) == success_expected
    assert run._build_output(failure_execution) == failure_expected


@pytest.mark.parametrize("malformed_attribute", ["run_flags", "campaign_stops"])
@pytest.mark.parametrize(
    "malformed_value",
    [
        pytest.param("not a collection", id="str"),
        pytest.param({"flag": "not a collection"}, id="dict"),
        pytest.param(42, id="int"),
    ],
)
def test_malformed_execution_diagnostics_become_unresolved_run_flags(
    monkeypatch,
    malformed_attribute,
    malformed_value,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    expected_payload = {"status": "ok", "run_metadata": {"marker": "ok"}}
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: deepcopy(expected_payload),
    )
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(),
        campaign_stops=(),
    )
    setattr(execution, malformed_attribute, malformed_value)

    payload = run._build_output(execution)

    assert payload["run_metadata"]["marker"] == "ok"
    assert payload["run_metadata"]["run_flags"] == [{
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "TypeError",
    }]


def test_runner_promotes_every_nested_unresolved_diagnostic(
    monkeypatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: {"status": "ok", "run_metadata": {"marker": "ok"}},
    )
    first = {
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "TypeError",
        "context": {
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "ValueError",
        },
    }
    incomplete = {
        "code": "diagnostic_unresolved",
        "error_type": "LookupError",
    }
    outer = {
        "kind": "run_diagnostic",
        "code": "budget_flag",
        "detail": {
            "pending_decision": first,
            "unrelated": incomplete,
        },
    }
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(outer,),
        campaign_stops=(),
    )

    payload = run._build_output(execution)

    assert payload["run_metadata"]["run_flags"] == [
        outer,
        first,
        first["context"],
    ]


def test_runner_promotes_unresolved_diagnostic_from_deep_detail(
    monkeypatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: {"status": "ok", "run_metadata": {"marker": "ok"}},
    )

    detail = {}
    cursor = detail
    for _ in range(550):
        child = {}
        cursor["child"] = child
        cursor = child
    cursor["unresolved"] = {
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "ValueError",
    }
    outer = {"kind": "run_diagnostic", "code": "budget_flag", "detail": detail}
    sibling = {"kind": "run_diagnostic", "code": "sibling_flag"}
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(outer, sibling),
        campaign_stops=(),
    )

    payload = run._build_output(execution)

    assert payload["status"] == "ok"
    assert payload["run_metadata"]["marker"] == "ok"
    flags = payload["run_metadata"]["run_flags"]
    assert [flag["code"] for flag in flags] == [
        "budget_flag",
        "sibling_flag",
        "diagnostic_unresolved",
    ]
    assert flags[-1]["error_type"] == "ValueError"


@pytest.mark.parametrize(
    "bad_flags",
    [
        pytest.param("campaign_time_cap_unconverged", id="str"),
        pytest.param({"code": "campaign_time_cap_unconverged"}, id="dict"),
        pytest.param(42, id="int"),
    ],
)
def test_runner_rejects_malformed_campaign_stop_flags(
    monkeypatch,
    bad_flags,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    expected_payload = {"status": "ok", "run_metadata": {"marker": "ok"}}
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: deepcopy(expected_payload),
    )
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(),
        campaign_stops=(
            {
                "campaign": "C4",
                "stop_reason": "time_cap",
                "duration_h": 1,
                "flags": bad_flags,
            },
        ),
    )

    payload = run._build_output(execution)

    assert payload["run_metadata"]["marker"] == "ok"
    assert payload["run_metadata"]["campaign_stops"] == [{
        "campaign": "C4",
        "stop_reason": "time_cap",
        "duration_h": 1,
        "flags": [{
            "kind": "run_diagnostic",
            "code": "diagnostic_unresolved",
            "error_type": "TypeError",
        }],
    }]


def test_malformed_campaign_stop_keeps_valid_sibling_and_surfaces_flag(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: {"status": "ok", "run_metadata": {"marker": "ok"}},
    )
    valid_stop = {
        "campaign": "C4",
        "stop_reason": "time_cap",
        "duration_h": 1,
        "flags": [],
    }
    execution = SimpleNamespace(
        envelope_detail_unavailable="",
        status="ok",
        error_message="",
        reason="",
        run_flags=(),
        campaign_stops=(valid_stop, None),
    )

    payload = run._build_output(execution)

    assert payload["run_metadata"]["campaign_stops"] == [valid_stop]
    assert payload["run_metadata"]["run_flags"] == [{
        "kind": "run_diagnostic",
        "code": "diagnostic_unresolved",
        "error_type": "TypeError",
        "index": 1,
    }]


def test_failure_payload_builds_per_hour_projection_once(monkeypatch):
    per_hour_projection_calls = []
    project_per_hour = runner_module._execution_per_hour_summary

    def count_per_hour_projection(execution):
        per_hour_projection_calls.append(execution)
        return project_per_hour(execution)

    monkeypatch.setattr(
        runner_module,
        "_execution_per_hour_summary",
        count_per_hour_projection,
    )
    execution = SimpleNamespace(
        status="failed",
        reason="probe",
        error_message="probe failure",
        simulator=None,
        per_hour=({"pO2_enforcement": {"status": "ok"}},),
        shadow_trace=(),
        refusal_diagnostic={},
    )

    failure = _runner_failure_result(
        error=RunnerError("probe failure"),
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        mass_kg=1.0,
        additives_kg={},
        track="pyrolysis",
        backend_name="internal-analytical",
        engines={},
        metadata_overrides={
            "started_at_utc": "2026-06-28T00:00:00Z",
            "kernel_commit_sha": "per-hour-cache-pin",
        },
        execution=execution,
    )

    assert failure["per_hour_summary"] == [
        {"pO2_enforcement": {"status": "ok"}}
    ]
    assert failure["pO2_enforcement_by_hour"] == [{"status": "ok"}]
    assert per_hour_projection_calls == [execution]


@pytest.mark.xdist_group("magemin_fullrun_a")
def test_default_lunar_c0_product_story_has_no_stage3_si_channel(
    lunar_c0_scenario_result, _lunar_c0_scenario_result_copy_factory
):
    assert _LUNAR_C0_RESULT_BUILD_COUNT == 1
    next_consumer = _lunar_c0_scenario_result_copy_factory()
    original_temperature = next_consumer["per_hour_summary"][0]["T_C"]
    lunar_c0_scenario_result["per_hour_summary"][0]["T_C"] = (
        original_temperature + 1.0
    )
    assert next_consumer["per_hour_summary"][0]["T_C"] == original_temperature
    payload = lunar_c0_scenario_result

    assert payload["status"] == "ok"
    classification = payload["product_classification"]["classification"]
    metals_and_oxygen = classification["metals_plus_O2"]
    assert "Na" in metals_and_oxygen["metals_kg"]
    from simulator.account_ids import CROWN_ACCOUNT
    from simulator.accounting import resolve_species_formula

    accounts = ("process.cleaned_melt", "process.condensation_train",
                "process.reagent_inventory", "terminal.offgas",
                "process.overhead_gas", CROWN_ACCOUNT)
    sodium = math.fsum(
        mol * resolve_species_formula(species.removesuffix("_gas")).elements.get("Na", 0)
        for account in accounts
        for species, mol in payload["final_state"].get(account, {}).items()
        if "Na" in species
    )
    closure = payload["yield_disposition"]["closure"]
    initial = next(row["input_mol_atoms"] for row in closure["rows"] if row["element"] == "Na")
    assert initial > 0.
    assert sodium == pytest.approx(initial, rel=closure["limit_fraction"], abs=0.)
    assert "Si" not in metals_and_oxygen["metals_kg"]
    class_total = metals_and_oxygen["class_total_kg"]
    assert isinstance(class_total, (int, float))
    assert math.isfinite(class_total)
    assert class_total > 0.0


def test_product_classifier_fixed_composition_anchor() -> None:
    """Hand-specified products land in classes knowable from their species."""

    sim = SimpleNamespace(
        product_ledger=lambda: {
            "Fe": 5.0,
            "O2": 2.0,
            "unmapped_oxide": 0.5,
        },
        train=SimpleNamespace(stages=[]),
        atom_ledger=None,
    )

    classification = classify_products(sim)

    assert classification["metals_plus_O2"]["metals_kg"] == {"Fe": 5.0}
    assert classification["metals_plus_O2"]["O2_kg"] == 2.0
    assert classification["metals_plus_O2"]["class_total_kg"] == 7.0
    assert classification["unclassified"] == {
        "kg_by_species": {"unmapped_oxide": 0.5},
        "total_kg": 0.5,
    }


def test_completed_run_artifact_preserves_computed_views_and_hourly_controls() -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    payload = run._run_session(session)
    artifact = build_run_artifact(payload, run_id="producer-attachment")
    snapshot = session.simulator.record.snapshots[-1]
    summary = artifact["timesteps"][-1]["summary"]

    assert artifact["terminal"]["thermal_train_report"] == payload[
        "thermal_train_report"
    ] == AccountingQueries(session.simulator).thermal_train_report()
    assert artifact["terminal"]["product_classification"] is payload[
        "product_classification"
    ]
    assert artifact["terminal"]["terminal_product_taxonomy"] is payload[
        "terminal_product_taxonomy"
    ]
    assert payload["terminal_product_taxonomy"] == LedgerAPI(
        session.simulator
    ).terminal_product_taxonomy(
        feedstock_id="lunar_mare_low_ti",
        terminal_product_account_or_artifact="runner.terminal_product_taxonomy",
    )
    assert summary["shuttle_phase"] == snapshot.shuttle_phase
    assert summary["shuttle_injected_kg_hr"] == snapshot.shuttle_injected_kg_hr
    assert summary["shuttle_reduced_kg_hr"] == snapshot.shuttle_reduced_kg_hr
    assert summary["shuttle_metal_produced_kg_hr"] == (
        snapshot.shuttle_metal_produced_kg_hr
    )
    assert summary["shuttle_K_inventory_kg"] == snapshot.shuttle_K_inventory_kg
    assert summary["shuttle_Na_inventory_kg"] == snapshot.shuttle_Na_inventory_kg
    assert summary["shuttle_cycle"] == snapshot.shuttle_cycle
    assert summary["mre_voltage_V"] == snapshot.mre_voltage_V
    assert summary["mre_current_A"] == snapshot.mre_current_A


def test_completed_run_preserves_success_when_product_classification_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    def raise_classification_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected product-classification failure")

    monkeypatch.setattr(
        "simulator.runner._product_classification_report",
        raise_classification_error,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert payload["product_classification"] == {
        "status": "unavailable",
        "section": "product_classification",
        "exception_type": "RuntimeError",
        "reason": "injected product-classification failure",
    }


def test_completed_run_preserves_success_when_terminal_taxonomy_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    def raise_taxonomy_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected terminal-taxonomy failure")

    monkeypatch.setattr(
        "simulator.runner._terminal_product_taxonomy_report",
        raise_taxonomy_error,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert payload["terminal_product_taxonomy"] == {
        "status": "unavailable",
        "section": "terminal_product_taxonomy",
        "exception_type": "RuntimeError",
        "reason": "injected terminal-taxonomy failure",
    }


def test_completed_run_preserves_success_when_yield_disposition_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    def raise_disposition_error(*args: object, **kwargs: object) -> None:
        raise OriginUnresolvedError("injected yield-disposition refusal")

    monkeypatch.setattr(
        "simulator.runner.build_yield_disposition",
        raise_disposition_error,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert payload["yield_disposition"] == {
        "status": "unavailable",
        "section": "yield_disposition",
        "exception_type": "OriginUnresolvedError",
        "reason": "injected yield-disposition refusal",
    }
    assert payload["terminal_product_taxonomy"] is not None


def test_completed_run_preserves_success_when_stage_purity_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    def raise_stage_purity_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected stage-purity failure")

    monkeypatch.setattr(
        "simulator.condensation.stage_purity_report",
        raise_stage_purity_error,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert payload["stage_purity_report"] == {
        "status": "unavailable",
        "section": "stage_purity_report",
        "exception_type": "RuntimeError",
        "reason": "injected stage-purity failure",
    }


def test_completed_run_marks_final_unavailable_when_ledger_projection_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()

    def raise_ledger_projection_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("injected ledger projection failure")

    monkeypatch.setattr(
        "simulator.runner._final_state_from_ledger",
        raise_ledger_projection_error,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert payload["final_state"] == {
        "status": "unavailable",
        "section": "final_state",
        "exception_type": "RuntimeError",
        "reason": "injected ledger projection failure",
    }
    assert payload["final"] == {
        "status": "unavailable",
        "section": "final",
        "exception_type": "RuntimeError",
        "reason": (
            "upstream section final_state unavailable: "
            "injected ledger projection failure"
        ),
    }


def test_sio_yield_report_propagates_unavailable_final_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator.runner import build_sio_yield_report

    def raise_ledger_projection_error(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("injected SiO ledger projection failure")

    monkeypatch.setattr(
        "simulator.runner._final_state_from_ledger",
        raise_ledger_projection_error,
    )

    report, diagnostics = build_sio_yield_report(
        feedstock_id="lunar_mare_low_ti",
        hours=1,
        include_diagnostics=True,
        allow_unmeasured_alpha_fallback=True,
    )

    assert report["status"] == "unavailable"
    assert report["section"] == "sio_yield_report"
    assert report["exception_type"] == "RuntimeError"
    assert "final_state" in report["reason"]
    assert "wall_deposit_kg" not in report
    assert diagnostics["status"] == "unavailable"
    assert diagnostics["section"] == "sio_yield_report.diagnostics"
    assert "final_state" in diagnostics["reason"]
    assert "closure_error_pct" not in diagnostics


def test_completed_run_reports_unresolved_wall_species_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from simulator import runner as runner_module

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    species = "unregistered-wall-species"
    original_final_state = runner_module._final_state_from_ledger

    def add_unresolved_deposit(sim):
        state = original_final_state(sim)
        state[f"{PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNT_PREFIX}review_input"] = {
            species: 0.25,
        }
        return state

    monkeypatch.setattr(
        runner_module,
        "_final_state_from_ledger",
        add_unresolved_deposit,
    )

    payload = run._run_session(session)

    assert payload["status"] == "ok"
    assert species not in payload["final"]["wall_deposit_by_species_kg"]
    assert payload["run_metadata"]["refusal_diagnostic"][
        "wall_deposit_report"
    ] == {
        "status": "refused",
        "reason": "unknown_species_formula",
        "unresolved_wall_deposit_species": [
            {"species": species, "mol": 0.25},
        ],
    }


def test_per_hour_summary_sanitizes_nonfinite_numeric_telemetry():
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=()),
    )
    energy = SimpleNamespace(
        electrical_plus_evaporation_kWh=0.0,
        electrical_total_kWh=0.0,
        evaporation_thermal_kWh=0.0,
        energy_scope="test",
        furnace_heat_status="test",
        latent_kWh=0.0,
        dissociation_kWh=0.0,
        evaporation_breakdown_kWh={},
    )
    snapshot = SimpleNamespace(
        hour=1,
        campaign=CampaignPhase.C0,
        temperature_C=float("nan"),
        overhead=SimpleNamespace(
            pressure_mbar=float("nan"),
            composition={"O2": float("inf")},
        ),
        mass_balance_error_pct=float("nan"),
        mass_balance_error_category="non_finite_mass_balance_error",
        oxygen_produced_kg=float("inf"),
        energy=energy,
        energy_electrical_plus_evaporation_cumulative_kWh=0.0,
        energy_cumulative_breakdown_kWh={},
        shuttle_phase="",
        shuttle_injected_kg_hr=0.0,
        shuttle_reduced_kg_hr=0.0,
        shuttle_metal_produced_kg_hr=0.0,
        shuttle_K_inventory_kg=0.0,
        shuttle_Na_inventory_kg=0.0,
        shuttle_cycle=0,
        mre_voltage_V=0.0,
        mre_current_A=0.0,
        mre_decomposition_voltage_status_by_oxide={},
        condensation_totals={},
        evap_flux=SimpleNamespace(species_kg_hr={}),
        wall_deposit_by_segment_species_delta={},
        knudsen_regime_summary={},
    )

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    assert summary["T_C"] is None
    assert summary["P_total_bar"] is None
    assert summary["pO2_bar"] is None
    assert summary["mass_balance_pct"] is None
    assert summary["O2_yield_kg_cumulative"] is None
    assert "condensation_withheld" not in summary
    json.dumps(summary, allow_nan=False)


def test_per_hour_summary_preserves_nonzero_shuttle_and_mre_snapshot_values():
    snapshot = HourSnapshot(hour=7, campaign=CampaignPhase.C3_K)
    snapshot.shuttle_phase = "inject"
    snapshot.shuttle_injected_kg_hr = 1.25
    snapshot.shuttle_reduced_kg_hr = 2.5
    snapshot.shuttle_metal_produced_kg_hr = 3.75
    snapshot.shuttle_K_inventory_kg = 4.125
    snapshot.shuttle_Na_inventory_kg = 5.25
    snapshot.shuttle_cycle = 6
    snapshot.mre_voltage_V = 1.45
    snapshot.mre_current_A = 987.6
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=(snapshot,)),
    )

    summary = build_per_hour_summary(sim, snapshot, include_fe_redox_split=False)

    assert summary["shuttle_phase"] == "inject"
    assert summary["shuttle_injected_kg_hr"] == 1.25
    assert summary["shuttle_reduced_kg_hr"] == 2.5
    assert summary["shuttle_metal_produced_kg_hr"] == 3.75
    assert summary["shuttle_K_inventory_kg"] == 4.125
    assert summary["shuttle_Na_inventory_kg"] == 5.25
    assert summary["shuttle_cycle"] == 6
    assert summary["mre_voltage_V"] == 1.45
    assert summary["mre_current_A"] == 987.6


def test_hourly_metal_yields_exclude_uncondensed_headspace_stock():
    ledger = AtomLedger()
    ledger.load_external(
        "process.overhead_gas", {"Na": 0.25, "K": 0.5},
        source="vapour", material_origin="feedstock",
    )
    ledger.load_external(
        "process.condensation_train", {"Na": 1.0},
        source="condensate", material_origin="feedstock",
    )
    sim = SimpleNamespace(
        atom_ledger=ledger,
        _unspent_additive_reagents_kg=lambda: {},
        record=SimpleNamespace(snapshots=()),
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
    )

    summary = build_per_hour_summary(sim, HourSnapshot())

    assert summary["product_ledger_kg_at_hour"] == {"Na": 1.0}
    assert summary["metal_yields_kg"] == {"Na": 1.0}


def test_per_hour_alkali_series_separate_cumulative_condensate_from_live_product():
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A_STAGED",
        hours=12,
        mass_kg=1.0,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    rows = []
    terminal_offgas = []
    for _ in range(12):
        decision = session.pending_decision()
        if decision is not None:
            session.decide(decision.recommendation or decision.options[0])
        step = session.advance()
        rows.append(step.per_hour_summary)
        offgas = session.simulator.atom_ledger.project_account_kg(
            "terminal.offgas"
        )
        terminal_offgas.append(
            {species: float(offgas.get(species, 0.0)) for species in ("Na", "K")}
        )

    def alkali_total(row: dict, key: str) -> float:
        values = row[key]
        return sum(float(values.get(species, 0.0)) for species in ("Na", "K"))

    assert rows[8]["product_ledger_kg_at_hour"] == rows[8]["metal_yields_kg"]
    # d-137 splits the old 350 C Stage 4 into a 250 C Na/Mg collector and a
    # 40 C K trap. Exclude headspace vapour from live product across
    # the replay; the per-row identities independently verify separation
    # of cumulative condensate, reagent transfers, and live product.
    assert alkali_total(rows[7], "product_ledger_kg_at_hour") == pytest.approx(
        0.0005740004895762897, rel=1e-12, abs=1e-15
    )
    assert alkali_total(rows[8], "product_ledger_kg_at_hour") == 0.0
    for key in (
        "condensation_train_kg_cumulative",
        "recycled_to_reagent_kg_cumulative",
    ):
        values = [alkali_total(row, key) for row in rows]
        assert values == sorted(values), key

    for row, offgas in zip(rows, terminal_offgas):
        for species in ("Na", "K"):
            assert (
                row["condensation_train_kg_cumulative"].get(species, 0.0)
                == pytest.approx(
                    row["product_ledger_kg_at_hour"].get(species, 0.0)
                    + row["recycled_to_reagent_kg_cumulative"].get(species, 0.0)
                )
            )
            assert offgas[species] >= 0.0
    assert sum(terminal_offgas[-1].values()) > 0.0


@pytest.mark.parametrize(
    ("carrier", "atmosphere"),
    (("N2", "PN2_SWEEP"), ("Ar", "CONTROLLED_O2"), ("CO2", "CO2_BACKPRESSURE")),
)
def test_per_hour_summary_emits_actual_carrier_partial_pressure(
    carrier: str,
    atmosphere: str,
) -> None:
    snapshot = HourSnapshot(hour=1, campaign=CampaignPhase.C0)
    snapshot.overhead.pressure_mbar = 10.0
    snapshot.overhead.composition = {"O2": 1.0, carrier: 7.5, "SiO": 1.5}
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=(snapshot,)),
        melt=SimpleNamespace(
            background_gas_species=carrier,
            atmosphere=SimpleNamespace(name=atmosphere),
        ),
    )

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    assert summary["carrier_identity"] == carrier
    assert summary["p_carrier_bar"] == pytest.approx(0.0075)
    assert summary["p_carrier_bar"] != pytest.approx(
        summary["P_total_bar"] - summary["pO2_bar"]
    )


def test_per_hour_summary_omits_carrier_pair_without_physical_carrier() -> None:
    snapshot = HourSnapshot(hour=1, campaign=CampaignPhase.C0)
    snapshot.overhead.pressure_mbar = 2.0
    snapshot.overhead.composition = {"CO2": 2.0}
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=(snapshot,)),
        melt=SimpleNamespace(
            background_gas_species="",
            atmosphere=SimpleNamespace(name="HARD_VACUUM"),
        ),
    )

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    assert "carrier_identity" not in summary
    assert "p_carrier_bar" not in summary


def test_per_hour_summary_infers_argon_carrier_from_argon_flow() -> None:
    snapshot = HourSnapshot(hour=1, campaign=CampaignPhase.C0)
    snapshot.overhead.pressure_mbar = 10.0
    snapshot.overhead.composition = {"Ar": 9.0, "O2": 1.0}
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=(snapshot,)),
        melt=SimpleNamespace(
            background_gas_species="",
            atmosphere=SimpleNamespace(name="ARGON_FLOW"),
        ),
    )

    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    assert summary["carrier_identity"] == "Ar"
    assert summary["p_carrier_bar"] == pytest.approx(0.009)


VPR_P6A_TRACE_CONTROLS = {
    "sio_start_temperature_c": 1050.0,
    "sio_hold_temperature_c": 1600.0,
    "sio_ramp_c_per_hr": 15.0,
    "sio_liner_temperature_c": 1100.0,
}

# Schema-shape: the top-level keys every runner output must expose.
TOP_LEVEL_KEYS = frozenset({
    "schema_version",
    "run_metadata",
    "final_state",
    "final",
    "yield_disposition",
    "product_classification",
    "terminal_product_taxonomy",
    "thermal_train_report",
    "stage_purity_report",
    "vapor_pressure_source_report",
    "vapour_rail_instrumentation",
    "condensation_refusals_by_species",
    "shuttle_refusal_history",
    "c7_product_report",
    "c7_refusal_diagnostic",
    "degraded_path_engagement",
    "melt_redox_gate_floor_fallback_engagement",
    "pO2_enforcement_by_hour",
    "per_hour_summary",
    "shadow_trace",
    "status",
    "reason",
    "error_message",
})

DEGRADED_PATH_KEYS = frozenset({
    "vapour_pressure_extrapolation",
    "condensation_antoine_extrapolation",
    "capture_budget_regularizer",
    "transport_d_ab_proxy",
    "unmeasured_alpha_evaporation_fallback",
    "pipe_m_avg_fallback",
    "crown_geometry_defaulted",
    "sweep_throughput_defaulted",
    "defaulted_duct_geometry",
    "sink_pressure_extrapolation",
    "crown_wall_pO2_zero_limit",
    "wall_condensation_thermo_extrapolated",
    "antoine_pole_clausius_extension",
    "wall_saturation_pressure_out_of_validated_range",
    "wall_pO2_unknown_pO2_free_route_used",
    "crown_saturation_unavailable",
})

# Schema-shape: keys every ``run_metadata`` block must expose.
RUN_METADATA_KEYS = frozenset({
    "schema_version",
    "feedstock_id",
    "campaign",
    "hours_requested",
    "hours_completed",
    "campaigns_elapsed",
    "mass_kg",
    "additives_kg",
    "track",
    "backend",
    "backend_status",
    "backend_authoritative",
    "backend_real_active",
    "evidence_class",
    "runtime_status",
    "label_source",
    "certification_allowed",
    "started_at_utc",
    "engines_used",
    "kernel_commit_sha",
})

# Schema-shape: keys every per_hour_summary entry must expose.
PER_HOUR_KEYS = frozenset({
    "hour",
    "campaign",
    "T_C",
    "P_total_bar",
    "pO2_bar",
    "mass_balance_pct",
    "O2_yield_kg_cumulative",
    "O2_source_side_potential_kg_cumulative",
    "O2_metric_label",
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
    "vapour_batch_summary",
    "vapour_batch_flux_overlay",
    "shuttle_phase",
    "shuttle_injected_kg_hr",
    "shuttle_reduced_kg_hr",
    "shuttle_metal_produced_kg_hr",
    "shuttle_K_inventory_kg",
    "shuttle_Na_inventory_kg",
    "shuttle_cycle",
    "mre_voltage_V",
    "mre_current_A",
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
})
PER_HOUR_OPTIONAL_KEYS = frozenset({
    "p_carrier_bar",
    "carrier_identity",
    "pO2_enforcement",
    # Conditionally-emitted per-hour keys: present on a row only when the
    # backing source is populated (staged / diagnostic / real-backend runs),
    # so they are absent on plain internal-analytical smoke scenarios.
    # Whitelisted
    # so the per_hour_summary issubset gate accepts a legitimate row instead of
    # flagging key drift (BUG-032 + same-class sweep; see
    # docs/runner-output-schema.md "Per-hour summary"). Most come from
    # HourSnapshot fields via build_per_hour_summary; reduced_real_cache_state is
    # added downstream by simulator/run_executor.py from the simulator's
    # _last_reduced_real_cache_state when it is not None.
    "evap_plane_selectivity",
    "mre_uncertified_yield",
    "mre_ellingham_ladder_diagnostic",
    "mre_decomposition_voltage_status_by_oxide",
    "fe_redox_split",
    "stage_3_capture",
    "redox_source_breakdown",
    "oxygen_reservoir",
    "high_t_melt_activity",
    "mass_balance_error_category",
    "reduced_real_cache_state",
    "c2a_staged_gas",
    "metal_phase_stratification",
    "condensation_withheld",
    "condensation_refusals_by_species",
    "high_t_melt_activity",
    "wall_pO2_stock_unpriced",
    # Optional on a per-hour row and on run_metadata when a law executed.
    # Not a top-level runner payload key. The hourly simulation_tick omits
    # it: the cumulative registry would grow the socket payload.
    "law_disclosures",
})

VAPOR_PRESSURE_SOURCE_REPORT_KEYS = frozenset({
    "species",
    "summary",
    "total_species",
    "activity_sources",
    "vapor_pressure_backend_status",
    "vapor_pressure_backend_status_summary",
    "vapor_pressure_backend_status_reason",
    "vapor_pressure_fallback_source",
    "authoritative_for_requested_vapor_pressure",
})


# Three representative scenarios.  Each one mirrors the Goal #18
# CHECKLIST exactly so changes to fixture filenames or run arguments
# stay traceable to that doc.
SCENARIOS = [
    {
        "name": "lunar_mare_low_ti_C0_24h",
        "feedstock_id": "lunar_mare_low_ti",
        "campaign": "C0",
        "hours": 24,
        "additives_kg": {},
        # Golden mechanism attribution: SC-67 prevents the legacy hour-5 Ca
        # fallback spike (80.9228 kg/h), so the evaporation freeze gate no
        # longer inserts an extra 275 C hold. C2A_STAGED starts one hour
        # earlier and contributes two 1250 C rows instead of one; summing those
        # executable rows moves Fe 9.31e-7 -> 3.39e-6 kg/h-row, SiO
        # 2.98e-7 -> 1.12e-6, Na 2.56e-4 -> 1.82e-3, and K
        # 3.96e-5 -> 2.61e-4.
        "fixture": "lunar_mare_low_ti_C0_24h.json",
    },
    {
        "name": "mars_basalt_C2A_12h",
        "feedstock_id": "mars_basalt",
        "campaign": "C2A",
        "hours": 12,
        # mars_basalt requires Stage 0 carbon reductant; without it
        # load_batch raises an AccountingError.
        "additives_kg": {"C": 30.0},
        # Golden mechanism attribution: SC-67 makes mixed transport coverage a
        # partial authoritative result: successful species remain computable
        # while missing rows are excluded. Avoiding whole-intent unavailability
        # also avoids legacy allow_fallback_vapor, which produced the hour-7 Na
        # spike (25.7078 kg/h), 95.8781 kWh, and 279.557 mol O2-equivalent
        # evaporative-metal-loss; later cumulative/ledger deltas propagate from
        # removing that spike.
        "fixture": "mars_basalt_C2A_12h.json",
    },
    {
        "name": "ci_carbonaceous_chondrite_C2B_12h",
        "feedstock_id": "ci_carbonaceous_chondrite",
        "campaign": "C2B",
        "hours": 12,
        "additives_kg": {},
        # Golden mechanism attribution: SC-67 keeps successfully computed
        # species authoritative when another transport row is missing, instead
        # of making the whole intent unavailable and entering legacy
        # allow_fallback_vapor. Removing that fallback deletes the final-hour Ca
        # spike (15.8319 kg/h), 87.3334 kWh, and 197.513 mol O2-equivalent
        # evaporative-metal-loss; later ledger/purity deltas propagate from it.
        "fixture": "ci_carbonaceous_chondrite_C2B_12h.json",
    },
]


def _run_scenario(scenario: dict, *, capture: bool = False):
    """Run once; optionally return raw flux and ledger preimages with the payload.

    Run metadata overrides pin started_at_utc + kernel_commit_sha to
    fixture-stable values so a fresh machine reproduces the goldens
    even when the repo SHA changes.
    """

    run = PyrolysisRun(
        feedstock_id=scenario["feedstock_id"],
        campaign=scenario["campaign"],
        hours=scenario["hours"],
        additives_kg=dict(scenario["additives_kg"]),
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "goal-18-fixture",
        },
    )
    if not capture:
        return run.run()

    flux_maps = []
    flux_dispatch_temperatures = []
    dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_flux_maps(provider, request):
        result = dispatch(provider, request)
        flux_maps.append((result.diagnostic or {}).get("evaporation_flux_kg_hr"))
        flux_dispatch_temperatures.append(float(request.temperature_C))
        return result

    with patch.object(BuiltinEvaporationFluxProvider, "dispatch", capture_flux_maps):
        payload = run.run()
    ledger_output = {
        "product_ledger_kg_at_hour": [
            row.get("product_ledger_kg_at_hour", {})
            for row in payload["per_hour_summary"]
        ],
        "final_state": payload["final_state"],
    }
    return payload, {
        "flux_maps": flux_maps,
        "flux_dispatch_temperatures": flux_dispatch_temperatures,
        "ledger_output": ledger_output,
    }


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda scenario: scenario["name"])
def test_runner_payload_engine_versions_have_no_host_identity(
    scenario, runner_golden_loader
):
    payload, _, expected_text = runner_golden_loader(scenario)
    # JSON encoders accept str subclasses, but section storage requires plain nodes.
    assert json.loads(json.dumps(payload, allow_nan=False)) == payload
    versions = [
        token["value"]
        for path, token in nodes(payload).items()
        if path.rsplit("/", 1)[-1] == "engine_version"
    ]
    expected_versions = [
        token["value"]
        for path, token in nodes(json.loads(expected_text)).items()
        if path.rsplit("/", 1)[-1] == "engine_version"
    ]

    assert bool(versions) == bool(expected_versions)
    for version in versions:
        assert re.search(
            r"/(?:Users|home|private|tmp|var|root|opt)(?:/|\b)",
            version,
            flags=re.IGNORECASE,
        ) is None
        assert re.search(r"\b[A-Za-z]:\\", version) is None
        assert "server=" not in version.casefold()


_LUNAR_C0_RESULT_BUILD_COUNT = 0


@pytest.fixture(scope="module")
def _lunar_c0_scenario_result_copy_factory():
    global _LUNAR_C0_RESULT_BUILD_COUNT
    _LUNAR_C0_RESULT_BUILD_COUNT += 1
    assert _LUNAR_C0_RESULT_BUILD_COUNT == 1, (
        "the lunar C0 scenario was rebuilt in one worker"
    )
    cached_result = _run_scenario(SCENARIOS[0])

    def copy_result():
        return deepcopy(cached_result)

    return copy_result


@pytest.fixture
def lunar_c0_scenario_result(_lunar_c0_scenario_result_copy_factory):
    return _lunar_c0_scenario_result_copy_factory()


def _assert_authoritative_flux_capture(payload: dict, capture: dict) -> None:
    assert payload.get("status") == "ok", (
        "runner output must complete successfully before its flux or ledger "
        f"digests are accepted; status={payload.get('status')!r}, "
        f"reason={payload.get('reason')!r}, "
        f"error_message={payload.get('error_message')!r}"
    )
    flux_maps = capture.get("flux_maps")
    assert flux_maps, (
        "runner completed without any BuiltinEvaporationFluxProvider dispatch; "
        "empty flux captures must not satisfy golden or digest pins"
    )

    dispatch_temperatures = capture.get("flux_dispatch_temperatures", ())
    assert len(dispatch_temperatures) == len(flux_maps)
    dispatched_by_temperature = Counter(dispatch_temperatures)
    hours_by_temperature = Counter(
        float(row["T_C"])
        for row in payload["per_hour_summary"]
        if int(
            ((row.get("vapour_batch_summary") or {}).get("n_flux_active", 0))
            or 0
        )
        > 0
    )
    missing_hours = {
        temperature: count - dispatched_by_temperature[temperature]
        for temperature, count in hours_by_temperature.items()
        if dispatched_by_temperature[temperature] < count
    }
    assert not missing_hours, (
        "the authoritative evaporation flux provider did not serve every "
        f"runner hour: {missing_hours}"
    )


def _flux_ledger_pins(payload: dict, capture: dict) -> dict[str, str]:
    _assert_authoritative_flux_capture(payload, capture)
    assert capture["flux_maps"], (
        "cannot calculate runner flux digest from an empty provider capture"
    )

    def canonical_json(value):
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")

    return {
        "flux_maps_sha256": hashlib.sha256(canonical_json(capture["flux_maps"])).hexdigest(),
        "ledger_sha256": hashlib.sha256(canonical_json(capture["ledger_output"])).hexdigest(),
    }


def test_o2_bubbler_engine_evidence_uses_effective_zero_override():
    manager = CampaignManager({
        "campaigns": {"C4": {"o2_bubbler_kg_per_hr": 1.0}},
    })
    manager.overrides[CampaignPhase.C4.name] = {
        "o2_bubbler_kg_per_hr": 0.0,
    }
    sim = SimpleNamespace(campaign_mgr=manager)
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        runtime_campaign_overrides={
            "C4": {"o2_bubbler_kg_per_hr": 0.0},
        },
    )

    assert run._requests_o2_bubbler_runtime(sim) is False

    manager.overrides[CampaignPhase.C4.name] = {
        "o2_bubbler_kg_per_hr": 0.25,
    }
    assert run._requests_o2_bubbler_runtime(sim) is True


def test_o2_bubbler_refusal_is_visible_in_runner_envelope_without_advancing():
    payload = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        runtime_campaign_overrides={
            "C0": {"o2_bubbler_kg_per_hr": -1.0},
        },
    ).run()

    assert payload["status"] == "refused"
    assert payload["reason"] == "negative_rate_kg_per_hr"
    assert payload["run_metadata"]["hours_completed"] == 0
    assert payload["run_metadata"]["refusal_diagnostic"] == {
        "status": "refused",
        "reason": "negative_rate_kg_per_hr",
        "rate_kg_per_hr": -1.0,
        "injected_mol": 0.0,
    }


@pytest.mark.parametrize(
    "alias",
    ["internal-analytical", "internal_analytical", "stub", "diagnostic_stub"],
)
def test_pyrolysis_run_accepts_legacy_aliases_and_emits_canonical_token(alias):
    run = PyrolysisRun(feedstock_id="lunar_mare_low_ti", backend_name=alias)
    assert run.backend_name == "internal-analytical"


def test_melt_redox_gate_floor_fallback_engagement_is_explicit_and_aggregated():
    healthy = SimpleNamespace(
        _melt_redox_liquidus_gate_fallback_summary=lambda: {},
    )
    degraded = SimpleNamespace(
        _melt_redox_liquidus_gate_fallback_summary=lambda: {
            "engaged": True,
            "total_count": 3,
            "recent_hourly": [
                {
                    "campaign": "C0",
                    "hour": 0,
                    "campaign_hour": 0,
                    "count": 2,
                },
                {
                    "campaign": "C0",
                    "hour": 1,
                    "campaign_hour": 1,
                    "count": 1,
                },
            ],
        },
    )

    assert _melt_redox_gate_floor_fallback_engagement(healthy) == {
        "engaged": False,
        "total_count": 0,
        "by_hour": [],
    }
    assert _melt_redox_gate_floor_fallback_engagement(degraded) == {
        "engaged": True,
        "total_count": 3,
        "by_hour": [
            {
                "campaign": "C0",
                "hour": 0,
                "campaign_hour": 0,
                "count": 2,
            },
            {
                "campaign": "C0",
                "hour": 1,
                "campaign_hour": 1,
                "count": 1,
            },
        ],
    }


def test_degraded_path_engagement_is_explicit_and_aggregated():
    healthy = SimpleNamespace(_degraded_path_engagement_summary=lambda: {})
    degraded = SimpleNamespace(
        _degraded_path_engagement_summary=lambda: {
            path: {
                "total_count": index,
                "by_hour": [{"hour": 0, "count": index}],
            }
            for index, path in enumerate(sorted(DEGRADED_PATH_KEYS), start=1)
        }
    )

    healthy_summary = _degraded_path_engagement(healthy)
    assert set(healthy_summary) == DEGRADED_PATH_KEYS
    assert all(
        value == {"engaged": False, "total_count": 0, "by_hour": []}
        for value in healthy_summary.values()
    )

    degraded_summary = _degraded_path_engagement(degraded)
    assert set(degraded_summary) == DEGRADED_PATH_KEYS
    for index, path in enumerate(sorted(DEGRADED_PATH_KEYS), start=1):
        assert degraded_summary[path] == {
            "engaged": True,
            "total_count": index,
            "by_hour": [{"hour": 0, "count": index}],
        }


def test_c3_alkali_recipe_dose_routes_to_credit_line_not_additives():
    # S2b: the C3 alkali dose is a recycled credit-line draw request, NOT a
    # physical additives_kg seed. additives_kg stays empty; the dose surfaces
    # as c3_alkali_credit_* metadata and shuttle inventory.
    schema = RecipeSchema()
    na_dose = ("campaigns", "C3", "alkali_dosing", "Na_kg")
    k_dose = ("campaigns", "C3", "alkali_dosing", "K_kg")
    patch = RecipePatch({na_dose: 12.0, k_dose: 4.0}).validated(schema)
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
        setpoints_patch=schema.to_setpoints_patch(patch),
    )

    config = run._session_config()
    session = run._start_session()
    sim = session.simulator
    payload = run.run()

    assert dict(config.additives_kg) == {}
    assert sim.record.additives_kg == {}
    assert sim.shuttle_Na_inventory_kg >= 12.0
    assert sim._c3_alkali_credit_drawn_kg_by_species["Na"] == pytest.approx(12.0)
    assert sim.atom_ledger.kg_by_account("reservoir.reagent.Na").get("Na", 0.0) == (
        pytest.approx(-12.0)
    )
    assert payload["run_metadata"]["additives_kg"] == {}
    assert payload["run_metadata"]["c3_alkali_credit_dose_kg_by_species"] == {
        "K": 4.0,
        "Na": 12.0,
    }
    assert payload["run_metadata"]["c3_alkali_credit_drawn_kg_by_species"][
        "Na"
    ] >= 12.0
    assert payload["run_metadata"]["c3_alkali_credit_drawn_kg_by_species"][
        "K"
    ] == pytest.approx(0.0)
    assert payload["run_metadata"]["c3_alkali_credit_outstanding_kg_by_species"][
        "Na"
    ] >= 12.0
    _assert_mass_balance_bound(payload)

    undosed = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
    ).run()
    assert undosed["run_metadata"]["additives_kg"] == {}


def test_c3_alkali_dose_deadband_does_not_route_tiny_continuous_draws():
    setpoints = {
        "campaigns": {
            "C3": {
                "alkali_dosing": {
                    "Na_kg": 1e-12,
                    "K_kg": C3_ALKALI_DOSING_ZERO_LEVEL_KG_BY_PATH[
                        C3_ALKALI_DOSING_K_KG_PATH
                    ],
                }
            }
        }
    }
    active_setpoints = {
        "campaigns": {
            "C3": {
                "alkali_dosing": {
                    "Na_kg": (
                        C3_ALKALI_DOSING_ZERO_LEVEL_KG_BY_PATH[
                            C3_ALKALI_DOSING_NA_KG_PATH
                        ]
                        + 0.01
                    )
                }
            }
        }
    }

    assert _c3_alkali_dosing_kg_by_species(setpoints) == {}
    assert _c3_alkali_dosing_kg_by_species(active_setpoints) == {
        "Na": pytest.approx(
            C3_ALKALI_DOSING_ZERO_LEVEL_KG_BY_PATH[
                C3_ALKALI_DOSING_NA_KG_PATH
            ]
            + 0.01
        )
    }


def test_c3_alkali_dosing_conflict_fail_loud():
    """CONFLICT: explicit additives_kg and C3 alkali_dosing must not disagree."""
    schema = RecipeSchema()
    na_dose = ("campaigns", "C3", "alkali_dosing", "Na_kg")
    k_dose = ("campaigns", "C3", "alkali_dosing", "K_kg")
    patch = RecipePatch({na_dose: 12.0, k_dose: 4.0}).validated(schema)
    setpoints_patch = schema.to_setpoints_patch(patch)

    conflict = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
        additives_kg={"Na": 5.0},
        setpoints_patch=setpoints_patch,
        allow_fallback_vapor=True,
    )
    with pytest.raises(
        RunnerError,
        match=(
            r"campaigns\.C3\.alkali_dosing\.Na_kg conflicts with "
            r"additives_kg\['Na'\]"
        ),
    ):
        conflict._session_config()

    k_conflict = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
        additives_kg={"K": 1.0},
        setpoints_patch=setpoints_patch,
        allow_fallback_vapor=True,
    )
    with pytest.raises(
        RunnerError,
        match=(
            r"campaigns\.C3\.alkali_dosing\.K_kg conflicts with "
            r"additives_kg\['K'\]"
        ),
    ):
        k_conflict._session_config()

    dosing_only = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
        setpoints_patch=setpoints_patch,
        allow_fallback_vapor=True,
    )
    dosing_config = dosing_only._session_config()
    assert dict(dosing_config.additives_kg) == {}
    assert dosing_config.setpoints["campaigns"]["C3"]["alkali_dosing"] == {
        "K_kg": pytest.approx(4.0),
        "Na_kg": pytest.approx(12.0),
    }

    additive_only = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C3_NA",
        hours=1,
        additives_kg={"Na": 5.0, "K": 2.0},
        allow_fallback_vapor=True,
    )
    additive_config = additive_only._session_config()
    assert additive_config.additives_kg["Na"] == pytest.approx(5.0)
    assert additive_config.additives_kg["K"] == pytest.approx(2.0)


def test_runtime_campaign_overrides_refuse_unknown_field_names() -> None:
    valid = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A",
        runtime_campaign_overrides={
            "C2A": {
                "pO2_mbar": 1.0,
                "p_total_mbar": 9.0,
                "ramp_rate": 12.0,
            }
        },
        allow_fallback_vapor=True,
    )
    assert valid._session_config().runtime_campaign_overrides["C2A"] == {
        "pO2_mbar": 1.0,
        "p_total_mbar": 9.0,
        "ramp_rate": 12.0,
    }

    poisoned = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A",
        runtime_campaign_overrides={"C2A": {"unused_limit": 1.0}},
        allow_fallback_vapor=True,
    )
    with pytest.raises(
        RunnerError,
        match=(
            r"runtime_campaign_overrides\['C2A'\]\.unused_limit.*"
            r"known overridable fields.*pO2_mbar"
        ),
    ):
        poisoned._session_config()


def _assert_schema_shape(payload: dict) -> None:
    """Assert the runner-output schema contract.

    Tested as its own helper so:

    * each scenario's schema-shape assertion is identical;
    * a contract test (``test_runner_schema_shape_contract``) can call
      this without picking a specific scenario.
    """

    assert RUNNER_SCHEMA_VERSION == "1.10.0"
    assert set(payload) == TOP_LEVEL_KEYS, (
        f"top-level keys drift: {set(payload) - TOP_LEVEL_KEYS} extra, "
        f"{TOP_LEVEL_KEYS - set(payload)} missing"
    )
    assert payload["schema_version"] == RUNNER_SCHEMA_VERSION
    yield_disposition = payload["yield_disposition"]
    assert yield_disposition["schema_version"] == "5.0"
    assert len(yield_disposition["destination_bins"]) == 12
    assert "metal_phase_retained" in yield_disposition["destination_bins"]
    assert yield_disposition["closure"]["maximum_residual_fraction"] <= 5.0e-14
    for row in yield_disposition["fraction_table"]["rows"]:
        assert abs(sum(row["destination_fractions"].values()) - 1.0) <= 5.0e-14
        assert row["attribution_method"] in {"tracked", "pool_ratio"}
    for row in yield_disposition["melt_retained_subdispositions"]["rows"]:
        assert row["attribution_method"] in {"tracked", "pool_ratio"}
    for row in yield_disposition["links"]:
        assert row["attribution_method"] in {"tracked", "pool_ratio"}
    for row in yield_disposition["terminal_species_streams"]:
        assert row["attribution_method"] in {
            "tracked",
            "pool_ratio",
            "origin_unattributed",
        }
    for row in yield_disposition["reagent_cycle"]["rows"]:
        assert row["attribution_method"] in {"tracked", "pool_ratio"}
    assert isinstance(yield_disposition["nodes"], list)
    assert isinstance(yield_disposition["links"], list)

    degraded_paths = payload["degraded_path_engagement"]
    assert set(degraded_paths) == DEGRADED_PATH_KEYS
    for path, engagement in degraded_paths.items():
        assert set(engagement) == {"engaged", "total_count", "by_hour"}, path
        assert engagement["engaged"] is (engagement["total_count"] > 0), path
        assert isinstance(engagement["total_count"], int), path
        assert isinstance(engagement["by_hour"], list), path
        assert sum(int(row["count"]) for row in engagement["by_hour"]) == (
            engagement["total_count"]
        ), path

    assert set(payload["run_metadata"]).issuperset(RUN_METADATA_KEYS), (
        f"run_metadata missing keys: "
        f"{RUN_METADATA_KEYS - set(payload['run_metadata'])}"
    )
    metadata = payload["run_metadata"]
    assert metadata["evidence_class"] == "internal-analytical"
    assert metadata["runtime_status"] in {"ok", "unavailable", "out_of_domain"}
    assert metadata["backend_real_active"] is metadata["backend_authoritative"]
    assert metadata["certification_allowed"] is False
    engines_used = payload["run_metadata"]["engines_used"]
    assert isinstance(engines_used, dict)
    assert "active" in engines_used
    assert "requested" in engines_used
    assert "registry" in engines_used
    # engines_used.active is the flat {intent: provider_id} view spec'd
    # by Goal #18 CHECKLIST item 3.
    assert isinstance(engines_used["active"], dict)
    for intent, provider in engines_used["active"].items():
        assert isinstance(intent, str)
        assert isinstance(provider, str)

    assert isinstance(payload["final_state"], dict)
    for account, species_mol in payload["final_state"].items():
        assert isinstance(account, str)
        assert isinstance(species_mol, dict)
        for species, mol in species_mol.items():
            assert isinstance(species, str)
            assert isinstance(mol, (int, float))

    assert set(payload["final"]) == {
        "wall_deposit_by_species_kg",
        "deposit_by_surface_species_kg",
        "pump_outlet_by_species_kg",
    }
    assert isinstance(payload["final"]["wall_deposit_by_species_kg"], dict)
    assert isinstance(payload["final"]["deposit_by_surface_species_kg"], dict)
    assert (
        payload["final"]["pump_outlet_by_species_kg"]
        == NOT_APPLICABLE_UNTIL_P0
    )

    assert isinstance(payload["stage_purity_report"], dict)
    for stage_key, stage in payload["stage_purity_report"].items():
        assert isinstance(stage_key, str)
        assert set(stage).issuperset({
            "stage_number",
            "label",
            "accepted_species",
            "designated_species_kg",
            "impurity_species_kg",
            "purity_fraction",
            "verdict",
        })
        assert stage["verdict"] in STAGE_PURITY_VERDICTS
        if stage["verdict"] == STAGE_PURITY_VERDICT_INDETERMINATE:
            assert stage["purity_fraction"] is None
            assert stage["reason"] == STAGE_PURITY_NO_CAPTURED_MASS
        else:
            assert isinstance(stage["purity_fraction"], (int, float))
            assert "reason" not in stage

    source_report = payload["vapor_pressure_source_report"]
    assert isinstance(source_report, dict)
    assert set(source_report) == VAPOR_PRESSURE_SOURCE_REPORT_KEYS
    assert isinstance(source_report["species"], dict)
    assert isinstance(source_report["activity_sources"], dict)
    assert isinstance(source_report["summary"], dict)
    assert source_report["total_species"] == len(source_report["species"])
    assert isinstance(source_report["vapor_pressure_backend_status"], str)
    assert isinstance(
        source_report["vapor_pressure_backend_status_summary"],
        dict,
    )
    assert isinstance(
        source_report["vapor_pressure_backend_status_reason"],
        str,
    )
    assert isinstance(source_report["vapor_pressure_fallback_source"], str)
    assert source_report[
        "authoritative_for_requested_vapor_pressure"
    ] in {True, False, None}
    for species, entry in source_report["species"].items():
        assert isinstance(species, str)
        assert isinstance(entry, str)
        source = entry
        # Per-species sources carry a colon-suffixed evidence detail after the
        # SC-05 label-honesty fix (e.g. "builtin_authoritative:standard_reaction_term",
        # "vaporock_backsolved_curve_fit:backsolved_vaporock_curve_fit",
        # "builtin_extrapolation_limited:..."). The contract pins the CLASS
        # prefix, not the exact suffixed string.
        # "builtin_authority_limited" is the reconstructed-authority class
        # introduced by the Ellingham-authority provenance fix (4256fda):
        # authority limited by reconstruction, distinct from authoritative
        # fits and from fit-range extrapolation.
        assert source.split(":", 1)[0] in {
            "thermoengine",
            "alphamelts_python_api",
            "alphamelts_text",
            "vaporock",
            "vaporock_backsolved_curve_fit",
            "builtin_fallback",
            "builtin_authoritative",
            "builtin_authority_limited",
            "builtin_extrapolation_limited",
            "kernel_diagnostic",
        }
    for species, activity_source in source_report["activity_sources"].items():
        assert species in source_report["species"]
        assert set(activity_source) in (
            {"rung", "source", "x", "reason"},
            {"rung", "source", "x", "reason", "warning"},
        )
        assert activity_source["rung"] in {
            "published_gamma",
            "ideal_mixing",
        }
        assert isinstance(activity_source["source"], str)
        assert isinstance(activity_source["x"], (int, float))
        assert activity_source["reason"] == (
            "alphaMELTS supplied no oxide-component activity"
        )
        if "warning" in activity_source:
            assert isinstance(activity_source["warning"], str)
    for source, item in source_report["summary"].items():
        assert isinstance(source, str)
        assert set(item) == {"count", "percentage"}
        assert isinstance(item["count"], int)
        assert isinstance(item["percentage"], (int, float))
    for status, item in source_report[
        "vapor_pressure_backend_status_summary"
    ].items():
        assert isinstance(status, str)
        assert set(item) == {"count", "percentage"}
        assert isinstance(item["count"], int)
        assert isinstance(item["percentage"], (int, float))

    assert isinstance(payload["c7_product_report"], dict)
    assert isinstance(payload["c7_refusal_diagnostic"], dict)
    assert isinstance(payload["vapour_rail_instrumentation"], dict)
    assert payload["vapour_rail_instrumentation"].get("schema") == (
        "vapour_rail_instrumentation.v1"
    )
    assert isinstance(payload["condensation_refusals_by_species"], dict)
    assert isinstance(payload["per_hour_summary"], list)
    assert isinstance(payload["pO2_enforcement_by_hour"], list)
    for row in payload["pO2_enforcement_by_hour"]:
        assert set(row).issuperset({
            "hour",
            "setpoint_mbar",
            "achieved_mbar",
            "limited_by_total_pressure",
            "status",
        })
    for entry in payload["per_hour_summary"]:
        assert PER_HOUR_KEYS.issubset(entry), (
            f"per_hour_summary key drift: extras "
            f"{set(entry) - PER_HOUR_KEYS}, missing "
            f"{PER_HOUR_KEYS - set(entry)}"
        )
        assert set(entry).issubset(PER_HOUR_KEYS | PER_HOUR_OPTIONAL_KEYS)
        assert isinstance(entry["metal_yields_kg"], dict)
        assert isinstance(entry["condensation_train_kg"], dict)
        assert isinstance(entry["vapor_species_kg_hr"], dict)
        assert isinstance(entry["wall_deposit_delta_kg"], dict)
        assert isinstance(entry["wall_deposit_cumulative_kg"], dict)
        assert entry["Kn"] is None or isinstance(entry["Kn"], (int, float))
        assert isinstance(entry["regime"], str)
        assert entry["transport_formula_id"] == NOT_APPLICABLE_UNTIL_P0

    assert isinstance(payload["shadow_trace"], list)
    for event in payload["shadow_trace"]:
        assert isinstance(event, dict)
        # operator_decision + parity_warning + parity_error are the only
        # event types the runner surfaces today.
        assert "event" in event

    assert payload["status"] in ("ok", "partial", "failed", "refused")
    assert isinstance(payload["reason"], str)
    assert isinstance(payload["error_message"], str)


def test_vapor_pressure_source_report_adds_separate_facet_status_summary():
    sim = SimpleNamespace(
        _last_vapor_pressures_source={
            "Na": "builtin_authoritative:legacy_pure_component_estimate",
            "SiO": "builtin_authoritative:standard_reaction_term",
        },
        _last_backend_diagnostics={
            "activity_source_by_species": {
                "Na": {
                    "rung": "published_gamma",
                    "source": "Sossi & Fegley 2018 Table 2",
                    "x": 0.25,
                    "reason": "alphaMELTS supplied no oxide-component activity",
                },
            },
            "vapor_pressure_backend_status": "fallback",
            "vapor_pressure_backend_status_reason": (
                "vaporock_to_antoine_fallback"
            ),
            "vapor_pressure_fallback_source": (
                "antoine_fallback_from_vaporock"
            ),
            "authoritative_for_requested_vapor_pressure": False,
        },
    )

    report = _vapor_pressure_source_report(sim)

    assert report["summary"] == {
        "builtin_authoritative:legacy_pure_component_estimate": {
            "count": 1,
            "percentage": 50.0,
        },
        "builtin_authoritative:standard_reaction_term": {
            "count": 1,
            "percentage": 50.0,
        },
    }
    assert report["species"] == {
        "Na": "builtin_authoritative:legacy_pure_component_estimate",
        "SiO": "builtin_authoritative:standard_reaction_term",
    }
    assert report["activity_sources"] == {
        "Na": {
            "rung": "published_gamma",
            "source": "Sossi & Fegley 2018 Table 2",
            "x": 0.25,
            "reason": "alphaMELTS supplied no oxide-component activity",
        },
    }
    assert report["vapor_pressure_backend_status"] == "fallback"
    assert report["vapor_pressure_backend_status_summary"] == {
        "fallback": {"count": 2, "percentage": 100.0}
    }
    assert (
        report["vapor_pressure_backend_status_reason"]
        == "vaporock_to_antoine_fallback"
    )
    assert (
        report["vapor_pressure_fallback_source"]
        == "antoine_fallback_from_vaporock"
    )
    assert report["authoritative_for_requested_vapor_pressure"] is False


def test_vapor_pressure_source_report_surfaces_not_attempted():
    # SC-03 (t-121): a production CONSUMER — the runner vapor-provenance report — must READ +
    # surface the 'not_attempted' facet status, not merely have the backend emit it. Without a
    # consumer-level assertion the marker could be produced-but-never-surfaced dead metadata.
    sim = SimpleNamespace(
        _last_vapor_pressures_source={
            "Na": "builtin_authoritative:legacy_pure_component_estimate",
        },
        _last_backend_diagnostics={
            "vapor_pressure_backend_status": "not_attempted",
            "vapor_pressure_backend_status_reason": (
                "vaporock_unavailable_not_attempted"
            ),
        },
    )

    report = _vapor_pressure_source_report(sim)

    assert report["vapor_pressure_backend_status"] == "not_attempted"
    assert report["vapor_pressure_backend_status_summary"] == {
        "not_attempted": {"count": 1, "percentage": 100.0}
    }
    assert (
        report["vapor_pressure_backend_status_reason"]
        == "vaporock_unavailable_not_attempted"
    )


def _assert_mass_balance_bound(payload: dict) -> None:
    """Every per-hour entry must keep mass_balance_pct under the tolerance."""

    for entry in payload["per_hour_summary"]:
        assert abs(entry["mass_balance_pct"]) < MASS_BALANCE_MAX_PCT, (
            f"hour {entry['hour']} mass_balance_pct={entry['mass_balance_pct']}"
            f" exceeded {MASS_BALANCE_MAX_PCT}%"
        )


def _nested_wall_deposit_kg(values) -> dict[str, dict[str, float]]:
    nested = defaultdict(dict)
    for (segment, species), kg in sorted(values.items()):
        amount = float(kg)
        if abs(amount) > 1.0e-12:
            nested[str(segment)][str(species)] = amount
    return {
        segment: dict(sorted(species_kg.items()))
        for segment, species_kg in sorted(nested.items())
    }


def _assert_nested_kg_close(actual: dict, expected: dict) -> None:
    assert actual.keys() == expected.keys()
    for segment, expected_species in expected.items():
        actual_species = actual[segment]
        assert actual_species.keys() == expected_species.keys()
        for species, expected_kg in expected_species.items():
            assert actual_species[species] == pytest.approx(expected_kg, abs=1e-12)


def _assert_flat_kg_close(actual: dict, expected: dict) -> None:
    assert actual.keys() == expected.keys()
    for species, expected_kg in expected.items():
        assert actual[species] == pytest.approx(expected_kg, abs=1e-12)


def _assert_species_totals_match_trace(actual: dict, trace_values: dict) -> None:
    expected = defaultdict(float)
    for (_segment, species), kg in trace_values.items():
        expected[str(species)] += float(kg)
    for species, actual_kg in actual.items():
        assert actual_kg == pytest.approx(expected.get(str(species), 0.0), abs=1e-12)
    nonzero_expected = {
        species
        for species, kg in expected.items()
        if abs(float(kg)) > 1.0e-12
    }
    assert nonzero_expected.issubset(actual.keys())


def _nested_total_kg(values: dict[str, dict[str, float]]) -> float:
    return sum(
        float(kg)
        for species_kg in values.values()
        for kg in species_kg.values()
    )


def _assert_p6a_payload_matches_trace(payload: dict, trace) -> None:
    cumulative = defaultdict(float)
    saw_wall_delta = False
    saw_vapor = False
    saw_kn = False

    assert len(payload["per_hour_summary"]) == len(trace.snapshots)
    for entry, snapshot, wall_delta in zip(
        payload["per_hour_summary"],
        trace.snapshots,
        trace.wall_deposit_by_segment_species_delta,
    ):
        expected_vapor = {
            str(species): float(kg_hr)
            for species, kg_hr in sorted(snapshot.evap_flux.species_kg_hr.items())
            if abs(float(kg_hr)) > 1.0e-12
        }
        _assert_flat_kg_close(entry["vapor_species_kg_hr"], expected_vapor)
        saw_vapor = saw_vapor or bool(expected_vapor)

        expected_delta = _nested_wall_deposit_kg(wall_delta)
        _assert_nested_kg_close(entry["wall_deposit_delta_kg"], expected_delta)
        saw_wall_delta = saw_wall_delta or bool(expected_delta)

        for key, kg in wall_delta.items():
            cumulative[key] += float(kg)
        expected_cumulative = _nested_wall_deposit_kg(cumulative)
        _assert_nested_kg_close(
            entry["wall_deposit_cumulative_kg"],
            expected_cumulative,
        )
        assert _nested_total_kg(
            entry["wall_deposit_cumulative_kg"]
        ) == pytest.approx(sum(float(kg) for kg in cumulative.values()), abs=1e-12)

        kn_summary = dict(snapshot.knudsen_regime_summary or {})
        if kn_summary:
            assert entry["Kn"] == pytest.approx(
                float(kn_summary["knudsen_number"]),
            )
            assert entry["regime"] == kn_summary["knudsen_regime"]
            saw_kn = True
        else:
            assert entry["Kn"] is None
            assert entry["regime"] == ""
        assert entry["transport_formula_id"] == NOT_APPLICABLE_UNTIL_P0

    assert saw_wall_delta
    assert saw_vapor
    assert saw_kn
    _assert_nested_kg_close(
        payload["final"]["deposit_by_surface_species_kg"],
        _nested_wall_deposit_kg(trace.wall_deposit_by_segment_species_kg),
    )
    _assert_species_totals_match_trace(
        payload["final"]["wall_deposit_by_species_kg"],
        trace.wall_deposit_by_segment_species_kg,
    )
    assert payload["final"]["pump_outlet_by_species_kg"] == NOT_APPLICABLE_UNTIL_P0


def _run_c2a_trace_export():
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A_continuous",
        hours=24,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        force_builtin_vapor_pressure=True,
        **VPR_P6A_TRACE_CONTROLS,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "vpr-p6a-parity",
        },
    )
    session = run._start_session()
    run._apply_sio_pre_run_controls(session.simulator)
    execution = RunExecutor().execute_session(session, hours=int(run.hours))
    payload = run._build_output(execution)
    return payload, execution


_VPR_P6A_RESULT_BUILD_COUNT = 0


@pytest.fixture(scope="module")
def _vpr_p6a_trace_result_copy_factory():
    global _VPR_P6A_RESULT_BUILD_COUNT
    _VPR_P6A_RESULT_BUILD_COUNT += 1
    assert _VPR_P6A_RESULT_BUILD_COUNT == 1, (
        "the VPR P6A trace was rebuilt in one worker"
    )
    cached_result = _run_c2a_trace_export()

    def copy_result():
        payload, execution = cached_result
        return (
            deepcopy(payload),
            SimpleNamespace(
                trace=deepcopy(execution.trace),
                per_hour=deepcopy(execution.per_hour),
            ),
        )

    return copy_result


@pytest.fixture
def vpr_p6a_trace_result(_vpr_p6a_trace_result_copy_factory):
    return _vpr_p6a_trace_result_copy_factory()


@pytest.mark.serial  # spawns CLI subprocess; flakes under xdist co-scheduling
@pytest.mark.xdist_group("serial")
def test_vpr_p6a_cli_artifact_matches_in_process_trace(
    tmp_path, vpr_p6a_trace_result
):
    """Design Section 9 R9.2/R9.5: CLI P6a exports match PhysicsTrace data."""

    assert _VPR_P6A_RESULT_BUILD_COUNT == 1
    _payload, execution = vpr_p6a_trace_result
    output = tmp_path / "vpr-p6a-cli.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C2A_continuous",
            "--hours=24",
            "--allow-fallback-vapor",
            "--allow-unmeasured-alpha-fallback",
            "--force-builtin-vapor-pressure",
            f"--sio-start-temperature-c={VPR_P6A_TRACE_CONTROLS['sio_start_temperature_c']}",
            f"--sio-hold-temperature-c={VPR_P6A_TRACE_CONTROLS['sio_hold_temperature_c']}",
            f"--sio-ramp-c-per-hr={VPR_P6A_TRACE_CONTROLS['sio_ramp_c_per_hr']}",
            f"--sio-liner-temperature-c={VPR_P6A_TRACE_CONTROLS['sio_liner_temperature_c']}",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=vpr-p6a-parity",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    # 2026-07-13: 6d95572 corrected the drift audit's backing domain to include
    # condensation-train credits; this C2A trace no longer has the former
    # 1e-9 kg false-positive metal_projection_drift and exits successfully.
    assert result.returncode == 0, (
        f"CLI failed despite the corrected drift audit (rc={result.returncode}): "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert output.exists(), f"CLI did not write {output}"
    cli_payload = json.loads(output.read_text())
    assert cli_payload["status"] == "ok"
    assert cli_payload["reason"] == ""
    _assert_p6a_payload_matches_trace(cli_payload, execution.trace)


@pytest.mark.xdist_group("serial")
def test_vpr_p6a_p0_gated_fields_are_explicit_sentinels(
    vpr_p6a_trace_result, _vpr_p6a_trace_result_copy_factory,
):
    """Design Section 9 R9.2/R9.3/R9.5: P6b-only fields are explicit P0 sentinels."""

    assert _VPR_P6A_RESULT_BUILD_COUNT == 1
    payload, execution = vpr_p6a_trace_result
    next_payload, next_execution = _vpr_p6a_trace_result_copy_factory()
    original_temperature = next_payload["per_hour_summary"][0]["T_C"]
    payload["per_hour_summary"][0]["T_C"] = original_temperature + 1.0
    assert next_payload["per_hour_summary"][0]["T_C"] == original_temperature
    assert execution.per_hour and next_execution.per_hour
    execution_key = next(iter(next_execution.per_hour[0]))
    original_execution_value = next_execution.per_hour[0][execution_key]
    execution.per_hour[0][execution_key] = object()
    assert next_execution.per_hour[0][execution_key] == original_execution_value
    assert (
        payload["final"]["pump_outlet_by_species_kg"]
        == NOT_APPLICABLE_UNTIL_P0
    )
    for entry in payload["per_hour_summary"]:
        assert entry["transport_formula_id"] == NOT_APPLICABLE_UNTIL_P0
    assert {
        "vapor_species_kg_hr",
        "wall_deposit_delta_kg",
        "wall_deposit_cumulative_kg",
        "Kn",
        "regime",
        "transport_formula_id",
    }.issubset(payload["per_hour_summary"][0])
    assert "deposit_by_surface_species_kg" in payload["final"]
    assert "pump_outlet_by_species_kg" in payload["final"]


def test_flux_ledger_pins_keep_required_runner_scenarios():
    scenario_names = {scenario["name"] for scenario in SCENARIOS}
    required_scenarios = {
        "lunar_mare_low_ti_C0_24h",
        "mars_basalt_C2A_12h",
        "ci_carbonaceous_chondrite_C2B_12h",
    }

    assert required_scenarios <= scenario_names
    assert scenario_names == set(SCENARIO_FLUX_LEDGER_PINS)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
def test_runner_golden_fixture_matches(scenario, runner_golden_loader):
    """A live run must reproduce the committed golden fixture exactly."""

    # lunar_mare_low_ti_C0_24h.json + mars_basalt_C2A_12h.json: regenerated
    # 2026-08-02 under REPAIRED MAGEMin config per the train13 adjudication;
    # prior fixtures were generated against the broken-liquidus job tree
    # (floor_fallback engaged, no_melt_redox_capacity). Mechanism signature
    # after repair: melt_redox_gate_floor_fallback_engagement = {engaged:
    # false, total_count: 0}. ci_carbonaceous_chondrite_C2B_12h.json was
    # unchanged. docs-private/research/2026-08-02-train13-adjudication.md
    actual, capture, expected_text = runner_golden_loader(scenario)
    expected = json.loads(expected_text)
    comparable = deterministic_gate_payload(actual)
    expected_comparable = deterministic_gate_payload(expected)

    pins = _flux_ledger_pins(actual, capture)
    _assert_schema_shape(actual)
    _assert_mass_balance_bound(actual)
    assert actual["status"] == "ok"
    assert actual["melt_redox_gate_floor_fallback_engagement"] == {
        "engaged": False,
        "total_count": 0,
        "by_hour": [],
    }
    assert comparable == expected_comparable, (
        f"runner output diverged from golden fixture {scenario['fixture']!s}; "
        "regenerate all canonical scenarios via "
        "`python3 scripts/regenerate_runner_goldens.py` if the change is "
        "intentional; the bare simulator.runner CLI omits scenario inputs."
    )
    assert pins == SCENARIO_FLUX_LEDGER_PINS[scenario["name"]]
    if scenario["name"] == "mars_basalt_C2A_12h":
        # Pin the merged d-137 envelope while keeping t-423's default carrier
        # covered. d-137 adds wall-deposit authority metadata to each row.
        canonical_hours = json.dumps(
            comparable["per_hour_summary"],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        expected_hours = json.dumps(
            expected_comparable["per_hour_summary"],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        assert canonical_hours == expected_hours
        # 80b65970f9: STRUCTURAL only (law disclosures, carrier notices, projection-threshold/MAGEMin authority data); no existing numeric value changed.
        assert hashlib.sha256(canonical_hours).hexdigest() == (
            "dabbfc84da0358970c7626c22e404c0287bc4dae78ee8535e0e600490909da06"
        )


def test_runner_golden_output_ignores_host_binding_receipts(
    tmp_path,
    monkeypatch,
):
    import simulator.engine_local_config as engine_config
    from simulator import engine_binding_admission

    host_config_path = tmp_path / "host" / "engines" / "engines.local.toml"
    host_config_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        engine_config,
        "config_path",
        lambda: host_config_path,
    )
    host_config_path.write_text("", encoding="utf-8")
    host_receipt_path = host_config_path.with_name(
        engine_binding_admission.RECEIPT_FILENAME
    )
    host_receipt_path.unlink(missing_ok=True)

    scenario = {**SCENARIOS[0], "hours": 1}
    without_host_receipt = deterministic_gate_payload(_run_scenario(scenario))
    host_receipt_path.write_text(
        json.dumps(
            {
                "schema_version": engine_binding_admission.RECEIPT_SCHEMA_VERSION,
                "assessed_at": "test-only",
                "entries": [],
            }
        ),
        encoding="utf-8",
    )
    with_valid_host_receipt = deterministic_gate_payload(_run_scenario(scenario))
    assert without_host_receipt == with_valid_host_receipt

    host_receipt_path.write_text("not json", encoding="utf-8")
    with_garbage_host_receipt = deterministic_gate_payload(_run_scenario(scenario))

    assert without_host_receipt == with_garbage_host_receipt


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s["name"])
def test_runner_is_deterministic(scenario):
    """Running the same scenario twice yields byte-identical JSON."""

    first = deterministic_gate_payload(_run_scenario(scenario))
    second = deterministic_gate_payload(_run_scenario(scenario))
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def test_runner_schema_shape_contract():
    """The shape contract is pinned by the simplest passing scenario.

    Lives separately so a future scenario removal still keeps the
    shape-checker live.
    """

    payload = _run_scenario({**SCENARIOS[0], "hours": 3})
    _assert_schema_shape(payload)


@pytest.mark.parametrize(
    ("scenario", "reagent_elements"),
    (
        (SCENARIOS[1], {"C", "O"}),
        (SCENARIOS[2], set()),
    ),
    ids=("mars_stage0_process_gas", "ci_stage0_vacuum_organics"),
)
def test_stage0_yield_disposition_closes_from_typed_origin(
    scenario,
    reagent_elements,
):
    """Typed-origin reagent-cycle closure.

    Mars still consumes declared C+O reagents. CI organics no longer
    declare ``oxygen_source: controlled_stage0_O2`` — Stage 0 is the
    vacuum organics source term, so the reagent-cycle O row is gone.
    Complete-oxidation fixtures that still declare an oxidant keep the
    O2 credit (see ``test_feedstock_inventory``).
    """
    payload = _run_scenario(scenario)
    disposition = payload["yield_disposition"]

    assert payload["status"] == "ok"
    assert disposition["closure"]["maximum_residual_fraction"] <= 5.0e-14
    assert disposition["reagent_cycle"]["closure_residual_fraction"] <= 5.0e-14
    assert {
        row["element"] for row in disposition["reagent_cycle"]["rows"]
    } == reagent_elements
    assert {
        row["attribution_method"]
        for row in disposition["fraction_table"]["rows"]
    } == {"tracked"}
    assert {
        row["attribution_method"]
        for row in disposition["links"]
    } == {"tracked"}
    assert {
        row["attribution_method"]
        for row in disposition["terminal_species_streams"]
    } == {"tracked"}
    assert {
        row["attribution_method"]
        for row in disposition["reagent_cycle"]["rows"]
    } == ({"tracked"} if reagent_elements else set())


def test_c7_schema_fields_have_success_failure_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "mpl"))
    run = PyrolysisRun(
        feedstock_id="targeted_super_kreep_ore",
        campaign="C7_CA_ALUMINOTHERMIC",
        hours=2,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        setpoints_patch={
            "campaigns": {
                "C7": {
                    "enabled": True,
                    "al_credit_limit_kg": 20.0,
                    "extent_fraction": 0.1,
                    "hold_time_h": 1.0,
                    "stir_factor": 6.0,
                }
            }
        },
        run_metadata_overrides={
            "started_at_utc": "2026-06-28T00:00:00Z",
            "kernel_commit_sha": "c7-schema-shape",
        },
    )

    success = run.run()
    failure = _runner_failure_result(
        error=RunnerError("C7 schema failure probe"),
        feedstock_id="targeted_super_kreep_ore",
        campaign="C7_CA_ALUMINOTHERMIC",
        hours=2,
        mass_kg=1000.0,
        additives_kg={},
        track="pyrolysis",
        backend_name="internal-analytical",
        engines={},
        metadata_overrides={
            "started_at_utc": "2026-06-28T00:00:00Z",
            "kernel_commit_sha": "c7-schema-shape",
        },
    )

    # 2026-07-11 0.6.0 E-MOVE: C7 completes its one-hour hold early, so the
    # two-hour success fixture is partial while preserving success/failure shape.
    assert success["status"] == "partial"
    assert set(success) == TOP_LEVEL_KEYS
    assert success["c7_product_report"]
    assert success["c7_refusal_diagnostic"]
    assert set(failure) == TOP_LEVEL_KEYS
    assert failure["status"] == "failed"
    assert failure["c7_product_report"] == {}
    assert failure["c7_refusal_diagnostic"] == {}


def test_c7_transport_refusal_is_exported(tmp_path, monkeypatch):
    monkeypatch.setenv("MPLCONFIGDIR", str(tmp_path / "mpl"))
    payload = PyrolysisRun(
        feedstock_id="targeted_super_kreep_ore",
        campaign="C7_CA_ALUMINOTHERMIC",
        hours=2,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        setpoints_patch={
            "campaigns": {
                "C7": {
                    "enabled": True,
                    "al_credit_limit_kg": 20.0,
                    "extent_fraction": 0.1,
                    "hold_time_h": 1.0,
                    "active_ca_condensation_route": False,
                }
            }
        },
        run_metadata_overrides={
            "started_at_utc": "2026-06-28T00:00:00Z",
            "kernel_commit_sha": "c7-transport-refusal",
        },
    ).run()

    refusal = payload["c7_refusal_diagnostic"]
    assert refusal["reason_refused"] == (
        "no_active_route_or_pressure_outside_vacuum_envelope"
    )
    assert refusal["c7_transport_refusal"] == refusal["reason_refused"]
    assert refusal["r_transport"] == pytest.approx(0.0)
    assert refusal["transport_ca_mol"] == pytest.approx(0.0)


def test_runner_cli_entry_point_writes_output_file(tmp_path):
    """``python -m simulator.runner`` must write the JSON document.

    Subprocess invocation guards the CLI surface that the goal text
    spec'd as the operator entry point.  Mirrors a real shell run and
    catches breakage in arg parsing / file writing that an in-process
    test would miss.
    """

    output = tmp_path / "smoke.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=2",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=cli-smoke",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"CLI exited non-zero (rc={result.returncode}): "
        f"stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    assert output.exists(), f"CLI did not write {output}"
    payload = json.loads(output.read_text())
    assert payload["status"] == "ok"
    assert payload["run_metadata"]["hours_completed"] == 2


def test_runner_cli_reports_known_refusal_on_stderr(tmp_path):
    output = tmp_path / "refused.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=1",
            '--runtime-campaign-overrides={"C0":{"o2_bubbler_kg_per_hr":-1}}',
            f"--output={output}",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    payload = json.loads(output.read_text())
    assert payload["status"] == "refused"
    # Engines and libraries may also write to stderr; the runner's own line is last.
    assert result.stderr.splitlines()[-1] == (
        f"refused: {payload['error_message'] or payload['reason']}"
    )


def test_runner_cli_rejects_zero_mass_with_named_failure(tmp_path):
    output = tmp_path / "zero-mass.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=2",
            "--mass-kg=0",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=cli-zero-mass",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert output.exists(), f"CLI did not write {output}"
    payload = json.loads(output.read_text())
    assert payload["status"] == "failed"
    assert payload["run_metadata"]["mass_kg"] == pytest.approx(0.0)
    assert "zero_input_basis_breach" in payload["error_message"]


def test_runner_cli_rejects_nan_mass_with_valid_json(tmp_path):
    output = tmp_path / "nan-mass.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=2",
            "--mass-kg=nan",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=cli-nan-mass",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    text = output.read_text()
    assert "NaN" not in text
    payload = json.loads(text)
    assert payload["status"] == "failed"
    assert payload["run_metadata"]["mass_kg"] is None
    assert "zero_input_basis_breach" in payload["error_message"]


def test_runner_cli_rejects_negative_hours_with_failure_envelope(tmp_path):
    output = tmp_path / "negative-hours.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=-1",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=cli-negative-hours",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    payload = json.loads(output.read_text())
    assert payload["status"] == "failed"
    assert payload["run_metadata"]["hours_requested"] == -1
    assert payload["run_metadata"]["hours_completed"] == 0
    assert "hours must be >= 0" in payload["error_message"]


def test_status_with_mass_balance_invariant_fails_breach_category() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=4.99e-12,
                mass_balance_error_category=ZERO_INPUT_BASIS_BREACH,
            ),
        ),
        per_hour=(),
    )

    status, reason, error_message = _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=True,
    )

    assert status == "failed"
    assert reason == ZERO_INPUT_BASIS_BREACH
    assert ZERO_INPUT_BASIS_BREACH in error_message


def test_status_with_mass_balance_invariant_valid_small_pct_unchanged() -> None:
    execution = SimpleNamespace(
        session=SimpleNamespace(_config=SimpleNamespace()),
        status="ok",
        reason="still-valid",
        error_message="",
        snapshots=(SimpleNamespace(mass_balance_error_pct=4.99e-12),),
        per_hour=(),
    )

    assert _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=True,
    ) == (
        "ok",
        "still-valid",
        "",
    )


@pytest.mark.parametrize("drift_kg", [0.02, -0.02])
def test_runner_strict_fails_nonempty_metal_projection_drift(drift_kg) -> None:
    execution = SimpleNamespace(
        session=SimpleNamespace(_config=SimpleNamespace()),
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={"Fe": drift_kg},
            ),
        ),
        per_hour=(),
    )

    status, reason, error_message = _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=True,
    )

    assert status == "failed"
    assert reason == "metal_projection_drift"
    assert "Fe" in error_message


def test_diagnostic_result_contract_preserves_metal_projection_drift() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="diagnostic-only",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={"Fe": 0.02},
            ),
        ),
        per_hour=(),
    )

    assert _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=False,
    ) == (
        "ok",
        "diagnostic-only",
        "",
    )


def test_runner_strict_fails_drift_from_earlier_tick() -> None:
    execution = SimpleNamespace(
        session=SimpleNamespace(_config=SimpleNamespace()),
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={"Na": 0.01},
            ),
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={},
            ),
        ),
        per_hour=(),
    )

    status, reason, _ = _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=True,
    )

    assert status == "failed"
    assert reason == "metal_projection_drift"


@pytest.mark.parametrize("strict_result_contract", [True, False])
def test_empty_metal_projection_drift_is_noop(strict_result_contract) -> None:
    execution = SimpleNamespace(
        session=SimpleNamespace(_config=SimpleNamespace()),
        status="partial",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={},
            ),
        ),
        per_hour=(),
    )

    assert _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=strict_result_contract,
    ) == ("partial", "", "")


def test_runner_strict_requires_session_config_for_drift_check() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(
                mass_balance_error_pct=0.0,
                metal_projection_drift_kg={"Fe": 0.02},
            ),
        ),
        per_hour=(),
    )

    with pytest.raises(RuntimeError, match="run execution session missing config"):
        _status_with_mass_balance_invariant(
            execution,
            strict_result_contract=True,
        )


def test_status_with_mass_balance_invariant_fails_earlier_numeric_breach() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(mass_balance_error_pct=6e-12),
            SimpleNamespace(mass_balance_error_pct=0.0),
        ),
        per_hour=(),
    )

    status, reason, error_message = _status_with_mass_balance_invariant(
        execution,
        strict_result_contract=True,
    )

    assert status == "failed"
    assert reason == "mass_balance_closure_breach"
    assert "6e-12%" in error_message


def test_status_with_mass_balance_invariant_refuses_mixed_missing_evidence() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="",
        error_message="",
        snapshots=(
            SimpleNamespace(mass_balance_error_pct=0.0),
            SimpleNamespace(mass_balance_error_pct=None),
        ),
        per_hour=(),
    )

    with pytest.raises(EngineBugAbort, match="key_missing_in_snapshot"):
        _status_with_mass_balance_invariant(execution, strict_result_contract=True)


def test_status_with_mass_balance_invariant_refuses_completed_run_without_evidence() -> None:
    execution = SimpleNamespace(
        status="ok",
        reason="",
        error_message="",
        snapshots=(),
        per_hour=(),
        simulator=SimpleNamespace(melt=SimpleNamespace(hour=1)),
    )

    with pytest.raises(EngineBugAbort, match="evidence_missing"):
        _status_with_mass_balance_invariant(execution, strict_result_contract=True)


# t-385 (2026-07-21): mass-balance class measured 992.8 s at -n0
# (compose-vapor-work/n0-loop t10); ceiling >= 1.2x headroom over
# measured n0 (family serialized on one gateway). xdist_group pins the MAGEMin full-run family to one gateway.
# Nightly (2026-08-02 CI tiering): operator/decision path (~251 s junit).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_a")
@pytest.mark.cpu_budget(1800)
def test_runner_records_operator_decision_in_shadow_trace():
    """When the simulator pauses for a decision mid-run, the runner
    auto-applies the recommendation and records an ``operator_decision``
    event in shadow_trace.

    Today's three scenarios do not auto-pause within the run windows
    chosen (12-24h), so we drive the decision path explicitly via a
    scenario that crosses C0 -> C2A/C2B fork: lunar_mare for a long
    enough horizon to enter the PATH_AB pause.

    Regression: locks in mode that decision auto-apply runs through
    ``decision.recommendation`` rather than picking ``options[0]``
    blindly, since the simulator's recommendation field carries the
    feedstock-specific routing.
    """

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        # Long enough to traverse C0 -> C0B -> C2 fork.  500h is well
        # past the C0 endpoint (temperature hold near 950 C on the default
        # ramp) so the decision pause is reached.
        hours=500,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "decision-fixture",
        },
    )
    payload = run.run()
    decisions = [
        event for event in payload["shadow_trace"]
        if event.get("event") == "operator_decision"
    ]
    assert decisions, (
        "long-horizon lunar_mare run did not pause for any operator decision; "
        "either campaign auto-transitions changed or pyrolysis routing was "
        "refactored without updating this regression test"
    )
    for record in decisions:
        # Auto-applied choice must equal recommendation when one is set.
        if record["recommendation"]:
            assert record["choice"] == record["recommendation"]


def test_runner_failure_envelope_for_unknown_feedstock(tmp_path):
    """A bogus feedstock returns a status=failed JSON document rather
    than crashing.

    Guards the CLI's promise of always emitting JSON: pipelines that
    diff status fields shouldn't need to special-case argparse errors.
    """

    output = tmp_path / "fail.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=this_feedstock_does_not_exist",
            "--campaign=C0",
            "--hours=1",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=fail-smoke",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert output.exists()
    payload = json.loads(output.read_text())
    assert payload["status"] == "failed"
    assert "unknown feedstock" in payload["error_message"].lower()
    assert RUN_METADATA_KEYS.issubset(payload["run_metadata"])
    assert payload["run_metadata"]["backend_status"] == "unavailable"
    assert payload["run_metadata"]["backend_authoritative"] is False
    assert payload["run_metadata"]["backend_real_active"] is False
    assert payload["run_metadata"]["runtime_status"] == "unavailable"
    assert payload["run_metadata"]["evidence_class"] == "internal-analytical"
    assert payload["run_metadata"]["certification_allowed"] is False
    assert set(payload["run_metadata"]["engines_used"]) == {
        "active",
        "requested",
        "registry",
    }
    # Autoreview r5 P2 (2026-05-27): the failed envelope MUST advertise
    # the SAME top-level shape as a successful run; downstream
    # consumers diffing the schema shouldn't have to special-case
    # failures. Pin to the happy-path TOP_LEVEL_KEYS set.
    assert set(payload) == TOP_LEVEL_KEYS, (
        f"failure envelope shape drift: extra={set(payload) - TOP_LEVEL_KEYS} "
        f"missing={TOP_LEVEL_KEYS - set(payload)}"
    )
    assert payload["shuttle_refusal_history"] == []
    assert payload["c7_product_report"] == {}
    assert payload["c7_refusal_diagnostic"] == {}
    assert set(payload["degraded_path_engagement"]) == DEGRADED_PATH_KEYS
    assert all(
        value == {"engaged": False, "total_count": 0, "by_hour": []}
        for value in payload["degraded_path_engagement"].values()
    )
    assert payload["melt_redox_gate_floor_fallback_engagement"] == {
        "engaged": False,
        "total_count": 0,
        "by_hour": [],
    }
    assert payload["pO2_enforcement_by_hour"] == []
    assert payload["per_hour_summary"] == []
    assert payload["shadow_trace"] == []


def test_runner_envelopes_poisoned_hour_error_loudly(monkeypatch):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C5",
        hours=1,
        c5_enabled=True,
        mre_target_species="CaO",
        mre_max_voltage_V=2.5,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "poisoned-hour-smoke",
        },
    )
    session = run._start_session()
    sim = session.simulator
    sim.melt.temperature_C = 1600.0
    sim.melt.target_temperature_C = 1600.0
    curve_calls = 0
    from simulator.engine_binding_admission import write_gate_curve_memo_record

    def fail_to_floor_then_recover():
        nonlocal curve_calls
        curve_calls += 1
        if curve_calls == 1:
            raise ProviderUnavailableError("runner poison authority probe")
        curve = {
            "source": "test_recovered_real_curve",
            "solidus_T_C": 1000.0,
            "liquidus_T_C": 1700.0,
            "path": ((1000.0, 0.0), (1700.0, 1.0)),
        }
        return write_gate_curve_memo_record(sim, curve)

    monkeypatch.setattr(
        sim,
        "_freeze_gate_curve_record",
        fail_to_floor_then_recover,
    )
    monkeypatch.setattr(sim, "_update_temperature", lambda: None)
    monkeypatch.setattr(sim, "_apply_oxygen_reservoir_exchange", lambda: None)
    monkeypatch.setattr(
        sim,
        "_get_equilibrium",
        lambda: (_ for _ in ()).throw(RuntimeError("post-MRE runner abort")),
    )
    sim._establish_melt_redox_gate_authority_for_current_hour()
    sim._apply_fe_redox_respeciation()

    original_step = sim.step
    observed_errors = []

    def record_step_error():
        try:
            return original_step()
        except Exception as exc:
            observed_errors.append(exc)
            raise

    monkeypatch.setattr(sim, "step", record_step_error)

    payload = run._run_session(session)

    assert len(observed_errors) == 1
    assert type(observed_errors[0]) is RuntimeError
    assert payload["status"] == "failed"
    assert payload["reason"] == "poisoned_hour"
    assert "RuntimeError: post-MRE runner abort" in payload["error_message"]
    assert "simulator hour 0 is poisoned" in payload["error_message"]
    assert sim._poisoned_hour is not None
    assert (
        f"{sim._poisoned_hour.committed_transition_count} ledger transition(s) committed"
        in payload["error_message"]
    )
    assert "fresh simulator or reload the batch" in payload["error_message"]
    assert payload["run_metadata"]["hours_completed"] == 0
    assert payload["per_hour_summary"] == []

    with pytest.raises(PoisonedHourError) as replay_error:
        session.advance()

    assert type(replay_error.value) is PoisonedHourError
    assert len(observed_errors) == 2
    assert observed_errors[-1] is replay_error.value


@pytest.fixture
def successful_short_run_for_reporting_failure():
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "reporting-failure-smoke",
        },
    )
    session = run._start_session()
    run._apply_lab_area_bridge(session.simulator, run._lab_area_bridge())
    run._apply_sio_pre_run_controls(session.simulator)
    execution = RunExecutor().execute_session(session, hours=1)

    assert execution.status not in {"failed", "refused"}
    return run, execution


def _build_completed_report_without_propagated_lookup_error(builder):
    try:
        return builder()
    except LookupError as exc:
        pytest.fail(f"completed-run reporting exception propagated: {exc}")


@pytest.mark.parametrize(
    ("target", "report_key", "section"),
    [
        (
            "reduced_real_cache",
            "reduced_real_cache",
            "run_metadata.reduced_real_cache",
        ),
        (
            "_alpha_authority_status_by_species_engaged",
            "alpha_authority_status_by_species",
            "run_metadata.alpha_authority_status_by_species",
        ),
        (
            "_last_c3_na_hold_adjustment",
            "c3_na_hold_adjustment",
            "run_metadata.c3_na_hold_adjustment",
        ),
    ],
    ids=("reduced-real-cache", "alpha-authority-status", "c3-na-hold-adjustment"),
)
def test_runner_completed_run_records_serialization_failure(
    target,
    report_key,
    section,
    successful_short_run_for_reporting_failure,
    monkeypatch,
):
    class SerializationPoison(dict):
        def items(self):
            raise LookupError("report serialization unavailable")

    run, execution = successful_short_run_for_reporting_failure
    poisoned_value = SerializationPoison({"marker": True})
    if target == "reduced_real_cache":
        execution = replace(execution, reduced_real_cache=poisoned_value)
    else:
        monkeypatch.setattr(
            execution.simulator,
            target,
            {"poison": poisoned_value},
            raising=False,
        )

    payload = _build_completed_report_without_propagated_lookup_error(
        lambda: run._build_output(execution)
    )

    assert payload["status"] == execution.status
    assert payload["run_metadata"][report_key] == {
        "status": "unavailable",
        "section": section,
        "exception_type": "LookupError",
        "reason": "report serialization unavailable",
    }


def test_runner_completed_run_records_alkali_credit_failure(
    successful_short_run_for_reporting_failure,
    monkeypatch,
):
    run, execution = successful_short_run_for_reporting_failure

    def raise_alkali_credit():
        raise LookupError("alkali credit unavailable")

    monkeypatch.setattr(
        execution.simulator,
        "_c3_alkali_credit_outstanding_kg_by_species",
        raise_alkali_credit,
    )

    payload = _build_completed_report_without_propagated_lookup_error(
        lambda: run._build_output(execution)
    )

    assert payload["status"] == execution.status
    assert payload["run_metadata"][
        "c3_alkali_credit_outstanding_kg_by_species"
    ] == {
        "status": "unavailable",
        "section": "run_metadata.c3_alkali_credit_outstanding_kg_by_species",
        "exception_type": "LookupError",
        "reason": "alkali credit unavailable",
    }


def test_sio_yield_report_records_silica_fume_stage_failure(monkeypatch):
    def raise_silica_fume(_sim):
        raise LookupError("silica fume stage unavailable")

    monkeypatch.setattr(
        "simulator.runner._stage_silica_fume_kg",
        raise_silica_fume,
    )

    report = _build_completed_report_without_propagated_lookup_error(
        lambda: build_sio_yield_report(
            feedstock_id="lunar_mare_low_ti",
            hours=1,
            allow_unmeasured_alpha_fallback=True,
        )
    )

    assert report["sio_to_silica_fume_kg"] == {
        "status": "unavailable",
        "section": "sio_yield_report.sio_to_silica_fume_kg",
        "exception_type": "LookupError",
        "reason": "silica fume stage unavailable",
    }


def test_runner_preserves_primary_failure_when_poison_enrichment_fails(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    class RaisingPoisonSim:
        @property
        def _poisoned_hour(self):
            raise LookupError("poison metadata unavailable")

    class HostileSession:
        simulator = RaisingPoisonSim()

        def _set_result_document(self, document):
            self.document = document

    session = HostileSession()

    def fail_drive_session(*_args, **_kwargs):
        raise RuntimeError("primary abort")

    monkeypatch.setattr(
        "simulator.run_executor.drive_session",
        fail_drive_session,
    )

    payload = run._run_session(session)

    assert set(payload) == TOP_LEVEL_KEYS
    assert payload["schema_version"] == RUNNER_SCHEMA_VERSION
    assert payload["status"] == "failed"
    assert payload["reason"] == ""
    assert payload["error_message"].splitlines() == [
        "backend failure: RuntimeError: primary abort",
        (
            "envelope detail unavailable: AttributeError: "
            "'RaisingPoisonSim' object has no attribute 'record'"
        ),
        (
            "yield disposition unavailable: AttributeError: "
            "'RaisingPoisonSim' object has no attribute 'atom_ledger'"
        ),
    ]
    assert payload["per_hour_summary"] == []
    assert payload["shadow_trace"] == []


def test_runner_failure_preserves_primary_when_yield_disposition_raises(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    execution = SimpleNamespace(
        status="failed",
        reason="primary_failure",
        error_message="primary execution failure",
        envelope_detail_unavailable="",
        per_hour=(),
        shadow_trace=(),
        simulator=SimpleNamespace(atom_ledger=AtomLedger()),
        refusal_diagnostic={},
        backend_status="unavailable",
        backend_authoritative=False,
        reduced_real_cache={},
        campaigns_elapsed=0.0,
    )

    def raise_disposition(*_args, **_kwargs):
        raise OriginUnresolvedError("secondary disposition failure")

    monkeypatch.setattr(
        "simulator.runner.build_yield_disposition",
        raise_disposition,
    )
    monkeypatch.setattr(
        run,
        "_build_output_detail",
        lambda _execution: raise_disposition(),
    )

    payload = run._build_output(execution)

    assert payload["status"] == "failed"
    assert payload["reason"] == "primary_failure"
    completed_hours = payload["run_metadata"]["hours_completed"]
    assert completed_hours["status"] == "unavailable"
    assert completed_hours["section"] == "run_metadata.hours_completed"
    assert completed_hours["exception_type"] == "AttributeError"
    assert "melt" in completed_hours["reason"]
    assert payload["yield_disposition"] == {
        "status": "unavailable",
        "section": "yield_disposition",
        "exception_type": "OriginUnresolvedError",
        "reason": "secondary disposition failure",
    }
    assert "primary execution failure" in payload["error_message"]
    assert payload["error_message"].splitlines()[-1] == (
        "yield disposition unavailable: OriginUnresolvedError: "
        "secondary disposition failure"
    )


def test_runner_failure_records_unavailable_engine_lookup():
    class RaisingRegistryKernel:
        @property
        def registry(self):
            raise AttributeError("engine registry unavailable")

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    execution = SimpleNamespace(
        status="failed",
        reason="primary_failure",
        error_message="primary execution failure",
        envelope_detail_unavailable="",
        per_hour=(),
        shadow_trace=(),
        simulator=SimpleNamespace(
            atom_ledger=AtomLedger(),
            _chem_kernel=RaisingRegistryKernel(),
        ),
        refusal_diagnostic={},
        backend_status="unavailable",
        backend_authoritative=False,
        reduced_real_cache={},
        campaigns_elapsed=0.0,
    )

    payload = run._minimal_failure_output(execution)

    assert payload["status"] == "failed"
    assert payload["reason"] == "primary_failure"
    assert payload["error_message"].startswith("primary execution failure")
    assert payload["run_metadata"]["engines_used"] == {
        "status": "unavailable",
        "section": "run_metadata.engines_used",
        "exception_type": "AttributeError",
        "reason": "engine registry unavailable",
    }


def test_engines_used_treats_kernel_without_registry_as_empty() -> None:
    class KernelWithoutRegistry:
        pass

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )

    engines_used = run._engines_used(
        SimpleNamespace(_chem_kernel=KernelWithoutRegistry())
    )

    assert engines_used == {
        "active": {},
        "requested": {},
        "registry": {},
    }


def test_runner_failure_preserves_primary_when_yield_disposition_serialization_raises(
    monkeypatch,
):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )
    execution = SimpleNamespace(
        status="failed",
        reason="primary_failure",
        error_message="primary execution failure",
        envelope_detail_unavailable="",
        per_hour=(),
        shadow_trace=(),
        simulator=SimpleNamespace(atom_ledger=AtomLedger()),
        refusal_diagnostic={},
        backend_status="unavailable",
        backend_authoritative=False,
        reduced_real_cache={},
        campaigns_elapsed=0.0,
    )

    class SerializationPoison(dict):
        def items(self):
            raise LookupError("disposition serialization unavailable")

    monkeypatch.setattr(
        "simulator.runner.build_yield_disposition",
        lambda *_args, **_kwargs: SerializationPoison(),
    )

    payload = run._minimal_failure_output(execution)

    assert payload["status"] == "failed"
    assert payload["reason"] == "primary_failure"
    assert payload["yield_disposition"] == {
        "status": "unavailable",
        "section": "yield_disposition",
        "exception_type": "LookupError",
        "reason": "disposition serialization unavailable",
    }
    assert payload["error_message"].splitlines() == [
        "primary execution failure",
        (
            "yield disposition unavailable: LookupError: "
            "disposition serialization unavailable"
        ),
    ]


def test_runner_failure_preserves_primary_when_atom_ledger_lookup_raises() -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
    )

    class RaisingLedgerSim:
        @property
        def atom_ledger(self):
            raise LookupError("ledger unavailable")

    execution = SimpleNamespace(
        status="failed",
        reason="primary_failure",
        error_message="primary execution failure",
        envelope_detail_unavailable=(
            "envelope detail unavailable: RuntimeError: primary detail failure"
        ),
        per_hour=(),
        shadow_trace=(),
        simulator=RaisingLedgerSim(),
        refusal_diagnostic={},
        backend_status="unavailable",
        backend_authoritative=False,
        reduced_real_cache={},
        campaigns_elapsed=0.0,
    )

    payload = run._build_output(execution)

    assert payload["status"] == "failed"
    assert payload["reason"] == "primary_failure"
    assert payload["yield_disposition"] == {
        "status": "unavailable",
        "section": "yield_disposition",
        "exception_type": "LookupError",
        "reason": "ledger unavailable",
    }
    assert payload["final_state"] == {
        "status": "unavailable",
        "section": "final_state",
        "exception_type": "LookupError",
        "reason": "ledger unavailable",
    }
    assert payload["final"] == {
        "status": "unavailable",
        "section": "final",
        "exception_type": "LookupError",
        "reason": "upstream section final_state unavailable: ledger unavailable",
    }
    assert payload["error_message"].splitlines() == [
        "primary execution failure",
        "envelope detail unavailable: RuntimeError: primary detail failure",
        "yield disposition unavailable: LookupError: ledger unavailable",
    ]


def test_runner_detail_fallback_preserves_refused_status_and_live_rows(monkeypatch):
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        run_metadata_overrides={
            "started_at_utc": "2026-05-15T00:00:00Z",
            "kernel_commit_sha": "refused-detail-fallback",
        },
    )
    execution = SimpleNamespace(
        status="refused",
        reason="knudsen_outside_viscous_flow",
        error_message="knudsen_outside_viscous_flow",
        envelope_detail_unavailable="",
        per_hour=(
            {
                "hour": 0,
                "pO2_enforcement": {
                    "hour": 0,
                    "setpoint_mbar": 1.0,
                    "achieved_mbar": 1.0,
                    "limited_by_total_pressure": False,
                    "status": "ok",
                },
            },
        ),
        shadow_trace=({"event": "operator_decision"},),
        simulator=SimpleNamespace(
            melt=SimpleNamespace(hour=1),
            _shuttle_refusal_history=(
                {
                    "reaction_family": "C3_K",
                    "hour": 0,
                    "temperature_C": 1150.0,
                },
            ),
            _degraded_path_engagement_summary=lambda: {
                "capture_budget_regularizer": {
                    "total_count": 1,
                    "by_hour": [{"hour": 0, "count": 1}],
                },
            },
            _melt_redox_liquidus_gate_fallback_summary=lambda: {
                "engaged": True,
                "total_count": 1,
                "recent_hourly": [{"hour": 0, "count": 1}],
            },
        ),
        refusal_diagnostic={
            "status": "refused",
            "reason": "knudsen_outside_viscous_flow",
        },
        backend_status="ok",
        backend_authoritative=True,
        reduced_real_cache={},
    )

    def raise_detail(_execution):
        raise RuntimeError("detail assembly exploded")

    monkeypatch.setattr(run, "_build_output_detail", raise_detail)

    payload = run._build_output(execution)

    assert payload["status"] == "refused"
    assert payload["reason"] == "knudsen_outside_viscous_flow"
    assert payload["run_metadata"]["hours_completed"] == 1
    assert payload["run_metadata"]["knudsen_regime_diagnostic"] == {
        "status": "refused",
        "reason": "knudsen_outside_viscous_flow",
    }
    assert payload["shuttle_refusal_history"] == [
        {
            "reaction_family": "C3_K",
            "hour": 0,
            "temperature_C": 1150.0,
        },
    ]
    assert payload["degraded_path_engagement"]["capture_budget_regularizer"] == {
        "engaged": True,
        "total_count": 1,
        "by_hour": [{"hour": 0, "count": 1}],
    }
    assert payload["melt_redox_gate_floor_fallback_engagement"] == {
        "engaged": True,
        "total_count": 1,
        "by_hour": [{"hour": 0, "count": 1}],
    }
    assert payload["per_hour_summary"] == list(execution.per_hour)
    assert payload["pO2_enforcement_by_hour"] == [
        execution.per_hour[0]["pO2_enforcement"]
    ]
    assert payload["shadow_trace"] == list(execution.shadow_trace)
    assert "envelope detail unavailable" in payload["error_message"]


def test_runner_engines_yaml_optional_load(tmp_path):
    """``--engines=path.yaml`` is optional forward-compat for Goal #19.

    The runner accepts the flag, propagates the requested mapping into
    ``run_metadata.engines_used.requested`` verbatim, and leaves the
    simulator's actual provider wiring untouched (Goal #19 owns the
    wiring change).
    """

    engines_yaml = tmp_path / "engines.yaml"
    engines_yaml.write_text(
        "engines:\n"
        "  vapor_pressure: vaporock_v1\n"
        "  silicate_liquidus: alphamelts_v1\n"
    )
    output = tmp_path / "engines.json"
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "simulator.runner",
            "--feedstock=lunar_mare_low_ti",
            "--campaign=C0",
            "--hours=1",
            f"--engines={engines_yaml}",
            f"--output={output}",
            "--started-at-utc=2026-05-15T00:00:00Z",
            "--kernel-commit-sha=engines-smoke",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    payload = json.loads(output.read_text())
    requested = payload["run_metadata"]["engines_used"]["requested"]
    assert requested == {
        "vapor_pressure": "vaporock_v1",
        "silicate_liquidus": "alphamelts_v1",
    }


@pytest.mark.xdist_group("magemin_fullrun_a")
def test_per_hour_summary_includes_pressure_and_mass_balance(
    lunar_c0_scenario_result,
):
    """Regression: each per-hour entry must include the four numeric
    fields the goal text specified.

    Exists because reviewer flagged risk of dropping ``P_total_bar`` /
    ``pO2_bar`` once the metals dict became the primary readout.  The
    full PER_HOUR_KEYS check above already covers shape, but this one
    asserts the values are populated as floats so a "key present,
    value None" regression is caught.
    """

    assert _LUNAR_C0_RESULT_BUILD_COUNT == 1
    payload = lunar_c0_scenario_result
    for entry in payload["per_hour_summary"]:
        assert isinstance(entry["T_C"], (int, float))
        assert isinstance(entry["P_total_bar"], (int, float))
        assert isinstance(entry["pO2_bar"], (int, float))
        assert isinstance(entry["mass_balance_pct"], (int, float))
        assert isinstance(entry["O2_yield_kg_cumulative"], (int, float))
        assert isinstance(
            entry["O2_source_side_potential_kg_cumulative"], (int, float)
        )
        assert (
            entry["O2_source_side_potential_kg_cumulative"]
            == entry["O2_yield_kg_cumulative"]
        )
        assert entry["O2_metric_label"] == (
            "source-side O2 potential (emitted; not recovered)"
        )


def test_hourly_metadata_keeps_alpha_only_fe_extrapolation() -> None:
    train = CondensationTrain.create_default()
    model = CondensationModel(train, wall_temperature_C=1426.85)
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        stage_area_m2_by_stage={
            str(stage.stage_number): 1.0 for stage in train.stages
        },
        campaign_name="C0",
    )
    route = model.route(
        EvaporationFlux(species_kg_hr={"Fe": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1700.0),
    )
    assert route.wall_deposit_by_species["Fe"] > 0.0
    assert not any(
        model.last_sticking_alpha_provenance_notice.get(key)
        for key in (
            "wall_saturation_pressure_extrapolations_by_species",
            "wall_saturation_pressure_refusals_by_species",
            "evaporation_transport_notices_by_species",
        )
    )

    snapshot = HourSnapshot(hour=1, campaign=CampaignPhase.C0)
    snapshot.temperature_C = 1700.0
    snapshot.overhead.pressure_mbar = 10.0
    snapshot.wall_deposit_by_segment_species_delta = {
        (segment, species): kg
        for segment, by_species in route.wall_deposit_by_segment_species.items()
        for species, kg in by_species.items()
    }
    sim = SimpleNamespace(
        product_ledger=lambda: {},
        campaign_mgr=SimpleNamespace(last_pO2_enforcement=None),
        record=SimpleNamespace(snapshots=(snapshot,)),
        condensation_model=model,
        _last_vapour_batch_report={
            "n_requested": 1,
            "n_flux_active": 1,
            "n_refused": 0,
            "solve_bundle_ids": [],
            "channels_by_species": {},
            "metadata": {},
        },
    )
    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )

    authority = summary["vapour_batch_summary"]["metadata"][
        "wall_deposit_sticking_authority"
    ]
    alpha = authority["alpha_s_provenance_by_species"]["Fe"][
        "stage_0_to_stage_1"
    ]
    assert alpha["alpha_s_valid_range_K"] == [1443.0, 1633.0]
    assert alpha["alpha_s_temperature_above_valid_range"] is True
    assert alpha["alpha_s_extrapolation_method"] == "bounded_arrhenius"
    assert alpha["output_status"] == "status_bearing"
    assert authority["authoritative_for_deposit_mass"] is False


def test_session_per_hour_summary_event_uses_runner_builder():
    """Regression: ``SimSession`` emits the SocketIO
    ``per_hour_summary`` source value by calling
    :func:`simulator.runner.build_per_hour_summary`, NOT a parallel
    implementation.

    Goal #18 acceptance criterion #4: "The SocketIO stream emits
    per_hour_summary frames as the run progresses; final JSON matches
    the runner output exactly."  A future patch that adds a web-side
    per-hour builder would silently let the web shape drift from the
    CLI shape; this regression test locks the import in place.

    The test reads the source rather than instantiating the SocketIO
    transport so it stays runnable without a real socketio loop.
    """

    session_core = (
        Path(__file__).resolve().parent.parent
        / "simulator"
        / "session.py"
    )
    source = session_core.read_text()
    assert "def _build_per_hour_summary" in source, (
        "SimSession must own the per-hour summary handoff so web/events.py "
        "can stay a thin SocketIO adapter."
    )
    assert "from simulator.runner import build_per_hour_summary" in source, (
        "simulator/session.py must import build_per_hour_summary from the "
        "runner module so the SocketIO stream cannot drift from the CLI "
        "runner schema (goal #18)."
    )
    assert "return build_per_hour_summary(sim, snapshot)" in source, (
        "SimSession must call build_per_hour_summary inside its StepResult "
        "builder; bypassing it lets a refactor open a per-hour shape gap."
    )


@pytest.mark.xdist_group("magemin_fullrun_a")
def test_runner_final_state_is_mol_keyed_not_kg(lunar_c0_scenario_result):
    """Regression: ``final_state`` reports moles, not kilograms.

    AGENTS.md invariant #1 names the AtomLedger as mol-native -- kg
    numbers are external projections only.  The runner deliberately
    emits the mol view so downstream consumers can convert via the
    species registry rather than depend on the runner's choice of
    mass units.

    Catches: a refactor that "helpfully" calls ``kg_by_account``
    instead of ``mol_by_account`` to make the JSON more
    human-readable.  Validates the numbers are mol-magnitude by
    spot-checking SiO2 in process.cleaned_melt: a 1000 kg
    lunar mare batch has ~445 kg SiO2 = ~7.4 kmol = 7400 mol, NOT
    7400000 (which would be grams) and NOT 445 (which would be kg).
    """

    assert _LUNAR_C0_RESULT_BUILD_COUNT == 1
    payload = lunar_c0_scenario_result
    cleaned_melt = payload["final_state"].get("process.cleaned_melt", {})
    sio2_mol = cleaned_melt.get("SiO2")
    assert sio2_mol is not None, (
        "process.cleaned_melt should contain SiO2 after a lunar_mare run"
    )
    # 445 kg SiO2 / (60 g/mol / 1000) = ~7400 mol; the C0 ramp evaporates
    # only a sliver, so the post-24h figure stays in the 7000-7500 mol
    # band.  A kg-coded value would be ~445; a grams-coded value would
    # be ~445000.
    assert 5000 < sio2_mol < 9000, (
        f"final_state SiO2 in process.cleaned_melt = {sio2_mol}; "
        "expected ~7400 mol.  If this number looks like ~445 the runner "
        "regressed to kg-keyed output; if ~445000 the unit is grams."
    )


def test_runner_does_not_apply_ledger_transitions_directly():
    """Mutation purity guard: the runner module is read-only against
    the ``AtomLedger``.

    AGENTS.md invariant #1 says only kernel / melt_backend /
    accounting code may apply ledger transitions.  The runner is a
    NEW module under simulator/ that orchestrates the simulator from
    above; it must NOT introduce a new write path.

    Regression: catches a refactor that "helpfully" calls
    ``atom_ledger.apply`` / ``debit`` / ``credit`` / ``load_external``
    directly to assemble the final_state document.
    """

    # t-421: runner.py became the runner package __init__ (review catch:
    # this guard reads the SOURCE file, so the path must follow the move).
    runner_py = (
        Path(__file__).resolve().parent.parent
        / "simulator" / "runner" / "__init__.py"
    )
    source = runner_py.read_text()
    forbidden_writes = (
        "atom_ledger.apply(",
        "atom_ledger.debit(",
        "atom_ledger.credit(",
        "atom_ledger.load_external(",
        "atom_ledger.move(",
        "atom_ledger.record(",
        "atom_ledger.transfer(",
        "commit_batch(",
    )
    for pattern in forbidden_writes:
        assert pattern not in source, (
            f"simulator/runner.py contains forbidden ledger-mutation "
            f"call {pattern!r}; only the kernel / melt_backend / "
            f"accounting code may write to the ledger."
        )


def test_conditional_per_hour_observables_are_whitelisted() -> None:
    """Every conditionally-emitted per-hour observable key must live in
    PER_HOUR_OPTIONAL_KEYS, else the per_hour_summary issubset gate flags a
    legitimate staged/diagnostic row as key drift.

    Regression guard for BUG-032 (``evap_plane_selectivity``) and its
    same-class siblings ``mre_uncertified_yield`` / ``fe_redox_split``: the
    runner already emits these keys, but only on runs where the backing
    HourSnapshot field is populated -- a path the smoke SCENARIOS happen not
    to exercise -- so the missing whitelist entries were latent. This test
    drives the emit helpers directly with populated inputs so the contract is
    actively verified, not merely tolerated.
    """

    from types import SimpleNamespace

    from simulator.runner import (
        _evap_plane_selectivity_observables,
        _fe_redox_split_observables,
        _mre_ellingham_ladder_diagnostic_observables,
        _mre_uncertified_yield_observables,
    )

    snapshot = SimpleNamespace(
        evap_plane_selectivity={
            "target_species": ["Na", "K"],
            "per_species_fraction": {"Na": 0.6, "K": 0.3},
            "total_flux_kg_hr": 1.0,
            "target_flux_kg_hr": 0.9,
            "target_selectivity": 0.9,
        },
        mre_uncertified_yield={"Al": 1.23},
        mre_ellingham_ladder_diagnostic={"schema": "c5_ellingham_ladder_diagnostic_v1"},
        fe_redox_split={
            "fO2_log": -8.0,
            "ferric_frac": 0.2,
            "valid": True,
            "native_fe_saturation_event": {
                "native_fe_event": "deferred_not_liquid_for_redox",
                "native_fe_event_status": "deferred",
            },
        },
    )

    # The native-Fe saturation event is a Mapping and must serialize as a
    # nested JSON object, not a Python repr string (codex M2-FOLD-CLOSE:
    # the observables helper stringified every non-partition key).
    fe_split_export = _fe_redox_split_observables(snapshot)["fe_redox_split"]
    assert fe_split_export["native_fe_saturation_event"] == {
        "native_fe_event": "deferred_not_liquid_for_redox",
        "native_fe_event_status": "deferred",
    }

    emitted: set[str] = set()
    emitted |= set(_evap_plane_selectivity_observables(snapshot))
    emitted |= set(_mre_uncertified_yield_observables(snapshot))
    emitted |= set(_mre_ellingham_ladder_diagnostic_observables(snapshot))
    emitted |= set(_fe_redox_split_observables(snapshot))

    # All four helper-backed observables must emit given non-empty inputs
    # (guards against the helpers silently short-circuiting and making this test
    # a no-op).
    assert emitted == {
        "evap_plane_selectivity",
        "mre_uncertified_yield",
        "mre_ellingham_ladder_diagnostic",
        "fe_redox_split",
    }
    # The contract under test: every emitted conditional key is whitelisted as
    # optional, and none collides with a required key.
    assert emitted.issubset(PER_HOUR_OPTIONAL_KEYS)
    assert emitted.isdisjoint(PER_HOUR_KEYS)

    # mass_balance_error_category is the same conditional-key class but is
    # added inline by build_per_hour_summary (when the snapshot carries a
    # non-empty category string), not via a standalone emit helper, so it is
    # asserted as a whitelist member rather than driven through a helper.
    assert "mass_balance_error_category" in PER_HOUR_OPTIONAL_KEYS
    assert "mass_balance_error_category" not in PER_HOUR_KEYS

    # reduced_real_cache_state is added downstream of build_per_hour_summary by
    # simulator/run_executor.py (when sim._last_reduced_real_cache_state is not
    # None) and serialized into per_hour_summary via runner.py; same conditional
    # class, so it is asserted as a whitelist member rather than helper-driven.
    assert "reduced_real_cache_state" in PER_HOUR_OPTIONAL_KEYS
    assert "reduced_real_cache_state" not in PER_HOUR_KEYS

    # law_disclosures is stamped by SimSession.advance when the run registry
    # is non-empty. It is optional per-hour metadata, not a top-level key.
    assert "law_disclosures" in PER_HOUR_OPTIONAL_KEYS
    assert "law_disclosures" not in PER_HOUR_KEYS
    assert "law_disclosures" not in TOP_LEVEL_KEYS


@pytest.mark.parametrize(
    "backend_name", ("alphamelts", "thermoengine", "internal-analytical"),
)
def test_runner_provenance_flags_diagnostic_freeze_gate_authority(
    backend_name: str,
) -> None:
    """The declared gate is independent of the diagnostic melt backend."""

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=0,
    )
    session = run._start_session()
    sim = session.simulator
    sim.backend = SimpleNamespace(backend_name=backend_name)
    sim._register_freeze_gate_liquid_fraction_providers()

    payload = run._run_session(session)
    run_metadata = payload["run_metadata"]
    engines_used = run_metadata["engines_used"]
    assert "notices" not in engines_used

    assert run_metadata["liquid_fraction_provider"] == "magemin"
    assert sim._chem_registry.authoritative_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    ) is None
    profile = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    ).capability_profile()
    assert profile.provider_id == "magemin-shadow"
    assert not profile.may_emit_ledger_transition(ChemistryIntent.GATE_LIQUID_FRACTION)
    assert "diagnostic_gate_authority_notice" not in run_metadata
    report = payload["product_classification"]
    assert "diagnostic_gate_authority_notice" not in report
    assert "Diagnostic freeze-gate authority" not in report["markdown"]
