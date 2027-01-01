from __future__ import annotations

import copy
import json
import math
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import simulator.capacity_coupling as capacity_coupling
import simulator.chemistry.melt_activity as melt_activity
from engines.builtin.evaporation_flux import (
    _NONTRIVIAL_FLUX_KG_HR,
    _registry_species_molar_mass_kg_mol,
)
from engines.builtin.overhead_bleed import (
    BuiltinOverheadBleedProvider,
    OXYGEN_SPECIES,
    compressible_pressure_capacity_fraction,
)
from simulator.accounting import AccountingError, AtomLedger, resolve_species_formula
from simulator.accounting.completeness import (
    _account_species_formula,
    _species_mol,
)
from simulator.alpha_kinetics import ANALYTICAL_UPPER_BOUND_ALPHA_STATUS
from simulator.capacity_coupling import (
    CapacityCouplingRefusalError,
    CapacityShadowRefusal,
    CapacityShadowResult,
    combined_saturation,
    partition_melt_oxygen,
    solve_capacity_shadow,
)
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    NA_COLLECTOR_STAGE_KEY,
)
from simulator.core import PyrolysisSimulator
from simulator.evaporation import (
    EvaporationFluxRefusal,
    _STAGE0_PHOSPHORUS_VAPOUR_CARRIERS,
    _pre_rg_effective_pressure_source,
    production_vapor_molar_mass_g_per_mol,
)
from simulator.condensation import (
    _flowing_species_partial_pressures_pa,
    _molecular_mass_kg_per_molecule,
    _species_molar_flow_mol_s,
)
from simulator.physical_constants import GAS_CONSTANT, PA_PER_BAR
from simulator.state import CampaignPhase, EvaporationFlux
from simulator.vapour_rail.activity import ActivityVerdictKind
from simulator.vapour_rail.batch import FluxEligible, PressureRefusal, PressureValue
from simulator.vapour_rail.catalog import OUT_OF_RANGE_STATUS
from simulator.vapour_rail.instrumentation import (
    EffectivePressureSource,
    VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE,
    compare_live_shadow_to_batch_flux,
    flux_pressures_from_batch,
    serialize_vapour_batch,
    vapour_carrier_authority_status,
)
from simulator.thermal_train import (
    FiniteCapacity,
    NoColdTrain,
    capacity_from_hardware,
    thermal_train_parameters_from_mapping,
)
from tests.chemistry.conftest import _build_sim


M_O2 = 0.032
M_N2 = 0.028
T_FOR_1000_PA_PER_MOL = 1000.0 / GAS_CONSTANT
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
# docs-private/research/2026-11-29-b1338/flux-drop-justification.md (C0)
# and 2026-12-20-b1405/ruling.md (rules 1-4, amendments 1, 14, 15 and 18).
# q = K C/(K+C) (P_eq - P_sink). For Na at 1400 C and 100 Pa Ar, K = 2.723e-4
# and C = 3.720e-4 mol/(s Pa); P_eq = 2.694 (1.517)**(-1/4) = 2.428 Pa at the
# solved surface O2 of 1.517e-4 Pa, P_sink = 0.269 Pa. So q = 3.394e-4 mol/s
# = 0.02809 kg/h, booked 0.02796 after one-hour depletion. Green without
# outlet and sink: 0.0642 kg/h in total. With K 1.91e-3, Fe 5.2e-4, rest 6e-5:
CAPACITY_NON_PHOSPHORUS_KG_HR_REGEN = 0.0304603960829287


@lru_cache(maxsize=None)
def _yaml_template(name: str) -> dict:
    return yaml.safe_load((DATA_DIR / name).read_text())


def _load_yaml(name: str) -> dict:
    return copy.deepcopy(_yaml_template(name))


@pytest.fixture(scope="module", autouse=True)
def _yaml_templates_remain_unchanged():
    names = (
        "vapor_pressures.yaml",
        "feedstocks.yaml",
        "setpoints.yaml",
        "thermal_train_params.yaml",
    )
    before = {name: copy.deepcopy(_yaml_template(name)) for name in names}
    yield
    assert {name: _yaml_template(name) for name in names} == before


def _real_capacity_sim():
    return _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
    )


def test_evaporation_condensation_and_ledger_share_formula_registry_masses():
    sim = _real_capacity_sim()
    registry = sim.species_formula_registry
    ledger = AtomLedger(registry=registry)
    vapor_catalog = sim.vapor_pressures

    # Every species row admitted by the evaporation catalog must feed all
    # kg/mol conversions from the same registry formula. The inputs below are
    # one formula-mass kilogram per second for condensation (M*3600 kg/h),
    # and one formula-mass kilogram for the ledger; each therefore resolves
    # to exactly 1 mol/s and 1 mol. This catches metadata copies that drift
    # from the registry (including aliases such as TiO2_gas) at the boundary.
    species_rows = {
        str(species): row
        for family in ("metals", "oxide_vapors")
        for species, row in dict(vapor_catalog.get(family, {}) or {}).items()
        if isinstance(row, dict)
    }
    assert species_rows
    for species in sorted(species_rows):
        formula_text = str(
            species_rows[species].get("formula")
            or species_rows[species].get("formula_alias")
            or species
        )
        formula = resolve_species_formula(formula_text, registry)
        formula_mass_g_mol = formula.molar_mass_g_mol
        completeness_formula = _account_species_formula(species)
        assert completeness_formula.molar_mass_kg_per_mol() == (
            formula.molar_mass_kg_per_mol()
        )
        assert _species_mol(
            species, formula.molar_mass_kg_per_mol()
        ) == pytest.approx(1.0, rel=1.0e-15, abs=0.0)
        assert _registry_species_molar_mass_kg_mol(
            species, registry, vapor_catalog
        ) == (
            formula.molar_mass_kg_per_mol()
        )
        assert production_vapor_molar_mass_g_per_mol(
            vapor_catalog, species, registry
        ) == formula_mass_g_mol
        if species.endswith("_gas") and species_rows[species].get("formula"):
            molecule_mass_kg = _molecular_mass_kg_per_molecule(
                species,
                vapor_pressure_data=vapor_catalog,
                species_formula_registry={},
            )
            # Formula molar mass [kg/mol] divided by the exact Avogadro
            # constant [molecules/mol] gives kg/molecule; the vapor row's
            # declared formula resolves gas aliases without a caller mass map.
            assert molecule_mass_kg == pytest.approx(
                formula.molar_mass_kg_per_mol() / 6.02214076e23,
                rel=1.0e-15,
                abs=0.0,
            )

        one_mol_per_second_rate = (
            formula.molar_mass_kg_per_mol() * 3600.0
        )
        assert _species_molar_flow_mol_s(
            species,
            one_mol_per_second_rate,
            species_formula_registry=registry,
            species_formula_catalog=vapor_catalog,
        ) == pytest.approx(1.0, rel=1.0e-15, abs=0.0)

    # ROR13's caller-mismatch reproduction: these declared aliases must also
    # resolve when the local mass registry is empty. The catalog formula is
    # the only alias bridge; M*3600 kg/h gives 1 mol/s and 100 Pa for a sole
    # species in a 100 Pa mixture.
    for alias in ("CaO_gas", "Al2O3_gas", "TiO2_gas"):
        row = species_rows[alias]
        formula_id = str(row.get("formula") or row.get("formula_alias"))
        formula = resolve_species_formula(formula_id, {})
        rate_kg_hr = formula.molar_mass_kg_per_mol() * 3600.0
        assert _species_molar_flow_mol_s(
            alias,
            rate_kg_hr,
            species_formula_registry={},
            species_formula_catalog=vapor_catalog,
        ) == pytest.approx(1.0, rel=1.0e-15, abs=0.0)
        assert _flowing_species_partial_pressures_pa(
            {alias: rate_kg_hr},
            100.0,
            species_formula_registry={},
            species_formula_catalog=vapor_catalog,
        )[alias] == pytest.approx(100.0, rel=1.0e-15, abs=0.0)

        lot = ledger.load_external(
            "process.cleaned_melt",
            {alias: formula.molar_mass_kg_per_mol()},
            source="formula-registry molar-mass contract",
            material_origin="feedstock",
        )
        assert lot.species_moles_for(registry)[alias] == pytest.approx(
            1.0, rel=1.0e-15, abs=0.0
        )
    assert _registry_species_molar_mass_kg_mol(
        "Unobtainium", registry, vapor_catalog
    ) is None
    # An alias must resolve through its declared catalog formula or its own
    # registry entry. Algebra may not strip `_gas` to invent a formula; an
    # alias absent from both sources raises the resolver's typed error.
    with pytest.raises(
        AccountingError,
        match="no declared formula or registry entry",
    ):
        _species_molar_flow_mol_s(
            "H2O_gas",
            1.0,
            species_formula_registry={},
            species_formula_catalog={},
        )
    # A registry alias is an explicit formula entry under rule 15. Its formula
    # mass converts the matching mass rate to one mol/s without a catalog row.
    registry_alias_mass = resolve_species_formula("H2O").molar_mass_kg_per_mol()
    assert _species_molar_flow_mol_s(
            "H2O_gas",
            registry_alias_mass * 3600.0,
            species_formula_registry={"H2O_gas": "H2O"},
            species_formula_catalog={},
        ) == pytest.approx(1.0, rel=1.0e-15, abs=0.0)
    with pytest.raises(
        AccountingError,
        match="no declared formula or registry entry",
    ):
        _account_species_formula("H2O_gas")
    with pytest.raises(
        AccountingError,
        match="no declared formula or registry entry",
    ):
        _flowing_species_partial_pressures_pa(
            {"H2O_gas": 1.0},
            100.0,
            species_formula_registry={},
            species_formula_catalog={},
        )


def _record_transport_estimates(sim):
    """Record each owner estimate. Does not compute a conductance."""
    calls = []
    real_estimate = sim.overhead_model.estimate_transport_state

    def _estimate(flux, melt, *args, **kwargs):
        state = real_estimate(flux, melt, *args, **kwargs)
        calls.append(
            {
                "demand_kg_hr": float(flux.total_kg_hr),
                "capacity_kg_hr": float(state["pipe_conductance_kg_hr"]),
                "species_kg_hr": {
                    str(species): float(rate)
                    for species, rate in flux.species_kg_hr.items()
                    if float(rate) > 0.0
                },
            }
        )
        return state

    sim.overhead_model.estimate_transport_state = _estimate
    return calls


def _canonical_bytes(value) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()


def _o2_fixture(dt_hr: float = 1.0, *, max_iterations: int = 50):
    pre_mol = 0.5
    source_intercept_kg_hr = 0.064
    source_slope_kg_hr_pa = 6.4e-6
    capacity = FiniteCapacity(0.032)

    def hk_flux(partials):
        return {
            "O2": max(
                0.0,
                source_intercept_kg_hr
                - source_slope_kg_hr_pa * partials["O2"],
            )
        }

    result = solve_capacity_shadow(
        pre_holdup_mol={"O2": pre_mol},
        molar_mass_kg_mol={"O2": M_O2},
        flux_kg_hr_at_partials=hk_flux,
        capacity=capacity,
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=dt_hr,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
        max_iterations=max_iterations,
    )
    slope = source_slope_kg_hr_pa * dt_hr / M_O2 * 1000.0
    intercept = (
        pre_mol
        + source_intercept_kg_hr * dt_hr / M_O2
        - capacity.value_kg_hr * dt_hr / M_O2
    ) * 1000.0
    expected = intercept / (1.0 + slope)
    return result, expected


@pytest.mark.parametrize("dt_hr", [1.0, 0.5, 0.25])
def test_o2_only_picard_matrix_matches_hand_derived_fixed_point(dt_hr):
    result, expected = _o2_fixture(dt_hr)

    assert isinstance(result, CapacityShadowResult)
    assert result.partial_pressures_Pa["O2"] == pytest.approx(
        expected, rel=1.0e-9, abs=1.0e-6
    )
    assert result.oxygen.admitted_mol == pytest.approx(dt_hr)
    assert result.oxygen.relieved_mol == 0.0
    assert result.oxygen.held_mol >= 0.0
    assert result.oxygen.debited_mol == pytest.approx(
        result.oxygen.admitted_mol
        + result.oxygen.accumulated_mol
        + result.oxygen.relieved_mol
    )
    assert all(
        later <= earlier + 1.0e-12
        for earlier, later in zip(
            result.max_delta_history_Pa,
            result.max_delta_history_Pa[1:],
        )
    )
    assert result.mass_closure_error_pct <= 5.0e-12
    assert result.authoritative is False


@pytest.mark.parametrize("dt_hr", [1.0, 0.5, 0.25])
def test_two_species_binding_fixture_preserves_non_o2_head_partition(dt_hr):
    frozen_pre = {"O2": 0.25, "N2": 1.0}
    frozen_copy = dict(frozen_pre)

    def hk_flux(partials):
        return {
            "O2": max(0.0, 0.048 - 4.0e-6 * partials["O2"]),
            "N2": max(0.0, 0.014 - 1.0e-6 * partials["N2"]),
        }

    result = solve_capacity_shadow(
        pre_holdup_mol=frozen_pre,
        molar_mass_kg_mol={"O2": M_O2, "N2": M_N2},
        flux_kg_hr_at_partials=hk_flux,
        capacity=FiniteCapacity(0.008),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=dt_hr,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
    )

    assert isinstance(result, CapacityShadowResult)
    assert frozen_pre == frozen_copy
    slope = 4.0e-6 * dt_hr / M_O2 * 1000.0
    intercept = (
        0.25 + 0.048 * dt_hr / M_O2 - 0.008 * dt_hr / M_O2
    ) * 1000.0
    assert result.partial_pressures_Pa == pytest.approx(
        {"N2": 0.0, "O2": intercept / (1.0 + slope)},
        rel=1.0e-9,
        abs=1.0e-6,
    )
    assert result.terminal_offgas_mol["N2"] == pytest.approx(
        result.bled_species_mol["N2"]
    )
    expected_n2_bled = (
        frozen_pre["N2"]
        + max(0.0, 0.014 - 1.0e-6 * 0.0) * dt_hr / M_N2
    )
    assert result.terminal_offgas_mol["N2"] == pytest.approx(
        expected_n2_bled
    )
    assert result.oxygen.held_mol >= 0.0
    assert result.oxygen.relieved_mol == pytest.approx(
        result.oxygen.physical_relieved_mol
    )
    assert all(
        later <= earlier + 1.0e-9
        for earlier, later in zip(
            result.max_delta_history_Pa,
            result.max_delta_history_Pa[1:],
        )
    )
    assert result.mass_closure_error_pct <= 5.0e-12


def test_relief_is_capped_by_post_admission_remainder():
    partition = partition_melt_oxygen(
        bled_o2_mol=10.0,
        overhead_o2_mol=10.0,
        external_o2_holdup_mol=2.0,
        capacity=FiniteCapacity(M_O2),
        dt_hr=1.0,
        p_o2_Pa=1.0e6,
        k_relief_kg_hr_Pa=1.0,
        p_open_Pa=1.0,
        molar_mass_kg_mol=M_O2,
    )

    # INPUTS: 10 mol stock contains 2 mol inlet and 8 mol evolved. One mol is
    # admitted and 9 mol is relieved independent of origin. The 1.8 mol
    # external value is a reagent-origin readout (9 mol times the 2/10 share),
    # not a second route. Units are mol O2; origin limits affect only shares.
    assert partition.external_mol == pytest.approx(1.8)
    assert partition.admitted_mol == pytest.approx(1.0)
    assert partition.relieved_mol == pytest.approx(9.0)
    assert partition.physical_admitted_mol == pytest.approx(1.0)
    assert partition.physical_relieved_mol == pytest.approx(9.0)
    assert partition.held_mol == 0.0
    assert partition.debited_mol == pytest.approx(10.0)


def test_o2_capacity_routing_is_independent_of_origin_mix():
    controls = {
        "bled_o2_mol": 10.0,
        "overhead_o2_mol": 10.0,
        "capacity": FiniteCapacity(0.1 * M_O2),
        "dt_hr": 1.0,
        "p_o2_Pa": 0.0,
        "k_relief_kg_hr_Pa": 0.0,
        "p_open_Pa": 0.0,
        "molar_mass_kg_mol": M_O2,
    }
    all_feedstock = partition_melt_oxygen(
        **controls, external_o2_holdup_mol=0.0
    )
    mixed = partition_melt_oxygen(
        **controls, external_o2_holdup_mol=2.0
    )

    # Premise: one-hour cold-train admission is 0.1 mol O2 from capacity /
    # molar mass. This pure route solve must not use provenance when assigning
    # that amount. Units are mol O2; limits are the zero-origin and 80/20 cases.
    assert all_feedstock.admitted_mol == pytest.approx(0.1, rel=0.0, abs=1e-15)
    assert mixed.admitted_mol == pytest.approx(0.1, rel=0.0, abs=1e-15)
    assert mixed.accumulated_mol == 0.0
    assert mixed.physical_debited_mol == pytest.approx(0.1, rel=0.0, abs=1e-15)
    assert all_feedstock.physical_relieved_mol == mixed.physical_relieved_mol
    assert all_feedstock.external_mol == mixed.external_mol == 0.0

    all_feedstock_cistern = partition_melt_oxygen(
        **controls,
        external_o2_holdup_mol=0.0,
        accumulator_enabled=True,
        cavern_capacity_kg=1.0 * M_O2,
    )
    mixed_cistern = partition_melt_oxygen(
        **controls,
        external_o2_holdup_mol=2.0,
        accumulator_enabled=True,
        cavern_capacity_kg=1.0 * M_O2,
    )
    # The admission removes 0.1 mol first; the 1 mol empty cistern allowance
    # then books exactly 1 mol, independent of the 0/80:20 stock origin mix.
    assert all_feedstock_cistern.accumulated_mol == pytest.approx(
        1.0, rel=0.0, abs=1e-15
    )
    assert mixed_cistern.accumulated_mol == pytest.approx(
        1.0, rel=0.0, abs=1e-15
    )


def test_accumulator_off_is_finite_capacity_partition_parity():
    controls = {
        "bled_o2_mol": 10.0,
        "overhead_o2_mol": 10.0,
        "external_o2_holdup_mol": 2.0,
        "capacity": FiniteCapacity(M_O2),
        "dt_hr": 1.0,
        "p_o2_Pa": 1.0e6,
        "k_relief_kg_hr_Pa": 1.0,
        "p_open_Pa": 1.0,
        "molar_mass_kg_mol": M_O2,
    }

    p2_3 = partition_melt_oxygen(**controls)
    accumulator_off = partition_melt_oxygen(
        **controls,
        accumulator_enabled=False,
        cistern_fill_kg=3.0,
        cavern_capacity_kg=4.0,
    )

    assert accumulator_off == p2_3
    assert accumulator_off.accumulated_mol == 0.0


def test_accumulator_precedes_relief_and_full_cistern_restores_relief():
    controls = {
        "bled_o2_mol": 10.0,
        "overhead_o2_mol": 10.0,
        "external_o2_holdup_mol": 0.0,
        "capacity": FiniteCapacity(M_O2),
        "dt_hr": 1.0,
        "p_o2_Pa": 1.0e6,
        "k_relief_kg_hr_Pa": 1.0,
        "p_open_Pa": 1.0,
        "molar_mass_kg_mol": M_O2,
        "accumulator_enabled": True,
        "cavern_capacity_kg": 5.0 * M_O2,
    }

    filling = partition_melt_oxygen(**controls, cistern_fill_kg=0.0)
    full = partition_melt_oxygen(
        **controls,
        cistern_fill_kg=5.0 * M_O2,
    )

    assert filling.admitted_mol == pytest.approx(1.0)
    assert filling.accumulated_mol == pytest.approx(5.0)
    assert filling.relieved_mol == pytest.approx(4.0)
    assert filling.held_mol == 0.0
    assert full.admitted_mol == pytest.approx(1.0)
    assert full.accumulated_mol == 0.0
    assert full.relieved_mol == pytest.approx(9.0)
    assert full.held_mol == 0.0


def test_relief_is_additional_to_zero_conductance_and_avoids_vessel_refusal():
    result = solve_capacity_shadow(
        pre_holdup_mol={"O2": 10.0},
        molar_mass_kg_mol={"O2": M_O2},
        flux_kg_hr_at_partials=lambda _partials: {},
        capacity=FiniteCapacity(M_O2),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=0.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=M_O2 * 5.0e-4,
        p_open_Pa=9000.0,
        vessel_rating_Pa=9800.0,
    )

    assert isinstance(result, CapacityShadowResult)
    assert result.bled_species_mol["O2"] == pytest.approx(
        result.oxygen.relieved_mol
    )
    assert result.oxygen.external_mol == 0.0
    assert result.oxygen.admitted_mol == 0.0
    assert result.oxygen.relieved_mol > 0.0
    assert result.partial_pressures_Pa["O2"] < 9800.0
    assert result.mass_closure_error_pct <= 5.0e-12


def test_picard_source_uses_frozen_inventory_depletion_vector():
    sim = _real_capacity_sim()
    raw = EvaporationFlux(
        species_kg_hr={"Fe": 1000.0},
        alpha_authority_status_by_species={
            "Fe": "analytical_upper_bound",
        },
    )
    raw.update_totals()
    frozen_melt = sim.atom_ledger.kg_by_account("process.cleaned_melt")
    effective_rates = sim._analytic_evaporation_depletion_rates(
        raw.species_kg_hr,
        dt_hr=1.0,
        phase_scalar=1.0,
        cleaned_melt_kg=frozen_melt,
        available_o2_kg=0.0,
    )
    live_effective = sim._apply_analytic_evaporation_depletion(raw)

    assert 0.0 < effective_rates["Fe"] < raw.species_kg_hr["Fe"]
    assert live_effective.species_kg_hr == pytest.approx(effective_rates)
    assert live_effective.alpha_authority_status_by_species == {
        "Fe": "analytical_upper_bound",
    }

    fe_molar_mass = resolve_species_formula(
        "Fe", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    result = solve_capacity_shadow(
        pre_holdup_mol={},
        molar_mass_kg_mol={"Fe": fe_molar_mass},
        flux_kg_hr_at_partials=lambda _partials: dict(effective_rates),
        capacity=FiniteCapacity(1.0),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=0.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
    )

    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr == pytest.approx(effective_rates)
    assert result.mass_closure_error_pct <= 5.0e-12


def test_non_convergent_picard_returns_typed_refusal_without_last_iterate():
    result, _ = _o2_fixture(max_iterations=1)

    assert isinstance(result, CapacityShadowRefusal)
    assert not isinstance(result, CapacityShadowResult)
    assert result.reason == "picard_non_convergence"
    assert result.iterations == 1
    assert result.authoritative is False


@pytest.mark.parametrize("refusal_site", ("flux", "overhead_source"))
def test_evaporation_refusal_is_not_swallowed_by_shadow_callbacks(refusal_site):
    diagnostic = {
        "reason": "viscous_p_bulk_transport_out_of_domain",
        "evaporation_flux_status": "not_evaluated",
        "evaporation_flux_kg_hr": None,
    }

    def raise_refusal(_partials):
        raise EvaporationFluxRefusal(diagnostic["reason"], diagnostic)

    flux_callback = (
        raise_refusal if refusal_site == "flux" else lambda _partials: {"O2": 0.0}
    )
    overhead_callback = (
        raise_refusal
        if refusal_site == "overhead_source"
        else lambda _partials: {"O2": 0.0}
    )

    with pytest.raises(EvaporationFluxRefusal) as exc_info:
        solve_capacity_shadow(
            pre_holdup_mol={"O2": 0.0},
            molar_mass_kg_mol={"O2": M_O2},
            flux_kg_hr_at_partials=flux_callback,
            capacity=FiniteCapacity(0.032),
            head_bled_species_mol={},
            external_o2_holdup_mol=0.0,
            temperature_K=T_FOR_1000_PA_PER_MOL,
            volume_m3=1.0,
            dt_hr=1.0,
            bleed_conductance_kg_s=1.0,
            downstream_pressure_Pa=0.0,
            k_relief_kg_hr_Pa=1.0e-30,
            p_open_Pa=1.0e9,
            overhead_source_mol_hr_at_partials=overhead_callback,
            vessel_rating_Pa=1.0e12,
        )

    assert exc_info.value.reason == diagnostic["reason"]
    assert exc_info.value.diagnostic == diagnostic


def test_core_refusal_leaves_record_and_ledger_close_report_unchanged(
    monkeypatch,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    payload = _load_yaml("thermal_train_params.yaml")
    payload["cold_train"]["runtime_enforcement"]["value"] = True
    cold_train = thermal_train_parameters_from_mapping(payload).cold_train
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (capacity_from_hardware(cold_train), cold_train),
    )
    equilibrium = sim._get_equilibrium()
    record_before = _canonical_bytes(asdict(sim.record))
    ledger_before = _canonical_bytes(sim.atom_ledger.close_report())

    monkeypatch.setattr(
        capacity_coupling,
        "solve_capacity_shadow",
        lambda **_kwargs: CapacityShadowRefusal(
            reason="picard_non_convergence",
            iterations=50,
        ),
    )
    result = sim._compute_capacity_coupling_shadow(equilibrium)

    assert isinstance(result, CapacityShadowRefusal)
    assert not isinstance(result, CapacityShadowResult)
    assert _canonical_bytes(asdict(sim.record)) == record_before
    assert _canonical_bytes(sim.atom_ledger.close_report()) == ledger_before


def test_real_finite_capacity_result_drives_live_short_session_once(monkeypatch):
    active = _real_capacity_sim()
    active.start_campaign(CampaignPhase.C0)
    _capacity, cold_train = active._cold_train_capacity_policy()
    monkeypatch.setattr(
        active,
        "_cold_train_capacity_policy",
        lambda: (FiniteCapacity(1.0e-8), cold_train),
    )
    active.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0e-4},
        source="binding capacity integration fixture",
        material_origin="feedstock",
    )

    capacity = capacity_from_hardware(
        thermal_train_parameters_from_mapping().cold_train
    )
    assert isinstance(capacity, FiniteCapacity)

    shadow_results = []
    real_shadow = active._compute_capacity_coupling_shadow

    def observed_shadow(equilibrium):
        result = real_shadow(equilibrium)
        shadow_results.append(result)
        return result

    active._compute_capacity_coupling_shadow = observed_shadow
    snapshot = active.step()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(active)

    assert len(shadow_results) == 1
    assert isinstance(shadow_results[0], CapacityShadowResult)
    assert sum(
        transition.reason == "overhead_bleed"
        for transition in active.atom_ledger.transitions
    ) == 1
    assert shadow_results[0].mass_closure_error_pct <= 5.0e-12
    surface_diagnostic = active._surface_backpressure_diagnostic
    assert surface_diagnostic["committed_flux_balance"] is True
    committed_balance_flux = active._surface_backpressure_source_flux(
        snapshot.evap_flux
    )
    assert surface_diagnostic["balance_flux_kg_hr"] == (
        committed_balance_flux.species_kg_hr
    )
    staged_partials = active.overhead_model.surface_cover_partials_Pa(
        active.melt
    )
    for species, pressure in shadow_results[0].partial_pressures_Pa.items():
        staged_partials[species] = (
            staged_partials.get(species, 0.0) + max(0.0, float(pressure))
        )
    assert any(
        active._surface_backpressure_partials_Pa.get(species, 0.0)
        != pytest.approx(staged_pressure, rel=1.0e-9, abs=1.0e-12)
        for species, staged_pressure in staged_partials.items()
    )


def test_all_zero_capacity_flux_preserves_and_routes_live_carrier_authority(
    monkeypatch,
):
    active = _real_capacity_sim()
    active.start_campaign(CampaignPhase.C0)
    _capacity, cold_train = active._cold_train_capacity_policy()
    monkeypatch.setattr(
        active,
        "_cold_train_capacity_policy",
        lambda: (FiniteCapacity(1.0e-8), cold_train),
    )
    active.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0e-4},
        source="capacity carrier authority fixture",
        material_origin="feedstock",
    )

    rate_kg_hr = 0.0
    carrier_record = {
        "species_id": "Fe",
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible", "alpha_ref": "test:alpha"},
        "is_refused": False,
        "is_union_flux_eligible": True,
        "is_flux_active": True,
        "validation_status": "validated",
        "verdict_status": "authoritative",
        "certification_ceiling": "validated_point",
    }
    refused_na_record = {
        "species_id": "Na",
        "pressure": {"kind": "refusal", "code": "test_refusal"},
        "flux": {"kind": "refusal", "code": "test_refusal"},
        "is_refused": True,
        "is_union_flux_eligible": False,
        "is_flux_active": False,
        "validation_status": "modeled-PENDING",
        "verdict_status": "status_bearing_non_authoritative",
        "certification_ceiling": "never",
    }
    live_flux = EvaporationFlux(
        species_kg_hr={},
        carrier_authority_by_species={
            "Fe": carrier_record,
            "Na": refused_na_record,
        },
    )
    live_flux.update_totals()

    real_shadow = active._compute_capacity_coupling_shadow

    def solved_shadow(equilibrium):
        result = real_shadow(equilibrium)
        assert isinstance(result, CapacityShadowResult)
        return replace(
            result,
            evaporation_flux_kg_hr={},
        )

    monkeypatch.setattr(active, "_compute_capacity_coupling_shadow", solved_shadow)
    monkeypatch.setattr(
        active,
        "_calculate_evaporation",
        lambda equilibrium, **kwargs: live_flux,
    )
    monkeypatch.setattr(
        active,
        "_apply_analytic_evaporation_depletion",
        lambda flux: flux,
    )

    routed_fluxes = []
    real_route = active.condensation_model.route

    def observed_route(evap_flux, melt):
        routed_fluxes.append(evap_flux)
        return real_route(evap_flux, melt)

    monkeypatch.setattr(active.condensation_model, "route", observed_route)
    active.step()

    assert routed_fluxes
    routed = routed_fluxes[0]
    assert routed.species_kg_hr == {}
    assert routed.carrier_authority_by_species == {
        "Fe": carrier_record,
        "Na": refused_na_record,
    }
    assert active.condensation_model.last_sticking_alpha_provenance_notice[
        "vapour_carrier_authority_by_species"
    ] == {
        "Fe": carrier_record,
        "Na": refused_na_record,
    }
    assert active.condensation_model.last_condensation_authority_by_species[
        "Fe"
    ]["carrier_authority"] == carrier_record
    assert active.condensation_model.last_condensation_authority_by_species[
        "Na"
    ]["carrier_authority"] == refused_na_record
    assert (
        vapour_carrier_authority_status(
            routed.carrier_authority_by_species["Fe"],
            expected_species_id="Fe",
        )
        == VAPOUR_CARRIER_AUTHORITY_AUTHORITATIVE
    )


def test_default_runtime_policy_is_no_cold_train():
    sim = _real_capacity_sim()

    capacity, cold_train = sim._cold_train_capacity_policy()

    assert isinstance(capacity, NoColdTrain)
    assert capacity.reason == "runtime_enforcement_disabled"
    assert cold_train.runtime_enforcement is False


def test_stalled_engine_slot_is_not_recorded_as_a_vapour_refusal(monkeypatch):
    from simulator.melt_backend.magemin import MAGEMinSubprocessSlotWaitExceeded

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0 - 273.15
    equilibrium = sim._get_equilibrium()
    effective_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures, equilibrium
    )

    def stalled(*_args, **_kwargs):
        raise MAGEMinSubprocessSlotWaitExceeded('all slots stalled')

    monkeypatch.setattr(sim, 'build_vapour_batch', stalled)
    with pytest.raises(MAGEMinSubprocessSlotWaitExceeded):
        sim._resolve_evaporation_vapour_batch(
            equilibrium,
            temperature_K=equilibrium.temperature_C + 273.15,
            effective_pressure_source=effective_source,
        )
    assert not sim._last_vapour_batch_resolve_error


def test_missing_gamma_ideal_assertion_reaches_activity_seam(monkeypatch):
    coefficients = dict(melt_activity.MELT_OXIDE_ACTIVITY_COEFFICIENTS)
    coefficients.pop("K2O")
    monkeypatch.setattr(
        melt_activity,
        "MELT_OXIDE_ACTIVITY_COEFFICIENTS",
        coefficients,
    )

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    # 1600 K is inside the K pressure-model domain but outside its 1500 K
    # activity-anchor domain. This isolates t-523: activity uncertainty must
    # remain numeric and flux-driving.
    sim.melt.temperature_C = 1600.0 - 273.15
    equilibrium = sim._get_equilibrium()
    effective_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures, equilibrium
    )

    provenance = sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["K"]
    assert provenance["melt_oxide_activity_model"] == (
        melt_activity.MELT_OXIDE_IDEAL_SOLUTION_MODEL
    )
    assert provenance["melt_oxide_activity_evidence_tier"] == (
        melt_activity.MELT_OXIDE_IDEAL_ASSERTION_TIER
    )
    assert "declared_ideal_solution_activity_assertion" in provenance[
        "melt_oxide_activity_warning"
    ]

    batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        effective_pressure_source=effective_source,
    )
    assert batch is not None
    answer = batch.channel("K")
    activity = answer.source_reaction_activity
    assert activity is not None
    assert activity.verdict is ActivityVerdictKind.STATUS_BEARING_VALUE
    assert activity.reason == "declared_ideal_solution_activity"
    assert activity.evidence_tier == (
        melt_activity.MELT_OXIDE_IDEAL_ASSERTION_TIER
    )
    assert "declared_ideal_solution_activity_assertion" in (activity.detail or "")
    assert activity.evidence_ref is None
    assert answer.is_flux_active


@pytest.mark.parametrize("temperature_K", [1800.0, 2000.0])
def test_flux_activity_operands_retain_every_pressure_carrier(temperature_K):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = temperature_K - 273.15
    equilibrium = sim._get_equilibrium()
    diagnostic = sim._last_vapor_pressure_diagnostic

    controls = sim._evaporation_flux_control_inputs(
        equilibrium,
        overhead_partials_Pa={},
        vapour_batch_flux_pressures_Pa={},
    )

    operands = controls["vapor_pressure_activities"]
    assert set(diagnostic["vapor_pressures_Pa"]) <= set(operands)
    assert operands == diagnostic["activities"]
    assert operands != equilibrium.activity_coefficients


def test_catalog_probe_is_activity_corrected_while_flux_source_stays_pre_rg():
    """RG-1 gateway: catalog P_eff class without a flux-value cutover.

    Each species' band is derived from its verifier-probed effective-vs-pure
    separation so every pure-component reversion is independently red.
    """

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    effective_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures, equilibrium
    )
    batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        effective_pressure_source=effective_source,
    )
    assert batch is not None

    verifier_probe_pa = {
        # MC-5 Ca (2026-08-07): catalog Pref retargeted TE Pref_GR -> JANAF
        # Pref_GF (live move +2.465 dex at this probe's 1873.15 K). The PIN
        # moves +3.096 dex (4.6e-9 -> 5.740e-6 Pa) because the assertion is
        # band-based (within_probe_band ~1.43 dex), so the old pin sat below
        # the old live value. SIGN CHECK: pressure UP, matching more high-T
        # Ca volatilisation. See docs-private/research/2026-08-07-mc5-ca-fix/report.md.
        # b-136 / t-559 posture rework 2026-08-08: Zhang CaTiO3 α remains
        # WITHDRAWN; channel stays live on Hertz-Knudsen ideal α=1.0 as an
        # explicit status-bearing upper bound (missing kinetic α ≠ missing
        # pressure). Ca pressure probe retained. docs-private/research/2026-08-08-rp3-b136/report.md.
        "Ca": 5.740329129667688e-6,
        # b-147 Mg (2026-08-07): TE gas_rail demoted; Pref_GF path. Live catalog
        # probe at 1873.15 K moves 7.3e-3 -> 0.09398 Pa (+1.110 dex). Pref_GF-GR
        # at this T is only +0.565 dex; the extra pin motion is band-based
        # (old pin sat below old live). SIGN CHECK: pressure UP.
        # docs-private/research/2026-08-07-mgfix/report.md
        "Mg": 0.09397692153837497,
        # Constant table gamma (no T*/T / pseudo-binary mid-range).
        # t-538: seam pin unchanged (pre-rg Builtin path); catalog OOR value
        # moves via physical 1/T tangent (see K branch below).
        "K": 0.469,
        "Al": 1.4e-8,
    }
    pure_component_probe_pa = {
        "Ca": 8.35e5,
        "Mg": 6.87e5,
        "K": 4.51e6,
        "Al": 110.2,
    }
    # Premise: the legacy probes give separation R_i = P_pure,i / P_eff,i.
    # Algebra: admit one tenth of that measured log separation,
    # b_i = log10(R_i) / 10. The band therefore admits ratios
    # [R_i^-0.1, R_i^0.1] around P_eff,i, not the full raw separation.
    # Catalog a=1 answers also pass through source-reaction/fO2 evaluation;
    # the isolated re-evaluations below prove none can fit its species' band.
    probe_band_decades = {
        species_id: abs(math.log10(pure_component_probe_pa[species_id] / probe_pa))
        / 10.0
        for species_id, probe_pa in verifier_probe_pa.items()
    }

    def within_probe_band(
        species_id: str, actual: float, reference: float
    ) -> bool:
        return (
            abs(math.log10(actual / reference))
            <= probe_band_decades[species_id]
        )

    temperature_K = equilibrium.temperature_C + 273.15
    original_equilibrium_activities = dict(equilibrium.activity_coefficients)
    original_activities = dict(sim._last_vapor_pressure_diagnostic["activities"])
    original_diagnostic_activities = dict(original_activities)
    assert original_equilibrium_activities == sim._last_high_t_melt_activity["selected_parent_activities"]
    assert original_equilibrium_activities != original_activities
    baseline_catalog_pa: dict[str, float] = {}
    activity_exponents: dict[str, float] = {}
    for species_id, probe_pa in verifier_probe_pa.items():
        answer = batch.channel(species_id)
        assert isinstance(answer.pressure, PressureValue)
        catalog_pa = float(answer.pressure.pa)
        baseline_catalog_pa[species_id] = catalog_pa
        seam_pa = effective_source.pressure_pa(species_id)
        assert seam_pa is not None and seam_pa > 0.0
        assert within_probe_band(species_id, float(seam_pa), probe_pa)
        if species_id == "K":
            # K fit domain ends at 1600 K; this probe is at 1873.15 K → OOR.
            # t-538: OOR value is the physical 1/T-tangent continuation of the
            # Antoine reference (C≠0), not attenuated linear-T slope invention.
            # SIGN CHECK: unit-a log10 Pref at 1873.15 K drops ~0.81 dex vs the
            # prior ×1.5 heating amplification (5.766 → 4.960). Activity-scaled
            # catalog pressure therefore moves DOWN toward the pre-rg seam
            # (~0.71 vs ~0.69 Pa) — they can sit in the same probe band now.
            # Separation catalog≠seam is no longer required; OOR status-bearing
            # mark + a=1 reversion scale (below) still prove the catalog path.
            assert answer.extra.get("out_of_range") is True
            assert answer.extra["status"] == OUT_OF_RANGE_STATUS
            assert answer.extra.get("acquisition_flag")
            assert answer.verdict_status == "status_bearing_non_authoritative"
            assert answer.certification_ceiling == "never"
            assert math.isfinite(catalog_pa) and 0.0 < catalog_pa
            assert catalog_pa < pure_component_probe_pa[species_id]
            # Physical OOR can land near the pre-rg seam; pin the live value
            # so a future regression that re-inflates heating OOR is visible.
            assert catalog_pa == pytest.approx(0.7101916366096568, rel=1.0e-9)
        else:
            assert not answer.extra.get("out_of_range", False)
            assert within_probe_band(species_id, catalog_pa, probe_pa)
            assert within_probe_band(species_id, catalog_pa, float(seam_pa))
        activity = answer.source_reaction_activity
        assert activity is not None
        assert activity.provider == "BuiltinVaporPressureProvider"
        if species_id == "K":
            # b-121: OOD table gamma is status-bearing (not POINT) while the
            # HEAD oodfix seam still publishes PressureValue + FluxEligible.
            assert (
                activity.verdict
                is ActivityVerdictKind.STATUS_BEARING_VALUE
            )
            assert activity.reason == "out_of_gamma_domain"
            assert answer.is_flux_active
        else:
            assert activity.verdict is ActivityVerdictKind.POINT
            assert activity.value == pytest.approx(
                original_activities[species_id], rel=0.0, abs=0.0
            )
        assert activity.evidence_ref is not None
        # Structured external-evidence provenance (INCOMING activity landing).
        assert "DOI " in activity.evidence_ref
        assert "_last_vapor_pressure_diagnostic" not in activity.evidence_ref
        evaluator = sim.vapour_rail_catalog.species[species_id].evaluator
        assert evaluator is not None
        activity_exponents[species_id] = evaluator.activity_exponent
    try:
        for species_id in verifier_probe_pa:
            # Mutate one species at a time from the same baseline. This proves
            # every activity=1 reversion independently leaves its own band.
            mutated_activities = dict(original_activities)
            mutated_activities[species_id] = 1.0
            equilibrium.activity_coefficients = dict(mutated_activities)
            sim._last_vapor_pressure_diagnostic["activities"] = dict(
                mutated_activities
            )
            a1_reversion_batch = sim._resolve_evaporation_vapour_batch(
                equilibrium,
                temperature_K=temperature_K,
                effective_pressure_source=effective_source,
            )
            assert a1_reversion_batch is not None
            a1_answer = a1_reversion_batch.channel(species_id)
            assert isinstance(a1_answer.pressure, PressureValue)
            assert a1_answer.source_reaction_activity is not None
            assert a1_answer.source_reaction_activity.value == pytest.approx(1.0)
            if batch.channel(species_id).extra.get("out_of_range", False):
                exponent = activity_exponents[species_id]
                assert exponent > 0.0
                expected_scale = (1.0 / original_activities[species_id]) ** exponent
                assert (
                    float(a1_answer.pressure.pa) / baseline_catalog_pa[species_id]
                ) == pytest.approx(expected_scale, rel=1.0e-12, abs=0.0)
            seam_pa = effective_source.pressure_pa(species_id)
            assert seam_pa is not None and seam_pa > 0.0
            assert not within_probe_band(
                species_id,
                float(a1_answer.pressure.pa),
                float(seam_pa),
            )
    finally:
        equilibrium.activity_coefficients = original_equilibrium_activities
        sim._last_vapor_pressure_diagnostic["activities"] = (
            original_diagnostic_activities
        )

    # Source-reaction oxygen fugacity is intrinsic melt fO2, not transport
    # headspace pO2. Varying only transport pO2 must leave catalog P_eff fixed.
    original_catalog_pa = {
        species_id: float(batch.channel(species_id).pressure.pa)
        for species_id in verifier_probe_pa
    }
    sim._last_vapor_pressure_diagnostic["pO2_bar"] = 1.0e-3
    transport_mutation_batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=temperature_K,
        effective_pressure_source=effective_source,
    )
    assert transport_mutation_batch is not None
    for species_id, expected_pa in original_catalog_pa.items():
        assert transport_mutation_batch.channel(species_id).pressure.pa == (
            pytest.approx(expected_pa, rel=0.0, abs=0.0)
        )

    # The exact intrinsic fO2 used by the pressure solve is carried on that
    # solve's diagnostic. A later/mismatched EquilibriumResult.fO2_log must not
    # retune catalog P_eff while activities and the effective seam stay fixed.
    assert sim._last_vapor_pressure_diagnostic["source_reaction_fO2_bar"] > 0.0
    equilibrium_fO2_log = equilibrium.fO2_log
    equilibrium.fO2_log = float(equilibrium_fO2_log) + 6.0
    result_mutation_batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=temperature_K,
        effective_pressure_source=effective_source,
    )
    equilibrium.fO2_log = equilibrium_fO2_log
    assert result_mutation_batch is not None
    for species_id, expected_pa in original_catalog_pa.items():
        assert result_mutation_batch.channel(species_id).pressure.pa == (
            pytest.approx(expected_pa, rel=0.0, abs=0.0)
        )

    # Golden-neutral cutover guard: batch channels own eligibility, but the
    # numeric operand still comes from the typed equilibrium-backend seam.
    flux_pressures, flux_report = flux_pressures_from_batch(
        batch,
        effective_pressure_source=effective_source,
    )
    assert flux_report["selection_source"] == (
        "equilibrium_backend_effective_pressure_pre_rg"
    )
    for species_id in verifier_probe_pa:
        assert flux_pressures[species_id] == pytest.approx(
            effective_source.pressure_pa(species_id), rel=0.0, abs=0.0
        )
        assert flux_report["selected_pressure_source_by_species"][species_id] == (
            effective_source.source_id
        )
    # b-145: TiO/TiO2_gas status-bearing OOR flux-eligible. b-136 posture
    # rework keeps them live via Hertz-Knudsen ideal α=1.0 upper bound after
    # Zhang cascade proxy withdrawal (refuse would zero Ti flux and negate
    # the observable effect of the b-145 pressure fix).
    for species_id in ("TiO", "TiO2_gas"):
        answer = batch.channel(species_id)
        assert isinstance(answer.pressure, PressureValue)
        assert isinstance(answer.flux, FluxEligible)
        assert answer.extra.get("out_of_range") is True
        assert answer.extra["status"] == OUT_OF_RANGE_STATUS
        assert answer.extra.get("acquisition_flag")
        assert answer.verdict_status == "status_bearing_non_authoritative"
        assert answer.certification_ceiling == "never"
        seam_pa = effective_source.pressure_pa(species_id)
        assert seam_pa is not None and math.isfinite(seam_pa) and seam_pa > 0.0
        assert flux_pressures[species_id] == pytest.approx(
            seam_pa, rel=0.0, abs=0.0
        )
        assert species_id in flux_report["extrapolated_flux_species"]
        assert flux_report["selected_pressure_source_by_species"][species_id] == (
            effective_source.source_id
        )
    assert batch.channel("K").extra.get("out_of_range") is True
    assert flux_pressures["K"] != pytest.approx(
        batch.channel("K").pressure.pa, rel=1.0e-6
    )
    assert "K" in flux_report["extrapolated_flux_species"]

    assert effective_source.source_id == (
        "equilibrium_backend_effective_pressure_pre_rg"
    )


def test_catalog_intrinsic_fo2_refuses_without_exact_solve_diagnostic():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    temperature_K = equilibrium.temperature_C + 273.15
    diagnostic = dict(sim._last_vapor_pressure_diagnostic)
    assert diagnostic["pO2_bar"] > 0.0
    assert math.isfinite(float(equilibrium.fO2_log))

    # Keep valid transport and EquilibriumResult redox values available. The
    # catalog must still refuse when the exact intrinsic fO2 carried by the
    # pressure solve is absent or malformed; neither is an admissible fallback.
    for mutation in ("missing", "malformed"):
        mutated_diagnostic = dict(diagnostic)
        if mutation == "missing":
            mutated_diagnostic.pop("source_reaction_fO2_bar")
        else:
            mutated_diagnostic["source_reaction_fO2_bar"] = "bogus"
        sim._last_vapor_pressure_diagnostic = mutated_diagnostic
        batch = sim._resolve_evaporation_vapour_batch(
            equilibrium,
            temperature_K=temperature_K,
            effective_pressure_source=EffectivePressureSource(
                "test_no_flux_activation",
                {},
            ),
        )
        assert batch is not None
        for species_id in ("Ca", "Mg", "K", "Al"):
            answer = batch.channel(species_id)
            assert isinstance(answer.pressure, PressureRefusal)
            assert "intrinsic_melt oxygen fugacity" in (
                answer.extra.get("detail") or ""
            )


@pytest.mark.parametrize("large", [False, True])
def test_booked_oxygen_limits_chromium_after_producers_are_withheld(large):
    sim = _real_capacity_sim()
    # TiO and AlO each release 9e-13 kg O2, below the booking floor.
    # Cr2O3 + 1/2 O2 -> 2 CrO2. At the larger draw, 1e-8 kg of
    # opening O2 funds part of the CrO2 even without either producer.
    stock = 1e-8 if large else 0.
    if stock:
        sim.atom_ledger.load_external("process.overhead_gas", {"O2": stock},
                                      source="test", material_origin="reagent")
    rates = {"TiO": 9e-13 * 63.866 / 15.999, "AlO": 9e-13 * 42.9805385 / 7.9995,
             "CrO2": 1e-6 if large else 4e-12 * 83.9941 / 7.9995}
    flux = sim._apply_analytic_evaporation_depletion(EvaporationFlux(species_kg_hr=rates))
    before = flux.species_kg_hr["CrO2"]
    sim._withhold_unbookable_vapour(flux)
    assert not {"TiO", "AlO"}.intersection(flux.species_kg_hr)
    for sp, rate in flux.species_kg_hr.items():
        sim._credit_evaporation_transition(
            sp, rate, rate, sim.vapor_pressures["oxide_vapors"][sp],
            apply_evaporative_redox_source_terms=False,
        )
    if large:
        assert 0 < flux.species_kg_hr["CrO2"] < before
    else:
        assert not flux.species_kg_hr
    assert sim.atom_ledger.assert_balanced()


@pytest.mark.parametrize("cro2", [.4, .0013428976012480863])
def test_trace_consumer_is_funded_after_the_larger_draw(cro2):
    """0.004 mol O2: CrO2 takes nearly all, the trace CrO3 books last.

    At .00134 kg/h the two draws sum to the stock exactly: CrO2 takes
    .0952388 and CrO3 .2400016 kg O2/kg, together 1.27992e-4 kg.
    """
    sim = _real_capacity_sim()
    sim.atom_ledger.load_external_mol("process.overhead_gas", {"O2": .004},
                                      source="test", material_origin="reagent")
    rates = {"CrO2": cro2, "CrO3": 4e-7, "TiO": 9e-13 * 63.866 / 15.999}
    flux = EvaporationFlux(species_kg_hr=rates)
    if cro2 == .4:  # the other rate already is a depleted one
        flux = sim._apply_analytic_evaporation_depletion(flux)
    sim._withhold_unbookable_vapour(flux)
    assert set(flux.species_kg_hr) == {"CrO2", "CrO3"}
    for sp in ("CrO2", "CrO3"):
        rate = flux.species_kg_hr[sp]
        sim._credit_evaporation_transition(
            sp, rate, rate, sim.vapor_pressures["oxide_vapors"][sp],
            apply_evaporative_redox_source_terms=False,
        )
    # Cr2O3 + 1/2 O2 -> 2 CrO2 and + 3/2 O2 -> 2 CrO3 use the whole stock.
    gas = sim.atom_ledger.mol_by_account("process.overhead_gas")
    assert gas["CrO2"] / 4 + gas["CrO3"] * 3 / 4 == pytest.approx(.004, rel=1e-13)
    assert sim.atom_ledger.assert_balanced()


@pytest.mark.parametrize("pO2_mbar", [0., 1.])
def test_sweep_oxygen_of_the_hour_funds_cro2(pO2_mbar):
    """No O2 in the gas at the start; only the N2 sweep can bring it."""
    from simulator.state import Atmosphere

    sim = _real_capacity_sim()
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.temperature_C = 1600.
    sim.melt.p_total_mbar, sim.melt.pO2_mbar = 10., pO2_mbar
    assert not sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2")
    flux = sim._apply_analytic_evaporation_depletion(
        EvaporationFlux(species_kg_hr={"CrO2": .001}))
    # 1/4 mol O2 per mol CrO2: 0.001 kg/h needs 0.00298 mol. The 0.01 mol/s
    # sweep at pO2/pN2 = 1/9 brings 0.01 * 3600 / 9 = 4 mol.
    need = .001 / .0839941 / 4
    if pO2_mbar:
        assert sim._surface_inlet_o2_mol() == pytest.approx(4., rel=1e-9)
        # First-order draw on 4 mol loses need/8 = 0.04 %; the parent oxide
        # stock is far larger than either.
        assert need < .003
        assert flux.species_kg_hr["CrO2"] == pytest.approx(.001, rel=2e-3)
    else:
        assert flux.species_kg_hr.get("CrO2", 0.) == 0.


@pytest.mark.parametrize("iron_kg_hr", [4e-6, 2.4e-5])
def test_c0_scaled_transport_stays_at_or_below_capacity(iron_kg_hr):
    sim = _real_capacity_sim()
    sim.melt.campaign = CampaignPhase.C0
    sim.melt.temperature_C = 1600.
    sim.melt.p_total_mbar = 0.
    sim._overhead_headspace_config["enabled"] = False
    flux = EvaporationFlux(species_kg_hr={"Fe": iron_kg_hr, "Na": 1.})
    flux.update_totals()
    sim._cap_c0_joint_release_to_pipe_capacity(flux)
    transport = sim.overhead_model.estimate_transport_state(
        flux, sim.melt, p_downstream_bar=sim._headspace_downstream_pressure_bar(None),
    )
    assert 0. < transport["pipe_capacity_used_pct"] <= 100.


@pytest.mark.parametrize("species,mass,nu", [("TiO", .063866, .5), ("AlO", .0429805385, .25)])
@pytest.mark.parametrize("oxygen_kg", [5e-13, 2e-12])
def test_coupled_oxygen_booking_floor(species, mass, nu, oxygen_kg):
    sim = _real_capacity_sim()
    # Invert n(O2) = nu * n(vapour) for one hour. Both product and
    # parent clear the floor, so only the coproduct decides admission.
    rate = oxygen_kg / .031998 * mass / nu
    flux = EvaporationFlux(species_kg_hr={species: rate}, total_kg_hr=rate)
    withheld = sim._withhold_unbookable_vapour(flux)
    _, transition = sim._credit_evaporation_transition(
        species, rate, rate, sim.vapor_pressures["oxide_vapors"][species],
        apply_evaporative_redox_source_terms=False, return_transition=True,
    )
    if oxygen_kg <= 1e-12:
        assert withheld and not flux.species_kg_hr and transition is None
        record = sim._last_evaporation_flux_diagnostic["coupled_stoichiometric_leg_floor"][species]
        assert record["rate_kg_hr"] == rate
        assert record["subfloor_legs_kg"]["oxygen_coproduct"] == pytest.approx(
            oxygen_kg, rel=1e-12, abs=0.)
    else:
        assert not withheld and flux.species_kg_hr == {species: rate}
        assert transition.reason == f"evaporate_{species}"
        gas = sim.atom_ledger.kg_by_account("process.overhead_gas")
        assert gas[species] == pytest.approx(rate, rel=1e-12, abs=0.)
        assert gas["O2"] == pytest.approx(oxygen_kg, rel=1e-12, abs=0.)


def test_c0_subfloor_alo_wall_leg_retains_whole_parcel():
    from simulator.condensation import CondensationRouteResult
    from simulator.state import PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    # 1e-8 kg AlO clears the evaporation floor, but its 5e-5 wall
    # fraction gives 5e-13 kg < 1e-12 kg. The entire parcel waits.
    kg = 1e-8
    data = sim.vapor_pressures["oxide_vapors"]["AlO"]
    sim._credit_evaporation_transition(
        "AlO", kg, kg, data, apply_evaporative_redox_source_terms=False,
    )
    route = CondensationRouteResult(
        wall_deposit_fraction_by_species={"AlO": 5e-5},
        wall_deposit_account_fractions_by_species={
            "AlO": {PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[0]: 1.0},
        },
    )
    sim._dispatch_condensation_route("AlO", kg, {}, route)
    assert sim.atom_ledger.transitions[-1].reason == "retain_condensation_holdup_AlO"
    held = sim.atom_ledger.kg_by_account("process.condensation_retained_holdup")
    assert held["AlO"] == pytest.approx(kg, rel=1e-15)


def test_default_off_preserves_hot_fe_redox_split_head_result(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    monkeypatch.setattr(
        sim,
        "_compute_capacity_coupling_shadow",
        lambda _equilibrium: (_ for _ in ()).throw(
            AssertionError("default-off live path must not compute capacity")
        ),
    )

    snapshot = sim.step()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)
    # The first C0 step uses d-252's 1 mbar Ar cover and 200 C/h ramp. The
    # diagnostic keeps the raw provider rate and coupled-leg withholding
    # separate from the snapshot's committed flux.
    ceiling_flux_species = {"Ca", "CaO_gas", "TiO2_gas"}
    from tests.studio_pin_support import capacity_pin_values

    pins = capacity_pin_values(snapshot)
    flux_diagnostic = sim._last_evaporation_flux_diagnostic
    withheld = flux_diagnostic.get("coupled_stoichiometric_leg_floor", {})
    transition_reasons = tuple(t.reason for t in sim.atom_ledger.transitions)
    # Premise: 2dd36665f9 routes evaporation coproduct O2 into the same-hour
    # gas, changing surface pO2 and each oxide's P_eq. Algebra: the published
    # carrier law solves q=K(P_eq-p)=C(p-p_sink), hence
    # q=K*C*(P_eq-p_sink)/(K+C). The input to depletion is q_after_inventory times
    # M*3600. Units: K,C are mol/(s Pa), P is Pa, q is mol/s, and M*3600
    # yields kg/hr. Limit: this checks each recorded carrier against the same
    # hour's diagnostic; the aggregate non-P absolute pin remains regen-pending.
    assert ceiling_flux_species <= set(
        snapshot.evap_flux.alpha_authority_status_by_species
    )
    assert {
        snapshot.evap_flux.alpha_authority_status_by_species[species]
        for species in ceiling_flux_species
    } == {"analytical_upper_bound"}
    assert sim._alpha_authority_status_by_species_engaged == (
        snapshot.evap_flux.alpha_authority_status_by_species
    )

    assert sim._equipment is not None
    assert snapshot.overhead.initial_throat_area_m2 == pytest.approx(
        sim._equipment.pipe.initial_throat_area_m2
    )

    surface = sim._surface_backpressure_diagnostic
    closed_terms = surface["closed_form_terms"]
    series = sim._last_evaporation_flux_diagnostic[
        "evaporation_series_resistance"
    ]
    records = {
        str(record["species"]): record
        for record in sim._surface_equilibrium_species_records
    }
    # FeO -> Fe + 1/2 O2. At the melt P_Fe scales as 1/sqrt(pO2),
    # approaching its reference at pO2_ref. Use the interface after melt uptake.
    published_oxygen_pa = surface["interface_oxygen_Pa"]
    fe = records["Fe"]
    assert fe["p_o2_exponent"] == -0.5
    assert series["Fe"]["P_eq_Pa"] == pytest.approx(
        fe["p_eq_ref_Pa"] * math.sqrt(fe["p_o2_ref_Pa"] / published_oxygen_pa),
        rel=1.0e-12, abs=1.0e-12,
    )
    # A first-order stock with draw D [kg/h] from mass m [kg] loses
    # m*(1-exp(-x)) in dt hours, x=D*dt/m. Divide by D*dt to get
    # each carrier's common parent factor, tending to one at zero draw.
    # CrO2 and CrO3 then share a second such factor for oxygen. This
    # one-hour tick starts empty, so its stock is the same-hour gas
    # coproduct (kg/h times 1 h), excluding oxygen sent to the buffer.
    depletion = flux_diagnostic["parent_oxide_depletion"]
    parent_factor = {}
    oxygen_rates = {}
    for species, row in depletion.items():
        x = row["total_parent_draw_kg_hr"] * row["interval_hr"] / row["available_parent_kg"]
        parent_factor[species] = -math.expm1(-x) / x
        data = (sim.vapor_pressures["metals"].get(species)
                or sim.vapor_pressures["oxide_vapors"].get(species, {}))
        stoich = sim._evaporation_stoich(species, data)
        if stoich.get("oxygen_destination") != "reservoir.fo2_buffer":
            oxygen_rates[species] = (
                row["raw_rate_kg_hr"] * parent_factor[species]
                * stoich.get("O2_per_product_kg", 0.0)
            )
    # TiO2 -> TiO + 1/2 O2 and Al2O3 -> 2 AlO + 1/2 O2. Lower
    # interface pO2 raises P_eq as pO2^-1/2 and pO2^-1/4 respectively.
    # The floor applies to the solved, depleted rate over one hour:
    # kg vapour / (kg/mol) * mol O2 per mol vapour * kg/mol O2.
    oxygen_mass = resolve_species_formula(
        "O2", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    for species, oxygen_per_mol in (("TiO", 0.5), ("AlO", 0.25)):
        assert float(flux_diagnostic["evaporation_flux_kg_hr"][species]) > 0.0
        vapor_mass = resolve_species_formula(
            species, sim.species_formula_registry
        ).molar_mass_kg_per_mol()
        rate = depletion[species]["raw_rate_kg_hr"] * parent_factor[species]
        oxygen_leg_kg = rate / vapor_mass * oxygen_per_mol * oxygen_mass
        assert oxygen_leg_kg > 0.0
        if oxygen_leg_kg <= _NONTRIVIAL_FLUX_KG_HR:
            record = withheld[species]
            assert record["rate_kg_hr"] == pytest.approx(rate, rel=1e-12, abs=0.0)
            assert record["subfloor_legs_kg"]["oxygen_coproduct"] == pytest.approx(
                oxygen_leg_kg, rel=1e-12, abs=0.0,
            )
            assert species not in snapshot.evap_flux.species_kg_hr
            assert f"evaporate_{species}" not in transition_reasons
        else:
            assert species not in withheld
            assert snapshot.evap_flux.species_kg_hr[species] == pytest.approx(
                rate, rel=1e-12, abs=0.0,
            )
            assert f"evaporate_{species}" in transition_reasons

    draw = -math.fsum(v for v in oxygen_rates.values() if v < 0)
    supply = math.fsum(v for v in oxygen_rates.values() if v > 0)
    assert supply > draw > 0.0
    oxygen_factor = -math.expm1(-draw / supply) / (draw / supply)
    for species, term in closed_terms.items():
        conductance = float(term["K_mol_s_Pa"])
        escape = float(term["C_mol_s_Pa"])
        equilibrium_pa = float(term["P_eq_Pa"])
        sink_pa = float(term["p_sink_Pa"])
        assert species in series
        # Premise: closed_form_terms retain the inner solve operands, while a
        # depletion-coupled commit republishes the actual surface vector on
        # the series row. Algebra compares that row to the published interface
        # oxygen pressure, not to the pre-depletion solve's pO2. Units are Pa (series
        # stores bar). Limit: both vectors coincide when inventory depletion
        # does not change the solved flow.
        assert float(series[species]["pO2_bar"]) * PA_PER_BAR == pytest.approx(
            published_oxygen_pa, rel=1.0e-12, abs=1.0e-12
        )
        record = records[species]
        reference_pa = float(record["p_o2_ref_Pa"])
        exponent = float(record["p_o2_exponent"])
        assert reference_pa > 0.0 and published_oxygen_pa > 0.0
        published_provider_eq_pa = (
            sim.overhead_model._surface_equilibrium_pressure_Pa(
                record, published_oxygen_pa
            )
        )
        assert float(series[species]["P_eq_Pa"]) == pytest.approx(
            published_provider_eq_pa, rel=1.0e-12, abs=1.0e-12
        )
        inner_oxygen_pa = float(term["oxygen_partial_Pa"])
        inner_provider_eq_pa = (
            sim.overhead_model._surface_equilibrium_pressure_Pa(
                record, inner_oxygen_pa
            )
        )
        assert equilibrium_pa == pytest.approx(
            inner_provider_eq_pa, rel=1.0e-12, abs=1.0e-12
        )
        second_pO2_pa = 2.0 * published_oxygen_pa
        # Premise: the catalog mass-action exponent is -1/n for the
        # pO2-dependent carrier. Algebra gives P_eq(p2)=P_eq(p_ref)*
        # (p2/p_ref)^(-1/n); asking the same surface provider at 2*pO2
        # independently exercises the published law. Pressures are Pa and
        # the ratio is dimensionless. Limit: zero-exponent carriers retain
        # their reference P_eq, and this check covers only recorded records.
        second_provider_eq_pa = (
            sim.overhead_model._surface_equilibrium_pressure_Pa(
                record, second_pO2_pa
            )
        )
        second_expected_eq_pa = float(record["p_eq_ref_Pa"]) * (
            second_pO2_pa / reference_pa
        ) ** exponent
        assert second_provider_eq_pa == pytest.approx(
            second_expected_eq_pa, rel=1.0e-12, abs=1.0e-12
        )
        # The closed-form q identity uses its own inner-solve oxygen and P_eq
        # fields below; these are intentionally distinct from the published
        # post-depletion partials when finite inventory changes the flux.
        assert conductance > 0.0 and escape > 0.0
        closed_q = (
            conductance * escape * (equilibrium_pa - sink_pa)
            / (conductance + escape)
        )
        assert float(term["q_mol_s"]) == pytest.approx(
            closed_q, rel=1.0e-9, abs=1.0e-18
        )
        inventory_q = float(term.get("q_after_inventory_mol_s", term["q_mol_s"]))
        expected_kg_hr = (
            inventory_q
            * resolve_species_formula(
                species, sim.species_formula_registry
            ).molar_mass_kg_per_mol()
            * 3600.0
        )
        expected_kg_hr *= parent_factor[species]
        if oxygen_rates.get(species, 0.0) < 0.0:
            expected_kg_hr *= oxygen_factor
        # At the coupled leg floor the solved kg/h is wholly withheld.
        # Otherwise it is committed and must appear in the snapshot.
        if species in withheld:
            assert float(withheld[species]["rate_kg_hr"]) == pytest.approx(
                expected_kg_hr, rel=1.0e-9, abs=1.0e-18
            )
        else:
            assert snapshot.evap_flux.species_kg_hr.get(species, 0.0) == pytest.approx(
                expected_kg_hr, rel=1.0e-9, abs=1.0e-18
            )
    # Only positive committed rates supply gas. Their evaporation must
    # precede the post-batch iron settle and the final overhead bleed,
    # independent of the traversal order of unrelated carrier species.
    settle = transition_reasons.index("fe_redox_respeciation")
    assert settle < transition_reasons.index("overhead_bleed")
    for species, rate in snapshot.evap_flux.species_kg_hr.items():
        if rate > 0.0:
            assert f"evaporate_{species}" in transition_reasons[:settle]
    # Starting empty, the one-hour Ca input [kg/h times 1 h] splits
    # into condensate, residual stock and offgas [kg]. When the solved
    # pV/RT stock consumes the remainder the terminal leg vanishes.
    condensed_ca = math.fsum(
        lot.species_kg.get("Ca", 0.0)
        for transition in sim.atom_ledger.transitions
        if transition.reason == "condense_Ca"
        for lot in transition.debits if lot.account == "process.overhead_gas"
    )
    assert condensed_ca > 0.0
    assert sim.atom_ledger.kg_by_account("terminal.offgas").get("Ca", 0.) > 0.
    assert snapshot.evap_flux.species_kg_hr["Ca"] == pytest.approx(
        condensed_ca
        + sim.atom_ledger.kg_by_account("process.overhead_gas").get("Ca", 0.0)
        + sim.atom_ledger.kg_by_account("terminal.offgas").get("Ca", 0.0),
        rel=1.0e-9, abs=1.0e-18,
    )
    # d-237 retains phosphorus in C0, omitting these carriers from the ledger.
    assert {"evaporate_P2", "evaporate_PO", "evaporate_PO2"}.isdisjoint(
        transition.reason for transition in sim.atom_ledger.transitions
    )
    assert "Ti" not in snapshot.evap_flux.species_kg_hr
    assert "Ti" not in snapshot.evap_flux.alpha_authority_status_by_species
    assert snapshot.mass_balance_error_pct <= 5.0e-12
    assert pins["non_phosphorus_kg_hr"] == pytest.approx(
        CAPACITY_NON_PHOSPHORUS_KG_HR_REGEN, rel=1e-12, abs=1e-12
    )


def test_default_off_c0_pipe_cap_preserves_hot_fe_redox_split_head_result(monkeypatch):
    sim = _real_capacity_sim()
    sim.campaign_mgr.campaigns["C0"]["p_total_mbar_default"] = 0.0
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    monkeypatch.setattr(
        sim,
        "_compute_capacity_coupling_shadow",
        lambda _equilibrium: (_ for _ in ()).throw(
            AssertionError("default-off live path must not compute the capacity shadow")
        ),
    )

    phosphorus_carriers = _STAGE0_PHOSPHORUS_VAPOUR_CARRIERS
    p2o5_source_kg = sim.atom_ledger.kg_by_account("process.cleaned_melt")["P2O5"]
    p2o5_projection_kg = sim.melt.composition_kg["P2O5"]
    source_before_kg = float(
        sim.atom_ledger.total_kg_by_account("process.cleaned_melt")
    )
    transport_calls = _record_transport_estimates(sim)

    snapshot = sim.step()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)

    # Default-off skips the optional shadow. This step still hits the
    # mandatory C0 pipe cap: one estimate is over capacity. Admitted
    # release plus withheld kg/h equals that capacity. Admitted release
    # does not.
    binding = [
        call
        for call in transport_calls
        if call["demand_kg_hr"] > call["capacity_kg_hr"]
    ]
    assert len(binding) == 1
    demand_kg_hr = binding[0]["demand_kg_hr"]
    capacity_kg_hr = binding[0]["capacity_kg_hr"]
    demand_species = binding[0]["species_kg_hr"]
    cap_record = sim._last_subsolidus_bakeout["transport_cap"]
    assert cap_record["demand_kg_hr"] == pytest.approx(
        demand_kg_hr, rel=0.0, abs=0.0
    )
    assert cap_record["capacity_kg_hr"] == pytest.approx(
        capacity_kg_hr, rel=0.0, abs=0.0
    )
    scale = math.nextafter(capacity_kg_hr / demand_kg_hr, 0.0)
    assert cap_record["scale"] == scale
    released_kg_hr = snapshot.evap_flux.total_kg_hr
    released_species = {
        str(species): float(rate)
        for species, rate in snapshot.evap_flux.species_kg_hr.items()
        if float(rate) > 0.0
    }
    # Same operands as the binding call: its capacity, the committed
    # flux, and the kg/h the cap flagged instead of relabelling.
    # One ulp. The 1e-12 floor is not this equality's tolerance.
    withheld_records = (
        getattr(sim, "_last_evaporation_flux_diagnostic", {}) or {}
    ).get("coupled_stoichiometric_leg_floor") or {}
    withheld_rates: list[float] = []
    for species, record in withheld_records.items():
        assert isinstance(record, dict), species
        rate = float(record["rate_kg_hr"])
        assert rate > 0.0, species
        assert str(species) not in released_species, species
        withheld_rates.append(rate)
    withheld_flagged = math.fsum(withheld_rates)
    # The operands are the committed species rates and the flagged rates,
    # not a second conductance. fsum is their sum rounded once.
    assert released_kg_hr <= capacity_kg_hr
    assert abs(
        math.fsum((*released_species.values(), *withheld_rates))
        - capacity_kg_hr
    ) <= math.ulp(capacity_kg_hr)
    assert abs(
        (released_kg_hr + withheld_flagged) - capacity_kg_hr
    ) <= math.ulp(capacity_kg_hr)
    # A fold onto the largest admitted species would put that species
    # above its own scaled share of the measured inlet.
    for species, released_i in released_species.items():
        own_share = demand_species.get(species, 0.0) * scale
        assert released_i <= own_share + 4.0 * math.ulp(
            max(own_share, released_i)
        ), species
    assert demand_kg_hr - capacity_kg_hr > _NONTRIVIAL_FLUX_KG_HR

    def _committed_vapor_kg(species: str) -> float:
        credited = 0.0
        for transition in sim.atom_ledger.transitions:
            if transition.reason != f"evaporate_{species}":
                continue
            for lot in transition.credits:
                credited += float(lot.species_kg.get(species, 0.0))
        return credited

    retained_total_kg = 0.0
    for species in set(demand_species) | set(released_species):
        demand_i = demand_species.get(species, 0.0)
        released_i = released_species.get(species, 0.0)
        committed_i = _committed_vapor_kg(species)
        retained_i = demand_i - committed_i
        assert abs(committed_i - released_i) <= _NONTRIVIAL_FLUX_KG_HR
        assert abs(retained_i - (demand_i - released_i)) <= _NONTRIVIAL_FLUX_KG_HR
        retained_total_kg += retained_i
    assert abs(
        retained_total_kg - (demand_kg_hr - released_kg_hr)
    ) <= _NONTRIVIAL_FLUX_KG_HR
    # The one-hour release counts the full oxide vapour. Condensation
    # returns O2 to the gas (4 CrO2 -> 2 Cr2O3 + O2 and 4 CrO3 ->
    # 2 Cr2O3 + 3 O2). After melt uptake, the rest leaves through the
    # bleed or stays in the initially empty headspace as pV/(RT) mol.
    returned_o2_kg = math.fsum(
        lot.species_kg.get(OXYGEN_SPECIES, 0.0)
        for transition in sim.atom_ledger.transitions
        if transition.reason in ("condense_CrO2", "condense_CrO3")
        for lot in transition.credits if lot.account == "process.overhead_gas"
    )
    assert returned_o2_kg > 0.0
    # The cap leaves less O2 than the melt can take, so iron absorbs the
    # whole release net of what CrO2 and CrO3 drew (8.9229e-5 kg). No O2
    # flows past the walls: a known zero, not a missing value. The only O2
    # in the gas is what the chromium deposit gives back (3.1042e-9 kg).
    surface = sim._surface_backpressure_diagnostic
    assert OXYGEN_SPECIES not in surface["partial_pressures_Pa"]
    assert surface["duct_wall_pO2_Pa"] == 0.0
    vapour_o2_kg = math.fsum(
        sign * lot.species_kg.get(OXYGEN_SPECIES, 0.0)
        for transition in sim.atom_ledger.transitions
        if transition.reason.startswith("evaporate_")
        for sign, lots in ((1, transition.credits), (-1, transition.debits))
        for lot in lots if lot.account == "process.overhead_gas"
    )
    uptake_o2_kg = math.fsum(
        lot.species_kg.get(OXYGEN_SPECIES, 0.0)
        for transition in sim.atom_ledger.transitions
        if transition.reason == "fe_redox_respeciation"
        for lot in transition.debits
    )
    assert uptake_o2_kg == pytest.approx(vapour_o2_kg, rel=1e-12)
    retained_pa = surface["retained_partials_Pa"][OXYGEN_SPECIES]
    assert retained_pa > 0.0
    retained_mol = retained_pa * sim._headspace_volume_m3() / (
        GAS_CONSTANT * sim._headspace_temperature_K()
    )
    retained_o2_kg = sim.atom_ledger.kg_by_account("process.overhead_gas")[OXYGEN_SPECIES]
    bleed_o2_kg = 0.0
    for transition in sim.atom_ledger.transitions:
        if transition.reason != "overhead_bleed":
            continue
        for lot in transition.credits:
            bleed_o2_kg += float(lot.species_kg.get(OXYGEN_SPECIES, 0.0))
    # The stock is the small difference of the hour's O2 inflow and
    # outflow, about 3e-11 kg of 9e-5 kg moved. Compare in kg with the
    # floor of the mass closures below. The two owners agree to 1e-17 kg.
    assert retained_o2_kg + bleed_o2_kg == pytest.approx(returned_o2_kg, rel=1e-9)
    assert abs(
        retained_o2_kg
        - retained_mol * resolve_species_formula(
            OXYGEN_SPECIES, sim.species_formula_registry
        ).molar_mass_kg_per_mol()
    ) <= _NONTRIVIAL_FLUX_KG_HR
    source_after_kg = float(
        sim.atom_ledger.total_kg_by_account("process.cleaned_melt")
    )
    assert abs(snapshot.melt_mass_kg - source_after_kg) <= _NONTRIVIAL_FLUX_KG_HR
    assert abs(
        (source_before_kg - source_after_kg) - (released_kg_hr + bleed_o2_kg + retained_o2_kg - returned_o2_kg)
    ) <= _NONTRIVIAL_FLUX_KG_HR
    assert sim._subsolidus_pending_release is None
    assert snapshot.mass_balance_error_pct <= 5.0e-12
    assert snapshot.overhead.transport_saturation_pct == pytest.approx(
        100.0,
        rel=0.0,
        abs=100.0 * _NONTRIVIAL_FLUX_KG_HR / capacity_kg_hr,
    )
    assert snapshot.hour == 1

    assert set(phosphorus_carriers).isdisjoint(snapshot.evap_flux.species_kg_hr)
    reasons = {
        transition.reason for transition in sim.atom_ledger.transitions
    }
    assert {
        f"evaporate_{carrier}" for carrier in phosphorus_carriers
    }.isdisjoint(reasons)
    assert {
        f"condense_{carrier}" for carrier in phosphorus_carriers
    }.isdisjoint(reasons)
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt")["P2O5"] == (
        p2o5_source_kg
    )
    assert sim.melt.composition_kg["P2O5"] == p2o5_projection_kg
    for carrier in phosphorus_carriers:
        authority = sim.condensation_model.last_condensation_authority_by_species.get(
            carrier
        )
        if authority is None:
            continue
        assert authority.get("mass_disposition") != "declared_cleanup_offgas"
        evidence = authority.get("routing_authorization") or {}
        assert evidence.get("stage") != "stage0_p_carriers"
        assert authority.get("remaining_mass_kg_hr") in (None, 0.0)
    assert "evaporate_Fe" in reasons
    assert "condense_Fe" in reasons
    assert "fe_redox_respeciation" in reasons

    assert sim._equipment is not None
    assert snapshot.overhead.initial_throat_area_m2 == pytest.approx(
        sim._equipment.pipe.initial_throat_area_m2
    )

    payload = _load_yaml("thermal_train_params.yaml")
    payload["cold_train"]["runtime_enforcement"]["value"] = True
    params = thermal_train_parameters_from_mapping(payload)
    monkeypatch.setattr(
        "simulator.thermal_train.thermal_train_parameters_from_mapping",
        lambda payload=None: params,
    )
    enforced = _real_capacity_sim()
    enforced.start_campaign(CampaignPhase.C0)
    enforced.melt.temperature_C = 1600.0
    calls = []

    def finite_capacity_engaged(_equilibrium):
        calls.append(True)
        return CapacityShadowRefusal("finite_capacity_engaged", 0)

    monkeypatch.setattr(
        enforced,
        "_compute_capacity_coupling_shadow",
        finite_capacity_engaged,
    )
    with pytest.raises(CapacityCouplingRefusalError, match="finite_capacity_engaged"):
        enforced.step()
    assert calls == [True]


def test_default_off_c0_cover_does_not_apply_pipe_cap():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    assert sim.melt.p_total_mbar == 1.0
    assert sim.melt.background_gas_species == "Ar"
    sim.melt.temperature_C = 1600.0
    transport_calls = _record_transport_estimates(sim)

    snapshot = sim.step()

    assert transport_calls
    owner_demand_kg_hr = transport_calls[0]["demand_kg_hr"]
    for owner_result in transport_calls:
        assert owner_result["demand_kg_hr"] == pytest.approx(owner_demand_kg_hr)
        assert owner_result["demand_kg_hr"] < owner_result["capacity_kg_hr"]
    bakeout = getattr(sim, "_last_subsolidus_bakeout", None) or {}
    assert "transport_cap" not in bakeout
    assert snapshot.evap_flux.total_kg_hr == pytest.approx(
        owner_demand_kg_hr
    )


def test_c0_pipe_cap_withheld_creates_missing_diagnostic():
    host = SimpleNamespace(_last_evaporation_flux_diagnostic=None)
    rate_kg_hr = 2.0e-12
    withheld = {
        "SiO": {
            "rate_kg_hr": rate_kg_hr,
            "subfloor_legs_kg": {"oxygen_coproduct": 5.0e-13},
        },
    }

    PyrolysisSimulator._flag_withheld_vapour(host, withheld)

    # Premise: the cap already removed the species from its released flux,
    # leaving only this positive scaled kg/h in `withheld`. Algebra: the
    # diagnostic must retain that same rate and subfloor leg; no mass is
    # transferred to another species. Units are kg/h and kg per one-hour
    # transition. Limit: a missing diagnostic must be created, not used to
    # suppress this last record of the omitted release.
    flag = host._last_evaporation_flux_diagnostic[
        "coupled_stoichiometric_leg_floor"
    ]["SiO"]
    assert flag["rate_kg_hr"] == pytest.approx(rate_kg_hr)
    assert flag["rate_kg_hr"] > 0.0
    assert flag["subfloor_legs_kg"]["oxygen_coproduct"] == pytest.approx(
        5.0e-13
    )


def test_al2o_qualifying_stage_visit_is_published():
    from simulator.condensation import CondensationRouteResult
    from simulator.condensation_routing import (
        STAGE_KEY_BY_NUMBER,
        stage_index_for_visit_identity,
    )

    sim = _real_capacity_sim()
    visit_kg = 1.5e-12
    route = CondensationRouteResult(
        condensed_by_stage_species={
            STAGE_KEY_BY_NUMBER[1]: {"Al2O": visit_kg},
        },
        capture_kg_by_stage_identity={(1, 0): {"Al2O": visit_kg}},
    )

    sim._project_condensed_stage_collection(route, "Al2O", visit_kg)

    stage_idx = stage_index_for_visit_identity(sim.train, 1, 0)
    assert stage_idx is not None
    # The publisher's collection floor is 1e-12 kg. This route supplies a
    # 1.5e-12 kg visit (kg projected and kg committed), so dropping every
    # qualifying visit leaves no stage entry and fails this assertion.
    assert sim.train.stages[stage_idx].collected_kg["Al2O"] == pytest.approx(
        visit_kg, rel=0.0, abs=1.0e-24
    )


def test_hot_non_c0_campaign_keeps_analytical_ceiling_flux_species():
    """Ca/Ti ceiling flux stays live on a hot campaign the C0 cap does not scale."""
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C4)
    # Al2O3 -> Al2O + O2 gives p_Al2O = K*a_Al2O3/pO2 in standard
    # pressure units. At 1900 C, lowering the pure O2 cover from 0.2
    # to 0.05 mbar promotes emission. Returning O2 adds to this cover.
    sim.melt.temperature_C = 1900.0
    sim.melt.p_total_mbar = sim.melt.pO2_mbar = 0.05
    snapshot = sim.step()
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)

    ceiling_flux_species = {"Ca", "CaO_gas", "Ti", "TiO", "TiO2_gas"}
    status = snapshot.evap_flux.alpha_authority_status_by_species
    assert ceiling_flux_species <= set(status)
    assert {
        status[species] for species in ceiling_flux_species
    } == {ANALYTICAL_UPPER_BOUND_ALPHA_STATUS}
    assert sim._alpha_authority_status_by_species_engaged == status
    assert sim.melt.campaign == CampaignPhase.C4
    bakeout = getattr(sim, "_last_subsolidus_bakeout", None) or {}
    assert "transport_cap" not in bakeout
    # At the crown a return q/C [Pa] raises interface oxygen only.
    # As q -> 0 the interface returns to the 5 Pa cover.
    surface = sim._surface_backpressure_diagnostic
    assert "overpressure" not in surface
    assert "surface_overpressure" not in snapshot.surface_backpressure_flags
    assert surface["partial_pressures_Pa"]["O2"] == pytest.approx(5.)
    assert surface["interface_oxygen_Pa"] == pytest.approx(
        5. + surface["crown_impingement_Pa"]["O2"]
    )
    assert surface["crown_impingement_Pa"]["Al2O"] > 0.

    reasons = [transition.reason for transition in sim.atom_ledger.transitions]
    reason_set = set(reasons)
    for required in (
        "evaporate_Ca",
        "evaporate_CaO_gas",
        "evaporate_Ti",
        "evaporate_TiO",
        "evaporate_TiO2_gas",
    ):
        assert required in reason_set, required
    # Direct ledger moves carry their operation in name, with an empty reason.
    assert any(t.name == "crown_capture" for t in sim.atom_ledger.transitions)

    from simulator.account_ids import CROWN_ACCOUNT
    from simulator.overhead import CROWN_VIEW_FACTOR

    offgas = sim.atom_ledger.project_account_kg("terminal.offgas")
    crown = sim.atom_ledger.kg_by_account(CROWN_ACCOUNT)
    flux_diagnostic = sim._last_evaporation_flux_diagnostic
    committed_rate_kg_hr = snapshot.evap_flux.species_kg_hr["Al2O"]
    assert committed_rate_kg_hr > 0
    assert "condense_Al2O" not in reason_set
    # Starting with a bare crown, each committed carrier (kg/h * 1 h)
    # must land on the crown or escape around its uncovered edge.
    for species in ceiling_flux_species | {"AlO"}:
        emitted = snapshot.evap_flux.species_kg_hr[species]
        assert offgas[species] > 0.
        assert f"condense_{species}" not in reason_set
        assert crown.get(species, 0.) + offgas[species] == pytest.approx(
            emitted, rel=1e-12, abs=0.
        )
    assert crown["Al2O"] + offgas["Al2O"] == pytest.approx(
        committed_rate_kg_hr, rel=1e-12, abs=0.
    )
    # Negligible crown saturation leaves only direct edge escape.
    assert offgas["Al2O"] / committed_rate_kg_hr == pytest.approx(
        1 - CROWN_VIEW_FACTOR, rel=1e-12
    )
    # Premise: every Al2O product molecule draws only from its Al2O3 parent,
    # and the production group includes every vapor sharing that parent.
    # Algebra uses recorded raw rate and k = total group parent draw /
    # available parent [h^-1]; committed = raw*(-expm1(-k*dt)/(k*dt)). Units
    # cancel in the factor, leaving kg/h. Limit: other parent-oxide groups use
    # their own k and are not folded into Al2O's rate.
    parent_depletion = flux_diagnostic["parent_oxide_depletion"]["Al2O"]
    assert parent_depletion["parent_oxide"] == "Al2O3"
    parent_group = flux_diagnostic["parent_oxide_depletion"]
    group_members = sorted(
        species for species, row in parent_group.items()
        if row["parent_oxide"] == "Al2O3"
    )
    assert parent_depletion["group_species"] == group_members
    assert "Al2O" in group_members
    raw_al2o = float(parent_depletion["raw_rate_kg_hr"])
    interval_hr = float(parent_depletion["interval_hr"])
    available_parent_kg = float(parent_depletion["available_parent_kg"])
    total_parent_draw_kg_hr = float(
        parent_depletion["total_parent_draw_kg_hr"]
    )
    assert interval_hr == pytest.approx(1.0, rel=0.0, abs=0.0)
    assert available_parent_kg > 0.0 and total_parent_draw_kg_hr > 0.0
    k_per_hr = total_parent_draw_kg_hr / available_parent_kg
    assert float(parent_depletion["k_hr"]) == pytest.approx(
        k_per_hr, rel=1.0e-15, abs=0.0
    )
    depletion_exponent = k_per_hr * interval_hr
    expected_committed_rate_kg_hr = raw_al2o * (
        -math.expm1(-depletion_exponent) / depletion_exponent
    )
    # Integrate the parent group's own input over this one-hour tick.
    # The separate provider prediction is not the group's initial rate.
    # As k*dt -> 0 the committed kg/h tends to the group input.
    assert committed_rate_kg_hr == pytest.approx(
        expected_committed_rate_kg_hr, rel=1.0e-12, abs=0.0
    )


def test_unscaled_c0_commits_reversible_si_condensation():
    """Vacuum and configured throat geometry admit reversible Si condensation."""
    sim = _real_capacity_sim()
    sim.campaign_mgr.campaigns["C0"]["p_total_mbar_default"] = 0.0
    sim.campaign_mgr.campaigns["C0"]["condenser_geometry"] = {
        "initial_throat_area_m2": 10.0
    }
    sim.start_campaign(CampaignPhase.C0)
    assert sim.melt.p_total_mbar == 0.0
    assert (
        sim._overhead_condenser_geometry_config["initial_throat_area_m2"]
        == 10.0
    )
    sim.melt.temperature_C = 1600.0
    transport_calls = _record_transport_estimates(sim)

    snapshot = sim.step()

    assert transport_calls
    owner_demand_kg_hr = transport_calls[0]["demand_kg_hr"]
    assert all(
        call["demand_kg_hr"] <= call["capacity_kg_hr"]
        for call in transport_calls
    )
    assert snapshot.evap_flux.total_kg_hr == pytest.approx(
        owner_demand_kg_hr
    )
    bakeout = getattr(sim, "_last_subsolidus_bakeout", None) or {}
    assert "transport_cap" not in bakeout
    si_transition_reasons = {
        transition.reason for transition in sim.atom_ledger.transitions
    }
    # Premise: the configured C0 source commits SiO vapor and its production
    # condenser transition names that same gas species. Algebra preserves the
    # SiO molecular label through condense_SiO; units are species labels.
    # Limit: this asserts the SiO route specifically, not any silicon-bearing
    # condensate from an unrelated Si(g) path.
    assert "condense_SiO" in si_transition_reasons
    assert sim.melt.campaign == CampaignPhase.C0


def test_explicit_runtime_enforcement_uses_configured_finite_capacity(monkeypatch):
    payload = _load_yaml("thermal_train_params.yaml")
    payload["cold_train"]["runtime_enforcement"]["value"] = True
    params = thermal_train_parameters_from_mapping(payload)
    monkeypatch.setattr(
        "simulator.thermal_train.thermal_train_parameters_from_mapping",
        lambda payload=None: params,
    )
    sim = _real_capacity_sim()

    capacity, cold_train = sim._cold_train_capacity_policy()

    assert isinstance(capacity, FiniteCapacity)
    assert capacity.value_kg_hr == pytest.approx(9.856)
    assert cold_train.runtime_enforcement is True


def test_live_overhead_bleed_routes_binding_capacity_surge_to_accumulator(
    monkeypatch,
):
    sim = _real_capacity_sim()
    o2_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    cold_train = SimpleNamespace(
        accumulator_enabled=True,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-3,
            "p_open_Pa": 800000.0,
            "vessel_rating_Pa": 1000000.0,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (FiniteCapacity(o2_molar_mass), cold_train),
    )
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 10.0 * o2_molar_mass},
        source="live accumulator surge fixture",
        material_origin="feedstock",
    )

    result = sim._dispatch_overhead_bleed(
        force_drain_all=True,
    )
    diagnostic = dict(result.diagnostic or {})

    assert diagnostic["o2_admitted_mol"] == pytest.approx(1.0)
    assert diagnostic["o2_accumulated_mol"] == pytest.approx(9.0)
    assert diagnostic["o2_relieved_mol"] == 0.0
    assert sim.atom_ledger.mol_by_account(
        "reservoir.oxygen_cistern_liquid_inventory"
    )["O2"] == pytest.approx(9.0)


def test_live_and_picard_share_evaporation_control_construction(monkeypatch):
    sim = _real_capacity_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 5.0
    sim.overhead.pressure_mbar = 12.0
    equilibrium = SimpleNamespace(
        vapor_pressures_Pa={"Fe": 100.0},
        vapor_pressures_source={},
        activity_coefficients={},
        liquid_fraction=1.0,
        diagnostics={},
    )
    sim._last_vapor_pressure_diagnostic = {}
    partials = {"Fe": 100.0, "N2": 200.0}
    effective_pressure_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures,
        equilibrium,
    )
    vapour_batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=sim.melt.temperature_C + 273.15,
        effective_pressure_source=effective_pressure_source,
    )
    batch_pressures, batch_overlay = flux_pressures_from_batch(
        vapour_batch,
        effective_pressure_source=effective_pressure_source,
    )
    batch_overlay.update(
        compare_live_shadow_to_batch_flux(
            batch=vapour_batch,
            live_pressures_Pa=None,
            batch_flux_pressures_Pa=batch_pressures,
        )
    )
    expected_partials = dict(partials)
    for species in batch_pressures:
        expected_partials.setdefault(species, 0.0)
    expected = sim._evaporation_flux_control_inputs(
        equilibrium,
        overhead_partials_Pa=expected_partials,
        overhead_pressure_pa=sim._evaporation_overhead_total_pressure_Pa(
            expected_partials
        ),
        vapour_batch_flux_pressures_Pa=batch_pressures,
        vapour_batch_report=serialize_vapour_batch(vapour_batch),
        vapour_batch_flux_overlay=batch_overlay,
    )
    monkeypatch.setattr(
        sim,
        "_resolve_evaporation_vapour_batch",
        lambda _equilibrium, *, temperature_K, effective_pressure_source: vapour_batch,
    )
    captured = []

    def capture_dispatch(_intent, *, control_inputs, **_kwargs):
        captured.append(control_inputs)
        return SimpleNamespace(
            status="ok",
            diagnostic={"evaporation_flux_kg_hr": {}},
        )

    monkeypatch.setattr(sim, "_dispatch_only", capture_dispatch)
    sim._calculate_evaporation(
        equilibrium,
        overhead_partials_override_Pa=partials,
    )

    assert captured == [expected]
    assert "vapour_batch_flux_pressures_Pa" in captured[0]
    assert captured[0]["vapour_batch_flux_pressures_Pa"] == batch_pressures
    assert captured[0]["overhead_pressure_pa"] == pytest.approx(500.0)


def test_no_cold_train_reuses_head_bleed_without_evaluating_shadow_flux():
    head = {"O2": 1.25, "N2": 0.75}

    def forbidden_flux(_partials):
        raise AssertionError("NoColdTrain must not recompute HEAD operations")

    result = solve_capacity_shadow(
        pre_holdup_mol=head,
        molar_mass_kg_mol={"O2": M_O2, "N2": M_N2},
        flux_kg_hr_at_partials=forbidden_flux,
        capacity=NoColdTrain(),
        head_bled_species_mol=head,
        external_o2_holdup_mol=0.0,
        temperature_K=300.0,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=0.0,
        p_open_Pa=1.0,
    )

    assert isinstance(result, CapacityShadowResult)
    assert result.bled_species_mol == head
    assert result.terminal_offgas_mol == {"N2": 0.75}
    assert result.iterations == 0


def test_invalid_capacity_tag_is_typed_refusal_before_flux_arithmetic():
    result = solve_capacity_shadow(
        pre_holdup_mol={"O2": 1.0},
        molar_mass_kg_mol={"O2": M_O2},
        flux_kg_hr_at_partials=lambda _: (_ for _ in ()).throw(
            AssertionError("flux arithmetic must not run")
        ),
        capacity=SimpleNamespace(value_kg_hr=math.nan),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=300.0,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=0.0,
        p_open_Pa=1.0,
    )

    assert isinstance(result, CapacityShadowRefusal)
    assert not isinstance(result, CapacityShadowResult)
    assert result.reason == (
        "cold_train_capacity must be NoColdTrain or FiniteCapacity"
    )


@pytest.mark.parametrize("value", [math.nan, math.inf, 0.0, -1.0])
def test_malformed_finite_capacity_is_refused_before_arithmetic(value):
    capacity = object.__new__(FiniteCapacity)
    object.__setattr__(capacity, "value_kg_hr", value)
    object.__setattr__(capacity, "p_ref_Pa", None)
    object.__setattr__(capacity, "T_ref_K", None)

    result = solve_capacity_shadow(
        pre_holdup_mol={"O2": 1.0},
        molar_mass_kg_mol={"O2": M_O2},
        flux_kg_hr_at_partials=lambda _: (_ for _ in ()).throw(
            AssertionError("flux arithmetic must not run")
        ),
        capacity=capacity,
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=300.0,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=0.0,
        p_open_Pa=1.0,
    )

    assert isinstance(result, CapacityShadowRefusal)
    assert not isinstance(result, CapacityShadowResult)
    assert result.reason == "cold_train_capacity must be finite and positive"


def test_combined_saturation_uses_max_and_pipe_wins_exact_tie():
    tie = combined_saturation(
        total_evaporation_kg_hr=2.0,
        oxygen_evaporation_kg_hr=1.0,
        pipe_capacity_kg_hr=2.0,
        capacity=FiniteCapacity(1.0),
    )
    oxygen = combined_saturation(
        total_evaporation_kg_hr=1.0,
        oxygen_evaporation_kg_hr=2.0,
        pipe_capacity_kg_hr=2.0,
        capacity=FiniteCapacity(1.0),
    )

    assert tie.combined == 1.0
    assert tie.binding_cause == "pipe"
    assert oxygen.combined == 2.0
    assert oxygen.binding_cause == "oxygen"


@pytest.mark.parametrize(
    ("total_rate", "oxygen_rate", "pipe_capacity", "oxygen_capacity", "label"),
    [
        (2.0, 0.1, 1.0, 1.0, "pipe saturated"),
        (1.0, 2.0, 10.0, 1.0, "O2 capacity saturated"),
        (2.0, 2.0, 1.0, 1.0, "pipe saturated"),
    ],
    ids=["pipe-win", "oxygen-win", "exact-tie-pipe"],
)
def test_loop3_renders_live_binding_cause(
    total_rate,
    oxygen_rate,
    pipe_capacity,
    oxygen_capacity,
    label,
):
    saturation = combined_saturation(
        total_evaporation_kg_hr=total_rate,
        oxygen_evaporation_kg_hr=oxygen_rate,
        pipe_capacity_kg_hr=pipe_capacity,
        capacity=FiniteCapacity(oxygen_capacity),
    )
    sim = PyrolysisSimulator.__new__(PyrolysisSimulator)
    sim.melt = SimpleNamespace(
        temperature_C=1500.0,
        campaign=CampaignPhase.C2A,
        campaign_hour=0.0,
    )
    sim.overhead = SimpleNamespace(
        transport_saturation_pct=saturation.combined * 100.0,
        transport_binding_cause=saturation.binding_cause,
        turbine_limited=False,
    )
    sim.campaign_mgr = SimpleNamespace(
        get_temp_target=lambda *_args: (1600.0, 100.0)
    )

    sim._update_temperature()

    assert label in sim._last_throttle_reason


def test_total_pressure_vessel_rating_refuses_after_convergence():
    flux_calls = 0

    def hk_flux(_partials):
        nonlocal flux_calls
        flux_calls += 1
        return {"O2": 0.032}

    result = solve_capacity_shadow(
        pre_holdup_mol={"O2": 1.0, "N2": 2.0},
        molar_mass_kg_mol={"O2": M_O2, "N2": M_N2},
        flux_kg_hr_at_partials=hk_flux,
        capacity=FiniteCapacity(0.032),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=0.0,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=1.0e-12,
        p_open_Pa=1.0,
        vessel_rating_Pa=1500.0,
    )

    assert isinstance(result, CapacityShadowRefusal)
    assert result.reason.startswith("vessel_total_pressure_exceeds_rating:")
    assert result.iterations > 0
    assert flux_calls == result.iterations


def test_zero_bleed_saturation_boundary_refuses_on_picard_non_convergence():
    result = solve_capacity_shadow(
        pre_holdup_mol={},
        molar_mass_kg_mol={"N2": M_N2},
        flux_kg_hr_at_partials=lambda partials: {
            "N2": 1.0e-9 if partials["N2"] < 1.0e-6 else 0.0
        },
        capacity=FiniteCapacity(1.0),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=1.0,
        downstream_pressure_Pa=100.0,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
        max_iterations=3,
    )

    assert isinstance(result, CapacityShadowRefusal)
    assert result.reason == "picard_non_convergence"
    assert result.iterations == 3


def test_live_capacity_refusal_precedes_overhead_bleed_commit(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    _capacity, cold_train = sim._cold_train_capacity_policy()
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (FiniteCapacity(1.0e-8), cold_train),
    )
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"O2": 1.0e-4},
        source="binding capacity refusal fixture",
        material_origin="feedstock",
    )
    before_bleeds = sum(
        transition.reason == "overhead_bleed"
        for transition in sim.atom_ledger.transitions
    )
    monkeypatch.setattr(
        capacity_coupling,
        "solve_capacity_shadow",
        lambda **_kwargs: CapacityShadowRefusal(
            reason="vessel_total_pressure_exceeds_rating:2000>1500",
            iterations=3,
        ),
    )

    with pytest.raises(CapacityCouplingRefusalError) as exc_info:
        sim.step()

    assert exc_info.value.refusal.iterations == 3
    assert sum(
        transition.reason == "overhead_bleed"
        for transition in sim.atom_ledger.transitions
    ) == before_bleeds


@pytest.mark.parametrize(
    ("species", "rate_kg_hr", "capacity_kg_hr", "rating_Pa"),
    [
        ("O2", 2.0e-6, 1.0e-6, 1.0e9),
        ("SiO", 1.0e-3, 1.0e-6, 1.0e9),
        ("N2", 2.8e-5, 1.0, 1.0e-3),
    ],
)
def test_current_hour_source_cannot_bypass_capacity_or_vessel_refusal(
    monkeypatch,
    species,
    rate_kg_hr,
    capacity_kg_hr,
    rating_Pa,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    cold_train = SimpleNamespace(relief={
        "k_relief_kg_hr_Pa": 1.0e-3,
        "p_open_Pa": min(1.0, rating_Pa / 2.0),
        "vessel_rating_Pa": rating_Pa,
    })
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (FiniteCapacity(capacity_kg_hr), cold_train),
    )
    flux = EvaporationFlux(species_kg_hr={species: rate_kg_hr})
    flux.update_totals()
    monkeypatch.setattr(sim, "_calculate_evaporation", lambda *_a, **_k: flux)
    calls = []

    def refused(**kwargs):
        calls.append(kwargs)
        return CapacityShadowRefusal("vessel_or_capacity_refusal", 2)

    monkeypatch.setattr(capacity_coupling, "solve_capacity_shadow", refused)

    with pytest.raises(CapacityCouplingRefusalError):
        sim.step()

    assert len(calls) == 1


@pytest.mark.parametrize("downstream_pressure_Pa", [500.0, 2000.0])
def test_pipe_saturation_uses_executable_pressure_ratio_capacity(
    downstream_pressure_Pa,
):
    conductance = 1.0e-8
    result = solve_capacity_shadow(
        pre_holdup_mol={},
        molar_mass_kg_mol={"N2": M_N2},
        flux_kg_hr_at_partials=lambda _partials: {"N2": M_N2},
        capacity=FiniteCapacity(1.0),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=conductance,
        downstream_pressure_Pa=downstream_pressure_Pa,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
    )

    assert isinstance(result, CapacityShadowResult)
    total_pressure_Pa = sum(result.partial_pressures_Pa.values())
    fraction = compressible_pressure_capacity_fraction(
        total_pressure_Pa / 100000.0,
        downstream_pressure_Pa / 100000.0,
    )
    executable_capacity = conductance * fraction * 3600.0
    expected = (
        M_N2 / executable_capacity if executable_capacity > 0.0 else math.inf
    )
    assert result.saturation.pipe == pytest.approx(expected)
    provider_bled = BuiltinOverheadBleedProvider._bled_species_mol(
        {"N2": 1.0},
        total_mol=1.0,
        total_kg=M_N2,
        controls={
            "bleed_conductance_kg_s": conductance,
            "p_total_bar": total_pressure_Pa / 100000.0,
            "p_downstream_bar": downstream_pressure_Pa / 100000.0,
            "dt_hr": 1.0,
        },
    )
    assert result.bled_species_mol == pytest.approx(provider_bled)


def test_picard_source_includes_stoichiometric_oxide_vapor_oxygen():
    sim = _real_capacity_sim()
    sp_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    stoich = sim._evaporation_stoich("SiO", sp_data)
    sio_rate_kg_hr = 1.0e-3
    sio_molar_mass = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    o2_molar_mass = resolve_species_formula(
        "O2", sim.species_formula_registry
    ).molar_mass_kg_per_mol()

    result = solve_capacity_shadow(
        pre_holdup_mol={},
        molar_mass_kg_mol={"SiO": sio_molar_mass, "O2": o2_molar_mass},
        flux_kg_hr_at_partials=lambda _partials: {"SiO": sio_rate_kg_hr},
        overhead_source_mol_hr_at_partials=lambda _partials: (
            sim._project_evaporation_overhead_source_mol_hr(
                {"SiO": sio_rate_kg_hr},
                {"SiO": stoich},
            )
        ),
        capacity=FiniteCapacity(1.0),
        head_bled_species_mol={},
        external_o2_holdup_mol=0.0,
        temperature_K=T_FOR_1000_PA_PER_MOL,
        volume_m3=1.0,
        dt_hr=1.0,
        bleed_conductance_kg_s=1.0e-10,
        downstream_pressure_Pa=0.0,
        k_relief_kg_hr_Pa=1.0e-30,
        p_open_Pa=1.0e9,
        vessel_rating_Pa=1.0e12,
    )

    assert isinstance(result, CapacityShadowResult)
    expected_o2_mol = (
        sio_rate_kg_hr
        * stoich["O2_per_product_kg"]
        / o2_molar_mass
    )
    assert 0.0 < result.partial_pressures_Pa["O2"] < expected_o2_mol * 1000.0
    expected_o2_kg_hr = expected_o2_mol * o2_molar_mass
    assert result.saturation.oxygen == pytest.approx(expected_o2_kg_hr)
    assert result.saturation.pipe == pytest.approx(
        (sio_rate_kg_hr + expected_o2_kg_hr) / (1.0e-10 * 3600.0)
    )
    assert result.saturation.combined == result.saturation.pipe


def test_binding_cold_train_does_not_turn_redox_no_capacity_into_fo2_move(
    monkeypatch,
):
    sim = _real_capacity_sim()
    capacity = capacity_from_hardware(
        thermal_train_parameters_from_mapping().cold_train
    )
    assert isinstance(capacity, FiniteCapacity)
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    before_transitions = len(sim.atom_ledger.transitions)
    monkeypatch.setattr(
        sim,
        "_melt_redox_capacity_mol_per_ln_fO2",
        lambda **_kwargs: 0.0,
    )

    reservoir = sim._apply_oxygen_reservoir_redox_source_terms(
        {"redox_source:evaporative_metal_loss": 1.0},
        exchange_direction="redox_source:evaporative_loss",
        temperature_K=1873.15,
    )

    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(-9.0)
    assert reservoir.redox_source_terms_applied is False
    assert reservoir.redox_source_skip_reason == "no_melt_redox_capacity"
    assert len(sim.atom_ledger.transitions) == before_transitions


@pytest.mark.parametrize("finite_headspace_enabled", [False, True])
def test_overhead_model_leaves_provider_partition_mirrors_unset(
    finite_headspace_enabled,
):
    sim = _real_capacity_sim()
    sim.overhead_model._finite_headspace_enabled = finite_headspace_enabled
    if finite_headspace_enabled:
        sim.overhead_model._headspace_volume_m3 = 1.0

    gas = sim.overhead_model.update(
        EvaporationFlux(),
        sim.melt,
        sim.train,
        actual_O2_kg_hr=1.0,
        actual_O2_mol_hr=1.0 / M_O2,
        overhead_holdup_mol={},
        cold_train_capacity=FiniteCapacity(0.1),
    )

    assert gas.turbine_limited is False
    assert gas.O2_vented_kg_hr == 0.0
    assert gas.turbine_flow_kg_hr == 0.0
    assert gas.melt_offgas_O2_mol_hr == pytest.approx(1.0 / M_O2)
