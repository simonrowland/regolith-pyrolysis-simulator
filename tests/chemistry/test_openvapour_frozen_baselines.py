"""Value-identical observations for the two openvapour extraction paths."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from simulator.melt_backend.base import InternalAnalyticalBackend
from tests.chemistry.conftest import _build_sim
from tests.fixtures.openvapour.generate import (
    FEEDSTOCKS,
    FIXTURE_PATH,
    TEMPERATURE_CASES_K,
    collect_baselines,
)


_NON_UNIT_EXPONENT_ROW_IDS = {
    "Al2",
    "Al2O",
    "Al2O2",
    "Al2O3_gas",
    "Ca2",
    "Mg2",
    "P4",
    "P4O6",
    "P4O10",
    "PO",
    "PO2",
    "Si2",
    "Si3",
}
_P2O5_CARRIER_ROW_IDS = {"P4", "P4O6", "P4O10", "PO", "PO2"}
_PRESSURE_FIELDS = {
    "pressure_pa",
    "pressures_pa",
    "computed_pressure_pa",
    "reporting_threshold_pa",
}


def _assert_frozen(actual: Any, expected: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        assert set(actual) == set(expected), path
        for key in expected:
            _assert_frozen(actual[key], expected[key], path + (str(key),))
        return
    if isinstance(expected, list):
        assert isinstance(actual, list), path
        assert len(actual) == len(expected), path
        for index, (actual_item, expected_item) in enumerate(zip(actual, expected)):
            _assert_frozen(actual_item, expected_item, path + (str(index),))
        return
    if isinstance(expected, (int, float)) and not isinstance(expected, bool):
        assert isinstance(actual, (int, float)) and not isinstance(actual, bool), path
        absolute_tolerance = 1e-30 if any(
            part.lower() in _PRESSURE_FIELDS for part in path
        ) else 1e-15
        assert math.isclose(
            float(actual),
            float(expected),
            rel_tol=1e-12,
            abs_tol=absolute_tolerance,
        ), (path, actual, expected)
        return
    assert actual == expected, (path, actual, expected)


@pytest.fixture(scope="module")
def frozen_observations() -> tuple[dict[str, Any], dict[str, Any]]:
    if not FIXTURE_PATH.is_file():
        pytest.fail(
            "openvapour fixture is not present; run "
            "python3 tests/fixtures/openvapour/generate.py --check-reproducibility "
            "on the Studio, then commit baseline.json"
        )
    expected = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return expected, collect_baselines()


def test_fallback_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    _assert_frozen(actual["green_sha"], expected["green_sha"])
    assert set(expected["fallback_cases"]) == set(actual["fallback_cases"])
    _assert_frozen(actual["fallback_cases"], expected["fallback_cases"])


def test_provider_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    assert set(expected["provider_cases"]) == set(actual["provider_cases"])
    _assert_frozen(actual["provider_cases"], expected["provider_cases"])


def test_high_temperature_activity_selection_is_captured_per_path(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    case_id = "lunar_mare_low_ti|hot_pass_low"
    fallback = actual["fallback_cases"][case_id]
    selections = {
        "furnace_default": fallback["fallback"]["high_t_melt_activity"],
        "simulator_refresh": fallback["refresh_diagnostic"]["high_t_melt_activity"],
        "provider_dispatch": actual["provider_cases"][case_id]["result"][
            "high_t_melt_activity"
        ],
    }
    assert isinstance(selections["provider_dispatch"], dict)
    _assert_frozen(
        selections,
        {
            "furnace_default": expected["fallback_cases"][case_id]["fallback"][
                "high_t_melt_activity"
            ],
            "simulator_refresh": expected["fallback_cases"][case_id][
                "refresh_diagnostic"
            ]["high_t_melt_activity"],
            "provider_dispatch": expected["provider_cases"][case_id]["result"][
                "high_t_melt_activity"
            ],
        },
    )


def test_repeated_large_diagnostic_records_are_pinned_once(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    actual_table = actual.get("deduplicated_diagnostics", {})
    expected_table = expected.get("deduplicated_diagnostics", {})
    assert set(actual_table) == set(expected_table)
    _assert_frozen(
        actual_table,
        expected_table,
    )

    def references(value: Any):
        if isinstance(value, dict):
            if set(value) == {"sha256_ref"}:
                yield value["sha256_ref"]
            for item in value.values():
                yield from references(item)
        elif isinstance(value, list):
            for item in value:
                yield from references(item)

    table = actual_table
    assert all(digest in table for digest in references(actual))


def test_battery_point_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    assert set(expected["battery_cases"]) == set(actual["battery_cases"])
    assert all(
        "outcome" not in case["result"] and case["result"]["status"] == "ok"
        for case in actual["battery_cases"].values()
    )
    for case in actual["battery_cases"].values():
        dispatch = case["result"]["vapor_pressure_dispatch"]
        if case["input"]["temperature_K"] == 300.0:
            assert dispatch == {"count": 0, "outcome": "typed:dispatch_not_reached"}
        else:
            assert dispatch["count"] > 0
            assert dispatch["outcome"] == "dispatched"
    _assert_frozen(actual["battery_cases"], expected["battery_cases"])


def test_cleaned_melt_ag_refusal_is_a_separate_typed_observation(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    observation = actual["battery_cleaned_melt_ag_refusal"]
    assert observation["label"] == (
        "cleaned-melt inventory with trace Ag refused by the battery adapter"
    )
    assert observation["composition_kg"]["Ag"] > 0.0
    assert observation["result"]["outcome"].startswith(
        "exception:_InternalAnalyticalInputRefusal:"
    )
    assert "Ag" in observation["result"]["outcome"]
    _assert_frozen(observation, expected["battery_cleaned_melt_ag_refusal"])


def test_battery_split_oxygen_records_commanded_po2_collapse(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    case_id = actual["inputs"]["split_oxygen_case_id"]
    case = actual["battery_cases"][case_id]
    input_record = case["input"]
    observed = case["result"]["oxygen_channel_observation"]
    assert input_record["intrinsic_fO2_log"] == -12.0
    assert input_record["transport_pO2_bar"] == 1e-6
    assert observed["requested_intrinsic_fO2_log"] == -12.0
    assert observed["requested_transport_pO2_bar"] == 1e-6
    assert math.isclose(observed["evaluated_intrinsic_fO2_log"], -6.0)
    assert math.isclose(observed["evaluated_transport_pO2_bar"], 1e-6)
    assert observed["oxygen_condition_source"] == (
        "battery_observation_commanded_pO2"
    )
    _assert_frozen(case, expected["battery_cases"][case_id])


def test_input_matrix_covers_required_feedstocks_and_temperature_edges(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    inputs = actual["inputs"]
    assert inputs["feedstocks"] == list(FEEDSTOCKS)
    assert inputs["temperature_cases_K"] == [
        {"label": label, "temperature_K": temperature_K}
        for label, temperature_K in TEMPERATURE_CASES_K
    ]
    matrix_size = len(FEEDSTOCKS) * len(TEMPERATURE_CASES_K)
    assert len(actual["fallback_cases"]) == matrix_size + 1
    assert len(actual["provider_cases"]) == matrix_size + 1
    assert len(actual["battery_cases"]) == matrix_size + 1
    assert inputs["split_oxygen_case_id"] in actual["fallback_cases"]
    assert inputs["split_oxygen_case_id"] in actual["provider_cases"]
    assert inputs["split_oxygen_case_id"] in actual["battery_cases"]
    _assert_frozen(inputs, expected["inputs"])


def test_fixture_records_generation_and_openimcc_identity(frozen_observations) -> None:
    expected, actual = frozen_observations
    generation = expected["generation"]
    assert generation["revision"] != "typed:git_revision_unavailable"
    assert generation["revision"] != expected["green_sha"]
    _assert_frozen(
        actual["generation"]["openimcc_identity"],
        generation["openimcc_identity"],
    )


def test_activity_exponent_inventory_covers_every_non_unit_catalog_row(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    inventory = actual["activity_exponent_inventory"]
    assert {row["row_id"] for row in inventory} == _NON_UNIT_EXPONENT_ROW_IDS
    assert len(inventory) == len(_NON_UNIT_EXPONENT_ROW_IDS)
    for row in inventory:
        assert set(row["paths"]) == {"fallback", "provider"}
        assert all(
            sample["pressure_Pa"] == "omitted:no_pressure_record"
            for sample in row["paths"]["fallback"]["samples"]
        )
        for path in row["paths"].values():
            assert len(path["samples"]) == 2
            first, second = path["samples"]
            assert first["parent_oxide_mol"] == 2.0 * second["parent_oxide_mol"]
    p_rows = [row for row in inventory if row["row_id"] in _P2O5_CARRIER_ROW_IDS]
    numeric_provider_rows = [
        row for row in inventory if row["row_id"] not in _P2O5_CARRIER_ROW_IDS
    ]
    assert {row["row_id"] for row in p_rows} == _P2O5_CARRIER_ROW_IDS
    for row in numeric_provider_rows:
        provider_path = row["paths"]["provider"]
        assert isinstance(provider_path["effective_exponent"], float)
        assert all(
            isinstance(sample["activity"], (int, float))
            and isinstance(sample["pressure_Pa"], (int, float))
            for sample in provider_path["samples"]
        )
    for row in p_rows:
        gate = row["provider_hot_train_gate"]
        assert gate["outcome"] == "refused"
        assert gate["type"] == "HotTrainInapplicable"
        assert gate["refusal_code"]
        assert "stage0_only predicate inactive" in gate["detail"]
        for path in row["paths"].values():
            for sample in path["samples"]:
                assert sample["activity"] == "typed:activity_not_reported"
                assert sample["pressure_Pa"] == "omitted:no_pressure_record"
    _assert_frozen(inventory, expected["activity_exponent_inventory"])


def test_pseudo_fit_row_is_frozen_as_an_observation(frozen_observations) -> None:
    expected, actual = frozen_observations
    observation = actual["pseudo_fit_observation"]
    assert "pseudo" in observation["fit_target"].lower()
    assert (
        observation["fallback"]["source"] != "typed:source_not_reported"
        or observation["fallback"]["vapor_pressure_numerator_provenance"]
        != "typed:vapor_pressure_numerator_provenance_not_reported"
        or observation["provider"]["source"] != "typed:source_not_reported"
        or observation["provider"]["vapor_pressure_numerator_provenance"]
        != "typed:vapor_pressure_numerator_provenance_not_reported"
    )
    _assert_frozen(observation, expected["pseudo_fit_observation"])


def test_above_1950K_divergence_is_frozen_without_cross_path_parity(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    _assert_frozen(
        actual["above_1950K_divergence"],
        expected["above_1950K_divergence"],
    )


def test_fallback_eligibility_is_limited_to_absent_or_internal_backend(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
) -> None:
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    internal_backend = sim.backend
    assert isinstance(internal_backend, InternalAnalyticalBackend)
    monkeypatch.setattr(internal_backend, "is_available", lambda: False)
    fallback_calls: list[None] = []
    sentinel = object()

    def run_fallback():
        fallback_calls.append(None)
        return sentinel

    monkeypatch.setattr(sim, "_internal_analytical_equilibrium", run_fallback)
    monkeypatch.setattr(
        sim,
        "_record_equilibrium_status",
        lambda result, **_kwargs: result,
    )
    sim.backend = None
    assert sim._get_equilibrium(run_post_equilibrium_sulfsat=False) is sentinel

    sim.backend = internal_backend
    assert sim._get_equilibrium(run_post_equilibrium_sulfsat=False) is sentinel

    sim.backend = SimpleNamespace(is_available=lambda: False)
    with pytest.raises(RuntimeError, match="unavailable"):
        sim._get_equilibrium(run_post_equilibrium_sulfsat=False)
    assert len(fallback_calls) == 2


def _empty_kernel_result(status: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        status=status,
        diagnostic={
            "vapor_pressures_Pa": {},
            "activities": {},
            "below_reporting_threshold_omissions": {},
        },
        warnings=[],
    )


def _refresh_with_stubbed_result(sim, equilibrium, kernel_result, monkeypatch) -> None:
    monkeypatch.setattr(
        sim,
        "_dispatch_only",
        lambda *_args, **_kwargs: kernel_result,
    )
    sim._refresh_vapor_pressures_from_kernel(equilibrium)


def _semantics_sim(vapor_pressure_data, feedstocks_data, setpoints_data):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.melt.temperature_C = 1500.0
    return sim


def test_ok_empty_kernel_result_clears_pre_kernel_pressures(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
) -> None:
    sim = _semantics_sim(vapor_pressure_data, feedstocks_data, setpoints_data)
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"SiO": 12.5},
        vapor_pressures_source={"SiO": "backend:sentinel"},
        activity_coefficients={"SiO": 0.25},
        warnings=[],
        diagnostics={},
    )

    _refresh_with_stubbed_result(
        sim,
        equilibrium,
        _empty_kernel_result("ok"),
        monkeypatch,
    )

    assert equilibrium.vapor_pressures_Pa == {}
    assert equilibrium.vapor_pressures_source == {}
    diagnostic = sim._last_vapor_pressure_diagnostic
    assert diagnostic["vapor_pressure_zero_reason"] == "kernel_ok_empty"
    note = next(
        note
        for note in diagnostic["silent_zero_notes"]
        if note["zero_because"] == "kernel_ok_empty"
    )
    assert note["site"] == "core.kernel_ok_empty"
    assert note["field"] == "vapor_pressures_Pa"
    assert note["doctrine_category"] == 3
    assert note in sim._silent_zero_notes


@pytest.mark.parametrize(
    ("status", "reported_status"),
    [
        ("unavailable", "unavailable"),
        ("not_converged", "not_converged"),
        ("out_of_domain", "out_of_domain"),
        (None, "unknown"),
        ("", "unknown"),
    ],
)
def test_non_ok_empty_kernel_result_raises_when_fallback_is_disallowed(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    monkeypatch,
    status,
    reported_status,
) -> None:
    sim = _semantics_sim(vapor_pressure_data, feedstocks_data, setpoints_data)
    sim._allow_fallback_vapor = False
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"SiO": 12.5},
        vapor_pressures_source={"SiO": "backend:sentinel"},
        activity_coefficients={"SiO": 0.25},
        warnings=[],
        diagnostics={},
    )
    monkeypatch.setattr(
        sim,
        "_dispatch_only",
        lambda *_args, **_kwargs: _empty_kernel_result(status),
    )

    with pytest.raises(RuntimeError, match=f"status='{reported_status}'"):
        sim._refresh_vapor_pressures_from_kernel(equilibrium)


def test_allowed_non_ok_empty_result_retains_sentinel_source_and_warning(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
) -> None:
    sim = _semantics_sim(vapor_pressure_data, feedstocks_data, setpoints_data)
    sim._allow_fallback_vapor = True
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"SiO": 12.5},
        vapor_pressures_source={"SiO": "backend:sentinel"},
        activity_coefficients={"SiO": 0.25},
        warnings=[],
        diagnostics={},
    )

    _refresh_with_stubbed_result(
        sim,
        equilibrium,
        _empty_kernel_result("unavailable"),
        monkeypatch,
    )

    assert equilibrium.vapor_pressures_Pa == {"SiO": 12.5}
    assert equilibrium.vapor_pressures_source == {"SiO": "backend:sentinel"}
    kernel_warnings = sim._last_vapor_pressure_diagnostic[
        "kernel_vapor_pressure_warnings"
    ]
    assert any(
        "falling back to backend vapor pressures" in warning
        for warning in kernel_warnings
    )
    assert not any(
        "falling back to backend vapor pressures" in warning
        for warning in equilibrium.warnings
    )


def test_provider_dispatch_freezes_fe_branch_when_intrinsic_oxygen_is_omitted(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    observation = actual["fe_omitted_oxygen_observation"]
    assert observation["input"]["intrinsic_fO2_log"] == "omitted"
    assert "intrinsic_fO2_log" not in observation["input"]["control_inputs"]
    assert observation["Fe_provenance"]["degraded_activity_basis"] == (
        "feo_weight_fraction"
    )
    result = observation["result"]
    assert result["activities"]["Fe"] > 0.0
    assert result["pressures_Pa"]["Fe"] > 0.0
    assert any(
        "degraded_activity_basis=feo_weight_fraction" in warning
        for warning in result["warnings"]
    )
    _assert_frozen(observation, expected["fe_omitted_oxygen_observation"])
