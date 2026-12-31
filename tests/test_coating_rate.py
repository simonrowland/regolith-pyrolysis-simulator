from __future__ import annotations


def test_wall_lifespan_uses_net_signed_substrate_deposition():
    from simulator.runner import _wall_fouling_lifespan_report

    report = _wall_fouling_lifespan_report(
        per_campaign_by_segment_species_kg={"wall": {"Si": -0.03, "FeSi": 0.08}},
        existing_by_segment_species_kg={},
    )
    assert report["wall_deposit_kg_per_campaign"] == pytest.approx(0.05)

import copy
import hashlib
import json

import pytest

from simulator.accounting.queries import wall_deposit_candidate_for_surface_kg
from simulator.coating_rate import continuous_wall_deposition_flux
from simulator.condensation import (
    CondensationModel,
    DepositionInputRefusal,
    VAPOR_PRESSURE_DATA,
    WallSaturationPressureRefusal,
    _series_resistance_deposition_flux_mol_m2_s,
    _wall_deposition_driving_pressure_pa,
)
from simulator.core import CondensationTrain
from simulator.runner import (
    PyrolysisRun,
    _wall_deposit_rate_from_delta,
    _with_wall_deposit_rate_diagnostics,
)
from simulator.state import HourSnapshot, PipeSegment


def test_continuous_rate_matches_design_example_components() -> None:
    collision_coefficient = 3.1e-6 / 3.0
    sticking = 0.6
    gas_resistance = (1.86e-6 / 1.8e-6 - 1.0) / (
        sticking * collision_coefficient
    )

    rate = continuous_wall_deposition_flux(
        bulk_pressure_pa=3.0,
        equilibrium_pressure_pa=1.0,
        collision_coefficient_mol_m2_s_pa=collision_coefficient,
        sticking_coefficient=sticking,
        gas_resistance_pa_m2_s_mol=gas_resistance,
        wall_temperature_K=1123.15,
    )

    assert rate.collision_mol_m2_s == pytest.approx(3.1e-6)
    assert rate.stuck_mol_m2_s == pytest.approx(1.8e-6)
    assert rate.reevaporated_mol_m2_s == pytest.approx(0.6e-6)
    assert rate.net_mol_m2_s == pytest.approx(1.2e-6)


def test_continuous_rate_limiting_cases() -> None:
    common = {
        "bulk_pressure_pa": 4.0,
        "equilibrium_pressure_pa": 1.0,
        "collision_coefficient_mol_m2_s_pa": 2.0e-6,
        "wall_temperature_K": 1000.0,
    }
    free = continuous_wall_deposition_flux(
        **common,
        sticking_coefficient=0.5,
        gas_resistance_pa_m2_s_mol=0.0,
    )
    transport_limited = continuous_wall_deposition_flux(
        **common,
        sticking_coefficient=0.5,
        gas_resistance_pa_m2_s_mol=1.0e9,
    )
    non_sticking = continuous_wall_deposition_flux(
        **common,
        sticking_coefficient=0.0,
        gas_resistance_pa_m2_s_mol=0.0,
    )
    equilibrium = continuous_wall_deposition_flux(
        **{**common, "equilibrium_pressure_pa": 4.0},
        sticking_coefficient=0.5,
        gas_resistance_pa_m2_s_mol=0.0,
    )

    assert free.net_mol_m2_s == pytest.approx(3.0e-6)
    assert 0.0 < transport_limited.net_mol_m2_s < free.net_mol_m2_s
    assert non_sticking.net_mol_m2_s == 0.0
    assert equilibrium.net_mol_m2_s == pytest.approx(0.0)


def test_hot_wall_na_alpha_one_without_zero_equilibrium_pressure_still_has_no_flux():
    common = {
        "species": "Na",
        "P_local_pa": 1.0,
        "T_surface_K": 1500.0,
        "alpha_s": 1.0,
        "regime_factor": 1.0,
        "T_gas_K": 1500.0,
        "vapor_pressure_data": copy.deepcopy(VAPOR_PRESSURE_DATA),
    }

    inert_surface = _series_resistance_deposition_flux_mol_m2_s(**common)
    reactive_upper_bound = _series_resistance_deposition_flux_mol_m2_s(
        **common,
        wall_surface_state={"alpha_s": 1.0, "P_eq_Pa": 0.0},
    )

    assert inert_surface == 0.0
    assert reactive_upper_bound > 0.0


def test_wall_surface_boolean_equilibrium_pressure_is_typed_refusal():
    with pytest.raises(
        DepositionInputRefusal,
        match='wall_surface_state.P_eq_Pa',
    ):
        _series_resistance_deposition_flux_mol_m2_s(
            'Na',
            0.5,
            1500.0,
            1.0,
            regime_factor=1.0,
            wall_surface_state={'alpha_s': 1.0, 'P_eq_Pa': True},
        )


def test_continuous_rate_accepts_distinct_reevaporation_flux() -> None:
    rate = continuous_wall_deposition_flux(
        bulk_pressure_pa=3.0,
        equilibrium_pressure_pa=1.0,
        collision_coefficient_mol_m2_s_pa=1.0e-6,
        sticking_coefficient=0.5,
        gas_resistance_pa_m2_s_mol=0.0,
        wall_temperature_K=1200.0,
        reevaporation_flux_mol_m2_s=0.2e-6,
    )

    assert rate.stuck_mol_m2_s == pytest.approx(1.5e-6)
    assert rate.reevaporated_mol_m2_s == pytest.approx(0.2e-6)
    assert rate.net_mol_m2_s == pytest.approx(1.3e-6)


def test_zero_sticking_preserves_explicit_reevaporation() -> None:
    rate = continuous_wall_deposition_flux(
        bulk_pressure_pa=3.0,
        equilibrium_pressure_pa=1.0,
        collision_coefficient_mol_m2_s_pa=1.0e-6,
        sticking_coefficient=0.0,
        gas_resistance_pa_m2_s_mol=5.0e5,
        wall_temperature_K=1200.0,
        reevaporation_flux_mol_m2_s=4.0e-7,
    )

    assert rate.stuck_mol_m2_s == 0.0
    assert rate.reevaporated_mol_m2_s == pytest.approx(4.0e-7)
    assert rate.net_mol_m2_s == pytest.approx(-4.0e-7)


def test_production_series_resistance_exports_rate_decomposition() -> None:
    diagnostic: dict[str, float] = {}
    flux = _series_resistance_deposition_flux_mol_m2_s(
        "SiO",
        100.0,
        1500.0,
        0.7,
        pipe_diameter_m=0.12,
        stir_factor=1.0,
        regime_factor=0.0,
        T_gas_K=1700.0,
        overhead_pressure_pa=1000.0,
        wall_pO2_Pa=1.0e-4,
        diagnostic_out=diagnostic,
    )

    assert diagnostic["net_mol_m2_s"] == pytest.approx(flux)
    assert diagnostic["stuck_mol_m2_s"] - diagnostic[
        "reevaporated_mol_m2_s"
    ] == pytest.approx(flux)
    assert diagnostic["wall_temperature_K"] == 1500.0


def test_cold_wall_below_certified_antoine_range_deposits() -> None:
    vapor_pressure_data = copy.deepcopy(VAPOR_PRESSURE_DATA)
    fe_antoine = vapor_pressure_data["metals"]["Fe"]["pure_component_antoine"]
    fe_antoine["source_certified_range_K"] = [1800.0, 3100.0]
    fe_antoine["extrapolation_policy"] = "refuse"
    diagnostic: dict[str, object] = {}

    flux = _series_resistance_deposition_flux_mol_m2_s(
        "Fe",
        100.0,
        900.0,
        0.7,
        regime_factor=1.0,
        T_gas_K=1700.0,
        vapor_pressure_data=vapor_pressure_data,
        diagnostic_out=diagnostic,
    )

    assert flux > 0.0
    assert diagnostic["net_mol_m2_s"] == pytest.approx(flux)
    assert diagnostic["wall_saturation_pressure_pa"] > 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is False
    assert diagnostic["wall_saturation_pressure_notice"]["authority_level"] == "extrapolated"

    model = CondensationModel(
        CondensationTrain.create_default(),
        vapor_pressure_data=vapor_pressure_data,
        wall_temperature_C=626.85,
    )
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        gas_temperature_C=1426.85,
        campaign_name="C0",
    )
    segment = PipeSegment(
        name="cold_fe_test",
        upstream_stage="stage_0",
        downstream_stage="stage_1",
        wall_temperature_C=626.85,
        length_m=1.0,
        inner_diameter_m=0.12,
    )
    wall_deposit_kg = wall_deposit_candidate_for_surface_kg(
        model,
        species="Fe",
        rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C["Fe"],
        melt_temperature_C=1700.0,
        wall_temperature_C=segment.wall_temperature_C,
        surface_area_m2=segment.surface_area_m2,
        segment=segment,
    )

    assert wall_deposit_kg > 0.0


def test_hot_wall_above_certified_antoine_range_is_status_bearing() -> None:
    vapor_pressure_data = copy.deepcopy(VAPOR_PRESSURE_DATA)
    fe_antoine = vapor_pressure_data["metals"]["Fe"]["pure_component_antoine"]
    fe_antoine["source_certified_range_K"] = [1800.0, 3100.0]
    fe_antoine["extrapolation_policy"] = "refuse"
    diagnostic: dict[str, object] = {}

    flux = _series_resistance_deposition_flux_mol_m2_s(
        "Fe",
        100.0,
        3200.0,
        0.7,
        regime_factor=1.0,
        T_gas_K=3200.0,
        vapor_pressure_data=vapor_pressure_data,
        diagnostic_out=diagnostic,
    )

    assert flux == pytest.approx(0.0)
    assert diagnostic["wall_saturation_pressure_refused"] is False
    assert diagnostic["wall_saturation_pressure_pa"] > 100.0
    assert diagnostic["wall_saturation_pressure_notice"]["authority_level"] == "extrapolated"
    assert diagnostic["wall_saturation_pressure_notice"]["valid_range_K"] == [1800.0, 3100.0]

    model = CondensationModel(
        CondensationTrain.create_default(),
        vapor_pressure_data=vapor_pressure_data,
        wall_temperature_C=2926.85,
    )
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Fe": 1.0},
        gas_temperature_C=2926.85,
        campaign_name="C0",
    )
    unavailable = wall_deposit_candidate_for_surface_kg(
        model,
        species="Fe",
        rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C["Fe"],
        melt_temperature_C=2926.85,
        wall_temperature_C=2926.85,
        surface_area_m2=1.0,
    )
    assert unavailable == 0.0
    pressure_notice = model.last_sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]["Fe"]["default_pipe"]
    assert pressure_notice["authority_level"] == "extrapolated"
    assert pressure_notice["temperature_K"] == 3200.0
    model.pipe_segments = [
        PipeSegment("hot", "melt", "stage_1", 2926.85, 1.0, 0.12)
    ]
    assert model._wall_deposit_candidates_by_segment_kg(
        species="Fe", rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C["Fe"],
        melt_temperature_C=2926.85, supply_by_segment_kg={"hot": 1.0},
    ) == {}
    assert model.last_wall_deposition_rate_shadow_candidate["hot"]["Fe"]["wall_saturation_pressure_notice"] == pressure_notice


@pytest.mark.parametrize("invalid_data", [
    None, "pure_component_antoine", "antoine", "above_range_antoine",
])
def test_source_reaction_without_wall_sidecar_marks_but_invalid_fit_refuses(
    monkeypatch, invalid_data,
) -> None:
    from simulator.condensation import _species_vapor_data

    species = "SiO"
    source_data = copy.deepcopy(_species_vapor_data(species))
    assert source_data["fit_target"] == "standard_reaction_term"
    assert "pure_component_antoine" not in source_data
    if invalid_data == "pure_component_antoine":
        source_data["pure_component_antoine"] = {"A": 1.0, "B": "invalid", "C": 0.0}
    elif invalid_data in {"antoine", "above_range_antoine"}:
        source_data["antoine"]["B"] = "invalid"
        if invalid_data == "above_range_antoine":
            source_data["source_certified_range_K"] = [1000.0, 2000.0]
    monkeypatch.setattr(
        "simulator.condensation._species_vapor_data", lambda *a, **k: source_data
    )
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={species: 1.0},
        gas_temperature_C=1800.0, campaign_name="C0",
    )
    kwargs = dict(
        species=species, rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C[species],
        melt_temperature_C=1800.0, wall_temperature_C=1800.0,
        surface_area_m2=1.0,
    )
    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation

    expected = resolve_wall_saturation(
        source_data, species_id=species, T_K=2073.15, pO2_Pa=None,
    )
    candidate = wall_deposit_candidate_for_surface_kg(model, **kwargs)
    # d-402 uses the wall-reaction equilibrium; malformed legacy source-fit
    # coefficients do not change its pressure or erase the unknown-pO2 flag.
    # At 2073.15 K the pO2-free Psat exceeds the 100 Pa parcel pressure, so
    # the physical result is a clean zero candidate, not a full-pressure sink.
    assert isinstance(candidate, float) and candidate == 0.0
    diagnostic = model.last_wall_deposition_rate_shadow_candidate[
        "default_pipe"
    ][species]
    assert diagnostic["wall_saturation_pressure_pa"] == pytest.approx(
        expected.pressure_Pa
    )
    assert expected.pressure_Pa > diagnostic["species_partial_pressure_pa"]
    assert diagnostic["supersaturated"] is False
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["reason"] == "wall_pO2_unknown_pO2_free_route_used"
    assert notice["authority_level"] == "status_bearing"
    assert species not in model.last_sticking_alpha_provenance_notice.get(
        "wall_saturation_pressure_extrapolations_by_species", {}
    )
    assert diagnostic["surface"]["wall_temperature_K"] == pytest.approx(2073.15)


def test_sio_legacy_antoine_pole_is_not_the_wall_refusal(monkeypatch) -> None:
    from simulator.condensation import _species_vapor_data

    source_data = copy.deepcopy(_species_vapor_data("SiO"))
    source_data["antoine"]["C"] = -2073.15
    assert source_data["fit_target"] == "standard_reaction_term"
    assert "pure_component_antoine" not in source_data
    monkeypatch.setattr(
        "simulator.condensation._species_vapor_data", lambda *a, **k: source_data
    )
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0, species_partial_pressures_mbar={"SiO": 1.0},
        gas_temperature_C=1800.0, campaign_name="C0",
    )

    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation

    expected = resolve_wall_saturation(
        source_data, species_id="SiO", T_K=2073.15, pO2_Pa=None,
    )
    candidate = wall_deposit_candidate_for_surface_kg(
        model, species="SiO", rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C["SiO"],
        melt_temperature_C=1800.0, wall_temperature_C=1800.0,
        surface_area_m2=1.0,
    )
    assert isinstance(candidate, float) and candidate == 0.0
    diagnostic = model.last_wall_deposition_rate_shadow_candidate[
        "default_pipe"
    ]["SiO"]
    assert diagnostic["wall_saturation_pressure_pa"] == pytest.approx(
        expected.pressure_Pa
    )
    assert diagnostic["supersaturated"] is False
    assert diagnostic["wall_saturation_pressure_notice"]["reason"] == (
        "wall_pO2_unknown_pO2_free_route_used"
    )


@pytest.mark.parametrize(("field", "value"), [
    ("rate_kg_hr", float("nan")),
    ("rate_kg_hr", float("inf")),
    ("surface_area_m2", float("nan")),
    ("regime_factor", float("nan")),
    ("pure_component_antoine.B", None),
    ("pure_component_antoine", 0.0),
])
def test_unavailable_wall_saturation_does_not_hide_invalid_input(field, value) -> None:
    from simulator.condensation import DepositionInputRefusal

    data = copy.deepcopy(VAPOR_PRESSURE_DATA)
    data["metals"]["Fe"]["pure_component_antoine"].update(
        source_certified_range_K=[1800.0, 3100.0], extrapolation_policy="refuse"
    )
    if field == "pure_component_antoine.B":
        del data["metals"]["Fe"]["pure_component_antoine"]["B"]
    elif field == "pure_component_antoine":
        data["metals"]["Fe"]["pure_component_antoine"]["A"] = value
    model = CondensationModel(CondensationTrain.create_default(), vapor_pressure_data=data)
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0, species_partial_pressures_mbar={"Fe": 1.0},
        gas_temperature_C=2926.85, campaign_name="C0",
    )
    kwargs = dict(
        species="Fe", rate_kg_hr=1.0, T_cond_C=1200.0,
        melt_temperature_C=2926.85, wall_temperature_C=2926.85,
        surface_area_m2=1.0,
    )
    if not field.startswith("pure_component_antoine"):
        kwargs[field] = value
    with pytest.raises(DepositionInputRefusal, match=field) as refused:
        wall_deposit_candidate_for_surface_kg(model, **kwargs)
    assert refused.value.terminal_refusal is True
    assert model.last_wall_deposition_rate_shadow_candidate == {}


def test_missing_wall_antoine_data_raises_typed_refusal(monkeypatch) -> None:
    monkeypatch.setattr(
        "simulator.condensation._species_vapor_data",
        lambda *args, **kwargs: {
            "total_source_certified_range_K": [1800.0, 3100.0]
        },
    )

    with pytest.raises(
        WallSaturationPressureRefusal,
        match="reason=antoine_data_unavailable",
    ):
        _wall_deposition_driving_pressure_pa(
            "Fe",
            100.0,
            900.0,
        )


@pytest.mark.parametrize(("alpha", "pressure", "reason"), [
    (-0.1, 1.0, "alpha_s"),
    ({"value": -0.1}, 1.0, "alpha_s"),
    (0.0, 1.0, "declared_zero_sticking_coefficient"),
    (0.0, None, "declared_zero_sticking_coefficient"),
    (0.7, 0.0, "computed_zero_species_partial_pressure"),
    (0.7, None, "P_local_pa"),
])
@pytest.mark.parametrize("unused_inputs_absent", [False, True])
def test_wall_zero_requires_declared_input_and_reports_its_source(
    alpha, pressure, reason, unused_inputs_absent,
):
    from simulator.condensation import DepositionInputRefusal

    model = CondensationModel(
        CondensationTrain.create_default(),
        materials={"wall_surfaces": {"interstage_duct": {
            "alpha_s_by_species": {"Fe": alpha},
        }}},
        wall_temperature_C=2926.85,
    )
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={} if pressure is None else {"Fe": pressure},
        gas_temperature_C=2926.85,
        campaign_name="C0",
    )
    if unused_inputs_absent:
        model.gas_temperature_C = None
        if alpha == 0.0:
            model.species_partial_pressures_mbar = {"Fe": -1.0}
    kwargs = dict(
        species="Fe", rate_kg_hr=1.0, T_cond_C=1200.0,
        melt_temperature_C=2926.85, wall_temperature_C=2926.85,
        surface_area_m2=1.0,
    )
    if reason in {"alpha_s", "P_local_pa"}:
        with pytest.raises(DepositionInputRefusal, match=reason):
            wall_deposit_candidate_for_surface_kg(model, **kwargs)
        assert model.last_wall_deposition_rate_shadow_candidate == {}
    else:
        assert wall_deposit_candidate_for_surface_kg(model, **kwargs) == 0.0
        rate = model.last_wall_deposition_rate_shadow_candidate["default_pipe"]["Fe"]
        assert rate["status"] == "computed"
        assert rate["zero_reason"] == reason
        assert rate["zero_source"]
        if pressure == 0.0:
            assert rate["zero_source"] == "species_partial_pressures_mbar"
        assert rate["mol_s"] == 0.0
        assert rate.get("wall_saturation_pressure_pa") is None
        assert rate["supersaturated"] is None
        assert rate["transport"] == {}


def test_missing_wall_alpha_record_refuses_before_zero(monkeypatch):
    from simulator.condensation import DepositionInputRefusal

    monkeypatch.setattr("simulator.condensation._wall_alpha_record", lambda *a, **k: {})
    model = CondensationModel(CondensationTrain.create_default())
    with pytest.raises(DepositionInputRefusal, match="no sticking coefficient recorded"):
        wall_deposit_candidate_for_surface_kg(
            model, species="Fe", rate_kg_hr=1.0, T_cond_C=1200.0,
            melt_temperature_C=2926.85, wall_temperature_C=2926.85,
            surface_area_m2=1.0,
        )
    assert model.last_wall_deposition_rate_shadow_candidate == {}


def test_unusable_wall_antoine_coefficients_raise_typed_refusal(
    monkeypatch,
) -> None:
    from simulator.condensation import DepositionInputRefusal

    monkeypatch.setattr(
        "simulator.condensation._species_vapor_data",
        lambda *args, **kwargs: {
            "pure_component_antoine": {"A": 1.0, "B": "invalid", "C": 0.0}
        },
    )

    with pytest.raises(
        DepositionInputRefusal,
        match="pure_component_antoine.B",
    ):
        _wall_deposition_driving_pressure_pa(
            "Fe",
            100.0,
            900.0,
        )


def test_committed_rate_projection_exports_mol_s_and_kg_h() -> None:
    by_segment, by_species = _wall_deposit_rate_from_delta(
        {"duct": {"SiO": 0.00456}},
        dt_h=24.0,
    )

    sio = by_segment["duct"]["SiO"]
    assert sio["kg_h"] == pytest.approx(0.00019)
    assert sio["mol_s"] > 0.0
    assert by_species == {"SiO": pytest.approx(0.00019)}


def test_serialized_rate_fields_preserve_committed_and_shadow_values() -> None:
    snapshot = HourSnapshot(
        wall_deposition_rate_shadow_candidate={
            "duct": {
                "SiO": {
                    "mol_s": 1.2e-6,
                    "available_supply_mol_s": 2.0e-6,
                    "uncapped_transport_capacity_mol_s": 1.2e-6,
                    "uncertainty": {
                        "p05_mol_s": None,
                        "p50_mol_s": 1.2e-6,
                        "p95_mol_s": None,
                    },
                    "authoritative_for_lifespan": False,
                }
            }
        }
    )
    row = _with_wall_deposit_rate_diagnostics(
        {"wall_deposit_delta_kg": {"duct": {"SiO": 0.00456}}},
        snapshot,
        dt_h=24.0,
    )

    assert row["wall_deposition_rate_committed"]["dt_h"] == 24.0
    assert row["wall_deposition_rate_committed"]["by_segment_species"][
        "duct"
    ]["SiO"]["kg_h"] == pytest.approx(0.00019)
    assert row["wall_deposition_rate_shadow_candidate"][
        "by_segment_species"
    ]["duct"]["SiO"]["mol_s"] == pytest.approx(1.2e-6)
    assert row["wall_deposition_rate_shadow_candidate"]["dt_h"] == 24.0
    assert row["wall_deposit_rate_by_species_kg_h"]["SiO"] == pytest.approx(
        0.00019
    )


def test_opt_in_diagnostics_are_golden_neutral() -> None:
    kwargs = {
        "feedstock_id": "lunar_mare_low_ti",
        "campaign": "C0",
        "hours": 1,
        "allow_fallback_vapor": True,
        "allow_unmeasured_alpha_fallback": True,
        "run_metadata_overrides": {
            "started_at_utc": "2026-07-19T00:00:00Z",
            "kernel_commit_sha": "t056-golden-neutral",
        },
    }
    baseline = PyrolysisRun(**kwargs).run()
    diagnostic = PyrolysisRun(
        **kwargs,
        include_wall_deposit_rate_diagnostics=True,
    ).run()

    assert "wall_deposition_rate_committed" not in baseline["final"]
    assert "wall_fouling_lifespan" not in baseline["final"]
    assert all(
        "wall_deposition_rate_committed" not in row
        and "wall_deposition_rate_shadow_candidate" not in row
        and "wall_deposit_rate_by_segment_species_kg_h" not in row
        and "wall_deposit_rate_by_species_kg_h" not in row
        for row in baseline["per_hour_summary"]
    )
    assert "wall_deposition_rate_committed" in diagnostic["final"]
    assert "wall_fouling_lifespan" in diagnostic["final"]
    assert all(
        "wall_deposition_rate_committed" in row
        and "wall_deposition_rate_shadow_candidate" in row
        and "wall_deposit_rate_by_segment_species_kg_h" in row
        and "wall_deposit_rate_by_species_kg_h" in row
        for row in diagnostic["per_hour_summary"]
    )

    stripped = copy.deepcopy(diagnostic)
    stripped["final"].pop("wall_deposition_rate_committed")
    lifespan = stripped["final"].pop("wall_fouling_lifespan")
    for row in stripped["per_hour_summary"]:
        row.pop("wall_deposition_rate_committed")
        row.pop("wall_deposition_rate_shadow_candidate")
        row.pop("wall_deposit_rate_by_segment_species_kg_h")
        row.pop("wall_deposit_rate_by_species_kg_h")

    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    assert deterministic_gate_payload(stripped) == deterministic_gate_payload(baseline)
    assert lifespan["input_basis"] == (
        "execution_local_committed_rate_per_campaign"
    )
    assert lifespan["authoritative_for_selection"] is False
    assert "campaigns_to_resinter" in lifespan
    assert "verdict" in lifespan


@pytest.mark.parametrize("include_diagnostics", [False, True])
def test_lunar_payload_preserves_extrapolated_mg_wall_pressure(
    include_diagnostics: bool,
) -> None:
    payload = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C0", hours=24,
        additives_kg={}, allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        include_wall_deposit_rate_diagnostics=include_diagnostics,
    ).run()

    refusal = payload.get("run_metadata", {}).get("refusal_diagnostic", {})
    surface = refusal.get("surface_backpressure", {})
    partials = surface.get("partial_pressures_Pa", {})
    assert payload["status"] == "ok", (
        f"status={payload.get('status')!r}; reason={payload.get('reason')!r}; "
        f"error={payload.get('error_message')!r}; "
        f"refusal={refusal.get('reason')!r}: {refusal.get('detail')!r}; "
        f"surface_residual={surface.get('residual_Pa')!r}; "
        f"surface_iterations={surface.get('iterations')!r}; "
        f"surface_O2_Pa={partials.get('O2')!r}"
    )
    assert len(payload["per_hour_summary"]) == 24
    pareto = payload["run_metadata"]["pressure_coating_pareto_diagnostic"]
    magnesium = pareto["by_species"]["Mg"]
    assert magnesium["status"] == "unavailable"
    # Mg is present in the latest vapor-series diagnostic, but this run has no
    # current committed wall-deposition quantity.
    assert magnesium["reason"] == "current_wall_deposition_quantity_unavailable"
    assert magnesium["authority_level"] == "extrapolated"
    records = magnesium["wall_saturation_pressure_extrapolations"]
    assert records
    assert all(record["authority_level"] == "extrapolated" for record in records.values())


def test_coating_diagnostic_default_output_is_byte_identical_to_golden() -> None:
    from tests.coating_golden import produce_coating_golden

    actual_bytes, engagement = produce_coating_golden()
    assert set(engagement) == {"engaged", "total_count", "by_hour"}
    assert isinstance(engagement["engaged"], bool)
    assert isinstance(engagement["total_count"], int)
    assert engagement["total_count"] >= 0
    assert engagement["engaged"] == (engagement["total_count"] > 0)

    # Rebaselined 2026-11-03 for t-1604. Stage D_AB is evaluated at
    # T_film = (T_gas,in + T_wall) / 2. The 24 h campaign and temperature
    # schedule is unchanged. Shuttle inventory, the capture consequence:
    # Na 0.007737103985195461 -> 0.003984164029366855 kg,
    # K 0.00037914086313704933 -> 0.0001666916220602682 kg.
    # Against a same-seat producer run of HEAD condensation.py
    # (sha256 a2fefbda3e1af48dc12b298ca020263d0bdce8d898d5b05cdc76e33874af7830)
    # the film-temperature payload changes 880 leaves and adds or drops
    # 103 leaves, all downstream of that capture. The committed pin
    # 5beb9b8a... is the studio-3 golden at 5a1129ddc, 106 commits before
    # HEAD, so this seat does not reproduce it before the film-temperature
    # change either.
    # Rebaselined 2026-10-28 for t-1452: the run-level engine-binding admission notice gains `governs` and states its scope
    # (cross-process cache replay and capture only); leaf diff vs 407e2f7b... is exactly those 2 notice leaves, no other value.
    # Rebaselined 2026-10-26 for b-813 and b-1028; sha256 c4756d389c417613353a48b60da4d33d5a163390c6592300eb3e4a4b0d546532.
    # b-1028: 88 flux_dormant and 88 is_flux_dormant_by_epoch true->false,
    # 47 channel-state dormancy->refusal leaves, two refusal notes, counts
    # 5->7 / 2->4. b-813: 611 extrapolation_notice and 21
    # extrapolation_notices_by_species blocks (5,565 leaves; 2,472 numeric
    # diagnostic leaves). No existing physical value moved.
    # Prior cumulative typed diff: 1 d-195, 27,533 d-045, 195,428 d-252, 0 unexplained.
    # C0 exits at h5 instead of h19; the 24 h regenerated trajectory reaches C3_NA and C4.
    # Final wall deposits remain 0 kg for Fe/K/Mg/Na/SiO. Fouling-rate verdict and campaigns_to_resinter are not carried in this payload.
    assert hashlib.sha256(actual_bytes).hexdigest() == (
        # b-244: Al/Ti operator T_cond overrides removed (report-only); 14 text/audit leaves, 0 numeric; Al crossing authority -> capture_threshold_fallback.
        # b-1174: wall-report species = positive vapour supply; +20 zero-valued species keys, 0 changed/numeric leaves (train leaf diff).
        # IA stateless: the 7 hour-16 certified-gamma certificates carry hour/window_K/composition_window_L1 = null (21 leaves);
        # the history-dependent cap-step seam notice is gone (1 notice); 2 keys reordered; 0 numeric leaves changed. Payload = runner C0 fixture bytes.
        # Recomputed with produce_coating_golden on the merged production tree.
        # t-220: green->car changes only per_hour_summary[*].mass_balance_pct:
        # hours 1-3 move tiny->0.0, hours 4-24 move 0.0->tiny, where tiny is
        # 1.1368683772161604e-14. These are ledger-closure rounding leaves;
        # balance-neutral SHA256 stays 382facd8..., so all other coating
        # output is fixed.
        # b776 merge 2b4fd5b650's C0 digest was 240aa453... on both studios.
        # The restack adds d-460/zzj-R3 law-disclosure and carrier-notice
        # fields; the C0 runner fixture diff has no existing numeric moves, so
        # this regenerated digest reflects the additional structural output.
        # Openvapour c4, text only: ASCII citation notes, 0 numeric leaves.
        "d665e62c8b257da4ac4d4f86742932218cc765a2e0f28a34aede1e51b22d261e"
    )


@pytest.mark.parametrize("positive", [False, True])
@pytest.mark.parametrize("booked", [False, True])
def test_source_carrier_refusal_requires_species_supply_booking(positive, booked):
    from simulator.wall_deposit_availability import wall_deposit_figure_availability

    availability = wall_deposit_figure_availability(
        has_positive_deposit=positive,
        authority={
            "refused_carrier_species": ["CrO2"],
            "wall_supply_bound_bookings": [{
                "species": "CrO2", "supply_upper_bound_kg": 1.0,
                "deposit_kg": 0.1 if positive else 0.0,
            }] if booked else [],
        },
    )
    assert availability.status == (
        ("available" if positive else "measured_empty") if booked else "refused"
    )


def test_positive_production_diagnostic_and_resumed_session_are_local() -> None:
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        sio_start_temperature_c=1600.0,
        sio_hold_temperature_c=1600.0,
        sio_liner_temperature_c=1050.0,
        sio_pO2_mbar=0.0,
        include_wall_deposit_rate_diagnostics=True,
    )
    session = run._start_session()

    first = run._run_session(session)
    second = run._run_session(session)

    for payload in (first, second):
        row = payload["per_hour_summary"][0]
        assert row["wall_deposit_rate_by_species_kg_h"]
        shadow = row["wall_deposition_rate_shadow_candidate"]
        assert shadow["dt_h"] == 1.0
        assert shadow["by_segment_species"]
        assert all(
            record["parameter_status"]
            in {
                "measured_same_surface",
                "measured_proxy_surface",
                "bounded_prior",
                "uncalibrated",
            }
            for species_records in shadow["by_segment_species"].values()
            for record in species_records.values()
        )
        assert all(
            record["supply_limited"]
            == (
                record["kg_h"]
                < record["uncapped_transport_capacity_kg_h"]
            )
            and record["transport_limited"]
            == (
                record["uncapped_transport_capacity_kg_h"]
                <= record["kg_h"]
            )
            for species_records in shadow["by_segment_species"].values()
            for record in species_records.values()
        )
        committed = payload["final"]["wall_deposition_rate_committed"]
        assert committed["dt_h"] == 1.0
        assert committed["by_segment_species"]
        lifespan = payload["final"]["wall_fouling_lifespan"]
        assert lifespan["authoritative_for_resinter"] is False
        assert lifespan["verdict"] == "non-authoritative"

    assert first["final"]["wall_fouling_lifespan"][
        "existing_wall_load_kg_by_segment"
    ] == {}
    assert second["final"]["wall_fouling_lifespan"][
        "existing_wall_load_kg_by_segment"
    ]
    first_lifespan = first["final"]["wall_fouling_lifespan"]
    second_lifespan = second["final"]["wall_fouling_lifespan"]
    assert first_lifespan["campaign_equivalents_observed"] == pytest.approx(1 / 30)
    assert second_lifespan["campaign_equivalents_observed"] == pytest.approx(1 / 30)
    assert second_lifespan["wall_deposit_kg_per_campaign"] == pytest.approx(
        sum(
            sum(values["kg_h"] for values in species.values())
            for species in second["final"]["wall_deposition_rate_committed"][
                "by_segment_species"
            ].values()
        )
        * 30
    )


def test_shadow_rate_shares_species_supply_across_segments() -> None:
    payload = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C2A",
        hours=1,
        allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
        sio_start_temperature_c=1600.0,
        sio_hold_temperature_c=1600.0,
        sio_liner_temperature_c=1050.0,
        sio_pO2_mbar=0.0,
        include_wall_deposit_rate_diagnostics=True,
    ).run()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(payload)

    shadow = payload["per_hour_summary"][0][
        "wall_deposition_rate_shadow_candidate"
    ]["by_segment_species"]
    records_by_species = {}
    for segment in shadow.values():
        for species, record in segment.items():
            records_by_species.setdefault(species, []).append(record)

    assert records_by_species["Na"]
    assert all(
        float(record["mol_s"]) == 0.0
        and float(record["species_partial_pressure_pa"])
        <= float(record["total_pressure_pa"])
        and record["supersaturated"] is False
        for record in records_by_species["Na"]
    )
    # The wall law uses stored O2 (c580d3e70c). At this inlet SiO
    # survives to its stage-3 collector. Stages 0 through 3 have three
    # connecting pipes, each with positive arriving mol/s. No downstream
    # pipe is eligible once the collector has been reached.
    assert {name for name, rows in shadow.items() if "SiO" in rows} == {
        "stage_0_to_stage_1", "stage_1_to_stage_2", "stage_2_to_stage_3",
    }
    assert all(row["available_supply_mol_s"] > 0 for row in records_by_species["SiO"])
    for species, records in records_by_species.items():
        available_supply_mol_s = max(
            float(record["available_supply_mol_s"])
            for record in records
        )
        assert sum(float(record["mol_s"]) for record in records) <= (
            available_supply_mol_s * (1.0 + 1.0e-12)
        ), species
        assert all(
            record["uncertainty"]["p50_mol_s"]
            == pytest.approx(record["mol_s"])
            for record in records
        )


def test_opt_in_refusal_envelope_stays_serializable() -> None:
    payload = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti",
        campaign="C0",
        hours=1,
        runtime_campaign_overrides={"C0": {"o2_bubbler_kg_per_hr": -1.0}},
        include_wall_deposit_rate_diagnostics=True,
    ).run()

    assert payload["status"] == "refused"
    assert payload["final"]["wall_deposition_rate_committed"] == {
        "source": "committed_ledger_delta_divided_by_explicit_dt",
        "dt_h": 0,
        "by_segment_species": {},
    }
    assert all(
        "wall_deposition_rate_committed" not in row
        for row in payload["per_hour_summary"]
    )


@pytest.mark.parametrize("consumer", ["test_support", "script"])
def test_coating_producer_and_script_share_exact_preimage(monkeypatch, consumer):
    import tests.coating_golden as producer
    from scripts.regenerate_coating_diagnostic_golden import produce_bytes

    engagement = {"engaged": False, "total_count": 0, "by_hour": {}}
    payload = {"status": "ok", "z": 1.25, "melt_redox_gate_floor_fallback_engagement": engagement,
               "a": {"diagnostic": None}}
    monkeypatch.setattr(producer.PyrolysisRun, "run", lambda self: dict(payload))
    expected = b'{\n  "status": "ok",\n  "z": 1.25,\n  "a": {\n    "diagnostic": null\n  }\n}\n'
    if consumer == "test_support":
        assert producer.produce_coating_golden() == (expected, engagement)
    else:
        assert produce_bytes() == expected
