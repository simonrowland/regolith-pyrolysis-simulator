"""Knudsen extent anchors and a pre-refactor Langmuir numeric pin."""

import multiprocessing
import os
import pickle
import sys
import math
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from simulator.battery.enums import (
    AdmissionStatus, AmountBasis, Engine, EvidenceClass, ExperimentKind, MethodToken, Phase, Quantity,
    RegimeClass, UncertaintyKind,
)
from simulator.battery.identity import Identity
from simulator.battery.records import (
    Admission, Apparatus, ApparatusGeometry, Composition, Evidence, Experiment, FlowRegime, Located, Locator, Observation,
    PressureEnvironment, Sample, Species, State, ThermalRamp, ThermalSchedule, Uncertainty, Value,
)
from simulator.battery.residue import (
    ResidueChannel, ResidueInventoryRefusal, integrate_knudsen_residue_inventory,
    integrate_residue_inventory, predict_knudsen_residue_composition,
)


@pytest.mark.parametrize("oxygen_parent", (None, ""))
def test_langmuir_pressure_refactor_numeric_pin(oxygen_parent):
    result = integrate_residue_inventory(
        {"FeO": 1.0, "MgO": 2.0},
        (
            ResidueChannel("Fe", "Fe", "FeO", 1.0, "pin"),
            ResidueChannel("Mg", "Mg", "MgO", 1.0, "pin"),
            ResidueChannel("O2", "O2", oxygen_parent, 1.0, "pin"),
        ),
        lambda n, p: {
            "Fe": 5e-8 * 10 ** (-p / 2),
            "Mg": 2e-8 * 10 ** (-p / 2),
            "O2": 10**p * 1e5,
        },
        temperature_K=2000, duration_s=10, area_evolution_m2=(0.001,) * 3,
    )
    assert {k: v.hex() for k, v in result.residue_mol.items()} == {
        "FeO": "0x1.fffffcbbc23c7p-1", "MgO": "0x1.ffffff027bd22p+0",
    }
    assert {k: v.hex() for k, v in result.evaporated_mol.items()} == {
        "Fe": "0x1.a21ee1c66bbd4p-24", "Mg": "0x1.fb085bb1c9290p-25",
        "O2": "0x1.4fd187cfa828ep-24",
    }
    assert result.pO2_bar_by_step == (float.fromhex("0x1.36ad1d112f1c7p-28"),) * 3
    assert result.atom_closure_mol == {"Fe": 0.0, "Mg": 0.0, "O": 0.0}


def test_hashimoto_exhaustion_closure_refactor_numeric_pin():
    from simulator.battery.residue import _hashimoto_integrate_geometry
    result = _hashimoto_integrate_geometry(
        {"FeO": 6.84e-10, "MgO": 1.0},
        tuple(ResidueChannel(s, s, p, 1.0, "pin")
              for s, p in (("Fe", "FeO"), ("Mg", "MgO"), ("O2", None))),
        lambda n, p: {"Fe": 5e-8 * 10**(-p / 2) * n.get("FeO", 0),
                      "Mg": 2e-8 * 10**(-p / 2) * n.get("MgO", 0), "O2": 10**p * 1e5},
        temperature_K=2000, duration_s=1, steps=1,
        geometry_policy_id="sphere_constant", initial_area_m2=0.0001,
    )
    assert {k: v.hex() for k, v in result.inventory_mol.items()} == {
        "FeO": "0x0.0p+0", "MgO": "0x1.fffffff8fbf2dp-1"}
    assert {k: v.hex() for k, v in result.atom_closure.items()} == {
        "Fe": "0x0.0p+0", "O": "-0x1.29356b3000000p-55", "Mg": "0x0.0p+0"}
    assert result.exhaustion_notices[0]["remaining_moles"] == 6.84e-10


def _channels(gas="FeO"):
    return (ResidueChannel(gas, gas, "FeO", 1.0, "equilibrium effusion"),
            ResidueChannel("O2", "O2", None, 1.0, "equilibrium effusion"))


@pytest.mark.parametrize("pressure", (1e-9, 1e6))
def test_single_volatile_limit_is_exact_and_scale_free(pressure):
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0}, _channels(),
        lambda n, p, t: {"FeO": pressure, "O2": 0.0},
        temperature_path=((0.25, 2000.0),), measured_mass_loss_fraction=0.25,
        near_saturated=True, source_fO2_log_by_interval=(-10.0,),
    )
    # One volatile only: a quarter of the original mass is a quarter mole.
    assert result.residue_mol["FeO"] == pytest.approx(0.75, abs=2e-14)
    assert result.evaporated_mol["FeO"] == pytest.approx(0.25, abs=2e-14)
    assert result.retained_oxygen_atoms_mol == pytest.approx(0.75)


def test_oxygen_only_loss_advances_xi_without_debiting_cations():
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0}, _channels("Fe"),
        lambda n, p, t: {"Fe": 0.0, "O2": 1.0},
        temperature_path=((0.1, 2000.0),), measured_mass_loss_fraction=0.1,
        near_saturated=True, source_fO2_log_by_interval=(-10.0,),
    )
    # CIAAW: 1 mol FeO is 71.844 g. 10% loss as O2 is 7.1844 g,
    # or 0.22452653290830677 mol O2. No Fe atoms escape.
    assert result.evaporated_mol["O2"] == pytest.approx(0.22452653290830677)
    assert result.residue_mol == {"FeO": 1.0}
    assert result.retained_oxygen_atoms_mol == pytest.approx(0.5509469341833865)
    assert max(abs(v) for v in result.atom_closure_mol.values()) < 1e-13


def test_closure_loss_counts_fe_and_oxygen_mass():
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0}, _channels("Fe"),
        lambda n, p, t: {"Fe": 1e-8 * 10**(-p / 2), "O2": 1e5 * 10**p},
        temperature_path=((0.25, 2000.0),), measured_mass_loss_fraction=0.25,
        near_saturated=True, source_fO2_log_by_interval=(None,),
    )
    # FeO -> Fe + 1/2 O2: 25% loss is 0.25 mol Fe, 0.125 mol O2.
    assert result.evaporated_mol["Fe"] == pytest.approx(0.25, abs=1e-12)
    assert result.evaporated_mol["O2"] == pytest.approx(0.125, abs=1e-12)
    assert result.residue_mol["FeO"] == pytest.approx(0.75, abs=1e-12)


def test_composition_dependent_high_loss_matches_independent_analytic_solution():
    channels = (*_channels(), ResidueChannel("MgO", "MgO", "MgO", 1.0, "effusion"))
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0}, channels,
        lambda n, p, t: {"FeO": 5 * n.get("FeO", 0) * math.sqrt(0.071844),
                         "MgO": math.sqrt(0.040304), "O2": 0.0},
        temperature_path=((0.98, 2000.0),), measured_mass_loss_fraction=0.98,
        near_saturated=True, source_fO2_log_by_interval=(-10.0,),
    )
    # Independent integration in gas-packet coordinate s: nMgO=1-s,
    # nFeO=exp(-5s). At 98% total mass loss, solving
    # 71.844*exp(-5s)+40.304*(1-s)=0.02*(71.844+40.304)
    # gives s=.9590860932527849 and FeO=26.481341729689376 wt%.
    from simulator.battery.residue import _hashimoto_project_oxide_wt_pct
    assert _hashimoto_project_oxide_wt_pct(result.residue_mol)["FeO"] == pytest.approx(26.481341729689376, abs=1e-5)


@pytest.mark.parametrize("changes,reason", (
    ({"near_saturated": False}, "knudsen_near_saturation_invalid"),
    ({"temperature_path": None}, "printed_temperature_path_missing_or_invalid"),
    ({"measured_mass_loss_fraction": None}, "measured_mass_loss_fraction_missing_or_invalid"),
    ({"initial_inventory_mol": {}}, "initial_composition_invalid"),
))
def test_extent_inputs_refuse_typed(changes, reason):
    kwargs = dict(initial_inventory_mol={"FeO": 1.0}, channels=_channels(),
                  pressure_model=lambda n, p, t: {"FeO": 1.0, "O2": 0.0},
                  temperature_path=((0.25, 2000.0),), measured_mass_loss_fraction=0.25,
                  near_saturated=True, source_fO2_log_by_interval=(-10.0,))
    with pytest.raises(ResidueInventoryRefusal) as exc:
        integrate_knudsen_residue_inventory(**(kwargs | changes))
    assert exc.value.reason == reason


def test_source_condition_cannot_supply_unweighed_oxygen():
    with pytest.raises(ResidueInventoryRefusal, match="weighed charge") as exc:
        integrate_knudsen_residue_inventory(
            {"FeO": 1.0}, _channels("Fe"), lambda n, p, t: {"Fe": 0.0, "O2": 1.0},
            temperature_path=((0.5, 2000.0),), measured_mass_loss_fraction=0.5,
            near_saturated=True, source_fO2_log_by_interval=(-10.0,),
        )
    assert exc.value.reason == "knudsen_near_saturation_oxygen_exhausted"


@pytest.fixture
def extent_point(monkeypatch):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    composition = Composition("synthetic", (("FeO", Decimal("0.5")), ("MgO", Decimal("0.5"))), AmountBasis.MOLE_FRACTION)
    locator = Locator(table="2", published_page=510)
    reference = Observation(
        "residue", "experiment", Identity(
            Quantity.RESIDUE_COMPONENT_COMPOSITION, Species("FeO", Phase.L),
            subtype=State.of("oxide_wt_percent"), temperature_K=State.of(Decimal(2100)),
            composition=State.of(composition),
        ), Value.point_of(99), Uncertainty(UncertaintyKind.NONE),
        Evidence(State.of(EvidenceClass.MEASURED_DIRECT)),
        Admission(AdmissionStatus.ADMITTED, "synthetic anchor"), (),
        source_id="synthetic", locator=locator,
    )
    rows = tuple(replace(reference, observation_id=f"mass-{t}",
                         identity=replace(reference.identity, quantity=Quantity.MASS_LOSS_FRACTION,
                                          temperature_K=State.of(Decimal(t))), value=Value.point_of(x))
                 for t, x in ((2000, "0.1"), (2100, "0.2")))
    experiment = Experiment(
        "experiment", ExperimentKind.LITERATURE, State.of(MethodToken.KNUDSEN_EFFUSION),
        Sample(initial_composition=Located(State.of(composition), locator)),
        {"temperature_K": Located(State.unknown("point temperatures are printed per row"), locator)},
        PressureEnvironment(
            Located(State.unknown("not published")), Located(State.unknown("no sweep")),
            FlowRegime(State.unknown("not published")),
        ),
        thermal_schedule=ThermalSchedule(method=Located(State.of("70 K steps, 15 minutes each"), locator)),
    )
    monkeypatch.setitem(sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object()))
    monkeypatch.setattr(battery, "_openimcc_gas_channels_and_omission_notices",
                        lambda *a: ([("Fe", ("FeO", 1, 0.5)), ("O2", (None, 1, -1))], ()))
    # Synthetic law, exact oxygen-balanced packets at every temperature.
    monkeypatch.setattr(residue, "_make_residue_pressure_model", lambda *a, **k:
                        lambda n, p: {"Fe": 1e-8 * 10**(-p / 2), "O2": 1e5 * 10**p})
    return reference, experiment, rows


def test_printed_row_duration_fallback_is_mutation_sensitive(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.residue import (
        _duration_seconds_with_source,
        _mass_loss_thermal_segments,
        predict_mass_loss_fraction,
    )

    reference, experiment, _rows = extent_point
    locator = reference.locator
    row = replace(
        reference,
        point_conditions={
            "duration_h": Located(
                State.of(Value.point_of(Decimal("1"))), locator
            )
        },
    )
    no_experiment_duration = replace(experiment, thermal_schedule=None)

    duration_s, source = _duration_seconds_with_source(
        no_experiment_duration, row
    )
    assert duration_s == 3600.0
    assert source.startswith("point_conditions.duration_h")
    assert "published_page=510" in source
    assert "table=2" in source
    maximum_K, preheat_s, row_hold = _mass_loss_thermal_segments(
        no_experiment_duration, 2100.0, duration_s
    )
    assert (maximum_K, preheat_s, row_hold) == (2100.0, 0.0, ((2100.0, 3600.0),))

    seconds_row = replace(
        row,
        point_conditions={
            "duration_s": Located(
                State.of(Value.point_of(Decimal("7200"))), locator
            )
        },
    )
    duration_s, source = _duration_seconds_with_source(
        no_experiment_duration, seconds_row
    )
    assert duration_s == 7200.0
    assert source.startswith("point_conditions.duration_s")

    unknown_experiment_duration = replace(
        experiment,
        thermal_schedule=replace(
            experiment.thermal_schedule,
            total_duration_s=Located(
                State.unknown("not_published"), locator
            ),
        ),
    )
    duration_s, source = _duration_seconds_with_source(
        unknown_experiment_duration, row
    )
    assert duration_s == 3600.0
    assert source.startswith("point_conditions.duration_h")

    unlocated_row = replace(
        row,
        point_conditions={
            "duration_h": Located(State.of(Value.point_of(Decimal("1"))))
        },
    )
    duration_s, _source = _duration_seconds_with_source(
        no_experiment_duration, unlocated_row
    )
    assert duration_s is None

    with pytest.raises(ResidueInventoryRefusal) as row_duration_result:
        predict_mass_loss_fraction(
            "internal-analytical",
            no_experiment_duration,
            temperature_K=2100.0,
            observation=row,
        )
    assert row_duration_result.value.reason == "sample_mass_not_stated"

    experiment_with_duration = replace(
        experiment,
        thermal_schedule=ThermalSchedule(
            method=Located(State.of("The furnace was preheated in about an hour"), locator),
            ramps=(
                ThermalRamp(
                    rate_K_s=Located(State.of(Value.point_of(Decimal("1"))), locator),
                    start_temperature_K=Located(
                        State.of(Value.point_of(Decimal("1000"))), locator
                    ),
                    end_temperature_K=Located(
                        State.of(Value.point_of(Decimal("2100"))), locator
                    ),
                ),
            ),
            total_duration_s=Located(
                State.of(Value.point_of(Decimal("7200"))), locator
            ),
        ),
    )
    duration_s, source = _duration_seconds_with_source(
        experiment_with_duration, row
    )
    assert duration_s == 7200.0
    assert source.startswith("experiment.thermal_schedule.total_duration_s")
    maximum_K, preheat_s, experiment_hold = _mass_loss_thermal_segments(
        experiment_with_duration, 2100.0, duration_s
    )
    assert (maximum_K, preheat_s, experiment_hold[-1]) == (
        1000.0,
        3600.0,
        (2100.0, 7200.0),
    )

    def experiment_only_duration(source_experiment, _observation):
        schedule = source_experiment.thermal_schedule
        located = None if schedule is None else schedule.total_duration_s
        return residue._located_point(located), (
            "experiment.thermal_schedule.total_duration_s"
        )

    # Mutation 1: restore experiment-only lookup. The row-only fixture refuses,
    # while the row hold above reaches the later sample-mass gate.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            residue, "_duration_seconds_with_source", experiment_only_duration
        )
        with pytest.raises(ResidueInventoryRefusal) as old_lookup:
            predict_mass_loss_fraction(
                "internal-analytical",
                no_experiment_duration,
                temperature_K=2100.0,
                observation=row,
            )
        assert old_lookup.value.reason == "duration_not_stated"

    # Mutation 2: force the owner to None with an experiment total present. This
    # differs from the old lookup above, which would select the experiment's 7200 s.
    with monkeypatch.context() as mutation:
        mutation.setattr(
            residue,
            "_duration_seconds_with_source",
            lambda _experiment, _observation: (
                None,
                "experiment.thermal_schedule.total_duration_s",
            ),
        )
        with pytest.raises(ResidueInventoryRefusal) as forced_none:
            predict_mass_loss_fraction(
                "internal-analytical",
                experiment_with_duration,
                temperature_K=2100.0,
                observation=row,
            )
        assert forced_none.value.reason == "duration_not_stated"


def test_knudsen_score_gate_uses_row_duration_fallback(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction

    reference, experiment, rows = extent_point
    row = replace(
        reference,
        identity=replace(
            reference.identity, quantity=Quantity.ELEMENT_RETENTION_RATIO
        ),
        point_conditions={
            "duration_h": Located(
                State.of(Value.point_of(Decimal("1"))), reference.locator
            )
        },
    )
    no_experiment_duration = replace(experiment, thermal_schedule=None)
    monkeypatch.setattr(
        residue,
        "predict_knudsen_residue_composition",
        lambda *_args, **_kwargs: {
            "notices": (),
            "initial_inventory_mol": {"FeO": 1.0},
            "final_inventory_mol": {"FeO": 0.5},
            "final_bulk_mass_adjustment_kg": 0.0,
            "composition_wt_pct": {"FeO": 50.0},
        },
    )
    monkeypatch.setattr(
        residue, "_printed_fm_definition", lambda _condition: (None, {})
    )
    context = ScoreContext(
        {},
        {no_experiment_duration.experiment_id: no_experiment_duration},
        {item.observation_id: item for item in (*rows, row)},
    )

    prediction = _knudsen_residue_prediction(
        context, row, Engine.INTERNAL_ANALYTICAL
    )
    assert prediction.refusal_detail["reason"] == "fO2_missing"
    assert prediction.refusal_detail["duration_s"] == 3600.0
    assert "point_conditions.duration_h" in prediction.refusal_detail[
        "duration_source"
    ]

    # Mutation: reverting the score consumer to experiment-only lookup must
    # fail this row at the duration gate.
    monkeypatch.setattr(
        residue,
        "_duration_seconds_with_source",
        lambda _experiment, _observation: (
            None,
            "experiment.thermal_schedule.total_duration_s",
        ),
    )
    mutated = _knudsen_residue_prediction(
        context, row, Engine.INTERNAL_ANALYTICAL
    )
    assert mutated.refusal_detail["reason"] == "duration_missing"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_each_row_uses_own_extent_and_never_measured_composition(extent_point):
    reference, experiment, rows = extent_point
    result = predict_knudsen_residue_composition("internal-analytical", reference, experiment, rows)
    earlier = replace(reference, identity=replace(reference.identity, temperature_K=State.of(Decimal(2000))))
    first = predict_knudsen_residue_composition("internal-analytical", earlier, experiment, rows)
    changed = replace(reference, value=Value.point_of(1), point_conditions={"composition": Located(State.unknown("must not read"))})
    same = predict_knudsen_residue_composition("internal-analytical", changed, experiment, rows)
    assert result["escaped_mass_fraction"] == pytest.approx(0.2)
    assert first["escaped_mass_fraction"] == pytest.approx(0.1)
    assert first["composition_wt_pct"] != result["composition_wt_pct"]
    assert same["composition_wt_pct"] == result["composition_wt_pct"]
    assert result["linear_temperature_diagnostic"]["difference_from_step_hold_wt_pct"] == pytest.approx({"FeO": 0, "MgO": 0})
    reasons = [n.reason for n in result["notices"]]
    assert any("SC-360" in r and "3 dex (W) / 2.5 dex (Mo)" in r and "pO2^-nu" in r for r in reasons)
    assert any("printed step temperatures held" in r for r in reasons)
    assert {r["source"] for r in result["oxygen_sources"]} == {"d142_closure"}


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_printed_oxygen_precedes_selector(extent_point, monkeypatch):
    from simulator.battery import source_oxygen
    reference, experiment, rows = extent_point
    pressure = Located(State.of(Value.point_of("0.00001")), reference.locator)
    reference = replace(reference, point_conditions={"fO2_Pa": pressure})
    rows = tuple(replace(row, point_conditions={"fO2_Pa": pressure}) for row in rows)
    def must_not_resolve(*args, origins=None):
        raise AssertionError("printed condition must bypass selector")
    monkeypatch.setattr(source_oxygen, "resolve_source_oxygen", must_not_resolve)
    result = predict_knudsen_residue_composition("internal-analytical", reference, experiment, rows)
    assert {r["source"] for r in result["oxygen_sources"]} == {"source_printed"}
    assert not any("SC-360" in n.reason for n in result["notices"])


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("compilation", (False, True))
def test_cell_ratio_precedes_flagged_closure_only_for_primary_source(extent_point, compilation):
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction
    from tests.battery.test_source_oxygen import _typed_model_cell_oxygen

    reference, experiment, rows = extent_point
    _, _, _, atomic, bench = _typed_model_cell_oxygen()
    commands = tuple(
        replace(
            atomic, observation_id=f"oxygen-{row.observation_id}",
            source_id=row.source_id, experiment_id=row.experiment_id,
            identity=replace(atomic.identity, temperature_K=row.identity.temperature_K,
                             composition=row.identity.composition),
        )
        for row in rows
    )
    context = ScoreContext(
        works={}, benches={bench.id: bench},
        experiments={experiment.experiment_id: replace(experiment, bench_id=bench.id)},
        observations={row.observation_id: row for row in (*rows, reference, *commands)},
        origins={row.observation_id: "compilations-example/shard.yaml" for row in commands}
        if compilation else {},
    )
    prediction = _knudsen_residue_prediction(context, reference, Engine.INTERNAL_ANALYTICAL)
    sources = prediction.refusal_detail["oxygen_sources"]
    assert {row["source"] for row in sources} == (
        {"d142_closure"} if compilation else {"cell_material_gas_ratio"}
    )
    assert any("SC-360" in n.reason for n in prediction.notices) is compilation
    for command in commands:
        assert any(
            n.reason.startswith("author-calculated same-cell oxygen;")
            and command.observation_id in n.reason for n in prediction.notices
        ) is not compilation


def test_step_hold_and_linear_are_distinct_temperature_paths():
    seen = []
    def pressure(n, p, t):
        seen.append(t)
        return {"FeO": 1.0, "O2": 0.0}
    kwargs = dict(temperature_path=((0.1, 2000), (0.2, 2100)),
                  measured_mass_loss_fraction=0.2, near_saturated=True,
                  source_fO2_log_by_interval=(-10.0, -10.0))
    integrate_knudsen_residue_inventory({"FeO": 1.0}, _channels(), pressure, **kwargs)
    assert set(seen) == {2000, 2100}
    seen.clear()
    integrate_knudsen_residue_inventory({"FeO": 1.0}, _channels(), pressure, **kwargs, linear_temperature=True)
    assert min(seen) == 2000
    assert any(2000 < t < 2100 for t in seen)


def test_extent_comparison_preserves_ordinary_identity_guards(extent_point):
    from simulator.battery.enums import IdentityEqualKind
    from simulator.battery.identity import identity_equal, _same_row_knudsen_residue_identity_equal
    reference, _, _ = extent_point
    identity = reference.identity
    assert identity_equal(identity, identity).kind is IdentityEqualKind.IDENTITY_UNKNOWN
    assert _same_row_knudsen_residue_identity_equal(identity, identity).kind is IdentityEqualKind.EQUAL
    for field in ("composition", "temperature_K"):
        missing = replace(identity, **{field: State.unknown("missing")})
        assert _same_row_knudsen_residue_identity_equal(missing, missing).kind is IdentityEqualKind.IDENTITY_UNKNOWN
    changed = replace(identity, species=Species("MgO", Phase.L))
    assert _same_row_knudsen_residue_identity_equal(identity, changed).kind is IdentityEqualKind.IDENTITY_MISMATCH
    changed = replace(identity, temperature_K=State.of(Decimal(2200)))
    assert _same_row_knudsen_residue_identity_equal(identity, changed).kind is IdentityEqualKind.IDENTITY_MISMATCH
    left = replace(identity, fO2_Pa=State.of(Decimal("1e-5")))
    right = replace(identity, fO2_Pa=State.of(Decimal("1e-6")))
    assert _same_row_knudsen_residue_identity_equal(left, right).kind is IdentityEqualKind.IDENTITY_MISMATCH


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_compile_residual_produces_extent_numeric_without_time_mass_or_pressure(extent_point):
    from simulator.battery.score import ScoreContext, compile_residual
    reference, experiment, rows = extent_point
    context = ScoreContext({}, {experiment.experiment_id: experiment},
                           {r.observation_id: r for r in (reference, *rows)})
    residual, candidate = compile_residual(reference, Engine.INTERNAL_ANALYTICAL, context=context)
    assert candidate is not None
    assert residual.numeric is not None, residual.refusal
    assert residual.numeric.operation.value == "absolute"
    assert any("SC-360" in n.reason for n in residual.notices)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("change,reason", (
    ("no_path", "printed_temperature_path_missing_or_invalid"),
    ("no_extent", "measured_mass_loss_fraction_missing_or_invalid"),
    ("no_initial", "initial_composition_not_stated"),
    ("nonmolecular", "knudsen_near_saturation_invalid"),
    ("bad_orifice_kn", "knudsen_near_saturation_invalid"),
    ("bad_printed_pressure", "knudsen_near_saturation_invalid"),
))
def test_prediction_boundary_refuses_missing_inputs(extent_point, change, reason):
    reference, experiment, rows = extent_point
    if change == "no_path":
        experiment = replace(experiment, thermal_schedule=None)
    elif change == "no_extent":
        rows = rows[:1]
    elif change == "no_initial":
        experiment = replace(experiment, sample=replace(experiment.sample, initial_composition=None))
    elif change == "nonmolecular":
        experiment = replace(experiment, pressure_environment=replace(
            experiment.pressure_environment, regime=FlowRegime(State.of(RegimeClass.VISCOUS))))
    elif change == "bad_orifice_kn":
        experiment = replace(experiment, pressure_environment=replace(
            experiment.pressure_environment, regime=FlowRegime(
                State.unknown("no class"), Located(State.of(Value.point_of(1)), reference.locator))))
    else:
        experiment = replace(experiment, apparatus=Apparatus(geometry=ApparatusGeometry(
            orifice_diameter_m=Located(State.of(Value.point_of("0.001")), reference.locator))))
        reference = replace(reference, point_conditions={
            "total_pressure_Pa": Located(State.of(Value.point_of(10)), reference.locator)})
    with pytest.raises(ResidueInventoryRefusal) as exc:
        predict_knudsen_residue_composition("internal-analytical", reference, experiment, rows)
    assert exc.value.reason == reason


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_printed_oxygen_is_identical_on_shared_trajectory_prefix(extent_point):
    reference, experiment, rows = extent_point
    earlier = replace(reference, observation_id="earlier-residue",
                      identity=replace(reference.identity, temperature_K=State.of(Decimal(2000))),
                      point_conditions={"fO2_Pa": Located(State.of(Value.point_of("0.00001")), reference.locator)})
    observations = (*rows, earlier, reference)
    first = predict_knudsen_residue_composition("internal-analytical", earlier, experiment, observations)
    later = predict_knudsen_residue_composition("internal-analytical", reference, experiment, observations)
    assert first["oxygen_sources"][0] == later["oxygen_sources"][0]
    assert later["oxygen_sources"][0]["source"] == "source_printed"
    assert "earlier-residue" in later["oxygen_sources"][0]["used_observations"]


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_conflicting_printed_interval_oxygen_is_flagged(extent_point):
    reference, experiment, rows = extent_point
    conflict = replace(reference, observation_id="other-column",
                       point_conditions={"fO2_Pa": Located(State.of(Value.point_of("0.0001")), reference.locator)})
    reference = replace(reference, point_conditions={"fO2_Pa": Located(State.of(Value.point_of("0.00001")), reference.locator)})
    result = predict_knudsen_residue_composition("internal-analytical", reference, experiment, (*rows, conflict))
    assert result["oxygen_sources"][-1]["source"] == "d142_closure"
    assert any("several_candidates_survive" in n.reason for n in result["notices"])


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("engine_failure", (False, True))
def test_post_selection_refusal_preserves_oxygen_caveat_and_extent(extent_point, monkeypatch, engine_failure):
    import simulator.battery.residue as residue
    from simulator.battery.residue import ResidueEngineNonconvergence
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction, compile_residual
    reference, experiment, rows = extent_point
    def fail(*args):
        if engine_failure:
            raise ResidueEngineNonconvergence("internal-analytical", "after oxygen selection")
        raise ResidueInventoryRefusal("residue_pressure_channels_missing", "original channel detail")
    monkeypatch.setattr(residue, "_make_residue_pressure_model", lambda *a, **k: fail)
    context = ScoreContext({}, {experiment.experiment_id: experiment},
                           {r.observation_id: r for r in (*rows, reference)})
    prediction = _knudsen_residue_prediction(context, reference, Engine.INTERNAL_ANALYTICAL)
    detail = prediction.refusal_detail
    assert detail["reason"] == ("engine_nonconvergence" if engine_failure else "residue_pressure_channels_missing")
    assert detail["measured_mass_loss_fraction"] == 0.2
    assert detail["temperature_path"] == [(0.1, 2000), (0.2, 2100)]
    assert all(r["source"] == "d142_closure" for r in detail["oxygen_sources"])
    assert any("SC-360" in n.reason for n in prediction.notices)
    residual, _ = compile_residual(reference, Engine.INTERNAL_ANALYTICAL, context=context, prediction=prediction)
    assert residual.refusal is not None
    assert any("SC-360" in n.reason for n in residual.notices)


def _real_analytical_cmas_pressure(temperature_K, inventory=None, extra_channels=()):
    openimcc = pytest.importorskip("openimcc")
    from simulator.battery.residue import _make_residue_pressure_model
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    pack = openimcc.load_gas_datapack()
    if inventory is None:
        inventory = {"SiO2": 0.44, "Al2O3": 0.05, "FeO": 0.08, "MgO": 0.36, "CaO": 0.07}
    channels, omissions = battery._openimcc_gas_channels_and_omission_notices(tuple(inventory), pack)
    assert not omissions
    from simulator.battery.residue import _residue_flux_channels
    from simulator.battery.enums import NoticeKind, Quantity

    notices = []
    channels = _residue_flux_channels(
        "internal-analytical", channels, notices, Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    assert {n.reason.split()[0] for n in notices if n.kind is NoticeKind.INPUT_OMITTED} == {
        "AlSiO", "Si2O2", "FeO"
    }
    channels = tuple(channels) + tuple(extra_channels)
    pressure_model = _make_residue_pressure_model(
        "internal-analytical", channels, pack, temperature_K=temperature_K, total_pressure_Pa=0,
        engine_metadata={}, engine_flags=set(), missing_channels_reason="residue_pressure_channels_missing",
        caller="Knudsen regression",
    )
    return inventory, channels, pressure_model


def test_ordinary_analytical_trace_keeps_feed_cut_and_cache_key():
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    core = battery._new_internal_analytical_core()
    trace = {"composition_mol": {"SiO2": 1e-4, "MgO": 1e-11}}
    assert battery._internal_analytical_cache_inputs(trace) == trace
    battery._internal_analytical_vapor_pressure_adapter(
        core=core, temperature_C=1900, pressure_bar=0.0, composition_kg=None, **trace,
        fO2_log=-7, po2_request=battery.Po2Request(mode=battery.PO2_COMMANDED, po2_bar=1e-7),
        include_diagnostic_shadows=False,
    )
    assert "MgO" not in core.atom_ledger.mol_by_account("process.cleaned_melt")


def test_low_activity_returns_real_pressure_without_inventing_a_channel():
    from simulator.battery.residue import _make_residue_pressure_model

    pressure = _make_residue_pressure_model(
        "internal-analytical", (("K", ("K2O", 2, -0.25)),), None,
        temperature_K=2319.15, total_pressure_Pa=0, engine_metadata={}, engine_flags=set(),
        missing_channels_reason="residue_pressure_channels_missing", caller="trace regression",
    )
    inventory = {"SiO2": 1e-4, "K2O": 7.7e-12}
    low = pressure(inventory, -8)
    high = pressure(inventory, -7)
    assert high["K"] > 1e-15
    assert high["K"] / low["K"] == pytest.approx(10**-0.25)
    with pytest.raises(ResidueInventoryRefusal, match="K"):
        pressure({"SiO2": 1e-4}, -8)


def test_trace_parent_pressure_is_independent_of_sample_mass():
    inventory = {"SiO2": 3e-6, "Al2O3": 7e-6, "FeO": 1e-6, "MgO": 1.25e-11, "CaO": 1e-5}
    _, _, pressure = _real_analytical_cmas_pressure(2173.15, inventory)
    # MgO is active but weighs only 5e-13 kg in the smaller charge.
    large = pressure({k: v * 1000 for k, v in inventory.items()}, -7)
    small = pressure(inventory, -7)
    for species in ("Mg", "MgO"):
        assert large[species] > 0
        assert small[species] == pytest.approx(large[species], rel=1e-12, abs=0)


@pytest.mark.parametrize("drive", [1e-4, 1e-9])
def test_transitional_film_keeps_trace_ca_rate(drive):
    from simulator.battery.residue import _channel_terms, _finite_step_fluxes, _formula_terms
    from simulator.physical_constants import GAS_CONSTANT

    terms = _channel_terms(
        (ResidueChannel("Ca", "Ca", "CaO", 1.0, "unity"),),
        require_oxygen_channels=False,
    )
    temperature, area, length = 2023.15, 1e-5, 0.12
    rates = _finite_step_fluxes(
        terms, {"CaO": 5e-13 / _formula_terms("CaO")[1]},
        temperature_K=temperature, area_m2=area, pressures_Pa={"Ca": drive},
        carrier_pressure_Pa=3.0, carrier_gas="N2", gas_film_length_m=length,
    )
    # Kn = 0.121. Continue stagnant-sphere diffusion (Sh=2) in series
    # with HKL. Ca in N2 at 3 Pa and 2023.15 K has D = 12.0383 m²/s.
    mass = terms[0].molar_mass_kg_mol
    interface = math.sqrt(2 * math.pi * GAS_CONSTANT * temperature / mass)
    film = length * GAS_CONSTANT * temperature / (2 * 12.038312799442851 * mass)
    expected_kg_s = area * drive / (interface + film)
    assert rates["Ca"] == pytest.approx(expected_kg_s, rel=1e-6, abs=0)


def test_discontinuous_pressure_cannot_pass_as_an_oxygen_root():
    from simulator.battery.residue import integrate_residue_inventory

    def jump(inventory, logp):
        return {"MgO": 1.0, "Ca": 1e-12 * 10**(-0.5 * (logp + 10)) if logp < -10 else 0.0,
                "O2": 1e-15 * 10**(logp + 10)}

    channels = (ResidueChannel("MgO", "MgO", "MgO", 1.0, "unity"),
                ResidueChannel("Ca", "Ca", "CaO", 1.0, "unity"),
                ResidueChannel("O2", "O2", None, 1.0, "unity"))
    with pytest.raises(ResidueInventoryRefusal, match="relative oxygen imbalance 1.0") as exc:
        integrate_residue_inventory({"CaO": 1.0, "MgO": 1.0}, channels, jump, temperature_K=1200,
                                    duration_s=60, area_evolution_m2=(1.0,))
    assert exc.value.reason == "residue_oxygen_balance_failed"


def test_ca_debit_tracks_pressure_through_reporting_cut():
    from simulator.battery.residue import _channel_terms, _make_residue_pressure_model, integrate_residue_inventory
    from simulator.physical_constants import GAS_CONSTANT

    inventory = {"MgO": 2.7372e-4, "Al2O3": 4.97265e-5, "SiO2": 2.13409e-4, "CaO": 7.98117e-5}
    temperature = 1203.15
    ca = _make_residue_pressure_model(
        "internal-analytical", (("Ca", ("CaO", 1, -0.5)),), None,
        temperature_K=temperature, total_pressure_Pa=0, engine_metadata={}, engine_flags=set(),
        missing_channels_reason="channel_missing", caller="Ca balance regression",
    )
    channels = (ResidueChannel("Ca", "Ca", "CaO", 1.0, "unity"),
                ResidueChannel("O2", "O2", None, 1.0, "unity"))
    calcium, oxygen = _channel_terms(channels)
    mass = calcium.molar_mass_kg_mol
    # At 1 m² both rates are below the HKL reporting limit of 1e-12 kg/h.
    area, seconds = 1.0, 1e4
    for target in (1.01e-15, 0.99e-15):
        root = -14.5 + 2 * math.log10(ca(inventory, -14.5)["Ca"] / target)
        o2 = 0.5 * target * math.sqrt(oxygen.molar_mass_kg_mol / mass)

        def pressure(n, p):
            return {"Ca": ca(n, p)["Ca"], "O2": o2 * 10**(p - root)}

        result = integrate_residue_inventory(inventory, channels, pressure, temperature_K=temperature,
                                             duration_s=seconds, area_evolution_m2=(area,))
        requested = target * area * seconds / math.sqrt(2 * math.pi * mass * GAS_CONSTANT * temperature)
        expected = -inventory["CaO"] * math.expm1(-requested / inventory["CaO"])
        loss = result.evaporated_mol["Ca"]
        assert loss == pytest.approx(expected, rel=1e-6, abs=0)
        assert inventory["CaO"] - result.residue_mol["CaO"] == pytest.approx(
            loss, abs=math.ulp(inventory["CaO"])
        )
        assert result.evaporated_mol["O2"] == pytest.approx(loss / 2, rel=1e-10, abs=0)
        assert max(map(abs, result.atom_closure_mol.values())) < 1e-18


def test_analytical_iron_pressures_before_flux_selection():
    # t-2139, CMAS at 1905.15 K and 10^-5 bar O2. Both reported pressures
    # must survive changes to which channels may debit the melt.
    inventory, _, pressure = _real_analytical_cmas_pressure(
        1905.15, extra_channels=(("FeO", ("FeO", 1, 0.0)),),
    )
    reported = pressure(inventory, -5.0)
    assert reported["Fe"].hex() == "0x1.01c79820b43f6p-5"
    assert reported["FeO"].hex() == "0x1.0556d686b8ca7p+3"
    # At fixed pure Fe pressure, 100-fold dilution of oxygen divides
    # the association pressure by ten.
    assert pressure(inventory, -7.0)["FeO"] == pytest.approx(reported["FeO"] / 10)


def _read_markova_residue_cache_in_fresh_process(
    cache_path: str,
    result_path: str,
    temperature_K: float,
    inventory: dict[str, float],
) -> None:
    # This child reads the cache file the parent stored. Same request, same
    # answer. Put the previous value back so the assignment does not leak.
    previous = os.environ.get("REGOLITH_ENGINE_CACHE")
    os.environ["REGOLITH_ENGINE_CACHE"] = cache_path
    try:
        _read_markova_residue_cache(result_path, temperature_K, inventory)
    finally:
        if previous is None:
            os.environ.pop("REGOLITH_ENGINE_CACHE", None)
        else:
            os.environ["REGOLITH_ENGINE_CACHE"] = previous


def _read_markova_residue_cache(
    result_path: str,
    temperature_K: float,
    inventory: dict[str, float],
) -> None:
    from simulator import engine_cache
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
        internal_analytical_residue_vapor_pressure,
    )

    def unexpected_solve(**_kwargs):
        raise AssertionError("fresh-process Markova request must hit the disk cache")

    battery._internal_analytical_vapor_pressure_adapter = unexpected_solve
    engine_cache.engine_cache_counters(reset=True)
    result = internal_analytical_residue_vapor_pressure(
        core=battery._new_internal_analytical_core(),
        temperature_C=temperature_K - 273.15,
        pressure_bar=0.0,
        composition_kg=None,
        composition_mol=inventory,
        fO2_log=0.0,
        po2_request=Po2Request(mode=PO2_COMMANDED, po2_bar=1.0),
        include_diagnostic_shadows=False,
    )
    counts = engine_cache.engine_cache_counters()["internal-analytical"]
    assert counts["hits"] == 1
    assert counts["misses"] == 0
    with open(result_path, "wb") as stream:
        pickle.dump(result, stream)


def test_internal_analytical_pressure_callback_covers_real_channels_and_oxygen():
    from pathlib import Path
    from simulator.chemistry.offgas_fo2 import _oxygen_atom_partial_pressure_bar
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.physical_constants import PA_PER_BAR
    inventory, channels, pressure_model = _real_analytical_cmas_pressure(2000)
    predicted = pressure_model(inventory, -10)
    assert set(predicted) == {str(s) for s, _ in channels}
    response = battery._internal_analytical_vapor_pressure_adapter(
        core=battery._new_internal_analytical_core(), temperature_C=1726.85,
        pressure_bar=0, composition_kg=None, composition_mol=inventory, fO2_log=-10,
        po2_request=battery.Po2Request(mode=battery.PO2_COMMANDED, po2_bar=1e-10),
        include_diagnostic_shadows=False,
    )
    # Expected names come from the existing species resolver, not a test alias table.
    for channel, value in response.vapor_pressures_Pa.items():
        formula = battery._gas_formula_for_oxygen_balance(channel)
        if formula in predicted:
            assert predicted[formula] == pytest.approx(value)
    assert predicted["O2"] == pytest.approx(1e-5)
    assert predicted["O"] == pytest.approx(_oxygen_atom_partial_pressure_bar(
        2000, 1e-10, extract_path=Path(__file__).resolve().parents[2] / "data/literature/extracts/nasa-cea-thermo.yaml",
    ) * PA_PER_BAR)


@pytest.mark.parametrize("failure_kind", ("domain", "extract"))
def test_oxygen_projection_failure_has_typed_pressure_reason(monkeypatch, failure_kind):
    from simulator.battery.residue import _make_residue_pressure_model
    from simulator.chemistry import offgas_fo2
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.vapour_rail.nasa_cea import NasaCeaError
    monkeypatch.setattr(battery, "_new_internal_analytical_core", lambda: object())
    monkeypatch.setattr(battery, "_internal_analytical_vapor_pressure_adapter",
                        lambda **kwargs: SimpleNamespace(
                            vapor_pressures_Pa={}, diagnostics={}
                        ))
    def fail(*args, **kwargs):
        raise (NasaCeaError("CEA domain") if failure_kind == "domain" else OSError("CEA extract"))
    monkeypatch.setattr(offgas_fo2, "_oxygen_atom_partial_pressure_bar", fail)
    pressure = _make_residue_pressure_model(
        "internal-analytical", [("O", (None, 1, -0.5)), ("O2", (None, 1, -1))], None,
        temperature_K=2000, total_pressure_Pa=0, engine_metadata={}, engine_flags=set(),
        missing_channels_reason="residue_pressure_channels_missing", caller="oxygen failure regression",
    )
    with pytest.raises(ResidueInventoryRefusal) as exc:
        pressure({"FeO": 1.0}, -10)
    assert exc.value.reason == "residue_oxygen_pressure_unavailable"


@pytest.mark.parametrize("oxygen_parent", (None, ""))
def test_closure_continues_after_parent_exhaustion_with_atom_and_mass_closure(oxygen_parent):
    from simulator.accounting.formulas import parse_formula
    channels = tuple(ResidueChannel(s, s, p, 1.0, "stoichiometric packets")
                     for s, p in (("Fe", "FeO"), ("Mg", "MgO"),
                                  ("O", oxygen_parent), ("O2", oxygen_parent)))
    def pressure(n, p, temperature):
        return {"Fe": 1e-8 * 10**(-p / 2) if n.get("FeO", 0) > 0 else 0.0,
                "Mg": 1e-10 * 10**(-p / 2) if n.get("MgO", 0) > 0 else 0.0,
                "O": 1e-6 * 10**(p / 2), "O2": 1e5 * 10**p}
    initial = {"FeO": 0.01, "MgO": 1.0}
    result = integrate_knudsen_residue_inventory(
        initial, channels, pressure, temperature_path=((0.2, 2000),),
        measured_mass_loss_fraction=0.2, near_saturated=True, source_fO2_log_by_interval=(None,),
    )
    # FeO is exhausted. The remaining 80% of initial mass is entirely MgO:
    # .8*(.01*.071844+.040304)/.040304 = .8142604208019056 mol.
    assert result.residue_mol["FeO"] == 0.0
    assert result.evaporated_mol["O"] > 0.0
    assert result.evaporated_mol["O2"] > 0.0
    assert result.residue_mol["MgO"] == pytest.approx(0.8142604208019056, abs=1e-10)
    assert result.retained_oxygen_atoms_mol == pytest.approx(0.8142604208019056, abs=1e-10)
    assert max(abs(v) for v in result.atom_closure_mol.values()) < 1e-12
    def mass(amounts):
        return sum(n * float(parse_formula(s).molar_mass_kg_per_mol()) for s, n in amounts.items())
    assert mass(result.evaporated_mol) / mass(initial) == pytest.approx(0.2, abs=1e-10)


@pytest.mark.parametrize("pressures,reason", (
    ({"O2": 0.0}, "channel_missing"),
    ({"FeO": float("nan"), "O2": 0.0}, "residue_pressure_invalid"),
    ({"FeO": -1.0, "O2": 0.0}, "residue_pressure_invalid"),
))
def test_active_parent_pressure_is_still_required_and_validated(pressures, reason):
    with pytest.raises(ResidueInventoryRefusal) as exc:
        integrate_knudsen_residue_inventory(
            {"FeO": 1.0}, _channels(), lambda *args: pressures,
            temperature_path=((0.2, 2000),), measured_mass_loss_fraction=0.2,
            near_saturated=True, source_fO2_log_by_interval=(-10,),
        )
    assert exc.value.reason == reason


@pytest.mark.parametrize("mutation", ("fixed_activity", "wrong_exponent"))
def test_analytical_fe_guard_detects_mutations(monkeypatch, mutation):
    from simulator.battery.residue import _channel_terms, _residue_oxygen_balance
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    original = battery.internal_analytical_residue_vapor_pressure

    def mutated(**kwargs):
        response = original(**kwargs)
        if mutation == "fixed_activity":
            response.activity_coefficients["Fe"] = 1.0
        else:
            # Corrupt the pressure law just outside the guard tolerance,
            # leaving the real, redox-dependent activity intact.
            response.vapor_pressures_Pa["Fe"] *= 10 ** (2e-6 * kwargs["fO2_log"])
        return response

    monkeypatch.setattr(battery, "internal_analytical_residue_vapor_pressure", mutated)
    inventory, gas_channels, pressure = _real_analytical_cmas_pressure(1905.15)
    channels = tuple(ResidueChannel(s, s, parent, 1.0, "real analytical closure")
                     for s, (parent, _, _) in gas_channels)
    with pytest.raises(ResidueInventoryRefusal) as root:
        _residue_oxygen_balance(_channel_terms(channels), inventory,
                                lambda p: pressure(inventory, p), 1905.15)
    assert root.value.reason == "residue_pressure_law_exponent_mismatch"
    assert "'Fe': declared -0.5, observed " in root.value.detail
    with pytest.raises(ResidueInventoryRefusal) as extent:
        integrate_knudsen_residue_inventory(
            inventory, channels, lambda n, p, temperature: pressure(n, p),
            temperature_path=((0.01, 1905.15),), measured_mass_loss_fraction=0.01,
            near_saturated=True, source_fO2_log_by_interval=(None,),
        )
    assert extent.value.reason == root.value.reason
    assert extent.value.detail == root.value.detail


@pytest.mark.parametrize("oxygen_parent", (None, ""))
@pytest.mark.parametrize("oxygen_species", ("O", "O2"))
@pytest.mark.parametrize("invalid", (None, float("nan"), -1.0))
def test_parentless_oxygen_pressure_is_required_and_validated(oxygen_parent, oxygen_species, invalid):
    channels = (ResidueChannel("FeO", "FeO", "FeO", 1.0, "pressure guard"),
                ResidueChannel("O", "O", oxygen_parent, 1.0, "pressure guard"),
                ResidueChannel("O2", "O2", oxygen_parent, 1.0, "pressure guard"))
    pressures = {"FeO": 1.0, "O": 0.0, "O2": 0.0}
    if invalid is None:
        del pressures[oxygen_species]
    else:
        pressures[oxygen_species] = invalid
    with pytest.raises(ResidueInventoryRefusal) as exc:
        integrate_knudsen_residue_inventory(
            {"FeO": 1.0}, channels, lambda *args: pressures,
            temperature_path=((0.05, 2000),), measured_mass_loss_fraction=0.05,
            near_saturated=True, source_fO2_log_by_interval=(-10,),
        )
    assert exc.value.reason == ("channel_missing" if invalid is None else "residue_pressure_invalid")
    assert exc.value.detail == oxygen_species


@pytest.mark.parametrize("temperature_K,extent,wt", (
    (1749.15, 0.0146, {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95}),
    (1749.15, 0.0117, {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93}),
))
def test_real_markova_first_interval_retains_trace_al_and_closes_with_redox(temperature_K, extent, wt):
    """The redox response of ferrous activity must not block effusion."""
    from simulator.accounting.formulas import parse_formula
    from simulator.battery.residue import _channel_terms, _residue_oxygen_balance
    inventory = {s: w / 100 / float(parse_formula(s).molar_mass_kg_per_mol()) for s, w in wt.items()}
    inventory, gas_channels, pressure = _real_analytical_cmas_pressure(temperature_K, inventory)
    channels = tuple(ResidueChannel(s, s, parent, 1.0, "printed Markova first interval")
                     for s, (parent, _, _) in gas_channels)
    root = _residue_oxygen_balance(_channel_terms(channels), inventory,
                                    lambda p: pressure(inventory, p), temperature_K)
    assert root.relative_residual < 1e-9
    assert root.pressures_Pa["Fe"] == pytest.approx(pressure(inventory, math.log10(root.pO2_bar))["Fe"], rel=1e-12)
    assert root.pressures_Pa["Al"] > 0
    result = integrate_knudsen_residue_inventory(
        inventory, channels, lambda n, p, t: pressure(n, p),
        temperature_path=((extent, temperature_K),), measured_mass_loss_fraction=extent,
        near_saturated=True, source_fO2_log_by_interval=(None,),
    )
    assert result.evaporated_mol["Fe"] > 0
    assert max(map(abs, result.atom_closure_mol.values())) < 1e-11


def test_markova_first_interval_has_no_al_pressure_omission():
    from simulator.battery import score
    from simulator.battery.enums import NoticeKind

    context = score.load_score_context(sources=("kems-026-markova-1984",))
    cache = {}
    # Both samples start at 1476 C, so the panel name tells them apart.
    for panel in ("residual_melt_VI_lherzolite", "residual_melt_V_alumina_basalt"):
        rows = [
            row for row in context.observations.values()
            if panel in row.observation_id
            and score.quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
            and row.identity.temperature_K.value == Decimal("1749.15")
        ]
        assert len(rows) == 5
        assert {row.identity.species.formula for row in rows} == {
            "Al2O3", "CaO", "FeO", "MgO", "SiO2",
        }
        for row in rows:
            prediction = score._knudsen_residue_prediction(
                context, row, Engine.INTERNAL_ANALYTICAL, cache
            )
            assert prediction.value is not None and prediction.value > 0, prediction.refusal_detail
            assert not any(
                notice.kind is NoticeKind.INPUT_OMITTED and notice.reason.startswith("Al ")
                for notice in prediction.notices
            )


@pytest.mark.parametrize("temperature_K,wt", (
    (1749.15, {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95}),
    (1749.15, {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93}),
))
@pytest.mark.engine_cache_off
def test_markova_bracket_top_callback_retains_trace_al(
    temperature_K,
    wt,
    tmp_path,
    monkeypatch,
):
    """Cold storage and a fresh-process hit retain the computed pressure."""
    from simulator.accounting.formulas import parse_formula
    from simulator import engine_cache
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.diagnostic_helpers.binary_pot_battery import (
        PO2_COMMANDED,
        Po2Request,
        internal_analytical_residue_vapor_pressure,
    )

    # First call is the live solve. The file below is this test's own cache.
    monkeypatch.delenv("REGOLITH_ENGINE_CACHE", raising=False)
    inventory = {s: w / 100 / float(parse_formula(s).molar_mass_kg_per_mol()) for s, w in wt.items()}
    inventory, _channels, pressure = _real_analytical_cmas_pressure(temperature_K, inventory)
    predicted = pressure(inventory, 0.0)
    residue_request = {
        "core": battery._new_internal_analytical_core(),
        "temperature_C": temperature_K - 273.15,
        "pressure_bar": 0.0,
        "composition_kg": None,
        "composition_mol": inventory,
        "fO2_log": 0.0,
        "po2_request": Po2Request(mode=PO2_COMMANDED, po2_bar=1.0),
        "include_diagnostic_shadows": False,
    }
    response = internal_analytical_residue_vapor_pressure(**residue_request)
    database = tmp_path / "markova-engine-cache.sqlite"
    database.unlink(missing_ok=True)
    monkeypatch.setenv("REGOLITH_ENGINE_CACHE", str(database))
    engine_cache.engine_cache_counters(reset=True)
    cold = internal_analytical_residue_vapor_pressure(**residue_request)
    counts = engine_cache.engine_cache_counters(reset=True)["internal-analytical"]
    assert counts["misses"] == counts["stores"] == 1
    assert counts["hits"] == counts["read_error"] == counts["store_error"] == 0
    assert database.exists()
    internal_analytical_residue_vapor_pressure(**dict(residue_request, include_diagnostic_shadows=True))
    counts = engine_cache.engine_cache_counters(reset=True)["internal-analytical"]
    assert counts["misses"] == 1

    result_path = tmp_path / "markova-warm-result.pkl"
    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=_read_markova_residue_cache_in_fresh_process,
        args=(str(database), str(result_path), temperature_K, inventory),
    )
    process.start()
    process.join(timeout=180)
    if process.is_alive():
        process.terminate()
        process.join()
        pytest.fail("fresh-process Markova cache hit timed out")
    assert process.exitcode == 0
    with result_path.open("rb") as stream:
        warm = pickle.load(stream)

    from simulator.melt_backend.base import equilibrium_cache_value

    consumed = [equilibrium_cache_value(vars(result), engine_id="internal-analytical") for result in (response, cold, warm)]
    assert consumed[0] == consumed[1] == consumed[2]
    assert response.vapor_pressures_Pa == cold.vapor_pressures_Pa == warm.vapor_pressures_Pa
    assert 0 < predicted["Al"] == response.vapor_pressures_Pa["Al"] <= 1e-15
    report = battery._internal_analytical_vapor_pressure_adapter(**residue_request)
    assert "Al" not in report.vapor_pressures_Pa
    omissions = report.diagnostics["vapor_pressure_diagnostic"]["below_reporting_threshold_omissions"]
    assert omissions["Al"]["computed_pressure_Pa"] == predicted["Al"]


def test_ia_flux_selection_uses_catalog_for_every_package_channel(monkeypatch):
    import openimcc
    from simulator.battery import residue, score
    from simulator.battery.enums import NoticeKind
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    pack = openimcc.load_gas_datapack()
    parents = ("SiO2", "Al2O3", "Na2O", "K2O", "Rb2O", "ZrO2", "FeO")
    channels, _ = battery._openimcc_gas_channels_and_omission_notices(parents, pack)
    missing = {"AlSiO", "Si2O2", "NaO", "KO", "Rb", "RbO", "Rb2O", "Zr", "ZrO", "ZrO2", "FeO"}
    quantity = Quantity.RESIDUE_COMPONENT_COMPOSITION

    def check_selection():
        notices = []
        selected = residue._residue_flux_channels("internal-analytical", channels, notices, quantity)
        assert {name for name, _ in selected} == {name for name, _ in channels} - missing
        assert {n.reason.split()[0] for n in notices if n.kind is NoticeKind.INPUT_OMITTED} == missing
        assert score.FLAGGED_STRATUM_OUT_OF_CERTIFIED_BAND in score.flagged_strata(notices)
        assert residue._residue_flux_channels("openimcc", channels, [], quantity) == tuple(channels)

    check_selection()
    # Re-admitting the pure-metal association law must fail the same
    # package-wide selection check, even with all missing laws excluded.
    with monkeypatch.context() as patch:
        patch.setattr(residue, "_residue_flux_exclusion", lambda row: None)
        with pytest.raises(AssertionError):
            check_selection()

    original = residue._residue_catalog_match

    def old_rule(species, *args, **kwargs):
        if species not in {"Si2O2", "AlSiO"}:
            return species, {}
        return original(species, *args, **kwargs)

    monkeypatch.setattr(residue, "_residue_catalog_match", old_rule)
    with pytest.raises(AssertionError):
        check_selection()


def test_real_callback_refuses_channel_the_provider_did_not_omit():
    """A required key with no omission record is still a missing channel."""
    from simulator.accounting.formulas import parse_formula
    wt = {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95}
    inventory = {s: w / 100 / float(parse_formula(s).molar_mass_kg_per_mol()) for s, w in wt.items()}
    inventory, _channels, pressure = _real_analytical_cmas_pressure(
        1748.15, inventory, extra_channels=(("Zr", (None, 1, 0)),),
    )
    with pytest.raises(ResidueInventoryRefusal) as exc:
        pressure(inventory, 0.0)
    assert exc.value.reason == "residue_pressure_channels_missing"
    assert exc.value.detail == "Zr"


def test_analytical_callback_at_2000k_returns_finite_al():
    """Passing real callback: Al is reported, so there is no omission record."""
    inventory, _channels, pressure = _real_analytical_cmas_pressure(2000)
    predicted = pressure(inventory, -10)
    assert "Al" in predicted
    assert math.isfinite(predicted["Al"])
    assert predicted["Al"] > 0.0
