"""Seconds-scale pressure checks using the recorded lunar h200 gas state."""
import math

import pytest

from simulator.condensation import _chapman_enskog_d_ab_m2_s
from simulator.overhead import OverheadGasModel, _crown_oxygen_escape, _sonic_conductance
from simulator.state import GAS_CONSTANT, MOLAR_MASS


T = 2473.15
AREA = .4101


def _sweep(model, command, flow_hr, records=(), **fixed):
    return model._solve_carrier_nested_surface_balance(
        records=records, cover_Pa=command, area_m2=AREA,
        reference_film_pressure_Pa=1000., oxygen_species="O2",
        carrier_flow=flow_hr / 3600, carrier_gas="N2" if records else "Ar",
        iteration_count=[0], temperature_K=T, **fixed,
    )


def test_sonic_envelope():
    model = OverheadGasModel()
    area = math.pi * .06**2
    assert 553 / 3600 / _sonic_conductance(area, T, .040) == pytest.approx(584, abs=1.)
    for command in (.0001, .1, 1., 20., 100., 1000., 2000.):
        for flow in (.001, 1., 36., 553., 2000.):
            result = _sweep(model, command, flow)
            pressure = result["total_pressure_Pa"]
            speed = flow / 3600 * GAS_CONSTANT * T / (pressure * area)
            assert speed < math.sqrt(1.3 * GAS_CONSTANT * T / .039948)
            assert pressure >= command
            if command == 20 and flow == 553:
                assert pressure == pytest.approx(584, abs=1.)
                assert result["conductance_state"]["cover_pressure_not_held"]["limiting_law"] == "sonic"
            if command == 1000 and flow == 36:
                assert pressure == command


def _h200():
    # Invert the recorded bulk-only law at h200. Preserve the measured
    # residual vapour and coproduct flows while repricing Fe and SiO.
    records = []
    other, oxygen = 7.66, 3.479
    for sp, rate, alpha in (("Fe", .0884, .02), ("SiO", .231, .52 * math.exp(-3685/T))):
        mass = MOLAR_MASS[sp] / 1000
        q = rate / mass / 3600
        other -= q * 3600
        oxygen -= .5 * q * 3600
        diffusivity = _chapman_enskog_d_ab_m2_s(sp, T, 1000., carrier="N2")
        gas = GAS_CONSTANT * T * .12 / (3.66 * diffusivity)
        kinetic = math.sqrt(2 * math.pi * mass * GAS_CONSTANT * T) / alpha
        records.append(dict(
            species=sp, molar_mass_kg_mol=mass, nu_o2=.5,
            r_interface=kinetic / mass, r_gas=gas / mass, r_melt=0.,
            p_o2_ref_Pa=72.9, p_o2_exponent=-.5,
            p_eq_ref_Pa=q * ((kinetic + gas) / AREA + 1000 * 3600 / (36 + 7.66 + 3.479)),
            oxygen_film_reference=gas * diffusivity / _chapman_enskog_d_ab_m2_s(
                "O2", T, 1000., carrier="N2"
            ),
        ))
    return records, dict(fixed_vapour_flow_mol_s={"Mg": other/3600},
                         fixed_o2_flow_mol_s=oxygen/3600)


def test_h200_film_and_downstream_feedback():
    model = OverheadGasModel()
    records, fixed = _h200()
    gradient = model._oxygen_film(records, 1000, AREA, 1000) * 3.479 / 3600
    assert gradient == pytest.approx(20., abs=3.)
    result = _sweep(model, 1000., 36., records, **fixed)
    flows = result["flows_mol_s"]
    assert result["total_pressure_Pa"] == 1000.
    assert flows["SiO"] * 3.6 * MOLAR_MASS["SiO"] == pytest.approx(.23, rel=.15)
    bulk = result["partial_pressures_Pa"]["O2"]
    interface = result["conductance_state"]["interface_oxygen_Pa"]
    assert interface - bulk == pytest.approx(gradient * flows["O2"] * 3600 / 3.479)
    assert result["closed_form_terms"]["SiO"]["oxygen_partial_Pa"] == pytest.approx(interface)
    # FeO and SiO2 each release half an O2 molecule. Check O atoms and
    # mass independently of the fixed residual streams.
    oxygen = flows["O2"] - fixed["fixed_o2_flow_mol_s"]
    assert 2 * oxygen + flows["SiO"] == pytest.approx(flows["Fe"] + 2 * flows["SiO"], rel=1e-12)
    debit = flows["Fe"] * MOLAR_MASS["FeO"] + flows["SiO"] * MOLAR_MASS["SiO2"]
    credit = sum(flows[s] * MOLAR_MASS[s] for s in ("Fe", "SiO")) + oxygen * MOLAR_MASS["O2"]
    assert debit == pytest.approx(credit, rel=1e-12)
    model.configure_headspace({"downstream_pressure_bar": .01})
    restricted = _sweep(model, 1000., 36., records, **fixed)
    assert restricted["total_pressure_Pa"] > 1000.
    assert restricted["flows_mol_s"]["SiO"] < flows["SiO"]
    model.configure_headspace({})
    model._equipment_kg_s = .00035
    rated = _sweep(model, 1000., 36., records, **fixed)
    assert rated["flows_mol_s"]["SiO"] < restricted["flows_mol_s"]["SiO"]
    assert rated["conductance_state"]["cover_pressure_not_held"]["limiting_law"] == "equipment"
    assert math.fsum(q * MOLAR_MASS[s] / 1000 for s, q in rated["flows_mol_s"].items()
                     ) + .01 * MOLAR_MASS["N2"] / 1000 == pytest.approx(.00035, rel=1e-10)


def test_drawdown_and_crown():
    model = OverheadGasModel({"conductance_kg_s": .001 * .032 / 3600})
    assert model._drawdown(.001, 1.e-5, T, .032) == pytest.approx(1 - math.exp(-1))
    assert 1 / 3600 / _crown_oxygen_escape(.41, 1853, .9) == pytest.approx(.16, abs=.002)
    assert _crown_oxygen_escape(.41, 1853, 1.) == 0.


def test_open_vacuum_hertz_knudsen():
    # Declare a broad aperture, L/D so small that transmission is unity.
    model = OverheadGasModel(condenser_geometry_config={"initial_throat_area_m2": 10.})
    r = _h200()[0][1]
    r.update(p_eq_ref_Pa=1e-12, p_o2_exponent=0., nu_o2=0.)
    result = _sweep(model, 1.e-12, 1.e-8, [r])
    ideal = AREA * r["p_eq_ref_Pa"] / (r["molar_mass_kg_mol"] * r["r_interface"])
    assert result["flows_mol_s"]["SiO"] / ideal == pytest.approx(1., rel=.01)
