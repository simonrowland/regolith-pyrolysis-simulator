import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from engines.builtin.vapor_pressure import (
    VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG,
    VaporPressureRangeError,
    vapor_pressure_source_equation_range_K,
    vapor_pressure_valid_range_K,
    wall_condensation_antoine_coefficients,
)
from simulator import condensation as condensation_module
from simulator.condensation_routing import (
    K_TRAP_STAGE_KEY,
    NA_COLLECTOR_STAGE_KEY,
)
from simulator.condensation import CondensationModel, KnudsenRegimeRefusal
from simulator.overhead import OverheadGasModel
from simulator.runner import (
    SIO_ALPHA_PROVENANCE,
    _apply_sio_wall_sweep_controls,
    _stage_silica_fume_kg,
    _sio_wall_terminal_mol,
    build_sio_yield_report,
)
from simulator.state import (
    CampaignPhase,
    CondensationStage,
    CondensationTrain,
    EvaporationFlux,
    MOLAR_MASS,
    MeltState,
)
from tests.chemistry.test_condensation_green_pins import (
    deterministic_gate_payload,
)
from tests.condensation_test_support import (
    assert_pfree_wall_prediction,
    assert_synthetic_sio_route_authority,
)


pytestmark = pytest.mark.usefixtures("production_configured_condensation_route")


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "sio_yield"

GOLDENS = (
    ("lunar_mare_low_ti", "lunar_mare_low_ti_c2a.json"),
    ("mars_basalt", "mars_basalt_c2a.json"),
)


def test_sio_alpha_provenance_receipt_and_fixtures_refuse_evaporation_label():
    assert "UNCERTIFIED solid-SiO particle-growth proxy" in SIO_ALPHA_PROVENANCE
    assert "not silicate-melt evaporation evidence" in SIO_ALPHA_PROVENANCE
    for _, golden_name in GOLDENS:
        golden = json.loads((FIXTURE_DIR / golden_name).read_text())
        assert golden["alpha_provenance"] == SIO_ALPHA_PROVENANCE


def test_sio_yield_reports_both_stage_four_silica_collectors():
    sim = SimpleNamespace(
        train=SimpleNamespace(
            stages=[
                SimpleNamespace(
                    stage_number=2,
                    sub_order=0,
                    stage_key="stage_2_cr_oxide_harvest",
                    collected_kg={"SiO2": 0.75},
                ),
                SimpleNamespace(
                    stage_number=4,
                    sub_order=0,
                    stage_key=NA_COLLECTOR_STAGE_KEY,
                    collected_kg={"SiO2": 1.25},
                ),
                SimpleNamespace(
                    stage_number=4,
                    sub_order=1,
                    stage_key=K_TRAP_STAGE_KEY,
                    collected_kg={"SiO2": 2.5},
                ),
            ]
        )
    )

    placement = _stage_silica_fume_kg(sim)

    assert placement["stage_4_alkali_mg_carryover"] == 1.25
    assert placement["stage_4b_k_trap_carryover"] == 2.5
    assert placement["unreported_stage_silica_capture"] == 0.75


def test_sio_wall_sweep_keeps_bulk_gas_temperature_distinct_from_liner():
    configured = {}

    class CondensationRecorder:
        pipe_segments = (SimpleNamespace(name="hot_duct"),)

        def configure_operating_conditions(self, **kwargs):
            configured.update(kwargs)

    condensation_model = CondensationRecorder()
    sim = SimpleNamespace(
        campaign_mgr=SimpleNamespace(overrides={}),
        melt=SimpleNamespace(temperature_C=1450.0),
        overhead_model=SimpleNamespace(
            pipe_diameter_m=0.12,
            stage_area_m2_by_stage=lambda: {1: 2.0},
            stage_hydraulic_diameter_m={1: 0.02},
            stage_area_geometry_provenance_notice=lambda: {"status": "test"},
        ),
        condensation_model=condensation_model,
        _condensation_model=condensation_model,
        _configure_overhead_headspace=lambda _campaign: None,
    )

    _apply_sio_wall_sweep_controls(sim, liner_temperature_c=900.0)

    assert configured["gas_temperature_C"] == pytest.approx(1450.0)
    assert configured["wall_temperature_C"] == pytest.approx(900.0)
    assert configured["pipe_segment_temperatures_C"] == {"hot_duct": 900.0}


def test_sio_wall_sweep_refuses_negative_pO2_before_floor() -> None:
    """SC-170 E: a negative pO2 must refuse, not floor to 0.0 mbar.

    max(0.0, -1.0) is 0.0, which was written to melt.pO2_mbar and the
    C2A override and switched atmosphere to CONTROLLED_O2. The web path
    already refuses pO2 < 0; this CLI/runner path must agree. A valid
    pO2 under the live total applies and does not raise that total.
    """
    from simulator.state import Atmosphere

    sim = SimpleNamespace(
        campaign_mgr=SimpleNamespace(overrides={}),
        melt=SimpleNamespace(
            temperature_C=1450.0,
            pO2_mbar=1.0,
            p_total_mbar=10.0,
            atmosphere="PN2_SWEEP",
        ),
        overhead=SimpleNamespace(composition={}),
        _condensation_model=None,
        _configure_overhead_headspace=lambda _campaign: None,
        _current_melt_redox_fO2_log=lambda: -8.0,
        _refresh_oxygen_reservoir_without_exchange=lambda **_kwargs: None,
    )
    with pytest.raises(ValueError) as exc_info:
        _apply_sio_wall_sweep_controls(sim, pO2_mbar=-1.0)
    assert exc_info.value.reason_code == "runtime_campaign_pO2_mbar_negative"
    assert sim.melt.pO2_mbar == pytest.approx(1.0)
    assert sim.melt.p_total_mbar == pytest.approx(10.0)
    assert sim.melt.atmosphere == "PN2_SWEEP"
    assert "pO2_mbar" not in sim.campaign_mgr.overrides.get("C2A", {})

    _apply_sio_wall_sweep_controls(sim, pO2_mbar=1.0)
    assert sim.melt.pO2_mbar == pytest.approx(1.0)
    assert sim.melt.p_total_mbar == pytest.approx(10.0)
    assert sim.melt.atmosphere is Atmosphere.CONTROLLED_O2


def test_sio_wall_sweep_refuses_nonfinite_po2_and_po2_above_total() -> None:
    """NaN passes `value < 0`. pO2 above the live total used to raise it.

    Both are refusals from the runtime pressure owner. A pO2 equal to
    the total still applies and does not change p_total.
    """
    from simulator.state import Atmosphere

    sim = SimpleNamespace(
        campaign_mgr=SimpleNamespace(overrides={}),
        melt=SimpleNamespace(
            temperature_C=1450.0,
            pO2_mbar=0.2,
            p_total_mbar=0.2,
            atmosphere="PN2_SWEEP",
        ),
        overhead=SimpleNamespace(composition={}),
        _condensation_model=None,
        _configure_overhead_headspace=lambda _campaign: None,
        _current_melt_redox_fO2_log=lambda: -8.0,
        _refresh_oxygen_reservoir_without_exchange=lambda **_kwargs: None,
    )

    for value in (float("nan"), float("inf")):
        with pytest.raises(ValueError) as exc_info:
            _apply_sio_wall_sweep_controls(sim, pO2_mbar=value)
        assert exc_info.value.reason_code == "runtime_campaign_pO2_mbar_nonfinite"
        assert sim.melt.pO2_mbar == pytest.approx(0.2)
        assert sim.melt.p_total_mbar == pytest.approx(0.2)
        assert sim.melt.atmosphere == "PN2_SWEEP"
        assert "pO2_mbar" not in sim.campaign_mgr.overrides.get("C2A", {})

    with pytest.raises(ValueError) as exc_info:
        _apply_sio_wall_sweep_controls(sim, pO2_mbar=1.0)
    assert exc_info.value.reason_code == (
        "runtime_campaign_pO2_mbar_exceeds_total"
    )
    assert sim.melt.pO2_mbar == pytest.approx(0.2)
    assert sim.melt.p_total_mbar == pytest.approx(0.2)
    assert "pO2_mbar" not in sim.campaign_mgr.overrides.get("C2A", {})

    _apply_sio_wall_sweep_controls(sim, pO2_mbar=0.2)
    assert sim.melt.pO2_mbar == pytest.approx(0.2)
    assert sim.melt.p_total_mbar == pytest.approx(0.2)
    assert sim.melt.atmosphere is Atmosphere.CONTROLLED_O2
    assert sim.campaign_mgr.overrides["C2A"]["pO2_mbar"] == pytest.approx(0.2)


# Post 2026-05-20 Antoine P_sat refit: builtin SiO fallback fitted to VapoRock,
# so evolved SiO dropped ~4700x to the activity-corrected magnitude.
# Was {lunar: 3.7303230676, mars: 3.82533227031} pre-refit.
# Post-0.5.0 (2026-05-27) MnO NIST-JANAF refit + autoreview-r8 vapor-pressure
# raise-on-unavailable: lunar shifted 0.00078662141565 -> 0.000786620599287
# (PPM-scale FP roundoff drift from the Mn entry change altering
# _internal_analytical_equilibrium iteration order); mars unchanged.
# Post-0.5.1 Phase A2 (2026-05-27) Mn high-T linear refit (Mn(l) basis):
# tiny FP roundoff again, lunar 0.000786620599287 -> 0.000786620612837;
# mars unchanged. Mn doesn't itself evaporate in this recipe band; the
# drift is purely from the Mn entry's effect on _internal_analytical_equilibrium
# dict-iteration order rounding.
# 0.5.3 Phase A1 (2026-05-28): finite-headspace default-on flip exposes
# backpressure-floor physics; previously the synthetic no-headspace pO2
# floor (gas.composition['O2'] = max(..., melt.pO2_mbar)) masked the
# holdup feedback. Under PN2_SWEEP (C2A_continuous) the legacy path
# wrote a non-zero O2 composition entry derived from the
# total_evap_kg_hr / conductance pipe-pressure model; under
# finite-headspace ON, _commanded_pO2_bar reads the real overhead-gas
# O2 inventory (≈ vacuum floor 1e-9 bar in PN2_SWEEP, since C2A has
# pO2_mbar=0 and the SiO2 disproportionation O2 leaves via the
# overhead bleed). Lower effective pO2 → less SiO suppression via the
# 1/sqrt(pO2) Ellingham factor → ~2.5x more SiO evolves. Direction
# is physics-honest: PN2_SWEEP recipes ARE supposed to give vacuum-like
# SiO release; the prior legacy path silently held a synthetic O2
# floor that came from numerical artifacts of the conductance ratio,
# not from a real overhead inventory. Lunar
# 0.000786620612837 → 0.00193652062882 (~+146% relative); mars
# 0.000850874178948 → 0.00209489954469 (~+146% relative).
# 2026-06-03 extraction pO2 de-dup: VAPOR_PRESSURE owns commanded pO2 once;
# EVAPORATION_FLUX no longer reapplies an oxygen factor.  Vacuum-side C2A
# SiO yield rises by +0.0056% relative, a deliberate physics consequence.
# 2026-06-14 dense VapoRock pseudo-Antoine refit: fallback SiO residual is
# now honest against the 217-sample dense IW grid.  The new curve increases
# vacuum-side C2A SiO vs the stale fallback, while preserving mass closure.
# 2026-06-15 pure-component vapor correction: builtin metal reference pressure
# now selects grounded `pure_component_antoine` sidecars where available instead
# of legacy/pseudo `antoine` rows.  The SiO yield drop is driven by GLOBAL
# sidecar-first selection, dominated by grounded Na/K sidecars raising alkali
# vapor pressure (K_Pmax ~0.034 -> ~11089 Pa).  That raises finite-headspace pO2
# (~8.3e-5 -> ~2.1e-4 bar) and suppresses SiO via the 1/sqrt(pO2) law in
# `engines/builtin/vapor_pressure.py`.  It is not caused by the Si sidecar alone.
# Lunar 0.00118604428466 -> 0.000508314373589; mars 0.00202232236423 ->
# 0.000486760127234.  This is a deliberate physics move, not a retune; mass
# closure remains covered by `tests/test_mass_balance.py`.
# 2026-06-15 Mn/Ti Alcock/CRC grounding nudges the coupled fallback state:
# lunar 0.000508314373589 -> 0.000508314489862; mars unchanged in this gate.
# 2026-06-15 Mn/Ti Alcock source-equation refit removes sparse-anchor drift:
# lunar 0.000508314489862 -> 0.000508314500607; mars unchanged in this gate.
# 2026-06-15 Mn/Mg vapor upgrade: Mn liquid is rebased to NIST-JANAF/Chase
# and Mg is rebased from a CC estimate to the CRC/Stull source-table fit.
# Lunar SiO moves 0.000508314500607 -> 0.0005083144891 and Mars moves
# 0.000486760127234 -> 0.000486760127354. The visible golden movement is
# mostly Mg wall-deposit/fouling text; SiO movement is FP-scale.
# 2026-06-19 SSO-R R2.1b wires Kress91 Fe-redox into live a_FeO. The SiO
# fixture shift is coupled-flow scale: lunar 0.0005083144891 ->
# 0.000508314464643; Mars 0.000486760127354 -> 0.000486760105302.
# 2026-06-20 fw-vapor refix: VapoRock is diagnostic-only; the default
# C2A vapor-pressure dispatch now uses builtin-authoritative pressures.
# The NIST pure-component ranges remain the authoritative diagnostics; no
# legacy Ca row-level retuning is accepted without a named source.
# 2026-06-28 alpha-series source model removes the final source-side stir
# multiplier and adds gas/melt resistances, so less SiO reaches the downstream
# deposition chain. This is a source-rate move, not a deposition retune:
# lunar 0.000508314464643 -> 8.92476013101e-06; Mars
# 0.000486760105302 -> 6.94408791991e-06.
# 2026-06-29 SiO alpha_s(T) grounds Wetzel/Gail 2013 Arrhenius instead of the
# fixed 0.04 pin. Source alpha at the C2A SiO release T is 0.0320984652281.
# 2026-06-30 cold-wall condensation now uses the Pound 1972 unity gate below
# the evaporation-Arrhenius validity floor; evolved SiO is unchanged here, but
# more of it deposits in the cold wall/stage train instead of terminal offgas.
# 2026-07-01 pre-0.6 SiO vapor rebaseline (V25): the oxide-Antoine valid range
# is extended past 2200 K (previously the SiO row silently vanished above the
# range, zeroing SiO vapor in the hotter part of the C2A band); SiO that was
# wrongly zeroed now evolves. Lunar stays within the old valid band (FP-identical
# to <1e-12); mars 7.06398603045e-06 -> 7.06523011228e-06 (+0.018%). Direction
# is physics-honest (SiO no longer wrongly zeroed), not a retune; mass closure
# remains covered by tests/test_mass_balance.py.
# 2026-07-02 SSO-R ch2c evaporative metal/O-loss coupling: the melt
# self-oxidizes as volatiles bake out. Mars (higher alkali/volatile load)
# suppresses SiO -20% (7.06523011228e-06 -> 5.67671326661e-06); lunar
# C2A_continuous is FP-IDENTICAL (the cooler continuous dwell never enters
# the coupling regime — consistent with the staged-vs-continuous dwell
# physics). Correction-class; not a retune.
# 2026-07-02 SSO-R re-speciation (#82): ledger Fe2O3 now forms from
# retained metal-evaporation O, changing the melt composition/fO2 path;
# mars SiO partially recovers (5.6767e-06 -> 6.2597e-06, +10%) because
# some retained O now oxidizes Fe instead of staying as free couple
# drive. Lunar continuous remains FP-identical (below coupling regime).
# 2026-07-03 LIVE-PO2-SWEEP (#94): PN2 sweep transport pO2 computed before
# vapor dispatch (sweep-balance semantics) instead of pre-bleed holdup
# ledger O2; mars rises 6.2597e-06 -> 7.8135e-06 (+25%, the suppression
# the ordering bug imposed). Lunar continuous again FP-identical (its
# dwell never builds the holdup O2 that triggered the bug) — internal
# control. Correction-class.
# 2026-07-06 CF-3 landing: corrected single-cation alkali activity (linear in
# gamma) lowers alkali vapor backpressure, shifting the coupled finite-
# headspace pO2 path and hence SiO evolution. Values recomputed controller-
# side from the fresh CLI runs in the CF-3 regen batch; magnitudes match the
# completion-pass enumeration (lunar -4.4%, mars +248% -- Mars has the
# stronger coupled response per the CF-3 findings).
# 2026-07-07 t-140 K-gamma regen: gamma_KO0.5 2.2e-4 -> 3.5e-5 (DeMaria/Sossi).
# K-only coefficient change; SiO moves through the same coupled finite-
# headspace pO2 path documented above (lunar -0.006%, mars -74% -- Mars
# again the stronger coupled response). Recomputed controller-side from
# fresh CLI runs in the t-135/t-140/b-026 epoch regen.
# 2026-07-07 t-141 K standard-term regen: K vapor reference moves from the
# VapoRock pseudo-refit to the Lamoreaux-Hildenbrand 1984 liquid-KO0.5
# standard-reaction term (doi 10.1063/1.555706); K evolution drops ~5x, and
# SiO shifts ppm-scale through the same coupled finite-headspace pO2 path
# (lunar -0.0012%, mars -0.0048%). Recomputed controller-side from fresh
# CLI runs in the t-141 epoch regen; deltas match the worker enumeration
# (docs-private/research/2026-07-07-t141-kmox/golden-deltas.json).
# 2026-07-12 accounting-closure rebaseline: e73fde5 replaces the old capture
# pseudo-efficiency with the dimensionally closed per-segment wall budget
# J * A * M * 3600, capped by available supply. The Mars baseline also carries
# the 9de6ffb foulant sigmoid-width fold: the review counterfactual moves Mars
# from 8.76896703816e-06 to 8.77043404354e-06 while lunar stays unchanged.
# Fresh CLI runs on combined main move wall capture, downstream routing, and the
# coupled evolved-SiO baseline. Attribution:
# docs-private/reviews/2026-07-11-wave08/runtime-golden-attribution.md.
# 2026-07-12 wave-10 wall-flux closeout + wave-11 audit-contract request-shape
# fix: area-integrated wall flux is restored after the process-condensation fold,
# and fO2-independent diagnostics no longer receive fO2-shaped requests. The
# lunar continuous fixture now follows the corrected wall-flux/request path;
# Mars evolved SiO is unchanged, but routing bins are regenerated below.
# 2026-07-14 t-194 Cr grounding: Cr now uses its cited alpha=0.9 row instead of
# prototype unity. Mn and CrO2 remain ungrounded, so these CLI goldens retain
# the explicit alpha=1.0 fallback for those species. Executable regeneration
# moves the coupled evolved-SiO and routing pins through the grounded Cr path.
# 2026-07-17 t-159/t-160/t-260 composition: executable CLI regeneration after
# the transport and capture corrections moved both coupled SiO baselines.
# 2026-07-21 B1 vapor-package regen (quiesced gate): the JANAF-refit P_sat /
# suppression-fit corrections shift both coupled evolved-SiO baselines down
# ~5.8x (declared class — red-partition + zero-red-survey attribution); values
# below are fresh double-run byte-stable CLI executions on compose-0.6.3.
# 2026-07-24 re-pin (SC-92 churn-era correction, f1fb933): the 07-21 values
# above were captured through the recursive-spawn CLI context, where every
# MAGEMin call died and the freeze-gate curve silently fell back to the
# kernel liquidus source. With the __main__ guard landed the CLI gets
# honest MAGEMin answers for the first time; the SiO family moves
# +1.7e-6 (lunar) / +1.5e-5 (mars) relative. Fresh double-run
# byte-stable CLI executions on compose-0.6.3 @ cd88e34.
# 2026-08-01 REPIN round 4 (SC-109): causal commit 228927d closed the C2A
# soft-endpoint fail-open (affirmative flux arming with typed refusal).
# Pre-fix the soft endpoint could complete campaigns BEFORE flux ever
# armed; post-fix campaigns run their full extraction window and evolve
# ~8x more SiO (lunar 1.318e-6 -> 1.032e-5, ~7.83x). Authority:
# ~/Repos/rps-adjudicate/m2-bisect.md — drift at 228927d, bit-identical
# across the whole VR range. Old pins encoded the premature-completion bug.
# Regenerated at tip d13f597 from the executable sio_yield CLI.
# regenerated 2026-08-02 under REPAIRED MAGEMin config per the train13
# adjudication; prior values were generated against the broken-liquidus job
# tree (lunar 1.03186545664e-05 / mars 1.03950472208e-05).
# docs-private/research/2026-08-02-train13-adjudication.md
# Rebaselined 2026-08-28 after 090d0481/a34318c made the live SiO2(g)
# draw debit the same SiO2 pool used by the SiO-yield chain.
# 2026-09-22 Chapman-Enskog prefactor (bar-form 0.00266 was evaluated at
# P in atm, D_AB 1.216% high). Headline SiO masses scale by the
# measured fix/HEAD ratio, about -1.103% on evolved kg:
# lunar 1.05260475258e-05 -> 1.04099243606e-05,
# mars 1.0653327814e-05 -> 1.05357832376e-05.
# 2026-09-26 b-573 projected-bulk freeze gate (melt fraction now continuous):
# studio-3 regen, VapoRock 0001+0002; lunar -1.6e-7 rel, mars +2.35e-5 rel:
# lunar 1.04099243606e-05 -> 1.0409922677e-05,
# mars 1.05357832376e-05 -> 1.05360311732e-05.
# 2026-10-13 b-850 round 2: the four Na/K dimer rows now use parent-oxide
# activity, lowering their pressures by the erroneous single-cation factor.
# The resulting melt-activity and SiO route change moves these CLI totals:
# lunar 1.0409922677e-05 -> 1.04099076417e-05,
# mars 1.05360311732e-05 -> 1.05354760695e-05.
# b-1338 declared move. Premise: C2A_continuous is PN2_SWEEP, so the
# committed source is the carrier balance, q = K*P_eq*S/(S+K*P), which is
# q = K*C*(P_eq-p_sink)/(K+C) with C = S/P and p_sink = 0. Cover P = 1000 Pa,
# declared carrier B = 0.01 mol/s, area 0.2 m^2, pipe 0.12 m by 1 m.
# Algebra at the cover, S = B (vapor omitted, the most transport-limited
# case): SiO alpha = 0.52*exp(-3685/T). At the 1050 C alpha stamp,
# r_interface = 39011, r_gas = 323040 m^2 Pa s/kg, K = 1.25308e-5 mol/(s Pa),
# C = B/P = 1e-5, K/C = 1.253, C/(K+C) = 0.4438. At 1600 C, K = 1.63404e-5,
# K/C = 1.634, C/(K+C) = 0.3796. The duct Poiseuille C is about 0.006,
# so K/C_duct is about 0.003: the pipe does not limit, and K is not >> C.
# Unit check: K and C are mol/(s Pa); their ratio is dimensionless; q is
# mol/s and q*M*3600 is kg/h. Limiting case: K>>C would give q = C*P_eq,
# about B*P_eq/P; this step is the series combination, near 0.4 of the
# film rate. Obtained/golden is 0.4919 lunar and 0.3673 mars. Same K and C
# for both feedstocks. Mars matches the 1600 C factor; lunar sits above it.
# The extra Mars drop is SiO's pO2 exponent -1/2 on a larger alkali
# coproduct. That pO2 pair was not evaluated here. sio_yield_pct is
# evolved_kg/1000*100, the same .12g digits shifted. Partition masses
# were not in the studio log and are not rewritten here.
from tests.studio_pin_support import sio_evolved_baseline

BASELINE_SIO_EVOLVED_KG = {
    feedstock: sio_evolved_baseline(feedstock)
    for feedstock in ("lunar_mare_low_ti", "mars_basalt")
}


def test_sio_evolved_pins_agree_across_every_place_they_are_stored():
    """Both live aliases must equal the canonical fixture scalar.

    The shared Studio emitter produces the live quantity; the committed SiO
    fixture owns its expected value. Keep this guard to catch a consumer
    acquiring a separate baseline again. LAPTOP_BASELINES in the emitter
    remain deliberately historical snapshots.
    """
    fixture_dir = Path(__file__).resolve().parent / "fixtures" / "sio_yield"

    mismatches = []
    for feedstock, pinned in sorted(BASELINE_SIO_EVOLVED_KG.items()):
        fixture_path = fixture_dir / f"{feedstock}_c2a.json"
        assert fixture_path.exists(), f"missing CLI golden {fixture_path}"
        fixture_value = json.loads(fixture_path.read_text(encoding="utf-8"))[
            "sio_evolved_kg"
        ]
        if fixture_value != pinned:
            mismatches.append(
                f"{feedstock}: BASELINE_SIO_EVOLVED_KG={pinned!r} but "
                f"{fixture_path.name} sio_evolved_kg={fixture_value!r}"
            )

    # The chemistry-side constant covers lunar only, and is documented there as
    # lunar_mare_low_ti / C2A / 24 h -- the same quantity this file pins.
    # Imported lazily so a collection error in that module cannot mask this one.
    from tests.chemistry.test_sio_chain_coherence import PHASE3BIS_SIO_EVOLVED_KG

    lunar = BASELINE_SIO_EVOLVED_KG["lunar_mare_low_ti"]
    if PHASE3BIS_SIO_EVOLVED_KG != lunar:
        mismatches.append(
            f"lunar_mare_low_ti: BASELINE_SIO_EVOLVED_KG={lunar!r} but "
            f"test_sio_chain_coherence.PHASE3BIS_SIO_EVOLVED_KG="
            f"{PHASE3BIS_SIO_EVOLVED_KG!r}"
        )

    assert not mismatches, (
        "sio_evolved_kg is pinned in several places and they have DIVERGED, so "
        "the tree now asserts two different values for one quantity. This is "
        "what a partial regen looks like; restore the shared fixture authority.\n  "
        + "\n  ".join(mismatches)
    )

# Stage-3 purity admission bypasses rejected parcels; downstream Stage-4
# collector values below are pinned from the production CLI and Studio fixture.
# Repinned on studio-2 at a2299343eb (b271 regen tip) from the regenerated
# sio_yield fixtures. sio_evolved_kg is unchanged; the Stage-4 carryover rises
# 8.76551515134e-07 -> 8.77425273074e-07 kg (lunar, +0.10 %) and
# 8.90876677849e-07 -> 8.9850073745e-07 kg (Mars, +0.86 %) under the b265
# condenser physics (d-402 wall-saturation capture).
BASELINE_STAGE4_SIO2_KG = {
    # b-1338. q = K C/(K+C) P_eq(pO2). At 1365 C, K 3.029e-5 and C 1.001e-5
    # mol/s/Pa pass 0.248 of the old rate and the surface O2 takes 0.984 of
    # the pressure. Evolved 7.732e-06 -> 4.493e-06 kg, this stage
    # 8.77425273074e-07 -> 8.05207353982e-07 kg.
    "lunar_mare_low_ti": 8.05207353982e-07,
    # Mars alkalis release more O2: 2.806e-4 instead of 1e-4 Pa at 1365 C,
    # so P_eq falls to 0.597 on top of the outlet share 0.250. Evolved
    # 1.0486e-05 -> 3.416e-06 kg, this stage 8.9850073745e-07 ->
    # 8.20797253202e-07 kg.
    "mars_basalt": 8.20797253202e-07,
}

# Production Stage-3 product after the d-402 flagged pO2-free solid-state wall
# bound. Both feedstocks record zero Stage-3 SiO2 in this 24-hour recipe; the
# old 4.89580870473e-9 kg Mars capture came from the reactive Psat=0 backstop.
BASELINE_STAGE3_SIO2_KG = {
    "lunar_mare_low_ti": 0.0,
    "mars_basalt": 0.0,
}


def _notice_key(path: str) -> bool:
    """True when ``path`` addresses a published ``*_notice`` value."""

    leaf = path.rsplit(".", 1)[-1]
    leaf = leaf.split("[", 1)[0]
    return leaf.endswith("_notice") or leaf.endswith("_notices")


def _notice_mappings(value):
    """One legacy dict, or a list of dicts, as notice bodies.

    Empty and non-mapping values are not notices. The caller then reports
    a shape mismatch instead of hashing a dict.
    """

    if isinstance(value, dict) and value:
        return [value]
    if isinstance(value, list) and all(
        isinstance(item, dict) and item for item in value
    ):
        return value
    return None


def _assert_golden_close(actual, expected, path="root"):
    # Invariant: a golden comparison never TypeErrors on a notice's shape.
    # Typed publication stores a list. Older goldens store one dict. The
    # bodies are the value-identity check. A different body or a different
    # count fails at this path.
    if _notice_key(path) and type(actual) is not type(expected):
        actual_notices = _notice_mappings(actual)
        expected_notices = _notice_mappings(expected)
        if actual_notices is not None and expected_notices is not None:
            assert len(actual_notices) == len(expected_notices), path
            for index, (left, right) in enumerate(
                zip(actual_notices, expected_notices)
            ):
                _assert_golden_close(left, right, f"{path}[{index}]")
            return
    if isinstance(expected, dict):
        assert isinstance(actual, dict), path
        assert set(actual) == set(expected), path
        for key in expected:
            _assert_golden_close(actual[key], expected[key], f"{path}.{key}")
        return
    if isinstance(expected, list):
        assert isinstance(actual, list), path
        assert len(actual) == len(expected), path
        for index, expected_item in enumerate(expected):
            _assert_golden_close(
                actual[index], expected_item, f"{path}[{index}]")
        return
    if actual is None or expected is None:
        assert actual is None and expected is None, path
        return
    if isinstance(expected, (int, float)):
        tolerance = max(abs(float(expected)) * 0.01, 1.0e-12)
        assert abs(float(actual) - float(expected)) <= tolerance, path
        return
    parametric_prefix = "resinter_threshold_kg / "
    if (
        path.startswith("root.fouling_rate.")
        and isinstance(expected, str)
        and expected.startswith(parametric_prefix)
    ):
        assert isinstance(actual, str), path
        assert actual.startswith(parametric_prefix), path
        expected_load_kg = float(expected.removeprefix(parametric_prefix))
        actual_load_kg = float(actual.removeprefix(parametric_prefix))
        tolerance = max(abs(expected_load_kg) * 0.01, 1.0e-12)
        assert abs(actual_load_kg - expected_load_kg) <= tolerance, path
        return
    assert actual == expected, path


def test_golden_comparison_tolerates_only_parametric_fouling_denominator():
    expected = "resinter_threshold_kg / 7.29135304028e-06"
    actual = "resinter_threshold_kg / 7.29133970335e-06"

    _assert_golden_close(
        actual,
        expected,
        "root.fouling_rate.aggregate_campaigns_to_resinter",
    )
    with pytest.raises(AssertionError):
        _assert_golden_close(
            "resinter_threshold_kg / 6.0e-06",
            expected,
            "root.fouling_rate.aggregate_campaigns_to_resinter",
        )
    with pytest.raises(AssertionError):
        _assert_golden_close(
            actual,
            expected,
            "root.alpha_provenance",
        )


def test_golden_comparison_matches_null_only_with_null():
    _assert_golden_close(None, None)
    with pytest.raises(AssertionError):
        _assert_golden_close(None, 0.0)
    with pytest.raises(AssertionError):
        _assert_golden_close(0.0, None)


_CAO_EXTRAPOLATION_NOTICE = {
    "acquisition_flag": "evaporation_alpha_hkl_upper_bound_b136:Ca2",
    "authority_level": "extrapolated",
    "certified_band": {"temperature_K": [1757.0, 2273.15]},
    "reason": "oxide_vapor_pressure_out_of_validated_range",
    "temperature_K": 1638.15,
    "valid_range_K": [1757.0, 2273.15],
}


def _wrap_notice_dicts(value):
    """Typed publication shape: each lone notice dict becomes a one-element list."""

    if isinstance(value, dict):
        wrapped = {}
        for key, item in value.items():
            child = _wrap_notice_dicts(item)
            if (
                (key.endswith("_notice") or key.endswith("_notices"))
                and isinstance(child, dict)
            ):
                child = [child]
            wrapped[key] = child
        return wrapped
    if isinstance(value, list):
        return [_wrap_notice_dicts(item) for item in value]
    return value


def _notice_sites(value, path="root"):
    """Every ``*_notice`` node in a golden tree, as ``(path, value)``."""

    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if key.endswith("_notice") or key.endswith("_notices"):
                found.append((child, item))
            found.extend(_notice_sites(item, child))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_notice_sites(item, f"{path}[{index}]"))
    return found


@pytest.mark.parametrize("actual_is_list", [False, True])
def test_golden_comparison_accepts_one_notice_dict_or_list(actual_is_list):
    """The Ca2 yield failure: list-shaped actual, dict-shaped golden.

    Same body compares equal from either side. A changed reason, an extra
    notice, or a non-notice list still fails by assertion. ``set()`` on the
    list of dicts used to raise ``TypeError: unhashable type: 'dict'``.
    """

    body = dict(_CAO_EXTRAPOLATION_NOTICE)
    lone = body
    listed = [dict(body)]
    actual = listed if actual_is_list else lone
    expected = lone if actual_is_list else listed
    path = (
        "root.fouling_rate.sticking_alpha_authority."
        "vapour_carrier_authority_by_species.Ca2.extra.extrapolation_notice"
    )
    _assert_golden_close(actual, expected, path)
    changed = dict(body)
    changed["reason"] = "other_reason"
    with pytest.raises(AssertionError, match="extrapolation_notice"):
        _assert_golden_close([changed], body, path)
    with pytest.raises(AssertionError, match="extrapolation_notice"):
        _assert_golden_close([dict(body), dict(body)], body, path)
    with pytest.raises(AssertionError):
        _assert_golden_close(
            [{"unhashable": True}],
            {"keep": 1},
            "root.fouling_rate.payload",
        )


def _spoil_notice_body(node) -> bool:
    """Move one leaf past the 1% golden tolerance.

    Adding 10 K to 1638.15 stays inside ``max(abs*0.01, 1e-12)``. Scaling
    by 4 and adding 50 does not, for any finite number. Nested mappings
    and lists are walked so a notice whose numbers sit under ``certified_band``
    is not skipped.
    """

    if isinstance(node, dict):
        for key, item in node.items():
            if isinstance(item, bool):
                continue
            if isinstance(item, (int, float)):
                node[key] = float(item) * 4.0 + 50.0
                return True
        for item in node.values():
            if isinstance(item, (dict, list)) and _spoil_notice_body(item):
                return True
        return False
    if isinstance(node, list):
        for index, item in enumerate(node):
            if isinstance(item, bool):
                continue
            if isinstance(item, (int, float)):
                node[index] = float(item) * 4.0 + 50.0
                return True
            if isinstance(item, (dict, list)) and _spoil_notice_body(item):
                return True
    return False


def test_every_sio_golden_notice_survives_list_shape():
    """Each notice in the SiO goldens compares equal to its list-shaped twin.

    A numeric leaf inside one wrapped notice still fails the comparison,
    and the failure names that notice. This does not run the yield CLI.
    """

    seen = 0
    for _feedstock, golden_name in GOLDENS:
        expected = json.loads((FIXTURE_DIR / golden_name).read_text())
        sites = _notice_sites(expected)
        assert sites, golden_name
        seen += len(sites)
        _assert_golden_close(_wrap_notice_dicts(expected), expected)
        _assert_golden_close(expected, _wrap_notice_dicts(expected))
    assert seen >= 2
    mutated = _wrap_notice_dicts(
        json.loads((FIXTURE_DIR / GOLDENS[0][1]).read_text())
    )
    sites = _notice_sites(mutated)
    path, value = sites[0]
    target = value[0] if isinstance(value, list) else value
    assert _spoil_notice_body(target), path
    with pytest.raises(AssertionError) as caught:
        _assert_golden_close(
            mutated,
            json.loads((FIXTURE_DIR / GOLDENS[0][1]).read_text()),
        )
    assert path in str(caught.value), caught.value


@pytest.mark.parametrize(("feedstock", "golden_name"), GOLDENS)
def test_sio_yield_cli_matches_golden(feedstock, golden_name):
    # main_sio_yield json-dumps this report. The CLI child does not return
    # the simulator, and the report has no gate_provider_refusal, so the
    # pin is the in-process report after the environment guard.
    simulators = []
    report = build_sio_yield_report(
        feedstock_id=feedstock,
        hours=24,
        allow_unmeasured_alpha_fallback=True,
        simulator_out=simulators,
    )
    deterministic_gate_payload(simulators[0])
    from simulator.runner import _json_safe

    actual = deterministic_gate_payload(
        json.loads(json.dumps(_json_safe(report), allow_nan=False))
    )
    expected = deterministic_gate_payload(
        json.loads((FIXTURE_DIR / golden_name).read_text())
    )

    _assert_golden_close(actual, expected)
    assert actual["sio_to_silica_fume_kg"] == expected["sio_to_silica_fume_kg"]
    # Strict-equality on a baseline float caught FP-jitter (~1e-12 absolute,
    # ~1e-9 relative) introduced by F4 rump-payload assembly + S1b shuttle
    # gate after the post-2026-05-20 refit established the baseline. The
    # numbers themselves are still physics-honest (≤5e-12 % mass closure
    # held in Review E + E2 default-on test). Loosen to relative tolerance.
    assert actual["sio_evolved_kg"] == pytest.approx(
        BASELINE_SIO_EVOLVED_KG[feedstock], rel=1e-8
    )
    assert expected["sio_evolved_kg"] == pytest.approx(
        BASELINE_SIO_EVOLVED_KG[feedstock], rel=1e-8
    )
    assert "wall_deposit_kg" in actual
    assert "fouling_rate" in actual
    placement = actual["sio_to_silica_fume_kg"]
    stage_3 = placement["stage_3_sio_zone_product"]
    stage_4 = placement["stage_4_alkali_mg_carryover"]
    wall_total = sum(float(value) for value in actual["wall_deposit_kg"].values())
    routed_total = sum(float(value) for value in placement.values())
    assert all(float(value) >= 0.0 for value in placement.values())
    # A purity refusal can divert the parcel, making zero Stage-3 product valid.
    # The controller-owned Studio fixture pins the route result on its host.
    assert stage_3 == pytest.approx(
        BASELINE_STAGE3_SIO2_KG[feedstock], rel=1e-8
    )
    assert stage_4 == pytest.approx(
        BASELINE_STAGE4_SIO2_KG[feedstock], rel=1e-8
    )
    # 2026-07-29 t-475: bounded flowing-gas partial pressures keep Na/K/SiO
    # off the hot train. Lunar Cr now has a tiny admissible deposit instead of
    # being erased by an out-of-range melt-P_sat refusal.
    non_cr_wall_total = sum(
        float(value)
        for species, value in actual["wall_deposit_kg"].items()
        if species != "Cr"
    )
    assert non_cr_wall_total == pytest.approx(0.0)
    assert wall_total == pytest.approx(
        float(actual["wall_deposit_kg"].get("Cr", 0.0))
    )
    assert routed_total > 0.0
    assert 0.0 <= actual["sio_yield_pct_of_feedstock"] <= 30.0
    assert actual["alpha_SiO"] == pytest.approx(0.0320984652281)
    assert actual["alpha_provenance"] == (
        "Wetzel & Gail 2013 A&A 553 A92 DOI "
        "10.1051/0004-6361/201220803; "
        "alpha_s_SiO(T)=0.52*exp(-3685/T), UNCERTIFIED solid-SiO "
        "particle-growth proxy, not silicate-melt evaporation evidence"
    )
    assert "order-of-magnitude regime check" in actual["verdict"]
    assert "not 1-decade fidelity" in actual["verdict"]


@pytest.mark.parametrize("feedstock", ["lunar_mare_low_ti", "mars_basalt"])
def test_sio_yield_restored_capture_keeps_provenance_and_closure(feedstock):
    simulators = []
    report, diagnostics = build_sio_yield_report(
        feedstock_id=feedstock,
        hours=24,
        include_diagnostics=True,
        # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
        allow_unmeasured_alpha_fallback=True,
        simulator_out=simulators,
    )
    deterministic_gate_payload(simulators[0])

    assert "wall_deposit_kg" in report
    # The diagnostic subtracts nearly equal bulk-melt SiO2 inventories. The
    # freeze-gate fraction sets C_m_effective = C_m_full * F, and each hour
    # applies delta_ln(fO2) = net_O2_equivalent_mol / C_m_effective before
    # routed SiO capture. d-402's Stage-3 pO2-free bound removes the former
    # 4.89580870473e-9 kg Mars capture that the reactive Psat=0 backstop
    # admitted; atom-ledger closure remains independently bounded at 5e-12%.
    # The lunar cancellation residual is 1.54541037e-14 percentage points
    # below its prior studio pin, a change in the near-equal subtraction path.
    # REGEN-PENDING #33/#34. Premise: closure_error_pct is
    # 100*residual_mol/evaporated_SiO_mol. Algebra: the lunar probe moves
    # from 1.665e-6% to 3.455e-5% as evaporated SiO falls from 1.7539e-4
    # to 6.9315e-6 mol (25.3x), while the subtraction residual stays near
    # 2.4e-12 mol (2.920e-12 to 2.395e-12); 25.3*(2.395/2.920)≈20.75,
    # matching the closure-percent ratio. Units: mol/mol times 100 is
    # percent; the ledger mass-balance percentage is independent and stays
    # inside 5e-12%. Limit: equal evaporated and terminal moles give zero;
    # the old absolute pins remain until the controller regenerates them.
    expected_closure_error_pct = {
        # b-1338 fold12. Same residual as the fold11 studio obtain after
        # the cover-oxygen duct law. The pipe-cap fold and the Na drain
        # did not move it. Fold15 changed no executable line of the
        # chamber total: overhead is still max(transport pressure, sum
        # of surface partials). Carrier mol/s is
        # n_vapour * (P - sum p) / sum p. When the transport pressure
        # does not exceed the partial sum, that remainder is zero and
        # the residual is this fold12 value. 90a557 obtained
        # 1.5431667157208458e-06. f39g at 763d2c60d8 obtained the
        # carrier-balance residual below. Tolerance stays rel 1e-9.
        "lunar_mare_low_ti": 1.0618708179462225e-06,
        # r3's melt-to-headspace clamp advances fO2 only for oxygen committed
        # from reservoir.fo2_buffer; the unbacked remainder is held and the
        # resulting subtraction residual is reported by the production resolver.
        # The piecewise segment solve changes the cancellation residual by
        # 1.134167275e-14 percentage points from the single-exponential pin;
        # canonical atom-ledger balance remains within 5e-12 percent.
        # b-1338 fold18. Guarded studio obtain at 786c0d9f7f
        # (f17key.log, no environment hold). This is the fold12 /
        # 90a557 value. The 2.512096512358265e-06 pin from fold16
        # was the f15A obtain at 173b; the guard classifies that
        # receipt as an environment hold (load-dependent freeze
        # gate, b-1378). The carrier remainder does not decide
        # this residual. Tolerance stays rel 1e-9. Units are percent.
        "mars_basalt": 2.166932579804109e-06,
    }
    assert diagnostics["closure_error_pct"] == pytest.approx(
        expected_closure_error_pct[feedstock], rel=1.0e-9, abs=1.0e-15
    )
    assert abs(diagnostics["mass_balance_error_pct"]) <= 5e-12
    placement = report["sio_to_silica_fume_kg"]
    assert placement["stage_3_sio_zone_product"] == pytest.approx(
        BASELINE_STAGE3_SIO2_KG[feedstock], rel=1.0e-8, abs=1.0e-15
    )
    # Each captured SiO2 or Si molecule carries one Si atom. On an
    # SiO-equivalent basis, kg_product * M_SiO/M_product has kg units because
    # the molar-mass ratio is dimensionless; zero capture maps to zero mass.
    sio2_to_sio_equivalent = MOLAR_MASS["SiO"] / MOLAR_MASS["SiO2"]
    si_to_sio_equivalent = MOLAR_MASS["SiO"] / MOLAR_MASS["Si"]
    captured_sio2_kg = sum(
        kg for field, kg in placement.items()
        if field not in {
            "condensation_train_silicon_coproduct",
            "terminal_offgas_escape",
        }
    )
    reported_sio_equivalent_kg = (
        captured_sio2_kg * sio2_to_sio_equivalent
        + placement["condensation_train_silicon_coproduct"]
        * si_to_sio_equivalent
        + placement["terminal_offgas_escape"]
    )
    assert reported_sio_equivalent_kg == pytest.approx(
        report["sio_evolved_kg"], rel=1.0e-8
    )
    authority = report["fouling_rate"]["sticking_alpha_authority"]
    extrapolations = authority["wall_saturation_pressure_extrapolations_by_species"]
    assert extrapolations
    assert "Wall saturation includes EXTRAPOLATED quantities" in report["fouling_rate"]["status_reason"]
    for by_segment in extrapolations.values():
        assert by_segment
        for event in by_segment.values():
            assert event["authority_level"] == "extrapolated"
            assert event["valid_range_K"]
            assert event["reason"]


def test_c2a_wall_saturation_prediction_flags_are_deterministic():
    events_by_run = []
    simulators = []
    for _ in range(2):
        report, _ = build_sio_yield_report(
            feedstock_id="lunar_mare_low_ti",
            hours=24,
            include_diagnostics=True,
            allow_unmeasured_alpha_fallback=True,
            simulator_out=simulators,
        )
        wall_authority = report["fouling_rate"]["sticking_alpha_authority"]
        # d-402 routes the pO2-free wall bound as a flagged prediction; d-019
        # keeps out-of-range thermochemistry visible instead of refusing it.
        refusals = wall_authority.get(
            "wall_saturation_pressure_refusals_by_species", {}
        )
        assert not refusals
        extrapolations = wall_authority.get(
            "wall_saturation_pressure_extrapolations_by_species", {}
        )
        events_by_run.append(
            tuple(
                (species, segment, json.dumps(record, sort_keys=True))
                for species, by_segment in extrapolations.items()
                for segment, record in by_segment.items()
            )
        )

    deterministic_gate_payload(simulators[0])
    deterministic_gate_payload(simulators[1])
    assert events_by_run[0]
    assert events_by_run[1] == events_by_run[0]


def test_sio_yield_diagnostics_include_wall_sticking_alpha_notice():
    report, diagnostics = build_sio_yield_report(
        feedstock_id="lunar_mare_low_ti",
        hours=1,
        include_diagnostics=True,
        # Pending t-194 grounded Cr/Mn alphas; alpha=1.0 prototype fallback.
        allow_unmeasured_alpha_fallback=True,
    )

    assert "wall_deposit_kg" in report
    notice = diagnostics["wall_sticking_alpha_provenance_notice"]
    assert notice["severity"] == "warning"
    assert notice["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert notice["source_class"] == "status_bearing_material_alpha"
    mg_records = notice.get("alpha_s_provenance_by_species", {}).get("Mg", {})
    mg_source_classes = sorted({
        str(record.get("source_class"))
        for record in mg_records.values()
        if isinstance(record, dict) and record.get("source_class")
    })
    assert "cited_hkl_accommodation" in notice["source_classes"], (
        f"source_classes={notice['source_classes']!r}; "
        f"Mg_record_source_classes={mg_source_classes!r}; "
        f"Mg_record_keys={sorted(mg_records)!r}"
    )
    assert "uncertified_na_analogy_default" in notice["source_classes"]
    assert "Mg" in notice["species"]
    assert notice["alpha_s_by_species"]["Mg"] == pytest.approx(0.2)
    assert (
        notice["grounding_target"]
        == "data/literature/vacuum_pyrolysis_sticking.yaml"
    )


def test_band_aware_hkl_route_captures_sio_in_stage_3(
    synthetic_sio_stage_authority,
):
    sio_data = condensation_module.VAPOR_PRESSURE_DATA["oxide_vapors"]["SiO"]
    assert sio_data["fit_target"] == "standard_reaction_term"
    assert "pure_component_antoine" not in sio_data

    model = CondensationModel(CondensationTrain.create_default())
    # d-268: this isolated SiO window opens the otherwise diverted cartridge.
    model.train.collection_route["stage3_route"] = "through"
    route = model.route(
        synthetic_sio_stage_authority.flux(),
        MeltState(),
    )

    assert_synthetic_sio_route_authority(route)
    assert route.condensed_by_stage_species["stage_3_sio_zone"]["SiO"] > 0.0
    assert 0.0 < route.condensed_by_stage_species[
        "stage_4_alkali_mg_cyclone"]["SiO"] < 0.95
    # d-402 uses a flagged pO2-free solid-standard-state bound for these
    # cold walls. It leaves 0.6446930166829525 kg of the 1 kg parcel uncaptured,
    # 0.0008861239824044 kg more than the old reactive Psat=0 backstop route.
    assert route.remaining_by_species["SiO"] == pytest.approx(
        0.6446930166829525
    )
    assert route.wall_deposit_by_species.get("SiO", 0.0) >= 0.0


def test_synthetic_sio_route_without_carrier_authority_stays_unavailable():
    model = CondensationModel(CondensationTrain.create_default())
    # Routing and carrier authority are independent: expose the SiO collector.
    model.train.collection_route["stage3_route"] = "through"
    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        MeltState(),
    )

    authority = route.condensation_authority_by_species["SiO"]
    refusal = route.condensation_refusals_by_species["SiO"]
    assert authority["status"] == "missing"
    assert authority["authoritative_for_condensation"] is False
    assert refusal["upstream_authority_status"] == "missing"
    assert refusal["authoritative_for_condensation"] is False
    assert route.condensed_by_stage_species["stage_3_sio_zone"]["SiO"] > 0.0
    assert authority["authority_level"] == "status_bearing"
    assert (route.condensed_for_species("SiO") + route.wall_deposit_by_species.get("SiO", 0.0)
            + route.remaining_by_species["SiO"]) == pytest.approx(1.0)


def test_route_destinations_sum_to_evolved_budget():
    model = CondensationModel(CondensationTrain.create_default())
    melt = MeltState()
    melt.temperature_C = 1700.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )

    destinations = (
        route.condensed_for_species("SiO")
        + route.wall_deposit_by_species.get("SiO", 0.0)
        + route.remaining_by_species["SiO"]
    )
    assert destinations == pytest.approx(1.0)


def test_sio_wall_terminal_mol_sums_all_wall_si_atoms():
    # SiO is the only Si vapor species, so every Si atom on the wall -- direct
    # SiO, the disproportionation pair Si + SiO2, and further-reduced FeSi --
    # descends from one evaporated SiO. The SiO-equivalent is their Si-atom SUM
    # (Si-atom conservation for the evaporated -> destinations chain closure),
    # NOT a disproportionation-paired 2*min() that drops unpaired wall Si.
    wall_deposit = {
        "SiO": 0.25,
        "Si": 0.5,
        "SiO2": 0.5,
        "FeSi": 2.0,
    }

    assert _sio_wall_terminal_mol(wall_deposit) == pytest.approx(3.25)


def test_condensation_route_flags_metal_antoine_valid_range_extrapolation():
    ca_data = condensation_module.VAPOR_PRESSURE_DATA["metals"]["Ca"]
    assert ca_data["pure_component_antoine"]["valid_range_K"] == [1254, 1712]

    model = CondensationModel(CondensationTrain.create_default())
    model.train.collection_route["stage3_route"] = "through"
    melt = MeltState()
    melt.temperature_C = 1400.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"Ca": 1.0e-6}, total_kg_hr=1.0e-6),
        melt,
    )

    extrapolation = route.antoine_extrapolations["Ca"]
    # A band collector records the encountered Antoine extrapolation at one of
    # its production center samples, not at the isothermal midpoint. Ca first
    # reaches the Stage-3 [900,1200] C band in this route.
    stage_low_C, stage_high_C = model.train.stages[3].temp_range_C
    sample_temperatures_K = [
        stage_low_C
        + (stage_high_C - stage_low_C) * (sample + 0.5)
        / condensation_module.HKL_BAND_SAMPLES
        + condensation_module.CELSIUS_TO_KELVIN_OFFSET
        for sample in range(condensation_module.HKL_BAND_SAMPLES)
    ]
    assert any(
        extrapolation["temperature_K"] == pytest.approx(temperature_K)
        for temperature_K in sample_temperatures_K
    )
    coefficients, coefficient_block = wall_condensation_antoine_coefficients(
        ca_data, temperature_K=extrapolation["temperature_K"]
    )
    expected_range = vapor_pressure_source_equation_range_K(
        ca_data, coefficient_block, extrapolation["temperature_K"]
    ) or vapor_pressure_valid_range_K(
        ca_data, coefficient_block, extrapolation["temperature_K"]
    )
    assert coefficients
    assert tuple(extrapolation["valid_range_K"]) == tuple(expected_range)
    assert any(
        "Ca metal Antoine fit extrapolated beyond valid_range_K" in warning
        for warning in route.antoine_extrapolation_warnings
    )
    assert route.remaining_by_species["Ca"] >= 0.0


def test_wall_mg_psat_uses_reconstructed_segment_and_flags_outside_envelope():
    authority_limits: dict[str, dict[str, object]] = {}
    for temperature_K in (1361.0, 1361.001, 1363.15, 1366.0):
        assert condensation_module._antoine_psat_pa(
            "Mg",
            temperature_K,
            antoine_extrapolations=authority_limits,
        ) > 0.0
        assert authority_limits["Mg"][
            VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
        ] is True

    for temperature_K in (700.0, 2273.151):
        notices = {}
        pressure = condensation_module._antoine_psat_pa(
            "Mg", temperature_K, antoine_extrapolations=notices,
        )
        assert math.isfinite(pressure) and pressure > 0.0
        notice = notices[f"Mg#wall:{temperature_K}"]
        assert notice["authority_level"] == "extrapolated"
        assert notice["valid_range_K"] == [701.0, 1361.0]
        assert notice["reason"]

    outside_authority_limits: dict[str, dict[str, object]] = {}
    assert condensation_module._antoine_psat_pa(
        "Mg",
        1360.999,
        antoine_extrapolations=outside_authority_limits,
    ) > 0.0
    assert outside_authority_limits == {}
    assert condensation_module._antoine_psat_pa(
        "Mg", 1366.001, antoine_extrapolations=outside_authority_limits,
    ) > 0.0
    assert outside_authority_limits["Mg"]["authority_level"] == "extrapolated"

    authority_limits = {}
    assert condensation_module._wall_deposition_driving_pressure_pa(
        "Mg",
        100.0,
        1361.001,
        reactive_product_backstop=False,
        antoine_extrapolations=authority_limits,
    ) == 0.0
    assert authority_limits["Mg"][
        VAPOR_PRESSURE_RECONSTRUCTED_AUTHORITY_FLAG
    ] is True


def test_wall_deposit_does_not_use_the_reactive_psat_zero_backstop():
    sio_data = condensation_module.VAPOR_PRESSURE_DATA["oxide_vapors"]["SiO"]
    # The source band stays a citation. It is not a wall saturation curve.
    assert sio_data["valid_range_K"] == [1400, 2273.15]

    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    melt = MeltState()
    melt.temperature_C = 1700.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )

    # d-402 uses a status-bearing pO2-free bound instead of treating missing
    # wall oxygen as zero or refusing all SiO capture.
    assert_pfree_wall_prediction(route, "SiO")
    wall_sio = route.wall_deposit_by_species.get("SiO", 0.0)
    assert wall_sio > 0.0
    assert (
        route.condensed_for_species("SiO")
        + wall_sio
        + route.remaining_by_species["SiO"]
    ) == pytest.approx(1.0)


def test_cold_liner_routes_sio_to_wall_deposit_bucket():
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    melt = MeltState()
    melt.temperature_C = 1700.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )

    # d-402 permits this predicted capture while keeping its authority flagged.
    assert_pfree_wall_prediction(route, "SiO")
    assert route.wall_deposit_by_species.get("SiO", 0.0) > 0.0
    destinations = (
        route.condensed_for_species("SiO")
        + route.wall_deposit_by_species.get("SiO", 0.0)
        + route.remaining_by_species["SiO"]
    )
    assert destinations == pytest.approx(1.0)


@pytest.mark.parametrize("stage3_route", ["through", "divert"])
def test_wall_deposit_sticking_alpha_notice_tracks_cold_wall_gate(stage3_route):
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    model.train.collection_route["stage3_route"] = stage3_route
    # This direct-route pin isolates the free-molecular wall budget and
    # sticking-alpha notice from production's provisional condenser geometry.
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"SiO": 1.0},
        campaign_name="C0",
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in model.train.stages},
    )
    melt = MeltState()
    melt.temperature_C = 1700.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )

    # d-402's bound keeps capture status-bearing; the direct carrier map
    # isolates the cold-wall sticking notice without making product mass
    # authoritative.
    wall_sio = route.wall_deposit_by_species.get("SiO", 0.0)
    assert wall_sio > 0.0
    assert (
        route.condensed_for_species("SiO")
        + wall_sio
        + route.remaining_by_species["SiO"]
    ) == pytest.approx(1.0)
    notice = route.sticking_alpha_provenance_notice
    assert notice["severity"] == "warning"
    assert notice["code"] == "wall_deposit_sticking_alpha_uncertified"
    assert notice["source_class"] == "status_bearing_material_alpha"
    fused_silica_alpha = condensation_module.MATERIALS_DATA[
        "fused_silica_alpha_s_by_species"
    ]["SiO"]
    assert notice["species"] == ["SiO"]
    provenance = notice["alpha_s_provenance_by_species"]["SiO"]
    if stage3_route == "through":
        # b-1101 supplies one flagged fused-silica proxy for this route.
        assert fused_silica_alpha["source_class"] in notice["source_classes"]
        assert "solid_film_growth_proxy_not_evaporation_evidence" in (
            notice["source_classes"]
        )
        assert "fail_closed_no_direct_sticking_coefficient" not in (
            notice["source_classes"]
        )
        fused_silica_record = notice["alpha_s_provenance_by_species"]["SiO"][
            "stage_2_to_stage_3"
        ]
        expected_proxy = condensation_module._sidecar_alpha_record(
            "SiO",
            T_K=fused_silica_record["alpha_s_temperature_K"],
        )
        assert fused_silica_record["alpha_s"] == expected_proxy["alpha_s"]
        assert fused_silica_record["source_class"] == fused_silica_alpha[
            "source_class"
        ]
        assert fused_silica_record["uncertainty_flag"] == fused_silica_alpha[
            "uncertainty_flag"
        ]
        assert notice["alpha_s_by_species"]["SiO"] == pytest.approx(
            expected_proxy["alpha_s"]
        )
    else:
        # d-268 isolates the silica and exposes the maintained-hot refractory
        # bypass; its in-domain Wetzel/Gail proxy replaces the silica refusal.
        assert "stage_2_to_stage_3" not in provenance
        bypass = provenance["stage_2_to_stage_4_bypass"]
        assert bypass["liner_material"] == "hot_wall_refractory_liner"
        assert bypass["alpha_s_temperature_K"] == pytest.approx(1773.15)
        assert bypass["alpha_s"] == pytest.approx(0.06507929431606507)
        assert bypass["source_class"] == "solid_film_growth_proxy_not_evaporation_evidence"
    # The historical capture-budget source key remains in the notice for
    # artifact compatibility; current deposited mass follows the causal route.
    assert notice["alpha_s_source"] == "_wall_alpha_s"
    assert (
        notice["capture_budget_alpha_s_source"]
        == "data/literature/vacuum_pyrolysis_sticking.yaml"
    )
    assert (
        notice["grounding_target"]
        == "data/literature/vacuum_pyrolysis_sticking.yaml"
    )


def test_per_segment_wall_deposits_sum_to_aggregate_bucket():
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    melt = MeltState()
    melt.temperature_C = 1700.0

    route = model.route(
        EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0),
        melt,
    )

    segment_total = sum(
        species_kg.get("SiO", 0.0)
        for species_kg in route.wall_deposit_by_segment_species.values()
    )
    assert segment_total == pytest.approx(
        route.wall_deposit_by_species.get("SiO", 0.0)
    )
    assert set(route.wall_deposit_by_segment_species).issubset({
        segment.name for segment in model.pipe_segments
    })


def test_intentional_pipe_cold_spot_flags_and_changes_wall_deposit(
    synthetic_sio_stage_authority,
):
    train = CondensationTrain.create_default()
    melt = MeltState()
    melt.temperature_C = 1700.0
    flux = synthetic_sio_stage_authority.flux()

    hot = CondensationModel(train, wall_temperature_C=1500.0)
    hot.configure_operating_conditions(
        wall_temperature_C=1500.0,
        pipe_segment_temperatures_C={
            segment.name: (
                1030.0 if segment.name == "stage_0_to_stage_1" else 1800.0
            )
            for segment in hot.pipe_segments
        },
    )
    cold = CondensationModel(train, wall_temperature_C=1500.0)
    cold.configure_operating_conditions(
        wall_temperature_C=1500.0,
        pipe_segment_temperatures_C={
            segment.name: (
                900.0 if segment.name == "stage_0_to_stage_1" else 1800.0
            )
            for segment in cold.pipe_segments
        },
    )

    hot_route = hot.route(flux, melt)
    cold_route = cold.route(flux, melt)

    assert_synthetic_sio_route_authority(hot_route)
    assert_synthetic_sio_route_authority(cold_route)
    # Cold spots are deliberate wall-deposit accounting signals, not refusals.
    assert not hot_route.cold_spot_warnings
    assert cold_route.cold_spot_warnings
    assert "stage_0_to_stage_1" in cold_route.cold_spot_warnings[0]
    assert cold.last_cold_spot_diagnostic["has_cold_spot"] is True
    # Order-independent: a future multi-species flux must not break this lock.
    assert any(
        f["species"] == "SiO"
        for f in cold.last_cold_spot_diagnostic["findings"]
    )
    # d-402 evaluates the cold spot with the wall law; upstream depletion means
    # its aggregate deposit can be lower than the all-hot pipe's total.
    assert_pfree_wall_prediction(cold_route, "SiO")
    assert cold_route.wall_deposit_by_species.get("SiO", 0.0) != pytest.approx(
        hot_route.wall_deposit_by_species.get("SiO", 0.0), rel=1e-6
    )


def test_cached_condensation_model_uses_updated_liner_temperature(
    synthetic_sio_stage_authority,
):
    model = CondensationModel(
        CondensationTrain.create_default(),
        wall_temperature_C=900.0,
    )
    melt = MeltState()
    melt.temperature_C = 1700.0
    flux = synthetic_sio_stage_authority.flux()

    cold_route = model.route(flux, melt)
    model.configure_operating_conditions(
        wall_temperature_C=1650.0,
        overhead_pressure_mbar=10.0,
        pipe_diameter_m=0.12,
    )
    hot_route = model.route(flux, melt)

    assert_synthetic_sio_route_authority(cold_route)
    assert_synthetic_sio_route_authority(hot_route)
    # Both visits use the flagged pO2-free bound, and changing the liner
    # temperature changes saturation and therefore deposited SiO.
    assert_pfree_wall_prediction(cold_route, "SiO")
    assert_pfree_wall_prediction(hot_route, "SiO")
    cold_wall_sio = cold_route.wall_deposit_by_species.get("SiO", 0.0)
    hot_wall_sio = hot_route.wall_deposit_by_species.get("SiO", 0.0)
    assert cold_wall_sio > 0.0
    assert cold_wall_sio > hot_wall_sio


def test_knudsen_regime_factor_rises_toward_ballistic():
    viscous_kn = condensation_module._knudsen_number(
        pressure_pa=1000.0,
        T_K=1773.15,
        characteristic_length_m=0.12,
    )
    ballistic_kn = condensation_module._knudsen_number(
        pressure_pa=0.1,
        T_K=1773.15,
        characteristic_length_m=0.12,
    )

    assert viscous_kn < 0.01
    assert ballistic_kn > 1.0
    assert condensation_module._knudsen_regime_factor(viscous_kn) < 0.1
    assert condensation_module._knudsen_regime_factor(ballistic_kn) > 0.99


def test_low_pressure_free_molecular_regime_routes_continuously():
    train = CondensationTrain.create_default()
    melt = MeltState()
    melt.temperature_C = 1700.0
    flux = EvaporationFlux(species_kg_hr={"SiO": 1.0}, total_kg_hr=1.0)

    viscous = CondensationModel(train, wall_temperature_C=1100.0)
    viscous.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"SiO": 1.0},
        pipe_diameter_m=0.12,
        gas_temperature_C=1100.0,
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in train.stages},
    )
    ballistic = CondensationModel(train, wall_temperature_C=1100.0)
    ballistic.configure_operating_conditions(
        overhead_pressure_mbar=1.0e-6,
        species_partial_pressures_mbar={"SiO": 1.0e-7},
        pipe_diameter_m=0.12,
        gas_temperature_C=1100.0,
        stage_area_m2_by_stage={str(stage.stage_number): 1.0 for stage in train.stages},
    )

    viscous_route = viscous.route(flux, melt)

    assert ballistic.regime_factor > viscous.regime_factor
    assert viscous_route.knudsen_regime_diagnostic["status"] == "ok"
    ballistic_route = ballistic.route(flux, melt)
    assert ballistic_route.knudsen_regime_diagnostic["status"] == "warning"
    assert ballistic_route.knudsen_regime_diagnostic["reason"] == (
        "knudsen_outside_viscous_flow"
    )


def test_liner_temperature_schedule_is_recipe_controllable():
    model = OverheadGasModel(
        {
            "liner_temperature_C": {
                "default_C": 1500.0,
                "schedule": [
                    {
                        "campaign": "C2A",
                        "from_campaign_hour": 0,
                        "to_campaign_hour": 4,
                        "start_C": 1100,
                        "end_C": 1600,
                    },
                    {
                        "campaign": "C2A",
                        "from_campaign_hour": 4,
                        "start_C": 1600,
                        "end_C": 1600,
                    },
                ],
            }
        }
    )
    melt = MeltState()
    melt.campaign = CampaignPhase.C2A

    melt.campaign_hour = 0
    assert model.resolve_pipe_temperature_C(melt) == pytest.approx(1100.0)
    melt.campaign_hour = 2
    assert model.resolve_pipe_temperature_C(melt) == pytest.approx(1350.0)
    melt.campaign_hour = 8
    assert model.resolve_pipe_temperature_C(melt) == pytest.approx(1600.0)


def test_pipe_conductance_fail_closes_on_nonphysical_absolute_temperature():
    model = OverheadGasModel()

    assert model._pipe_conductance(100.0, -273.15) == 0.0
    assert model._pipe_conductance(100.0, -274.0) == 0.0


def _series_depletion_factor(k_per_hr: float) -> float:
    """Mean of exp(-k t) over one hour. Independent of the solver expm1.

    Premise: a first-order parent draw has rate raw * exp(-k t).
    Algebra: the hour mean is sum_n (-k)^n / (n+1)!. Units: k is 1/h
    and the factor is dimensionless. Limit: k = 0 gives 1.
    """

    if k_per_hr == 0.0:
        return 1.0
    total = 0.0
    term = 1.0
    for n in range(0, 64):
        total += term
        term *= -k_per_hr / (n + 2)
        if abs(term) <= 1.0e-18 * max(1.0, abs(total)):
            break
    return total


def _parent_depletion_factor(sim, cleaned_kg, terms, parent_oxide: str) -> float:
    """Series factor for every solve species that draws ``parent_oxide``."""

    from simulator.accounting.formulas import resolve_species_formula
    from simulator.evaporation import (
        _evaporation_stoich,
        _vapour_debit_floor_kg_hr,
    )

    available = float(cleaned_kg.get(parent_oxide, 0.0))
    if available <= 0.0:
        raise AssertionError(f"no {parent_oxide} inventory before the tick")
    floor = float(_vapour_debit_floor_kg_hr())
    vapors = sim.vapor_pressures
    registry = sim.species_formula_registry
    draw_kg_hr = 0.0
    for species, term in terms.items():
        if not isinstance(term, dict) or "q_mol_s" not in term:
            continue
        raw_kg_hr = (
            float(term["q_mol_s"])
            * resolve_species_formula(str(species), registry).molar_mass_kg_per_mol()
            * 3600.0
        )
        if raw_kg_hr <= floor:
            continue
        sp_data = {}
        for section in ("metals", "oxide_vapors"):
            block = vapors.get(section) or {}
            if isinstance(block, dict) and isinstance(block.get(species), dict):
                sp_data = block[species]
                break
        if not sp_data:
            continue
        stoich = _evaporation_stoich(str(species), sp_data, registry)
        if stoich["parent_oxide"] != parent_oxide:
            continue
        if float(stoich.get("O2_per_product_kg") or 0.0) < -1.0e-12:
            raise AssertionError(f"{species} consumes oxygen; parent factor is not the whole commit")
        draw_kg_hr += raw_kg_hr * float(stoich["oxide_per_product_kg"])
    if draw_kg_hr <= 0.0:
        return 1.0
    return _series_depletion_factor(draw_kg_hr / available)


def test_po2_wall_sweep_mode_suppresses_first_tick_sio_release():
    """The pO2 lever suppresses SiO via the 1/sqrt(pO2) Ellingham factor.

    0.5.3 Phase A1 (2026-05-28) refactor: under finite-headspace default-on,
    the commanded-pO2 floor is restricted to actively O2-controlled
    atmospheres (CONTROLLED_O2 / CONTROLLED_O2_FLOW / O2_BACKPRESSURE) so
    an uncontrolled HARD_VACUUM / PN2_SWEEP run does not get a synthetic
    floor (per the design intent at simulator/equilibrium.py:9-12). The
    legacy ``build_sio_yield_report(pO2_mbar=1.0)`` lever wrote
    ``melt.pO2_mbar`` under the C2A PN2_SWEEP atmosphere and relied on
    the no-headspace branch's unconditional synthetic O2 floor to make
    it stick; under finite-headspace ON that floor no longer applies in
    PN2_SWEEP. Per triage doc Option 1, this test now drives the
    simulator directly with CONTROLLED_O2 atmosphere where the floor
    DOES apply, preserving the lever-suppression assertion under the
    right atmosphere semantics. The check uses the solved same-step surface
    pO2 and confirms that SiO equilibrium pressure follows its catalog
    exponent while product release decreases.
    """

    from pathlib import Path
    import yaml
    from simulator.state import Atmosphere, CampaignPhase
    from tests.chemistry.conftest import _build_sim
    from simulator.vapour_rail.calibration import FROZEN_ANALYTICAL_FAMILIES

    data_dir = Path(__file__).resolve().parent.parent / "data"
    vapor_pressure_data = yaml.safe_load(
        (data_dir / "vapor_pressures.yaml").read_text()
    )
    feedstocks_data = yaml.safe_load(
        (data_dir / "feedstocks.yaml").read_text()
    )
    setpoints_data = yaml.safe_load((data_dir / "setpoints.yaml").read_text())

    def _committed_sio_rate_one_tick(*, pO2_mbar: float):
        sim = _build_sim(
            "lunar_mare_low_ti",
            vapor_pressure_data,
            feedstocks_data,
            setpoints_data,
        )
        sim.start_campaign(CampaignPhase.C2A)
        # Drive the lever via CONTROLLED_O2, where commanded pO2 is the
        # lower bound on the same-hour surface pressure.
        sim.melt.atmosphere = Atmosphere.CONTROLLED_O2
        sim.melt.pO2_mbar = float(pO2_mbar)
        sim.melt.p_total_mbar = max(sim.melt.p_total_mbar, float(pO2_mbar))
        sim.melt.temperature_C = 1500.0
        # 2026-08-05 MC-4 wave 1B (a34318c): the SiO2(g) gas-exchange carrier
        # Track the committed SiO rate directly. A destination-account sum
        # can be zero after same-hour capture even when the source flux is
        # positive, so it is not the first-tick evaporation signal.
        cleaned_before = {
            str(oxide): float(kg)
            for oxide, kg in sim.atom_ledger.kg_by_account(
                "process.cleaned_melt"
            ).items()
        }
        snapshot = sim.step()
        deterministic_gate_payload(sim)
        series = sim._last_evaporation_flux_diagnostic[
            "evaporation_series_resistance"
        ]["SiO"]
        diagnostic = getattr(sim, "_surface_backpressure_diagnostic", {}) or {}
        terms = diagnostic.get("closed_form_terms") or {}
        sio_record = {}
        for record in getattr(sim, "_surface_equilibrium_species_records", ()) or ():
            if isinstance(record, dict) and record.get("species") == "SiO":
                sio_record = record
                break
        committed_kg_hr = float(
            getattr(getattr(snapshot, "evap_flux", None), "species_kg_hr", {}).get(
                "SiO", 0.0
            )
            or 0.0
        )
        sio_term = dict(terms.get("SiO") or {})
        return (
            committed_kg_hr,
            # The melt prices SiO at its own surface. The gas film separates
            # that O2 from the bulk partial when O2 is released or taken up.
            float(diagnostic["interface_oxygen_Pa"]) / 1.0e5,
            float(series["P_eq_Pa"]),
            sio_term,
            sio_record,
            _parent_depletion_factor(sim, cleaned_before, terms, "SiO2"),
        )

    # Command pO2 at 1 and 10 mbar so it dominates the co-evolved oxygen.
    (
        low_committed_kg_hr,
        low_surface_pO2_bar,
        low_P_eq_Pa,
        low_term,
        low_record,
        low_depletion,
    ) = _committed_sio_rate_one_tick(pO2_mbar=1.0)
    (
        high_committed_kg_hr,
        high_surface_pO2_bar,
        high_P_eq_Pa,
        high_term,
        high_record,
        high_depletion,
    ) = _committed_sio_rate_one_tick(pO2_mbar=10.0)

    # Premise: the SiO source row declares pO2_exponent=-1/2, so at equal
    # temperature and activity P_eq=K*pO2**(-1/2). Dividing the two runs gives
    # P_eq,high/P_eq,low=(pO2,high/pO2,low)**(-1/2); bar cancels in the ratio.
    # Higher surface oxygen therefore lowers SiO equilibrium pressure. The
    # product-mass ratio is not this pressure ratio: J also uses max(0,
    # P_eq-P_bulk) and the same-step oxygen co-product changes P_bulk.
    exponent = float(FROZEN_ANALYTICAL_FAMILIES["SiO"].pO2_exponent)
    assert low_surface_pO2_bar > 0.0
    assert high_surface_pO2_bar > low_surface_pO2_bar
    # The 10x inlet-O2 ratio is not an exact surface-pressure ratio because
    # each run adds its own same-hour stoichiometric O2. The overhead balance
    # is pO2,surf = Ptotal * (nO2,in + nO2,coproduct) / n_total. On the studio
    # rows, the 1 mbar case adds 0.00249926 Pa above its 100 Pa inlet term,
    # while the 10 mbar case adds 0.000006146 Pa above 1000 Pa; the relative
    # correction is larger in the low row, giving pO2,high/pO2,low =
    # 9.99975014185. These increments are gas-phase coproducts, not a change
    # to the commanded inlet. Since P_eq is proportional to pO2**-1/2, use
    # the solved surface ratio in the lever check instead of assuming it is
    # exactly the inlet ratio. Units: the pressure ratio and exponent are
    # dimensionless. Sanity: if co-evolved O2 is zero in both runs, the surface
    # ratio returns to 10 and the equilibrium-pressure ratio to 10**-1/2.
    surface_pressure_ratio = high_surface_pO2_bar / low_surface_pO2_bar
    assert surface_pressure_ratio > 1.0
    expected_pressure_ratio = surface_pressure_ratio**exponent
    assert high_P_eq_Pa / low_P_eq_Pa == pytest.approx(
        expected_pressure_ratio, rel=1.0e-8
    )

    def _assert_solve_used_exponent(term, record):
        # The nested solve and the published row read one record. The
        # stored P_eq is the pressure that entered q, at the oxygen the
        # solve used, not a stamp applied after the fact.
        assert float(term["p_o2_exponent"]) == exponent
        assert float(record["p_o2_exponent"]) == exponent
        p_eq = float(term["P_eq_Pa"])
        p_eq_ref = float(term["P_eq_ref_Pa"])
        oxygen_Pa = float(term["oxygen_partial_Pa"])
        p_ref_Pa = float(record["p_o2_ref_Pa"])
        assert p_eq_ref > 0.0
        assert oxygen_Pa > 0.0
        assert p_ref_Pa > 0.0
        assert p_eq / p_eq_ref == pytest.approx(
            (oxygen_Pa / p_ref_Pa) ** exponent,
            rel=1.0e-8,
        )
        assert float(term["q_mol_s"]) > 0.0

    _assert_solve_used_exponent(low_term, low_record)
    _assert_solve_used_exponent(high_term, high_record)
    assert low_committed_kg_hr > 0.0
    assert high_committed_kg_hr > 0.0
    # Premise: the committed SiO rate is the inner flow times the SiO2
    # depletion factor. The ticks draw the parent at different k, so
    # committed_high/committed_low = (q_high/q_low) * (f_high/f_low).
    # Algebra: f is the one-hour mean of exp(-k t), from the series above,
    # using every solve species that draws SiO2. Units: kg/h over kg/h.
    # Limit: equal k gives f_high/f_low = 1 and the two ratios match.
    # The tolerance stays 1e-8.
    assert low_depletion > 0.0
    assert high_depletion > 0.0
    assert high_committed_kg_hr / low_committed_kg_hr == pytest.approx(
        (float(high_term["q_mol_s"]) / float(low_term["q_mol_s"]))
        * (high_depletion / low_depletion),
        rel=1.0e-8,
    )
    assert high_committed_kg_hr < low_committed_kg_hr, (
        f"high_committed_kg_hr={high_committed_kg_hr}, "
        f"low_committed_kg_hr={low_committed_kg_hr}, "
        f"surface_pO2_bar={low_surface_pO2_bar}->{high_surface_pO2_bar}"
    )


def test_hkl_sampling_uses_actual_stage_band_not_material_defaults():
    custom_stage = CondensationStage(
        3, "Custom hot SiO stage", (1100.0, 1200.0), ["SiO"]
    )

    assert condensation_module._stage_temp_band_C(custom_stage) == (
        1100.0,
        1200.0,
    )


def test_no_antoine_species_cannot_create_unplaced_capture_budget():
    model = CondensationModel(CondensationTrain.create_default())

    route = model.route(
        EvaporationFlux(species_kg_hr={"O2": 1.0}, total_kg_hr=1.0),
        MeltState(),
    )

    # 2026-08-17 1742cbb8 rebaseline: species is O2 (not FeO). Default
    # model has vapor_pressure_data=None, so O2 has no metals/oxide_vapors
    # row and `_condensation_admission_refusal` types
    # `antoine_data_unavailable`. Pre-fix that refusal left remaining=1.0
    # (status `missing` / `status_bearing`); the debit reader treated
    # remaining=rate as "left the melt" and this test pinned that
    # pass-through. After, condensation.py:4361-4366 promotes the typed
    # refusal onto `refused`; remaining becomes 0 and the 1 kg/hr is
    # retained_in_source. Intent that still holds: no fake capture
    # budget — condensed stays 0. Revert of the promote branch restores
    # remaining=1.0.
    refusal = route.condensation_refusals_by_species["O2"]
    assert route.remaining_by_species["O2"] == pytest.approx(0.0)
    assert route.retained_in_source_by_species["O2"] == pytest.approx(1.0)
    assert route.condensed_for_species("O2") == pytest.approx(0.0)
    assert refusal["reason"] == "antoine_data_unavailable"
    assert refusal["mass_disposition"] == "retained_in_source_pending_authority"
    assert refusal["remaining_mass_kg_hr"] == pytest.approx(0.0)
    assert refusal["retained_in_source_mass_kg_hr"] == pytest.approx(1.0)
    assert refusal["mass_closure_error_kg_hr"] == pytest.approx(0.0)
