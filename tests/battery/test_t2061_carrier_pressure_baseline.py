from __future__ import annotations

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
