from __future__ import annotations

import copy
import json
import math
import traceback
from dataclasses import asdict, replace
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import simulator.capacity_coupling as capacity_coupling
import simulator.chemistry.melt_activity as melt_activity
from engines.builtin.evaporation_flux import _NONTRIVIAL_FLUX_KG_HR
from engines.builtin.overhead_bleed import (
    BuiltinOverheadBleedProvider,
    OXYGEN_SPECIES,
    compressible_pressure_capacity_fraction,
)
from simulator.accounting import resolve_species_formula
from simulator.alpha_kinetics import ANALYTICAL_UPPER_BOUND_ALPHA_STATUS
from simulator.capacity_coupling import (
    CapacityCouplingRefusalError,
    CapacityShadowRefusal,
    CapacityShadowResult,
    combined_saturation,
    partition_melt_oxygen,
    solve_capacity_shadow,
)
from simulator.condensation import CondensationRouteResult
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    NA_COLLECTOR_STAGE_KEY,
)
from simulator.core import PyrolysisSimulator
from simulator.evaporation import (
    EvaporationMixin,
    EvaporationFluxRefusal,
    _STAGE0_PHOSPHORUS_VAPOUR_CARRIERS,
    _pre_rg_effective_pressure_source,
)
from simulator.optimize.evaluate import evaluate
from simulator.optimize.recipe import RecipeSchema
from simulator.optimize.study import resolve_profile
from simulator.optimize.strategy.random_strategy import RandomStrategy
from simulator.physical_constants import GAS_CONSTANT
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
        result.oxygen.external_mol
        + result.oxygen.admitted_mol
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
    assert result.oxygen.relieved_mol <= (
        result.bled_species_mol["O2"] - result.oxygen.external_mol
        - result.oxygen.admitted_mol + 1.0e-15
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

    assert partition.external_mol == pytest.approx(2.0)
    assert partition.admitted_mol == pytest.approx(1.0)
    assert partition.relieved_mol == pytest.approx(7.0)
    assert partition.held_mol == 0.0
    assert partition.debited_mol == pytest.approx(10.0)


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
    active.step()

    assert len(shadow_results) == 1
    assert isinstance(shadow_results[0], CapacityShadowResult)
    assert sum(
        transition.reason == "overhead_bleed"
        for transition in active.atom_ledger.transitions
    ) == 1
    assert shadow_results[0].mass_closure_error_pct <= 5.0e-12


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

    controls, _ = sim._evaporation_flux_control_inputs(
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
    # d-252's 1 mbar Ar cover and 200 C/h ramp move this first step from
    # 1600 C to 1400 C. The old hard-vacuum step was 1.39e6% over transport
    # capacity; the new Ar-film diffusion-limited value is 2.47%.
    # Physics seq 1003 classifies Ti below the 1e-12 kg/hr negligibility
    # threshold here, so it is absent from snapshot flux/status and is a
    # legitimate no-flux carrier for this pin.
    ceiling_flux_species = {"Ca", "CaO_gas", "TiO", "TiO2_gas"}
    from tests.studio_pin_support import capacity_pin_values

    pins = capacity_pin_values(snapshot)
    # Same-tick SiO/CrO/AlO credits make A=9.988090703853792e-4 mol while
    # oxidative CrO2/CrO3 demand is 2.03932603714143e-5 mol, so f=1 and
    # neither lot is supply-limited. The new Cr vapor contributes
    # 6.815429932998087e-6 + 1.437472845420589e-8 =
    # 6.829804661448446e-6 kg/hr; adding that to the prior
    # 0.06423669542196676 kg/hr gives 0.06424352522662821 kg/hr. At that
    # committed flux, saturation moves by +0.0000739957542054 percentage
    # points and melt mass by -0.0000061772611 kg from the old pins. Units
    # are kg/hr for flux, percentage points for saturation, and kg for melt
    # mass. In the limiting no-O2 case, f=0 and these oxidative rates are
    # absent, restoring the prior flux pin.
    # The existing CrO/AlO proxy-alpha expectation remains: at 1400 C their
    # equilibrium pressures and pO2 are unchanged; the series-resistance law
    # J=dP/(r_interface+r_gas), r_interface=1/(alpha*k_HK), leaves the gas
    # resistance independent of alpha, so their rates do not scale by their
    # proxy-alpha ratios.
    assert pins["non_phosphorus_kg_hr"] == pytest.approx(
        0.06424352522662821, rel=1e-12, abs=1e-12
    )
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

    assert tuple(
        pins[key]
        for key in (
            "hour",
            "temperature_C",
            "total_kg_hr",
            "transport_saturation_pct",
            "melt_mass_kg",
        )
    ) == pytest.approx(
        # Same first-hour step as the flux pin above. Hour and temperature
        # stay on the d-252 1 mbar Ar, 200 C/h ramp.
        (
            1,
            1400.0,
            0.06424352522662821,
            2.470204707632676,
            998.7071993855025,
        ),
        rel=1.0e-12,
        abs=1.0e-12,
    )
    # Independent SiO/AlO/CrO oxygen-source lots commit before the Cr-oxide
    # O2 draws; the remaining carrier order stays canonical. The split adds
    # collector and trap captures after their evaporations.
    # b1113 also condenses Ca, Cr, and Mn on cold stages. The freeze-out
    # cartridge then swings each trap deposit: solids leave the alkali
    # product, and liquid Na and K return to the train. A Ca residual
    # still reaches terminal offgas; the assert below keeps that.
    transition_reasons = tuple(
        transition.reason for transition in sim.atom_ledger.transitions
    )
    expected_transition_order = (
        "evaporate_SiO",
        "condense_SiO",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_AlO",
        "evaporate_CrO",
        "evaporate_TiO",
        "evaporate_Mg",
        "condense_Mg",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_Fe",
        "condense_Fe",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_Na",
        "condense_Na",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out returns liquid alkali to the train",
        "evaporate_K",
        "condense_K",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out returns liquid alkali to the train",
        "evaporate_Ca",
        "condense_Ca",
        "evaporate_CaO_gas",
        "evaporate_Cr",
        "condense_Cr",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_CrO2",
        "evaporate_CrO3",
        "evaporate_K2",
        "evaporate_K2O_gas",
        "evaporate_MgO_gas",
        "evaporate_Mn",
        "condense_Mn",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_Na2",
        "evaporate_Na2O_gas",
        "evaporate_SiO2_gas",
        "evaporate_TiO2_gas",
        "fe_redox_respeciation",
        "overhead_bleed",
    )
    # d-402 adds accounted wall holdup for reactive vapours. The established
    # order remains intact after the independent oxygen sources move ahead of
    # the draws they fund.
    actual_order = iter(transition_reasons)
    assert all(
        any(actual == expected for actual in actual_order)
        for expected in expected_transition_order
    ), f"actual C0 transition order: {transition_reasons!r}"
    assert "retain_condensation_holdup_AlO" in transition_reasons
    assert sim.atom_ledger.project_account_kg("terminal.offgas").get(
        "Ca", 0.0
    ) > 0.0
    # d-237 retains phosphorus in C0, omitting these carriers from the ledger.
    assert {"evaporate_P2", "evaporate_PO", "evaporate_PO2"}.isdisjoint(
        transition.reason for transition in sim.atom_ledger.transitions
    )
    assert "Ti" not in snapshot.evap_flux.species_kg_hr
    assert "Ti" not in snapshot.evap_flux.alpha_authority_status_by_species
    assert snapshot.mass_balance_error_pct <= 5.0e-12


def test_real_c0_h12_batch_reserves_cr_o3_before_ledger_commit(
    monkeypatch,
):
    # This is random-0-000000's C0 patch through global h12. Keep the test on
    # the real step, vapor-pressure, condensation, and ledger callers.
    vapor_pressure_data = _load_yaml("vapor_pressures.yaml")
    feedstocks_data = _load_yaml("feedstocks.yaml")
    setpoints_data = _load_yaml("setpoints.yaml")
    patched_setpoints = copy.deepcopy(setpoints_data)
    patched_setpoints["campaigns"]["C0"]["dT_dt_C_per_hr"] = (
        69.80171831324697
    )
    patched_setpoints["furnace_max_T_C"] = 1717.4367260187864
    headspace = patched_setpoints["overhead_headspace"]
    headspace["temperature_offset_K"] = -512.6167350634933
    headspace["liner_temperature_C"]["default_C"] = 1501.828884743154
    pipes = headspace["pipe_segment_temperatures_C"]
    pipes["default_C"] = 1202.68330167979
    for segment, temperature_C in {
        "stage_0_to_stage_1": 2102.7697978541255,
        "stage_1_to_stage_2": 1541.3177551701665,
        "stage_2_to_stage_3": 816.8535302579403,
        "stage_3_to_stage_4": 641.9661281257868,
        "stage_4_to_stage_5": 237.61951699852943,
        "stage_5_to_stage_6": 211.7342528887093,
        "stage_6_to_stage_7": 180.22032588720322,
    }.items():
        pipes["segments"][segment]["default_C"] = temperature_C

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        patched_setpoints,
    )
    sim.start_campaign(CampaignPhase.C0)
    routes = []
    original_route = sim.condensation_model.route

    def capture_route(*args, **kwargs):
        result = original_route(*args, **kwargs)
        if sim.melt.hour == 12 and sim.melt.campaign == CampaignPhase.C0:
            routes.append(result)
        return result

    monkeypatch.setattr(sim.condensation_model, "route", capture_route)
    h12_transition_start = None
    h12_error = None
    for step_index in range(13):
        if step_index == 12:
            h12_transition_start = len(sim.atom_ledger.transitions)
        try:
            sim.step()
        except Exception as exc:
            h12_error = exc
            break

    route = routes[-1] if routes else None
    reservation = (
        dict(route.overhead_o2_reservation or {}) if route is not None else {}
    )
    pO2_diagnostic = dict(
        getattr(sim, "_last_vapor_pressure_diagnostic", {}) or {}
    )
    tick_transitions = (
        sim.atom_ledger.transitions[h12_transition_start:]
        if h12_transition_start is not None
        else ()
    )
    o2_sequence = tuple(
        (
            transition.name,
            sim._transition_species_mol(
                transition,
                side="credits",
                account="process.overhead_gas",
                species="O2",
            ),
            sim._transition_species_mol(
                transition,
                side="debits",
                account="process.overhead_gas",
                species="O2",
            ),
        )
        for transition in tick_transitions
    )
    assert h12_error is None, (
        "real C0 h12 step failed before its shared reservation could protect "
        f"the ledger: {h12_error}; reservation={reservation}; "
        f"o2_sequence={o2_sequence}; vapor_pressure={pO2_diagnostic}; "
        "traceback="
        f"{''.join(traceback.format_exception(h12_error)) if h12_error else ''}"
    )
    assert len(routes) == 1
    assert h12_transition_start is not None
    assert reservation["status"] == "ok"
    assert "reservation_refreshed_unlisted_consumer" not in reservation
    assert reservation["available_mol"] == reservation[
        "pre_batch_available_mol"
    ]
    assert not {
        "CrO2", "CrO3",
    }.intersection(reservation["unscaled_o2_credit_mol_by_species"])
    assert reservation["f"] < 1.0
    assert reservation["o2_supply_flag"]["code"] == (
        "overhead_o2_supply_limited"
    )
    assert reservation["o2_supply_flag"]["f"] == reservation["f"]
    assert {"CrO2", "CrO3"} <= set(reservation["scaled_species"])
    for species in ("CrO2", "CrO3"):
        gross_demand = math.fsum(
            row["demanded_mol"]
            for row in reservation["consumers"]
            if row["species"] == species
        )
        assert reservation["net_demanded_mol_by_species"][species] == (
            pytest.approx(gross_demand, rel=1e-12)
        )
        assert reservation[
            "submitted_evaporation_o2_debit_mol_by_species"
        ][species] == pytest.approx(
            gross_demand * reservation["f"], rel=1e-12, abs=1e-24,
        )
    for species in ("CrO2", "CrO3"):
        demand = next(
            row["demanded_mol"]
            for row in reservation["consumers"]
            if row["consumer"] == "oxidative_evaporation"
            and row["species"] == species
        )
        reserved = reservation[
            "submitted_evaporation_o2_debit_mol_by_species"
        ][species]
        assert reserved == pytest.approx(
            demand * reservation["f"], rel=1e-12, abs=1e-24,
        )
        transition = next(
            (
                transition
                for transition in tick_transitions
                if transition.name == f"evaporate_{species}"
            ),
            None,
        )
        if transition is None:
            assert any(
                row["species"] == species
                for row in reservation["o2_supply_flag"]["consumers"]
            )
            continue
        assert sim._transition_species_mol(
            transition,
            side="debits",
            account="process.overhead_gas",
            species="O2",
        ) == pytest.approx(reserved, rel=1e-12, abs=1e-24)
        transition_index = tick_transitions.index(transition)
        for credit_species in reservation[
            "unscaled_o2_credit_mol_by_species"
        ]:
            credit_transition = next(
                (
                    transition
                    for transition in tick_transitions[:transition_index]
                    if transition.name in {
                        f"evaporate_{credit_species}",
                        f"condense_{credit_species}",
                    }
                    if sim._transition_species_mol(
                        transition,
                        side="credits",
                        account="process.overhead_gas",
                        species="O2",
                    ) > 0.0
                ),
                None,
            )
            assert credit_transition is not None, credit_species
        flags = tuple(
            flag
            for lot in (*transition.debits, *transition.credits)
            for flag in lot.meta.get("flags", ())
        )
        assert any(
            flag["code"] == "overhead_o2_supply_limited"
            and flag["f"] == reservation["f"]
            for flag in flags
        )

def test_random_optimizer_candidate_reserves_c2a_h17_oxygen(
    monkeypatch,
):
    profile = _load_yaml("optimize_profiles/lunar_mare_low_ti.yaml")
    schema = RecipeSchema()
    resolved_profile = resolve_profile(
        profile,
        expected_feedstock="lunar_mare_low_ti",
        schema=schema,
        scoring_fidelity="high",
    )
    schema = schema.with_pinned_paths(
        resolved_profile.get("pinned_paths", ())
    )
    candidate = RandomStrategy(
        schema,
        seed=0,
        sampler_name="scipy-sobol",
    ).ask(1)[0]
    assert candidate.id == "random-0-000000"
    assert candidate.patch.to_nested()["campaigns"]["C0"][
        "dT_dt_C_per_hr"
    ] == pytest.approx(69.80171831324697)

    # The C0 optimizer path normally ignores the run-hour budget and continues
    # through campaign completion. Bound this regression to 32 ticks so it
    # covers both the C2A_STAGED h0 batch at global hour 17 and condense_CrO2
    # at hour 31 without running the remaining campaigns.
    monkeypatch.setitem(
        evaluate.__globals__,
        "_c0_pyrolysis_continues_through_later_steps",
        lambda *_args, **_kwargs: False,
    )
    profile["run"]["hours"] = 32
    profile["fidelities"]["high"]["hours"] = 32

    capture: dict = {"h17": None}
    active_route: dict = {"record": None}
    original_route = EvaporationMixin._route_to_condensation
    original_condensation_dispatch = (
        EvaporationMixin._dispatch_condensation_route
    )
    original_reserve = CondensationRouteResult._reserve_overhead_oxygen
    h31_condense_cr_o2: list[dict] = []

    def capture_reservation(route_result, *args, **kwargs):
        reservation = original_reserve(route_result, *args, **kwargs)
        record = active_route["record"]
        if record is not None:
            available = args[0] if args else kwargs.get("available_mol")
            record["reservations"].append({
                "available_argument_mol": available,
                "species_order": tuple(kwargs.get("species_order", ())),
                "evaporation_debits": copy.deepcopy(
                    kwargs.get("evaporation_o2_debit_mol_by_species") or {}
                ),
                "evaporation_credits": copy.deepcopy(
                    kwargs.get("evaporation_o2_credit_mol_by_species") or {}
                ),
                "condensation_credits": copy.deepcopy(
                    kwargs.get("condensation_o2_credit_mol_by_species") or {}
                ),
                "reservation": copy.deepcopy(reservation),
            })
        return reservation

    def capture_route(
        sim, evap_flux, *, available_overhead_o2_mol=None,
    ):
        is_h17 = (
            sim.melt.hour == 17
            and sim.melt.campaign == CampaignPhase.C2A_STAGED
            and sim.melt.campaign_hour == 0
        )
        record = None
        if is_h17:
            record = {
                "sim": sim,
                "transition_start": len(sim.atom_ledger.transitions),
                "reservations": [],
                "opening_argument_mol": available_overhead_o2_mol,
                "evap_flux_species_order": tuple(evap_flux.species_kg_hr),
                "evap_flux_species_kg_hr": copy.deepcopy(
                    evap_flux.species_kg_hr
                ),
            }
            capture["h17"] = record
            active_route["record"] = record
        try:
            result = original_route(
                sim,
                evap_flux,
                available_overhead_o2_mol=available_overhead_o2_mol,
            )
        except Exception as exc:
            if record is not None:
                record["error"] = exc
                record["stack"] = traceback.format_exc()
                record["transitions"] = tuple(
                    sim.atom_ledger.transitions[record["transition_start"]:]
                )
            raise
        else:
            if record is not None:
                record["transitions"] = tuple(
                    sim.atom_ledger.transitions[record["transition_start"]:]
                )
            return result
        finally:
            if record is not None:
                active_route["record"] = None

    def capture_h31_condensation(sim, species, condensed_kg, sp_data, route):
        record = None
        if species == "CrO2" and sim.melt.hour == 31:
            record = {
                "sim": sim,
                "condensed_kg": float(condensed_kg),
                "reservation": copy.deepcopy(
                    route.overhead_o2_reservation or {}
                ),
                "booking_before": copy.deepcopy(
                    route.wall_reaction_booking_by_species.get("CrO2")
                ),
                "transition_start": len(sim.atom_ledger.transitions),
            }
            h31_condense_cr_o2.append(record)
        try:
            result = original_condensation_dispatch(
                sim, species, condensed_kg, sp_data, route,
            )
        except Exception as exc:
            if record is not None:
                record["error"] = str(exc)
                record["booking_after"] = copy.deepcopy(
                    route.wall_reaction_booking_by_species.get("CrO2")
                )
            raise
        if record is not None:
            record["booking_after"] = copy.deepcopy(
                route.wall_reaction_booking_by_species.get("CrO2")
            )
            record["transition"] = next(
                (
                    transition
                    for transition in sim.atom_ledger.transitions[
                        record["transition_start"]:
                    ]
                    if transition.name == "condense_CrO2"
                ),
                None,
            )
        return result

    monkeypatch.setattr(
        CondensationRouteResult,
        "_reserve_overhead_oxygen",
        capture_reservation,
    )
    monkeypatch.setattr(EvaporationMixin, "_route_to_condensation", capture_route)
    monkeypatch.setattr(
        EvaporationMixin,
        "_dispatch_condensation_route",
        capture_h31_condensation,
    )

    evaluation_error = None
    try:
        scored = evaluate(
            candidate.patch,
            "lunar_mare_low_ti",
            "high",
            profile=profile,
            candidate_id=candidate.id,
        )
    except Exception as exc:  # noqa: BLE001 - retain the captured batch diagnosis
        evaluation_error = exc
        scored = None
    record = capture["h17"]
    assert record is not None, (
        "optimizer did not reach C2A_STAGED h17: "
        f"scored={scored}; evaluation_error={evaluation_error!r}"
    )
    assert record["reservations"], (
        "h17 batch bypassed the shared reservation; "
        f"error={record.get('error')!r}; "
        f"stack={(record.get('stack') or '').splitlines()[-18:]}"
    )
    batch_reservations = [
        call
        for call in record["reservations"]
        if set(call["species_order"])
        == set(record["evap_flux_species_order"])
    ]
    assert batch_reservations, (
        "optimizer h17 reached only per-species reservation calls: "
        f"route_species={record['evap_flux_species_order']}; "
        f"calls={[call['species_order'] for call in record['reservations']]}"
    )
    reservation_call = batch_reservations[-1]
    reservation = reservation_call["reservation"]
    first_reservation = batch_reservations[0]["reservation"]
    assert first_reservation[
        "unscaled_o2_credit_mol_by_species"
    ]["SiO"] > 0.0
    assert "SiO" not in reservation_call["evaporation_credits"]
    sim = record["sim"]
    transitions = record.get("transitions", ())

    def transition_o2(transition, side):
        return sim._transition_species_mol(
            transition,
            side=side,
            account="process.overhead_gas",
            species="O2",
        )

    o2_sequence = tuple(
        (index, transition.name, transition_o2(transition, "credits")
         - transition_o2(transition, "debits"))
        for index, transition in enumerate(transitions)
        if transition_o2(transition, "credits")
        or transition_o2(transition, "debits")
    )
    credit_positions = {
        species: tuple(
            index for index, name, amount in o2_sequence
            if name in {f"evaporate_{species}", f"condense_{species}"}
            and amount > 0.0
        )
        for species in first_reservation.get(
            "unscaled_o2_credit_mol_by_species", {}
        )
    }
    diagnostic = {
        "opening_A_mol": reservation.get("pre_batch_available_mol"),
        "available_A_mol": reservation.get("available_mol"),
        "reservation_input_opening_mol": record["opening_argument_mol"],
        "unscaled_credits_mol": reservation.get(
            "unscaled_o2_credit_mol_by_species", {}
        ),
        "initial_unscaled_credits_mol": first_reservation.get(
            "unscaled_o2_credit_mol_by_species", {}
        ),
        "evaporation_credit_inputs_mol": reservation_call[
            "evaporation_credits"
        ],
        "condensation_credit_inputs_mol": reservation_call[
            "condensation_credits"
        ],
        "route_species_order": record["evap_flux_species_order"],
        "route_evaporation_rates_kg_hr": record[
            "evap_flux_species_kg_hr"
        ],
        "batch_reservation_orders": [
            call["species_order"] for call in batch_reservations
        ],
        "consumers_and_demand_mol": reservation.get("consumers", ()),
        "SigmaD_mol": reservation.get("demanded_mol"),
        "CrO2_consumers": [
            row for row in reservation.get("consumers", ())
            if row.get("species") == "CrO2"
        ],
        "f": reservation.get("f"),
        "scaled_species": reservation.get("scaled_species"),
        "credit_commit_positions": credit_positions,
        "ordered_O2_transitions_mol": o2_sequence,
        "error": str(record.get("error") or ""),
        "evaluation_error": str(evaluation_error or ""),
        "evaporate_CrO2_commit_stack": "\n".join(
            (record.get("stack") or "").splitlines()[-18:]
        ),
        "h31_condense_CrO2": [
            {
                "condensed_kg": item["condensed_kg"],
                "reservation_f": item["reservation"].get("f"),
                "reservation_scaled_species": item["reservation"].get(
                    "scaled_species"
                ),
                "error": item.get("error"),
                "booking_before": item.get("booking_before"),
                "booking_after": item.get("booking_after"),
            }
            for item in h31_condense_cr_o2
        ],
    }
    assert evaluation_error is None and record.get("error") is None, (
        "optimizer candidate random-0-000000 rejected the global h17 "
        "C2A_STAGED O2 draw; reservation/commit diagnostic: "
        + json.dumps(diagnostic, sort_keys=True, default=str)
    )
    assert len(h31_condense_cr_o2) == 1, diagnostic
    h31 = h31_condense_cr_o2[0]
    h31_reservation = h31["reservation"]
    h31_factor = float(h31_reservation["f"])
    assert h31_factor < 1.0
    assert "CrO2" in h31_reservation["scaled_evaporation_species"]
    original_legs = h31["booking_before"]["reaction_legs"]
    scaled_legs = h31["booking_after"]["reaction_legs"]
    assert original_legs
    assert len(scaled_legs) == len(original_legs)
    for original_leg, scaled_leg in zip(original_legs, scaled_legs):
        assert scaled_leg["vapour_mol"] == pytest.approx(
            original_leg["vapour_mol"] * h31_factor,
            rel=1e-12,
            abs=1e-24,
        )
        assert scaled_leg["oxygen_credit_mol"] == pytest.approx(
            original_leg["oxygen_credit_mol"] * h31_factor,
            rel=1e-12,
            abs=1e-24,
        )
        assert scaled_leg["oxygen_debit_mol"] == pytest.approx(
            original_leg["oxygen_debit_mol"] * h31_factor,
            rel=1e-12,
            abs=1e-24,
        )
        assert scaled_leg["products_mol"].keys() == original_leg[
            "products_mol"
        ].keys()
        for product, mol in original_leg["products_mol"].items():
            assert scaled_leg["products_mol"][product] == pytest.approx(
                mol * h31_factor,
                rel=1e-12,
                abs=1e-24,
            )
    transition = h31["transition"]
    assert transition is not None
    committed_products: dict[str, float] = {}
    for leg in scaled_legs:
        for product, mol in leg["products_mol"].items():
            committed_products[product] = (
                committed_products.get(product, 0.0) + mol
            )
    for product, mol in committed_products.items():
        assert h31["sim"]._transition_species_mol(
            transition,
            side="credits",
            account=None,
            species=product,
        ) == pytest.approx(mol, rel=1e-12, abs=1e-24)
    assert h31["sim"]._transition_species_mol(
        transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    ) == pytest.approx(
        math.fsum(leg["oxygen_credit_mol"] for leg in scaled_legs),
        rel=1e-12,
        abs=1e-24,
    )
    assert reservation["status"] == "ok"
    assert "reservation_refreshed_unlisted_consumer" not in reservation
    assert reservation["f"] < 1.0
    assert reservation["unscaled_o2_credit_mol_by_species"] == {}
    assert not any(
        name in {"evaporate_SiO", "condense_SiO"} and amount > 0.0
        for _index, name, amount in o2_sequence
    )
    first_o2_draw = next(
        (index, name, amount)
        for index, name, amount in o2_sequence
        if amount < 0.0
    )
    committed_o2_before_draw = math.fsum(
        amount
        for index, _name, amount in o2_sequence
        if index < first_o2_draw[0]
    )
    assert committed_o2_before_draw > 0.0
    assert reservation["pre_batch_available_mol"] == pytest.approx(
        record["opening_argument_mol"] + committed_o2_before_draw,
        rel=1e-12,
        abs=1e-24,
    )
    for species in ("CrO2", "CrO3"):
        assert species in reservation["scaled_species"]
        demand = next(
            row["demanded_mol"]
            for row in reservation["consumers"]
            if row["consumer"] == "oxidative_evaporation"
            and row["species"] == species
        )
        submitted = reservation[
            "submitted_evaporation_o2_debit_mol_by_species"
        ][species]
        assert submitted == pytest.approx(
            demand * reservation["f"], rel=1e-12, abs=1e-24,
        )
        draw = next(
            (
                transition for transition in transitions
                if transition.name == f"evaporate_{species}"
            ),
            None,
        )
        if draw is None:
            assert any(
                row["species"] == species
                for row in reservation["o2_supply_flag"]["consumers"]
            )
            continue
        assert transition_o2(draw, "debits") == pytest.approx(
            submitted, rel=1e-12, abs=1e-24,
        )
        assert any(
            flag["code"] == "overhead_o2_supply_limited"
            and flag["f"] == reservation["f"]
            for lot in (*draw.debits, *draw.credits)
            for flag in lot.meta.get("flags", ())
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
    route_results = []
    routed_fluxes = []
    original_route = sim.condensation_model.route

    def capture_route(*args, **kwargs):
        if args:
            routed_flux = args[0]
            routed_fluxes.append({
                "species_kg_hr": dict(routed_flux.species_kg_hr),
                "total_kg_hr": float(routed_flux.total_kg_hr),
            })
        result = original_route(*args, **kwargs)
        route_results.append(result)
        return result

    monkeypatch.setattr(sim.condensation_model, "route", capture_route)

    opening_o2_mol = float(
        sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
        or 0.0
    )
    transition_start = len(sim.atom_ledger.transitions)
    snapshot = sim.step()

    # Default-off skips the optional shadow. This step still hits the
    # mandatory C0 pipe cap: one estimate is over capacity. The shared O2
    # reservation can reduce the admitted release further after this cap.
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
    assert cap_record["scale"] == pytest.approx(
        capacity_kg_hr / demand_kg_hr, rel=0.0, abs=0.0
    )
    released_kg_hr = snapshot.evap_flux.total_kg_hr
    released_species = {
        str(species): float(rate)
        for species, rate in snapshot.evap_flux.species_kg_hr.items()
        if float(rate) > 0.0
    }
    assert len(routed_fluxes) == 1
    # The C0 cap computes scale=C/demand, with C and demand in kg/h. The
    # scaled flux builder drops rates at or below 1e-15 kg/h, so the Studio
    # route input is 1.9025e-15 kg/h below C. Its committed source flux is a
    # further 7.01236444e-13 kg/h lower: the route writer reconstructs the
    # source debit from materializable products and retains an ordinary vapor
    # remainder below EMPTY_KG_TOLERANCE (1e-12 kg) in the source. The Studio
    # reservation has f=1 and no O2-limited flags, so this subfloor remainder
    # is not an O2 clamp.
    assert routed_fluxes[0]["total_kg_hr"] == pytest.approx(
        0.00025385914969553624, rel=0.0, abs=0.0,
    )
    assert released_kg_hr == pytest.approx(
        0.0002538591489942998,
        rel=0.0,
        abs=0.0,
    ), (
        f"post-route species={released_species!r}; "
        f"pre-route species={routed_fluxes[0]['species_kg_hr']!r}; "
        f"pipe capacity={capacity_kg_hr!r}"
    )
    assert demand_kg_hr - capacity_kg_hr > _NONTRIVIAL_FLUX_KG_HR

    # Capture the batch plan while the production route runner applies it.
    # The reservation is stored on this same route result before any vapor
    # or condensation transition commits.
    batch_reservations = [
        result.overhead_o2_reservation
        for result in route_results
        if isinstance(result.overhead_o2_reservation, dict)
        and any(
            row["consumer"] == "oxidative_evaporation"
            and row["demanded_mol"] > 0.0
            for row in result.overhead_o2_reservation["consumers"]
        )
    ]
    reservation = batch_reservations[-1]
    available_o2_mol = reservation["available_mol"]
    demanded_o2_mol = reservation["demanded_mol"]
    factor = reservation["f"]
    assert demanded_o2_mol <= available_o2_mol
    assert factor == 1.0
    assert reservation["o2_supply_flag"] is None
    assert all(
        row["consumer"] != "overhead_bleed"
        for row in reservation["consumers"]
    )
    tick_transitions = sim.atom_ledger.transitions[transition_start:]
    o2_deltas = [
        sim._transition_species_mol(
            transition,
            side="credits",
            account="process.overhead_gas",
            species="O2",
        )
        - sim._transition_species_mol(
            transition,
            side="debits",
            account="process.overhead_gas",
            species="O2",
        )
        for transition in tick_transitions
    ]
    first_o2_draw_index = next(
        index for index, delta in enumerate(o2_deltas) if delta < 0.0
    )
    committed_source_o2_mol = math.fsum(
        delta
        for index, delta in enumerate(o2_deltas)
        if index < first_o2_draw_index
    )
    assert committed_source_o2_mol > 0.0
    assert reservation["unscaled_o2_credit_mol_by_species"] == {}
    assert reservation["pre_batch_available_mol"] == pytest.approx(
        opening_o2_mol + committed_source_o2_mol,
        rel=1e-12,
        abs=1e-24,
    )
    assert available_o2_mol == pytest.approx(
        reservation["pre_batch_available_mol"],
        rel=1e-12,
        abs=1e-24,
    )
    bleed_index = next(
        index for index, transition in enumerate(tick_transitions)
        if transition.reason == "overhead_bleed"
    )
    batch_last_index = max(
        index for index, transition in enumerate(tick_transitions)
        if transition.reason.startswith(("evaporate_", "condense_"))
    )
    assert bleed_index > batch_last_index
    flagged_evaporation = {}
    flagged_transitions = set()
    for transition in sim.atom_ledger.transitions:
        flags = tuple(
            flag
            for lot in (*transition.debits, *transition.credits)
            for flag in lot.meta.get("flags", ())
            if flag.get("code") == "overhead_o2_supply_limited"
        )
        if flags:
            flagged_transitions.add(transition.reason)
            if transition.reason.startswith("evaporate_"):
                flagged_evaporation[
                    transition.reason.removeprefix("evaporate_")
                ] = flags
    assert not flagged_transitions
    assert not flagged_evaporation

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
    # Overhead bleed credits O2 after the cap. That credit is not in the
    # admitted vapour flux, and it is the only extra cleaned-melt debit.
    bleed_o2_kg = 0.0
    for transition in sim.atom_ledger.transitions:
        if transition.reason != "overhead_bleed":
            continue
        for lot in transition.credits:
            bleed_o2_kg += float(lot.species_kg.get(OXYGEN_SPECIES, 0.0))
    source_after_kg = float(
        sim.atom_ledger.total_kg_by_account("process.cleaned_melt")
    )
    assert abs(snapshot.melt_mass_kg - source_after_kg) <= _NONTRIVIAL_FLUX_KG_HR
    assert abs(
        (source_before_kg - source_after_kg) - (released_kg_hr + bleed_o2_kg)
    ) <= _NONTRIVIAL_FLUX_KG_HR
    assert sim._subsolidus_pending_release is None
    assert snapshot.mass_balance_error_pct <= 5.0e-12
    # Premise: this C0 batch opens with effectively zero headspace O2, but
    # unscaled SiO and CrO evaporation return 3.6688645714435573e-7 and
    # 1.2205970757342106e-8 mol O2. Their sum A=3.7909242790169786e-7 mol
    # exceeds the CrO2 and CrO3 draws ΣD=5.6064911595477497e-8 mol, so f=1
    # and no route is supply-limited. The earlier 99.99796521879644% result
    # came from omitting those pending credits and scaling unrelated routes.
    # Units are mol O2 throughout; A/ΣD is dimensionless.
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
        lambda: params,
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
    for owner_result in transport_calls:
        assert owner_result["demand_kg_hr"] < owner_result["capacity_kg_hr"]
    bakeout = getattr(sim, "_last_subsolidus_bakeout", None) or {}
    assert "transport_cap" not in bakeout
    assert snapshot.evap_flux.total_kg_hr == pytest.approx(
        max(call["demand_kg_hr"] for call in transport_calls),
        rel=0.0,
        abs=0.0,
    )


def test_hot_non_c0_campaign_keeps_analytical_ceiling_flux_species():
    """Ca/Ti ceiling flux stays live on a hot campaign the C0 cap does not scale."""
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C4)
    sim.melt.temperature_C = 1600.0

    snapshot = sim.step()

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
    assert snapshot.overhead.transport_saturation_pct > 100.0

    reasons = [transition.reason for transition in sim.atom_ledger.transitions]
    reason_set = set(reasons)
    for required in (
        "evaporate_Ca",
        "evaporate_CaO_gas",
        "evaporate_Ti",
        "evaporate_TiO",
        "evaporate_TiO2_gas",
        "condense_Ca",
    ):
        assert required in reason_set, required

    # The old single-Stage-4 condensate roster does not describe the split:
    # read the production route's stage inventories for the designated alkalis
    # and preserve unassigned oxide vapors in the terminal offgas projection.
    stages = {stage.stage_key: stage for stage in sim.train.stages}
    na_collector = stages[NA_COLLECTOR_STAGE_KEY].collected_kg
    k_trap = stages[K_TRAP_STAGE_KEY].collected_kg
    assert na_collector["Na"] > 0.0
    assert na_collector["Mg"] > 0.0
    assert k_trap["K"] > 0.0
    offgas = sim.atom_ledger.project_account_kg("terminal.offgas")
    for species in (
        "Al2O",
        "AlO",
        "CaO_gas",
        "CrO",
        "MgO_gas",
        "SiO2_gas",
        "TiO",
        "TiO2_gas",
    ):
        assert offgas.get(species, 0.0) > 0.0, species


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
        owner_demand_kg_hr,
        rel=0.0,
        abs=0.0,
    )
    bakeout = getattr(sim, "_last_subsolidus_bakeout", None) or {}
    assert "transport_cap" not in bakeout
    assert "condense_Si" in {
        transition.reason for transition in sim.atom_ledger.transitions
    }
    assert sim.melt.campaign == CampaignPhase.C0


def test_explicit_runtime_enforcement_uses_configured_finite_capacity(monkeypatch):
    payload = _load_yaml("thermal_train_params.yaml")
    payload["cold_train"]["runtime_enforcement"]["value"] = True
    params = thermal_train_parameters_from_mapping(payload)
    monkeypatch.setattr(
        "simulator.thermal_train.thermal_train_parameters_from_mapping",
        lambda: params,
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
    expected, _ = sim._evaporation_flux_control_inputs(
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
