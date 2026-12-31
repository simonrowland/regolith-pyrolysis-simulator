"""Typed records for the empirical battery schema (v2.1 §Record definitions).

Four domain records (Work, Experiment, Observation, Residual) plus the
closed supporting types. No default values that fill physical holes:
optional fields are ``None`` (absent from storage) and three-valued
absence is explicit ``State`` (value / unknown / not_applicable).

Ambiguity resolutions:
- ``State[T]`` is a single tagged record, not a Python ``Optional``. A
  missing dataclass field (``None``) means "not stored"; that is distinct
  from ``unknown`` (archival hole) and ``not_applicable`` (profile forbids
  the axis).
- Locator keys are the existing extract SCHEMA set; at least one nonempty
  location key is required when a Locator is present.
- Reaction coefficients are ``fractions.Fraction`` (signed, products
  positive). Atom-balance is a validator concern, not a constructor
  default.
- Identity lives in ``identity.py``; Observation.identity is annotated
  under postponed evaluation to avoid an import cycle.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, localcontext
from enum import StrEnum
from fractions import Fraction
from typing import Any, Generic, TypeVar

from simulator.battery.enums import (
    AdmissionStatus,
    AmountBasis,
    AmbientPressureEvidenceClass,
    AssetRole,
    Authority,
    BoundDirection,
    BoundInclusivity,
    BenchAbsenceReason,
    BenchIdentityBasis,
    CellMaterial,
    Engine,
    EvidenceClass,
    ExecutionState,
    ExperimentKind,
    FO2Channel,
    Fo2Mode,
    MethodToken,
    MetricOperation,
    NoticeKind,
    Phase,
    Polymorph,
    PolymorphRejectionKind,
    Quantity,
    QuotedTargetKind,
    QuenchDirection,
    QuenchState,
    RawInputStatus,
    Rail,
    ReferenceStateConvention,
    RefusalReason,
    ResidualExclusionKind,
    RegimeClass,
    ResidualStatus,
    SourceRelation,
    StateTag,
    UncertaintyKind,
    ValueKind,
)
from simulator.battery.polymorph_dictionary import polymorph_matches_formula
from simulator.state_types import State

T = TypeVar("T")

_LOCATOR_KEYS = (
    "page",
    "published_page",
    "pdf_page_index",
    "page_verification",
    "table_caption_page",
    "table_continued",
    "table",
    "figure",
    "paragraph",
    "section",
    "equation",
    "line_range",
    "note",
    "source_path",
    "record",
)


def _decimal_from_scalar(value: object) -> Decimal:
    """Exact decimal from int/str/Decimal; floats via their printed form.

    Binary floats are not identity keys. ``Decimal(str(x))`` preserves the
    literal the caller wrote (1643.15 stays 1643.15, not a binary neighbor).
    """

    if isinstance(value, bool):
        raise TypeError("bool is not a decimal quantity")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        # Optional sign, 1–3 leading digits, then one or more exactly
        # three-digit groups, each with one printed space separator.
        # An optional fractional part is ungrouped and nonempty.
        # Full matching admits "1 693", "-12 345.6", not "1 69",
        # "1  693" or "1,693"; other strings retain Decimal's own grammar.
        if re.fullmatch(r"[+-]?[0-9]{1,3}(?:[ \u2009\u202f\u00a0][0-9]{3})+(?:\.[0-9]+)?", value):
            value = re.sub(r"[ \u2009\u202f\u00a0]", "", value)
        return Decimal(value)
    if isinstance(value, Fraction):
        return Decimal(value.numerator) / Decimal(value.denominator)
    if isinstance(value, float):
        return Decimal(str(value))
    raise TypeError(f"cannot convert {type(value)!r} to Decimal")


def as_decimal(value: object) -> Decimal:
    """Exact decimal. An approximate pressure stays a band, not a bare point."""

    if isinstance(value, ApproxPressure):
        raise ApproxPressureRefusal(
            "approximate_pressure_not_a_decimal",
            "an approximate pressure is a band; as_decimal would make equality legal again",
        )
    return _decimal_from_scalar(value)


# Half-decade edges are computed at this precision so a caller's ambient
# decimal context cannot move a stored band. The factor is √10 to 50
# significant figures. A later change of that factor does not move rows
# already stored: the edges are part of the value.
_HALF_DECADE_PRECISION = 50
_APPROXIMATE_PRESSURE_KIND = "approximate_pressure"


class BandBasis(StrEnum):
    """Why the band has the width it has.

    ``printed`` is a structured interval the source stated.
    ``half_decade_order_of_magnitude`` is the assumption for a "~" or
    order-of-magnitude point that states no interval. Without the token
    those two facts are the same number.
    """

    PRINTED = "printed"
    HALF_DECADE_ORDER_OF_MAGNITUDE = "half_decade_order_of_magnitude"


class ApproxPressureRefusal(ValueError):
    """A printed pressure that cannot become an identity band."""

    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}")


@dataclass(frozen=True)
class ApproxPressure:
    """Nominal pressure plus the closed band identity compares.

    The type is the approximate flag. There is no ``approximate=False``
    on this class: a false flag would make ``Decimal ==`` legal again.
    """

    point: Decimal
    low: Decimal
    high: Decimal
    band_basis: BandBasis
    kind: str = _APPROXIMATE_PRESSURE_KIND

    def __post_init__(self) -> None:
        point = _coerce_band_decimal("point", self.point)
        low = _coerce_band_decimal("low", self.low)
        high = _coerce_band_decimal("high", self.high)
        try:
            basis = (
                self.band_basis
                if isinstance(self.band_basis, BandBasis)
                else BandBasis(self.band_basis)
            )
        except ValueError as exc:
            raise ApproxPressureRefusal(
                "unknown_band_basis",
                "band_basis must be printed or half_decade_order_of_magnitude, "
                f"not {self.band_basis!r}",
            ) from exc
        if self.kind != _APPROXIMATE_PRESSURE_KIND:
            raise ApproxPressureRefusal(
                "unknown_kind",
                f"kind must be {_APPROXIMATE_PRESSURE_KIND!r}, not {self.kind!r}",
            )
        for name, edge in (("point", point), ("low", low), ("high", high)):
            if not edge.is_finite():
                raise ApproxPressureRefusal(
                    "non_finite_edge",
                    f"{name} must be a finite decimal",
                )
        if low <= 0:
            raise ApproxPressureRefusal(
                "non_positive_low",
                f"low must be positive, not {low}",
            )
        if low > high:
            raise ApproxPressureRefusal(
                "inverted_band",
                f"low {low} is above high {high}",
            )
        if not low <= point <= high:
            raise ApproxPressureRefusal(
                "point_outside_band",
                f"point {point} is outside [{low}, {high}]",
            )
        object.__setattr__(self, "point", point)
        object.__setattr__(self, "low", low)
        object.__setattr__(self, "high", high)
        object.__setattr__(self, "band_basis", basis)


def _coerce_band_decimal(name: str, value: object) -> Decimal:
    try:
        return _decimal_from_scalar(value)
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise ApproxPressureRefusal(
            "not_a_decimal",
            f"{name} is not a decimal ({value!r})",
        ) from exc


def _half_decade_edges(point: Decimal) -> tuple[Decimal, Decimal]:
    with localcontext() as ctx:
        ctx.prec = _HALF_DECADE_PRECISION
        factor = Decimal(10).sqrt()
        return point / factor, point * factor


def approximate_pressure_from_printed_point(value: object) -> ApproxPressure:
    """Half-decade band around an approximate printed point, after unit conversion.

    Bounds and intervals stay bounds and intervals. An exact point stays a
    decimal. A "~" point states no edges, so the band cannot be rebuilt
    later from a changed √10 without a regen: the edges are stored.
    """

    if not isinstance(value, Value):
        raise ApproxPressureRefusal(
            "not_a_printed_value",
            f"expected a Value point, not {type(value)!r}",
        )
    if value.kind is not ValueKind.POINT:
        raise ApproxPressureRefusal(
            "not_a_point",
            f"a {value.kind.value} stays a {value.kind.value}; it is not a pressure band",
        )
    if not value.approximate:
        raise ApproxPressureRefusal(
            "not_approximate",
            "an exact point stays a decimal identity pressure",
        )
    if value.point is None:
        raise ApproxPressureRefusal(
            "missing_point",
            "an approximate point has no pressure",
        )
    low, high = _half_decade_edges(value.point)
    return ApproxPressure(
        point=value.point,
        low=low,
        high=high,
        band_basis=BandBasis.HALF_DECADE_ORDER_OF_MAGNITUDE,
    )


# A stored band names every field. ``kind`` has a dataclass default so a
# Python caller can omit it. The codec must not: filling that default
# would turn an unmarked mapping into a band.
_APPROXIMATE_PRESSURE_FIELDS = frozenset(
    {"kind", "point", "low", "high", "band_basis"}
)


def approx_pressure_from_mapping(payload: object) -> ApproxPressure:
    """Reload a stored band. A decimal string is not this function's input.

    A missing ``kind`` refuses. The dataclass default would mark a pressure
    the store never called approximate, and decimal equality would become
    illegal for it. A point-condition mapping is a different type.
    """

    if not isinstance(payload, Mapping):
        raise ApproxPressureRefusal(
            "not_a_mapping",
            f"an approximate pressure mapping is required, not {type(payload)!r}",
        )
    if "kind" in payload and payload["kind"] != _APPROXIMATE_PRESSURE_KIND:
        raise ApproxPressureRefusal(
            "not_approximate_pressure",
            "kind must be "
            f"{_APPROXIMATE_PRESSURE_KIND!r}, not {payload['kind']!r}",
        )
    extra = sorted(set(payload) - _APPROXIMATE_PRESSURE_FIELDS)
    if extra:
        raise ApproxPressureRefusal(
            "unknown_field",
            f"unknown approximate-pressure fields: {extra}",
        )
    missing = sorted(_APPROXIMATE_PRESSURE_FIELDS - set(payload))
    if missing:
        raise ApproxPressureRefusal(
            "missing_field",
            f"approximate pressure requires {missing}",
        )
    return ApproxPressure(
        point=payload["point"],
        low=payload["low"],
        high=payload["high"],
        band_basis=payload["band_basis"],
        kind=payload["kind"],
    )


def nominal_pressure_pa(value: object) -> Decimal | None:
    """The call pressure. This is the point, not the band and not an equality.

    Accepts a ``State``, a ``Located``, an ``ApproxPressure``, a ``Value``
    point, a decimal-like scalar, and the serialized mapping
    ``{tag: value, value: ...}``, a serialized band, or ``{kind: point, point: ...}``.
    Returns ``None`` when the pressure is absent or is not a point.
    Callers keep their own sign and finiteness filters.
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, Located):
        return nominal_pressure_pa(value.state)
    if isinstance(value, State):
        if not value.is_value:
            return None
        return nominal_pressure_pa(value.value)
    if isinstance(value, ApproxPressure):
        return value.point if value.point.is_finite() else None
    if isinstance(value, Value):
        if value.kind is not ValueKind.POINT or value.point is None:
            return None
        return value.point if value.point.is_finite() else None
    if isinstance(value, Mapping):
        tag = value.get("tag")
        if tag is not None and tag != "value":
            return None
        if "value" in value:
            return nominal_pressure_pa(value.get("value"))
        if "state" in value and tag is None:
            return nominal_pressure_pa(value.get("state"))
        if value.get("kind") == _APPROXIMATE_PRESSURE_KIND:
            return nominal_pressure_pa(approx_pressure_from_mapping(value))
        if value.get("kind") not in (None, "point"):
            return None
        if "point" in value:
            return nominal_pressure_pa(value.get("point"))
        return None
    try:
        amount = _decimal_from_scalar(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not amount.is_finite():
        return None
    return amount


def identity_pressure_from_converted_point(
    point: object,
    *,
    approximate: bool,
) -> State[Decimal | ApproxPressure]:
    """Identity axis from a pressure already converted to pascals.

    An exact point stays a decimal. An approximate point becomes the band.
    ``State.of(point)`` is the strip this replaces: it cannot carry the flag.
    """

    if type(approximate) is not bool:
        raise ApproxPressureRefusal(
            "approximate_flag_not_bool",
            f"approximate must be a bool, not {approximate!r}",
        )
    amount = point if isinstance(point, Decimal) else _decimal_from_scalar(point)
    if not approximate:
        return State.of(amount)
    return State.of(
        approximate_pressure_from_printed_point(
            Value(ValueKind.POINT, point=amount, approximate=True)
        )
    )


def identity_pressure_state(value: object) -> State[Decimal | ApproxPressure] | None:
    """Identity pressure from a printed point, or ``None`` when it is not one.

    A bound or an interval stays out of the axis. The caller writes its own
    unknown reason. An approximate point becomes the band.
    """

    if isinstance(value, ApproxPressure):
        return State.of(value)
    if isinstance(value, Value):
        if value.kind is not ValueKind.POINT or value.point is None:
            return None
        return identity_pressure_from_converted_point(
            value.point, approximate=value.approximate
        )
    if isinstance(value, State):
        if not value.is_value:
            return None
        return identity_pressure_state(value.value)
    try:
        amount = _decimal_from_scalar(value)
    except (TypeError, ValueError, ArithmeticError):
        return None
    if not amount.is_finite():
        return None
    return State.of(amount)


def approximate_derived_total_reason() -> str:
    """A sum or congruent total is derived. An approximate term is not exact."""

    return "approximate_term_in_derived_total"


def approximate_pressure_band_reason(band: ApproxPressure) -> str:
    """The sentence for one band. The basis is the assumption or the print.

    A half-decade names that assumption, the point, and the edges. A printed
    band names that the edges are the printed precision. There is no free-text
    assumption field: a basis without a sentence refuses.
    """

    if not isinstance(band, ApproxPressure):
        raise ApproxPressureRefusal(
            "not_approximate_pressure",
            f"band sentence requires ApproxPressure, not {type(band)!r}",
        )
    edges = f"point {band.point} Pa; edges {band.low} Pa to {band.high} Pa"
    if band.band_basis is BandBasis.HALF_DECADE_ORDER_OF_MAGNITUDE:
        return f"half-decade order-of-magnitude assumption; {edges}"
    if band.band_basis is BandBasis.PRINTED:
        return f"edges are the printed precision; {edges}"
    raise ApproxPressureRefusal(
        "unknown_band_basis",
        f"band basis {band.band_basis!r} has no sentence",
    )


def as_fraction(value: object) -> Fraction:
    if isinstance(value, bool):
        raise TypeError("bool is not a rational coefficient")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    raise TypeError(f"cannot convert {type(value)!r} to Fraction")


@dataclass(frozen=True)
class Locator:
    """Extract SCHEMA locator; page is one-based physical PDF page, pdf_page_index is zero-based, and published_page is the printed folio (which may be absent or non-numeric)."""

    page: str | int | None = None
    published_page: str | int | None = None
    pdf_page_index: int | None = None
    page_verification: str | None = None
    table_caption_page: int | None = None
    table_continued: bool | None = None
    table: str | None = None
    figure: str | None = None
    paragraph: str | None = None
    section: str | None = None
    equation: str | None = None
    line_range: str | None = None
    note: str | None = None
    source_path: str | None = None
    record: str | None = None

    def __post_init__(self) -> None:
        if not self.has_location():
            raise ValueError("Locator requires at least one nonempty location key")
        if self.table_caption_page is not None:
            if type(self.table_caption_page) is not int:
                raise TypeError("table_caption_page must be an integer physical page")
            if not isinstance(self.page, int) or self.table_caption_page >= self.page:
                raise ValueError("table_caption_page must be earlier than the data page")
        if self.table_continued is not None:
            if type(self.table_continued) is not bool:
                raise TypeError("table_continued must be a boolean")
            if self.table_continued and not isinstance(self.page, int):
                raise ValueError("table_continued requires a physical data page")

    def has_location(self) -> bool:
        for name in _LOCATOR_KEYS:
            if name in {"page_verification", "table_caption_page", "table_continued"}:
                continue
            raw = getattr(self, name)
            if raw is None:
                continue
            if isinstance(raw, str) and not raw.strip():
                continue
            return True
        return False

    def has_method_location(self) -> bool:
        """A physical page plus a section, paragraph, equation, or table anchor."""

        page = self.page
        has_physical_page = (
            isinstance(page, int) and not isinstance(page, bool) and page > 0
        ) or (isinstance(page, str) and bool(page.strip())) or (
            isinstance(self.pdf_page_index, int)
            and not isinstance(self.pdf_page_index, bool)
            and self.pdf_page_index >= 0
        )
        has_method_anchor = any(
            isinstance(value, str) and bool(value.strip())
            for value in (self.section, self.paragraph, self.equation, self.table)
        )
        return has_physical_page and has_method_anchor


@dataclass(frozen=True)
class Located(Generic[T]):
    state: State[T]
    locator: Locator | None = None
    inference: Derivation | None = None


def _typed_quench_condition(
    value: object,
    *,
    key: str,
    token_type: type[QuenchState] | type[QuenchDirection],
) -> Located[Any]:
    if not isinstance(value, Located) or not isinstance(value.state, State):
        raise TypeError(f"Observation.point_conditions.{key} must be a Located State")
    if value.locator is None:
        raise ValueError(f"Observation.point_conditions.{key} requires a source locator")
    if not value.state.is_value:
        raise ValueError(f"Observation.point_conditions.{key} must be a typed value")
    try:
        token = token_type(value.state.value)
    except (TypeError, ValueError) as exc:
        choices = ", ".join(item.value for item in token_type)
        raise ValueError(
            f"Observation.point_conditions.{key} must be one of: {choices}"
        ) from exc
    return Located(
        State.of(token), locator=value.locator, inference=value.inference
    )


_CHARGE_SUFFIX_RE = re.compile(r"([+\-\u2212])$")


def split_formula_charge(formula: str) -> tuple[str, int]:
    """Strip a trailing ``+`` / ``-`` marker. Neutral is charge 0 as a value."""

    text = str(formula or "")
    match = _CHARGE_SUFFIX_RE.search(text)
    if match is None:
        return text, 0
    return text[: match.start()], 1 if match.group(1) == "+" else -1


def _coerce_polymorph_value(value: object) -> Polymorph:
    if isinstance(value, Polymorph):
        return value
    from simulator.battery.polymorph_dictionary import coerce_polymorph_token

    return coerce_polymorph_token(value)


def _coerce_polymorph_state(polymorph: State[object] | None) -> State[Polymorph] | None:
    if polymorph is None:
        return None
    if not polymorph.is_value:
        return polymorph  # type: ignore[return-value]
    try:
        token = _coerce_polymorph_value(polymorph.value)
    except ValueError:
        from simulator.battery.polymorph_dictionary import unrecognised_polymorph_state

        return unrecognised_polymorph_state(polymorph.value)
    return State.of(token)


def _coerce_charge_state(charge: State[object] | int | None, inferred: int) -> State[int]:
    if charge is None:
        return State.of(inferred)
    if isinstance(charge, int) and not isinstance(charge, bool):
        return State.of(charge)
    if not isinstance(charge, State):
        raise ValueError(
            f"Species.charge must be an int or State[int], not {charge!r}"
        )
    if charge.is_value:
        raw = charge.value
        if isinstance(raw, bool) or not isinstance(raw, int):
            try:
                raw = int(str(raw))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Species.charge value is not an integer: {raw!r}") from exc
            charge = State.of(raw)
        if inferred != 0 and raw != inferred:
            raise ValueError(
                f"formula charge marker {inferred} disagrees with Species.charge {raw}"
            )
        return charge
    return charge  # type: ignore[return-value]


@dataclass(frozen=True)
class Species:
    formula: str
    phase: State[Phase] | Phase
    polymorph: State[Polymorph] | State[str] | None = None
    charge: State[int] | int | None = None

    def __post_init__(self) -> None:
        if not self.formula:
            raise ValueError("Species.formula is required")
        stripped, inferred = split_formula_charge(self.formula)
        if stripped != self.formula:
            object.__setattr__(self, "formula", stripped)
        object.__setattr__(self, "charge", _coerce_charge_state(self.charge, inferred))
        phase = self.phase
        if isinstance(phase, Phase):
            object.__setattr__(self, "phase", State.of(phase))
            phase = self.phase
        if not isinstance(phase, State):
            raise ValueError(
                f"Species.phase must be a closed Phase token or State[Phase], not {phase!r}"
            )
        if phase.is_value and phase.value not in Phase:
            raise ValueError(
                f"Species.phase must be a closed Phase token, not {phase.value!r}"
            )
        polymorph = _coerce_polymorph_state(self.polymorph)
        if (
            polymorph is not None
            and polymorph.is_value
            and not polymorph_matches_formula(self.formula, polymorph.value)
        ):
            from simulator.battery.polymorph_dictionary import contradicting_polymorph_state

            polymorph = contradicting_polymorph_state(
                polymorph.value.value, self.formula
            )
        elif (
            polymorph is not None
            and polymorph.is_unknown
            and polymorph.rejection_kind is None
        ):
            # New in-memory unknowns without a specific rejection came from an
            # omitted polymorph; legacy persisted rejections are classified by
            # the polymorph loader before they reach Species.
            polymorph = State.unknown(
                polymorph.reason or "source does not state polymorph",
                rejection_kind=PolymorphRejectionKind.OMITTED,
            )
        object.__setattr__(self, "polymorph", polymorph)


def phase_token(species: Species) -> Phase | None:
    """Closed Phase token when the axis is a value; None for unknown / n/a."""

    phase = species.phase
    if isinstance(phase, Phase):
        return phase
    if isinstance(phase, State) and phase.is_value:
        return phase.value
    return None


def polymorph_token(species: Species) -> Polymorph | None:
    """Closed Polymorph token when the axis is a value; None for unknown / n/a."""

    poly = species.polymorph
    if poly is None:
        return None
    if isinstance(poly, State) and poly.is_value:
        value = poly.value
        return value if isinstance(value, Polymorph) else None
    return None


def charge_value(species: Species) -> int | None:
    """Integer charge when the axis is a value; None for unknown / n/a."""

    charge = species.charge
    if charge is None:
        return None
    if isinstance(charge, int) and not isinstance(charge, bool):
        return charge
    if isinstance(charge, State) and charge.is_value:
        value = charge.value
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    return None


@dataclass(frozen=True)
class ReactionTerm:
    species: Species
    coefficient: Fraction
    standard_state: State[StandardState] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "coefficient", as_fraction(self.coefficient))
        if self.coefficient == 0:
            raise ValueError("ReactionTerm.coefficient cannot be zero")


@dataclass(frozen=True)
class Reaction:
    """Signed, products-positive terms. Atom-balance is checked by validate."""

    terms: tuple[ReactionTerm, ...]

    def __post_init__(self) -> None:
        if not self.terms:
            raise ValueError("Reaction requires at least one term")


# Composition.proxy_flag tokens. Absent (None) means a printed analysis of the
# point. The two catalogue-proxy tokens differ by source relation, but share
# disclosure and score treatment.
# ``composition_from_sample_catalog``: a same-sample catalogue proxy.
# ``composition_from_other_laboratory``: the measuring source prints no
# composition, so another laboratory's complete same-sample analysis is used.
# ``initial_charge_only``: the source prints the starting charge while the
# datum describes a later (depleted) state; consumers may predict with it but
# the residual is flagged (b-716).
COMPOSITION_FROM_SAMPLE_CATALOG_PROXY_FLAG = (
    NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG.value
)
COMPOSITION_FROM_OTHER_LABORATORY_PROXY_FLAG = "composition_from_other_laboratory"
PROXY_COMPOSITION_FLAGS = frozenset(
    {
        COMPOSITION_FROM_SAMPLE_CATALOG_PROXY_FLAG,
        COMPOSITION_FROM_OTHER_LABORATORY_PROXY_FLAG,
    }
)
INITIAL_CHARGE_ONLY_PROXY_FLAG = "initial_charge_only"
INITIAL_CHARGE_ONLY_PROXY_NOTICE = (
    "composition = printed initial charge; run composition evolves during vaporization"
)


def is_proxy_composition_flag(flag: str | None) -> bool:
    return flag in PROXY_COMPOSITION_FLAGS


@dataclass(frozen=True)
class Composition:
    basis: str
    components: tuple[tuple[str, Decimal], ...]
    amount_basis: AmountBasis
    proxy_flag: str | None = None
    proxy_source: str | None = None
    analysis_selection_rule: str | None = None
    # How this vector was chosen as an engine input. Closed tokens, set by
    # migrate.py from locators, notes, and table identity. Absent means a
    # writer that has not been classified. The phase scorer does not compare
    # component amounts to the scored point.
    #   scored_phase_analysis
    #     own-row analysis, a sibling of that phase, a printed-phase stamp of
    #     a product or analysed phase, or a table of averages of analyses.
    #   printed_starting_bulk
    #     starting, batched, or nominal charge on a different table from the
    #     scored row, or a note that says so.
    #   named_material_mixture_of_printed_starts
    #     t-1593 mixture whose parents are printed starting materials.
    #   analysed_melt_minus_scored
    #     d-323 analysed single-melt majors. The stored amounts stay the
    #     printed analysis; the scorer removes the scored components.
    #   same_run_initial_analysed_melt
    #     KC91 Table 3 initial analysis bound onto the final row.
    input_provenance: str | None = None

    def __post_init__(self) -> None:
        if not self.basis:
            raise ValueError("Composition.basis (engine-basis token) is required")
        if not self.components:
            raise ValueError("Composition.components must be a complete map")
        canonical = tuple((k, as_decimal(v)) for k, v in self.components)
        keys = [k for k, _ in canonical]
        if len(keys) != len(set(keys)):
            raise ValueError("Composition.components keys must be unique")
        for key, amount in canonical:
            if not amount.is_finite() or amount < 0:
                raise ValueError(
                    f"Composition component {key!r} must be a nonnegative finite amount"
                )
        object.__setattr__(self, "components", canonical)
        for name in (
            "proxy_flag",
            "proxy_source",
            "analysis_selection_rule",
            "input_provenance",
        ):
            value = getattr(self, name)
            if value is not None:
                value = str(value).strip()
                if not value:
                    raise ValueError(f"Composition.{name} cannot be blank")
                object.__setattr__(self, name, value)

    def as_map(self) -> dict[str, Decimal]:
        return dict(self.components)


_CITED_SATURATION_METHOD = "cited_standard"
_DERIVED_SATURATION_METHOD = "derived_from_source_analyses"
_SATURATION_METHODS = frozenset(
    {_CITED_SATURATION_METHOD, _DERIVED_SATURATION_METHOD}
)


@dataclass(frozen=True)
class IronSaturationComposition:
    """Recorded saturation composition an extract can carry into the one owner.

    ``cited_standard`` is precedence (1): the thermo chain names the oxide
    (quote, locator, composition as printed, for example Fe0.947O). No band.
    ``derived_from_source_analyses`` is precedence (1.5): N_Fe2+ is a recorded
    reduction of the source's own printed analyses, with method provenance and
    the method-spread band in dex. The number is never a constant in the scorer.
    """

    method: str
    composition_as_printed: str
    quote: str
    locator: Locator
    n_fe2_plus: Decimal | None = None
    provenance: str | None = None
    band_dex: Decimal | None = None

    def __post_init__(self) -> None:
        method = str(self.method or "").strip()
        if method not in _SATURATION_METHODS:
            raise ValueError(
                "IronSaturationComposition.method must be cited_standard "
                "or derived_from_source_analyses"
            )
        object.__setattr__(self, "method", method)
        for name in ("composition_as_printed", "quote"):
            value = str(getattr(self, name) or "").strip()
            if not value:
                raise ValueError(f"IronSaturationComposition.{name} is required")
            object.__setattr__(self, name, value)
        if not isinstance(self.locator, Locator):
            raise TypeError("IronSaturationComposition.locator is required")
        if method == _CITED_SATURATION_METHOD:
            if (
                self.n_fe2_plus is not None
                or self.provenance is not None
                or self.band_dex is not None
            ):
                raise ValueError(
                    "cited_standard carries the printed formula only"
                )
            return
        if self.n_fe2_plus is None:
            raise ValueError(
                "derived_from_source_analyses requires n_fe2_plus"
            )
        n_fe2_plus = as_decimal(self.n_fe2_plus)
        if n_fe2_plus <= 0 or n_fe2_plus > 1:
            raise ValueError("n_fe2_plus must lie in (0, 1]")
        object.__setattr__(self, "n_fe2_plus", n_fe2_plus)
        provenance = str(self.provenance or "").strip()
        if not provenance:
            raise ValueError(
                "derived_from_source_analyses requires provenance"
            )
        object.__setattr__(self, "provenance", provenance)
        if self.band_dex is None:
            raise ValueError(
                "derived_from_source_analyses requires band_dex"
            )
        band_dex = as_decimal(self.band_dex)
        if band_dex <= 0:
            raise ValueError("band_dex must be positive")
        object.__setattr__(self, "band_dex", band_dex)


@dataclass(frozen=True)
class StandardState:
    """Typed activity reference; numerical conversion belongs to its consumer."""

    convention: ReferenceStateConvention
    endmember: Species
    component_basis: str
    # Absent when the source does not print a number. Never a default of 1 bar.
    reference_pressure_bar: Decimal | None = None
    # Absent unless the extract records a cited or derived saturation composition.
    iron_saturation_composition: IronSaturationComposition | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.convention, ReferenceStateConvention):
            raise TypeError("StandardState.convention must be ReferenceStateConvention")
        if self.convention is ReferenceStateConvention.TEMKIN:
            # Preserve the frame as typed input; only the scorer's recorded
            # iron-saturation owner is permitted to convert it.
            pass
        if not self.component_basis:
            raise ValueError("StandardState.component_basis is required")
        if self.component_basis == "single_cation_oxide":
            raise ValueError(
                "single_cation_oxide is a component_id, never a convention "
                "or component_basis token"
            )
        if self.reference_pressure_bar is not None:
            object.__setattr__(
                self, "reference_pressure_bar", as_decimal(self.reference_pressure_bar)
            )
        recorded = self.iron_saturation_composition
        if recorded is not None and not isinstance(recorded, IronSaturationComposition):
            raise TypeError(
                "StandardState.iron_saturation_composition must be "
                "IronSaturationComposition or absent"
            )


@dataclass(frozen=True)
class Derivation:
    relation: str
    inputs: tuple[str, ...]
    parameters: tuple[tuple[str, Located[Decimal]], ...]
    output_unit: str
    # Generator-declared engine_point disposition. True means this row is a
    # pure-substance reference and engine_point does not apply. Absent means
    # not declared — never a stamped false.
    pure_substance_reference: bool | None = None
    raw_inputs: Located[RawInputStatus] | None = None
    method: Located[str] | None = None
    references: tuple[str, ...] = ()

    @property
    def declares_unprinted_raw_inputs(self) -> bool:
        raw_inputs = self.raw_inputs
        return (
            raw_inputs is not None
            and raw_inputs.state.is_value
            and raw_inputs.state.value is RawInputStatus.NOT_PRINTED
        )

    @property
    def has_located_unprinted_raw_inputs(self) -> bool:
        return (
            self.declares_unprinted_raw_inputs
            and self.raw_inputs is not None
            and self.raw_inputs.locator is not None
        )

    @property
    def declares_unresolved_printed_inputs(self) -> bool:
        raw_inputs = self.raw_inputs
        return (
            raw_inputs is not None
            and raw_inputs.state.is_value
            and raw_inputs.state.value is RawInputStatus.PRINTED_UNRESOLVED
        )

    @property
    def has_located_unresolved_printed_inputs(self) -> bool:
        """Located printed prose. Not complete lineage for scoring."""

        return (
            self.declares_unresolved_printed_inputs
            and self.raw_inputs is not None
            and self.raw_inputs.locator is not None
        )

    @property
    def has_located_method(self) -> bool:
        locator = self.method.locator if self.method is not None else None
        return (
            self.method is not None
            and self.method.state.is_value
            and isinstance(self.method.state.value, str)
            and bool(self.method.state.value.strip())
            and locator is not None
            and locator.has_method_location()
        )

    @property
    def has_named_references(self) -> bool:
        return bool(self.references) and all(
            isinstance(reference, str) and bool(reference.strip())
            and reference != "none_printed"
            for reference in self.references
        )

    def __post_init__(self) -> None:
        if not self.relation:
            raise ValueError("Derivation.relation is required")
        if not self.output_unit:
            raise ValueError("Derivation.output_unit is required")
        if self.pure_substance_reference is not None and not isinstance(
            self.pure_substance_reference, bool
        ):
            raise TypeError("Derivation.pure_substance_reference must be bool or absent")
        if self.method is not None and (
            not isinstance(self.method, Located)
            or not isinstance(self.method.state, State)
        ):
            raise TypeError("Derivation.method must be a Located string or absent")
        if (
            self.method is not None
            and self.method.state.is_value
            and not isinstance(self.method.state.value, str)
        ):
            raise TypeError("Derivation.method value must be a string")
        if not isinstance(self.references, tuple) or any(
            not isinstance(reference, str) for reference in self.references
        ):
            raise TypeError("Derivation.references must be a tuple of strings")


@dataclass(frozen=True)
class StatedDefault:
    axis: str
    assumed_value: str
    original_reason: str
    basis: str

    def __post_init__(self) -> None:
        for name in ("axis", "assumed_value", "original_reason", "basis"):
            if not getattr(self, name):
                raise ValueError(f"StatedDefault.{name} is required")


@dataclass(frozen=True)
class Notice:
    kind: NoticeKind
    affected_quantities: tuple[Quantity, ...]
    reason: str
    origin: str
    original: Decimal | None = None
    source: str | None = None  # C(fallback) "from"
    destination: str | None = None  # C(fallback) "to"
    band: str | None = None  # C(domain)
    dropped: tuple[str, ...] | None = None  # C(projection)
    dropped_mass_fraction: Decimal | None = None
    authority: Authority | None = None
    certification: str | None = None
    fo2_mode: Fo2Mode | None = None
    stated_default: StatedDefault | None = None

    def __post_init__(self) -> None:
        if not self.affected_quantities:
            # These row labels may survive a typed quantity_unknown refusal.
            if self.kind not in {
                NoticeKind.FIGURE_ONLY,
                NoticeKind.VALIDATION_HARD_ISSUE_LABEL,
                NoticeKind.ADMISSION_FROM_LEGACY_TOKEN,
            }:
                raise ValueError("Notice.affected_quantities is required")
        if not self.reason:
            raise ValueError("Notice.reason is required")
        if not self.origin:
            raise ValueError("Notice.origin is required")
        if self.kind is NoticeKind.REFERENCE_PHASE_BY_CONVENTION:
            if self.authority is not Authority.CONVENTION:
                raise ValueError(
                    "reference_phase_by_convention requires convention authority"
                )
            if not self.certification:
                raise ValueError(
                    "reference_phase_by_convention requires certification"
                )
        if self.kind is NoticeKind.STATED_DEFAULT and self.stated_default is None:
            raise ValueError("stated_default requires a typed default payload")
        if self.stated_default is not None and self.kind is not NoticeKind.STATED_DEFAULT:
            raise ValueError("typed stated_default payload requires stated_default kind")
        if self.original is not None:
            object.__setattr__(self, "original", as_decimal(self.original))
        if self.dropped_mass_fraction is not None:
            object.__setattr__(
                self, "dropped_mass_fraction", as_decimal(self.dropped_mass_fraction)
            )


def derived_composition_notices(
    reference: Observation, quantity: Quantity, selected: Located[Composition] | None,
) -> tuple[Notice, ...]:
    """Disclose only the reconstruction used by the consumer."""
    if selected is None or not selected.state.is_value:
        return ()
    composition = selected.state.value
    if composition.basis != "derived_composition":
        return ()
    locator = selected.locator
    note = (locator.note if locator else None) or ""
    inference = selected.inference
    reasons = []
    if inference is not None:
        method = inference.method
        if method and method.state.is_value and method.state.value != composition.basis:
            reasons.append(method.state.value)
        # Unit conversion alone does not explain how the source vector was built.
        if inference.relation != "wt_pct_to_mole_fraction":
            reasons.extend((inference.relation, *inference.inputs))
        for notice in reference.notices:
            if notice.kind is NoticeKind.LOT_VARIABILITY and notice.source == ",".join(inference.references):
                reasons.append(notice.reason)
    rationale, _, assumption = note.partition("Assumptions:")
    assumption = assumption.strip()
    if assumption:
        reasons.append(assumption)
    assumed = " ".join(reasons) or "derivation not described by source record"
    source = reference.source_id or reference.observation_id
    if locator and locator.page is not None:
        source += f" p. {locator.page}"
    if note:
        source += f" {note}"
    original = (rationale.strip() if assumption else "") or "composition reconstructed from source inputs"
    return (
        Notice(
            kind=NoticeKind.STATED_DEFAULT,
            affected_quantities=(quantity,),
            reason=f"{original}: {assumed} (source: {source})",
            origin=reference.observation_id,
            source=source,
            stated_default=StatedDefault(
                axis="composition",
                assumed_value=assumed,
                original_reason=original,
                basis=composition.basis,
            ),
        ),
    )


def composition_proxy_notice(
    composition: Composition,
    *,
    quantity: Quantity,
    origin: str,
) -> Notice | None:
    """Disclose a catalogue-backed engine input with its declared relation."""

    if not is_proxy_composition_flag(composition.proxy_flag):
        return None
    return Notice(
        kind=NoticeKind.COMPOSITION_FROM_SAMPLE_CATALOG,
        affected_quantities=(quantity,),
        reason=(
            f"{composition.proxy_flag}: "
            f"source={composition.proxy_source}; "
            f"analysis_selection_rule={composition.analysis_selection_rule}"
        ),
        origin=origin,
        source=composition.proxy_source,
    )


SOURCE_INTERNALLY_INCONSISTENT_REASON_PREFIX = "source_internally_inconsistent:"


def _is_source_internally_inconsistent(
    kind: NoticeKind | str, reason: object
) -> bool:
    kind_value = kind.value if isinstance(kind, NoticeKind) else str(kind)
    return (
        kind_value == NoticeKind.SOURCE_DISAGREEMENT.value
        and isinstance(reason, str)
        and reason.startswith(SOURCE_INTERNALLY_INCONSISTENT_REASON_PREFIX)
    )


_VALUE_PAYLOAD = {
    ValueKind.POINT: ("point",),
    ValueKind.SERIES: ("series",),
    ValueKind.BOUND: (
        "bound_operator",
        "bound_value",
        "bound_direction",
        "bound_inclusivity",
    ),
    ValueKind.INTERVAL: ("interval_low", "interval_high"),
    ValueKind.ORDERING: ("ordering",),
    ValueKind.CATEGORICAL: ("categorical",),
    ValueKind.RELATIVE_SERIES: ("relative_series", "relative_normalization"),
    ValueKind.EXPRESSION: (
        "expression_text",
        "expression_parameters",
        "expression_domain",
    ),
    ValueKind.UNAVAILABLE: ("unavailable_reason",),
}
_VALUE_PAYLOAD_FIELDS = frozenset(
    name for names in _VALUE_PAYLOAD.values() for name in names
)
_NUMERIC_VALUE_KINDS = frozenset(
    {
        ValueKind.POINT,
        ValueKind.SERIES,
        ValueKind.BOUND,
        ValueKind.INTERVAL,
        ValueKind.RELATIVE_SERIES,
    }
)

_BOUND_OPERATOR_SEMANTICS = {
    ">": (BoundDirection.LOWER, BoundInclusivity.EXCLUDED),
    ">=": (BoundDirection.LOWER, BoundInclusivity.INCLUDED),
    "≥": (BoundDirection.LOWER, BoundInclusivity.INCLUDED),
    "<": (BoundDirection.UPPER, BoundInclusivity.EXCLUDED),
    "<=": (BoundDirection.UPPER, BoundInclusivity.INCLUDED),
    "≤": (BoundDirection.UPPER, BoundInclusivity.INCLUDED),
}


def _bound_operator_semantics(
    operator: str | None,
) -> tuple[BoundDirection, BoundInclusivity] | None:
    """Typed meaning of comparator bounds, shared by record and source readers."""

    return _BOUND_OPERATOR_SEMANTICS.get(operator) if operator is not None else None


def _require_finite(name: str, value: Decimal) -> None:
    if not value.is_finite():
        raise ValueError(f"{name} must be a finite decimal")


@dataclass(frozen=True)
class Value:
    """Tagged observable; no scalar coercion between kinds."""

    kind: ValueKind
    point: Decimal | None = None
    series: tuple[tuple[Decimal, Decimal], ...] | None = None
    bound_operator: str | None = None
    bound_value: Decimal | None = None
    bound_direction: BoundDirection | None = None
    bound_inclusivity: BoundInclusivity | None = None
    interval_low: Decimal | None = None
    interval_high: Decimal | None = None
    ordering: tuple[str, ...] | None = None
    categorical: str | None = None
    relative_series: tuple[tuple[Decimal, Decimal], ...] | None = None
    relative_normalization: str | None = None
    expression_text: str | None = None
    expression_parameters: tuple[tuple[str, Decimal], ...] | None = None
    expression_domain: str | None = None
    unavailable_reason: str | None = None
    approximate: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.approximate, bool):
            raise TypeError("Value.approximate must be bool")
        kind = self.kind
        allowed = _VALUE_PAYLOAD.get(kind)
        if allowed is None:  # pragma: no cover
            raise ValueError(f"unknown Value.kind {kind}")
        for field in _VALUE_PAYLOAD_FIELDS:
            if field not in allowed and getattr(self, field) is not None:
                raise ValueError(f"Value.{kind.value} cannot carry {field}")
        if kind is ValueKind.POINT:
            if self.point is None:
                raise ValueError("Value.point requires point")
            point = as_decimal(self.point)
            _require_finite("Value.point", point)
            object.__setattr__(self, "point", point)
        elif kind is ValueKind.SERIES:
            if not self.series:
                raise ValueError("Value.series requires series points")
            series = tuple((as_decimal(c), as_decimal(v)) for c, v in self.series)
            for coord, val in series:
                _require_finite("Value.series coordinate", coord)
                _require_finite("Value.series value", val)
            object.__setattr__(self, "series", series)
        elif kind is ValueKind.BOUND:
            if self.bound_operator is None and self.bound_direction is None:
                raise ValueError("Value.bound requires operator or direction")
            if self.bound_direction is not None:
                object.__setattr__(
                    self, "bound_direction", BoundDirection(self.bound_direction)
                )
                if self.bound_inclusivity is None:
                    raise ValueError(
                        "direction-only Value.bound requires inclusivity"
                    )
            if self.bound_inclusivity is not None:
                object.__setattr__(
                    self,
                    "bound_inclusivity",
                    BoundInclusivity(self.bound_inclusivity),
                )
                if self.bound_direction is None:
                    raise ValueError(
                        "Value.bound inclusivity requires direction"
                    )
            operator_semantics = _bound_operator_semantics(self.bound_operator)
            if self.bound_direction is not None and self.bound_operator is not None:
                if operator_semantics is None:
                    raise ValueError(
                        "Value.bound operator is unsupported with direction metadata"
                    )
                if operator_semantics != (
                    self.bound_direction,
                    self.bound_inclusivity,
                ):
                    raise ValueError(
                        "Value.bound operator conflicts with direction or inclusivity"
                    )
            if self.bound_value is None:
                raise ValueError("Value.bound requires value")
            bound = as_decimal(self.bound_value)
            _require_finite("Value.bound_value", bound)
            object.__setattr__(self, "bound_value", bound)
        elif kind is ValueKind.INTERVAL:
            if self.interval_low is None or self.interval_high is None:
                raise ValueError("Value.interval requires low and high")
            low = as_decimal(self.interval_low)
            high = as_decimal(self.interval_high)
            _require_finite("Value.interval_low", low)
            _require_finite("Value.interval_high", high)
            object.__setattr__(self, "interval_low", low)
            object.__setattr__(self, "interval_high", high)
        elif kind is ValueKind.ORDERING:
            if not self.ordering:
                raise ValueError("Value.ordering requires a list")
        elif kind is ValueKind.CATEGORICAL:
            if not self.categorical:
                raise ValueError("Value.categorical requires a string")
        elif kind is ValueKind.RELATIVE_SERIES:
            if not self.relative_series or not self.relative_normalization:
                raise ValueError("Value.relative_series requires series and normalization")
            series = tuple((as_decimal(c), as_decimal(v)) for c, v in self.relative_series)
            for coord, val in series:
                _require_finite("Value.relative_series coordinate", coord)
                _require_finite("Value.relative_series value", val)
            object.__setattr__(self, "relative_series", series)
        elif kind is ValueKind.EXPRESSION:
            if not self.expression_text:
                raise ValueError("Value.expression requires text")
        elif kind is ValueKind.UNAVAILABLE:
            if not self.unavailable_reason:
                raise ValueError("Value.unavailable requires a reason")
        else:  # pragma: no cover
            raise ValueError(f"unknown Value.kind {kind}")

    @classmethod
    def point_of(cls, value: object) -> "Value":
        return cls(ValueKind.POINT, point=as_decimal(value))


def _value_has_numeric_value(value: Value) -> bool:
    return value.kind in _NUMERIC_VALUE_KINDS


def _located_value(value: Located[Value] | Located[Decimal] | None) -> Located[Value] | None:
    """Promote legacy decimal evidence to a tagged POINT without losing provenance."""

    if value is None or not value.state.is_value:
        return value  # type: ignore[return-value]
    raw = value.state.value
    if isinstance(raw, Value):
        return value  # type: ignore[return-value]
    return Located(
        state=State.of(Value.point_of(raw)),
        locator=value.locator,
        inference=value.inference,
    )


def _required_located_value(
    value: Located[Value] | Located[Decimal] | None,
    path: str,
) -> Located[Value]:
    if value is None:
        raise ValueError(f"{path} requires a Located value or typed absence state")
    promoted = _located_value(value)
    assert promoted is not None
    return promoted


def _validate_bench_absence(value: object, path: str = "bench") -> None:
    """Reject free-text absence reasons on the new bench evidence surface."""

    if isinstance(value, Located):
        state = value.state
        if state.is_unknown or state.is_not_applicable:
            try:
                BenchAbsenceReason(str(state.reason))
            except ValueError as exc:
                allowed = ", ".join(item.value for item in BenchAbsenceReason)
                raise ValueError(
                    f"{path} absence reason must be one of {allowed}; got {state.reason!r}"
                ) from exc
        return
    if is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            _validate_bench_absence(getattr(value, item.name), f"{path}.{item.name}")
        return
    if isinstance(value, Mapping):
        for name, item in value.items():
            _validate_bench_absence(item, f"{path}.{name}")
        return
    if isinstance(value, (tuple, list)):
        for index, item in enumerate(value):
            _validate_bench_absence(item, f"{path}[{index}]")


@dataclass(frozen=True)
class Uncertainty:
    kind: UncertaintyKind
    verbatim: str | Mapping[str, Any] | None = None
    value: Decimal | tuple[Decimal, Decimal] | None = None
    basis: str | None = None
    derivation: Derivation | None = None
    locator: Locator | None = None

    def __post_init__(self) -> None:
        if self.kind is UncertaintyKind.PRINTED and self.verbatim is None:
            raise ValueError("printed uncertainty requires verbatim")
        if self.kind is UncertaintyKind.DERIVED and self.derivation is None:
            raise ValueError("derived uncertainty requires a Derivation")
        if self.value is not None and not self.basis:
            raise ValueError("Uncertainty.value requires a basis")
        if isinstance(self.value, tuple):
            object.__setattr__(
                self, "value", (as_decimal(self.value[0]), as_decimal(self.value[1]))
            )
        elif self.value is not None:
            object.__setattr__(self, "value", as_decimal(self.value))


@dataclass(frozen=True)
class SourceMethodUncertainty:
    value: Decimal
    meaning: str
    quantity: Quantity
    basis: str
    quantity_basis: str
    locator: Locator

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", as_decimal(self.value))


@dataclass(frozen=True)
class SourceFile:
    asset_id: str
    role: AssetRole
    path: str
    sha256: State[str]
    provenance_asset: str | None = None

    def __post_init__(self) -> None:
        if not self.asset_id or not self.path:
            raise ValueError("SourceFile requires asset_id and path")


@dataclass(frozen=True)
class SourceFiles:
    corpus_repo: str
    corpus_commit: State[str]
    files: tuple[SourceFile, ...]

    def __post_init__(self) -> None:
        if not self.corpus_repo:
            raise ValueError("SourceFiles.corpus_repo is required")
        if not self.files:
            raise ValueError("SourceFiles.files is required")


@dataclass(frozen=True)
class Work:
    work_id: str
    citation: str
    source_ids: tuple[str, ...]
    source_files: SourceFiles
    doi: str | None = None
    source_method_uncertainties: Mapping[str, SourceMethodUncertainty] | None = None

    def __post_init__(self) -> None:
        if not self.work_id:
            raise ValueError("Work.work_id is required")
        if not self.citation:
            raise ValueError("Work.citation is required")
        if not self.source_ids:
            raise ValueError("Work.source_ids is required")
        uncertainties = dict(self.source_method_uncertainties or {})
        if not set(uncertainties).issubset(self.source_ids):
            raise ValueError("source method uncertainty must name a source_id on the Work")
        object.__setattr__(
            self, "source_method_uncertainties", uncertainties or None
        )


@dataclass(frozen=True)
class ApparatusGeometry:
    orifice_area_m2: Located[Value] | None = None
    orifice_diameter_m: Located[Value] | None = None
    clausing_factor: Located[Value] | None = None
    orifice_to_sample_area_ratio: Located[Value] | None = None
    exposed_area_m2: Located[Value] | None = None
    chamber_length_m: Located[Value] | None = None
    cell_internal_dimensions: Mapping[str, Located[Value]] | None = None
    chamber_dimensions: Mapping[str, Located[Value]] | None = None
    chamber_volume_m3: Located[Value] | None = None
    orifice_channel_length_m: Located[Value] | None = None
    orifice_count: Located[Value] | None = None
    orifice_shape: Located[str] | None = None

    def __post_init__(self) -> None:
        for name in (
            "orifice_area_m2",
            "orifice_diameter_m",
            "clausing_factor",
            "orifice_to_sample_area_ratio",
            "exposed_area_m2",
            "chamber_length_m",
            "chamber_volume_m3",
            "orifice_channel_length_m",
            "orifice_count",
        ):
            object.__setattr__(self, name, _located_value(getattr(self, name)))
        for name in ("cell_internal_dimensions", "chamber_dimensions"):
            raw = getattr(self, name)
            if raw is not None:
                object.__setattr__(
                    self,
                    name,
                    {key: _located_value(value) for key, value in raw.items()},
                )


@dataclass(frozen=True)
class Apparatus:
    cell_material_and_liner: Located[str] | None = None
    geometry: ApparatusGeometry | None = None
    ionization: Mapping[str, Located[Any]] | None = None
    calibration: Mapping[str, Located[Any]] | None = None
    temperature_measurement: Mapping[str, Located[str]] | None = None
    wall: Mapping[str, Located[Any]] | None = None


@dataclass(frozen=True)
class Sample:
    mass_kg: Located[Value] | None = None
    volume_m3: Located[Value] | None = None
    initial_composition: Located[Composition] | None = None
    printed_composition: Located[Mapping[str, Any]] | None = None
    form: Located[str] | None = None
    container: Located[str] | None = None
    composition_class: Located[str] | None = None
    characterization: Located[str] | None = None
    surface_area_m2: Located[Value] | None = None
    pretreatment: Located[str] | None = None
    initial_composition_inherited_from: bool | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mass_kg", _located_value(self.mass_kg))
        object.__setattr__(self, "volume_m3", _located_value(self.volume_m3))
        object.__setattr__(self, "surface_area_m2", _located_value(self.surface_area_m2))
        if self.initial_composition_inherited_from is not None and not isinstance(
            self.initial_composition_inherited_from, bool
        ):
            raise TypeError("Sample.initial_composition_inherited_from must be bool or absent")


@dataclass(frozen=True)
class BenchReference:
    work_id: str | None
    cited_as: str
    for_parameters: tuple[str, ...]
    locator: Locator

    def __post_init__(self) -> None:
        if not self.cited_as.strip():
            raise ValueError("BenchReference.cited_as is required")
        if not isinstance(self.locator, Locator):
            raise ValueError("BenchReference.locator is required")


@dataclass(frozen=True)
class BenchIdentity:
    basis: BenchIdentityBasis
    ref: BenchReference | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        basis = BenchIdentityBasis(self.basis)
        object.__setattr__(self, "basis", basis)
        if basis is BenchIdentityBasis.INFERRED_FROM_EMBEDDED_EVIDENCE:
            if not self.reason or not self.reason.strip():
                raise ValueError("inferred bench identity requires an embedded-evidence reason")
        elif self.reason is not None:
            raise ValueError("only inferred bench identity carries an inference reason")
        if basis is BenchIdentityBasis.CITED_BY_AUTHOR:
            if self.ref is None:
                raise ValueError("cited_by_author BenchIdentity requires ref.cited_as")
            if not isinstance(self.ref, BenchReference):
                raise ValueError(
                    "cited_by_author BenchIdentity requires a BenchReference"
                )
            if not self.ref.cited_as.strip():
                raise ValueError("cited_by_author BenchIdentity requires ref.cited_as")
        elif self.ref is not None:
            raise ValueError("only cited_by_author BenchIdentity can carry ref")


@dataclass(frozen=True)
class BenchFact:
    name: str
    value: Located[Value]
    unit: str | None = None

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("BenchFact.name is required")
        object.__setattr__(self, "value", _located_value(self.value))
        _validate_bench_absence(self.value, f"bench.other_facts.{self.name}")


@dataclass(frozen=True)
class Bench:
    id: str
    work_id: str
    identity: BenchIdentity
    apparatus_family: Located[str] | None = None
    method: Located[str] | None = None
    cell_material_and_liner: Located[str] | None = None
    cell_materials: tuple[Located[CellMaterial], ...] | None = None
    geometry: ApparatusGeometry | None = None
    pumping_type: Located[str] | None = None
    pumping_speed_m3_s: Located[Value] | None = None
    gauges: Mapping[str, Located[str]] | None = None
    detector: Located[str] | None = None
    ionization: Mapping[str, Located[Value | str]] | None = None
    temperature_measurement: Mapping[str, Located[str]] | None = None
    temperature_calibration: Mapping[str, Located[str]] | None = None
    heating_method: Located[str] | None = None
    other_facts: tuple[BenchFact, ...] = ()

    def __post_init__(self) -> None:
        if not self.id or not self.work_id:
            raise ValueError("Bench requires id and work_id")
        if not isinstance(self.identity, BenchIdentity):
            raise ValueError("Bench requires a BenchIdentity")
        object.__setattr__(
            self, "pumping_speed_m3_s", _located_value(self.pumping_speed_m3_s)
        )
        _validate_bench_absence(self)


@dataclass(frozen=True)
class ThermalRamp:
    rate_K_s: Located[Value]
    start_temperature_K: Located[Value] | None = None
    end_temperature_K: Located[Value] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "rate_K_s",
            _required_located_value(self.rate_K_s, "thermal_schedule.ramp.rate_K_s"),
        )
        for name in ("start_temperature_K", "end_temperature_K"):
            object.__setattr__(self, name, _located_value(getattr(self, name)))
        _validate_bench_absence(self, "thermal_schedule.ramp")


@dataclass(frozen=True)
class ThermalSetpoint:
    temperature_K: Located[Value]
    hold_duration_s: Located[Value] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "temperature_K",
            _required_located_value(
                self.temperature_K, "thermal_schedule.setpoint.temperature_K"
            ),
        )
        object.__setattr__(self, "hold_duration_s", _located_value(self.hold_duration_s))
        _validate_bench_absence(self, "thermal_schedule.setpoint")


@dataclass(frozen=True)
class ThermalPoint:
    time_s: Located[Value]
    temperature_K: Located[Value]

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "time_s",
            _required_located_value(self.time_s, "thermal_schedule.point.time_s"),
        )
        object.__setattr__(
            self,
            "temperature_K",
            _required_located_value(
                self.temperature_K, "thermal_schedule.point.temperature_K"
            ),
        )
        _validate_bench_absence(self, "thermal_schedule.point")


@dataclass(frozen=True)
class ThermalSchedule:
    method: Located[str] | None = None
    ramps: tuple[ThermalRamp, ...] | None = None
    setpoints_and_holds: tuple[ThermalSetpoint, ...] | None = None
    total_duration_s: Located[Value] | None = None
    cooling_or_quench: Located[str] | None = None
    points: tuple[ThermalPoint, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "total_duration_s", _located_value(self.total_duration_s))
        _validate_bench_absence(self, "thermal_schedule")


@dataclass(frozen=True)
class GasRatio:
    numerator_species: str
    denominator_species: str
    value: Located[Value]
    basis: str

    def __post_init__(self) -> None:
        if not self.numerator_species.strip() or not self.denominator_species.strip():
            raise ValueError("gas ratio species must be nonempty")
        if self.numerator_species == self.denominator_species:
            raise ValueError("gas ratio species must differ")
        if self.basis not in {"volume", "mole", "partial_pressure"}:
            raise ValueError("gas ratio basis must be volume, mole, or partial_pressure")
        object.__setattr__(self, "value", _located_value(self.value))


@dataclass(frozen=True)
class FO2Control:
    channel: State[FO2Channel]
    buffer: Located[str] | None = None
    oxygen_partial_pressure_Pa: Located[Value] | None = None
    gas_ratio: GasRatio | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "oxygen_partial_pressure_Pa",
            _located_value(self.oxygen_partial_pressure_Pa),
        )


@dataclass(frozen=True)
class SweepGasComponent:
    species: str
    mole_fraction: State[Decimal]
    flow_sccm: State[Decimal]
    partial_pressure_Pa: State[Decimal]


@dataclass(frozen=True)
class SweepGas:
    species: str | None
    flow_sccm: State[Decimal]
    partial_pressure_Pa: State[Decimal]
    components: tuple[SweepGasComponent, ...] | None = None
    alternatives: tuple[SweepGas, ...] | None = None


@dataclass(frozen=True)
class FlowRegime:
    regime_class: State[RegimeClass]
    knudsen_number_orifice: Located[Value] | None = None
    knudsen_number_chamber: Located[Value] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "knudsen_number_orifice", _located_value(self.knudsen_number_orifice)
        )
        object.__setattr__(
            self, "knudsen_number_chamber", _located_value(self.knudsen_number_chamber)
        )


@dataclass(frozen=True)
class PressureEnvironment:
    total_pressure_Pa: Located[Value]
    sweep_gas: Located[SweepGas]
    regime: FlowRegime
    gauge: Mapping[str, Located[str]] | None = None
    pressure_profile: Located[tuple[tuple[Decimal, Decimal], ...]] | None = None
    pumping: Mapping[str, Located[Any]] | None = None
    cell_internal_pressure_note: Located[str] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "total_pressure_Pa", _located_value(self.total_pressure_Pa))


@dataclass(frozen=True)
class AmbientPressureEvidence:
    evidence_class: AmbientPressureEvidenceClass
    quote: str
    locator: Locator

    def __post_init__(self) -> None:
        if not self.quote.strip():
            raise ValueError("AmbientPressureEvidence.quote is required")
        if self.locator is None:
            raise ValueError("AmbientPressureEvidence.locator is required")


@dataclass(frozen=True)
class QuotedFrom:
    """Citation link to a primary record, separate from derivation ancestry."""

    target_kind: QuotedTargetKind
    target_id: str

    def __post_init__(self) -> None:
        try:
            target_kind = QuotedTargetKind(self.target_kind)
        except (TypeError, ValueError) as exc:
            choices = ", ".join(kind.value for kind in QuotedTargetKind)
            raise ValueError(f"QuotedFrom.target_kind must be one of: {choices}") from exc
        object.__setattr__(self, "target_kind", target_kind)
        if not isinstance(self.target_id, str) or not self.target_id.strip():
            raise ValueError("QuotedFrom.target_id is required")


@dataclass(frozen=True)
class Experiment:
    experiment_id: str
    kind: ExperimentKind
    method: State[MethodToken]
    sample: Sample
    conditions: Mapping[str, Located[Decimal]]
    pressure_environment: PressureEnvironment
    work_id: str | None = None
    simulated_experiment_id: str | None = None
    locator: Locator | None = None
    apparatus: Apparatus | None = None
    ambient_pressure_evidence: AmbientPressureEvidence | None = None
    fO2_control: FO2Control | None = None
    bench_id: str | None = None
    # FK to the work record's context row holding this experiment's equipment
    # evidence (``<source_id>::context::<observation_id>``). Same convention as
    # bench_id: the record carries the reference; consumers resolve it against
    # the store's context rows. Values are never copied onto the experiment.
    equipment_context_id: str | None = None
    thermal_schedule: ThermalSchedule | None = None
    fe_metal_saturated: Located[bool] | None = None
    method_inherited_from: bool | None = None
    quoted_from: QuotedFrom | None = None

    def __post_init__(self) -> None:
        if not self.experiment_id:
            raise ValueError("Experiment.experiment_id is required")
        if not self.conditions:
            raise ValueError("Experiment.conditions is required")
        if self.method_inherited_from is not None and not isinstance(
            self.method_inherited_from, bool
        ):
            raise TypeError("Experiment.method_inherited_from must be bool or absent")
        if self.quoted_from is not None and not isinstance(self.quoted_from, QuotedFrom):
            raise TypeError("Experiment.quoted_from must be a QuotedFrom record or absent")


@dataclass(frozen=True)
class Evidence:
    class_: State[EvidenceClass]
    original_method_class: str | None = None
    attribution: str | None = None
    model: str | None = None
    correlation_group: str | None = None


@dataclass(frozen=True)
class AdmissionDecision:
    worker: str
    date: str
    evidence: Locator


@dataclass(frozen=True)
class Admission:
    status: AdmissionStatus
    reason: str
    superseded_by: str | None = None
    decided_by: AdmissionDecision | None = None

    def __post_init__(self) -> None:
        if not self.reason:
            raise ValueError("Admission.reason is required")


@dataclass(frozen=True)
class EngineTrace:
    name: Engine
    channel: str
    run_id: str
    coefficient_sources: tuple[str, ...]
    lineage_complete: bool
    version: str | None = None
    requested_composition: State[Composition] | None = None

    def __post_init__(self) -> None:
        if not self.name or not self.channel or not self.run_id:
            raise ValueError("EngineTrace requires name, channel, run_id")
        if not self.coefficient_sources:
            raise ValueError("EngineTrace.coefficient_sources is required")


@dataclass(frozen=True)
class Annotations:
    crystal_system: str | None = None
    space_group: str | None = None
    transition_note: str | None = None


@dataclass(frozen=True)
class Observation:
    observation_id: str
    experiment_id: str
    identity: Any  # Identity; annotated loosely to avoid import cycle
    value: Value
    uncertainty: Uncertainty
    evidence: Evidence
    admission: Admission
    notices: tuple[Notice, ...]
    source_id: str | None = None
    locator: Locator | None = None
    read_from: str | None = None
    point_conditions: Mapping[str, Located[Any]] | None = None
    derived_from: tuple[str, ...] | None = None
    derivation: Derivation | None = None
    annotations: Annotations | None = None
    engine: EngineTrace | None = None
    authority: Authority | None = None
    certified_band: Mapping[str, tuple[Decimal, Decimal]] | None = None
    provenance: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not self.observation_id:
            raise ValueError("Observation.observation_id is required")
        if not self.experiment_id:
            raise ValueError("Observation.experiment_id is required")
        if self.point_conditions is not None:
            point_conditions = dict(self.point_conditions)
            for key, token_type in (
                ("quench_state", QuenchState),
                ("quench_direction", QuenchDirection),
            ):
                if key in point_conditions:
                    point_conditions[key] = _typed_quench_condition(
                        point_conditions[key], key=key, token_type=token_type
                    )
            object.__setattr__(self, "point_conditions", point_conditions)
        if self.certified_band is not None:
            object.__setattr__(
                self,
                "certified_band",
                {
                    k: (as_decimal(lo), as_decimal(hi))
                    for k, (lo, hi) in self.certified_band.items()
                },
            )

    @property
    def quench_state(self) -> QuenchState:
        condition = (self.point_conditions or {}).get("quench_state")
        if condition is None:
            return QuenchState.NOT_STATED
        return condition.state.value

    @property
    def quench_direction(self) -> QuenchDirection | None:
        condition = (self.point_conditions or {}).get("quench_direction")
        return None if condition is None else condition.state.value


@dataclass(frozen=True)
class CandidateRequest:
    experiment_id: str
    quantity: Quantity
    engine: Engine
    channel: str


@dataclass(frozen=True)
class Execution:
    state: ExecutionState
    call_evidence: str | None = None


@dataclass(frozen=True)
class DecisionBand:
    value: Decimal
    unit: str
    rule: str
    band_basis: str = "derived_scatter"

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", as_decimal(self.value))
        if not self.unit or not self.rule:
            raise ValueError("DecisionBand requires unit and rule")
        if self.band_basis not in {
            "row_printed",
            "source_method",
            "printed_plus_derived_bound",
            "derived_bound",
            "fusion_combined_row_printed",
            "fusion_combined_source_method",
            "derived_scatter",
            "method_class_assumed",  # d-443: separate literature-precision diagnostics.
        }:
            raise ValueError(f"unsupported DecisionBand.band_basis {self.band_basis!r}")


@dataclass(frozen=True)
class ResidualNumeric:
    operation: MetricOperation
    unit: str
    value: Decimal
    decision_band: DecisionBand | None
    metric_uncertainty: Uncertainty | None = None
    verdict: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", as_decimal(self.value))
        if not self.unit:
            raise ValueError("ResidualNumeric.unit is required")


@dataclass(frozen=True)
class ResidualRefusal:
    reason: RefusalReason
    detail: Mapping[str, Any]
    check_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ResidualExclusion:
    kind: ResidualExclusionKind
    reason: str
    reaction: str

    def __post_init__(self) -> None:
        kind = (
            self.kind
            if isinstance(self.kind, ResidualExclusionKind)
            else ResidualExclusionKind(self.kind)
        )
        object.__setattr__(self, "kind", kind)
        if not self.reason or not self.reaction:
            raise ValueError("ResidualExclusion.reason and reaction are required")


@dataclass(frozen=True)
class Residual:
    key: str
    reference: str
    execution: Execution
    rail: Rail | None
    status: ResidualStatus
    source_relation: SourceRelation
    score_eligible: bool
    exclusions: tuple[str, ...]
    notices: tuple[Notice, ...]
    candidate: str | None = None
    candidate_request: CandidateRequest | None = None
    numeric: ResidualNumeric | None = None
    refusal: ResidualRefusal | None = None
    quench_state: QuenchState | None = None
    fo2_mode: Fo2Mode | None = None
    assumed_band: bool | None = None
    assumed_band_details: Mapping[str, Any] | None = None
    conversion_sigma_confidence_unstated: bool | None = None
    exclusion: ResidualExclusion | None = None
    # The prediction's own authority; notices also carry input-side authorities.
    candidate_authority: Authority | None = None

    def __post_init__(self) -> None:
        if not self.key:
            raise ValueError("Residual.key is required")
        if not self.reference:
            raise ValueError("Residual.reference is required")
        if self.conversion_sigma_confidence_unstated is not None and type(
            self.conversion_sigma_confidence_unstated
        ) is not bool:
            raise TypeError(
                "Residual.conversion_sigma_confidence_unstated must be bool or absent"
            )
        if self.status is ResidualStatus.EXCLUDED:
            if (
                self.exclusion is None
                or self.numeric is not None
                or self.refusal is not None
                or self.score_eligible
            ):
                raise ValueError(
                    "excluded residuals require an exclusion and forbid numeric, "
                    "refusal, and score eligibility"
                )
        elif self.exclusion is not None:
            raise ValueError("only excluded residuals may carry an exclusion")


def union_notices(*groups: tuple[Notice, ...] | None) -> tuple[Notice, ...]:
    """Derived Residual.notices: union of endpoint ancestry, order-preserving."""

    seen: set[tuple[object, ...]] = set()
    out: list[Notice] = []
    for group in groups:
        if not group:
            continue
        for notice in group:
            fingerprint = (
                notice.kind,
                notice.affected_quantities,
                notice.reason,
                notice.origin,
                notice.original,
                notice.source,
                notice.destination,
                notice.band,
                notice.dropped,
                notice.dropped_mass_fraction,
                notice.fo2_mode,
            )
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            out.append(notice)
    return tuple(out)
