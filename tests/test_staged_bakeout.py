import shlex
from dataclasses import replace
from unittest.mock import patch

import pytest

from simulator.accounting.formulas import (
    ATOMIC_WEIGHTS_G_PER_MOL,
    resolve_species_formula,
)
from simulator.core import FERRIC_DIVERGENCE_WARNING_THRESHOLD
from simulator.evaporation import EvaporationFluxRefusal
from simulator.session_cli import SessionScriptRunner
import simulator.session_cli as session_cli_module
from simulator.state import (
    PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS,
    STOICH_RATIOS,
    CampaignPhase,
)


FEEDSTOCK = "lunar_mare_low_ti"
NA_DOSE_KG = 12.0
HOT_HOLD_C = 1750.0
MASS_BALANCE_MAX_PCT = 5e-12
METAL_PHASE_FE_ACCOUNTS = (
    "process.metal_phase",
    "process.metal_phase_bottom_pool",
    "process.metal_phase_float_layer",
)
# 2026-07-02 SSO-R ch1(+1c): conserved fO2 integrator + Kress91 isochemical
# T re-referencing replace the per-tick intrinsic-fO2 heuristic re-seed.
# Staged wall SiO shifts -7.1% (2.9403e-4 -> 2.7316e-4); correction-class.
# 2026-07-02 SSO-R ch2c(+fix): evaporative O-loss/metal-loss source terms —
# alkali bakeout now self-oxidizes the melt (metal vapor leaves, O stays),
# raising fO2 into the staged run and suppressing SiO release; wall SiO
# 2.7316e-4 -> 2.0656e-4 (-24%). Correction-class (the lever interaction
# the model was missing).
# 2026-07-02 re-speciation (#82): micro-drift through the coupled route.
# 2026-07-03 LIVE-PO2-SWEEP (#94): sweep-transport pO2 no longer sees
# pre-bleed holdup O2 during vapor dispatch, so the staged C2A run's SiO
# release (and hence wall deposit) roughly doubles (2.0656e-4 -> 4.7792e-4).
# Correction-class: the old pin encoded the holdup-O2 suppression.
# 2026-07-05 CF-2-lite (t-001): Si(l) Ellingham fit extended to ~2200 K (covers the
# 1750-1800 C staged recipe) shifts the SiO wall deposit +2.11e-10 kg (+4.4e-5%);
# JANAF-grounded physics change, verified controller-side, not a behaviour regression.
# 2026-07-06 CF-3: constant single-cation gamma*X alkali activity lowers
# Na/K vapor, shifting the coupled SiO wall trace while mass balance remains
# closed.
# 2026-07-07 t-141 L&H K standard-term regen: reactive SiO wall deposit
# shifts -1.3605e-7 kg via the K-coupled headspace path (delta matches
# docs-private/research/2026-07-07-t141-kmox/golden-deltas.json).
# 2026-07-11 0.5.10 E-MOVE: phase-basis/two-rail vapor plus K/S fO2 and
# alkali-path changes lower the staged reactive wall deposit.
# 2026-07-11 wave-08 accounting-closure: the old wall-capture pseudo-efficiency
# divided a reference HKL flux into the deposited flux and folded area into a
# dimensionally invalid exponential pseudo-rate; the closed form converts the
# deposited molar wall flux directly (kg/h = J[mol/m2/s] * A[m2] * M[kg/mol]
# * 3600[s/h], per reachable segment, supply-capped). Recomputed by rerun on
# main; mechanism attribution:
# docs-private/reviews/2026-07-11-wave08/runtime-golden-attribution.md
# +1.98e-6 kg (0.0035%) on top of the attribution's worktree value from the
# native-Fe metallic tap fold (shared condensation-train competition).
# 2026-07-18 a91db36 repaired staged trajectory rebaseline on corrected tip
# 0990232.
# 2026-07-21 B1 wall-gate fix: the staged C2A pipework is all hot-wall
# (above SiO T_cond), so the honest segment wall load is ZERO — the old
# nonzero pin was the unguarded backstop's phantom deposit. The genuinely
# cold-segment scenario (nonzero wall coverage) lives in
# test_intentional_pipe_cold_spot_flags_and_changes_wall_deposit.
STAGED_REACTIVE_SIO_WALL_DEPOSIT_KG = 0.0


def _run_script(lines: list[str]):
    runner = SessionScriptRunner()
    for line in lines:
        runner.execute(shlex.split(line), line)
    return runner.session._sim


def _complete_recommended_path(
    runner: SessionScriptRunner,
) -> EvaporationFluxRefusal | None:
    # 2026-07-22 B1: advance regardless of a pending decision — the composed
    # canonical path (C4 window + 160 h final C2A + C6-continue) leaves the
    # sim mid-campaign between decisions, and the old early-return on
    # decision-is-None abandoned the run incomplete. 30 + 8x96 h covers the
    # full staged path with headroom.
    for _ in range(8):
        sim = runner.session._sim
        if sim.is_complete():
            return None
        decision = sim.pending_decision
        if decision is not None:
            sim.apply_decision(decision.decision_type, decision.recommendation)
        try:
            runner.execute(shlex.split("advance 96"), "advance 96")
        except EvaporationFluxRefusal as exc:
            return exc
    return None


def _run_staged(*, complete: bool = False):
    runner = SessionScriptRunner()
    for line in [
        (
            f"start --feedstock={FEEDSTOCK} --campaign=C2A_staged "
            f"--additive=Na={NA_DOSE_KG}"
        ),
        f"adjust campaign_override C2A_staged hold_temp_C {HOT_HOLD_C}",
        "advance 30",
    ]:
        if line.startswith("start "):
            original_load_config_bundle = session_cli_module.load_config_bundle

            def load_config_bundle_with_alpha_fallback(*args, **kwargs):
                bundle = original_load_config_bundle(*args, **kwargs)
                setpoints = dict(bundle.setpoints)
                kernel_config = dict(setpoints.get("chemistry_kernel", {}) or {})
                # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
                kernel_config["allow_unmeasured_alpha_fallback"] = True
                setpoints["chemistry_kernel"] = kernel_config
                return replace(bundle, setpoints=setpoints)

            with patch.object(
                session_cli_module,
                "load_config_bundle",
                load_config_bundle_with_alpha_fallback,
            ):
                runner.execute(shlex.split(line), line)
        else:
            runner.execute(shlex.split(line), line)
    if complete:
        refusal = _complete_recommended_path(runner)
        return runner.session._sim, refusal
    return runner.session._sim


def _run_continuous():
    return _run_script([
        (
            f"start --feedstock={FEEDSTOCK} --campaign=C2A_continuous "
            f"--additive=Na={NA_DOSE_KG}"
        ),
        # SC-109 requires an armed depletion signal before the C2A soft exit, so
        # hour 30 is now the C2A->C3 boundary.  Advance through two complete
        # three-hour C3 shuttle bursts; otherwise no metallothermic tick runs.
        "advance 39",
    ])


def _fe_element_kg(oxides_kg: dict[str, float]) -> float:
    return (
        oxides_kg.get("FeO", 0.0) * STOICH_RATIOS["FeO"][0]
        + oxides_kg.get("Fe2O3", 0.0) * STOICH_RATIOS["Fe2O3"][0]
    )


def _metal_phase_fe_kg(sim) -> float:
    return sum(
        sim.atom_ledger.kg_by_account(account).get("Fe", 0.0)
        for account in METAL_PHASE_FE_ACCOUNTS
    )


def _max_mass_balance_pct(sim) -> float:
    return max(abs(s.mass_balance_error_pct) for s in sim.record.snapshots)


def _transition_side_species_mol(sim, lots, species: str) -> float:
    """Retained mol on one side of a posted transition.

    ``species_moles_for`` is the ledger owner: mol-basis lots return the
    mol the proposal committed, and kg-basis lots divide by the same
    molar mass.
    """
    registry = sim.atom_ledger.registry
    return sum(
        lot.species_moles_for(registry).get(species, 0.0)
        for lot in lots
    )


def _mass_closure_mol_tolerance(sim, species: str) -> float:
    """Mol equivalent of this run's mass-closure bound for one species.

    ``mass_balance_error_pct`` is ``abs(mass_in - mass_out) / mass_in * 100``.
    The gate is ``MASS_BALANCE_MAX_PCT``, so the allowed mass slack is
    ``mass_in * MASS_BALANCE_MAX_PCT / 100`` kg. Dividing by the ledger
    molar mass (kg/mol) gives mol. Unit check: kg / (kg/mol) = mol.
    """
    mass_in_kg = max(
        float(snapshot.mass_in_kg) for snapshot in sim.record.snapshots
    )
    kg_slack = mass_in_kg * MASS_BALANCE_MAX_PCT / 100.0
    formula = resolve_species_formula(species, sim.atom_ledger.registry)
    return kg_slack / formula.molar_mass_kg_per_mol()


def _assert_shuttle_matches_na_limited_ledger(
    shuttle_produced_kg: float,
    na_debit_mol: float,
    fe2o3_consumed_mol: float,
    m_fe_kg_per_mol: float,
) -> None:
    """Na-limited ferric-first identity for the staged Na shuttle.

    2 Na + Fe2O3 -> Na2O + 2 FeO spends two Na and yields no Fe metal.
    Leftover Na reduces FeO (2 Na + FeO -> Na2O + Fe), one Fe per two Na.
    Fe mol = na_debit_mol/2 - fe2o3_consumed_mol. M_Fe is the atomic-weight
    table's Fe in kg/mol, so mol * kg/mol = kg. rel 1e-9 fails if either
    reaction leaks.
    """
    na_limited_fe_kg = (
        na_debit_mol / 2.0 - fe2o3_consumed_mol
    ) * m_fe_kg_per_mol
    assert shuttle_produced_kg == pytest.approx(na_limited_fe_kg, rel=1e-9)


def _assert_shuttle_metal_stays_visible(
    shuttle_produced_kg: float,
    na_debit_mol: float,
    m_fe_kg_per_mol: float,
) -> None:
    """At least 95% of the Na-limited Fe maximum reaches metal.

    The maximum is na_debit_mol/2 * M_Fe, the yield if every Na reduced
    FeO and none was spent on Fe2O3. On green the ferric debit was
    about 3.3% of that maximum. Plain > 0 so an empty ledger cannot pass.
    """
    assert shuttle_produced_kg > 0.0
    assert shuttle_produced_kg >= 0.95 * (na_debit_mol / 2.0) * m_fe_kg_per_mol


def _assert_shuttle_fe_retains_produced(
    shuttle_fe: float,
    shuttle_produced_kg: float,
) -> None:
    """Every kg of shuttle-produced Fe stays in the metal phase.

    c3_na_shuttle_reduction posts its Fe credit to process.metal_phase
    and debits none of it. On this ceiling run that is the only Fe
    credit into the metal-phase accounts.
    metal_phase_stratification_diagnostic then moves that Fe among
    process.metal_phase, the bottom pool, and the float layer — the
    three accounts this sum covers — with equal debit and credit, so
    the sum cannot fall. No posted transition carries metal-phase Fe
    out to vapor or a drain. Other Fe-metal sources contribute 0 kg
    here; a later source could only add. Relative tolerance 1e-9.
    Plain > 0 so an empty metal phase cannot pass.
    """
    assert shuttle_fe > 0.0
    assert shuttle_fe >= shuttle_produced_kg * (1.0 - 1e-9)


def _cumulative_transition_imbalance_kg(sim) -> float:
    registry = sim.atom_ledger.registry
    return sum(
        abs(t.debit_mass_kg(registry) - t.credit_mass_kg(registry))
        for t in sim.atom_ledger.transitions
    )


def _staged_metrics(sim) -> tuple[float, ...]:
    products = sim.product_ledger()
    initial_fe = _fe_element_kg(sim.record.snapshots[0].inventory.raw_components_kg)
    shuttle_fe = _metal_phase_fe_kg(sim)
    sio_stage = sim.train.stages[3].collected_kg
    return (
        round(products.get("Fe", 0.0) / initial_fe, 8),
        round(shuttle_fe, 8),
        round(sio_stage.get("Si", 0.0) + sio_stage.get("SiO2", 0.0), 8),
        round(_max_mass_balance_pct(sim), 16),
    )


@pytest.fixture(scope="module")
def staged_ceiling_case():
    return _run_staged(complete=True)


# gate-2: module fixture advances the recommended staged path until the first
# typed transitional-Kn refusal; ceiling covers fixture setup.
# Nightly (2026-08-02 CI tiering): staged bakeout C2A campaign (~255 s junit).
@pytest.mark.nightly
@pytest.mark.xdist_group("magemin_fullrun_b")
@pytest.mark.cpu_budget(3600)
def test_c2a_staged_k_shuttle_and_conservation_remain_visible(
    staged_ceiling_case,
):
    sim, refusal = staged_ceiling_case
    shuttle_fe = _metal_phase_fe_kg(sim)
    shuttle_snapshots = [
        s for s in sim.record.snapshots
        if s.shuttle_phase == "inject" and s.shuttle_metal_produced_kg_hr > 0.0
    ]
    shuttle_produced_kg = sum(
        snapshot.shuttle_metal_produced_kg_hr for snapshot in shuttle_snapshots
    )

    # The full staged path completes on green; keep this acceptance focused on
    # the shuttle and conservation evidence named by the test.
    assert sim.is_complete()
    assert refusal is None
    assert sim.record.additives_kg["Na"] == pytest.approx(NA_DOSE_KG)
    assert sim.campaign_mgr.overrides["C2A_staged"]["hold_temp_C"] == pytest.approx(
        HOT_HOLD_C
    )
    assert shuttle_snapshots
    # Na debit and Fe2O3 consumed are the posted c3_na_shuttle_reduction
    # lots. M_Fe comes from the atomic-weight table (g/mol / 1000 = kg/mol).
    na_debit_mol = 0.0
    fe2o3_consumed_mol = 0.0
    for transition in sim.atom_ledger.transitions:
        if transition.name != "c3_na_shuttle_reduction":
            continue
        na_debit_mol += _transition_side_species_mol(
            sim, transition.debits, "Na"
        )
        fe2o3_consumed_mol += _transition_side_species_mol(
            sim, transition.debits, "Fe2O3"
        )
    m_fe_kg_per_mol = ATOMIC_WEIGHTS_G_PER_MOL["Fe"] / 1000.0
    _assert_shuttle_matches_na_limited_ledger(
        shuttle_produced_kg,
        na_debit_mol,
        fe2o3_consumed_mol,
        m_fe_kg_per_mol,
    )
    _assert_shuttle_metal_stays_visible(
        shuttle_produced_kg,
        na_debit_mol,
        m_fe_kg_per_mol,
    )
    _assert_shuttle_fe_retains_produced(shuttle_fe, shuttle_produced_kg)
    assert max(s.temperature_C for s in shuttle_snapshots) < 1200.0
    assert _max_mass_balance_pct(sim) < MASS_BALANCE_MAX_PCT
    assert _cumulative_transition_imbalance_kg(sim) < 1e-6


# Deleted 2026-07-24 (CI-audit finding 2): a strict-xfail test
# (`test_c2a_staged_thermal_fe_ceiling_pending_liquid_fraction_gate`)
# asserted that thermal Fe plateaus at an ~86% ceiling the Na/K shuttle
# then breaks — a premise the OLD forward-Euler evaporation integrator
# produced, retired with it. As an ungrouped test it independently
# rebuilt the ~1700 s `staged_ceiling_case` module fixture on a second
# xdist worker while never enforcing anything (expected-fail). If a
# liquid-fraction-gated freezing-floor residual lands (the re-enabling
# condition its reason named), write a NEW acceptance against that
# physics rather than resurrecting the old ceiling; do not retune.


def test_c2a_staged_is_deterministic_and_keeps_sio_stage_capture():
    first = _run_staged()
    second = _run_staged()
    continuous = _run_continuous()

    assert _staged_metrics(first) == _staged_metrics(second)

    staged_products = first.product_ledger()
    continuous_products = continuous.product_ledger()
    staged_sio_stage = first.train.stages[3].collected_kg
    continuous_sio_stage = continuous.train.stages[3].collected_kg
    from tests.studio_pin_support import staged_pin_values

    pins = staged_pin_values(first)
    staged_silica = pins["staged_silica_kg"]
    continuous_silica = continuous_sio_stage.get(
        "Si", 0.0
    ) + continuous_sio_stage.get("SiO2", 0.0)

    # 2026-06-28 alpha-series source model: the staged-vs-continuous Fe ordering
    # flipped, but NOT because of evaporation transport (an earlier draft of this
    # comment wrongly attributed it to "Fe source flux continuum/melt-resistance
    # limited"). Both modes' Fe product is dominated by the Na/K metallothermic
    # shuttle (FeO -> Fe-0 in the sub-1200 C window), not Fe vapor. Probe (2026-06-29):
    # continuous peaks at ~850 C -- below the Fe-evaporation window -- with zero
    # Fe-evap and 100% shuttle Fe (metal_phase 14.69 kg); staged ramps to 1750 C
    # and is ~99% shuttle (11.91 kg) + ~0.12 kg evap. Continuous dwells longer in
    # the shuttle-reduction window than staged's scheduled ramp, so it reduces more
    # FeO -> more Fe product at this dwell. This is a shuttle-dwell effect, not the
    # alpha-series evaporation change.
    assert continuous_products.get("Fe", 0.0) > 0.0
    assert continuous_products.get("Fe", 0.0) > staged_products.get("Fe", 0.0)
    # CF-3 constant gamma*X activity removes the old mode-equality pin: lower
    # alkali vapor makes the staged/continuous thermal histories visible again.
    # 2026-07-11 ordering corrected: the staged>continuous flip committed with
    # the v0.5.9 epoch (6d72725) was a test-history defect — live physics
    # already produced continuous > staged at that commit. Mechanism: the
    # continuous path dwells longer in the low-T shuttle/condensed-rail window
    # (same dwell effect as Fe above), and the E-08 two-rail contract removed
    # the gas-row P_sat double-count that had inflated staged high-T Na
    # (gas-standard rows use activity_root * p_standard). Attribution:
    # docs-private/reviews/2026-07-11-wave08/runtime-golden-attribution.md
    # The repaired 510 -> 860 C continuous trajectory no longer dwells in the
    # staged high-temperature Na recovery window.
    assert staged_products.get("Na", 0.0) > continuous_products.get("Na", 0.0) > 0.0
    # 2026-07-21 B1 wall-gate fix: "Stage 3 remains Fe-only / Si goes to the
    # wall" was the unguarded hot-wall backstop artifact. With hot walls
    # honest (zero deposit above T_cond), the staged probe's Si-bearing
    # material reaches the DESIGNATED Stage 3 trap as disproportionation
    # products; the continuous probe still never reaches the hot capture
    # window. Values pinned from the executable under the quiesced gate.
    # The 2026-08-02 pins persisted through an f7bcbf79c..b24e17095
    # transport excursion (fabricated 100 Pa -> refusal -> flagged
    # extrapolation; net +0.0097%), then 82599cf81 (-0.17%), 03616bb20
    # (-0.98%), and b99fc004f (-32%). D066's package change is separate:
    # silica 0.06935019686949548 -> 0.06889793680807693 and product SiO
    # 0.0077315513914454756 -> 0.007681113790282872 (-0.652%). The current
    # pins match the Studio report emitted from this same _run_staged helper.
    assert staged_silica == pytest.approx(0.006596004558853442, rel=1e-9)
    assert continuous_silica == pytest.approx(0.0, abs=1.0e-15)
    assert set(staged_sio_stage) == {"Si", "SiO2", "Fe"}
    assert staged_sio_stage["Fe"] > 0.0
    assert staged_sio_stage["Si"] + staged_sio_stage["SiO2"] == pytest.approx(
        staged_silica, rel=1e-12
    )
    assert continuous_sio_stage == {}
    assert pins["staged_product_sio_kg"] == pytest.approx(0.0)


def test_c2a_staged_ferric_divergence_remains_diagnostic():
    sim = _run_staged()

    divergence = sim.melt.oxygen_reservoir.ferric_divergence
    respeciation = sim._last_fe_redox_respeciation_diagnostic

    assert divergence["status"] in {"ok", "warning"}
    assert divergence["implied_ferric_fraction"] >= 0.0
    assert divergence["ledger_ferric_fraction"] >= 0.0
    # The run ends frozen at 1150 C with the oxygen value of the last liquid
    # hour, so Kress implies more ferric iron than the solid ledger books.
    # That gap is allowed only with its named reason.
    assert divergence["delta_abs"] >= 0.0
    assert (
        divergence["delta_abs"] <= FERRIC_DIVERGENCE_WARNING_THRESHOLD
        or divergence.get("attribution") in {
            "managed_floor_unbacked",
            "sub_liquid_respeciation_deferred",
        }
    )
    assert divergence["warning"] is (
        divergence["delta_abs"] > FERRIC_DIVERGENCE_WARNING_THRESHOLD
    )
    assert respeciation["respeciation_status"] == "skipped_solid"
    assert respeciation["reason"] == "fe_redox_respeciation_not_liquid"

    liquid_hours = []
    for snapshot in sim.record.snapshots:
        attempts = list(
            (snapshot.redox_source_breakdown or {}).get(
                "fe_redox_respeciation_attempts", []
            ) or []
        )
        if not attempts:
            continue
        attempt = attempts[-1]
        if attempt.get("respeciation_status") == "skipped_solid":
            continue
        target_ferric = attempt.get("target_ferric_fraction")
        if target_ferric is None:
            continue
        composition = snapshot.composition_wt_pct
        feo_mol = float(composition.get("FeO", 0.0) or 0.0) / (
            resolve_species_formula("FeO", sim.species_formula_registry)
            .molar_mass_kg_per_mol() * 100.0
        )
        fe2o3_mol = float(composition.get("Fe2O3", 0.0) or 0.0) / (
            resolve_species_formula("Fe2O3", sim.species_formula_registry)
            .molar_mass_kg_per_mol() * 100.0
        )
        actual_ferric = 2.0 * fe2o3_mol / (feo_mol + 2.0 * fe2o3_mol)
        liquid_hours.append(snapshot.hour)
        expected = "partial" if attempt["available_o2_mol"] > 0 else "refused"
        assert attempt["respeciation_status"] == expected, (
            f"hour={snapshot.hour}, expected oxygen-limited Kress settlement; "
            f"respeciation={attempt!r}"
        )
        assert actual_ferric < target_ferric, (
            f"hour={snapshot.hour}, ledger ferric fraction {actual_ferric!r} "
            f"should remain below the Kress target {target_ferric!r} when the "
            f"available gas cannot meet its O2 demand; respeciation={attempt!r}"
        )
        # ``available_o2_mol`` is the committed overhead gas offered to this
        # same-hour Kress settlement; only that much O2 can fund the update.
        offered_o2_mol = attempt["available_o2_mol"]
        committed_o2_mol = attempt[
            "committed_overhead_o2_before_respeciation_mol"
        ]
        assert offered_o2_mol >= 0.0
        assert offered_o2_mol == pytest.approx(committed_o2_mol)
        assert attempt["applied_o2_mol"] == pytest.approx(
            offered_o2_mol,
        )
        assert attempt["unfunded_o2_mol"] > 0.0
        assert attempt["unfunded_o2_mol"] == pytest.approx(
            attempt["required_o2_mol"] - offered_o2_mol,
        )
        assert attempt["applied_delta_fe2o3_mol"] == pytest.approx(
            2.0 * attempt["applied_o2_mol"],
        )
        assert attempt.get("residual_attribution")

    assert liquid_hours, "staged C2A run must include liquid respeciation rows"
    assert _max_mass_balance_pct(sim) <= MASS_BALANCE_MAX_PCT


def test_c2a_staged_first_na_dose_reduces_ferric_iron():
    sim = _run_staged()

    # Evaporation sends O2 overhead. Only uptake can fund the reaction
    # 2 FeO + 1/2 O2 -> Fe2O3 during settlement. Lunar mare
    # iron is reported as FeO, so cleaned-melt Fe2O3 at the last
    # C2A_STAGED snapshot is that respeciation. `_run_staged` advances
    # across the C2A_STAGED -> C3_NA boundary. Snapshots are end-of-hour,
    # and the next hour's shuttle runs before that hour's respeciation, so
    # the last C2A_STAGED snapshot is the last checkpoint before the first
    # C3_NA inject.
    #
    # Stoichiometry on the posted c3_na_shuttle_reduction lots. The ferric
    # leg 2 Na + Fe2O3 -> Na2O + 2 FeO runs before leftover Na reduces FeO
    # (2 Na + FeO -> Na2O + Fe). The ledger nets those legs, so the +2 FeO
    # is recovered as (FeO credit - FeO debit) + Fe metal credit
    # = 2 * Fe2O3 debit. Na2O credit is 1 per Fe2O3 plus any FeO, Cr, or Ti
    # reduction, so Na2O mol >= Fe2O3 mol consumed.
    #
    # Units are mol, read from the lots. The comparison slack is this run's
    # mass-closure bound (<= 5e-12 % of mass in), converted with the ledger
    # molar mass, not a loose epsilon.
    #
    # Green consumed 6.12 mol Fe2O3 in dose one and none in later doses.
    # Use the actual ferric debit here because overhead uptake limits it.
    c2a_indexes = [
        index
        for index, snapshot in enumerate(sim.record.snapshots)
        if snapshot.campaign == CampaignPhase.C2A_STAGED
    ]
    assert c2a_indexes
    pre_inject_index = c2a_indexes[-1]
    assert pre_inject_index + 1 < len(sim.record.snapshots)
    assert (
        sim.record.snapshots[pre_inject_index + 1].campaign
        == CampaignPhase.C3_NA
    )
    pre_inject = sim.record.snapshots[pre_inject_index]
    assert pre_inject.inventory.raw_components_kg.get("Fe2O3", 0.0) == 0.0
    assert pre_inject.inventory.melt_oxide_kg.get("Fe2O3", 0.0) > 0.0

    injects = [
        transition
        for transition in sim.atom_ledger.transitions
        if transition.name == "c3_na_shuttle_reduction"
    ]
    assert injects
    inject = injects[0]
    fe2o3_mol = _transition_side_species_mol(sim, inject.debits, "Fe2O3")
    na2o_mol = _transition_side_species_mol(sim, inject.credits, "Na2O")
    feo_credit_mol = _transition_side_species_mol(sim, inject.credits, "FeO")
    feo_debit_mol = _transition_side_species_mol(sim, inject.debits, "FeO")
    fe_credit_mol = _transition_side_species_mol(sim, inject.credits, "Fe")
    assert fe2o3_mol > 0.0
    na2o_tol_mol = _mass_closure_mol_tolerance(sim, "Na2O")
    feo_tol_mol = _mass_closure_mol_tolerance(sim, "FeO")
    assert na2o_mol + na2o_tol_mol >= fe2o3_mol
    ferrous_before_reduction_mol = (
        (feo_credit_mol - feo_debit_mol) + fe_credit_mol
    )
    assert abs(ferrous_before_reduction_mol - 2.0 * fe2o3_mol) <= feo_tol_mol

    divergence = sim.melt.oxygen_reservoir.ferric_divergence
    assert (
        divergence["delta_abs"] <= FERRIC_DIVERGENCE_WARNING_THRESHOLD
        or divergence.get("attribution") in {
            "managed_floor_unbacked",
            "sub_liquid_respeciation_deferred",
        }
    )
    assert _max_mass_balance_pct(sim) < MASS_BALANCE_MAX_PCT


def test_c2a_staged_pipework_flags_upstream_cold_spots():
    sim = _run_staged()
    cold_spot_history = list(
        getattr(sim.condensation_model, "cold_spot_history", []) or []
    )
    warnings = [
        warning
        for diagnostic in cold_spot_history
        for warning in diagnostic.get("warnings", [])
    ]
    segment_wall_sio_kg = sum(
        sum(
            sim.atom_ledger.kg_by_account(account).get(species, 0.0)
            for species in ("SiO", "Si", "SiO2", "FeSi")
        )
        for account in PIPE_SEGMENT_WALL_DEPOSIT_ACCOUNTS
    )

    # d-402 evaluates pO2-free wall bounds for reactive vapours, so cold
    # upstream surfaces are reported instead of being hidden by a refusal.
    assert warnings
    assert any("CrO sees 1800.0 C before stage 2" in warning for warning in warnings)
    # The upstream cold-spot reports do not change the routed wall product.
    # The 2026-06-29 reactive SiO wall-product fix keeps its magnitude nonzero.
    # 2026-06-30 cold-wall SiO uses the grounded Pound 1972 unity condensation
    # gate below the Wetzel/Gail evaporation-Arrhenius validity floor.
    # 2026-07-01 C4b stores the wall deposit as Si/SiO2/FeSi products, not SiO.
    assert segment_wall_sio_kg == pytest.approx(
        STAGED_REACTIVE_SIO_WALL_DEPOSIT_KG,
        abs=1e-15,
    )
    assert _max_mass_balance_pct(sim) < MASS_BALANCE_MAX_PCT
