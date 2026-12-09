"""Ideal-mixing valence of condensed multivalent oxides.

Premise. The homogeneous equilibrium

    M^(n)O_(n/2) + (m − n)/4 O2 = M^(m)O_(m/2)

is evaluated at the JANAF standard pressure p° = 1 bar. ΔG°(T) is the
difference of formation Gibbs energies per mole of metal, taken from
NIST-JANAF condensed-oxide tables already owned in this repository.
No coefficient is fit to a scored observation. A published log-fO2
slope from one of those observations is not an input.

Algebra. With the stated-default activity model a_i = x_i (ideal mixing
of the one-cation oxides),

    K = exp(−ΔG° / RT) = a_ox / (a_red · fO2^ν) = x_ox / (x_red · fO2^ν)

and the cation ratio is n_m / n_n = x_m / x_n = K · fO2^ν, where
ν = (m − n)/4 and fO2 is the fugacity relative to 1 bar. A closed set
of oxidation states is written relative to the lowest state in the
thermochemical set, then projected onto the printed basis (ratio,
log10 ratio, fraction of the total element, or average oxidation
state). A third state cancels in a pairwise ratio, so that pair still
has slope ν.

Units. ΔfG° is kJ/mol, T is K, fO2 is dimensionless (bar / 1 bar), K is
dimensionless. The projected ratio and fraction are dimensionless. The
average oxidation state is electrons per cation. log10 K is the
caller's ``log10K_from_delta_fG_kJ_mol`` (CODATA R). This module does
not import it: chemistry cannot depend on the battery. The JANAF
transcription constant is not used: this is a cross-source evaluation,
not a check that a printed JANAF log K column was transcribed.

Sanity. For ideal mixing, d log10(n_m / n_n) / d log10 fO2 = (m − n)/4.
One-electron Ti4+/Ti3+ therefore has slope 1/4. As fO2 → 0 the reduced
state dominates; as fO2 → ∞ the oxidized state dominates. Flipping the
sign of (m − n)/4 reverses that limit.

The thermochemical set is every pure condensed oxide with a JANAF ΔfG°
table for one oxidation state. CrO, CrO2 and CrO3 are gases, so they
are not a melt couple against Cr2O3. Co3O4 is a mixed Co2+/Co3+ spinel,
not a Co3+ oxide. Eu, Ce, Mn, Sn, S, Sb and Ni have no condensed JANAF
oxide table here. Those elements stay refusals. CuO has no liquid
table, so Cu+/Cu2+ uses the two crystal tables and is flagged as a
crystal standard state. ``fo2_buffers._janaf_log`` is an older JANAF
chord used by buffer curves; this module calls the janaf owner instead
of adding a third interpolator, and does not retarget that buffer copy.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from simulator.battery.enums import ValenceDenominatorKind, ValenceValueForm
from simulator.reference_data.janaf import (
    JanafParseError,
    _formation_gibbs_rows_kj_per_mol,
    _interpolate_formation_gibbs,
)

ACTIVITY_MODEL = (
    "ideal mixing of one-cation oxides, a_i = x_i (stated default)"
)
VERSION = "janaf-ideal-oxide-valence"


@dataclass(frozen=True)
class _CondensedOxide:
    element: str
    oxidation_state: int
    table_id: str
    phase: str
    cations: int
    formula: str


# Per-mole-metal ΔfG° is the table value divided by ``cations``.
_OXIDES: tuple[_CondensedOxide, ...] = (
    _CondensedOxide("Ti", 2, "O-020", "l", 1, "TiO"),
    _CondensedOxide("Ti", 3, "O-060", "l", 2, "Ti2O3"),
    _CondensedOxide("Ti", 4, "O-044", "l", 1, "TiO2"),
    _CondensedOxide("V", 2, "O-024", "l", 1, "VO"),
    _CondensedOxide("V", 3, "O-063", "l", 2, "V2O3"),
    _CondensedOxide("V", 4, "O-074", "l", 2, "V2O4"),
    _CondensedOxide("V", 5, "O-085", "l", 2, "V2O5"),
    _CondensedOxide("Cu", 1, "Cu-019", "cr", 2, "Cu2O"),
    _CondensedOxide("Cu", 2, "Cu-015", "cr", 1, "CuO"),
)
_GROUPED: dict[str, list[_CondensedOxide]] = {}
for _oxide in _OXIDES:
    _GROUPED.setdefault(_oxide.element, []).append(_oxide)
_BY_ELEMENT: dict[str, tuple[_CondensedOxide, ...]] = {
    element: tuple(oxides) for element, oxides in _GROUPED.items()
}
del _GROUPED


def oxygen_exponent(oxidized: int, reduced: int) -> Decimal:
    """ν = (m − n)/4 for M^(n) + ν O2 = M^(m), per mole of metal."""

    return Decimal(oxidized - reduced) / Decimal(4)


def _relative_cation_amount(
    equilibrium_constant: Decimal,
    fo2_bar: Decimal,
    exponent: Decimal,
) -> Decimal:
    """n ∝ K · fO2^ν. The fO2 power lives only here."""

    return equilibrium_constant * (fo2_bar ** exponent)


@dataclass(frozen=True)
class OxideValenceResult:
    value: Decimal
    authority: str
    temperature_band_K: tuple[Decimal, Decimal] | None
    extrapolated: bool
    crystal_standard_state: bool
    states: tuple[int, ...]
    tables: tuple[str, ...]
    phases: tuple[str, ...]
    formulas: tuple[str, ...]
    activity_model: str
    band_reason: str


@dataclass(frozen=True)
class OxideValenceRefusal:
    reason: str
    detail: str


def _gibbs_per_metal(
    oxide: _CondensedOxide,
    temperature_K: Decimal,
) -> tuple[Decimal, tuple[Decimal, Decimal], bool] | OxideValenceRefusal:
    """Table ΔfG° / cations, the printed span, and whether T is outside it."""

    try:
        rows, missing = _formation_gibbs_rows_kj_per_mol(oxide.table_id)
    except (JanafParseError, ValueError, OSError) as exc:
        return OxideValenceRefusal(
            "janaf_formation_gibbs_unavailable",
            f"{oxide.table_id}: {exc}",
        )
    span = (rows[0][0], rows[-1][0])
    outside = temperature_K < span[0] or temperature_K > span[-1]
    try:
        table_gibbs = _interpolate_formation_gibbs(
            rows,
            temperature_K,
            missing,
            extrapolate=outside,
        )
    except (JanafParseError, ValueError) as exc:
        return OxideValenceRefusal(
            "janaf_formation_gibbs_unavailable",
            f"{oxide.table_id} at {temperature_K} K: {exc}",
        )
    if not table_gibbs.is_finite():
        return OxideValenceRefusal(
            "janaf_formation_gibbs_unavailable",
            f"{oxide.table_id} ΔfG° is not finite at {temperature_K} K",
        )
    return table_gibbs / Decimal(oxide.cations), span, outside


def _project(
    amounts: dict[int, Decimal],
    *,
    numerator_states: tuple[int, ...],
    denominator_kind: ValenceDenominatorKind,
    denominator_state: int | None,
    value_form: ValenceValueForm,
) -> Decimal | OxideValenceRefusal:
    total = sum(amounts.values(), Decimal(0))
    if not total.is_finite() or total <= 0:
        return OxideValenceRefusal(
            "predicted_valence_nonpositive_or_nonfinite",
            "closed cation amounts do not sum to a positive finite total",
        )
    if value_form is ValenceValueForm.AVERAGE_OXIDATION_STATE:
        if (
            numerator_states
            or denominator_kind is not ValenceDenominatorKind.TOTAL_ELEMENT
        ):
            return OxideValenceRefusal(
                "valence_basis_not_projected",
                "an average oxidation state has an empty numerator and a "
                "total-element denominator",
            )
        value = sum(
            (Decimal(state) * amount for state, amount in amounts.items()),
            Decimal(0),
        ) / total
        if not value.is_finite() or value <= 0:
            return OxideValenceRefusal(
                "predicted_valence_nonpositive_or_nonfinite",
                "average oxidation state is not a positive finite number",
            )
        return value
    if len(numerator_states) != 1:
        return OxideValenceRefusal(
            "valence_basis_not_projected",
            "the printed numerator is not one oxidation state",
        )
    numerator = numerator_states[0]
    if numerator not in amounts:
        return OxideValenceRefusal(
            "oxidation_state_not_in_thermochemical_set",
            f"numerator oxidation state {numerator} has no condensed JANAF oxide",
        )
    if value_form is ValenceValueForm.FRACTION:
        if denominator_kind is not ValenceDenominatorKind.TOTAL_ELEMENT:
            return OxideValenceRefusal(
                "valence_basis_not_projected",
                "a fraction must use the total element as its denominator",
            )
        value = amounts[numerator] / total
    elif value_form in {
        ValenceValueForm.RATIO,
        ValenceValueForm.LOG10_RATIO,
    }:
        if (
            denominator_kind is not ValenceDenominatorKind.OXIDATION_STATE
            or denominator_state is None
        ):
            return OxideValenceRefusal(
                "valence_basis_not_projected",
                "a ratio must name one denominator oxidation state",
            )
        if denominator_state not in amounts:
            return OxideValenceRefusal(
                "oxidation_state_not_in_thermochemical_set",
                f"denominator oxidation state {denominator_state} has no "
                "condensed JANAF oxide",
            )
        reduced = amounts[denominator_state]
        if not reduced.is_finite() or reduced <= 0:
            return OxideValenceRefusal(
                "predicted_valence_nonpositive_or_nonfinite",
                "denominator cation amount is not positive and finite",
            )
        value = amounts[numerator] / reduced
        if value_form is ValenceValueForm.LOG10_RATIO:
            if not value.is_finite() or value <= 0:
                return OxideValenceRefusal(
                    "predicted_valence_nonpositive_or_nonfinite",
                    "log10 ratio requires a positive finite cation ratio",
                )
            value = value.ln() / Decimal(10).ln()
    else:
        return OxideValenceRefusal(
            "valence_basis_not_projected",
            f"printed form {value_form.value} is not projected",
        )
    if not value.is_finite():
        return OxideValenceRefusal(
            "predicted_valence_nonpositive_or_nonfinite",
            "projected valence is not finite",
        )
    if value_form is not ValenceValueForm.LOG10_RATIO and value <= 0:
        return OxideValenceRefusal(
            "predicted_valence_nonpositive_or_nonfinite",
            "projected ratio or fraction is not positive",
        )
    return value


def project_ideal_oxide_valence(
    *,
    element: str,
    numerator_states: tuple[int, ...],
    denominator_kind: ValenceDenominatorKind,
    denominator_state: int | None,
    value_form: ValenceValueForm,
    temperature_K: Decimal,
    fo2_bar: Decimal,
    log10_k_from_delta_g: Callable[[object, object], Decimal],
) -> OxideValenceResult | OxideValenceRefusal:
    """Project the ideal oxide equilibrium onto one printed valence basis.

    ``log10_k_from_delta_g`` is ``log10K_from_delta_fG_kJ_mol``. The
    battery caller passes it in. This module does not import identity.
    """

    if (
        not isinstance(temperature_K, Decimal)
        or not temperature_K.is_finite()
        or temperature_K <= 0
    ):
        return OxideValenceRefusal(
            "invalid_temperature",
            "temperature_K must be a positive finite decimal",
        )
    if (
        not isinstance(fo2_bar, Decimal)
        or not fo2_bar.is_finite()
        or fo2_bar <= 0
    ):
        return OxideValenceRefusal(
            "invalid_fo2",
            "fO2 must be a positive finite pressure in bar",
        )
    oxides = _BY_ELEMENT.get(element)
    if not oxides:
        return OxideValenceRefusal(
            "no_independent_delta_g",
            f"{element or 'unknown element'} has no condensed JANAF oxide "
            "ΔfG° for a pure oxidation state",
        )
    gibbs: dict[int, Decimal] = {}
    spans: list[tuple[Decimal, Decimal]] = []
    outside = False
    for oxide in oxides:
        loaded = _gibbs_per_metal(oxide, temperature_K)
        if isinstance(loaded, OxideValenceRefusal):
            return loaded
        per_metal, span, oxide_outside = loaded
        gibbs[oxide.oxidation_state] = per_metal
        spans.append(span)
        outside = outside or oxide_outside
    reference = min(oxides, key=lambda item: item.oxidation_state)
    reference_gibbs = gibbs[reference.oxidation_state]
    amounts: dict[int, Decimal] = {}
    for oxide in oxides:
        log10_k = log10_k_from_delta_g(
            gibbs[oxide.oxidation_state] - reference_gibbs,
            temperature_K,
        )
        equilibrium_constant = Decimal(10) ** log10_k
        exponent = oxygen_exponent(
            oxide.oxidation_state,
            reference.oxidation_state,
        )
        amount = _relative_cation_amount(
            equilibrium_constant,
            fo2_bar,
            exponent,
        )
        if not amount.is_finite() or amount <= 0:
            return OxideValenceRefusal(
                "predicted_valence_nonpositive_or_nonfinite",
                f"{oxide.formula} cation amount is not positive and finite",
            )
        amounts[oxide.oxidation_state] = amount
    projected = _project(
        amounts,
        numerator_states=numerator_states,
        denominator_kind=denominator_kind,
        denominator_state=denominator_state,
        value_form=value_form,
    )
    if isinstance(projected, OxideValenceRefusal):
        return projected
    low = max(span[0] for span in spans)
    high = min(span[1] for span in spans)
    band = None if low > high else (low, high)
    crystal = any(oxide.phase == "cr" for oxide in oxides)
    if band is None:
        outside = True
    reasons: list[str] = []
    if outside:
        band_text = (
            "no overlapping printed ΔfG° span"
            if band is None
            else f"[{low}, {high}] K"
        )
        reasons.append(
            "endpoint chord outside the printed JANAF ΔfG° span; "
            f"certified_band={band_text}"
        )
    if crystal:
        crystals = ", ".join(
            f"{oxide.formula}({oxide.phase}) {oxide.table_id}"
            for oxide in oxides
            if oxide.phase == "cr"
        )
        reasons.append(
            "crystal standard state used for a melt valence "
            f"({crystals})"
        )
    return OxideValenceResult(
        value=projected,
        authority="extrapolated" if outside or crystal else "bridge",
        temperature_band_K=band,
        extrapolated=outside or crystal,
        crystal_standard_state=crystal,
        states=tuple(oxide.oxidation_state for oxide in oxides),
        tables=tuple(oxide.table_id for oxide in oxides),
        phases=tuple(oxide.phase for oxide in oxides),
        formulas=tuple(oxide.formula for oxide in oxides),
        activity_model=ACTIVITY_MODEL,
        band_reason="; ".join(reasons),
    )
