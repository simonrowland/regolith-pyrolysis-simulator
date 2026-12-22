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
    _make_residue_pressure_model as _MAKE_RESIDUE_PRESSURE_MODEL,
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


def _use_openimcc_pressure_stub(monkeypatch, residue, openimcc_bridge, gas_pressures):
    class ImccNonconvergenceError(Exception):
        pass

    state = SimpleNamespace(
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        parent_oxide_activities={"FeO": 0.2, "MgO": 0.3},
        parent_oxides=("FeO", "MgO"),
        notices=("openimcc gas evaluation omitted a fixture channel",),
    )
    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=ImccNonconvergenceError),
    )
    monkeypatch.setattr(
        residue, "_cached_isolated_openimcc_state", lambda *_args, **_kwargs: state
    )
    monkeypatch.setattr(
        residue, "_make_residue_pressure_model", _MAKE_RESIDUE_PRESSURE_MODEL
    )
    monkeypatch.setattr(
        openimcc_bridge, "evaluate_gas", lambda *_args, **_kwargs: gas_pressures
    )


def _install_zero_filled_openimcc_pressure_mutation(monkeypatch, residue):
    original = residue._openimcc_residue_pressure_values

    def zero_fill(base, channel_parents, exponents, logp, **kwargs):
        kwargs.pop("target_formula", None)
        pressures, omitted = original(
            base, channel_parents, exponents, logp, **kwargs
        )
        return pressures | dict.fromkeys(omitted, 0.0), ()

    monkeypatch.setattr(
        residue, "_openimcc_residue_pressure_values", zero_fill
    )


@pytest.mark.engine_cache_off
def test_omitted_non_target_openimcc_channel_is_a_lower_bound_in_scored_output(
    extent_point, monkeypatch
):
    import simulator.battery.residue as residue
    from simulator.battery.score import (
        ScoreContext,
        _knudsen_residue_prediction,
        compile_residual,
    )
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge

    reference, experiment, rows = extent_point
    channels = [
        ("Fe", ("FeO", 1.0, 0.5)),
        ("Mg", ("MgO", 1.0, 0.5)),
        ("O2", (None, 1.0, -1.0)),
    ]
    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    _use_openimcc_pressure_stub(
        monkeypatch,
        residue,
        openimcc_bridge,
        {"Fe": 1.0e-6, "O2": 1.0e-5},
    )
    context = ScoreContext(
        {},
        {experiment.experiment_id: experiment},
        {row.observation_id: row for row in (*rows, reference)},
    )

    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, (*rows, reference)
    )
    notice = next(
        item for item in result["notices"] if "LOWER BOUND" in item.reason
    )
    assert "Mg" in notice.reason
    assert "total mass loss / O-balance" in notice.reason
    prediction = _knudsen_residue_prediction(
        context, reference, Engine.OPENIMCC
    )
    residual, _candidate = compile_residual(
        reference,
        Engine.OPENIMCC,
        context=context,
        prediction=prediction,
    )
    assert any("Mg" in item.reason and "LOWER BOUND" in item.reason for item in prediction.notices)
    assert any("Mg" in item.reason and "LOWER BOUND" in item.reason for item in residual.notices)

    def assert_lower_bound_notice():
        mutated = predict_knudsen_residue_composition(
            "openimcc", reference, experiment, (*rows, reference)
        )
        assert any(
            "Mg" in item.reason and "LOWER BOUND" in item.reason
            for item in mutated["notices"]
        )

    with monkeypatch.context() as mutation:
        _install_zero_filled_openimcc_pressure_mutation(mutation, residue)
        with pytest.raises(AssertionError):
            assert_lower_bound_notice()


@pytest.mark.engine_cache_off
def test_knudsen_all_channels_missing_prioritizes_mgo_target(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge

    reference, experiment, rows = extent_point
    reference = replace(
        reference, identity=replace(reference.identity, species=Species("MgO", Phase.L))
    )
    channels = [("Mg", ("MgO", 1.0, 0.5)), ("O2", (None, 1.0, -1.0))]
    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    _use_openimcc_pressure_stub(monkeypatch, residue, openimcc_bridge, {})
    context = ScoreContext(
        {}, {experiment.experiment_id: experiment},
        {row.observation_id: row for row in (*rows, reference)},
    )
    prediction = _knudsen_residue_prediction(context, reference, Engine.OPENIMCC)
    assert prediction.refusal_detail["reason"] == "engine_omitted_channel:MgO"
    assert "openimcc gas evaluation omitted a fixture channel" in prediction.refusal_detail["detail"]


@pytest.mark.engine_cache_off
def test_omitted_target_openimcc_channel_is_a_typed_refusal(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge

    reference, experiment, rows = extent_point
    channels = [
        ("Fe", ("FeO", 1.0, 0.5)),
        ("Mg", ("MgO", 1.0, 0.5)),
        ("O2", (None, 1.0, -1.0)),
    ]
    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    _use_openimcc_pressure_stub(
        monkeypatch,
        residue,
        openimcc_bridge,
        {"Mg": 1.0e-6, "O2": 1.0e-5},
    )

    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, (*rows, reference)
    )
    assert "Fe" in result["engine_omitted_channels_by_parent"]["FeO"]
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction

    context = ScoreContext(
        {},
        {experiment.experiment_id: experiment},
        {row.observation_id: row for row in (*rows, reference)},
    )
    prediction = _knudsen_residue_prediction(context, reference, Engine.OPENIMCC)
    assert prediction.refusal_detail["reason"] == "engine_omitted_channel:FeO"
    assert "Fe" in prediction.refusal_detail["detail"]
    assert "openimcc gas evaluation omitted a fixture channel" in prediction.refusal_detail["detail"]

    def assert_target_refusal():
        candidate = _knudsen_residue_prediction(
            context, reference, Engine.OPENIMCC
        )
        assert candidate.refusal_detail.get("reason") == "engine_omitted_channel:FeO"

    with monkeypatch.context() as mutation:
        _install_zero_filled_openimcc_pressure_mutation(mutation, residue)
        with pytest.raises(AssertionError):
            assert_target_refusal()


@pytest.mark.engine_cache_off
def test_knudsen_linear_temperature_omission_stays_in_diagnostic_arm(
    extent_point, monkeypatch
):
    from types import SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import Notice

    reference, experiment, rows = extent_point
    channels = [
        ("Fe", ("FeO", 1.0, 0.5)),
        ("Mg", ("MgO", 1.0, 0.5)),
        ("O2", (None, 1.0, -1.0)),
    ]
    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    callbacks = []

    def pressure_model_factory(
        _engine, _channels, _gas_pack, *, temperature_K, **_kwargs
    ):
        diagnostic_only = temperature_K == 2050.0

        def pressure_model(_inventory, logp):
            values = {
                "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
                "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
                "O2": 1.0e5 * 10.0**logp,
            }
            if diagnostic_only:
                values.pop("Mg")
            return values

        pressure_model.engine = "openimcc"
        pressure_model.engine_available_channels = None
        pressure_model.engine_omitted_channels = {"Mg"} if diagnostic_only else set()
        pressure_model.engine_omitted_channels_by_parent = (
            {"MgO": {"Mg"}} if diagnostic_only else {}
        )
        pressure_model.engine_notice_texts = (
            {"diagnostic-only OpenIMCC omission"} if diagnostic_only else set()
        )
        pressure_model.engine_omission_notices = []
        if diagnostic_only:
            pressure_model.engine_omission_notices.append(
                Notice(
                    kind=NoticeKind.INPUT_OMITTED,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason=(
                        "diagnostic OpenIMCC omitted Mg; total mass loss / "
                        "O-balance is a LOWER BOUND"
                    ),
                    origin="engine:openimcc",
                )
            )
        callbacks.append((temperature_K, pressure_model))
        return pressure_model

    monkeypatch.setattr(residue, "_make_residue_pressure_model", pressure_model_factory)

    def integrate(_initial, _channels, pressure_model, **kwargs):
        if kwargs.get("linear_temperature"):
            assert "Mg" not in pressure_model(_initial, -10.0, 2050.0)
        else:
            assert "Mg" in pressure_model(_initial, -10.0, 2100.0)
        return SimpleNamespace(
            residue_mol={"FeO": 0.5, "MgO": 0.5},
            evaporated_mol={},
            retained_oxygen_atoms_mol=1.0,
            atom_closure_mol={"Fe": 0.0, "Mg": 0.0, "O": 0.0},
        )

    monkeypatch.setattr(residue, "integrate_knudsen_residue_inventory", integrate)

    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, (*rows, reference)
    )

    assert callbacks
    assert result["linear_temperature_diagnostic"]["composition_wt_pct"]
    assert result["linear_temperature_diagnostic"][
        "engine_omitted_channels_by_parent"
    ] == {"MgO": ("Mg",)}
    assert any(
        "Mg" in notice.reason and "LOWER BOUND" in notice.reason
        for notice in result["linear_temperature_diagnostic"]["notices"]
    )
    assert "engine_omitted_channels_by_parent" not in result
    assert all("LOWER BOUND" not in notice.reason for notice in result["notices"])


def test_knudsen_exports_accepted_linear_below_threshold_notice(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import Notice

    reference, experiment, rows = extent_point
    factory = residue._make_residue_pressure_model
    notice = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="diagnostic-only below-threshold pressure",
        origin="engine:internal-analytical",
    )

    def with_notice(*args, temperature_K, **kwargs):
        callback = factory(*args, temperature_K=temperature_K, **kwargs)
        callback.below_threshold_omission_notices = []

        def accept(logp, inventory):
            if 2000.0 < temperature_K < 2100.0:
                callback.below_threshold_omission_notices.append(notice)

        callback._on_accepted_evaluation = accept
        return callback

    monkeypatch.setattr(residue, "_make_residue_pressure_model", with_notice)
    result = predict_knudsen_residue_composition(
        "internal-analytical", reference, experiment, (*rows, reference)
    )
    assert notice not in result["notices"]
    assert notice in result["linear_temperature_diagnostic"]["notices"]


def test_knudsen_two_temperature_path_keeps_flux_before_channel_omission() -> None:
    import simulator.battery.residue as residue

    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    evaluations: list[tuple[float, dict[str, float]]] = []

    def pressure_model(inventory, logp, temperature):
        evaluations.append((temperature, dict(inventory)))
        pressures = {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }
        if temperature > 2000.0:
            pressures.pop("Mg")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set(), "MgO": set()}
    pressure_model.engine_notice_texts = {"fixture omitted Mg at the second temperature"}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_omission_notices = []

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0, -10.0),
    )

    assert evaluations
    assert result.evaporated_mol["Mg"] > 0.0
    assert result.residue_mol["MgO"] < 1.0
    omission_record = pressure_model.engine_omitted_first_by_channel["Mg"]
    assert omission_record["step"] == 2
    assert omission_record["extent"] == pytest.approx(0.1)
    assert omission_record["temperature_K"] == pytest.approx(2100.0)
    reason = residue._openimcc_residue_omission_reason(
        tuple(pressure_model.engine_omitted_channels),
        tuple(pressure_model.engine_notice_texts),
        pressure_model.engine_omitted_first_by_channel,
    )
    assert "Mg" in reason and "LOWER BOUND" in reason and "step 2" in reason


@pytest.mark.parametrize("channel_order", [("O2", "Fe"), ("Fe", "O2")])
def test_knudsen_complete_omission_after_flux_is_channel_order_independent(
    channel_order: tuple[str, str],
) -> None:
    import simulator.battery.residue as residue

    channels_by_species = {
        "Fe": ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        "O2": ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    }
    channels = tuple(channels_by_species[species] for species in channel_order)

    def pressure_model(_inventory, logp, temperature):
        if temperature > 2000.0:
            return {}
        return {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_notice_texts = {"fixture omitted every channel at T2"}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0, -10.0),
    )

    assert result.evaporated_mol["Fe"] > 0.0
    assert set(pressure_model.engine_omitted_channels) == {"Fe", "O2"}
    assert all(
        record["step"] == 2
        for record in pressure_model.engine_omitted_first_by_channel.values()
    )
    assert pressure_model._residue_omission_trajectory.truncated
    assert pressure_model._residue_omission_trajectory.truncation_reason is None
    reason = residue._openimcc_residue_omission_reason(
        tuple(pressure_model.engine_omitted_channels),
        tuple(pressure_model.engine_notice_texts),
        pressure_model.engine_omitted_first_by_channel,
    )
    assert "LOWER BOUND" in reason and "step 2" in reason


@pytest.mark.engine_cache_off
def test_knudsen_prediction_does_not_preprobe_later_temperature(
    extent_point, monkeypatch
) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge

    reference, experiment, rows = extent_point
    channels = [
        ("Fe", ("FeO", 1.0, 0.5)),
        ("Mg", ("MgO", 1.0, 0.5)),
        ("O2", (None, 1.0, -1.0)),
    ]
    monkeypatch.setattr(
        battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    package = ModuleType("openimcc")
    package.__path__ = []
    package.load_gas_datapack = lambda: object()
    monkeypatch.setitem(sys.modules, "openimcc", package)

    class ImccNonconvergenceError(Exception):
        pass

    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=ImccNonconvergenceError),
    )
    pressure_model_kwargs = []

    def pressure_model_factory(*args, **kwargs):
        pressure_model_kwargs.append(dict(kwargs))
        return _MAKE_RESIDUE_PRESSURE_MODEL(*args, **kwargs)

    monkeypatch.setattr(
        residue, "_make_residue_pressure_model", pressure_model_factory
    )
    state = SimpleNamespace(
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        parent_oxide_activities={"FeO": 0.2, "MgO": 0.3},
        parent_oxides=("FeO", "MgO"),
        notices=("OpenIMCC omitted Mg at the second temperature",),
    )
    evaluated_compositions: list[tuple[float, dict[str, float]]] = []

    def cached_state(composition, temperature, *_args, **_kwargs):
        evaluated_compositions.append((
            float(temperature),
            {str(oxide): float(amount) for oxide, amount in composition.items()},
        ))
        return state

    def evaluate_gas(_activities, temperature, *_args, **_kwargs):
        pressures = {"Fe": 1.0e-6, "Mg": 1.0e-6, "O2": 1.0e-6}
        if float(temperature) > 2000.0:
            pressures = {}
        return pressures

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", cached_state)
    monkeypatch.setattr(openimcc_bridge, "evaluate_gas", evaluate_gas)

    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, (*rows, reference)
    )

    first_temperature_inventory = next(
        inventory for temperature, inventory in evaluated_compositions
        if temperature == 2000.0
    )
    second_temperature_inventory = next(
        inventory for temperature, inventory in evaluated_compositions
        if temperature == 2100.0
    )
    assert second_temperature_inventory != first_temperature_inventory
    assert second_temperature_inventory["MgO"] < first_temperature_inventory["MgO"]
    assert result["final_inventory_mol"]["MgO"] < first_temperature_inventory["MgO"]
    assert any(
        "Mg" in notice.reason and "LOWER BOUND" in notice.reason
        for notice in result["notices"]
    )
    assert pressure_model_kwargs
    assert all(kwargs["target_formula"] is None for kwargs in pressure_model_kwargs)
    assert all(kwargs["defer_omission_commit"] for kwargs in pressure_model_kwargs)
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction

    context = ScoreContext(
        {},
        {experiment.experiment_id: experiment},
        {row.observation_id: row for row in (*rows, reference)},
    )
    scored = _knudsen_residue_prediction(context, reference, Engine.OPENIMCC)
    assert scored.refusal_detail["reason"] == "engine_omitted_channel:FeO"


@pytest.mark.engine_cache_off
def test_score_store_knudsen_memo_rechecks_each_rows_target(extent_point, monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind, Rail
    from simulator.battery.records import Notice
    from simulator.battery.score import ScoreContext, score_store

    reference, experiment, rows = extent_point
    magnesium_oxide = replace(
        reference,
        observation_id="residue-mgo",
        identity=replace(
            reference.identity, species=Species("MgO", Phase.L)
        ),
    )
    magnesium_retention = replace(
        reference,
        observation_id="residue-z-mg-retention",
        identity=replace(
            reference.identity,
            quantity=Quantity.ELEMENT_RETENTION_RATIO,
            species=Species("Mg", Phase.L),
        ),
    )
    context = ScoreContext(
        {},
        {experiment.experiment_id: experiment},
        {
            row.observation_id: row
            for row in (*rows, reference, magnesium_oxide, magnesium_retention)
        },
    )
    calls: list[str] = []
    notice = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="openimcc omitted Mg; total mass loss / O-balance is a LOWER BOUND",
        origin="engine:openimcc",
    )

    def predict(_engine, row, *_args, **_kwargs):
        calls.append(row.identity.species.formula)
        return {
            "composition_wt_pct": {"FeO": 50.0, "MgO": 50.0},
            "notices": (notice,),
            "engine_omitted_channels_by_parent": {"MgO": ("Mg",)},
            "engine_notice_texts": ("openimcc omitted Mg",),
            "initial_inventory_mol": {"FeO": 1.0, "MgO": 1.0},
            "final_inventory_mol": {"FeO": 0.9, "MgO": 0.9},
        }

    monkeypatch.setattr(residue, "predict_knudsen_residue_composition", predict)
    monkeypatch.setattr(
        residue, "_require_element_retention_transport_inputs", lambda _inputs: None
    )
    monkeypatch.setattr(
        residue, "_duration_seconds_with_source", lambda *_args: (60.0, "fixture")
    )
    monkeypatch.setattr(
        residue,
        "_printed_fm_definition",
        lambda *_args: ("fixture", {"concentration_basis": "mass"}),
    )

    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    by_reference = {row.reference: row for row in residuals}

    assert calls == ["FeO"]
    assert by_reference[reference.observation_id].numeric is not None
    for target in (magnesium_oxide, magnesium_retention):
        residual = by_reference[target.observation_id]
        assert residual.numeric is None
        assert residual.refusal.detail["reason"] == "engine_omitted_channel:" + (
            target.identity.species.formula
        )


@pytest.mark.engine_cache_off
def test_knudsen_missing_parent_channels_do_not_blame_row_formula(
    extent_point, monkeypatch
):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery
    from simulator.melt_backend import openimcc_bridge

    reference, experiment, rows = extent_point
    aluminum = replace(
        reference,
        identity=replace(
            reference.identity, species=Species("Al2O3", Phase.L)
        ),
    )
    monkeypatch.setattr(
        battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (
            [
                ("Fe", ("FeO", 1.0, 0.5)),
                ("Mg", ("MgO", 1.0, 0.5)),
                ("O2", (None, 1.0, -1.0)),
            ],
            (),
        ),
    )
    _use_openimcc_pressure_stub(
        monkeypatch,
        residue,
        openimcc_bridge,
        {"O2": 1.0e-5},
    )

    with pytest.raises(ResidueInventoryRefusal) as missing:
        predict_knudsen_residue_composition(
            "openimcc", aluminum, experiment, (*rows, aluminum)
        )

    assert missing.value.reason == "residue_gas_channels_missing"
    assert missing.value.reason != "engine_omitted_channel:Al2O3"


def test_knudsen_integrator_keeps_channel_flux_before_midrun_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scipy.integrate
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    class ImccNonconvergenceError(Exception):
        pass

    openimcc_package = ModuleType("openimcc")
    openimcc_package.__path__ = []
    monkeypatch.setitem(sys.modules, "openimcc", openimcc_package)
    monkeypatch.setitem(
        sys.modules,
        "openimcc.kernel",
        SimpleNamespace(ImccNonconvergenceError=ImccNonconvergenceError),
    )
    evaluated_mg_activities = []
    initial_mg_activity = []

    solve = scipy.integrate.solve_ivp

    def with_rejected_trial(fun, interval, start, **kwargs):
        trial = list(start)
        # Preserve the fixture’s opening activity ratio.
        trial[0] = trial[1] = 2.0
        fun(interval[1], trial)
        return solve(fun, interval, start, **kwargs)

    monkeypatch.setattr(scipy.integrate, "solve_ivp", with_rejected_trial)

    def cached_state(composition, *_args, **_kwargs):
        rejected = composition["MgO"] > 1.0
        total = sum(float(value) for value in composition.values())
        return SimpleNamespace(
            flags=("rejected trial",) if rejected else (),
            extrapolated=False,
            pack_model_id="fixture-model",
            pack_version="fixture-version",
            pack_digest="fixture-digest",
            openimcc_version="fixture-openimcc",
            parent_oxide_activities={
                oxide: float(amount) / total
                for oxide, amount in composition.items()
            },
            parent_oxides=tuple(composition),
            notices=("rejected trial",) if rejected else ("OpenIMCC fixture omitted Mg gas after the opening probe",),
        )

    def evaluate_gas(activities, *_args, **_kwargs):
        mg_activity = float(activities.get("MgO", 0.0))
        evaluated_mg_activities.append(mg_activity)
        if not initial_mg_activity:
            initial_mg_activity.append(mg_activity)
        pressures = {"Fe": 1.0e-8, "Mg": 1.0e-8, "O2": 1.0e-8}
        if mg_activity < initial_mg_activity[0] * 0.99:
            pressures.pop("Mg")
        return pressures

    monkeypatch.setattr(
        residue, "_cached_isolated_openimcc_state", cached_state
    )
    monkeypatch.setattr(openimcc_bridge, "evaluate_gas", evaluate_gas)
    flags = set()
    base_pressure_model = residue._make_residue_pressure_model(
        "openimcc",
        [
            ("Fe", ("FeO", 1.0, 0.5)),
            ("Mg", ("MgO", 1.0, 0.5)),
            ("O2", (None, 1.0, -1.0)),
        ],
        object(),
        temperature_K=2073.0,
        total_pressure_Pa=0.0,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="unused",
        caller="dynamic Knudsen residue test",
        defer_omission_commit=True,
    )

    def pressure_model(inventory, logp, _temperature):
        pressures = base_pressure_model(inventory, logp)
        pressure_model._on_accepted_evaluation = getattr(
            base_pressure_model, "_on_accepted_evaluation", None
        )
        return pressures

    pressure_model.engine = base_pressure_model.engine
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = base_pressure_model.engine_omitted_channels
    pressure_model.engine_omitted_channels_by_parent = (
        base_pressure_model.engine_omitted_channels_by_parent
    )
    pressure_model.engine_notice_texts = base_pressure_model.engine_notice_texts
    pressure_model.engine_omission_notices = base_pressure_model.engine_omission_notices

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        (
            ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
            ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        ),
        pressure_model,
        temperature_path=((0.2, 2073.0),),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0,),
    )

    activity_boundary = initial_mg_activity[0] * 0.99
    assert any(activity >= activity_boundary for activity in evaluated_mg_activities)
    assert any(activity < activity_boundary for activity in evaluated_mg_activities), (
        evaluated_mg_activities
    )
    assert result.evaporated_mol["Mg"] > 0.0
    assert pressure_model.engine_available_channels == {"Fe", "O2"}
    omission = next(
        notice
        for notice in pressure_model.engine_omission_notices
        if "Mg" in notice.reason
    )
    assert "LOWER BOUND" in omission.reason
    assert "after the opening probe" in omission.reason
    assert "rejected trial" not in omission.reason
    assert "rejected trial" not in flags


def test_knudsen_rejects_trial_stage_omission_without_losing_flux_to_boundary() -> None:
    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def full_pressures(_inventory, logp, _temperature):
        return {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }

    boundary = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        full_pressures,
        temperature_path=((0.1, 2000.0),),
        measured_mass_loss_fraction=0.1,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0,),
    )
    boundary_mg_inventory = boundary.residue_mol["MgO"]
    trial_beyond_boundary = False

    def pressure_model(inventory, logp, temperature):
        nonlocal trial_beyond_boundary
        if inventory.get("MgO", 0.0) < boundary_mg_inventory:
            trial_beyond_boundary = True
            return {
                species: value
                for species, value in full_pressures(inventory, logp, temperature).items()
                if species != "Mg"
            }
        return full_pressures(inventory, logp, temperature)

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set(), "MgO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omits Mg above the extent boundary"}
    pressure_model.engine_omission_notices = []

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.2, 2000.0),),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0,),
    )

    assert trial_beyond_boundary
    assert result.evaporated_mol["Mg"] == pytest.approx(
        boundary.evaporated_mol["Mg"], rel=1.0e-6
    )
    omission_record = pressure_model.engine_omitted_first_by_channel["Mg"]
    assert omission_record["step"] == 1
    assert omission_record["extent"] == pytest.approx(0.1, abs=1.0e-8)
    assert omission_record["temperature_K"] == pytest.approx(2000.0)


def test_knudsen_oxygen_omission_after_metal_flux_truncates_at_that_step() -> None:
    import simulator.battery.residue as residue

    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    second_step_evaluations = 0
    pressure_evaluations = 0

    def pressure_model(_inventory, logp, temperature):
        nonlocal pressure_evaluations, second_step_evaluations
        pressure_evaluations += 1
        pressures = {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }
        if temperature > 2000.0:
            second_step_evaluations += 1
            pressures.pop("O2")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set(), "MgO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omitted O2 at step 2"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(None, None),
    )

    assert result.evaporated_mol["Fe"] > 0.0
    assert result.evaporated_mol["Mg"] > 0.0
    assert pressure_model._residue_omission_trajectory.truncated
    assert set(pressure_model.engine_omitted_channels) == {"O2"}
    assert pressure_model.engine_omitted_channels_by_parent == {
        "FeO": set(), "MgO": set()
    }
    assert pressure_model.engine_omitted_first_by_channel["O2"]["step"] == 2
    assert second_step_evaluations == 1
    accepted_pressure_evaluations = pressure_evaluations
    repeated = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(None, None),
    )
    assert pressure_evaluations == accepted_pressure_evaluations
    assert repeated.residue_mol == result.residue_mol
    assert repeated.retained_oxygen_atoms_mol == result.retained_oxygen_atoms_mol
    assert repeated.evaporated_mol == {}
    assert repeated.pO2_bar_by_step == ()
    reason = pressure_model.engine_omission_notices[0].reason
    assert "LOWER BOUND" in reason
    assert "step 2" in reason
    assert "trajectory truncated because residue_trajectory_truncated_oxygen_channels_missing" in reason
    refusal = residue._residue_trajectory_truncation_target_refusal(
        "FeO",
        residue._residue_trajectory_truncation_record(
            pressure_model._residue_omission_trajectory
        ),
    )
    assert refusal is not None
    assert refusal.reason == "residue_trajectory_truncated_oxygen_channels_missing"
    assert "step 2" in refusal.detail


def test_knudsen_empty_response_after_parent_exhaustion_is_not_oxygen_truncation():
    import simulator.battery.residue as residue

    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    second_step_evaluations = 0

    def pressure_model(inventory, logp, temperature):
        nonlocal second_step_evaluations
        if temperature > 2000.0:
            second_step_evaluations += 1
            return {}
        return {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set(), "MgO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omitted all channels at step 2"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    result = integrate_knudsen_residue_inventory(
        {"FeO": 0.001, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2,
        near_saturated=True,
        source_fO2_log_by_interval=(None, None),
    )

    trajectory = pressure_model._residue_omission_trajectory
    assert result.residue_mol["FeO"] == 0.0
    assert result.evaporated_mol["Fe"] > 0.0
    assert trajectory.truncated
    assert trajectory.truncation_reason is None
    assert set(pressure_model.engine_omitted_channels) == {"Mg", "O2"}
    assert "Fe" not in pressure_model.engine_omitted_first_by_channel
    assert second_step_evaluations == 1


def _run_knudsen_oxygen_channel_omission(
    temperature_path: tuple[tuple[float, float], ...],
    *,
    omitted_from_opening: bool = False,
    empty_from_opening: bool = False,
):
    import simulator.battery.residue as residue

    fe = ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture")
    oxygen = ResidueChannel("O", "O", None, 1.0, "fixture")
    oxygen2 = ResidueChannel("O2", "O2", None, 1.0, "fixture")
    channels = (oxygen2, oxygen, fe) if empty_from_opening else (fe, oxygen, oxygen2)

    def pressure_model(_inventory, _logp, temperature):
        pressures = {"Fe": 1.0e-8, "O": 1.0e-8, "O2": 1.0e-8}
        if empty_from_opening:
            return {}
        if omitted_from_opening:
            return {"Fe": pressures["Fe"]}
        if temperature >= 2100.0:
            pressures.pop("O")
        if temperature >= 2200.0:
            pressures.pop("O2")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {channel.species for channel in channels}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omits oxygen channels by temperature"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_path=temperature_path,
        measured_mass_loss_fraction=temperature_path[-1][0],
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0,) * len(temperature_path),
    )
    return result, pressure_model


def test_knudsen_continues_when_one_oxygen_channel_is_omitted() -> None:
    import simulator.battery.residue as residue

    first_step, _ = _run_knudsen_oxygen_channel_omission(((0.1, 2000.0),))
    result, pressure_model = _run_knudsen_oxygen_channel_omission(
        ((0.1, 2000.0), (0.2, 2100.0))
    )

    assert result.evaporated_mol["Fe"] > first_step.evaporated_mol["Fe"]
    assert pressure_model.engine_omitted_channels == {"O"}
    assert pressure_model.engine_available_channels == {"Fe", "O2"}
    assert not pressure_model._residue_omission_trajectory.truncated
    assert residue._residue_engine_omitted_target_refusal(
        "FeO", pressure_model.engine_omitted_channels_by_parent
    ) is None


def test_knudsen_truncates_when_the_last_oxygen_channel_is_omitted() -> None:
    import simulator.battery.residue as residue

    result, pressure_model = _run_knudsen_oxygen_channel_omission(
        ((0.1, 2000.0), (0.2, 2100.0), (0.3, 2200.0))
    )

    assert result.evaporated_mol["Fe"] > 0.0
    assert pressure_model._residue_omission_trajectory.truncated
    assert pressure_model.engine_omitted_channels == {"O", "O2"}
    assert pressure_model.engine_omitted_channels_by_parent == {"FeO": set()}
    assert pressure_model.engine_omitted_first_by_channel["O"]["step"] == 2
    assert pressure_model.engine_omitted_first_by_channel["O2"]["step"] == 3
    reason = pressure_model.engine_omission_notices[0].reason
    assert "LOWER BOUND" in reason
    assert "step 3" in reason
    assert "trajectory truncated because residue_trajectory_truncated_oxygen_channels_missing" in reason
    refusal = residue._residue_trajectory_truncation_target_refusal(
        "FeO",
        residue._residue_trajectory_truncation_record(
            pressure_model._residue_omission_trajectory
        ),
    )
    assert refusal is not None
    assert refusal.reason == "residue_trajectory_truncated_oxygen_channels_missing"
    assert "step 3" in refusal.detail


def test_knudsen_refuses_when_both_oxygen_channels_are_missing_at_opening() -> None:
    temperature_path = ((0.1, 2000.0),)

    with pytest.raises(ResidueInventoryRefusal) as refused:
        _run_knudsen_oxygen_channel_omission(
            temperature_path, omitted_from_opening=True
        )

    assert refused.value.reason == "residue_oxygen_channels_missing"


def test_knudsen_classifies_an_empty_opening_as_all_channels_omitted() -> None:
    with pytest.raises(ResidueInventoryRefusal) as refused:
        _run_knudsen_oxygen_channel_omission(
            ((0.1, 2000.0),), empty_from_opening=True
        )

    assert refused.value.reason == "engine_omitted_all_channels"


def test_knudsen_does_not_commit_a_rejected_trial_stage_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scipy.integrate
    import simulator.battery.residue as residue

    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture"),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    evaluated_temperatures = []
    rejected_trial_stage = False

    def pressure_model(inventory, logp, temperature):
        evaluated_temperatures.append(float(temperature))
        pressures = {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "Mg": 2.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e5 * 10.0**logp,
        }
        if rejected_trial_stage and inventory.get("MgO", 0.0) < 1.0:
            pressures.pop("Mg")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set(), "MgO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omits Mg at a trial composition"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    real_solve_ivp = scipy.integrate.solve_ivp
    rejected = False

    def reject_trial_then_solve(fun, interval, start_state, **kwargs):
        nonlocal rejected, rejected_trial_stage
        if not rejected:
            rejected = True
            trial_state = list(start_state)
            trial_state[1] = 0.9
            rejected_trial_stage = True
            try:
                with pytest.raises(residue._ResidueChannelOmittedDuringRun) as omitted:
                    fun(interval[1], trial_state)
            finally:
                rejected_trial_stage = False
            assert omitted.value.species == "Mg"
            raise omitted.value
        return real_solve_ivp(fun, interval, start_state, **kwargs)

    monkeypatch.setattr(scipy.integrate, "solve_ivp", reject_trial_then_solve)
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        pressure_model,
        temperature_path=((1.0e-10, 2000.0), (0.1, 2100.0)),
        measured_mass_loss_fraction=0.1,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0, -10.0),
    )

    assert rejected
    assert 2100.0 in evaluated_temperatures
    assert result.evaporated_mol["Mg"] > 0.0
    assert "Mg" not in pressure_model.engine_omitted_channels
    assert pressure_model.engine_available_channels == {"Fe", "Mg", "O2"}


def test_knudsen_shared_oxygen_predicate_kills_either_dropped_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    monkeypatch.setattr(
        residue,
        "_has_oxygen_channel",
        lambda species: residue._OXYGEN_CHANNELS.issubset(set(species)),
    )
    _result, pressure_model = _run_knudsen_oxygen_channel_omission(
        ((0.1, 2000.0), (0.2, 2100.0))
    )

    try:
        assert not pressure_model._residue_omission_trajectory.truncated
    except AssertionError:
        pass
    else:
        pytest.fail("the either-channel-dropped mutation survived the shared-path invariant")


def test_knudsen_score_refuses_oxygen_truncation_with_trajectory_reason(
    extent_point, monkeypatch: pytest.MonkeyPatch
) -> None:
    import simulator.battery.residue as residue
    from simulator.battery.score import ScoreContext, _knudsen_residue_prediction

    reference, experiment, rows = extent_point
    monkeypatch.setattr(
        residue,
        "predict_knudsen_residue_composition",
        lambda *_args, **_kwargs: {
            "composition_wt_pct": {"FeO": 50.0},
            "notices": (),
            "engine_omitted_channels_by_parent": {},
            "trajectory_truncation": {
                "reason": "residue_trajectory_truncated_oxygen_channels_missing",
                "step": 3,
            },
        },
    )
    context = ScoreContext(
        {},
        {experiment.experiment_id: experiment},
        {row.observation_id: row for row in (*rows, reference)},
    )

    prediction = _knudsen_residue_prediction(context, reference, Engine.OPENIMCC)

    assert prediction.value is None
    assert prediction.refusal_detail["reason"] == (
        "residue_trajectory_truncated_oxygen_channels_missing"
    )
    assert "step 3" in prediction.refusal_detail["detail"]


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
    def must_not_resolve(*args):
        raise AssertionError("printed condition must bypass selector")
    monkeypatch.setattr(source_oxygen, "resolve_source_oxygen", must_not_resolve)
    result = predict_knudsen_residue_composition("internal-analytical", reference, experiment, rows)
    assert {r["source"] for r in result["oxygen_sources"]} == {"source_printed"}
    assert not any("SC-360" in n.reason for n in result["notices"])


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_cell_ratio_precedes_flagged_closure(extent_point, monkeypatch):
    from simulator.battery import source_oxygen
    from simulator.battery.records import Derivation
    reference, experiment, rows = extent_point
    oxygen = replace(reference, value=Value.point_of("0.00001"),
                     derivation=Derivation("source_oxygen_condition; cell-metal activity as assumed by the source", (), (), "Pa"))
    monkeypatch.setattr(source_oxygen, "resolve_source_oxygen",
                        lambda *a: source_oxygen.SourceOxygenCondition(oxygen, frozenset({"cell-ratio"})))
    result = predict_knudsen_residue_composition("internal-analytical", reference, experiment, rows)
    assert {r["source"] for r in result["oxygen_sources"]} == {"cell_material_gas_ratio"}
    assert not any("SC-360" in n.reason for n in result["notices"])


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
    channels = tuple(channels) + tuple(extra_channels)
    pressure_model = _make_residue_pressure_model(
        "internal-analytical", channels, pack, temperature_K=temperature_K, total_pressure_Pa=0,
        engine_metadata={}, engine_flags=set(), missing_channels_reason="residue_pressure_channels_missing",
        caller="Knudsen regression",
    )
    return inventory, channels, pressure_model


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


@pytest.mark.parametrize("scenario", (
    "solved_pressure", "opening_state", "intermediate", "last_state", "zero_oxygen",
))
def test_knudsen_commits_internal_omissions_at_the_used_pressure(
    monkeypatch, scenario
):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery

    monkeypatch.setattr(binary_pot_battery, "_new_internal_analytical_core", lambda: object())

    # Neutral oxide vapours leave no oxygen supplier at the zero boundary.
    fe, mg_gas = ("FeO", "MgO") if scenario == "zero_oxygen" else ("Fe", "Mg")

    def analytical_response(**kwargs):
        logp = float(kwargs["fO2_log"])
        inventory = kwargs["composition_mol"]
        if scenario == "solved_pressure":
            fe_pressure = 8.0e-21 * 10.0 ** (-0.5 * logp)
            omitted = fe_pressure <= 1.0e-15
            pressures = {} if omitted else {"Fe": fe_pressure}
        else:
            mg = inventory.get("MgO", 0.0)
            if scenario == "intermediate":
                omitted = 0.97 < mg < 0.99
            elif scenario == "last_state":
                omitted = mg < 0.97
            else:
                omitted = mg >= 0.99
            pressures = {mg_gas: 1.0e-4}
            if not omitted:
                pressures[fe] = 1.0e-8
        diagnostics = {}
        if omitted:
            omitted_species = fe
            omitted_pressure = (
                fe_pressure if scenario == "solved_pressure" else 1.0e-30
            )
            diagnostics = {
                "vapor_pressure_diagnostic": {
                    "below_reporting_threshold_omissions": {
                        omitted_species: {
                            "species": omitted_species,
                            "reporting_threshold_Pa": 1.0e-15,
                            "computed_pressure_Pa": omitted_pressure,
                            "field": "vapor_pressure_Pa",
                            "pressure_rail": "metal",
                        }
                    }
                }
            }
        return SimpleNamespace(
            vapor_pressures_Pa=pressures,
            diagnostics=diagnostics,
        )

    monkeypatch.setattr(
        binary_pot_battery,
        "internal_analytical_residue_vapor_pressure",
        analytical_response,
    )
    channels = (
        ResidueChannel(fe, fe, "FeO", 1.0, "fixture"),
        *((ResidueChannel(mg_gas, mg_gas, "MgO", 1.0, "fixture"),)
          if scenario != "solved_pressure" else ()),
        ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    gas_channels = (
        [("Fe", ("FeO", 1.0, 0.5)), ("O2", (None, 1.0, -1.0))]
        if scenario == "solved_pressure"
        else [
            (fe, ("FeO", 1.0, 0.0 if fe == "FeO" else 0.5)),
            (mg_gas, ("MgO", 1.0, 0.0 if mg_gas == "MgO" else 0.5)),
            ("O2", (None, 1.0, -1.0)),
        ]
    )
    trajectory = residue._ResidueOmissionTrajectory()
    callback = _MAKE_RESIDUE_PRESSURE_MODEL(
        "internal-analytical",
        gas_channels,
        None,
        temperature_K=2000.0,
        total_pressure_Pa=0.0,
        engine_metadata={},
        engine_flags=set(),
        missing_channels_reason="residue_pressure_channels_missing",
        caller="Knudsen accepted-boundary fixture",
        omission_trajectory=trajectory,
        defer_omission_commit=True,
    )

    def pressure_model(inventory, logp, _temperature):
        pressures = callback(inventory, logp)
        accepted_callback = getattr(callback, "_on_accepted_evaluation", None)
        if callable(accepted_callback):
            pressure_model._on_accepted_evaluation = accepted_callback
        return pressures

    pressure_model._residue_omission_trajectory = trajectory
    inventory = (
        {"FeO": 1.0}
        if scenario == "solved_pressure"
        else {"FeO": 1.0, "MgO": 1.0}
    )
    if scenario == "intermediate":
        import scipy.integrate

        solve = scipy.integrate.solve_ivp

        def two_steps(*args, **kwargs):
            # Force an accepted boundary halfway through the measured extent.
            return solve(*args, first_step=0.005, max_step=0.005, **kwargs)

        monkeypatch.setattr(scipy.integrate, "solve_ivp", two_steps)

    source_logp = None if scenario in {"solved_pressure", "zero_oxygen"} else -10.0
    result = integrate_knudsen_residue_inventory(
        inventory,
        channels,
        pressure_model,
        temperature_path=((0.01, 2000.0),),
        measured_mass_loss_fraction=0.01,
        near_saturated=True,
        source_fO2_log_by_interval=(source_logp,),
    )

    notices = callback.below_threshold_omission_notices
    if scenario == "solved_pressure":
        assert min(result.pO2_bar_by_step) < 1.0e-10
        assert notices == []
    else:
        assert result.pO2_bar_by_step
        expected = 0.0 if scenario == "zero_oxygen" else 1.0e-10
        assert all(value == pytest.approx(expected) for value in result.pO2_bar_by_step)
        assert len(notices) == 1
        assert f"{fe} pressure omitted below reporting threshold" in notices[0].reason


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


def test_real_analytical_closure_and_extent_preserve_exponent_contract_refusal():
    from simulator.battery.residue import _channel_terms, _residue_oxygen_balance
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
    (1748.15, 0.0146, {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95}),
    (1749.15, 0.0117, {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93}),
))
def test_real_markova_first_interval_zeroes_omitted_al_and_keeps_exponent_refusal(temperature_K, extent, wt):
    """Al is no longer a missing channel. The iron pressure-law refusal remains."""
    from simulator.accounting.formulas import parse_formula
    from simulator.battery.residue import _channel_terms, _residue_oxygen_balance
    inventory = {s: w / 100 / float(parse_formula(s).molar_mass_kg_per_mol()) for s, w in wt.items()}
    inventory, gas_channels, pressure = _real_analytical_cmas_pressure(temperature_K, inventory)
    channels = tuple(ResidueChannel(s, s, parent, 1.0, "printed Markova first interval")
                     for s, (parent, _, _) in gas_channels)
    with pytest.raises(ResidueInventoryRefusal) as root:
        _residue_oxygen_balance(_channel_terms(channels), inventory,
                                lambda p: pressure(inventory, p), temperature_K)
    assert root.value.reason == "residue_pressure_law_exponent_mismatch"
    assert root.value.detail.startswith(
        "pressure law exponent mismatch for 'Fe': declared -0.5, observed "
    )
    al_notices = [
        notice for notice in pressure.below_threshold_omission_notices
        if notice.reason.startswith("Al ")
    ]
    assert len(al_notices) == 1
    assert "below_reporting_threshold_omissions" in al_notices[0].reason
    with pytest.raises(ResidueInventoryRefusal) as result:
        integrate_knudsen_residue_inventory(
            inventory, channels, lambda n, p, t: pressure(n, p),
            temperature_path=((extent, temperature_K),), measured_mass_loss_fraction=extent,
            near_saturated=True, source_fO2_log_by_interval=(None,),
        )
    assert result.value.reason == root.value.reason
    assert result.value.detail == root.value.detail


@pytest.mark.parametrize("temperature_K,wt", (
    (1748.15, {"SiO2": 44.02, "Al2O3": 4.56, "FeO": 8.04, "MgO": 36.44, "CaO": 6.95}),
    (1749.15, {"SiO2": 52.32, "Al2O3": 19.13, "FeO": 9.37, "MgO": 6.25, "CaO": 12.93}),
))
@pytest.mark.engine_cache_off
def test_markova_bracket_top_callback_zeroes_recorded_al_omission(
    temperature_K,
    wt,
    tmp_path,
    monkeypatch,
):
    """Cold storage and a fresh-process hit retain the below-threshold proof."""
    from simulator.accounting.formulas import parse_formula
    from simulator.battery.enums import NoticeKind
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
    omissions = response.diagnostics["vapor_pressure_diagnostic"]["below_reporting_threshold_omissions"]
    record = omissions["Al"]
    assert "Al" not in response.vapor_pressures_Pa
    assert record["species"] == "Al"
    assert record["computed_pressure_Pa"] <= record["reporting_threshold_Pa"]
    assert predicted["Al"] == 0.0
    translated = pressure.below_threshold_omission_records["Al"]
    assert translated["computed_pressure_Pa"] == record["computed_pressure_Pa"]
    assert translated["reporting_threshold_Pa"] == record["reporting_threshold_Pa"]
    assert translated["field"] == record["field"]
    assert translated["pressure_rail"] == record["pressure_rail"]
    assert translated["provenance"] == (
        "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
    )
    notices = [
        notice for notice in pressure.below_threshold_omission_notices
        if notice.reason.startswith("Al ")
    ]
    assert len(notices) == 1
    notice = notices[0]
    assert notice.kind is NoticeKind.INPUT_OMITTED
    assert f"{record['reporting_threshold_Pa']!r}" in notice.reason
    assert f"{record['computed_pressure_Pa']!r}" in notice.reason
    assert record["field"] in notice.reason
    assert record["pressure_rail"] in notice.reason
    assert "BuiltinVaporPressureProvider.below_reporting_threshold_omissions" in notice.reason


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
    assert "Zr" not in pressure.below_threshold_omission_records
    assert "Al" in pressure.below_threshold_omission_records


def test_analytical_callback_at_2000k_returns_finite_al():
    """Passing real callback: Al is reported, so there is no omission record."""
    inventory, _channels, pressure = _real_analytical_cmas_pressure(2000)
    predicted = pressure(inventory, -10)
    assert "Al" in predicted
    assert math.isfinite(predicted["Al"])
    assert predicted["Al"] > 0.0
    assert pressure.below_threshold_omission_records == {}
    assert pressure.below_threshold_omission_notices == []


@pytest.mark.parametrize("case", ("plain", "rejected", "depletion", "clamp", "truncated", "transient", "successive"))
def test_knudsen_commits_each_accepted_state_once(monkeypatch, case):
    import scipy.integrate
    import simulator.battery.residue as residue

    solve = scipy.integrate.solve_ivp
    accepted, evaluated, committed, events = [], [], [], []
    columns = []
    omitted_at = {}
    solving = False
    trajectory = residue._ResidueOmissionTrajectory()
    initial = {"FeO": 0.001 if case in {"depletion", "clamp"} else 1.0, "MgO": 1.0}
    gases = [("Fe", "FeO"), ("Mg", "MgO"), ("O2", None)]
    if case == "successive":
        initial["CaO"] = 1.0
        gases.append(("Ca", "CaO"))
    target = 1.0e-10 if case in {"transient", "truncated", "successive"} else 0.1

    def record_solution(fun, interval, start, **kwargs):
        nonlocal solving
        solving = True
        try:
            if case == "rejected":
                trial = list(start)
                trial[1] = 0.25
                fun(interval[1], trial)
            if case == "successive":
                # Four equal steps leave room for two separate channel losses.
                kwargs.update(first_step=target / 4, max_step=target / 4)
            if case in {"truncated", "transient"}:
                # Two accepted steps put the transient loss at the midpoint.
                kwargs.update(first_step=target / 2, max_step=target / 2)
            solution = solve(fun, interval, start, **kwargs)
        finally:
            solving = False
        if case == "clamp" and solution.status == 1:
            # Force a positive interpolation residual before the driver clamps FeO.
            solution.y[0, -1] = math.ulp(0.0)
        # A restart supersedes only the uncommitted suffix of a prior solve.
        while accepted and accepted[-1][0] > interval[0]:
            accepted.pop()
            columns.pop()
        for extent, column in zip(solution.t, solution.y.T):
            state = (extent, tuple(column))
            if columns and state == columns[-1]:
                continue
            active = {k: v for k, v in zip(initial, column) if v > 0}
            columns.append(state)
            accepted.append((extent, active))
        if case == "successive":
            if not omitted_at:
                omitted_at["Mg"] = accepted[1]
            elif "Fe" not in omitted_at:
                omitted_at["Fe"] = accepted[2]
        if solution.status == 1:
            events.append(accepted[-1][1])
        return solution

    monkeypatch.setattr(scipy.integrate, "solve_ivp", record_solution)
    notices = []
    pending = []
    clamp_calls = []

    def pressure(inventory, logp, temperature):
        if not solving:
            evaluated.append(dict(inventory))
        values = {"Fe": 1.0, "Mg": 1.0, "O2": 0.0}
        if case == "clamp" and events and "FeO" not in inventory:
            clamp_calls.append(dict(inventory))
            assert len(clamp_calls) == 1, "retried the already missing clamped state"
            return {}
        if case == "successive":
            values["Ca"] = 1.0
            for species, (_, boundary) in omitted_at.items():
                if inventory == boundary:
                    values.pop(species)
        if case == "transient" and 0.99999999985 < inventory["MgO"] < 0.99999999995:
            values.pop("Mg")
        if case == "truncated" and inventory["MgO"] < 1.0:
            return {}
        # Only the interpolated endpoint carries the fixture notice. The
        # clamped restart can have the same positive parents but a new state.
        if case == "depletion" and not solving and inventory in events and not notices:
            values["Mg"] = 0.0
            pending.append(dict(inventory))
        return values

    def commit(logp, inventory):
        committed.append(dict(inventory))
        if inventory in pending:
            pending.remove(inventory)
            notices.append("Mg below threshold at depletion")

    pressure._on_accepted_evaluation = commit
    pressure._residue_omission_trajectory = trajectory
    if case in {"transient", "truncated", "clamp", "successive"}:
        pressure.engine = "openimcc"
        pressure.engine_available_channels = {s for s, _ in gases}
        pressure.engine_omitted_channels = trajectory.omitted_channels
        pressure.engine_omitted_first_by_channel = trajectory.first_by_channel
        pressure.engine_omission_notices = trajectory.omission_notices

    def run():
        return integrate_knudsen_residue_inventory(
            initial,
            tuple(ResidueChannel(s, s, p, 1.0, "fixture")
                  for s, p in gases),
            pressure, temperature_path=((target, 2000.0),),
            measured_mass_loss_fraction=target, near_saturated=True,
            source_fO2_log_by_interval=(-10.0,),
        )

    result = run()
    if case == "depletion":
        assert len(events) == 1
        assert notices == ["Mg below threshold at depletion"]
    if case == "clamp":
        assert trajectory.truncated
        assert len(clamp_calls) == 1
        assert trajectory.first_by_channel["Mg"]["extent"] == accepted[-1][0]
        assert committed[-1] == clamp_calls[0]
        assert "FeO" in committed[-2] and "FeO" not in committed[-1]
        return
    if case == "successive":
        assert set(omitted_at) == {"Fe", "Mg"}
        for species, (extent, inventory) in omitted_at.items():
            assert trajectory.first_by_channel[species]["extent"] == extent
            assert result.residue_mol[species + "O"] == inventory[species + "O"]
        assert result.residue_mol["CaO"] < omitted_at["Fe"][1]["CaO"]
    if case == "transient":
        assert trajectory.first_by_channel["Mg"]["extent"] == accepted[1][0]
        assert not trajectory.truncated
        assert result.residue_mol["MgO"] == accepted[1][1]["MgO"]
        assert result.evaporated_mol["Mg"] == columns[1][1][-2]
        assert result.residue_mol["FeO"] < accepted[1][1]["FeO"]
    if case == "truncated":
        assert trajectory.truncated
        assert run().residue_mol == result.residue_mol == accepted[1][1]
        accepted = accepted[:2]
    assert evaluated == committed == [inventory for _, inventory in accepted]
    assert len(result.pO2_bar_by_step) == len(accepted)


def test_knudsen_keeps_two_accepted_steps_before_third_step_omission(monkeypatch):
    import scipy.integrate
    import simulator.battery.residue as residue

    solve = scipy.integrate.solve_ivp
    prefix, openings, commits = [], [], []

    def track_solver(fun, interval, start, **kwargs):
        openings.append((interval[0], tuple(start)))
        if len(openings) == 1:
            def observe(extent, amounts):
                prefix.append((extent, tuple(amounts)))
                return 1.0

            kwargs["events"].append(observe)
            kwargs.update(first_step=0.01, max_step=0.01)
        return solve(fun, interval, start, **kwargs)

    monkeypatch.setattr(scipy.integrate, "solve_ivp", track_solver)
    trajectory = residue._ResidueOmissionTrajectory()

    def pressure(inventory, logp, temperature):
        values = {"Fe": 1.0, "O2": 0.0}
        # The third step crosses the availability boundary immediately
        # after the first two accepted steps (plus the opening).
        if len(prefix) < 3 or inventory["MgO"] >= prefix[2][1][1]:
            values["Mg"] = 1.0
        return values

    pressure.engine = "openimcc"
    pressure.engine_available_channels = {"Fe", "Mg", "O2"}
    pressure.engine_omitted_channels = trajectory.omitted_channels
    pressure.engine_omitted_first_by_channel = trajectory.first_by_channel
    pressure._residue_omission_trajectory = trajectory
    pressure._on_accepted_evaluation = lambda p, n: commits.append(tuple(n.values()))
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        (*_channels("Fe"), ResidueChannel("Mg", "Mg", "MgO", 1.0, "fixture")),
        pressure, temperature_path=((0.1, 2000.0),),
        measured_mass_loss_fraction=0.1, near_saturated=True,
        source_fO2_log_by_interval=(-10.0,),
    )
    assert len(prefix) == 3
    assert openings[1] == prefix[-1]
    assert commits[:3] == [column[:2] for _, column in prefix]
    assert all(commits.count(column[:2]) == 1 for _, column in prefix)
    boundary = trajectory.first_by_channel["Mg"]["extent"]
    assert prefix[-1][0] < boundary <= prefix[-1][0] + 1.0e-10
    assert result.residue_mol["FeO"] < prefix[-1][1][0]


def test_knudsen_oxygen_continues_after_last_metal_omission():
    import simulator.battery.residue as residue

    trajectory = residue._ResidueOmissionTrajectory()

    def pressure(inventory, logp, temperature):
        return {"Fe": 1.0, "O2": 0.0} if temperature == 2000.0 else {"O2": 1.0}

    pressure.engine = "openimcc"
    pressure.engine_available_channels = {"Fe", "O2"}
    pressure.engine_omitted_channels = trajectory.omitted_channels
    pressure.engine_omitted_first_by_channel = trajectory.first_by_channel
    pressure._residue_omission_trajectory = trajectory
    result = integrate_knudsen_residue_inventory(
        {"FeO": 1.0}, _channels("Fe"), pressure,
        temperature_path=((0.1, 2000.0), (0.2, 2100.0)),
        measured_mass_loss_fraction=0.2, near_saturated=True,
        source_fO2_log_by_interval=(-10.0, -10.0),
    )
    assert trajectory.first_by_channel["Fe"]["step"] == 2
    assert not trajectory.truncated
    assert result.evaporated_mol["O2"] > 0.0
    assert 0.0 < result.retained_oxygen_atoms_mol < 1.0
