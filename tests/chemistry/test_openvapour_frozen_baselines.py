"""Value-identical observations for the two openvapour extraction paths."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from simulator.chemistry.kernel.dto import INTENT_RESULT_STATUSES
from simulator.melt_backend.base import InternalAnalyticalBackend
from tests.fixtures.openvapour import generate as openvapour_generate
from tests.chemistry.conftest import _build_sim
from tests.fixtures.openvapour.generate import (
    ABSOLUTE_PRESSURE_FLOOR_PA,
    FEEDSTOCKS,
    FIXTURE_PATH,
    TEMPERATURE_CASES_K,
    _canonical_json,
    _generation_revision,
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
_NON_OK_STATUS_CASES = tuple(
    (status, status)
    for status in sorted(INTENT_RESULT_STATUSES)
    if status != "ok"
) + ((None, "unknown"), ("", "unknown"))


def _is_pressure_path(path: tuple[str, ...]) -> bool:
    return any(part.lower().endswith("_pa") for part in path)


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
        absolute_tolerance = (
            ABSOLUTE_PRESSURE_FLOOR_PA if _is_pressure_path(path) else 1e-15
        )
        assert math.isclose(
            float(actual),
            float(expected),
            rel_tol=1e-12,
            abs_tol=absolute_tolerance,
        ), (path, actual, expected)
        return
    assert actual == expected, (path, actual, expected)


def _diagnostic_blob_references(value: Any):
    if isinstance(value, dict):
        if set(value) == {"sha256_ref"}:
            yield value["sha256_ref"]
            return
        for item in value.values():
            yield from _diagnostic_blob_references(item)
    elif isinstance(value, list):
        for item in value:
            yield from _diagnostic_blob_references(item)


def _assert_diagnostic_blob_integrity(payload: dict[str, Any]) -> None:
    table = payload.get("deduplicated_diagnostics", {})
    records = {
        key: value for key, value in payload.items() if key != "deduplicated_diagnostics"
    }
    root_references = set(_diagnostic_blob_references(records))
    digests = set(table)
    assert root_references <= digests, (
        f"dangling diagnostic references: {root_references - digests}"
    )

    active: set[str] = set()
    complete: set[str] = set()

    def assert_acyclic(digest: str) -> None:
        assert digest in table, f"dangling diagnostic reference: {digest}"
        assert digest not in active, f"diagnostic reference cycle at {digest}"
        if digest in complete:
            return
        active.add(digest)
        for nested in _diagnostic_blob_references(table[digest]):
            assert_acyclic(nested)
        active.remove(digest)
        complete.add(digest)

    for digest in digests:
        assert_acyclic(digest)

    reachable: set[str] = set()
    pending = list(root_references)
    while pending:
        digest = pending.pop()
        assert digest in table, f"dangling diagnostic reference: {digest}"
        if digest in reachable:
            continue
        reachable.add(digest)
        pending.extend(_diagnostic_blob_references(table[digest]))

    orphans = digests - reachable
    assert not orphans, f"unreferenced diagnostic digests: {orphans}"


def _resolve_diagnostic_blobs(
    value: Any,
    table: dict[str, Any],
    active: set[str] | None = None,
) -> Any:
    if active is None:
        active = set()
    if isinstance(value, dict):
        if set(value) == {"sha256_ref"}:
            digest = value["sha256_ref"]
            assert digest in table, f"dangling diagnostic reference: {digest}"
            assert digest not in active, f"diagnostic reference cycle at {digest}"
            active.add(digest)
            try:
                return _resolve_diagnostic_blobs(table[digest], table, active)
            finally:
                active.remove(digest)
        return {
            key: _resolve_diagnostic_blobs(item, table, active)
            for key, item in value.items()
            if key != "deduplicated_diagnostics"
        }
    if isinstance(value, list):
        return [_resolve_diagnostic_blobs(item, table, active) for item in value]
    return value


def _assert_frozen_resolved(
    actual: Any,
    expected: Any,
    actual_payload: dict[str, Any],
    expected_payload: dict[str, Any],
) -> None:
    _assert_frozen(
        _resolve_diagnostic_blobs(
            actual, actual_payload.get("deduplicated_diagnostics", {})
        ),
        _resolve_diagnostic_blobs(
            expected, expected_payload.get("deduplicated_diagnostics", {})
        ),
    )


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
    _assert_frozen_resolved(
        actual["fallback_cases"], expected["fallback_cases"], actual, expected
    )


def test_provider_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    assert set(expected["provider_cases"]) == set(actual["provider_cases"])
    _assert_frozen_resolved(
        actual["provider_cases"], expected["provider_cases"], actual, expected
    )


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
    _assert_frozen_resolved(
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
        actual,
        expected,
    )


def test_deduplicated_diagnostic_references_have_no_dangling_or_orphan_entries(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    _assert_diagnostic_blob_integrity(actual)
    _assert_diagnostic_blob_integrity(expected)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        pytest.param(
            {
                "observations": {"record": {"sha256_ref": "missing"}},
                "deduplicated_diagnostics": {},
            },
            "dangling",
            id="dangling-reference",
        ),
        pytest.param(
            {
                "observations": {},
                "deduplicated_diagnostics": {"orphan": {"value": 1}},
            },
            "unreferenced",
            id="orphan-entry",
        ),
        pytest.param(
            {
                "observations": {"record": {"sha256_ref": "node-x"}},
                "deduplicated_diagnostics": {
                    "node-x": {"sha256_ref": "node-y"},
                    "node-y": {"sha256_ref": "node-x"},
                },
            },
            "reference cycle at",
            id="reachable-cycle",
        ),
    ],
)
def test_diagnostic_blob_integrity_rejects_invalid_reference_graphs(
    payload: dict[str, Any], message: str
) -> None:
    # This reachable graph must fail if cycle rejection is replaced with a return.
    with pytest.raises(AssertionError, match=message):
        _assert_diagnostic_blob_integrity(payload)


def test_diagnostic_blob_table_keys_hash_canonical_entries(frozen_observations) -> None:
    expected, actual = frozen_observations
    for payload in (expected, actual):
        for digest, entry in payload.get("deduplicated_diagnostics", {}).items():
            canonical = _canonical_json(entry).encode("utf-8")
            assert digest == hashlib.sha256(canonical).hexdigest()


def test_battery_point_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    assert set(expected["battery_cases"]) == set(actual["battery_cases"])
    assert all(
        "outcome" not in case["result"] and case["result"]["status"] == "ok"
        for case in actual["battery_cases"].values()
    )
    for case in actual["battery_cases"].values():
        dispatch = case["result"]["vapor_pressure_intent_dispatch"]
        if case["input"]["temperature_K"] == 300.0:
            assert dispatch == {"count": 0, "outcome": "typed:dispatch_not_reached"}
        else:
            assert dispatch["count"] > 0
            assert dispatch["outcome"] == "dispatched"
    _assert_frozen_resolved(
        actual["battery_cases"], expected["battery_cases"], actual, expected
    )


@pytest.mark.parametrize(
    "pressure_field",
    ("vapor_pressures_Pa", "backend_vapor_pressures_Pa"),
)
def test_pascal_pressure_keys_do_not_use_the_non_pressure_tolerance(
    frozen_observations, pressure_field: str
) -> None:
    expected, actual = frozen_observations
    _assert_frozen(actual["float_comparison"], expected["float_comparison"])
    pressure = actual["fallback_cases"][
        "ci_carbonaceous_chondrite|out_of_band"
    ]["refresh_diagnostic"]["vapor_pressures_Pa"]["Si3"]
    # Reuse the real tiny pressure so each field spelling exercises the Pa floor.
    non_pressure_floor = actual["float_comparison"][
        "absolute_non_pressure_floor"
    ]
    assert pressure > ABSOLUTE_PRESSURE_FLOOR_PA
    assert math.isclose(pressure, 0.0, rel_tol=1e-12, abs_tol=non_pressure_floor)
    with pytest.raises(AssertionError):
        _assert_frozen(
            {pressure_field: {"Si3": pressure}},
            {pressure_field: {"Si3": 0.0}},
        )


def test_battery_oxide_selection_records_every_excluded_feedstock_key(
    frozen_observations,
) -> None:
    _expected, actual = frozen_observations
    for feedstock_key, composition in actual["inputs"]["compositions"].items():
        selection = composition["battery_oxide_selection"]
        source_keys = set(selection["source_feedstock_keys"])
        selected_keys = set(selection["selected_feedstock_keys"])
        excluded = {
            item["key"]: item["reason"]
            for item in selection["excluded_feedstock_keys"]
        }
        assert selected_keys.isdisjoint(excluded)
        assert selected_keys | set(excluded) == source_keys
        assert all(excluded.values())
        if feedstock_key == "lunar_mare_low_ti":
            assert "Ag" in excluded
        assert selection["conversion_owner"].endswith("composition_kg_and_mol")
        battery_case = actual["battery_cases"][f"{feedstock_key}|cold"]
        assert selection["composition_kg"] == battery_case["input"][
            "battery_composition_kg"
        ]


def test_generation_revision_returns_typed_unknown_when_git_is_missing(
    monkeypatch,
) -> None:
    def missing_git(*_args: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(openvapour_generate.subprocess, "run", missing_git)
    assert _generation_revision() == "typed:git_revision_unavailable"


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
    _assert_frozen_resolved(case, expected["battery_cases"][case_id], actual, expected)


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
    _assert_frozen_resolved(
        actual["above_1950K_divergence"],
        expected["above_1950K_divergence"],
        actual,
        expected,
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
    _NON_OK_STATUS_CASES,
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


@pytest.mark.parametrize(
    ("status", "reported_status"),
    _NON_OK_STATUS_CASES,
)
def test_allowed_non_ok_empty_result_retains_sentinel_source_and_warning(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    monkeypatch,
    status,
    reported_status,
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
        _empty_kernel_result(status),
        monkeypatch,
    )

    assert equilibrium.vapor_pressures_Pa == {"SiO": 12.5}
    assert equilibrium.vapor_pressures_source == {"SiO": "backend:sentinel"}
    kernel_warnings = sim._last_vapor_pressure_diagnostic[
        "kernel_vapor_pressure_warnings"
    ]
    assert any(
        "falling back to backend vapor pressures" in warning
        and f"status={reported_status!r}" in warning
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


def test_oxide_activity_bridge_freezes_its_grid_helpers_and_typed_refusals(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    expected_bridge = expected["oxide_activity_vapour_bridge"]
    actual_bridge = actual["oxide_activity_vapour_bridge"]
    grid = actual_bridge["grid_cases"]

    assert len(grid) == len(FEEDSTOCKS) * len(TEMPERATURE_CASES_K) + 1
    for feedstock_key in FEEDSTOCKS:
        for label, temperature_K in TEMPERATURE_CASES_K:
            case = grid[f"{feedstock_key}|{label}"]
            assert case["input"]["temperature_K"] == temperature_K
            result = case["result"]
            if result["pressure_Pa"] is None:
                assert result["refusal_reason"] in {
                    "no_temperature",
                    "no_usable_composition",
                    "no_vapour_pressure_row",
                    "missing_pO2",
                    "non_numeric",
                    "oxygen_balance_unsolved",
                }
            else:
                assert case["pressure_helpers"]["activity_corrected"][
                    "pressure_Pa"
                ] == result["pressure_Pa"]
                assert case["pressure_helpers"]["table"]["pressure_Pa"] == (
                    result["pressure_Pa"]
                )
    _assert_frozen(actual_bridge["grid_cases"], expected_bridge["grid_cases"])

    expected_refusals = {
        "no_temperature": "no_temperature",
        "no_usable_composition": "no_usable_composition",
        "no_vapour_pressure_row": "no_vapour_pressure_row",
        "missing_pO2": "missing_pO2",
        "non_numeric_pO2": "non_numeric",
    }
    assert {
        name: case["typed_reason"]
        for name, case in actual_bridge["refusal_cases"].items()
    } == expected_refusals
    _assert_frozen(
        actual_bridge["refusal_cases"], expected_bridge["refusal_cases"]
    )

    reason_cases = actual_bridge["bridge_reason_cases"]
    assert {
        name: case["typed_reason"]
        for name, case in reason_cases.items()
        if case["admitted"]
    } == {
        "admit_silicate_window": "silicate_window",
        "admit_forbidden_species": "forbidden_species",
        "admit_binary_crash": "subprocess_cao_sio2_binary_crash",
        "admit_silicate_window_from_bracket": "silicate_window",
        "admit_guarded_forbidden_species": "forbidden_species",
        "admit_guarded_binary_crash": "subprocess_cao_sio2_binary_crash",
    }
    assert all(
        not case["admitted"]
        and case["typed_reason"] == "typed:no_bridge_admission"
        for name, case in reason_cases.items()
        if name.startswith("refuse_")
    )
    _assert_frozen(reason_cases, expected_bridge["bridge_reason_cases"])


def test_battery_scorer_bridge_rows_are_frozen_before_melts_launch(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    expected_rows = expected["oxide_activity_vapour_bridge"][
        "battery_scorer_rows"
    ]
    actual_rows = actual["oxide_activity_vapour_bridge"]["battery_scorer_rows"]

    assert actual_rows["melts_launch_attempt_count"] == 0
    assert len(actual_rows["rows"]) == 3
    for prediction in actual_rows["rows"].values():
        assert isinstance(prediction, dict)
        assert prediction["execution"]["call_evidence"].startswith(
            "oxide_activity_vapour_bridge:"
        )
    sr_prediction = next(
        prediction
        for observation_id, prediction in actual_rows["rows"].items()
        if "_sr_partial_pressure::T=2437" in observation_id
    )
    assert sr_prediction["authority"] == "refused"
    assert sr_prediction["refusal_reason"] == "unsupported"
    assert sr_prediction["execution"]["state"] == "unsupported"
    _assert_frozen(actual_rows, expected_rows)


def test_generator_exercises_and_freezes_evaporation_flux_consumer(
    frozen_observations,
) -> None:
    expected, actual = frozen_observations
    consumer = actual["evaporation_flux_consumer"]

    assert consumer["outcome"] == "completed"
    assert consumer["dispatch_count"] == 1
    assert len(consumer["batch_pressure_maps_Pa"]) == consumer["dispatch_count"]
    assert consumer["batch_pressure_maps_Pa"][0]
    _assert_frozen(consumer, expected["evaporation_flux_consumer"])
