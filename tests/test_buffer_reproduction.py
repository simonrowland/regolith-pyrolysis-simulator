"""Tests for the buffer-reproduction checker (benchmarks/buffer_reproduction.py).

Certified against synthetic ground truth in every direction the verdict
vocabulary can go, and — after review 2026-08-22 — with the RESIDUAL SHAPE of
each error type pinned explicitly, because the module's prose originally had
entropy and enthalpy transposed and no test caught it. Real-engine residuals are
findings, deliberately unpinned (instrument before gate).
"""

from __future__ import annotations

import math

import pytest

from benchmarks.buffer_reproduction import (
    ENTROPY_TOLERANCE_J_MOL_K,
    GAS_CONSTANT_J_MOL_K,
    PROVENANCE_RECALL,
    PROVENANCE_VERIFIED,
    PUBLISHED_BUFFERS,
    RESIDUAL_TOLERANCE_DEX,
    buffer_reproduction,
    enthalpy_tolerance_J_mol_O2,
    log10_fo2_from_delta_g,
)
from simulator.oxygen_buffers import frost_buffer_log10_fO2_bar

LN10 = math.log(10.0)
SCALE = LN10 * GAS_CONSTANT_J_MOL_K
ENGINE_WINDOW = (1100.0, 2000.0)

# Frost, B. R. (1991), "Introduction to Oxygen Fugacity and Its Petrologic
# Importance," Reviews in Mineralogy 25, Table 1 (chapter DOI:
# 10.1515/9781501508684-004), gives separate α- and β-quartz FMQ fits.
FROST_QFM_ALPHA_TABLE_1 = (-26455.3, 10.344, 0.092)
FROST_QFM_BETA_TABLE_1 = (-25096.3, 8.735, 0.110)


def _frost_table_1_log10_fO2(
    A_K: float, B: float, C_K_per_bar: float, T_K: float, P_bar: float
) -> float:
    return A_K / T_K + B + C_K_per_bar * (P_bar - 1.0) / T_K


def _exact_fn(buffer_key: str, dH_shift_J: float = 0.0, dS_shift_J: float = 0.0):
    """A delta_g_fn reproducing a published fit, optionally perturbed."""

    pub = PUBLISHED_BUFFERS[buffer_key]
    dH = pub.A_K * SCALE + dH_shift_J
    dS = -pub.B * SCALE + dS_shift_J

    def fn(species: str, T_K: float) -> float:
        return dH - T_K * dS

    return fn


# ---------------------------------------------------------------------------
# Residual SHAPE — the claim the module originally got backwards
# ---------------------------------------------------------------------------

def test_entropy_error_is_a_constant_offset_at_every_temperature():
    """An entropy error must produce the SAME dex residual at every T. Review
    2026-08-22: the module previously described this as growing under
    extrapolation, which is the enthalpy behaviour."""

    shift = 15.0
    pub = PUBLISHED_BUFFERS["NNO"]
    fn = _exact_fn("NNO", dS_shift_J=shift)
    residuals = [
        log10_fo2_from_delta_g(fn("Ni", T), T) - pub.log10_fo2(T)
        for T in (900.0, 1100.0, 1300.0, 1473.0, 2000.0)
    ]
    expected = -shift / SCALE
    for r in residuals:
        assert r == pytest.approx(expected, abs=1e-12)
    assert max(residuals) - min(residuals) == pytest.approx(0.0, abs=1e-12)


def test_enthalpy_error_is_a_decaying_one_over_T_residual():
    """An enthalpy error must SHRINK as temperature rises — the shape the
    module previously attributed to entropy."""

    shift = 15_000.0
    pub = PUBLISHED_BUFFERS["NNO"]
    fn = _exact_fn("NNO", dH_shift_J=shift)
    temps = [900.0, 1100.0, 1300.0, 1473.0, 2000.0]
    residuals = [
        log10_fo2_from_delta_g(fn("Ni", T), T) - pub.log10_fo2(T) for T in temps
    ]
    for T, r in zip(temps, residuals):
        assert r == pytest.approx(shift / (SCALE * T), abs=1e-12)
    assert all(a > b for a, b in zip(residuals, residuals[1:]))


# ---------------------------------------------------------------------------
# Verdict vocabulary
# ---------------------------------------------------------------------------

def test_exact_reproduction_scores_within_tolerance():
    r = buffer_reproduction(
        _exact_fn("NNO"), "NNO", engine_window_K=ENGINE_WINDOW, engine_name="synthetic"
    )
    assert r.verdict == "reproduces_within_tolerance"
    assert r.max_abs_residual_dex < 1e-9
    assert r.implied_dH_J_mol_O2 == pytest.approx(r.published_dH_J_mol_O2, rel=1e-9)
    assert r.implied_dS_J_mol_K_O2 == pytest.approx(r.published_dS_J_mol_K_O2, rel=1e-9)


def test_enthalpy_only_error_is_named_enthalpy():
    r = buffer_reproduction(
        _exact_fn("NNO", dH_shift_J=20_000.0),
        "NNO",
        engine_window_K=ENGINE_WINDOW,
        engine_name="synthetic",
    )
    assert r.verdict == "enthalpy_disagrees"
    assert r.delta_dS_J_mol_K_O2 == pytest.approx(0.0, abs=1e-6)
    assert r.delta_dH_J_mol_O2 == pytest.approx(20_000.0, rel=1e-6)
    assert any("1/T-shaped" in n for n in r.notes)


def test_entropy_only_error_is_named_entropy():
    r = buffer_reproduction(
        _exact_fn("NNO", dS_shift_J=15.0),
        "NNO",
        engine_window_K=ENGINE_WINDOW,
        engine_name="synthetic",
    )
    assert r.verdict == "entropy_disagrees"
    assert any("CONSTANT" in n and "does not decay" in n for n in r.notes)


def test_both_errors_are_named_together():
    r = buffer_reproduction(
        _exact_fn("NNO", dH_shift_J=40_000.0, dS_shift_J=15.0),
        "NNO",
        engine_window_K=ENGINE_WINDOW,
        engine_name="synthetic",
    )
    assert r.verdict == "enthalpy_and_entropy_disagree"


# ---------------------------------------------------------------------------
# Tolerance boundaries — epsilon neighbours on BOTH sides (review P2-3)
# ---------------------------------------------------------------------------

def test_entropy_tolerance_is_derived_not_asserted():
    """The entropy tolerance must equal the entropy error that produces exactly
    the residual tolerance — that is the whole justification."""

    assert ENTROPY_TOLERANCE_J_MOL_K == pytest.approx(
        RESIDUAL_TOLERANCE_DEX * SCALE, rel=1e-12
    )
    assert enthalpy_tolerance_J_mol_O2(1200.0) == pytest.approx(
        RESIDUAL_TOLERANCE_DEX * SCALE * 1200.0, rel=1e-12
    )


def test_epsilon_neighbours_of_the_residual_tolerance():
    """Just inside the residual tolerance reproduces; just outside does not.
    Uses a pure entropy error, whose residual is exactly -dS/(ln10 R) at every
    temperature, so the residual is known in closed form."""

    for factor, expect_reproduces in ((0.99, True), (1.01, False)):
        dS = factor * RESIDUAL_TOLERANCE_DEX * SCALE
        r = buffer_reproduction(
            _exact_fn("NNO", dS_shift_J=-dS),
            "NNO",
            engine_window_K=ENGINE_WINDOW,
            engine_name="synthetic",
        )
        assert r.max_abs_residual_dex == pytest.approx(
            factor * RESIDUAL_TOLERANCE_DEX, rel=1e-9
        )
        assert (r.verdict == "reproduces_within_tolerance") is expect_reproduces


def test_boundary_is_tight_from_both_sides():
    """The pass/fail boundary sits between 0.9999x and 1.0001x of the
    tolerance, i.e. it is the tolerance and not some other number.

    Exact float equality at the boundary is deliberately NOT pinned: the
    residual reaches the tolerance only through a log/exp round trip, so an
    equality assertion would be testing floating-point rounding rather than the
    comparison's semantics (the same trap already met when calibrating the
    Raoultian checker)."""

    for factor, expect_reproduces in ((0.9999, True), (1.0001, False)):
        dS = factor * RESIDUAL_TOLERANCE_DEX * SCALE
        r = buffer_reproduction(
            _exact_fn("NNO", dS_shift_J=-dS),
            "NNO",
            engine_window_K=ENGINE_WINDOW,
            engine_name="synthetic",
        )
        assert (r.verdict == "reproduces_within_tolerance") is expect_reproduces, factor


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

def test_multiphase_buffer_refuses_rather_than_approximating():
    r = buffer_reproduction(
        _exact_fn("NNO"), "QFM", engine_window_K=ENGINE_WINDOW, engine_name="synthetic"
    )
    assert r.verdict == "not_expressible"
    assert r.max_abs_residual_dex is None


def test_disjoint_windows_refuse_rather_than_extrapolate():
    r = buffer_reproduction(
        _exact_fn("IW"), "IW", engine_window_K=(1600.0, 2600.0), engine_name="synthetic"
    )
    assert r.verdict == "not_evaluable"
    assert r.window_K is None
    assert any("extrapolation, not agreement" in n for n in r.notes)


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_engine_output_refuses_instead_of_scoring(bad):
    """Fail-closed (review P2-2): a NaN/inf dG previously produced a typed
    scientific verdict with NaN thermodynamics attached."""

    r = buffer_reproduction(
        lambda species, T_K: bad,
        "NNO",
        engine_window_K=ENGINE_WINDOW,
        engine_name="synthetic",
    )
    assert r.verdict == "not_evaluable"
    assert r.max_abs_residual_dex is None
    assert any("non-finite" in n for n in r.notes)


def test_non_physical_engine_window_raises():
    for bad_window in ((float("nan"), 2000.0), (-100.0, 2000.0), (0.0, 2000.0)):
        with pytest.raises(ValueError):
            buffer_reproduction(_exact_fn("NNO"), "NNO", engine_window_K=bad_window)


def test_too_few_nodes_and_unknown_buffer_raise():
    with pytest.raises(ValueError):
        buffer_reproduction(
            _exact_fn("NNO"), "NNO", engine_window_K=ENGINE_WINDOW, n_nodes=2
        )
    with pytest.raises(ValueError):
        buffer_reproduction(
            _exact_fn("NNO"), "NOT-A-BUFFER", engine_window_K=ENGINE_WINDOW
        )


# ---------------------------------------------------------------------------
# Windows and provenance (review P1-1, P2-4)
# ---------------------------------------------------------------------------

def test_frost_windows_are_the_celsius_bounds_converted():
    """Frost tabulates validity in Celsius; every kelvin bound must be a clean
    C + 273.15. The earlier registry had IW/WM truncated at 1273 K and NNO
    extended to 1573 K, and the NNO error alone flipped a headline verdict."""

    expected_celsius = {
        "IW": (565.0, 1200.0),
        "NNO": (600.0, 1200.0),
        "QFM": (573.0, 1200.0),
        "WM": (565.0, 1200.0),
    }
    for key, (c_lo, c_hi) in expected_celsius.items():
        pub = PUBLISHED_BUFFERS[key]
        assert pub.T_min_K == pytest.approx(c_lo + 273.15, abs=0.01), key
        assert pub.T_max_K == pytest.approx(c_hi + 273.15, abs=0.01), key


def test_window_is_the_intersection_and_is_reported():
    r = buffer_reproduction(
        _exact_fn("IW"), "IW", engine_window_K=(1100.0, 2600.0), engine_name="synthetic"
    )
    assert r.window_K == (1100.0, 1473.15)
    assert r.published_window_K == (838.15, 1473.15)
    assert r.engine_window_K == (1100.0, 2600.0)


def test_every_registered_buffer_carries_provenance_and_pressure_term():
    for key, pub in PUBLISHED_BUFFERS.items():
        assert pub.provenance, key
        assert pub.pressure_coefficient_K_per_bar > 0.0, key
        assert "Table 1" in pub.citation, key


def test_unverified_anchor_would_be_disclosed():
    """The warning fires on anything not primary-verified. Constructed rather
    than relying on a registry entry, so the test keeps working when every
    shipped anchor is verified."""

    from dataclasses import replace

    from benchmarks import buffer_reproduction as mod

    shaky = replace(PUBLISHED_BUFFERS["NNO"], provenance=PROVENANCE_RECALL)
    original = mod.PUBLISHED_BUFFERS["NNO"]
    mod.PUBLISHED_BUFFERS["NNO"] = shaky
    try:
        r = buffer_reproduction(_exact_fn("NNO"), "NNO", engine_window_K=ENGINE_WINDOW)
        assert any("ANCHOR PROVENANCE" in n for n in r.notes)
    finally:
        mod.PUBLISHED_BUFFERS["NNO"] = original
    # a verified anchor stays quiet
    assert PUBLISHED_BUFFERS["NNO"].provenance == PROVENANCE_VERIFIED
    clean = buffer_reproduction(_exact_fn("NNO"), "NNO", engine_window_K=ENGINE_WINDOW)
    assert not any("ANCHOR PROVENANCE" in n for n in clean.notes)


def test_qfm_published_row_matches_the_frost_piecewise_calibration():
    """The registry's beta-quartz row agrees with the Frost piecewise line."""

    from simulator.oxygen_buffers import _qfm_logfo2_frost

    qfm = PUBLISHED_BUFFERS["QFM"]
    for T_K in (1000.0, 1200.0, 1400.0):
        assert qfm.log10_fo2(T_K) == pytest.approx(_qfm_logfo2_frost(T_K, 1.0), abs=1e-9)


def test_frost_qfm_quartz_branches_match_table_one_coefficients():
    # Premise: Frost fits separate QFM lines for α- and β-quartz. Formula:
    # log10(fO2/bar) = A_K/T_K + B + C_K_per_bar*(P_bar - 1)/T_K.
    # Units: T is K, P is bar, and each term is dimensionless. Sanity: the
    # β line at 1200 K and 1 bar gives -12.1785833333.
    for T_K, coefficients in (
        (800.0, FROST_QFM_ALPHA_TABLE_1),
        (1000.0, FROST_QFM_BETA_TABLE_1),
    ):
        expected = _frost_table_1_log10_fO2(*coefficients, T_K, 1.0)
        assert frost_buffer_log10_fO2_bar("QFM", T_K, 1.0) == pytest.approx(
            expected, abs=1e-12
        )


def test_frost_qfm_alpha_beta_transition_and_fit_jump():
    # Frost's transition is T(K) = 846.15 + 0.025*P(bar). The separately
    # fitted lines are discontinuous: beta-minus-alpha is about -0.00295 dex
    # at 1 bar and -0.20501 dex at 10 kbar.
    for P_bar, expected_jump_dex in (
        (1.0, -0.0029492422),
        (10_000.0, -0.2050114948),
    ):
        transition_K = 846.15 + 0.025 * P_bar
        below_K = transition_K - 0.01
        above_K = transition_K + 0.01

        assert frost_buffer_log10_fO2_bar("QFM", below_K, P_bar) == pytest.approx(
            _frost_table_1_log10_fO2(*FROST_QFM_ALPHA_TABLE_1, below_K, P_bar),
            abs=1e-12,
        )
        assert frost_buffer_log10_fO2_bar("QFM", above_K, P_bar) == pytest.approx(
            _frost_table_1_log10_fO2(*FROST_QFM_BETA_TABLE_1, above_K, P_bar),
            abs=1e-12,
        )

        alpha_limit = _frost_table_1_log10_fO2(
            *FROST_QFM_ALPHA_TABLE_1, transition_K, P_bar
        )
        beta_limit = _frost_table_1_log10_fO2(
            *FROST_QFM_BETA_TABLE_1, transition_K, P_bar
        )
        assert beta_limit - alpha_limit == pytest.approx(expected_jump_dex, abs=1e-10)


# ---------------------------------------------------------------------------
# Segmented engine data (review P2-1)
# ---------------------------------------------------------------------------

def test_segment_boundary_inside_window_labels_the_global_fit():
    r = buffer_reproduction(
        _exact_fn("IW"),
        "IW",
        engine_window_K=(1100.0, 2600.0),
        engine_name="synthetic",
        segment_boundaries_K=(1184.0,),
    )
    assert r.global_fit_is_regression_summary is True
    assert len(r.segment_fits) == 2
    assert r.segment_fits[0].T_hi_K == 1184.0
    assert r.segment_fits[1].T_lo_K == 1184.0
    assert any("REGRESSION SUMMARY" in n for n in r.notes)


def test_no_boundary_inside_window_leaves_one_segment_unlabelled():
    r = buffer_reproduction(
        _exact_fn("NNO"),
        "NNO",
        engine_window_K=ENGINE_WINDOW,
        engine_name="synthetic",
        segment_boundaries_K=(1728.0,),  # outside the 1100-1473.15 overlap
    )
    assert r.global_fit_is_regression_summary is False
    assert len(r.segment_fits) == 1


def test_log10_fo2_conversion_matches_hand_calculation():
    """dG = -400 kJ/mol O2 at 1200 K -> -400000/(2.302585*8.314463*1200)."""

    got = log10_fo2_from_delta_g(-400_000.0, 1200.0)
    assert got == pytest.approx(-17.41, abs=0.01)
    # scaling and sign both exercised, not just one constant
    assert log10_fo2_from_delta_g(-800_000.0, 1200.0) == pytest.approx(
        2.0 * got, rel=1e-12
    )
    assert log10_fo2_from_delta_g(+400_000.0, 1200.0) == pytest.approx(-got, rel=1e-12)
    assert log10_fo2_from_delta_g(-400_000.0, 2400.0) == pytest.approx(
        got / 2.0, rel=1e-12
    )


def test_report_serializes_complete_key_set():
    r = buffer_reproduction(
        _exact_fn("NNO"), "NNO", engine_window_K=ENGINE_WINDOW, engine_name="synthetic"
    )
    payload = r.as_dict()
    assert set(payload) == {
        "schema", "engine", "buffer", "species", "citation", "anchor_provenance",
        "window_K", "published_window_K", "engine_window_K", "n_nodes",
        "max_abs_residual_dex", "mean_residual_dex", "residual_span_dex",
        "implied_dH_J_mol_O2", "published_dH_J_mol_O2", "implied_dS_J_mol_K_O2",
        "published_dS_J_mol_K_O2", "delta_dH_J_mol_O2", "delta_dS_J_mol_K_O2",
        "enthalpy_tolerance_J_mol_O2", "global_fit_is_regression_summary",
        "segment_fits", "verdict", "notes",
    }
    assert payload["schema"] == "buffer_reproduction.v2"
    assert payload["window_K"] == [1100.0, 1473.15]


def test_live_ellingham_produces_a_typed_report_smoke():
    """Smoke only: the real table wires up. Residual VALUES are commissioning
    findings and are deliberately not pinned here."""

    from simulator.chemistry import ellingham_thermo as et

    def delta_g(species: str, T_K: float) -> float:
        return et.ellingham_delta_g_kj_per_mol_o2(species, T_K) * 1000.0

    for buffer_key in ("IW", "NNO"):
        species = PUBLISHED_BUFFERS[buffer_key].ellingham_species
        r = buffer_reproduction(
            delta_g,
            buffer_key,
            engine_window_K=et.ellingham_fit_range_K(species),
            engine_name="ellingham_thermo",
            segment_boundaries_K=[
                s.range_K[1] for s in et.ellingham_fit_segments(species)
            ],
        )
        assert r.schema == "buffer_reproduction.v2"
        assert r.verdict in (
            "reproduces_within_tolerance",
            "enthalpy_disagrees",
            "entropy_disagrees",
            "enthalpy_and_entropy_disagree",
            "not_evaluable",
            "not_expressible",
        )


# ---------------------------------------------------------------------------
# NOT-FIXED round (review 2026-08-22): each test below is keyed to the
# reviewer's own measured counterexample against the FIRST repair attempt.
# ---------------------------------------------------------------------------

def test_segment_subfit_route_cannot_publish_nan_thermodynamics():
    """NOT-FIXED #5: the finiteness guard covered the global sampling loop
    only, and the segment sub-fits — added by the same repair — called the
    engine again unguarded. The reviewer produced a passing report carrying
    serialized segment fits with dH=NaN, dS=NaN."""

    good = _exact_fn("IW")

    def nan_at_subfit_node(species, T_K):
        # The lower sub-window [1100, 1184) gets five OPEN-INTERIOR synthesized
        # nodes; none of the three global nodes (1100, 1286.6, 1473.2) lies in
        # this band, so only the sub-fit route reaches it.
        if 1110.0 < T_K < 1180.0:
            return float("nan")
        return good(species, T_K)

    r = buffer_reproduction(
        nan_at_subfit_node,
        "IW",
        engine_window_K=(1100.0, 2600.0),
        engine_name="synthetic",
        n_nodes=3,
        segment_boundaries_K=(1184.0,),
    )
    assert r.verdict == "not_evaluable"
    for sf in r.segment_fits:
        assert math.isfinite(sf.delta_dH_J_mol_O2)
        assert math.isfinite(sf.delta_dS_J_mol_K_O2)


def test_raising_callback_becomes_a_refusal_not_a_crash():
    """NOT-FIXED #5: a callback that raised escaped the function entirely and
    produced no report at all."""

    def boom(species, T_K):
        raise RuntimeError("boom")

    r = buffer_reproduction(
        boom, "NNO", engine_window_K=ENGINE_WINDOW, engine_name="synthetic"
    )
    assert r.verdict == "not_evaluable"
    assert any("boom" in n for n in r.notes)


def test_duplicate_segment_boundaries_do_not_crash():
    """NOT-FIXED #4: duplicates created a zero-width sub-window and crashed
    the fit with `degenerate temperature grid`."""

    r = buffer_reproduction(
        _exact_fn("IW"),
        "IW",
        engine_window_K=(1100.0, 2600.0),
        engine_name="synthetic",
        segment_boundaries_K=(1184.0, 1184.0, 1184.0),
    )
    assert r.verdict != "not_evaluable"
    assert len(r.segment_fits) == 2


def test_subfit_nodes_avoid_the_boundary_on_a_piecewise_engine():
    """NOT-FIXED #4: synthesized sub-fit nodes included both endpoints, so at
    n_nodes<=5 a node sat exactly ON the boundary. Engine segments are
    half-open and select the NEXT segment there, dragging the LOWER sub-fit
    toward the upper segment (measured error 1.9 kJ/mol O2, 1.7 J/mol/K).

    Uses a genuinely PIECEWISE callback — the earlier segment test used one
    unsegmented straight line and therefore could not detect this at all."""

    pub = PUBLISHED_BUFFERS["IW"]
    boundary = 1184.0
    lower_dH, lower_dS = pub.A_K * SCALE - 14_000.0, -pub.B * SCALE + 1.5
    upper_dH, upper_dS = pub.A_K * SCALE - 12_000.0, -pub.B * SCALE + 3.0

    def piecewise(species, T_K):
        # half-open like the real engine: the boundary belongs to the UPPER leg
        if T_K < boundary:
            return lower_dH - T_K * lower_dS
        return upper_dH - T_K * upper_dS

    for n in (3, 4, 5, 13):
        r = buffer_reproduction(
            piecewise,
            "IW",
            engine_window_K=(1100.0, 2600.0),
            engine_name="synthetic",
            n_nodes=n,
            segment_boundaries_K=(boundary,),
        )
        lo_fit = r.segment_fits[0]
        # the lower sub-fit must recover the LOWER leg, uncontaminated
        assert lo_fit.delta_dH_J_mol_O2 == pytest.approx(-14_000.0, abs=1.0), n
        assert lo_fit.delta_dS_J_mol_K_O2 == pytest.approx(1.5, abs=0.01), n


def test_boundary_at_the_window_edge_is_still_contamination():
    """NOT-FIXED #4: a boundary exactly at `hi` was excluded from detection,
    yet the top global node evaluates on the next engine segment. The two
    edges were asymmetric."""

    r = buffer_reproduction(
        _exact_fn("IW"),
        "IW",
        engine_window_K=(1100.0, 1184.0),
        engine_name="synthetic",
        segment_boundaries_K=(1184.0,),
    )
    assert r.window_K == (1100.0, 1184.0)
    assert r.global_fit_is_regression_summary is True


def test_residual_failure_with_both_components_inside_is_not_blamed_on_one():
    """NOT-FIXED #3: when the combined residual failed but NEITHER component
    exceeded its tolerance, the final else still returned `enthalpy_disagrees`
    and emitted no explanation. Reviewer's closed-form case, adapted to the
    cold-end tolerance evaluation."""

    lo = 1100.0
    dH = 0.9 * RESIDUAL_TOLERANCE_DEX * SCALE * lo
    dS = -0.9 * RESIDUAL_TOLERANCE_DEX * SCALE
    r = buffer_reproduction(
        _exact_fn("NNO", dH_shift_J=dH, dS_shift_J=dS),
        "NNO",
        engine_window_K=(lo, 2000.0),
        engine_name="synthetic",
    )
    assert r.max_abs_residual_dex > RESIDUAL_TOLERANCE_DEX
    assert abs(r.delta_dH_J_mol_O2) <= r.enthalpy_tolerance_J_mol_O2
    assert abs(r.delta_dS_J_mol_K_O2) <= ENTROPY_TOLERANCE_J_MOL_K
    assert r.verdict == "disagrees_by_combination"
    assert any("No single coefficient is accountable" in n for n in r.notes)


def test_enthalpy_tolerance_is_evaluated_at_the_cold_end():
    """NOT-FIXED #6: the tolerance was evaluated at the window midpoint, which
    is neither argued nor conservative — the enthalpy term is largest at `lo`."""

    r = buffer_reproduction(
        _exact_fn("NNO"), "NNO", engine_window_K=(1100.0, 1400.0)
    )
    assert r.enthalpy_tolerance_J_mol_O2 == pytest.approx(
        enthalpy_tolerance_J_mol_O2(r.window_K[0]), rel=1e-12
    )


def test_compensating_note_quotes_no_extrapolated_residual():
    """NOT-FIXED #8: the note extrapolated the fitted pair past a phase
    boundary AND past the anchor's validity limit, announcing 0.299 dex where
    the live engine gives 0.177. It must now describe the structure without
    quoting a number outside the compared window, and must name only the
    components actually outside tolerance."""

    lo = 1100.0
    # residual = dH/(S*T) - dS/S, so cancellation needs the SAME sign on both.
    # Entropy 1.1x outside tolerance, enthalpy well inside it, and the two
    # terms subtract to <= 0.19 dex across the window: a PASS carrying one
    # out-of-tolerance component, which is what must trigger the disclosure.
    dS = 1.1 * RESIDUAL_TOLERANCE_DEX * SCALE
    dH = 0.2 * RESIDUAL_TOLERANCE_DEX * SCALE * lo
    r = buffer_reproduction(
        _exact_fn("NNO", dH_shift_J=dH, dS_shift_J=dS),
        "NNO",
        engine_window_K=(lo, 1473.15),
        engine_name="synthetic",
    )
    note = next((n for n in r.notes if "COMPENSATING ERRORS" in n), None)
    assert note is not None
    assert "dex" not in note.split("COMPENSATING ERRORS")[1].split(".")[0]
    # only the component actually outside tolerance may be named
    assert "entropy" in note
    assert "enthalpy" not in note


def test_every_buffer_has_the_expected_provenance_tag():
    """NOT-FIXED #7 coverage gap: the tests asserted only that provenance was
    non-empty, so a silent downgrade would not have been caught."""

    for key in ("IW", "NNO", "QFM", "WM"):
        assert PUBLISHED_BUFFERS[key].provenance == PROVENANCE_VERIFIED, key
