from __future__ import annotations

import math

import pytest

from simulator import condensation
from simulator.accounting.queries import wall_deposit_candidate_for_surface_kg
from simulator.state import (
    CondensationStage,
    CondensationTrain,
    EvaporationFlux,
    MeltState,
    PipeSegment,
)


def _stage3_unavailable_psat_model():
    model = condensation.CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        wall_temperature_C=1500.0, overhead_pressure_mbar=1.0,
        species_partial_pressures_mbar={"SiO": 1.0},
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
        pipe_segment_temperatures_C={segment.name: 1500.0 for segment in model.pipe_segments},
    )
    model.wall_species_partial_pressures_pa = {"SiO": 100.0}
    return model


def _interval_straddling_wall_route(*, committed_o2: bool, two_stages: bool = False):
    from tests.chemistry.test_rail_debit_chokepoint import _carrier_record
    from simulator.vapour_rail.instrumentation import (
        VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
    )

    model = _stage3_unavailable_psat_model()
    model.pipe_segments = []
    stage3 = next(stage for stage in model.train.stages if stage.stage_number == 3)
    stage3.temp_range_C = (20.0, 80.0)
    model.train.collection_route["stage3_route"] = "through"
    if two_stages:
        stage1 = next(stage for stage in model.train.stages if stage.stage_number == 1)
        stage1.temp_range_C = (100.0, 120.0)
        model.train.stages = [stage1, stage3]
    else:
        model.train.stages = [stage3]
    model.retained_vapor_mol = {"O2": 0.0} if committed_o2 else {}
    return model.route(
        EvaporationFlux(
            species_kg_hr={"SiO": 1.0},
            total_kg_hr=1.0,
            carrier_authority_by_species=_carrier_record(
                "SiO", VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
            ),
        ),
        MeltState(temperature_C=1500.0),
    )


def test_interval_straddling_band_downgrades_known_o2_route_authority():
    result = _interval_straddling_wall_route(committed_o2=True)
    capture = result.condensed_by_stage_species["stage_3_sio_zone"]["SiO"]
    assert capture == pytest.approx(0.9992791217271582, rel=0.0, abs=1e-15)

    authority = result.condensation_authority_by_species["SiO"]
    assert authority["authoritative_for_condensation"] is False
    assert authority["authority_level"] == "extrapolated"
    stage_outcome = next(
        item for item in authority["stage_outcomes"]
        if item["stage_number"] == 3
    )
    notices = stage_outcome["wall_saturation_pressure_notices"]
    extrapolated = [
        notice for notice in notices
        if notice.get("authority_level") == "extrapolated"
    ]
    # The band spans 293.15–353.15 K; 60 K / 33 gives 1.818 K per strip,
    # leaving four midpoint strips below the 300 K wall-law bound. That count
    # falls to zero when the band starts at or above the bound.
    assert len(notices) == len(extrapolated) == 4
    assert authority["valid_range_K"] == extrapolated[0]["valid_range_K"]


def test_unknown_o2_interval_straddling_records_bound_and_extrapolated_strips():
    result = _interval_straddling_wall_route(committed_o2=False)
    authority = result.condensation_authority_by_species["SiO"]
    assert authority["authority_level"] == "extrapolated"
    stage_outcome = next(
        item for item in authority["stage_outcomes"]
        if item["stage_number"] == 3
    )
    notices = stage_outcome["wall_saturation_pressure_notices"]
    assert len(notices) == 33  # The 20–80 C band integrates all 33 strips.
    assert any(
        notice.get("reason") == "wall_pO2_unknown_pO2_free_route_used"
        for notice in notices
    )
    assert any(
        notice.get("authority_level") == "extrapolated"
        and "wall_pO2_unknown_pO2_free_route_used" in notice.get("notices", ())
        for notice in notices
    )


def test_route_authority_uses_least_authoritative_stage():
    result = _interval_straddling_wall_route(
        committed_o2=False, two_stages=True,
    )
    authority = result.condensation_authority_by_species["SiO"]
    outcomes_by_stage = {
        item["stage_number"]: item
        for item in authority["stage_outcomes"]
        if item["stage_number"] in {1, 3}
    }
    assert outcomes_by_stage[1]["authority_level"] == "status_bearing"
    assert outcomes_by_stage[3]["authority_level"] == "extrapolated"
    assert authority["authority_level"] == "extrapolated"
    assert authority["valid_range_K"] == outcomes_by_stage[3]["valid_range_K"]


def test_stage3_unknown_po2_predicts_flagged_capture():
    model = _stage3_unavailable_psat_model()
    outcomes = []
    stage = next(stage for stage in model.train.stages if stage.stage_number == 3)
    eta = model._condensation_efficiency(
        stage=stage, species="SiO", T_cond_C=1050.0, residence_s=1.0,
        available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
    )
    assert 0.0 < eta <= 1.0
    flag = next(item for item in outcomes if item["status"] == "status_bearing")
    assert flag["authority_level"] == "status_bearing"
    assert flag["reason"] == "wall_pO2_unknown_pO2_free_route_used"
    assert flag["eta"] == eta


def test_stage3_unavailable_psat_missing_flow_refuses():
    model = _stage3_unavailable_psat_model()
    model.wall_species_partial_pressures_pa = {}
    stage = next(stage for stage in model.train.stages if stage.stage_number == 3)
    with pytest.raises(condensation.DepositionInputRefusal):
        model._condensation_efficiency(
            stage=stage, species="SiO", T_cond_C=1050.0, residence_s=1.0,
            available_kg=1.0, alpha_s_value=1.0,
        )


def test_missing_collector_area_refuses_capture_quantity_without_aborting_route():
    model = _stage3_unavailable_psat_model()
    # Isolate the missing collector input; this geometry has no K cartridge.
    model.stage_area_m2_by_stage = {"k_stage4b": 0.0}
    result = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1500.0),
    )
    refusal = result.condensation_refusals_by_species["SiO"]
    assert refusal["status"] == "refused"
    outcomes = refusal["stage_outcomes"]
    missing_area = [item for item in outcomes
                    if item.get("refusal_type") == "DepositionInputRefusal"]
    assert missing_area
    assert all(item["parameter"] == "stage_area_m2" and item["eta"] is None
               for item in missing_area)
    assert result.retained_in_source_by_species.get("SiO", 0.0) == 0.0
    assert result.remaining_by_species["SiO"] == pytest.approx(1.0)


@pytest.mark.parametrize("cartridge_area", [None, 0.0], ids=["missing", "off"])
def test_k_trap_area_admission_keeps_sio_route_authority(cartridge_area):
    model = _stage3_unavailable_psat_model()
    model.stage_area_m2_by_stage.pop("4")
    model.stage_area_m2_by_stage["alkali_stage4"] = 1.0
    if cartridge_area is not None:
        model.stage_area_m2_by_stage["k_stage4b"] = cartridge_area

    result = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1500.0),
    )

    authority = result.condensation_authority_by_species["SiO"]
    assert authority["authority_level"] == "status_bearing"
    assert authority["reason"] == "wall_pO2_unknown_pO2_free_route_used"
    notice = authority["wall_saturation_pressure_notice"]
    assert notice["authority_level"] == "status_bearing"
    assert notice["reason"] == authority["reason"]
    # The conservative pO2-free bound is never authoritative, so a missing
    # cartridge cannot certify terminal offgas downstream.
    assert authority["authoritative_for_condensation"] is False
    # The terminal-offgas flag may be unset (None) when nothing escapes; it
    # must never be True.
    assert authority.get("authoritative_for_terminal_offgas") is not True
    outcomes = result.condensation_refusals_by_species["SiO"]["stage_outcomes"]
    if cartridge_area is None:
        refusal = next(item for item in outcomes if item.get("parameter") == "k_stage4b")
        assert refusal["status"] == "refused"
        assert refusal["refusal_type"] == "DepositionInputRefusal"
        assert refusal["eta"] is None
    else:
        pass_through = next(
            item for item in outcomes
            if item.get("reason") == "no_configured_capture_area"
        )
        assert pass_through["status"] == "pass_through"
        assert pass_through["output_status"] == "status_bearing"


def test_committed_zero_wall_oxygen_is_not_unknown():
    model = _stage3_unavailable_psat_model()
    model.retained_vapor_mol = {"O2": 0.0}
    result = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1500.0),
    )
    assert not any(
        record.get("reason") == "wall_pO2_unknown_pO2_free_route_used"
        for record in result.antoine_extrapolations.values()
    )


@pytest.mark.parametrize("case", ["positive", "zero_flow", "zero_area"])
def test_declared_non_sio_extension_preserves_physical_zeros(case):
    model = _stage3_unavailable_psat_model()
    model.wall_species_partial_pressures_pa = {"Na2": 0.0 if case == "zero_flow" else 100.0}
    stage = next(stage for stage in model.train.stages if stage.stage_number == 4)
    if case == "zero_area":
        model.stage_area_m2_by_stage = {"4": 0.0}
    outcomes = []
    if case == "positive":
        # d-402 selects Na2's pO2-free association route; capture remains
        # status-bearing because oxygen was not supplied to the wall.
        eta = model._condensation_efficiency(
            stage=stage, species="Na2", T_cond_C=1000.0, residence_s=1.0,
            available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
        )
        assert eta > 0.0
        flag = next(item for item in outcomes if item["status"] == "status_bearing")
        assert flag["reason"] == "wall_pO2_unknown_pO2_free_route_used"
    else:
        eta = model._condensation_efficiency(
            stage=stage, species="Na2", T_cond_C=1000.0, residence_s=1.0,
            available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
        )
        assert eta == 0.0
        assert any(item["status"] == "pass_through" for item in outcomes)


@pytest.mark.parametrize("area", [None, -1.0, float("nan"), float("inf"), "invalid"],
                         ids=["missing", "negative", "nan", "infinite", "nonnumeric"])
@pytest.mark.parametrize("stage_number", [0, 4, 5, 6])
def test_declared_non_sio_extension_invalid_area_refuses(area, stage_number):
    model = _stage3_unavailable_psat_model()
    model.wall_species_partial_pressures_pa = {"Na2": 100.0}
    model.stage_area_m2_by_stage = (
        {} if area is None and stage_number == 4 else {str(stage_number): area}
    )
    stage = next(stage for stage in model.train.stages if stage.stage_number == stage_number)
    outcomes = []
    with pytest.raises(condensation.DepositionInputRefusal) as caught:
        model._condensation_efficiency(
            stage=stage, species="Na2", T_cond_C=1000.0, residence_s=1.0,
            available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
        )
    assert caught.value.parameter == "stage_area_m2"
    assert caught.value.terminal_refusal is True
    assert not any(item["status"] == "pass_through" for item in outcomes)


@pytest.mark.parametrize("stage_number", [0, 5, 6])
def test_declared_non_sio_extension_noncollector_has_topology_evidence(stage_number):
    model = _stage3_unavailable_psat_model()
    model.wall_species_partial_pressures_pa = {"Na2": 100.0}
    model.stage_area_m2_by_stage = {}
    stage = next(stage for stage in model.train.stages if stage.stage_number == stage_number)
    outcomes = []
    eta = model._condensation_efficiency(
        stage=stage, species="Na2", T_cond_C=1000.0, residence_s=1.0,
        available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
    )
    assert eta == 0.0
    outcome = next(item for item in outcomes if item["status"] == "pass_through")
    assert outcome["reason"] == "no_capture_surface_in_train_topology"
    assert outcome["applicability_evidence"] == {
        "stage_number": stage_number, "target_species": [], "configured_capture_surface": False,
    }


def test_declared_non_sio_extension_area_does_not_supply_missing_wall_pressure():
    model = _stage3_unavailable_psat_model()
    model.wall_species_partial_pressures_pa = {"Na2": 100.0}
    model.stage_area_m2_by_stage = {"stage_5": 1.0}
    stage = next(stage for stage in model.train.stages if stage.stage_number == 5)
    outcomes = []
    eta = model._condensation_efficiency(
        stage=stage, species="Na2", T_cond_C=1000.0, residence_s=1.0,
        available_kg=1.0, alpha_s_value=1.0, efficiency_outcomes=outcomes,
    )
    assert eta > 0.0
    assert any(
        item.get("reason") == "wall_pO2_unknown_pO2_free_route_used"
        and item.get("authority_level") == "status_bearing"
        for item in outcomes
    )


def test_declared_non_sio_extension_invalid_area_aborts_hour(monkeypatch):
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor

    original = condensation.CondensationModel._condensation_efficiency

    def missing_area(self, **kwargs):
        areas = self.stage_area_m2_by_stage
        if kwargs["species"] != "SiO":
            self.stage_area_m2_by_stage = {str(kwargs["stage"].stage_number): -1.0}
        try:
            return original(self, **kwargs)
        finally:
            self.stage_area_m2_by_stage = areas

    monkeypatch.setattr(condensation.CondensationModel, "_condensation_efficiency", missing_area)
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C0", hours=24,
        additives_kg={}, allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    assert execution.status == "failed"
    assert isinstance(execution.failure_exception, condensation.DepositionInputRefusal)
    assert execution.failure_exception.parameter == "stage_area_m2"
    assert execution.failure_exception.terminal_refusal is True
    assert execution.session.simulator.melt.hour == len(execution.snapshots)
    assert len(execution.snapshots) < 24


def test_lunar_c0_24h_mass_and_oxygen_closure():
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from simulator.accounting import AccountingQueries

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C0", hours=24,
        additives_kg={}, allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    assert execution.status == "ok", execution.error_message
    assert len(execution.snapshots) == 24
    assert max(abs(row.mass_balance_error_pct) for row in execution.snapshots) <= 5e-12
    sim = execution.session.simulator
    report = sim.atom_ledger.close_report()
    oxygen_mol = sum(atoms.get("O", 0.0) for atoms in report["atom_moles_by_account"].values())
    assert oxygen_mol > 0.0
    residual = report["element_atom_drift"]["whole_run_boundary_residual_mol_atoms"].get("O", 0.0)
    assert abs(residual) / oxygen_mol * 100.0 <= 5e-12
    partition = AccountingQueries(sim).oxygen_terminal_partition_kg()
    # Premise: terminal total includes melt-produced and externally supplied
    # O2. Algebra closes it as stored + melt-vented + captured + external
    # vented; the relative residual remains the invariant 5e-12 percent.
    # Units are kg O2. Limit: external vent is a separate terminal class and
    # must not be folded into melt vent or product oxygen.
    accounted_kg = math.fsum((
        partition["stored"],
        partition["vented"],
        partition["captured"],
        partition["external_bubbler_vented"],
    ))
    assert (
        abs(partition["total"] - accounted_kg)
        / max(partition["total"], 1.0e-300)
        * 100.0
        <= 5.0e-12
    )


def test_predict_flag_wall_certified_value_retains_bits():
    notices = {}
    pressure = condensation._antoine_psat_pa("Mg", 1000.0, antoine_extrapolations=notices)
    # Exact 1daa41b0 result for the admitted Mg fit, unchanged arithmetic.
    assert pressure.hex() == "0x1.7e0cc19ec4f89p+10"
    assert notices == {}


@pytest.mark.parametrize(("temperature", "pressure_hex", "band"), [
    (500.0, "0x1.8f7e06aa69f40p-17", [701.0, 1361.0]),
    (1500.0, "0x1.17121f336b398p+18", [701.0, 1361.0]),
])
def test_predict_flag_wall_values_keep_source_fit_and_authority(temperature, pressure_hex, band):
    diagnostic = {}
    condensation._wall_deposition_driving_pressure_pa(
        "Mg", 1.0e6, temperature, diagnostic_out=diagnostic,
    )
    assert diagnostic["wall_saturation_pressure_pa"].hex() == pressure_hex
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["authority_level"] == "extrapolated"
    assert notice["valid_range_K"] == band
    assert notice["temperature_K"] == temperature
    assert "metal_vapor_pressure_out_of_source_certified_range" in notice["reason"]
    assert diagnostic["wall_saturation_pressure_refused"] is False


def test_predict_flag_cold_na_is_a_flagged_number():
    diagnostic = {}
    condensation._wall_deposition_driving_pressure_pa(
        "Na", 100.0, 298.15, diagnostic_out=diagnostic,
    )
    pressure = diagnostic["wall_saturation_pressure_pa"]
    assert pressure is not None and math.isfinite(pressure) and pressure > 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is False
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["authority_level"] == "extrapolated"
    assert tuple(notice["valid_range_K"]) == (864.0, 2499.0)
    assert "24%" in notice["notice"]
    assert "fusion" in notice["notice"]


@pytest.mark.parametrize("invalid_value", [None, float("nan")], ids=["missing_B", "nan_B"])
def test_predict_flag_invalid_wall_input_is_typed_and_terminal(monkeypatch, invalid_value):
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    original = condensation._species_vapor_data

    def missing_coefficient(species, **kwargs):
        import copy
        data = copy.deepcopy(original(species, **kwargs))
        if species == "Mg":
            if invalid_value is None:
                del data["pure_component_antoine"]["B"]
            else:
                data["pure_component_antoine"]["B"] = invalid_value
        return data

    monkeypatch.setattr(condensation, "_species_vapor_data", missing_coefficient)
    with pytest.raises(condensation.DepositionInputRefusal):
        condensation._antoine_psat_pa("Mg", 1000.0)
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=1,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=dynamic_lab_schedule(), force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    # d-460: missing or NaN Antoine B is invalid input. Surface
    # backpressure cannot evaluate Mg Psat, so the hour ends as the
    # typed flux refusal. The published message is that deposition
    # refusal (class and pure_component_antoine.B), not the reason token.
    assert execution.status == "refused", (
        f"{execution.reason} | {execution.error_message} | "
        f"{type(execution.failure_exception).__name__}"
    )
    assert len(execution.snapshots) == 0
    assert "DepositionInputRefusal" in execution.error_message
    assert "pure_component_antoine.B" in execution.error_message


def test_predict_flag_finite_below_band_wall_input_completes(monkeypatch):
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    candidates = condensation.CondensationModel._wall_deposit_candidates_by_segment_kg

    def with_al2_probe(model, **kwargs):
        # The solved Al2 stream is below the wall gate. Evaluate a separate
        # 1e-8 kg/h candidate during the live wall pass, without adding mass
        # to the solved stream. 1e-6 mbar * 100 = 1e-4 Pa at the cold holder.
        if kwargs["species"] == "Mg":
            with monkeypatch.context() as probe:
                probe.setitem(model.wall_species_partial_pressures_pa, "Al2", 1e-4)
                wall_deposit_candidate_for_surface_kg(
                    model, species="Al2", rate_kg_hr=1e-8, T_cond_C=2729.79,
                    melt_temperature_C=kwargs["melt_temperature_C"],
                    wall_temperature_C=25.0, surface_area_m2=0.00024,
                )
        return candidates(model, **kwargs)

    monkeypatch.setattr(
        condensation.CondensationModel, "_wall_deposit_candidates_by_segment_kg", with_al2_probe,
    )
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=1,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=dynamic_lab_schedule(), force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    assert execution.status == "ok", execution.error_message
    assert len(execution.snapshots) == 1
    document = run._build_output(execution)
    authority = document["per_hour_summary"][0]["vapour_batch_summary"]["metadata"]["wall_deposit_sticking_authority"]
    al2 = authority["wall_saturation_pressure_extrapolations_by_species"]["Al2"]
    assert al2
    for record in al2.values():
        assert record["authority_level"] == "extrapolated"
        assert "wall_condensation_thermo_extrapolated" in record["notices"]
    notices = authority["wall_saturation_pressure_extrapolations_by_species"]["Mg"]
    assert any(record["temperature_K"] < record["valid_range_K"][0]
               and record["authority_level"] == "extrapolated"
               and record["reason"] for record in notices.values())


def test_live_al2_wall_extrapolation():
    # Direct wall inlet at 1e-8 kg/h, above the 1e-15 kg/h gate.
    # At positive pO2 the saturation law is finite. The cold holder
    # (25 C + 273.15 = 298.15 K) requires extrapolation even when
    # the arriving supply limits deposition to at most 1e-8 kg in 1 h.
    model = condensation.CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Al2": 1e-6, "O2": 0.2},
        gas_temperature_C=2200.0,
    )
    deposit = wall_deposit_candidate_for_surface_kg(
        model, species="Al2", rate_kg_hr=1e-8, T_cond_C=2729.79,
        melt_temperature_C=2200.0, wall_temperature_C=25.0, surface_area_m2=0.00024,
    )
    assert 0.0 < deposit <= 1e-8
    wall = model.last_sticking_alpha_provenance_notice
    assert "Al2" not in wall.get("wall_saturation_pressure_refusals_by_species", {})
    records = wall["wall_saturation_pressure_extrapolations_by_species"]["Al2"]
    assert records
    for record in records.values():
        assert record["authority_level"] == "extrapolated"
        assert "wall_condensation_thermo_extrapolated" in record["notices"]


@pytest.mark.parametrize("hours", [2, 24])
def test_predict_flag_rh03_recipe_completes_with_public_flags(hours):
    from simulator.runner import PyrolysisRun
    from simulator.run_executor import RunExecutor
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    schedule = dynamic_lab_schedule()
    schedule["id"] = "RH03-paired-temperature"
    schedule["furnace_ceiling_C"] = 2200.0
    for knot in schedule["melt_temperature_C"]:
        knot["value"] = 2200.0
    if hours > schedule["duration_h"]:
        schedule["duration_h"] = float(hours)
        for profile in (schedule["melt_temperature_C"], schedule["chamber_pressure_mbar"],
                        *schedule["surface_temperature_C"].values()):
            profile.append({**profile[-1], "t_h": float(hours)})
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=hours,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=schedule, force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(execution)
    assert execution.status == "ok", execution.error_message
    assert len(execution.snapshots) == hours
    document = run._build_output(execution)
    for snapshot, row in zip(execution.snapshots, document["per_hour_summary"], strict=True):
        if row["T_C"] == 2200.0:
            metadata = row["vapour_batch_summary"]["metadata"]
            # d-495 pins the notice set; zzj-R3 keeps singleton disclosures
            # under the per-species singular field and stacks only in plural.
            sio_primary = metadata.get(
                "extrapolation_notices_by_species", {}
            ).get("SiO")
            sio_carrier_notices = metadata.get(
                "carrier_notices_by_species", {}
            ).get("SiO", {})
            sio_notices = (
                [sio_primary] if isinstance(sio_primary, dict) else []
            )
            for notice in sio_carrier_notices.get(
                "extrapolation_notices"
            ) or ():
                if notice not in sio_notices:
                    sio_notices.append(notice)
            # Pin the disclosure set, not its selected primary or ordering.
            # The temperature miss and any high-pO2 input outside the
            # evaluator band must remain visible.
            notice_reasons = {notice.get("reason") for notice in sio_notices}
            assert "oxide_vapor_pressure_out_of_validated_range" in notice_reasons
            temperature_notice = next(
                notice
                for notice in sio_notices
                if notice.get("reason")
                == "oxide_vapor_pressure_out_of_validated_range"
            )
            assert temperature_notice["authority_level"] == "extrapolated"
            assert temperature_notice["temperature_K"] == 2473.15
            assert temperature_notice["valid_range_K"] == [1400.0, 2273.15]
            reported_high_pO2 = [
                notice
                for notice in sio_notices
                if float(notice.get("pO2_bar_used", 0.0) or 0.0) > 100.0
            ]
            if reported_high_pO2:
                assert any(
                    notice.get("reason") == "pO2_outside_evaluator_band"
                    and float(notice.get("pO2_bar_used", 0.0) or 0.0) > 100.0
                    for notice in sio_notices
                )
        wall = row["vapour_batch_summary"]["metadata"]["wall_deposit_sticking_authority"]
        assert wall["authoritative_for_coating"] is False
        assert wall["wall_saturation_pressure_extrapolations_by_species"]["Mg"]
        refused = wall.get("wall_saturation_pressure_refusals_by_species", {})
        # Sodium's cold wall is the Browning-Potter saturation, flagged outside
        # 864-2499 K. It is no longer the retired Antoine pole refusal.
        assert "Na" not in refused
        na_wall = wall["wall_saturation_pressure_extrapolations_by_species"].get("Na", {})
        assert na_wall
        for record in na_wall.values():
            assert record["authority_level"] == "extrapolated"
            assert tuple(record["valid_range_K"]) == (864.0, 2499.0)
            assert "24%" in str(record.get("notice") or "")
        assert "Al2" not in refused
        al2_wall = wall[
            "wall_saturation_pressure_extrapolations_by_species"
        ].get("Al2", {})
        if hours == 2:
            # 2 AlO1.5(l) -> Al2(g) + 1.5 O2. At fixed T and activity,
            # P/P_ref = (pO2_surface/fO2_melt)^-1.5 (both in bar).
            # 8.66e-4 and 8.09e-4 bar vs ~1.91e-9 bar suppress Al2.
            # q [mol/s] * 0.053963 kg/mol * 3600 s/h gives 2.64e-16
            # and 2.93e-16 kg/h. At or below the wall gate the route
            # skips saturation. Check supply even below the debit floor.
            assert 0.0 < snapshot.evap_flux.published_species_kg_hr["Al2"] <= 1e-15
            assert not al2_wall
        for record in al2_wall.values():
            assert record["authority_level"] == "extrapolated"
            assert "wall_condensation_thermo_extrapolated" in record["notices"]
    assert document["per_hour_summary"][0]["T_C"] == 2200.0
    if hours == 24:
        assert not any(record.get("refusal_type") == "DepositionInputRefusal"
                       for records in refused.values() for record in records.values())
        # b-1338 fold19. Green 13c95d7bb0 hour 24 published SiO and Si
        # evaporation-transport notices: Kn 0.03196915747572041, regime
        # transitional, overhead 100 Pa, carrier O2, pipe 0.02 m. SiO had
        # no series row. This tip publishes the hour in the viscous band:
        # condenser Kn 0.0020518342846288008 at 14.927926160987814 mbar,
        # carrier Ar. That total is max(transport pressure, the
        # surface-partial sum) since 90a557886e. SiO's series row is in
        # the same certified band (Kn 0.002356125438117076 < 0.01,
        # P_eq 180.645 Pa, P_bulk 0). Si's series Kn is that same
        # value. The film floor is the 13 mbar schedule. A viscous
        # hour publishes no extrapolation notice.
        hour = document["per_hour_summary"][-1]
        assert hour["regime"] == "viscous"
        assert hour["Kn"] < 0.01
        transport = wall.get("evaporation_transport_notices_by_species", {})
        assert "SiO" not in transport
        assert "Si" not in transport
    pareto = document["run_metadata"]["pressure_coating_pareto_diagnostic"]["by_species"]
    assert pareto["Mg"]["authority_level"] == "extrapolated"
    # Na is in the latest series (P_eq 187.1518650743654 Pa, P_bulk 0)
    # and in the wall-flux map, so the pareto promotes the Browning-Potter
    # extrapolation instead of leaving the flux unavailable. d-460: that
    # cold-wall band is a flagged prediction. Studio receipt at this tip:
    # status extrapolated. Authority stays extrapolated. Band stays
    # (864.0, 2499.0).
    na_pareto = pareto["Na"]
    assert na_pareto["status"] == "extrapolated", na_pareto
    assert na_pareto["authority_level"] == "extrapolated", na_pareto
    assert "wall_saturation_pressure_refusals" not in na_pareto
    assert na_pareto["wall_saturation_pressure_extrapolations"]
    for record in na_pareto["wall_saturation_pressure_extrapolations"].values():
        assert record["authority_level"] == "extrapolated"
        assert tuple(record["valid_range_K"]) == (864.0, 2499.0)
    assert pareto["Al2"]["status"] == "unavailable"
    assert pareto["SiO"]["vapour_pressure_extrapolation_notice"]["authority_level"] == "extrapolated"
    if hours == 24:
        assert "evaporation_transport_notices" not in pareto["SiO"]
        assert "evaporation_transport_notices" not in pareto["Si"]


@pytest.mark.parametrize("all_missing", [False, True], ids=["partial", "all"])
def test_missing_runtime_wall_profile_keeps_aggregate_unavailable(monkeypatch, all_missing):
    from types import MethodType, SimpleNamespace
    from simulator.core import PyrolysisSimulator
    from simulator.lab_geometry import parse_lab_geometry
    from simulator.run_executor import RunExecutor
    from simulator.runner import PyrolysisRun
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    model = condensation.CondensationModel(CondensationTrain(stages=[]), wall_temperature_C=25.0)
    geometry = model.configure_lab_geometry(parse_lab_geometry(
        dynamic_surface_geometry_fixture(), allow_temperature_profiles=True,
    ))
    prior = {segment.name: segment.wall_temperature_C for segment in model.pipe_segments}
    model.operating_history = [{}]
    schedule = dynamic_lab_schedule()["surface_temperature_C"]
    del schedule["holder_profile"]
    if all_missing:
        del schedule["condenser_profile"]
    sim = SimpleNamespace(
        lab_geometry=geometry, condensation_model=model,
        _active_surface_temperature_schedule=lambda: schedule,
    )
    sim._resolve_lab_surface_temperatures = MethodType(
        PyrolysisSimulator._resolve_lab_surface_temperatures, sim,
    )
    PyrolysisSimulator._apply_lab_surface_temperatures(sim, sample_time_h=0.0)

    assert model.wall_temperature_C is None
    history = model.operating_history[-1]
    assert history["wall_temperature_C"] is None
    missing = {"holder": "lab_schedule_missing_surface_temperature: holder_profile"}
    if all_missing:
        missing["condenser"] = "lab_schedule_missing_surface_temperature: condenser_profile"
    assert history["wall_temperature_input_refusals"] == missing
    assert history["pipe_segment_temperatures_C"] == ({} if all_missing else {"condenser": 1500.0})
    for segment in model.pipe_segments:
        if segment.name in missing:
            assert segment.wall_temperature_C == prior[segment.name]

    schedule.update(dynamic_lab_schedule()["surface_temperature_C"])
    PyrolysisSimulator._apply_lab_surface_temperatures(sim, sample_time_h=0.0)
    assert model.wall_temperature_C == 25.0
    assert model.wall_temperature_input_refusals == {}
    assert "wall_temperature_input_refusals" not in history

    original = PyrolysisSimulator._resolve_lab_surface_temperatures

    def omit_runtime(self, surface_schedule, *, sample_time_h, unavailable=None):
        if unavailable is not None:
            surface_schedule = {
                key: value for key, value in surface_schedule.items()
                if key != "holder_profile" and not all_missing
            }
        return original(
            self, surface_schedule, sample_time_h=sample_time_h, unavailable=unavailable,
        )

    monkeypatch.setattr(PyrolysisSimulator, "_resolve_lab_surface_temperatures", omit_runtime)
    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=1,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=dynamic_lab_schedule(), force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    execution = RunExecutor().execute(run._session_config())
    assert execution.status == "failed"
    assert len(execution.snapshots) == 0
    assert isinstance(execution.failure_exception, condensation.DepositionInputRefusal)
    assert execution.failure_exception.terminal_refusal is True
    assert execution.failure_exception.parameter == "T_wall_K"
    assert "holder_profile" in execution.error_message


@pytest.mark.parametrize("missing_knot", [False, True], ids=["complete", "missing_knot"])
def test_runtime_wall_profile_uses_run_time_after_campaign_transition(monkeypatch, missing_knot):
    from simulator.core import PyrolysisSimulator
    from simulator.run_executor import RunExecutor
    from simulator.runner import PyrolysisRun
    from simulator.state import CampaignPhase
    from tests.test_lab_geometry_runtime import dynamic_lab_schedule, dynamic_surface_geometry_fixture

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C2A", hours=2,
        mass_kg=1000.0, backend_name="internal-analytical",
        setpoints_patch={"lab_geometry": dynamic_surface_geometry_fixture()},
        lab_schedule=dynamic_lab_schedule(), force_builtin_vapor_pressure=True,
        allow_fallback_vapor=True, allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    session.advance()
    sim = session.simulator
    assert sim.melt.hour == 1
    sim.start_campaign(CampaignPhase.C3_K)
    assert sim.melt.campaign_hour == 0
    original = PyrolysisSimulator._resolve_lab_surface_temperatures

    def omit_runtime_knot(self, surface_schedule, *, sample_time_h, unavailable=None):
        if missing_knot and unavailable is not None:
            surface_schedule = {
                **surface_schedule,
                "holder_profile": surface_schedule["holder_profile"][:-1],
            }
        return original(
            self, surface_schedule, sample_time_h=sample_time_h, unavailable=unavailable,
        )

    monkeypatch.setattr(PyrolysisSimulator, "_resolve_lab_surface_temperatures", omit_runtime_knot)
    execution = RunExecutor().execute_session(session, hours=1)
    if missing_knot:
        assert execution.status == "failed"
        assert len(execution.snapshots) == 0
        assert isinstance(execution.failure_exception, condensation.DepositionInputRefusal)
        assert execution.failure_exception.terminal_refusal is True
        assert execution.failure_exception.parameter == "T_wall_K"
        assert "holder_profile" in execution.error_message
        assert "lab_schedule_sample_time_outside_declared_window" in execution.error_message
        assert sim.melt.hour == 1
    else:
        assert execution.status == "ok", execution.error_message
        assert len(execution.snapshots) == 1
        assert sim.melt.hour == 2
        assert sim.condensation_model.operating_history[-1]["pipe_segment_temperatures_C"] == {
            "holder": 1500.0, "condenser": 25.0,
        }


def test_sio_wall_temperature_diagnostic_keeps_missing_value_unavailable(monkeypatch):
    from simulator.runner import PyrolysisRun, build_sio_yield_report

    original = PyrolysisRun._run_session

    def missing_history_temperature(self, session):
        result = original(self, session)
        assert result["status"] == "ok"
        history = session.simulator.condensation_model.operating_history
        assert history
        for entry in history:
            entry["wall_temperature_C"] = None
        return result

    monkeypatch.setattr(PyrolysisRun, "_run_session", missing_history_temperature)
    _, diagnostics = build_sio_yield_report(
        feedstock_id="lunar_mare_low_ti", hours=1,
        include_diagnostics=True, allow_unmeasured_alpha_fallback=True,
    )
    assert diagnostics["wall_deposit_liner_temperature_C"] is None


def test_predict_flag_sodium_just_above_the_retired_pole_is_a_flagged_number():
    # 417 K is 0.6 K above the retired Rodebush pole (T+C = 0 at 416.372 K).
    # That Antoine underflow is gone. Browning-Potter at 417 K is below its
    # certified band and above the melting point, so the liquid equation is
    # evaluated and flagged.
    diagnostic = {}
    condensation._wall_deposition_driving_pressure_pa(
        "Na", 100.0, 417.0, diagnostic_out=diagnostic
    )
    pressure = diagnostic["wall_saturation_pressure_pa"]
    assert pressure is not None and pressure > 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is False
    notice = diagnostic["wall_saturation_pressure_notice"]
    assert notice["authority_level"] == "extrapolated"
    assert tuple(notice["valid_range_K"]) == (864.0, 2499.0)
    assert "24%" in notice["notice"]


def test_predict_flag_underflow_is_unavailable():
    diagnostic = {}
    condensation._wall_deposition_driving_pressure_pa(
        "Mg", 100.0, 115.0, diagnostic_out=diagnostic
    )
    assert diagnostic["wall_saturation_pressure_pa"] is None
    assert "no extrapolation available" in diagnostic["wall_saturation_pressure_refusal_reason"]


def test_predict_flag_pareto_unavailable_keeps_extrapolation():
    from types import SimpleNamespace
    from simulator.diagnostics import pressure_coating_pareto_diagnostic

    notice = {"authority_level": "extrapolated", "temperature_K": 500.0,
              "valid_range_K": [701.0, 1361.0], "reason": "outside source band"}
    sim = SimpleNamespace(condensation_model=SimpleNamespace(
        last_sticking_alpha_provenance_notice={
            "wall_saturation_pressure_extrapolations_by_species": {"Mg": {"wall": notice}}
        }))
    result = pressure_coating_pareto_diagnostic(sim)
    entry = result["by_species"]["Mg"]
    assert entry["status"] == "unavailable"
    assert entry["wall_saturation_pressure_extrapolations"]["wall"] == notice


def test_predict_flag_wall_history_keeps_both_source_band_misses():
    model = condensation.CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0, species_partial_pressures_mbar={"Mg": 1.0},
        gas_temperature_C=1700.0, campaign_name="C0",
    )
    for temperature in (500.0, 1500.0, 1000.0):
        wall_deposit_candidate_for_surface_kg(
            model, species="Mg", rate_kg_hr=1.0, T_cond_C=1200.0,
            melt_temperature_C=1700.0, wall_temperature_C=temperature - 273.15,
            surface_area_m2=1.0,
        )
    records = model.last_sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"]["Mg"]
    assert {record["temperature_K"] for record in records.values()} == {500.0, 1500.0}
    assert all(record["authority_level"] == "extrapolated" for record in records.values())


def test_scalar_alpha_s_range_extrapolation_is_honest_without_value_change():
    # Exercise an explicit scalar independently of the live Fe condensation fit.
    spec = {"form": "scalar", "value": 0.02, "temperature_range_K": [1700, 1800]}
    out_context: dict[str, object] = {"coefficient_spec": spec}
    out_value = condensation.alpha_s("Fe", 1600.0, out_context)
    out_eval = out_context["alpha_s_evaluation"]

    assert out_value.hex() == float(0.02).hex()
    assert out_eval["alpha_s_form"] == "scalar"
    assert out_eval["alpha_s_extrapolated"] is True
    assert out_eval["alpha_s_valid_range_K"] == [1700.0, 1800.0]
    assert out_eval["alpha_s_temperature_range_K"] == [1700.0, 1800.0]
    assert out_eval["alpha_s_temperature_below_valid_range"] is True
    assert "Fe alpha_s scalar coefficient extrapolated" in out_eval[
        "alpha_s_extrapolation_warning"
    ]
    assert "[1700, 1800]" in out_eval["alpha_s_extrapolation_warning"]

    in_context: dict[str, object] = {"coefficient_spec": spec}
    in_value = condensation.alpha_s("Fe", 1750.0, in_context)
    in_eval = in_context["alpha_s_evaluation"]

    assert in_value.hex() == float(0.02).hex()
    assert in_eval["alpha_s_extrapolated"] is False
    assert in_eval["alpha_s_valid_range_K"] == [1700.0, 1800.0]
    assert "alpha_s_extrapolation_warning" not in in_eval


def test_fe_scalar_alpha_record_reports_source_extrapolation_notice():
    value_ref = f"{condensation.STICKING_VALUE_REF_PREFIX}Fe.value"
    record = condensation._alpha_record(
        species="Fe",
        entry={"value_ref": value_ref},
        source=value_ref,
        T_K=1523.15,
    )
    notice = record["alpha_s_extrapolation_notice"]

    assert record["alpha_s"].hex() == float(0.02).hex()
    assert record["value_ref"] == value_ref
    assert notice["certified_band_K"] == [1700.0, 1800.0]
    assert notice["temperature_used_K"] == 1523.15
    assert notice["distance_below_band_K"] == pytest.approx(176.85)
    assert notice["distance_above_band_K"] == 0.0
    assert notice["source_fit"] == {
        "form": "scalar",
        "value": 0.02,
        "source_id": "kems-007-costa-2015",
        "source": record["source"],
        "source_url": record["source_url"],
    }
    assert notice["physical_bound"] == {
        "lower_exclusive": 0.0,
        "upper_inclusive": 1.0,
    }
    assert record["material_source"] == value_ref
    assert notice["authority_level"] == "extrapolated"
    assert record["alpha_s_physical_bound_engaged"] is False
    assert notice["bound_engaged"] is False


def test_fe_alpha_s_range_travels_through_stage_provenance():
    stage = CondensationStage(
        stage_number=1,
        label="Fe below source range",
        temp_range_C=(926.85, 926.85),
        target_species=["Fe"],
    )

    record = condensation._stage_alpha_record(stage, "Fe")
    wall = condensation._wall_alpha_record("Fe", T_K=1200.0)

    assert record["alpha_s"] == pytest.approx(wall["alpha_s"])
    assert record["temperature_range_K"] == [1443.0, 1633.0]
    assert record["alpha_s_valid_range_K"] == [1443.0, 1633.0]
    assert record["alpha_s_extrapolated"] is True
    assert record["alpha_s_temperature_below_valid_range"] is True
    assert record["alpha_s_domain_status"] == "out_of_domain"
    assert record["output_status"] == "status_bearing"
    assert record["alpha_s_extrapolation_method"] == "bounded_arrhenius"
    assert "Fe alpha_s arrhenius coefficient extrapolated" in record[
        "alpha_s_extrapolation_warning"
    ]


def test_scalar_fe_alpha_extrapolation_survives_stage_provenance():
    temperature_K = 1600.0
    temperature_C = temperature_K - condensation.CELSIUS_TO_KELVIN_OFFSET
    stage = CondensationStage(
        stage_number=1,
        label="Fe scalar below source range",
        temp_range_C=(temperature_C, temperature_C),
        target_species=["Fe"],
    )
    value_ref = f"{condensation.STICKING_VALUE_REF_PREFIX}Fe.value"
    materials = {
        "stages": {
            "1": {"alpha_s_by_species": {"Fe": {"value_ref": value_ref}}}
        }
    }

    record = condensation._stage_alpha_record(stage, "Fe", materials)

    assert record["alpha_s"].hex() == float(0.02).hex()
    assert record["temperature_range_K"] == [1700, 1800]
    assert record["alpha_s_valid_range_K"] == [1700.0, 1800.0]
    assert record["alpha_s_domain_status"] == "extrapolated"
    assert record["alpha_s_extrapolated"] is True
    assert record["output_status"] == "status_bearing"
    assert "Fe alpha_s scalar coefficient extrapolated" in record[
        "alpha_s_extrapolation_warning"
    ]
    assert record["stage_number"] == 1


def test_fe_tachibana_alpha_domain_and_bounded_extrapolation_provenance():
    value_ref = {"value_ref": condensation.STICKING_FE_CONDENSATION_VALUE_REF}
    in_band_temperature_K = 1523.15
    expected_in_band_alpha = condensation.alpha_s(
        "Fe", in_band_temperature_K, {"entry": value_ref},
    )
    in_band_record = condensation._sidecar_alpha_record(
        "Fe", T_K=in_band_temperature_K,
    )

    assert in_band_record["alpha_s"] == pytest.approx(expected_in_band_alpha)
    assert in_band_record["alpha_s_extrapolated"] is False
    assert in_band_record["alpha_s_domain_status"] == "in_domain"
    assert "alpha_s_extrapolation_warning" not in in_band_record
    assert "alpha_s_extrapolation_notice" not in in_band_record

    out_of_band_temperature_K = 1423.15
    expected_out_of_band_alpha = condensation.alpha_s(
        "Fe", out_of_band_temperature_K, {"entry": value_ref},
    )
    out_of_band_record = condensation._sidecar_alpha_record(
        "Fe", T_K=out_of_band_temperature_K,
    )

    assert out_of_band_record["alpha_s"] == pytest.approx(expected_out_of_band_alpha)
    assert out_of_band_record["alpha_s_extrapolated"] is True
    assert out_of_band_record["alpha_s_domain_status"] == "out_of_domain"
    assert out_of_band_record["alpha_s_extrapolation_method"] == "bounded_arrhenius"
    assert out_of_band_record["alpha_s_authority_level"] == "extrapolated"
    assert "Fe alpha_s arrhenius coefficient extrapolated" in out_of_band_record[
        "alpha_s_extrapolation_warning"
    ]
    assert "[1443, 1633]" in out_of_band_record["alpha_s_extrapolation_warning"]
    assert "Tachibana, Nagahara & Ozawa 2001" in out_of_band_record["alpha_s_cite"]
    assert out_of_band_record["citation_status"] == "CITED"
    assert "Tachibana, Nagahara & Ozawa 2001" in out_of_band_record["source"]


def test_wall_antoine_applied_path_reports_extrapolation_without_value_change():
    """Wall pure-Antoine honesty uses a metal rail (Ca), not SiO.

    SiO is a melt standard-reaction term (fit_target=standard_reaction_term),
    not a pure-species wall P_sat. Its oxide Antoine coefficients are not
    wall-condensation certified. Probe Antoine telemetry on Ca, which still
    has a pure-component condensed rail with a declared valid_range_K.
    """
    T_wall_K = 1900.0  # above Ca pure-component certified band
    local_pressure_pa = 100.0
    certified_range_K = condensation.VAPOR_PRESSURE_DATA["metals"]["Ca"][
        "valid_range_K"
    ]
    assert certified_range_K[0] < T_wall_K or certified_range_K[1] < T_wall_K
    baseline_pressure = condensation._wall_deposition_driving_pressure_pa(
        "Ca",
        local_pressure_pa,
        T_wall_K,
        reactive_product_backstop=False,
    )
    antoine_extrapolations: dict[str, dict[str, object]] = {}
    antoine_warnings: list[str] = []

    instrumented_pressure = condensation._wall_deposition_driving_pressure_pa(
        "Ca",
        local_pressure_pa,
        T_wall_K,
        reactive_product_backstop=False,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_warnings,
    )

    assert instrumented_pressure.hex() == baseline_pressure.hex()
    assert antoine_extrapolations["Ca"]["temperature_K"] == pytest.approx(
        T_wall_K
    )
    assert any(
        "Ca metal Antoine fit extrapolated beyond valid_range_K" in warning
        for warning in antoine_warnings
    )

    # SiO is a wall-reaction term, not a pure-SiO Antoine pressure. With no
    # wall pO2, use the d-402 pO2-free route and carry its status-bearing bound.
    sio_range = condensation.VAPOR_PRESSURE_DATA["oxide_vapors"]["SiO"][
        "valid_range_K"
    ]
    assert sio_range == [1400, 2273.15]
    sio_extrap: dict[str, dict[str, object]] = {}
    sio_warns: list[str] = []
    sio_driving_pressure = condensation._wall_deposition_driving_pressure_pa(
        "SiO",
        local_pressure_pa,
        1173.15,
        reactive_product_backstop=False,
        antoine_extrapolations=sio_extrap,
        antoine_extrapolation_warnings=sio_warns,
    )
    assert sio_driving_pressure > 0.0
    notice = sio_extrap["SiO"]
    assert notice["authority_level"] == "status_bearing"
    assert notice["reason"] == "wall_pO2_unknown_pO2_free_route_used"


def test_wall_deposit_query_reports_out_of_domain_antoine_prediction():
    magnesium_vapor = condensation._species_vapor_data(
        "Mg",
        vapor_pressure_data=condensation.VAPOR_PRESSURE_DATA,
    )
    pure_range_K = magnesium_vapor["pure_component_antoine"][
        "source_certified_range_K"
    ]
    # The midpoint stays inside Mg's total certified data rail while exceeding
    # the pure-component range required by the wall-saturation consumer.
    wall_temperature_K = (
        float(pure_range_K[1])
        + float(magnesium_vapor["total_source_certified_range_K"][1])
    ) / 2.0
    assert wall_temperature_K > float(pure_range_K[1])
    assert wall_temperature_K <= float(
        magnesium_vapor["total_source_certified_range_K"][1]
    )
    assert condensation._antoine_psat_pa("Mg", wall_temperature_K).hex() == (
        "0x1.8910042a323f1p+20"
    )

    model = condensation.CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=(
            wall_temperature_K - condensation.CELSIUS_TO_KELVIN_OFFSET
        ),
    )
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Mg": 1.0},
        campaign_name="C0",
    )
    warnings: list[str] = []

    candidate_kg = wall_deposit_candidate_for_surface_kg(
        model,
        species="Mg",
        rate_kg_hr=1.0,
        T_cond_C=model.condensation_temperatures_C["Mg"],
        melt_temperature_C=1700.0,
        wall_temperature_C=(
            wall_temperature_K - condensation.CELSIUS_TO_KELVIN_OFFSET
        ),
        surface_area_m2=model.wall_surface_area_m2,
        antoine_extrapolation_warnings=warnings,
    )

    assert candidate_kg == 0.0
    notice = model.last_sticking_alpha_provenance_notice[
        "wall_saturation_pressure_extrapolations_by_species"
    ]["Mg"]["default_pipe"]
    assert notice["authority_level"] == "extrapolated"
    assert notice["valid_range_K"] == pure_range_K
    assert notice["temperature_K"] == pytest.approx(wall_temperature_K)
    assert any(
        "metal_vapor_pressure_out_of_source_certified_range: species=Mg"
        in warning
        for warning in warnings
    )


def test_antoine_extrapolation_records_count_same_species_stage_and_wall():
    records: dict[str, dict[str, object]] = {}
    warnings: list[str] = []
    data = {"valid_range_K": (1400.0, 2200.0)}

    condensation._record_antoine_extrapolation(
        "SiO",
        1173.15,
        data,
        antoine_extrapolations=records,
        antoine_extrapolation_warnings=warnings,
    )
    condensation._record_antoine_extrapolation(
        "SiO",
        2300.0,
        data,
        antoine_extrapolations=records,
        antoine_extrapolation_warnings=warnings,
    )
    condensation._record_antoine_extrapolation(
        "SiO",
        2300.0,
        data,
        antoine_extrapolations=records,
        antoine_extrapolation_warnings=warnings,
    )
    condensation._record_antoine_extrapolation(
        "Ca",
        2300.0,
        data,
        antoine_extrapolations=records,
        antoine_extrapolation_warnings=warnings,
    )

    assert len(records) == 3
    assert "SiO" in records
    assert "Ca" in records
    assert {record["temperature_K"] for record in records.values()} == {
        1173.15,
        2300.0,
    }
    assert len(warnings) == 3


def test_wall_deposition_flux_telemetry_keeps_applied_flux_identical():
    # Use Ca pure-component rail (has wall Antoine). SiO is a melt
    # standard-reaction term without pure wall P_sat (see SiO row disposition).
    T_wall_K = 1900.0
    kwargs = dict(
        species="Ca",
        P_local_pa=100.0,
        T_surface_K=T_wall_K,
        alpha_s=0.02,
        pipe_diameter_m=0.05,
        T_gas_K=1700.0,
        overhead_pressure_pa=100.0,
        reactive_product_backstop=False,
    )
    baseline_flux = condensation._series_resistance_deposition_flux_mol_m2_s(
        **kwargs
    )
    antoine_extrapolations: dict[str, dict[str, object]] = {}
    antoine_warnings: list[str] = []

    instrumented_flux = condensation._series_resistance_deposition_flux_mol_m2_s(
        **kwargs,
        antoine_extrapolations=antoine_extrapolations,
        antoine_extrapolation_warnings=antoine_warnings,
    )

    assert instrumented_flux.hex() == baseline_flux.hex()
    assert "Ca" in antoine_extrapolations
    assert antoine_warnings


def test_sio_high_side_arrhenius_warning_surfaces_without_value_change():
    T_hot_K = 1900.0
    context: dict[str, object] = {}
    value = condensation.alpha_s("SiO", T_hot_K, context)
    expected = 0.52 * math.exp(-3685.0 / T_hot_K)
    evaluation = context["alpha_s_evaluation"]

    assert value.hex() == expected.hex()
    assert evaluation["alpha_s_extrapolated"] is True
    assert evaluation["alpha_s_temperature_above_valid_range"] is True
    assert evaluation["alpha_s_valid_range_K"] == [1000.0, 1800.0]
    assert "SiO alpha_s arrhenius coefficient extrapolated" in evaluation[
        "alpha_s_extrapolation_warning"
    ]
    assert "[1000, 1800]" in evaluation["alpha_s_extrapolation_warning"]

    in_context: dict[str, object] = {}
    in_value = condensation.alpha_s("SiO", 1500.0, in_context)
    in_expected = 0.52 * math.exp(-3685.0 / 1500.0)
    in_evaluation = in_context["alpha_s_evaluation"]

    assert in_value.hex() == in_expected.hex()
    assert in_evaluation["alpha_s_extrapolated"] is False
    assert "alpha_s_extrapolation_warning" not in in_evaluation


def test_sio_high_side_arrhenius_warning_reaches_alpha_provenance_report():
    segment = PipeSegment(
        name="hot_sio_wall",
        upstream_stage="stage_2",
        downstream_stage="stage_3",
        wall_temperature_C=1626.85,
        length_m=1.0,
        inner_diameter_m=0.05,
    )
    record = condensation._wall_alpha_record("SiO", segment=segment)

    assert record["alpha_s"].hex() == (
        0.52 * math.exp(-3685.0 / 1900.0)
    ).hex()
    assert record["alpha_s_extrapolated"] is True
    assert "alpha_s_extrapolation_warning" in record

    model = condensation.CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        wall_temperature_C=1626.85,
        overhead_pressure_mbar=1.0,
        species_partial_pressures_mbar={"SiO": 1.0},
        stage_area_m2_by_stage={
            str(stage.stage_number): 1.0 for stage in model.train.stages
        },
        pipe_segment_temperatures_C={
            segment.name: 1626.85 for segment in model.pipe_segments
        },
    )
    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1700.0),
    )
    warnings = route.sticking_alpha_provenance_notice.get(
        "alpha_s_extrapolation_warnings",
        [],
    )

    assert any(
        "SiO alpha_s arrhenius coefficient extrapolated" in warning
        and "[1000, 1800]" in warning
        for warning in warnings
    )


def test_cold_spot_stage_parser_rejects_numeric_lab_surface_suffix():
    segments = [
        PipeSegment(
            name="lab_surface",
            upstream_stage="lab_surface_1",
            downstream_stage="lab_surface_2",
            wall_temperature_C=500.0,
            length_m=1.0,
            inner_diameter_m=0.12,
        ),
        PipeSegment(
            name="production_stage",
            upstream_stage="stage_1",
            downstream_stage="stage_2",
            wall_temperature_C=500.0,
            length_m=1.0,
            inner_diameter_m=0.12,
        ),
    ]

    diagnostic = condensation.cold_spot_diagnostic(
        segments,
        {"SiO": 1.0},
        upstream_hot_wall_min_C=None,
    )

    assert {row["segment"] for row in diagnostic["findings"]} == {
        "production_stage"
    }


def test_free_molecular_hkl_incidence_uses_gas_temperature(monkeypatch):
    monkeypatch.setattr(
        condensation,
        "_wall_deposition_driving_pressure_pa",
        lambda *args, **kwargs: 1.0,
    )
    kwargs = {
        "species": "SiO",
        "P_local_pa": 1.0,
        "T_surface_K": 900.0,
        "alpha_s": 0.5,
        "regime_factor": 1.0,
    }

    cold_gas_flux = condensation._series_resistance_deposition_flux_mol_m2_s(
        **kwargs, T_gas_K=400.0
    )
    hot_gas_flux = condensation._series_resistance_deposition_flux_mol_m2_s(
        **kwargs, T_gas_K=1600.0
    )

    # J_inc is proportional to T_gas^-1/2 at fixed pressure and molecular mass.
    assert cold_gas_flux / hot_gas_flux == pytest.approx(2.0)


@pytest.mark.parametrize(
    ("source_class", "expected_status", "expected_output_status"),
    [
        ("internal-analytical", "UNCERTIFIED", "status_bearing"),
        ("cited_hkl_accommodation", "sourced", "sourced_with_surface_proxy"),
    ],
)
def test_cold_wall_source_class_controls_certification(
    monkeypatch, source_class, expected_status, expected_output_status
):
    monkeypatch.setattr(
        condensation,
        "_cold_wall_condensation_spec",
        lambda species: {
            "value": 1.0,
            "source": "test cold-wall source",
            "source_url": "https://example.invalid/source",
            "source_class": source_class,
            "status": "CITED",
            "output_status": "sourced_with_surface_proxy",
            "uncertainty_envelope": [0.5, 1.0],
            "uncertainty_flag": "test",
        },
    )
    record = condensation._cold_wall_condensation_record_payload("SiO", {})

    assert record["status"] == expected_status
    assert record["output_status"] == expected_output_status
    if source_class == "internal-analytical":
        assert "cannot certify" in record["certification_status_reason"]
