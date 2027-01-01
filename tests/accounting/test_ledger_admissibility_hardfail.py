from __future__ import annotations

import math
from collections.abc import Callable

import pytest

from simulator.accounting.exceptions import (
    AccountCreditPolicyError,
    AccountingError,
    OverdraftError,
    OriginUnresolvedError,
    UnbalancedTransitionError,
)
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger import (
    DEFAULT_MASS_TOLERANCE_KG,
    KNOWN_LEDGER_ACCOUNT_PREFIXES,
    KNOWN_LEDGER_ACCOUNTS,
    AccountPolicy,
    AtomLedger,
    LedgerTransition,
)
from simulator.accounting.lots import MaterialLot
from simulator.account_ids import OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT
from simulator.chemistry.kernel import (
    AtomBalanceError,
    CapabilityProfile,
    ChemistryIntent,
    ChemistryKernel,
    ChemistryProvider,
    IntentRequest,
    IntentResult,
    LedgerTransitionProposal,
    ProposalRejected,
    ProviderRegistry,
)
from simulator.chemistry.kernel.validation import _build_lots


Action = Callable[[], None]
_RETAINED_FE_AMOUNT_MOL = 1.1987204510704742e-9


class _AdmissibilityProvider(ChemistryProvider):
    name = "admissibility_provider"

    def __init__(
        self,
        declared_accounts: set[str] | frozenset[str],
        transition: LedgerTransitionProposal | None = None,
    ) -> None:
        self._declared_accounts = frozenset(declared_accounts)
        self._transition = transition

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            declared_accounts=self._declared_accounts,
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        if self._transition is None:
            return IntentResult(intent=request.intent, status="unsupported")
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=self._transition,
        )


def _strict_ledger(**kwargs) -> AtomLedger:
    return AtomLedger(
        allowed_accounts=KNOWN_LEDGER_ACCOUNTS,
        allowed_account_prefixes=KNOWN_LEDGER_ACCOUNT_PREFIXES,
        **kwargs,
    )


def test_cistern_liquid_inventory_accepts_only_o2() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol(
        OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
        {"O2": 1.0},
        material_origin="feedstock",
    )

    with pytest.raises(AccountingError, match="only accepts species: O2"):
        ledger.load_external_mol(
            OXYGEN_CISTERN_LIQUID_INVENTORY_ACCOUNT,
            {"N2": 1.0},
            material_origin="feedstock",
        )


def _kernel(
    ledger: AtomLedger,
    *,
    declared_accounts: set[str] | frozenset[str] | None = None,
    transition: LedgerTransitionProposal | None = None,
) -> ChemistryKernel:
    accounts = set(KNOWN_LEDGER_ACCOUNTS)
    accounts.update(
        {
            "process.typo_account",
            "process.wall_deposit_segment_001",
            "reservoir.reagent.C",
            "reservoir.reagent.K",
        }
    )
    if declared_accounts is not None:
        accounts.update(declared_accounts)
    registry = ProviderRegistry()
    registry.register(
        _AdmissibilityProvider(accounts, transition),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    return ChemistryKernel(ledger, registry, species_formula_registry={})


def _commit(ledger: AtomLedger, proposal: LedgerTransitionProposal) -> None:
    kernel = _kernel(ledger, transition=proposal)
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1400.0,
        pressure_bar=1.0,
    )
    assert result.transition is not None
    kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, result.transition)


def _assert_valid_kernel_control() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    _commit(
        ledger,
        LedgerTransitionProposal(
            debits={"process.cleaned_melt": {"SiO2": 0.25}},
            credits={"process.overhead_gas": {"SiO2": 0.25}},
            reason="valid_control",
        ),
    )


@pytest.mark.parametrize("oxygen_kg", [1e-12, 1.8697581195613093e-13])
def test_positive_sub_tolerance_lot_retains_consistent_kg_and_mol(oxygen_kg) -> None:
    molar_mass = resolve_species_formula("O2").molar_mass_kg_per_mol()
    oxygen_mol = oxygen_kg / molar_mass
    lot = MaterialLot(
        "process.overhead_gas", {"O2": oxygen_kg},
        meta={"amount_basis": "mol", "species_mol": {"O2": oxygen_mol}},
    )
    for retained in (lot, lot.without_empty()):
        assert retained.meta["amount_basis"] == "mol"
        assert retained.species_kg == {"O2": oxygen_kg}
        assert retained.species_moles_for()["O2"] == oxygen_mol
        assert retained.meta["species_mol"]["O2"] == oxygen_mol


def test_kg_basis_lot_preserves_nonzero_sub_tolerance_si_mass() -> None:
    si_kg = 3.226e-13
    lot = MaterialLot("process.cleaned_melt", {"Si": si_kg})

    assert lot.species_kg == {"Si": si_kg}
    assert lot.without_empty().species_kg == {"Si": si_kg}


def test_sub_tolerance_kg_species_survives_move_and_conserves_mass() -> None:
    si_kg = 3.226e-13
    transition = LedgerTransition.move(
        "tiny_si_transfer",
        "process.cleaned_melt",
        "process.overhead_gas",
        {"Si": si_kg},
    )

    assert transition.debits[0].species_kg == {"Si": si_kg}
    assert transition.credits[0].species_kg == {"Si": si_kg}
    assert transition.debit_mass_kg() == si_kg
    assert transition.credit_mass_kg() == si_kg


def test_sub_tolerance_kg_species_survives_ledger_debit() -> None:
    si_kg = 3.226e-13
    debit = AtomLedger().debit("process.cleaned_melt", {"Si": si_kg})

    assert debit.species_kg == {"Si": si_kg}
    assert debit.total_mass_kg() == si_kg


def test_sub_tolerance_kg_species_survives_ledger_credit() -> None:
    si_kg = 3.226e-13
    credit = AtomLedger().credit("process.overhead_gas", {"Si": si_kg})

    assert credit.species_kg == {"Si": si_kg}
    assert credit.total_mass_kg() == si_kg


def test_sub_tolerance_negative_mol_basis_lot_still_refuses() -> None:
    with pytest.raises(AccountingError, match="mol-basis lot mass.*non-negative"):
        MaterialLot(
            "process.cleaned_melt",
            {"Si": -3.226e-13},
            meta={"amount_basis": "mol", "species_mol": {"Si": -1e-20}},
        )


def test_negative_kg_basis_lot_keeps_base_tolerance_behavior() -> None:
    clipped = MaterialLot("process.cleaned_melt", {"Si": -5e-13})

    assert clipped.species_kg == {"Si": 0.0}
    assert clipped.without_empty().species_kg == {}
    with pytest.raises(AccountingError, match="lot mass.*non-negative"):
        MaterialLot("process.cleaned_melt", {"Si": -2e-12})


def test_h190_fe_reduction_retains_tiny_oxygen_credit_and_closes() -> None:
    ledger = AtomLedger()
    # Hero h190: Fe2O3 -> 2 FeO + 1/2 O2. The measured O2 parcel
    # is 1.8697581195613093e-13 kg; n_Fe2O3 = 2*n_O2 (mol).
    oxygen_mol = 5.843359333587441e-12
    ferric_mol = 2.0 * oxygen_mol
    ledger.load_external_mol(
        "process.cleaned_melt", {"Fe2O3": ferric_mol}, material_origin="feedstock",
    )
    before_mass = math.fsum(ledger.total_kg_by_account().values())
    before_atoms = ledger.atom_moles_by_account("process.cleaned_melt")
    _commit(ledger, LedgerTransitionProposal(
        debits={"process.cleaned_melt": {"Fe2O3": ferric_mol}},
        credits={
            "process.cleaned_melt": {"FeO": 2.0 * ferric_mol},
            "process.overhead_gas": {"O2": oxygen_mol},
        },
        reason="fe_redox_respeciation",
    ))
    transition = ledger.transitions[-1]
    oxygen_lot = next(lot for lot in transition.credits if lot.account == "process.overhead_gas")
    assert oxygen_lot.meta["amount_basis"] == "mol"
    assert oxygen_lot.meta["species_mol"] == {"O2": oxygen_mol}
    assert oxygen_lot.species_kg["O2"] == (
        oxygen_mol * resolve_species_formula("O2").molar_mass_kg_per_mol()
    )
    assert oxygen_lot.species_moles_for()["O2"] == oxygen_mol
    assert oxygen_lot.species_moles_for() == dict(oxygen_lot.meta["species_mol"])
    after_mass = math.fsum(ledger.total_kg_by_account().values())
    assert after_mass == pytest.approx(before_mass, rel=0.0, abs=2 * math.ulp(before_mass))
    after_atoms = {
        element: math.fsum(ledger.atom_moles_by_account(account).get(element, 0.0)
                           for account in ledger.mol_by_account())
        for element in before_atoms
    }
    assert after_atoms == pytest.approx(before_atoms, rel=2e-16, abs=0.0)
    assert "Fe2O3" not in ledger.mol_by_account("process.cleaned_melt")


def test_exact_zero_lots_and_fully_debited_balances_are_empty() -> None:
    lot = MaterialLot("process.cleaned_melt", {"FeO": 0.0})
    assert not lot.without_empty().species_kg
    assert not LedgerTransition("zero", (lot,), (lot,)).debits
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"FeO": 1.0}, material_origin="feedstock")
    _commit(ledger, LedgerTransitionProposal(
        debits={"process.cleaned_melt": {"FeO": 1.0}},
        credits={"process.overhead_gas": {"FeO": 1.0}},
        reason="exact_depletion",
    ))
    assert ledger.mol_by_account("process.cleaned_melt") == {}


def test_mol_native_debit_applies_the_retained_fe_amount() -> None:
    amount_mol = _RETAINED_FE_AMOUNT_MOL
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger._balances[account] = {"Fe": amount_mol}

    debit = ledger.debit_mol(account, {"Fe": amount_mol})
    projected = ledger.project(
        LedgerTransition("exact_fe_depletion", debits=(debit,), credits=())
    )

    assert projected[account] == {}


def test_mol_credit_round_trips_the_retained_species_amount() -> None:
    ledger = AtomLedger()
    lot = ledger.credit_mol(
        "process.overhead_gas",
        {"Fe": _RETAINED_FE_AMOUNT_MOL},
    )

    assert lot.species_moles_for(ledger.registry) == {
        "Fe": _RETAINED_FE_AMOUNT_MOL
    }


def test_kernel_proposal_lot_round_trips_the_retained_species_amount() -> None:
    ledger = AtomLedger()
    (lot,) = _build_lots(
        {"process.overhead_gas": {"Fe": _RETAINED_FE_AMOUNT_MOL}},
        ledger.registry,
        kind="credit",
    )

    assert lot.species_moles_for(ledger.registry) == {
        "Fe": _RETAINED_FE_AMOUNT_MOL
    }


def test_gross_flow_records_the_retained_species_amount() -> None:
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger.load_external_mol(
        account,
        {"Fe": _RETAINED_FE_AMOUNT_MOL},
        material_origin="feedstock",
    )

    flows = ledger.gross_account_flows()
    assert flows["inputs"]["species_mol_by_account"][account] == {
        "Fe": _RETAINED_FE_AMOUNT_MOL
    }


def test_atom_projection_uses_the_retained_species_amount() -> None:
    ledger = AtomLedger()
    debit = ledger.debit_mol(
        "process.overhead_gas",
        {"Fe": _RETAINED_FE_AMOUNT_MOL},
    )
    transition = LedgerTransition(
        "exact_fe_depletion",
        debits=(debit,),
        credits=(),
    )

    assert transition.debit_atom_moles(ledger.registry) == {
        "Fe": _RETAINED_FE_AMOUNT_MOL
    }


def _direct_overdraft_normal() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.move(
            "valid_normal_debit",
            "process.cleaned_melt",
            "process.overhead_gas",
            {"SiO2": 0.25},
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.move(
            "normal_overdraft",
            "process.cleaned_melt",
            "process.overhead_gas",
            {"SiO2": 1.1},
        )

    return valid, invalid, OverdraftError


def _direct_reservoir_credit_exceeded() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 1.0},
            ),
        )
        ledger.move(
            "valid_reagent_draw",
            "reservoir.reagent.C",
            "process.reagent_inventory",
            {"C": 0.25},
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 1.0},
            ),
        )
        ledger.move(
            "reagent_credit_exceeded",
            "reservoir.reagent.C",
            "process.reagent_inventory",
            {"C": 1.1},
        )

    return valid, invalid, OverdraftError


def _direct_reservoir_no_limit() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 1.0},
            ),
        )
        ledger.move(
            "valid_limited_reagent_draw",
            "reservoir.reagent.C",
            "process.reagent_inventory",
            {"C": 0.25},
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy("reservoir.reagent.C", "reservoir")
        ledger.move(
            "reagent_no_limit",
            "reservoir.reagent.C",
            "process.reagent_inventory",
            {"C": 0.25},
        )

    # b-284: this path hard-fails as it always did; only the TYPE changed, and
    # deliberately. "No credit limit is configured" is not an overdraw -- nothing
    # was drawn past a bound, there is no bound. It used to raise OverdraftError,
    # which the optimizer catches and classifies as inventory_overdraw, so a
    # configuration gap was pruning good recipes as physically infeasible while
    # never telling the operator the config was incomplete.
    #
    # The admissibility invariant this case guards is unchanged: the action is
    # still inadmissible and still raises. AccountCreditPolicyError remains an
    # AccountingError, so anything catching that base class is unaffected; only
    # code catching OverdraftError specifically stops catching it, which is the
    # entire point of the change.
    #
    # The kernel twin of this case expects ProposalRejected and is untouched --
    # the planner wraps whatever the ledger raises, so it never saw the type.
    return valid, invalid, AccountCreditPolicyError


def _direct_terminal_disallowed_species() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"O2": 1.0}, material_origin="feedstock")
        ledger.transfer(
            "valid_oxygen_storage",
            debits=(MaterialLot("process.cleaned_melt", {"O2": 1.0}),),
            credits=(
                MaterialLot("terminal.oxygen_melt_offgas_stored", {"O2": 1.0}),
            ),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"N2": 1.0}, material_origin="feedstock")
        ledger.transfer(
            "bad_oxygen_storage_species",
            debits=(MaterialLot("process.cleaned_melt", {"N2": 1.0}),),
            credits=(
                MaterialLot("terminal.oxygen_melt_offgas_stored", {"N2": 1.0}),
            ),
        )

    return valid, invalid, AccountingError


def _direct_terminal_debit_forbidden() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external(
            "terminal.oxygen_melt_offgas_stored",
            {"O2": 1.0},
            material_origin="feedstock",
        )
        ledger.move(
            "valid_terminal_oxygen_vent",
            "terminal.oxygen_melt_offgas_stored",
            "terminal.oxygen_melt_offgas_vented_to_vacuum",
            {"O2": 1.0},
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external("terminal.offgas", {"H2O": 1.0}, material_origin="feedstock")
        ledger.move(
            "bad_terminal_reversal",
            "terminal.offgas",
            "process.cleaned_melt",
            {"H2O": 1.0},
        )

    return valid, invalid, AccountingError


def _direct_atom_imbalance() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.apply(
            LedgerTransition(
                "valid_atom_balance",
                debits=(MaterialLot("process.cleaned_melt", {"SiO2": 1.0}),),
                credits=(MaterialLot("process.overhead_gas", {"SiO2": 1.0}),),
            )
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"H2O": 1.0}, material_origin="feedstock")
        ledger.apply(
            LedgerTransition(
                "atom_imbalance",
                debits=(MaterialLot("process.cleaned_melt", {"H2O": 1.0}),),
                credits=(MaterialLot("process.overhead_gas", {"H2": 1.0}),),
            )
        )

    return valid, invalid, UnbalancedTransitionError


def _direct_mass_imbalance() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 2.0}, material_origin="feedstock")
        ledger.apply(
            LedgerTransition(
                "valid_mass_balance",
                debits=(MaterialLot("process.cleaned_melt", {"SiO2": 1.0}),),
                credits=(MaterialLot("process.overhead_gas", {"SiO2": 1.0}),),
            )
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 2.0}, material_origin="feedstock")
        ledger.apply(
            LedgerTransition(
                "mass_imbalance",
                debits=(MaterialLot("process.cleaned_melt", {"SiO2": 1.0}),),
                credits=(MaterialLot("process.overhead_gas", {"SiO2": 1.03}),),
            )
        )

    return valid, invalid, UnbalancedTransitionError


def _direct_nonfinite_load() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        AtomLedger().load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")

    def invalid() -> None:
        AtomLedger().load_external("process.cleaned_melt", {"SiO2": math.inf}, material_origin="feedstock")

    return valid, invalid, AccountingError


def _direct_negative_load() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        AtomLedger().load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")

    def invalid() -> None:
        AtomLedger().load_external("process.cleaned_melt", {"SiO2": -1.0}, material_origin="feedstock")

    return valid, invalid, AccountingError


def _direct_unknown_species() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.transfer(
            "valid_known_species",
            debits=(MaterialLot("process.cleaned_melt", {"SiO2": 1.0}),),
            credits=(MaterialLot("process.overhead_gas", {"SiO2": 1.0}),),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.transfer(
            "unknown_species",
            debits=(MaterialLot("process.cleaned_melt", {"Xx2": 1.0}),),
            credits=(MaterialLot("process.overhead_gas", {"Xx2": 1.0}),),
        )

    return valid, invalid, AccountingError


def _direct_unknown_account_strict() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = _strict_ledger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.transfer(
            "valid_known_account",
            debits=(MaterialLot("process.cleaned_melt", {"SiO2": 0.5}),),
            credits=(MaterialLot("process.overhead_gas", {"SiO2": 0.5}),),
        )

    def invalid() -> None:
        ledger = _strict_ledger()
        ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        ledger.transfer(
            "unknown_account",
            debits=(MaterialLot("process.cleaned_melt", {"SiO2": 0.5}),),
            credits=(MaterialLot("process.typo_account", {"SiO2": 0.5}),),
        )

    return valid, invalid, AccountingError


@pytest.mark.parametrize(
    ("name", "builder"),
    [
        ("overdraft-normal", _direct_overdraft_normal),
        ("reservoir-credit-exceeded", _direct_reservoir_credit_exceeded),
        ("reservoir-no-limit", _direct_reservoir_no_limit),
        ("terminal-disallowed-species", _direct_terminal_disallowed_species),
        ("terminal-debit-forbidden", _direct_terminal_debit_forbidden),
        ("atom-imbalance", _direct_atom_imbalance),
        ("mass-imbalance", _direct_mass_imbalance),
        ("nonfinite-load", _direct_nonfinite_load),
        ("negative-load", _direct_negative_load),
        ("unknown-species", _direct_unknown_species),
        ("unknown-account-strict", _direct_unknown_account_strict),
    ],
)
def test_atom_ledger_hard_fails_inadmissible_paths(
    name: str,
    builder: Callable[[], tuple[Action, Action, type[BaseException]]],
) -> None:
    valid, invalid, expected = builder()

    valid()
    with pytest.raises(expected) as exc_info:
        invalid()
    assert exc_info.value is not None, name


def _kernel_overdraft_normal() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        _assert_valid_kernel_control()

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 2.0}},
                credits={"process.overhead_gas": {"SiO2": 2.0}},
                reason="kernel_normal_overdraft",
            ),
        )

    return valid, invalid, ProposalRejected


def _kernel_reservoir_credit_exceeded() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 0.02},
            ),
        )
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"reservoir.reagent.C": {"C": 0.5}},
                credits={"process.reagent_inventory": {"C": 0.5}},
                reason="valid_kernel_reagent_draw",
            ),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 0.01},
            ),
        )
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"reservoir.reagent.C": {"C": 2.0}},
                credits={"process.reagent_inventory": {"C": 2.0}},
                reason="kernel_reagent_credit_exceeded",
            ),
        )

    return valid, invalid, ProposalRejected


def _kernel_reservoir_no_limit() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy(
            "reservoir.reagent.C",
            AccountPolicy.reservoir(
                "reservoir.reagent.C",
                credit_limit_kg_by_species={"C": 0.02},
            ),
        )
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"reservoir.reagent.C": {"C": 0.5}},
                credits={"process.reagent_inventory": {"C": 0.5}},
                reason="valid_kernel_limited_reagent_draw",
            ),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.set_account_policy("reservoir.reagent.C", "reservoir")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"reservoir.reagent.C": {"C": 0.5}},
                credits={"process.reagent_inventory": {"C": 0.5}},
                reason="kernel_reagent_no_limit",
            ),
        )

    return valid, invalid, ProposalRejected


def _kernel_terminal_disallowed_species() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("process.cleaned_melt", {"O2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"O2": 1.0}},
                credits={"terminal.oxygen_melt_offgas_stored": {"O2": 1.0}},
                reason="valid_kernel_oxygen_storage",
            ),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("process.cleaned_melt", {"N2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"N2": 1.0}},
                credits={"terminal.oxygen_melt_offgas_stored": {"N2": 1.0}},
                reason="kernel_bad_oxygen_storage_species",
            ),
        )

    return valid, invalid, ProposalRejected


def _kernel_terminal_debit_forbidden() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("terminal.oxygen_melt_offgas_stored", {"O2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"terminal.oxygen_melt_offgas_stored": {"O2": 1.0}},
                credits={
                    "terminal.oxygen_melt_offgas_vented_to_vacuum": {"O2": 1.0},
                },
                reason="valid_kernel_terminal_oxygen_vent",
            ),
        )

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("terminal.offgas", {"H2O": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"terminal.offgas": {"H2O": 1.0}},
                credits={"process.cleaned_melt": {"H2O": 1.0}},
                reason="kernel_bad_terminal_reversal",
            ),
        )

    return valid, invalid, ProposalRejected


def _kernel_atom_imbalance() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        _assert_valid_kernel_control()

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("process.cleaned_melt", {"H2O": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"H2O": 1.0}},
                credits={"process.overhead_gas": {"H2": 1.0}},
                reason="kernel_atom_imbalance",
            ),
        )

    return valid, invalid, AtomBalanceError


def _kernel_mass_imbalance() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        _assert_valid_kernel_control()

    def invalid() -> None:
        ledger = AtomLedger()
        ledger.load_external_mol("process.cleaned_melt", {"SiO2": 2.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 1.0}},
                credits={"process.overhead_gas": {"SiO2": 2.0}},
                reason="kernel_mass_imbalance",
            ),
        )

    return valid, invalid, AtomBalanceError


def _kernel_negative_amount() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        _assert_valid_kernel_control()

    def invalid() -> None:
        ledger = AtomLedger()
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": -0.1}},
                credits={"process.overhead_gas": {"SiO2": -0.1}},
                reason="kernel_negative_amount",
            ),
        )

    return valid, invalid, AtomBalanceError


def _kernel_unknown_species() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        _assert_valid_kernel_control()

    def invalid() -> None:
        ledger = AtomLedger()
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"Xx2": 1.0}},
                credits={"process.overhead_gas": {"Xx2": 1.0}},
                reason="kernel_unknown_species",
            ),
        )

    return valid, invalid, AtomBalanceError


def _kernel_unknown_account_strict() -> tuple[Action, Action, type[BaseException]]:
    def valid() -> None:
        ledger = _strict_ledger()
        ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 0.25}},
                credits={"process.overhead_gas": {"SiO2": 0.25}},
                reason="valid_kernel_strict_known_account",
            ),
        )

    def invalid() -> None:
        ledger = _strict_ledger()
        ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 0.25}},
                credits={"process.typo_account": {"SiO2": 0.25}},
                reason="kernel_unknown_account",
            ),
        )

    return valid, invalid, ProposalRejected


@pytest.mark.parametrize(
    ("name", "builder"),
    [
        ("overdraft-normal", _kernel_overdraft_normal),
        ("reservoir-credit-exceeded", _kernel_reservoir_credit_exceeded),
        ("reservoir-no-limit", _kernel_reservoir_no_limit),
        ("terminal-disallowed-species", _kernel_terminal_disallowed_species),
        ("terminal-debit-forbidden", _kernel_terminal_debit_forbidden),
        ("atom-imbalance", _kernel_atom_imbalance),
        ("mass-imbalance", _kernel_mass_imbalance),
        ("negative-amount", _kernel_negative_amount),
        ("unknown-species", _kernel_unknown_species),
        ("unknown-account-strict", _kernel_unknown_account_strict),
    ],
)
def test_kernel_commit_batch_hard_fails_inadmissible_paths(
    name: str,
    builder: Callable[[], tuple[Action, Action, type[BaseException]]],
) -> None:
    valid, invalid, expected = builder()

    valid()
    with pytest.raises(expected) as exc_info:
        invalid()
    assert exc_info.value is not None, name


@pytest.mark.parametrize(
    "proposal_kwargs",
    [
        {"debits": {"process.cleaned_melt": {"SiO2": math.nan}}},
        {"credits": {"process.overhead_gas": {"SiO2": math.inf}}},
        {"atom_balance_proof": {"Si": math.nan}},
        {"atom_balance_proof": {"Si": -math.inf}},
    ],
)
def test_ledger_transition_proposal_rejects_nonfinite_construction(
    proposal_kwargs: dict,
) -> None:
    valid = LedgerTransitionProposal(
        debits={"process.cleaned_melt": {"SiO2": 0.25}},
        credits={"process.overhead_gas": {"SiO2": 0.25}},
        reason="valid_finite_proposal",
        atom_balance_proof={"Si": 0.0, "O": 0.0},
    )
    assert valid.debits["process.cleaned_melt"]["SiO2"] == pytest.approx(0.25)

    kwargs = {
        "debits": {"process.cleaned_melt": {"SiO2": 0.25}},
        "credits": {"process.overhead_gas": {"SiO2": 0.25}},
        "reason": "nonfinite_proposal",
        "atom_balance_proof": {"Si": 0.0, "O": 0.0},
    }
    kwargs.update(proposal_kwargs)
    with pytest.raises(ValueError, match="finite"):
        LedgerTransitionProposal(**kwargs)


def test_strict_allowlist_accepts_known_accounts_and_dynamic_prefixes() -> None:
    ledger = _strict_ledger()

    ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    ledger.load_external("process.wall_deposit_segment_001", {"SiO2": 0.25}, material_origin="feedstock")
    ledger.load_external("reservoir.reagent.K", {"K": 0.25}, material_origin="reagent")
    ledger.set_account_policy(
        "reservoir.reagent.C",
        AccountPolicy.reservoir(
            "reservoir.reagent.C",
            credit_limit_kg_by_species={"C": 1.0},
        ),
    )

    with pytest.raises(AccountingError, match="unknown ledger account"):
        ledger.load_external("process.typo_account", {"SiO2": 0.25}, material_origin="feedstock")
    with pytest.raises(AccountingError, match="unknown ledger account"):
        ledger.set_account_policy("process.typo_account", "normal")


def test_overdraft_tolerance_boundary_apply_and_kernel_commit_batch() -> None:
    relative_tolerance = AtomLedger().balance_relative_tolerance
    within_extra_kg = 1.0 * relative_tolerance * 0.5
    beyond_extra_kg = 1.0 * relative_tolerance * 2.0
    within_extra_mol = relative_tolerance * 0.5
    beyond_extra_mol = relative_tolerance * 2.0

    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    ledger.transfer(
        "within_apply_overdraft_tolerance",
        debits=(
            MaterialLot(
                "process.cleaned_melt",
                {"SiO2": 1.0 + within_extra_kg},
            ),
        ),
        credits=(
            MaterialLot(
                "process.overhead_gas",
                {"SiO2": 1.0 + within_extra_kg},
            ),
        ),
    )

    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    with pytest.raises(OverdraftError):
        ledger.transfer(
            "beyond_apply_overdraft_tolerance",
            debits=(
                MaterialLot(
                    "process.cleaned_melt",
                    {"SiO2": 1.0 + beyond_extra_kg},
                ),
            ),
            credits=(
                MaterialLot(
                    "process.overhead_gas",
                    {"SiO2": 1.0 + beyond_extra_kg},
                ),
            ),
        )

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    _commit(
        ledger,
        LedgerTransitionProposal(
            debits={"process.cleaned_melt": {"SiO2": 1.0 + within_extra_mol}},
            credits={"process.overhead_gas": {"SiO2": 1.0 + within_extra_mol}},
            reason="within_kernel_overdraft_tolerance",
        ),
    )

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    with pytest.raises(ProposalRejected):
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 1.0 + beyond_extra_mol}},
                credits={"process.overhead_gas": {"SiO2": 1.0 + beyond_extra_mol}},
                reason="beyond_kernel_overdraft_tolerance",
            ),
        )


def test_mass_tolerance_boundary_on_apply() -> None:
    ledger = AtomLedger(atom_tolerance_mol=1e9)
    ledger.load_external("process.cleaned_melt", {"H2O": 2.0}, material_origin="feedstock")
    ledger.apply(
        LedgerTransition(
            "within_mass_tolerance",
            debits=(MaterialLot("process.cleaned_melt", {"H2O": 1.0}),),
            credits=(
                MaterialLot(
                    "process.overhead_gas",
                    {"H2O": 1.0 - DEFAULT_MASS_TOLERANCE_KG * 0.5},
                ),
            ),
        )
    )

    ledger = AtomLedger(atom_tolerance_mol=1e9)
    ledger.load_external("process.cleaned_melt", {"H2O": 2.0}, material_origin="feedstock")
    with pytest.raises(UnbalancedTransitionError, match="does not conserve mass"):
        ledger.apply(
            LedgerTransition(
                "beyond_mass_tolerance",
                debits=(MaterialLot("process.cleaned_melt", {"H2O": 1.0}),),
                credits=(
                    MaterialLot(
                        "process.overhead_gas",
                        {"H2O": 1.0 - DEFAULT_MASS_TOLERANCE_KG * 2.0},
                    ),
                ),
            )
        )

    # The same small excess is refused: its atoms have no source, so the
    # origin book cannot attribute them, whatever the mass tolerance says.
    ledger = AtomLedger(atom_tolerance_mol=1e9)
    ledger.load_external("process.cleaned_melt", {"H2O": 2.0}, material_origin="feedstock")
    with pytest.raises(OriginUnresolvedError, match="exceeds same-species debits"):
        ledger.apply(
            LedgerTransition(
                "excess_within_mass_tolerance",
                debits=(MaterialLot("process.cleaned_melt", {"H2O": 1.0}),),
                credits=(
                    MaterialLot(
                        "process.overhead_gas",
                        {"H2O": 1.0 + DEFAULT_MASS_TOLERANCE_KG * 0.5},
                    ),
                ),
            )
        )

def test_element_atom_drift_reports_accepted_sub_tolerance_residual() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"Si": 2.0}, material_origin="feedstock")
    residual_mol_atoms = 0.5e-6

    ledger.apply(
        LedgerTransition(
            "sub_tolerance_si_fault",
            debits=(ledger.debit_mol("process.cleaned_melt", {"Si": 1.0}),),
            credits=(
                ledger.credit_mol(
                    "process.overhead_gas",
                    {"Si": 1.0 - residual_mol_atoms},
                ),
            ),
        )
    )

    report = ledger.close_report()
    drift = report["element_atom_drift"]
    assert report["balanced"] is True
    assert drift["accepted_transition_residual_mol_atoms"]["Si"] == pytest.approx(
        -residual_mol_atoms
    )
    assert drift["whole_run_boundary_residual_mol_atoms"]["Si"] == pytest.approx(
        -residual_mol_atoms
    )


def test_element_atom_drift_boundary_catches_pretransition_discard() -> None:
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"Si": 2.0}, material_origin="feedstock")
    residual_mol_atoms = 0.5e-6

    # Deliberate corruption models material discarded before a transition exists.
    ledger._balances["process.cleaned_melt"]["Si"] -= residual_mol_atoms

    drift = ledger.close_report()["element_atom_drift"]
    assert drift["accepted_transition_residual_mol_atoms"]["Si"] == 0.0
    assert drift["whole_run_boundary_residual_mol_atoms"]["Si"] == pytest.approx(
        -residual_mol_atoms
    )


def test_balanced_transition_retains_sub_tolerance_remainder_without_mass_loss() -> None:
    ledger = AtomLedger()
    initial_kg = 1.0e-8
    remainder_kg = 8.854e-15
    moved_kg = initial_kg - remainder_kg
    ledger.load_external("process.overhead_gas", {"Cr": initial_kg}, material_origin="feedstock")

    ledger.move(
        "synthetic_condense_Cr",
        "process.overhead_gas",
        "process.condensation_train",
        {"Cr": moved_kg},
    )

    assert ledger.kg_by_account("process.overhead_gas")["Cr"] == pytest.approx(
        remainder_kg,
        rel=1.0e-9,
        abs=0.0,
    )
    assert math.fsum(ledger.total_kg_by_account().values()) == initial_kg
    assert ledger.close_report()["element_atom_drift"][
        "whole_run_boundary_residual_mol_atoms"
    ]["Cr"] == 0.0


def test_full_reaction_debit_absorbs_kg_mol_rounding_only() -> None:
    def convert(excess: float) -> AtomLedger:
        ledger = AtomLedger()
        stored = 26.287038277970638
        ledger.load_external_mol(
            "process.stage0_foulant", {"NaCl": stored}, material_origin="feedstock",
        )
        drawn = stored * (1.0 + excess)
        _commit(
            ledger,
            LedgerTransitionProposal(
                debits={"process.stage0_foulant": {"NaCl": drawn}},
                credits={"terminal.offgas": {"Na2Cl2": drawn / 2.0}},
                reason="full_salt_evaporation",
            ),
        )
        return ledger

    for excess in (0.0, 2.7e-16, 4.0e-14):
        ledger = convert(excess)
        assert ledger.mol_by_account("process.stage0_foulant").get("NaCl", 0.0) == 0.0
        assert ledger.mol_by_account("terminal.offgas")["Na2Cl2"] == pytest.approx(
            26.287038277970638 / 2.0, rel=1e-13
        )
    with pytest.raises(ProposalRejected, match="insufficient available"):
        convert(6.0e-13)


def test_full_reaction_debit_in_two_lots_does_not_overdraw() -> None:
    # Scaled to the stock, these two parts still sum one ulp above it.
    stored, parts = 5.357430805416713, (4.32316824923875, 1.0342625561779841)
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.stage0_foulant", {"NaCl": stored}, material_origin="feedstock",
    )
    assert math.fsum(parts) > stored
    ledger.apply(LedgerTransition(
        "two_lot_salt_evaporation",
        debits=tuple(
            ledger.debit_mol("process.stage0_foulant", {"NaCl": part}) for part in parts
        ),
        credits=(ledger.credit_mol(
            "terminal.offgas", {"Na2Cl2": math.fsum(parts) / 2.0}),),
    ))
    left = ledger.mol_by_account("process.stage0_foulant").get("NaCl", 0.0)
    assert 0.0 <= left <= 2 * math.ulp(stored)


def test_small_account_relative_overdraft_is_not_hidden_by_display_floor() -> None:
    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"SiO2": 1.1e-12}, material_origin="feedstock")

    with pytest.raises(OverdraftError):
        ledger.move(
            "small_account_overdraft",
            "process.cleaned_melt",
            "terminal.slag",
            {"SiO2": 2.0e-12},
        )

    assert ledger.kg_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        1.1e-12,
        rel=1.0e-12,
        abs=0.0,
    )


def test_projection_clamp_boundary_uses_relative_scale_with_absolute_floor() -> None:
    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    tolerance_kg = ledger._projection_tolerance_kg(
        "process.cleaned_melt",
        "SiO2",
    )
    assert tolerance_kg == 1.0e-12

    mol_per_kg = (
        ledger.mol_by_account("process.cleaned_melt")["SiO2"]
        / ledger.kg_by_account("process.cleaned_melt")["SiO2"]
    )
    ledger._balances["process.cleaned_melt"]["SiO2"] = (
        -math.nextafter(tolerance_kg, 0.0) * mol_per_kg
    )
    assert ledger.project_account_kg("process.cleaned_melt") == {}

    ledger._balances["process.cleaned_melt"]["SiO2"] = (
        -math.nextafter(tolerance_kg, math.inf) * mol_per_kg
    )
    with pytest.raises(AccountingError, match="negative outward mass"):
        ledger.project_account_kg("process.cleaned_melt")


@pytest.mark.parametrize("signed_mol", [-1.1e-16, 1.1e-16, 0.0, 1.0])
def test_physical_supply_projection_preserves_signed_accounting(signed_mol):
    ledger = AtomLedger()
    ledger._balances["process.overhead_gas"] = {"Na": signed_mol}
    physical = ledger.physical_mol_by_account("process.overhead_gas")
    expected = 1.0 if signed_mol == 1.0 else 0.0
    assert physical == {"Na": expected}
    assert ledger.mol_by_account("process.overhead_gas") == {"Na": signed_mol}
    diagnostic = ledger.last_physical_mol_projection["roundoff_projected_mol"]
    if signed_mol and expected == 0.0:
        assert diagnostic["Na"]["signed_mol"] == signed_mol
        assert diagnostic["Na"]["physical_mol"] == 0.0
    else:
        assert diagnostic == {}


def test_physical_supply_projection_uses_owner_tolerance_and_refuses_below_it():
    ledger = AtomLedger()
    account = "process.overhead_gas"
    ledger._balances[account] = {"Na": -1.1e-16}
    ledger.physical_mol_by_account(account)
    tolerance = ledger.last_physical_mol_projection[
        "roundoff_projected_mol"]["Na"]["tolerance_mol"]
    for value in (-tolerance, tolerance):
        ledger._balances[account]["Na"] = value
        assert ledger.physical_mol_by_account(account) == {"Na": 0.0}
    value = math.nextafter(tolerance, math.inf)
    ledger._balances[account]["Na"] = value
    assert ledger.physical_mol_by_account(account)["Na"].hex() == value.hex()
    ledger._balances[account]["Na"] = -value
    with pytest.raises(AccountingError, match="negative physical supply"):
        ledger.physical_mol_by_account(account)


def test_policy_mapping_rejects_embedded_account_mismatch_before_mutation() -> None:
    ledger = _strict_ledger()

    with pytest.raises(AccountingError, match="does not match key"):
        ledger.set_account_policy(
            "process.cleaned_melt",
            {
                "account": "reservoir.reagent.K",
                "allow_negative": True,
                "credit_limit_kg_by_species": {"SiO2": 1.0},
            },
        )

    assert ledger.account_policy("process.cleaned_melt") == AccountPolicy.normal(
        "process.cleaned_melt"
    )


@pytest.mark.parametrize(
    "field",
    ["mass_tolerance_kg", "atom_tolerance_mol", "relative_tolerance"],
)
@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan, -1.0])
def test_ledger_rejects_nonfinite_or_negative_tolerances(
    field: str,
    value: float,
) -> None:
    with pytest.raises(AccountingError, match="finite and non-negative"):
        AtomLedger(**{field: value})


def test_default_tolerances_cannot_admit_hydrogen_to_oxygen_conversion() -> None:
    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"H2": 1.0}, material_origin="feedstock")

    # Equal mass does not conserve elements: H2 contributes only H atoms,
    # while O2 contributes only O atoms, so neither elemental total cancels.
    with pytest.raises(UnbalancedTransitionError, match="does not conserve atoms"):
        ledger.move(
            "h2_to_o2",
            "process.cleaned_melt",
            "process.overhead_gas",
            {"H2": 1.0},
            credit_species_kg={"O2": 1.0},
        )


def test_failed_policy_replacement_restores_previous_reservoir_policy() -> None:
    account = "reservoir.reagent.K"
    original = AccountPolicy.reservoir(account, {"K": 1.0})
    ledger = _strict_ledger(account_policies={account: original})
    ledger.move(
        "borrow_k",
        account,
        "process.cleaned_melt",
        {"K": 0.5},
    )

    with pytest.raises(OverdraftError):
        ledger.set_account_policy(account, AccountPolicy.normal(account))

    assert ledger.account_policy(account) == original
    assert ledger.assert_balanced()


def test_explicit_empty_move_credit_is_not_replaced_by_debit_species() -> None:
    ledger = AtomLedger()
    ledger.load_external("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")

    with pytest.raises(UnbalancedTransitionError):
        ledger.move(
            "empty_products",
            "process.cleaned_melt",
            "process.overhead_gas",
            {"SiO2": 0.5},
            credit_species_kg={},
        )

    assert ledger.transitions == ()
    assert ledger.kg_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(1.0)
