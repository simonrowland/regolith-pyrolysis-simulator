from __future__ import annotations

import copy
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, replace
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
from simulator.accounting import AccountingError, resolve_species_formula
from simulator.alpha_kinetics import ANALYTICAL_UPPER_BOUND_ALPHA_STATUS
from simulator.capacity_coupling import (
    CapacityCouplingRefusalError,
    CapacityShadowRefusal,
    CapacityShadowResult,
    combined_saturation,
    partition_melt_oxygen,
    solve_capacity_shadow,
)
from simulator.chemistry.langmuir_knudsen import GAS_CONSTANT_J_MOL_K
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    NA_COLLECTOR_STAGE_KEY,
)
from simulator.core import PyrolysisSimulator
from simulator.evaporation import (
    EvaporationFluxRefusal,
    EvaporationMixin,
    PRE_RG_EFFECTIVE_PRESSURE_SOURCE_ID,
    _STAGE0_PHOSPHORUS_VAPOUR_CARRIERS,
    _pre_rg_effective_pressure_source,
)
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT,
    PA_PER_BAR,
)
from simulator.state import CampaignPhase, EvaporationFlux
from simulator.vapour_rail.activity import ActivityVerdictKind
from simulator.vapour_rail.batch import (
    FluxEligible,
    PressureRefusal,
    PressureValue,
    VapourBatch,
)
from simulator.vapour_rail.catalog import OUT_OF_RANGE_STATUS
from simulator.vapour_rail.instrumentation import (
    EffectivePressureSource,
    TYPED_FAILURE_EFFECTIVE_PRESSURE_SPECIES_SET_MISMATCH,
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


def _load_yaml(name: str) -> dict:
    return yaml.safe_load((DATA_DIR / name).read_text())


def _real_capacity_sim():
    return _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
    )


def test_persisted_headspace_keeps_explicit_zero_but_not_missing_o2():
    host = SimpleNamespace(
        _melt_headspace_composition_mbar={"O2": 0.0, "junk0": 0.0},
        _evaporation_bulk_partial_pressure_pa=lambda _species: 0.0,
    )

    assert EvaporationMixin._langmuir_headspace_partials_Pa(host, {}) == {
        "O2": 0.0
    }

    host._melt_headspace_composition_mbar = {}
    assert EvaporationMixin._langmuir_headspace_partials_Pa(host, {}) == {}


@pytest.mark.parametrize("path", ["live", "capacity"])
def test_invalid_molar_mass_is_species_local_with_peer_flux(path, monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    pressures = {
        str(species): 0.0
        for species in equilibrium.vapor_pressures_Pa
    }
    pressures.update({"Fe": 100.0, "Na": 100.0})
    equilibrium.vapor_pressures_Pa.clear()
    equilibrium.vapor_pressures_Pa.update(pressures)
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(pressures)
    sim.vapor_pressures["metals"]["Fe"]["molar_mass_g_mol"] = "invalid"

    if path == "capacity":
        capacity = FiniteCapacity(0.05)
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        monkeypatch.setattr(
            sim,
            "_cold_train_capacity_policy",
            lambda: (capacity, cold_train),
        )
        result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
            sim, equilibrium
        )
        fluxes = result.evaporation_flux_kg_hr
    else:
        result = sim._calculate_evaporation(equilibrium)
        fluxes = result.species_kg_hr

    assert fluxes.get("Na", 0.0) > 0.0
    assert "Fe" not in fluxes
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "invalid_molar_mass"
        for notice in sim._last_vapour_batch_flux_overlay.get("notices", ())
        if isinstance(notice, Mapping)
    )


def _install_b1318_cap_zero_input(sim, zero_species):
    """Create real overhead inventory and provenance for a cap proof."""
    from simulator.state import MOLAR_MASS

    zero_species = (
        (zero_species,)
        if isinstance(zero_species, str)
        else tuple(zero_species)
    )
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {
            species: float(MOLAR_MASS[species]) / 1000.0
            for species in zero_species
        },
        source="b1318 production closure-zero input",
        material_origin="feedstock",
    )
    partial_pa = capacity_coupling._headspace_partial_pressures_Pa(
        {species: 1.0 for species in zero_species},
        species=zero_species,
        temperature_K=sim._headspace_temperature_K(),
        volume_m3=sim._headspace_volume_m3(),
    )
    provenance = dict(
        sim._last_vapor_pressure_diagnostic.get(
            "vapor_pressure_numerator_provenance", {}
        )
    )
    for species in zero_species:
        provenance[species] = {
            "pressure_rail": "condensed_raoult_psat",
            "pO2_bar": float(
                sim._last_vapor_pressure_diagnostic[
                    "source_reaction_fO2_bar"
                ]
            ),
            "activity_factor": 1.0,
            "raw_metal_activity_root": 2.0,
            "P_reference_Antoine_Pa": 1.0,
        }
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ] = provenance
    transport_reader = getattr(
        sim, "_vapor_pressure_dispatch_pO2_bar", None
    )
    if callable(transport_reader):
        # This fixture supplies the already-evaluated batch snapshot; mark
        # its transport operand as the same one used by the capacity trial
        # so the resolver can validate its cap proof without replacing the
        # test provenance with a second provider evaluation.
        sim._last_vapor_pressure_diagnostic["pO2_bar"] = transport_reader()
    # With no redox buffer, the real closure has no root; the cap is below
    # the zero species' own partial pressure.
    sim._melt_redox_source_capacity_mol_per_ln_fO2 = (
        lambda **_kwargs: 0.0
    )
    sim._melt_headspace_composition_mbar = {
        species: pressure / 100.0
        for species, pressure in partial_pa.items()
    }


def _restrict_real_capacity_catalog(sim, equilibrium, species):
    """Keep a real compiled/sectioned catalog for a focused carrier pin."""
    from simulator.vapour_rail.catalog import VapourRailCatalog

    species = frozenset(str(item) for item in species)
    catalog = sim.vapour_rail_catalog
    legacy_projection = catalog.legacy_view()
    assert {"metals", "oxide_vapors"} <= set(legacy_projection)
    for section, rows in tuple(legacy_projection.items()):
        if isinstance(rows, dict):
            legacy_projection[section] = {
                key: value for key, value in rows.items() if key in species
            }
    sim.vapour_rail_catalog = VapourRailCatalog(
        species={
            key: value
            for key, value in catalog.species.items()
            if key in species
        },
        legacy_projection=legacy_projection,
        request_rules=tuple(
            rule for rule in catalog.request_rules
            if rule.species_id in species
        ),
        catalog_payload=sim.vapor_pressure_catalog_data,
    )
    equilibrium.vapor_pressures_Pa = {
        key: value
        for key, value in equilibrium.vapor_pressures_Pa.items()
        if key in species
    }
    diagnostic = sim._last_vapor_pressure_diagnostic
    for key in ("vapor_pressures_Pa", "backend_vapor_pressures_Pa"):
        values = diagnostic.get(key)
        if isinstance(values, Mapping):
            diagnostic[key] = {
                item: value for item, value in values.items()
                if item in species
            }
    provenance = diagnostic.get("vapor_pressure_numerator_provenance")
    if isinstance(provenance, Mapping):
        diagnostic["vapor_pressure_numerator_provenance"] = {
            item: value for item, value in provenance.items()
            if item in species
        }


@pytest.mark.parametrize(
    ("free_buffer_o2_mol", "initial_log_fO2"),
    [(1000.0, 78.0), (0.001, 78.0), (0.0, 78.0)],
)
def test_d500_pressure_ceiling_forces_kress_reduction_without_authority(
    free_buffer_o2_mol,
    initial_log_fO2,
):
    from simulator.fe_redox import (
        kress91_fe3_over_sigma_fe,
        melt_mol_fractions_for_kress91,
    )

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = initial_log_fO2
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    if free_buffer_o2_mol:
        sim.atom_ledger.load_external_mol(
            "reservoir.fo2_buffer",
            {"O2": free_buffer_o2_mol},
            source="d-500 pressure-ceiling test",
            material_origin="feedstock",
        )
    sim._resolved_melt_redox_gate_authority = lambda _authority: None
    sim._fe_redox_internal_o2_capacity_mol_this_hr = 1.0

    total_pressure_log = math.log10(sim.melt.p_total_mbar / 1000.0)
    cleaned = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    total_fe_mol = cleaned.get("FeO", 0.0) + 2.0 * cleaned.get("Fe2O3", 0.0)
    kress_fraction = kress91_fe3_over_sigma_fe(
        fO2_log=total_pressure_log,
        mol_fractions=melt_mol_fractions_for_kress91(
            sim._melt_oxide_wt_pct()
        ),
        T_K=1873.15,
        pressure_bar=sim.melt.p_total_mbar / 1000.0,
    )
    expected_fe2o3_reduction = max(
        0.0,
        cleaned.get("Fe2O3", 0.0) - 0.5 * kress_fraction * total_fe_mol,
    )
    expected_route = free_buffer_o2_mol + 0.5 * expected_fe2o3_reduction
    before_iron = {
        species: sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
            species, 0.0
        )
        for species in ("FeO", "Fe2O3")
    }
    before_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)

    sim._settle_evaporative_redox_after_batch()

    diagnostic = sim._last_fe_redox_respeciation_diagnostic
    after_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    routed = after_overhead_o2 - before_overhead_o2
    after_iron = {
        species: sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
            species, 0.0
        )
        for species in ("FeO", "Fe2O3")
    }

    assert after_iron["FeO"] == pytest.approx(
        before_iron["FeO"] + 2.0 * expected_fe2o3_reduction
    )
    assert after_iron["Fe2O3"] == pytest.approx(
        before_iron["Fe2O3"] - expected_fe2o3_reduction
    )
    assert diagnostic["type"] == "total_pressure_fo2_ceiling_applied"
    assert diagnostic["liquidus_authority_notice"]["type"] == (
        "total_pressure_ceiling_forced_fe_reduction_without_liquidus_authority"
    )
    assert diagnostic["liquidus_authority_notice"]["authority"] == "extrapolated"
    assert diagnostic["liquidus_authority_notice"]["model"] == "Kress91"
    assert diagnostic["liquidus_authority_notice"]["fe2o3_reduced_mol"] == pytest.approx(
        expected_fe2o3_reduction
    )
    notice = diagnostic["liquidus_authority_notice"]
    assert notice["temperature_C"] == pytest.approx(1600.0)
    assert notice["log10_total_pressure_bar"] == pytest.approx(
        total_pressure_log
    )
    assert notice["stored_log10_fO2_before"] == initial_log_fO2
    assert notice["o2_routed_to_overhead_mol"] == pytest.approx(expected_route)
    assert diagnostic["stored_log10_fO2_before"] == initial_log_fO2
    assert diagnostic["stored_log10_fO2_after"] == pytest.approx(total_pressure_log)
    assert diagnostic["log10_total_pressure_bar"] == total_pressure_log
    assert diagnostic["o2_routed_to_overhead_mol"] == pytest.approx(expected_route)
    assert diagnostic["fe_split_o2_routed_to_overhead_mol"] == pytest.approx(
        0.5 * expected_fe2o3_reduction
    )
    assert diagnostic["fe_split_withheld_by_d496"] is (
        expected_fe2o3_reduction <= 1.0e-12
    )
    assert diagnostic["excess_o2_to_headspace_mol"] == pytest.approx(
        expected_route
    )
    assert notice["type"] == (
        "total_pressure_ceiling_forced_fe_reduction_without_liquidus_authority"
    )
    assert notice["reason"] == "no admissible liquidus authority"
    assert routed == pytest.approx(expected_route)
    assert ("EXCESS_OXYGEN_TO_GAS" in diagnostic["flags"]) is (
        expected_route > 1.0e-12
    )


def test_d501_ferric_inventory_with_empty_composition_refuses_ceiling(
    monkeypatch,
):
    import engines.builtin.fe_redox_respeciation as fe_redox_provider

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = 78.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._resolved_melt_redox_gate_authority = lambda _authority: None
    sim._fe_redox_internal_o2_capacity_mol_this_hr = 1.0
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"Fe2O3": 1.0},
        source="d-501 ferric inventory refusal fixture",
        material_origin="feedstock",
    )
    initial_fO2_log = sim._current_melt_redox_fO2_log()
    cleaned = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    assert cleaned["Fe2O3"] > 0.0

    # The redox rule must distinguish missing Kress composition evidence from
    # an actually ferric-free account.
    monkeypatch.setattr(
        fe_redox_provider,
        "composition_wt_pct_from_account_view",
        lambda *_args, **_kwargs: {},
    )
    with pytest.raises(EvaporationFluxRefusal) as refusal:
        sim._settle_evaporative_redox_after_batch()

    diagnostic = refusal.value.diagnostic
    assert refusal.value.reason == (
        "fe_redox_kress91_basis_inconsistent_with_ferric_inventory"
    )
    assert diagnostic["n_FeO"] == pytest.approx(cleaned.get("FeO", 0.0))
    assert diagnostic["n_Fe2O3"] == pytest.approx(cleaned["Fe2O3"])
    assert diagnostic["composition_view_totals_wt_pct"] == {}
    assert diagnostic["composition_view_total_wt_pct"] == 0.0
    assert diagnostic.get("type") != "total_pressure_fo2_ceiling_applied"
    assert sim._current_melt_redox_fO2_log() == initial_fO2_log
    assert not any(
        item.get("type") == "total_pressure_fo2_ceiling_applied"
        for item in sim._fe_redox_respeciation_diagnostics_this_hr
    )


def test_d501_ferric_inventory_with_empty_composition_refuses_without_ceiling(
    monkeypatch,
):
    import engines.builtin.fe_redox_respeciation as fe_redox_provider

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -1.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"Fe2O3": 1.0},
        source="d-501 ferric inventory refusal fixture",
        material_origin="feedstock",
    )
    cleaned = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    assert cleaned["Fe2O3"] > 0.0
    initial_fO2_log = sim._current_melt_redox_fO2_log()

    monkeypatch.setattr(
        fe_redox_provider,
        "composition_wt_pct_from_account_view",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim,
        "_resolve_fe_redox_respeciation_authority",
        lambda *_args, **_kwargs: ({"source": "test-liquid-authority"}, True),
    )
    monkeypatch.setattr(
        sim,
        "_melt_fO2_reference_state_at_temperature",
        lambda *_args, **_kwargs: (-1.0, 1873.15),
    )
    monkeypatch.setattr(
        sim, "_melt_redox_fO2_upper_bound_log", lambda: 100.0
    )

    with pytest.raises(EvaporationFluxRefusal) as refusal:
        sim._apply_fe_redox_respeciation(gate_authority={"source": "test"})

    assert refusal.value.reason == (
        "fe_redox_kress91_basis_inconsistent_with_ferric_inventory"
    )
    assert refusal.value.diagnostic["n_FeO"] == pytest.approx(
        cleaned.get("FeO", 0.0)
    )
    assert refusal.value.diagnostic["n_Fe2O3"] == pytest.approx(
        cleaned["Fe2O3"]
    )
    assert refusal.value.diagnostic["composition_view_totals_wt_pct"] == {}
    assert sim._current_melt_redox_fO2_log() == initial_fO2_log


@pytest.mark.parametrize("feo_mol", [0.0, 1.0])
def test_d501_ferric_free_reducing_only_provider_is_no_atom_action(feo_mol):
    from engines.builtin.fe_redox_respeciation import (
        BuiltinFeRedoxRespeciationProvider,
    )
    from simulator.chemistry.kernel import (
        ChemistryIntent,
        IntentRequest,
        ProviderAccountView,
    )

    sim = _real_capacity_sim()
    request = IntentRequest(
        intent=ChemistryIntent.FE_REDOX_RESPECIATION,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"FeO": feo_mol, "Fe2O3": 0.0},
                "process.overhead_gas": {},
                "reservoir.fo2_buffer": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1600.0,
        pressure_bar=2.0e-4,
        fO2_log=78.0,
        control_inputs={"source": "test", "reducing_only": True},
    )

    result = BuiltinFeRedoxRespeciationProvider().dispatch(request)

    assert result.status == "ok"
    assert result.transition is None
    assert result.diagnostic["respeciation_status"] == "no_oxidized_iron"
    assert result.diagnostic["n_FeO"] == feo_mol
    assert result.diagnostic["n_Fe2O3"] == 0.0
    assert "target_ferric_fraction" not in result.diagnostic
    assert request.account_view.accounts["process.cleaned_melt"]["FeO"] == feo_mol


def test_d501_ferric_free_empty_kress_basis_has_no_synthetic_target(
    monkeypatch,
):
    import engines.builtin.fe_redox_respeciation as fe_redox_provider
    from engines.builtin.fe_redox_respeciation import (
        BuiltinFeRedoxRespeciationProvider,
    )
    from simulator.chemistry.kernel import (
        ChemistryIntent,
        IntentRequest,
        ProviderAccountView,
    )

    sim = _real_capacity_sim()
    monkeypatch.setattr(
        fe_redox_provider,
        "composition_wt_pct_from_account_view",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        fe_redox_provider,
        "melt_mol_fractions_for_kress91",
        lambda _composition: {},
    )
    request = IntentRequest(
        intent=ChemistryIntent.FE_REDOX_RESPECIATION,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"FeO": 1.0, "Fe2O3": 0.0},
                "process.overhead_gas": {},
                "reservoir.fo2_buffer": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1400.0,
        pressure_bar=2.0e-4,
        fO2_log=-1.0,
        control_inputs={"source": "test"},
    )

    result = BuiltinFeRedoxRespeciationProvider().dispatch(request)

    assert result.status == "ok"
    assert result.transition is None
    assert result.diagnostic["respeciation_status"] == "no_oxidized_iron"
    assert result.diagnostic["composition_view_totals_wt_pct"] == {}
    assert "target_ferric_fraction" not in result.diagnostic


def test_d503_floor_authority_keeps_green_collapsing_ferric_capacity_fixture():
    from simulator.chemistry.kernel import ChemistryIntent
    from tests.test_sso_r_r20_state import _make_sim

    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 1000.0},
        source="test oxygen for ferric saturation",
        material_origin="feedstock",
    )
    controls = {
        "oxygen_source": "fo2_buffer",
        "internal_o2_capacity_mol": 1000.0,
    }
    initial = sim._dispatch_only(
        ChemistryIntent.FE_REDOX_RESPECIATION,
        fO2_log=78.0,
        control_inputs=controls,
    )
    sim._commit_proposal(
        ChemistryIntent.FE_REDOX_RESPECIATION,
        initial.transition,
        diagnostic=initial.diagnostic,
        control_inputs=controls,
    )
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"FeO": 0.1},
        source="test trace ferrous evaporand",
        material_origin="feedstock",
    )
    sim._project_cleaned_melt_from_atom_ledger()
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = 78.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()

    before_fe2o3_mol = sim.atom_ledger.mol_by_account(
        "process.cleaned_melt"
    ).get("Fe2O3", 0.0)
    before_overhead_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    sim._credit_evaporation_transition(
        "Fe", 0.001, 0.001, sim.vapor_pressures["metals"]["Fe"]
    )
    sim._settle_evaporative_redox_after_batch()

    diagnostic = sim._last_fe_redox_respeciation_diagnostic
    after_fe2o3_mol = sim.atom_ledger.mol_by_account(
        "process.cleaned_melt"
    ).get("Fe2O3", 0.0)
    after_overhead_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    reduced_fe2o3_mol = before_fe2o3_mol - after_fe2o3_mol
    routed_o2_mol = after_overhead_o2_mol - before_overhead_o2_mol

    assert reduced_fe2o3_mol == pytest.approx(968.54, abs=0.01)
    assert routed_o2_mol == pytest.approx(894.53, abs=0.01)
    assert sim._current_melt_redox_fO2_log() == pytest.approx(
        math.log10(2.0e-4)
    )
    # The fixture is in the certified silica band, so d-503 admits the
    # Kress floor presumption and d-500's no-authority notice does not apply.
    notice = diagnostic["liquidus_authority_notice"]
    assert notice["type"] == "kress91_floor_liquidus_presumption"
    assert notice["authority"] == "fallback"
    assert "not a liquidus" in notice["presumption"]


def test_missing_surface_po2_reference_has_a_distinct_refusal_code():
    from simulator.langmuir_surface_oxygen import (
        LANGMUIR_SURFACE_MISSING_PO2_REFERENCE,
        apply_langmuir_surface_oxygen,
    )

    compiled = SimpleNamespace(
        species={
            "CaO_gas": SimpleNamespace(
                evaluator=SimpleNamespace(pO2_exponent=-0.5)
            )
        }
    )
    result = apply_langmuir_surface_oxygen(
        {"CaO_gas": 1.0},
        temperature_K=2173.15,
        compiled_catalog=compiled,
        melt_redox_capacity_mol_per_ln_fO2=0.0,
    )

    assert result.applied is True
    assert result.refused_species == {
        "CaO_gas": "missing pO2 reference; surface pressure omitted"
    }
    assert result.refusal_codes_by_species == {
        "CaO_gas": LANGMUIR_SURFACE_MISSING_PO2_REFERENCE,
    }


def test_surface_floor_gate_uses_each_carriers_provider_fugacity_when_source_missing():
    from simulator.langmuir_surface_oxygen import apply_langmuir_surface_oxygen

    sim = _real_capacity_sim()
    carriers = {"Ca": 1.0, "Mg": 1.0}
    result = apply_langmuir_surface_oxygen(
        carriers,
        temperature_K=1873.15,
        legacy_catalog=sim.vapor_pressures,
        compiled_catalog=sim.vapour_rail_catalog,
        source_reaction_fO2_bar=None,
        source_reaction_fO2_bar_by_species={
            "Ca": 1.0e-13,
            "Mg": 1.0e-6,
        },
        transport_pO2_bar_by_species={
            "Ca": 1.0e-9,
            "Mg": 1.0e-9,
        },
        melt_redox_capacity_mol_per_ln_fO2=1.0,
    )

    assert result.eval_pO2_below_physical_floor is False
    assert result.applied is False


def test_surface_floor_gate_prefers_in_band_source_fO2():
    from simulator.langmuir_surface_oxygen import apply_langmuir_surface_oxygen

    sim = _real_capacity_sim()
    carriers = {"Ca": 1.0, "Mg": 1.0}
    result = apply_langmuir_surface_oxygen(
        carriers,
        temperature_K=1873.15,
        legacy_catalog=sim.vapor_pressures,
        compiled_catalog=sim.vapour_rail_catalog,
        source_reaction_fO2_bar=1.0e-6,
        source_reaction_fO2_bar_by_species={
            "Ca": 1.0e-13,
            "Mg": 1.0e-6,
        },
        transport_pO2_bar_by_species={
            "Ca": 1.0e-9,
            "Mg": 1.0e-9,
        },
        melt_redox_capacity_mol_per_ln_fO2=1.0,
    )

    # A present source fO2 is the intrinsic melt operand; a lower carrier
    # reference does not replace it in the floor decision.
    assert result.eval_pO2_below_physical_floor is False


def test_surface_floor_gate_uses_in_band_source_over_carrier_floor():
    from simulator.langmuir_surface_oxygen import apply_langmuir_surface_oxygen

    sim = _real_capacity_sim()
    result = apply_langmuir_surface_oxygen(
        {"Ca": 1.0},
        temperature_K=1873.15,
        legacy_catalog=sim.vapor_pressures,
        compiled_catalog=sim.vapour_rail_catalog,
        source_reaction_fO2_bar=1.0e-6,
        source_reaction_fO2_bar_by_species={"Ca": 1.0e-30},
        melt_redox_capacity_mol_per_ln_fO2=1.0,
    )

    assert result.eval_pO2_below_physical_floor is False
    assert result.applied is False


@pytest.mark.parametrize(
    ("gas_resistance_enabled", "hkl_upper_bound", "zero"),
    [
        (False, False, False),
        (True, False, True),
        (False, True, False),
        (True, True, False),
    ],
)
def test_b1318_cap_zero_proof_uses_publisher_transport_drive(
    gas_resistance_enabled,
    hkl_upper_bound,
    zero,
    monkeypatch,
):
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.langmuir_surface_oxygen import _condensed_cap
    from simulator.vapour_rail.instrumentation import CONTROL_FLUX_PRESSURES_KEY

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 1000.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _restrict_real_capacity_catalog(sim, equilibrium, {"Fe"})
    pressure = equilibrium.vapor_pressures_Pa["Fe"]
    provenance = sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]
    _already_capped, _raw_activity, cap = _condensed_cap(
        provenance, pressure
    )
    assert cap is not None and cap > 0.0
    assert sim.vapour_rail_catalog.species["Fe"].evaluator is not None
    kernel_config = dict(sim.setpoints.get("chemistry_kernel", {}) or {})
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    series_config["gas_resistance_enabled"] = gas_resistance_enabled
    kernel_config["evaporation_series_resistance"] = series_config
    sim.setpoints["chemistry_kernel"] = kernel_config
    iron_row = sim.vapor_pressures["metals"]["Fe"]
    if hkl_upper_bound:
        iron_row["gas_transport_model"] = (
            "hkl_kinetic_upper_bound_no_chapman_enskog"
        )
    else:
        iron_row.pop("gas_transport_model", None)
    sim._melt_redox_source_capacity_mol_per_ln_fO2 = (
        lambda **_kwargs: 0.0
    )
    overhead_partials = {"Fe": cap + 500.0}
    provider_calls = []
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_real_provider(provider, request):
        result = real_dispatch(provider, request)
        provider_calls.append((
            dict(request.control_inputs[CONTROL_FLUX_PRESSURES_KEY]),
            dict(result.diagnostic or {}),
            dict(request.control_inputs),
        ))
        return result

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider, "dispatch", capture_real_provider
    )
    sim._calculate_evaporation(
        equilibrium,
        overhead_partials_override_Pa=overhead_partials,
    )
    overlay = sim._last_vapour_batch_flux_overlay
    assert overlay["batch_channel_states"]["Fe"] == (
        "zero_by_physics" if zero else "eligible"
    )
    if zero:
        evidence = overlay["net_driving_force_by_species"]["Fe"]
        assert evidence["capped_equilibrium_pressure_Pa"] == pytest.approx(cap)
        assert evidence["headspace_partial_pressure_Pa"] == pytest.approx(
            cap + 500.0
        )
        assert evidence["bulk_backpressure_Pa"] == (
            cap + 500.0
            if gas_resistance_enabled and not hkl_upper_bound
            else 0.0
        )
        assert evidence["driving_force_Pa"] == pytest.approx(
            -500.0 if gas_resistance_enabled and not hkl_upper_bound else cap
        )
        assert evidence["driving_force_sign"] == "non_positive"
    else:
        assert cap > 0.0
        assert "Fe" not in overlay.get("net_driving_force_by_species", {})
    assert (overlay["batch_channel_states"]["Fe"] == "zero_by_physics") is zero
    if zero:
        assert provider_calls == []
    else:
        assert provider_calls
        provider_pressures, provider_diagnostic, _ = provider_calls[-1]
        assert provider_pressures["Fe"] > 0.0
        assert provider_diagnostic["evaporation_flux_kg_hr"]["Fe"] > 0.0


def test_publisher_hkl_transport_selection_prefers_sidecar():
    from engines.builtin.evaporation_flux import (
        _publisher_hkl_upper_bound_transport_species,
    )

    selected = _publisher_hkl_upper_bound_transport_species(
        {
            "hkl_upper_bound_transport_species": ("Si",),
            "transport_eligibility_by_species": {
                "Na": "hkl_upper_bound",
            },
        },
        {
            "hkl_upper_bound_transport_species": ("Fe",),
            "transport_eligibility_by_species": {
                "Ca": "hkl_upper_bound",
            },
        },
    )

    assert selected == frozenset({"Si", "Na"})


def test_b1318_disabled_gas_film_does_not_prove_zero_from_partial(monkeypatch):
    from engines.builtin.evaporation_flux import (
        BuiltinEvaporationFluxProvider,
        _coerce_alpha_by_species,
        publisher_effective_alpha,
    )
    from simulator.langmuir_surface_oxygen import _condensed_cap
    from simulator.vapour_rail.instrumentation import CONTROL_FLUX_PRESSURES_KEY

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 1000.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _restrict_real_capacity_catalog(sim, equilibrium, {"Fe", "SiO"})
    provenance = sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]
    fe_cap = _condensed_cap(
        provenance["Fe"], equilibrium.vapor_pressures_Pa["Fe"]
    )[2]
    assert fe_cap is not None and fe_cap > 0.0
    assert sim.vapour_rail_catalog.species["Fe"].evaluator is not None
    assert sim.vapour_rail_catalog.species["SiO"].evaluator is not None
    sim._melt_redox_source_capacity_mol_per_ln_fO2 = (
        lambda **_kwargs: 0.0
    )
    sim.setpoints.setdefault("chemistry_kernel", {})[
        "evaporation_series_resistance"
    ] = {"gas_resistance_enabled": False}
    partials = {
        "Fe": fe_cap + 500.0,
        "SiO": 0.5 * equilibrium.vapor_pressures_Pa["SiO"],
    }
    real_flux_dispatch = BuiltinEvaporationFluxProvider.dispatch
    flux_provider_calls = []

    def capture_real_flux(provider, request):
        result = real_flux_dispatch(provider, request)
        flux_provider_calls.append((
            dict(request.control_inputs[CONTROL_FLUX_PRESSURES_KEY]),
            dict(result.diagnostic or {}),
            dict(request.control_inputs),
        ))
        return result

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider, "dispatch", capture_real_flux
    )
    flux = sim._calculate_evaporation(
        equilibrium,
        overhead_partials_override_Pa=partials,
    )
    assert flux_provider_calls
    provider_pressures, provider_diagnostic, _ = flux_provider_calls[-1]
    overlay = sim._last_vapour_batch_flux_overlay
    # Green's species_drive_bulk_Pa only treats the partial as backpressure
    # when gas resistance is enabled, so this film-off vector cannot prove a
    # cap-zero channel.
    assert overlay["batch_channel_states"]["Fe"] == "eligible"
    assert "Fe" not in overlay["net_driving_force_by_species"]
    assert provider_pressures["Fe"] > 0.0
    assert provider_pressures["SiO"] > 0.0
    assert provider_diagnostic["evaporation_flux_kg_hr"]["SiO"] > 0.0
    assert flux.species_kg_hr["SiO"] > 0.0

    request_controls = flux_provider_calls[-1][2]
    series = provider_diagnostic["evaporation_series_resistance"]["SiO"]
    assert request_controls["overhead_partials_Pa"]["SiO"] == pytest.approx(
        partials["SiO"]
    )
    alpha = publisher_effective_alpha(
        "SiO",
        1873.15,
        _coerce_alpha_by_species(request_controls.get("alpha")),
        allow_unmeasured_alpha_fallback=bool(
            request_controls.get("allow_unmeasured_alpha_fallback", False)
        ),
        unmeasured_alpha_fallback_species_allowlist=(
            None
            if request_controls.get("unmeasured_alpha_fallback_species") is None
            else set(request_controls["unmeasured_alpha_fallback_species"])
        ),
    ).alpha
    molar_mass = request_controls["molar_mass_kg_mol"]["SiO"]
    expected_sio_rate = (
        # With the gas film disabled, green's species_drive_bulk_Pa returns
        # zero backpressure for SiO; the stored partial is not subtracted.
        equilibrium.vapor_pressures_Pa["SiO"]
        * alpha
        * math.sqrt(
            molar_mass
            / (2.0 * math.pi * GAS_CONSTANT_J_MOL_K * 1873.15)
        )
        * sim.melt.melt_surface_area_m2
        * 3600.0
    )
    assert provider_pressures["SiO"] == pytest.approx(
        equilibrium.vapor_pressures_Pa["SiO"]
    )
    assert series["P_bulk_Pa"] == pytest.approx(0.0)
    assert provider_diagnostic["evaporation_flux_kg_hr"]["SiO"] == pytest.approx(
        expected_sio_rate
    )


def test_pt0_off_grid_cap_zero_reuses_current_dispatch(monkeypatch):
    from simulator.evaporation import _cap_zero_proof_operands
    from simulator.reduced_real_determinism import PT0DeterminismStore

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.003
    sim.melt.p_total_mbar = 1000.0
    sim._pt0_determinism_store = PT0DeterminismStore()
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _restrict_real_capacity_catalog(sim, equilibrium, {"Fe"})
    _install_b1318_cap_zero_input(sim, "Fe")
    diagnostic = sim._last_vapor_pressure_diagnostic
    assert diagnostic["temperature_K"] == pytest.approx(1873.15, abs=1e-9)
    provenance = diagnostic["vapor_pressure_numerator_provenance"]["Fe"]
    sim.vapor_pressures["metals"]["Fe"].pop("gas_transport_model", None)
    sim.setpoints.setdefault("chemistry_kernel", {}).setdefault(
        "evaporation_series_resistance", {}
    )["gas_resistance_enabled"] = True
    monkeypatch.setattr(
        sim, "_dispatch_vapor_pressure_kernel_at_current_state",
        lambda **kwargs: pytest.fail("redundant vapour-pressure dispatch"),
    )
    partials = {"Fe": 2.0}
    sim._calculate_evaporation(equilibrium, overhead_partials_override_Pa=partials)
    overlay = sim._last_vapour_batch_flux_overlay
    assert overlay["batch_channel_states"]["Fe"] == "zero_by_physics"
    proof = overlay["net_driving_force_by_species"]["Fe"]
    assert proof["temperature_K"] == pytest.approx(1873.15, abs=1e-9)
    assert _cap_zero_proof_operands(
        "Fe", 1.0, provenance, partials, host=sim,
        closure_K=1873.153, evaluation_K=1873.14, gas_resistance_enabled=True,
        hkl_upper_bound=False, surface_oxygen_bound=False,
    ) is None


@pytest.mark.parametrize("evaluation_K, reference", [
    (None, 1.0), (math.nan, 1.0), (1773.15, 1.0), (1873.15, math.nan),
])
def test_cap_zero_rejects_stale_temperature_and_invalid_reference(evaluation_K, reference):
    from simulator.evaporation import _cap_zero_proof_operands

    proof = _cap_zero_proof_operands(
        "Fe", 1.0,
        {"pressure_rail": "condensed_raoult_psat", "activity_factor": 1.0,
         "raw_metal_activity_root": 2.0, "P_reference_Antoine_Pa": reference},
        {"Fe": 2.0},
        host=SimpleNamespace(melt=SimpleNamespace(temperature_C=1500.0)),
        closure_K=1873.15, evaluation_K=evaluation_K, gas_resistance_enabled=True,
        hkl_upper_bound=False, surface_oxygen_bound=False,
    )
    if evaluation_K is None:
        assert proof["temperature_K"] == 1873.15
    else:
        assert proof is None


@pytest.mark.parametrize(
    "missing_reference, surface_po2", [(False, None), (True, None), (True, 1e-7)]
)
@pytest.mark.parametrize("missing_operand", ["price", "activity", "both"])
def test_failed_root_cap_needs_only_condensed_reference_and_film(
    missing_reference, surface_po2, missing_operand,
):
    from simulator.langmuir_surface_oxygen import (
        LANGMUIR_SURFACE_MISSING_PO2_REFERENCE,
        LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
    )

    provenance = {"pressure_rail": "condensed_raoult_psat", "P_reference_Antoine_Pa": 1.0}
    if missing_operand == "price":
        provenance.update(activity_factor=1.0, raw_metal_activity_root=2.0)
    overlay = {"batch_channel_states": {"Fe": "eligible"}}
    if missing_operand == "activity":
        overlay["selected_runtime_pa_by_species"] = {"Fe": 0.5}
    code = (
        LANGMUIR_SURFACE_MISSING_PO2_REFERENCE if missing_reference
        else LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED
    )
    controls = EvaporationMixin._evaporation_provider_controls_for_state(
        SimpleNamespace(setpoints={}, melt=SimpleNamespace(temperature_C=1600.0)), {},
        overhead_partials_Pa={"Fe": 60000.0}, overhead_pressure_pa=None,
        flux_pressures={}, flux_overlay=overlay, surface_oxygen_bound=surface_po2 is not None,
        vapor_pressure_diagnostic={"temperature_K": 1873.15 + 1e-10, "vapor_pressure_numerator_provenance": {"Fe": provenance}},
        surface={
            "applied": True, "surface_pO2_bar": surface_po2,
            "refused_species": {"Fe": "failed root"},
            "refusal_codes_by_species": {"Fe": code},
        },
        reproof_cap_zero=True,
    )
    assert overlay["batch_channel_states"]["Fe"] == "zero_by_physics"
    assert overlay["net_driving_force_by_species"]["Fe"]["driving_force_Pa"] == -59999.0
    assert controls["vapour_batch_flux_pressures_Pa"] == {}


@pytest.mark.parametrize("sole_carrier", [False, True])
def test_live_failed_root_never_publishes_unclosed_carrier(monkeypatch, sole_carrier):
    from simulator.langmuir_surface_oxygen import (
        _SurfaceOxygenBalanceNoRoot,
    )
    import simulator.langmuir_surface_oxygen as surface_oxygen

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    sim.setpoints.setdefault("chemistry_kernel", {})[
        "evaporation_series_resistance"
    ] = {"gas_resistance_enabled": True}
    _install_b1318_cap_zero_input(sim, "Fe")
    if sole_carrier:
        _restrict_real_capacity_catalog(sim, equilibrium, {"Fe"})
        original = dict(equilibrium.vapor_pressures_Pa)
        original_stamp = sim._evaluated_transport_pO2_bar
        fresh = copy.deepcopy(sim._last_vapor_pressure_diagnostic)
        fresh.update(status="ok", pO2_bar=1.0e-7, vapor_pressures_Pa={"Fe": 0.75})
        assert original["Fe"] != 0.75
        dispatches = []

        def fresh_price(**kwargs):
            dispatches.append(kwargs)
            return SimpleNamespace(status="ok", diagnostic=fresh), fresh["pO2_bar"]

        sim._dispatch_vapor_pressure_kernel_at_current_state = fresh_price
        sim._vapor_pressure_dispatch_pO2_bar = lambda: fresh["pO2_bar"]
        assert original_stamp != fresh["pO2_bar"]
    # Pin a failed-root film with two physical carriers. The literal total is
    # independent of the production projection: 60 kPa Fe + 50 kPa SiO.
    expected_partials = {"Fe": 60000.0, "SiO": 50000.0}
    sim._melt_headspace_composition_mbar = {
        species: pressure / 100.0
        for species, pressure in expected_partials.items()
    }

    failed_roots = []
    control_builds = []
    real_control_builder = (
        EvaporationMixin._evaporation_provider_controls_for_state
    )

    def fail_at_root_boundary(*args, **kwargs):
        failed_roots.append((args, kwargs))
        raise _SurfaceOxygenBalanceNoRoot(
            "vacuum oxygen balance has no root in the declared pO2 bracket"
        )

    def capture_control_builder(host, base_controls, **kwargs):
        controls = real_control_builder(host, base_controls, **kwargs)
        surface = kwargs.get("surface")
        diagnostic = (
            surface.as_diagnostic()
            if callable(getattr(surface, "as_diagnostic", None))
            else {}
        )
        if (
            diagnostic.get("applied") is True
            and diagnostic.get("surface_pO2_bar") is None
        ):
            control_builds.append(dict(controls))
        return controls

    monkeypatch.setattr(
        surface_oxygen,
        "_solve_net_surface_balance",
        fail_at_root_boundary,
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_evaporation_provider_controls_for_state",
        capture_control_builder,
    )

    flux = sim._calculate_evaporation(equilibrium)
    final_overlay = sim._last_evaporation_flux_diagnostic[
        "vapour_batch_flux_overlay"
    ]

    assert failed_roots
    assert control_builds
    controls = control_builds[-1]
    film = controls["overhead_partials_Pa"]
    assert film["Fe"] == pytest.approx(expected_partials["Fe"])
    assert film["SiO"] == pytest.approx(50000.0)
    assert controls["overhead_pressure_pa"] == 110000.0
    # The pure-condensed cap is independent of the failed oxygen root.
    assert final_overlay["batch_channel_states"]["Fe"] == "zero_by_physics"
    assert "Fe" not in final_overlay["batch_channel_refusal_codes"]
    evidence = final_overlay["net_driving_force_by_species"]["Fe"]
    assert evidence["capped_equilibrium_pressure_Pa"] == 1.0
    assert evidence["headspace_partial_pressure_Pa"] == 60000.0
    assert evidence["driving_force_Pa"] == -59999.0
    assert evidence["driving_force_sign"] == "non_positive"
    assert "Fe" not in controls["vapour_batch_flux_pressures_Pa"]
    assert not any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        for notice in final_overlay.get("notices", ())
        if isinstance(notice, Mapping)
    )
    provider_rates = sim._last_evaporation_flux_diagnostic[
        "evaporation_flux_kg_hr"
    ]
    if sole_carrier:
        assert len(dispatches) == 1
        assert equilibrium.vapor_pressures_Pa == original
        assert sim._evaluated_transport_pO2_bar == original_stamp
        assert provider_rates == {}
        assert flux.species_kg_hr == {}
        return
    assert provider_rates["Si"] > 0.0
    assert flux.species_kg_hr["Si"] == pytest.approx(provider_rates["Si"])
    assert "Fe" not in flux.species_kg_hr
    assert "SiO" in final_overlay.get("selected_runtime_pa_by_species", {})


@pytest.mark.parametrize("partial_pa", [None, 0.0, 1500.0, 2000.0])
def test_step_only_forwards_cap_proof_for_same_partial(partial_pa):
    proof = {
        "headspace_partial_pressure_Pa": 1500.0,
        "capped_equilibrium_pressure_Pa": 1000.0,
        "driving_force_Pa": -500.0,
        "driving_force_sign": "non_positive",
    }
    host = SimpleNamespace(_last_vapour_batch_flux_overlay={
        "batch_channel_states": {"Si": "zero_by_physics"},
        "net_driving_force_by_species": {"Si": proof},
    })
    partials = None if partial_pa is None else {"Si": partial_pa}
    result = SimpleNamespace(partial_pressures_Pa=partials)
    proofs, _, _ = EvaporationMixin._reconcile_step_capacity_availability(
        host, result, (False, None)
    )
    assert proofs == ({"Si": proof} if partial_pa == 1500.0 else {})


def test_live_fallback_reopens_cap_zero_proof_after_film_evacuates(monkeypatch):
    from simulator.chemistry.kernel import ChemistryIntent

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _install_b1318_cap_zero_input(sim, "Fe")
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]["P_reference_Antoine_Pa"] = 1000.0
    sim._melt_headspace_composition_mbar = {"Fe": 0.0}
    sim._melt_redox_source_capacity_mol_per_ln_fO2 = (
        lambda **_kwargs: 1.0
    )
    candidate = {
        "capped_equilibrium_pressure_Pa": 1000.0,
        "headspace_partial_pressure_Pa": 1500.0,
        "bulk_backpressure_Pa": 1500.0,
        "driving_force_Pa": -500.0,
        "driving_force_sign": "non_positive",
    }
    provider_controls = []
    dispatch = sim._dispatch_only

    def capture_dispatch(intent, *args, **kwargs):
        if intent == ChemistryIntent.EVAPORATION_FLUX:
            provider_controls.append(
                copy.deepcopy(kwargs.get("control_inputs", {}))
            )
        return dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(sim, "_dispatch_only", capture_dispatch)
    flux = sim._calculate_evaporation(
        equilibrium,
        cap_proven_zero_proofs={"Fe": candidate},
    )

    assert provider_controls
    controls = provider_controls[-1]
    assert controls["vapour_batch_flux_pressures_Pa"]["Fe"] > 0.0
    overlay = controls["vapour_batch_flux_overlay"]
    assert overlay["batch_channel_states"]["Fe"] == "eligible"
    assert "Fe" in flux.species_kg_hr
    assert flux.species_kg_hr["Fe"] > 0.0


@pytest.mark.parametrize('trial_o2_partial', [None, 0.0])
def test_invalid_cap_zero_without_pressure_reopens_callable_carrier(
    trial_o2_partial,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _install_b1318_cap_zero_input(sim, ("Fe", "SiO"))
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]["P_reference_Antoine_Pa"] = 1000.0
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ].pop("SiO", None)
    sim.vapor_pressures["metals"]["Fe"]["gas_transport_model"] = (
        "hkl_kinetic_upper_bound_no_chapman_enskog"
    )
    overhead_partials = {"Fe": 2000.0, "SiO": 50000.0}
    if trial_o2_partial is not None:
        overhead_partials['O2'] = trial_o2_partial
    dispatches = []
    provider_results = []
    dispatch_current = sim._dispatch_vapor_pressure_kernel_at_current_state

    def capture_dispatch(**kwargs):
        dispatches.append(dict(kwargs))
        result = dispatch_current(**kwargs)
        provider_results.append(result[0])
        return result

    sim._dispatch_vapor_pressure_kernel_at_current_state = capture_dispatch
    proof = {
        "capped_equilibrium_pressure_Pa": 1000.0,
        "headspace_partial_pressure_Pa": 1500.0,
        "bulk_backpressure_Pa": 1500.0,
        "driving_force_Pa": -500.0,
        "driving_force_sign": "non_positive",
    }

    pressures, overlay, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=1873.15,
        overhead_partials_Pa=overhead_partials,
        capacity_solve=True,
        cap_proven_zero_proofs={"Fe": proof},
    )

    if trial_o2_partial == 0.0:
        assert dispatches
        assert all(
            "observation_pO2_bar" not in dispatch
            for dispatch in dispatches
        )
        assert overlay["batch_channel_states"]["Fe"] == "eligible"
        assert pressures["Fe"] > 0.0
        fresh_fe_pressures = [
            result.diagnostic["vapor_pressures_Pa"]["Fe"]
            for result in provider_results
            if "Fe" in (result.diagnostic or {}).get("vapor_pressures_Pa", {})
        ]
        assert fresh_fe_pressures
        assert fresh_fe_pressures[-1] == pytest.approx(
            equilibrium.vapor_pressures_Pa["Fe"]
        )
        assert overlay["batch_channel_states"]["SiO"] == "eligible"
        operand = sim._vapor_pressure_dispatch_pO2_bar()
        assert operand > 0.0
        diagnostic = provider_results[-1].diagnostic
        assert diagnostic["pO2_bar"] == operand
        assert pressures["SiO"] > 0.0
        assert pressures["SiO"] == pytest.approx(
            diagnostic["vapor_pressures_Pa"]["SiO"], abs=0.0
        )
        notices = [
            notice for notice in overlay["notices"]
            if notice["kind"] == "transport_pO2_zero_observation"
        ]
        assert len(notices) == 1
        assert "species" not in notices[0]
        assert sim._last_vapour_carrier_snapshots["SiO"].provenance["pO2_bar"] == operand
        assert notices[0]["observation_pO2_bar"] == 0.0
        assert notices[0]["operand_pO2_bar"] == operand
        assert sim._last_vapour_batch_terminal_outcome.refusal is None
    else:
        assert dispatches
        assert all("observation_pO2_bar" not in dispatch for dispatch in dispatches)
        assert overlay["batch_channel_states"]["Fe"] == "eligible"
        assert pressures["Fe"] > 0.0
        assert pressures["SiO"] == pytest.approx(
            sim._last_vapour_carrier_snapshots["SiO"].closed_pressure_Pa
        )
        assert pressures["SiO"] > 0.0
        assert sim._last_vapour_batch_terminal_outcome.refusal is None


def test_r42_intrinsic_metal_missing_fugacity_is_typed_on_redispatch():
    from engines.builtin.vapor_pressure import BuiltinVaporPressureProvider
    from simulator.chemistry.kernel import ChemistryIntent, IntentRequest
    from simulator.chemistry.kernel.dto import ProviderAccountView

    sim = _real_capacity_sim()
    observation_request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=ProviderAccountView(
            accounts={'process.cleaned_melt': {'MgO': 1.0, 'FeO': 1.0}},
            species_formula_registry={},
        ),
        temperature_C=1900.0 - 273.15,
        pressure_bar=1e-6,
        control_inputs={
            'pO2_bar': 1e-9,
            'pO2_admission': 'observation',
            'intrinsic_fO2_log': None,
        },
    )

    provider_catalog = copy.deepcopy(sim.vapor_pressures)
    magnesium = provider_catalog['metals']['Mg']
    gas_rail = magnesium['gas_rail_standard_reaction']
    gas_rail['status'] = 'active'
    gas_rail['authoritative'] = True
    provider = BuiltinVaporPressureProvider(provider_catalog)
    result = provider.dispatch(observation_request)
    diagnostic = result.diagnostic or {}

    assert result.status == 'ok'
    assert diagnostic['pO2_bar'] == pytest.approx(1e-9)
    assert diagnostic['source_reaction_fO2_bar'] is None
    assert diagnostic['source_reaction_fO2_log10'] is None
    assert 'Fe' in diagnostic['vapor_pressures_Pa']
    assert 'provider_outcomes_by_species' not in diagnostic
    transport_only = provider.dispatch(replace(
        observation_request,
        control_inputs={'pO2_bar': 1e-9, 'pO2_admission': 'observation'},
    ))
    assert diagnostic['vapor_pressures_Pa']['Mg'] == (
        transport_only.diagnostic['vapor_pressures_Pa']['Mg']
    )
    provenance = diagnostic['vapor_pressure_numerator_provenance']['Mg']
    assert provenance['pO2_bar'] == 1e-9
    assert (
        'missing_intrinsic_fO2: species=Mg '
        'pressure_rail=gas_rail_liquid_oxide_standard_reaction '
        'intrinsic fugacity absent, used transport pO2=1e-09 bar'
    ) in result.warnings

    # Extract reproduction supplies measured pO2 as a standalone control.
    # Its measured transport pO2 still feeds the legacy pressure channel
    # without claiming that the melt supplied intrinsic_fO2_log.
    standalone_request = IntentRequest(
        intent=ChemistryIntent.VAPOR_PRESSURE,
        account_view=observation_request.account_view,
        temperature_C=observation_request.temperature_C,
        pressure_bar=observation_request.pressure_bar,
        control_inputs={
            'pO2_bar': 1e-9,
            'pO2_admission': 'observation',
        },
    )
    standalone = BuiltinVaporPressureProvider(sim.vapor_pressures).dispatch(
        standalone_request
    )
    standalone_diagnostic = standalone.diagnostic or {}
    assert 'Mg' in standalone_diagnostic['vapor_pressures_Pa']
    assert 'provider_outcomes_by_species' not in standalone_diagnostic


def test_batch_resolver_freezes_removed_carrier_snapshot_across_next_pass(
    monkeypatch,
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen
    import simulator.evaporation as evaporation

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    floor_bar = sim._oxygen_numerical_floor_bar()
    trace_o2_mol = sim._headspace_o2_mol_for_pO2_bar(floor_bar / 2.0)
    assert trace_o2_mol > 0.0
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas',
        {'O2': trace_o2_mol},
        source='R56 positive trace oxygen at numerical floor',
        material_origin='reagent',
    )
    sim._refresh_oxygen_reservoir_transport_pO2_for_vapor()
    assert sim.atom_ledger.physical_mol_by_account(
        'process.overhead_gas'
    )['O2'] > 0.0
    assert sim._vapor_pressure_dispatch_pO2_bar() == floor_bar
    # The batch diagnostic omits pO2 on this path. The resolver must record
    # the live floor-clamped operand rather than treat positive trace O2 as
    # absent based on its numerical value.
    sim._last_vapor_pressure_diagnostic.pop('pO2_bar', None)
    sim.setpoints.setdefault('chemistry_kernel', {})[
        'evaporation_series_resistance'
    ] = {'gas_resistance_enabled': True}
    provenance = {
        'Fe': {
            'pressure_rail': 'condensed_raoult_psat',
            'pO2_bar': 1e-6,
            'activity_factor': 1.0,
            'raw_metal_activity_root': 1.0,
            'P_reference_Antoine_Pa': 1000.0,
        },
        'SiO': {
            'pressure_rail': 'transport_headspace',
            'pO2_bar': 1e-6,
            'activity_factor': 1.0,
            'raw_metal_activity_root': 1.0,
            'P_reference_Antoine_Pa': 100000.0,
        },
    }
    batch = SimpleNamespace(
        requested_species_ids=frozenset({'Fe', 'SiO'}),
        channels_by_species={},
    )
    overlay = {
        'selected_runtime_pa_by_species': {},
        'batch_channel_states': {'Fe': 'eligible', 'SiO': 'eligible'},
        'batch_channel_refusal_codes': {},
        'net_driving_force_by_species': {},
        'notices': [],
    }
    prices = {'Fe': 1000.0, 'SiO': 100000.0}
    monkeypatch.setattr(
        sim, '_resolve_evaporation_vapour_batch',
        lambda *_args, **_kwargs: batch,
    )
    monkeypatch.setattr(
        evaporation, 'flux_pressures_from_batch',
        lambda *_args, **_kwargs: (dict(prices), copy.deepcopy(overlay)),
    )
    monkeypatch.setattr(
        evaporation, 'compare_live_shadow_to_batch_flux',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        EvaporationMixin, '_classify_hour_vapour_availability',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim, '_langmuir_melt_redox_capacity_mol_per_ln_fO2',
        lambda **_kwargs: None,
    )
    dispatch_calls = []

    def fresh_provider(**_kwargs):
        dispatch_calls.append(True)
        diagnostic = {
            'status': 'ok',
            'vapor_pressures_Pa': dict(prices),
            'vapor_pressure_numerator_provenance': copy.deepcopy(provenance),
            'source_reaction_fO2_bar': 1e-6,
            'pO2_bar': 1e-6,
        }
        return SimpleNamespace(status='ok', diagnostic=diagnostic), 1e-6

    monkeypatch.setattr(
        sim, '_dispatch_vapor_pressure_kernel_at_current_state', fresh_provider
    )
    closure_publications = []

    def close_surface(_sim, publication, **_kwargs):
        closed = dict(publication)
        closure_publications.append(closed)
        return LangmuirSurfaceOxygen(
            pressures_Pa=closed,
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin, '_closed_langmuir_pressures_for_partials', close_surface
    )
    real_controls = EvaporationMixin._evaporation_provider_controls_for_state
    snapshots_by_pass = []

    def record_snapshots(host, *args, **kwargs):
        controls = real_controls(host, *args, **kwargs)
        snapshots = kwargs['carrier_snapshots']
        snapshots_by_pass.append((
            dict(kwargs['flux_pressures']),
            snapshots['Fe'],
        ))
        return controls

    monkeypatch.setattr(
        EvaporationMixin, '_evaporation_provider_controls_for_state',
        record_snapshots,
    )
    pressures, _, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=1873.15,
        overhead_partials_Pa={'Fe': 1500.0, 'SiO': 0.0},
    )

    # Green's first pass consumes the batch publication. Fe's cap-zero proof
    # remains tied to that evaluation while retained SiO is repriced; 65-R1
    # therefore requires a second, full publication dispatch after closure.
    assert len(dispatch_calls) == 2
    assert closure_publications == [prices, {'SiO': prices['SiO']}]
    assert len(snapshots_by_pass) == 2
    assert snapshots_by_pass[0][1].channel_state == 'zero_by_physics'
    assert snapshots_by_pass[0][1].transport_pO2_bar == floor_bar
    assert snapshots_by_pass[1][0] == {'SiO': prices['SiO']}
    assert snapshots_by_pass[1][1] == snapshots_by_pass[0][1]
    assert pressures == {'SiO': prices['SiO']}


def test_batch_resolver_redispatches_when_headspace_changes_after_evaluation(
    monkeypatch,
):
    from simulator.chemistry.kernel import ChemistryIntent

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    transport_owner = {'pO2_bar': 0.001}
    monkeypatch.setattr(
        sim,
        '_vapor_pressure_dispatch_pO2_bar',
        lambda: transport_owner['pO2_bar'],
    )
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    evaluated_pO2_bar = sim._evaluated_transport_pO2_bar
    assert evaluated_pO2_bar == pytest.approx(0.001)
    sim._last_vapor_pressure_diagnostic.pop('pO2_bar', None)
    sim._melt_headspace_composition_mbar = {'O2': 1.0}

    original_dispatch = sim._dispatch_vapor_pressure_kernel_at_current_state
    original_provider_dispatch = sim._dispatch_only
    fresh_results = []
    provider_operands = []

    def capture_dispatch(*args, **kwargs):
        result = original_dispatch(*args, **kwargs)
        fresh_results.append((dict(kwargs), result[0]))
        return result

    def capture_provider_operand(intent, *args, **kwargs):
        if intent == ChemistryIntent.VAPOR_PRESSURE:
            provider_operands.append(kwargs['control_inputs']['pO2_bar'])
        return original_provider_dispatch(intent, *args, **kwargs)

    monkeypatch.setattr(
        sim,
        '_dispatch_vapor_pressure_kernel_at_current_state',
        capture_dispatch,
    )
    monkeypatch.setattr(sim, '_dispatch_only', capture_provider_operand)

    # Changing only the raw film partial does not change the transport
    # owner's 0.001 bar operand, so the initial publication is reused.
    sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        overhead_partials_Pa=None,
    )
    assert fresh_results == []
    sim._melt_headspace_composition_mbar = {'O2': 25.0}
    sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        overhead_partials_Pa=None,
    )
    assert fresh_results == []
    assert sim._evaluated_transport_pO2_bar == pytest.approx(0.001)

    # The owner now reads 25 mbar x 100 Pa/mbar / 1e5 Pa/bar = 0.025 bar.
    expected_pO2_bar = 0.025
    transport_owner['pO2_bar'] = expected_pO2_bar
    sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        overhead_partials_Pa=None,
    )

    assert len(fresh_results) == 1
    fresh_kwargs, fresh_result = fresh_results[0]
    assert 'observation_pO2_bar' not in fresh_kwargs
    assert len(provider_operands) == 1
    assert provider_operands[0] == pytest.approx(expected_pO2_bar)
    assert (fresh_result.diagnostic or {})['pO2_bar'] == pytest.approx(
        expected_pO2_bar
    )
    assert sim._evaluated_transport_pO2_recorded is True
    assert sim._evaluated_transport_pO2_bar == pytest.approx(
        expected_pO2_bar
    )
    assert equilibrium.vapor_pressures_Pa == (
        sim._last_vapor_pressure_diagnostic['vapor_pressures_Pa']
    )


def test_batch_resolver_publishes_with_unpriced_requested_p2o5(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    monkeypatch.setattr(sim, '_vapor_pressure_dispatch_pO2_bar', lambda: 0.001)
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    assert sim._evaluated_transport_pO2_bar == pytest.approx(0.001)
    prior = dict(equilibrium.vapor_pressures_Pa)
    assert 'P2O5_gas' not in prior

    monkeypatch.setattr(sim, '_vapor_pressure_dispatch_pO2_bar', lambda: 0.025)
    _, overlay, batch, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium, temperature_K=1873.15, overhead_partials_Pa=None,
    )
    assert 'P2O5_gas' in batch.requested_species_ids
    assert 'P2O5_gas' not in equilibrium.vapor_pressures_Pa
    assert equilibrium.vapor_pressures_Pa != prior
    diagnostic = sim._last_vapor_pressure_diagnostic
    assert diagnostic['vapor_pressures_Pa'] == equilibrium.vapor_pressures_Pa
    assert diagnostic['pO2_bar'] == pytest.approx(0.025)
    assert sim._evaluated_transport_pO2_bar == pytest.approx(0.025)
    assert not any(
        notice.get('kind') == 'vapour_closure_prices_unpublished'
        for notice in overlay.get('notices', ())
    )


@pytest.mark.parametrize(
    ('stamp_pressure_bar', 'expected_pressure_bar'),
    [(0.050, 0.050), (None, None)],
    ids=('refresh-evaluation', 'recorded-absence'),
)
def test_interval_transport_without_closure_uses_only_recorded_refresh(
    monkeypatch, stamp_pressure_bar, expected_pressure_bar
):
    import simulator.evaporation as evaporation
    from simulator.evaporation import (
        attach_evaluated_transport_pO2,
        remember_evaluated_transport_pO2,
    )

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    sim._last_vapor_pressure_diagnostic = {}
    remember_evaluated_transport_pO2(sim, stamp_pressure_bar)

    species = {'Fe'}
    batch = SimpleNamespace(
        requested_species_ids=frozenset(species),
        channels_by_species={},
    )
    overlay = {
        'selected_runtime_pa_by_species': {},
        'batch_channel_states': {'Fe': 'upper_bound'},
        'batch_channel_refusal_codes': {},
        'net_driving_force_by_species': {},
        'notices': [],
    }
    monkeypatch.setattr(
        sim,
        '_resolve_evaporation_vapour_batch',
        lambda *_args, **_kwargs: batch,
    )
    monkeypatch.setattr(
        evaporation,
        'flux_pressures_from_batch',
        lambda *_args, **_kwargs: ({'Fe': 100.0}, copy.deepcopy(overlay)),
    )
    monkeypatch.setattr(
        evaporation, 'compare_live_shadow_to_batch_flux', lambda **_kwargs: {}
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_classify_hour_vapour_availability',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim,
        '_langmuir_melt_redox_capacity_mol_per_ln_fO2',
        lambda **_kwargs: None,
    )
    provider_calls = []

    def unexpected_provider_call(**kwargs):
        provider_calls.append(kwargs)
        raise AssertionError('typed upper-bound channel must not be evaluated')

    monkeypatch.setattr(
        sim,
        '_dispatch_vapor_pressure_kernel_at_current_state',
        unexpected_provider_call,
    )
    sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=(
            equilibrium.temperature_C + CELSIUS_TO_KELVIN_OFFSET
        ),
    )

    # Fe is a typed upper-bound non-debit, so the real resolver starts with
    # no active carriers and evaluates no closure response. The independently
    # set refresh evidence (0.050 bar or recorded absence) remains in force.
    assert provider_calls == []
    assert getattr(sim, '_vapour_closure_transport_pO2_recorded', False) is False
    flux = SimpleNamespace()

    attach_evaluated_transport_pO2(flux, sim)

    assert flux.evaluated_transport_pO2 == {
        'pressure_bar': expected_pressure_bar,
        'evidence': 'vapour_evaluation',
    }


@pytest.mark.parametrize(
    'publication_case',
    (
        'mixed-ok',
        'catalog-continuation',
        'catalog-replaced',
        'catalog-refused',
        'mixed-unavailable',
        'mixed-missing-map',
        'mixed-partial-ok',
        'mixed-partial-stale-map',
        'mixed-out-of-domain',
        'mixed-out-of-domain-complete',
        'mixed-cap-zero-proof',
        'mixed-publication-different-operand',
        'single-evaluation',
        'single-evaluation-out-of-domain',
        'single-evaluation-out-of-domain-partial',
        'single-evaluation-drops-na',
    ),
)
def test_batch_resolver_publishes_coherent_evaluation_for_closure(
    monkeypatch, publication_case
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen
    import simulator.evaporation as evaporation

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    sim._last_vapor_pressure_diagnostic['pO2_bar'] = 0.025
    sim._evaluated_transport_pO2_recorded = True
    sim._evaluated_transport_pO2_bar = 0.025
    if publication_case == 'mixed-partial-stale-map':
        # The existing map was evaluated at 0.001 bar; its diagnostic does
        # not carry pO2_bar, so the d-401 stamp is the only operand evidence.
        sim._last_vapor_pressure_diagnostic.pop('pO2_bar', None)
        sim._evaluated_transport_pO2_bar = 0.001
    dropped = {
        'single-evaluation-out-of-domain-partial': ['Na', 'SiO'],
        'single-evaluation-drops-na': ['Na'],
    }.get(publication_case, [])
    if dropped:
        sim._last_vapor_pressure_diagnostic['pO2_bar'] = 0.001
        sim._evaluated_transport_pO2_bar = 0.001
    catalog_admitted = publication_case in {
        'catalog-continuation', 'catalog-replaced', 'catalog-refused',
    }
    if catalog_admitted:
        equilibrium.vapor_pressures_Pa.pop('Na')
        sim._last_vapor_pressure_diagnostic['vapor_pressures_Pa'] = dict(
            equilibrium.vapor_pressures_Pa
        )
    initial_equilibrium_pressures = dict(equilibrium.vapor_pressures_Pa)
    initial_equilibrium_sources = dict(equilibrium.vapor_pressures_source)
    initial_equilibrium_diagnostic = dict(
        sim._last_vapor_pressure_diagnostic
    )
    monkeypatch.setattr(
        sim, '_vapor_pressure_dispatch_pO2_bar', lambda: 0.025
    )

    species = {'Fe', 'SiO', 'Na'}
    batch = SimpleNamespace(
        requested_species_ids=frozenset(species),
        channels_by_species={},
    )
    initial_prices = {'Fe': 100.0, 'SiO': 200.0, 'Na': 300.0}
    overlay = {
        'selected_runtime_pa_by_species': {},
        'batch_channel_states': {name: 'eligible' for name in species},
        'batch_channel_refusal_codes': {},
        'net_driving_force_by_species': {},
        'notices': [],
    }
    if publication_case == 'single-evaluation':
        initial_prices = {name: initial_equilibrium_pressures[name] for name in species}
    if catalog_admitted:
        overlay['selected_pressure_source_by_species'] = {
            'Na': 'vapour_batch_catalog_continuation'
        }
        overlay['catalog_continuation_flux_species'] = ['Na']
    for name in dropped:
        assert name in initial_equilibrium_pressures
        overlay['batch_channel_states'][name] = 'upper_bound'
    monkeypatch.setattr(
        sim, '_resolve_evaporation_vapour_batch',
        lambda *_args, **_kwargs: batch,
    )
    monkeypatch.setattr(
        evaporation, 'flux_pressures_from_batch',
        lambda *_args, **_kwargs: (dict(initial_prices), copy.deepcopy(overlay)),
    )
    monkeypatch.setattr(
        evaporation, 'compare_live_shadow_to_batch_flux',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        evaporation, '_current_vapour_batch_hour_availability',
        lambda *_args: None,
    )
    monkeypatch.setattr(
        EvaporationMixin, '_classify_hour_vapour_availability',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim, '_langmuir_melt_redox_capacity_mol_per_ln_fO2',
        lambda **_kwargs: None,
    )
    provider_results = []
    provider_calls = []
    provider_prices = (
        {'Fe': 1200.0, 'SiO': 300.0, 'Na': 400.0},
        (
            {'SiO': 350.0, 'Na': 450.0}
            if publication_case == 'mixed-cap-zero-proof'
            else {'SiO': 350.0}
        ),
        {'Fe': 10.0, 'SiO': 20.0, 'Na': 30.0},
        {'Fe': 15.0, 'SiO': 25.0, 'Na': 35.0},
    )
    partial_final_pressures = {'SiO': 20.0}

    def fresh_provider(**kwargs):
        response_index = len(provider_calls)
        provider_calls.append(dict(kwargs))
        if response_index == 2 and publication_case == 'mixed-unavailable':
            raise evaporation.ProviderUnavailableError(
                'final publication provider unavailable'
            )
        if response_index == 2 and publication_case == 'mixed-missing-map':
            result = SimpleNamespace(
                status='ok',
                diagnostic={
                    'status': 'ok',
                    'pO2_bar': 0.050,
                },
            )
            provider_results.append(result)
            return result, 0.050
        if (
            response_index == 2
            and publication_case in {
                'mixed-partial-ok',
                'mixed-partial-stale-map',
                'mixed-out-of-domain',
            }
        ):
            prices = partial_final_pressures
        elif response_index >= 3:
            prices = provider_prices[3]
        elif publication_case in {'catalog-continuation', 'catalog-refused'}:
            prices = {'Fe': 1200.0, 'SiO': 300.0}
        elif response_index == 0 and dropped:
            prices = {
                name: value for name, value in provider_prices[0].items()
                if name not in dropped
            }
        else:
            prices = provider_prices[len(provider_results)]
        final_pO2_bar = (
            0.050
            if response_index == 2
            and publication_case == 'mixed-publication-different-operand'
            else 0.025
        )
        source = (
            'final-provider' if response_index == 2 else 'fresh-provider'
        )
        diagnostic = {
            'status': (
                'out_of_domain'
                if (
                    response_index == 0
                    and publication_case in {
                        'single-evaluation-out-of-domain',
                        'single-evaluation-out-of-domain-partial',
                    }
                )
                or (
                    response_index == 2
                    and publication_case in {
                        'mixed-out-of-domain',
                        'mixed-out-of-domain-complete',
                    }
                )
                else 'ok'
            ),
            'vapor_pressures_Pa': dict(prices),
            'vapor_pressures_source': {
                name: source for name in prices
            },
            'vapor_pressure_numerator_provenance': {},
            'source_reaction_fO2_bar': 0.001,
            'pO2_bar': final_pO2_bar,
        }
        if publication_case == 'catalog-refused':
            diagnostic['provider_outcomes_by_species'] = {'Na': {'status': 'refused'}}
        if diagnostic['status'] == 'out_of_domain':
            diagnostic['flags'] = {'calibration': 'extrapolated'}
        result = SimpleNamespace(
            status=diagnostic['status'], diagnostic=diagnostic
        )
        provider_results.append(result)
        return result, final_pO2_bar

    monkeypatch.setattr(
        sim, '_dispatch_vapor_pressure_kernel_at_current_state', fresh_provider
    )

    def close_surface(_sim, publication, **_kwargs):
        return LangmuirSurfaceOxygen(
            pressures_Pa=dict(publication),
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin, '_closed_langmuir_pressures_for_partials', close_surface
    )
    classify_calls = 0

    def classify_channels(_sim, flux_overlay, _surface, *, final_pressures, **_kwargs):
        nonlocal classify_calls
        classify_calls += 1
        if classify_calls == 1 and publication_case not in {
            'catalog-continuation',
            'catalog-refused',
            'single-evaluation',
            'single-evaluation-out-of-domain',
            'single-evaluation-out-of-domain-partial',
            'single-evaluation-drops-na',
        }:
            if publication_case == 'mixed-cap-zero-proof':
                flux_overlay['batch_channel_states']['Fe'] = 'zero_by_physics'
                flux_overlay['net_driving_force_by_species']['Fe'] = {
                    'capped_equilibrium_pressure_Pa': 100.0,
                    'headspace_partial_pressure_Pa': 200.0,
                    'bulk_backpressure_Pa': 200.0,
                    'driving_force_Pa': -100.0,
                    'driving_force_sign': 'non_positive',
                }
            else:
                flux_overlay['batch_channel_states']['Fe'] = 'refusal'
                flux_overlay['batch_channel_refusal_codes']['Fe'] = (
                    'first_pass_removed_for_test'
                )
        return dict(final_pressures), {}, None, None

    monkeypatch.setattr(
        EvaporationMixin, '_classify_langmuir_trial_channels', classify_channels
    )
    resolution_kwargs = (
        {}
        if publication_case == 'single-evaluation'
        else {'cap_proven_zero_proofs': {'Fe': {'proof': 'reopen'}}}
    )
    pressures, report, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=1873.15,
        **resolution_kwargs,
    )

    notices = [
        notice for notice in report['notices']
        if notice.get('kind') == 'vapour_closure_prices_unpublished'
    ]
    if publication_case == 'catalog-continuation':
        assert len(provider_calls) == 1
        assert report['catalog_continuation_flux_species'] == ['Na']
        assert equilibrium.vapor_pressures_source == {
            'Fe': 'fresh-provider', 'SiO': 'fresh-provider'
        }
        assert pressures['Na'] == 300.0
        assert equilibrium.vapor_pressures_Pa == {'Fe': 1200.0, 'SiO': 300.0}
        assert not notices
        return

    if publication_case == 'catalog-refused':
        assert 'Na' not in pressures
        assert report['catalog_continuation_flux_species'] == []
        assert 'Na' not in report['selected_pressure_source_by_species']
        return

    if publication_case == 'catalog-replaced':
        assert pressures['Na'] == 400.0
        assert report['catalog_continuation_flux_species'] == []
        assert report['selected_pressure_source_by_species']['Na'] == 'fresh-provider'

    if publication_case == 'single-evaluation':
        assert not notices
        # The initial batch is the single closure evaluation: zero fresh
        # dispatches are independently expected, including no final publish.
        assert len(provider_calls) == 0
        assert equilibrium.vapor_pressures_Pa == initial_equilibrium_pressures
        assert equilibrium.vapor_pressures_source == initial_equilibrium_sources
        assert (
            sim._last_vapor_pressure_diagnostic
            == initial_equilibrium_diagnostic
        )
        return

    if publication_case == 'single-evaluation-out-of-domain':
        assert not notices
        expected_prices = provider_prices[0]
        expected_sources = {
            name: 'fresh-provider' for name in expected_prices
        }
        assert len(provider_calls) == 1
        assert equilibrium.vapor_pressures_Pa == expected_prices
        assert equilibrium.vapor_pressures_source == expected_sources
        assert sim._last_vapor_pressure_diagnostic['status'] == 'out_of_domain'
        assert sim._last_vapor_pressure_diagnostic['flags'] == {
            'calibration': 'extrapolated'
        }
        assert sim._last_vapor_pressure_diagnostic['vapor_pressures_Pa'] == (
            expected_prices
        )
        assert sim._evaluated_transport_pO2_bar == pytest.approx(0.025)
        return

    if dropped:
        assert provider_calls == [{}]
        assert pressures['Fe'] == 1200.0
        assert len(notices) == 1
        assert notices[0]['prices_by_species'] == {
            name: {'closure_Pa': price, 'published_Pa': initial_equilibrium_pressures[name]}
            for name, price in provider_prices[0].items() if name not in dropped
        }
        assert notices[0]['published_pO2_bar'] == pytest.approx(0.001)
        assert notices[0]['closure_pO2_bar'] == pytest.approx(0.025)
        assert equilibrium.vapor_pressures_Pa == initial_equilibrium_pressures
        assert equilibrium.vapor_pressures_source == initial_equilibrium_sources
        assert (
            sim._last_vapor_pressure_diagnostic
            == initial_equilibrium_diagnostic
        )
        assert sim._last_vapor_pressure_diagnostic['vapor_pressures_Pa'] == (
            equilibrium.vapor_pressures_Pa
        )
        assert sim._last_vapor_pressure_diagnostic['vapor_pressures_source'] == (
            equilibrium.vapor_pressures_source
        )
        assert sim._evaluated_transport_pO2_bar == pytest.approx(0.001)
        return

    # Closure uses both evaluations, so it asks for one coherent final
    # publication after the two closure evaluations have completed. In the
    # cap-zero case, both active peers use evaluation 2 while Fe's accepted
    # zero proof still depends on evaluation 1.
    assert len(provider_calls) == 3
    assert provider_calls[2]['observation_pO2_bar'] == pytest.approx(0.025)
    expected_second_pressures = (
        {'SiO': 350.0, 'Na': 450.0}
        if publication_case == 'mixed-cap-zero-proof'
        else {'SiO': 350.0}
    )
    assert provider_results[1].diagnostic['vapor_pressures_Pa'] == (
        expected_second_pressures
    )
    if publication_case in {
        'mixed-unavailable',
        'mixed-missing-map',
        'mixed-partial-ok',
        'mixed-partial-stale-map',
        'mixed-out-of-domain',
    }:
        assert len(provider_results) == (
            2 if publication_case == 'mixed-unavailable' else 3
        )
        assert equilibrium.vapor_pressures_Pa == initial_equilibrium_pressures
        assert equilibrium.vapor_pressures_source == initial_equilibrium_sources
        assert (
            sim._last_vapor_pressure_diagnostic
            == initial_equilibrium_diagnostic
        )
        assert sim._evaluated_transport_pO2_recorded is True
        expected_unpublished_stamp = (
            0.001
            if publication_case == 'mixed-partial-stale-map'
            else 0.025
        )
        assert sim._evaluated_transport_pO2_bar == pytest.approx(
            expected_unpublished_stamp
        )
        if publication_case == 'mixed-missing-map':
            assert 'vapor_pressures_Pa' not in provider_results[2].diagnostic
            assert not hasattr(provider_results[2], 'vapor_pressures_Pa')
        if publication_case == 'mixed-partial-ok':
            assert provider_results[2].diagnostic['vapor_pressures_Pa'] == {
                'SiO': 20.0
            }
        if publication_case == 'mixed-out-of-domain':
            assert provider_results[2].diagnostic['status'] == 'out_of_domain'
            assert provider_results[2].diagnostic['flags'] == {
                'calibration': 'extrapolated'
            }
            assert provider_results[2].diagnostic['vapor_pressures_Pa'] == (
                partial_final_pressures
            )
        if publication_case == 'mixed-partial-stale-map':
            assert 'pO2_bar' not in initial_equilibrium_diagnostic
            assert sim._last_vapor_pressure_diagnostic == (
                initial_equilibrium_diagnostic
            )
            assert sim._evaluated_transport_pO2_bar == pytest.approx(0.001)

            # The old map cannot be reused for the live 0.025 bar operand.
            sim._resolve_evaporation_batch_flux_state(
                equilibrium,
                temperature_K=1873.15,
                **resolution_kwargs,
            )
            assert len(provider_calls) > 3
            assert provider_results[3].diagnostic['pO2_bar'] == pytest.approx(
                0.025
            )
        return

    expected_final_pressures = {'Fe': 10.0, 'SiO': 20.0, 'Na': 30.0}
    expected_final_sources = {
        'Fe': 'final-provider',
        'SiO': 'final-provider',
        'Na': 'final-provider',
    }
    assert len(provider_results) == 3
    assert provider_results[1].diagnostic['vapor_pressures_Pa'] == (
        expected_second_pressures
    )
    assert provider_results[2].diagnostic['vapor_pressures_Pa'] == (
        expected_final_pressures
    )
    assert equilibrium.vapor_pressures_Pa == expected_final_pressures
    assert equilibrium.vapor_pressures_source == expected_final_sources
    assert sim._last_vapor_pressure_diagnostic['vapor_pressures_Pa'] == {
        'Fe': 10.0,
        'SiO': 20.0,
        'Na': 30.0,
    }
    assert sim._last_vapor_pressure_diagnostic['vapor_pressures_source'] == (
        expected_final_sources
    )
    assert sim._evaluated_transport_pO2_recorded is True
    expected_publication_operand = (
        0.050
        if publication_case == 'mixed-publication-different-operand'
        else 0.025
    )
    assert sim._evaluated_transport_pO2_bar == pytest.approx(
        expected_publication_operand
    )
    assert len(notices) == 1
    assert notices[0]['published_pO2_bar'] == expected_publication_operand
    assert notices[0]['closure_pO2_bar'] == 0.025
    assert notices[0]['prices_by_species'] == {
        'SiO': {'closure_Pa': 350.0, 'published_Pa': 20.0},
        'Na': {
            'closure_Pa': 450.0 if publication_case == 'mixed-cap-zero-proof' else 400.0,
            'published_Pa': 30.0,
        },
    }
    if publication_case == 'mixed-publication-different-operand':
        from simulator.evaporation import attach_evaluated_transport_pO2

        flux = SimpleNamespace()
        attach_evaluated_transport_pO2(flux, sim)
        assert flux.evaluated_transport_pO2 == {
            'pressure_bar': 0.025,
            'evidence': 'vapour_evaluation',
        }
    if publication_case == 'mixed-out-of-domain-complete':
        assert sim._last_vapor_pressure_diagnostic['status'] == 'out_of_domain'
        assert sim._last_vapor_pressure_diagnostic['flags'] == {
            'calibration': 'extrapolated'
        }


# Independently expected pass-0 dispatch counts are 0/0/1/1 for the four
# d-401 states below: no stamp, matching stamp, changed live operand, absence.
@pytest.mark.parametrize(
    ('recorded', 'stamp_bar', 'live_bar', 'expected_dispatches'),
    [
        (False, None, 0.001, 0),
        (True, 0.001, 0.001, 0),
        (True, 0.001, 0.025, 1),
        (True, None, 0.001, 1),
    ],
    ids=('never-recorded', 'known-equal', 'known-different', 'recorded-absence'),
)
def test_batch_resolver_pass_zero_dispatches_by_recorded_operand(
    monkeypatch, recorded, stamp_bar, live_bar, expected_dispatches
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen
    import simulator.evaporation as evaporation

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    sim._last_vapor_pressure_diagnostic.pop('pO2_bar', None)
    sim._evaluated_transport_pO2_recorded = recorded
    sim._evaluated_transport_pO2_bar = stamp_bar
    if recorded and stamp_bar is None:
        # The diagnostic still has a price operand, but d-401 recorded this
        # cache replay as absent; the absent stamp must force redispatch.
        sim._last_vapor_pressure_diagnostic['pO2_bar'] = live_bar
    monkeypatch.setattr(
        sim, '_vapor_pressure_dispatch_pO2_bar', lambda: live_bar
    )

    batch = SimpleNamespace(
        requested_species_ids=frozenset({'Fe'}),
        channels_by_species={},
    )
    prices = {'Fe': 1000.0}
    overlay = {
        'selected_runtime_pa_by_species': {},
        'batch_channel_states': {'Fe': 'eligible'},
        'batch_channel_refusal_codes': {},
        'net_driving_force_by_species': {},
        'notices': [],
    }
    provenance = {
        'Fe': {
            'pressure_rail': 'condensed_raoult_psat',
            'pO2_bar': 0.001,
            'activity_factor': 1.0,
            'raw_metal_activity_root': 1.0,
            'P_reference_Antoine_Pa': 1000.0,
        },
    }
    monkeypatch.setattr(
        sim, '_resolve_evaporation_vapour_batch',
        lambda *_args, **_kwargs: batch,
    )
    monkeypatch.setattr(
        evaporation, 'flux_pressures_from_batch',
        lambda *_args, **_kwargs: (dict(prices), copy.deepcopy(overlay)),
    )
    monkeypatch.setattr(
        evaporation, 'compare_live_shadow_to_batch_flux',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        EvaporationMixin, '_classify_hour_vapour_availability',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim, '_langmuir_melt_redox_capacity_mol_per_ln_fO2',
        lambda **_kwargs: None,
    )
    dispatches = []

    def fresh_provider(**kwargs):
        dispatches.append(dict(kwargs))
        fresh_prices = (
            {}
            if recorded and stamp_bar is None
            else dict(prices)
        )
        diagnostic = {
            'status': 'ok',
            'vapor_pressures_Pa': fresh_prices,
            'vapor_pressure_numerator_provenance': copy.deepcopy(provenance),
            'source_reaction_fO2_bar': 0.001,
            'pO2_bar': live_bar,
        }
        return SimpleNamespace(status='ok', diagnostic=diagnostic), live_bar

    monkeypatch.setattr(
        sim, '_dispatch_vapor_pressure_kernel_at_current_state', fresh_provider
    )

    def close_surface(_sim, publication, **_kwargs):
        return LangmuirSurfaceOxygen(
            pressures_Pa=dict(publication),
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin, '_closed_langmuir_pressures_for_partials', close_surface
    )
    resolved_pressures, resolved_overlay, *_ = (
        sim._resolve_evaporation_batch_flux_state(
            equilibrium,
            temperature_K=1873.15,
            overhead_partials_Pa={'Fe': 0.0},
        )
    )

    assert len(dispatches) == expected_dispatches
    if recorded and stamp_bar is None:
        assert resolved_pressures == {}
        assert resolved_overlay['batch_channel_refusal_codes']['Fe'] == (
            'provider_omitted_requested_species'
        )


def test_batch_resolver_revalidates_all_cap_zero_without_positive_peer(
    monkeypatch,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    batch = SimpleNamespace(
        requested_species_ids=frozenset({'Fe'}),
        channels_by_species={},
    )
    overlay = {
        'selected_runtime_pa_by_species': {},
        'batch_pa_by_species': {'Fe': 0.0},
        'batch_channel_states': {'Fe': 'zero_by_physics'},
        'net_driving_force_by_species': {
            'Fe': {
                'driving_force_Pa': -1.0,
                'driving_force_sign': 'non_positive',
            },
        },
        'notices': [],
    }
    monkeypatch.setattr(
        sim,
        '_resolve_evaporation_vapour_batch',
        lambda *_args, **_kwargs: batch,
    )
    monkeypatch.setattr(
        'simulator.evaporation.flux_pressures_from_batch',
        lambda *_args, **_kwargs: ({}, copy.deepcopy(overlay)),
    )
    monkeypatch.setattr(
        'simulator.evaporation.compare_live_shadow_to_batch_flux',
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_classify_hour_vapour_availability',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        sim,
        '_langmuir_melt_redox_capacity_mol_per_ln_fO2',
        lambda **_kwargs: None,
    )
    fresh_required_at_dispatch = []

    def fresh_provider(**_kwargs):
        fresh_required_at_dispatch.append(
            sim._last_vapour_carrier_snapshots['Fe'].fresh_required
        )
        return (
            SimpleNamespace(
                status='ok',
                diagnostic={
                    'status': 'ok',
                    'vapor_pressures_Pa': {},
                },
            ),
            1.0e-6,
        )

    monkeypatch.setattr(
        sim,
        '_dispatch_vapor_pressure_kernel_at_current_state',
        fresh_provider,
    )
    monkeypatch.setattr(sim, '_vapor_pressure_dispatch_pO2_bar', None)
    surface = SimpleNamespace(
        pressures_Pa={},
        applied=False,
        surface_pO2_bar=None,
        refused_species={},
        refusal_codes_by_species={},
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_closed_langmuir_pressures_for_partials',
        lambda *_args, **_kwargs: surface,
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_record_langmuir_refusal_notices',
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_vapour_batch_resolution_outcome',
        lambda *_args, **_kwargs: SimpleNamespace(
            refusal=None,
            reason='typed_non_debit',
            evidence={},
        ),
    )

    pressures, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        overhead_partials_Pa={'Fe': 100.0},
    )

    # An all-cap-zero batch still requests a fresh price for its stale proof.
    # The provider's empty result then remains empty; the prior zero is not
    # republished as though the new evaluation had confirmed it.
    assert pressures == {}
    assert fresh_required_at_dispatch == [True]


@pytest.mark.parametrize(
    ("current_cap_pa", "hkl_upper_bound"),
    [(800.0, False), (1000.0, True)],
)
def test_capacity_terminal_resolution_rejects_zero_proof_after_transport_change(
    current_cap_pa,
    hkl_upper_bound,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim._get_equilibrium()
    _install_b1318_cap_zero_input(sim, "Fe")
    sim.setpoints.setdefault("chemistry_kernel", {})[
        "evaporation_series_resistance"
    ] = {"gas_resistance_enabled": True}
    if hkl_upper_bound:
        sim.vapor_pressures["metals"]["Fe"]["gas_transport_model"] = (
            "hkl_kinetic_upper_bound_no_chapman_enskog"
        )
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]["P_reference_Antoine_Pa"] = 1000.0
    iteration_diagnostic = dict(sim._last_vapor_pressure_diagnostic)
    iteration_provenance = dict(
        iteration_diagnostic["vapor_pressure_numerator_provenance"]
    )
    iteration_provenance["Fe"] = dict(iteration_provenance["Fe"])
    iteration_diagnostic["vapor_pressure_numerator_provenance"] = (
        iteration_provenance
    )
    iteration_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]["P_reference_Antoine_Pa"] = current_cap_pa
    overlay = {
        "selected_runtime_pa_by_species": {"Fe": 1000.0},
        "batch_channel_states": {"Fe": "zero_by_physics"},
        "net_driving_force_by_species": {
            "Fe": {
                "capped_equilibrium_pressure_Pa": 1000.0,
                "headspace_partial_pressure_Pa": 1500.0,
                "bulk_backpressure_Pa": 1500.0,
                "driving_force_Pa": -500.0,
                "driving_force_sign": "non_positive",
            },
        },
        "notices": [],
    }

    outcome = EvaporationMixin._vapour_batch_resolution_outcome(
        sim,
        {},
        overlay,
        flux_pressures={},
        provider_diagnostic={"status": "ok"},
        provider_status="ok",
        resolved_provider_species=(),
        include_unresolved_notices=True,
        requested_species_ids={"Fe"},
        liquid_fraction=1.0,
        capacity_solve=True,
        headspace_partials_Pa={"Fe": 1500.0},
        vapor_pressure_diagnostic=iteration_diagnostic,
    )

    assert outcome.resolved_zero_species == frozenset()
    assert isinstance(outcome.refusal, EvaporationFluxRefusal)
    assert outcome.refusal.reason == "vapour_batch_no_debiting_pressure_outcome"


def test_invalid_cap_zero_with_missing_pressure_is_species_local_refusal(
    monkeypatch,
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _install_b1318_cap_zero_input(sim, ("Fe", "SiO"))
    sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]["P_reference_Antoine_Pa"] = 1000.0
    overhead_partials = {"Fe": 2000.0, "SiO": 0.0}
    monkeypatch.setattr(
        sim, "_dispatch_vapor_pressure_kernel_at_current_state", None
    )
    monkeypatch.setattr(
        EvaporationMixin,
        '_closed_langmuir_pressures_for_partials',
        lambda _host, publication, **_kwargs: LangmuirSurfaceOxygen(
            pressures_Pa=dict(publication),
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        ),
    )
    proof = {
        "capped_equilibrium_pressure_Pa": 1000.0,
        "headspace_partial_pressure_Pa": 1500.0,
        "bulk_backpressure_Pa": 1500.0,
        "driving_force_Pa": -500.0,
        "driving_force_sign": "non_positive",
    }

    pressures, overlay, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=1873.15,
        overhead_partials_Pa=overhead_partials,
        capacity_solve=True,
        cap_proven_zero_proofs={"Fe": proof},
    )
    assert "SiO" in pressures
    assert pressures["SiO"] > 0.0
    assert overlay["batch_channel_states"]["Fe"] == "refusal"
    assert overlay["batch_channel_refusal_codes"]["Fe"] == (
        "vapor_pressure_provider_unavailable"
    )
    assert any(
        notice.get("species") == "Fe"
        and notice.get("reason") == "vapor_pressure_provider_unavailable"
        for notice in overlay["notices"]
    )


@pytest.mark.parametrize(
    "candidate_kind",
    ["catalog_continuation", "ordinary", "ordinary_refusal"],
    ids=["catalog-continuation", "ordinary-candidate", "ordinary-refusal"],
)
def test_active_set_keeps_peer_snapshot_when_partial_redispatch_omits_species(
    candidate_kind,
    monkeypatch,
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen
    import simulator.evaporation as evaporation

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    temperature_K = 1873.15
    source = evaporation._pre_rg_effective_pressure_source(
        sim.vapor_pressures,
        equilibrium,
        unresolved_species={},
    )
    batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=temperature_K,
        effective_pressure_source=source,
    )
    diagnostic_provenance = sim._last_vapor_pressure_diagnostic[
        'vapor_pressure_numerator_provenance'
    ]
    species = next(
        species_id
        for species_id in sorted(batch.flux_active_species_ids)
        if isinstance(batch.channels_by_species[species_id].pressure, PressureValue)
        and isinstance(batch.channels_by_species[species_id].flux, FluxEligible)
        and isinstance(diagnostic_provenance.get(species_id), Mapping)
    )
    peer_species = next(
        species_id
        for species_id in sorted(batch.flux_active_species_ids)
        if species_id != species
        and isinstance(
            batch.channels_by_species[species_id].pressure, PressureValue
        )
        and isinstance(batch.channels_by_species[species_id].flux, FluxEligible)
        and isinstance(diagnostic_provenance.get(species_id), Mapping)
    )
    sim._last_vapor_pressure_diagnostic['source_reaction_fO2_bar'] = 1.0e-9
    sim._last_vapor_pressure_diagnostic['pO2_bar'] = 1.0e-8
    evaporation.remember_evaluated_transport_pO2(sim, 1.0e-8)
    # A different live operand forces redispatch for the explicit trial.
    sim._vapor_pressure_dispatch_pO2_bar = lambda: 2.0e-7
    answer = batch.channels_by_species[species]
    peer_answer = batch.channels_by_species[peer_species]
    batch_provenance = copy.deepcopy(diagnostic_provenance[species])
    peer_batch_provenance = copy.deepcopy(
        diagnostic_provenance[peer_species]
    )
    assert isinstance(batch_provenance, Mapping)
    assert isinstance(peer_batch_provenance, Mapping)
    candidate_is_continuation = candidate_kind == "catalog_continuation"
    candidate_answer = (
        replace(answer, extra={**dict(answer.extra), "out_of_range": True})
        if candidate_is_continuation
        else answer
    )
    flagged_batch = VapourBatch(
        requested_species_ids=frozenset({species, peer_species}),
        channels_by_species={
            species: candidate_answer,
            peer_species: peer_answer,
        },
        flux_active_species_ids=frozenset({species, peer_species}),
    )
    batch_pressure = float(answer.pressure.pa)
    peer_batch_pressure = float(peer_answer.pressure.pa)
    fresh_candidate_pressure = batch_pressure * 1.25
    fresh_candidate_provenance = {
        **dict(batch_provenance),
        'probe_fresh_marker': 'candidate-current-evaluation',
    }
    sim._resolve_evaporation_vapour_batch = lambda *_args, **_kwargs: flagged_batch
    monkeypatch.setattr(
        evaporation,
        "_pre_rg_effective_pressure_source",
        lambda *_args, **_kwargs: EffectivePressureSource(
            "initial_peer_prices",
            {peer_species: peer_batch_pressure}
            if candidate_is_continuation
            else {species: batch_pressure, peer_species: peer_batch_pressure},
        ),
    )

    peer_fresh_provenance = {
        **dict(peer_batch_provenance),
        'probe_fresh_marker': 'peer-current-evaluation',
    }

    if candidate_is_continuation:
        fresh_pressures = {peer_species: peer_batch_pressure}
        fresh_provenance = {
            species: {
                **batch_provenance,
                'probe_fresh_marker': 'must-not-pair-with-retained-price',
            },
            peer_species: peer_fresh_provenance,
        }
        omitted_species = species
    else:
        fresh_pressures = {species: fresh_candidate_pressure}
        fresh_provenance = {species: fresh_candidate_provenance}
        omitted_species = peer_species

    outcomes = {}
    if candidate_kind == "ordinary_refusal":
        outcomes[peer_species] = {
            "kind": "species_local_refusal",
            "status": "refused",
            "reason": "missing_evidence",
        }
    dispatch_operands = []

    def omit_fresh_species(**_kwargs):
        dispatch_operands.append(_kwargs["observation_pO2_bar"])
        return SimpleNamespace(
            status="ok",
            diagnostic={
                "status": "ok",
                "vapor_pressures_Pa": fresh_pressures,
                "provider_outcomes_by_species": outcomes,
                "vapor_pressure_numerator_provenance": fresh_provenance,
                "source_reaction_fO2_bar": 1.0e-7,
                "pO2_bar": 1.0e-8,
            },
            vapor_pressures_Pa={},
        ), None

    monkeypatch.setattr(
        sim,
        "_dispatch_vapor_pressure_kernel_at_current_state",
        omit_fresh_species,
    )

    closure_inputs = []

    def closed_catalog_pressure(_host, publication, **kwargs):
        closure_inputs.append((
            dict(publication),
            {
                'provenance': copy.deepcopy(
                    kwargs.get('provenance_by_species')
                ),
                'source_fO2': dict(
                    kwargs.get('source_reaction_fO2_bar_by_species') or {}
                ),
                'transport_pO2': dict(
                    kwargs.get('transport_pO2_bar_by_species') or {}
                ),
            },
        ))
        return LangmuirSurfaceOxygen(
            pressures_Pa=dict(publication),
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        closed_catalog_pressure,
    )
    pressures, overlay, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=temperature_K,
        overhead_partials_Pa={"O2": 1.0e-3},
    )

    assert dispatch_operands == [1.0e-8] * (1 if candidate_is_continuation else 2)
    assert overlay["catalog_continuation_flux_species"] == (
        [species] if candidate_is_continuation else []
    )
    if candidate_kind == "ordinary_refusal":
        assert pressures == {species: fresh_candidate_pressure}
        assert overlay["batch_channel_states"][peer_species] == "refusal"
        assert overlay["batch_channel_refusal_codes"][peer_species] == "missing_evidence"
        assert [prices for prices, _ in closure_inputs] == [pressures]
        return
    assert pressures == (
        {
            species: batch_pressure,
            peer_species: peer_batch_pressure,
        }
        if candidate_is_continuation
        else {
            species: fresh_candidate_pressure,
            peer_species: peer_batch_pressure,
        }
    )
    assert overlay["batch_channel_states"][species] == "eligible"
    assert overlay["batch_channel_states"][peer_species] == "eligible"
    assert omitted_species not in overlay.get("batch_channel_refusal_codes", {})
    assert len(closure_inputs) == 1
    publication, snapshot_fields = closure_inputs[0]
    assert publication == pressures
    if candidate_is_continuation:
        assert snapshot_fields['provenance'][species] == batch_provenance
        assert snapshot_fields['provenance'][peer_species] == peer_fresh_provenance
        assert snapshot_fields['source_fO2'] == {
            species: 1.0e-9,
            peer_species: 1.0e-7,
        }
        assert snapshot_fields['transport_pO2'] == {
            species: 1.0e-8,
            peer_species: 1.0e-8,
        }
    else:
        assert snapshot_fields['provenance'][species] == fresh_candidate_provenance
        assert snapshot_fields['provenance'][peer_species] == peer_batch_provenance
        assert snapshot_fields['source_fO2'] == {
            species: 1.0e-7,
            peer_species: 1.0e-9,
        }
        assert snapshot_fields['transport_pO2'] == {
            species: 1.0e-8,
            peer_species: 1.0e-8,
        }
    assert not any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == omitted_species
        for notice in overlay.get("notices", ())
    )


@pytest.mark.parametrize(
    ("current_cap_pa", "hkl_upper_bound", "expected_state", "expected_drive"),
    [
        (1000.0, True, "eligible", 1000.0),
        (800.0, False, "zero_by_physics", -700.0),
    ],
)
def test_cap_zero_candidate_is_reproved_for_live_mode_and_cap(
    current_cap_pa,
    hkl_upper_bound,
    expected_state,
    expected_drive,
    monkeypatch,
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    _install_b1318_cap_zero_input(sim, "Fe")
    sim.setpoints.setdefault("chemistry_kernel", {})[
        "evaporation_series_resistance"
    ] = {"gas_resistance_enabled": True}
    if hkl_upper_bound:
        sim.vapor_pressures["metals"]["Fe"]["gas_transport_model"] = (
            "hkl_kinetic_upper_bound_no_chapman_enskog"
        )
    else:
        sim.vapor_pressures["metals"]["Fe"].pop("gas_transport_model", None)
    provenance = sim._last_vapor_pressure_diagnostic[
        "vapor_pressure_numerator_provenance"
    ]["Fe"]
    provenance["P_reference_Antoine_Pa"] = current_cap_pa
    provenance["activity_factor"] = 1.0
    provenance["raw_metal_activity_root"] = 1.0
    partials = {"Fe": 1500.0}
    candidate = {
        "capped_equilibrium_pressure_Pa": 1000.0,
        "headspace_partial_pressure_Pa": 1500.0,
        "bulk_backpressure_Pa": 1500.0,
        "driving_force_Pa": -500.0,
        "driving_force_sign": "non_positive",
    }
    real_dispatch = sim._dispatch_vapor_pressure_kernel_at_current_state

    def dispatch_current_cap(**kwargs):
        result, transport_o2 = real_dispatch(**kwargs)
        diagnostic = dict(result.diagnostic or {})
        prices = dict(diagnostic.get("vapor_pressures_Pa", {}) or {})
        prices["Fe"] = 1000.0
        diagnostic["vapor_pressures_Pa"] = prices
        provenance = dict(
            diagnostic.get("vapor_pressure_numerator_provenance", {}) or {}
        )
        provenance["Fe"] = dict(
            sim._last_vapor_pressure_diagnostic[
                "vapor_pressure_numerator_provenance"
            ]["Fe"]
        )
        provenance["Fe"]["P_reference_Antoine_Pa"] = current_cap_pa
        provenance["Fe"]["activity_factor"] = 1.0
        provenance["Fe"]["raw_metal_activity_root"] = 1.0
        diagnostic["vapor_pressure_numerator_provenance"] = provenance
        return SimpleNamespace(
            status=getattr(result, "status", "ok"),
            diagnostic=diagnostic,
            vapor_pressures_Pa=prices,
        ), transport_o2

    sim._dispatch_vapor_pressure_kernel_at_current_state = dispatch_current_cap

    def close_at_trial(host, publication, **_kwargs):
        closed = dict(publication)
        if expected_state == "zero_by_physics":
            # Exercise the shared proof operands when publication is exactly
            # zero but the provider snapshot still carries its positive price.
            closed["Fe"] = 0.0
        return LangmuirSurfaceOxygen(
            pressures_Pa=closed,
            applied=False,
            surface_pO2_bar=None,
            relative_residual=None,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        close_at_trial,
    )
    pressures, overlay, *_ = sim._resolve_evaporation_batch_flux_state(
        equilibrium,
        temperature_K=1873.15,
        overhead_partials_Pa=partials,
        cap_proven_zero_proofs={"Fe": candidate},
    )

    assert overlay["batch_channel_states"]["Fe"] == expected_state
    if expected_state == "eligible":
        assert pressures["Fe"] == 1000.0
        assert "Fe" not in overlay.get("net_driving_force_by_species", {})
    else:
        proof = overlay["net_driving_force_by_species"]["Fe"]
        assert proof["capped_equilibrium_pressure_Pa"] == current_cap_pa
        assert proof["headspace_partial_pressure_Pa"] == 1500.0
        assert proof["driving_force_Pa"] == expected_drive
        assert "Fe" not in pressures


def test_vapor_pressure_redispatch_keeps_missing_intrinsic_fo2_absent():
    sim = _real_capacity_sim()
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = None
    sim.melt.melt_fO2_log = None
    sim.melt.fO2_log = -9.0
    sim._vapor_pressure_dispatch_pO2_bar = lambda: 1.0e-8
    sim.liquid_feo_domain_at = lambda _temperature_K: None
    dispatched = {}

    def capture_dispatch(intent, **kwargs):
        dispatched['intent'] = intent
        dispatched.update(kwargs)
        return SimpleNamespace(diagnostic={}), None

    sim._dispatch_only = capture_dispatch
    sim._dispatch_vapor_pressure_kernel_at_current_state(
        result=SimpleNamespace(fO2_log=-9.0),
        include_diagnostic_shadows=False,
        observation_pO2_bar=0.012,
    )

    assert dispatched['control_inputs']['intrinsic_fO2_log'] is None
    assert dispatched['control_inputs']['pO2_admission'] == 'observation'
    assert dispatched['control_inputs']['pO2_bar'] == pytest.approx(0.012)
    assert 'fO2_log' not in dispatched


@pytest.mark.parametrize(
    ("liquidus_status", "temperature_C", "expected_liquid", "notice_type"),
    [
        # d-503 item 3: this fixture has 44.5 wt% SiO2, so the in-band
        # Kress91 floor fallback outranks d-498 even at 1947 C.
        (
            "unavailable",
            1947.0,
            True,
            "kress91_floor_liquidus_presumption",
        ),
        (
            "not_converged",
            1799.0,
            True,
            "kress91_floor_liquidus_presumption",
        ),
    ],
)
def test_typed_liquidus_failures_enter_fe_redox_no_authority_ladder(
    liquidus_status,
    temperature_C,
    expected_liquid,
    notice_type,
):
    from simulator.core import _MeltRedoxLiquidusFloorFallback

    sim = _real_capacity_sim()
    sim.melt.temperature_C = temperature_C
    fallback = _MeltRedoxLiquidusFloorFallback(
        source="none:liquidus_provider_failure",
        reason="typed provider failure",
        liquidus_status=liquidus_status,
    )
    sim._resolved_melt_redox_gate_authority = lambda _authority: fallback

    selected, is_liquid = sim._resolve_fe_redox_respeciation_authority(
        temperature_C + 273.15,
        gate_authority=fallback,
    )

    assert selected is fallback
    assert is_liquid is expected_liquid
    notice = sim._last_melt_regime_diagnostic["liquidus_authority_notice"]
    assert notice["type"] == notice_type
    if notice_type == "presumed_melt_above_ferric_oxide_melting":
        assert notice["rejected_candidates"][0]["status"] == liquidus_status
    else:
        assert notice["authority"] == "fallback"
        assert notice["presumption"].startswith(
            "calibration floor used as a liquidus presumption"
        )


def test_b1318_joint_closure_prices_capacity_picard_and_live_requests(
    monkeypatch,
):
    """The real batch, Picard, and live paths consume joint-closed prices."""
    from engines.builtin.evaporation_flux import (
        BuiltinEvaporationFluxProvider,
    )
    from simulator.capacity_coupling import (
        CapacityShadowResult,
        OxygenShadowPartition,
        SaturationShadow,
    )
    from simulator.langmuir_surface_oxygen import (
        LangmuirSurfaceOxygen,
    )
    from simulator.vapour_rail.catalog import VapourRailCatalog

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    carrier_species = ("Fe", "SiO")
    _install_b1318_cap_zero_input(sim, carrier_species)

    catalog = sim.vapour_rail_catalog
    legacy_projection = catalog.legacy_view()
    for rows in legacy_projection.values():
        if isinstance(rows, dict):
            for species in tuple(rows):
                if species not in carrier_species:
                    rows.pop(species, None)
    sim.vapour_rail_catalog = VapourRailCatalog(
        species={
            species: catalog.species[species]
            for species in carrier_species
        },
        legacy_projection=legacy_projection,
        request_rules=tuple(
            rule
            for rule in catalog.request_rules
            if rule.species_id in carrier_species
        ),
        catalog_payload=sim.vapor_pressure_catalog_data,
    )
    equilibrium.vapor_pressures_Pa = {
        species: equilibrium.vapor_pressures_Pa[species]
        for species in carrier_species
    }
    equilibrium.vapor_pressures_Pa['Fe'] = 2000.0
    equilibrium.vapor_pressures_Pa['SiO'] = 2000.0
    diagnostic = sim._last_vapor_pressure_diagnostic
    diagnostic["source_reaction_fO2_bar"] = None
    for key in ("vapor_pressures_Pa", "backend_vapor_pressures_Pa"):
        values = diagnostic.get(key)
        if isinstance(values, dict):
            diagnostic[key] = {
                species: values[species] for species in carrier_species
            }

    independent_cap_pa = 1000.0
    provenance = diagnostic["vapor_pressure_numerator_provenance"]
    for species in carrier_species:
        provenance[species]["P_reference_Antoine_Pa"] = independent_cap_pa
        provenance[species]["activity_factor"] = 1.0
        provenance[species]["raw_metal_activity_root"] = 2.0
    fresh_prices = {species: 2000.0 for species in carrier_species}
    fresh_provenance = {
        "Fe": {
            "pressure_rail": "condensed_raoult_psat",
            "activity_factor": 1.0,
            "raw_metal_activity_root": 2.0,
            "P_reference_Antoine_Pa": independent_cap_pa,
        },
        "SiO": {"pressure_rail": "transport_headspace"},
    }
    fresh_diagnostic = {
        "status": "ok",
        "vapor_pressures_Pa": fresh_prices,
        "vapor_pressure_numerator_provenance": fresh_provenance,
        "source_reaction_fO2_bar": None,
        "pO2_bar": 1.0e-9,
    }
    capacity_operands = []
    real_capacity_reader = (
        sim._langmuir_melt_redox_capacity_mol_per_ln_fO2
    )

    def capture_capacity_operand(**kwargs):
        capacity_operands.append(kwargs.get("eval_pO2_bar"))
        return real_capacity_reader(**kwargs)

    monkeypatch.setattr(
        sim,
        "_langmuir_melt_redox_capacity_mol_per_ln_fO2",
        capture_capacity_operand,
    )

    def dispatch_fresh_prices(**_kwargs):
        return (
            SimpleNamespace(
                diagnostic=fresh_diagnostic,
                vapor_pressures_Pa=fresh_prices,
            ),
            1.0e-9,
        )

    monkeypatch.setattr(
        sim,
        "_dispatch_vapor_pressure_kernel_at_current_state",
        dispatch_fresh_prices,
    )
    sim._freeze_gate_enabled = lambda: False
    sim._cold_train_capacity_policy = lambda: (
        FiniteCapacity(0.05),
        SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        ),
    )

    solved_surface = LangmuirSurfaceOxygen(
        pressures_Pa={},
        applied=True,
        surface_pO2_bar=0.1,
        relative_residual=0.0,
        warning=None,
        refused_species={},
        persisted_pO2_bar_by_species={},
        refusal_codes_by_species={},
    )
    start_partials = {
        species: independent_cap_pa + 500.0
        for species in carrier_species
    }
    solved_partials = {
        species: independent_cap_pa - 500.0
        for species in carrier_species
    }
    assert all(
        independent_cap_pa - start_partials[species] == -500.0
        and independent_cap_pa - solved_partials[species] == 500.0
        for species in carrier_species
    )
    closure_outputs = []

    def close_for_partial_state(host, publication, **kwargs):
        if not publication:
            return solved_surface
        closed_pressures = {
            species: 1200.0 if species == 'Fe' else 1000.0
            for species in publication
        }
        closure_outputs.append((
            dict(publication),
            dict(kwargs['overhead_partials_Pa']),
            dict(closed_pressures),
        ))
        return LangmuirSurfaceOxygen(
            pressures_Pa=closed_pressures,
            applied=True,
            surface_pO2_bar=0.1,
            relative_residual=0.0,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        close_for_partial_state,
    )
    real_controls_for_state = (
        EvaporationMixin._evaporation_provider_controls_for_state
    )
    owner_trial_snapshots = []

    def capture_owner_trial(host, base_controls, **kwargs):
        controls = real_controls_for_state(host, base_controls, **kwargs)
        headspace = float(kwargs["overhead_partials_Pa"]["Fe"])
        if headspace in {start_partials["Fe"], solved_partials["Fe"]}:
            overlay = kwargs["flux_overlay"]
            owner_trial_snapshots.append((
                headspace,
                dict(overlay.get("batch_channel_states", {})),
                dict(overlay.get("net_driving_force_by_species", {})),
                dict(controls.get("vapour_batch_flux_pressures_Pa", {}) or {}),
            ))
        return controls

    monkeypatch.setattr(
        EvaporationMixin,
        "_evaporation_provider_controls_for_state",
        capture_owner_trial,
    )

    provider_requests = []
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_provider_request(provider, request):
        controls = dict(request.control_inputs)
        provider_requests.append((
            dict(controls.get("vapour_batch_flux_pressures_Pa", {}) or {}),
            dict(controls.get("vapour_batch_flux_overlay", {}) or {}),
            dict(controls.get('overhead_partials_Pa', {}) or {}),
        ))
        return real_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider,
        "dispatch",
        capture_provider_request,
    )

    resolver_outputs = []
    real_resolve_batch = sim._resolve_evaporation_batch_flux_state

    def capture_resolver_output(*args, **kwargs):
        resolved = real_resolve_batch(*args, **kwargs)
        resolver_outputs.append((
            dict(resolved[0]),
            dict(kwargs.get('overhead_partials_Pa') or {}),
        ))
        return resolved

    monkeypatch.setattr(
        sim, "_resolve_evaporation_batch_flux_state", capture_resolver_output
    )

    capacity_results = []

    def solve_start_then_solved(**kwargs):
        start_rates = kwargs["flux_kg_hr_at_partials"](start_partials)
        assert "Fe" not in start_rates
        assert all("Fe" not in request[0] for request in provider_requests)
        rates = kwargs["flux_kg_hr_at_partials"](solved_partials)
        result_partials = {
            str(species): 0.0 for species in kwargs["pre_holdup_mol"]
        }
        result_partials.update(solved_partials)
        result = CapacityShadowResult(
            capacity=kwargs["capacity"],
            partial_pressures_Pa=result_partials,
            evaporation_flux_kg_hr=rates,
            bled_species_mol={},
            terminal_offgas_mol={},
            oxygen=OxygenShadowPartition(0.0, 0.0, 0.0, 0.0, 0.0),
            saturation=SaturationShadow(0.0, None, 0.0, "pipe"),
            iterations=2,
            max_delta_history_Pa=(500.0, 0.0),
            mass_closure_error_pct=0.0,
        )
        capacity_results.append(result)
        return result

    monkeypatch.setattr(
        capacity_coupling, "solve_capacity_shadow", solve_start_then_solved
    )
    monkeypatch.setattr(
        sim,
        "_get_equilibrium",
        lambda *args, **kwargs: copy.deepcopy(equilibrium),
    )
    melt_atoms_before = sim.atom_ledger.atom_moles_by_account(
        'process.cleaned_melt'
    )
    sim.step()
    melt_atoms_after = sim.atom_ledger.atom_moles_by_account(
        'process.cleaned_melt'
    )

    assert len(capacity_results) == 1
    result = capacity_results[0]
    assert isinstance(result, CapacityShadowResult)
    assert (
        result.partial_pressures_Pa["Fe"] == solved_partials["Fe"]
    )
    start_owner_trials = [
        snapshot
        for snapshot in owner_trial_snapshots
        if snapshot[0] == start_partials["Fe"]
    ]
    solved_owner_trials = [
        snapshot
        for snapshot in owner_trial_snapshots
        if snapshot[0] == solved_partials["Fe"]
    ]
    assert start_owner_trials
    assert all(
        states.get("Fe") == "zero_by_physics"
        and forces["Fe"].get("driving_force_Pa")
        == independent_cap_pa - start_partials["Fe"]
        and forces["Fe"].get("driving_force_sign") == "non_positive"
        and all(
            species not in requests
            and forces[species]["capped_equilibrium_pressure_Pa"] == independent_cap_pa
            and forces[species]["headspace_partial_pressure_Pa"] == start_partials[species]
            and forces[species]["driving_force_Pa"] == -500.0
            for species in carrier_species
            if states.get(species) == "zero_by_physics"
        )
        for _headspace, states, forces, requests in start_owner_trials
    ), start_owner_trials
    assert solved_owner_trials
    assert all(
        all(states.get(species) != "zero_by_physics" for species in carrier_species)
        for _headspace, states, _forces, _requests in solved_owner_trials
    ), solved_owner_trials
    assert len(provider_requests) >= 2
    assert resolver_outputs
    assert capacity_operands
    assert all(value is None for value in capacity_operands)
    assert any(
        publication.get('Fe') == 2000.0
        and closed.get('Fe') == 1200.0
        for publication, _partials, closed in closure_outputs
    )
    for request_pressures, request_overlay, request_partials in provider_requests:
        assert request_pressures
        assert set(request_pressures) <= set(carrier_species)
        assert all(
            request_overlay.get("batch_channel_states", {}).get(species)
            != "zero_by_physics"
            for species in request_pressures
        )
        assert any(
            partials == request_partials
            and all(
                request_pressures[species] == closed[species]
                for species in request_pressures
            )
            for _publication, partials, closed in closure_outputs
        )
    for published_pressures, resolved_partials in resolver_outputs:
        if not published_pressures:
            continue
        assert any(
            partials == resolved_partials
            and all(
                published_pressures[species] == closed[species]
                for species in published_pressures
            )
            for _publication, partials, closed in closure_outputs
        )
    assert all(
        result.evaporation_flux_kg_hr.get(species, 0.0) > 0.0
        for species in carrier_species
    )
    assert melt_atoms_before.get('Fe', 0.0) > melt_atoms_after.get('Fe', 0.0)
    assert melt_atoms_before.get('Si', 0.0) > melt_atoms_after.get('Si', 0.0)
    final_overlay = sim._last_vapour_batch_flux_overlay
    assert all(
        final_overlay.get("batch_channel_states", {}).get(species)
        == "eligible"
        for species in carrier_species
    )
    assert not set(carrier_species).intersection(
        final_overlay.get("net_driving_force_by_species", {})
    )


@pytest.mark.xdist_group("serial")
def test_b1318_two_carrier_state_matrix_keeps_peer_outcomes_independent():
    """Drive channel states through production resolution, closure, and Picard."""
    from itertools import product
    import json

    from simulator.chemistry.kernel import ChemistryIntent
    from simulator.langmuir_surface_oxygen import (
        LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED,
    )
    from simulator.vapour_rail.catalog import VapourRailCatalog
    from simulator.vapour_rail.instrumentation import flux_pressures_from_batch

    def _capacity_step_requestable_species(state_by_species):
        # This records path-entry carriers before path-specific zero proofs
        # determine which species need a provider request.
        requestable_states = {
            "resolved",
            "closure_proven_zero",
            "provider_refusal",
            "provider_named_unavailable",
            "provider_global_refusal",
            "requestable_omitted",
        }
        return frozenset(
            species
            for species, state in state_by_species.items()
            if state in requestable_states
        )

    def _provider_requestable_species(state_by_species):
        # A cap-proven zero remains a resolved value in the solve, but it is
        # not a species the provider needs to calculate.
        requestable = set(
            _capacity_step_requestable_species(state_by_species)
        )
        for species, state in state_by_species.items():
            if state != "closure_proven_zero":
                continue
            requestable.discard(species)
        return frozenset(requestable)

    def _step_dispatch_expected(state_by_species, capacity_refusal=None):
        # Cap-proven zeros remain values, but only requestable peers dispatch.
        # Terminal capacity refusals and typed all-zero outcomes stop dispatch.
        no_debit_capacity_exit = (
            capacity_refusal is not None
            and capacity_refusal.reason
            == "vapour_batch_no_debiting_pressure_outcome"
            and "closure_proven_zero" not in state_by_species.values()
            and "requestable_omitted" not in state_by_species.values()
        )
        capacity_refusal_stops_step = (
            capacity_refusal is not None
            and capacity_refusal.reason
            != "vapour_batch_no_debiting_pressure_outcome"
        )
        return bool(_provider_requestable_species(state_by_species)) and not (
            capacity_refusal_stops_step
            or no_debit_capacity_exit
            or (
                state_by_species
                and all(
                    state == "closure_proven_zero"
                    for state in state_by_species.values()
                )
            )
        )

    species_ids = ("Fe", "Si")
    states = (
        "resolved",
        "closure_proven_zero",
        "unavailable_catalog",
        "unavailable_parent",
        "unavailable_transport",
    )
    cases = tuple(
        (
            f"{left_state}+{right_state}",
            dict(zip(species_ids, (left_state, right_state))),
        )
        for left_state, right_state in product(states, repeat=2)
    ) + (
        ("resolved+not_requested", {
            "Fe": "resolved",
            "Si": "not_requested",
        }),
        ("not_requested+resolved", {
            "Fe": "not_requested",
            "Si": "resolved",
        }),
        ("rung5_unavailable_sole_carrier", {
            "Fe": "unavailable_transport",
            "Si": "not_requested",
        }),
        ("provider_refusal_sole_carrier", {
            "Fe": "provider_refusal",
            "Si": "not_requested",
        }),
        ("selected_peer_omitted", {
            "Fe": "provider_refusal",
            # Na is requestable at entry; the provider omits its output below.
            "Na": "requestable_omitted",
        }),
        ("provider_named_unavailable+resolved", {
            "Fe": "provider_named_unavailable",
            "Si": "resolved",
        }),
        ("provider_global_refusal+resolved", {
            "Fe": "provider_global_refusal",
            "Si": "resolved",
        }),
        ("provider_refusal+resolved", {
            "Fe": "provider_refusal",
            "Si": "resolved",
        }),
        ("resolved+provider_refusal", {
            "Fe": "resolved",
            "Si": "provider_refusal",
        }),
        ("provider_refusal+provider_refusal", {
            "Fe": "provider_refusal",
            "Si": "provider_refusal",
        }),
    ) + tuple(
        (
            f"{left}+{right}",
            dict(zip(species_ids, (left, right))),
        )
        for peer_state in (
            "closure_proven_zero",
            "unavailable_catalog",
            "unavailable_parent",
            "unavailable_transport",
        )
        for left, right in (
            ("provider_refusal", peer_state),
            (peer_state, "provider_refusal"),
        )
    )
    matrix_vapor_pressure_data = _load_yaml("vapor_pressures.yaml")
    matrix_feedstocks_data = _load_yaml("feedstocks.yaml")
    matrix_setpoints_data = _load_yaml("setpoints.yaml")
    basis = _build_sim(
        "lunar_mare_low_ti",
        copy.deepcopy(matrix_vapor_pressure_data),
        copy.deepcopy(matrix_feedstocks_data),
        copy.deepcopy(matrix_setpoints_data),
    )
    basis.start_campaign(CampaignPhase.C0)
    basis.melt.temperature_C = 1600.0
    equilibrium = basis._get_equilibrium()
    baseline_c0_prediction = copy.deepcopy(
        basis.campaign_mgr.c0_exit_prediction
    )
    vapor_pressure_diagnostic = copy.deepcopy(
        basis._last_vapor_pressure_diagnostic
    )
    assert vapor_pressure_diagnostic.get("source_reaction_fO2_bar")

    capacity = FiniteCapacity(0.05)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    baseline_capacity_rates = None
    baseline_capacity_partials = None
    live_rates_by_case = {}
    capacity_rates_by_case = {}
    capacity_partials_by_case = {}
    unavailable_parent_cap_proven_cases = set()

    def include_explicit_zero_si_holdup(target):
        real_holdup = target._overhead_holdup_mol

        def holdup_with_zero_si(*args, **kwargs):
            holdup = dict(real_holdup(*args, **kwargs) or {})
            holdup["Si"] = 0.0
            return holdup

        target._overhead_holdup_mol = holdup_with_zero_si

    def matrix_simulator(equilibrium_state):
        target = _build_sim(
            "lunar_mare_low_ti",
            copy.deepcopy(matrix_vapor_pressure_data),
            copy.deepcopy(matrix_feedstocks_data),
            copy.deepcopy(matrix_setpoints_data),
        )
        target._liquid_fraction_provider = "analytical"
        target._predict_c0_exit = lambda **_kwargs: copy.deepcopy(
            baseline_c0_prediction
        )
        target._refresh_c0_exit_prediction = lambda: setattr(
            target.campaign_mgr,
            "c0_exit_prediction",
            copy.deepcopy(baseline_c0_prediction),
        )
        target.start_campaign(CampaignPhase.C0)
        target.melt.temperature_C = 1600.0
        target._last_vapor_pressure_diagnostic = copy.deepcopy(
            vapor_pressure_diagnostic
        )
        target._get_equilibrium = (
            lambda *args, _equilibrium=equilibrium_state, **_kwargs: copy.deepcopy(
                _equilibrium
            )
        )
        return target

    for case_name, state_by_species in cases:
        zero_species = next(
            (
                species
                for species, state in state_by_species.items()
                if state == "closure_proven_zero"
            ),
            None,
        )
        if zero_species is not None:
            # A second residual metal would also be refused by the same
            # unclosed surface root. Use SiO as the independent transport
            # peer for resolved/refused cases.
            for peer_species, peer_state in tuple(state_by_species.items()):
                if peer_species != zero_species and peer_state in {
                    "resolved",
                    "provider_refusal",
                    "provider_named_unavailable",
                }:
                    del state_by_species[peer_species]
                    state_by_species["SiO"] = peer_state
                    break
        zero_species_ids = tuple(
            species
            for species, state in state_by_species.items()
            if state == "closure_proven_zero"
        )
        step_requestable_species = _capacity_step_requestable_species(
            state_by_species
        )
        all_step_carriers_capped = bool(step_requestable_species) and not (
            _step_dispatch_expected(state_by_species)
        )
        requestable_by_path = {
            "capacity": _provider_requestable_species(state_by_species),
            "live": _provider_requestable_species(state_by_species),
            "step_capacity": _provider_requestable_species(state_by_species),
            "step": _provider_requestable_species(state_by_species),
        }
        case_equilibrium = copy.deepcopy(equilibrium)
        sim = matrix_simulator(case_equilibrium)
        capacity_sim = matrix_simulator(case_equilibrium)
        step_sim = matrix_simulator(case_equilibrium)
        sim._freeze_gate_enabled = lambda: False
        sim._cold_train_capacity_policy = lambda: (capacity, cold_train)
        capacity_sim._freeze_gate_enabled = lambda: False
        capacity_sim._cold_train_capacity_policy = lambda: (capacity, cold_train)
        step_sim._freeze_gate_enabled = lambda: False
        step_sim._cold_train_capacity_policy = lambda: (capacity, cold_train)
        if case_name == "provider_named_unavailable+resolved":
            for target in (sim, capacity_sim, step_sim):
                include_explicit_zero_si_holdup(target)
        provider_statuses = []
        provider_request_maps = []
        provider_request_maps_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_pressure_maps_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_si_headspace_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_rates_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_states_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_driving_forces_by_path = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_channel_states_at_dispatch = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        provider_driving_forces_at_dispatch = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }
        active_provider_path = ["capacity"]
        mixed_si_transport_controls = {
            "capacity": [],
            "live": [],
            "step_capacity": [],
            "step": [],
        }

        def si_transport_control_signature(controls, request):
            from engines.builtin.evaporation_flux import (
                resolve_gas_resistance_enabled,
            )

            series_config = dict(
                controls.get("evaporation_series_resistance", {}) or {}
            )
            partials = dict(controls.get("overhead_partials_Pa", {}) or {})
            flux_pressures = dict(
                controls.get("vapour_batch_flux_pressures_Pa", {}) or {}
            )
            alpha = dict(controls.get("alpha", {}) or {})
            alpha_envelope = dict(controls.get("alpha_envelope", {}) or {})
            activities = dict(
                controls.get("vapor_pressure_activities", {}) or {}
            )
            molar_masses = dict(controls.get("molar_mass_kg_mol", {}) or {})
            available_oxide = dict(controls.get("available_oxide_kg", {}) or {})
            stoichiometry = dict(controls.get("stoich_by_species", {}) or {})
            sidecar = getattr(request.control_inputs, "transport_sidecar", {})
            sidecar = sidecar if isinstance(sidecar, Mapping) else {}
            lj_parameters = dict(
                sidecar.get("lennard_jones_parameters_by_species", {}) or {}
            )

            def encoded(value):
                return json.dumps(value, sort_keys=True, default=repr)

            return (
                resolve_gas_resistance_enabled(series_config, controls),
                float(request.temperature_C),
                float(request.pressure_bar),
                float(controls.get("overhead_pressure_pa")),
                float(controls.get("commanded_pressure_pa")),
                float(partials.get("Si", math.nan)),
                float(flux_pressures.get("Si", math.nan)),
                float(controls.get("melt_surface_area_m2")),
                float(controls.get("gas_temperature_K")),
                float(controls.get("pipe_diameter_m")),
                str(controls.get("carrier_gas")),
                encoded(controls.get("stir_factor")),
                encoded(series_config),
                encoded(alpha.get("Si")),
                encoded(alpha_envelope.get("Si")),
                encoded(activities.get("Si")),
                encoded(controls.get("pO2_bar")),
                encoded(molar_masses.get("Si")),
                encoded(available_oxide.get("Si")),
                encoded(stoichiometry.get("Si")),
                encoded(lj_parameters.get("Si")),
                bool(controls.get("surface_oxygen_bound")),
            )

        provider_stoich_memberships = []
        provider_unavailable_snapshots = []
        closure_publications = []
        closure_publications_by_host = {}
        live_zero_surfaces = {}
        publications_before_parent_removal = {}
        evaporated_amounts_by_species = {}
        case_capacity_should_refuse = (
            "provider_global_refusal" in state_by_species.values()
            or not any(
                state in {"resolved", "closure_proven_zero"}
                for state in state_by_species.values()
            )
        )
        active_states = tuple(
            state
            for state in state_by_species.values()
            if state != "not_requested"
        )
        expected_refusal_reason = (
            "invalid_melt_surface_area_m2"
            if "provider_global_refusal" in active_states
            else "capacity_member_closure_failure"
            if case_capacity_should_refuse
            and "unavailable_parent" in state_by_species.values()
            and "provider_refusal" in state_by_species.values()
            else "vapour_batch_no_debiting_pressure_outcome"
        )
        # Live follows dispatch status. An ok response with only local
        # refusals or omissions returns empty flux and flags each refusal.
        expect_empty_live_dispatch = (
            case_capacity_should_refuse
            and "provider_refusal" in active_states
            and "unavailable_parent" not in active_states
        )
        case_live_should_refuse = (
            case_capacity_should_refuse
            and expected_refusal_reason != "capacity_member_closure_failure"
            and not expect_empty_live_dispatch
        )
        case_step_should_refuse = case_capacity_should_refuse

        for target in (sim, capacity_sim, step_sim):
            if zero_species_ids:
                if all_step_carriers_capped:
                    # Keep the all-capped headspace fixed for this row: it
                    # has no provider source, and pipe bleed alone would
                    # invalidate the proofs before the live step.
                    target._overhead_headspace_config["conductance_kg_s"] = 0.0
                _install_b1318_cap_zero_input(target, zero_species_ids)

        with pytest.MonkeyPatch.context() as local:
            matrix_carriers = frozenset(state_by_species)
            selected_source_species = {
                species
                for species, state in state_by_species.items()
                if state != "not_requested"
            }
            case_equilibrium.vapor_pressures_Pa = {
                str(species): pressure
                for species, pressure in case_equilibrium.vapor_pressures_Pa.items()
                if str(species) in selected_source_species
            }
            for target in (sim, capacity_sim, step_sim):
                diagnostic = target._last_vapor_pressure_diagnostic
                for key in (
                    "vapor_pressures_Pa",
                    "backend_vapor_pressures_Pa",
                ):
                    source = diagnostic.get(key)
                    if isinstance(source, dict):
                        diagnostic[key] = {
                            str(species): pressure
                            for species, pressure in source.items()
                            if str(species) in selected_source_species
                        }
                catalog = target.vapour_rail_catalog
                legacy_projection = catalog.legacy_view()
                for rows in legacy_projection.values():
                    if isinstance(rows, dict):
                        for species in tuple(rows):
                            if species not in matrix_carriers:
                                rows.pop(species, None)
                target.vapour_rail_catalog = VapourRailCatalog(
                    species={
                        species: compiled
                        for species, compiled in catalog.species.items()
                        if species in matrix_carriers
                    },
                    legacy_projection=legacy_projection,
                    request_rules=tuple(
                        rule
                        for rule in catalog.request_rules
                        if rule.species_id in matrix_carriers
                    ),
                    catalog_payload=target.vapor_pressure_catalog_data,
                )
                target._register_vapor_pressure_pair()
                provider = target._chem_registry.authoritative_for(
                    ChemistryIntent.VAPOR_PRESSURE
                )
                provider._vapour_rail_catalog = target.vapour_rail_catalog
                provider._vapor_pressure_data = legacy_projection
                if zero_species_ids:
                    # Live reproof redispatches. Preserve the fixture's condensed
                    # rail even for Si, whose real provider uses a reaction law.
                    cap_rows = {
                        name: diagnostic["vapor_pressure_numerator_provenance"][name]
                        for name in zero_species_ids
                    }

                    def dispatch_with_caps(request, dispatch=provider.dispatch, caps=cap_rows):
                        result = dispatch(request)
                        key = "vapor_pressure_numerator_provenance"
                        rows = {**result.diagnostic[key], **caps}
                        return replace(result, diagnostic={**result.diagnostic, key: rows})

                    local.setattr(provider, "dispatch", dispatch_with_caps)
            for species, state in state_by_species.items():
                if state == "not_requested":
                    # Peer-not-requested removes it from both the actual
                    # request and the real equilibrium source map.
                    case_equilibrium.vapor_pressures_Pa.pop(species, None)
                elif state == "unavailable_transport":
                    from simulator.condensation import _LENNARD_JONES_PARAMS

                    local.delitem(
                        _LENNARD_JONES_PARAMS,
                        species,
                        raising=False,
                    )
                for target in (sim, capacity_sim, step_sim):
                    if state == "unavailable_catalog":
                        catalog = target.vapour_rail_catalog
                        compiled = dict(catalog.species)
                        compiled.pop(species)
                        legacy_projection = catalog.legacy_view()
                        for rows in legacy_projection.values():
                            if isinstance(rows, dict):
                                rows.pop(species, None)
                        target.vapour_rail_catalog = VapourRailCatalog(
                            species=compiled,
                            legacy_projection=legacy_projection,
                            request_rules=catalog.request_rules,
                            catalog_payload=target.vapor_pressure_catalog_data,
                        )
                    elif state == "not_requested":
                        for key in (
                            "vapor_pressures_Pa",
                            "backend_vapor_pressures_Pa",
                        ):
                            source = target._last_vapor_pressure_diagnostic.get(key)
                            if isinstance(source, dict):
                                source.pop(species, None)
                        catalog = target.vapour_rail_catalog
                        target.vapour_rail_catalog = VapourRailCatalog(
                            species=catalog.species,
                            legacy_projection=catalog.legacy_view(),
                            request_rules=tuple(
                                rule for rule in catalog.request_rules
                                if rule.species_id != species
                            ),
                            catalog_payload=target.vapor_pressure_catalog_data,
                        )

            if "unavailable_parent" in state_by_species.values():
                missing_parent_species = {
                    species
                    for species, state in state_by_species.items()
                    if state == "unavailable_parent"
                }
                for target in (sim, capacity_sim, step_sim):
                    real_resolve = target._resolve_evaporation_batch_flux_state

                    def resolve_then_remove_parent(
                        *args,
                        _target=target,
                        _real_resolve=real_resolve,
                        _missing=missing_parent_species,
                        _removed=[False],
                        **kwargs,
                    ):
                        resolved = _real_resolve(*args, **kwargs)
                        if not _removed[0]:
                            for missing_species in _missing:
                                for group in ("metals", "oxide_vapors"):
                                    row = _target.vapor_pressures.get(
                                        group, {}
                                    ).get(missing_species)
                                    if isinstance(row, dict):
                                        row.pop("parent_oxide", None)
                            _removed[0] = True
                            # One resolver call may close again after a cap proof.
                            key = (id(_target), active_provider_path[0])
                            publications_before_parent_removal[key] = len(
                                closure_publications_by_host.get(key, ())
                            )
                        return resolved

                    target._resolve_evaporation_batch_flux_state = (
                        resolve_then_remove_parent
                    )

            if state_by_species:
                from engines.builtin.evaporation_flux import (
                    BuiltinEvaporationFluxProvider,
                )

                real_dispatch = BuiltinEvaporationFluxProvider.dispatch
                refused_species_ids = {
                    species
                    for species, state in state_by_species.items()
                    if state == "provider_refusal"
                }
                named_unavailable_species_ids = {
                    species
                    for species, state in state_by_species.items()
                    if state == "provider_named_unavailable"
                }
                global_refusal = (
                    "provider_global_refusal" in state_by_species.values()
                )
                global_refusal_species_ids = {
                    species
                    for species, state in state_by_species.items()
                    if state == "provider_global_refusal"
                }
                omitted_species_ids = (
                    {"Na"}
                    if case_name == "selected_peer_omitted"
                    else set()
                )

                def capture_and_refuse_provider_channel(provider, request):
                    controls = dict(request.control_inputs)
                    requested = dict(
                        controls.get("vapour_batch_flux_pressures_Pa", {}) or {}
                    )
                    if case_name == "provider_named_unavailable+resolved":
                        mixed_si_transport_controls[
                            active_provider_path[0]
                        ].append(
                            si_transport_control_signature(controls, request)
                        )
                    provider_request_maps.append(set(requested))
                    provider_request_maps_by_path[
                        active_provider_path[0]
                    ].append(set(requested))
                    provider_pressure_maps_by_path[
                        active_provider_path[0]
                    ].append(dict(requested))
                    provider_si_headspace_by_path[
                        active_provider_path[0]
                    ].append(
                        dict(controls.get("overhead_partials_Pa", {}) or {}).get(
                            "Si",
                            math.nan,
                        )
                    )
                    overlay = controls.get("vapour_batch_flux_overlay", {})
                    provider_states_by_path[active_provider_path[0]].append(
                        dict(overlay.get("batch_channel_states", {}))
                        if isinstance(overlay, Mapping)
                        else {}
                    )
                    provider_driving_forces_by_path[
                        active_provider_path[0]
                    ].append(
                        dict(overlay.get("net_driving_force_by_species", {}))
                        if isinstance(overlay, Mapping)
                        else {}
                    )
                    provider_stoich_memberships.append(
                        set(controls.get("stoich_by_species", {}) or {})
                    )
                    provider_host = {
                        "capacity": capacity_sim,
                        "live": sim,
                        "step_capacity": step_sim,
                        "step": step_sim,
                    }[active_provider_path[0]]
                    dispatch_overlay = getattr(
                        provider_host, "_last_vapour_batch_flux_overlay", {}
                    ) or {}
                    provider_channel_states_at_dispatch[
                        active_provider_path[0]
                    ].append(dict(
                        dispatch_overlay.get("batch_channel_states", {}) or {}
                    ))
                    provider_driving_forces_at_dispatch[
                        active_provider_path[0]
                    ].append(dict(
                        dispatch_overlay.get("net_driving_force_by_species", {}) or {}
                    ))
                    availability = getattr(
                        provider_host,
                        "_vapour_batch_hour_availability",
                        {},
                    )
                    unavailable = (
                        availability.get("unavailable_by_species", {})
                        if isinstance(availability, Mapping)
                        else {}
                    )
                    provider_unavailable_snapshots.append((
                        active_provider_path[0],
                        set(unavailable),
                    ))
                    if named_unavailable_species_ids.intersection(requested):
                        from simulator.condensation import _LENNARD_JONES_PARAMS

                        named_species = next(iter(
                            named_unavailable_species_ids.intersection(requested)
                        ))
                        overlay_controls = controls.get(
                            "vapour_batch_flux_overlay"
                        )
                        transport_sidecar = getattr(
                            overlay_controls, "transport_sidecar", {}
                        )
                        transport_parameters = transport_sidecar.get(
                            "lennard_jones_parameters_by_species", {}
                        )
                        transport_parameters.pop(named_species, None)
                        provider_controls = dict(request.control_inputs)
                        removed_row = _LENNARD_JONES_PARAMS.pop(
                            named_species,
                            None,
                        )
                        try:
                            result = real_dispatch(
                                provider,
                                replace(
                                    request,
                                    control_inputs=provider_controls,
                                ),
                            )
                            result_diagnostic = dict(result.diagnostic or {})
                            assert result.status == "ok", result_diagnostic
                            assert result_diagnostic.get(
                                "missing_transport_parameters", {}
                            ).get(named_species, {}).get("status") == "unavailable", (
                                named_species,
                                result_diagnostic,
                            )
                            assert result_diagnostic.get(
                                "evaporation_flux_kg_hr", {}
                            ).get("Si", 0.0) > 0.0, result_diagnostic
                        finally:
                            if removed_row is not None:
                                _LENNARD_JONES_PARAMS[named_species] = removed_row
                    elif refused_species_ids.intersection(requested):
                        stoich_by_species = copy.deepcopy(
                            controls.get("stoich_by_species", {}) or {}
                        )
                        for refused_species in refused_species_ids:
                            stoich_by_species[refused_species][
                                "oxide_per_product_kg"
                            ] = "invalid"
                        controls["stoich_by_species"] = stoich_by_species
                        result = real_dispatch(
                            provider,
                            replace(request, control_inputs=controls),
                        )
                    elif global_refusal_species_ids.intersection(requested):
                        provider_controls = dict(request.control_inputs)
                        provider_controls["melt_surface_area_m2"] = -1.0
                        result = real_dispatch(
                            provider,
                            replace(request, control_inputs=provider_controls),
                        )
                        assert result.status == "refused", result
                        assert (result.diagnostic or {}).get("reason") == (
                            "invalid_melt_surface_area_m2"
                        ), result.diagnostic
                    else:
                        result = real_dispatch(provider, request)
                    if omitted_species_ids.intersection(requested):
                        diagnostic = dict(result.diagnostic or {})
                        output_rates = dict(
                            diagnostic.get("evaporation_flux_kg_hr", {}) or {}
                        )
                        below = diagnostic.get("below_threshold_evaporation_flux")
                        zero_net = dict(
                            diagnostic.get("zero_net_evaporation_flux", {}) or {}
                        )
                        for omitted_species in omitted_species_ids:
                            output_rates.pop(omitted_species, None)
                            zero_net.pop(omitted_species, None)
                            if isinstance(below, Mapping):
                                below = dict(below)
                                below_rates = dict(
                                    below.get("fluxes_kg_hr", {}) or {}
                                )
                                below_rates.pop(omitted_species, None)
                                below["fluxes_kg_hr"] = below_rates
                        diagnostic["evaporation_flux_kg_hr"] = output_rates
                        diagnostic["zero_net_evaporation_flux"] = zero_net
                        if isinstance(below, Mapping):
                            diagnostic["below_threshold_evaporation_flux"] = below
                        result = replace(result, diagnostic=diagnostic)
                    diagnostic = dict(result.diagnostic or {})
                    if (
                        refused_species_ids.intersection(requested)
                        or named_unavailable_species_ids.intersection(requested)
                        or global_refusal
                    ):
                        provider_statuses.append({
                            "status": result.status,
                            "species": diagnostic.get("species"),
                            "reason": diagnostic.get("reason"),
                            "affected_species": tuple(
                                diagnostic.get("affected_species", ()) or ()
                            ),
                            "missing_transport_parameters": copy.deepcopy(
                                diagnostic.get("missing_transport_parameters", {}) or {}
                            ),
                            "invalid_stoich_by_species": dict(
                                diagnostic.get("invalid_stoich_by_species", {}) or {}
                            ),
                        })
                    provider_rates_by_path[active_provider_path[0]].append(
                        dict(
                            (result.diagnostic or {}).get(
                                "evaporation_flux_kg_hr", {}
                            ) or {}
                        )
                    )
                    return result

                local.setattr(
                    BuiltinEvaporationFluxProvider,
                    "dispatch",
                    capture_and_refuse_provider_channel,
                )

            if any(
                state in {
                    "unavailable_parent",
                    "provider_refusal",
                    "provider_named_unavailable",
                    "closure_proven_zero",
                }
                for state in state_by_species.values()
            ):
                real_close = EvaporationMixin._closed_langmuir_pressures_for_partials

                def capture_closure_publication(host, publication_Pa, **kwargs):
                    if host is sim or host is capacity_sim or host is step_sim:
                        closure_publications.append(set(publication_Pa))
                        closure_publications_by_host.setdefault(
                            (id(host), active_provider_path[0]), []
                        ).append(set(publication_Pa))
                    surface = real_close(host, publication_Pa, **kwargs)
                    if host is step_sim and active_provider_path[0] == "step":
                        for species in zero_species_ids:
                            if (
                                species in publication_Pa
                                and kwargs["overhead_partials_Pa"].get(species) == 0.0
                            ):
                                live_zero_surfaces[species] = surface
                    return surface

                local.setattr(
                    EvaporationMixin,
                    "_closed_langmuir_pressures_for_partials",
                    capture_closure_publication,
                )
            capacity_result = None
            capacity_refusal = None
            capacity_overlay = {}
            capacity_surface = {}
            capacity_availability = {}
            ledger_before_capacity = capacity_sim.atom_ledger.mol_by_account()
            transitions_before_capacity = len(
                capacity_sim.atom_ledger.transitions
            )
            # Keep the step's equilibrium source pristine across independent runs.
            active_provider_path[0] = "capacity"
            capacity_equilibrium = capacity_sim._get_equilibrium()
            if "unavailable_parent" in active_states and not step_requestable_species:
                # No valid stoichiometry remains for the auxiliary map.
                with pytest.raises(AccountingError, match="requires parent_oxide"):
                    capacity_sim._compute_capacity_coupling_shadow_impl(capacity_equilibrium)
                assert capacity_sim.atom_ledger.mol_by_account() == ledger_before_capacity
                assert len(capacity_sim.atom_ledger.transitions) == transitions_before_capacity
                for path, target in (("live", sim), ("step", step_sim)):
                    active_provider_path[0] = path
                    before = target.atom_ledger.mol_by_account()
                    transition_count = len(target.atom_ledger.transitions)
                    with pytest.raises(AccountingError, match="requires parent_oxide"):
                        if path == "live":
                            sim._calculate_evaporation(sim._get_equilibrium())
                        else:
                            step_sim.step()
                    assert target.atom_ledger.mol_by_account() == before, (case_name, path)
                    assert len(target.atom_ledger.transitions) == transition_count, (case_name, path)
                continue
            try:
                capacity_result = (
                    capacity_sim._compute_capacity_coupling_shadow_impl(
                        capacity_equilibrium
                    )
                )
                if isinstance(capacity_result, CapacityShadowRefusal):
                    capacity_refusal = capacity_result
            except EvaporationFluxRefusal as exc:
                capacity_refusal = exc
                capacity_overlay = copy.deepcopy(
                    exc.diagnostic.get("vapour_batch_flux_overlay", {}) or {}
                )
            capacity_overlay = copy.deepcopy(
                getattr(
                    capacity_sim,
                    "_last_vapour_batch_flux_overlay",
                    {},
                )
                or capacity_overlay
            )
            capacity_surface = copy.deepcopy(
                getattr(capacity_sim, "_last_langmuir_surface_oxygen", {})
                or {}
            )
            capacity_availability = copy.deepcopy(
                getattr(capacity_sim, "_vapour_batch_hour_availability", {})
                or {}
            )
            assert (
                capacity_sim.atom_ledger.mol_by_account()
                == ledger_before_capacity
            )
            assert len(capacity_sim.atom_ledger.transitions) == (
                transitions_before_capacity
            )

            ledger_before_capacity = step_sim.atom_ledger.mol_by_account()
            transitions_before_capacity = len(step_sim.atom_ledger.transitions)
            live_flux = None
            live_refusal = None
            active_provider_path[0] = "live"
            try:
                live_flux = sim._calculate_evaporation(sim._get_equilibrium())
            except EvaporationFluxRefusal as exc:
                live_refusal = exc
            live_overlay = copy.deepcopy(
                getattr(sim, "_last_vapour_batch_flux_overlay", {}) or {}
            )
            live_surface = copy.deepcopy(
                getattr(sim, "_last_langmuir_surface_oxygen", {}) or {}
            )
            transition_start = len(step_sim.atom_ledger.transitions)
            active_provider_path[0] = "step"
            step_refusal = None
            step_capacity_result = None
            real_step_capacity = step_sim._compute_capacity_coupling_shadow

            def capture_step_capacity(equilibrium):
                nonlocal step_capacity_result
                active_provider_path[0] = "step_capacity"
                try:
                    step_capacity_result = real_step_capacity(equilibrium)
                    assert (
                        step_sim.atom_ledger.mol_by_account()
                        == ledger_before_capacity
                    )
                    assert len(step_sim.atom_ledger.transitions) == (
                        transitions_before_capacity
                    )
                    return step_capacity_result
                finally:
                    active_provider_path[0] = "step"

            step_sim._compute_capacity_coupling_shadow = capture_step_capacity
            try:
                step_sim.step()
            except EvaporationFluxRefusal as exc:
                step_refusal = exc
            step_overlay = copy.deepcopy(
                getattr(step_sim, "_last_vapour_batch_flux_overlay", {}) or {}
            )
            for transition in step_sim.atom_ledger.transitions[transition_start:]:
                if not transition.reason.startswith("evaporate_"):
                    continue
                species = transition.reason.removeprefix("evaporate_")
                for lot in transition.credits:
                    evaporated_amounts_by_species[species] = (
                        evaporated_amounts_by_species.get(species, 0.0)
                        + float(lot.species_kg.get(species, 0.0))
                    )

        if case_name == "provider_named_unavailable+resolved":
            def si_only_control_sim():
                control_equilibrium = copy.deepcopy(case_equilibrium)
                control_equilibrium.vapor_pressures_Pa = {
                    "Si": control_equilibrium.vapor_pressures_Pa["Si"]
                }
                source_species = getattr(
                    control_equilibrium, "vapor_pressures_source", None
                )
                if isinstance(source_species, Mapping):
                    control_equilibrium.vapor_pressures_source = {
                        "Si": source_species["Si"]
                    }
                control = matrix_simulator(control_equilibrium)
                selected_source_species = {"Si"}
                for key in (
                    "vapor_pressures_Pa",
                    "backend_vapor_pressures_Pa",
                    "vapor_pressure_numerator_provenance",
                ):
                    source = control._last_vapor_pressure_diagnostic.get(key)
                    if isinstance(source, Mapping):
                        control._last_vapor_pressure_diagnostic[key] = {
                            str(species): pressure
                            for species, pressure in source.items()
                            if str(species) in selected_source_species
                        }
                catalog = control.vapour_rail_catalog
                legacy_projection = catalog.legacy_view()
                for rows in legacy_projection.values():
                    if isinstance(rows, dict):
                        for species in tuple(rows):
                            if species != "Si":
                                rows.pop(species, None)
                control.vapour_rail_catalog = VapourRailCatalog(
                    species={"Si": catalog.species["Si"]},
                    legacy_projection=legacy_projection,
                    request_rules=tuple(
                        rule
                        for rule in catalog.request_rules
                        if rule.species_id == "Si"
                    ),
                    catalog_payload=control.vapor_pressure_catalog_data,
                )
                include_explicit_zero_si_holdup(control)
                control._freeze_gate_enabled = lambda: False
                control._cold_train_capacity_policy = lambda: (
                    capacity,
                    cold_train,
                )
                return control, control_equilibrium

            control_live_sim, control_live_equilibrium = si_only_control_sim()
            control_capacity_sim, control_capacity_equilibrium = (
                si_only_control_sim()
            )
            control_step_sim, _ = si_only_control_sim()
            control_live_flux = None
            control_capacity_result = None
            control_request_maps = []
            control_rates_by_path = {
                "capacity": [],
                "live": [],
                "step_capacity": [],
                "step": [],
            }
            control_si_transport_controls = {
                "capacity": [],
                "live": [],
                "step_capacity": [],
                "step": [],
            }
            active_control_provider_path = ["live"]
            from engines.builtin.evaporation_flux import (
                BuiltinEvaporationFluxProvider,
            )

            real_control_dispatch = BuiltinEvaporationFluxProvider.dispatch

            def dispatch_si_only_control(provider, request):
                controls = dict(request.control_inputs)
                requested = dict(
                    controls.get("vapour_batch_flux_pressures_Pa", {}) or {}
                )
                control_request_maps.append(set(requested))
                assert set(requested) == {"Si"}, requested
                control_si_transport_controls[
                    active_control_provider_path[0]
                ].append(
                    si_transport_control_signature(controls, request)
                )
                result = real_control_dispatch(provider, request)
                control_rates_by_path[
                    active_control_provider_path[0]
                ].append(dict(
                    (result.diagnostic or {}).get(
                        "evaporation_flux_kg_hr", {}
                    ) or {}
                ))
                return result

            real_control_capacity = (
                control_step_sim._compute_capacity_coupling_shadow
            )

            def capture_control_capacity(equilibrium):
                active_control_provider_path[0] = "step_capacity"
                try:
                    return real_control_capacity(equilibrium)
                finally:
                    active_control_provider_path[0] = "step"

            control_step_sim._compute_capacity_coupling_shadow = (
                capture_control_capacity
            )

            with pytest.MonkeyPatch.context() as control_patch:
                control_patch.setattr(
                    BuiltinEvaporationFluxProvider,
                    "dispatch",
                    dispatch_si_only_control,
                )
                try:
                    control_live_flux = (
                        control_live_sim._calculate_evaporation(
                            control_live_equilibrium
                        )
                    )
                except EvaporationFluxRefusal as exc:
                    raise AssertionError({
                        "control_live_refusal": exc.reason,
                        "diagnostic": exc.diagnostic,
                        "resolve_error": getattr(
                            control_live_sim,
                            "_last_vapour_batch_resolve_error",
                            {},
                        ),
                        "overlay": getattr(
                            control_live_sim,
                            "_last_vapour_batch_flux_overlay",
                            {},
                        ),
                    }) from exc
                active_control_provider_path[0] = "capacity"
                control_capacity_result = (
                    control_capacity_sim._compute_capacity_coupling_shadow_impl(
                        control_capacity_equilibrium
                    )
                )
                active_control_provider_path[0] = "step"
                control_step_sim.step()
            assert control_request_maps, case_name
            assert all(request == {"Si"} for request in control_request_maps), (
                case_name,
                control_request_maps,
            )
            expected_si_transport_conditions = (True, 100.0, 100.0, 0.0)
            for provider_path in (
                "capacity",
                "live",
                "step_capacity",
                "step",
            ):
                mixed_controls = mixed_si_transport_controls[provider_path]
                control_controls = control_si_transport_controls[provider_path]
                assert mixed_controls, (case_name, provider_path)
                assert control_controls, (case_name, provider_path)
                assert all(
                    (
                        signature[0],
                        signature[3],
                        signature[4],
                        signature[5],
                    ) == expected_si_transport_conditions
                    for signature in mixed_controls + control_controls
                ), (case_name, provider_path, mixed_controls, control_controls)
                assert mixed_controls[-1] == control_controls[-1], (
                    case_name,
                    provider_path,
                    mixed_controls[-1],
                    control_controls[-1],
                )
            assert live_flux.species_kg_hr["Si"] == pytest.approx(
                control_live_flux.species_kg_hr["Si"],
                rel=1e-12,
                abs=1e-15,
            ), (
                case_name,
                "live Si-only control mismatch",
                live_flux.species_kg_hr.get("Si"),
                control_live_flux.species_kg_hr.get("Si"),
                provider_pressure_maps_by_path["live"],
                provider_si_headspace_by_path["live"],
                mixed_si_transport_controls,
                control_si_transport_controls,
            )
            assert capacity_result.evaporation_flux_kg_hr["Si"] == pytest.approx(
                control_capacity_result.evaporation_flux_kg_hr["Si"],
                rel=1e-12,
                abs=1e-15,
            ), (
                case_name,
                "capacity Si-only control mismatch",
                capacity_result.evaporation_flux_kg_hr.get("Si"),
                control_capacity_result.evaporation_flux_kg_hr.get("Si"),
                provider_pressure_maps_by_path["capacity"],
                provider_rates_by_path["capacity"],
                provider_si_headspace_by_path["capacity"],
                mixed_si_transport_controls,
                control_si_transport_controls,
                control_request_maps,
                control_capacity_result.evaporation_flux_kg_hr,
                capacity_availability,
            )

        unavailable = {
            species
            for species, state in state_by_species.items()
            if state in {
                "unavailable_catalog",
                "unavailable_parent",
                "unavailable_transport",
                "provider_refusal",
                "provider_named_unavailable",
            }
        }
        if case_name == "selected_peer_omitted":
            unavailable.add("Na")
        zero_by_physics = set(zero_species_ids)
        assert (live_refusal is not None) is case_live_should_refuse, (
            case_name,
            {
                "live_requests": [
                    sorted(request)
                    for request in provider_request_maps_by_path["live"]
                ],
                "live_rates": provider_rates_by_path["live"],
                "live_resolve_error": getattr(
                    sim, "_last_vapour_batch_resolve_error", {}
                ),
                "live_channel_states": live_overlay.get(
                    "batch_channel_states", {}
                ),
                "live_unresolved": [
                    notice
                    for notice in live_overlay.get("notices", ())
                    if isinstance(notice, Mapping)
                    and notice.get("kind") == "vapour_batch_unresolved"
                ],
                "live_net_driving_force": live_overlay.get(
                    "net_driving_force_by_species", {}
                ),
                "live_surface": live_surface,
                "provider_statuses": provider_statuses,
            },
        )
        assert (capacity_refusal is not None) is case_capacity_should_refuse, case_name
        assert (step_refusal is not None) is case_step_should_refuse, case_name
        if case_live_should_refuse:
            assert live_refusal.reason == expected_refusal_reason, case_name
        if case_step_should_refuse:
            assert step_refusal.reason == expected_refusal_reason, case_name
        if case_name == "provider_named_unavailable+resolved":
            assert any(
                result["status"] == "ok"
                and result["missing_transport_parameters"].get("Fe", {}).get(
                    "status"
                ) == "unavailable"
                and result["missing_transport_parameters"]["Fe"].get(
                    "policy"
                ) == "fail_loud_missing_transport_parameters"
                for result in provider_statuses
            ), provider_statuses
            assert all(result["status"] == "ok" for result in provider_statuses)
            assert all(
                provider_rates_by_path[path][-1].get("Si", 0.0) > 0.0
                for path in ("capacity", "live", "step")
            ), provider_rates_by_path
            for path in ("capacity", "live", "step"):
                control_path = path
                assert control_rates_by_path[control_path], (
                    path,
                    control_request_maps,
                )
                assert provider_rates_by_path[path][-1].get(
                    "Si", 0.0
                ) == pytest.approx(
                    control_rates_by_path[control_path][-1].get("Si", 0.0),
                    rel=1e-12,
                    abs=1e-15,
                ), (
                    path,
                    provider_rates_by_path[path],
                    control_rates_by_path[control_path],
                )
            assert "Fe" in capacity_availability["restarted_unavailable_species"]
            assert "Fe" not in provider_request_maps_by_path["capacity"][-1]
            assert any(
                notice.get("kind")
                == "capacity_solve_excludes_unavailable_species"
                for notice in capacity_overlay.get("notices", ())
                if isinstance(notice, Mapping)
            )
            assert any(
                notice.get("kind") == "vapour_batch_unresolved"
                and notice.get("species") == "Fe"
                and "missing Chapman-Enskog transport parameters"
                in notice.get("reason", "")
                for notice in live_overlay.get("notices", ())
                if isinstance(notice, Mapping)
            ), live_overlay
        if case_name == "provider_global_refusal+resolved":
            assert type(capacity_refusal) is EvaporationFluxRefusal
            assert type(live_refusal) is EvaporationFluxRefusal
            assert type(step_refusal) is EvaporationFluxRefusal
            assert all(
                refusal.reason == "invalid_melt_surface_area_m2"
                for refusal in (capacity_refusal, live_refusal, step_refusal)
            )
            assert all(
                result["status"] == "refused"
                and result["reason"] == "invalid_melt_surface_area_m2"
                for result in provider_statuses
            ), provider_statuses
            refusal_overlay = capacity_refusal.diagnostic["vapour_batch_flux_overlay"]
            assert refusal_overlay["batch_channel_states"]["Fe"] == "refusal"
            assert refusal_overlay["batch_channel_refusal_codes"]["Fe"] == (
                "invalid_melt_surface_area_m2"
            )
        assert all(
            request_species
            for request_maps in provider_request_maps_by_path.values()
            for request_species in request_maps
        ), (case_name, provider_request_maps_by_path)
        for provider_path, request_maps in provider_request_maps_by_path.items():
            requestable_species = requestable_by_path[provider_path]
            if provider_path == "step":
                step_unavailable_at_dispatch = {
                    species
                    for species, state in state_by_species.items()
                    if state in {
                        "unavailable_catalog",
                        "unavailable_parent",
                        "unavailable_transport",
                        "provider_refusal",
                        "provider_named_unavailable",
                    }
                }
                if case_name == "selected_peer_omitted":
                    step_unavailable_at_dispatch.add("Na")
                if any(
                    state in {"resolved", "closure_proven_zero"}
                    for state in state_by_species.values()
                ):
                    # On rows that continue into live resolution, the
                    # parent's availability branches leave non-stoichiometric
                    # provider refusals requestable on the live path.
                    step_unavailable_at_dispatch.difference_update(
                        species
                        for species, state in state_by_species.items()
                        if state in {
                            "provider_refusal",
                            "provider_named_unavailable",
                        }
                    )
                if not request_maps:
                    notice_overlay = step_overlay
                    if case_step_should_refuse and step_refusal is not None:
                        refusal_overlay = step_refusal.diagnostic.get(
                            "vapour_batch_flux_overlay", {}
                        )
                        if isinstance(refusal_overlay, Mapping):
                            notice_overlay = refusal_overlay
                    step_notices = {
                        str(notice.get("species")): str(
                            notice.get("reason") or "unavailable"
                        )
                        for notice in notice_overlay.get("notices", ())
                        if isinstance(notice, Mapping)
                        and notice.get("kind") == "vapour_batch_unresolved"
                        and notice.get("species") is not None
                    }
                    reused_requestable = (
                        step_unavailable_at_dispatch
                        & requestable_by_path["step"]
                    )
                    expected_notice = {
                        species: (
                            "missing_evaporation_stoichiometry"
                            if state == "unavailable_parent"
                            else "invalid_evaporation_stoichiometry"
                            if state == "provider_refusal"
                            else "missing Chapman-Enskog transport parameters"
                            if state == "provider_named_unavailable"
                            else "provider_omitted_requested_species"
                        )
                        for species, state in state_by_species.items()
                        if species in reused_requestable
                    }
                    if case_name == "selected_peer_omitted":
                        expected_notice["Na"] = (
                            "provider_omitted_requested_species"
                        )
                    assert all(
                        step_notices.get(species, "").startswith(reason)
                        for species, reason in expected_notice.items()
                    ), (case_name, expected_notice, step_notices)
                requestable_species = frozenset(
                    set(requestable_species) - step_unavailable_at_dispatch
                )
            reopened_zero_species = set()
            step_partials = getattr(
                step_capacity_result, "partial_pressures_Pa", None
            )
            if (
                provider_path == "step"
                and not all_step_carriers_capped
                and isinstance(step_partials, Mapping)
            ):
                for species in zero_species_ids:
                    if step_partials.get(species) == 0.0:
                        # At vacuum the old cap proof cannot survive. The
                        # reopened carrier must enter live surface closure.
                        assert species in live_zero_surfaces, (case_name, species)
                        surface = live_zero_surfaces[species]
                        if surface.refusal_codes_by_species.get(
                            species
                        ) == LANGMUIR_SURFACE_OXYGEN_BALANCE_NOT_CLOSED:
                            # The fixture disables the redox buffer. A positive
                            # drive cannot authorize an unclosed flux price.
                            assert species not in surface.pressures_Pa
                            assert provider_states_by_path["step"][0][species] == "refusal"
                            continue
                        reopened_zero_species.add(species)
                requestable_species = frozenset(
                    set(requestable_species) | reopened_zero_species
                )
            if provider_path == "step":
                dispatch_expected = bool(requestable_species) and (
                    _step_dispatch_expected(
                        state_by_species, capacity_refusal=capacity_refusal
                    )
                )
            elif provider_path == "step_capacity":
                dispatch_expected = (
                    bool(requestable_species) and not all_step_carriers_capped
                )
            else:
                dispatch_expected = bool(requestable_species)
            assert bool(request_maps) is dispatch_expected, (
                case_name,
                provider_path,
                provider_request_maps_by_path,
                requestable_species,
                {
                    "channel_states": {
                        "capacity": capacity_overlay,
                        "live": live_overlay,
                        "step_capacity": step_overlay,
                        "step": step_overlay,
                    }[provider_path].get("batch_channel_states", {}),
                    "entry_channel_states": (
                        provider_channel_states_at_dispatch[provider_path][0]
                        if provider_channel_states_at_dispatch[provider_path]
                        else {}
                    ),
                    "entry_driving_forces": (
                        provider_driving_forces_at_dispatch[provider_path][0]
                        if provider_driving_forces_at_dispatch[provider_path]
                        else {}
                    ),
                    "driving_force": {
                        "capacity": capacity_overlay,
                        "live": live_overlay,
                        "step_capacity": step_overlay,
                        "step": step_overlay,
                    }[provider_path].get(
                        "net_driving_force_by_species", {}
                    ),
                    "surface": {
                        "capacity": capacity_surface,
                        "live": live_surface,
                        "step_capacity": getattr(
                            step_sim, "_last_langmuir_surface_oxygen", {}
                        ),
                        "step": getattr(
                            step_sim, "_last_langmuir_surface_oxygen", {}
                        ),
                    }[provider_path],
                },
            )
            if dispatch_expected:
                assert request_maps[0] == set(requestable_species), (
                    case_name,
                    provider_path,
                    request_maps,
                    requestable_species,
                )
                for species in reopened_zero_species:
                    assert step_partials[species] == 0.0, case_name
                    assert provider_states_by_path["step"][0].get(species) == (
                        "eligible"
                    ), (case_name, provider_states_by_path["step"])
                    assert species not in provider_driving_forces_by_path[
                        "step"
                    ][0], (case_name, provider_driving_forces_by_path["step"])
        if case_capacity_should_refuse:
            assert capacity_refusal.reason == expected_refusal_reason, case_name
        if expect_empty_live_dispatch:
            assert live_flux.species_kg_hr == {}, case_name
            for species, state in state_by_species.items():
                if state == "provider_refusal":
                    assert live_overlay["batch_channel_states"][species] == (
                        "refusal"
                    ), case_name
                    assert live_overlay["batch_channel_refusal_codes"][species] == (
                        "invalid_evaporation_stoichiometry"
                    ), case_name
        if case_name == "provider_refusal_sole_carrier":
            assert provider_request_maps_by_path["capacity"][0] == {"Fe"}
            assert capacity_refusal is not None
            assert (
                capacity_refusal.reason
                == "vapour_batch_no_debiting_pressure_outcome"
            )
            assert provider_statuses and provider_statuses[0]["status"] == "ok"
        if case_name == "selected_peer_omitted":
            assert all(
                "Na" not in rates
                for path_rates in provider_rates_by_path.values()
                for rates in path_rates
            ), provider_rates_by_path
            assert type(capacity_refusal) is EvaporationFluxRefusal
            assert capacity_refusal.reason == (
                "vapour_batch_no_debiting_pressure_outcome"
            )
            omitted_reason = "provider_omitted_requested_species"
            live_na_authority = live_flux.carrier_authority_by_species["Na"]
            assert live_na_authority.get("flux") == {
                "kind": "refusal",
                "code": omitted_reason,
                "detail": omitted_reason,
            }, live_na_authority
            capacity_refusal_overlay = (
                capacity_refusal.diagnostic.get(
                    "vapour_batch_flux_overlay", capacity_overlay
                )
                if isinstance(capacity_refusal, EvaporationFluxRefusal)
                else capacity_overlay
            )
            assert step_refusal is not None
            step_refusal_overlay = step_refusal.diagnostic["vapour_batch_flux_overlay"]
            for overlay in (
                live_overlay,
                capacity_refusal_overlay,
                step_refusal_overlay,
            ):
                assert any(
                    notice.get("kind") == "vapour_batch_unresolved"
                    and notice.get("species") == "Na"
                    and notice.get("reason") == omitted_reason
                    for notice in overlay.get("notices", ())
                    if isinstance(notice, Mapping)
                ), (case_name, overlay)
                assert overlay.get("batch_channel_states", {}).get(
                    "Na"
                ) == "refusal", (case_name, overlay)
                assert overlay.get("batch_channel_refusal_codes", {}).get(
                    "Na"
                ) == omitted_reason, (case_name, overlay)
            live_notices = {
                str(notice.get("species"))
                for notice in live_overlay.get("notices", ())
                if isinstance(notice, Mapping)
                and notice.get("kind") == "vapour_batch_unresolved"
            }
            assert {"Fe", "Na"} <= live_notices, case_name

        excluded_booking_species = set(unavailable)
        booked_excluded_species = sorted(
            excluded_booking_species & set(evaporated_amounts_by_species)
        )
        assert not booked_excluded_species, (
            case_name,
            booked_excluded_species,
            {
                species: evaporated_amounts_by_species[species]
                for species in booked_excluded_species
            },
        )
        for zero_species in zero_by_physics:
            availability = capacity_availability
            assert zero_species in availability["member_species"], case_name
            assert zero_species in availability["admitted_member_species"], (
                case_name,
                {
                    "unavailable_reason": (
                        availability.get("unavailable_by_species") or {}
                    ).get(zero_species),
                    "unavailable_by_species": dict(
                        availability.get("unavailable_by_species") or {}
                    ),
                    "restarted_unavailable_species": tuple(
                        availability.get("restarted_unavailable_species", ())
                    ),
                    "late_unavailability_restart_used": availability.get(
                        "late_unavailability_restart_used"
                    ),
                    "transport_eligibility": (
                        availability.get("transport_eligibility_by_species")
                        or {}
                    ).get(zero_species),
                    "channel_state": (
                        capacity_overlay.get("batch_channel_states") or {}
                    ).get(zero_species),
                    "driving_force": (
                        capacity_overlay.get("net_driving_force_by_species")
                        or {}
                    ).get(zero_species),
                    "surface": {
                        key: capacity_surface.get(key)
                        for key in (
                            "applied",
                            "surface_pO2_bar",
                            "refused_species",
                            "refusal_codes_by_species",
                            "warning",
                        )
                    },
                    "admitted": availability["admitted_member_species"],
                },
            )
            step_availability = step_sim._vapour_batch_hour_availability
            assert zero_species in step_availability["member_species"], (
                case_name,
                step_availability,
            )
            assert zero_species in step_availability["admitted_member_species"], (
                case_name,
                step_availability,
            )
            capacity_trials = list(zip(
                provider_states_by_path["capacity"],
                provider_rates_by_path["capacity"],
            ))
            assert len(provider_states_by_path["capacity"]) == len(
                provider_rates_by_path["capacity"]
            ), (case_name, provider_states_by_path, provider_rates_by_path)
            # A valid proof may short-circuit before provider dispatch. When a
            # trial does dispatch with the proof, its resolved rate is zero.
            for states, rates in capacity_trials:
                if states.get(zero_species) == "zero_by_physics":
                    assert rates.get(zero_species, 0.0) == 0.0, (
                        case_name,
                        zero_species,
                        states,
                        rates,
                        {
                            "excluded_and_booked": sorted(
                                excluded_booking_species
                                & set(evaporated_amounts_by_species)
                            ),
                            "booked_amounts_by_species": dict(sorted(
                                evaporated_amounts_by_species.items()
                            )),
                        },
                    )
            capacity_zero_state = (
                capacity_overlay.get("batch_channel_states") or {}
            ).get(zero_species)
            assert capacity_zero_state in {"zero_by_physics", "eligible"}, (
                case_name,
                capacity_zero_state,
                capacity_overlay,
            )
            if capacity_zero_state == "zero_by_physics":
                assert capacity_result.evaporation_flux_kg_hr.get(
                    zero_species, 0.0
                ) == 0.0, (
                    case_name,
                    capacity_result.evaporation_flux_kg_hr,
                    {
                        "excluded_and_booked": sorted(
                            excluded_booking_species
                            & set(evaporated_amounts_by_species)
                        ),
                        "booked_amounts_by_species": dict(sorted(
                            evaporated_amounts_by_species.items()
                        )),
                    },
                )
            if (
                step_overlay.get("batch_channel_states") or {}
            ).get(zero_species) == "zero_by_physics":
                assert evaporated_amounts_by_species.get(
                    zero_species, 0.0
                ) == 0.0, (
                    case_name,
                    zero_species,
                    evaporated_amounts_by_species.get(zero_species, 0.0),
                    {
                        "excluded_and_booked": sorted(
                            excluded_booking_species
                            & set(evaporated_amounts_by_species)
                        ),
                        "booked_amounts_by_species": dict(sorted(
                            evaporated_amounts_by_species.items()
                        )),
                    },
                )

        if "provider_refusal" in state_by_species.values():
            refused_species_ids = {
                species
                for species, state in state_by_species.items()
                if state == "provider_refusal"
            }
            for refused_species in refused_species_ids:
                assert any(
                    (refused.get("invalid_stoich_by_species") or {}).get(
                        refused_species
                    )
                    for refused in provider_statuses
                ), (case_name, refused_species, provider_statuses)
            refused_species = next(iter(refused_species_ids))
            assert provider_request_maps, case_name
            first_refusal_request = next(
                index
                for index, request_species in enumerate(provider_request_maps)
                if refused_species in request_species
            )
            remaining_resolved_peer = any(
                species != refused_species and state == "resolved"
                for species, state in state_by_species.items()
            )
            if remaining_resolved_peer:
                assert any(
                    refused_species not in request_species
                    for request_species in provider_request_maps[
                        first_refusal_request + 1:
                    ]
                ), (case_name, provider_request_maps)
                assert any(
                    refused_species in publication
                    for publication in closure_publications
                ), (case_name, closure_publications)
            elif case_capacity_should_refuse:
                assert capacity_refusal is not None, case_name
                assert capacity_refusal.reason == expected_refusal_reason, case_name
            else:
                assert live_flux is not None, case_name
                assert capacity_result is not None, case_name
        if "unavailable_parent" in state_by_species.values():
            parent_species = {
                species
                for species, state in state_by_species.items()
                if state == "unavailable_parent"
            }
            for host, provider_path in (
                (capacity_sim, "capacity"),
                (sim, "live"),
                (step_sim, "step_capacity"),
                (step_sim, "step"),
            ):
                publications = closure_publications_by_host.get(
                    (id(host), provider_path), []
                )
                assert publications, (case_name, id(host))
                before_removal = publications_before_parent_removal.get(
                    (id(host), provider_path), 0
                )
                if host is not step_sim or provider_path != "step":
                    assert before_removal > 0, (case_name, provider_path)
                assert all(
                    parent_species.issubset(publication)
                    for publication in publications[:before_removal]
                ), (case_name, provider_path, publications)
                assert all(
                    parent_species.isdisjoint(publication)
                    for publication in publications[before_removal:]
                ), (case_name, provider_path, publications)
                availability = (
                    capacity_availability
                    if host is capacity_sim and provider_path == "capacity"
                    else getattr(
                        host, "_vapour_batch_hour_availability", {}
                    ) or {}
                )
                restarted = set(
                    availability.get("restarted_unavailable_species", ())
                )
                if host is sim:
                    assert parent_species.isdisjoint(restarted), (
                        case_name,
                        restarted,
                    )
                elif any(
                    parent_species.intersection(request_species)
                    for request_species in provider_request_maps_by_path[
                        provider_path
                    ]
                ):
                    # Restart is required when the parent was admitted to a
                    # provider request before its late unavailability.
                    assert parent_species <= restarted, (
                        case_name,
                        restarted,
                    )
            if len(parent_species) < len(state_by_species):
                assert len(provider_request_maps_by_path["live"]) == (
                    1 if _provider_requestable_species(state_by_species) else 0
                ), (
                    case_name,
                    provider_request_maps_by_path,
                )
                assert bool(provider_request_maps_by_path["step"]) is (
                    _step_dispatch_expected(
                        state_by_species, capacity_refusal=capacity_refusal
                    )
                ), (
                    case_name,
                    provider_request_maps_by_path,
                )
            if len(parent_species) == len(state_by_species):
                assert case_capacity_should_refuse, case_name
                assert capacity_refusal is not None, case_name
            assert len(provider_stoich_memberships) == len(provider_request_maps)
            assert len(provider_unavailable_snapshots) == len(provider_request_maps)
            if provider_request_maps_by_path["capacity"]:
                assert any(
                    path == "capacity"
                    and parent_species.intersection(unavailable)
                    for path, unavailable in provider_unavailable_snapshots
                ), (case_name, provider_unavailable_snapshots)
            assert all(
                parent_species.isdisjoint(request_species)
                and parent_species.isdisjoint(stoich_members)
                for request_species, stoich_members, unavailable in zip(
                    provider_request_maps,
                    provider_stoich_memberships,
                    provider_unavailable_snapshots,
                )
                if parent_species.intersection(unavailable[1])
            ), (
                case_name,
                provider_request_maps,
                provider_stoich_memberships,
                provider_unavailable_snapshots,
            )
        if case_capacity_should_refuse:
            if "provider_global_refusal" in active_states:
                if case_live_should_refuse:
                    live_refusal_overlay = live_refusal.diagnostic.get(
                        "vapour_batch_flux_overlay"
                    )
                    assert isinstance(live_refusal_overlay, Mapping), (
                        live_refusal.diagnostic
                    )
                    assert live_refusal_overlay == live_overlay, (
                        live_refusal_overlay,
                        live_overlay,
                    )
                    live_rates_by_case[case_name] = {}
            else:
                refusal_overlay = capacity_overlay
                refused_species = {
                    str(notice.get("species"))
                    for notice in refusal_overlay.get("notices", ())
                    if isinstance(notice, dict)
                    and notice.get("kind") == "vapour_batch_unresolved"
                }
                assert unavailable == refused_species.intersection(state_by_species), (
                    case_name,
                    refusal_overlay,
                )
                assert not any(
                    notice.get("kind")
                    == "capacity_solve_excludes_unavailable_species"
                    for notice in refusal_overlay.get("notices", ())
                    if isinstance(notice, dict)
                ), case_name
                if case_live_should_refuse:
                    live_refusal_overlay = live_refusal.diagnostic[
                        "vapour_batch_flux_overlay"
                    ]
                    live_noticed = {
                        str(notice.get("species"))
                        for notice in live_refusal_overlay.get("notices", ())
                        if isinstance(notice, dict)
                        and notice.get("kind") == "vapour_batch_unresolved"
                    }
                    assert unavailable == live_noticed.intersection(state_by_species), (
                        case_name,
                        live_refusal_overlay,
                    )
                    live_rates_by_case[case_name] = {}
                else:
                    assert isinstance(live_flux, EvaporationFlux), case_name
                    assert unavailable.isdisjoint(live_flux.species_kg_hr), case_name
                    live_rates_by_case[case_name] = dict(live_flux.species_kg_hr)
            capacity_rates_by_case[case_name] = {}
            capacity_partials_by_case[case_name] = {}
            continue

        assert isinstance(live_flux, EvaporationFlux), case_name
        assert isinstance(capacity_result, CapacityShadowResult), case_name
        if case_name == "unavailable_transport+resolved":
            assert "Fe" not in live_surface.get("refused_species", {}), case_name
            assert sim._vapour_batch_hour_availability[
                "unavailable_by_species"
            ].get("Fe") == "missing_transport_parameters_possible_continuum"
            assert any(
                notice.get("kind") == "vapour_batch_unresolved"
                and notice.get("species") == "Fe"
                and notice.get("reason")
                == "missing_transport_parameters_possible_continuum"
                for notice in live_overlay.get("notices", ())
                if isinstance(notice, dict)
            ), case_name
            assert all(
                "Fe" not in publication
                for publication in closure_publications
            ), (case_name, closure_publications)
        if "closure_proven_zero" in state_by_species.values():
            assert capacity_surface.get("applied") is True, (
                case_name,
                capacity_surface,
            )
            assert live_surface.get("applied") is True, (
                case_name,
                live_surface,
            )
            assert closure_publications, (case_name, closure_publications)
            assert zero_by_physics.issubset(closure_publications[0]), (
                case_name,
                closure_publications,
            )
            # Provider stoichiometry follows the current trial request. The
            # frozen admission assertion above owns Picard solve membership.
            if requestable_by_path["capacity"]:
                assert provider_stoich_memberships, (
                    case_name,
                    provider_stoich_memberships,
                )
                assert provider_request_maps, (case_name, provider_request_maps)
                assert provider_request_maps_by_path["capacity"], (
                    case_name,
                    provider_request_maps_by_path,
                )
                assert provider_states_by_path["capacity"], (
                    case_name,
                    provider_states_by_path,
                )
            else:
                assert all(
                    not requests
                    for requests in provider_request_maps_by_path.values()
                ), (case_name, provider_request_maps_by_path)
            for provider_path, requests in provider_request_maps_by_path.items():
                if provider_path == "step":
                    continue
                states_by_request = provider_states_by_path[provider_path]
                assert len(states_by_request) == len(requests), (
                    case_name,
                    provider_path,
                    requests,
                    states_by_request,
                )
                assert all(
                    state.get(zero_species) != "zero_by_physics"
                    or zero_species not in request
                    for request, state in zip(requests, states_by_request)
                    for zero_species in zero_by_physics
                ), (
                    case_name,
                    provider_path,
                    requests,
                    states_by_request,
                    provider_driving_forces_by_path[provider_path],
                )
            assert len(provider_request_maps_by_path["live"]) == len(
                provider_rates_by_path["live"]
            ), (case_name, provider_request_maps_by_path, provider_rates_by_path)
            for request_species, rates in zip(
                provider_request_maps_by_path["live"],
                provider_rates_by_path["live"],
            ):
                for zero_species in zero_by_physics.intersection(
                    request_species
                ):
                    assert rates.get(zero_species, 0.0) == 0.0, (
                        case_name,
                        zero_species,
                        request_species,
                        rates,
                    )
            for request_species, channel_states, driving_forces in zip(
                provider_request_maps_by_path["live"],
                provider_channel_states_at_dispatch["live"],
                provider_driving_forces_at_dispatch["live"],
            ):
                for zero_species in zero_by_physics.intersection(
                    request_species
                ):
                    if channel_states.get(zero_species) == "zero_by_physics":
                        pytest.fail(
                            (
                                case_name,
                                "live requested a carrier already cap-proven zero",
                                zero_species,
                                driving_forces.get(zero_species),
                            )
                        )
            if _provider_requestable_species(state_by_species):
                assert provider_request_maps_by_path["live"], (
                    case_name,
                    provider_request_maps_by_path,
                )
            else:
                assert set(live_flux.species_kg_hr) <= zero_by_physics, (
                    case_name,
                    live_flux.species_kg_hr,
                )
            assert all(
                live_flux.species_kg_hr.get(species, 0.0) == 0.0
                for species in zero_by_physics
            ), (case_name, live_flux.species_kg_hr)
            if (
                "unavailable_parent" in state_by_species.values()
                and zero_species is not None
            ):
                unavailable_parent_cap_proven_cases.add(case_name)
                proof = live_overlay.get(
                    "net_driving_force_by_species", {}
                ).get(zero_species)
                assert proof is not None, (case_name, live_overlay)
                assert proof.get("driving_force_sign") == "non_positive", (
                    case_name,
                    proof,
                )
                assert live_overlay.get("batch_channel_states", {}).get(
                    zero_species
                ) == "zero_by_physics", (case_name, live_overlay)
                assert all(
                    zero_species not in request
                    for request in provider_request_maps_by_path["live"]
                ), (case_name, provider_request_maps_by_path)
        if state_by_species and all(
            state == "closure_proven_zero"
            for state in state_by_species.values()
        ):
            assert all(
                not requests
                for requests in provider_request_maps_by_path.values()
            ), (case_name, provider_request_maps_by_path)
            assert not evaporated_amounts_by_species, (
                case_name,
                evaporated_amounts_by_species,
            )
            step_diagnostic = step_sim._last_evaporation_flux_diagnostic
            assert step_diagnostic.get("reason") == (
                "vapour_batch_all_channels_non_debiting"
            ), step_diagnostic
            assert step_diagnostic.get("evaporation_flux_kg_hr") == {}, (
                case_name,
                step_diagnostic,
            )
            assert step_diagnostic.get("vapour_batch"), (
                case_name,
                step_diagnostic,
            )
            channel_states = step_diagnostic.get("batch_channel_states", {})
            driving_forces = step_diagnostic.get(
                "net_driving_force_by_species", {}
            )
            assert channel_states == {
                species: "zero_by_physics" for species in state_by_species
            }, (
                case_name,
                channel_states,
            )
            assert all(
                driving_forces.get(species, {}).get("driving_force_sign")
                == "non_positive"
                and driving_forces[species].get("driving_force_Pa", 1.0) <= 0.0
                for species in state_by_species
            ), (case_name, driving_forces)
        live_rates_by_case[case_name] = dict(live_flux.species_kg_hr)
        capacity_rates_by_case[case_name] = dict(
            capacity_result.evaporation_flux_kg_hr
        )
        capacity_partials_by_case[case_name] = dict(
            capacity_result.partial_pressures_Pa
        )
        live_outcome_overlay = (
            live_refusal.diagnostic["vapour_batch_flux_overlay"]
            if live_refusal is not None
            else live_overlay
        ) or {}
        if case_name == "closure_proven_zero+resolved":
            assert provider_request_maps_by_path["live"][0] == {"SiO"}
            live_cap_proof = live_outcome_overlay[
                "net_driving_force_by_species"
            ]["Fe"]
            assert live_cap_proof["driving_force_sign"] == "non_positive"
            assert live_outcome_overlay["batch_channel_states"]["Fe"] == (
                "zero_by_physics"
            )
            assert live_flux.carrier_authority_by_species["Fe"]["pressure"] == {
                "kind": "zero_by_physics",
                "evidence_ref": "non_positive_capped_net_driving_force",
            }
        capacity_outcome_overlay = (
            capacity_refusal.diagnostic["vapour_batch_flux_overlay"]
            if capacity_refusal is not None
            else capacity_overlay
        ) or {}
        for overlay in (live_outcome_overlay, capacity_outcome_overlay):
            notices = [
                notice
                for notice in overlay.get("notices", ())
                if isinstance(notice, dict)
                and notice.get("kind") == "vapour_batch_unresolved"
            ]
            unavailable_noticed = {
                str(notice.get("species")) for notice in notices
            }
            assert unavailable == unavailable_noticed.intersection(
                state_by_species
            ), (case_name, overlay)
            for species in zero_by_physics:
                assert species not in unavailable_noticed
        capacity_channel_states = (
            capacity_outcome_overlay.get("batch_channel_states") or {}
        )
        for species in zero_by_physics:
            assert capacity_channel_states.get(species) in {
                "zero_by_physics",
                "eligible",
            }, (case_name, capacity_channel_states)

        live_flux_species = set(live_flux.species_kg_hr)
        assert unavailable.isdisjoint(live_flux_species), case_name
        for species, state in state_by_species.items():
            if state == "resolved":
                assert live_flux.species_kg_hr.get(species, 0.0) > 0.0, case_name
                assert capacity_result.evaporation_flux_kg_hr.get(species, 0.0) > 0.0, case_name
                assert live_overlay["selected_runtime_pa_by_species"][species] > 0.0, case_name
            elif species in unavailable:
                assert species not in live_flux_species, case_name
                assert species not in capacity_result.evaporation_flux_kg_hr, case_name

        if baseline_capacity_rates is None and all(
            state == "resolved" for state in state_by_species.values()
        ):
            baseline_capacity_rates = dict(
                capacity_result.evaporation_flux_kg_hr
            )
            baseline_capacity_partials = dict(
                capacity_result.partial_pressures_Pa
            )
        elif baseline_capacity_rates is not None:
            for species, state in state_by_species.items():
                peer = next(
                    item for item in state_by_species if item != species
                )
                if (
                    species in unavailable
                    and state_by_species[peer] == "resolved"
                ):
                    assert baseline_capacity_rates.get(species, 0.0) > 0.0, (
                        "the full-capacity comparator must supply the excluded "
                        "species at positive flux",
                        case_name,
                        species,
                    )
                    assert capacity_result.evaporation_flux_kg_hr.get(peer, 0.0) + 1e-12 >= (
                        baseline_capacity_rates.get(peer, 0.0)
                    ), (case_name, peer)

        bounds = [
            notice
            for notice in capacity_outcome_overlay.get("notices", ())
            if isinstance(notice, dict)
            and notice.get("kind") == "capacity_solve_excludes_unavailable_species"
        ]
        capacity_unavailable = {
            str(notice.get("species")): str(notice.get("reason"))
            for notice in capacity_outcome_overlay.get("notices", ())
            if isinstance(notice, dict)
            and notice.get("kind") == "vapour_batch_unresolved"
            and notice.get("species") is not None
        }
        assert unavailable.issubset(capacity_unavailable), case_name
        assert len(bounds) == int(bool(capacity_unavailable)), case_name
        if capacity_unavailable:
            bound = bounds[0]
            assert bound["excluded_species"] == [
                {"species": species, "reason": reason}
                for species, reason in sorted(capacity_unavailable.items())
            ], case_name
            assert bound["bound_direction"] == {
                "resolved_fluxes": "upper",
                "headspace_pressure": "lower",
            }

        for species, state in state_by_species.items():
            if state == "not_requested":
                batch = getattr(sim, "_last_vapour_batch", None)
                assert batch is not None, (case_name, sim._last_vapour_batch)
                assert species not in batch.requested_species_ids, case_name

    assert unavailable_parent_cap_proven_cases == {
        "closure_proven_zero+unavailable_parent",
        "unavailable_parent+closure_proven_zero",
    }

    for case_name, state_by_species in cases:
        unavailable = {
            species
            for species, state in state_by_species.items()
            if state in {
                "unavailable_catalog",
                "unavailable_parent",
                "unavailable_transport",
                "provider_refusal",
                "provider_named_unavailable",
            }
        }
        if len(unavailable) != 1:
            continue
        excluded_species = next(iter(unavailable))
        peer = next(
            (item for item in state_by_species if item != excluded_species),
            None,
        )
        if peer is None or state_by_species[peer] != "resolved":
            continue
        baseline_case = (
            "resolved+not_requested"
            if peer == "Fe"
            else "not_requested+resolved"
        )
        # This row raises the provider pressure to make the peer's nonzero
        # flux observable while removing Fe's transport parameters.
        if state_by_species[excluded_species] != "provider_named_unavailable":
            assert live_rates_by_case[case_name].get(peer, 0.0) == pytest.approx(
                live_rates_by_case[baseline_case].get(peer, 0.0),
                rel=1e-12,
                abs=1e-15,
            ), (case_name, peer)
        assert sum(capacity_partials_by_case[case_name].values()) <= (
            sum(baseline_capacity_partials.values()) + 1e-9
        ), case_name
        if state_by_species[excluded_species] != "provider_named_unavailable":
            assert capacity_rates_by_case[case_name].get(peer, 0.0) == pytest.approx(
                capacity_rates_by_case[baseline_case].get(peer, 0.0),
                rel=1e-12,
                abs=1e-15,
            ), (case_name, peer)

    # The exact source id set normally feeds both PRE-RG activation and the
    # selector, so the seam-gap combination cannot arise through the public
    # builder. Exercise the narrowest real selector with the real catalog batch
    # and one omitted source value; the published peer pressure must survive.
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim._last_vapor_pressure_diagnostic = copy.deepcopy(vapor_pressure_diagnostic)
    from simulator.evaporation import _pre_rg_effective_pressure_source

    full_source = _pre_rg_effective_pressure_source(
        sim.vapor_pressures,
        equilibrium,
    )
    assert {"Fe", "Si"} <= full_source.species_ids
    silicon_pressure = full_source.pressure_pa("Si")
    assert silicon_pressure is not None
    batch = sim._resolve_evaporation_vapour_batch(
        equilibrium,
        temperature_K=equilibrium.temperature_C + 273.15,
        effective_pressure_source=full_source,
    )
    assert batch is not None
    assert {"Fe", "Si"} <= batch.flux_active_species_ids
    partial_pressures, seam_overlay = flux_pressures_from_batch(
        batch,
        effective_pressure_source=EffectivePressureSource(
            PRE_RG_EFFECTIVE_PRESSURE_SOURCE_ID,
            {"Si": silicon_pressure},
        ),
    )
    assert {
        species: pressure
        for species, pressure in partial_pressures.items()
        if species in species_ids
    } == {"Si": silicon_pressure}
    assert {
        species
        for species in seam_overlay["unresolved_missing_effective_pressure_species"]
        if species in species_ids
    } == {"Fe"}
    assert seam_overlay["batch_channel_states"]["Si"] == "eligible"
    assert seam_overlay["batch_channel_states"]["Fe"] == (
        TYPED_FAILURE_EFFECTIVE_PRESSURE_SPECIES_SET_MISMATCH
    )
def test_catalog_zero_comes_from_ferric_only_feedstock_composition():
    feedstocks = _load_yaml("feedstocks.yaml")
    feedstock = feedstocks["lunar_mare_low_ti"]
    composition = feedstock["composition_wt_pct"]
    feo_weight_pct = composition["FeO"]
    formula_registry = _real_capacity_sim().species_formula_registry
    feo_molar_mass = resolve_species_formula(
        "FeO", formula_registry
    ).molar_mass_g_per_mol()
    fe2o3_molar_mass = resolve_species_formula(
        "Fe2O3", formula_registry
    ).molar_mass_g_per_mol()
    # The source row reports total Fe as FeO. Use a test-only all-ferric split
    # with explicit synthetic provenance; do not change the YAML source.
    composition["FeO"] = 0.0
    composition["Fe2O3"] = (
        feo_weight_pct * fe2o3_molar_mass / (2.0 * feo_molar_mass)
    )
    feedstock["composition_basis"] = {
        oxide: {
            "method": "synthetic all-ferric test split",
            "source": "tests/test_capacity_coupling.py",
        }
        for oxide in ("FeO", "Fe2O3")
    }
    sim = _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        feedstocks,
        _load_yaml("setpoints.yaml"),
    )
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    flux = sim._calculate_evaporation(equilibrium)

    batch = sim._last_vapour_batch
    assert batch is not None
    # Catalog requests are exact-key: a feedstock with Fe only in Fe2O3
    # cannot produce a Fe/FeO channel, so its absent request is the proof.
    assert "Fe" not in batch.requested_species_ids
    assert "Fe" not in batch.channels_by_species
    availability = sim._vapour_batch_hour_availability
    assert "Fe" not in availability["member_species"]
    assert "Fe" not in availability["admitted_member_species"]
    assert "Fe" not in sim._vapour_batch_hour_availability[
        "transport_eligibility_by_species"
    ]
    assert "Fe" not in flux.species_kg_hr
    assert flux.species_kg_hr["Na"] > 0.0


def test_live_provider_missing_mass_is_species_local(monkeypatch):
    from engines.builtin.evaporation_flux import (
        BuiltinEvaporationFluxProvider,
    )
    from simulator.state import MOLAR_MASS

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch
    dispatch_species = []

    def fail_fe_mass_inside_real_provider(provider, request):
        controls = dict(request.control_inputs)
        requested = set(
            controls.get("vapour_batch_flux_pressures_Pa", {}) or {}
        )
        dispatch_species.append(requested)
        if len(dispatch_species) == 1 and {"Fe", "Si"} <= requested:
            masses = dict(controls.get("molar_mass_kg_mol", {}) or {})
            assert masses.get("Fe") is not None
            masses.pop("Fe")
            controls["molar_mass_kg_mol"] = masses
            monkeypatch.delitem(MOLAR_MASS, "Fe", raising=False)
            return real_dispatch(
                provider,
                replace(request, control_inputs=controls),
            )
        return real_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider,
        "dispatch",
        fail_fe_mass_inside_real_provider,
    )
    flux = sim._calculate_evaporation(equilibrium)

    assert len(dispatch_species) == 1
    assert "Fe" in dispatch_species[0]
    assert "Si" in dispatch_species[0]
    assert isinstance(flux, EvaporationFlux)
    assert flux.species_kg_hr["Si"] > 0.0
    assert "Fe" not in flux.species_kg_hr
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "missing_molar_mass"
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
    )


def test_live_late_parent_failure_keeps_peer_without_restart(monkeypatch):
    from simulator.chemistry.kernel import ChemistryIntent

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    real_resolve = sim._resolve_evaporation_batch_flux_state
    resolver_calls = []
    real_dispatch = sim._dispatch_only
    dispatch_calls = []

    def count_dispatch(intent, **kwargs):
        if intent == ChemistryIntent.EVAPORATION_FLUX:
            dispatch_calls.append(intent)
        return real_dispatch(intent, **kwargs)

    monkeypatch.setattr(sim, "_dispatch_only", count_dispatch)

    def count_resolve(*args, **kwargs):
        resolver_calls.append(None)
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(
        sim, "_resolve_evaporation_batch_flux_state", count_resolve
    )
    real_aux_builder = sim._build_evaporation_aux_maps
    aux_species = []

    def remove_fe_parent_at_aux_build(species_pressures):
        aux_species.append(set(species_pressures))
        if len(aux_species) == 1:
            sim.vapor_pressures["metals"]["Fe"].pop("parent_oxide", None)
        return real_aux_builder(species_pressures)

    monkeypatch.setattr(
        sim, "_build_evaporation_aux_maps", remove_fe_parent_at_aux_build
    )
    flux = sim._calculate_evaporation(equilibrium)

    assert isinstance(flux, EvaporationFlux)
    assert len(resolver_calls) == 1
    assert len(aux_species) == 1
    assert len(dispatch_calls) == 1
    assert "Fe" in aux_species[0]
    assert flux.species_kg_hr["Si"] > 0.0
    assert "Fe" not in flux.species_kg_hr
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "missing_evaporation_stoichiometry"
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
    )
    assert not sim._vapour_batch_hour_availability.get(
        "restarted_unavailable_species"
    )


def test_invalid_stoich_provider_records_all_bad_channels_and_keeps_peer(
    monkeypatch,
):
    from simulator.chemistry.kernel import ChemistryIntent

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    real_dispatch = sim._dispatch_only
    dispatch_calls = []

    def invalid_fe_stoich_through_real_provider(
        intent, *, control_inputs, **kwargs
    ):
        if intent != ChemistryIntent.EVAPORATION_FLUX:
            return real_dispatch(
                intent, control_inputs=control_inputs, **kwargs
            )
        dispatch_calls.append(intent)
        controls = type(control_inputs)(
            control_inputs,
            transport_sidecar=getattr(control_inputs, "transport_sidecar", {}),
        )
        stoich_by_species = copy.deepcopy(controls["stoich_by_species"])
        assert {"Fe", "Si", "Na"} <= set(stoich_by_species)
        for species in ("Fe", "Si"):
            stoich_by_species[species]["oxide_per_product_kg"] = "invalid"
        controls["stoich_by_species"] = stoich_by_species
        series = dict(controls.get("evaporation_series_resistance", {}) or {})
        series["gas_resistance_enabled"] = True
        controls["evaporation_series_resistance"] = series
        return real_dispatch(
            intent, control_inputs=controls, **kwargs
        )

    monkeypatch.setattr(
        sim, "_dispatch_only", invalid_fe_stoich_through_real_provider
    )
    flux = sim._calculate_evaporation(equilibrium)

    assert isinstance(flux, EvaporationFlux)
    assert dispatch_calls
    assert flux.species_kg_hr["Na"] > 0.0
    assert "Fe" not in flux.species_kg_hr
    assert "Si" not in flux.species_kg_hr
    assert sim._last_evaporation_flux_diagnostic[
        "invalid_stoich_by_species"
    ] == {
        "Fe": "invalid_evaporation_stoichiometry",
        "Si": "invalid_evaporation_stoichiometry",
    }
    unresolved = {
        notice.get("species"): notice.get("reason")
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
        if isinstance(notice, Mapping)
        and notice.get("kind") == "vapour_batch_unresolved"
    }
    assert unresolved["Fe"] == "invalid_evaporation_stoichiometry"
    assert unresolved["Si"] == "invalid_evaporation_stoichiometry"


@pytest.mark.parametrize("path", ("live", "capacity"))
def test_invalid_stoich_is_frozen_before_first_capacity_or_live_dispatch(
    monkeypatch, path
):
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    for species in ("Fe", "Si"):
        row = sim.vapor_pressures["metals"][species]
        row["stoich_oxide_per_vapor"] = "invalid"
        row["stoich_O2_per_vapor"] = 0.0
    kernel_config = dict(sim.setpoints.get("chemistry_kernel", {}) or {})
    series_config = dict(
        kernel_config.get("evaporation_series_resistance", {}) or {}
    )
    series_config["gas_resistance_enabled"] = True
    kernel_config["evaporation_series_resistance"] = series_config
    sim.setpoints["chemistry_kernel"] = kernel_config
    if path == "capacity":
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        monkeypatch.setattr(
            sim,
            "_cold_train_capacity_policy",
            lambda: (FiniteCapacity(0.05), cold_train),
        )

    aux = sim._build_evaporation_aux_maps({"Fe": 1.0, "Si": 1.0, "Na": 1.0})
    assert aux.unavailable_by_species == {
        "Fe": "invalid_evaporation_stoichiometry",
        "Si": "invalid_evaporation_stoichiometry",
    }
    assert "Na" in aux.stoich_by_species

    resolved_batches = []
    real_resolve = sim._resolve_evaporation_batch_flux_state

    def capture_resolved_batch(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolved_batches.append(resolved[2])
        return resolved

    monkeypatch.setattr(
        sim, "_resolve_evaporation_batch_flux_state", capture_resolved_batch
    )
    dispatch_maps = []
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_real_dispatch(provider, request):
        dispatch_maps.append(dict(
            request.control_inputs.get("vapour_batch_flux_pressures_Pa", {})
            or {}
        ))
        return real_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider, "dispatch", capture_real_dispatch
    )
    if path == "capacity":
        result = sim._compute_capacity_coupling_shadow_impl(equilibrium)
        assert isinstance(result, CapacityShadowResult)
        assert result.evaporation_flux_kg_hr["Na"] > 0.0
    else:
        result = sim._calculate_evaporation(equilibrium)
        assert isinstance(result, EvaporationFlux)
        assert result.species_kg_hr["Na"] > 0.0

    batch = resolved_batches[0]
    assert batch is not None
    assert {"Fe", "Si", "Na"} <= set(batch.requested_species_ids)
    assert set(
        sim._vapour_batch_hour_availability["requested_catalog_species"]
    ) == set(batch.requested_species_ids)
    assert dispatch_maps
    assert {"Fe", "Si"}.isdisjoint(dispatch_maps[0])
    assert "Na" in dispatch_maps[0]
    assert all({"Fe", "Si"}.isdisjoint(request) for request in dispatch_maps)
    notices = {
        notice.get("species"): notice.get("reason")
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
        if isinstance(notice, Mapping)
        and notice.get("kind") == "vapour_batch_unresolved"
    }
    assert notices["Fe"] == "invalid_evaporation_stoichiometry"
    assert notices["Si"] == "invalid_evaporation_stoichiometry"
    if path == "capacity":
        assert not sim._vapour_batch_hour_availability.get(
            "restarted_unavailable_species"
        )


def test_langmuir_probe_uses_hkl_without_lj_at_free_molecular_pressure(
    monkeypatch,
):
    from simulator.condensation import (
        GAS_CONSTANT_J_MOL_K,
        _LENNARD_JONES_PARAMS,
    )
    from simulator.langmuir_surface_oxygen import (
        LangmuirTransport,
        _publisher_net_law_with_transport,
    )

    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
    transport = LangmuirTransport(
        temperature_K=1500.0,
        pipe_diameter_m=0.12,
        gas_temperature_K=1500.0,
        carrier_gas="N2",
        axial_stir_factor=0.0,
        radial_stir_factor=1.0,
        overhead_pressure_Pa=1.0e-9,
        gas_resistance_enabled=True,
        hkl_upper_bound_species=frozenset(),
        extrapolate_continuum=False,
        lennard_jones_parameters_by_species={},
        transport_eligibility_by_species={"Si": "unavailable"},
    )

    conductance, bulk = _publisher_net_law_with_transport(
        species="Si",
        alpha=0.5,
        molar_mass_kg_per_mol=0.028085,
        bulk=0.0,
        transport=transport,
    )

    # Free-molecular molar conductance is alpha/sqrt(2*pi*M*R*T).
    expected_conductance = 0.5 / math.sqrt(
        2.0 * math.pi * 0.028085 * GAS_CONSTANT_J_MOL_K * 1500.0
    )
    assert conductance == pytest.approx(expected_conductance, rel=1.0e-12)
    assert bulk == 0.0


def test_load_batch_clears_the_hourly_vapour_availability_cache():
    sim = _real_capacity_sim()
    feedstock_key = sim._batch_feedstock_key
    sim._vapour_batch_hour_availability = {
        "hour": 0,
        "member_species": ("Fe",),
        "admitted_member_species": (),
        "unavailable_by_species": {"Fe": "old-batch-exclusion"},
    }

    sim.load_batch(feedstock_key, mass_kg=1000.0)

    assert sim.melt.hour == 0
    assert sim._vapour_batch_hour_availability is None


def test_nonfinite_effective_pressure_is_unresolved_per_species():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    equilibrium.vapor_pressures_Pa["Fe"] = math.nan
    equilibrium.vapor_pressures_Pa["Na"] = 100.0
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(equilibrium.vapor_pressures_Pa)

    pressures, overlay, batch, error, _diagnostic, _source = (
        sim._resolve_evaporation_batch_flux_state(
            equilibrium,
            temperature_K=equilibrium.temperature_C + 273.15,
        )
    )

    assert not error
    assert batch is not None
    assert {"Fe", "Na"} <= batch.requested_species_ids
    assert "Fe" not in pressures
    assert pressures["Na"] > 0.0
    assert overlay["batch_channel_states"]["Na"] == "eligible"
    assert any(
        notice["kind"] == "vapour_batch_unresolved"
        and notice["species"] == "Fe"
        and notice["reason"] == "nonfinite_effective_pressure"
        for notice in overlay["notices"]
    )
    flux = sim._calculate_evaporation(equilibrium)
    assert flux.species_kg_hr.get("Na", 0.0) > 0.0


@pytest.mark.parametrize("path", ["live", "capacity"])
def test_negative_effective_pressure_is_unresolved_per_species(path, monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    pressures = {
        str(species): 0.0
        for species in equilibrium.vapor_pressures_Pa
    }
    pressures.update({"Fe": -1.0, "Na": 100.0})
    equilibrium.vapor_pressures_Pa.clear()
    equilibrium.vapor_pressures_Pa.update(pressures)
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(pressures)

    if path == "capacity":
        capacity = FiniteCapacity(0.05)
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        monkeypatch.setattr(
            sim,
            "_cold_train_capacity_policy",
            lambda: (capacity, cold_train),
        )
        result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
            sim, equilibrium
        )
        assert isinstance(result, CapacityShadowResult)
        rates = result.evaporation_flux_kg_hr
    else:
        result = sim._calculate_evaporation(equilibrium)
        rates = result.species_kg_hr

    assert rates.get("Na", 0.0) > 0.0
    assert "Fe" not in rates
    overlay = sim._last_vapour_batch_flux_overlay
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "negative_effective_pressure"
        for notice in overlay.get("notices", ())
        if isinstance(notice, dict)
    )


def test_capacity_bound_includes_requested_negative_pressure_exclusion(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    pressures = {
        str(species): 0.0
        for species in equilibrium.vapor_pressures_Pa
    }
    pressures.update({"Fe": -1.0, "Na": 100.0})
    equilibrium.vapor_pressures_Pa.clear()
    equilibrium.vapor_pressures_Pa.update(pressures)
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(pressures)
    capacity = FiniteCapacity(0.05)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    monkeypatch.setattr(
        sim, "_cold_train_capacity_policy", lambda: (capacity, cold_train)
    )

    result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
        sim, equilibrium
    )

    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr["Na"] > 0.0
    assert "Fe" not in result.evaporation_flux_kg_hr
    bound = next(
        notice
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
        if notice.get("kind") == "capacity_solve_excludes_unavailable_species"
    )
    assert bound["excluded_species"] == [
        {"species": "Cr2O3_gas", "reason": "missing_channel_contract"},
        {"species": "Fe", "reason": "negative_effective_pressure"},
    ]
    assert bound["bound_direction"] == {
        "resolved_fluxes": "upper",
        "headspace_pressure": "lower",
    }


def test_aux_map_missing_molar_mass_remains_fail_loud():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.vapor_pressures["metals"]["Unobtainium"] = {
        "parent_oxide": "Na2O",
    }

    with pytest.raises(AccountingError, match="Unobtainium.*molar_mass_g_mol"):
        sim._build_evaporation_aux_maps({
            "Na": 0.0,
            "Unobtainium": 0.0,
        })


@pytest.mark.parametrize("path", ["live", "capacity"])
def test_zero_pressure_eligible_peer_reaches_real_flux_provider(
    path,
    monkeypatch,
):
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.vapour_rail.instrumentation import CONTROL_FLUX_PRESSURES_KEY

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    assert {"Fe", "Na"} <= set(equilibrium.vapor_pressures_Pa)
    equilibrium.vapor_pressures_Pa.update({
        species: 0.0 for species in equilibrium.vapor_pressures_Pa
    })
    equilibrium.vapor_pressures_Pa["Na"] = math.nan
    provider_calls = []
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_real_provider(provider, request):
        result = real_dispatch(provider, request)
        provider_calls.append((
            dict(request.control_inputs[CONTROL_FLUX_PRESSURES_KEY]),
            dict(result.diagnostic or {}),
        ))
        return result

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider, "dispatch", capture_real_provider
    )
    if path == "live":
        flux = sim._calculate_evaporation(
            equilibrium,
            overhead_partials_override_Pa={},
        )
    else:
        capacity = FiniteCapacity(0.05)
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        monkeypatch.setattr(
            sim,
            "_cold_train_capacity_policy",
            lambda: (capacity, cold_train),
        )
        result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
            sim,
            equilibrium,
        )

    assert provider_calls
    assert any(
        pressures.get("Fe") == 0.0
        for pressures, _diagnostic in provider_calls
    )
    assert any(
        "Fe" in diagnostic.get("zero_net_evaporation_flux", {})
        for _pressures, diagnostic in provider_calls
    )
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Na"
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
    )
    if path == "live":
        assert flux.species_kg_hr == {}
    else:
        assert isinstance(result, CapacityShadowResult)
        assert result.evaporation_flux_kg_hr == {}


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


@pytest.mark.xdist_group("serial")
def test_excluding_unavailable_species_bounds_resolved_capacity_flux():
    from simulator.condensation import _LENNARD_JONES_PARAMS

    def new_simulator():
        sim = _real_capacity_sim()
        sim.start_campaign(CampaignPhase.C0)
        sim.melt.temperature_C = 1600.0
        capacity = FiniteCapacity(0.05)
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        sim._cold_train_capacity_policy = lambda: (capacity, cold_train)
        return sim

    def solve_capacity(*, exclude_si):
        sim = new_simulator()
        with pytest.MonkeyPatch.context() as local:
            if exclude_si:
                local.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
            equilibrium = sim._get_equilibrium()
            result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
                sim,
                equilibrium,
            )
            assert isinstance(result, CapacityShadowResult)
            if exclude_si:
                assert "Si" not in result.evaporation_flux_kg_hr
                overlay = sim._last_vapour_batch_flux_overlay
                exclusion = next(
                    notice
                    for notice in overlay["notices"]
                    if notice["kind"]
                    == "capacity_solve_excludes_unavailable_species"
                )
                assert exclusion["excluded_species"] == [
                    {"species": "Cr2O3_gas", "reason": "missing_channel_contract"},
                    {
                        "species": "Si",
                        "reason": "missing_transport_parameters_possible_continuum",
                    },
                ]
            return sim, result

    def run_live(*, exclude_si):
        sim = new_simulator()
        transitions_before = len(sim.atom_ledger.transitions)
        with pytest.MonkeyPatch.context() as local:
            if exclude_si:
                local.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)
            snapshot = sim.step()
        return sim, snapshot.evap_flux, sim.atom_ledger.transitions[
            transitions_before:
        ]

    excluded_sim, excluded = solve_capacity(exclude_si=True)
    _supplied_sim, supplied = solve_capacity(exclude_si=False)
    live_excluded_sim, live_excluded, live_transitions = run_live(
        exclude_si=True
    )
    _live_supplied_sim, live_supplied, _ = run_live(exclude_si=False)

    assert isinstance(excluded, CapacityShadowResult)
    assert isinstance(supplied, CapacityShadowResult)
    assert excluded.evaporation_flux_kg_hr["Na"] > 0.0
    assert supplied.evaporation_flux_kg_hr["Si"] > 0.0
    assert excluded.evaporation_flux_kg_hr["Na"] >= (
        supplied.evaporation_flux_kg_hr["Na"]
    )
    assert sum(excluded.partial_pressures_Pa.values()) <= sum(
        supplied.partial_pressures_Pa.values()
    )
    assert live_excluded.species_kg_hr["Na"] > 0.0
    assert live_excluded.species_kg_hr["Na"] >= live_supplied.species_kg_hr.get(
        "Na", 0.0
    )
    assert "Si" not in live_excluded.species_kg_hr
    assert not any(
        transition.reason == "evaporate_Si"
        for transition in live_transitions
    )
    live_exclusion = next(
        notice
        for notice in live_excluded_sim._last_vapour_batch_flux_overlay[
            "notices"
        ]
        if notice["kind"] == "vapour_batch_unresolved"
        and notice.get("species") == "Si"
    )
    assert live_exclusion["reason"] == (
        "missing_transport_parameters_possible_continuum"
    )
    excluded_flag = next(
        notice
        for notice in excluded_sim._last_vapour_batch_flux_overlay["notices"]
        if notice["kind"] == "capacity_solve_excludes_unavailable_species"
    )
    assert excluded_flag["excluded_species"] == [
        {"species": "Cr2O3_gas", "reason": "missing_channel_contract"},
        {
            "species": "Si",
            "reason": "missing_transport_parameters_possible_continuum",
        },
    ]


@pytest.mark.xdist_group("serial")
def test_disabled_gas_resistance_keeps_missing_lj_carrier_available(monkeypatch):
    from simulator.condensation import _LENNARD_JONES_PARAMS

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    kernel = sim.setpoints.setdefault("chemistry_kernel", {})
    kernel["evaporation_series_resistance"] = {
        "gas_resistance_enabled": False,
    }
    monkeypatch.delitem(_LENNARD_JONES_PARAMS, "Si", raising=False)

    equilibrium = sim._get_equilibrium()
    assert "Si" in equilibrium.vapor_pressures_Pa
    sim._calculate_evaporation(equilibrium)

    availability = sim._vapour_batch_hour_availability
    assert "Si" in availability["member_species"]
    assert "Si" in availability["admitted_member_species"]
    assert availability["transport_eligibility_by_species"]["Si"] == (
        "gas_resistance_disabled"
    )
    assert "Si" not in availability["unavailable_by_species"]
    assert not any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Si"
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
    )


@pytest.mark.xdist_group("serial")
def test_live_langmuir_and_provider_share_lj_collision_converter(monkeypatch):
    from simulator import condensation
    from simulator.environment import DEFAULT_VACUUM_FLOOR_BAR

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = math.log10(
        DEFAULT_VACUUM_FLOOR_BAR
    )
    sim._sync_oxygen_reservoir_mirror()
    sim._melt_redox_source_capacity_mol_per_ln_fO2 = (
        lambda **_kwargs: 0.0
    )
    fe_mass = resolve_species_formula(
        "Fe", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {"Fe": fe_mass},
        source="shared LJ conversion production-path pin",
        material_origin="feedstock",
    )
    sim._melt_headspace_composition_mbar = {"Fe": 0.001}
    equilibrium = sim._get_equilibrium()

    callers = []
    resolve_collision_parameters = (
        condensation._lennard_jones_collision_parameters
    )

    def record_collision_parameter_owner(*args, **kwargs):
        import sys

        callers.append(sys._getframe(1).f_code.co_name)
        return resolve_collision_parameters(*args, **kwargs)

    monkeypatch.setattr(
        condensation,
        "_lennard_jones_collision_parameters",
        record_collision_parameter_owner,
    )
    sim._calculate_evaporation(equilibrium)

    assert "_publisher_net_law_with_transport" in callers
    assert "dispatch" in callers
    assert "_series_resistance_evaporation_flux_kg_m2_s" in callers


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


def test_capacity_shadow_refuses_unresolved_vapour_before_empty_source_solve(
    monkeypatch,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim._cold_train_capacity_policy = lambda: (
        FiniteCapacity(1.0),
        SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        ),
    )
    sim._overhead_holdup_mol = lambda: {}
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    pressures = {"Fe": math.nan}
    equilibrium.vapor_pressures_Pa.clear()
    equilibrium.vapor_pressures_Pa.update(pressures)
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(pressures)

    def forbidden_controls(*_args, **_kwargs):
        pytest.fail("capacity path built controls for an unresolved source")

    def forbidden_solve(**_kwargs):
        pytest.fail("capacity path solved an empty vapour source")

    sim._evaporation_flux_control_inputs = forbidden_controls
    monkeypatch.setattr(capacity_coupling, "solve_capacity_shadow", forbidden_solve)

    with pytest.raises(EvaporationFluxRefusal) as refusal:
        PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
            sim,
            equilibrium,
        )

    assert refusal.value.reason == (
        "vapour_batch_no_debiting_pressure_outcome"
    )
    assert refusal.value.diagnostic["evaporation_flux_kg_hr"] == {}
    overlay = refusal.value.diagnostic["vapour_batch_flux_overlay"]
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "nonfinite_effective_pressure"
        for notice in overlay["notices"]
    )


@pytest.mark.parametrize(
    ("temperature_C", "liquid_fraction"),
    ((1600.0, 0.0), (1600.0, 1.0)),
)
def test_capacity_interpolation_provenance_precedes_cached_liquid_fraction(
    monkeypatch,
    temperature_C,
    liquid_fraction,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = temperature_C
    capacity = FiniteCapacity(1.0)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (capacity, cold_train),
    )
    sim._last_vapor_pressure_diagnostic = {
        "source": "served_not_executed",
        "served_from": {
            "source": "cached_interpolated",
            "interpolation_mode": "linear",
        },
    }

    cached_fraction_reads = []

    class InterpolatedEquilibrium:
        @property
        def liquid_fraction(self):
            cached_fraction_reads.append(True)
            return liquid_fraction

        def __init__(self):
            self.temperature_C = temperature_C
            self.status = "ok"
            self.vapor_pressures_Pa = {}
            self.activity_coefficients = {}
            self.vapor_pressures_source = {}
            self.diagnostics = {}

    equilibrium = InterpolatedEquilibrium()
    live_solves = []
    live_zero_liquid = SimpleNamespace(
        liquid_fraction=0.0,
        status="ok",
        diagnostics={},
        vapor_pressures_Pa={},
        vapor_pressures_source={},
        activity_coefficients={},
    )

    def record_live_solve(**kwargs):
        live_solves.append(dict(kwargs))
        return live_zero_liquid

    monkeypatch.setattr(sim, "_get_equilibrium", record_live_solve)
    result = sim._compute_capacity_coupling_shadow_impl(equilibrium)

    assert live_solves == [{"bypass_interpolation": True}]
    assert cached_fraction_reads == []
    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr is not None


@pytest.mark.parametrize("force_zero", [True, False], ids=["zero", "analytical-none"])
def test_zero_liquid_capacity_routes_interpolation_to_live_engine(monkeypatch, force_zero):
    sim = _real_capacity_sim()
    sim.melt.temperature_C = 300.0
    sim._last_vapor_pressure_diagnostic = {
        "source": "served_not_executed",
        "served_from": {"source": "cached_interpolated"},
        "activities": {"Fe": 0.5},
    }
    capacity = FiniteCapacity(1.0)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (capacity, cold_train),
    )
    monkeypatch.setattr(
        sim,
        "_headspace_bleed_conductance_kg_s",
        lambda **_kwargs: 1.0e6,
    )
    resolver_calls = []
    resolve_batch = sim._resolve_evaporation_batch_flux_state

    def record_resolver_call(*args, **kwargs):
        resolver_calls.append(args[0])
        return resolve_batch(*args, **kwargs)

    monkeypatch.setattr(
        sim, "_resolve_evaporation_batch_flux_state", record_resolver_call
    )
    real_live_solve = sim._get_equilibrium
    live_solves = []
    live_results = []

    def record_live_solve(**kwargs):
        live_solves.append(dict(kwargs))
        live = real_live_solve(**kwargs)
        if force_zero:
            live.liquid_fraction = 0.0
        else:
            assert live.liquid_fraction is None
        live_results.append(live)
        return live

    monkeypatch.setattr(sim, "_get_equilibrium", record_live_solve)

    class InterpolatedZeroLiquid:
        @property
        def liquid_fraction(self):
            raise AssertionError("zero-liquid guard read cached fraction")

        @property
        def vapor_pressures_Pa(self):
            raise AssertionError("zero-liquid guard read interpolated pressures")

        @property
        def vapor_pressures_source(self):
            raise AssertionError("zero-liquid guard read pressure provenance")

        @property
        def activity_coefficients(self):
            raise AssertionError("zero-liquid guard read interpolated activities")

        @property
        def diagnostics(self):
            raise AssertionError("zero-liquid guard read interpolation diagnostics")

    result = sim._compute_capacity_coupling_shadow_impl(
        InterpolatedZeroLiquid()
    )

    assert live_solves == [{"bypass_interpolation": True}]
    if force_zero:
        assert resolver_calls == []
    else:
        assert resolver_calls
        assert all(value is live_results[0] for value in resolver_calls)
    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr is not None


def test_zero_liquid_capacity_checks_retained_holdup_vessel_rating(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim.atom_ledger.load_external(
        "process.overhead_gas",
        {
            "Na": resolve_species_formula(
                "Na", sim.species_formula_registry
            ).molar_mass_kg_per_mol()
        },
        source="b1318 retained headspace fixture",
        material_origin="feedstock",
    )
    sim._headspace_bleed_conductance_kg_s = lambda **_kwargs: 0.0
    capacity = FiniteCapacity(1.0)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 0.5,
            "vessel_rating_Pa": 1.0,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (capacity, cold_train),
    )
    equilibrium = SimpleNamespace(
        liquid_fraction=0.0,
        temperature_C=1600.0,
        status="ok",
        vapor_pressures_Pa={},
        vapor_pressures_source={},
        activity_coefficients={},
        diagnostics={},
    )

    result = sim._compute_capacity_coupling_shadow_impl(equilibrium)

    assert isinstance(result, CapacityShadowRefusal)
    assert result.reason.startswith("vessel_total_pressure_exceeds_rating:")
    assert result.iterations > 0


def test_frozen_capacity_trial_skips_batch_resolver(monkeypatch):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    equilibrium.liquid_fraction = 1.0
    sim._freeze_gate_enabled = lambda: True
    sim._freeze_gate_liquid_fraction_factor = lambda: 0.0
    sim._cold_train_capacity_policy = lambda: (
        FiniteCapacity(1.0),
        SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        ),
    )
    resolver_calls = []
    real_resolve = sim._resolve_evaporation_batch_flux_state

    def record_resolver(*args, **kwargs):
        resolver_calls.append((args, kwargs))
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(sim, "_resolve_evaporation_batch_flux_state", record_resolver)

    class StopAfterTrial(Exception):
        pass

    def invoke_frozen_trial(**kwargs):
        assert resolver_calls == []
        assert kwargs["flux_kg_hr_at_partials"]({"Fe": 1000.0}) == {}
        assert len(resolver_calls) == 0
        raise StopAfterTrial

    monkeypatch.setattr(
        capacity_coupling, "solve_capacity_shadow", invoke_frozen_trial
    )
    with pytest.raises(StopAfterTrial):
        sim._compute_capacity_coupling_shadow_impl(equilibrium)


def test_step_provenance_guard_does_not_evaluate_interpolated_pressure_property(
    monkeypatch,
):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    capacity = FiniteCapacity(1.0)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (capacity, cold_train),
    )
    monkeypatch.setattr(
        sim,
        "_headspace_bleed_conductance_kg_s",
        lambda **_kwargs: 1.0e6,
    )

    class InterpolatedEquilibrium:
        temperature_C = 1600.0
        status = "ok"
        warnings = []

        @property
        def liquid_fraction(self):
            raise AssertionError("step evaluated cached liquid fraction")

        @property
        def vapor_pressures_Pa(self):
            raise AssertionError("step evaluated interpolated pressure property")

        @property
        def vapor_pressures_source(self):
            raise AssertionError("step evaluated interpolated source property")

        @property
        def activity_coefficients(self):
            raise AssertionError("step evaluated interpolated activities")

        @property
        def diagnostics(self):
            raise AssertionError("step evaluated interpolated diagnostics")

    interpolated = InterpolatedEquilibrium()
    real_get_equilibrium = sim._get_equilibrium
    equilibrium_calls = []
    live_equilibria = []

    def get_equilibrium(*args, **kwargs):
        equilibrium_calls.append((args, kwargs))
        if len(equilibrium_calls) == 1:
            sim._last_vapor_pressure_diagnostic = {
                "source": "served_not_executed",
                "served_from": {"source": "cached_interpolated"},
            }
            return interpolated
        if not live_equilibria:
            live_equilibria.append(real_get_equilibrium(*args, **kwargs))
        return live_equilibria[0]

    monkeypatch.setattr(sim, "_get_equilibrium", get_equilibrium)
    shadow_results = []
    real_shadow = sim._compute_capacity_coupling_shadow

    def capture_shadow(value):
        result = real_shadow(value)
        shadow_results.append(result)
        return result

    monkeypatch.setattr(sim, "_compute_capacity_coupling_shadow", capture_shadow)
    live_flux_equilibria = []
    real_calculate = sim._calculate_evaporation

    def capture_live_flux(equilibrium, *args, **kwargs):
        live_flux_equilibria.append(equilibrium)
        return real_calculate(equilibrium, *args, **kwargs)

    monkeypatch.setattr(sim, "_calculate_evaporation", capture_live_flux)

    sim.step()

    assert len(equilibrium_calls) == 2
    assert live_equilibria
    assert len(live_flux_equilibria) == 1
    assert shadow_results[0] is not None
    assert live_flux_equilibria[0] is live_equilibria[0]
    assert shadow_results[0].evaporation_flux_kg_hr is not None
    assert len(shadow_results) == 1
    assert isinstance(shadow_results[0], CapacityShadowResult)


def test_legacy_lennard_jones_proxy_drives_continuum_hour_with_flag(
    monkeypatch,
):
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.condensation import _resolve_lennard_jones_parameters
    from simulator.transport_constants import VISCOUS_KNUDSEN_MAX

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    provider_controls = []
    provider_transport_sidecars = []
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_estimated_transport(provider, request):
        provider_controls.append(dict(request.control_inputs))
        provider_transport_sidecars.append(
            getattr(
                request.control_inputs.get("vapour_batch_flux_overlay"),
                "transport_sidecar",
                {},
            )
        )
        return real_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider,
        "dispatch",
        capture_estimated_transport,
    )

    flux = sim._calculate_evaporation(
        equilibrium,
        overhead_partials_override_Pa={"N2": 1.0e4},
    )

    assert isinstance(flux, EvaporationFlux)
    assert flux.species_kg_hr.get("Fe", 0.0) > 0.0
    assert provider_controls
    transport_sidecar = provider_transport_sidecars[0]
    expected = _resolve_lennard_jones_parameters("Fe")
    assert expected["status"] == "estimated"
    assert expected["flag"] == "lj_estimated:legacy_code_proxy"
    assert transport_sidecar[
        "lennard_jones_parameters_by_species"
    ]["Fe"] == expected
    overlay = provider_controls[0]["vapour_batch_flux_overlay"]
    assert "lennard_jones_parameters_by_species" not in provider_controls[0]
    assert "transport_eligibility_by_species" not in provider_controls[0]
    assert not any(
        notice.get("kind") == "transport_parameters_estimated"
        for notice in overlay.get("notices", ())
        if isinstance(notice, dict)
    )
    assert any(
        notice.get("kind") == "transport_parameters_estimated"
        and notice.get("species") == "Fe"
        and notice.get("method") == "legacy_code_proxy"
        and notice.get("flag") == "lj_estimated:legacy_code_proxy"
        and notice.get("inputs", {}).get("legacy_row")
        == "simulator.condensation._LENNARD_JONES_PARAMS['Fe']"
        for notice in sim._last_vapour_batch_flux_overlay.get("notices", ())
        if isinstance(notice, dict)
    )
    series = (
        sim._last_evaporation_flux_diagnostic[
            "evaporation_series_resistance"
        ]["Fe"]
    )
    assert 0.0 < series["knudsen_number"] < VISCOUS_KNUDSEN_MAX
    assert series["d_ab_m2_s"] > 0.0


def test_lennard_jones_owner_uses_sourced_rows_before_legacy_proxies(
    monkeypatch,
):
    from simulator.condensation import (
        _EVAPORATION_LJ_PROXY_MOLAR_MASSES,
        _LENNARD_JONES_PARAMS,
        _LENNARD_JONES_PROVENANCE,
        _resolve_lennard_jones_parameters,
    )

    class_proxy_species = tuple(_EVAPORATION_LJ_PROXY_MOLAR_MASSES.items())
    monkeypatch.setitem(_EVAPORATION_LJ_PROXY_MOLAR_MASSES, "Na", 22.990)
    sourced = _resolve_lennard_jones_parameters("Na")
    assert sourced["status"] == "tabulated"
    assert sourced["method"] == "tabulated"
    assert (
        sourced["sigma_angstrom"],
        sourced["epsilon_over_k_K"],
        sourced["molar_mass_g_mol"],
    ) == _LENNARD_JONES_PARAMS["Na"]

    for species, parameters in _LENNARD_JONES_PARAMS.items():
        if _LENNARD_JONES_PROVENANCE.get(species, {}).get("status") != "proxy":
            continue
        estimate = _resolve_lennard_jones_parameters(species)
        row = f"simulator.condensation._LENNARD_JONES_PARAMS[{species!r}]"
        assert estimate["status"] == "estimated", species
        assert estimate["method"] == "legacy_code_proxy", species
        assert estimate["flag"] == "lj_estimated:legacy_code_proxy", species
        assert estimate["provenance"]["row"] == row, species
        assert estimate["inputs"]["legacy_row"] == row, species
        assert (
            estimate["sigma_angstrom"],
            estimate["epsilon_over_k_K"],
            estimate["molar_mass_g_mol"],
        ) == parameters

    sio_sigma, sio_epsilon, _ = _LENNARD_JONES_PARAMS["SiO"]
    for species, collision_mass in class_proxy_species:
        estimate = _resolve_lennard_jones_parameters(species)
        assert estimate["status"] == "estimated", species
        assert estimate["method"] == "legacy_code_proxy", species
        assert estimate["flag"] == "lj_estimated:legacy_code_proxy", species
        assert (
            estimate["sigma_angstrom"],
            estimate["epsilon_over_k_K"],
            estimate["molar_mass_g_mol"],
        ) == (sio_sigma, sio_epsilon, collision_mass)


def test_capacity_empty_requested_map_without_resolved_zero_is_refused() -> None:
    batch_identity = "capacity-empty-request-owner-test"
    host = SimpleNamespace(
        melt=SimpleNamespace(hour=3),
        _vapour_batch_identity=batch_identity,
        _vapour_batch_hour_availability={
            "batch_identity": batch_identity,
            "hour": 3,
            "requested_catalog_species": ("Si",),
        },
    )
    outcome = EvaporationMixin._vapour_batch_resolution_outcome(
        host,
        {},
        {
            "batch_channel_states": {"Si": "eligible"},
            "net_driving_force_by_species": {},
            "notices": [],
        },
        flux_pressures={},
        include_unresolved_notices=True,
        requested_species_ids={"Si"},
        capacity_solve=True,
        headspace_partials_Pa={},
    )

    assert outcome.resolved_zero_species == frozenset()
    assert isinstance(outcome.refusal, EvaporationFluxRefusal)
    assert outcome.refusal.reason == "vapour_batch_no_debiting_pressure_outcome"


def test_capacity_stale_cap_zero_proof_cannot_resolve_empty_request() -> None:
    host = SimpleNamespace(melt=SimpleNamespace(hour=3))
    overlay = {
        "batch_channel_states": {"Fe": "zero_by_physics"},
        "net_driving_force_by_species": {
            "Fe": {
                "headspace_partial_pressure_Pa": 1000.0,
                "driving_force_Pa": -500.0,
                "driving_force_sign": "non_positive",
            },
        },
        "notices": [],
    }

    outcome = EvaporationMixin._vapour_batch_resolution_outcome(
        host,
        {},
        overlay,
        flux_pressures={},
        resolved_provider_species=(),
        include_unresolved_notices=True,
        requested_species_ids={"Fe"},
        liquid_fraction=1.0,
        capacity_solve=True,
        headspace_partials_Pa={"Fe": 1500.0},
    )

    assert outcome.resolved_zero_species == frozenset()
    assert isinstance(outcome.refusal, EvaporationFluxRefusal)
    assert outcome.refusal.reason == "vapour_batch_no_debiting_pressure_outcome"


def test_capacity_stale_cap_zero_proof_cannot_resolve_nonempty_pressure_map() -> None:
    host = SimpleNamespace(melt=SimpleNamespace(hour=3))
    overlay = {
        "batch_channel_states": {"Fe": "zero_by_physics"},
        "net_driving_force_by_species": {
            "Fe": {
                "headspace_partial_pressure_Pa": 1000.0,
                "driving_force_Pa": -500.0,
                "driving_force_sign": "non_positive",
            },
        },
        "notices": [],
    }

    outcome = EvaporationMixin._vapour_batch_resolution_outcome(
        host,
        {},
        overlay,
        flux_pressures={"Fe": 500.0},
        provider_diagnostic={"status": "ok"},
        provider_status="ok",
        resolved_provider_species=(),
        include_unresolved_notices=True,
        requested_species_ids={"Fe"},
        liquid_fraction=1.0,
        capacity_solve=True,
        headspace_partials_Pa={"Fe": 1500.0},
    )

    assert outcome.resolved_zero_species == frozenset()
    assert isinstance(outcome.refusal, EvaporationFluxRefusal)
    assert outcome.refusal.reason == "vapour_batch_no_debiting_pressure_outcome"


def test_capacity_resolution_decision_is_owned_by_evaporation() -> None:
    batch_identity = "capacity-resolution-owner-test"
    host = SimpleNamespace(
        melt=SimpleNamespace(hour=3),
        _vapour_batch_identity=batch_identity,
        _vapour_batch_hour_availability={
            "batch_identity": batch_identity,
            "hour": 3,
            "requested_catalog_species": ("Na", "SiO"),
        },
    )
    overlay = {
        "selection_source": TYPED_FAILURE_EFFECTIVE_PRESSURE_SPECIES_SET_MISMATCH,
        "batch_channel_states": {"Na": "refusal", "SiO": "eligible"},
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Na",
            "hour": 3,
            "reason": TYPED_FAILURE_EFFECTIVE_PRESSURE_SPECIES_SET_MISMATCH,
        }],
    }

    assert EvaporationMixin._vapour_batch_resolution_refusal(
        host,
        {},
        overlay,
        flux_pressures={"SiO": 1.0},
        include_unresolved_notices=True,
    ) is None
    assert isinstance(
        EvaporationMixin._vapour_batch_resolution_refusal(
            host,
            {},
            overlay,
            flux_pressures={"Na": 1.0},
            include_unresolved_notices=True,
            capacity_solve=True,
        ),
        EvaporationFluxRefusal,
    )
    refusal = EvaporationMixin._vapour_batch_resolution_refusal(
        host,
        {},
        overlay,
        flux_pressures={},
        include_unresolved_notices=True,
        capacity_solve=True,
    )

    assert isinstance(refusal, EvaporationFluxRefusal)
    assert refusal.reason == "vapour_batch_no_debiting_pressure_outcome"
    assert refusal.diagnostic["vapour_batch_flux_overlay"] == overlay

    from simulator.evaporation import (
        _provider_resolved_flux_species,
        project_publisher_vapour_rates,
    )

    below_threshold_rate = _NONTRIVIAL_FLUX_KG_HR / 2.0
    provider_diagnostic = {
        "status": "ok",
        "evaporation_flux_kg_hr": {},
        "below_threshold_evaporation_flux": {
            "threshold_kg_hr": _NONTRIVIAL_FLUX_KG_HR,
            "fluxes_kg_hr": {"SiO": below_threshold_rate},
        },
    }
    projected = project_publisher_vapour_rates(provider_diagnostic)
    assert projected.debit_kg_hr == {}
    assert projected.supply_kg_hr == {"SiO": below_threshold_rate}
    assert _provider_resolved_flux_species(
        provider_diagnostic,
        provider_status="ok",
    ) == {"SiO"}
    assert not _provider_resolved_flux_species(
        provider_diagnostic,
        provider_status="refused",
    )
    subthreshold_outcome = EvaporationMixin._vapour_batch_resolution_outcome(
        host,
        {},
        {"batch_channel_states": {"SiO": "eligible"}},
        provider_diagnostic=provider_diagnostic,
        capacity_solve=True,
    )
    assert subthreshold_outcome.refusal is None
    assert subthreshold_outcome.resolved_species == {"SiO"}
    for invalid_rate in (math.nan, math.inf, -below_threshold_rate):
        invalid_diagnostic = {
            "evaporation_flux_kg_hr": {},
            "below_threshold_evaporation_flux": {
                "fluxes_kg_hr": {"SiO": invalid_rate},
            },
        }
        assert not _provider_resolved_flux_species(
            invalid_diagnostic,
            provider_status="ok",
        )

    empty_pre_rg = {
        "effective_pressure_zero_reason": (
            "pre_rg_backend_below_effective_pressure_threshold"
        ),
        "batch_pa_by_species": {"SiO": 1.0},
        "batch_channel_states": {"SiO": "refusal"},
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "SiO",
            "hour": 3,
            "reason": "catalog_refusal",
        }],
    }
    from simulator.evaporation import _provider_flux_outcome_refusal

    assert _provider_flux_outcome_refusal(
        "ok",
        {},
    ) is None
    refusal = EvaporationMixin._vapour_batch_resolution_refusal(
        SimpleNamespace(),
        {},
        empty_pre_rg,
        flux_pressures={},
        include_unresolved_notices=True,
        capacity_solve=True,
    )
    assert isinstance(refusal, EvaporationFluxRefusal)
    assert refusal.reason == "vapour_batch_no_debiting_pressure_outcome"


def test_capacity_whole_request_refusal_preserves_classified_overlay():
    from simulator.evaporation import _capacity_provider_trial_decision

    overlay = {"batch_channel_states": {"Na": "eligible", "Si": "refusal"}}
    decision = _capacity_provider_trial_decision(
        SimpleNamespace(_analytic_evaporation_depletion_rates=lambda rates, **kw: {}),
        "refused",
        {"reason": "invalid_melt_surface_area_m2"},
        overlay,
        expected_species={"Na"},
        selector_overlay={},
        liquid_fraction_factor=1.0,
        fe_residual_kg_hr=None,
        cleaned_melt_kg={},
        available_o2_kg=0.0,
    )
    assert decision.refusal.reason == "invalid_melt_surface_area_m2"
    assert decision.refusal.diagnostic["vapour_batch_flux_overlay"] == {
        "batch_channel_states": {"Na": "refusal", "Si": "refusal"},
        "batch_channel_refusal_codes": {"Na": "invalid_melt_surface_area_m2"},
    }
    assert overlay["batch_channel_states"]["Na"] == "eligible"


def test_capacity_exclusion_set_ignores_unrequested_notice_and_pressure():
    from simulator.evaporation import _capacity_provider_trial_decision

    def decide(overlay):
        def keep_supply_rates(rates, *, supply_out, **_kwargs):
            supply_out.update(rates)
            return dict(rates)

        host = SimpleNamespace(
            melt=SimpleNamespace(hour=0),
            _analytic_evaporation_depletion_rates=keep_supply_rates,
            _vapour_batch_identity="batch-na-only",
            _vapour_batch_hour_availability={
                "batch_identity": "batch-na-only",
                "hour": 0,
                "member_species": ("Na", "Si"),
                "requested_catalog_species": ("Na",),
                "admitted_member_species": ("Na",),
                "unavailable_by_species": {},
            },
        )
        return _capacity_provider_trial_decision(
            host,
            "ok",
            {"evaporation_flux_kg_hr": {"Na": 0.25}},
            overlay,
            expected_species={"Na"},
            selector_overlay={},
            liquid_fraction_factor=1.0,
            fe_residual_kg_hr=None,
            cleaned_melt_kg={},
            available_o2_kg=0.0,
        )

    unrequested_notice = decide({
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Si",
            "hour": 0,
            "reason": "validation_only_failure",
        }],
        "batch_pa_by_species": {"Na": 10.0, "Si": float("nan")},
        "batch_channel_states": {"Na": "eligible", "Si": "refusal"},
    })
    assert unrequested_notice.refusal is None
    assert unrequested_notice.exclusion_notice is None

    unrequested_pressure = decide({
        "notices": [],
        "batch_pa_by_species": {"Na": 10.0, "Si": float("nan")},
        "batch_channel_states": {"Na": "eligible", "Si": "refusal"},
    })
    assert unrequested_pressure.refusal is None
    assert unrequested_pressure.exclusion_notice is None


@pytest.mark.parametrize("path", ["live", "capacity"])
def test_live_keeps_empty_unresolved_hour_capacity_refuses(path):
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = copy.deepcopy(sim._get_equilibrium())
    pressures = {"Fe": math.nan}
    equilibrium.vapor_pressures_Pa.clear()
    equilibrium.vapor_pressures_Pa.update(pressures)
    sim._last_vapor_pressure_diagnostic[
        "backend_vapor_pressures_Pa"
    ] = dict(pressures)

    if path == "capacity":
        capacity = FiniteCapacity(0.05)
        cold_train = SimpleNamespace(
            accumulator_enabled=False,
            relief={
                "k_relief_kg_hr_Pa": 1.0e-30,
                "p_open_Pa": 1.0e9,
                "vessel_rating_Pa": 1.0e12,
            },
        )
        sim._cold_train_capacity_policy = lambda: (capacity, cold_train)

    if path == "live":
        flux = sim._calculate_evaporation(equilibrium)
        assert isinstance(flux, EvaporationFlux)
        overlay = sim._last_vapour_batch_flux_overlay
    else:
        with pytest.raises(EvaporationFluxRefusal) as refusal:
            PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
                sim,
                equilibrium,
            )
        assert refusal.value.reason == "vapour_batch_no_debiting_pressure_outcome"
        overlay = refusal.value.diagnostic["vapour_batch_flux_overlay"]
    assert any(
        notice.get("kind") == "vapour_batch_unresolved"
        and notice.get("species") == "Fe"
        and notice.get("reason") == "nonfinite_effective_pressure"
        for notice in overlay["notices"]
        if isinstance(notice, dict)
    )


def test_provider_terminal_classifier_rejects_series_only_peer():
    from simulator import evaporation as evaporation_module

    whole_response_refusal = evaporation_module._provider_response_refusal(
        "unavailable",
        {
            "missing_transport_parameters": {
                "K": {
                    "status": "unavailable",
                    "reason": "transport input unavailable",
                },
            },
            "missing_alpha": {"K": {"reason": "alpha authority unavailable"}},
        },
    )
    assert isinstance(whole_response_refusal, EvaporationFluxRefusal)
    from simulator.condensation import (
        _missing_chapman_enskog_transport_reason,
    )
    assert whole_response_refusal.reason == (
        _missing_chapman_enskog_transport_reason(
            whole_response_refusal.diagnostic["missing_transport_parameters"]
        )
    )


def test_unresolved_detail_stays_in_notice_while_terminal_reason_is_stable() -> None:
    detail = "missing_transport_parameters"
    batch_identity = "unresolved-detail-owner-test"
    host = SimpleNamespace(
        melt=SimpleNamespace(hour=4),
        _vapour_batch_identity=batch_identity,
        _vapour_batch_hour_availability={
            "batch_identity": batch_identity,
            "hour": 4,
            "requested_catalog_species": ("Fe",),
        },
    )
    overlay = {
        "selection_source": detail,
        "batch_channel_states": {"Fe": "eligible"},
        "notices": [{
            "kind": "vapour_batch_unresolved",
            "species": "Fe",
            "hour": 4,
            "reason": detail,
        }],
    }
    selector_overlay = {}

    refusal = EvaporationMixin._vapour_batch_resolution_refusal(
        host,
        {},
        overlay,
        selector_overlay=selector_overlay,
        flux_pressures={},
        include_unresolved_notices=True,
        capacity_solve=True,
    )

    assert isinstance(refusal, EvaporationFluxRefusal)
    assert refusal.reason == "vapour_batch_no_debiting_pressure_outcome"
    assert refusal.diagnostic["vapour_batch_flux_overlay"]["notices"][0][
        "reason"
    ] == detail


def test_capacity_restart_preserves_late_parent_failure_over_zero_proof(
    monkeypatch,
):
    from simulator.langmuir_surface_oxygen import LangmuirSurfaceOxygen

    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    sim._freeze_gate_enabled = lambda: False
    sim.setpoints.setdefault("chemistry_kernel", {})[
        "evaporation_series_resistance"
    ] = {"gas_resistance_enabled": True}
    capacity = FiniteCapacity(0.05)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    monkeypatch.setattr(
        sim, "_cold_train_capacity_policy", lambda: (capacity, cold_train)
    )
    equilibrium = sim._get_equilibrium()
    _install_b1318_cap_zero_input(sim, "Fe")
    selected_source_species = {"Fe", "SiO"}
    equilibrium.vapor_pressures_Pa = {
        species: pressure
        for species, pressure in equilibrium.vapor_pressures_Pa.items()
        if species in selected_source_species
    }
    for key in ("vapor_pressures_Pa", "backend_vapor_pressures_Pa"):
        values = sim._last_vapor_pressure_diagnostic.get(key)
        if isinstance(values, dict):
            sim._last_vapor_pressure_diagnostic[key] = {
                species: pressure
                for species, pressure in values.items()
                if species in selected_source_species
            }
    provenance = dict(
        sim._last_vapor_pressure_diagnostic.get(
            "vapor_pressure_numerator_provenance", {}
        )
    )
    fresh_prices = {"Fe": 2000.0, "SiO": 2000.0}
    fresh_diagnostic = {
        "status": "ok",
        "vapor_pressures_Pa": fresh_prices,
        "vapor_pressure_numerator_provenance": {
            "Fe": {
                "pressure_rail": "condensed_raoult_psat",
                "activity_factor": 1.0,
                "raw_metal_activity_root": 2.0,
                "P_reference_Antoine_Pa": 1.0,
            },
            "SiO": {"pressure_rail": "transport_headspace"},
        },
        "source_reaction_fO2_bar": 1.0e-9,
        "pO2_bar": 1.0e-9,
    }

    def dispatch_fresh_prices(**_kwargs):
        return (
            SimpleNamespace(
                diagnostic=fresh_diagnostic,
                vapor_pressures_Pa=fresh_prices,
            ),
            1.0e-9,
        )

    def close_fresh_prices(_host, publication, **_kwargs):
        closed = {
            str(species): float(pressure)
            for species, pressure in publication.items()
        }
        return LangmuirSurfaceOxygen(
            pressures_Pa=closed,
            applied=True,
            surface_pO2_bar=0.1,
            relative_residual=0.0,
            warning=None,
            refused_species={},
            persisted_pO2_bar_by_species={},
            refusal_codes_by_species={},
        )

    monkeypatch.setattr(
        sim,
        "_dispatch_vapor_pressure_kernel_at_current_state",
        dispatch_fresh_prices,
    )
    monkeypatch.setattr(
        EvaporationMixin,
        "_closed_langmuir_pressures_for_partials",
        close_fresh_prices,
    )
    resolutions = []
    real_resolve = sim._resolve_evaporation_batch_flux_state

    def resolve_then_remove_parent(*args, **kwargs):
        resolved = real_resolve(*args, **kwargs)
        resolutions.append((dict(resolved[0]), copy.deepcopy(resolved[1])))
        if len(resolutions) == 1:
            surface = getattr(sim, "_last_langmuir_surface_oxygen", {}) or {}
            assert resolved[1]["batch_channel_states"]["Fe"] == (
                "zero_by_physics"
            ), (
                {
                    "state": resolved[1]["batch_channel_states"].get("Fe"),
                    "driving_force": resolved[1].get(
                        "net_driving_force_by_species", {}
                    ).get("Fe"),
                    "selected_pressure": resolved[1].get(
                        "selected_runtime_pa_by_species", {}
                    ).get("Fe"),
                    "provenance": provenance.get("Fe"),
                    "headspace_partial": kwargs.get(
                        "overhead_partials_Pa", {}
                    ).get("Fe"),
                    "surface": {
                        key: surface.get(key)
                        for key in (
                            "applied",
                            "surface_pO2_bar",
                            "refused_species",
                            "refusal_codes_by_species",
                            "warning",
                        )
                    },
                },
            )
            sim.vapor_pressures["metals"]["Fe"].pop("parent_oxide")
        return resolved

    monkeypatch.setattr(
        sim,
        "_resolve_evaporation_batch_flux_state",
        resolve_then_remove_parent,
    )
    result = PyrolysisSimulator._compute_capacity_coupling_shadow_impl(
        sim, equilibrium
    )

    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr.get("SiO", 0.0) > 0.0
    assert result.evaporation_flux_kg_hr.get("Fe", 0.0) == 0.0
    assert len(resolutions) >= 2
    assert all("Fe" not in pressures for pressures, _overlay in resolutions[1:])
    availability = sim._vapour_batch_hour_availability
    assert availability["late_unavailability_restart_used"] is True
    assert availability["restarted_unavailable_species"] == ("Fe",)
    assert availability["unavailable_by_species"]["Fe"] == (
        "missing_evaporation_stoichiometry"
    )
    bound = next(
        notice
        for notice in sim._last_vapour_batch_flux_overlay["notices"]
        if notice.get("kind") == "capacity_solve_excludes_unavailable_species"
    )
    assert bound["excluded_species"] == [
        {
            "species": "Cr2O3_gas",
            "reason": "missing_channel_contract",
        },
        {
            "species": "Fe",
            "reason": "missing_evaporation_stoichiometry",
        },
    ]
    assert bound["bound_direction"] == {
        "resolved_fluxes": "upper",
        "headspace_pressure": "lower",
    }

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


def test_ideal_activity_defaults_never_debit_live_flux():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    equilibrium = sim._get_equilibrium()
    sim._last_vapor_pressure_diagnostic["activities"].pop("MnO_gas", None)
    flux = sim._calculate_evaporation(equilibrium)

    defaults = set()
    for species, record in flux.carrier_authority_by_species.items():
        activity = record.get("source_reaction_activity") or {}
        if activity.get("derivation", {}).get("source") != "ideal_solution":
            continue
        defaults.add(species)
        assert flux.species_kg_hr.get(species, 0.0) == 0.0, species
    assert "MnO_gas" in defaults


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
    # 5a7121241, brought in by bef9af1e7 (last old first-parent: 4b6555249),
    # executes flagged broad-proxy alphas instead of the unmeasured fallback
    # of 1. At this 1400 C step CrO and AlO equilibrium pressure, activity,
    # and pO2 are unchanged. The executed alphas are the declared proxies:
    # CrO 0.9 and AlO 0.3. Series flux is J = dP / (r_interface + r_gas),
    # with r_interface = 1/(alpha * k_HK) and r_gas independent of alpha
    # (engines/builtin/evaporation_flux.py), so the rates do not scale by
    # those alpha ratios. Saturation and melt mass move with the two rates.
    assert pins["non_phosphorus_kg_hr"] == pytest.approx(
        0.06423669542196676, rel=1e-12, abs=1e-12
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
        # Same proxy-alpha step as the non-phosphorus pin above. Hour and
        # temperature stay on the d-252 1 mbar Ar, 200 C/h ramp.
        (
            1,
            1400.0,
            0.06423669542196676,
            2.4701307118784706,
            998.7072055627636,
        ),
        rel=1.0e-12,
        abs=1.0e-12,
    )
    # The split adds collector and trap captures after their evaporations.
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
        "evaporate_AlO",
        "evaporate_Ca",
        "condense_Ca",
        "evaporate_CaO_gas",
        "evaporate_Cr",
        "condense_Cr",
        "alkali cartridge accumulates this hour of condensate",
        "melt-out leaves this solid off the alkali product",
        "evaporate_CrO",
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
        "evaporate_TiO",
        "evaporate_TiO2_gas",
        "fe_redox_respeciation",
        "overhead_bleed",
    )
    # d-402 adds accounted wall holdup for reactive vapours. The established
    # evaporation/condensation order remains intact around those transitions.
    actual_order = iter(transition_reasons)
    assert all(
        any(actual == expected for actual in actual_order)
        for expected in expected_transition_order
    )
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

    # Default-off skips the optional shadow. This step still hits the
    # mandatory C0 pipe cap: one estimate is over capacity, and the
    # admitted release matches that estimate within the flux floor.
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
    assert abs(released_kg_hr - capacity_kg_hr) <= _NONTRIVIAL_FLUX_KG_HR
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
        owner_demand_kg_hr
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


def test_live_and_picard_transport_sidecar_match_at_same_state(monkeypatch):
    from engines.builtin.evaporation_flux import BuiltinEvaporationFluxProvider
    from simulator.capacity_coupling import _headspace_partial_pressures_Pa
    from simulator.evaporation import (
        CONTROL_FLUX_PRESSURES_KEY,
        _load_hkl_upper_bound_transport_species,
    )

    captures = {"live": [], "capacity": []}
    active_path = [None]
    real_dispatch = BuiltinEvaporationFluxProvider.dispatch

    def capture_sidecar(provider, request):
        control_inputs = request.control_inputs
        overlay = control_inputs.get("vapour_batch_flux_overlay")
        if active_path[0] is not None:
            captures[active_path[0]].append({
                "controls": dict(control_inputs),
                "film": {
                    "partials": copy.deepcopy(
                        control_inputs.get("overhead_partials_Pa")
                    ),
                    "total_pressure": control_inputs.get("overhead_pressure_pa"),
                    "flux_pressures": copy.deepcopy(
                        control_inputs.get(CONTROL_FLUX_PRESSURES_KEY)
                    ),
                    "oxygen_drive": control_inputs.get("surface_oxygen_bound"),
                },
                "sidecar": copy.deepcopy(
                    getattr(overlay, "transport_sidecar", {})
                ),
            })
        return real_dispatch(provider, request)

    monkeypatch.setattr(
        BuiltinEvaporationFluxProvider,
        "dispatch",
        capture_sidecar,
    )

    simulators = {}
    equilibria = {}
    capacity = FiniteCapacity(0.05)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    for path in ("live", "capacity"):
        sim = _real_capacity_sim()
        sim.start_campaign(CampaignPhase.C0)
        sim.melt.temperature_C = 1600.0
        sim._cold_train_capacity_policy = (
            lambda capacity=capacity, cold_train=cold_train: (
                capacity,
                cold_train,
            )
        )
        overhead_mol = {"N2": 0.1}
        n2_molar_mass_kg_mol = resolve_species_formula(
            "N2", sim.species_formula_registry
        ).molar_mass_kg_per_mol()
        sim.atom_ledger.load_external(
            "process.overhead_gas",
            {"N2": overhead_mol["N2"] * n2_molar_mass_kg_mol},
            source="b1318 live/Picard sidecar parity fixture",
            material_origin="feedstock",
        )
        partials = _headspace_partial_pressures_Pa(
            overhead_mol,
            species=overhead_mol,
            temperature_K=sim._headspace_temperature_K(),
            volume_m3=sim._headspace_volume_m3(),
        )
        partials["O2"] = 0.0
        sim._melt_headspace_composition_mbar = {
            species: pressure_pa / 100.0
            for species, pressure_pa in partials.items()
        }
        simulators[path] = sim
        equilibria[path] = sim._get_equilibrium()

    active_path[0] = "live"
    live_flux = simulators["live"]._calculate_evaporation(
        equilibria["live"],
        overhead_partials_override_Pa=partials,
    )
    active_path[0] = "capacity"
    capacity_result = simulators[
        "capacity"
    ]._compute_capacity_coupling_shadow_impl(
        equilibria["capacity"]
    )

    assert isinstance(live_flux, EvaporationFlux)
    assert isinstance(capacity_result, CapacityShadowResult)
    assert captures["live"]
    assert captures["capacity"]
    live_request = captures["live"][0]
    capacity_request = captures["capacity"][0]
    assert live_request["sidecar"] == capacity_request["sidecar"]
    assert live_request["film"] == capacity_request["film"]
    sidecar = live_request["sidecar"]
    assert sidecar["transport_eligibility_by_species"]["Fe"] == (
        "chapman_enskog"
    )
    assert sidecar["lennard_jones_parameters_by_species"]["Fe"]["flag"] == (
        "lj_estimated:legacy_code_proxy"
    )
    for request in (live_request, capacity_request):
        assert "lennard_jones_property_rows_by_species" not in request[
            "controls"
        ]
        assert "transport_eligibility_by_species" not in request["controls"]
        assert "hkl_upper_bound_transport_species" in request["controls"]
        assert request["controls"]["hkl_upper_bound_transport_species"] == tuple(
            sorted(_load_hkl_upper_bound_transport_species(
                simulators[path].vapor_pressures
            ))
        )
        assert (
            "hkl_upper_bound_transport_species" not in request["sidecar"]
        )
        overlay = request["controls"]["vapour_batch_flux_overlay"]
        assert not any(
            notice.get("kind") == "transport_parameters_estimated"
            for notice in overlay.get("notices", ())
            if isinstance(notice, dict)
        )
    no_overlay_sim = _real_capacity_sim()
    no_overlay_sim.start_campaign(CampaignPhase.C0)
    no_overlay_sim.melt.temperature_C = 1600.0
    no_overlay_equilibrium = no_overlay_sim._get_equilibrium()
    no_overlay_controls, _ = no_overlay_sim._evaporation_flux_control_inputs(
        no_overlay_equilibrium,
        overhead_partials_Pa={},
    )
    assert "vapour_batch_flux_overlay" not in no_overlay_controls
    assert no_overlay_controls["hkl_upper_bound_transport_species"] == tuple(
        sorted(_load_hkl_upper_bound_transport_species(
            no_overlay_sim.vapor_pressures
        ))
    )
    for path in ("live", "capacity"):
        published_overlay = simulators[path]._last_vapour_batch_flux_overlay
        assert any(
            notice.get("kind") == "transport_parameters_estimated"
            and notice.get("species") == "Fe"
            and notice.get("flag") == "lj_estimated:legacy_code_proxy"
            for notice in published_overlay.get("notices", ())
            if isinstance(notice, dict)
        )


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


def test_hour_classifier_keeps_parentless_base_species_available():
    sim = _real_capacity_sim()
    sim.vapor_pressures["metals"]["Na"].pop("parent_oxide")
    sim.melt.hour = 4
    overlay = {"batch_channel_states": {"Na": "eligible"}, "notices": []}

    unavailable = EvaporationMixin._classify_hour_vapour_availability(
        sim,
        SimpleNamespace(),
        {"Na": 1.0},
        overlay,
        {},
    )

    assert unavailable == {}
    availability = sim._vapour_batch_hour_availability
    assert availability["member_species"] == ("Na",)
    assert availability["admitted_member_species"] == ("Na",)
    assert overlay["notices"] == []


def test_aux_map_owner_returns_parentless_species_failure():
    sim = _real_capacity_sim()
    sim.vapor_pressures["metals"]["Na"].pop("parent_oxide")

    with pytest.raises(AccountingError, match="Na.*parent_oxide"):
        sim._build_evaporation_aux_maps({"Na": 1.0})


def test_vapour_availability_does_not_cross_batch_identity():
    sim = _real_capacity_sim()
    sim.melt.hour = 2
    EvaporationMixin._classify_hour_vapour_availability(
        sim,
        SimpleNamespace(),
        {"Na": 1.0},
        {"batch_channel_states": {"Na": "eligible"}, "notices": []},
        {},
    )
    previous_identity = sim._vapour_batch_identity
    assert sim._vapour_batch_hour_availability["member_species"] == ("Na",)

    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)

    assert sim._vapour_batch_identity != previous_identity
    assert sim._vapour_batch_hour_availability is None


def test_live_zero_liquid_checks_interpolation_before_equilibrium_vapour():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    reads = []
    real_live_solve = sim._get_equilibrium
    live_solves = []

    def record_live_solve(**kwargs):
        live_solves.append(dict(kwargs))
        return real_live_solve(**kwargs)

    sim._get_equilibrium = record_live_solve

    class ProvenanceDiagnostic(dict):
        def get(self, key, *args):
            reads.append(key)
            return super().get(key, *args)

    sim._last_vapor_pressure_diagnostic = ProvenanceDiagnostic({
        "source": "cached_interpolated",
    })

    class InterpolatedZeroLiquid:
        @property
        def liquid_fraction(self):
            raise AssertionError("live path read cached liquid fraction")

        @property
        def vapor_pressures_Pa(self):
            raise AssertionError("zero-liquid live path read cached pressures")

        @property
        def vapor_pressures_source(self):
            raise AssertionError("zero-liquid live path read cached sources")

        @property
        def activity_coefficients(self):
            raise AssertionError("zero-liquid live path read cached activities")

        @property
        def diagnostics(self):
            raise AssertionError("zero-liquid live path read cached diagnostics")

    flux = sim._calculate_evaporation(InterpolatedZeroLiquid())

    assert reads == ["source"]
    assert live_solves == [{"bypass_interpolation": True}]
    assert isinstance(flux, EvaporationFlux)


def test_capacity_zero_liquid_checks_interpolation_before_equilibrium_vapour():
    sim = _real_capacity_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1600.0
    reads = []
    capacity = FiniteCapacity(1.0)
    cold_train = SimpleNamespace(
        accumulator_enabled=False,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-30,
            "p_open_Pa": 1.0e9,
            "vessel_rating_Pa": 1.0e12,
        },
    )
    sim._cold_train_capacity_policy = lambda: (capacity, cold_train)
    real_live_solve = sim._get_equilibrium
    live_solves = []

    def record_live_solve(**kwargs):
        live_solves.append(dict(kwargs))
        return real_live_solve(**kwargs)

    sim._get_equilibrium = record_live_solve

    class ProvenanceDiagnostic(dict):
        def get(self, key, *args):
            reads.append(key)
            return super().get(key, *args)

    sim._last_vapor_pressure_diagnostic = ProvenanceDiagnostic({
        "source": "cached_interpolated",
    })

    class InterpolatedZeroLiquid:
        status = "ok"

        @property
        def liquid_fraction(self):
            raise AssertionError("capacity path read cached liquid fraction")

        @property
        def vapor_pressures_Pa(self):
            raise AssertionError("zero-liquid capacity read cached pressures")

        @property
        def vapor_pressures_source(self):
            raise AssertionError("zero-liquid capacity read cached sources")

        @property
        def activity_coefficients(self):
            raise AssertionError("zero-liquid capacity read cached activities")

        @property
        def diagnostics(self):
            raise AssertionError("zero-liquid capacity read cached diagnostics")

    result = sim._compute_capacity_coupling_shadow_impl(
        InterpolatedZeroLiquid()
    )

    assert reads == ["source"]
    assert live_solves == [{"bypass_interpolation": True}]
    assert isinstance(result, CapacityShadowResult)
    assert result.evaporation_flux_kg_hr is not None


def test_free_molecular_legacy_lj_estimate_still_publishes_its_notice():
    from simulator.evaporation import _publish_transport_parameter_notices

    sim = _real_capacity_sim()
    capacity, cold_train = sim._cold_train_capacity_policy()
    relief = dict(cold_train.relief)
    relief.update({"p_open_Pa": 5.0e-7, "vessel_rating_Pa": 1.0e-6})
    sim._cold_train_capacity_policy = lambda: (
        capacity,
        replace(cold_train, relief=relief),
    )
    sim.melt.hour = 1
    overlay = {"batch_channel_states": {"Fe": "eligible"}, "notices": []}

    unavailable = EvaporationMixin._classify_hour_vapour_availability(
        sim,
        SimpleNamespace(),
        {"Fe": 1.0},
        overlay,
        {},
    )

    availability = sim._vapour_batch_hour_availability
    estimate = availability["lennard_jones_parameters_by_species"]["Fe"]
    assert unavailable == {}
    assert estimate["flag"] == "lj_estimated:legacy_code_proxy"
    assert availability["transport_eligibility_by_species"]["Fe"] == (
        "free_molecular"
    )
    estimate_notice = availability[
        "transport_parameter_notices_by_species"
    ]["Fe"]
    assert estimate_notice["kind"] == "transport_parameters_estimated"
    assert estimate_notice["flag"] == "lj_estimated:legacy_code_proxy"
    _publish_transport_parameter_notices(overlay, availability)
    assert any(
        notice.get("kind") == "transport_parameters_estimated"
        and notice.get("species") == "Fe"
        and notice.get("flag") == "lj_estimated:legacy_code_proxy"
        for notice in overlay["notices"]
    )
