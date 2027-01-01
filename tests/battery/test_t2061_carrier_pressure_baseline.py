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
