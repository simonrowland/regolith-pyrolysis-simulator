"""Replay equilibrium sees rounded fractions, inventory funds real reactions."""

import pytest

from engines.builtin import fe_redox_respeciation
from engines.builtin.metallothermic_step import REACTION_FAMILY_C3_K, REACTION_FAMILY_C3_NA
from engines.builtin.stage0_pretreatment import REACTION_FAMILY_CHAR_FEO_REDUCTION
from simulator.account_ids import (
    C7_AL_CREDIT_ACCOUNT,
    SOLID_CHAR_CARBON_ACCOUNT,
    TERMINAL_DRAIN_TAP_ACCOUNT,
)
from simulator.accounting.exceptions import OverdraftError
from simulator.chemistry.kernel import ChemistryIntent, ProposalRejected
from simulator.reduced_real_determinism import PT0DeterminismStore
from tests.chemistry.support import _build_sim
from tests.chemistry.test_builtin_ca_aluminothermic_step_provider import _controls


MELT = "process.cleaned_melt"
GAS = "process.overhead_gas"


@pytest.mark.parametrize("species, intent, controls, supply, log_fo2", [
    ("Fe2O3", ChemistryIntent.FE_REDOX_RESPECIATION, {}, {}, -100.0),
    ("FeO", ChemistryIntent.FE_REDOX_RESPECIATION, {}, {GAS: {"O2": 1.0}}, 100.0),
    ("Fe2O3", ChemistryIntent.STAGE0_PRETREATMENT, {
        "reaction_family": REACTION_FAMILY_CHAR_FEO_REDUCTION,
        "char_c_mol": 1.0, "feo_mol": 0.0,
    }, {SOLID_CHAR_CARBON_ACCOUNT: {"C": 1.0}}, -9.0),
    ("CaO", ChemistryIntent.CA_ALUMINOTHERMIC_STEP,
     _controls(allow_partial_extent=True), {C7_AL_CREDIT_ACCOUNT: {"Al": 2.0}}, -9.0),
    ("Al2O3", ChemistryIntent.CA_ALUMINOTHERMIC_STEP, _controls(
        operation="ca_shuttle_alumina_feedback", reductant_species="Ca",
        captured_ca_mol=1.0, ca_shuttle_rate_fraction=1.0,
        ca_shuttle_reserve_ca_product_fraction=0.0, ca_shuttle_targets=["Al2O3"],
    ), {"process.condensation_train": {"Ca": 1.0}}, -9.0),
    *[("Fe2O3", ChemistryIntent.METALLOTHERMIC_STEP, {
        "reaction_family": family, "na_target_stage": "feo_cleanup",
        "reagent_available_kg": 0.1, "liquid_fraction": 1.0, "dt_hr": 1.0,
        "true_available_mol_by_species": {"FeO": 0.0},
    }, {"process.reagent_inventory": {metal: 5.0}}, -9.0)
      for family, metal in [(REACTION_FAMILY_C3_K, "K"), (REACTION_FAMILY_C3_NA, "Na")]],
    ("SiO2", ChemistryIntent.ELECTROLYSIS_STEP, {
        "voltage_V": 5.0, "current_A": 100.0, "dt_hr": 1.0,
        "pO2_bar": 1.0, "allowed_oxides": ["SiO2"],
        "true_available_mol_by_species": None,  # Callers may pass no limits.
    }, {}, -9.0),
])
def test_rounded_up_melt_cannot_fund_excess_debit(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch,
    species, intent, controls, supply, log_fo2,
):
    sim = _build_sim("lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data)
    ledger = sim.atom_ledger
    original = ledger.project_account_mol(MELT)
    if original:
        ledger.transfer(
            "drain_test_melt", [ledger.debit_mol(MELT, original)],
            [ledger.credit_mol(TERMINAL_DRAIN_TAP_ACCOUNT, original)],
        )
    for account, amounts in {MELT: {species: 0.123456, "MgO": 9.876544}, **supply}.items():
        ledger.load_external_mol(account, amounts, source="test", material_origin="feedstock")
    sim.melt.temperature_C = 800.0 if intent is ChemistryIntent.METALLOTHERMIC_STEP else 1575.0
    sim.melt.p_total_mbar = 1000.0
    store = PT0DeterminismStore()
    sim.configure_pt0_determinism_store(store)
    raw = ledger.mol_by_account(MELT)[species]
    rounded = store.canonical_composition_mol_by_account(sim)[MELT][species]
    assert rounded == pytest.approx(0.12346049384197536)
    assert rounded > raw

    reducing = intent is ChemistryIntent.FE_REDOX_RESPECIATION and species == "Fe2O3"
    if reducing:
        # Revert only this consumer to using the rounded view as stock.
        with monkeypatch.context() as patch:
            unpack = fe_redox_respeciation.unpack_controls

            def rounded_only(request):
                values = unpack(request)
                values.pop("true_available_mol_by_species", None)
                return values

            patch.setattr(fe_redox_respeciation, "unpack_controls", rounded_only)
            old = sim._dispatch_only(intent, control_inputs=controls, fO2_log=log_fo2)
            assert old.transition.debits[MELT][species] == rounded
            with pytest.raises(ProposalRejected) as rejected:
                sim._commit_proposal(intent, old.transition)
            assert isinstance(rejected.value.__cause__, OverdraftError)

    result = sim._dispatch_only(intent, control_inputs=controls, fO2_log=log_fo2)
    proposal = result.transition
    assert proposal is not None, result.diagnostic
    sim._commit_proposal(intent, proposal, diagnostic=result.diagnostic, control_inputs=controls)
    assert proposal.debits[MELT][species] <= raw
    assert proposal.debits[MELT][species] == pytest.approx(raw)
    if reducing:
        assert result.diagnostic["current_fe2o3_mol"] == rounded
        assert result.diagnostic["target_fe2o3_mol"] < rounded - raw
        assert proposal.credits[MELT]["FeO"] == 2 * raw
        assert proposal.credits[GAS]["O2"] == 0.5 * raw
