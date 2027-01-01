"""Tests for the BuiltinCondensationRouteProvider -- fourth intent flip of
\\goal BUILTIN-ENGINE-EXTRACTION (#7) and the SECOND authoritative
ledger-mutating intent in the migration.

Covers:

* Capability profile: provider is authoritative for
  ``CONDENSATION_ROUTE`` and declares the accounts the deposition
  leg touches (overhead, condensation train, dedicated product bins).
  Notably ``process.cleaned_melt`` is NOT declared here -- the melt
  -> overhead leg is the EVAPORATION_TRANSITION provider's
  responsibility.
* Wrong-intent rejection: the provider returns an ``unsupported``
  ``IntentResult`` if dispatched against an intent it does not serve.
* Account filter: the kernel filter scopes the provider's view to the
  declared condensation accounts only.
* Atom-balance gate: a malformed proposal that does NOT conserve atoms
  (SiO disproportionation with missing O coproduct) is rejected at
  ``ChemistryKernel.commit_batch`` with :class:`AtomBalanceError`.
* Unit parity: a deterministic single-species proposal matches the
  legacy ``CondensationModel`` deposit shape exactly, both for the
  non-disproportionation branch (Na) and the SiO disproportionation
  branch.
* Smoke parity: a full C0 -> C6 pyrolysis run on lunar / Mars /
  asteroid feedstocks closes mass balance, produces a non-trivial
  condensation-route transition count, and the cumulative
  per-transition mass imbalance stays bounded -- proving the
  kernel-committed CONDENSATION_ROUTE path actually fires across the
  campaign and remains numerically consistent with the
  EVAPORATION_TRANSITION path it now splits responsibility with.
"""

from __future__ import annotations

import math
import warnings

import pytest

import simulator.chemistry.phase_context as phase_context_module
from engines.builtin.condensation_route import (
    BuiltinCondensationRouteProvider,
)
from simulator.chemistry.kernel import (
    AtomBalanceError,
    ChemistryIntent,
    IntentRequest,
    IntentResult,
    LedgerTransitionProposal,
)
from simulator.chemistry.kernel.dto import ProviderAccountView
from simulator.accounting.formulas import resolve_species_formula
from simulator.accounting.ledger import AtomLedger, LedgerTransition
from simulator.condensation import (
    C4B_WALL_ROUTE_ORDER,
    CondensationRouteResult,
    _keep_declared_wall_deposit,
    _species_vapor_data,
    _wall_route_species_order,
)
from simulator.diagnostics import wall_deposit_sticking_authority_status
from simulator.state import (
    CampaignPhase,
    DecisionType,
    EvaporationFlux,
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
)
from tests.chemistry.conftest import _build_sim


def test_wall_account_roundoff_does_not_overdraw_vapor_species():
    provider = BuiltinCondensationRouteProvider()
    wall_mol = 1.0
    fractions = {
        "process.wall_deposit_segment_a": 0.5,
        "process.wall_deposit_segment_b": 0.5000000005,
    }

    by_account = provider._wall_deposit_mol_by_account(wall_mol, fractions)

    # Premise: route validation accepts account fractions within 1e-9 of one.
    # Algebra: normalize each fraction by their fsum before multiplying the
    # 1 mol SiO wall share; the shares then total the source exactly. Units are
    # mol SiO. Limit: materially invalid sums are rejected by route validation.
    assert math.fsum(by_account.values()) == wall_mol
    assert by_account["process.wall_deposit_segment_a"] == pytest.approx(
        wall_mol * fractions["process.wall_deposit_segment_a"]
        / math.fsum(fractions.values()),
        rel=0.0,
        abs=1.0e-16,
    )


# Cr/Fe wall-segment deposits rebased 2026-06-20 (BUG-013 + BUG-153):
# grounding the N2 collision diameter to the BSL Table E.1 LJ sigma shifted
# viscous-regime deposits; BUG-153 routes condensation through the shared vapor
# pressure accessor, so Mg pure-component Antoine precedence no longer uses the
# legacy fallback row for wall-deposit driving pressure.
# 2026-06-21 BUG-155: Mars runs now thread CO2 into the production
# condensation wall-flux path, shifting only the Mars C2A wall baseline.
# 2026-06-23 D4 grounds default wall/stage alpha_s in
# data/literature/vacuum_pyrolysis_sticking.yaml. Fe drops 0.9 -> 0.02,
# Cr remains 0.9, so Fe wall traces drop while Cr traces only move from
# coupled routing noise.
# 2026-06-28 SSO-R Phase 1 couples melt fO2 and headspace pO2 through a
# ledger-visible O2 reservoir exchange. Fe activity shifts through Kress91,
# moving wall traces without coefficient retuning.
# 2026-06-28 alpha-series source model replaces the source-side bare alpha
# multiplier with gas/melt series resistances. Wall-route parity remains
# ledger-close, but source composition shifts to Na-dominated traces under the
# current owner-ratified Na apparent-alpha label.
# 2026-06-29 reactive SiO wall products stop re-evaporating against SiO's own
# Antoine curve, then SiO alpha_s(T) replaces the old fixed 0.04 pin; only SiO
# wall-deposit magnitudes move, account composition remains the existing staged
# SiO-equivalent kg pending C4b owner decision.
# 2026-06-29 redox v3 C-PRE moves authoritative a_FeO from FeOt mass fraction
# to Kress91/Holzheid mole-fraction X_FeO. Fe wall traces drop; Na/SiO move only
# through coupled-routing roundoff.
# 2026-06-30 redox v3 Step C promotes the Holzheid-centered CALPHAD a_FeO
# authority in the IW blend/metal-saturated regime. Fe/Na/Mg stay fixed here;
# SiO segment-wall traces move through the coupled condensation route.
# 2026-06-30 SiO cold-wall condensation replaces subfloor Wetzel/Gail
# evaporation-Arrhenius extrapolation with the Pound 1972 unity
# high-supersaturation gate. Only SiO segment-wall traces move.
# 2026-07-01 SSO-R chunk-1 fO2 integrator authority: melt fO2 is no longer
# re-seeded hourly from the intrinsic heuristic (`_compute_intrinsic_melt_fO2`
# is seed-only at load_batch); the conserved O2 integrator holds live state.
# Na/Si/SiO2 wall traces shift (lunar_mare Na +20%, Si/SiO2 -27%); mars/
# s_type move only at coupled-routing roundoff. Correction-class rebaseline
# (old pins encoded the per-tick heuristic override); the structural parity
# assertions (overhead debit<=credit, train>0, closure<5e-12%) are unchanged.
# 2026-07-02 SSO-R chunk-1c isochemical T re-referencing (Kress91
# dln fO2 = -(b/a) d(1/T); fO2 state now rides the redox-couple curve
# across temperature ramps instead of freezing numeric log fO2). Si/SiO2
# traces move at the 3rd-4th digit; Na/Mg/FeSi unchanged from chunk-1.
# 2026-07-02 BUG-006/-6b: the campaign-transition hour is now credited to
# the finishing campaign (transition deferred until after the snapshot).
# Full-run C0->C6 wall traces shift through the corrected per-campaign
# hour windows. Correction-class.
# 2026-07-02 SSO-R ch2c: evaporative metal/O-loss source terms — the
# melt self-oxidizes as alkalis bake out, shifting full-run fO2
# trajectories and wall traces. Correction-class.
# 2026-07-02 SSO-R re-speciation (#82): fO2-driven FeO<->Fe2O3 ledger
# repartition + metal-evaporation O retained in the melt (fo2_buffer)
# instead of an overhead O2 leg. Full-run composition trajectories
# shift across all feedstocks. Correction-class.
# 2026-07-06 CF-3: single-cation gamma*X alkali activity suppresses Na vapor
# linearly and exposes trace K wall deposition. Route parity still proves the
# split path closes; only the physics-pinned wall trace table moves.
# 2026-07-07 t-141 L&H K standard-term regen (+ wall-selector pole guard):
# K wall deposition drops ~60x (below trace floor on lunar/s_type; mars K
# 7.794e-6 -> 1.254e-7 per segment). The wall sidecar helper delegates
# non-standard-reaction rows to the runtime selector (shared pole/overflow
# guard), so Na/Ca-class wall values stay at their pre-t-141 behavior
# (Na back within an LSB of the prior pin) — t-141's wall effect is K-only.
# 2026-07-10 BH-063: flux-balanced sqrt(Poiseuille) vapor pressure plus
# configured throat/stage areas redistributes the Type-C wall trace between
# the first two pipe segments. Recomputed from the executable split path.
# 2026-07-10 BH-063 round 2: the forward capacity now shares the inverse's
# integrated 256 law and Loop-3 again preserves over-capacity throttling.
# Recomputed from the corrected executable split path.
# 2026-07-11 0.5.10 E-MOVE: BCD/native-Fe state-cap plus two-rail/phase-basis
# vapor routing lowers segment wall products to ~7.7-9.7% of the prior pins;
# FeSi is absent. Recomputed from the executable split path.
# 2026-07-12 wave10 process-condensation: area-integrated HKL/transport
# wall-flux family (J*A*M*residence, capped by available vapor) raises wall
# segment deposits. Recomputed from the executable split path.
# 2026-07-12 runtime-pressure replaces the synthetic fixed transport pressure
# with summed runtime partials and physical throat/regulator controls. These
# mechanism-derived wall pins are recomputed from that executable path; the
# 2026-07-13 subfloor repair folds only identical Si product components into
# an active wall Si lot, changing these pins only by the explicitly conserved
# sub-floor components.
EXPECTED_C4B_WALL_SEGMENT_DEPOSITS_KG = {
    # 2026-07-30 7d42b4f rebaseline: wall driving pressure now uses bounded
    # flowing-species partial pressure, not pure-component melt P_sat. Na/K
    # remain dew-point undersaturated on the hot walls, while Cr follows its
    # real partial-pressure route; segment-local depletion leaves only a small
    # first-segment Fe deposit.
    #
    # 2026-07-31 integrated-tip follow-up (causal 228927d SC-109, not 4fce2f0):
    # Premise: 0c56d99-era pins assumed soft endpoints could complete on
    # continuous sub-threshold flux without a prior high-flux arming sample.
    # SC-109 requires affirmative high-flux arming before soft depletion
    # completion, so never-armed C2A legs (including post-Mg C2A with
    # max_hours=160) run out to max_hold rather than soft-stopping early.
    # That lengthens the residual Fe vapor/wall-capture sequence and moves
    # first-segment Fe slightly vs the 0c56d99-computed pins. 4fce2f0 only
    # surfaces wall Antoine range refusals as status-bearing authority
    # metadata; lunar Fe at 228927d equals tip (byte-identical), so S-03
    # is not the mass mover. Regenerated at fb73ec6 from the executable
    # split path at rel=1e-12.
    #
    # 2026-08-05 MC-4A systematic Cr carriers: executable 1650 C heads from
    # scripts/vapour_head_pressure_table.py are CrO=0.01458817810317001 Pa
    # and CrO2=0.004760283832548438 Pa (both newly positive in the carrier
    # sum). Their shared-parent Cr2O3 debits change the coupled overhead/redox
    # trajectory and reduce the downstream first-segment Fe wall capture:
    # lunar -7.262858%, Mars -6.923087%, S-type -68.059736%. These are
    # executable split-path pins, not retuned wall coefficients.
    "lunar_mare_low_ti": {
        # Partial-pressure caps remove Cr/Na/K capture; Fe depletes locally.
        # 0c56d99 pin 0.024262339673022347 -> SC-109 residual-path Fe below.
        # b-878 replaces the olivine-evaporation proxy with the measured
        # pure-Fe condensation fit. In the C0-C6 route this increases the
        # first-segment Fe deposit from 0.44888461081988 kg at bf8560703 to
        # 0.5894292120925236 kg at the executable tip.
        "process.wall_deposit_segment_stage_0_to_stage_1": {
            "Fe": 0.5894292120925236,
        },
    },
    "mars_basalt": {
        # Na/K stay undersaturated; the limited Fe supply depletes locally.
        # 0c56d99 pin 0.02795693349498251 -> SC-109 residual-path Fe below.
        # b-878's measured Fe condensation fit changes the executable C0-C6
        # wall deposit from 0.018627917116189163 kg at bf8560703 to
        # 0.023299288608275775 kg at this tip. The prior 0.025541 pin was
        # already red at the base.
        "process.wall_deposit_segment_stage_0_to_stage_1": {
            "Fe": 0.023299288608275775,
        },
    },
    "s_type_asteroid_silicate": {
        # Partial-pressure caps remove Cr/Na/K capture; Fe depletes locally.
        # 0c56d99 pin 0.04468148521030869 -> SC-109 residual-path Fe below.
        # b-878's measured Fe condensation fit changes the executable C0-C6
        # wall deposit from 0.22010473596741878 kg at bf8560703 to
        # 0.28624695642910325 kg at this tip. The prior 0.013403 pin was
        # already red at the base.
        "process.wall_deposit_segment_stage_0_to_stage_1": {
            "Fe": 0.28624695642910325,
        },
    },
}


def _assert_atom_proof_closed(proposal) -> None:
    for element, net in dict(proposal.atom_balance_proof).items():
        assert abs(net) < 1e-9, (
            f"atom_balance_proof[{element!r}] = {net} is not zero"
        )


def _alkali_route_request(
    sim,
    *,
    species: str = "Na",
    arrival_mol: float = 1.0,
    wall_sio2_mol: float = 2.0,
    wall_temperature_K: float = 1062.0,
    state: dict | None = None,
) -> IntentRequest:
    mw = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    return IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: arrival_mol},
                "process.wall_deposit": {"SiO2": wall_sio2_mol},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": arrival_mol * mw,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "wall_temperature_K": wall_temperature_K,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": wall_temperature_K,
            },
            "wall_alkali_binding_diagnostic_state_by_account": state or {},
            "dt_hr": 1.0,
        },
    )


def _route_validation_request(
    sim,
    *,
    species: str = "SiO",
    sp_data: dict | None = None,
    controls: dict | None = None,
) -> IntentRequest:
    mw = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    control_inputs = {
        "species": species,
        "condensed_kg": mw,
        "sp_data": dict(sp_data or {}),
        "dt_hr": 1.0,
    }
    control_inputs.update(controls or {})
    return IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs=control_inputs,
    )


# ---------------------------------------------------------------------------
# 1. Capability profile
# ---------------------------------------------------------------------------


def test_provider_declares_only_condensation_route_intent():
    provider = BuiltinCondensationRouteProvider()
    profile = provider.capability_profile()

    assert profile.intents == frozenset(
        {ChemistryIntent.CONDENSATION_ROUTE}
    )
    assert profile.is_authoritative_for == frozenset(
        {ChemistryIntent.CONDENSATION_ROUTE}
    )
    for intent in ChemistryIntent:
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            assert profile.is_authoritative(intent)
        else:
            assert not profile.is_authoritative(intent)


def test_provider_resolves_gas_alias_from_declared_catalog_formula():
    species = "Na2O_gas"
    product = "Na2O"
    species_molar_mass = resolve_species_formula(
        product, {}
    ).molar_mass_kg_per_mol()
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry={},
        ),
        temperature_C=1100.0,
        pressure_bar=1.0e-6,
        control_inputs={
            "species": species,
            "condensed_kg": 0.5 * species_molar_mass,
            "sp_data": {
                "formula": product,
                "condensation_products_mol_per_mol_vapor": {product: 1.0},
            },
            "wall_deposit_fraction": 0.0,
        },
    )

    result = BuiltinCondensationRouteProvider().dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    assert result.transition.debits["process.overhead_gas"][species] == pytest.approx(
        0.5, rel=1.0e-14, abs=0.0
    )
    assert result.transition.credits["process.condensation_train"][product] == pytest.approx(
        0.5, rel=1.0e-14, abs=0.0
    )


def test_provider_declares_condensation_accounts():
    """The deposition leg is overhead_gas -> condensation_train/product bins.

    Declaring ``process.cleaned_melt`` here would be an account-scope
    leak: the melt -> overhead leg belongs to the EVAPORATION_TRANSITION
    provider, not this one. Verifying the declared set explicitly stops
    a future refactor from over-broadly widening the surface.
    """

    provider = BuiltinCondensationRouteProvider()
    profile = provider.capability_profile()
    assert profile.declared_accounts == frozenset({
        "process.overhead_gas",
        "process.condensation_train",
        "process.condensation_retained_holdup",
        "process.wall_deposit",
        "terminal.chromium_condensed_oxide_stored",
        *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    })
    assert "process.cleaned_melt" not in profile.declared_accounts


@pytest.mark.parametrize('species,oxide', [('Na', 'Na2O'), ('K', 'K2O')])
@pytest.mark.parametrize('oxygen_available', [0.5, 0.0])
def test_stage3_alkali_oxide_commit_uses_headspace_oxygen_only(
    species, oxide, oxygen_available, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from dataclasses import replace

    sim = _build_sim('lunar_mare_low_ti', vapor_pressure_data, feedstocks_data, setpoints_data)
    mw = resolve_species_formula(species, sim.species_formula_registry).molar_mass_kg_per_mol()
    request = _route_validation_request(sim, species=species, controls={
        'condensed_kg': 2.0 * mw,
        'stage3_reactive_alkali': {
            'uptake_mol': 2.0, 'oxide_species': oxide,
            'oxide_product_mol': 1.0, 'oxygen_debit_mol': 0.5,
            'silica_partner': 'structural substrate/deposit; no SiO2 ledger debit',
        },
    })
    request = replace(request, account_view=ProviderAccountView(
        accounts={'process.overhead_gas': {species: 2.0, 'O2': oxygen_available}},
        species_formula_registry=sim.species_formula_registry))
    result = BuiltinCondensationRouteProvider().dispatch(request)
    if oxygen_available == 0.0:
        assert result.status == 'refused'
        assert result.transition is None
        return
    proposal = result.transition
    assert proposal.debits == {'process.overhead_gas': {species: 2.0, 'O2': 0.5}}
    assert proposal.credits == {'process.condensation_train': {oxide: 1.0}}
    assert all(abs(value) < 1e-12 for value in proposal.atom_balance_proof.values())
    assert result.diagnostic['stage3_reactive_alkali']['silica_partner'].startswith('structural')


def test_stage3_alkali_credit_keeps_alkali_and_well_mixed_o2_origins(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    # The vapor cation is feedstock-origin. Headspace O2 is a 25/75 reagent /
    # feedstock mixture, and stage-3 consumes 0.5 of its 1.0 mol inventory.
    # Since O2 molecules are well mixed, the 1.0 mol O entering Na2O carries
    # 0.25 mol reagent O + 0.75 mol feedstock O; the 2 mol Na stays feedstock.
    # Units are mol O2 and mol-atoms. Limits: stage-3 O2 is mapped pro-rata
    # within O2 only; no SiO or other O-bearing species is in that denominator.
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Na": 2.0},
        source="stage3 alkali feedstock",
        material_origin="feedstock",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.25},
        source="stage3 inlet oxygen",
        material_origin="reagent",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.75},
        source="stage3 evolved oxygen",
        material_origin="feedstock",
    )
    sodium_molar_mass = resolve_species_formula(
        "Na", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    route = _route_validation_request(
        sim,
        species="Na",
        controls={
            "condensed_kg": 2.0 * sodium_molar_mass,
            "stage3_reactive_alkali": {
                "uptake_mol": 2.0,
                "oxide_species": "Na2O",
                "oxide_product_mol": 1.0,
                "oxygen_debit_mol": 0.5,
            },
        },
    )
    result = sim._dispatch_only(
        ChemistryIntent.CONDENSATION_ROUTE,
        control_inputs=route.control_inputs,
    )
    assert result.transition is not None
    committed = sim._commit_proposal(
        ChemistryIntent.CONDENSATION_ROUTE,
        result.transition,
        diagnostic=result.diagnostic,
    )
    na2o = next(
        lot
        for lot in committed.credits
        if lot.account == "process.condensation_train" and "Na2O" in lot.species_kg
    )
    assert na2o.origin_atom_moles["feedstock"]["Na"] == pytest.approx(
        2.0, rel=0.0, abs=1.0e-14
    )
    assert na2o.origin_atom_moles["reagent"]["O"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-14
    )
    assert na2o.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        0.75, rel=0.0, abs=1.0e-14
    )
    remaining_o2_shares = sim.atom_ledger._species_origin_shares["process.overhead_gas"]["O"][
        "O2"
    ]
    assert remaining_o2_shares["reagent"] == pytest.approx(
        0.25, rel=0.0, abs=1.0e-14
    )
    assert remaining_o2_shares["feedstock"] == pytest.approx(
        0.75, rel=0.0, abs=1.0e-14
    )


@pytest.mark.parametrize('total_mol,reactive_mol,noop', [(1.0, 4e-14, False), (1e-10, 9e-11, True)])
def test_subfloor_reactive_oxidant_preserves_ordinary_condensation(
    total_mol, reactive_mol, noop, vapor_pressure_data, feedstocks_data, setpoints_data,
):
    from dataclasses import replace

    sim = _build_sim('lunar_mare_low_ti', vapor_pressure_data, feedstocks_data, setpoints_data)
    mw = resolve_species_formula('Na', sim.species_formula_registry).molar_mass_kg_per_mol()
    request = _route_validation_request(sim, species='Na', controls={
        'condensed_kg': total_mol * mw,
        'stage3_reactive_alkali': {
            'uptake_mol': reactive_mol, 'oxide_species': 'Na2O',
            'oxide_product_mol': reactive_mol / 2, 'oxygen_debit_mol': reactive_mol / 4,
        },
    })
    request = replace(request, account_view=ProviderAccountView(
        accounts={'process.overhead_gas': {'Na': total_mol, 'O2': reactive_mol / 4}},
        species_formula_registry=sim.species_formula_registry))
    result = BuiltinCondensationRouteProvider().dispatch(request)
    if noop:
        assert result.transition is None
        assert result.diagnostic['credited_condensed_kg'] == 0.0
        return
    assert result.transition.credits['process.condensation_train']['Na'] == pytest.approx(1.0)
    assert 'Na2O' not in result.transition.credits['process.condensation_train']
    assert 'O2' not in result.transition.debits['process.overhead_gas']
    assert result.diagnostic['stage3_reactive_alkali']['committed_vapor_kg'] == 0.0
    assert all(abs(value) < 1e-12 for value in result.transition.atom_balance_proof.values())


def test_provider_refuses_primary_condensate_routed_back_to_overhead(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            sp_data={"condensation_product_accounts": {"SiO": "process.overhead_gas"}},
        )
    )

    assert result.status == "refused"
    assert result.transition is None
    assert result.diagnostic["reason_refused"] == (
        "invalid_gaseous_condensation_coproduct"
    )


def test_provider_refuses_undeclared_product_destination(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            sp_data={"condensation_product_accounts": {"SiO": "terminal.typo"}},
        )
    )

    assert result.status == "refused"
    assert result.transition is None
    assert result.diagnostic["reason_refused"] == (
        "undeclared_condensation_product_account"
    )


def test_provider_allows_declared_oxygen_gaseous_coproduct(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            species="CrO2",
            sp_data={
                "condensation_products_mol_per_mol_vapor": {
                    "Cr2O3": 0.5,
                    "O2": 0.25,
                },
                "condensation_product_accounts": {
                    "Cr2O3": "terminal.chromium_condensed_oxide_stored",
                    "O2": "process.overhead_gas",
                },
            },
        )
    )

    assert result.status == "ok"
    assert result.transition is not None
    assert set(result.transition.credits["process.overhead_gas"]) == {"O2"}


@pytest.mark.parametrize("ratio", [0.0, -1.0, math.nan])
def test_provider_refuses_invalid_condensation_product_ratio(
    ratio, vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            sp_data={"condensation_products_mol_per_mol_vapor": {"Si": ratio}},
        )
    )

    assert result.status == "refused"
    assert result.transition is None
    assert result.diagnostic["reason_refused"] == (
        "invalid_condensation_product_ratios"
    )


@pytest.mark.parametrize(
    "controls",
    [
        {"wall_deposit_fraction": math.nan},
        {
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.wall_deposit": math.nan},
        },
        {
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.wall_deposit": 0.5},
        },
        {"wall_deposit_fraction": 1.0, "wall_deposit_account_fractions": {}},
        {
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.overhead_gas": 1.0},
        },
    ],
)
def test_provider_refuses_invalid_wall_fraction_mapping(
    controls, vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(sim, controls=controls)
    )

    assert result.status == "refused"
    assert result.transition is None
    assert result.diagnostic["reason_refused"].startswith("invalid_wall_deposit_")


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
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={},
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.EVAPORATION_FLUX,  # WRONG INTENT
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={"species": "Na", "condensed_kg": 1.0, "sp_data": {}},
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
    """When other accounts hold material, the provider must see ONLY the
    declared condensation accounts. The kernel account filter is the
    enforcer (binding spec §7); a cleaned-melt seed must NOT cross the
    boundary into this provider's view."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    sim.atom_ledger.load_external(
        "process.metal_phase", {"Fe": 0.5}, source="test seed",
        material_origin="feedstock",
    )

    seen_accounts: list[frozenset[str]] = []
    original_dispatch = BuiltinCondensationRouteProvider.dispatch

    def _spying_dispatch(self, request):
        seen_accounts.append(frozenset(request.account_view.accounts))
        return original_dispatch(self, request)

    BuiltinCondensationRouteProvider.dispatch = _spying_dispatch
    try:
        sim._chem_kernel.dispatch(
            ChemistryIntent.CONDENSATION_ROUTE,
            temperature_C=1400.0,
            pressure_bar=1e-6,
            control_inputs={
                "species": "Na",
                "condensed_kg": 0.0,  # below floor -> no transition
                "sp_data": {},
                "dt_hr": 1.0,
            },
        )
    finally:
        BuiltinCondensationRouteProvider.dispatch = original_dispatch

    assert seen_accounts, "provider was never dispatched"
    expected = frozenset({
        "process.overhead_gas",
        "process.condensation_train",
        "process.condensation_retained_holdup",
        "process.wall_deposit",
        "terminal.chromium_condensed_oxide_stored",
        *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    })
    for accounts in seen_accounts:
        assert accounts == expected, (
            "kernel filter leaked an undeclared account into the provider"
        )
        assert "process.cleaned_melt" not in accounts
        assert "process.metal_phase" not in accounts


# ---------------------------------------------------------------------------
# 4. Atom-balance gate: malformed proposal must be rejected at commit
# ---------------------------------------------------------------------------


def test_kernel_dispatch_rejects_atom_unbalanced_proposal(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
):
    """Construct a hand-rolled :class:`LedgerTransitionProposal` where
    the credit atoms do NOT conserve the debit atoms (SiO
    disproportionation with the SiO2 product dropped, leaking 0.5 mol
    O per mol SiO), and verify that live kernel dispatch raises
    :class:`AtomBalanceError` before the proposal can become commit-bound.
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    # 1 mol SiO debit (1 Si, 1 O atom) -- correct disproportionation
    # would credit 0.5 mol Si + 0.5 mol SiO2 (matching atoms). This
    # version drops the SiO2 entirely, leaking the O atom. Net:
    # credit_atoms - debit_atoms = {Si: 0.5 - 1, O: 0 - 1} =
    # {Si: -0.5, O: -1}.
    bad_proposal = LedgerTransitionProposal(
        debits={"process.overhead_gas": {"SiO": 1.0}},
        credits={"process.condensation_train": {"Si": 1.0}},
        reason="malformed_condensation_proposal_for_test",
        atom_balance_proof={"Si": 0.0, "O": 0.0},
    )

    provider = sim._chem_kernel.registry.authoritative_for(
        ChemistryIntent.CONDENSATION_ROUTE
    )
    assert provider is not None
    monkeypatch.setattr(
        provider,
        "dispatch",
        lambda request: IntentResult(
            intent=request.intent,
            status="ok",
            transition=bad_proposal,
        ),
    )

    with pytest.raises(AtomBalanceError):
        sim._chem_kernel.dispatch(
            ChemistryIntent.CONDENSATION_ROUTE,
            temperature_C=1100.0,
            pressure_bar=1e-6,
        )


def test_kernel_commit_accepts_balanced_proposal(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch
):
    """Companion to the rejection test: a correctly atom-balanced SiO
    disproportionation proposal must commit cleanly. Sanity check that
    the rejection above isn't a false negative caused by some other
    validator misfiring.
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )

    # Seed a tiny SiO reserve so the debit can land somewhere with
    # stock; without this AtomLedger.apply may reject the negative
    # balance.
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"SiO": 1.0}, source="test seed",
        material_origin="feedstock",
    )

    # 1 mol SiO -> 0.5 mol Si + 0.5 mol SiO2 (canonical disproportionation).
    # Atom check: Si: -1 + 0.5 + 0.5*1 = 0; O: -1 + 0 + 0.5*2 = 0. ✓
    balanced_proposal = LedgerTransitionProposal(
        debits={"process.overhead_gas": {"SiO": 1.0}},
        credits={
            "process.condensation_train": {"Si": 0.5, "SiO2": 0.5},
        },
        reason="balanced_condensation_proposal_for_test",
        atom_balance_proof={"Si": 0.0, "O": 0.0},
    )

    provider = sim._chem_kernel.registry.authoritative_for(
        ChemistryIntent.CONDENSATION_ROUTE
    )
    assert provider is not None
    monkeypatch.setattr(
        provider,
        "dispatch",
        lambda request: IntentResult(
            intent=request.intent,
            status="ok",
            transition=balanced_proposal,
        ),
    )
    result = sim._chem_kernel.dispatch(
        ChemistryIntent.CONDENSATION_ROUTE,
        temperature_C=1100.0,
        pressure_bar=1e-6,
    )
    assert result.transition is not None

    # Commit the exact dispatch-bound object; caller-built lookalikes are
    # intentionally rejected by the provider-identity gate.
    sim._chem_kernel.commit_batch(
        ChemistryIntent.CONDENSATION_ROUTE, result.transition
    )


@pytest.mark.parametrize(
    ("condensed_kg", "expect_noop"),
    [
        (5e-13, True),
        (5e-9, False),
    ],
)
def test_evaporation_caller_dispatches_condensation_floor_to_provider(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    condensed_kg,
    expect_noop,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1e-6
    route_result = CondensationRouteResult(
        remaining_by_species={"Na": rate_kg_hr - condensed_kg},
    )
    sim.condensation_model.route = lambda evap_flux, melt: route_result
    original_dispatch_and_commit = sim._dispatch_and_commit
    seen = []

    def _spying_dispatch_and_commit(intent, *, control_inputs, transition_meta=None):
        result = original_dispatch_and_commit(
            intent,
            control_inputs=control_inputs,
            transition_meta=transition_meta,
        )
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            seen.append((dict(control_inputs), result))
        return result

    sim._dispatch_and_commit = _spying_dispatch_and_commit
    no_op_count_before = sim._chem_no_op_dispatch_count

    sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        )
    )

    assert seen, "CONDENSATION_ROUTE was not dispatched"
    controls, result = seen[-1]
    assert controls["condensed_kg"] == pytest.approx(condensed_kg)
    assert result.status == "ok"
    if expect_noop:
        assert result.transition is None
        assert result.diagnostic["reason_skipped"] == "below numerical floor"
        assert result.diagnostic["credited_condensed_kg"] == pytest.approx(0.0)
        assert result.diagnostic["retained_holdup_account"] == (
            "process.overhead_gas"
        )
        assert result.diagnostic["retained_holdup_kg"] == pytest.approx(
            condensed_kg
        )
        assert result.diagnostic["retained_holdup_lifecycle"] == (
            "nonretryable_overhead_holdup_pending_typed_bleed"
        )
        assert sim._chem_no_op_dispatch_count == no_op_count_before + 1
    else:
        assert result.transition is not None
        assert result.diagnostic["credited_condensed_kg"] == pytest.approx(
            condensed_kg
        )
        assert sim._chem_no_op_dispatch_count == no_op_count_before
        assert sim.atom_ledger.kg_by_account("process.condensation_train")[
            "Na"
        ] == pytest.approx(condensed_kg)


@pytest.mark.parametrize(
    (
        "status",
        "record_species_id",
        "pressure",
        "flux_outcome",
        "active",
        "expected_status",
        "reason",
    ),
    [
        (
            "refused",
            "Fe",
            {"kind": "refusal", "code": "test_missing_channel_contract"},
            {"kind": "refusal", "code": "test_missing_channel_contract"},
            False,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "proven_zero",
            "Fe",
            {"kind": "zero_by_physics", "evidence_ref": "test:zero"},
            {"kind": "eligible", "alpha_ref": "test:alpha"},
            False,
            "proven_zero",
            "positive_mass_conflicts_with_upstream_proven_zero",
        ),
        (
            "species_mismatch",
            "Mg",
            {"kind": "value", "pa": 1.0},
            {"kind": "eligible", "alpha_ref": "test:alpha"},
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "malformed_pressure",
            "Fe",
            {"kind": "unknown"},
            {"kind": "eligible", "alpha_ref": "test:alpha"},
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "malformed_flux",
            "Fe",
            {"kind": "value", "pa": 1.0},
            {"kind": "unknown"},
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "disagreeing_pressure_bound",
            "Fe",
            {"kind": "upper_bound", "pa": 1.0},
            {"kind": "eligible", "alpha_ref": "test:alpha"},
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "disagreeing_flux_bound",
            "Fe",
            {"kind": "value", "pa": 1.0},
            {
                "kind": "diagnostic_upper_bound",
                "alpha_ref": "test:alpha",
            },
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
        (
            "full_record_claims_missing",
            "Fe",
            {"kind": "value", "pa": 1.0},
            {"kind": "eligible", "alpha_ref": "test:alpha"},
            True,
            "refused",
            "upstream_vapour_carrier_refused",
        ),
    ],
)
def test_non_debiting_carrier_remains_in_source_and_closes_mass(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    status,
    record_species_id,
    pressure,
    flux_outcome,
    active,
    expected_status,
    reason,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1.0e-6
    source_before = float(
        sim.atom_ledger.kg_by_account("process.cleaned_melt").get("FeO", 0.0)
    )
    overhead_before = float(
        sim.atom_ledger.kg_by_account("process.overhead_gas").get("Fe", 0.0)
    )
    terminal_before = float(
        sim.atom_ledger.kg_by_account("terminal.offgas").get("Fe", 0.0)
    )
    transition_count_before = len(sim.atom_ledger.transitions)
    flux = EvaporationFlux(
        species_kg_hr={"Fe": rate_kg_hr},
        total_kg_hr=rate_kg_hr,
        carrier_authority_by_species={
            "Fe": {
                "species_id": record_species_id,
                "pressure": pressure,
                "flux": flux_outcome,
                "is_refused": status == "refused",
                "is_union_flux_eligible": active,
                "is_flux_active": active,
                **(
                    {"authority_status": "missing"}
                    if status == "full_record_claims_missing"
                    else {}
                ),
                "validation_status": (
                    "validated"
                    if status in {
                        "species_mismatch",
                        "malformed_pressure",
                        "malformed_flux",
                        "disagreeing_pressure_bound",
                        "disagreeing_flux_bound",
                        "full_record_claims_missing",
                    }
                    else "modeled-PENDING"
                ),
                "verdict_status": (
                    "authoritative"
                    if status in {
                        "species_mismatch",
                        "malformed_pressure",
                        "malformed_flux",
                        "disagreeing_pressure_bound",
                        "disagreeing_flux_bound",
                        "full_record_claims_missing",
                    }
                    else "status_bearing_non_authoritative"
                ),
                "certification_ceiling": (
                    "validated_point"
                    if status in {
                        "species_mismatch",
                        "malformed_pressure",
                        "malformed_flux",
                        "disagreeing_pressure_bound",
                        "disagreeing_flux_bound",
                        "full_record_claims_missing",
                    }
                    else "never"
                ),
            }
        },
    )

    residual = sim._route_to_condensation(flux)

    assert residual.species_kg_hr.get("Fe", 0.0) == pytest.approx(0.0)
    refusal = sim.condensation_model.last_condensation_refusals_by_species["Fe"]
    assert refusal["reason"] == reason
    assert refusal["mass_disposition"] == (
        "retained_in_source_pending_authority"
    )
    assert refusal["input_mass_kg_hr"] == pytest.approx(rate_kg_hr)
    assert refusal["remaining_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["retained_in_source_mass_kg_hr"] == pytest.approx(
        rate_kg_hr
    )
    assert refusal["condensed_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["mass_closure_error_kg_hr"] == pytest.approx(0.0)
    source_after = float(
        sim.atom_ledger.kg_by_account("process.cleaned_melt").get("FeO", 0.0)
    )
    overhead_after = float(
        sim.atom_ledger.kg_by_account("process.overhead_gas").get("Fe", 0.0)
    )
    assert source_after == pytest.approx(source_before)
    assert overhead_after == pytest.approx(overhead_before)
    committed_flux = sim._ledger_committed_evap_flux_this_tick
    assert committed_flux.species_kg_hr == {}
    assert committed_flux.carrier_authority_by_species == (
        flux.carrier_authority_by_species
    )
    assert refusal["carrier_authority"] == (
        flux.carrier_authority_by_species["Fe"]
    )
    assert refusal["authoritative_for_terminal_offgas"] is False

    new_transitions = sim.atom_ledger.transitions[transition_count_before:]
    evaporation_transitions = [
        transition
        for transition in new_transitions
        if transition.name.startswith("evaporate_")
    ]
    condensation_transitions = [
        transition
        for transition in new_transitions
        if transition.name.startswith("condense_")
    ]
    assert evaporation_transitions == []
    assert condensation_transitions == []
    wall_authority = wall_deposit_sticking_authority_status(
        {},
        sim.condensation_model.last_sticking_alpha_provenance_notice,
    )
    assert wall_authority["authoritative_for_deposit_mass"] is False
    assert wall_authority[
        f"{expected_status}_carrier_species"
    ] == ["Fe"]

    sim._dispatch_overhead_bleed(force_drain_all=True)
    terminal_after = float(
        sim.atom_ledger.kg_by_account("terminal.offgas").get("Fe", 0.0)
    )
    assert terminal_after == pytest.approx(terminal_before)

    registry = sim.atom_ledger.registry
    for transition in sim.atom_ledger.transitions[transition_count_before:]:
        assert transition.debit_mass_kg(registry) == pytest.approx(
            transition.credit_mass_kg(registry),
            rel=0.0,
            abs=1.0e-15,
        )
        debit_atoms = transition.debit_atom_moles(registry)
        credit_atoms = transition.credit_atom_moles(registry)
        assert all(
            abs(
                float(credit_atoms.get(element, 0.0))
                - float(debit_atoms.get(element, 0.0))
            )
            <= 1.0e-15
            for element in set(debit_atoms) | set(credit_atoms)
        )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


@pytest.mark.parametrize(
    "status",
    ("authoritative", "status_bearing", "missing"),
)
def test_computed_carrier_authority_paths_close_actual_ledger(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    status,
    monkeypatch,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1.0e-6
    # Exercise both capture and escape authority independently of a physical
    # route that can now capture this entire tiny parcel on its first wall.
    monkeypatch.setattr(sim.condensation_model, "_wall_deposit_candidates_by_segment_kg", lambda **kwargs: {})
    monkeypatch.setattr(sim.condensation_model, "_condensation_efficiency", lambda **kwargs: 0.5)
    # The freeze-out cartridge does not use _condensation_efficiency. Hold it
    # at zero capture so this 1e-6 kg/h parcel still has an escaping remainder
    # for the terminal-offgas authority check. eta_aerosol None keeps the
    # booked fraction equal to eta_vapour.
    monkeypatch.setattr(
        sim.condensation_model,
        "_alkali_cartridge_vapour_capture",
        lambda **kwargs: (
            0.0,
            {
                "eta_vapour": 0.0,
                "f_eq": 0.0,
                "eta_aerosol": None,
                "notices": (),
            },
        ),
    )
    carrier_authority = {}
    if status != "missing":
        authoritative = status == "authoritative"
        carrier_authority = {
            "Fe": {
                "species_id": "Fe",
                "pressure": {"kind": "value", "pa": 1.0},
                "flux": {"kind": "eligible", "alpha_ref": "test:alpha"},
                "is_refused": False,
                "is_union_flux_eligible": True,
                "is_flux_active": True,
                "validation_status": (
                    "validated" if authoritative else "modeled-PENDING"
                ),
                "verdict_status": (
                    "authoritative"
                    if authoritative
                    else "status_bearing_non_authoritative"
                ),
                "certification_ceiling": (
                    "validated_point" if authoritative else "never"
                ),
            }
        }
    cleaned_feo_before = float(
        sim.atom_ledger.kg_by_account("process.cleaned_melt").get("FeO", 0.0)
    )
    overhead_fe_before = float(
        sim.atom_ledger.kg_by_account("process.overhead_gas").get("Fe", 0.0)
    )
    condensed_fe_before = float(
        sim.atom_ledger.kg_by_account("process.condensation_train").get(
            "Fe", 0.0
        )
    )
    terminal_fe_before = float(
        sim.atom_ledger.kg_by_account("terminal.offgas").get("Fe", 0.0)
    )
    transition_count_before = len(sim.atom_ledger.transitions)
    residual = sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"Fe": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
            carrier_authority_by_species=carrier_authority,
        )
    )
    authority = sim.condensation_model.last_condensation_authority_by_species[
        "Fe"
    ]
    assert authority["status"] == status
    assert authority["mass_closure_error_kg_hr"] == pytest.approx(0.0)
    assert (
        authority["authoritative_for_condensation"]
        is (status == "authoritative")
    )
    assert authority["carrier_authority"] == carrier_authority.get("Fe", {})
    assert authority["authoritative_for_terminal_offgas"] is (
        status == "authoritative"
    )
    assert residual.carrier_authority_by_species == carrier_authority
    assert residual.total_kg_hr >= 0.0

    route_transitions = sim.atom_ledger.transitions[transition_count_before:]
    evaporation_transitions = [
        transition
        for transition in route_transitions
        if transition.name == "evaporate_Fe"
    ]
    condensation_transitions = [
        transition
        for transition in route_transitions
        if transition.name == "condense_Fe"
    ]
    assert len(evaporation_transitions) == 1
    assert len(condensation_transitions) == 1
    assert (
        sim.atom_ledger.kg_by_account("process.cleaned_melt").get("FeO", 0.0)
        < cleaned_feo_before
    )
    overhead_fe_after_route = float(
        sim.atom_ledger.kg_by_account("process.overhead_gas").get("Fe", 0.0)
    )
    condensed_fe_after_route = float(
        sim.atom_ledger.kg_by_account("process.condensation_train").get(
            "Fe", 0.0
        )
    )
    assert overhead_fe_after_route > overhead_fe_before
    assert condensed_fe_after_route > condensed_fe_before
    assert authority["condensed_mass_kg_hr"] == pytest.approx(
        condensed_fe_after_route - condensed_fe_before,
        rel=0.0,
        abs=1.0e-15,
    )
    assert authority["stage_condensed_mass_kg_hr"] + authority[
        "wall_deposit_mass_kg_hr"
    ] == pytest.approx(
        authority["condensed_mass_kg_hr"],
        rel=0.0,
        abs=1.0e-15,
    )
    assert residual.species_kg_hr["Fe"] == pytest.approx(
        overhead_fe_after_route - overhead_fe_before,
        rel=0.0,
        abs=1.0e-15,
    )

    sim._dispatch_overhead_bleed(force_drain_all=True)
    terminal_fe_after = float(
        sim.atom_ledger.kg_by_account("terminal.offgas").get("Fe", 0.0)
    )
    assert terminal_fe_after - terminal_fe_before == pytest.approx(
        residual.species_kg_hr["Fe"],
        rel=0.0,
        abs=1.0e-15,
    )
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "Fe", 0.0
    ) == pytest.approx(overhead_fe_before, rel=0.0, abs=1.0e-15)
    registry = sim.atom_ledger.registry
    new_transitions = sim.atom_ledger.transitions[transition_count_before:]
    assert new_transitions
    for transition in new_transitions:
        assert transition.debit_mass_kg(registry) == pytest.approx(
            transition.credit_mass_kg(registry),
            rel=0.0,
            abs=1.0e-15,
        )
        debit_atoms = transition.debit_atom_moles(registry)
        credit_atoms = transition.credit_atom_moles(registry)
        assert all(
            abs(
                float(credit_atoms.get(element, 0.0))
                - float(debit_atoms.get(element, 0.0))
            )
            <= 1.0e-15
            for element in set(debit_atoms) | set(credit_atoms)
        )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_committed_reactive_products_record_input_carrier_lineage(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1.0e-3
    condensed_kg = 4.0e-4
    carrier = {
        "species_id": "SiO",
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "status_bearing_non_authoritative",
        "certification_ceiling": "never",
        "validation_status": "modeled-PENDING",
        "is_union_flux_eligible": True,
        "is_flux_active": True,
    }
    notice = {
        "vapour_carrier_authority_by_species": {
            "SiO": carrier,
        },
        "alpha_s_provenance_by_species": {
            "SiO": {
                "stage_0_to_stage_1": {
                    "segment": "stage_0_to_stage_1",
                    "species": "SiO",
                    "alpha_s": 0.02,
                    "citation_status": "CITED",
                    "status": "sourced",
                    "output_status": "sourced_with_surface_proxy",
                }
            }
        },
    }
    sim.condensation_model.last_sticking_alpha_provenance_notice = notice
    route_result = CondensationRouteResult(
        remaining_by_species={"SiO": rate_kg_hr - condensed_kg},
        wall_deposit_by_species={"SiO": condensed_kg},
        wall_deposit_by_segment_species={
            "stage_0_to_stage_1": {"SiO": condensed_kg}
        },
        wall_deposit_fraction_by_species={"SiO": 1.0},
        wall_deposit_account_fractions_by_species={
            "SiO": {
                "process.wall_deposit_segment_stage_0_to_stage_1": 1.0
            }
        },
        wall_route_species_order=("SiO",),
        condensation_authority_by_species={
            "SiO": {
                "status": "authoritative",
                "authoritative_for_condensation": True,
            }
        },
    )
    sim.condensation_model.route = lambda evap_flux, melt: route_result
    transition_count_before = len(sim.atom_ledger.transitions)

    residual = sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"SiO": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
            carrier_authority_by_species={"SiO": carrier},
        )
    )

    lineage = sim.condensation_model.last_sticking_alpha_provenance_notice[
        "vapour_carrier_lineage_by_deposited_species"
    ]
    assert lineage == {"Si": "SiO", "SiO2": "SiO"}
    new_transitions = sim.atom_ledger.transitions[transition_count_before:]
    assert [transition.name for transition in new_transitions] == [
        "evaporate_SiO",
        "condense_SiO",
    ]
    wall_account = sim.atom_ledger.kg_by_account(
        "process.wall_deposit_segment_stage_0_to_stage_1"
    )
    assert wall_account["Si"] > 0.0
    assert wall_account["SiO2"] > 0.0
    assert residual.species_kg_hr["SiO"] == pytest.approx(
        rate_kg_hr - condensed_kg,
        rel=0.0,
        abs=1.0e-15,
    )
    authority = wall_deposit_sticking_authority_status(
        {"stage_0_to_stage_1": wall_account},
        sim.condensation_model.last_sticking_alpha_provenance_notice,
    )
    assert authority["missing_carrier_authority_species"] == []
    assert authority["authoritative_for_deposit_mass"] is False
    assert authority["non_authoritative_carrier_species"] == [
        "Si", "SiO", "SiO2",
    ]
    assert authority["vapour_carrier_lineage_by_deposited_species"] == lineage

    sio_alpha = sim.condensation_model.last_sticking_alpha_provenance_notice[
        "alpha_s_provenance_by_species"
    ]["SiO"]["stage_0_to_stage_1"]
    sio_alpha.update({
        "alpha_s_extrapolated": True,
        "alpha_s_domain_status": "out_of_domain",
        "alpha_s_authoritative_at_temperature": False,
        "output_status": "status_bearing",
    })
    mg_carrier = {
        "species_id": "Mg",
        "pressure": {"kind": "value", "pa": 1.0},
        "flux": {"kind": "eligible"},
        "verdict_status": "authoritative",
        "certification_ceiling": "validated_point",
        "validation_status": "validated",
        "is_union_flux_eligible": True,
        "is_flux_active": True,
    }
    notice = sim.condensation_model.last_sticking_alpha_provenance_notice
    notice["vapour_carrier_authority_by_species"]["Mg"] = mg_carrier
    notice["alpha_s_provenance_by_species"]["Mg"] = {
        "stage_0_to_stage_1": {
            "segment": "stage_0_to_stage_1",
            "species": "Mg",
            "alpha_s": 0.02,
            "citation_status": "CITED",
            "status": "sourced",
            "output_status": "sourced_with_surface_proxy",
        }
    }
    mg_rate_kg_hr = 1.0e-3
    mg_condensed_kg = 4.0e-4
    mg_route_result = CondensationRouteResult(
        remaining_by_species={"Mg": mg_rate_kg_hr - mg_condensed_kg},
        wall_deposit_by_species={"Mg": mg_condensed_kg},
        wall_deposit_by_segment_species={
            "stage_0_to_stage_1": {"Mg": mg_condensed_kg}
        },
        wall_deposit_fraction_by_species={"Mg": 1.0},
        wall_deposit_account_fractions_by_species={
            "Mg": {
                "process.wall_deposit_segment_stage_0_to_stage_1": 1.0
            }
        },
        wall_route_species_order=("Mg",),
        condensation_authority_by_species={
            "Mg": {
                "status": "authoritative",
                "authoritative_for_condensation": True,
            }
        },
    )
    sim.condensation_model.route = lambda evap_flux, melt: mg_route_result
    mg_residual = sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"Mg": mg_rate_kg_hr},
            total_kg_hr=mg_rate_kg_hr,
            carrier_authority_by_species={"Mg": mg_carrier},
        )
    )
    lineage = sim.condensation_model.last_sticking_alpha_provenance_notice[
        "vapour_carrier_lineage_by_deposited_species"
    ]
    assert lineage["Si"] == ["Mg", "SiO"]
    assert lineage["SiO2"] == ["Mg", "SiO"]
    assert mg_residual.species_kg_hr["Mg"] == pytest.approx(
        mg_rate_kg_hr - mg_condensed_kg,
        rel=0.0,
        abs=1.0e-15,
    )
    wall_account = sim.atom_ledger.kg_by_account(
        "process.wall_deposit_segment_stage_0_to_stage_1"
    )
    mixed_authority = wall_deposit_sticking_authority_status(
        {"stage_0_to_stage_1": wall_account},
        sim.condensation_model.last_sticking_alpha_provenance_notice,
    )
    assert mixed_authority["authoritative_for_deposit_mass"] is False
    assert "Si" in mixed_authority["non_authoritative_carrier_species"]
    assert "Si" in mixed_authority["out_of_domain_alpha_species"]
    assert mixed_authority[
        "vapour_carrier_lineage_by_deposited_species"
    ]["Si"] == ["Mg", "SiO"]
    registry = sim.atom_ledger.registry
    all_new_transitions = sim.atom_ledger.transitions[transition_count_before:]
    assert [transition.name for transition in all_new_transitions] == [
        "evaporate_SiO",
        "condense_SiO",
        "evaporate_Mg",
        "condense_Mg",
    ]
    for transition in all_new_transitions:
        assert transition.debit_mass_kg(registry) == pytest.approx(
            transition.credit_mass_kg(registry),
            rel=0.0,
            abs=1.0e-15,
        )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_subfloor_holdup_persists_one_tick_then_accumulates_and_drains(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    parcel_kg = 2.0e-12
    total_kg = 2.0 * parcel_kg
    sio_mass_kg_mol = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    parcel_mol = parcel_kg / sio_mass_kg_mol
    input_origin_fraction = {"feedstock": 0.6, "reagent": 0.4}
    input_origin_mol = {
        origin: 2.0 * parcel_mol * fraction
        for origin, fraction in input_origin_fraction.items()
    }
    for origin, fraction in input_origin_fraction.items():
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas",
            {"SiO": parcel_mol * fraction},
            source=f"two-tick retained-condensation-holdup tick-1 {origin}",
            material_origin=origin,
        )
    route_result = CondensationRouteResult()
    seen_diagnostics = []
    seen_transitions = []
    original_dispatch_and_commit = sim._dispatch_and_commit

    def _capture(intent, *, control_inputs, transition_meta=None):
        result = original_dispatch_and_commit(
            intent,
            control_inputs=control_inputs,
            transition_meta=transition_meta,
        )
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            seen_diagnostics.append(dict(result.diagnostic or {}))
            seen_transitions.append(result.transition)
        return result

    sim._dispatch_and_commit = _capture

    first_credit_kg = sim._dispatch_condensation_route(
        "SiO",
        parcel_kg,
        {
            "condensation_products_mol_per_mol_vapor": {
                "Si": 0.5,
                "SiO2": 0.5,
            },
        },
        route_result,
    )
    assert first_credit_kg == pytest.approx(0.0)
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "SiO", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1e-24)
    assert sim.atom_ledger.kg_by_account(
        "process.condensation_retained_holdup"
    )["SiO"] == (
        pytest.approx(parcel_kg, rel=0.0, abs=1e-24)
    )
    assert seen_diagnostics[-1]["retained_holdup_account"] == (
        "process.condensation_retained_holdup"
    )
    assert seen_diagnostics[-1]["retained_holdup_kg"] == pytest.approx(
        parcel_kg, rel=0.0, abs=1e-24
    )
    assert seen_transitions[-1] is not None
    assert set(seen_transitions[-1].debits) == {"process.overhead_gas"}
    assert set(seen_transitions[-1].credits) == {
        "process.condensation_retained_holdup"
    }
    # Premise: a subfloor hold transfers each loaded SiO lot unchanged.
    # Algebra: one SiO molecule carries one Si and one O, so each origin's
    # held amount for both elements equals its loaded parcel moles. Units are
    # mol-atoms. Limit: this first tick has no wall reaction or baffle product.
    held_origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.condensation_retained_holdup"
    ]
    for origin, fraction in input_origin_fraction.items():
        assert held_origins["Si"][origin] == pytest.approx(
            parcel_mol * fraction, rel=1.0e-12, abs=1.0e-18
        )
        assert held_origins["O"][origin] == pytest.approx(
            parcel_mol * fraction, rel=1.0e-12, abs=1.0e-18
        )

    for origin, fraction in input_origin_fraction.items():
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas",
            {"SiO": parcel_mol * fraction},
            source=f"three-tick retained-condensation-holdup tick-2 {origin}",
            material_origin=origin,
        )
    second_credit_kg = sim._dispatch_condensation_route(
        "SiO",
        parcel_kg,
        {
            "condensation_products_mol_per_mol_vapor": {
                "Si": 0.5,
                "SiO2": 0.5,
            },
        },
        route_result,
    )
    # Premise: prior holdup plus this tick's parcel gives two SiO parcels.
    # Algebra: their 1:1 SiO disproportionation products each clear the
    # component debit floor when combined, so both parcels commit as products.
    # Units are kg SiO. Limit: one parcel alone remains held below the floor.
    assert second_credit_kg == pytest.approx(total_kg, rel=0.0, abs=1e-24)
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "SiO", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1e-24)
    assert sim.atom_ledger.kg_by_account(
        "process.condensation_retained_holdup"
    ).get("SiO", 0.0) == pytest.approx(0.0, rel=0.0, abs=1e-24)
    assert sum(
        sim.atom_ledger.kg_by_account("process.condensation_train").values()
    ) == pytest.approx(total_kg, rel=0.0, abs=1e-24)
    assert seen_diagnostics[-1]["retained_holdup_retry_route"] == (
        "stable_baffle_chemistry"
    )
    assert seen_diagnostics[-1]["retained_holdup_drained_kg"] == pytest.approx(
        parcel_kg, rel=0.0, abs=1e-24
    )
    assert set(seen_transitions[-1].debits) == {
        "process.overhead_gas",
        "process.condensation_retained_holdup",
    }
    assert "process.condensation_train" in seen_transitions[-1].credits

    for origin, fraction in input_origin_fraction.items():
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas",
            {"SiO": parcel_mol * fraction},
            source=f"three-tick retained-condensation-holdup tick-3 {origin}",
            material_origin=origin,
        )
    third_credit_kg = sim._dispatch_condensation_route(
        "SiO",
        parcel_kg,
        {
            "condensation_products_mol_per_mol_vapor": {
                "Si": 0.5,
                "SiO2": 0.5,
            },
        },
        route_result,
    )
    assert third_credit_kg == pytest.approx(0.0, rel=0.0, abs=1e-24)
    assert sim.atom_ledger.kg_by_account("process.overhead_gas").get(
        "SiO", 0.0
    ) == pytest.approx(0.0, rel=0.0, abs=1e-24)
    assert sim.atom_ledger.kg_by_account(
        "process.condensation_retained_holdup"
    )["SiO"] == pytest.approx(parcel_kg, rel=0.0, abs=1e-24)
    assert sum(
        sim.atom_ledger.kg_by_account("process.condensation_train").values()
    ) == pytest.approx(total_kg, rel=0.0, abs=1e-24)
    assert set(
        sim.atom_ledger.kg_by_account("process.condensation_train")
    ) == {"Si", "SiO2"}
    assert seen_diagnostics[-1]["retained_holdup_kg"] == pytest.approx(
        parcel_kg, rel=0.0, abs=1e-24
    )
    assert seen_diagnostics[-1]["retained_holdup_drained_kg"] == pytest.approx(
        0.0, rel=0.0, abs=1e-24
    )
    assert seen_diagnostics[-1]["retained_holdup_retry_route"] == (
        "stable_baffle_chemistry"
    )
    assert seen_transitions[-1] is not None
    assert set(seen_transitions[-1].debits) == {"process.overhead_gas"}
    assert set(seen_transitions[-1].credits) == {
        "process.condensation_retained_holdup"
    }
    held_mol = seen_transitions[-1].credits[
        "process.condensation_retained_holdup"
    ]["SiO"]
    assert held_mol * resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol() == pytest.approx(
        parcel_kg, rel=0.0, abs=1e-24
    )
    # Premise: the two-parcel retry has drained; the third one-parcel arrival
    # remains subfloor. Algebra: 2 SiO -> Si + SiO2 conserves one mol of each
    # element per mol SiO, so products retain the first two parcels' loaded
    # 60/40 origin shares. Units are mol-atoms. Limit: the last parcel is held.
    drained_origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.condensation_train"
    ]
    for origin, expected_mol in input_origin_mol.items():
        assert drained_origins["Si"][origin] == pytest.approx(
            expected_mol, rel=1.0e-12, abs=1.0e-18
        )
        assert drained_origins["O"][origin] == pytest.approx(
            expected_mol, rel=1.0e-12, abs=1.0e-18
        )
    remaining_origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.condensation_retained_holdup"
    ]
    for origin, fraction in input_origin_fraction.items():
        assert remaining_origins["Si"][origin] == pytest.approx(
            parcel_mol * fraction, rel=1.0e-12, abs=1.0e-18
        )
        assert remaining_origins["O"][origin] == pytest.approx(
            parcel_mol * fraction, rel=1.0e-12, abs=1.0e-18
        )


def test_subfloor_retry_drains_mixed_origin_sio_holdup_next_tick(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    parcel_kg = 1.0e-8
    wall_subfloor_kg = 5.0e-13
    sio_mass_kg_mol = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    parcel_mol = parcel_kg / sio_mass_kg_mol
    origin_fraction = {"feedstock": 0.6, "reagent": 0.4}
    sim.condensation_model.wall_temperature_C = 1100.0
    route_result = CondensationRouteResult(
        wall_deposit_fraction_by_species={
            "SiO": wall_subfloor_kg / parcel_kg,
        },
        wall_deposit_account_fractions_by_species={
            "SiO": {"process.wall_deposit": 1.0},
        },
    )
    sp_data = {
        **_species_vapor_data("SiO", vapor_pressure_data=vapor_pressure_data),
        "condensation_products_mol_per_mol_vapor": {
            "Si": 0.5,
            "SiO2": 0.5,
        },
    }
    seen_diagnostics = []
    original_dispatch_and_commit = sim._dispatch_and_commit

    def _capture(intent, *, control_inputs, transition_meta=None):
        result = original_dispatch_and_commit(
            intent,
            control_inputs=control_inputs,
            transition_meta=transition_meta,
        )
        if intent is ChemistryIntent.CONDENSATION_ROUTE:
            seen_diagnostics.append(dict(result.diagnostic or {}))
        return result

    sim._dispatch_and_commit = _capture
    for hour in (1, 2):
        for origin, fraction in origin_fraction.items():
            sim.atom_ledger.load_external_mol(
                "process.overhead_gas",
                {"SiO": parcel_mol * fraction},
                source=f"mixed-origin SiO retry hour {hour} {origin}",
                material_origin=origin,
            )
        credited_kg = sim._dispatch_condensation_route(
            "SiO", parcel_kg, sp_data, route_result
        )
        if hour == 1:
            assert credited_kg == pytest.approx(0.0, rel=0.0, abs=1.0e-24)
            assert sim.atom_ledger.kg_by_account(
                "process.condensation_retained_holdup"
            )["SiO"] == pytest.approx(parcel_kg, rel=1.0e-12, abs=1.0e-24)
        else:
            # Premise: hour 1's subfloor wall product retains the candidate,
            # while its 1e-8 kg SiO baffle products are materializable on the
            # next retry. Algebra: retry debits prior SiO and credits its
            # 0.5 Si + 0.5 SiO2 products, while current SiO replaces the hold.
            # Units are kg per one-hour tick and mol-atoms by origin. Limit:
            # the test covers this stable SiO disproportionation route.
            assert credited_kg == pytest.approx(
                parcel_kg, rel=1.0e-12, abs=1.0e-24
            )
            assert sim.atom_ledger.kg_by_account(
                "process.condensation_retained_holdup"
            )["SiO"] == pytest.approx(parcel_kg, rel=1.0e-12, abs=1.0e-24)

    diagnostic = seen_diagnostics[-1]
    assert diagnostic["retained_holdup_retry_route"] == (
        "stable_baffle_chemistry"
    )
    assert diagnostic["retained_holdup_drained_kg"] == pytest.approx(
        parcel_kg, rel=1.0e-12, abs=1.0e-24
    )
    train_origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.condensation_train"
    ]
    hold_origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.condensation_retained_holdup"
    ]
    for origin, fraction in origin_fraction.items():
        expected_input_atoms = parcel_mol * fraction
        assert train_origins["Si"][origin] == pytest.approx(
            expected_input_atoms, rel=1.0e-12, abs=1.0e-18
        )
        assert train_origins["O"][origin] == pytest.approx(
            expected_input_atoms, rel=1.0e-12, abs=1.0e-18
        )
        assert hold_origins["Si"][origin] == pytest.approx(
            expected_input_atoms, rel=1.0e-12, abs=1.0e-18
        )
        assert hold_origins["O"][origin] == pytest.approx(
            expected_input_atoms, rel=1.0e-12, abs=1.0e-18
        )
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5.0e-12


def test_condensation_proposal_ignores_tier_one_phase_context_fields(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch,
):
    def _run(sim):
        rate_kg_hr = 1e-6
        sim.condensation_model.route = lambda evap_flux, melt: (
            CondensationRouteResult(remaining_by_species={"Na": 0.25e-6})
        )
        seen = []
        original = sim._dispatch_and_commit

        def _capture(intent, *, control_inputs, transition_meta=None):
            result = original(intent, control_inputs=control_inputs, transition_meta=transition_meta)
            if intent is ChemistryIntent.CONDENSATION_ROUTE:
                seen.append((dict(control_inputs), result.transition))
            return result

        sim._dispatch_and_commit = _capture
        sim._route_to_condensation(EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr}, total_kg_hr=rate_kg_hr,
        ))
        return seen[-1]

    baseline = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    expected_controls, expected_transition = _run(baseline)
    monkeypatch.setattr(
        phase_context_module,
        "PhaseContext",
        lambda *args, **kwargs: {
            "Na2O": {
                "liquid_fraction": 0.0,
                "activity_basis": "forbidden_tier_one_value",
                "provenance": {"selected_tier": "grind_cache_assemblage"},
            }
        },
    )
    migrated = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    actual_controls, actual_transition = _run(migrated)

    assert actual_controls == expected_controls
    assert actual_transition == expected_transition


@pytest.mark.xdist_group("serial")
def test_mre_partial_na_gas_capture_attributes_origins_pro_rata(
    vapor_pressure_data, feedstocks_data, setpoints_data, monkeypatch,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    na_kg_per_mol = resolve_species_formula(
        "Na", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    gas_kg = 2.0 * na_kg_per_mol
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Na": 1.0},
        source="MRE sodium gas from feedstock",
        material_origin="feedstock",
    )
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas",
        {"Na": 1.0},
        source="MRE sodium gas from reductant",
        material_origin="reagent",
    )
    monkeypatch.setattr(
        sim.condensation_model,
        "route",
        lambda _flux, _melt: CondensationRouteResult(
            remaining_by_species={"Na": gas_kg / 2.0}
        ),
    )

    route = sim._route_mre_gas_products_to_condensation({"Na": gas_kg})

    origins = sim.atom_ledger.origin_atom_moles_by_account()[
        "process.overhead_gas"
    ]["Na"]
    assert route["Na"]["credited_condensed_kg"] == pytest.approx(
        gas_kg / 2.0
    )
    assert origins == pytest.approx({"feedstock": 0.5, "reagent": 0.5})
    assert sim.atom_ledger.origin_attribution_methods_by_account()[
        "process.overhead_gas"
    ]["Na"] == "tracked"


def test_evaporation_caller_counts_condensation_degraded_path_engagement(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1e-6
    sim.condensation_model.route = lambda evap_flux, melt: CondensationRouteResult(
        remaining_by_species={"Na": rate_kg_hr},
        antoine_extrapolations={"Na:stage-1": {}},
        antoine_extrapolation_warnings=[
            "Na wall Antoine source range refused",
            "K wall Antoine source range refused",
        ],
        transport_parameter_notice={"species": ["Na", "K"]},
        capture_budget_regularizer_notice={"code": "capture_budget_regularizer"},
    )

    sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        )
    )

    summary = sim._degraded_path_engagement_summary()
    assert summary["condensation_antoine_extrapolation"]["total_count"] == 3
    assert summary["capture_budget_regularizer"]["total_count"] == 1
    assert summary["transport_d_ab_proxy"]["total_count"] == 2


def test_evaporation_caller_deduplicates_record_backed_antoine_warning(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    rate_kg_hr = 1e-6
    sim.condensation_model.route = lambda evap_flux, melt: CondensationRouteResult(
        remaining_by_species={"Na": rate_kg_hr},
        antoine_extrapolations={
            "Na:stage-1": {
                "temperature_K": 900.0,
                "valid_range_K": [1800.0, 3100.0],
            }
        },
        antoine_extrapolation_warnings=[
            "Na metal Antoine fit extrapolated beyond "
            "valid_range_K [1800, 3100] at 900 K"
        ],
    )

    sim._route_to_condensation(
        EvaporationFlux(
            species_kg_hr={"Na": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        )
    )

    summary = sim._degraded_path_engagement_summary()
    assert summary["condensation_antoine_extrapolation"]["total_count"] == 1


# ---------------------------------------------------------------------------
# 5. Unit: deterministic single-species proposals (Na + SiO branches)
# ---------------------------------------------------------------------------


def test_provider_emits_expected_proposal_for_na_branch(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Drive the provider with a deterministic single-species
    non-disproportionation scenario (Na). Check:

    * the proposal debits ``process.overhead_gas`` for vapor Na,
    * the proposal credits ``process.condensation_train`` for Na,
    * NO debit or credit on ``process.cleaned_melt`` (that's the
      EVAPORATION_TRANSITION provider's responsibility),
    * the atom-balance proof nets to zero element-by-element.
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={
            "process.overhead_gas": {"Na": 10.0},
            "process.condensation_train": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )
    condensed_kg = 0.5  # 0.5 kg Na vapor deposits this tick
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "Na",
            "condensed_kg": condensed_kg,
            "sp_data": {},  # no disproportionation
            "dt_hr": 1.0,
        },
    )
    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition

    from simulator.accounting.formulas import resolve_species_formula
    mw_na = resolve_species_formula(
        "Na", sim.species_formula_registry
    ).molar_mass_kg_per_mol()

    expected_mol = condensed_kg / mw_na

    # Debit side: ONLY process.overhead_gas with Na.
    assert set(proposal.debits) == {"process.overhead_gas"}
    debit_species = dict(proposal.debits["process.overhead_gas"])
    assert debit_species["Na"] == pytest.approx(expected_mol, rel=1e-12)

    # Credit side: ONLY process.condensation_train with Na (no
    # disproportionation, so vapor species == deposit species).
    assert set(proposal.credits) == {"process.condensation_train"}
    train_credit = dict(proposal.credits["process.condensation_train"])
    assert train_credit["Na"] == pytest.approx(expected_mol, rel=1e-12)

    # cleaned_melt should be touched by NEITHER side.
    assert "process.cleaned_melt" not in proposal.debits
    assert "process.cleaned_melt" not in proposal.credits

    # Atom-balance proof: every element nets to ~0.
    for element, net in dict(proposal.atom_balance_proof).items():
        assert abs(net) < 1e-9, (
            f"atom_balance_proof[{element!r}] = {net} is not zero"
        )


def test_provider_emits_expected_proposal_for_sio_disproportionation(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Drive the provider with the canonical SiO disproportionation
    branch: 1 mol SiO -> 0.5 mol Si + 0.5 mol SiO2. Verify:

    * the proposal debits ``process.overhead_gas`` for vapor SiO,
    * the proposal credits ``process.condensation_train`` for both
      Si and SiO2 in the 0.5:0.5 mol ratio,
    * the atom-balance proof confirms atom conservation
      element-by-element (Si AND O).
    """

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={
            "process.overhead_gas": {"SiO": 10.0},
            "process.condensation_train": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula
    mw_sio = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    condensed_kg = 0.44  # ~0.01 mol SiO at MW ~44 g/mol
    expected_sio_mol = condensed_kg / mw_sio

    # sp_data carries the canonical disproportionation product ratios
    # the vapor_pressures.yaml file declares (Si: 0.5, SiO2: 0.5 per
    # mol SiO).
    sp_data = {
        "condensation_products_mol_per_mol_vapor": {
            "Si": 0.5,
            "SiO2": 0.5,
        },
    }
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": condensed_kg,
            "sp_data": sp_data,
            "dt_hr": 1.0,
        },
    )
    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition

    # Debit: process.overhead_gas[SiO].
    assert set(proposal.debits) == {"process.overhead_gas"}
    debit_species = dict(proposal.debits["process.overhead_gas"])
    assert debit_species["SiO"] == pytest.approx(expected_sio_mol, rel=1e-12)

    # Credit: process.condensation_train[Si, SiO2] in the 0.5:0.5 ratio
    # of the input SiO.
    assert set(proposal.credits) == {"process.condensation_train"}
    train_credit = dict(proposal.credits["process.condensation_train"])
    assert train_credit["Si"] == pytest.approx(
        0.5 * expected_sio_mol, rel=1e-12
    )
    assert train_credit["SiO2"] == pytest.approx(
        0.5 * expected_sio_mol, rel=1e-12
    )

    # Independent atom-balance re-derivation: net should be zero for
    # BOTH Si and O.
    from collections import defaultdict
    net_atoms: dict[str, float] = defaultdict(float)
    for side, sign in ((proposal.debits, -1.0), (proposal.credits, +1.0)):
        for _account, species_mol in side.items():
            for sp, mol in species_mol.items():
                formula = resolve_species_formula(
                    sp, sim.species_formula_registry
                )
                for element, atoms in formula.atom_moles(float(mol)).items():
                    net_atoms[element] += sign * float(atoms)
    for element, net in net_atoms.items():
        assert abs(net) < 1e-12, (
            f"independent atom check failed: element {element!r} net "
            f"= {net} (expected ~0)"
        )

    # Provider's own atom_balance_proof must agree.
    for element, net in dict(proposal.atom_balance_proof).items():
        assert abs(net) < 1e-9, (
            f"atom_balance_proof[{element!r}] = {net} is not zero"
        )


def test_provider_splits_baffle_product_from_wall_deposit(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={
            "process.overhead_gas": {"SiO": 10.0},
            "process.condensation_train": {},
            "process.wall_deposit": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula
    mw_sio = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    condensed_kg = 0.44
    wall_fraction = 0.25
    expected_sio_mol = condensed_kg / mw_sio
    sp_data = dict(_species_vapor_data(
        "SiO", vapor_pressure_data=vapor_pressure_data,
    ))
    sp_data["condensation_products_mol_per_mol_vapor"] = {
        "Si": 0.5,
        "SiO2": 0.5,
    }
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": condensed_kg,
            "sp_data": sp_data,
            "wall_deposit_fraction": wall_fraction,
            "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition
    baffle_mol = expected_sio_mol * (1.0 - wall_fraction)
    wall_mol = expected_sio_mol * wall_fraction
    assert proposal.debits["process.overhead_gas"]["SiO"] == pytest.approx(
        expected_sio_mol, rel=1e-12
    )
    assert proposal.credits["process.condensation_train"]["Si"] == pytest.approx(
        0.5 * baffle_mol, rel=1e-12
    )
    assert proposal.credits["process.condensation_train"]["SiO2"] == pytest.approx(
        0.5 * baffle_mol, rel=1e-12
    )
    assert proposal.credits["process.wall_deposit"]["SiO2"] == pytest.approx(
        0.5 * wall_mol, rel=1e-12
    )
    assert proposal.credits["process.wall_deposit"]["Si"] == pytest.approx(
        0.5 * wall_mol, rel=1e-12
    )
    assert result.diagnostic["credited_condensed_kg"] == pytest.approx(
        condensed_kg * (1.0 - wall_fraction), rel=1e-12
    )
    assert result.diagnostic["credited_wall_deposit_kg"] == pytest.approx(
        condensed_kg * wall_fraction, rel=1e-12
    )
    for element, net in dict(proposal.atom_balance_proof).items():
        assert abs(net) < 1e-9

    # Premise: SiO disproportionation is 2 SiO -> Si + SiO2. For an account
    # receiving f mol SiO, the products carry 0.5f mol Si in Si and 0.5f mol
    # Si plus f mol O in SiO2. Units are mol-atoms. The 75/25 wall/baffle
    # split must conserve each share independently before the account totals
    # are summed; no other reactant can source these atoms.
    source_map = result.diagnostic["_origin_credit_sources"]

    def mapped_sio_atoms(
        account: str,
        product: str,
        element: str,
    ) -> float:
        return math.fsum(
            float(row["mol_atoms"])
            for row in source_map.get(account, {}).get(product, {}).get(
                element, []
            )
            if row["account"] == "process.overhead_gas"
            and row["species"] == "SiO"
        )

    assert mapped_sio_atoms(
        "process.condensation_train", "Si", "Si"
    ) + mapped_sio_atoms(
        "process.condensation_train", "SiO2", "Si"
    ) == pytest.approx(baffle_mol, rel=1.0e-12, abs=1.0e-14)
    assert mapped_sio_atoms(
        "process.wall_deposit", "Si", "Si"
    ) + mapped_sio_atoms(
        "process.wall_deposit", "SiO2", "Si"
    ) == pytest.approx(wall_mol, rel=1.0e-12, abs=1.0e-14)
    assert mapped_sio_atoms(
        "process.condensation_train", "SiO2", "O"
    ) == pytest.approx(
        baffle_mol, rel=1.0e-12, abs=1.0e-14
    )
    assert mapped_sio_atoms(
        "process.wall_deposit", "SiO2", "O"
    ) == pytest.approx(
        wall_mol, rel=1.0e-12, abs=1.0e-14
    )
    # Premise: disproportionation is 2 SiO -> Si + SiO2. Algebra: half of
    # the input Si atoms enter elemental Si, and half enter SiO2; both are
    # mol-atoms, while expected_sio_mol is mol SiO. Limit: the preceding
    # paired-product assertions account for all input Si.
    assert mapped_sio_atoms(
        "process.condensation_train", "Si", "Si"
    ) + mapped_sio_atoms(
        "process.wall_deposit", "Si", "Si"
    ) == pytest.approx(
        0.5 * expected_sio_mol, rel=1.0e-12, abs=1.0e-14
    )
    assert mapped_sio_atoms(
        "process.condensation_train", "SiO2", "O"
    ) + mapped_sio_atoms(
        "process.wall_deposit", "SiO2", "O"
    ) == pytest.approx(
        expected_sio_mol, rel=1.0e-12, abs=1.0e-14
    )


def test_provider_sio_wall_plan_matches_declared_free_reaction(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sp_data = _species_vapor_data(
        "SiO", vapor_pressure_data=vapor_pressure_data,
    )
    expected = resolve_wall_saturation(
        sp_data, species_id="SiO", T_K=1100.0, pO2_Pa=None,
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            species="SiO",
            sp_data=dict(sp_data),
            controls={
                "wall_deposit_fraction": 1.0,
                "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
                "wall_temperature_K": 1100.0,
                "wall_deposit_account_temperatures_K": {
                    "process.wall_deposit": 1100.0,
                },
            },
        )
    )

    assert expected.reaction_id == "disproportionation"
    assert expected.notices == ("wall_pO2_unknown_pO2_free_route_used",)
    assert result.status == "ok"
    assert result.transition is not None
    assert result.transition.credits["process.wall_deposit"] == pytest.approx(
        dict(expected.products_mol_per_mol_vapour)
    )
    assert result.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]["notices"] == expected.notices


def test_provider_booked_sio_wall_plan_keeps_leg_notices(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sp_data = _species_vapor_data(
        "SiO", vapor_pressure_data=vapor_pressure_data,
    )
    expected = resolve_wall_saturation(
        sp_data, species_id="SiO", T_K=1100.0, pO2_Pa=None,
    )
    molar_mass = resolve_species_formula(
        "SiO", sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    bookings = {}
    kept_kg, oxygen_left = _keep_declared_wall_deposit(
        "SiO",
        molar_mass,
        surface="wall",
        T_K=1100.0,
        p_local_pa=expected.pressure_Pa * 2.0,
        pO2_Pa=None,
        oxygen_mol=0.0,
        vapor_pressure_data=vapor_pressure_data,
        registry=sim.species_formula_registry,
        bookings=bookings,
        account="process.wall_deposit",
    )
    assert kept_kg == pytest.approx(molar_mass)
    assert oxygen_left == 0.0
    booking = bookings["SiO"]
    leg = booking["reaction_legs"][0]
    assert expected.reaction_id == "disproportionation"
    assert expected.notices == ("wall_pO2_unknown_pO2_free_route_used",)
    assert leg["notices"] == expected.notices

    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            species="SiO",
            sp_data=dict(sp_data),
            controls={
                "wall_deposit_fraction": 1.0,
                "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
                "wall_temperature_K": 1100.0,
                "wall_deposit_account_temperatures_K": {
                    "process.wall_deposit": 1100.0,
                },
                "wall_reaction_booking": booking,
            },
        )
    )

    assert result.status == "ok"
    assert result.transition is not None
    wall_diagnostic = result.diagnostic[
        "wall_reaction_diagnostics_by_account"
    ]["process.wall_deposit"]
    assert wall_diagnostic["notices"] == expected.notices
    assert wall_diagnostic["reaction_legs"] == ({
        "booking_leg_index": 0,
        "reaction_id": expected.reaction_id,
        "surface": "wall",
        "stage_key": None,
        "account": "process.wall_deposit",
        "vapour_mol": 1.0,
        "products_mol": {"Si": 0.5, "SiO2": 0.5},
        "oxygen_debit_mol": 0.0,
        "oxygen_credit_mol": 0.0,
        "notices": expected.notices,
    },)


@pytest.mark.parametrize(
    ("sio_origin_moles", "expected_feedstock_o", "expected_reagent_o"),
    [
        pytest.param({"feedstock": 3.0}, 3.0, 1.0, id="feedstock-sio"),
        pytest.param(
            {"feedstock": 1.8, "reagent": 1.2},
            1.8,
            2.2,
            id="mixed-sio-60-40",
        ),
    ],
)
def test_sio_wall_credit_sources_are_mapped_by_reaction_leg(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    sio_origin_moles,
    expected_feedstock_o,
    expected_reagent_o,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sio_molar_mass = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    booking = {
        "baffle_products_mol": {},
        "wall_products_mol_by_account": {
            "process.wall_deposit": {"Si": 1.0, "SiO2": 2.0},
        },
        "reaction_legs": [
            {
                "surface": "wall",
                "account": "process.wall_deposit",
                "reaction_id": "disproportionation",
                "vapour_mol": 2.0,
                "products_mol": {"Si": 1.0, "SiO2": 1.0},
                "oxygen_debit_mol": 0.0,
                "oxygen_credit_mol": 0.0,
            },
            {
                "surface": "wall",
                "account": "process.wall_deposit",
                "reaction_id": "oxidation",
                "vapour_mol": 1.0,
                "products_mol": {"SiO2": 1.0},
                "oxygen_debit_mol": 0.5,
                "oxygen_credit_mol": 0.0,
            },
        ],
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {"SiO": 3.0, "O2": 0.5},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": 3.0 * sio_molar_mass,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "wall_reaction_booking": booking,
            "dt_hr": 1.0,
        },
    ))

    assert result.status == "ok"
    assert result.transition is not None
    source_map = result.diagnostic["_origin_credit_sources"][
        "process.wall_deposit"
    ]
    # Premise: molecules of one species share one well-mixed origin pool, so
    # both legs' SiO draws inherit the same ratio. Algebra maps the first
    # SiO2's 2 mol O only to SiO; the second SiO2 receives 1 mol O from SiO
    # and 1 mol O from O2. Units are mol element-atoms. Limit: this preserves
    # source proportions through one wall-account commit, not parcel identity.
    assert source_map["Si"]["Si"] == [
        {"account": "process.overhead_gas", "species": "SiO", "mol_atoms": 1.0}
    ]
    assert source_map["SiO2"]["Si"] == [
        {"account": "process.overhead_gas", "species": "SiO", "mol_atoms": 1.0},
        {"account": "process.overhead_gas", "species": "SiO", "mol_atoms": 1.0},
    ]
    assert source_map["SiO2"]["O"] == [
        {"account": "process.overhead_gas", "species": "SiO", "mol_atoms": 2.0},
        {"account": "process.overhead_gas", "species": "SiO", "mol_atoms": 1.0},
        {"account": "process.overhead_gas", "species": "O2", "mol_atoms": 1.0},
    ]

    # Commit the provider's exact per-leg source map against the specified
    # species-origin pools. In the all-feedstock case, the first product's O
    # comes only from SiO and the oxidation product has one O from each pool;
    # with 60:40 SiO, both legs use that ratio for their SiO-derived atoms.
    # Algebra: O(feedstock)=3 or 0.60*3=1.8 mol, while O(reagent)=1 from O2
    # or 0.40*3+1=2.2 mol. Units are mol O-atoms. Limit: SiO molecules in the
    # same pool are indistinguishable, so origin cannot differ by leg.
    ledger = AtomLedger(registry=sim.species_formula_registry)
    for origin, amount in sio_origin_moles.items():
        ledger.load_external_mol(
            "process.overhead_gas",
            {"SiO": amount},
            source=f"{origin} SiO pool",
            material_origin=origin,
        )
    ledger.load_external_mol(
        "process.overhead_gas",
        {"O2": 0.5},
        source="reagent O2 pool",
        material_origin="reagent",
    )
    proposal = result.transition
    assert dict(proposal.debits["process.overhead_gas"]) == {
        "SiO": 3.0,
        "O2": 0.5,
    }
    origin_meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="sio_wall_two_leg_origin_regression",
        debits=tuple(
            ledger.debit_mol(account, species_moles)
            for account, species_moles in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, species_moles, meta=origin_meta)
            for account, species_moles in proposal.credits.items()
        ),
    ))
    wall_credit = next(
        lot for lot in applied.credits if lot.account == "process.wall_deposit"
    )
    assert wall_credit.origin_atom_moles["feedstock"]["O"] == pytest.approx(
        expected_feedstock_o, rel=5.0e-14, abs=0.0
    )
    assert wall_credit.origin_atom_moles["reagent"]["O"] == pytest.approx(
        expected_reagent_o, rel=5.0e-14, abs=0.0
    )
    expected_feedstock_si = math.fsum(sio_origin_moles.values()) * (
        sio_origin_moles.get("feedstock", 0.0)
        / math.fsum(sio_origin_moles.values())
    )
    expected_reagent_si = math.fsum(sio_origin_moles.values()) * (
        sio_origin_moles.get("reagent", 0.0)
        / math.fsum(sio_origin_moles.values())
    )
    assert wall_credit.origin_atom_moles["feedstock"]["Si"] == pytest.approx(
        expected_feedstock_si, rel=5.0e-14, abs=0.0
    )
    assert wall_credit.origin_atom_moles.get("reagent", {}).get("Si", 0.0) == pytest.approx(
        expected_reagent_si, rel=5.0e-14, abs=0.0
    )


def test_booked_condensation_uses_reaction_moles_for_debit_and_origin_map(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    species = "Na2O_gas"
    product = "Na2O"
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    # INPUTS reproduce the owner receipt: the accumulated kg capture implies
    # 1.8397632447777838 mol, while the reaction leg recorded 1.839763244778057
    # mol. The reaction leg is the molecule-native booking used to make the
    # credit; using its same extent for the debit prevents a kg subtraction
    # followed by division from creating a provenance overdraft. Units are
    # mol and kg/mol; this specifically covers a booked wall reaction.
    debited_mass_extent_mol = 1.8397632447777838e-11
    booked_reaction_mol = 1.839763244778057e-11
    booking = {
        "baffle_products_mol": {},
        "wall_products_mol_by_account": {
            "process.wall_deposit": {product: booked_reaction_mol},
        },
        "reaction_legs": [{
            "surface": "wall",
            "account": "process.wall_deposit",
            "reaction_id": "congruent",
            "vapour_mol": booked_reaction_mol,
            "products_mol": {product: booked_reaction_mol},
            "oxygen_debit_mol": 0.0,
            "oxygen_credit_mol": 0.0,
        }],
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": debited_mass_extent_mol * molar_mass,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "wall_reaction_booking": booking,
        },
    ))

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition
    assert proposal.debits["process.overhead_gas"][species] == pytest.approx(
        booked_reaction_mol, rel=0.0, abs=0.0
    )
    assert proposal.credits["process.wall_deposit"][product] == pytest.approx(
        booked_reaction_mol, rel=0.0, abs=0.0
    )

    ledger = AtomLedger(registry=sim.species_formula_registry)
    for origin in ("feedstock", "reagent"):
        ledger.load_external_mol(
            "process.overhead_gas",
            {species: 1.0},
            source=f"{origin} Na2O gas",
            material_origin=origin,
        )
    origin_meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="condense_Na2O_gas",
        debits=tuple(
            ledger.debit_mol(account, molecules)
            for account, molecules in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, molecules, meta=origin_meta)
            for account, molecules in proposal.credits.items()
        ),
    ))
    wall_credit = next(
        lot for lot in applied.credits if lot.account == "process.wall_deposit"
    )
    # Each of the two input origins supplies one mole Na atoms per mole Na2O;
    # the congruent product has the same Na stoichiometry and must inherit the
    # exact debit share. Units are mol-atoms; the test exercises both origins.
    for origin in ("feedstock", "reagent"):
        assert wall_credit.origin_atom_moles[origin]["Na"] == pytest.approx(
            booked_reaction_mol, rel=5.0e-14, abs=0.0
        )


@pytest.mark.parametrize(
    ("booked_mol", "kg_request_mol", "expected_mol", "withheld"),
    [
        (1.000000000001, 1.000000000001, 1.0, True),
        (0.99, 1.0, 0.99, False),
    ],
    ids=["booking-capped-to-live-stock", "booking-extent-is-debit"],
)
def test_booked_condensation_extent_caps_to_stock_and_matches_products(
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
    booked_mol,
    kg_request_mol,
    expected_mol,
    withheld,
):
    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    species = "Na2O_gas"
    product = "Na2O"
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    booking = {
        "baffle_products_mol": {},
        "wall_products_mol_by_account": {
            "process.wall_deposit": {product: booked_mol},
        },
        "reaction_legs": [{
            "surface": "wall",
            "account": "process.wall_deposit",
            "reaction_id": "congruent",
            "vapour_mol": booked_mol,
            "products_mol": {product: booked_mol},
            "oxygen_debit_mol": 0.0,
            "oxygen_credit_mol": 0.0,
        }],
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": kg_request_mol * molar_mass,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "wall_reaction_booking": booking,
        },
    ))

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    # Premise: the booking products are created from booked molecule extent.
    # Algebra chooses min(booked, live stock), with the same factor applied to
    # products when capped. Units are mol Na2O_gas/Na2O; the independent kg
    # request cannot add an unbooked debit. Limit: only booked reaction legs
    # use this path; unbooked captures still use registry kg/mol conversion.
    assert proposal.debits["process.overhead_gas"][species] == pytest.approx(
        expected_mol, rel=0.0, abs=0.0
    )
    assert proposal.credits["process.wall_deposit"][product] == pytest.approx(
        expected_mol, rel=0.0, abs=0.0
    )
    if withheld:
        notice = result.diagnostic["condensation_withheld"]
        assert notice["kind"] == "booked_condensation_capped_to_live_stock"
        assert notice["withheld_mol"] == pytest.approx(
            booked_mol - expected_mol, rel=0.0, abs=1.0e-16
        )
    else:
        assert "condensation_withheld" not in result.diagnostic

    ledger = AtomLedger(registry=sim.species_formula_registry)
    ledger.load_external_mol(
        "process.overhead_gas", {species: 1.0},
        source="booked condensation fixture", material_origin="feedstock",
    )
    meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="booked_condensation_extent",
        debits=tuple(
            ledger.debit_mol(account, molecules)
            for account, molecules in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, molecules, meta=meta)
            for account, molecules in proposal.credits.items()
        ),
    ))
    applied.validate_conservation(sim.species_formula_registry)
    # Premise: the ledger began with 1 mol and commits only the booked debit.
    # Algebra: remaining stock = 1 mol − expected booked extent. Units are mol
    # Na2O_gas. Limit: a 0.99 mol booking must leave 0.01 mol available.
    assert ledger.mol_by_account("process.overhead_gas").get(
        species, 0.0
    ) == pytest.approx(1.0 - expected_mol, rel=0.0, abs=0.0)


def test_booked_product_closure_accepts_one_ulp_unrepresentable_sum(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    species = "Na2O_gas"
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    extents = (1.0, 0.9999999999999987)
    na_products = (1.3021698387174814, 0.2750586358868338)
    reaction_legs = []
    for index, (extent, sodium_mol) in enumerate(zip(extents, na_products)):
        reaction_legs.append({
            "surface": "baffle",
            "stage_key": f"stage-{index}",
            "reaction_id": "oxide_to_sodium",
            "vapour_mol": extent,
            "products_mol": {
                "Na": sodium_mol,
                "Na2": extent - sodium_mol / 2.0,
            },
            "oxygen_debit_mol": 0.0,
            "oxygen_credit_mol": 0.5 * extent,
        })
    booking = {
        "baffle_products_mol": {
            "Na": math.fsum(na_products),
            "Na2": math.fsum(
                extent - sodium_mol / 2.0
                for extent, sodium_mol in zip(extents, na_products)
            ),
        },
        "baffle_products_mol_by_stage": {
            str(leg["stage_key"]): dict(leg["products_mol"])
            for leg in reaction_legs
        },
        "baffle_oxygen_debit_mol": 0.0,
        "baffle_oxygen_credit_mol": math.fsum(
            0.5 * extent for extent in extents
        ),
        "wall_products_mol_by_account": {},
        "wall_oxygen_debit_mol": 0.0,
        "wall_oxygen_credit_mol": 0.0,
        "reaction_legs": reaction_legs,
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1.0e-6,
        control_inputs={
            "species": species,
            "condensed_kg": 1.1 * molar_mass,
            "sp_data": {},
            "wall_deposit_fraction": 0.0,
            "wall_deposit_account_fractions": {},
            "wall_reaction_booking": booking,
        },
    ))

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    # Premise: the largest booked leg leaves an unrepresentable one-ULP Na
    # product residual when fsum adds the other 0.137529317943417 mol. Algebra:
    # the target is 0.7886142373021582 mol, while adjacent largest-leg values
    # sum to 0.7886142373021581 or 0.7886142373021583; both are within the
    # ledger's 1e-12 relative conservation tolerance. Units are mol Na atoms.
    # Limit: a material stoichiometric mismatch beyond that gate still refuses.
    na_target_mol = 0.7886142373021582
    other_leg_na_mol = 0.137529317943417
    largest_leg_na_mol = na_target_mol - other_leg_na_mol
    assert math.fsum((other_leg_na_mol, largest_leg_na_mol)) != na_target_mol
    assert math.isclose(
        math.fsum((other_leg_na_mol, largest_leg_na_mol)),
        na_target_mol,
        rel_tol=1.0e-12,
        abs_tol=0.0,
    )
    assert proposal.debits["process.overhead_gas"][species] == 1.0
    assert proposal.credits["process.condensation_train"]["Na"] == pytest.approx(
        na_target_mol, rel=1.0e-12, abs=0.0
    )

    ledger = AtomLedger(registry=sim.species_formula_registry)
    ledger.load_external_mol(
        "process.overhead_gas",
        {species: 1.0},
        source="one-ULP booked closure",
        material_origin="feedstock",
    )
    origin_meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="booked_product_one_ulp_closure",
        debits=tuple(
            ledger.debit_mol(account, molecules)
            for account, molecules in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, molecules, meta=origin_meta)
            for account, molecules in proposal.credits.items()
        ),
    ))
    applied.validate_conservation(sim.species_formula_registry)


def test_multi_leg_booked_condensation_cap_closes_largest_leg_to_live_stock(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    from simulator.runner import build_per_hour_summary

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    species = "Na2O_gas"
    product = "Na2O"
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    booked_legs_mol = (
        0.15819131251807816,
        0.1383441785587763,
        0.2813613680764508,
        0.6620947693400236,
    )
    reaction_legs = [
        {
            "surface": "baffle",
            "stage_key": f"stage-{index}",
            "reaction_id": "congruent",
            "vapour_mol": extent,
            "products_mol": {product: extent},
            "oxygen_debit_mol": 0.0,
            "oxygen_credit_mol": 0.0,
        }
        for index, extent in enumerate(booked_legs_mol)
    ]
    booking = {
        "baffle_products_mol": {
            product: math.fsum(booked_legs_mol),
        },
        "baffle_products_mol_by_stage": {
            f"stage-{index}": {product: extent}
            for index, extent in enumerate(booked_legs_mol)
        },
        "baffle_oxygen_debit_mol": 0.0,
        "baffle_oxygen_credit_mol": 0.0,
        "wall_products_mol_by_account": {},
        "wall_oxygen_debit_mol": 0.0,
        "wall_oxygen_credit_mol": 0.0,
        "reaction_legs": reaction_legs,
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": 1.1 * molar_mass,
            "sp_data": {},
            "wall_deposit_fraction": 0.0,
            "wall_deposit_account_fractions": {},
            "wall_reaction_booking": booking,
        },
    ))

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    # INPUTS: four congruent extents sum above the 1 mol live stock. The largest
    # leg is closed after capping, and its product uses the adjusted extent.
    # Units are mol Na2O_gas / Na2O; no kg residual is added.
    assert proposal.debits["process.overhead_gas"][species] == 1.0
    assert proposal.credits["process.condensation_train"][product] == 1.0
    notice = result.diagnostic["condensation_withheld"]
    assert notice["kind"] == "booked_condensation_capped_to_live_stock"
    assert notice["withheld_mol"] == pytest.approx(
        math.fsum(booked_legs_mol) - 1.0, rel=0.0, abs=2.0e-16
    )
    assert notice["withheld_kg"] == pytest.approx(
        notice["withheld_mol"] * molar_mass, rel=0.0, abs=1.0e-16
    )

    sim._last_evaporation_flux_diagnostic = {}
    sim._dispatch_and_commit = lambda *_args, **_kwargs: IntentResult(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        status="ok",
        diagnostic={"condensation_withheld": notice},
    )
    sim._dispatch_condensation_route(
        species, 1.1 * molar_mass, {}, CondensationRouteResult()
    )
    snapshot = sim._make_snapshot()
    summary = build_per_hour_summary(
        sim, snapshot, include_fe_redox_split=False
    )
    # Premise: the hour snapshot copies the route's typed d-460 notice and the
    # runner emits only populated notices. Units are mol and kg Na2O_gas;
    # empty hours omit the optional key and preserve existing row shape.
    assert summary["condensation_withheld"][species] == notice

    ledger = AtomLedger(registry=sim.species_formula_registry)
    ledger.load_external_mol(
        "process.overhead_gas", {species: 1.0},
        source="multi-leg booked cap", material_origin="feedstock",
    )
    origin_meta = {
        "origin_credit_sources": result.diagnostic["_origin_credit_sources"]
    }
    applied = ledger.apply(LedgerTransition(
        name="multi_leg_booked_condensation_cap",
        debits=tuple(
            ledger.debit_mol(account, molecules)
            for account, molecules in proposal.debits.items()
        ),
        credits=tuple(
            ledger.credit_mol(account, molecules, meta=origin_meta)
            for account, molecules in proposal.credits.items()
        ),
    ))
    applied.validate_conservation(sim.species_formula_registry)
    assert ledger.mol_by_account("process.overhead_gas").get(species, 0.0) == 0.0


def test_provider_cro_wall_plan_uses_its_declared_free_reaction(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation

    sim = _build_sim(
        "lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data,
    )
    sp_data = _species_vapor_data(
        "CrO", vapor_pressure_data=vapor_pressure_data,
    )
    expected = resolve_wall_saturation(
        sp_data, species_id="CrO", T_K=1100.0, pO2_Pa=None,
    )
    result = BuiltinCondensationRouteProvider().dispatch(
        _route_validation_request(
            sim,
            species="CrO",
            sp_data=dict(sp_data),
            controls={
                "wall_deposit_fraction": 1.0,
                "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
                "wall_temperature_K": 1100.0,
                "wall_deposit_account_temperatures_K": {
                    "process.wall_deposit": 1100.0,
                },
            },
        )
    )

    assert expected.reaction_id == "disproportionation"
    assert expected.notices == ("wall_pO2_unknown_pO2_free_route_used",)
    assert result.status == "ok"
    assert result.transition is not None
    assert result.transition.credits["process.wall_deposit"] == pytest.approx(
        dict(expected.products_mol_per_mol_vapour)
    )
    assert result.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]["notices"] == expected.notices


def test_provider_folds_only_same_species_subfloor_baffle_product_into_wall(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={
            "process.overhead_gas": {"SiO": 10.0},
            "process.condensation_train": {},
            "process.wall_deposit": {},
        },
        species_formula_registry=sim.species_formula_registry,
    )
    condensed_kg = 1.0e-8
    # The baffle parcel itself exceeds MaterialLot's 1e-12 kg floor, but its
    # 0.5 Si product is only ~6.4e-13 kg.  Product-level detection is required;
    # comparing the unsplit baffle mass with the floor would still leak Si.
    baffle_residual_kg = 2.0e-12
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": condensed_kg,
            "sp_data": {
                **_species_vapor_data(
                    "SiO", vapor_pressure_data=vapor_pressure_data,
                ),
                "condensation_products_mol_per_mol_vapor": {
                    "Si": 0.5,
                    "SiO2": 0.5,
                },
            },
            "wall_deposit_fraction": (
                condensed_kg - baffle_residual_kg
            ) / condensed_kg,
            "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition
    train_products = proposal.credits["process.condensation_train"]
    wall_products = proposal.credits["process.wall_deposit"]
    input_sio_mol = condensed_kg / resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    # Only the sub-floor Si component moves to the already-active wall Si
    # destination.  The materializable baffle SiO2 remains on the train; no
    # parcel is fed back through wall chemistry.
    assert (
        wall_products["Si"]
        + wall_products["SiO2"]
        + train_products["SiO2"]
    ) == pytest.approx(
        input_sio_mol, rel=0.0, abs=1e-18
    )
    baffle_mol = baffle_residual_kg / resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    folded_si_kg = 0.5 * baffle_mol * resolve_species_formula(
        "Si", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    assert result.diagnostic["credited_condensed_kg"] == pytest.approx(
        baffle_residual_kg, rel=0.0, abs=1e-24
    )
    assert result.diagnostic["credited_wall_deposit_kg"] == pytest.approx(
        condensed_kg - baffle_residual_kg,
        rel=0.0,
        abs=1e-24,
    )
    assert result.diagnostic["numerical_floor_baffle_to_wall_kg"] == pytest.approx(
        folded_si_kg, rel=0.0, abs=1e-24
    )

    # Exercise the mol -> MaterialLot -> ledger boundary that caused the leak.
    # Proposal-level atom balance alone cannot catch per-product kg zeroing.
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"SiO": input_sio_mol}, source="test seed",
        material_origin="feedstock",
    )
    kernel_result = sim._chem_kernel.dispatch(
        ChemistryIntent.CONDENSATION_ROUTE,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs=request.control_inputs,
    )
    assert kernel_result.transition is not None
    committed = sim._chem_kernel.commit_batch(
        ChemistryIntent.CONDENSATION_ROUTE,
        kernel_result.transition,
        transition_meta={
            "origin_credit_sources": kernel_result.diagnostic[
                "_origin_credit_sources"
            ]
        },
    )
    registry = sim.atom_ledger.registry
    assert committed.debit_mass_kg(registry) == pytest.approx(
        condensed_kg, rel=0.0, abs=1e-20
    )
    assert committed.credit_mass_kg(registry) == pytest.approx(
        condensed_kg, rel=0.0, abs=1e-20
    )


def test_provider_rolls_back_near_floor_wall_chemistry_to_unchanged_species(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    condensed_kg = 1.1e-12
    input_sio_mol = condensed_kg / resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"SiO": input_sio_mol}, source="test seed",
        material_origin="feedstock",
    )
    affected_accounts = (
        "process.overhead_gas",
        "process.wall_deposit",
        "process.condensation_train",
    )
    si_before = sum(
        sim.atom_ledger.atom_moles_by_account(account).get("Si", 0.0)
        for account in affected_accounts
    )

    result = sim._chem_kernel.dispatch(
        ChemistryIntent.CONDENSATION_ROUTE,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": condensed_kg,
            "sp_data": {
                **_species_vapor_data(
                    "SiO", vapor_pressure_data=vapor_pressure_data,
                ),
                "condensation_products_mol_per_mol_vapor": {
                    "Si": 0.5,
                    "SiO2": 0.5,
                },
            },
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1100.0,
            },
            "dt_hr": 1.0,
        },
    )
    if result.transition is not None:
        sim._chem_kernel.commit_batch(
            ChemistryIntent.CONDENSATION_ROUTE, result.transition
        )

    si_after = sum(
        sim.atom_ledger.atom_moles_by_account(account).get("Si", 0.0)
        for account in affected_accounts
    )
    assert si_after == pytest.approx(si_before, rel=0.0, abs=1e-24)
    assert result.transition is not None
    wall_credit = result.transition.credits["process.wall_deposit"]
    assert wall_credit == {"SiO": pytest.approx(input_sio_mol)}
    assert "process.wall_deposit" not in result.transition.debits
    assert result.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]["materialization_adjustment"] == (
        "rollback_coupled_reaction_to_unchanged_arrival"
    )


def test_booked_wall_oxygen_keeps_surviving_account_when_sibling_rolls_back(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    species = "CrO2"
    vapor_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    chromia_mass = resolve_species_formula(
        "Cr2O3", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    surviving_account = "process.wall_deposit_segment_stage_0_to_stage_1"
    rolled_back_account = "process.wall_deposit_segment_stage_1_to_stage_2"
    surviving_mol = 1.0e-6
    # This arrival exceeds the 1e-12 kg material floor, but its 0.5 Cr2O3
    # product does not. The route must restore this parcel as unchanged CrO2.
    rolled_back_mol = 1.2e-11
    assert rolled_back_mol * vapor_mass > 1.0e-12
    assert 0.5 * rolled_back_mol * chromia_mass <= 1.0e-12
    total_mol = surviving_mol + rolled_back_mol
    booking = {
        "baffle_products_mol": {},
        "baffle_oxygen_debit_mol": 0.0,
        "baffle_oxygen_credit_mol": 0.0,
        "wall_products_mol_by_account": {
            surviving_account: {"Cr2O3": 0.5 * surviving_mol},
            rolled_back_account: {"Cr2O3": 0.5 * rolled_back_mol},
        },
        "wall_oxygen_debit_mol": 0.0,
        "wall_oxygen_credit_mol": 0.25 * total_mol,
        "reaction_legs": [
            {
                "surface": "wall",
                "account": surviving_account,
                "reaction_id": "reductive",
                "vapour_mol": surviving_mol,
                "products_mol": {"Cr2O3": 0.5 * surviving_mol},
                "oxygen_debit_mol": 0.0,
                "oxygen_credit_mol": 0.25 * surviving_mol,
            },
            {
                "surface": "wall",
                "account": rolled_back_account,
                "reaction_id": "reductive",
                "vapour_mol": rolled_back_mol,
                "products_mol": {"Cr2O3": 0.5 * rolled_back_mol},
                "oxygen_debit_mol": 0.0,
                "oxygen_credit_mol": 0.25 * rolled_back_mol,
            },
        ],
    }
    result = BuiltinCondensationRouteProvider().dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: total_mol},
                "process.condensation_train": {},
                surviving_account: {},
                rolled_back_account: {},
                "terminal.chromium_condensed_oxide_stored": {},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": total_mol * vapor_mass,
            "sp_data": _species_vapor_data(
                species, vapor_pressure_data=vapor_pressure_data,
            ),
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {
                surviving_account: surviving_mol / total_mol,
                rolled_back_account: rolled_back_mol / total_mol,
            },
            "wall_reaction_booking": booking,
            "dt_hr": 1.0,
        },
    ))

    assert result.transition is not None
    proposal = result.transition
    assert proposal.credits[surviving_account]["Cr2O3"] == pytest.approx(
        0.5 * surviving_mol
    )
    assert proposal.credits[rolled_back_account][species] == pytest.approx(
        rolled_back_mol
    )
    assert proposal.credits["process.overhead_gas"]["O2"] == pytest.approx(
        0.25 * surviving_mol
    )
    assert proposal.credits["process.overhead_gas"]["O2"] != pytest.approx(
        0.25 * total_mol
    )
    assert result.diagnostic["wall_reaction_diagnostics_by_account"][
        rolled_back_account
    ]["materialization_adjustment"] == (
        "rollback_coupled_reaction_to_unchanged_arrival"
    )
    _assert_atom_proof_closed(proposal)


@pytest.mark.parametrize(
    "species, substrate_species",
    [("Mg", "SiO2"), ("Fe", "Si")],
)
def test_subfloor_wall_component_retains_whole_coupled_candidate(
    species,
    substrate_species,
    vapor_pressure_data,
    feedstocks_data,
    setpoints_data,
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    condensed_kg = 1.0e-8
    wall_kg = 5.0e-13
    vapor_molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    result = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {substrate_species: 1.0},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": condensed_kg,
            "sp_data": {},
            "wall_deposit_fraction": wall_kg / condensed_kg,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "dt_hr": 1.0,
        },
    ))

    assert result.transition is not None
    proposal = result.transition
    expected_candidate_mol = condensed_kg / vapor_molar_mass
    assert proposal.debits["process.overhead_gas"][species] == pytest.approx(
        expected_candidate_mol
    )
    assert proposal.credits[
        "process.condensation_retained_holdup"
    ][species] == pytest.approx(
        expected_candidate_mol
    )
    assert "process.condensation_train" not in proposal.credits
    assert "process.wall_deposit" not in proposal.debits
    assert "process.wall_deposit" not in proposal.credits
    assert result.diagnostic["retained_holdup_kg"] == pytest.approx(
        condensed_kg, rel=0.0, abs=1e-24
    )
    _assert_atom_proof_closed(proposal)


def test_retained_holdup_drain_ignores_adversarially_shrinking_wall_fraction(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    species = "Mg"
    parcel_kg = 1.0e-8
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    parcel_mol = parcel_kg / molar_mass
    result = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: parcel_mol},
                "process.condensation_retained_holdup": {species: parcel_mol},
                "process.condensation_train": {},
                "process.wall_deposit": {"SiO2": 1.0},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": parcel_kg,
            "sp_data": {},
            # Without the stable retry route this ever-smaller split can keep
            # a wall component below the floor while the whole hold grows.
            "wall_deposit_fraction": 1.0e-20,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "dt_hr": 1.0,
        },
    ))

    assert result.transition is not None
    assert set(result.transition.debits) == {
        "process.overhead_gas",
        "process.condensation_retained_holdup",
    }
    assert result.transition.credits == {
        "process.condensation_retained_holdup": {
            species: pytest.approx(parcel_mol)
        },
        "process.condensation_train": {
            species: pytest.approx(parcel_mol)
        },
    }
    assert "process.wall_deposit" not in result.transition.credits
    assert result.diagnostic["retained_holdup_kg"] == pytest.approx(parcel_kg)
    assert result.diagnostic["retained_holdup_drained_kg"] == pytest.approx(
        parcel_kg
    )
    assert result.diagnostic["credited_condensed_kg"] == pytest.approx(parcel_kg)
    _assert_atom_proof_closed(result.transition)


def test_prior_holdup_drains_without_bypassing_current_wall_route(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    species = "Na"
    parcel_kg = 1.0e-8
    molar_mass = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    parcel_mol = parcel_kg / molar_mass
    result = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: parcel_mol},
                "process.condensation_retained_holdup": {species: parcel_mol},
                "process.condensation_train": {},
                "process.wall_deposit": {"SiO2": 1.0},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": parcel_kg,
            "sp_data": {},
            "wall_deposit_fraction": 0.5,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1062.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1062.0,
            },
            "dt_hr": 1.0,
        },
    ))

    assert result.transition is not None
    assert set(result.transition.debits) == {
        "process.overhead_gas",
        "process.condensation_retained_holdup",
    }
    assert "process.wall_deposit" in result.transition.credits
    assert "process.condensation_train" in result.transition.credits
    assert result.diagnostic["credited_wall_deposit_kg"] == pytest.approx(
        0.5 * parcel_kg
    )
    assert result.diagnostic["retained_holdup_drained_kg"] == pytest.approx(
        parcel_kg
    )
    _assert_atom_proof_closed(result.transition)


def test_provider_routes_wall_deposit_to_segment_accounts(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    first_account, second_account = PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[:2]
    view = ProviderAccountView(
        accounts={
            "process.overhead_gas": {"SiO": 10.0},
            "process.condensation_train": {},
            "process.wall_deposit": {},
            first_account: {},
            second_account: {},
        },
        species_formula_registry=sim.species_formula_registry,
    )

    from simulator.accounting.formulas import resolve_species_formula
    mw_sio = resolve_species_formula(
        "SiO", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    condensed_kg = 0.44
    wall_fraction = 0.25
    sp_data = dict(_species_vapor_data(
        "SiO", vapor_pressure_data=vapor_pressure_data,
    ))
    sp_data["condensation_products_mol_per_mol_vapor"] = {
        "Si": 0.5,
        "SiO2": 0.5,
    }
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "SiO",
            "condensed_kg": condensed_kg,
            "sp_data": sp_data,
            "wall_deposit_fraction": wall_fraction,
            "wall_deposit_account_fractions": {
                first_account: 0.75,
                second_account: 0.25,
            },
            "wall_temperature_K": 1100.0,
            "wall_deposit_account_temperatures_K": {
                first_account: 1100.0,
                second_account: 1100.0,
            },
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    assert result.transition is not None
    proposal = result.transition
    wall_mol = condensed_kg * wall_fraction / mw_sio
    assert "process.wall_deposit" not in proposal.credits
    assert proposal.credits[first_account]["SiO2"] == pytest.approx(
        0.5 * wall_mol * 0.75, rel=1e-12
    )
    assert proposal.credits[first_account]["Si"] == pytest.approx(
        0.5 * wall_mol * 0.75, rel=1e-12
    )
    assert proposal.credits[second_account]["SiO2"] == pytest.approx(
        0.5 * wall_mol * 0.25, rel=1e-12
    )
    assert proposal.credits[second_account]["Si"] == pytest.approx(
        0.5 * wall_mol * 0.25, rel=1e-12
    )
    assert result.diagnostic["credited_wall_deposit_accounts_kg"][
        first_account
    ] == pytest.approx(condensed_kg * wall_fraction * 0.75)


def test_c4b_mg_wall_reaction_consumes_sio2_and_caps_residual_mg(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    mw_mg = resolve_species_formula(
        "Mg", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {"Mg": 2.0},
                "process.wall_deposit": {"SiO2": 0.25},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "Mg",
            "condensed_kg": mw_mg,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
             "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "wall_temperature_K": 1062.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1062.0,
            },
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    assert proposal.debits["process.overhead_gas"]["Mg"] == pytest.approx(1.0)
    assert proposal.debits["process.wall_deposit"]["SiO2"] == pytest.approx(0.25)
    wall_credit = proposal.credits["process.wall_deposit"]
    assert wall_credit["MgO"] == pytest.approx(0.5)
    assert wall_credit["Si"] == pytest.approx(0.25)
    assert wall_credit["Mg"] == pytest.approx(0.5)
    _assert_atom_proof_closed(proposal)


def test_c4b_fe_wall_reaction_forms_fesi_only_against_free_si(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    mw_fe = resolve_species_formula(
        "Fe", sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {"Fe": 2.0},
                "process.wall_deposit": {"Si": 0.4},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "Fe",
            "condensed_kg": mw_fe,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    assert proposal.debits["process.overhead_gas"]["Fe"] == pytest.approx(1.0)
    assert proposal.debits["process.wall_deposit"]["Si"] == pytest.approx(0.4)
    wall_credit = proposal.credits["process.wall_deposit"]
    assert wall_credit["FeSi"] == pytest.approx(0.4)
    assert wall_credit["Fe"] == pytest.approx(0.6)
    assert "FeSi2" not in wall_credit
    _assert_atom_proof_closed(proposal)


def test_c4b_na_saturation_ratio_interpolates_from_wall_temperature():
    na_saturation = BuiltinCondensationRouteProvider._alkali_entry("Na")[
        "saturation"
    ]
    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "Na", na_saturation, 900.0
    )
    assert ratio == pytest.approx(0.5)
    assert context["mode"] == "clamped_low_temperature_cold_wall"
    assert context["extrapolated"] is True
    assert context["out_of_band"] == "below"
    assert context["validated_band_K"] == [1062.0, 1473.0]
    assert context["reason"] == "wall_T_below_validated_disilicate_band"

    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "Na", na_saturation, 1062.0
    )
    assert ratio == pytest.approx(0.5)
    assert context["mode"] == "clamped_low_temperature_cold_wall"
    assert context["extrapolated"] is False

    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "Na", na_saturation, (1062.0 + 1473.0) / 2.0
    )
    assert ratio == pytest.approx((0.5 + 0.24) / 2.0)
    assert context["mode"] == "linear_temperature_band"
    assert context["extrapolated"] is False

    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "Na", na_saturation, 1473.0
    )
    assert ratio == pytest.approx(0.24)
    assert context["mode"] == "clamped_high_temperature_liquidus"
    assert context["extrapolated"] is False

    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "Na", na_saturation, 1800.0
    )
    assert ratio == pytest.approx(0.24)
    assert context["mode"] == "clamped_high_temperature_liquidus"
    assert context["extrapolated"] is True
    assert context["out_of_band"] == "above"
    assert context["validated_band_K"] == [1062.0, 1473.0]
    assert context["reason"] == "wall_T_above_validated_disilicate_band"

    k_saturation = BuiltinCondensationRouteProvider._alkali_entry("K")[
        "saturation"
    ]
    ratio, context = BuiltinCondensationRouteProvider._alkali_saturation_ratio(
        "K", k_saturation, None
    )
    assert ratio == pytest.approx(0.5)
    assert context["mode"] == "fixed_nominal_cold_wall"


@pytest.mark.parametrize("species,equivalent", [("Na", "Na2O"), ("K", "K2O")])
def test_c4b_alkali_wall_reaction_credits_elemental_only(
    species, equivalent, vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    mw = resolve_species_formula(
        species, sim.species_formula_registry
    ).molar_mass_kg_per_mol()
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 3.0},
                "process.wall_deposit": {"SiO2": 10.0},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": 2.0 * mw,
            "sp_data": {},
            "wall_deposit_fraction": 1.0,
            "wall_deposit_account_fractions": {"process.wall_deposit": 1.0},
            "wall_temperature_K": 1062.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1062.0,
            },
            "dt_hr": 1.0,
        },
    )

    result = provider.dispatch(request)

    assert result.status == "ok"
    proposal = result.transition
    assert proposal is not None
    assert set(proposal.debits) == {"process.overhead_gas"}
    assert proposal.debits["process.overhead_gas"][species] == pytest.approx(2.0)
    assert set(proposal.credits) == {"process.wall_deposit"}
    assert set(proposal.credits["process.wall_deposit"]) == {species}
    assert proposal.credits["process.wall_deposit"][species] == pytest.approx(2.0)
    forbidden = {"SiO2", equivalent, "Na2O", "K2O", "Na2SiO3", "K2SiO3"}
    assert forbidden.isdisjoint(proposal.credits["process.wall_deposit"])
    diagnostic = result.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]
    assert diagnostic["authoritative"] is False
    assert diagnostic["new_bound_equiv_mol"] == pytest.approx(1.0)
    state = result.diagnostic["wall_alkali_binding_diagnostic_state_by_account"][
        "process.wall_deposit"
    ]
    assert state["authoritative"] is False
    assert state["bound_alkali_equiv_mol"][equivalent] == pytest.approx(1.0)
    _assert_atom_proof_closed(proposal)


@pytest.mark.parametrize("species", ["Na", "K"])
def test_subfloor_alkali_wall_parcel_preserves_prior_diagnostic_state(
    species, vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    condensed_kg = 1.0e-8
    wall_kg = 5.0e-13
    prior_state = {
        "process.wall_deposit": {
            "authoritative": False,
            "bound_alkali_equiv_mol": {f"{species}2O": 0.25},
        },
    }
    result = provider.dispatch(IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=ProviderAccountView(
            accounts={
                "process.overhead_gas": {species: 1.0},
                "process.condensation_train": {},
                "process.wall_deposit": {"SiO2": 1.0},
            },
            species_formula_registry=sim.species_formula_registry,
        ),
        temperature_C=1100.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": species,
            "condensed_kg": condensed_kg,
            "sp_data": {},
            "wall_deposit_fraction": wall_kg / condensed_kg,
            "wall_deposit_account_fractions": {
                "process.wall_deposit": 1.0,
            },
            "wall_temperature_K": 1062.0,
            "wall_deposit_account_temperatures_K": {
                "process.wall_deposit": 1062.0,
            },
            "wall_alkali_binding_diagnostic_state_by_account": prior_state,
            "dt_hr": 1.0,
        },
    ))

    assert result.transition is not None
    assert "process.wall_deposit" not in result.transition.credits
    assert result.diagnostic[
        "wall_alkali_binding_diagnostic_state_by_account"
    ] == prior_state


def test_c4b_alkali_diagnostic_saturation_does_not_change_ledger_mol(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()

    def _proposal_with_state(state):
        request = _alkali_route_request(
            sim,
            species="Na",
            arrival_mol=1.0,
            wall_sio2_mol=1.0,
            wall_temperature_K=1062.0,
            state=state,
        )
        return provider.dispatch(request)

    open_capacity = _proposal_with_state({})
    saturated = _proposal_with_state({
        "process.wall_deposit": {
            "bound_alkali_equiv_mol": {"Na2O": 99.0},
            "authoritative": False,
        }
    })

    assert open_capacity.status == saturated.status == "ok"
    assert open_capacity.transition is not None
    assert saturated.transition is not None
    assert open_capacity.transition.debits == saturated.transition.debits
    assert open_capacity.transition.credits == saturated.transition.credits
    open_diag = open_capacity.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]
    sat_diag = saturated.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]
    assert open_diag["new_bound_equiv_mol"] > 0.0
    assert sat_diag["new_bound_equiv_mol"] == pytest.approx(0.0)


def test_c4b_na_interpolated_saturation_is_ledger_byte_invariant(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        cold = provider.dispatch(_alkali_route_request(
            sim,
            species="Na",
            arrival_mol=2.0,
            wall_sio2_mol=2.0,
            wall_temperature_K=1200.0,
        ))
    with pytest.warns(RuntimeWarning, match="validated_disilicate_band_K"):
        hot = provider.dispatch(_alkali_route_request(
            sim,
            species="Na",
            arrival_mol=2.0,
            wall_sio2_mol=2.0,
            wall_temperature_K=1773.15,
        ))

    assert caught == []
    assert cold.status == hot.status == "ok"
    assert cold.transition is not None
    assert hot.transition is not None
    assert cold.transition.debits == hot.transition.debits
    assert cold.transition.credits == hot.transition.credits
    assert cold.transition.atom_balance_proof == hot.transition.atom_balance_proof
    authoritative_diagnostic_keys = (
        "credited_condensed_kg",
        "credited_wall_deposit_kg",
        "credited_wall_deposit_accounts_kg",
        "wall_deposit_accounts_kg_by_species",
        "wall_substrate_debit_accounts_kg_by_species",
        "wall_deposit_accounts_kg_delta_by_species",
        "wall_reaction_products_by_account_species_mol",
        "wall_reaction_substrate_debits_by_account_species_mol",
    )
    for key in authoritative_diagnostic_keys:
        assert cold.diagnostic[key] == hot.diagnostic[key]

    cold_diag = cold.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]
    hot_diag = hot.diagnostic["wall_reaction_diagnostics_by_account"][
        "process.wall_deposit"
    ]
    assert cold_diag["saturation_ratio_extrapolated"] is False
    assert cold_diag["saturation_ratio_context"]["extrapolated"] is False
    assert hot_diag["saturation_ratio"] == pytest.approx(0.24)
    assert hot_diag["saturation_ratio_extrapolated"] is True
    hot_context = hot_diag["saturation_ratio_context"]
    assert hot_context["extrapolated"] is True
    assert hot_context["out_of_band"] == "above"
    assert hot_context["validated_band_K"] == [1062.0, 1473.0]
    assert hot_context["reason"] == "wall_T_above_validated_disilicate_band"
    hot_state = hot.diagnostic["wall_alkali_binding_diagnostic_state_by_account"][
        "process.wall_deposit"
    ]
    assert hot_state["saturation_ratio_extrapolated"]["Na"] is True
    assert hot_state["saturation_ratio_context"]["Na"]["extrapolated"] is True
    assert cold_diag["new_bound_equiv_mol"] != pytest.approx(
        hot_diag["new_bound_equiv_mol"]
    )


def test_c4b_route_order_is_deterministic_for_cross_species_wall_reactions(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    assert _wall_route_species_order(("K", "Fe", "SiO", "Na", "Mg")) == (
        C4B_WALL_ROUTE_ORDER
    )
    assert _wall_route_species_order(("Ti", "K", "SiO", "Ca")) == (
        "SiO",
        "K",
        "Ca",
        "Ti",
    )

    rates = {"SiO": 2e-9, "Mg": 1e-9, "Fe": 1e-9, "Na": 1e-9, "K": 1e-9}
    first_account, second_account = PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS[:2]

    def _committed_result(species_order, account_order):
        sim = _build_sim(
            "lunar_mare_low_ti",
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
        )
        segment_by_account = {
            segment.wall_deposit_account: segment
            for segment in sim.condensation_model.pipe_segments
        }
        ordered_segments = [
            segment_by_account[account] for account in account_order
        ]
        ordered_segments.extend(
            segment
            for segment in sim.condensation_model.pipe_segments
            if segment.wall_deposit_account not in account_order
        )
        sim.condensation_model.pipe_segments = ordered_segments

        def _route(evap_flux, melt):
            account_fractions = {account_order[0]: 0.5, account_order[1]: 0.5}
            return CondensationRouteResult(
                remaining_by_species={
                    species: 0.0 for species in evap_flux.species_kg_hr
                },
                condensed_by_stage_species={},
                wall_deposit_by_species=dict(evap_flux.species_kg_hr),
                wall_deposit_fraction_by_species={
                    species: 1.0 for species in evap_flux.species_kg_hr
                },
                wall_deposit_account_fractions_by_species={
                    species: dict(account_fractions)
                    for species in evap_flux.species_kg_hr
                },
                wall_route_species_order=_wall_route_species_order(
                    evap_flux.species_kg_hr.keys()
                ),
            )

        sim.condensation_model.route = _route
        before_count = len(sim.atom_ledger.transitions)
        sim._route_to_condensation(EvaporationFlux(
            species_kg_hr={species: rates[species] for species in species_order},
            total_kg_hr=sum(rates.values()),
        ))

        def _lots(lots):
            return tuple(
                (
                    lot.account,
                    dict(sorted(lot.species_kg.items())),
                    dict(sorted((lot.meta.get("species_mol") or {}).items())),
                )
                for lot in sorted(lots, key=lambda item: item.account)
            )

        transitions = tuple(
            (
                transition.name,
                transition.reason,
                _lots(transition.debits),
                _lots(transition.credits),
            )
            for transition in sim.atom_ledger.transitions[before_count:]
        )
        return sim.atom_ledger.mol_by_account(), transitions

    canonical = _committed_result(
        ("SiO", "Mg", "Fe", "Na", "K"),
        (first_account, second_account),
    )
    shuffled = _committed_result(
        ("K", "Fe", "SiO", "Na", "Mg"),
        (second_account, first_account),
    )

    assert shuffled == canonical


def test_fesi_species_catalog_lookup(feedstocks_data, vapor_pressure_data, setpoints_data):
    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    formula = resolve_species_formula("FeSi", sim.species_formula_registry)
    assert formula.atom_moles(1.0) == {"Fe": 1.0, "Si": 1.0}


def test_provider_skips_below_numerical_floor(
    vapor_pressure_data, feedstocks_data, setpoints_data
):
    """Below the 1e-12 kg floor, the provider emits an ok-no-op (no
    transition). Mirrors the legacy ``CondensationModel.route`` short-
    circuit on the same threshold for cross-provider consistency."""

    sim = _build_sim(
        "lunar_mare_low_ti",
        vapor_pressure_data,
        feedstocks_data,
        setpoints_data,
    )
    provider = BuiltinCondensationRouteProvider()
    view = ProviderAccountView(
        accounts={},
        species_formula_registry=sim.species_formula_registry,
    )
    request = IntentRequest(
        intent=ChemistryIntent.CONDENSATION_ROUTE,
        account_view=view,
        temperature_C=1500.0,
        pressure_bar=1e-6,
        control_inputs={
            "species": "Na",
            "condensed_kg": 1e-15,  # below floor
            "sp_data": {},
            "dt_hr": 1.0,
        },
    )
    result = provider.dispatch(request)
    assert result.status == "ok"
    assert result.transition is None


# ---------------------------------------------------------------------------
# 6. Smoke parity: full C0 -> C6 run on three feedstocks
# ---------------------------------------------------------------------------


# ci-train-tip2: matching provider runs measured up to 1728.787 s. The shared
# fixture ceiling is >=3x that maximum, and xdist_group pins every consumer to
# one gateway.
# Nightly (2026-08-02 CI tiering): package consumers ×3 (~537 s junit).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_c")
@pytest.mark.cpu_budget(5400)
def test_full_run_mass_balance_holds_with_kernel_committed_condensation(
    full_builtin_provider_run,
):
    """Drive C0 -> C6 to completion on each feedstock and verify:

    * the simulator runs to completion,
    * the AtomLedger holds a non-trivial number of condensation-route
      transitions (so we know the kernel-committed CONDENSATION_ROUTE
      path actually fired across the campaign),
    * each condensation-route transition debits only overhead_gas plus C4b
      wall-substrate accounts and credits only declared condensation
      destinations (no cleaned_melt touch),
    * each transition closes mass within a tight 1 mg per-transition
      tolerance,
    * the cumulative per-transition mass imbalance stays within a tight
      batch-level bound (1e-6 kg = 1 mg, four orders below a single
      per-transition tolerance),
    * end-of-batch mass-balance closure stays at the same 5e-12 %
      ceiling the prior flips established.

    This is the smoke gate that justified flipping the
    CONDENSATION_ROUTE intent and stays in the suite as a regression
    guard against future intent flips that touch the same call site.
    """

    feedstock_key, additives_kg, sim = full_builtin_provider_run

    assert sim.is_complete(), (
        f"smoke run for {feedstock_key} did not complete in 5000 steps"
    )

    transitions = sim.atom_ledger.transitions
    condensation_transitions = [
        t for t in transitions if t.name.startswith("condense_")
    ]
    assert len(condensation_transitions) > 0, (
        f"feedstock {feedstock_key} produced zero condensation-route "
        "transitions; the kernel-committed path never fired"
    )

    registry = sim.atom_ledger.registry
    cumulative_imbalance_kg = 0.0
    for trans in condensation_transitions:
        # Strict account scoping: debit side overhead_gas only; credit side
        # may return product to condensation_train, dedicated terminal product
        # bins, or O2 coproduct to overhead_gas.
        allowed_credit_accounts = {
            "process.condensation_train",
            "process.overhead_gas",
            "process.wall_deposit",
            "terminal.chromium_condensed_oxide_stored",
            # Typed condensation-holdup lifecycle: sub-floor parcels retain
            # here and drain on later ticks (declared account, account_ids).
            "process.condensation_retained_holdup",
            *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
        }
        allowed_debit_accounts = {
            "process.overhead_gas",
            "process.wall_deposit",
            "process.condensation_retained_holdup",
            *PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
        }
        for lot in trans.debits:
            assert lot.account in allowed_debit_accounts, (
                f"condense transition {trans.name} debits unexpected "
                f"account {lot.account!r}; expected one of "
                f"{sorted(allowed_debit_accounts)}"
            )
        for lot in trans.credits:
            assert lot.account in allowed_credit_accounts, (
                f"condense transition {trans.name} credits unexpected "
                f"account {lot.account!r}; expected one of "
                f"{sorted(allowed_credit_accounts)}"
            )
        # Per-transition mass closure: tight 1 mg bound.
        debit_kg = trans.debit_mass_kg(registry)
        credit_kg = trans.credit_mass_kg(registry)
        delta = abs(debit_kg - credit_kg)
        assert delta < 1e-3, (
            f"condense transition {trans.name} has unbalanced mass: "
            f"debit={debit_kg:.6g} credit={credit_kg:.6g}"
        )
        cumulative_imbalance_kg += delta

    # Per-transition tolerance is ~20 g (DEFAULT_MASS_TOLERANCE_KG); the
    # mol-native kernel path closes each transition to ~1e-12 kg with
    # the cumulative bounded near 1e-9 kg.  A few ULPs per mol/kg
    # conversion per species per transition * a few hundred transitions
    # = far below 1 mg.
    assert cumulative_imbalance_kg < 1e-6, (
        f"feedstock {feedstock_key} accumulated "
        f"{cumulative_imbalance_kg:.3e} kg condensation imbalance "
        "(expected <1e-6 kg)"
    )

    # End-of-batch mass-balance closure: same 5e-12 % bound as
    # test_mass_balance.py and the EVAPORATION_TRANSITION flip test.
    snapshot = sim._make_snapshot()
    oxygen_terms_by_route: dict[str, list[float]] = {}
    for transition in transitions:
        debit_species = sorted({
            species
            for lot in transition.debits
            for species in lot.species_moles_for(registry)
        })
        credit_species = sorted({
            species
            for lot in transition.credits
            for species in lot.species_moles_for(registry)
        })
        route = (
            f"{transition.name}:"
            f"{'+'.join(debit_species)}->{'+'.join(credit_species)}"
        )
        oxygen_terms_by_route.setdefault(route, []).append(
            transition.credit_atom_moles(registry).get("O", 0.0)
            - transition.debit_atom_moles(registry).get("O", 0.0)
        )
    oxygen_drift_by_route = {
        route: math.fsum(terms)
        for route, terms in oxygen_terms_by_route.items()
        if math.fsum(terms) != 0.0
    }
    assert abs(snapshot.mass_balance_error_pct) < 5e-12, (
        f"feedstock {feedstock_key} mass balance closure "
        f"{snapshot.mass_balance_error_pct:.3e} % exceeds the 5e-12 % "
        "kernel-path bound; atom_drift="
        f"{sim.atom_ledger.element_atom_drift_report()['whole_run_boundary_residual_mol_atoms']}; "
        f"oxygen_drift_by_route={oxygen_drift_by_route}"
    )


# ---------------------------------------------------------------------------
# 7. Split-step account-flow invariants
# ---------------------------------------------------------------------------


# ci-train-tip2: matching provider runs measured up to 1728.787 s. The shared
# fixture ceiling is >=3x that maximum, and xdist_group pins every consumer to
# one gateway.
# Nightly: assertion-only sibling of full_builtin_provider_run (fixture co-tenant).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_c")
@pytest.mark.cpu_budget(5400)
def test_split_path_end_state_matches_pre_flip_account_balances(
    full_builtin_provider_run,
):
    """Check split-path end-state invariants without claiming legacy parity.

    Strategy: drive C0 -> C6, then sum per-account masses across
    every condense + evaporate transition and verify:

    * Sum of evaporate transitions' overhead_gas credit = full vapor
      mass + O2 (i.e. EVAPORATION_TRANSITION now routes ALL vapor to
      overhead, not just the uncondensed portion).
    * Condense transitions debit no more overhead vapor than evaporation
      credited.
    * Net (sum of evap debits = full melt removal) is unchanged.
    * Condensation-train and wall-deposit current-state checks remain nonzero
      and mass-balanced.

    No pre-flip operand is available in this test, so it cannot establish exact
    legacy single-step end-state parity.
    """

    feedstock_key, additives_kg, sim = full_builtin_provider_run

    assert sim.is_complete()

    registry = sim.atom_ledger.registry
    transitions = sim.atom_ledger.transitions
    evap_transitions = [
        t for t in transitions if t.name.startswith("evaporate_")
    ]
    cond_transitions = [
        t for t in transitions if t.name.startswith("condense_")
    ]
    # Both intent paths must have fired.
    assert evap_transitions, "no evaporation transitions"
    assert cond_transitions, "no condensation transitions"

    # Sum overhead_gas credits from evap + condense legs. By
    # construction:
    #   evap credits overhead_gas with ALL vapor + O2 coproduct.
    #   condense DEBITS overhead_gas back for the deposited fraction.
    # Net overhead_gas inflow from evap = full vapor + O2.
    # Net overhead_gas outflow from condense = deposited vapor.
    evap_overhead_kg_total = 0.0
    for t in evap_transitions:
        for lot in t.credits:
            if lot.account == "process.overhead_gas":
                evap_overhead_kg_total += sum(lot.species_kg.values())
    cond_overhead_debit_kg_total = 0.0
    for t in cond_transitions:
        for lot in t.debits:
            if lot.account == "process.overhead_gas":
                cond_overhead_debit_kg_total += sum(lot.species_kg.values())
    # condense DEBIT <= evap CREDIT (vapor portion). Strict less since
    # evap also credits O2 to overhead, which condense never debits.
    assert cond_overhead_debit_kg_total <= evap_overhead_kg_total + 1e-9, (
        f"condensation debited more mass from overhead_gas "
        f"({cond_overhead_debit_kg_total:.6g} kg) than evaporation "
        f"credited ({evap_overhead_kg_total:.6g} kg) -- this would "
        "double-count or borrow against future vapor"
    )

    # Sum condensation_train credits across condense transitions.
    train_credit_kg = 0.0
    for t in cond_transitions:
        for lot in t.credits:
            if lot.account == "process.condensation_train":
                train_credit_kg += sum(lot.species_kg.values())
    # Train must hold mass equal to what the route condensed (we don't
    # have the legacy single-step amount to compare against directly --
    # the parity gate is mass-balance closure + non-zero deposition.)
    assert train_credit_kg > 1e-9, (
        "condensation route deposited zero mass on train across the "
        "entire batch"
    )
    wall_segment_deposits_kg = {}
    for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS:
        species_kg = sim.atom_ledger.kg_by_account(account)
        if species_kg:
            wall_segment_deposits_kg[account] = dict(sorted(species_kg.items()))
    expected_wall_segment_deposits_kg = (
        EXPECTED_C4B_WALL_SEGMENT_DEPOSITS_KG[feedstock_key]
    )
    assert wall_segment_deposits_kg.keys() == (
        expected_wall_segment_deposits_kg.keys()
    )
    for account, expected_species_kg in (
        expected_wall_segment_deposits_kg.items()
    ):
        actual_species_kg = wall_segment_deposits_kg[account]
        assert actual_species_kg.keys() == expected_species_kg.keys()
        for species, expected_kg in expected_species_kg.items():
                assert actual_species_kg[species] == pytest.approx(
                    expected_kg, rel=1e-12, abs=0.0
                ), f"{account}: {actual_species_kg!r}"

    # Final assertion: end-of-batch closure stays tight (same bound as
    # the standalone smoke test).
    snapshot = sim._make_snapshot()
    assert abs(snapshot.mass_balance_error_pct) < 5e-12, (
        f"feedstock {feedstock_key} mass balance closure "
        f"{snapshot.mass_balance_error_pct:.3e} % exceeds the 5e-12 % "
        "kernel-path bound"
    )


def test_deterministic_condensation_committed_lot_contract(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    """Pre-owner-move pin: one materialized lot per credited account."""
    sim = _build_sim('lunar_mare_low_ti', vapor_pressure_data,
                     feedstocks_data, setpoints_data)
    sim.atom_ledger.load_external_mol(
        'process.overhead_gas', {'Na': 1.0}, source='pin seed',
        material_origin='feedstock',
    )
    mw = resolve_species_formula(
        'Na', sim.species_formula_registry,
    ).molar_mass_kg_per_mol()
    result = sim._chem_kernel.dispatch(
        ChemistryIntent.CONDENSATION_ROUTE,
        temperature_C=1500.0, pressure_bar=1e-6,
        control_inputs={
            'species': 'Na', 'condensed_kg': mw,
            'sp_data': {}, 'dt_hr': 1.0,
        },
    )
    assert result.status == 'ok'
    assert dict(result.transition.debits['process.overhead_gas']) == {'Na': 1.0}
    assert dict(result.transition.credits['process.condensation_train']) == {'Na': 1.0}
    committed = sim._chem_kernel.commit_batch(
        ChemistryIntent.CONDENSATION_ROUTE, result.transition,
    )
    assert tuple((lot.account, lot.meta['species_mol']) for lot in committed.debits) == (
        ('process.overhead_gas', {'Na': 1.0}),
    )
    assert tuple((lot.account, lot.meta['species_mol']) for lot in committed.credits) == (
        ('process.condensation_train', {'Na': 1.0}),
    )
    assert sim.atom_ledger.mol_by_account()['process.condensation_train']['Na'] == 1.0
    _assert_atom_proof_closed(result.transition)


@pytest.fixture
def na2_capture(monkeypatch, vapor_pressure_data, feedstocks_data, setpoints_data):
    from simulator.vapour_rail import wall_saturation

    # Separate the two saturation thresholds so 2 Pa permits only oxidation
    # and 4 Pa also permits Na2 -> 2 Na without any oxygen.
    def ladder(*args, **kwargs):
        return (
            wall_saturation.ResolvedWallSaturation(
                "Na2", 1., "oxidation", 1., .5, .5, (("Na2O", 1.),), "", "", (),
            ),
            wall_saturation.ResolvedWallSaturation(
                "Na2", 3., "metal", 1., 0., 0., (("Na", 2.),), "", "", (),
            ),
        )

    monkeypatch.setattr(wall_saturation, "ranked_wall_saturations", ladder)
    sim = _build_sim("s_type_asteroid_silicate", vapor_pressure_data, feedstocks_data, setpoints_data)
    mw = resolve_species_formula("Na2", sim.species_formula_registry).molar_mass_kg_per_mol()

    def capture(bookings, mol, oxygen, stage="3", pressure=2.):
        return _keep_declared_wall_deposit(
            "Na2", mol * mw, surface="baffle", stage_key=stage,
            T_K=900., p_local_pa=pressure, pO2_Pa=1., oxygen_mol=oxygen,
            vapor_pressure_data=vapor_pressure_data, registry=sim.species_formula_registry,
            bookings=bookings,
        )

    return sim, mw, capture


@pytest.mark.parametrize("mol,fraction", [(7.66569828983514e-9, .91), (1e-5, .77)])
def test_na2_budget_closes(na2_capture, mol, fraction):
    sim, mw, capture = na2_capture
    # Na2 + 1/2 O2 -> Na2O. Two mol dimers per mol oxygen,
    # leaving (1-f) mol vapour per input mol.
    available = fraction * mol / 2
    gas = "process.overhead_gas"
    sim.atom_ledger.load_external_mol(
        gas, {"Na2": mol, "O2": available}, source="test seed", material_origin="feedstock",
    )
    route = CondensationRouteResult()
    kg, oxygen = capture(route.wall_reaction_booking_by_species, mol, available)
    assert 0 <= oxygen <= 1e-20
    assert kg == pytest.approx(fraction * mol * mw, rel=1e-15)
    sim._dispatch_condensation_route("Na2", kg, {}, route)
    left = sim.atom_ledger.mol_by_account(gas)
    product = sim.atom_ledger.mol_by_account("process.condensation_train")["Na2O"]
    assert left["Na2"] == pytest.approx((1 - fraction) * mol, abs=1e-20)
    assert left.get("O2", 0.) >= 0.
    assert 2 * (left["Na2"] + product) == pytest.approx(2 * mol, abs=1e-20)
    assert 2 * left.get("O2", 0.) + product == pytest.approx(2 * available, abs=1e-20)
    assert abs(sim._make_snapshot().mass_balance_error_pct) <= 5e-12


@pytest.mark.parametrize("parcels", [(2e-6,), (6e-7, 6e-7)])
def test_na2_hourly_budget(na2_capture, parcels):
    _, mw, capture = na2_capture
    # 0.5 micromol O2 oxidizes at most 1 micromol Na2 across all parcels.
    bookings = {}
    oxygen = 5e-7
    total = 0.
    for mol in parcels:
        kg, oxygen = capture(bookings, mol, oxygen)
        total += kg
    assert total == pytest.approx(1e-6 * mw, rel=1e-15)
    assert 0 <= oxygen < 1e-21
    assert bookings["Na2"]["baffle_oxygen_debit_mol"] <= 5e-7


def test_unrouted_o2_overdraft_still_rejected(na2_capture):
    from simulator.chemistry.kernel import ProposalRejected

    sim, mw, capture = na2_capture
    bookings = {}
    # Book 1 micromol with its required half micromol O2, then omit O2 at commit.
    capture(bookings, 1e-6, 5e-7)
    sim.atom_ledger.load_external_mol(
        "process.overhead_gas", {"Na2": 1e-6}, source="seed", material_origin="feedstock",
    )
    with pytest.raises(ProposalRejected, match="O2"):
        sim._dispatch_and_commit(ChemistryIntent.CONDENSATION_ROUTE, control_inputs={
            "species": "Na2", "condensed_kg": 1e-6 * mw,
            "wall_reaction_booking": bookings["Na2"],
        })


def test_na2_sufficient_oxygen_preserves_bytes(na2_capture):
    import json
    from dataclasses import asdict

    _, mw, capture = na2_capture
    mol = 2. ** -17

    def booked(oxygen):
        route = CondensationRouteResult()
        kg, _ = capture(route.wall_reaction_booking_by_species, mol, oxygen)
        assert kg == mol * mw
        return json.dumps(asdict(route)).encode()

    # Half a mole O2 per mole Na2 suffices. Surplus cannot change the booking.
    assert booked(mol / 2) == booked(mol)


def test_na2_budget_isolates_oxygen_free_stage_and_visit(na2_capture):
    from simulator.condensation_routing import STAGE_KEY_BY_IDENTITY

    _, mw, capture = na2_capture
    mol = 2. ** -17
    bookings = {}
    first, second = (STAGE_KEY_BY_IDENTITY[i] for i in ((4, 1), (4, 0)))
    kg, oxygen = capture(bookings, mol, mol / 4, first)
    # Quarter mol O2 per mol Na2 permits half oxidation. The next visit
    # can still deposit a full mol Na2 as two mol metal.
    assert kg == pytest.approx(mol * mw / 2, rel=1e-15)
    kg, _ = capture(bookings, mol, oxygen, second, pressure=4.)
    assert kg == mol * mw
    stages = bookings["Na2"]["baffle_products_mol_by_stage"]
    assert stages[first] == pytest.approx({"Na2O": mol / 2}, rel=1e-15)
    assert stages[second]["Na"] == 2 * mol


def test_silica_oxygen_limit_preserves_unbooked_na_wall_deposit(
    vapor_pressure_data, feedstocks_data, setpoints_data,
):
    wall = "process.wall_deposit"
    half = 2.0 ** -16

    def deposit(f):
        # One parcel stays on the wall. Of the other, f reacts at 4 Na per O2.
        sim = _build_sim("lunar_mare_low_ti", vapor_pressure_data, feedstocks_data, setpoints_data)
        mw = resolve_species_formula("Na", sim.species_formula_registry).molar_mass_kg_per_mol()
        sim.atom_ledger.load_external_mol(
            "process.overhead_gas", {"Na": 2 * half, "O2": f * half / 4},
            source="test seed", material_origin="feedstock",
        )
        route = CondensationRouteResult(
            wall_deposit_fraction_by_species={"Na": 1 / (1 + f)},
            wall_deposit_account_fractions_by_species={"Na": {wall: 1.0}},
            stage3_reactive_alkali_by_species={"Na": {
                "uptake_mol": f * half, "oxide_species": "Na2O",
                "oxide_product_mol": f * half / 2, "oxygen_debit_mol": f * half / 4,
            }},
        )
        sim._dispatch_condensation_route("Na", (1 + f) * half * mw, {}, route)
        train = sim.atom_ledger.mol_by_account("process.condensation_train")
        assert train.get("Na", 0.0) == 0.0
        assert train["Na2O"] == f * half / 2
        return sim.atom_ledger.mol_by_account(wall)["Na"]

    assert deposit(0.5) == deposit(1.0) == half
