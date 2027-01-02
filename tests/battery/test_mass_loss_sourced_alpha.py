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
from simulator.battery.enums import Engine, NoticeKind, Quantity
from simulator.battery.migrate import LITERATURE, Migrator
from simulator.battery.residue import ResidueInventoryRefusal, _experiment_alpha_fits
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
    document = {
        "source_id": "kems-010-richter-2007", "species": {},
        "extraction": {"starting_melt_families": {"all": ["type_B_CMAS"]}},
    }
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
    fits = _experiment_alpha_fits(experiment, fig3_source, 2073.15)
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
    fits = _experiment_alpha_fits(experiment, fig3_source, temperature)
    assert all(fit["extrapolated"] is extrapolated for fit in fits.values())


@pytest.mark.parametrize("local_id,document_present", [("cai-r-7", True), ("cai-r-11", False)])
def test_absent_or_inapplicable_fits_keep_d204(fig3_source, local_id, document_present):
    experiment = SimpleNamespace(experiment_id=f"work::experiment::{local_id}")
    assert _experiment_alpha_fits(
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

    fits = _experiment_alpha_fits(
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

    balances = []
    original = residue._solve_vacuum_oxygen_balance

    def record_balance(*args, **kwargs):
        balance = original(*args, **kwargs)
        balances.append(balance)
        return balance

    monkeypatch.setattr(residue, "_solve_vacuum_oxygen_balance", record_balance)
    result = integrate_residue_inventory(
        inventory, channels, pressure, temperature_K=1183.15,
        duration_s=60.0, area_evolution_m2=(9.13e-5,),
    )
    assert result.pO2_bar_by_step == (0.0,)
    # The MgO loss is below one ulp of the inventory but is still carried as gas.
    assert balances[0].channel_fluxes_mol_m2_s["MgO"] == pytest.approx(
        3.711994573534765e-18, rel=1e-10, abs=0.0
    )
    assert balances[0].channel_fluxes_mol_m2_s["O"] == 0.0
    assert balances[0].channel_fluxes_mol_m2_s["O2"] == 0.0
    assert result.evaporated_mol["MgO"] == pytest.approx(
        3.711994573534765e-18 * 9.13e-5 * 60, rel=1e-9, abs=0
    )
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
        lambda *_pressure_args: {"Na": 1.0, "Fe": 1.0, "O2": 1.0}
    ))
    integration_channels = []

    def integrate(inventory, channels, *_args, **_kwargs):
        integration_channels.append({channel.species: channel for channel in channels})
        return SimpleNamespace(
            refusal=None,
            inventory_mol=dict(inventory),
            evaporated_mol={channel.species: 0.0 for channel in channels},
            exhaustion_notices=(),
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

    original_alpha_resolver = residue._experiment_alpha_fits

    def wrong_temperature_point(experiment_arg, document, temperature_K, **kwargs):
        if temperature_K == 1473.15:
            point = original_alpha_resolver(experiment_arg, document, 1673.15)["Na"]
            return {"Na": point}
        return original_alpha_resolver(experiment_arg, document, temperature_K, **kwargs)

    with monkeypatch.context() as mutation:
        mutation.setattr(residue, "_experiment_alpha_fits", wrong_temperature_point)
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
    alpha = _experiment_alpha_fits(experiment, fig3_source, 2073.15)["Mg"]["alpha"]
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
        if state.get("include_sio"):
            channels.insert(1, ("SiO", ("SiO2", 1.0, -0.5)))
        if state.get("include_fe"):
            channels.insert(1, ("Fe", ("FeO", 1.0, -0.5)))
        if state["unsourced_ca"]:
            channels.insert(1, ("Ca", ("CaO", 1.0, -0.5)))
        return tuple(channels), ()

    def pressure_model(_engine, _channels, _pack, **kwargs):
        at = kwargs["temperature_K"]
        state["pressures"].append(kwargs["total_pressure_Pa"])

        def pressure(_inventory, logp):
            p = 10.0**logp
            if state.get("flux_pin"):
                partial = 0.001 / p**0.5
                return {"Mg": partial, "SiO": partial, "Fe": partial, "O2": 100000.0 * p}
            factor = (at / 2073.15)**20
            return {"Mg": 0.00001 * factor / p**0.5, "O2": 100000.0 * p,
                    "SiO": 0.000001 * factor / p**0.5,
                    "Ca": state["ca_coefficient"] * factor / p**0.5}
        return pressure

    original = score_module.load_yaml
    monkeypatch.setattr(score_module, "load_yaml", lambda path: (
        deepcopy(fig3_source) if path.name == "kems-010-richter-2007.yaml" else original(path)
    ))
    monkeypatch.setattr(binary_pot_battery, "_openimcc_gas_channels_and_omission_notices", gas_channels)
    monkeypatch.setattr(residue, "_make_residue_pressure_model", pressure_model)
    return state


# engine_cache_off: patches an engines/melt_backend/openimcc solve dependency the outer double check does not see.
@pytest.mark.engine_cache_off
def test_sourced_r11_integrates_schedule_and_exposes_bounds(
    historical_residue_alphas,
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
    # Positive pressures place the high root inside the existing bracket but
    # below the flux reporting threshold. Both gases diverge at the
    # supplier-free maximizing corner.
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
        debit = sum(result.evaporated_mol.get(gas, 0) * (1 if gas == "Ca" else 2) for gas in gases)
        if kwargs["background_pressure_Pa"]:
            assert debit == 0
        else:
            assert debit > 0
        assert args[0]["CaO"] - result.inventory_mol["CaO"] == pytest.approx(
            debit, abs=2 * math.ulp(1.0)
        )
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
    historical_residue_alphas,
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
    # are mol × kg/mol = kg. The OpenIMCC 9afdd1d5 Studio run on cedd8b5569
    # gives C/L≈3.161% and [L-C,L]≈[7.08691e-5, 7.31827e-5] kg.
    # C is below the old 2.54355e-6 kg independent corner.
    # rel=1e-10 allows binary64 summation roundoff while distinguishing those
    # physically different quantities by over 8%.
    expected_point_loss_kg = 7.318266290353814e-5
    expected_alpha_loss_kg = 2.3135710869426063e-6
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

    alpha = _experiment_alpha_fits(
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
def test_mass_loss_uses_tiny_pressure_and_refuses_missing_channel(
    monkeypatch, fig3_source, r11_inputs,
):
    import sys
    from types import ModuleType

    import simulator.battery.residue as residue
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
        return SimpleNamespace(
            vapor_pressures_Pa={"Mg": 0.001 * 10**(-0.5 * logp), "Al": 1e-30 * 10**(-0.75 * logp)},
            diagnostics={},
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

    from simulator.physical_constants import GAS_CONSTANT

    integrate = residue.integrate_residue_inventory
    debits = []

    def check_al(inventory, channels, pressure, **kwargs):
        result = integrate(inventory, channels, pressure, **kwargs)
        if not kwargs.get("background_pressure_Pa"):
            alpha = next(c.alpha for c in channels if c.species == "Al")
            mass = residue._formula_terms("Al")[1]
            p = 1e-30 * result.pO2_bar_by_step[0]**-0.75
            flux = alpha * p / math.sqrt(2 * math.pi * mass * GAS_CONSTANT * kwargs["temperature_K"])
            expected = flux * kwargs["area_evolution_m2"][0] * kwargs["duration_s"]
            # Depletion is negligible here. Allow 1 ppm for HKL constants.
            assert expected > 0
            assert result.evaporated_mol["Al"] == pytest.approx(expected, rel=1e-6, abs=0)
            debits.append(expected)
        return result

    monkeypatch.setattr(residue, "integrate_residue_inventory", check_al)
    produced = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment)
    assert produced.value is not None, produced.refusal_detail
    assert debits
    assert not any("below reporting threshold" in notice.reason for notice in produced.notices)

    state["missing"] = (("Ca", ("CaO", 1.0, -1.0)),)
    with pytest.raises(ResidueInventoryRefusal) as failure:
        residue.predict_mass_loss_fraction(
            "internal-analytical", experiment, temperature_K=temperature_K,
            source_document=fig3_source, observation=row,
        )
    assert failure.value.reason == "residue_pressure_channels_missing"
    assert failure.value.detail == "Ca"
    refused = predict_with_engine(Engine.INTERNAL_ANALYTICAL, row, experiment=experiment)
    assert refused.value is None
    assert refused.refusal_detail["reason"] == "residue_pressure_channels_missing"
    assert refused.refusal_detail["detail"] == "Ca"


def _frozen_lookups():
    # Pivot of all 335 lookup lines in FROZEN-alpha-table-v3-2027-01-01.csv
    # SHA256 3b5c775229b81ba8b0d9158c85f409d0fc78747aca8ed6513974edc0ef055850.
    import csv
    from pathlib import Path
    with Path(__file__).with_name("frozen_alpha_v3.csv").open() as stream:
        return list(csv.DictReader(stream))


def test_independent_rule_matches_frozen_alpha_v3():
    from simulator.battery.residue import _mass_loss_sourced_alphas

    rows = _frozen_lookups()
    assert len(rows) == 67
    for row in rows:
        document = score_module._literature_extract(row["source"])
        assert document["source_id"] == row["source"]
        experiment = SimpleNamespace(experiment_id=row["experiment"])
        fits = _mass_loss_sourced_alphas(
            experiment, document, float(row["T_K"]) if row["T_K"] != "?" else None,
            vacuum=row["gas"] == "vacuum", sample=row["experiment"],
        )
        for species in ("Mg", "SiO", "Ca", "Al", "Fe"):
            if row[species] == "none":
                assert species not in fits, row
                continue
            fit = fits[species]
            assert fit["alpha"] == pytest.approx(float(row[species]), abs=5e-8), row
            assert fit["band"] == pytest.approx(
                list(map(float, row[species + "_band"].split(" to "))), abs=5e-8
            ), row
            assert sorted(d["paper"] for d in fit["donors"]) == sorted(row["papers"].split())
            for donor in fit["donors"]:
                assert donor["held_distance_K"] == pytest.approx(float(row["held_K"] or 0))
                assert donor["pressure_model"]
                assert row["source"] not in donor["data_owners"]


def test_exclude_data_owner_and_carrier_even_when_the_family_matches(fig3_source, r11_inputs):
    from simulator.battery.residue import _mass_loss_method_for_prediction, _mass_loss_sourced_alphas
    from simulator.battery.records import Located, State

    row, experiment = r11_inputs
    document = score_module._literature_extract("wang-2001-solar-melt-evaporation-residues")
    owner = dict(document, source_id="kems-015-hashimoto-1983")
    assert not _mass_loss_sourced_alphas(experiment, owner, 2073.15, vacuum=True)
    sweep = Located(State.of(SimpleNamespace(species="H2")), None)
    gas_run = replace(experiment, pressure_environment=replace(
        experiment.pressure_environment, sweep_gas=sweep,
    ))
    decision = _mass_loss_method_for_prediction(gas_run, observation=row)
    assert not decision.vacuum_alpha
    assert any("declared vacuum conflicts with printed gas H2" in flag for flag in decision.flags)
    assert not _mass_loss_sourced_alphas(
        gas_run, fig3_source, 2073.15, vacuum=decision.vacuum_alpha
    )


@pytest.mark.engine_cache_off
def test_r11_literature_and_unity_restart_oxygen_balance(
    r11_inputs, prescribed_pressure_engine, monkeypatch,
):
    import simulator.battery.residue as residue

    row, experiment = r11_inputs
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda exp, t, duration: (
        t, 0.0, ((t, duration),),
    ))
    arms = {}
    pressure_model = residue._make_residue_pressure_model

    def tracked_pressure(*args, **kwargs):
        pressure = pressure_model(*args, **kwargs)
        pressure.flags = kwargs["engine_flags"]
        return pressure

    monkeypatch.setattr(residue, "_make_residue_pressure_model", tracked_pressure)
    integrate = residue._hashimoto_integrate_geometry

    def capture(inventory, channels, pressure, **kwargs):
        result = integrate(inventory, channels, pressure, **kwargs)
        if kwargs["background_pressure_Pa"]:
            alpha = next(c.alpha for c in channels if c.species == "Mg")
            arms[alpha] = (inventory, result)
            if alpha == 1.0:
                pressure.flags.add("openimcc_extrapolated")
        return result

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", capture)
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert set(arms) == {0.18, 1.0}
    upper = prediction.refusal_detail["alpha_one_upper_bound"]
    assert "openimcc_extrapolated" in upper["flags"]
    assert all(n.reason != "openimcc_extrapolated" for n in prediction.notices)
    assert arms[0.18][0] == arms[1.0][0]
    assert arms[0.18][1].pO2_steps != arms[1.0][1].pO2_steps
    for alpha, (_, result) in arms.items():
        assert result.evaporated_mol["O2"] == pytest.approx(result.evaporated_mol["Mg"] / 2)
        loss = result.evaporated_mol["Mg"] * residue._formula_terms("MgO")[1] / 0.0001904
        if alpha == 1.0:
            assert upper["mass_loss_fraction"] == pytest.approx(loss)
        else:
            assert float(prediction.value) == pytest.approx(loss)
    assert "richter_2002_table1_per_run_gamma_context" in prediction.coefficient_sources
    assert any("single source" in notice.reason for notice in prediction.notices)


@pytest.mark.parametrize("owners", [None, [], ["unregistered-work"]])
def test_bad_lineage_excludes_only_that_donor(owners):
    from simulator.battery.residue_alpha import _donors, independent_alphas

    fedkin = deepcopy(score_module._literature_extract("kems-005-fedkin-2006"))
    declaration = fedkin["extraction"]["alpha_donor"]
    if owners is None:
        del declaration["data_owners"]
    else:
        declaration["data_owners"] = owners
    inventory = _donors(
        (yaml.safe_dump(fedkin).encode(), (LITERATURE / "extracts/kems-037-richter-2002.yaml").read_bytes()),
        (LITERATURE / "works/ALIASES.yaml").read_bytes(),
    )
    target = score_module._literature_extract("wang-2001-solar-melt-evaporation-residues")
    flags = set()
    assert not independent_alphas(target, "", 2073.15, vacuum=True, inventory=inventory, flags=flags)
    assert any("data_owners" in flag for flag in flags)
    richter = score_module._literature_extract("kems-010-richter-2007")
    assert independent_alphas(richter, "", 2073.15, vacuum=True, inventory=inventory)["Mg"]["alpha"] == 0.18


def test_alias_cannot_supply_its_own_fit(fig3_source):
    from simulator.battery.residue_alpha import independent_alphas

    target = dict(fig3_source, source_id="richter-et-al-2007")
    fits = independent_alphas(target, "", 2173.15, vacuum=True)
    assert [d["paper"] for d in fits["Mg"]["donors"]] == ["kems-037-richter-2002"]


def test_changed_donor_invalidates_residue_key(tmp_path, monkeypatch):
    from simulator.battery import migrate
    from simulator.battery.residue_alpha import alpha_cache_key

    (tmp_path / "extracts").mkdir()
    (tmp_path / "works").mkdir()
    (tmp_path / "works/ALIASES.yaml").write_bytes((LITERATURE / "works/ALIASES.yaml").read_bytes())
    path = tmp_path / "extracts/declared.yaml"
    payload = (LITERATURE / "extracts/kems-005-fedkin-2006.yaml").read_text()
    path.write_text(payload)
    target = score_module._literature_extract("wang-2001-solar-melt-evaporation-residues")
    target = SimpleNamespace(provenance={"residue_alpha": {
        key: target["extraction"][key] for key in ("starting_melt_families", "run_phases")
    }})
    monkeypatch.setattr(migrate, "LITERATURE", tmp_path)
    before = alpha_cache_key(target)
    family = deepcopy(target)
    family.provenance["residue_alpha"]["starting_melt_families"]["all"] = ["forsteritic"]
    assert alpha_cache_key(family) != before
    phase = deepcopy(target)
    del phase.provenance["residue_alpha"]["run_phases"]["SC12"]
    assert alpha_cache_key(phase) != before
    path.write_text(payload.replace("alpha: 0.24", "alpha: 0.241", 1))
    assert alpha_cache_key(target) != before


def test_langmuir_without_printed_vacuum_gets_no_donor():
    from simulator.battery.enums import MethodToken
    from simulator.battery.residue import _mass_loss_method_for_prediction

    for method in (MethodToken.LANGMUIR_FREE_EVAPORATION, MethodToken.VACUUM_CHAMBER_PYROLYSIS):
        assert not _mass_loss_method_for_prediction(SimpleNamespace(method=method)).vacuum_alpha


def test_pumped_before_backfill_is_not_a_vacuum_run(r11_inputs):
    from simulator.battery.residue import _mass_loss_method_for_prediction
    from simulator.battery.records import Locator

    row, experiment = r11_inputs
    pressure = experiment.pressure_environment.total_pressure_Pa
    before = replace(pressure, locator=Locator(page=1, note="Pumped before filling with argon."))
    run = replace(experiment, pressure_environment=replace(
        experiment.pressure_environment, total_pressure_Pa=before,
    ))
    provenance = deepcopy(row.provenance)
    del provenance["residue_alpha"]["run_atmosphere"]
    decision = _mass_loss_method_for_prediction(run, observation=replace(row, provenance=provenance))
    assert not decision.vacuum_alpha
    assert any("run atmosphere not declared as vacuum" in flag for flag in decision.flags)


def test_unresolved_target_receives_no_fit(fig3_source):
    from simulator.battery.residue_alpha import independent_alphas

    flags = set()
    assert not independent_alphas(dict(fig3_source, source_id="unknown"), "", 2173.15,
                                  vacuum=True, flags=flags)
    assert any("unresolved target" in flag for flag in flags)


@pytest.mark.engine_cache_off
@pytest.mark.parametrize("notice", [
    "IsolatedOpenImccWorkerError (DomainError)",
    "residue_flux_alpha_fallback: Mg",
])
def test_unity_error_keeps_the_point_and_notice(r11_inputs, prescribed_pressure_engine, monkeypatch, notice):
    from simulator.battery import residue

    row, experiment = r11_inputs
    integrate = residue._hashimoto_integrate_geometry
    point = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)

    def fail_comparison(inventory, channels, *args, **kwargs):
        if any(c.species == "Mg" and c.alpha == 1.0 for c in channels):
            if notice.startswith("residue_flux_alpha_fallback:"):
                raise ResidueInventoryRefusal("residue_flux_alpha_fallback", "Mg")
            raise residue.IsolatedOpenImccWorkerError("DomainError", "comparison only")
        return integrate(inventory, channels, *args, **kwargs)

    monkeypatch.setattr(residue, "_hashimoto_integrate_geometry", fail_comparison)
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None and prediction.value == point.value
    assert "alpha_one_upper_bound" not in prediction.refusal_detail
    assert all("band" not in c for c in prediction.refusal_detail["alpha_by_channel"])
    assert any(notice in n.reason for n in prediction.notices)


@pytest.mark.engine_cache_off
def test_r11_ramp_resolves_sio_at_each_midpoint(r11_inputs, prescribed_pressure_engine):
    row, experiment = r11_inputs
    prescribed_pressure_engine["include_sio"] = True
    prediction = predict_with_engine(Engine.OPENIMCC, row, experiment=experiment)
    assert prediction.value is not None, prediction.refusal_detail
    curve = {round(record["temperature_K"], 2): record["alpha_value"]
             for record in prediction.refusal_detail["alpha_by_channel"] if record["channel"] == "SiO"}
    # 20 K steps on the second printed ramp, from 1673.15 to 2073.15 K.
    assert curve[1683.15] == pytest.approx(0.14)
    assert 0.14 < curve[1983.15] < curve[2063.15] < 0.17
    assert any("mass_loss_alpha_held: SiO" in n.reason for n in prediction.notices)


@pytest.mark.parametrize("source,expected", [
    ("wang-2001-solar-melt-evaporation-residues", {"all": [432, 16]}),
    ("kems-010-richter-2007", {"all": [204, 50]}),
    ("mendybaev-2013-fun-cai-evaporation", {"fun1": [56, 14], "fun2": [40, 10]}),
    ("ivanova-2018-spinel-rich-cai-evaporation", {"all": [32, 0]}),
])
def test_printed_vacuum_coverage_for_residues_and_yields(source, expected):
    from simulator.battery.residue import _mass_loss_method_for_prediction, _mass_loss_sourced_alphas
    from simulator.battery.residue_alpha import donor_pool

    migrator = Migrator()
    migrator._migrate_extract(LITERATURE / "extracts" / f"{source}.yaml")
    migrator.finalize()
    doc = score_module._literature_extract(source)
    pool = donor_pool()
    counts = {name: [0, 0] for name in expected}
    for row in migrator.result.observations.values():
        if quantity_token(row.identity) not in {Quantity.MASS_LOSS_FRACTION, Quantity.RESIDUE_COMPONENT_COMPOSITION}:
            continue
        assert row.provenance["residue_alpha"]["starting_melt_families"] == doc["extraction"]["starting_melt_families"]
        exp = migrator.result.experiments[row.experiment_id]
        pressure = score_module._located_run_pressure(row)
        if pressure is not None and not score_module._pressure_is_usable(exp.pressure_environment.total_pressure_Pa):
            exp = replace(exp, pressure_environment=replace(exp.pressure_environment, total_pressure_Pa=pressure))
        t = float(score_module.temperature_of(row.identity))
        decision = _mass_loss_method_for_prediction(exp, observation=row, temperature_K=t)
        sample = score_module._residue_sample_token(row)
        fits = _mass_loss_sourced_alphas(exp, doc, t, vacuum=decision.vacuum_alpha, sample=sample, inventory=pool)
        for species in ("Mg", "SiO"):
            assert 0 < fits[species]["alpha"] < 1, row.observation_id
        if source.startswith("wang") and t < 1800:
            assert fits["Mg"]["band"] == [0.09, 1.0], row.observation_id
        if source.startswith("mendybaev"):
            assert fits["Mg"]["alpha"] == pytest.approx(0.205 if "fun1" in row.experiment_id else 0.19076735)
        name = next(key for key in expected if key == "all" or key in row.experiment_id)
        counts[name][int(quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION)] += 1
    assert counts == expected


def test_vacuum_eligibility_and_transport_conflicts(r11_inputs, monkeypatch):
    from simulator.battery.enums import MethodToken
    from simulator.battery.records import Located, State, Value
    from simulator.battery.residue import _mass_loss_method_for_prediction
    from simulator.battery.score import _yield_alpha_cache_key

    row, experiment = r11_inputs
    provenance = deepcopy(row.provenance)
    del provenance["residue_alpha"]["run_atmosphere"]["locator"]["note"]
    row = replace(row, provenance=provenance)

    def decide(run):
        return _mass_loss_method_for_prediction(run, observation=row, temperature_K=2073.15)

    assert decide(experiment).vacuum_alpha
    film_run = replace(experiment, method=State.of(MethodToken.TGA))
    film = decide(film_run)
    assert _yield_alpha_cache_key(row, film_run)[1] == film
    assert film.regime == "gas_film" and not film.vacuum_alpha
    assert "mass_loss_alpha_ineligible: declared vacuum conflicts with gas_film transport" in film.flags

    mixture = SimpleNamespace(species=None, components=(SimpleNamespace(species="H2"),))
    sweep = Located(State.of(SimpleNamespace(species=None, alternatives=(mixture,))), row.locator)
    other = replace(experiment, pressure_environment=replace(experiment.pressure_environment, sweep_gas=sweep))
    assert _yield_alpha_cache_key(row, other) != _yield_alpha_cache_key(row, experiment)
    decision = decide(other)
    assert not decision.vacuum_alpha
    assert "mass_loss_alpha_ineligible: declared vacuum conflicts with printed gas H2" in decision.flags

    flow = Located(State.of(Value.point_of("375")), row.locator)
    streaming = replace(row, point_conditions={**(row.point_conditions or {}), "gas_flow_rate_cm3_min": flow})
    decision = _mass_loss_method_for_prediction(experiment, observation=streaming, temperature_K=2073.15)
    assert not decision.vacuum_alpha
    assert any("declared vacuum conflicts with printed gas with a printed flow" in flag for flag in decision.flags)

    # Transport must remain in the key even when the donor key is absent.
    del provenance["residue_alpha"]["starting_melt_families"]
    row = replace(row, provenance=provenance)
    no_method = replace(experiment, method=None)
    monkeypatch.setattr("simulator.battery.residue._mass_loss_vacuum_printed", lambda *_: True)
    vacuum_key = _yield_alpha_cache_key(row, no_method)
    monkeypatch.setattr("simulator.battery.residue._mass_loss_vacuum_printed", lambda *_: False)
    film_key = _yield_alpha_cache_key(row, no_method)
    assert vacuum_key[0] is film_key[0] is None
    assert vacuum_key != film_key
    assert vacuum_key[1].vacuum_alpha and not film_key[1].vacuum_alpha


@pytest.mark.engine_cache_off
@pytest.mark.parametrize("prescribed_pressure_engine", [None], indirect=True)
@pytest.mark.parametrize("source,sample", [
    ("wang-2001-solar-melt-evaporation-residues", "SC1"),
    ("mendybaev-2013-fun-cai-evaporation", "FUN1-15"),
    ("mendybaev-2013-fun-cai-evaporation", "FUN2-5"),
    ("kems-010-richter-2007", "R-11"),
])
def test_frozen_alphas_reach_integrator_on_both_rails(
    source, sample, prescribed_pressure_engine, monkeypatch,
):
    from simulator.battery import migrate, residue
    from tests.battery.test_langmuir_residue_predictions import _extract_context

    monkeypatch.setattr(score_module, "load_yaml", migrate.load_yaml)
    ctx = _extract_context(LITERATURE / "extracts" / f"{source}.yaml")
    rows = [row for row in ctx.observations.values()
            if score_module._residue_sample_token(row) == sample
            or (sample == "R-11" and row.experiment_id.endswith("cai-r-11"))]
    run = next(row for row in rows if quantity_token(row.identity) is Quantity.MASS_LOSS_FRACTION)
    cell = next(row for row in rows if quantity_token(row.identity) is Quantity.RESIDUE_COMPONENT_COMPOSITION
                and row.identity.species.formula == "MgO")
    temperature = float(score_module.temperature_of(run.identity))
    frozen = next(r for r in _frozen_lookups() if r["source"] == source and float(r["T_K"]) == temperature
                  and run.experiment_id.endswith(r["experiment"]))
    expected = {gas: float(frozen[gas]) for gas in ("Mg", "SiO", "Fe") if frozen[gas] != "none"}
    prescribed_pressure_engine.update(flux_pin=True, include_sio=True, include_fe="Fe" in expected)
    # Retain the real oxygen solve, active-channel selection and HKL step.
    monkeypatch.setattr(residue, "_mass_loss_thermal_segments", lambda *_: (0.0, 0.0, ((temperature, 1.0),)))
    used = []
    dispatch = residue.BuiltinEvaporationFluxProvider.dispatch

    def capture(provider, request):
        result = dispatch(provider, request)
        used.append(result.diagnostic["alpha_used_by_species"])
        return result

    monkeypatch.setattr(residue.BuiltinEvaporationFluxProvider, "dispatch", capture)
    engine = Engine.OPENIMCC

    def point(reference):
        used.clear()
        if sample.startswith("FUN"):
            prediction = score_module._forward_bead_prediction(ctx, reference, run, engine, {})
        elif reference is run:
            exp = ctx.experiments[run.experiment_id]
            inputs = score_module._yield_run_inputs(run, exp, ctx._observations_by_experiment[run.experiment_id])
            prediction = predict_with_engine(engine, inputs, experiment=exp)
        elif sample == "R-11":
            prediction = score_module._richter_residue_prediction(ctx, cell, engine, {})
        else:
            prediction = score_module._langmuir_residue_prediction(
                ctx, cell, engine, {}, congruent_vacuum_preset=True,
            )
        assert used, prediction.refusal_detail
        return used[0]  # Point precedes the zero-background diagnostic and unity comparison.

    for reference in (run, cell):
        assert point(reference) == pytest.approx(expected, abs=5e-8)

    if sample == "SC1":
        # Lose the Mg fit first before integration, then inside the integrator.
        for name in ("_hashimoto_integrate_geometry", "integrate_residue_inventory"):
            original = getattr(residue, name)

            def drop_fit(inventory, channels, *args, **kwargs):
                changed = [replace(c, alpha=1.0) if c.species == "Mg" else c for c in channels]
                return original(inventory, changed, *args, **kwargs)

            with monkeypatch.context() as mutation:
                mutation.setattr(residue, name, drop_fit)
                actual = point(cell)
                assert actual["Mg"] == 1.0
                assert actual != pytest.approx(expected, abs=5e-8)


@pytest.mark.engine_cache_off
def test_provider_alpha_fallback_refuses_the_step(monkeypatch):
    from simulator.battery import residue

    def fallback(provider, request):
        return SimpleNamespace(status="ok", diagnostic={"unmeasured_alpha_fallback_species": ["Mg"]})

    monkeypatch.setattr(residue.BuiltinEvaporationFluxProvider, "dispatch", fallback)
    terms = residue._channel_terms((
        residue.ResidueChannel("Mg", "Mg", "MgO", 0.18, "vacuum measurement"),
        residue.ResidueChannel("O2", "O2", None, 1.0, "coproduct"),
    ))
    with pytest.raises(ResidueInventoryRefusal) as error:
        residue._finite_step_fluxes(terms, {"MgO": 1.0}, temperature_K=2073.15,
                                    area_m2=1.0, pressures_Pa={"Mg": 1.0})
    assert error.value.reason == "residue_flux_alpha_fallback"
    assert "Mg" in error.value.detail
