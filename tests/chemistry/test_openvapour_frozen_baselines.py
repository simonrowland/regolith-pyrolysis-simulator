"""Value-identical observations for the two openvapour extraction paths."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
from simulator.chemistry.kernel.dto import ProviderAccountView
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
            1e-30
            if any("pa" in part.lower() for part in path)
            else 1e-15
        )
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


def test_battery_point_path_freezes_its_own_green_observations(frozen_observations) -> None:
    expected, actual = frozen_observations
    assert set(expected["battery_cases"]) == set(actual["battery_cases"])
    _assert_frozen(actual["battery_cases"], expected["battery_cases"])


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
    assert {row["row_id"] for row in p_rows} == _P2O5_CARRIER_ROW_IDS
    for row in p_rows:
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
        or observation["fallback"]["provenance"]
        != "typed:provenance_not_reported"
        or observation["provider"]["source"] != "typed:source_not_reported"
        or observation["provider"]["provenance"]
        != "typed:provenance_not_reported"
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
    vapor_pressure_data, feedstocks_data, setpoints_data
) -> None:
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    assert isinstance(sim.backend, InternalAnalyticalBackend)
    assert sim._backend_allows_internal_analytical_fallback() is True

    sim.backend = None
    assert sim._backend_allows_internal_analytical_fallback() is True

    sim.backend = object()
    assert sim._backend_allows_internal_analytical_fallback() is False


def _empty_kernel_result(status: str) -> SimpleNamespace:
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


def test_non_ok_empty_kernel_result_raises_when_fallback_is_disallowed(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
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
        lambda *_args, **_kwargs: _empty_kernel_result("unavailable"),
    )

    with pytest.raises(RuntimeError, match="status='unavailable'"):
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
    vapor_pressure_data, feedstocks_data, setpoints_data
) -> None:
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {
                    "SiO2": 5.0,
                    "MgO": 1.0,
                    "CaO": 1.0,
                    "Al2O3": 1.0,
                    "FeO": 1.0,
                    "Fe2O3": 0.5,
                }
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1500.0,
        pressure_bar=1e-6,
        fO2_log=-4.0,
        control_inputs={"pO2_bar": 1e-9},
    )

    result = BuiltinVaporPressureProvider(vapor_pressure_data).dispatch(request)
    provenance = result.diagnostic["vapor_pressure_numerator_provenance"]["Fe"]

    assert result.diagnostic["activities"]["Fe"] > 0.0
    assert provenance["degraded_activity_basis"] == "feo_weight_fraction"
    assert any("degraded_activity_basis=feo_weight_fraction" in warning for warning in result.warnings)
