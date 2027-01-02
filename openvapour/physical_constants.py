"""Gas-law constants shared with the simulator."""

from decimal import Decimal

# Fundamental constants (SI 2019 / CODATA exact-derived).
GAS_CONSTANT = 8.31446261815324  # J/(mol K); R = N_A k_B.
# Decimal of that float via str(), so a second digit spelling cannot drift.
# Equal to Decimal("8.31446261815324"). Not the 6-sig or 10-sig floats.
GAS_CONSTANT_DECIMAL = Decimal(str(GAS_CONSTANT))

# GAS_CONSTANT_10SIG: -1.843e-11. condensation, NASA-CEA, pumping, foulants.
GAS_CONSTANT_10SIG = 8.314462618

PA_PER_BAR = 1e5
J_PER_KJ = 1000.0

# Melt-dissociation pO2 envelope for vapor-pressure mass action.
#
# Premise: silicate-melt oxygen fugacity spans near-vacuum reducing floors
# through pure-O2 oxidizing caps. Mass-action p_V ∝ (pO2/pO2_ref)^n applies
# the *physical* melt pO2, not a float-range clamp.
# Algebra: pO2_bar = 10**(fO2_log10_bar). Unit check: bar absolute (not Pa).
# Sanity: air ≈ 0.21 bar; pure O2 = 1 bar; IW @ 1800 K ≈ 1e-8 bar.
# The prior 1e300 upper clamp is a float sentinel, not a melt state: for
# AlO2 (pO2_exp = +0.25), (1e300)^0.25 = 1e75 multiplies a ~1e-8–1e-12 Pa
# unit-ref pressure into ~1e63–1e66 Pa. The 100 bar upper bound
# (fO2_log = +2) marks the upper edge of the melt envelope.
MELT_DISSOCIATION_PO2_MIN_BAR = 1.0e-30
MELT_DISSOCIATION_PO2_MAX_BAR = 100.0
