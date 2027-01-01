"""SiO step isolation: WALL_DEPOSIT."""

from __future__ import annotations

import math
from dataclasses import replace
from functools import lru_cache
from typing import Any
from unittest.mock import patch

import pytest

from engines.builtin.condensation_route import BuiltinCondensationRouteProvider
from simulator.accounting.formulas import resolve_species_formula
from simulator import condensation as condensation_module
from simulator.condensation import (
    CondensationModel,
    CondensationTrain,
    DepositionInputRefusal,
    WallSaturationPressureRefusal,
    _antoine_psat_pa,
    _apply_duct_axial_partial_profile,
    _duct_inlet_fraction,
    _flowing_species_partial_pressures_pa,
    _hkl_impingement_flux_mol_m2_s,
    _hkl_surface_deposition_flux_mol_m2_s,
    _segment_species_partial_pressures_pa,
    _series_resistance_deposition_flux_mol_m2_s,
    _sticking_reactivity_class,
    _wall_deposition_driving_pressure_pa,
    duct_axial_profile_from_surface_diagnostic,
)
from tests.studio_pin_support import sio_pin_values, sio_wall_report_at_temperature
from simulator.state import EvaporationFlux, MeltState, PipeSegment


def _dalton_partial_pa(
    *,
    inlet_partial_mbar: float,
    total_mbar: float,
    rate_kg_hr: float,
    remaining_kg_hr: float,
) -> float:
    """Partial pressure after upstream capture, on the persisting carrier.

    y_i,0 = p_i,0/P and r = m_remaining/m_inlet. The mass ratio is the
    molar-flow ratio for one species. y_c = 1 - y_i,0, so
    y_i = (y_i,0 * r) / (y_c + y_i,0 * r) and p_i = y_i * P.
    r <= 0 leaves no vapour. mbar/mbar cancels; total_mbar * 100 is Pa.
    """

    if remaining_kg_hr <= 0.0 or rate_kg_hr <= 0.0:
        return 0.0
    remaining_ratio = remaining_kg_hr / rate_kg_hr
    inlet_mole_fraction = inlet_partial_mbar / total_mbar
    carrier_mole_fraction = 1.0 - inlet_mole_fraction
    denominator = (
        carrier_mole_fraction + inlet_mole_fraction * remaining_ratio
    )
    if denominator <= 0.0:
        return 0.0
    return (
        total_mbar
        * 100.0
        * (inlet_mole_fraction * remaining_ratio)
        / denominator
    )


def _cr_remaining_at_lab_wall_kg(result, rate_kg_hr: float, wall_index: int) -> float:
    """Cr still flowing at wall_N.

    Lab segments bind to stage 1. Captures with stage_number < 1, then
    earlier walls on that stage, have already left the stream.
    """

    captured = 0.0
    for identity, species_kg in result.capture_kg_by_stage_identity.items():
        if int(identity[0]) < 1:
            captured += float(species_kg.get("Cr", 0.0))
    deposits = result.wall_deposit_by_segment_species
    for index in range(1, wall_index):
        captured += float(deposits.get(f"wall_{index}", {}).get("Cr", 0.0))
    return max(0.0, rate_kg_hr - captured)


@lru_cache(maxsize=None)
def _report_at_wall_T(
    liner_temperature_c: float,
) -> tuple[dict[str, Any], dict[str, Any], float, int]:
    rollback_sio_credit_kg: list[float] = []
    rollback_transition_count = 0
    original_dispatch = BuiltinCondensationRouteProvider.dispatch

    def capture_rollback_credits(provider, request):
        nonlocal rollback_transition_count
        result = original_dispatch(provider, request)
        rollback_accounts = [
            account
            for account, diagnostic in result.diagnostic.get(
                "wall_reaction_diagnostics_by_account", {}
            ).items()
            if diagnostic.get("materialization_adjustment")
            == "rollback_coupled_reaction_to_unchanged_arrival"
        ]
        if rollback_accounts:
            assert result.transition is not None
            rollback_transition_count += len(rollback_accounts)
            sio_molar_mass_kg_per_mol = resolve_species_formula(
                "SiO", request.account_view.species_formula_registry
            ).molar_mass_kg_per_mol()
            for account in rollback_accounts:
                credited_sio_mol = float(
                    result.transition.credits.get(account, {}).get("SiO", 0.0)
                )
                # Route transition credits are mol; project them to the kg
                # reported from the wall-deposit ledger account.
                rollback_sio_credit_kg.append(
                    credited_sio_mol * sio_molar_mass_kg_per_mol
                )
        return result

    with patch.object(
        BuiltinCondensationRouteProvider,
        "dispatch",
        new=capture_rollback_credits,
    ):
        report, diagnostics = sio_wall_report_at_temperature(
            liner_temperature_c
        )
    return (
        report,
        diagnostics,
        sum(rollback_sio_credit_kg),
        rollback_transition_count,
    )


def _sio_wall_product_deposit_kg(liner_temperature_c: float) -> float:
    report, _, rollback_sio_credit_kg, rollback_transition_count = (
        _report_at_wall_T(liner_temperature_c)
    )
    values = sio_pin_values(report)
    # Car 1 round 3 diagnosis (docs-private/research/2026-10-28-car1/car1-r3.md):
    # a sub-floor coupled wall reaction rolls back to unchanged arrival and
    # credits raw SiO to the cool wall, which is physically plausible below
    # about 850 C. Account for the SiO on the named rollback transitions.
    assert values["wall_SiO_kg"] == pytest.approx(
        rollback_sio_credit_kg,
        rel=1e-9,
        abs=1e-24,
    )
    if rollback_transition_count == 0:
        assert values["wall_SiO_kg"] == pytest.approx(0.0, abs=1e-24)
    return values["sio_wall_deposit_kg"]


def test_wall_deposit_is_rebaselined_after_corrected_hkl_mass_flux():
    # b-732: this wall-deposition pin explicitly exercises the unavailable
    # MAGEMin path. Host auto-detection otherwise changes redox capacity via
    # projected liquidus bounds (918.75--1370.3125 C with the lunar config)
    # versus the Kress-floor fallback, shifting the wall product by 1.34e-5
    # relative. Neither path calls the alphaMELTS vapour fallback (b-729).
    _report_at_wall_T.cache_clear()
    # Post 2026-05-20 Antoine refit: builtin SiO P_sat dropped ~4700x to the
    # VapoRock-consistent value, so the 1050 C cold-liner deposit fell from
    # 1.05348872049e-2 kg to 2.24808480214e-06 kg.
    # Post-F3 (Knudsen regime enforcement, 2026-05-27): the band-integration
    # HKL flux in `_condensation_efficiency` now applies `regime_factor(Kn)`
    # consistent with the existing docstring (was a code/doc inconsistency).
    # In viscous regime stage-3 HKL is attenuated → less SiO captured at the
    # stage → MORE SiO reaches the walls. Wall deposit at 1050 C climbed
    # from 2.24808480214e-06 to 1.517228591109e-05 kg (~6.75x).
    # Post-r7 autoreview fix (2026-05-27): the equal-temperature wall-routing
    # fast path used to allocate the wall-deposit candidate across EVERY pipe
    # segment, including segments downstream of the species' designated
    # condenser stage that cannot physically see the vapor. The fix mirrors
    # the mixed-temperature branch's _mixed_temperature_wall_candidate_segments
    # restriction (upstream-only) plus the per-segment supply cap. SiO walls
    # now only credit reachable segments, dropping the 1050 C deposit from
    # 1.517228591109e-05 to 6.589955385e-06 kg (~57% reduction). The
    # over-credited downstream wall deposits route into the terminal vent
    # account instead (mass balance still closes; F1 stage-routing-purity
    # report is now honest about which segments physically collect SiO).
    # The fouling-threshold structure (deposit at 1050 C, none at 1400/1500 C)
    # is unchanged.
    # Post-0.5.0 (2026-05-27) thermo-data refresh (MnO NIST-JANAF +
    # autoreview-r8 vapor-pressure unavailable-path raise): 1 PPM
    # numerical drift on the SiO surface (Mn entry change shifts the
    # _internal_analytical_equilibrium iteration order which alters FP rounding on
    # downstream dict-iterated quantities). 6.589955385e-06 →
    # 6.5899485456e-06 (rel ~1e-6). No physics change; pure FP noise
    # from a documented thermo-table update.
    # Post-0.5.0 viscous-regime mass-transfer (tickler §5 follow-on):
    # Sherwood-number boundary-layer flux (Bird/Stewart/Lightfoot,
    # Sh=3.66 for laminar pipe flow) added as a regime_factor-weighted
    # companion to HKL. In viscous regime (low Kn) the mass-transfer
    # term dominates; the stage-band integration + wall-candidate are
    # both rebalanced. Net effect on the 1050 C cold-liner wall deposit:
    # 6.5899485456e-06 → 6.46501781604e-06 (~−1.9% relative). The
    # released mass redistributes downstream through the train; total
    # SiO budget conserved. The fouling-threshold structure (deposit at
    # 1050 C, none at 1400/1500 C) is unchanged.
    # Pre-0.5.1 autoreview P2 (2026-05-27): the viscous mass-transfer
    # ideal-gas denominator now uses BULK gas T (`self.gas_temperature_C`)
    # instead of the wall surface T -- which overstated the flux in
    # cold-wall scenarios (e.g. 1050 C liner against 1700 C bulk).
    # Net effect: 1050 C wall deposit climbs slightly to
    # 6.7529006436e-06 (~+4.5% vs the prior wall-T-in-denominator
    # value). Direction is physics-honest: at colder walls, gas T no
    # longer enters the denominator, so the flux is no longer
    # under-divided.
    # 0.5.2 Phase A1 (2026-05-27): Chapman-Enskog D_AB replaces the
    # legacy 1e-2 m²/s constant. At the SiO/N2 typical operating
    # point (10 mbar, ~1973 K bulk gas) the proper D_AB ≈ 4.97e-2
    # m²/s -- ~5× higher than the constant. Net effect on the 1050 C
    # cold-liner wall deposit: 6.7529006436e-06 → 6.9806097730e-06
    # (~+3.4% relative). Direction is physics-honest: higher D_AB
    # means more boundary-layer mass-transfer in viscous regime,
    # which is exactly the gap the viscous-MT model was meant to
    # close.
    # 0.5.2 Phase B (2026-05-27): viscous-regime mass transfer
    # replaced with the canonical series-resistance form
    # ``1/k_total = 1/(α_s·k_HKL) + (1−f)/k_MT`` (Bird/Stewart/Lightfoot),
    # and the Sherwood number now scales with the operator's induction
    # stirring power (``Sh_eff = 3.66 · √stir_factor``, Frössling
    # style; ``stir_factor=6`` default at C2A → Sh ≈ 9.0). The codex
    # P0 #1 challenge had flagged the v1 additive blend
    # ``f·J_HKL + (1−f)·J_MT`` as wrong physics in viscous regime
    # (HKL absolute magnitude dominated the blend at 95%); the series
    # form is regime-correct at both limits without a hand-tuned weight
    # curve. The free-molecular branch still degenerates to pure HKL
    # via the ``(1−f)`` boundary-layer weight. Net effect on the 1050 C
    # cold-liner wall deposit: 6.9806097730e-06 → 8.28395539869e-06
    # (~+18.7% relative). Direction is physics-honest: the cold wall's
    # ΔP is large (P_sat ≈ 0) and stir-enhanced k_MT roughly doubles
    # the wall-flux candidate; series resistance keeps the cold wall
    # competitive with the hotter baffle stages (whose driving
    # pressures are smaller due to higher P_sat). The fouling-threshold
    # structure (deposit at 1050 C, none at 1400/1500 C) is unchanged.
    # 0.5.3 Phase A1 (2026-05-28): finite-headspace default-on flip
    # exposes backpressure-floor physics; previously the synthetic
    # no-headspace pO2 floor masked the holdup feedback. The C2A
    # PN2_SWEEP atmosphere now reads the real overhead-gas O2 inventory
    # (vacuum-floor 1e-9 bar) instead of the conductance-ratio derived
    # synthetic O2 partial. Lower commanded pO2 → less SiO suppression
    # via the 1/sqrt(pO2) Ellingham factor → ~2.4x more SiO evolves
    # and proportionally more lands on the 1050 C cold wall. Net
    # effect: 8.28395539869e-06 → 2.0039542334640e-05 (~+142%
    # relative). The fouling-threshold structure (deposit at 1050 C,
    # none at 1400/1500 C) is unchanged — the magnitude rises because
    # the new commanded-pO2 is lower (no synthetic floor), so the SiO
    # supply driving the cold wall is larger.
    # P1-A HKL mass-flux fix (2026-06-04): EVAPORATION_FLUX now projects
    # molar HKL flux to kg with sqrt(M) in the numerator. SiO evolution and
    # downstream wall deposit scale by M_SiO=0.04408:
    # 2.0039542334640e-05 -> 8.82956746206e-07 kg after
    # canonical Si/O atomic weights.
    # 2026-06-14 dense VapoRock pseudo-Antoine refit lifts the fallback
    # SiO wall-deposit baseline to 1.250623477194e-05 kg while preserving
    # the threshold structure.
    # 2026-06-15 NIST pure-component runtime reroute replaces the legacy
    # Si vapor pressure with the grounded sidecar. SiO supply drops, and
    # the 1050 C wall-deposit baseline follows:
    # 1.250623477194e-05 -> 5.35761509103e-06 kg.
    # 2026-06-15 Mn/Ti Alcock/CRC grounding slightly shifts the coupled
    # fallback iteration and updates this trace wall baseline:
    # 5.35761509103e-06 -> 5.35761631701e-06 kg.
    # 2026-06-19 BUG-013: N2 collision diameter grounded to the BSL Table
    # E.1 Lennard-Jones sigma (3.7e-10 -> 3.798e-10 m). The MFP/Knudsen
    # regime_factor drops ~4.9%, but viscous-regime deposition is mass-
    # transfer-dominated, so the wall baseline moves only -0.0015%:
    # 5.35761631701e-06 -> 5.357536728e-06 kg.
    # 2026-06-21 BUG-101: fused-silica SiO alpha_s is now differentiated
    # from the upstream liner proxies and fail-closes at zero because no
    # direct sticking coefficient is cited. The 1050 C cold-wall baseline
    # now excludes that fused-silica segment:
    # 5.357536728e-06 -> 3.58623058352e-06 kg.
    # 2026-06-23 D4: default SiO alpha_s is read from
    # data/literature/vacuum_pyrolysis_sticking.yaml (REF-018/REF-016,
    # 0.04) instead of the legacy by-feel 0.7. This lowers the
    # pressure-isolated capture budget and the 1050 C wall deposit:
    # 3.58623058352e-06 -> 4.6778715958e-07 kg.
    # 2026-06-28 alpha-series source model removes the final stir multiplier
    # and adds gas/melt resistances upstream of deposition. The same cold-wall
    # capture physics sees much less SiO source:
    # 4.6778715958e-07 -> 8.21353261008e-09 kg.
    # 2026-06-30 cold-wall SiO condensation uses the Pound 1972 unity
    # high-supersaturation gate below the evaporation-Arrhenius validity floor.
    # Hot-wall capture remains on the Wetzel/Gail Arrhenius.
    # 2026-07-01 C4b stores wall SiO as physical products instead of a SiO
    # proxy. The 1050 C case drops because same-run Mg consumes some SiO2 into
    # MgO; the hot-wall cases retain the same Si+SiO2 mass to rounding.
    # 2026-07-02 SSO-R ch2c evaporative-coupling ripple: +0.14% at 1050 C
    # (fO2 trajectory shift through the coupled route). Correction-class.
    # 2026-07-06 CF-3 constant gamma*X alkali activity lowers Na/K vapor
    # backpressure, moving the coupled SiO wall pins without changing the
    # fouling-threshold structure.
    # 2026-07-11 0.5.10 E-MOVE: phase-basis/two-rail vapor plus K/S fO2 and
    # alkali-path changes lower the coupled wall-product pins.
    # 2026-07-12 accounting-closure rebaseline: e73fde5 replaced the
    # dimensionally invalid capture efficiency with the direct per-segment
    # wall budget J * A * M * 3600, capped by available supply. Recomputed on
    # combined main; attribution: docs-private/reviews/2026-07-11-wave08/
    # runtime-golden-attribution.md.
    # 2026-07-12 wave-10 wall-flux closeout: the area-integrated wall-flux
    # contract is now restored end-to-end after the process-condensation fold,
    # and wave-11's request-shape audit fix is in main. Two-pass probe:
    # docs-private/research/2026-07-12-pin-final/reconcile_run{1,2}.json.
    # 2026-07-17 t-159/t-160/t-260: executable recompute after corrected
    # transport composition and wall-capture accounting.
    # 2026-07-29 t-475: executable recompute after segment-local partial
    # pressure includes upstream baffle and wall capture.
    # 2026-08-01 REPIN round 4 (SC-109): causal commit 228927d closed the C2A
    # soft-endpoint fail-open (affirmative flux arming with typed refusal).
    # Pre-fix the soft endpoint could complete campaigns BEFORE flux ever
    # armed; post-fix campaigns run their full extraction window and evolve
    # ~8x more SiO, so the 1050 C cold-liner wall Si+SiO2 deposit scales with
    # the longer-campaign supply (5.134e-7 -> 4.439e-6, ~8.65x). Authority:
    # ~/Repos/rps-adjudicate/m2-bisect.md — drift at 228927d, bit-identical
    # across the whole VR range. Old pin encoded the premature-completion bug.
    # Regenerated at tip d13f597 from build_sio_yield_report; fouling
    # threshold structure (deposit at 1050 C, none at 1400/1500 C) holds.
    # regenerated 2026-08-02 under REPAIRED MAGEMin config per the train13
    # adjudication; prior value was generated against the broken-liquidus job
    # tree (4.439448640582e-06). docs-private/research/2026-08-02-train13-adjudication.md
    # Rebaselined on the shipping tree after f7bcbf79 removed fabricated
    # stage pressure and 090d0481/a34318c debited live SiO2(g) from the same
    # SiO2 pool. The wall budget closes within its guard on this contract.
    # 2026-09-22 Chapman-Enskog prefactor: 0.00266 (bar form) with P in atm
    # overstated D_AB by 1.216%. SiO/N2 at 1973.15 K and 1000 Pa moves
    # 0.0496927555 -> 0.0490955656 m^2/s. The 1050 C cold-liner Si+SiO2
    # deposit follows: 8.452523682217e-06 -> 8.191796266986e-06 (−3.085%).
    # 2026-09-25 b-573 projected-bulk freeze-gate re-grounding: this helper's
    # lunar 24-hour report now uses the projected 918.75--1370.3125 C bounds
    # after the 0.308801 wt% MnO+P2O5 predict-and-flag drop, instead of the
    # green Kress-floor step.  The derivation is C_m_effective = C_m_full * F,
    # delta_ln(fO2) = net_O2_equivalent_mol / C_m_effective, then the corrected
    # wall route integrates the resulting Si/SiO2 flux as J * A * M * 3600,
    # capped by available supply.  Re-grounding that executable chain moves
    # the 1050 C product deposit, without changing the 1400/1500 C threshold
    # zeros; this is a physics-derived pin, not a tuning adjustment.
    # b-732: fixed unavailable-MAGEMin scenario. The default report with real
    # MAGEMin yields 8.191905995448e-06 kg through its liquid-fraction/redox
    # inputs; this wall-step pin now passes with either engine config.
    # 2026-10-13 b-850 round 2: parent-oxide activity for the four alkali
    # dimers changes the melt activity and the small SiO/SiO2 wall budget:
    # 8.191796266986e-06 -> 8.191792965091e-06 kg.
    # 2026-10-15 b-894 r4: r3's O2 exchange clamp shifts melt fO2 and SiO wall flux.
    try:
        # t-1217: direct wall capture without the aggregate regularizer raises
        # the cold-wall deposit. The subsequent source-preservation fix keeps
        # refused capture parcels in flow. Dalton dilution then uses
        # p_SiO = P_total * n_SiO / (n_carrier + sum(n_vapor)); mol/mol is
        # dimensionless and an absent parcel contributes zero to the sum.
        # Reverting only _route to its pre-21f065338 version recovers the old
        # 8.428322859789999e-06 kg pin; preserving flow gives the measured value below.
        # With c679673f5/85fedcb8e band-integrated capture across collector
        # and saturation thresholds, the unavailable-MAGEMin run measured
        # 5.12945178146e-06 kg at 1050 C under the Psat = 0 backstop.
        # b-1188 removes the Psat = 0 backstop. Re-running this unavailable-
        # MAGEMin report deposits 0 kg of wall Si+SiO2 at 1050 C. The trace
        # was not a supersaturated wall-law capture.
        # b-1338: the hour's own O2 reaches the wall (1.4e-3 to 3.2e-3 Pa)
        # and opens SiO + 1/2 O2 -> SiO2 with P_sat 3e-10 Pa, far under the
        # 1.1e-4 Pa SiO. Without O2 the disproportionation needs 1.1 Pa.
        assert _sio_wall_product_deposit_kg(1050.0) == pytest.approx(
            1.20193811647e-06, rel=1e-9
        )
        assert _sio_wall_product_deposit_kg(1400.0) == pytest.approx(
            0.0, rel=1e-9
        )
        assert _sio_wall_product_deposit_kg(1500.0) == pytest.approx(
            0.0, rel=1e-9
        )
    finally:
        _report_at_wall_T.cache_clear()


def test_hot_wall_sio_reactive_deposit_uses_product_psat_floor():
    wall_T_K = 1700.0 + 273.15
    alpha_s = 0.04

    # Unknown O2 uses the conservative disproportionation pressure.
    from simulator.vapour_rail.wall_saturation import resolve_wall_saturation
    resolved = resolve_wall_saturation(
        condensation_module._species_vapor_data("SiO"), species_id="SiO", T_K=wall_T_K,
    )
    assert resolved.reaction_id == "disproportionation"
    assert resolved.notices == ("wall_pO2_unknown_pO2_free_route_used",)
    sio_psat_pa, refused = condensation_module._try_antoine_psat_pa(
        "SiO", wall_T_K
    )
    assert sio_psat_pa == pytest.approx(resolved.pressure_Pa)
    assert refused is False

    po2_pa = 1.0e-4
    psat = _antoine_psat_pa("SiO", wall_T_K, wall_pO2_Pa=po2_pa)
    assert psat is not None and psat > 0.0
    # One pascal is below this wall law. Supersaturation is a multiple of Psat.
    p_local_pa = psat * 4.0
    undersaturated = _hkl_surface_deposition_flux_mol_m2_s(
        "SiO",
        P_local_pa=psat * 0.5,
        T_surface_K=wall_T_K,
        alpha_s=alpha_s,
        wall_pO2_Pa=po2_pa,
    )
    assert undersaturated == 0.0
    driving = p_local_pa - psat
    expected_hkl = alpha_s * _hkl_impingement_flux_mol_m2_s(
        "SiO",
        driving,
        wall_T_K,
    )
    hkl_flux = _hkl_surface_deposition_flux_mol_m2_s(
        "SiO",
        P_local_pa=p_local_pa,
        T_surface_K=wall_T_K,
        alpha_s=alpha_s,
        wall_pO2_Pa=po2_pa,
    )
    series_flux = _series_resistance_deposition_flux_mol_m2_s(
        "SiO",
        P_local_pa=p_local_pa,
        T_surface_K=wall_T_K,
        alpha_s=alpha_s,
        regime_factor=1.0,
        wall_pO2_Pa=po2_pa,
    )

    assert hkl_flux == pytest.approx(expected_hkl)
    assert series_flux == pytest.approx(expected_hkl)
    assert hkl_flux > 0.0
    assert hkl_flux < alpha_s * _hkl_impingement_flux_mol_m2_s(
        "SiO", p_local_pa, wall_T_K,
    )


@pytest.mark.parametrize(
    ("pressure_pa", "temperature_K"),
    [
        (float("nan"), 1700.0),
        (float("inf"), 1700.0),
        (1.0, float("nan")),
        (1.0, float("inf")),
    ],
)
def test_hkl_impingement_flux_nonfinite_inputs_fail_closed(
    pressure_pa: float,
    temperature_K: float,
) -> None:
    assert _hkl_impingement_flux_mol_m2_s(
        "Na",
        pressure_pa,
        temperature_K,
    ) == pytest.approx(0.0)


def test_hot_wall_na_physisorber_reevaporates_against_own_psat():
    wall_T_K = 1700.0 + 273.15
    p_local_pa = 1.0

    na_psat_pa = _antoine_psat_pa("Na", wall_T_K)
    assert na_psat_pa is not None and na_psat_pa > p_local_pa

    assert _hkl_surface_deposition_flux_mol_m2_s(
        "Na",
        P_local_pa=p_local_pa,
        T_surface_K=wall_T_K,
        alpha_s=1.0,
    ) == 0.0
    assert _series_resistance_deposition_flux_mol_m2_s(
        "Na",
        P_local_pa=p_local_pa,
        T_surface_K=wall_T_K,
        alpha_s=1.0,
        regime_factor=1.0,
    ) == 0.0


def test_flowing_species_partial_pressure_limits() -> None:
    one_mol_per_hour = {
        species: resolve_species_formula(species).molar_mass_kg_per_mol()
        for species in ("Na", "Fe")
    }
    equal_mix = _flowing_species_partial_pressures_pa(
        one_mol_per_hour,
        1000.0,
    )
    assert equal_mix == {
        "Na": pytest.approx(500.0),
        "Fe": pytest.approx(500.0),
    }

    dilute_mix = _flowing_species_partial_pressures_pa(
        {
            "Na": one_mol_per_hour["Na"],
            "Fe": one_mol_per_hour["Fe"] * 999.0,
        },
        1000.0,
    )
    assert dilute_mix["Na"] == pytest.approx(1.0)
    assert dilute_mix["Fe"] == pytest.approx(999.0)

    single_species = _flowing_species_partial_pressures_pa(
        {"Na": one_mol_per_hour["Na"]},
        1000.0,
    )
    assert single_species["Na"] == pytest.approx(1000.0)


def test_flowing_species_partial_pressure_above_total_fails_loudly() -> None:
    with pytest.raises(
        ValueError,
        match=r"p_Na=1000\.1 Pa exceeds P_total=1000 Pa",
    ):
        _flowing_species_partial_pressures_pa(
            {},
            1000.0,
            reported_partial_pressures_mbar={"Na": 10.001},
        )
    with pytest.raises(
        ValueError,
        match=r"sum\(p_i\)=1200 Pa exceeds P_total=1000 Pa",
    ):
        _flowing_species_partial_pressures_pa(
            {},
            1000.0,
            reported_partial_pressures_mbar={"Na": 6.0, "K": 6.0},
        )
    with pytest.raises(
        ValueError,
        match=r"p_Na=1e-10 Pa exceeds P_total=0 Pa",
    ):
        _flowing_species_partial_pressures_pa(
            {},
            0.0,
            reported_partial_pressures_mbar={"Na": 1.0e-12},
        )


def test_flowing_species_partial_pressure_roundoff_stays_within_total() -> None:
    total_pressure_pa = 0.029629045024421676
    partial_pressures_pa = [
        0.00039119067308153113,
        0.0018034853466675504,
        0.002556861681469684,
        0.003504972337988251,
        0.003651082803815543,
        0.0037592379978351777,
        0.002594799892332383,
        0.001988376834895455,
        0.003539334888945295,
        0.0007071838835010514,
        0.0019804836598604214,
        0.003152035024029352,
    ]
    normalized = _flowing_species_partial_pressures_pa(
        {},
        total_pressure_pa,
        reported_partial_pressures_mbar={
            f"species_{index}": partial_pressure_pa / 100.0
            for index, partial_pressure_pa in enumerate(partial_pressures_pa)
        },
    )
    assert sum(normalized.values()) <= total_pressure_pa


def test_segment_partial_pressure_tracks_upstream_capture_and_carrier() -> None:
    by_segment = _segment_species_partial_pressures_pa(
        {"Na": 100.0, "Fe": 100.0},
        1000.0,
        {"Na": 1.0, "Fe": 1.0},
        {
            "inlet": {"Na": 1.0, "Fe": 1.0},
            "after_na_capture": {"Na": 0.1, "Fe": 1.0},
        },
    )
    assert by_segment["inlet"] == {
        "Na": pytest.approx(100.0),
        "Fe": pytest.approx(100.0),
    }
    assert by_segment["after_na_capture"]["Na"] == pytest.approx(
        10.0 / 0.91
    )
    assert by_segment["after_na_capture"]["Fe"] == pytest.approx(
        100.0 / 0.91
    )
    assert (
        by_segment["after_na_capture"]["Na"]
        < by_segment["inlet"]["Na"]
    )


def _pipe(name: str, upstream: str, downstream: str) -> PipeSegment:
    return PipeSegment(
        name=name,
        upstream_stage=upstream,
        downstream_stage=downstream,
        wall_temperature_C=1500.0,
        length_m=1.0,
        inner_diameter_m=0.12,
    )


def test_duct_inlet_fraction_and_regime_profile() -> None:
    segments = [
        _pipe("stage_0_to_stage_1", "stage_0", "stage_1"),
        _pipe("stage_1_to_stage_2", "stage_1", "stage_2"),
        _pipe("stage_2_to_stage_3", "stage_2", "stage_3"),
        _pipe("stage_3_to_stage_4", "stage_3", "stage_4"),
    ]
    # Fe ends at stage 1: only the entrance segment is on the duct.
    assert _duct_inlet_fraction("Fe", segments[0], segments) == pytest.approx(0.0)
    assert _duct_inlet_fraction("Fe", segments[1], segments) == pytest.approx(1.0)
    assert _duct_inlet_fraction("Fe", segments[3], segments) == pytest.approx(1.0)
    # SiO ends at stage 3: three entrance faces, then the past-condenser wall.
    assert _duct_inlet_fraction("SiO", segments[0], segments) == pytest.approx(0.0)
    assert _duct_inlet_fraction("SiO", segments[1], segments) == pytest.approx(1.0 / 3.0)
    assert _duct_inlet_fraction("SiO", segments[2], segments) == pytest.approx(2.0 / 3.0)
    assert _duct_inlet_fraction("SiO", segments[3], segments) == pytest.approx(1.0)

    inlet = {"SiO": 100.0, "Fe": 80.0}
    rates = {"SiO": 2.0, "Fe": 1.0}
    profile = {
        "regime": "transitional",
        "sink_pressures_Pa": {"SiO": 4.0, "Fe": 1.0},
    }
    # Half the SiO has already been taken. Transitional uses p^2.
    middle = _apply_duct_axial_partial_profile(
        {"SiO": 100.0, "Fe": 80.0},
        profile=profile,
        segment=segments[1],
        active_segments=segments,
        inlet_partials_pa=inlet,
        inlet_rates_kg_hr=rates,
        flowing_rates_kg_hr={"SiO": 1.0, "Fe": 1.0},
    )
    sio_xi = 1.0 / 3.0
    sio_profile = math.sqrt(100.0 ** 2 + (4.0 ** 2 - 100.0 ** 2) * sio_xi)
    assert middle["SiO"] == pytest.approx(sio_profile * 0.5)
    # Fe is past its condenser, so the profile is the sink, undepleted.
    assert middle["Fe"] == pytest.approx(1.0)
    molecular = _apply_duct_axial_partial_profile(
        {"SiO": 100.0},
        profile={"regime": "free_molecular", "sink_pressures_Pa": {"SiO": 4.0}},
        segment=segments[1],
        active_segments=segments,
        inlet_partials_pa=inlet,
        inlet_rates_kg_hr=rates,
        flowing_rates_kg_hr={"SiO": 2.0},
    )
    assert molecular["SiO"] == pytest.approx(100.0 + (4.0 - 100.0) * sio_xi)
    assert duct_axial_profile_from_surface_diagnostic(
        {"regime": "crown_capture", "sink_pressures_Pa": {"Na": 1.0}}
    ) is None
    assert duct_axial_profile_from_surface_diagnostic(
        {"regime": "carrier_balance", "sink_pressures_Pa": {"SiO": 1.0}}
    ) is None
    assert duct_axial_profile_from_surface_diagnostic(
        {"regime": "viscous", "sink_pressures_Pa": {"SiO": 1.0}}
    )["regime"] == "viscous"


def test_duct_profile_refuses_nonfinite_rate_and_keeps_depleted_zero() -> None:
    segments = [
        _pipe("stage_0_to_stage_1", "stage_0", "stage_1"),
        _pipe("stage_1_to_stage_2", "stage_1", "stage_2"),
        _pipe("stage_2_to_stage_3", "stage_2", "stage_3"),
    ]
    profile = {
        "regime": "free_molecular",
        "sink_pressures_Pa": {"SiO": 4.0},
    }
    inlet = {"SiO": 100.0}
    with pytest.raises(DepositionInputRefusal):
        _apply_duct_axial_partial_profile(
            {"SiO": 100.0},
            profile=profile,
            segment=segments[1],
            active_segments=segments,
            inlet_partials_pa=inlet,
            inlet_rates_kg_hr={"SiO": float("nan")},
            flowing_rates_kg_hr={"SiO": 1.0},
        )
    with pytest.raises(DepositionInputRefusal):
        _apply_duct_axial_partial_profile(
            {"SiO": 100.0},
            profile=profile,
            segment=segments[1],
            active_segments=segments,
            inlet_partials_pa=inlet,
            inlet_rates_kg_hr={"SiO": 2.0},
            flowing_rates_kg_hr={"SiO": float("inf")},
        )
    # Finite arriving rate of 0 is computed depletion. The partial is 0
    # and the function has no flag to raise.
    depleted = _apply_duct_axial_partial_profile(
        {"SiO": 100.0},
        profile=profile,
        segment=segments[1],
        active_segments=segments,
        inlet_partials_pa=inlet,
        inlet_rates_kg_hr={"SiO": 2.0},
        flowing_rates_kg_hr={"SiO": 0.0},
    )
    assert depleted["SiO"] == 0.0


def test_wall_route_uses_local_duct_partial_downstream_of_the_inlet() -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        wall_temperature_C=1500.0,
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Na": 1.0},
        pipe_diameter_m=0.12,
        gas_temperature_C=1500.0,
        campaign_name="C2A",
        carrier_gas="N2",
        # Zero stage area keeps the condensers from taking Na before the
        # duct profile is visible. That same zero is copied onto the pipe
        # as declared_area_m2, which is not a wall. Restore a positive
        # cylindrical area after configure; the stage areas stay zero.
        stage_area_m2_by_stage={
            str(stage.stage_number): 0.0 for stage in model.train.stages
        },
    )
    model.pipe_segments = [
        replace(
            segment,
            declared_area_m2=(
                math.pi * segment.inner_diameter_m * segment.length_m
            ),
        )
        for segment in model.pipe_segments
    ]
    sink_pa = 0.25
    model.duct_axial_partial_profile = {
        "regime": "viscous",
        "sink_pressures_Pa": {"Na": sink_pa},
    }
    result = model.route(
        EvaporationFlux(species_kg_hr={"Na": 1.0}, total_kg_hr=1.0),
        MeltState(temperature_C=1650.0),
    )
    assert result.wall_deposit_by_species.get("Na", 0.0) == pytest.approx(0.0)
    inlet_pa = model.wall_species_partial_pressures_pa["Na"]
    segments = model.active_pipe_segments

    def expected(segment: PipeSegment) -> float:
        upstream = int(str(segment.upstream_stage).removeprefix("stage_"))
        # Na's condenser is stage 4. This count is the ruling, not a call
        # back into the helper under test.
        on_duct = [
            item for item in segments
            if int(str(item.upstream_stage).removeprefix("stage_")) < 4
        ]
        xi = 1.0 if upstream >= 4 else on_duct.index(segment) / len(on_duct)
        return math.sqrt(inlet_pa ** 2 + (sink_pa ** 2 - inlet_pa ** 2) * xi)

    by_segment = model.wall_species_partial_pressures_pa_by_segment
    entrance = by_segment["stage_0_to_stage_1"]["Na"]
    assert entrance == pytest.approx(inlet_pa)
    assert entrance == pytest.approx(expected(segments[0]))
    downstream_name = "stage_1_to_stage_2"
    downstream = by_segment[downstream_name]["Na"]
    downstream_segment = next(
        item for item in segments if item.name == downstream_name
    )
    assert downstream == pytest.approx(expected(downstream_segment))
    assert downstream < inlet_pa
    past = by_segment["stage_4_to_stage_5"]["Na"]
    assert past == pytest.approx(sink_pa)


def test_segment_partial_pressure_uses_pressure_residual_for_zero_carrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Round-trip-surviving literals (Pa→mbar→Pa inside the segment helper):
    # post-flowing sum(p_i)==P while sum(p_i/P)>1 by pure float epsilon — the
    # case the pre-fix `1 - sum(p_i/P)` carrier falsely refused. Verified in
    # docs-private/reviews/2026-08-01-m3/kimi-review.md criterion (c).
    partials = {
        "Na": 619.9382706109708,
        "Fe": 314.92060129461345,
        "K": 65.14112809441582,
    }
    pressure_pa = 1000.0
    inlet_rates = {"Na": 1.0, "Fe": 1.0, "K": 1.0}
    segments = {"inlet": dict(inlet_rates)}

    # Assert on the values the function actually sees after the mbar seam.
    round_tripped = {
        species: (float(partial_pa) / 100.0) * 100.0
        for species, partial_pa in partials.items()
    }
    assert sum(round_tripped.values()) == pressure_pa
    assert sum(value / pressure_pa for value in round_tripped.values()) > 1.0

    # Fixed residual form accepts the zero-carrier / full-vapor case.
    by_segment = _segment_species_partial_pressures_pa(
        partials,
        pressure_pa,
        inlet_rates,
        segments,
    )
    assert sum(by_segment["inlet"].values()) <= pressure_pa
    assert by_segment["inlet"] == pytest.approx(partials)

    # Genuine overfill still refuses (guard lives in _flowing, pre-carrier).
    with pytest.raises(
        ValueError,
        match=r"sum\(p_i\)=1100 Pa exceeds P_total=1000 Pa",
    ):
        _segment_species_partial_pressures_pa(
            {"Na": 600.0, "Fe": 500.0},
            pressure_pa,
            {"Na": 1.0, "Fe": 1.0},
            {"inlet": {"Na": 1.0, "Fe": 1.0}},
        )

    # Prove red-under-reversion by momentary in-memory mutation: reinstall the
    # pre-fix carrier formula `1 - sum(p_i/P)` for one call. That form raises
    # on this same inlet; the residual form (above) does not.
    fixed_fn = condensation_module._segment_species_partial_pressures_pa

    def _reverted_pre_fix_carrier(
        inlet_partial_pressures_pa,
        total_pressure_pa,
        inlet_species_kg_hr,
        species_kg_hr_by_segment,
    ):
        inlet_partials = _flowing_species_partial_pressures_pa(
            {},
            total_pressure_pa,
            reported_partial_pressures_mbar={
                species: float(partial_pressure_pa) / 100.0
                for species, partial_pressure_pa in (
                    inlet_partial_pressures_pa.items()
                )
            },
        )
        pressure = float(total_pressure_pa)
        carrier_mole_fraction = 1.0 - sum(
            partial_pressure_pa / pressure
            for partial_pressure_pa in inlet_partials.values()
        )
        if carrier_mole_fraction < 0.0:
            raise ValueError(
                "wall partial pressure invariant violated: vapor mole "
                "fractions exceed total gas composition"
            )
        return fixed_fn(
            inlet_partial_pressures_pa,
            total_pressure_pa,
            inlet_species_kg_hr,
            species_kg_hr_by_segment,
        )

    monkeypatch.setattr(
        condensation_module,
        "_segment_species_partial_pressures_pa",
        _reverted_pre_fix_carrier,
    )
    with pytest.raises(
        ValueError,
        match="vapor mole fractions exceed total gas composition",
    ):
        condensation_module._segment_species_partial_pressures_pa(
            partials,
            pressure_pa,
            inlet_rates,
            segments,
        )


def test_wall_route_refuses_missing_species_partial_pressure() -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        pipe_diameter_m=0.12,
        gas_temperature_C=1500.0,
        campaign_name="C2A",
        carrier_gas="N2",
    )
    with pytest.raises(
        ValueError,
        match="partial pressures are required.*missing Na",
    ):
        model.route(
            EvaporationFlux(
                species_kg_hr={"Na": 1.0},
                total_kg_hr=1.0,
            ),
            MeltState(temperature_C=1650.0),
        )


def test_wall_route_uses_segment_local_partial_pressure_after_capture() -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Na": 1.0, "Fe": 1.0},
        pipe_diameter_m=0.12,
        gas_temperature_C=1500.0,
        campaign_name="C2A",
        carrier_gas="N2",
        # Keep this wall-depletion test independent of cold-stage Na fits.
        stage_area_m2_by_stage={
            str(stage.stage_number): 1.0 if stage.stage_number in (1, 2, 3, 4) else 0.0
            for stage in model.train.stages
        },
    )
    model.route(
        EvaporationFlux(
            species_kg_hr={"Na": 1.0, "Fe": 1.0},
            total_kg_hr=2.0,
        ),
        MeltState(temperature_C=1650.0),
    )
    sodium_by_segment = [
        partials["Na"]
        for partials in model.wall_species_partial_pressures_pa_by_segment.values()
        if "Na" in partials
    ]
    assert sodium_by_segment
    assert max(sodium_by_segment) <= 1000.0
    # Na remains unsaturated here; removing Fe raises its Dalton fraction.
    inlet_na = model.wall_species_partial_pressures_pa["Na"]
    assert sodium_by_segment[0] == pytest.approx(inlet_na)
    assert max(sodium_by_segment) > inlet_na
    iron_by_segment = [partials["Fe"] for partials in model.wall_species_partial_pressures_pa_by_segment.values()]
    assert min(iron_by_segment) < model.wall_species_partial_pressures_pa["Fe"]
    for segment_name, species_records in (
        model.last_wall_deposition_rate_shadow_candidate.items()
    ):
        sodium_record = species_records.get("Na")
        if sodium_record is None:
            continue
        assert sodium_record["species_partial_pressure_pa"] == pytest.approx(
            model.wall_species_partial_pressures_pa_by_segment[
                segment_name
            ]["Na"]
        )


@pytest.mark.parametrize("rate_kg_hr", [1.0, 2.0, 3.5, 1.0e-9])
@pytest.mark.parametrize("wall_count", [2, 7])
@pytest.mark.parametrize("partial_pressure_mbar", [1.0, 10.0])
@pytest.mark.parametrize("declared_area_m2", [0.5, 1.0])
def test_wall_route_depletes_partial_pressure_after_upstream_wall_capture(
    rate_kg_hr: float,
    wall_count: int,
    partial_pressure_mbar: float,
    declared_area_m2: float,
) -> None:
    model = CondensationModel(CondensationTrain.create_default())
    model.configure_operating_conditions(
        overhead_pressure_mbar=10.0,
        species_partial_pressures_mbar={"Cr": partial_pressure_mbar},
        pipe_diameter_m=0.12,
        gas_temperature_C=500.0,
        campaign_name="C2A",
        carrier_gas="N2",
        stage_area_m2_by_stage={
            str(stage.stage_number): 1.0 for stage in model.train.stages
        },
    )
    liner_material = model.pipe_segments[0].liner_material
    model.pipe_segments = [
        PipeSegment(
            name=name,
            upstream_stage="",
            downstream_stage="",
            wall_temperature_C=500.0,
            length_m=1.0,
            inner_diameter_m=0.12,
            declared_area_m2=declared_area_m2,
            liner_material=liner_material,
        )
        for name in (
            f"wall_{index}" for index in range(1, wall_count + 1)
        )
    ]
    model.lab_geometry = object()

    result = model.route(
        EvaporationFlux(
            species_kg_hr={"Cr": rate_kg_hr},
            total_kg_hr=rate_kg_hr,
        ),
        MeltState(temperature_C=1650.0),
    )

    first_wall_deposit_kg = result.wall_deposit_by_segment_species[
        "wall_1"
    ]["Cr"]
    assert first_wall_deposit_kg > 0.0
    # b1113: Cr is no longer isolated to its harvester. Lab walls bind to
    # stage 1, so the hot duct (stage_number < 1) has already captured.
    # Dalton's fraction at a wall is the flowing mass there, not the inlet.
    # y_i,0 = p_i,0/P, r = m_remaining/m_inlet, y_c = 1-y_i,0,
    # p_i = y_i,0*r / (y_c + y_i,0*r) * P. r = 0 leaves p_i = 0.
    # Pa = mbar * 100. A zero upstream capture recovers the inlet partial.
    for wall_index in (1, 2):
        remaining_kg_hr = _cr_remaining_at_lab_wall_kg(
            result, rate_kg_hr, wall_index,
        )
        assert model.wall_species_partial_pressures_pa_by_segment[
            f"wall_{wall_index}"
        ]["Cr"] == pytest.approx(
            _dalton_partial_pa(
                inlet_partial_mbar=model.wall_species_partial_pressures_pa["Cr"] / 100.0,
                total_mbar=10.0,
                rate_kg_hr=rate_kg_hr,
                remaining_kg_hr=remaining_kg_hr,
            ),
            rel=1.0e-6,
        )


def test_wall_deposition_saturation_and_hot_alkali_limits() -> None:
    saturated_wall_T_K = 1000.0
    saturated_pressure_pa = _antoine_psat_pa("Na", saturated_wall_T_K)
    assert saturated_pressure_pa is not None
    assert _wall_deposition_driving_pressure_pa(
        "Na",
        saturated_pressure_pa,
        saturated_wall_T_K,
    ) == pytest.approx(0.0)

    hot_wall_T_K = 1500.0 + 273.15
    for species in ("Na", "K"):
        assert _antoine_psat_pa(species, hot_wall_T_K) > 1000.0
        assert _series_resistance_deposition_flux_mol_m2_s(
            species,
            P_local_pa=1000.0,
            T_surface_K=hot_wall_T_K,
            alpha_s=1.0,
            regime_factor=1.0,
        ) == pytest.approx(0.0)


def test_missing_wall_reactivity_class_refuses_only_that_route(monkeypatch):
    assert _sticking_reactivity_class("Unobtanium") is None

    diagnostic = {}
    telemetry = {}
    assert _wall_deposition_driving_pressure_pa(
        "Unobtanium",
        P_local_pa=100.0,
        T_surface_K=1000.0,
        vapor_pressure_data={},
        reactive_product_backstop=True,
        antoine_extrapolations=telemetry,
        diagnostic_out=diagnostic,
    ) == 0.0
    assert diagnostic["wall_saturation_pressure_refused"] is True
    assert diagnostic["wall_saturation_pressure_refusal_reason"] == (
        "missing_reactivity_class"
    )
    assert diagnostic["wall_saturation_pressure_refusal_type"] == (
        "MissingReactivityClassRefusal"
    )
    refusal = telemetry["Unobtanium#wall:1000.0"]
    assert refusal["reason"] == "missing_reactivity_class"
    assert refusal["refusal_type"] == "MissingReactivityClassRefusal"

    with pytest.raises(WallSaturationPressureRefusal) as exc_info:
        _wall_deposition_driving_pressure_pa(
            "Unobtanium",
            P_local_pa=100.0,
            T_surface_K=1000.0,
            vapor_pressure_data={},
            reactive_product_backstop=True,
        )
    assert exc_info.value.reason == "missing_reactivity_class"

    monkeypatch.setitem(
        condensation_module.STICKING_DATA["reactivity_class_by_species"],
        "SiO",
        "chemisorbing",
    )
    with pytest.raises(ValueError, match="reactivity_class_by_species.SiO"):
        _hkl_surface_deposition_flux_mol_m2_s(
            "SiO",
            P_local_pa=100.0,
            T_surface_K=1000.0,
            alpha_s=1.0,
        )


def test_stage_scoped_no_reactive_backstop_skips_reactivity_metadata(monkeypatch):
    monkeypatch.delitem(
        condensation_module.STICKING_DATA["reactivity_class_by_species"],
        "SiO",
    )
    assert _hkl_surface_deposition_flux_mol_m2_s(
        "SiO", P_local_pa=1.0, T_surface_K=1700.0 + 273.15,
        alpha_s=1.0, reactive_product_backstop=False,
    ) == 0.0
