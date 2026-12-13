"""Single-cation melt-oxide activity coefficients.

This module is intentionally dependency-light so builtin vapor pressure,
metallothermic gating, and tests share the same activity-coefficient table
without importing engine code.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from simulator.physical_constants import GAS_CONSTANT, J_PER_KJ, PA_PER_BAR


ALPHAMELTS_CROSS_CHECK_STATUS = "inconclusive_no_activities"
MELT_OXIDE_ACTIVITY_TIER = "UNCERTIFIED"
MELT_OXIDE_IDEAL_ASSERTION_TIER = "ASSUMED_IDEAL_SOLUTION"
# Constant table gamma for mid-range composition, with a pure-endmember
# continuity shell that starts at the asserted blend_start below. The
# one-parameter pseudo-binary regular solution
# (ln gamma = ln(gamma*)*(T*/T)*(1-X)^2) is intentionally NOT used: monkeypatch
# bisection (docs-private/research/2026-08-05-chemact-root/findings.md) proved
# that mid-range (1-X)^2 term alone caused the Ca median regression (+0.418 dex
# over 30 low-T enghar cells) and the T*/T term drove the K median regression.
MELT_OXIDE_TABLE_GAMMA_MODEL = "constant_gamma_table_with_endmember_continuity"
MELT_OXIDE_IDEAL_SOLUTION_MODEL = "declared_ideal_solution"
MELT_OXIDE_ACTIVITY_LIMITATION = (
    "constant_gamma_table_value with endmember continuity shell starting at "
    "asserted X=0.99; gamma is a shipped mid-range constant (CaO/Al2O3/SiO2/"
    "TiO2/Cr2O3/MgO/MnO: rounded geometric midpoint of the Sossi & Fegley 2018 "
    "Table 2 printed envelope, not a cited point coefficient; Na2O/K2O: cited "
    "point anchors); no one-parameter pseudo-binary mid-range regular solution "
    "and no A*T*/T temperature scaling of gamma (held for multi-component G^E / "
    "MC-5); as X approaches 1 the shell enforces Raoultian a->1 continuously so "
    "the former gamma*X to a=1 step (31.1x for Cr) is absent; when "
    "valid_range_K is set, a temperature outside that interval remains "
    "flux-driving and status-bearing; when valid_range_K is unset, this module "
    "attaches no in_domain/out_of_gamma_domain payload"
)
MELT_OXIDE_ACTIVITY_REFERENCE_STATE = (
    "single_cation_Raoultian_pure_liquid_reference"
)
HIGH_T_MELT_ACTIVITY_MODES = frozenset({"openimcc", "constant_gamma"})


def normalize_high_t_melt_activity(value: Any) -> str:
    """Validate the session/recipe high-temperature activity authority."""

    mode = str(value or "").strip().lower()
    if mode not in HIGH_T_MELT_ACTIVITY_MODES:
        allowed = ", ".join(sorted(HIGH_T_MELT_ACTIVITY_MODES))
        raise ValueError(
            f"high_t_melt_activity must be one of {allowed}; got {value!r}"
        )
    return mode


# Asserted single-cation mole fraction at which the pure-endmember continuity
# shell begins. This cutoff is not derived from an error budget, activity
# tolerance, composition-domain boundary, or literature datum: any blend_start
# in (0, 1) satisfies the endpoint algebra in table_gamma_effective (value-
# continuous at X_blend; a -> 1 as X -> 1). Lunar-mare X_Ca ~0.12 sits below
# 0.99, so the shipped mid-range path is the constant table gamma. Changing
# the number would move activities for X in the seam; do not retune it here.
MELT_OXIDE_ENDMEMBER_CONTINUITY_BLEND_START = 0.99
R_KJ_PER_MOL_K = GAS_CONSTANT / J_PER_KJ


@dataclass(frozen=True)
class MeltOxideActivityCoefficient:
    parent_oxide: str
    single_cation_component: str
    cations_per_parent_formula: float
    gamma: float
    citation: str
    valid_range_K: tuple[float, float] | None = None
    anchor_T_K: float | None = None
    printed_resolution_K: float = 1.0

    @property
    def comparison_range_K(self) -> tuple[float, float] | None:
        """Return the printed support expanded by half its final digit."""
        if self.valid_range_K is None:
            return None
        # Premise: a printed endpoint is rounded to its last displayed digit.
        # Algebra: each endpoint therefore represents +/- resolution/2, so
        # [lo, hi] compares as [lo-resolution/2, hi+resolution/2].
        # Unit check: both the source endpoints and printed resolution are K.
        # Sanity: 1600 C + 273.15 = 1873.15 K, inside [1872.5, 1873.5] K;
        # 1874 K remains outside that band.
        low, high = self.valid_range_K
        half_resolution = Decimal(str(self.printed_resolution_K)) / Decimal(2)
        return (
            float(Decimal(str(low)) - half_resolution),
            float(Decimal(str(high)) + half_resolution),
        )


# provenance: gamma_alkali_melt_activity
# Values are Raoultian, single-cation MO_x components. Sossi & Fegley 2018
# RMG 84 Table 2 pp. 409-410, Eq. 24-25 pp. 413, DOI 10.2138/rmg.2018.84.11
# gives the basis and printed envelopes (verified against
# data/literature/extracts/kems-041-sossi-fegley-2018.yaml and
# tests/fixtures/corpus/sossi-fegley-2018-volatility/benchmark-fixture.yaml).
# Na chosen value is a cited point from Sossi et al. 2019 GCA 260:204-231
# Tables 3-4, DOI 10.1016/j.gca.2019.06.021. K is a cited DeMaria/Sossi-Fegley
# point. CaO, Al2O3, SiO2, TiO2, Cr2O3, MgO, and MnO runtime scalars are
# rounded geometric midpoints of the printed Table 2 ranges, not single
# cited coefficients:
#   premise: Table 2 prints [gamma_lo, gamma_hi], often composition- and
#            T-dependent guide ranges, not a point measurement.
#   algebra: geometric midpoint = sqrt(gamma_lo * gamma_hi) (log-space
#            centre of a multiplicative envelope).
#   units: gamma dimensionless; sqrt of a product of gammas is dimensionless.
#   sanity: CaO sqrt(0.001*0.15)=0.012247 -> 0.012; AlO1.5 sqrt(0.28*0.37)
#           =0.321870 -> 0.322; CrO1.5 sqrt(23*42)=31.080541 -> 31.1.
# Table 2 calls these ranges guides and says they vary with composition,
# temperature, and oxygen fugacity. Record each row's printed Kelvin support
# in valid_range_K; the composition entries remain source descriptions because
# this coefficient type has no composition-band field. Do not combine the
# separate MnO rows: this runtime value cites the CAS/Ohta & Suito row.
# Table 2's CaO/MgO basicity limits are strict: 0.55 < Basicity < 0.65.
# Its temperatures print as integer K, so the last digit gives a 1 K
# resolution and each endpoint expands by 0.5 K for comparison. Sossi et al.
# 2019 prints the Na2O point as 1673.15 K, so its resolution is 0.01 K and
# its comparison band is [1673.145, 1673.155] K. These are resolution bounds,
# not added experimental support; stored endpoints and resolution remain K.
MELT_OXIDE_ACTIVITY_COEFFICIENTS: dict[str, MeltOxideActivityCoefficient] = {
    # t-2082 corpus screen: keep the Sossi et al. (2019) point at 1673.15 K
    # (Table 3, reaction NaO0.5(l) = Na(g) + 1/4 O2; Table 4, gamma_NaO0.5
    # = 1.0e-3 +/- 2.2e-4). Table 1 gives the starting ferrobasalt as
    # SiO2=40.60, Al2O3=10.67, MgO=15.40, FeO=16.26, CaO=16.82 wt%, and
    # measured Na=3252 ppm (about 0.44 wt% Na2O). This is already the
    # single-cation NaO0.5 coefficient used by this table.
    #
    # Independent gas-melt data from Mathieu et al. (2011), GCA 75, 608-628,
    # DOI 10.1016/j.gca.2010.11.001, are at the same 1673.15 K only (Eq. 15,
    # Table 5 p. 617, Table 6 pp. 618-619). Their c_Na2O is dimensionless on
    # oxide mole fraction with pure-liquid Na2O standard state:
    # a_Na2O = x_Na2O*c_Na2O. For this code's single-cation basis,
    # a_NaO0.5 = sqrt(a_Na2O), X_NaO0.5 = 2*n_Na2O/sum_j(n_j*nu_j), and
    # gamma_code = sqrt(x_Na2O*c_Na2O)/X_NaO0.5. All factors are mole
    # fractions or activities, so gamma_code is dimensionless. Using their
    # Table 5/6 final compositions, CMS22 (SiO2 57.80, CaO 24.08, Na2O
    # 18.06 wt%; Al2O3=MgO=0; normalized x_Na2O=0.1704, c=1.24e-6) gives
    # X_NaO0.5=0.291 and gamma_code=1.58e-3; CMS34 (SiO2 43.92, CaO 41.61,
    # MgO 9.93, Na2O 4.51 wt%; Al2O3=0; normalized x_Na2O=0.0423,
    # c=4.99e-6) gives X_NaO0.5=0.0812 and gamma_code=5.66e-3. These
    # same-temperature CMS values are composition-sensitive and mostly
    # Na-rich relative to lunar basalt; their same-order comparison with
    # Sossi's 1.0e-3 point is a sanity check, not a replacement anchor.
    # Rego et al. 1988 also stops at 1400 C (1673 K). Zaitsev et al. 1999
    # (Table 1 p. 1901, DOI 10.1039/A809003C) covers binary Na2O-SiO2 at
    # 19.5-65.1 mol% Na2O (Table 1 T up to 1673 K; the experimental range
    # reaches 1719 K), which does not cover lunar-basalt compositions.
    # Pak, Ito & Fruehan 1989 (ISIJ Int. 29(4) 318-323, DOI
    # 10.2355/isijinternational.29.318) has binary EMF data at 1400 and 1500 C
    # and a 1500 C ladle-slag series (50CaO-40Al2O3-10SiO2 wt%, up to 20 wt%
    # Na2O); neither is a lunar-basalt melt.
    # DeMaria et al. 1971 has lunar KEMS data to higher furnace temperatures,
    # but the checked pO2/Na overlap is only 1396-1499 K (Wolf et al. 2023,
    # DOI 10.3847/1538-4357/acbcc7), so it provides no high-side gamma point.
    # Therefore the evidence supports no extension beyond the one-point band.
    "Na2O": MeltOxideActivityCoefficient(
        "Na2O",
        "NaO0.5",
        2.0,
        1.0e-3,
        "Sossi et al. 2019 Tables 3-4, DOI 10.1016/j.gca.2019.06.021; "
        "basis cross-check Sossi & Fegley 2018 Table 2 pp.409-410, "
        "Eq.25 p.413, DOI 10.2138/rmg.2018.84.11",
        valid_range_K=(1673.15, 1673.15),
        anchor_T_K=1673.15,
        printed_resolution_K=0.01,
    ),
    "K2O": MeltOxideActivityCoefficient(
        "K2O",
        "KO0.5",
        2.0,
        3.5e-5,
        "DeMaria et al. 1971 lunar basalt inversion carried by Sossi & "
        "Fegley 2018 Fig.5/source OCR line ~350: gamma_KO0.5=3.5e-5 "
        "at 1500 K for the Apollo 12022/DeMaria composition; "
        "basis cross-check Sossi & Fegley 2018 Table 2 pp.409-410, "
        "Eq.25 p.413, DOI 10.2138/rmg.2018.84.11",
        valid_range_K=(1500.0, 1500.0),
        anchor_T_K=1500.0,
    ),
    "CaO": MeltOxideActivityCoefficient(
        "CaO",
        "CaO",
        1.0,
        1.2e-2,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 0.012 is the rounded geometric midpoint of the printed CaO "
        "range ~0.001-0.15 at 1873 K (CMAS basicity 0.55-0.65; Beckett 2002), "
        "not a single Table 2 coefficient",
        valid_range_K=(1873.0, 1873.0),
    ),
    "Al2O3": MeltOxideActivityCoefficient(
        "Al2O3",
        "AlO1.5",
        2.0,
        0.322,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 0.322 is the rounded geometric midpoint of the printed "
        "AlO1.5 range 0.28-0.37 at 1573-1773 K (CMAS An-Di; Ghiorso & Sack "
        "1995), not a single Table 2 coefficient",
        valid_range_K=(1573.0, 1773.0),
    ),
    "SiO2": MeltOxideActivityCoefficient(
        "SiO2",
        "SiO2",
        1.0,
        1.0,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 1.0 is the rounded geometric midpoint of the printed SiO2 "
        "range 0.9-1.1 at 1573-1773 K (CMAS An-Di; Ghiorso & Sack 1995), not "
        "a single Table 2 coefficient",
        valid_range_K=(1573.0, 1773.0),
    ),
    "TiO2": MeltOxideActivityCoefficient(
        "TiO2",
        "TiO2",
        1.0,
        1.60,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 1.60 is the rounded geometric midpoint of the printed TiO2 "
        "range 1.5-1.7 at 1573-1773 K (CMAS; Ghiorso & Sack 1995), not a "
        "single Table 2 coefficient",
        valid_range_K=(1573.0, 1773.0),
    ),
    "Cr2O3": MeltOxideActivityCoefficient(
        "Cr2O3",
        "CrO1.5",
        2.0,
        31.1,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 31.1 is the rounded geometric midpoint of the printed "
        "CrO1.5 range 23-42 at 1773 K (CAS; Pretorius & Muan 1992), not a "
        "single Table 2 coefficient",
        valid_range_K=(1773.0, 1773.0),
    ),
    "MgO": MeltOxideActivityCoefficient(
        "MgO",
        "MgO",
        1.0,
        1.0,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 1.0 is the geometric midpoint of the printed MgO range "
        "~0.25-4 at 1873 K (CMAS basicity 0.55-0.65; Beckett 2002), not a "
        "single Table 2 coefficient",
        valid_range_K=(1873.0, 1873.0),
    ),
    "MnO": MeltOxideActivityCoefficient(
        "MnO",
        "MnO",
        1.0,
        1.90,
        "Sossi & Fegley 2018 Table 2 pp.409-410, DOI 10.2138/rmg.2018.84.11; "
        "runtime 1.90 is the rounded geometric midpoint of the printed CAS "
        "MnO range 0.5-7.2 at 1873 K (Ohta & Suito 1995), not the FCMS(P) "
        "row 0.7-3.5 at 1823-1923 K and not a single Table 2 coefficient",
        valid_range_K=(1873.0, 1873.0),
    ),
}

# P2O5 is intentionally separate from the legacy coefficient table. Several
# pre-b-133 consumers treat membership in that table as permission to activate
# an activity correction without a temperature or authority check. Real P
# carrier evaluation selects this coefficient explicitly below and supplies T.
# Composed into the chemact-split landing: numeric gamma path uses the same
# constant-table + endmember-continuity model as other oxides (INCOMING
# activity semantics); temperature-gating remains HEAD b-133 rail discipline.
P2O5_ACTIVITY_COEFFICIENT = MeltOxideActivityCoefficient(
    "P2O5",
    "PO2.5",
    2.0,
    1.0e-6,
    "Turkdogan 2000 ISIJ Int. 40:964-970, DOI "
    "10.2355/isijinternational.40.964, as compiled by Sossi & Fegley "
    "2018 Table 2: gamma_PO2.5=1e-6..1e-10 in CMFS melts",
    valid_range_K=(1823.0, 1923.0),
    anchor_T_K=1873.0,
)


MELT_OXIDE_CATIONS_PER_FORMULA = {
    "SiO2": 1.0,
    "TiO2": 1.0,
    "Al2O3": 2.0,
    "FeO": 1.0,
    "Fe2O3": 2.0,
    "MgO": 1.0,
    "CaO": 1.0,
    "Na2O": 2.0,
    "K2O": 2.0,
    "Cr2O3": 2.0,
    "MnO": 1.0,
    "P2O5": 2.0,
    "NiO": 1.0,
    "CoO": 1.0,
}


@dataclass(frozen=True)
class MeltOxideActivity:
    parent_oxide: str
    single_cation_component: str
    gamma: float
    x_single_cation: float
    activity: float
    citation: str
    warning: str | None = None
    effective_gamma: float | None = None
    activity_model: str = MELT_OXIDE_TABLE_GAMMA_MODEL
    evidence_tier: str = MELT_OXIDE_ACTIVITY_TIER
    temperature_K: float | None = None
    # b-133 P-carrier authority fields (HEAD rail); non-P rows leave defaults.
    valid_range_K: tuple[float, float] | None = None
    authority_status: str = "temperature_not_supplied"

    def equivalent_parent_activity(self, parent_activity_exponent: float) -> float:
        """Return parent-oxide activity that yields this activity after exponenting."""

        exponent = float(parent_activity_exponent)
        if exponent <= 0.0:
            raise ValueError("parent_activity_exponent must be positive")
        if self.activity <= 0.0:
            return 0.0
        return self.activity ** (1.0 / exponent)

    def thermodynamic_parent_activity(self) -> float:
        """Return activity on the parent-oxide formula basis."""

        cations = MELT_OXIDE_CATIONS_PER_FORMULA.get(self.parent_oxide, 1.0)
        if self.activity <= 0.0:
            return 0.0
        # For a pure-endmember reference, mu(parent) is cations times the
        # single-cation chemical potential, so a(parent) = a(single)**cations.
        return self.activity ** float(cations)

    def provenance(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "melt_oxide_component": self.single_cation_component,
            "melt_oxide_gamma": self.gamma,
            "melt_oxide_effective_gamma": (
                self.gamma if self.effective_gamma is None else self.effective_gamma
            ),
            "melt_oxide_X_single_cation": self.x_single_cation,
            "melt_oxide_activity": self.activity,
            "melt_oxide_gamma_tier": self.evidence_tier,
            "melt_oxide_activity_evidence_tier": self.evidence_tier,
            "melt_oxide_activity_model": self.activity_model,
            "melt_oxide_activity_reference_state": MELT_OXIDE_ACTIVITY_REFERENCE_STATE,
            "melt_oxide_gamma_citation": self.citation,
            "melt_oxide_gamma_limitation": MELT_OXIDE_ACTIVITY_LIMITATION,
            "alphamelts_cross_check_status": ALPHAMELTS_CROSS_CHECK_STATUS,
        }
        if self.temperature_K is not None:
            payload["melt_oxide_activity_temperature_K"] = self.temperature_K
            if self.activity_model == MELT_OXIDE_TABLE_GAMMA_MODEL:
                domain_authority = melt_oxide_gamma_domain_authority(
                    self.parent_oxide,
                    self.temperature_K,
                    gamma=self.gamma,
                )
                if domain_authority is not None:
                    payload["gamma_domain_authority"] = domain_authority
        # b-133 P-carrier overlay: catalog + evaporation evidence keys.
        if self.parent_oxide == "P2O5":
            payload["melt_parent_oxide_activity"] = self.thermodynamic_parent_activity()
            payload["melt_oxide_activity_authority_status"] = self.authority_status
            if self.valid_range_K is not None:
                payload["melt_oxide_gamma_valid_range_K"] = self.valid_range_K
        if self.warning:
            payload["melt_oxide_activity_warning"] = self.warning
        return payload


# AtomLedger keeps sub-tolerance signed dust rather than pruning it
# (ledger.py). Multi-carrier parent debits (e.g. Cr / CrO / CrO2 / CrO3
# against Cr2O3) can leave residual mol of order 1e-15 after a near-zero
# parent is fully consumed (b-145: Cr2O3 = -1.76e-15 mol). The cutoff
# below is an asserted species-independent mol floor, not derived from
# that residual (1e-12 / 1.76e-15 ≈ 568) and not equivalent to ledger kg
# tolerances (DEFAULT_BALANCE_TOLERANCE_KG,
# DEFAULT_BALANCE_RELATIVE_TOLERANCE). Inside this function, values in
# [-floor, 0) are treated as empty inventory; values below -floor raise.
# The correct derived floor is unestablished; do not retune the number
# here.
_MELT_INVENTORY_NUMERICAL_DUST_MOL = 1.0e-12
# Integer-subscript oxides only. FeO1.5 stays untabulated: the shipped
# table already splits that endmember into FeO and Fe2O3.
_UNTABULATED_OXIDE_CATIONS = re.compile(r"^([A-Z][a-z]?)(\d*)O(\d*)$")
_SIMPLE_GAS_FORMULA = re.compile(r"^(?:[A-Z][a-z]?\d*)+$")
_BRIDGE_ENGINE_REASONS = frozenset({
    "silicate_window",
    "forbidden_species",
    "subprocess_cao_sio2_binary_crash",
})
_SILICATE_WINDOW_BRACKET_REASON = (
    "oxygen_balance_no_admitted_bracket:silicate_window_refusal"
)
_GUARD_REFUSAL_MARKER = "starting-cell guard refusals:"


class OxideActivityVapourBalanceError(Exception):
    """The oxygen-balance callback could not return a finite positive pO2."""


class _NoVapourPressureRow(Exception):
    """The pure-oxide table has no usable row for this species."""


class _MissingPO2(Exception):
    """The vapour row depends on pO2 and none was supplied."""


def _cations_per_oxide(
    parent_oxide: str,
    *,
    parse_untabulated_oxides: bool,
) -> float | None:
    """Cation count for one oxide formula.

    The shipped table wins. Untabulated oxides are skipped unless
    ``parse_untabulated_oxides`` is set. Without that flag, SrO, BaO,
    Ce2O3 and La2O3 are invisible, so a SrO-Al2O3 melt reports
    X_Al2O3 = 1. Callers that omit the flag keep that historical skip.
    """

    known = MELT_OXIDE_CATIONS_PER_FORMULA.get(parent_oxide)
    if known is not None:
        return float(known)
    if not parse_untabulated_oxides:
        return None
    match = _UNTABULATED_OXIDE_CATIONS.fullmatch(parent_oxide)
    if match is None:
        return None
    count = match.group(2)
    return float(count) if count else 1.0


def single_cation_mole_fractions(
    account_mol: Mapping[str, float],
    *,
    parse_untabulated_oxides: bool = False,
) -> dict[str, float]:
    """Return X_MOx on the single-cation mole-fraction basis."""

    cation_mol: dict[str, float] = {}
    total = 0.0
    for parent_oxide, mol in account_mol.items():
        mol_value = float(mol)
        cations = _cations_per_oxide(
            str(parent_oxide),
            parse_untabulated_oxides=parse_untabulated_oxides,
        )
        if cations is None:
            continue
        if not math.isfinite(mol_value):
            raise ValueError(
                f"melt inventory for {parent_oxide!r} must be finite "
                "and non-negative"
            )
        if mol_value < 0.0:
            if mol_value >= -_MELT_INVENTORY_NUMERICAL_DUST_MOL:
                # Signed dust from float cancellation on a depleted parent —
                # treat as zero inventory for the activity projection.
                continue
            raise ValueError(
                f"melt inventory for {parent_oxide!r} must be finite "
                "and non-negative"
            )
        if mol_value == 0.0:
            continue
        cation_value = mol_value * cations
        if not math.isfinite(cation_value):
            raise ValueError(
                f"melt inventory for {parent_oxide!r} overflowed the "
                "single-cation mole-fraction projection"
            )
        cation_mol[str(parent_oxide)] = cation_value
        total += cation_value
    if not math.isfinite(total):
        raise ValueError(
            "single-cation mole-fraction total overflowed"
        )
    if total <= 0.0:
        return {}
    fractions = {
        oxide: cations / total for oxide, cations in cation_mol.items()
    }
    if any(not math.isfinite(value) for value in fractions.values()):
        raise ValueError(
            "single-cation mole fractions must be finite after normalization"
        )
    return fractions


def single_cation_activity_and_fraction(
    parent_oxide: str,
    parent_activity: float,
    account_mol: Mapping[str, float],
) -> tuple[float, float]:
    """Return single-cation activity a(MO) and fraction x(MO).

    Derivation: with pure-liquid references, the premise is
    ``mu(MO_{v/2}) = (1/c) * mu(M_c O_v)``; therefore
    ``a(MO) = a(parent) ** (1/c)``, where ``c`` is the parent formula's
    cation count. The single-cation mole fraction is
    ``n_M / sum(n_M)`` across the melt, counting each parent formula by its
    cation count. Gamma is ``a(MO) / x(MO)``. Units: activity, fraction, and
    Gamma are dimensionless. Sanity: an ideal melt gives Gamma = 1 and the
    cation fractions sum to 1.
    """

    parent = str(parent_oxide)
    cations = float(MELT_OXIDE_CATIONS_PER_FORMULA.get(parent, 1.0))
    activity = float(parent_activity) ** (1.0 / cations)
    fraction = single_cation_mole_fractions(account_mol).get(parent, 0.0)
    return activity, fraction


def single_cation_component_formula(parent_oxide: str) -> str:
    """Return the one-cation endmember formula corresponding to an oxide."""

    parent = str(parent_oxide)
    cations = float(MELT_OXIDE_CATIONS_PER_FORMULA.get(parent, 1.0))
    if cations == 1.0:
        return parent
    match = re.fullmatch(r"([A-Z][a-z]?)[0-9]*O([0-9]*)", parent)
    if match is None:
        return parent
    oxygen = float(match.group(2) or 1.0) / cations
    oxygen_text = str(int(oxygen)) if oxygen.is_integer() else str(oxygen)
    return f"{match.group(1)}O{oxygen_text}"


def melt_oxide_activity_coefficient(
    component_id: str,
) -> MeltOxideActivityCoefficient | None:
    """Resolve a coefficient by parent oxide or single-cation component ID."""

    component = str(component_id)
    if component in {"P2O5", P2O5_ACTIVITY_COEFFICIENT.single_cation_component}:
        return P2O5_ACTIVITY_COEFFICIENT
    direct = MELT_OXIDE_ACTIVITY_COEFFICIENTS.get(component)
    if direct is not None:
        return direct
    return next(
        (
            coeff
            for coeff in MELT_OXIDE_ACTIVITY_COEFFICIENTS.values()
            if coeff.single_cation_component == component
        ),
        None,
    )


def melt_oxide_gamma_domain_authority(
    component_id: str,
    temperature_K: float,
    *,
    gamma: float | None = None,
) -> dict[str, Any] | None:
    """Return the temperature-domain verdict for a gamma anchor.

    A known component without ``valid_range_K`` returns a ``band_unknown``
    payload. An unresolved component returns ``None``. Non-finite or
    non-positive ``temperature_K`` raises ``ValueError``. A supplied
    non-finite or non-positive ``gamma`` also raises rather than wrapping
    that scalar in a typed authority verdict.
    """

    temperature = float(temperature_K)
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError("temperature_K must be finite and positive")
    coeff = melt_oxide_activity_coefficient(component_id)
    if coeff is None:
        return None
    resolved_gamma = float(coeff.gamma if gamma is None else gamma)
    if not math.isfinite(resolved_gamma) or resolved_gamma <= 0.0:
        raise ValueError("gamma must be finite and positive")
    if coeff.valid_range_K is None:
        return {
            "authority_status": "band_unknown",
            "temperature_K": temperature,
            "gamma": resolved_gamma,
        }
    comparison_range = coeff.comparison_range_K
    assert comparison_range is not None
    low, high = comparison_range
    payload: dict[str, Any] = {
        "authority_status": (
            "in_domain"
            if low <= temperature <= high
            else "out_of_gamma_domain"
        ),
        "gamma_domain_K": (low, high),
        "temperature_K": temperature,
        "gamma": resolved_gamma,
    }
    if payload["authority_status"] == "out_of_gamma_domain":
        payload["anchor_T_K"] = coeff.anchor_T_K
    return payload


def table_gamma_effective(
    gamma_anchor: float,
    x_single_cation: float,
    *,
    blend_start: float = MELT_OXIDE_ENDMEMBER_CONTINUITY_BLEND_START,
) -> float:
    """Return table gamma with a local Raoultian pure-endmember shell.

    Mid-range (``X <= X_blend``):
        ``gamma_eff = gamma*``  (constant table path).

    Near pure (``X_blend < X <= 1``):
        ``ln(gamma_eff) = ln(gamma*) * ((1-X)/(1-X_blend))^2``

    so at ``X = X_blend`` the factor is 1 (value-continuous with mid-range),
    and as ``X -> 1`` the factor -> 0 so ``gamma_eff -> 1`` and
    ``a = gamma_eff * X -> 1`` continuously.

    Derivation
    ----------
    1. Premise: Raoultian pure-liquid reference requires ``a(X=1) = 1``.
    2. Premise: table ``gamma*`` is the shipped mid-range constant, not a
       composition-independent identity on the full ``[0, 1]`` range. For
       CaO, Al2O3, SiO2, TiO2, Cr2O3, MgO, and MnO that constant is a
       rounded geometric midpoint of a Sossi & Fegley 2018 Table 2 printed
       envelope, not a single cited table coefficient. Na2O and K2O are
       cited point anchors. The shell does not derive ``gamma*``.
    3. The one-parameter pseudo-binary
       ``ln gamma = ln(gamma*) * (T*/T) * (1-X)^2`` enforces (1) globally but
       invents mid-range curvature. Monkeypatch bisection against stored
       VapoRock enghar cells showed that mid-range ``(1-X)^2`` alone moved
       every Ca pressure by ``+log10(gamma_eff/gamma*) = +0.418`` dex at
       lunar ``X_Ca ~ 0.116``, raising the Ca median ``|Delta|``
       (findings.md §2). The ``T*/T`` factor separately regressed K at
       ``T >= 1500 K``. Both are therefore held (MC-5 multi-component G^E).
    4. Local reparameterization: replace the global ``(1-X)`` with the
       shell-local ``(1-X)/(1-X_blend)`` so the continuity factor is identity
       on ``X <= X_blend`` and only acts inside the pure-endmember
       neighborhood. No temperature factor — ``anchor_T_K`` remains for
       domain-authority labeling only (b-121), not gamma scaling.
    5. Unit check: ``gamma_eff`` dimensionless; ``a = gamma_eff * X``
       dimensionless.
    6. Sanity:
       - ``gamma*=31.1``, ``X=0.116`` -> ``gamma_eff=31.1`` (baseline)
       - ``gamma*=31.1``, ``X=1-1e-9`` -> ``a ≈ 1`` (continuity; was 31.1x)
       - ``X=1`` -> ``a=1``
       - ``gamma*=1`` -> ``gamma_eff=1`` for all X (ideal)
    """

    gamma = float(gamma_anchor)
    x_value = float(x_single_cation)
    x_blend = float(blend_start)
    if not math.isfinite(gamma) or gamma <= 0.0:
        raise ValueError("gamma_anchor must be finite and positive")
    if not math.isfinite(x_value) or not 0.0 <= x_value <= 1.0:
        raise ValueError("x_single_cation must be finite and within [0, 1]")
    if not math.isfinite(x_blend) or not 0.0 < x_blend < 1.0:
        raise ValueError("blend_start must be finite and within (0, 1)")

    if x_value <= x_blend:
        return gamma

    # Shell-local factor: 1 at X=X_blend, 0 at X=1.
    # ((1-X)/(1-X_blend))^2 at X=1-1e-9, X_blend=0.99:
    #   (1e-9/0.01)^2 = 1e-14; for |ln gamma*|~3.4, gamma_eff~1+3e-14, a~1.
    shell_span = 1.0 - x_blend
    local_factor = ((1.0 - x_value) / shell_span) ** 2
    effective_gamma = math.exp(math.log(gamma) * local_factor)
    if not math.isfinite(effective_gamma) or effective_gamma <= 0.0:
        raise ValueError("table-gamma effective gamma must be finite and positive")
    return effective_gamma


def melt_oxide_activity(
    parent_oxide: str,
    account_mol: Mapping[str, float],
    *,
    cation_mol_fraction: Mapping[str, float] | None = None,
    temperature_K: float | None = None,
) -> MeltOxideActivity | None:
    """Return ``a_MOx = gamma_eff(X) * X_MOx`` (constant table gamma mid-range).

    P2O5 is temperature-gated (HEAD b-133): without temperature_K the
    literature gamma stays inert and a non-authoritative unity fallback is
    returned so legacy equilibrium callers cannot silently activate the
    P envelope. With temperature_K supplied, the Turkdogan/Sossi-Fegley
    gamma is used under the same constant-table + endmember shell as every
    other oxide (INCOMING activity semantics).
    """

    parent = str(parent_oxide)
    resolved_temperature_K = None
    if temperature_K is not None:
        resolved_temperature_K = float(temperature_K)
        if not math.isfinite(resolved_temperature_K) or resolved_temperature_K <= 0.0:
            raise ValueError("temperature_K must be finite and positive")
    if cation_mol_fraction is None:
        cation_mol_fraction = single_cation_mole_fractions(account_mol)
    if not cation_mol_fraction:
        return None
    x_single_cation = float(cation_mol_fraction.get(parent, 0.0))
    # The optional mapping bypasses single_cation_mole_fractions. Inside this
    # function the looked-up parent fraction must be a real mole fraction:
    # negative values previously fell through the x <= 0 zero-inventory
    # branch as a=0 with in-domain status. NaN/inf and X > 1 already fail
    # later on the coefficient path via table_gamma_effective; refuse them
    # here so the zero-inventory branch cannot rewrite garbage to zero.
    if not math.isfinite(x_single_cation) or x_single_cation < 0.0 or x_single_cation > 1.0:
        raise ValueError(
            "cation_mol_fraction for "
            f"{parent!r} must be finite and within [0, 1]"
        )

    # b-133 owns a temperature-qualified P2O5 activity for the real carrier
    # rail. Legacy equilibrium callers do not supply temperature; silently
    # activating the new coefficient there perturbs established redox.
    p2o5_temperature_required = (
        parent == "P2O5" and resolved_temperature_K is None
    )
    if parent == "P2O5":
        coeff = None if p2o5_temperature_required else P2O5_ACTIVITY_COEFFICIENT
    else:
        coeff = MELT_OXIDE_ACTIVITY_COEFFICIENTS.get(parent)

    if coeff is None:
        if x_single_cation <= 0.0:
            return None
        cations = MELT_OXIDE_CATIONS_PER_FORMULA.get(parent, 1.0)
        component = parent if cations == 1.0 else f"{parent}:single_cation"
        if p2o5_temperature_required:
            warning = (
                "melt_oxide_activity unity-gamma fallback: P2O5 literature "
                "gamma requires temperature_K; result is non-authoritative"
            )
            citation = (
                "ASSUMED unity fallback; temperature_K required for the "
                "Turkdogan/Sossi-Fegley P2O5 gamma envelope"
            )
            return MeltOxideActivity(
                parent,
                component,
                1.0,
                x_single_cation,
                x_single_cation,
                citation,
                warning,
                effective_gamma=1.0,
                activity_model=MELT_OXIDE_IDEAL_SOLUTION_MODEL,
                evidence_tier=MELT_OXIDE_IDEAL_ASSERTION_TIER,
                temperature_K=resolved_temperature_K,
                authority_status="assumed_unity_fallback_non_authoritative",
            )
        warning = (
            "declared_ideal_solution_activity_assertion: "
            f"parent_oxide={parent} gamma=1.0 "
            f"evidence_tier={MELT_OXIDE_IDEAL_ASSERTION_TIER}"
        )
        return MeltOxideActivity(
            parent,
            component,
            1.0,
            x_single_cation,
            x_single_cation,
            "No external gamma coefficient; explicit ideal-solution assertion",
            warning,
            effective_gamma=1.0,
            activity_model=MELT_OXIDE_IDEAL_SOLUTION_MODEL,
            evidence_tier=MELT_OXIDE_IDEAL_ASSERTION_TIER,
            temperature_K=resolved_temperature_K,
            # The dataclass default is "temperature_not_supplied", which is
            # the WRONG REASON here and had been shipping on this path.
            # Temperature is irrelevant when NO gamma coefficient exists for
            # this parent at any temperature -- a consumer reading
            # "temperature_not_supplied" would reasonably conclude that
            # supplying T makes the value authoritative, and it never will.
            # The P2O5 branch a few lines above already marks its own unity
            # fallback non-authoritative; this branch was the asymmetric one.
            # Same shape as the "adapter not available" mislabel: a specific,
            # checkable, false statement about WHY.
            authority_status="declared_ideal_no_gamma_coefficient_non_authoritative",
        )

    activity_authority_status = "temperature_not_supplied"
    activity_warning = None
    if resolved_temperature_K is not None:
        comparison_range = coeff.comparison_range_K
        if comparison_range is None:
            activity_authority_status = (
                "gamma_band_unknown_status_bearing_non_authoritative"
            )
            activity_warning = (
                "band_unknown: constant_gamma remains predictive; "
                f"parent_oxide={parent} "
                f"temperature_K={resolved_temperature_K:.3f} cannot_certify"
            )
        else:
            low, high = comparison_range
            if low <= resolved_temperature_K <= high:
                activity_authority_status = "in_gamma_domain"
            else:
                activity_authority_status = (
                    "out_of_gamma_domain_status_bearing_non_authoritative"
                )
                activity_warning = (
                    "constant_gamma_extrapolated_out_of_domain: "
                    f"parent_oxide={parent} "
                    f"temperature_K={resolved_temperature_K:.3f} "
                    f"valid_range_K=[{low:.12g}, {high:.12g}] cannot_certify"
                )

    if x_single_cation <= 0.0:
        return MeltOxideActivity(
            parent,
            coeff.single_cation_component,
            coeff.gamma,
            0.0,
            0.0,
            coeff.citation,
            activity_warning,
            effective_gamma=table_gamma_effective(coeff.gamma, 0.0),
            temperature_K=resolved_temperature_K,
            valid_range_K=coeff.comparison_range_K,
            authority_status=activity_authority_status,
        )

    effective_gamma = table_gamma_effective(coeff.gamma, x_single_cation)
    activity = effective_gamma * x_single_cation
    return MeltOxideActivity(
        parent,
        coeff.single_cation_component,
        coeff.gamma,
        x_single_cation,
        activity,
        coeff.citation,
        activity_warning,
        effective_gamma=effective_gamma,
        temperature_K=resolved_temperature_K,
        valid_range_K=coeff.comparison_range_K,
        authority_status=activity_authority_status,
    )


@dataclass(frozen=True)
class OxideActivityVapour:
    """Flagged pure-oxide-table vapour pressure for one bulk, or a typed refusal."""

    pressure_Pa: float | None
    authority: str
    ideal: bool
    original_reason: str
    parent_oxide: str | None
    activity: float | None
    refusal_reason: str | None
    notice: str
    species_key: str | None
    gamma: float | None
    citation: str | None
    pO2_bar: float | None
    band: str | None
    certified_band_wt_pct: tuple[float, float] | None
    detail: str | None = None
    temperature_band_K: tuple[float, float] | None = None


class _InputRefusal(Exception):
    def __init__(self, reason: str, detail: str | None = None) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(reason if detail is None else f"{reason}: {detail}")


def _refused_oxide_activity_vapour(
    original_reason: str,
    refusal_reason: str,
    detail: str | None = None,
) -> OxideActivityVapour:
    return OxideActivityVapour(
        pressure_Pa=None,
        authority="refused",
        ideal=False,
        original_reason=original_reason,
        parent_oxide=None,
        activity=None,
        refusal_reason=refusal_reason,
        notice="",
        species_key=None,
        gamma=None,
        citation=None,
        pO2_bar=None,
        band=None,
        certified_band_wt_pct=None,
        detail=detail,
    )


def _certified_sio2_band(
    certified_band_wt_pct: tuple[float, float],
) -> tuple[float, float]:
    """The commissioning band passed in by the score path. No default."""

    try:
        low, high = certified_band_wt_pct
        low_wt = float(low)
        high_wt = float(high)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "certified_band_wt_pct must be a finite ascending SiO2 wt% pair"
        ) from exc
    if (
        not math.isfinite(low_wt)
        or not math.isfinite(high_wt)
        or not low_wt < high_wt
    ):
        raise ValueError(
            "certified_band_wt_pct must be a finite ascending SiO2 wt% pair"
        )
    return low_wt, high_wt


def _finite_float(value: object, label: str) -> float:
    if isinstance(value, bool):
        raise _InputRefusal("non_numeric", label)
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise _InputRefusal("non_numeric", label) from exc
    if not math.isfinite(number):
        raise _InputRefusal("non_numeric", label)
    return number


def _wt_pct_to_mole_account(
    composition_wt_pct: Mapping[str, object],
) -> dict[str, float]:
    """Mole fractions from wt%. An unparseable component refuses the bulk.

    ``project_oxide_composition`` owns the molar mass. This module does not
    import ``oxide_molar_mass_g_mol``: that helper sits a layer above chemistry.
    """

    from simulator.accounting.exceptions import AccountingError
    from simulator.accounting.formulas import project_oxide_composition

    if not isinstance(composition_wt_pct, Mapping) or not composition_wt_pct:
        raise _InputRefusal("no_usable_composition", "empty_composition")
    cleaned: dict[str, float] = {}
    for raw_name, raw_amount in composition_wt_pct.items():
        amount = _finite_float(raw_amount, str(raw_name))
        if amount < 0.0:
            raise _InputRefusal("no_usable_composition", f"negative:{raw_name}")
        if amount == 0.0:
            continue
        cleaned[str(raw_name)] = amount
    if not cleaned:
        raise _InputRefusal("no_usable_composition", "empty_composition")
    try:
        projected = project_oxide_composition(cleaned, source_basis="wt_pct")
    except AccountingError as exc:
        raise _InputRefusal("no_usable_composition", str(exc)) from exc
    if not projected:
        raise _InputRefusal("no_usable_composition", "empty_composition")
    return projected


def _legacy_group(legacy: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    group = legacy.get(name) or {}
    if not isinstance(group, Mapping):
        return {}
    return group


def _legacy_row(
    group: Mapping[str, Any],
    key: str,
) -> Mapping[str, Any] | None:
    if key not in group:
        return None
    row = group[key] or {}
    if not isinstance(row, Mapping):
        return {}
    return row


def _resolve_legacy_species(
    formula: str,
    legacy: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any]] | str | None:
    """Legacy-view key for a reported gas formula.

    ``effective_equilibrium_pressure_Pa`` looks up that key, not the chemical
    formula. CaO(g) is ``CaO_gas``. An ambiguous formula match is refused
    rather than picked.
    """

    text = str(formula).strip()
    if text.endswith("(g)"):
        text = text[:-3].strip()
    if text.endswith("_gas"):
        text = text[:-4].strip()
    if not text:
        return None
    metals = _legacy_group(legacy, "metals")
    oxides = _legacy_group(legacy, "oxide_vapors")

    def lookup(key: str) -> tuple[str, Mapping[str, Any]] | None:
        for group in (metals, oxides):
            row = _legacy_row(group, key)
            if row is not None:
                return key, row
        return None

    found = lookup(text)
    if found is None:
        found = lookup(f"{text}_gas")
    if found is not None:
        return found
    matches: list[tuple[str, Mapping[str, Any]]] = []
    for group in (metals, oxides):
        for key, raw in group.items():
            row = raw or {}
            if isinstance(row, Mapping) and str(row.get("formula") or "") == text:
                matches.append((str(key), row))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        return "ambiguous"
    return None


def _declared_parent_oxide(
    requested_formula: str,
    row: Mapping[str, Any],
) -> str | None:
    """Catalog parent, or the formula itself when that formula is an oxide.

    A metal row with no ``parent_oxide`` is not given one by guessing.
    """

    parent = row.get("parent_oxide")
    if isinstance(parent, str) and parent.strip():
        return parent.strip()
    for candidate in (str(row.get("formula") or ""), requested_formula):
        if (
            candidate
            and _cations_per_oxide(candidate, parse_untabulated_oxides=True)
            is not None
        ):
            return candidate
    return None


_PARENT_OXIDE_SOURCE_BASIS = "parent_oxide"


def _row_uses_parent_oxide_basis(row: Mapping[str, Any]) -> bool:
    """The one read of ``source_activity_basis``.

    The builtin vapour engine and this bridge both pass the result to a
    compiled evaluator that applies its own exponent. A second read would
    let one caller pre-raise Al2O while the other passes a_AlO1.5.
    """

    return row.get("source_activity_basis") == _PARENT_OXIDE_SOURCE_BASIS


def vapour_compiled_source_activity(
    resolved: MeltOxideActivity,
    row: Mapping[str, Any],
) -> float:
    """Activity a compiled vapour evaluator raises to its own power.

    Default rows, including M2O3 and M2O gases whose component is the
    single-cation oxide, pass ``gamma * x`` on that component. Al2O is
    ``a_AlO1.5^2``: the evaluator stores the square. ``source_activity_basis:
    parent_oxide`` passes ``a_single**cations`` (``thermodynamic_parent_activity``)
    and the evaluator still applies its exponent once. Raising to the cation
    count before a default row stores ``a**(cations * exponent)``.

    Both activities are dimensionless. ``a_single = 1`` is source activity 1
    on either basis, so a pure oxide recovers the table pressure.
    """

    if _row_uses_parent_oxide_basis(row):
        return float(resolved.thermodynamic_parent_activity())
    return float(resolved.activity)


def vapour_legacy_oxide_activity(
    resolved: MeltOxideActivity,
    row: Mapping[str, Any],
    exponent: float,
) -> float:
    """Legacy Antoine base. The parent-oxide basis is the compiled source.

    A default legacy row declares an exponent-adjusted compatibility base:
    ``a_single ** (1/exponent)``, so raising to ``exponent`` returns
    ``a_single`` once. The compiled path does not use this value.
    """

    if _row_uses_parent_oxide_basis(row):
        return vapour_compiled_source_activity(resolved, row)
    return float(resolved.equivalent_parent_activity(exponent))


def _parent_activity_rows(
    account_mol: Mapping[str, float],
    fractions: Mapping[str, float],
    temperature_K: float,
) -> dict[str, MeltOxideActivity]:
    """Single-cation activity for each placed oxide. No cation-power here.

    The species row chooses the source activity. Gamma is the existing
    table, or 1 when that table has no row.
    """

    rows: dict[str, MeltOxideActivity] = {}
    for oxide in fractions:
        resolved = melt_oxide_activity(
            oxide,
            account_mol,
            cation_mol_fraction=fractions,
            temperature_K=temperature_K,
        )
        if resolved is None or resolved.activity <= 0.0:
            continue
        if not math.isfinite(resolved.activity):
            continue
        rows[oxide] = resolved
    return rows


def _continuation_band(
    continuation: list[tuple[bool, tuple[float, float]]],
) -> tuple[float, float] | None:
    """Catalog temperature band when this evaluation continued out of range."""

    if not continuation or not continuation[0][0]:
        return None
    low, high = continuation[0][1]
    return (float(low), float(high))


def _activity_corrected_pressure_Pa(
    species_key: str,
    temperature_K: float,
    pO2_bar: float,
    source_activity: float,
    vapor_pressure_data: Mapping[str, Any],
) -> tuple[float, tuple[float, float] | None]:
    """Catalog pressure, with one congruent a^1 extension when a is ignored.

    ``source_activity`` is ``vapour_compiled_source_activity``: the evaluator
    applies its exponent. The catalog applies ``activity_exponent * log10(a)``
    only when the exponent is non-zero. A second call at a=1 that returns
    the same pressure is that ignored-activity case. Multiplying once by the
    source activity is the congruent extension. A pressure that already moved
    with a already contains a^ν and must not be multiplied again. a=1 is
    identity. The temperature band is the compiled evaluator's certified
    range when the evaluation continued outside it.
    """

    from simulator.chemistry.ellingham_graph import effective_equilibrium_pressure_Pa

    activity = float(source_activity)
    continuation: list[tuple[bool, tuple[float, float]]] = []
    pressure = float(
        effective_equilibrium_pressure_Pa(
            species_key,
            temperature_K,
            pO2_bar,
            vapor_pressure_data=vapor_pressure_data,
            a_oxide=activity,
            continuation=continuation,
        )
    )
    band = _continuation_band(continuation)
    if activity == 1.0:
        return pressure, band
    pure = float(
        effective_equilibrium_pressure_Pa(
            species_key,
            temperature_K,
            pO2_bar,
            vapor_pressure_data=vapor_pressure_data,
            a_oxide=1.0,
        )
    )
    if pressure == pure:
        return pure * activity, band
    return pressure, band


def _table_pressure_Pa(
    species_key: str,
    temperature_K: float,
    pO2_bar: float,
    source_activity: float,
    vapor_pressure_data: Mapping[str, Any],
) -> tuple[float, tuple[float, float] | None]:
    from simulator.chemistry.ellingham_graph import EllinghamPressureRefusal
    from simulator.vapour_rail.catalog import CatalogCompileError, HotTrainInapplicable

    try:
        return _activity_corrected_pressure_Pa(
            species_key,
            temperature_K,
            pO2_bar,
            source_activity,
            vapor_pressure_data,
        )
    except HotTrainInapplicable as exc:
        raise _NoVapourPressureRow(str(exc)) from exc
    except EllinghamPressureRefusal as exc:
        if _message_requires_oxygen(str(exc)):
            raise _MissingPO2(str(exc)) from exc
        raise _NoVapourPressureRow(str(exc)) from exc
    except CatalogCompileError as exc:
        if _message_requires_oxygen(str(exc)):
            raise _MissingPO2(str(exc)) from exc
        raise _NoVapourPressureRow(str(exc)) from exc


def _message_requires_oxygen(message: str) -> bool:
    text = message.lower()
    return "requires" in text and ("po2" in text or "oxygen" in text)


def _vapour_authority(
    parent_oxide: str,
    temperature_K: float,
    resolved: MeltOxideActivity,
) -> tuple[str, bool]:
    """bridge when a cited gamma covers T; otherwise extrapolated.

    A rounded midpoint has no ``valid_range_K``, so it does not cover T.
    A temperature outside a set range is the same: the citation does not
    cover it. No gamma row is the ideal assertion, still extrapolated.
    """

    coeff = melt_oxide_activity_coefficient(parent_oxide)
    ideal = (
        coeff is None
        or resolved.activity_model == MELT_OXIDE_IDEAL_SOLUTION_MODEL
    )
    if coeff is None or coeff.valid_range_K is None:
        return "extrapolated", ideal
    comparison_range = coeff.comparison_range_K
    assert comparison_range is not None
    low, high = comparison_range
    if low <= temperature_K <= high:
        return "bridge", ideal
    return "extrapolated", ideal


def _bridge_notice_text(
    *,
    original_reason: str,
    authority: str,
    low_wt_pct: float,
    high_wt_pct: float,
    ideal_oxides: tuple[str, ...],
) -> tuple[str, str]:
    band = f"SiO2 [{low_wt_pct:g}, {high_wt_pct:g}] wt%"
    text = (
        f"original_reason={original_reason}; authority={authority}; "
        f"certified_band={band}; activity is not a MELTS activity"
    )
    if ideal_oxides:
        text += "; ideal (gamma=1) for " + ", ".join(ideal_oxides)
    return text, band


def _balance_gases(
    legacy: Mapping[str, Any],
    parent_rows: Mapping[str, MeltOxideActivity],
    temperature_K: float,
    vapor_pressure_data: Mapping[str, Any],
) -> list[tuple[str, str, float, str]]:
    """Hot-train gases whose parent oxide is in the bulk and that evaluate.

    Each gas passes ``vapour_compiled_source_activity`` for its own row.
    A default M2O or M2O3 row passes the single-cation activity. A
    ``parent_oxide`` row passes ``a_single**cations``. O2 is the balance
    variable and is not taken from the vapour table. A species that raises
    at the probe pO2 is omitted. A later raise is the caller's
    oxygen_balance_unsolved refusal.
    """

    included: list[tuple[str, str, float, str]] = []
    seen: set[str] = set()
    for name in ("metals", "oxide_vapors"):
        for key, raw in _legacy_group(legacy, name).items():
            row = raw or {}
            if not isinstance(row, Mapping):
                continue
            if str(row.get("consumer_status") or "").lower() == "inactive":
                continue
            parent = row.get("parent_oxide")
            if not isinstance(parent, str) or parent not in parent_rows:
                continue
            formula = str(row.get("formula") or "")
            if (
                not formula
                or formula == "O2"
                or formula in seen
                or _SIMPLE_GAS_FORMULA.fullmatch(formula) is None
            ):
                continue
            activity = vapour_compiled_source_activity(parent_rows[parent], row)
            try:
                probe, _band = _table_pressure_Pa(
                    str(key),
                    temperature_K,
                    1.0e-8,
                    activity,
                    vapor_pressure_data,
                )
            except (_NoVapourPressureRow, _MissingPO2):
                continue
            if not math.isfinite(probe) or probe < 0.0:
                continue
            seen.add(formula)
            included.append((formula, str(key), activity, parent))
    return included


def oxide_activity_vapour_bridge_reason(
    *,
    refusal_reason: str | None,
    engine_reason: str | None,
    detail: str | None,
) -> str | None:
    """Admit one vapour bridge, or refuse.

    Both score sites call this and no other copy of the token set. The
    failure a second copy would hide is one site bridging a row the other
    still refuses. Mixed starting-cell grids stay refused. The guard list
    is read only after its marker: the preamble contains ``[-30, 0]``.
    """

    specific = str(engine_reason or "")
    if specific in _BRIDGE_ENGINE_REASONS:
        return specific
    if str(refusal_reason or "") == _SILICATE_WINDOW_BRACKET_REASON:
        return "silicate_window"
    text = str(detail or "")
    marker = text.find(_GUARD_REFUSAL_MARKER)
    if marker < 0:
        return None
    tail = text[marker + len(_GUARD_REFUSAL_MARKER):].strip()
    entries = [part.strip() for part in tail.split(", ") if part.strip()]
    if len(entries) != 1:
        return None
    match = re.fullmatch(r"(.+): (\d+)", entries[0])
    if match is None:
        return None
    body = match.group(1)
    if ": " not in body:
        return None
    guarded = body.split(": ", 1)[1]
    if guarded in _BRIDGE_ENGINE_REASONS:
        return guarded
    return None


def predict_oxide_activity_vapour(
    species: str,
    composition_wt_pct: Mapping[str, float],
    temperature_K: float,
    pO2_bar: float | None,
    *,
    original_reason: str,
    certified_band_wt_pct: tuple[float, float],
    oxygen_balance: Callable[..., float] | None = None,
) -> OxideActivityVapour:
    """p_species from the existing gamma table and the pure-oxide vapour table.

    For MO(l) ⇌ M(g) + ½O2, K(T) = (p_M / P0) * (pO2 / P0)^(1/2) / a_MO,
    so p_M = K(T) * a_MO * P0 / (pO2 / P0)^(1/2). P0 is inside the catalog
    K. Oxide gas uses the same relation with that reaction's stoichiometry:
    CaO(l) ⇌ CaO(g) has no O2 term, so p_CaO = K(T) * a_CaO. a_MO and
    pO2/P0 are dimensionless; the catalog returns pascals.

    a_i = gamma_i * x_i is the single-cation activity. gamma_i is the
    existing table, or 1 when the table has no row. A row without
    ``source_activity_basis: parent_oxide`` passes a_i, and the evaluator
    applies its exponent once: Al2O is a_AlO1.5^2, so this function does
    not square first. M2O and M2O3 gases on that default basis are the
    same rule. A parent_oxide row passes a_i**cations
    (``thermodynamic_parent_activity``); the evaluator still applies its
    own exponent once. a_i = 1 is source activity 1 on either basis, so a
    pure oxide recovers the table. The score path passes the MELTS SiO2
    certified band; this function does not re-hardcode it. A catalog
    temperature outside the species band is returned on
    ``temperature_band_K`` and the authority is extrapolated.

    ``oxygen_balance(species_parents, model_pa)`` returns pO2 in bar.
    ``model_pa(pO2_bar)`` returns partial pressures in pascals, including
    O2 = pO2. Chemistry does not import the oxygen-balance solver.
    """

    reason_text = str(original_reason)
    low_wt, high_wt = _certified_sio2_band(certified_band_wt_pct)
    try:
        temperature = _finite_float(temperature_K, "temperature_K")
        if temperature <= 0.0:
            raise _InputRefusal("no_temperature", "temperature_K")
        account = _wt_pct_to_mole_account(composition_wt_pct)
        if pO2_bar is not None:
            supplied_pO2 = _finite_float(pO2_bar, "pO2_bar")
            if supplied_pO2 <= 0.0:
                raise _InputRefusal("non_numeric", "pO2_bar")
        else:
            supplied_pO2 = None
    except _InputRefusal as exc:
        return _refused_oxide_activity_vapour(reason_text, exc.reason, exc.detail)

    if not isinstance(species, str) or not species.strip():
        return _refused_oxide_activity_vapour(
            reason_text, "no_vapour_pressure_row", "species_missing"
        )

    fractions = single_cation_mole_fractions(
        account, parse_untabulated_oxides=True
    )
    unplaced = sorted(name for name in account if name not in fractions)
    if unplaced or not fractions:
        return _refused_oxide_activity_vapour(
            reason_text,
            "no_usable_composition",
            "unplaced:" + ",".join(unplaced),
        )
    activity_rows = _parent_activity_rows(account, fractions, temperature)
    from simulator.chemistry.ellingham_graph import _load_default_vapor_pressure_data
    from simulator.vapour_rail.catalog import vapor_pressure_legacy_view

    payload = _load_default_vapor_pressure_data()
    legacy = vapor_pressure_legacy_view(payload)
    resolved_species = _resolve_legacy_species(species, legacy)
    if resolved_species == "ambiguous":
        return _refused_oxide_activity_vapour(
            reason_text, "no_vapour_pressure_row", "ambiguous_species"
        )
    if not isinstance(resolved_species, tuple):
        return _refused_oxide_activity_vapour(
            reason_text, "no_vapour_pressure_row", species.strip()
        )
    species_key, row = resolved_species
    parent = _declared_parent_oxide(species.strip(), row)
    if parent is None or parent not in activity_rows:
        return _refused_oxide_activity_vapour(
            reason_text, "no_usable_composition", "parent_oxide_absent"
        )
    resolved = activity_rows[parent]
    source_activity = vapour_compiled_source_activity(resolved, row)
    authority, ideal = _vapour_authority(parent, temperature, resolved)

    def pressure_at(
        p_bar: float,
    ) -> tuple[float, tuple[float, float] | None]:
        return _table_pressure_Pa(
            species_key, temperature, p_bar, source_activity, payload
        )

    try:
        if supplied_pO2 is not None:
            used_pO2 = supplied_pO2
        elif oxygen_balance is not None:
            included = _balance_gases(
                legacy, activity_rows, temperature, payload
            )
            # Parents are the oxide each gas was admitted under. O2 is the
            # balance variable, parentless, so its exponent is y/2.
            species_parents: dict[str, str | None] = {
                formula: gas_parent
                for formula, _key, _activity, gas_parent in included
            }
            species_parents["O2"] = None

            def model_pa(commanded_pO2_bar: float) -> dict[str, float]:
                oxygen = float(commanded_pO2_bar)
                pressures: dict[str, float] = {}
                for formula, key, activity, _gas_parent in included:
                    gas_pressure, _band = _activity_corrected_pressure_Pa(
                        key, temperature, oxygen, activity, payload
                    )
                    if not math.isfinite(gas_pressure) or gas_pressure < 0.0:
                        raise OxideActivityVapourBalanceError(
                            f"non-finite pressure for {formula}"
                        )
                    pressures[formula] = gas_pressure
                pressures["O2"] = oxygen * PA_PER_BAR
                return pressures

            try:
                used_pO2 = float(oxygen_balance(species_parents, model_pa))
            except (
                OxideActivityVapourBalanceError,
                TypeError,
                ValueError,
                OverflowError,
            ) as exc:
                return _refused_oxide_activity_vapour(
                    reason_text, "oxygen_balance_unsolved", str(exc)
                )
            if not math.isfinite(used_pO2) or used_pO2 <= 0.0:
                return _refused_oxide_activity_vapour(
                    reason_text,
                    "oxygen_balance_unsolved",
                    f"pO2_bar={used_pO2!r}",
                )
        else:
            # Two commands. Equal pressures mean the row does not use pO2,
            # including an SiO row whose stored exponent is 0 but whose
            # pressure still moves. A dummy pO2 is then safe. A difference
            # is a missing oxygen fugacity, not a default.
            low, _low_band = pressure_at(1.0e-6)
            high, _high_band = pressure_at(1.0e-3)
            if low != high:
                return _refused_oxide_activity_vapour(
                    reason_text, "missing_pO2", species_key
                )
            used_pO2 = 1.0
        pressure, temperature_band = pressure_at(used_pO2)
    except _MissingPO2 as exc:
        return _refused_oxide_activity_vapour(
            reason_text, "missing_pO2", str(exc)
        )
    except _NoVapourPressureRow as exc:
        return _refused_oxide_activity_vapour(
            reason_text, "no_vapour_pressure_row", str(exc)
        )
    if not math.isfinite(pressure) or pressure < 0.0:
        return _refused_oxide_activity_vapour(
            reason_text, "non_numeric", f"pressure_Pa={pressure!r}"
        )
    if temperature_band is not None:
        # The catalog continued outside its certified temperature band.
        # A gamma citation inside its own range does not restore bridge.
        authority = "extrapolated"

    ideal_oxides = tuple(
        sorted(
            oxide
            for oxide in fractions
            if melt_oxide_activity_coefficient(oxide) is None
        )
    )
    notice, band = _bridge_notice_text(
        original_reason=reason_text,
        authority=authority,
        low_wt_pct=low_wt,
        high_wt_pct=high_wt,
        ideal_oxides=ideal_oxides,
    )
    gamma = (
        resolved.gamma
        if resolved.effective_gamma is None
        else resolved.effective_gamma
    )
    return OxideActivityVapour(
        pressure_Pa=pressure,
        authority=authority,
        ideal=ideal,
        original_reason=reason_text,
        parent_oxide=parent,
        activity=source_activity,
        refusal_reason=None,
        notice=notice,
        species_key=species_key,
        gamma=gamma,
        citation=resolved.citation,
        pO2_bar=used_pO2,
        band=band,
        certified_band_wt_pct=(low_wt, high_wt),
        detail=None,
        temperature_band_K=temperature_band,
    )


def na_reductant_activity_shift_kj_per_mol_o2(
    temperature_K: float,
    account_mol: Mapping[str, float] | None = None,
) -> float:
    """Na2O Ellingham-row shift from a_NaO0.5 on the per-mol-O2 basis.

    ``account_mol is None`` is the explicit no-composition path: the
    shipped Na table gamma is used as the activity. A provided mapping
    that does not resolve a Na2O activity (empty inventory, or no
    recognized parent oxides) is not treated as that fallback.
    """

    temperature = float(temperature_K)
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError("temperature_K must be finite and positive")
    gamma = MELT_OXIDE_ACTIVITY_COEFFICIENTS["Na2O"].gamma
    if account_mol is None:
        activity = gamma
    else:
        resolved = melt_oxide_activity(
            "Na2O", account_mol, temperature_K=temperature
        )
        if resolved is None:
            raise ValueError(
                "account_mol was provided but did not resolve a Na2O "
                "activity; pass None to use the table-gamma activity fallback"
            )
        activity = resolved.activity
    if activity <= 0.0:
        return float("-inf")

    # For 4 Na + O2 -> 2 Na2O = 4 NaO0.5, the product activity term is
    # RT ln(a^4) = 4 RT ln(a) on the per-mol-O2 Ellingham basis.
    return 4.0 * R_KJ_PER_MOL_K * temperature * math.log(activity)
