from __future__ import annotations

import math

import pytest

from engines.builtin.evaporation_flux import (
    _series_resistance_evaporation_flux_kg_m2_s,
)
from simulator.battery.residue import (
    ResidueChannel,
    _formula_terms,
    _hashimoto_integrate_geometry,
)


def test_print_existing_mass_loss_integrator_output() -> None:
    sample_mass_kg = 0.001
    result = _hashimoto_integrate_geometry(
        {"MgO": sample_mass_kg / _formula_terms("MgO")[1]},
        (
            ResidueChannel("Mg", "Mg", "MgO", 1.0, "baseline probe"),
            ResidueChannel("O2", "O2", None, 1.0, "stoichiometric coproduct"),
        ),
        lambda _inventory, logp: {
            "Mg": 0.001 / (10.0**logp) ** 0.5,
            "O2": 100000.0 * 10.0**logp,
        },
        temperature_K=2073.15,
        duration_s=60.0,
        steps=256,
        geometry_policy_id="sphere_shrinking",
        initial_area_m2=1.0e-5,
        initial_sample_mass_kg=sample_mass_kg,
        background_pressure_Pa=0.00013332236842105263,
    )
    assert result.refusal is None
    loss_fraction = (
        result.evaporated_mol["Mg"] * _formula_terms("MgO")[1] / sample_mass_kg
    )
    assert loss_fraction == 0.00026318863904722928


def _integrated_mass_loss_fraction(
    *, carrier_pressure_Pa: float | None = None,
    gas_film_length_m: float | None = None,
) -> float:
    sample_mass_kg = 0.001
    kwargs = {
        "carrier_pressure_Pa": carrier_pressure_Pa,
        "gas_film_length_m": gas_film_length_m,
    }
    kwargs = {key: value for key, value in kwargs.items() if value is not None}
    result = _hashimoto_integrate_geometry(
        {"MgO": sample_mass_kg / _formula_terms("MgO")[1]},
        (
            ResidueChannel("Mg", "Mg", "MgO", 1.0, "carrier seam probe"),
            ResidueChannel("O2", "O2", None, 1.0, "stoichiometric coproduct"),
        ),
        lambda _inventory, logp: {
            "Mg": 0.001 / (10.0**logp) ** 0.5,
            "O2": 100000.0 * 10.0**logp,
        },
        temperature_K=2073.15,
        duration_s=60.0,
        steps=256,
        geometry_policy_id="sphere_shrinking",
        initial_area_m2=1.0e-5,
        initial_sample_mass_kg=sample_mass_kg,
        background_pressure_Pa=0.0,
        **kwargs,
    )
    assert result.refusal is None
    return result.evaporated_mol["Mg"] * _formula_terms("MgO")[1] / sample_mass_kg


def test_carrier_pressure_changes_transport_without_becoming_species_backpressure() -> None:
    from simulator.condensation import GAS_CONSTANT_J_MOL_K, _chapman_enskog_d_ab_m2_s

    diameter = 0.0024
    free_molecular = _integrated_mass_loss_fraction()
    assert _integrated_mass_loss_fraction(
        carrier_pressure_Pa=1e-10, gas_film_length_m=diameter,
    ) == free_molecular
    gas_film = _integrated_mass_loss_fraction(
        carrier_pressure_Pa=101325.0, gas_film_length_m=diameter,
    )

    # Dilute Mg at unit alpha. Same pressure law and oxygen root in both
    # runs. The small mass loss changes the area by less than 0.1%.
    k_hk = math.sqrt(GAS_CONSTANT_J_MOL_K * 2073.15 / (2 * math.pi * _formula_terms("Mg")[1]))
    k_g = 2 * _chapman_enskog_d_ab_m2_s("Mg", 2073.15, 101325.0, carrier="N2") / diameter
    assert gas_film / free_molecular == pytest.approx(1 / (1 + k_hk / k_g), rel=1e-3)


def test_gas_film_length_changes_mass_loss_prediction() -> None:
    short_length = _integrated_mass_loss_fraction(
        carrier_pressure_Pa=101325.0,
        gas_film_length_m=0.001,
    )
    long_length = _integrated_mass_loss_fraction(
        carrier_pressure_Pa=101325.0,
        gas_film_length_m=0.002,
    )

    assert 0.0 < long_length < short_length


def test_existing_provider_call_default_matches_explicit_none() -> None:
    inputs = {
        "species": "Mg",
        "P_eq_pa": 1000.0,
        "P_bulk_pa": 0.0,
        "T_surface_K": 2073.15,
        "molar_mass_kg_mol": 0.024305,
        "alpha_i": 1.0,
        "pipe_diameter_m": 0.12,
        "overhead_pressure_pa": 101325.0,
        "carrier_gas": "N2",
        "gas_resistance_enabled": True,
    }
    omitted = _series_resistance_evaporation_flux_kg_m2_s(**inputs)
    explicit_none = _series_resistance_evaporation_flux_kg_m2_s(
        **inputs, gas_film_length_m=None
    )

    assert omitted.flux_kg_s_m2 == explicit_none.flux_kg_s_m2


def test_printed_sample_flow_units_and_sherwood_limits():
    from engines.builtin.evaporation_flux import _SampleFlow, _sample_sherwood
    from simulator.condensation import _chapman_enskog_d_ab_m2_s

    args = ("Ar", 101325, 1400, 0.0035)
    flow = _SampleFlow(13, 0.001, 600)
    point, lower, nu = flow.transport(*args)
    assert point == pytest.approx(13 * 0.0035 / nu)
    assert lower == pytest.approx(100, rel=0.01)
    nozzle, _, _ = _SampleFlow(None, 0.001, 600).transport(*args)
    assert nozzle / point == pytest.approx(1e-5 * (298.15 / 273.15) / (math.pi * 0.0005**2) / 13)
    d = _chapman_enskog_d_ab_m2_s("SiO", 1400, 101325, carrier="Ar")
    assert _sample_sherwood(0, nu, d) == 2
    assert 2 < _sample_sherwood(lower, nu, d) < _sample_sherwood(point, nu, d)
    upper = flow.inlet_density_re(point, 1400)
    assert upper == pytest.approx(point * 1400 / 298.15)
    assert lower < point < upper
    assert _sample_sherwood(point, nu, d) < _sample_sherwood(upper, nu, d)
    assert _sample_sherwood(point, nu, d) == pytest.approx(10.38, rel=0.01)


def test_zero_speed_and_vacuum_match_unforced_flux():
    from engines.builtin.evaporation_flux import _SampleFlow
    from simulator.battery.residue import _channel_terms, _finite_step_fluxes

    terms = _channel_terms((
        ResidueChannel("Mg", "Mg", "MgO", 1.0, "test"),
        ResidueChannel("O2", "O2", None, 1.0, "coproduct"),
    ))

    def rates(pressure, flow=None):
        return _finite_step_fluxes(
            terms, {"MgO": 1.0}, temperature_K=2500, area_m2=1e-5,
            pressures_Pa={"Mg": 100}, carrier_pressure_Pa=pressure,
            carrier_gas="Ar", gas_film_length_m=0.0035, sample_flow=flow,
        )

    jet = _SampleFlow(13, 0.001, 600)
    assert rates(None, jet) == rates(None)
    assert rates(101325, _SampleFlow(0, None, None)) == rates(101325)
    assert rates(101325, jet)["Mg"] > rates(101325)["Mg"]


def test_oxygen_film_balances_released_oxygen_above_the_far_field():
    from engines.builtin.evaporation_flux import _SampleFlow
    from simulator.battery.residue import integrate_residue_inventory

    def pressures(inventory, logp):
        return {"Mg": 0.001 / math.sqrt(10**logp), "O2": 1e5 * 10**logp}

    pressures.sample_flow = _SampleFlow(13, 0.001, 600, oxygen_ppm=1)
    pressures.stefan = []
    result = integrate_residue_inventory(
        {"MgO": 0.001},
        (ResidueChannel("Mg", "Mg", "MgO", 1.0, "test"),
         ResidueChannel("O2", "O2", None, 1.0, "coproduct")),
        pressures, temperature_K=2500, duration_s=1, area_evolution_m2=(1e-5,),
        carrier_pressure_Pa=101325, carrier_gas="Ar", gas_film_length_m=0.0035,
    )
    surface = result.pO2_bar_by_step[0] * 1e5
    assert surface > 0.101325
    assert result.evaporated_mol["Mg"] == pytest.approx(2 * result.evaporated_mol["O2"], abs=1e-18)
    # Reconstruct the signed pressure drop from the same series law at
    # the accepted root. Two Mg atoms must supply one escaping O2.
    re_d, _, nu = pressures.sample_flow.transport("Ar", 101325, 1399.075, 0.0035)
    fluxes = {}
    drops = []
    for gas, p in pressures({}, math.log10(surface / 1e5)).items():
        mass = _formula_terms(gas)[1]
        response = _series_resistance_evaporation_flux_kg_m2_s(
            gas, p, 0.101325 if gas == "O2" else 0, 2500, mass, 1,
            overhead_pressure_pa=101325, carrier_gas="Ar", T_gas_K=1399.075,
            gas_film_length_m=0.0035, sample_transport=(re_d, nu),
        )
        fluxes[gas] = response.flux_kg_s_m2 / mass
        drops.append(response.flux_kg_s_m2 * response.r_gas)
    assert fluxes["Mg"] == pytest.approx(2 * fluxes["O2"])
    assert pressures.stefan[0][0] == pytest.approx(sum(drops) / (2 * 101325))


def test_inward_o2_is_refused_even_when_atomic_oxygen_escapes():
    from engines.builtin.evaporation_flux import _SampleFlow
    from simulator.battery.residue import ResidueInventoryRefusal, integrate_residue_inventory

    def pressures(inventory, logp):
        root = math.sqrt(10**logp)
        return {"Mg": 1e-8 / root, "O": 100 * root, "O2": 1e5 * 10**logp}

    pressures.sample_flow = _SampleFlow(13, 0.001, 600, oxygen_ppm=1)
    with pytest.raises(ResidueInventoryRefusal) as refusal:
        integrate_residue_inventory(
            {"MgO": 0.001},
            (ResidueChannel("Mg", "Mg", "MgO", 1.0, "test"),
             ResidueChannel("O", "O", None, 1.0, "coproduct"),
             ResidueChannel("O2", "O2", None, 1.0, "coproduct")),
            pressures, temperature_K=2500, duration_s=1, area_evolution_m2=(1e-5,),
            carrier_pressure_Pa=101325, carrier_gas="Ar", gas_film_length_m=0.0035,
        )
    assert refusal.value.reason == "residue_inward_o2_not_modelled"
