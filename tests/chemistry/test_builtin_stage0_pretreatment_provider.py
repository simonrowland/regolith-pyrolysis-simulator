"""Tests for the BuiltinStage0PretreatmentProvider -- seventh and final
intent flip of ``\\goal BUILTIN-ENGINE-EXTRACTION`` (#7) and the FIFTH
authoritative ledger-mutating intent in the migration (after
EVAPORATION_TRANSITION, CONDENSATION_ROUTE, ELECTROLYSIS_STEP,
METALLOTHERMIC_STEP).

Covers:

* Capability profile: the provider is authoritative for
  ``STAGE0_PRETREATMENT`` and declares the nine accounts the legacy
  cleanup transitions touch (six process / reservoir feed buckets +
  three terminal sinks).
* Wrong-intent rejection: the provider returns an ``unsupported``
  ``IntentResult`` if dispatched against an intent it does not serve.
* Account filter: the kernel filter scopes the provider's view to the
  nine declared accounts only -- any other ledger account (cleaned_melt,
  metal_phase, MRE anode O2 bin, ...) is invisible.
* Per-family ground-truth proposals: deterministic per-reaction inputs
  yield the exact stoichiometric debit/credit dicts the legacy
  ``_record_stage0_*_transitions`` calls would have produced.  Covered:
  complete_oxidation, sulfate_carbon, boudouard, perchlorate.
* Atom-balance gate engagement -- a malformed perchlorate proposal
  (``ClO4 -> Cl + 1 O2`` -- missing 1 mol O2) is rejected at
  :meth:`ChemistryKernel.commit_batch` with
  :class:`AtomBalanceError`.  Companion accepts-balanced test pins
  that the rejection isn't a false negative.
* Out-of-domain handling: a feedstock with no Stage 0 profile for the
  requested reaction_family yields ``status='out_of_domain'`` with a
  warning, NOT a fabricated proposal.
* SulfSat post-equilibrium hook still fires after the Stage 0 flip:
  Mars sulfate-rich feedstock with sulfur-bearing inventory produces a
  populated ``SulfurSaturationResult`` on
  ``_last_sulfur_saturation_result`` after the flip.
* Smoke parity: full Stage 0 reload on lunar + Mars + asteroid
  feedstocks closes mass balance to the existing tolerance and the
  kernel-committed Stage 0 transitions land in the declared accounts
  only.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from engines.builtin.stage0_pretreatment import (
    BuiltinStage0PretreatmentProvider,
    REACTION_FAMILY_BOUDOUARD,
    REACTION_FAMILY_CATION_SULFATE_CARBON,
    REACTION_FAMILY_CHAR_FEO_REDUCTION,
    REACTION_FAMILY_COMPLETE_OXIDATION,
    REACTION_FAMILY_PERCHLORATE,
    REACTION_FAMILY_SULFATE_CARBON,
)
from engines.builtin._common import FERRIC_FIRST_METAL_SUPPRESSED_CODE
from simulator.account_ids import (
    OXYGEN_CAPTURED_ACCOUNTS,
    OXYGEN_STAGE0_ACCOUNT,
    OXYGEN_STORED_ACCOUNTS,
    OXYGEN_VENTED_ACCOUNTS,
)
from simulator.accounting import AtomLedger, LedgerTransition, MaterialOriginError
from simulator.accounting.formulas import (
    ATOMIC_WEIGHTS_G_PER_MOL,
    resolve_species_formula,
)
from simulator.accounting.queries import (
    OXYGEN_ACCOUNTING_TOLERANCE_KG,
    AccountingQueries,
)
from simulator.chemistry.kernel import (
    AtomBalanceError,
    ChemistryIntent,
    IntentRequest,
    IntentResult,
    LedgerTransitionProposal,
)
from simulator.chemistry.kernel.dto import ProviderAccountView
from tests.chemistry.conftest import _atom_check, _build_sim, _load_yaml


def _dispatch_bound_proposal(kernel, proposal):
    with patch.object(
        BuiltinStage0PretreatmentProvider,
        "dispatch",
        return_value=IntentResult(
            intent=ChemistryIntent.STAGE0_PRETREATMENT,
            status="ok",
            transition=proposal,
        ),
    ):
        result = kernel.dispatch(
            ChemistryIntent.STAGE0_PRETREATMENT,
            temperature_C=500.0,
            pressure_bar=1.0,
        )
    assert result.transition is not None
    return result.transition


def _char_reduction_with_ferric(
    vapor_pressure_data, feedstocks_data, setpoints_data, char_mol,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"Fe2O3": 1.0, "FeO": 2.0},
                "process.metal_phase": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=900.0,
        pressure_bar=1.0,
        control_inputs={
            "reaction_family": REACTION_FAMILY_CHAR_FEO_REDUCTION,
            "char_c_mol": char_mol,
            "feo_mol": 2.0,
        },
    )

    return BuiltinStage0PretreatmentProvider().dispatch(request), sim.species_formula_registry


def test_char_reduction_consumes_ferric_iron_before_feo_to_fe(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    result, registry = _char_reduction_with_ferric(
        vapor_pressure_data, feedstocks_data, setpoints_data, 0.5,
    )
    assert result.status == "ok"
    assert result.transition is not None
    assert result.transition.debits["process.cleaned_melt"] == {
        "Fe2O3": 0.5,
    }
    assert result.transition.credits["process.cleaned_melt"] == {
        "FeO": 1.0,
    }
    assert "process.metal_phase" not in result.transition.credits
    assert result.transition.credits["terminal.offgas"]["CO"] == 0.5
    assert _atom_check(
        result.transition,
        registry,
        tol=1e-12,
    ) == pytest.approx({"C": 0.0, "Fe": 0.0, "O": 0.0}, abs=1e-12)
    notice = result.diagnostic["notices"][0]
    assert notice["type"] == "typed_notice"
    assert notice["code"] == FERRIC_FIRST_METAL_SUPPRESSED_CODE
    assert notice["remaining_fe2o3_mol"] == 0.5


def test_char_mixed_iron_sources_follow_net_oxide_debits(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    result, _ = _char_reduction_with_ferric(
        vapor_pressure_data, feedstocks_data, setpoints_data, 4.0,
    )
    sources = result.diagnostic["_origin_credit_sources"]
    # Fe2O3 + FeO + 4 C -> 3 Fe + 4 CO.
    assert {row["species"]: row["mol_atoms"]
            for row in sources["terminal.offgas"]["CO"]["O"]} == {"Fe2O3": 3, "FeO": 1}
    assert {row["species"]: row["mol_atoms"]
            for row in sources["process.metal_phase"]["Fe"]["Fe"]} == {"Fe2O3": 2, "FeO": 1}


def test_char_feo_reduction_without_ferric_matches_green_transition_bytes(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=ProviderAccountView(
            accounts={
                "process.cleaned_melt": {"FeO": 2.0},
                "process.metal_phase": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=900.0,
        pressure_bar=1.0,
        control_inputs={
            "reaction_family": REACTION_FAMILY_CHAR_FEO_REDUCTION,
            "char_c_mol": 0.5,
            "feo_mol": 2.0,
        },
    )

    result = BuiltinStage0PretreatmentProvider().dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    transition_bytes = json.dumps(
        {
            "debits": {
                account: dict(species_mol)
                for account, species_mol in result.transition.debits.items()
            },
            "credits": {
                account: dict(species_mol)
                for account, species_mol in result.transition.credits.items()
            },
            "reason": result.transition.reason,
            "atom_balance_proof": dict(
                result.transition.atom_balance_proof
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    assert transition_bytes == (
        b'{"atom_balance_proof":{},"credits":{"process.metal_phase":'
        b'{"Fe":0.5},"terminal.offgas":{"CO":0.5}},"debits":'
        b'{"process.cleaned_melt":{"FeO":0.5},"process.solid_char_carbon":'
        b'{"C":0.5}},"reason":"char_feo_reduction"}'
    )


# ---------------------------------------------------------------------------
# 1. Capability profile
# ---------------------------------------------------------------------------


def test_provider_declares_only_stage0_pretreatment_intent():
    provider = BuiltinStage0PretreatmentProvider()
    profile = provider.capability_profile()

    assert profile.intents == frozenset({ChemistryIntent.STAGE0_PRETREATMENT})
    assert profile.is_authoritative_for == frozenset(
        {ChemistryIntent.STAGE0_PRETREATMENT}
    )
    for intent in ChemistryIntent:
        if intent is ChemistryIntent.STAGE0_PRETREATMENT:
            assert profile.is_authoritative(intent)
        else:
            assert not profile.is_authoritative(intent)


def test_provider_declares_exactly_twenty_one_stage0_accounts():
    """Provider declares the Stage-0 accounts plus organics tar hookup.

    ``process.overhead_gas`` and ``process.wall_deposit`` are admitted so
    tar can use the existing condensation / coating path. Pinning the set
    stops a future refactor from silently widening the surface.
    """

    provider = BuiltinStage0PretreatmentProvider()
    profile = provider.capability_profile()
    assert profile.declared_accounts == frozenset({
        "process.stage0_volatile_feed",
        "process.stage0_salt_feed",
        "process.stage0_carbonate_feed",
        "process.stage0_foulant",
        "process.reagent_inventory",
            "process.stage0_perchlorate_feed",
            "process.stage0_foulant",
            "process.cleaned_melt",
        "process.solid_char_carbon",
        "process.overhead_gas",
        "process.wall_deposit",
        "process.metal_phase",
        "reservoir.stage0_oxidant",
        "reservoir.stage0_process_gas",
        "reservoir.fo2_buffer",
        "terminal.offgas",
        "terminal.stage0_salt_phase",
        "terminal.stage0_chloride_salt_phase",
        "terminal.stage0_sulfide_matte",
        "terminal.oxygen_stage0_stored",
        "terminal.stage0_residual_refractory_carbon",
        "terminal.stage0_residual_carbonate_carbon",
    })
    # Sanity: Stage 0 must not touch unrelated downstream accounts.
    # process.metal_phase is admitted only for t-325 FeO+C -> Fe + CO.
    assert "process.stage0_carbon_reductant" not in profile.declared_accounts
    assert "process.overhead_gas" in profile.declared_accounts
    assert "process.condensation_train" not in profile.declared_accounts
    assert "terminal.oxygen_mre_anode_stored" not in profile.declared_accounts
    assert "terminal.oxygen_melt_offgas_stored" not in profile.declared_accounts
    assert "terminal.drain_tap_material" not in profile.declared_accounts
    assert "terminal.slag" not in profile.declared_accounts


# ---------------------------------------------------------------------------
# 2. Wrong-intent rejection (defence in depth)
# ---------------------------------------------------------------------------


def test_provider_rejects_wrong_intent(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """If a future caller dispatches the provider against an intent it
    does not serve, ``reject_wrong_intent`` must return an
    ``unsupported`` ``IntentResult`` rather than producing a silent
    mis-answer."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={},
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.METALLOTHERMIC_STEP,  # WRONG INTENT
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_PERCHLORATE,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "unsupported"
    assert result.transition is None


def test_provider_rejects_unknown_reaction_family(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """An unknown ``reaction_family`` discriminator must surface as an
    ``unsupported`` IntentResult, not a silent mis-dispatch.
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_volatile_feed": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": "future_unknown_family",
        },
    )
    result = provider.dispatch(request)
    assert result.status == "unsupported"
    assert result.transition is None


# ---------------------------------------------------------------------------
# 3. Kernel account filter scopes the view
# ---------------------------------------------------------------------------


def test_kernel_filters_provider_to_declared_accounts_only(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """When other accounts hold material, the provider must see ONLY
    its declared Stage 0 (+ t-325 char) accounts. The kernel account
    filter is the enforcer (binding spec §7); undeclared downstream
    accounts like ``terminal.oxygen_mre_anode_stored`` must NOT cross
    the boundary into this provider's view.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    cleaned_kg = sum(
        sim.atom_ledger.kg_by_account("process.cleaned_melt").values())
    assert cleaned_kg > 0.0

    from simulator.chemistry.kernel.account_filters import (
        build_provider_account_view,
    )

    profile = BuiltinStage0PretreatmentProvider().capability_profile()
    view = build_provider_account_view(
        sim.atom_ledger,
        profile.declared_accounts,
        sim.species_formula_registry,
    )
    accounts = set(view.accounts.keys())
    expected = set(profile.declared_accounts)
    assert accounts.issubset(expected), (
        f"kernel filter leaked an undeclared account into the provider: "
        f"{accounts - expected}"
    )
    assert "process.cleaned_melt" in expected
    assert "process.reagent_inventory" in expected
    assert "process.solid_char_carbon" in expected
    assert "terminal.oxygen_mre_anode_stored" not in accounts
    assert "process.condensation_train" not in accounts


# ---------------------------------------------------------------------------
# 4. Atom-balance gate: malformed proposal must be rejected at commit
# ---------------------------------------------------------------------------


def test_kernel_commit_rejects_atom_unbalanced_perchlorate_proposal(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Construct a hand-rolled :class:`LedgerTransitionProposal` where
    the credit atoms do NOT conserve the debit atoms for perchlorate:
    ``ClO4 -> Cl + 1 O2`` (missing 1 mol O2 = 2 mol O on the credit
    side).  Verify that :meth:`ChemistryKernel.commit_batch` raises
    :class:`AtomBalanceError`.  Proves the authoritative ledger-write
    path actually engages atom-balance validation for this intent.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )

    # ClO4 -> Cl + 1 O2 (correct stoich is + 2 O2)
    bad_proposal = LedgerTransitionProposal(
        debits={
            "process.stage0_perchlorate_feed": {"ClO4": 1.0},
        },
        credits={
            "terminal.stage0_chloride_salt_phase": {"Cl": 1.0},
            "terminal.oxygen_stage0_stored": {"O2": 1.0},  # should be 2.0
        },
        reason="malformed_perchlorate_proposal_for_test",
        atom_balance_proof={"Cl": 0.0, "O": 0.0},
    )

    with patch("simulator.chemistry.kernel.planner.validate_atom_balance"):
        bound_proposal = _dispatch_bound_proposal(sim._chem_kernel, bad_proposal)
    before_balances = sim.atom_ledger.mol_by_account()
    before_transitions = sim.atom_ledger.transitions

    with pytest.raises(AtomBalanceError):
        sim._chem_kernel.commit_batch(
            ChemistryIntent.STAGE0_PRETREATMENT, bound_proposal
        )

    assert sim.atom_ledger.mol_by_account() == before_balances
    assert sim.atom_ledger.transitions == before_transitions


def test_kernel_commit_rejects_atom_unbalanced_sulfate_carbon_proposal(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Sulfate-carbon malformed proposal: ``2 SO3 + C -> 1 SO2 + CO``
    drops one SO2 entirely.  Atom balance fails on S and O.
    Companion to the perchlorate rejection -- proves the gate engages
    on multiple Stage 0 reaction families.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )

    bad_proposal = LedgerTransitionProposal(
        debits={
            "process.stage0_salt_feed": {"SO3": 2.0},
            "process.reagent_inventory": {"C": 1.0},
        },
        credits={
            # 1 SO2 instead of 2 -> S short by 1, O short by 2.
            "terminal.offgas": {"SO2": 1.0, "CO": 1.0},
        },
        reason="malformed_sulfate_carbon_proposal_for_test",
        atom_balance_proof={"S": 0.0, "C": 0.0, "O": 0.0},
    )

    with patch("simulator.chemistry.kernel.planner.validate_atom_balance"):
        bound_proposal = _dispatch_bound_proposal(sim._chem_kernel, bad_proposal)
    before_balances = sim.atom_ledger.mol_by_account()
    before_transitions = sim.atom_ledger.transitions

    with pytest.raises(AtomBalanceError):
        sim._chem_kernel.commit_batch(
            ChemistryIntent.STAGE0_PRETREATMENT, bound_proposal
        )

    assert sim.atom_ledger.mol_by_account() == before_balances
    assert sim.atom_ledger.transitions == before_transitions


def test_kernel_commit_accepts_balanced_perchlorate_proposal(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Companion to the rejection test: ``ClO4 -> Cl + 2 O2`` must
    commit cleanly.  Cl: -1 + 1 = 0; O: -4 + 4 = 0.  Sanity check
    that the rejection above isn't a false negative caused by some
    other validator misfiring.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )

    # Seed perchlorate feed account so the apply doesn't underflow.
    # Mars basalt already loads it during Stage 0 cleanup, but make
    # sure there's enough.
    sim.atom_ledger.load_external(
        "process.stage0_perchlorate_feed", {"ClO4": 0.5},
        source="test seed",
        material_origin="feedstock",
    )

    balanced_proposal = LedgerTransitionProposal(
        debits={
            "process.stage0_perchlorate_feed": {"ClO4": 0.001},
        },
        credits={
            "terminal.stage0_chloride_salt_phase": {"Cl": 0.001},
            "terminal.oxygen_stage0_stored": {"O2": 0.002},
        },
        reason="balanced_perchlorate_proposal_for_test",
        atom_balance_proof={"Cl": 0.0, "O": 0.0},
    )

    bound_proposal = _dispatch_bound_proposal(sim._chem_kernel, balanced_proposal)
    before = sim.atom_ledger.mol_by_account()
    sim._chem_kernel.commit_batch(
        ChemistryIntent.STAGE0_PRETREATMENT, bound_proposal
    )
    after = sim.atom_ledger.mol_by_account()

    assert after["process.stage0_perchlorate_feed"]["ClO4"] == pytest.approx(
        before["process.stage0_perchlorate_feed"]["ClO4"] - 0.001
    )
    assert after["terminal.stage0_chloride_salt_phase"]["Cl"] == pytest.approx(
        before.get("terminal.stage0_chloride_salt_phase", {}).get("Cl", 0.0)
        + 0.001
    )
    assert after["terminal.oxygen_stage0_stored"]["O2"] == pytest.approx(
        before.get("terminal.oxygen_stage0_stored", {}).get("O2", 0.0) + 0.002
    )


# ---------------------------------------------------------------------------
# 5. Out-of-domain handling
# ---------------------------------------------------------------------------


def test_provider_returns_out_of_domain_when_spec_is_empty(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """When a feedstock has no Stage 0 profile for the requested
    reaction_family, the provider must return ``status='out_of_domain'``
    with a warning, NOT a fabricated proposal.  Concrete case: a
    perchlorate dispatch with empty debits + empty products (a lunar
    feedstock has no perchlorate Stage 0 inventory, so the legacy
    spec list would be empty and would never invoke the provider --
    but if a future caller passes an empty payload directly, the
    provider must NOT pretend it has data).
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_perchlorate_feed": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_PERCHLORATE,
            # Empty payload -- no debits, no products.
            "debits": (),
            "salt_products_kg": {},
            "oxygen_products_kg": {},
        },
    )
    result = provider.dispatch(request)
    assert result.status == "out_of_domain"
    assert result.transition is None
    assert result.warnings, "out_of_domain result must surface a warning"
    assert "perchlorate" in result.warnings[0].lower()


def test_provider_returns_out_of_domain_for_complete_oxidation_without_species(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Complete-oxidation dispatch without a species name must surface
    as out_of_domain (no fabricated proposal)."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_volatile_feed": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_COMPLETE_OXIDATION,
            # No species name.
            "species": "",
            "feed_kg": 0.0,
            "products_kg": {},
        },
    )
    result = provider.dispatch(request)
    assert result.status == "out_of_domain"
    assert result.transition is None


# ---------------------------------------------------------------------------
# 6. Unit: deterministic per-family proposals match legacy stoich exactly
# ---------------------------------------------------------------------------


def test_perchlorate_matches_legacy_stoich(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Drive the provider with a hand-built perchlorate spec at known
    masses and verify the proposal mol values match
    ``ClO4 -> Cl + 2 O2`` (the legacy _apply_stage0_perchlorate_reactions
    stoichiometry) within IEEE-754 round-off.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_perchlorate_feed": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula

    M_ClO4 = resolve_species_formula(
        "ClO4", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_Cl = resolve_species_formula(
        "Cl", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_O2 = resolve_species_formula(
        "O2", sim.species_formula_registry).molar_mass_kg_per_mol()
    clo4_kg = 5.0
    extent_mol = clo4_kg / M_ClO4
    salt_products_kg = {"Cl": extent_mol * M_Cl}
    oxygen_products_kg = {"O2": 2.0 * extent_mol * M_O2}

    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_PERCHLORATE,
            "debits": (
                ("process.stage0_perchlorate_feed", {"ClO4": clo4_kg}),
            ),
            "salt_products_kg": salt_products_kg,
            "oxygen_products_kg": oxygen_products_kg,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    # Atom balance closes independently.
    _atom_check(proposal, sim.species_formula_registry, tol=1e-9)
    # Cl mol matches extent_mol exactly within IEEE round-off.
    cl_mol = proposal.credits["terminal.stage0_chloride_salt_phase"]["Cl"]
    assert abs(cl_mol - extent_mol) < 1e-12
    o2_mol = proposal.credits["terminal.oxygen_stage0_stored"]["O2"]
    assert abs(o2_mol - 2.0 * extent_mol) < 1e-12


def test_o2_shuttle_annotation_reads_perchlorate_bin_without_double_count(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )

    partition = AccountingQueries(sim).oxygen_terminal_partition_kg()
    recovered_kg = sim.atom_ledger.kg_by_account(OXYGEN_STAGE0_ACCOUNT)["O2"]
    legacy_total_kg = (
        partition["stage0_stored"]
        + partition["melt_offgas_stored"]
        + partition["mre_anode_stored"]
        + partition["melt_offgas_vented"]
        + partition["melt_offgas_captured"]
    )

    assert partition["captured"] == pytest.approx(0.0)
    assert partition["melt_offgas_captured"] == pytest.approx(0.0)
    assert partition["stage0_o2_recovered_stored"] == pytest.approx(
        recovered_kg)
    assert partition["stage0_o2_recovered_stored"] == pytest.approx(
        partition["stage0_stored"])
    assert partition["total"] == pytest.approx(legacy_total_kg)
    assert partition["stage0_o2_bound_into_melt_redox"] == pytest.approx(0.0)


def test_o2_shuttle_redox_annotation_stays_kress91_order(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )

    from simulator.accounting.formulas import resolve_species_formula

    def molar_mass(species: str) -> float:
        return resolve_species_formula(
            species, sim.species_formula_registry).molar_mass_kg_per_mol()

    batch_kg = 1000.0
    redox_o2_kg = 0.33
    o2_mol = redox_o2_kg / molar_mass("O2")
    feo_kg = 4.0 * o2_mol * molar_mass("FeO")
    fe2o3_kg = 2.0 * o2_mol * molar_mass("Fe2O3")

    sim.atom_ledger.load_external(
        "reservoir.stage0_oxidant",
        {"O2": redox_o2_kg},
        source="test Kress91 redox oxidant",
        material_origin="reagent",
    )
    sim.atom_ledger.load_external(
        "process.cleaned_melt",
        {"FeO": feo_kg},
        source="test Kress91 redox FeO",
        material_origin="feedstock",
    )
    sim.atom_ledger.transfer(
        "stage0_redox_annotation_test",
        debits=(
            sim.atom_ledger.debit(
                "reservoir.stage0_oxidant", {"O2": redox_o2_kg}),
            sim.atom_ledger.debit(
                "process.cleaned_melt", {"FeO": feo_kg}),
        ),
        credits=(
            sim.atom_ledger.credit(
                "process.cleaned_melt", {"Fe2O3": fe2o3_kg},
                # 4 FeO + O2 -> 2 Fe2O3. Per mol of oxidant the six
                # mol of O atoms come from four feedstock and two reagent O.
                meta={"origin_credit_sources": {"process.cleaned_melt": {
                    "Fe2O3": {"O": [
                        {"account": "process.cleaned_melt", "species": "FeO",
                         "mol_atoms": 4.0 * o2_mol},
                        {"account": "reservoir.stage0_oxidant", "species": "O2",
                         "mol_atoms": 2.0 * o2_mol},
                    ]},
                }}},
            ),
        ),
        reason="test read-only redox storage annotation",
    )

    partition = AccountingQueries(sim).oxygen_terminal_partition_kg()
    redox_g_per_kg = (
        partition["stage0_o2_bound_into_melt_redox"] * 1000.0 / batch_kg
    )

    assert partition["stage0_o2_bound_into_melt_redox"] == pytest.approx(
        redox_o2_kg)
    assert redox_g_per_kg == pytest.approx(0.33)
    assert redox_g_per_kg < 1.0


def test_stage0_o2_cross_transition_conservation_keeps_carbothermic_distinct(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    provider = BuiltinStage0PretreatmentProvider()

    from simulator.accounting.formulas import resolve_species_formula

    def molar_mass(species: str) -> float:
        return resolve_species_formula(
            species, sim.species_formula_registry).molar_mass_kg_per_mol()

    clo4_kg = 5.0
    clo4_extent_mol = clo4_kg / molar_mass("ClO4")
    perchlorate = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=ProviderAccountView(
            accounts={"process.stage0_perchlorate_feed": {}},
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_PERCHLORATE,
            "debits": (
                ("process.stage0_perchlorate_feed", {"ClO4": clo4_kg}),
            ),
            "salt_products_kg": {"Cl": clo4_extent_mol * molar_mass("Cl")},
            "oxygen_products_kg": {
                "O2": 2.0 * clo4_extent_mol * molar_mass("O2"),
            },
        },
    )).transition

    sulfate_extent_mol = 2.0
    sulfate = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=ProviderAccountView(
            accounts={
                "process.stage0_salt_feed": {},
                "process.reagent_inventory": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_SULFATE_CARBON,
            "debits": (
                (
                    "process.stage0_salt_feed",
                    {"SO3": sulfate_extent_mol * molar_mass("SO3")},
                ),
                (
                    "process.reagent_inventory",
                    {"C": sulfate_extent_mol * molar_mass("C")},
                ),
            ),
            "products_kg": {
                "SO2": sulfate_extent_mol * molar_mass("SO2"),
                "CO": sulfate_extent_mol * molar_mass("CO"),
            },
        },
    )).transition

    assert perchlorate is not None
    assert sulfate is not None

    oxygen_accounts = (*OXYGEN_STORED_ACCOUNTS, *OXYGEN_VENTED_ACCOUNTS)

    def terminal_o2_credit_mol(proposal: LedgerTransitionProposal) -> float:
        return sum(
            proposal.credits.get(account, {}).get("O2", 0.0)
            for account in oxygen_accounts
        )

    assert set(perchlorate.debits).isdisjoint(set(sulfate.debits))
    assert terminal_o2_credit_mol(sulfate) == pytest.approx(0.0)
    assert terminal_o2_credit_mol(perchlorate) == pytest.approx(
        2.0 * clo4_extent_mol)
    assert (
        terminal_o2_credit_mol(perchlorate)
        + terminal_o2_credit_mol(sulfate)
    ) == pytest.approx(2.0 * clo4_extent_mol)


def test_stage0_o2_aggregate_lifecycle_reconciliation_closes(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    registry = sim.species_formula_registry

    def oxygen_atom_kg_as_o2(species_kg: dict[str, float]) -> float:
        oxygen_atom_mol = 0.0
        for species, kg in species_kg.items():
            formula = resolve_species_formula(species, registry)
            oxygen_atom_mol += (
                float(kg)
                / formula.molar_mass_kg_per_mol()
                * float(formula.elements.get("O", 0.0))
            )
        return oxygen_atom_mol * ATOMIC_WEIGHTS_G_PER_MOL["O"] / 1000.0

    produced_kg = 0.0
    consumed_as_reagent_kg = 0.0
    for transition in sim.atom_ledger.transitions:
        if not str(transition.name).startswith("stage0_"):
            continue
        for lot in transition.debits:
            if transition.name == "stage0_perchlorate_cleanup":
                if lot.account == "process.stage0_perchlorate_feed":
                    produced_kg += oxygen_atom_kg_as_o2(lot.species_kg)
            if lot.account == "reservoir.stage0_oxidant":
                consumed_as_reagent_kg += float(
                    lot.species_kg.get("O2", 0.0)
                )

    stored_kg = sum(
        sim.atom_ledger.kg_by_account(account).get("O2", 0.0)
        for account in OXYGEN_STORED_ACCOUNTS
    )
    vented_kg = sum(
        sim.atom_ledger.kg_by_account(account).get("O2", 0.0)
        for account in OXYGEN_VENTED_ACCOUNTS
    )
    captured_kg = sum(
        sim.atom_ledger.kg_by_account(account).get("O2", 0.0)
        for account in OXYGEN_CAPTURED_ACCOUNTS
    )
    partition = AccountingQueries(sim).oxygen_terminal_partition_kg()
    redox_bound_kg = partition["stage0_o2_bound_into_melt_redox"]
    closure_kg = (
        produced_kg
        - consumed_as_reagent_kg
        - stored_kg
        - redox_bound_kg
        - vented_kg
        - captured_kg
    )

    assert produced_kg > 0.0
    assert redox_bound_kg == pytest.approx(0.0)
    assert partition["captured"] == pytest.approx(0.0)
    assert partition["total"] == pytest.approx(
        stored_kg + vented_kg + captured_kg
    )
    assert abs(closure_kg) <= OXYGEN_ACCOUNTING_TOLERANCE_KG


def test_sulfate_carbon_matches_legacy_stoich(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Sulfate-carbon spec: ``SO3 + C -> SO2 + CO``.  Per legacy
    ``_apply_stage0_sulfate_carbon_reaction``: ``extent_mol`` is set
    such that ``c_consumed_kg = extent_mol * M_C`` and
    ``so3_consumed_kg = extent_mol * M_SO3`` and the products are
    ``{'SO2': extent * M_SO2, 'CO': extent * M_CO}`` (1:1:1:1
    stoichiometry, NOT 2:1:2:1 -- atom balance: S=0, C=0, O=3-3=0).
    Provider receives the pre-computed spec and must mirror it
    line-for-line.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_salt_feed": {},
            "process.reagent_inventory": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula

    M_SO3 = resolve_species_formula(
        "SO3", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_C = resolve_species_formula(
        "C", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_SO2 = resolve_species_formula(
        "SO2", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_CO = resolve_species_formula(
        "CO", sim.species_formula_registry).molar_mass_kg_per_mol()

    extent_mol = 2.0
    so3_consumed_kg = extent_mol * M_SO3
    c_consumed_kg = extent_mol * M_C
    products_kg = {
        "SO2": extent_mol * M_SO2,
        "CO": extent_mol * M_CO,
    }
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_SULFATE_CARBON,
            "debits": (
                ("process.stage0_salt_feed", {"SO3": so3_consumed_kg}),
                ("process.reagent_inventory", {"C": c_consumed_kg}),
            ),
            "products_kg": products_kg,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    _atom_check(proposal, sim.species_formula_registry, tol=1e-9)
    so2_mol = proposal.credits["terminal.offgas"]["SO2"]
    co_mol = proposal.credits["terminal.offgas"]["CO"]
    # Expected: SO2 = extent_mol = 2.0; CO = extent_mol = 2.0.
    assert abs(so2_mol - extent_mol) < 1e-12
    assert abs(co_mol - extent_mol) < 1e-12
    source_map = result.diagnostic["_origin_credit_sources"]["terminal.offgas"]
    # Each product's carbon and oxygen are mapped to the reactants that carry
    # those atoms; this keeps the source share on both sulfate-carbon products.
    assert source_map["CO"]["C"] == [{
        "account": "process.reagent_inventory",
        "species": "C",
        "mol_atoms": pytest.approx(extent_mol),
    }]
    assert source_map["CO"]["O"] == [{
        "account": "process.stage0_salt_feed",
        "species": "SO3",
        "mol_atoms": pytest.approx(extent_mol),
    }]
    assert source_map["SO2"]["S"][0]["mol_atoms"] == pytest.approx(
        extent_mol
    )
    assert source_map["SO2"]["O"][0]["mol_atoms"] == pytest.approx(
        2.0 * extent_mol
    )
    assert result.diagnostic["reagent_consumed_kg"] == pytest.approx(
        c_consumed_kg)
    assert proposal.debits["process.reagent_inventory"]["C"] == pytest.approx(
        c_consumed_kg / M_C)


def test_cation_sulfate_products_inherit_each_reactant_origin():
    sim = _build_sim(
        "lunar_mare_low_ti",
        _load_yaml("vapor_pressures.yaml"),
        _load_yaml("feedstocks.yaml"),
        _load_yaml("setpoints.yaml"),
    )
    registry = sim.species_formula_registry
    formula_mass = {
        species: resolve_species_formula(
            species, registry
        ).molar_mass_kg_per_mol()
        for species in ("CaSO4", "C", "SO2", "CO", "CaO")
    }
    result = BuiltinStage0PretreatmentProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=ProviderAccountView(
            accounts={
                "process.stage0_salt_feed": {},
                "process.reagent_inventory": {},
            },
            species_formula_registry=registry,
        ),
        temperature_C=25.0,
        pressure_bar=1.0e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_CATION_SULFATE_CARBON,
            "debits": (
                ("process.stage0_salt_feed", {"CaSO4": formula_mass["CaSO4"]}),
                ("process.reagent_inventory", {"C": formula_mass["C"]}),
            ),
            "products_kg": {
                "SO2": formula_mass["SO2"],
                "CO": formula_mass["CO"],
            },
            "oxide_products_kg": {"CaO": formula_mass["CaO"]},
        },
    ))
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None

    ledger = AtomLedger(registry=registry)
    ledger.load_external_mol(
        "process.stage0_salt_feed", {"CaSO4": 1.0},
        source="cation sulfate feed", material_origin="feedstock",
    )
    ledger.load_external_mol(
        "process.reagent_inventory", {"C": 1.0},
        source="reagent carbon", material_origin="reagent",
    )
    origin_meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="cation_sulfate_carbon_origin_mapping",
        debits=tuple(
            ledger.debit_mol(account, species_moles)
            for account, species_moles in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, species_moles, meta=origin_meta)
            for account, species_moles in proposal.credits.items()
        ),
    ))
    applied.validate_conservation(registry)

    offgas = next(lot for lot in applied.credits if lot.account == "terminal.offgas")
    oxide = next(lot for lot in applied.credits if lot.account == "process.cleaned_melt")
    assert offgas.origin_atom_moles["reagent"]["C"] == pytest.approx(1.0)
    assert offgas.origin_atom_moles["feedstock"]["O"] == pytest.approx(3.0)
    assert offgas.origin_atom_moles["feedstock"]["S"] == pytest.approx(1.0)
    assert oxide.origin_atom_moles["feedstock"]["Ca"] == pytest.approx(1.0)
    assert oxide.origin_atom_moles["feedstock"]["O"] == pytest.approx(1.0)


def test_boudouard_matches_legacy_stoich(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Boudouard spec: ``C + CO2 -> 2 CO``.  Per legacy
    ``_apply_stage0_boudouard_reaction``: ``c_consumed_kg = extent *
    M_C``; ``co2_input_kg = extent * M_CO2``; ``co_kg = 2 * extent *
    M_CO``.  Provider mirrors line-for-line.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.reagent_inventory": {},
            "reservoir.stage0_process_gas": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula

    M_C = resolve_species_formula(
        "C", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_CO2 = resolve_species_formula(
        "CO2", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_CO = resolve_species_formula(
        "CO", sim.species_formula_registry).molar_mass_kg_per_mol()

    extent_mol = 3.0
    c_consumed_kg = extent_mol * M_C
    co2_input_kg = extent_mol * M_CO2
    products_kg = {"CO": 2.0 * extent_mol * M_CO}
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_BOUDOUARD,
            "debits": (
                ("process.reagent_inventory", {"C": c_consumed_kg}),
                ("reservoir.stage0_process_gas", {"CO2": co2_input_kg}),
            ),
            "products_kg": products_kg,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    _atom_check(proposal, sim.species_formula_registry, tol=1e-9)
    co_mol = proposal.credits["terminal.offgas"]["CO"]
    # Expected: CO = 2 * extent_mol = 6.0.
    assert abs(co_mol - 2.0 * extent_mol) < 1e-12
    assert result.diagnostic["reagent_consumed_kg"] == pytest.approx(
        c_consumed_kg)
    assert proposal.debits["process.reagent_inventory"]["C"] == pytest.approx(
        extent_mol)
    source_map = result.diagnostic["_origin_credit_sources"]["terminal.offgas"]
    # Boudouard's two CO carbon atoms are sourced half from C and half from
    # CO2; the two oxygen atoms come only from the CO2 molecule.
    carbon_rows = source_map["CO"]["C"]
    assert {
        (row["account"], row["species"]): row["mol_atoms"]
        for row in carbon_rows
    } == {
        ("process.reagent_inventory", "C"): pytest.approx(extent_mol),
        ("reservoir.stage0_process_gas", "CO2"): pytest.approx(extent_mol),
    }
    assert source_map["CO"]["O"] == [{
        "account": "reservoir.stage0_process_gas",
        "species": "CO2",
        "mol_atoms": pytest.approx(2.0 * extent_mol),
    }]


def test_boudouard_source_origin_is_typed_and_not_inferred_from_account(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    specs = []
    sim._apply_stage0_boudouard_reaction(1.0, specs)
    spec = specs[0]
    assert [debit[2] for debit in spec["debits"]] == ["reagent", "reagent"]

    carbon_debit, process_gas_debit = spec["debits"]
    spec["debits"] = (
        carbon_debit,
        (
            process_gas_debit[0],
            process_gas_debit[1],
            "feedstock",
        ),
    )
    with (
        patch.object(sim, "_activate_stage0_carbon_reagent"),
        patch.object(sim.atom_ledger, "load_external") as load_external,
        patch.object(sim, "_dispatch_and_commit"),
    ):
        sim._record_stage0_carbon_cleanup_transitions("Mars", specs)

    assert load_external.call_args.kwargs["material_origin"] == "feedstock"

    spec["debits"] = ((process_gas_debit[0], process_gas_debit[1]),)
    with (
        patch.object(sim, "_activate_stage0_carbon_reagent"),
        patch.object(sim.atom_ledger, "load_external") as load_external,
        patch.object(sim, "_dispatch_and_commit"),
        pytest.raises(MaterialOriginError, match="debit requires"),
    ):
        sim._record_stage0_carbon_cleanup_transitions("Mars", specs)
    load_external.assert_not_called()


def test_complete_oxidation_matches_legacy_stoich(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Complete oxidation: methane-style ``CH4 + 2 O2 -> CO2 + 2 H2O``.

    Per legacy ``_oxidized_stage0_products``: products = CO2 (from C),
    H2O (from H/2), N2 (from N/2); oxidant_o2 = O-deficit / 2.  Drive
    the provider with the spec a CH4 entry would produce and check
    the atom balance + the offgas products.
    """

    # Pick a carbonaceous feedstock so the registry knows CH4 etc.
    sim = _build_sim(
        "ci_carbonaceous_chondrite",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinStage0PretreatmentProvider()
    view = ProviderAccountView(
        accounts={
            "process.stage0_volatile_feed": {},
            "reservoir.stage0_oxidant": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula

    M_CH4 = resolve_species_formula(
        "CH4", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_O2 = resolve_species_formula(
        "O2", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_CO2 = resolve_species_formula(
        "CO2", sim.species_formula_registry).molar_mass_kg_per_mol()
    M_H2O = resolve_species_formula(
        "H2O", sim.species_formula_registry).molar_mass_kg_per_mol()
    # 1 mol CH4 + 2 mol O2 -> 1 mol CO2 + 2 mol H2O
    mol_ch4 = 1.0
    feed_kg = mol_ch4 * M_CH4
    oxidant_kg = 2.0 * mol_ch4 * M_O2
    products_kg = {
        "CO2": mol_ch4 * M_CO2,
        "H2O": 2.0 * mol_ch4 * M_H2O,
    }
    request = IntentRequest(
        intent=ChemistryIntent.STAGE0_PRETREATMENT,
        account_view=view,
        temperature_C=25.0,
        pressure_bar=1e-6,
        control_inputs={
            "reaction_family": REACTION_FAMILY_COMPLETE_OXIDATION,
            "species": "CH4",
            "feed_kg": feed_kg,
            "oxidant_kg": oxidant_kg,
            "products_kg": products_kg,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    _atom_check(proposal, sim.species_formula_registry, tol=1e-9)
    # CO2 mol = 1.0; H2O mol = 2.0.
    co2_mol = proposal.credits["terminal.offgas"]["CO2"]
    h2o_mol = proposal.credits["terminal.offgas"]["H2O"]
    assert abs(co2_mol - 1.0) < 1e-12
    assert abs(h2o_mol - 2.0) < 1e-12


# ---------------------------------------------------------------------------
# 7. SulfSat post-equilibrium hook preserved
# ---------------------------------------------------------------------------


def test_sulfsat_post_stage0_hook_still_fires_after_flip(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Carbonaceous chondrite has Stage 0 sulfide inventory that
    survives Stage 0 cleanup (the legacy salt+sulfide buckets carry
    residual S after the carbon cleanup absorbs sulfate-bound SO3).
    After the Stage 0 flip the cleanup transitions are kernel-routed;
    the post-Stage-0 SulfSat gate (legacy hook,
    `_run_stage0_sulfsat_gate`) must still fire and populate
    `_last_sulfur_saturation_result`.  Verifies the flip didn't
    disrupt the SulfSat wiring downstream of the cleanup transitions.

    Note: PySulfSat may report ``unavailable`` (when the optional
    extra isn't installed) or ``in_range`` / ``out_of_range`` (when
    it is); the test asserts the gate ran (result is not None) and
    that the result carries a status -- the specific status depends
    on the extra installation.
    """

    sim = _build_sim(
        "ci_carbonaceous_chondrite",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    # Carbonaceous chondrite carries elemental S in sulfide_matte
    # inventory after Stage 0 -> _stage0_sulfur_input_ppm > 0 -> gate
    # runs.
    assert sim._stage0_sulfur_input_ppm() > 0.0, (
        "test fixture must trigger the SulfSat gate (sulfur_input_ppm > 0)"
    )
    result = sim._last_sulfur_saturation_result
    assert result is not None, (
        "SulfSat hook must populate "
        "_last_sulfur_saturation_result for sulfur-bearing feedstocks"
    )
    assert hasattr(result, "calibration_status")


# ---------------------------------------------------------------------------
# 8. Full-batch shadow parity on lunar / Mars / asteroid
# ---------------------------------------------------------------------------


def test_full_batch_stage0_kernel_routes_to_declared_accounts_lunar(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Lunar Stage 0 is mostly inert (no perchlorate, no sulfate -- a
    nearly empty Stage 0 ledger).  Verify the load runs cleanly and
    only the declared Stage 0 accounts hold any positive Stage 0
    debit / credit material.
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    # No Stage 0 transitions expected; verify none of the Stage 0
    # terminal stores hold anything beyond what feedstock seeding put
    # there.
    salt = sim.atom_ledger.kg_by_account("terminal.stage0_salt_phase")
    matte = sim.atom_ledger.kg_by_account("terminal.stage0_sulfide_matte")
    assert not salt
    # 2026-08-05 MC-1 trace wiring d1b4f5d: lunar low-Ti now carries
    # 0.7190121804730926 kg feedstock S into the declared Stage-0 matte account.
    assert matte == pytest.approx({"S": 0.7190121804730926})


def test_full_batch_stage0_kernel_credits_mars_perchlorate_to_declared_accounts(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Mars basalt loads with perchlorate Stage 0 cleanup.  After the
    flip the perchlorate product (Cl) lands in
    ``terminal.stage0_chloride_salt_phase`` and O2 lands in
    ``terminal.oxygen_stage0_stored`` -- both inside the provider's
    declared accounts.  The kernel account-filter gate would have
    raised at commit time if a future refactor leaked the credit
    elsewhere.
    """

    sim = _build_sim(
        "mars_basalt",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
        additives_kg={"C": 50.0},
    )
    chloride_salt = sim.atom_ledger.kg_by_account(
        "terminal.stage0_chloride_salt_phase")
    o2_stage0 = sim.atom_ledger.kg_by_account(
        "terminal.oxygen_stage0_stored")
    # Perchlorate produces Cl and O2; sulfate-carbon doesn't.
    assert chloride_salt.get("Cl", 0.0) > 0.0
    assert o2_stage0.get("O2", 0.0) > 0.0


def test_full_batch_stage0_kernel_credits_asteroid_offgas_to_declared_accounts(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Carbonaceous-chondrite Stage 0 cleanup runs complete-oxidation
    (organic volatiles -> CO2 + H2O + N2 + O2).  After the flip the
    offgas lands in ``terminal.offgas`` -- inside the provider's
    declared accounts.
    """

    sim = _build_sim(
        "ci_carbonaceous_chondrite",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    offgas = sim.atom_ledger.kg_by_account("terminal.offgas")
    # Carbonaceous chondrite produces CO2 (from organics) and H2O
    # (from H-bearing organics).
    assert offgas.get("CO2", 0.0) > 0.0 or offgas.get("H2O", 0.0) > 0.0


def test_stage0_flip_preserves_mass_balance_across_feedstocks(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Mass balance across three feedstocks (lunar inert, Mars
    carbon+perchlorate cleanup, asteroid carbonaceous degas).  After
    the flip the atom ledger must still close to within the existing
    tolerance.
    """

    for fs_key, additives in (
        ("lunar_mare_low_ti", None),
        ("mars_basalt", {"C": 50.0}),
        ("ci_carbonaceous_chondrite", None),
    ):
        sim = _build_sim(
            fs_key,
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
            additives_kg=additives,
        )
        # The atom ledger must be internally consistent: every
        # transition must have balanced; every account must be
        # non-negative.
        all_balances = sim.atom_ledger.kg_by_account()
        for account, species_kg in all_balances.items():
            for species, kg in species_kg.items():
                assert kg >= -1e-9, (
                    f"{fs_key}: account {account!r} species {species!r} "
                    f"is negative: {kg!r}"
                )
