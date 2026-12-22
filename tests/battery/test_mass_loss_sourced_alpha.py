from __future__ import annotations

import json
import math
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
import yaml

import simulator.battery.score as score_module
from simulator.battery.enums import (
    Engine,
    ExecutionState,
    NoticeKind,
    Quantity,
    RefusalReason,
)
from simulator.battery.migrate import LITERATURE, Migrator
from simulator.battery.residue import ResidueInventoryRefusal, _mass_loss_sourced_alphas
from simulator.battery.score import (
    FLAGGED_STRATUM_UNVERIFIED_APPARATUS,
    flagged_strata,
    predict_with_engine,
    quantity_token,
)


@pytest.fixture
def fig3_source():
    # Exact executable fields of 04e03ba08's Fig. 3 context, restricted to R-11.
    # The source domain includes the six Richter 2002 H2 runs at 1500 C;
    # its local applicability list covers vacuum runs and excludes R-7.
    document = {"source_id": "kems-010-richter-2007", "species": {}}
    for formula, gas, prefix, energy, sigma in (
        ("Mg", "Mg(g)", 143.0, 121000.0, 53000.0),
        ("SiO", "SiO(g)", 25.3, 92000.0, 37000.0),
    ):
        document["species"][formula] = {"context": [{
            "observation_id": f"richter_2007_{formula.lower()}_cai_langmuir_alpha_arrhenius",
            "type": "best_fit_model_context",
            "locator": {
                "source_path": "docs/references/pdfs/99-kems-langmuir/kems-010-richter-2007.pdf",
                "published_page": 5553,
                "figure": "3",
            },
            "T_range_K": [1773.15, 2173.15],
            "applies_to_experiments": ["cai-r-11"],
            "units": "dimensionless",
            "uncertainty_convention": "2_sigma",
            "values": {"gas_species": gas, "alpha_form": {
                "type": "arrhenius", "gamma_o": prefix, "c0": prefix,
                "E_J_per_mol": energy, "E_uncertainty_J_per_mol": sigma,
                "R_J_per_mol_K": 8.314,
            }},
        }]}
    document["species"]["Mg"]["observations"] = [{
        "equipment": {"sample_surface_area": {
            "value": [{"sample": "R-11", "diameter_mm": 6.0,
                       "initial_area_mm2": 91.3, "final_area_mm2": 80.0}],
            "uncertainty": {"one_mm_percent": 20.0, "larger_samples_percent": 10.0,
                            "locator": {"published_page": 5550, "table": "1"}},
        }},
    }]
    return document


def test_fig3_alphas_use_printed_fit_and_locator(fig3_source):
    experiment = SimpleNamespace(experiment_id="work::experiment::cai-r-11")
    fits = _mass_loss_sourced_alphas(experiment, fig3_source, 2073.15)
    # Independent 50-digit Decimal evaluation of the printed fits, not engine output.
    assert fits["Mg"]["alpha"] == pytest.approx(0.12780152611500154, rel=1e-13)
    assert fits["SiO"]["alpha"] == pytest.approx(0.12162550464734534, rel=1e-13)
    assert fits["Mg"]["locator"]["figure"] == "3"
    assert fits["Mg"]["T_range_K"] == [1773.15, 2173.15]
    assert not fits["Mg"]["extrapolated"]


@pytest.mark.parametrize("temperature,extrapolated", [(1773.15, False), (2473.0, True)])
def test_fit_domain_includes_1500C_and_labels_extrapolation(
    fig3_source, temperature, extrapolated
):
    experiment = SimpleNamespace(experiment_id="work::experiment::cai-r-11")
    fits = _mass_loss_sourced_alphas(experiment, fig3_source, temperature)
    assert all(fit["extrapolated"] is extrapolated for fit in fits.values())


@pytest.mark.parametrize("local_id,document_present", [("cai-r-7", True), ("cai-r-11", False)])
def test_absent_or_inapplicable_fits_keep_d204(fig3_source, local_id, document_present):
    experiment = SimpleNamespace(experiment_id=f"work::experiment::{local_id}")
    assert _mass_loss_sourced_alphas(
        experiment, fig3_source if document_present else {}, 2073.15
    ) == {}



def test_shrinking_area_numeric_pin_before_shared_formula_move(monkeypatch):
    import simulator.battery.residue as residue

    areas = []

    def half_inventory(inventory, _channels, _pressure, **kwargs):
        areas.append(kwargs["area_evolution_m2"][0])
        removed = inventory["MgO"] / 2.0
        return residue.ResidueInventoryResult(
            residue_mol={"MgO": removed},
            evaporated_mol={"Mg": removed, "O2": removed / 2.0},
            pO2_bar_by_step=(None,),
            pO2_balance_bracket_boundary_by_step=(None,),
            pO2_balance_floor_steps=0,
            pO2_balance_floor_first_step=None,
            pO2_balance_floor_time_fraction=0.0,
            pO2_balance_floor_time_s=0.0,
            pO2_balance_floor_pO2_bar=None,
            atom_closure_mol={"Mg": 0.0, "O": 0.0},
        )

    monkeypatch.setattr(residue, "integrate_residue_inventory", half_inventory)
    residue._hashimoto_integrate_geometry(
        {"MgO": 1.0}, (), lambda *_: {}, temperature_K=2073.15,
        duration_s=2.0, steps=2, geometry_policy_id="sphere_shrinking",
        initial_area_m2=0.0000913,
    )
    assert areas == pytest.approx([0.0000913, 0.00005751539592770096], rel=1e-14)


def test_vacuum_oxygen_root_pin_before_flux_refactor():
    from simulator.battery.oxygen_balance import _VacuumOxygenChannel, _solve_vacuum_oxygen_balance

    channels = (
        _VacuumOxygenChannel("Mg", 0.024305, 0.0, 1.0, -0.5, 0.5, "synthetic anchor"),
        _VacuumOxygenChannel("O2", 0.0319988, 2.0, 0.0, 1.0, 1.0, "oxygen coproduct"),
    )
    result = _solve_vacuum_oxygen_balance(
        lambda logp: {"Mg": 0.001 / (10.0**logp)**0.5, "O2": 100000.0 * 10.0**logp},
        channels, temperature_K=2073.15,
    )
    # Analytic oxygen stoichiometry: 2*J_O2=J_Mg. Independent 50-digit
    # evaluation gives this pO2 for the declared power-law pressures/masses.
    assert result.pO2_bar == pytest.approx(0.0000020188591846109878, rel=1e-10)


@pytest.mark.parametrize("with_sio,expected_po2,expected_mg,expected_sio", [
    (False, 8.131046268682460e-7, 2.762438138455805e-7, 0.0),
    (True, 1.462909125212295e-6, 2.059477816151990e-7, 2.910603362049900e-7),
], ids=["mg-only", "mg-and-sio"])
def test_sourced_channels_close_oxygen_with_declared_unity_escape(
    fig3_source, with_sio, expected_po2, expected_mg, expected_sio,
):
    from simulator.battery.residue import ResidueChannel, integrate_residue_inventory

    fits = _mass_loss_sourced_alphas(
        SimpleNamespace(experiment_id="work::experiment::cai-r-11"), fig3_source, 2073.15
    )
    channels = [
        ResidueChannel("Mg", "Mg", "MgO", fits["Mg"]["alpha"], "Richter Fig. 3"),
        ResidueChannel("O2", "O2", None, 1.0, "declared unity oxygen escape"),
    ]
    if with_sio:
        channels.append(ResidueChannel(
            "SiO", "SiO", "SiO2", fits["SiO"]["alpha"], "Richter Fig. 3"
        ))
    result = integrate_residue_inventory(
        {"MgO": 1.0, "SiO2": 1.0}, channels,
        lambda _inventory, logp: {
            "Mg": 0.001 / (10.0**logp)**0.5,
            "SiO": 0.002 / (10.0**logp)**0.5,
            "O2": 100000.0 * 10.0**logp,
        },
        temperature_K=2073.15, duration_s=1.0, area_evolution_m2=(0.0001,),
    )
    # Independent 70-digit Decimal solution of O conservation with the printed
    # Fig. 3 alphas and CIAAW masses: 2*J_O2=J_Mg+J_SiO. One shared pO2,
    # then the analytic one-second depletion of each one-mol parent at 1 cm2.
    assert result.pO2_bar_by_step == pytest.approx((expected_po2,), rel=1e-10, abs=0.0)
    assert result.evaporated_mol["Mg"] == pytest.approx(expected_mg, rel=1e-10, abs=0.0)
    assert result.evaporated_mol.get("SiO", 0.0) == pytest.approx(expected_sio, rel=1e-10, abs=0.0)
    assert result.evaporated_mol["O2"] == pytest.approx(
        (expected_mg + expected_sio) / 2.0, rel=1e-10, abs=0.0
    )
    assert max(abs(value) for value in result.atom_closure_mol.values()) < 1e-14
    # Binary pins captured at 64a59b4f5 before sharing the residue-channel DTO
    # construction; the independent physical expectations above remain in force.
    assert result.pO2_bar_by_step[0].hex() == (
        "0x1.88b2597f2ed39p-20" if with_sio else "0x1.b4883fbd20146p-21"
    )
    assert result.evaporated_mol["Mg"].hex() == (
        "0x1.ba44fd84636a8p-23" if with_sio else "0x1.289d524472f78p-22"
    )


def test_r11_supplier_free_corner_has_zero_oxygen_limit(monkeypatch):
    import simulator.battery.residue as residue
    from simulator.battery.residue import (
        ResidueChannel, _mass_loss_corner_bounds, integrate_residue_inventory,
    )

    # R-11 at its first ramp midpoint, 1183.15 K; real OpenIMCC 66ec4a3d8
    # composition/pressure snapshot. The supplier-free corner has neutral MgO active.
    inventory = {"MgO": 0.0005423805580240438, "SiO2": 0.0014578626113198004,
                 "Al2O3": 0.0003621246012321325, "CaO": 0.0007850791320550105}
    channels = (
        ResidueChannel("MgO", "MgO", "MgO", 1.0, "supplier-free oxygen corner"),
        ResidueChannel("O", "O", None, 1.0, "declared unity oxygen escape"),
        ResidueChannel("O2", "O2", None, 1.0, "declared unity oxygen escape"),
    )

    def pressure(_inventory, logp):
        return {"MgO": 1.8527138089578604e-16,
                "O": 0.00174657993789618 * (10.0**logp)**0.5,
                "O2": 100000.0 * 10.0**logp}

    trajectory = residue._ResidueOmissionTrajectory()
    pressure._residue_omission_trajectory = trajectory
    balances = []
    original = residue._solve_vacuum_oxygen_balance

    def record_balance(*args, **kwargs):
        balance = original(*args, **kwargs)
        balances.append(balance)
        return balance

    monkeypatch.setattr(residue, "_solve_vacuum_oxygen_balance", record_balance)
    area_m2 = 9.13e-5
    duration_s = 60.0
    result = integrate_residue_inventory(
        inventory, channels, pressure, temperature_K=1183.15,
        duration_s=duration_s, area_evolution_m2=(area_m2,),
    )
    assert result.pO2_bar_by_step == (0.0,)
    # The oxygen root has a positive MgO channel flux, but the provider records
    # its rate below the reporting threshold, so it stays out of the inventory
    # update and carries a timed lower-bound disclosure.
    assert balances[0].channel_fluxes_mol_m2_s["MgO"] == pytest.approx(
        3.711994573534765e-18, rel=1e-10, abs=0.0
    )
    assert balances[0].channel_fluxes_mol_m2_s["O"] == 0.0
    assert balances[0].channel_fluxes_mol_m2_s["O2"] == 0.0
    assert result.evaporated_mol == {}
    assert len(trajectory.below_threshold_flux_omission_notices) == 1
    lower_bound_notice = trajectory.below_threshold_flux_omission_notices[0]
    assert "below_threshold_flux_excluded" in lower_bound_notice.reason
    assert "MgO" in lower_bound_notice.reason
    assert "parent_mass_bound_kg" in lower_bound_notice.reason
    assert "reported total mass loss is a LOWER BOUND" in lower_bound_notice.reason
    assert result.residue_mol == inventory
    assert result.buffer_oxygen_exchange_mol == 0.0
    assert max(abs(value) for value in result.atom_closure_mol.values()) < 1e-14
    bound, corners = _mass_loss_corner_bounds(
        inventory, channels, pressure, unsourced=("MgO",), temperature_K=1183.15,
        duration_s=60.0, area_m2=9.13e-5,
    )
    assert bound["MgO"] == pytest.approx(8.1955388006018e-22, rel=1e-10, abs=0.0)
    assert corners["pO2_low_bar"] == corners["pO2_high_bar"] == 0.0

    def invalid_pressure(inventory, logp):
        return dict(pressure(inventory, logp), MgO=1.8527138089578604e-16 * 10.0**logp)

    with pytest.raises(ResidueInventoryRefusal, match="exponent mismatch"):
        integrate_residue_inventory(
            inventory, channels, invalid_pressure, temperature_K=1183.15,
            duration_s=60.0, area_evolution_m2=(9.13e-5,),
        )

    oxygen_rich_channels = (
        ResidueChannel("AlO2", "AlO2", "Al2O3", 1.0, "supplier-free oxygen corner"),
        *channels[1:],
    )

    def oxygen_rich_pressure(inventory, logp):
        return dict(pressure(inventory, logp), AlO2=3.9402330720917226e-20 * (10.0**logp)**0.25)

    # A supplier-free consumer corner has zero flux. Its upper bound is
    # evaluated at the opposite, oxygen-supplying corner, not at this root.
    consumer = integrate_residue_inventory(
        inventory, oxygen_rich_channels, oxygen_rich_pressure, temperature_K=1183.15,
        duration_s=60.0, area_evolution_m2=(9.13e-5,),
    )
    assert consumer.pO2_bar_by_step == (0.0,)
    assert consumer.evaporated_mol == {}


@pytest.mark.parametrize("kind,expected_low,expected_high,expected_bounds", [
    ("consumer", 2.018796086752308e-6, 2.018842360013321e-6,
     {"AlO2": 2.404377673527403e-12}),
    ("releaser", 2.018842360013321e-6, 2.418878686949343e-6,
     {"Ca": 1.198086440164288e-8}),
    ("both", 2.018796086752308e-6, 2.418878686949343e-6,
     {"Ca": 1.198100170884603e-8, "AlO2": 2.515536402267817e-12}),
    ("supplier-free", 0.0, 9.276958156134232e-7,
     {"Ca": 0.056077, "AlO2": 1.979604734527376e-12}),
    ("supplier-free-consumer", 0.0, 0.0, {"AlO2": 0.0}),
], ids=["consumer", "releaser", "both", "supplier-free", "supplier-free-consumer"])
def test_mass_loss_bounds_use_each_channels_worst_oxygen_corner(
    kind, expected_low, expected_high, expected_bounds,
):
    from simulator.battery.residue import ResidueChannel, _mass_loss_corner_bounds

    channels = [ResidueChannel("Mg", "Mg", "MgO", 0.0 if kind.startswith("supplier-free") else 0.5, "declared fixture"),
                ResidueChannel("O2", "O2", None, 1.0, "declared unity escape")]
    if kind not in {"consumer", "supplier-free-consumer"}:
        channels.append(ResidueChannel("Ca", "Ca", "CaO", 0.0, "unsourced"))
    if kind != "releaser":
        channels.append(ResidueChannel("AlO2", "AlO2", "Al2O3", 0.0, "unsourced"))
    bounds, corners = _mass_loss_corner_bounds(
        {"MgO": 1.0, "CaO": 1.0, "Al2O3": 1.0}, channels,
        lambda _inventory, logp: {
            "Mg": 0.001 / (10.0**logp)**0.5,
            "Ca": 0.0002 / (10.0**logp)**0.5,
            "AlO2": 0.001 * (10.0**logp)**0.25,
            "O2": 100000.0 * 10.0**logp,
        },
        unsourced=tuple(expected_bounds), temperature_K=2073.15,
        area_m2=0.0001, duration_s=1.0,
    )
    # Independent 70-digit solution: x=pO2/bar; multiplying the low-corner
    # equation by sqrt(x) gives a quadratic in x**(3/4). The high corner is
    # the Mg+Ca cubic in sqrt(x). HKL at the maximizing root gives each
    # channel's own parent-oxide kg, including its signed O coproduct once.
    assert corners["pO2_low_bar"] <= corners["pO2_high_bar"]
    assert corners["pO2_low_bar"] == pytest.approx(expected_low, rel=1e-10, abs=0.0)
    assert corners["pO2_high_bar"] == pytest.approx(expected_high, rel=1e-10, abs=0.0)
    assert bounds == pytest.approx(expected_bounds, rel=1e-10, abs=0.0)
    if kind == "supplier-free":
        assert corners["inventory_capped_channels"] == ["Ca"]


@pytest.fixture
def r11_inputs():
    from simulator.battery.records import (
        Located, Locator, State, ThermalRamp, ThermalSchedule,
        ThermalSetpoint, Value,
    )
    from simulator.battery.enums import ValueKind

    migrator = Migrator()
    migrator._migrate_extract(LITERATURE / "extracts/kems-010-richter-2007.yaml")
    row = next(
        row for row in migrator.result.observations.values()
        if quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION
        and "row=r-11:" in row.observation_id
    )
    experiment = migrator.result.experiments[row.experiment_id]
    locator = Locator(published_page=5548, section="3.1")

    def point(value):
        return Located(State.of(Value(ValueKind.POINT, point=Decimal(str(value)))), locator)

    # Source schedule at 04e03ba08, including the explicitly approximate preheat.
    schedule = ThermalSchedule(
        method=Located(State.of("The furnace was preheated to 900 C in about an hour"), locator),
        ramps=(
            ThermalRamp(point("0.3333333333333333333333333333"), point("1173.15"), point("1673.15")),
            ThermalRamp(point("0.3333333333333333333333333333"), point("1673.15"), point("2073.15")),
        ),
        setpoints_and_holds=(ThermalSetpoint(point("1673.15"), point("1200")),),
        total_duration_s=point("5400"),
    )
    return row, replace(experiment, thermal_schedule=schedule)


@pytest.fixture
def zhang_alpha_inputs():
    path = LITERATURE / "extracts/zhang-2021-acsesc-si.yaml"
    migrator = Migrator()
    migrator._migrate_extract(path)
    migrator.finalize()
    rows = {
        row.observation_id.rsplit("::", 1)[-1]: row
        for row in migrator.result.observations.values()
        if row.source_id == "zhang-2021-acsesc-si"
    }
    row_1400 = rows["zhang_si_table_s1_bas1400c15m_mass_loss"]
    row_1200 = rows["zhang_si_table_s1_bas1200c1h_mass_loss"]
    return (
        row_1400,
        row_1200,
        migrator.result.experiments[row_1400.experiment_id],
        yaml.safe_load(path.read_text()),
    )


@pytest.mark.engine_cache_off
def test_zhang_point_alpha_and_unity_default_reach_integrator_flagged(
    monkeypatch, zhang_alpha_inputs,
):
    import sys
    from types import ModuleType

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery

    row_1400, row_1200, experiment, source_document = zhang_alpha_inputs
    original_load_yaml = score_module.load_yaml
    monkeypatch.setattr(score_module, "load_yaml", lambda path: (
        deepcopy(source_document)
        if path.name == "zhang-2021-acsesc-si.yaml" else original_load_yaml(path)
    ))
    package = ModuleType("openimcc")
    package.load_gas_datapack = lambda: object()
    monkeypatch.setitem(sys.modules, "openimcc", package)
    monkeypatch.setattr(
        binary_pot_battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_: ((
            ("Na", ("Na2O", 1.0, -0.5)),
            ("Fe", ("FeO", 1.0, -0.5)),
            ("O2", (None, 0.0, 1.0)),
        ), ()),
    )
    monkeypatch.setattr(residue, "_initial_oxide_wt_percent", lambda *_args, **_kwargs: {
        "Na2O": 50.0, "FeO": 50.0,
    })
    monkeypatch.setattr(residue, "_make_residue_pressure_model", lambda *_args, **_kwargs: (
        lambda *_pressure_args: {}
    ))
    integration_channels = []

    def integrate(inventory, channels, *_args, **_kwargs):
        integration_channels.append({channel.species: channel for channel in channels})
        return SimpleNamespace(
            refusal=None,
            inventory_mol=dict(inventory),
            evaporated_mol={channel.species: 0.0 for channel in channels},
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate)
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda _experiment, temp, duration: (
        temp, 0.0, ((temp, duration),),
    ))

    def assert_run(row, expected_na):
        prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
        assert prediction.value is not None, prediction.refusal_detail
        channels = integration_channels[-1]
        assert channels["Na"].alpha == expected_na
        disclosure = prediction.refusal_detail["alpha_by_channel"]
        by_channel = {item["channel"]: item for item in disclosure}
        assert by_channel["Na"]["alpha_assumed"] is False
        assert by_channel["Na"]["locator"]["table"] == "4"
        assert by_channel["Na"]["quote"] in {"0.14 ± 0.03", "0.08 ± 0.02"}
        fe = by_channel["Fe"]
        assert channels["Fe"].alpha == 1.0
        assert fe["alpha_value"] == 1.0
        assert fe["alpha_assumed"] is True
        assert fe["alpha_source"] == "assumed evaporation alpha=1.0; not measured"
        assert any(
            notice.kind is NoticeKind.FALLBACK
            and "mass_loss_area_self_similarity" in notice.reason
            and "final_area_not_printed" in notice.reason
            for notice in prediction.notices
        )
        assert any(
            notice.kind is NoticeKind.UNVERIFIED_APPARATUS
            and "channel=Fe" in notice.reason
            for notice in prediction.notices
        )
        assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(prediction.notices)
        return prediction

    assert_run(row_1400, 0.14)
    assert_run(row_1200, 0.08)

    original_alpha_resolver = residue._mass_loss_sourced_alphas

    def wrong_temperature_point(experiment_arg, document, temperature_K):
        if temperature_K == 1473.15:
            point = original_alpha_resolver(experiment_arg, document, 1673.15)["Na"]
            return {"Na": point}
        return original_alpha_resolver(experiment_arg, document, temperature_K)

    with monkeypatch.context() as mutation:
        mutation.setattr(residue, "_mass_loss_sourced_alphas", wrong_temperature_point)
        with pytest.raises(AssertionError):
            assert_run(row_1200, 0.08)

    original_prediction = residue._predict_mass_loss_fraction_after_duration

    def dropped_alpha_flag(*args, **kwargs):
        prediction = original_prediction(*args, **kwargs)
        return replace(
            prediction,
            engine_flags=tuple(
                flag for flag in prediction.engine_flags
                if not flag.startswith("mass_loss_alpha_assumed_unity:")
            ),
        )

    with monkeypatch.context() as mutation:
        mutation.setattr(
            residue, "_predict_mass_loss_fraction_after_duration", dropped_alpha_flag,
        )
        with pytest.raises(AssertionError):
            assert_run(row_1400, 0.14)


def test_r11_area_shape_and_documented_schedule(fig3_source, r11_inputs):
    from simulator.battery.residue import (
        _duration_seconds_with_source,
        _mass_loss_area_inputs,
        _mass_loss_thermal_segments,
    )

    row, experiment = r11_inputs
    assert _mass_loss_area_inputs(
        experiment, row, fig3_source, sample_mass_kg=0.0001904
    )[:3] == pytest.approx((0.0000913, 0.0000800, 0.10))
    total_duration_s, _source = _duration_seconds_with_source(experiment, row)
    assert total_duration_s == 5400.0
    maximum, duration, segments = _mass_loss_thermal_segments(
        experiment, 2073.15, total_duration_s
    )
    assert (maximum, duration) == (1173.15, 3600.0)
    assert sum(seconds for _, seconds in segments) == pytest.approx(9300.0)
    assert (1673.15, 1200.0) in segments
    assert segments[-1] == (2073.15, 5400.0)


def test_area_outside_printed_uncertainty_refuses(fig3_source, r11_inputs):
    from simulator.battery.residue import _mass_loss_area_inputs

    row, experiment = r11_inputs
    fig3_source["species"]["Mg"]["observations"][0]["equipment"]["sample_surface_area"]["value"][0]["final_area_mm2"] = 50
    with pytest.raises(ResidueInventoryRefusal) as failure:
        _mass_loss_area_inputs(
            experiment, row, fig3_source, sample_mass_kg=0.0001904
        )
    assert failure.value.reason == "area_shape_not_self_similar"


@pytest.mark.parametrize("uncertainty", [None, 0.001])
def test_bound_above_one_percent_refuses_and_names_channels(uncertainty):
    from simulator.battery.residue import _mass_loss_bound_gate

    with pytest.raises(ResidueInventoryRefusal) as failure:
        _mass_loss_bound_gate(0.011, 1.0, uncertainty, preheat_bound_kg=0.011)
    assert failure.value.reason == "preheat_bound_not_negligible"
    detail = json.loads(failure.value.detail)
    assert detail["bound_fraction"] == 0.011
    assert detail["preheat_bound_kg"] == 0.011


def test_missing_bulk_uncertainty_drops_only_that_clause():
    from simulator.battery.residue import _mass_loss_bound_gate

    result = _mass_loss_bound_gate(0.01, 1.0, None, preheat_bound_kg=0.01)
    assert result["bound_fraction"] == 0.01
    assert result["uncertainty_clause"] == "bulk mass-loss uncertainty not stated by source"
    with pytest.raises(ResidueInventoryRefusal):
        _mass_loss_bound_gate(0.005, 1.0, 0.004, preheat_bound_kg=0.005)


def test_r11_hand_computed_hkl_and_shrinking_area(fig3_source, r11_inputs):
    from simulator.battery.residue import (
        ResidueChannel, _formula_terms, _hashimoto_integrate_geometry,
        _initial_oxide_wt_percent, _mass_loss_area_inputs,
    )

    row, experiment = r11_inputs
    m0 = 0.0001904
    wt = _initial_oxide_wt_percent(experiment.sample)
    inventory = {oxide: m0 * amount / sum(wt.values()) / _formula_terms(oxide)[1]
                 for oxide, amount in wt.items()}
    alpha = _mass_loss_sourced_alphas(experiment, fig3_source, 2073.15)["Mg"]["alpha"]
    area, _, _, _ = _mass_loss_area_inputs(
        experiment, row, fig3_source, sample_mass_kg=m0
    )
    channels = (
        ResidueChannel("Mg", "Mg", "MgO", alpha, "Richter Fig. 3"),
        ResidueChannel("O2", "O2", None, 1.0, "stoichiometric coproduct"),
    )
    result = _hashimoto_integrate_geometry(
        inventory, channels,
        lambda _inventory, logp: {"Mg": 0.001 / (10.0**logp)**0.5, "O2": 100000.0 * 10.0**logp},
        temperature_K=2073.15, duration_s=60.0, steps=256,
        geometry_policy_id="sphere_shrinking", initial_area_m2=area,
        background_pressure_Pa=0.00013332236842105263,
    )
    loss = result.evaporated_mol["Mg"] * _formula_terms("MgO")[1] / m0
    # Independent law anchor: a prescribed equilibrium-pressure fixture (not
    # a claim about OpenIMCC) gives q=0.00011126757518159585 kg/(m2 s).
    # Integrating dm/dt=-q*A0*(m/m0)^(2/3) for 60 s gives the pinned fraction.
    # 256 finite inventory steps approach this continuous-law limit.
    assert loss == pytest.approx(0.0031978654903853137, rel=1e-4)
    assert result.atom_closure["Mg"] == pytest.approx(0.0, abs=1e-14)
    assert result.atom_closure["O"] == pytest.approx(0.0, abs=1e-14)


@pytest.fixture(params=[None, ""], ids=["none-parent", "openimcc-empty-parent"])
def prescribed_pressure_engine(monkeypatch, fig3_source, request):
    import sys
    from types import ModuleType
    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery

    state = {"unsourced_ca": False, "ca_coefficient": 0.000001, "pressures": []}
    package = ModuleType("openimcc")
    package.load_gas_datapack = lambda: object()
    monkeypatch.setitem(sys.modules, "openimcc", package)

    def gas_channels(*_):
        channels = [("Mg", ("MgO", 1.0, -0.5)), ("O2", (request.param, 0.0, 1.0))]
        if state["unsourced_ca"]:
            channels.insert(1, ("Ca", ("CaO", 1.0, -0.5)))
        return tuple(channels), ()

    def pressure_model(_engine, _channels, _pack, **kwargs):
        at = kwargs["temperature_K"]
        state["pressures"].append(kwargs["total_pressure_Pa"])

        def pressure(_inventory, logp):
            p = 10.0**logp
            factor = (at / 2073.15)**20
            return {"Mg": 0.00001 * factor / p**0.5, "O2": 100000.0 * p,
                    "Ca": state["ca_coefficient"] * factor / p**0.5}
        return pressure

    original = score_module.load_yaml
    monkeypatch.setattr(score_module, "load_yaml", lambda path: (
        deepcopy(fig3_source) if path.name == "kems-010-richter-2007.yaml" else original(path)
    ))
    monkeypatch.setattr(binary_pot_battery, "_openimcc_gas_channels_and_omission_notices", gas_channels)
    monkeypatch.setattr(residue, "_make_residue_pressure_model", pressure_model)
    return state


@pytest.mark.engine_cache_off
@pytest.mark.parametrize("oxygen_only", [False, True], ids=["parents", "oxygen"])
def test_openimcc_midrun_omission_keeps_earlier_mass_loss_and_marks_lower_bound(
    r11_inputs, fig3_source, monkeypatch, oxygen_only,
):
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.diagnostic_helpers import binary_pot_battery
    from simulator.melt_backend import openimcc_bridge

    row, experiment = r11_inputs
    temperature = 2073.15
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
    channels = (
        ("Mg", ("MgO", 1.0, 0.5)),
        ("Ca", ("CaO", 1.0, 0.5)),
        ("O2", (None, 0.0, 1.0)),
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    monkeypatch.setattr(
        residue, "_initial_oxide_wt_percent", lambda sample, observation=None: {"MgO": 50.0, "CaO": 50.0}
    )
    monkeypatch.setattr(
        residue,
        "_mass_loss_thermal_segments",
        lambda _experiment, temperature, _duration: (
            temperature, 0.0, ((temperature, 120.0), (temperature + 20.0, 60.0))
        ),
    )
    state = SimpleNamespace(
        flags=(),
        extrapolated=False,
        pack_model_id="fixture-model",
        pack_version="fixture-version",
        pack_digest="fixture-digest",
        openimcc_version="fixture-openimcc",
        parent_oxide_activities={"MgO": 0.2, "CaO": 0.1},
        parent_oxides=("MgO", "CaO"),
        notices=("OpenIMCC omitted O2" if oxygen_only else "OpenIMCC omitted Ca gas",),
    )
    initial_engine_composition = None
    current_engine_composition = None
    current_engine_temperature = None
    omitted_compositions = []
    evaluated_temperatures = []

    def cached_state(composition, temperature, *_args, **_kwargs):
        nonlocal initial_engine_composition, current_engine_composition
        nonlocal current_engine_temperature
        current_engine_composition = tuple(
            sorted((str(oxide), float(amount)) for oxide, amount in composition.items())
        )
        current_engine_temperature = float(temperature)
        if initial_engine_composition is None:
            initial_engine_composition = current_engine_composition
        return state

    monkeypatch.setattr(residue, "_cached_isolated_openimcc_state", cached_state)

    def evaluate_gas(*_args, **_kwargs):
        evaluated_temperatures.append(current_engine_temperature)
        # At step 1, pO2≈0.648 bar and Mg/Ca≈0.124 Pa, O2≈0.065 Pa;
        # all exceed the 0.000133 Pa ceiling.
        pressures = {"Mg": 1.0e-6, "Ca": 1.0e-6, "O2": 1.0e-6}
        if oxygen_only and current_engine_composition != initial_engine_composition:
            pressures.pop("O2")
            return pressures
        if current_engine_temperature > temperature:
            # The engine returns Ca again at the second segment temperature,
            # but omits Mg there. Ca must remain omitted for this trajectory.
            pressures.pop("Mg")
            omitted_compositions.append(current_engine_composition)
        elif current_engine_composition != initial_engine_composition:
            pressures.pop("Ca")
            omitted_compositions.append(current_engine_composition)
        return pressures

    monkeypatch.setattr(
        openimcc_bridge,
        "evaluate_gas",
        evaluate_gas,
    )
    # The point and joint diagnostic arms build separate pressure models.
    # Tie omission to a composition change so each arm integrates its opening
    # state before Ca disappears.
    production_fluxes = residue._finite_step_fluxes
    step_fluxes = []

    def capture_step_fluxes(terms, *args, **kwargs):
        rates = production_fluxes(terms, *args, **kwargs)
        step_fluxes.append((float(kwargs["temperature_K"]), rates))
        return rates

    monkeypatch.setattr(residue, "_finite_step_fluxes", capture_step_fluxes)

    result = residue.predict_mass_loss_fraction(
        "openimcc",
        experiment,
        temperature_K=temperature,
        source_document=fig3_source,
        observation=row,
    )
    omission = json.loads(result.engine_metadata["below_threshold_omissions"])
    alpha_loss = json.loads(result.engine_metadata["alpha_assumed_contributions"])
    first_segment_fluxes = [
        rates for at_K, rates in step_fluxes if at_K == pytest.approx(temperature)
    ]
    second_segment_fluxes = [
        rates for at_K, rates in step_fluxes if at_K == pytest.approx(temperature + 20.0)
    ]

    assert result.mass_loss_fraction > 0.0
    # No preheat or unconfigured parents. Losing oxygen stops both parents,
    # while losing Ca alone leaves Mg active until the second segment.
    interval = json.loads(result.engine_metadata["loss_interval"])
    first, last = json.loads(result.engine_metadata["trajectory"])
    assert interval["lower"] == pytest.approx(result.mass_loss_fraction)
    assert interval["upper"] == pytest.approx(1.0)
    assert interval["comparable"] is False
    assert last["mass_loss_fraction_bounds"][1] == interval["upper"]
    assert last["residue_yield_fraction_bounds"][0] == pytest.approx(0.0)
    assert first_segment_fluxes and first_segment_fluxes[0]["Ca"] > 0.0
    if oxygen_only:
        assert omission["trajectory_truncation_by_trajectory"]["point"]["step"] == 2
        assert first["mass_loss_fraction_bounds"][1] == pytest.approx(1.0)
        assert first["mass_loss_fraction"] == last["mass_loss_fraction"]
        return
    assert first["mass_loss_fraction"] < first["mass_loss_fraction_bounds"][1] < 1.0
    assert any(at_K > temperature for at_K in evaluated_temperatures)
    assert second_segment_fluxes == []
    assert omitted_compositions
    assert all(
        composition != initial_engine_composition
        for composition in omitted_compositions
    )
    assert omission["engine_omitted_channels_by_parent"]["CaO"] == ["Ca"]
    target_refusal = residue._residue_engine_omitted_target_refusal(
        "CaO",
        omission["engine_omitted_channels_by_parent"],
        engine_notices=omission.get("engine_notice_texts", ()),
    )
    assert target_refusal is not None
    assert target_refusal.reason == "engine_omitted_channel:CaO"
    assert "Ca" in target_refusal.detail
    omission_reasons = [notice["reason"] for notice in omission["notices"]]
    assert all("LOWER BOUND" in reason for reason in omission_reasons)
    assert any("step 2" in reason and "t = 60 s" in reason for reason in omission_reasons)
    assert any("step 3" in reason and "t = 120 s" in reason for reason in omission_reasons)
    assert omission["engine_omitted_first_by_channel"]["Ca"] == {
        "step": 2,
        "time_s": pytest.approx(60.0),
    }
    assert omission["engine_omitted_first_by_channel"]["Mg"] == {
        "step": 3,
        "time_s": pytest.approx(120.0),
    }
    assert alpha_loss["channels"]["Ca"]["contribution_kg"] > 0.0
    assert alpha_loss["channels"]["Ca"]["fraction_of_point"] > 0.0

    # Richter projects the same cached trajectory onto different oxide rows.
    context = score_module.load_score_context(sources=(row.source_id,))
    targets = {
        ref.identity.species.formula: ref
        for ref in context.observations.values()
        if ref.experiment_id == row.experiment_id
        and quantity_token(ref.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
    }
    monkeypatch.setattr(residue, "predict_mass_loss_fraction", lambda *a, **kw: result)
    cache = {}
    for formula in ("CaO", "MgO"):
        projected = score_module._richter_residue_prediction(
            context, targets[formula], Engine.OPENIMCC, cache
        )
        assert projected.value is None
        assert projected.refusal_reason is RefusalReason.ATTEMPTED_UNAVAILABLE
        assert projected.refusal_detail["reason"] == f"engine_omitted_channel:{formula}"


@pytest.mark.engine_cache_off
@pytest.mark.parametrize(
    "scenario", ("preheat_notice", "point_recorded_zero", "preheat_truncated")
)
def test_mass_loss_omissions_stay_on_their_trajectory(
    scenario, r11_inputs, fig3_source, monkeypatch,
):
    import sys
    from types import ModuleType, SimpleNamespace

    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind
    from simulator.battery.records import Notice
    from simulator.diagnostic_helpers import binary_pot_battery

    row, experiment = r11_inputs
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
    channels = (
        ("Mg", ("MgO", 1.0, 0.5)),
        ("O2", (None, 0.0, 1.0)),
    )
    monkeypatch.setattr(
        binary_pot_battery,
        "_openimcc_gas_channels_and_omission_notices",
        lambda *_args: (channels, ()),
    )
    monkeypatch.setattr(
        residue, "_initial_oxide_wt_percent", lambda sample, observation=None: {"MgO": 100.0}
    )
    monkeypatch.setattr(
        residue,
        "_mass_loss_thermal_segments",
        lambda _experiment, _temperature, _duration: (
            1800.0, 60.0, ((2000.0, 60.0),)
        ),
    )
    monkeypatch.setattr(residue, "_mass_loss_sourced_alphas", lambda *_args: {})
    trajectory_order = []

    def pressure_model_factory(
        engine,
        gas_channels,
        gas_pack,
        *,
        temperature_K,
        total_pressure_Pa,
        engine_metadata,
        engine_flags,
        missing_channels_reason,
        caller,
        floor_inversion_diagnostics=None,
        target_formula=None,
        omission_trajectory=None,
        defer_omission_commit=False,
    ):
        trajectory_order.append(omission_trajectory)

        def pressure_model(_inventory, _logp):
            return {"Mg": 1.0, "O2": 1.0}

        pressure_model.engine = "openimcc"
        pressure_model.engine_available_channels = {"Mg", "O2"}
        pressure_model.engine_omitted_channels = omission_trajectory.omitted_channels
        pressure_model.engine_omitted_channels_by_parent = (
            omission_trajectory.omitted_channels_by_parent
        )
        pressure_model.engine_omitted_first_by_channel = (
            omission_trajectory.first_by_channel
        )
        pressure_model.engine_notice_texts = omission_trajectory.engine_notice_texts
        pressure_model.engine_omission_notices = omission_trajectory.omission_notices
        if scenario == "point_recorded_zero" and len(trajectory_order) == 2:
            omission_trajectory.omitted_channels.update({"Mg", "O2"})
            omission_trajectory.omitted_channels_by_parent["MgO"].add("Mg")
            omission_trajectory.first_by_channel.update(
                {"Mg": {"step": 1}, "O2": {"step": 1}}
            )
            pressure_model.engine_available_channels.clear()
        if len(trajectory_order) == 1:
            omission_trajectory.omission_notices.append(
                Notice(
                    kind=NoticeKind.INPUT_OMITTED,
                    affected_quantities=(Quantity.RESIDUE_COMPONENT_COMPOSITION,),
                    reason="preheat-only OpenIMCC omission; total mass loss is a LOWER BOUND",
                    origin="engine:openimcc",
                )
            )
        pressure_model._residue_omission_trajectory = omission_trajectory
        return pressure_model

    monkeypatch.setattr(
        residue, "_make_residue_pressure_model", pressure_model_factory
    )
    point_loss_kg = 1.0e-8 * residue._formula_terms("MgO")[1]
    corner_calls = 0

    def corner_bounds(*_args, **_kwargs):
        nonlocal corner_calls
        corner_calls += 1
        if corner_calls == 1:
            return {"Mg": 0.005 * point_loss_kg}, {
                "pO2_low_bar": 1.0e-6,
                "pO2_high_bar": 1.0e-5,
                "inventory_capped_channels": [],
            }
        return {}, {"omitted_after_flux": True}

    if scenario == "preheat_truncated":
        monkeypatch.setattr(residue, "_mass_loss_corner_bounds", corner_bounds)

    def integrate_geometry(inventory, active_channels, pressure_model, **kwargs):
        if scenario == "preheat_truncated" and len(trajectory_order) == 1:
            on_step = kwargs["on_step"]
            on_step(dict(inventory), active_channels, 0.01, 30.0)
            trajectory = pressure_model._residue_omission_trajectory
            trajectory.has_flux = True
            trajectory.truncated = True
            trajectory.omitted_channels.update({"Mg", "O2"})
            trajectory.omitted_channels_by_parent["MgO"].add("Mg")
            trajectory.first_by_channel.update(
                {"Mg": {"step": 2}, "O2": {"step": 2}}
            )
            pressure_model.engine_available_channels.clear()
            on_step(dict(inventory), active_channels, 0.01, 30.0)
        return SimpleNamespace(
            inventory_mol=dict(inventory),
            evaporated_mol=(
                {"Mg": 0.0}
                if pressure_model.engine_omitted_channels
                else {"Mg": 1.0e-8}
            ),
            refusal=None,
        )

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate_geometry)

    if scenario == "point_recorded_zero":
        with pytest.raises(ResidueInventoryRefusal) as refused:
            residue.predict_mass_loss_fraction(
                "openimcc",
                experiment,
                temperature_K=2000.0,
                source_document=fig3_source,
                observation=row,
            )
        assert refused.value.reason == "engine_omitted_all_channels"
        return

    if scenario == "preheat_truncated":
        prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
        assert prediction.value is None
        assert prediction.refusal_reason is RefusalReason.UNDERDETERMINED_APPARATUS
        assert prediction.execution.state is ExecutionState.NOT_PROBED
        detail = json.loads(prediction.refusal_detail["detail"])
        assert detail["preheat_bound_incomplete_due_to_omission"] is True
        assert detail["preheat_bound_lower_fraction"] == pytest.approx(0.005)
        assert any(
            notice.kind is NoticeKind.INPUT_OMITTED
            and "preheat_bound_incomplete_due_to_omission" in notice.reason
            for notice in prediction.notices
        )
        return

    result = residue.predict_mass_loss_fraction(
        "openimcc", experiment, temperature_K=2000.0,
        source_document=fig3_source, observation=row,
    )
    payload = json.loads(result.engine_metadata["below_threshold_omissions"])
    bound = json.loads(result.engine_metadata["mass_loss_bound"])

    assert len(trajectory_order) == 3
    assert payload["notices"] == []
    assert "preheat-only" in payload["notices_by_trajectory"]["preheat"][0]["reason"]
    assert "preheat-only" in bound["preheat_arm_omission_notices"][0]["reason"]
    scored_point_notices = score_module._residue_omission_notices(
        result.engine_metadata["below_threshold_omissions"], Quantity.MASS_LOSS_FRACTION
    )
    assert not any("preheat-only" in notice.reason for notice in scored_point_notices)


def test_mass_loss_corner_bounds_types_an_all_omitted_total() -> None:
    import simulator.battery.residue as residue

    def pressure_model(_inventory, _logp):
        return {}

    pressure_model.engine = "openimcc"
    pressure_model.engine_omitted_channels = {"Fe", "O2"}
    pressure_model.engine_notice_texts = {"OpenIMCC returned no gas keys"}

    with pytest.raises(residue.ResidueInventoryRefusal) as refused:
        residue._mass_loss_corner_bounds(
            {"FeO": 1.0},
            (),
            pressure_model,
            unsourced=(),
            temperature_K=2000.0,
            area_m2=1.0e-4,
            duration_s=60.0,
        )

    assert refused.value.reason == "engine_omitted_all_channels"
    assert "LOWER BOUND" in refused.value.detail
    assert "Fe" in refused.value.detail and "O2" in refused.value.detail


def test_mass_loss_corner_bounds_refuses_an_unreported_flux_channel(monkeypatch) -> None:
    import simulator.battery.residue as residue

    # A neutral parent gas keeps this bound on the provider-rate path instead
    # of the inventory cap used for a supplier-free divergent releaser.
    channels = (
        residue.ResidueChannel("FeO", "FeO", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def pressure_model(_inventory, logp):
        p_o2 = 10.0**logp
        return {"FeO": 1.0e-5, "O2": 1.0e5 * p_o2}

    monkeypatch.setattr(residue, "_finite_step_fluxes", lambda *_args, **_kwargs: {})
    with pytest.raises(residue.ResidueInventoryRefusal) as refused:
        residue._mass_loss_corner_bounds(
            {"FeO": 1.0},
            channels,
            pressure_model,
            unsourced=("FeO",),
            temperature_K=2000.0,
            area_m2=1.0e-4,
            duration_s=60.0,
        )
    assert refused.value.reason == "residue_flux_channel_missing"
    assert "FeO" in refused.value.detail


def test_mass_loss_corner_refuses_absent_sourced_zero_alpha() -> None:
    from simulator.battery.residue import (
        ResidueChannel, ResidueInventoryRefusal, _mass_loss_corner_bounds,
    )

    with pytest.raises(ResidueInventoryRefusal) as exc:
        _mass_loss_corner_bounds(
            {"FeO": 1.0},
            (
                ResidueChannel("Fe", "Fe", "FeO", 0.0, "printed zero alpha"),
                ResidueChannel("O2", "O2", None, 1.0, "oxygen coproduct"),
            ),
            lambda inventory, logp: {"O2": 1.0e5 * 10.0**logp},
            unsourced=(), temperature_K=2000.0, area_m2=1.0e-4,
            duration_s=60.0, include_sourced=True,
        )
    assert exc.value.reason == "channel_missing"
    assert exc.value.detail == "Fe"


def test_mass_loss_corner_does_not_request_flux_for_sourced_zero_alpha() -> None:
    from simulator.battery.residue import ResidueChannel, _mass_loss_corner_bounds

    channels = (
        ResidueChannel("Fe", "Fe", "FeO", 0.0, "printed zero alpha"),
        ResidueChannel("O2", "O2", None, 1.0, "oxygen coproduct"),
    )

    def pressure_model(_inventory, logp):
        p_o2 = 10.0**logp
        return {"Fe": 1.0e-8 / math.sqrt(p_o2), "O2": 1.0e5 * p_o2}

    bounds, _corners = _mass_loss_corner_bounds(
        {"FeO": 1.0},
        channels,
        pressure_model,
        unsourced=(),
        temperature_K=2000.0,
        area_m2=1.0e-4,
        duration_s=60.0,
        include_sourced=True,
    )

    assert bounds == {}


def test_mass_loss_preheat_corner_keeps_prior_flux_after_complete_omission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    pressure_model = None

    def pressures(inventory, logp):
        if inventory["FeO"] < 1.0:
            pressure_model.engine_omitted_channels.update({"Fe", "O2"})
            pressure_model.engine_omitted_channels_by_parent["FeO"].add("Fe")
            pressure_model.engine_notice_texts.add(
                "OpenIMCC omitted the remaining preheat channels"
            )
            return {}
        p_o2 = 10.0**logp
        return {"Fe": 1.0e-6 * p_o2**-0.5 * 100_000.0,
                "O2": 1.0e-6 * p_o2 * 100_000.0}

    pressure_model = pressures
    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = None
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_notice_texts = set()
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda terms, *_args, **_kwargs: {
            term.source.species: 1.0e-15
            for term in terms
            if term.source.parent_oxide is not None
        },
    )
    corner_bounds = []

    def measure_preheat_corner(inventory, active_channels, area_m2, duration_s):
        bounds, _diagnostic = residue._mass_loss_corner_bounds(
            inventory,
            active_channels,
            pressure_model,
            unsourced=("Fe",),
            temperature_K=2000.0,
            area_m2=area_m2,
            duration_s=duration_s,
        )
        corner_bounds.append(bounds)

    result = residue._hashimoto_integrate_geometry(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_K=2000.0,
        duration_s=120.0,
        steps=2,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
        on_step=measure_preheat_corner,
    )

    assert result.refusal is None
    assert result.evaporated_mol["Fe"] > 0.0
    assert corner_bounds[0]["Fe"] > 0.0
    assert corner_bounds[1] == {}
    assert pressure_model.engine_omitted_first_by_channel["Fe"]["step"] == 2


def test_mass_loss_preheat_corner_does_not_resolve_after_oxygen_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def pressure_model(_inventory, logp):
        pressures = {
            "Fe": 1.0e-8 * 10.0 ** (-logp / 2.0),
            "O2": 1.0e-8 * 10.0**logp,
        }
        if pressure_model._residue_step_context["step"] > 1:
            pressures.pop("O2")
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = None
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture drops O2 on step 2"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()
    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        lambda terms, *_args, **_kwargs: {
            term.source.species: 1.0e-15
            for term in terms
            if term.source.species == "Fe"
        },
    )
    corner_bounds = []

    def measure_preheat_corner(inventory, active_channels, area_m2, duration_s):
        bounds, diagnostics = residue._mass_loss_corner_bounds(
            inventory,
            active_channels,
            pressure_model,
            unsourced=("Fe",),
            temperature_K=2000.0,
            area_m2=area_m2,
            duration_s=duration_s,
        )
        corner_bounds.append((bounds, diagnostics))

    result = residue._hashimoto_integrate_geometry(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_K=2000.0,
        duration_s=120.0,
        steps=2,
        geometry_policy_id="sphere_constant",
        initial_area_m2=1.0e-4,
        on_step=measure_preheat_corner,
    )

    trajectory = pressure_model._residue_omission_trajectory
    assert result.refusal is None
    assert result.evaporated_mol["Fe"] > 0.0
    assert corner_bounds[0][0]["Fe"] > 0.0
    assert corner_bounds[1] == ({}, {"omitted_after_flux": True})
    assert trajectory.truncated
    assert trajectory.truncation_reason == (
        "residue_trajectory_truncated_oxygen_channels_missing"
    )
    assert "LOWER BOUND" in pressure_model.engine_omission_notices[0].reason
    assert "trajectory truncated because" in pressure_model.engine_omission_notices[0].reason


def test_finite_step_fluxes_keeps_a_provider_recorded_zero(monkeypatch) -> None:
    import simulator.battery.residue as residue

    class ZeroFluxProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                    "zero_net_evaporation_flux": {"Fe": 0.0},
                },
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", ZeroFluxProvider
    )
    terms = residue._channel_terms(
        (
            residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        )
    )

    fluxes = residue._finite_step_fluxes(
        terms,
        {"FeO": 1.0},
        temperature_K=2000.0,
        area_m2=1.0e-4,
        pressures_Pa={"Fe": 1.0, "O2": 0.0},
        include_below_threshold=True,
    )

    assert fluxes == {"Fe": 0.0}


@pytest.mark.parametrize(
    ("returned", "active_parents", "has_flux", "buffered", "expected"),
    (
        ({"Fe", "O2"}, {"Fe"}, False, False, "CONTINUE"),
        ({"Fe"}, {"Fe"}, False, False, "OXYGEN_MISSING_REFUSE"),
        ({"Fe"}, {"Fe"}, True, False, "OXYGEN_TRUNCATION"),
        ({"Fe"}, {"Fe"}, True, True, "CONTINUE"),
        (set(), {"Fe"}, False, False, "OMITTED_NO_FLUX_REFUSE"),
        (set(), {"Fe"}, True, False, "OMITTED_AFTER_FLUX"),
        # Returned oxygen can still carry loss after all parents exhaust.
        ({"Fe", "O2"}, set(), True, False, "CONTINUE"),
        ({"O2"}, {"Fe"}, True, False, "CONTINUE"),
    ),
)
def test_residue_step_classifier_uses_returned_active_parent_channels(
    returned, active_parents, has_flux, buffered, expected
) -> None:
    import simulator.battery.residue as residue

    assert residue._classify_residue_step(
        returned, active_parents, has_flux, buffered=buffered
    ) == expected


@pytest.mark.parametrize(
    ("buffered_fO2_log", "expected_truncated"),
    ((None, True), (-10.0, False)),
)
def test_finite_step_oxygen_omission_respects_buffered_boundary(
    monkeypatch, buffered_fO2_log, expected_truncated
) -> None:
    import simulator.battery.residue as residue

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O", "O", None, 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    def pressure_model(_inventory, logp):
        pressures = {"Fe": 1.0e-8 * 10.0 ** (-logp / 2.0)}
        if pressure_model._residue_step_context["step"] == 1:
            pressures["O"] = 1.0e-8 * 10.0 ** (logp / 2.0)
            pressures["O2"] = 1.0e-8 * 10.0**logp
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = None
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture drops O2 at step 2"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = residue._ResidueOmissionTrajectory()

    flux_steps: list[int] = []

    def finite_step_fluxes(terms, *_args, **_kwargs):
        flux_steps.append(pressure_model._residue_step_context["step"])
        return {
            "Fe": 1.0e-15
            for term in terms
            if term.source.species == "Fe"
        }

    monkeypatch.setattr(
        residue,
        "_finite_step_fluxes",
        finite_step_fluxes,
    )

    result = residue.integrate_residue_inventory(
        {"FeO": 1.0e-3},
        channels,
        pressure_model,
        temperature_K=2073.0,
        duration_s=0.02,
        area_evolution_m2=(1.0e-4, 1.0e-4),
        buffered_fO2_log=buffered_fO2_log,
    )

    assert result.evaporated_mol["Fe"] > 0.0
    assert pressure_model._residue_omission_trajectory.truncated is expected_truncated
    assert (2 in flux_steps) is not expected_truncated
    if expected_truncated:
        assert result.residue_mol["FeO"] < 1.0e-3
        assert pressure_model._residue_omission_trajectory.truncation_reason == (
            "residue_trajectory_truncated_oxygen_channels_missing"
        )
    else:
        assert result.residue_mol["FeO"] < 1.0e-3


def test_finite_step_fluxes_excludes_and_reports_a_positive_below_threshold_rate(
    monkeypatch,
) -> None:
    import simulator.battery.residue as residue

    class BelowThresholdFluxProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                },
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", BelowThresholdFluxProvider
    )
    terms = residue._channel_terms(
        (
            residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
            residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
        )
    )

    below_threshold_rates: dict[str, float] = {}
    fluxes = residue._finite_step_fluxes(
        terms,
        {"FeO": 1.0},
        temperature_K=2000.0,
        area_m2=1.0e-4,
        pressures_Pa={"Fe": 1.0, "O2": 0.0},
        include_below_threshold=True,
        include_subthreshold_fluxes=False,
        subthreshold_rates_kg_hr_out=below_threshold_rates,
    )

    assert fluxes == {}
    assert below_threshold_rates == {"Fe": 8.5e-14}


def test_residue_integrator_discloses_excluded_below_threshold_mass_bound(
    monkeypatch,
) -> None:
    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind

    class BelowThresholdFluxProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                },
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", BelowThresholdFluxProvider
    )
    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    trajectory = residue._ResidueOmissionTrajectory()

    def pressure_model(_inventory, _logp):
        return {"Fe": 1.0, "O2": 1.0}

    pressure_model._residue_omission_trajectory = trajectory
    result = residue.integrate_residue_inventory(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_K=2000.0,
        duration_s=60.0,
        area_evolution_m2=(1.0e-4,),
        buffered_fO2_log=-10.0,
    )

    assert result.residue_mol["FeO"] == 1.0
    assert result.evaporated_mol == {}
    assert len(trajectory.below_threshold_flux_omission_notices) == 1
    notice = trajectory.below_threshold_flux_omission_notices[0]
    assert notice.kind is NoticeKind.INPUT_OMITTED
    assert notice.origin == "provider:builtin_hkl:below_threshold_flux_excluded"
    assert "total mass loss is a LOWER BOUND" in notice.reason
    disclosure = json.loads(
        notice.reason.split("by species=", 1)[1].split(
            "; reported total mass loss", 1
        )[0]
    )
    expected_bound_kg = (
        8.5e-14
        / residue._SECONDS_PER_HOUR
        * 60.0
        * residue._channel_terms(channels)[0].oxide_per_product_kg
    )
    assert disclosure["Fe"]["records"][0]["rate_kg_hr"] == 8.5e-14
    assert disclosure["Fe"]["integrated_parent_mass_bound_kg"] == pytest.approx(
        expected_bound_kg
    )
    geometry_records = residue._below_threshold_flux_notice_records_by_geometry(
        {"sphere_shrinking": trajectory}
    )
    scored_geometry_notices = score_module._residue_geometry_omission_notices(
        geometry_records, Quantity.RESIDUE_COMPONENT_COMPOSITION
    )
    assert len(scored_geometry_notices) == 1
    assert "sensitivity geometry=sphere_shrinking" in scored_geometry_notices[0].reason
    mass_loss_payload = json.dumps(
        {
            "notices": [
                {
                    "kind": notice.kind.value,
                    "reason": notice.reason,
                    "origin": notice.origin,
                }
            ]
        }
    )
    scored_mass_loss_notices = score_module._residue_omission_notices(
        mass_loss_payload, Quantity.MASS_LOSS_FRACTION
    )
    assert len(scored_mass_loss_notices) == 1
    assert scored_mass_loss_notices[0].affected_quantities == (
        Quantity.MASS_LOSS_FRACTION,
    )


def test_residue_integrator_accepts_bound_callback_with_subthreshold_rate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import simulator.battery.residue as residue

    positive_rates = []

    class BelowThresholdFluxProvider:
        def dispatch(self, _request):
            positive_rates.append(8.5e-14)
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                },
            )

    class PressureProvider:
        def pressures(self, _inventory, _logp):
            return {"Fe": 1.0, "O2": 1.0}

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", BelowThresholdFluxProvider
    )
    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    result = residue.integrate_residue_inventory(
        {"FeO": 1.0},
        channels,
        PressureProvider().pressures,
        temperature_K=2000.0,
        duration_s=60.0,
        area_evolution_m2=(1.0e-4,),
        buffered_fO2_log=-10.0,
    )

    assert result.residue_mol["FeO"] == 1.0
    assert result.evaporated_mol == {}
    assert positive_rates and positive_rates[0] > 0.0


def test_residue_integrator_consumes_a_provider_recorded_zero(monkeypatch) -> None:
    import simulator.battery.residue as residue
    from types import SimpleNamespace

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )

    class RecordedZeroProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                    "zero_net_evaporation_flux": {"Fe": 0.0},
                },
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", RecordedZeroProvider
    )
    trajectory = residue._ResidueOmissionTrajectory()

    def pressure_model(_inventory, _logp):
        return {"Fe": 1.0, "O2": 1.0}

    pressure_model._residue_omission_trajectory = trajectory
    result = residue.integrate_residue_inventory(
        {"FeO": 1.0},
        channels,
        pressure_model,
        temperature_K=2000.0,
        duration_s=60.0,
        area_evolution_m2=(1.0e-4,),
        buffered_fO2_log=-10.0,
    )

    assert result.evaporated_mol == {}
    assert result.residue_mol["FeO"] == 1.0
    assert not trajectory.has_flux
    assert trajectory.below_threshold_flux_omission_notices == []


def test_finite_integrator_refuses_later_empty_response_after_recorded_zero(
    monkeypatch,
) -> None:
    import simulator.battery.residue as residue

    class RecordedZeroProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={
                    "evaporation_flux_kg_hr": {},
                    "below_threshold_evaporation_flux": {
                        "fluxes_kg_hr": {"Fe": 8.5e-14}
                    },
                    "zero_net_evaporation_flux": {"Fe": 0.0},
                },
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", RecordedZeroProvider
    )
    responses = []
    trajectory = residue._ResidueOmissionTrajectory()

    def pressure_model(_inventory, _logp):
        context = getattr(pressure_model, "_residue_step_context", {})
        step = context.get("step", 1)
        pressures = {"Fe": 1.0, "O2": 1.0} if step == 1 else {}
        responses.append((step, set(pressures)))
        return pressures

    pressure_model.engine = "openimcc"
    pressure_model.engine_available_channels = {"Fe", "O2"}
    pressure_model.engine_omitted_channels = set()
    pressure_model.engine_omitted_channels_by_parent = {"FeO": set()}
    pressure_model.engine_omitted_first_by_channel = {}
    pressure_model.engine_notice_texts = {"fixture omitted all channels at step 2"}
    pressure_model.engine_omission_notices = []
    pressure_model._residue_omission_trajectory = trajectory

    with pytest.raises(residue.ResidueInventoryRefusal) as refused:
        residue.integrate_residue_inventory(
            {"FeO": 1.0},
            (
                residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
                residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
            ),
            pressure_model,
            temperature_K=2000.0,
            duration_s=60.0,
            area_evolution_m2=(1.0e-4, 1.0e-4),
            buffered_fO2_log=-10.0,
        )

    assert refused.value.reason == "engine_omitted_all_channels"
    assert any(step == 1 and keys == {"Fe", "O2"} for step, keys in responses)
    assert (2, set()) in responses
    assert not trajectory.has_flux


def test_residue_integrator_flags_a_flux_provider_skipped_channel(monkeypatch) -> None:
    import simulator.battery.residue as residue
    from types import SimpleNamespace

    channels = (
        residue.ResidueChannel("Fe", "Fe", "FeO", 1.0, "fixture"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "fixture"),
    )
    class SkippedFluxProvider:
        def dispatch(self, _request):
            return SimpleNamespace(
                status="ok",
                diagnostic={"evaporation_flux_kg_hr": {}},
            )

    monkeypatch.setattr(
        residue, "BuiltinEvaporationFluxProvider", SkippedFluxProvider
    )

    with pytest.raises(residue.ResidueInventoryRefusal) as refused:
        residue.integrate_residue_inventory(
            {"FeO": 1.0},
            channels,
            lambda _inventory, _logp: {"Fe": 1.0, "O2": 1.0},
            temperature_K=2000.0,
            duration_s=60.0,
            area_evolution_m2=(1.0e-4,),
            buffered_fO2_log=-10.0,
        )

    assert refused.value.reason == "residue_flux_channel_missing"
    assert "Fe" in refused.value.detail


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sourced_r11_integrates_schedule_and_exposes_bounds(
    r11_inputs, prescribed_pressure_engine,
):
    row, experiment = r11_inputs
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None, prediction.refusal_detail
    # Independent continuous-law integration of the prescribed pressure fixture,
    # the printed alpha, the two source ramps/holds and shrinking area. Its
    # 0.1% tolerance covers the documented 60 s finite inventory intervals.
    assert float(prediction.value) == pytest.approx(0.013952648580481508, rel=1e-3)
    notices = [notice.reason for notice in prediction.notices]
    bound = json.loads(next(note.removeprefix("mass_loss_bound:") for note in notices
                            if note.startswith("mass_loss_bound:")))
    assert 0 < bound["bound_fraction"] <= 0.01
    assert bound["preheat_bound_kg"] > 0
    assert bound["point_loss_kg"] == pytest.approx(float(prediction.value) * 0.0001904)
    assert bound["bound_kg"] == bound["preheat_bound_kg"]
    # This prescribed engine supplies Mg and oxygen only. The retained
    # oxides cannot be interpreted as measured zero flux.
    missing = prediction.refusal_detail["not_modelled"]
    assert set(missing["initial_mass_kg"]) == {"Al2O3", "CaO", "SiO2"}
    assert missing["initial_wt_pct"] == pytest.approx(
        88.51885188518851, abs=1e-12
    )
    assert missing["initial_mol_pct"] == pytest.approx(
        82.76760260607855, abs=1e-12
    )
    loss_interval = prediction.refusal_detail["loss_interval"]
    assert loss_interval["width"] == pytest.approx(
        (sum(missing["initial_mass_kg"].values()) + bound["preheat_bound_kg"]) / 0.0001904
    )
    assert loss_interval["comparable"] is False
    # The fixture's vacuum joint diagnostic exceeds 1%; it cannot gate this
    # healthy sourced point whose preheat envelope is below the threshold.
    assert (bound["joint_arm_loss_kg_non_gating"] - bound["point_loss_kg"]
            > 0.01 * bound["point_loss_kg"])
    assert bound["uncertainty_clause"] == "bulk mass-loss uncertainty not stated by source"
    assert any("approximate printed duration" in note and "excluded from point loss" in note
               for note in notices)
    assert any(note.startswith("alpha_extrapolated:") for note in notices)
    oxygen_note = next(note for note in notices
                       if note.startswith("mass_loss_oxygen_escape_assumption:"))
    assert "alpha_O=1.0; alpha_O2=1.0" in oxygen_note
    assert "not independently sourced" in oxygen_note
    assert "sensitivity:" in oxygen_note
    assert all(p == pytest.approx(0.00013332236842105263)
               for p in prescribed_pressure_engine["pressures"])


@pytest.mark.engine_cache_off
def test_parentless_oxygen_keeps_fully_sourced_mass_loss_unflagged(
    r11_inputs, prescribed_pressure_engine, monkeypatch,
):
    import simulator.battery.residue as residue

    row, experiment = r11_inputs
    # The fixture supplies sourced Mg and parentless O2; use the Mg fit's
    # printed in-domain temperature without ramp or preheat segments.
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda _exp, temp, duration: (
        temp, 0.0, ((temp, duration),),
    ))
    original_prediction = residue._predict_mass_loss_fraction_after_duration
    engine_results = []

    def capture_prediction(*args, **kwargs):
        result = original_prediction(*args, **kwargs)
        engine_results.append(result)
        return result

    monkeypatch.setattr(
        residue, "_predict_mass_loss_fraction_after_duration", capture_prediction,
    )

    def assert_oxygen_is_coproduct(prediction):
        assert prediction.value is not None, prediction.refusal_detail
        assert flagged_strata(prediction.notices) == ()
        oxygen = next(
            record for record in prediction.refusal_detail["alpha_by_channel"]
            if record["channel"] == "O2"
        )
        assert oxygen["alpha_value"] == 1.0
        assert oxygen["alpha_assumed"] is False
        assert oxygen["alpha_source"] == (
            "declared unity oxygen escape; stoichiometric coproduct"
        )
        assert not any(
            notice.kind is NoticeKind.UNVERIFIED_APPARATUS
            and "channel=O2" in notice.reason
            for notice in prediction.notices
        )
        assert any(
            notice.kind is NoticeKind.FALLBACK
            and notice.reason.startswith("mass_loss_oxygen_escape_assumption:")
            for notice in prediction.notices
        )

    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert_oxygen_is_coproduct(prediction)
    assumed = json.loads(engine_results[-1].engine_metadata[
        "alpha_assumed_contributions"
    ])
    assert "O2" not in assumed["channels"]

    def reclassify_oxygen_as_unsourced(*args, **kwargs):
        result = original_prediction(*args, **kwargs)
        metadata = dict(result.engine_metadata)
        records = json.loads(metadata["alpha_by_channel"])
        oxygen = next(record for record in records if record["channel"] == "O2")
        oxygen["alpha_assumed"] = True
        oxygen["alpha_source"] = "assumed evaporation alpha=1.0; not measured"
        metadata["alpha_by_channel"] = json.dumps(records, sort_keys=True)
        assumed = json.loads(metadata["alpha_assumed_contributions"])
        assumed["channels"]["O2"] = {
            "contribution_kg": 0.0,
            "fraction_of_point": 0.0,
        }
        metadata["alpha_assumed_contributions"] = json.dumps(assumed, sort_keys=True)
        flags = set(result.engine_flags)
        flags.add("mass_loss_alpha_assumed_unity:O2")
        return replace(
            result,
            engine_flags=tuple(sorted(flags)),
            engine_metadata=metadata,
        )

    with monkeypatch.context() as mutation:
        mutation.setattr(
            residue,
            "_predict_mass_loss_fraction_after_duration",
            reclassify_oxygen_as_unsourced,
        )
        mutated = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
        with pytest.raises(AssertionError):
            assert_oxygen_is_coproduct(mutated)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_full_prediction_refuses_non_negligible_unsourced_channel(
    r11_inputs, prescribed_pressure_engine, monkeypatch,
):
    import simulator.battery.residue as residue

    row, experiment = r11_inputs
    prescribed_pressure_engine["unsourced_ca"] = True
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda _exp, temp, duration: (
        temp, 0.0, ((temp, duration),),
    ))
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None, prediction.refusal_detail
    ca = next(
        record for record in prediction.refusal_detail["alpha_by_channel"]
        if record["channel"] == "Ca"
    )
    assert ca["alpha_value"] == 1.0
    assert ca["alpha_assumed"] is True
    assert any(
        notice.kind is NoticeKind.UNVERIFIED_APPARATUS and "channel=Ca" in notice.reason
        for notice in prediction.notices
    )
    assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(prediction.notices)


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
@pytest.mark.parametrize("gases", [("Ca",), ("Ca", "Ca2")],
                         ids=["single-gas", "shared-parent-gases"])
def test_inventory_ceiling_is_shared_across_steps_segments_preheat_and_gases(
    gases, prescribed_pressure_engine, fig3_source, r11_inputs, monkeypatch,
):
    import simulator.battery.residue as residue
    from simulator.accounting.formulas import parse_formula
    from simulator.battery.enums import ValueKind
    from simulator.battery.records import State, Value
    from simulator.diagnostic_helpers import binary_pot_battery

    row, experiment = r11_inputs
    # One mol of CaO, with its mass from the production formula resolver,
    # independently of the corner helper or its per-step substitutions.
    ceiling = float(parse_formula("CaO").molar_mass_kg_per_mol())
    mass = replace(experiment.sample.mass_kg, state=State.of(
        Value(ValueKind.POINT, point=Decimal(str(ceiling)))
    ))
    experiment = replace(experiment, sample=replace(experiment.sample, mass_kg=mass))
    channels = [(name, ("CaO", 1 if name == "Ca" else 2, -0.5 if name == "Ca" else -1.0))
                for name in gases] + [("O2", (None, 0.0, 1.0))]
    monkeypatch.setattr(binary_pot_battery, "_openimcc_gas_channels_and_omission_notices",
                        lambda *_: (channels, ()))
    monkeypatch.setattr(
        residue, "_initial_oxide_wt_percent", lambda *_args, **_kwargs: {"CaO": 100.0}
    )
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda *_: (
        1173.15, 120.0, ((2073.15, 120.0), (2073.15, 120.0)),
    ))
    # Positive pressures place the high root inside the existing bracket.
    # Both gases diverge at the supplier-free maximizing corner, where the
    # parent inventory cap must hold regardless of the returned rate size.
    monkeypatch.setattr(residue, "_make_residue_pressure_model", lambda *_, **__: (
        lambda _inventory, logp: {"Ca": 1e-25 / (10.0**logp)**0.5,
                                  "Ca2": 1e-40 / 10.0**logp, "O2": 1e5 * 10.0**logp}
    ))
    integrations = []
    original = residue._hashimoto_integrate_geometry

    def integrate(*args, **kwargs):
        if "on_step" in kwargs:
            integrations.append((kwargs["geometry_policy_id"], kwargs["steps"], kwargs["duration_s"]))
        result = original(*args, **kwargs)
        assert result.inventory_mol == {"CaO": 1.0}
        assert result.evaporated_mol == {}
        return result

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", integrate)
    prediction = residue.predict_mass_loss_fraction(
        "openimcc", experiment, temperature_K=2073.15,
        source_document=fig3_source, observation=row,
    )
    assert not json.loads(prediction.engine_metadata["loss_interval"])["comparable"]
    bound = json.loads(prediction.engine_metadata["mass_loss_bound"])
    assert integrations == [("sphere_constant", 2, 120.0)]
    assert bound["bound_kg"] == pytest.approx(ceiling, rel=1e-14, abs=0.0)
    assert bound["inventory_capped_channels"] == list(gases)
    cap = bound["inventory_bound_kg_by_parent"]["CaO"]
    assert cap["uncapped_bound_kg"] == pytest.approx(2 * len(gases) * ceiling, rel=1e-14, abs=0.0)
    assert cap["ceiling_kg"] == cap["applied_bound_kg"] == ceiling
    assert bound["preheat_bound_kg"] == pytest.approx(ceiling)
    assert sum(bound["preheat_bound_kg_by_channel"].values()) == pytest.approx(ceiling)


def test_real_r11_corner_bounds_reach_gate(
    fig3_source, r11_inputs, monkeypatch
):
    import simulator.battery.residue as residue

    pytest.importorskip("openimcc")
    row, experiment = r11_inputs
    original = score_module.load_yaml
    monkeypatch.setattr(score_module, "load_yaml", lambda path: (
        deepcopy(fig3_source) if path.name == "kems-010-richter-2007.yaml" else original(path)
    ))
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None, prediction
    bound_notice = next(
        notice for notice in prediction.notices
        if notice.reason.startswith("mass_loss_bound:")
    )
    bound = json.loads(bound_notice.reason.removeprefix("mass_loss_bound:"))
    assert 0 < bound["bound_fraction"] <= 0.01
    assert bound["point_loss_kg"] > 0.0
    assert bound["corner_ordering_verified"]
    assert bound["corner_steps"] > 0
    assert bound["preheat_bound_kg_by_channel"]["AlO2"] > 0.0
    assert bound["preheat_bound_kg"] > 0.0
    assert bound["joint_arm_loss_kg_non_gating"] is not None

    def alpha_assumption_disclosures(row_prediction):
        alpha_notices = [
            notice for notice in row_prediction.notices
            if notice.kind is NoticeKind.UNVERIFIED_APPARATUS
            and notice.reason.startswith("apparatus_unverified:evaporation_alpha_assumed_unity;")
        ]
        assert alpha_notices
        assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(row_prediction.notices)
        assert all("; disclosure=" in notice.reason for notice in alpha_notices)
        return [
            json.loads(notice.reason.split("; disclosure=", 1)[1])
            for notice in alpha_notices
        ]

    disclosures = alpha_assumption_disclosures(prediction)
    alpha_loss = disclosures[0]["total_assumed_alpha_contribution_kg"]
    alpha_fraction = disclosures[0]["total_assumed_alpha_fraction_of_point"]
    one_sided_range = disclosures[0]["one_sided_range_kg"]
    # Premise: this field sums parent-oxide mass attributed to channels using
    # assumed alpha=1 on the actual point trajectory; the independent corner
    # and preheat rectangle are excluded. Algebra: C = Σ(n_evap × mol oxide /
    # mol gas × kg oxide/mol), and the one-sided interval is [L-C, L]. Units
    # are mol × kg/mol = kg. The Studio receipt gives L=7.426127593303316e-5 kg
    # and C=2.3355563984650746e-6 kg, so C/L≈3.145%; [L-C,L]≈[7.19257e-5,
    # 7.42613e-5] kg. This is below the old 2.54355e-6 kg independent corner.
    # rel=1e-10 allows binary64 summation roundoff while distinguishing those
    # physically different quantities by over 8%.
    expected_point_loss_kg = 7.426127593303316e-5
    expected_alpha_loss_kg = 2.3355563984650746e-6
    assert bound["point_loss_kg"] == pytest.approx(expected_point_loss_kg, rel=1e-10)
    assert alpha_loss == pytest.approx(expected_alpha_loss_kg, rel=1e-10)
    assert alpha_fraction == pytest.approx(
        expected_alpha_loss_kg / expected_point_loss_kg, rel=1e-10
    )
    assert sum(disclosure["channel_contribution_kg"] for disclosure in disclosures) == pytest.approx(
        alpha_loss
    )
    assert all(
        disclosure["channel_fraction_of_point"]
        == pytest.approx(disclosure["channel_contribution_kg"] / bound["point_loss_kg"])
        for disclosure in disclosures
    )
    assert one_sided_range[1] == pytest.approx(bound["point_loss_kg"])
    assert one_sided_range[0] == pytest.approx(bound["point_loss_kg"] - alpha_loss)
    assert all(
        disclosure["total_assumed_alpha_contribution_kg"] == pytest.approx(alpha_loss)
        and disclosure["total_assumed_alpha_fraction_of_point"] == pytest.approx(alpha_fraction)
        and disclosure["one_sided_range_kg"] == pytest.approx(one_sided_range)
        for disclosure in disclosures
    )

    original_prediction = residue._predict_mass_loss_fraction_after_duration

    def dropped_alpha_contribution(*args, **kwargs):
        result = original_prediction(*args, **kwargs)
        metadata = dict(result.engine_metadata)
        metadata.pop("alpha_assumed_contributions", None)
        return replace(result, engine_metadata=metadata)

    with monkeypatch.context() as mutation:
        mutation.setattr(
            residue, "_predict_mass_loss_fraction_after_duration", dropped_alpha_contribution,
        )
        mutated_prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
        assert mutated_prediction.value is not None, mutated_prediction.refusal_detail
        with pytest.raises(AssertionError):
            alpha_assumption_disclosures(mutated_prediction)


def test_pressure_ceiling_uses_net_flux_and_preserves_equilibrium_guard(fig3_source):
    from simulator.battery.oxygen_balance import _VacuumOxygenChannel, _solve_vacuum_oxygen_balance

    alpha = _mass_loss_sourced_alphas(
        SimpleNamespace(experiment_id="work::experiment::cai-r-11"), fig3_source, 2073.15
    )["Mg"]["alpha"]
    channels = (
        _VacuumOxygenChannel("Mg", 0.024305, 0.0, 1.0, -0.5, alpha, "Richter Fig. 3"),
        _VacuumOxygenChannel("O2", 0.031998, 2.0, 0.0, 1.0, 1.0, "coproduct"),
    )
    result = _solve_vacuum_oxygen_balance(
        lambda logp: {"Mg": 0.001 / (10.0**logp)**0.5, "O2": 100000.0 * 10.0**logp},
        channels, temperature_K=2073.15, background_pressure_Pa=0.00013332236842105263,
    )
    # Independent cubic obtained from 2*J_O2=J_Mg with the same finite
    # bulk-pressure ceiling on each channel; equilibrium Peq stays unmodified.
    assert result.pO2_bar == pytest.approx(8.139284836170614e-7, rel=1e-10)
    assert 2 * result.channel_fluxes_mol_m2_s["O2"] == pytest.approx(
        result.channel_fluxes_mol_m2_s["Mg"], rel=1e-9
    )
    with pytest.raises(ValueError, match="exponent mismatch"):
        _solve_vacuum_oxygen_balance(
            lambda logp: {"Mg": 0.001 / (10.0**logp)**0.4, "O2": 100000.0 * 10.0**logp},
            channels, temperature_K=2073.15,
            background_pressure_Pa=0.00013332236842105263,
        )


def test_non_negligible_preheat_is_not_mislabelled_missing_alpha():
    from simulator.battery.residue import _mass_loss_bound_gate

    with pytest.raises(ResidueInventoryRefusal) as failure:
        _mass_loss_bound_gate(0.02, 1.0, None, preheat_bound_kg=0.02)
    assert failure.value.reason == "preheat_bound_not_negligible"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_stated_bulk_uncertainty_keeps_side_by_side_even_below_one_percent(
    r11_inputs, prescribed_pressure_engine, monkeypatch,
):
    from simulator.battery.enums import UncertaintyKind
    from simulator.battery.records import Uncertainty
    import simulator.battery.residue as residue

    row, experiment = r11_inputs
    # The prescribed engine models Mg only. Al2O3, CaO and SiO2 would widen
    # the interval with no sigma at all, so this fixture is MgO alone: sigma
    # is what decides comparable.
    monkeypatch.setattr(
        residue, "_initial_oxide_wt_percent", lambda *_args, **_kwargs: {"MgO": 100.0}
    )
    unstated = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert unstated.value is not None, unstated.refusal_detail
    assert unstated.refusal_detail["not_modelled"]["initial_mass_kg"] == {}
    assert unstated.refusal_detail["loss_interval"]["comparable"] is True
    # Synthetic uncertainty tests the stated branch; Richter itself states none.
    stated_row = replace(row, uncertainty=Uncertainty(
        kind=UncertaintyKind.PRINTED, verbatim="synthetic absolute fraction 1e-9",
        value=Decimal("1e-9"), basis="absolute_fraction_of_initial_mass",
    ))
    prediction = predict_with_engine(
        Engine.OPENIMCC, stated_row, experiment=experiment
    )
    assert prediction.value is not None, prediction.refusal_detail
    assert prediction.refusal_detail["loss_interval"]["comparable"] is False
    detail = json.loads(next(
        n.reason.removeprefix("mass_loss_bound:") for n in prediction.notices
        if n.reason.startswith("mass_loss_bound:")
    ))
    assert detail["fraction_clause_passed"] is True
    assert detail["uncertainty_clause_passed"] is False


@pytest.mark.parametrize("form,alpha_hex,sigma_hex", [
    ({"gamma_o": 143, "E_J_per_mol": 121000, "R_J_per_mol_K": 8.314,
      "E_uncertainty_J_per_mol": 53000},
     ("0x1.eec3fbf5ff535p-5", "0x1.b818c322ef810p-4", "0x1.698b064c7fb81p-3"),
     ("0x1.a4f3c23ed36b9p-3", "0x1.5aad7e22815d5p-2", "0x1.0923fc8a275e8p-1")),
    ({"c0": 25.3, "E_J_per_mol": 92000},
     ("0x1.19d9db6ff80cbp-4", "0x1.b4be9afd749d5p-4", "0x1.3e87259e3b9b5p-3"), None),
    ({"A": 0.52, "B_K": 1000, "gamma_o": 143, "E_J_per_mol": 121000},
     ("0x1.38367f4e2cfeep-2", "0x1.44d18a45bd852p-2", "0x1.501774da11cc7p-2"), None),
])
def test_reproduction_arrhenius_numeric_pin_before_owner_move(form, alpha_hex, sigma_hex):
    from simulator.diagnostic_helpers.extract_reproduction import _literature_alpha_points

    # Golden binary outputs captured before moving the existing evaluator.
    points, reason, drops = _literature_alpha_points(SimpleNamespace(
        values={"alpha_form": form}, T_range_K=(1873.15, 2173.15),
    ))
    assert reason is None and drops == []
    assert [p["T_K"] for p in points] == [1873.15, 2023.15, 2173.15]
    for i, point in enumerate(points):
        assert point["alpha"] == float.fromhex(alpha_hex[i])
        assert point["sigma"] == (None if sigma_hex is None else float.fromhex(sigma_hex[i]))
        assert point["T_provenance"] == "alpha_form_synthetic"
        assert point["series_name"] == "alpha_form"


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_small_unsourced_bound_passes_without_entering_point_loss(
    r11_inputs, prescribed_pressure_engine,
):
    row, experiment = r11_inputs
    sourced_only = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    prescribed_pressure_engine.update(unsourced_ca=True, ca_coefficient=1e-10)
    small_bound = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert sourced_only.value is not None, sourced_only.refusal_detail
    assert small_bound.value is not None, small_bound.refusal_detail
    assert FLAGGED_STRATUM_UNVERIFIED_APPARATUS in flagged_strata(small_bound.notices)
    bound = json.loads(next(n.reason.removeprefix("mass_loss_bound:") for n in small_bound.notices
                            if n.reason.startswith("mass_loss_bound:")))
    assert bound["point_loss_kg"] == pytest.approx(float(small_bound.value) * 0.0001904)
    ca = next(
        record for record in small_bound.refusal_detail["alpha_by_channel"]
        if record["channel"] == "Ca"
    )
    assert ca["alpha_assumed"] is True
    assert ca["alpha_value"] == 1.0
    assert bound["corner_ordering_verified"]
    assert bound["corner_steps"] > 0
    assert bound["joint_arm_loss_kg_non_gating"] is not None
    assert bound["bound_kg"] == pytest.approx(bound["preheat_bound_kg"])


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_preheat_rectangle_changes_only_bound_not_point_loss(
    r11_inputs, prescribed_pressure_engine, monkeypatch,
):
    import simulator.battery.residue as residue

    row, experiment = r11_inputs
    original = residue._mass_loss_thermal_segments
    first = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)

    def shorter_bound(*args):
        maximum, _duration, segments = original(*args)
        return maximum, 60.0, segments

    # Perturb only the bound duration; the documented point schedule is identical.
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", shorter_bound)
    shorter = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert first.value is not None, first.refusal_detail
    assert shorter.value is not None, shorter.refusal_detail
    assert first.value == shorter.value
    bounds = [json.loads(next(n.reason.removeprefix("mass_loss_bound:") for n in p.notices
                             if n.reason.startswith("mass_loss_bound:"))) for p in (first, shorter)]
    assert bounds[0]["point_loss_kg"] == bounds[1]["point_loss_kg"]
    assert bounds[0]["preheat_bound_kg"] == pytest.approx(60 * bounds[1]["preheat_bound_kg"])
    assert bounds[0]["bound_kg"] > bounds[1]["bound_kg"]


def test_positive_bound_with_zero_point_loss_refuses():
    from simulator.battery.residue import _mass_loss_bound_gate

    with pytest.raises(ResidueInventoryRefusal) as failure:
        _mass_loss_bound_gate(1e-9, 0.0, None, preheat_bound_kg=1e-9)
    detail = json.loads(failure.value.detail)
    assert failure.value.reason == "preheat_bound_not_negligible"
    assert detail["point_loss_kg"] == 0.0
    assert detail["bound_fraction"] is None
    assert detail["fraction_clause_passed"] is False
    assert _mass_loss_bound_gate(0, 0, None, preheat_bound_kg=0)["bound_fraction"] == 0


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_mass_loss_keeps_provider_recorded_omission_on_produced_and_refused_predictions(
    monkeypatch, fig3_source, r11_inputs,
):
    """A proved below-threshold channel stays on the mass-loss result and refusal."""
    import sys
    from types import ModuleType

    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind
    from simulator.diagnostic_helpers import binary_pot_battery

    row, experiment = r11_inputs
    temperature_K = float(score_module.temperature_of(row.identity))
    package = ModuleType("openimcc")
    package.load_gas_datapack = lambda: object()
    monkeypatch.setitem(sys.modules, "openimcc", package)
    original_yaml = score_module.load_yaml
    monkeypatch.setattr(score_module, "load_yaml", lambda path: (
        deepcopy(fig3_source) if path.name == "kems-010-richter-2007.yaml" else original_yaml(path)
    ))
    segment_temperatures = (1173.15, 1673.15, 2073.15)
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda *_args: (
        segment_temperatures[0], 1.0e-3,
        tuple((temperature, 60.0) for temperature in segment_temperatures[1:]),
    ))
    monkeypatch.setattr(binary_pot_battery, "_new_internal_analytical_core", lambda: object())
    state = {"missing": ()}

    def adapter(**kwargs):
        logp = float(kwargs["fO2_log"])
        computed = 1e-30 * float(kwargs["temperature_C"])
        return SimpleNamespace(
            vapor_pressures_Pa={"Mg": 0.001 / (10.0**logp)**0.5},
            diagnostics={
                "vapor_pressure_diagnostic": {
                    "below_reporting_threshold_omissions": {
                        "Al": {
                            "species": "Al",
                            "reporting_threshold_Pa": 1e-15,
                            "computed_pressure_Pa": computed,
                            "field": "vapor_pressure_Pa",
                            "pressure_rail": "metal",
                        },
                    },
                },
            },
        )

    def gas_channels(*_args):
        channels = [
            ("Mg", ("MgO", 1.0, -0.5)),
            ("Al", ("Al2O3", 0.5, -0.75)),
            ("O2", (None, 0.0, 1.0)),
        ]
        channels.extend(state["missing"])
        return tuple(channels), ()

    monkeypatch.setattr(
        binary_pot_battery, "_internal_analytical_vapor_pressure_adapter", adapter,
    )
    monkeypatch.setattr(
        binary_pot_battery, "_openimcc_gas_channels_and_omission_notices", gas_channels,
    )

    def assert_omission(notice, computed):
        assert notice.kind is NoticeKind.INPUT_OMITTED
        assert notice.affected_quantities == (Quantity.MASS_LOSS_FRACTION,)
        assert notice.origin == "Knudsen residue pressure adapter"
        assert notice.reason.startswith("Al ")
        assert "1e-15" in notice.reason
        assert f"{computed!r}" in notice.reason
        assert "vapor_pressure_Pa" in notice.reason
        assert "metal" in notice.reason
        assert (
            "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
            in notice.reason
        )

    expected_preheat_computed = 1e-30 * (segment_temperatures[0] - 273.15)
    expected_point_computed = {
        1e-30 * (temperature - 273.15)
        for temperature in segment_temperatures[1:]
    }
    result = residue.predict_mass_loss_fraction(
        "internal-analytical", experiment, temperature_K=temperature_K,
        source_document=fig3_source, observation=row,
    )
    payload = json.loads(result.engine_metadata["below_threshold_omissions"])
    recorded = {
        record["computed_pressure_Pa"] for record in payload["records"]["Al"]
    }
    assert recorded == expected_point_computed
    preheat_recorded = {
        record["computed_pressure_Pa"]
        for record in payload["records_by_trajectory"]["preheat"]["Al"]
    }
    assert preheat_recorded == {expected_preheat_computed}
    assert payload["records"]["Al"][0]["species"] == "Al"
    assert payload["records"]["Al"][0]["reporting_threshold_Pa"] == 1e-15
    assert payload["records"]["Al"][0]["provenance"] == (
        "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
    )
    produced = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment,
    )
    assert produced.execution.state.value == "produced"
    assert produced.value is not None, produced.refusal_detail
    produced_omissions = [
        notice for notice in produced.notices
        if notice.kind is NoticeKind.INPUT_OMITTED
    ]
    assert {
        computed for computed in expected_point_computed
        for notice in produced_omissions
        if f"{computed!r}" in notice.reason
    } == expected_point_computed
    for notice in produced_omissions:
        matched = next(
            computed for computed in expected_point_computed
            if f"{computed!r}" in notice.reason
        )
        assert_omission(notice, matched)

    state["missing"] = (("Zr", ("ZrO2", 1.0, -1.0)),)
    with pytest.raises(ResidueInventoryRefusal) as failure:
        residue.predict_mass_loss_fraction(
            "internal-analytical", experiment, temperature_K=temperature_K,
            source_document=fig3_source, observation=row,
        )
    assert failure.value.reason == "residue_pressure_channels_missing"
    assert failure.value.detail == "Zr"
    preheat_computed = expected_preheat_computed
    # Both segments failed before contributing to the accepted point.
    assert failure.value.notices == ()
    refused_payload = json.loads(failure.value.below_threshold_omissions)
    assert refused_payload["records"] == {}
    assert refused_payload["records_by_trajectory"]["point"]["Al"][0][
        "computed_pressure_Pa"
    ] == 1e-30 * (segment_temperatures[1] - 273.15)
    assert (
        refused_payload["records_by_trajectory"]["preheat"]["Al"][0][
            "computed_pressure_Pa"
        ]
        == preheat_computed
    )
    assert refused_payload["records_by_trajectory"]["preheat"]["Al"][0][
        "provenance"
    ] == (
        "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
    )
    refused = predict_with_engine(
        Engine.INTERNAL_ANALYTICAL, row, experiment=experiment,
    )
    assert refused.value is None
    assert refused.refusal_detail["reason"] == "residue_pressure_channels_missing"
    assert refused.refusal_detail["detail"] == "Zr"
    refused_omissions = [
        notice for notice in refused.notices
        if notice.kind is NoticeKind.INPUT_OMITTED
    ]
    assert refused_omissions == []
    scored_payload = json.loads(refused.refusal_detail["below_threshold_omissions"])
    refused_records = scored_payload["records_by_trajectory"]["preheat"]["Al"]
    assert refused_records[0]["species"] == "Al"
    assert refused_records[0]["reporting_threshold_Pa"] == 1e-15
    assert refused_records[0]["computed_pressure_Pa"] == preheat_computed
    assert refused_records[0]["provenance"] == (
        "BuiltinVaporPressureProvider.below_reporting_threshold_omissions"
    )


@pytest.mark.parametrize("failure_type", ("refusal", "nonconvergence"))
def test_refused_mass_loss_point_uses_only_point_trajectory_notices(
    failure_type, monkeypatch, r11_inputs,
):
    import simulator.battery.residue as residue
    from simulator.battery.enums import NoticeKind

    row, experiment = r11_inputs
    payload = json.dumps({
        "notices": [{
            "kind": NoticeKind.INPUT_OMITTED.value,
            "reason": "point trajectory omission",
            "origin": "engine:openimcc",
        }],
        "notices_by_trajectory": {
            "preheat": [{
                "kind": NoticeKind.INPUT_OMITTED.value,
                "reason": "preheat-only omission",
                "origin": "engine:openimcc",
            }],
            "point": [{
                "kind": NoticeKind.INPUT_OMITTED.value,
                "reason": "point trajectory omission",
                "origin": "engine:openimcc",
            }],
            "joint": [{
                "kind": NoticeKind.INPUT_OMITTED.value,
                "reason": "joint-only omission",
                "origin": "engine:openimcc",
            }],
        },
    })

    def refuse(*_args, **_kwargs):
        if failure_type == "refusal":
            error = residue.ResidueInventoryRefusal(
                "residue_oxygen_balance_failed", "fixture refusal"
            )
        else:
            error = residue.ResidueEngineNonconvergence(
                "openimcc", "fixture nonconvergence"
            )
        error.below_threshold_omissions = payload
        raise error

    monkeypatch.setattr(residue, "predict_mass_loss_fraction", refuse)
    monkeypatch.setattr(score_module, "load_yaml", lambda _path: {})
    monkeypatch.setattr(
        residue, "_mass_loss_schedule_preset", lambda experiment, *_args: experiment
    )

    prediction = score_module._predict_mass_loss_with_residue(
        Engine.OPENIMCC,
        row.identity,
        "mass_loss_fraction",
        (),
        experiment,
        row,
    )

    omissions = [
        notice for notice in prediction.notices
        if notice.kind is NoticeKind.INPUT_OMITTED
    ]
    assert len(omissions) == 1
    assert omissions[0].reason == "point trajectory omission"
    assert omissions[0].affected_quantities == (Quantity.MASS_LOSS_FRACTION,)
