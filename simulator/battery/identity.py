"""Identity + identity_equal (v2.1 §Exact equality and observable profiles).

Gas-constant policy (b-511)
---------------------------
Two different jobs, two different R values. Do not unify them.

1. **Transcription of a source's own printed column** uses the constant
   that source's era and publisher used. That is a check against the
   page, not a modern-physics evaluation. Per-source constants live on
   the generator that reads that source, never here:

   - NIST-JANAF 4th ed. (Chase 1998, Monograph 9, p. 10 §3.4 table):
     ``JANAF_R_J_PER_MOL_K = 8.31441`` J/(mol·K). The printed
     "Fundamental constants" table lists the molar gas constant as
     ``8.314 41(26)``, Cohen & Taylor 1973 / CODATA 1973. A new JANAF
     table's log Kf identity uses that value.
   - USGS B1544 (Hemingway, Haas & Robinson 1982):
     ``B1544_R_J_PER_MOL_K = 8.3143`` J/(mol·K). B1544 prints no R;
     the value is inherited from the parent compilation USGS B1452
     Table 1 (PDF p. 9 / printed p. 3).
   - USGS B1259 (Robie & Waldbaum 1968), Table 1 (PDF p. 9 /
     printed p. 3): ``B1259_R_CAL = 1.98717`` cal/(mol·K). The
     calorie tables were computed with that constant. Table 1 also
     prints a joule companion ``8.31469 joules``; that figure is
     **not** ``1.98717 × 4.184`` and is not the transcription
     constant for the printed calorie columns. Do not unify them.

   A new source's transcription constant is declared next to that
   source's generator (or loader), with the page locus, and is passed
   explicitly into ``log10K_from_delta_fG_kJ_mol``. It does not belong
   in this module.

2. **Cross-source physics** — identity between observations from
   different sources — uses CODATA / SI 2019 ``R = N_A k_B`` from
   ``simulator.physical_constants.GAS_CONSTANT``. That is
   ``R_J_PER_MOL_K`` below. Engine modules that are not doing a
   page-transcription check should import that leaf; ``simulator.state``
   still carries a six-significant-figure truncation and must not be
   silently unified (it moves pinned flux heads).

Unifying (1) onto (2) is a defect: B1544 corundum at 298.15 K
reproduces printed log Kf 277.203 only with R = 8.3143; CODATA
gives 277.1968 and does not round to the printed value.

Compared axes are quantity-class profiles, never "every field present on
either side". Annotations, engine versions, fO2 channel and buffer labels
never enter equality. fO2 *value* is identity; channel is provenance.

Ambiguity resolutions:
- Identity stores every profile axis as ``State | None``. ``None`` is
  absent-from-storage; equality treats a missing *required* axis as
  ``unknown`` (never equals another hole). A VALUE on an axis the profile
  forbids is ``invalid_identity``, not an override.
- ``p_sat`` vs ``p_reference`` vs ``p_partial`` are distinct quantities.
  Pure ``p_sat`` reservoir must be condensed of the same formula as the
  gas species. ``p_reference`` is unit-endmember Pref (no fictional pot
  composition). ``p_partial`` carries the actual mixture pot.
- Formation quantities require ``reaction`` + ``formation_elements``
  (element → Species with the elemental reference phase).
- Standard pressure is compared only where the quantity needs it. 1 bar
  and 100000 Pa are equal *after* ``bar_to_pa``; they are not guessed
  from a bare ``1``. 1 atm (101325 Pa) stays distinct from 0.1 MPa.
  Thermochemistry applicability is owned by
  ``thermochemistry_identity_axes``; unknown applicable pressures are
  defaulted by the scoring caller and returned as typed decisions. The
  pure-phase adapter may still pass 1 bar to an engine API that requires a
  numeric pressure for quantities independent of p°.
- Decimal comparison is numeric (``Decimal.__eq__``), so ``1e5`` equals
  ``100000``. 1643 K does not equal 1643.15 K; no rounding band.
  ``total_pressure_Pa`` is the exception: an ``ApproxPressure`` compares by
  closed containment (exact versus band) or closed overlap (band versus
  band). Endpoint contact counts. The nominals are not the predicate.
- ``canonicalize_with_recorded_conversion`` applies only the unit helpers
  below (calorie, bar/atm, C→K, per-mol-O2 rescaling). It does not invent
  a ΔfG(p°) rewrite without a recorded Derivation on an Observation.
- No physical-alias table: FeOT vs FeO+Fe2O3 is a mismatch until a
  recorded conversion exists (chunk 2/3). Crystal-system synonyms are
  annotations, not keys.
- ``henrian_solid`` / ``henrian_liquid`` are convention tokens *and*
  ``reference_state.endmember.phase`` is compared, matching M10.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from typing import Any, Callable

from simulator.battery.enums import (
    CONDENSED_PHASES,
    EQUILIBRIUM_FIT_QUANTITIES,
    EXTENSIVE_YIELD_QUANTITIES,
    FUSION_QUANTITIES,
    FORMATION_QUANTITIES,
    KINETIC_YIELD_QUANTITIES,
    MELT_ACTIVITY_QUANTITIES,
    PURE_STANDARD_THERMO,
    VAPORIZATION_ENTHALPIES,
    IdentityEqualKind,
    PerBasis,
    Phase,
    PhaseRole,
    Polymorph,
    PHASE_BASIS_TOKENS,
    PolymorphRejectionKind,
    Quantity,
    RefusalReason,
    StateTag,
    ValenceDenominatorKind,
    ValencePrintedForm,
    ValenceValueForm,
)
from simulator.battery.records import (
    ApproxPressure,
    ApproxPressureRefusal,
    Composition,
    Reaction,
    ReactionTerm,
    Species,
    StandardState,
    State,
    Value,
    as_decimal,
    as_fraction,
    phase_token,
)
from simulator.physical_constants import (
    ATM_PA_DECIMAL,
    BAR_PA_DECIMAL,
    CELSIUS_TO_KELVIN_OFFSET,
    GAS_CONSTANT_DECIMAL,
)
from simulator.reference_data.janaf import formula_composition

# ---------------------------------------------------------------------------
# Unit / standard-state conversion helpers
# Each helper states premise → algebra → unit check → sanity.
# ---------------------------------------------------------------------------

# Premise: the thermochemical calorie is defined as 4.184 J exactly
# (CIPM / ISO 31-4). USBM B689 prints ΔfG as kcal/mol using that calorie,
# not the I.T. calorie (4.1868 J).
# Algebra: 1 kcal_th/mol = 4.184 kJ/mol.
# Unit check: kcal/mol × 4.184 kJ/kcal = kJ/mol.
# Sanity: B689 AgS(g) 298.15 K ΔfG = 80.700 kcal/mol → 337.6488 kJ/mol;
# recomputed log10 Kf = −337.6488 / (R T ln 10) = −59.153, matching the
# printed −59.154 to the 0.001 table grain.
THERMOCHEMICAL_CALORIE_J = Decimal("4.184")

# Premise: 1 bar is defined as 10^5 Pa exactly (IUPAC). JANAF p° = 0.1 MPa
# = 1 bar = 100000 Pa. 1 standard atmosphere is defined as 101325 Pa
# exactly (NASA-CEA condensed records; B689). These are different p°.
# Algebra: P_Pa = P_bar × 100000; P_Pa = P_atm × 101325.
# Unit check: bar × (Pa/bar) = Pa.
# Sanity: 1 bar = 100000 Pa; 1 atm = 101325 Pa; they are not equal.
# A 1 atm vs 1 bar slip in ΔfG is Δn_g RT ln(1.01325) ≈ 0.033 kJ/mol at
# 298 K per mol of gas — inside the 1 kJ/mol independent band, noted, not
# silently corrected by identity_equal.
PA_PER_BAR_DEC = BAR_PA_DECIMAL
PA_PER_ATM_DEC = ATM_PA_DECIMAL
CELSIUS_OFFSET_DEC = Decimal(str(CELSIUS_TO_KELVIN_OFFSET))

# R as used for ΔfG ↔ log10 Kf in *cross-source* identity. CODATA / SI 2019
# R = N_A k_B from physical_constants.GAS_CONSTANT_DECIMAL.
# Source-era transcription constants (JANAF 8.31441, B1544 8.3143,
# B1259 1.98717 cal/(mol·K)) stay on their generators; see this
# module's Gas-constant policy docstring.
# Algebra: log10 Kf = −ΔfG / (R T ln 10), ΔfG in J/mol, T in K.
# Unit check: J/mol / (J/(mol·K) · K) is dimensionless.
# Sanity: ΔfG = 0 → log10 Kf = 0; at 298.15 K, 1 kJ/mol ≈ 0.1752 dex.
# Propagating an energy uncertainty gives σ_logK = σ_ΔG / (R·T·ln 10).
# Unit check: kJ/mol divided by [kJ/(mol·K)]·K is dimensionless (dex).
# B1544's ±1.320 kJ/mol at 298.15 K gives 1.320/(R·T·ln 10) = 0.231 dex.
LN10 = Decimal(str(math.log(10.0)))
R_J_PER_MOL_K = GAS_CONSTANT_DECIMAL
R_KJ_PER_MOL_K = R_J_PER_MOL_K / Decimal("1000")

# Fixed-valence domain for condensed oxide-activity comparison. Roy &
# Navrotsky (1984, J. Am. Ceram. Soc. 67, 606–610,
# doi:10.1111/j.1151-2916.1984.tb19603.x) study charge-balanced AlO2–SiO2
# glasses with Li, Na, K, Mg, Ca, Sr, and Ba; oxygen is the oxide anion.
# Premise: at fixed T and composition, fO2 affects activity through changes
# in multivalent-cation redox state. O'Neill & Eggins (1997, Chem. Geol. 139,
# 21–38, doi:10.1016/S0009-2541(97)00030-2) report fO2-independent activity
# coefficients where Fe, Ni, and Co remain divalent. Algebra: with no
# multivalent cation present, d ln(a)/d ln(fO2) = 0. Inference for this
# closed composition domain: the allowlisted components provide no redox
# channel. Units:
# dimensionless/dimensionless. Limit: an all-fixed-valence system has no
# fO2 activity dependence; any unlisted element keeps fO2 required. Fe, Ti,
# Cr, V, Mn, Ce, Eu, P, S, Ni, Co, Cu, and Zn stay outside this closed list.
FIXED_VALENCE_ELEMENTS = frozenset(
    {"O", "Si", "Al", "Ca", "Mg", "Na", "K", "Li", "Sr", "Ba"}
)

# Pressure threshold for condensed activities only. Premise: at fixed T and
# composition, d ln(a)/dP = ΔV/(RT), so Δlog10(a) = ΔV·ΔP/(RT ln 10).
# Bound |ΔV| by 30 cm³/mol (3e-5 m³/mol), larger than the 24.01 cm³/mol span
# between the 12.66 and 36.67 cm³/mol MgO, CaO, Al2O3, and SiO2 melt
# partial-molar volumes from Courtial & Dingwell (1999, Am. Mineral. 84,
# 465–476, doi:10.2138/am-1999-0401). The smallest scorer decision band is
# log10(1.40) = 0.1461 dex, so 1% is 0.00146 dex. The scored store's lowest
# condensed-activity temperature is 1073 K; therefore
# ΔPmax = 0.00146·ln(10)·R·1073/3e-5 = 999726 Pa = 9.997 bar.
# Unit check: (m³/mol·Pa)/(J/mol) is dimensionless. At the largest known
# activity-bench pressure in the store (101325 Pa = 1.01325 bar), the bound
# gives |Δlog10(a)| = 0.000148 dex, one tenth of the tolerance. Thus unknown
# or at/below-threshold pressure is omitted; known pressure above the limit
# remains required. In the limiting case ΔP → 0, Δlog10(a) → 0. Re-derive if
# the scored activity store gains a lower T.
_MELT_ACTIVITY_PRESSURE_LIMIT_PA = Decimal("999726.4829")
# |ΔV| bound in the derivation above. The dex reported for an approximate
# pressure uses this same bound. It is not a second volume.
_MELT_ACTIVITY_DV_BOUND_M3_PER_MOL = Decimal("3e-5")


def melt_activity_log10_pressure_bound(
    delta_pressure_pa: Decimal, temperature_K: Decimal
) -> Decimal:
    """|Δlog10(a)| = |ΔV|·ΔP / (R T ln 10).

    |ΔV| is the bound that derived the activity pressure limit. ΔP is the
    band width. A non-finite input or a non-positive temperature refuses.
    It does not become a zero shift.
    """

    if (
        not isinstance(delta_pressure_pa, Decimal)
        or not isinstance(temperature_K, Decimal)
        or not delta_pressure_pa.is_finite()
        or not temperature_K.is_finite()
        or delta_pressure_pa < 0
        or temperature_K <= 0
    ):
        raise IdentityRefusal(
            RefusalReason.INVALID_IDENTITY,
            "total_pressure_Pa",
            "activity dex bound needs a non-negative finite ΔP and a positive finite T",
        )
    return (
        _MELT_ACTIVITY_DV_BOUND_M3_PER_MOL
        * delta_pressure_pa
        / (R_J_PER_MOL_K * temperature_K * LN10)
    )

# Per-mol-O2 rescaling.
# Premise: Ellingham / mol-O2 tables report ΔG for the reaction written on
# one mole of O2. A per-mol-species value scales by 1 / |ν_O2|.
# Algebra: ΔG_per_mol_O2 = ΔG_per_mol_species × (1 / |ν_O2|).
# For 2 Ni + O2 → 2 NiO, |ν_O2| = 1 on the mol-O2 write-up and
# |ν_NiO| = 2, so ΔG[kJ/mol O2] = 2 × ΔGf[kJ/mol NiO]. Combined with the
# thermochemical calorie: ΔG[kJ/mol O2] = 2 × 4.184 × ΔGf[kcal/mol NiO].
# Unit check: (kJ/mol-species) × (mol-species / mol-O2) = kJ/mol-O2.
# Sanity: NiO source ΔGf in kcal/mol NiO times 2 × 4.184 recovers the
# catalog mol-O2 rail (see ellingham_thermo.py Ni header).


def kcal_th_to_kJ_per_mol(kcal_per_mol: object) -> Decimal:
    return as_decimal(kcal_per_mol) * THERMOCHEMICAL_CALORIE_J


def bar_to_pa(pressure_bar: object) -> Decimal:
    return as_decimal(pressure_bar) * PA_PER_BAR_DEC


def atm_to_pa(pressure_atm: object) -> Decimal:
    return as_decimal(pressure_atm) * PA_PER_ATM_DEC


def celsius_to_kelvin(temperature_C: object) -> Decimal:
    return as_decimal(temperature_C) + CELSIUS_OFFSET_DEC


def log10K_from_delta_fG_kJ_mol(
    delta_fG_kJ_mol: object,
    T_K: object,
    *,
    gas_constant_J_per_mol_K: object = R_J_PER_MOL_K,
) -> Decimal:
    """log10 Kf = −ΔfG / (R T ln 10) with ΔfG in kJ/mol, T in K."""

    t = as_decimal(T_K)
    if t <= 0:
        raise ValueError("T_K must be positive")
    r_kJ_per_mol_K = as_decimal(gas_constant_J_per_mol_K) / Decimal("1000")
    return -as_decimal(delta_fG_kJ_mol) / (r_kJ_per_mol_K * t * LN10)


def _ideal_gas_ln_pressure_ratio(p_from_Pa: object, p_to_Pa: object) -> Decimal:
    """ln(p_to / p_from). One expression for the ideal-gas pressure ratio."""

    p1 = as_decimal(p_from_Pa)
    p2 = as_decimal(p_to_Pa)
    if p1 <= 0 or p2 <= 0:
        raise ValueError("standard pressures must be positive")
    return Decimal(str(math.log(float(p2 / p1))))


def ideal_gas_entropy_pressure_shift_J_per_mol_K(
    p_from_Pa: object,
    p_to_Pa: object,
) -> Decimal:
    """S°(p_to) − S°(p_from) for one mole of ideal gas.

    Premise: an ideal gas has dS = −R dln p at fixed T.
    Algebra: S°(T, p2) = S°(T, p1) − R ln(p2/p1).
    Units: J/mol/K on both sides; p2/p1 is dimensionless.
    Check: p1 = 1 bar = 100000 Pa, p2 = 1 atm = 101325 Pa gives
    R ln(1.01325) = 8.31446261815324 × 0.0131629865 = 0.1094431594 J/mol/K,
    so S°(1 atm) = S°(1 bar) − 0.1094431594 J/mol/K. p2 = p1 gives zero.
    Cp and ideal-gas H(T)−H(298.15) are pressure-independent and do not
    use this shift. The ΔfG correction is −T Δn_g times this shift.
    """

    return -R_J_PER_MOL_K * _ideal_gas_ln_pressure_ratio(p_from_Pa, p_to_Pa)


_STANDARD_PRESSURE_AMBIGUITY_RELATION = (
    "standard-pressure ambiguity: |RT ln(p_atm/p_bar)|"
)


def standard_pressure_delta_g_kJ_per_mol(
    delta_n_gas: object,
    T_K: object,
    p_from_Pa: object,
    p_to_Pa: object,
) -> Decimal:
    """ΔfG correction for a change of p°: Δn_g RT ln(p_to / p_from).

    Premise: Kp is defined at a stated p°. Changing p° at fixed T shifts
    ΔfG by the gas-count term only.
    Algebra: Δ(ΔG) = Δn_g R T ln(P2/P1) = −T Δn_g ΔS°, with ΔS° from
    ideal_gas_entropy_pressure_shift_J_per_mol_K. R in J/(mol·K),
    result / 1000 → kJ/mol.
    Unit check: (1) · (J/(mol·K)) · K = J/mol.
    Sanity: Δn_g = 1, 298.15 K, 101325/100000 → ≈ 0.033 kJ/mol.
    identity_equal does not apply this unless a Derivation records it.
    """

    # Same factor order as before the shared ln: Δn · R · T · ln(p2/p1).
    ln_ratio = _ideal_gas_ln_pressure_ratio(p_from_Pa, p_to_Pa)
    joule = as_decimal(delta_n_gas) * R_J_PER_MOL_K * as_decimal(T_K) * ln_ratio
    return joule / Decimal("1000")


def o2_coefficient(reaction: Reaction) -> Fraction:
    """Signed O2 stoichiometric coefficient (products positive)."""

    total = Fraction(0)
    for term in reaction.terms:
        if term.species.formula == "O2":
            total += term.coefficient
    return total


def product_coefficient(reaction: Reaction) -> Fraction:
    """Positive coefficient of the single non-O2 product."""

    total = Fraction(0)
    count = 0
    for term in reaction.terms:
        if term.species.formula == "O2":
            continue
        if term.coefficient > 0:
            total += term.coefficient
            count += 1
    if count != 1:
        raise ValueError("rescale requires exactly one non-O2 product species")
    return total


def rescale_energy_per_basis(
    value_kJ: object,
    from_per: PerBasis,
    to_per: PerBasis,
    reaction: Reaction,
) -> Decimal:
    """Rescale a molar energy between mol_species and mol_O2.

    ΔG_per_mol_O2 = ΔG_per_mol_species × |ν_product| / |ν_O2|.
    Does not invent a conversion for other ``per`` tokens.
    """

    if from_per is to_per:
        return as_decimal(value_kJ)
    nu_o2 = abs(o2_coefficient(reaction))
    if nu_o2 == 0:
        raise ValueError("reaction has no O2 term; cannot rescale to/from mol_O2")
    nu_product = abs(product_coefficient(reaction))
    factor = as_decimal(nu_product) / as_decimal(nu_o2)
    if from_per is PerBasis.MOL_SPECIES and to_per is PerBasis.MOL_O2:
        return as_decimal(value_kJ) * factor
    if from_per is PerBasis.MOL_O2 and to_per is PerBasis.MOL_SPECIES:
        return as_decimal(value_kJ) / factor
    raise ValueError(f"no recorded conversion {from_per} → {to_per}")


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

_AXIS_NAMES = (
    "valence_basis",
    "subtype",
    "per",
    "temperature_K",
    "standard_pressure_Pa",
    "reaction",
    "formation_elements",
    "reference_state",
    "reservoir",
    "composition",
    "fO2_Pa",
    "total_pressure_Pa",
    "sweep_gas",
    "exposure",
    "sample_mass_kg",
    "wall",
    "phase_role",
    "counter_phase_role",
)

# These printed axes can be retained on p_partial rows but do not describe the
# measured mixture-pressure comparison. Keep them optional and un-compared.
_P_PARTIAL_UNCOMPARED_AXES = frozenset(
    {"reaction", "reference_state", "reservoir"}
)


@dataclass(frozen=True)
class SweepIdentity:
    species: str
    flow_sccm: State[Decimal]
    partial_pressure_Pa: State[Decimal]


@dataclass(frozen=True)
class Exposure:
    area_m2: State[Decimal]
    duration_s: State[Decimal]
    schedule: State[str] | None = None


@dataclass(frozen=True)
class WallIdentity:
    temperature_K: State[Decimal]
    material: State[str]
    area_m2: State[Decimal] | None = None
    location: State[str] | None = None


@dataclass(frozen=True)
class QuantityProfile:
    required: frozenset[str]
    permitted_not_applicable: frozenset[str]
    exposure_area_required: bool = False


class IdentityRefusal(ValueError):
    """A typed refusal raised while building a closed identity."""

    def __init__(self, reason: RefusalReason, field: str, detail: str) -> None:
        self.reason = reason
        self.field = field
        self.detail = detail
        super().__init__(f"{reason.value}: {field}: {detail}")


@dataclass(frozen=True)
class ValenceBasis:
    numerator_oxidation_states: tuple[int, ...]
    denominator_kind: ValenceDenominatorKind
    denominator_oxidation_state: int | None
    value_form: ValenceValueForm
    printed_form: ValencePrintedForm | None = None
    mass_fraction_basis: tuple[str, str] | None = None

    def _validate_value(self, value: Decimal) -> None:
        if self.value_form is ValenceValueForm.RATIO and value < 0:
            raise IdentityRefusal(
                RefusalReason.INVALID_SOURCE,
                "value",
                f"ratio valence value {value} must be non-negative",
            )

    def _physical_range(self) -> tuple[Decimal, Decimal] | None:
        if self.value_form is ValenceValueForm.FRACTION:
            return Decimal("0"), Decimal("1")
        return None

    def _physical_range_excess(
        self, value: Decimal
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        physical_range = self._physical_range()
        if physical_range is None:
            return None
        lower, upper = physical_range
        if value < lower:
            return lower, upper, lower - value
        if value > upper:
            return lower, upper, value - upper
        return None

    def __post_init__(self) -> None:
        if not isinstance(self.numerator_oxidation_states, tuple) or any(
            type(state) is not int for state in self.numerator_oxidation_states
        ) or len(set(self.numerator_oxidation_states)) != len(
            self.numerator_oxidation_states
        ):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.numerator_oxidation_states",
                "must contain distinct integer oxidation states",
            )
        if not isinstance(self.denominator_kind, ValenceDenominatorKind):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.denominator_kind",
                "must be a closed denominator kind",
            )
        if not isinstance(self.value_form, ValenceValueForm):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.value_form",
                "must be a closed printed value form",
            )
        if self.printed_form is not None and not isinstance(
            self.printed_form, ValencePrintedForm
        ):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.printed_form",
                "must be a closed printed input form",
            )
        if self.printed_form is ValencePrintedForm.MASS_FRACTION_PAIR:
            if (
                not isinstance(self.mass_fraction_basis, tuple)
                or len(self.mass_fraction_basis) != 2
                or any(
                    not isinstance(item, str) or not item.strip()
                    for item in self.mass_fraction_basis
                )
            ):
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "valence_basis.mass_fraction_basis",
                    "must name the basis of both printed mass-fraction cells",
                )
        elif self.mass_fraction_basis is not None:
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.mass_fraction_basis",
                "is only permitted for mass_fraction_pair",
            )
        if (
            not self.numerator_oxidation_states
            and self.value_form is not ValenceValueForm.AVERAGE_OXIDATION_STATE
        ):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.numerator_oxidation_states",
                "must name oxidation states unless the value is an average oxidation state",
            )
        if (
            self.value_form is ValenceValueForm.FRACTION
            and len(self.numerator_oxidation_states) > 1
        ):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.numerator_oxidation_states",
                "a fraction must name exactly one numerator oxidation state",
            )
        if self.denominator_kind is ValenceDenominatorKind.TOTAL_ELEMENT:
            if self.denominator_oxidation_state is not None:
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "valence_basis.denominator_oxidation_state",
                    "must be absent for a total-element denominator",
                )
            if self.value_form not in {
                ValenceValueForm.FRACTION,
                ValenceValueForm.AVERAGE_OXIDATION_STATE,
            }:
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "valence_basis.value_form",
                    "a total-element denominator must use the fraction or average "
                    "oxidation-state form",
                )
            if (
                self.value_form is ValenceValueForm.AVERAGE_OXIDATION_STATE
                and self.numerator_oxidation_states
            ):
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "valence_basis.numerator_oxidation_states",
                    "an average oxidation state has no numerator oxidation states",
                )
        elif type(self.denominator_oxidation_state) is not int:
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.denominator_oxidation_state",
                "must name the denominator oxidation state",
            )
        elif self.value_form is ValenceValueForm.FRACTION:
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.value_form",
                "a fraction must use a total-element denominator",
            )
        elif self.value_form is ValenceValueForm.AVERAGE_OXIDATION_STATE:
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.denominator_kind",
                "an average oxidation state must use a total-element denominator",
            )
        if (
            self.denominator_kind is ValenceDenominatorKind.OXIDATION_STATE
            and self.denominator_oxidation_state in self.numerator_oxidation_states
        ):
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis.denominator_oxidation_state",
                "must differ from numerator oxidation states",
            )


_PRINTED_VALENCE_QUANTITY = re.compile(
    r"(?P<log10>log10_)?(?P<element>[A-Z][a-z]?)(?P<numerator>\d+)"
    r"(?P<numerator_sign>plus|minus)_over_"
    r"(?:(?P<total_kind>total|sum)_(?P<total_element>[A-Z][a-z]?)|"
    r"(?P<denominator_element>[A-Z][a-z]?)(?P<denominator>\d+)"
    r"(?P<denominator_sign>plus|minus))"
)


def _signed_oxidation_state(magnitude: str, sign: str) -> int:
    value = int(magnitude)
    return -value if sign == "minus" else value


def parse_valence_basis(
    raw: str, *, species_formula: str | None = None
) -> ValenceBasis:
    """Parse printed oxidation-state forms without changing their value basis."""

    if raw == ValenceValueForm.AVERAGE_OXIDATION_STATE.value:
        if not species_formula:
            raise IdentityRefusal(
                RefusalReason.INVALID_SOURCE,
                "quantity",
                "average oxidation state requires the identity species formula",
            )
        return ValenceBasis(
            numerator_oxidation_states=(),
            denominator_kind=ValenceDenominatorKind.TOTAL_ELEMENT,
            denominator_oxidation_state=None,
            value_form=ValenceValueForm.AVERAGE_OXIDATION_STATE,
        )
    match = _PRINTED_VALENCE_QUANTITY.fullmatch(raw)
    if match is None:
        raise IdentityRefusal(
            RefusalReason.INVALID_SOURCE,
            "quantity",
            f"malformed valence ratio quantity {raw!r}",
        )
    element = match.group("element")
    denominator_element = (
        match.group("total_element") or match.group("denominator_element")
    )
    if element != denominator_element or (
        species_formula is not None and element != species_formula
    ):
        raise IdentityRefusal(
            RefusalReason.INVALID_SOURCE,
            "quantity",
            f"valence quantity element {element!r} does not match identity species "
            f"{species_formula or denominator_element!r}",
        )
    total_element = match.group("total_kind") is not None
    if total_element and match.group("log10"):
        raise IdentityRefusal(
            RefusalReason.INVALID_SOURCE,
            "quantity",
            "log10 valence quantities must name an oxidation-state denominator",
        )
    if total_element:
        denominator_kind = ValenceDenominatorKind.TOTAL_ELEMENT
        denominator_state = None
        value_form = ValenceValueForm.FRACTION
    else:
        denominator_kind = ValenceDenominatorKind.OXIDATION_STATE
        denominator_state = _signed_oxidation_state(
            match.group("denominator"), match.group("denominator_sign")
        )
        value_form = (
            ValenceValueForm.LOG10_RATIO
            if match.group("log10")
            else ValenceValueForm.RATIO
        )
    numerator_state = _signed_oxidation_state(
        match.group("numerator"), match.group("numerator_sign")
    )
    return ValenceBasis(
        numerator_oxidation_states=(numerator_state,),
        denominator_kind=denominator_kind,
        denominator_oxidation_state=denominator_state,
        value_form=value_form,
    )


@dataclass(frozen=True)
class Identity:
    quantity: State[Quantity] | Quantity
    species: Species | None
    subtype: State[str] | None = None
    per: State[PerBasis] | None = None
    temperature_K: State[Decimal] | None = None
    standard_pressure_Pa: State[Decimal] | None = None
    reaction: State[Reaction] | None = None
    formation_elements: State[tuple[tuple[str, Species], ...]] | None = None
    reference_state: State[StandardState] | None = None
    reservoir: State[Species] | None = None
    composition: State[Composition] | None = None
    fO2_Pa: State[Decimal] | None = None
    total_pressure_Pa: State[Decimal | ApproxPressure] | None = None
    sweep_gas: State[SweepIdentity] | None = None
    exposure: State[Exposure] | None = None
    sample_mass_kg: State[Decimal] | None = None
    wall: State[WallIdentity] | None = None
    valence_basis: State[ValenceBasis] | None = None
    phase_role: State[PhaseRole] | None = None
    counter_phase_role: State[PhaseRole] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.quantity, Quantity):
            object.__setattr__(self, "quantity", State.of(self.quantity))
        elif not isinstance(self.quantity, State):
            raise ValueError(
                f"Identity.quantity must be a Quantity token or State[Quantity], not {self.quantity!r}"
            )
        elif self.quantity.is_value and self.quantity.value not in Quantity:
            raise ValueError(
                f"Identity.quantity must be a closed Quantity token, not {self.quantity.value!r}"
            )
        quantity = self.quantity.value if self.quantity.is_value else None
        if quantity is Quantity.VALENCE_RATIO:
            if (
                not isinstance(self.valence_basis, State)
                or not self.valence_basis.is_value
                or not isinstance(self.valence_basis.value, ValenceBasis)
            ):
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "valence_basis",
                    "is required as a value for valence_ratio",
                )
        elif self.valence_basis is not None:
            raise IdentityRefusal(
                RefusalReason.INVALID_IDENTITY,
                "valence_basis",
                "is only permitted for valence_ratio",
            )
        if self.temperature_K is not None and self.temperature_K.is_value:
            object.__setattr__(
                self,
                "temperature_K",
                State.of(as_decimal(self.temperature_K.value)),
            )
        if (
            self.standard_pressure_Pa is not None
            and self.standard_pressure_Pa.is_value
        ):
            object.__setattr__(
                self,
                "standard_pressure_Pa",
                State(
                    StateTag.VALUE,
                    value=as_decimal(self.standard_pressure_Pa.value),
                    reason=self.standard_pressure_Pa.reason,
                ),
            )
        if self.fO2_Pa is not None and self.fO2_Pa.is_value:
            object.__setattr__(self, "fO2_Pa", State.of(as_decimal(self.fO2_Pa.value)))
        if self.total_pressure_Pa is not None and self.total_pressure_Pa.is_value:
            raw_pressure = self.total_pressure_Pa.value
            if isinstance(raw_pressure, ApproxPressure):
                pass
            elif isinstance(raw_pressure, Value):
                # State.of(point) is the strip this axis used to do. An
                # approximate Value has to arrive as an ApproxPressure.
                detail = (
                    "approximate printed pressure is a band; "
                    "State.of(point) would drop it"
                    if raw_pressure.approximate
                    else "a Value is not an identity pressure"
                )
                raise IdentityRefusal(
                    RefusalReason.INVALID_IDENTITY,
                    "total_pressure_Pa",
                    detail,
                )
            else:
                object.__setattr__(
                    self,
                    "total_pressure_Pa",
                    State.of(as_decimal(raw_pressure)),
                )
        if self.sample_mass_kg is not None and self.sample_mass_kg.is_value:
            object.__setattr__(
                self,
                "sample_mass_kg",
                State.of(as_decimal(self.sample_mass_kg.value)),
            )
        self._coerce_phase_role("phase_role")
        self._coerce_phase_role("counter_phase_role")

    def _coerce_phase_role(self, name: str) -> None:
        state = getattr(self, name)
        if state is None or not isinstance(state, State) or not state.is_value:
            return
        if isinstance(state.value, PhaseRole):
            return
        object.__setattr__(self, name, State.of(PhaseRole(str(state.value))))


class IdentityDecisionKind(str, Enum):
    DEFAULTED = "defaulted"
    REFERENCE_STATE_BY_CONVENTION = "reference_state_by_convention"


@dataclass(frozen=True)
class IdentityEqualDecision:
    axis: str
    kind: IdentityDecisionKind
    detail: str
    assumed_value: str
    original_reason: str
    basis: str


@dataclass(frozen=True)
class IdentityStandardPressureDefault:
    pressure_Pa: Decimal
    basis: str
    detail: str


_STANDARD_PRESSURE_DEFAULT_REASON_PREFIX = "thermochemistry-standard-pressure-default:"
_ENGINE_SELECTED_POLYMORPH_REASON_PREFIX = (
    "thermochemistry-engine-selected-polymorph:"
)


@dataclass(frozen=True)
class ThermochemistryIdentityAxes:
    polymorph_applies: bool
    standard_pressure_applies: bool


@dataclass(frozen=True)
class IdentityEqualOutcome:
    kind: IdentityEqualKind
    fields: tuple[str, ...] = ()
    detail: str = ""
    decisions: tuple[IdentityEqualDecision, ...] = ()

    @property
    def equal(self) -> bool:
        return self.kind is IdentityEqualKind.EQUAL


def _mixture_composition(identity: Identity) -> bool:
    """A printed composition of two or more positive components.

    A single-component phase, including a pure oxide, has no mixture axis.
    A printed zero does not count: it records an absent oxide, not a second
    component. Liquidus, solidus and glass do not use this test; those
    subtypes require composition even when the source leaves it unknown.
    """

    state = identity.composition
    if (
        state is None
        or not state.is_value
        or not isinstance(state.value, Composition)
    ):
        return False
    return sum(1 for _name, amount in state.value.components if amount > 0) >= 2


_THERMOCHEMISTRY_IDENTITY_QUANTITIES = frozenset(
    {
        Quantity.CP,
        Quantity.S,
        Quantity.H_MINUS_H298,
        Quantity.DELTA_FH,
        Quantity.DELTA_FG,
        Quantity.LOG10_KF,
        Quantity.LOG10_K_REACTION,
    }
)


def _thermochemistry_identity_axes_for(
    quantity: Quantity | None,
    phase: Phase | None,
    reaction: Reaction | None = None,
) -> ThermochemistryIdentityAxes | None:
    """One quantity/phase table for thermochemistry identity axes.

    Crystal polymorph is a state key only for a crystalline species. Gas and
    liquid have no polymorph axis, even if an extract left an unknown token
    there. Glass has no crystal polymorph axis either. For pressure, an ideal gas has
    ``(dH/dP)_T = V - T(dV/dT)_P = RT/P - TR/P = 0``; therefore its Cp and
    H-H298 do not depend on p°. Condensed Cp, H-H298, S, and ΔfH use
    ``(dH/dP)_T = V(1 - αT)`` and ``(dS/dP)_T = -Vα``. With
    ``V ≈ 3e-5 m³/mol`` and ``ΔP = 1325 Pa``, the 1 atm/1 bar shifts are at
    most about 0.04 J/mol and 1e-6 J/(mol K), below the printed precision.
    Ideal-gas S and formation Gibbs quantities retain p° because they carry
    the logarithmic gas-standard-state term.
    Formation quantities define their elements in the reference state at T:
    JANAF reads the phase from its printed (ref) schedule, and NASA CEA/internal
    JANAF use the same elemental reference-state convention. An omitted nested
    element polymorph therefore resolves to REFERENCE by convention, not by a
    numerical default.
    """

    if quantity not in _THERMOCHEMISTRY_IDENTITY_QUANTITIES:
        return None
    polymorph_applies = phase is None or phase is Phase.CR
    if quantity in {
        Quantity.CP,
        Quantity.H_MINUS_H298,
        Quantity.DELTA_FH,
    }:
        pressure_applies = False
    elif quantity is Quantity.S:
        pressure_applies = phase in {Phase.G, None}
    elif quantity in {Quantity.DELTA_FG, Quantity.LOG10_KF}:
        pressure_applies = True
    else:  # LOG10_K_REACTION: its reaction, rather than a product species, is key.
        pressure_applies = reaction is None or any(
            phase_token(term.species) in {Phase.G, None}
            for term in reaction.terms
        )
    return ThermochemistryIdentityAxes(
        polymorph_applies=polymorph_applies,
        standard_pressure_applies=pressure_applies,
    )


def thermochemistry_identity_axes(
    identity: Identity,
) -> ThermochemistryIdentityAxes | None:
    """Return identity-axis applicability for an observation's quantity and phase."""

    reaction_state = identity.reaction
    reaction = (
        reaction_state.value
        if reaction_state is not None
        and reaction_state.is_value
        and isinstance(reaction_state.value, Reaction)
        else None
    )
    return _thermochemistry_identity_axes_for(
        quantity_token(identity),
        None if identity.species is None else phase_token(identity.species),
        reaction,
    )


def thermochemistry_prediction_identity(
    identity: Identity,
    default: IdentityStandardPressureDefault | None,
) -> Identity:
    """Give an engine its declared p° when the source left an applicable axis unknown."""

    axes = thermochemistry_identity_axes(identity)
    state = identity.standard_pressure_Pa
    if (
        axes is None
        or not axes.standard_pressure_applies
        or default is None
        or (state is not None and not state.is_unknown)
    ):
        return identity
    return replace(
        identity,
        standard_pressure_Pa=State(
            StateTag.VALUE,
            value=default.pressure_Pa,
            reason=(
                f"{_STANDARD_PRESSURE_DEFAULT_REASON_PREFIX}"
                f"basis={default.basis}; {default.detail}"
            ),
        ),
    )


def _format_enthalpy_increment_subtype(
    reference_temperature_K: Decimal,
    *,
    reference_phase: str | None = None,
    reference_polymorph: str | None = None,
) -> str:
    temperature_text = format(as_decimal(reference_temperature_K).normalize(), "f")
    subtype = f"H(T)-H({temperature_text} K)"
    if reference_phase:
        subtype += f"; reference phase: {reference_phase}"
    if reference_polymorph:
        subtype += f"; reference polymorph: {reference_polymorph}"
    return subtype


_ENTHALPY_INCREMENT_SUBTYPE_RE = re.compile(
    r"^H\(T\)-H\((?P<temperature>\d+(?:\.\d+)?) K\)"
    r"(?:; reference phase: (?P<phase>[^;]+))?"
    r"(?:; reference polymorph: (?P<polymorph>[^;]+))?$"
)


def _parse_enthalpy_increment_subtype(
    subtype: str,
) -> tuple[Decimal, str | None, str | None] | None:
    """Invert ``_format_enthalpy_increment_subtype``.

    Returns the declared reference temperature, phase, and polymorph.
    None when the sentence is not one the formatter writes: the anchor
    is then unknown, not a nearby default.
    """

    if not isinstance(subtype, str):
        return None
    match = _ENTHALPY_INCREMENT_SUBTYPE_RE.fullmatch(subtype)
    if match is None:
        return None
    temperature = as_decimal(match.group("temperature"))
    if not temperature.is_finite() or temperature <= 0:
        return None
    phase = match.group("phase")
    polymorph = match.group("polymorph")
    return (
        temperature,
        None if phase is None else phase.strip(),
        None if polymorph is None else polymorph.strip(),
    )


def profile_for(identity: Identity) -> QuantityProfile:
    """Closed compared-axis profile for the declared quantity.

    Applicability is determined by the quantity and its typed inputs.
    A mixture composition is one of those inputs for transition temperatures
    outside liquidus, solidus and glass, and for heat of fusion. An empty
    composition axis is not treated as required merely because some other
    row filled one. Paired activity comparisons combine both identities'
    profiles below.
    """

    q = quantity_token(identity)
    if q is None:
        return QuantityProfile(required=frozenset(), permitted_not_applicable=frozenset())
    required: set[str] = set()
    permitted_na: set[str] = set()

    def req(*names: str) -> None:
        required.update(names)

    def na(*names: str) -> None:
        permitted_na.update(names)

    # Reaction K uses its complete stoichiometry instead of a species anchor.
    if q is Quantity.LOG10_K_REACTION:
        req("reaction", "temperature_K")
        na(
            "per",
            "formation_elements",
            "reference_state",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reservoir",
            "subtype",
        )
    elif q in FORMATION_QUANTITIES:
        req("per", "temperature_K", "standard_pressure_Pa", "reaction", "formation_elements")
        na(
            "composition",
            "fO2_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reservoir",
            "reference_state",
            "total_pressure_Pa",
            "subtype",
        )
    elif q in EQUILIBRIUM_FIT_QUANTITIES:
        req("temperature_K")
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "subtype",
        )
    elif q in PURE_STANDARD_THERMO:
        req("per", "temperature_K", "standard_pressure_Pa")
        # The axis stays required. identity_equal fills an unstated crystal
        # pressure with assumed_crystal_standard_pressure_Pa before comparing,
        # so census and compile_residual see the same 1 bar the attempt uses.
        # Gas, liquid, glass, and a stated pressure are not filled.
        if q is Quantity.H_MINUS_H298:
            req("subtype")  # reference T lives in subtype
        else:
            na("subtype")
        na(
            "composition",
            "fO2_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reservoir",
            "reference_state",
            "reaction",
            "formation_elements",
            "total_pressure_Pa",
        )
    elif q in FUSION_QUANTITIES:
        req("temperature_K", "subtype")
        # Entropy of fusion stays composition-free. The mixture axis below
        # is heat of fusion only; no entropy row asks for it.
        if q is Quantity.ENTHALPY_OF_FUSION and _mixture_composition(identity):
            req("composition")
        else:
            na("composition")
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
        )
    elif q is Quantity.PARTIAL_MOLAR_ENTHALPY:
        req("per", "temperature_K", "standard_pressure_Pa", "composition", "total_pressure_Pa", "reference_state")
        na("sweep_gas", "exposure", "sample_mass_kg", "wall", "reservoir", "formation_elements", "subtype")
        reaction_state = identity.reaction
        if reaction_state is not None and reaction_state.is_unknown:
            req("fO2_Pa")
            req("reaction")
        elif _reaction_includes_redox(identity):
            req("fO2_Pa")
            req("reaction")
        else:
            na("fO2_Pa", "reaction")
    elif q in VAPORIZATION_ENTHALPIES:
        req("per", "temperature_K", "standard_pressure_Pa", "reaction", "subtype", "reservoir")
        na(
            "composition",
            "fO2_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "formation_elements",
            "reference_state",
            "total_pressure_Pa",
        )
    elif q is Quantity.P_SAT:
        req("temperature_K", "reservoir")
        na(
            "per",
            "standard_pressure_Pa",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reaction",
            "formation_elements",
            "reference_state",
            "subtype",
        )
    elif q is Quantity.P_REFERENCE:
        # Unit endmember Pref: no fictional pot composition.
        req(
            "temperature_K",
            "reservoir",
            "reaction",
            "reference_state",
            "fO2_Pa",
        )
        na(
            "composition",
            "per",
            "standard_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "formation_elements",
            "subtype",
            "total_pressure_Pa",
        )
    elif q is Quantity.P_PARTIAL:
        # A measured gas partial pressure is predicted from T, oxygen, total
        # pressure, and the printed melt. Its reaction, standard state, and
        # pure-reservoir axes are not prediction inputs; do not require them or
        # turn source omissions into stoichiometric assumptions.
        req(
            "temperature_K",
            "fO2_Pa",
            "total_pressure_Pa",
            "composition",
        )
        na(
            "per",
            "standard_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "formation_elements",
            "subtype",
        )
    elif q is Quantity.ACTIVITY_COEFFICIENT_TEMPERATURE_FIT:
        req("per", "reference_state")
        na(
            "temperature_K",
            "standard_pressure_Pa",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reservoir",
            "reaction",
            "formation_elements",
            "subtype",
        )
    elif q in MELT_ACTIVITY_QUANTITIES:
        req(
            "temperature_K",
            "per",
            "reference_state",
            "composition",
        )
        omitted_axes = _melt_activity_uncompared_axes((identity,))
        for axis in ("fO2_Pa", "total_pressure_Pa"):
            if axis not in omitted_axes:
                req(axis)
        if q is Quantity.INTERACTION_PARAMETER:
            req("subtype")
        else:
            na("subtype")
        na(
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
        )
    elif q in KINETIC_YIELD_QUANTITIES:
        req(
            "temperature_K",
            "per",
            "reservoir",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
        )
        if q is Quantity.EVAPORATION_COEFFICIENT_ALPHA:
            req("subtype")
        else:
            na("subtype")
        if q is Quantity.WALL_DEPOSIT_MASS:
            req("wall")
        else:
            na("wall")
        if q in EXTENSIVE_YIELD_QUANTITIES and q is not Quantity.EVAPORATION_COEFFICIENT_ALPHA:
            req("sample_mass_kg")
        else:
            na("sample_mass_kg")
        na("standard_pressure_Pa", "reaction", "formation_elements", "reference_state")
        if q is Quantity.EVAPORATION_RATE:
            # flux per area may omit area from equality only after recorded
            # normalization; sample mass still required for extensive rates.
            pass
    elif q is Quantity.WALL_DEPOSIT_AREAL_RATE:
        req(
            "temperature_K",
            "per",
            "composition",
            "total_pressure_Pa",
            "sweep_gas",
            "wall",
        )
        na(
            "subtype",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "fO2_Pa",
            "exposure",
            "sample_mass_kg",
        )
    elif q is Quantity.TRANSITION_TEMPERATURE:
        req("subtype", "total_pressure_Pa")
        # no duplicate T coordinate
        na("temperature_K")
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
        )
        subtype = ""
        if identity.subtype is not None and identity.subtype.is_value and identity.subtype.value is not None:
            subtype = str(identity.subtype.value)
        # Liquidus, solidus and glass always compare on composition.
        composition = identity.composition
        # Every other subtype keeps a printed mixture. An explicit unknown
        # composition remains a compared axis; absent composition and pure
        # single-component transitions stay not_applicable.
        if subtype in {"solidus", "liquidus", "glass"} or _mixture_composition(
            identity
        ) or (composition is not None and composition.is_unknown):
            req("composition")
        else:
            na("composition")
        na("fO2_Pa")
    elif q in {
        Quantity.RESIDUE_COMPONENT_COMPOSITION,
        Quantity.ELEMENT_RETENTION_RATIO,
    }:
        req(
            "temperature_K",
            "subtype",
            "composition",
            "exposure",
            "total_pressure_Pa",
            "sample_mass_kg",
            "fO2_Pa",
        )
        # Buffered runs carry a printed oxygen value. Vacuum runs explicitly
        # mark the chamber oxygen axis not applicable; the surface pO2 is a
        # later model input, not a substitute identity value.
        # Here area only scales the integrator: experiment_id pins the run, so
        # assumed geometry remains prediction provenance rather than identity.
        na("fO2_Pa")
    elif q is Quantity.EQUILIBRIUM_PHASE_COMPOSITION:
        # Two populations share this token. A closed phase basis is a printed
        # phase-composition row (t-1413). Any other subtype is an equilibrium
        # ratio (Darken–Gurry r, pCO2/pCO) whose composition and pressure
        # axes are not the measured state.
        subtype = (
            str(identity.subtype.value)
            if identity.subtype is not None
            and identity.subtype.is_value
            and identity.subtype.value is not None
            else ""
        )
        if subtype in PHASE_BASIS_TOKENS:
            # Printed total pressure is an input. Marking it not-applicable
            # drops the experiment registry point before the scorer can read it.
            req(
                "temperature_K",
                "subtype",
                "phase_role",
                "composition",
                "fO2_Pa",
                "total_pressure_Pa",
            )
            na(
                "counter_phase_role",
                "per",
                "standard_pressure_Pa",
                "reaction",
                "formation_elements",
                "reference_state",
                "reservoir",
                "sweep_gas",
                "exposure",
                "sample_mass_kg",
                "wall",
            )
        else:
            req("temperature_K", "subtype")
            na(
                "per",
                "standard_pressure_Pa",
                "reaction",
                "formation_elements",
                "reference_state",
                "composition",
                "fO2_Pa",
                "total_pressure_Pa",
                "sweep_gas",
                "exposure",
                "sample_mass_kg",
                "wall",
                "reservoir",
            )
    elif q is Quantity.DISTRIBUTION_RATIO:
        req(
            "temperature_K",
            "subtype",
            "phase_role",
            "counter_phase_role",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
        )
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
        )
    elif q in {Quantity.SULFIDE_CAPACITY, Quantity.CHLORIDE_CAPACITY}:
        req(
            "temperature_K",
            "phase_role",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
        )
        na(
            "subtype",
            "counter_phase_role",
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
        )
    elif q in {
        Quantity.VISCOSITY,
        Quantity.DENSITY,
        Quantity.ELECTRICAL_CONDUCTIVITY,
        Quantity.LIQUIDUS_COMPOSITION,
        Quantity.FE3_FE2_RATIO,
        Quantity.VALENCE_RATIO,
    }:
        req("temperature_K", "total_pressure_Pa", "composition")
        if q in {Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO}:
            req("fO2_Pa")
        else:
            na("fO2_Pa")
        if q is Quantity.VALENCE_RATIO:
            req("valence_basis")
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "reservoir",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "subtype",
        )
    elif q in {Quantity.ION_INTENSITY, Quantity.ION_INTENSITY_RATIO, Quantity.ISOTOPE_DELTA}:
        req("temperature_K", "subtype")
        na(
            "per",
            "standard_pressure_Pa",
            "reaction",
            "formation_elements",
            "reference_state",
            "composition",
            "fO2_Pa",
            "total_pressure_Pa",
            "sweep_gas",
            "exposure",
            "sample_mass_kg",
            "wall",
            "reservoir",
        )
    else:  # pragma: no cover — closed enum
        req("temperature_K")

    thermo_axes = thermochemistry_identity_axes(identity)
    if thermo_axes is not None:
        if thermo_axes.standard_pressure_applies:
            required.add("standard_pressure_Pa")
            permitted_na.discard("standard_pressure_Pa")
        else:
            required.discard("standard_pressure_Pa")
            permitted_na.add("standard_pressure_Pa")

    # Axes neither required nor permitted-n/a are forbidden-as-value.
    return QuantityProfile(
        required=frozenset(required),
        permitted_not_applicable=frozenset(permitted_na),
        exposure_area_required=q in KINETIC_YIELD_QUANTITIES,
    )


def _composition_is_fixed_valence(identity: Identity) -> bool:
    state = identity.composition
    if (
        state is None
        or not state.is_value
        or not isinstance(state.value, Composition)
    ):
        return False
    if (
        state.value.proxy_flag is not None
        or state.value.basis == "sample_catalog_proxy"
    ):
        return False

    present: set[str] = set()
    for name, amount in state.value.components:
        if amount <= 0:
            continue
        parsed = formula_composition(str(name))
        if parsed is None:
            return False
        elements = {element for element, count in parsed if count > 0}
        if not elements or not elements.issubset(FIXED_VALENCE_ELEMENTS):
            return False
        present.update(elements)
    return bool(present)


def _activity_pressure_edge(value: object) -> Decimal:
    """Decimal the activity limit reads. A band uses its high edge.

    The high edge is the most continuum-like pressure in the band. A band
    whose high edge is still at or below the limit is the same omission as
    a decimal at or below the limit. A band that crosses the limit stays
    compared, and the compare is the band test.
    """

    if isinstance(value, ApproxPressure):
        return value.high
    if isinstance(value, Decimal):
        return value
    raise TypeError(
        f"activity pressure must be a Decimal or ApproxPressure, not {type(value)!r}"
    )


def _activity_pressure_above_limit(identity: Identity) -> bool:
    pressure = identity.total_pressure_Pa
    if (
        pressure is None
        or not pressure.is_value
        or pressure.value is None
    ):
        return False
    edge = _activity_pressure_edge(pressure.value)
    return edge.is_finite() and edge > _MELT_ACTIVITY_PRESSURE_LIMIT_PA


def _melt_activity_uncompared_axes(
    identities: tuple[Identity, ...],
) -> frozenset[str]:
    if not identities or any(
        quantity_token(identity) not in MELT_ACTIVITY_QUANTITIES
        for identity in identities
    ):
        return frozenset()

    omitted: set[str] = set()
    if any(identity.phase_role is not None for identity in identities):
        # Preserve the source role for static-equilibrium admission without
        # making it part of the thermodynamic activity comparison.
        omitted.add("phase_role")
    if all(_composition_is_fixed_valence(identity) for identity in identities):
        omitted.add("fO2_Pa")
    pressure_is_nonfinite = any(
        pressure is not None
        and pressure.is_value
        and pressure.value is not None
        and not _activity_pressure_edge(pressure.value).is_finite()
        for pressure in (identity.total_pressure_Pa for identity in identities)
    )
    if not pressure_is_nonfinite and not any(
        _activity_pressure_above_limit(identity) for identity in identities
    ):
        omitted.add("total_pressure_Pa")
    return frozenset(omitted)


def _uncompared_axes_for(identity: Identity) -> frozenset[str]:
    """Return axes that may retain values without becoming comparison keys."""

    axes = set()
    if quantity_token(identity) is Quantity.P_PARTIAL:
        axes.update(_P_PARTIAL_UNCOMPARED_AXES)
    axes.update(_melt_activity_uncompared_axes((identity,)))
    thermo_axes = thermochemistry_identity_axes(identity)
    if thermo_axes is not None and not thermo_axes.standard_pressure_applies:
        axes.add("standard_pressure_Pa")
    return frozenset(axes)


def _comparison_profile(left: Identity, right: Identity) -> QuantityProfile:
    left_profile = profile_for(left)
    right_profile = profile_for(right)
    required = set(left_profile.required | right_profile.required)
    permitted_na = set(
        left_profile.permitted_not_applicable
        & right_profile.permitted_not_applicable
    )
    if quantity_token(left) in MELT_ACTIVITY_QUANTITIES:
        omitted = _melt_activity_uncompared_axes((left, right))
        for axis in ("fO2_Pa", "total_pressure_Pa"):
            if axis in omitted:
                required.discard(axis)
            else:
                required.add(axis)
                permitted_na.discard(axis)
    return QuantityProfile(
        required=frozenset(required),
        permitted_not_applicable=frozenset(permitted_na),
        exposure_area_required=(
            left_profile.exposure_area_required or right_profile.exposure_area_required
        ),
    )


def _reaction_includes_redox(identity: Identity) -> bool:
    reaction_state = identity.reaction
    if reaction_state is None or not reaction_state.is_value or reaction_state.value is None:
        return False
    return any(term.species.formula == "O2" for term in reaction_state.value.terms)


def quantity_token(identity: Identity) -> Quantity | None:
    """Closed Quantity token when the axis is a value; None for unknown / n/a."""

    q = identity.quantity
    if isinstance(q, Quantity):
        return q
    if isinstance(q, State) and q.is_value:
        return q.value
    return None


def assumed_crystal_standard_pressure_Pa(identity: Identity) -> Decimal | None:
    """Return the pure-phase adapter's required numeric pressure for a hole.

    The 1 bar value is an engine-call argument, not an identity default:
    crystal Cp, H-H298, and S are pressure-independent to printed precision.
    ``thermochemistry_identity_axes`` owns whether pressure is comparable.

    Gas, liquid, and glass return None. Liquid and glass are in
    ``CONDENSED_PHASES``, but the pure-phase engines are crystal-only and
    refuse them before any 1 bar call. A stated pressure, including a
    stated pressure other than 1 bar, also returns None: the caller
    compares or passes that pressure through. Formation and vapour
    quantities are not in ``PURE_STANDARD_THERMO``, so an unstated
    pressure there stays unknown.
    """

    if quantity_token(identity) not in PURE_STANDARD_THERMO:
        return None
    if phase_token(identity.species) is not Phase.CR:
        return None
    state = identity.standard_pressure_Pa
    if state is None or (isinstance(state, State) and state.is_unknown):
        return PA_PER_BAR_DEC
    return None


def assumed_gas_entropy_standard_pressure_Pa(identity: Identity) -> Decimal | None:
    """Engine-adapter fallback of 1 bar for an unlocated gas entropy pressure.

    NASA CEA 9 reports gas entropy at 1 bar. Score compilation supplies a
    source-convention pressure to the engine when it is known, and identity
    comparison consumes that located candidate state with a typed decision.
    This adapter fallback is for direct engine attempts without that context.
    A stated pressure, or a different quantity or phase, passes through.
    """

    if quantity_token(identity) is not Quantity.S:
        return None
    if phase_token(identity.species) is not Phase.G:
        return None
    state = identity.standard_pressure_Pa
    if state is None or (isinstance(state, State) and state.is_unknown):
        return PA_PER_BAR_DEC
    return None


def _is_elemental_reference_species(species: Species) -> bool:
    """Whether a crystalline formula is one neutral element, including molecules."""

    composition = formula_composition(species.formula)
    if composition is None or len(composition) != 1:
        return False
    charge = _charge_state(species)
    return charge.is_value and charge.value == 0


def _axis_state(identity: Identity, name: str) -> State[Any] | None:
    return getattr(identity, name)


def _phase_state(species: Species) -> State[Phase]:
    phase = species.phase
    if isinstance(phase, State):
        return phase
    return State.of(phase)


def _charge_state(species: Species) -> State[int]:
    charge = species.charge
    if isinstance(charge, State):
        return charge
    if isinstance(charge, int) and not isinstance(charge, bool):
        return State.of(charge)
    return State.of(0)


def _species_equal(
    a: Species,
    b: Species,
    *,
    allow_unknown_phase: bool = False,
    allow_unknown_polymorph: bool = False,
    formation_reference_polymorph: bool = False,
    thermochemistry_quantity: Quantity | None = None,
) -> IdentityEqualOutcome:
    fields: list[str] = []
    unknown: list[str] = []
    decisions: list[IdentityEqualDecision] = []
    if a.formula != b.formula:
        fields.append("species.formula")
    phase_cmp = _state_compare(
        "species.phase", _phase_state(a), _phase_state(b), required=True
    )
    if (
        phase_cmp.kind is IdentityEqualKind.IDENTITY_UNKNOWN
        and not allow_unknown_phase
    ):
        unknown.append("species.phase")
    elif phase_cmp.kind is IdentityEqualKind.IDENTITY_MISMATCH:
        fields.append("species.phase")
    elif phase_cmp.kind is IdentityEqualKind.INVALID_IDENTITY:
        return phase_cmp
    charge_cmp = _state_compare(
        "species.charge", _charge_state(a), _charge_state(b), required=True
    )
    if charge_cmp.kind is IdentityEqualKind.IDENTITY_UNKNOWN:
        unknown.append("species.charge")
    elif charge_cmp.kind is IdentityEqualKind.IDENTITY_MISMATCH:
        fields.append("species.charge")
    elif charge_cmp.kind is IdentityEqualKind.INVALID_IDENTITY:
        return charge_cmp
    if fields:
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_MISMATCH, tuple(fields)
        )
    a_token = phase_token(a)
    thermo_axes = _thermochemistry_identity_axes_for(
        thermochemistry_quantity, a_token
    )
    if thermo_axes is None:
        left_poly_unknown = a.polymorph is None or a.polymorph.is_unknown
        poly = _state_compare(
            "species.polymorph",
            a.polymorph,
            b.polymorph,
            required=a_token is Phase.CR,
        )
        both_polymorphs_unspecified = all(
            polymorph is None
            or (
                polymorph.is_unknown
                and polymorph.rejection_kind is PolymorphRejectionKind.OMITTED
            )
            for polymorph in (a.polymorph, b.polymorph)
        )
        if (
            a.polymorph is not None
            and b.polymorph is not None
            and a.polymorph.is_value
            and b.polymorph.is_value
            and poly.kind is IdentityEqualKind.IDENTITY_MISMATCH
        ):
            return poly
        if a_token is Phase.CR:
            if poly.kind is not IdentityEqualKind.EQUAL and not (
                allow_unknown_polymorph
                and both_polymorphs_unspecified
                and poly.kind is IdentityEqualKind.IDENTITY_UNKNOWN
            ):
                return poly
            if left_poly_unknown and not (
                allow_unknown_polymorph and both_polymorphs_unspecified
            ):
                return IdentityEqualOutcome(
                    IdentityEqualKind.IDENTITY_UNKNOWN,
                    ("species.polymorph",),
                    "crystal phase requires a resolved polymorph",
                )
        elif (
            a_token is not None
            and poly.kind is IdentityEqualKind.INVALID_IDENTITY
        ):
            return poly
    elif thermo_axes.polymorph_applies:
        poly = _state_compare(
            "species.polymorph",
            a.polymorph,
            b.polymorph,
            required=a_token is Phase.CR,
        )
        both_polymorphs_unspecified = all(
            polymorph is None
            or (
                polymorph.is_unknown
                and polymorph.rejection_kind is PolymorphRejectionKind.OMITTED
            )
            for polymorph in (a.polymorph, b.polymorph)
        )
        left_poly_unknown = a.polymorph is None or a.polymorph.is_unknown
        right_poly_unknown = b.polymorph is None or b.polymorph.is_unknown
        left_poly_value = (
            a.polymorph.value
            if a.polymorph is not None and a.polymorph.is_value
            else None
        )
        right_poly_value = (
            b.polymorph.value
            if b.polymorph is not None and b.polymorph.is_value
            else None
        )
        if (
            a.polymorph is not None
            and b.polymorph is not None
            and a.polymorph.is_value
            and b.polymorph.is_value
            and poly.kind is IdentityEqualKind.IDENTITY_MISMATCH
        ):
            return poly
        if (
            formation_reference_polymorph
            and _is_elemental_reference_species(a)
            and _is_elemental_reference_species(b)
            and (left_poly_unknown or right_poly_unknown)
        ):
            # Δf quantities use each element's reference state at T. When both
            # paths share that convention, REFERENCE is definitional; a named
            # non-reference allotrope remains a real mismatch.
            unknown_state = a.polymorph if left_poly_unknown else b.polymorph
            known_values = tuple(
                value
                for value in (left_poly_value, right_poly_value)
                if value is not None
            )
            if known_values and any(
                value is not Polymorph.REFERENCE for value in known_values
            ):
                return IdentityEqualOutcome(
                    IdentityEqualKind.IDENTITY_MISMATCH,
                    ("species.polymorph",),
                    "formation element is not in its reference polymorph",
                )
            decisions.append(
                IdentityEqualDecision(
                    "polymorph",
                    IdentityDecisionKind.REFERENCE_STATE_BY_CONVENTION,
                    "formation quantities use elemental reference states at T; "
                    "JANAF and the NASA CEA/internal analytical JANAF paths share "
                    "that convention",
                    assumed_value="reference state at T",
                    original_reason=(
                        None if unknown_state is None else unknown_state.reason
                    )
                    or "source omitted species.polymorph",
                    basis=(
                        "formation reference state at each T; JANAF and the "
                        "NASA CEA/internal analytical JANAF paths use the same "
                        "elemental reference-state convention"
                    ),
                )
            )
        elif a_token is Phase.CR and left_poly_unknown and not right_poly_unknown:
            # The left identity is the source; only the located right-hand
            # engine record may resolve its unknown crystal polymorph.
            selected = right_poly_value
            selected_state = b.polymorph
            selected_reason = (
                None if selected_state is None else selected_state.reason
            )
            if (
                selected is not None
                and selected_reason is not None
                and selected_reason.startswith(
                    _ENGINE_SELECTED_POLYMORPH_REASON_PREFIX
                )
            ):
                unknown_state = a.polymorph
                decisions.append(
                    IdentityEqualDecision(
                        "polymorph",
                        IdentityDecisionKind.DEFAULTED,
                        "unknown source crystal polymorph resolved to the "
                        f"engine-selected {selected.value}",
                        assumed_value=selected.value,
                        original_reason=(
                            None
                            if unknown_state is None
                            else unknown_state.reason
                        )
                        or "source omitted species.polymorph",
                        basis=selected_reason[
                            len(_ENGINE_SELECTED_POLYMORPH_REASON_PREFIX) :
                        ],
                    )
                )
            else:
                unknown.append("species.polymorph")
        elif a_token is Phase.CR and left_poly_unknown and right_poly_unknown:
            if not (allow_unknown_polymorph and both_polymorphs_unspecified):
                return IdentityEqualOutcome(
                    IdentityEqualKind.IDENTITY_UNKNOWN,
                    ("species.polymorph",),
                    "crystal phase requires the engine-selected polymorph",
                )
        elif poly.kind is IdentityEqualKind.IDENTITY_UNKNOWN:
            unknown.append("species.polymorph")
        elif poly.kind is IdentityEqualKind.IDENTITY_MISMATCH:
            return poly
        elif poly.kind is IdentityEqualKind.INVALID_IDENTITY:
            return poly
    if unknown:
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_UNKNOWN, tuple(unknown))
    return IdentityEqualOutcome(
        IdentityEqualKind.EQUAL, decisions=tuple(dict.fromkeys(decisions))
    )


def _state_compare(
    name: str,
    left: State[Any] | None,
    right: State[Any] | None,
    *,
    required: bool,
    permitted_na: bool = False,
    allow_unknown_species_polymorph: bool = False,
    formation_reference_polymorph: bool = False,
    thermochemistry_quantity: Quantity | None = None,
) -> IdentityEqualOutcome:
    """v2.1 state_truth_table on one axis."""

    def as_state(item: State[Any] | None) -> State[Any]:
        if item is not None:
            return item
        if required:
            return State.unknown(f"missing required axis {name}")
        return State.not_applicable(f"axis {name} not stored")

    a = as_state(left)
    b = as_state(right)
    if a.tag is StateTag.UNKNOWN or b.tag is StateTag.UNKNOWN:
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_UNKNOWN, (name,))
    if a.tag is StateTag.VALUE and b.tag is StateTag.NOT_APPLICABLE:
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_MISMATCH, (name,))
    if a.tag is StateTag.NOT_APPLICABLE and b.tag is StateTag.VALUE:
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_MISMATCH, (name,))
    if a.tag is StateTag.NOT_APPLICABLE and b.tag is StateTag.NOT_APPLICABLE:
        if permitted_na or not required:
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            (name,),
            f"{name} is required; not_applicable is not permitted",
        )
    # value vs value — preserve nested three-valued outcomes
    return _values_compare(
        name,
        a.value,
        b.value,
        allow_unknown_species_polymorph=allow_unknown_species_polymorph,
        formation_reference_polymorph=formation_reference_polymorph,
        thermochemistry_quantity=thermochemistry_quantity,
    )


def _mismatch(name: str) -> IdentityEqualOutcome:
    return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_MISMATCH, (name,))


def _species_axis_compare(
    name: str,
    left: Species,
    right: Species,
    *,
    formation_reference_polymorph: bool = False,
    thermochemistry_quantity: Quantity | None = None,
) -> IdentityEqualOutcome:
    outcome = _species_equal(
        left,
        right,
        formation_reference_polymorph=formation_reference_polymorph,
        thermochemistry_quantity=thermochemistry_quantity,
    )
    if outcome.kind is IdentityEqualKind.IDENTITY_MISMATCH:
        return _mismatch(name)
    return outcome


def _reaction_constant_state_compare(
    left: State[Reaction] | None,
    right: State[Reaction] | None,
    *,
    thermochemistry_quantity: Quantity | None = None,
) -> IdentityEqualOutcome:
    if (
        left is None
        or right is None
        or not left.is_value
        or not right.is_value
    ):
        return _state_compare("reaction", left, right, required=True)
    if not isinstance(left.value, Reaction) or not isinstance(right.value, Reaction):
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("reaction",),
            "reaction axis must contain a Reaction",
        )

    def compare_terms(left_term: object, right_term: object) -> IdentityEqualOutcome:
        if not isinstance(left_term, ReactionTerm) or not isinstance(
            right_term, ReactionTerm
        ):
            return _mismatch("reaction")
        if left_term.coefficient != right_term.coefficient:
            return _mismatch("reaction")
        species = _species_axis_compare(
            "reaction",
            left_term.species,
            right_term.species,
            thermochemistry_quantity=thermochemistry_quantity,
        )
        if species.kind is not IdentityEqualKind.EQUAL:
            return species
        return _state_compare(
            "reaction.standard_state",
            left_term.standard_state,
            right_term.standard_state,
            required=True,
        )

    return _multiset_compare(
        "reaction", left.value.terms, right.value.terms, compare_terms
    )


def _multiset_compare(
    name: str,
    left: tuple[Any, ...],
    right: tuple[Any, ...],
    compare_items: Callable[[Any, Any], IdentityEqualOutcome],
) -> IdentityEqualOutcome:
    if len(left) != len(right):
        return _mismatch(name)

    # Compare semantically; hashing these records would make UNKNOWN reasons
    # part of identity and would lose nested three-valued outcomes.
    outcomes = [
        [compare_items(left_item, right_item) for right_item in right]
        for left_item in left
    ]

    # For these term lists, EQUAL means an all-EQUAL one-to-one pairing
    # exists. MISMATCH means every one-to-one pairing contains a definite
    # mismatch (including lists of different lengths). UNKNOWN is the
    # remaining case: a pairing avoids definite mismatches and includes at
    # least one UNKNOWN pair. INVALID_IDENTITY remains distinct when a
    # mismatch-free pairing exists only through invalid pairs.
    def matching(
        allowed: frozenset[IdentityEqualKind],
        *,
        require_kind: IdentityEqualKind | None = None,
    ) -> tuple[IdentityEqualOutcome, ...] | None:
        def visit(
            left_index: int,
            available_right: frozenset[int],
            required_kind_seen: bool,
        ) -> tuple[IdentityEqualOutcome, ...] | None:
            if left_index == len(left):
                return () if required_kind_seen or require_kind is None else None
            candidates = sorted(
                (
                    right_index
                    for right_index in available_right
                    if outcomes[left_index][right_index].kind in allowed
                ),
                key=lambda right_index: (
                    outcomes[left_index][right_index].kind
                    is not IdentityEqualKind.EQUAL,
                    outcomes[left_index][right_index].kind
                    is IdentityEqualKind.INVALID_IDENTITY,
                    right_index,
                ),
            )
            for right_index in candidates:
                outcome = outcomes[left_index][right_index]
                tail = visit(
                    left_index + 1,
                    available_right - {right_index},
                    required_kind_seen or outcome.kind is require_kind,
                )
                if tail is not None:
                    return (outcome, *tail)
            return None

        return visit(0, frozenset(range(len(right))), False)

    equal_match = matching(frozenset({IdentityEqualKind.EQUAL}))
    if equal_match is not None:
        decisions = tuple(
            dict.fromkeys(
                decision
                for outcome in equal_match
                for decision in outcome.decisions
            )
        )
        return IdentityEqualOutcome(
            IdentityEqualKind.EQUAL, decisions=decisions
        )

    unknown_match = matching(
        frozenset(
            {
                IdentityEqualKind.EQUAL,
                IdentityEqualKind.IDENTITY_UNKNOWN,
                IdentityEqualKind.INVALID_IDENTITY,
            }
        ),
        require_kind=IdentityEqualKind.IDENTITY_UNKNOWN,
    )
    if unknown_match is not None:
        unknown_outcomes = tuple(
            outcome
            for outcome in unknown_match
            if outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN
        )
        fields = tuple(
            dict.fromkeys(
                field for outcome in unknown_outcomes for field in outcome.fields
            )
        )
        detail = next(
            (outcome.detail for outcome in unknown_outcomes if outcome.detail), ""
        )
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_UNKNOWN,
            fields or (name,),
            detail,
            tuple(
                dict.fromkeys(
                    decision
                    for outcome in unknown_match
                    for decision in outcome.decisions
                )
            ),
        )

    invalid_match = matching(
        frozenset({IdentityEqualKind.EQUAL, IdentityEqualKind.INVALID_IDENTITY}),
        require_kind=IdentityEqualKind.INVALID_IDENTITY,
    )
    if invalid_match is not None:
        invalid_outcomes = tuple(
            outcome
            for outcome in invalid_match
            if outcome.kind is IdentityEqualKind.INVALID_IDENTITY
        )
        fields = tuple(
            dict.fromkeys(
                field for outcome in invalid_outcomes for field in outcome.fields
            )
        )
        detail = next(
            (outcome.detail for outcome in invalid_outcomes if outcome.detail), ""
        )
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            fields or (name,),
            detail,
            tuple(
                dict.fromkeys(
                    decision
                    for outcome in invalid_match
                    for decision in outcome.decisions
                )
            ),
        )
    return _mismatch(name)


def _decimal_inside_pressure_band(value: object) -> Decimal | None:
    """Finite decimal for containment. Not a band, and not a non-number."""

    if isinstance(value, (bool, ApproxPressure)):
        return None
    try:
        number = as_decimal(value)
    except (TypeError, ValueError, ArithmeticError, ApproxPressureRefusal):
        return None
    if not number.is_finite():
        return None
    return number


def _approx_pressure_compare(
    name: str, left: object, right: object
) -> IdentityEqualOutcome:
    """Closed containment or closed overlap. Never ``Decimal ==`` on the nominal."""

    if isinstance(left, ApproxPressure) and isinstance(right, ApproxPressure):
        if left.low <= right.high and right.low <= left.high:
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return _mismatch(name)
    band = left if isinstance(left, ApproxPressure) else right
    other = right if isinstance(left, ApproxPressure) else left
    if not isinstance(band, ApproxPressure):
        return _mismatch(name)
    number = _decimal_inside_pressure_band(other)
    if number is not None and band.low <= number <= band.high:
        return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
    return _mismatch(name)


def _values_compare(
    name: str,
    left: Any,
    right: Any,
    *,
    allow_unknown_species_polymorph: bool = False,
    formation_reference_polymorph: bool = False,
    thermochemistry_quantity: Quantity | None = None,
) -> IdentityEqualOutcome:
    if isinstance(left, ApproxPressure) or isinstance(right, ApproxPressure):
        return _approx_pressure_compare(name, left, right)
    if isinstance(left, Decimal) or isinstance(right, Decimal):
        if as_decimal(left) == as_decimal(right):
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return _mismatch(name)
    if isinstance(left, Fraction) or isinstance(right, Fraction):
        if as_fraction(left) == as_fraction(right):
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return _mismatch(name)
    if isinstance(left, Species) and isinstance(right, Species):
        return _species_equal(
            left,
            right,
            formation_reference_polymorph=formation_reference_polymorph,
            thermochemistry_quantity=thermochemistry_quantity,
        )
    if isinstance(left, StandardState) and isinstance(right, StandardState):
        if left.convention is not right.convention:
            return _mismatch(name)
        if left.component_basis != right.component_basis:
            return _mismatch(name)
        if left.reference_pressure_bar != right.reference_pressure_bar:
            return _mismatch(name)
        if left.iron_saturation_composition != right.iron_saturation_composition:
            return _mismatch(name)
        nested = _species_equal(
            left.endmember,
            right.endmember,
            allow_unknown_polymorph=allow_unknown_species_polymorph,
            formation_reference_polymorph=formation_reference_polymorph,
            thermochemistry_quantity=thermochemistry_quantity,
        )
        if nested.kind is IdentityEqualKind.EQUAL:
            return nested
        if nested.kind is IdentityEqualKind.IDENTITY_MISMATCH:
            return _mismatch(name)
        return IdentityEqualOutcome(nested.kind, nested.fields or (name,), nested.detail)
    if isinstance(left, Composition) and isinstance(right, Composition):
        if (
            left.basis == right.basis
            and left.amount_basis is right.amount_basis
            and left.components == right.components
        ):
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return _mismatch(name)
    if isinstance(left, Reaction) and isinstance(right, Reaction):
        return _multiset_compare(
            name,
            left.terms,
            right.terms,
            lambda a, b: (
                _mismatch(name)
                if a.coefficient != b.coefficient
                else _species_axis_compare(
                    name,
                    a.species,
                    b.species,
                    formation_reference_polymorph=formation_reference_polymorph,
                    thermochemistry_quantity=thermochemistry_quantity,
                )
            ),
        )
    if (
        name == "formation_elements"
        and isinstance(left, tuple)
        and isinstance(right, tuple)
    ):
        return _multiset_compare(
            name,
            left,
            right,
            lambda a, b: (
                _mismatch(name)
                if a[0] != b[0]
                else _species_axis_compare(
                    name,
                    a[1],
                    b[1],
                    formation_reference_polymorph=True,
                    thermochemistry_quantity=thermochemistry_quantity,
                )
            ),
        )
    if isinstance(left, tuple) and isinstance(right, tuple):
        if left == right:
            return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
        return _mismatch(name)
    if isinstance(left, SweepIdentity) and isinstance(right, SweepIdentity):
        if left.species != right.species:
            return _mismatch(name)
        flow = _state_compare("sweep_gas.flow_sccm", left.flow_sccm, right.flow_sccm, required=left.species != "none", permitted_na=left.species == "none")
        if flow.kind is not IdentityEqualKind.EQUAL:
            return flow
        pp = _state_compare(
            "sweep_gas.partial_pressure_Pa",
            left.partial_pressure_Pa,
            right.partial_pressure_Pa,
            required=left.species != "none",
            permitted_na=left.species == "none",
        )
        return pp
    if isinstance(left, Exposure) and isinstance(right, Exposure):
        # Exposure subaxes are compared by identity_equal using the closed
        # quantity profile, because area is required for flux/rate quantities
        # but not for the residue composition measured at the run's end.
        return _mismatch(name)
    if isinstance(left, WallIdentity) and isinstance(right, WallIdentity):
        for field_name in ("temperature_K", "material", "area_m2", "location"):
            required = field_name in {"temperature_K", "material"}
            outcome = _state_compare(
                f"wall.{field_name}",
                getattr(left, field_name),
                getattr(right, field_name),
                required=required,
                permitted_na=not required,
            )
            if outcome.kind is not IdentityEqualKind.EQUAL:
                return outcome
        return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
    if left == right:
        return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
    return _mismatch(name)


def _quantity_state(identity: Identity) -> State[Quantity]:
    q = identity.quantity
    if isinstance(q, State):
        return q
    return State.of(q)


def validate_quantity_profile(identity: Identity) -> IdentityEqualOutcome:
    """Reject values on inapplicable axes; preserve optional p_partial metadata."""

    q_state = _quantity_state(identity)
    if q_state.is_not_applicable:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("quantity",),
            "quantity cannot be not_applicable",
        )
    if quantity_token(identity) is None:
        return IdentityEqualOutcome(IdentityEqualKind.EQUAL)
    profile = profile_for(identity)
    # p_partial's optional reaction/reference/reservoir values and melt
    # activity's omitted pressure axes remain metadata, not comparison keys.
    uncompared_axes = _uncompared_axes_for(identity)
    bad: list[str] = []
    for name in _AXIS_NAMES:
        state = _axis_state(identity, name)
        if state is None:
            continue
        # permitted_not_applicable means N/A or absent — a VALUE is invalid,
        # not an extra equality key. Explicitly uncompared axes may retain
        # source values without becoming equality keys.
        if (
            state.is_value
            and name not in profile.required
            and name not in uncompared_axes
        ):
            bad.append(name)
        if (
            state.is_not_applicable
            and name in profile.required
            and name not in profile.permitted_not_applicable
        ):
            bad.append(name)
    if bad:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            tuple(bad),
            "inapplicable axis supplied as value, or required axis marked not_applicable",
        )
    reservoir_issue = _reservoir_rule(identity)
    if reservoir_issue is not None:
        return reservoir_issue
    return IdentityEqualOutcome(IdentityEqualKind.EQUAL)


def _reservoir_rule(identity: Identity) -> IdentityEqualOutcome | None:
    if quantity_token(identity) is not Quantity.P_SAT:
        return None
    if identity.species is None:
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_UNKNOWN, ("species",)
        )
    reservoir = identity.reservoir
    if reservoir is None or not reservoir.is_value or reservoir.value is None:
        return None
    src = reservoir.value
    if src.formula != identity.species.formula:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("reservoir",),
            "p_sat reservoir must be the same formula as the gas species",
        )
    token = phase_token(src)
    if token is None:
        if _phase_state(src).is_unknown:
            return IdentityEqualOutcome(
                IdentityEqualKind.IDENTITY_UNKNOWN,
                ("reservoir",),
                "reservoir phase unknown",
            )
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("reservoir",),
            "p_sat reservoir must be condensed",
        )
    if token not in CONDENSED_PHASES:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("reservoir",),
            "p_sat reservoir must be condensed",
        )
    return None


def _identity_equal(
    left: Identity,
    right: Identity,
    *,
    allow_unknown_species_phase: bool = False,
    allow_unknown_species_polymorph: bool = False,
    ignore_fO2: bool = False,
    knudsen_residue_extent: bool = False,
) -> IdentityEqualOutcome:
    """Compare identities with the narrow caller-selected axis allowances."""

    left_q_state = _quantity_state(left)
    right_q_state = _quantity_state(right)
    if left_q_state.is_not_applicable and right_q_state.is_not_applicable:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            ("quantity",),
            "quantity cannot be not_applicable",
        )
    if left_q_state.is_not_applicable or right_q_state.is_not_applicable:
        if left_q_state.is_unknown or right_q_state.is_unknown:
            return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_UNKNOWN, ("quantity",))
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_MISMATCH, ("quantity",))
    left_profile = validate_quantity_profile(left)
    right_profile = validate_quantity_profile(right)
    if left_profile.kind is IdentityEqualKind.INVALID_IDENTITY:
        return left_profile
    if right_profile.kind is IdentityEqualKind.INVALID_IDENTITY:
        return right_profile
    left_q = quantity_token(left)
    right_q = quantity_token(right)
    if left_q is None or right_q is None:
        return IdentityEqualOutcome(IdentityEqualKind.IDENTITY_UNKNOWN, ("quantity",))
    if left_q is not right_q:
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_MISMATCH, ("quantity",)
        )
    decisions: list[IdentityEqualDecision] = []
    thermo_axes = thermochemistry_identity_axes(left)
    if left_q is not Quantity.LOG10_K_REACTION:
        if left.species is None or right.species is None:
            return IdentityEqualOutcome(
                IdentityEqualKind.IDENTITY_UNKNOWN, ("species",)
            )
        species_outcome = _species_equal(
            left.species,
            right.species,
            allow_unknown_phase=allow_unknown_species_phase,
            allow_unknown_polymorph=allow_unknown_species_polymorph,
            thermochemistry_quantity=left_q,
        )
        if species_outcome.kind is not IdentityEqualKind.EQUAL:
            return species_outcome
        decisions.extend(species_outcome.decisions)

    profile = _comparison_profile(left, right)
    if knudsen_residue_extent and left_q is Quantity.RESIDUE_COMPONENT_COMPOSITION:
        # Same-row extent predictions validate measured xi and its printed
        # temperature path in the residue owner. Absolute time, mass and
        # chamber pressure do not enter molecular-effusion composition ratios.
        # Printed oxygen still distinguishes two actually different commands;
        # a model-selected cell oxygen is provenance, not a printed identity.
        omitted = {"exposure", "sample_mass_kg", "total_pressure_Pa", "fO2_Pa"}
        if any(i.fO2_Pa is not None and i.fO2_Pa.is_value for i in (left, right)):
            omitted.remove("fO2_Pa")
        profile = QuantityProfile(
            required=profile.required - omitted,
            permitted_not_applicable=profile.permitted_not_applicable - omitted,
        )
    mismatch: list[str] = []
    unknown: list[str] = []
    invalid: list[str] = []
    for name in _AXIS_NAMES:
        # The caller uses this only for an explicit intrinsic-mode residual,
        # whose engine received no fO2 input.
        if ignore_fO2 and name == "fO2_Pa":
            continue
        if (
            name == "standard_pressure_Pa"
            and thermo_axes is not None
            and not thermo_axes.standard_pressure_applies
        ):
            continue
        required = name in profile.required
        permitted_na = name in profile.permitted_not_applicable
        if not required and not permitted_na:
            # Forbidden as value; validate_quantity_profile already refused
            # filled values. Absent/n/a on both sides is ignored.
            continue
        left_axis = _axis_state(left, name)
        right_axis = _axis_state(right, name)
        if name == "standard_pressure_Pa":
            for missing_side, missing_axis, located_axis in (
                ("left", left_axis, right_axis),
                ("right", right_axis, left_axis),
            ):
                if (
                    (missing_axis is None or missing_axis.is_unknown)
                    and located_axis is not None
                    and located_axis.is_value
                    and located_axis.reason is not None
                    and located_axis.reason.startswith(
                        _STANDARD_PRESSURE_DEFAULT_REASON_PREFIX
                    )
                ):
                    detail = located_axis.reason[
                        len(_STANDARD_PRESSURE_DEFAULT_REASON_PREFIX) :
                    ]
                    resolved_axis = State.of(located_axis.value)
                    if missing_side == "left":
                        left_axis = resolved_axis
                    else:
                        right_axis = resolved_axis
                    decisions.append(
                        IdentityEqualDecision(
                            "standard_pressure",
                            IdentityDecisionKind.DEFAULTED,
                            f"assumed {located_axis.value} Pa; {detail}",
                            assumed_value=f"{located_axis.value} Pa",
                            original_reason=(
                                None
                                if missing_axis is None
                                else missing_axis.reason
                            )
                            or "source omitted standard_pressure_Pa",
                            basis=detail.removeprefix("basis=").strip(),
                        )
                    )
                    break
        if (
            name == "exposure"
            and left_axis is not None
            and right_axis is not None
            and left_axis.is_value
            and right_axis.is_value
            and left_axis.value is not None
            and right_axis.value is not None
            and isinstance(left_axis.value, Exposure)
            and isinstance(right_axis.value, Exposure)
        ):
            outcome = IdentityEqualOutcome(IdentityEqualKind.EQUAL)
            for field_name in ("area_m2", "duration_s", "schedule"):
                if field_name == "area_m2" and not profile.exposure_area_required:
                    continue
                outcome = _state_compare(
                    f"exposure.{field_name}",
                    getattr(left_axis.value, field_name),
                    getattr(right_axis.value, field_name),
                    required=(
                        profile.exposure_area_required
                        if field_name == "area_m2"
                        else field_name == "duration_s"
                    ),
                    permitted_na=field_name == "schedule",
                )
                if outcome.kind is not IdentityEqualKind.EQUAL:
                    break
        elif name == "reaction" and left_q is Quantity.LOG10_K_REACTION:
            outcome = _reaction_constant_state_compare(
                left_axis,
                right_axis,
                thermochemistry_quantity=left_q,
            )
        else:
            outcome = _state_compare(
                name,
                left_axis,
                right_axis,
                required=required,
                permitted_na=permitted_na,
                allow_unknown_species_polymorph=(
                    allow_unknown_species_polymorph and name == "reference_state"
                ),
                formation_reference_polymorph=(
                    left_q in FORMATION_QUANTITIES
                    and name in {"reaction", "formation_elements"}
                ),
                thermochemistry_quantity=left_q,
            )
        if outcome.kind is IdentityEqualKind.IDENTITY_MISMATCH:
            mismatch.extend(outcome.fields)
        elif outcome.kind is IdentityEqualKind.IDENTITY_UNKNOWN:
            unknown.extend(outcome.fields)
        elif outcome.kind is IdentityEqualKind.INVALID_IDENTITY:
            invalid.extend(outcome.fields)
        decisions.extend(outcome.decisions)
    if invalid:
        return IdentityEqualOutcome(
            IdentityEqualKind.INVALID_IDENTITY,
            tuple(invalid),
            decisions=tuple(dict.fromkeys(decisions)),
        )
    if mismatch:
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_MISMATCH,
            tuple(mismatch),
            decisions=tuple(dict.fromkeys(decisions)),
        )
    if unknown:
        return IdentityEqualOutcome(
            IdentityEqualKind.IDENTITY_UNKNOWN,
            tuple(unknown),
            decisions=tuple(dict.fromkeys(decisions)),
        )
    return IdentityEqualOutcome(
        IdentityEqualKind.EQUAL,
        decisions=tuple(dict.fromkeys(decisions)),
    )


def identity_equal(
    left: Identity,
    right: Identity,
) -> IdentityEqualOutcome:
    """Compare source identity to a located candidate on the compared axes."""

    return _identity_equal(left, right)


def _same_row_knudsen_residue_identity_equal(
    left: Identity, right: Identity,
) -> IdentityEqualOutcome:
    """Compare a validated same-row Knudsen extent request, not a timed run."""
    return _identity_equal(left, right, knudsen_residue_extent=True)


def _same_row_redox_identity_equal(
    left: Identity, right: Identity
) -> IdentityEqualOutcome:
    """Compare same-row redox identities, where unknown phase is unused."""

    if (
        quantity_token(left) not in {Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO}
        or quantity_token(right) not in {Quantity.FE3_FE2_RATIO, Quantity.VALENCE_RATIO}
    ):
        return identity_equal(left, right)
    return _identity_equal(left, right, allow_unknown_species_phase=True)
