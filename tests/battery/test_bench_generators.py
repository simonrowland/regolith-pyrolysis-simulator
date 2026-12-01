from dataclasses import replace
from decimal import Decimal
import math
from pathlib import Path

import yaml

import pytest

from simulator.battery.consumer_inputs import collect_consumer_inputs, REQUIREMENTS
from simulator.battery.generators import engine_point_requests, kems_case, vacuum_pyrolysis_preset
from simulator.battery.enums import AmountBasis, BenchIdentityBasis, MethodToken, ValueKind
from simulator.battery.records import (
    Bench, BenchIdentity, BenchReference, Composition, Sample, State, Value,
    Derivation, FO2Control, ThermalSchedule, ThermalPoint, ApparatusGeometry,
    Located,
)
from simulator.battery.waypoints import (
    charge_moles_by_species, oxygen_condition, consumer_readiness,
    ENGINE_POINT_CONSUMERS, WaypointAuthority, ReadinessStatus, GapReason,
)
from tests.battery import factories as f


def case(*, single=False, pressure="1", oxygen=True):
    """Knudsen fixture with explicit sample pressure for prediction.

    Experiment ``total_pressure_Pa`` remains chamber background. Observation
    ``point_conditions.total_pressure_Pa`` is source-grounded in-cell evidence
    so engine-point / composition tests do not inherit chamber as system P.
    Vacuum-bound oxygen tests that mean to use experiment total must clear the
    observation pressure and use a non-Knudsen method (or assert the Knudsen gap).
    """
    experiment = replace(f.kems_experiment(total_P=Decimal(pressure)),
        sample=Sample(mass_kg=f.located(Value.point_of("0.0001")),
            printed_composition=f.located({"MgO": Decimal(100)} if single else {"MgO": Decimal(50), "SiO2": Decimal(50)})),
        thermal_schedule=ThermalSchedule(points=(
            ThermalPoint(f.located(Value.point_of(0)), f.located(Value.point_of(1400))),
            ThermalPoint(f.located(Value.point_of(3600)), f.located(Value.point_of(1400))),
        )))
    geometry = ApparatusGeometry(orifice_diameter_m=f.located(Value.point_of("0.001")),
        orifice_area_m2=f.located(Value.point_of(str(math.pi * .001**2 / 4))),
        clausing_factor=f.located(Value.point_of("0.5")))
    bench = Bench("bench", "work-1", BenchIdentity(BenchIdentityBasis.DESCRIBED_IN_THIS_WORK),
                  geometry=geometry, cell_material_and_liner=f.located("Pt"))
    point = {
        "temperature_K": f.located(Decimal(1400)),
        # Explicit sample pressure (not chamber inheritance) for prediction routes.
        "total_pressure_Pa": f.located(Decimal(pressure)),
    }
    if oxygen:
        point["fO2_log"] = f.located(Decimal(-9))
    observation = replace(f.observation("obs", experiment.experiment_id, f.o2_identity(), 1), point_conditions=point)
    return experiment, bench, observation


def _clear_sample_pressure(observation):
    return replace(
        observation,
        point_conditions={
            key: value
            for key, value in observation.point_conditions.items()
            if key != "total_pressure_Pa"
        },
    )


def _as_langmuir(experiment):
    """Non-Knudsen method: experiment total may still feed oxygen derivations."""
    return replace(experiment, method=State.of(MethodToken.LANGMUIR_FREE_EVAPORATION))


def complete_kems():
    experiment, bench, observation = case(single=True)
    conditions = dict(observation.point_conditions)
    conditions.update({name: f.located(value) for name, value in {
        "post_mass_kg": Decimal("0.00009"), "purity_fraction": Decimal("0.999"),
        "temperature_uncertainty_K": Decimal(2), "repeat_count": Decimal(3), "hold_duration_s": Decimal(3600),
        "temperature_program": {"mode": "isothermal", "start_K": 1400, "end_K": 1400,
            "step_K": 1, "range_status": "reported", "isothermal_hold": {
                "temperature_K": 1400, "temperature_uncertainty_K": 2, "duration_h": 1}},
        "calibration": {"standard": "Ag", "method": "reference", "sensitivity_factor": 1,
                        "sensitivity_factor_units": "A/Pa", "source_locator": "p. 2"},
        "measurement_selectors": ({"observable_id": "obs", "observable": "partial_pressure_pa",
                                  "species": "Mg", "evidence_scope": "species"},),
    }.items()})
    experiment = replace(experiment, apparatus=replace(experiment.apparatus, calibration=None))
    return experiment, bench, replace(observation, point_conditions=conditions)


def complete_rps():
    experiment, bench, observation = case()
    observation = replace(observation, point_conditions={**observation.point_conditions, "surfaces": f.located(({
        "id": "wall", "area_m2": .001, "temperature_C": 25,
    },))})
    boundary = {key: {**value, "source_class": "literature_sidecar", "citation_id": "paper", "extraction_note": "p. 1"}
        for key, value in {"background_gas": {"species": "Ar"}, "imposed_flow": {"value": 10, "unit": "sccm"},
                           "pressure_control": {"mode": "regulated"}}.items()}
    observation = replace(observation, point_conditions={**observation.point_conditions, "gas_boundary": f.located(boundary)})
    model = {"surfaces": {"wall": {"role": "chamber_wall", "view_factor_from_melt": .2,
                                  "line_of_sight_to_melt": True}},
        "feedstock_id": "test-feed", "furnace_ceiling_C": 1200}
    return experiment, bench, observation, model


def test_fifty_observation_masses_never_collapse_and_are_derived():
    experiment, bench, observation = case()
    experiment = replace(experiment, sample=Sample())
    points = []
    for index in range(50):
        mass = Decimal(index + 1) / Decimal(1000000)
        point = replace(observation, observation_id=f"obs-{index}", point_conditions={
            "mass_kg": f.located(mass), "printed_composition": f.located({"MgO": 100})})
        result = charge_moles_by_species(experiment, bench, point)["MgO"].selected
        assert result.authority is WaypointAuthority.DERIVED
        assert result.inputs == (f"observation[obs-{index}].point_conditions.mass_kg",
                                 f"observation[obs-{index}].point_conditions.printed_composition")
        points.append(result.value.point)
    assert len(set(points)) == 50
    assert not charge_moles_by_species(experiment, bench)
    assert float(points[0]) == pytest.approx(1e-6 / .040304, rel=1e-4)


def test_uncontrolled_oxygen_refuses_every_engine():
    experiment, bench, observation = case(oxygen=False)
    assert oxygen_condition(experiment, bench, observation).selected is None
    results = engine_point_requests(collect_consumer_inputs(experiment, bench, observation))
    assert len(results) == len(ENGINE_POINT_CONSUMERS)
    assert all(result.payload is None for result in results)
    assert all(any(gap.waypoint == "oxygen_condition" for gap in result.readiness.gaps) for result in results)


def test_activity_readiness_fills_nested_unknown_phase_and_emits_its_flag():
    from simulator.battery.waypoints import (
        MELT_ACTIVITY_REFERENCE_FALLBACK_DESTINATION,
    )
    from simulator.battery.generators.bench import activity_request_for_engine

    experiment = f.tabulation_experiment(T_K=Decimal("1643.15"))
    identity = f.activity_identity(formula="SiO2", component_basis="SiO2")
    standard_state = identity.reference_state.value
    identity = replace(
        identity,
        reference_state=State.of(
            replace(
                standard_state,
                endmember=replace(
                    standard_state.endmember,
                    phase=State.unknown("phase not reported"),
                    polymorph=None,
                ),
                reference_pressure_bar=Decimal("1"),
            )
        ),
    )
    observation = f.observation(
        "activity-readiness-unknown-phase",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
    )

    request = activity_request_for_engine(
        experiment, observation, "internal-analytical"
    )

    assert request is not None
    assert request.payload is not None
    route = request.provenance["output_routes"]["reference_state"]
    assert route["authority"] == "assumed"
    notice = route["notice"]
    assert notice["destination"] == MELT_ACTIVITY_REFERENCE_FALLBACK_DESTINATION
    assert notice["reason"].startswith(f"{notice['destination']}:")
    assert any(
        flag["flag_id"] == "activity_reference_default"
        and flag["notice"] == notice
        for flag in request.readiness.flags
    )


def test_activity_readiness_keeps_printed_henrian_frame_mismatch():
    from simulator.battery.enums import ReferenceStateConvention
    from simulator.battery.generators.bench import activity_request_for_engine

    experiment = f.tabulation_experiment(T_K=Decimal("1643.15"))
    identity = f.activity_identity(
        formula="SiO2",
        convention=ReferenceStateConvention.HENRIAN_LIQUID,
        component_basis="SiO2",
    )
    original = identity.reference_state.value
    identity = replace(
        identity,
        reference_state=State.of(
            replace(
                original,
                endmember=replace(
                    original.endmember,
                    phase=State.unknown("phase not reported"),
                ),
            )
        ),
    )
    observation = f.observation(
        "activity-henrian-unknown-phase",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
    )

    request = activity_request_for_engine(
        experiment, observation, "internal-analytical"
    )

    assert request is not None
    assert request.payload is None
    assert any(gap.waypoint == "reference_state" for gap in request.readiness.gaps)
    assert observation.identity.reference_state.value.convention is ReferenceStateConvention.HENRIAN_LIQUID


def test_activity_readiness_keeps_fully_typed_crystal_reference():
    from simulator.battery.enums import Phase
    from simulator.battery.generators.bench import activity_request_for_engine

    experiment = f.tabulation_experiment(T_K=Decimal("2000"))
    identity = f.activity_identity(
        formula="CaO",
        T_K=Decimal("2000"),
        endmember_phase=Phase.CR,
        component_basis="CaO",
    )
    observation = f.observation(
        "activity-typed-crystal-reference",
        experiment.experiment_id,
        identity,
        Decimal("0.2"),
    )

    request = activity_request_for_engine(
        experiment, observation, "internal-analytical"
    )

    assert request is not None
    assert request.payload is None
    assert any(gap.waypoint == "reference_state" for gap in request.readiness.gaps)
    assert observation.identity.reference_state.value.endmember.phase.value is Phase.CR


def test_lpi_trace_sulfur_is_excluded_from_engine_point_composition():
    from simulator.battery.migrate import Migrator, REPO_ROOT, wt_pct_to_mole_fraction
    from simulator.battery.waypoints import _engine_printed_oxides, normalized_composition

    migrator = Migrator()
    migrator._migrate_extract(
        REPO_ROOT / "data/literature/extracts/lpi-lunar-soils.yaml"
    )
    lpi_observation = next(
        row
        for row in migrator.result.observations.values()
        if "lpi_1983_soil_10002_provenance_and_characterization"
        in row.observation_id
    )
    printed = lpi_observation.point_conditions["printed_composition"]
    assert printed.state.is_value
    assert printed.state.value["S"] == "0.12"

    experiment, bench, template = case()
    observation = replace(
        lpi_observation,
        experiment_id=experiment.experiment_id,
        point_conditions={
            **template.point_conditions,
            **lpi_observation.point_conditions,
        },
    )
    normalized = normalized_composition(experiment, bench, observation).selected
    assert normalized is not None
    assert "S" not in normalized.value
    assert "SO3" not in normalized.value
    assert normalized.value == {
        "SiO2": Decimal("0.4482179563822329719411890738"),
        "TiO2": Decimal("0.06198483717310117768844669253"),
        "Al2O3": Decimal("0.08520184745324768904604932940"),
        "Cr2O3": Decimal("0.001260807500710294509781235738"),
        "FeO": Decimal("0.1363876711001578529321725113"),
        "MnO": Decimal("0.001800931385365283375364425907"),
        "MgO": Decimal("0.1229854768329683614376478292"),
        "CaO": Decimal("0.1360065465485117312513237041"),
        "Na2O": Decimal("0.004843918023047031788070297471"),
        "K2O": Decimal("0.001084999714845602663994452366"),
        "P2O5": Decimal("0.0002250078858120033659604482770"),
    }

    engine_wt, _exempt, _notice, _feot = _engine_printed_oxides(printed.state.value)
    assert engine_wt is not None
    expected = wt_pct_to_mole_fraction(engine_wt).as_map()
    expected_payload = {name: float(amount) for name, amount in expected.items()}
    assert {name: float(amount) for name, amount in normalized.value.items()} == pytest.approx(
        expected_payload, abs=1e-12
    )

    requests = engine_point_requests(
        collect_consumer_inputs(experiment, bench, observation)
    )
    assert requests and all(request.payload is not None for request in requests)
    for request in requests:
        composition_mol = request.payload["composition_mol"]
        assert "S" not in composition_mol
        assert "SO3" not in composition_mol
        assert composition_mol == pytest.approx(expected_payload, abs=1e-12)


def test_vacuum_total_pressure_supplies_flagged_oxygen_bound_to_engine():
    experiment, bench, observation = case(oxygen=False, pressure="1e-4")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    experiment = replace(experiment, pressure_environment=replace(
        experiment.pressure_environment,
        total_pressure_Pa=f.located(
            Value(ValueKind.BOUND, bound_operator="<", bound_value=Decimal("1e-4")),
            note="printed vacuum during run",
        ),
    ))
    inputs = collect_consumer_inputs(experiment, bench, observation)
    oxygen = inputs.waypoints["oxygen_condition"].selected
    assert oxygen is not None
    assert oxygen.route == "vacuum_total_pressure_upper_bound"
    assert oxygen.authority is WaypointAuthority.EXTRAPOLATED
    assert oxygen.value.point == Decimal("-9")
    assert oxygen.notice is not None
    assert "upper bound from printed vacuum 0.0001 Pa" in oxygen.notice
    assert "bound, not a measurement" in oxygen.notice
    results = engine_point_requests(inputs)
    assert all(result.payload is not None for result in results)
    for result in results:
        output = result.provenance["output_routes"]["fO2_log"]
        assert output["authority"] == "extrapolated"
        assert output["method_class"] == "calculated"
        assert output["notice"] == oxygen.notice


def test_converted_printed_run_vacuum_supplies_oxygen_bound():
    experiment, bench, observation = case(oxygen=False, pressure="1e-4")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    pressure = Located(
        State.of(Value.point_of("0.01333223684210526315789473684")),
        locator=f.loc(note="printed vacuum during run"),
        inference=Derivation(
            "Torr_to_Pa",
            ("P_Pa = P_Torr × 101325 / 760", "original_unit=Torr"),
            (),
            "Pa",
        ),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment, total_pressure_Pa=pressure
        ),
    )
    selected = oxygen_condition(experiment, bench, observation).selected
    assert selected is not None
    assert selected.route == "vacuum_total_pressure_upper_bound"
    assert selected.value.point == pytest.approx(Decimal("-6.8750969798670607"))


def test_approximate_printed_run_vacuum_stays_approximate():
    experiment, bench, observation = case(oxygen=False, pressure="1e-4")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=f.located(
                Value(ValueKind.POINT, point=Decimal("1e-5"), approximate=True),
                note="printed vacuum during run",
            ),
        ),
    )
    selected = oxygen_condition(experiment, bench, observation).selected
    assert selected is not None
    assert selected.route == "vacuum_total_pressure_upper_bound"
    assert selected.value.approximate is True
    assert selected.notice is not None
    assert "approximate upper bound from printed vacuum 0.00001 Pa" in selected.notice


def test_oxygen_precedence_keeps_printed_and_derived_routes_above_vacuum_bound():
    experiment, bench, observation = case(pressure="1e-4")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=f.located(
                Value(
                    ValueKind.BOUND,
                    bound_operator="<",
                    bound_value=Decimal("1e-4"),
                ),
                note="printed vacuum during run",
            ),
        ),
    )
    printed_result = oxygen_condition(experiment, bench, observation)
    assert {route.route for route in printed_result.routes} == {
        "observation_fO2_log",
        "vacuum_total_pressure_upper_bound",
    }
    assert printed_result.selected is not None
    assert printed_result.selected.authority is WaypointAuthority.PRINTED
    assert printed_result.selected.route == "observation_fO2_log"

    derived_observation = replace(observation, point_conditions={
        "temperature_K": f.located(Decimal(1400)),
        "fO2_Pa": f.located(Value.point_of("1e-5")),
    })
    derived_result = oxygen_condition(experiment, bench, derived_observation)
    assert {route.route for route in derived_result.routes} == {
        "observation_fO2_Pa_to_log_fO2",
        "vacuum_total_pressure_upper_bound",
    }
    assert derived_result.selected is not None
    assert derived_result.selected.authority is WaypointAuthority.DERIVED
    assert derived_result.selected.route == "observation_fO2_Pa_to_log_fO2"


def test_apparatus_ultimate_vacuum_without_run_pressure_refuses_oxygen_bound():
    experiment, bench, observation = case(oxygen=False)
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    pressure = replace(
        experiment.pressure_environment,
        total_pressure_Pa=Located(State.unknown("apparatus-only ultimate vacuum")),
        pumping={"base_pressure_Pa": f.located(Value.point_of("1e-4"))},
    )
    experiment = replace(experiment, pressure_environment=pressure)
    result = oxygen_condition(experiment, bench, observation)
    assert result.selected is None
    assert not any(route.route == "vacuum_total_pressure_upper_bound" for route in result.routes)


def test_inferred_run_pressure_refuses_oxygen_bound():
    experiment, bench, observation = case(oxygen=False, pressure="1e-4")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    inferred = Located(
        State.of(Value.point_of("1e-4")),
        locator=f.loc(note="vacuum inferred from gas load and pumping speed"),
        inference=Derivation("Q_over_S", ("Q", "S"), (), "Pa"),
    )
    experiment = replace(
        experiment,
        pressure_environment=replace(
            experiment.pressure_environment,
            total_pressure_Pa=inferred,
        ),
    )
    result = oxygen_condition(experiment, bench, observation)
    assert result.selected is None
    assert not any(
        route.route == "vacuum_total_pressure_upper_bound" for route in result.routes
    )


def test_buffer_derivation_and_domain():
    experiment, bench, observation = case(oxygen=False, pressure="100000")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    experiment = replace(experiment, fO2_control=FO2Control(State.unknown("buffer"), buffer=f.located("IW")))
    observation = replace(observation, point_conditions={"temperature_K": f.located(Decimal(1000))})
    result = oxygen_condition(experiment, bench, observation).selected
    assert result.authority is WaypointAuthority.DERIVED
    assert result.value.point == Decimal("-20.787")
    assert "experiment.fO2_control.buffer" in result.inputs
    assert any("temperature_K" in name for name in result.inputs)
    outside = replace(observation, point_conditions={"temperature_K": f.located(Decimal(2000))})
    assert oxygen_condition(experiment, bench, outside).selected is None


def test_printed_gas_composition_derives_oxygen():
    experiment, bench, observation = case(oxygen=False, pressure="100000")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    observation = replace(observation, point_conditions={**observation.point_conditions,
        "gas_composition": f.located(Composition("gas", (("O2", Decimal(".2")), ("Ar", Decimal(".8"))), AmountBasis.MOLE_FRACTION))})
    result = oxygen_condition(experiment, bench, observation).selected
    assert result.authority is WaypointAuthority.DERIVED
    assert float(result.value.point) == pytest.approx(math.log10(.2))


def test_printed_control_pressure_outranks_gas_composition_derivation():
    """A printed fO2-control pO2 is direct evidence; the observation
    gas_composition x_O2 * P_total derivation must not shadow it."""
    experiment, bench, observation = case(oxygen=False, pressure="100000")
    experiment = _as_langmuir(experiment)
    observation = _clear_sample_pressure(observation)
    experiment = replace(experiment, fO2_control=FO2Control(State.unknown("channel"),
        oxygen_partial_pressure_Pa=f.located(Value.point_of(1))))
    observation = replace(observation, point_conditions={**observation.point_conditions,
        "gas_composition": f.located(Composition("gas", (("O2", Decimal(".2")), ("Ar", Decimal(".8"))), AmountBasis.MOLE_FRACTION))})
    result = oxygen_condition(experiment, bench, observation)
    assert result.selected.authority is WaypointAuthority.DERIVED
    assert result.selected.route == "oxygen_partial_pressure_to_log_fO2"
    assert result.selected.value.point == -5
    assert "observation_gas_composition" in {route.route for route in result.routes}


def test_point_oxygen_pressure_derives_log_units():
    experiment, bench, observation = case(oxygen=False)
    observation = replace(observation, point_conditions={"fO2_Pa": f.located(Value.point_of("0.001"))})
    result = oxygen_condition(experiment, bench, observation).selected
    assert result.authority is WaypointAuthority.DERIVED
    assert result.value.point == -8
    assert result.inputs == ("observation[obs].point_conditions.fO2_Pa",)


@pytest.mark.parametrize("reduced,oxidized", [("CO", "CO2"), ("H2", "H2O")])
def test_gas_couple_route_obeys_mass_action(reduced, oxidized):
    experiment, bench, observation = case(oxygen=False)
    values = []
    for ratio in (Decimal(1), Decimal(100)):
        composition = Composition("gas", ((reduced, 1 / (1 + ratio)),
            (oxidized, ratio / (1 + ratio))), AmountBasis.MOLE_FRACTION)
        point = replace(observation, point_conditions={**observation.point_conditions,
            "gas_composition": f.located(composition)})
        selected = oxygen_condition(experiment, bench, point).selected
        assert selected.authority is WaypointAuthority.DERIVED
        assert selected.route == "observation_gas_couple_equilibrium"
        assert "observation[obs].point_conditions.temperature_K" in selected.inputs
        values.append(float(selected.value.point))
    # M + 1/2 O2 = MO: fO2=(pMO/(K*pM))**2 at fixed T.
    assert values[1] - values[0] == pytest.approx(4)


def test_engine_inputs_active_set_and_provenance():
    experiment, bench, observation = case()
    bench = replace(bench, identity=BenchIdentity(BenchIdentityBasis.CITED_BY_AUTHOR,
        ref=BenchReference("cited", "Earlier apparatus paper", ("apparatus",), f.loc(source_path="cited.pdf", page=7))))
    inputs = collect_consumer_inputs(experiment, bench, observation)
    results = engine_point_requests(inputs)
    assert {item.payload["engine"] for item in results} == {
        "internal-analytical", "alphamelts", "thermoengine", "vaporock", "magemin", "cached-real", "openimcc"}
    for result in results:
        assert result.payload["temperature_C"] == 1126.85
        assert result.payload["pressure_bar"] == 1e-5
        assert result.payload["fO2_log"] == -9
        assert result.provenance["bench_identity"]["ref"]["locator"]["source_path"] == "cited.pdf"
        assert "experiment.thermal_schedule.points[0].temperature_K" in result.provenance["evidence"]
    inferred = replace(bench, identity=BenchIdentity(BenchIdentityBasis.INFERRED_FROM_EMBEDDED_EVIDENCE, reason="embedded"))
    result = engine_point_requests(collect_consumer_inputs(experiment, inferred, observation))[0]
    assert result.provenance["bench_identity"]["basis"] == "inferred_from_embedded_evidence"


def test_sossi_measured_compositions_replace_recipe_and_preserve_recipe_notice():
    root = Path(__file__).parents[2]
    path = root / "data/literature/extracts/sossi-2020-cu-zn-isotope-evap-formalism.yaml"
    extract = yaml.safe_load(path.read_text(encoding="utf-8"))
    experiments = {
        item["experiment_id"]: item for item in extract["experiments"] if item.get("sample")
    }
    mixes = {}
    recipe_extract = yaml.safe_load(
        (root / "data/literature/extracts/yam1983.yaml").read_text(encoding="utf-8")
    )
    recipe_relation = recipe_extract["experiments"][0]["sample"]["initial_composition"]["inference"]["relation"]
    measured_relation = next(iter(experiments.values()))["sample"]["initial_composition"]["inference"]["relation"]
    assert {recipe_relation, measured_relation} == {
        "calculated_from_printed_recipe_or_aimed_target",
        "measured_oxide_wt_pct_and_trace_ppm_to_oxide_mole_fraction",
    }

    def collect_mix_values(value):
        if isinstance(value, dict):
            if value.get("run") is not None and value.get("starting_mix") is not None:
                mixes.setdefault(value["run"], set()).add(value["starting_mix"])
            for child in value.values():
                collect_mix_values(child)
        elif isinstance(value, list):
            for child in value:
                collect_mix_values(child)

    collect_mix_values(extract)
    assert len(experiments) == 36
    assert len(mixes) == 36
    assert all(len(values) == 1 for values in mixes.values())
    expected_components = {
        "Metalloids": {
            "CaO": "0.184173189820", "Al2O3": "0.061040917494", "SiO2": "0.407498649620",
            "MgO": "0.226385291377", "FeO": "0.119155024992", "CuO0.5": "0.000872226180",
            "ZnO": "0.000874700516",
        },
        "Cu-Zn": {
            "CaO": "0.178646943159", "Al2O3": "0.059209341645", "SiO2": "0.395271364779",
            "MgO": "0.219592440789", "FeO": "0.115579694296", "CuO0.5": "0.014498540589",
            "ZnO": "0.017201674743",
        },
    }

    for experiment in experiments.values():
        mix = next(iter(mixes[experiment["locator"]["record"]]))
        composition = experiment["sample"]["initial_composition"]
        value = composition["state"]["value"]
        species = dict(value["components"])
        assert species == expected_components[mix]
        assert value["basis"] == "sossi_2020_measured_oxide_mole_fraction"
        assert composition["method_class"] == "calculated"
        assert composition["inference"]["relation"] == "measured_oxide_wt_pct_and_trace_ppm_to_oxide_mole_fraction"
        assert "FeO" in species and "Fe2O3" not in species
        assert "CuO0.5" in species and "ZnO" in species
        assert f"starting_material_measured_concentrations[{mix}]" in " ".join(composition["inference"]["inputs"])

    experiment, bench, observation = case()
    composition = Composition("printed_recipe", (("MgO", Decimal(".25")), ("SiO2", Decimal(".75"))), AmountBasis.MOLE_FRACTION)
    sample = replace(experiment.sample, printed_composition=None, initial_composition=Located(
        State.of(composition), locator=f.loc(),
        inference=Derivation(relation=recipe_relation, inputs=("recipe",), parameters=(), output_unit="mole_fraction"),
    ))
    result = engine_point_requests(collect_consumer_inputs(replace(experiment, sample=sample), bench, observation))[0]
    assert result.payload["composition_method_class"] == "calculated"
    assert "calculated from printed recipe/aimed target" in result.payload["composition_notice"]
    assert "calculated from measured composition" not in result.payload["composition_notice"]
    assert "recipe" in result.payload["composition_notice"]
    route = result.provenance["output_routes"]["composition_mol"]
    assert route["method_class"] == "calculated"
    assert route["notice"] == result.payload["composition_notice"]

    measured_sample = replace(sample, initial_composition=replace(
        sample.initial_composition,
        inference=replace(sample.initial_composition.inference, relation=measured_relation),
    ))
    measured_result = engine_point_requests(
        collect_consumer_inputs(replace(experiment, sample=measured_sample), bench, observation)
    )[0]
    assert "calculated from measured composition" in measured_result.payload["composition_notice"]
    assert measured_result.provenance["output_routes"]["composition_mol"]["notice"] == measured_result.payload["composition_notice"]


def test_unknown_composition_relation_is_a_typed_per_row_refusal():
    experiment, bench, observation = case()
    composition = Composition("unknown_relation", (("MgO", Decimal(".25")), ("SiO2", Decimal(".75"))), AmountBasis.MOLE_FRACTION)
    sample = replace(experiment.sample, printed_composition=None, initial_composition=Located(
        State.of(composition), locator=f.loc(),
        inference=Derivation(relation="not_a_production_relation", inputs=("unknown",), parameters=(), output_unit="mole_fraction"),
    ))
    readiness = consumer_readiness(replace(experiment, sample=sample), bench, observation)
    assert {item.consumer for item in readiness} >= {"kems", "rps", "engine_point"}
    inputs = collect_consumer_inputs(replace(experiment, sample=sample), bench, observation)
    composition_result = inputs.waypoints["normalized_composition"]
    assert composition_result.selected is None
    assert composition_result.absence is not None
    assert composition_result.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM
    assert any("not_a_production_relation" in path for path in composition_result.absence.missing)


def test_binary_complement_wt_percent_relation_normalizes_generically():
    experiment, bench, observation = case()
    sample = replace(experiment.sample, initial_composition=None, printed_composition=Located(
        State.of({"K2O": Decimal("50"), "SiO2": Decimal("50")}), locator=f.loc(),
        inference=Derivation(
            relation="SiO2_wt_pct=100-K2O_wt_pct;wt_pct_to_mole_fraction",
            inputs=("printed K2O wt%", "SiO2=100-K2O", "original_unit=wt_pct"),
            parameters=(), output_unit="mole_fraction",
        ),
    ))
    result = collect_consumer_inputs(replace(experiment, sample=sample), bench, observation)
    selected = result.waypoints["normalized_composition"].selected
    assert selected is not None
    assert abs(selected.value["K2O"] - Decimal("0.38945")) < Decimal("0.00001")
    assert abs(selected.value["SiO2"] - Decimal("0.61055")) < Decimal("0.00001")
    assert "printed binary oxide wt% composition" in selected.notice


def test_binary_complement_relation_refuses_printed_trace_third_component():
    experiment, bench, observation = case()
    sample = replace(experiment.sample, initial_composition=None, printed_composition=Located(
        State.of({"K2O": Decimal("50"), "SiO2": Decimal("50"), "Cl": Decimal("0.01")}),
        locator=f.loc(),
        inference=Derivation(
            relation="SiO2_wt_pct=100-K2O_wt_pct;wt_pct_to_mole_fraction",
            inputs=("printed K2O wt%", "SiO2=100-K2O", "original_unit=wt_pct"),
            parameters=(), output_unit="mole_fraction",
        ),
    ))

    result = collect_consumer_inputs(replace(experiment, sample=sample), bench, observation)
    composition = result.waypoints["normalized_composition"]

    assert composition.selected is None
    assert composition.absence is not None
    assert composition.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM
    assert any(
        "SiO2_wt_pct=100-K2O_wt_pct;wt_pct_to_mole_fraction" in path
        for path in composition.absence.missing
    )


def test_production_wt_pct_relation_reaches_engine_notice():
    experiment, bench, observation = case()
    composition = Composition("printed_oxides", (("MgO", Decimal(".25")), ("SiO2", Decimal(".75"))), AmountBasis.MOLE_FRACTION)
    sample = replace(experiment.sample, printed_composition=None, initial_composition=Located(
        State.of(composition), locator=f.loc(),
        inference=Derivation(relation="wt_pct_to_mole_fraction", inputs=("original_unit=wt_pct",), parameters=(), output_unit="mole_fraction"),
    ))
    result = engine_point_requests(
        collect_consumer_inputs(replace(experiment, sample=sample), bench, observation)
    )[0]
    assert result.payload["composition_method_class"] == "calculated"
    assert "calculated from printed oxide wt% composition" in result.payload["composition_notice"]
    assert result.provenance["output_routes"]["composition_mol"]["notice"] == result.payload["composition_notice"]


@pytest.mark.parametrize("name", ["temperature_K", "total_pressure_Pa", "fO2_log"])
def test_engine_bounds_are_preserved_and_refused_without_midpoint(name):
    experiment, bench, observation = case()
    interval = Value(ValueKind.INTERVAL, interval_low=Decimal(1), interval_high=Decimal(2))
    observation = replace(observation, point_conditions={**observation.point_conditions, name: f.located(interval)})
    results = engine_point_requests(collect_consumer_inputs(experiment, bench, observation))
    assert all(result.payload is None for result in results)
    waypoint = {"total_pressure_Pa": "pressure_boundary", "fO2_log": "oxygen_condition"}.get(name, name)
    assert results[0].provenance["waypoints"][waypoint]["selected"]["value"]["kind"] == "interval"


@pytest.mark.parametrize("name", ["temperature_K", "total_pressure_Pa", "fO2_log"])
def test_engine_interval_refusal_is_typed_interval_needs_point(name):
    """An interval is a real printed fact; the engine needs a point. The typed
    refusal must say so — 'interval printed, engine needs point' — rather than
    the generic unsupported-print-form kind (t-953)."""
    experiment, bench, observation = case()
    interval = Value(ValueKind.INTERVAL, interval_low=Decimal(1), interval_high=Decimal(2))
    observation = replace(observation, point_conditions={**observation.point_conditions, name: f.located(interval)})
    results = engine_point_requests(collect_consumer_inputs(experiment, bench, observation))
    waypoint = {"total_pressure_Pa": "pressure_boundary", "fO2_log": "oxygen_condition"}.get(name, name)
    assert all(result.payload is None for result in results)
    for result in results:
        assert result.readiness.status is ReadinessStatus.GAP
        assert any(gap.waypoint == waypoint and gap.reason is GapReason.INTERVAL_NEEDS_POINT
                   for gap in result.readiness.gaps), result.readiness.gaps


def test_engine_bound_refusal_stays_unsupported_print_form():
    """Only the interval form is re-typed; bounds keep the generic refusal."""
    experiment, bench, observation = case()
    bound = Value(ValueKind.BOUND, bound_operator="<=", bound_value=Decimal(2))
    observation = replace(observation, point_conditions={**observation.point_conditions, "fO2_log": f.located(bound)})
    results = engine_point_requests(collect_consumer_inputs(experiment, bench, observation))
    assert all(result.payload is None for result in results)
    for result in results:
        assert any(gap.waypoint == "oxygen_condition" and gap.reason is GapReason.UNSUPPORTED_PRINT_FORM
                   for gap in result.readiness.gaps), result.readiness.gaps


def test_single_species_is_not_applicable():
    results = engine_point_requests(collect_consumer_inputs(*case(single=True)))
    assert all(result.readiness.status is ReadinessStatus.NOT_APPLICABLE for result in results)


def test_kems_payload_passes_real_validator():
    from simulator.diagnostic_helpers.kems import validate_kems_case
    result = kems_case(collect_consumer_inputs(*complete_kems()))
    assert result.readiness.status is ReadinessStatus.READY, result.readiness.gaps
    validate_kems_case(result.payload)
    assert result.payload["samples"][0]["initial_mass_mg"] == 100
    assert result.payload["provider_inputs"]["pO2_bar"] == 1e-9


def test_kems_refuses_reduced_charge_when_print_names_dropped_species():
    """A printed composition naming a species no charge route can cover (no
    molar mass) must refuse the reduced charge, mirroring the engine_point
    dropped-species refusal; the reduced set is never scored as complete."""
    experiment, bench, observation = complete_kems()
    experiment = replace(experiment, sample=replace(experiment.sample,
        printed_composition=f.located({"MgO": Decimal("97"), "Unobtainium2O": Decimal("3")})))
    inputs = collect_consumer_inputs(experiment, bench, observation)
    assert not inputs.charges
    assert inputs.charges.absence.reason is GapReason.UNSUPPORTED_PRINT_FORM
    assert inputs.charges.absence.missing == (
        "experiment.sample.printed_composition.Unobtainium2O",
    )
    assert inputs.charges.dropped == ("Unobtainium2O",)
    result = kems_case(inputs)
    assert result.payload is None
    assert result.readiness.status is ReadinessStatus.GAP
    assert any(
        gap.reason is GapReason.UNSUPPORTED_PRINT_FORM
        and any("Unobtainium2O" in path for path in gap.missing)
        for gap in result.readiness.gaps
    )


@pytest.mark.parametrize("name", REQUIREMENTS["kems"])
def test_every_kems_requirement_refuses_and_readiness_agrees(name):
    inputs = collect_consumer_inputs(*complete_kems())
    from simulator.battery.waypoints import SpeciesWaypoints, _result
    if name == "charge_moles_by_species":
        inputs = replace(inputs, charges=SpeciesWaypoints({}))
    else:
        inputs = replace(inputs, waypoints={**inputs.waypoints, name: _result(name, [], (name,))})
    result = kems_case(inputs)
    assert result.payload is None
    assert any(gap.waypoint == name for gap in result.readiness.gaps)


def test_geometric_area_never_satisfies_effective_area():
    experiment, bench, observation = complete_kems()
    bench = replace(bench, geometry=replace(bench.geometry, clausing_factor=None))
    result = kems_case(collect_consumer_inputs(experiment, bench, observation))
    assert result.payload is None
    assert any(gap.waypoint == "effective_escape_area" for gap in result.readiness.gaps)


def test_rps_pressure_floor_not_clamped():
    result = vacuum_pyrolysis_preset(collect_consumer_inputs(*case(pressure="0.001")))
    assert result.payload is None
    assert result.readiness.status is ReadinessStatus.NOT_APPLICABLE
    assert result.readiness.gaps[0].reason is GapReason.BELOW_PRESSURE_FLOOR


def test_rps_requires_operator_choices_and_labels_them():
    experiment, bench, observation, model = complete_rps()
    inputs = collect_consumer_inputs(experiment, bench, observation)
    refusal = vacuum_pyrolysis_preset(inputs)
    assert refusal.payload is None
    assert any(gap.waypoint == "operator.surfaces" for gap in refusal.readiness.gaps)
    result = vacuum_pyrolysis_preset(inputs, modelling_inputs=model)
    assert result.readiness.status is ReadinessStatus.READY, result.readiness.gaps
    surface = result.payload["lab_geometry"]["surfaces"][0]
    assert surface["source_class"] == "assumption_with_sensitivity_marker"
    assert surface["area_m2"] == .001
    assert result.payload["modelling_assumptions"]["authority"] == "assumed"
    assert result.payload["lab_schedule"]["duration_h"] == 1
    model["surfaces"]["wall"]["area_m2"] = 999
    result = vacuum_pyrolysis_preset(inputs, modelling_inputs=model)
    assert result.payload["lab_geometry"]["surfaces"][0]["area_m2"] == .001
    readiness = consumer_readiness(experiment, bench, observation, modelling_inputs=model)
    assert next(item for item in readiness if item.consumer == "rps") == result.readiness


def test_unsupplied_operator_inputs_are_not_evidence_gaps():
    experiment, bench, observation, model = complete_rps()
    inputs = collect_consumer_inputs(experiment, bench, observation)
    refusal = vacuum_pyrolysis_preset(inputs)
    assert refusal.readiness.status is ReadinessStatus.GAP
    assert refusal.payload is None
    operator_gaps = [gap for gap in refusal.readiness.gaps if gap.waypoint.startswith("operator.")]
    assert {gap.waypoint for gap in operator_gaps} == {
        "operator.surfaces", "operator.feedstock_id", "operator.furnace_ceiling_C"}
    assert all(gap.reason is GapReason.CONSUMER_INPUT_NOT_SUPPLIED for gap in operator_gaps)
    assert not any(gap.reason is GapReason.MISSING_EVIDENCE for gap in operator_gaps)
    rps = next(item for item in consumer_readiness(experiment, bench, observation)
               if item.consumer == "rps")
    assert {gap.waypoint: gap.reason for gap in rps.gaps if gap.waypoint.startswith("operator.")} == {
        gap.waypoint: gap.reason for gap in operator_gaps}
    result = vacuum_pyrolysis_preset(inputs, modelling_inputs=model)
    assert result.readiness.status is ReadinessStatus.READY
    assert not any(gap.waypoint.startswith("operator.") for gap in result.readiness.gaps)


def test_modelling_inputs_never_touch_kems_or_engine_point_readiness():
    experiment, bench, observation, model = complete_rps()
    without = consumer_readiness(experiment, bench, observation)
    with_model = consumer_readiness(experiment, bench, observation, modelling_inputs=model)
    for consumer in ("kems", "engine_point"):
        assert [item for item in without if item.consumer == consumer] == [
            item for item in with_model if item.consumer == consumer]


def test_typed_calibration_routes_preserve_inference():
    from simulator.battery.records import Derivation
    experiment, bench, observation = case()
    inferred = Located(State.of(Decimal(2)), f.loc(page=8),
        Derivation("unit_conversion", ("printed_uncertainty",), (), "K"))
    bench = replace(bench, temperature_calibration={"standard": f.located("Au")},
                    temperature_measurement={"uncertainty_K": inferred})
    experiment = replace(experiment, apparatus=replace(experiment.apparatus,
        calibration={"sensitivity_factor": inferred}))
    inputs = collect_consumer_inputs(experiment, bench, observation)
    assert inputs.waypoints["temperature_calibration"].selected.value == {"standard": "Au"}
    assert inputs.waypoints["temperature_uncertainty_K"].selected.authority is WaypointAuthority.DERIVED
    assert inputs.waypoints["calibration"].selected.authority is WaypointAuthority.DERIVED
    assert "experiment.apparatus.calibration.sensitivity_factor" in inputs.evidence


def test_rps_missing_physical_surface_evidence_refuses_even_with_operator_area():
    experiment, bench, observation, model = complete_rps()
    observation = replace(observation, point_conditions={key: value for key, value in observation.point_conditions.items() if key != "surfaces"})
    model["surfaces"]["wall"].update(area_m2=1, temperature_C=25)
    result = vacuum_pyrolysis_preset(collect_consumer_inputs(experiment, bench, observation), modelling_inputs=model)
    assert result.payload is None
    assert any(gap.waypoint == "surfaces" for gap in result.readiness.gaps)


def test_rps_requires_literature_gas_boundary():
    experiment, bench, observation, model = complete_rps()
    model["gas_boundary"] = observation.point_conditions["gas_boundary"].state.value
    observation = replace(observation, point_conditions={key: value for key, value in observation.point_conditions.items() if key != "gas_boundary"})
    result = vacuum_pyrolysis_preset(collect_consumer_inputs(experiment, bench, observation), modelling_inputs=model)
    assert result.payload is None
    assert any(gap.waypoint == "gas_boundary" for gap in result.readiness.gaps)


@pytest.mark.parametrize("consumer", ["kems", "engine_point"])
def test_cli_generates_schema_inputs_with_numeric_json(tmp_path, monkeypatch, consumer):
    import json
    import scripts.bench_generate as cli

    experiment, bench, observation = complete_kems() if consumer == "kems" else case()
    experiment = replace(experiment, bench_id=bench.id)
    monkeypatch.setattr(cli, "load_migrated_store", lambda root: ({"work-1": f.work()},
        {experiment.experiment_id: experiment}, {observation.observation_id: observation}))
    monkeypatch.setattr(cli, "load_migrated_benches", lambda root: {bench.id: bench})
    monkeypatch.setattr(cli, "_apparatus_references", lambda root, works: {})
    assert cli.main(["--consumer", consumer, "--source", "work-1", "--output", str(tmp_path)]) == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["counts"]["generated"] == (1 if consumer == "kems" else len(ENGINE_POINT_CONSUMERS))
    payload = json.loads((tmp_path / "00000000.json").read_text())
    if consumer == "kems":
        from simulator.diagnostic_helpers.kems import validate_kems_case
        validate_kems_case(payload)
    else:
        assert isinstance(payload["temperature_C"], float)


def test_rps_never_expands_observation_mass_or_pressure_into_run():
    experiment, bench, observation, model = complete_rps()
    observation = replace(observation, point_conditions={**observation.point_conditions,
        "total_pressure_Pa": f.located(Decimal("0.001")), "mass_kg": f.located(Decimal(999))})
    result = vacuum_pyrolysis_preset(collect_consumer_inputs(experiment, bench, observation), modelling_inputs=model)
    assert result.readiness.status is ReadinessStatus.READY
    assert result.payload["lab_schedule"]["chamber_pressure_mbar"][0]["value"] == .01
    assert result.payload["lab_geometry"]["sample"]["mass_g"] == .1
    experiment = replace(experiment, sample=replace(experiment.sample, mass_kg=None),
        pressure_environment=replace(experiment.pressure_environment, total_pressure_Pa=Located(State.unknown("point only"))))
    result = vacuum_pyrolysis_preset(collect_consumer_inputs(experiment, bench, observation), modelling_inputs=model)
    assert result.payload is None
    assert {"run_mass_kg", "run_pressure_boundary"} <= {gap.waypoint for gap in result.readiness.gaps}


def test_derived_observation_scope_outranks_printed_run_scope():
    from simulator.battery.records import Derivation
    experiment, bench, observation = case()
    converted = lambda value: Located(State.of(Value.point_of(value)), f.loc(page=3),
        Derivation("unit_conversion", ("printed_operand",), (), "SI"))
    observation = replace(observation, point_conditions={**observation.point_conditions,
        "temperature_K": converted(1000), "total_pressure_Pa": converted(10), "mass_kg": converted("0.0002")})
    inputs = collect_consumer_inputs(experiment, bench, observation)
    for name, expected in (("temperature_K", 1000), ("pressure_boundary", 10), ("mass_kg", Decimal("0.0002"))):
        selected = inputs.waypoints[name].selected
        assert selected.value.point == expected
        assert selected.authority is WaypointAuthority.DERIVED
