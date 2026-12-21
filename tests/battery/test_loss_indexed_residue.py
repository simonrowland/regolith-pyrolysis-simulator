"""Loss-indexed residue: vacuum free evaporation, isothermal anchors, Po_Torr.

The Knudsen multi-temperature path stays the temperature-keyed owner.
A single temperature uses each row's own sibling loss. Mutations patch
the production function and must fail that contract.
"""

from __future__ import annotations

import math
import sys
from collections import Counter
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from simulator.battery.enums import (
    AdmissionStatus,
    AmountBasis,
    Engine,
    EvidenceClass,
    ExperimentKind,
    MethodToken,
    Phase,
    Quantity,
    Rail,
    UncertaintyKind,
)
from simulator.battery.identity import Identity
from simulator.battery.migrate import (
    Migrator,
    PA_PER_TORR,
    _convert_printed_amount,
)
from simulator.battery.records import (
    Admission,
    Composition,
    Evidence,
    Experiment,
    FlowRegime,
    Located,
    Locator,
    Observation,
    PressureEnvironment,
    Sample,
    Species,
    State,
    Uncertainty,
    Value,
    nominal_pressure_pa,
)
from simulator.battery.residue import (
    ResidueChannel,
    ResidueInventoryRefusal,
    _anchor_candidates,
    _extent_from_temperature_map,
    _isothermal_loss_extent,
    _select_loss_indexed_extent,
    integrate_knudsen_residue_inventory,
    loss_indexed_residue_decision,
    predict_knudsen_residue_composition,
)
from simulator.battery.score import ScoreContext, score_store
from tests.battery.test_residue_series_plumbing import _migrate_document

ROOT = Path(__file__).resolve().parents[2]
_LOCATOR = {"page": 3, "published_page": 1108, "table": "1", "figure": "1"}


def _locator() -> Locator:
    return Locator(table="1", published_page=1108, figure="1")


def _composition() -> Composition:
    return Composition(
        "synthetic",
        (("FeO", Decimal("0.5")), ("MgO", Decimal("0.5"))),
        AmountBasis.MOLE_FRACTION,
    )


def _observation(
    observation_id: str,
    quantity: Quantity,
    temperature: str,
    amount: str,
    *,
    evidence: EvidenceClass = EvidenceClass.MEASURED_DIRECT,
    uncertainty: Uncertainty | None = None,
    point_conditions: dict | None = None,
) -> Observation:
    locator = _locator()
    return Observation(
        observation_id,
        "experiment",
        Identity(
            quantity,
            Species("FeO", Phase.L),
            subtype=State.of("oxide_wt_percent"),
            temperature_K=State.of(Decimal(temperature)),
            composition=State.of(_composition()),
        ),
        Value.point_of(amount),
        uncertainty or Uncertainty(UncertaintyKind.NONE),
        Evidence(State.of(evidence)),
        Admission(AdmissionStatus.ADMITTED, "synthetic anchor"),
        (),
        source_id="synthetic",
        locator=locator,
        point_conditions=point_conditions,
    )


def _experiment(method, *, regime: str | None = None):
    locator = _locator()
    return Experiment(
        "experiment",
        ExperimentKind.LITERATURE,
        method,
        Sample(initial_composition=Located(State.of(_composition()), locator)),
        {
            "temperature_K": Located(
                State.unknown("point temperatures are printed per row"), locator
            )
        },
        PressureEnvironment(
            Located(State.unknown("not published"), locator),
            Located(State.unknown("no sweep"), locator),
            FlowRegime(State.unknown("not published")),
        ),
        regime=regime,
    )


def _pressure(pascals: str) -> dict:
    return {
        "total_pressure_Pa": Located(
            State.of(Value.point_of(Decimal(pascals))),
            _locator(),
        )
    }


def _isothermal_rows():
    low = _observation("row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40")
    high = _observation("row-high", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "20")
    loss_low = _observation(
        "row-low::mass_loss_fraction",
        Quantity.MASS_LOSS_FRACTION,
        "2000",
        "0.05",
    )
    loss_high = _observation(
        "row-high::mass_loss_fraction",
        Quantity.MASS_LOSS_FRACTION,
        "2000",
        "0.20",
    )
    return low, high, (low, high, loss_low, loss_high)


def _multi_temperature_rows():
    hot = _observation("hot", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2100", "20")
    cold_loss = _observation(
        "cold-loss", Quantity.MASS_LOSS_FRACTION, "2000", "0.1"
    )
    hot_loss = _observation(
        "hot-loss", Quantity.MASS_LOSS_FRACTION, "2100", "0.2"
    )
    return hot, (hot, cold_loss, hot_loss)


def test_knudsen_method_stays_on_the_orifice_route():
    reference, rows = _multi_temperature_rows()
    experiment = _experiment(State.of(MethodToken.KNUDSEN_EFFUSION))
    decision = loss_indexed_residue_decision(experiment, reference, rows)
    assert decision.route == "knudsen"


def test_vacuum_campaign_uses_its_own_sibling_loss():
    low, high, rows = _isothermal_rows()
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    assert loss_indexed_residue_decision(experiment, low, rows).route == (
        "vacuum_free_evaporation"
    )
    low_extent = _select_loss_indexed_extent(low, rows)
    high_extent = _select_loss_indexed_extent(high, rows)
    assert low_extent.path == [(0.05, 2000.0)]
    assert high_extent.path == [(0.20, 2000.0)]
    assert low_extent.figure_read is False


def test_vacuum_without_a_printed_loss_stays_on_the_time_clock():
    """Nagahara 1996 has residue versus time and no mass-loss sibling."""

    reference = _observation(
        "bead", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "50"
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    decision = loss_indexed_residue_decision(experiment, reference, (reference,))
    assert decision.route == "not_loss_indexed"


@pytest.mark.engine_cache_off
def test_isothermal_loss_series_shares_one_trajectory(monkeypatch):
    import scipy.integrate
    import simulator.battery.residue as residue

    references = tuple(
        _observation(
            f"series-{index}",
            Quantity.RESIDUE_COMPONENT_COMPOSITION,
            "2000",
            "40",
        )
        for index in range(3)
    )
    losses = tuple(
        _observation(
            f"{reference.observation_id}::mass_loss_fraction",
            Quantity.MASS_LOSS_FRACTION,
            "2000",
            fraction,
        )
        for reference, fraction in zip(references, ("0.05", "0.10", "0.20"))
    )
    rows = (*references, *losses)
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    _stub_fe_o2_engine(monkeypatch)

    solver_calls = []
    real_solve_ivp = scipy.integrate.solve_ivp

    def count_solver_calls(*args, **kwargs):
        result = real_solve_ivp(*args, **kwargs)
        solver_calls.append(result.nfev)
        return result

    monkeypatch.setattr(scipy.integrate, "solve_ivp", count_solver_calls)
    integrations = []
    real_integrator = residue.integrate_knudsen_residue_inventory

    def count_integrations(*args, **kwargs):
        integrations.append(float(kwargs["measured_mass_loss_fraction"]))
        return real_integrator(*args, **kwargs)

    monkeypatch.setattr(
        residue, "integrate_knudsen_residue_inventory", count_integrations
    )

    per_row = {
        reference.observation_id: predict_knudsen_residue_composition(
            "internal-analytical",
            reference,
            experiment,
            (reference, loss),
        )
        for reference, loss in zip(references, losses)
    }
    assert len(integrations) == 3
    assert len(solver_calls) == 3
    per_row_solver_work = sum(solver_calls)

    integrations.clear()
    solver_calls.clear()
    trajectory_cache = {}
    shared = {
        reference.observation_id: predict_knudsen_residue_composition(
            "internal-analytical",
            reference,
            experiment,
            rows,
            trajectory_cache=trajectory_cache,
        )
        for reference in references
    }

    assert len(integrations) == 1
    assert len(solver_calls) == 3
    assert sum(solver_calls) < per_row_solver_work
    # Disable sharing while retaining every sibling and the same caller cache.
    with monkeypatch.context() as mutation:
        mutation.setattr(residue, "_isothermal_loss_series_targets", lambda *_: ())
        integrations.clear()
        for reference in references:
            predict_knudsen_residue_composition(
                "internal-analytical", reference, experiment, rows,
                trajectory_cache=trajectory_cache,
            )
        assert len(integrations) == len(references)

    def tight_solver(*args, **kwargs):
        kwargs["rtol"] = 1e-12
        kwargs["atol"] *= 1e-4
        return real_solve_ivp(*args, **kwargs)

    monkeypatch.setattr(scipy.integrate, "solve_ivp", tight_solver)
    for reference in references:
        expected = predict_knudsen_residue_composition(
            "internal-analytical", reference, experiment, rows
        )
        for predictions in (per_row, shared):
            actual = predictions[reference.observation_id]
            for key in ("composition_wt_pct", "final_inventory_mol"):
                assert actual[key] == pytest.approx(expected[key], rel=1e-8, abs=1e-12)
            diagnostic = actual["linear_temperature_diagnostic"]
            assert diagnostic["composition_wt_pct"] == actual["composition_wt_pct"]
            assert all(
                delta == 0 for delta in diagnostic["difference_from_step_hold_wt_pct"].values()
            )


@pytest.mark.engine_cache_off
def test_isothermal_trajectory_is_separate_at_another_pressure(monkeypatch):
    _stub_fe_o2_engine(monkeypatch)
    low, high, rows = _isothermal_rows()
    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    cache = {}
    for pressure in ("0.01", "0.02"):
        environment = replace(experiment.pressure_environment, **_pressure(pressure))
        for reference in (low, high):
            predict_knudsen_residue_composition(
                "internal-analytical", reference,
                replace(experiment, pressure_environment=environment), rows,
                trajectory_cache=cache,
            )
    assert len(cache) == 2


def test_quench_regime_is_not_a_vacuum_campaign():
    low, _high, rows = _isothermal_rows()
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="quench_equilibration",
    )
    assert loss_indexed_residue_decision(experiment, low, rows).route == (
        "not_loss_indexed"
    )


def test_tga_stays_off_the_loss_indexed_route():
    low, _high, rows = _isothermal_rows()
    experiment = _experiment(State.of(MethodToken.TGA), regime="vacuum_chamber_pyrolysis")
    assert loss_indexed_residue_decision(experiment, low, rows).route == (
        "not_loss_indexed"
    )


def test_non_vacuum_printed_total_refuses_gas_film():
    low, _high, rows = _isothermal_rows()
    # 760 torr = 101325 Pa, above the 1 Pa vacuum ceiling.
    pressured = replace(low, point_conditions=_pressure("101325"))
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    decision = loss_indexed_residue_decision(experiment, pressured, rows)
    assert decision.route == "refuse"
    assert decision.reason == "loss_indexed_non_vacuum_gas_film"
    with pytest.raises(ResidueInventoryRefusal) as exc:
        predict_knudsen_residue_composition(
            "internal-analytical", pressured, experiment, rows
        )
    assert exc.value.reason == "loss_indexed_non_vacuum_gas_film"


def test_anchor_free_non_vacuum_stays_on_the_time_clock():
    """A high printed total with no loss sibling is not a gas-film refusal."""

    reference = _observation(
        "bead", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "50"
    )
    pressured = replace(reference, point_conditions=_pressure("101325"))
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    decision = loss_indexed_residue_decision(experiment, pressured, (pressured,))
    assert decision.route == "not_loss_indexed"
    assert decision.reason is None


def test_printed_vacuum_point_is_not_a_gas_film():
    low, _high, rows = _isothermal_rows()
    # 1e-5 torr converted by the production Torr owner is below 1 Pa.
    vacuum_pa, trail = _convert_printed_amount(Decimal("1e-5"), "Torr")
    assert trail == "Torr_to_Pa"
    assert vacuum_pa == Decimal("1e-5") * PA_PER_TORR
    assert vacuum_pa <= 1
    pressured = replace(low, point_conditions=_pressure(str(vacuum_pa)))
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    assert loss_indexed_residue_decision(experiment, pressured, rows).route == (
        "vacuum_free_evaporation"
    )


def test_figure_read_anchor_keeps_its_read_band():
    residue = _observation(
        "fig",
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
        "2000",
        "51.2",
        evidence=EvidenceClass.FIGURE_ONLY,
    )
    loss = _observation(
        "fig::mass_loss_fraction",
        Quantity.MASS_LOSS_FRACTION,
        "2000",
        "0.05",
        evidence=EvidenceClass.FIGURE_ONLY,
        uncertainty=Uncertainty(
            UncertaintyKind.PRINTED,
            verbatim="±0.4 M%",
            value=Decimal("0.004"),
            basis="mass_loss_fraction",
        ),
    )
    extent = _select_loss_indexed_extent(residue, (residue, loss))
    assert extent.figure_read is True
    assert extent.target == pytest.approx(0.05)
    assert extent.anchor_uncertainty["value"] == "0.004"
    assert extent.anchor_uncertainty["basis"] == "mass_loss_fraction"
    assert extent.anchor_uncertainty["verbatim"] == "±0.4 M%"


def test_temperature_keyed_anchor_fails_the_isothermal_series(monkeypatch):
    import simulator.battery.residue as residue

    low, high, rows = _isothermal_rows()
    assert _select_loss_indexed_extent(low, rows).target == pytest.approx(0.05)
    assert _select_loss_indexed_extent(high, rows).target == pytest.approx(0.20)

    def temperature_keyed(reference, pool):
        from simulator.battery.enums import MEASURED_EVIDENCE

        candidates = _anchor_candidates(reference, pool, MEASURED_EVIDENCE)
        return _extent_from_temperature_map(
            reference, pool, candidates, figure_read=False
        )

    monkeypatch.setattr(residue, "_select_loss_indexed_extent", temperature_keyed)
    with pytest.raises(ResidueInventoryRefusal) as exc:
        residue._select_loss_indexed_extent(low, rows)
    assert exc.value.reason == "measured_mass_loss_fraction_ambiguous"
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    with pytest.raises(ResidueInventoryRefusal) as consumer:
        predict_knudsen_residue_composition(
            "internal-analytical", low, experiment, rows
        )
    assert consumer.value.reason == "measured_mass_loss_fraction_ambiguous"


def test_multi_temperature_path_stays_temperature_keyed(monkeypatch):
    import simulator.battery.residue as residue

    hot, rows = _multi_temperature_rows()
    extent = _select_loss_indexed_extent(hot, rows)
    assert extent.path == [(0.1, 2000.0), (0.2, 2100.0)]
    assert extent.figure_read is False

    def isothermal_only(reference, pool):
        from simulator.battery.enums import MEASURED_EVIDENCE

        candidates = _anchor_candidates(reference, pool, MEASURED_EVIDENCE)
        return _isothermal_loss_extent(reference, pool, candidates)

    monkeypatch.setattr(residue, "_select_loss_indexed_extent", isothermal_only)
    mutated = residue._select_loss_indexed_extent(hot, rows)
    assert mutated.path == [(0.2, 2100.0)]
    assert mutated.path != extent.path


def _two_volatile_integrate():
    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "alpha"),
        ResidueChannel("Mg", "Mg", "MgO", 0.2, "alpha"),
        ResidueChannel("O2", "O2", None, 1.0, "oxygen"),
    )
    return integrate_knudsen_residue_inventory(
        {"FeO": 1.0, "MgO": 1.0},
        channels,
        lambda _inventory, _logp, _temperature: {
            "Fe": 1.0, "Mg": 1.0, "O2": 1.0,
        },
        temperature_path=((0.4, 2000.0),),
        measured_mass_loss_fraction=0.4,
        near_saturated=True,
        source_fO2_log_by_interval=(-10.0,),
    )


def test_removing_alpha_weighting_changes_the_composition(monkeypatch):
    weighted = _two_volatile_integrate()
    import simulator.chemistry.langmuir_knudsen as law

    original = law.knudsen_effusion_relative_weight

    def drop_alpha(pressure, molar_mass, coefficient=1.0):
        return original(pressure, molar_mass, 1.0)

    monkeypatch.setattr(law, "knudsen_effusion_relative_weight", drop_alpha)
    unweighted = _two_volatile_integrate()
    assert weighted.residue_mol["FeO"] != pytest.approx(unweighted.residue_mol["FeO"])
    assert weighted.residue_mol["MgO"] != pytest.approx(unweighted.residue_mol["MgO"])


def test_unity_alpha_matches_the_unweighted_rate(monkeypatch):
    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 1.0, "unity"),
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "unity"),
        ResidueChannel("O2", "O2", None, 1.0, "oxygen"),
    )

    def integrate():
        return integrate_knudsen_residue_inventory(
            {"FeO": 1.0, "MgO": 1.0},
            channels,
            lambda _inventory, _logp, _temperature: {
                "Fe": 1.0, "Mg": 1.0, "O2": 1.0,
            },
            temperature_path=((0.25, 2000.0),),
            measured_mass_loss_fraction=0.25,
            near_saturated=True,
            source_fO2_log_by_interval=(-10.0,),
        )

    produced = integrate()
    import simulator.chemistry.langmuir_knudsen as law

    original = law.knudsen_effusion_relative_weight
    monkeypatch.setattr(
        law,
        "knudsen_effusion_relative_weight",
        lambda pressure, molar_mass, coefficient=1.0: original(
            pressure, molar_mass, 1.0
        ),
    )
    assert integrate().residue_mol == produced.residue_mol


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_vacuum_free_evaporation_flags_the_stated_defaults(monkeypatch):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    reference = _observation(
        "row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40"
    )
    loss = _observation(
        "row-low::mass_loss_fraction", Quantity.MASS_LOSS_FRACTION, "2000", "0.2"
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    monkeypatch.setitem(
        sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object())
    )
    monkeypatch.setattr(
        battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *args: ([("Fe", ("FeO", 1, 0.5)), ("O2", (None, 1, -1))], ()),
    )
    monkeypatch.setattr(
        residue,
        "_make_residue_pressure_model",
        lambda *args, **kwargs: (
            lambda _inventory, _logp: {"Fe": 1e-8 * 10 ** (-_logp / 2), "O2": 1e5 * 10**_logp}
        ),
    )
    result = predict_knudsen_residue_composition(
        "internal-analytical", reference, experiment, (reference, loss)
    )
    reasons = [notice.reason for notice in result["notices"]]
    assert any(reason.startswith("melt_well_mixed_assumed") for reason in reasons)
    assert "evaporation_coefficient_default_applied" in reasons
    assert any("thermal_schedule.method absent" in reason for reason in reasons)
    assert not any("near-saturation and molecular effusion" in reason for reason in reasons)
    assert result["escaped_mass_fraction"] == pytest.approx(0.2)
    assert math.isfinite(result["escaped_mass_fraction"])


def _mass_kg(experiment, kilograms: str):
    return replace(
        experiment,
        sample=replace(
            experiment.sample,
            mass_kg=Located(
                State.of(Value.point_of(Decimal(kilograms))),
                _locator(),
            ),
        ),
    )


def _stub_fe_o2_engine(monkeypatch, *, refuse_nao: bool = False):
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    monkeypatch.setitem(
        sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object())
    )
    channels = [("Fe", ("FeO", 1, 0.5)), ("O2", (None, 1, -1))]
    if refuse_nao:
        channels.insert(1, ("NaO", ("Na2O", 2, -0.5)))
    monkeypatch.setattr(
        battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *args, channels=channels: (list(channels), ()),
    )

    def factory(_engine, gas_channels, _gas_pack, **_kwargs):
        names = {str(channel[0]) for channel in gas_channels}

        def pressures(_inventory, logp):
            if refuse_nao and "NaO" in names:
                raise ResidueInventoryRefusal(
                    "residue_pressure_channels_missing", "NaO"
                )
            return {
                "Fe": 1e-8 * 10 ** (-logp / 2),
                "O2": 1e5 * 10 ** logp,
            }

        return pressures

    monkeypatch.setattr(residue, "_make_residue_pressure_model", factory)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_reference_mass_cancels_on_the_loss_indexed_route(monkeypatch):
    """1 mg and 1 g are the same residue. A mass-scaled inventory is not."""

    import simulator.battery.residue as residue

    reference = _observation(
        "row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40"
    )
    loss = _observation(
        "row-low::mass_loss_fraction", Quantity.MASS_LOSS_FRACTION, "2000", "0.2"
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    _stub_fe_o2_engine(monkeypatch)

    def boom(*_args, **_kwargs):
        raise AssertionError("loss-indexed route called a mass or duration reader")

    monkeypatch.setattr("simulator.battery.score._resolved_mass_kg", boom)
    monkeypatch.setattr(residue, "_duration_seconds_with_source", boom)

    def predict(kilograms: str):
        return predict_knudsen_residue_composition(
            "internal-analytical",
            reference,
            _mass_kg(experiment, kilograms),
            (reference, loss),
        )

    light = predict("1e-6")
    heavy = predict("1e-3")
    assert light["composition_wt_pct"] == pytest.approx(
        heavy["composition_wt_pct"], rel=1e-12
    )
    assert light["escaped_mass_fraction"] == pytest.approx(
        heavy["escaped_mass_fraction"], rel=1e-12
    )

    real = residue.integrate_knudsen_residue_inventory
    scale = {"kg": 1e-6}

    def mass_matters(initial, channels, pressure_model, **kwargs):
        mutated = dict(initial)
        mutated["FeO"] = float(mutated["FeO"]) * (scale["kg"] / 1e-6)
        return real(mutated, channels, pressure_model, **kwargs)

    monkeypatch.setattr(residue, "integrate_knudsen_residue_inventory", mass_matters)
    scale["kg"] = 1e-6
    unchanged = predict("1e-6")["composition_wt_pct"]
    scale["kg"] = 1e-3
    changed = predict("1e-3")["composition_wt_pct"]
    assert changed != pytest.approx(unchanged, rel=1e-12)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_unpriced_channel_is_omitted_not_stored_as_zero(monkeypatch):
    import simulator.battery.residue as residue

    reference = _observation(
        "row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40"
    )
    loss = _observation(
        "row-low::mass_loss_fraction", Quantity.MASS_LOSS_FRACTION, "2000", "0.2"
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    _stub_fe_o2_engine(monkeypatch, refuse_nao=True)
    result = predict_knudsen_residue_composition(
        "internal-analytical", reference, experiment, (reference, loss)
    )
    reasons = [notice.reason for notice in result["notices"]]
    assert any(
        reason.startswith("analytical_catalog_channel_omitted: NaO;")
        and "not entered as zero pressure" in reason
        for reason in reasons
    )
    assert result["escaped_mass_fraction"] == pytest.approx(0.2)

    monkeypatch.setattr(
        residue,
        "_without_unpriced_analytical_channels",
        lambda _engine, gas_channels, *_args, **_kwargs: (tuple(gas_channels), ()),
    )
    with pytest.raises(ResidueInventoryRefusal) as refused:
        predict_knudsen_residue_composition(
            "internal-analytical", reference, experiment, (reference, loss)
        )
    assert refused.value.reason == "residue_pressure_channels_missing"


def _series_document(*, po_torr: str | None, half_width: bool, p_sat: bool) -> dict:
    point = {
        "T_C": 2000,
        "mass_loss_pct": 5,
        "SiO2_wt_pct": "51.2",
        "locator": _LOCATOR,
    }
    if po_torr is not None:
        point["Po_Torr"] = po_torr
    values = {
        "quantity": "residue_composition_vs_time",
        "method_class": "figure_only" if half_width else "measured_direct",
        "series": [point],
    }
    if half_width:
        values["admission_status"] = "figure_only"
        values["mass_loss_read_half_width_pct"] = 1.5
    observations = [
        {
            "observation_id": "residue_series",
            "type": "composition_series",
            "locator": _LOCATOR,
            "phase": "l",
            "units": "wt%",
            "values": values,
        }
    ]
    if p_sat:
        observations.append(
            {
                "observation_id": "saturation",
                "type": "psat_series",
                "locator": _LOCATOR,
                "phase": "g",
                "units": "Torr",
                "values": {
                    "quantity": "p_sat",
                    "method_class": "measured_direct",
                    "series": [
                        {"T_C": 2000, "Po_Torr": "1.0", "locator": _LOCATOR}
                    ],
                },
            }
        )
    return {
        "source_id": "loss-indexed-row-promotion",
        "source": {
            "citation": "synthetic row promotion",
            "doi": "10.0000/loss-indexed-row-promotion",
        },
        "species": {"SiO2": {"observations": observations}},
    }


def test_po_torr_promotes_to_total_pressure_pa(tmp_path):
    result = _migrate_document(
        tmp_path, _series_document(po_torr="1.0e-05", half_width=False, p_sat=True)
    )
    expected, trail = _convert_printed_amount(Decimal("1e-5"), "Torr")
    assert trail == "Torr_to_Pa"
    residue_rows = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]
    assert residue_rows
    for row in residue_rows:
        assert nominal_pressure_pa(row.point_conditions["total_pressure_Pa"]) == expected
    saturation_rows = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.P_SAT
    ]
    assert saturation_rows
    for row in saturation_rows:
        located = (row.point_conditions or {}).get("total_pressure_Pa")
        assert located is None or nominal_pressure_pa(located) != expected


def _residue_rows(result):
    return [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.RESIDUE_COMPONENT_COMPOSITION
    ]


def test_model_classed_po_torr_is_not_a_printed_total(tmp_path):
    """Field class decides the promotion. Reclassing the column restores it.

    The document is not Hashimoto. A source-id special case would still
    promote this row while it is classed model, or would still refuse it
    after the class is measured.
    """

    blocked = _series_document(po_torr="7.5e-5", half_width=False, p_sat=False)
    blocked["source_id"] = "printed-total-field-class"
    blocked["species"]["SiO2"]["observations"][0]["field_classes"] = {
        "Po_Torr": "model",
    }
    hidden = _migrate_document(tmp_path / "blocked", blocked)
    assert _residue_rows(hidden)
    for row in _residue_rows(hidden):
        assert "total_pressure_Pa" not in (row.point_conditions or {})

    released = _series_document(po_torr="7.5e-5", half_width=False, p_sat=False)
    released["source_id"] = "printed-total-field-class"
    released["species"]["SiO2"]["observations"][0]["field_classes"] = {
        "Po_Torr": "measured",
    }
    shown = _migrate_document(tmp_path / "released", released)
    expected, trail = _convert_printed_amount(Decimal("7.5e-5"), "Torr")
    assert trail == "Torr_to_Pa"
    assert _residue_rows(shown)
    for row in _residue_rows(shown):
        assert nominal_pressure_pa(row.point_conditions["total_pressure_Pa"]) == expected


def _table5_rate_rows(result):
    return [
        row
        for row in result.observations.values()
        if "table5_initial_vaporization_rate_F" in row.observation_id
        and "::T=" in row.observation_id
    ]


def _migrate_extract(path: Path):
    migrator = Migrator(ROOT)
    migrator._migrate_extract(path)
    migrator.finalize()
    return migrator.result


def test_hashimoto_table5_model_po_is_not_the_row_total(tmp_path):
    """Table 5 Po_Torr is a model partial pressure, not the printed total.

    Reclassing that column to measured, and leaving the Hashimoto source
    id in place, stores the converted Po. The owner reads the field class.
    """

    extract = ROOT / "data" / "literature" / "extracts" / "kems-015-hashimoto-1983.yaml"
    original = _migrate_extract(extract)
    rate_rows = _table5_rate_rows(original)
    assert rate_rows
    for row in rate_rows:
        assert "total_pressure_Pa" not in (row.point_conditions or {}), row.observation_id

    mutated = tmp_path / "kems-015-hashimoto-1983.yaml"
    text = extract.read_text(encoding="utf-8")
    assert "Po_Torr: model" in text
    mutated.write_text(text.replace("Po_Torr: model", "Po_Torr: measured"), encoding="utf-8")
    promoted = _migrate_extract(mutated)
    promoted_rows = _table5_rate_rows(promoted)
    assert len(promoted_rows) == len(rate_rows)
    po_values = (
        Decimal("7.5e-5"),
        Decimal("3.0e-4"),
        Decimal("8.6e-4"),
        Decimal("1.9e-3"),
        Decimal("0.0003"),
        Decimal("0.00086"),
        Decimal("0.0019"),
    )
    po_pascals = {
        _convert_printed_amount(value, "Torr")[0] for value in po_values
    }
    assert po_pascals
    for row in promoted_rows:
        located = (row.point_conditions or {}).get("total_pressure_Pa")
        assert located is not None, row.observation_id
        assert nominal_pressure_pa(located) in po_pascals


def test_omission_and_engine_caveat_leave_the_clean_tier():
    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import Notice
    from simulator.battery.score import (
        FLAGGED_STRATUM_ENGINE_MODEL_CAVEAT,
        FLAGGED_STRATUM_INPUT_OMITTED,
        flagged_strata,
    )

    omitted = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason=(
            "unsupported_component_omitted: P2O5=0.210505 wt%; total=0.210505 wt%"
        ),
        origin="openimcc residue composition",
    )
    ferric = Notice(
        kind=NoticeKind.ENGINE_MODEL_CAVEAT,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason=(
            "ferric oxygen release 0.558 wt% counted inside the printed loss; "
            "scored FeO is FeOt (total iron as FeO)"
        ),
        origin="openimcc residue composition",
    )
    assert flagged_strata((omitted,)) == (FLAGGED_STRATUM_INPUT_OMITTED,)
    assert flagged_strata((ferric,)) == (FLAGGED_STRATUM_ENGINE_MODEL_CAVEAT,)


def test_generic_omission_and_caveat_reasons_stay_clean():
    """A kind-wide map of these notice kinds fails this test.

    d-492 keeps the kind as the kind. Only the residue omission reason
    and the ferric-release sentence leave the clean tier. Mapping every
    INPUT_OMITTED and every ENGINE_MODEL_CAVEAT flags the rows below.
    """

    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import Notice
    from simulator.battery.score import flagged_strata

    omitted = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="input_composition_from_analysed_melt: excluded=none",
        origin="test",
    )
    caveat = Notice(
        kind=NoticeKind.ENGINE_MODEL_CAVEAT,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="melt_well_mixed_assumed: the integrator treats the melt as uniform",
        origin="test",
    )
    confidence = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.P_PARTIAL,),
        reason="uncertainty_confidence_level_assumed_1sigma",
        origin="test",
    )
    assert flagged_strata((omitted,)) == ()
    assert flagged_strata((caveat,)) == ()
    assert flagged_strata((confidence,)) == ()
    assert flagged_strata((omitted, caveat, confidence)) == ()


def test_openimcc_pack_refusal_stays_on_the_row(monkeypatch):
    """A core-pack input refusal is the row's typed reason, not a store crash."""

    from simulator.battery.residue import (
        IsolatedOpenImccWorkerError,
        ResidueInventoryRefusal,
        _make_residue_pressure_model,
    )

    def boom(*_args, **_kwargs):
        raise IsolatedOpenImccWorkerError(
            "ImccSPComponentRequiresExtensionError",
            "P2O5 belong to the S/P EXT component class",
        )

    monkeypatch.setattr(
        "simulator.battery.residue._cached_isolated_openimcc_state",
        boom,
    )
    model = _make_residue_pressure_model(
        "openimcc",
        (("Fe", ("FeO", 1.0, 0.0)),),
        object(),
        temperature_K=2000.0,
        total_pressure_Pa=0.1,
        engine_metadata={},
        engine_flags=set(),
        missing_channels_reason="residue_pressure_channels_missing",
        caller="loss-indexed free evaporation",
    )
    with pytest.raises(ResidueInventoryRefusal) as caught:
        model({"FeO": 1.0}, -10.0)
    assert caught.value.reason == "imcc_sp_extension_required"


def _openimcc_pressure_model(monkeypatch, flags: set[str]):
    """Real pressure model, with the worker and the gas law replaced."""

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    seen: list[dict[str, float]] = []

    def fake_state(composition, _temperature_K, **_kwargs):
        copied = {str(name): float(amount) for name, amount in composition.items()}
        seen.append(copied)
        refused_names = sorted(
            name
            for name in ("P2O5", "S")
            if name in copied and float(copied[name]) != 0.0
        )
        if refused_names:
            raise residue.IsolatedOpenImccWorkerError(
                "ImccSPComponentRequiresExtensionError",
                ", ".join(refused_names)
                + " belong to the S/P EXT component class",
            )
        if float(copied.get("Fe2O3", 0.0) or 0.0) != 0.0:
            raise residue.IsolatedOpenImccWorkerError(
                "ImccFerricInputUnsupportedError",
                "Fe2O3 input is unsupported",
            )
        return SimpleNamespace(
            flags=(),
            extrapolated=False,
            pack_model_id="m",
            pack_version="v",
            pack_digest="d",
            openimcc_version="o",
            parent_oxide_activities={str(name): 0.2 for name in composition},
            parent_oxides=tuple(str(name) for name in composition),
        )

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", fake_state)
    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        lambda activities, *_args, **_kwargs: {
            str(name): 1e-6 for name in activities
        },
    )
    model = residue._make_residue_pressure_model(
        "openimcc",
        (("Si", ("SiO2", 1.0, -0.5)), ("O2", (None, 0.0, 1.0))),
        object(),
        temperature_K=1800.0,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="omission owner",
    )
    return seen, model


def test_an_accepted_component_is_not_omitted(monkeypatch):
    """A component the pinned engine accepts stays in the call.

    A species list would still drop P2O5. The owner omits only a name
    the engine's refusal lists.
    """

    import simulator.battery.residue as residue

    seen: list[dict[str, float]] = []

    def accepting(composition, _temperature_K, **_kwargs):
        copied = {str(name): float(amount) for name, amount in composition.items()}
        seen.append(copied)
        return SimpleNamespace(
            flags=(),
            extrapolated=False,
            pack_model_id="m",
            pack_version="v",
            pack_digest="d",
            openimcc_version="o",
            parent_oxide_activities={str(name): 0.2 for name in composition},
            parent_oxides=tuple(str(name) for name in composition),
        )

    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", accepting)
    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        lambda activities, *_args, **_kwargs: {
            str(name): 1e-6 for name in activities
        },
    )
    flags: set[str] = set()
    model = residue._make_residue_pressure_model(
        "openimcc",
        (("Si", ("SiO2", 1.0, -0.5)), ("O2", (None, 0.0, 1.0))),
        object(),
        temperature_K=1800.0,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="omission owner",
    )
    model({"SiO2": 1.0, "P2O5": 0.01}, -10.0)
    assert seen[-1]["P2O5"] == 0.01
    assert not any(
        item.startswith("unsupported_component_omitted") for item in flags
    )


def test_unsupported_component_stays_on_the_analysed_total(monkeypatch):
    """Engine moles are not rescaled. The compared wt% keeps the omitted mass.

    predict_knudsen scores `_compared_residue_wt_pct` of the inventory that
    still holds S and P2O5. Projecting the engine composition instead is a
    different number, and this test fails on that basis.
    """

    import simulator.battery.residue as residue

    sio2_mass = residue._formula_terms("SiO2")[1]
    p2o5_mass = residue._formula_terms("P2O5")[1]
    inventory = {
        "SiO2": 99.79 / sio2_mass,
        "P2O5": 0.21 / p2o5_mass,
    }
    before = dict(inventory)
    flags: set[str] = set()
    seen, model = _openimcc_pressure_model(monkeypatch, flags)
    model(dict(inventory), -10.0)
    assert inventory == before
    assert seen[-1]["SiO2"] == inventory["SiO2"]
    assert "P2O5" not in seen[-1]
    flag = next(
        item for item in flags if item.startswith("unsupported_component_omitted")
    )
    assert flag.startswith("unsupported_component_omitted: P2O5=")
    omitted_wt = float(flag.split("P2O5=")[1].split(" wt%")[0])
    total_wt = float(flag.split("total=")[1].split(" wt%")[0])
    assert omitted_wt == pytest.approx(0.21)
    assert total_wt == pytest.approx(0.21)
    full = residue._compared_residue_wt_pct(inventory)
    supported_only = residue._hashimoto_project_oxide_wt_pct(seen[-1])
    assert full["SiO2"] == pytest.approx(99.79)
    assert full["P2O5"] == pytest.approx(0.21)
    assert supported_only["SiO2"] == pytest.approx(100.0)
    assert full["SiO2"] != pytest.approx(supported_only["SiO2"])
    notices: list = []
    residue._attach_unsupported_component_notices(notices, flags)
    residue._attach_unsupported_component_notices(notices, flags)
    assert len(notices) == 1
    assert notices[0].reason == flag


def test_residue_engine_input_folds_ferric_through_the_owner(monkeypatch):
    """P2O5 stays omitted. Fe2O3 is folded by the melt-rail owner.

    The caller's inventory is not rewritten. Once ferric iron is no longer
    a blocker, MnO is the spectator it already was.
    """

    flags: set[str] = set()
    seen, model = _openimcc_pressure_model(monkeypatch, flags)
    inventory = {
        "SiO2": 1.0,
        "FeO": 0.1,
        "Fe2O3": 0.2,
        "P2O5": 0.01,
        "MnO": 0.01,
    }
    before = dict(inventory)
    model(dict(inventory), -10.0)
    assert inventory == before
    assert seen[-1]["SiO2"] == 1.0
    assert seen[-1]["FeO"] == pytest.approx(0.5)
    assert "Fe2O3" not in seen[-1]
    assert "P2O5" not in seen[-1]
    assert "MnO" not in seen[-1]
    assert any(item.startswith("residue_spectator:") for item in flags)
    assert any(
        item.startswith("unsupported_component_omitted") for item in flags
    )
    notices = tuple(getattr(model, "ferric_fold_notices", ()))
    assert any(row.get("code") == "openimcc_fe2o3_fold" for row in notices)
    assert any(
        row.get("code") == "openimcc_ferric_component_collapsed" for row in notices
    )
    assert any(row.get("message") == "ferric component collapsed until d-072" for row in notices)


def test_bypassing_the_ferric_fold_returns_the_refusal(monkeypatch):
    """A bypass of fold_ferric_to_feot sends raw Fe2O3 and the refusal returns."""

    import simulator.battery.residue as residue
    from simulator.melt_backend import openimcc_bridge

    def passthrough(composition_mol):
        return composition_mol, ()

    monkeypatch.setattr(openimcc_bridge, "fold_ferric_to_feot", passthrough)
    flags: set[str] = set()
    seen, model = _openimcc_pressure_model(monkeypatch, flags)
    inventory = {"SiO2": 1.0, "Fe2O3": 0.2, "P2O5": 0.01, "MnO": 0.01}
    before = dict(inventory)
    with pytest.raises(residue.ResidueInventoryRefusal) as caught:
        model(dict(inventory), -10.0)
    assert inventory == before
    assert caught.value.reason == "imcc_ferric_input_unsupported"
    assert "P2O5" not in seen[-1]
    assert seen[-1]["Fe2O3"] == 0.2
    assert "MnO" in seen[-1]
    assert any(
        item.startswith("unsupported_component_omitted") for item in flags
    )
    assert tuple(getattr(model, "ferric_fold_notices", ())) == ()


def _mass_percent_experiment(components: tuple[tuple[str, str], ...], loss: str):
    reference = _observation(
        "row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40"
    )
    loss_row = _observation(
        "row-low::mass_loss_fraction",
        Quantity.MASS_LOSS_FRACTION,
        "2000",
        loss,
        evidence=EvidenceClass.FIGURE_ONLY,
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    composition = Composition(
        "synthetic",
        tuple((name, Decimal(amount)) for name, amount in components),
        AmountBasis.MASS_PERCENT,
    )
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample,
            initial_composition=Located(State.of(composition), _locator()),
        ),
    )
    return reference, experiment, (reference, loss_row)


def _record_openimcc_integration(monkeypatch, *, refuse_raw_fe2o3: bool = False):
    """Stub the gas law and record the inventory the integrator receives."""

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    seen: list[dict[str, float]] = []
    accepted: list[dict[str, object]] = []
    real = residue.integrate_knudsen_residue_inventory

    def record(initial, channels, pressure_model, **kwargs):
        seen.append({str(name): float(amount) for name, amount in initial.items()})
        accepted.append(
            {
                "measured_mass_loss_fraction": float(
                    kwargs["measured_mass_loss_fraction"]
                ),
                "temperature_path": tuple(
                    (float(loss), float(temperature))
                    for loss, temperature in kwargs["temperature_path"]
                ),
            }
        )
        return real(initial, channels, pressure_model, **kwargs)

    monkeypatch.setattr(residue, "integrate_knudsen_residue_inventory", record)
    monkeypatch.setitem(
        sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object())
    )

    def channels(parent_oxides, datapack, gas_result=None):
        # Si(g) exponent -1 and O2 exponent +1, with pressures that follow
        # them. A Fe-only stub exhausts the small iron inventory and the
        # extent then has no rate. Silica carries the mass loss.
        return ([("Si", ("SiO2", 1.0, -1.0)), ("O2", (None, 0.0, 1.0))], ())

    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices", channels
    )
    if refuse_raw_fe2o3:
        from simulator.melt_backend import openimcc_bridge

        # The channel probe calls the pressure model before integration.
        # Leave that probe out so the recorded inventory is the one the
        # integrator receives, and the ferric refusal comes from that call.
        monkeypatch.setattr(
            residue,
            "_without_unpriced_analytical_channels",
            lambda _engine, gas_channels, *_args, **_kwargs: (tuple(gas_channels), ()),
        )

        def fake_state(composition, _temperature_K, **_kwargs):
            copied = {str(name): float(amount) for name, amount in composition.items()}
            if float(copied.get("Fe2O3", 0.0) or 0.0) != 0.0:
                raise residue.IsolatedOpenImccWorkerError(
                    "ImccFerricInputUnsupportedError",
                    "Fe2O3 input is unsupported",
                )
            return SimpleNamespace(
                flags=(),
                extrapolated=False,
                pack_model_id="m",
                pack_version="v",
                pack_digest="d",
                openimcc_version="o",
                parent_oxide_activities={str(name): 0.2 for name in composition},
                parent_oxides=tuple(str(name) for name in composition),
            )

        monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", fake_state)
        monkeypatch.setattr(
            openimcc_bridge,
            "evaluate_gas",
            lambda activities, *_args, **_kwargs: {
                str(name): 1e-6 for name in activities
            },
        )
    else:
        monkeypatch.setattr(
            residue,
            "_make_residue_pressure_model",
            lambda *_args, **_kwargs: (
                lambda _inventory, logp: {
                    "Si": 1.0e-4 * 10.0 ** (-float(logp)),
                    "O2": 1.0e5 * 10.0 ** float(logp),
                }
            ),
        )
    return seen, accepted


def _owner_folded_moles(components: tuple[tuple[str, str], ...]):
    import simulator.battery.residue as residue
    from simulator.melt_backend.openimcc_bridge import fold_ferric_to_feot

    moles = {
        name: float(amount) / 100.0 / residue._formula_terms(name)[1]
        for name, amount in components
    }
    folded, notices = fold_ferric_to_feot(moles)
    weighed = math.fsum(
        amount * residue._formula_terms(name)[1] for name, amount in moles.items()
    )
    folded_mass = math.fsum(
        float(amount) * residue._formula_terms(str(name))[1]
        for name, amount in folded.items()
    )
    oxygen_fraction = (weighed - folded_mass) / weighed
    return moles, folded, notices, oxygen_fraction


def test_openimcc_inventory_folds_ferric_before_integration(monkeypatch):
    """The integrator receives FeOt. Scored FeO is total iron as FeO.

    Deleting the inventory fold leaves Fe2O3 in the recorded inventory
    and this assertion fails. The engine-input fold does not rewrite it.
    """

    import simulator.battery.residue as residue

    components = (
        ("SiO2", "90.27"),
        ("FeO", "3.93"),
        ("Fe2O3", "5.59"),
        ("P2O5", "0.21"),
    )
    moles, folded, _notices, oxygen_fraction = _owner_folded_moles(components)
    reference, experiment, rows = _mass_percent_experiment(components, "0.2")
    seen, accepted = _record_openimcc_integration(monkeypatch)
    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, rows
    )
    assert "Fe2O3" not in seen[0]
    assert seen[0]["FeO"] == pytest.approx(float(folded["FeO"]))
    assert seen[0]["FeO"] != pytest.approx(moles["FeO"])
    assert seen[0]["P2O5"] == pytest.approx(moles["P2O5"])
    credited = (0.2 - oxygen_fraction) / (1.0 - oxygen_fraction)
    assert credited < 0.2
    assert accepted[0]["measured_mass_loss_fraction"] == pytest.approx(credited)
    assert accepted[0]["temperature_path"][0][0] == pytest.approx(credited)
    assert result["measured_mass_loss_fraction"] == pytest.approx(0.2)
    assert result["temperature_path"][0][0] == pytest.approx(0.2)
    assert "Fe2O3" not in result["initial_inventory_mol"]
    reasons = [notice.reason for notice in result["notices"]]
    assert "ferric folded to FeOt" in reasons
    assert "ferric component collapsed until d-072" in reasons
    assert any(
        "counted inside the printed loss" in reason
        and "scored FeO is FeOt" in reason
        and "inside the figure-read half-width" not in reason
        for reason in reasons
    )
    assert residue._compared_residue_wt_pct(result["initial_inventory_mol"])["FeO"] > (
        3.93
    )


def test_bypassing_the_inventory_fold_leaves_ferric_iron_stuck(monkeypatch):
    """A passthrough of the owner leaves Fe2O3 in the integrated inventory.

    The same bypass sends raw Fe2O3 to the engine, and the ferric refusal
    returns. The production assertion is the inventory, not this refusal.
    """

    from simulator.melt_backend import openimcc_bridge

    def passthrough(composition_mol):
        return composition_mol, ()

    monkeypatch.setattr(openimcc_bridge, "fold_ferric_to_feot", passthrough)
    components = (
        ("SiO2", "90.27"),
        ("FeO", "3.93"),
        ("Fe2O3", "5.59"),
        ("P2O5", "0.21"),
    )
    moles, _folded, _notices, _oxygen = _owner_folded_moles(components)
    reference, experiment, rows = _mass_percent_experiment(components, "0.2")
    seen, _accepted = _record_openimcc_integration(monkeypatch, refuse_raw_fe2o3=True)
    with pytest.raises(ResidueInventoryRefusal) as caught:
        predict_knudsen_residue_composition(
            "openimcc", reference, experiment, rows
        )
    assert caught.value.reason == "imcc_ferric_input_unsupported"
    assert "Fe2O3" in seen[0]
    assert seen[0]["Fe2O3"] == pytest.approx(moles["Fe2O3"])
    assert seen[0]["FeO"] == pytest.approx(moles["FeO"])


def test_ferric_oxygen_beyond_the_printed_loss_is_refused(monkeypatch):
    components = (("SiO2", "50"), ("Fe2O3", "50"))
    reference, experiment, rows = _mass_percent_experiment(components, "0.001")
    seen, _accepted = _record_openimcc_integration(monkeypatch)
    with pytest.raises(ResidueInventoryRefusal) as caught:
        predict_knudsen_residue_composition(
            "openimcc", reference, experiment, rows
        )
    assert caught.value.reason == "measured_mass_loss_fraction_missing_or_invalid"
    assert caught.value.detail == (
        "ferric oxygen release meets or exceeds the printed loss"
    )
    assert seen == []


def test_analytical_inventory_keeps_ferric_iron(monkeypatch):
    """The OpenIMCC inventory fold is not the analytical engine's rule."""

    components = (("SiO2", "90"), ("FeO", "5"), ("Fe2O3", "5"))
    moles, _folded, _notices, _oxygen = _owner_folded_moles(components)
    reference, experiment, rows = _mass_percent_experiment(components, "0.2")
    seen, accepted = _record_openimcc_integration(monkeypatch)
    result = predict_knudsen_residue_composition(
        "internal-analytical", reference, experiment, rows
    )
    assert seen[0]["Fe2O3"] == pytest.approx(moles["Fe2O3"])
    assert seen[0]["FeO"] == pytest.approx(moles["FeO"])
    assert accepted[0]["measured_mass_loss_fraction"] == pytest.approx(0.2)
    assert result["measured_mass_loss_fraction"] == pytest.approx(0.2)
    assert not any(
        "counted inside the printed loss" in notice.reason
        for notice in result["notices"]
    )


def test_markova_scored_charge_has_no_fe2o3_and_the_target_stays(monkeypatch):
    """Table 1 prints Fe2O3. The scored V and VI charges are Table 2 FeO.

    A ferrous inventory is not folded, and the integrator target stays
    the printed loss. Markova's 110 rows are that charge.
    """

    from simulator.melt_backend.openimcc_bridge import fold_ferric_to_feot

    document = yaml.safe_load(
        (ROOT / "data/literature/extracts/kems-026-markova-1984.yaml").read_text()
    )
    experiments = {item["experiment_id"]: item for item in document["experiments"]}
    table1 = next(
        observation["values"]["samples"]
        for species in document["species"].values()
        for observation in species.get("observations") or ()
        if observation.get("observation_id")
        == "markova_1984_table1_initial_sample_compositions"
    )
    ferric_bulks = {
        sample["sample_id"]
        for sample in table1
        if "Fe2O3" in sample["oxides_wt_pct"]
    }
    assert ferric_bulks == {"III", "V", "VI"}
    for sample_id in ("V", "VI"):
        printed = experiments[sample_id]["sample"]["printed_composition"]["state"][
            "value"
        ]
        assert "Fe2O3" not in printed
        assert printed["FeO"] > 0
        moles = {
            str(name): float(weight)
            for name, weight in printed.items()
        }
        folded, notices = fold_ferric_to_feot(moles)
        assert folded is moles
        assert notices == ()
    printed_v = experiments["V"]["sample"]["printed_composition"]["state"]["value"]
    components = tuple(
        (str(name), str(weight)) for name, weight in printed_v.items()
    )
    reference, experiment, rows = _mass_percent_experiment(components, "0.2")
    _seen, accepted = _record_openimcc_integration(monkeypatch)
    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, rows
    )
    assert accepted[0]["measured_mass_loss_fraction"] == pytest.approx(0.2)
    assert result["measured_mass_loss_fraction"] == pytest.approx(0.2)
    assert not any(
        "counted inside the printed loss" in notice.reason
        for notice in result["notices"]
    )


def test_phosphate_with_manganese_holds_the_spectator(monkeypatch):
    flags: set[str] = set()
    seen, model = _openimcc_pressure_model(monkeypatch, flags)
    model({"SiO2": 1.0, "MnO": 0.01, "P2O5": 0.01}, -10.0)
    assert seen[-1] == {"SiO2": 1.0}
    assert any(item.startswith("residue_spectator:") for item in flags)
    assert any(
        item.startswith("unsupported_component_omitted") for item in flags
    )


def test_analytical_channel_parents_keep_what_openimcc_drops():
    """The analytical catalog omission is a different rule. Do not merge them.

    OpenIMCC drops a parent only when the pinned engine refused that
    name. With no refusal it keeps S and P2O5. A refusal that names
    only P2O5 leaves S.
    """

    import simulator.battery.residue as residue

    charge = {"SiO2": 1.0, "P2O5": 0.01, "S": 0.02}
    assert residue._openimcc_channel_parents("openimcc", charge) == (
        "SiO2",
        "P2O5",
        "S",
    )
    assert residue._openimcc_channel_parents(
        "openimcc", charge, frozenset({"P2O5"})
    ) == ("SiO2", "S")
    assert residue._openimcc_channel_parents("internal-analytical", charge) == (
        "SiO2",
        "P2O5",
        "S",
    )
    assert residue._openimcc_channel_parents(
        "internal-analytical", charge, frozenset({"P2O5", "S"})
    ) == ("SiO2", "P2O5", "S")


def test_omission_names_only_what_the_engine_refusal_lists(monkeypatch):
    """S stays when the refusal names only P2O5.

    A species list of both parents would drop S. The docstring names
    the pin and t-2108: this is the pin-bound workaround, not OpenIMCC's
    own rule.
    """

    import simulator.battery.residue as residue

    owner = residue._pinned_openimcc_refused_components.__doc__ or ""
    assert "66ec4a3d" in owner
    assert "t-2108" in owner
    assert "a45e772f" in owner

    seen: list[dict[str, float]] = []

    def name_only_p2o5(composition, _temperature_K, **_kwargs):
        copied = {str(name): float(amount) for name, amount in composition.items()}
        seen.append(copied)
        if float(copied.get("P2O5", 0.0) or 0.0) != 0.0:
            raise residue.IsolatedOpenImccWorkerError(
                "ImccSPComponentRequiresExtensionError",
                "P2O5 belong to the S/P EXT component class",
            )
        return SimpleNamespace(
            flags=(),
            extrapolated=False,
            pack_model_id="m",
            pack_version="v",
            pack_digest="d",
            openimcc_version="o",
            parent_oxide_activities={str(name): 0.2 for name in composition},
            parent_oxides=tuple(str(name) for name in composition),
        )

    from simulator.melt_backend import openimcc_bridge

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", name_only_p2o5)
    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        lambda activities, *_args, **_kwargs: {
            str(name): 1e-6 for name in activities
        },
    )
    flags: set[str] = set()
    model = residue._make_residue_pressure_model(
        "openimcc",
        (("Si", ("SiO2", 1.0, -0.5)), ("O2", (None, 0.0, 1.0))),
        object(),
        temperature_K=1800.0,
        total_pressure_Pa=1e-4,
        engine_metadata={},
        engine_flags=flags,
        missing_channels_reason="residue_pressure_channels_missing",
        caller="omission owner",
    )
    model({"SiO2": 1.0, "S": 0.02, "P2O5": 0.01}, -10.0)
    assert "P2O5" not in seen[-1]
    assert seen[-1]["S"] == 0.02
    flag = next(
        item for item in flags if item.startswith("unsupported_component_omitted")
    )
    assert "P2O5=" in flag
    assert "S=" not in flag


def test_predicted_residue_keeps_the_omitted_mass_in_the_total(monkeypatch):
    """A scored residue wt% still divides by the omitted mass."""

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery as battery

    reference = _observation(
        "row-low", Quantity.RESIDUE_COMPONENT_COMPOSITION, "2000", "40"
    )
    loss = _observation(
        "row-low::mass_loss_fraction", Quantity.MASS_LOSS_FRACTION, "2000", "0.2"
    )
    experiment = _experiment(
        State.unknown("method unprinted"),
        regime="vacuum_chamber_pyrolysis",
    )
    composition = Composition(
        "synthetic",
        (("SiO2", Decimal("99.79")), ("P2O5", Decimal("0.21"))),
        AmountBasis.MASS_PERCENT,
    )
    experiment = replace(
        experiment,
        sample=replace(
            experiment.sample,
            initial_composition=Located(State.of(composition), _locator()),
        ),
    )
    offered: list[tuple[str, ...]] = []

    def channels(parent_oxides, datapack, gas_result=None):
        offered.append(tuple(parent_oxides))
        # Si(g) from SiO2 has pO2 exponent -1; O2 has +1. The pressures
        # follow those exponents so the vacuum root exists. A flat pair
        # stays negative across the bracket and the balance refuses.
        return ([("Si", ("SiO2", 1.0, -1.0)), ("O2", (None, 0.0, 1.0))], ())

    monkeypatch.setitem(
        sys.modules, "openimcc", SimpleNamespace(load_gas_datapack=lambda: object())
    )
    monkeypatch.setattr(
        battery, "_openimcc_gas_channels_and_omission_notices", channels
    )
    monkeypatch.setattr(
        residue,
        "_make_residue_pressure_model",
        lambda *_args, **_kwargs: (
            lambda _inventory, logp: {
                "Si": 1.0e-4 * 10.0 ** (-float(logp)),
                "O2": 1.0e5 * 10.0 ** float(logp),
            }
        ),
    )
    result = predict_knudsen_residue_composition(
        "openimcc", reference, experiment, (reference, loss)
    )
    assert offered
    assert "P2O5" not in offered[0]
    final = result["final_inventory_mol"]
    assert final["P2O5"] == pytest.approx(result["initial_inventory_mol"]["P2O5"])
    reported = result["composition_wt_pct"]
    assert reported == pytest.approx(residue._compared_residue_wt_pct(final))
    without = {name: amount for name, amount in final.items() if name != "P2O5"}
    assert reported["SiO2"] != pytest.approx(
        residue._hashimoto_project_oxide_wt_pct(without)["SiO2"]
    )


def test_digitizer_half_width_is_not_stored_as_printed(tmp_path):
    """A digitizer half-width is not a printed band.

    The field may still sit on a series. The migrator must not store it
    as UncertaintyKind.PRINTED. Whether a figure-read is a band is a
    separate decision.
    """

    result = _migrate_document(
        tmp_path, _series_document(po_torr=None, half_width=True, p_sat=False)
    )
    losses = [
        row
        for row in result.observations.values()
        if row.identity.quantity.is_value
        and row.identity.quantity.value is Quantity.MASS_LOSS_FRACTION
    ]
    assert losses
    for row in losses:
        assert row.uncertainty.kind is not UncertaintyKind.PRINTED
        assert row.uncertainty.basis != "mass_loss_fraction"
        assert row.uncertainty.verbatim != "±1.5 M%"


def score_residue_tally(extract_name: str, *, monkeypatch=None, force_clock: bool = False) -> str:
    """Score one extract's residue rows and return a printable tally."""

    from simulator.battery.residue import (
        LossIndexedResidueDecision,
        loss_indexed_residue_decision,
    )

    path = ROOT / "data" / "literature" / "extracts" / extract_name
    migrator = Migrator(ROOT)
    migrator._migrate_extract(path)
    migrator.finalize()
    result = migrator.result
    route_counts: Counter[str] = Counter()
    for row in result.observations.values():
        if not row.identity.quantity.is_value:
            continue
        if row.identity.quantity.value is not Quantity.RESIDUE_COMPONENT_COMPOSITION:
            continue
        experiment = result.experiments.get(row.experiment_id)
        decision = loss_indexed_residue_decision(
            experiment, row, result.observations.values()
        )
        route_counts[f"route:{decision.route}"] += 1
        if decision.reason:
            route_counts[f"reason:{decision.reason}"] += 1
    if force_clock:
        monkeypatch.setattr(
            "simulator.battery.residue.loss_indexed_residue_decision",
            lambda *args, **kwargs: LossIndexedResidueDecision("not_loss_indexed"),
        )
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=dict(result.observations),
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.INTERNAL_ANALYTICAL,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    counts: Counter[str] = Counter()
    first_detail = ""
    for residual in residuals:
        reference = result.observations.get(residual.reference)
        if reference is None or not reference.identity.quantity.is_value:
            continue
        if reference.identity.quantity.value is not Quantity.RESIDUE_COMPONENT_COMPOSITION:
            continue
        counts["rows"] += 1
        counts[f"status:{residual.status.value}"] += 1
        if residual.numeric is not None:
            counts["numeric"] += 1
            if residual.status.value in {"match", "mismatch", "no_band"}:
                counts[residual.status.value] += 1
        else:
            detail = {} if residual.refusal is None else (residual.refusal.detail or {})
            counts[f"refused:{detail.get('reason') or 'unspecified'}"] += 1
            if not first_detail and detail.get("detail"):
                first_detail = str(detail.get("detail"))[:160]
    label = "before" if force_clock else "after"
    parts = [f"{extract_name} {label}"]
    for key in sorted(route_counts):
        parts.append(f"{key}={route_counts[key]}")
    for key in sorted(counts):
        parts.append(f"{key}={counts[key]}")
    if first_detail:
        parts.append(f"detail:{first_detail}")
    return "\t".join(parts)


def _temperature_value(row):
    state = row.identity.temperature_K
    if getattr(state, "is_value", False):
        return state.value
    return None


def _is_granite_row(row) -> bool:
    experiment_id = row.experiment_id or ""
    return "granite" in row.observation_id or "granite" in experiment_id


def ulyanov_openimcc_subset_ids(result) -> set[str]:
    """One SiO2 cell at the low, middle, and high printed loss."""

    grouped: dict[float, str] = {}
    for row in _residue_rows(result):
        if row.identity.species.formula != "SiO2":
            continue
        try:
            target = _select_loss_indexed_extent(
                row, result.observations.values()
            ).target
        except ResidueInventoryRefusal:
            continue
        grouped.setdefault(round(float(target), 4), row.observation_id)
    targets = sorted(grouped)
    if len(targets) < 3:
        raise AssertionError(f"expected at least 3 SiO2 losses, got {targets}")
    picked = (targets[0], targets[len(targets) // 2], targets[-1])
    return {grouped[target] for target in picked}


def yakovlev_openimcc_subset_ids(result) -> set[str]:
    """One vacuum granite condition.

    High printed totals with no loss anchor stay on the time clock, so
    they are not in this set. The granite MnO cell is the
    channel_missing score hole. Its SiO2 sibling shares that
    integration. The other numeric rows are not scored: 38 OpenIMCC
    calls do not fit one gate.
    """

    granite_mno = []
    for row in _residue_rows(result):
        experiment = result.experiments.get(row.experiment_id)
        decision = loss_indexed_residue_decision(
            experiment, row, result.observations.values()
        )
        if decision.route != "vacuum_free_evaporation":
            continue
        if row.identity.species.formula == "MnO" and _is_granite_row(row):
            granite_mno.append(row)
    if len(granite_mno) != 1:
        raise AssertionError(f"granite MnO vacuum rows={len(granite_mno)}")
    anchor = granite_mno[0]
    temperature = _temperature_value(anchor)
    siblings = {
        row.observation_id
        for row in _residue_rows(result)
        if row.identity.species.formula == "SiO2"
        and row.experiment_id == anchor.experiment_id
        and _temperature_value(row) == temperature
    }
    if len(siblings) != 1:
        raise AssertionError(f"granite SiO2 siblings={len(siblings)}")
    return siblings | {anchor.observation_id}


def openimcc_subset_tally(extract_name: str, choose) -> str:
    """Score the chosen residue rows with OpenIMCC. Other residue rows stay out."""

    path = ROOT / "data" / "literature" / "extracts" / extract_name
    result = _migrate_extract(path)
    keep = set(choose(result))
    observations = {
        obs_id: row
        for obs_id, row in result.observations.items()
        if obs_id in keep
        or not (
            row.identity.quantity.is_value
            and row.identity.quantity.value
            is Quantity.RESIDUE_COMPONENT_COMPOSITION
        )
    }
    context = ScoreContext(
        works=result.works,
        experiments=result.experiments,
        observations=observations,
        root=ROOT,
    )
    residuals, _candidates = score_store(
        context,
        engines=(Engine.OPENIMCC,),
        rail=Rail.RESIDUE_COMPOSITION,
    )
    counts: Counter[str] = Counter()
    for residual in residuals:
        reference = result.observations.get(residual.reference)
        if reference is None or reference.observation_id not in keep:
            continue
        counts["rows"] += 1
        counts[f"status:{residual.status.value}"] += 1
        if residual.numeric is not None:
            counts["numeric"] += 1
            if residual.status.value in {"match", "mismatch", "no_band"}:
                counts[residual.status.value] += 1
        else:
            detail = {} if residual.refusal is None else (residual.refusal.detail or {})
            counts[f"refused:{detail.get('reason') or 'unspecified'}"] += 1
    parts = [extract_name]
    for key in sorted(counts):
        parts.append(f"{key}={counts[key]}")
    return "\t".join(parts)


def test_duration_pressure_interval_pin():
    from simulator.battery.enums import ValueKind
    from simulator.battery.residue import _mass_loss_method_for_prediction

    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    pressure = Value(
        ValueKind.INTERVAL, interval_low=Decimal("0.0025"), interval_high=Decimal("0.01")
    )
    experiment = replace(experiment, pressure_environment=replace(
        experiment.pressure_environment, total_pressure_Pa=Located(State.of(pressure), _locator())
    ))
    decision = _mass_loss_method_for_prediction(experiment)
    assert decision.total_pressure_Pa == 0.005
    assert decision.pressure_endpoint_low_Pa == 0.0025
    assert decision.pressure_endpoint_high_Pa == 0.01
    assert any("geometric_mean_Pa=0.005" in flag for flag in decision.flags)


@pytest.mark.engine_cache_off
def test_later_solver_failure_preserves_an_independently_callable_earlier_row(monkeypatch):
    import scipy.integrate
    from simulator.battery import residue

    low, _high, rows = _isothermal_rows()
    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    _stub_fe_o2_engine(monkeypatch)
    real_solve = scipy.integrate.solve_ivp
    intervals = []

    def fail_late(derivative, span, initial_state, **kwargs):
        intervals.append(span)
        if span[1] > 0.05:
            return SimpleNamespace(success=False, message="injected failure after 5% loss")
        return real_solve(derivative, span, initial_state, **kwargs)

    monkeypatch.setattr(scipy.integrate, "solve_ivp", fail_late)

    def predict(cache):
        return residue.predict_knudsen_residue_composition(
            "internal-analytical", low, experiment, rows, trajectory_cache=cache
        )

    expected = predict(None)
    assert intervals == [(0.0, 0.05)]
    intervals.clear()
    cache = {}
    early = predict(cache)
    assert early["composition_wt_pct"] == pytest.approx(expected["composition_wt_pct"])
    assert early["notices"] == expected["notices"]
    with pytest.raises(residue.ResidueInventoryRefusal) as error:
        residue.predict_knudsen_residue_composition(
            "internal-analytical", _high, experiment, rows, trajectory_cache=cache
        )
    assert error.value.reason == "knudsen_extent_nonconvergence"
    assert error.value.detail == "injected failure after 5% loss"
    assert intervals == [(0.0, 0.05), (0.05, 0.2), (0.0, 0.2)]


@pytest.mark.engine_cache_off
def test_sharing_disabled_mutation_makes_the_existing_counter_assertion_fail(monkeypatch):
    from simulator.battery import residue

    monkeypatch.setattr(residue, "_isothermal_loss_series_targets", lambda *_: ())
    assertion_line = "assert len(integrations) == 1"
    with pytest.raises(AssertionError) as error:
        test_isothermal_loss_series_shares_one_trajectory(monkeypatch)
    assert assertion_line in str(error.traceback[-1].statement)


@pytest.mark.engine_cache_off
def test_below_ferric_release_sibling_preserves_valid_high_loss(monkeypatch):
    from simulator.battery import residue

    high, experiment, rows = _mass_percent_experiment(
        (("SiO2", "50"), ("Fe2O3", "50")), "0.20"
    )
    low_loss = _observation(
        "other-point::mass_loss_fraction",
        Quantity.MASS_LOSS_FRACTION,
        "2000",
        "0.001",
        evidence=EvidenceClass.FIGURE_ONLY,
    )
    _record_openimcc_integration(monkeypatch)

    def predict(observations):
        return residue.predict_knudsen_residue_composition(
            "openimcc", high, experiment, observations, trajectory_cache={}
        )

    expected = predict(rows)
    shared = predict((*rows, low_loss))
    assert shared["composition_wt_pct"] == pytest.approx(expected["composition_wt_pct"])
    assert shared["notices"] == expected["notices"]
    low = replace(high, observation_id="other-point")
    with pytest.raises(residue.ResidueInventoryRefusal) as error:
        residue.predict_knudsen_residue_composition(
            "openimcc", low, experiment, (*rows, low, low_loss), trajectory_cache={}
        )
    assert error.value.reason == "measured_mass_loss_fraction_missing_or_invalid"
    assert error.value.detail == "ferric oxygen release meets or exceeds the printed loss"


@pytest.mark.engine_cache_off
def test_late_pressure_disclosure_stays_off_the_earlier_row(monkeypatch):
    from simulator.battery.enums import NoticeKind, Quantity
    from simulator.battery.records import Notice

    import scipy.integrate
    from simulator.battery import residue

    low, _high, rows = _isothermal_rows()
    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    _stub_fe_o2_engine(monkeypatch)
    make_pressure_model = residue._make_residue_pressure_model
    solve_ivp = scipy.integrate.solve_ivp
    late = False
    late_notice = Notice(
        kind=NoticeKind.INPUT_OMITTED,
        affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
        reason="pressure channel reached the reporting threshold after 5% loss",
        origin="review probe",
    )

    def mark_segment(derivative, span, initial_state, **kwargs):
        nonlocal late
        late = span[0] >= 0.05
        return solve_ivp(derivative, span, initial_state, **kwargs)

    def pressure_factory(*args, **kwargs):
        pressures = make_pressure_model(*args, **kwargs)
        omissions = []

        def record(inventory, logp):
            if late and not omissions:
                omissions.append(late_notice)
            return pressures(inventory, logp)

        record.below_threshold_omission_notices = omissions
        return record

    monkeypatch.setattr(scipy.integrate, "solve_ivp", mark_segment)
    monkeypatch.setattr(residue, "_make_residue_pressure_model", pressure_factory)

    def predict(cache):
        return residue.predict_knudsen_residue_composition(
            "internal-analytical", low, experiment, rows, trajectory_cache=cache
        )

    assert late_notice not in predict(None)["notices"]
    cache = {}
    assert late_notice not in predict(cache)["notices"]
    later = residue.predict_knudsen_residue_composition(
        "internal-analytical", _high, experiment, rows, trajectory_cache=cache
    )
    assert late_notice in later["notices"]


@pytest.mark.engine_cache_off
def test_invalid_sibling_extent_refuses_only_its_own_row(monkeypatch):
    low, high, rows = _isothermal_rows()
    invalid = replace(rows[-1], value=Value.point_of("1.01"))
    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    _stub_fe_o2_engine(monkeypatch)
    cache = {}

    def predict(row):
        return predict_knudsen_residue_composition(
            "internal-analytical", row, experiment, (*rows[:-1], invalid),
            trajectory_cache=cache,
        )

    assert predict(low)["composition_wt_pct"]
    with pytest.raises(ResidueInventoryRefusal) as error:
        predict(high)
    assert error.value.reason == "printed_temperature_path_missing_or_invalid"


def test_ulyanov_printed_pressure_range_reaches_both_residue_paths(monkeypatch):
    from simulator.battery import residue
    from tests import test_literature_extract_condition_repairs as source

    migrated = source._migrate(source.UY)
    row = _residue_rows(migrated)[0]
    experiment = migrated.experiments[row.experiment_id]
    printed = experiment.pressure_environment.total_pressure_Pa.state.value
    duration = residue._mass_loss_method_for_prediction(experiment, observation=row)
    expected, _ = source.battery_migrate.convert_pressure_to_pa(Decimal("4e-5"), "Torr")

    def check_pressure():
        point, flag = residue._vacuum_loss_indexed_total_pressure(experiment, row)
        assert point == duration.total_pressure_Pa == float(expected)
        assert flag in duration.flags
        assert f"low_Pa={printed.interval_low}" in flag
        assert f"high_Pa={printed.interval_high}" in flag
        assert "geometric_mean_Pa=" in flag
        assert "total_pressure_not_stated" not in flag

    check_pressure()
    monkeypatch.setattr(residue, "_vacuum_loss_indexed_total_pressure", lambda *_: (0.1, None))
    with pytest.raises(AssertionError):
        check_pressure()


@pytest.mark.engine_cache_off
def test_score_keeps_same_loss_rows_at_their_own_total_pressure(monkeypatch):
    from simulator.battery import residue, score
    from simulator.diagnostic_helpers import binary_pot_battery

    first, second, rows = _isothermal_rows()
    first = replace(first, point_conditions=_pressure("0.01"))
    second = replace(second, point_conditions=_pressure("0.02"))
    loss = rows[2]
    other_loss = replace(rows[3], value=loss.value)
    experiment = _experiment(
        State.unknown("method unprinted"), regime="vacuum_chamber_pyrolysis"
    )
    context = ScoreContext(
        {}, {first.experiment_id: experiment},
        {row.observation_id: row for row in (first, second, loss, other_loss)},
    )
    _stub_fe_o2_engine(monkeypatch)
    channels = [
        ("Fe", ("FeO", 1, 0.5)),
        ("Mg", ("MgO", 1, 0.5)),
        ("O2", (None, 1, -1)),
    ]
    monkeypatch.setattr(
        binary_pot_battery, "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )

    def pressure_factory(*_args, total_pressure_Pa, **_kwargs):
        def pressures(_inventory, logp):
            return {
                "Fe": 1e-6 * total_pressure_Pa * 10 ** (-logp / 2),
                "Mg": 1e-8 * 10 ** (-logp / 2),
                "O2": 1e5 * 10 ** logp,
            }
        return pressures

    monkeypatch.setattr(residue, "_make_residue_pressure_model", pressure_factory)
    predict = score._knudsen_residue_prediction
    engine = Engine.INTERNAL_ANALYTICAL
    expected = {row.observation_id: predict(context, row, engine).value for row in (first, second)}
    assert None not in expected.values()
    assert len(set(expected.values())) == 2
    actual = {}

    def record(context, reference, *args, **kwargs):
        prediction = predict(context, reference, *args, **kwargs)
        actual[reference.observation_id] = prediction.value
        return prediction

    monkeypatch.setattr(score, "_knudsen_residue_prediction", record)
    score_store(context, engines=(engine,), rail=Rail.RESIDUE_COMPOSITION)
    assert actual == expected
