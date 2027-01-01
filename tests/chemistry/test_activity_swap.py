from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import fields, replace
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import yaml

from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
from simulator.chemistry.activity_swap import (
    ActivityReceipt,
    ActivitySwapFlag,
    ActivitySwapMap,
    resolve_activity_swap,
)
from simulator.chemistry.openvapour import evaluate_gas_row_Pa
from simulator.melt_backend import openimcc_bridge
from simulator.physical_constants import GAS_CONSTANT


_STATE = {
    "convention": "raoultian_pure_endmember",
    "phase": "liquid",
    "reference_pressure_bar": 1.0,
    "component_basis": "raoultian_pure_endmember",
}


def _state(
    *,
    phase: str = "liquid",
    reference_pressure_bar: float = 1.0,
    component_id: str = "NaO0.5",
):
    return {
        **_STATE,
        "phase": phase,
        "reference_pressure_bar": reference_pressure_bar,
        "component_id": component_id,
    }


def _row(
    *,
    exponent: float = 1.0,
    phase: str = "liquid",
    producer_phase: str = "liquid",
    pO2_exponent: float = 0.0,
    oxygen_channel: str | None = None,
    pressure_kind: str = "equilibrium_partial_pressure",
    fit_target: str | None = None,
    activity_semantics: str | None = None,
):
    row = {
        "source_reaction_id": "na2o-half-cation-to-na-gas",
        "source_activity_basis": "single_cation",
        "activity_exponent": exponent,
        "oxide_activity_exponent": exponent,
        "pO2_exponent": pO2_exponent,
        "oxygen_fugacity_channel": oxygen_channel,
        "pressure_kind": pressure_kind,
        "source_reactions": [
            {
                "id": "na2o-half-cation-to-na-gas",
                "activity_input": {
                    "component_id": "Na2O",
                    "standard_state": _state(phase=producer_phase),
                },
                "thermodynamic_standard_state": _state(phase=phase),
            }
        ],
    }
    if fit_target is not None:
        row["fit_target"] = fit_target
    if activity_semantics is not None:
        row["activity_semantics"] = activity_semantics
    return row


def _receipt(
    component_id: str = "NaO0.5",
    *,
    basis: str = "single_cation",
    phase: str = "liquid",
    standard_state: dict[str, object] | None = None,
    dependency: str = "independent",
    provider_pack: str = "measured-activity:same-reference-fixture",
    temperature_K: float | None = 1500.0,
    provider_mu0_J_per_mol: float | None = None,
    reference_mu0_J_per_mol: float | None = None,
):
    return ActivityReceipt(
        provider_pack=provider_pack,
        component_id=component_id,
        phase=phase,
        standard_state=(
            _state(phase=phase, component_id=component_id)
            if standard_state is None
            else standard_state
        ),
        basis=basis,  # type: ignore[arg-type]
        dependency=dependency,  # type: ignore[arg-type]
        temperature_K=temperature_K,
        pressure_bar=1.0 if temperature_K is not None else None,
        provider_mu0_J_per_mol=provider_mu0_J_per_mol,
        reference_mu0_J_per_mol=reference_mu0_J_per_mol,
    )


def _evaluate(row, *, built_in: float, activity_map: ActivitySwapMap | None):
    return evaluate_gas_row_Pa(
        row,
        1500.0,
        activity_callback=lambda: built_in,
        oxygen_channels_bar={
            "intrinsic_melt": 0.1,
            "transport_headspace": 0.2,
        },
        reference_pressure_kind="standard_pressure",
        reference_pressure_Pa=100.0,
        species="Na",
        activity_map=activity_map,
    )


@pytest.mark.parametrize("exponent", (0.25, 1.0, 2.0))
def test_identity_swap_has_exactly_zero_delta_for_each_activity_power(
    exponent: float,
) -> None:
    # Premise: both arms have the same dimensionless activity and oxygen
    # inputs. Algebra: P/P_ref=a^nu, so subtracting the two evaluated pressures
    # is exactly zero. Units: Pa in both arms. Sanity: a=0.4, nu=2 gives 0.16.
    built_in = 0.4
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": built_in},
        receipts={"NaO0.5": _receipt()},
    )

    result = _evaluate(
        _row(exponent=exponent), built_in=built_in, activity_map=activity_map
    )

    record = activity_map.diagnostics[0]
    assert result.pressure_Pa == 100.0 * built_in**exponent
    assert record["disposition"] == ActivitySwapFlag.ADMITTED.value
    assert record["delta_pressure_Pa"] == 0.0
    assert activity_map.diagnostic_payload()["admitted_pairs"] == 1


@pytest.mark.parametrize("exponent", (1.0, 2.0))
def test_parent_na2o_activity_is_converted_once_and_raised_to_row_power(
    exponent: float,
) -> None:
    # Premise: the provider reports parent a(Na2O)=0.04 on the same liquid
    # reference as the row. Algebra: a(NaO0.5)=sqrt(0.04)=0.2, then
    # P/P_ref=a(NaO0.5)^nu. Units: both activity and pressure ratio are
    # dimensionless. Sanity: nu=1 gives the Na numerator 0.2 exactly.
    activity_map = ActivitySwapMap(
        activities={"Na2O": 0.04},
        receipts={
            "Na2O": _receipt(
                "Na2O",
                basis="parent",
                temperature_K=1500.0,
                provider_mu0_J_per_mol=0.0,
                reference_mu0_J_per_mol=0.0,
            )
        },
    )

    row = _row(exponent=exponent)
    result = _evaluate(row, built_in=0.7, activity_map=activity_map)

    record = activity_map.diagnostics[0]
    assert record["activities"]["consumed"] == 0.2
    assert result == _evaluate(row, built_in=0.7, activity_map=None)
    alternate = _evaluate(row, built_in=0.2, activity_map=None)
    assert record["pressure_provider_Pa"] == alternate.pressure_Pa
    assert record["delta_pressure_Pa"] == alternate.pressure_Pa - result.pressure_Pa


def test_parent_activity_uses_the_standard_chemical_potential_correction() -> None:
    temperature_K = 1500.0
    provider_mu0 = 4000.0
    reference_mu0 = 1000.0
    activity_map = ActivitySwapMap(
        activities={"Na2O": 0.04},
        receipts={
            "Na2O": _receipt(
                "Na2O",
                basis="parent",
                temperature_K=temperature_K,
                provider_mu0_J_per_mol=provider_mu0,
                reference_mu0_J_per_mol=reference_mu0,
            )
        },
    )

    _evaluate(_row(), built_in=0.7, activity_map=activity_map)

    # The correction is (mu0_parent/2 - mu0_half)/(R*T), in J/mol divided
    # by J/(mol K)*K. A positive 1000 J/mol offset raises 0.2 to about 0.217.
    expected = math.exp(
        math.log(0.04) / 2.0
        + (provider_mu0 / 2.0 - reference_mu0)
        / (GAS_CONSTANT * temperature_K)
    )
    assert activity_map.diagnostics[0]["activities"]["consumed"] == expected


def test_openimcc_single_cation_value_is_not_rooted_again_by_the_seam(
    monkeypatch,
) -> None:
    bridge = SimpleNamespace(
        parent_oxides=("Na2O",),
        parent_oxide_activities={"Na2O": 0.04},
    )
    monkeypatch.setattr(openimcc_bridge, "_require_openimcc", lambda: None)
    monkeypatch.setattr(
        openimcc_bridge,
        "_cleaned_melt_policy",
        lambda composition: (dict(composition), {}),
    )
    monkeypatch.setattr(
        openimcc_bridge,
        "_composition_wt_pct_from_moles",
        lambda composition: dict(composition),
    )
    monkeypatch.setattr(openimcc_bridge, "evaluate", lambda **_kwargs: bridge)
    bridged = openimcc_bridge.evaluate_cleaned_melt(
        {"Na2O": 1.0}, 1500.0
    )
    # The bridge stores single-cation a(NaO0.5) under the parent oxide key.
    bridge_value = bridged.single_cation_activities["Na2O"]
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": bridge_value},
        receipts={"NaO0.5": _receipt()},
    )

    _evaluate(_row(), built_in=0.3, activity_map=activity_map)

    # The bridge already turns parent 0.04 into single-cation 0.2. A second
    # square root would be about 0.447, so this equality detects double-rooting.
    assert bridge_value == 0.2
    assert activity_map.diagnostics[0]["activities"]["consumed"] == 0.2


@pytest.mark.parametrize(
    ("activities", "receipts", "physical_phase", "expected_flag"),
    (
        ({}, {}, "liquid", ActivitySwapFlag.SKIPPED_ACTIVITY_OMITTED),
        (
            {"NaO0.5": 0.2},
            {},
            "liquid",
            ActivitySwapFlag.SKIPPED_RECEIPT_MISSING,
        ),
        (
            {"NaO0.5": 0.2},
            {"NaO0.5": _receipt(phase="crystalline")},
            "liquid",
            ActivitySwapFlag.SKIPPED_PHASE_MISMATCH,
        ),
        (
            {"NaO0.5": 0.2},
            {
                "NaO0.5": _receipt(
                    standard_state=_state(reference_pressure_bar=2.0)
                )
            },
            "liquid",
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_MISMATCH,
        ),
        (
            {"NaO0.5": 0.2},
            {
                "NaO0.5": _receipt(dependency="pressure_inferred"),
            },
            "liquid",
            ActivitySwapFlag.SKIPPED_CIRCULAR_ACTIVITY,
        ),
    ),
)
def test_inadmissible_pairs_keep_builtin_pressure_and_are_counted(
    activities,
    receipts,
    physical_phase: str,
    expected_flag: ActivitySwapFlag,
) -> None:
    built_in = 0.4
    activity_map = ActivitySwapMap(activities=activities, receipts=receipts)

    result = _evaluate(
        _row(phase=physical_phase),
        built_in=built_in,
        activity_map=activity_map,
    )

    record = activity_map.diagnostics[0]
    assert result.pressure_Pa == 100.0 * built_in
    assert record["disposition"] == expected_flag.value
    assert record["delta_pressure_Pa"] is None
    assert record["pressure_provider_Pa"] is None
    assert activity_map.diagnostic_payload()["skipped_pairs"] == 1


def test_receipt_must_match_physical_reference_not_producer_handshake() -> None:
    row = _row(phase="crystalline", producer_phase="liquid")
    producer_only_receipt = _receipt(phase="liquid")
    rejected_map = ActivitySwapMap(
        activities={"NaO0.5": 0.2},
        receipts={"NaO0.5": producer_only_receipt},
    )
    _evaluate(row, built_in=0.4, activity_map=rejected_map)
    assert rejected_map.diagnostics[0]["disposition"] == (
        ActivitySwapFlag.SKIPPED_PHASE_MISMATCH.value
    )
    assert rejected_map.diagnostics[0]["delta_pressure_Pa"] is None

    physical_receipt = _receipt(
        phase="crystalline",
        standard_state=_state(phase="crystalline"),
    )
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": 0.2},
        receipts={"NaO0.5": physical_receipt},
    )

    _evaluate(row, built_in=0.4, activity_map=activity_map)

    assert activity_map.diagnostics[0]["disposition"] == (
        ActivitySwapFlag.ADMITTED.value
    )


def test_receipt_standard_state_component_id_must_match_receipt_component() -> None:
    row = _row()
    row["source_reactions"][0]["activity_input"]["component_id"] = "NiO"
    row["source_reactions"][0]["reactants"] = [{"formula": "NiO"}]
    activity_map = ActivitySwapMap(
        activities={"NiO": 0.2},
        receipts={
            "NiO": _receipt(
                "NiO",
                standard_state=_state(component_id="MgO"),
            )
        },
    )

    _evaluate(row, built_in=0.4, activity_map=activity_map)

    assert activity_map.diagnostics[0]["disposition"] == (
        ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH.value
    )


def test_malformed_standard_state_receipts_are_typed_skips() -> None:
    malformed_states = (
        {},
        {
            "convention": _STATE["convention"],
            "phase": "liquid",
            "component_basis": _STATE["component_basis"],
            "component_id": "NaO0.5",
        },
        {
            **_state(),
            "reference_pressure_bar": None,
            "P_bar": None,
        },
    )
    for standard_state in malformed_states:
        activity_map = ActivitySwapMap(
            activities={"NaO0.5": 0.2},
            receipts={
                "NaO0.5": _receipt(standard_state=standard_state)
            },
        )

        _evaluate(_row(), built_in=0.4, activity_map=activity_map)

        assert activity_map.diagnostics[0]["disposition"] in {
            ActivitySwapFlag.SKIPPED_COMPONENT_MISMATCH.value,
            ActivitySwapFlag.SKIPPED_STANDARD_STATE_MISMATCH.value,
        }
        assert activity_map.diagnostic_payload()["skipped_pairs"] == 1


@pytest.mark.parametrize(
    ("field", "missing_value"),
    (
        ("provider_pack", None),
        ("component_id", None),
        ("phase", None),
        ("standard_state", {}),
        ("basis", None),
        ("dependency", None),
        ("temperature_K", None),
    ),
)
def test_missing_required_receipt_fields_are_typed_skips(
    field: str,
    missing_value: object,
) -> None:
    receipt = replace(_receipt(), **{field: missing_value})
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": 0.2},
        receipts={"NaO0.5": receipt},
    )

    _evaluate(_row(), built_in=0.4, activity_map=activity_map)

    assert activity_map.diagnostic_payload()["skipped_pairs"] == 1


@pytest.mark.parametrize(
    "field",
    (
        "temperature_K",
        "pressure_bar",
        "provider_mu0_J_per_mol",
        "reference_mu0_J_per_mol",
    ),
)
def test_missing_parent_conversion_receipt_fields_are_typed_skips(
    field: str,
) -> None:
    receipt = _receipt(
        "Na2O",
        basis="parent",
        temperature_K=1500.0,
        provider_mu0_J_per_mol=0.0,
        reference_mu0_J_per_mol=0.0,
    )
    receipt = replace(receipt, **{field: None})
    activity_map = ActivitySwapMap(
        activities={"Na2O": 0.04},
        receipts={"Na2O": receipt},
    )

    _evaluate(_row(), built_in=0.4, activity_map=activity_map)

    assert activity_map.diagnostics[0]["disposition"] == (
        ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE.value
    )


def test_real_na_catalog_row_uses_parent_to_half_conversion_and_stays_fail_closed() -> None:
    catalog_path = (
        Path(__file__).resolve().parents[2] / "data" / "vapor_pressures.yaml"
    )
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    na_row = catalog["families"]["metals_na_family"]["physical_properties"][
        "species"
    ]["Na"]
    na_model = next(
        model
        for model in na_row["pressure_models"]
        if model.get("source_reaction_id")
    )
    na_reaction = next(
        reaction
        for reaction in na_row["source_reactions"]
        if reaction["id"] == na_model["source_reaction_id"]
    )
    assert na_reaction["activity_input"]["component_id"] == "NaO0.5"

    row = {
        **na_model,
        "activity_exponent": 1.0,
        "source_activity_basis": "single_cation",
        "source_reactions": [na_reaction],
    }
    parent_map = ActivitySwapMap(
        activities={"Na2O": 0.04},
        receipts={
            "Na2O": _receipt(
                "Na2O",
                basis="parent",
                standard_state=_state(component_id="Na2O"),
                temperature_K=1500.0,
                provider_mu0_J_per_mol=0.0,
                reference_mu0_J_per_mol=0.0,
            )
        },
        oxygen_origins={"intrinsic_melt": "imposed"},
    )
    inputs = {
        "species": "Na",
        "built_in_activity": 0.7,
        "activity_map": parent_map,
        "temperature_K": 1500.0,
        "oxygen_channel": "intrinsic_melt",
        "pO2_exponent": -0.25,
        "activity_exponent": 1.0,
    }

    live_resolution = resolve_activity_swap(row, **inputs)
    assert live_resolution.disposition is ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED
    assert live_resolution.provider_activity == 0.04

    declared_reaction = deepcopy(na_reaction)
    declared_reaction["thermodynamic_standard_state"] = {
        "convention": _STATE["convention"],
        "phase": "liquid",
        "reference_pressure_bar": 1.0,
        "component_basis": _STATE["component_basis"],
    }
    admitted_row = {**row, "source_reactions": [declared_reaction]}
    admitted_resolution = resolve_activity_swap(admitted_row, **inputs)
    assert admitted_resolution.disposition is ActivitySwapFlag.ADMITTED
    assert admitted_resolution.activity == 0.2


def test_oxygen_channels_keep_distinct_values_and_origin_disclosure() -> None:
    row = _row(
        pO2_exponent=-0.5,
        oxygen_channel="intrinsic_melt",
    )
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": 0.4},
        receipts={"NaO0.5": _receipt(dependency="model_conditioned")},
        oxygen_origins={
            "intrinsic_melt": "model_conditioned",
            "transport_headspace": "measured",
        },
    )

    _evaluate(row, built_in=0.4, activity_map=activity_map)

    record = activity_map.diagnostics[0]
    assert record["oxygen_disclosure"] == "model_conditioned_oxygen_disclosed"
    assert record["oxygen_channels"] == {
        "intrinsic_melt": {"value_bar": 0.1, "origin": "model_conditioned"},
        "transport_headspace": {"value_bar": 0.2, "origin": "measured"},
    }

    circular_map = ActivitySwapMap(
        activities={"NaO0.5": 0.2},
        receipts={"NaO0.5": _receipt()},
        oxygen_origins={
            "intrinsic_melt": "pressure_inferred",
            "transport_headspace": "measured",
        },
    )
    _evaluate(row, built_in=0.4, activity_map=circular_map)
    assert circular_map.diagnostics[0]["disposition"] == (
        ActivitySwapFlag.SKIPPED_CIRCULAR_OXYGEN.value
    )
    assert circular_map.diagnostics[0]["delta_pressure_Pa"] is None


@pytest.mark.parametrize(
    ("provider_pack", "pressure_kind", "expected_flag"),
    (
        (
            "sha256:abc",
            "equilibrium_partial_pressure",
            ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER,
        ),
        (
            "vaporock:raw-activities",
            "equilibrium_partial_pressure",
            ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER,
        ),
        (
            "measured-activity:same-reference-fixture",
            "pure_component_saturation_pressure",
            ActivitySwapFlag.SKIPPED_PSEUDO_SATURATION,
        ),
        (
            "measured-activity:same-reference-fixture",
            "total_mixture_pressure",
            ActivitySwapFlag.SKIPPED_UNSUPPORTED_ROW_KIND,
        ),
    ),
)
def test_vaporock_and_pseudo_saturation_rows_are_never_admitted(
    provider_pack: str,
    pressure_kind: str,
    expected_flag: ActivitySwapFlag,
) -> None:
    activity_map = ActivitySwapMap(
        activities={"NaO0.5": 0.2},
        receipts={"NaO0.5": _receipt(provider_pack=provider_pack)},
    )

    _evaluate(
        _row(pressure_kind=pressure_kind),
        built_in=0.4,
        activity_map=activity_map,
    )

    assert activity_map.diagnostics[0]["disposition"] == expected_flag.value
    assert activity_map.diagnostics[0]["delta_pressure_Pa"] is None


def test_fe_pseudo_fit_catalog_row_is_typed_skip() -> None:
    catalog_path = (
        Path(__file__).resolve().parents[2] / "data" / "vapor_pressures.yaml"
    )
    catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
    fe_row = catalog["families"]["metals_fe_family"]["physical_properties"][
        "species"
    ]["Fe"]
    activity_map = ActivitySwapMap(
        activities={"FeO": 0.2},
        receipts={"FeO": _receipt("FeO", basis="parent")},
    )

    resolution = resolve_activity_swap(
        fe_row,
        species="Fe",
        built_in_activity=0.4,
        activity_map=activity_map,
        temperature_K=1500.0,
        oxygen_channel="transport_headspace",
        pO2_exponent=0.0,
        activity_exponent=1.0,
    )

    assert resolution.disposition is ActivitySwapFlag.SKIPPED_PSEUDO_SATURATION


@pytest.mark.parametrize("field", ["basis", "dependency"])
def test_unhashable_receipt_field_skips(field):
    receipt = replace(_receipt(), **{field: []})
    swaps = ActivitySwapMap({"NaO0.5": 0.2}, {"NaO0.5": receipt})
    assert _evaluate(_row(), built_in=0.4, activity_map=swaps).pressure_Pa == 40.0
    assert swaps.diagnostics[0]["disposition"] == ActivitySwapFlag.SKIPPED_RECEIPT_INVALID.value
    assert swaps.diagnostic_payload()["skipped_pairs"] == 1


@pytest.mark.parametrize("pack", ["openimcc:vaporock-raw", "openimcc:unknown", "measured-activity: "])
def test_unverified_provider_skips(pack):
    swaps = ActivitySwapMap({"NaO0.5": 0.2}, {"NaO0.5": _receipt(provider_pack=pack)})
    _evaluate(_row(), built_in=0.4, activity_map=swaps)
    assert swaps.diagnostics[0]["disposition"] == ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER.value


@pytest.mark.parametrize("value", [1e200, 1e-200, 1e154])
def test_failed_alternate_keeps_builtin(value):
    row = _row(exponent=2.0)
    swaps = ActivitySwapMap({"NaO0.5": value}, {"NaO0.5": _receipt()})
    expected = _evaluate(row, built_in=0.5, activity_map=None)
    assert expected.pressure_Pa == 25.0
    assert _evaluate(row, built_in=0.5, activity_map=swaps) == expected
    assert swaps.diagnostic_payload()["skipped_pairs"] == 1
    pair, = swaps.diagnostics
    assert pair["detail"]
    assert pair["pressure_provider_Pa"] is pair["delta_pressure_Pa"] is None
    with pytest.raises(OverflowError):
        _evaluate(row, built_in=1e200, activity_map=swaps)


@pytest.mark.parametrize("reference_kind", ["standard_pressure", "compiled_catalog"])
def test_no_map_keeps_legacy_named_channel_result(reference_kind):
    row = _row(pO2_exponent=-0.5, oxygen_channel="transport_headspace")
    inputs = dict(
        activity_callback=lambda: 0.4,
        oxygen_channels_bar={"transport_headspace": 5e-31},
        reference_pressure_kind=reference_kind,
        reference_pressure_Pa=100.0,
        species="Na",
    )
    default = evaluate_gas_row_Pa(row, 1500.0, **inputs, activity_map=None)
    assert default.extrapolation_notice is None
    swaps = ActivitySwapMap({"NaO0.5": 0.4}, {"NaO0.5": _receipt()}, {"transport_headspace": "imposed"})
    paired = evaluate_gas_row_Pa(row, 1500.0, **inputs, activity_map=swaps)
    assert swaps.diagnostics[0]["disposition"] == ActivitySwapFlag.ADMITTED.value
    assert paired.extrapolation_notice["reason"] == "pO2_outside_evaluator_band"
    assert paired._replace(extrapolation_notice=None) == default


def _metal_pair(provider, metal, temperature, activity=0.37, *, receipt_temperature=None):
    from engines.builtin.vapor_pressure import _record_activity_swap_reference
    from tests.chemistry.test_builtin_vapor_pressure_provider import _request_for_oxide_at_T_K

    catalog = provider._vapour_rail_catalog
    reference = _record_activity_swap_reference(ActivitySwapMap({}, {}), catalog, metal)
    row = provider._vapor_pressure_data["metals"].get(metal)
    if row is None:
        row = provider._vapor_pressure_data["oxide_vapors"][metal]
    oxide = row["parent_oxide"]
    if reference is None:
        # Fe's dormant pseudo-fit has no source reaction.
        component, receipt = oxide, _receipt(oxide)
    else:
        reaction, basis, _ = reference
        declaration = reaction["activity_input"]
        component = declaration["component_id"]
        # Rows without a physical declaration must refuse the exact producer
        # handshake. Do not manufacture an admissible physical reference.
        state = reaction.get("thermodynamic_standard_state", declaration["standard_state"])
        receipt = _receipt(
            component, basis=basis, phase=state["phase"],
            temperature_K=temperature if receipt_temperature is None else receipt_temperature,
            standard_state={**state, "component_id": component},
        )
    request = _request_for_oxide_at_T_K(oxide, temperature)
    swaps = ActivitySwapMap(
        {component: activity}, {component: receipt},
        {"intrinsic_melt": "imposed", "transport_headspace": "imposed"},
    )
    controls = {
        **request.control_inputs,
        "high_t_melt_activity": "constant_gamma",
    }
    baseline = provider.dispatch(replace(request, control_inputs=controls)).diagnostic
    result = provider.dispatch(
        replace(request, control_inputs={**controls, "_activity_swap_map": swaps})
    )
    assert result.diagnostic["vapor_pressures_Pa"][metal] == baseline["vapor_pressures_Pa"][metal]
    default = baseline["vapor_pressure_numerator_provenance"][metal]
    published = result.diagnostic["vapor_pressure_numerator_provenance"][metal]
    assert published["P_eq_Pa"] == default["P_eq_Pa"]
    assert published["activity_factor"] == default["activity_factor"]
    pairs = [r for r in swaps.diagnostics if r["species"] == metal]
    assert len(pairs) == 1, (metal, temperature, result.status)
    return pairs[0], result.diagnostic


def test_all_metal_reactions_follow_executed_pressure_rail(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    cases = [("Ca2", 1950.0)]  # Compiled metal dimer on the CaO reference.
    for metal, data in provider._vapor_pressure_data["metals"].items():
        if data.get("consumer_status") == "inactive":
            continue
        boiling = data["boiling_point_C"] + 273.15
        cases.extend([(metal, boiling - 10), (metal, boiling + 10)])

    expected = {
        "condensed_raoult_psat": ActivitySwapFlag.SKIPPED_EXECUTED_RAIL_UNSUPPORTED,
        "gas_fugacity": ActivitySwapFlag.ADMITTED,
        "liquid_oxide_standard_reaction": ActivitySwapFlag.SKIPPED_REFERENCE_UNDECLARED,
        "compiled": ActivitySwapFlag.ADMITTED,
    }
    seen = set()
    for metal, temperature in cases:
        pair, diagnostic = _metal_pair(provider, metal, temperature)
        provenance = diagnostic["vapor_pressure_numerator_provenance"][metal]
        rail = "compiled" if "P_reference_model_Pa" in provenance else provenance["pressure_rail"]
        seen.add(rail)
        assert pair["disposition"] == expected[rail].value, (metal, temperature, pair)
        if rail == "condensed_raoult_psat":
            assert pair["reaction_id"] is None
        else:
            selected = provider._vapour_rail_catalog.species[metal].source_reaction_id
            assert pair["reaction_id"] == selected
        if expected[rail] is ActivitySwapFlag.ADMITTED:
            assert pair["pressure_provider_Pa"] > 0
            assert pair["pressure_builtin_Pa"] == provenance["P_eq_Pa"]
            if rail == "gas_fugacity":
                assert provenance["metal_standard_state"] == "gas"
            if metal == "Ca2":
                assert pair["activities"]["consumed"] == 0.37
                evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train(
                    metal, process_phase=None
                )
                alternate = evaluator.evaluate(temperature, source_activity=0.37, pO2_bar=1e-9)
                assert pair["pressure_provider_Pa"] == alternate.pressure_pa
                assert pair["delta_pressure_Pa"] != 0
                assert pair["delta_pressure_Pa"] == alternate.pressure_pa - provenance["P_eq_Pa"]
        else:
            assert pair["delta_pressure_Pa"] is None
    assert seen == expected.keys()


@pytest.mark.parametrize("component,basis", [("Na2O", "parent"), ("NaO0.5", "single_cation")])
@pytest.mark.parametrize("temperature", [None, math.nan, math.inf, 10**400])
def test_unavailable_receipt_temperature_has_specific_skip(component, basis, temperature):
    receipt = _receipt(
        component, basis=basis, provider_mu0_J_per_mol=0.0, reference_mu0_J_per_mol=0.0,
    )
    swaps = ActivitySwapMap(
        {component: 0.04}, {component: replace(receipt, temperature_K=temperature)},
    )
    _evaluate(_row(), built_in=0.7, activity_map=swaps)
    pair, = swaps.diagnostics
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE.value
    assert pair["detail"] == "receipt temperature is missing or non-finite"


@pytest.mark.parametrize("receipt_temperature", [1000.0, math.inf, math.nan])
def test_ca2_requires_matching_finite_receipt_temperature(vapor_pressure_data, receipt_temperature):
    pair, _ = _metal_pair(
        BuiltinVaporPressureProvider(vapor_pressure_data), "Ca2", 1950.0,
        receipt_temperature=receipt_temperature,
    )
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_STANDARD_STATE_CORRECTION_UNAVAILABLE.value
    assert pair["detail"] == (
        "receipt temperature does not match the evaluated row"
        if receipt_temperature == 1000.0 else "receipt temperature is missing or non-finite"
    )
    assert pair["pressure_provider_Pa"] is pair["delta_pressure_Pa"] is None


def test_compiled_ca2_floor_cannot_hide_activity_underflow(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    pair, diagnostic = _metal_pair(provider, "Ca2", 1950.0, activity=1e-200)
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID.value
    assert "activity_factor" in pair["detail"]
    assert pair["delta_pressure_Pa"] is None
    assert diagnostic["vapor_pressures_Pa"]["Ca2"] == pair["pressure_builtin_Pa"]


def test_condensed_ca_has_no_gas_reaction(vapor_pressure_data):
    pair, _ = _metal_pair(BuiltinVaporPressureProvider(vapor_pressure_data), "Ca", 1650)
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_EXECUTED_RAIL_UNSUPPORTED.value
    assert pair["reaction_id"] is pair["delta_pressure_Pa"] is None


def test_gas_mg_carries_ellingham_exposure(vapor_pressure_data):
    pair, diagnostic = _metal_pair(BuiltinVaporPressureProvider(vapor_pressure_data), "Mg", 2650)
    assert pair["disposition"] == ActivitySwapFlag.ADMITTED.value
    notice = diagnostic["ellingham_extrapolated_beyond_fit_range_K"]["Mg"]
    assert pair["row_disposition"] == "out_of_range"
    assert pair["exposure"]["extrapolation_notice"] == notice


def test_compiled_alternate_exception_is_local_to_pair():
    def evaluate(temperature, *, source_activity, pO2_bar):
        if source_activity == 0.2:
            raise RuntimeError("alternate refused")
        return SimpleNamespace(pressure_pa=40.0, out_of_range=False, status=None, acquisition_flag=None)

    row = SimpleNamespace(
        evaluate=evaluate, pressure_observable="equilibrium_partial_pressure", **_row()
    )
    swaps = ActivitySwapMap({"NaO0.5": 0.2}, {"NaO0.5": _receipt()})
    swaps._set_row_reference("Na", row.source_reactions[0], "single_cation", {})
    assert _evaluate(row, built_in=0.4, activity_map=swaps).pressure_Pa == 40.0
    assert swaps.diagnostic_payload()["skipped_pairs"] == 1
    assert "alternate refused" in swaps.diagnostics[0]["detail"]
    with pytest.raises(RuntimeError, match="alternate refused"):
        _evaluate(row, built_in=0.2, activity_map=swaps)


@pytest.mark.parametrize("temperature", [1500.0, 1800.0, 2000.0])
def test_openimcc_requires_the_loaded_bridge_digest(vapor_pressure_data, temperature):
    from tests.test_high_t_melt_activity import BASE_MELT_MOL, _request

    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    request = _request(BASE_MELT_MOL, temperature, high_t_melt_activity="openimcc")
    authority = provider.dispatch(request).diagnostic.get("high_t_melt_activity")
    if temperature == 1500.0:
        assert authority is None
        digest = openimcc_bridge._pack_digest(
            openimcc_bridge._load_pack(openimcc_bridge.DEFAULT_BACKEND_PACK_NAME)
        )
        matching = ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER
    else:
        digest = authority["openimcc_pack_digest"]
        matching = ActivitySwapFlag.ADMITTED
    for identity, expected in (
        (digest, matching),
        (digest + "x", ActivitySwapFlag.SKIPPED_FORBIDDEN_PROVIDER),
    ):
        swaps = ActivitySwapMap(
            {"MgO": 0.37},
            {"MgO": _receipt(
                "MgO", phase="crystalline", temperature_K=temperature,
                provider_pack=f"openimcc:{identity}",
            )},
            {"intrinsic_melt": "imposed"},
        )
        controls = {**request.control_inputs, "_activity_swap_map": swaps}
        provider.dispatch(replace(request, control_inputs=controls))
        pair, = [row for row in swaps.diagnostics if row["species"] == "Mg"]
        assert pair["disposition"] == expected.value


@pytest.mark.parametrize("field", [f.name for f in fields(ActivityReceipt)])
@pytest.mark.parametrize("value", [[], None, math.inf, True, False, np.bool_(True), np.bool_(False)])
def test_every_required_receipt_operand_fails_closed(field, value):
    receipt = _receipt(
        "Na2O", basis="parent", temperature_K=1500.0,
        provider_mu0_J_per_mol=0.0, reference_mu0_J_per_mol=0.0,
    )
    swaps = ActivitySwapMap({"Na2O": 0.04}, {"Na2O": replace(receipt, **{field: value})})
    assert _evaluate(_row(), built_in=0.4, activity_map=swaps).pressure_Pa == 40.0
    assert swaps.diagnostic_payload()["skipped_pairs"] == 1
    assert swaps.diagnostics[0]["delta_pressure_Pa"] is None


@pytest.mark.parametrize("value", [True, np.bool_(True)])
def test_boolean_numeric_inputs_are_not_unit_values(value):
    from simulator.vapour_rail.activity import StandardStateIdentity

    state = _state(reference_pressure_bar=value)
    for standard_state in (state, StandardStateIdentity(**state)):
        receipt = replace(_receipt(), standard_state=standard_state)
        swaps = ActivitySwapMap({"NaO0.5": 0.2}, {"NaO0.5": receipt})
        _evaluate(_row(), built_in=0.4, activity_map=swaps)
        assert swaps.diagnostic_payload()["skipped_pairs"] == 1
    swaps = ActivitySwapMap({"NaO0.5": value}, {"NaO0.5": _receipt()})
    _evaluate(_row(), built_in=0.4, activity_map=swaps)
    assert swaps.diagnostics[0]["disposition"] == ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID.value


def test_compiled_ca2_extrapolation_cannot_mask_a_pressure_floor(vapor_pressure_data):
    provider = BuiltinVaporPressureProvider(vapor_pressure_data)
    evaluator = provider._vapour_rail_catalog.evaluator_for_hot_train("Ca2", process_phase=None)
    original = evaluator.evaluate(1500.0, source_activity=1e-155, pO2_bar=1e-9)
    assert original.out_of_range
    assert original.status == evaluator.out_of_range_status
    assert original.pressure_pa == math.nextafter(0.0, math.inf)
    pair, diagnostic = _metal_pair(provider, "Ca2", 1500.0, activity=1e-155)
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID.value
    assert "numerical_underflow_floor" in pair["detail"]
    assert pair["delta_pressure_Pa"] is None
    assert diagnostic["vapor_pressures_Pa"]["Ca2"] == pair["pressure_builtin_Pa"]


def test_invalid_standard_state_conversion_is_a_counted_skip():
    from simulator.vapour_rail.activity import StandardStateIdentity

    state = StandardStateIdentity(**_state(reference_pressure_bar=[]))
    swaps = ActivitySwapMap({"NaO0.5": 0.2}, {"NaO0.5": replace(_receipt(), standard_state=state)})
    assert _evaluate(_row(), built_in=0.4, activity_map=swaps).pressure_Pa == 40.0
    assert swaps.diagnostic_payload()["skipped_pairs"] == 1
    assert swaps.diagnostics[0]["disposition"] == ActivitySwapFlag.SKIPPED_RECEIPT_INVALID.value
    assert "TypeError" in swaps.diagnostics[0]["detail"]


def test_fresh_activity_seam_does_not_load_melt_engines():
    subprocess.run([sys.executable, "-c", f"""
import sys
from simulator.chemistry.openvapour import evaluate_gas_row_Pa
from simulator.chemistry.activity_swap import ActivityReceipt, ActivitySwapMap

def check():
    loaded = [m for m in sys.modules if m == 'simulator.melt_backend' or m.startswith('simulator.melt_backend.')]
    assert not loaded, loaded

check()
for phase, expected in [('liquid', 'admitted'), ('crystalline', 'phase_mismatch')]:
    receipt = ActivityReceipt('measured-activity:fixture', 'NaO0.5', phase, {_state()!r}, 'single_cation', temperature_K=1500.0)
    swaps = ActivitySwapMap({{'NaO0.5': 0.2}}, {{'NaO0.5': receipt}})
    evaluate_gas_row_Pa({_row()!r}, 1500.0, activity_callback=lambda: 0.4,
                        oxygen_channels_bar={{}}, reference_pressure_kind='standard_pressure',
                        reference_pressure_Pa=100.0, species='Na', activity_map=swaps)
    assert swaps.diagnostics[0]['disposition'] == expected
    check()

import simulator.vapour_rail as rail
assert set(rail.__all__) <= set(dir(rail))
check()
inputs = dict(activity_callback=lambda: 0.4, reference_pressure_Pa=100.0,
              reference_pressure_kind='standard_pressure',
              oxygen_channels_bar={{'intrinsic_melt': 0.1, 'pO2': 0.1}})
named = evaluate_gas_row_Pa({_row(pO2_exponent=-0.5, oxygen_channel="intrinsic_melt")!r},
                            1500.0, species='Na', **inputs)
assert named.pO2_scaled
check()
sio = evaluate_gas_row_Pa({{}}, 1500.0, species='SiO',
                          sio_reference_fallback_bar=1.0, **inputs)
assert sio.pO2_scaled
check()

import simulator
from simulator import PyrolysisSimulator
assert PyrolysisSimulator is simulator.core.PyrolysisSimulator
for name in simulator.__all__:
    assert getattr(simulator, name) is getattr(simulator.core, name)
"""], check=True)


@pytest.mark.parametrize(
    "activity, log_reference, expected_pressure",
    [(0.5, 2.0, 25.0), (1e200, -300.0, 1e100)],
)
def test_compiled_identity_swap_without_linear_factor(
    vapor_pressure_data, activity, log_reference, expected_pressure,
):
    from engines.builtin.vapor_pressure import _record_activity_swap_reference

    catalog = BuiltinVaporPressureProvider(vapor_pressure_data)._vapour_rail_catalog
    evaluator = catalog.evaluator_for_hot_train("Ca2", process_phase=None)
    # A constant Antoine reference isolates log10(P/Pa) = A + 2 log10(a).
    row = replace(
        evaluator, reaction_terms=(), pO2_exponent=0.0, activity_exponent=2.0,
        reference_model=replace(
            evaluator.reference_model, evaluator_family="antoine",
            coefficients={"A": log_reference, "B": 0.0, "C": 0.0},
        ),
    )
    swaps = ActivitySwapMap(
        {"CaO": activity}, {"CaO": _receipt("CaO", phase="crystalline", temperature_K=1950.0)},
    )
    _record_activity_swap_reference(swaps, catalog, "Ca2")
    inputs = dict(
        species="Ca2", activity_callback=lambda: activity,
        oxygen_channels_bar={"intrinsic_melt": 0.1},
        reference_pressure_kind="compiled_catalog",
    )
    default = evaluate_gas_row_Pa(row, 1950.0, **inputs)
    assert default.pressure_Pa == pytest.approx(expected_pressure)
    assert default.activity_factor == 1.0
    paired = evaluate_gas_row_Pa(row, 1950.0, **inputs, activity_map=swaps)
    pair, = swaps.diagnostics
    assert pair["disposition"] == ActivitySwapFlag.ADMITTED.value
    assert pair["delta_pressure_Pa"] == 0.0
    assert paired == default


def test_compiled_oxygen_factor_underflow_is_a_skip(vapor_pressure_data):
    from engines.builtin.vapor_pressure import _record_activity_swap_reference

    catalog = BuiltinVaporPressureProvider(vapor_pressure_data)._vapour_rail_catalog
    evaluator = catalog.evaluator_for_hot_train("Ca2", process_phase=None)
    # Exercise the compiled scalar O2 fallback with a power that underflows
    # even though the log-space evaluator can return a positive pressure.
    row = replace(evaluator, reaction_terms=(), pO2_exponent=2.0)
    swaps = ActivitySwapMap(
        {"CaO": 0.2}, {"CaO": _receipt("CaO", phase="crystalline", temperature_K=1950.0)},
        {"intrinsic_melt": "imposed"},
    )
    _record_activity_swap_reference(swaps, catalog, "Ca2")
    result = evaluate_gas_row_Pa(
        row, 1950.0, species="Ca2", activity_callback=lambda: 0.4,
        oxygen_channels_bar={"intrinsic_melt": 1e-200},
        reference_pressure_kind="compiled_catalog", activity_map=swaps,
    )
    pair, = swaps.diagnostics
    assert result.pressure_Pa == pair["pressure_builtin_Pa"] > 0
    assert pair["disposition"] == ActivitySwapFlag.SKIPPED_ACTIVITY_INVALID.value
    assert "oxygen_factor" in pair["detail"]
