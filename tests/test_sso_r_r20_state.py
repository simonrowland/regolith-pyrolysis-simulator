from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import engines.builtin.fe_redox_respeciation as fe_redox_respeciation
from engines.builtin._common import FERRIC_FIRST_METAL_SUPPRESSED_CODE
from engines.builtin.ca_aluminothermic_step import BuiltinCaAluminothermicStepProvider
from simulator.account_ids import (
    C7_AL_CREDIT_ACCOUNT,
    OXYGEN_BUBBLER_EXTERNAL_VENTED_ACCOUNT,
    OXYGEN_MRE_ANODE_ACCOUNT,
    SPENT_REDUCTANT_RESIDUE_ACCOUNT,
)
from simulator.accounting import (
    AccountingError,
    LedgerTransition,
    MaterialLot,
    resolve_species_formula,
)
from simulator.accounting.formulas import ATOMIC_WEIGHTS_G_PER_MOL
from simulator.chemistry.kernel.capabilities import ChemistryIntent
from simulator.chemistry.kernel.dto import IntentRequest, ProviderAccountView
from simulator.chemistry.kernel.validation import _proposal_to_ledger_transition
from simulator.core import (
    FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
    FERRIC_DIVERGENCE_WARNING_THRESHOLD,
    OXYGEN_MOLAR_MASS_KG_PER_MOL,
    OXYGEN_RESERVOIR_NOOP_MOL,
    PyrolysisSimulator,
)
from simulator.fe_redox import (
    KRESS91_INV_T_COEFFICIENT_K,
    KRESS91_LN_FO2_COEFFICIENT,
)
from simulator.melt_backend.base import InternalAnalyticalBackend
from simulator.oxygen_buffers import feo_iw_log10_fO2_bar
from simulator.physical_constants import (
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT,
    PA_PER_BAR,
)
from simulator.runner import (
    RUNNER_MASS_BALANCE_LIMIT_PCT as MASS_BALANCE_MAX_PCT,
    build_per_hour_summary,
)
from simulator.accounting.yield_disposition import build_yield_disposition
from simulator.state import (
    MOLAR_MASS,
    Atmosphere,
    CampaignPhase,
    EvaporationFlux,
    MeltState,
)
from scripts import evaporation_selectivity_map as selectivity_map
from tests.ledger_test_support import _transition_account_species_mol
from tests.magemin_test_support import close_test_owned_magemin_backend
from web.events import _tick_payload


# stateful redox simulation matrix flakes under xdist coscheduling.
pytestmark = [pytest.mark.serial, pytest.mark.xdist_group("serial")]

ROOT = Path(__file__).resolve().parents[1]
_TEST_OWNED_SIMULATORS: list[PyrolysisSimulator] = []


def _create_test_owned_simulator(*args, **kwargs) -> PyrolysisSimulator:
    sim = PyrolysisSimulator(*args, **kwargs)
    _TEST_OWNED_SIMULATORS.append(sim)
    return sim


@pytest.fixture(autouse=True)
def _close_test_owned_magemin_backends():
    _TEST_OWNED_SIMULATORS.clear()
    yield
    try:
        for sim in _TEST_OWNED_SIMULATORS:
            close_test_owned_magemin_backend(sim)
    finally:
        _TEST_OWNED_SIMULATORS.clear()


def _load_yaml(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / "data" / name).read_text())


def _make_sim(
    feedstock_id: str = "lunar_mare_low_ti",
    *,
    additives_kg: dict[str, float] | None = None,
) -> PyrolysisSimulator:
    setpoints = _load_yaml("setpoints.yaml")
    setpoints.setdefault("chemistry_kernel", {})["allow_fallback_vapor"] = True
    setpoints["chemistry_kernel"]["allow_unmeasured_alpha_fallback"] = True
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch(feedstock_id, mass_kg=1000.0, additives_kg=additives_kg or {})
    return sim


def _cleaned_melt_debit_mol(sim: PyrolysisSimulator, transition, species: str) -> float:
    return _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.cleaned_melt",
        species=species,
    )


@pytest.mark.parametrize("equilibrated, na_kg", [(False, 0.001), (True, 0.020)])
def test_evaporation_batch_preserves_preplanned_fe_debit(equilibrated, na_kg) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    ceiling = math.log10(2e-4)
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = ceiling - (0.001 if equilibrated else 0.0)
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    if equilibrated:
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas", {"O2": 1000.0},
            source="test funded initial liquid split", material_origin="feedstock",
        )
        sim._apply_fe_redox_respeciation()
    fe_data = sim.vapor_pressures["metals"]["Fe"]
    feo_before = sim.atom_ledger.kg_by_account("process.cleaned_melt")["FeO"]
    # The batch caps its Fe rate against the parent oxide BEFORE any carrier
    # commits. Reuse the production stoichiometry; no copied chemistry formula.
    fe_rate = feo_before / sim._evaporation_stoich("Fe", fe_data)["oxide_per_product_kg"]
    sim._credit_evaporation_transition("Na", na_kg, na_kg, sim.vapor_pressures["metals"]["Na"])
    assert sim.atom_ledger.kg_by_account("process.cleaned_melt")["FeO"] == feo_before
    _, transition = sim._credit_evaporation_transition(
        "Fe", fe_rate, fe_rate, fe_data, return_transition=True,
    )
    assert transition is not None
    transition.validate_conservation(sim.species_formula_registry)


def test_quenched_redox_reference_survives_pressure_cycle() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 1000.0},
        source="test funded last liquid reference", material_origin="feedstock",
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -2.1
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    assert sim._apply_fe_redox_respeciation()["status"] == "ok"
    before = copy.deepcopy(sim.atom_ledger.mol_by_account())
    transition_count = len(sim.atom_ledger.transitions)
    sim.melt.temperature_C = 1000.0
    for pressure in (10.0, 0.2, 10.0):
        sim.melt.p_total_mbar = pressure
        sim._re_reference_melt_fO2_to_temperature(gate_authority=None)
        assert sim._current_melt_redox_fO2_log() == -2.1
        assert sim.melt.oxygen_reservoir.reference_T_K == 1873.15
    assert len(sim.atom_ledger.transitions) == transition_count
    assert sim.atom_ledger.mol_by_account() == before


@pytest.mark.parametrize("absorbing", [True, False])
def test_passive_exchange_respeciation_settles_same_buffer_once(absorbing) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 1000.0},
        source="test funded initial redox split", material_origin="feedstock",
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0 if absorbing else -3.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._apply_fe_redox_respeciation()
    if not absorbing:
        # Isolate release into a dilute headspace without inventing a second
        # chemistry path: move the initially funded gas to the existing buffer.
        gas = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
        sim._dispatch_and_commit(
            ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
            control_inputs={"dn_to_headspace_mol": -gas},
        )
    before_gas = sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    before_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    exchange = sim._apply_oxygen_reservoir_exchange()
    assert (exchange.exchange_o2_mol < 0.0) == absorbing
    assert abs(exchange.exchange_o2_mol) > OXYGEN_RESERVOIR_NOOP_MOL
    after_exchange_gas = sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    before_buffer = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get("O2", 0.0)
    diagnostic = sim._apply_fe_redox_respeciation()
    assert diagnostic["o2_account"] == "reservoir.fo2_buffer"
    assert diagnostic["direction"] == ("oxidizing" if absorbing else "reducing")
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0) == after_exchange_gas
    assert after_exchange_gas - before_gas == pytest.approx(exchange.exchange_o2_mol, abs=1e-12)
    buffer_delta = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get("O2", 0.0) - before_buffer
    assert buffer_delta == pytest.approx(
        diagnostic.get("o2_credit_mol", 0.0) - diagnostic.get("o2_debit_mol", 0.0), abs=1e-12,
    )
    if absorbing:
        assert diagnostic["applied_o2_mol"] == pytest.approx(-exchange.exchange_o2_mol)
        assert diagnostic["unfunded_o2_mol"] > 0.0  # Differential step != finite split.
    after_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    assert after_o == pytest.approx(before_o, rel=0.0, abs=2 * math.ulp(before_o))


@pytest.mark.parametrize("supply_mol", [0.0, 0.01, 1000.0])
def test_surface_oxygen_advances_bulk_only_by_funded_uptake(supply_mol):
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.0
    sim.melt.p_total_mbar = 2.0
    sim._surface_backpressure_partials_Pa = {"O2": 1e-3 * PA_PER_BAR}
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._reset_redox_source_diagnostics_for_hour()
    if supply_mol:
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas", {"O2": supply_mol},
            source="test funded surface uptake", material_origin="feedstock",
        )
    capacity = sim._melt_redox_source_capacity_mol_per_ln_fO2(
        fO2_log=-9.0, T_K=1873.15,
    )
    sim._settle_evaporative_redox_after_batch(same_hour_inlet_o2_mol=0.0)
    diagnostic = sim._last_fe_redox_respeciation_diagnostic
    applied = diagnostic["applied_o2_mol"]
    assert applied == pytest.approx(supply_mol - sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0))
    delta = applied / (capacity * math.log(10.0))
    if supply_mol == 0.01:
        assert 0.0 < delta < 6.0
    if supply_mol == 1000.0:
        assert delta > 6.0
    assert sim.melt.melt_fO2_log == pytest.approx(min(-3.0, -9.0 + delta))


def test_evaporative_o2_remains_available_for_same_hour_fe_respeciation() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim._reset_redox_source_diagnostics_for_hour()
    before_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    prior_overhead_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    transitions_before = len(sim.atom_ledger.transitions)
    _credited, evaporation = sim._credit_evaporation_transition(
        "Fe",
        0.001,
        0.001,
        sim.vapor_pressures["metals"]["Fe"],
        return_transition=True,
    )
    assert evaporation is not None
    sim._settle_evaporative_redox_after_batch(
        same_hour_inlet_o2_mol=0.0,
    )

    emitted_o2 = _transition_account_species_mol(
        sim,
        evaporation,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    )
    assert emitted_o2 > 0.0
    assert _transition_account_species_mol(
        sim,
        evaporation,
        side="credits",
        account="reservoir.fo2_buffer",
        species="O2",
    ) == pytest.approx(0.0)
    assert "redox_source:evaporative_metal_loss" not in (
        sim._redox_source_terms_this_hr
    )
    respeciation_o2_debit_mol = 0.0
    for transition in sim.atom_ledger.transitions[transitions_before:]:
        transition.validate_conservation(sim.species_formula_registry)
        if transition.name == "fe_redox_respeciation":
            respeciation_o2_debit_mol += _transition_account_species_mol(
                sim,
                transition,
                side="debits",
                account="process.overhead_gas",
                species="O2",
            )
    assert respeciation_o2_debit_mol <= prior_overhead_o2_mol + emitted_o2
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(
        prior_overhead_o2_mol + emitted_o2 - respeciation_o2_debit_mol
    )
    after_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    assert after_o == pytest.approx(before_o, rel=0.0, abs=2.0 * math.ulp(before_o))
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5.0e-12


def test_committed_same_hour_evaporation_o2_can_fund_fe_oxidation(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim._reset_redox_source_diagnostics_for_hour()
    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    initial_fe2o3_mol = melt_mol.get("Fe2O3", 0.0)
    total_fe_mol = melt_mol.get("FeO", 0.0) + 2.0 * initial_fe2o3_mol
    required_delta_fe2o3_mol = 0.08
    # target_ferric is an Fe-atom fraction, and each Fe2O3 formula has two
    # ferric Fe atoms. A delta of 0.08 mol Fe2O3 therefore adds 0.16 mol Fe3+
    # atoms; the oxidation consumes 0.04 mol O2 (0.5 mol per mol Fe2O3).
    target_ferric = (
        2.0 * melt_mol.get("Fe2O3", 0.0) + 2.0 * required_delta_fe2o3_mol
    ) / total_fe_mol
    assert target_ferric <= 1.0
    monkeypatch.setattr(
        fe_redox_respeciation,
        "kress91_fe3_over_sigma_fe",
        lambda **_: target_ferric,
    )
    # Premise: _make_sim starts with no overhead gas. The 0.05 mol below is
    # therefore the entire prior-hour O2 pool before this test's transitions.
    prior_overhead_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    assert prior_overhead_o2_mol == pytest.approx(0.0)
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.05},
        source="test prior-hour overhead oxygen",
        material_origin="feedstock",
    )
    before_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    o2_molar_mass_kg_mol = OXYGEN_MOLAR_MASS_KG_PER_MOL
    fe_data = sim.vapor_pressures["metals"]["Fe"]
    fe_stoich = sim._evaporation_stoich("Fe", fe_data)
    fe_rate_kg_hr = (
        2.0 * o2_molar_mass_kg_mol
        / float(fe_stoich["O2_per_product_kg"])
    )
    _fe_condensed, fe_transition = sim._credit_evaporation_transition(
        "Fe",
        fe_rate_kg_hr,
        fe_rate_kg_hr,
        fe_data,
        return_transition=True,
    )
    cro2_data = sim.vapor_pressures["oxide_vapors"]["CrO2"]
    cro2_stoich = sim._evaporation_stoich("CrO2", cro2_data)
    cro2_rate_kg_hr = (
        0.20 * o2_molar_mass_kg_mol
        / abs(float(cro2_stoich["O2_per_product_kg"]))
    )
    _cro2_condensed, cro2_transition = sim._credit_evaporation_transition(
        "CrO2",
        cro2_rate_kg_hr,
        cro2_rate_kg_hr,
        cro2_data,
        return_transition=True,
    )
    assert fe_transition is not None
    assert cro2_transition is not None
    evaporated_feo_mol = _transition_account_species_mol(
        sim,
        fe_transition,
        side="debits",
        account="process.cleaned_melt",
        species="FeO",
    )
    total_fe_after_evaporation_mol = total_fe_mol - evaporated_feo_mol
    target_fe2o3_after_evaporation_mol = (
        target_ferric * total_fe_after_evaporation_mol / 2.0
    )
    expected_required_o2_mol = max(
        0.0,
        target_fe2o3_after_evaporation_mol - initial_fe2o3_mol,
    ) * 0.5
    # Premise: ledger transitions debit/credit the real O2 traffic in order.
    # Algebra: 0.05 mol prior + 2.00 mol from FeO-path Fe vapour − 0.20 mol
    # consumed by CrO2 vapour = 1.85 mol available to settle. Units are mol
    # O2 throughout; the 1-hour transition rates use kg product/h times
    # kg O2/kg product, and M(O2) converts those legs to mol. Limit: the
    # settle may debit only its funded Fe2O3 demand; the later bleed sees the
    # remaining pool, so replaying a gross coproduct subtraction must refuse.
    assert _transition_account_species_mol(
        sim,
        fe_transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    ) == pytest.approx(2.0)
    assert _transition_account_species_mol(
        sim,
        cro2_transition,
        side="debits",
        account="process.overhead_gas",
        species="O2",
    ) == pytest.approx(0.20)
    o2_before_settle = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    assert o2_before_settle == pytest.approx(1.85)
    sim._settle_evaporative_redox_after_batch(
        same_hour_inlet_o2_mol=0.0,
    )
    diagnostic = sim._fe_redox_respeciation_diagnostics_this_hr[-1]

    assert diagnostic["status"] == "ok"
    # Premise: FeO-path metal evaporation removes Fe atoms before Kress
    # respeciation. Algebra: Fe2O3_target = f_Fe3 * Fe_after / 2, and
    # O2_required = 0.5 * (Fe2O3_target - Fe2O3_initial). Units are mol Fe
    # and mol O2. This pins the committed post-evaporation melt; no Fe is
    # removed in the CrO2 step.
    assert diagnostic["required_o2_mol"] == pytest.approx(
        expected_required_o2_mol, rel=1.0e-12
    )
    assert diagnostic["available_o2_mol"] == pytest.approx(1.85)
    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "fe_redox_respeciation"
    )
    assert _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.overhead_gas",
        species="O2",
    ) == pytest.approx(expected_required_o2_mol, rel=1.0e-12)
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(1.85 - expected_required_o2_mol, rel=1.0e-12)
    # Sanity: every real transition conserves oxygen atoms; the respeciation
    # changes ledger accounts, not the closed-system total. The invariant
    # atom balance must also remain under the unchanged global mass gate.
    after_o = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    assert after_o == pytest.approx(before_o, rel=0.0, abs=2.0 * math.ulp(before_o))
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5.0e-12


def test_mixed_origin_overhead_oxygen_allows_partial_respeciation_withdrawal(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim._reset_redox_source_diagnostics_for_hour()
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(0.0)
    # The commanded inlet is a reagent input; same-hour SiO evaporation below
    # supplies feedstock-origin coproduct O2 through its balanced transition.
    inlet_o2_mol = 0.05
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": inlet_o2_mol},
        source="same-hour carrier inlet oxygen",
        material_origin="reagent",
    )
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    sio_stoich = sim._evaporation_stoich("SiO", sio_data)
    coproduct_o2_mol = 0.20
    sio_rate_kg_hr = (
        coproduct_o2_mol
        * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / float(sio_stoich["O2_per_product_kg"])
    )
    _sio_credited, sio_transition = sim._credit_evaporation_transition(
        "SiO",
        sio_rate_kg_hr,
        sio_rate_kg_hr,
        sio_data,
        apply_evaporative_redox_source_terms=False,
        return_transition=True,
    )
    assert sio_transition is not None
    assert _transition_account_species_mol(
        sim,
        sio_transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    ) == pytest.approx(coproduct_o2_mol)

    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    total_fe_mol = melt_mol.get("FeO", 0.0) + 2.0 * melt_mol.get(
        "Fe2O3", 0.0
    )
    target_delta_fe2o3_mol = 0.60
    target_ferric = (
        2.0 * melt_mol.get("Fe2O3", 0.0) + 2.0 * target_delta_fe2o3_mol
    ) / total_fe_mol
    assert target_ferric <= 1.0
    monkeypatch.setattr(
        fe_redox_respeciation,
        "kress91_fe3_over_sigma_fe",
        lambda **_: target_ferric,
    )

    # Premise: 0.05 mol inlet O2 carries 0.10 mol reagent O; SiO2 -> SiO +
    # 1/2 O2 gives 0.40 mol SiO with 0.20 mol coproduct O2, carrying 0.40 mol
    # feedstock O in each species. The target's 0.60 mol Fe2O3 increase needs
    # 0.30 mol O2 = 0.60 mol O, but the O2 molecules supply only 0.25 mol O2
    # = 0.50 mol O. A species-specific well-mixed withdrawal therefore debits
    # 0.10 mol reagent O + 0.40 mol feedstock O from O2 and leaves all 0.40 mol
    # O on SiO untouched. Units are mol O2 or mol O-atoms as labeled. Limits:
    # inlet-only O2 is all reagent, coproduct-only O2 is all feedstock, and a
    # zero-O2 debit draws neither; the SiO oxygen never enters any O2 share.
    overhead_o2_before = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    assert overhead_o2_before == pytest.approx(
        inlet_o2_mol + coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    origins_before = (
        sim.atom_ledger.origin_atom_moles_by_account()
        ["process.overhead_gas"]["O"]
    )
    assert origins_before["reagent"] > 0.0
    assert origins_before["feedstock"] > 0.0
    total_o_before = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )

    sim._settle_evaporative_redox_after_batch(
        same_hour_inlet_o2_mol=inlet_o2_mol,
    )

    diagnostic = sim._fe_redox_respeciation_diagnostics_this_hr[-1]
    assert diagnostic["respeciation_status"] == "partial"
    assert diagnostic["available_o2_mol"] == pytest.approx(
        inlet_o2_mol + coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert diagnostic["required_o2_mol"] == pytest.approx(
        0.5 * target_delta_fe2o3_mol, rel=0.0, abs=1.0e-14
    )
    assert diagnostic["applied_o2_mol"] == pytest.approx(
        inlet_o2_mol + coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert diagnostic["unfunded_o2_mol"] == pytest.approx(
        0.05, rel=0.0, abs=1.0e-14
    )
    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "fe_redox_respeciation"
    )
    transition.validate_conservation(sim.species_formula_registry)
    o2_debit = next(
        lot
        for lot in transition.debits
        if lot.account == "process.overhead_gas" and "O2" in lot.species_kg
    )
    debit_o_atoms_mol = 2.0 * (inlet_o2_mol + coproduct_o2_mol)
    total_overhead_o_atoms_mol = math.fsum(origins_before.values())
    assert debit_o_atoms_mol == pytest.approx(0.50, rel=0.0, abs=1.0e-14)
    assert total_overhead_o_atoms_mol == pytest.approx(
        0.90, rel=0.0, abs=1.0e-14
    )
    assert o2_debit.attribution_method_by_element["O"] == "tracked"
    assert o2_debit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.10, rel=0.0, abs=1.0e-14
    )
    assert o2_debit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        0.40, rel=0.0, abs=1.0e-14
    )
    fe2o3_credit = next(
        lot
        for lot in transition.credits
        if lot.account == "process.cleaned_melt" and "Fe2O3" in lot.species_kg
    )
    # Premise: the O2-limited 0.50 mol Fe2O3 increment uses 1.00 mol FeO
    # oxygen plus 0.50 mol O atoms from the mixed 0.25 mol O2 debit. Algebra:
    # FeO contributes 1.00 feedstock O; O2 contributes 0.10 reagent + 0.40
    # feedstock O, while its Fe source contributes 1.00 feedstock Fe. Units
    # are mol atoms; SiO's separate 0.40 mol O is not a redox source.
    assert fe2o3_credit.origin_atom_moles["feedstock"]["Fe"] == pytest.approx(
        1.0, rel=0.0, abs=1.0e-14
    )
    assert fe2o3_credit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        1.4, rel=0.0, abs=1.0e-14
    )
    assert fe2o3_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.1, rel=0.0, abs=1.0e-14
    )
    origins_after = (
        sim.atom_ledger.origin_atom_moles_by_account()
        ["process.overhead_gas"]["O"]
    )
    for origin in origins_before:
        expected = 0.40 if origin == "feedstock" else 0.0
        assert origins_after.get(origin, 0.0) == pytest.approx(
            expected, rel=0.0, abs=1.0e-14
        )
    # The O2 species is exhausted, leaving the SiO's own 0.40 mol O as
    # feedstock-origin overhead oxygen; its species pool was not debited.
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)
    assert sim.atom_ledger._species_origin_shares[
        "process.overhead_gas"
    ]["O"]["SiO"] == {"feedstock": 1.0}
    assert "O2" not in sim.atom_ledger._species_origin_shares[
        "process.overhead_gas"
    ].get("O", {})
    total_o_after = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    # Premise: this snapshot was taken after the 0.05 mol inlet-O2 and SiO
    # coproduct loads. The redox transition moves oxygen from overhead O2 to
    # Fe2O3 without adding or removing it; all terms are mol O-atoms. Limit:
    # species-origin assertions above separately prove the reagent share and
    # that SiO's own oxygen was not part of the O2 debit.
    assert total_o_after == pytest.approx(
        total_o_before,
        rel=0.0,
        abs=2.0 * math.ulp(total_o_before),
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5.0e-12


def test_hourly_carrier_inlet_and_sio_coproduct_keep_species_origin_pools(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.temperature_C = 1600.0
    total_o_before = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    inlet_o2_mol = 0.05
    coproduct_o2_mol = 0.20
    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    total_fe_mol = melt_mol.get("FeO", 0.0) + 2.0 * melt_mol.get(
        "Fe2O3", 0.0
    )
    target_delta_fe2o3_mol = 0.60
    target_ferric = (
        2.0 * melt_mol.get("Fe2O3", 0.0) + 2.0 * target_delta_fe2o3_mol
    ) / total_fe_mol
    monkeypatch.setattr(
        fe_redox_respeciation,
        "kress91_fe3_over_sigma_fe",
        lambda **_: target_ferric,
    )
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    sio_rate_kg_hr = (
        coproduct_o2_mol
        * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / float(sim._evaporation_stoich("SiO", sio_data)["O2_per_product_kg"])
    )

    def synthetic_surface_evaporation(_equilibrium):
        flux = EvaporationFlux(species_kg_hr={"SiO": sio_rate_kg_hr})
        flux.update_totals()
        return flux

    monkeypatch.setattr(
        sim, "_apply_oxygen_reservoir_exchange",
        lambda *, gate_authority=None: None,
    )
    monkeypatch.setattr(sim, "_apply_o2_bubbler", lambda *, gate_authority=None: {})
    monkeypatch.setattr(sim, "_apply_char_feo_reduction", lambda: None)
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", lambda **_: {})
    monkeypatch.setattr(
        sim,
        "_update_temperature",
        lambda: setattr(sim.melt, "temperature_C", 1600.0),
    )
    monkeypatch.setattr(
        sim,
        "_melt_redox_temperature_shift_is_liquid",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        sim,
        "_refresh_oxygen_reservoir_transport_pO2_for_vapor",
        lambda: None,
    )
    monkeypatch.setattr(
        sim, "_get_equilibrium",
        lambda *, run_post_equilibrium_sulfsat=True: SimpleNamespace(),
    )
    monkeypatch.setattr(
        sim,
        "_calculate_surface_closed_evaporation",
        synthetic_surface_evaporation,
    )
    monkeypatch.setattr(
        sim,
        "_apply_c0_bakeout",
        lambda **_: {"provider_status": "not_applicable"},
    )
    monkeypatch.setattr(
        sim,
        "_configure_condensation_operating_conditions",
        lambda _flux: None,
    )
    monkeypatch.setattr(
        sim,
        "_apply_lab_surface_temperatures",
        lambda **_: None,
    )
    monkeypatch.setattr(
        sim.overhead_model,
        "_resolve_surface_carrier_flow",
        lambda *_args, **_kwargs: (0.01, False),
    )
    monkeypatch.setattr(
        sim.overhead_model,
        "_surface_inlet_oxygen_flow_mol_s",
        lambda *_args, **_kwargs: inlet_o2_mol / 3600.0,
    )
    monkeypatch.setattr(
        sim,
        "_surface_backpressure_vector_for_flux",
        lambda flux, *, equilibrium_pressures_Pa=None: {"O2": 1.0e5, "SiO": 1.0e3},
    )

    def commit_sio_producer(flux):
        sim._surface_backpressure_diagnostic = {
            "carrier_molar_flow_mol_s": 0.01,
            "carrier_gas": "N2",
        }
        sim._credit_evaporation_transition(
            "SiO",
            sio_rate_kg_hr,
            sio_rate_kg_hr,
            sio_data,
            apply_evaporative_redox_source_terms=False,
        )
        sim._ledger_committed_evap_flux_this_tick = flux
        return flux

    monkeypatch.setattr(sim, "_route_to_condensation", commit_sio_producer)
    settle = sim._settle_evaporative_redox_after_batch
    observed: dict[str, Any] = {}

    def capture_settle(*, same_hour_inlet_o2_mol: float) -> None:
        observed["external_o2_before_settle"] = (
            sim._o2_bubbler_external_o2_overhead_mol()
        )
        observed["species_o_before_settle"] = {
            species: dict(origins)
            for species, origins in (
                sim.atom_ledger._species_origin_shares[
                    "process.overhead_gas"
                ]["O"].items()
            )
        }
        settle(same_hour_inlet_o2_mol=same_hour_inlet_o2_mol)
        observed["species_o_after_settle"] = {
            species: dict(origins)
            for species, origins in (
                sim.atom_ledger._species_origin_shares[
                    "process.overhead_gas"
                ]["O"].items()
            )
        }

    monkeypatch.setattr(sim, "_settle_evaporative_redox_after_batch", capture_settle)

    # Premise: the production hour books 0.05 mol inlet O2, then commits
    # 0.20 mol coproduct O2 and 0.40 mol SiO from SiO2 -> SiO + 1/2 O2,
    # leaving 0.40 mol O held in SiO. Algebra: 4 FeO + O2 -> 2 Fe2O3 means
    # the 0.60 mol Fe2O3 target needs 0.30 mol O2; only 0.05 + 0.20 = 0.25 mol
    # is offered. Kinetics set uptake U. Its 2U mol O debit draws reagent
    # and feedstock in shares 0.05/0.25 and 0.20/0.25, excluding SiO oxygen.
    # Units are mol molecules / mol O-atoms as labeled.
    # Limits: setting either source to zero leaves the other source's origin
    # share, and with zero O2 no respeciation oxygen is withdrawn.
    sim.step()

    assert observed["external_o2_before_settle"] == pytest.approx(
        inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    before_settle = observed["species_o_before_settle"]
    assert before_settle["O2"]["reagent"] == pytest.approx(
        0.20, rel=0.0, abs=1.0e-14
    )
    assert before_settle["O2"]["feedstock"] == pytest.approx(
        0.80, rel=0.0, abs=1.0e-14
    )
    assert before_settle["SiO"] == {"feedstock": 1.0}
    redox_transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "fe_redox_respeciation"
    )
    o2_debit = next(
        lot
        for lot in redox_transition.debits
        if lot.account == "process.overhead_gas" and "O2" in lot.species_kg
    )
    uptake = sim._fe_redox_respeciation_diagnostics_this_hr[-1]["melt_o2_uptake_mol"]
    assert 0.0 < uptake < inlet_o2_mol + coproduct_o2_mol
    debit_o = math.fsum(atoms["O"] for atoms in o2_debit.origin_atom_moles.values())
    assert debit_o == pytest.approx(2.0 * uptake, rel=0.0, abs=1.0e-14)
    for origin, share in (("reagent", 0.20), ("feedstock", 0.80)):
        assert o2_debit.origin_atom_moles[origin]["O"] / debit_o == pytest.approx(
            share, rel=0.0, abs=1.0e-14
        )
    after_settle = observed["species_o_after_settle"]
    assert after_settle["SiO"] == {"feedstock": 1.0}
    assert after_settle["O2"] == pytest.approx(before_settle["O2"], rel=0.0, abs=1.0e-14)
    total_o_after = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    # Premise: the hourly snapshot precedes the commanded inlet load. Algebra:
    # 0.05 mol inlet O2 adds 2*0.05=0.10 mol O-atoms, then producer and redox
    # transitions only move those atoms. Units are mol O-atoms. Limit: this is
    # the production-hour path; the direct redox test snapshots after loading.
    assert total_o_after == pytest.approx(
        total_o_before + 2.0 * inlet_o2_mol,
        rel=0.0,
        abs=2.0 * math.ulp(total_o_before),
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) < 5.0e-12


def test_production_hour_partial_cleaned_melt_o_debit_is_pro_rata(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.campaign = CampaignPhase.C2A
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim._reset_redox_source_diagnostics_for_hour()

    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    feedstock_melt_o_input_mol = math.fsum(
        float(mol)
        * float(
            resolve_species_formula(
                species, sim.species_formula_registry
            ).elements.get("O", 0.0)
        )
        for species, mol in melt_mol.items()
    )
    total_fe_mol = melt_mol.get("FeO", 0.0) + 2.0 * melt_mol.get(
        "Fe2O3", 0.0
    )
    delta_fe2o3_mol = 0.10
    target_ferric = (
        2.0 * melt_mol.get("Fe2O3", 0.0) + 2.0 * delta_fe2o3_mol
    ) / total_fe_mol
    monkeypatch.setattr(
        fe_redox_respeciation,
        "kress91_fe3_over_sigma_fe",
        lambda **_: target_ferric,
    )
    # 4 FeO + O2 -> 2 Fe2O3: 0.10 mol Fe2O3 needs 0.05 mol reagent O2.
    # The oxidation leaves reagent O in Fe2O3 beside feedstock O in the
    # remaining melt, which makes a later account-level O debit mixed-origin.
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": delta_fe2o3_mol / 2.0},
        source="production-hour mixed-melt oxygen",
        material_origin="reagent",
    )
    # The loaded O2 contributes two reagent O atoms per O2 molecule; the
    # oxidation consumes its full stoichiometric amount. These input lots,
    # rather than the post-commit origin bucket, define the expected melt mix.
    melt_o_input_by_origin = {
        "feedstock": feedstock_melt_o_input_mol,
        "reagent": 2.0 * (delta_fe2o3_mol / 2.0),
    }
    assert sim._apply_fe_redox_respeciation()["status"] == "ok"
    assert melt_o_input_by_origin["reagent"] > 0.0
    assert melt_o_input_by_origin["feedstock"] > 0.0

    fe_data = sim.vapor_pressures["metals"]["Fe"]
    fe_rate_kg_hr = 1.0e-5
    flux = EvaporationFlux(
        species_kg_hr={"Fe": fe_rate_kg_hr},
        total_kg_hr=fe_rate_kg_hr,
    )
    flux.update_totals()
    committed = []

    monkeypatch.setattr(
        sim.campaign_mgr,
        "apply_lab_schedule_controls",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        sim.campaign_mgr,
        "apply_c2a_staged_gas_controls",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        sim, "_apply_c2a_knudsen_pressure_adjustment", lambda: None
    )
    monkeypatch.setattr(sim, "_apply_teststand_chamber_pressure", lambda: None)
    monkeypatch.setattr(sim, "_update_temperature", lambda: None)
    monkeypatch.setattr(
        sim,
        "_apply_oxygen_reservoir_exchange",
        lambda **_: sim.melt.oxygen_reservoir,
    )
    monkeypatch.setattr(sim, "_apply_o2_bubbler", lambda *, gate_authority=None: {})
    monkeypatch.setattr(sim, "_apply_char_feo_reduction", lambda: None)
    monkeypatch.setattr(sim, "_apply_fe_redox_respeciation", lambda **_: {})
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", lambda **_: {})
    monkeypatch.setattr(
        sim, "_refresh_oxygen_reservoir_transport_pO2_for_vapor", lambda: None
    )
    monkeypatch.setattr(
        sim,
        "_get_equilibrium",
        lambda *, run_post_equilibrium_sulfsat=True: SimpleNamespace(liquid_fraction=1.0),
    )
    monkeypatch.setattr(sim, "_calculate_surface_closed_evaporation", lambda _eq: flux)
    monkeypatch.setattr(
        sim,
        "_apply_c0_bakeout",
        lambda **_: {"provider_status": "not_applicable"},
    )
    monkeypatch.setattr(
        sim, "_configure_condensation_operating_conditions", lambda _flux: None
    )
    monkeypatch.setattr(sim, "_apply_lab_surface_temperatures", lambda **_: None)

    def commit_hour_flux(hour_flux):
        _credited, transition = sim._credit_evaporation_transition(
            "Fe",
            fe_rate_kg_hr,
            fe_rate_kg_hr,
            fe_data,
            return_transition=True,
        )
        assert transition is not None
        committed.append(transition)
        sim._ledger_committed_evap_flux_this_tick = hour_flux
        return hour_flux

    monkeypatch.setattr(sim, "_route_to_condensation", commit_hour_flux)
    monkeypatch.setattr(
        sim,
        "_surface_backpressure_vector_for_flux",
        lambda flux, *, equilibrium_pressures_Pa=None: {"Fe": 20.0},
    )
    monkeypatch.setattr(
        sim,
        "_settle_evaporative_redox_after_batch",
        lambda **_: None,
    )

    sim.step()

    assert len(committed) == 1
    committed[0].validate_conservation(sim.species_formula_registry)
    feo_debit = next(
        lot
        for lot in committed[0].debits
        if lot.account == "process.cleaned_melt" and "FeO" in lot.species_kg
    )
    o_debit_by_origin = {
        origin: float(values.get("O", 0.0))
        for origin, values in feo_debit.origin_atom_moles.items()
    }
    total_o_debit = math.fsum(
        float(mol)
        * float(
            resolve_species_formula(
                species, sim.species_formula_registry
            ).elements.get("O", 0.0)
        )
        for species, mol in feo_debit.species_moles_for(
            sim.species_formula_registry
        ).items()
    )
    assert feo_debit.attribution_method_by_element["O"] == "tracked"
    # Premise: this is a partial FeO loss from the loaded melt. Algebra: its
    # O debit W is positive and less than the input O inventory I; both are
    # mol O-atoms. Limit: this test's 0.05 mol O2 dose and one FeO carrier.
    assert 0.0 < total_o_debit < math.fsum(
        melt_o_input_by_origin.values()
    )
    # Premise: d-072 treats the melt as one well-mixed reservoir; the input
    # origin amounts above are feedstock melt O and O added by 0.05 mol O2.
    # Algebra: each origin debit is physical W*I_origin/sum(I); units are mol
    # O-atoms. Limit: explicit origin mappings override this pool ratio, and
    # local lance-plume zoning is not modelled.
    assert o_debit_by_origin["reagent"] == pytest.approx(
        total_o_debit
        * melt_o_input_by_origin["reagent"]
        / math.fsum(melt_o_input_by_origin.values()),
        rel=1.0e-12,
        abs=1.0e-14,
    )
    assert o_debit_by_origin["feedstock"] == pytest.approx(
        total_o_debit
        * melt_o_input_by_origin["feedstock"]
        / math.fsum(melt_o_input_by_origin.values()),
        rel=1.0e-12,
        abs=1.0e-14,
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_solid_evaporative_buffer_o2_drains_to_headspace_at_fO2_hold(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 0.2
    sim._reset_redox_source_diagnostics_for_hour()
    buffer_credit_mol = 1000.0
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": buffer_credit_mol},
        source="test constructed evaporative buffer credit",
        material_origin="feedstock",
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = 78.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    sim._fe_redox_internal_o2_capacity_mol_this_hr = buffer_credit_mol
    monkeypatch.setattr(
        sim,
        "_melt_redox_temperature_shift_is_liquid",
        lambda *_args, **_kwargs: False,
    )
    before_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    before_buffer_o2 = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    transitions_before = len(sim.atom_ledger.transitions)

    sim._settle_evaporative_redox_after_batch(
        same_hour_inlet_o2_mol=0.0,
    )

    after_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    after_buffer_o2 = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    diagnostic = sim._fe_redox_respeciation_diagnostics_this_hr[-1]
    drain = sim.atom_ledger.transitions[transitions_before]
    assert diagnostic["respeciation_status"] == "skipped_solid"
    assert diagnostic["reason"] == "fe_redox_respeciation_not_liquid"
    assert "EXCESS_OXYGEN_TO_GAS" in diagnostic["flags"]
    assert diagnostic["excess_o2_to_headspace_mol"] == pytest.approx(
        buffer_credit_mol,
    )
    assert before_buffer_o2 == pytest.approx(buffer_credit_mol)
    assert after_buffer_o2 == pytest.approx(0.0)
    assert after_overhead_o2 - before_overhead_o2 == pytest.approx(
        buffer_credit_mol,
    )
    assert sim._current_melt_redox_fO2_log() == pytest.approx(78.0)
    assert drain.name == "oxygen_reservoir_exchange"
    drain.validate_conservation(sim.species_formula_registry)


@pytest.mark.nightly
@pytest.mark.cpu_budget(1800)
def test_default_lunar_redox_runaway_acceptance(monkeypatch) -> None:
    from simulator.core import (
        _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE,
        _MeltRedoxLiquidusFloorFallback,
    )
    from simulator.runner import PyrolysisRun
    from simulator.session import DecisionPolicy, drive_session

    run = PyrolysisRun(
        feedstock_id="lunar_mare_low_ti", campaign="C0", hours=400,
        mass_kg=1000.0, allow_fallback_vapor=True,
        allow_unmeasured_alpha_fallback=True,
    )
    session = run._start_session()
    sim = session.simulator
    hot_hours = set()
    c6_releases = []
    # Sample at the decision, before later bookings change the evaluated bulk.
    # d-517 positive cases live in test_liquid_feo_current_domain.py under
    # test_silica_free_floor_authority and test_floor_follows_evaluated_gate_bulk.
    c6_checks = []
    c6_hours = 0
    respeciate = sim._apply_fe_redox_respeciation

    def record_c6_gate(**kwargs):
        if sim.melt.campaign == CampaignPhase.C6:
            gate = kwargs.get("gate_authority")
            if "gate_authority" not in kwargs:
                gate = sim._resolved_melt_redox_gate_authority()
            floor = isinstance(gate, _MeltRedoxLiquidusFloorFallback) or (
                gate is not None and gate.get("source") == _KRESS91_LIQUID_CALIBRATION_FLOOR_SOURCE
            )
            inputs = sim._silicate_provider_melt_inputs(ChemistryIntent.GATE_LIQUID_FRACTION)
            bulk = {}
            sim._freeze_gate_magemin_domain_identity_and_reason(inputs, evaluated_bulk=bulk)
            assert bulk
            c6_checks.append((sim.melt.temperature_C, floor, bulk.get("SiO2", 0.0)))
        return respeciate(**kwargs)

    monkeypatch.setattr(sim, "_apply_fe_redox_respeciation", record_c6_gate)
    initial_iron_atoms = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("Fe", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    transition_count = len(sim.atom_ledger.transitions)
    for result in drive_session(session, 400, DecisionPolicy.AUTO_APPLY):
        snapshot = result.snapshot
        assert abs(snapshot.mass_balance_error_pct) <= 5e-12
        if sim.melt.hour in (167, 168):
            hot_hours.add(sim.melt.hour)
            assert sim._current_melt_redox_fO2_log() <= math.log10(
                sim.melt.p_total_mbar / 1000.0,
            )
        # The live campaign may already be the successor after a finishing
        # hour; the snapshot identifies the campaign that produced the hour.
        if snapshot.campaign == CampaignPhase.C6:
            # Match in commit order, including repeated equal-sized draws.
            committed = iter(
                t for t in sim.atom_ledger.transitions[transition_count:]
                if t.reason == fe_redox_respeciation.TRANSITION_NAME
            )
            c6_hours += 1
            assert c6_checks
            for row, (temperature, floor, silica) in zip(
                sim._fe_redox_respeciation_diagnostics_this_hr, c6_checks, strict=True
            ):
                withheld = row.get("reason") == "no_admissible_liquidus_authority"
                expected = (
                    floor and 1200.0 < temperature < 1800.0
                    and not 30.0 <= silica <= 80.0
                )
                assert withheld == expected, (sim.melt.hour, temperature, floor, silica)
                if row.get("direction") == "reducing":
                    # 2 Fe2O3 -> 4 FeO + O2. Count the release at the
                    # reaction, before any buffer exchange moves it again.
                    if "transition_name" in row:
                        transition = next(committed)
                        assert transition.name == row["transition_name"]
                        transition.validate_conservation(sim.species_formula_registry)
                        ferric = _cleaned_melt_debit_mol(sim, transition, "Fe2O3")
                        o2 = sum(
                            _transition_account_species_mol(
                                sim, transition, side="credits", account=account, species="O2",
                            )
                            for account in ("process.overhead_gas", "reservoir.fo2_buffer")
                        )
                        if o2 > 0.0:
                            c6_releases.append(o2)
                        assert o2 == pytest.approx(ferric / 2.0, abs=1e-12)
                elif row.get("direction") == "oxidizing":
                    # 4 FeO + O2 -> 2 Fe2O3. Demand and available O2 are
                    # separate limits in mol O2. Below the Fe2O3 resolution
                    # the entire demand remains unfunded, however large.
                    required = float(row["required_o2_mol"])
                    funded = min(required, float(row["available_o2_mol"]),
                                 float(row["current_feo_mol"]) / 4.0)
                    assert required > 0.0
                    if 2.0 * funded <= fe_redox_respeciation.NOOP_MOL:
                        assert row["status"] == "refused"
                        assert "transition_name" not in row
                        assert row["applied_o2_mol"] == 0.0
                        assert row["unfunded_o2_mol"] == required
                        continue
                    assert row["status"] == "ok"
                    assert row["applied_o2_mol"] == pytest.approx(
                        funded, rel=1e-12, abs=1e-12
                    )
                    assert row["unfunded_o2_mol"] == pytest.approx(
                        required - funded, rel=0.0, abs=1e-12
                    )
                    transition = next(committed)
                    assert transition.name == row["transition_name"]
                    assert _transition_account_species_mol(
                        sim, transition, side="debits",
                        account=row["o2_account"], species="O2",
                    ) == pytest.approx(funded, rel=1e-12, abs=1e-12)
            assert next(committed, None) is None
            c6_checks.clear()
        transition_count = len(sim.atom_ledger.transitions)
    assert sim.is_complete()
    assert hot_hours == {167, 168}
    from tests.chemistry.test_condensation_green_pins import (
        deterministic_gate_payload,
    )

    deterministic_gate_payload(sim)
    assert c6_hours > 0
    assert not c6_releases
    final_iron_atoms = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("Fe", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    # Premise: the closure contract bounds relative error. The owner is
    # RUNNER_MASS_BALANCE_LIMIT_PCT, imported as MASS_BALANCE_MAX_PCT.
    # Algebra: |final - initial| <= initial * pct/100.
    # Unit check: mol vs mol.
    # Limiting value: 2359 mol x 5e-14 = 1.2e-10 mol, about 260 ulp,
    # against a measured -8 ulp. The bound still catches any real leak
    # bigger than one ten-billionth.
    assert final_iron_atoms == pytest.approx(
        initial_iron_atoms,
        rel=0.0,
        abs=initial_iron_atoms * MASS_BALANCE_MAX_PCT / 100,
    )


def _transition_account_o2_equiv_mol(
    sim: PyrolysisSimulator,
    transition,
    *,
    side: str,
    account: str,
    species: str,
) -> float:
    formula = resolve_species_formula(species, sim.species_formula_registry)
    oxygen_atoms = float(formula.elements.get("O", 0.0) or 0.0)
    return 0.5 * oxygen_atoms * _transition_account_species_mol(
        sim,
        transition,
        side=side,
        account=account,
        species=species,
    )


def _record_unfunded_respeciation(sim):
    # Settlement enriches the attempt recorded by the Fe provider.
    diagnostic = {}
    sim._fe_redox_respeciation_diagnostics_this_hr.append(diagnostic)
    return diagnostic


@pytest.mark.parametrize("outflow", [False, True])
def test_step_orders_passive_exchange_sources_native_split_and_evaporation(
    monkeypatch, outflow,
) -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    sim.start_campaign(CampaignPhase.C3_NA)
    sim.melt.campaign_hour = 1
    sim._overhead_headspace_config["enabled"] = outflow
    order: list[str] = []

    def fake_exchange():
        order.append("passive_exchange")
        return sim.melt.oxygen_reservoir

    def fake_bubbler():
        order.append("o2_bubbler")
        return {}

    def fake_native_split(*, sample_time_h=None):
        order.append("native_split")
        return {}

    def fake_respeciation(**_kwargs):
        order.append("settlement" if "outflow_uptake_mol" in _kwargs else "fe_redox_respeciation")
        return _record_unfunded_respeciation(sim)

    def fake_equilibrium():
        order.append("equilibrium")
        return SimpleNamespace()

    def fake_evaporation(_equilibrium):
        order.append("evaporation")
        flux = EvaporationFlux(species_kg_hr={"SiO": 1.0e-6})
        flux.update_totals()
        return flux

    def fake_evaporative_source(_transition, *, exchange_direction):
        order.append("evaporative_redox_source_terms")
        return None

    def fake_route(_evap_flux):
        order.append("condensation_route")
        sim._apply_evaporative_redox_source_terms(
            object(),
            exchange_direction="redox_source:evaporative_loss",
        )
        return _evap_flux

    monkeypatch.setattr(sim, "_apply_oxygen_reservoir_exchange", fake_exchange)
    monkeypatch.setattr(sim, "_apply_o2_bubbler", fake_bubbler)
    monkeypatch.setattr(sim, "_step_shuttle", lambda: order.append("c3_source"))
    monkeypatch.setattr(sim, "_apply_fe_redox_respeciation", fake_respeciation)
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", fake_native_split)
    monkeypatch.setattr(sim, "_get_equilibrium", fake_equilibrium)
    monkeypatch.setattr(sim, "_calculate_evaporation", fake_evaporation)
    monkeypatch.setattr(sim, "_apply_analytic_evaporation_depletion", lambda flux: flux)
    monkeypatch.setattr(sim, "_configure_condensation_operating_conditions", lambda flux: None)
    monkeypatch.setattr(sim, "_apply_lab_surface_temperatures", lambda *, sample_time_h: None)
    monkeypatch.setattr(sim, "_route_to_condensation", fake_route)
    monkeypatch.setattr(
        sim,
        "_apply_evaporative_redox_source_terms",
        fake_evaporative_source,
    )

    sim.step()

    sources = ["o2_bubbler", "c3_source"]
    evaporation = [
        "native_split", "equilibrium", "evaporation", "condensation_route",
        "evaporative_redox_source_terms",
    ]
    if outflow:
        assert order == sources + evaporation + ["settlement"]
    else:
        assert order == (
            ["passive_exchange"] + sources + ["fe_redox_respeciation"]
            + evaporation + ["fe_redox_respeciation"]
        )


def test_c3_shuttle_na_and_na2_vapour_keep_mixed_parent_origins(
    monkeypatch,
) -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    # Premise: this production-hour case drives the finite-headspace carrier
    # path during the shuttle. Algebra requires V>0 for nRT/V; choose an
    # explicit 1 m^3 test vessel. Units are m^3. Limit: this config is local to
    # the test and does not imply a plant-volume default.
    headspace = dict(sim._overhead_headspace_config)
    headspace["enabled"] = True
    headspace["volume_m3"] = 1.0
    sim._configure_overhead_headspace(headspace_config=headspace)
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.campaign_hour = 1
    sim.melt.temperature_C = 1150.0
    sim.record.path = "A_staged"
    sim._freeze_gate_enabled = lambda: False

    rates_kg_hr = {"Na": 1.0e-5, "Na2": 1.0e-5}
    flux = EvaporationFlux(species_kg_hr=rates_kg_hr)
    flux.update_totals()
    before_evaporation: dict[str, Any] = {}

    def evaporation_after_shuttle(_equilibrium):
        before_evaporation["origins"] = (
            sim.atom_ledger.origin_atom_moles_by_account()
        )
        cleaned_na = before_evaporation["origins"].get(
            "process.cleaned_melt", {}
        ).get("Na", {})
        assert cleaned_na.get("feedstock", 0.0) > 0.0
        assert cleaned_na.get("reagent", 0.0) > 0.0
        return flux

    def total_na_by_origin() -> dict[str, float]:
        totals = {"feedstock": [], "reagent": []}
        for elements in sim.atom_ledger.origin_atom_moles_by_account().values():
            for origin in totals:
                amount = float(elements.get("Na", {}).get(origin, 0.0))
                totals[origin].append(amount)
        return {origin: math.fsum(parts) for origin, parts in totals.items()}

    monkeypatch.setattr(sim, "_update_temperature", lambda: None)
    monkeypatch.setattr(
        sim, "_establish_melt_redox_gate_authority_for_current_hour", lambda *, redox_state=None: None
    )
    monkeypatch.setattr(
        sim, "_apply_oxygen_reservoir_exchange",
        lambda *, gate_authority=None: None,
    )
    monkeypatch.setattr(sim, "_apply_o2_bubbler", lambda *, gate_authority=None: None)
    monkeypatch.setattr(sim, "_apply_char_feo_reduction", lambda: None)
    monkeypatch.setattr(
        sim, "_apply_fe_redox_respeciation", lambda **_: _record_unfunded_respeciation(sim)
    )
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", lambda **_: None)
    monkeypatch.setattr(
        sim, "_refresh_oxygen_reservoir_transport_pO2_for_vapor", lambda: None
    )
    monkeypatch.setattr(
        sim, "_get_equilibrium",
        lambda *, run_post_equilibrium_sulfsat=True: SimpleNamespace(),
    )
    monkeypatch.setattr(
        sim, "_calculate_surface_closed_evaporation", evaporation_after_shuttle
    )
    monkeypatch.setattr(sim, "_apply_c0_bakeout", lambda **_: {})
    monkeypatch.setattr(sim, "_configure_condensation_operating_conditions", lambda _: None)
    monkeypatch.setattr(
        sim, "_apply_lab_surface_temperatures", lambda **_: None
    )
    monkeypatch.setattr(sim, "_update_melt_composition", lambda _flux: None)
    monkeypatch.setattr(sim, "_get_turbine_spec", lambda: None)
    sim.condensation_model._knudsen_policy_configured = True

    class _NoCaptureRoute:
        remaining_by_species = dict(rates_kg_hr)
        condensation_authority_by_species = {}
        retained_in_source_by_species = {}
        stage3_reactive_alkali_by_species = {}
        wall_route_species_order = tuple(rates_kg_hr)
        wall_deposit_fraction_by_species = {}
        wall_deposit_account_fractions_by_species = {}
        wall_reaction_booking_by_species = {}

    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: _NoCaptureRoute(),
    )
    monkeypatch.setattr(
        sim, "_surface_backpressure_vector_for_flux",
        lambda flux, *, equilibrium_pressures_Pa=None: {},
    )
    monkeypatch.setattr(
        sim.overhead_model,
        "_resolve_surface_carrier_flow",
        lambda *_args, **_kwargs: (0.0, False),
    )

    # Premise: feedstock Na2O and the real C3 shuttle's reagent Na2O share the
    # cleaned-melt Na pool. Na/Na2 vapor each debit that same parent oxide;
    # each output's Na atoms must carry the debit's feedstock/reagent ratio.
    # Algebra: moles of output Na atoms are n(Na) and 2*n(Na2); all units are
    # mol-atoms. Limit: no condensation or later cartridge transfer is booked,
    # so the production hour's only post-shuttle Na movement is evaporation.
    sim.step()
    after_global_na = total_na_by_origin()
    initial_origins = before_evaporation["origins"]
    before_global_na = {
        origin: math.fsum(
            float(elements.get("Na", {}).get(origin, 0.0))
            for elements in initial_origins.values()
        )
        for origin in ("feedstock", "reagent")
    }

    for origin in ("feedstock", "reagent"):
        assert math.isclose(
            after_global_na[origin],
            before_global_na[origin],
            rel_tol=5.0e-14,
            abs_tol=0.0,
        )

    evaporation_transitions = [
        transition
        for transition in sim.atom_ledger.transitions
        if transition.name in {"evaporate_Na", "evaporate_Na2"}
    ]
    assert {transition.name for transition in evaporation_transitions} == {
        "evaporate_Na",
        "evaporate_Na2",
    }
    for transition in evaporation_transitions:
        vapor_species = transition.name.removeprefix("evaporate_")
        debit_atoms = {"feedstock": 0.0, "reagent": 0.0}
        credit_atoms = {"feedstock": 0.0, "reagent": 0.0}
        for lot in transition.debits:
            if lot.account != "process.cleaned_melt":
                continue
            for origin, elements in lot.origin_atom_moles.items():
                debit_atoms[origin] += float(elements.get("Na", 0.0))
        for lot in transition.credits:
            if lot.account != "process.overhead_gas":
                continue
            for origin, elements in lot.origin_atom_moles.items():
                credit_atoms[origin] += float(elements.get("Na", 0.0))
        assert debit_atoms["feedstock"] > 0.0
        assert debit_atoms["reagent"] > 0.0
        assert debit_atoms == pytest.approx(
            credit_atoms,
            rel=5.0e-14,
            abs=0.0,
        )
        expected_atoms = (
            rates_kg_hr[vapor_species]
            / resolve_species_formula(
                vapor_species, sim.species_formula_registry
            ).molar_mass_kg_per_mol()
            * float(
                resolve_species_formula(
                    vapor_species, sim.species_formula_registry
                ).elements["Na"]
            )
        )
        assert math.isclose(
            math.fsum(credit_atoms.values()),
            expected_atoms,
            rel_tol=5.0e-14,
            abs_tol=0.0,
        )

    overhead_mol = sim.atom_ledger.mol_by_account().get(
        "process.overhead_gas", {}
    )
    overhead_na_shares = sim.atom_ledger._species_origin_shares.get(
        "process.overhead_gas", {}
    ).get("Na", {})
    for species in ("Na", "Na2"):
        atoms_per_molecule = float(
            resolve_species_formula(
                species, sim.species_formula_registry
            ).elements["Na"]
        )
        physical_atoms = float(overhead_mol.get(species, 0.0)) * atoms_per_molecule
        shares = overhead_na_shares.get(species, {})
        if physical_atoms == 0.0:
            # An empty account drops its share vector with the zero stock.
            assert not shares
            continue
        assert shares
        # Premise: the share book stores composition, not a second atom stock.
        # Algebra: sum(origin shares)=1, and physical Na atoms are species mol
        # × Na coefficient. Units are dimensionless shares and mol Na-atoms.
        # Limit: only Na and Na2 are asserted in this isolated C3 test.
        assert math.fsum(shares.values()) == pytest.approx(
            1.0, rel=0.0, abs=4.0 * math.ulp(1.0)
        )
        assert physical_atoms * math.fsum(shares.values()) == pytest.approx(
            physical_atoms, rel=0.0, abs=0.0
        )


@pytest.mark.parametrize(
    ("campaign", "producer_attr", "producer_marker", "producer_result"),
    [
        (CampaignPhase.C5, "_step_mre", "mre_source", 0.0),
        (CampaignPhase.MRE_BASELINE, "_step_mre", "mre_source", 0.0),
        (CampaignPhase.C6, "_step_thermite", "c6_source", None),
        (
            CampaignPhase.C7_CA_ALUMINOTHERMIC,
            "_step_c7_ca_aluminothermic",
            "c7_source",
            None,
        ),
    ],
)
def test_step_orders_source_producers_before_native_split(
    monkeypatch,
    campaign,
    producer_attr,
    producer_marker,
    producer_result,
) -> None:
    sim = _make_sim()
    sim.melt.campaign = campaign
    sim.melt.campaign_hour = 1
    if campaign == CampaignPhase.C5:
        sim.melt.c5_enabled = True
    order: list[str] = []

    def fake_native_split(*, sample_time_h=None):
        order.append("native_split")
        return {}

    def fake_respeciation(**_kwargs):
        order.append("fe_redox_respeciation")
        return {}

    def fake_producer(**_kwargs):
        # Accepts producer-protocol kwargs (e.g. sample_time_h from the t-159
        # campaigns-elapsed authority) — this stub only records call order.
        order.append(producer_marker)
        return producer_result

    monkeypatch.setattr(
        sim,
        "_apply_oxygen_reservoir_exchange",
        lambda: order.append("passive_exchange") or sim.melt.oxygen_reservoir,
    )
    monkeypatch.setattr(
        sim,
        "_apply_o2_bubbler",
        lambda: order.append("o2_bubbler") or {},
    )
    monkeypatch.setattr(sim, producer_attr, fake_producer)
    monkeypatch.setattr(sim, "_apply_fe_redox_respeciation", fake_respeciation)
    monkeypatch.setattr(sim, "_apply_native_fe_saturation_split", fake_native_split)
    monkeypatch.setattr(
        sim,
        "_get_equilibrium",
        lambda: order.append("equilibrium") or SimpleNamespace(),
    )

    sim.step()

    assert order.index("passive_exchange") < order.index(producer_marker)
    assert order.index("passive_exchange") < order.index("o2_bubbler")
    assert order.index("o2_bubbler") < order.index(producer_marker)
    assert order.index(producer_marker) < order.index("fe_redox_respeciation")
    assert order.index("fe_redox_respeciation") < order.index("native_split")
    assert order.index("native_split") < order.index("equilibrium")


def _make_custom_feedstock_sim(
    feedstocks: dict[str, Any],
    feedstock_id: str,
    *,
    additives_kg: dict[str, float] | None = None,
) -> PyrolysisSimulator:
    setpoints = _load_yaml("setpoints.yaml")
    setpoints.setdefault("chemistry_kernel", {})["allow_fallback_vapor"] = True
    setpoints["chemistry_kernel"]["allow_unmeasured_alpha_fallback"] = True
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        feedstocks,
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch(feedstock_id, mass_kg=1000.0, additives_kg=additives_kg or {})
    return sim


def test_melt_fO2_log_exists_and_defaults_to_intrinsic_seed() -> None:
    melt = MeltState()

    assert hasattr(melt, "melt_fO2_log")
    assert hasattr(melt, "oxygen_reservoir")
    assert melt.fO2_log == pytest.approx(-9.0)
    assert melt.melt_fO2_log == pytest.approx(-9.0)
    assert melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(-9.0)
    assert melt.oxygen_reservoir.headspace_transport_pO2_bar == pytest.approx(1e-9)


def test_load_batch_seeds_melt_fO2_log_from_intrinsic_value() -> None:
    sim = _make_sim()
    intrinsic = sim._compute_intrinsic_melt_fO2()

    assert sim.melt.fO2_log == pytest.approx(intrinsic)
    assert sim.melt.melt_fO2_log == pytest.approx(intrinsic)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        intrinsic
    )
    assert sim.melt.oxygen_reservoir.reference_T_K is None


def test_intrinsic_melt_fo2_refuses_invalid_temperature() -> None:
    sim = _make_sim()

    for temperature_K in (math.nan, math.inf, -math.inf, 0.0, -1.0):
        with pytest.raises(
            ValueError,
            match="temperature_K must be finite and greater than zero",
        ):
            sim._compute_intrinsic_melt_fO2(temperature_K)


def test_load_batch_resets_hot_reference_temperature_on_reload() -> None:
    sim = _make_sim()
    sim._overhead_headspace_config["enabled"] = False
    sim.melt.temperature_C = 1600.0

    first = sim._apply_oxygen_reservoir_exchange()
    assert first.reference_T_K == pytest.approx(1600.0 + 273.15)

    sim.load_batch("lunar_mare_low_ti", mass_kg=1000.0)
    base_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    assert sim.melt.oxygen_reservoir.reference_T_K is None

    sim._overhead_headspace_config["enabled"] = False
    sim.melt.temperature_C = 1450.0
    seeded = sim._apply_oxygen_reservoir_exchange()

    assert seeded.reference_T_K == pytest.approx(1450.0 + 273.15)
    assert seeded.melt_intrinsic_fO2_log == pytest.approx(base_fO2)


def test_start_campaign_preserves_authoritative_melt_fO2_log() -> None:
    sim = _make_sim()
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -7.25
    sim._sync_oxygen_reservoir_mirror()

    sim.start_campaign(CampaignPhase.C0)

    assert sim.melt.fO2_log == pytest.approx(-7.25)
    assert sim.melt.melt_fO2_log == pytest.approx(-7.25)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        -7.25
    )


def test_step_mirrors_intrinsic_value_to_melt_fO2_log() -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.melt_fO2_log = 123.0

    sim.step()

    reservoir = sim.melt.oxygen_reservoir
    assert sim.melt.fO2_log == pytest.approx(reservoir.melt_intrinsic_fO2_log)
    assert sim.melt.melt_fO2_log == pytest.approx(
        reservoir.melt_intrinsic_fO2_log
    )
    assert reservoir.headspace_transport_pO2_bar >= 1e-9


def test_references_registry_carries_sso_r_r20_redox_citations() -> None:
    registry_path = ROOT / "docs" / "references" / "references.yaml"
    references = yaml.safe_load(registry_path.read_text(encoding="utf-8"))["references"]

    expected_notes = {
        "REF-001": "Kress91 ln(XFe2O3/XFeO) relation",
        "REF-035": "log10(fO2/bar) = 8.58 - 25050/T",
        "REF-036": "log10(fO2/bar) = -27215/T + 6.57",
        "REF-037": "graphite-CO-CO2 point formula",
        "REF-038": "IW-2 .. IW",
        "REF-039": "reduced vs terrestrial",
    }

    for ref_id, expected in expected_notes.items():
        assert ref_id in references
        assert expected in references[ref_id]["coefficient_note"]


def test_melt_fO2_log_is_live_in_vapor_pressure_producer(monkeypatch) -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 800.0
    sim.melt.p_total_mbar = 1.0e-3
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -6.25
    sim.melt.fO2_log = -6.25
    sim.melt.melt_fO2_log = -6.25
    seen_control_inputs: list[dict[str, Any]] = []
    original_dispatch_only = sim._dispatch_only

    def spy_dispatch_only(intent, **kwargs):
        if intent is ChemistryIntent.VAPOR_PRESSURE:
            seen_control_inputs.append(dict(kwargs["control_inputs"]))
        return original_dispatch_only(intent, **kwargs)

    monkeypatch.setattr(sim, "_dispatch_only", spy_dispatch_only)

    sim._get_equilibrium()

    assert seen_control_inputs
    assert seen_control_inputs[-1]["intrinsic_fO2_log"] == pytest.approx(-6.25)


def test_reductant_source_term_lowers_fO2_and_raises_native_drive() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    # Start above Fe/FeO. At fixed T the dimensionless saturation
    # activity is sqrt(fO2/fIW), so a negative mol O2 dose lowers it
    # toward a_FeO. At equality the tangent stops, with no metal excess.
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -6.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before = sim._compute_native_fe_saturation_extent()["native_fe_state"]

    sim._apply_oxygen_reservoir_redox_source_terms(
        {"test_reductant_sink": -1.0},
        exchange_direction="redox_source:test_reductant_sink",
    )

    after_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    after = sim._compute_native_fe_saturation_extent()["native_fe_state"]
    assert after_fO2 < before_fO2
    assert after["native_fe_saturation_activity"] < before["native_fe_saturation_activity"]


def _configure_o2_bubbler(
    sim: PyrolysisSimulator,
    *,
    campaign: CampaignPhase = CampaignPhase.C4,
    rate_kg_per_hr: float,
    eta_absorb: float,
    target_fO2_log: float,
) -> None:
    sim.melt.campaign = campaign
    sim.campaign_mgr.overrides.setdefault(campaign.name, {}).update({
        "o2_bubbler_kg_per_hr": rate_kg_per_hr,
        "o2_bubbler_eta_absorb_default": eta_absorb,
        "o2_bubbler_target_fO2_log": target_fO2_log,
    })


def test_no_flux_bubbler_refusal_only_resets_condensation_withheld_notice() -> None:
    sim = _make_sim()
    sim.melt.campaign = CampaignPhase.C0
    sim.campaign_mgr.overrides.setdefault(CampaignPhase.C0.name, {}).update({
        "o2_bubbler_kg_per_hr": -1.0,
    })
    sim._last_evaporation_flux_diagnostic = {
        "evaporation_series_resistance": {"status": "prior committed row"},
        "condensation_withheld": {"old_hour": True},
    }
    hour_before = sim.melt.hour

    snapshot = sim._step_one_hour()

    assert sim.melt.hour == hour_before
    assert snapshot.hour == hour_before
    assert sim._last_evaporation_flux_diagnostic == {
        "evaporation_series_resistance": {"status": "prior committed row"},
    }


def _seed_o2_bubbler_redox_state(
    sim: PyrolysisSimulator,
    *,
    fO2_log: float,
    temperature_C: float = 1600.0,
) -> None:
    sim.melt.temperature_C = temperature_C
    sim._refresh_oxygen_reservoir_without_exchange(
        melt_intrinsic_fO2_log=fO2_log,
        reference_T_K=temperature_C + 273.15,
    )


def test_o2_bubbler_cannot_exceed_total_pressure_or_double_book_passthrough() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    sim.melt.p_total_mbar = 0.2
    _configure_o2_bubbler(
        sim, rate_kg_per_hr=100.0, eta_absorb=0.5, target_fO2_log=0.0,
    )
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)

    diagnostic = sim._apply_o2_bubbler()

    assert sim._current_melt_redox_fO2_log() <= math.log10(2e-4)
    assert diagnostic["injected_mol"] == pytest.approx(
        diagnostic["absorbed_mol"] + diagnostic["passthrough_mol"],
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get("O2", 0.0) == pytest.approx(
        before_o2 + diagnostic["passthrough_mol"],
    )


def test_o2_bubbler_reoxidizes_by_kress91_capacity_math() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    T_K = sim.melt.temperature_C + 273.15
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=before,
        T_K=T_K,
    )
    delta_log10 = 0.5
    expected_absorbed_mol = capacity * math.log(10.0) * delta_log10
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=2.0 * expected_absorbed_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=1.0,
        target_fO2_log=before + delta_log10,
    )

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == "applied"
    assert diagnostic["absorbed_mol"] == pytest.approx(expected_absorbed_mol)
    assert diagnostic["passthrough_mol"] == pytest.approx(0.0)
    assert sim._current_melt_redox_fO2_log() - before == pytest.approx(
        delta_log10
    )
    assert sim._o2_bubbler_absorbed_kg == pytest.approx(
        expected_absorbed_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(0.0)


def test_o2_bubbler_absorption_is_ledger_funded_before_fo2_move() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    T_K = sim.melt.temperature_C + 273.15
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=before,
        T_K=T_K,
    )
    delta_log10 = 0.05
    requested_absorbed_mol = capacity * math.log(10.0) * delta_log10
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=2.0 * requested_absorbed_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=1.0,
        target_fO2_log=before + delta_log10,
    )

    diagnostic = sim._apply_o2_bubbler()

    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "fe_redox_respeciation"
    )
    absorbed_mol = diagnostic["absorbed_mol"]
    assert absorbed_mol > 0.0
    assert _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="reservoir.fo2_buffer",
        species="O2",
    ) == pytest.approx(absorbed_mol)
    assert diagnostic["absorption_respeciation"]["oxygen_source"] == "fo2_buffer"
    assert sim.melt.oxygen_reservoir.redox_source_applied_terms_mol_o2_equiv[
        "redox_source:o2_bubbler"
    ] == pytest.approx(absorbed_mol)
    assert sim._current_melt_redox_fO2_log() - before == pytest.approx(
        absorbed_mol / (capacity * math.log(10.0))
    )


def test_o2_bubbler_respeciation_refusal_leaves_fo2_unchanged_and_passes_through(
    monkeypatch,
) -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    T_K = sim.melt.temperature_C + 273.15
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=before,
        T_K=T_K,
    )
    requested_absorbed_mol = capacity * math.log(10.0) * 0.05
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=2.0 * requested_absorbed_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=1.0,
        target_fO2_log=before + 0.05,
    )

    monkeypatch.setattr(
        sim,
        "_apply_fe_redox_respeciation",
        lambda **_kwargs: {
            "status": "refused",
            "reason": "test_respeciation_refusal",
            "applied_o2_mol": 0.0,
        },
    )

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == "test_respeciation_refusal"
    assert diagnostic["absorbed_mol"] == pytest.approx(0.0)
    assert diagnostic["passthrough_mol"] == pytest.approx(
        diagnostic["injected_mol"]
    )
    assert sim._current_melt_redox_fO2_log() == pytest.approx(before)
    assert sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"] == (
        pytest.approx(diagnostic["injected_mol"])
    )


def test_o2_bubbler_capacity_floor_refuses_without_fo2_move_or_transition(
    monkeypatch,
) -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    before_transitions = len(sim.atom_ledger.transitions)
    before_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    before_buffer_o2 = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=0.01,
        eta_absorb=1.0,
        target_fO2_log=before + 0.5,
    )
    requested_absorbed_mol = 0.01 / OXYGEN_MOLAR_MASS_KG_PER_MOL
    monkeypatch.setattr(
        sim,
        "_melt_redox_source_capacity_mol_per_ln_fO2",
        lambda **_: OXYGEN_RESERVOIR_NOOP_MOL * 0.5,
    )
    monkeypatch.setattr(
        sim,
        "_apply_fe_redox_respeciation",
        lambda **_kwargs: pytest.fail("capacity-floor bubbler respeciated"),
    )

    diagnostic = sim._apply_o2_bubbler()

    reservoir = sim.melt.oxygen_reservoir
    assert diagnostic["reason"] == "no_melt_redox_capacity"
    assert diagnostic["injected_mol"] == pytest.approx(0.0)
    assert diagnostic["absorbed_mol"] == pytest.approx(0.0)
    assert diagnostic["passthrough_mol"] == pytest.approx(0.0)
    assert diagnostic["absorption_respeciation"]["status"] == "refused"
    assert diagnostic["absorption_respeciation"]["reason"] == (
        "no_melt_redox_capacity"
    )
    assert sim._current_melt_redox_fO2_log() == pytest.approx(before)
    assert len(sim.atom_ledger.transitions) == before_transitions
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(before_overhead_o2)
    assert sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get(
        "O2",
        0.0,
    ) == pytest.approx(before_buffer_o2)
    assert reservoir.redox_source_terms_applied is False
    assert reservoir.redox_source_skip_reason == "no_melt_redox_capacity"
    assert reservoir.redox_source_applied_terms_mol_o2_equiv == {}
    assert reservoir.redox_source_skipped_terms_mol_o2_equiv == pytest.approx(
        {"redox_source:o2_bubbler": requested_absorbed_mol}
    )
    assert reservoir.exchange_direction.endswith(
        ":skipped:no_melt_redox_capacity"
    )


def test_o2_bubbler_cap_prevents_overoxidation_and_overhead_transition() -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0  # Keep the seed and target below the gas ceiling.
    _seed_o2_bubbler_redox_state(sim, fO2_log=-8.0)
    before_transitions = len(sim.atom_ledger.transitions)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=10.0,
        eta_absorb=1.0,
        target_fO2_log=-8.0,
    )

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == "at_or_above_target"
    assert diagnostic["injected_mol"] == pytest.approx(0.0)
    assert sim._current_melt_redox_fO2_log() == pytest.approx(-8.0)
    assert len(sim.atom_ledger.transitions) == before_transitions
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(0.0)


def test_o2_bubbler_absent_config_is_inert_no_raise() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == "rate_absent"
    assert diagnostic["injected_mol"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("o2_bubbler_kg_per_hr", "bad-rate", "invalid_rate_kg_per_hr"),
        ("o2_bubbler_eta_absorb_default", "bad-eta", "invalid_eta_absorb"),
        ("o2_bubbler_target_fO2_log", "bad-target", "invalid_target_fO2_log"),
    ],
)
def test_o2_bubbler_invalid_config_fails_closed_no_raise(
    field: str,
    value: object,
    reason: str,
) -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    sim.melt.campaign = CampaignPhase.C4
    overrides = sim.campaign_mgr.overrides.setdefault(CampaignPhase.C4.name, {})
    overrides.update({
        "o2_bubbler_kg_per_hr": 1.0,
        "o2_bubbler_eta_absorb_default": 1.0,
        "o2_bubbler_target_fO2_log": -9.5,
        field: value,
    })

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == reason
    assert diagnostic["injected_mol"] == pytest.approx(0.0)
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("field", "value", "expected_diagnostic"),
    [
        (
            "o2_bubbler_kg_per_hr",
            -1.0,
            {
                "status": "refused",
                "reason": "negative_rate_kg_per_hr",
                "rate_kg_per_hr": -1.0,
                "injected_mol": 0.0,
            },
        ),
        (
            "o2_bubbler_eta_absorb_default",
            1.5,
            {
                "status": "refused",
                "reason": "invalid_eta_absorb",
                "rate_kg_per_hr": 1.0,
                "raw_eta_absorb": 1.5,
                "injected_mol": 0.0,
            },
        ),
        (
            "o2_bubbler_target_fO2_log",
            "bad-target",
            {
                "status": "refused",
                "reason": "invalid_target_fO2_log",
                "rate_kg_per_hr": 1.0,
                "eta_absorb": 1.0,
                "injected_mol": 0.0,
            },
        ),
    ],
)
def test_o2_bubbler_step_refuses_before_process_state_mutation(
    field: str,
    value: object,
    expected_diagnostic: dict[str, object],
):
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    sim.melt.campaign = CampaignPhase.C4
    sim.campaign_mgr.overrides.setdefault(CampaignPhase.C4.name, {}).update({
        "o2_bubbler_kg_per_hr": 1.0,
        "o2_bubbler_eta_absorb_default": 1.0,
        "o2_bubbler_target_fO2_log": -9.5,
        field: value,
    })
    before_melt = copy.deepcopy(sim.melt)
    before_overhead = copy.deepcopy(sim.overhead)
    before_transitions = copy.deepcopy(tuple(sim.atom_ledger.transitions))
    before_recorded_snapshots = copy.deepcopy(tuple(sim.record.snapshots))

    snapshot = sim.step()

    assert snapshot.o2_bubbler_diagnostic == expected_diagnostic
    assert sim.melt == before_melt
    assert sim.overhead == before_overhead
    assert tuple(sim.atom_ledger.transitions) == before_transitions
    assert tuple(sim.record.snapshots) == before_recorded_snapshots


def test_o2_bubbler_passthrough_credits_overhead_without_absorbed_double_count() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    T_K = sim.melt.temperature_C + 273.15
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=before,
        T_K=T_K,
    )
    delta_log10 = 0.05
    target_need_mol = capacity * math.log(10.0) * delta_log10
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=10.0 * target_need_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.5,
        target_fO2_log=before + delta_log10,
    )
    mre_o2_before = sim.atom_ledger.mol_by_account(
        "terminal.oxygen_mre_anode_stored"
    ).get("O2", 0.0)

    diagnostic = sim._apply_o2_bubbler()

    overhead_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    )
    assert diagnostic["absorbed_mol"] == pytest.approx(target_need_mol)
    assert diagnostic["passthrough_mol"] == pytest.approx(target_need_mol)
    assert overhead_o2 == pytest.approx(diagnostic["passthrough_mol"])
    assert overhead_o2 != pytest.approx(diagnostic["injected_mol"])
    assert sim.atom_ledger.mol_by_account(
        "terminal.oxygen_mre_anode_stored"
    ).get("O2", 0.0) == pytest.approx(mre_o2_before)


def test_o2_bubbler_sub_liquid_routes_all_injected_o2_to_overhead(
    monkeypatch,
) -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    T_K = sim.melt.temperature_C + 273.15
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=before,
        T_K=T_K,
    )
    delta_log10 = 0.05
    target_need_mol = capacity * math.log(10.0) * delta_log10
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=10.0 * target_need_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.5,
        target_fO2_log=before + delta_log10,
    )

    monkeypatch.setattr(
        sim,
        "_melt_redox_temperature_shift_is_liquid",
        lambda _T_K, **_kwargs: False,
    )
    monkeypatch.setattr(
        sim,
        "_apply_oxygen_reservoir_redox_source_terms",
        lambda *_args, **_kwargs: pytest.fail("sub-liquid bubbler applied redox"),
    )

    diagnostic = sim._apply_o2_bubbler()

    assert diagnostic["reason"] == "deferred_not_liquid"
    assert diagnostic["injected_mol"] > 0.0
    assert diagnostic["absorbed_mol"] == pytest.approx(0.0)
    assert diagnostic["passthrough_mol"] == pytest.approx(
        diagnostic["injected_mol"]
    )
    assert sim._current_melt_redox_fO2_log() == pytest.approx(before)
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(diagnostic["passthrough_mol"])


def test_o2_bubbler_external_passthrough_not_terminal_product_o2() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    before = sim._current_melt_redox_fO2_log()
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=0.1,
        eta_absorb=0.0,
        target_fO2_log=before + 0.5,
    )

    diagnostic = sim._apply_o2_bubbler()
    passthrough_mol = diagnostic["passthrough_mol"]
    passthrough_kg = passthrough_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
    assert passthrough_mol > 0.0
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(
        passthrough_mol
    )
    pO2_with_external_provenance = sim._headspace_ledger_pO2_bar_from_o2_mol(
        sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
    )
    sim._o2_bubbler_external_o2_in_overhead_mol = 0.0
    pO2_without_external_provenance = sim._headspace_ledger_pO2_bar_from_o2_mol(
        sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
    )
    sim._o2_bubbler_external_o2_in_overhead_mol = passthrough_mol
    assert pO2_with_external_provenance == pytest.approx(
        pO2_without_external_provenance
    )

    bleed_result = sim._dispatch_overhead_bleed(
        force_drain_all=True,
    )

    assert bleed_result.diagnostic["external_o2_bled_mol"] == pytest.approx(
        passthrough_mol
    )
    assert sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored"
    )["O2"] == pytest.approx(passthrough_kg)
    assert sim.atom_ledger.mol_by_account(
        "terminal.oxygen_melt_offgas_vented_to_vacuum"
    ).get("O2", 0.0) == pytest.approx(
        bleed_result.diagnostic["o2_vented_mol"]
    )
    assert sim.product_ledger().get("O2", 0.0) == pytest.approx(0.0)
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(0.0)


def test_carrier_inlet_o2_bleed_is_external_offgas_not_product(monkeypatch) -> None:
    sim = _make_sim()
    inlet_o2_mol = 0.05
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.0,
        target_fO2_log=-9.5,
    )
    monkeypatch.setattr(sim, "_solid_char_carbon_mol", lambda: 0.0)
    from simulator.thermal_train import NoColdTrain

    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (NoColdTrain("origin-credit-test"), None),
    )
    # Use the carrier's production injection and transfer writers. A zero
    # absorption fraction plus zero char demand makes the full commanded
    # 0.05 mol O2 arrive in overhead as reagent, without hand-setting telemetry.
    bubbler = sim._apply_o2_bubbler()
    assert bubbler["injected_mol"] == pytest.approx(
        inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(
        inlet_o2_mol, rel=0.0, abs=1.0e-14
    )

    # Premise: pure inlet O2 is reagent-origin gas. The forced bleed transfers
    # 0.05 mol O2 = 0.10 mol reagent O to the external vent, and zero O to
    # product; units are mol O2, mol O-atoms, and kg as labeled. Limits:
    # coproduct-only gas has feedstock origin, while zero O2 creates no credit.
    result = sim._dispatch_overhead_bleed(force_drain_all=True)

    assert result.diagnostic["external_o2_bled_mol"] == pytest.approx(
        inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    stored_account = sim.atom_ledger.kg_by_account(
        "terminal.oxygen_melt_offgas_stored"
    )
    assert stored_account["O2"] == pytest.approx(
        inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        rel=0.0,
        abs=1.0e-15,
    )
    assert sim.atom_ledger.mol_by_account(
        "terminal.oxygen_melt_offgas_vented_to_vacuum"
    ).get("O2", 0.0) == pytest.approx(
        result.diagnostic["o2_vented_mol"], rel=0.0, abs=1.0e-14
    )
    assert sim.product_ledger().get("O2", 0.0) == pytest.approx(
        0.0, rel=0.0, abs=1.0e-15
    )
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(
        0.0, rel=0.0, abs=1.0e-14
    )
    stored_credit = next(
        lot
        for lot in reversed(sim.atom_ledger.transitions[-1].credits)
        if lot.account == "terminal.oxygen_melt_offgas_stored"
    )
    assert stored_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        2.0 * inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert stored_credit.origin_atom_moles.get("feedstock", {}).get(
        "O", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)

    # Running the public report after this inlet bleed must keep reagent O in
    # the reagent cycle and must not place it in feedstock product_oxygen.
    report = build_yield_disposition(sim)
    oxygen_row = next(
        row
        for row in report["fraction_table"]["rows"]
        if row["element"] == "O"
    )
    assert oxygen_row["destination_mol_atoms"]["product_oxygen"] == pytest.approx(
        0.0, rel=0.0, abs=1.0e-14
    )
    reagent_oxygen = next(
        row for row in report["reagent_cycle"]["rows"]
        if row["element"] == "O"
    )
    assert reagent_oxygen["input_mol_atoms"] == pytest.approx(
        2.0 * inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert reagent_oxygen["terminal_excluded_mol_atoms"] == pytest.approx(
        2.0 * inlet_o2_mol, rel=0.0, abs=1.0e-14
    )


def test_mixed_origin_bleed_credits_keep_o2_and_sio_source_lots(monkeypatch) -> None:
    sim = _make_sim()
    inlet_o2_mol = 0.05
    coproduct_o2_mol = 0.20
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.0,
        target_fO2_log=-9.5,
    )
    monkeypatch.setattr(sim, "_solid_char_carbon_mol", lambda: 0.0)
    from simulator.thermal_train import NoColdTrain

    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (NoColdTrain("origin-credit-test"), None),
    )
    # Premise: the real bubbler writes inlet O2 to the buffer and the
    # OXYGEN_BUBBLER transition transfers its unabsorbed molecules to overhead.
    # SiO evaporation then produces 0.20 mol feedstock-origin O2 plus 0.40 mol
    # feedstock O on SiO. The forced bleed creates external and melt-product
    # lots from those origin-resolved O2 molecules; units are mol O2/mol O.
    # Limits are covered by the parameterized inlet-only/coproduct-only/zero
    # test below; this mixed case leaves SiO oxygen outside the O2 pool.
    bubbler = sim._apply_o2_bubbler()
    assert bubbler["passthrough_mol"] == pytest.approx(
        inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    sio_stoich = sim._evaporation_stoich("SiO", sio_data)
    sio_rate_kg_hr = (
        coproduct_o2_mol
        * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / float(sio_stoich["O2_per_product_kg"])
    )
    _sio_credited, sio_transition = sim._credit_evaporation_transition(
        "SiO",
        sio_rate_kg_hr,
        sio_rate_kg_hr,
        sio_data,
        apply_evaporative_redox_source_terms=False,
        return_transition=True,
    )
    assert sio_transition is not None
    assert sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"] == pytest.approx(
        inlet_o2_mol + coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas")["SiO"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )

    bleed = sim._dispatch_overhead_bleed(force_drain_all=True)
    assert bleed.transition is not None
    transition = sim.atom_ledger.transitions[-1]
    stored_o2 = next(
        lot
        for lot in transition.credits
        if lot.account == "terminal.oxygen_melt_offgas_stored"
        and "O2" in lot.species_kg
    )
    total_o2_mol = inlet_o2_mol + coproduct_o2_mol
    reagent_o2_share = inlet_o2_mol / total_o2_mol
    feedstock_o2_share = coproduct_o2_mol / total_o2_mol
    stored_o2_mol = stored_o2.species_moles_for(
        sim.species_formula_registry
    )["O2"]
    assert stored_o2.origin_atom_moles["reagent"]["O"] == pytest.approx(
        2.0 * stored_o2_mol * reagent_o2_share, rel=0.0, abs=1.0e-14
    )
    assert stored_o2.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0 * stored_o2_mol * feedstock_o2_share, rel=0.0, abs=1.0e-14
    )
    melt_o2_credit_lots = [
        lot
        for lot in transition.credits
        if lot.account in {
            "terminal.oxygen_melt_offgas_stored",
            "reservoir.oxygen_cistern_liquid_inventory",
            "terminal.oxygen_melt_offgas_vented_to_vacuum",
        }
        and "O2" in lot.species_kg
    ]
    assert melt_o2_credit_lots
    for lot in melt_o2_credit_lots:
        o2_mol = lot.species_moles_for(sim.species_formula_registry)["O2"]
        assert lot.origin_atom_moles["feedstock"]["O"] == pytest.approx(
            2.0 * o2_mol * feedstock_o2_share, rel=0.0, abs=1.0e-14
        )
        assert lot.origin_atom_moles["reagent"]["O"] == pytest.approx(
            2.0 * o2_mol * reagent_o2_share, rel=0.0, abs=1.0e-14
        )
    assert math.fsum(
        lot.origin_atom_moles.get("feedstock", {}).get("O", 0.0)
        for lot in melt_o2_credit_lots
    ) == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert math.fsum(
        lot.origin_atom_moles.get("reagent", {}).get("O", 0.0)
        for lot in melt_o2_credit_lots
    ) == pytest.approx(
        2.0 * inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    sio_offgas = next(
        lot
        for lot in transition.credits
        if lot.account == "terminal.offgas" and "SiO" in lot.species_kg
    )
    assert sio_offgas.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert sio_offgas.origin_atom_moles.get("reagent", {}).get(
        "O", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)
    # product_ledger deliberately omits gaseous O2; inspect the physical
    # accounts and yield bins as the source-of-truth product disposition.
    assert sim.product_ledger().get("O2", 0.0) == pytest.approx(
        0.0, rel=0.0, abs=1.0e-15
    )
    report = build_yield_disposition(sim)
    oxygen_row = next(
        row
        for row in report["fraction_table"]["rows"]
        if row["element"] == "O"
    )
    assert oxygen_row["destination_mol_atoms"]["product_oxygen"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert oxygen_row["destination_mol_atoms"]["offgas_vented"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    terminal_partition = sim._oxygen_terminal_partition_kg()
    # Premise: origin is a readout over the physical destination. Both O2
    # origins were stored in the melt-offgas account, so none is attributed to
    # the external vent. Units are kg O2; SiO remains outside this partition.
    assert terminal_partition["external_bubbler_vented"] == pytest.approx(
        0.0,
        rel=0.0,
        abs=1.0e-15,
    )
    assert terminal_partition["melt_offgas_vented"] == pytest.approx(
        0.0, rel=0.0, abs=1.0e-15
    )
    assert terminal_partition["total"] == pytest.approx(
        (inlet_o2_mol + coproduct_o2_mol) * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        rel=0.0,
        abs=1.0e-15,
    )


def test_mixed_origin_ca_vapor_bleed_maps_identity_to_terminal_offgas() -> None:
    sim = _make_sim()
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Ca": 0.8},
        source="feedstock Ca vapor",
        material_origin="feedstock",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Ca": 0.2},
        source="reagent Ca vapor",
        material_origin="reagent",
    )

    result = sim._dispatch_overhead_bleed(force_drain_all=True)

    assert result.transition is not None
    ca_credit = next(
        lot
        for lot in sim.atom_ledger.transitions[-1].credits
        if lot.account == "terminal.offgas" and "Ca" in lot.species_kg
    )
    # Identity routing preserves the well-mixed 80/20 Ca share; amounts are
    # mol Ca, which is also mol Ca atoms because the formula is monatomic.
    ca_mol = ca_credit.species_moles_for(sim.species_formula_registry)["Ca"]
    assert ca_mol == pytest.approx(1.0)
    assert ca_credit.origin_atom_moles["feedstock"]["Ca"] == pytest.approx(0.8)
    assert ca_credit.origin_atom_moles["reagent"]["Ca"] == pytest.approx(0.2)


def test_mixed_origin_o2_keeps_external_share_through_partial_reservoir_exchange() -> None:
    sim = _make_sim()
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)
    inlet_o2_mol = 0.05
    coproduct_o2_mol = 0.20
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": inlet_o2_mol},
        source="buffer exchange commanded inlet O2",
        material_origin="reagent",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": coproduct_o2_mol},
        source="buffer exchange evolved O2",
        material_origin="feedstock",
    )

    # Premise: 0.05 mol reagent O2 and 0.20 mol feedstock O2 make a mixed
    # 0.25 mol headspace pool. Algebra: a 0.125 mol well-mixed transfer takes
    # half of each origin (0.05 mol reagent O + 0.20 mol feedstock O atoms)
    # into the buffer; units are mol O2 and mol O-atoms. Limits: the buffer
    # holds O2 only, so its O atoms use this same molecular pool ratio.
    moved_to_buffer = sim._dispatch_and_commit(
        ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
        control_inputs={"dn_to_headspace_mol": -0.125},
    )
    assert moved_to_buffer.transition is not None
    into_buffer = sim.atom_ledger.transitions[-1]
    buffer_credit = next(
        lot
        for lot in into_buffer.credits
        if lot.account == "reservoir.fo2_buffer" and "O2" in lot.species_kg
    )
    assert buffer_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.05, rel=0.0, abs=1.0e-14
    )
    assert buffer_credit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        0.20, rel=0.0, abs=1.0e-14
    )
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(
        0.025, rel=0.0, abs=1.0e-14
    )

    release_mol = 0.0625
    expected_reagent_o = (
        2.0 * release_mol * inlet_o2_mol
        / (inlet_o2_mol + coproduct_o2_mol)
    )
    expected_feedstock_o = (
        2.0 * release_mol * coproduct_o2_mol
        / (inlet_o2_mol + coproduct_o2_mol)
    )
    returned = sim._dispatch_and_commit(
        ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
        control_inputs={"dn_to_headspace_mol": release_mol},
    )
    assert returned.transition is not None
    out_of_buffer = sim.atom_ledger.transitions[-1]
    buffer_debit = next(
        lot
        for lot in out_of_buffer.debits
        if lot.account == "reservoir.fo2_buffer" and "O2" in lot.species_kg
    )
    overhead_credit = next(
        lot
        for lot in out_of_buffer.credits
        if lot.account == "process.overhead_gas" and "O2" in lot.species_kg
    )
    # Premise: O2 is well mixed inside the buffer. Algebra: the partial 0.0625
    # mol release takes 2*n*I_origin/sum(I) O atoms, and the identity credit
    # returns that same origin split. Units are mol O2/mol O-atoms. Limits:
    # because the buffer retains at least 0.125 mol, this is a strict partial
    # withdrawal and exercises the mixed-origin path.
    assert buffer_debit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        expected_reagent_o, rel=0.0, abs=1.0e-14
    )
    assert buffer_debit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        expected_feedstock_o, rel=0.0, abs=1.0e-14
    )
    assert overhead_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        expected_reagent_o, rel=0.0, abs=1.0e-14
    )
    assert overhead_credit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        expected_feedstock_o, rel=0.0, abs=1.0e-14
    )
    overhead_reagent_o = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.overhead_gas"
    ]["O"]["reagent"]
    assert sim._o2_bubbler_external_o2_overhead_mol() == pytest.approx(
        overhead_reagent_o / 2.0, rel=0.0, abs=1.0e-14
    )


def test_fe_redox_reduction_returns_oxidant_origin_from_ferric_pool() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 10_000.0},
        source="reagent oxidant for reversible ferric respeciation",
        material_origin="reagent",
    )

    oxidized = sim._apply_fe_redox_respeciation(fO2_log_override=-3.0)
    assert oxidized["direction"] == "oxidizing"
    oxidation = sim.atom_ledger.transitions[-1]
    ferric_credit = next(
        lot for lot in oxidation.credits
        if lot.account == "process.cleaned_melt" and "Fe2O3" in lot.species_kg
    )
    assert ferric_credit.origin_atom_moles["reagent"]["O"] > 0.0

    reduced = sim._apply_fe_redox_respeciation(fO2_log_override=-10.0)
    assert reduced["direction"] == "reducing"
    reduction = sim.atom_ledger.transitions[-1]
    ferric_debit = next(
        lot for lot in reduction.debits
        if lot.account == "process.cleaned_melt" and "Fe2O3" in lot.species_kg
    )
    ferric_o_by_origin = ferric_debit.origin_atom_moles
    ferric_o_total = math.fsum(
        values.get("O", 0.0) for values in ferric_o_by_origin.values()
    )
    expected_reagent_fraction = (
        ferric_o_by_origin["reagent"]["O"] / ferric_o_total
    )
    expected_feedstock_fraction = (
        ferric_o_by_origin["feedstock"]["O"] / ferric_o_total
    )
    oxygen_credit = next(
        lot for lot in reduction.credits
        if lot.account == "process.overhead_gas" and "O2" in lot.species_kg
    )
    released_o = math.fsum(
        values.get("O", 0.0)
        for values in oxygen_credit.origin_atom_moles.values()
    )
    # Premise: reduction reverses the oxidation's Fe2O3 pool; its O origins
    # retain the oxidant ratio. Algebra: each Fe2O3 releases one of its three
    # O atoms into O2, so the reagent fraction of released O equals the
    # reagent fraction of source Fe2O3 O. Units are mol O-atoms and a
    # dimensionless ratio. Limit: this assertion covers Fe2O3 from this
    # explicit reagent-funded oxidation; it does not classify unrelated O2.
    assert oxygen_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        released_o * expected_reagent_fraction,
        rel=1.0e-12,
        abs=1.0e-14,
    )
    assert oxygen_credit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        released_o * expected_feedstock_fraction,
        rel=1.0e-12,
        abs=1.0e-14,
    )
    assert released_o == pytest.approx(
        ferric_debit.species_moles_for(sim.species_formula_registry)["Fe2O3"],
        rel=1.0e-12,
        abs=1.0e-14,
    )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_inlet_o2_bleed_is_not_product_oxygen_in_yield_disposition(
    monkeypatch,
) -> None:
    from simulator.thermal_train import NoColdTrain

    sim = _make_sim()
    inlet_o2_mol = 0.05
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.0,
        target_fO2_log=-9.5,
    )
    sim._apply_o2_bubbler()
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (NoColdTrain("yield-disposition-inlet-bleed"), None),
    )

    bleed = sim._dispatch_overhead_bleed(force_drain_all=True)
    assert bleed.transition is not None
    payload = build_yield_disposition(sim)
    oxygen = next(
        row for row in payload["fraction_table"]["rows"]
        if row["element"] == "O"
    )
    # No finite train means one storage credit for the entire bleed.
    # Pure inlet O2 gives 2 reagent O atoms per molecule and zero
    # feedstock atoms, hence zero feedstock product fraction even in storage.
    stored = sim.atom_ledger.origin_atom_moles_by_account()[
        "terminal.oxygen_melt_offgas_stored"
    ]["O"]
    assert stored["reagent"] == pytest.approx(2.0 * inlet_o2_mol)
    assert stored.get("feedstock", 0.0) == 0.0
    assert oxygen["destination_fractions"].get("product_oxygen", 0.0) == 0.0
    assert any(
        stream["account"] == "terminal.oxygen_melt_offgas_stored"
        and stream["destination"] == "product_oxygen"
        for stream in payload["terminal_species_streams"]
    )
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


@pytest.mark.parametrize(
    ("inlet_o2_mol", "coproduct_o2_mol", "debit_o2_mol", "reagent_o", "feedstock_o"),
    [
        (0.05, 0.0, 0.05, 0.10, 0.0),
        (0.0, 0.20, 0.20, 0.0, 0.40),
        (0.0, 0.0, 0.0, 0.0, 0.0),
    ],
)
def test_overhead_o2_origin_limits_are_molecule_scoped(
    monkeypatch, inlet_o2_mol, coproduct_o2_mol, debit_o2_mol, reagent_o,
    feedstock_o,
) -> None:
    sim = _make_sim()
    if inlet_o2_mol > 0.0:
        _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
        _configure_o2_bubbler(
            sim,
            rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
            eta_absorb=0.0,
            target_fO2_log=-9.5,
        )
        sim._apply_o2_bubbler()
    if coproduct_o2_mol > 0.0:
        sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
        sio_stoich = sim._evaporation_stoich("SiO", sio_data)
        sio_rate_kg_hr = (
            coproduct_o2_mol
            * OXYGEN_MOLAR_MASS_KG_PER_MOL
            / float(sio_stoich["O2_per_product_kg"])
        )
        sim._credit_evaporation_transition(
            "SiO",
            sio_rate_kg_hr,
            sio_rate_kg_hr,
            sio_data,
            apply_evaporative_redox_source_terms=False,
        )
    from simulator.thermal_train import NoColdTrain

    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (NoColdTrain("origin-limit-production-path"), None),
    )
    # Run the production bleed writer. Premise: inlet/coproduct O2 molecules
    # carry two O atoms each, while SiO oxygen is a separate species pool.
    # Algebra: a full well-mixed O2 drain credits 2*n mol-atoms in the same
    # origin ratio; units are mol O2 and mol O-atoms. The inlet-only,
    # coproduct-only, and zero-O2 limits respectively select reagent,
    # feedstock, and no O2 credit.
    result = sim._dispatch_overhead_bleed(force_drain_all=True)
    if debit_o2_mol == 0.0:
        assert result.transition is None
        return
    transition = sim.atom_ledger.transitions[-1]
    debit = _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.overhead_gas",
        species="O2",
    )
    assert debit == pytest.approx(debit_o2_mol, rel=0.0, abs=1.0e-14)
    credits = [lot for lot in transition.credits if "O2" in lot.species_kg]
    assert math.fsum(
        lot.origin_atom_moles.get("reagent", {}).get("O", 0.0)
        for lot in credits
    ) == pytest.approx(reagent_o, rel=0.0, abs=1.0e-14)
    assert math.fsum(
        lot.origin_atom_moles.get("feedstock", {}).get("O", 0.0)
        for lot in credits
    ) == pytest.approx(feedstock_o, rel=0.0, abs=1.0e-14)


@pytest.mark.parametrize(
    ("inlet_o2_mol", "coproduct_o2_mol"),
    [
        (2.0, 8.0),
        (1.0e-12, 10.0 - 1.0e-12),
        (10.0 - 1.0e-12, 1.0e-12),
    ],
    ids=["mixed", "reagent-trace", "feedstock-trace"],
)
def test_capacity_limited_cold_train_bleed_keeps_mixed_o2_origins(
    monkeypatch, inlet_o2_mol: float, coproduct_o2_mol: float,
) -> None:
    from simulator.thermal_train import FiniteCapacity

    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.0,
        target_fO2_log=-9.5,
    )
    sim._apply_o2_bubbler()
    # Seed the bleed inlet directly. From 2 SiO2 -> 2 SiO + O2,
    # each mol coproduct O2 accompanies two mol SiO. At 1e-12 mol O2
    # the parent debit is below the evaporation step's 1e-12 kg floor.
    input_sio_mol = 2.0 * coproduct_o2_mol
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"SiO": input_sio_mol, "O2": coproduct_o2_mol},
        source="silica evaporation products",
        material_origin="feedstock",
    )
    sim._surface_backpressure_partials_Pa = {}
    sim._melt_headspace_composition_mbar = {"O2": 10.0}
    cold_train = SimpleNamespace(
        accumulator_enabled=True,
        relief={
            "k_relief_kg_hr_Pa": 1.0e-3,
            "p_open_Pa": 500.0,
            "vessel_rating_Pa": 1.0e15,
        },
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (
            FiniteCapacity(0.1 * OXYGEN_MOLAR_MASS_KG_PER_MOL),
            cold_train,
        ),
    )
    monkeypatch.setattr(
        "simulator.thermal_train.thermal_train_parameters_from_mapping",
        lambda payload=None: SimpleNamespace(
            cavern_capacity_kg=0.2 * OXYGEN_MOLAR_MASS_KG_PER_MOL
        ),
    )

    # Premise: a 10 mbar O2 cover must give relief a positive reference
    # partial. Algebra: 10 mbar * 100 Pa/mbar = 1000 Pa. Units are Pa; the
    # test exercises finite-pressure relief rather than the vacuum branch.
    pressure_pa = sim._evaporation_bulk_partial_pressure_pa("O2")
    assert pressure_pa == pytest.approx(1000.0, rel=0.0, abs=0.0)
    result = sim._dispatch_overhead_bleed(force_drain_all=True)

    assert result.transition is not None
    # Premise: each case has 10 mol total O2. Admission is 0.1 mol, cistern
    # fill is 0.2 mol, and physical relief is 10 - 0.1 - 0.2 = 9.7 mol,
    # independent of its origin mix. The 9.7*inlet/10 value is only an
    # external-share readout; one vent credit carries all relief at the input
    # shares. O atoms are twice O2 molecules. Units are mol O2 and mol O-atoms.
    expected_admitted = (
        0.1 * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / OXYGEN_MOLAR_MASS_KG_PER_MOL
    )
    expected_accumulated = (
        0.2 * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / OXYGEN_MOLAR_MASS_KG_PER_MOL
    )
    expected_relieved = (
        inlet_o2_mol + coproduct_o2_mol
        - expected_admitted - expected_accumulated
    )
    expected_external_vent_readout = (
        expected_relieved * inlet_o2_mol
        / (inlet_o2_mol + coproduct_o2_mol)
    )
    relief_capacity_mol = (
        1.0e-3
        * (pressure_pa - 500.0)
        / OXYGEN_MOLAR_MASS_KG_PER_MOL
    )
    assert relief_capacity_mol > expected_relieved
    expected_physical_o2_debit = (
        expected_admitted + expected_accumulated + expected_relieved
    )
    transition = sim.atom_ledger.transitions[-1]
    debit = _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.overhead_gas",
        species="O2",
    )
    assert debit == pytest.approx(
        expected_physical_o2_debit,
        rel=0.0,
        abs=1.0e-14,
    )
    o2_debit_lot = next(
        lot for lot in transition.debits
        if lot.account == "process.overhead_gas" and "O2" in lot.species_kg
    )
    assert o2_debit_lot.origin_atom_moles["reagent"]["O"] == pytest.approx(
        2.0 * expected_physical_o2_debit * inlet_o2_mol
        / (inlet_o2_mol + coproduct_o2_mol),
        rel=1.0e-10,
        abs=1.0e-25,
    )
    # The combined overhead debit lot removes O2 and SiO. The O2 origin split
    # is 20/80 over its physical debit; SiO's feedstock O stays in its own
    # species book and is then included in this lot-level O tally. Units are
    # mol species and mol O-atoms.
    assert o2_debit_lot.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0 * expected_physical_o2_debit * coproduct_o2_mol
        / (inlet_o2_mol + coproduct_o2_mol) + input_sio_mol,
        rel=1.0e-10,
        abs=1.0e-14,
    )
    assert result.diagnostic["external_o2_bled_mol"] == pytest.approx(
        expected_external_vent_readout, rel=1.0e-10, abs=1.0e-25
    )
    melt_accounts = {
        "terminal.oxygen_melt_offgas_stored",
        "reservoir.oxygen_cistern_liquid_inventory",
        "terminal.oxygen_melt_offgas_vented_to_vacuum",
    }
    feed_lots = [
        lot for lot in transition.credits
        if lot.account in melt_accounts and "O2" in lot.species_kg
    ]
    expected_physical_by_account = {
        "terminal.oxygen_melt_offgas_stored": expected_admitted,
        "reservoir.oxygen_cistern_liquid_inventory": expected_accumulated,
        "terminal.oxygen_melt_offgas_vented_to_vacuum": expected_relieved,
    }
    assert {lot.account for lot in feed_lots} == set(expected_physical_by_account)
    for lot in feed_lots:
        o2_mol = lot.species_moles_for(sim.species_formula_registry)["O2"]
        assert o2_mol == pytest.approx(
            expected_physical_by_account[lot.account], rel=0.0, abs=1.0e-14
        )
        expected_feedstock_o2 = o2_mol * coproduct_o2_mol / (
            inlet_o2_mol + coproduct_o2_mol
        )
        expected_reagent_o2 = o2_mol * inlet_o2_mol / (
            inlet_o2_mol + coproduct_o2_mol
        )
        assert lot.origin_atom_moles["feedstock"]["O"] == pytest.approx(
            2.0 * expected_feedstock_o2, rel=1.0e-10, abs=1.0e-25
        )
        assert lot.origin_atom_moles.get("reagent", {}).get("O", 0.0) == pytest.approx(
            2.0 * expected_reagent_o2,
            rel=1.0e-10,
            abs=1.0e-25,
        )
    sio_offgas = next(
        lot for lot in transition.credits
        if lot.account == "terminal.offgas" and "SiO" in lot.species_kg
    )
    sio_mol = sio_offgas.species_moles_for(sim.species_formula_registry)["SiO"]
    assert sio_offgas.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        input_sio_mol, rel=0.0, abs=1.0e-14
    )
    assert sio_mol == pytest.approx(
        input_sio_mol, rel=0.0, abs=1.0e-14
    )
    assert sio_offgas.origin_atom_moles.get("reagent", {}).get(
        "O", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)
    transition.validate_conservation(sim.species_formula_registry)
    yield_report = build_yield_disposition(sim)
    oxygen_row = next(
        row
        for row in yield_report["fraction_table"]["rows"]
        if row["element"] == "O"
    )
    # Yield counts only feedstock O atoms. Each stored mol O2 contributes
    # twice the inlet coproduct share, tending to zero for pure reagent.
    feedstock_share = coproduct_o2_mol / (inlet_o2_mol + coproduct_o2_mol)
    assert oxygen_row["destination_mol_atoms"]["product_oxygen"] == (
        pytest.approx(
            2.0 * (expected_admitted + expected_accumulated) * feedstock_share,
            rel=0.0,
            abs=1.0e-14,
        )
    )


@pytest.mark.parametrize(
    ("inlet_o2_mol", "coproduct_o2_mol"),
    [(0.05, 0.20), (6.0, 4.0)],
    ids=["small-mixed", "no-cold-train-6-4-full-drain"],
)
def test_production_bleed_keeps_mixed_o2_and_sio_credit_origins(
    monkeypatch, inlet_o2_mol: float, coproduct_o2_mol: float,
) -> None:
    from simulator.thermal_train import NoColdTrain

    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=inlet_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL,
        eta_absorb=0.0,
        target_fO2_log=-9.5,
    )
    sim._apply_o2_bubbler()
    sio_data = sim.vapor_pressures["oxide_vapors"]["SiO"]
    sio_stoich = sim._evaporation_stoich("SiO", sio_data)
    sio_rate_kg_hr = (
        coproduct_o2_mol
        * OXYGEN_MOLAR_MASS_KG_PER_MOL
        / float(sio_stoich["O2_per_product_kg"])
    )
    sim._credit_evaporation_transition(
        "SiO",
        sio_rate_kg_hr,
        sio_rate_kg_hr,
        sio_data,
        apply_evaporative_redox_source_terms=False,
    )
    monkeypatch.setattr(
        sim,
        "_cold_train_capacity_policy",
        lambda: (NoColdTrain("mixed-origin-production-bleed"), None),
    )

    result = sim._dispatch_overhead_bleed(force_drain_all=True)

    assert result.transition is not None
    transition = sim.atom_ledger.transitions[-1]
    o2_credits = [lot for lot in transition.credits if "O2" in lot.species_kg]
    assert len(o2_credits) == 1
    vent = o2_credits[0]
    assert vent.account == "terminal.oxygen_melt_offgas_stored"
    assert vent.species_moles_for(sim.species_formula_registry)["O2"] == pytest.approx(
        inlet_o2_mol + coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    sio_offgas = next(
        lot for lot in transition.credits
        if lot.account == "terminal.offgas" and "SiO" in lot.species_kg
    )
    # Premise: inlet and co-evolved O2 are well-mixed molecules, while SiO's
    # oxygen stays in its separate species pool.
    # Algebra: an O2 atom balance doubles each molecule count; units are mol
    # O-atoms. Limits: inlet-only selects reagent, coproduct-only selects
    # feedstock, and zero O2 creates no O2 credit.
    assert vent.origin_atom_moles["reagent"]["O"] == pytest.approx(
        2.0 * inlet_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert vent.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert sio_offgas.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        2.0 * coproduct_o2_mol, rel=0.0, abs=1.0e-14
    )
    assert sio_offgas.origin_atom_moles.get("reagent", {}).get(
        "O", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1.0e-14)
    assert "O2" not in sim.product_ledger()
    payload = build_yield_disposition(sim)
    stored_streams = [
        stream for stream in payload["terminal_species_streams"]
        if stream["account"] == "terminal.oxygen_melt_offgas_stored"
    ]
    assert len(stored_streams) == 1
    assert stored_streams[0]["destination"] == "product_oxygen"
    oxygen = next(
        row for row in payload["fraction_table"]["rows"]
        if row["element"] == "O"
    )
    assert oxygen["destination_fractions"].get("product_oxygen", 0.0) > 0.0
    assert payload["closure"]["maximum_residual_fraction"] <= 5.0e-14


def test_o2_bubbler_hour_reset_retains_external_overhead_provenance() -> None:
    sim = _make_sim()
    retained_o2_mol = 2.5
    sim._o2_bubbler_external_o2_in_overhead_mol = retained_o2_mol
    sim._o2_bubbler_overhead_passthrough_pending_kg = 0.0

    sim._reset_o2_bubbler_telemetry_for_hour()

    retained_o2_kg = retained_o2_mol * OXYGEN_MOLAR_MASS_KG_PER_MOL
    assert sim._o2_bubbler_injected_kg == pytest.approx(0.0)
    assert sim._o2_bubbler_absorbed_kg == pytest.approx(0.0)
    assert sim._o2_bubbler_passthrough_kg == pytest.approx(0.0)
    assert sim._o2_bubbler_vented_kg == pytest.approx(0.0)
    assert sim._o2_bubbler_overhead_passthrough_pending_kg == pytest.approx(
        retained_o2_kg
    )
    assert sim._last_o2_bubbler_diagnostic == {
        "status": "ok",
        "reason": "retained_overhead_passthrough_pending",
        "retained_external_o2_mol": retained_o2_mol,
        "pending_passthrough_kg": pytest.approx(retained_o2_kg),
    }


def test_o2_bubbler_raised_fo2_is_visible_to_equilibrium_path(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.campaign = CampaignPhase.C4
    sim.melt.campaign_hour = 1
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    target = -9.75
    _configure_o2_bubbler(
        sim,
        rate_kg_per_hr=1.0,
        eta_absorb=1.0,
        target_fO2_log=target,
    )
    seen_fO2: list[float] = []

    monkeypatch.setattr(sim, "_update_temperature", lambda: None)
    order = []

    bubbler = sim._apply_o2_bubbler

    def record_bubbler(**kwargs):
        order.append("bubbler")
        return bubbler(**kwargs)

    def record_respeciation(**kwargs):
        if "outflow_uptake_mol" in kwargs:
            order.append("settlement")
        return _record_unfunded_respeciation(sim)

    def record_equilibrium(*, run_post_equilibrium_sulfsat=True):
        order.append("equilibrium")
        seen_fO2.append(sim._current_melt_redox_fO2_log())
        return SimpleNamespace()

    monkeypatch.setattr(sim, "_apply_o2_bubbler", record_bubbler)
    monkeypatch.setattr(sim, "_apply_fe_redox_respeciation", record_respeciation)
    monkeypatch.setattr(
        sim,
        "_apply_native_fe_saturation_split",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(sim, "_get_equilibrium", record_equilibrium)
    monkeypatch.setattr(sim, "_calculate_evaporation", lambda _eq: EvaporationFlux())

    sim.step()

    assert order == ["bubbler", "equilibrium", "settlement"]
    # 2026-07-11 0.5.10 E-MOVE: with ledger-backed respeciation monkeypatched
    # away, the bubbler request is not enough to raise the active melt fO2.
    assert seen_fO2[-1] == pytest.approx(-10.0)


@pytest.mark.parametrize(
    ("terms", "capacity", "expected_reason"),
    [
        ({"test_reductant_sink": -1.0}, 0.0, "no_melt_redox_capacity"),
        (
            {
                "test_reductant_sink": -1.0,
                "test_oxidant_source": 1.0,
            },
            10.0,
            "below_threshold",
        ),
    ],
)
def test_redox_source_breakdown_marks_skipped_terms(
    monkeypatch,
    terms: dict[str, float],
    capacity: float,
    expected_reason: str,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim._sync_oxygen_reservoir_mirror()
    monkeypatch.setattr(
        sim,
        "_melt_redox_capacity_mol_per_ln_fO2",
        lambda **_: capacity,
    )

    sim._apply_oxygen_reservoir_redox_source_terms(
        terms,
        exchange_direction="redox_source:test_reductant_sink",
    )

    reservoir = sim.melt.oxygen_reservoir
    breakdown = sim._redox_source_breakdown_diagnostic()
    assert breakdown["terms_mol_o2_equiv_by_label"] == pytest.approx(terms)
    assert breakdown["applied_terms_mol_o2_equiv_by_label"] == {}
    assert breakdown["skipped_terms_mol_o2_equiv_by_label"] == pytest.approx(
        terms
    )
    assert set(breakdown["skipped_reasons_by_label"].values()) == {
        expected_reason
    }
    assert breakdown["redox_source_terms_applied"] is False
    assert breakdown["redox_source_skip_reason"] == expected_reason
    assert breakdown["delta_ln_fO2"] == pytest.approx(0.0)
    assert reservoir.redox_source_terms_applied is False
    assert reservoir.redox_source_skip_reason == expected_reason
    assert reservoir.redox_source_skipped_terms_mol_o2_equiv == pytest.approx(
        terms
    )
    assert reservoir.exchange_direction.endswith(f":skipped:{expected_reason}")


def test_redox_source_treats_denormal_capacity_as_no_melt_redox_capacity(
    monkeypatch,
) -> None:
    # A denormal/underflow melt redox capacity (2.0864e-320 mol per ln fO2 — a subnormal
    # double, far below a single cation) is physically NO capacity, not a tiny real one.
    # It is diagnosed as no_melt_redox_capacity at the capacity floor, BEFORE any candidate
    # fO2 is computed — so the honest root cause is reported rather than an out-of-range or
    # saturation refusal derived from dividing a source term by ~0. This matches the SSO-R
    # validation-map exact-full-dose row (see test_sso_r_validation_map). Floor lives in
    # simulator/core.py _apply_oxygen_reservoir_redox_source_terms (C_m <= NOOP_MOL).
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -1614.1695751928787
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    monkeypatch.setattr(
        sim,
        "_melt_redox_capacity_mol_per_ln_fO2",
        lambda **_: 2.0864e-320,
    )

    reservoir = sim._apply_oxygen_reservoir_redox_source_terms(
        {"redox_source:evaporative_metal_loss": 0.0001505988658952519},
        exchange_direction="redox_source:evaporative_loss",
    )

    # Reservoir untouched (the term cannot be absorbed) and diagnosed as the honest root
    # cause, not a downstream candidate-fO2 artifact.
    assert math.isfinite(reservoir.melt_intrinsic_fO2_log)
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(
        -1614.1695751928787
    )
    assert reservoir.redox_source_terms_applied is False
    assert reservoir.redox_source_skip_reason == "no_melt_redox_capacity"
    assert reservoir.redox_source_skipped_terms_mol_o2_equiv == pytest.approx(
        {"redox_source:evaporative_metal_loss": 0.0001505988658952519}
    )
    # no_melt_redox_capacity is diagnosed before a candidate fO2 is computed, so no
    # out-of-range / saturation refusal context is emitted.
    assert reservoir.redox_source_refusal_context == {}


def test_redox_source_bounds_finite_absurd_candidate_fo2(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    temperature_K = 1873.15
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = temperature_K
    sim._sync_oxygen_reservoir_mirror()
    monkeypatch.setattr(
        sim,
        "_melt_redox_capacity_mol_per_ln_fO2",
        lambda **_: 1e-9,
    )

    reservoir = sim._apply_oxygen_reservoir_redox_source_terms(
        {"redox_source:evaporative_metal_loss": 1000.0},
        exchange_direction="redox_source:evaporative_loss",
        temperature_K=temperature_K,
    )

    pressure_bar = max(sim.melt.p_total_mbar / 1000.0, sim._vacuum_floor_bar())
    assert reservoir.melt_intrinsic_fO2_log == math.log10(pressure_bar)
    assert reservoir.redox_source_terms_applied is True
    assert reservoir.redox_source_skip_reason == ""
    assert reservoir.redox_source_refusal_context == {}


def test_redox_source_valid_candidate_fo2_still_applies_exact_delta() -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0  # Keep the small increment below the gas ceiling.
    sim.melt.temperature_C = 1600.0
    temperature_K = 1873.15
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = temperature_K
    sim._sync_oxygen_reservoir_mirror()
    capacity = sim._melt_redox_capacity_mol_per_ln_fO2(
        fO2_log=sim._current_melt_redox_fO2_log(),
        T_K=temperature_K,
    )

    reservoir = sim._apply_oxygen_reservoir_redox_source_terms(
        {"redox_source:test_valid": capacity * math.log(10.0) * 0.25},
        temperature_K=temperature_K,
    )

    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(-8.75)
    assert reservoir.redox_source_terms_applied is True
    assert reservoir.redox_source_skip_reason == ""
    assert reservoir.redox_source_refusal_context == {}


def test_nonfinite_reservoir_fo2_raises_accounting_error_with_attribution() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim._redox_source_terms_this_hr = {"redox_source:test": 1.25}
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = math.inf

    with pytest.raises(AccountingError) as excinfo:
        sim._sync_oxygen_reservoir_mirror()

    message = str(excinfo.value)
    assert "sync_oxygen_reservoir_mirror" in message
    assert "temperature_C" in message
    assert "headspace_o2_mol" in message
    assert "source_terms_mol_o2_equiv" in message
    assert "redox_source:test" in message


def test_c3_na_source_term_comes_from_committed_transition() -> None:
    # One hour withdraws one third of the shuttle inventory. For
    # 2 Na + FeO -> Na2O + Fe, 649.2 mol Na consumes 324.6 mol FeO.
    # The batch already holds more than this, so the remaining mol are
    # initial minus the draw. At zero dose the inventory is unchanged.
    sim = _make_sim(additives_kg={"Na": 3 * 649.2 * MOLAR_MASS["Na"] / 1000})
    account = "process.cleaned_melt"
    initial = sim.atom_ledger.physical_mol_by_account(account)["FeO"]
    assert initial > 324.6
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 1150.0
    reservoir = sim.melt.oxygen_reservoir
    reservoir.melt_intrinsic_fO2_log = -11.0
    reservoir.reference_T_K = 1423.15
    sim._sync_oxygen_reservoir_mirror()
    transitions_before = len(sim.atom_ledger.transitions)

    sim._shuttle_inject_Na(target_stage="feo_cleanup", liquid_fraction=1.0)

    transition = sim.atom_ledger.transitions[-1]
    assert len(sim.atom_ledger.transitions) == transitions_before + 1
    assert transition.name == "c3_na_shuttle_reduction"
    transition.validate_conservation(sim.species_formula_registry)
    assert _cleaned_melt_debit_mol(sim, transition, "FeO") == pytest.approx(324.6)
    assert _transition_account_species_mol(
        sim, transition, side="credits", account=account, species="Na2O",
    ) == pytest.approx(324.6)
    assert sim.atom_ledger.physical_mol_by_account(account)["FeO"] == pytest.approx(
        initial - 324.6
    )
    reservoir = sim.melt.oxygen_reservoir
    assert reservoir.redox_source_net_mol_o2_equiv == 0.0
    assert reservoir.redox_source_delta_ln_fO2 == 0.0
    assert reservoir.melt_intrinsic_fO2_log == -11.0
    state = sim._compute_native_fe_saturation_extent()["native_fe_state"]
    assert reservoir.melt_intrinsic_fO2_log >= feo_iw_log10_fO2_bar(
        1423.15, a_feo=state["native_fe_activity"],
    )


def test_na_shuttle_counts_only_the_ferric_reduction_leg() -> None:
    sim = _make_sim()

    def lot(account, **moles):
        return MaterialLot(account, {
            species: mol * resolve_species_formula(
                species, sim.species_formula_registry,
            ).molar_mass_kg_per_mol()
            for species, mol in moles.items()
        })

    # 12.24 mol Na reduces ferric to ferrous. The other 162.76 mol
    # reduces 81.38 mol FeO to metal without changing the redox source.
    transition = LedgerTransition(
        name="c3_na_shuttle_reduction",
        debits=(
            lot("process.cleaned_melt", Fe2O3=6.12, FeO=81.38),
            lot("process.reagent_inventory", Na=175.0),
        ),
        credits=(
            lot("process.cleaned_melt", Na2O=87.5, FeO=12.24),
            lot("process.metal_phase", Fe=81.38),
        ),
    )
    transition.validate_conservation(sim.species_formula_registry)
    terms = sim._cleaned_melt_reduction_source_terms_from_transition(
        transition, label="redox_source:c3_na_shuttle_reduction",
    )
    assert terms["redox_source:c3_na_shuttle_reduction"] == pytest.approx(-3.06)


def test_reducing_tangent_stops_at_fe_feo_and_reports_excess(monkeypatch):
    sim = _make_sim()
    sim.melt.temperature_C = 1150.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim.melt.oxygen_reservoir.reference_T_K = 1423.15
    sim._sync_oxygen_reservoir_mirror()
    state = sim._compute_native_fe_saturation_extent()["native_fe_state"]
    floor = feo_iw_log10_fO2_bar(1423.15, a_feo=state["native_fe_activity"])
    monkeypatch.setattr(sim, "_melt_redox_source_capacity_mol_per_ln_fO2", lambda **_: 1.0)
    label = "redox_source:test_reductant_sink"
    reservoir = sim._apply_oxygen_reservoir_redox_source_terms({label: -162.3})
    applied = (floor + 10.0) * math.log(10.0)
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(floor)
    assert reservoir.redox_source_applied_terms_mol_o2_equiv[label] == pytest.approx(applied)
    assert reservoir.redox_source_skip_reason == "fe_feo_saturation"
    notice, = reservoir.redox_source_refusal_context["notices"]
    assert notice["type"] == "typed_notice"
    assert notice["kind"] == "extrapolation_below_calibration_floor"
    assert notice["temperature_K"] == 1423.15
    assert reservoir.redox_source_refusal_context["unapplied_mol_o2_equiv"] == pytest.approx(
        -162.3 - applied
    )


def test_c3_na_source_terms_preserve_same_hour_exchange_observables() -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 1150.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.05},
        source="test finite headspace O2 holdup",
        material_origin="feedstock",
    )

    exchange = sim._apply_oxygen_reservoir_exchange()
    exchange_direction = exchange.exchange_direction
    exchange_o2_mol = exchange.exchange_o2_mol
    exchange_transition_name = exchange.exchange_transition_name
    k_O_m_s = exchange.k_O_m_s
    tau_hr = exchange.tau_hr
    ledger_pO2 = exchange.headspace_ledger_pO2_bar
    transport_pO2 = exchange.headspace_transport_pO2_bar

    assert abs(exchange_o2_mol) > OXYGEN_RESERVOIR_NOOP_MOL
    assert exchange_direction
    assert k_O_m_s > 0.0
    assert tau_hr > 0.0

    sim._shuttle_inject_Na(target_stage="feo_cleanup", liquid_fraction=1.0)
    snapshot = sim._make_snapshot()
    reservoir = snapshot.oxygen_reservoir
    label = "redox_source:c3_na_shuttle_reduction"

    # The balanced shuttle leaves all earlier exchange observables intact.
    assert reservoir["k_O_m_s"] == pytest.approx(k_O_m_s)
    assert reservoir["tau_hr"] == pytest.approx(tau_hr)
    assert reservoir["exchange_o2_mol"] == pytest.approx(exchange_o2_mol)
    assert reservoir["exchange_transition_name"] == exchange_transition_name
    assert reservoir["headspace_ledger_pO2_bar"] == pytest.approx(ledger_pO2)
    assert reservoir["headspace_transport_pO2_bar"] == pytest.approx(
        transport_pO2
    )
    assert reservoir["exchange_direction"] == exchange_direction
    assert label not in reservoir["redox_source_terms_mol_o2_equiv"]
    assert label not in reservoir["redox_source_applied_terms_mol_o2_equiv"]
    assert reservoir["redox_source_skipped_terms_mol_o2_equiv"] == {}


def test_c3_k_source_term_comes_from_committed_transition() -> None:
    sim = _make_sim(additives_kg={"K": 12.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_K)
    sim.melt.campaign = CampaignPhase.C3_K
    sim.melt.temperature_C = 800.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -7.0
    sim._sync_oxygen_reservoir_mirror()

    sim._shuttle_inject_K(liquid_fraction=1.0)

    transition = sim.atom_ledger.transitions[-1]
    feo_mol = _cleaned_melt_debit_mol(sim, transition, "FeO")
    label = "redox_source:c3_k_shuttle_reduction"
    assert feo_mol > 0.0
    assert label not in sim.melt.oxygen_reservoir.redox_source_terms_mol_o2_equiv


def test_c3_na_cr_ti_source_term_scales_each_target_oxide() -> None:
    sim = _make_sim(additives_kg={"Na": 50.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 200.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -11.0
    sim._sync_oxygen_reservoir_mirror()

    sim._shuttle_inject_Na(target_stage="cr_ti", liquid_fraction=1.0)

    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "c3_na_shuttle_reduction"
    )
    label = "redox_source:c3_na_shuttle_reduction"
    feo_mol = _cleaned_melt_debit_mol(sim, transition, "FeO")
    cr2o3_mol = _cleaned_melt_debit_mol(sim, transition, "Cr2O3")
    tio2_mol = _cleaned_melt_debit_mol(sim, transition, "TiO2")
    assert cr2o3_mol > 0.0
    assert tio2_mol == pytest.approx(0.0)
    assert _transition_account_species_mol(
        sim, transition, side="credits", account="process.cleaned_melt", species="Na2O",
    ) == pytest.approx(feo_mol + 3 * cr2o3_mol + 2 * tio2_mol)
    assert sim._cleaned_melt_reduction_source_terms_from_transition(
        transition, label=label,
    ) == {}


def test_c3_na_ferric_only_full_reduction_has_nonzero_source_term() -> None:
    sim = _make_custom_feedstock_sim(
        {
            "ferrous_melt": {
                "label": "Ferrous melt for ferric reduction test",
                "composition_wt_pct": {"FeO": 1.0, "SiO2": 99.0},
            }
        },
        "ferrous_melt",
    )
    formula_mass_kg_per_mol = {
        species: resolve_species_formula(
            species, sim.species_formula_registry
        ).molar_mass_kg_per_mol()
        for species in ("FeO", "Fe2O3", "Na", "Na2O", "Fe")
    }
    ferrous_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")["FeO"]
    ferric_mol = 1.0
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"Fe2O3": ferric_mol},
        source="ferric-only leg source test",
        material_origin="feedstock",
    )
    sim.atom_ledger.load_external_mol(
        "process.reagent_inventory",
        {"Na": 2.0 * ferrous_mol + 7.0 * ferric_mol},
        source="sodium for FeO removal and ferric source test",
        material_origin="reagent",
    )

    original_feo_reduction = LedgerTransition(
        name="remove_original_feo_before_ferric_full_reduction",
        debits=(
            MaterialLot(
                "process.cleaned_melt",
                {"FeO": ferrous_mol * formula_mass_kg_per_mol["FeO"]},
            ),
            MaterialLot(
                "process.reagent_inventory",
                {"Na": 2.0 * ferrous_mol * formula_mass_kg_per_mol["Na"]},
            ),
        ),
        credits=(
            MaterialLot(
                "process.cleaned_melt",
                {"Na2O": ferrous_mol * formula_mass_kg_per_mol["Na2O"]},
            ),
            MaterialLot(
                "process.metal_phase",
                {"Fe": ferrous_mol * formula_mass_kg_per_mol["Fe"]},
            ),
        ),
    )
    original_feo_reduction.validate_conservation(
        sim.species_formula_registry,
        mass_tolerance_kg=1e-12,
        atom_tolerance_mol=1e-12,
        relative_tolerance=1e-12,
    )
    sim.atom_ledger.apply(original_feo_reduction)
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
        "FeO", 0.0
    ) == pytest.approx(0.0)
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt")[
        "Fe2O3"
    ] == pytest.approx(ferric_mol)

    transition = LedgerTransition(
        name="c3_na_shuttle_reduction",
        debits=(
            MaterialLot(
                "process.cleaned_melt",
                {"Fe2O3": ferric_mol * formula_mass_kg_per_mol["Fe2O3"]},
            ),
            MaterialLot(
                "process.reagent_inventory",
                {"Na": 6.0 * ferric_mol * formula_mass_kg_per_mol["Na"]},
            ),
        ),
        credits=(
            MaterialLot(
                "process.cleaned_melt",
                {
                    "Na2O": 3.0
                    * ferric_mol
                    * formula_mass_kg_per_mol["Na2O"]
                },
            ),
            MaterialLot(
                "process.metal_phase",
                {"Fe": 2.0 * ferric_mol * formula_mass_kg_per_mol["Fe"]},
            ),
        ),
    )

    transition.validate_conservation(
        sim.species_formula_registry,
        mass_tolerance_kg=1e-12,
        atom_tolerance_mol=1e-12,
        relative_tolerance=1e-12,
    )
    assert transition.debit_atom_moles(sim.species_formula_registry) == pytest.approx(
        transition.credit_atom_moles(sim.species_formula_registry),
        rel=0.0,
        abs=1e-12,
    )
    metal_fe_before_ferric_leg = sim.atom_ledger.mol_by_account(
        "process.metal_phase"
    ).get("Fe", 0.0)
    sim.atom_ledger.apply(transition)
    assert sim.atom_ledger.mol_by_account("process.reagent_inventory")[
        "Na"
    ] == pytest.approx(ferric_mol)
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
        "Fe2O3", 0.0
    ) == pytest.approx(0.0)
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
        "FeO", 0.0
    ) == pytest.approx(0.0)
    assert sim.atom_ledger.mol_by_account("process.metal_phase")[
        "Fe"
    ] == pytest.approx(metal_fe_before_ferric_leg + 2.0 * ferric_mol)

    # Six Na cost 6/4 O2 and two exported Fe return 2/2 O2 per Fe2O3.
    label = "redox_source:c3_na_shuttle_reduction"
    sim._apply_transition_redox_source_terms(
        transition,
        label=label,
        exchange_direction=label,
    )

    assert sim._redox_source_breakdown_diagnostic()[
        "terms_mol_o2_equiv_by_label"
    ][label] / ferric_mol == pytest.approx(-0.5)
    assert sim.melt.oxygen_reservoir.redox_source_terms_mol_o2_equiv[
        label
    ] / ferric_mol == pytest.approx(-0.5)


def test_c3_na_hour_record_carries_ferric_suppression_notice() -> None:
    sim = _make_sim(additives_kg={"Na": 0.03})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.atom_ledger.load_external_mol(
        "process.cleaned_melt",
        {"Fe2O3": 10.0},
        source="ferric shuttle notice test",
        material_origin="feedstock",
    )
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 1150.0

    sim._shuttle_inject_Na(target_stage="feo_cleanup", liquid_fraction=1.0)

    snapshot = sim._make_snapshot()
    notices = snapshot.redox_source_breakdown["notices"]
    notice = next(
        item
        for item in notices
        if item.get("code") == FERRIC_FIRST_METAL_SUPPRESSED_CODE
    )
    transition = sim.atom_ledger.transitions[-1]

    assert "process.metal_phase" not in transition.credits
    assert notice["type"] == "typed_notice"
    assert notice["closed_redox_fe0_mol"] == pytest.approx(0.0)
    ferric_debit_mol = _cleaned_melt_debit_mol(sim, transition, "Fe2O3")
    assert ferric_debit_mol > 0.0
    assert snapshot.redox_source_breakdown[
        "terms_mol_o2_equiv_by_label"
    ]["redox_source:c3_na_shuttle_reduction"] == pytest.approx(
        -0.5 * ferric_debit_mol
    )


def test_runner_reads_redox_source_breakdown() -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 1150.0
    sim._apply_oxygen_reservoir_redox_source_terms({"redox_source:test": -0.01})
    snapshot = sim._make_snapshot()
    snapshot.fe_redox_split = sim._compute_fe_redox_split_diagnostic()

    summary = build_per_hour_summary(sim, snapshot, include_fe_redox_split=True)

    label = "redox_source:test"
    breakdown = summary["redox_source_breakdown"]
    assert label in breakdown["terms_mol_o2_equiv_by_label"]
    assert breakdown["terms_mol_o2_equiv_by_label"][label] < 0.0
    assert breakdown["ferric_divergence"]["warning_threshold_abs"] == pytest.approx(
        FERRIC_DIVERGENCE_WARNING_THRESHOLD
    )
    assert breakdown["ferric_divergence"][
        "warning_threshold_ferric_fraction_abs"
    ] == pytest.approx(
        FERRIC_DIVERGENCE_WARNING_THRESHOLD
    )
    assert "fe_redox_split" in summary


def test_redox_source_breakdown_stamp_survives_campaign_transition_seam() -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.hour = 17
    sim.melt.campaign_hour = 3
    sim.melt.temperature_C = 1150.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()

    sim._reset_redox_source_diagnostics_for_hour()
    sim._apply_oxygen_reservoir_redox_source_terms({"redox_source:test": -0.01})
    sim.melt.hour += 1
    sim.melt.campaign_hour += 1
    sim._stamp_redox_source_context_for_current_state(force=True)
    sim.start_campaign(CampaignPhase.C4)

    snapshot = sim._make_snapshot()
    breakdown = snapshot.redox_source_breakdown

    assert snapshot.campaign == CampaignPhase.C4
    assert breakdown["source_context"] == {
        "campaign": "C3_NA",
        "hour": 18,
        "campaign_hour": 4,
    }
    assert breakdown["source_campaign"] == "C3_NA"
    assert breakdown["source_hour"] == 18
    assert breakdown["source_campaign_hour"] == 4
    assert snapshot.oxygen_reservoir["redox_source_context"] == (
        breakdown["source_context"]
    )


def test_mre_source_term_comes_from_committed_anode_o2_transition() -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C5)
    sim.melt.c5_enabled = True
    sim.melt.mre_target_species = "SiO2"
    sim.melt.mre_max_voltage_V = 1.4910580719159003
    sim.melt.temperature_C = 1600.0
    # SiO2 -> Si + O2 removes one mol O2 per mol Si from the melt.
    # Start above Fe/FeO so -n/C_m (mol / (mol per ln)) can lower
    # ln fO2. At saturation the tangent would stop even as anode O2
    # continues to leave the melt, with no compensating overhead leg.
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -6.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    sim._step_mre()

    transition = sim.atom_ledger.transitions[-1]
    label = "redox_source:mre_electrolysis_reduction"
    anode_o2_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account=OXYGEN_MRE_ANODE_ACCOUNT,
        species="O2",
    )
    breakdown = sim._redox_source_breakdown_diagnostic()

    assert transition.name == "mre_electrolysis_reduction"
    assert anode_o2_mol > 0.0
    assert breakdown["terms_mol_o2_equiv_by_label"][label] == pytest.approx(
        -anode_o2_mol
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(0.0)
    assert breakdown["redox_source_terms_applied"] is True
    assert breakdown["applied_terms_mol_o2_equiv_by_label"][label] == pytest.approx(
        -anode_o2_mol
    )
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log < before_fO2


# Mg=12 is the original scale; 50/100 kg are production-scale doses where
# the kg<->mol round-trip float residual on the 4 Al : 3 Si back-reduction
# exceeded the absolute NOOP floor and leaked a spurious back label (grok
# ch2b review). The primary pass is also net-zero in O2-equivalent because
# its Al2O3 oxygen remains in cleaned_melt as MgO.
@pytest.mark.parametrize("mg_dose_kg", [12.0, 50.0, 100.0])
def test_c6_primary_source_term_from_transition_and_back_reduction_nets_zero(
    mg_dose_kg,
) -> None:
    sim = _make_custom_feedstock_sim(
        {
            "oxide": {
                "label": "Oxide",
                "composition_wt_pct": {"Al2O3": 75.0, "SiO2": 20.0, "FeO": 5.0},
            }
        },
        "oxide",
        additives_kg={"Mg": mg_dose_kg},
    )
    sim._init_thermite_inventory()
    # Exercise source-term accounting at the selected C6 hold. Within-noise
    # yield ties choose 1400 C for greater Ellingham-margin headroom.
    sim.melt.temperature_C = 1400.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    sim._step_thermite()

    primary = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "c6_mg_thermite_primary"
    )
    back = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "c6_al_si_back_reduction"
    )
    primary_label = "redox_source:c6_mg_thermite_primary"
    back_label = "redox_source:c6_mg_thermite_back_reduction"
    al2o3_mol = _cleaned_melt_debit_mol(sim, primary, "Al2O3")
    mgo_o2_equiv_mol = _transition_account_o2_equiv_mol(
        sim,
        primary,
        side="credits",
        account="process.cleaned_melt",
        species="MgO",
    )
    breakdown = sim._redox_source_breakdown_diagnostic()

    assert al2o3_mol > 0.0
    assert mgo_o2_equiv_mol == pytest.approx(1.5 * al2o3_mol)
    assert sim._cleaned_melt_reduction_source_terms_from_transition(
        primary,
        label=primary_label,
    ) == {}
    assert primary_label not in breakdown.get(
        "terms_mol_o2_equiv_by_label", {}
    )
    assert sim._c6_back_reduction_redox_source_terms_from_transition(
        back,
        label=back_label,
    ) == {}
    assert back_label not in breakdown.get("terms_mol_o2_equiv_by_label", {})
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        before_fO2
    )


def test_c3_na_melt_credit_cancels_reduction_source() -> None:
    sim = _make_sim(additives_kg={"Na": 12.0})
    sim._init_shuttle_inventory(CampaignPhase.C3_NA)
    sim.melt.campaign = CampaignPhase.C3_NA
    sim.melt.temperature_C = 1150.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()

    sim._shuttle_inject_Na(target_stage="feo_cleanup", liquid_fraction=1.0)

    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "c3_na_shuttle_reduction"
    )
    label = "redox_source:c3_na_shuttle_reduction"
    feo_mol = _cleaned_melt_debit_mol(sim, transition, "FeO")
    residue_na2o_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account=SPENT_REDUCTANT_RESIDUE_ACCOUNT,
        species="Na2O",
    )
    cleaned_na2o_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account="process.cleaned_melt",
        species="Na2O",
    )

    assert feo_mol > 0.0
    assert residue_na2o_mol == pytest.approx(0.0)
    assert cleaned_na2o_mol == pytest.approx(feo_mol)
    assert label not in sim.melt.oxygen_reservoir.redox_source_terms_mol_o2_equiv


@pytest.mark.parametrize(
    (
        "mode",
        "source_account",
        "extent_mol",
        "objective_extent_mol",
        "extent_fraction",
    ),
    [
        ("C3A", C7_AL_CREDIT_ACCOUNT, 10.0, 10.0, 1.0),
        ("C3A", "process.metal_phase", 10.0, 10.0, 1.0),
        ("C12A7", C7_AL_CREDIT_ACCOUNT, 1.0, 1.0, 1.0),
        ("C12A7", "process.metal_phase", 1.0, 1.0, 1.0),
        ("C3A", C7_AL_CREDIT_ACCOUNT, 10.0, 100.0, 0.1),
    ],
)
def test_c7_provider_proposal_round_trip_snaps_balanced_float_residual(
    monkeypatch,
    mode: str,
    source_account: str,
    extent_mol: float,
    objective_extent_mol: float,
    extent_fraction: float,
) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    stoich = BuiltinCaAluminothermicStepProvider._stoich(mode)
    accounts = {
        source_account: {"Al": objective_extent_mol * stoich["Al"]},
        "process.cleaned_melt": {
            "CaO": objective_extent_mol * stoich["CaO"]
        },
    }
    provider_request = IntentRequest(
        intent=ChemistryIntent.CA_ALUMINOTHERMIC_STEP,
        account_view=ProviderAccountView(
            accounts=accounts,
            species_formula_registry={},
        ),
        temperature_C=1200.0,
        pressure_bar=5.0e-5,
        control_inputs={
            "reaction_family": "c7_ca_aluminothermic",
            "campaign": "C7_CA_ALUMINOTHERMIC",
            "decision": "yes",
            "reductant_species": "Al",
            "objective": "ree_enrichment",
            "aluminate_mode": mode,
            "al_source_account": source_account,
            "extent_fraction": extent_fraction,
            "allow_partial_extent": True,
            "hold_temp_C": 1200.0,
            "p_total_mbar": 0.05,
            "pO2_mbar": 0.0,
            "active_ca_condensation_route": True,
            "dedicated_ca_condenser": True,
            "ca_condensation_species": "Ca",
            "ca_condenser_temperature_C": 780.0,
            "thermo_margin_kj_per_mol_o2": 2.0,
            "transport_extent_mol": 1000.0,
            "objective_extent_mol": objective_extent_mol,
        },
    )
    provider_result = BuiltinCaAluminothermicStepProvider().dispatch(
        provider_request
    )
    assert provider_result.status == "ok"
    assert provider_result.transition is not None
    assert provider_result.diagnostic["r_c7"] == pytest.approx(extent_mol)
    sim = object.__new__(PyrolysisSimulator)
    sim.species_formula_registry = {}
    transition = _proposal_to_ledger_transition(
        provider_result.transition,
        sim.species_formula_registry,
    )
    transition.validate_conservation(sim.species_formula_registry)

    label = "redox_source:c7_ca_aluminothermic_reduction"
    assert sim._c7_aluminothermic_redox_source_terms_from_transition(
        transition,
        label=label,
    ) == {}
    assert sim._apply_c7_aluminothermic_redox_source_terms(
        transition,
        label=label,
        exchange_direction=label,
    ) is None


def test_c7_external_al_credit_changes_cao_basis_without_fe_redox_step(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C7"].update(
        {"enabled": True, "al_credit_limit_kg": 20.0, "extent_fraction": 0.1}
    )
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("targeted_super_kreep_ore", mass_kg=1000.0)
    sim.start_campaign(CampaignPhase.C7_CA_ALUMINOTHERMIC)
    sim.melt.temperature_C = 1200.0
    # C7 shell band (0.01–0.1 mbar) at D=0.12 is transitional (Kn>0.01);
    # enlarge D so Kn is viscous and ledger yields stay authorized — this
    # test covers redox/credit accounting, not transport-domain refusal.
    sim.overhead_model.pipe_diameter_m = 1.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim._current_melt_redox_fO2_log()
    before_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")

    sim._step_c7_ca_aluminothermic()

    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "ca_aluminothermic_c3a_credit_al"
    )
    label = "redox_source:c7_ca_aluminothermic_reduction"
    ca_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account="process.overhead_gas",
        species="Ca",
    )
    external_al_mol = _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account=C7_AL_CREDIT_ACCOUNT,
        species="Al",
    )
    breakdown = sim._redox_source_breakdown_diagnostic()

    assert ca_mol > 0.0
    assert external_al_mol > 0.0
    assert _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.metal_phase",
        species="Al",
    ) == pytest.approx(0.0)
    # 2 Al + 3 CaO -> Al2O3 + 3 Ca: Al oxidation and Ca release each
    # account for 3 O atoms (1.5 mol O2-equivalent), so this transition
    # contributes no net oxygen to the melt redox reservoir.
    assert 0.75 * external_al_mol == pytest.approx(0.5 * ca_mol)
    assert breakdown.get("terms_mol_o2_equiv_by_label", {}).get(
        label, 0.0
    ) == 0.0
    assert label not in breakdown.get("applied_terms_mol_o2_equiv_by_label", {})
    assert label not in breakdown.get("skipped_reasons_by_label", {})
    assert _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.cleaned_melt",
        species="CaO",
    ) == pytest.approx(2.0 * ca_mol)
    after_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    assert after_mol["FeO"] == before_mol["FeO"]
    assert after_mol.get("Fe2O3", 0.0) == before_mol.get("Fe2O3", 0.0)
    assert after_mol["CaO"] < before_mol["CaO"]
    transition.validate_conservation(sim.species_formula_registry)

    # This branch stores fO2 as a scalar: with no C7 source term and unchanged
    # Fe inventories, the scalar must remain exactly unchanged. At the b-899
    # rebase, replace this with the redox owner's Kress inverse on the new
    # composition and the same Fe2+/Fe3+ inventory, to its solver tolerance.
    fO2_change = sim._current_melt_redox_fO2_log() - before_fO2
    assert fO2_change == 0.0
    assert sim._current_melt_redox_fO2_log() == before_fO2
    assert sim.melt.oxygen_reservoir.redox_source_delta_ln_fO2 == 0.0


def test_c7_mixed_in_situ_and_external_al_balances_both_source_accounts(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C7"].update(
        {"enabled": True, "al_credit_limit_kg": 20.0, "extent_fraction": 0.1}
    )
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("targeted_super_kreep_ore", mass_kg=1000.0)
    sim.atom_ledger.load_external_mol(
        "process.metal_phase",
        {"Al": 2.0},
        source="test limited in-situ Al inventory",
        material_origin="feedstock",
    )
    sim.start_campaign(CampaignPhase.C7_CA_ALUMINOTHERMIC)
    sim.melt.temperature_C = 1200.0
    # Keep Kn viscous so C7 ledger extent is authorized (see external-credit twin).
    sim.overhead_model.pipe_diameter_m = 1.0

    sim._step_c7_ca_aluminothermic()

    in_situ = next(
        transition
        for transition in sim.atom_ledger.transitions
        if transition.name == "ca_aluminothermic_c3a_in_situ_al"
    )
    credit = next(
        transition
        for transition in sim.atom_ledger.transitions
        if transition.name == "ca_aluminothermic_c3a_credit_al"
    )
    label = "redox_source:c7_ca_aluminothermic_reduction"
    credit_ca_mol = _transition_account_species_mol(
        sim,
        credit,
        side="credits",
        account="process.overhead_gas",
        species="Ca",
    )
    total_ca_mol = credit_ca_mol + _transition_account_species_mol(
        sim,
        in_situ,
        side="credits",
        account="process.overhead_gas",
        species="Ca",
    )
    breakdown = sim._redox_source_breakdown_diagnostic()

    assert credit_ca_mol > 0.0
    assert total_ca_mol > credit_ca_mol
    assert sim._c7_aluminothermic_redox_source_terms_from_transition(
        in_situ,
        label=label,
    ) == {}
    assert sim._c7_aluminothermic_redox_source_terms_from_transition(
        credit,
        label=label,
    ) == {}
    assert label not in breakdown.get("terms_mol_o2_equiv_by_label", {})
    assert label not in breakdown.get("applied_terms_mol_o2_equiv_by_label", {})
    assert label not in breakdown.get("skipped_reasons_by_label", {})


def test_c7_in_situ_al_route_has_no_redox_source_term(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C7"].update(
        {"enabled": True, "al_credit_limit_kg": 0.0, "extent_fraction": 0.1}
    )
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("targeted_super_kreep_ore", mass_kg=1000.0)
    sim.atom_ledger.load_external_mol(
        "process.metal_phase",
        {"Al": 1000.0},
        source="test in-situ Al inventory",
        material_origin="feedstock",
    )
    sim.start_campaign(CampaignPhase.C7_CA_ALUMINOTHERMIC)
    sim.melt.temperature_C = 1200.0
    # Keep Kn viscous so C7 ledger extent is authorized (see external-credit twin).
    sim.overhead_model.pipe_diameter_m = 1.0

    sim._step_c7_ca_aluminothermic()

    transition = next(
        transition
        for transition in reversed(sim.atom_ledger.transitions)
        if transition.name == "ca_aluminothermic_c3a_in_situ_al"
    )
    label = "redox_source:c7_ca_aluminothermic_reduction"
    breakdown = sim._redox_source_breakdown_diagnostic()

    assert _transition_account_species_mol(
        sim,
        transition,
        side="debits",
        account="process.metal_phase",
        species="Al",
    ) > 0.0
    assert label not in breakdown.get("terms_mol_o2_equiv_by_label", {})


def test_c7_transport_diagnostic_uses_provider_route_gate(monkeypatch) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C7"].update(
        {
            "enabled": True,
            "al_credit_limit_kg": 20.0,
            "extent_fraction": 0.1,
            "ca_condenser_temperature_C": 1000.0,
        }
    )
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("targeted_super_kreep_ore", mass_kg=1000.0)
    sim.start_campaign(CampaignPhase.C7_CA_ALUMINOTHERMIC)
    sim.melt.temperature_C = 1200.0
    ledger_before = sim.atom_ledger.mol_by_account()

    sim._step_c7_ca_aluminothermic()

    diagnostic = sim._last_c7_diagnostic
    assert diagnostic["r_transport"] == pytest.approx(0.0)
    assert diagnostic["transport_ca_mol"] == pytest.approx(0.0)
    assert diagnostic["c7_transport_refusal"] == (
        "no_active_route_or_pressure_outside_vacuum_envelope"
    )
    assert sim._last_c7_refusal_diagnostic == {
        "reason_refused": "no_active_route_or_pressure_outside_vacuum_envelope",
        "c7_transport_refusal": (
            "no_active_route_or_pressure_outside_vacuum_envelope"
        ),
        "r_transport": pytest.approx(0.0),
        "transport_ca_mol": pytest.approx(0.0),
        "c7_overhead_pressure_pa": pytest.approx(
            diagnostic["c7_overhead_pressure_pa"]
        ),
    }
    assert sim.atom_ledger.mol_by_account() == ledger_before


def test_c7_transport_refusal_preserves_preexisting_overhead_ca(monkeypatch) -> None:
    monkeypatch.setattr(
        BuiltinCaAluminothermicStepProvider,
        "_computed_thermo_margin_kj_per_mol_o2",
        lambda self, hold_temp_C, p_ca_pa=None: 2.0,
    )
    setpoints = copy.deepcopy(_load_yaml("setpoints.yaml"))
    setpoints["campaigns"]["C7"].update(
        {
            "enabled": True,
            "al_credit_limit_kg": 20.0,
            "extent_fraction": 0.1,
            "ca_condenser_temperature_C": 1000.0,
        }
    )
    sim = _create_test_owned_simulator(
        InternalAnalyticalBackend(),
        setpoints,
        _load_yaml("feedstocks.yaml"),
        _load_yaml("vapor_pressures.yaml"),
    )
    sim.load_batch("targeted_super_kreep_ore", mass_kg=1000.0)
    sim.start_campaign(CampaignPhase.C7_CA_ALUMINOTHERMIC)
    sim.melt.temperature_C = 1200.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Ca": 0.25},
        source="test pre-existing C7 overhead calcium",
        material_origin="feedstock",
    )
    capture_operations: list[str] = []
    dispatch_and_commit = sim._dispatch_and_commit

    def track_dispatch_and_commit(intent, *, control_inputs):
        capture_operations.append(str(control_inputs.get("operation") or ""))
        return dispatch_and_commit(intent, control_inputs=control_inputs)

    monkeypatch.setattr(sim, "_dispatch_and_commit", track_dispatch_and_commit)
    relevant_accounts = (
        "process.overhead_gas",
        "process.condensation_train",
        "process.wall_deposit",
    )
    balances_before = sim.atom_ledger.mol_by_account()
    relevant_before = {
        account: copy.deepcopy(balances_before.get(account, {}))
        for account in relevant_accounts
    }
    overhead_ca_before = relevant_before["process.overhead_gas"]["Ca"]

    sim._step_c7_ca_aluminothermic()

    balances_after = sim.atom_ledger.mol_by_account()
    relevant_after = {
        account: balances_after.get(account, {}) for account in relevant_accounts
    }
    assert sim._last_c7_refusal_diagnostic["reason_refused"] == (
        "no_active_route_or_pressure_outside_vacuum_envelope"
    )
    assert "ca_capture" not in capture_operations
    assert relevant_after == relevant_before
    assert balances_after["process.overhead_gas"]["Ca"] == overhead_ca_before


@pytest.mark.parametrize("species", ["SiO", "CrO"])
def test_congruent_oxide_evaporation_has_no_melt_redox_source(species) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.05},
        source="test finite headspace O2 holdup",
        material_origin="feedstock",
    )

    exchange = sim._apply_oxygen_reservoir_exchange()
    exchange_direction = exchange.exchange_direction
    exchange_o2_mol = exchange.exchange_o2_mol
    exchange_transition_name = exchange.exchange_transition_name
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_overhead_o2_mol = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    sp_data = sim.vapor_pressures["oxide_vapors"][species]
    rate_kg_hr = 0.01

    credited_condensed_kg = sim._credit_evaporation_transition(
        species,
        rate_kg_hr,
        rate_kg_hr,
        sp_data,
    )

    transition = sim.atom_ledger.transitions[-1]
    o2_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    )
    assert credited_condensed_kg == pytest.approx(0.0)
    assert transition.name == f"evaporate_{species}"
    assert o2_mol > 0.0
    assert sim._evaporative_redox_source_terms_from_transition(transition) == {}
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        before_fO2
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(before_overhead_o2_mol + o2_mol)
    assert sim.melt.oxygen_reservoir.exchange_o2_mol == pytest.approx(
        exchange_o2_mol
    )
    assert sim.melt.oxygen_reservoir.exchange_transition_name == (
        exchange_transition_name
    )
    assert sim.melt.oxygen_reservoir.exchange_direction.split("|")[0] == (
        exchange_direction
    )


def test_evaporative_redox_balance_marks_retained_iron_reduction_negative() -> None:
    sim = _make_sim()
    parent_mol = 1.0e-6
    parent_formula = resolve_species_formula(
        "Fe2O3", sim.species_formula_registry
    )
    feo_formula = resolve_species_formula("FeO", sim.species_formula_registry)
    o2_formula = resolve_species_formula("O2", sim.species_formula_registry)
    transition = LedgerTransition(
        name="evaporate_Fe",
        debits=(MaterialLot(
            "process.cleaned_melt",
            {"Fe2O3": parent_mol * parent_formula.molar_mass_kg_per_mol()},
        ),),
        credits=(
            MaterialLot(
                "process.cleaned_melt",
                {
                    "FeO": 2.0
                    * parent_mol
                    * feo_formula.molar_mass_kg_per_mol()
                },
            ),
            MaterialLot(
                "process.overhead_gas",
                {"O2": 0.5 * parent_mol * o2_formula.molar_mass_kg_per_mol()},
            ),
        ),
    )

    terms = sim._evaporative_redox_source_terms_from_transition(transition)

    assert set(terms) == {"redox_source:evaporative_oxygen_loss"}
    assert terms["redox_source:evaporative_oxygen_loss"] == pytest.approx(
        -0.5 * parent_mol
    )


def test_c2a_congruent_evaporation_keeps_melt_fo2_below_ceiling(
) -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = 2200.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.34
    sim.melt.oxygen_reservoir.reference_T_K = 2200.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()

    previous_fO2_log = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    fO2_ceiling = sim._melt_redox_fO2_upper_bound_log()
    for campaign_hour in range(1, 9):
        sim.melt.campaign_hour = campaign_hour
        for species in ("SiO", "CrO"):
            sp_data = sim.vapor_pressures["oxide_vapors"][species]
            rate_kg_hr = 0.001
            _credited, transition = sim._credit_evaporation_transition(
                species,
                rate_kg_hr,
                rate_kg_hr,
                sp_data,
                return_transition=True,
            )
            assert transition is not None
            assert sim._evaporative_redox_source_terms_from_transition(
                transition
            ) == {}
        for species in ("Na", "K", "Fe", "Mg", "Ca"):
            sp_data = sim.vapor_pressures["metals"][species]
            rate_kg_hr = 0.001
            _credited, transition = sim._credit_evaporation_transition(
                species,
                rate_kg_hr,
                rate_kg_hr,
                sp_data,
                return_transition=True,
            )
            assert transition is not None
            assert sim._evaporative_redox_source_terms_from_transition(
                transition
            ) == {}
        current_fO2_log = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
        assert previous_fO2_log - current_fO2_log <= 1.0
        assert current_fO2_log < fO2_ceiling
        previous_fO2_log = current_fO2_log


@pytest.mark.parametrize("species", ["Na", "K", "Fe", "Mg", "Ca"])
def test_elemental_evaporation_releases_oxide_o2_to_overhead_without_melt_redox(
    species,
) -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_buffer_o2_mol = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    sp_data = sim.vapor_pressures["metals"][species]
    stoich = sim._evaporation_stoich(species, sp_data)
    parent_oxide = stoich["parent_oxide"]
    available_kg = sim.atom_ledger.kg_by_account("process.cleaned_melt").get(
        parent_oxide,
        0.0,
    )
    rate_kg_hr = min(
        0.001,
        0.1 * available_kg / float(stoich["oxide_per_product_kg"]),
    )

    sim._credit_evaporation_transition(species, rate_kg_hr, rate_kg_hr, sp_data)

    transition = sim.atom_ledger.transitions[-1]
    parent_oxide_o2_equiv_mol = _transition_account_o2_equiv_mol(
        sim,
        transition,
        side="debits",
        account="process.cleaned_melt",
        species=parent_oxide,
    )
    overhead_o2_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account="process.overhead_gas",
        species="O2",
    )
    buffer_o2_mol = _transition_account_species_mol(
        sim,
        transition,
        side="credits",
        account="reservoir.fo2_buffer",
        species="O2",
    )
    assert rate_kg_hr > 0.0
    assert transition.name == f"evaporate_{species}"
    assert parent_oxide_o2_equiv_mol > 0.0
    assert overhead_o2_mol == pytest.approx(parent_oxide_o2_equiv_mol)
    assert buffer_o2_mol == pytest.approx(0.0)
    assert sim._evaporative_redox_source_terms_from_transition(transition) == {}
    assert sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get(
        "O2", 0.0
    ) == pytest.approx(before_buffer_o2_mol)
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        before_fO2
    )


def test_isochemical_temperature_ramp_references_fO2_on_kress91_curve() -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0  # The whole isochemical curve lies below this ceiling.
    sim._overhead_headspace_config["enabled"] = False
    reference_T_K = 1425.0 + 273.15
    hot_T_K = 1750.0 + 273.15
    sim.melt.temperature_C = 1750.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = reference_T_K
    sim._sync_oxygen_reservoir_mirror()

    reservoir = sim._apply_oxygen_reservoir_exchange()

    # 2026-07-11 0.5.10 E-MOVE: nonlinear Kress91 temperature re-reference
    # lowers the hot-ramp fO2 pin relative to the old linearized expression.
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(
        -6.716671946488643,
        abs=1.0e-6,
    )
    assert reservoir.reference_T_K == pytest.approx(hot_T_K)


def test_isochemical_temperature_cooling_reverses_fO2_reference_shift() -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0
    sim._overhead_headspace_config["enabled"] = False
    reference_T_K = 1425.0 + 273.15
    hot_T_K = 1750.0 + 273.15
    sim.melt.temperature_C = 1750.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = reference_T_K
    sim._sync_oxygen_reservoir_mirror()

    sim._apply_oxygen_reservoir_exchange()
    sim.melt.temperature_C = 1425.0
    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(-9.0, abs=1.0e-6)
    assert reservoir.reference_T_K == pytest.approx(reference_T_K)


def test_load_seed_references_on_first_liquid_tick_not_low_temperature() -> None:
    sim = _make_sim()
    sim._overhead_headspace_config["enabled"] = False
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim._sync_oxygen_reservoir_mirror()

    sim.melt.temperature_C = 1200.0
    low = sim._apply_oxygen_reservoir_exchange()
    assert low.melt_intrinsic_fO2_log == pytest.approx(-9.0)
    assert low.reference_T_K is None

    sim.melt.temperature_C = 1425.0
    liquid = sim._apply_oxygen_reservoir_exchange()
    assert liquid.melt_intrinsic_fO2_log == pytest.approx(-9.0)
    assert liquid.reference_T_K == pytest.approx(1425.0 + 273.15)


def test_selectivity_map_temperature_sweep_rides_kress91_curve(monkeypatch) -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0  # Match the requested sweep's pressure below.
    sim._overhead_headspace_config["enabled"] = False
    original_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    captured_fO2: list[float] = []

    def fake_get_equilibrium():
        captured_fO2.append(sim._current_melt_redox_fO2_log())
        return SimpleNamespace(vapor_pressures_Pa={"Na": 1.0})

    def fake_calculate_evaporation(_equilibrium):
        return SimpleNamespace(species_kg_hr={"Na": 1.0})

    args = SimpleNamespace(
        additive=None,
        feedstock="lunar_mare_low_ti",
        mass_kg=1000.0,
        p_o2_mbar=0.0,
        p_total_mbar=10.0,
        species=["Na"],
        start_C=1425.0,
        stop_C=1725.0,
        step_C=150.0,
    )
    monkeypatch.setattr(selectivity_map, "_build_sim", lambda _args: sim)
    monkeypatch.setattr(sim, "_get_equilibrium", fake_get_equilibrium)
    monkeypatch.setattr(sim, "_calculate_evaporation", fake_calculate_evaporation)

    rows = selectivity_map._rows(args)

    assert rows
    assert captured_fO2 == sorted(captured_fO2)
    assert len(set(captured_fO2)) == len(captured_fO2)
    assert sim.melt.oxygen_reservoir.reference_T_K is None
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log == pytest.approx(
        original_fO2,
    )


def test_native_fe_split_sees_temperature_honest_unreduced_melt() -> None:
    sim = _make_sim()
    sim.melt.p_total_mbar = 10.0
    sim.melt.temperature_C = 1750.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -9.0
    sim.melt.oxygen_reservoir.reference_T_K = 1425.0 + 273.15
    sim._sync_oxygen_reservoir_mirror()

    split = sim._apply_native_fe_saturation_split()
    native_fe_kg = sim.atom_ledger.kg_by_account(
        "terminal.drain_tap_material"
    ).get("Fe", 0.0)

    assert split["native_fe_frac"] <= 1.0e-12
    assert native_fe_kg == pytest.approx(0.0, abs=1.0e-12)


def test_exchange_target_cannot_exceed_controlled_total_pressure() -> None:
    sim = _make_sim()
    _seed_o2_bubbler_redox_state(sim, fO2_log=-10.0)
    sim.melt.p_total_mbar = 0.2
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"O2": 10000.0},
        source="test transient oxygen holdup before bleed", material_origin="feedstock",
    )

    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.melt_intrinsic_fO2_log <= math.log10(2e-4)
    transition = sim.atom_ledger.transitions[-1]
    assert transition.name == "oxygen_reservoir_exchange"
    assert transition.debit_atom_moles(sim.species_formula_registry)["O"] == (
        transition.credit_atom_moles(sim.species_formula_registry)["O"]
    )


@pytest.mark.parametrize(
    ("buffer_o2_mol", "expected_unbacked_o2_mol", "expected_fO2_log"),
    [
        (0.0, 0.0015952259282159419, -1.0),
        (1.0e-6, 0.001594225928215942, -1.0000000153832351),
    ],
)
def test_melt_to_headspace_exchange_reports_unbacked_buffer_oxygen(
    buffer_o2_mol: float,
    expected_unbacked_o2_mol: float,
    expected_fO2_log: float,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    initial_buffer_o2 = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    if initial_buffer_o2 > 0.0:
        sim._dispatch_and_commit(
            ChemistryIntent.OXYGEN_RESERVOIR_EXCHANGE,
            control_inputs={"dn_to_headspace_mol": initial_buffer_o2},
        )
    if buffer_o2_mol > 0.0:
        sim.atom_ledger.load_external_mol(
            "reservoir.fo2_buffer",
            {"O2": buffer_o2_mol},
            source="test partial O2 buffer for exchange clamp",
            material_origin="feedstock",
        )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -1.0
    sim.melt.oxygen_reservoir.reference_T_K = 1873.15
    sim._sync_oxygen_reservoir_mirror()
    before_overhead_o2 = sim.atom_ledger.mol_by_account(
        "process.overhead_gas"
    ).get("O2", 0.0)
    before_buffer_o2 = sim.atom_ledger.mol_by_account(
        "reservoir.fo2_buffer"
    ).get("O2", 0.0)
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_transition_count = len(sim.atom_ledger.transitions)
    before_o_atoms = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )

    reservoir = sim._apply_oxygen_reservoir_exchange()

    after_o_atoms = math.fsum(
        sim.atom_ledger.atom_moles_by_account(account).get("O", 0.0)
        for account in sim.atom_ledger.mol_by_account()
    )
    assert reservoir.exchange_direction == "melt_to_headspace"
    assert reservoir.exchange_clamped is True
    assert reservoir.exchange_o2_mol == pytest.approx(buffer_o2_mol)
    assert reservoir.exchange_unbacked_o2_mol == pytest.approx(
        expected_unbacked_o2_mol,
        rel=0.0,
        abs=1.0e-18,
    )
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    ) == pytest.approx(before_overhead_o2 + buffer_o2_mol)
    assert sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get(
        "O2", 0.0
    ) == pytest.approx(before_buffer_o2 - buffer_o2_mol)
    assert sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get(
        "O2", 0.0
    ) >= -OXYGEN_RESERVOIR_NOOP_MOL
    if buffer_o2_mol == 0.0:
        assert reservoir.melt_intrinsic_fO2_log == pytest.approx(before_fO2)
        assert len(sim.atom_ledger.transitions) == before_transition_count
    else:
        assert len(sim.atom_ledger.transitions) == before_transition_count + 1
    # Resolver-measured receipt: the 1e-6 mol buffer case was run through
    # sim._apply_oxygen_reservoir_exchange() on the r3 candidate; its returned
    # state had log10(fO2) = -1.0000000153832351. This pins the resolver result
    # without restating the production capacity/conversion formula.
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(
        expected_fO2_log,
        rel=0.0,
        abs=1.0e-15,
    )
    assert after_o_atoms == pytest.approx(
        before_o_atoms,
        rel=0.0,
        abs=2 * math.ulp(before_o_atoms),
    )

    snapshot = sim._make_snapshot()
    summary = build_per_hour_summary(
        sim,
        snapshot,
        include_fe_redox_split=False,
    )
    tick_payload = _tick_payload(
        sim=sim,
        snapshot=snapshot,
        backend_message="",
        backend_status="internal-analytical",
        backend_authoritative=False,
    )
    for output in (summary, tick_payload):
        serialized = json.loads(json.dumps(output, allow_nan=False))
        exchange = serialized["oxygen_reservoir"]
        assert exchange["exchange_o2_mol"] == pytest.approx(buffer_o2_mol)
        assert exchange["exchange_unbacked_o2_mol"] == pytest.approx(
            expected_unbacked_o2_mol,
            rel=0.0,
            abs=1.0e-18,
        )
        assert exchange["exchange_direction"] == "melt_to_headspace"
        assert exchange["exchange_clamped"] is True


def test_headspace_exchange_cannot_instantly_erase_reductant_dose() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -8.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    sim._apply_oxygen_reservoir_redox_source_terms(
        {"test_reductant_sink": -1.0},
        exchange_direction="redox_source:test_reductant_sink",
    )
    reduced_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.05},
        source="test finite headspace O2 holdup",
        material_origin="feedstock",
    )

    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.exchange_direction == "headspace_to_melt"
    assert reservoir.exchange_clamped is True
    assert reservoir.melt_intrinsic_fO2_log > reduced_fO2
    assert reservoir.melt_intrinsic_fO2_log < before_fO2


def test_managed_o2_floor_holds_fo2_without_real_o2_inventory() -> None:
    """Managed CONTROLLED_O2 floor must not advance fO2 without ledger O2.

    Before R1 the path labelled managed_headspace_to_melt moved
    melt_intrinsic_fO2_log while booking dn_ledger=0 (invented oxidizing
    potential). After R1 fO2 is held; direction + exchange_unbacked_o2_mol
    still surface the refused managed claim.
    """
    from simulator.accounting.ledger import _signed_atom_moles_from_species_mol

    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    )
    before_kg = sum(sim.atom_ledger.total_kg_by_account().values())
    before_o_atoms = sum(
        float(
            _signed_atom_moles_from_species_mol(
                sim.atom_ledger.mol_by_account(acct),
                sim.atom_ledger.registry,
            ).get("O", 0.0)
        )
        for acct in sim.atom_ledger.total_kg_by_account()
    )

    reservoir = sim._apply_oxygen_reservoir_exchange()

    after_kg = sum(sim.atom_ledger.total_kg_by_account().values())
    after_o_atoms = sum(
        float(
            _signed_atom_moles_from_species_mol(
                sim.atom_ledger.mol_by_account(acct),
                sim.atom_ledger.registry,
            ).get("O", 0.0)
        )
        for acct in sim.atom_ledger.total_kg_by_account()
    )
    assert before_o2 == pytest.approx(0.0)
    assert reservoir.exchange_direction == "managed_headspace_to_melt"
    # Hold fO2: no ledger-backed O2 to absorb.
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(before_fO2)
    assert reservoir.exchange_o2_mol == pytest.approx(0.0)
    assert reservoir.exchange_unbacked_o2_mol < -OXYGEN_RESERVOIR_NOOP_MOL
    after_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    )
    assert after_o2 == pytest.approx(before_o2)
    assert after_kg == pytest.approx(before_kg, abs=1e-15)
    assert after_o_atoms == pytest.approx(before_o_atoms, abs=1e-12)


def test_managed_o2_floor_mutation_proof_unbacked_dn_would_move_fo2() -> None:
    """Mutation proof: advancing fO2 with dn_desired (not dn_ledger) fails.

    Reconstructs the pre-R1 algebra on the same capacities and shows that
    feeding dn_to_headspace into Δln fO2 would raise melt fO2 while the
    live path (ledger-backed) holds it.
    """
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    reservoir = sim._apply_oxygen_reservoir_exchange()
    C_m = reservoir.melt_redox_capacity_mol_per_ln_fO2
    unbacked = reservoir.exchange_unbacked_o2_mol
    assert unbacked < -OXYGEN_RESERVOIR_NOOP_MOL
    assert C_m > OXYGEN_RESERVOIR_NOOP_MOL
    # Counterfactual pre-R1 update: x_m_after = x_m - dn_desired/C_m with
    # dn_desired = dn_ledger + unbacked = unbacked (ledger was 0).
    mutant_fO2 = before_fO2 - (unbacked / C_m) / math.log(10.0)
    assert mutant_fO2 > before_fO2 + 1e-8
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(before_fO2)


def test_headspace_to_melt_clamp_advances_fo2_only_with_ledger_o2() -> None:
    """Partial real O2 + large managed claim: fO2 follows dn_ledger only."""
    from simulator.accounting.ledger import _signed_atom_moles_from_species_mol

    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 1.0e-6},
        source="test tiny headspace O2 for clamp split",
        material_origin="feedstock",
    )
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_kg = sum(sim.atom_ledger.total_kg_by_account().values())
    before_o_atoms = sum(
        float(
            _signed_atom_moles_from_species_mol(
                sim.atom_ledger.mol_by_account(acct),
                sim.atom_ledger.registry,
            ).get("O", 0.0)
        )
        for acct in sim.atom_ledger.total_kg_by_account()
    )
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]

    reservoir = sim._apply_oxygen_reservoir_exchange()

    after_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0
    )
    after_kg = sum(sim.atom_ledger.total_kg_by_account().values())
    after_o_atoms = sum(
        float(
            _signed_atom_moles_from_species_mol(
                sim.atom_ledger.mol_by_account(acct),
                sim.atom_ledger.registry,
            ).get("O", 0.0)
        )
        for acct in sim.atom_ledger.total_kg_by_account()
    )
    assert reservoir.exchange_clamped is True
    assert reservoir.exchange_direction == "headspace_to_melt"
    assert reservoir.exchange_o2_mol < -OXYGEN_RESERVOIR_NOOP_MOL
    assert reservoir.exchange_unbacked_o2_mol < -OXYGEN_RESERVOIR_NOOP_MOL
    # Ledger mass moves with absorbed O2; total kg conserved via melt credit.
    assert after_o2 < before_o2
    assert after_kg == pytest.approx(before_kg, abs=1e-12)
    assert after_o_atoms == pytest.approx(before_o_atoms, abs=1e-9)
    C_m = reservoir.melt_redox_capacity_mol_per_ln_fO2
    expected_fO2 = before_fO2 - (
        reservoir.exchange_o2_mol / C_m
    ) / math.log(10.0)
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(expected_fO2)
    # Mutation proof: applying unbacked remainder as well would overshoot.
    mutant = expected_fO2 - (
        reservoir.exchange_unbacked_o2_mol / C_m
    ) / math.log(10.0)
    assert mutant > reservoir.melt_intrinsic_fO2_log + 1e-8


def test_fe_redox_respeciation_closes_scalar_ledger_divergence_with_real_o2() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 10_000.0},
        source="test explicit headspace oxygen for Fe redox re-speciation",
        material_origin="feedstock",
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim._sync_oxygen_reservoir_mirror()

    before = sim._ledger_ferric_fraction_diagnostic()
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]

    diagnostic = sim._apply_fe_redox_respeciation()

    after = sim._ledger_ferric_fraction_diagnostic()
    after_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    assert before["status"] == "warning"
    assert diagnostic["status"] == "ok"
    assert diagnostic["direction"] == "oxidizing"
    assert diagnostic["respeciation_status"] == "ok"
    assert after["status"] == "ok"
    assert after["delta_abs"] <= FERRIC_DIVERGENCE_WARNING_THRESHOLD
    assert melt_mol.get("Fe2O3", 0.0) > 0.0
    assert after_o2 < before_o2


def test_fe_redox_respeciation_refuses_managed_floor_without_phantom_o2() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 1.5
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()

    sim._apply_oxygen_reservoir_exchange()
    diagnostic = sim._apply_fe_redox_respeciation()

    assert diagnostic["status"] == "refused"
    assert diagnostic["reason"] == "fe_redox_respeciation_o2_unavailable"
    assert sim.atom_ledger.mol_by_account("process.cleaned_melt").get(
        "Fe2O3",
        0.0,
    ) == pytest.approx(0.0)
    assert sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    ) == pytest.approx(0.0)
    assert diagnostic["ferric_divergence_after"]["delta_abs"] >= 0.0
    assert diagnostic["ferric_divergence_after"]["attribution"] == (
        "managed_floor_unbacked"
    )


def test_fe_redox_respeciation_uses_evaporative_internal_o_without_overhead_draw() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim._sync_oxygen_reservoir_mirror()
    sim._fe_redox_internal_o2_capacity_mol_this_hr = 10_000.0
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 10_000.0},
        source="test evaporative internal O carrier",
        material_origin="reagent",
    )
    sim._redox_source_terms_this_hr = {
        "redox_source:evaporative_metal_loss": 10_000.0,
    }
    sim._redox_source_applied_terms_this_hr = {
        "redox_source:evaporative_metal_loss": 10_000.0,
    }
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    )
    before_buffer_o2 = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer").get(
        "O2",
        0.0,
    )

    diagnostic = sim._apply_fe_redox_respeciation(
        oxygen_source=FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
    )

    melt_mol = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    buffer_mol = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer")
    after_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2",
        0.0,
    )
    assert diagnostic["status"] == "ok"
    assert diagnostic["direction"] == "oxidizing"
    assert diagnostic["oxygen_source"] == "evaporative_metal_loss_internal"
    assert diagnostic["respeciation_status"] == "ok"
    assert melt_mol.get("Fe2O3", 0.0) > 0.0
    assert buffer_mol.get("O2", 0.0) < before_buffer_o2
    assert after_o2 == pytest.approx(before_o2)
    breakdown = sim._redox_source_breakdown_diagnostic()
    attempts = breakdown["fe_redox_respeciation_attempts"]
    assert attempts[-1]["oxygen_source"] == (
        "evaporative_metal_loss_internal"
    )
    assert attempts[-1]["status"] == "ok"
    assert attempts[-1]["direction"] == "oxidizing"


def test_fe_redox_respeciation_skips_below_liquid_calibration_band() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 265.0
    sim.melt.p_total_mbar = 10.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim._sync_oxygen_reservoir_mirror()
    sim._fe_redox_internal_o2_capacity_mol_this_hr = 1_000.0
    sim.atom_ledger.load_external_mol(
        "reservoir.fo2_buffer",
        {"O2": 1_000.0},
        source="test sub-liquid internal O carrier",
        material_origin="reagent",
    )
    before_melt = dict(sim.atom_ledger.mol_by_account("process.cleaned_melt"))
    before_buffer_o2 = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer")[
        "O2"
    ]

    diagnostic = sim._apply_fe_redox_respeciation(
        oxygen_source=FE_REDOX_OXYGEN_SOURCE_EVAPORATIVE_METAL_LOSS,
    )

    after_melt = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    after_buffer_o2 = sim.atom_ledger.mol_by_account("reservoir.fo2_buffer")[
        "O2"
    ]
    assert diagnostic["respeciation_status"] == "skipped_solid"
    assert diagnostic["reason"] == "fe_redox_respeciation_not_liquid"
    assert after_melt.get("Fe2O3", 0.0) == pytest.approx(
        before_melt.get("Fe2O3", 0.0),
    )
    assert after_buffer_o2 == pytest.approx(before_buffer_o2)


def test_c6_hour_below_its_liquidus_refuses_respeciation() -> None:
    """A C6 hold below the supplied liquidus is a typed not_liquid refusal.

    The integrated lunar acceptance is not repinned here. This hour is
    the C6 hold at 1400 C against a curve whose liquidus is 1494 C, so
    the melt is below the liquidus and the ledger does not move.
    """

    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C6)
    sim.melt.temperature_C = 1400.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 10_000.0},
        source="test C6 below-liquidus oxygen",
        material_origin="reagent",
    )
    before_melt = dict(sim.atom_ledger.mol_by_account("process.cleaned_melt"))
    before_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0,
    )

    diagnostic = sim._apply_fe_redox_respeciation(
        gate_authority={
            "source": "fold24_c6_below_liquidus",
            "solidus_T_C": 1100.0,
            "liquidus_T_C": 1494.0,
        },
    )

    after_melt = sim.atom_ledger.mol_by_account("process.cleaned_melt")
    after_o2 = sim.atom_ledger.mol_by_account("process.overhead_gas").get(
        "O2", 0.0,
    )
    assert sim.melt.campaign == CampaignPhase.C6
    assert sim.melt.temperature_C == pytest.approx(1400.0)
    assert diagnostic["respeciation_status"] == "skipped_solid"
    assert diagnostic["reason"] == "fe_redox_respeciation_not_liquid"
    assert after_melt.get("Fe2O3", 0.0) == pytest.approx(
        before_melt.get("Fe2O3", 0.0),
    )
    assert after_o2 == pytest.approx(before_o2)


def test_full_c2a_step_reports_closed_ferric_divergence_after_respeciation() -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C2A)
    sim.melt.temperature_C = 1600.0
    sim.melt.target_temperature_C = 1600.0
    sim.melt.p_total_mbar = 10.0
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 10_000.0},
        source="test explicit headspace oxygen for full-step Fe redox re-speciation",
        material_origin="feedstock",
    )
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -3.0
    sim._sync_oxygen_reservoir_mirror()
    # Start with a funded liquid split consistent with the scalar. Passive
    # exchange funds only its differential step, not an arbitrary initial
    # all-ferrous-to-Kress inventory correction from overhead a second time.
    assert sim._apply_fe_redox_respeciation()["status"] == "ok"

    snapshot = sim.step()
    summary = build_per_hour_summary(sim, snapshot)

    divergence = snapshot.oxygen_reservoir["ferric_divergence"]
    assert divergence["status"] == "ok"
    assert divergence["delta_abs"] <= FERRIC_DIVERGENCE_WARNING_THRESHOLD
    assert snapshot.composition_wt_pct["Fe2O3"] > 0.0
    assert summary["fe_redox_split"]["ferric_frac"] == pytest.approx(
        divergence["ledger_ferric_fraction"],
        abs=FERRIC_DIVERGENCE_WARNING_THRESHOLD,
    )


def test_pn2_sweep_without_o2_does_not_phantom_oxidize_melt() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.pO2_mbar = 1.5
    sim.melt.p_total_mbar = 10.0
    sim._overhead_headspace_config["enabled"] = True
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log

    reservoir = sim._apply_oxygen_reservoir_exchange()

    assert reservoir.exchange_direction == "none:headspace_o2_clamped"
    assert reservoir.melt_intrinsic_fO2_log == pytest.approx(before_fO2)


def test_pn2_sweep_transport_is_surface_partial_not_bleed_residual() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1450.0
    sim.melt.atmosphere = Atmosphere.PN2_SWEEP
    sim.melt.pO2_mbar = 1.0e-6
    sim.melt.p_total_mbar = 10.0
    sim._overhead_headspace_config["enabled"] = True
    sim._overhead_headspace_config["conductance_kg_s"] = 1.0e-7
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.001, "N2": 0.099},
        source="test PN2 predictor/bleed parity holdup",
        material_origin="feedstock",
    )
    # Premise: the argument is surface pO2 in bar, the value production
    # passes from _surface_backpressure_pO2_bar(). This fixture never
    # closes a surface balance, so that partial is 0. The sweep setpoint
    # is 1e-6 mbar. The lunar feedstock has no body, so the oxygen
    # numerical floor is the historical 1e-9 bar. Pure N2 cover adds no
    # O2 and no CO2, so equilibration returns its input.
    # Algebra: sweep_bar = (1e-6 mbar)/1000 floats just under 1e-9, and
    # p = max(equilibrated(max(sweep_bar, 0)), 1e-9) = 1e-9 bar.
    # Units: bar. Limit: a moon body floor of 1.3e-12 would leave the
    # sweep division, which is still not the bleed residual.
    assert not sim.melt.body
    assert sim._overhead_headspace_config.get("temperature_offset_K") is None
    assert (
        sim._overhead_headspace_config.get("temperature_model") or "melt"
    ) == "melt"
    surface_pO2_bar = sim._surface_backpressure_pO2_bar()
    predicted_pO2 = sim._pn2_sweep_transport_pO2_bar(surface_pO2_bar)
    assert surface_pO2_bar == 0.0
    assert predicted_pO2 == 1.0e-9

    # The ledger residual is a different pressure. runtime_enforcement is
    # false, so the cold train is NoColdTrain and the debit is the
    # conductance bleed. Unset PN2 downstream pressure is 0 bar, and
    # (1 - P2/P1)*(1 + P2/P1) = 1 while P1 > 0. dt_hr is 1.
    # Algebra: bleed_kg = 1e-7 kg/s * 3600 s = 3.6e-4 kg, which is below
    # the holdup, so the split stays proportional.
    #   bleed_mol = bleed_kg / (total_kg / total_mol)
    #   n_O2_bled = n_O2 * bleed_mol / total_mol
    #   n_residual = n_O2 - n_O2_bled
    #   p_bar = n_residual * R * T / (V * 1e5)
    # M_O2 is the production oxygen mass. M_N2 = 2 * 14.007 g/mol.
    # T = 1450 + 273.15 K. V is the equipment headspace, read as an
    # input. Units: mol, then bar.
    assert sim._overhead_headspace_config.get("downstream_pressure_bar") is None
    assert sim._headspace_downstream_pressure_bar() == 0.0
    assert sim._overhead_headspace_config.get("volume_m3") is None
    volume_m3 = sim._headspace_volume_m3()
    temperature_K = 1450.0 + CELSIUS_TO_KELVIN_OFFSET
    n_o2 = 0.001
    n_n2 = 0.099
    total_mol = n_o2 + n_n2
    molar_mass_n2 = 2.0 * ATOMIC_WEIGHTS_G_PER_MOL["N"] / 1000.0
    total_kg = n_o2 * OXYGEN_MOLAR_MASS_KG_PER_MOL + n_n2 * molar_mass_n2
    bleed_kg = 1.0e-7 * 3600.0
    assert 0.0 < bleed_kg < total_kg
    holdup_pressure_bar = (
        total_mol * GAS_CONSTANT * temperature_K / (volume_m3 * PA_PER_BAR)
    )
    assert holdup_pressure_bar > 0.0
    bleed_mol = bleed_kg / (total_kg / total_mol)
    n_o2_bled = n_o2 * bleed_mol / total_mol
    n_o2_residual = n_o2 - n_o2_bled
    expected_residual_bar = (
        n_o2_residual
        * GAS_CONSTANT
        * temperature_K
        / (volume_m3 * PA_PER_BAR)
    )

    bleed = sim._dispatch_overhead_bleed()
    residual_o2_mol = sim.atom_ledger.mol_by_account("process.overhead_gas")["O2"]
    residual_bar = sim._headspace_ledger_pO2_bar_from_o2_mol(residual_o2_mol)

    assert bleed.diagnostic["bled_o2_mol"] == pytest.approx(n_o2_bled)
    assert residual_o2_mol == pytest.approx(n_o2_residual)
    assert residual_bar == pytest.approx(expected_residual_bar)
    assert predicted_pO2 != pytest.approx(expected_residual_bar)


def test_update_temperature_refuses_nonfinite_transport_saturation() -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 25.0
    sim.overhead.transport_saturation_pct = math.nan

    with pytest.raises(ValueError, match="transport_saturation_pct"):
        sim._update_temperature()

    assert sim.melt.temperature_C == pytest.approx(25.0)


def test_c2a_staged_po2_hold_uses_managed_exchange_not_direct_refresh(
    monkeypatch,
) -> None:
    sim = _make_sim()
    stage = sim.campaign_mgr.campaigns["C2A_staged"]["stages"][0]
    stage.update({
        "gas_cover_mode": "po2_hold",
        "pO2_mbar": 1.5,
        "p_total_mbar": 1.5,
    })
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim.melt.temperature_C = 1600.0
    sim.melt.target_temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()

    refresh = sim._refresh_oxygen_reservoir_without_exchange
    settle = sim._settle_outflow_oxygen
    readings = []

    def record_refresh(**kwargs):
        readings.append(sim._current_melt_redox_fO2_log())
        reservoir = refresh(**kwargs)
        readings.append(reservoir.melt_intrinsic_fO2_log)
        return reservoir

    def record_settlement(same_hour_inlet_o2_mol):
        readings.append(sim._current_melt_redox_fO2_log())
        settle(same_hour_inlet_o2_mol)
        readings.append(sim._current_melt_redox_fO2_log())

    monkeypatch.setattr(sim, "_refresh_oxygen_reservoir_without_exchange", record_refresh)
    monkeypatch.setattr(sim, "_settle_outflow_oxygen", record_settlement)
    snapshot = sim.step()

    # The seed has no prior liquid reference. The first reference assigns
    # temperature only. Stage pressure drives exchange through booked O2.
    opening, refreshed, before, after = readings
    assert opening == refreshed == before == -10.0
    uptake = sim._fe_redox_respeciation_diagnostics_this_hr[-1]["melt_o2_uptake_mol"]
    capacity = sim.melt.oxygen_reservoir.melt_redox_capacity_mol_per_ln_fO2
    delta = uptake / (capacity * math.log(10.0)) if uptake else 0.0
    assert after == pytest.approx(before + delta)
    assert sim._current_melt_redox_fO2_log() == after
    assert snapshot.c2a_staged_gas["gas_cover_mode"] == "po2_hold"
    assert snapshot.c2a_staged_gas["atmosphere"] == "CONTROLLED_O2"
    assert snapshot.oxygen_reservoir["headspace_control_floor_pO2_bar"] == (
        pytest.approx(0.0015)
    )
    assert snapshot.oxygen_reservoir["exchange_o2_mol"] == -uptake


def test_live_paths_do_not_call_intrinsic_heuristic(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from simulator.engine_binding_admission import (
        BindingIdentity,
        write_gate_curve_memo_record,
    )
    from tests.binding_admission_fixtures import (
        install_synthetic_binding_receipt,
        register_synthetic_gate_curve_producer,
    )

    install_synthetic_binding_receipt(
        tmp_path,
        monkeypatch,
        bind_direct_backend=True,
        identity_override=BindingIdentity(
            "magemin", "ig", "magemin-ig-r1", "subprocess"
        ),
        provenance_override={
            "binding_provenance_verifiable": True,
            "runtime_version": {
                "tag": "value",
                "value": "MAGEMin fixture runtime",
                "reason": None,
            },
            "runtime_artifacts": {
                "magemin_selected_binary": {"sha256": "a" * 64},
            },
        },
    )
    sim = _make_sim()
    register_synthetic_gate_curve_producer(sim)
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.temperature_C = 1150.0
    sim.melt.p_total_mbar = 1.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -6.5
    sim._sync_oxygen_reservoir_mirror()
    pressure_bar = sim.melt.p_total_mbar / 1000.0
    curve_source = "test:fallback:cached_curve"
    curve = {
        "source": curve_source,
        "solidus_T_C": 1000.0,
        "liquidus_T_C": 1300.0,
    }
    key = sim._freeze_gate_cache_key(
        pressure_bar=pressure_bar,
        fO2_log=-6.5,
    )
    seen_sulfsat_fO2: list[float] = []

    def fail_heuristic(*_args, **_kwargs):
        raise AssertionError("live path called intrinsic fO2 heuristic")

    def fake_sulfsat(**kwargs):
        seen_sulfsat_fO2.append(float(kwargs["fO2_log"]))
        return SimpleNamespace(calibration_status="in_range", warnings=())

    monkeypatch.setattr(sim, "_compute_intrinsic_melt_fO2", fail_heuristic)
    monkeypatch.setattr(sim, "_stage0_sulfur_input_ppm", lambda: 100.0)
    monkeypatch.setattr(sim._sulfsat_gate, "compute_sulfur_saturation", fake_sulfsat)
    seeded = write_gate_curve_memo_record(
        sim,
        curve,
        provider_outcome="produced",
    )
    seeded["law_disclosures"] = []
    sim._freeze_gate_liquid_fraction_cache = {
        "key": key,
        **seeded,
    }

    assert sim._freeze_gate_curve()["source"] == curve_source
    assert sim._internal_analytical_equilibrium().fO2_log == pytest.approx(-6.5)
    sim._attach_post_equilibrium_sulfsat(SimpleNamespace(warnings=[]))

    assert seen_sulfsat_fO2 == pytest.approx([-6.5])
    assert sim.melt.fO2_log == pytest.approx(-6.5)
    assert sim.melt.melt_fO2_log == pytest.approx(-6.5)


def test_cleanup_leaves_injected_gate_fallback_backend_alone() -> None:
    from tests.binding_admission_fixtures import register_synthetic_gate_curve_producer

    sim = _make_sim()
    register_synthetic_gate_curve_producer(sim)
    provider = sim._chem_registry.fallback_for(
        ChemistryIntent.GATE_LIQUID_FRACTION
    )
    backend = provider._backend

    close_test_owned_magemin_backend(sim)

    assert provider._backend is backend


def test_step_does_not_reseed_live_fO2_from_heuristic() -> None:
    sim = _make_sim()
    sim.start_campaign(CampaignPhase.C0)
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.5
    sim._sync_oxygen_reservoir_mirror()
    heuristic = sim._compute_intrinsic_melt_fO2()

    sim.step()

    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log < heuristic - 1.0


def test_native_fe_split_updates_fO2_to_saturation_boundary() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1600.0
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim._sync_oxygen_reservoir_mirror()
    before_fO2 = sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log
    before_native = sim._compute_fe_redox_split_diagnostic()["native_fe_frac"]

    sim._apply_native_fe_saturation_split()

    after = sim._compute_fe_redox_split_diagnostic()
    assert before_native > 0.0
    assert (
        "redox_source:native_fe_saturation_split"
        in sim.melt.oxygen_reservoir.exchange_direction.split("|")
    )
    assert sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log > before_fO2
    assert after["native_fe_frac"] <= 2.0e-12


def test_native_fe_partition_vacuum_exceeds_pn2_and_small_pool_vaporizes() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1700.0
    sim.melt.p_total_mbar = 0.0
    sim.overhead.pressure_mbar = 0.0
    sim.overhead.composition = {"Fe": 0.0}

    vacuum_small = sim._native_fe_partition_diagnostic(0.5)
    vacuum_pool = sim._native_fe_partition_diagnostic(100.0)
    assert vacuum_small["P_reference_Antoine_Pa"].hex() == (
        "0x1.76017513f6704p+5"
    )

    sim.melt.p_total_mbar = 10.0
    sim.overhead.pressure_mbar = 10.0
    sim.overhead.composition = {"N2": 10.0, "Fe": 0.0}
    sim.melt.background_gas_species = "N2"
    pn2_pool = sim._native_fe_partition_diagnostic(100.0)

    assert vacuum_small["native_fe_vapor_mol"] == pytest.approx(0.5)
    assert vacuum_small["native_fe_tap_mol"] == pytest.approx(0.0)
    assert vacuum_pool["native_fe_vapor_escape_fraction_of_pool"] > pn2_pool[
        "native_fe_vapor_escape_fraction_of_pool"
    ]


def test_pn2_native_fe_partition_e2e_drains_tap_and_reports_stage3_fe_wt() -> None:
    sim = _make_sim()
    # This contamination probe explicitly exposes the otherwise isolated cartridge.
    sim.campaign_mgr.overrides["C2A_staged"] = {
        "hold_temp_C": 1700.0, "stage3_route": "through"}
    sim.start_campaign(CampaignPhase.C2A_STAGED)
    sim.melt.temperature_C = 1650.0
    sim.melt.campaign_hour = 7
    sim.melt.oxygen_reservoir.melt_intrinsic_fO2_log = -10.0
    sim.melt.oxygen_reservoir.reference_T_K = sim.melt.temperature_C + 273.15
    sim._sync_oxygen_reservoir_mirror()

    snapshot = sim.step()
    summary = build_per_hour_summary(sim, snapshot, include_fe_redox_split=True)
    partition = snapshot.fe_redox_split["native_fe_partition"]
    tap_mol = sim.atom_ledger.mol_by_account("terminal.drain_tap_material")

    assert snapshot.campaign == CampaignPhase.C2A_STAGED
    assert 1650.0 <= snapshot.temperature_C <= 1700.0
    assert summary["P_total_bar"] == pytest.approx(0.01)
    assert snapshot.overhead.composition["N2"] == pytest.approx(10.0)
    assert partition["native_fe_pool_mol"] > 0.0
    assert partition["native_fe_tap_mol"] > partition["native_fe_vapor_mol"]
    # At 1973.15 K the native pool sees 1000 Pa N2 and zero bulk Fe.
    # Kn = 3.54e-4 selects the full gas film. J = (46.7507 - 0) Pa /
    # (67930.5 + 271620.2) m/s = 1.37684e-4 kg/(m² s). Over 0.2 m²
    # for 3600 s this gives 1.77514 mol Fe (55.845 g/mol), divided by
    # 1842.72 mol in the pool. The ratio to the pin is 0.48773. Halving
    # pipe pressure would still need a factor 0.97547, but neither outlet
    # mean pressure nor entrance conductance enters this upstream flux.
    # Keep the pin pending reconciliation of the old state.
    assert partition["native_fe_vapor_escape_fraction_of_pool"] == pytest.approx(
        0.0019750990648993625,
        rel=0.0,
        abs=1.0e-15,
    )
    assert partition["overhead_pressure_pa"] == pytest.approx(1000.0)
    assert partition["carrier_gas"] == "N2"
    assert tap_mol["Fe"] == pytest.approx(partition["native_fe_tap_mol"])
    assert sim.train.stages[1].collected_kg.get("Fe", 0.0) > 0.0
    assert snapshot.evap_flux.species_kg_hr["SiO"] > 1.0e-7
    assert "stage_3_fe_wt_pct" not in partition
    stage_3_capture = summary["stage_3_capture"]
    assert stage_3_capture["Fe_kg"] > 0.0
    assert stage_3_capture["total_kg"] >= stage_3_capture["Fe_kg"]
    assert stage_3_capture["Fe_wt_pct"] == pytest.approx(
        100.0 * stage_3_capture["Fe_kg"] / stage_3_capture["total_kg"]
    )
    assert abs(snapshot.mass_balance_error_pct) <= 5e-12


def test_native_fe_partition_uses_upstream_headspace_not_downstream_residual() -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1700.0
    sim.melt.p_total_mbar = 10.0
    sim._melt_headspace_composition_mbar = {"Fe": 4.0}
    sim.overhead.composition = {"Fe": 0.001}

    diagnostic = sim._native_fe_partition_diagnostic(1.0)

    assert diagnostic["P_bulk_Pa"] == pytest.approx(400.0)

    sim._melt_headspace_composition_mbar = {"O2": 10.0}
    diagnostic = sim._native_fe_partition_diagnostic(1.0)
    assert diagnostic["P_bulk_Pa"] == pytest.approx(0.0)


def test_native_fe_saturation_uses_upstream_total_pressure(
    monkeypatch,
) -> None:
    sim = _make_sim()
    sim.melt.temperature_C = 1700.0
    sim.melt.p_total_mbar = 0.0
    sim._melt_headspace_composition_mbar = {"N2": 5.0}
    seen_pressure_bar = []

    def capture_state(
        _comp,
        *,
        fe3_over_sigma_fe,
        T_K,
        pressure_bar,
        fO2_log,
    ):
        seen_pressure_bar.append(pressure_bar)
        return {
            "native_fe_saturation": False,
            "native_fe_frac": 0.0,
        }

    monkeypatch.setattr(sim, "_native_fe_saturation_state", capture_state)
    sim.overhead.pressure_mbar = 900.0
    sim._compute_native_fe_saturation_extent(
        {"FeO": 1.0},
        fe3_over_sigma_fe=0.1,
    )
    sim.overhead.pressure_mbar = 0.001
    sim._compute_native_fe_saturation_extent(
        {"FeO": 1.0},
        fe3_over_sigma_fe=0.1,
    )

    assert seen_pressure_bar == pytest.approx(
        [seen_pressure_bar[0]] * len(seen_pressure_bar)
    )
    assert seen_pressure_bar == pytest.approx([0.005, 0.005])


def test_native_fe_saturation_refuses_invalid_ferric_fraction() -> None:
    sim = _make_sim()

    for fe3_over_sigma_fe in (math.nan, math.inf, -math.inf, -0.01, 1.01):
        with pytest.raises(
            ValueError,
            match=r"fe3_over_sigma_fe must be finite and within \[0, 1\]",
        ):
            sim._compute_native_fe_saturation_extent(
                fe3_over_sigma_fe=fe3_over_sigma_fe,
                T_K=1873.15,
                pressure_bar=0.001,
                fO2_log=-9.0,
            )


def test_c7_transport_uses_upstream_headspace_not_downstream_residual() -> None:
    sim = _make_sim()
    cfg = dict(sim._c7_campaign_config())
    cfg.update(
        active_ca_condensation_route=True,
        dedicated_ca_condenser=True,
        p_total_mbar=0.01,
        ca_route_surface_area_m2=0.2,
        hold_time_h=1.0,
    )
    sim._melt_headspace_composition_mbar = {"Ca": 3.0}
    sim.overhead.composition = {"Ca": 0.001}

    _extent, diagnostic = sim._c7_transport_extent_mol(
        cfg,
        ca_per_extent=3.0,
    )

    assert diagnostic["c7_ca_p_bulk_pa"] == pytest.approx(300.0)


def test_c7_and_native_fe_suppress_ledger_yields_at_transitional_kn_probe() -> None:
    """Bug B residual teeth: reverify probe (T=2023.15 K, D=0.12 m, P=3.632 Pa).

    Both the C7 ledger path and native-Fe partition must soft-suppress
    ledger-authoritative yields with the typed validity vocabulary
    (not a Kn safety/coating gate). At P=100 Pa (Kn≈0.0036, 0.6.3 floor)
    both paths behave normally — no domain suppression.
    """
    # --- transitional probe: Kn≈0.1 ---
    sim = _make_sim()
    sim.melt.temperature_C = 1750.0
    sim.melt.p_total_mbar = 0.03632  # 3.632 Pa
    sim.overhead_model.pipe_diameter_m = 0.12
    sim.overhead.headspace_temperature_K = 2023.15

    cfg = dict(sim._c7_campaign_config())
    cfg.update(
        active_ca_condensation_route=True,
        dedicated_ca_condenser=True,
        hold_temp_C=1750.0,
        p_total_mbar=0.03632,
        ca_route_surface_area_m2=0.2,
        hold_time_h=1.0,
        stir_factor=1.0,
        radial_stir_factor=1.0,
    )
    extent, c7_diag = sim._c7_transport_extent_mol(cfg, ca_per_extent=3.0)

    assert extent == pytest.approx(0.0)
    assert c7_diag["transport_ca_mol"] == pytest.approx(0.0)
    assert c7_diag["c7_ca_flux_kg_s_m2"] == pytest.approx(0.0)
    assert c7_diag["c7_transport_refusal"] == (
        "viscous_p_bulk_transport_out_of_domain"
    )
    assert c7_diag["ledger_yields_authorized"] is False
    assert c7_diag["authority_class"] == "diagnostic-limited"
    assert c7_diag["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert c7_diag["p_bulk_transport_domain"] == "out_of_domain_transitional"
    assert c7_diag["knudsen_number"] == pytest.approx(0.100002, rel=1e-3)
    assert "transport_model_validity_domain" in c7_diag["framing"]
    assert "not_kn_safety_gate" in c7_diag["framing"]
    assert "not_coating_gate" in c7_diag["framing"]

    native = sim._native_fe_partition_diagnostic(1.0)
    assert native["native_fe_vapor_mol"] == pytest.approx(0.0)
    assert native["native_fe_tap_mol"] == pytest.approx(1.0)
    assert native["ledger_yields_authorized"] is False
    assert native["authority_class"] == "diagnostic-limited"
    assert native["reason"] == "viscous_p_bulk_transport_out_of_domain"
    assert native["p_bulk_transport_domain"] == "out_of_domain_transitional"
    assert "transport_model_validity_domain" in native["framing"]
    series = native["series_resistance"]
    assert series["authority_class"] == "diagnostic-limited"
    assert series["authority_reason"] == (
        "viscous_p_bulk_transport_out_of_domain"
    )
    assert series["p_bulk_transport_domain"] == "out_of_domain_transitional"
    assert series["ledger_yields_authorized"] is False
    assert "transport_model_validity_domain" in series["framing"]

    # --- viscous floor: P=100 Pa, Kn≈0.0036 — normal behavior ---
    sim.melt.p_total_mbar = 1.0  # 100 Pa
    cfg_viscous = dict(cfg)
    cfg_viscous["p_total_mbar"] = 1.0
    extent_v, c7_v = sim._c7_transport_extent_mol(cfg_viscous, ca_per_extent=3.0)
    # Outside C7 shell envelope (0.01–0.1 mbar) — ordinary envelope refusal,
    # NOT the transitional domain label.
    assert extent_v == pytest.approx(0.0)
    assert c7_v["c7_transport_refusal"] == (
        "no_active_route_or_pressure_outside_vacuum_envelope"
    )
    assert c7_v.get("ledger_yields_authorized") is not False
    assert c7_v.get("reason") != "viscous_p_bulk_transport_out_of_domain"
    assert c7_v.get("p_bulk_transport_domain") != "out_of_domain_transitional"

    native_v = sim._native_fe_partition_diagnostic(100.0)
    assert native_v["native_fe_vapor_mol"] > 0.0
    assert native_v.get("ledger_yields_authorized") is not False
    assert native_v.get("reason") != "viscous_p_bulk_transport_out_of_domain"
    series_v = native_v["series_resistance"]
    assert series_v["authority_class"] == "upper-bound"
    assert series_v["authority_reason"] == (
        "missing-species-state-dependent-melt-transfer-inputs"
    )
    assert series_v.get("ledger_yields_authorized") is not False
