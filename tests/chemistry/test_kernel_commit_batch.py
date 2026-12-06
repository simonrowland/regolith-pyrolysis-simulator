"""Kernel invariant: the ChemistryKernel commit chokepoints
(:meth:`commit_batch` and :meth:`commit_validated_transition`) are the
only writers into the AtomLedger.

The kernel never exposes the :class:`AtomLedger` to providers.  The
provider ABC carries no ledger reference, the
:class:`IntentRequest` DTO does not expose the ledger, and providers
have no transitive route to it.  This test file proves those holes are
plugged at the API level.

It also exercises the positive path: a well-formed proposal that goes
through :meth:`commit_batch` actually lands in the ledger.
"""

from __future__ import annotations

import inspect
import json
import math
import pickle

import pytest

import simulator.chemistry.kernel.planner as planner_module
from simulator.accounting.ledger import AtomLedger, LedgerTransition
from simulator.accounting.lots import MaterialLot
from simulator.chemistry.kernel import (
    AccountFilterViolation,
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
    ProviderUnavailableError,
    UnauthorizedIntentError,
)
from simulator.condensation import CondensationRouteResult, draw_overhead_oxygen


def test_provider_abc_does_not_accept_ledger_reference():
    """A :class:`ChemistryProvider` has no ledger field or method."""

    members = dict(inspect.getmembers(ChemistryProvider))
    public_names = {
        name for name in members if not name.startswith("_")
    }
    for forbidden in ("ledger", "atom_ledger", "commit", "commit_batch", "apply"):
        assert forbidden not in public_names, (
            f"ChemistryProvider exposes forbidden attribute {forbidden!r}"
        )


def test_intent_request_does_not_expose_ledger_reference():
    """The request DTO carries only a filtered view, not the ledger."""

    fields = {f for f in IntentRequest.__dataclass_fields__}
    for forbidden in ("ledger", "atom_ledger"):
        assert forbidden not in fields, (
            f"IntentRequest exposes forbidden field {forbidden!r}"
        )


def test_provider_can_only_reach_ledger_via_kernel_commit_batch():
    """Walk the public API surface and confirm there is no provider->ledger path.

    Every public method of :class:`ChemistryProvider` returns either an
    :class:`IntentResult` or its :class:`CapabilityProfile`.  There is
    no setter or getter for a ledger reference, no callback hook, and
    no other route into the kernel's writable path.  This is a
    structural assertion -- if someone adds such a path in the future,
    this test will trip.
    """

    public_provider_methods = {
        name for name, obj in inspect.getmembers(ChemistryProvider)
        if not name.startswith("_") and callable(obj)
    }
    # Whitelist of methods/attrs the provider ABC may carry.
    allowed = {"capability_profile", "dispatch", "emits_ledger_transition", "name"}
    extras = public_provider_methods - allowed
    assert extras == set(), (
        f"ChemistryProvider has unexpected public members: {sorted(extras)}; "
        f"a new public surface needs review for ledger-leak risk"
    )


# ---------------------------------------------------------------------------
# Positive path: commit_batch applies the proposal to the ledger.


class _CommitProvider(ChemistryProvider):
    name = "commit_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id="commit_provider",
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 0.25}},
                credits={"process.overhead_gas": {"SiO2": 0.25}},
                reason="evap_step",
            ),
            control_audit=None,
            diagnostic={},
            warnings=(),
        )


class _OverheadO2TransferProvider(ChemistryProvider):
    name = "overhead_o2_transfer_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            declared_accounts=frozenset({
                "process.overhead_gas", "process.condensation_train",
            }),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        amount = float(request.control_inputs["o2_debit_mol"])
        species = str(request.control_inputs["species"])
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=LedgerTransitionProposal(
                debits={"process.overhead_gas": {"O2": amount}},
                credits={"process.condensation_train": {"O2": amount}},
                reason=f"evaporate_{species}",
            ),
            diagnostic={},
        )


class _UnavailableCommitProvider(_CommitProvider):
    name = "unavailable_commit_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset(
                {ChemistryIntent.EVAPORATION_TRANSITION}
            ),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        raise ProviderUnavailableError("authoritative provider unavailable")


class _UnavailableStatusCommitProvider(_CommitProvider):
    name = "unavailable_status_commit_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset(
                {ChemistryIntent.EVAPORATION_TRANSITION}
            ),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=request.intent,
            status="unavailable",
            transition=None,
        )


class _FallbackCommitProvider(_CommitProvider):
    name = "fallback_commit_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset(
                {ChemistryIntent.EVAPORATION_TRANSITION}
            ),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.condensation_train"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 0.25}},
                credits={"process.condensation_train": {"SiO2": 0.25}},
                reason="fallback_evap_step",
            ),
        )


class _ShadowCommitProvider(_CommitProvider):
    name = "shadow_commit_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset(),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=LedgerTransitionProposal(
                debits={"process.cleaned_melt": {"SiO2": 0.25}},
                credits={"process.overhead_gas": {"SiO2": 0.25}},
                reason="shadow_evap_step",
            ),
        )


class _RuntimeDriftProvider(_CommitProvider):
    name = "runtime_drift_provider"

    def __init__(self) -> None:
        self.drop_capability = False
        self.dispatch_calls = 0

    def capability_profile(self) -> CapabilityProfile:
        intents = (
            frozenset()
            if self.drop_capability
            else frozenset({ChemistryIntent.EVAPORATION_TRANSITION})
        )
        return CapabilityProfile(
            provider_id=self.name,
            intents=intents,
            is_authoritative_for=intents,
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        self.dispatch_calls += 1
        return super().dispatch(request)


class _AccountDriftProvider(_CommitProvider):
    name = "account_drift_provider"

    def __init__(self) -> None:
        self.drop_output_account = False

    def capability_profile(self) -> CapabilityProfile:
        accounts = (
            frozenset({"process.cleaned_melt"})
            if self.drop_output_account
            else frozenset({"process.cleaned_melt", "process.overhead_gas"})
        )
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
            is_authoritative_for=frozenset(
                {ChemistryIntent.EVAPORATION_TRANSITION}
            ),
            declared_accounts=accounts,
        )


class _BackendEquilibriumProvider(ChemistryProvider):
    name = "backend_equilibrium_provider"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id=self.name,
            intents=frozenset({ChemistryIntent.BACKEND_EQUILIBRIUM}),
            is_authoritative_for=frozenset({
                ChemistryIntent.BACKEND_EQUILIBRIUM
            }),
            declared_accounts=frozenset(
                {"process.cleaned_melt", "process.overhead_gas"}
            ),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=ChemistryIntent.BACKEND_EQUILIBRIUM,
            status="unsupported",
        )


def _dispatch_commit_proposal(kernel: ChemistryKernel) -> LedgerTransitionProposal:
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None
    return result.transition


def _commit_test_kernel():
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock"
    )
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    proposal = _dispatch_commit_proposal(kernel)
    transition = LedgerTransition(name="no_op", debits=(), credits=())
    return kernel, proposal, transition


@pytest.mark.parametrize(
    "site", ("commit_batch.atom_balance", "commit_batch.apply",
             "commit_validated.atom_balance", "commit_validated.apply"),
)
def test_commit_kernel_errors_propagate_instead_of_becoming_proposal_rejections(
    monkeypatch, site,
):
    kernel, proposal, transition = _commit_test_kernel()
    if site.endswith("atom_balance"):
        monkeypatch.setattr(
            planner_module,
            "validate_atom_balance",
            lambda *_args: (_ for _ in ()).throw(KeyError(f"local bug at {site}")),
        )
    else:
        monkeypatch.setattr(
            kernel._ledger,
            "apply",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                KeyError(f"local bug at {site}")
            ),
        )

    with pytest.raises(KeyError, match=f"local bug at {site}"):
        if site.startswith("commit_batch"):
            kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, proposal)
        else:
            kernel.commit_validated_transition(
                ChemistryIntent.EVAPORATION_TRANSITION, transition
            )


def test_commit_batch_is_sole_writer_and_applies_transition():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})

    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None
    # Before commit_batch -- ledger unchanged.
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        1.0, rel=1e-9
    )
    assert "process.overhead_gas" not in ledger.mol_by_account()

    transition = kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION, result.transition
    )
    assert transition is not None

    # After commit_batch -- ledger reflects the transition.
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        0.75, rel=1e-9
    )
    assert ledger.mol_by_account("process.overhead_gas")["SiO2"] == pytest.approx(
        0.25, rel=1e-9
    )
    ledger.assert_balanced()


def test_commit_batch_uses_exact_remainder_for_final_o2_consumer():
    available_mol = 5.845676265102976e-10
    draw = draw_overhead_oxygen(
        {
            "CrO2": 4.686113151160854e-8,
            "CrO3": 1.1595631139421232e-8,
        },
        available_mol,
    )
    assert draw.status == "ok"
    assert draw.factor < 1.0
    assert math.fsum(draw.committed_mol_by_key.values()) == available_mol
    consumers = [
        {
            "consumer": "oxidative_evaporation",
            "species": species,
            "reserved_mol": draw.committed_mol_by_key[species],
        }
        for species in ("CrO2", "CrO3")
    ]
    supply_flag = {**draw.flag, "consumers": consumers}

    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": available_mol},
        material_origin="reagent",
    )
    registry = ProviderRegistry()
    registry.register(
        _OverheadO2TransferProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    boundary_o_before = ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ].get("O", 0.0)
    first = "CrO2"
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": first,
            "o2_debit_mol": draw.committed_mol_by_key[first],
        },
    )
    first_transition = kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        result.transition,
        transition_meta={"flags": (supply_flag,)},
    )
    first_debit_mol = math.fsum(
        lot.species_moles_for(ledger.registry).get("O2", 0.0)
        for lot in first_transition.debits
        if lot.account == "process.overhead_gas"
    )

    second = "CrO3"
    precommit_balance = ledger.mol_by_account("process.overhead_gas")["O2"]
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": second,
            "o2_debit_mol": draw.committed_mol_by_key[second],
        },
    )
    final_transition = kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        result.transition,
        transition_meta={"flags": (supply_flag,)},
    )

    balance = ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    assert balance == 0.0
    assert balance >= 0.0
    final_debit_mol = math.fsum(
        lot.species_moles_for(ledger.registry).get("O2", 0.0)
        for lot in final_transition.debits
        if lot.account == "process.overhead_gas"
    )
    final_credit_mol = math.fsum(
        lot.species_moles_for(ledger.registry).get("O2", 0.0)
        for lot in final_transition.credits
        if lot.account == "process.condensation_train"
    )
    assert final_debit_mol == precommit_balance
    assert final_credit_mol == precommit_balance
    lot_balance = math.fsum((
        available_mol,
        -first_debit_mol,
        -final_debit_mol,
    ))
    assert balance == lot_balance
    boundary_o_after = ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ].get("O", 0.0)
    assert boundary_o_after == boundary_o_before
    ledger.assert_balanced()

    route = CondensationRouteResult()
    object.__setattr__(route, "overhead_o2_reservation", {
        "status": "ok",
        "available_mol": available_mol,
        "o2_supply_flag": supply_flag,
        "f": draw.factor,
        "remaining_net_demand_mol": 0.0,
        "consumers": consumers,
        "submitted_o2_debit_mol_by_species": {},
        "submitted_evaporation_o2_debit_mol_by_species": {},
        "evaporation_demand_mol_by_species": {},
        "committed_evaporation_species": ("CrO2", "CrO3"),
        "committed_condensation_species": (),
    })
    zero_demand = route.reserve_overhead_oxygen(balance)
    assert zero_demand["status"] == "ok"
    assert zero_demand["f"] == draw.factor
    assert "o2_roundoff_flag" not in zero_demand


def test_commit_batch_ratio_first_scaling_hits_live_o2_remainder():
    net_o2_debit_mol = 1.3642420526593924e-12
    available_mol = 1.3642420526593926e-12
    assert (
        net_o2_debit_mol * (available_mol / net_o2_debit_mol)
        == 1.3642420526593928e-12
    )

    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": available_mol},
        material_origin="reagent",
    )
    registry = ProviderRegistry()
    registry.register(
        _OverheadO2TransferProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    boundary_o_before = ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ].get("O", 0.0)
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "CrO3",
            "o2_debit_mol": net_o2_debit_mol,
        },
    )
    assert result.transition is not None
    supply_flag = {
        "code": "overhead_o2_supply_limited",
        "f": 0.5,
        "available_mol": available_mol,
        "consumers": [{
            "consumer": "oxidative_evaporation",
            "species": "CrO3",
            "reserved_mol": net_o2_debit_mol,
        }],
    }

    precommit_balance = ledger.mol_by_account("process.overhead_gas")["O2"]
    assert precommit_balance == available_mol
    committed = kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        result.transition,
        transition_meta={"flags": (supply_flag,)},
    )
    committed_debit_mol = math.fsum(
        lot.species_moles_for(ledger.registry).get("O2", 0.0)
        for lot in committed.debits
        if lot.account == "process.overhead_gas"
    )
    balance = ledger.mol_by_account("process.overhead_gas").get("O2", 0.0)
    assert committed_debit_mol == precommit_balance
    assert balance == 0.0

    boundary_o_after = ledger.element_atom_drift_report()[
        "whole_run_boundary_residual_mol_atoms"
    ].get("O", 0.0)
    assert boundary_o_after == boundary_o_before
    ledger.assert_balanced()

    zero_demand = CondensationRouteResult().reserve_overhead_oxygen(balance)
    assert zero_demand["status"] == "ok"


def test_fresh_zero_overhead_o2_reservation_uses_factor_one():
    zero_demand = CondensationRouteResult().reserve_overhead_oxygen(0.0)
    assert zero_demand["status"] == "ok"
    assert zero_demand["f"] == 1.0


def test_commit_batch_keeps_overdraw_beyond_reserved_vector_negative():
    available_mol = 5.845676265102976e-10
    draw = draw_overhead_oxygen(
        {
            "CrO2": 4.686113151160854e-8,
            "CrO3": 1.1595631139421232e-8,
        },
        available_mol,
    )
    consumers = [
        {
            "consumer": "oxidative_evaporation",
            "species": species,
            "reserved_mol": draw.committed_mol_by_key[species],
        }
        for species in ("CrO2", "CrO3")
    ]
    supply_flag = {**draw.flag, "consumers": consumers}

    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": available_mol},
        material_origin="reagent",
    )
    registry = ProviderRegistry()
    registry.register(
        _OverheadO2TransferProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    first = "CrO2"
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": first,
            "o2_debit_mol": draw.committed_mol_by_key[first],
        },
    )
    kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        result.transition,
        transition_meta={"flags": (supply_flag,)},
    )

    second = "CrO3"
    extra_mol = 1.0e-12 * available_mol
    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": second,
            "o2_debit_mol": draw.committed_mol_by_key[second] + extra_mol,
        },
    )
    kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        result.transition,
        transition_meta={"flags": (supply_flag,)},
    )

    balance = ledger.mol_by_account("process.overhead_gas")["O2"]
    assert balance < 0.0
    assert -balance > 0.9 * extra_mol
    refused = CondensationRouteResult().reserve_overhead_oxygen(balance)
    assert refused["status"] == "invalid"
    assert refused["reason"] == "invalid_overhead_o2_balance"


def test_fallback_proposal_commits_against_its_bound_provider_profile():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 0.25}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(
        _UnavailableCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    registry.register(
        _FallbackCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
        fallback=True,
    )
    kernel = ChemistryKernel(
        ledger,
        registry,
        species_formula_registry={},
        allow_fallback_intents=frozenset(
            {ChemistryIntent.EVAPORATION_TRANSITION}
        ),
    )

    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None
    assert result.diagnostic["kernel_fallback_used"] == "fallback_commit_provider"

    kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, result.transition)

    assert ledger.mol_by_account("process.condensation_train")[
        "SiO2"
    ] == pytest.approx(0.25)
    with pytest.raises(ProposalRejected, match="insufficient available"):
        kernel.commit_batch(
            ChemistryIntent.EVAPORATION_TRANSITION,
            result.transition,
        )


@pytest.mark.parametrize(
    ("request_kind", "requested_provider", "reason"),
    [
        (
            "missing",
            "none",
            "no_authoritative_provider",
        ),
        (
            "status",
            "unavailable_status_commit_provider",
            "authoritative_status_unavailable",
        ),
        (
            "exception",
            "unavailable_commit_provider",
            "authoritative_provider_unavailable_error",
        ),
    ],
    ids=("no-primary", "unavailable-status", "unavailable-error"),
)
def test_fallback_diagnostic_names_requested_provider_and_reason(
    request_kind, requested_provider, reason
):
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.cleaned_melt", {"SiO2": 0.25}, material_origin="feedstock"
    )
    registry = ProviderRegistry()
    if request_kind == "status":
        registry.register(
            _UnavailableStatusCommitProvider(),
            [ChemistryIntent.EVAPORATION_TRANSITION],
        )
    elif request_kind == "exception":
        registry.register(
            _UnavailableCommitProvider(),
            [ChemistryIntent.EVAPORATION_TRANSITION],
        )
    registry.register(
        _FallbackCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
        fallback=True,
    )
    kernel = ChemistryKernel(
        ledger,
        registry,
        species_formula_registry={},
        allow_fallback_intents=frozenset(
            {ChemistryIntent.EVAPORATION_TRANSITION}
        ),
    )

    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None
    assert result.transition.credits == {
        "process.condensation_train": {"SiO2": 0.25}
    }
    kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, result.transition)
    assert ledger.mol_by_account("process.condensation_train")["SiO2"] == pytest.approx(
        0.25
    )
    assert result.diagnostic == {
        "kernel_fallback_used": "fallback_commit_provider",
        "kernel_fallback_requested_provider": requested_provider,
        "kernel_fallback_reason": reason,
    }


def test_off_path_proposal_cannot_borrow_fallback_account_authority():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(
        _UnavailableCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
    )
    registry.register(
        _FallbackCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
        fallback=True,
    )
    kernel = ChemistryKernel(
        ledger,
        registry,
        species_formula_registry={},
        allow_fallback_intents=frozenset(
            {ChemistryIntent.EVAPORATION_TRANSITION}
        ),
    )
    off_path = LedgerTransitionProposal(
        debits={"process.cleaned_melt": {"SiO2": 0.25}},
        credits={"process.condensation_train": {"SiO2": 0.25}},
        reason="unbound_fallback_shape",
    )

    with pytest.raises(UnauthorizedIntentError, match="not produced"):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, off_path)


def test_shadow_trace_proposal_cannot_borrow_authoritative_commit_slot():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    registry.register(
        _ShadowCommitProvider(),
        [ChemistryIntent.EVAPORATION_TRANSITION],
        shadow=True,
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})

    result = kernel.dispatch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        temperature_C=1500.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None
    shadow_record = next(
        record for record in kernel.planner.shadow_trace
        if record.get("event") == "shadow_dispatch"
    )
    shadow_transition = shadow_record["result"].transition
    assert shadow_transition is not None

    with pytest.raises(UnauthorizedIntentError, match="not produced"):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, shadow_transition)

    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(1.0)
    assert "process.overhead_gas" not in ledger.mol_by_account()


def test_commit_materialization_retains_exact_mol_provenance():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    proposal = _dispatch_commit_proposal(kernel)

    transition = kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, proposal)

    report = ledger.close_report()
    json.dumps(report)
    debit = report["transitions"][-1]["debits"][0]
    assert type(debit["species_mol"]) is dict
    assert type(debit["meta"]) is dict
    assert type(debit["meta"]["species_mol"]) is dict
    assert debit["species_mol"] == {"SiO2": pytest.approx(0.25)}
    assert debit["meta"]["amount_basis"] == "mol"
    assert debit["meta"]["species_mol"] == {"SiO2": pytest.approx(0.25)}
    with pytest.raises(TypeError, match="metadata is immutable"):
        transition.debits[0].meta["species_mol"]["SiO2"] = 0.2


def test_committed_nested_metadata_is_detached_and_immutable():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    provenance = {"provider": "original", "sources": ["source-a"]}
    transition_meta = {"provenance": provenance}
    proposal = _dispatch_commit_proposal(kernel)

    transition = kernel.commit_batch(
        ChemistryIntent.EVAPORATION_TRANSITION,
        proposal,
        transition_meta=transition_meta,
    )
    provenance["provider"] = "mutated"
    provenance["sources"].append("source-b")

    report = ledger.close_report()
    json.dumps(report)
    reported = report["transitions"][-1]["debits"][0]["meta"]["provenance"]
    assert type(reported) is dict
    assert type(reported["sources"]) is list
    assert reported == {"provider": "original", "sources": ["source-a"]}

    committed = transition.debits[0].meta["provenance"]
    assert committed == {"provider": "original", "sources": ("source-a",)}
    with pytest.raises(TypeError, match="metadata is immutable"):
        committed["provider"] = "direct mutation"
    with pytest.raises(TypeError):
        dict.__setitem__(committed, "provider", "descriptor bypass")
    assert committed == {"provider": "original", "sources": ("source-a",)}


def test_committed_material_lot_pickle_round_trip_preserves_immutability():
    lot = MaterialLot(
        "process.cleaned_melt",
        {"SiO2": 0.1},
        source="provider",
        meta={"provenance": {"sources": ["source-a"]}},
    )

    restored = pickle.loads(pickle.dumps(lot))

    assert restored == lot
    assert restored.meta == {"provenance": {"sources": ("source-a",)}}
    with pytest.raises(TypeError, match="metadata is immutable"):
        restored.meta["provenance"]["sources"] = ("source-b",)
    with pytest.raises(TypeError):
        restored.species_kg["SiO2"] = 0.2


def test_runtime_capability_drift_rejects_before_provider_invocation():
    provider = _RuntimeDriftProvider()
    registry = ProviderRegistry()
    registry.register(provider, [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(AtomLedger(), registry, species_formula_registry={})
    provider.drop_capability = True

    with pytest.raises(UnauthorizedIntentError, match="no longer declares dispatch"):
        kernel.dispatch(
            ChemistryIntent.EVAPORATION_TRANSITION,
            temperature_C=1500.0,
            pressure_bar=1e-6,
        )

    assert provider.dispatch_calls == 0


def test_commit_validated_transition_preserves_original_transition_identity():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"FeO": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(
        _BackendEquilibriumProvider(),
        [ChemistryIntent.BACKEND_EQUILIBRIUM],
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    transition = LedgerTransition(
        name="factsage_equilibrium_phase_update",
        debits=(ledger.debit_mol("process.cleaned_melt", {"FeO": 1.0}),),
        credits=(
            ledger.credit_mol(
                "process.cleaned_melt",
                {"Fe": 1.0},
                source="FactSAGE equilibrium",
                meta={"amount_basis": "mol", "species_mol": {"Fe": 1.0}},
            ),
            ledger.credit_mol(
                "process.overhead_gas",
                {"O2": 0.5},
                source="FactSAGE equilibrium",
                meta={"amount_basis": "mol", "species_mol": {"O2": 0.5}},
            ),
        ),
        reason="FactSAGE equilibrium phase species projected into AtomLedger",
    )

    applied = kernel.commit_validated_transition(
        ChemistryIntent.BACKEND_EQUILIBRIUM,
        transition,
    )

    assert applied == transition
    assert ledger.transitions[-1] == transition
    assert ledger.mol_by_account("process.cleaned_melt")["Fe"] == pytest.approx(1.0)
    assert ledger.mol_by_account("process.overhead_gas")["O2"] == pytest.approx(0.5)


def test_commit_validated_transition_aggregates_duplicate_account_lots():
    ledger = AtomLedger()
    ledger.load_external_mol(
        "process.cleaned_melt",
        {"FeO": 1.0, "SiO2": 1.0},
        material_origin="feedstock",
    )
    registry = ProviderRegistry()
    registry.register(
        _BackendEquilibriumProvider(),
        [ChemistryIntent.BACKEND_EQUILIBRIUM],
    )
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    transition = LedgerTransition(
        name="factsage_equilibrium_phase_update",
        debits=(
            ledger.debit_mol("process.cleaned_melt", {"FeO": 1.0}),
            ledger.debit_mol("process.cleaned_melt", {"SiO2": 1.0}),
        ),
        credits=(
            ledger.credit_mol(
                "process.overhead_gas",
                {"FeO": 1.0, "SiO2": 1.0},
                source="FactSAGE equilibrium",
                meta={
                    "amount_basis": "mol",
                    "species_mol": {"FeO": 1.0, "SiO2": 1.0},
                },
            ),
        ),
        reason="FactSAGE duplicate account lots projected into AtomLedger",
    )
    transition.validate_conservation()

    applied = kernel.commit_validated_transition(
        ChemistryIntent.BACKEND_EQUILIBRIUM,
        transition,
    )

    assert applied == transition
    assert ledger.mol_by_account("process.cleaned_melt") == {}
    assert ledger.mol_by_account("process.overhead_gas")["FeO"] == pytest.approx(1.0)
    assert ledger.mol_by_account("process.overhead_gas")["SiO2"] == pytest.approx(1.0)


def test_commit_batch_rejects_unbound_unbalanced_proposal_before_mutation():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})

    bad = LedgerTransitionProposal(
        debits={"process.cleaned_melt": {"SiO2": 1.0}},
        credits={"process.overhead_gas": {"SiO2": 0.5}},
        reason="bad",
    )
    with pytest.raises(UnauthorizedIntentError, match="not produced"):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, bad)
    # Ledger must be untouched.
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        1.0, rel=1e-9
    )


def test_commit_batch_propagates_overdraft_as_proposal_rejected():
    """Pulling more material than the account holds raises ProposalRejected."""

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 0.1}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})

    overdraft = _dispatch_commit_proposal(kernel)
    with pytest.raises(ProposalRejected):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, overdraft)
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        0.1, rel=1e-9
    )


# ---------------------------------------------------------------------------
# Defence-in-depth: commit_batch re-validates intent authority and the
# account filter against the registry's authoritative provider, NOT just
# atom balance.  These tests exercise the off-dispatch path -- a hand-
# built proposal submitted directly to commit_batch must not bypass the
# gates dispatch() runs.


def test_commit_batch_rechecks_account_filter_against_current_profile():
    """Commit-time account filtering still catches post-dispatch drift."""

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    provider = _AccountDriftProvider()
    registry.register(provider, [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    proposal = _dispatch_commit_proposal(kernel)
    provider.drop_output_account = True

    with pytest.raises(AccountFilterViolation):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, proposal)
    # Ledger untouched.
    assert "process.overhead_gas" not in ledger.mol_by_account()
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        1.0, rel=1e-9
    )


class _LiquidusOnlyProvider(ChemistryProvider):
    """Authoritative for SILICATE_LIQUIDUS, NOT for EVAPORATION_TRANSITION."""

    name = "liquidus_only"

    def capability_profile(self) -> CapabilityProfile:
        return CapabilityProfile(
            provider_id="liquidus_only",
            intents=frozenset({ChemistryIntent.SILICATE_LIQUIDUS}),
            is_authoritative_for=frozenset({ChemistryIntent.SILICATE_LIQUIDUS}),
            declared_accounts=frozenset({"process.cleaned_melt"}),
        )

    def dispatch(self, request: IntentRequest) -> IntentResult:
        return IntentResult(
            intent=request.intent,
            status="ok",
            transition=None,
            control_audit=None,
            diagnostic={},
            warnings=(),
        )


def test_commit_batch_rejects_dispatch_proposal_after_provider_unregistered():
    """A live proposal cannot outlive the registry slot that produced it."""

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    registry.register(_CommitProvider(), [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    proposal = _dispatch_commit_proposal(kernel)
    registry._authoritative.pop(ChemistryIntent.EVAPORATION_TRANSITION)

    with pytest.raises(ProviderUnavailableError):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, proposal)
    # Ledger untouched.
    assert "process.overhead_gas" not in ledger.mol_by_account()
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(
        1.0, rel=1e-9
    )


def test_commit_batch_requires_same_provider_object_after_registry_replacement():
    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    original = _CommitProvider()
    registry.register(original, [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})
    proposal = _dispatch_commit_proposal(kernel)

    replacement = _CommitProvider()
    registry._authoritative[ChemistryIntent.EVAPORATION_TRANSITION] = replacement

    with pytest.raises(ProviderUnavailableError, match="no longer registered"):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, proposal)
    assert ledger.mol_by_account("process.cleaned_melt")["SiO2"] == pytest.approx(1.0)
    assert "process.overhead_gas" not in ledger.mol_by_account()


def test_commit_batch_rejects_unauthoritative_intent_with_drifting_profile(monkeypatch):
    """A provider registered authoritatively, whose profile later drifts
    to drop the intent from ``is_authoritative_for``, must have its
    proposals rejected at commit time.

    The profile drift simulates a buggy patch or a runtime mutation; the
    kernel's commit-time re-validation must not trust dispatch-time
    state.  Mirrors the runtime drift scenario in
    test_kernel_intent_authority.py.
    """

    ledger = AtomLedger()
    ledger.load_external_mol("process.cleaned_melt", {"SiO2": 1.0}, material_origin="feedstock")
    registry = ProviderRegistry()
    provider = _CommitProvider()
    registry.register(provider, [ChemistryIntent.EVAPORATION_TRANSITION])
    kernel = ChemistryKernel(ledger, registry, species_formula_registry={})

    balanced = _dispatch_commit_proposal(kernel)

    # Drift: provider's profile no longer claims authority for
    # EVAPORATION_TRANSITION.
    drifted_profile = CapabilityProfile(
        provider_id="commit_provider",
        intents=frozenset({ChemistryIntent.EVAPORATION_TRANSITION}),
        is_authoritative_for=frozenset(),  # drifted
        declared_accounts=frozenset(
            {"process.cleaned_melt", "process.overhead_gas"}
        ),
    )
    monkeypatch.setattr(provider, "capability_profile", lambda: drifted_profile)

    with pytest.raises(UnauthorizedIntentError):
        kernel.commit_batch(ChemistryIntent.EVAPORATION_TRANSITION, balanced)
    # Ledger untouched.
    assert "process.overhead_gas" not in ledger.mol_by_account()
